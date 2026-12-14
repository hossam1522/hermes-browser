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


def make_snap(
    url="https://example.com/",
    title="Example Domain",
    elements=None,
    links=None,
    text="Example Domain Body",
):
    if elements is None:
        elements = [
            {
                "ref": "e1",
                "role": "link",
                "name": "Checkboxes",
                "tag": "a",
                "id": "",
                "name_attr": "",
                "href": "https://example.com/checkboxes",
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
                "w": 80,
                "h": 20,
            },
            {
                "ref": "e2",
                "role": "link",
                "name": "Checkbox Help",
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
                "x": 100,
                "y": 140,
                "w": 90,
                "h": 20,
            },
            {
                "ref": "e3",
                "role": "button",
                "name": "Submit",
                "tag": "button",
                "id": "submit",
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
    if links is None:
        links = [
            {"text": "Checkboxes", "href": "/checkboxes"},
            {"text": "Checkboxes Dup", "href": "https://example.com/checkboxes"},
            {"text": "Dropdown", "href": "https://example.com/dropdown"},
            {"text": "External", "href": "https://other.org/checkboxes"},
            {"text": "JS Void", "href": "javascript:void(0)"},
        ]
    return {
        "title": title,
        "url": url,
        "h1": title,
        "count": len(elements),
        "truncated": False,
        "elements": elements,
        "links": links,
        "text": text,
        "ts": 1700000000,
    }


class Iter10Tests(unittest.TestCase):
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
            "url": "https://example.com/",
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

    def test_if_expr_parsing_all_forms_and_unknown_rejected(self):
        # All 8 valid forms pass dry-run validation
        valid_exprs = [
            "url_contains:example.com",
            "url_is:https://example.com/",
            "title_contains:Example",
            "page_contains:Welcome",
            "page_not_contains:Error",
            "var_set:USER",
            "var_is:ROLE=admin",
            "prev_ok",
        ]
        steps = [{"if": expr, "then": [{"cmd": "find", "args": ["Submit"]}]} for expr in valid_exprs]
        dry = self._run(["batch", "--steps", json.dumps(steps), "--dry-run"])
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["count"], len(valid_exprs))

        # Unknown / malformed expressions rejected with exit 2 BEFORE execution (including dry-run)
        invalid_exprs = [
            "",
            "unknown_op:abc",
            "prev_ok:extra",
            "url_contains:",
            "url_is:",
            "title_contains:",
            "page_contains:",
            "page_not_contains:",
            "var_set:",
            "var_set:123BAD",
            "var_is:NO_EQUALS",
            "var_is:123BAD=val",
            "just_a_word",
        ]
        for bad in invalid_exprs:
            bad_steps = [{"if": bad, "then": [{"cmd": "find", "args": ["Submit"]}]}]
            res = self._run(["batch", "--steps", json.dumps(bad_steps)], expect_exit=2)
            self.assertFalse(res["ok"], f"expected failure for {bad!r}")
            dry_err = self._run(["batch", "--steps", json.dumps(bad_steps), "--dry-run"], expect_exit=2)
            self.assertFalse(dry_err["ok"], f"expected dry-run failure for {bad!r}")

        # Unknown expr in while also rejected with exit 2
        bad_while = [{"while": "bogus_cond:x", "do": [{"cmd": "find", "args": ["Submit"]}]}]
        w_err = self._run(["batch", "--steps", json.dumps(bad_while)], expect_exit=2)
        self.assertFalse(w_err["ok"])

    def test_if_branch_selection_with_fake_evaluator_and_nested_failure(self):
        hb._write_json(hb._snap_path(), make_snap())

        live_state = {
            "url": "https://example.com/dashboard",
            "title": "Admin Dashboard",
            "text": "Welcome Alice",
        }

        def fake_eval(need_url=False, need_title=False, need_text=False):
            return dict(live_state)

        steps = [
            {"cmd": "find", "args": ["Submit"]},
            {
                "if": "url_contains:/dashboard",
                "then": [{"cmd": "find", "args": ["Checkboxes"]}],
                "else": [{"cmd": "find", "args": ["Submit"]}],
            },
            {
                "if": "page_contains:MissingNeedle",
                "then": [{"cmd": "find", "args": ["Checkboxes"]}],
                "else": [{"cmd": "find", "args": ["Checkbox Help"]}],
            },
            {
                "if": "var_is:ENV=prod",
                "then": [{"cmd": "find", "args": ["Submit"]}],
            },
            {
                "if": "prev_ok",
                "then": [{"cmd": "find", "args": ["Submit"]}],
            },
            {
                "if": "var_set:TOKEN",
                "then": [{"cmd": "find", "args": ["Checkboxes"]}],
            },
        ]
        with mock.patch.object(hb, "_batch_eval_live_state", side_effect=fake_eval):
            res = self._run([
                "batch", "--steps", json.dumps(steps),
                "--var", "ENV=staging",
                "--var", "TOKEN=tok123",
            ])

        self.assertTrue(res["ok"])
        self.assertIsNone(res["failed_step"])
        # Verify flattened envelope and depth:1 on nested sub-steps
        by_cmd = [(s["cmd"], s.get("depth", 0), s.get("branch")) for s in res["steps"]]
        self.assertEqual(by_cmd, [
            ("find", 0, None),
            ("if", 0, "then"),
            ("find", 1, None),
            ("if", 0, "else"),
            ("find", 1, None),
            ("if", 0, "else"),  # omitted else when condition is false -> 0 sub-steps
            ("if", 0, "then"),  # prev_ok after top-level if (ok=True)
            ("find", 1, None),
            ("if", 0, "then"),  # var_set:TOKEN
            ("find", 1, None),
        ])
        self.assertIn("url_contains:/dashboard", res["steps"][1]["evaluated"])
        self.assertEqual(res["steps"][2]["summary"]["count"], 1)

        # Failed nested step fails the if-step; nested continue_on_error runs remaining branch steps
        fail_steps = [
            {
                "if": "url_is:https://example.com/dashboard",
                "then": [
                    {"cmd": "click", "args": ["e999"], "continue_on_error": True},
                    {"cmd": "find", "args": ["Submit"]},
                ],
            }
        ]
        with mock.patch.object(hb, "_batch_eval_live_state", side_effect=fake_eval):
            fail_res = self._run(["batch", "--steps", json.dumps(fail_steps)], expect_exit=1)
        self.assertFalse(fail_res["ok"])
        self.assertEqual(fail_res["failed_step"], 1)
        self.assertFalse(fail_res["steps"][0]["ok"])
        self.assertEqual(fail_res["steps"][0]["branch"], "then")
        self.assertFalse(fail_res["steps"][1]["ok"])
        self.assertTrue(fail_res["steps"][2]["ok"])  # ran due to nested continue_on_error

    def test_foreach_sources_and_item_index_substitution(self):
        hb._write_json(hb._snap_path(), make_snap())

        # 1. links: same-host default + filter
        links_plan = [
            {
                "foreach": "links",
                "filter": "checkboxes",
                "as": "lnk",
                "do": [{"cmd": "find", "args": ["${lnk.text}"]}],
            }
        ]
        res_links = self._run(["batch", "--steps", json.dumps(links_plan)])
        self.assertTrue(res_links["ok"])
        self.assertEqual(res_links["steps"][0]["iterations"], 1)
        self.assertIsNone(res_links["steps"][0]["failed_iteration"])
        self.assertEqual(res_links["steps"][1]["depth"], 1)
        self.assertEqual(res_links["steps"][1]["iteration"], 1)
        self.assertEqual(res_links["steps"][1]["summary"]["count"], 1)

        # 2. links with all:true includes external host too
        links_all_plan = [
            {
                "foreach": "links",
                "filter": "checkboxes",
                "all": True,
                "do": [{"cmd": "find", "args": ["${item.text}"]}],
            }
        ]
        res_all = self._run(["batch", "--steps", json.dumps(links_all_plan)])
        self.assertTrue(res_all["ok"])
        self.assertEqual(res_all["steps"][0]["iterations"], 2)

        # 3. refs:<substring> frozen once before loop even when snapshot.json mutates mid-loop
        visited_refs = []

        def snap_mutating_handler(ws, method, params, msg):
            if method == "Runtime.evaluate":
                expr = params.get("expression", "")
                if "const MAX = 300" in expr:
                    # Simulate snapshot changing after iteration 1
                    mutated = make_snap(elements=[
                        {"ref": "e90", "role": "link", "name": "Checkbox New", "tag": "a", "href": "https://example.com/new", "x": 10, "y": 10, "w": 50, "h": 20, "visible": True}
                    ])
                    return {"result": {"value": json.dumps(mutated)}}
                if "document.readyState" in expr:
                    return {"result": {"value": "complete"}}
                if expr.startswith("'"):
                    visited_refs.append(expr)
                return {"result": {"value": expr}}
            return {}

        refs_plan = [
            {
                "foreach": "refs:Checkbox",
                "do": [
                    {"cmd": "js", "args": ["'${index}:${item}:${item.ref}:${item.text}'"]},
                    {"cmd": "snapshot"},  # overwrites snapshot.json in iteration 1!
                ],
            }
        ]
        res_refs = self._run(["batch", "--steps", json.dumps(refs_plan)], handler=snap_mutating_handler)
        self.assertTrue(res_refs["ok"])
        self.assertEqual(res_refs["steps"][0]["iterations"], 2)
        self.assertEqual(visited_refs, [
            "'0:e1:e1:Checkboxes'",
            "'1:e2:e2:Checkbox Help'",
        ])

        # 4. list:<json-array-literal>
        list_plan = [
            {
                "foreach": 'list:["alpha","beta","gamma"]',
                "do": [{"cmd": "js", "args": ["'${index}-${item}'"]}],
            }
        ]
        seen_list = []
        res_list = self._run(
            ["batch", "--steps", json.dumps(list_plan)],
            handler=lambda ws, m, p, msg: (seen_list.append(p.get("expression")) or {"result": {"value": p.get("expression")}}) if m == "Runtime.evaluate" else {},
        )
        self.assertTrue(res_list["ok"])
        self.assertEqual(res_list["steps"][0]["iterations"], 3)
        self.assertEqual(seen_list, ["'0-alpha'", "'1-beta'", "'2-gamma'"])

        # 5. var list: JSON array and comma-separated
        var_plan = [
            {
                "foreach": "${ITEMS}",
                "do": [{"cmd": "js", "args": ["'${index}:${item}'"]}],
            }
        ]
        seen_json_var = []
        res_vj = self._run(
            ["batch", "--steps", json.dumps(var_plan), "--var", 'ITEMS=["one","two"]'],
            handler=lambda ws, m, p, msg: (seen_json_var.append(p.get("expression")) or {"result": {"value": p.get("expression")}}) if m == "Runtime.evaluate" else {},
        )
        self.assertTrue(res_vj["ok"])
        self.assertEqual(seen_json_var, ["'0-one'".replace("-", ":"), "'1:two'"])

        seen_comma_var = []
        res_vc = self._run(
            ["batch", "--steps", json.dumps(var_plan), "--var", "ITEMS=red, green , blue"],
            handler=lambda ws, m, p, msg: (seen_comma_var.append(p.get("expression")) or {"result": {"value": p.get("expression")}}) if m == "Runtime.evaluate" else {},
        )
        self.assertTrue(res_vc["ok"])
        self.assertEqual(res_vc["steps"][0]["iterations"], 3)
        self.assertEqual(seen_comma_var, ["'0:red'", "'1:green'", "'2:blue'"])

    def test_max_caps_depth_limit_and_banned_cmds_nested(self):
        # foreach max 51 rejected with exit 2
        fe_over = [{"foreach": 'list:["a"]', "max": 51, "do": [{"cmd": "find", "args": ["Submit"]}]}]
        r1 = self._run(["batch", "--steps", json.dumps(fe_over)], expect_exit=2)
        self.assertFalse(r1["ok"])
        self.assertIn("50", r1["error"])

        # while max 21 rejected with exit 2
        wh_over = [{"while": "prev_ok", "max": 21, "do": [{"cmd": "find", "args": ["Submit"]}]}]
        r2 = self._run(["batch", "--steps", json.dumps(wh_over)], expect_exit=2)
        self.assertFalse(r2["ok"])
        self.assertIn("20", r2["error"])

        # foreach max=2 slices 4 items to 2
        hb._write_json(hb._snap_path(), make_snap())
        fe_slice = [{"foreach": 'list:["a","b","c","d"]', "max": 2, "do": [{"cmd": "find", "args": ["Submit"]}]}]
        r_slice = self._run(["batch", "--steps", json.dumps(fe_slice)])
        self.assertTrue(r_slice["ok"])
        self.assertEqual(r_slice["steps"][0]["iterations"], 2)

        # Depth 3 allowed: top(0) -> if(0->1) -> foreach(1->2) -> if(2->3) -> find(3)
        depth3 = [{
            "if": "var_set:GO",
            "then": [{
                "foreach": 'list:["Submit"]',
                "do": [{
                    "if": "var_set:GO",
                    "then": [{"cmd": "find", "args": ["${item}"]}],
                }],
            }],
        }]
        r_d3 = self._run(["batch", "--steps", json.dumps(depth3), "--var", "GO=1"])
        self.assertTrue(r_d3["ok"])
        self.assertEqual(r_d3["steps"][-1]["depth"], 3)

        # Depth 4 rejected before execution with exit 2
        depth4 = [{
            "if": "var_set:GO",
            "then": [{
                "foreach": 'list:["Submit"]',
                "do": [{
                    "if": "var_set:GO",
                    "then": [{
                        "while": "var_set:GO",
                        "do": [{"cmd": "find", "args": ["${item}"]}],
                    }],
                }],
            }],
        }]
        r_d4 = self._run(["batch", "--steps", json.dumps(depth4), "--var", "GO=1"], expect_exit=2)
        self.assertFalse(r_d4["ok"])

        # Banned commands nested inside control flow rejected with exit 2 before execution
        for banned in ({"cmd": "batch", "args": ["p.json"]}, {"cmd": "plan", "args": ["list"]}, {"cmd": "record", "args": ["start", "x"]}):
            bad_nested = [{"if": "prev_ok", "then": [banned]}]
            r_ban = self._run(["batch", "--steps", json.dumps(bad_nested)], expect_exit=2)
            self.assertFalse(r_ban["ok"])

    def test_executed_substep_budget_guard(self):
        hb._write_json(hb._snap_path(), make_snap())
        # 20 iterations * 26 sub-steps = 520 > 500 -> triggers budget guard at 501st sub-step
        items = [str(i) for i in range(20)]
        do_steps = [{"cmd": "find", "args": ["Submit"]} for _ in range(26)]
        plan = [{"foreach": f"list:{json.dumps(items)}", "do": do_steps}]
        res = self._run(["batch", "--steps", json.dumps(plan)], expect_exit=1)
        self.assertFalse(res["ok"])
        self.assertEqual(res["failed_step"], 1)
        self.assertIn("budget", res["reason"].lower())
        self.assertIn("500", res["reason"])

    def test_continue_on_error_inside_iterations(self):
        hb._write_json(hb._snap_path(), make_snap())

        # Case A: continue_on_error on foreach continues across failing iterations
        plan_outer_coe = [{
            "foreach": 'list:["e999","e1"]',
            "continue_on_error": True,
            "do": [
                {"cmd": "attr", "args": ["${item}", "href"]},
                {"cmd": "find", "args": ["Submit"]},
            ],
        }]
        res_a = self._run(
            ["batch", "--steps", json.dumps(plan_outer_coe)],
            handler=lambda ws, m, p, msg: {"result": {"value": {"found": True, "present": True, "value": "https://example.com/checkboxes"}}} if m == "Runtime.evaluate" else {},
            expect_exit=1,
        )
        self.assertFalse(res_a["ok"])
        self.assertEqual(res_a["failed_step"], 1)
        self.assertEqual(res_a["steps"][0]["iterations"], 2)
        self.assertEqual(res_a["steps"][0]["failed_iteration"], 1)
        # Iteration 1 stopped at failing attr; iteration 2 ran both attr and find
        iter1_steps = [s for s in res_a["steps"] if s.get("iteration") == 1]
        iter2_steps = [s for s in res_a["steps"] if s.get("iteration") == 2]
        self.assertEqual(len(iter1_steps), 1)
        self.assertFalse(iter1_steps[0]["ok"])
        self.assertEqual(len(iter2_steps), 2)
        self.assertTrue(all(s["ok"] for s in iter2_steps))

        # Case B: continue_on_error inside iteration continues within iteration, stops foreach on iteration 1
        plan_inner_coe = [{
            "foreach": 'list:["e999","e1"]',
            "do": [
                {"cmd": "click", "args": ["${item}"], "continue_on_error": True},
                {"cmd": "find", "args": ["Submit"]},
            ],
        }]
        res_b = self._run(["batch", "--steps", json.dumps(plan_inner_coe)], expect_exit=1)
        self.assertFalse(res_b["ok"])
        self.assertEqual(res_b["steps"][0]["iterations"], 1)
        self.assertEqual(res_b["steps"][0]["failed_iteration"], 1)
        self.assertFalse(res_b["steps"][1]["ok"])
        self.assertTrue(res_b["steps"][2]["ok"])  # second step of iteration 1 ran

    def test_while_bounded_early_stop_zero_iters_and_capped(self):
        hb._write_json(hb._snap_path(), make_snap())

        # Early stop after 2 iterations
        checks = iter([True, True, False])
        with mock.patch.object(hb, "_batch_eval_live_state", side_effect=lambda **kw: {"url": "", "title": "", "text": "Wait" if next(checks) else "Done"}):
            res_early = self._run(["batch", "--steps", json.dumps([
                {"while": "page_not_contains:Done", "max": 5, "do": [{"cmd": "find", "args": ["Submit"]}]}
            ])])
        self.assertTrue(res_early["ok"])
        self.assertEqual(res_early["steps"][0]["iterations"], 2)
        self.assertFalse(res_early["steps"][0]["capped"])

        # Capped at max=3 with ok=True, capped=True
        with mock.patch.object(hb, "_batch_eval_live_state", return_value={"url": "", "title": "", "text": "Always"}):
            res_cap = self._run(["batch", "--steps", json.dumps([
                {"while": "page_not_contains:ZZZ", "max": 3, "do": [{"cmd": "find", "args": ["Submit"]}]}
            ])])
        self.assertTrue(res_cap["ok"])
        self.assertEqual(res_cap["steps"][0]["iterations"], 3)
        self.assertTrue(res_cap["steps"][0]["capped"])

    def test_dry_run_expanded_tree_and_secret_redaction(self):
        plan = [
            {"cmd": "navigate", "args": ["https://example.com/"]},
            {
                "if": "var_is:API_TOKEN=${API_TOKEN}",
                "then": [
                    {
                        "foreach": "links",
                        "filter": "/items",
                        "max": 10,
                        "do": [
                            {"cmd": "fill", "args": ["@Token", "${API_TOKEN}"]},
                            {"cmd": "navigate", "args": ["${item.href}"]},
                        ],
                    }
                ],
                "else": [
                    {
                        "while": "page_not_contains:Done",
                        "max": 3,
                        "do": [{"cmd": "find", "args": ["${index:-0}"]}],
                    }
                ],
            },
        ]
        dry = self._run(["batch", "--steps", json.dumps(plan), "--var", "API_TOKEN=super_secret_99", "--dry-run"])
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dry_run"])
        self.assertNotIn("super_secret_99", json.dumps(dry))
        if_node = dry["steps"][1]
        self.assertEqual(if_node["cmd"], "if")
        self.assertEqual(if_node["if"], "var_is:API_TOKEN=***")
        self.assertTrue(if_node["dynamic"])
        fe_node = if_node["then"][0]
        self.assertEqual(fe_node["cmd"], "foreach")
        self.assertEqual(fe_node["depth"], 1)
        self.assertTrue(fe_node["dynamic"])
        self.assertEqual(fe_node["do"][0]["args"], ["@Token", "***"])
        self.assertEqual(fe_node["do"][0]["depth"], 2)
        self.assertEqual(fe_node["do"][1]["args"], ["${item.href}"])
        wh_node = if_node["else"][0]
        self.assertEqual(wh_node["cmd"], "while")
        self.assertEqual(wh_node["depth"], 1)
        self.assertTrue(wh_node["dynamic"])


if __name__ == "__main__":
    unittest.main()
