# Konnekt — Operational Results & Multi-Run Live Benchmarks

**Repository:** `Outrajas/konnekt` (`main`)
**Python Target:** `>=3.12,<3.13`
**Verification Baseline:** `ruff check src tests` clean (`0` errors); `pytest -q` passing (`675 passed, 10 warnings`)

---

## 1. Executive Summary

`konnekt` is a self-hosted, local-first job-discovery, people-intelligence, email-enrichment, and grounded cold-outreach engine designed for high-signal, low-noise engineering and AI/ML recruiting workflows.

Across multiple end-to-end live runs (`D0b`–`D0g`, `task-4446`, `task-4676`, `task-4757`, `task-4777`, `task-4790`, `task-4802`, and `task-4882`), the pipeline has indexed **222 companies**, **346 qualified job postings** across **19 job boards and company career pages**, **159 decision-makers**, **133 web-published email addresses**, and **82 tailored outreach drafts**, executing **79 tracked SMTP deliveries** with **`1` human reply** and automatic suppression of **`6` hard bounces**.

---

## 2. Live Multi-Run Benchmarks (Directly Measured)

All timings below are taken directly from live PowerShell / CLI execution logs on Windows 11 with local Docker `SearXNG` (`http://127.0.0.1:8888`), local Ollama (`qwen3.5:4b` / `qwen3.5:2b`), remote Groq (`openai/gpt-oss-20b`), and headed Patchright Chromium (`Tier 3`).

### 2.1 Progression Across End-to-End Pipeline Runs

| Run ID | Scope & Mode | Total Wall Time | Boards / Discovery | Research & People | Email Stage | Drafting & Review | Outcome |
|---|---|---|---|---|---|---|---|
| **D0b** (`Baseline`) | Single company (`uniphore.com`), `SMTP=off` | `9m 59s` (`599s`) | `3` career links | `10` people, `2` emails | Skipped (`<1s`) | `3 / 5` drafts | Proven concept; leaked marketing link |
| **D0c** (`Pre-5a6d8f2`) | Single company (`uniphore.com`) | `28m 08s` (`1,687.5s`) | `21` headings leaked | `12` people | `~150s` probe stall | `0 / 5` (`Qwythos-9B` timeout) | Exposed LLM & careers leaks |
| **D0g** (`ee5921c`) | Single company (`uniphore.com`), `SMTP=off` | **`6m 50s`** (`409.8s`) | Workday skip (`0` noise) | `12` people via `site_ledger` | **`< 1s`** (`60` cands) | **`5 / 5`** (`2–39s` Groq, `45s` `qwen3.5:4b`) | **D0 PASS** (`0` fake jobs, `0` locks) |
| **Run #1** (`task-4446`) | `--board all`, `10` cos, `8` ppl, `15` drafts, live SMTP probe | `1h 37m 59s` | `149` board jobs (`6m29s`) + `90` CSV jobs (`2m34s`) | `52` people / `19` emails (`28m56s`) + `16` new (`11m53s`) | `27m 41s` (`254` cands; ISP port 25 blocked) | `10m 40s` (`15` drafted, `8` persisted; `71` review rows) | Full 19-board E2E pass |
| **Watch #1** (`task-4676`) | Perpetual `watch --boards all --all-locations` (stopped mid-wave) | `~45m` (`stopped`) | Proxy check `33s` (`9/35` live); `19` boards in `4m 53s` | Pre-`37b7e0c` duplicate `resolve_company` bottleneck | Skipped (`--no-smtp`) | N/A (`smtp_send_enabled=False`) | Identified `resolve_company` dedup fix (`37b7e0c`) |
| **Run #2** (`task-4802`) | `--board all`, `10` cos, `8` ppl, `15` drafts, uninterrupted | `1h 17m 58s` | `147` board jobs (`~5m27s` warm cache) + `90` CSV (`2m00s`) | `6` people / `38` web strings (`7m22s`) + `8` ppl (`7m56s`) | `35m 55s` (`361` cands; ISP port 25 blocked) | `12m 56s` (`15` drafted via Groq `429` -> `qwen3.5:4b`; `82` review rows) | Led to placeholder & `120s` budget fixes (`37b7e0c`) |
| **Run #3** (`task-4882`) | `--board all --max-companies 25` (stopped in CSV discovery) | `~28m` (`stopped`) | Scraped all `19` boards + resolved domains (`222` total cos, `346` jobs) | Stopped before `research` | N/A | N/A | Expanded DB job/company corpus |

### 2.2 Per-Component Latency Benchmarks

| Subsystem | Observed Throughput / Latency | Environment / Notes |
|---|---|---|
| **Docker + SearXNG Boot** | `~35–45s` cold start | Auto-launched via `searxng_docker.py` when offline |
| **Free Proxy Validation (`refresh_free_proxies`)** | `33s` for `35` probes (`9/35` live kept) | Observed in `task-4676` Cycle 1 |
| **19-Board Multi-Tier Scrape** | `4m 53s` – `6m 29s` | Covers Tier 1 HTTP, Tier 2 Obscura, Tier 3 headed Patchright |
| **Groq Remote Draft (`openai/gpt-oss-20b`)** | `2s` – `39s` per draft | JSON mode + auto schema repair; falls back to Ollama on `HTTP 429` |
| **Ollama Local Draft (`qwen3.5:4b`, `think: false`)** | `42.7s` – `47.4s` per draft | Measured across `15` drafts (`10m40s` in `task-4446`) and `11` drafts (`8m41s` in `task-4777`) |
| **Gmail SMTP Delivery (`send_manual_draft`)** | `~5.3s` – `5.4s` per email | `32s` for `6` mails (`task-4757`) & `59s` for `11` mails (`task-4790`) with PDF attachment (`0` transport errors) |
| **Email Stage (`email_e2e`)** | `< 1s` (`60` cands) with port-25 off/tripped vs `27m–35m` pre-breaker | Port-25 circuit breaker (`37b7e0c`) now trips after `2` unreachable probes |

---

## 3. Cumulative Database & Outreach Audit (`data/cache/konnekt.db`)

### 3.1 Pipeline Inventory

| Entity | Total | Highlights |
|---|---:|---|
| **Companies** | **222** | Resolved across CSV targets and multi-board discovery |
| **Jobs** | **346** | Filtered for stack fit & compensation `>= INR 20,000/mo`; **`38` Remote roles** boosted (`+0.25`) |
| **People** | **159** | Extracted from careers/about pages, SearXNG/DDG/Bing research, and agentic traversal |
| **Email Candidates** | **459** | **`133` web-published (`found_on_web=1`)**; role inboxes & `@2x.webp`/placeholder stems stripped |
| **Generated Drafts** | **82** | Markdown + SQLite records referencing verified project metrics |
| **Outreach Sent** | **79** | Manual-gated Gmail SMTP sends with `ojas_apratim_resume.pdf` attached |

### 3.2 Yield by Discovery Source (`346` Jobs)

| Source | Jobs | Primary Fetch Tier |
|---|---:|---|
| Company Careers & ATS (`careers-page`) | 82 | Tier 1 HTTP / Tier 3 Browser |
| Curated Archive (`outreach_archive`) | 79 | Local dataset |
| RemoteOK (`remoteok`) | 31 | Tier 1 JSON API |
| Indeed Waterfall (`waterfall-indeed`) | 24 | Search dork + Tier 1 |
| Glassdoor Waterfall (`waterfall-glassdoor`) | 22 | Search dork + Tier 1 |
| Wellfound (`wellfound`) | 19 | Tier 1 HTTP |
| Instahyre (`instahyre`) | 18 | Tier 1 JSON API |
| We Work Remotely (`weworkremotely`) | 14 | Tier 1 RSS |
| LinkedIn Guest (`linkedin-guest`) | 12 | Tier 1 Guest API |
| Himalayas (`himalayas`) | 12 | Tier 1 JSON API |
| Welcome to the Jungle (`waterfall-wtj`) | 10 | Search + Tier 3 Browser |
| Naukri (`waterfall-naukri`) | 8 | Search + Tier 3 Browser |
| Remotive (`remotive`) | 6 | Tier 1 JSON API |
| Open-Web Dorking (`dork-search`) | 3 | SearXNG / Bing / DDG |
| Wellfound Fallback (`waterfall-wellfound`) | 2 | Search fallback |
| Unstop (`unstop`) | 2 | Tier 1 JSON API |
| `startup.jobs` / `foundit` | 1 each | Tier 1 / Tier 3 Browser |

### 3.3 Outreach Delivery & Inbox Feedback Audit
- **Total sent:** `79` emails across Bengaluru, Remote, and Pan-India AI/ML, Data Science, and Quant targets.
- **Inbox triage (`apratimojas@gmail.com` via IMAP):**
  - **`1` human reply** logged (`outreach.outcome='reply'`).
  - **`6` hard bounces** detected (`550` / Office 365 restriction), automatically recorded in `suppression`, flagged `outreach.outcome='bounce'`, and marked `email_candidate.verification_verdict='kill'`.
- **Verification hygiene:** Pure unverified `0.10 pattern_only` guesses, `84` scraped `@2x.webp` asset strings, `39` third-party sponsor/example strings (`ndba.com`, `first.last@bhg-inc.com`), off-target aggregator inboxes (`workatastartup@ycombinator.com`), and the `granica.ai` test fixture were excluded from sending.

---

## 4. Architectural Hardening Delivered (Post-D0 -> `c110af9`)

- **`a48a67b` & `20eb50b` — Infrastructure & Docker Automation:** Auto-starts Docker Desktop + SearXNG before live commands (`run-all`, `e2e`, `research`, `people`, `single-check`, `watch`) and isolates `crawl4ai` import checks via `importlib.util.find_spec`.
- **`e3a1415` — OSINT Corroboration (Option B):** Cross-checks Maigret/GitHub profiles against LinkedIn handles, bio company/role tokens, domain emails, and public GitHub org membership.
- **`c12da25` & `8914576` — Search & Compensation Tuning:** Skips email guessing when a verified/web email exists, skips LinkedIn HTTP `999` page fetches when snippets already yield metadata, adds `+0.25` remote job boost, and enforces a `20,000` INR/month pay floor.
- **`9114dfa` — Scraper, Response Detection & Browser Fixes:** Prevents HTTP `200` JSON responses (SearXNG `"CAPTCHA"` engine metadata) from false-flagging as HTML challenges; blocks `.webp`/`.svg`/`@2x` asset pseudo-emails; strips `/` company aliases in `_queries()`; adds `_is_relevant_search_hit()`; and resets Patchright `BrowserSession` across `asyncio.run()` loop boundaries.
- **`37b7e0c` — Scale, Site Ledger & Latency Fixes:** Seeds `research_company()` directly from `site_ledger` (`people_path` + `link_hints`), prioritizes personal emails (`@gmail.com`, `@proton.me`, `@pm.me`, `@outlook.com`, `@yahoo.com`), filters placeholder locals (`first.last@`, `jdoe@`) and numeric company names, adds a `2`-probe port-`25` SMTP circuit breaker, and deduplicates `resolve_company()` in perpetual `watch`.

---

## 5. Known Operational Constraints

1. **ISP Port-25 Blocking:** Outbound TCP port `25` (`SMTP RCPT TO`) is blocked on the residential network, leaving pattern-guessed candidates at `0.10` (`pattern_only`). With `37b7e0c`, `run_email_e2e()` trips its circuit breaker after `2` unreachable probes rather than waiting `30–90s` per person.
2. **Workday ATS (`*.myworkdayjobs.com`):** Redirects are detected cleanly without scraping marketing headings; native Workday JSON parsing remains deferred (`docs/PHASE_D_BACKLOG.md`).
