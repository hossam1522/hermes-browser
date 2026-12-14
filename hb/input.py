"""Trusted mouse/keyboard dispatch, page session wrapper, and action waits."""
import json
import sys
import time

from . import cdp as _cdp
from .cdp import CDPClient, DialogPendingError, page_id, resolve_active
from .snapshot import (
    _check_covered_by,
    _frame_viewport_offset,
    _scroll_and_measure,
    do_snapshot,
    wait_for,
    wait_ready,
)
from .state import load_config, load_frame


def click_xy(c, x, y, el=None):
    # Scroll target into view FIRST (snapshot coords may be stale/offscreen),
    # then re-measure viewport coords, then dispatch trusted mouse events.
    covered_by = None
    ox, oy = 0.0, 0.0
    try:
        if el is not None:
            ox, oy = _frame_viewport_offset(c)
            x, y = _scroll_and_measure(c, el)
            covered_by = _check_covered_by(c, el, x - ox, y - oy)
        else:
            ox, oy = _frame_viewport_offset(c)
            x, y = x + ox, y + oy
    except DialogPendingError:
        raise
    except Exception:
        pass
    for typ in ("mousePressed", "mouseReleased"):
        c.send("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1})
        time.sleep(0.08)
    return covered_by


KEY_DEFS = {
    "Enter": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13, "text": "\r", "unmodifiedText": "\r"},
    "Return": {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13, "text": "\r", "unmodifiedText": "\r"},
    "Escape": {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27},
    "Esc": {"key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27, "nativeVirtualKeyCode": 27},
    "Tab": {"key": "Tab", "code": "Tab", "windowsVirtualKeyCode": 9, "nativeVirtualKeyCode": 9},
    "Backspace": {"key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8, "nativeVirtualKeyCode": 8},
    "Delete": {"key": "Delete", "code": "Delete", "windowsVirtualKeyCode": 46, "nativeVirtualKeyCode": 46},
    "Space": {"key": " ", "code": "Space", "windowsVirtualKeyCode": 32, "nativeVirtualKeyCode": 32, "text": " ", "unmodifiedText": " "},
    "ArrowUp": {"key": "ArrowUp", "code": "ArrowUp", "windowsVirtualKeyCode": 38, "nativeVirtualKeyCode": 38},
    "ArrowDown": {"key": "ArrowDown", "code": "ArrowDown", "windowsVirtualKeyCode": 40, "nativeVirtualKeyCode": 40},
    "ArrowLeft": {"key": "ArrowLeft", "code": "ArrowLeft", "windowsVirtualKeyCode": 37, "nativeVirtualKeyCode": 37},
    "ArrowRight": {"key": "ArrowRight", "code": "ArrowRight", "windowsVirtualKeyCode": 39, "nativeVirtualKeyCode": 39},
    "Home": {"key": "Home", "code": "Home", "windowsVirtualKeyCode": 36, "nativeVirtualKeyCode": 36},
    "End": {"key": "End", "code": "End", "windowsVirtualKeyCode": 35, "nativeVirtualKeyCode": 35},
    "PageUp": {"key": "PageUp", "code": "PageUp", "windowsVirtualKeyCode": 33, "nativeVirtualKeyCode": 33},
    "PageDown": {"key": "PageDown", "code": "PageDown", "windowsVirtualKeyCode": 34, "nativeVirtualKeyCode": 34},
}
MOD_BITS = {"alt": 1, "ctrl": 2, "control": 2, "meta": 4, "cmd": 4, "command": 4, "shift": 8}


def _parse_mods(mod_args):
    mask = 0
    names = []
    for item in mod_args or []:
        for part in str(item).split(","):
            k = part.strip().lower()
            if not k:
                continue
            if k not in MOD_BITS:
                raise SystemExit(f"modificador invalido: {part} (usa ctrl|alt|shift|meta)")
            mask |= MOD_BITS[k]
            names.append(k)
    return mask, names


def _key_params(key, modifiers=0):
    if key in KEY_DEFS:
        base = dict(KEY_DEFS[key])
    elif len(key) == 1 and key.isalpha():
        base = {"key": key, "code": f"Key{key.upper()}", "windowsVirtualKeyCode": ord(key.upper()), "nativeVirtualKeyCode": ord(key.upper())}
        if not (modifiers & 6):  # no ctrl/meta
            base["text"] = key
            base["unmodifiedText"] = key
    elif len(key) == 1 and key.isdigit():
        base = {"key": key, "code": f"Digit{key}", "windowsVirtualKeyCode": ord(key), "nativeVirtualKeyCode": ord(key)}
        if not (modifiers & 6):
            base["text"] = key
            base["unmodifiedText"] = key
    else:
        base = {"key": key, "code": key}
    if modifiers:
        base["modifiers"] = modifiers
    return base


def press_key(c, key, modifiers=0):
    params = _key_params(key, modifiers=modifiers)
    down = {"type": "keyDown", **params}
    up = {"type": "keyUp", "key": params["key"], "code": params["code"]}
    if "windowsVirtualKeyCode" in params:
        up["windowsVirtualKeyCode"] = params["windowsVirtualKeyCode"]
        up["nativeVirtualKeyCode"] = params["nativeVirtualKeyCode"]
    if modifiers:
        up["modifiers"] = modifiers
    c.send("Input.dispatchKeyEvent", down)
    c.send("Input.dispatchKeyEvent", up)


def _attach_active_frame(c, tid):
    fst = load_frame()
    if not fst or fst.get("targetId") != tid or not fst.get("frameId"):
        return
    fid = fst["frameId"]
    c.active_frame_id = fid
    if fid in c.contexts:
        return
    # Try attaching to OOPIF target if frame lives in a separate process/target
    try:
        c.send("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True})
        c.drain_events(timeout=0.05)
        for _tid, sid in list(c.attached_targets.items()):
            try:
                c.send("Runtime.enable", session_id=sid)
                c.send("Page.enable", session_id=sid)
                ft = c.send("Page.getFrameTree", session_id=sid)
                from .cmds_frames import _frame_tree_has  # break cycle: input -> cmds_frames
                if _frame_tree_has(ft.get("frameTree", {}), fid):
                    c.active_session_id = sid
                    return
            except Exception:
                continue
    except Exception:
        pass
    if fid not in c.contexts and c.active_session_id is None:
        raise SystemExit("frame activo no encontrado; ejecuta `hb frame top`")


def with_page(fn, use_frame=True, allow_pending_dialog=False):
    ps = _cdp.pages()
    _, target = resolve_active(ps)
    cfg = load_config()
    with _cdp.ws_connect(target) as ws:
        c = CDPClient(ws, dialog_policy=cfg.get("dialog", "ignore"))
        c.send("Runtime.enable")
        c.send("Page.enable")
        if use_frame and not allow_pending_dialog:
            _attach_active_frame(c, page_id(target))
        try:
            return fn(c)
        except DialogPendingError as e:
            out = {"ok": False, "dialog_pending": True, "error": str(e), "dialogs": c.dialogs_seen}
            print(json.dumps(out, ensure_ascii=False))
            sys.exit(2)


def _fail_wait(kind, value, elapsed):
    msg = f"timeout waiting for {kind}" + (f": {value}" if value is not None else "")
    print(json.dumps({"ok": False, "kind": kind, "value": value, "waited_ms": int(round(elapsed * 1000)), "error": msg}, ensure_ascii=False))
    sys.exit(1)


def _run_action_waits(c, args):
    timeout = getattr(args, "timeout", 15.0)
    if getattr(args, "wait_selector", None):
        ok, elapsed = wait_for(c, "selector", args.wait_selector, timeout)
        if not ok:
            _fail_wait("selector", args.wait_selector, elapsed)
    if getattr(args, "wait_text", None):
        ok, elapsed = wait_for(c, "text", args.wait_text, timeout)
        if not ok:
            _fail_wait("text", args.wait_text, elapsed)


def _with_dialogs(c, payload):
    if c.dialogs_seen:
        payload["dialogs"] = c.dialogs_seen
    return payload


def _wait_after_pointer(c):
    """Wait briefly for navigation/readiness after click or tap, then snapshot."""
    deadline = time.time() + 10
    while time.time() < deadline:
        time.sleep(0.3)
        c.drain_events(timeout=0.02)
        if c.pending_dialog is not None:
            raise DialogPendingError(c.pending_dialog)
        try:
            if c.ev("document.readyState") in ("complete", "interactive"):
                break
        except DialogPendingError:
            raise
        except Exception:
            continue
    time.sleep(0.5)
    wait_ready(c, 10)
    return do_snapshot(c)


def _touch_drag(c, ax, ay, bx, by, steps=8):
    """Dispatch touchStart -> stepped touchMove -> touchEnd."""
    c.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": round(ax, 2), "y": round(ay, 2), "id": 0}]})
    time.sleep(0.05)
    for i in range(1, steps + 1):
        ix = ax + (bx - ax) * (i / steps)
        iy = ay + (by - ay) * (i / steps)
        c.send("Input.dispatchTouchEvent", {"type": "touchMove", "touchPoints": [{"x": round(ix, 2), "y": round(iy, 2), "id": 0}]})
        time.sleep(0.02)
    c.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
