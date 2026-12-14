"""Symbolic @ref auto-healing and recorded step conversion to symbolic tokens."""
from .batchvars import _BATCH_SINGLE_REF_CMDS, _REF_RE, _ROLE_HINT_RE
from .refs import (
    _FUZZY_THRESHOLD,
    _HEAL_MARGIN,
    _el_matches_role,
    _fuzzy_score,
    _norm_ref_text,
    _parse_symbolic_spec,
    _ref_attrs_for_parsed,
    _resolve_symbolic_ref_detail,
)
from .state import _read_json, _snap_path


def _heal_symbolic_ref(spec, snap):
    """Attempt unique-top fuzzy heal (score >= 0.72, margin >= 0.08 over second) for an unresolved @ref."""
    if not isinstance(spec, str) or not spec.startswith("@") or spec.startswith("@@"):
        return False, None, None
    if not isinstance(snap, dict) or not isinstance(snap.get("elements"), list):
        return False, None, None

    text_query, role_hint = _parse_symbolic_spec(spec)
    norm_query = _norm_ref_text(text_query.strip())
    if not norm_query:
        return False, None, None

    def _pick_from(pool):
        scored = []
        for idx, el in enumerate(pool):
            if not isinstance(el, dict) or not el.get("ref"):
                continue
            sc = _fuzzy_score(norm_query, el)
            if sc >= _FUZZY_THRESHOLD:
                scored.append((sc, 0 if el.get("visible", True) else 1, idx, el))
        if not scored:
            return None
        # Prefer visible candidates if any visible element meets the threshold.
        vis_scored = [t for t in scored if t[1] == 0]
        active = vis_scored if vis_scored else scored
        active.sort(key=lambda t: (-t[0], t[1], t[2]))
        top_score, _, _, top_el = active[0]
        if len(active) > 1 and (top_score - active[1][0]) < _HEAL_MARGIN:
            return None
        return top_el["ref"], round(top_score, 3)

    els = snap["elements"]
    picked = None
    if role_hint:
        role_els = [e for e in els if isinstance(e, dict) and _el_matches_role(e, role_hint)]
        picked = _pick_from(role_els)
        if picked is None:
            # Role-hint mismatch fallback: only heal if unfiltered pool has no role-filtered >= threshold hit
            # and unfiltered pool has a unique clear winner.
            has_role_hit = any(
                _fuzzy_score(norm_query, e) >= _FUZZY_THRESHOLD
                for e in role_els
            )
            if not has_role_hit:
                picked = _pick_from(els)
    else:
        picked = _pick_from(els)

    if picked is None:
        return False, None, None
    to_ref, score = picked
    return True, to_ref, {"from": spec, "to_ref": to_ref, "score": score}


def _heal_parsed_symbolic_refs(parsed):
    """Try healing unresolved @refs on a cloned Namespace; return (ok, healed_info, resolved_info)."""
    ref_attrs = _ref_attrs_for_parsed(parsed)
    snap = _read_json(_snap_path(), {})
    healed_info = None
    resolved_info = None

    for attr in ref_attrs:
        val = getattr(parsed, attr, None)
        if not isinstance(val, str) or not val.startswith("@"):
            continue
        ok, resolved, _err, rinfo = _resolve_symbolic_ref_detail(val, snap)
        if ok:
            setattr(parsed, attr, resolved)
            if resolved_info is None and rinfo is not None:
                resolved_info = rinfo
            continue
        hok, healed_ref, hinfo = _heal_symbolic_ref(val, snap)
        if not hok:
            return False, None, None
        setattr(parsed, attr, healed_ref)
        if healed_info is None:
            healed_info = hinfo

    if healed_info is None:
        return False, None, None

    ref_attr_set = set(ref_attrs)
    for k, v in vars(parsed).items():
        if k in ref_attr_set or k == "cmd":
            continue
        if isinstance(v, str) and v.startswith("@@"):
            setattr(parsed, k, "@" + v[2:])
    return True, healed_info, resolved_info


def _clean_role_hint(role):
    if not isinstance(role, str) or not role.strip():
        return ""
    base = role.strip().split("[", 1)[0].lower()
    return base if _ROLE_HINT_RE.match(base) else ""


def _record_symbolic_token(entry):
    if not isinstance(entry, dict):
        return None
    summary = entry.get("summary") if isinstance(entry.get("summary"), dict) else {}
    el_meta = entry.get("element") if isinstance(entry.get("element"), dict) else {}
    name = entry.get("name") or summary.get("name") or el_meta.get("name") or ""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not name or name.startswith("@"):
        return None
    role = entry.get("role") or summary.get("role") or el_meta.get("role") or el_meta.get("tag") or ""
    hint = _clean_role_hint(role)
    if "#" in name and not hint:
        return None
    return f"@{name}#{hint}" if hint else f"@{name}"


def _convert_record_args(cmd, raw_args, entry):
    sym = _record_symbolic_token(entry)
    args_out = list(raw_args)
    if not sym:
        return args_out

    if cmd in _BATCH_SINGLE_REF_CMDS:
        for i, a in enumerate(args_out):
            if _REF_RE.match(a):
                args_out[i] = sym
                break
    elif cmd == "scroll" and args_out and _REF_RE.match(args_out[0]) and len(args_out) == 1:
        args_out[0] = sym
    elif cmd == "download" and args_out and _REF_RE.match(args_out[0]):
        args_out[0] = sym
    elif cmd == "ax":
        for i, a in enumerate(args_out):
            if a == "--root" and i + 1 < len(args_out) and _REF_RE.match(args_out[i + 1]):
                args_out[i + 1] = sym
                break
            if a.startswith("--root=") and _REF_RE.match(a.split("=", 1)[1]):
                args_out[i] = f"--root={sym}"
                break
    return args_out
