"""Batch step parsing and recording-to-batch conversion."""
import contextlib
import io
from pathlib import Path

from .batch_validate import (
    _validate_control_expr,
    _validate_foreach_collection,
    _validate_loop_max,
)
from .batchvars import (
    _BATCH_BANNED_CMDS,
    _BATCH_FOREACH_DEFAULT_MAX,
    _BATCH_FOREACH_HARD_CAP,
    _BATCH_MAX_DEPTH,
    _BATCH_MAX_STEPS,
    _BATCH_WHILE_DEFAULT_MAX,
    _BATCH_WHILE_HARD_CAP,
    _ENV_VAR_NAME_RE,
    _batch_err,
    _batch_expand_step_env,
)
from .collector import _read_jsonl
from .record import _validate_rec_name
from .refs_heal import _convert_record_args
from .state import _records_dir


def _batch_steps_from_record(target):
    cand = Path(target)
    if cand.is_file():
        rec_file = cand
        rec_label = cand.stem
    else:
        name = target[:-6] if target.endswith(".jsonl") else target
        try:
            _validate_rec_name(name)
        except SystemExit as e:
            _batch_err(str(e))
        rec_file = _records_dir() / f"{name}.jsonl"
        rec_label = name
    if not rec_file.is_file():
        _batch_err(f"grabacion no encontrada: {target}")

    entries = _read_jsonl(rec_file)
    raw_steps = []
    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            _batch_err(f"entrada invalida en grabacion '{rec_label}' linea {idx}", line=idx)
        argv = entry.get("argv")
        cmd_hint = entry.get("cmd")
        if cmd_hint == "batch" or (isinstance(argv, list) and argv and str(argv[0]) == "batch"):
            _batch_err(
                f"grabacion '{rec_label}' contiene entrada 'batch' en linea {idx} "
                f"(steps={entry.get('steps')}); --from-record solo soporta grabaciones paso a paso "
                f"porque el resumen no conserva los pasos internos (usa el archivo de plan original)",
                line=idx,
                cmd="batch",
                reason="batch-entry-not-expandable",
            )
        if not isinstance(argv, list) or not argv:
            _batch_err(f"entrada sin 'argv' en grabacion '{rec_label}' linea {idx}", line=idx)
        cmd = str(argv[0])
        if cmd in ("record", "_collector"):
            continue
        if cmd == "replay":
            _batch_err(
                f"grabacion '{rec_label}' contiene comando 'replay' no expandible en linea {idx}",
                line=idx,
                cmd="replay",
            )
        raw_args = _convert_record_args(cmd, [str(a) for a in argv[1:]], entry)
        raw_steps.append({"cmd": cmd, "args": raw_args})

    return raw_steps, rec_file


def _batch_parse_steps(
    raw_steps,
    parser,
    sub,
    vars_map=None,
    placeholder_missing=None,
    secret_values=None,
    depth=0,
    loop_vars=frozenset(),
):
    if not isinstance(raw_steps, list):
        _batch_err(
            "batch espera un array JSON de pasos",
            exit_code=2 if depth > 0 else 1,
            secret_values=secret_values,
        )
    if len(raw_steps) > _BATCH_MAX_STEPS:
        _batch_err(
            f"demasiados pasos ({len(raw_steps)} > {_BATCH_MAX_STEPS})",
            exit_code=2 if depth > 0 else 1,
            secret_values=secret_values,
        )

    vars_map = vars_map or {}
    valid_cmds = sorted(k for k in sub.choices.keys() if k not in ("batch", "_collector", "plan"))
    normalized = []

    for idx, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            _batch_err(
                f"paso {idx} debe ser un objeto JSON",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                secret_values=secret_values,
            )
        if "run" in item and "cmd" in item:
            _batch_err(
                f"paso {idx} no puede incluir 'cmd' y 'run' a la vez",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                secret_values=secret_values,
            )

        present_kinds = [k for k in ("if", "foreach", "while", "cmd", "run") if k in item]
        if len(present_kinds) > 1:
            _batch_err(
                f"paso {idx} mezcla claves incompatibles: {', '.join(present_kinds)}",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )

        if "if" in item:
            if depth + 1 > _BATCH_MAX_DEPTH:
                _batch_err(
                    f"paso {idx} (if): profundidad de anidamiento excede el maximo ({_BATCH_MAX_DEPTH})",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            _validate_control_expr(
                item["if"], idx, vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                loop_vars=loop_vars,
                context_label="if",
            )
            if not isinstance(item.get("then"), list):
                _batch_err(
                    f"paso {idx} (if): 'then' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            else_raw = item.get("else")
            if "else" in item and else_raw is not None and not isinstance(else_raw, list):
                _batch_err(
                    f"paso {idx} (if): 'else' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            then_steps = _batch_parse_steps(
                item["then"], parser, sub,
                vars_map=vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                depth=depth + 1,
                loop_vars=loop_vars,
            )
            else_steps = (
                _batch_parse_steps(
                    else_raw, parser, sub,
                    vars_map=vars_map,
                    placeholder_missing=placeholder_missing,
                    secret_values=secret_values,
                    depth=depth + 1,
                    loop_vars=loop_vars,
                )
                if else_raw is not None
                else None
            )
            normalized.append({
                "n": idx,
                "kind": "if",
                "cmd": "if",
                "depth": depth,
                "if": item["if"],
                "then": then_steps,
                "else": else_steps,
                "continue_on_error": bool(item.get("continue_on_error", False)),
            })
            continue

        if "foreach" in item:
            if depth + 1 > _BATCH_MAX_DEPTH:
                _batch_err(
                    f"paso {idx} (foreach): profundidad de anidamiento excede el maximo ({_BATCH_MAX_DEPTH})",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            as_var = item.get("as", "item")
            if not isinstance(as_var, str) or not _ENV_VAR_NAME_RE.match(as_var):
                _batch_err(
                    f"paso {idx} (foreach): nombre 'as' invalido: {as_var!r}",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            max_iters = _validate_loop_max(
                item, idx, "foreach", _BATCH_FOREACH_DEFAULT_MAX, _BATCH_FOREACH_HARD_CAP, secret_values=secret_values,
            )
            coll_kind, coll_arg = _validate_foreach_collection(
                item, idx, vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                loop_vars=loop_vars,
            )
            if not isinstance(item.get("do"), list):
                _batch_err(
                    f"paso {idx} (foreach): 'do' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            child_loop_vars = loop_vars | {as_var, "index"}
            do_steps = _batch_parse_steps(
                item["do"], parser, sub,
                vars_map=vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                depth=depth + 1,
                loop_vars=child_loop_vars,
            )
            normalized.append({
                "n": idx,
                "kind": "foreach",
                "cmd": "foreach",
                "depth": depth,
                "foreach": item["foreach"],
                "coll_kind": coll_kind,
                "coll_arg": coll_arg,
                "as": as_var,
                "max": max_iters,
                "filter": item.get("filter"),
                "all": bool(item.get("all", False)),
                "do": do_steps,
                "continue_on_error": bool(item.get("continue_on_error", False)),
            })
            continue

        if "while" in item:
            if depth + 1 > _BATCH_MAX_DEPTH:
                _batch_err(
                    f"paso {idx} (while): profundidad de anidamiento excede el maximo ({_BATCH_MAX_DEPTH})",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            _validate_control_expr(
                item["while"], idx, vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                loop_vars=loop_vars,
                context_label="while",
            )
            max_iters = _validate_loop_max(
                item, idx, "while", _BATCH_WHILE_DEFAULT_MAX, _BATCH_WHILE_HARD_CAP, secret_values=secret_values,
            )
            if not isinstance(item.get("do"), list):
                _batch_err(
                    f"paso {idx} (while): 'do' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            do_steps = _batch_parse_steps(
                item["do"], parser, sub,
                vars_map=vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                depth=depth + 1,
                loop_vars=loop_vars,
            )
            normalized.append({
                "n": idx,
                "kind": "while",
                "cmd": "while",
                "depth": depth,
                "while": item["while"],
                "max": max_iters,
                "do": do_steps,
                "continue_on_error": bool(item.get("continue_on_error", False)),
            })
            continue

        cmd, step_args, asserts, step_secrets = _batch_expand_step_env(
            item,
            idx,
            vars_map,
            redact_secrets=False,
            placeholder_missing=placeholder_missing,
            secret_values=secret_values,
            loop_vars=loop_vars,
        )
        all_secrets = set(secret_values or ()) | step_secrets

        if cmd in _BATCH_BANNED_CMDS or (
            cmd == "record" and (not step_args or step_args[0] in ("start", "stop", "replay"))
        ):
            _batch_err(
                f"comando prohibido en batch (paso {idx}): {cmd}",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                secret_values=all_secrets,
            )

        if cmd not in sub.choices:
            _batch_err(
                f"comando desconocido en paso {idx}: {cmd}",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                valid_commands=valid_cmds,
                secret_values=all_secrets,
            )

        assert_ok = item.get("assert_ok")
        if assert_ok is not None and not isinstance(assert_ok, bool):
            _batch_err(
                f"paso {idx} ({cmd}) 'assert_ok' debe ser boolean",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                secret_values=all_secrets,
            )

        err_buf = io.StringIO()
        out_buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(out_buf):
                parsed_args = parser.parse_args([cmd, *step_args])
        except SystemExit:
            msg = (err_buf.getvalue() or out_buf.getvalue() or f"argumentos invalidos en paso {idx}").strip()
            _batch_err(
                f"paso {idx} ({cmd}): {msg}",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                secret_values=all_secrets,
            )

        normalized.append({
            "n": idx,
            "kind": "leaf",
            "cmd": cmd,
            "depth": depth,
            "args": step_args,
            "raw": item,
            "parsed": parsed_args,
            "continue_on_error": bool(item.get("continue_on_error", False)),
            "assert_url_contains": asserts["assert_url_contains"],
            "assert_text": asserts["assert_text"],
            "assert_page_contains": asserts["assert_page_contains"],
            "assert_page_not_contains": asserts["assert_page_not_contains"],
            "assert_title_contains": asserts["assert_title_contains"],
            "assert_ok": assert_ok,
        })

    return normalized
