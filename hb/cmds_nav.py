"""Navigation, history, tab management, find/js/screenshot, and wait commands."""
import base64
import json
import sys
import time
import urllib.parse
from pathlib import Path

from . import cdp as _cdp
from .cdp import find_tab, page_id, resolve_active
from .collector import _collector_stop_if_target
from .input import _fail_wait, _with_dialogs, with_page
from .snapshot import do_snapshot, load_snap, wait_for, wait_netidle, wait_ready
from .state import (
    CDP,
    _emulate_path,
    _read_json,
    _state_dir,
    _write_json,
    clear_active,
    clear_ax,
    clear_frame,
    load_active,
    load_config,
    save_active,
)


def cmd_reload(args):
    clear_frame()
    clear_ax()
    def f(c):
        c.send("Page.reload", {"ignoreCache": bool(args.hard)})
        time.sleep(0.3)
        wait_ready(c, 20)
        s = do_snapshot(c)
        out = {"reloaded": True, "hard": bool(args.hard), "title": s["title"], "url": s["url"], "h1": s["h1"], "count": s["count"]}
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f, use_frame=False)


def _history_move(delta, label):
    clear_frame()
    clear_ax()
    def f(c):
        moved = False
        try:
            hist = c.send("Page.getNavigationHistory")
            cur = hist.get("currentIndex", -1)
            entries = hist.get("entries") or []
            target_idx = cur + delta
            if 0 <= target_idx < len(entries):
                c.send("Page.navigateToHistoryEntry", {"entryId": entries[target_idx]["id"]})
                moved = True
            else:
                s = do_snapshot(c)
                print(json.dumps({"ok": False, "action": label, "error": "sin historial disponible", "title": s["title"], "url": s["url"]}, ensure_ascii=False))
                sys.exit(1)
        except Exception as e:
            if isinstance(e, SystemExit):
                raise
            c.ev_top("history.back()" if delta < 0 else "history.forward()")
            moved = True
        if moved:
            time.sleep(0.3)
            wait_ready(c, 15)
        s = do_snapshot(c)
        out = {"ok": True, "action": label, "title": s["title"], "url": s["url"], "count": s["count"]}
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_back(args):
    _history_move(-1, "back")


def cmd_forward(args):
    _history_move(1, "forward")


def cmd_navigate(args):
    clear_frame()
    clear_ax()
    if not _cdp.pages():
        # No page yet: create one via the HTTP endpoint (PUT fallback for newer Chromium).
        try:
            _cdp.create_tab(args.url)
        except Exception as e:
            raise SystemExit(f"sin paginas y no se pudo crear una: {e}")
    def f(c):
        c.send("Page.navigate", {"url": args.url})
        wait_ready(c, 20)
        settled = None
        if getattr(args, "settle", False):
            settled, _ = wait_netidle(c, timeout=10, quiet_ms=2000)
        s = do_snapshot(c)
        out = {"title": s["title"], "url": s["url"], "h1": s["h1"], "count": s["count"]}
        if settled is not None:
            out["settled"] = bool(settled)
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_find(args):
    snap = load_snap()
    q = args.query.lower()
    hits = [e for e in snap["elements"] if q in e["name"].lower() or q in e["role"].lower()]
    print(json.dumps(hits, ensure_ascii=False, indent=1))


def cmd_js(args):
    def f(c):
        v = c.ev(args.expr)
        print(json.dumps(v, ensure_ascii=False, default=str)[:8000])
    with_page(f)


def cmd_screenshot(args):
    out = args.out or str(_state_dir() / "shot.png")
    def f(c):
        st = _read_json(_emulate_path(), {})
        pm = st.get("printmedia")
        if pm in ("print", "screen"):
            try:
                c.send("Emulation.setEmulatedMedia", {"media": pm})
            except Exception:
                pass
        params = {"format": "png"}
        if getattr(args, "full", False):
            params["captureBeyondViewport"] = True
        r = c.send("Page.captureScreenshot", params)
        out_p = Path(out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(base64.b64decode(r["data"]))
        print(out)
    with_page(f)


def format_tabs(ps, active_idx):
    return [
        {"index": i, "id": page_id(p), "title": p.get("title", ""), "url": p.get("url", ""), "active": i == active_idx}
        for i, p in enumerate(ps)
    ]


def cmd_tabs(args):
    ps = _cdp.pages()
    if not ps:
        print(json.dumps({"active": None, "tabs": []}, ensure_ascii=False))
        return
    active_idx, active_target = resolve_active(ps, persist=bool(load_active()))
    print(json.dumps({"active": page_id(active_target), "tabs": format_tabs(ps, active_idx)}, ensure_ascii=False))


def cmd_tab(args):
    clear_frame()
    clear_ax()
    ps = _cdp.pages()
    if not ps:
        raise SystemExit("no hay paginas abiertas en " + CDP)
    idx, target = find_tab(ps, args.target)
    tid = page_id(target)
    save_active(tid, idx)
    def f(c):
        wait_ready(c, 10)
        s = do_snapshot(c)
        print(json.dumps({"tab": idx, "id": tid, "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_newtab(args):
    clear_frame()
    clear_ax()
    cfg = load_config()
    dl_conf = (cfg.get("downloads") or {}).get("dir")
    if dl_conf:
        try:
            _cdp._apply_download_behavior(dl_conf, allow=True)
        except Exception:
            pass
    created = _cdp.create_tab(args.url)
    new_id = page_id(created) if isinstance(created, dict) else ""
    ps = _cdp.pages()
    if not ps:
        raise SystemExit("no se pudo abrir la nueva pestana en " + CDP)
    idx, target = None, None
    if new_id:
        for i, p in enumerate(ps):
            if page_id(p) == new_id:
                idx, target = i, p
                break
    if target is None:
        idx, target = len(ps) - 1, ps[-1]
    tid = page_id(target)
    save_active(tid, idx)
    def f(c):
        wait_ready(c, 20)
        s = do_snapshot(c)
        print(json.dumps({"id": tid, "index": idx, "title": s["title"], "url": s["url"], "h1": s["h1"], "count": s["count"]}, ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_closetab(args):
    ps = _cdp.pages()
    if not ps:
        raise SystemExit("no hay paginas abiertas en " + CDP)
    active_idx, active_target = resolve_active(ps, persist=bool(load_active()))
    if args.target is None:
        close_idx, target_to_close = active_idx, active_target
    else:
        close_idx, target_to_close = find_tab(ps, args.target)
    tid = page_id(target_to_close)
    st = _read_json(_emulate_path(), {})
    thr = st.get("throttle")
    if isinstance(thr, dict) and (thr.get("targetId") == tid or not thr.get("targetId")):
        st.pop("throttle", None)
        _write_json(_emulate_path(), st)
    if _cdp._is_real_runtime():
        _collector_stop_if_target(tid)
    try:
        _cdp.http_json(f"/json/close/{urllib.parse.quote(tid, safe='')}")
    except json.JSONDecodeError:
        pass
    rem = [p for p in _cdp.pages() if page_id(p) != tid]
    if not rem:
        clear_active()
        clear_frame()
        print(json.dumps({"closed": tid, "active": None, "tabs": []}, ensure_ascii=False))
        return
    if tid == page_id(active_target):
        clear_frame()
        save_active(tid, close_idx)
        new_idx, new_target = resolve_active(rem, persist=True)
    else:
        save_active(page_id(active_target), active_idx)
        new_idx, new_target = resolve_active(rem, persist=True)
    print(json.dumps({"closed": tid, "active": page_id(new_target), "tabs": format_tabs(rem, new_idx)}, ensure_ascii=False))


def cmd_wait(args):
    if args.kind not in ("load", "netidle") and args.value is None:
        raise SystemExit(f"wait {args.kind} requiere un valor")
    def f(c):
        ok, elapsed = wait_for(
            c, args.kind, args.value, args.timeout,
            visible=not args.any, quiet_ms=args.quiet_ms,
        )
        if not ok:
            _fail_wait(args.kind, args.value, elapsed)
        s = do_snapshot(c)
        out = {
            "ok": True,
            "kind": args.kind,
            "value": args.value,
            "waited_ms": int(round(elapsed * 1000)),
            "title": s["title"],
            "url": s["url"],
            "count": s["count"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)
