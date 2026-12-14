import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import hb  # noqa: E402


class ScriptedWS:
    def __init__(self, target_url, handler):
        self.target_url = target_url
        self.handler = handler
        self.sent = []
        self._queue = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        pass

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        mid = msg["id"]
        method = msg["method"]
        params = msg.get("params") or {}
        out = self.handler(self, method, params, msg)
        if isinstance(out, dict) and "__error__" in out:
            self._queue.append(json.dumps({"id": mid, "error": out["__error__"]}))
        else:
            self._queue.append(json.dumps({"id": mid, "result": out or {}}))

    def recv(self, timeout=30):
        if not self._queue:
            raise TimeoutError("empty fake ws queue")
        return self._queue.pop(0)


class FakeClock:
    def __init__(self):
        self.now = 3000.0
        self.sleeps = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.now += dt


def make_canned_snap(url="https://example.com/page"):
    return {
        "title": "Test Page",
        "url": url,
        "h1": "Heading",
        "count": 2,
        "truncated": False,
        "elements": [
            {
                "ref": "e1",
                "role": "link",
                "name": "Download File",
                "tag": "a",
                "id": "dl-link",
                "name_attr": "",
                "href": "https://example.com/file.txt",
                "type": "",
                "placeholder": "",
                "label": "",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 120,
                "y": 80,
                "w": 80,
                "h": 24,
            },
            {
                "ref": "e2",
                "role": "button",
                "name": "Target Box",
                "tag": "button",
                "id": "box-btn",
                "name_attr": "",
                "href": "",
                "type": "button",
                "placeholder": "",
                "label": "",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 320,
                "y": 240,
                "w": 100,
                "h": 30,
            },
        ],
        "text": "Hello",
        "ts": 1700000000,
    }


class Iter5Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.orig_state = hb.STATE
        self.orig_snap = hb.SNAP
        self.orig_active = hb.ACTIVE
        hb.STATE = self.state_dir
        hb.SNAP = self.state_dir / "snapshot.json"
        hb.ACTIVE = self.state_dir / "active.json"
        self.tabs = [
            {
                "id": "T0",
                "type": "page",
                "title": "Test Page",
                "url": "https://example.com/page",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9224/devtools/page/T0",
            }
        ]
        self.ws_instances = []

    def tearDown(self):
        hb.STATE = self.orig_state
        hb.SNAP = self.orig_snap
        hb.ACTIVE = self.orig_active
        self.tmp.cleanup()

    def _run(self, argv, handler=None, http_handler=None, expect_exit=None):
        if handler is None:
            handler = lambda ws, m, p, msg: {}
        if http_handler is None:
            def http_handler(path, data=None, timeout=10, method=None):
                if path == "/json/version":
                    return {"webSocketDebuggerUrl": "ws://127.0.0.1:9224/devtools/browser/B0"}
                return {}

        def make_ws(target):
            ws = ScriptedWS(target["webSocketDebuggerUrl"], handler)
            self.ws_instances.append(ws)
            return ws

        buf = io.StringIO()
        with mock.patch.object(hb, "pages", return_value=self.tabs), \
             mock.patch.object(hb, "ws_connect", side_effect=make_ws), \
             mock.patch.object(hb, "http_json", side_effect=http_handler), \
             mock.patch.object(sys, "argv", ["hb.py", *argv]), \
             contextlib.redirect_stdout(buf):
            if expect_exit is not None:
                with self.assertRaises(SystemExit) as cm:
                    hb.main()
                self.assertEqual(cm.exception.code, expect_exit)
            else:
                hb.main()
        raw = buf.getvalue().strip()
        return json.loads(raw) if raw else None

    def test_download_config_persistence_list_filtering_and_click_wait(self):
        dl_dir = self.state_dir / "custom-dl"
        out_set = self._run(["download", "dir", str(dl_dir)])
        self.assertTrue(out_set["ok"])
        self.assertEqual(out_set["dir"], str(dl_dir.resolve()))
        self.assertTrue(dl_dir.is_dir())
        # Sent on browser-level WS from /json/version
        self.assertEqual(self.ws_instances[-1].target_url, "ws://127.0.0.1:9224/devtools/browser/B0")
        bcall = next(m for m in self.ws_instances[-1].sent if m["method"] == "Browser.setDownloadBehavior")
        self.assertEqual(bcall["params"]["behavior"], "allow")
        self.assertEqual(bcall["params"]["downloadPath"], str(dl_dir.resolve()))
        self.assertTrue(bcall["params"]["eventsEnabled"])

        # Persisted in config.json
        cfg = hb.load_config()
        self.assertEqual(cfg["downloads"]["dir"], str(dl_dir.resolve()))
        st_out = self._run(["download", "dir", "status"])
        self.assertTrue(st_out["configured"])
        self.assertEqual(st_out["dir"], str(dl_dir.resolve()))

        # Populate files + nested subdir (must ignore subdir)
        (dl_dir / "a.txt").write_text("alpha", encoding="utf-8")
        (dl_dir / "b.bin").write_bytes(b"1234567890")
        sub = dl_dir / "nested"
        sub.mkdir()
        (sub / "secret.txt").write_text("do-not-recurse", encoding="utf-8")
        os.utime(dl_dir / "a.txt", (1000, 1000))
        os.utime(dl_dir / "b.bin", (2000, 2000))

        ls_out = self._run(["downloads", "--limit", "1"])
        self.assertEqual(ls_out["total"], 2)
        self.assertEqual(ls_out["count"], 1)
        self.assertEqual(ls_out["files"][0]["name"], "b.bin")
        self.assertEqual(ls_out["files"][0]["size"], 10)
        self.assertIn("mtime", ls_out["files"][0])

        ls_all = self._run(["downloads", "--dir", str(dl_dir)])
        names = {f["name"] for f in ls_all["files"]}
        self.assertEqual(names, {"a.txt", "b.bin"})

        # Clear config
        clr_out = self._run(["download", "dir", "clear"])
        self.assertTrue(clr_out["cleared"])
        self.assertNotIn("downloads", hb.load_config())

        # download <ref> creates default STATE/downloads dir and waits for new file
        hb._write_json(hb._snap_path(), make_canned_snap())
        default_dl = self.state_dir / "downloads"
        clock = FakeClock()
        created = {"done": False}

        def dl_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 120, "y": 80}}}
                return {"result": {"value": None}}
            if method == "Input.dispatchMouseEvent" and params.get("type") == "mouseReleased":
                if not created["done"]:
                    default_dl.mkdir(parents=True, exist_ok=True)
                    (default_dl / "report.csv").write_text("col1,col2\n1,2\n", encoding="utf-8")
                    created["done"] = True
            return {}

        with mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            dl_ok = self._run(["download", "e1", "--timeout", "2"], handler=dl_handler)
        self.assertTrue(dl_ok["ok"])
        self.assertEqual(dl_ok["file"], "report.csv")
        self.assertEqual(dl_ok["bytes"], len("col1,col2\n1,2\n"))

        # download <ref> timeout exits 1 with JSON error
        def noop_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                return {"result": {"value": None}}
            return {}

        with mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            dl_fail = self._run(["download", "e1", "--timeout", "0.5"], handler=noop_handler, expect_exit=1)
        self.assertFalse(dl_fail["ok"])
        self.assertIn("timeout", dl_fail["error"])

    def test_storage_redaction_crud_export_import_and_idb(self):
        captured_exprs = []
        mem = {
            "local": {"api_token": "super-secret-xyz", "theme": "dark"},
            "session": {"sid": "sess-999"},
        }

        def st_handler(ws, method, params, msg):
            if method == "Network.getCookies":
                return {"cookies": [{"name": "c1", "value": "v1"}, {"name": "c2", "value": "v2"}]}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                captured_exprs.append(expr)
                if "local: dump(window.localStorage)" in expr:
                    inc = "const inc = true;" in expr
                    def mk(d):
                        out = []
                        for k in sorted(d):
                            ent = {"key": k, "length": len(d[k])}
                            if inc:
                                ent["value"] = d[k]
                            out.append(ent)
                        return out
                    return {"result": {"value": {
                        "origin": "https://example.com",
                        "url": "https://example.com/page",
                        "local": {"count": len(mem["local"]), "keys": mk(mem["local"])} if "keys" in expr else mk(mem["local"]),
                        "session": {"count": len(mem["session"]), "keys": mk(mem["session"])} if "keys" in expr else mk(mem["session"]),
                    }}}
                if "const s = window.localStorage" in expr and "s.getItem" in expr and "deleted" not in expr:
                    v = mem["local"].get("api_token")
                    out = {"origin": "https://example.com", "exists": v is not None, "length": len(v) if v is not None else 0}
                    if "if (true && exists)" in expr and v is not None:
                        out["value"] = v
                    return {"result": {"value": out}}
                if "setItem" in expr and "window.localStorage.setItem" in expr and "for (const [k, v]" not in expr:
                    return {"result": {"value": "https://example.com"}}
                if "deleted: had" in expr:
                    return {"result": {"value": {"origin": "https://example.com", "deleted": True}}}
                if "window.localStorage.clear()" in expr:
                    return {"result": {"value": {"origin": "https://example.com", "cleared": {"local": 2, "session": 0}}}}
                if "for (const [k, v]" in expr:
                    return {"result": {"value": "https://example.com"}}
                if "indexedDB.databases()" in expr and "indexedDB.open" not in expr:
                    return {"result": {"value": {"supported": True, "origin": "https://example.com", "databases": [{"name": "appdb", "version": 3}]}}}
                if "indexedDB.open" in expr:
                    return {"result": {"value": {"ok": True, "origin": "https://example.com", "database": "appdb", "exists": True, "stores": [{"name": "items", "count": 42}]}}}
            return {}

        # Summary hides values
        summary = self._run(["storage"], handler=st_handler)
        self.assertEqual(summary["origin"], "https://example.com")
        self.assertEqual(summary["cookies"], 2)
        self.assertEqual(summary["local"]["count"], 2)
        self.assertNotIn("super-secret-xyz", json.dumps(summary))
        self.assertEqual(summary["local"]["keys"][0], {"key": "api_token", "length": 16})

        # Get redacted by default
        g_red = self._run(["storage", "get", "local", "api_token"], handler=st_handler)
        self.assertTrue(g_red["redacted"])
        self.assertEqual(g_red["length"], 16)
        self.assertNotIn("value", g_red)
        self.assertNotIn("super-secret-xyz", json.dumps(g_red))

        # Get with --show reveals value
        g_show = self._run(["storage", "get", "local", "api_token", "--show"], handler=st_handler)
        self.assertFalse(g_show["redacted"])
        self.assertEqual(g_show["value"], "super-secret-xyz")

        # Set / del / clear capture JS and never leak set value
        set_out = self._run(["storage", "set", "local", "k1", "secret-val"], handler=st_handler)
        self.assertTrue(set_out["ok"])
        self.assertEqual(set_out["length"], 10)
        self.assertNotIn("secret-val", json.dumps(set_out))
        self.assertTrue(any('window.localStorage.setItem("k1", "secret-val")' in e for e in captured_exprs))

        del_out = self._run(["storage", "del", "local", "k1"], handler=st_handler)
        self.assertTrue(del_out["deleted"])
        self.assertTrue(any('s.removeItem("k1")' in e for e in captured_exprs))

        clr_out = self._run(["storage", "clear", "local"], handler=st_handler)
        self.assertEqual(clr_out["cleared"]["local"], 2)

        # Export redacted by default, --show-values includes values, import restores
        exp_path = self.state_dir / "st-export.json"
        exp_red = self._run(["storage", "export", "--out", str(exp_path)], handler=st_handler)
        self.assertTrue(exp_red["redacted"])
        saved_red = json.loads(exp_path.read_text())
        self.assertNotIn("value", saved_red["local"][0])

        exp_val_path = self.state_dir / "st-export-full.json"
        exp_full = self._run(["storage", "export", "--out", str(exp_val_path), "--show-values"], handler=st_handler)
        self.assertFalse(exp_full["redacted"])
        saved_full = json.loads(exp_val_path.read_text())
        self.assertEqual(saved_full["local"][0]["value"], "super-secret-xyz")

        imp_out = self._run(["storage", "import", str(exp_val_path)], handler=st_handler)
        self.assertEqual(imp_out["imported"], {"local": 2, "session": 1})
        self.assertNotIn("super-secret-xyz", json.dumps(imp_out))

        # IDB list + inspect
        idb_ls = self._run(["storage", "idb", "list"], handler=st_handler)
        self.assertEqual(idb_ls["count"], 1)
        self.assertEqual(idb_ls["databases"][0]["name"], "appdb")

        idb_db = self._run(["storage", "idb", "appdb"], handler=st_handler)
        self.assertTrue(idb_db["exists"])
        self.assertEqual(idb_db["stores"][0], {"name": "items", "count": 42})

    def test_touch_input_and_touchscreen(self):
        hb._write_json(hb._snap_path(), make_canned_snap())

        def touch_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_canned_snap()}}
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 120, "y": 80}}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
            return {}

        ts_on = self._run(["touchscreen", "on"], handler=touch_handler)
        self.assertTrue(ts_on["enabled"])
        self.assertTrue(any(m["method"] == "Emulation.setTouchEmulationEnabled" and m["params"]["enabled"] is True for m in self.ws_instances[-1].sent))

        with mock.patch.object(hb.time, "sleep"):
            tap_out = self._run(["tap", "e1"], handler=touch_handler)
        self.assertEqual(tap_out["tapped"], "e1")
        t_evs = [m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Input.dispatchTouchEvent"]
        self.assertEqual([e["type"] for e in t_evs], ["touchStart", "touchEnd"])
        self.assertEqual(len(t_evs[0]["touchPoints"]), 1)
        self.assertEqual(t_evs[1]["touchPoints"], [])

        with mock.patch.object(hb.time, "sleep"):
            tm_out = self._run(["touchmove", "e1", "e2"], handler=touch_handler)
        self.assertEqual(tm_out["touchmoved"], ["e1", "e2"])
        tm_evs = [m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Input.dispatchTouchEvent"]
        self.assertEqual(tm_evs[0]["type"], "touchStart")
        self.assertEqual(tm_evs[-1]["type"], "touchEnd")
        self.assertTrue(any(e["type"] == "touchMove" for e in tm_evs))

        with mock.patch.object(hb.time, "sleep"):
            sw_out = self._run(["swipe", "e1", "left", "50"], handler=touch_handler)
        self.assertEqual(sw_out["direction"], "left")
        self.assertLess(sw_out["to"][0], sw_out["from"][0])

        ts_off = self._run(["touchscreen", "off"], handler=touch_handler)
        self.assertFalse(ts_off["enabled"])

    def test_printmedia_throttle_and_closetab_cleanup(self):
        pm_out = self._run(["printmedia", "print"])
        self.assertEqual(pm_out["printmedia"], "print")
        self.assertTrue(any(m["method"] == "Emulation.setEmulatedMedia" and m["params"]["media"] == "print" for m in self.ws_instances[-1].sent))
        em_st = self._run(["emulate", "status"])
        self.assertEqual(em_st["printmedia"], "print")

        pm_clr = self._run(["printmedia", "clear"])
        self.assertFalse(pm_clr["active"])

        # Throttle slow4g & cpu4x
        th_4g = self._run(["throttle", "slow4g"])
        self.assertEqual(th_4g["profile"], "slow4g")
        net_cond = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Network.emulateNetworkConditions")
        self.assertEqual(net_cond["latency"], 150)

        th_cpu = self._run(["throttle", "cpu4x"])
        self.assertEqual(th_cpu["profile"], "cpu4x")
        cpu_rate = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Emulation.setCPUThrottlingRate")
        self.assertEqual(cpu_rate["rate"], 4)

        # Closing the throttled tab must clear throttle state
        self._run(["closetab"])
        th_st = self._run(["throttle", "status"])
        self.assertFalse(th_st["active"])
        self.assertEqual(th_st["profile"], "none")

        th_clr = self._run(["throttle", "clear"])
        self.assertFalse(th_clr["active"])

    def test_ax_flattening_and_axfind(self):
        raw_nodes = [
            {"nodeId": "1", "role": {"value": "RootWebArea"}, "name": {"value": "Wiki"}, "childIds": ["2", "3", "4"]},
            {"nodeId": "2", "role": {"value": "generic"}, "name": {"value": ""}, "childIds": ["5"]},
            {"nodeId": "3", "ignored": True, "role": {"value": "none"}, "name": {"value": "Hidden"}, "childIds": []},
            {"nodeId": "4", "role": {"value": "textbox"}, "name": {"value": "Search"}, "value": {"value": "hello"}, "childIds": []},
            {"nodeId": "5", "role": {"value": "heading"}, "name": {"value": "History of Web"}, "childIds": []},
        ]

        def ax_handler(ws, method, params, msg):
            if method == "Accessibility.getFullAXTree":
                return {"nodes": raw_nodes}
            if method == "Runtime.evaluate":
                return {"result": {"value": {"title": "Wiki", "url": "https://en.wikipedia.org/wiki/Web_browser"}}}
            return {}

        ax_out = self._run(["ax"], handler=ax_handler)
        self.assertEqual(ax_out["count"], 3)
        self.assertFalse(ax_out["truncated"])
        roles_names = [(n["role"], n["name"]) for n in ax_out["nodes"]]
        self.assertEqual(roles_names, [("RootWebArea", "Wiki"), ("heading", "History of Web"), ("textbox", "Search")])
        self.assertEqual(ax_out["nodes"][0]["children_refs"], ["5", "4"])
        self.assertEqual(ax_out["nodes"][2]["value"], "hello")

        # axfind uses cached ax.json
        find_out = self._run(["axfind", "history"])
        self.assertEqual(find_out["count"], 1)
        self.assertEqual(find_out["nodes"][0]["nodeId"], "5")

        # Cap 400 enforcement
        many = [{"nodeId": str(i), "role": {"value": "link"}, "name": {"value": f"Link {i}"}} for i in range(450)]
        flat, trunc = hb._flatten_ax_nodes(many, cap=400)
        self.assertEqual(len(flat), 400)
        self.assertTrue(trunc)

    def test_cache_perf_sw_and_permissions(self):
        def misc_handler(ws, method, params, msg):
            if method == "Performance.getMetrics":
                return {"metrics": [{"name": "JSHeapUsedSize", "value": 1234567}, {"name": "LayoutCount", "value": 9}]}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "caches.keys" in expr:
                    return {"result": {"value": {"origin": "https://example.com", "supported": True, "deleted": ["v1"]}}}
                if "getEntriesByType('navigation')" in expr:
                    return {"result": {"value": {
                        "title": "Example Domain",
                        "url": "https://example.com/",
                        "navigation": {"type": "navigate", "domContentLoaded": 45, "loadEvent": 80, "responseEnd": 30, "duration": 85},
                    }}}
                if "serviceWorker.getRegistrations" in expr:
                    return {"result": {"value": {"origin": "https://example.com", "supported": True, "registrations": [{"scope": "https://example.com/", "state": "activated"}]}}}
                if "location.origin" in expr:
                    return {"result": {"value": "https://example.com"}}
            return {}

        c_out = self._run(["cache", "clear"], handler=misc_handler)
        self.assertTrue(c_out["ok"])
        self.assertTrue(c_out["browser_cache_cleared"])
        self.assertEqual(c_out["deleted_caches"], ["v1"])
        self.assertTrue(any(m["method"] == "Network.clearBrowserCache" for m in self.ws_instances[-1].sent))

        p_out = self._run(["perf"], handler=misc_handler)
        self.assertEqual(p_out["title"], "Example Domain")
        self.assertEqual(p_out["metrics"]["JSHeapUsedSize"], 1234567)
        self.assertEqual(p_out["navigation"]["domContentLoaded"], 45)

        sw_out = self._run(["sw"], handler=misc_handler)
        self.assertEqual(sw_out["count"], 1)
        self.assertEqual(sw_out["registrations"][0]["state"], "activated")

        # Permissions: deny, grant, reset, and unknown soft-fail
        pm_deny = self._run(["permission", "geolocation", "deny"], handler=misc_handler)
        self.assertTrue(pm_deny["ok"])
        sp = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Browser.setPermission")
        self.assertEqual(sp["setting"], "denied")
        self.assertEqual(sp["origin"], "https://example.com")

        pm_reset = self._run(["permission", "geolocation", "reset"], handler=misc_handler)
        self.assertTrue(pm_reset["ok"])

        pm_unk = self._run(["permission", "bogus-perm", "grant"], handler=misc_handler)
        self.assertFalse(pm_unk["ok"])
        self.assertIn("supported", pm_unk)


if __name__ == "__main__":
    unittest.main()
