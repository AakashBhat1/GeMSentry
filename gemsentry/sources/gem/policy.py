"""How GeMSentry gets GeM tenders: by manual import only.

Since 2 Dec 2026 bidplus.gem.gov.in sits behind F5 BIG-IP bot protection.
That is a deliberate decision by GeM, so GeMSentry makes no automated
requests to gem.gov.in at all: no keyword search, no PDF or annexure
download, no browser session. GeM bids arrive as PDFs the user downloads in
their own browser and imports as a ZIP (see ``gemsentry.gem_import``).
"""

GEM_MODE = "manual_import"

GEM_MANUAL_IMPORT_NOTICE = (
    "GeM is manual-import only: bidplus.gem.gov.in blocks automated access "
    "(bot protection since 2 Dec 2026). Download the bid PDFs from GeM in your "
    "browser and use 'Import GeM PDFs' (ZIP or single PDF)."
)

GEM_ANNEXURE_NOTICE = (
    "GeM annexures are not downloaded automatically any more. Download them "
    "from GeM in your browser and include them in the import ZIP, in the same "
    "folder as the bid PDF."
)

GEM_DOMAIN = "gem.gov.in"


def is_gem_host(host: str | None) -> bool:
    """True for gem.gov.in and every subdomain (bidplus, mkp, fulfilment...)."""
    name = (host or "").strip().lower().rstrip(".")
    return name == GEM_DOMAIN or name.endswith("." + GEM_DOMAIN)
