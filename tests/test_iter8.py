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
        self.now = 5000.0
        self.sleeps = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.now += dt


def make_snap(url="https://example.com/login", title="Login Page", elements=None, text="Login Page Body"):
    if elements is None:
        elements = [
            {
                "ref": "e1",
                "role": "input[text]",
                "name": "Username",
                "tag": "input",
                "id": "username",
                "name_attr": "username",
                "href": "",
                "type": "text",
                "placeholder": "",
                "label": "Username",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 100,
                "y": 100,
                "w": 180,
                "h": 28,
            },
            {
                "ref": "e2",
                "role": "input[password]",
                "name": "Password",
                "tag": "input",
                "id": "password",
                "name_attr": "password",
                "href": "",
                "type": "password",
                "placeholder": "",
                "label": "Password",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 100,
                "y": 140,
                "w": 180,
                "h": 28,
            },
            {
                "ref": "e3",
                "role": "button",
                "name": "Login",
                "tag": "button",
                "id": "login-btn",
                "name_attr": "",
                "href": "",
                "type": "submit",
                "placeholder": "",
                "label": "",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 100,
                "y": 190,
                "w": 100,
                "h": 30,
            },
        ]
    return {
        "title": title,
        "url": url,
        "h1": title,
        "count": len(elements),
        "truncated": False,
        "elements": elements,
        "text": text,
        "ts": 1700000000,
    }


class Iter8Tests(unittest.TestCase):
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
                "title": "Login Page",
                "url": "https://example.com/login",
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

    def test_fuzzy_resolution_tiers_case_punct_accent_and_resolved_meta(self):
        elements = [
            {"ref": "e1", "role": "button", "name": "Login", "tag": "button", "type": "submit", "visible": True, "x": 10, "y": 10},
            {"ref": "e2", "role": "link", "name": "Iniciar sesión!", "tag": "a", "type": "", "visible": True, "x": 20, "y": 20},
            {"ref": "e3", "role": "button", "name": "Sign-Up Now", "tag": "button", "type": "button", "visible": True, "x": 30, "y": 30},
            {"ref": "e4", "role": "input[text]", "name": "Username", "tag": "input", "type": "text", "visible": True, "x": 40, "y": 40},
        ]
        snap = make_snap(elements=elements)

        # Exact match
        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@Login", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e1")
        self.assertEqual(info, {"arg": "@Login", "meta": "exact", "ref": "e1", "name": "Login"})

        # Case-insensitive exact match
        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@UserName", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e4")
        self.assertEqual(info["meta"], "ci")

        # Substring match
        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@sign-up", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e3")
        self.assertEqual(info["meta"], "substring")

        # Normalized fuzzy match: accents + punctuation + spaces stripped
        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@IniciarSesión", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e2")
        self.assertEqual(info["meta"], "fuzzy")

        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@Iniciar sesion", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e2")
        self.assertEqual(info["meta"], "fuzzy")

        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@SignUpNow", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e3")
        self.assertEqual(info["meta"], "fuzzy")

        # End-to-end in batch: summary carries resolved metadata
        hb._write_json(hb._snap_path(), snap)
        clock = FakeClock()

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "HTMLInputElement" in expr:
                    return {"result": {"value": {"value": "alice", "length": 5}}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 10, "y": 10}}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "fill", "args": ["@UserName", "alice"]},
                {"cmd": "click", "args": ["@SignUpNow#button"]},
            ])], handler=handler)

        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"][0]["summary"]["resolved"], {
            "arg": "@UserName", "meta": "ci", "ref": "e4", "name": "Username",
        })
        self.assertEqual(res["steps"][1]["summary"]["resolved"], {
            "arg": "@SignUpNow#button", "meta": "fuzzy", "ref": "e3", "name": "Sign-Up Now",
        })

    def test_role_relaxed_resolution_unique_vs_ambiguous(self):
        elements = [
            {"ref": "e1", "role": "button", "name": "Checkout", "tag": "button", "type": "submit", "visible": True, "x": 10, "y": 10},
            {"ref": "e2", "role": "link", "name": "Duplicate", "tag": "a", "type": "", "visible": True, "x": 20, "y": 20},
            {"ref": "e3", "role": "button", "name": "Duplicate", "tag": "button", "type": "button", "visible": True, "x": 30, "y": 30},
        ]
        snap = make_snap(elements=elements)

        # Role mismatch (#link instead of #button) with unique top-tier unfiltered match -> fuzzy-role-relaxed
        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@Checkout#link", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e1")
        self.assertEqual(info["meta"], "fuzzy-role-relaxed")

        # Exact top-tier unfiltered match beats secondary substring match during role relaxation
        snap_with_sub = make_snap(elements=[
            {"ref": "e1", "role": "h2", "name": "Checkout Page", "tag": "h2", "visible": True, "x": 10, "y": 10},
            {"ref": "e2", "role": "button", "name": "Checkout", "tag": "button", "type": "submit", "visible": True, "x": 20, "y": 20},
        ])
        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@Checkout#link", snap_with_sub)
        self.assertTrue(ok)
        self.assertEqual(ref, "e2")
        self.assertEqual(info["meta"], "fuzzy-role-relaxed")

        # Role mismatch (#checkbox) when unfiltered matches 2 elements -> NOT unique, fails with suggestions
        ok, ref, err, info = hb._resolve_symbolic_ref_detail("@Duplicate#checkbox", snap)
        self.assertFalse(ok)
        self.assertIsNone(ref)
        self.assertIsNone(info)
        self.assertTrue(len(err["suggestions"]) >= 1)
        self.assertEqual(err["suggestions"][0]["name"], "Duplicate")

    def test_suggestions_top3_sorted_on_failure(self):
        elements = [
            {"ref": "e1", "role": "input[text]", "name": "Username", "tag": "input", "type": "text", "visible": True, "x": 10, "y": 10},
            {"ref": "e2", "role": "input[text]", "name": "User Email", "tag": "input", "type": "text", "visible": True, "x": 20, "y": 20},
            {"ref": "e3", "role": "input[password]", "name": "Password", "tag": "input", "type": "password", "visible": True, "x": 30, "y": 30},
            {"ref": "e4", "role": "button", "name": "Login", "tag": "button", "type": "submit", "visible": True, "x": 40, "y": 40},
        ]
        snap = make_snap(elements=elements)
        hb._write_json(hb._snap_path(), snap)

        res = self._run(["batch", "--steps", json.dumps([
            {"cmd": "fill", "args": ["@Usrename", "tomsmith"]},
        ])], expect_exit=1)

        self.assertFalse(res["ok"])
        self.assertEqual(res["failed_step"], 1)
        sugg = res["steps"][0]["summary"]["suggestions"]
        self.assertEqual(len(sugg), 3)
        self.assertEqual(sugg[0]["name"], "Username")
        self.assertEqual(sugg[0]["role"], "input[text]")
        self.assertGreaterEqual(sugg[0]["score"], 0.85)
        scores = [s["score"] for s in sugg]
        self.assertEqual(scores, sorted(scores, reverse=True))

    def test_heal_unique_retry_and_ambiguous_or_non_ref_no_retry(self):
        # 1. Unique candidate with score >= 0.72 and margin >= 0.08 -> --heal retries once and succeeds
        snap = make_snap()
        hb._write_json(hb._snap_path(), snap)
        clock = FakeClock()
        fill_calls = []

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "HTMLInputElement" in expr:
                    fill_calls.append(expr)
                    return {"result": {"value": {"value": "tomsmith", "length": 8}}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 100, "y": 190}}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            healed = self._run(["batch", "--heal", "--steps", json.dumps([
                {"cmd": "fill", "args": ["@Usrename", "tomsmith"]},
                {"cmd": "click", "args": ["@Login#button"]},
            ])], handler=handler)

        self.assertTrue(healed["ok"])
        self.assertEqual(len(fill_calls), 1)
        hmeta = healed["steps"][0]["summary"]["healed"]
        self.assertEqual(hmeta["from"], "@Usrename")
        self.assertEqual(hmeta["to_ref"], "e1")
        self.assertGreaterEqual(hmeta["score"], 0.72)

        # 2. Ambiguous candidates (3 identical "View profile" links) -> --heal does NOT guess, fails with suggestions
        amb_elements = [
            {"ref": "e1", "role": "link", "name": "View profile", "tag": "a", "visible": False, "x": 0, "y": 0},
            {"ref": "e2", "role": "link", "name": "View profile", "tag": "a", "visible": False, "x": 0, "y": 0},
            {"ref": "e3", "role": "link", "name": "View profile", "tag": "a", "visible": False, "x": 0, "y": 0},
            {"ref": "e4", "role": "link", "name": "Home", "tag": "a", "visible": True, "x": 10, "y": 10},
        ]
        hb._write_json(hb._snap_path(), make_snap(elements=amb_elements))
        amb_res = self._run(["batch", "--heal", "--steps", json.dumps([
            {"cmd": "click", "args": ["@ViewProflie"]},
        ])], expect_exit=1)
        self.assertFalse(amb_res["ok"])
        self.assertEqual(amb_res["failed_step"], 1)
        self.assertNotIn("healed", amb_res["steps"][0]["summary"])
        self.assertEqual(amb_res["steps"][0]["summary"]["suggestions"][0]["name"], "View profile")

        # 3. Close runner-up within margin < 0.08 -> --heal does NOT guess
        close_elements = [
            {"ref": "e1", "role": "button", "name": "Submit Item A", "tag": "button", "visible": True, "x": 10, "y": 10},
            {"ref": "e2", "role": "button", "name": "Submit Item B", "tag": "button", "visible": True, "x": 20, "y": 20},
        ]
        hb._write_json(hb._snap_path(), make_snap(elements=close_elements))
        close_res = self._run(["batch", "--heal", "--steps", json.dumps([
            {"cmd": "click", "args": ["@Submit Itm"]},
        ])], expect_exit=1)
        self.assertFalse(close_res["ok"])
        self.assertNotIn("healed", close_res["steps"][0]["summary"])

        # 4. --heal never retries non-ref failures (e.g. assert failure, timeout, literal ref error)
        hb._write_json(hb._snap_path(), snap)
        non_ref = self._run(["batch", "--heal", "--steps", json.dumps([
            {"cmd": "find", "args": ["Username"], "assert_text": "NOT_IN_SUMMARY"},
        ])], expect_exit=1)
        self.assertFalse(non_ref["ok"])
        self.assertTrue(non_ref["reason"].startswith("assert failed:"))
        self.assertNotIn("healed", non_ref["steps"][0]["summary"])

    def test_page_text_and_title_asserts_vs_summary_assert_text(self):
        clock = FakeClock()
        snap = make_snap(url="https://example.com/", title="Example Domain", elements=[], text="Example Domain")
        nav_urls = []
        live_state = {"text": "Example Domain\nThis domain is for use in documentation examples.", "title": "Example Domain"}

        def handler(ws, method, params, msg):
            if method == "Page.navigate":
                nav_urls.append(params.get("url"))
                return {}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "document.body.innerText" in expr:
                    return {"result": {"value": live_state["text"]}}
                if "document.title" in expr:
                    return {"result": {"value": live_state["title"]}}
            return {}

        # Passing assert_page_contains, assert_page_not_contains, and assert_title_contains
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            ok_res = self._run(["batch", "--steps", json.dumps([
                {
                    "cmd": "navigate",
                    "args": ["https://example.com/"],
                    "assert_page_contains": "documentation examples",
                    "assert_page_not_contains": "404 Not Found",
                    "assert_title_contains": "Example",
                },
            ])], handler=handler)
        self.assertTrue(ok_res["ok"])

        # Existing summary-based assert_text still only checks summary (snapshot has no body text field in summary),
        # while assert_page_contains checks live CDP document.body.innerText.
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            sum_fail = self._run(["batch", "--steps", json.dumps([
                {"cmd": "snapshot", "assert_text": "documentation examples"},
            ])], handler=handler, expect_exit=1)
        self.assertFalse(sum_fail["ok"])
        self.assertEqual(sum_fail["reason"], "assert failed: text 'documentation examples' not found in summary")

        # Failing assert_page_contains truncates needle to 80 chars and stops before step 2
        long_needle = "X" * 100
        nav_urls.clear()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            fail_res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "navigate", "args": ["https://example.com/"], "assert_page_contains": long_needle},
                {"cmd": "navigate", "args": ["https://example.com/never"]},
            ])], handler=handler, expect_exit=1)
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["failed_step"], 1)
        self.assertEqual(fail_res["reason"], f"assert failed: page does not contain '{'X' * 77}...'")
        self.assertEqual(nav_urls, ["https://example.com/"])

        # Failing assert_page_not_contains and assert_title_contains
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            nc_res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "snapshot", "assert_page_not_contains": "Example Domain"},
            ])], handler=handler, expect_exit=1)
        self.assertEqual(nc_res["reason"], "assert failed: page contains 'Example Domain'")

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            tl_res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "snapshot", "assert_title_contains": "Wrong Title"},
            ])], handler=handler, expect_exit=1)
        self.assertEqual(tl_res["reason"], "assert failed: title 'Example Domain' does not contain 'Wrong Title'")


if __name__ == "__main__":
    unittest.main()
