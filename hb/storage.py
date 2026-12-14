"""Web storage (localStorage, sessionStorage, IndexedDB) inspection and mutation."""
import json
import time
from pathlib import Path

from .input import with_page
from .state import _write_json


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
