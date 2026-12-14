"""Batch dry-run rendering and execution entry point."""
import json
import sys
import time

from .batch import _batch_parse_steps
from .batch_runners import _exec_block
from .batch_validate import _batch_preflight_vars
from .batchvars import (
    _BATCH_ASSERT_STR_KEYS,
    _batch_expand_step_env,
    _load_batch_vars,
    _redact_secret_obj,
    _subst_template_str,
)
from .state import _read_json, _snap_path


def _batch_dry_run_steps(steps, vars_map, secret_values, loop_vars=frozenset()):
    """Render expanded dry-run step tree with secret redaction and dynamic control nodes."""
    plan = []
    for st in steps:
        kind = st["kind"]
        if kind == "if":
            dry_expr, _ = _subst_template_str(
                st["if"], vars_map, redact_secrets=True, loop_vars=loop_vars,
            )
            item = {
                "n": st["n"],
                "cmd": "if",
                "if": dry_expr,
                "dynamic": True,
                **({"depth": st["depth"]} if st["depth"] > 0 else {}),
                **({"continue_on_error": True} if st["continue_on_error"] else {}),
                "then": _batch_dry_run_steps(st["then"], vars_map, secret_values, loop_vars=loop_vars),
            }
            if st["else"] is not None:
                item["else"] = _batch_dry_run_steps(st["else"], vars_map, secret_values, loop_vars=loop_vars)
            plan.append(item)
            continue

        if kind == "foreach":
            dry_coll, _ = _subst_template_str(
                st["foreach"], vars_map, redact_secrets=True, loop_vars=loop_vars,
            )
            child_loop_vars = loop_vars | {st["as"], "index"}
            item = {
                "n": st["n"],
                "cmd": "foreach",
                "foreach": dry_coll,
                "as": st["as"],
                "max": st["max"],
                "dynamic": True,
                **({"filter": _subst_template_str(st["filter"], vars_map, redact_secrets=True, loop_vars=loop_vars)[0]} if st["filter"] is not None else {}),
                **({"all": True} if st["all"] else {}),
                **({"depth": st["depth"]} if st["depth"] > 0 else {}),
                **({"continue_on_error": True} if st["continue_on_error"] else {}),
                "do": _batch_dry_run_steps(st["do"], vars_map, secret_values, loop_vars=child_loop_vars),
            }
            plan.append(item)
            continue

        if kind == "while":
            dry_expr, _ = _subst_template_str(
                st["while"], vars_map, redact_secrets=True, loop_vars=loop_vars,
            )
            item = {
                "n": st["n"],
                "cmd": "while",
                "while": dry_expr,
                "max": st["max"],
                "dynamic": True,
                **({"depth": st["depth"]} if st["depth"] > 0 else {}),
                **({"continue_on_error": True} if st["continue_on_error"] else {}),
                "do": _batch_dry_run_steps(st["do"], vars_map, secret_values, loop_vars=loop_vars),
            }
            plan.append(item)
            continue

        dry_cmd, dry_args, dry_asserts, _ = _batch_expand_step_env(
            st["raw"],
            st["n"],
            vars_map,
            redact_secrets=True,
            secret_values=secret_values,
            loop_vars=loop_vars,
        )
        item = {
            "n": st["n"],
            "cmd": dry_cmd,
            "args": dry_args,
        }
        if st["depth"] > 0:
            item["depth"] = st["depth"]
        if st["continue_on_error"]:
            item["continue_on_error"] = True
        for ak in _BATCH_ASSERT_STR_KEYS:
            if dry_asserts[ak] is not None:
                item[ak] = dry_asserts[ak]
        if st["assert_ok"] is not None:
            item["assert_ok"] = st["assert_ok"]
        plan.append(item)
    return plan


def _execute_batch(args, raw_steps, from_record_path=None, stdin_used=False):
    vars_map, secret_values = _load_batch_vars(
        vars_cli=getattr(args, "vars_cli", None),
        vars_file=getattr(args, "vars_file", None),
        use_env=bool(getattr(args, "use_env", False)),
        stdin_used=stdin_used,
    )
    _batch_preflight_vars(raw_steps, vars_map, secret_values, allow_missing=False)

    from .cli import _build_parser  # break cycle: batchexec -> cli
    parser, sub, dispatch = _build_parser()
    steps = _batch_parse_steps(
        raw_steps,
        parser,
        sub,
        vars_map=vars_map,
        secret_values=secret_values,
    )

    if args.dry_run:
        plan = _batch_dry_run_steps(steps, vars_map, secret_values)
        out = {
            "ok": True,
            "dry_run": True,
            **({"from_record": from_record_path} if from_record_path is not None else {}),
            **({"heal": True} if getattr(args, "heal", False) else {}),
            "count": len(plan),
            "timeout": args.timeout,
            "steps": plan,
        }
        print(json.dumps(_redact_secret_obj(out, secret_values, exact_short=secret_values), ensure_ascii=False))
        return

    state = {
        "t_start": time.monotonic(),
        "all_results": [],
        "top_results": [],
        "last_leaf": None,
        "last_top_ok": False,
        "substeps_used": 0,
        "budget_exceeded": False,
        "timed_out": False,
        "failed_step": None,
        "failed_reason": None,
        "last_title": "",
        "last_url": "",
    }
    ctx = {
        "args": args,
        "vars_map": vars_map,
        "secret_values": secret_values,
        "parser": parser,
        "dispatch": dispatch,
        "state": state,
    }
    _exec_block(ctx, steps, depth=0, loop_values={})

    if not state["last_title"] and not state["last_url"]:
        snap = _read_json(_snap_path(), {})
        if isinstance(snap, dict):
            state["last_title"] = str(snap.get("title", "") or "")
            state["last_url"] = str(snap.get("url", "") or "")

    all_ok = (
        all(r["ok"] for r in state["top_results"])
        and len(state["top_results"]) == len(steps)
        and not state["budget_exceeded"]
        and not state["timed_out"]
    )
    out = {
        "ok": all_ok,
        "steps": state["all_results"],
        "failed_step": state["failed_step"],
        **({"reason": state["failed_reason"]} if state["failed_reason"] is not None else {}),
        "title": state["last_title"],
        "url": state["last_url"],
    }
    print(json.dumps(_redact_secret_obj(out, secret_values, exact_short=secret_values), ensure_ascii=False))
    if not all_ok:
        sys.exit(1)
