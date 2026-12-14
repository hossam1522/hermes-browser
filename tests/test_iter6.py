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
        self.now = 4000.0
        self.sleeps = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, dt):
        self.sleeps.append(dt)
        self.now += dt


def make_canned_snap(url="https://example.com/login", title="Login Page"):
    return {
        "title": title,
        "url": url,
        "h1": title,
        "count": 3,
        "truncated": False,
        "elements": [
            {
                "ref": "e1",
                "role": "textbox",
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
                "role": "textbox",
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
                "id": "",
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
        ],
        "text": "Welcome to Login Page",
        "ts": 1700000000,
    }


class Iter6Tests(unittest.TestCase):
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

    def test_batch_parse_forms_dry_run_and_stdin(self):
        steps = [
            {"cmd": "navigate", "args": ["https://example.com/login"]},
            {"run": 'wait text "Login Page" --timeout 5'},
            {"cmd": "snapshot", "args": ["--full"]},
        ]
        # --steps --dry-run does not execute any handler/ws
        with mock.patch.object(hb, "cmd_navigate") as m_nav, \
             mock.patch.object(hb, "cmd_wait") as m_wait, \
             mock.patch.object(hb, "cmd_snapshot") as m_snap:
            plan = self._run(["batch", "--steps", json.dumps(steps), "--dry-run"])
            self.assertTrue(plan["ok"])
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["count"], 3)
            self.assertEqual(plan["steps"][0]["cmd"], "navigate")
            self.assertEqual(plan["steps"][0]["args"], ["https://example.com/login"])
            self.assertEqual(plan["steps"][1]["cmd"], "wait")
            self.assertEqual(plan["steps"][1]["args"], ["text", "Login Page", "--timeout", "5"])
            self.assertEqual(plan["steps"][2]["args"], ["--full"])
            m_nav.assert_not_called()
            m_wait.assert_not_called()
            m_snap.assert_not_called()

        # stdin ("-") dry-run
        plan_stdin = self._run(["batch", "-", "--dry-run"], stdin_text=json.dumps(steps))
        self.assertTrue(plan_stdin["ok"])
        self.assertEqual(plan_stdin["count"], 3)

        # file path dry-run
        plan_file = self.state_dir / "plan.json"
        plan_file.write_text(json.dumps(steps), encoding="utf-8")
        plan_f = self._run(["batch", str(plan_file), "--dry-run"])
        self.assertEqual(plan_f["count"], 3)

    def test_batch_in_process_dispatch_order_and_shared_state(self):
        order = []
        clock = FakeClock()

        def handler(ws, method, params, msg):
            if method == "Page.navigate":
                order.append(("navigate", params.get("url")))
                return {}
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    order.append(("snapshot",))
                    return {"result": {"value": json.dumps(make_canned_snap())}}
                if "HTMLInputElement" in expr:
                    order.append(("fill",))
                    return {"result": {"value": {"value": "SuperSecret!", "length": 12}}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if "document.body" in expr:
                    return {"result": {"value": "Welcome"}}
            return {}

        steps = [
            {"cmd": "navigate", "args": ["https://example.com/login"]},
            {"run": "fill e2 SuperSecret!"},
            {"cmd": "find", "args": ["Login"]},
        ]
        with mock.patch.object(hb.time, "time", side_effect=clock.time), \
             mock.patch.object(hb.time, "monotonic", side_effect=clock.monotonic), \
             mock.patch.object(hb.time, "sleep", side_effect=clock.sleep), \
             mock.patch.object(hb.subprocess, "run") as m_subproc:
            res = self._run(["batch", "--steps", json.dumps(steps)], handler=handler)

        m_subproc.assert_not_called()
        self.assertTrue(res["ok"])
        self.assertIsNone(res["failed_step"])
        self.assertEqual(res["title"], "Login Page")
        self.assertEqual(res["url"], "https://example.com/login")
        self.assertEqual(len(res["steps"]), 3)
        self.assertEqual([s["cmd"] for s in res["steps"]], ["navigate", "fill", "find"])
        # In-process state: snapshot from step 1 allowed fill e2 and find Login in steps 2 & 3
        self.assertEqual(order[0], ("navigate", "https://example.com/login"))
        self.assertEqual(order[1], ("snapshot",))
        self.assertEqual(order[2], ("fill",))
        # Privacy: fill summary must NOT echo the password value
        fill_summary = res["steps"][1]["summary"]
        self.assertEqual(fill_summary["filled"], "e2")
        self.assertEqual(fill_summary["length"], 12)
        self.assertNotIn("value", fill_summary)
        self.assertNotIn("SuperSecret!", json.dumps(res))
        # Find summary includes match
        self.assertEqual(res["steps"][2]["summary"]["count"], 1)
        self.assertEqual(res["steps"][2]["summary"]["matches"][0]["ref"], "e3")

    def test_batch_stop_on_failure_and_continue_on_error(self):
        # Write a snapshot so find/click can run or fail cleanly
        hb._write_json(hb._snap_path(), make_canned_snap())

        # Stop on failure at step 2 -> step 3 must NOT run
        steps_stop = [
            {"cmd": "find", "args": ["Username"]},
            {"cmd": "click", "args": ["e999"]},
            {"cmd": "find", "args": ["Login"]},
        ]
        res = self._run(["batch", "--steps", json.dumps(steps_stop)], expect_exit=1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failed_step"], 2)
        self.assertEqual(len(res["steps"]), 2)
        self.assertTrue(res["steps"][0]["ok"])
        self.assertFalse(res["steps"][1]["ok"])
        self.assertIn("e999", res["steps"][1]["summary"]["error"])

        # continue_on_error=True on step 2 -> step 3 DOES run, overall ok=False, exit=1
        steps_cont = [
            {"cmd": "find", "args": ["Username"]},
            {"cmd": "click", "args": ["e999"], "continue_on_error": True},
            {"cmd": "find", "args": ["Login"]},
        ]
        res2 = self._run(["batch", "--steps", json.dumps(steps_cont)], expect_exit=1)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["failed_step"], 2)
        self.assertEqual(len(res2["steps"]), 3)
        self.assertTrue(res2["steps"][0]["ok"])
        self.assertFalse(res2["steps"][1]["ok"])
        self.assertTrue(res2["steps"][2]["ok"])

    def test_batch_guards_banned_unknown_and_max_steps(self):
        for bad_step in (
            {"cmd": "batch", "args": ["x.json"]},
            {"cmd": "record", "args": ["start", "demo"]},
            {"cmd": "record", "args": ["stop"]},
            {"cmd": "record", "args": ["replay", "demo"]},
            {"cmd": "_collector", "args": ["--ws", "ws://x"]},
            {"cmd": "replay", "args": ["demo"]},
        ):
            out = self._run(["batch", "--steps", json.dumps([bad_step])], expect_exit=1)
            self.assertFalse(out["ok"])
            self.assertIn("prohibido", out["error"])

        # Unknown command -> lists valid commands
        unk = self._run(["batch", "--steps", json.dumps([{"cmd": "boguscmd"}])], expect_exit=1)
        self.assertFalse(unk["ok"])
        self.assertIn("desconocido", unk["error"])
        self.assertIn("navigate", unk["valid_commands"])
        self.assertIn("snapshot", unk["valid_commands"])

        # > 50 steps refused
        too_many = [{"cmd": "tabs"} for _ in range(51)]
        over = self._run(["batch", "--steps", json.dumps(too_many)], expect_exit=1)
        self.assertFalse(over["ok"])
        self.assertIn("50", over["error"])

    def test_batch_summary_capping(self):
        long_text = "A" * 2000
        def handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                return {"result": {"value": long_text}}
            return {}

        steps = [{"cmd": "text", "args": ["--selector", "#big"]}]
        res = self._run(["batch", "--steps", json.dumps(steps)], handler=handler)
        self.assertTrue(res["ok"])
        summ = res["steps"][0]["summary"]
        self.assertLessEqual(len(json.dumps(summ, ensure_ascii=False)), 600)

        # Also test huge list from find
        big_snap = make_canned_snap()
        big_snap["elements"] = [
            {**big_snap["elements"][0], "ref": f"e{i}", "name": f"Item number {i} with long label text"}
            for i in range(1, 50)
        ]
        hb._write_json(hb._snap_path(), big_snap)
        res_find = self._run(["batch", "--steps", json.dumps([{"cmd": "find", "args": ["Item"]}])])
        self.assertTrue(res_find["ok"])
        summ_find = res_find["steps"][0]["summary"]
        self.assertEqual(summ_find["count"], 49)
        self.assertLessEqual(len(json.dumps(summ_find, ensure_ascii=False)), 600)

    def test_route_heuristics(self):
        r_hb = self._run(["route", "rellena el login y marca el checkbox"])
        self.assertEqual(r_hb["recommend"], "hb")
        self.assertGreater(r_hb["score_hb"], r_hb["score_harness"])
        self.assertTrue(r_hb["reasons"])
        self.assertTrue(r_hb["hint"])

        r_harness = self._run(["route", "extrae con querySelector las filas de la tabla en json"])
        self.assertEqual(r_harness["recommend"], "harness")
        self.assertGreater(r_harness["score_harness"], r_harness["score_hb"])
        self.assertTrue(r_harness["reasons"])
        self.assertTrue(r_harness["hint"])

        r_either = self._run(["route", "mira la pagina"])
        self.assertEqual(r_either["recommend"], "either")
        self.assertEqual(r_either["score_hb"], 0)
        self.assertEqual(r_either["score_harness"], 0)
        self.assertTrue(r_either["reasons"])

    def test_record_wrapper_counts_batch_once(self):
        st = self._run(["record", "start", "batchdemo"])
        self.assertEqual(st["recording"], "batchdemo")

        hb._write_json(hb._snap_path(), make_canned_snap())
        steps = [
            {"cmd": "find", "args": ["Username"]},
            {"cmd": "find", "args": ["Login"]},
        ]
        res = self._run(["batch", "--steps", json.dumps(steps)])
        self.assertTrue(res["ok"])

        sp = self._run(["record", "stop", "batchdemo"])
        self.assertTrue(sp["ok"])
        self.assertEqual(sp["steps"], 1)

        rec_lines = hb._read_jsonl(hb._records_dir() / "batchdemo.jsonl")
        self.assertEqual(len(rec_lines), 1)
        self.assertEqual(rec_lines[0]["cmd"], "batch")
        self.assertEqual(rec_lines[0]["steps"], 2)
        self.assertEqual(rec_lines[0]["summary"]["cmd"], "batch")
        self.assertEqual(rec_lines[0]["summary"]["steps"], 2)
        self.assertTrue(rec_lines[0]["summary"]["ok"])


if __name__ == "__main__":
    unittest.main()
