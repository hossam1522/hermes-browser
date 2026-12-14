"""Environment configuration, state paths, and JSON state persistence."""
import json
import os
import urllib.parse
from pathlib import Path


CDP = os.environ.get("HB_CDP", "http://127.0.0.1:9224").rstrip("/")
PORT = urllib.parse.urlparse(CDP).port or 9224
STATE = Path(os.environ.get("HB_STATE", Path.home() / ".cache" / "hermes-browser" / str(PORT)))
STATE.mkdir(parents=True, exist_ok=True)
SNAP = STATE / "snapshot.json"
ACTIVE = STATE / "active.json"
_INIT_STATE = STATE
_INIT_SNAP = SNAP
_INIT_ACTIVE = ACTIVE


def _state_dir():
    return STATE


def _snap_path():
    if STATE != _INIT_STATE and SNAP == _INIT_SNAP:
        return STATE / "snapshot.json"
    return SNAP


def _active_path():
    if STATE != _INIT_STATE and ACTIVE == _INIT_ACTIVE:
        return STATE / "active.json"
    return ACTIVE


def _frame_path():
    return _state_dir() / "frame.json"


def _config_path():
    return _state_dir() / "config.json"


def _emulate_path():
    return _state_dir() / "emulate.json"


def _net_path():
    return _state_dir() / f"net-{PORT}.jsonl"


def _net_config_path():
    return _state_dir() / "net_config.json"


def _console_path():
    return _state_dir() / "console.jsonl"


def _collector_path():
    return _state_dir() / "collector.json"


def _records_dir():
    return _state_dir() / "records"


def _record_active_path():
    return _records_dir() / ".active"


def _plans_dir():
    return _state_dir() / "plans"


def _trace_active_path():
    return _state_dir() / "trace_active.json"


def _ax_path():
    return _state_dir() / "ax.json"


def _default_downloads_dir():
    return _state_dir() / "downloads"


def _downloads_dir(cfg=None, create=False):
    cfg = cfg if cfg is not None else load_config()
    d = (cfg.get("downloads") or {}).get("dir")
    p = Path(d) if d else _default_downloads_dir()
    if create:
        p.mkdir(parents=True, exist_ok=True)
    return p


def clear_ax():
    p = _ax_path()
    if p.exists():
        p.unlink()


def _read_json(path, default):
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False))


def load_active():
    return _read_json(_active_path(), {})


def save_active(target_id, index):
    _write_json(_active_path(), {"targetId": target_id, "index": index})


def clear_active():
    p = _active_path()
    if p.exists():
        p.unlink()


def load_frame():
    return _read_json(_frame_path(), {})


def save_frame(target_id, frame_id, url="", name=""):
    _write_json(_frame_path(), {"targetId": target_id, "frameId": frame_id, "url": url, "name": name})


def clear_frame():
    p = _frame_path()
    if p.exists():
        p.unlink()


def load_config():
    cfg = _read_json(_config_path(), {})
    if "dialog" not in cfg:
        cfg["dialog"] = "ignore"
    return cfg


def save_config(cfg):
    _write_json(_config_path(), cfg)
