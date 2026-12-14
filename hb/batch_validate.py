"""Batch preflight variable scanning and control-flow expression validation."""
import json

from .batchvars import (
    _BATCH_ASSERT_STR_KEYS,
    _BATCH_EXPR_OPS,
    _BATCH_MAX_STEPS,
    _ENV_VAR_NAME_RE,
    _batch_err,
    _subst_template_str,
)


def _batch_preflight_block(raw_steps, vars_map, secret_values, missing, depth=0, loop_vars=frozenset()):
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

    for idx, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            continue
        to_scan = []
        if "if" in item:
            if isinstance(item.get("if"), str):
                to_scan.append(item["if"])
            for ak in _BATCH_ASSERT_STR_KEYS:
                if isinstance(item.get(ak), str):
                    to_scan.append(item[ak])
            for s in to_scan:
                _res, err = _subst_template_str(
                    s, vars_map, missing_out=missing, used_secrets_out=secret_values, loop_vars=loop_vars,
                )
                if err is not None:
                    _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
            if isinstance(item.get("then"), list):
                _batch_preflight_block(item["then"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=loop_vars)
            if isinstance(item.get("else"), list):
                _batch_preflight_block(item["else"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=loop_vars)
            continue

        if "foreach" in item:
            if isinstance(item.get("foreach"), str):
                to_scan.append(item["foreach"])
            if isinstance(item.get("filter"), str):
                to_scan.append(item["filter"])
            for s in to_scan:
                _res, err = _subst_template_str(
                    s, vars_map, missing_out=missing, used_secrets_out=secret_values, loop_vars=loop_vars,
                )
                if err is not None:
                    _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
            as_name = item.get("as", "item")
            child_loop_vars = loop_vars | ({as_name, "index"} if isinstance(as_name, str) and _ENV_VAR_NAME_RE.match(as_name) else {"index"})
            if isinstance(item.get("do"), list):
                _batch_preflight_block(item["do"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=child_loop_vars)
            continue

        if "while" in item:
            if isinstance(item.get("while"), str):
                to_scan.append(item["while"])
            for s in to_scan:
                _res, err = _subst_template_str(
                    s, vars_map, missing_out=missing, used_secrets_out=secret_values, loop_vars=loop_vars,
                )
                if err is not None:
                    _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
            if isinstance(item.get("do"), list):
                _batch_preflight_block(item["do"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=loop_vars)
            continue

        if isinstance(item.get("run"), str):
            to_scan.append(item["run"])
        if isinstance(item.get("cmd"), str):
            to_scan.append(item["cmd"])
        raw_args = item.get("args")
        if isinstance(raw_args, list):
            for a in raw_args:
                if a is not None and not isinstance(a, (dict, list)):
                    to_scan.append(str(a))
        for ak in _BATCH_ASSERT_STR_KEYS:
            if isinstance(item.get(ak), str):
                to_scan.append(item[ak])

        for s in to_scan:
            _res, err = _subst_template_str(
                s,
                vars_map,
                missing_out=missing,
                used_secrets_out=secret_values,
                loop_vars=loop_vars,
            )
            if err is not None:
                _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)


def _batch_preflight_vars(raw_steps, vars_map, secret_values, allow_missing=False):
    """Scan entire plan (including control blocks) for ${...} syntax errors and missing required variables."""
    missing = []
    _batch_preflight_block(raw_steps, vars_map, secret_values, missing, depth=0, loop_vars=frozenset())
    if missing and not allow_missing:
        _batch_err(
            f"missing vars: [{','.join(missing)}]",
            exit_code=2,
            secret_values=secret_values,
            missing=missing,
        )


def _validate_control_expr(
    raw_expr,
    idx,
    vars_map,
    placeholder_missing=None,
    secret_values=None,
    loop_vars=None,
    context_label="if",
):
    """Validate a control-flow condition expression before execution (exit 2 on invalid)."""
    if not isinstance(raw_expr, str) or not raw_expr.strip():
        _batch_err(
            f"paso {idx} ({context_label}): expresion vacia o invalida",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    raw_stripped = raw_expr.strip()
    if raw_stripped == "prev_ok":
        return {"op": "prev_ok", "arg": "", "raw": raw_expr}

    expanded, err = _subst_template_str(
        raw_expr,
        vars_map or {},
        used_secrets_out=secret_values,
        placeholder_missing=placeholder_missing,
        loop_vars=loop_vars,
    )
    if err is not None:
        _batch_err(f"paso {idx} ({context_label}): {err}", exit_code=2, step=idx, secret_values=secret_values)

    text = expanded.strip()
    if ":" not in raw_stripped:
        _batch_err(
            f"paso {idx} ({context_label}): expresion desconocida '{raw_expr}'",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    raw_op, raw_arg = raw_stripped.split(":", 1)
    if raw_op not in _BATCH_EXPR_OPS:
        _batch_err(
            f"paso {idx} ({context_label}): expresion desconocida '{raw_expr}'",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    _op, arg = text.split(":", 1)
    if raw_op == "var_set":
        if not _ENV_VAR_NAME_RE.match(arg):
            _batch_err(
                f"paso {idx} ({context_label}): nombre de variable invalido en var_set: '{arg}'",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
    elif raw_op == "var_is":
        if "=" not in raw_arg:
            _batch_err(
                f"paso {idx} ({context_label}): var_is requiere NAME=val: '{raw_expr}'",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        vname, _vval = arg.split("=", 1)
        if not _ENV_VAR_NAME_RE.match(vname):
            _batch_err(
                f"paso {idx} ({context_label}): nombre de variable invalido en var_is: '{vname}'",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
    elif raw_arg == "":
        _batch_err(
            f"paso {idx} ({context_label}): argumento vacio en '{raw_expr}'",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    return {"op": raw_op, "arg": arg, "raw": raw_expr}


def _validate_foreach_collection(
    item,
    idx,
    vars_map,
    placeholder_missing=None,
    secret_values=None,
    loop_vars=None,
):
    """Validate foreach collection spec and options before execution (exit 2 on invalid)."""
    raw_coll = item.get("foreach")
    if not isinstance(raw_coll, str) or not raw_coll.strip():
        _batch_err(
            f"paso {idx} (foreach): 'foreach' debe ser un string no vacio",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    coll_str = raw_coll.strip()
    flt = item.get("filter")
    if flt is not None and not isinstance(flt, str):
        _batch_err(
            f"paso {idx} (foreach): 'filter' debe ser string",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    if isinstance(flt, str):
        _f_exp, f_err = _subst_template_str(
            flt, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if f_err is not None:
            _batch_err(f"paso {idx} (foreach): {f_err}", exit_code=2, step=idx, secret_values=secret_values)
    all_flag = item.get("all", False)
    if not isinstance(all_flag, bool):
        _batch_err(
            f"paso {idx} (foreach): 'all' debe ser boolean",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )

    if coll_str == "links":
        return "links", ""
    if coll_str.startswith("refs:"):
        substr = coll_str[5:]
        if not substr:
            _batch_err(
                f"paso {idx} (foreach): 'refs:' requiere substring no vacio",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        _r_exp, r_err = _subst_template_str(
            substr, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if r_err is not None:
            _batch_err(f"paso {idx} (foreach): {r_err}", exit_code=2, step=idx, secret_values=secret_values)
        return "refs", substr
    if coll_str.startswith("list:"):
        raw_list = coll_str[5:]
        exp_list, l_err = _subst_template_str(
            raw_list, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if l_err is not None:
            _batch_err(f"paso {idx} (foreach): {l_err}", exit_code=2, step=idx, secret_values=secret_values)
        try:
            parsed = json.loads(exp_list)
        except json.JSONDecodeError as e:
            _batch_err(
                f"paso {idx} (foreach): JSON invalido en 'list:': {e}",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        if not isinstance(parsed, list):
            _batch_err(
                f"paso {idx} (foreach): 'list:' debe ser un array JSON",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        return "list", raw_list
    if coll_str.startswith("${") and coll_str.endswith("}"):
        _v_exp, v_err = _subst_template_str(
            coll_str, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if v_err is not None:
            _batch_err(f"paso {idx} (foreach): {v_err}", exit_code=2, step=idx, secret_values=secret_values)
        return "var", coll_str

    _batch_err(
        f"paso {idx} (foreach): coleccion desconocida '{raw_coll}'",
        exit_code=2,
        step=idx,
        secret_values=secret_values,
    )


def _validate_loop_max(item, idx, label, default_val, hard_cap, secret_values=None):
    raw_max = item.get("max", default_val)
    if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
        _batch_err(
            f"paso {idx} ({label}): 'max' debe ser entero >= 1 (recibido: {raw_max!r})",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    if raw_max > hard_cap:
        _batch_err(
            f"paso {idx} ({label}): max={raw_max} supera el limite ({hard_cap})",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    return raw_max
