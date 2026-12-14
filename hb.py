#!/usr/bin/env python3
"""hermes-browser CLI: drive a persistent Chromium over CDP without the model writing code.

Commands print compact JSON. Refs (e1, e2...) are stable within a snapshot generation,
like Claude-in-Chrome element ids. CDP endpoint: HB_CDP env (default http://127.0.0.1:9224).
State: snapshot json in HB_STATE env (default ~/.cache/hermes-browser/<port>/).
"""
import argparse, base64, contextlib, io, json, os, re, secrets, shlex, socket, subprocess, sys, time, unicodedata, urllib.parse, urllib.request
from collections import deque
from difflib import SequenceMatcher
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


def _plans_dir():
    return _state_dir() / "plans"


def _trace_active_path():
    return _state_dir() / "trace_active.json"


def _ax_path():
    return _state_dir() / "ax.json"


def _default_downloads_dir():
    return _state_dir() / "downloads"


def _downloads_dir(cfg=None, create=False):
    cfg = cfg if cfg is not None else load_config()
    d = (cfg.get("downloads") or {}).get("dir")
    p = Path(d) if d else _default_downloads_dir()
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def clear_ax():
    p = _ax_path()
    if p.exists():
        p.unlink()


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
    return connect(target["webSocketDebuggerUrl"], open_timeout=12, max_size=64 * 1024 * 1024)


def _browser_ws_url():
    ver = http_json("/json/version")
    url = (ver or {}).get("webSocketDebuggerUrl")
    if not url:
        raise RuntimeError("webSocketDebuggerUrl no disponible en /json/version")
    return url


def with_browser(fn):
    url = _browser_ws_url()
    with ws_connect({"webSocketDebuggerUrl": url}) as ws:
        c = CDPClient(ws)
        return fn(c)


def _apply_download_behavior(dl_dir, allow=True):
    def f(bc):
        if allow:
            bc.send("Browser.setDownloadBehavior", {
                "behavior": "allow",
                "downloadPath": str(dl_dir),
                "eventsEnabled": True,
            })
        else:
            bc.send("Browser.setDownloadBehavior", {"behavior": "default"})
    return with_browser(f)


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
    clear_ax()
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
    ps = pages()
    if not ps:
        print(json.dumps({"active": None, "tabs": []}, ensure_ascii=False))
        return
    active_idx, active_target = resolve_active(ps, persist=bool(load_active()))
    print(json.dumps({"active": page_id(active_target), "tabs": format_tabs(ps, active_idx)}, ensure_ascii=False))


def cmd_tab(args):
    clear_frame()
    clear_ax()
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
    clear_ax()
    cfg = load_config()
    dl_conf = (cfg.get("downloads") or {}).get("dir")
    if dl_conf:
        try:
            _apply_download_behavior(dl_conf, allow=True)
        except Exception:
            pass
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
    st = _read_json(_emulate_path(), {})
    thr = st.get("throttle")
    if isinstance(thr, dict) and (thr.get("targetId") == tid or not thr.get("targetId")):
        st.pop("throttle", None)
        _write_json(_emulate_path(), st)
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
        st = _read_json(_emulate_path(), {})
        pm = st.get("printmedia")
        if pm in ("print", "screen"):
            try:
                c.send("Emulation.setEmulatedMedia", {"media": pm})
            except Exception:
                pass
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
        ("Emulation.setEmulatedMedia", {"media": ""}, True),
        ("Emulation.setCPUThrottlingRate", {"rate": 1}, True),
        ("Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1}, True),
    ]


def _throttle_ops(profile):
    if profile == "slow4g":
        return [
            ["Emulation.setCPUThrottlingRate", {"rate": 1}, True],
            ["Network.enable", {}, True],
            ["Network.emulateNetworkConditions", {"offline": False, "latency": 150, "downloadThroughput": 204800, "uploadThroughput": 86016}, False],
        ]
    if profile == "cpu4x":
        return [
            ["Emulation.setCPUThrottlingRate", {"rate": 4}, False],
            ["Network.enable", {}, True],
            ["Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1}, True],
        ]
    return [
        ["Emulation.setCPUThrottlingRate", {"rate": 1}, False],
        ["Network.enable", {}, True],
        ["Network.emulateNetworkConditions", {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1}, False],
    ]


def _build_hold_ops(st):
    ops = []
    vp = st.get("viewport")
    preset = st.get("preset")
    if vp and preset and preset != "desktop":
        ops.append(["Emulation.setDeviceMetricsOverride", {
            "width": vp["width"],
            "height": vp["height"],
            "deviceScaleFactor": vp.get("dpr", 1),
            "mobile": bool(vp.get("mobile", False)),
        }, False])
        if vp.get("touch") is not None:
            ops.append(["Emulation.setTouchEmulationEnabled", {"enabled": bool(vp["touch"])}, True])
    if st.get("touch") is True:
        ops.append(["Emulation.setTouchEmulationEnabled", {"enabled": True}, True])
    if st.get("ua"):
        ops.append(["Emulation.setUserAgentOverride", {"userAgent": st["ua"]}, True])
    geo = st.get("geo")
    if isinstance(geo, dict) and "latitude" in geo and "longitude" in geo:
        ops.append(["Emulation.setGeolocationOverride", {"latitude": geo["latitude"], "longitude": geo["longitude"], "accuracy": 100}, True])
    if st.get("tz"):
        ops.append(["Emulation.setTimezoneOverride", {"timezoneId": st["tz"]}, True])
    if st.get("lang"):
        ops.append(["Network.setExtraHTTPHeaders", {"headers": {"Accept-Language": st["lang"]}}, True])
        ops.append(["Emulation.setLocaleOverride", {"locale": st["lang"]}, True])
    pm = st.get("printmedia")
    if pm in ("print", "screen"):
        ops.append(["Emulation.setEmulatedMedia", {"media": pm}, True])
    thr = st.get("throttle")
    if isinstance(thr, dict) and thr.get("profile") in ("slow4g", "cpu4x"):
        ops.extend(_throttle_ops(thr["profile"]))
    perms = st.get("permissions")
    if isinstance(perms, dict):
        for pinfo in perms.values():
            if isinstance(pinfo, dict) and pinfo.get("permission") and pinfo.get("setting"):
                ops.append(["Browser.setPermission", {
                    "permission": dict(pinfo["permission"]),
                    "setting": pinfo["setting"],
                    "origin": pinfo.get("origin", ""),
                }, True])
    return ops


def _sync_state_to_collector(st):
    if not _is_real_runtime():
        return
    ops = _build_hold_ops(st)
    if ops:
        _collector_sync_emulation(ops, keep=True)
    else:
        _collector_try_request({"cmd": "configure", "clear_emulation": True})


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
        hold_ops = _build_hold_ops(st)
        keep = bool(hold_ops) and ((action != "desktop") or bool(st.get("geo") or st.get("tz") or st.get("lang") or st.get("touch") or st.get("printmedia") or st.get("throttle")))
        if not hold_ops:
            hold_ops = [[m, prm, soft] for m, prm, soft in ops]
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
        self.browser_ws = None
        self.downloads_dir = None
        self.download_events = {}
        self._net_lines = 0
        self._console_lines = 0
        self.running = True
        self.token = secrets.token_hex(16)

    def _next_id(self):
        self._id += 1
        return self._id

    def cdp_send(self, method, params=None, timeout=15):
        return self._ws_send(self.ws, method, params=params, timeout=timeout)

    def _ws_send(self, ws_obj, method, params=None, timeout=15):
        mid = self._next_id()
        ws_obj.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            rem = max(0.05, deadline - time.time())
            raw = ws_obj.recv(timeout=rem)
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

        if method == "Browser.downloadWillBegin":
            guid = params.get("guid") or ""
            if guid:
                self.download_events[guid] = {
                    "guid": guid,
                    "url": params.get("url", ""),
                    "suggestedFilename": params.get("suggestedFilename", ""),
                    "state": "inProgress",
                    "totalBytes": 0,
                    "receivedBytes": 0,
                }
        elif method == "Browser.downloadProgress":
            guid = params.get("guid") or ""
            if guid:
                ent = self.download_events.setdefault(guid, {"guid": guid})
                ent["state"] = params.get("state", ent.get("state", "inProgress"))
                ent["totalBytes"] = params.get("totalBytes", ent.get("totalBytes", 0))
                ent["receivedBytes"] = params.get("receivedBytes", ent.get("receivedBytes", 0))
                if params.get("filePath"):
                    ent["filePath"] = params.get("filePath")

    def _maybe_idle_stop(self):
        return not (self.net or self.console or self.tracing or bool(self.emulation_ops) or bool(self.downloads_dir))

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
            if "downloads_dir" in req and req["downloads_dir"] is not None:
                dl_dir = str(req["downloads_dir"])
                if dl_dir:
                    bws_url = req.get("browser_ws_url") or ""
                    if self.browser_ws is None and bws_url:
                        self.browser_ws = ws_connect({"webSocketDebuggerUrl": bws_url})
                    if self.browser_ws is not None:
                        self._ws_send(self.browser_ws, "Browser.setDownloadBehavior", {
                            "behavior": "allow",
                            "downloadPath": dl_dir,
                            "eventsEnabled": True,
                        })
                    self.downloads_dir = dl_dir
                else:
                    if self.browser_ws is not None:
                        try:
                            self._ws_send(self.browser_ws, "Browser.setDownloadBehavior", {"behavior": "default"})
                        except Exception:
                            pass
                        try:
                            self.browser_ws.close()
                        except Exception:
                            pass
                        self.browser_ws = None
                    self.downloads_dir = None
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
        if cmd == "get_downloads":
            return {"ok": True, "downloads": list(self.download_events.values())}
        if cmd == "clear_downloads":
            self.download_events.clear()
            return {"ok": True}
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
                "downloads_dir": daemon.downloads_dir,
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
                if daemon.browser_ws is not None:
                    for _ in range(50):
                        try:
                            raw = daemon.browser_ws.recv(timeout=0.01)
                            m = json.loads(raw)
                            if "id" not in m and "method" in m:
                                daemon.handle_event(m)
                        except (TimeoutError, IndexError):
                            break
                        except Exception as e:
                            if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                                break
                            try:
                                daemon.browser_ws.close()
                            except Exception:
                                pass
                            daemon.browser_ws = None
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
            if daemon.browser_ws is not None:
                try:
                    daemon.browser_ws.close()
                except Exception:
                    pass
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
            for k in ("title", "url", "count", "error", "name", "role", "href"):
                if k in obj and obj[k] is not None and obj[k] != "":
                    summary[k] = obj[k]
            if isinstance(obj.get("steps"), list) and "failed_step" in obj:
                summary["cmd"] = "batch"
                summary["steps"] = len(obj["steps"])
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
        parser, _, _ = _build_parser()
        results = []
        all_ok = True
        for item in plan:
            step_argv = list(item["argv"])
            if step_argv:
                try:
                    parsed_step = parser.parse_args(step_argv)
                    sym_err = _resolve_parsed_symbolic_refs(parsed_step, step_argv)
                except SystemExit:
                    sym_err = None
                if sym_err is not None:
                    results.append({
                        "step": item["step"],
                        "argv": item["argv"],
                        "returncode": 1,
                        "summary": {"ok": False, **sym_err},
                    })
                    all_ok = False
                    break
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), *step_argv],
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
    if not _is_real_runtime():
        return
    if not dl_dir:
        _collector_try_request({"cmd": "configure", "downloads_dir": ""})
        return
    ps = pages()
    if not ps:
        return
    _, target = resolve_active(ps)
    info = _ensure_collector(target)
    bws_url = _browser_ws_url()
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
                _apply_download_behavior(None, allow=False)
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
        _apply_download_behavior(abs_path, allow=True)
        cfg["downloads"] = {"dir": abs_path}
        save_config(cfg)
        _collector_sync_downloads(abs_path)
        print(json.dumps({"ok": True, "dir": abs_path}, ensure_ascii=False))
        return

    snap = load_snap()
    el = find_el(snap, args.target)
    dl_dir = _downloads_dir(create=True)
    if _is_real_runtime() and _collector_status():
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
        with_browser(lambda bc: (
            bc.send("Browser.setDownloadBehavior", {"behavior": "allow", "downloadPath": str(dl_dir), "eventsEnabled": True}),
            run_click_and_wait(),
        ))
    except SystemExit:
        raise
    except Exception:
        if _is_real_runtime():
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


def _storage_obj_js(area):
    return "window.localStorage" if area == "local" else "window.sessionStorage"


def cmd_storage(args):
    scmd = getattr(args, "storage_cmd", None)

    if scmd is None:
        def f(c):
            summary = c.ev("""(() => {
  const dump = (st) => {
    const keys = [];
    for (let i = 0; i < st.length; i++) {
      const k = st.key(i);
      const v = st.getItem(k);
      keys.push({key: k, length: v === null ? 0 : v.length});
    }
    keys.sort((a, b) => a.key.localeCompare(b.key));
    return {count: keys.length, keys};
  };
  return {
    origin: location.origin || '',
    url: location.href || '',
    local: dump(window.localStorage),
    session: dump(window.sessionStorage)
  };
})()""") or {}
            url = summary.get("url") or ""
            cookie_cnt = 0
            try:
                ck = c.send("Network.getCookies", {"urls": [url]} if url else {})
                cookie_cnt = len(ck.get("cookies") or [])
            except Exception:
                cookie_cnt = 0
            print(json.dumps({
                "origin": summary.get("origin", ""),
                "local": summary.get("local", {"count": 0, "keys": []}),
                "session": summary.get("session", {"count": 0, "keys": []}),
                "cookies": cookie_cnt,
            }, ensure_ascii=False))
        with_page(f)
        return

    if scmd == "get":
        st_js = _storage_obj_js(args.area)
        k_js = json.dumps(args.key)
        show_js = "true" if args.show else "false"
        def f(c):
            res = c.ev(f"""(() => {{
  const s = {st_js};
  const v = s.getItem({k_js});
  const exists = v !== null;
  const out = {{origin: location.origin || '', exists, length: exists ? v.length : 0}};
  if ({show_js} && exists) out.value = v;
  return out;
}})()""") or {}
            out = {
                "origin": res.get("origin", ""),
                "storage": args.area,
                "key": args.key,
                "exists": bool(res.get("exists")),
                "length": int(res.get("length", 0)),
                "redacted": not bool(args.show),
            }
            if args.show and res.get("exists"):
                out["value"] = res.get("value", "")
            print(json.dumps(out, ensure_ascii=False))
        with_page(f)
        return

    if scmd == "set":
        st_js = _storage_obj_js(args.area)
        k_js = json.dumps(args.key)
        v_js = json.dumps(args.value)
        def f(c):
            origin = c.ev(f"(() => {{ {st_js}.setItem({k_js}, {v_js}); return location.origin || ''; }})()") or ""
            print(json.dumps({
                "ok": True,
                "origin": origin,
                "storage": args.area,
                "key": args.key,
                "length": len(args.value),
            }, ensure_ascii=False))
        with_page(f)
        return

    if scmd == "del":
        st_js = _storage_obj_js(args.area)
        k_js = json.dumps(args.key)
        def f(c):
            res = c.ev(f"(() => {{ const s = {st_js}; const had = s.getItem({k_js}) !== null; s.removeItem({k_js}); return {{origin: location.origin || '', deleted: had}}; }})()") or {}
            print(json.dumps({
                "ok": True,
                "origin": res.get("origin", ""),
                "storage": args.area,
                "key": args.key,
                "deleted": bool(res.get("deleted")),
            }, ensure_ascii=False))
        with_page(f)
        return

    if scmd == "clear":
        area_js = json.dumps(args.area)
        def f(c):
            res = c.ev(f"""(() => {{
  const target = {area_js};
  const cleared = {{local: 0, session: 0}};
  if (target === 'local' || target === 'all') {{
    cleared.local = window.localStorage.length;
    window.localStorage.clear();
  }}
  if (target === 'session' || target === 'all') {{
    cleared.session = window.sessionStorage.length;
    window.sessionStorage.clear();
  }}
  return {{origin: location.origin || '', cleared}};
}})()""") or {}
            print(json.dumps({
                "ok": True,
                "origin": res.get("origin", ""),
                "target": args.area,
                "cleared": res.get("cleared", {"local": 0, "session": 0}),
            }, ensure_ascii=False))
        with_page(f)
        return

    if scmd == "export":
        inc_js = "true" if args.show_values else "false"
        def f(c):
            data = c.ev(f"""(() => {{
  const inc = {inc_js};
  const dump = (st) => {{
    const items = [];
    for (let i = 0; i < st.length; i++) {{
      const k = st.key(i);
      const v = st.getItem(k);
      const ent = {{key: k, length: v === null ? 0 : v.length}};
      if (inc && v !== null) ent.value = v;
      items.push(ent);
    }}
    items.sort((a, b) => a.key.localeCompare(b.key));
    return items;
  }};
  return {{
    origin: location.origin || '',
    local: dump(window.localStorage),
    session: dump(window.sessionStorage)
  }};
}})()""") or {}
            payload = {
                "origin": data.get("origin", ""),
                "exported_at": int(time.time()),
                "redacted": not bool(args.show_values),
                "local": data.get("local", []),
                "session": data.get("session", []),
            }
            if args.out:
                out_p = Path(args.out).expanduser()
                _write_json(out_p, payload)
                print(json.dumps({
                    "ok": True,
                    "path": str(out_p),
                    "origin": payload["origin"],
                    "redacted": payload["redacted"],
                    "local_count": len(payload["local"]),
                    "session_count": len(payload["session"]),
                }, ensure_ascii=False))
            else:
                print(json.dumps(payload, ensure_ascii=False))
        with_page(f)
        return

    if scmd == "import":
        in_p = Path(args.path).expanduser()
        if not in_p.is_file():
            raise SystemExit(f"archivo no encontrado: {args.path}")
        try:
            raw = json.loads(in_p.read_text(encoding="utf-8"))
        except Exception as e:
            raise SystemExit(f"JSON invalido en {args.path}: {e}")
        if not isinstance(raw, dict):
            raise SystemExit("el archivo de exportacion debe ser un objeto JSON")

        def _extract_pairs(section):
            pairs = []
            skipped = 0
            if isinstance(section, dict):
                for k, v in section.items():
                    pairs.append((str(k), "" if v is None else str(v)))
            elif isinstance(section, list):
                for ent in section:
                    if isinstance(ent, dict) and "key" in ent:
                        if "value" in ent:
                            pairs.append((str(ent["key"]), "" if ent["value"] is None else str(ent["value"])))
                        else:
                            skipped += 1
            return pairs, skipped

        loc_pairs, loc_skip = _extract_pairs(raw.get("local"))
        ses_pairs, ses_skip = _extract_pairs(raw.get("session"))
        skipped = loc_skip + ses_skip
        loc_js = json.dumps(loc_pairs)
        ses_js = json.dumps(ses_pairs)

        def f(c):
            origin = c.ev(f"""(() => {{
  for (const [k, v] of {loc_js}) window.localStorage.setItem(k, v);
  for (const [k, v] of {ses_js}) window.sessionStorage.setItem(k, v);
  return location.origin || '';
}})()""") or ""
            out = {
                "ok": True,
                "origin": origin,
                "imported": {"local": len(loc_pairs), "session": len(ses_pairs)},
                "skipped_redacted": skipped,
                "keys": {
                    "local": [k for k, _ in loc_pairs],
                    "session": [k for k, _ in ses_pairs],
                },
            }
            if args.show:
                out["values"] = {
                    "local": {k: v for k, v in loc_pairs},
                    "session": {k: v for k, v in ses_pairs},
                }
            print(json.dumps(out, ensure_ascii=False))
        with_page(f)
        return

    if scmd == "idb":
        target = args.target or "list"
        if target == "list":
            def f(c):
                res = c.ev("""(async () => {
  const origin = location.origin || '';
  if (!window.indexedDB || typeof indexedDB.databases !== 'function') {
    return {supported: false, origin, databases: [], note: 'indexedDB.databases() unavailable'};
  }
  try {
    const dbs = await indexedDB.databases();
    return {
      supported: true,
      origin,
      databases: (dbs || []).map(d => ({name: d.name || '', version: d.version || 0}))
    };
  } catch (e) {
    return {supported: false, origin, databases: [], note: String(e)};
  }
})()""") or {}
                dbs = res.get("databases") or []
                out = {
                    "origin": res.get("origin", ""),
                    "supported": bool(res.get("supported", False)),
                    "count": len(dbs),
                    "databases": dbs,
                }
                if res.get("note"):
                    out["note"] = res["note"]
                print(json.dumps(out, ensure_ascii=False))
            with_page(f)
            return

        db_js = json.dumps(target)
        def f(c):
            res = c.ev(f"""(async () => {{
  const name = {db_js};
  const origin = location.origin || '';
  if (!window.indexedDB) return {{ok: false, origin, database: name, exists: false, stores: [], note: 'indexedDB unavailable'}};
  try {{
    if (typeof indexedDB.databases === 'function') {{
      const dbs = await indexedDB.databases();
      if (!dbs.some(d => d.name === name)) {{
        return {{ok: true, origin, database: name, exists: false, stores: []}};
      }}
    }}
    return await new Promise((resolve) => {{
      const timer = setTimeout(() => resolve({{ok: false, origin, database: name, exists: true, stores: [], note: 'timeout opening IndexedDB'}}), 3000);
      let aborted = false;
      const req = indexedDB.open(name);
      req.onupgradeneeded = (ev) => {{
        aborted = true;
        try {{ ev.target.transaction.abort(); }} catch (e) {{}}
      }};
      req.onerror = () => {{
        clearTimeout(timer);
        if (aborted) resolve({{ok: true, origin, database: name, exists: false, stores: []}});
        else resolve({{ok: false, origin, database: name, exists: false, stores: [], note: String(req.error || 'open failed')}});
      }};
      req.onblocked = () => {{
        clearTimeout(timer);
        resolve({{ok: false, origin, database: name, exists: true, stores: [], note: 'database blocked'}});
      }};
      req.onsuccess = () => {{
        const db = req.result;
        const names = Array.from(db.objectStoreNames || []);
        if (!names.length) {{
          clearTimeout(timer);
          db.close();
          resolve({{ok: true, origin, database: name, exists: true, stores: []}});
          return;
        }}
        try {{
          const tx = db.transaction(names, 'readonly');
          const stores = [];
          let pending = names.length;
          for (const sn of names) {{
            const creq = tx.objectStore(sn).count();
            creq.onsuccess = () => {{
              stores.push({{name: sn, count: creq.result}});
              if (--pending === 0) {{
                clearTimeout(timer);
                db.close();
                resolve({{ok: true, origin, database: name, exists: true, stores}});
              }}
            }};
            creq.onerror = () => {{
              stores.push({{name: sn, count: null}});
              if (--pending === 0) {{
                clearTimeout(timer);
                db.close();
                resolve({{ok: true, origin, database: name, exists: true, stores}});
              }}
            }};
          }}
        }} catch (e) {{
          clearTimeout(timer);
          db.close();
          resolve({{ok: false, origin, database: name, exists: true, stores: [], note: String(e)}});
        }}
      }};
    }});
  }} catch (e) {{
    return {{ok: false, origin, database: name, exists: false, stores: [], note: String(e)}};
  }}
}})()""") or {}
            print(json.dumps(res, ensure_ascii=False))
        with_page(f)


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


def cmd_printmedia(args):
    st = _read_json(_emulate_path(), {"active": False, "preset": None})
    if args.action == "status":
        pm = st.get("printmedia")
        print(json.dumps({"ok": True, "media": pm or "none", "active": bool(pm)}, ensure_ascii=False))
        return
    media_val = "" if args.action == "clear" else args.action
    def f(c):
        c.send("Emulation.setEmulatedMedia", {"media": media_val})
    with_page(f, use_frame=False)
    if media_val:
        st["printmedia"] = media_val
        st["active"] = True
    else:
        st.pop("printmedia", None)
        st["active"] = bool(_build_hold_ops(st))
    st["updated_at"] = int(time.time())
    _write_json(_emulate_path(), st)
    _sync_state_to_collector(st)
    print(json.dumps({"ok": True, "printmedia": args.action, "active": bool(media_val)}, ensure_ascii=False))


def cmd_throttle(args):
    st = _read_json(_emulate_path(), {"active": False, "preset": None})
    if args.profile == "status":
        thr = st.get("throttle") or {}
        print(json.dumps({
            "ok": True,
            "active": bool(thr.get("profile")),
            "profile": thr.get("profile") or "none",
            "targetId": thr.get("targetId"),
        }, ensure_ascii=False))
        return
    profile = "none" if args.profile in ("none", "clear") else args.profile
    ops = _throttle_ops(profile)
    ps = pages()
    _, target = resolve_active(ps)
    tid = page_id(target)

    def f(c):
        _apply_cdp_ops(c, ops)

    with_page(f, use_frame=False)
    if profile == "none":
        st.pop("throttle", None)
        st["active"] = bool(_build_hold_ops(st))
    else:
        st["throttle"] = {"profile": profile, "targetId": tid}
        st["active"] = True
    st["updated_at"] = int(time.time())
    _write_json(_emulate_path(), st)
    _sync_state_to_collector(st)
    print(json.dumps({
        "ok": True,
        "profile": profile,
        "active": profile != "none",
        "targetId": tid if profile != "none" else None,
    }, ensure_ascii=False))


def _ax_val(field):
    if isinstance(field, dict):
        return field.get("value")
    return field


def _flatten_ax_nodes(raw_nodes, root_backend_id=None, cap=400):
    """Flatten Accessibility.getFullAXTree nodes, skipping ignored and unnamed generic nodes."""
    if not raw_nodes:
        return [], False
    by_id = {}
    for n in raw_nodes:
        nid = n.get("nodeId")
        if nid is not None:
            by_id[str(nid)] = n

    start_node = None
    if root_backend_id is not None:
        for n in raw_nodes:
            if n.get("backendDOMNodeId") == root_backend_id:
                start_node = n
                break
        if start_node is None:
            return [], False
    else:
        child_set = {str(cid) for n in raw_nodes for cid in (n.get("childIds") or [])}
        for n in raw_nodes:
            if str(n.get("nodeId")) not in child_set:
                start_node = n
                break
        if start_node is None:
            start_node = raw_nodes[0]

    has_hierarchy = any(n.get("childIds") for n in raw_nodes)
    out = []
    truncated = False
    visited = set()

    def _keep_entry(n):
        role = str(_ax_val(n.get("role")) or "")
        name = str(_ax_val(n.get("name")) or "").strip()
        if n.get("ignored") or role == "InlineTextBox":
            return False, role, name
        if role in ("generic", "none", "GenericContainer", "Ignored", "") and not name:
            return False, role, name
        return True, role, name

    if not has_hierarchy and root_backend_id is None:
        for n in raw_nodes:
            keep, role, name = _keep_entry(n)
            if not keep:
                continue
            if len(out) >= cap:
                truncated = True
                break
            ent = {"nodeId": str(n.get("nodeId", "")), "role": role, "name": name}
            val = _ax_val(n.get("value"))
            if val not in (None, ""):
                ent["value"] = val
            out.append(ent)
        return out, truncated

    def walk(node):
        nonlocal truncated
        nid = str(node.get("nodeId", ""))
        if nid in visited:
            return []
        visited.add(nid)
        keep, role, name = _keep_entry(node)
        if keep:
            if len(out) >= cap:
                truncated = True
                return []
            ent = {"nodeId": nid, "role": role, "name": name}
            val = _ax_val(node.get("value"))
            if val not in (None, ""):
                ent["value"] = val
            out.append(ent)
            kept_children = []
            for cid in node.get("childIds") or []:
                ch = by_id.get(str(cid))
                if ch is not None:
                    kept_children.extend(walk(ch))
            if kept_children:
                ent["children_refs"] = kept_children
            return [nid]
        kept_up = []
        for cid in node.get("childIds") or []:
            ch = by_id.get(str(cid))
            if ch is not None:
                kept_up.extend(walk(ch))
        return kept_up

    walk(start_node)
    return out, truncated


def _fetch_ax_tree(c, root_ref=None):
    root_bnid = None
    if root_ref:
        snap = load_snap()
        el = find_el(snap, root_ref)
        c.send("DOM.enable")
        obj = c.ev(_find_el_js(el), return_by_value=False)
        obj_id = (obj or {}).get("objectId")
        if not obj_id:
            raise SystemExit(f"elemento no encontrado en DOM para {root_ref}")
        desc = c.send("DOM.describeNode", {"objectId": obj_id})
        root_bnid = (desc.get("node") or {}).get("backendNodeId")
        if not root_bnid:
            raise SystemExit(f"no se pudo obtener backendNodeId para {root_ref}")
    try:
        c.send("Accessibility.enable")
    except Exception:
        pass
    res = c.send("Accessibility.getFullAXTree")
    raw_nodes = res.get("nodes") or []
    nodes, truncated = _flatten_ax_nodes(raw_nodes, root_backend_id=root_bnid, cap=400)
    try:
        meta = c.ev("({title: document.title || '', url: location.href || ''})") or {}
    except Exception:
        meta = {}
    return {
        "title": meta.get("title", ""),
        "url": meta.get("url", ""),
        "count": len(nodes),
        "truncated": truncated,
        "nodes": nodes,
    }


def cmd_ax(args):
    def f(c):
        try:
            payload = _fetch_ax_tree(c, root_ref=args.root)
        except SystemExit:
            raise
        except Exception as e:
            print(json.dumps({
                "ok": False,
                "error": str(e),
                "fallback": "Usa `hb snapshot` para vista DOM interactiva",
            }, ensure_ascii=False))
            sys.exit(1)
        if args.root:
            payload["root"] = args.root
        _write_json(_ax_path(), payload)
        print(json.dumps(payload, ensure_ascii=False))
    with_page(f)


def cmd_axfind(args):
    ax_p = _ax_path()
    data = None
    if ax_p.exists() and not getattr(args, "live", False):
        data = _read_json(ax_p, {})
    if not data or not isinstance(data.get("nodes"), list):
        def f(c):
            return _fetch_ax_tree(c)
        try:
            data = with_page(f)
        except Exception as e:
            print(json.dumps({
                "ok": False,
                "query": args.query,
                "error": str(e),
                "fallback": "Usa `hb find` tras `hb snapshot` para vista DOM interactiva",
            }, ensure_ascii=False))
            sys.exit(1)
        _write_json(ax_p, data)
    q = args.query.lower()
    hits = [n for n in data.get("nodes", []) if q in str(n.get("name") or "").lower()]
    print(json.dumps({
        "query": args.query,
        "count": len(hits),
        "nodes": hits,
    }, ensure_ascii=False))


def cmd_cache(args):
    if args.action != "clear":
        raise SystemExit(f"accion cache desconocida: {args.action}")
    def f(c):
        try:
            c.send("Network.enable")
        except Exception:
            pass
        browser_cleared = False
        err = None
        try:
            c.send("Network.clearBrowserCache")
            browser_cleared = True
        except Exception as e:
            err = str(e)
        js_res = {}
        try:
            js_res = c.ev("""(async () => {
  const origin = location.origin || '';
  if (!window.caches || typeof caches.keys !== 'function') {
    return {origin, supported: false, deleted: []};
  }
  const ks = await caches.keys();
  const deleted = [];
  for (const k of ks) {
    try { if (await caches.delete(k)) deleted.push(k); } catch (e) {}
  }
  return {origin, supported: true, deleted};
})()""") or {}
        except Exception as e:
            js_res = {"origin": "", "supported": False, "deleted": [], "note": str(e)}
        deleted = js_res.get("deleted") or []
        out = {
            "ok": browser_cleared,
            "origin": js_res.get("origin", ""),
            "browser_cache_cleared": browser_cleared,
            "cache_storage_supported": bool(js_res.get("supported", False)),
            "deleted_caches": deleted,
            "deleted_count": len(deleted),
        }
        if err:
            out["error"] = err
        if js_res.get("note"):
            out["note"] = js_res["note"]
        print(json.dumps(out, ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_perf(args):
    def f(c):
        try:
            c.send("Performance.enable")
        except Exception:
            pass
        res = c.send("Performance.getMetrics")
        metrics = {}
        for m in res.get("metrics") or []:
            if isinstance(m, dict) and "name" in m:
                metrics[m["name"]] = m.get("value")
        nav_info = c.ev("""(() => {
  const nav = (performance.getEntriesByType && performance.getEntriesByType('navigation')[0]) || null;
  return {
    title: document.title || '',
    url: location.href || '',
    navigation: nav ? {
      type: nav.type || '',
      domContentLoaded: Math.round(nav.domContentLoadedEventEnd || 0),
      loadEvent: Math.round(nav.loadEventEnd || 0),
      responseEnd: Math.round(nav.responseEnd || 0),
      duration: Math.round(nav.duration || 0)
    } : null
  };
})()""") or {}
        print(json.dumps({
            "title": nav_info.get("title", ""),
            "url": nav_info.get("url", ""),
            "metrics": metrics,
            "navigation": nav_info.get("navigation"),
        }, ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_sw(args):
    def f(c):
        res = c.ev("""(async () => {
  const origin = location.origin || '';
  if (!navigator.serviceWorker || typeof navigator.serviceWorker.getRegistrations !== 'function') {
    return {supported: false, origin, registrations: []};
  }
  try {
    const regs = await navigator.serviceWorker.getRegistrations();
    return {
      supported: true,
      origin,
      registrations: regs.map(r => {
        const sw = r.active || r.waiting || r.installing;
        return {
          scope: r.scope || '',
          state: sw ? (sw.state || '') : 'none',
          scriptURL: sw ? (sw.scriptURL || '') : '',
          updateViaCache: r.updateViaCache || ''
        };
      })
    };
  } catch (e) {
    return {supported: false, origin, registrations: [], note: String(e)};
  }
})()""") or {}
        regs = res.get("registrations") or []
        out = {
            "origin": res.get("origin", ""),
            "supported": bool(res.get("supported", False)),
            "count": len(regs),
            "registrations": regs,
        }
        if res.get("note"):
            out["note"] = res["note"]
        print(json.dumps(out, ensure_ascii=False))
    with_page(f, use_frame=False)


PERMISSION_MAP = {
    "geolocation": ({"name": "geolocation"}, "geolocation"),
    "notifications": ({"name": "notifications"}, "notifications"),
    "camera": ({"name": "camera"}, "videoCapture"),
    "microphone": ({"name": "microphone"}, "audioCapture"),
    "clipboard-read": ({"name": "clipboard-read"}, "clipboardReadWrite"),
    "clipboard-write": ({"name": "clipboard-write"}, "clipboardSanitizedWrite"),
    "midi": ({"name": "midi"}, "midi"),
    "midi-sysex": ({"name": "midi", "sysex": True}, "midiSysex"),
    "sensors": ({"name": "sensors"}, "sensors"),
    "idle-detection": ({"name": "idle-detection"}, "idleDetection"),
    "local-fonts": ({"name": "local-fonts"}, "localFonts"),
    "window-management": ({"name": "window-management"}, "windowManagement"),
    "persistent-storage": ({"name": "persistent-storage"}, "durableStorage"),
    "background-sync": ({"name": "background-sync"}, "backgroundSync"),
}


def cmd_permission(args):
    pname = (args.name or "").strip().lower()
    action = (args.action or "").strip().lower()
    if pname not in PERMISSION_MAP:
        print(json.dumps({
            "ok": False,
            "permission": args.name,
            "action": action,
            "error": f"permiso desconocido: {args.name}",
            "supported": sorted(PERMISSION_MAP.keys()),
        }, ensure_ascii=False))
        return
    desc, grant_type = PERMISSION_MAP[pname]

    def get_origin(c):
        return c.ev_top("location.origin || ''") or ""

    origin = args.origin or with_page(get_origin, use_frame=False)

    def apply_perm(client):
        if action == "grant":
            try:
                client.send("Browser.setPermission", {"permission": dict(desc), "setting": "granted", "origin": origin})
            except Exception:
                params = {"permissions": [grant_type]}
                if origin:
                    params["origin"] = origin
                client.send("Browser.grantPermissions", params)
        elif action == "deny":
            client.send("Browser.setPermission", {"permission": dict(desc), "setting": "denied", "origin": origin})
        elif action == "prompt":
            client.send("Browser.setPermission", {"permission": dict(desc), "setting": "prompt", "origin": origin})
        elif action == "reset":
            try:
                client.send("Browser.setPermission", {"permission": dict(desc), "setting": "prompt", "origin": origin})
            except Exception:
                client.send("Browser.resetPermissions", {})

    try:
        try:
            with_browser(apply_perm)
        except Exception as e_bw:
            if _is_real_runtime() and "webSocketDebuggerUrl" in str(e_bw):
                raise
            with_page(apply_perm, use_frame=False)
        st = _read_json(_emulate_path(), {"active": False, "preset": None})
        perms = st.get("permissions") if isinstance(st.get("permissions"), dict) else {}
        pkey = f"{origin}|{pname}"
        if action in ("grant", "deny"):
            perms[pkey] = {
                "origin": origin,
                "permission": dict(desc),
                "setting": "granted" if action == "grant" else "denied",
            }
            st["permissions"] = perms
            st["active"] = True
        else:
            perms.pop(pkey, None)
            if perms:
                st["permissions"] = perms
            else:
                st.pop("permissions", None)
            st["active"] = bool(_build_hold_ops(st))
        st["updated_at"] = int(time.time())
        _write_json(_emulate_path(), st)
        _sync_state_to_collector(st)
        print(json.dumps({
            "ok": True,
            "permission": pname,
            "action": action,
            "origin": origin,
        }, ensure_ascii=False))
    except Exception as e:
        print(json.dumps({
            "ok": False,
            "permission": pname,
            "action": action,
            "origin": origin,
            "error": str(e),
        }, ensure_ascii=False))


class _TeeStream:
    def __init__(self, orig, buf):
        self.orig = orig
        self.buf = buf

    def write(self, s):
        self.buf.write(s)
        return self.orig.write(s)

    def flush(self):
        self.orig.flush()


_BATCH_MAX_STEPS = 50
_BATCH_MAX_DEPTH = 3
_BATCH_FOREACH_DEFAULT_MAX = 20
_BATCH_FOREACH_HARD_CAP = 50
_BATCH_WHILE_DEFAULT_MAX = 5
_BATCH_WHILE_HARD_CAP = 20
_BATCH_SUBSTEP_BUDGET = 500
_BATCH_CONTROL_KEYS = frozenset({"if", "foreach", "while"})
_BATCH_EXPR_OPS = frozenset({
    "url_contains",
    "url_is",
    "title_contains",
    "page_contains",
    "page_not_contains",
    "var_set",
    "var_is",
})
_BATCH_SUMMARY_CAP = 600
_BATCH_BANNED_CMDS = frozenset({"batch", "_collector", "replay", "plan"})
_BATCH_SKIP_KEYS = frozenset({
    "elements", "nodes", "entries", "requests", "cookies",
    "local", "session", "postData", "body", "headers",
    "links", "images", "options", "tabs", "records", "traceEvents",
})
_BATCH_SECRET_VALUE_CMDS = frozenset({"fill", "storage", "cookies", "cookie-set"})
_BATCH_SINGLE_REF_CMDS = frozenset({
    "click", "type", "fill", "check", "uncheck", "select",
    "options", "choose", "press", "hover", "upload", "attr", "tap", "swipe",
})
_BATCH_PAIR_REF_CMDS = frozenset({"drag", "touchmove"})
_BATCH_ASSERT_STR_KEYS = (
    "assert_url_contains",
    "assert_text",
    "assert_page_contains",
    "assert_page_not_contains",
    "assert_title_contains",
)
_REF_RE = re.compile(r"^e\d+$")
_ROLE_HINT_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_-]*$")
_VAR_REF_RE = re.compile(r"\$\$([A-Za-z0-9_.]+)|\$(prev|[1-9][0-9]*)\.([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_VAR_RE = re.compile(r"(?:PASS|SECRET|TOKEN|KEY|AUTH)", re.IGNORECASE)
_PLAN_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def _redact_secret_text(text, secret_values, exact_short=None):
    """Replace secret values with '***' in printed errors or redacted summaries."""
    if not isinstance(text, str) or not text or not secret_values:
        return text
    out = text
    for sv in sorted(secret_values, key=len, reverse=True):
        if not sv:
            continue
        if len(sv) >= 3:
            out = out.replace(sv, "***")
        elif exact_short and sv in exact_short:
            out = re.sub(r"(?<=['\"\s=:])" + re.escape(sv) + r"(?=['\"\s,;]|$)", "***", out)
    return out


def _redact_secret_obj(obj, secret_values, exact_short=None):
    """Recursively redact secret values across strings in dicts and lists."""
    if not secret_values:
        return obj
    if isinstance(obj, str):
        return _redact_secret_text(obj, secret_values, exact_short=exact_short)
    if isinstance(obj, list):
        return [_redact_secret_obj(v, secret_values, exact_short=exact_short) for v in obj]
    if isinstance(obj, dict):
        return {k: _redact_secret_obj(v, secret_values, exact_short=exact_short) for k, v in obj.items()}
    return obj


def _batch_err(msg, exit_code=1, secret_values=None, **extra):
    if secret_values:
        msg = _redact_secret_text(msg, secret_values, exact_short=secret_values)
        extra = _redact_secret_obj(extra, secret_values, exact_short=secret_values)
    out = {"ok": False, "error": msg, **extra}
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(exit_code)


def _validate_plan_name(name):
    """Validate reusable plan name against [a-zA-Z0-9_-]{1,64} (no traversal)."""
    if (
        not isinstance(name, str)
        or ".." in name
        or "/" in name
        or "\\" in name
        or not _PLAN_NAME_RE.match(name)
    ):
        _batch_err(f"nombre de plan invalido (usa [a-zA-Z0-9_-]{{1,64}}): {name}")
    return name


def _coerce_var_value(key, val):
    """Coerce scalar JSON value from --vars-file to string."""
    if isinstance(val, str):
        return val
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if val is None:
        return ""
    _batch_err(f"--vars-file debe ser un objeto plano; clave '{key}' no es escalar ({type(val).__name__})")


def _load_batch_vars(vars_cli=None, vars_file=None, use_env=False, stdin_used=False):
    """Load variables with priority: --var > --vars-file > process env (if --env)."""
    file_vars = {}
    if vars_file is not None:
        if vars_file == "-":
            if stdin_used:
                _batch_err("no se puede usar '-' para el plan y --vars-file a la vez")
            raw_txt = sys.stdin.read()
        else:
            vf = Path(vars_file)
            if not vf.is_file():
                _batch_err(f"archivo --vars-file no encontrado: {vars_file}")
            raw_txt = vf.read_text(encoding="utf-8")
        try:
            data = json.loads(raw_txt)
        except json.JSONDecodeError as e:
            _batch_err(f"JSON invalido en --vars-file: {e}")
        if not isinstance(data, dict):
            _batch_err("--vars-file debe contener un objeto JSON plano")
        for k, v in data.items():
            if not isinstance(k, str) or not _ENV_VAR_NAME_RE.match(k):
                _batch_err(f"nombre de variable invalido en --vars-file: {k}")
            file_vars[k] = _coerce_var_value(k, v)

    cli_vars = {}
    for item in (vars_cli or []):
        if "=" not in item:
            _batch_err(f"--var invalido (espera NAME=value): {item}")
        k, v = item.split("=", 1)
        if not _ENV_VAR_NAME_RE.match(k):
            _batch_err(f"nombre de variable invalido en --var: {k}")
        cli_vars[k] = v

    vars_map = dict(os.environ) if use_env else {}
    vars_map.update(file_vars)
    vars_map.update(cli_vars)

    secret_values = set()
    for src in (file_vars, cli_vars):
        for k, v in src.items():
            if _SECRET_VAR_RE.search(k) and isinstance(v, str) and v != "":
                secret_values.add(v)
    return vars_map, secret_values


def _subst_template_str(
    text,
    vars_map,
    redact_secrets=False,
    missing_out=None,
    used_secrets_out=None,
    placeholder_missing=None,
    loop_vars=None,
    loop_values=None,
):
    """Expand ${NAME} and ${NAME:-default} with $${NAME} escape; return (result, error_or_none)."""
    if not isinstance(text, str) or "$" not in text:
        return text, None

    out = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "$":
            nxt = text.find("$", i)
            if nxt == -1:
                out.append(text[i:])
                break
            out.append(text[i:nxt])
            i = nxt
            continue

        if text.startswith("$$${", i):
            out.append("$")
            i += 2
            continue
        if text.startswith("$${", i):
            out.append("${")
            i += 3
            continue
        if text.startswith("${", i):
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                j += 1
            if depth != 0:
                return None, "unclosed '${' in variable expression"

            inner = text[i + 2 : j - 1]
            if ":-" in inner:
                raw_name, default_val = inner.split(":-", 1)
            else:
                raw_name, default_val = inner, None

            if "." in raw_name:
                base_name, attr_name = raw_name.split(".", 1)
                if not _ENV_VAR_NAME_RE.match(base_name) or not _ENV_VAR_NAME_RE.match(attr_name):
                    return None, f"invalid variable syntax: ${{{inner}}}"
            else:
                base_name, attr_name = raw_name, None
                if not _ENV_VAR_NAME_RE.match(base_name):
                    return None, f"invalid variable syntax: ${{{inner}}}"

            in_loop_scope = (
                (loop_values is not None and base_name in loop_values)
                or (loop_vars is not None and base_name in loop_vars)
            )
            if attr_name is not None and not in_loop_scope:
                return None, f"invalid variable syntax: ${{{inner}}}"

            if loop_values is not None and base_name in loop_values:
                lval = loop_values[base_name]
                if attr_name is None:
                    if isinstance(lval, dict):
                        val = str(lval.get("_primary", json.dumps(lval, ensure_ascii=False)))
                    else:
                        val = "" if lval is None else str(lval)
                    out.append(val)
                else:
                    if isinstance(lval, dict) and attr_name in lval and attr_name != "_primary":
                        av = lval[attr_name]
                        out.append("" if av is None else str(av))
                    elif default_val is not None:
                        out.append(default_val)
                    else:
                        return None, f"unresolved loop attribute '${{{raw_name}}}'"
                i = j
                continue

            if loop_vars is not None and base_name in loop_vars:
                if placeholder_missing is not None:
                    out.append(placeholder_missing)
                else:
                    out.append(f"${{{inner}}}")
                i = j
                continue

            name = base_name
            is_secret = bool(_SECRET_VAR_RE.search(name))
            if name in vars_map:
                val = vars_map[name]
                if is_secret and used_secrets_out is not None and val != "":
                    used_secrets_out.add(val)
                out.append("***" if (redact_secrets and is_secret) else val)
            elif default_val is not None:
                if is_secret and used_secrets_out is not None and default_val != "":
                    used_secrets_out.add(default_val)
                out.append("***" if (redact_secrets and is_secret) else default_val)
            else:
                if missing_out is not None and name not in missing_out:
                    missing_out.append(name)
                if placeholder_missing is not None:
                    out.append(placeholder_missing)
                else:
                    out.append(f"${{{inner}}}")
            i = j
            continue

        out.append("$")
        i += 1

    return "".join(out), None


def _batch_preflight_block(raw_steps, vars_map, secret_values, missing, depth=0, loop_vars=frozenset()):
    if not isinstance(raw_steps, list):
        _batch_err(
            "batch espera un array JSON de pasos",
            exit_code=2 if depth > 0 else 1,
            secret_values=secret_values,
        )
    if len(raw_steps) > _BATCH_MAX_STEPS:
        _batch_err(
            f"demasiados pasos ({len(raw_steps)} > {_BATCH_MAX_STEPS})",
            exit_code=2 if depth > 0 else 1,
            secret_values=secret_values,
        )

    for idx, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            continue
        to_scan = []
        if "if" in item:
            if isinstance(item.get("if"), str):
                to_scan.append(item["if"])
            for ak in _BATCH_ASSERT_STR_KEYS:
                if isinstance(item.get(ak), str):
                    to_scan.append(item[ak])
            for s in to_scan:
                _res, err = _subst_template_str(
                    s, vars_map, missing_out=missing, used_secrets_out=secret_values, loop_vars=loop_vars,
                )
                if err is not None:
                    _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
            if isinstance(item.get("then"), list):
                _batch_preflight_block(item["then"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=loop_vars)
            if isinstance(item.get("else"), list):
                _batch_preflight_block(item["else"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=loop_vars)
            continue

        if "foreach" in item:
            if isinstance(item.get("foreach"), str):
                to_scan.append(item["foreach"])
            if isinstance(item.get("filter"), str):
                to_scan.append(item["filter"])
            for s in to_scan:
                _res, err = _subst_template_str(
                    s, vars_map, missing_out=missing, used_secrets_out=secret_values, loop_vars=loop_vars,
                )
                if err is not None:
                    _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
            as_name = item.get("as", "item")
            child_loop_vars = loop_vars | ({as_name, "index"} if isinstance(as_name, str) and _ENV_VAR_NAME_RE.match(as_name) else {"index"})
            if isinstance(item.get("do"), list):
                _batch_preflight_block(item["do"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=child_loop_vars)
            continue

        if "while" in item:
            if isinstance(item.get("while"), str):
                to_scan.append(item["while"])
            for s in to_scan:
                _res, err = _subst_template_str(
                    s, vars_map, missing_out=missing, used_secrets_out=secret_values, loop_vars=loop_vars,
                )
                if err is not None:
                    _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
            if isinstance(item.get("do"), list):
                _batch_preflight_block(item["do"], vars_map, secret_values, missing, depth=depth + 1, loop_vars=loop_vars)
            continue

        if isinstance(item.get("run"), str):
            to_scan.append(item["run"])
        if isinstance(item.get("cmd"), str):
            to_scan.append(item["cmd"])
        raw_args = item.get("args")
        if isinstance(raw_args, list):
            for a in raw_args:
                if a is not None and not isinstance(a, (dict, list)):
                    to_scan.append(str(a))
        for ak in _BATCH_ASSERT_STR_KEYS:
            if isinstance(item.get(ak), str):
                to_scan.append(item[ak])

        for s in to_scan:
            _res, err = _subst_template_str(
                s,
                vars_map,
                missing_out=missing,
                used_secrets_out=secret_values,
                loop_vars=loop_vars,
            )
            if err is not None:
                _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)


def _batch_preflight_vars(raw_steps, vars_map, secret_values, allow_missing=False):
    """Scan entire plan (including control blocks) for ${...} syntax errors and missing required variables."""
    missing = []
    _batch_preflight_block(raw_steps, vars_map, secret_values, missing, depth=0, loop_vars=frozenset())
    if missing and not allow_missing:
        _batch_err(
            f"missing vars: [{','.join(missing)}]",
            exit_code=2,
            secret_values=secret_values,
            missing=missing,
        )


def _batch_expand_step_env(
    item,
    idx,
    vars_map,
    redact_secrets=False,
    placeholder_missing=None,
    secret_values=None,
    loop_vars=None,
    loop_values=None,
):
    """Expand ${VAR} in a step's run/cmd/args/assert fields; returns (cmd, step_args, asserts, step_secrets)."""
    step_secrets = set()

    def _sub(s):
        res, err = _subst_template_str(
            s,
            vars_map,
            redact_secrets=redact_secrets,
            used_secrets_out=step_secrets,
            placeholder_missing=placeholder_missing,
            loop_vars=loop_vars,
            loop_values=loop_values,
        )
        if err is not None:
            _batch_err(f"paso {idx}: {err}", step=idx, secret_values=secret_values)
        return res

    if "run" in item:
        run_str = item.get("run")
        if not isinstance(run_str, str) or not run_str.strip():
            _batch_err(f"paso {idx} tiene 'run' vacio o invalido", step=idx, secret_values=secret_values)
        expanded_run = _sub(run_str)
        try:
            tokens = shlex.split(expanded_run)
        except ValueError as e:
            _batch_err(f"paso {idx} error shlex en 'run': {e}", step=idx, secret_values=secret_values)
        if not tokens:
            _batch_err(f"paso {idx} 'run' vacio", step=idx, secret_values=secret_values)
        cmd = tokens[0]
        step_args = tokens[1:]
    elif "cmd" in item:
        raw_cmd = item.get("cmd")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            _batch_err(f"paso {idx} tiene 'cmd' vacio o invalido", step=idx, secret_values=secret_values)
        cmd = _sub(raw_cmd).strip()
        raw_args = item.get("args", [])
        if raw_args is None:
            raw_args = []
        if not isinstance(raw_args, list):
            _batch_err(f"paso {idx} ({cmd}) 'args' debe ser una lista", step=idx, cmd=cmd, secret_values=secret_values)
        step_args = []
        for a in raw_args:
            if a is None or isinstance(a, (dict, list)):
                _batch_err(f"paso {idx} ({cmd}) argumento invalido en 'args'", step=idx, cmd=cmd, secret_values=secret_values)
            step_args.append(_sub(str(a)))
    else:
        _batch_err(f"paso {idx} debe incluir 'cmd' o 'run'", step=idx, secret_values=secret_values)

    asserts = {}
    for ak in _BATCH_ASSERT_STR_KEYS:
        av = item.get(ak)
        if av is not None and not isinstance(av, str):
            _batch_err(f"paso {idx} ({cmd}) '{ak}' debe ser string", step=idx, cmd=cmd, secret_values=secret_values)
        asserts[ak] = _sub(av) if isinstance(av, str) else None

    return cmd, step_args, asserts, step_secrets


def _el_matches_role(el, role_hint):
    hint = (role_hint or "").strip().lower()
    if not hint:
        return True
    role = (el.get("role") or "").strip().lower()
    tag = (el.get("tag") or "").strip().lower()
    etype = (el.get("type") or "").strip().lower()
    if hint in (role, tag, etype):
        return True
    if role.startswith(hint + "[") or f"[{hint}]" in role:
        return True
    if hint == "textbox":
        return tag == "textarea" or (tag == "input" and etype in ("text", "email", "password", "search", "tel", "url", "number", ""))
    if hint == "button":
        return tag == "button" or role == "button" or (tag == "input" and etype in ("submit", "button", "reset"))
    if hint == "link":
        return tag == "a" or role == "link"
    if hint == "checkbox":
        return role == "checkbox" or (tag == "input" and etype == "checkbox")
    if hint == "radio":
        return role == "radio" or (tag == "input" and etype == "radio")
    return False


def _snap_candidate_names(snap, role_hint=None, limit=10):
    if not isinstance(snap, dict):
        return []
    els = snap.get("elements") or []
    if not isinstance(els, list):
        return []

    def collect(filtered):
        out = []
        seen = set()
        for el in sorted(filtered, key=lambda e: 0 if e.get("visible", True) else 1):
            nm = (el.get("name") or "").strip()
            if nm and nm not in seen:
                seen.add(nm)
                out.append(nm)
                if len(out) >= limit:
                    break
        return out

    if role_hint:
        role_els = [e for e in els if _el_matches_role(e, role_hint)]
        names = collect(role_els)
        if names:
            return names
    return collect(els)


_FUZZY_THRESHOLD = 0.72
_HEAL_MARGIN = 0.08
_ASSERT_NEEDLE_CAP = 80


def _norm_ref_text(text):
    """Lowercase and strip accents, whitespace, and punctuation for fuzzy matching."""
    if not isinstance(text, str):
        return ""
    norm = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return "".join(ch.lower() for ch in stripped if ch.isalnum())


def _el_display_name(el):
    for k in ("name", "label", "placeholder", "id", "name_attr"):
        v = (el.get(k) or "").strip()
        if v:
            return v
    return ""


def _fuzzy_score(norm_query, el):
    """Return normalized SequenceMatcher ratio in [0.0, 1.0] against element name/fallback."""
    if not norm_query:
        return 0.0
    disp = _el_display_name(el)
    norm_disp = _norm_ref_text(disp)
    if not norm_disp:
        return 0.0
    return SequenceMatcher(None, norm_query, norm_disp).ratio()


def _snap_suggestions(snap, text_query, role_hint=None, limit=3):
    """Return top-N [{name, role, score}] suggestions sorted by fuzzy similarity."""
    if not isinstance(snap, dict) or not isinstance(snap.get("elements"), list):
        return []
    norm_query = _norm_ref_text(text_query)
    scored = []
    for idx, el in enumerate(snap["elements"]):
        if not isinstance(el, dict):
            continue
        disp = _el_display_name(el)
        if not disp:
            continue
        score = _fuzzy_score(norm_query, el)
        role_miss = 0 if (not role_hint or _el_matches_role(el, role_hint)) else 1
        vis_rank = 0 if el.get("visible", True) else 1
        scored.append((score, role_miss, vis_rank, idx, disp, el))
    scored.sort(key=lambda t: (-t[0], t[1], t[2], t[3]))
    out = []
    seen = set()
    for score, _rm, _vr, _idx, disp, el in scored:
        role = (el.get("role") or el.get("tag") or "").strip()
        key = (disp, role)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": disp, "role": role, "score": round(score, 3)})
        if len(out) >= limit:
            break
    return out


def _parse_symbolic_spec(spec):
    """Parse '@text[#rolehint]' into (text_query, role_hint)."""
    raw_body = spec[1:]
    role_hint = None
    text_query = raw_body
    if "#" in raw_body:
        left, right = raw_body.rsplit("#", 1)
        if right and _ROLE_HINT_RE.match(right):
            text_query = left
            role_hint = right.lower()
    return text_query, role_hint


def _match_symbolic_tier(el, raw_query, needle, norm_needle):
    """Return (tier, meta) if `el` matches deterministically, else None."""
    raw_name = (el.get("name") or "").strip()
    name_val = raw_name.lower()
    norm_name = _norm_ref_text(raw_name)
    raw_alts = [
        (el.get(k) or "").strip()
        for k in ("label", "placeholder", "id", "name_attr")
        if (el.get(k) or "").strip()
    ]
    alt_vals = [a.lower() for a in raw_alts]
    norm_alts = [_norm_ref_text(a) for a in raw_alts]

    if raw_name == raw_query:
        return 0, "exact"
    if name_val == needle:
        return 1, "ci"
    if needle in name_val:
        return 2, "substring"
    if any(a == raw_query for a in raw_alts):
        return 3, "exact"
    if any(a == needle for a in alt_vals):
        return 4, "ci"
    if any(needle in a for a in alt_vals):
        return 5, "substring"
    if norm_needle and norm_name == norm_needle:
        return 6, "fuzzy"
    if norm_needle and norm_name and norm_needle in norm_name:
        return 7, "fuzzy"
    if norm_needle and any(na == norm_needle for na in norm_alts if na):
        return 8, "fuzzy"
    if norm_needle and any(norm_needle in na for na in norm_alts if na):
        return 9, "fuzzy"
    return None


def _resolve_symbolic_ref_detail(spec, snap):
    """Resolve '@text' / '@text#rolehint' with metadata, or return error + suggestions."""
    if not isinstance(spec, str):
        return True, spec, None, None
    if spec.startswith("@@"):
        return True, "@" + spec[2:], None, None
    if not spec.startswith("@"):
        return True, spec, None, None

    text_query, role_hint = _parse_symbolic_spec(spec)
    raw_query = text_query.strip()
    needle = raw_query.lower()
    norm_needle = _norm_ref_text(raw_query)

    if not needle:
        return False, None, {
            "error": f"symbolic ref not found: {spec}",
            "candidates": _snap_candidate_names(snap, role_hint),
            "suggestions": _snap_suggestions(snap, raw_query, role_hint),
        }, None

    if not isinstance(snap, dict) or not isinstance(snap.get("elements"), list):
        return False, None, {"error": f"symbolic ref not found: {spec}", "candidates": [], "suggestions": []}, None

    matches = []
    for idx, el in enumerate(snap["elements"]):
        if not isinstance(el, dict):
            continue
        if role_hint and not _el_matches_role(el, role_hint):
            continue
        hit = _match_symbolic_tier(el, raw_query, needle, norm_needle)
        if hit is None:
            continue
        tier, meta = hit
        vis_rank = 0 if el.get("visible", True) else 1
        matches.append((vis_rank, tier, idx, el, meta))

    if not matches and role_hint:
        unfiltered = []
        for idx, el in enumerate(snap["elements"]):
            if not isinstance(el, dict):
                continue
            hit = _match_symbolic_tier(el, raw_query, needle, norm_needle)
            if hit is None:
                continue
            tier, _meta = hit
            vis_rank = 0 if el.get("visible", True) else 1
            unfiltered.append((vis_rank, tier, idx, el, "fuzzy-role-relaxed"))
        if unfiltered:
            unfiltered.sort(key=lambda t: (t[0], t[1], t[2]))
            best_key = (unfiltered[0][0], unfiltered[0][1])
            top_tier = [t for t in unfiltered if (t[0], t[1]) == best_key]
            if len(top_tier) == 1:
                matches = top_tier

    if not matches:
        return False, None, {
            "error": f"symbolic ref not found: {spec}",
            "candidates": _snap_candidate_names(snap, role_hint),
            "suggestions": _snap_suggestions(snap, raw_query, role_hint),
        }, None

    matches.sort(key=lambda t: (t[0], t[1], t[2]))
    best_el = matches[0][3]
    best_meta = matches[0][4]
    ref_val = best_el.get("ref")
    if not ref_val:
        return False, None, {
            "error": f"symbolic ref not found: {spec}",
            "candidates": _snap_candidate_names(snap, role_hint),
            "suggestions": _snap_suggestions(snap, raw_query, role_hint),
        }, None
    resolved_info = {
        "arg": spec,
        "meta": best_meta,
        "ref": ref_val,
        "name": _el_display_name(best_el),
    }
    return True, ref_val, None, resolved_info


def _resolve_symbolic_ref(spec, snap):
    """Resolve '@text' / '@text#rolehint' against snapshot elements, or unescape '@@literal'."""
    ok, ref_val, err, _info = _resolve_symbolic_ref_detail(spec, snap)
    return ok, ref_val, err


def _heal_symbolic_ref(spec, snap):
    """Attempt unique-top fuzzy heal (score >= 0.72, margin >= 0.08 over second) for an unresolved @ref."""
    if not isinstance(spec, str) or not spec.startswith("@") or spec.startswith("@@"):
        return False, None, None
    if not isinstance(snap, dict) or not isinstance(snap.get("elements"), list):
        return False, None, None

    text_query, role_hint = _parse_symbolic_spec(spec)
    norm_query = _norm_ref_text(text_query.strip())
    if not norm_query:
        return False, None, None

    def _pick_from(pool):
        scored = []
        for idx, el in enumerate(pool):
            if not isinstance(el, dict) or not el.get("ref"):
                continue
            sc = _fuzzy_score(norm_query, el)
            if sc >= _FUZZY_THRESHOLD:
                scored.append((sc, 0 if el.get("visible", True) else 1, idx, el))
        if not scored:
            return None
        # Prefer visible candidates if any visible element meets the threshold.
        vis_scored = [t for t in scored if t[1] == 0]
        active = vis_scored if vis_scored else scored
        active.sort(key=lambda t: (-t[0], t[1], t[2]))
        top_score, _, _, top_el = active[0]
        if len(active) > 1 and (top_score - active[1][0]) < _HEAL_MARGIN:
            return None
        return top_el["ref"], round(top_score, 3)

    els = snap["elements"]
    picked = None
    if role_hint:
        role_els = [e for e in els if isinstance(e, dict) and _el_matches_role(e, role_hint)]
        picked = _pick_from(role_els)
        if picked is None:
            # Role-hint mismatch fallback: only heal if unfiltered pool has no role-filtered >= threshold hit
            # and unfiltered pool has a unique clear winner.
            has_role_hit = any(
                _fuzzy_score(norm_query, e) >= _FUZZY_THRESHOLD
                for e in role_els
            )
            if not has_role_hit:
                picked = _pick_from(els)
    else:
        picked = _pick_from(els)

    if picked is None:
        return False, None, None
    to_ref, score = picked
    return True, to_ref, {"from": spec, "to_ref": to_ref, "score": score}


def _ref_attrs_for_parsed(parsed):
    cmd = getattr(parsed, "cmd", None)
    if cmd in _BATCH_SINGLE_REF_CMDS:
        return ["ref"]
    if cmd in _BATCH_PAIR_REF_CMDS:
        return ["ref_a", "ref_b"]
    if cmd == "scroll" and getattr(parsed, "dy", None) is None and getattr(parsed, "target", None) not in ("top", "bottom", None):
        return ["target"]
    if cmd == "download" and getattr(parsed, "target", None) not in ("dir", None):
        return ["target"]
    if cmd == "ax" and getattr(parsed, "root", None) is not None:
        return ["root"]
    return []


def _resolve_parsed_symbolic_refs_detail(parsed, arg_list=None):
    """Resolve symbolic @refs on `parsed` and return (err, first_resolved_info)."""
    ref_attrs = _ref_attrs_for_parsed(parsed)
    needs_snap = any(
        isinstance(getattr(parsed, attr, None), str)
        and getattr(parsed, attr).startswith("@")
        and not getattr(parsed, attr).startswith("@@")
        for attr in ref_attrs
    )
    snap = _read_json(_snap_path(), {}) if needs_snap else None
    first_resolved = None

    for attr in ref_attrs:
        val = getattr(parsed, attr, None)
        if not isinstance(val, str) or not val.startswith("@"):
            continue
        ok, resolved, err, rinfo = _resolve_symbolic_ref_detail(val, snap)
        if not ok:
            return err, first_resolved
        if first_resolved is None and rinfo is not None:
            first_resolved = rinfo
        setattr(parsed, attr, resolved)
        if arg_list is not None:
            for i, raw_a in enumerate(arg_list):
                if raw_a == val:
                    arg_list[i] = resolved
                    break

    # Unescape leading @@literal on non-ref string args as well.
    ref_attr_set = set(ref_attrs)
    for k, v in vars(parsed).items():
        if k in ref_attr_set or k == "cmd":
            continue
        if isinstance(v, str) and v.startswith("@@"):
            setattr(parsed, k, "@" + v[2:])
    return None, first_resolved


def _resolve_parsed_symbolic_refs(parsed, arg_list=None):
    """Resolve symbolic @refs on `parsed` (and optionally `arg_list`) against latest snapshot.json."""
    err, _info = _resolve_parsed_symbolic_refs_detail(parsed, arg_list=arg_list)
    return err


def _heal_parsed_symbolic_refs(parsed):
    """Try healing unresolved @refs on a cloned Namespace; return (ok, healed_info, resolved_info)."""
    ref_attrs = _ref_attrs_for_parsed(parsed)
    snap = _read_json(_snap_path(), {})
    healed_info = None
    resolved_info = None

    for attr in ref_attrs:
        val = getattr(parsed, attr, None)
        if not isinstance(val, str) or not val.startswith("@"):
            continue
        ok, resolved, _err, rinfo = _resolve_symbolic_ref_detail(val, snap)
        if ok:
            setattr(parsed, attr, resolved)
            if resolved_info is None and rinfo is not None:
                resolved_info = rinfo
            continue
        hok, healed_ref, hinfo = _heal_symbolic_ref(val, snap)
        if not hok:
            return False, None, None
        setattr(parsed, attr, healed_ref)
        if healed_info is None:
            healed_info = hinfo

    if healed_info is None:
        return False, None, None

    ref_attr_set = set(ref_attrs)
    for k, v in vars(parsed).items():
        if k in ref_attr_set or k == "cmd":
            continue
        if isinstance(v, str) and v.startswith("@@"):
            setattr(parsed, k, "@" + v[2:])
    return True, healed_info, resolved_info


def _batch_subst_vars(step_args, results, prev_entry=None):
    """Substitute $prev.<key> and $<n>.<key> references using prior step summaries."""
    if not step_args or not any("$" in a for a in step_args):
        return list(step_args), None

    out_args = []
    for raw_arg in step_args:
        if "$" not in raw_arg:
            out_args.append(raw_arg)
            continue

        err_msg = None

        def _repl(m):
            nonlocal err_msg
            if err_msg is not None:
                return m.group(0)
            if m.group(1) is not None:
                return "$" + m.group(1)
            src = m.group(2)
            path = m.group(3)
            if src == "prev":
                target_entry = prev_entry if prev_entry is not None else (results[-1] if results else None)
                if not target_entry:
                    err_msg = f"variable no resuelta: $prev.{path} (sin paso previo)"
                    return m.group(0)
                cur = target_entry.get("summary", {})
            else:
                idx = int(src)
                if idx < 1 or idx > len(results):
                    err_msg = f"variable no resuelta: ${src}.{path} (paso {idx} no ejecutado)"
                    return m.group(0)
                cur = results[idx - 1].get("summary", {})

            for seg in path.split("."):
                if isinstance(cur, dict) and seg in cur:
                    cur = cur[seg]
                elif isinstance(cur, list) and seg.isdigit() and 0 <= int(seg) < len(cur):
                    cur = cur[int(seg)]
                else:
                    err_msg = f"variable no resuelta: ${src}.{path}"
                    return m.group(0)

            if cur is None:
                return ""
            if isinstance(cur, bool):
                return "true" if cur else "false"
            if isinstance(cur, (dict, list)):
                return json.dumps(cur, ensure_ascii=False)
            return str(cur)

        new_arg = _VAR_REF_RE.sub(_repl, raw_arg)
        if err_msg is not None:
            return None, err_msg
        out_args.append(new_arg)

    return out_args, None


def _clean_role_hint(role):
    if not isinstance(role, str) or not role.strip():
        return ""
    base = role.strip().split("[", 1)[0].lower()
    return base if _ROLE_HINT_RE.match(base) else ""


def _record_symbolic_token(entry):
    if not isinstance(entry, dict):
        return None
    summary = entry.get("summary") if isinstance(entry.get("summary"), dict) else {}
    el_meta = entry.get("element") if isinstance(entry.get("element"), dict) else {}
    name = entry.get("name") or summary.get("name") or el_meta.get("name") or ""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not name or name.startswith("@"):
        return None
    role = entry.get("role") or summary.get("role") or el_meta.get("role") or el_meta.get("tag") or ""
    hint = _clean_role_hint(role)
    if "#" in name and not hint:
        return None
    return f"@{name}#{hint}" if hint else f"@{name}"


def _convert_record_args(cmd, raw_args, entry):
    sym = _record_symbolic_token(entry)
    args_out = list(raw_args)
    if not sym:
        return args_out

    if cmd in _BATCH_SINGLE_REF_CMDS:
        for i, a in enumerate(args_out):
            if _REF_RE.match(a):
                args_out[i] = sym
                break
    elif cmd == "scroll" and args_out and _REF_RE.match(args_out[0]) and len(args_out) == 1:
        args_out[0] = sym
    elif cmd == "download" and args_out and _REF_RE.match(args_out[0]):
        args_out[0] = sym
    elif cmd == "ax":
        for i, a in enumerate(args_out):
            if a == "--root" and i + 1 < len(args_out) and _REF_RE.match(args_out[i + 1]):
                args_out[i + 1] = sym
                break
            if a.startswith("--root=") and _REF_RE.match(a.split("=", 1)[1]):
                args_out[i] = f"--root={sym}"
                break
    return args_out


def _batch_steps_from_record(target):
    cand = Path(target)
    if cand.is_file():
        rec_file = cand
        rec_label = cand.stem
    else:
        name = target[:-6] if target.endswith(".jsonl") else target
        try:
            _validate_rec_name(name)
        except SystemExit as e:
            _batch_err(str(e))
        rec_file = _records_dir() / f"{name}.jsonl"
        rec_label = name
    if not rec_file.is_file():
        _batch_err(f"grabacion no encontrada: {target}")

    entries = _read_jsonl(rec_file)
    raw_steps = []
    for idx, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            _batch_err(f"entrada invalida en grabacion '{rec_label}' linea {idx}", line=idx)
        argv = entry.get("argv")
        cmd_hint = entry.get("cmd")
        if cmd_hint == "batch" or (isinstance(argv, list) and argv and str(argv[0]) == "batch"):
            _batch_err(
                f"grabacion '{rec_label}' contiene entrada 'batch' en linea {idx} "
                f"(steps={entry.get('steps')}); --from-record solo soporta grabaciones paso a paso "
                f"porque el resumen no conserva los pasos internos (usa el archivo de plan original)",
                line=idx,
                cmd="batch",
                reason="batch-entry-not-expandable",
            )
        if not isinstance(argv, list) or not argv:
            _batch_err(f"entrada sin 'argv' en grabacion '{rec_label}' linea {idx}", line=idx)
        cmd = str(argv[0])
        if cmd in ("record", "_collector"):
            continue
        if cmd == "replay":
            _batch_err(
                f"grabacion '{rec_label}' contiene comando 'replay' no expandible en linea {idx}",
                line=idx,
                cmd="replay",
            )
        raw_args = _convert_record_args(cmd, [str(a) for a in argv[1:]], entry)
        raw_steps.append({"cmd": cmd, "args": raw_args})

    return raw_steps, rec_file


def _validate_control_expr(
    raw_expr,
    idx,
    vars_map,
    placeholder_missing=None,
    secret_values=None,
    loop_vars=None,
    context_label="if",
):
    """Validate a control-flow condition expression before execution (exit 2 on invalid)."""
    if not isinstance(raw_expr, str) or not raw_expr.strip():
        _batch_err(
            f"paso {idx} ({context_label}): expresion vacia o invalida",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    raw_stripped = raw_expr.strip()
    if raw_stripped == "prev_ok":
        return {"op": "prev_ok", "arg": "", "raw": raw_expr}

    expanded, err = _subst_template_str(
        raw_expr,
        vars_map or {},
        used_secrets_out=secret_values,
        placeholder_missing=placeholder_missing,
        loop_vars=loop_vars,
    )
    if err is not None:
        _batch_err(f"paso {idx} ({context_label}): {err}", exit_code=2, step=idx, secret_values=secret_values)

    text = expanded.strip()
    if ":" not in raw_stripped:
        _batch_err(
            f"paso {idx} ({context_label}): expresion desconocida '{raw_expr}'",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    raw_op, raw_arg = raw_stripped.split(":", 1)
    if raw_op not in _BATCH_EXPR_OPS:
        _batch_err(
            f"paso {idx} ({context_label}): expresion desconocida '{raw_expr}'",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    _op, arg = text.split(":", 1)
    if raw_op == "var_set":
        if not _ENV_VAR_NAME_RE.match(arg):
            _batch_err(
                f"paso {idx} ({context_label}): nombre de variable invalido en var_set: '{arg}'",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
    elif raw_op == "var_is":
        if "=" not in raw_arg:
            _batch_err(
                f"paso {idx} ({context_label}): var_is requiere NAME=val: '{raw_expr}'",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        vname, _vval = arg.split("=", 1)
        if not _ENV_VAR_NAME_RE.match(vname):
            _batch_err(
                f"paso {idx} ({context_label}): nombre de variable invalido en var_is: '{vname}'",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
    elif raw_arg == "":
        _batch_err(
            f"paso {idx} ({context_label}): argumento vacio en '{raw_expr}'",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    return {"op": raw_op, "arg": arg, "raw": raw_expr}


def _validate_foreach_collection(
    item,
    idx,
    vars_map,
    placeholder_missing=None,
    secret_values=None,
    loop_vars=None,
):
    """Validate foreach collection spec and options before execution (exit 2 on invalid)."""
    raw_coll = item.get("foreach")
    if not isinstance(raw_coll, str) or not raw_coll.strip():
        _batch_err(
            f"paso {idx} (foreach): 'foreach' debe ser un string no vacio",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    coll_str = raw_coll.strip()
    flt = item.get("filter")
    if flt is not None and not isinstance(flt, str):
        _batch_err(
            f"paso {idx} (foreach): 'filter' debe ser string",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    if isinstance(flt, str):
        _f_exp, f_err = _subst_template_str(
            flt, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if f_err is not None:
            _batch_err(f"paso {idx} (foreach): {f_err}", exit_code=2, step=idx, secret_values=secret_values)
    all_flag = item.get("all", False)
    if not isinstance(all_flag, bool):
        _batch_err(
            f"paso {idx} (foreach): 'all' debe ser boolean",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )

    if coll_str == "links":
        return "links", ""
    if coll_str.startswith("refs:"):
        substr = coll_str[5:]
        if not substr:
            _batch_err(
                f"paso {idx} (foreach): 'refs:' requiere substring no vacio",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        _r_exp, r_err = _subst_template_str(
            substr, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if r_err is not None:
            _batch_err(f"paso {idx} (foreach): {r_err}", exit_code=2, step=idx, secret_values=secret_values)
        return "refs", substr
    if coll_str.startswith("list:"):
        raw_list = coll_str[5:]
        exp_list, l_err = _subst_template_str(
            raw_list, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if l_err is not None:
            _batch_err(f"paso {idx} (foreach): {l_err}", exit_code=2, step=idx, secret_values=secret_values)
        try:
            parsed = json.loads(exp_list)
        except json.JSONDecodeError as e:
            _batch_err(
                f"paso {idx} (foreach): JSON invalido en 'list:': {e}",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        if not isinstance(parsed, list):
            _batch_err(
                f"paso {idx} (foreach): 'list:' debe ser un array JSON",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )
        return "list", raw_list
    if coll_str.startswith("${") and coll_str.endswith("}"):
        _v_exp, v_err = _subst_template_str(
            coll_str, vars_map or {}, used_secrets_out=secret_values, placeholder_missing=placeholder_missing, loop_vars=loop_vars,
        )
        if v_err is not None:
            _batch_err(f"paso {idx} (foreach): {v_err}", exit_code=2, step=idx, secret_values=secret_values)
        return "var", coll_str

    _batch_err(
        f"paso {idx} (foreach): coleccion desconocida '{raw_coll}'",
        exit_code=2,
        step=idx,
        secret_values=secret_values,
    )


def _validate_loop_max(item, idx, label, default_val, hard_cap, secret_values=None):
    raw_max = item.get("max", default_val)
    if isinstance(raw_max, bool) or not isinstance(raw_max, int) or raw_max < 1:
        _batch_err(
            f"paso {idx} ({label}): 'max' debe ser entero >= 1 (recibido: {raw_max!r})",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    if raw_max > hard_cap:
        _batch_err(
            f"paso {idx} ({label}): max={raw_max} supera el limite ({hard_cap})",
            exit_code=2,
            step=idx,
            secret_values=secret_values,
        )
    return raw_max


def _batch_parse_steps(
    raw_steps,
    parser,
    sub,
    vars_map=None,
    placeholder_missing=None,
    secret_values=None,
    depth=0,
    loop_vars=frozenset(),
):
    if not isinstance(raw_steps, list):
        _batch_err(
            "batch espera un array JSON de pasos",
            exit_code=2 if depth > 0 else 1,
            secret_values=secret_values,
        )
    if len(raw_steps) > _BATCH_MAX_STEPS:
        _batch_err(
            f"demasiados pasos ({len(raw_steps)} > {_BATCH_MAX_STEPS})",
            exit_code=2 if depth > 0 else 1,
            secret_values=secret_values,
        )

    vars_map = vars_map or {}
    valid_cmds = sorted(k for k in sub.choices.keys() if k not in ("batch", "_collector", "plan"))
    normalized = []

    for idx, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            _batch_err(
                f"paso {idx} debe ser un objeto JSON",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                secret_values=secret_values,
            )
        if "run" in item and "cmd" in item:
            _batch_err(
                f"paso {idx} no puede incluir 'cmd' y 'run' a la vez",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                secret_values=secret_values,
            )

        present_kinds = [k for k in ("if", "foreach", "while", "cmd", "run") if k in item]
        if len(present_kinds) > 1:
            _batch_err(
                f"paso {idx} mezcla claves incompatibles: {', '.join(present_kinds)}",
                exit_code=2,
                step=idx,
                secret_values=secret_values,
            )

        if "if" in item:
            if depth + 1 > _BATCH_MAX_DEPTH:
                _batch_err(
                    f"paso {idx} (if): profundidad de anidamiento excede el maximo ({_BATCH_MAX_DEPTH})",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            _validate_control_expr(
                item["if"], idx, vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                loop_vars=loop_vars,
                context_label="if",
            )
            if not isinstance(item.get("then"), list):
                _batch_err(
                    f"paso {idx} (if): 'then' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            else_raw = item.get("else")
            if "else" in item and else_raw is not None and not isinstance(else_raw, list):
                _batch_err(
                    f"paso {idx} (if): 'else' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            then_steps = _batch_parse_steps(
                item["then"], parser, sub,
                vars_map=vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                depth=depth + 1,
                loop_vars=loop_vars,
            )
            else_steps = (
                _batch_parse_steps(
                    else_raw, parser, sub,
                    vars_map=vars_map,
                    placeholder_missing=placeholder_missing,
                    secret_values=secret_values,
                    depth=depth + 1,
                    loop_vars=loop_vars,
                )
                if else_raw is not None
                else None
            )
            normalized.append({
                "n": idx,
                "kind": "if",
                "cmd": "if",
                "depth": depth,
                "if": item["if"],
                "then": then_steps,
                "else": else_steps,
                "continue_on_error": bool(item.get("continue_on_error", False)),
            })
            continue

        if "foreach" in item:
            if depth + 1 > _BATCH_MAX_DEPTH:
                _batch_err(
                    f"paso {idx} (foreach): profundidad de anidamiento excede el maximo ({_BATCH_MAX_DEPTH})",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            as_var = item.get("as", "item")
            if not isinstance(as_var, str) or not _ENV_VAR_NAME_RE.match(as_var):
                _batch_err(
                    f"paso {idx} (foreach): nombre 'as' invalido: {as_var!r}",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            max_iters = _validate_loop_max(
                item, idx, "foreach", _BATCH_FOREACH_DEFAULT_MAX, _BATCH_FOREACH_HARD_CAP, secret_values=secret_values,
            )
            coll_kind, coll_arg = _validate_foreach_collection(
                item, idx, vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                loop_vars=loop_vars,
            )
            if not isinstance(item.get("do"), list):
                _batch_err(
                    f"paso {idx} (foreach): 'do' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            child_loop_vars = loop_vars | {as_var, "index"}
            do_steps = _batch_parse_steps(
                item["do"], parser, sub,
                vars_map=vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                depth=depth + 1,
                loop_vars=child_loop_vars,
            )
            normalized.append({
                "n": idx,
                "kind": "foreach",
                "cmd": "foreach",
                "depth": depth,
                "foreach": item["foreach"],
                "coll_kind": coll_kind,
                "coll_arg": coll_arg,
                "as": as_var,
                "max": max_iters,
                "filter": item.get("filter"),
                "all": bool(item.get("all", False)),
                "do": do_steps,
                "continue_on_error": bool(item.get("continue_on_error", False)),
            })
            continue

        if "while" in item:
            if depth + 1 > _BATCH_MAX_DEPTH:
                _batch_err(
                    f"paso {idx} (while): profundidad de anidamiento excede el maximo ({_BATCH_MAX_DEPTH})",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            _validate_control_expr(
                item["while"], idx, vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                loop_vars=loop_vars,
                context_label="while",
            )
            max_iters = _validate_loop_max(
                item, idx, "while", _BATCH_WHILE_DEFAULT_MAX, _BATCH_WHILE_HARD_CAP, secret_values=secret_values,
            )
            if not isinstance(item.get("do"), list):
                _batch_err(
                    f"paso {idx} (while): 'do' debe ser un array de pasos",
                    exit_code=2,
                    step=idx,
                    secret_values=secret_values,
                )
            do_steps = _batch_parse_steps(
                item["do"], parser, sub,
                vars_map=vars_map,
                placeholder_missing=placeholder_missing,
                secret_values=secret_values,
                depth=depth + 1,
                loop_vars=loop_vars,
            )
            normalized.append({
                "n": idx,
                "kind": "while",
                "cmd": "while",
                "depth": depth,
                "while": item["while"],
                "max": max_iters,
                "do": do_steps,
                "continue_on_error": bool(item.get("continue_on_error", False)),
            })
            continue

        cmd, step_args, asserts, step_secrets = _batch_expand_step_env(
            item,
            idx,
            vars_map,
            redact_secrets=False,
            placeholder_missing=placeholder_missing,
            secret_values=secret_values,
            loop_vars=loop_vars,
        )
        all_secrets = set(secret_values or ()) | step_secrets

        if cmd in _BATCH_BANNED_CMDS or (
            cmd == "record" and (not step_args or step_args[0] in ("start", "stop", "replay"))
        ):
            _batch_err(
                f"comando prohibido en batch (paso {idx}): {cmd}",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                secret_values=all_secrets,
            )

        if cmd not in sub.choices:
            _batch_err(
                f"comando desconocido en paso {idx}: {cmd}",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                valid_commands=valid_cmds,
                secret_values=all_secrets,
            )

        assert_ok = item.get("assert_ok")
        if assert_ok is not None and not isinstance(assert_ok, bool):
            _batch_err(
                f"paso {idx} ({cmd}) 'assert_ok' debe ser boolean",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                secret_values=all_secrets,
            )

        err_buf = io.StringIO()
        out_buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(out_buf):
                parsed_args = parser.parse_args([cmd, *step_args])
        except SystemExit:
            msg = (err_buf.getvalue() or out_buf.getvalue() or f"argumentos invalidos en paso {idx}").strip()
            _batch_err(
                f"paso {idx} ({cmd}): {msg}",
                exit_code=2 if depth > 0 else 1,
                step=idx,
                cmd=cmd,
                secret_values=all_secrets,
            )

        normalized.append({
            "n": idx,
            "kind": "leaf",
            "cmd": cmd,
            "depth": depth,
            "args": step_args,
            "raw": item,
            "parsed": parsed_args,
            "continue_on_error": bool(item.get("continue_on_error", False)),
            "assert_url_contains": asserts["assert_url_contains"],
            "assert_text": asserts["assert_text"],
            "assert_page_contains": asserts["assert_page_contains"],
            "assert_page_not_contains": asserts["assert_page_not_contains"],
            "assert_title_contains": asserts["assert_title_contains"],
            "assert_ok": assert_ok,
        })

    return normalized


def _batch_cap_summary(summary, limit=_BATCH_SUMMARY_CAP):
    s = json.dumps(summary, ensure_ascii=False)
    if len(s) <= limit:
        return summary

    # First trim list fields (e.g. matches, candidates, suggestions) while preserving ok/count.
    for list_key in ("matches", "items", "in_view_refs", "dialogs", "names", "candidates", "suggestions"):
        val = summary.get(list_key)
        while isinstance(val, list) and len(val) > 1 and len(json.dumps(summary, ensure_ascii=False)) > limit:
            val.pop()
            summary["truncated"] = True
        if isinstance(val, list) and len(json.dumps(summary, ensure_ascii=False)) > limit:
            summary.pop(list_key, None)
            summary["truncated"] = True

    # Next trim long string values.
    while len(json.dumps(summary, ensure_ascii=False)) > limit:
        str_keys = [k for k, v in summary.items() if isinstance(v, str) and len(v) > 24]
        if not str_keys:
            break
        k = max(str_keys, key=lambda key: len(summary[key]))
        cur = summary[k]
        excess = len(json.dumps(summary, ensure_ascii=False)) - limit
        new_len = max(16, len(cur) - excess - 6)
        summary[k] = cur[:new_len] + "..."

    # Last resort: drop secondary keys while keeping ok/error/title/url/count/ref metadata.
    keep = {
        "ok", "error", "reason", "candidates", "suggestions", "resolved", "healed",
        "title", "url", "count", "filled", "clicked", "text", "output",
    }
    for k in [key for key in list(summary.keys()) if key not in keep]:
        if len(json.dumps(summary, ensure_ascii=False)) <= limit:
            break
        summary.pop(k, None)

    return summary


def _batch_extract_summary(cmd, stdout_text, stderr_text, step_code, step_exc):
    step_ok = (step_code == 0) and (step_exc is None)
    lines = [ln.strip() for ln in (stdout_text or "").splitlines() if ln.strip()]
    parsed = None
    if lines:
        raw_out = "\n".join(lines)
        try:
            parsed = json.loads(raw_out)
        except Exception:
            try:
                parsed = json.loads(lines[-1])
            except Exception:
                parsed = None

    if isinstance(parsed, dict):
        summary = {}
        for k, v in parsed.items():
            if k in _BATCH_SKIP_KEYS or k == "values":
                continue
            if k == "value" and cmd in _BATCH_SECRET_VALUE_CMDS:
                continue
            if isinstance(v, dict):
                compact_d = {dk: dv for dk, dv in v.items() if not isinstance(dv, (dict, list))}
                if compact_d:
                    summary[k] = compact_d
            elif isinstance(v, list):
                if k in ("matches", "dialogs", "in_view_refs", "names", "candidates", "suggestions"):
                    summary[k] = v[:10] if k == "candidates" else v[:5]
                else:
                    summary[f"{k}_count"] = len(v)
            else:
                summary[k] = v
        summary["ok"] = (bool(summary["ok"]) and step_ok) if "ok" in summary else step_ok
    elif isinstance(parsed, list):
        compact_items = []
        for item in parsed[:10]:
            if isinstance(item, dict):
                compact = {k: item[k] for k in ("ref", "role", "name", "tag", "id", "href", "type") if item.get(k)}
                compact_items.append(compact or item)
            else:
                compact_items.append(item)
        summary = {"ok": step_ok, "count": len(parsed), "matches": compact_items}
        if len(parsed) > len(compact_items):
            summary["truncated"] = True
    elif lines and parsed is not None:
        summary = {"ok": step_ok, "result": parsed}
    else:
        summary = {"ok": step_ok}
        txt = (stdout_text or "").strip()
        if txt:
            summary["text" if cmd == "text" else "output"] = txt[:450]

    if not step_ok and "error" not in summary:
        err_msg = step_exc or (stderr_text or "").strip() or (stdout_text or "").strip() or f"exit {step_code}"
        summary["error"] = err_msg[:300]

    return _batch_cap_summary(summary)


def _trunc_needle(needle, limit=_ASSERT_NEEDLE_CAP):
    s = str(needle)
    if len(s) <= limit:
        return s
    return s[:limit - 3] + "..."


def _batch_eval_live_state(need_url=False, need_title=False, need_text=False):
    """Evaluate location.href, document.title, and/or document.body.innerText via live CDP."""
    out = {"url": "", "title": "", "text": ""}

    def f(c):
        if need_url:
            uval = c.ev("location.href || ''")
            out["url"] = "" if uval is None else str(uval)
        if need_title:
            tval = c.ev("document.title || ''")
            out["title"] = "" if tval is None else str(tval)
        if need_text:
            val = c.ev("(document.body && document.body.innerText) || ''")
            out["text"] = "" if val is None else str(val)

    with_page(f)
    return out


def _batch_eval_live_page(need_text, need_title):
    """Evaluate document.body.innerText and/or document.title via live CDP Runtime.evaluate."""
    live = _batch_eval_live_state(need_url=False, need_title=need_title, need_text=need_text)
    return live["text"], live["title"]


def _batch_eval_asserts(st, summary, raw_step_ok, last_url):
    """Evaluate step assertions; return (final_ok, assert_reason_or_none)."""
    assert_ok = st.get("assert_ok")
    assert_url = st.get("assert_url_contains")
    assert_text = st.get("assert_text")
    assert_page_contains = st.get("assert_page_contains")
    assert_page_not_contains = st.get("assert_page_not_contains")
    assert_title_contains = st.get("assert_title_contains")

    if assert_ok is False:
        if raw_step_ok:
            return False, "assert failed: expected ok=false, got ok=true"
        effective_ok = True
    elif assert_ok is True:
        if not raw_step_ok:
            return False, "assert failed: expected ok=true, got ok=false"
        effective_ok = True
    else:
        if not raw_step_ok:
            return False, None
        effective_ok = True

    if assert_url is not None:
        cur_url = summary.get("url")
        if not isinstance(cur_url, str):
            cur_url = last_url or str(_read_json(_snap_path(), {}).get("url", "") or "")
        if assert_url not in cur_url:
            return False, f"assert failed: url '{cur_url}' does not contain '{assert_url}'"

    if assert_text is not None:
        hay_parts = []
        for tk in ("text", "title", "h1", "output", "result", "name"):
            tv = summary.get(tk)
            if isinstance(tv, str) and tv:
                hay_parts.append(tv)
            elif tv is not None and not isinstance(tv, (dict, list, bool)):
                hay_parts.append(str(tv))
        if not any(assert_text in part for part in hay_parts):
            return False, f"assert failed: text '{assert_text}' not found in summary"

    need_text = (assert_page_contains is not None) or (assert_page_not_contains is not None)
    need_title = assert_title_contains is not None
    if need_text or need_title:
        try:
            page_text, page_title = _batch_eval_live_page(need_text, need_title)
        except SystemExit as e:
            return False, f"assert failed: could not evaluate page ({e})"
        except Exception as e:
            return False, f"assert failed: could not evaluate page ({e})"

        if assert_page_contains is not None and assert_page_contains not in page_text:
            return False, f"assert failed: page does not contain '{_trunc_needle(assert_page_contains)}'"
        if assert_page_not_contains is not None and assert_page_not_contains in page_text:
            return False, f"assert failed: page contains '{_trunc_needle(assert_page_not_contains)}'"
        if assert_title_contains is not None and assert_title_contains not in page_title:
            return False, f"assert failed: title '{page_title}' does not contain '{_trunc_needle(assert_title_contains)}'"

    return effective_ok, None


def _batch_dry_run_steps(steps, vars_map, secret_values, loop_vars=frozenset()):
    """Render expanded dry-run step tree with secret redaction and dynamic control nodes."""
    plan = []
    for st in steps:
        kind = st["kind"]
        if kind == "if":
            dry_expr, _ = _subst_template_str(
                st["if"], vars_map, redact_secrets=True, loop_vars=loop_vars,
            )
            item = {
                "n": st["n"],
                "cmd": "if",
                "if": dry_expr,
                "dynamic": True,
                **({"depth": st["depth"]} if st["depth"] > 0 else {}),
                **({"continue_on_error": True} if st["continue_on_error"] else {}),
                "then": _batch_dry_run_steps(st["then"], vars_map, secret_values, loop_vars=loop_vars),
            }
            if st["else"] is not None:
                item["else"] = _batch_dry_run_steps(st["else"], vars_map, secret_values, loop_vars=loop_vars)
            plan.append(item)
            continue

        if kind == "foreach":
            dry_coll, _ = _subst_template_str(
                st["foreach"], vars_map, redact_secrets=True, loop_vars=loop_vars,
            )
            child_loop_vars = loop_vars | {st["as"], "index"}
            item = {
                "n": st["n"],
                "cmd": "foreach",
                "foreach": dry_coll,
                "as": st["as"],
                "max": st["max"],
                "dynamic": True,
                **({"filter": _subst_template_str(st["filter"], vars_map, redact_secrets=True, loop_vars=loop_vars)[0]} if st["filter"] is not None else {}),
                **({"all": True} if st["all"] else {}),
                **({"depth": st["depth"]} if st["depth"] > 0 else {}),
                **({"continue_on_error": True} if st["continue_on_error"] else {}),
                "do": _batch_dry_run_steps(st["do"], vars_map, secret_values, loop_vars=child_loop_vars),
            }
            plan.append(item)
            continue

        if kind == "while":
            dry_expr, _ = _subst_template_str(
                st["while"], vars_map, redact_secrets=True, loop_vars=loop_vars,
            )
            item = {
                "n": st["n"],
                "cmd": "while",
                "while": dry_expr,
                "max": st["max"],
                "dynamic": True,
                **({"depth": st["depth"]} if st["depth"] > 0 else {}),
                **({"continue_on_error": True} if st["continue_on_error"] else {}),
                "do": _batch_dry_run_steps(st["do"], vars_map, secret_values, loop_vars=loop_vars),
            }
            plan.append(item)
            continue

        dry_cmd, dry_args, dry_asserts, _ = _batch_expand_step_env(
            st["raw"],
            st["n"],
            vars_map,
            redact_secrets=True,
            secret_values=secret_values,
            loop_vars=loop_vars,
        )
        item = {
            "n": st["n"],
            "cmd": dry_cmd,
            "args": dry_args,
        }
        if st["depth"] > 0:
            item["depth"] = st["depth"]
        if st["continue_on_error"]:
            item["continue_on_error"] = True
        for ak in _BATCH_ASSERT_STR_KEYS:
            if dry_asserts[ak] is not None:
                item[ak] = dry_asserts[ak]
        if st["assert_ok"] is not None:
            item["assert_ok"] = st["assert_ok"]
        plan.append(item)
    return plan


def _eval_control_expr(raw_expr, vars_map, loop_values, last_top_ok, secret_values=None):
    """Evaluate an if/while expression against live CDP state, vars, or last_top_ok."""
    expanded, err = _subst_template_str(
        raw_expr,
        vars_map,
        loop_vars=set(loop_values.keys()),
        loop_values=loop_values,
    )
    if err is not None:
        return False, str(raw_expr), err
    expr = expanded.strip()
    redacted_expr = _redact_secret_text(expr, secret_values, exact_short=secret_values)
    if expr == "prev_ok":
        res = bool(last_top_ok)
        return res, f"prev_ok -> {'true' if res else 'false'}", None

    op, arg = expr.split(":", 1)
    if op == "var_set":
        if arg in loop_values:
            res = bool(loop_values[arg])
        else:
            res = bool(vars_map.get(arg))
        return res, f"{redacted_expr} -> {'true' if res else 'false'}", None

    if op == "var_is":
        vname, expected = arg.split("=", 1)
        if vname in loop_values:
            lv = loop_values[vname]
            actual = str(lv.get("_primary", "")) if isinstance(lv, dict) else ("" if lv is None else str(lv))
        else:
            actual = vars_map.get(vname)
        res = (actual is not None) and (actual == expected)
        return res, f"{redacted_expr} -> {'true' if res else 'false'}", None

    need_url = op in ("url_contains", "url_is")
    need_title = op == "title_contains"
    need_text = op in ("page_contains", "page_not_contains")
    try:
        live = _batch_eval_live_state(need_url=need_url, need_title=need_title, need_text=need_text)
    except SystemExit as e:
        return False, redacted_expr, f"could not evaluate condition ({e})"
    except Exception as e:
        return False, redacted_expr, f"could not evaluate condition ({e})"

    if op == "url_contains":
        res = arg in live["url"]
    elif op == "url_is":
        res = live["url"] == arg
    elif op == "title_contains":
        res = arg in live["title"]
    elif op == "page_contains":
        res = arg in live["text"]
    elif op == "page_not_contains":
        res = arg not in live["text"]
    else:
        return False, redacted_expr, f"unknown condition expression: {redacted_expr}"
    return res, f"{redacted_expr} -> {'true' if res else 'false'}", None


def _load_or_take_snap_for_foreach():
    """Return latest snapshot.json, or capture one snapshot via CDP if none exists."""
    sp = _snap_path()
    if sp.exists():
        return load_snap()
    snap_out = {}

    def f(c):
        nonlocal snap_out
        snap_out = do_snapshot(c)

    with_page(f)
    return snap_out


def _normalize_foreach_item(val):
    """Normalize an item from list:/JSON var array to scalar string or dict with _primary."""
    if isinstance(val, dict):
        d = dict(val)
        if "_primary" not in d:
            d["_primary"] = str(d.get("href") or d.get("ref") or json.dumps(val, ensure_ascii=False))
        return d
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _resolve_foreach_items(st, vars_map, loop_values):
    """Resolve foreach collection once before the loop starts (snapshots/refs are frozen)."""
    coll_kind = st["coll_kind"]
    coll_arg = st["coll_arg"]
    lvars = set(loop_values.keys())

    if coll_kind in ("links", "refs"):
        try:
            snap = _load_or_take_snap_for_foreach()
        except SystemExit as e:
            return None, f"foreach {coll_kind} snapshot error: {e}"
        except Exception as e:
            return None, f"foreach {coll_kind} snapshot error: {e}"

        if coll_kind == "links":
            base_url = snap.get("url", "") or ""
            base_host = urllib.parse.urlparse(base_url).netloc.lower()
            same_host = not bool(st["all"])
            filter_str = None
            if st["filter"] is not None:
                filter_str, f_err = _subst_template_str(
                    st["filter"], vars_map, loop_vars=lvars, loop_values=loop_values,
                )
                if f_err is not None:
                    return None, f_err

            href_to_ref = {}
            for el in snap.get("elements") or []:
                if isinstance(el, dict) and el.get("tag") == "a" and el.get("href"):
                    ahref = urllib.parse.urljoin(base_url, str(el["href"]).strip()) if base_url else str(el["href"]).strip()
                    if ahref and ahref not in href_to_ref:
                        href_to_ref[ahref] = str(el.get("ref") or "")

            raw_links = snap.get("links")
            if raw_links is None:
                raw_links = [
                    {"text": e.get("name", ""), "href": e.get("href", "")}
                    for e in (snap.get("elements") or [])
                    if isinstance(e, dict) and e.get("tag") == "a" and e.get("href")
                ]

            seen = set()
            items = []
            for entry in raw_links:
                if not isinstance(entry, dict):
                    continue
                href = str(entry.get("href") or "").strip()
                if not href or href.lower().startswith("javascript:"):
                    continue
                abs_href = urllib.parse.urljoin(base_url, href) if base_url else href
                if abs_href in seen:
                    continue
                if same_host and base_host:
                    link_host = urllib.parse.urlparse(abs_href).netloc.lower()
                    if link_host != base_host:
                        continue
                if filter_str and filter_str not in abs_href:
                    continue
                seen.add(abs_href)
                items.append({
                    "href": abs_href,
                    "text": str(entry.get("text") or ""),
                    "ref": href_to_ref.get(abs_href, ""),
                    "_primary": abs_href,
                })
            return items, None

        # coll_kind == "refs"
        substr, r_err = _subst_template_str(
            coll_arg, vars_map, loop_vars=lvars, loop_values=loop_values,
        )
        if r_err is not None:
            return None, r_err
        needle = substr.lower()
        items = []
        for el in snap.get("elements") or []:
            if not isinstance(el, dict):
                continue
            name = str(el.get("name") or "")
            if needle in name.lower():
                ref = str(el.get("ref") or "")
                items.append({
                    "ref": ref,
                    "text": name,
                    "href": str(el.get("href") or ""),
                    "_primary": ref,
                })
        return items, None

    if coll_kind == "list":
        exp_list, l_err = _subst_template_str(
            coll_arg, vars_map, loop_vars=lvars, loop_values=loop_values,
        )
        if l_err is not None:
            return None, l_err
        try:
            parsed = json.loads(exp_list)
        except json.JSONDecodeError as e:
            return None, f"JSON invalido en foreach list: {e}"
        if not isinstance(parsed, list):
            return None, "foreach list debe ser un array JSON"
        return [_normalize_foreach_item(x) for x in parsed], None

    # coll_kind == "var"
    exp_val, v_err = _subst_template_str(
        coll_arg, vars_map, loop_vars=lvars, loop_values=loop_values,
    )
    if v_err is not None:
        return None, v_err
    stripped = exp_val.strip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return [_normalize_foreach_item(x) for x in parsed], None
        except json.JSONDecodeError:
            pass
    if not stripped:
        return [], None
    return [part.strip() for part in exp_val.split(",") if part.strip()], None


def _execute_batch(args, raw_steps, from_record_path=None, stdin_used=False):
    vars_map, secret_values = _load_batch_vars(
        vars_cli=getattr(args, "vars_cli", None),
        vars_file=getattr(args, "vars_file", None),
        use_env=bool(getattr(args, "use_env", False)),
        stdin_used=stdin_used,
    )
    _batch_preflight_vars(raw_steps, vars_map, secret_values, allow_missing=False)

    parser, sub, dispatch = _build_parser()
    steps = _batch_parse_steps(
        raw_steps,
        parser,
        sub,
        vars_map=vars_map,
        secret_values=secret_values,
    )

    if args.dry_run:
        plan = _batch_dry_run_steps(steps, vars_map, secret_values)
        out = {
            "ok": True,
            "dry_run": True,
            **({"from_record": from_record_path} if from_record_path is not None else {}),
            **({"heal": True} if getattr(args, "heal", False) else {}),
            "count": len(plan),
            "timeout": args.timeout,
            "steps": plan,
        }
        print(json.dumps(_redact_secret_obj(out, secret_values, exact_short=secret_values), ensure_ascii=False))
        return

    state = {
        "t_start": time.monotonic(),
        "all_results": [],
        "top_results": [],
        "last_leaf": None,
        "last_top_ok": False,
        "substeps_used": 0,
        "budget_exceeded": False,
        "timed_out": False,
        "failed_step": None,
        "failed_reason": None,
        "last_title": "",
        "last_url": "",
    }

    def _record_entry(entry, depth, is_leaf=False):
        state["all_results"].append(entry)
        if depth == 0:
            state["top_results"].append(entry)
        if is_leaf:
            state["last_leaf"] = entry

    def _make_base_entry(n, cmd, depth, loop_iter):
        entry = {"n": n, "cmd": cmd, "ok": True, "ms": 0}
        if depth > 0:
            entry["depth"] = depth
        if loop_iter is not None:
            entry["iteration"] = loop_iter
        return entry

    def _check_guards(st, depth, loop_iter):
        elapsed = time.monotonic() - state["t_start"]
        if elapsed >= args.timeout:
            entry = _make_base_entry(st["n"], st["cmd"], depth, loop_iter)
            entry["ok"] = False
            entry["summary"] = {"ok": False, "error": f"batch timeout ({args.timeout}s) tras {round(elapsed, 2)}s"}
            _record_entry(entry, depth)
            state["timed_out"] = True
            if depth == 0 and state["failed_step"] is None:
                state["failed_step"] = st["n"]
            return False
        if depth >= 1:
            state["substeps_used"] += 1
            if state["substeps_used"] > _BATCH_SUBSTEP_BUDGET:
                msg = f"sub-step budget exceeded (max {_BATCH_SUBSTEP_BUDGET})"
                entry = _make_base_entry(st["n"], st["cmd"], depth, loop_iter)
                entry["ok"] = False
                entry["summary"] = {"ok": False, "error": msg}
                _record_entry(entry, depth)
                state["budget_exceeded"] = True
                if state["failed_reason"] is None:
                    state["failed_reason"] = msg
                return False
        return True

    def _run_leaf_step(st, depth, loop_values, loop_iter):
        t_step = time.monotonic()
        step_cmd, env_args, env_asserts, step_secrets = _batch_expand_step_env(
            st["raw"],
            st["n"],
            vars_map,
            redact_secrets=False,
            secret_values=secret_values,
            loop_vars=set(loop_values.keys()),
            loop_values=loop_values,
        )
        all_secrets = secret_values | step_secrets

        effective_args, var_err = _batch_subst_vars(env_args, state["top_results"], prev_entry=state["last_leaf"])
        step_parsed = None
        pre_err = None
        if var_err is not None:
            pre_err = {"error": var_err}
        else:
            if loop_values or effective_args != st["args"] or step_cmd != st["cmd"] or step_secrets:
                err_buf = io.StringIO()
                out_buf = io.StringIO()
                try:
                    with contextlib.redirect_stderr(err_buf), contextlib.redirect_stdout(out_buf):
                        step_parsed = parser.parse_args([step_cmd, *effective_args])
                except SystemExit:
                    msg = (err_buf.getvalue() or out_buf.getvalue() or f"argumentos invalidos en paso {st['n']}").strip()
                    pre_err = {"error": _redact_secret_text(msg, all_secrets, exact_short=step_secrets)}
            else:
                step_parsed = argparse.Namespace(**vars(st["parsed"]))

        resolved_info = None
        healed_info = None
        if pre_err is None:
            orig_parsed = argparse.Namespace(**vars(step_parsed))
            pre_err, resolved_info = _resolve_parsed_symbolic_refs_detail(step_parsed)
            if pre_err is not None and getattr(args, "heal", False):
                heal_parsed = argparse.Namespace(**vars(orig_parsed))
                hok, hinfo, hrinfo = _heal_parsed_symbolic_refs(heal_parsed)
                if hok:
                    step_parsed = heal_parsed
                    pre_err = None
                    healed_info = hinfo
                    resolved_info = hrinfo

        if pre_err is not None:
            step_ms = int(round((time.monotonic() - t_step) * 1000))
            summary = _batch_cap_summary(_redact_secret_obj({"ok": False, **pre_err}, all_secrets, exact_short=step_secrets))
            raw_step_ok = False
        else:
            step_out = io.StringIO()
            step_err = io.StringIO()
            step_code = 0
            step_exc = None
            try:
                with contextlib.redirect_stdout(step_out), contextlib.redirect_stderr(step_err):
                    dispatch[step_cmd](step_parsed)
            except SystemExit as e:
                if isinstance(e.code, int):
                    step_code = e.code
                elif e.code is None:
                    step_code = 0
                else:
                    step_code = 1
                    step_exc = str(e.code)
            except Exception as e:
                step_code = 1
                step_exc = f"{type(e).__name__}: {e}"
            step_ms = int(round((time.monotonic() - t_step) * 1000))

            summary = _batch_extract_summary(
                step_cmd,
                step_out.getvalue(),
                step_err.getvalue(),
                step_code,
                step_exc,
            )
            if resolved_info is not None:
                summary["resolved"] = resolved_info
            if healed_info is not None:
                summary["healed"] = healed_info
            if resolved_info is not None or healed_info is not None or all_secrets:
                summary = _batch_cap_summary(_redact_secret_obj(summary, all_secrets, exact_short=step_secrets))
            raw_step_ok = bool(summary.get("ok", False)) and (step_code == 0)

        if isinstance(summary.get("title"), str):
            state["last_title"] = summary["title"]
        if isinstance(summary.get("url"), str):
            state["last_url"] = summary["url"]

        eval_st = {**st, **env_asserts}
        step_ok, assert_reason = _batch_eval_asserts(eval_st, summary, raw_step_ok, state["last_url"])
        if assert_reason is not None:
            assert_reason = _redact_secret_text(assert_reason, all_secrets, exact_short=step_secrets)
            summary["ok"] = False
            summary["reason"] = assert_reason
            summary["error"] = assert_reason
            summary = _batch_cap_summary(_redact_secret_obj(summary, all_secrets, exact_short=step_secrets))
        elif st.get("assert_ok") is False and not raw_step_ok:
            summary["ok"] = True

        step_entry = _make_base_entry(st["n"], step_cmd, depth, loop_iter)
        step_entry["ok"] = step_ok
        step_entry["ms"] = step_ms
        step_entry["summary"] = summary
        if assert_reason is not None:
            step_entry["reason"] = assert_reason
        _record_entry(step_entry, depth, is_leaf=True)
        if depth == 0:
            state["last_top_ok"] = step_ok
        if not step_ok:
            if depth == 0 and state["failed_step"] is None:
                state["failed_step"] = st["n"]
            if state["failed_reason"] is None and assert_reason is not None:
                state["failed_reason"] = assert_reason
        return step_ok

    def _run_if_step(st, depth, loop_values, loop_iter):
        t_ctrl = time.monotonic()
        if_entry = _make_base_entry(st["n"], "if", depth, loop_iter)
        if_entry["branch"] = "else"
        if_entry["evaluated"] = ""
        if_entry["summary"] = {}
        _record_entry(if_entry, depth)

        cond, eval_label, eval_err = _eval_control_expr(
            st["if"], vars_map, loop_values, state["last_top_ok"], secret_values=secret_values,
        )
        if_entry["evaluated"] = eval_label
        if eval_err is not None:
            if_entry["ok"] = False
            if_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
            if_entry["summary"] = _batch_cap_summary({"ok": False, "error": eval_err})
            if depth == 0:
                state["last_top_ok"] = False
                if state["failed_step"] is None:
                    state["failed_step"] = st["n"]
            return False

        branch_name = "then" if cond else "else"
        branch_steps = st["then"] if cond else (st["else"] or [])
        if_entry["branch"] = branch_name

        branch_ok, _aborted = _exec_block(branch_steps, depth + 1, loop_values, loop_iter=loop_iter)
        if_entry["ok"] = branch_ok
        if_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
        if_entry["summary"] = _batch_cap_summary({
            "ok": branch_ok,
            "branch": branch_name,
            "evaluated": eval_label,
            "steps": len(branch_steps),
        })
        if depth == 0:
            state["last_top_ok"] = branch_ok
            if not branch_ok and state["failed_step"] is None:
                state["failed_step"] = st["n"]
        return branch_ok

    def _run_foreach_step(st, depth, loop_values, loop_iter):
        t_ctrl = time.monotonic()
        fe_entry = _make_base_entry(st["n"], "foreach", depth, loop_iter)
        fe_entry["iterations"] = 0
        fe_entry["failed_iteration"] = None
        fe_entry["summary"] = {}
        _record_entry(fe_entry, depth)

        all_items, coll_err = _resolve_foreach_items(st, vars_map, loop_values)
        if coll_err is not None:
            fe_entry["ok"] = False
            fe_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
            fe_entry["summary"] = _batch_cap_summary({"ok": False, "error": coll_err})
            if depth == 0:
                state["last_top_ok"] = False
                if state["failed_step"] is None:
                    state["failed_step"] = st["n"]
            return False

        items = all_items[:st["max"]]
        truncated = len(all_items) > st["max"]
        loop_ok = True
        for idx0, item_val in enumerate(items):
            k = idx0 + 1
            child_loop_values = dict(loop_values)
            child_loop_values[st["as"]] = item_val
            child_loop_values["index"] = str(idx0)
            iter_ok, _iter_aborted = _exec_block(st["do"], depth + 1, child_loop_values, loop_iter=k)
            fe_entry["iterations"] = k
            if not iter_ok:
                loop_ok = False
                if fe_entry["failed_iteration"] is None:
                    fe_entry["failed_iteration"] = k
                if state["timed_out"] or state["budget_exceeded"] or not st["continue_on_error"]:
                    break

        fe_entry["ok"] = loop_ok
        fe_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
        fe_entry["summary"] = _batch_cap_summary({
            "ok": loop_ok,
            "iterations": fe_entry["iterations"],
            "failed_iteration": fe_entry["failed_iteration"],
            **({"truncated": True, "total": len(all_items)} if truncated else {}),
        })
        if depth == 0:
            state["last_top_ok"] = loop_ok
            if not loop_ok and state["failed_step"] is None:
                state["failed_step"] = st["n"]
        return loop_ok

    def _run_while_step(st, depth, loop_values, loop_iter):
        t_ctrl = time.monotonic()
        wh_entry = _make_base_entry(st["n"], "while", depth, loop_iter)
        wh_entry["iterations"] = 0
        wh_entry["failed_iteration"] = None
        wh_entry["capped"] = False
        wh_entry["summary"] = {}
        _record_entry(wh_entry, depth)

        loop_ok = True
        eval_failed = False
        stopped_by_cond = False
        for k in range(1, st["max"] + 1):
            elapsed = time.monotonic() - state["t_start"]
            if elapsed >= args.timeout:
                state["timed_out"] = True
                loop_ok = False
                wh_entry["summary"] = {"ok": False, "error": f"batch timeout ({args.timeout}s) tras {round(elapsed, 2)}s"}
                break

            cond, _eval_label, eval_err = _eval_control_expr(
                st["while"], vars_map, loop_values, state["last_top_ok"], secret_values=secret_values,
            )
            if eval_err is not None:
                loop_ok = False
                eval_failed = True
                wh_entry["summary"] = _batch_cap_summary({"ok": False, "error": eval_err})
                break
            if not cond:
                stopped_by_cond = True
                break

            iter_ok, _iter_aborted = _exec_block(st["do"], depth + 1, loop_values, loop_iter=k)
            wh_entry["iterations"] = k
            if not iter_ok:
                loop_ok = False
                if wh_entry["failed_iteration"] is None:
                    wh_entry["failed_iteration"] = k
                if state["timed_out"] or state["budget_exceeded"] or not st["continue_on_error"]:
                    break

        if (
            not stopped_by_cond
            and not eval_failed
            and not state["timed_out"]
            and not state["budget_exceeded"]
            and wh_entry["iterations"] == st["max"]
            and (loop_ok or st["continue_on_error"])
        ):
            still_true, _lbl, eval_err = _eval_control_expr(
                st["while"], vars_map, loop_values, state["last_top_ok"], secret_values=secret_values,
            )
            if eval_err is not None:
                loop_ok = False
                eval_failed = True
                wh_entry["summary"] = _batch_cap_summary({"ok": False, "error": eval_err})
            elif still_true:
                wh_entry["capped"] = True

        wh_entry["ok"] = loop_ok
        wh_entry["ms"] = int(round((time.monotonic() - t_ctrl) * 1000))
        if not eval_failed and not state["timed_out"]:
            wh_entry["summary"] = _batch_cap_summary({
                "ok": loop_ok,
                "iterations": wh_entry["iterations"],
                "failed_iteration": wh_entry["failed_iteration"],
                "capped": wh_entry["capped"],
            })
        if depth == 0:
            state["last_top_ok"] = loop_ok
            if not loop_ok and state["failed_step"] is None:
                state["failed_step"] = st["n"]
        return loop_ok

    def _exec_block(block_steps, depth, loop_values, loop_iter=None):
        block_ok = True
        for st in block_steps:
            if not _check_guards(st, depth, loop_iter):
                return False, True
            kind = st["kind"]
            if kind == "if":
                step_ok = _run_if_step(st, depth, loop_values, loop_iter)
            elif kind == "foreach":
                step_ok = _run_foreach_step(st, depth, loop_values, loop_iter)
            elif kind == "while":
                step_ok = _run_while_step(st, depth, loop_values, loop_iter)
            else:
                step_ok = _run_leaf_step(st, depth, loop_values, loop_iter)
            if not step_ok:
                block_ok = False
                if state["timed_out"] or state["budget_exceeded"] or not st["continue_on_error"]:
                    return False, True
        return block_ok, False

    _exec_block(steps, depth=0, loop_values={})

    if not state["last_title"] and not state["last_url"]:
        snap = _read_json(_snap_path(), {})
        if isinstance(snap, dict):
            state["last_title"] = str(snap.get("title", "") or "")
            state["last_url"] = str(snap.get("url", "") or "")

    all_ok = (
        all(r["ok"] for r in state["top_results"])
        and len(state["top_results"]) == len(steps)
        and not state["budget_exceeded"]
        and not state["timed_out"]
    )
    out = {
        "ok": all_ok,
        "steps": state["all_results"],
        "failed_step": state["failed_step"],
        **({"reason": state["failed_reason"]} if state["failed_reason"] is not None else {}),
        "title": state["last_title"],
        "url": state["last_url"],
    }
    print(json.dumps(_redact_secret_obj(out, secret_values, exact_short=secret_values), ensure_ascii=False))
    if not all_ok:
        sys.exit(1)


def cmd_batch(args):
    sources = sum(1 for x in (args.steps, args.source, args.from_record) if x is not None)
    if sources > 1:
        _batch_err("usa solo uno de: <file.json>/'-', --steps, o --from-record")
    if sources == 0:
        _batch_err("indica <file.json>, '-' para stdin, --steps '<json>', o --from-record <name>")
    if args.timeout <= 0:
        _batch_err("--timeout debe ser mayor que 0")

    from_record_path = None
    stdin_used = False
    if args.from_record is not None:
        raw_steps, rec_file = _batch_steps_from_record(args.from_record)
        from_record_path = str(rec_file)
    else:
        if args.steps is not None:
            raw_text = args.steps
        elif args.source == "-":
            if getattr(args, "vars_file", None) == "-":
                _batch_err("no se puede usar '-' para el plan y --vars-file a la vez")
            stdin_used = True
            raw_text = sys.stdin.read()
        else:
            src_path = Path(args.source)
            if not src_path.is_file():
                _batch_err(f"archivo no encontrado: {args.source}")
            raw_text = src_path.read_text(encoding="utf-8")

        try:
            raw_steps = json.loads(raw_text)
        except json.JSONDecodeError as e:
            _batch_err(f"JSON invalido: {e}")

    _execute_batch(args, raw_steps, from_record_path=from_record_path, stdin_used=stdin_used)


def _save_validated_plan(name, raw_steps, extra=None):
    """Validate template syntax + dry step checks and write plan to STATE/plans/<name>.json."""
    _validate_plan_name(name)
    _batch_preflight_vars(raw_steps, {}, set(), allow_missing=True)
    parser, sub, _ = _build_parser()
    _batch_parse_steps(raw_steps, parser, sub, vars_map={}, placeholder_missing="1")

    pdir = _plans_dir()
    pdir.mkdir(parents=True, exist_ok=True)
    dest = pdir / f"{name}.json"
    dest.write_text(json.dumps(raw_steps, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    out = {
        "ok": True,
        "saved": name,
        "path": str(dest),
        "steps": len(raw_steps),
        "bytes": dest.stat().st_size,
        **(extra or {}),
    }
    print(json.dumps(out, ensure_ascii=False))


def cmd_plan(args):
    subcmd = args.plan_cmd
    pdir = _plans_dir()

    if subcmd == "save":
        _validate_plan_name(args.name)
        if args.source == "-":
            raw_text = sys.stdin.read()
        else:
            src_path = Path(args.source)
            if not src_path.is_file():
                _batch_err(f"archivo no encontrado: {args.source}")
            raw_text = src_path.read_text(encoding="utf-8")
        try:
            raw_steps = json.loads(raw_text)
        except json.JSONDecodeError as e:
            _batch_err(f"JSON invalido: {e}")
        _save_validated_plan(args.name, raw_steps)
        return

    if subcmd == "save-record":
        _validate_plan_name(args.name)
        raw_steps, rec_file = _batch_steps_from_record(args.record)
        _save_validated_plan(args.name, raw_steps, extra={"from_record": str(rec_file)})
        return

    if subcmd == "list":
        items = []
        if pdir.is_dir():
            for p in sorted(pdir.glob("*.json")):
                try:
                    st = p.stat()
                    data = json.loads(p.read_text(encoding="utf-8"))
                    step_count = len(data) if isinstance(data, list) else None
                except Exception:
                    st = p.stat()
                    step_count = None
                items.append({
                    "name": p.stem,
                    "steps": step_count,
                    "bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                })
        print(json.dumps({"ok": True, "count": len(items), "plans": items}, ensure_ascii=False))
        return

    if subcmd == "show":
        name = _validate_plan_name(args.name)
        plan_file = pdir / f"{name}.json"
        if not plan_file.is_file():
            _batch_err(f"plan no encontrado: {name}")
        try:
            data = json.loads(plan_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            _batch_err(f"plan '{name}' tiene JSON invalido: {e}")
        steps_count = len(data) if isinstance(data, list) else None
        print(json.dumps({
            "ok": True,
            "name": name,
            "path": str(plan_file),
            "steps": steps_count,
            "bytes": plan_file.stat().st_size,
            "plan": data,
        }, ensure_ascii=False))
        return

    if subcmd == "run":
        name = _validate_plan_name(args.name)
        if args.timeout <= 0:
            _batch_err("--timeout debe ser mayor que 0")
        plan_file = pdir / f"{name}.json"
        if not plan_file.is_file():
            _batch_err(f"plan no encontrado: {name}")
        try:
            raw_steps = json.loads(plan_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            _batch_err(f"plan '{name}' tiene JSON invalido: {e}")
        _execute_batch(args, raw_steps, from_record_path=None, stdin_used=False)
        return

    if subcmd == "rm":
        name = _validate_plan_name(args.name)
        plan_file = pdir / f"{name}.json"
        if not plan_file.is_file():
            _batch_err(f"plan no encontrado: {name}")
        plan_file.unlink()
        print(json.dumps({"ok": True, "removed": name, "path": str(plan_file)}, ensure_ascii=False))
        return


_ROUTE_HB_RULES = (
    (r"\b(?:login|log\s+in|sign\s+in|iniciar\s+sesion|inicia\s+sesion|autentic\w*)\b", 2, "hb: login/autenticacion"),
    (r"\b(?:form|forms|formulario|formularios|rellena\w*|fill|type|escribe|escribir|campo|campos|field|fields|usuario|username|password|contrasena|credencial\w*|vault|browser_vault)\b", 2, "hb: campos de formulario/credenciales"),
    (r"\b(?:checkbox|casilla|check|uncheck|marca|desmarca|radio|dropdown|select|combobox|elige|choose|opcion|option)\b", 2, "hb: checkbox/dropdown/select"),
    (r"\b(?:upload|sube|subir|adjunta\w*|archivo|descarga|download)\b", 2, "hb: upload/download"),
    (r"\b(?:haz\s+clic|clic\w*|click\w*|pulsa\w*|presiona\w*|press|hover|scroll|drag|arrastra\w*|tap|swipe)\b", 2, "hb: interaccion por texto/ref"),
    (r"\b(?:navigate|navega\w*|goto|ve\s+a|abre|abrir|wait|espera\w*|tab|pestana\w*|iframe|frame|dialog\w*|alert|confirm|cookie\w*|storage|submit|envia\w*|guardar)\b", 1, "hb: navegacion/espera/estado"),
    (r"\b(?:repeatable|repetible|record|graba\w*|replay|batch|flujo|paso\s+a\s+paso|step\s+by\s+step|snapshot|refs?)\b", 2, "hb: flujo repetible/grabable"),
)

_ROUTE_HARNESS_RULES = (
    (r"\b(?:queryselector(?:all)?|getelementbyid|getelementsby\w*|document\.|window\.)\b", 3, "harness: API DOM directa (querySelector/document)"),
    (r"\b(?:eval|evaluate|javascript|custom\s+js|js|script|codigo|code|programa\w*)\b", 2, "harness: evaluacion/script JS"),
    (r"\b(?:selectors?|css\s+selector|xpath)\b", 2, "harness: selectores CSS/XPath"),
    (r"\b(?:scrap\w*|raspa\w*|extrae\w*|extract\w*|parse\w*)\b", 2, "harness: extraccion/scraping"),
    (r"\b(?:table\s+rows?|filas?|tablas?|all\s+rows|structured|json|csv|dom|innerhtml|outerhtml|dataset|computedstyle)\b", 2, "harness: datos estructurados/filas"),
    (r"\b(?:bucle|loop|itera\w*|foreach|regex|agrega\w*|aggregate)\b", 2, "harness: logica/iteracion programatica"),
)


def _route_normalize(text):
    norm = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return stripped.lower()


def classify_route(task_text):
    norm = _route_normalize(task_text)
    score_hb = 0
    score_harness = 0
    reasons = []

    for pat, weight, label in _ROUTE_HB_RULES:
        if re.search(pat, norm):
            score_hb += weight
            reasons.append(label)

    for pat, weight, label in _ROUTE_HARNESS_RULES:
        if re.search(pat, norm):
            score_harness += weight
            reasons.append(label)

    if score_hb == 0 and score_harness == 0:
        recommend = "either"
        reasons.append("sin senales fuertes de DOM/JS ni de formulario/interaccion")
    elif abs(score_hb - score_harness) <= 1 and score_hb > 0 and score_harness > 0:
        recommend = "either"
    elif score_hb > score_harness:
        recommend = "hb"
    else:
        recommend = "harness"

    if recommend == "hb":
        hint = "Usa hb (o hb batch para secuencias en 1 llamada): ideal para modelos baratos/rapidos y flujos de formularios, clics y esperas sin programar DOM."
    elif recommend == "harness":
        hint = "Usa browser_exec (harness): ideal con un modelo fuerte programando JS/DOM (querySelector/evaluate) para extraccion estructurada en 1-2 llamadas."
    else:
        hint = "Cualquiera sirve: usa hb (batch) para modelos baratos o flujos repetibles/grabables; usa browser_exec si un modelo fuerte va a extraer datos con JS."

    return {
        "recommend": recommend,
        "score_hb": score_hb,
        "score_harness": score_harness,
        "reasons": reasons,
        "hint": hint,
    }


def cmd_route(args):
    task_text = " ".join(args.task) if isinstance(args.task, list) else str(args.task or "")
    print(json.dumps(classify_route(task_text), ensure_ascii=False))


def _build_parser():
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

    dl_p = sub.add_parser("download")
    dl_p.add_argument("target")
    dl_p.add_argument("value", nargs="?", default=None)
    dl_p.add_argument("--timeout", type=float, default=10.0)

    dls_p = sub.add_parser("downloads")
    dls_p.add_argument("--dir", default="")
    dls_p.add_argument("--limit", type=int, default=50)

    st_p = sub.add_parser("storage")
    st_sub = st_p.add_subparsers(dest="storage_cmd")
    st_g = st_sub.add_parser("get"); st_g.add_argument("area", choices=["local", "session"]); st_g.add_argument("key"); st_g.add_argument("--show", action="store_true")
    st_s = st_sub.add_parser("set"); st_s.add_argument("area", choices=["local", "session"]); st_s.add_argument("key"); st_s.add_argument("value")
    st_d = st_sub.add_parser("del"); st_d.add_argument("area", choices=["local", "session"]); st_d.add_argument("key")
    st_c = st_sub.add_parser("clear"); st_c.add_argument("area", choices=["local", "session", "all"])
    st_ex = st_sub.add_parser("export"); st_ex.add_argument("--out", default=""); st_ex.add_argument("--show-values", action="store_true")
    st_im = st_sub.add_parser("import"); st_im.add_argument("path"); st_im.add_argument("--show", action="store_true")
    st_idb = st_sub.add_parser("idb"); st_idb.add_argument("target", nargs="?", default="list")

    tp_p = sub.add_parser("tap"); tp_p.add_argument("ref")
    tp_p.add_argument("--wait-text", default=None); tp_p.add_argument("--wait-selector", default=None); tp_p.add_argument("--timeout", type=float, default=15.0)
    tm_p = sub.add_parser("touchmove"); tm_p.add_argument("ref_a"); tm_p.add_argument("ref_b")
    swp_p = sub.add_parser("swipe"); swp_p.add_argument("ref"); swp_p.add_argument("direction", choices=["left", "right", "up", "down"]); swp_p.add_argument("px", nargs="?", type=float, default=200.0)
    ts_p = sub.add_parser("touchscreen"); ts_p.add_argument("mode", choices=["on", "off", "status"])

    pm_p = sub.add_parser("printmedia"); pm_p.add_argument("action", choices=["screen", "print", "clear", "status"])
    th_p = sub.add_parser("throttle"); th_p.add_argument("profile", choices=["none", "slow4g", "cpu4x", "clear", "status"])

    ax_p = sub.add_parser("ax"); ax_p.add_argument("--root", default=None)
    axf_p = sub.add_parser("axfind"); axf_p.add_argument("query"); axf_p.add_argument("--live", action="store_true")

    ca_p = sub.add_parser("cache"); ca_p.add_argument("action", choices=["clear"])
    sub.add_parser("perf")
    sub.add_parser("sw")
    pmn_p = sub.add_parser("permission"); pmn_p.add_argument("name"); pmn_p.add_argument("action", choices=["grant", "deny", "prompt", "reset"]); pmn_p.add_argument("--origin", default="")

    col_p = sub.add_parser("_collector")
    col_p.add_argument("--ws", required=True)
    col_p.add_argument("--target-id", default="")

    bt_p = sub.add_parser("batch")
    bt_p.add_argument("source", nargs="?", default=None)
    bt_p.add_argument("--steps", default=None)
    bt_p.add_argument("--from-record", dest="from_record", default=None)
    bt_p.add_argument("--var", action="append", default=[], dest="vars_cli")
    bt_p.add_argument("--vars-file", default=None, dest="vars_file")
    bt_p.add_argument("--env", action="store_true", dest="use_env")
    bt_p.add_argument("--dry-run", action="store_true")
    bt_p.add_argument("--heal", action="store_true")
    bt_p.add_argument("--timeout", type=float, default=120.0)

    pl_p = sub.add_parser("plan")
    pl_sub = pl_p.add_subparsers(dest="plan_cmd", required=True)
    pl_sv = pl_sub.add_parser("save"); pl_sv.add_argument("name"); pl_sv.add_argument("source")
    pl_sub.add_parser("list")
    pl_sh = pl_sub.add_parser("show"); pl_sh.add_argument("name")
    pl_rn = pl_sub.add_parser("run")
    pl_rn.add_argument("name")
    pl_rn.add_argument("--var", action="append", default=[], dest="vars_cli")
    pl_rn.add_argument("--vars-file", default=None, dest="vars_file")
    pl_rn.add_argument("--env", action="store_true", dest="use_env")
    pl_rn.add_argument("--dry-run", action="store_true")
    pl_rn.add_argument("--heal", action="store_true")
    pl_rn.add_argument("--timeout", type=float, default=120.0)
    pl_rm = pl_sub.add_parser("rm"); pl_rm.add_argument("name")
    pl_sr = pl_sub.add_parser("save-record"); pl_sr.add_argument("name"); pl_sr.add_argument("record")

    rt_p = sub.add_parser("route")
    rt_p.add_argument("task", nargs="+")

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
        "download": cmd_download,
        "downloads": cmd_downloads,
        "storage": cmd_storage,
        "tap": cmd_tap,
        "touchmove": cmd_touchmove,
        "swipe": cmd_swipe,
        "touchscreen": cmd_touchscreen,
        "printmedia": cmd_printmedia,
        "throttle": cmd_throttle,
        "ax": cmd_ax,
        "axfind": cmd_axfind,
        "cache": cmd_cache,
        "perf": cmd_perf,
        "sw": cmd_sw,
        "permission": cmd_permission,
        "_collector": cmd__collector,
        "batch": cmd_batch,
        "plan": cmd_plan,
        "route": cmd_route,
    }
    return p, sub, dispatch


def _record_pre_ref_meta(args):
    ref_attrs = _ref_attrs_for_parsed(args)
    if not ref_attrs:
        return None
    ref_val = getattr(args, ref_attrs[0], None)
    if not isinstance(ref_val, str) or not _REF_RE.match(ref_val):
        return None
    snap = _read_json(_snap_path(), {})
    if not snap:
        return None
    for el in snap.get("elements") or []:
        if isinstance(el, dict) and el.get("ref") == ref_val:
            meta = {}
            if isinstance(el.get("name"), str) and el["name"].strip():
                meta["name"] = el["name"].strip()
            if isinstance(el.get("role"), str) and el["role"].strip():
                meta["role"] = el["role"].strip()
            elif isinstance(el.get("tag"), str) and el["tag"].strip():
                meta["role"] = el["tag"].strip()
            return meta or None
    return None


def main():
    p, _, dispatch = _build_parser()
    args = p.parse_args()

    rec_name = _active_record_name() if args.cmd not in ("record", "_collector") else None
    if not rec_name:
        dispatch[args.cmd](args)
        return

    pre_meta = _record_pre_ref_meta(args)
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
        rec_summary = _record_extract_summary(rec_buf.getvalue(), exit_code)
        if pre_meta:
            for mk, mv in pre_meta.items():
                if mk not in rec_summary:
                    rec_summary[mk] = mv
        entry = {
            "ts": round(time.time(), 3),
            "argv": list(sys.argv[1:]),
            "summary": rec_summary,
            "ms": ms,
        }
        if args.cmd == "batch" or (args.cmd == "plan" and getattr(args, "plan_cmd", None) == "run"):
            entry["cmd"] = "batch"
            entry["steps"] = rec_summary.get("steps", 0)
        rec_file = _records_dir() / f"{rec_name}.jsonl"
        rec_file.parent.mkdir(parents=True, exist_ok=True)
        with rec_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
