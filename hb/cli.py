"""CLI argument parser, command dispatch, and recording tee wrapper."""
import argparse
import io
import json
import sys
import time

from . import (
    ax,
    cmds_batch,
    cmds_console,
    cmds_frames,
    cmds_interact,
    cmds_nav,
    cmds_net,
    cmds_page,
    collector,
    downloads,
    emulate,
    meta,
    perf,
    plans,
    record,
    route,
    storage,
    touch,
)
from .batchvars import _REF_RE
from .record import _TeeStream, _active_record_name, _record_extract_summary
from .refs import _ref_attrs_for_parsed
from .state import _read_json, _records_dir, _snap_path


def _build_parser():
    p = argparse.ArgumentParser(prog="hb", description="Hermes browser CLI (CDP, refs estables)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sn = sub.add_parser("snapshot")
    sn.add_argument("--full", action="store_true")

    t = sub.add_parser("text")
    t.add_argument("--chars", type=int, default=6000)
    t.add_argument("--selector", default=None)

    ck = sub.add_parser("click"); ck.add_argument("ref")
    ty = sub.add_parser("type"); ty.add_argument("ref"); ty.add_argument("text"); ty.add_argument("--clear", action="store_true")
    fl = sub.add_parser("fill"); fl.add_argument("ref"); fl.add_argument("text")
    ch = sub.add_parser("check"); ch.add_argument("ref")
    uch = sub.add_parser("uncheck"); uch.add_argument("ref")
    se = sub.add_parser("select"); se.add_argument("ref"); se.add_argument("text")
    for act in (ck, ty, fl, ch, uch, se):
        act.add_argument("--wait-text", default=None)
        act.add_argument("--wait-selector", default=None)
        act.add_argument("--timeout", type=float, default=15.0)

    op = sub.add_parser("options"); op.add_argument("ref")
    cs = sub.add_parser("choose"); cs.add_argument("ref"); cs.add_argument("value")

    pr = sub.add_parser("press"); pr.add_argument("ref"); pr.add_argument("key"); pr.add_argument("--mod", action="append", default=[])
    pk = sub.add_parser("presskey"); pk.add_argument("key"); pk.add_argument("--mod", action="append", default=[])

    hv = sub.add_parser("hover"); hv.add_argument("ref"); hv.add_argument("--screenshot", nargs="?", const="__AUTO__", default="")
    sr = sub.add_parser("scroll"); sr.add_argument("target"); sr.add_argument("dy", nargs="?", default=None)
    dr = sub.add_parser("drag"); dr.add_argument("ref_a"); dr.add_argument("ref_b")

    sub.add_parser("frames")
    fr = sub.add_parser("frame"); fr.add_argument("target")
    dg = sub.add_parser("dialog"); dg.add_argument("action", choices=["accept", "dismiss"]); dg.add_argument("prompt_text", nargs="?", default=None)
    cf = sub.add_parser("config"); cf.add_argument("key", nargs="?", default=None); cf.add_argument("value", nargs="?", default=None)

    up = sub.add_parser("upload"); up.add_argument("ref"); up.add_argument("files", nargs="+")
    jf = sub.add_parser("jsfile"); jf.add_argument("path")
    co = sub.add_parser("cookies"); co.add_argument("--show-values", action="store_true")
    cos = sub.add_parser("cookie-set"); cos.add_argument("name"); cos.add_argument("value")
    cos.add_argument("--domain", default=""); cos.add_argument("--path", default="/")
    cos.add_argument("--secure", action="store_true"); cos.add_argument("--http-only", action="store_true")
    cos.add_argument("--expires", type=float, default=None)

    rl = sub.add_parser("reload"); rl.add_argument("--hard", action="store_true")
    sub.add_parser("back")
    sub.add_parser("forward")
    vp = sub.add_parser("viewport"); vp.add_argument("width"); vp.add_argument("height", nargs="?", default=None)
    vp.add_argument("--scale", type=float, default=1.0); vp.add_argument("--mobile", action="store_true")

    nv = sub.add_parser("navigate"); nv.add_argument("url"); nv.add_argument("--settle", action="store_true")
    fd = sub.add_parser("find"); fd.add_argument("query")
    js = sub.add_parser("js"); js.add_argument("expr")
    sc = sub.add_parser("screenshot"); sc.add_argument("--out", default=""); sc.add_argument("--full", action="store_true")
    sub.add_parser("tabs")
    tb = sub.add_parser("tab"); tb.add_argument("target")
    nt = sub.add_parser("newtab"); nt.add_argument("url", nargs="?", default="about:blank")
    ct = sub.add_parser("closetab"); ct.add_argument("target", nargs="?", default=None)

    wt = sub.add_parser("wait")
    wt.add_argument("kind", choices=["selector", "text", "load", "url", "netidle"])
    wt.add_argument("value", nargs="?", default=None)
    wt.add_argument("--timeout", type=float, default=15.0)
    wt.add_argument("--any", action="store_true")
    wt.add_argument("--quiet-ms", type=int, default=500)

    pdf_p = sub.add_parser("pdf")
    pdf_p.add_argument("--out", default="")
    pdf_p.add_argument("--landscape", action="store_true")
    pdf_p.add_argument("--no-background", action="store_true")
    pdf_p.add_argument("--format", default="Letter")
    pdf_p.add_argument("--scale", type=float, default=1.0)
    pdf_p.add_argument("--margin-top-mm", type=float, default=None)
    pdf_p.add_argument("--margin-bottom-mm", type=float, default=None)
    pdf_p.add_argument("--margin-left-mm", type=float, default=None)
    pdf_p.add_argument("--margin-right-mm", type=float, default=None)

    em_p = sub.add_parser("emulate")
    em_p.add_argument("action")
    em_p.add_argument("rest", nargs=argparse.REMAINDER)

    net_p = sub.add_parser("net")
    net_sub = net_p.add_subparsers(dest="net_cmd", required=True)
    net_sub.add_parser("start")
    net_sub.add_parser("stop")
    net_ls = net_sub.add_parser("list")
    net_ls.add_argument("--filter", default="")
    net_ls.add_argument("--type", default="")
    net_ls.add_argument("--limit", type=int, default=50)
    net_sub.add_parser("clear")
    net_bd_cfg = net_sub.add_parser("bodies")
    net_bd_cfg.add_argument("mode", nargs="?", choices=["on", "off"], default=None)
    net_bd = net_sub.add_parser("body")
    net_bd.add_argument("request_id")

    con_p = sub.add_parser("console")
    con_p.add_argument("action", nargs="?", choices=["start", "stop", "list", "clear"], default="list")
    con_p.add_argument("--limit", type=int, default=50)
    con_p.add_argument("--clear", action="store_true")

    rec_p = sub.add_parser("record")
    rec_sub = rec_p.add_subparsers(dest="record_cmd", required=True)
    rec_st = rec_sub.add_parser("start"); rec_st.add_argument("name", nargs="?", default=None)
    rec_sp = rec_sub.add_parser("stop"); rec_sp.add_argument("name", nargs="?", default=None)
    rec_sub.add_parser("list")
    rec_rp = rec_sub.add_parser("replay"); rec_rp.add_argument("target"); rec_rp.add_argument("--dry-run", action="store_true")

    tr_p = sub.add_parser("trace")
    tr_p.add_argument("action", choices=["start", "stop"])
    tr_p.add_argument("--categories", default="devtools.timeline")
    tr_p.add_argument("--out", default="")

    lk_p = sub.add_parser("links"); lk_p.add_argument("--same-host", action="store_true")
    sub.add_parser("images")
    sub.add_parser("meta")
    at_p = sub.add_parser("attr"); at_p.add_argument("ref"); at_p.add_argument("attr")

    dl_p = sub.add_parser("download")
    dl_p.add_argument("target")
    dl_p.add_argument("value", nargs="?", default=None)
    dl_p.add_argument("--timeout", type=float, default=10.0)

    dls_p = sub.add_parser("downloads")
    dls_p.add_argument("--dir", default="")
    dls_p.add_argument("--limit", type=int, default=50)

    st_p = sub.add_parser("storage")
    st_sub = st_p.add_subparsers(dest="storage_cmd")
    st_g = st_sub.add_parser("get"); st_g.add_argument("area", choices=["local", "session"]); st_g.add_argument("key"); st_g.add_argument("--show", action="store_true")
    st_s = st_sub.add_parser("set"); st_s.add_argument("area", choices=["local", "session"]); st_s.add_argument("key"); st_s.add_argument("value")
    st_d = st_sub.add_parser("del"); st_d.add_argument("area", choices=["local", "session"]); st_d.add_argument("key")
    st_c = st_sub.add_parser("clear"); st_c.add_argument("area", choices=["local", "session", "all"])
    st_ex = st_sub.add_parser("export"); st_ex.add_argument("--out", default=""); st_ex.add_argument("--show-values", action="store_true")
    st_im = st_sub.add_parser("import"); st_im.add_argument("path"); st_im.add_argument("--show", action="store_true")
    st_idb = st_sub.add_parser("idb"); st_idb.add_argument("target", nargs="?", default="list")

    tp_p = sub.add_parser("tap"); tp_p.add_argument("ref")
    tp_p.add_argument("--wait-text", default=None); tp_p.add_argument("--wait-selector", default=None); tp_p.add_argument("--timeout", type=float, default=15.0)
    tm_p = sub.add_parser("touchmove"); tm_p.add_argument("ref_a"); tm_p.add_argument("ref_b")
    swp_p = sub.add_parser("swipe"); swp_p.add_argument("ref"); swp_p.add_argument("direction", choices=["left", "right", "up", "down"]); swp_p.add_argument("px", nargs="?", type=float, default=200.0)
    ts_p = sub.add_parser("touchscreen"); ts_p.add_argument("mode", choices=["on", "off", "status"])

    pm_p = sub.add_parser("printmedia"); pm_p.add_argument("action", choices=["screen", "print", "clear", "status"])
    th_p = sub.add_parser("throttle"); th_p.add_argument("profile", choices=["none", "slow4g", "cpu4x", "clear", "status"])

    ax_p = sub.add_parser("ax"); ax_p.add_argument("--root", default=None)
    axf_p = sub.add_parser("axfind"); axf_p.add_argument("query"); axf_p.add_argument("--live", action="store_true")

    ca_p = sub.add_parser("cache"); ca_p.add_argument("action", choices=["clear"])
    sub.add_parser("perf")
    sub.add_parser("sw")
    pmn_p = sub.add_parser("permission"); pmn_p.add_argument("name"); pmn_p.add_argument("action", choices=["grant", "deny", "prompt", "reset"]); pmn_p.add_argument("--origin", default="")

    col_p = sub.add_parser("_collector")
    col_p.add_argument("--ws", required=True)
    col_p.add_argument("--target-id", default="")

    bt_p = sub.add_parser("batch")
    bt_p.add_argument("source", nargs="?", default=None)
    bt_p.add_argument("--steps", default=None)
    bt_p.add_argument("--from-record", dest="from_record", default=None)
    bt_p.add_argument("--var", action="append", default=[], dest="vars_cli")
    bt_p.add_argument("--vars-file", default=None, dest="vars_file")
    bt_p.add_argument("--env", action="store_true", dest="use_env")
    bt_p.add_argument("--dry-run", action="store_true")
    bt_p.add_argument("--heal", action="store_true")
    bt_p.add_argument("--timeout", type=float, default=120.0)

    pl_p = sub.add_parser("plan")
    pl_sub = pl_p.add_subparsers(dest="plan_cmd", required=True)
    pl_sv = pl_sub.add_parser("save"); pl_sv.add_argument("name"); pl_sv.add_argument("source")
    pl_sub.add_parser("list")
    pl_sh = pl_sub.add_parser("show"); pl_sh.add_argument("name")
    pl_rn = pl_sub.add_parser("run")
    pl_rn.add_argument("name")
    pl_rn.add_argument("--var", action="append", default=[], dest="vars_cli")
    pl_rn.add_argument("--vars-file", default=None, dest="vars_file")
    pl_rn.add_argument("--env", action="store_true", dest="use_env")
    pl_rn.add_argument("--dry-run", action="store_true")
    pl_rn.add_argument("--heal", action="store_true")
    pl_rn.add_argument("--timeout", type=float, default=120.0)
    pl_rm = pl_sub.add_parser("rm"); pl_rm.add_argument("name")
    pl_sr = pl_sub.add_parser("save-record"); pl_sr.add_argument("name"); pl_sr.add_argument("record")

    rt_p = sub.add_parser("route")
    rt_p.add_argument("task", nargs="+")

    dispatch = {
        "snapshot": cmds_interact.cmd_snapshot,
        "text": cmds_interact.cmd_text,
        "click": cmds_interact.cmd_click,
        "type": cmds_interact.cmd_type,
        "fill": cmds_interact.cmd_fill,
        "check": cmds_interact.cmd_check,
        "uncheck": cmds_interact.cmd_uncheck,
        "options": cmds_interact.cmd_options,
        "choose": cmds_interact.cmd_choose,
        "select": cmds_interact.cmd_select,
        "press": cmds_interact.cmd_press,
        "presskey": cmds_interact.cmd_presskey,
        "hover": cmds_interact.cmd_hover,
        "scroll": cmds_interact.cmd_scroll,
        "drag": cmds_interact.cmd_drag,
        "frames": cmds_frames.cmd_frames,
        "frame": cmds_frames.cmd_frame,
        "dialog": cmds_frames.cmd_dialog,
        "config": cmds_frames.cmd_config,
        "upload": cmds_frames.cmd_upload,
        "jsfile": cmds_frames.cmd_jsfile,
        "cookies": cmds_page.cmd_cookies,
        "cookie-set": cmds_page.cmd_cookie_set,
        "reload": cmds_nav.cmd_reload,
        "back": cmds_nav.cmd_back,
        "forward": cmds_nav.cmd_forward,
        "viewport": cmds_page.cmd_viewport,
        "navigate": cmds_nav.cmd_navigate,
        "find": cmds_nav.cmd_find,
        "js": cmds_nav.cmd_js,
        "screenshot": cmds_nav.cmd_screenshot,
        "tabs": cmds_nav.cmd_tabs,
        "tab": cmds_nav.cmd_tab,
        "newtab": cmds_nav.cmd_newtab,
        "closetab": cmds_nav.cmd_closetab,
        "wait": cmds_nav.cmd_wait,
        "pdf": cmds_page.cmd_pdf,
        "emulate": emulate.cmd_emulate,
        "net": cmds_net.cmd_net,
        "console": cmds_console.cmd_console,
        "record": record.cmd_record,
        "trace": record.cmd_trace,
        "links": meta.cmd_links,
        "images": meta.cmd_images,
        "meta": meta.cmd_meta,
        "attr": meta.cmd_attr,
        "download": downloads.cmd_download,
        "downloads": downloads.cmd_downloads,
        "storage": storage.cmd_storage,
        "tap": touch.cmd_tap,
        "touchmove": touch.cmd_touchmove,
        "swipe": touch.cmd_swipe,
        "touchscreen": touch.cmd_touchscreen,
        "printmedia": emulate.cmd_printmedia,
        "throttle": emulate.cmd_throttle,
        "ax": ax.cmd_ax,
        "axfind": ax.cmd_axfind,
        "cache": perf.cmd_cache,
        "perf": perf.cmd_perf,
        "sw": perf.cmd_sw,
        "permission": perf.cmd_permission,
        "_collector": collector.cmd__collector,
        "batch": cmds_batch.cmd_batch,
        "plan": plans.cmd_plan,
        "route": route.cmd_route,
    }
    return p, sub, dispatch


def _record_pre_ref_meta(args):
    ref_attrs = _ref_attrs_for_parsed(args)
    if not ref_attrs:
        return None
    ref_val = getattr(args, ref_attrs[0], None)
    if not isinstance(ref_val, str) or not _REF_RE.match(ref_val):
        return None
    snap = _read_json(_snap_path(), {})
    if not snap:
        return None
    for el in snap.get("elements") or []:
        if isinstance(el, dict) and el.get("ref") == ref_val:
            meta = {}
            if isinstance(el.get("name"), str) and el["name"].strip():
                meta["name"] = el["name"].strip()
            if isinstance(el.get("role"), str) and el["role"].strip():
                meta["role"] = el["role"].strip()
            elif isinstance(el.get("tag"), str) and el["tag"].strip():
                meta["role"] = el["tag"].strip()
            return meta or None
    return None


def main():
    p, _, dispatch = _build_parser()
    args = p.parse_args()

    rec_name = _active_record_name() if args.cmd not in ("record", "_collector") else None
    if not rec_name:
        dispatch[args.cmd](args)
        return

    pre_meta = _record_pre_ref_meta(args)
    t0 = time.monotonic()
    rec_buf = io.StringIO()
    orig_stdout = sys.stdout
    sys.stdout = _TeeStream(orig_stdout, rec_buf)
    exit_code = 0
    try:
        dispatch[args.cmd](args)
    except SystemExit as e:
        exit_code = e.code if isinstance(e.code, int) else 1
        raise
    except Exception:
        exit_code = 1
        raise
    finally:
        sys.stdout = orig_stdout
        ms = int(round((time.monotonic() - t0) * 1000))
        rec_summary = _record_extract_summary(rec_buf.getvalue(), exit_code)
        if pre_meta:
            for mk, mv in pre_meta.items():
                if mk not in rec_summary:
                    rec_summary[mk] = mv
        entry = {
            "ts": round(time.time(), 3),
            "argv": list(sys.argv[1:]),
            "summary": rec_summary,
            "ms": ms,
        }
        if args.cmd == "batch" or (args.cmd == "plan" and getattr(args, "plan_cmd", None) == "run"):
            entry["cmd"] = "batch"
            entry["steps"] = rec_summary.get("steps", 0)
        rec_file = _records_dir() / f"{rec_name}.jsonl"
        rec_file.parent.mkdir(parents=True, exist_ok=True)
        with rec_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
