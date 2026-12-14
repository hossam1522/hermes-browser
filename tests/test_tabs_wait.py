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


def make_snap_payload(title="Test Page", url="https://example.com", text="Ready body", els=None):
    if els is None:
        els = [
            {
                "ref": "e1",
                "role": "button",
                "name": "Submit",
                "tag": "button",
                "href": "",
                "type": "button",
                "placeholder": "",
                "disabled": False,
                "checked": None,
                "value": "",
                "visible": True,
                "x": 100,
                "y": 200,
                "w": 80,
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


class FakeWS:
    """Fake websocket recording CDP JSON-RPC calls without touching real sockets."""

    def __init__(self, target_url, eval_handler):
        self.target_url = target_url
        self.eval_handler = eval_handler
        self.sent = []
        self._queue = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def send(self, raw):
        msg = json.loads(raw)
        self.sent.append(msg)
        mid = msg["id"]
        method = msg["method"]
        params = msg.get("params") or {}
        if method == "Runtime.evaluate":
            val = self.eval_handler(params.get("expression", ""), self.target_url)
            res = {"result": {"value": val}}
        else:
            res = {}
        self._queue.append(json.dumps({"id": mid, "result": res}))

    def recv(self, timeout=30):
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


class TabsAndWaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)
        self.orig_state = hb.STATE
        self.orig_snap = hb.SNAP
        self.orig_active = hb.ACTIVE
        hb.STATE = self.state_dir
        hb.SNAP = self.state_dir / "snapshot.json"
        hb.ACTIVE = self.state_dir / "active.json"
        self.ws_instances = []

    def tearDown(self):
        hb.STATE = self.orig_state
        hb.SNAP = self.orig_snap
        hb.ACTIVE = self.orig_active
        self.tmp.cleanup()

    def _run_cli(self, argv, pages_fn, http_fn=None, eval_handler=None):
        if eval_handler is None:
            eval_handler = self._default_eval
        created = self.ws_instances

        def fake_ws_connect(target):
            ws = FakeWS(target["webSocketDebuggerUrl"], eval_handler)
            created.append(ws)
            return ws

        patches = [
            mock.patch.object(hb, "pages", side_effect=pages_fn),
            mock.patch.object(hb, "ws_connect", side_effect=fake_ws_connect),
            mock.patch.object(sys, "argv", ["hb.py", *argv]),
        ]
        if http_fn is not None:
            patches.append(mock.patch.object(hb, "http_json", side_effect=http_fn))
        buf = io.StringIO()
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(contextlib.redirect_stdout(buf))
            hb.main()
        return json.loads(buf.getvalue().strip())

    def _default_eval(self, expr, target_url):
        if expr == "document.readyState":
            return "complete"
        if expr == "location.href":
            return "https://example.com"
        if "const MAX = 300" in expr:
            return make_snap_payload(url=f"https://example.com/{target_url.rsplit('/', 1)[-1]}")
        return True

    def test_active_tab_resolution_targetid_hit_and_reordered(self):
        tabs = [
            {"id": "T2", "type": "page", "title": "Two", "url": "https://two.test", "webSocketDebuggerUrl": "ws://t/2"},
            {"id": "T1", "type": "page", "title": "One", "url": "https://one.test", "webSocketDebuggerUrl": "ws://t/1"},
        ]
        hb.save_active("T2", 1)
        idx, target = hb.resolve_active(tabs)
        self.assertEqual(idx, 0)
        self.assertEqual(target["id"], "T2")
        self.assertEqual(json.loads(hb.ACTIVE.read_text()), {"targetId": "T2", "index": 0})

    def test_active_tab_vanished_index_fallback_and_first_fallback(self):
        tabs = [
            {"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"},
            {"id": "T1", "type": "page", "title": "One", "url": "https://one.test", "webSocketDebuggerUrl": "ws://t/1"},
        ]
        # Saved targetId vanished, index=1 is valid -> falls back to T1
        hb.save_active("GONE", 1)
        idx, target = hb.resolve_active(tabs)
        self.assertEqual((idx, target["id"]), (1, "T1"))
        self.assertEqual(json.loads(hb.ACTIVE.read_text()), {"targetId": "T1", "index": 1})

        # Saved targetId vanished, index=99 out of range -> falls back to T0 (index 0)
        hb.save_active("GONE", 99)
        idx, target = hb.resolve_active(tabs)
        self.assertEqual((idx, target["id"]), (0, "T0"))
        self.assertEqual(json.loads(hb.ACTIVE.read_text()), {"targetId": "T0", "index": 0})

    def test_tabs_switch_and_navigate_uses_active_tab(self):
        tabs = [
            {"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"},
            {"id": "T1", "type": "page", "title": "One", "url": "https://one.test", "webSocketDebuggerUrl": "ws://t/1"},
        ]
        out_list = self._run_cli(["tabs"], lambda: tabs)
        self.assertEqual(out_list["active"], "T0")
        self.assertTrue(out_list["tabs"][0]["active"])
        self.assertFalse(out_list["tabs"][1]["active"])

        out_switch = self._run_cli(["tab", "1"], lambda: tabs)
        self.assertEqual(out_switch["id"], "T1")
        self.assertEqual(self.ws_instances[-1].target_url, "ws://t/1")
        self.assertEqual(json.loads(hb.ACTIVE.read_text()), {"targetId": "T1", "index": 1})

        out_nav = self._run_cli(["navigate", "https://dest.test"], lambda: tabs)
        ws_nav = self.ws_instances[-1]
        self.assertEqual(ws_nav.target_url, "ws://t/1")
        nav_cmds = [m for m in ws_nav.sent if m["method"] == "Page.navigate"]
        self.assertEqual(nav_cmds[0]["params"]["url"], "https://dest.test")
        self.assertIn("title", out_nav)

    def test_newtab_put_then_get_fallback(self):
        tabs = [
            {"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"},
        ]
        calls = []

        def fake_http(path, data=None, timeout=10, method=None):
            calls.append((method, path))
            if method == "PUT":
                raise RuntimeError("405 Method Not Allowed")
            new_t = {"id": "T_NEW", "type": "page", "title": "New", "url": "https://new.test", "webSocketDebuggerUrl": "ws://t/new"}
            tabs.append(new_t)
            return new_t

        out = self._run_cli(["newtab", "https://new.test"], lambda: list(tabs), http_fn=fake_http)
        self.assertEqual(calls[0][0], "PUT")
        self.assertEqual(calls[1][0], "GET")
        self.assertIn("/json/new?", calls[1][1])
        self.assertEqual(out["id"], "T_NEW")
        self.assertEqual(self.ws_instances[-1].target_url, "ws://t/new")
        self.assertEqual(json.loads(hb.ACTIVE.read_text()), {"targetId": "T_NEW", "index": 1})

    def test_closetab_active_fallback_and_non_json_close(self):
        tabs = [
            {"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"},
            {"id": "T1", "type": "page", "title": "One", "url": "https://one.test", "webSocketDebuggerUrl": "ws://t/1"},
        ]
        hb.save_active("T1", 1)
        closed_paths = []

        def fake_http(path, data=None, timeout=10, method=None):
            closed_paths.append(path)
            tabs[:] = [t for t in tabs if t["id"] != "T1"]
            # Simulate Chromium plain-text "Target is closing" causing JSONDecodeError
            raise json.JSONDecodeError("Expecting value", "Target is closing", 0)

        out = self._run_cli(["closetab"], lambda: list(tabs), http_fn=fake_http)
        self.assertEqual(closed_paths, ["/json/close/T1"])
        self.assertEqual(out["closed"], "T1")
        self.assertEqual(out["active"], "T0")
        self.assertEqual(len(out["tabs"]), 1)
        self.assertTrue(out["tabs"][0]["active"])
        self.assertEqual(json.loads(hb.ACTIVE.read_text()), {"targetId": "T0", "index": 0})

    def test_wait_selector_text_url_load_success_and_timeout(self):
        tabs = [{"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"}]

        for kind, val, extra in [
            ("selector", ".btn", []),
            ("selector", ".hidden", ["--any"]),
            ("text", "Hello", []),
            ("url", "zero.test", []),
            ("load", None, []),
        ]:
            polls = {"n": 0}
            clock = FakeClock()

            def ev(expr, _url, polls=polls, kind=kind):
                if "const MAX = 300" in expr:
                    return make_snap_payload()
                polls["n"] += 1
                if kind == "load" and expr == "document.readyState":
                    return "complete" if polls["n"] >= 2 else "loading"
                return polls["n"] >= 2

            argv = ["wait", kind] + ([val] if val is not None else []) + extra
            with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
                hb.time, "sleep", side_effect=clock.sleep
            ):
                out = self._run_cli(argv, lambda: tabs, eval_handler=ev)
            self.assertTrue(out["ok"])
            self.assertEqual(out["waited_ms"], 250)
            self.assertEqual(clock.sleeps, [0.25])

        # Verify --any skips visibility check in querySelector expression
        seen_exprs = []

        def ev_any(expr, _url):
            seen_exprs.append(expr)
            if "const MAX = 300" in expr:
                return make_snap_payload()
            return True

        self._run_cli(["wait", "selector", ".hid", "--any"], lambda: tabs, eval_handler=ev_any)
        self.assertTrue(any('document.querySelector(".hid")' in e and "getComputedStyle" not in e for e in seen_exprs))

        # Timeout test -> prints ok:false to stdout and exits 1
        clock = FakeClock()

        def ev_never(expr, _url):
            if expr == "document.readyState":
                return "loading"
            return False

        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            with self.assertRaises(SystemExit) as cm:
                self._run_cli(["wait", "text", "Missing", "--timeout", "0.5"], lambda: tabs, eval_handler=ev_never)
            self.assertEqual(cm.exception.code, 1)

    def test_wait_timeout_json_output(self):
        tabs = [{"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"}]
        clock = FakeClock()
        buf = io.StringIO()

        def fake_ws_connect(target):
            return FakeWS(target["webSocketDebuggerUrl"], lambda expr, _u: False)

        with mock.patch.object(hb, "pages", return_value=tabs), mock.patch.object(
            hb, "ws_connect", side_effect=fake_ws_connect
        ), mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ), mock.patch.object(
            sys, "argv", ["hb.py", "wait", "url", "/dashboard", "--timeout", "0.5"]
        ), contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                hb.main()
        self.assertEqual(cm.exception.code, 1)
        out = json.loads(buf.getvalue().strip())
        self.assertFalse(out["ok"])
        self.assertEqual(out["waited_ms"], 500)
        self.assertIn("timeout", out["error"])

    def test_click_waits_for_text_before_acting(self):
        tabs = [{"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"}]
        hb.SNAP.write_text(make_snap_payload())
        clock = FakeClock()
        events = []

        def ev(expr, _url):
            if "includes(\"Ready\")" in expr:
                events.append("wait_text")
                return events.count("wait_text") >= 2
            if expr == "document.readyState":
                return "complete"
            if "const MAX = 300" in expr:
                return make_snap_payload()
            return None

        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            out = self._run_cli(["click", "e1", "--wait-text", "Ready"], lambda: tabs, eval_handler=ev)

        self.assertEqual(out["clicked"], "e1")
        ws = self.ws_instances[-1]
        methods = [m["method"] for m in ws.sent]
        first_mouse = methods.index("Input.dispatchMouseEvent")
        # Both wait_text polls happened before the mouse click event
        evals_before_click = [
            m["params"]["expression"] for m in ws.sent[:first_mouse] if m["method"] == "Runtime.evaluate"
        ]
        ready_checks = [e for e in evals_before_click if 'includes("Ready")' in e]
        self.assertEqual(len(ready_checks), 2)

    def test_click_wait_selector_timeout_aborts_before_click(self):
        tabs = [{"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"}]
        hb.SNAP.write_text(make_snap_payload())
        clock = FakeClock()
        buf = io.StringIO()

        def fake_ws_connect(target):
            ws = FakeWS(target["webSocketDebuggerUrl"], lambda expr, _u: False)
            self.ws_instances.append(ws)
            return ws

        with mock.patch.object(hb, "pages", return_value=tabs), mock.patch.object(
            hb, "ws_connect", side_effect=fake_ws_connect
        ), mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ), mock.patch.object(
            sys, "argv", ["hb.py", "click", "e1", "--wait-selector", ".never", "--timeout", "0.25"]
        ), contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                hb.main()
        self.assertEqual(cm.exception.code, 1)
        out = json.loads(buf.getvalue().strip())
        self.assertFalse(out["ok"])
        sent_methods = [m["method"] for m in self.ws_instances[-1].sent]
        self.assertNotIn("Input.dispatchMouseEvent", sent_methods)

    def test_type_and_select_wait_flags(self):
        tabs = [{"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"}]
        hb.SNAP.write_text(make_snap_payload())
        clock = FakeClock()

        with mock.patch.object(hb.time, "time", side_effect=clock.time), mock.patch.object(
            hb.time, "sleep", side_effect=clock.sleep
        ):
            out_type = self._run_cli(["type", "e1", "abc", "--wait-text", "Ready"], lambda: tabs)
            self.assertEqual(out_type["typed_into"], "e1")
            ws_type = self.ws_instances[-1]
            idx_insert = next(i for i, m in enumerate(ws_type.sent) if m["method"] == "Input.insertText")
            self.assertTrue(
                any(
                    m["method"] == "Runtime.evaluate" and 'includes("Ready")' in m["params"]["expression"]
                    for m in ws_type.sent[:idx_insert]
                )
            )

            out_sel = self._run_cli(["select", "e1", "opt", "--wait-selector", ".combo"], lambda: tabs)
            self.assertEqual(out_sel["selected"], "e1")
            ws_sel = self.ws_instances[-1]
            idx_insert_sel = next(i for i, m in enumerate(ws_sel.sent) if m["method"] == "Input.insertText")
            self.assertTrue(
                any(
                    m["method"] == "Runtime.evaluate" and 'querySelector(".combo")' in m["params"]["expression"]
                    for m in ws_sel.sent[:idx_insert_sel]
                )
            )

    def test_closetab_non_active_and_last_tab(self):
        tabs = [
            {"id": "T0", "type": "page", "title": "Zero", "url": "https://zero.test", "webSocketDebuggerUrl": "ws://t/0"},
            {"id": "T1", "type": "page", "title": "One", "url": "https://one.test", "webSocketDebuggerUrl": "ws://t/1"},
        ]
        hb.save_active("T1", 1)

        def fake_http(path, data=None, timeout=10, method=None):
            tid = path.rsplit("/", 1)[-1]
            tabs[:] = [t for t in tabs if t["id"] != tid]
            return {}

        out = self._run_cli(["closetab", "0"], lambda: list(tabs), http_fn=fake_http)
        self.assertEqual(out["closed"], "T0")
        self.assertEqual(out["active"], "T1")
        self.assertEqual(json.loads(hb.ACTIVE.read_text()), {"targetId": "T1", "index": 0})

        out_last = self._run_cli(["closetab"], lambda: list(tabs), http_fn=fake_http)
        self.assertEqual(out_last["closed"], "T1")
        self.assertIsNone(out_last["active"])
        self.assertEqual(out_last["tabs"], [])
        self.assertFalse(hb.ACTIVE.exists())

    def test_create_tab_http_put_then_get_via_urlopen(self):
        seen_methods = []

        class FakeResp:
            def __init__(self, payload):
                self._data = json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._data

        def fake_urlopen(req, timeout=10):
            seen_methods.append(req.get_method())
            if req.get_method() == "PUT":
                raise RuntimeError("PUT unsupported")
            return FakeResp({"id": "T99", "webSocketDebuggerUrl": "ws://t/99"})

        with mock.patch.object(hb.urllib.request, "urlopen", side_effect=fake_urlopen):
            res = hb.create_tab("https://example.org/a?b=1")
        self.assertEqual(seen_methods, ["PUT", "GET"])
        self.assertEqual(res["id"], "T99")


if __name__ == "__main__":
    unittest.main()
