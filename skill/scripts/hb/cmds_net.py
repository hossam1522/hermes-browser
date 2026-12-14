"""Network capture merge helpers and cmd_net."""
import json
import sys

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
from .state import _net_config_path, _net_path, _read_json, _write_json

_NET_ALLOWED_KEYS = (
    "ts",
    "requestId",
    "method",
    "url",
    "type",
    "status",
    "mime",
    "encodedDataLength",
    "errorText",
    "canceled",
)


def _merge_net_entries(records, cap=_RING_CAP):
    """Merge Network lifecycle events by requestId, stripping headers/cookies/bodies, capped at `cap`."""
    by_id = {}
    order = []
    for rec in records:
        rid = str(rec.get("requestId") or "")
        if not rid:
            continue
        if rid not in by_id:
            by_id[rid] = {"requestId": rid}
            order.append(rid)
        cur = by_id[rid]
        for k in _NET_ALLOWED_KEYS:
            if k in rec and rec[k] not in (None, ""):
                if k == "ts" and "ts" in cur:
                    continue
                cur[k] = rec[k]
    if cap and len(order) > cap:
        order = order[-cap:]
    return [by_id[rid] for rid in order]


def _net_bodies_enabled():
    cfg = _read_json(_net_config_path(), {})
    return bool(cfg.get("bodies", False))


def _set_net_bodies_enabled(val):
    cfg = _read_json(_net_config_path(), {})
    cfg["bodies"] = bool(val)
    _write_json(_net_config_path(), cfg)


def cmd_net(args):
    subcmd = args.net_cmd
    if subcmd == "start":
        ps = _cdp.pages()
        _, target = resolve_active(ps)
        if _cdp._is_real_runtime():
            info = _ensure_collector(target)
            res = _collector_rpc(info, {
                "cmd": "configure",
                "targetId": page_id(target),
                "ws_url": target["webSocketDebuggerUrl"],
                "net": True,
                "bodies": _net_bodies_enabled(),
            })
            print(json.dumps({"ok": True, "capturing": True, "targetId": page_id(target), "file": str(_net_path()), "bodies": res.get("bodies", False)}, ensure_ascii=False))
        else:
            def f(c):
                c.send("Network.enable")
                print(json.dumps({"ok": True, "capturing": True, "targetId": page_id(target), "file": str(_net_path()), "bodies": _net_bodies_enabled()}, ensure_ascii=False))
            with_page(f, use_frame=False)
        return

    if subcmd == "stop":
        res = _collector_try_request({"cmd": "configure", "net": False})
        print(json.dumps({"ok": True, "capturing": False, "stopped_collector": bool(res and res.get("stopping"))}, ensure_ascii=False))
        return

    if subcmd == "clear":
        np = _net_path()
        if np.exists():
            np.write_text("", encoding="utf-8")
        _collector_try_request({"cmd": "clear_net"})
        print(json.dumps({"ok": True, "cleared": True, "file": str(np)}, ensure_ascii=False))
        return

    if subcmd == "bodies":
        mode = getattr(args, "mode", None)
        if mode is None:
            print(json.dumps({"ok": True, "bodies": _net_bodies_enabled()}, ensure_ascii=False))
            return
        val = (mode == "on")
        _set_net_bodies_enabled(val)
        _collector_try_request({"cmd": "configure", "bodies": val})
        print(json.dumps({"ok": True, "bodies": val}, ensure_ascii=False))
        return

    if subcmd == "body":
        if not _net_bodies_enabled():
            print(json.dumps({"ok": False, "requestId": args.request_id, "error": "net bodies desactivado; ejecuta 'hb net bodies on' primero"}, ensure_ascii=False))
            sys.exit(1)
        res = _collector_try_request({"cmd": "get_body", "requestId": args.request_id}, timeout=10.0)
        if res is None:
            def f(c):
                try:
                    r = c.send("Network.getResponseBody", {"requestId": args.request_id})
                    return {"ok": True, "body": r.get("body", ""), "base64Encoded": bool(r.get("base64Encoded"))}
                except Exception as e:
                    return {"ok": False, "error": str(e)}
            res = with_page(f, use_frame=False)
        if not res.get("ok"):
            print(json.dumps({"ok": False, "requestId": args.request_id, "error": res.get("error", "No data found")}, ensure_ascii=False))
            sys.exit(1)
        body = str(res.get("body", ""))
        truncated = len(body) > 8000
        out = {
            "ok": True,
            "requestId": args.request_id,
            "body": body[:8000],
            "base64": bool(res.get("base64Encoded")),
            "truncated": truncated,
        }
        print(json.dumps(out, ensure_ascii=False))
        return

    if subcmd == "list":
        merged = _merge_net_entries(_read_jsonl(_net_path()), cap=_RING_CAP)
        total = len(merged)
        entries = merged
        if getattr(args, "type", None):
            want_t = args.type.strip().lower()
            entries = [e for e in entries if str(e.get("type", "")).lower() == want_t]
        if getattr(args, "filter", None):
            q = args.filter.lower()
            entries = [
                e for e in entries
                if q in str(e.get("url", "")).lower()
                or q in str(e.get("method", "")).lower()
                or q in str(e.get("type", "")).lower()
                or q in str(e.get("mime", "")).lower()
                or q in str(e.get("errorText", "")).lower()
            ]
        limit = max(0, int(args.limit))
        if limit:
            entries = entries[-limit:]
        st = _collector_status()
        print(json.dumps({
            "count": len(entries),
            "total": total,
            "capturing": bool(st and st.get("net")),
            "bodies": _net_bodies_enabled(),
            "entries": entries,
        }, ensure_ascii=False))
