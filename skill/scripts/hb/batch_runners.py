"""Batch execution block and step runners (leaf, if, foreach, while)."""
import argparse
import contextlib
import io
import time

from .batch_eval import (
    _batch_cap_summary,
    _batch_eval_asserts,
    _batch_extract_summary,
    _batch_subst_vars,
)
from .batch_flow import _eval_control_expr, _resolve_foreach_items
from .batchvars import (
    _BATCH_SUBSTEP_BUDGET,
    _batch_expand_step_env,
    _redact_secret_obj,
    _redact_secret_text,
)
from .refs import _resolve_parsed_symbolic_refs_detail
from .refs_heal import _heal_parsed_symbolic_refs


def _record_entry(state, entry, depth, is_leaf=False):
    state["all_results"].append(entry)
    if depth == 0:
        state["top_results"].append(entry)
    if is_leaf:
        state["last_leaf"] = entry


def _make_base_entry(n, cmd, depth, loop_iter):
    entry = {"n": n, "cmd": cmd, "ok": True, "ms": 0}
    if depth > 0:
        entry["depth"] = depth
    if loop_iter is not None:
        entry["iteration"] = loop_iter
    return entry


def _check_guards(ctx, st, depth, loop_iter):
    state = ctx["state"]
    args = ctx["args"]
    elapsed = time.monotonic() - state["t_start"]
    if elapsed >= args.timeout:
        entry = _make_base_entry(st["n"], st["cmd"], depth, loop_iter)
        entry["ok"] = False
        entry["summary"] = {"ok": False, "error": f"batch timeout ({args.timeout}s) tras {round(elapsed, 2)}s"}
        _record_entry(state, entry, depth)
        state["timed_out"] = True
        if depth == 0 and state["failed_step"] is None:
            state["failed_step"] = st["n"]
        return False
    if depth >= 1:
        state["substeps_used"] += 1
        if state["substeps_used"] > _BATCH_SUBSTEP_BUDGET:
            msg = f"sub-step budget exceeded (max {_BATCH_SUBSTEP_BUDGET})"
            entry = _make_base_entry(st["n"], st["cmd"], depth, loop_iter)
            entry["ok"] = False
            entry["summary"] = {"ok": False, "error": msg}
            _record_entry(state, entry, depth)
            state["budget_exceeded"] = True
            if state["failed_reason"] is None:
                state["failed_reason"] = msg
            return False
    return True


def _run_leaf_step(ctx, st, depth, loop_values, loop_iter):
    state = ctx["state"]
    args = ctx["args"]
    vars_map = ctx["vars_map"]
    secret_values = ctx["secret_values"]
    parser = ctx["parser"]
    dispatch = ctx["dispatch"]

    t_step = time.monotonic()
    step_cmd, env_args, env_asserts, step_secrets = _batch_expand_step_env(
        st["raw"],
        st["n"],
        vars_map,
        redact_secrets=False,
        secret_values=secret_values,
        loop_vars=set(loop_values.keys()),
        loop_values=loop_values,
    )
    all_secrets = secret_values | step_secrets

    effective_args, var_err = _batch_subst_vars(env_args, state["top_results"], prev_entry=state["last_leaf"])
    step_parsed = None
    pre_err = None
    if var_err is not None:
        pre_err = {"error": var_err}
    else:
        if loop_values or effective_args != st["args"] or step_cmd != st["cmd"] or step_secrets:
            err_buf = io.StringIO()
            out_buf = io.StringIO()
            try:
                with contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(out_buf):
                    step_parsed = parser.parse_args([step_cmd, *effective_args])
            except SystemExit:
                msg = (err_buf.getvalue() or out_buf.getvalue() or f"argumentos invalidos en paso {st['n']}").strip()
                pre_err = {"error": _redact_secret_text(msg, all_secrets, exact_short=step_secrets)}
        else:
            step_parsed = argparse.Namespace(**vars(st["parsed"]))

    resolved_info = None
    healed_info = None
    if pre_err is None:
        orig_parsed = argparse.Namespace(**vars(step_parsed))
        pre_err, resolved_info = _resolve_parsed_symbolic_refs_detail(step_parsed)
        if pre_err is not None and getattr(args, "heal", False):
            heal_parsed = argparse.Namespace(**vars(orig_parsed))
            hok, hinfo, hrinfo = _heal_parsed_symbolic_refs(heal_parsed)
            if hok:
                step_parsed = heal_parsed
                pre_err = None
                healed_info = hinfo
                resolved_info = hrinfo

    if pre_err is not None:
        step_ms = int(round((time.monotonic() - t_step) * 1000))
        summary = _batch_cap_summary(_redact_secret_obj({"ok": False, **pre_err}, all_secrets, exact_short=step_secrets))
        raw_step_ok = False
    else:
        step_out = io.StringIO()
        step_err = io.StringIO()
        step_code = 0
        step_exc = None
        try:
            with contextlib.redirect_stdout(step_out), contextlib.redirect_stderr(step_err):
                dispatch[step_cmd](step_parsed)
        except SystemExit as e:
            if isinstance(e.code, int):
                step_code = e.code
            elif e.code is None:
                step_code = 0
            else:
                step_code = 1
                step_exc = str(e.code)
        except Exception as e:
            step_code = 1
            step_exc = f"{type(e).__name__}: {e}"
        step_ms = int(round((time.monotonic() - t_step) * 1000))

        summary = _batch_extract_summary(
            step_cmd,
            step_out.getvalue(),
            step_err.getvalue(),
            step_code,
            step_exc,
        )
        if resolved_info is not None:
            summary["resolved"] = resolved_info
        if healed_info is not None:
            summary["healed"] = healed_info
        if resolved_info is not None or healed_info is not None or all_secrets:
            summary = _batch_cap_summary(_redact_secret_obj(summary, all_secrets, exact_short=step_secrets))
        raw_step_ok = bool(summary.get("ok", False)) and (step_code == 0)

    if isinstance(summary.get("title"), str):
        state["last_title"] = summary["title"]
    if isinstance(summary.get("url"), str):
        state["last_url"] = summary["url"]

    eval_st = {**st, **env_asserts}
    step_ok, assert_reason = _batch_eval_asserts(eval_st, summary, raw_step_ok, state["last_url"])
    if assert_reason is not None:
        assert_reason = _redact_secret_text(assert_reason, all_secrets, exact_short=step_secrets)
        summary["ok"] = False
        summary["reason"] = assert_reason
        summary["error"] = assert_reason
        summary = _batch_cap_summary(_redact_secret_obj(summary, all_secrets, exact_short=step_secrets))
    elif st.get("assert_ok") is False and not raw_step_ok:
        summary["ok"] = True

    step_entry = _make_base_entry(st["n"], step_cmd, depth, loop_iter)
    step_entry["ok"] = step_ok
    step_entry["ms"] = step_ms
    step_entry["summary"] = summary
    if assert_reason is not None:
        step_entry["reason"] = assert_reason
    _record_entry(state, step_entry, depth, is_leaf=True)
    if depth == 0:
        state["last_top_ok"] = step_ok
    if not step_ok:
        if depth == 0 and state["failed_step"] is None:
            state["failed_step"] = st["n"]
        if state["failed_reason"] is None and assert_reason is not None:
            state["failed_reason"] = assert_reason
    return step_ok


def _run_if_step(ctx, st, depth, loop_values, loop_iter):
    state = ctx["state"]
    vars_map = ctx["vars_map"]
    secret_values = ctx["secret_values"]

    t_ctrl = time.monotonic()
    if_entry = _make_base_entry(st["n"], "if", depth, loop_iter)
    if_entry["branch"] = "else"
    if_entry["evaluated"] = ""
    if_entry["summary"] = {}
    _record_entry(state, if_entry, depth)

    cond, eval_label, eval_err = _eval_control_expr(
        st["if"], vars_map, loop_values, state["last_top_ok"], secret_values=secret_values,
    )
    if_entry["evaluated"] = eval_label
    if eval_err is not None:
        if_entry["ok"] = False
        if_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
        if_entry["summary"] = _batch_cap_summary({"ok": False, "error": eval_err})
        if depth == 0:
            state["last_top_ok"] = False
            if state["failed_step"] is None:
                state["failed_step"] = st["n"]
        return False

    branch_name = "then" if cond else "else"
    branch_steps = st["then"] if cond else (st["else"] or [])
    if_entry["branch"] = branch_name

    branch_ok, _aborted = _exec_block(ctx, branch_steps, depth + 1, loop_values, loop_iter=loop_iter)
    if_entry["ok"] = branch_ok
    if_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
    if_entry["summary"] = _batch_cap_summary({
        "ok": branch_ok,
        "branch": branch_name,
        "evaluated": eval_label,
        "steps": len(branch_steps),
    })
    if depth == 0:
        state["last_top_ok"] = branch_ok
        if not branch_ok and state["failed_step"] is None:
            state["failed_step"] = st["n"]
    return branch_ok


def _run_foreach_step(ctx, st, depth, loop_values, loop_iter):
    state = ctx["state"]
    vars_map = ctx["vars_map"]

    t_ctrl = time.monotonic()
    fe_entry = _make_base_entry(st["n"], "foreach", depth, loop_iter)
    fe_entry["iterations"] = 0
    fe_entry["failed_iteration"] = None
    fe_entry["summary"] = {}
    _record_entry(state, fe_entry, depth)

    all_items, coll_err = _resolve_foreach_items(st, vars_map, loop_values)
    if coll_err is not None:
        fe_entry["ok"] = False
        fe_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
        fe_entry["summary"] = _batch_cap_summary({"ok": False, "error": coll_err})
        if depth == 0:
            state["last_top_ok"] = False
            if state["failed_step"] is None:
                state["failed_step"] = st["n"]
        return False

    items = all_items[:st["max"]]
    truncated = len(all_items) > st["max"]
    loop_ok = True
    for idx0, item_val in enumerate(items):
        k = idx0 + 1
        child_loop_values = dict(loop_values)
        child_loop_values[st["as"]] = item_val
        child_loop_values["index"] = str(idx0)
        iter_ok, _iter_aborted = _exec_block(ctx, st["do"], depth + 1, child_loop_values, loop_iter=k)
        fe_entry["iterations"] = k
        if not iter_ok:
            loop_ok = False
            if fe_entry["failed_iteration"] is None:
                fe_entry["failed_iteration"] = k
            if state["timed_out"] or state["budget_exceeded"] or not st["continue_on_error"]:
                break

    fe_entry["ok"] = loop_ok
    fe_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
    fe_entry["summary"] = _batch_cap_summary({
        "ok": loop_ok,
        "iterations": fe_entry["iterations"],
        "failed_iteration": fe_entry["failed_iteration"],
        **({"truncated": True, "total": len(all_items)} if truncated else {}),
    })
    if depth == 0:
        state["last_top_ok"] = loop_ok
        if not loop_ok and state["failed_step"] is None:
            state["failed_step"] = st["n"]
    return loop_ok


def _run_while_step(ctx, st, depth, loop_values, loop_iter):
    state = ctx["state"]
    args = ctx["args"]
    vars_map = ctx["vars_map"]
    secret_values = ctx["secret_values"]

    t_ctrl = time.monotonic()
    wh_entry = _make_base_entry(st["n"], "while", depth, loop_iter)
    wh_entry["iterations"] = 0
    wh_entry["failed_iteration"] = None
    wh_entry["capped"] = False
    wh_entry["summary"] = {}
    _record_entry(state, wh_entry, depth)

    loop_ok = True
    eval_failed = False
    stopped_by_cond = False
    for k in range(1, st["max"] + 1):
        elapsed = time.monotonic() - state["t_start"]
        if elapsed >= args.timeout:
            state["timed_out"] = True
            loop_ok = False
            wh_entry["summary"] = {"ok": False, "error": f"batch timeout ({args.timeout}s) tras {round(elapsed, 2)}s"}
            break

        cond, _eval_label, eval_err = _eval_control_expr(
            st["while"], vars_map, loop_values, state["last_top_ok"], secret_values=secret_values,
        )
        if eval_err is not None:
            loop_ok = False
            eval_failed = True
            wh_entry["summary"] = _batch_cap_summary({"ok": False, "error": eval_err})
            break
        if not cond:
            stopped_by_cond = True
            break

        iter_ok, _iter_aborted = _exec_block(ctx, st["do"], depth + 1, loop_values, loop_iter=k)
        wh_entry["iterations"] = k
        if not iter_ok:
            loop_ok = False
            if wh_entry["failed_iteration"] is None:
                wh_entry["failed_iteration"] = k
            if state["timed_out"] or state["budget_exceeded"] or not st["continue_on_error"]:
                break

    if (
        not stopped_by_cond
        and not eval_failed
        and not state["timed_out"]
        and not state["budget_exceeded"]
        and wh_entry["iterations"] == st["max"]
        and (loop_ok or st["continue_on_error"])
    ):
        still_true, _lbl, eval_err = _eval_control_expr(
            st["while"], vars_map, loop_values, state["last_top_ok"], secret_values=secret_values,
        )
        if eval_err is not None:
            loop_ok = False
            eval_failed = True
            wh_entry["summary"] = _batch_cap_summary({"ok": False, "error": eval_err})
        elif still_true:
            wh_entry["capped"] = True

    wh_entry["ok"] = loop_ok
    wh_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
    if not eval_failed and not state["timed_out"]:
        wh_entry["summary"] = _batch_cap_summary({
            "ok": loop_ok,
            "iterations": wh_entry["iterations"],
            "failed_iteration": wh_entry["failed_iteration"],
            "capped": wh_entry["capped"],
        })
    if depth == 0:
        state["last_top_ok"] = loop_ok
        if not loop_ok and state["failed_step"] is None:
            state["failed_step"] = st["n"]
    return loop_ok


def _exec_block(ctx, block_steps, depth, loop_values, loop_iter=None):
    state = ctx["state"]
    block_ok = True
    for st in block_steps:
        if not _check_guards(ctx, st, depth, loop_iter):
            return False, True
        kind = st["kind"]
        if kind == "if":
            step_ok = _run_if_step(ctx, st, depth, loop_values, loop_iter)
        elif kind == "foreach":
            step_ok = _run_foreach_step(ctx, st, depth, loop_values, loop_iter)
        elif kind == "while":
            step_ok = _run_while_step(ctx, st, depth, loop_values, loop_iter)
        else:
            step_ok = _run_leaf_step(ctx, st, depth, loop_values, loop_iter)
        if not step_ok:
            block_ok = False
            if state["timed_out"] or state["budget_exceeded"] or not st["continue_on_error"]:
                return False, True
    return block_ok, False
