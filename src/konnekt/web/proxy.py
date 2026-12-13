"""Proxy plumbing shared by every fetch tier.

One setting (``KONNEKT_PROXY_URL``) has to serve three very different
transports, each of which wants the credentials in a different shape:

* ``httpx`` wants one URL with the userinfo inline.
* ``curl_cffi`` (inside Scrapling's Fetcher) wants the same inline URL.
* Playwright wants ``{"server": ..., "username": ..., "password": ...}`` split.

The rules here are boring on purpose: parse once, never log the password, and
fail *loudly at parse time* rather than silently scraping from the home IP.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import httpx

from konnekt import telemetry

SUPPORTED_SCHEMES = ("http", "https", "socks5", "socks5h", "socks4")

log = logging.getLogger(__name__)
HOSTNAME = re.compile(r"^[A-Za-z0-9._-]+$")


class ProxyError(ValueError):
    """Raised when a configured proxy URL cannot be used."""


@dataclass(frozen=True)
class ProxyConfig:
    scheme: str
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @property
    def server(self) -> str:
        """``scheme://host:port`` — the part safe to log and show."""
        return f"{self.scheme}://{self.host}:{self.port}"

    def label(self) -> str:
        return self.server

    def inline_url(self) -> str:
        """URL with userinfo, for httpx and curl_cffi."""
        if self.username is None:
            return self.server
        userinfo = quote(self.username, safe="")
        if self.password is not None:
            userinfo += ":" + quote(self.password, safe="")
        return f"{self.scheme}://{userinfo}@{self.host}:{self.port}"

    def playwright(self) -> dict[str, str]:
        """Playwright's proxy shape (credentials split out)."""
        proxy = {"server": self.server}
        if self.username is not None:
            proxy["username"] = self.username
        if self.password is not None:
            proxy["password"] = self.password
        return proxy

    def curl_cffi(self) -> dict[str, str]:
        """curl_cffi accepts either a URL string or this dict."""
        proxy = {"server": self.server}
        if self.username is not None:
            proxy["username"] = self.username
            proxy["password"] = self.password or ""
        return proxy


def parse_proxy(raw: str | None) -> ProxyConfig | None:
    """Parse ``scheme://user:pass@host:port``; ``None``/empty means no proxy."""
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    parts = urlsplit(value if "://" in value else f"http://{value}")
    scheme = parts.scheme.lower()
    if scheme not in SUPPORTED_SCHEMES:
        raise ProxyError(
            f"Unsupported proxy scheme {scheme!r}; use one of {', '.join(SUPPORTED_SCHEMES)}"
        )
    if not parts.hostname:
        raise ProxyError("Proxy URL has no host")
    if not HOSTNAME.fullmatch(parts.hostname):
        raise ProxyError(f"Proxy hostname is not valid: {parts.hostname!r}")
    try:
        port = parts.port
    except ValueError as exc:
        raise ProxyError(f"Proxy URL has an invalid port: {exc}") from exc
    if port is None:
        port = 1080 if scheme.startswith("socks") else 8080
    username = unquote(parts.username) if parts.username else None
    password = unquote(parts.password) if parts.password else None
    return ProxyConfig(scheme, parts.hostname, int(port), username, password)


def redact(raw: str | None) -> str:
    """Anything derived from a proxy URL that is safe to put in a log line."""
    try:
        config = parse_proxy(raw)
    except ProxyError:
        return "(invalid proxy)"
    return config.label() if config else "(none)"

class ProxyPool:
    """Round-robin proxy list with a short memory of the ones that just failed.

    Free proxies are unreliable by nature, so the pool is built to tolerate
    that: a proxy that fails a fetch is parked for ``cooldown`` selections
    before being tried again, and the pool never raises when empty — a fetch
    with no healthy proxy simply runs direct (or fails, if one was configured,
    because there is no silent fallback at the transport layer).
    """

    def __init__(self, proxies: list[ProxyConfig], *, cooldown: int = 5) -> None:
        self.proxies = proxies
        self.cooldown = max(1, cooldown)
        self._cycle = itertools.cycle(range(len(proxies))) if proxies else None
        self._parked: dict[str, int] = {}
        self.failures: dict[str, int] = {}

    @classmethod
    def load(cls, path: Path | None, inline: str | None = None) -> ProxyPool | None:
        """Build a pool from a file of URLs, falling back to one inline URL."""
        entries: list[ProxyConfig] = []
        invalid = 0
        if path is not None and path.exists():
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                try:
                    parsed = parse_proxy(line)
                except ProxyError:
                    invalid += 1
                    continue
                if parsed is not None:
                    entries.append(parsed)
            log.info("proxy pool: %d usable, %d invalid from %s", len(entries), invalid, path)
        if not entries:
            try:
                single = parse_proxy(inline)
            except ProxyError:
                raise
            if single is not None:
                entries = [single]
        return cls(entries) if entries else None

    def __len__(self) -> int:
        return len(self.proxies)

    def next(self) -> ProxyConfig | None:
        """Next healthy proxy, or None when the pool is empty/exhausted."""
        if not self.proxies or self._cycle is None:
            return None
        for _ in range(len(self.proxies)):
            index = next(self._cycle)
            proxy = self.proxies[index]
            if self._parked.get(proxy.server, 0) > 0:
                self._parked[proxy.server] -= 1
                continue
            return proxy
        return self.proxies[0]

    def mark_bad(self, proxy: ProxyConfig | None) -> None:
        if proxy is None:
            return
        self.failures[proxy.server] = self.failures.get(proxy.server, 0) + 1
        self._parked[proxy.server] = self.cooldown

    def drop(self, proxy: ProxyConfig | None) -> None:
        """Remove a dead/timed-out proxy from this session's pool."""
        if proxy is None:
            return
        self.proxies = [p for p in self.proxies if p.server != proxy.server]
        self._parked.pop(proxy.server, None)
        self._cycle = itertools.cycle(range(len(self.proxies))) if self.proxies else None

    def health(self) -> list[tuple[str, int]]:
        """(server, failure count) sorted worst-first, safe to print."""
        return sorted(self.failures.items(), key=lambda kv: -kv[1])


_PROXY_FEED_URLS: tuple[str, ...] = (
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http"
    "&timeout=5000&country=all&ssl=yes&anonymity=elite",
    "https://proxylist.geonode.com/api/proxy-list?limit=40&page=1"
    "&sort_by=lastChecked&sort_type=desc&protocols=http%2Chttps",
)


def _write_proxy_file(output_path: Path, kept: list[str]) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    header = "# Auto-validated working proxies (one URL per line)\n"
    output_path.write_text(
        header + "\n".join(kept) + ("\n" if kept else ""), encoding="utf-8"
    )


async def _default_proxy_probe(proxy_url: str, probe_url: str, timeout_s: float) -> bool:
    try:
        async with httpx.AsyncClient(
            proxy=proxy_url,
            timeout=timeout_s,
            follow_redirects=True,
        ) as client:
            resp = await client.get(probe_url)
            return 200 <= resp.status_code < 400
    except Exception:  # noqa: BLE001
        return False


async def refresh_free_proxies(
    output_path: Path,
    *,
    probe_url: str = "https://httpbin.org/ip",
    max_check: int = 35,
    max_keep: int = 10,
    timeout_s: float = 5.0,
    feed_fetcher=None,
    probe_fn=None,
) -> list[str]:
    """Fetch public HTTP proxies, health-check them, and write working ones to output_path."""
    candidates: list[str] = []
    seen: set[str] = set()
    if feed_fetcher is not None:
        raw_entries = await feed_fetcher()
        for entry in raw_entries:
            parsed = parse_proxy(str(entry)) if entry else None
            if parsed and parsed.inline_url() not in seen:
                seen.add(parsed.inline_url())
                candidates.append(parsed.inline_url())
    else:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            for url in _PROXY_FEED_URLS:
                try:
                    resp = await client.get(url)
                    if resp.status_code >= 400:
                        continue
                    text = resp.text
                    if "geonode.com" in url:
                        data = resp.json().get("data", [])
                        for row in data:
                            ip = str(row.get("ip") or "").strip()
                            port = str(row.get("port") or "").strip()
                            protos = row.get("protocols") or ["http"]
                            if ip and port:
                                raw = f"{protos[0]}://{ip}:{port}"
                                if raw not in seen:
                                    seen.add(raw)
                                    candidates.append(raw)
                    else:
                        for line in text.splitlines():
                            line = line.strip()
                            if not line:
                                continue
                            raw = line if "://" in line else f"http://{line}"
                            if raw not in seen:
                                seen.add(raw)
                                candidates.append(raw)
                except Exception as exc:  # noqa: BLE001
                    log.debug("proxy feed %s failed: %s", url, exc)

    check_fn = probe_fn or _default_proxy_probe
    sem = asyncio.Semaphore(10)
    working: list[str] = []

    async def _check(url: str) -> None:
        async with sem:
            if await check_fn(url, probe_url, timeout_s):
                working.append(url)

    await asyncio.gather(*[_check(c) for c in candidates[:max_check]])
    kept = working[:max_keep]
    await asyncio.to_thread(_write_proxy_file, output_path, kept)
    telemetry.emit("PROXY", f"validated {len(kept)}/{min(len(candidates), max_check)} live proxies")
    return kept
