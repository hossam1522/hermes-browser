"""Download directory configuration, triggering, and listing commands."""
import json
import sys
import time
from pathlib import Path

from . import cdp as _cdp
from .cdp import page_id, resolve_active
from .collector import (
    _collector_rpc,
    _collector_status,
    _collector_try_request,
    _ensure_collector,
)
from .input import _with_dialogs, click_xy, with_page
from .snapshot import find_el, load_snap
from .state import _default_downloads_dir, _downloads_dir, load_config, save_config


def _is_partial_dl(name):
    return name.endswith((".crdownload", ".tmp", ".part")) or name.startswith(".com.google.Chrome.")


def _dir_file_snapshot(dl_dir):
    snap = {}
    if not dl_dir.is_dir():
        return snap
    for p in dl_dir.iterdir():
        if p.is_file() and not _is_partial_dl(p.name):
            try:
                st = p.stat()
                snap[p.name] = (st.st_size, st.st_mtime_ns)
            except OSError:
                continue
    return snap


def _wait_for_new_download(dl_dir, before, timeout=10.0):
    """Poll download directory (and collector if running) until a new completed file appears."""
    t0 = time.monotonic()
    deadline = t0 + max(0.2, float(timeout))
    last_candidate = None
    last_size = -1
    while time.monotonic() < deadline:
        partials = [p.name for p in dl_dir.iterdir() if p.is_file() and _is_partial_dl(p.name)] if dl_dir.is_dir() else []
        now_snap = _dir_file_snapshot(dl_dir)
        changed = [name for name, sig in now_snap.items() if before.get(name) != sig]
        if changed and not partials:
            # Pick newest modified file among changed entries
            best_p = max((dl_dir / n for n in changed), key=lambda p: p.stat().st_mtime_ns)
            sz = best_p.stat().st_size
            if last_candidate == best_p and sz == last_size:
                return best_p, sz, time.monotonic() - t0
            last_candidate = best_p
            last_size = sz
            time.sleep(0.12)
            continue
        time.sleep(0.2)
    return None, 0, time.monotonic() - t0


def _collector_sync_downloads(dl_dir):
    if not _cdp._is_real_runtime():
        return
    if not dl_dir:
        _collector_try_request({"cmd": "configure", "downloads_dir": ""})
        return
    ps = _cdp.pages()
    if not ps:
        return
    _, target = resolve_active(ps)
    info = _ensure_collector(target)
    bws_url = _cdp._browser_ws_url()
    _collector_rpc(info, {
        "cmd": "configure",
        "targetId": page_id(target),
        "ws_url": target["webSocketDebuggerUrl"],
        "downloads_dir": str(dl_dir),
        "browser_ws_url": bws_url,
    })


def cmd_download(args):
    if args.target == "dir":
        sub_val = args.value
        cfg = load_config()
        if sub_val is None or sub_val == "status":
            conf_dir = (cfg.get("downloads") or {}).get("dir")
            eff_dir = str(_downloads_dir(cfg, create=False))
            print(json.dumps({
                "ok": True,
                "configured": bool(conf_dir),
                "dir": conf_dir,
                "effective_dir": eff_dir,
                "exists": Path(eff_dir).is_dir(),
            }, ensure_ascii=False))
            return
        if sub_val == "clear":
            cfg.pop("downloads", None)
            save_config(cfg)
            try:
                _cdp._apply_download_behavior(None, allow=False)
            except Exception:
                pass
            _collector_sync_downloads("")
            print(json.dumps({
                "ok": True,
                "dir": None,
                "default_dir": str(_default_downloads_dir()),
                "cleared": True,
            }, ensure_ascii=False))
            return
        abs_path = str(Path(sub_val).expanduser().resolve())
        Path(abs_path).mkdir(parents=True, exist_ok=True)
        _cdp._apply_download_behavior(abs_path, allow=True)
        cfg["downloads"] = {"dir": abs_path}
        save_config(cfg)
        _collector_sync_downloads(abs_path)
        print(json.dumps({"ok": True, "dir": abs_path}, ensure_ascii=False))
        return

    snap = load_snap()
    el = find_el(snap, args.target)
    dl_dir = _downloads_dir(create=True)
    if _cdp._is_real_runtime() and _collector_status():
        _collector_try_request({"cmd": "clear_downloads"})
    before = _dir_file_snapshot(dl_dir)

    def run_click_and_wait():
        def f(c):
            click_xy(c, el["x"], el["y"], el)
            found, size, elapsed = _wait_for_new_download(dl_dir, before, timeout=args.timeout)
            if found is None:
                out = {
                    "ok": False,
                    "ref": args.target,
                    "dir": str(dl_dir),
                    "waited_ms": int(round(elapsed * 1000)),
                    "error": "timeout waiting for download",
                }
                print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
                sys.exit(1)
            out = {
                "ok": True,
                "ref": args.target,
                "file": found.name,
                "path": str(found),
                "bytes": size,
                "dir": str(dl_dir),
            }
            print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
        with_page(f)

    try:
        _cdp.with_browser(lambda bc: (
            bc.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(dl_dir), "eventsEnabled": True}),
            run_click_and_wait(),
        ))
    except SystemExit:
        raise
    except Exception:
        if _cdp._is_real_runtime():
            raise
        run_click_and_wait()


def cmd_downloads(args):
    if args.dir:
        target_dir = Path(args.dir).expanduser().resolve()
        if not target_dir.is_dir():
            raise SystemExit(f"directorio no encontrado: {args.dir}")
    else:
        target_dir = _downloads_dir(create=True)
    entries = []
    for p in target_dir.iterdir():
        if p.is_file():
            try:
                st = p.stat()
                entries.append({"name": p.name, "size": st.st_size, "mtime": int(st.st_mtime)})
            except OSError:
                continue
    entries.sort(key=lambda e: (-e["mtime"], e["name"]))
    limit = max(0, int(args.limit))
    shown = entries[:limit]
    print(json.dumps({
        "ok": True,
        "dir": str(target_dir),
        "count": len(shown),
        "total": len(entries),
        "files": shown,
    }, ensure_ascii=False))
