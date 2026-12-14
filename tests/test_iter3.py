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


def make_snap(title="Test Page", url="https://example.com", text="Ready body", els=None):
    if els is None:
        els = [
            {
                "ref": "e1",
                "role": "input[text]",
                "name": "Username",
                "tag": "input",
                "id": "username",
                "name_attr": "username",
                "href": "",
                "type": "text",
                "placeholder": "User",
                "label": "Username",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 100,
                "y": 150,
                "w": 200,
                "h": 30,
            }
        ]
    return json.dumps(
        {
            "title": title,
            "url": url,
            "h1": "Heading",
            "count": len(els),
            "truncated": False,
            "elements": els,
            "text": text,
        }
    )


class ScriptedWS:
    """Fake websocket supporting CDP methods, scripted events, and non-blocking drain."""

    def __init__(self, target_url, handler):
        self.target_url = target_url
        self.handler = handler
        self.sent = []
        self._queue = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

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
        self.now = 1000.0
        self.sleeps = []

    def time(self):
        return self.now

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.now += dt


class Iter3Tests(unittest.TestCase):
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
                "url": "https://example.com/form",
                "webSocketDebuggerUrl": "ws://t/0",
            }
        ]
        self.ws_instances = []

    def tearDown(self):
        hb.STATE = self.orig_state
        hb.SNAP = self.orig_snap
        hb.ACTIVE = self.orig_active
        self.tmp.cleanup()

    def _run(self, argv, handler, raw_output=False):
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

    def test_fill_event_sequence_and_snapshot(self):
        hb.SNAP.write_text(make_snap())
        evals = []

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params["expression"]
                evals.append(expr)
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap()}}
                if "getOwnPropertyDescriptor" in expr:
                    return {"result": {"value": {"value": "alice", "length": 5}}}
                return {"result": {"value": "complete"}}
            return {}

        clock = FakeClock()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            out = self._run(["fill", "e1", "alice"], handler)

        self.assertEqual(out["filled"], "e1")
        self.assertEqual(out["value"], "alice")
        fill_expr = next(e for e in evals if "getOwnPropertyDescriptor" in e)
        self.assertIn("e.focus()", fill_expr)
        self.assertIn("new Event('input'", fill_expr)
        self.assertIn("new Event('change'", fill_expr)

    def test_check_and_uncheck_state_verification(self):
        cb_el = json.loads(make_snap())["elements"][0]
        cb_el.update({"ref": "e1", "role": "input[checkbox]", "type": "checkbox", "checked": False})
        hb.SNAP.write_text(make_snap(els=[cb_el]))

        state = {"checked": True, "clicks": 0}

        def handler(ws, method, params, msg):
            if method == "Input.dispatchMouseEvent":
                if params.get("type") == "mouseReleased":
                    state["clicks"] += 1
                    state["checked"] = not state["checked"]
                return {}
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap(els=[{**cb_el, "checked": state["checked"]}])}}
                if "return {checked: e.checked}" in expr:
                    return {"result": {"value": {"checked": state["checked"]}}}
                if "return e.checked" in expr:
                    return {"result": {"value": state["checked"]}}
                return {"result": {"value": None}}
            return {}

        clock = FakeClock()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            # Already checked -> should NOT click
            out_noop = self._run(["check", "e1"], handler)
            self.assertTrue(out_noop["ok"])
            self.assertFalse(out_noop["changed"])
            self.assertTrue(out_noop["checked"])
            self.assertEqual(state["clicks"], 0)

            # Uncheck -> clicks once and verifies False
            out_un = self._run(["uncheck", "e1"], handler)
            self.assertTrue(out_un["ok"])
            self.assertTrue(out_un["changed"])
            self.assertFalse(out_un["checked"])
            self.assertEqual(state["clicks"], 1)

        # Failed verification exits 1
        def fail_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap(els=[cb_el])}}
                if "return {checked: e.checked}" in expr:
                    return {"result": {"value": {"checked": False}}}
                if "return e.checked" in expr:
                    return {"result": {"value": False}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            with self.assertRaises(SystemExit) as cm:
                self._run(["check", "e1"], fail_handler)
            self.assertEqual(cm.exception.code, 1)

    def test_options_and_choose_resolution(self):
        sel_el = json.loads(make_snap())["elements"][0]
        sel_el.update({"ref": "e1", "tag": "select", "role": "select", "id": "dropdown", "name_attr": "dd"})
        hb.SNAP.write_text(make_snap(els=[sel_el]))

        choose_exprs = []

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap(els=[sel_el])}}
                if "o.value, text:" in expr:
                    return {
                        "result": {
                            "value": [
                                {"value": "", "text": "Please select", "selected": True},
                                {"value": "1", "text": "Option 1", "selected": False},
                                {"value": "2", "text": "Option 2", "selected": False},
                            ]
                        }
                    }
                if "opts.findIndex" in expr:
                    choose_exprs.append(expr)
                    return {"result": {"value": {"ok": True, "index": 2, "value": "2", "text": "Option 2"}}}
                return {"result": {"value": "complete"}}
            return {}

        clock = FakeClock()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            opts_out = self._run(["options", "e1"], handler)
            self.assertEqual(opts_out["count"], 3)
            self.assertEqual(opts_out["options"][2], {"value": "2", "text": "Option 2", "selected": False})

            ch_out = self._run(["choose", "e1", "Option 2"], handler)
            self.assertTrue(ch_out["ok"])
            self.assertEqual(ch_out["value"], "2")
            self.assertEqual(ch_out["text"], "Option 2")
            self.assertIn("o.value === target", choose_exprs[0])
            self.assertIn("trim() === target", choose_exprs[0])
            self.assertIn("parseInt(target, 10)", choose_exprs[0])
            self.assertIn("new Event('change'", choose_exprs[0])

    def test_press_hover_scroll_drag_event_shapes(self):
        els = [
            {
                "ref": "e1", "role": "input[text]", "name": "A", "tag": "input", "id": "a", "name_attr": "",
                "href": "", "type": "text", "placeholder": "", "label": "", "disabled": False, "checked": None,
                "selected": None, "readonly": False, "value": "", "visible": True, "x": 100, "y": 100, "w": 50, "h": 20,
            },
            {
                "ref": "e2", "role": "button", "name": "B", "tag": "button", "id": "b", "name_attr": "",
                "href": "", "type": "button", "placeholder": "", "label": "", "disabled": False, "checked": None,
                "selected": None, "readonly": False, "value": "", "visible": True, "x": 300, "y": 200, "w": 50, "h": 20,
            },
        ]
        hb.SNAP.write_text(make_snap(els=els))

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap(els=els)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "scrollHeight" in expr and "innerHeight" in expr:
                    return {"result": {"value": {"scrollX": 0, "scrollY": 420, "scrollHeight": 2000, "innerWidth": 1440, "innerHeight": 900}}}
                return {"result": {"value": True}}
            return {}

        clock = FakeClock()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            out_press = self._run(["press", "e1", "Enter", "--mod", "ctrl,shift"], handler)
            self.assertEqual(out_press["pressed"], "Enter")
            self.assertEqual(out_press["mod"], ["ctrl", "shift"])
            k_events = [m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Input.dispatchKeyEvent"]
            self.assertEqual(k_events[0]["type"], "keyDown")
            self.assertEqual(k_events[0]["windowsVirtualKeyCode"], 13)
            self.assertEqual(k_events[0]["modifiers"], 10)  # ctrl(2) + shift(8)
            self.assertEqual(k_events[1]["type"], "keyUp")

            out_pk = self._run(["presskey", "Escape"], handler)
            self.assertEqual(out_pk["pressed"], "Escape")
            k_esc = [m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Input.dispatchKeyEvent"]
            self.assertEqual(k_esc[0]["windowsVirtualKeyCode"], 27)

            out_hov = self._run(["hover", "e2"], handler)
            self.assertEqual(out_hov["hovered"], "e2")
            m_hov = [m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Input.dispatchMouseEvent"]
            self.assertEqual(m_hov[0]["type"], "mouseMoved")

            out_scr = self._run(["scroll", "bottom"], handler)
            self.assertEqual(out_scr["scrollY"], 420)
            self.assertEqual(out_scr["in_view_refs"], ["e1", "e2"])

            out_drag = self._run(["drag", "e1", "e2"], handler)
            self.assertEqual(out_drag["dragged"], ["e1", "e2"])
            m_drag = [m["params"] for m in self.ws_instances[-1].sent if m["method"] == "Input.dispatchMouseEvent"]
            types = [p["type"] for p in m_drag]
            self.assertEqual(types[0], "mouseMoved")
            self.assertEqual(types[1], "mousePressed")
            self.assertEqual(types[-1], "mouseReleased")
            self.assertGreater(types.count("mouseMoved"), 3)

    def test_frames_list_and_switch_uses_context_id(self):
        tree = {
            "frame": {"id": "F_TOP", "name": "", "url": "https://example.com/parent"},
            "childFrames": [
                {"frame": {"id": "F_SUB", "parentId": "F_TOP", "name": "editor", "url": "https://example.com/iframe-inner"}, "childFrames": []}
            ],
        }

        def handler(ws, method, params, msg):
            if method == "Runtime.enable":
                ws.push_event("Runtime.executionContextCreated", {"context": {"id": 10, "auxData": {"frameId": "F_TOP", "isDefault": True}}})
                ws.push_event("Runtime.executionContextCreated", {"context": {"id": 22, "auxData": {"frameId": "F_SUB", "isDefault": True}}})
                return {}
            if method == "Page.getFrameTree":
                return {"frameTree": tree}
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap(url="https://example.com/iframe-inner")}}
                return {"result": {"value": "complete"}}
            return {}

        flist = self._run(["frames"], handler)
        self.assertEqual(flist["count"], 2)
        self.assertEqual(flist["frames"][1]["id"], "F_SUB")

        sw = self._run(["frame", "iframe-inner"], handler)
        self.assertEqual(sw["in_frame"], "https://example.com/iframe-inner")
        self.assertEqual(hb.load_frame()["frameId"], "F_SUB")

        snap = self._run(["snapshot"], handler)
        self.assertEqual(snap["in_frame"], "https://example.com/iframe-inner")
        eval_msgs = [m for m in self.ws_instances[-1].sent if m["method"] == "Runtime.evaluate" and "const MAX = 300" in m["params"]["expression"]]
        self.assertEqual(eval_msgs[0]["params"].get("contextId"), 22)

        top_out = self._run(["frame", "top"], handler)
        self.assertEqual(top_out["frame"], "top")
        self.assertEqual(hb.load_frame(), {})

    def test_dialog_policy_and_manual_dialog(self):
        cfg = self._run(["config", "dialog", "accept"], lambda w, m, p, g: {})
        self.assertEqual(cfg["dialog"], "accept")
        hb.SNAP.write_text(make_snap())

        def handler_accept(ws, method, params, msg):
            if method == "Input.dispatchMouseEvent" and params.get("type") == "mouseReleased":
                ws.push_event("Page.javascriptDialogOpening", {"type": "alert", "message": "Boom", "url": "https://example.com", "defaultPrompt": ""})
                return {}
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap()}}
                return {"result": {"value": "complete"}}
            return {}

        clock = FakeClock()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            out = self._run(["click", "e1"], handler_accept)
        self.assertEqual(out["dialogs"][0]["action"], "accept")
        self.assertTrue(out["dialogs"][0]["handled"])
        handled_calls = [m for m in self.ws_instances[-1].sent if m["method"] == "Page.handleJavaScriptDialog"]
        self.assertEqual(handled_calls[0]["params"], {"accept": True})

        # Ignore policy aborts promptly without hanging on Runtime.evaluate
        self._run(["config", "dialog", "ignore"], lambda w, m, p, g: {})
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            with self.assertRaises(SystemExit) as cm:
                self._run(["click", "e1"], handler_accept)
            self.assertEqual(cm.exception.code, 2)

        # Manual dialog dismiss with promptText
        out_dlg = self._run(["dialog", "dismiss", "my answer"], lambda w, m, p, g: {})
        self.assertTrue(out_dlg["ok"])
        self.assertEqual(out_dlg["action"], "dismiss")
        dlg_call = next(m for m in self.ws_instances[-1].sent if m["method"] == "Page.handleJavaScriptDialog")
        self.assertEqual(dlg_call["params"], {"accept": False, "promptText": "my answer"})

    def test_upload_cookies_jsfile_reload_back_viewport_and_text_selector(self):
        up_file = self.state_dir / "sample.txt"
        up_file.write_text("hello")
        js_file = self.state_dir / "script.js"
        js_file.write_text("1 + 2")
        file_el = json.loads(make_snap())["elements"][0]
        file_el.update({"ref": "e1", "type": "file", "role": "input[file]"})
        hb.SNAP.write_text(make_snap(els=[file_el]))

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap(els=[file_el])}}
                if expr == "1 + 2":
                    return {"result": {"value": 3}}
                if expr == "location.href":
                    return {"result": {"value": "https://example.com/form"}}
                if "innerText || e.textContent" in expr:
                    return {"result": {"value": "Cell A\tCell B"}}
                if params.get("returnByValue") is False:
                    return {"result": {"objectId": "OBJ_1"}}
                return {"result": {"value": "complete"}}
            if method == "DOM.describeNode":
                return {"node": {"backendNodeId": 77}}
            if method == "Runtime.callFunctionOn":
                return {"result": {"value": {"count": 1, "names": ["sample.txt"]}}}
            if method == "Network.getCookies":
                return {"cookies": [{"name": "sid", "value": "secret-token-value", "domain": "example.com", "path": "/", "expires": -1, "httpOnly": True, "secure": True}]}
            if method == "Network.setCookie":
                return {"success": True}
            if method == "Page.getNavigationHistory":
                return {"currentIndex": 1, "entries": [{"id": 10, "url": "https://a"}, {"id": 20, "url": "https://b"}]}
            return {}

        clock = FakeClock()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            up_out = self._run(["upload", "e1", str(up_file)], handler)
            self.assertEqual(up_out["count"], 1)
            set_files_call = next(m for m in self.ws_instances[-1].sent if m["method"] == "DOM.setFileInputFiles")
            self.assertEqual(set_files_call["params"]["files"], [str(up_file.resolve())])
            self.assertEqual(set_files_call["params"]["backendNodeId"], 77)

            jf_out = self._run(["jsfile", str(js_file)], handler)
            self.assertEqual(jf_out, 3)

            ck_redacted = self._run(["cookies"], handler)
            self.assertNotIn("value", ck_redacted["cookies"][0])
            self.assertEqual(ck_redacted["cookies"][0]["value_length"], len("secret-token-value"))

            ck_shown = self._run(["cookies", "--show-values"], handler)
            self.assertEqual(ck_shown["cookies"][0]["value"], "secret-token-value")

            ck_set = self._run(["cookie-set", "tok", "supersecret", "--secure"], handler)
            self.assertTrue(ck_set["ok"])
            self.assertNotIn("supersecret", json.dumps(ck_set))

            rel_out = self._run(["reload", "--hard"], handler)
            self.assertTrue(rel_out["hard"])
            rel_call = next(m for m in self.ws_instances[-1].sent if m["method"] == "Page.reload")
            self.assertEqual(rel_call["params"], {"ignoreCache": True})

            back_out = self._run(["back"], handler)
            self.assertTrue(back_out["ok"])
            nav_hist = next(m for m in self.ws_instances[-1].sent if m["method"] == "Page.navigateToHistoryEntry")
            self.assertEqual(nav_hist["params"], {"entryId": 10})

            vp_out = self._run(["viewport", "390", "844"], handler)
            self.assertEqual(vp_out["viewport"], {"width": 390, "height": 844, "mobile": False})
            vp_call = next(m for m in self.ws_instances[-1].sent if m["method"] == "Emulation.setDeviceMetricsOverride")
            self.assertEqual(vp_call["params"]["width"], 390)

            vp_clr = self._run(["viewport", "clear"], handler)
            self.assertEqual(vp_clr["viewport"], "default")
            self.assertTrue(any(m["method"] == "Emulation.clearDeviceMetricsOverride" for m in self.ws_instances[-1].sent))

            txt_sel = self._run(["text", "--selector", "#result"], handler, raw_output=True)
            self.assertEqual(txt_sel, "Cell A\tCell B")

            snap_full = self._run(["snapshot", "--full"], handler)
            snap_expr = next(m["params"]["expression"] for m in self.ws_instances[-1].sent if m["method"] == "Runtime.evaluate" and "const MAX = 300" in m["params"]["expression"])
            self.assertIn("const FULL = true;", snap_expr)
            self.assertEqual(snap_full["count"], 1)

    def test_netidle_quiet_logic_with_fake_clock(self):
        clock = FakeClock()
        step = {"n": 0}

        def handler(ws, method, params, msg):
            if method == "Network.enable":
                ws.push_event("Network.requestWillBeSent", {"requestId": "r1"})
                return {}
            if method == "Runtime.evaluate":
                expr = params["expression"]
                if "const MAX = 300" in expr:
                    return {"result": {"value": make_snap()}}
                step["n"] += 1
                if step["n"] == 2:
                    ws.push_event("Network.loadingFinished", {"requestId": "r1"})
                return {"result": {"value": "complete"}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            out = self._run(["wait", "netidle", "--timeout", "5", "--quiet-ms", "300"], handler)

        self.assertTrue(out["ok"])
        self.assertEqual(out["kind"], "netidle")
        # Request r1 stayed inflight for 2 polls, then 300ms quiet window elapsed
        self.assertGreaterEqual(out["waited_ms"], 400)


if __name__ == "__main__":
    unittest.main()
