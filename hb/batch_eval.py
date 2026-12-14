"""Batch variable substitution, summary compaction/extraction, and step assertions."""
import json

from .batchvars import (
    _BATCH_SECRET_VALUE_CMDS,
    _BATCH_SKIP_KEYS,
    _BATCH_SUMMARY_CAP,
    _VAR_REF_RE,
)
from .input import with_page
from .refs import _ASSERT_NEEDLE_CAP
from .state import _read_json, _snap_path


def _batch_subst_vars(step_args, results, prev_entry=None):
    """Substitute $prev.<key> and $<n>.<key> references using prior step summaries."""
    if not step_args or not any("$" in a for a in step_args):
        return list(step_args), None

    out_args = []
    for raw_arg in step_args:
        if "$" not in raw_arg:
            out_args.append(raw_arg)
            continue

        err_msg = None

        def _repl(m):
            nonlocal err_msg
            if err_msg is not None:
                return m.group(0)
            if m.group(1) is not None:
                return "$" + m.group(1)
            src = m.group(2)
            path = m.group(3)
            if src == "prev":
                target_entry = prev_entry if prev_entry is not None else (results[-1] if results else None)
                if not target_entry:
                    err_msg = f"variable no resuelta: $prev.{path} (sin paso previo)"
                    return m.group(0)
                cur = target_entry.get("summary", {})
            else:
                idx = int(src)
                if idx < 1 or idx > len(results):
                    err_msg = f"variable no resuelta: ${src}.{path} (paso {idx} no ejecutado)"
                    return m.group(0)
                cur = results[idx - 1].get("summary", {})

            for seg in path.split("."):
                if isinstance(cur, dict) and seg in cur:
                    cur = cur[seg]
                elif isinstance(cur, list) and seg.isdigit() and 0 <= int(seg) < len(cur):
                    cur = cur[int(seg)]
                else:
                    err_msg = f"variable no resuelta: ${src}.{path}"
                    return m.group(0)

            if cur is None:
                return ""
            if isinstance(cur, bool):
                return "true" if cur else "false"
            if isinstance(cur, (dict, list)):
                return json.dumps(cur, ensure_ascii=False)
            return str(cur)

        new_arg = _VAR_REF_RE.sub(_repl, raw_arg)
        if err_msg is not None:
            return None, err_msg
        out_args.append(new_arg)

    return out_args, None


def _batch_cap_summary(summary, limit=_BATCH_SUMMARY_CAP):
    s = json.dumps(summary, ensure_ascii=False)
    if len(s) <= limit:
        return summary

    # First trim list fields (e.g. matches, candidates, suggestions) while preserving ok/count.
    for list_key in ("matches", "items", "in_view_refs", "dialogs", "names", "candidates", "suggestions"):
        val = summary.get(list_key)
        while isinstance(val, list) and len(val) > 1 and len(json.dumps(summary, ensure_ascii=False)) > limit:
            val.pop()
            summary["truncated"] = True
        if isinstance(val, list) and len(json.dumps(summary, ensure_ascii=False)) > limit:
            summary.pop(list_key, None)
            summary["truncated"] = True

    # Next trim long string values.
    while len(json.dumps(summary, ensure_ascii=False)) > limit:
        str_keys = [k for k, v in summary.items() if isinstance(v, str) and len(v) > 24]
        if not str_keys:
            break
        k = max(str_keys, key=lambda key: len(summary[key]))
        cur = summary[k]
        excess = len(json.dumps(summary, ensure_ascii=False)) - limit
        new_len = max(16, len(cur) - excess - 6)
        summary[k] = cur[:new_len] + "..."

    # Last resort: drop secondary keys while keeping ok/error/title/url/count/ref metadata.
    keep = {
        "ok", "error", "reason", "candidates", "suggestions", "resolved", "healed",
        "title", "url", "count", "filled", "clicked", "text", "output",
    }
    for k in [key for key in list(summary.keys()) if key not in keep]:
        if len(json.dumps(summary, ensure_ascii=False)) <= limit:
            break
        summary.pop(k, None)

    return summary


def _batch_extract_summary(cmd, stdout_text, stderr_text, step_code, step_exc):
    step_ok = (step_code == 0) and (step_exc is None)
    lines = [ln.strip() for ln in (stdout_text or "").splitlines() if ln.strip()]
    parsed = None
    if lines:
        raw_out = "\n".join(lines)
        try:
            parsed = json.loads(raw_out)
        except Exception:
            try:
                parsed = json.loads(lines[-1])
            except Exception:
                parsed = None

    if isinstance(parsed, dict):
        summary = {}
        for k, v in parsed.items():
            if k in _BATCH_SKIP_KEYS or k == "values":
                continue
            if k == "value" and cmd in _BATCH_SECRET_VALUE_CMDS:
                continue
            if isinstance(v, dict):
                compact_d = {dk: dv for dk, dv in v.items() if not isinstance(dv, (dict, list))}
                if compact_d:
                    summary[k] = compact_d
            elif isinstance(v, list):
                if k in ("matches", "dialogs", "in_view_refs", "names", "candidates", "suggestions"):
                    summary[k] = v[:10] if k == "candidates" else v[:5]
                else:
                    summary[f"{k}_count"] = len(v)
            else:
                summary[k] = v
        summary["ok"] = (bool(summary["ok"]) and step_ok) if "ok" in summary else step_ok
    elif isinstance(parsed, list):
        compact_items = []
        for item in parsed[:10]:
            if isinstance(item, dict):
                compact = {k: item[k] for k in ("ref", "role", "name", "tag", "id", "href", "type") if item.get(k)}
                compact_items.append(compact or item)
            else:
                compact_items.append(item)
        summary = {"ok": step_ok, "count": len(parsed), "matches": compact_items}
        if len(parsed) > len(compact_items):
            summary["truncated"] = True
    elif lines and parsed is not None:
        summary = {"ok": step_ok, "result": parsed}
    else:
        summary = {"ok": step_ok}
        txt = (stdout_text or "").strip()
        if txt:
            summary["text" if cmd == "text" else "output"] = txt[:450]

    if not step_ok and "error" not in summary:
        err_msg = step_exc or (stderr_text or "").strip() or (stdout_text or "").strip() or f"exit {step_code}"
        summary["error"] = err_msg[:300]

    return _batch_cap_summary(summary)


def _trunc_needle(needle, limit=_ASSERT_NEEDLE_CAP):
    s = str(needle)
    if len(s) <= limit:
        return s
    return s[:limit - 3] + "..."


def _batch_eval_live_state(need_url=False, need_title=False, need_text=False):
    """Evaluate location.href, document.title, and/or document.body.innerText via live CDP."""
    out = {"url": "", "title": "", "text": ""}

    def f(c):
        if need_url:
            uval = c.ev("location.href || ''")
            out["url"] = "" if uval is None else str(uval)
        if need_title:
            tval = c.ev("document.title || ''")
            out["title"] = "" if tval is None else str(tval)
        if need_text:
            val = c.ev("(document.body && document.body.innerText) || ''")
            out["text"] = "" if val is None else str(val)

    with_page(f)
    return out


def _batch_eval_live_page(need_text, need_title):
    """Evaluate document.body.innerText and/or document.title via live CDP Runtime.evaluate."""
    live = _batch_eval_live_state(need_url=False, need_title=need_title, need_text=need_text)
    return live["text"], live["title"]


def _batch_eval_asserts(st, summary, raw_step_ok, last_url):
    """Evaluate step assertions; return (final_ok, assert_reason_or_none)."""
    assert_ok = st.get("assert_ok")
    assert_url = st.get("assert_url_contains")
    assert_text = st.get("assert_text")
    assert_page_contains = st.get("assert_page_contains")
    assert_page_not_contains = st.get("assert_page_not_contains")
    assert_title_contains = st.get("assert_title_contains")

    if assert_ok is False:
        if raw_step_ok:
            return False, "assert failed: expected ok=false, got ok=true"
        effective_ok = True
    elif assert_ok is True:
        if not raw_step_ok:
            return False, "assert failed: expected ok=true, got ok=false"
        effective_ok = True
    else:
        if not raw_step_ok:
            return False, None
        effective_ok = True

    if assert_url is not None:
        cur_url = summary.get("url")
        if not isinstance(cur_url, str):
            cur_url = last_url or str(_read_json(_snap_path(), {}).get("url", "") or "")
        if assert_url not in cur_url:
            return False, f"assert failed: url '{cur_url}' does not contain '{assert_url}'"

    if assert_text is not None:
        hay_parts = []
        for tk in ("text", "title", "h1", "output", "result", "name"):
            tv = summary.get(tk)
            if isinstance(tv, str) and tv:
                hay_parts.append(tv)
            elif tv is not None and not isinstance(tv, (dict, list, bool)):
                hay_parts.append(str(tv))
        if not any(assert_text in part for part in hay_parts):
            return False, f"assert failed: text '{assert_text}' not found in summary"

    need_text = (assert_page_contains is not None) or (assert_page_not_contains is not None)
    need_title = assert_title_contains is not None
    if need_text or need_title:
        try:
            page_text, page_title = _batch_eval_live_page(need_text, need_title)
        except SystemExit as e:
            return False, f"assert failed: could not evaluate page ({e})"
        except Exception as e:
            return False, f"assert failed: could not evaluate page ({e})"

        if assert_page_contains is not None and assert_page_contains not in page_text:
            return False, f"assert failed: page does not contain '{_trunc_needle(assert_page_contains)}'"
        if assert_page_not_contains is not None and assert_page_not_contains in page_text:
            return False, f"assert failed: page contains '{_trunc_needle(assert_page_not_contains)}'"
        if assert_title_contains is not None and assert_title_contains not in page_title:
            return False, f"assert failed: title '{page_title}' does not contain '{_trunc_needle(assert_title_contains)}'"

    return effective_ok, None
