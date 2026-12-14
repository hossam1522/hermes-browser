"""Batch control-flow condition evaluation and foreach collection resolution."""
import json
import urllib.parse

from . import batch_eval as _batch_eval
from .batchvars import _redact_secret_text, _subst_template_str
from .input import with_page
from .snapshot import do_snapshot, load_snap
from .state import _snap_path


def _eval_control_expr(raw_expr, vars_map, loop_values, last_top_ok, secret_values=None):
    """Evaluate an if/while expression against live CDP state, vars, or last_top_ok."""
    expanded, err = _subst_template_str(
        raw_expr,
        vars_map,
        loop_vars=set(loop_values.keys()),
        loop_values=loop_values,
    )
    if err is not None:
        return False, str(raw_expr), err
    expr = expanded.strip()
    redacted_expr = _redact_secret_text(expr, secret_values, exact_short=secret_values)
    if expr == "prev_ok":
        res = bool(last_top_ok)
        return res, f"prev_ok -> {'true' if res else 'false'}", None

    op, arg = expr.split(":", 1)
    if op == "var_set":
        if arg in loop_values:
            res = bool(loop_values[arg])
        else:
            res = bool(vars_map.get(arg))
        return res, f"{redacted_expr} -> {'true' if res else 'false'}", None

    if op == "var_is":
        vname, expected = arg.split("=", 1)
        if vname in loop_values:
            lv = loop_values[vname]
            actual = str(lv.get("_primary", "")) if isinstance(lv, dict) else ("" if lv is None else str(lv))
        else:
            actual = vars_map.get(vname)
        res = (actual is not None) and (actual == expected)
        return res, f"{redacted_expr} -> {'true' if res else 'false'}", None

    need_url = op in ("url_contains", "url_is")
    need_title = op == "title_contains"
    need_text = op in ("page_contains", "page_not_contains")
    try:
        live = _batch_eval._batch_eval_live_state(need_url=need_url, need_title=need_title, need_text=need_text)
    except SystemExit as e:
        return False, redacted_expr, f"could not evaluate condition ({e})"
    except Exception as e:
        return False, redacted_expr, f"could not evaluate condition ({e})"

    if op == "url_contains":
        res = arg in live["url"]
    elif op == "url_is":
        res = live["url"] == arg
    elif op == "title_contains":
        res = arg in live["title"]
    elif op == "page_contains":
        res = arg in live["text"]
    elif op == "page_not_contains":
        res = arg not in live["text"]
    else:
        return False, redacted_expr, f"unknown condition expression: {redacted_expr}"
    return res, f"{redacted_expr} -> {'true' if res else 'false'}", None


def _load_or_take_snap_for_foreach():
    """Return latest snapshot.json, or capture one snapshot via CDP if none exists."""
    sp = _snap_path()
    if sp.exists():
        return load_snap()
    snap_out = {}

    def f(c):
        nonlocal snap_out
        snap_out = do_snapshot(c)

    with_page(f)
    return snap_out


def _normalize_foreach_item(val):
    """Normalize an item from list:/JSON var array to scalar string or dict with _primary."""
    if isinstance(val, dict):
        d = dict(val)
        if "_primary" not in d:
            d["_primary"] = str(d.get("href") or d.get("ref") or json.dumps(val, ensure_ascii=False))
        return d
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _resolve_foreach_items(st, vars_map, loop_values):
    """Resolve foreach collection once before the loop starts (snapshots/refs are frozen)."""
    coll_kind = st["coll_kind"]
    coll_arg = st["coll_arg"]
    lvars = set(loop_values.keys())

    if coll_kind in ("links", "refs"):
        try:
            snap = _load_or_take_snap_for_foreach()
        except SystemExit as e:
            return None, f"foreach {coll_kind} snapshot error: {e}"
        except Exception as e:
            return None, f"foreach {coll_kind} snapshot error: {e}"

        if coll_kind == "links":
            base_url = snap.get("url", "") or ""
            base_host = urllib.parse.urlparse(base_url).netloc.lower()
            same_host = not bool(st["all"])
            filter_str = None
            if st["filter"] is not None:
                filter_str, f_err = _subst_template_str(
                    st["filter"], vars_map, loop_vars=lvars, loop_values=loop_values,
                )
                if f_err is not None:
                    return None, f_err

            href_to_ref = {}
            for el in snap.get("elements") or []:
                if isinstance(el, dict) and el.get("tag") == "a" and el.get("href"):
                    ahref = urllib.parse.urljoin(base_url, str(el["href"]).strip()) if base_url else str(el["href"]).strip()
                    if ahref and ahref not in href_to_ref:
                        href_to_ref[ahref] = str(el.get("ref") or "")

            raw_links = snap.get("links")
            if raw_links is None:
                raw_links = [
                    {"text": e.get("name", ""), "href": e.get("href", "")}
                    for e in (snap.get("elements") or [])
                    if isinstance(e, dict) and e.get("tag") == "a" and e.get("href")
                ]

            seen = set()
            items = []
            for entry in raw_links:
                if not isinstance(entry, dict):
                    continue
                href = str(entry.get("href") or "").strip()
                if not href or href.lower().startswith("javascript:"):
                    continue
                abs_href = urllib.parse.urljoin(base_url, href) if base_url else href
                if abs_href in seen:
                    continue
                if same_host and base_host:
                    link_host = urllib.parse.urlparse(abs_href).netloc.lower()
                    if link_host != base_host:
                        continue
                if filter_str and filter_str not in abs_href:
                    continue
                seen.add(abs_href)
                items.append({
                    "href": abs_href,
                    "text": str(entry.get("text") or ""),
                    "ref": href_to_ref.get(abs_href, ""),
                    "_primary": abs_href,
                })
            return items, None

        # coll_kind == "refs"
        substr, r_err = _subst_template_str(
            coll_arg, vars_map, loop_vars=lvars, loop_values=loop_values,
        )
        if r_err is not None:
            return None, r_err
        needle = substr.lower()
        items = []
        for el in snap.get("elements") or []:
            if not isinstance(el, dict):
                continue
            name = str(el.get("name") or "")
            if needle in name.lower():
                ref = str(el.get("ref") or "")
                items.append({
                    "ref": ref,
                    "text": name,
                    "href": str(el.get("href") or ""),
                    "_primary": ref,
                })
        return items, None

    if coll_kind == "list":
        exp_list, l_err = _subst_template_str(
            coll_arg, vars_map, loop_vars=lvars, loop_values=loop_values,
        )
        if l_err is not None:
            return None, l_err
        try:
            parsed = json.loads(exp_list)
        except json.JSONDecodeError as e:
            return None, f"JSON invalido en foreach list: {e}"
        if not isinstance(parsed, list):
            return None, "foreach list debe ser un array JSON"
        return [_normalize_foreach_item(x) for x in parsed], None

    # coll_kind == "var"
    exp_val, v_err = _subst_template_str(
        coll_arg, vars_map, loop_vars=lvars, loop_values=loop_values,
    )
    if v_err is not None:
        return None, v_err
    stripped = exp_val.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [_normalize_foreach_item(x) for x in parsed], None
        except json.JSONDecodeError:
            pass
    if not stripped:
        return [], None
    return [part.strip() for part in exp_val.split(",") if part.strip()], None
