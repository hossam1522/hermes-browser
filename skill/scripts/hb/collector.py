"""Collector JSONL helpers, RPC client, lifecycle management, and cmd__collector."""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import cdp as _cdp
from .cdp import page_id, resolve_active
from .state import (
    CDP,
    _collector_path,
    _read_json,
    _state_dir,
    _write_json,
)

_RING_CAP = 500


def _read_jsonl(path):
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out


def _write_jsonl_atomic(path, items):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    content = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items)
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def _collector_rpc(info, payload, timeout=15.0):
    port = int(info["port"])
    token = info["token"]
    req = dict(payload)
    req["token"] = token
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall((json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf += chunk
            if b"\n" in buf:
                break
    line = buf.decode("utf-8", errors="replace").splitlines()[0]
    return json.loads(line)


def _collector_try_request(payload, timeout=5.0):
    info = _read_json(_collector_path(), {})
    if not info or not info.get("port") or not info.get("token"):
        return None
    try:
        return _collector_rpc(info, payload, timeout=timeout)
    except Exception:
        return None


def _collector_stop_if_target(tid):
    info = _read_json(_collector_path(), {})
    if info and info.get("targetId") == tid:
        _collector_try_request({"cmd": "stop"}, timeout=2.0)


def _ensure_collector(target):
    info = _read_json(_collector_path(), {})
    if info and info.get("port") and info.get("token"):
        try:
            res = _collector_rpc(info, {"cmd": "ping"}, timeout=1.5)
            if res.get("ok"):
                return info
        except Exception:
            pass
    # Spawn detached collector process
    log_path = _state_dir() / "collector.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "ab") as log_f:
        subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve().parent.parent / "hb.py"),
                "_collector",
                "--ws",
                target["webSocketDebuggerUrl"],
                "--target-id",
                page_id(target),
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log_f,
            env={**os.environ, "HB_CDP": CDP, "HB_STATE": str(_state_dir())},
        )
    deadline = time.time() + 5.0
    while time.time() < deadline:
        info = _read_json(_collector_path(), {})
        if info and info.get("port") and info.get("token"):
            try:
                res = _collector_rpc(info, {"cmd": "ping"}, timeout=1.0)
                if res.get("ok"):
                    return info
            except Exception:
                pass
        time.sleep(0.05)
    raise SystemExit("no se pudo iniciar el collector en segundo plano")


def _collector_sync_emulation(hold_ops, keep=True):
    if not keep:
        _collector_try_request({"cmd": "configure", "emulation": hold_ops, "keep_emulation": False})
        return
    ps = _cdp.pages()
    _, target = resolve_active(ps)
    info = _ensure_collector(target)
    _collector_rpc(info, {
        "cmd": "configure",
        "targetId": page_id(target),
        "ws_url": target["webSocketDebuggerUrl"],
        "emulation": hold_ops,
        "keep_emulation": True,
    })


def cmd__collector(args):
    from .collector_daemon import CollectorDaemon  # break cycle: collector -> collector_daemon

    cp = _collector_path()
    ws_target = {"webSocketDebuggerUrl": args.ws}
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    srv.setblocking(False)
    srv_port = srv.getsockname()[1]

    with _cdp.ws_connect(ws_target) as ws:
        daemon = CollectorDaemon(ws, target_id=args.target_id, ws_url=args.ws)

        def write_meta():
            _write_json(cp, {
                "pid": os.getpid(),
                "port": srv_port,
                "token": daemon.token,
                "targetId": daemon.target_id,
                "ws_url": daemon.ws_url,
                "net": daemon.net,
                "console": daemon.console,
                "bodies": daemon.bodies,
                "tracing": daemon.tracing,
                "emulation": bool(daemon.emulation_ops),
                "downloads_dir": daemon.downloads_dir,
            })

        write_meta()
        try:
            while daemon.running:
                # 1. Drain CDP events
                for _ in range(50):
                    try:
                        raw = daemon.ws.recv(timeout=0.05)
                        m = json.loads(raw)
                        if "id" not in m and "method" in m:
                            daemon.handle_event(m)
                    except (TimeoutError, IndexError):
                        break
                    except Exception as e:
                        if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                            break
                        daemon.running = False
                        break
                if daemon.browser_ws is not None:
                    for _ in range(50):
                        try:
                            raw = daemon.browser_ws.recv(timeout=0.01)
                            m = json.loads(raw)
                            if "id" not in m and "method" in m:
                                daemon.handle_event(m)
                        except (TimeoutError, IndexError):
                            break
                        except Exception as e:
                            if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                                break
                            try:
                                daemon.browser_ws.close()
                            except Exception:
                                pass
                            daemon.browser_ws = None
                            break
                if not daemon.running:
                    break
                # 2. Accept IPC requests
                while True:
                    try:
                        conn, _ = srv.accept()
                    except BlockingIOError:
                        break
                    with conn:
                        conn.settimeout(5.0)
                        data = b""
                        while b"\n" not in data:
                            ch = conn.recv(65536)
                            if not ch:
                                break
                            data += ch
                        if not data:
                            continue
                        try:
                            req = json.loads(data.decode("utf-8", errors="replace").splitlines()[0])
                            if req.get("token") != daemon.token:
                                resp = {"ok": False, "error": "unauthorized"}
                            else:
                                resp = daemon.handle_ipc(req)
                                write_meta()
                        except Exception as e:
                            resp = {"ok": False, "error": str(e)}
                        conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            if daemon.browser_ws is not None:
                try:
                    daemon.browser_ws.close()
                except Exception:
                    pass
            try:
                srv.close()
            except Exception:
                pass
            if cp.exists():
                try:
                    cur = _read_json(cp, {})
                    if cur.get("pid") == os.getpid():
                        cp.unlink()
                except Exception:
                    pass


def _collector_status():
    res = _collector_try_request({"cmd": "ping"}, timeout=0.8)
    return res if isinstance(res, dict) and res.get("ok") else None
