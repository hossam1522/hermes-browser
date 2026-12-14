#!/usr/bin/env python3
"""hermes-browser CLI: drive a persistent Chromium over CDP without the model writing code.

Commands print compact JSON. Refs (e1, e2...) are stable within a snapshot generation,
like Claude-in-Chrome element ids. CDP endpoint: HB_CDP env (default http://127.0.0.1:9224).
State: snapshot json in HB_STATE env (default ~/.cache/hermes-browser/<port>/).
"""
import argparse, json, os, sys, time, urllib.request, urllib.parse
from pathlib import Path

CDP = os.environ.get("HB_CDP", "http://127.0.0.1:9224").rstrip("/")
PORT = urllib.parse.urlparse(CDP).port or 9224
STATE = Path(os.environ.get("HB_STATE", Path.home() / ".cache" / "hermes-browser" / str(PORT)))
STATE.mkdir(parents=True, exist_ok=True)
SNAP = STATE / "snapshot.json"
ACTIVE = STATE / "active.json"
_INIT_STATE = STATE
_INIT_ACTIVE = ACTIVE

def _active_path():
    if STATE != _INIT_STATE and ACTIVE == _INIT_ACTIVE:
        return STATE / "active.json"
    return ACTIVE

def load_active():
    p = _active_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def save_active(target_id, index):
    p = _active_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"targetId": target_id, "index": index}, ensure_ascii=False))

def clear_active():
    p = _active_path()
    if p.exists():
        p.unlink()

def http_json(path, data=None, timeout=10, method=None):
    url = CDP + path
    m = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json"}, method=m)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def pages():
    return [t for t in http_json("/json/list") if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]

def page_id(p):
    return p.get("id") or p.get("targetId") or ""

def resolve_active(ps, persist=True):
    """Resolve active page: targetId first, then index, then first page."""
    if not ps:
        raise SystemExit("no hay paginas abiertas en " + CDP)
    st = load_active()
    saved_id = st.get("targetId")
    saved_idx = st.get("index")
    chosen_idx, chosen = None, None
    if saved_id:
        for i, p in enumerate(ps):
            if page_id(p) == saved_id:
                chosen_idx, chosen = i, p
                break
    if chosen is None and isinstance(saved_idx, int) and not isinstance(saved_idx, bool) and 0 <= saved_idx < len(ps):
        chosen_idx, chosen = saved_idx, ps[saved_idx]
    if chosen is None:
        chosen_idx, chosen = 0, ps[0]
    cid = page_id(chosen)
    if persist and (st.get("targetId") != cid or st.get("index") != chosen_idx):
        save_active(cid, chosen_idx)
    return chosen_idx, chosen

def find_tab(ps, target):
    """Find a tab by exact targetId first, then by integer index."""
    for i, p in enumerate(ps):
        if page_id(p) == target:
            return i, p
    try:
        idx = int(target)
    except (TypeError, ValueError):
        idx = -1
    if 0 <= idx < len(ps):
        return idx, ps[idx]
    raise SystemExit(f"tab no encontrado: {target}")

def create_tab(url):
    """Create a new Chromium tab via PUT /json/new?url with GET fallback."""
    path = "/json/new?" + urllib.parse.quote(url, safe="")
    try:
        return http_json(path, method="PUT")
    except Exception:
        return http_json(path, method="GET")

def ws_connect(target):
    from websockets.sync.client import connect
    return connect(target["webSocketDebuggerUrl"], open_timeout=12)

class CDPClient:
    def __init__(self, ws):
        self.ws = ws; self._id = 0
    def send(self, method, params=None):
        self._id += 1; mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            m = json.loads(self.ws.recv(timeout=30))
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})
    def ev(self, expr):
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        res = r.get("result", {})
        if "exceptionDetails" in r:
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return res.get("value")

SNAP_JS = r"""
(() => {
  const MAX = 300;
  const els = [];
  const seen = new Set();
  function roleOf(e){
    const r = (e.getAttribute('role')||'').toLowerCase();
    if (r) return r;
    const t = e.tagName.toLowerCase();
    if (t==='a') return 'link';
    if (t==='button') return 'button';
    if (t==='input') return 'input['+(e.type||'text')+']';
    if (t==='textarea') return 'textarea';
    if (t==='select') return 'select';
    if (/^[h][1-6]$/.test(t)) return t;
    if (t==='img') return 'img';
    return t;
  }
  function nameOf(e){
    let n = e.getAttribute('aria-label') || e.getAttribute('title') || '';
    if (!n) n = (e.innerText||e.textContent||'').trim().replace(/\s+/g,' ').slice(0,120);
    if (!n && (e.tagName==='INPUT'||e.tagName==='TEXTAREA')) n = e.getAttribute('placeholder')||e.name||e.id||'';
    return n;
  }
  function visible(e){
    const s = getComputedStyle(e);
    if (s.display==='none'||s.visibility==='hidden'||s.opacity==='0') return false;
    const b = e.getBoundingClientRect();
    return b.width>0 && b.height>0;
  }
  const INTER = new Set(['a','button','input','textarea','select','A','BUTTON','INPUT','TEXTAREA','SELECT']);
  const sel = 'a[href],button,input,textarea,select,[role=button],[role=link],[role=checkbox],[role=radio],[role=textbox],[contenteditable=true],h1,h2,h3';
  const root = document.querySelector('main') || document.querySelector('article') || document.querySelector('#mw-content-text') || document.querySelector('#content') || document.body;
  for (const e of root.querySelectorAll(sel)) {
    if (els.length >= MAX) break;
    if (!INTER.has(e.tagName) && !(e.getAttribute('role')) && e.tabIndex < 0 && e.tagName[0] !== 'H') continue;
    if (seen.has(e)) continue;
    seen.add(e);
    let v=true; try{v=visible(e)}catch(_){v=true}
    const b = e.getBoundingClientRect();
    els.push({
      ref: 'e'+(els.length+1),
      role: roleOf(e),
      name: nameOf(e),
      tag: e.tagName.toLowerCase(),
      href: e.tagName==='A' ? (e.href||'') : '',
      type: e.type||'',
      placeholder: e.getAttribute('placeholder')||'',
      disabled: !!e.disabled,
      checked: (typeof e.checked==='boolean') ? e.checked : null,
      value: (e.value!==undefined && String(e.value).length<=60) ? String(e.value) : '',
      visible: v,
      x: Math.round(b.x + b.width/2), y: Math.round(b.y + b.height/2),
      w: Math.round(b.width), h: Math.round(b.height),
    });
  }
  const title = document.title;
  const url = location.href;
  const h1 = (document.querySelector('h1')||{}).innerText || '';
  const text = (document.body ? document.body.innerText : '').slice(0, 6000);
  return JSON.stringify({title, url, h1: h1.trim().slice(0,200), count: els.length, truncated: els.length>=MAX, elements: els, text});
})()
"""

def _check_wait(c, kind, value, visible=True):
    if kind == "load":
        return c.ev("document.readyState") in ("complete", "interactive")
    if kind == "text":
        return bool(c.ev(f"!!(document.body && (document.body.innerText || '').includes({json.dumps(value)}))"))
    if kind == "url":
        return bool(c.ev(f"location.href.includes({json.dumps(value)})"))
    if kind == "selector":
        sel = json.dumps(value)
        if not visible:
            return bool(c.ev(f"!!document.querySelector({sel})"))
        return bool(c.ev(
            f"(() => {{ const e = document.querySelector({sel}); if (!e) return false; "
            f"const s = getComputedStyle(e); if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false; "
            f"const b = e.getBoundingClientRect(); return b.width > 0 && b.height > 0; }})()"
        ))
    raise ValueError(f"tipo de espera no soportado: {kind}")

def wait_for(c, kind, value=None, timeout=15, visible=True, step=0.25):
    """Poll CDP until condition holds or timeout expires; returns (ok, elapsed_seconds)."""
    if kind not in ("load", "text", "url", "selector"):
        raise ValueError(f"tipo de espera no soportado: {kind}")
    start = time.time()
    deadline = start + max(0.0, float(timeout))
    while True:
        try:
            if _check_wait(c, kind, value, visible=visible):
                return True, time.time() - start
        except Exception:
            pass
        remaining = deadline - time.time()
        if remaining <= 0:
            return False, time.time() - start
        time.sleep(min(step, remaining))

def wait_ready(c, timeout=15):
    ok, _ = wait_for(c, "load", None, timeout, step=0.2)
    return ok

def do_snapshot(c):
    raw = c.ev(SNAP_JS)
    snap = json.loads(raw) if isinstance(raw, str) else raw
    snap["ts"] = int(time.time())
    SNAP.write_text(json.dumps(snap, ensure_ascii=False))
    return snap

def load_snap():
    if not SNAP.exists():
        raise SystemExit("sin snapshot: ejecuta primero `hb snapshot`")
    return json.loads(SNAP.read_text())

def find_el(snap, ref):
    for e in snap["elements"]:
        if e["ref"] == ref:
            return e
    raise SystemExit(f"ref {ref} no en snapshot (generacion obsoleta? re-snapshot)")

def click_xy(c, x, y, el=None):
    # Scroll the target into view FIRST (snapshot coords are document-relative when offscreen),
    # then re-measure viewport coords, then dispatch trusted mouse events at the fresh point.
    try:
        if el and el.get("href"):
            href_json = json.dumps(el["href"])
            c.ev(f"(() => {{ const a=[...document.querySelectorAll('a')].find(x=>x.href==={href_json}); if(a) a.scrollIntoView({{block:'center'}}); }})()")
        elif el and (el.get("name") or el.get("placeholder")):
            nm = json.dumps(el.get("name") or el.get("placeholder"))
            c.ev(f"(() => {{ const cand=[...document.querySelectorAll('a,button,input,textarea,select,[role=button]')]; const e=cand.find(x=>(x.innerText||x.value||x.getAttribute('aria-label')||'').trim()=== {nm}); if(!e) return; e.scrollIntoView({{block:'center'}}); }})()".replace("{nm}", nm))
        time.sleep(0.4)
        pt = c.ev(f"(() => {{ const e=document.elementFromPoint({x},{y}); return null; }})()")
        # recompute fresh center via JS matching stored href/name
        if el and el.get("href"):
            href_json = json.dumps(el["href"])
            fresh = c.ev(f"(() => {{ const a=[...document.querySelectorAll('a')].find(x=>x.href==={href_json}); if(!a) return null; const r=a.getBoundingClientRect(); return {{x:r.x+r.width/2, y:r.y+r.height/2}}; }})()")
            if fresh and fresh.get("x") is not None:
                x, y = fresh["x"], fresh["y"]
        elif el and (el.get("name") or el.get("placeholder")):
            nm = json.dumps(el.get("name") or el.get("placeholder"))
            fresh = c.ev(f"(() => {{ const cand=[...document.querySelectorAll('a,button,input,textarea,select,[role=button],[role=textbox]')]; const e=cand.find(x=>(x.innerText||x.value||x.getAttribute('aria-label')||x.getAttribute('placeholder')||'').trim()==={nm}); if(!e) return null; const r=e.getBoundingClientRect(); return {{x:r.x+r.width/2, y:r.y+r.height/2}}; }})()")
            if fresh and fresh.get("x") is not None:
                x, y = fresh["x"], fresh["y"]
    except Exception:
        pass
    for typ in ("mousePressed", "mouseReleased"):
        c.send("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left", "clickCount": 1})
        time.sleep(0.08)

def press_key(c, key):
    c.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "code": key})
    c.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": key})

def with_page(fn):
    ps = pages()
    _, target = resolve_active(ps)
    with ws_connect(target) as ws:
        c = CDPClient(ws)
        c.send("Runtime.enable"); c.send("Page.enable")
        return fn(c)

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

def cmd_snapshot(args):
    def f(c):
        wait_ready(c, 10)
        s = do_snapshot(c)
        out = {"title": s["title"], "url": s["url"], "h1": s["h1"], "count": s["count"], "truncated": s["truncated"], "elements": s["elements"]}
        print(json.dumps(out, ensure_ascii=False, indent=1))
    with_page(f)

def cmd_text(args):
    def f(c):
        s = do_snapshot(c)
        print(s["text"][:args.chars])
    with_page(f)

def cmd_click(args):
    snap = load_snap(); el = find_el(snap, args.ref)
    def f(c):
        _run_action_waits(c, args)
        before_url = c.ev("location.href")
        click_xy(c, el["x"], el["y"], el)
        # clicar cambia URL en la mayoria de enlaces; esperar a que termine la navegacion
        deadline = time.time() + 10
        while time.time() < deadline:
            time.sleep(0.3)
            try:
                if c.ev("document.readyState") in ("complete", "interactive"):
                    break
            except Exception:
                continue
        time.sleep(0.5); wait_ready(c, 10)
        s = do_snapshot(c)
        print(json.dumps({"clicked": args.ref, "name": el["name"], "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
    with_page(f)

def cmd_type(args):
    snap = load_snap(); el = find_el(snap, args.ref)
    def f(c):
        _run_action_waits(c, args)
        click_xy(c, el["x"], el["y"], el); time.sleep(0.25)
        if args.clear:
            press_key(c, "Control"); 
            c.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "modifiers": 2})
            c.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "modifiers": 2})
            press_key(c, "Backspace")
        c.send("Input.insertText", {"text": args.text})
        time.sleep(0.3)
        s = do_snapshot(c)
        print(json.dumps({"typed_into": args.ref, "name": el["name"], "title": s["title"], "url": s["url"]}, ensure_ascii=False))
    with_page(f)

def cmd_select(args):
    snap = load_snap(); el = find_el(snap, args.ref)
    def f(c):
        _run_action_waits(c, args)
        click_xy(c, el["x"], el["y"], el); time.sleep(0.5)
        c.send("Input.insertText", {"text": args.text}); time.sleep(0.3)
        press_key(c, "Enter"); time.sleep(0.5); wait_ready(c, 10)
        s = do_snapshot(c)
        print(json.dumps({"selected": args.ref, "name": el["name"], "title": s["title"], "url": s["url"]}, ensure_ascii=False))
    with_page(f)

def cmd_navigate(args):
    if not pages():
        # No page yet: create one via the HTTP endpoint (PUT fallback for newer Chromium).
        try:
            create_tab(args.url)
        except Exception as e:
            raise SystemExit(f"sin paginas y no se pudo crear una: {e}")
    def f(c):
        c.send("Page.navigate", {"url": args.url})
        wait_ready(c, 20)
        s = do_snapshot(c)
        print(json.dumps({"title": s["title"], "url": s["url"], "h1": s["h1"], "count": s["count"]}, ensure_ascii=False))
    with_page(f)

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
    import base64 as b64
    out = args.out or str(STATE / "shot.png")
    def f(c):
        r = c.send("Page.captureScreenshot", {"format": "png"})
        Path(out).write_bytes(b64.b64decode(r["data"]))
        print(out)
    with_page(f)

def format_tabs(ps, active_idx):
    return [
        {"index": i, "id": page_id(p), "title": p.get("title", ""), "url": p.get("url", ""), "active": i == active_idx}
        for i, p in enumerate(ps)
    ]

def cmd_tabs(args):
    ps = pages()
    if not ps:
        print(json.dumps({"active": None, "tabs": []}, ensure_ascii=False))
        return
    active_idx, active_target = resolve_active(ps, persist=bool(load_active()))
    print(json.dumps({"active": page_id(active_target), "tabs": format_tabs(ps, active_idx)}, ensure_ascii=False))

def cmd_tab(args):
    ps = pages()
    if not ps:
        raise SystemExit("no hay paginas abiertas en " + CDP)
    idx, target = find_tab(ps, args.target)
    tid = page_id(target)
    save_active(tid, idx)
    def f(c):
        wait_ready(c, 10)
        s = do_snapshot(c)
        print(json.dumps({"tab": idx, "id": tid, "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
    with_page(f)

def cmd_newtab(args):
    created = create_tab(args.url)
    new_id = page_id(created) if isinstance(created, dict) else ""
    ps = pages()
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
    with_page(f)

def cmd_closetab(args):
    ps = pages()
    if not ps:
        raise SystemExit("no hay paginas abiertas en " + CDP)
    active_idx, active_target = resolve_active(ps, persist=bool(load_active()))
    if args.target is None:
        close_idx, target_to_close = active_idx, active_target
    else:
        close_idx, target_to_close = find_tab(ps, args.target)
    tid = page_id(target_to_close)
    try:
        http_json(f"/json/close/{urllib.parse.quote(tid, safe='')}")
    except json.JSONDecodeError:
        pass
    rem = [p for p in pages() if page_id(p) != tid]
    if not rem:
        clear_active()
        print(json.dumps({"closed": tid, "active": None, "tabs": []}, ensure_ascii=False))
        return
    if tid == page_id(active_target):
        save_active(tid, close_idx)
        new_idx, new_target = resolve_active(rem, persist=True)
    else:
        save_active(page_id(active_target), active_idx)
        new_idx, new_target = resolve_active(rem, persist=True)
    print(json.dumps({"closed": tid, "active": page_id(new_target), "tabs": format_tabs(rem, new_idx)}, ensure_ascii=False))

def cmd_wait(args):
    if args.kind != "load" and args.value is None:
        raise SystemExit(f"wait {args.kind} requiere un valor")
    def f(c):
        ok, elapsed = wait_for(c, args.kind, args.value, args.timeout, visible=not args.any)
        if not ok:
            _fail_wait(args.kind, args.value, elapsed)
        s = do_snapshot(c)
        print(json.dumps({
            "ok": True, "kind": args.kind, "value": args.value,
            "waited_ms": int(round(elapsed * 1000)),
            "title": s["title"], "url": s["url"], "count": s["count"],
        }, ensure_ascii=False))
    with_page(f)

def main():
    p = argparse.ArgumentParser(prog="hb", description="Hermes browser CLI (CDP, refs estables)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    t = sub.add_parser("text"); t.add_argument("--chars", type=int, default=6000)
    ck = sub.add_parser("click"); ck.add_argument("ref")
    ty = sub.add_parser("type"); ty.add_argument("ref"); ty.add_argument("text"); ty.add_argument("--clear", action="store_true")
    se = sub.add_parser("select"); se.add_argument("ref"); se.add_argument("text")
    for act in (ck, ty, se):
        act.add_argument("--wait-text", default=None)
        act.add_argument("--wait-selector", default=None)
        act.add_argument("--timeout", type=float, default=15.0)
    nv = sub.add_parser("navigate"); nv.add_argument("url")
    fd = sub.add_parser("find"); fd.add_argument("query")
    js = sub.add_parser("js"); js.add_argument("expr")
    sc = sub.add_parser("screenshot"); sc.add_argument("--out", default="")
    sub.add_parser("tabs")
    tb = sub.add_parser("tab"); tb.add_argument("target")
    nt = sub.add_parser("newtab"); nt.add_argument("url", nargs="?", default="about:blank")
    ct = sub.add_parser("closetab"); ct.add_argument("target", nargs="?", default=None)
    wt = sub.add_parser("wait")
    wt.add_argument("kind", choices=["selector", "text", "load", "url"])
    wt.add_argument("value", nargs="?", default=None)
    wt.add_argument("--timeout", type=float, default=15.0)
    wt.add_argument("--any", action="store_true")
    args = p.parse_args()
    dispatch = {"snapshot": cmd_snapshot, "text": cmd_text, "click": cmd_click, "type": cmd_type,
                "select": cmd_select, "navigate": cmd_navigate, "find": cmd_find, "js": cmd_js, "screenshot": cmd_screenshot,
                "tabs": cmd_tabs, "tab": cmd_tab, "newtab": cmd_newtab, "closetab": cmd_closetab, "wait": cmd_wait}
    dispatch[args.cmd](args)

if __name__ == "__main__":
    main()
