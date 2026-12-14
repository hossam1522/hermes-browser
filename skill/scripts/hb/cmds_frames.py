"""Iframe listing/switching, JS dialog handling, config, file upload, and jsfile commands."""
import json
import sys
import time
from pathlib import Path

from . import cdp as _cdp
from .cdp import page_id, resolve_active
from .input import _attach_active_frame, _with_dialogs, with_page
from .snapshot import _find_el_js, do_snapshot, find_el, load_snap, wait_ready
from .state import clear_frame, load_config, load_frame, save_config, save_frame


def _flatten_frames(tree, depth=0, out=None):
    if out is None:
        out = []
    frame = tree.get("frame") or {}
    if frame:
        out.append({
            "index": len(out),
            "id": frame.get("id", ""),
            "parentId": frame.get("parentId", ""),
            "name": frame.get("name", ""),
            "url": frame.get("url", ""),
            "depth": depth,
        })
    for ch in tree.get("childFrames") or []:
        _flatten_frames(ch, depth + 1, out)
    return out


def _frame_tree_has(tree, fid):
    frame = tree.get("frame") or {}
    if frame.get("id") == fid:
        return True
    return any(_frame_tree_has(ch, fid) for ch in (tree.get("childFrames") or []))


def cmd_frames(args):
    ps = _cdp.pages()
    _, target = resolve_active(ps)
    tid = page_id(target)
    fst = load_frame()
    active_fid = fst.get("frameId") if fst.get("targetId") == tid else None
    def f(c):
        res = c.send("Page.getFrameTree")
        flist = _flatten_frames(res.get("frameTree") or {})
        for fr in flist:
            fr["active"] = (fr["id"] == active_fid) if active_fid else (fr["index"] == 0)
        print(json.dumps({"active_frame": active_fid, "count": len(flist), "frames": flist}, ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_frame(args):
    ps = _cdp.pages()
    _, target = resolve_active(ps)
    tid = page_id(target)
    q = args.target
    if q == "top":
        clear_frame()
        def f_top(c):
            wait_ready(c, 10)
            s = do_snapshot(c)
            out = {"frame": "top", "title": s["title"], "url": s["url"], "count": s["count"]}
            print(json.dumps(out, ensure_ascii=False))
        with_page(f_top, use_frame=False)
        return

    def f_switch(c):
        res = c.send("Page.getFrameTree")
        flist = _flatten_frames(res.get("frameTree") or {})
        chosen = None
        try:
            idx = int(q)
            if 0 <= idx < len(flist):
                chosen = flist[idx]
        except ValueError:
            pass
        if chosen is None:
            for fr in flist:
                if fr["id"] == q or (fr["name"] and fr["name"] == q):
                    chosen = fr
                    break
        if chosen is None:
            ql = q.lower()
            for fr in flist:
                if ql in (fr["url"] or "").lower() or ql in (fr["name"] or "").lower():
                    chosen = fr
                    break
        if chosen is None:
            raise SystemExit(f"frame no encontrado: {q}")
        if chosen["index"] == 0:
            clear_frame()
            c.active_frame_id = None
            c.active_session_id = None
            s = do_snapshot(c)
            print(json.dumps({"frame": "top", "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
            return
        save_frame(tid, chosen["id"], url=chosen["url"], name=chosen["name"])
        _attach_active_frame(c, tid)
        s = do_snapshot(c)
        out = {"frame": chosen, "in_frame": s.get("in_frame", chosen["url"]), "title": s["title"], "url": s["url"], "count": s["count"]}
        print(json.dumps(out, ensure_ascii=False))
    with_page(f_switch, use_frame=False)


def cmd_dialog(args):
    def f(c):
        c.drain_events(timeout=0.05)
        params = {"accept": args.action == "accept"}
        if args.prompt_text is not None:
            params["promptText"] = args.prompt_text
        try:
            c.send("Page.handleJavaScriptDialog", params)
        except RuntimeError as e:
            print(json.dumps({"ok": False, "action": args.action, "error": str(e), "dialogs": c.dialogs_seen}, ensure_ascii=False))
            sys.exit(1)
        time.sleep(0.2)
        c.drain_events(timeout=0.05)
        out = {"ok": True, "action": args.action}
        if args.prompt_text is not None:
            out["promptText"] = args.prompt_text
        if c.dialogs_seen:
            out["dialogs"] = c.dialogs_seen
        print(json.dumps(out, ensure_ascii=False))
    with_page(f, allow_pending_dialog=True)


def cmd_config(args):
    cfg = load_config()
    if args.key is None:
        print(json.dumps(cfg, ensure_ascii=False))
        return
    if args.key != "dialog":
        raise SystemExit(f"clave de config desconocida: {args.key}")
    if args.value is None:
        print(json.dumps({"dialog": cfg.get("dialog", "ignore")}, ensure_ascii=False))
        return
    if args.value not in ("accept", "dismiss", "ignore"):
        raise SystemExit("politica de dialogo invalida (usa accept|dismiss|ignore)")
    cfg["dialog"] = args.value
    save_config(cfg)
    print(json.dumps(cfg, ensure_ascii=False))


def cmd_upload(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    abs_files = []
    for fp in args.files:
        p = Path(fp).expanduser().resolve()
        if not p.is_file():
            raise SystemExit(f"archivo no encontrado: {fp}")
        abs_files.append(str(p))

    def f(c):
        c.send("DOM.enable")
        obj = c.ev(_find_el_js(el), return_by_value=False)
        obj_id = (obj or {}).get("objectId")
        if not obj_id:
            raise SystemExit(f"elemento no encontrado en DOM para {args.ref}")
        desc = c.send("DOM.describeNode", {"objectId": obj_id})
        bnid = (desc.get("node") or {}).get("backendNodeId")
        if not bnid:
            raise SystemExit(f"no se pudo obtener backendNodeId para {args.ref}")
        c.send("DOM.setFileInputFiles", {"files": abs_files, "backendNodeId": bnid})
        verify = c.send(
            "Runtime.callFunctionOn",
            {
                "objectId": obj_id,
                "functionDeclaration": "function() { return {count: this.files ? this.files.length : 0, names: this.files ? [...this.files].map(x => x.name) : []}; }",
                "returnByValue": True,
            },
            session_id=c.active_session_id,
        )
        info = ((verify.get("result") or {}).get("value")) or {"count": 0, "names": []}
        time.sleep(0.2)
        s = do_snapshot(c)
        out = {
            "uploaded": args.ref,
            "files": abs_files,
            "count": info.get("count", 0),
            "names": info.get("names", []),
            "title": s["title"],
            "url": s["url"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_jsfile(args):
    p = Path(args.path)
    if not p.is_file():
        raise SystemExit(f"archivo no encontrado: {args.path}")
    code = p.read_text(encoding="utf-8")
    def f(c):
        v = c.ev(code)
        print(json.dumps(v, ensure_ascii=False, default=str)[:8000])
    with_page(f)
