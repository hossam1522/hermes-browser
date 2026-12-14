#!/usr/bin/env python3
"""hermes-browser CLI: drive a persistent Chromium over CDP without the model writing code.

Commands print compact JSON. Refs (e1, e2...) are stable within a snapshot generation,
like Claude-in-Chrome element ids. CDP endpoint: HB_CDP env (default http://127.0.0.1:9224).
State: snapshot json in HB_STATE env (default ~/.cache/hermes-browser/<port>/).
"""
import argparse, base64, io, json, os, re, secrets, socket, subprocess, sys, time, urllib.parse, urllib.request
from collections import deque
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


def _emulate_path():
    return _state_dir() / "emulate.json"


def _net_path():
    return _state_dir() / f"net-{PORT}.jsonl"


def _net_config_path():
    return _state_dir() / "net_config.json"


def _console_path():
    return _state_dir() / "console.jsonl"


def _collector_path():
    return _state_dir() / "collector.json"


def _records_dir():
    return _state_dir() / "records"


def _record_active_path():
    return _records_dir() / ".active"


def _trace_active_path():
    return _state_dir() / "trace_active.json"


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


_REAL_PAGES = pages
_REAL_WS_CONNECT = ws_connect


def _is_real_runtime():
    return pages is _REAL_PAGES and ws_connect is _REAL_WS_CONNECT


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
  const links = [];
  const seenHref = new Set();
  const images = [];
  if (root) {{
    for (const a of root.querySelectorAll('a[href]')) {{
      const href = a.href || a.getAttribute('href') || '';
      if (!href || seenHref.has(href)) continue;
      seenHref.add(href);
      const txt = (a.getAttribute('aria-label') || a.innerText || a.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 120);
      links.push({{text: txt, href}});
      if (links.length >= 500) break;
    }}
    for (const img of root.querySelectorAll('img')) {{
      const b = img.getBoundingClientRect();
      const src = img.currentSrc || img.getAttribute('src') || img.getAttribute('data-src') || '';
      images.push({{
        alt: (img.getAttribute('alt') || '').trim().slice(0, 120),
        src,
        w: Math.round(b.width || img.naturalWidth || 0),
        h: Math.round(b.height || img.naturalHeight || 0),
      }});
      if (images.length >= 300) break;
    }}
  }}
  const og = {{}};
  document.querySelectorAll('meta[property^="og:"]').forEach(m => {{
    const k = m.getAttribute('property');
    if (k) og[k] = m.getAttribute('content') || '';
  }});
  const descEl = document.querySelector('meta[name="description"]') || document.querySelector('meta[property="og:description"]');
  const canEl = document.querySelector('link[rel="canonical"]');
  const meta = {{
    title: document.title || '',
    description: descEl ? (descEl.getAttribute('content') || '') : '',
    canonical: canEl ? (canEl.getAttribute('href') || '') : '',
    lang: (document.documentElement && document.documentElement.lang) || '',
    og,
  }};
  const title = document.title;
  const url = location.href;
  const h1 = (document.querySelector('h1')||{{}}).innerText || '';
  const text = (document.body ? document.body.innerText : '').slice(0, 6000);
  return JSON.stringify({{title, url, h1: h1.trim().slice(0,200), count: els.length, truncated: els.length>=MAX, elements: els, text, links, images, meta}});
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


def _check_covered_by(c, el, fx, fy):
    """Best-effort check whether an overlay covers `el` at frame-local point (fx, fy)."""
    try:
        find_js = _find_el_js(el)
        cov = c.ev(f"""(() => {{
  const e = {find_js};
  if (!e) return null;
  const hit = document.elementFromPoint({float(fx)}, {float(fy)});
  if (!hit || hit === e || e.contains(hit) || hit.contains(e)) return null;
  return {{tag: (hit.tagName || '').toLowerCase(), id: hit.id || ''}};
}})()""")
        if isinstance(cov, dict) and cov.get("tag"):
            return cov
    except DialogPendingError:
        raise
    except Exception:
        pass
    return None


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
        cov = click_xy(c, el["x"], el["y"], el)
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
    if _is_real_runtime():
        _collector_stop_if_target(tid)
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


PDF_FORMATS = {
    "letter": (8.5, 11.0, "Letter"),
    "a4": (8.27, 11.69, "A4"),
    "legal": (8.5, 14.0, "Legal"),
}


def cmd_pdf(args):
    fmt_key = (args.format or "Letter").strip().lower()
    if fmt_key not in PDF_FORMATS:
        raise SystemExit(f"formato PDF invalido: {args.format} (usa Letter|A4|Legal)")
    pw, ph, canonical_fmt = PDF_FORMATS[fmt_key]
    out_path = Path(args.out) if args.out else (_state_dir() / f"pdf-{int(time.time())}.pdf")
    params = {
        "landscape": bool(args.landscape),
        "printBackground": not bool(args.no_background),
        "scale": float(args.scale),
        "paperWidth": pw,
        "paperHeight": ph,
    }
    for arg_name, cdp_name in (
        ("margin_top_mm", "marginTop"),
        ("margin_bottom_mm", "marginBottom"),
        ("margin_left_mm", "marginLeft"),
        ("margin_right_mm", "marginRight"),
    ):
        val = getattr(args, arg_name, None)
        if val is not None:
            params[cdp_name] = round(float(val) / 25.4, 4)

    def f(c):
        try:
            r = c.send("Page.printToPDF", params)
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            sys.exit(1)
        data_b64 = r.get("data") or ""
        raw = base64.b64decode(data_b64)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw)
        pages_cnt = len(re.findall(rb"/Type\s*/Page\b(?!s)", raw))
        out = {"ok": True, "path": str(out_path), "bytes": len(raw), "format": canonical_fmt}
        if pages_cnt > 0:
            out["pages"] = pages_cnt
        print(json.dumps(out, ensure_ascii=False))

    with_page(f, use_frame=False)


EMULATE_PRESETS = {
    "desktop": {
        "width": 1440,
        "height": 900,
        "deviceScaleFactor": 1,
        "mobile": False,
        "touch": False,
        "ua": "",
    },
    "mobile": {
        "width": 390,
        "height": 844,
        "deviceScaleFactor": 3,
        "mobile": True,
        "touch": True,
        "ua": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    },
    "tablet": {
        "width": 768,
        "height": 1024,
        "deviceScaleFactor": 2,
        "mobile": True,
        "touch": True,
        "ua": "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    },
}


def _emulate_clear_cmds():
    return [
        ("Emulation.clearDeviceMetricsOverride", {}, False),
        ("Emulation.setTouchEmulationEnabled", {"enabled": False}, True),
        ("Emulation.setUserAgentOverride", {"userAgent": ""}, True),
        ("Emulation.clearGeolocationOverride", {}, True),
        ("Emulation.setTimezoneOverride", {"timezoneId": ""}, True),
        ("Emulation.setLocaleOverride", {"locale": ""}, True),
        ("Network.setExtraHTTPHeaders", {"headers": {}}, True),
    ]


def _apply_cdp_ops(c, ops):
    notes = []
    for method, params, soft in ops:
        try:
            c.send(method, params)
        except Exception as e:
            if not soft:
                raise
            notes.append(f"{method}: {e}")
    return notes


def cmd_emulate(args):
    action = (args.action or "").strip().lower()
    rest = list(args.rest or [])
    if action == "status":
        st = _read_json(_emulate_path(), {"active": False, "preset": None})
        print(json.dumps(st, ensure_ascii=False))
        return

    st = _read_json(_emulate_path(), {"active": False, "preset": None})
    ops = []
    out = {"ok": True, "emulate": action}

    if action in EMULATE_PRESETS:
        if rest:
            raise SystemExit(f"uso: emulate {action}")
        p = EMULATE_PRESETS[action]
        ops.append(("Emulation.setDeviceMetricsOverride", {
            "width": p["width"],
            "height": p["height"],
            "deviceScaleFactor": p["deviceScaleFactor"],
            "mobile": p["mobile"],
        }, False))
        ops.append(("Emulation.setTouchEmulationEnabled", {"enabled": p["touch"]}, True))
        ops.append(("Emulation.setUserAgentOverride", {"userAgent": p["ua"]}, True))
        st.update({
            "active": action != "desktop",
            "preset": action,
            "viewport": {"width": p["width"], "height": p["height"], "dpr": p["deviceScaleFactor"], "mobile": p["mobile"], "touch": p["touch"]},
            "ua": p["ua"],
            "updated_at": int(time.time()),
        })
        out.update({"width": p["width"], "height": p["height"], "dpr": p["deviceScaleFactor"], "mobile": p["mobile"], "touch": p["touch"]})
        if p["ua"]:
            out["ua"] = p["ua"]
    elif action == "clear":
        if rest:
            raise SystemExit("uso: emulate clear")
        ops = _emulate_clear_cmds()
        st = {"active": False, "preset": None, "updated_at": int(time.time())}
        out["active"] = False
    elif action == "ua":
        if not rest:
            raise SystemExit('uso: emulate ua "<UA string>" | emulate ua clear')
        ua_str = "" if (len(rest) == 1 and rest[0] == "clear") else " ".join(rest)
        ops.append(("Network.setUserAgentOverride", {"userAgent": ua_str}, False))
        st.update({"active": bool(ua_str) or st.get("active", False), "ua": ua_str, "updated_at": int(time.time())})
        out["ua"] = ua_str
    elif action == "geo":
        if len(rest) == 1 and rest[0] == "clear":
            ops.append(("Emulation.clearGeolocationOverride", {}, False))
            st.pop("geo", None)
            st["updated_at"] = int(time.time())
            out["cleared"] = True
        elif len(rest) == 2:
            try:
                lat = float(rest[0])
                lng = float(rest[1])
            except ValueError:
                raise SystemExit("uso: emulate geo <lat> <lng> | emulate geo clear")
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
                raise SystemExit("coordenadas fuera de rango (-90..90, -180..180)")
            ops.append(("Emulation.setGeolocationOverride", {"latitude": lat, "longitude": lng, "accuracy": 100}, False))
            st.update({"active": True, "geo": {"latitude": lat, "longitude": lng}, "updated_at": int(time.time())})
            out.update({"latitude": lat, "longitude": lng, "note": "Solo dominio Emulation; el permiso de geolocalizacion depende del navegador/sitio"})
        else:
            raise SystemExit("uso: emulate geo <lat> <lng> | emulate geo clear")
    elif action == "tz":
        if len(rest) != 1:
            raise SystemExit('uso: emulate tz "<IANA>" | emulate tz clear')
        tz_id = "" if rest[0] == "clear" else rest[0]
        ops.append(("Emulation.setTimezoneOverride", {"timezoneId": tz_id}, False))
        if tz_id:
            st.update({"active": True, "tz": tz_id, "updated_at": int(time.time())})
        else:
            st.pop("tz", None)
            st["updated_at"] = int(time.time())
        out["tz"] = tz_id
    elif action == "lang":
        if len(rest) != 1:
            raise SystemExit("uso: emulate lang <locale> | emulate lang clear")
        loc = "" if rest[0] == "clear" else rest[0]
        headers = {"Accept-Language": loc} if loc else {}
        ops.append(("Network.setExtraHTTPHeaders", {"headers": headers}, False))
        ops.append(("Emulation.setLocaleOverride", {"locale": loc}, True))
        if loc:
            st.update({"active": True, "lang": loc, "updated_at": int(time.time())})
        else:
            st.pop("lang", None)
            st["updated_at"] = int(time.time())
        out["lang"] = loc
    else:
        raise SystemExit(f"accion emulate desconocida: {action}")

    if action == "clear" and _is_real_runtime():
        _collector_try_request({"cmd": "configure", "clear_emulation": True})

    def f(c):
        try:
            notes = _apply_cdp_ops(c, ops)
        except Exception as e:
            if action == "ua":
                # Fallback to Emulation.setUserAgentOverride if Network fails
                try:
                    c.send("Emulation.setUserAgentOverride", {"userAgent": out.get("ua", "")})
                    notes = []
                except Exception as e2:
                    print(json.dumps({"ok": False, "emulate": action, "error": str(e2)}, ensure_ascii=False))
                    sys.exit(1)
            else:
                print(json.dumps({"ok": False, "emulate": action, "error": str(e)}, ensure_ascii=False))
                sys.exit(1)
        if notes:
            out["notes"] = notes

    with_page(f, use_frame=False)
    _write_json(_emulate_path(), st)

    if action != "clear" and _is_real_runtime():
        # Keep emulation active across subsequent CLI invocations via the shared collector session.
        hold_ops = [[m, prm, soft] for m, prm, soft in ops]
        keep = (action != "desktop") or bool(st.get("geo") or st.get("tz") or st.get("lang"))
        _collector_sync_emulation(hold_ops, keep=keep)

    print(json.dumps(out, ensure_ascii=False))


_NET_ALLOWED_KEYS = ("ts", "requestId", "method", "url", "type", "status", "mime", "encodedDataLength", "errorText", "canceled")
_RING_CAP = 500


def _read_jsonl(path):
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out


def _write_jsonl_atomic(path, items):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    content = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items)
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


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


def _trim_console_entries(entries, cap=_RING_CAP):
    if cap and len(entries) > cap:
        return entries[-cap:]
    return entries


def _net_bodies_enabled():
    cfg = _read_json(_net_config_path(), {})
    return bool(cfg.get("bodies", False))


def _set_net_bodies_enabled(val):
    cfg = _read_json(_net_config_path(), {})
    cfg["bodies"] = bool(val)
    _write_json(_net_config_path(), cfg)


def _format_console_args(args_list):
    parts = []
    for a in args_list or []:
        if not isinstance(a, dict):
            parts.append(str(a)[:500])
            continue
        if "value" in a:
            v = a["value"]
            parts.append(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
        elif "description" in a:
            parts.append(str(a["description"]))
        else:
            parts.append(str(a.get("type", "")))
    return " ".join(parts)[:2000]


class CollectorDaemon:
    """Single background CDP collector handling Network, Runtime/Log, Tracing, and Emulation keepalive."""

    def __init__(self, ws, target_id="", ws_url=""):
        self.ws = ws
        self.target_id = target_id
        self.ws_url = ws_url
        self._id = 0
        self.net = False
        self.console = False
        self.bodies = _net_bodies_enabled()
        self.tracing = False
        self.emulation_ops = []
        self.trace_events = []
        self.trace_complete = False
        self._net_lines = 0
        self._console_lines = 0
        self.running = True
        self.token = secrets.token_hex(16)

    def _next_id(self):
        self._id += 1
        return self._id

    def cdp_send(self, method, params=None, timeout=15):
        mid = self._next_id()
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            rem = max(0.05, deadline - time.time())
            raw = self.ws.recv(timeout=rem)
            m = json.loads(raw)
            if "id" not in m and "method" in m:
                self.handle_event(m)
                continue
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    def handle_event(self, m):
        method = m.get("method")
        params = m.get("params") or {}
        if self.net:
            ev = None
            if method == "Network.requestWillBeSent":
                req = params.get("request") or {}
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "request",
                    "requestId": params.get("requestId", ""),
                    "method": req.get("method", ""),
                    "url": req.get("url", ""),
                    "type": params.get("type", ""),
                }
            elif method == "Network.responseReceived":
                resp = params.get("response") or {}
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "response",
                    "requestId": params.get("requestId", ""),
                    "status": resp.get("status"),
                    "mime": resp.get("mimeType", ""),
                    "type": params.get("type", ""),
                }
            elif method == "Network.loadingFinished":
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "finished",
                    "requestId": params.get("requestId", ""),
                    "encodedDataLength": params.get("encodedDataLength", 0),
                }
            elif method == "Network.loadingFailed":
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "failed",
                    "requestId": params.get("requestId", ""),
                    "errorText": params.get("errorText", ""),
                    "canceled": bool(params.get("canceled")),
                }
            if ev and ev.get("requestId"):
                np = _net_path()
                np.parent.mkdir(parents=True, exist_ok=True)
                with np.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                self._net_lines += 1
                if self._net_lines > 800:
                    merged = _merge_net_entries(_read_jsonl(np), cap=_RING_CAP)
                    _write_jsonl_atomic(np, merged)
                    self._net_lines = len(merged)

        if self.console:
            cent = None
            if method == "Runtime.consoleAPICalled":
                frames = (params.get("stackTrace") or {}).get("callFrames") or []
                top = frames[0] if frames else {}
                cent = {
                    "ts": round(time.time(), 3),
                    "kind": "console",
                    "level": params.get("type", "log"),
                    "text": _format_console_args(params.get("args")),
                    "url": top.get("url", ""),
                    "line": top.get("lineNumber"),
                }
            elif method == "Runtime.exceptionThrown":
                ed = params.get("exceptionDetails") or {}
                exc = ed.get("exception") or {}
                msg = exc.get("description") or exc.get("value") or ed.get("text") or "Uncaught exception"
                cent = {
                    "ts": round(time.time(), 3),
                    "kind": "exception",
                    "level": "error",
                    "text": str(msg)[:2000],
                    "url": ed.get("url", ""),
                    "line": ed.get("lineNumber"),
                }
            elif method == "Log.entryAdded":
                ent = params.get("entry") or {}
                cent = {
                    "ts": round(time.time(), 3),
                    "kind": "log",
                    "level": ent.get("level", "info"),
                    "source": ent.get("source", ""),
                    "text": str(ent.get("text", ""))[:2000],
                    "url": ent.get("url", ""),
                    "line": ent.get("lineNumber"),
                }
            if cent is not None:
                cp = _console_path()
                cp.parent.mkdir(parents=True, exist_ok=True)
                with cp.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(cent, ensure_ascii=False) + "\n")
                self._console_lines += 1
                if self._console_lines > _RING_CAP:
                    trimmed = _trim_console_entries(_read_jsonl(cp), cap=_RING_CAP)
                    _write_jsonl_atomic(cp, trimmed)
                    self._console_lines = len(trimmed)

        if self.tracing:
            if method == "Tracing.dataCollected":
                vals = params.get("value") or []
                if isinstance(vals, list):
                    self.trace_events.extend(vals)
            elif method == "Tracing.tracingComplete":
                self.trace_complete = True

    def _maybe_idle_stop(self):
        return not (self.net or self.console or self.tracing or bool(self.emulation_ops))

    def _switch_target_if_needed(self, tid, ws_url):
        if not tid or tid == self.target_id or not ws_url:
            return
        try:
            self.ws.close()
        except Exception:
            pass
        self.ws = ws_connect({"webSocketDebuggerUrl": ws_url})
        self.target_id = tid
        self.ws_url = ws_url
        if self.net:
            self.cdp_send("Network.enable")
        if self.console:
            self.cdp_send("Runtime.enable")
            try:
                self.cdp_send("Log.enable")
            except Exception:
                pass

    def handle_ipc(self, req):
        cmd = req.get("cmd")
        if cmd == "ping":
            return {
                "ok": True,
                "pid": os.getpid(),
                "targetId": self.target_id,
                "net": self.net,
                "console": self.console,
                "bodies": self.bodies,
                "tracing": self.tracing,
                "emulation": bool(self.emulation_ops),
            }
        if cmd == "configure":
            self._switch_target_if_needed(req.get("targetId"), req.get("ws_url"))
            if "net" in req and req["net"] is not None:
                want_net = bool(req["net"])
                if want_net and not self.net:
                    self.cdp_send("Network.enable")
                elif not want_net and self.net:
                    try:
                        self.cdp_send("Network.disable")
                    except Exception:
                        pass
                self.net = want_net
            if "console" in req and req["console"] is not None:
                want_con = bool(req["console"])
                if want_con and not self.console:
                    self.cdp_send("Runtime.enable")
                    try:
                        self.cdp_send("Log.enable")
                    except Exception:
                        pass
                self.console = want_con
            if "bodies" in req and req["bodies"] is not None:
                self.bodies = bool(req["bodies"])
            if req.get("clear_emulation"):
                for m, prm, soft in _emulate_clear_cmds():
                    try:
                        self.cdp_send(m, prm)
                    except Exception:
                        if not soft:
                            raise
                self.emulation_ops = []
            if "emulation" in req and req["emulation"] is not None:
                ops = req["emulation"]
                for item in ops:
                    m, prm, soft = item[0], item[1], bool(item[2]) if len(item) > 2 else True
                    try:
                        self.cdp_send(m, prm)
                    except Exception:
                        if not soft:
                            raise
                self.emulation_ops = ops if req.get("keep_emulation", True) else []
            stopping = self._maybe_idle_stop()
            if stopping:
                self.running = False
            return {"ok": True, "net": self.net, "console": self.console, "bodies": self.bodies, "stopping": stopping}
        if cmd == "get_body":
            rid = req.get("requestId", "")
            try:
                res = self.cdp_send("Network.getResponseBody", {"requestId": rid})
                return {"ok": True, "body": res.get("body", ""), "base64Encoded": bool(res.get("base64Encoded"))}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        if cmd == "clear_net":
            np = _net_path()
            if np.exists():
                np.write_text("", encoding="utf-8")
            self._net_lines = 0
            return {"ok": True}
        if cmd == "clear_console":
            cp = _console_path()
            if cp.exists():
                cp.write_text("", encoding="utf-8")
            self._console_lines = 0
            return {"ok": True}
        if cmd == "trace_start":
            self._switch_target_if_needed(req.get("targetId"), req.get("ws_url"))
            cats = req.get("categories") or "devtools.timeline"
            self.trace_events = []
            self.trace_complete = False
            self.cdp_send("Tracing.start", {"categories": cats})
            self.tracing = True
            return {"ok": True, "tracing": True, "categories": cats}
        if cmd == "trace_stop":
            if not self.tracing:
                return {"ok": False, "error": "no hay traza activa"}
            self.trace_complete = False
            self.cdp_send("Tracing.end")
            deadline = time.time() + 15.0
            while not self.trace_complete and time.time() < deadline:
                try:
                    raw = self.ws.recv(timeout=0.2)
                    m = json.loads(raw)
                    if "id" not in m and "method" in m:
                        self.handle_event(m)
                except Exception as e:
                    if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                        continue
                    break
            out_path = Path(req.get("out") or (_state_dir() / f"trace-{int(time.time())}.json"))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"traceEvents": self.trace_events}, ensure_ascii=False)
            out_path.write_text(payload, encoding="utf-8")
            ev_count = len(self.trace_events)
            self.trace_events = []
            self.tracing = False
            if self._maybe_idle_stop():
                self.running = False
            return {"ok": True, "path": str(out_path), "events": ev_count, "bytes": len(payload.encode("utf-8"))}
        if cmd == "stop":
            self.running = False
            return {"ok": True, "stopping": True}
        return {"ok": False, "error": f"comando collector desconocido: {cmd}"}


def _collector_rpc(info, payload, timeout=15.0):
    port = int(info["port"])
    token = info["token"]
    req = dict(payload)
    req["token"] = token
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
            if b"\n" in buf:
                break
    line = buf.decode("utf-8", errors="replace").splitlines()[0]
    return json.loads(line)


def _collector_try_request(payload, timeout=5.0):
    info = _read_json(_collector_path(), {})
    if not info or not info.get("port") or not info.get("token"):
        return None
    try:
        return _collector_rpc(info, payload, timeout=timeout)
    except Exception:
        return None


def _collector_stop_if_target(tid):
    info = _read_json(_collector_path(), {})
    if info and info.get("targetId") == tid:
        _collector_try_request({"cmd": "stop"}, timeout=2.0)


def _ensure_collector(target):
    info = _read_json(_collector_path(), {})
    if info and info.get("port") and info.get("token"):
        try:
            res = _collector_rpc(info, {"cmd": "ping"}, timeout=1.5)
            if res.get("ok"):
                return info
        except Exception:
            pass
    # Spawn detached collector process
    log_path = _state_dir() / "collector.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_f:
        subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "_collector",
                "--ws",
                target["webSocketDebuggerUrl"],
                "--target-id",
                page_id(target),
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_f,
            env={**os.environ, "HB_CDP": CDP, "HB_STATE": str(_state_dir())},
        )
    deadline = time.time() + 5.0
    while time.time() < deadline:
        info = _read_json(_collector_path(), {})
        if info and info.get("port") and info.get("token"):
            try:
                res = _collector_rpc(info, {"cmd": "ping"}, timeout=1.0)
                if res.get("ok"):
                    return info
            except Exception:
                pass
        time.sleep(0.05)
    raise SystemExit("no se pudo iniciar el collector en segundo plano")


def _collector_sync_emulation(hold_ops, keep=True):
    if not keep:
        _collector_try_request({"cmd": "configure", "emulation": hold_ops, "keep_emulation": False})
        return
    ps = pages()
    _, target = resolve_active(ps)
    info = _ensure_collector(target)
    _collector_rpc(info, {
        "cmd": "configure",
        "targetId": page_id(target),
        "ws_url": target["webSocketDebuggerUrl"],
        "emulation": hold_ops,
        "keep_emulation": True,
    })


def cmd__collector(args):
    cp = _collector_path()
    ws_target = {"webSocketDebuggerUrl": args.ws}
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.setblocking(False)
    srv_port = srv.getsockname()[1]

    with ws_connect(ws_target) as ws:
        daemon = CollectorDaemon(ws, target_id=args.target_id, ws_url=args.ws)

        def write_meta():
            _write_json(cp, {
                "pid": os.getpid(),
                "port": srv_port,
                "token": daemon.token,
                "targetId": daemon.target_id,
                "ws_url": daemon.ws_url,
                "net": daemon.net,
                "console": daemon.console,
                "bodies": daemon.bodies,
                "tracing": daemon.tracing,
                "emulation": bool(daemon.emulation_ops),
            })

        write_meta()
        try:
            while daemon.running:
                # 1. Drain CDP events
                for _ in range(50):
                    try:
                        raw = daemon.ws.recv(timeout=0.05)
                        m = json.loads(raw)
                        if "id" not in m and "method" in m:
                            daemon.handle_event(m)
                    except (TimeoutError, IndexError):
                        break
                    except Exception as e:
                        if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                            break
                        daemon.running = False
                        break
                if not daemon.running:
                    break
                # 2. Accept IPC requests
                while True:
                    try:
                        conn, _ = srv.accept()
                    except BlockingIOError:
                        break
                    with conn:
                        conn.settimeout(5.0)
                        data = b""
                        while b"\n" not in data:
                            ch = conn.recv(65536)
                            if not ch:
                                break
                            data += ch
                        if not data:
                            continue
                        try:
                            req = json.loads(data.decode("utf-8", errors="replace").splitlines()[0])
                            if req.get("token") != daemon.token:
                                resp = {"ok": False, "error": "unauthorized"}
                            else:
                                resp = daemon.handle_ipc(req)
                                write_meta()
                        except Exception as e:
                            resp = {"ok": False, "error": str(e)}
                        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            try:
                srv.close()
            except Exception:
                pass
            if cp.exists():
                try:
                    cur = _read_json(cp, {})
                    if cur.get("pid") == os.getpid():
                        cp.unlink()
                except Exception:
                    pass


def _collector_status():
    res = _collector_try_request({"cmd": "ping"}, timeout=0.8)
    return res if isinstance(res, dict) and res.get("ok") else None


def cmd_net(args):
    subcmd = args.net_cmd
    if subcmd == "start":
        ps = pages()
        _, target = resolve_active(ps)
        if _is_real_runtime():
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


def cmd_console(args):
    action = "clear" if args.clear else (args.action or "list")
    if action == "start":
        ps = pages()
        _, target = resolve_active(ps)
        if _is_real_runtime():
            info = _ensure_collector(target)
            _collector_rpc(info, {
                "cmd": "configure",
                "targetId": page_id(target),
                "ws_url": target["webSocketDebuggerUrl"],
                "console": True,
            })
        else:
            def f(c):
                c.send("Runtime.enable")
                c.send("Log.enable")
            with_page(f, use_frame=False)
        print(json.dumps({"ok": True, "capturing": True, "targetId": page_id(target), "file": str(_console_path())}, ensure_ascii=False))
        return

    if action == "stop":
        res = _collector_try_request({"cmd": "configure", "console": False})
        print(json.dumps({"ok": True, "capturing": False, "stopped_collector": bool(res and res.get("stopping"))}, ensure_ascii=False))
        return

    if action == "clear":
        cp = _console_path()
        if cp.exists():
            cp.write_text("", encoding="utf-8")
        _collector_try_request({"cmd": "clear_console"})
        print(json.dumps({"ok": True, "cleared": True, "file": str(cp)}, ensure_ascii=False))
        return

    cp = _console_path()
    all_entries = _trim_console_entries(_read_jsonl(cp), cap=_RING_CAP)
    total = len(all_entries)
    limit = max(0, int(args.limit))
    entries = all_entries[-limit:] if limit else all_entries
    st = _collector_status()
    print(json.dumps({
        "count": len(entries),
        "total": total,
        "capturing": bool(st and st.get("console")),
        "entries": entries,
    }, ensure_ascii=False))


def _validate_rec_name(name):
    if not name or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise SystemExit(f"nombre de grabacion invalido: {name}")
    return name


def _active_record_name():
    ap = _record_active_path()
    if not ap.exists():
        return None
    name = ap.read_text(encoding="utf-8").strip()
    return name or None


def _record_extract_summary(output_text, exit_code):
    summary = {"ok": exit_code == 0}
    lines = [ln.strip() for ln in (output_text or "").splitlines() if ln.strip()]
    if not lines:
        return summary
    last = lines[-1]
    try:
        obj = json.loads(last)
        if isinstance(obj, dict):
            if "ok" in obj:
                summary["ok"] = bool(obj["ok"]) and (exit_code == 0)
            for k in ("title", "url", "count", "error"):
                if k in obj and obj[k] is not None:
                    summary[k] = obj[k]
            return summary
    except Exception:
        pass
    summary["output"] = last[:200]
    return summary


def cmd_record(args):
    subcmd = args.record_cmd
    rdir = _records_dir()
    rdir.mkdir(parents=True, exist_ok=True)
    ap = _record_active_path()

    if subcmd == "start":
        name = _validate_rec_name(args.name or f"rec-{int(time.time())}")
        ap.write_text(name, encoding="utf-8")
        rec_file = rdir / f"{name}.jsonl"
        if not rec_file.exists():
            rec_file.write_text("", encoding="utf-8")
        print(json.dumps({"ok": True, "recording": name, "path": str(rec_file)}, ensure_ascii=False))
        return

    if subcmd == "stop":
        cur = _active_record_name()
        if not cur:
            print(json.dumps({"ok": False, "error": "no hay grabacion activa"}, ensure_ascii=False))
            sys.exit(1)
        if args.name and args.name != cur:
            raise SystemExit(f"grabacion activa es '{cur}', no '{args.name}'")
        ap.unlink(missing_ok=True)
        rec_file = rdir / f"{cur}.jsonl"
        steps = _read_jsonl(rec_file)
        print(json.dumps({"ok": True, "stopped": cur, "steps": len(steps), "path": str(rec_file)}, ensure_ascii=False))
        return

    if subcmd == "list":
        cur = _active_record_name()
        items = []
        for p in sorted(rdir.glob("*.jsonl")):
            steps = _read_jsonl(p)
            items.append({
                "name": p.stem,
                "path": str(p),
                "steps": len(steps),
                "active": p.stem == cur,
                "mtime": int(p.stat().st_mtime),
            })
        print(json.dumps({"active": cur, "count": len(items), "records": items}, ensure_ascii=False))
        return

    if subcmd == "replay":
        cand = Path(args.target)
        if cand.is_file():
            rec_file = cand
        else:
            name = args.target[:-6] if args.target.endswith(".jsonl") else args.target
            _validate_rec_name(name)
            rec_file = rdir / f"{name}.jsonl"
        if not rec_file.is_file():
            raise SystemExit(f"grabacion no encontrada: {args.target}")
        steps = _read_jsonl(rec_file)
        plan = [{"step": i + 1, "argv": st.get("argv", [])} for i, st in enumerate(steps) if isinstance(st.get("argv"), list)]
        if args.dry_run:
            print(json.dumps({"dry_run": True, "path": str(rec_file), "steps": len(plan), "plan": plan}, ensure_ascii=False))
            return
        env = {**os.environ, "HB_CDP": CDP, "HB_STATE": str(_state_dir())}
        results = []
        all_ok = True
        for item in plan:
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), *item["argv"]],
                capture_output=True,
                text=True,
                env=env,
            )
            summ = _record_extract_summary(proc.stdout, proc.returncode)
            results.append({"step": item["step"], "argv": item["argv"], "returncode": proc.returncode, "summary": summ})
            if proc.returncode != 0:
                all_ok = False
                break
        out = {"ok": all_ok, "path": str(rec_file), "executed": len(results), "total": len(plan), "results": results}
        print(json.dumps(out, ensure_ascii=False))
        if not all_ok:
            sys.exit(1)


def cmd_trace(args):
    action = args.action
    if action == "start":
        ps = pages()
        _, target = resolve_active(ps)
        if _is_real_runtime():
            info = _ensure_collector(target)
            res = _collector_rpc(info, {
                "cmd": "trace_start",
                "targetId": page_id(target),
                "ws_url": target["webSocketDebuggerUrl"],
                "categories": args.categories,
            })
            if not res.get("ok"):
                print(json.dumps(res, ensure_ascii=False))
                sys.exit(1)
            print(json.dumps({"ok": True, "tracing": True, "categories": args.categories, "targetId": page_id(target)}, ensure_ascii=False))
        else:
            def f(c):
                c.send("Tracing.start", {"categories": args.categories})
                _write_json(_trace_active_path(), {"started_at": int(time.time()), "categories": args.categories})
                print(json.dumps({"ok": True, "tracing": True, "categories": args.categories, "targetId": page_id(target)}, ensure_ascii=False))
            with_page(f, use_frame=False)
        return

    if action == "stop":
        if _is_real_runtime():
            res = _collector_try_request({"cmd": "trace_stop", "out": args.out}, timeout=20.0)
            if not res or not res.get("ok"):
                print(json.dumps({"ok": False, "error": (res or {}).get("error", "no hay traza activa")}, ensure_ascii=False))
                sys.exit(1)
            print(json.dumps(res, ensure_ascii=False))
        else:
            def f(c):
                events = []
                done = False
                c._trace_orig_handle = c._handle_event

                def _cap_event(m):
                    nonlocal done
                    if m.get("method") == "Tracing.dataCollected":
                        vals = (m.get("params") or {}).get("value") or []
                        if isinstance(vals, list):
                            events.extend(vals)
                    elif m.get("method") == "Tracing.tracingComplete":
                        done = True
                    c._trace_orig_handle(m)

                c._handle_event = _cap_event
                c.send("Tracing.end")
                deadline = time.time() + 10.0
                while not done and time.time() < deadline:
                    try:
                        c.drain_events(timeout=0.05)
                    except Exception:
                        break
                out_path = Path(args.out) if args.out else (_state_dir() / f"trace-{int(time.time())}.json")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                payload = json.dumps({"traceEvents": events}, ensure_ascii=False)
                out_path.write_text(payload, encoding="utf-8")
                tp = _trace_active_path()
                if tp.exists():
                    tp.unlink()
                print(json.dumps({"ok": True, "path": str(out_path), "events": len(events), "bytes": len(payload.encode("utf-8"))}, ensure_ascii=False))
            with_page(f, use_frame=False)


def cmd_links(args):
    snap = load_snap()
    base_url = snap.get("url", "")
    base_host = urllib.parse.urlparse(base_url).netloc.lower()
    raw_links = snap.get("links")
    if raw_links is None:
        raw_links = [{"text": e.get("name", ""), "href": e.get("href", "")} for e in snap.get("elements", []) if e.get("tag") == "a" and e.get("href")]
    seen = set()
    out = []
    for item in raw_links:
        href = str(item.get("href") or "").strip()
        if not href:
            continue
        abs_href = urllib.parse.urljoin(base_url, href) if base_url else href
        if abs_href in seen:
            continue
        if args.same_host and base_host:
            link_host = urllib.parse.urlparse(abs_href).netloc.lower()
            if link_host and link_host != base_host:
                continue
        seen.add(abs_href)
        out.append({"text": str(item.get("text") or ""), "href": abs_href})
    print(json.dumps({"url": base_url, "count": len(out), "same_host": bool(args.same_host), "links": out}, ensure_ascii=False))


def cmd_images(args):
    snap = load_snap()
    raw_imgs = snap.get("images")
    if raw_imgs is None:
        raw_imgs = [
            {"alt": e.get("name", ""), "src": e.get("src", ""), "w": e.get("w", 0), "h": e.get("h", 0)}
            for e in snap.get("elements", [])
            if e.get("tag") == "img"
        ]
    imgs = [
        {"alt": str(i.get("alt") or ""), "src": str(i.get("src") or ""), "w": int(i.get("w") or 0), "h": int(i.get("h") or 0)}
        for i in raw_imgs
    ]
    print(json.dumps({"url": snap.get("url", ""), "count": len(imgs), "images": imgs}, ensure_ascii=False))


def cmd_meta(args):
    if _snap_path().exists():
        snap = load_snap()
        if isinstance(snap.get("meta"), dict):
            m = dict(snap["meta"])
            m.setdefault("url", snap.get("url", ""))
            print(json.dumps(m, ensure_ascii=False))
            return
        print(json.dumps({
            "url": snap.get("url", ""),
            "title": snap.get("title", ""),
            "description": "",
            "canonical": "",
            "lang": "",
            "og": {},
        }, ensure_ascii=False))
        return

    def f(c):
        s = do_snapshot(c)
        m = dict(s.get("meta") or {})
        m.setdefault("url", s.get("url", ""))
        print(json.dumps(m, ensure_ascii=False))
    with_page(f)


def cmd_attr(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    attr_json = json.dumps(args.attr)
    def f(c):
        find_js = _find_el_js(el)
        res = c.ev(f"(() => {{ const e = {find_js}; if (!e) return {{found: false}}; const v = e.getAttribute({attr_json}); return {{found: true, present: v !== null, value: v}}; }})()")
        if not isinstance(res, dict) or not res.get("found"):
            raise SystemExit(f"elemento no encontrado en DOM para {args.ref}")
        print(json.dumps({
            "ref": args.ref,
            "attr": args.attr,
            "present": bool(res.get("present")),
            "value": res.get("value"),
        }, ensure_ascii=False))
    with_page(f)


class _TeeStream:
    def __init__(self, orig, buf):
        self.orig = orig
        self.buf = buf

    def write(self, s):
        self.buf.write(s)
        return self.orig.write(s)

    def flush(self):
        self.orig.flush()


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

    nv = sub.add_parser("navigate"); nv.add_argument("url"); nv.add_argument("--settle", action="store_true")
    fd = sub.add_parser("find"); fd.add_argument("query")
    js = sub.add_parser("js"); js.add_argument("expr")
    sc = sub.add_parser("screenshot"); sc.add_argument("--out", default=""); sc.add_argument("--full", action="store_true")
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

    pdf_p = sub.add_parser("pdf")
    pdf_p.add_argument("--out", default="")
    pdf_p.add_argument("--landscape", action="store_true")
    pdf_p.add_argument("--no-background", action="store_true")
    pdf_p.add_argument("--format", default="Letter")
    pdf_p.add_argument("--scale", type=float, default=1.0)
    pdf_p.add_argument("--margin-top-mm", type=float, default=None)
    pdf_p.add_argument("--margin-bottom-mm", type=float, default=None)
    pdf_p.add_argument("--margin-left-mm", type=float, default=None)
    pdf_p.add_argument("--margin-right-mm", type=float, default=None)

    em_p = sub.add_parser("emulate")
    em_p.add_argument("action")
    em_p.add_argument("rest", nargs=argparse.REMAINDER)

    net_p = sub.add_parser("net")
    net_sub = net_p.add_subparsers(dest="net_cmd", required=True)
    net_sub.add_parser("start")
    net_sub.add_parser("stop")
    net_ls = net_sub.add_parser("list")
    net_ls.add_argument("--filter", default="")
    net_ls.add_argument("--type", default="")
    net_ls.add_argument("--limit", type=int, default=50)
    net_sub.add_parser("clear")
    net_bd_cfg = net_sub.add_parser("bodies")
    net_bd_cfg.add_argument("mode", nargs="?", choices=["on", "off"], default=None)
    net_bd = net_sub.add_parser("body")
    net_bd.add_argument("request_id")

    con_p = sub.add_parser("console")
    con_p.add_argument("action", nargs="?", choices=["start", "stop", "list", "clear"], default="list")
    con_p.add_argument("--limit", type=int, default=50)
    con_p.add_argument("--clear", action="store_true")

    rec_p = sub.add_parser("record")
    rec_sub = rec_p.add_subparsers(dest="record_cmd", required=True)
    rec_st = rec_sub.add_parser("start"); rec_st.add_argument("name", nargs="?", default=None)
    rec_sp = rec_sub.add_parser("stop"); rec_sp.add_argument("name", nargs="?", default=None)
    rec_sub.add_parser("list")
    rec_rp = rec_sub.add_parser("replay"); rec_rp.add_argument("target"); rec_rp.add_argument("--dry-run", action="store_true")

    tr_p = sub.add_parser("trace")
    tr_p.add_argument("action", choices=["start", "stop"])
    tr_p.add_argument("--categories", default="devtools.timeline")
    tr_p.add_argument("--out", default="")

    lk_p = sub.add_parser("links"); lk_p.add_argument("--same-host", action="store_true")
    sub.add_parser("images")
    sub.add_parser("meta")
    at_p = sub.add_parser("attr"); at_p.add_argument("ref"); at_p.add_argument("attr")

    col_p = sub.add_parser("_collector")
    col_p.add_argument("--ws", required=True)
    col_p.add_argument("--target-id", default="")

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
        "pdf": cmd_pdf,
        "emulate": cmd_emulate,
        "net": cmd_net,
        "console": cmd_console,
        "record": cmd_record,
        "trace": cmd_trace,
        "links": cmd_links,
        "images": cmd_images,
        "meta": cmd_meta,
        "attr": cmd_attr,
        "_collector": cmd__collector,
    }

    rec_name = _active_record_name() if args.cmd not in ("record", "_collector") else None
    if not rec_name:
        dispatch[args.cmd](args)
        return

    t0 = time.monotonic()
    rec_buf = io.StringIO()
    orig_stdout = sys.stdout
    sys.stdout = _TeeStream(orig_stdout, rec_buf)
    exit_code = 0
    try:
        dispatch[args.cmd](args)
    except SystemExit as e:
        exit_code = e.code if isinstance(e.code, int) else 1
        raise
    except Exception:
        exit_code = 1
        raise
    finally:
        sys.stdout = orig_stdout
        ms = int(round((time.monotonic() - t0) * 1000))
        entry = {
            "ts": round(time.time(), 3),
            "argv": list(sys.argv[1:]),
            "summary": _record_extract_summary(rec_buf.getvalue(), exit_code),
            "ms": ms,
        }
        rec_file = _records_dir() / f"{rec_name}.jsonl"
        rec_file.parent.mkdir(parents=True, exist_ok=True)
        with rec_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
