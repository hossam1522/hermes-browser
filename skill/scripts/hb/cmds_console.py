"""Console capture trimming/formatting helpers and cmd_console."""
import json

from . import cdp as _cdp
from .cdp import page_id, resolve_active
from .collector import (
    _RING_CAP,
    _collector_rpc,
    _collector_status,
    _collector_try_request,
    _ensure_collector,
    _read_jsonl,
)
from .input import with_page
from .state import _console_path


def _trim_console_entries(entries, cap=_RING_CAP):
    if cap and len(entries) > cap:
        return entries[-cap:]
    return entries


def _format_console_args(args_list):
    parts = []
    for a in args_list or []:
        if not isinstance(a, dict):
            parts.append(str(a)[:500])
            continue
        if "value" in a:
            v = a["value"]
            parts.append(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
        elif "description" in a:
            parts.append(str(a["description"]))
        else:
            parts.append(str(a.get("type", "")))
    return " ".join(parts)[:2000]


def cmd_console(args):
    action = "clear" if args.clear else (args.action or "list")
    if action == "start":
        ps = _cdp.pages()
        _, target = resolve_active(ps)
        if _cdp._is_real_runtime():
            info = _ensure_collector(target)
            _collector_rpc(info, {
                "cmd": "configure",
                "targetId": page_id(target),
                "ws_url": target["webSocketDebuggerUrl"],
                "console": True,
            })
        else:
            def f(c):
                c.send("Runtime.enable")
                c.send("Log.enable")
            with_page(f, use_frame=False)
        print(json.dumps({"ok": True, "capturing": True, "targetId": page_id(target), "file": str(_console_path())}, ensure_ascii=False))
        return

    if action == "stop":
        res = _collector_try_request({"cmd": "configure", "console": False})
        print(json.dumps({"ok": True, "capturing": False, "stopped_collector": bool(res and res.get("stopping"))}, ensure_ascii=False))
        return

    if action == "clear":
        cp = _console_path()
        if cp.exists():
            cp.write_text("", encoding="utf-8")
        _collector_try_request({"cmd": "clear_console"})
        print(json.dumps({"ok": True, "cleared": True, "file": str(cp)}, ensure_ascii=False))
        return

    cp = _console_path()
    all_entries = _trim_console_entries(_read_jsonl(cp), cap=_RING_CAP)
    total = len(all_entries)
    limit = max(0, int(args.limit))
    entries = all_entries[-limit:] if limit else all_entries
    st = _collector_status()
    print(json.dumps({
        "count": len(entries),
        "total": total,
        "capturing": bool(st and st.get("console")),
        "entries": entries,
    }, ensure_ascii=False))
