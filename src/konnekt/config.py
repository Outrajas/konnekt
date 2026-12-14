import os
from pathlib import Path
from types import MethodType
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

_SETTING_ENV_NAMES: dict[str, str] = {}
_SETTING_ENV_NAMES_PRESENT: dict[str, set[str]] = {}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="KONNEKT_",
        env_ignore_empty=True,
        extra="ignore",
        populate_by_name=True,
    )

    data_dir: Path = Path("data")
    input_dir: Path = Path("data/input")
    output_dir: Path = Path("data/output")
    cache_dir: Path = Path("data/cache")
    db_path: Path = Path("data/cache/konnekt.db")
    domain_policy_path: Path = Path("data/domain_policy.toml")
    denylist_hosts_path: Path = Path("data/denylist_hosts.txt")

    smtp_mail_from: str | None = Field(
        default=None,
        validation_alias=AliasChoices("SMTP_MAIL_FROM", "KONNEKT_SMTP_MAIL_FROM"),
    )
    smtp_verify_mode: Literal["off", "null_sender", "domain"] = "off"
    operator_name: str = Field(
        default="",
        validation_alias=AliasChoices("OPERATOR_NAME", "KONNEKT_OPERATOR_NAME"),
    )
    operator_email: str = Field(
        default="",
        validation_alias=AliasChoices("OPERATOR_EMAIL", "KONNEKT_OPERATOR_EMAIL"),
    )
    scraper_email: str = Field(
        default="",
        validation_alias=AliasChoices("SCRAPER_EMAIL", "KONNEKT_SCRAPER_EMAIL"),
    )
    smtp_send_enabled: bool = False
    smtp_send_host: str = "smtp.gmail.com"
    smtp_send_port: int = 587
    smtp_send_user: str = Field(
        default="",
        validation_alias=AliasChoices("SMTP_SEND_USER", "KONNEKT_SMTP_SEND_USER"),
    )
    smtp_send_password: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("SMTP_SEND_PASSWORD", "KONNEKT_SMTP_SEND_PASSWORD"),
    )
    smtp_timeout: float = 10.0
    smtp_timeout_seconds: float = 10.0
    smtp_max_concurrent: int = 5
    dns_nameservers: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("DNS_NAMESERVERS", "KONNEKT_DNS_NAMESERVERS"),
    )

    request_delay_seconds: float = 1.0
    min_confidence_to_emit: float = 0.4

    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    http_timeout_seconds: float = 20.0
    cache_ttl_days: int = 14
    default_domain_min_delay_s: float = 3.0
    default_domain_max_delay_s: float = 8.0
    default_domain_daily_cap: int = 30
    pause_hours_on_block: int = 48
    rolling_budget: bool = False
    pause_minutes_on_block: int = 10

    walk_max_fetches: int = 8
    walk_max_depth: int = 3
    walk_stale_hops: int = 2
    walk_wall_clock_seconds: int = 600

    obscura_path: Path | None = Field(
        default=None,
        validation_alias=AliasChoices("OBSCURA_PATH", "KONNEKT_OBSCURA_PATH"),
    )
    obscura_stealth: bool = Field(
        default=True,
        validation_alias=AliasChoices("OBSCURA_STEALTH", "KONNEKT_OBSCURA_STEALTH"),
    )
    obscura_timeout_seconds: int = Field(
        default=30,
        validation_alias=AliasChoices(
            "OBSCURA_TIMEOUT_SECONDS", "KONNEKT_OBSCURA_TIMEOUT_SECONDS"
        ),
    )

    proxy_url: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("PROXY_URL", "KONNEKT_PROXY_URL"),
    )
    proxy_tier1: bool = True
    proxy_tier2: bool = True
    proxy_tier3: bool = True
    proxy_file: Path | None = Path("data/proxies.txt")

    browser_enabled: bool = False
    browser_headed: bool = True
    browser_compact: bool = True
    browser_compact_width: int = 960
    browser_compact_height: int = 720
    browser_engine: Literal["auto", "camoufox", "patchright", "playwright"] = "auto"
    browser_channel: str | None = Field(
        default="chrome",
        validation_alias=AliasChoices("BROWSER_CHANNEL", "KONNEKT_BROWSER_CHANNEL"),
    )
    browser_profile_dir: Path = Path("data/browser-profile")
    browser_timeout_seconds: float = 45.0
    browser_wait_until: str = "domcontentloaded"
    browser_settle_ms: int = 1200
    browser_manual_challenge_wait_s: int = 90
    browser_locale: str = "en-IN"
    browser_timezone: str = "Asia/Kolkata"
    browser_viewport_width: int = 1280
    browser_viewport_height: int = 900
    browser_max_pages_per_session: int = 40
    browser_user_agent: str | None = None
    auto_browser_profile_switch: bool = True
    browser_logged_out_threshold_pct: float = 0.90
    browser_human_pace: bool = True

    flaresolverr_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("FLARESOLVERR_URL", "KONNEKT_FLARESOLVERR_URL"),
    )

    live_terminal: bool = False
    bangalore_only: bool = False
    january_start_only: bool = False

    llm_base_url: str | None = Field(
        default=None, validation_alias=AliasChoices("LLM_BASE_URL", "KONNEKT_LLM_BASE_URL")
    )
    llm_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("LLM_API_KEY", "KONNEKT_LLM_API_KEY")
    )
    llm_model: str | None = Field(
        default=None, validation_alias=AliasChoices("LLM_MODEL", "KONNEKT_LLM_MODEL")
    )
    llm_fast_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_FAST_MODEL", "KONNEKT_LLM_FAST_MODEL"),
    )
    llm_reasoning_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_REASONING_MODEL", "KONNEKT_LLM_REASONING_MODEL"),
    )
    llm_draft_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_DRAFT_MODEL", "KONNEKT_LLM_DRAFT_MODEL"),
    )
    llm_local_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_LOCAL_BASE_URL", "KONNEKT_LLM_LOCAL_BASE_URL"),
    )
    llm_local_model: str = Field(
        default="qwen3.5:4b",
        validation_alias=AliasChoices("LLM_LOCAL_MODEL", "KONNEKT_LLM_LOCAL_MODEL"),
    )
    llm_local_timeout_s: float = Field(
        default=180.0,
        validation_alias=AliasChoices("LLM_LOCAL_TIMEOUT_S", "KONNEKT_LLM_LOCAL_TIMEOUT_S"),
    )
    llm_draft_max_tokens: int = Field(
        default=600,
        validation_alias=AliasChoices("LLM_DRAFT_MAX_TOKENS", "KONNEKT_LLM_DRAFT_MAX_TOKENS"),
    )
    llm_draft_timeout_s: float = Field(
        default=120.0,
        validation_alias=AliasChoices("LLM_DRAFT_TIMEOUT_S", "KONNEKT_LLM_DRAFT_TIMEOUT_S"),
    )
    llm_draft_retry_timeout_s: float = Field(
        default=90.0,
        validation_alias=AliasChoices(
            "LLM_DRAFT_RETRY_TIMEOUT_S", "KONNEKT_LLM_DRAFT_RETRY_TIMEOUT_S"
        ),
    )
    llm_draft_fallback_model: str = Field(
        default="qwen3.5:2b",
        validation_alias=AliasChoices(
            "LLM_DRAFT_FALLBACK_MODEL", "KONNEKT_LLM_DRAFT_FALLBACK_MODEL"
        ),
    )
    llm_postprocess_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_POSTPROCESS_MODEL", "KONNEKT_LLM_POSTPROCESS_MODEL"),
    )
    llm_remote_enabled: bool = Field(
        default=True,
        validation_alias=AliasChoices("LLM_REMOTE_ENABLED", "KONNEKT_LLM_REMOTE_ENABLED"),
    )
    llm_switch_on_limit: bool = Field(
        default=True,
        validation_alias=AliasChoices("LLM_SWITCH_ON_LIMIT", "KONNEKT_LLM_SWITCH_ON_LIMIT"),
    )
    llm_rotate: bool = Field(
        default=False,
        validation_alias=AliasChoices("LLM_ROTATE", "KONNEKT_LLM_ROTATE"),
    )
    llm_cooldown_seconds: float = Field(
        default=0.0,
        validation_alias=AliasChoices("LLM_COOLDOWN_SECONDS", "KONNEKT_LLM_COOLDOWN_SECONDS"),
    )
    llm_fallback_base_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "LLM_FALLBACK_BASE_URL", "KONNEKT_LLM_FALLBACK_BASE_URL"
        ),
    )
    llm_fallback_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "LLM_FALLBACK_API_KEY", "KONNEKT_LLM_FALLBACK_API_KEY"
        ),
    )
    llm_fallback_model: str | None = Field(
        default=None,
        validation_alias=AliasChoices("LLM_FALLBACK_MODEL", "KONNEKT_LLM_FALLBACK_MODEL"),
    )
    llm_max_input_chars: int = Field(
        default=12_000,
        validation_alias=AliasChoices("LLM_MAX_INPUT_CHARS", "KONNEKT_LLM_MAX_INPUT_CHARS"),
    )
    llm_timeout_seconds: float = Field(
        default=60.0,
        validation_alias=AliasChoices("LLM_TIMEOUT_SECONDS", "KONNEKT_LLM_TIMEOUT_SECONDS"),
    )
    llm_requests_per_minute: int = Field(
        default=10,
        validation_alias=AliasChoices(
            "LLM_REQUESTS_PER_MINUTE", "KONNEKT_LLM_REQUESTS_PER_MINUTE"
        ),
    )
    llm_daily_cap: int = Field(
        default=100,
        validation_alias=AliasChoices("LLM_DAILY_CAP", "KONNEKT_LLM_DAILY_CAP"),
    )

    searxng_base_url: str | None = None
    searxng_auto_start: bool = Field(
        default=True,
        validation_alias=AliasChoices("SEARXNG_AUTO_START", "KONNEKT_SEARXNG_AUTO_START"),
    )

    retention_days: int = 30
    consolidated_archive_dir: Path | None = None

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        """Track the selected environment variable name without retaining or displaying values."""
        for source in (env_settings, dotenv_settings):
            original = source.get_field_value

            def tracked(self, field, field_name, _original=original):
                value, key, complex_value = _original(field, field_name)
                legacy_env = f"LEADFORGE_{field_name.upper()}"
                if value is None and hasattr(self, "env_vars"):
                    ignore_empty = bool(self.config.get("env_ignore_empty", True))
                    for env_k, env_v in self.env_vars.items():
                        if env_k.upper() == legacy_env and (
                            not ignore_empty or env_v not in (None, "")
                        ):
                            value = env_v
                            key = env_k
                            for _fk, _en, is_c in self._extract_field_info(field, field_name):
                                complex_value = is_c
                                break
                            break
                if field_name in {
                    "smtp_mail_from",
                    "dns_nameservers",
                    "obscura_path",
                    "obscura_stealth",
                    "obscura_timeout_seconds",
                    "llm_base_url",
                    "llm_api_key",
                    "llm_model",
                    "llm_max_input_chars",
                    "llm_timeout_seconds",
                    "llm_requests_per_minute",
                    "llm_daily_cap",
                }:
                    aliases = []
                    validation_alias = getattr(field, "validation_alias", None)
                    if isinstance(validation_alias, AliasChoices):
                        aliases.extend(str(alias) for alias in validation_alias.choices)
                    for _field_key, env_name, _is_complex in self._extract_field_info(
                        field, field_name
                    ):
                        prefix = str(self.config.get("env_prefix") or "")
                        candidates = [*aliases, env_name, legacy_env]
                        if prefix and not env_name.upper().startswith(prefix.upper()):
                            candidates.append(prefix + env_name)
                        available = {name.upper() for name in self.env_vars}
                        available.update(name.upper() for name in os.environ)
                        present = _SETTING_ENV_NAMES_PRESENT.setdefault(field_name, set())
                        present.update(
                            name.upper() for name in candidates if name.upper() in available
                        )
                        found_name = next(
                            (name.upper() for name in candidates if name.upper() in available),
                            None,
                        )
                        if found_name:
                            _SETTING_ENV_NAMES.setdefault(field_name, found_name)
                            break
                    if value is not None:
                        _SETTING_ENV_NAMES.setdefault(field_name, str(key).upper())
                return value, key, complex_value

            source.get_field_value = MethodType(tracked, source)
        return init_settings, env_settings, dotenv_settings, file_secret_settings


def setting_env_name(field_name: str) -> str | None:
    """Return only the selected setting variable's name, never its value."""
    return _SETTING_ENV_NAMES.get(field_name)


def setting_env_names(field_name: str) -> tuple[str, ...]:
    """Return only the names of supplied aliases for a setting."""
    return tuple(sorted(_SETTING_ENV_NAMES_PRESENT.get(field_name, set())))


settings = Settings()

for _d in (settings.input_dir, settings.output_dir, settings.cache_dir):
    _d.mkdir(parents=True, exist_ok=True)
