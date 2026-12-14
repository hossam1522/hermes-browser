"""Snapshot/DOM metadata extraction commands: links, images, meta, attr."""
import json
import urllib.parse

from .input import with_page
from .snapshot import _find_el_js, do_snapshot, find_el, load_snap
from .state import _snap_path


def cmd_links(args):
    snap = load_snap()
    base_url = snap.get("url", "")
    base_host = urllib.parse.urlparse(base_url).netloc.lower()
    raw_links = snap.get("links")
    if raw_links is None:
        raw_links = [{"text": e.get("name", ""), "href": e.get("href", "")} for e in snap.get("elements", []) if e.get("tag") == "a" and e.get("href")]
    seen = set()
    out = []
    for item in raw_links:
        href = str(item.get("href") or "").strip()
        if not href:
            continue
        abs_href = urllib.parse.urljoin(base_url, href) if base_url else href
        if abs_href in seen:
            continue
        if args.same_host and base_host:
            link_host = urllib.parse.urlparse(abs_href).netloc.lower()
            if link_host and link_host != base_host:
                continue
        seen.add(abs_href)
        out.append({"text": str(item.get("text") or ""), "href": abs_href})
    print(json.dumps({"url": base_url, "count": len(out), "same_host": bool(args.same_host), "links": out}, ensure_ascii=False))


def cmd_images(args):
    snap = load_snap()
    raw_imgs = snap.get("images")
    if raw_imgs is None:
        raw_imgs = [
            {"alt": e.get("name", ""), "src": e.get("src", ""), "w": e.get("w", 0), "h": e.get("h", 0)}
            for e in snap.get("elements", [])
            if e.get("tag") == "img"
        ]
    imgs = [
        {"alt": str(i.get("alt") or ""), "src": str(i.get("src") or ""), "w": int(i.get("w") or 0), "h": int(i.get("h") or 0)}
        for i in raw_imgs
    ]
    print(json.dumps({"url": snap.get("url", ""), "count": len(imgs), "images": imgs}, ensure_ascii=False))


def cmd_meta(args):
    if _snap_path().exists():
        snap = load_snap()
        if isinstance(snap.get("meta"), dict):
            m = dict(snap["meta"])
            m.setdefault("url", snap.get("url", ""))
            print(json.dumps(m, ensure_ascii=False))
            return
        print(json.dumps({
            "url": snap.get("url", ""),
            "title": snap.get("title", ""),
            "description": "",
            "canonical": "",
            "lang": "",
            "og": {},
        }, ensure_ascii=False))
        return

    def f(c):
        s = do_snapshot(c)
        m = dict(s.get("meta") or {})
        m.setdefault("url", s.get("url", ""))
        print(json.dumps(m, ensure_ascii=False))
    with_page(f)


def cmd_attr(args):
    snap = load_snap()
    el = find_el(snap, args.ref)
    attr_json = json.dumps(args.attr)
    def f(c):
        find_js = _find_el_js(el)
        res = c.ev(f"(() => {{ const e = {find_js}; if (!e) return {{found: false}}; const v = e.getAttribute({attr_json}); return {{found: true, present: v !== null, value: v}}; }})()")
        if not isinstance(res, dict) or not res.get("found"):
            raise SystemExit(f"elemento no encontrado en DOM para {args.ref}")
        print(json.dumps({
            "ref": args.ref,
            "attr": args.attr,
            "present": bool(res.get("present")),
            "value": res.get("value"),
        }, ensure_ascii=False))
    with_page(f)
