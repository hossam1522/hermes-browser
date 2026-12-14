"""hermes-browser CLI: drive a persistent Chromium over CDP without the model writing code.

Commands print compact JSON. Refs (e1, e2...) are stable within a snapshot generation,
like Claude-in-Chrome element ids. CDP endpoint: HB_CDP env (default http://127.0.0.1:9224).
State: snapshot json in HB_STATE env (default ~/.cache/hermes-browser/<port>/).
"""
import importlib
import subprocess
import sys
import time
import types
import urllib.parse
import urllib.request

__version__ = "1.1.0"

_DELEGATED = {
    # state
    "CDP": "state",
    "PORT": "state",
    "STATE": "state",
    "SNAP": "state",
    "ACTIVE": "state",
    "_INIT_STATE": "state",
    "_INIT_SNAP": "state",
    "_INIT_ACTIVE": "state",
    "_state_dir": "state",
    "_snap_path": "state",
    "_active_path": "state",
    "_frame_path": "state",
    "_config_path": "state",
    "_emulate_path": "state",
    "_net_path": "state",
    "_net_config_path": "state",
    "_console_path": "state",
    "_collector_path": "state",
    "_records_dir": "state",
    "_record_active_path": "state",
    "_plans_dir": "state",
    "_trace_active_path": "state",
    "_ax_path": "state",
    "_default_downloads_dir": "state",
    "_downloads_dir": "state",
    "clear_ax": "state",
    "_read_json": "state",
    "_write_json": "state",
    "load_active": "state",
    "save_active": "state",
    "clear_active": "state",
    "load_frame": "state",
    "save_frame": "state",
    "clear_frame": "state",
    "load_config": "state",
    "save_config": "state",
    # cdp
    "http_json": "cdp",
    "pages": "cdp",
    "page_id": "cdp",
    "resolve_active": "cdp",
    "find_tab": "cdp",
    "create_tab": "cdp",
    "ws_connect": "cdp",
    "_browser_ws_url": "cdp",
    "with_browser": "cdp",
    "_apply_download_behavior": "cdp",
    "_REAL_PAGES": "cdp",
    "_REAL_WS_CONNECT": "cdp",
    "_is_real_runtime": "cdp",
    "DialogPendingError": "cdp",
    "CDPClient": "cdp",
    # snapshot / input
    "build_snap_js": "snapshot",
    "SNAP_JS": "snapshot",
    "wait_netidle": "snapshot",
    "wait_for": "snapshot",
    "wait_ready": "snapshot",
    "do_snapshot": "snapshot",
    "load_snap": "snapshot",
    "find_el": "snapshot",
    "click_xy": "input",
    "press_key": "input",
    "with_page": "input",
    # commands & helpers
    "cmd_navigate": "cmds_nav",
    "cmd_wait": "cmds_nav",
    "format_tabs": "cmds_nav",
    "cmd_snapshot": "cmds_interact",
    "_RING_CAP": "collector",
    "_read_jsonl": "collector",
    "CollectorDaemon": "collector_daemon",
    "_flatten_ax_nodes": "ax",
    "_resolve_symbolic_ref": "refs",
    "_resolve_symbolic_ref_detail": "refs",
    "_batch_eval_live_state": "batch_eval",
    "cmd_batch": "cmds_batch",
    "classify_route": "route",
    "cmd_route": "route",
    "_build_parser": "cli",
    "main": "cli",
}


class _HBModule(types.ModuleType):
    """Package module forwarding delegated symbols to their owning submodules."""

    def __getattr__(self, name):
        mod_name = _DELEGATED.get(name)
        if mod_name is not None:
            mod = importlib.import_module(f"{__name__}.{mod_name}")
            return getattr(mod, name)
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    def __setattr__(self, name, value):
        mod_name = _DELEGATED.get(name)
        if mod_name is not None:
            mod = importlib.import_module(f"{__name__}.{mod_name}")
            setattr(mod, name, value)
            return
        super().__setattr__(name, value)

    def __delattr__(self, name):
        mod_name = _DELEGATED.get(name)
        if mod_name is not None:
            mod = importlib.import_module(f"{__name__}.{mod_name}")
            delattr(mod, name)
            return
        super().__delattr__(name)


sys.modules[__name__].__class__ = _HBModule

__all__ = sorted(_DELEGATED) + ["__version__"]
