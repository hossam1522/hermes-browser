#!/usr/bin/env python3
"""hermes-browser CLI: drive a persistent Chromium over CDP without the model writing code.

Commands print compact JSON. Refs (e1, e2...) are stable within a snapshot generation,
like Claude-in-Chrome element ids. CDP endpoint: HB_CDP env (default http://127.0.0.1:9224).
State: snapshot json in HB_STATE env (default ~/.cache/hermes-browser/<port>/).
"""
import argparse, base64, json, os, sys, time, urllib.parse, urllib.request
from pathlib import Path

CDP = os.environ.get("HB_CDP", "http://127.0.0.1:9224").rstrip("/")
PORT = urllib.parse.urlparse(CDP).port or 9224
STATE = Path(os.environ.get("HB_STATE", Path.home() / ".cache" / "hermes-browser" / str(PORT)))
STATE.mkdir(parents=True, exist_ok=True)
SNAP = STATE / "snapshot.json"
ACTIVE = STATE / "active.json"
_INIT_STATE = STATE
_INIT_SNAP = SNAP
_INIT_ACTIVE = ACTIVE


def _state_dir():
    return STATE


def _snap_path():
    if STATE != _INIT_STATE and SNAP == _INIT_SNAP:
        return STATE / "snapshot.json"
    return SNAP


def _active_path():
    if STATE != _INIT_STATE and ACTIVE == _INIT_ACTIVE:
        return STATE / "active.json"
    return ACTIVE


def _frame_path():
    return _state_dir() / "frame.json"


def _config_path():
    return _state_dir() / "config.json"


def _read_json(path, default):
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False))


def load_active():
    return _read_json(_active_path(), {})


def save_active(target_id, index):
    _write_json(_active_path(), {"targetId": target_id, "index": index})


def clear_active():
    p = _active_path()
    if p.exists():
        p.unlink()


def load_frame():
    return _read_json(_frame_path(), {})


def save_frame(target_id, frame_id, url="", name=""):
    _write_json(_frame_path(), {"targetId": target_id, "frameId": frame_id, "url": url, "name": name})


def clear_frame():
    p = _frame_path()
    if p.exists():
        p.unlink()


def load_config():
    cfg = _read_json(_config_path(), {})
    if "dialog" not in cfg:
        cfg["dialog"] = "ignore"
    return cfg


def save_config(cfg):
    _write_json(_config_path(), cfg)


def http_json(path, data=None, timeout=10, method=None):
    url = CDP + path
    m = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"},
        method=m,
    )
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


class DialogPendingError(RuntimeError):
    def __init__(self, dialog):
        self.dialog = dialog
        super().__init__(f"dialogo JS abierto ({dialog.get('type', '')}): {dialog.get('message', '')}")


class CDPClient:
    def __init__(self, ws, dialog_policy="ignore"):
        self.ws = ws
        self._id = 0
        self.contexts = {}        # frameId -> contextId (prefer isDefault)
        self.context_frames = {}  # contextId -> frameId
        self.dialogs_seen = []
        self.dialog_policy = dialog_policy
        self.pending_dialog = None
        self.inflight_requests = set()
        self.active_frame_id = None
        self.active_session_id = None
        self.attached_targets = {}  # targetId -> sessionId
        self.session_frames = {}    # sessionId -> frameId

    def _next_id(self):
        self._id += 1
        return self._id

    def _send_raw(self, method, params=None, session_id=None):
        mid = self._next_id()
        payload = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        self.ws.send(json.dumps(payload))
        return mid

    def _handle_event(self, m):
        method = m.get("method")
        params = m.get("params") or {}
        if method == "Runtime.executionContextCreated":
            ctx = params.get("context") or {}
            cid = ctx.get("id")
            aux = ctx.get("auxData") or {}
            fid = aux.get("frameId")
            is_default = bool(aux.get("isDefault"))
            if fid and cid is not None:
                if is_default or fid not in self.contexts:
                    self.contexts[fid] = cid
                self.context_frames[cid] = fid
        elif method == "Runtime.executionContextDestroyed":
            cid = params.get("executionContextId")
            fid = self.context_frames.pop(cid, None)
            if fid and self.contexts.get(fid) == cid:
                self.contexts.pop(fid, None)
        elif method == "Runtime.executionContextsCleared":
            if not m.get("sessionId"):
                self.contexts.clear()
                self.context_frames.clear()
        elif method == "Target.attachedToTarget":
            sid = params.get("sessionId")
            tinfo = params.get("targetInfo") or {}
            tid = tinfo.get("targetId")
            if sid and tid:
                self.attached_targets[tid] = sid
        elif method == "Page.javascriptDialogOpening":
            ev = {
                "type": params.get("type", ""),
                "message": params.get("message", ""),
                "url": params.get("url", ""),
                "defaultPrompt": params.get("defaultPrompt", ""),
                "action": self.dialog_policy,
                "handled": False,
            }
            if self.dialog_policy in ("accept", "dismiss"):
                self._send_raw(
                    "Page.handleJavaScriptDialog",
                    {"accept": self.dialog_policy == "accept"},
                    session_id=m.get("sessionId"),
                )
                ev["handled"] = True
                self.pending_dialog = None
            else:
                self.pending_dialog = ev
            self.dialogs_seen.append(ev)
        elif method == "Page.javascriptDialogClosed":
            self.pending_dialog = None
        elif method == "Network.requestWillBeSent":
            rid = params.get("requestId")
            if rid:
                self.inflight_requests.add(rid)
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            rid = params.get("requestId")
            if rid:
                self.inflight_requests.discard(rid)

    def send(self, method, params=None, session_id=None, timeout=30):
        mid = self._send_raw(method, params, session_id=session_id)
        while True:
            m = json.loads(self.ws.recv(timeout=timeout))
            if "id" not in m and "method" in m:
                self._handle_event(m)
                if method == "Runtime.evaluate" and self.pending_dialog is not None:
                    raise DialogPendingError(self.pending_dialog)
                continue
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    def drain_events(self, timeout=0.05):
        while True:
            try:
                raw = self.ws.recv(timeout=timeout)
            except (TimeoutError, IndexError, EOFError, OSError):
                break
            except Exception as e:
                if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                    break
                raise
            m = json.loads(raw)
            if "id" not in m and "method" in m:
                self._handle_event(m)

    def _eval_params(self, expr, return_by_value=True, frame_id=None, session_id=None):
        params = {"expression": expr, "returnByValue": return_by_value, "awaitPromise": True}
        sid = session_id if session_id is not None else self.active_session_id
        fid = frame_id if frame_id is not None else self.active_frame_id
        if sid is None and fid and fid in self.contexts:
            params["contextId"] = self.contexts[fid]
        return params, sid

    def ev(self, expr, return_by_value=True, frame_id=None, session_id=None):
        if self.pending_dialog is not None:
            raise DialogPendingError(self.pending_dialog)
        params, sid = self._eval_params(expr, return_by_value=return_by_value, frame_id=frame_id, session_id=session_id)
        r = self.send("Runtime.evaluate", params, session_id=sid)
        res = r.get("result", {})
        if "exceptionDetails" in r:
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return res.get("value") if return_by_value else res

    def ev_top(self, expr, return_by_value=True):
        if self.pending_dialog is not None:
            raise DialogPendingError(self.pending_dialog)
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": return_by_value, "awaitPromise": True})
        res = r.get("result", {})
        if "exceptionDetails" in r:
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return res.get("value") if return_by_value else res


def build_snap_js(full=False):
    full_flag = "true" if full else "false"
    return f"""
(() => {{
  const MAX = 300;
  const FULL = {full_flag};
  const els = [];
  const seen = new Set();
  function roleOf(e){{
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
  }}
  function labelOf(e){{
    if (e.labels && e.labels.length) {{
      return [...e.labels].map(l => (l.innerText||l.textContent||'').trim().replace(/\\s+/g,' ')).filter(Boolean).join(' ').slice(0,120);
    }}
    if (e.id) {{
      try {{
        const l = document.querySelector('label[for="'+CSS.escape(e.id)+'"]');
        if (l) return (l.innerText||l.textContent||'').trim().replace(/\\s+/g,' ').slice(0,120);
      }} catch(_) {{}}
    }}
    const wrap = e.closest && e.closest('label');
    if (wrap) {{
      const cl = wrap.cloneNode(true);
      cl.querySelectorAll('input,textarea,select,button').forEach(n => n.remove());
      return (cl.innerText||cl.textContent||'').trim().replace(/\\s+/g,' ').slice(0,120);
    }}
    return '';
  }}
  function nameOf(e){{
    let n = e.getAttribute('aria-label') || e.getAttribute('title') || '';
    if (!n && e.tagName === 'IMG') n = e.getAttribute('alt') || '';
    if (!n && e.tagName !== 'SELECT') n = (e.innerText||e.textContent||'').trim().replace(/\\s+/g,' ').slice(0,120);
    if (!n && e.tagName === 'INPUT' && (e.type==='submit'||e.type==='button'||e.type==='reset')) n = e.value || '';
    if (!n) n = labelOf(e);
    if (!n && e.tagName === 'SELECT') {{
      const opt = e.options && e.selectedIndex >= 0 ? e.options[e.selectedIndex] : null;
      n = opt ? (opt.text||'').trim().slice(0,120) : '';
    }}
    if (!n && (e.tagName==='INPUT'||e.tagName==='TEXTAREA'||e.tagName==='SELECT')) n = e.getAttribute('placeholder')||e.getAttribute('name')||e.id||'';
    return n;
  }}
  function visible(e){{
    const s = getComputedStyle(e);
    if (s.display==='none'||s.visibility==='hidden'||s.opacity==='0') return false;
    const b = e.getBoundingClientRect();
    return b.width>0 && b.height>0;
  }}
  const INTER = new Set(['a','button','input','textarea','select','img','A','BUTTON','INPUT','TEXTAREA','SELECT','IMG']);
  const sel = 'a[href],button,input,textarea,select,img[alt]:not([alt=""]),[role=button],[role=link],[role=checkbox],[role=radio],[role=textbox],[contenteditable=true],h1,h2,h3';
  const root = FULL
    ? (document.body || document.documentElement)
    : (document.querySelector('main') || document.querySelector('article') || document.querySelector('#mw-content-text') || document.querySelector('#content') || document.body || document.documentElement);
  if (root) {{
    const cands = [];
    if ((root.matches && root.matches(sel)) || root.isContentEditable) cands.push(root);
    cands.push(...root.querySelectorAll(sel));
    for (const e of cands) {{
      if (els.length >= MAX) break;
      if (!INTER.has(e.tagName) && !(e.getAttribute('role')) && !e.isContentEditable && e.tabIndex < 0 && e.tagName[0] !== 'H') continue;
      if (seen.has(e)) continue;
      seen.add(e);
      let v=true; try{{v=visible(e)}}catch(_){{v=true}}
      if (e.tagName === 'IMG' && !v) continue;
      const b = e.getBoundingClientRect();
      const lbl = labelOf(e);
      const selState = (typeof e.selected==='boolean') ? e.selected : (e.hasAttribute('aria-selected') ? e.getAttribute('aria-selected')==='true' : null);
      els.push({{
        ref: 'e'+(els.length+1),
        role: roleOf(e),
        name: nameOf(e),
        tag: e.tagName.toLowerCase(),
        id: e.id || '',
        name_attr: e.getAttribute('name') || '',
        href: e.tagName==='A' ? (e.href||'') : '',
        type: e.type||'',
        placeholder: e.getAttribute('placeholder')||'',
        label: lbl,
        disabled: !!e.disabled,
        checked: (typeof e.checked==='boolean') ? e.checked : null,
        selected: selState,
        readonly: !!(e.readOnly || e.hasAttribute('readonly')),
        value: (e.value!==undefined && String(e.value).length<=60) ? String(e.value) : '',
        visible: v,
        x: Math.round(b.x + b.width/2), y: Math.round(b.y + b.height/2),
        w: Math.round(b.width), h: Math.round(b.height),
      }});
    }}
  }}
  const title = document.title;
  const url = location.href;
  const h1 = (document.querySelector('h1')||{{}}).innerText || '';
  const text = (document.body ? document.body.innerText : '').slice(0, 6000);
  return JSON.stringify({{title, url, h1: h1.trim().slice(0,200), count: els.length, truncated: els.length>=MAX, elements: els, text}});
}})()
"""


SNAP_JS = build_snap_js(full=False)


def _find_el_js(el):
    """Build a JS expression that resolves the DOM Element corresponding to snapshot entry `el`."""
    el_json = json.dumps(el, ensure_ascii=False)
    return f"""(() => {{
  const meta = {el_json};
  const tag = (meta.tag || '').toLowerCase();
  if (meta.id) {{
    const byId = document.getElementById(meta.id);
    if (byId && (!tag || byId.tagName.toLowerCase() === tag)) return byId;
  }}
  if (tag === 'a' && meta.href) {{
    const links = [...document.querySelectorAll('a')].filter(a => a.href === meta.href);
    if (links.length === 1) return links[0];
    if (links.length > 1) {{
      const nm = (meta.name || '').trim();
      const match = links.find(a => ((a.getAttribute('aria-label')||a.innerText||a.textContent||'').trim().replace(/\\s+/g,' ')) === nm);
      if (match) return match;
      return links[0];
    }}
  }}
  if (meta.name_attr) {{
    const q = (tag || '*') + '[name="' + CSS.escape(meta.name_attr) + '"]';
    const cands = [...document.querySelectorAll(q)];
    if (cands.length === 1) return cands[0];
    if (cands.length > 1) {{
      const byType = cands.find(x => !meta.type || (x.type||'') === meta.type);
      if (byType) return byType;
      return cands[0];
    }}
  }}
  const sel = 'a[href],button,input,textarea,select,img[alt]:not([alt=""]),[role=button],[role=link],[role=checkbox],[role=radio],[role=textbox],[contenteditable=true],h1,h2,h3';
  const all = [...document.querySelectorAll(sel)];
  if (document.body && document.body.isContentEditable && !all.includes(document.body)) all.unshift(document.body);
  function pickNearest(arr) {{
    if (!arr.length) return null;
    if (arr.length === 1 || typeof meta.x !== 'number' || typeof meta.y !== 'number') return arr[0];
    let best = arr[0], bestD = Infinity;
    for (const item of arr) {{
      const r = item.getBoundingClientRect();
      const dx = (r.x + r.width/2) - meta.x;
      const dy = (r.y + r.height/2) - meta.y;
      const d = dx*dx + dy*dy;
      if (d < bestD) {{ bestD = d; best = item; }}
    }}
    return best;
  }}
  const nm = (meta.name || meta.placeholder || meta.label || '').trim();
  if (nm) {{
    const hits = all.filter(x => {{
      if (tag && x.tagName.toLowerCase() !== tag) return false;
      const cand = (x.getAttribute('aria-label')||x.getAttribute('title')||(x.tagName==='IMG'?(x.getAttribute('alt')||''):'')||x.innerText||x.textContent||x.value||x.getAttribute('placeholder')||'').trim().replace(/\\s+/g,' ');
      return cand === nm || cand.slice(0, 120) === nm;
    }});
    if (hits.length) return pickNearest(hits);
  }}
  if (typeof meta.x === 'number' && typeof meta.y === 'number') {{
    const pt = document.elementFromPoint(meta.x, meta.y);
    if (pt) return pt;
  }}
  return null;
}})()"""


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


def wait_netidle(c, timeout=15, quiet_ms=500, step=0.1):
    """Wait until document is ready and 0 inflight CDP network requests remain for quiet_ms."""
    try:
        c.send("Network.enable")
    except Exception:
        pass
    start = time.time()
    deadline = start + max(0.0, float(timeout))
    quiet_sec = max(0.0, float(quiet_ms)) / 1000.0
    quiet_since = None
    while True:
        c.drain_events(timeout=0.02)
        ready = False
        try:
            ready = c.ev("document.readyState") in ("complete", "interactive")
        except DialogPendingError:
            raise
        except Exception:
            ready = False
        now = time.time()
        if ready and len(c.inflight_requests) == 0:
            if quiet_since is None:
                quiet_since = now
            if now - quiet_since >= quiet_sec:
                return True, now - start
        else:
            quiet_since = None
        remaining = deadline - now
        if remaining <= 0:
            return False, now - start
        time.sleep(min(step, remaining))


def wait_for(c, kind, value=None, timeout=15, visible=True, step=0.25, quiet_ms=500):
    """Poll CDP until condition holds or timeout expires; returns (ok, elapsed_seconds)."""
    if kind == "netidle":
        return wait_netidle(c, timeout=timeout, quiet_ms=quiet_ms)
    if kind not in ("load", "text", "url", "selector"):
        raise ValueError(f"tipo de espera no soportado: {kind}")
    start = time.time()
    deadline = start + max(0.0, float(timeout))
    while True:
        try:
            if _check_wait(c, kind, value, visible=visible):
                return True, time.time() - start
        except DialogPendingError:
            raise
        except Exception:
            pass
        remaining = deadline - time.time()
        if remaining <= 0:
            return False, time.time() - start
        time.sleep(min(step, remaining))


def wait_ready(c, timeout=15):
    ok, _ = wait_for(c, "load", None, timeout, step=0.2)
    return ok


def do_snapshot(c, full=False):
    expr = SNAP_JS if not full else build_snap_js(full=True)
    raw = c.ev(expr)
    snap = json.loads(raw) if isinstance(raw, str) else raw
    snap["ts"] = int(time.time())
    if c.active_frame_id:
        frame_url = snap.get("url") or ""
        snap["in_frame"] = frame_url
        for el in snap.get("elements", []):
            el["in_frame"] = frame_url
    _snap_path().write_text(json.dumps(snap, ensure_ascii=False))
    return snap


def load_snap():
    sp = _snap_path()
    if not sp.exists():
        raise SystemExit("sin snapshot: ejecuta primero `hb snapshot`")
    return json.loads(sp.read_text())


def find_el(snap, ref):
    for e in snap["elements"]:
        if e["ref"] == ref:
            return e
    raise SystemExit(f"ref {ref} no en snapshot (generacion obsoleta? re-snapshot)")


def _frame_viewport_offset(c):
    """Return top-level viewport (ox, oy) of the active frame, or (0, 0) at top."""
    if not c.active_frame_id:
        return 0.0, 0.0
    try:
        c.send("DOM.enable")
        owner = c.send("DOM.getFrameOwner", {"frameId": c.active_frame_id})
        bnid = owner.get("backendNodeId")
        if bnid:
            try:
                c.send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bnid})
            except Exception:
                pass
            box = c.send("DOM.getBoxModel", {"backendNodeId": bnid})
            content = (box.get("model") or {}).get("content") or []
            if len(content) >= 2:
                return float(content[0]), float(content[1])
    except Exception:
        pass
    return 0.0, 0.0


def _scroll_and_measure(c, el):
    """Scroll element into view and return fresh top-level viewport center (x, y)."""
    x, y = el["x"], el["y"]
    ox, oy = _frame_viewport_offset(c)
    try:
        find_js = _find_el_js(el)
        c.ev(f"(() => {{ const e = {find_js}; if (e && e.scrollIntoView) e.scrollIntoView({{block:'center', inline:'center'}}); }})()")
        time.sleep(0.3)
        fresh = c.ev(f"(() => {{ const e = {find_js}; if (!e) return null; const r = e.getBoundingClientRect(); return {{x: r.x + r.width/2, y: r.y + r.height/2}}; }})()")
        if isinstance(fresh, dict) and fresh.get("x") is not None and fresh.get("y") is not None:
            return float(fresh["x"]) + ox, float(fresh["y"]) + oy
    except DialogPendingError:
        raise
    except Exception:
        pass
    return x + ox, y + oy


def click_xy(c, x, y, el=None):
    # Scroll target into view FIRST (snapshot coords may be stale/offscreen),
    # then re-measure viewport coords, then dispatch trusted mouse events.
    try:
        if el is not None:
            x, y = _scroll_and_measure(c, el)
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
    ps = pages()
    _, target = resolve_active(ps)
    cfg = load_config()
    with ws_connect(target) as ws:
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
    def f(c):
        _run_action_waits(c, args)
        click_xy(c, el["x"], el["y"], el)
        # clicar cambia URL en la mayoria de enlaces; esperar a que termine la navegacion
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
        s = do_snapshot(c)
        out = {"clicked": args.ref, "name": el["name"], "title": s["title"], "url": s["url"], "count": s["count"]}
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
    ps = pages()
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
    ps = pages()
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


def cmd_cookies(args):
    def f(c):
        url = c.ev_top("location.href") or ""
        res = c.send("Network.getCookies", {"urls": [url]} if url else {})
        raw = res.get("cookies") or []
        out_cookies = []
        for ck in raw:
            val = str(ck.get("value", ""))
            entry = {
                "name": ck.get("name", ""),
                "domain": ck.get("domain", ""),
                "path": ck.get("path", ""),
                "expires": ck.get("expires", -1),
                "httpOnly": bool(ck.get("httpOnly")),
                "secure": bool(ck.get("secure")),
                "value_length": len(val),
            }
            if args.show_values:
                entry["value"] = val
            out_cookies.append(entry)
        print(json.dumps({"url": url, "count": len(out_cookies), "cookies": out_cookies}, ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_cookie_set(args):
    def f(c):
        url = c.ev_top("location.href") or ""
        parsed = urllib.parse.urlparse(url)
        domain = args.domain or parsed.hostname or ""
        params = {
            "name": args.name,
            "value": args.value,
            "path": args.path,
            "secure": bool(args.secure),
            "httpOnly": bool(args.http_only),
        }
        if domain:
            params["domain"] = domain
        elif url:
            params["url"] = url
        if args.expires is not None:
            params["expires"] = args.expires
        res = c.send("Network.setCookie", params)
        ok = bool(res.get("success", True))
        out = {"ok": ok, "name": args.name, "domain": domain, "path": args.path, "value_length": len(args.value)}
        print(json.dumps(out, ensure_ascii=False))
        if not ok:
            sys.exit(1)
    with_page(f, use_frame=False)


def cmd_reload(args):
    clear_frame()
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


def cmd_viewport(args):
    def f(c):
        if args.width == "clear":
            c.send("Emulation.clearDeviceMetricsOverride")
            s = do_snapshot(c)
            print(json.dumps({"viewport": "default", "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
            return
        if args.height is None:
            raise SystemExit("uso: viewport <ancho> <alto> | viewport clear")
        try:
            w = int(args.width)
            h = int(args.height)
        except ValueError:
            raise SystemExit("ancho y alto deben ser enteros")
        c.send("Emulation.setDeviceMetricsOverride", {
            "width": w,
            "height": h,
            "deviceScaleFactor": args.scale,
            "mobile": bool(args.mobile),
        })
        s = do_snapshot(c)
        print(json.dumps({"viewport": {"width": w, "height": h, "mobile": bool(args.mobile)}, "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
    with_page(f)


def cmd_navigate(args):
    clear_frame()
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
        out = {"title": s["title"], "url": s["url"], "h1": s["h1"], "count": s["count"]}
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
        r = c.send("Page.captureScreenshot", {"format": "png"})
        Path(out).write_bytes(base64.b64decode(r["data"]))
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
    clear_frame()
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
    with_page(f, use_frame=False)


def cmd_newtab(args):
    clear_frame()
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
    with_page(f, use_frame=False)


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


def main():
    p = argparse.ArgumentParser(prog="hb", description="Hermes browser CLI (CDP, refs estables)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sn = sub.add_parser("snapshot")
    sn.add_argument("--full", action="store_true")

    t = sub.add_parser("text")
    t.add_argument("--chars", type=int, default=6000)
    t.add_argument("--selector", default=None)

    ck = sub.add_parser("click"); ck.add_argument("ref")
    ty = sub.add_parser("type"); ty.add_argument("ref"); ty.add_argument("text"); ty.add_argument("--clear", action="store_true")
    fl = sub.add_parser("fill"); fl.add_argument("ref"); fl.add_argument("text")
    ch = sub.add_parser("check"); ch.add_argument("ref")
    uch = sub.add_parser("uncheck"); uch.add_argument("ref")
    se = sub.add_parser("select"); se.add_argument("ref"); se.add_argument("text")
    for act in (ck, ty, fl, ch, uch, se):
        act.add_argument("--wait-text", default=None)
        act.add_argument("--wait-selector", default=None)
        act.add_argument("--timeout", type=float, default=15.0)

    op = sub.add_parser("options"); op.add_argument("ref")
    cs = sub.add_parser("choose"); cs.add_argument("ref"); cs.add_argument("value")

    pr = sub.add_parser("press"); pr.add_argument("ref"); pr.add_argument("key"); pr.add_argument("--mod", action="append", default=[])
    pk = sub.add_parser("presskey"); pk.add_argument("key"); pk.add_argument("--mod", action="append", default=[])

    hv = sub.add_parser("hover"); hv.add_argument("ref"); hv.add_argument("--screenshot", nargs="?", const="__AUTO__", default="")
    sr = sub.add_parser("scroll"); sr.add_argument("target"); sr.add_argument("dy", nargs="?", default=None)
    dr = sub.add_parser("drag"); dr.add_argument("ref_a"); dr.add_argument("ref_b")

    sub.add_parser("frames")
    fr = sub.add_parser("frame"); fr.add_argument("target")
    dg = sub.add_parser("dialog"); dg.add_argument("action", choices=["accept", "dismiss"]); dg.add_argument("prompt_text", nargs="?", default=None)
    cf = sub.add_parser("config"); cf.add_argument("key", nargs="?", default=None); cf.add_argument("value", nargs="?", default=None)

    up = sub.add_parser("upload"); up.add_argument("ref"); up.add_argument("files", nargs="+")
    jf = sub.add_parser("jsfile"); jf.add_argument("path")
    co = sub.add_parser("cookies"); co.add_argument("--show-values", action="store_true")
    cos = sub.add_parser("cookie-set"); cos.add_argument("name"); cos.add_argument("value")
    cos.add_argument("--domain", default=""); cos.add_argument("--path", default="/")
    cos.add_argument("--secure", action="store_true"); cos.add_argument("--http-only", action="store_true")
    cos.add_argument("--expires", type=float, default=None)

    rl = sub.add_parser("reload"); rl.add_argument("--hard", action="store_true")
    sub.add_parser("back")
    sub.add_parser("forward")
    vp = sub.add_parser("viewport"); vp.add_argument("width"); vp.add_argument("height", nargs="?", default=None)
    vp.add_argument("--scale", type=float, default=1.0); vp.add_argument("--mobile", action="store_true")

    nv = sub.add_parser("navigate"); nv.add_argument("url")
    fd = sub.add_parser("find"); fd.add_argument("query")
    js = sub.add_parser("js"); js.add_argument("expr")
    sc = sub.add_parser("screenshot"); sc.add_argument("--out", default="")
    sub.add_parser("tabs")
    tb = sub.add_parser("tab"); tb.add_argument("target")
    nt = sub.add_parser("newtab"); nt.add_argument("url", nargs="?", default="about:blank")
    ct = sub.add_parser("closetab"); ct.add_argument("target", nargs="?", default=None)

    wt = sub.add_parser("wait")
    wt.add_argument("kind", choices=["selector", "text", "load", "url", "netidle"])
    wt.add_argument("value", nargs="?", default=None)
    wt.add_argument("--timeout", type=float, default=15.0)
    wt.add_argument("--any", action="store_true")
    wt.add_argument("--quiet-ms", type=int, default=500)

    args = p.parse_args()
    dispatch = {
        "snapshot": cmd_snapshot,
        "text": cmd_text,
        "click": cmd_click,
        "type": cmd_type,
        "fill": cmd_fill,
        "check": cmd_check,
        "uncheck": cmd_uncheck,
        "options": cmd_options,
        "choose": cmd_choose,
        "select": cmd_select,
        "press": cmd_press,
        "presskey": cmd_presskey,
        "hover": cmd_hover,
        "scroll": cmd_scroll,
        "drag": cmd_drag,
        "frames": cmd_frames,
        "frame": cmd_frame,
        "dialog": cmd_dialog,
        "config": cmd_config,
        "upload": cmd_upload,
        "jsfile": cmd_jsfile,
        "cookies": cmd_cookies,
        "cookie-set": cmd_cookie_set,
        "reload": cmd_reload,
        "back": cmd_back,
        "forward": cmd_forward,
        "viewport": cmd_viewport,
        "navigate": cmd_navigate,
        "find": cmd_find,
        "js": cmd_js,
        "screenshot": cmd_screenshot,
        "tabs": cmd_tabs,
        "tab": cmd_tab,
        "newtab": cmd_newtab,
        "closetab": cmd_closetab,
        "wait": cmd_wait,
    }
    dispatch[args.cmd](args)


if __name__ == "__main__":
    main()
