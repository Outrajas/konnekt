# Konnekt — Operational Results & Release Summary (2026-12-15)

**Repository:** `Outrajas/konnekt` (`main`)
**Validation Status:** `ruff check src tests` clean; `pytest -q` passing (`675 passed` on latest commit `37b7e0c`)
**Runtime Stack:** 3-tier fetch escalation (`Scrapling`/`curl_cffi` -> `Obscura` -> headed `Patchright` Chromium), local Docker `SearXNG` with DDG/Bing fallbacks, local Ollama (`qwen3.5:4b` / `qwen3.5:2b`) + remote Groq (`openai/gpt-oss-20b`), OSINT corroboration (`Maigret`, `theHarvester`, GitHub org/repo checks), and manual-gated Gmail SMTP outreach.

---

## 1. End-to-End Cumulative Pipeline Metrics

Metrics directly observed in the live operational database (`data/cache/konnekt.db` as of 2026-12-15):

| Metric | Count | Notes |
|---|---:|---|
| **Target Companies Indexed** | **222** | Seeded CSV targets + board-discovered + resolved real domains |
| **Qualified Jobs Persisted** | **346** | Filtered to entry/mid engineering/AI/analytics roles, pay floor >= INR 20,000/mo |
| **Remote Jobs Indexed** | **38** | Boosted (`+0.25`) in scoring via remote-first profile preferences |
| **People / Decision-Makers Found** | **159** | Extracted from team pages, open-web search, agentic walk, and archive intel |
| **Email Candidates Evaluated** | **459** | Scored across Tiers A/B/C with role-inbox & asset filtering |
| **Web-Published Emails (`found_on_web=1`)** | **133** | Non-guessed addresses verified on public pages or employer postings |
| **Personalized Drafts Generated** | **82** | Grounded in `profile.json`, citing verified project & internship metrics |
| **Outreach Sent** | **79** | Manual-gated SMTP delivery with tailored subject/body and PDF resume attachment |
| **Replies / Bounces Tracked** | **1 reply / 6 bounces** | Hard bounces auto-added to `suppression` (`6` rows) and marked `kill` |

---

## 2. Live Board Discovery Coverage (19 Configured Sources)

During live `--board all` runs (`task-4446`, `task-4676`, `task-4802`), all **19** board adapters executed with Tier 1–3 escalation and proxy support (`346` cumulative unique jobs stored across boards and company career pages):

| Source | Cumulative Jobs in DB | Primary Transport |
|---|---:|---|
| Company `/careers` & ATS pages (`careers-page`) | 82 | Tier 1 HTTP / Tier 3 Browser |
| Historical / Consolidated Archive (`outreach_archive`) | 79 | Local curated archive |
| RemoteOK (`remoteok`) | 31 | Tier 1 JSON API |
| Indeed Waterfall (`waterfall-indeed`) | 24 | Search / Tier 1 |
| Glassdoor Waterfall (`waterfall-glassdoor`) | 22 | Search / Tier 1 |
| Wellfound (`wellfound`) | 19 | Tier 1 |
| Instahyre (`instahyre`) | 18 | Tier 1 JSON API |
| We Work Remotely (`weworkremotely`) | 14 | Tier 1 RSS |
| LinkedIn Guest API (`linkedin-guest`) | 12 | Tier 1 Guest Endpoint |
| Himalayas (`himalayas`) | 12 | Tier 1 JSON API |
| Welcome to the Jungle (`waterfall-wtj`) | 10 | Search / Tier 3 Browser |
| Naukri Waterfall (`waterfall-naukri`) | 8 | Search / Tier 3 Browser |
| Remotive (`remotive`) | 6 | Tier 1 JSON API |
| Open-Web Dorking (`dork-search`) | 3 | SearXNG / Bing / DDG |
| Wellfound Waterfall (`waterfall-wellfound`) | 2 | Search fallback |
| Unstop (`unstop`) | 2 | Tier 1 Public API |
| `startup.jobs` / `foundit` | 1 each | Tier 1 / Tier 3 Browser |

---

## 3. Major Engineering Milestones & Hardening (`D0` -> Latest `main`)

1. **Tier 3 Browser & Anti-Bot Stability**
   - Resolved cross-event-loop Patchright `AttributeError` (`BrowserContext.new_page: 'NoneType' object has no attribute 'send'`) by tracking the originating event loop in `BrowserSession` and tearing down stale contexts cleanly on `asyncio.run()` boundaries (`9114dfa`).
   - Added automatic Docker Desktop + SearXNG startup across all live CLI commands including `watch` (`a48a67b`, `20eb50b`).
   - Fixed `classify_response()` so valid HTTP `200` JSON responses (such as SearXNG `"unresponsive_engines": [[..., "CAPTCHA"]]`) are never misclassified as HTML challenge pages (`9114dfa`).

2. **Discovery, Filtering & Remote/Pay Tuning**
   - Added remote-first scoring boost (`+0.25`) and lowered minimum monthly compensation floor to **INR 20,000/month** across matching, `job_intel`, `wellfound`, and `consolidated` (`8914576`).
   - Added `site_ledger` pre-seeding in `research_company()`, dedicated personal-email dorks (`@gmail.com`, `@proton.me`, `@pm.me`, `@outlook.com`, `@yahoo.com`), placeholder-name/email filtering (`first.last@`, `jdoe@`, `@2x.webp`, numeric board titles), and tightened per-company `ResearchBudget` (`120s`) (`9114dfa`, `37b7e0c`).
   - Deduplicated `resolve_company()` per wave and skipped board hostnames inside the perpetual `watch` loop (`37b7e0c`).

3. **Local-First LLM & SMTP Reliability**
   - Locked local-first inference (`qwen3.5:4b` / `qwen3.5:2b` via Ollama with `think: false`) accelerated by Groq (`openai/gpt-oss-20b`), with HTTP `400 json_validate_failed` schema retry and persistent daily `429` fallback (`ed44590`, `ee5921c`).
   - Prevented wasted pattern guessing when a verified/web-published email already exists (`c12da25`) and added a per-run port-`25` circuit breaker in `email_e2e` after `2` unreachable probes (`37b7e0c`).

4. **OSINT Corroboration & Outreach Safety**
   - Strengthened `osint_people` Option B corroboration across LinkedIn handles, email-domain matches, role/company bio tokens, and public GitHub org membership (`e3a1415`), plus isolated `crawl4ai` import checks (`a48a67b`).
   - Hardened delivery safety: outbound sends remain strictly manual-gated (`send_manual_draft`), automatically exclude suppressed bounces (`6` recorded) and prior `outreach` recipients, and require real `found_on_web=1` or SMTP-verified targets unless explicitly overridden.

---

## 4. Known Operational Limits
- **ISP Outbound Port 25 Block:** Port `25` (`SMTP RCPT TO`) is unreachable from the local residential network, so pattern-only guesses remain unverified (`0.10`) and outreach relies on `found_on_web=1` addresses and personal-email discovery. The port-`25` circuit breaker keeps `email_e2e` runtime under ~`1s` once detected.
- **Workday ATS:** Companies redirecting to `*.myworkdayjobs.com` (e.g., `fractal.ai`) are detected cleanly without leaking nav strings; Workday API parsing remains deferred.
- **Per-Stage Targeted Runs:** For fast enrichment over already-discovered companies without re-scraping all 19 boards, run `konnekt research-all --max-companies 25 --live`.
