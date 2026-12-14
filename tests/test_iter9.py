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


class Iter9Tests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self._orig_state = hb.STATE
        self._orig_snap = hb.SNAP
        self._orig_active = hb.ACTIVE
        hb.STATE = self.tmp_path
        hb.SNAP = self.tmp_path / "snapshot.json"
        hb.ACTIVE = self.tmp_path / "active.json"

    def tearDown(self):
        hb.STATE = self._orig_state
        hb.SNAP = self._orig_snap
        hb.ACTIVE = self._orig_active
        self._tmp.cleanup()

    def _run(self, argv, handler=None, expect_exit=0, stdin_text=None):
        buf = io.StringIO()
        err_buf = io.StringIO()
        fake_pages = [{
            "id": "TAB1",
            "type": "page",
            "title": "Test",
            "url": "https://example.com/login",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9224/devtools/page/TAB1",
        }]
        ws_factory = (lambda url: ScriptedWS(url, handler)) if handler else None
        code = 0
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "argv", ["hb.py", *argv]))
            stack.enter_context(contextlib.redirect_stdout(buf))
            stack.enter_context(contextlib.redirect_stderr(err_buf))
            if stdin_text is not None:
                stack.enter_context(mock.patch.object(sys, "stdin", io.StringIO(stdin_text)))
            if handler is not None:
                stack.enter_context(mock.patch.object(hb, "pages", return_value=fake_pages))
                stack.enter_context(mock.patch.object(hb, "ws_connect", side_effect=ws_factory))
            try:
                hb.main()
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        self.assertEqual(code, expect_exit, f"stdout={buf.getvalue()}\nstderr={err_buf.getvalue()}")
        raw = buf.getvalue().strip()
        return json.loads(raw) if raw else {}

    def test_substitution_syntax_defaults_escape_unclosed_and_run_preshlex(self):
        steps = [
            {"cmd": "navigate", "args": ["${URL:-https://example.com/login}"]},
            {"run": "fill @Username '${USER:-tomsmith}'"},
            {"cmd": "type", "args": ["@Password", "$${LITERAL_VAR}"]},
            {"cmd": "wait", "args": ["text", "${GREETING:-Hello, World!}", "--timeout", "${TO:-5}"]},
        ]
        res = self._run(["batch", "--steps", json.dumps(steps), "--dry-run"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"][0]["args"], ["https://example.com/login"])
        self.assertEqual(res["steps"][1]["cmd"], "fill")
        self.assertEqual(res["steps"][1]["args"], ["@Username", "tomsmith"])
        self.assertEqual(res["steps"][2]["args"], ["@Password", "${LITERAL_VAR}"])
        self.assertEqual(res["steps"][3]["args"], ["text", "Hello, World!", "--timeout", "5"])

        # Pre-shlex expansion in "run" allows spaces when quoted or multi-token expansion
        run_steps = [{"run": "wait ${WAIT_ARGS}"}]
        run_res = self._run(["batch", "--steps", json.dumps(run_steps), "--var", "WAIT_ARGS=text Done --timeout 7", "--dry-run"])
        self.assertEqual(run_res["steps"][0]["cmd"], "wait")
        self.assertEqual(run_res["steps"][0]["args"], ["text", "Done", "--timeout", "7"])

        # Unclosed ${ -> error
        bad_unclosed = [{"cmd": "navigate", "args": ["https://example.com/${OPEN"]}]
        err_res = self._run(["batch", "--steps", json.dumps(bad_unclosed)], expect_exit=1)
        self.assertFalse(err_res["ok"])
        self.assertIn("unclosed", err_res["error"].lower())

        # Invalid variable name -> error
        bad_name = [{"cmd": "navigate", "args": ["${123BAD}"]}]
        err_name = self._run(["batch", "--steps", json.dumps(bad_name)], expect_exit=1)
        self.assertFalse(err_name["ok"])
        self.assertIn("invalid variable", err_name["error"].lower())

    def test_priority_order_and_env_opt_in(self):
        steps = [{"cmd": "navigate", "args": ["https://example.com/?a=${A:-defA}&b=${B:-defB}&c=${C:-defC}&d=${D:-defD}"]}]
        vf = self.tmp_path / "vars.json"
        vf.write_text(json.dumps({"A": "fileA", "B": "fileB"}), encoding="utf-8")

        with mock.patch.dict(os.environ, {"A": "envA", "B": "envB", "C": "envC"}, clear=False):
            # Without --env: process env is ignored (hermetic!)
            no_env = self._run([
                "batch", "--steps", json.dumps(steps),
                "--vars-file", str(vf),
                "--var", "A=cliA",
                "--dry-run",
            ])
            self.assertEqual(no_env["steps"][0]["args"], ["https://example.com/?a=cliA&b=fileB&c=defC&d=defD"])

            # With --env: CLI > file > process env > embedded default
            with_env = self._run([
                "batch", "--steps", json.dumps(steps),
                "--vars-file", str(vf),
                "--var", "A=cliA",
                "--env",
                "--dry-run",
            ])
            self.assertEqual(with_env["steps"][0]["args"], ["https://example.com/?a=cliA&b=fileB&c=envC&d=defD"])

    def test_preflight_missing_vars_exit_2_executes_nothing(self):
        called = {"pages": 0}

        def count_pages():
            called["pages"] += 1
            return []

        steps = [
            {"cmd": "navigate", "args": ["https://example.com/${PATH_SEG}"]},
            {"cmd": "fill", "args": ["@Password", "${PASS}"]},
            {"cmd": "fill", "args": ["@Username", "${USER:-tomsmith}"]},
            {"cmd": "type", "args": ["@Password", "${PASS}"]},  # duplicate missing should deduplicate
        ]
        with mock.patch.object(hb, "pages", side_effect=count_pages):
            res = self._run(["batch", "--steps", json.dumps(steps)], expect_exit=2)
        self.assertFalse(res["ok"])
        self.assertEqual(res["missing"], ["PATH_SEG", "PASS"])
        self.assertEqual(res["error"], "missing vars: [PATH_SEG,PASS]")
        self.assertEqual(called["pages"], 0)

    def test_order_env_then_prev_then_symbolic_refs(self):
        clock = FakeClock()
        snap = make_snap()
        filled_calls = []

        def handler(_ws, method, params, _msg):
            if method == "Page.navigate":
                return {"frameId": "F1"}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "desc.set.call" in expr:
                    filled_calls.append(expr)
                    return {"result": {"value": {"value": "ok", "length": 10}}}
            return {}

        steps = [
            {"cmd": "navigate", "args": ["${SITE_URL}"]},
            {"cmd": "fill", "args": ["${TARGET_REF:-@Username#input}", "$prev.title/${USER_SUFFIX}"]},
        ]
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            res = self._run(
                ["batch", "--steps", json.dumps(steps), "--var", "SITE_URL=https://example.com/login", "--var", "USER_SUFFIX=alice"],
                handler=handler,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["steps"][1]["summary"]["resolved"]["ref"], "e1")
        self.assertTrue(any("Login Page/alice" in c for c in filled_calls))

    def test_secret_redaction_in_dry_run_summaries_and_errors(self):
        secret_pw = "UltraSecretPass99!"
        secret_tok = "tok_secret_abc123"
        steps = [
            {"cmd": "navigate", "args": ["https://example.com/login"]},
            {"cmd": "fill", "args": ["@Password#input", "${MY_PASS}"]},
            {"cmd": "type", "args": ["@Username#input", "${API_token}"]},
            {"cmd": "js", "args": ["'${AUTH_KEY}'"]},
        ]
        dry = self._run([
            "batch", "--steps", json.dumps(steps),
            "--var", f"MY_PASS={secret_pw}",
            "--var", f"API_token={secret_tok}",
            "--var", "AUTH_KEY=KeyValSecret77",
            "--dry-run",
        ])
        dry_str = json.dumps(dry)
        self.assertNotIn(secret_pw, dry_str)
        self.assertNotIn(secret_tok, dry_str)
        self.assertNotIn("KeyValSecret77", dry_str)
        self.assertEqual(dry["steps"][1]["args"][1], "***")
        self.assertEqual(dry["steps"][2]["args"][1], "***")
        self.assertEqual(dry["steps"][3]["args"][0], "'***'")

        # Runtime fill/type summary & error redaction
        clock = FakeClock()
        snap = make_snap()

        def handler(_ws, method, params, _msg):
            if method == "Page.navigate":
                return {"frameId": "F1"}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "desc.set.call" in expr:
                    return {"result": {"value": {"value": secret_pw, "length": len(secret_pw)}}}
            return {}

        # Step 2 succeeds (value must not be in summary), Step 3 fails assertion containing secret -> redacted!
        err_steps = [
            {"cmd": "navigate", "args": ["https://example.com/login"]},
            {"cmd": "fill", "args": ["@Password#input", "${PASS}"]},
            {"cmd": "navigate", "args": ["https://example.com/?token=${SECRET_TOKEN}"], "assert_url_contains": "${SECRET_TOKEN}_missing"},
        ]
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            fail_res = self._run(
                ["batch", "--steps", json.dumps(err_steps), "--var", f"PASS={secret_pw}", "--var", f"SECRET_TOKEN={secret_tok}"],
                handler=handler,
                expect_exit=1,
            )
        fail_str = json.dumps(fail_res)
        self.assertNotIn(secret_pw, fail_str)
        self.assertNotIn(secret_tok, fail_str)
        self.assertNotIn("value", fail_res["steps"][1]["summary"])
        self.assertIn("***", fail_res["reason"])

        # Argparse error on substituted secret arg redacts secret value
        bad_arg_steps = [{"cmd": "wait", "args": ["text", "ok", "--timeout", "${SECRET_NUM}"]}]
        bad_arg_res = self._run(
            ["batch", "--steps", json.dumps(bad_arg_steps), "--var", "SECRET_NUM=NotAFloatSecret99"],
            expect_exit=1,
        )
        self.assertNotIn("NotAFloatSecret99", json.dumps(bad_arg_res))
        self.assertIn("***", bad_arg_res["error"])

    def test_vars_file_coercion_stdin_and_invalid_json(self):
        vf = self.tmp_path / "coerced.json"
        vf.write_text(json.dumps({"STR": "abc", "NUM": 42, "FLT": 3.5, "BOOL_T": True, "BOOL_F": False, "NUL": None}), encoding="utf-8")
        steps = [{"cmd": "wait", "args": ["text", "${STR}:${NUM}:${FLT}:${BOOL_T}:${BOOL_F}:[${NUL}]"]}]
        res = self._run(["batch", "--steps", json.dumps(steps), "--vars-file", str(vf), "--dry-run"])
        self.assertEqual(res["steps"][0]["args"], ["text", "abc:42:3.5:true:false:[]"])

        # Stdin --vars-file -
        stdin_res = self._run(
            ["batch", "--steps", json.dumps(steps), "--vars-file", "-", "--dry-run"],
            stdin_text=json.dumps({"STR": "in", "NUM": 9, "FLT": 1, "BOOL_T": False, "BOOL_F": True, "NUL": None}),
        )
        self.assertEqual(stdin_res["steps"][0]["args"], ["text", "in:9:1:false:true:[]"])

        # Invalid JSON in --vars-file -> error before execution
        bad_vf = self.tmp_path / "bad.json"
        bad_vf.write_text("{not json", encoding="utf-8")
        bad_res = self._run(["batch", "--steps", json.dumps(steps), "--vars-file", str(bad_vf)], expect_exit=1)
        self.assertFalse(bad_res["ok"])
        self.assertIn("json", bad_res["error"].lower())

        # Non-flat object in --vars-file -> error
        nested_vf = self.tmp_path / "nested.json"
        nested_vf.write_text(json.dumps({"STR": {"nested": 1}}), encoding="utf-8")
        nested_res = self._run(["batch", "--steps", json.dumps(steps), "--vars-file", str(nested_vf)], expect_exit=1)
        self.assertFalse(nested_res["ok"])
        self.assertIn("plano", nested_res["error"].lower())

    def test_plan_library_roundtrip_and_name_validation(self):
        tpl = [
            {"cmd": "navigate", "args": ["${URL:-https://example.com/login}"]},
            {"cmd": "fill", "args": ["@Password#input", "${PASS}"]},
        ]
        tpl_file = self.tmp_path / "tpl.json"
        tpl_file.write_text(json.dumps(tpl), encoding="utf-8")

        # Empty list initially
        ls0 = self._run(["plan", "list"])
        self.assertTrue(ls0["ok"])
        self.assertEqual(ls0["plans"], [])

        # Save template (missing ${PASS} is allowed at save time!)
        sv = self._run(["plan", "save", "my_login-1", str(tpl_file)])
        self.assertTrue(sv["ok"])
        self.assertEqual(sv["saved"], "my_login-1")
        self.assertEqual(sv["steps"], 2)

        # List shows it with {name, steps, bytes, mtime}
        ls1 = self._run(["plan", "list"])
        self.assertEqual(ls1["count"], 1)
        entry = ls1["plans"][0]
        self.assertEqual(entry["name"], "my_login-1")
        self.assertEqual(entry["steps"], 2)
        self.assertGreater(entry["bytes"], 0)
        self.assertIsInstance(entry["mtime"], int)

        # Show returns template as-is
        sh = self._run(["plan", "show", "my_login-1"])
        self.assertTrue(sh["ok"])
        self.assertEqual(sh["plan"], tpl)

        # Run via plan run --dry-run (redacts PASS)
        rn_dry = self._run(["plan", "run", "my_login-1", "--var", "PASS=SuperSecret9", "--dry-run"])
        self.assertTrue(rn_dry["ok"])
        self.assertEqual(rn_dry["steps"][1]["args"], ["@Password#input", "***"])

        # Run via plan run executes batch
        clock = FakeClock()
        snap = make_snap()

        def handler(_ws, method, params, _msg):
            if method == "Page.navigate":
                return {"frameId": "F1"}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    return {"result": {"value": json.dumps(snap)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "desc.set.call" in expr:
                    return {"result": {"value": {"value": "SuperSecret9", "length": 12}}}
            return {}

        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep):
            rn_ok = self._run(["plan", "run", "my_login-1", "--var", "PASS=SuperSecret9"], handler=handler)
        self.assertTrue(rn_ok["ok"])
        self.assertNotIn("SuperSecret9", json.dumps(rn_ok))

        # Remove plan
        rm = self._run(["plan", "rm", "my_login-1"])
        self.assertTrue(rm["ok"])
        self.assertEqual(self._run(["plan", "list"])["plans"], [])

        # Name validation rejects traversal and invalid chars
        for bad_name in ["../evil", "a/b", "..", "bad.name", "x" * 65, "bad name"]:
            err = self._run(["plan", "save", bad_name, str(tpl_file)], expect_exit=1)
            self.assertFalse(err["ok"])
            self.assertIn("invalido", err["error"].lower())

        # Invalid plan (unknown command) rejected on save and file not created
        bad_plan = self.tmp_path / "bad_plan.json"
        bad_plan.write_text(json.dumps([{"cmd": "nonexistent_cmd"}]), encoding="utf-8")
        save_err = self._run(["plan", "save", "bad_plan", str(bad_plan)], expect_exit=1)
        self.assertFalse(save_err["ok"])
        self.assertFalse((self.tmp_path / "plans" / "bad_plan.json").exists())

    def test_plan_save_record_conversion_and_batch_loud_fail(self):
        rec_dir = self.tmp_path / "records"
        rec_dir.mkdir(parents=True, exist_ok=True)

        # Valid stepwise recording
        good_rec = rec_dir / "login_rec.jsonl"
        entries = [
            {"ts": 1, "argv": ["navigate", "https://example.com/login"], "summary": {"ok": True}, "ms": 100},
            {"ts": 2, "argv": ["snapshot"], "summary": {"ok": True}, "ms": 50},
            {"ts": 3, "argv": ["fill", "e1", "tomsmith"], "summary": {"ok": True, "name": "Username", "role": "input[text]"}, "ms": 40},
            {"ts": 4, "argv": ["click", "e3"], "summary": {"ok": True, "name": "Login", "role": "button"}, "ms": 40},
        ]
        good_rec.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

        sr = self._run(["plan", "save-record", "saved_login", "login_rec"])
        self.assertTrue(sr["ok"])
        self.assertEqual(sr["saved"], "saved_login")
        self.assertEqual(sr["steps"], 4)

        sh = self._run(["plan", "show", "saved_login"])
        self.assertEqual(sh["plan"][2], {"cmd": "fill", "args": ["@Username#input", "tomsmith"]})
        self.assertEqual(sh["plan"][3], {"cmd": "click", "args": ["@Login#button"]})

        # Recording with batch entry fails loud with batch-entry-not-expandable
        bad_rec = rec_dir / "with_batch.jsonl"
        bad_entries = [
            {"ts": 1, "argv": ["navigate", "https://example.com/"], "summary": {"ok": True}, "ms": 10},
            {"ts": 2, "cmd": "batch", "steps": 2, "argv": ["batch", "p.json"], "summary": {"ok": True, "cmd": "batch", "steps": 2}, "ms": 50},
        ]
        bad_rec.write_text("\n".join(json.dumps(e) for e in bad_entries) + "\n", encoding="utf-8")
        fail = self._run(["plan", "save-record", "should_fail", "with_batch"], expect_exit=1)
        self.assertFalse(fail["ok"])
        self.assertEqual(fail["reason"], "batch-entry-not-expandable")
        self.assertFalse((self.tmp_path / "plans" / "should_fail.json").exists())


if __name__ == "__main__":
    unittest.main()
