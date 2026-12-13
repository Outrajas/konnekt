"""Legacy Tier 3 gate helper delegating to current browser-tier policy."""

from __future__ import annotations

from konnekt.web.errors import TierUnavailable
from konnekt.web.policy import DomainRule


def require_allowed(rule: DomainRule, *, browser_enabled: bool = True) -> None:
    """Validate whether Tier 3 headed browser execution is permitted by policy."""
    if not rule.enabled:
        raise TierUnavailable("Host is disabled by domain policy")
    if rule.max_tier < 3 or not rule.allow_browser:
        raise TierUnavailable("Tier 3 browser is disabled by domain policy")
    if not browser_enabled:
        raise TierUnavailable("Tier 3 browser is disabled (KONNEKT_BROWSER_ENABLED=false)")
