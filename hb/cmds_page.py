"""Cookies, viewport override, and PDF export commands."""
import base64
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

from .input import with_page
from .snapshot import do_snapshot
from .state import _emulate_path, _read_json, _state_dir


def cmd_cookies(args):
    def f(c):
        url = c.ev_top("location.href") or ""
        res = c.send("Network.getCookies", {"urls": [url]} if url else {})
        raw = res.get("cookies") or []
        out_cookies = []
        for ck in raw:
            val = str(ck.get("value", ""))
            entry = {
                "name": ck.get("name", ""),
                "domain": ck.get("domain", ""),
                "path": ck.get("path", ""),
                "expires": ck.get("expires", -1),
                "httpOnly": bool(ck.get("httpOnly")),
                "secure": bool(ck.get("secure")),
                "value_length": len(val),
            }
            if args.show_values:
                entry["value"] = val
            out_cookies.append(entry)
        print(json.dumps({"url": url, "count": len(out_cookies), "cookies": out_cookies}, ensure_ascii=False))
    with_page(f, use_frame=False)


def cmd_cookie_set(args):
    def f(c):
        url = c.ev_top("location.href") or ""
        parsed = urllib.parse.urlparse(url)
        domain = args.domain or parsed.hostname or ""
        params = {
            "name": args.name,
            "value": args.value,
            "path": args.path,
            "secure": bool(args.secure),
            "httpOnly": bool(args.http_only),
        }
        if domain:
            params["domain"] = domain
        elif url:
            params["url"] = url
        if args.expires is not None:
            params["expires"] = args.expires
        res = c.send("Network.setCookie", params)
        ok = bool(res.get("success", True))
        out = {"ok": ok, "name": args.name, "domain": domain, "path": args.path, "value_length": len(args.value)}
        print(json.dumps(out, ensure_ascii=False))
        if not ok:
            sys.exit(1)
    with_page(f, use_frame=False)


def cmd_viewport(args):
    def f(c):
        if args.width == "clear":
            c.send("Emulation.clearDeviceMetricsOverride")
            s = do_snapshot(c)
            print(json.dumps({"viewport": "default", "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
            return
        if args.height is None:
            raise SystemExit("uso: viewport <ancho> <alto> | viewport clear")
        try:
            w = int(args.width)
            h = int(args.height)
        except ValueError:
            raise SystemExit("ancho y alto deben ser enteros")
        c.send("Emulation.setDeviceMetricsOverride", {
            "width": w,
            "height": h,
            "deviceScaleFactor": args.scale,
            "mobile": bool(args.mobile),
        })
        s = do_snapshot(c)
        print(json.dumps({"viewport": {"width": w, "height": h, "mobile": bool(args.mobile)}, "title": s["title"], "url": s["url"], "count": s["count"]}, ensure_ascii=False))
    with_page(f)


PDF_FORMATS = {
    "letter": (8.5, 11.0, "Letter"),
    "a4": (8.27, 11.69, "A4"),
    "legal": (8.5, 14.0, "Legal"),
}


def cmd_pdf(args):
    fmt_key = (args.format or "Letter").strip().lower()
    if fmt_key not in PDF_FORMATS:
        raise SystemExit(f"formato PDF invalido: {args.format} (usa Letter|A4|Legal)")
    pw, ph, canonical_fmt = PDF_FORMATS[fmt_key]
    out_path = Path(args.out) if args.out else (_state_dir() / f"pdf-{int(time.time())}.pdf")
    params = {
        "landscape": bool(args.landscape),
        "printBackground": not bool(args.no_background),
        "scale": float(args.scale),
        "paperWidth": pw,
        "paperHeight": ph,
    }
    for arg_name, cdp_name in (
        ("margin_top_mm", "marginTop"),
        ("margin_bottom_mm", "marginBottom"),
        ("margin_left_mm", "marginLeft"),
        ("margin_right_mm", "marginRight"),
    ):
        val = getattr(args, arg_name, None)
        if val is not None:
            params[cdp_name] = round(float(val) / 25.4, 4)

    def f(c):
        st = _read_json(_emulate_path(), {})
        pm = st.get("printmedia")
        if pm in ("print", "screen"):
            try:
                c.send("Emulation.setEmulatedMedia", {"media": pm})
            except Exception:
                pass
        try:
            r = c.send("Page.printToPDF", params)
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            sys.exit(1)
        data_b64 = r.get("data") or ""
        raw = base64.b64decode(data_b64)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw)
        pages_cnt = len(re.findall(rb"/Type\s*/Page\b(?!s)", raw))
        out = {"ok": True, "path": str(out_path), "bytes": len(raw), "format": canonical_fmt}
        if pages_cnt > 0:
            out["pages"] = pages_cnt
        print(json.dumps(out, ensure_ascii=False))

    with_page(f, use_frame=False)
