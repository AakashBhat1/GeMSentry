"""Shared HTTP fetching for portal adapters.

Portal listing pages are plain server-rendered HTML, so a verified urllib GET
is both faster and far cheaper than launching a browser. Adapters use
:func:`fetch_html` first and only fall back to Playwright when a page really
needs JavaScript.
"""

import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

from gemsentry.constants import logger
from gemsentry.sources.gem.policy import is_gem_host

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

DEFAULT_TIMEOUT = 20

# Hosts whose certificate SAN lists only the apex name. A request to
# ``www.<host>`` fails hostname verification even though the apex URL works.
# mahatenders.gov.in is the current example (SAN: mahatenders.gov.in only).
APEX_ONLY_TLS_HOSTS = frozenset({
    "mahatenders.gov.in",
})

# Patch point for unit tests.
_urlopen = urllib.request.urlopen


def _certifi_cafile():
    """Return certifi's CA bundle path, or None if the package is absent."""
    try:
        import certifi
    except ImportError:
        return None
    try:
        return certifi.where()
    except Exception:
        return None


def build_verified_ssl_context(cafile=None):
    """Verified TLS context.

    Prefers certifi's CA bundle so clients with an incomplete system store
    (older Windows installs missing GlobalSign Root R46, used by
    mahatenders.gov.in) still validate the chain. Falls back to the platform
    store when certifi is not installed.
    """
    path = cafile if cafile is not None else _certifi_cafile()
    if path:
        return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


def canonicalize_request_url(url: str) -> str:
    """Rewrite ``www.`` aliases that the portal certificate does not cover.

    Does not disable verification. Hosts not in :data:`APEX_ONLY_TLS_HOSTS`
    are returned unchanged, including their ``www.`` form.
    """
    if not url:
        return url
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host.startswith("www."):
        return url
    apex = host[4:]
    if apex not in APEX_ONLY_TLS_HOSTS:
        return url

    netloc = parsed.netloc
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        prefix = userinfo + "@"
    else:
        hostport, prefix = netloc, ""
    # IPv6 literals are bracketed; none of the apex-only hosts are IPv6.
    if hostport.startswith("["):
        return url
    if ":" in hostport:
        _hostname, port = hostport.rsplit(":", 1)
        new_hostport = f"{apex}:{port}"
    else:
        new_hostport = apex
    return urllib.parse.urlunparse(parsed._replace(netloc=prefix + new_hostport))


# Verified TLS is the default and should stay that way.
_SSL_CTX = build_verified_ssl_context()

# Opt-out context for the handful of portals that serve a self-signed chain
# (BHEL is the current example). Enabling it is a per-source decision in
# config/sources.json -- never a global default -- and it is logged every time
# so an unverified fetch is always visible in the scrape log.
_UNVERIFIED_CTX = ssl.create_default_context()
_UNVERIFIED_CTX.check_hostname = False
_UNVERIFIED_CTX.verify_mode = ssl.CERT_NONE


def fetch_html(url: str, timeout: int = DEFAULT_TIMEOUT, label: str = "",
               verify_tls: bool = True) -> str | None:
    """GET ``url`` and return decoded HTML, or ``None`` if the request failed.

    ``verify_tls=False`` skips certificate validation for that one request.
    Only set it for a public, read-only listing on a portal whose chain is
    genuinely broken -- it forfeits protection against interception.
    """
    tag = label or url
    request_url = canonicalize_request_url(url)
    context = _SSL_CTX
    if not verify_tls:
        logger.warning("[%s] TLS verification disabled for this source (%s)", tag, request_url)
        context = _UNVERIFIED_CTX

    request = urllib.request.Request(
        request_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-IN,en;q=0.9",
        },
    )
    try:
        with _urlopen(request, context=context, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="ignore")
    except urllib.error.HTTPError as exc:
        logger.warning("[%s] HTTP %s fetching %s", tag, exc.code, request_url)
    except ssl.SSLError as exc:
        logger.warning("[%s] TLS error fetching %s: %s", tag, request_url, exc)
    except Exception as exc:
        logger.warning("[%s] fetch failed for %s: %s", tag, request_url, exc)
    return None


DEFAULT_MAX_EXTERNAL_PDF_BYTES = 25 * 1024 * 1024
MAX_PDF_REDIRECT_HOPS = 5


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses directly so each redirect hop is allowlist-checked."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_allowed_portal_url(url: str, host_index: dict[str, tuple[str, str]]) -> bool:
    """True only when ``url`` uses http(s), carries no credentials, and matches a configured portal host."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(canonicalize_request_url(url.strip()))
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("https", "http"):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return False
    if is_gem_host(host):
        # GeM is manual-import only: never fetch from gem.gov.in, even when a
        # non-GeM portal links there or a redirect points there.
        return False
    if host in host_index:
        return True
    parts = host.split(".")
    for i in range(1, len(parts) - 1):
        parent = ".".join(parts[i:])
        if parent in host_index:
            return True
    return False


def _looks_like_valid_pdf(body: bytes, content_type: str = "") -> bool:
    """Verify PDF magic bytes and reject HTML error/CAPTCHA interstitials."""
    if not body:
        return False
    stripped = body.lstrip()
    head_low = stripped[:2048].lower()
    if b"<html" in head_low or b"<!doctype html" in head_low:
        return False
    if stripped.startswith(b"%PDF") or b"%PDF-" in stripped[:1024]:
        return True
    return False


def download_external_pdf(
    url: str,
    save_path: str,
    host_index: dict[str, tuple[str, str]],
    *,
    verify_tls: bool = True,
    timeout: int = 15,
    max_bytes: int = DEFAULT_MAX_EXTERNAL_PDF_BYTES,
    allowed_root: str | None = None,
) -> bool:
    """Download a public tender PDF from an allowlisted external portal.

    Enforces per-hop SSRF host validation against ``host_index``, byte-size cap,
    destination path confinement, and ``%PDF`` magic-byte validation so CAPTCHA
    or login HTML pages are never written to disk.
    """
    if not is_allowed_portal_url(url, host_index):
        logger.warning("Blocked external PDF URL outside configured portals: %s", url)
        return False

    abs_save = os.path.abspath(save_path)
    if allowed_root:
        real_root = os.path.realpath(allowed_root)
        real_save = os.path.realpath(abs_save)
        try:
            if os.path.commonpath([real_root, real_save]) != real_root:
                logger.warning("Refusing external PDF write outside downloads root: %s", abs_save)
                return False
        except ValueError:
            return False

    context = _SSL_CTX
    if not verify_tls:
        logger.warning("TLS verification disabled for external PDF fetch (%s)", url)
        context = _UNVERIFIED_CTX

    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _NoRedirectHandler(),
    )
    current_url = canonicalize_request_url(url.strip())

    for _hop in range(MAX_PDF_REDIRECT_HOPS + 1):
        req = urllib.request.Request(
            current_url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-IN,en;q=0.9",
            },
        )
        try:
            if _urlopen is not urllib.request.urlopen:
                resp_ctx = _urlopen(req, context=context, timeout=timeout)
            else:
                resp_ctx = opener.open(req, timeout=timeout)
            with resp_ctx as resp:
                code = getattr(resp, "status", None) or getattr(resp, "code", 200)
                headers = getattr(resp, "headers", {}) or {}
                if code in (301, 302, 303, 307, 308):
                    loc = headers.get("Location") or ""
                    if not loc:
                        return False
                    next_url = canonicalize_request_url(urllib.parse.urljoin(current_url, loc))
                    if not is_allowed_portal_url(next_url, host_index):
                        logger.warning("Blocked untrusted redirect during PDF fetch: %s -> %s", current_url, next_url)
                        return False
                    current_url = next_url
                    continue
                ctype = headers.get("Content-Type", "") if hasattr(headers, "get") else ""
                body = resp.read(max_bytes + 1)
                if len(body) > max_bytes:
                    logger.warning("Aborting external PDF %s: exceeds %d bytes", current_url, max_bytes)
                    return False
                if not _looks_like_valid_pdf(body, ctype):
                    logger.debug("External URL did not return a PDF (%s, Content-Type=%s)", current_url, ctype)
                    return False
                os.makedirs(os.path.dirname(abs_save) or ".", exist_ok=True)
                tmp_path = f"{abs_save}.tmp.{os.getpid()}"
                with open(tmp_path, "wb") as fh:
                    fh.write(body)
                os.replace(tmp_path, abs_save)
                return True
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and exc.headers:
                loc = exc.headers.get("Location") or ""
                if loc:
                    next_url = canonicalize_request_url(urllib.parse.urljoin(current_url, loc))
                    if is_allowed_portal_url(next_url, host_index):
                        current_url = next_url
                        continue
            logger.debug("HTTP %s fetching external PDF %s", exc.code, current_url)
            return False
        except Exception as exc:
            logger.debug("External PDF download failed for %s: %s", current_url, exc)
            return False
    return False
