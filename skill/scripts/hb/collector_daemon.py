"""Background collector daemon handling Network, Runtime/Log, Tracing, and Emulation."""
import json
import os
import secrets
import time
from pathlib import Path

from . import cdp as _cdp
from .cmds_console import _format_console_args, _trim_console_entries
from .cmds_net import _merge_net_entries, _net_bodies_enabled
from .collector import _RING_CAP, _read_jsonl, _write_jsonl_atomic
from .state import _console_path, _net_path, _state_dir


class CollectorDaemon:
    """Single background CDP collector handling Network, Runtime/Log, Tracing, and Emulation keepalive."""

    def __init__(self, ws, target_id="", ws_url=""):
        self.ws = ws
        self.target_id = target_id
        self.ws_url = ws_url
        self._id = 0
        self.net = False
        self.console = False
        self.bodies = _net_bodies_enabled()
        self.tracing = False
        self.emulation_ops = []
        self.trace_events = []
        self.trace_complete = False
        self.browser_ws = None
        self.downloads_dir = None
        self.download_events = {}
        self._net_lines = 0
        self._console_lines = 0
        self.running = True
        self.token = secrets.token_hex(16)

    def _next_id(self):
        self._id += 1
        return self._id

    def cdp_send(self, method, params=None, timeout=15):
        return self._ws_send(self.ws, method, params=params, timeout=timeout)

    def _ws_send(self, ws_obj, method, params=None, timeout=15):
        mid = self._next_id()
        ws_obj.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            rem = max(0.05, deadline - time.time())
            raw = ws_obj.recv(timeout=rem)
            m = json.loads(raw)
            if "id" not in m and "method" in m:
                self.handle_event(m)
                continue
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    def handle_event(self, m):
        method = m.get("method")
        params = m.get("params") or {}
        if self.net:
            ev = None
            if method == "Network.requestWillBeSent":
                req = params.get("request") or {}
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "request",
                    "requestId": params.get("requestId", ""),
                    "method": req.get("method", ""),
                    "url": req.get("url", ""),
                    "type": params.get("type", ""),
                }
            elif method == "Network.responseReceived":
                resp = params.get("response") or {}
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "response",
                    "requestId": params.get("requestId", ""),
                    "status": resp.get("status"),
                    "mime": resp.get("mimeType", ""),
                    "type": params.get("type", ""),
                }
            elif method == "Network.loadingFinished":
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "finished",
                    "requestId": params.get("requestId", ""),
                    "encodedDataLength": params.get("encodedDataLength", 0),
                }
            elif method == "Network.loadingFailed":
                ev = {
                    "ts": round(time.time(), 3),
                    "event": "failed",
                    "requestId": params.get("requestId", ""),
                    "errorText": params.get("errorText", ""),
                    "canceled": bool(params.get("canceled")),
                }
            if ev and ev.get("requestId"):
                np = _net_path()
                np.parent.mkdir(parents=True, exist_ok=True)
                with np.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
                self._net_lines += 1
                if self._net_lines > 800:
                    merged = _merge_net_entries(_read_jsonl(np), cap=_RING_CAP)
                    _write_jsonl_atomic(np, merged)
                    self._net_lines = len(merged)

        if self.console:
            cent = None
            if method == "Runtime.consoleAPICalled":
                frames = (params.get("stackTrace") or {}).get("callFrames") or []
                top = frames[0] if frames else {}
                cent = {
                    "ts": round(time.time(), 3),
                    "kind": "console",
                    "level": params.get("type", "log"),
                    "text": _format_console_args(params.get("args")),
                    "url": top.get("url", ""),
                    "line": top.get("lineNumber"),
                }
            elif method == "Runtime.exceptionThrown":
                ed = params.get("exceptionDetails") or {}
                exc = ed.get("exception") or {}
                msg = exc.get("description") or exc.get("value") or ed.get("text") or "Uncaught exception"
                cent = {
                    "ts": round(time.time(), 3),
                    "kind": "exception",
                    "level": "error",
                    "text": str(msg)[:2000],
                    "url": ed.get("url", ""),
                    "line": ed.get("lineNumber"),
                }
            elif method == "Log.entryAdded":
                ent = params.get("entry") or {}
                cent = {
                    "ts": round(time.time(), 3),
                    "kind": "log",
                    "level": ent.get("level", "info"),
                    "source": ent.get("source", ""),
                    "text": str(ent.get("text", ""))[:2000],
                    "url": ent.get("url", ""),
                    "line": ent.get("lineNumber"),
                }
            if cent is not None:
                cp = _console_path()
                cp.parent.mkdir(parents=True, exist_ok=True)
                with cp.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(cent, ensure_ascii=False) + "\n")
                self._console_lines += 1
                if self._console_lines > _RING_CAP:
                    trimmed = _trim_console_entries(_read_jsonl(cp), cap=_RING_CAP)
                    _write_jsonl_atomic(cp, trimmed)
                    self._console_lines = len(trimmed)

        if self.tracing:
            if method == "Tracing.dataCollected":
                vals = params.get("value") or []
                if isinstance(vals, list):
                    self.trace_events.extend(vals)
            elif method == "Tracing.tracingComplete":
                self.trace_complete = True

        if method == "Browser.downloadWillBegin":
            guid = params.get("guid") or ""
            if guid:
                self.download_events[guid] = {
                    "guid": guid,
                    "url": params.get("url", ""),
                    "suggestedFilename": params.get("suggestedFilename", ""),
                    "state": "inProgress",
                    "totalBytes": 0,
                    "receivedBytes": 0,
                }
        elif method == "Browser.downloadProgress":
            guid = params.get("guid") or ""
            if guid:
                ent = self.download_events.setdefault(guid, {"guid": guid})
                ent["state"] = params.get("state", ent.get("state", "inProgress"))
                ent["totalBytes"] = params.get("totalBytes", ent.get("totalBytes", 0))
                ent["receivedBytes"] = params.get("receivedBytes", ent.get("receivedBytes", 0))
                if params.get("filePath"):
                    ent["filePath"] = params.get("filePath")

    def _maybe_idle_stop(self):
        return not (self.net or self.console or self.tracing or bool(self.emulation_ops) or bool(self.downloads_dir))

    def _switch_target_if_needed(self, tid, ws_url):
        if not tid or tid == self.target_id or not ws_url:
            return
        try:
            self.ws.close()
        except Exception:
            pass
        self.ws = _cdp.ws_connect({"webSocketDebuggerUrl": ws_url})
        self.target_id = tid
        self.ws_url = ws_url
        if self.net:
            self.cdp_send("Network.enable")
        if self.console:
            self.cdp_send("Runtime.enable")
            try:
                self.cdp_send("Log.enable")
            except Exception:
                pass

    def handle_ipc(self, req):
        cmd = req.get("cmd")
        if cmd == "ping":
            return {
                "ok": True,
                "pid": os.getpid(),
                "targetId": self.target_id,
                "net": self.net,
                "console": self.console,
                "bodies": self.bodies,
                "tracing": self.tracing,
                "emulation": bool(self.emulation_ops),
            }
        if cmd == "configure":
            self._switch_target_if_needed(req.get("targetId"), req.get("ws_url"))
            if "net" in req and req["net"] is not None:
                want_net = bool(req["net"])
                if want_net and not self.net:
                    self.cdp_send("Network.enable")
                elif not want_net and self.net:
                    try:
                        self.cdp_send("Network.disable")
                    except Exception:
                        pass
                self.net = want_net
            if "console" in req and req["console"] is not None:
                want_con = bool(req["console"])
                if want_con and not self.console:
                    self.cdp_send("Runtime.enable")
                    try:
                        self.cdp_send("Log.enable")
                    except Exception:
                        pass
                self.console = want_con
            if "bodies" in req and req["bodies"] is not None:
                self.bodies = bool(req["bodies"])
            if req.get("clear_emulation"):
                from .emulate import _emulate_clear_cmds  # break cycle: collector_daemon -> emulate
                for m, prm, soft in _emulate_clear_cmds():
                    try:
                        self.cdp_send(m, prm)
                    except Exception:
                        if not soft:
                            raise
                self.emulation_ops = []
            if "emulation" in req and req["emulation"] is not None:
                ops = req["emulation"]
                for item in ops:
                    m, prm, soft = item[0], item[1], bool(item[2]) if len(item) > 2 else True
                    try:
                        self.cdp_send(m, prm)
                    except Exception:
                        if not soft:
                            raise
                self.emulation_ops = ops if req.get("keep_emulation", True) else []
            if "downloads_dir" in req and req["downloads_dir"] is not None:
                dl_dir = str(req["downloads_dir"])
                if dl_dir:
                    bws_url = req.get("browser_ws_url") or ""
                    if self.browser_ws is None and bws_url:
                        self.browser_ws = _cdp.ws_connect({"webSocketDebuggerUrl": bws_url})
                    if self.browser_ws is not None:
                        self._ws_send(self.browser_ws, "Browser.setDownloadBehavior", {
                            "behavior": "allow",
                            "downloadPath": dl_dir,
                            "eventsEnabled": True,
                        })
                    self.downloads_dir = dl_dir
                else:
                    if self.browser_ws is not None:
                        try:
                            self._ws_send(self.browser_ws, "Browser.setDownloadBehavior", {"behavior": "default"})
                        except Exception:
                            pass
                        try:
                            self.browser_ws.close()
                        except Exception:
                            pass
                        self.browser_ws = None
                    self.downloads_dir = None
            stopping = self._maybe_idle_stop()
            if stopping:
                self.running = False
            return {"ok": True, "net": self.net, "console": self.console, "bodies": self.bodies, "stopping": stopping}
        if cmd == "get_body":
            rid = req.get("requestId", "")
            try:
                res = self.cdp_send("Network.getResponseBody", {"requestId": rid})
                return {"ok": True, "body": res.get("body", ""), "base64Encoded": bool(res.get("base64Encoded"))}
            except Exception as e:
                return {"ok": False, "error": str(e)}
        if cmd == "clear_net":
            np = _net_path()
            if np.exists():
                np.write_text("", encoding="utf-8")
            self._net_lines = 0
            return {"ok": True}
        if cmd == "clear_console":
            cp = _console_path()
            if cp.exists():
                cp.write_text("", encoding="utf-8")
            self._console_lines = 0
            return {"ok": True}
        if cmd == "trace_start":
            self._switch_target_if_needed(req.get("targetId"), req.get("ws_url"))
            cats = req.get("categories") or "devtools.timeline"
            self.trace_events = []
            self.trace_complete = False
            self.cdp_send("Tracing.start", {"categories": cats})
            self.tracing = True
            return {"ok": True, "tracing": True, "categories": cats}
        if cmd == "trace_stop":
            if not self.tracing:
                return {"ok": False, "error": "no hay traza activa"}
            self.trace_complete = False
            self.cdp_send("Tracing.end")
            deadline = time.time() + 15.0
            while not self.trace_complete and time.time() < deadline:
                try:
                    raw = self.ws.recv(timeout=0.2)
                    m = json.loads(raw)
                    if "id" not in m and "method" in m:
                        self.handle_event(m)
                except Exception as e:
                    if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                        continue
                    break
            out_path = Path(req.get("out") or (_state_dir() / f"trace-{int(time.time())}.json"))
            out_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"traceEvents": self.trace_events}, ensure_ascii=False)
            out_path.write_text(payload, encoding="utf-8")
            ev_count = len(self.trace_events)
            self.trace_events = []
            self.tracing = False
            if self._maybe_idle_stop():
                self.running = False
            return {"ok": True, "path": str(out_path), "events": ev_count, "bytes": len(payload.encode("utf-8"))}
        if cmd == "get_downloads":
            return {"ok": True, "downloads": list(self.download_events.values())}
        if cmd == "clear_downloads":
            self.download_events.clear()
            return {"ok": True}
        if cmd == "stop":
            self.running = False
            return {"ok": True, "stopping": True}
        return {"ok": False, "error": f"comando collector desconocido: {cmd}"}
