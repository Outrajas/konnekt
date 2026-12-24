"""Zero-port-25 passive email verification probes (DNS MX, Gravatar, OpenPGP).

Safe alternative to residential-blocked TCP/25 SMTP probing:
1. DNS MX check confirms the email domain actually accepts inbound mail.
2. Gravatar MD5 avatar check (``?d=404``) returns HTTP 200 when a real account uses the address.
3. OpenPGP keyserver lookup (``keys.openpgp.org``) returns HTTP 200 when a published key exists.
"""

from __future__ import annotations

import hashlib
import inspect
from dataclasses import dataclass, field

import httpx

from konnekt.tools.smtp_verify import resolve_mx


@dataclass
class PassiveVerifyResult:
    email: str
    has_mx: bool = False
    mx_hosts: list[str] = field(default_factory=list)
    gravatar_hit: bool = False
    openpgp_hit: bool = False
    verdict: str = "unknown"  # verified_passive | domain_mx_ok | no_mx | unknown
    confidence_delta: float = 0.0
    notes: str = ""


async def passive_verify_email(
    email: str,
    *,
    timeout_s: float = 4.0,
    mx_resolver=None,
    http_client: httpx.AsyncClient | None = None,
) -> PassiveVerifyResult:
    """Check MX deliverability plus passive Gravatar and OpenPGP ownership signals."""
    clean = (email or "").strip().lower()
    if "@" not in clean:
        return PassiveVerifyResult(email=clean, verdict="unknown", notes="invalid_email")
    domain = clean.rsplit("@", 1)[1].strip()
    if not domain or "." not in domain:
        return PassiveVerifyResult(email=clean, verdict="unknown", notes="invalid_domain")

    mx_fn = mx_resolver or resolve_mx
    try:
        raw_mx = mx_fn(domain)
        if inspect.isawaitable(raw_mx):
            raw_mx = await raw_mx
        mx_hosts = list(raw_mx or [])
    except Exception:  # noqa: BLE001
        mx_hosts = []

    res = PassiveVerifyResult(email=clean, has_mx=bool(mx_hosts), mx_hosts=mx_hosts[:3])
    if not res.has_mx:
        res.verdict = "no_mx"
        res.confidence_delta = -0.35
        res.notes = "passive_no_mx"
        return res

    md5_hex = hashlib.md5(clean.encode("utf-8")).hexdigest()  # noqa: S324
    grav_url = f"https://www.gravatar.com/avatar/{md5_hex}?d=404"
    pgp_url = f"https://keys.openpgp.org/vks/v1/by-email/{clean}"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout_s, follow_redirects=False)
    try:
        try:
            g_resp = await client.get(grav_url)
            res.gravatar_hit = g_resp.status_code == 200
        except Exception:  # noqa: BLE001
            res.gravatar_hit = False
        try:
            p_resp = await client.get(pgp_url)
            res.openpgp_hit = p_resp.status_code == 200
        except Exception:  # noqa: BLE001
            res.openpgp_hit = False
    finally:
        if owns_client:
            await client.aclose()

    tags = ["mx_ok"]
    if res.gravatar_hit:
        tags.append("gravatar_hit")
    if res.openpgp_hit:
        tags.append("openpgp_hit")
    res.notes = ",".join(tags)

    if res.gravatar_hit or res.openpgp_hit:
        res.verdict = "verified_passive"
        res.confidence_delta = 0.25 if (res.gravatar_hit and res.openpgp_hit) else 0.15
    else:
        res.verdict = "domain_mx_ok"
        res.confidence_delta = 0.05
    return res
