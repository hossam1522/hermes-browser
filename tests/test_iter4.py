import base64
import contextlib
import io
import json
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

    def push_event(self, method, params=None, session_id=None):
        ev = {"method": method, "params": params or {}}
        if session_id:
            ev["sessionId"] = session_id
        self._queue.append(json.dumps(ev))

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
        self.now = 2000.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.now += dt


def make_canned_snap(url="https://example.com/page"):
    return {
        "title": "Canned Title",
        "url": url,
        "h1": "Heading",
        "count": 2,
        "truncated": False,
        "elements": [
            {
                "ref": "e1",
                "role": "link",
                "name": "Docs",
                "tag": "a",
                "id": "docs-link",
                "name_attr": "",
                "href": "https://example.com/docs",
                "type": "",
                "placeholder": "",
                "label": "",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 50,
                "y": 50,
                "w": 40,
                "h": 20,
            },
            {
                "ref": "e2",
                "role": "img",
                "name": "Hero",
                "tag": "img",
                "id": "hero-img",
                "name_attr": "",
                "href": "",
                "type": "",
                "placeholder": "",
                "label": "",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 100,
                "y": 100,
                "w": 320,
                "h": 200,
            },
        ],
        "text": "Hello world",
        "links": [
            {"text": "Docs", "href": "/docs"},
            {"text": "Docs Duplicate", "href": "https://example.com/docs"},
            {"text": "External", "href": "https://other.org/about"},
        ],
        "images": [
            {"alt": "Hero", "src": "https://example.com/hero.png", "w": 320, "h": 200},
            {"alt": "", "src": "https://example.com/lazy.jpg", "w": 100, "h": 50},
        ],
        "meta": {
            "title": "Canned Title",
            "description": "Canned description",
            "canonical": "https://example.com/page",
            "lang": "en",
            "og": {"og:title": "OG Title", "og:type": "website"},
        },
        "ts": 1700000000,
    }


class Iter4Tests(unittest.TestCase):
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
                "title": "Test",
                "url": "https://example.com/page",
                "webSocketDebuggerUrl": "ws://t/0",
            }
        ]
        self.ws_instances = []

    def tearDown(self):
        hb.STATE = self.orig_state
        hb.SNAP = self.orig_snap
        hb.ACTIVE = self.orig_active
        self.tmp.cleanup()

    def _run(self, argv, handler=None, raw_output=False):
        if handler is None:
            handler = lambda ws, m, p, g: {}
        created = self.ws_instances

        def fake_ws_connect(target):
            ws = ScriptedWS(target["webSocketDebuggerUrl"], handler)
            created.append(ws)
            return ws

        buf = io.StringIO()
        with mock.patch.object(hb, "pages", return_value=self.tabs), mock.patch.object(
            hb, "ws_connect", side_effect=fake_ws_connect
        ), mock.patch.object(sys, "argv", ["hb.py", *argv]), contextlib.redirect_stdout(buf):
            hb.main()
        text = buf.getvalue().strip()
        return text if raw_output else json.loads(text)

    def test_pdf_params_formats_and_error(self):
        fake_pdf = b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n%%EOF"
        b64_pdf = base64.b64encode(fake_pdf).decode()

        def handler(ws, method, params, msg):
            if method == "Page.printToPDF":
                return {"data": b64_pdf}
            return {}

        out_a4 = self._run(
            ["pdf", "--format", "A4", "--landscape", "--no-background", "--scale", "0.8", "--margin-top-mm", "25.4"],
            handler,
        )
        self.assertTrue(out_a4["ok"])
        self.assertEqual(out_a4["format"], "A4")
        self.assertEqual(out_a4["pages"], 1)
        self.assertTrue(Path(out_a4["path"]).read_bytes().startswith(b"%PDF-1.4"))
        pdf_call = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Page.printToPDF")
        self.assertAlmostEqual(pdf_call["paperWidth"], 8.27)
        self.assertAlmostEqual(pdf_call["paperHeight"], 11.69)
        self.assertTrue(pdf_call["landscape"])
        self.assertFalse(pdf_call["printBackground"])
        self.assertAlmostEqual(pdf_call["scale"], 0.8)
        self.assertAlmostEqual(pdf_call["marginTop"], 1.0, places=3)

        custom_out = self.state_dir / "legal.pdf"
        out_legal = self._run(["pdf", "--format", "Legal", "--out", str(custom_out)], handler)
        self.assertEqual(out_legal["path"], str(custom_out))
        legal_call = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Page.printToPDF")
        self.assertEqual((legal_call["paperWidth"], legal_call["paperHeight"]), (8.5, 14.0))
        self.assertTrue(legal_call["printBackground"])

        # CDP error returns honest error JSON + exit 1
        def fail_handler(ws, method, params, msg):
            if method == "Page.printToPDF":
                return {"__error__": {"code": -32000, "message": "PrintToPDF failed"}}
            return {}

        buf = io.StringIO()
        with mock.patch.object(hb, "pages", return_value=self.tabs), mock.patch.object(
            hb, "ws_connect", side_effect=lambda t: ScriptedWS(t["webSocketDebuggerUrl"], fail_handler)
        ), mock.patch.object(sys, "argv", ["hb.py", "pdf"]), contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                hb.main()
        self.assertEqual(cm.exception.code, 1)
        err_out = json.loads(buf.getvalue().strip())
        self.assertFalse(err_out["ok"])
        self.assertIn("PrintToPDF", err_out["error"])

    def test_emulate_presets_ua_geo_tz_lang_status_and_clear(self):
        out_mob = self._run(["emulate", "mobile"])
        self.assertTrue(out_mob["ok"])
        self.assertEqual((out_mob["width"], out_mob["height"], out_mob["dpr"]), (390, 844, 3))
        sent = self.ws_instances[-1].sent
        dm = next(m["params"] for m in sent if m["method"] == "Emulation.setDeviceMetricsOverride")
        self.assertEqual((dm["width"], dm["height"], dm["deviceScaleFactor"], dm["mobile"]), (390, 844, 3, True))
        touch = next(m["params"] for m in sent if m["method"] == "Emulation.setTouchEmulationEnabled")
        self.assertTrue(touch["enabled"])
        ua_call = next(m["params"] for m in sent if m["method"] == "Emulation.setUserAgentOverride")
        self.assertIn("iPhone", ua_call["userAgent"])

        # Status reads persisted emulate.json (not config.json)
        status = self._run(["emulate", "status"])
        self.assertEqual(status["preset"], "mobile")
        self.assertFalse(hb._config_path().exists())

        # Tablet preset
        out_tab = self._run(["emulate", "tablet"])
        self.assertEqual((out_tab["width"], out_tab["height"], out_tab["dpr"]), (768, 1024, 2))

        # Custom UA
        out_ua = self._run(["emulate", "ua", "CustomBot/1.0"])
        self.assertEqual(out_ua["ua"], "CustomBot/1.0")
        ua_net = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Network.setUserAgentOverride")
        self.assertEqual(ua_net["userAgent"], "CustomBot/1.0")

        # Geo (including negative latitude!)
        out_geo = self._run(["emulate", "geo", "-33.8688", "151.2093"])
        self.assertAlmostEqual(out_geo["latitude"], -33.8688)
        geo_call = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Emulation.setGeolocationOverride")
        self.assertAlmostEqual(geo_call["latitude"], -33.8688)

        self._run(["emulate", "geo", "clear"])
        self.assertTrue(any(m["method"] == "Emulation.clearGeolocationOverride" for m in self.ws_instances[-1].sent))

        # Timezone
        self._run(["emulate", "tz", "Europe/Madrid"])
        tz_call = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Emulation.setTimezoneOverride")
        self.assertEqual(tz_call["timezoneId"], "Europe/Madrid")

        # Lang (with soft fail on Emulation.setLocaleOverride)
        def lang_handler(ws, method, params, msg):
            if method == "Emulation.setLocaleOverride":
                return {"__error__": {"code": -32000, "message": "Locale override unsupported"}}
            return {}

        out_lang = self._run(["emulate", "lang", "es-ES"], lang_handler)
        self.assertEqual(out_lang["lang"], "es-ES")
        self.assertIn("notes", out_lang)
        hdr = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Network.setExtraHTTPHeaders")
        self.assertEqual(hdr["headers"]["Accept-Language"], "es-ES")

        # Clear
        out_clr = self._run(["emulate", "clear"])
        self.assertFalse(out_clr["active"])
        clr_methods = {m["method"] for m in self.ws_instances[-1].sent}
        self.assertIn("Emulation.clearDeviceMetricsOverride", clr_methods)
        self.assertIn("Emulation.setTouchEmulationEnabled", clr_methods)
        self.assertIn("Emulation.clearGeolocationOverride", clr_methods)

    def test_net_collector_redaction_filtering_and_body_on_demand(self):
        ws = ScriptedWS("ws://t/0", lambda *a: {})
        d = hb.CollectorDaemon(ws, target_id="T0", ws_url="ws://t/0")
        d.handle_ipc({"cmd": "configure", "net": True})
        # Feed sensitive headers/cookies/postData in CDP event -> must NEVER be written to jsonl
        d.handle_event({
            "method": "Network.requestWillBeSent",
            "params": {
                "requestId": "R1",
                "type": "Fetch",
                "request": {
                    "method": "POST",
                    "url": "https://api.example.com/login",
                    "headers": {"Authorization": "Bearer TOP_SECRET", "Cookie": "sid=xyz"},
                    "postData": "password=hunter2",
                },
            },
        })
        d.handle_event({
            "method": "Network.responseReceived",
            "params": {
                "requestId": "R1",
                "type": "Fetch",
                "response": {"status": 200, "mimeType": "application/json", "headers": {"Set-Cookie": "secret=1"}},
            },
        })
        d.handle_event({"method": "Network.loadingFinished", "params": {"requestId": "R1", "encodedDataLength": 123}})
        d.handle_event({
            "method": "Network.requestWillBeSent",
            "params": {"requestId": "R2", "type": "Document", "request": {"method": "GET", "url": "https://example.com/"}},
        })
        d.handle_event({"method": "Network.loadingFailed", "params": {"requestId": "R2", "errorText": "net::ERR_ABORTED"}})

        raw_file = hb._net_path().read_text()
        self.assertNotIn("TOP_SECRET", raw_file)
        self.assertNotIn("hunter2", raw_file)
        self.assertNotIn("Set-Cookie", raw_file)

        lst = self._run(["net", "list", "--type", "fetch", "--filter", "login"])
        self.assertEqual(lst["count"], 1)
        self.assertEqual(lst["total"], 2)
        self.assertEqual(lst["entries"][0]["status"], 200)
        self.assertEqual(lst["entries"][0]["encodedDataLength"], 123)
        self.assertNotIn("headers", lst["entries"][0])

        # Body disabled by default
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", ["hb.py", "net", "body", "R1"]), contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                hb.main()
        self.assertEqual(cm.exception.code, 1)

        # Enable net bodies on and test truncation + missing body error
        b_on = self._run(["net", "bodies", "on"])
        self.assertTrue(b_on["bodies"])

        def body_handler(ws_obj, method, params, msg):
            if method == "Network.getResponseBody":
                if params["requestId"] == "R1":
                    return {"body": "X" * 9000, "base64Encoded": False}
                return {"__error__": {"code": -32000, "message": "No data found for resource with given identifier"}}
            return {}

        b_ok = self._run(["net", "body", "R1"], body_handler)
        self.assertTrue(b_ok["ok"])
        self.assertTrue(b_ok["truncated"])
        self.assertEqual(len(b_ok["body"]), 8000)

        buf2 = io.StringIO()
        with mock.patch.object(hb, "pages", return_value=self.tabs), mock.patch.object(
            hb, "ws_connect", side_effect=lambda t: ScriptedWS(t["webSocketDebuggerUrl"], body_handler)
        ), mock.patch.object(sys, "argv", ["hb.py", "net", "body", "R404"]), contextlib.redirect_stdout(buf2):
            with self.assertRaises(SystemExit) as cm2:
                hb.main()
        self.assertEqual(cm2.exception.code, 1)
        err_body = json.loads(buf2.getvalue().strip())
        self.assertFalse(err_body["ok"])
        self.assertIn("No data found", err_body["error"])

        clr = self._run(["net", "clear"])
        self.assertTrue(clr["cleared"])
        self.assertEqual(self._run(["net", "list"])["total"], 0)

    def test_console_ring_trimming_and_events(self):
        ws = ScriptedWS("ws://t/0", lambda *a: {})
        d = hb.CollectorDaemon(ws, target_id="T0", ws_url="ws://t/0")
        d.handle_ipc({"cmd": "configure", "console": True})
        for i in range(520):
            d.handle_event({
                "method": "Runtime.consoleAPICalled",
                "params": {"type": "log", "args": [{"type": "string", "value": f"msg-{i}"}], "stackTrace": {"callFrames": []}},
            })
        d.handle_event({
            "method": "Runtime.exceptionThrown",
            "params": {"exceptionDetails": {"text": "Uncaught", "exception": {"description": "ReferenceError: x"}, "url": "app.js", "lineNumber": 9}},
        })

        lines = hb._console_path().read_text().splitlines()
        self.assertLessEqual(len(lines), hb._RING_CAP)

        out = self._run(["console", "--limit", "3"])
        self.assertEqual(out["count"], 3)
        self.assertEqual(out["entries"][-1]["kind"], "exception")
        self.assertIn("ReferenceError", out["entries"][-1]["text"])

        out_clr = self._run(["console", "--clear"])
        self.assertTrue(out_clr["cleared"])
        self.assertEqual(self._run(["console"])["total"], 0)

    def test_record_append_and_replay_dry_run_and_exec(self):
        st = self._run(["record", "start", "demo"])
        self.assertEqual(st["recording"], "demo")

        def eval_snap(ws, method, params, msg):
            if method == "Runtime.evaluate" and "const MAX = 300" in params["expression"]:
                return {"result": {"value": json.dumps(make_canned_snap())}}
            if method == "Runtime.evaluate":
                return {"result": {"value": "complete"}}
            return {}

        clock = FakeClock()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            self._run(["navigate", "https://example.com/page"], eval_snap)
            self._run(["snapshot"], eval_snap)

        sp = self._run(["record", "stop", "demo"])
        self.assertEqual(sp["stopped"], "demo")
        self.assertEqual(sp["steps"], 2)

        rec_lines = hb._read_jsonl(hb._records_dir() / "demo.jsonl")
        self.assertEqual(rec_lines[0]["argv"], ["navigate", "https://example.com/page"])
        self.assertEqual(rec_lines[0]["summary"]["title"], "Canned Title")
        self.assertIn("ms", rec_lines[0])

        lst = self._run(["record", "list"])
        self.assertEqual(lst["count"], 1)
        self.assertEqual(lst["records"][0]["name"], "demo")

        plan = self._run(["record", "replay", "demo", "--dry-run"])
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["steps"], 2)
        self.assertEqual(plan["plan"][1]["argv"], ["snapshot"])

        fake_proc = mock.MagicMock(returncode=0, stdout='{"title":"Canned Title","url":"https://example.com/page"}\n', stderr="")
        with mock.patch.object(hb.subprocess, "run", return_value=fake_proc) as mrun:
            rep = self._run(["record", "replay", "demo"])
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["executed"], 2)
        self.assertEqual(mrun.call_count, 2)

    def test_trace_start_and_stop(self):
        st = self._run(["trace", "start", "--categories", "devtools.timeline,v8"])
        self.assertTrue(st["tracing"])
        tr_start = next(m for m in self.ws_instances[-1].sent if m["method"] == "Tracing.start")
        self.assertEqual(tr_start["params"]["categories"], "devtools.timeline,v8")

        def trace_stop_handler(ws, method, params, msg):
            if method == "Tracing.end":
                ws.push_event("Tracing.dataCollected", {"value": [{"name": "RunTask", "ph": "X", "ts": 100}]})
                ws.push_event("Tracing.tracingComplete", {})
                return {}
            return {}

        out_file = self.state_dir / "my-trace.json"
        sp = self._run(["trace", "stop", "--out", str(out_file)], trace_stop_handler)
        self.assertTrue(sp["ok"])
        self.assertEqual(sp["events"], 1)
        saved = json.loads(out_file.read_text())
        self.assertEqual(len(saved["traceEvents"]), 1)

    def test_links_images_meta_from_canned_snapshot_and_attr(self):
        hb.SNAP.write_text(json.dumps(make_canned_snap()))

        all_links = self._run(["links"])
        # Deduplicated /docs and https://example.com/docs -> 2 links total
        self.assertEqual(all_links["count"], 2)
        self.assertEqual(all_links["links"][0]["href"], "https://example.com/docs")

        same_links = self._run(["links", "--same-host"])
        self.assertEqual(same_links["count"], 1)
        self.assertEqual(same_links["links"][0]["href"], "https://example.com/docs")

        imgs = self._run(["images"])
        self.assertEqual(imgs["count"], 2)
        self.assertEqual(imgs["images"][0]["src"], "https://example.com/hero.png")

        meta = self._run(["meta"])
        self.assertEqual(meta["title"], "Canned Title")
        self.assertEqual(meta["description"], "Canned description")
        self.assertEqual(meta["og"]["og:title"], "OG Title")

        def attr_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                return {"result": {"value": {"found": True, "present": True, "value": "https://example.com/docs"}}}
            return {}

        attr_out = self._run(["attr", "e1", "href"], attr_handler)
        self.assertTrue(attr_out["present"])
        self.assertEqual(attr_out["value"], "https://example.com/docs")

    def test_robustness_screenshot_full_navigate_settle_and_click_covered_by(self):
        shot_path = self.state_dir / "full.png"

        def shot_handler(ws, method, params, msg):
            if method == "Page.captureScreenshot":
                return {"data": base64.b64encode(b"PNGDATA").decode()}
            return {}

        out_shot = self._run(["screenshot", "--full", "--out", str(shot_path)], shot_handler, raw_output=True)
        self.assertEqual(out_shot, str(shot_path))
        cap_call = next(m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Page.captureScreenshot")
        self.assertTrue(cap_call["captureBeyondViewport"])

        # navigate --settle waits for netidle 2000ms
        clock = FakeClock()

        def settle_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(make_canned_snap())}}
                return {"result": {"value": "complete"}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            nav_out = self._run(["navigate", "https://example.com/page", "--settle"], settle_handler)
        self.assertTrue(nav_out["settled"])
        self.assertTrue(any(m["method"] == "Network.enable" for m in self.ws_instances[-1].sent))

        # click covered_by detection
        hb.SNAP.write_text(json.dumps(make_canned_snap()))

        def covered_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(make_canned_snap())}}
                if "document.elementFromPoint" in expr:
                    return {"result": {"value": {"tag": "div", "id": "cookie-banner"}}}
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 50, "y": 50}}}
                return {"result": {"value": "complete"}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            clk_out = self._run(["click", "e1"], covered_handler)
        self.assertEqual(clk_out["covered_by"], "div")
        self.assertEqual(clk_out["covered_by_id"], "cookie-banner")


if __name__ == "__main__":
    unittest.main()
