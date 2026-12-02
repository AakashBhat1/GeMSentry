"""RFP analysis orchestration (PDF, card, re-derive, rescore)."""

import datetime
import os
import paths
import re

from gemsentry.config_store import load_scoring_config
from gemsentry.crm.annexures import extract_pdf_annexure_links
from gemsentry.constants import MAX_PDF_PAGES, TENDERS_DIR, TOTAL_ANALYSIS_FIELDS, TOTAL_SIGNAL_FIELDS, logger
from gemsentry.defaults import DEFAULT_SCORING_CONFIG
from gemsentry.pdf_text import extract_text, page_counts
from gemsentry.parsing.annexure_parser import detect_atc_clauses, read_local_annexure_texts
from gemsentry.parsing.fields import parse_emd_amount, parse_emd_required, parse_epbg_percentage, parse_epbg_required, parse_prebid_required
from gemsentry.parsing.relaxation import RELAX_STATE_RANK, apply_atc_relaxation, detect_doc_has_exemption_table, detect_nit_mse_emd_exemption, parse_atc_relaxation, parse_relaxation_block, relaxation_granted
from gemsentry.parsing.signals import extract_bid_signals
from gemsentry.parsing.title_signals import extract_title_signals
from gemsentry.profile import load_company_profile, profile_for_workspace, workspace_paths
from gemsentry.scoring.dates import _linear_ramp, evaluate_date_window
from gemsentry.scoring.eligibility import compute_eligibility
from gemsentry.scoring.exemptions import _best_relaxed_bar, _describe_relaxation, _exemption_pair_subscore, get_exemption_label
from gemsentry.scoring.fit import compute_fit_score
from gemsentry.scoring.verdict import apply_high_emd_hold, apply_verdict, build_score_breakdown, compute_priority_score, compute_recommendation, finalize_auto_reject, get_failed_analysis, scoring_fingerprint
from gemsentry.storage import auto_export_summary, load_existing_metadata, save_metadata


def _partial_bar(state, stated_bar, pct, rfp_bar):
    """
    Reduced bar for a partial relaxation: the figure the field quotes, else
    the RFP requirement cut by the ATC's percentage. None when not partial or
    when neither is known (eligibility then treats the reduction as unknown).
    """
    if state != "partial":
        return None
    if stated_bar is not None:
        return stated_bar
    if pct is not None and rfp_bar is not None:
        try:
            return float(rfp_bar) * (1.0 - float(pct) / 100.0)
        except (TypeError, ValueError):
            return None
    return None


def analyze_rfp_pdf(pdf_path, start_date_str=None, end_date_str=None,
                    scoring_config=None, company_profile=None, card_meta=None):
    """
    Parse RFP PDF with tri-state fields + weighted 0-100 Risk scoring + Fit axis.
    Returns analysis dict, or None if path missing.
    """
    cfg = scoring_config if scoring_config is not None else load_scoring_config()
    profile = company_profile if company_profile is not None else load_company_profile()
    card_meta = card_meta or {}
    unknown_sub = float(cfg.get("unknown_subscore", 0.5))
    weights = cfg.get("weights", DEFAULT_SCORING_CONFIG["weights"])
    emd_cfg = cfg.get("emd", DEFAULT_SCORING_CONFIG["emd"])
    epbg_cfg = cfg.get("epbg", DEFAULT_SCORING_CONFIG["epbg"])

    analysis = {
        "emd_amount": None,
        "emd_status": "Not Required",
        "startup_exemption": "Unknown",
        "mse_exemption": "Unknown",
        "pre_bid_required": "Unknown",
        "pre_bid_date": None,
        "epbg_required": "Unknown",
        "epbg_percentage": None,
        "score": None,
        "score_scale": 100,
        "analysis_status": "ok",
        "pages_total": None,
        "pages_read": None,
        "pages_truncated": False,
        "parsed_fields": 0,
        "na_fields": 0,
        "total_fields": TOTAL_ANALYSIS_FIELDS,
        "confidence": 0.0,
        "breakdown": [],
        "reasons": [],
        "est_value_inr": None,
        "est_value_estimated": False,
        "est_value_source": None,
        "primary_item": None,
        "item_category": None,
        "buyer_org": None,
        "buyer_dept": None,
        "consignee_state": None,
        "mii_required": "unknown",
        "mse_pref": "unknown",
        "signal_parsed": 0,
        "signal_fields": TOTAL_SIGNAL_FIELDS,
        "eligibility": None,
        "fit_score": None,
        "fit_breakdown": [],
        "business_line": None,
        "recommendation": None,
        "annexure_count": 0,
        "annexure_kinds": [],
        "has_external_atc": False,
        "annexures_parsed": [],
        "atc_flags": [],
        "atc_clause_details": [],
        "priority_score": None
    }

    if not os.path.exists(pdf_path):
        return None

    try:
        # BE-08: whole PDF up to hard ceiling (keeps Phase-1 fields; more pages
        # for signals). Extraction dominates analysis cost, so it is cached on
        # the file's content hash -- see gemsentry.pdf_text.
        max_pages = int((cfg.get("analysis") or {}).get("max_pdf_pages", MAX_PDF_PAGES))
        if max_pages < 1:
            max_pages = MAX_PDF_PAGES
        pages_total, pages_read = page_counts(pdf_path, max_pages)
        analysis["pages_total"] = pages_total
        analysis["pages_read"] = pages_read
        analysis["pages_truncated"] = pages_read < pages_total
        text_clean = extract_text(pdf_path, max_pages=max_pages)
        annexure_links = extract_pdf_annexure_links(pdf_path)
        analysis["annexure_count"] = len(annexure_links)
        analysis["annexure_kinds"] = sorted({a.get("kind") for a in annexure_links if a.get("kind")})
        analysis["has_external_atc"] = "atc" in analysis["annexure_kinds"]

        annex_data = read_local_annexure_texts(pdf_path, max_pages=min(max_pages, 25))
        analysis["annexures_parsed"] = annex_data["files"]
        annex_text = annex_data["combined_text"]
        full_clause_text = f"{text_clean}\n{annex_text}" if annex_text else text_clean

        if annex_data["files"]:
            analysis["reasons"].append(
                f"Parsed {len(annex_data['files'])} external annexure PDF(s): "
                f"{', '.join(annex_data['files'])}."
            )
        if analysis["has_external_atc"] and "atc" not in annex_data["kinds"]:
            analysis["reasons"].append(
                "Buyer ATC document attached as external link; verify external ATC clauses before bidding."
            )
        if analysis["pages_truncated"]:
            analysis["reasons"].append(
                f"Analysed {pages_read} of {pages_total} pages; later terms not checked."
            )

        # Track field status: "parsed" | "miss" | "na" (BE-17 not_applicable)
        # 1 emd_required, 2 emd_amount, 3 st_exp, 4 st_turn, 5 mse_exp, 6 mse_turn,
        # 7 prebid_required, 8 epbg_required
        field_status = {
            "emd_required": "miss",
            "emd_amount": "miss",
            "st_exp": "miss",
            "st_turn": "miss",
            "mse_exp": "miss",
            "mse_turn": "miss",
            "prebid_required": "miss",
            "epbg_required": "miss",
        }

        # --- 1. EMD (BE-15 bilingual parsers) ---
        emd_req = parse_emd_required(text_clean) or "unknown"
        if emd_req != "unknown":
            field_status["emd_required"] = "parsed"

        emd_amount = parse_emd_amount(text_clean)
        if emd_amount is None and card_meta.get("emd_amount") is not None:
            try:
                fallback_emd = int(round(float(card_meta["emd_amount"])))
                if fallback_emd >= 0:
                    emd_amount = fallback_emd if fallback_emd > 0 else None
                    if fallback_emd == 0 and emd_req == "unknown":
                        emd_req = "no"
                        field_status["emd_required"] = "parsed"
            except (TypeError, ValueError):
                pass
        if emd_amount is not None:
            field_status["emd_amount"] = "parsed"

        # If amount found but required flag unknown, treat as required for scoring
        if emd_req == "unknown" and emd_amount is not None:
            emd_req = "yes"
            field_status["emd_required"] = "parsed"

        # BE-17: amount not applicable when EMD is explicitly not required
        if emd_req == "no" and emd_amount is None:
            field_status["emd_amount"] = "na"

        analysis["emd_amount"] = emd_amount
        analysis["emd_verified"] = field_status["emd_required"] == "parsed" or emd_amount is not None
        analysis["title_signals"] = extract_title_signals(
            card_meta.get("title"), card_meta.get("work_description")
        )
        nit_mse_emd_waiver = detect_nit_mse_emd_exemption(full_clause_text)
        if nit_mse_emd_waiver:
            analysis["emd_exemption"] = "yes"
            analysis["reasons"].append("NIT states MSE / Startup EMD exemption is applicable.")
        free_th = float(emd_cfg.get("free_threshold_inr", 200000))
        max_th = float(emd_cfg.get("max_penalty_threshold_inr", 2000000))

        if emd_req == "no":
            analysis["emd_status"] = "No EMD Required (OK)"
            analysis["reasons"].append("No EMD required.")
            emd_sub = 1.0
            emd_detail = "EMD not required."
        elif emd_req == "unknown":
            if emd_amount is None and "emd" not in text_clean.lower():
                # EMD not mentioned anywhere → treat as not required (common on
                # simpler Bid PDFs); absence is not a risk, so don't penalise.
                analysis["emd_status"] = "No EMD Required (not mentioned)"
                analysis["reasons"].append("No EMD mentioned in document; treated as not required.")
                emd_sub = 1.0
                emd_detail = "EMD not mentioned; treated as not required."
            else:
                # EMD section present but Yes/No could not be parsed → genuine
                # parse gap; stay neutral/unknown.
                analysis["emd_status"] = "Unknown"
                analysis["reasons"].append("EMD required status could not be parsed.")
                emd_sub = unknown_sub
                emd_detail = f"EMD required unknown; subscore={unknown_sub}."
        else:
            # required yes
            if emd_amount is not None:
                analysis["emd_status"] = f"Required ({emd_amount:,} INR)"
                emd_sub = _linear_ramp(emd_amount, free_th, max_th)
                if emd_amount <= free_th:
                    analysis["reasons"].append(
                        f"EMD amount ({emd_amount:,} INR) within free threshold ({int(free_th):,} INR)."
                    )
                    emd_detail = f"EMD {emd_amount:,} ≤ free threshold {int(free_th):,}."
                elif emd_amount >= max_th:
                    if emd_amount > max_th:
                        analysis["emd_status"] += f" — above ₹{int(max_th):,} cap"
                    analysis["reasons"].append(
                        f"EMD amount ({emd_amount:,} INR) at/above max penalty threshold ({int(max_th):,} INR)."
                    )
                    emd_detail = f"EMD {emd_amount:,} ≥ max penalty {int(max_th):,}."
                else:
                    analysis["reasons"].append(
                        f"EMD amount ({emd_amount:,} INR) on graduated penalty curve "
                        f"({int(free_th):,}–{int(max_th):,} INR)."
                    )
                    emd_detail = f"EMD {emd_amount:,} ramped between {int(free_th):,} and {int(max_th):,}."
            else:
                analysis["emd_status"] = "Required (Amount not parsed)"
                analysis["reasons"].append("EMD required but amount could not be parsed.")
                emd_sub = unknown_sub
                emd_detail = f"EMD required, amount unknown; subscore={unknown_sub}."

        # --- 2–3. Startup / MSE relaxations (BE-15 parsers + BE-17 N/A) ---
        has_exemption_table = detect_doc_has_exemption_table(text_clean)
        # The buyer's ATC can grant or take back what the form checkbox says;
        # the clause is the more specific statement, so it is merged on top.
        st_relax = apply_atc_relaxation(
            parse_relaxation_block(text_clean, "startup"),
            parse_atc_relaxation(full_clause_text, "startup"), "Startup")
        mse_relax = apply_atc_relaxation(
            parse_relaxation_block(text_clean, "mse"),
            parse_atc_relaxation(full_clause_text, "mse"), "MSE")
        atc_notes = [r["atc_note"] for r in (st_relax, mse_relax) if r.get("atc_note")]
        if atc_notes:
            has_exemption_table = True
        st_exp, st_turn = st_relax["exp"], st_relax["turn"]
        mse_exp, mse_turn = mse_relax["exp"], mse_relax["turn"]
        st_exp_p, st_turn_p = st_relax["exp_parsed"], st_relax["turn_parsed"]
        mse_exp_p, mse_turn_p = mse_relax["exp_parsed"], mse_relax["turn_parsed"]

        if st_exp_p:
            field_status["st_exp"] = "parsed"
        if st_turn_p:
            field_status["st_turn"] = "parsed"
        if mse_exp_p:
            field_status["mse_exp"] = "parsed"
        if mse_turn_p:
            field_status["mse_turn"] = "parsed"

        exemptions_na = False
        if not has_exemption_table:
            # Absent-by-design on simpler Bid PDFs — not a failed parse
            exemptions_na = True
            for k in ("st_exp", "st_turn", "mse_exp", "mse_turn"):
                if field_status[k] != "parsed":
                    field_status[k] = "na"
            analysis["startup_exemption"] = "Not Applicable"
            analysis["mse_exemption"] = "Not Applicable"
            analysis["reasons"].append(
                "Exemption Check: no exemption table in this doc type (not a denial)."
            )
            # Scoring formulas unchanged: N/A → treat as unknown subscore contribution
            st_exp = st_turn = mse_exp = mse_turn = "unknown"
        else:
            analysis["startup_exemption"] = get_exemption_label(
                st_exp, st_turn, st_relax["exp_years"], st_relax["turnover_inr"],
                exp_pct=st_relax["exp_pct"], turn_pct=st_relax["turn_pct"])
            analysis["mse_exemption"] = get_exemption_label(
                mse_exp, mse_turn, mse_relax["exp_years"], mse_relax["turnover_inr"],
                exp_pct=mse_relax["exp_pct"], turn_pct=mse_relax["turn_pct"])

            for scheme, relax in (("Startup", st_relax), ("MSE", mse_relax)):
                analysis["reasons"].append(
                    _describe_relaxation(scheme, relax)
                )
            analysis["reasons"].extend(atc_notes)
        analysis["relaxation_atc_override"] = bool(atc_notes)

        # A refused relaxation just means normal terms, which is neutral rather
        # than risky — floor it so relaxations act as a bonus, not their absence
        # as a penalty. Configurable via scoring_config.no_relaxation_floor.
        no_relax_floor = float(cfg.get("no_relaxation_floor", 0.5))
        st_sub = max(_exemption_pair_subscore(st_exp, st_turn, unknown_sub),
                     no_relax_floor)
        mse_sub = max(_exemption_pair_subscore(mse_exp, mse_turn, unknown_sub),
                      no_relax_floor)
        st_detail = f"Startup pair subscore={st_sub:.3f} (exp={st_exp}, turn={st_turn})."
        mse_detail = f"MSE pair subscore={mse_sub:.3f} (exp={mse_exp}, turn={mse_turn})."

        # Neutralize: a missing exemption table is absent-by-design on simpler Bid
        # PDFs, not a denial. As a DPIIT startup + Udyam MSE, don't penalise it.
        # Boost: a tender that explicitly relaxes Startup/MSE experience or turnover
        # is easier for us to win — flag it so priority ranking can reward it.
        exemptions_favorable = False
        if exemptions_na:
            st_sub = 1.0
            mse_sub = 1.0
            st_detail = "No exemption table (absent-by-design); neutral full credit."
            mse_detail = "No exemption table (absent-by-design); neutral full credit."
        else:
            exemptions_favorable = any(
                relaxation_granted(v) for v in (st_exp, st_turn, mse_exp, mse_turn)
            )
        analysis["exemptions_favorable"] = exemptions_favorable

        # --- 4. Pre-bid (BE-15 + BE-19: miss ≠ na; only parse success is "parsed") ---
        prebid_req = parse_prebid_required(text_clean) or "unknown"
        if prebid_req != "unknown":
            field_status["prebid_required"] = "parsed"
            analysis["pre_bid_required"] = prebid_req.capitalize()
        else:
            # Unparsed stays miss/unknown — counts against confidence (BE-19)
            analysis["pre_bid_required"] = "Unknown"

        prebid_date_match = re.search(
            r'(?:Pre-Bid\s+Date\s+and\s+Time|Pre-Bid\s+Meeting\s+Date).{0,40}?'
            r'([\d]{1,2}[-/]\d{1,2}[-/]\d{2,4}[^\d]{0,20}[\d:\s]*(?:AM|PM|hrs|GMT)?)',
            text_clean, re.IGNORECASE
        )

        if prebid_req == "yes":
            if prebid_date_match:
                p_date = prebid_date_match.group(1).strip()
                analysis["pre_bid_date"] = p_date
                analysis["reasons"].append(f"Pre-Bid meeting scheduled on: {p_date}.")
                prebid_sub = 0.7
                prebid_detail = "Pre-bid required with parsed date."
            else:
                analysis["reasons"].append(
                    "Pre-bid meeting is required, but date and time are not clearly specified."
                )
                prebid_sub = 0.3
                prebid_detail = "Pre-bid required without parsed date."
        elif prebid_req == "no":
            analysis["reasons"].append("No Pre-bid meeting required.")
            prebid_sub = 1.0
            prebid_detail = "Pre-bid not required."
        else:
            analysis["reasons"].append("Pre-bid required status could not be parsed.")
            prebid_sub = unknown_sub
            prebid_detail = f"Pre-bid unknown; subscore={unknown_sub}."

        # --- 5. ePBG (BE-15) ---
        epbg_req = parse_epbg_required(text_clean) or "unknown"
        if epbg_req != "unknown":
            field_status["epbg_required"] = "parsed"
            analysis["epbg_required"] = epbg_req.capitalize()
        else:
            analysis["epbg_required"] = "Unknown"

        epbg_pct_val = parse_epbg_percentage(text_clean)
        if epbg_pct_val is not None:
            analysis["epbg_percentage"] = f"{epbg_pct_val}%"
            if epbg_req == "unknown":
                epbg_req = "yes"
                analysis["epbg_required"] = "Yes"
                field_status["epbg_required"] = "parsed"

        free_pct = float(epbg_cfg.get("free_threshold_pct", 3.0))
        max_pct = float(epbg_cfg.get("max_penalty_pct", 10.0))

        if epbg_req == "no":
            analysis["reasons"].append("No ePBG required.")
            epbg_sub = 1.0
            epbg_detail = "ePBG not required."
        elif epbg_req == "unknown":
            analysis["reasons"].append("ePBG required status could not be parsed.")
            epbg_sub = unknown_sub
            epbg_detail = f"ePBG unknown; subscore={unknown_sub}."
        else:
            if epbg_pct_val is not None:
                analysis["reasons"].append(
                    f"ePBG / Performance Guarantee required: {epbg_pct_val}%."
                )
                epbg_sub = _linear_ramp(epbg_pct_val, free_pct, max_pct)
                epbg_detail = f"ePBG {epbg_pct_val}% (free≤{free_pct}%, max pen≥{max_pct}%)."
            else:
                analysis["reasons"].append("ePBG required (Percentage details not parsed).")
                epbg_sub = unknown_sub
                epbg_detail = f"ePBG required, pct unknown; subscore={unknown_sub}."

        # --- 6. Date window (BE-03) — formulas unchanged ---
        date_info = evaluate_date_window(start_date_str, end_date_str, cfg)
        date_sub = date_info["subscore"]
        date_detail = date_info["detail"]
        for r in date_info["reasons"]:
            analysis["reasons"].append(r)

        # --- Confidence (BE-19: meaningful signal)
        # total_fields stays fixed at 8; na only for evidence-based absences;
        # confidence = parsed / (total − na). Unparsed misses count against conf.
        total_fields = TOTAL_ANALYSIS_FIELDS
        na_count = sum(1 for v in field_status.values() if v == "na")
        parsed_count = sum(1 for v in field_status.values() if v == "parsed")
        denom = max(1, total_fields - na_count)
        analysis["parsed_fields"] = parsed_count
        analysis["na_fields"] = na_count
        analysis["total_fields"] = total_fields
        analysis["confidence"] = round(parsed_count / denom, 4)
        analysis["field_status"] = field_status

        # --- Weighted final Risk score + breakdown (Phase-1, unchanged 6 criteria) ---
        criteria = [
            ("emd", emd_sub, emd_detail),
            ("startup_exemption", st_sub, st_detail),
            ("mse_exemption", mse_sub, mse_detail),
            ("prebid", prebid_sub, prebid_detail),
            ("date_window", date_sub, date_detail),
            ("epbg", epbg_sub, epbg_detail),
        ]
        final_score, breakdown = build_score_breakdown(criteria, weights)
        analysis["score"] = final_score
        analysis["terms_score"] = final_score
        analysis["breakdown"] = breakdown
        analysis["analysis_status"] = "ok"
        analysis["is_expired"] = bool(date_info["is_expired"])
        analysis["auto_reject"] = bool(date_info.get("auto_reject"))

        # Hard-reject expired bids AND bids closing sooner than the minimum days
        # needed to prepare (min_days_to_bid): force score 0 (BE-03).
        if analysis["auto_reject"]:
            analysis["score"] = 0
            reject_msg = ("Auto-Rejected: bid expired" if date_info["is_expired"]
                          else "Auto-Rejected: closing too soon to bid")
            analysis["reasons"].insert(0, reject_msg)

        # --- BE-08: new bid signals (separate confidence tally) ---
        signals, signal_flags = extract_bid_signals(text_clean, card_meta=card_meta)
        if annex_text:
            annex_signals, annex_flags = extract_bid_signals(annex_text, card_meta={})
            if signals.get("rfp_min_turnover_inr") is None and annex_signals.get("rfp_min_turnover_inr") is not None:
                signals["rfp_min_turnover_inr"] = annex_signals["rfp_min_turnover_inr"]
                signals["rfp_min_turnover_state"] = annex_signals["rfp_min_turnover_state"]
                signals["rfp_min_turnover_evidence"] = annex_signals["rfp_min_turnover_evidence"]
            if signals.get("rfp_min_experience_years") is None and annex_signals.get("rfp_min_experience_years") is not None:
                signals["rfp_min_experience_years"] = annex_signals["rfp_min_experience_years"]
            if signals.get("est_value_inr") is None and annex_signals.get("est_value_inr") is not None:
                signals["est_value_inr"] = annex_signals["est_value_inr"]
                signal_flags["est_value_inr"] = True
            if not signals.get("consignee_state") and annex_signals.get("consignee_state"):
                signals["consignee_state"] = annex_signals["consignee_state"]
                signal_flags["consignee_state"] = True
            for pref_key in ("mii_required", "mse_pref"):
                if signals.get(pref_key) == "unknown" and annex_signals.get(pref_key) not in (None, "unknown"):
                    signals[pref_key] = annex_signals[pref_key]
                    signal_flags[pref_key] = bool(annex_flags.get(pref_key))

        atc_clauses = detect_atc_clauses(full_clause_text)
        analysis["atc_flags"] = [c["flag"] for c in atc_clauses]
        analysis["atc_clause_details"] = atc_clauses
        for clause in atc_clauses:
            analysis["reasons"].append(
                f"ATC Clause [{clause['label']}]: \"{clause['evidence']}\""
            )
        for k in (
            "est_value_inr", "primary_item", "item_category",
            "buyer_org", "buyer_dept", "consignee_state",
            "mii_required", "mse_pref",
            # Eligibility evidence: the bar we read, how confidently, and the
            # source text -- so the dashboard can show why a verdict is unsure.
            "rfp_min_turnover_inr", "rfp_min_turnover_state",
            "rfp_min_turnover_evidence", "rfp_min_experience_years",
        ):
            analysis[k] = signals.get(k)
        analysis["signal_parsed"] = sum(1 for v in signal_flags.values() if v)
        analysis["signal_fields"] = TOTAL_SIGNAL_FIELDS

        # --- Derive bid value from EMD when value is missing ---
        # On GeM the EMD is typically ~5% of the estimated bid value, so
        # value ≈ EMD × 20 (config emd.value_multiplier). Used for value_fit
        # and band filtering, but flagged so the estimate is never mistaken
        # for a parsed figure.
        analysis["est_value_estimated"] = False
        analysis["est_value_source"] = None
        if analysis.get("est_value_inr") is None and emd_amount is not None:
            mult = float(emd_cfg.get("value_multiplier", 20))
            est = int(round(emd_amount * mult))
            signals["est_value_inr"] = est
            analysis["est_value_inr"] = est
            analysis["est_value_estimated"] = True
            analysis["est_value_source"] = f"emd_x{mult:g}"
            analysis["reasons"].append(
                f"Bid value not stated; estimated ₹{est:,} from EMD ₹{emd_amount:,} (×{mult:g})."
            )

        # --- BE-09: soft eligibility gate ---
        # We qualify as both DPIIT Startup and Udyam MSE, so take whichever
        # scheme grants the more favourable relaxation on each dimension.
        best_exp_state = max(
            (st_exp, mse_exp), key=lambda s: RELAX_STATE_RANK.get(s, 0)
        )
        rfp_exp = signals.get("rfp_min_experience_years")
        rfp_turn = signals.get("rfp_min_turnover_inr")
        relax_exp_years = _best_relaxed_bar(
            _partial_bar(st_exp, st_relax["exp_years"], st_relax["exp_pct"], rfp_exp),
            _partial_bar(mse_exp, mse_relax["exp_years"], mse_relax["exp_pct"], rfp_exp),
        )
        relax_turn_inr = _best_relaxed_bar(
            _partial_bar(st_turn, st_relax["turnover_inr"], st_relax["turn_pct"], rfp_turn),
            _partial_bar(mse_turn, mse_relax["turnover_inr"], mse_relax["turn_pct"], rfp_turn),
        )
        if relax_turn_inr is not None:
            relax_turn_inr = int(round(relax_turn_inr))
        if not exemptions_na:
            signals["relax_experience_state"] = best_exp_state
            signals["relax_experience_years"] = relax_exp_years

        eligibility = compute_eligibility(
            signals, st_turn, mse_turn, profile, exemptions_na=exemptions_na,
            relax_turnover_inr=None if exemptions_na else relax_turn_inr
        )
        analysis["eligibility"] = eligibility
        if eligibility.get("verdict") == "turnover_gap":
            analysis["reasons"].append(f"Eligibility: {eligibility.get('detail')}")

        # --- BE-10: Fit score ---
        fit_score, fit_breakdown, business_line = compute_fit_score(
            analysis, signals, eligibility, profile, cfg, card_meta=card_meta
        )
        analysis["fit_score"] = fit_score
        analysis["fit_breakdown"] = fit_breakdown
        analysis["business_line"] = business_line

        # --- BE-11: two-axis recommendation ---
        analysis["recommendation"] = compute_recommendation(
            fit_score,
            analysis.get("score"),
            eligibility,
            bool(analysis.get("auto_reject")),
            cfg,
            relevance_matched=business_line is not None,
            truncated=analysis["pages_truncated"],
        )

        # --- Feature B: blended Priority score for best-first ranking ---
        analysis["priority_score"] = compute_priority_score(
            fit_score,
            analysis.get("score"),
            eligibility,
            bool(analysis.get("auto_reject")),
            cfg,
            exemptions_favorable=bool(analysis.get("exemptions_favorable"))
        )
        apply_high_emd_hold(analysis, cfg)

        analysis["config_fingerprint"] = scoring_fingerprint(cfg, profile)
        analysis["scored_at"] = datetime.datetime.now().isoformat(timespec="seconds")

    except Exception as e:
        logger.error(f"Error parsing PDF metadata: {e}")
        failed = get_failed_analysis(f"PDF parsing error: {e}")
        return failed

    return analysis


def _score_external_detail_terms(tender, analysis, date_info, cfg):
    """Compute a real 0-100 Terms score for an external tender carrying verified EMD / detail data."""
    raw = tender.get("raw_data") if isinstance(tender.get("raw_data"), dict) else {}
    emd_cfg = cfg.get("emd") or DEFAULT_SCORING_CONFIG["emd"]
    weights = cfg.get("weights") or DEFAULT_SCORING_CONFIG["weights"]
    unknown_sub = float(cfg.get("unknown_subscore", 0.5))
    free_th = float(emd_cfg.get("free_threshold_inr", 200000))
    max_th = float(emd_cfg.get("max_penalty_threshold_inr", 2000000))

    raw_emd = tender.get("emd_amount")
    emd_ex = str(raw.get("emd_exemption") or "").lower()
    emd_verified = bool(raw.get("emd_verified")) or (raw_emd is not None and float(raw_emd) > 0) or emd_ex in ("yes", "no")
    if not emd_verified:
        return None

    emd_int = int(round(float(raw_emd))) if raw_emd is not None else None
    analysis["emd_verified"] = True
    analysis["emd_exemption"] = emd_ex or ("yes" if emd_int == 0 else "unknown")

    if emd_int == 0 or (emd_int is None and emd_ex == "yes"):
        analysis["emd_amount"] = 0
        analysis["emd_status"] = "No EMD / Exempt (OK)"
        emd_sub = 1.0
        emd_detail = "Portal confirms zero EMD or EMD exemption."
        analysis["reasons"].append("Portal metadata confirms No EMD / EMD Exemption.")
    elif emd_int is not None and emd_int > 0:
        analysis["emd_amount"] = emd_int
        if emd_ex == "yes":
            analysis["emd_status"] = f"Required (₹{emd_int:,} · Exemption Allowed)"
            emd_sub = max(0.85, _linear_ramp(emd_int, free_th, max_th))
            emd_detail = f"EMD ₹{emd_int:,} with portal EMD exemption allowed."
            analysis["reasons"].append(f"EMD ₹{emd_int:,} stated; portal allows EMD exemption.")
        else:
            analysis["emd_status"] = f"Required ({emd_int:,} INR)"
            emd_sub = _linear_ramp(emd_int, free_th, max_th)
            emd_detail = f"Portal EMD ₹{emd_int:,} scored against [{int(free_th):,}, {int(max_th):,}]."
            analysis["reasons"].append(f"Portal EMD amount: ₹{emd_int:,}.")
    else:
        analysis["emd_status"] = "Unknown"
        emd_sub = unknown_sub
        emd_detail = f"EMD amount unstated; subscore={unknown_sub}."

    prebid_req = str(raw.get("pre_bid_required") or "").lower()
    if prebid_req == "no":
        prebid_sub, prebid_detail = 1.0, "No pre-bid meeting required."
        analysis["pre_bid_required"] = "No"
    elif prebid_req == "yes":
        analysis["pre_bid_required"] = "Yes"
        analysis["pre_bid_date"] = raw.get("pre_bid_date")
        prebid_sub = 0.7 if raw.get("pre_bid_date") else 0.5
        prebid_detail = "Pre-bid meeting scheduled on portal."
    else:
        prebid_sub, prebid_detail = unknown_sub, f"Pre-bid unstated; subscore={unknown_sub}."

    criteria = [
        ("emd", emd_sub, emd_detail),
        ("startup_exemption", 1.0, "External portal NIT (no GeM exemption table; neutral full credit)."),
        ("mse_exemption", 1.0, "External portal NIT (no GeM exemption table; neutral full credit)."),
        ("prebid", prebid_sub, prebid_detail),
        ("date_window", date_info["subscore"], date_info["detail"]),
        ("epbg", unknown_sub, f"PBG unstated in portal summary; subscore={unknown_sub}."),
    ]
    terms_score, breakdown = build_score_breakdown(criteria, weights)
    analysis["score"] = terms_score
    analysis["terms_score"] = terms_score
    analysis["breakdown"] = breakdown
    analysis["analysis_status"] = "detail_html"

    if analysis.get("est_value_inr") is None and emd_int and emd_int > 0:
        mult = float(emd_cfg.get("value_multiplier", 20))
        est = int(round(emd_int * mult))
        analysis["est_value_inr"] = est
        analysis["est_value_estimated"] = True
        analysis["est_value_source"] = f"emd_x{mult:g}"
        analysis["reasons"].append(f"Tender value estimated ₹{est:,} from portal EMD ₹{emd_int:,} (×{mult:g}).")

    return terms_score


def analyze_from_card(tender, scoring_config=None, company_profile=None):
    """
    Fallback scoring from card metadata when no RFP PDF is available (BE-26).
    Scores Fit from title/department/value so the tender still ranks instead of
    sitting at priority null. Risk stays None (tender terms unknown), which caps
    the recommendation at Review and makes priority Fit-only.
    """
    cfg = scoring_config if scoring_config is not None else load_scoring_config()
    profile = company_profile if company_profile is not None else load_company_profile()

    analysis = get_failed_analysis("RFP PDF document is not available for analysis.")
    analysis["analysis_status"] = "card_only"
    raw_data = tender.get("raw_data") if isinstance(tender.get("raw_data"), dict) else {}
    analysis["emd_verified"] = False
    analysis["title_signals"] = extract_title_signals(
        tender.get("title"), raw_data.get("work_description")
    )
    analysis["reasons"] = ["Scored from card metadata only (RFP PDF not available)."]

    date_info = evaluate_date_window(
        tender.get("start_date"), tender.get("end_date"), cfg
    )
    analysis["is_expired"] = bool(date_info.get("is_expired"))
    analysis["auto_reject"] = bool(date_info.get("auto_reject"))
    for r in date_info.get("reasons", []):
        analysis["reasons"].append(r)

    card_meta = {
        "source_id": tender.get("source_id"),
        "is_custom_bid": bool(tender.get("is_custom_bid")),
        "is_boq": bool(tender.get("is_boq")),
        "title": tender.get("title"),
        "department": tender.get("department"),
        "quantity": tender.get("quantity"),
        "keyword": tender.get("keyword"),
        "est_value_inr": tender.get("est_value_inr"),
        "emd_amount": tender.get("emd_amount"),
        "work_description": (tender.get("raw_data") or {}).get("work_description") if isinstance(tender.get("raw_data"), dict) else None,
        "product_category": (tender.get("raw_data") or {}).get("product_category") if isinstance(tender.get("raw_data"), dict) else None,
        "location": (tender.get("raw_data") or {}).get("location") if isinstance(tender.get("raw_data"), dict) else None,
        "primary_item": tender.get("primary_item"),
        "item_category": tender.get("item_category"),
    }
    signals, signal_flags = extract_bid_signals("", card_meta=card_meta)
    for key in (
        "est_value_inr", "primary_item", "item_category",
        "buyer_org", "buyer_dept", "consignee_state",
        "mii_required", "mse_pref",
    ):
        analysis[key] = signals.get(key)
    analysis["signal_parsed"] = sum(1 for parsed in signal_flags.values() if parsed)
    is_external = bool(tender.get("source_id")) and tender.get("source_id") != "gem"
    terms_score = _score_external_detail_terms(tender, analysis, date_info, cfg) if is_external else None
    if analysis.get("est_value_inr") is not None and signals.get("est_value_inr") is None:
        signals["est_value_inr"] = analysis["est_value_inr"]
    if is_external:
        tsig = analysis["title_signals"]
        summary_bits = [*tsig.get("intent_labels", []), *tsig.get("platform_tags", []), *tsig.get("technical_specs", [])][:5]
        if summary_bits:
            analysis["reasons"].append(f"Title signals detected: {', '.join(summary_bits)}.")

    eligibility = {
        "verdict": "eligible" if terms_score is not None else "unknown",
        "flags": ["portal_detail_verified"] if terms_score is not None else ["card_only"],
        "detail": (
            "Scored from verified portal EMD & summary metadata."
            if terms_score is not None
            else "No RFP PDF; eligibility unknown (scored from card metadata)."
        ),
    }
    analysis["eligibility"] = eligibility

    fit_score, fit_breakdown, business_line = compute_fit_score(
        analysis, signals, eligibility, profile, cfg, card_meta=card_meta
    )
    analysis["fit_score"] = fit_score
    analysis["fit_breakdown"] = fit_breakdown
    analysis["business_line"] = business_line

    analysis["recommendation"] = compute_recommendation(
        fit_score, terms_score, eligibility, analysis["auto_reject"], cfg,
        relevance_matched=business_line is not None,
    )
    analysis["priority_score"] = compute_priority_score(
        fit_score, terms_score, eligibility, analysis["auto_reject"], cfg
    )

    if analysis.get("score") is not None:
        apply_high_emd_hold(analysis, cfg)
    if analysis["auto_reject"]:
        finalize_auto_reject(analysis, date_info)

    analysis["config_fingerprint"] = scoring_fingerprint(cfg, profile)
    analysis["scored_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    return analysis


def rederive_analysis(tender, analysis, cfg, profile):
    """
    Recompute the derived scoring layer from STORED signals — no PDF I/O.
    Refreshes: date window (dates drift daily), risk re-weighting from the
    stored per-criterion subscores, Fit, recommendation, priority. Parsed
    fields (EMD, exemptions, signals) are kept as-is. Mutates analysis.
    """
    date_info = evaluate_date_window(
        tender.get("start_date"), tender.get("end_date"), cfg
    )
    analysis["is_expired"] = bool(date_info.get("is_expired"))
    analysis["auto_reject"] = bool(date_info.get("auto_reject"))
    analysis["pages_truncated"] = (
        analysis.get("pages_read") is not None
        and analysis.get("pages_total") is not None
        and analysis["pages_read"] < analysis["pages_total"]
    )

    breakdown = analysis.get("breakdown") or []
    if breakdown:
        weights = cfg.get("weights", DEFAULT_SCORING_CONFIG["weights"])
        criteria = []
        for b in breakdown:
            name = b.get("criterion")
            sub = b.get("subscore", 0)
            detail = b.get("detail", "")
            if name == "date_window":
                sub, detail = date_info["subscore"], date_info["detail"]
            criteria.append((name, sub, detail))
        risk, new_breakdown = build_score_breakdown(criteria, weights)
        analysis["score"] = risk
        analysis["terms_score"] = risk
        analysis["breakdown"] = new_breakdown

    signals = {k: analysis.get(k) for k in (
        "est_value_inr", "primary_item", "item_category",
        "buyer_org", "buyer_dept", "consignee_state",
        "mii_required", "mse_pref",
    )}
    for key in ("est_value_inr", "primary_item", "item_category"):
        if signals.get(key) in (None, ""):
            signals[key] = tender.get(key)
    eligibility = analysis.get("eligibility") or {"verdict": "unknown"}
    card_meta = {
        "source_id": tender.get("source_id"),
        "is_custom_bid": bool(tender.get("is_custom_bid")),
        "is_boq": bool(tender.get("is_boq")),
        "title": tender.get("title"),
        "department": tender.get("department"),
        "quantity": tender.get("quantity"),
        "keyword": tender.get("keyword"),
        "est_value_inr": tender.get("est_value_inr"),
        "emd_amount": tender.get("emd_amount"),
        "work_description": (tender.get("raw_data") or {}).get("work_description") if isinstance(tender.get("raw_data"), dict) else None,
        "product_category": (tender.get("raw_data") or {}).get("product_category") if isinstance(tender.get("raw_data"), dict) else None,
        "location": (tender.get("raw_data") or {}).get("location") if isinstance(tender.get("raw_data"), dict) else None,
        "primary_item": tender.get("primary_item"),
        "item_category": tender.get("item_category"),
    }
    fit_score, fit_breakdown, business_line = compute_fit_score(
        analysis, signals, eligibility, profile, cfg, card_meta=card_meta
    )
    analysis["fit_score"] = fit_score
    analysis["fit_breakdown"] = fit_breakdown
    analysis["business_line"] = business_line

    analysis["recommendation"] = compute_recommendation(
        fit_score, analysis.get("score"), eligibility,
        analysis["auto_reject"], cfg,
        relevance_matched=business_line is not None,
        truncated=analysis["pages_truncated"],
    )
    analysis["priority_score"] = compute_priority_score(
        fit_score, analysis.get("score"), eligibility,
        analysis["auto_reject"], cfg,
        exemptions_favorable=bool(analysis.get("exemptions_favorable")),
    )
    apply_high_emd_hold(analysis, cfg)
    if analysis["auto_reject"]:
        finalize_auto_reject(analysis, date_info)

    analysis["config_fingerprint"] = scoring_fingerprint(cfg, profile)
    analysis["scored_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    return analysis


def rescore_tender(tender, scoring_cfg, profile, reparse=False):
    """
    Recompute all verdicts for one tender with zero network I/O.
    Default (fast): re-derive from stored signals in-place (~ms/tender).
    reparse=True: fully re-analyze the local PDF (exact; picks up parser fixes).
    Tenders without a usable analysis fall back to card-metadata scoring.
    Mutates and returns the tender.
    """
    pdf_rel = tender.get("local_pdf_path")
    abs_pdf = None
    if pdf_rel:
        abs_pdf = pdf_rel if os.path.isabs(pdf_rel) else os.path.join(paths.ROOT, pdf_rel)

    analysis = None
    if reparse and abs_pdf and os.path.exists(abs_pdf):
        analysis = analyze_rfp_pdf(
            abs_pdf,
            start_date_str=tender.get("start_date"),
            end_date_str=tender.get("end_date"),
            scoring_config=scoring_cfg,
            company_profile=profile,
            card_meta={
                "title": tender.get("title"),
                "department": tender.get("department"),
                "quantity": tender.get("quantity"),
                "keyword": tender.get("keyword"),
                "est_value_inr": tender.get("est_value_inr"),
        "emd_amount": tender.get("emd_amount"),
        "work_description": (tender.get("raw_data") or {}).get("work_description") if isinstance(tender.get("raw_data"), dict) else None,
        "product_category": (tender.get("raw_data") or {}).get("product_category") if isinstance(tender.get("raw_data"), dict) else None,
        "location": (tender.get("raw_data") or {}).get("location") if isinstance(tender.get("raw_data"), dict) else None,
                "primary_item": tender.get("primary_item"),
                "item_category": tender.get("item_category"),
                "source_id": tender.get("source_id"),
                "is_custom_bid": bool(tender.get("is_custom_bid")),
                "is_boq": bool(tender.get("is_boq")),
            },
        )
        if analysis is not None and analysis.get("analysis_status") == "ok":
            if analysis.get("auto_reject"):
                finalize_auto_reject(analysis)
        else:
            analysis = None  # corrupt/unreadable PDF → fall through

    if analysis is None:
        existing = tender.get("analysis")
        if existing and existing.get("analysis_status") in ("ok", "card_only", "detail_html"):
            if existing.get("analysis_status") == "ok":
                analysis = rederive_analysis(tender, existing, scoring_cfg, profile)
            else:
                analysis = analyze_from_card(tender, scoring_cfg, profile)
        else:
            analysis = analyze_from_card(tender, scoring_cfg, profile)

    return apply_verdict(tender, analysis)


def rescore_metadata(tenders_dir=None, reparse=False, progress=None, profile=None):
    """
    Re-run scoring for every tender in a workspace's metadata (no scraping).
    Saves metadata and returns a summary dict with status transition counts.
    """
    tenders_dir = tenders_dir if tenders_dir is not None else workspace_paths()[0]
    cfg = load_scoring_config()
    if profile is None:
        workspace = os.path.relpath(tenders_dir, TENDERS_DIR)
        profile = profile_for_workspace("" if workspace == "." else workspace)
    tenders = load_existing_metadata(tenders_dir)

    transitions = {}
    total = len(tenders)
    for i, tender in enumerate(tenders.values()):
        old_status = tender.get("status")
        rescore_tender(tender, cfg, profile, reparse=reparse)
        new_status = tender.get("status")
        key = f"{old_status or 'None'} -> {new_status}"
        transitions[key] = transitions.get(key, 0) + 1
        if progress and (i + 1) % 50 == 0:
            progress(i + 1, total)

    save_metadata(list(tenders.values()), tenders_dir)
    auto_export_summary(tenders_dir, os.path.join(tenders_dir, "downloads"))
    counts = {}
    recs = {}
    for t in tenders.values():
        counts[t.get("status")] = counts.get(t.get("status"), 0) + 1
        rec = (t.get("analysis") or {}).get("recommendation")
        recs[rec or "None"] = recs.get(rec or "None", 0) + 1
    return {
        "total": total,
        "transitions": transitions,
        "status_counts": counts,
        "recommendation_counts": recs,
        "fingerprint": scoring_fingerprint(cfg, profile),
    }
