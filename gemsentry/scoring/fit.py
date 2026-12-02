"""Business-line fit scoring and omnibus dilution."""

import re

from gemsentry.defaults import DEFAULT_SCORING_CONFIG
from gemsentry.parsing.title_signals import extract_title_signals
from gemsentry.scoring.dates import _linear_ramp
from gemsentry.scoring.verdict import build_score_breakdown
from gemsentry.textmatch import first_hit_position, keyword_hit

# Non-core service verticals whose GeM descriptions routinely mention IT/security
# words ("CCTV facility", "UAVs/Drones insurance", "upload to server/portal") as
# incidental parameters while procuring real estate, insurance, or clerical tasks.
DEFAULT_GLOBAL_EXCLUDE_KEYWORDS = (
    "commercial properties",
    "wet lease",
    "dry lease",
    "leasing of office",
    "office space lease",
    "insurance service",
    "third-party insurance",
    "third party insurance",
    "general insurance",
    "health insurance",
    "scanning and digitisation",
    "scanning and digitization",
    "photocopying service",
    "vehicle on rent",
    "hiring of vehicle",
    "hiring of cab",
    "taxi hiring",
    "bus hiring",
)


def split_bid_items(title, primary_item, item_category):
    """
    Split an omnibus GeM bid into its individual line items.

    Buyers routinely bundle 20-30 unrelated items into one bid and GeM renders
    them comma-separated in both the title and item_category. Whichever source
    yields more items wins, since the title is often truncated.

    Returns [] when the bid is not a multi-item list (nothing to dilute).
    """
    best = []
    for source in (item_category, title):
        text = str(source or "").strip()
        if not text:
            continue
        parts = [p.strip(" \t,-") for p in text.split(",")]
        parts = [p for p in parts if p]
        if len(parts) > len(best):
            best = parts
    return best if len(best) > 1 else []


def _is_service_attribute_only_match(title, item_category, all_profile_kws, kw_hit):
    """True when a semicolon-delimited GeM service string only matched in its
    trailing attribute parameters (e.g., ``Leasing in of Commercial Properties;
    ...; CCTV facility``), while the service subject before ``;`` matches zero
    business-line keywords.
    """
    source = str(item_category or title or "").strip()
    if ";" not in source:
        return False, ""
    head = source.split(";", 1)[0].strip()
    if not head or head.lower().startswith("custom bid"):
        return False, ""
    title_head = str(title or "").split(";", 1)[0].strip()
    combined_head = f"{head} {title_head}".lower()
    if any(kw_hit(kw, combined_head) for kw in all_profile_kws):
        return False, ""
    return True, head[:60]


def _apply_omnibus_dilution(best_score, best_line, best_matched, items, fit_cfg,
                            kw_hit):
    """
    Guard against incidental matches inside bundled multi-item bids (BE-30).

    A 30-item bid whose *subject* is unrelated to us does not become relevant
    because one buried line item happens to contain a keyword — that is how a
    bagpipe bid ("Bagpipe Plastic Drone"), a library book list ("Drone
    Engineering") and a gym-equipment bid all scored as strong matches.

    The signal that separates them from genuine bundles is the **primary item**:
    a real drone bid leads with "UAV FRAME", a bagpipe bid leads with "Bagpipe
    Chanter Reed". So we only dilute when the lead item matches nothing *and*
    the matching items are a small minority (or carry only generic weak words).

    Returns (score, detail_suffix).
    """
    if not items or best_line is None or best_score <= 0 or not best_matched:
        return best_score, ""

    min_items = int(fit_cfg.get("omnibus_min_items", 6))
    min_ratio = float(fit_cfg.get("omnibus_min_match_ratio", 0.34))
    if len(items) < min_items:
        return best_score, ""

    matched_terms = [m.lower() for m in best_matched]
    primary_matches = any(kw_hit(term, items[0].lower()) for term in matched_terms)
    if primary_matches:
        return best_score, ""

    hit_items = sum(
        1 for it in items
        if any(kw_hit(term, it.lower()) for term in matched_terms)
    )
    ratio = hit_items / float(len(items))
    weak_rel = float(fit_cfg.get("weak_relevance_subscore", 0.5))

    if ratio >= min_ratio:
        # Guard against lab/fluidics bundles ("2 bar Pressure Control, Flow
        # Sensor with Tubing and Connectors, ..., Software Module") where
        # repeated generic accessory words ("connectors", "software") clear the
        # item-count ratio despite zero strong product terms and an unrelated
        # lead item: cap at weak relevance so they go to Review, not Pursue 100.
        strong_kws = {k.lower() for k in (best_line.get("strong_keywords") or [])}
        has_strong = any(term in strong_kws for term in matched_terms)
        if not has_strong and best_score > weak_rel:
            return weak_rel, (
                f" Capped to weak: {len(items)}-item bundle led by "
                f"'{items[0][:40]}' has only generic accessory matches."
            )
        return best_score, ""

    if ratio < min_ratio / 2.0:
        diluted = 0.0
    else:
        diluted = 0.0 if best_score <= weak_rel else weak_rel
    return diluted, (
        f" Diluted: bundled bid of {len(items)} items — lead item "
        f"'{items[0][:40]}' matches nothing and only {hit_items} item(s) "
        f"({ratio:.0%}) match."
    )


def _optional_positive(value):
    """A configured amount, or None when it is blank, zero or unreadable."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount if amount > 0 else None


def compute_fit_score(analysis, signals, eligibility, profile, cfg, card_meta=None):
    """
    Company-aware Fit score 0-100 (BE-10).
    Returns (fit_score, fit_breakdown, business_line_dict|None).
    """
    card_meta = card_meta or {}
    analysis = analysis or {}
    fit_cfg = cfg.get("fit") or DEFAULT_SCORING_CONFIG.get("fit", {})
    fit_weights = fit_cfg.get("weights") or DEFAULT_SCORING_CONFIG["fit"]["weights"]
    unknown_sub = float(cfg.get("unknown_subscore", 0.5))
    weak_rel = float(fit_cfg.get("weak_relevance_subscore", 0.5))
    unknown_buyer = float(fit_cfg.get("unknown_buyer_subscore", 0.4))
    gap_sub = float(fit_cfg.get("turnover_gap_subscore", 0.3))

    is_external_portal = (
        bool(card_meta.get("source_id"))
        and card_meta.get("source_id") != "gem"
    )
    is_external_card = (
        analysis.get("analysis_status") in ("card_only", "detail_html")
        and is_external_portal
    )
    card_unknown_sub = (
        float(fit_cfg.get("external_card_unknown_subscore", 0.7))
        if is_external_card
        else unknown_sub
    )

    # --- relevance ---
    # BE-20: match against bid CONTENT only (title + primary_item + item_category + external work_description).
    title = str(card_meta.get("title") or "")
    work_desc = str(card_meta.get("work_description") or "")
    haystack = " ".join([
        title,
        str(signals.get("primary_item") or ""),
        str(signals.get("item_category") or ""),
        work_desc,
    ]).lower()

    _lead_items = split_bid_items(
        title, signals.get("primary_item"), signals.get("item_category")
    )
    lead_text = (_lead_items[0] if _lead_items
                 else str(signals.get("primary_item") or title)).lower()

    global_excludes = fit_cfg.get("global_exclude_keywords")
    if global_excludes is None:
        global_excludes = DEFAULT_GLOBAL_EXCLUDE_KEYWORDS
    global_veto = [kw for kw in global_excludes if keyword_hit(kw, haystack)]

    acronym_len = int(fit_cfg.get("lone_acronym_max_len", 3))
    candidates = []  # (score, lead_match, -first_title_pos, hits, line, matched)
    suppressed = None  # (label, [exclusion terms]) when a keyword match was vetoed
    cross_line_hits = set()
    all_profile_kws = set()

    for line in profile.get("business_lines") or []:
        kws = line.get("keywords") or []
        all_profile_kws.update(k.lower() for k in kws if k)
        all_profile_kws.update(k.lower() for k in (line.get("strong_keywords") or []) if k)
        matched = [kw for kw in kws if keyword_hit(kw, haystack)]
        hits = len(matched)
        excludes = line.get("exclude_keywords") or []
        excluded = [kw for kw in excludes if keyword_hit(kw, haystack)]
        if global_veto:
            excluded = list(dict.fromkeys([*excluded, *global_veto]))
        if excluded:
            if hits and suppressed is None:
                suppressed = (line.get("label"), excluded)
            continue
        cross_line_hits.update(kw.lower() for kw in matched)
        strong_kws = {k.lower() for k in (line.get("strong_keywords") or [])}
        strong_hit = any(kw.lower() in strong_kws for kw in matched)
        lone_acronym = (
            hits == 1 and not strong_hit
            and len(matched[0].strip()) <= acronym_len
        )
        if hits >= 2 or strong_hit:
            s = 1.0
        elif hits == 1 and not lone_acronym:
            s = weak_rel
        else:
            s = 0.0
        priority = float(line.get("priority", 1.0) or 1.0)
        s = min(1.0, s * priority)
        if s > 0:
            lead_match = any(keyword_hit(kw, lead_text) for kw in matched)
            positions = [first_hit_position(kw, title) for kw in matched]
            positions = [pos for pos in positions if pos is not None]
            first_title_pos = min(positions) if positions else len(title) + 1
            candidates.append((s, lead_match, -first_title_pos, hits, line, matched))

    best_score, best_line, best_matched = 0.0, None, []
    if candidates:
        s, _lead, _position, _hits, line, matched = max(
            candidates, key=lambda c: (c[0], c[1], c[2], c[3])
        )
        best_score, best_line, best_matched = s, line, matched

    if best_line is not None and 0 < best_score < 1.0 and len(cross_line_hits) >= 2:
        priority = float(best_line.get("priority", 1.0) or 1.0)
        best_score = min(1.0, 1.0 * priority)
        best_matched = sorted(cross_line_hits)

    # Guard against GeM semicolon-delimited service strings ("Leasing in of
    # Commercial Properties; ...; CCTV facility") where only a trailing facility
    # parameter matched and the actual service head matches nothing.
    service_attr_note = ""
    if best_line is not None and best_score > 0:
        attr_only, svc_head = _is_service_attribute_only_match(
            title, signals.get("item_category"), all_profile_kws, keyword_hit
        )
        if attr_only:
            best_score = 0.0
            best_line = None
            service_attr_note = (
                f" Ignored trailing service parameter match; service head "
                f"'{svc_head}' matches no business line."
            )

    # Omnibus dilution (BE-30)
    bid_items = split_bid_items(
        title, signals.get("primary_item"), signals.get("item_category")
    )
    best_score, dilution_note = _apply_omnibus_dilution(
        best_score, best_line, best_matched, bid_items, fit_cfg, keyword_hit
    )
    if best_score <= 0:
        best_line = None

    matched_note = f" [matched: {', '.join(best_matched)}]" if best_matched else ""
    suppressed_note = ""
    if best_line is None and suppressed is not None:
        suppressed_note = (
            f" Match for {suppressed[0]} vetoed by exclusion terms: "
            f"{', '.join(suppressed[1])}."
        )

    avoid = profile.get("avoid_rules") or {}
    custom_note = ""
    if (
        best_line is not None
        and best_score > 0
        and avoid.get("prefer_custom_bids")
        and (card_meta.get("is_custom_bid") or card_meta.get("is_boq"))
    ):
        best_score = min(1.0, best_score + 0.25)
        custom_note = " [Custom/BOQ RFP]"

    # Rich title signal boost for DefProc / GePNIC / PSU tenders whose title
    # pairs a business-line term with Indigenisation, R&D Prototype, or Defence
    # platform context (Airborne, Naval, Avionics, Radar, LRU).
    if is_external_portal and best_line is not None and 0 < best_score < 1.0:
        tsig = extract_title_signals(title, work_desc)
        if tsig.get("has_high_value_defence_intent"):
            priority = float(best_line.get("priority", 1.0) or 1.0)
            best_score = min(1.0, max(best_score, 0.85) * priority)
            tags = [*tsig.get("intent_labels", []), *tsig.get("platform_tags", [])][:3]
            if tags:
                custom_note += f" [Title Signals: {', '.join(tags)}]"

    if avoid.get("gem_q2_category") and re.search(r'\(Q2\)', haystack, re.IGNORECASE):
        best_score *= 0.7
        if best_score > 0:
            rel_detail = f"Matched business line with Q2 soft penalty; subscore={best_score:.3f}.{matched_note}{custom_note}"
        else:
            rel_detail = f"No business-line match; Q2 category present.{suppressed_note}{service_attr_note}"
    else:
        if best_line and best_score >= 1.0:
            rel_detail = f"Strong match: {best_line.get('label')}.{matched_note}{custom_note}"
        elif best_line and best_score > 0:
            rel_detail = f"Weak match: {best_line.get('label')}.{matched_note}{custom_note}{dilution_note}"
        else:
            rel_detail = (f"No business-line keyword match."
                          f"{matched_note}{dilution_note}{suppressed_note}{service_attr_note}")

    # --- serviceability ---
    soft_states = [s.lower() for s in (profile.get("serviceability") or {}).get("soft_avoid_states") or []]
    soft_pen = float((profile.get("serviceability") or {}).get("soft_avoid_penalty", 0.5))
    state = signals.get("consignee_state")
    if not state:
        svc_sub = unknown_sub
        svc_detail = f"Consignee state unknown; subscore={unknown_sub}."
    elif state.lower() in soft_states:
        svc_sub = soft_pen
        svc_detail = f"Soft-avoid state {state}; penalty subscore={soft_pen}."
    else:
        svc_sub = 1.0
        svc_detail = f"Serviceable state {state}."

    # --- value fit ---
    vp = profile.get("value_preference") or {}
    sweet_min = float(vp.get("sweet_min_inr", 500000))
    sweet_max = _optional_positive(vp.get("sweet_max_inr"))
    val = signals.get("est_value_inr")
    if val is None:
        val_sub = card_unknown_sub
        val_detail = f"Est. value unknown; subscore={card_unknown_sub}."
    elif val >= sweet_min and sweet_max is None:
        val_sub = 1.0
        val_detail = f"Value ₹{val:,} at/above sweet min ₹{int(sweet_min):,} (no upper limit)."
    elif sweet_min <= val <= sweet_max:
        val_sub = 1.0
        val_detail = f"Value ₹{val:,} inside sweet band [{int(sweet_min):,}, {int(sweet_max):,}]."
    elif val < sweet_min:
        val_sub = max(0.0, min(1.0, val / sweet_min if sweet_min > 0 else 1.0))
        val_detail = f"Value ₹{val:,} below sweet min ₹{int(sweet_min):,}."
    else:
        upper = sweet_max * 3.0 if sweet_max > 0 else val
        val_sub = _linear_ramp(val, sweet_max, upper)
        val_detail = f"Value ₹{val:,} above sweet max ₹{int(sweet_max):,}."

    # --- buyer affinity (whole-word match so 'HAL' never matches 'HALDWANI') ---
    _source_buyer_hints = {
        "isro": "ISRO",
        "bel": "BEL BHARAT ELECTRONICS",
        "bhel": "BHEL BHARAT HEAVY ELECTRICALS",
        "hal_eproc": "HAL HINDUSTAN AERONAUTICS",
        "ntpc": "NTPC",
        "mdl": "MDL MAZAGON DOCK",
        "grse": "GRSE GARDEN REACH",
        "gsl": "GSL GOA SHIPYARD",
        "hsl": "HSL HINDUSTAN SHIPYARD",
        "midhani": "MIDHANI MISHRA DHATU NIGAM",
        "beml": "BEML",
        "bdl": "BDL BHARAT DYNAMICS",
        "railtel": "RAILTEL",
        "defproc": "DEFENCE",
    }
    buyer = (signals.get("buyer_org") or signals.get("buyer_dept") or "")
    buyer_u = buyer.upper()
    affinity_map = profile.get("buyer_affinity") or {}
    buy_sub = None
    matched_buyer = None
    for key, score in affinity_map.items():
        if buyer and keyword_hit(key, buyer):
            if buy_sub is None or float(score) > buy_sub:
                buy_sub = float(score)
                matched_buyer = key
    if buy_sub is None:
        source_hint = _source_buyer_hints.get(str(card_meta.get("source_id") or "").lower(), "")
        if source_hint:
            for key, score in affinity_map.items():
                if keyword_hit(key, source_hint):
                    if buy_sub is None or float(score) > buy_sub:
                        buy_sub = float(score)
                        matched_buyer = key
    if buy_sub is None:
        if not buyer_u:
            buy_sub = unknown_buyer
            buy_detail = f"Buyer unknown; default subscore={unknown_buyer}."
        else:
            buy_sub = unknown_buyer
            buy_detail = f"Buyer '{buyer_u}' not in affinity map; default={unknown_buyer}."
    else:
        buy_detail = f"Buyer affinity for {matched_buyer}={buy_sub}."

    # --- eligibility factor ---
    verdict = (eligibility or {}).get("verdict", "unknown")
    if verdict == "eligible":
        elig_sub = 1.0
        elig_detail = "Eligibility: eligible."
    elif verdict == "turnover_gap":
        elig_sub = gap_sub
        elig_detail = f"Eligibility: turnover_gap; subscore={gap_sub}."
    else:
        elig_sub = card_unknown_sub
        elig_detail = f"Eligibility: unknown; subscore={card_unknown_sub}."

    criteria = [
        ("relevance", best_score, rel_detail),
        ("serviceability", svc_sub, svc_detail),
        ("value_fit", val_sub, val_detail),
        ("buyer_affinity", buy_sub, buy_detail),
        ("eligibility_factor", elig_sub, elig_detail),
    ]
    fit_score, fit_breakdown = build_score_breakdown(criteria, fit_weights)

    business_line = None
    if best_line and best_score > 0:
        own_kws = {k.lower() for k in (best_line.get("keywords") or [])}
        owned = [kw for kw in best_matched if kw.lower() in own_kws]
        business_line = {
            "id": best_line.get("id"),
            "label": best_line.get("label"),
            "matched_keywords": owned or best_matched,
        }

    return fit_score, fit_breakdown, business_line
