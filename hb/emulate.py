"""Device/UA/geo/tz/lang emulation, print media, and CPU/network throttling."""
import json
import sys
import time

from . import cdp as _cdp
from .cdp import page_id, resolve_active
from .collector import _collector_sync_emulation, _collector_try_request
from .input import with_page
from .state import _emulate_path, _read_json, _write_json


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
    if not _cdp._is_real_runtime():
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

    if action == "clear" and _cdp._is_real_runtime():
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

    if action != "clear" and _cdp._is_real_runtime():
        # Keep emulation active across subsequent CLI invocations via the shared collector session.
        hold_ops = _build_hold_ops(st)
        keep = bool(hold_ops) and ((action != "desktop") or bool(st.get("geo") or st.get("tz") or st.get("lang") or st.get("touch") or st.get("printmedia") or st.get("throttle")))
        if not hold_ops:
            hold_ops = [[m, prm, soft] for m, prm, soft in ops]
        _collector_sync_emulation(hold_ops, keep=keep)

    print(json.dumps(out, ensure_ascii=False))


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
    ps = _cdp.pages()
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
