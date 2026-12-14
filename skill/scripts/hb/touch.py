"""Touchscreen emulation and tap/touchmove/swipe commands."""
import json
import time

from .emulate import _build_hold_ops, _sync_state_to_collector
from .input import (
    _run_action_waits,
    _touch_drag,
    _wait_after_pointer,
    _with_dialogs,
    with_page,
)
from .snapshot import (
    _check_covered_by,
    _frame_viewport_offset,
    _scroll_and_measure,
    do_snapshot,
    find_el,
    load_snap,
    wait_ready,
)
from .state import _emulate_path, _read_json, _write_json, clear_ax


def cmd_tap(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    clear_ax()
    def f(c):
        _run_action_waits(c, args)
        ox, oy = _frame_viewport_offset(c)
        x, y = _scroll_and_measure(c, el)
        cov = _check_covered_by(c, el, x - ox, y - oy)
        c.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": round(x, 2), "y": round(y, 2), "id": 0}]})
        time.sleep(0.05)
        c.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
        s = _wait_after_pointer(c)
        out = {
            "tapped": args.ref,
            "name": el["name"],
            "x": round(x, 1),
            "y": round(y, 1),
            "title": s["title"],
            "url": s["url"],
            "count": s["count"],
        }
        if cov:
            out["covered_by"] = cov["tag"]
            if cov.get("id"):
                out["covered_by_id"] = cov["id"]
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_touchmove(args):
    snap = load_snap()
    el_a = find_el(snap, args.ref_a)
    el_b = find_el(snap, args.ref_b)
    def f(c):
        ax, ay = _scroll_and_measure(c, el_a)
        bx, by = _scroll_and_measure(c, el_b)
        ax, ay = _scroll_and_measure(c, el_a)
        _touch_drag(c, ax, ay, bx, by)
        time.sleep(0.3)
        s = do_snapshot(c)
        out = {
            "touchmoved": [args.ref_a, args.ref_b],
            "from": [round(ax, 1), round(ay, 1)],
            "to": [round(bx, 1), round(by, 1)],
            "title": s["title"],
            "url": s["url"],
            "count": s["count"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_swipe(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    dist = float(args.px)
    deltas = {
        "left": (-dist, 0.0),
        "right": (dist, 0.0),
        "up": (0.0, -dist),
        "down": (0.0, dist),
    }
    dx, dy = deltas[args.direction]
    def f(c):
        ax, ay = _scroll_and_measure(c, el)
        bx = max(1.0, ax + dx)
        by = max(1.0, ay + dy)
        _touch_drag(c, ax, ay, bx, by)
        time.sleep(0.3)
        s = do_snapshot(c)
        out = {
            "swiped": args.ref,
            "direction": args.direction,
            "px": dist,
            "from": [round(ax, 1), round(ay, 1)],
            "to": [round(bx, 1), round(by, 1)],
            "title": s["title"],
            "url": s["url"],
            "count": s["count"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_touchscreen(args):
    st = _read_json(_emulate_path(), {"active": False, "preset": None})
    if args.mode == "status":
        enabled = bool(st.get("touch")) or bool((st.get("viewport") or {}).get("touch"))
        print(json.dumps({"ok": True, "enabled": enabled}, ensure_ascii=False))
        return
    enabled = args.mode == "on"
    def f(c):
        c.send("Emulation.setTouchEmulationEnabled", {"enabled": enabled})
    with_page(f, use_frame=False)
    if enabled:
        st["touch"] = True
        st["active"] = True
    else:
        st.pop("touch", None)
        if isinstance(st.get("viewport"), dict):
            st["viewport"]["touch"] = False
        st["active"] = bool(_build_hold_ops(st))
    st["updated_at"] = int(time.time())
    _write_json(_emulate_path(), st)
    _sync_state_to_collector(st)
    print(json.dumps({"ok": True, "touchscreen": args.mode, "enabled": enabled}, ensure_ascii=False))
