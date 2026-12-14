"""Snapshot, text inspection, form controls, keyboard, hover, scroll, and drag commands."""
import base64
import json
import sys
import time
from pathlib import Path

from .cdp import DialogPendingError
from .input import (
    _parse_mods,
    _run_action_waits,
    _wait_after_pointer,
    _with_dialogs,
    click_xy,
    press_key,
    with_page,
)
from .snapshot import (
    _find_el_js,
    _frame_viewport_offset,
    _scroll_and_measure,
    do_snapshot,
    find_el,
    load_snap,
    wait_ready,
)
from .state import _state_dir, clear_ax


def cmd_snapshot(args):
    def f(c):
        wait_ready(c, 10)
        s = do_snapshot(c, full=getattr(args, "full", False))
        out = {"title": s["title"], "url": s["url"], "h1": s["h1"], "count": s["count"], "truncated": s["truncated"], "elements": s["elements"]}
        if "in_frame" in s:
            out["in_frame"] = s["in_frame"]
        _with_dialogs(c, out)
        print(json.dumps(out, ensure_ascii=False, indent=1))
    with_page(f)


def cmd_text(args):
    def f(c):
        if getattr(args, "selector", None):
            sel = json.dumps(args.selector)
            txt = c.ev(f"(() => {{ const e = document.querySelector({sel}); return e ? (e.innerText || e.textContent || '') : null; }})()")
            if txt is None:
                raise SystemExit(f"selector no encontrado: {args.selector}")
            print(str(txt)[:args.chars])
            return
        s = do_snapshot(c)
        print(s["text"][:args.chars])
    with_page(f)


def cmd_click(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    clear_ax()
    def f(c):
        _run_action_waits(c, args)
        cov = click_xy(c, el["x"], el["y"], el)
        s = _wait_after_pointer(c)
        out = {"clicked": args.ref, "name": el["name"], "title": s["title"], "url": s["url"], "count": s["count"]}
        if cov:
            out["covered_by"] = cov["tag"]
            if cov.get("id"):
                out["covered_by_id"] = cov["id"]
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_type(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    def f(c):
        _run_action_waits(c, args)
        click_xy(c, el["x"], el["y"], el)
        time.sleep(0.25)
        if args.clear:
            press_key(c, "Control")
            c.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": 2})
            c.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": 2})
            press_key(c, "Backspace")
        c.send("Input.insertText", {"text": args.text})
        time.sleep(0.3)
        s = do_snapshot(c)
        out = {"typed_into": args.ref, "name": el["name"], "title": s["title"], "url": s["url"]}
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_fill(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    def f(c):
        _run_action_waits(c, args)
        find_js = _find_el_js(el)
        val_json = json.dumps(args.text)
        res = c.ev(f"""(() => {{
  const e = {find_js};
  if (!e) return null;
  if (e.scrollIntoView) e.scrollIntoView({{block:'center'}});
  e.focus();
  const proto = e.tagName === 'TEXTAREA'
    ? window.HTMLTextAreaElement.prototype
    : (e.tagName === 'SELECT' ? window.HTMLSelectElement.prototype : window.HTMLInputElement.prototype);
  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc && desc.set) desc.set.call(e, {val_json});
  else e.value = {val_json};
  e.dispatchEvent(new Event('input', {{bubbles: true}}));
  e.dispatchEvent(new Event('change', {{bubbles: true}}));
  return {{value: String(e.value || '').slice(0, 60), length: String(e.value || '').length}};
}})()""")
        if res is None:
            raise SystemExit(f"elemento no encontrado en DOM para {args.ref}")
        time.sleep(0.2)
        s = do_snapshot(c)
        out = {"filled": args.ref, "name": el["name"], "value": res.get("value", ""), "length": res.get("length", 0), "title": s["title"], "url": s["url"], "count": s["count"]}
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def _set_checked(args, desired):
    snap = load_snap()
    el = find_el(snap, args.ref)
    def f(c):
        _run_action_waits(c, args)
        find_js = _find_el_js(el)
        cur = c.ev(f"""(() => {{
  const e = {find_js};
  if (!e) return null;
  if (typeof e.checked === 'boolean') return {{checked: e.checked}};
  if (e.hasAttribute && e.hasAttribute('aria-checked')) return {{checked: e.getAttribute('aria-checked') === 'true'}};
  return {{checked: null}};
}})()""")
        if cur is None:
            raise SystemExit(f"elemento no encontrado en DOM para {args.ref}")
        if cur.get("checked") is None:
            raise SystemExit(f"elemento {args.ref} no es checkbox ni radio")
        changed = False
        if bool(cur["checked"]) != desired:
            click_xy(c, el["x"], el["y"], el)
            time.sleep(0.2)
            changed = True
        after = c.ev(f"""(() => {{
  const e = {find_js};
  if (!e) return null;
  if (typeof e.checked === 'boolean') return e.checked;
  if (e.hasAttribute && e.hasAttribute('aria-checked')) return e.getAttribute('aria-checked') === 'true';
  return null;
}})()""")
        s = do_snapshot(c)
        ok = (after is not None) and (bool(after) == desired)
        out = {
            "ref": args.ref,
            "action": "check" if desired else "uncheck",
            "changed": changed,
            "checked": after,
            "ok": ok,
            "title": s["title"],
            "url": s["url"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
        if not ok:
            sys.exit(1)
    with_page(f)


def cmd_check(args):
    _set_checked(args, True)


def cmd_uncheck(args):
    _set_checked(args, False)


def cmd_options(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    def f(c):
        find_js = _find_el_js(el)
        opts = c.ev(f"""(() => {{
  const e = {find_js};
  if (!e || !e.options) return null;
  return [...e.options].map(o => ({{value: o.value, text: (o.text || o.textContent || '').trim(), selected: !!o.selected}}));
}})()""")
        if opts is None:
            raise SystemExit(f"elemento {args.ref} no es un <select> valido")
        out = {"ref": args.ref, "name": el["name"], "count": len(opts), "options": opts}
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_choose(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    def f(c):
        find_js = _find_el_js(el)
        target_json = json.dumps(args.value)
        res = c.ev(f"""(() => {{
  const e = {find_js};
  if (!e || !e.options) return {{error: 'not_select'}};
  const opts = [...e.options];
  const target = {target_json};
  let idx = opts.findIndex(o => o.value === target);
  if (idx < 0) idx = opts.findIndex(o => (o.text || o.textContent || '').trim() === target);
  if (idx < 0 && /^\\d+$/.test(target)) {{
    const n = parseInt(target, 10);
    if (n >= 0 && n < opts.length) idx = n;
  }}
  if (idx < 0) return {{error: 'not_found'}};
  const chosen = opts[idx];
  e.focus();
  chosen.selected = true;
  e.value = chosen.value;
  e.dispatchEvent(new Event('input', {{bubbles: true}}));
  e.dispatchEvent(new Event('change', {{bubbles: true}}));
  const cur = e.options[e.selectedIndex];
  return {{
    ok: e.selectedIndex === idx || e.value === chosen.value,
    index: e.selectedIndex,
    value: cur ? cur.value : e.value,
    text: cur ? (cur.text || cur.textContent || '').trim() : '',
  }};
}})()""")
        if not res or res.get("error") == "not_select":
            raise SystemExit(f"elemento {args.ref} no es un <select> valido")
        if res.get("error") == "not_found":
            raise SystemExit(f"opcion no encontrada en {args.ref}: {args.value}")
        time.sleep(0.2)
        wait_ready(c, 10)
        s = do_snapshot(c)
        out = {
            "chosen": args.ref,
            "index": res.get("index"),
            "value": res.get("value"),
            "text": res.get("text"),
            "ok": bool(res.get("ok")),
            "title": s["title"],
            "url": s["url"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
        if not out["ok"]:
            sys.exit(1)
    with_page(f)


def cmd_select(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    def f(c):
        _run_action_waits(c, args)
        click_xy(c, el["x"], el["y"], el)
        time.sleep(0.5)
        c.send("Input.insertText", {"text": args.text})
        time.sleep(0.3)
        press_key(c, "Enter")
        time.sleep(0.5)
        wait_ready(c, 10)
        s = do_snapshot(c)
        out = {"selected": args.ref, "name": el["name"], "title": s["title"], "url": s["url"]}
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def _do_press(args, with_ref):
    mod_mask, mod_names = _parse_mods(getattr(args, "mod", None))
    el = find_el(load_snap(), args.ref) if with_ref else None
    def f(c):
        if el is not None:
            find_js = _find_el_js(el)
            ok = c.ev(f"(() => {{ const e = {find_js}; if (!e) return false; if (e.scrollIntoView) e.scrollIntoView({{block:'center'}}); if (e.focus) e.focus(); return true; }})()")
            if not ok:
                raise SystemExit(f"elemento no encontrado en DOM para {args.ref}")
            time.sleep(0.1)
        press_key(c, args.key, modifiers=mod_mask)
        time.sleep(0.3)
        c.drain_events(timeout=0.05)
        if c.pending_dialog is not None:
            raise DialogPendingError(c.pending_dialog)
        wait_ready(c, 10)
        s = do_snapshot(c)
        out = {"pressed": args.key, "mod": mod_names, "title": s["title"], "url": s["url"], "count": s["count"]}
        if with_ref:
            out["ref"] = args.ref
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_press(args):
    _do_press(args, with_ref=True)


def cmd_presskey(args):
    _do_press(args, with_ref=False)


def cmd_hover(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    def f(c):
        x, y = _scroll_and_measure(c, el)
        c.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        time.sleep(0.3)
        s = do_snapshot(c)
        out = {"hovered": args.ref, "name": el["name"], "x": round(x, 1), "y": round(y, 1), "title": s["title"], "url": s["url"], "count": s["count"]}
        if args.screenshot:
            shot_path = str(_state_dir() / "hover.png") if args.screenshot == "__AUTO__" else args.screenshot
            r = c.send("Page.captureScreenshot", {"format": "png"})
            Path(shot_path).write_bytes(base64.b64decode(r["data"]))
            out["screenshot"] = shot_path
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_scroll(args):
    target = args.target
    dy = args.dy
    def f(c):
        mode = target
        if dy is not None:
            try:
                dx_val = float(target)
                dy_val = float(dy)
            except ValueError:
                raise SystemExit("uso: scroll <ref|top|bottom> | scroll <dx> <dy>")
            c.ev(f"window.scrollBy({dx_val}, {dy_val})")
            mode = "by"
        elif target == "top":
            c.ev("window.scrollTo(0, 0)")
        elif target == "bottom":
            c.ev("window.scrollTo(0, Math.max(document.body ? document.body.scrollHeight : 0, document.documentElement ? document.documentElement.scrollHeight : 0))")
        else:
            el = find_el(load_snap(), target)
            find_js = _find_el_js(el)
            ok = c.ev(f"(() => {{ const e = {find_js}; if (!e) return false; e.scrollIntoView({{block:'center', inline:'center'}}); return true; }})()")
            if not ok:
                raise SystemExit(f"elemento no encontrado en DOM para {target}")
            mode = "ref"
        time.sleep(0.25)
        metrics = c.ev("({scrollX: Math.round(window.scrollX), scrollY: Math.round(window.scrollY), scrollHeight: Math.round(Math.max(document.body ? document.body.scrollHeight : 0, document.documentElement ? document.documentElement.scrollHeight : 0)), innerWidth: window.innerWidth, innerHeight: window.innerHeight})") or {}
        s = do_snapshot(c)
        iw = metrics.get("innerWidth", 1440)
        ih = metrics.get("innerHeight", 900)
        in_view = [e["ref"] for e in s["elements"] if e.get("visible") and 0 <= e.get("x", -1) <= iw and 0 <= e.get("y", -1) <= ih]
        out = {
            "scrolled": mode,
            "scrollX": metrics.get("scrollX", 0),
            "scrollY": metrics.get("scrollY", 0),
            "scrollHeight": metrics.get("scrollHeight", 0),
            "in_view_refs": in_view,
            "count": s["count"],
            "title": s["title"],
            "url": s["url"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)


def cmd_drag(args):
    snap = load_snap()
    el_a = find_el(snap, args.ref_a)
    el_b = find_el(snap, args.ref_b)
    def f(c):
        ax, ay = _scroll_and_measure(c, el_a)
        bx, by = _scroll_and_measure(c, el_b)
        # Re-measure A in case scrolling B shifted the viewport
        ax, ay = _scroll_and_measure(c, el_a)
        c.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": ax, "y": ay})
        time.sleep(0.05)
        c.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": ax, "y": ay, "button": "left", "clickCount": 1, "buttons": 1})
        steps = 8
        for i in range(1, steps + 1):
            ix = ax + (bx - ax) * (i / steps)
            iy = ay + (by - ay) * (i / steps)
            c.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": ix, "y": iy, "button": "left", "buttons": 1})
            time.sleep(0.02)
        c.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": bx, "y": by, "button": "left", "clickCount": 1, "buttons": 0})
        time.sleep(0.3)
        s = do_snapshot(c)
        out = {
            "dragged": [args.ref_a, args.ref_b],
            "from": [round(ax, 1), round(ay, 1)],
            "to": [round(bx, 1), round(by, 1)],
            "title": s["title"],
            "url": s["url"],
            "count": s["count"],
        }
        print(json.dumps(_with_dialogs(c, out), ensure_ascii=False))
    with_page(f)
