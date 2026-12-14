"""Cache clearing, performance metrics, service workers, and permissions."""
import json
import time

from . import cdp as _cdp
from .emulate import _build_hold_ops, _sync_state_to_collector
from .input import with_page
from .state import _emulate_path, _read_json, _write_json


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
            _cdp.with_browser(apply_perm)
        except Exception as e_bw:
            if _cdp._is_real_runtime() and "webSocketDebuggerUrl" in str(e_bw):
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
