"""Symbolic @ref resolution and fuzzy scoring against snapshot elements."""
import unicodedata
from difflib import SequenceMatcher

from .batchvars import (
    _BATCH_PAIR_REF_CMDS,
    _BATCH_SINGLE_REF_CMDS,
    _ROLE_HINT_RE,
)
from .state import _read_json, _snap_path


def _el_matches_role(el, role_hint):
    hint = (role_hint or "").strip().lower()
    if not hint:
        return True
    role = (el.get("role") or "").strip().lower()
    tag = (el.get("tag") or "").strip().lower()
    etype = (el.get("type") or "").strip().lower()
    if hint in (role, tag, etype):
        return True
    if role.startswith(hint + "[") or f"[{hint}]" in role:
        return True
    if hint == "textbox":
        return tag == "textarea" or (tag == "input" and etype in ("text", "email", "password", "search", "tel", "url", "number", ""))
    if hint == "button":
        return tag == "button" or role == "button" or (tag == "input" and etype in ("submit", "button", "reset"))
    if hint == "link":
        return tag == "a" or role == "link"
    if hint == "checkbox":
        return role == "checkbox" or (tag == "input" and etype == "checkbox")
    if hint == "radio":
        return role == "radio" or (tag == "input" and etype == "radio")
    return False


def _snap_candidate_names(snap, role_hint=None, limit=10):
    if not isinstance(snap, dict):
        return []
    els = snap.get("elements") or []
    if not isinstance(els, list):
        return []

    def collect(filtered):
        out = []
        seen = set()
        for el in sorted(filtered, key=lambda e: 0 if e.get("visible", True) else 1):
            nm = (el.get("name") or "").strip()
            if nm and nm not in seen:
                seen.add(nm)
                out.append(nm)
                if len(out) >= limit:
                    break
        return out

    if role_hint:
        role_els = [e for e in els if _el_matches_role(e, role_hint)]
        names = collect(role_els)
        if names:
            return names
    return collect(els)


_FUZZY_THRESHOLD = 0.72
_HEAL_MARGIN = 0.08
_ASSERT_NEEDLE_CAP = 80


def _norm_ref_text(text):
    """Lowercase and strip accents, whitespace, and punctuation for fuzzy matching."""
    if not isinstance(text, str):
        return ""
    norm = unicodedata.normalize("NFKD", text)
    stripped = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return "".join(ch.lower() for ch in stripped if ch.isalnum())


def _el_display_name(el):
    for k in ("name", "label", "placeholder", "id", "name_attr"):
        v = (el.get(k) or "").strip()
        if v:
            return v
    return ""


def _fuzzy_score(norm_query, el):
    """Return normalized SequenceMatcher ratio in [0.0, 1.0] against element name/fallback."""
    if not norm_query:
        return 0.0
    disp = _el_display_name(el)
    norm_disp = _norm_ref_text(disp)
    if not norm_disp:
        return 0.0
    return SequenceMatcher(None, norm_query, norm_disp).ratio()


def _snap_suggestions(snap, text_query, role_hint=None, limit=3):
    """Return top-N [{name, role, score}] suggestions sorted by fuzzy similarity."""
    if not isinstance(snap, dict) or not isinstance(snap.get("elements"), list):
        return []
    norm_query = _norm_ref_text(text_query)
    scored = []
    for idx, el in enumerate(snap["elements"]):
        if not isinstance(el, dict):
            continue
        disp = _el_display_name(el)
        if not disp:
            continue
        score = _fuzzy_score(norm_query, el)
        role_miss = 0 if (not role_hint or _el_matches_role(el, role_hint)) else 1
        vis_rank = 0 if el.get("visible", True) else 1
        scored.append((score, role_miss, vis_rank, idx, disp, el))
    scored.sort(key=lambda t: (-t[0], t[1], t[2], t[3]))
    out = []
    seen = set()
    for score, _rm, _vr, _idx, disp, el in scored:
        role = (el.get("role") or el.get("tag") or "").strip()
        key = (disp, role)
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": disp, "role": role, "score": round(score, 3)})
        if len(out) >= limit:
            break
    return out


def _parse_symbolic_spec(spec):
    """Parse '@text[#rolehint]' into (text_query, role_hint)."""
    raw_body = spec[1:]
    role_hint = None
    text_query = raw_body
    if "#" in raw_body:
        left, right = raw_body.rsplit("#", 1)
        if right and _ROLE_HINT_RE.match(right):
            text_query = left
            role_hint = right.lower()
    return text_query, role_hint


def _match_symbolic_tier(el, raw_query, needle, norm_needle):
    """Return (tier, meta) if `el` matches deterministically, else None."""
    raw_name = (el.get("name") or "").strip()
    name_val = raw_name.lower()
    norm_name = _norm_ref_text(raw_name)
    raw_alts = [
        (el.get(k) or "").strip()
        for k in ("label", "placeholder", "id", "name_attr")
        if (el.get(k) or "").strip()
    ]
    alt_vals = [a.lower() for a in raw_alts]
    norm_alts = [_norm_ref_text(a) for a in raw_alts]

    if raw_name == raw_query:
        return 0, "exact"
    if name_val == needle:
        return 1, "ci"
    if needle in name_val:
        return 2, "substring"
    if any(a == raw_query for a in raw_alts):
        return 3, "exact"
    if any(a == needle for a in alt_vals):
        return 4, "ci"
    if any(needle in a for a in alt_vals):
        return 5, "substring"
    if norm_needle and norm_name == norm_needle:
        return 6, "fuzzy"
    if norm_needle and norm_name and norm_needle in norm_name:
        return 7, "fuzzy"
    if norm_needle and any(na == norm_needle for na in norm_alts if na):
        return 8, "fuzzy"
    if norm_needle and any(norm_needle in na for na in norm_alts if na):
        return 9, "fuzzy"
    return None


def _resolve_symbolic_ref_detail(spec, snap):
    """Resolve '@text' / '@text#rolehint' with metadata, or return error + suggestions."""
    if not isinstance(spec, str):
        return True, spec, None, None
    if spec.startswith("@@"):
        return True, "@" + spec[2:], None, None
    if not spec.startswith("@"):
        return True, spec, None, None

    text_query, role_hint = _parse_symbolic_spec(spec)
    raw_query = text_query.strip()
    needle = raw_query.lower()
    norm_needle = _norm_ref_text(raw_query)

    if not needle:
        return False, None, {
            "error": f"symbolic ref not found: {spec}",
            "candidates": _snap_candidate_names(snap, role_hint),
            "suggestions": _snap_suggestions(snap, raw_query, role_hint),
        }, None

    if not isinstance(snap, dict) or not isinstance(snap.get("elements"), list):
        return False, None, {"error": f"symbolic ref not found: {spec}", "candidates": [], "suggestions": []}, None

    matches = []
    for idx, el in enumerate(snap["elements"]):
        if not isinstance(el, dict):
            continue
        if role_hint and not _el_matches_role(el, role_hint):
            continue
        hit = _match_symbolic_tier(el, raw_query, needle, norm_needle)
        if hit is None:
            continue
        tier, meta = hit
        vis_rank = 0 if el.get("visible", True) else 1
        matches.append((vis_rank, tier, idx, el, meta))

    if not matches and role_hint:
        unfiltered = []
        for idx, el in enumerate(snap["elements"]):
            if not isinstance(el, dict):
                continue
            hit = _match_symbolic_tier(el, raw_query, needle, norm_needle)
            if hit is None:
                continue
            tier, _meta = hit
            vis_rank = 0 if el.get("visible", True) else 1
            unfiltered.append((vis_rank, tier, idx, el, "fuzzy-role-relaxed"))
        if unfiltered:
            unfiltered.sort(key=lambda t: (t[0], t[1], t[2]))
            best_key = (unfiltered[0][0], unfiltered[0][1])
            top_tier = [t for t in unfiltered if (t[0], t[1]) == best_key]
            if len(top_tier) == 1:
                matches = top_tier

    if not matches:
        return False, None, {
            "error": f"symbolic ref not found: {spec}",
            "candidates": _snap_candidate_names(snap, role_hint),
            "suggestions": _snap_suggestions(snap, raw_query, role_hint),
        }, None

    matches.sort(key=lambda t: (t[0], t[1], t[2]))
    best_el = matches[0][3]
    best_meta = matches[0][4]
    ref_val = best_el.get("ref")
    if not ref_val:
        return False, None, {
            "error": f"symbolic ref not found: {spec}",
            "candidates": _snap_candidate_names(snap, role_hint),
            "suggestions": _snap_suggestions(snap, raw_query, role_hint),
        }, None
    resolved_info = {
        "arg": spec,
        "meta": best_meta,
        "ref": ref_val,
        "name": _el_display_name(best_el),
    }
    return True, ref_val, None, resolved_info


def _resolve_symbolic_ref(spec, snap):
    """Resolve '@text' / '@text#rolehint' against snapshot elements, or unescape '@@literal'."""
    ok, ref_val, err, _info = _resolve_symbolic_ref_detail(spec, snap)
    return ok, ref_val, err


def _ref_attrs_for_parsed(parsed):
    cmd = getattr(parsed, "cmd", None)
    if cmd in _BATCH_SINGLE_REF_CMDS:
        return ["ref"]
    if cmd in _BATCH_PAIR_REF_CMDS:
        return ["ref_a", "ref_b"]
    if cmd == "scroll" and getattr(parsed, "dy", None) is None and getattr(parsed, "target", None) not in ("top", "bottom", None):
        return ["target"]
    if cmd == "download" and getattr(parsed, "target", None) not in ("dir", None):
        return ["target"]
    if cmd == "ax" and getattr(parsed, "root", None) is not None:
        return ["root"]
    return []


def _resolve_parsed_symbolic_refs_detail(parsed, arg_list=None):
    """Resolve symbolic @refs on `parsed` and return (err, first_resolved_info)."""
    ref_attrs = _ref_attrs_for_parsed(parsed)
    needs_snap = any(
        isinstance(getattr(parsed, attr, None), str)
        and getattr(parsed, attr).startswith("@")
        and not getattr(parsed, attr).startswith("@@")
        for attr in ref_attrs
    )
    snap = _read_json(_snap_path(), {}) if needs_snap else None
    first_resolved = None

    for attr in ref_attrs:
        val = getattr(parsed, attr, None)
        if not isinstance(val, str) or not val.startswith("@"):
            continue
        ok, resolved, err, rinfo = _resolve_symbolic_ref_detail(val, snap)
        if not ok:
            return err, first_resolved
        if first_resolved is None and rinfo is not None:
            first_resolved = rinfo
        setattr(parsed, attr, resolved)
        if arg_list is not None:
            for i, raw_a in enumerate(arg_list):
                if raw_a == val:
                    arg_list[i] = resolved
                    break

    # Unescape leading @@literal on non-ref string args as well.
    ref_attr_set = set(ref_attrs)
    for k, v in vars(parsed).items():
        if k in ref_attr_set or k == "cmd":
            continue
        if isinstance(v, str) and v.startswith("@@"):
            setattr(parsed, k, "@" + v[2:])
    return None, first_resolved


def _resolve_parsed_symbolic_refs(parsed, arg_list=None):
    """Resolve symbolic @refs on `parsed` (and optionally `arg_list`) against latest snapshot.json."""
    err, _info = _resolve_parsed_symbolic_refs_detail(parsed, arg_list=arg_list)
    return err
