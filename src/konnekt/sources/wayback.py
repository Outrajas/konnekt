"""Historical snapshot fallback via the Wayback Machine CDX & archive router.

Keeps every outbound request inside Konnekt's shared ``Fetcher`` router and
strictly enforces ``denylist_hosts.txt`` on the *target* host before querying
archive.org so denied hosts can never be fetched through archived mirrors.
"""

from __future__ import annotations

import json
import logging
from urllib.parse import quote, urlsplit

from konnekt import telemetry
from konnekt.web import FetchResult
from konnekt.web.denylist import check_host
from konnekt.web.errors import DeniedHost, FetchError

log = logging.getLogger(__name__)

_CDX_BASE = "https://web.archive.org/cdx/search/cdx"


def build_cdx_url(target_url: str, *, limit: int = 5) -> str:
    """Build a Wayback CDX JSON query URL for 200-OK HTML snapshots."""
    encoded = quote(target_url, safe="")
    return (
        f"{_CDX_BASE}?url={encoded}&output=json&fl=timestamp,original,statuscode,mimetype"
        f"&filter=statuscode:200&filter=mimetype:text/html&collapse=timestamp:6"
        f"&limit={max(1, limit)}"
    )


def snapshot_url(timestamp: str, original_url: str) -> str:
    """Return raw-content Wayback snapshot URL (``id_`` omits Wayback toolbar)."""
    return f"https://web.archive.org/web/{timestamp}id_/{original_url}"


def parse_cdx_snapshots(body: str) -> list[tuple[str, str]]:
    """Parse CDX JSON array rows into newest-first ``(timestamp, original_url)`` pairs."""
    if not body or not body.strip():
        return []
    try:
        rows = json.loads(body)
    except json.JSONDecodeError:
        return []
    if not isinstance(rows, list) or len(rows) < 2:
        return []
    snapshots: list[tuple[str, str]] = []
    for row in rows[1:]:
        if not isinstance(row, list) or len(row) < 2:
            continue
        ts = str(row[0] or "").strip()
        orig = str(row[1] or "").strip()
        if ts and orig.startswith(("http://", "https://")):
            snapshots.append((ts, orig))
    snapshots.sort(key=lambda item: item[0], reverse=True)
    return snapshots


async def fetch_archived_page(
    router,
    target_url: str,
    *,
    max_snapshots: int = 2,
    min_chars: int = 120,
) -> FetchResult | None:
    """Try fetching the latest 200-OK HTML snapshot for ``target_url`` via Wayback.

    Returns ``None`` if ``target_url`` is on the denylist, archive.org is disabled
    or paused, no snapshots exist, or snapshot fetches fail.
    """
    parts = urlsplit(target_url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {"http", "https"} or not host:
        return None
    denylist = getattr(router, "denylist", set())
    if denylist:
        try:
            check_host(host, denylist)
        except DeniedHost:
            return None

    policy = getattr(router, "policy", None)
    if policy is not None:
        rule = policy.resolve("web.archive.org")
        if not rule.enabled:
            return None

    cdx_url = build_cdx_url(target_url, limit=max(3, max_snapshots * 2))
    try:
        cdx_resp = await router.fetch(cdx_url, min_tier=1, max_tier=1, purpose="archive")
    except (FetchError, Exception) as exc:  # noqa: BLE001
        log.debug("wayback CDX lookup failed for %s: %s", target_url, exc)
        return None

    snapshots = parse_cdx_snapshots(cdx_resp.html or "")
    if not snapshots:
        return None

    for ts, orig in snapshots[:max_snapshots]:
        arch_url = snapshot_url(ts, orig)
        try:
            page = await router.fetch(arch_url, min_tier=1, max_tier=1, purpose="archive")
        except (FetchError, Exception) as exc:  # noqa: BLE001
            log.debug("wayback snapshot fetch failed (%s): %s", arch_url, exc)
            continue
        if page.status < 400 and len((page.html or "").strip()) >= min_chars:
            telemetry.emit("CACHE", f"wayback snapshot hit ({ts}) for {target_url}")
            return page
    return None
