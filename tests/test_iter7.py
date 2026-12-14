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
                "role": "link",
                "name": "Login Help",
                "tag": "a",
                "id": "",
                "name_attr": "",
                "href": "https://example.com/help",
                "type": "",
                "placeholder": "",
                "label": "",
                "disabled": False,
                "checked": None,
                "selected": None,
                "readonly": False,
                "value": "",
                "visible": True,
                "x": 20,
                "y": 20,
                "w": 80,
                "h": 20,
            },
            {
                "ref": "e2",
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
                "ref": "e3",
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
                "ref": "e4",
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


class Iter7Tests(unittest.TestCase):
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

    def _run(self, argv, handler=None, http_handler=None, expect_exit=None, stdin_text=None):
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
        stdin_ctx = mock.patch.object(sys, "stdin", io.StringIO(stdin_text)) if stdin_text is not None else contextlib.nullcontext()
        with stdin_ctx, \
             mock.patch.object(hb, "pages", return_value=self.tabs), \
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

    def _write_record(self, name, entries):
        rdir = hb._records_dir()
        rdir.mkdir(parents=True, exist_ok=True)
        path = rdir / f"{name}.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        return path

    def test_from_record_stepwise_dry_run_and_exec(self):
        # Canned stepwise recording: includes wrapper entries to skip, literal ref without metadata,
        # and refs WITH summary name/role metadata that convert to @symbolic.
        self._write_record("stepwise", [
            {"ts": 1, "argv": ["record", "start", "stepwise"], "summary": {"ok": True}, "ms": 1},
            {"ts": 2, "argv": ["_collector", "--ws", "ws://x"], "summary": {"ok": True}, "ms": 1},
            {"ts": 3, "argv": ["navigate", "https://example.com/login"], "summary": {"ok": True, "title": "Login Page", "url": "https://example.com/login"}, "ms": 10},
            {"ts": 4, "argv": ["snapshot"], "summary": {"ok": True, "count": 4}, "ms": 5},
            {"ts": 5, "argv": ["fill", "e2", "alice"], "summary": {"ok": True, "name": "Username", "role": "input[text]"}, "ms": 5},
            {"ts": 6, "argv": ["fill", "e3", "secret"], "summary": {"ok": True, "name": "Password"}, "ms": 5},
            {"ts": 7, "argv": ["click", "e9"], "summary": {"ok": True}, "ms": 5},  # no metadata -> stays literal e9
        ])

        dry = self._run(["batch", "--from-record", "stepwise", "--dry-run"])
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["count"], 5)
        self.assertEqual(dry["steps"][0], {"n": 1, "cmd": "navigate", "args": ["https://example.com/login"]})
        self.assertEqual(dry["steps"][1], {"n": 2, "cmd": "snapshot", "args": []})
        self.assertEqual(dry["steps"][2], {"n": 3, "cmd": "fill", "args": ["@Username#input", "alice"]})
        self.assertEqual(dry["steps"][3], {"n": 4, "cmd": "fill", "args": ["@Password", "secret"]})
        self.assertEqual(dry["steps"][4], {"n": 5, "cmd": "click", "args": ["e9"]})

        # Executable recording without e9 (uses @Login#button)
        self._write_record("runrec", [
            {"ts": 1, "argv": ["navigate", "https://example.com/login"], "summary": {"ok": True}, "ms": 10},
            {"ts": 2, "argv": ["fill", "e2", "tomsmith"], "summary": {"ok": True, "name": "Username", "role": "input[text]"}, "ms": 5},
            {"ts": 3, "argv": ["click", "e4"], "summary": {"ok": True, "name": "Login", "role": "button"}, "ms": 5},
        ])
        clock = FakeClock()
        nav_snap = make_snap()
        secure_snap = make_snap(url="https://example.com/secure", title="Secure Area", elements=[])
        snap_calls = {"n": 0}

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    snap_calls["n"] += 1
                    # After click (3rd snapshot), land on /secure
                    return {"result": {"value": json.dumps(secure_snap if snap_calls["n"] >= 3 else nav_snap)}}
                if "HTMLInputElement" in expr:
                    return {"result": {"value": {"value": "tomsmith", "length": 8}}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 100, "y": 190}}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            res = self._run(["batch", "--from-record", "runrec"], handler=handler)

        self.assertTrue(res["ok"])
        self.assertEqual(res["url"], "https://example.com/secure")
        self.assertEqual(res["steps"][1]["summary"]["filled"], "e2")
        self.assertEqual(res["steps"][2]["summary"]["clicked"], "e4")

    def test_from_record_batch_entry_fails_loud(self):
        self._write_record("hasbatch", [
            {"ts": 1, "argv": ["navigate", "https://example.com"], "summary": {"ok": True}, "ms": 5},
            {"ts": 2, "argv": ["batch", "plan.json"], "cmd": "batch", "steps": 4, "summary": {"ok": True, "cmd": "batch", "steps": 4}, "ms": 20},
        ])
        out = self._run(["batch", "--from-record", "hasbatch"], expect_exit=1)
        self.assertFalse(out["ok"])
        self.assertEqual(out["cmd"], "batch")
        self.assertEqual(out["reason"], "batch-entry-not-expandable")
        self.assertIn("paso a paso", out["error"])

        # Missing record
        miss = self._run(["batch", "--from-record", "does_not_exist"], expect_exit=1)
        self.assertFalse(miss["ok"])
        self.assertIn("no encontrada", miss["error"])

    def test_symbolic_ref_resolution_exact_substring_visible_role_escape_and_not_found(self):
        # Mix of hidden exact match, visible substring, visible exact, and same name with different roles
        elements = [
            {"ref": "e1", "role": "button", "name": "Login", "tag": "button", "type": "button", "visible": False, "x": 10, "y": 10},
            {"ref": "e2", "role": "link", "name": "Login", "tag": "a", "type": "", "visible": True, "x": 20, "y": 20},
            {"ref": "e3", "role": "button", "name": "Login Now", "tag": "button", "type": "button", "visible": True, "x": 30, "y": 30},
            {"ref": "e4", "role": "button", "name": "Login", "tag": "button", "type": "submit", "visible": True, "x": 40, "y": 40},
            {"ref": "e5", "role": "input[text]", "name": "Username", "tag": "input", "type": "text", "visible": True, "x": 50, "y": 50},
            {"ref": "e6", "role": "link", "name": "Sign Up Free", "tag": "a", "type": "", "visible": True, "x": 60, "y": 60},
        ]
        snap = make_snap(elements=elements)

        # Visible exact beats hidden exact (e1) and visible substring (e3), first visible exact is e2
        ok, ref, err = hb._resolve_symbolic_ref("@Login", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e2")

        # Role hint #button skips e1 (hidden) and e2 (link), prefers exact e4 over substring e3
        ok, ref, err = hb._resolve_symbolic_ref("@Login#button", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e4")

        # Substring + role hint
        ok, ref, err = hb._resolve_symbolic_ref("@sign up#link", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e6")

        # Alias #textbox matches input[text]
        ok, ref, err = hb._resolve_symbolic_ref("@username#textbox", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "e5")

        # @@literal escape returns literal @literal without lookup
        ok, ref, err = hb._resolve_symbolic_ref("@@Login", snap)
        self.assertTrue(ok)
        self.assertEqual(ref, "@Login")
        self.assertIsNone(err)

        # Not found returns candidates list
        ok, ref, err = hb._resolve_symbolic_ref("@NonExistent", snap)
        self.assertFalse(ok)
        self.assertIsNone(ref)
        self.assertEqual(err["error"], "symbolic ref not found: @NonExistent")
        self.assertIn("Login", err["candidates"])
        self.assertIn("Username", err["candidates"])

        # End-to-end inside batch: unresolvable ref fails step with candidates, and @@ escapes in fill/click
        hb._write_json(hb._snap_path(), snap)
        res_nf = self._run(["batch", "--steps", json.dumps([
            {"cmd": "click", "args": ["@MissingButton"]},
        ])], expect_exit=1)
        self.assertFalse(res_nf["ok"])
        self.assertEqual(res_nf["failed_step"], 1)
        self.assertEqual(res_nf["steps"][0]["summary"]["error"], "symbolic ref not found: @MissingButton")
        self.assertIn("Login", res_nf["steps"][0]["summary"]["candidates"])

        # @@ escape in batch: click @@Login passes literal @Login to find_el (fails with literal ref error, not symbolic)
        res_esc = self._run(["batch", "--steps", json.dumps([
            {"cmd": "click", "args": ["@@Login"]},
        ])], expect_exit=1)
        self.assertIn("ref @Login", res_esc["steps"][0]["summary"]["error"])

        # Per-step latest snapshot resolution: step 1 navigates to new page, step 2 uses @NewButton from new snapshot
        clock = FakeClock()
        step2_snap = make_snap(
            url="https://example.com/next",
            title="Next",
            elements=[{"ref": "e9", "role": "button", "name": "Continue", "tag": "button", "type": "button", "visible": True, "x": 10, "y": 10}],
        )
        def per_step_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(step2_snap)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "getBoundingClientRect" in expr:
                    return {"result": {"value": {"x": 10, "y": 10}}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            res_dyn = self._run(["batch", "--steps", json.dumps([
                {"cmd": "navigate", "args": ["https://example.com/next"]},
                {"cmd": "click", "args": ["@Continue#button"]},
            ])], handler=per_step_handler)
        self.assertTrue(res_dyn["ok"])
        self.assertEqual(res_dyn["steps"][1]["summary"]["clicked"], "e9")

    def test_prev_and_indexed_var_substitution(self):
        clock = FakeClock()
        snap = make_snap(url="https://example.com/", title="Example Domain", elements=[
            {"ref": "e1", "role": "input[text]", "name": "Search", "tag": "input", "type": "text", "visible": True, "x": 10, "y": 10},
        ])

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if expr.startswith("({prev_url:"):
                    return {"result": {"value": {"prev_url": "https://example.com/", "first_title": "Example Domain"}}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "navigate", "args": ["https://example.com/"]},
                {"cmd": "js", "args": ["({prev_url: '$prev.url', first_title: '$1.title'})"]},
            ])], handler=handler)

        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"][1]["summary"]["prev_url"], "https://example.com/")
        self.assertEqual(res["steps"][1]["summary"]["first_title"], "Example Domain")

        # Unresolved $prev on step 1 fails cleanly
        bad = self._run(["batch", "--steps", json.dumps([
            {"cmd": "js", "args": ["'$prev.url'"]},
        ])], expect_exit=1)
        self.assertFalse(bad["ok"])
        self.assertIn("$prev.url", bad["steps"][0]["summary"]["error"])

    def test_step_asserts_pass_fail_stop_and_continue_on_error(self):
        clock = FakeClock()
        snap = make_snap(url="https://example.com/secure", title="Secure Area", elements=[])
        calls = []

        def handler(ws, method, params, msg):
            if method == "Page.navigate":
                calls.append(params.get("url"))
                return {}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "document.querySelector" in expr:
                    return {"result": {"value": "You logged into a secure area!"}}
            return {}

        # Passing asserts: assert_url_contains + assert_text + assert_ok:true
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            ok_res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "navigate", "args": ["https://example.com/secure"], "assert_url_contains": "/secure", "assert_ok": True},
                {"cmd": "text", "args": ["--selector", "#flash"], "assert_text": "secure area", "assert_url_contains": "/secure"},
            ])], handler=handler)
        self.assertTrue(ok_res["ok"])
        self.assertNotIn("reason", ok_res)

        # Failing assert_text stops batch before step 3
        calls.clear()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            fail_res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "navigate", "args": ["https://example.com/secure"]},
                {"cmd": "text", "args": ["--selector", "#flash"], "assert_text": "WRONG_FLASH"},
                {"cmd": "navigate", "args": ["https://example.com/should-not-run"]},
            ])], handler=handler, expect_exit=1)
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["failed_step"], 2)
        self.assertTrue(fail_res["reason"].startswith("assert failed:"))
        self.assertEqual(len(fail_res["steps"]), 2)
        self.assertEqual(calls, ["https://example.com/secure"])

        # continue_on_error: true with assert failure executes step 3, still exits 1
        calls.clear()
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            cont_res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "navigate", "args": ["https://example.com/secure"]},
                {"cmd": "text", "args": ["--selector", "#flash"], "assert_url_contains": "/admin", "continue_on_error": True},
                {"cmd": "navigate", "args": ["https://example.com/after"]},
            ])], handler=handler, expect_exit=1)
        self.assertFalse(cont_res["ok"])
        self.assertEqual(cont_res["failed_step"], 2)
        self.assertTrue(cont_res["reason"].startswith("assert failed:"))
        self.assertEqual(len(cont_res["steps"]), 3)
        self.assertTrue(cont_res["steps"][2]["ok"])
        self.assertEqual(calls, ["https://example.com/secure", "https://example.com/after"])

        # assert_ok: false inverts failing command into passing step, and succeeding command into failing step
        hb._write_json(hb._snap_path(), make_snap())
        inv_ok = self._run(["batch", "--steps", json.dumps([
            {"cmd": "click", "args": ["e999"], "assert_ok": False},
            {"cmd": "find", "args": ["Username"]},
        ])])
        self.assertTrue(inv_ok["ok"])
        self.assertTrue(inv_ok["steps"][0]["ok"])

        inv_fail = self._run(["batch", "--steps", json.dumps([
            {"cmd": "find", "args": ["Username"], "assert_ok": False},
        ])], expect_exit=1)
        self.assertFalse(inv_fail["ok"])
        self.assertEqual(inv_fail["failed_step"], 1)
        self.assertTrue(inv_fail["reason"].startswith("assert failed:"))

    def test_record_active_captures_meta_and_counts_batch_once(self):
        self._run(["record", "start", "mix"])
        hb._write_json(hb._snap_path(), make_snap())

        clock = FakeClock()
        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(make_snap())}}
                if "HTMLInputElement" in expr:
                    return {"result": {"value": {"value": "tom", "length": 3}}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            # Stepwise fill records element name+role in summary
            self._run(["fill", "e2", "tom"], handler=handler)
            # Batch inside record counts once
            res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "find", "args": ["Username"]},
                {"cmd": "find", "args": ["Login"]},
            ])])
            self.assertTrue(res["ok"])

        sp = self._run(["record", "stop", "mix"])
        self.assertEqual(sp["steps"], 2)
        lines = hb._read_jsonl(hb._records_dir() / "mix.jsonl")
        self.assertEqual(lines[0]["summary"]["name"], "Username")
        self.assertEqual(lines[0]["summary"]["role"], "input[text]")
        self.assertEqual(lines[1]["cmd"], "batch")
        self.assertEqual(lines[1]["steps"], 2)

    def test_record_replay_symbolic_ref_and_fill_literal_escape(self):
        snap = make_snap()
        hb._write_json(hb._snap_path(), snap)
        # Non-ref arg starting with @@ unescapes to @, while single @ stays untouched
        seen_vals = []
        clock = FakeClock()

        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "HTMLInputElement" in expr:
                    seen_vals.append(expr)
                    return {"result": {"value": {"value": "@literal", "length": 8}}}
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            res = self._run(["batch", "--steps", json.dumps([
                {"cmd": "fill", "args": ["@Username#input", "@@literal"]},
                {"cmd": "fill", "args": ["@Password", "@plain"]},
            ])], handler=handler)
        self.assertTrue(res["ok"])
        self.assertIn('"@literal"', seen_vals[0])
        self.assertIn('"@plain"', seen_vals[1])

        # record replay resolves @Login#button against snapshot.json before spawning subprocess
        self._write_record("symrep", [
            {"ts": 1, "argv": ["click", "@Login#button"], "summary": {"ok": True}, "ms": 5},
        ])
        fake_proc = mock.MagicMock(returncode=0, stdout='{"clicked":"e4"}\n', stderr="")
        with mock.patch.object(hb.subprocess, "run", return_value=fake_proc) as mrun:
            rep = self._run(["record", "replay", "symrep"])
        self.assertTrue(rep["ok"])
        called_cmd = mrun.call_args[0][0]
        self.assertEqual(called_cmd[-2:], ["click", "e4"])


if __name__ == "__main__":
    unittest.main()
