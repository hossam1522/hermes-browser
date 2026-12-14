"""Batch command handler (cmd_batch)."""
import json
import sys
from pathlib import Path

from .batch import _batch_steps_from_record
from .batchexec import _execute_batch
from .batchvars import _batch_err


def cmd_batch(args):
    sources = sum(1 for x in (args.steps, args.source, args.from_record) if x is not None)
    if sources > 1:
        _batch_err("usa solo uno de: <file.json>/'-', --steps, o --from-record")
    if sources == 0:
        _batch_err("indica <file.json>, '-' para stdin, --steps '<json>', o --from-record <name>")
    if args.timeout <= 0:
        _batch_err("--timeout debe ser mayor que 0")

    from_record_path = None
    stdin_used = False
    if args.from_record is not None:
        raw_steps, rec_file = _batch_steps_from_record(args.from_record)
        from_record_path = str(rec_file)
    else:
        if args.steps is not None:
            raw_text = args.steps
        elif args.source == "-":
            if getattr(args, "vars_file", None) == "-":
                _batch_err("no se puede usar '-' para el plan y --vars-file a la vez")
            stdin_used = True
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

    _execute_batch(args, raw_steps, from_record_path=from_record_path, stdin_used=stdin_used)
