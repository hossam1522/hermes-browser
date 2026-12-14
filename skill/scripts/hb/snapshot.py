"""DOM snapshot JS, element lookup, waiting helpers, and geometry measurement."""
import json
import time

from .cdp import DialogPendingError
from .state import _read_json, _snap_path, _write_json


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
