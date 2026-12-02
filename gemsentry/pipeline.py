"""Workspace refresh, PDF analysis and external-portal ingest pipelines."""

import datetime
import logging_setup
import nlp_classifier
import os
import paths
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed

from gemsentry.analysis import analyze_from_card, analyze_rfp_pdf, rederive_analysis
from gemsentry.config_store import load_scoring_config
from gemsentry.constants import logger
from gemsentry.defaults import DEFAULT_SCORING_CONFIG
from gemsentry.profile import get_active_workspace, load_company_profile, workspace_paths
from gemsentry.scoring.dates import evaluate_date_window
from gemsentry.scoring.verdict import apply_verdict, finalize_auto_reject
from gemsentry.sources.attribution import build_host_index, derive_source
from gemsentry.sources.gem.client import (
    DEFAULT_DOWNLOAD_TIMEOUT, is_pdf_file, looks_like_pdf_url,
)
from gemsentry.sources.gem.policy import GEM_MANUAL_IMPORT_NOTICE, GEM_MODE
from gemsentry.sources.http import download_external_pdf
from gemsentry.sources.registry import SourceRegistry
from gemsentry.storage import (
    auto_export_summary, build_pdf_index, load_existing_metadata, save_metadata,
)
from gemsentry.textutils import get_date_folder_name, sanitize_filename, today_iso


def _card_meta(tender):
    return {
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
    }


def _analyze_one(job, scoring_cfg, company_profile):
    """Worker body: analyze a single PDF. Must stay picklable (module level)."""
    _tender, pdf_path, _date_info = job
    return analyze_rfp_pdf(
        pdf_path,
        start_date_str=_tender.get("start_date"),
        end_date_str=_tender.get("end_date"),
        scoring_config=scoring_cfg,
        company_profile=company_profile,
        card_meta=_card_meta(_tender),
    )


def _default_analysis_workers():
    """Leave a core free so the UI thread stays responsive during a scrape."""
    return max(1, min(4, (os.cpu_count() or 2) - 1))


def analyze_downloaded_pdfs(jobs, scoring_cfg, company_profile, workers=0):
    """Analyze ``[(tender, pdf_path, date_info)]`` and apply each verdict.

    PDF text extraction is pure-Python and GIL-bound, so threads would not
    help; a process pool does. Any pool failure (spawn refused, a worker
    dying) falls back to analyzing the remaining PDFs in-process -- a slow
    scrape is always better than a failed one.
    """
    if not jobs:
        return

    workers = workers or _default_analysis_workers()
    results = {}

    if workers > 1 and len(jobs) > 1:
        try:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(_analyze_one, job, scoring_cfg, company_profile): index
                    for index, job in enumerate(jobs)
                }
                for done, future in enumerate(as_completed(futures), 1):
                    index = futures[future]
                    try:
                        results[index] = future.result()
                    except Exception as exc:
                        logger.warning("PDF analysis failed for %s: %s", jobs[index][1], exc)
                        results[index] = None
                    if done % 25 == 0:
                        logger.info("Analyzed %d/%d PDFs...", done, len(jobs))
        except Exception as exc:
            logger.warning("Parallel analysis unavailable (%s); falling back to sequential.", exc)

    for index, job in enumerate(jobs):
        tender, pdf_path, date_info = job
        if index in results:
            analysis = results[index]
        else:
            try:
                analysis = _analyze_one(job, scoring_cfg, company_profile)
            except Exception as exc:
                logger.warning("PDF analysis failed for %s: %s", pdf_path, exc)
                analysis = None

        if analysis:
            if analysis.get("auto_reject") or date_info.get("auto_reject"):
                finalize_auto_reject(analysis, date_info)
            # BE-25: status derives from the fit-gated recommendation;
            # manual pins (status_source == "manual") are preserved.
            apply_verdict(tender, analysis)
        else:
            apply_verdict(tender, analyze_from_card(tender, scoring_cfg, company_profile))

    logger.info("Analyzed %d PDF(s).", len(jobs))


def refresh_cached_verdict(tender, scoring_cfg, company_profile):
    """Recompute the date-sensitive layer of an already-analyzed tender.

    Uses the signals already stored on the analysis, so there is no PDF read
    and nothing is re-downloaded. Returns True when the refresh actually
    changed the automated verdict. ``apply_verdict`` keeps a manually pinned
    workflow status, so a user's decision survives the update.
    """
    analysis = tender.get("analysis")
    if not isinstance(analysis, dict) or analysis.get("analysis_status") != "ok":
        return False

    before = (analysis.get("recommendation"), bool(analysis.get("is_expired")))
    refreshed = rederive_analysis(tender, analysis, scoring_cfg, company_profile)
    apply_verdict(tender, refreshed)
    after = (refreshed.get("recommendation"), bool(refreshed.get("is_expired")))
    if after != before:
        logger.debug(
            "Refreshed cached verdict for Bid %s: %s -> %s",
            tender.get("bid_no"), before, after,
        )
        return True
    return False


def plan_downloads(tenders, scoring_cfg, company_profile, downloads_dir,
                   pdf_index=None, host_index=None, skip_zero_relevance=True):
    """Split ``tenders`` into what to fetch and what can be analyzed already.

    Returns ``(to_download, to_analyze)``, both lists of
    ``(tender, pdf_path, date_info)``. Tenders that will never get a PDF are
    scored from their listing metadata here and appear in neither list.

    Every skip is a deliberate saving: an expired bid, a bid with no
    business-line match, and -- since the multi-source refactor -- a bid from a
    portal this stage cannot read at all.
    """
    if pdf_index is None:
        pdf_index = build_pdf_index(downloads_dir)
    if host_index is None:
        # Portal attribution for the download gate. Built once: the same host
        # index serves every tender in the plan.
        host_index = build_host_index(SourceRegistry().sources)

    to_analyze = []   # (tender, abs_pdf_path, date_info)
    to_download = []  # (tender, save_path, date_info)
    skipped_date = skipped_fit = 0
    external_portals = Counter()

    refreshed_cached = 0

    for tender in tenders:
        bid_no = tender["bid_no"]

        # 1. Already processed, with its PDF still on disk. Skipping the
        # download is right; skipping the *scoring* was not -- the verdict
        # depends on today's date, so a bid that has since expired kept the
        # "Pursue" it earned when it still had weeks to run, and was never
        # requeued because nothing about its listing had changed. Re-derive
        # the date-dependent layer from stored signals: no PDF I/O, no fetch.
        if tender.get("downloaded") and tender.get("analysis") and tender.get("local_pdf_path"):
            lp = tender["local_pdf_path"]
            lp_abs = lp if os.path.isabs(lp) else os.path.join(paths.ROOT, lp)
            if os.path.exists(lp_abs):
                if refresh_cached_verdict(tender, scoring_cfg, company_profile):
                    refreshed_cached += 1
                continue

        sanitized_bid = sanitize_filename(bid_no)
        date_info = evaluate_date_window(
            tender.get("start_date"), tender.get("end_date"), scoring_cfg
        )

        # 2. Reuse a PDF we already have on disk — but only if it is
        # actually a PDF. A previous run that saved an HTML interstitial
        # as .pdf must not be treated as cached.
        existing_rel = pdf_index.get(f"{sanitized_bid}.pdf")
        if existing_rel:
            existing_abs = os.path.join(paths.ROOT, existing_rel)
            if os.path.exists(existing_abs) and not is_pdf_file(existing_abs):
                logger.warning(
                    "Ignoring non-PDF cache at %s for Bid %s.",
                    existing_rel, bid_no,
                )
            else:
                tender["downloaded"] = True
                tender["local_pdf_path"] = existing_rel
                to_analyze.append((tender, existing_abs, date_info))
                continue

        # 3. Portal gate — this stage speaks GeM only. Tenders from the other
        # portals keep their listing-level score and stay visible on the
        # dashboard as card-only; their documents are laid out nothing like a
        # GeM RFP, so fetching them buys no signal, and an unreachable portal
        # would stall the whole run behind its connect timeouts.
        source_id, source_name = derive_source(tender, host_index)
        if source_id != "gem":
            card_analysis = analyze_from_card(tender, scoring_cfg, company_profile)
            card_analysis.setdefault("reasons", []).append(
                f"PDF not fetched: {source_name} documents are outside the "
                f"GeM RFP parser's format; scored from listing metadata only."
            )
            tender["downloaded"] = False
            apply_verdict(tender, card_analysis)
            external_portals[source_name] += 1
            continue

        # 4. Date window — never download what auto-rejects anyway
        if date_info.get("auto_reject"):
            reason = "expired" if date_info.get("is_expired") else "closing too soon"
            # debug: repeats for every stale bid on every run — the plan
            # summary line below reports the aggregate count.
            logger.debug(f"Skipping download for Bid {bid_no}: auto-reject ({reason}).")
            tender["downloaded"] = False
            apply_verdict(
                tender, analyze_from_card(tender, scoring_cfg, company_profile)
            )
            skipped_date += 1
            continue

        # 5. Fit-first policy — zero card relevance (no business-line keyword
        # match, or exclusion veto) means the bid Drops no matter what the PDF
        # says, so skip the download too. The dashboard's "Fetch PDF &
        # Re-analyze" button is the override.
        if skip_zero_relevance:
            card_analysis = analyze_from_card(tender, scoring_cfg, company_profile)
            if not card_analysis.get("business_line"):
                card_analysis.setdefault("reasons", []).append(
                    "Download skipped: no business-line keyword match in "
                    "card title (fit-first download policy)."
                )
                tender["downloaded"] = False
                apply_verdict(tender, card_analysis)
                skipped_fit += 1
                continue

        # 6. Portal / URL gate — listing HTML (BHEL Drupal pages, etc.)
        # is not an RFP PDF. Fetching it would save HTML under .pdf.
        if not looks_like_pdf_url(tender.get("pdf_url")):
            card_analysis = analyze_from_card(tender, scoring_cfg, company_profile)
            card_analysis.setdefault("reasons", []).append(
                "PDF not fetched: document URL is an HTML listing page, "
                "not a bid PDF."
            )
            tender["downloaded"] = False
            apply_verdict(tender, card_analysis)
            continue

        nlp_res = nlp_classifier.classify_tender(tender)
        tender["domain"] = nlp_res["domain"]
        tender["nlp_category"] = nlp_res["domain_label"]
        domain_folder = nlp_res["domain"]
        target_dir = os.path.join(
            downloads_dir, domain_folder, get_date_folder_name(), sanitized_bid
        )
        to_download.append(
            (tender, os.path.join(target_dir, f"{sanitized_bid}.pdf"), date_info)
        )

    skipped_external = sum(external_portals.values())
    logger.info(
        f"PDF plan: {len(to_download)} GeM bid(s) without a PDF on disk, {len(to_analyze)} "
        f"reusable from disk, {skipped_date} skipped (date), "
        f"{skipped_fit} skipped (zero relevance), "
        f"{skipped_external} skipped (non-GeM portal), "
        f"{refreshed_cached} cached verdict(s) refreshed."
    )
    if skipped_external:
        logger.info(
            "Card-scored only (no PDF parsing for these portals): %s",
            ", ".join(
                f"{name} ({count})" for name, count in external_portals.most_common()
            ),
        )

    return to_download, to_analyze


def refresh_listing_metadata(existing, discovered):
    """Refresh portal facts, preserving downloaded documents and user decisions."""
    changed = False
    for key in (
        "title", "primary_item", "item_category", "quantity", "department",
        "start_date", "end_date", "pdf_url", "est_value_inr",
        "gem_result_bid_no", "gem_parent_bid_no", "gem_document_id",
    ):
        value = discovered.get(key)
        if value not in (None, "", "N/A"):
            changed = changed or existing.get(key) != value
            existing[key] = value
    if changed and existing.get("analysis"):
        # The download planner will re-use the local PDF and re-analyze it.
        # Otherwise its processed-record shortcut keeps the expired verdict.
        existing["analysis"] = None


def _score_without_pdf(tender, scoring_cfg, company_profile):
    """Score a GeM bid whose PDF is not on disk from its stored listing data."""
    analysis = analyze_from_card(tender, scoring_cfg, company_profile)
    analysis.setdefault("reasons", []).append(
        "PDF not on disk: GeM documents are not downloaded automatically. "
        "Import the bid PDF to analyse it in full."
    )
    tender["downloaded"] = False
    apply_verdict(tender, analysis)


def scrape(log_callback=None, telemetry: dict | None = None):
    """Refresh the active workspace's stored tenders. GeM itself is not queried.

    GeM blocks automated access (see ``gemsentry.sources.gem.policy``), so new
    GeM bids arrive through ``gemsentry.gem_import``. This step re-derives the
    date-dependent verdicts, analyses any bid PDF already on disk that has
    none yet, and card-scores GeM bids whose PDF was never imported. The
    other portals are queried by the caller after this step.

    Returns ``(stored_tenders, new_count)``; ``new_count`` is always 0 here.
    """
    logging_setup.setup_logging()
    cb_handler = logging_setup.attach_callback(log_callback) if log_callback else None
    logging_setup.start_scrape_session()
    try:
        paths.ensure_dirs()
        company_profile = load_company_profile()
        scoring_cfg = load_scoring_config()
        workspace = get_active_workspace(company_profile)
        tenders_dir, downloads_dir = workspace_paths(workspace)
        os.makedirs(downloads_dir, exist_ok=True)
        if workspace:
            logger.info(f"Active preset workspace: '{workspace}' → {paths.repo_relative(tenders_dir)}")

        logger.info("%s", GEM_MANUAL_IMPORT_NOTICE)
        if telemetry is not None:
            telemetry.update({"gem_mode": GEM_MODE})

        tenders_list = list(load_existing_metadata(tenders_dir).values())
        logger.info(f"--- Refreshing {len(tenders_list)} stored tender(s) ---")
        dl_policy = scoring_cfg.get("download_policy") or DEFAULT_SCORING_CONFIG["download_policy"]
        without_pdf, to_analyze = plan_downloads(
            tenders_list, scoring_cfg, company_profile, downloads_dir,
            skip_zero_relevance=bool(dl_policy.get("skip_zero_relevance_download", True)),
        )
        for tender, _save_path, _date_info in without_pdf:
            _score_without_pdf(tender, scoring_cfg, company_profile)
        if without_pdf:
            logger.info(
                "%d GeM bid(s) have no PDF on disk and were scored from listing data; "
                "import their PDFs for a full analysis.", len(without_pdf),
            )

        analyze_downloaded_pdfs(
            to_analyze, scoring_cfg, company_profile,
            workers=int(dl_policy.get("analysis_workers", 0) or 0),
        )

        # save_metadata folds back any status the user pinned while this run
        # was working, and raises if the commit fails -- so returning its list
        # (rather than our own snapshot) is what actually landed on disk.
        stored = save_metadata(tenders_list, tenders_dir)
        auto_export_summary(tenders_dir, downloads_dir)
        try:
            from gemsentry.crm.vendor_pack import vendor_pack_worker
            vendor_pack_worker.enqueue_scraped_drone_tenders(stored)
        except Exception as vp_exc:
            logger.debug("Vendor pack background queue skipped: %s", vp_exc)
        return stored, 0
    finally:
        logging_setup.end_scrape_session()
        logging_setup.detach_handler(cb_handler)


def _try_download_and_analyze_external_pdf(
    record, date_info, downloads_dir, host_index, tls_by_source, scoring_cfg, company_profile
):
    """Fetch and parse a public PDF for an external tender when un-gated and relevant."""
    pdf_url = record.get("pdf_url") or ""
    if not looks_like_pdf_url(pdf_url):
        return None
    source_id = record.get("source_id") or ""
    verify_tls = tls_by_source.get(source_id, True)
    dl_policy = scoring_cfg.get("download_policy") or DEFAULT_SCORING_CONFIG["download_policy"]
    dl_timeout = max(5, min(45, int(dl_policy.get("download_timeout") or DEFAULT_DOWNLOAD_TIMEOUT)))

    sanitized_bid = sanitize_filename(record["bid_no"])
    domain_folder = record.get("domain") or "uncategorized_general"
    target_dir = os.path.join(downloads_dir, domain_folder, get_date_folder_name(), sanitized_bid)
    save_path = os.path.join(target_dir, f"{sanitized_bid}.pdf")

    if not download_external_pdf(
        pdf_url,
        save_path,
        host_index,
        verify_tls=verify_tls,
        timeout=dl_timeout,
        allowed_root=downloads_dir,
    ):
        return None

    record["downloaded"] = True
    record["local_pdf_path"] = paths.repo_relative(save_path)
    pdf_analysis = analyze_rfp_pdf(
        save_path,
        start_date_str=record.get("start_date"),
        end_date_str=record.get("end_date"),
        scoring_config=scoring_cfg,
        company_profile=company_profile,
        card_meta=_card_meta(record),
    )
    if pdf_analysis and pdf_analysis.get("analysis_status") == "ok":
        if pdf_analysis.get("auto_reject") or date_info.get("auto_reject"):
            finalize_auto_reject(pdf_analysis, date_info)
        return pdf_analysis
    return None


def external_tender_to_record(item, now_str=None):
    """Map one adapter-normalized tender onto GeMSentry's metadata schema."""
    now_str = now_str or datetime.datetime.now().strftime("%d-%m-%Y %H:%M:%S")
    return {
        "bid_no": item.get("tender_id"),
        "title": item.get("title") or "N/A",
        "quantity": "N/A",
        "department": item.get("buyer_org") or "N/A",
        "start_date": item.get("published_date") or now_str,
        "end_date": item.get("closing_date") or "N/A",
        "est_value_inr": item.get("est_value") or None,
        "emd_amount": (
            int(round(float(item.get("emd_amount"))))
            if item.get("emd_amount") is not None
            and (bool((item.get("raw_data") or {}).get("emd_verified")) or float(item.get("emd_amount")) > 0)
            else None
        ),
        "portal_url": item.get("url") or "",
        "raw_data": dict(item.get("raw_data") or {}),
        "pdf_url": item.get("pdf_url") or item.get("url") or "",
        "source_id": item.get("source_id", "external"),
        "source_name": item.get("source_name", "External Portal"),
        "keyword": ", ".join(str(k).strip() for k in (item.get("matched_keywords") or []) if str(k).strip()) or "multi-source",
        "downloaded": False,
        "local_pdf_path": "",
        "first_seen": today_iso(),
        "status": "Pending Review",
        "status_source": "auto",
        "analysis": None,
    }


def ingest_external_tenders(external_tenders, tenders_dir=None, downloads_dir=None, fetch_pdfs=False):
    """Score and persist tenders collected from the non-GeM portal adapters.

    Returns the number of newly ingested tenders. Passing ``tenders_dir`` /
    ``downloads_dir`` overrides the active preset workspace.
    """
    if not external_tenders:
        return 0

    company_profile = load_company_profile()
    if tenders_dir is None or downloads_dir is None:
        workspace = get_active_workspace(company_profile)
        tenders_dir, downloads_dir = workspace_paths(workspace)

    # Keyed by bid_no, so the duplicate check is a dict lookup rather than a
    # scan of every record already on disk for every incoming tender.
    records = load_existing_metadata(tenders_dir)
    os.makedirs(downloads_dir, exist_ok=True)
    scoring_cfg = load_scoring_config()
    registry = SourceRegistry() if fetch_pdfs else None
    host_index = build_host_index(registry.sources) if registry else {}
    tls_by_source = {
        str(s.get("id")): bool(s.get("verify_tls", True))
        for s in (registry.sources if registry else ())
    }

    new_count = 0
    updated_count = 0
    now_str = datetime.datetime.now().strftime("%d-%m-%Y %H:%M:%S")

    for item in external_tenders:
        bid_no = item.get("tender_id")
        if not bid_no:
            continue
        if bid_no in records:
            existing = records[bid_no]
            incoming = external_tender_to_record(item, now_str)
            changed = False
            for field in ("title", "department", "end_date", "pdf_url", "portal_url", "est_value_inr", "emd_amount"):
                val = incoming.get(field)
                if val not in (None, "", "N/A") and existing.get(field) != val:
                    existing[field] = val
                    changed = True
            inc_raw = incoming.get("raw_data") or {}
            if inc_raw:
                cur_raw = existing.setdefault("raw_data", {})
                for rk, rv in inc_raw.items():
                    if rv not in (None, "") and cur_raw.get(rk) != rv:
                        cur_raw[rk] = rv
                        changed = True
            if changed and not existing.get("downloaded"):
                analysis = analyze_from_card(existing, scoring_cfg, company_profile)
                apply_verdict(existing, analysis)
                existing["score"] = analysis.get("score")
                updated_count += 1
            continue

        record = external_tender_to_record(item, now_str)
        date_info = evaluate_date_window(
            record.get("start_date"), record.get("end_date"), scoring_cfg
        )
        if date_info.get("auto_reject"):
            logger.debug(
                "Skipping external tender %s: %s",
                bid_no, date_info.get("detail") or "outside actionable date window",
            )
            continue
        nlp_res = nlp_classifier.classify_tender(record)
        record["domain"] = nlp_res["domain"]
        record["nlp_category"] = nlp_res["domain_label"]
        analysis = analyze_from_card(record, scoring_cfg, company_profile)
        if fetch_pdfs and analysis.get("business_line") is not None:
            pdf_analysis = _try_download_and_analyze_external_pdf(
                record, date_info, downloads_dir, host_index, tls_by_source, scoring_cfg, company_profile
            )
            if pdf_analysis is not None:
                analysis = pdf_analysis
        apply_verdict(record, analysis)
        record["analysis"] = analysis
        record["score"] = analysis.get("score")

        records[bid_no] = record
        new_count += 1

    if new_count or updated_count:
        save_metadata(list(records.values()), tenders_dir)
        auto_export_summary(tenders_dir, downloads_dir)
        logger.info("Ingested %d new external tender(s) from multi-source portals.", new_count)

    return new_count
