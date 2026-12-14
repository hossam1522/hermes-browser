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

def http_json(path, data=None, timeout=10):
    url = CDP + path
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json"}, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def pages():
    return [t for t in http_json("/json/list") if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]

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

def wait_ready(c, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = c.ev("document.readyState")
            if v in ("complete", "interactive"):
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False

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
    if not ps:
        raise SystemExit("no hay paginas abiertas en " + CDP)
    target = ps[0]
    with ws_connect(target) as ws:
        c = CDPClient(ws)
        c.send("Runtime.enable"); c.send("Page.enable")
        return fn(c)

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
            req = urllib.request.Request(CDP + "/json/new?" + urllib.parse.quote(args.url, safe=""), method="PUT")
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            try:
                http_json("/json/new?" + urllib.parse.quote(args.url, safe=""))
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

def main():
    p = argparse.ArgumentParser(prog="hb", description="Hermes browser CLI (CDP, refs estables)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("snapshot")
    t = sub.add_parser("text"); t.add_argument("--chars", type=int, default=6000)
    ck = sub.add_parser("click"); ck.add_argument("ref")
    ty = sub.add_parser("type"); ty.add_argument("ref"); ty.add_argument("text"); ty.add_argument("--clear", action="store_true")
    se = sub.add_parser("select"); se.add_argument("ref"); se.add_argument("text")
    nv = sub.add_parser("navigate"); nv.add_argument("url")
    fd = sub.add_parser("find"); fd.add_argument("query")
    js = sub.add_parser("js"); js.add_argument("expr")
    sc = sub.add_parser("screenshot"); sc.add_argument("--out", default="")
    args = p.parse_args()
    dispatch = {"snapshot": cmd_snapshot, "text": cmd_text, "click": cmd_click, "type": cmd_type,
                "select": cmd_select, "navigate": cmd_navigate, "find": cmd_find, "js": cmd_js, "screenshot": cmd_screenshot}
    dispatch[args.cmd](args)

if __name__ == "__main__":
    main()
