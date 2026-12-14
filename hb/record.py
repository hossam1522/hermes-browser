"""Session command recording/replay, stdout tee stream, and Chrome tracing."""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import cdp as _cdp
from .cdp import page_id, resolve_active
from .collector import (
    _collector_rpc,
    _collector_try_request,
    _ensure_collector,
    _read_jsonl,
)
from .input import with_page
from .refs import _resolve_parsed_symbolic_refs
from .state import (
    CDP,
    _record_active_path,
    _records_dir,
    _state_dir,
    _trace_active_path,
    _write_json,
)


def _validate_rec_name(name):
    if not name or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
        raise SystemExit(f"nombre de grabacion invalido: {name}")
    return name


def _active_record_name():
    ap = _record_active_path()
    if not ap.exists():
        return None
    name = ap.read_text(encoding="utf-8").strip()
    return name or None


def _record_extract_summary(output_text, exit_code):
    summary = {"ok": exit_code == 0}
    lines = [ln.strip() for ln in (output_text or "").splitlines() if ln.strip()]
    if not lines:
        return summary
    last = lines[-1]
    try:
        obj = json.loads(last)
        if isinstance(obj, dict):
            if "ok" in obj:
                summary["ok"] = bool(obj["ok"]) and (exit_code == 0)
            for k in ("title", "url", "count", "error", "name", "role", "href"):
                if k in obj and obj[k] is not None and obj[k] != "":
                    summary[k] = obj[k]
            if isinstance(obj.get("steps"), list) and "failed_step" in obj:
                summary["cmd"] = "batch"
                summary["steps"] = len(obj["steps"])
            return summary
    except Exception:
        pass
    summary["output"] = last[:200]
    return summary


def cmd_record(args):
    subcmd = args.record_cmd
    rdir = _records_dir()
    rdir.mkdir(parents=True, exist_ok=True)
    ap = _record_active_path()

    if subcmd == "start":
        name = _validate_rec_name(args.name or f"rec-{int(time.time())}")
        ap.write_text(name, encoding="utf-8")
        rec_file = rdir / f"{name}.jsonl"
        if not rec_file.exists():
            rec_file.write_text("", encoding="utf-8")
        print(json.dumps({"ok": True, "recording": name, "path": str(rec_file)}, ensure_ascii=False))
        return

    if subcmd == "stop":
        cur = _active_record_name()
        if not cur:
            print(json.dumps({"ok": False, "error": "no hay grabacion activa"}, ensure_ascii=False))
            sys.exit(1)
        if args.name and args.name != cur:
            raise SystemExit(f"grabacion activa es '{cur}', no '{args.name}'")
        ap.unlink(missing_ok=True)
        rec_file = rdir / f"{cur}.jsonl"
        steps = _read_jsonl(rec_file)
        print(json.dumps({"ok": True, "stopped": cur, "steps": len(steps), "path": str(rec_file)}, ensure_ascii=False))
        return

    if subcmd == "list":
        cur = _active_record_name()
        items = []
        for p in sorted(rdir.glob("*.jsonl")):
            steps = _read_jsonl(p)
            items.append({
                "name": p.stem,
                "path": str(p),
                "steps": len(steps),
                "active": p.stem == cur,
                "mtime": int(p.stat().st_mtime),
            })
        print(json.dumps({"active": cur, "count": len(items), "records": items}, ensure_ascii=False))
        return

    if subcmd == "replay":
        cand = Path(args.target)
        if cand.is_file():
            rec_file = cand
        else:
            name = args.target[:-6] if args.target.endswith(".jsonl") else args.target
            _validate_rec_name(name)
            rec_file = rdir / f"{name}.jsonl"
        if not rec_file.is_file():
            raise SystemExit(f"grabacion no encontrada: {args.target}")
        steps = _read_jsonl(rec_file)
        plan = [{"step": i + 1, "argv": st.get("argv", [])} for i, st in enumerate(steps) if isinstance(st.get("argv"), list)]
        if args.dry_run:
            print(json.dumps({"dry_run": True, "path": str(rec_file), "steps": len(plan), "plan": plan}, ensure_ascii=False))
            return
        env = {**os.environ, "HB_CDP": CDP, "HB_STATE": str(_state_dir())}
        from .cli import _build_parser  # break cycle: record -> cli
        parser, _, _ = _build_parser()
        results = []
        all_ok = True
        for item in plan:
            step_argv = list(item["argv"])
            if step_argv:
                try:
                    parsed_step = parser.parse_args(step_argv)
                    sym_err = _resolve_parsed_symbolic_refs(parsed_step, step_argv)
                except SystemExit:
                    sym_err = None
                if sym_err is not None:
                    results.append({
                        "step": item["step"],
                        "argv": item["argv"],
                        "returncode": 1,
                        "summary": {"ok": False, **sym_err},
                    })
                    all_ok = False
                    break
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parent.parent / "hb.py"), *step_argv],
                capture_output=True,
                text=True,
                env=env,
            )
            summ = _record_extract_summary(proc.stdout, proc.returncode)
            results.append({"step": item["step"], "argv": item["argv"], "returncode": proc.returncode, "summary": summ})
            if proc.returncode != 0:
                all_ok = False
                break
        out = {"ok": all_ok, "path": str(rec_file), "executed": len(results), "total": len(plan), "results": results}
        print(json.dumps(out, ensure_ascii=False))
        if not all_ok:
            sys.exit(1)


def cmd_trace(args):
    action = args.action
    if action == "start":
        ps = _cdp.pages()
        _, target = resolve_active(ps)
        if _cdp._is_real_runtime():
            info = _ensure_collector(target)
            res = _collector_rpc(info, {
                "cmd": "trace_start",
                "targetId": page_id(target),
                "ws_url": target["webSocketDebuggerUrl"],
                "categories": args.categories,
            })
            if not res.get("ok"):
                print(json.dumps(res, ensure_ascii=False))
                sys.exit(1)
            print(json.dumps({"ok": True, "tracing": True, "categories": args.categories, "targetId": page_id(target)}, ensure_ascii=False))
        else:
            def f(c):
                c.send("Tracing.start", {"categories": args.categories})
                _write_json(_trace_active_path(), {"started_at": int(time.time()), "categories": args.categories})
                print(json.dumps({"ok": True, "tracing": True, "categories": args.categories, "targetId": page_id(target)}, ensure_ascii=False))
            with_page(f, use_frame=False)
        return

    if action == "stop":
        if _cdp._is_real_runtime():
            res = _collector_try_request({"cmd": "trace_stop", "out": args.out}, timeout=20.0)
            if not res or not res.get("ok"):
                print(json.dumps({"ok": False, "error": (res or {}).get("error", "no hay traza activa")}, ensure_ascii=False))
                sys.exit(1)
            print(json.dumps(res, ensure_ascii=False))
        else:
            def f(c):
                events = []
                done = False
                c._trace_orig_handle = c._handle_event

                def _cap_event(m):
                    nonlocal done
                    if m.get("method") == "Tracing.dataCollected":
                        vals = (m.get("params") or {}).get("value") or []
                        if isinstance(vals, list):
                            events.extend(vals)
                    elif m.get("method") == "Tracing.tracingComplete":
                        done = True
                    c._trace_orig_handle(m)

                c._handle_event = _cap_event
                c.send("Tracing.end")
                deadline = time.time() + 10.0
                while not done and time.time() < deadline:
                    try:
                        c.drain_events(timeout=0.05)
                    except Exception:
                        break
                out_path = Path(args.out) if args.out else (_state_dir() / f"trace-{int(time.time())}.json")
                out_path.parent.mkdir(parents=True, exist_ok=True)
                payload = json.dumps({"traceEvents": events}, ensure_ascii=False)
                out_path.write_text(payload, encoding="utf-8")
                tp = _trace_active_path()
                if tp.exists():
                    tp.unlink()
                print(json.dumps({"ok": True, "path": str(out_path), "events": len(events), "bytes": len(payload.encode("utf-8"))}, ensure_ascii=False))
            with_page(f, use_frame=False)


class _TeeStream:
    def __init__(self, orig, buf):
        self.orig = orig
        self.buf = buf

    def write(self, s):
        self.buf.write(s)
        return self.orig.write(s)

    def flush(self):
        self.orig.flush()
