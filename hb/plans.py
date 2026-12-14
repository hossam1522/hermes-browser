"""Named reusable plan library commands (save, list, show, run, rm, save-record)."""
import json
import sys
from pathlib import Path

from .batch import _batch_parse_steps, _batch_steps_from_record
from .batch_validate import _batch_preflight_vars
from .batchexec import _execute_batch
from .batchvars import _batch_err, _validate_plan_name
from .state import _plans_dir


def _save_validated_plan(name, raw_steps, extra=None):
    """Validate template syntax + dry step checks and write plan to STATE/plans/<name>.json."""
    _validate_plan_name(name)
    _batch_preflight_vars(raw_steps, {}, set(), allow_missing=True)
    from .cli import _build_parser  # break cycle: plans -> cli
    parser, sub, _ = _build_parser()
    _batch_parse_steps(raw_steps, parser, sub, vars_map={}, placeholder_missing="1")

    pdir = _plans_dir()
    pdir.mkdir(parents=True, exist_ok=True)
    dest = pdir / f"{name}.json"
    dest.write_text(json.dumps(raw_steps, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    out = {
        "ok": True,
        "saved": name,
        "path": str(dest),
        "steps": len(raw_steps),
        "bytes": dest.stat().st_size,
        **(extra or {}),
    }
    print(json.dumps(out, ensure_ascii=False))


def cmd_plan(args):
    subcmd = args.plan_cmd
    pdir = _plans_dir()

    if subcmd == "save":
        _validate_plan_name(args.name)
        if args.source == "-":
            raw_text = sys.stdin.read()
        else:
            src_path = Path(args.source)
            if not src_path.is_file():
                _batch_err(f"archivo no encontrado: {args.source}")
            raw_text = src_path.read_text(encoding="utf-8")
        try:
            raw_steps = json.loads(raw_text)
        except json.JSONDecodeError as e:
            _batch_err(f"JSON invalido: {e}")
        _save_validated_plan(args.name, raw_steps)
        return

    if subcmd == "save-record":
        _validate_plan_name(args.name)
        raw_steps, rec_file = _batch_steps_from_record(args.record)
        _save_validated_plan(args.name, raw_steps, extra={"from_record": str(rec_file)})
        return

    if subcmd == "list":
        items = []
        if pdir.is_dir():
            for p in sorted(pdir.glob("*.json")):
                try:
                    st = p.stat()
                    data = json.loads(p.read_text(encoding="utf-8"))
                    step_count = len(data) if isinstance(data, list) else None
                except Exception:
                    st = p.stat()
                    step_count = None
                items.append({
                    "name": p.stem,
                    "steps": step_count,
                    "bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                })
        print(json.dumps({"ok": True, "count": len(items), "plans": items}, ensure_ascii=False))
        return

    if subcmd == "show":
        name = _validate_plan_name(args.name)
        plan_file = pdir / f"{name}.json"
        if not plan_file.is_file():
            _batch_err(f"plan no encontrado: {name}")
        try:
            data = json.loads(plan_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            _batch_err(f"plan '{name}' tiene JSON invalido: {e}")
        steps_count = len(data) if isinstance(data, list) else None
        print(json.dumps({
            "ok": True,
            "name": name,
            "path": str(plan_file),
            "steps": steps_count,
            "bytes": plan_file.stat().st_size,
            "plan": data,
        }, ensure_ascii=False))
        return

    if subcmd == "run":
        name = _validate_plan_name(args.name)
        if args.timeout <= 0:
            _batch_err("--timeout debe ser mayor que 0")
        plan_file = pdir / f"{name}.json"
        if not plan_file.is_file():
            _batch_err(f"plan no encontrado: {name}")
        try:
            raw_steps = json.loads(plan_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            _batch_err(f"plan '{name}' tiene JSON invalido: {e}")
        _execute_batch(args, raw_steps, from_record_path=None, stdin_used=False)
        return

    if subcmd == "rm":
        name = _validate_plan_name(args.name)
        plan_file = pdir / f"{name}.json"
        if not plan_file.is_file():
            _batch_err(f"plan no encontrado: {name}")
        plan_file.unlink()
        print(json.dumps({"ok": True, "removed": name, "path": str(plan_file)}, ensure_ascii=False))
        return
