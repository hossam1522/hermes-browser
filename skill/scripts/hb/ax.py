"""Accessibility tree flattening, retrieval, and search commands."""
import json
import sys

from .input import with_page
from .snapshot import _find_el_js, find_el, load_snap
from .state import _ax_path, _read_json, _write_json


def _ax_val(field):
    if isinstance(field, dict):
        return field.get("value")
    return field


def _flatten_ax_nodes(raw_nodes, root_backend_id=None, cap=400):
    """Flatten Accessibility.getFullAXTree nodes, skipping ignored and unnamed generic nodes."""
    if not raw_nodes:
        return [], False
    by_id = {}
    for n in raw_nodes:
        nid = n.get("nodeId")
        if nid is not None:
            by_id[str(nid)] = n

    start_node = None
    if root_backend_id is not None:
        for n in raw_nodes:
            if n.get("backendDOMNodeId") == root_backend_id:
                start_node = n
                break
        if start_node is None:
            return [], False
    else:
        child_set = {str(cid) for n in raw_nodes for cid in (n.get("childIds") or [])}
        for n in raw_nodes:
            if str(n.get("nodeId")) not in child_set:
                start_node = n
                break
        if start_node is None:
            start_node = raw_nodes[0]

    has_hierarchy = any(n.get("childIds") for n in raw_nodes)
    out = []
    truncated = False
    visited = set()

    def _keep_entry(n):
        role = str(_ax_val(n.get("role")) or "")
        name = str(_ax_val(n.get("name")) or "").strip()
        if n.get("ignored") or role == "InlineTextBox":
            return False, role, name
        if role in ("generic", "none", "GenericContainer", "Ignored", "") and not name:
            return False, role, name
        return True, role, name

    if not has_hierarchy and root_backend_id is None:
        for n in raw_nodes:
            keep, role, name = _keep_entry(n)
            if not keep:
                continue
            if len(out) >= cap:
                truncated = True
                break
            ent = {"nodeId": str(n.get("nodeId", "")), "role": role, "name": name}
            val = _ax_val(n.get("value"))
            if val not in (None, ""):
                ent["value"] = val
            out.append(ent)
        return out, truncated

    def walk(node):
        nonlocal truncated
        nid = str(node.get("nodeId", ""))
        if nid in visited:
            return []
        visited.add(nid)
        keep, role, name = _keep_entry(node)
        if keep:
            if len(out) >= cap:
                truncated = True
                return []
            ent = {"nodeId": nid, "role": role, "name": name}
            val = _ax_val(node.get("value"))
            if val not in (None, ""):
                ent["value"] = val
            out.append(ent)
            kept_children = []
            for cid in node.get("childIds") or []:
                ch = by_id.get(str(cid))
                if ch is not None:
                    kept_children.extend(walk(ch))
            if kept_children:
                ent["children_refs"] = kept_children
            return [nid]
        kept_up = []
        for cid in node.get("childIds") or []:
            ch = by_id.get(str(cid))
            if ch is not None:
                kept_up.extend(walk(ch))
        return kept_up

    walk(start_node)
    return out, truncated


def _fetch_ax_tree(c, root_ref=None):
    root_bnid = None
    if root_ref:
        snap = load_snap()
        el = find_el(snap, root_ref)
        c.send("DOM.enable")
        obj = c.ev(_find_el_js(el), return_by_value=False)
        obj_id = (obj or {}).get("objectId")
        if not obj_id:
            raise SystemExit(f"elemento no encontrado en DOM para {root_ref}")
        desc = c.send("DOM.describeNode", {"objectId": obj_id})
        root_bnid = (desc.get("node") or {}).get("backendNodeId")
        if not root_bnid:
            raise SystemExit(f"no se pudo obtener backendNodeId para {root_ref}")
    try:
        c.send("Accessibility.enable")
    except Exception:
        pass
    res = c.send("Accessibility.getFullAXTree")
    raw_nodes = res.get("nodes") or []
    nodes, truncated = _flatten_ax_nodes(raw_nodes, root_backend_id=root_bnid, cap=400)
    try:
        meta = c.ev("({title: document.title || '', url: location.href || ''})") or {}
    except Exception:
        meta = {}
    return {
        "title": meta.get("title", ""),
        "url": meta.get("url", ""),
        "count": len(nodes),
        "truncated": truncated,
        "nodes": nodes,
    }


def cmd_ax(args):
    def f(c):
        try:
            payload = _fetch_ax_tree(c, root_ref=args.root)
        except SystemExit:
            raise
        except Exception as e:
            print(json.dumps({
                "ok": False,
                "error": str(e),
                "fallback": "Usa `hb snapshot` para vista DOM interactiva",
            }, ensure_ascii=False))
            sys.exit(1)
        if args.root:
            payload["root"] = args.root
        _write_json(_ax_path(), payload)
        print(json.dumps(payload, ensure_ascii=False))
    with_page(f)


def cmd_axfind(args):
    ax_p = _ax_path()
    data = None
    if ax_p.exists() and not getattr(args, "live", False):
        data = _read_json(ax_p, {})
    if not data or not isinstance(data.get("nodes"), list):
        def f(c):
            return _fetch_ax_tree(c)
        try:
            data = with_page(f)
        except Exception as e:
            print(json.dumps({
                "ok": False,
                "query": args.query,
                "error": str(e),
                "fallback": "Usa `hb find` tras `hb snapshot` para vista DOM interactiva",
            }, ensure_ascii=False))
            sys.exit(1)
        _write_json(ax_p, data)
    q = args.query.lower()
    hits = [n for n in data.get("nodes", []) if q in str(n.get("name") or "").lower()]
    print(json.dumps({
        "query": args.query,
        "count": len(hits),
        "nodes": hits,
    }, ensure_ascii=False))
