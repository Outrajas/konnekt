"""Tier 3: a real, optionally headed browser driven through Patchright/Playwright.

Why this tier exists
--------------------
Tier 1 (impersonating HTTP) reads everything that ships HTML. Tier 3 reads what
only exists after JavaScript runs, what sits behind a TLS/CDP fingerprint check,
or what needs a signed-in session. It is the "be a real browser" tier.

Guardrails that stay on
-----------------------
* Opt-in twice: ``KONNEKT_BROWSER_ENABLED=true`` in the environment *and*
  ``allow_browser = true`` on the domain rule.
* The persistent profile directory is the operator's own browser profile. Code
  never types, stores or reads credentials; the human signs in once, by hand,
  in the visible window.
* A challenge page in a headed session is handed back to the human (bounded
  wait) instead of being solved programmatically.
* Every navigation still goes through the router's budget, cache, policy and
  run-log bookkeeping; this module only replaces the transport.

Engine selection
----------------
Patchright is preferred because it removes the ``Runtime.enable``/CDP artefacts
anti-bot vendors fingerprint. A Patchright install that has no browser build
downloaded (``patchright install chromium`` never run) is useless on its own, so
startup walks a ladder: patchright → playwright, and configured ``channel`` →
bundled Chromium. The first combination that launches wins, and the reason the
others failed is kept for the error message.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import random
import shutil
from pathlib import Path
from typing import Literal

from konnekt import telemetry
from konnekt.web import proxy as proxy_mod
from konnekt.web.errors import FetchFailed, TierUnavailable
from konnekt.web.tiers.http import MAX_RESPONSE_BYTES, RawResponse

log = logging.getLogger(__name__)

CHALLENGE_MARKERS = (
    "just a moment",
    "checking your browser",
    "verify you are human",
    "enable javascript and cookies to continue",
    "cf-challenge",
    "captcha-delivery",
    "px-captcha",
    "unusual traffic",
    "access denied",
)

_SESSION: BrowserSession | None = None


def _engine_order(preferred: str = "auto") -> tuple[str, ...]:
    if preferred == "camoufox":
        return ("camoufox", "patchright", "playwright")
    return (preferred,) if preferred != "auto" else ("patchright", "playwright")


def _load_engine(name: str):
    """Import one engine's async API module, or raise ImportError."""
    if name == "camoufox":
        module = importlib.import_module("camoufox.async_api")
        if not hasattr(module, "AsyncCamoufox"):
            raise ImportError("camoufox.async_api has no AsyncCamoufox")
        return module
    module = importlib.import_module(f"{name}.async_api")
    if not hasattr(module, "async_playwright"):
        raise ImportError(f"{name}.async_api has no async_playwright")
    return module


def engine_status(preferred: str = "auto") -> dict[str, object]:
    """Report which engines are importable, without launching anything."""
    importable, errors = [], []
    for name in _engine_order(preferred):
        try:
            _load_engine(name)
        except ImportError as exc:  # pragma: no cover - depends on install
            errors.append(f"{name}: {exc}")
            continue
        importable.append(name)
    if not importable:
        return {"available": False, "engine": None, "detail": "; ".join(errors)}
    return {"available": True, "engine": importable[0], "detail": ",".join(importable)}


def looks_like_challenge(html: str) -> bool:
    if not html:
        return False
    from konnekt.web.detect import classify_response

    return classify_response(200, {}, html) == "challenge"


LOGIN_WALL_MARKERS = (
    "authwall",
    "sign in to view",
    "join linkedin",
    "log in or sign up",
    "/uas/login",
    "security check",
)


def looks_like_login_wall(html: str, final_url: str = "") -> bool:
    blob = f"{final_url} {(html or '')[:20000]}".lower()
    return any(marker in blob for marker in LOGIN_WALL_MARKERS)


def stealth_args(*, compact: bool = False, width: int = 960, height: int = 720) -> list[str]:
    args = [
        "--disable-blink-features=AutomationControlled",
        "--disable-features=IsolateOrigins,site-per-process",
        "--no-default-browser-check",
        "--no-first-run",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--lang=en-IN",
    ]
    if compact:
        args.extend([f"--window-size={width},{height}", "--window-position=30,30"])
    return args


class BrowserSession:
    """One persistent browser context per process, reused across navigations."""

    def __init__(
        self,
        settings,
        *,
        profile_mode: Literal["logged_out", "signed_in"] = "signed_in",
    ) -> None:
        self.settings = settings
        self.profile_mode: Literal["logged_out", "signed_in"] = profile_mode
        self._engine = None
        self._playwright = None
        self._context = None
        self._pages = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._launch_notes: list[str] = []

    def _profile_dir(self) -> Path:
        if self.profile_mode == "logged_out":
            return Path(self.settings.cache_dir) / "browser-logged-out"
        return Path(self.settings.browser_profile_dir)

    def _context_options(self, channel: str | None) -> dict:
        profile = self._profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
        compact = bool(
            getattr(self.settings, "browser_headed", True)
            and getattr(self.settings, "browser_compact", True)
        )
        width = (
            getattr(self.settings, "browser_compact_width", 960)
            if compact
            else self.settings.browser_viewport_width
        )
        height = (
            getattr(self.settings, "browser_compact_height", 720)
            if compact
            else self.settings.browser_viewport_height
        )
        options: dict = {
            "user_data_dir": str(profile),
            "headless": not self.settings.browser_headed,
            "locale": self.settings.browser_locale,
            "timezone_id": self.settings.browser_timezone,
            "viewport": {
                "width": width,
                "height": height,
            },
            "args": stealth_args(compact=compact, width=width, height=height),
            "accept_downloads": False,
            "ignore_https_errors": False,
        }
        if channel:
            options["channel"] = channel
        if self.settings.browser_user_agent:
            options["user_agent"] = self.settings.browser_user_agent
        proxy_config = self._proxy()
        if proxy_config is not None:
            options["proxy"] = proxy_config.playwright()
        return options

    def _proxy(self):
        """Tier-3 proxy, or None. Credentials are never logged."""
        if not getattr(self.settings, "proxy_tier3", False):
            return None
        raw = (
            self.settings.proxy_url.get_secret_value()
            if getattr(self.settings, "proxy_url", None)
            else None
        )
        return proxy_mod.parse_proxy(raw)

    def _channel_candidates(self) -> tuple[str | None, ...]:
        configured = self.settings.browser_channel or None
        return (configured, None) if configured else (None,)

    async def start(self):
        if self._context is not None:
            return self._context
        for engine_name in _engine_order(self.settings.browser_engine):
            try:
                module = _load_engine(engine_name)
            except ImportError as exc:
                self._launch_notes.append(f"{engine_name}: {exc}")
                continue
            for channel in self._channel_candidates():
                try:
                    playwright = await module.async_playwright().start()
                except Exception as exc:  # noqa: BLE001
                    self._launch_notes.append(f"{engine_name}: start failed: {exc}")
                    break
                try:
                    context = await playwright.chromium.launch_persistent_context(
                        **self._context_options(channel)
                    )
                except Exception as exc:  # noqa: BLE001 - try the next rung
                    self._launch_notes.append(
                        f"{engine_name}/channel={channel}: {str(exc).splitlines()[0][:180]}"
                    )
                    try:
                        await playwright.stop()
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                self._engine, self._playwright, self._context = module, playwright, context
                self._loop = asyncio.get_running_loop()
                if callable(getattr(context, "add_init_script", None)):
                    try:
                        await context.add_init_script(
                            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                            "window.chrome = window.chrome || {runtime: {}};"
                        )
                    except Exception:  # noqa: BLE001 - optional stealth script
                        pass
                if callable(getattr(context, "set_default_timeout", None)):
                    context.set_default_timeout(
                        int(self.settings.browser_timeout_seconds * 1000)
                    )
                log.info(
                    "tier3 browser started engine=%s channel=%s headed=%s",
                    engine_name,
                    channel,
                    self.settings.browser_headed,
                )
                telemetry.emit(
                    "BROWSER",
                    f"started engine={engine_name} channel={channel or 'bundled'} "
                    f"headed={self.settings.browser_headed}",
                )
                return context
        detail = " | ".join(self._launch_notes[-4:]) or "no engine available"
        raise TierUnavailable(f"Browser launch failed: {detail}")

    async def navigate(self, url: str) -> RawResponse:
        context = await self.start()
        page = await context.new_page()
        telemetry.emit("BROWSER", f"navigating -> {url}")
        captured_xhr: list[dict] = []
        xhr_tasks: list[asyncio.Task] = []

        async def _capture_json(resp) -> None:
            if len(captured_xhr) >= 4:
                return
            try:
                ctype = (resp.headers or {}).get("content-type", "").lower()
                if "json" not in ctype or resp.status != 200:
                    return
                text = await asyncio.wait_for(resp.text(), timeout=2.0)
                if 200 < len(text) < 400_000 and any(
                    k in text
                    for k in ("jobDetails", "jobList", "jobfeed", "jobTitle", '"hits"', '"jobs"')
                ):
                    captured_xhr.append({"url": resp.url, "payload": json.loads(text)})
            except Exception:  # noqa: BLE001
                pass

        on_fn = getattr(page, "on", None)
        if callable(on_fn):
            on_fn("response", lambda r: xhr_tasks.append(asyncio.ensure_future(_capture_json(r))))

        hard_cap = float(getattr(self.settings, "browser_timeout_seconds", 30.0) or 30.0) + 25.0

        async def _do_navigate() -> tuple[int, str, str]:
            response = await page.goto(
                url,
                wait_until=self.settings.browser_wait_until,
                timeout=int(self.settings.browser_timeout_seconds * 1000),
            )
            wait_for_load_state = getattr(page, "wait_for_load_state", None)
            if callable(wait_for_load_state):
                try:
                    await wait_for_load_state("networkidle", timeout=5000)
                except Exception:  # noqa: BLE001 - long-polling SPAs shouldn't abort fetch
                    pass
            evaluate = getattr(page, "evaluate", None)
            if self.settings.browser_headed and getattr(self.settings, "browser_human_pace", True):
                mouse = getattr(page, "mouse", None)
                wheel_fn = getattr(mouse, "wheel", None) if mouse is not None else None
                for step_px in (220, 260, 210):
                    try:
                        if callable(wheel_fn):
                            await wheel_fn(0, step_px + random.randint(-40, 50))
                        elif callable(evaluate):
                            await evaluate(
                                f"window.scrollBy({{top: {step_px}, behavior: 'smooth'}})"
                            )
                        await page.wait_for_timeout(random.randint(350, 750))
                    except Exception:  # noqa: BLE001 - fake/closed pages ignore scroll
                        break
            elif callable(evaluate):
                try:
                    await evaluate("window.scrollTo(0, 600)")
                except Exception:  # noqa: BLE001 - fake/closed pages ignore scroll
                    pass
            if self.settings.browser_settle_ms:
                await page.wait_for_timeout(self.settings.browser_settle_ms)
            if xhr_tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*xhr_tasks, return_exceptions=True),
                        timeout=3.0,
                    )
                except TimeoutError:
                    for t in xhr_tasks:
                        if not t.done():
                            t.cancel()
            body_html = await page.content()
            if captured_xhr and "</body>" in body_html.lower():
                xhr_tag = (
                    '<script id="__KONNEKT_XHR__" type="application/json">'
                    + json.dumps(captured_xhr).replace("</", "<\\/")
                    + "</script>"
                )
                body_html = body_html + xhr_tag
            nav_final_url = getattr(page, "url", url) or url
            if looks_like_challenge(body_html):
                telemetry.emit(
                    "BLOCKED",
                    f"Challenge detected at {url} — manual CAPTCHA wait disabled; failing fast",
                )
                raise FetchFailed("Challenge detected at Tier 3 (manual wait disabled)")
            if looks_like_login_wall(body_html, nav_final_url) and self.settings.browser_headed:
                scraper_id = getattr(self.settings, "scraper_email", "") or "your scraper account"
                telemetry.emit(
                    "BROWSER",
                    f"Login wall reached after exhausting logged-out tiers ({nav_final_url}). "
                    f"Sign in with {scraper_id} in browser window (waiting up to "
                    f"{self.settings.browser_manual_challenge_wait_s}s)...",
                )
                body_html = await self._wait_for_login(page, body_html)
            nav_status = getattr(response, "status", 200) if response is not None else 200
            nav_final_url = getattr(page, "url", url) or url
            telemetry.emit(
                "BROWSER",
                f"loaded status={nav_status} ({len(body_html)} chars) <- {nav_final_url}",
            )
            return int(nav_status), nav_final_url, body_html

        try:
            status, final_url, body = await asyncio.wait_for(_do_navigate(), timeout=hard_cap)
        except TimeoutError as exc:
            for t in xhr_tasks:
                if not t.done():
                    t.cancel()
            raise FetchFailed(
                f"Browser navigation exceeded {hard_cap:.0f}s hard cap for {url}"
            ) from exc
        except (TierUnavailable, FetchFailed):
            raise
        except Exception as exc:  # noqa: BLE001 - transport errors are fetch errors
            raise FetchFailed(f"Browser navigation failed for {url}: {exc}") from exc
        finally:
            try:
                await asyncio.wait_for(page.close(), timeout=5.0)
            except Exception:  # noqa: BLE001 - closing must never mask the result
                pass
        self._pages += 1
        if len(body.encode("utf-8", errors="replace")) > MAX_RESPONSE_BYTES:
            raise FetchFailed("Browser response exceeded 3 MB limit")
        return RawResponse(final_url, int(status), {}, body, "browser")

    async def _wait_for_human(self, page, body: str) -> str:
        """Bounded wait for the operator to clear a challenge in the visible window."""
        budget_ms = int(self.settings.browser_manual_challenge_wait_s * 1000)
        if budget_ms <= 0:
            return body
        log.warning(
            "tier3: challenge detected; solve it in the browser window "
            "(waiting up to %ss)",
            self.settings.browser_manual_challenge_wait_s,
        )
        waited = 0
        step = 2000
        while waited < budget_ms and looks_like_challenge(body):
            await page.wait_for_timeout(step)
            waited += step
            try:
                body = await page.content()
            except Exception:  # noqa: BLE001 - page may be navigating
                break
        return body

    async def _wait_for_login(self, page, body: str) -> str:
        """Bounded wait for operator to manually log in ONLY after contingent exhaustion."""
        budget_ms = int(self.settings.browser_manual_challenge_wait_s * 1000)
        if budget_ms <= 0:
            return body
        waited = 0
        step = 2000
        while waited < budget_ms and looks_like_login_wall(body, getattr(page, "url", "") or ""):
            await page.wait_for_timeout(step)
            waited += step
            try:
                body = await page.content()
            except Exception:  # noqa: BLE001
                break
        return body

    async def _stop_playwright(self) -> None:
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:  # noqa: BLE001 - teardown must not raise
                pass
            self._playwright = None

    async def close(self) -> None:
        if self._context is not None:
            try:
                await self._context.close()
            finally:
                self._context = None
        await self._stop_playwright()


async def get_session(
    settings,
    *,
    profile_mode: Literal["logged_out", "signed_in"] = "signed_in",
) -> BrowserSession:
    global _SESSION
    current_loop = asyncio.get_running_loop()
    target_dir = (
        Path(settings.cache_dir) / "browser-logged-out"
        if profile_mode == "logged_out"
        else Path(settings.browser_profile_dir)
    )
    if _SESSION is not None:
        session_loop = getattr(_SESSION, "_loop", None)
        if session_loop is not None and (
            session_loop is not current_loop or session_loop.is_closed()
        ):
            # Playwright/Patchright contexts cannot cross closed asyncio.run() loops.
            _SESSION._context = None
            _SESSION._playwright = None
            _SESSION = None
        elif (
            getattr(_SESSION, "profile_mode", "signed_in") != profile_mode
            or Path(_SESSION._profile_dir()) != target_dir
        ):
            old_mode = getattr(_SESSION, "profile_mode", "signed_in")
            await _SESSION.close()
            _SESSION = None
            telemetry.emit(
                "BROWSER", f"profile_switch {old_mode} -> {profile_mode} ({target_dir})"
            )
    if _SESSION is None:
        _SESSION = BrowserSession(settings, profile_mode=profile_mode)
    return _SESSION


_SKIP_PROFILE_DIRS = frozenset({
    "Cache",
    "Code Cache",
    "GPUCache",
    "GrShaderCache",
    "ShaderCache",
    "Service Worker",
    "Crashpad",
    "OptGuideOnDeviceModel",
    "component_crx_cache",
})


def clone_chrome_profile(
    dest_dir: Path,
    *,
    source_user_data_dir: Path | None = None,
    profile_name: str = "Default",
) -> Path:
    """Clone an existing closed Chrome profile directory (skipping caches/locks) for reuse."""
    src_root = source_user_data_dir or (
        Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
    )
    if not src_root.is_dir():
        raise ValueError(f"Chrome user-data directory not found: {src_root}")
    for lock_name in ("SingletonLock", "lockfile"):
        if (src_root / lock_name).exists():
            raise ValueError(
                f"Chrome appears to be running ({lock_name} present in {src_root}). "
                "Close Chrome first so profile session files are unlocked."
            )
    src_profile = src_root / profile_name
    if not src_profile.is_dir():
        raise ValueError(f"Chrome profile folder not found: {src_profile}")

    dest_dir.mkdir(parents=True, exist_ok=True)
    local_state = src_root / "Local State"
    if local_state.is_file():
        shutil.copy2(local_state, dest_dir / "Local State")

    dest_profile = dest_dir / "Default"
    if dest_profile.exists():
        shutil.rmtree(dest_profile)
    shutil.copytree(
        src_profile,
        dest_profile,
        ignore=shutil.ignore_patterns(*_SKIP_PROFILE_DIRS, "LOCK", "*.tmp"),
        dirs_exist_ok=True,
    )
    return dest_dir


async def close_session() -> None:
    global _SESSION
    if _SESSION is not None:
        await _SESSION.close()
        _SESSION = None


async def fetch(
    url: str,
    *,
    settings,
    rule,
    profile_mode: Literal["logged_out", "signed_in"] = "signed_in",
) -> RawResponse:
    """Tier-3 entry point used by the fetch router."""
    if not getattr(settings, "browser_enabled", False):
        raise TierUnavailable("Tier 3 is disabled; set KONNEKT_BROWSER_ENABLED=true")
    if not getattr(rule, "allow_browser", False):
        raise TierUnavailable("Tier 3 is disabled for this domain by policy")
    if getattr(rule, "max_tier", 0) < 3:
        raise TierUnavailable("Tier 3 exceeds this domain's max_tier")
    session = await get_session(settings, profile_mode=profile_mode)
    if session._pages >= getattr(settings, "browser_max_pages_per_session", 40):
        await close_session()
        session = await get_session(settings, profile_mode=profile_mode)
    return await session.navigate(url)
