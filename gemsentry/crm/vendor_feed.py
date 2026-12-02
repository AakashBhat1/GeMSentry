"""Vendor two-window feed, confidential vendor pack inspection, and Dell shortlist sync."""

from __future__ import annotations

import datetime
import json
import logging
import math
from typing import Any

from gemsentry import storage
from gemsentry.config_store import load_scoring_config
from gemsentry.crm.agy_extractor import redact_bid_identifiers
from gemsentry.crm.repository import safe_bid_slug
from gemsentry.crm.vendor_pack import (
    extract_deterministic_sections,
    make_ref_code,
    vendor_pack_worker,
)
from gemsentry.dateparse import parse_gem_date
from gemsentry.scoring.dates import resolve_min_days_left

logger = logging.getLogger("gemsentry.crm.vendor_feed")

SHORTLIST_DELL_DECISIONS = frozenset({"BID", "BID_WITH_CONDITIONS"})
ALLOWED_DEADLINE_SCOPES = frozenset({"", "realistic", "open", "closing_soon", "all"})


def default_realistic_min_days() -> float:
    """Return configured minimum actionable bid-prep days (defaults to 5.0 days)."""
    try:
        return resolve_min_days_left(None, load_scoring_config())
    except Exception:
        return 5.0


def compute_deadline_metrics(
    end_date_str: str,
    *,
    now: datetime.datetime | None = None,
) -> tuple[float | None, int | None, float]:
    """Return ``(rem_days_float, days_left_int, sort_timestamp)`` for a portal date string."""
    dt = parse_gem_date(end_date_str)
    if dt is None:
        return None, None, float("inf")
    ref_now = now or datetime.datetime.now()
    eff_dt = (
        dt.replace(hour=23, minute=59, second=59)
        if dt.hour == 0 and dt.minute == 0 and dt.second == 0
        else dt
    )
    rem = (eff_dt - ref_now).total_seconds() / 86400.0
    days_int = math.ceil(rem) if rem > 0 else math.floor(rem)
    return rem, days_int, eff_dt.timestamp()


def matches_deadline_scope(
    end_date_str: str,
    deadline_scope: str = "",
    *,
    now: datetime.datetime | None = None,
    min_days: float | None = None,
) -> bool:
    """Evaluate whether ``end_date_str`` satisfies ``deadline_scope``."""
    scope = (deadline_scope or "").strip().lower()
    if scope in ("", "all"):
        return True
    if scope not in ALLOWED_DEADLINE_SCOPES:
        raise ValueError("deadline_scope must be 'realistic', 'open', 'closing_soon', or 'all'.")
    eff_min = default_realistic_min_days() if min_days is None else float(min_days)
    rem, _days_int, _ts = compute_deadline_metrics(end_date_str, now=now)
    if rem is None:
        return False
    if scope == "open":
        return rem > 0
    if scope == "closing_soon":
        return 0 < rem < eff_min
    return rem >= eff_min


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def resolve_vendor_est_value(
    scraped: dict[str, Any] | None,
    analysis: dict[str, Any] | None,
    crm_row: dict[str, Any] | None = None,
) -> tuple[float | None, bool]:
    """Return ``(est_value_inr, is_estimated)`` without ever exposing EMD.

    Uses stated Estimated Bid Value when available, else GeMSentry's EMD-derived
    ``analysis['est_value_inr']`` estimate, else ``(None, False)``.
    """
    an = analysis if isinstance(analysis, dict) else {}
    val = an.get("est_value_inr")
    is_est = bool(an.get("est_value_estimated", False))

    if val is None and crm_row and crm_row.get("est_value_inr") is not None:
        val = crm_row.get("est_value_inr")
    if val is None and scraped and scraped.get("est_value_inr") is not None:
        val = scraped.get("est_value_inr")

    if val is None:
        return None, False
    try:
        num = float(val)
        return (num, is_est) if num > 0 else (None, False)
    except (TypeError, ValueError):
        return None, False


def sanitize_vendor_pack_for_vendor(
    pack: dict[str, Any] | None,
    pack_files: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return only vendor-safe fields of a Vendor Pack (strip admin warnings & Dell internals)."""
    p = pack or {}
    visible_files = [
        {
            "id": f["id"],
            "pack_file_id": f["id"],
            "filename": redact_bid_identifiers(f["clean_filename"]) or "Document.pdf",
            "clean_filename": redact_bid_identifiers(f["clean_filename"]) or "Document.pdf",
            "file_kind": f["file_kind"],
            "mime_type": f["mime_type"],
            "size_bytes": f["size_bytes"],
            "ai_description": redact_bid_identifiers(f.get("ai_description") or ""),
            "duplicate_count": f.get("duplicate_count", 1),
            "inline_url": f["inline_url"],
            "download_url": f["download_url"],
            "source": "vendor_pack",
        }
        for f in (pack_files or [])
        if f.get("vendor_visible", 1) and f.get("file_kind") != "rfp"
    ]
    return {
        "ref_code": p.get("ref_code") or "",
        "extraction_source": p.get("extraction_source") or "deterministic",
        "summary_brief": redact_bid_identifiers(p.get("summary_brief") or ""),
        "scope_items": p.get("scope_items") or [],
        "technical_specs": p.get("technical_specs") or [],
        "atc_terms": p.get("atc_terms") or [],
        "warranty_summary": redact_bid_identifiers(p.get("warranty_summary") or ""),
        "delivery_summary": redact_bid_identifiers(p.get("delivery_summary") or ""),
        "is_ai_shortlisted": bool(p.get("is_ai_shortlisted", False)),
        "files": visible_files,
    }


def _load_all_scraped_records(service) -> dict[str, dict[str, Any]]:
    troot = service._tenders_root()
    try:
        return storage.load_existing_metadata(tenders_dir=troot) or {}
    except Exception as exc:
        logger.warning("Could not load scraped metadata for vendor feed: %s", exc)
        return {}


def resolve_target_company_for_feed(
    service, caller_user: dict[str, Any], requested_company_id: str | None = None
) -> dict[str, Any]:
    is_admin = service._is_admin(caller_user)
    if is_admin:
        cid = (requested_company_id or "rajiv_mital").strip()
    else:
        cid = (caller_user.get("company_id") or "").strip()
        if not cid:
            raise PermissionError("Forbidden: user has no assigned company.")
        if requested_company_id and requested_company_id.strip() != cid:
            raise PermissionError("Forbidden: cannot access another company's vendor feed.")

    company = service.repo.get_company(cid)
    if not company:
        raise LookupError(f"Unknown company_id: {cid}")
    return company


def build_company_vendor_feed(
    service,
    caller_user: dict[str, Any],
    *,
    company_id: str | None = None,
    window: str = "selected",
    q: str = "",
    vendor_decision: str = "",
    deadline_scope: str = "realistic",
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Build the two-window vendor tender feed:

    - ``window="scraped"``: ALL active scraped tenders matching the vendor's business line
      (e.g. ``drone`` for Dylog ITES / Rajiv Mittal) + any explicitly assigned dossiers.
    - ``window="selected"``: ONLY Selected / Shortlisted tenders (Office Dell AI shortlist,
      GeMSentry Shortlisted / Pursue, or Admin-assigned non-rejected folder items).
    - ``deadline_scope="realistic"`` (default): Only tenders closing in >= ``min_days_to_bid``
      days (default 5d). Supports ``"open"``, ``"closing_soon"``, and ``"all"``.
    """
    service.ensure_initialized()
    norm_deadline = (deadline_scope or "realistic").strip().lower()
    if norm_deadline not in ALLOWED_DEADLINE_SCOPES:
        raise ValueError("deadline_scope must be 'realistic', 'open', 'closing_soon', or 'all'.")

    ref_now = now or datetime.datetime.now()
    eff_min_days = default_realistic_min_days()

    company = resolve_target_company_for_feed(service, caller_user, company_id)
    cid = company["id"]
    is_admin = service._is_admin(caller_user)
    is_conf_vendor = bool(caller_user.get("role") == "vendor" and company.get("confidential_mode", 1))
    auto_bline = (company.get("auto_business_line") or "").strip().lower()

    scraped_map = _load_all_scraped_records(service)
    crm_rows = service.repo.list_crm_tenders(company_id=cid)
    crm_by_bid = {r["bid_no"]: r for r in crm_rows}
    packs_by_bid = service.repo.list_vendor_packs_map()
    file_counts_map = service.repo.list_vendor_pack_files_counts_map(vendor_only=True)

    candidate_bids: list[str] = []
    seen_bids: set[str] = set()

    # 1. Include scraped tenders matching auto_business_line (e.g. "drone")
    if auto_bline:
        for bid_no, rec in scraped_map.items():
            an = rec.get("analysis") or {}
            if norm_deadline != "all" and (an.get("is_expired") or an.get("auto_reject")):
                continue
            rec_bl = ((an.get("business_line") or {}).get("id") or "").strip().lower()
            pack_bl = ((packs_by_bid.get(bid_no) or {}).get("business_line_id") or "").strip().lower()
            if rec_bl == auto_bline or pack_bl == auto_bline:
                seen_bids.add(bid_no)
                candidate_bids.append(bid_no)

    # 2. Include any explicitly assigned CRM tenders for this company
    for bid_no in crm_by_bid:
        if bid_no not in seen_bids:
            seen_bids.add(bid_no)
            candidate_bids.append(bid_no)

    all_items: list[dict[str, Any]] = []
    selected_count = 0
    archived_hidden = 0

    for bid_no in candidate_bids:
        scraped = scraped_map.get(bid_no)
        crm_row = crm_by_bid.get(bid_no)
        pack = packs_by_bid.get(bid_no)
        end_date_val = (crm_row or {}).get("end_date") or (scraped or {}).get("end_date") or ""

        if not matches_deadline_scope(
            end_date_val,
            norm_deadline,
            now=ref_now,
            min_days=eff_min_days,
        ):
            archived_hidden += 1
            continue

        _rem_float, days_int, sort_ts = compute_deadline_metrics(end_date_val, now=ref_now)
        an = (scraped or {}).get("analysis") or {}
        if not an and crm_row and crm_row.get("metadata_json"):
            try:
                an = json.loads(crm_row["metadata_json"])
            except ValueError:
                an = {}

        ref_code = (pack or {}).get("ref_code") or make_ref_code(bid_no)
        if pack is None:
            det = extract_deterministic_sections("", scraped, an)
            brief = det["summary_brief"]
        else:
            brief = pack.get("summary_brief") or ""

        crm_stage = str((crm_row or {}).get("stage") or "").lower()
        explicitly_rejected = (
            crm_stage in ("rejected", "dropped")
            or ((scraped or {}).get("status") == "Rejected" and (scraped or {}).get("status_source") == "manual")
        )

        ai_short = bool((pack or {}).get("is_ai_shortlisted"))
        gem_short = bool(
            (scraped or {}).get("status") == "Shortlisted"
            or an.get("recommendation") == "Pursue"
        )
        crm_assigned = bool(crm_row and crm_stage not in ("rejected", "dropped"))
        is_selected = (not explicitly_rejected) and (ai_short or gem_short or crm_assigned)
        if is_selected:
            selected_count += 1

        selection_reasons: list[str] = []
        if ai_short:
            selection_reasons.append("AI Capability Shortlist")
        if crm_assigned:
            selection_reasons.append("Assigned to Vendor")
        elif gem_short:
            selection_reasons.append("Shortlisted")

        est_val, est_is_approx = resolve_vendor_est_value(scraped, an, crm_row)
        raw_title = (
            (crm_row or {}).get("title")
            or (scraped or {}).get("title")
            or an.get("primary_item")
            or "Procurement Requirement"
        )
        clean_title = redact_bid_identifiers(str(raw_title)) or "Procurement Requirement"
        dept = (crm_row or {}).get("department") or (scraped or {}).get("department") or an.get("buyer_dept") or ""
        org = (crm_row or {}).get("organisation") or an.get("buyer_org") or dept or ""
        loc = (
            (crm_row or {}).get("location")
            or an.get("consignee_state")
            or (scraped or {}).get("location")
            or ""
        )
        wcat = (
            (crm_row or {}).get("work_category")
            or ((an.get("business_line") or {}).get("label") if isinstance(an, dict) else "")
            or company.get("category")
            or "Drone / UAV"
        )
        decision = str((crm_row or {}).get("vendor_decision") or "pending").upper()
        if decision not in ("YES", "NO", "CLARIFICATION"):
            decision = "PENDING"

        p_counts = file_counts_map.get(bid_no) or {"total": 0}
        non_rfp_crm_files = [
            f for f in ((crm_row or {}).get("files") or []) if f.get("file_kind") != "rfp"
        ]
        doc_count = max(int(p_counts.get("total", 0)), len(non_rfp_crm_files))

        entry: dict[str, Any] = {
            "ref_code": ref_code,
            "crm_tender_id": (crm_row or {}).get("id"),
            "sl_no": (crm_row or {}).get("sl_no"),
            "company_id": cid,
            "subfolder_name": (crm_row or {}).get("subfolder_name") or "",
            "title": clean_title,
            "summary_brief": redact_bid_identifiers(brief),
            "organisation": redact_bid_identifiers(str(org)),
            "department": redact_bid_identifiers(str(dept)),
            "location": redact_bid_identifiers(str(loc)),
            "work_category": wcat,
            "quantity": str((scraped or {}).get("quantity") or ""),
            "start_date": (crm_row or {}).get("start_date") or (scraped or {}).get("start_date") or "",
            "end_date": end_date_val,
            "days_left": days_int,
            "est_value_inr": est_val,
            "est_value_estimated": est_is_approx,
            "is_selected": is_selected,
            "selection_badges": selection_reasons,
            "extraction_source": (pack or {}).get("extraction_source") or "deterministic",
            "vendor_decision": decision,
            "vendor_remarks": (crm_row or {}).get("vendor_remarks") or "",
            "file_count": doc_count,
            "file_breakdown": p_counts,
            "_sort_ts": sort_ts,
        }
        if is_admin and not is_conf_vendor:
            entry["bid_no"] = bid_no
            entry["dell_decision"] = (pack or {}).get("dell_decision") or ""
            entry["dell_one_line"] = (pack or {}).get("dell_one_line") or ""

        all_items.append(entry)

    # Sort: Selected first (in scraped view), then pending decisions, then soonest deadline
    all_items.sort(
        key=lambda x: (
            0 if x["is_selected"] else 1,
            0 if x["vendor_decision"] == "PENDING" else 1,
            x["_sort_ts"],
            -(x["sl_no"] or 0),
            x["ref_code"],
        )
    )
    for item in all_items:
        item.pop("_sort_ts", None)

    norm_win = (window or "selected").strip().lower()
    filtered = [x for x in all_items if x["is_selected"]] if norm_win == "selected" else list(all_items)

    if vendor_decision and vendor_decision.strip():
        want_dec = vendor_decision.strip().upper()
        filtered = [x for x in filtered if x["vendor_decision"] == want_dec]

    if q and q.strip():
        terms = [t for t in q.strip().lower().split() if t]
        filtered = [
            x
            for x in filtered
            if all(
                term
                in " ".join(
                    [
                        x["ref_code"],
                        str(x.get("sl_no") or ""),
                        x["title"],
                        x["summary_brief"],
                        x["organisation"],
                        x["department"],
                        x["location"],
                        x["work_category"],
                    ]
                ).lower()
                for term in terms
            )
        ]

    return {
        "company": {
            "id": company["id"],
            "name": company["name"],
            "category": company["category"],
            "auto_business_line": auto_bline,
        },
        "window": "selected" if norm_win == "selected" else "scraped",
        "deadline_scope": norm_deadline,
        "counts": {
            "scraped_total": len(all_items),
            "selected_total": selected_count,
            "archived_hidden": archived_hidden,
            "min_days_to_bid": eff_min_days,
            "filtered": len(filtered),
        },
        "tenders": filtered,
    }


def resolve_identifier_to_bid_no(service, identifier: str) -> str | None:
    """Resolve ``VP-XXXXXXXX``, ``crm_tender_id``, or ``bid_no`` into canonical ``bid_no``."""
    ident = (identifier or "").strip()
    if not ident:
        return None
    if ident.upper().startswith("VP-"):
        pack = service.repo.get_vendor_pack_by_ref(ident)
        if pack:
            return pack["bid_no"]
        # Scan scraped metadata if pack row wasn't persisted yet
        for bid_no in _load_all_scraped_records(service):
            if make_ref_code(bid_no).upper() == ident.upper():
                return bid_no
        for r in service.repo.list_crm_tenders():
            if make_ref_code(r["bid_no"]).upper() == ident.upper():
                return r["bid_no"]
        return None
    if ident.isdigit():
        row = service.repo.get_crm_tender(int(ident))
        if row:
            return row["bid_no"]
    return ident


def check_vendor_can_view_bid(service, caller_user: dict[str, Any], bid_no: str) -> dict[str, Any]:
    """Verify that a non-admin vendor user is authorized to inspect ``bid_no``."""
    company = resolve_target_company_for_feed(service, caller_user)
    cid = company["id"]
    assignments = [
        a for a in service.repo.get_assignments_for_bid(bid_no) if a["company_id"] == cid
    ]
    scope = (caller_user.get("subfolder_scope") or "").strip().lower()
    if scope:
        scoped = [a for a in assignments if (a.get("subfolder_slug") or "").lower() == scope]
        if not scoped:
            raise PermissionError("Forbidden: tender is outside your subfolder scope.")
        return company

    if assignments:
        return company

    auto_bline = (company.get("auto_business_line") or "").strip().lower()
    if auto_bline:
        scraped, _ = service._get_scraped_record(bid_no)
        pack = service.repo.get_vendor_pack(bid_no)
        rec_bl = ((((scraped or {}).get("analysis") or {}).get("business_line") or {}).get("id") or "").strip().lower()
        pack_bl = ((pack or {}).get("business_line_id") or "").strip().lower()
        if rec_bl == auto_bline or pack_bl == auto_bline:
            return company

    raise PermissionError("Forbidden: tender is not in your company's assigned category or folder.")


def submit_vendor_feed_decision(
    service,
    identifier: str,
    caller_user: dict[str, Any],
    vendor_decision: str,
    vendor_remarks: str = "",
    company_id: str | None = None,
) -> dict[str, Any]:
    """Record a vendor's YES/NO/CLARIFICATION decision from either window (auto-creating CRM row if needed)."""
    service.ensure_initialized()
    bid_no = resolve_identifier_to_bid_no(service, identifier)
    if not bid_no:
        raise LookupError("Tender reference not found.")

    if service._is_admin(caller_user):
        company = resolve_target_company_for_feed(service, caller_user, company_id)
    else:
        company = check_vendor_can_view_bid(service, caller_user, bid_no)

    cid = company["id"]
    existing = [a for a in service.repo.get_assignments_for_bid(bid_no) if a["company_id"] == cid]
    if existing:
        crm_id = int(existing[0]["id"])
    else:
        sfs = service.repo.list_subfolders(cid)
        sf = sfs[0] if sfs else service.create_subfolder(cid, "General")
        scraped, _ = service._get_scraped_record(bid_no)
        an = (scraped or {}).get("analysis") or {}
        est_val, _ = resolve_vendor_est_value(scraped, an, None)
        created = service.repo.upsert_tender(
            {
                "bid_no": bid_no,
                "bid_slug": safe_bid_slug(bid_no),
                "company_id": cid,
                "subfolder_id": sf["id"],
                "title": (scraped or {}).get("title") or an.get("primary_item") or "Procurement Requirement",
                "organisation": an.get("buyer_org") or (scraped or {}).get("department") or "",
                "department": (scraped or {}).get("department") or "",
                "location": an.get("consignee_state") or "",
                "work_category": ((an.get("business_line") or {}).get("label") if isinstance(an, dict) else "") or company.get("category") or "Drone / UAV",
                "source_id": (scraped or {}).get("source_id") or "gem",
                "source_name": (scraped or {}).get("source_name") or "GEM",
                "start_date": (scraped or {}).get("start_date") or "",
                "end_date": (scraped or {}).get("end_date") or "",
                "est_value_inr": est_val,
                "stage": "shortlisted",
                "metadata_json": json.dumps(an, ensure_ascii=False) if an else "{}",
            }
        )
        crm_id = int(created["id"])

    return service.update_decision(
        crm_id,
        caller_user,
        vendor_decision=vendor_decision,
        vendor_remarks=vendor_remarks,
    )


def ingest_dell_shortlist_sync(service, payload: dict[str, Any]) -> dict[str, Any]:
    """Ingest review results from Office Dell's ``tender-ai-review`` service.

    Marks ``BID`` / ``BID_WITH_CONDITIONS`` items as ``is_ai_shortlisted = 1``,
    pins ``Shortlisted`` in GeMSentry (unless manually rejected), and queues
    Office Desktop Vendor Pack extraction for Drone tenders.
    """
    service.ensure_initialized()
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("items must be a list of reviewed tender objects.")

    now_iso = _utc_now_iso()
    processed = 0
    shortlisted_count = 0
    drone_shortlisted = 0
    tenders_to_queue: list[dict[str, Any]] = []

    for entry in raw_items[:500]:
        if not isinstance(entry, dict):
            continue
        review = entry.get("review") if isinstance(entry.get("review"), dict) else entry
        tender_obj = entry.get("tender") if isinstance(entry.get("tender"), dict) else {}
        bid_no = str(
            review.get("bid_no") or tender_obj.get("bid_no") or entry.get("bid_no") or ""
        ).strip()
        if not bid_no or len(bid_no) > 128:
            continue

        decision = str(review.get("decision") or "").strip().upper()
        if decision not in ("BID", "BID_WITH_CONDITIONS", "NEED_MORE_INFO", "DO_NOT_BID"):
            continue

        scraped, ws_dir = service._get_scraped_record(bid_no)
        base_rec = scraped or tender_obj or {}
        an = base_rec.get("analysis") or {}
        bline_id = str(((an.get("business_line") or {}).get("id") if isinstance(an, dict) else "") or "").lower()
        if not bline_id:
            title_low = str(base_rec.get("title") or "").lower()
            if any(tok in title_low for tok in ("drone", "uav", "quadcopter", "unmanned aerial", "rpas")):
                bline_id = "drone"

        is_short = decision in SHORTLIST_DELL_DECISIONS
        ref_code = make_ref_code(bid_no)
        existing_pack = service.repo.get_vendor_pack(bid_no)

        # Build deterministic brief from Dell's `what_is_asked` if no agy pack exists yet
        det = extract_deterministic_sections("", base_rec, an, dell_review=review)
        pack_update: dict[str, Any] = {
            "bid_no": bid_no,
            "bid_slug": safe_bid_slug(bid_no),
            "ref_code": (existing_pack or {}).get("ref_code") or ref_code,
            "business_line_id": bline_id or ((existing_pack or {}).get("business_line_id") or ""),
            "dell_decision": decision,
            "dell_one_line": str(review.get("one_line") or "")[:500],
            "dell_review_json": review,
            "dell_synced_at": now_iso,
            "is_ai_shortlisted": 1 if is_short else 0,
        }
        if not existing_pack or existing_pack.get("extraction_source") != "agy":
            pack_update["summary_brief"] = det["summary_brief"]
            pack_update["delivery_summary"] = det["delivery_summary"]

        service.repo.upsert_vendor_pack(pack_update)
        processed += 1

        if is_short:
            shortlisted_count += 1
            if bline_id == "drone":
                drone_shortlisted += 1
            if ws_dir and (scraped or {}).get("status") != "Rejected":
                try:
                    storage.update_record(
                        bid_no,
                        {"status": "Shortlisted"},
                        tenders_dir=ws_dir,
                    )
                except Exception as exc:
                    logger.debug("Could not update shortlisted status for %s: %s", bid_no, exc)

        if bline_id == "drone" and base_rec:
            tenders_to_queue.append(base_rec)

    if tenders_to_queue:
        vendor_pack_worker.enqueue_scraped_drone_tenders(tenders_to_queue)

    return {
        "status": "ok",
        "processed_count": processed,
        "shortlisted_count": shortlisted_count,
        "drone_shortlisted_count": drone_shortlisted,
        "synced_at": now_iso,
    }
