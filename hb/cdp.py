"""CDP HTTP/WebSocket transport, tab resolution, and CDPClient."""
import json
import time
import urllib.parse
import urllib.request

from .state import CDP, load_active, save_active


def http_json(path, data=None, timeout=10, method=None):
    url = CDP + path
    m = method or ("POST" if data is not None else "GET")
    req = urllib.request.Request(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json"},
        method=m,
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def pages():
    return [t for t in http_json("/json/list") if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]


def page_id(p):
    return p.get("id") or p.get("targetId") or ""


def resolve_active(ps, persist=True):
    """Resolve active page: targetId first, then index, then first page."""
    if not ps:
        raise SystemExit("no hay paginas abiertas en " + CDP)
    st = load_active()
    saved_id = st.get("targetId")
    saved_idx = st.get("index")
    chosen_idx, chosen = None, None
    if saved_id:
        for i, p in enumerate(ps):
            if page_id(p) == saved_id:
                chosen_idx, chosen = i, p
                break
    if chosen is None and isinstance(saved_idx, int) and not isinstance(saved_idx, bool) and 0 <= saved_idx < len(ps):
        chosen_idx, chosen = saved_idx, ps[saved_idx]
    if chosen is None:
        chosen_idx, chosen = 0, ps[0]
    cid = page_id(chosen)
    if persist and (st.get("targetId") != cid or st.get("index") != chosen_idx):
        save_active(cid, chosen_idx)
    return chosen_idx, chosen


def find_tab(ps, target):
    """Find a tab by exact targetId first, then by integer index."""
    for i, p in enumerate(ps):
        if page_id(p) == target:
            return i, p
    try:
        idx = int(target)
    except (TypeError, ValueError):
        idx = -1
    if 0 <= idx < len(ps):
        return idx, ps[idx]
    raise SystemExit(f"tab no encontrado: {target}")


def create_tab(url):
    """Create a new Chromium tab via PUT /json/new?url with GET fallback."""
    path = "/json/new?" + urllib.parse.quote(url, safe="")
    try:
        return http_json(path, method="PUT")
    except Exception:
        return http_json(path, method="GET")


def ws_connect(target):
    from websockets.sync.client import connect
    return connect(target["webSocketDebuggerUrl"], open_timeout=12, max_size=64 * 1024 * 1024)


def _browser_ws_url():
    ver = http_json("/json/version")
    url = (ver or {}).get("webSocketDebuggerUrl")
    if not url:
        raise RuntimeError("webSocketDebuggerUrl no disponible en /json/version")
    return url


def with_browser(fn):
    url = _browser_ws_url()
    with ws_connect({"webSocketDebuggerUrl": url}) as ws:
        c = CDPClient(ws)
        return fn(c)


def _apply_download_behavior(dl_dir, allow=True):
    def f(bc):
        if allow:
            bc.send("Browser.setDownloadBehavior", {
                "behavior": "allow",
                "downloadPath": str(dl_dir),
                "eventsEnabled": True,
            })
        else:
            bc.send("Browser.setDownloadBehavior", {"behavior": "default"})
    return with_browser(f)


_REAL_PAGES = pages
_REAL_WS_CONNECT = ws_connect


def _is_real_runtime():
    return pages is _REAL_PAGES and ws_connect is _REAL_WS_CONNECT


class DialogPendingError(RuntimeError):
    def __init__(self, dialog):
        self.dialog = dialog
        super().__init__(f"dialogo JS abierto ({dialog.get('type', '')}): {dialog.get('message', '')}")


class CDPClient:
    def __init__(self, ws, dialog_policy="ignore"):
        self.ws = ws
        self._id = 0
        self.contexts = {}        # frameId -> contextId (prefer isDefault)
        self.context_frames = {}  # contextId -> frameId
        self.dialogs_seen = []
        self.dialog_policy = dialog_policy
        self.pending_dialog = None
        self.inflight_requests = set()
        self.active_frame_id = None
        self.active_session_id = None
        self.attached_targets = {}  # targetId -> sessionId
        self.session_frames = {}    # sessionId -> frameId

    def _next_id(self):
        self._id += 1
        return self._id

    def _send_raw(self, method, params=None, session_id=None):
        mid = self._next_id()
        payload = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        self.ws.send(json.dumps(payload))
        return mid

    def _handle_event(self, m):
        method = m.get("method")
        params = m.get("params") or {}
        if method == "Runtime.executionContextCreated":
            ctx = params.get("context") or {}
            cid = ctx.get("id")
            aux = ctx.get("auxData") or {}
            fid = aux.get("frameId")
            is_default = bool(aux.get("isDefault"))
            if fid and cid is not None:
                if is_default or fid not in self.contexts:
                    self.contexts[fid] = cid
                self.context_frames[cid] = fid
        elif method == "Runtime.executionContextDestroyed":
            cid = params.get("executionContextId")
            fid = self.context_frames.pop(cid, None)
            if fid and self.contexts.get(fid) == cid:
                self.contexts.pop(fid, None)
        elif method == "Runtime.executionContextsCleared":
            if not m.get("sessionId"):
                self.contexts.clear()
                self.context_frames.clear()
        elif method == "Target.attachedToTarget":
            sid = params.get("sessionId")
            tinfo = params.get("targetInfo") or {}
            tid = tinfo.get("targetId")
            if sid and tid:
                self.attached_targets[tid] = sid
        elif method == "Page.javascriptDialogOpening":
            ev = {
                "type": params.get("type", ""),
                "message": params.get("message", ""),
                "url": params.get("url", ""),
                "defaultPrompt": params.get("defaultPrompt", ""),
                "action": self.dialog_policy,
                "handled": False,
            }
            if self.dialog_policy in ("accept", "dismiss"):
                self._send_raw(
                    "Page.handleJavaScriptDialog",
                    {"accept": self.dialog_policy == "accept"},
                    session_id=m.get("sessionId"),
                )
                ev["handled"] = True
                self.pending_dialog = None
            else:
                self.pending_dialog = ev
            self.dialogs_seen.append(ev)
        elif method == "Page.javascriptDialogClosed":
            self.pending_dialog = None
        elif method == "Network.requestWillBeSent":
            rid = params.get("requestId")
            if rid:
                self.inflight_requests.add(rid)
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            rid = params.get("requestId")
            if rid:
                self.inflight_requests.discard(rid)

    def send(self, method, params=None, session_id=None, timeout=30):
        mid = self._send_raw(method, params, session_id=session_id)
        while True:
            m = json.loads(self.ws.recv(timeout=timeout))
            if "id" not in m and "method" in m:
                self._handle_event(m)
                if method == "Runtime.evaluate" and self.pending_dialog is not None:
                    raise DialogPendingError(self.pending_dialog)
                continue
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result", {})

    def drain_events(self, timeout=0.05):
        while True:
            try:
                raw = self.ws.recv(timeout=timeout)
            except (TimeoutError, IndexError, EOFError, OSError):
                break
            except Exception as e:
                if "timeout" in type(e).__name__.lower() or "timed out" in str(e).lower():
                    break
                raise
            m = json.loads(raw)
            if "id" not in m and "method" in m:
                self._handle_event(m)

    def _eval_params(self, expr, return_by_value=True, frame_id=None, session_id=None):
        params = {"expression": expr, "returnByValue": return_by_value, "awaitPromise": True}
        sid = session_id if session_id is not None else self.active_session_id
        fid = frame_id if frame_id is not None else self.active_frame_id
        if sid is None and fid and fid in self.contexts:
            params["contextId"] = self.contexts[fid]
        return params, sid

    def ev(self, expr, return_by_value=True, frame_id=None, session_id=None):
        if self.pending_dialog is not None:
            raise DialogPendingError(self.pending_dialog)
        params, sid = self._eval_params(expr, return_by_value=return_by_value, frame_id=frame_id, session_id=session_id)
        r = self.send("Runtime.evaluate", params, session_id=sid)
        res = r.get("result", {})
        if "exceptionDetails" in r:
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return res.get("value") if return_by_value else res

    def ev_top(self, expr, return_by_value=True):
        if self.pending_dialog is not None:
            raise DialogPendingError(self.pending_dialog)
        r = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": return_by_value, "awaitPromise": True})
        res = r.get("result", {})
        if "exceptionDetails" in r:
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return res.get("value") if return_by_value else res
