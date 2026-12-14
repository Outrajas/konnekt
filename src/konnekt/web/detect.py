import json
import re
from typing import Literal

Classification = Literal["ok", "blocked", "challenge", "thin", "rate_limited"]

CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
    "checking your browser",
    "verify you are human",
    "captcha",
    "access denied",
    "unusual traffic",
)
STRONG_CHALLENGE_MARKERS = (
    "just a moment",
    "attention required",
    "checking your browser",
    "verify you are human",
    "unusual traffic",
)
BLOCK_MARKERS = ("request blocked", "temporarily blocked", "automated requests")
JS_MARKERS = ('id="root"', 'id="__next"', "<app-root", "<div id='root'")
_SCRIPT_STYLE_RE = re.compile(
    r"<(?:script|style|noscript)[^>]*>.*?</(?:script|style|noscript)>", re.I | re.S
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def classify_response(status: int, headers: dict[str, str], html: str) -> Classification:
    lowered = html.lower()
    normalized_headers = {key.lower(): value.lower() for key, value in headers.items()}
    if status == 429 or (status == 503 and "retry-after" in normalized_headers):
        return "rate_limited"
    if status == 202 and (
        "anomaly.js" in lowered
        or "duckduckgo" in lowered
        or any(marker in lowered for marker in CHALLENGE_MARKERS)
    ):
        return "challenge"
    if normalized_headers.get("cf-mitigated") == "challenge":
        return "challenge"

    # Valid HTTP 200 JSON API responses (e.g. SearXNG JSON containing
    # "unresponsive_engines": [[..., "CAPTCHA"]]) must not be evaluated with
    # HTML DOM/title challenge heuristics.
    if status == 200:
        ctype = normalized_headers.get("content-type", "")
        stripped_head = html.lstrip()
        if "json" in ctype or (
            stripped_head.startswith(("{", "[")) and not stripped_head.lower().startswith("<!")
        ):
            try:
                json.loads(stripped_head)
                return "ok"
            except ValueError:
                pass

    # Inspect visible text and <title> (outside <script>/<style>) so embedded
    # reCAPTCHA/bot-SDK script tags inside a 200KB+ 200-OK SSR page don't false-positive.
    stripped = _SCRIPT_STYLE_RE.sub(" ", html)
    visible = " ".join(re.sub(r"<[^>]+>", " ", stripped).split())
    visible_lower = visible.lower()
    title_match = _TITLE_RE.search(html)
    title_lower = (title_match.group(1) if title_match else "").lower()

    if any(marker in title_lower for marker in CHALLENGE_MARKERS):
        return "challenge"
    if status != 200 and any(marker in lowered for marker in CHALLENGE_MARKERS):
        return "challenge"
    if len(visible) < 15_000 and any(
        marker in visible_lower for marker in STRONG_CHALLENGE_MARKERS
    ):
        return "challenge"
    if len(visible) < 6_000 and (
        "captcha" in visible_lower or "access denied" in visible_lower
    ):
        return "challenge"

    if status in (401, 403) or (
        len(visible) < 15_000 and any(marker in visible_lower for marker in BLOCK_MARKERS)
    ):
        return "blocked"
    if (
        status == 200
        and len(visible) < 200
        and (lowered.count("<script") >= 3 or any(marker in lowered for marker in JS_MARKERS))
    ):
        return "thin"
    return "ok"
