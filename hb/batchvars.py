"""Batch constants, regexes, variable loading/expansion, and secret redaction."""
import json
import os
import re
import shlex
import sys
from pathlib import Path


_BATCH_MAX_STEPS = 50
_BATCH_MAX_DEPTH = 3
_BATCH_FOREACH_DEFAULT_MAX = 20
_BATCH_FOREACH_HARD_CAP = 50
_BATCH_WHILE_DEFAULT_MAX = 5
_BATCH_WHILE_HARD_CAP = 20
_BATCH_SUBSTEP_BUDGET = 500
_BATCH_CONTROL_KEYS = frozenset({"if", "foreach", "while"})
_BATCH_EXPR_OPS = frozenset({
    "url_contains",
    "url_is",
    "title_contains",
    "page_contains",
    "page_not_contains",
    "var_set",
    "var_is",
})
_BATCH_SUMMARY_CAP = 600
_BATCH_BANNED_CMDS = frozenset({"batch", "_collector", "replay", "plan"})
_BATCH_SKIP_KEYS = frozenset({
    "elements", "nodes", "entries", "requests", "cookies",
    "local", "session", "postData", "body", "headers",
    "links", "images", "options", "tabs", "records", "traceEvents",
})
_BATCH_SECRET_VALUE_CMDS = frozenset({"fill", "storage", "cookies", "cookie-set"})
_BATCH_SINGLE_REF_CMDS = frozenset({
    "click", "type", "fill", "check", "uncheck", "select",
    "options", "choose", "press", "hover", "upload", "attr", "tap", "swipe",
})
_BATCH_PAIR_REF_CMDS = frozenset({"drag", "touchmove"})
_BATCH_ASSERT_STR_KEYS = (
    "assert_url_contains",
    "assert_text",
    "assert_page_contains",
    "assert_page_not_contains",
    "assert_title_contains",
)
_REF_RE = re.compile(r"^e\d+$")
_ROLE_HINT_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
_VAR_REF_RE = re.compile(r"\$\$([A-Za-z0-9_.]+)|\$(prev|[1-9][0-9]*)\.([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_VAR_RE = re.compile(r"(?:PASS|SECRET|TOKEN|KEY|AUTH)", re.IGNORECASE)
_PLAN_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _redact_secret_text(text, secret_values, exact_short=None):
    """Replace secret values with '***' in printed errors or redacted summaries."""
    if not isinstance(text, str) or not text or not secret_values:
        return text
    out = text
    for sv in sorted(secret_values, key=len, reverse=True):
        if not sv:
            continue
        if len(sv) >= 3:
            out = out.replace(sv, "***")
        elif exact_short and sv in exact_short:
            out = re.sub(r"(?<=['\"\s=:])" + re.escape(sv) + r"(?=['\"\s,;]|$)", "***", out)
    return out


def _redact_secret_obj(obj, secret_values, exact_short=None):
    """Recursively redact secret values across strings in dicts and lists."""
    if not secret_values:
        return obj
    if isinstance(obj, str):
        return _redact_secret_text(obj, secret_values, exact_short=exact_short)
    if isinstance(obj, list):
        return [_redact_secret_obj(v, secret_values, exact_short=exact_short) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_secret_obj(v, secret_values, exact_short=exact_short) for k, v in obj.items()}
    return obj


def _batch_err(msg, exit_code=1, secret_values=None, **extra):
    if secret_values:
        msg = _redact_secret_text(msg, secret_values, exact_short=secret_values)
        extra = _redact_secret_obj(extra, secret_values, exact_short=secret_values)
    out = {"ok": False, "error": msg, **extra}
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(exit_code)


def _validate_plan_name(name):
    """Validate reusable plan name against [a-zA-Z0-9_-]{1,64} (no traversal)."""
    if (
        not isinstance(name, str)
        or ".." in name
        or "/" in name
        or "\\" in name
        or not _PLAN_NAME_RE.match(name)
    ):
        _batch_err(f"nombre de plan invalido (usa [a-zA-Z0-9_-]{{1,64}}): {name}")
    return name


def _coerce_var_value(key, val):
    """Coerce scalar JSON value from --vars-file to string."""
    if isinstance(val, str):
        return val
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if val is None:
        return ""
    _batch_err(f"--vars-file debe ser un objeto plano; clave '{key}' no es escalar ({type(val).__name__})")


def _load_batch_vars(vars_cli=None, vars_file=None, use_env=False, stdin_used=False):
    """Load variables with priority: --var > --vars-file > process env (if --env)."""
    file_vars = {}
    if vars_file is not None:
        if vars_file == "-":
            if stdin_used:
                _batch_err("no se puede usar '-' para el plan y --vars-file a la vez")
            raw_txt = sys.stdin.read()
        else:
            vf = Path(vars_file)
            if not vf.is_file():
                _batch_err(f"archivo --vars-file no encontrado: {vars_file}")
            raw_txt = vf.read_text(encoding="utf-8")
        try:
            data = json.loads(raw_txt)
        except json.JSONDecodeError as e:
            _batch_err(f"JSON invalido en --vars-file: {e}")
        if not isinstance(data, dict):
            _batch_err("--vars-file debe contener un objeto JSON plano")
        for k, v in data.items():
            if not isinstance(k, str) or not _ENV_VAR_NAME_RE.match(k):
                _batch_err(f"nombre de variable invalido en --vars-file: {k}")
            file_vars[k] = _coerce_var_value(k, v)

    cli_vars = {}
    for item in (vars_cli or []):
        if "=" not in item:
            _batch_err(f"--var invalido (espera NAME=value): {item}")
        k, v = item.split("=", 1)
        if not _ENV_VAR_NAME_RE.match(k):
            _batch_err(f"nombre de variable invalido en --var: {k}")
        cli_vars[k] = v

    vars_map = dict(os.environ) if use_env else {}
    vars_map.update(file_vars)
    vars_map.update(cli_vars)

    secret_values = set()
    for src in (file_vars, cli_vars):
        for k, v in src.items():
            if _SECRET_VAR_RE.search(k) and isinstance(v, str) and v != "":
                secret_values.add(v)
    return vars_map, secret_values


def _subst_template_str(
    text,
    vars_map,
    redact_secrets=False,
    missing_out=None,
    used_secrets_out=None,
    placeholder_missing=None,
    loop_vars=None,
    loop_values=None,
):
    """Expand ${NAME} and ${NAME:-default} with $${NAME} escape; return (result, error_or_none)."""
    if not isinstance(text, str) or "$" not in text:
        return text, None

    out = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "$":
            nxt = text.find("$", i)
            if nxt == -1:
                out.append(text[i:])
                break
            out.append(text[i:nxt])
            i = nxt
            continue

        if text.startswith("$$${", i):
            out.append("$")
            i += 2
            continue
        if text.startswith("$${", i):
            out.append("${")
            i += 3
            continue
        if text.startswith("${", i):
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                j += 1
            if depth != 0:
                return None, "unclosed '${' in variable expression"

            inner = text[i + 2 : j - 1]
            if ":-" in inner:
                raw_name, default_val = inner.split(":-", 1)
            else:
                raw_name, default_val = inner, None

            if "." in raw_name:
                base_name, attr_name = raw_name.split(".", 1)
                if not _ENV_VAR_NAME_RE.match(base_name) or not _ENV_VAR_NAME_RE.match(attr_name):
                    return None, f"invalid variable syntax: ${{{inner}}}"
            else:
                base_name, attr_name = raw_name, None
                if not _ENV_VAR_NAME_RE.match(base_name):
                    return None, f"invalid variable syntax: ${{{inner}}}"

            in_loop_scope = (
                (loop_values is not None and base_name in loop_values)
                or (loop_vars is not None and base_name in loop_vars)
            )
            if attr_name is not None and not in_loop_scope:
                return None, f"invalid variable syntax: ${{{inner}}}"

            if loop_values is not None and base_name in loop_values:
                lval = loop_values[base_name]
                if attr_name is None:
                    if isinstance(lval, dict):
                        val = str(lval.get("_primary", json.dumps(lval, ensure_ascii=False)))
                    else:
                        val = "" if lval is None else str(lval)
                    out.append(val)
                else:
                    if isinstance(lval, dict) and attr_name in lval and attr_name != "_primary":
                        av = lval[attr_name]
                        out.append("" if av is None else str(av))
                    elif default_val is not None:
                        out.append(default_val)
                    else:
                        return None, f"unresolved loop attribute '${{{raw_name}}}'"
                i = j
                continue

            if loop_vars is not None and base_name in loop_vars:
                if placeholder_missing is not None:
                    out.append(placeholder_missing)
                else:
                    out.append(f"${{{inner}}}")
                i = j
                continue

            name = base_name
            is_secret = bool(_SECRET_VAR_RE.search(name))
            if name in vars_map:
                val = vars_map[name]
                if is_secret and used_secrets_out is not None and val != "":
                    used_secrets_out.add(val)
                out.append("***" if (redact_secrets and is_secret) else val)
            elif default_val is not None:
                if is_secret and used_secrets_out is not None and default_val != "":
                    used_secrets_out.add(default_val)
                out.append("***" if (redact_secrets and is_secret) else default_val)
            else:
                if missing_out is not None and name not in missing_out:
                    missing_out.append(name)
                if placeholder_missing is not None:
                    out.append(placeholder_missing)
                else:
                    out.append(f"${{{inner}}}")
            i = j
            continue

        out.append("$")
        i += 1

    return "".join(out), None


def _batch_expand_step_env(
    item,
    idx,
    vars_map,
    redact_secrets=False,
    placeholder_missing=None,
    secret_values=None,
    loop_vars=None,
    loop_values=None,
):
    """Expand ${VAR} in a step's run/cmd/args/assert fields; returns (cmd, step_args, asserts, step_secrets)."""
    step_secrets = set()

    def _sub(s):
        res, err = _subst_template_str(
            s,
            vars_map,
            redact_secrets=redact_secrets,
            used_secrets_out=step_secrets,
            placeholder_missing=placeholder_missing,
            loop_vars=loop_vars,
            loop_values=loop_values,
        )
        if err is not None:
            _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
        return res

    if "run" in item:
        run_str = item.get("run")
        if not isinstance(run_str, str) or not run_str.strip():
            _batch_err(f"paso {idx} tiene 'run' vacio o invalido", step=idx, secret_values=secret_values)
        expanded_run = _sub(run_str)
        try:
            tokens = shlex.split(expanded_run)
        except ValueError as e:
            _batch_err(f"paso {idx} error shlex en 'run': {e}", step=idx, secret_values=secret_values)
        if not tokens:
            _batch_err(f"paso {idx} 'run' vacio", step=idx, secret_values=secret_values)
        cmd = tokens[0]
        step_args = tokens[1:]
    elif "cmd" in item:
        raw_cmd = item.get("cmd")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            _batch_err(f"paso {idx} tiene 'cmd' vacio o invalido", step=idx, secret_values=secret_values)
        cmd = _sub(raw_cmd).strip()
        raw_args = item.get("args", [])
        if raw_args is None:
            raw_args = []
        if not isinstance(raw_args, list):
            _batch_err(f"paso {idx} ({cmd}) 'args' debe ser una lista", step=idx, cmd=cmd, secret_values=secret_values)
        step_args = []
        for a in raw_args:
            if a is None or isinstance(a, (dict, list)):
                _batch_err(f"paso {idx} ({cmd}) argumento invalido en 'args'", step=idx, cmd=cmd, secret_values=secret_values)
            step_args.append(_sub(str(a)))
    else:
        _batch_err(f"paso {idx} debe incluir 'cmd' o 'run'", step=idx, secret_values=secret_values)

    asserts = {}
    for ak in _BATCH_ASSERT_STR_KEYS:
        av = item.get(ak)
        if av is not None and not isinstance(av, str):
            _batch_err(f"paso {idx} ({cmd}) '{ak}' debe ser string", step=idx, cmd=cmd, secret_values=secret_values)
        asserts[ak] = _sub(av) if isinstance(av, str) else None

    return cmd, step_args, asserts, step_secrets
