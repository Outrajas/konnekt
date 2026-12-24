# Konnekt

**Self-hosted job discovery, open-web people intelligence, RAG site-ledger traversal, and grounded outreach pipeline.**

Validated across live end-to-end runs on Windows (`346` qualified jobs across `222` companies, `159` decision-makers, `133` web-published emails, `82` personalized drafts, and `79` tracked outreach sends in benchmarked baseline; see [docs/RESULTS.md](docs/RESULTS.md) and [docs/D0_REPORT.md](docs/D0_REPORT.md)).

---

## Key Capabilities

- **3-Tier Adaptive Fetch Router (`web/`):** Escalates seamlessly from impersonating HTTP (`Scrapling` + `curl_cffi`) to stealth fetching (`Obscura`) to a headed `Patchright` Chromium browser (`Tier 3`) with automated logged-out/signed-in profile switching, human pacing, proxy rotation, SQLite page caching, and domain rate-limit budgets.
- **19-Source Job Discovery (`sources/` & `stages/`):** Scrapes Indian and remote-first boards (`instahyre`, `wellfound`, `foundit`, `unstop`, `naukri`, `hirist`, `cutshort`, `serp-jobs`, `linkedin`, `indeed`, `glassdoor`, `remoteok`, `remotive`, `himalayas`, `weworkremotely`, `wtj`, `startup.jobs`, `hn`, `yc`) plus company `/careers` pages and Greenhouse/Lever/Ashby ATS endpoints, with remote boosting (`+0.25`) and compensation floor filtering (`>= INR 20,000/mo`).
- **SearXNG + Fallback Dorking & Agentic Walk:** Auto-starts local Docker Desktop + `SearXNG` (`searxng_docker.py`) with automatic fallback to `DuckDuckGo` and `Bing`, combining deterministic `site_ledger` RAG heuristics (`site_intelligence` & `discovered_source` spanning hosts) with an LLM-guided agentic walk (`people_agent.py`), proximity email attribution, off-topic 3rd-party guards, and targeted company-tree `hr-walk` discovery (`research.py`, `perpetual.py`).
- **OSINT & Passive Verification (`osint/`, `tools/passive_verify.py`):** Integrates `Maigret`, `theHarvester`, public GitHub org/patch email resolution, and DNS MX / Gravatar / OpenPGP passive checks while strictly isolating third-party CLI execution and filtering generic/placeholder noise.
- **Local-First + Tunneled LLM & Kaggle Offloading (`llm/`, `postprocess.py`, `kaggle/`):** Routes fast walk/extraction to local Ollama (`qwen3.5:2b` / `qwen3.5:4b`, `think: false`) with optional `Groq` acceleration (`openai/gpt-oss-20b`), daily `429` exhaustion tracking, schema repair, chunked `Qwythos-9B` knowledge-base post-processing (`postprocess --deep`), native `/api/chat` support for tunneled Colab/Kaggle Ollama endpoints, and a standalone `kaggle-export` / `kaggle-import` pipeline.
- **Evidence-Gated Outreach & Applied AI Proof (`scoring.py`, `draft_e2e.py`, `send_manual.py`):** Scores contacts across evidence tiers (`A`/`B`/`C`), injects live Konnekt pipeline provenance on Applied AI / LLM outreach, tracks replies and hard bounces in SQLite (`suppression`), and enforces explicit operator authorization (`confirm_send=True`) for all outbound SMTP sends.

---

## Live Benchmark Highlights

| Benchmark | Measured Result | Reference |
|---|---|---|
| **Single-Company E2E (`uniphore.com`, D0g)** | **`6m 50s`**, `5/5` grounded drafts, `0` fake jobs | [docs/D0_REPORT.md](docs/D0_REPORT.md) |
| **19-Board Live Scrape (`--board all`)** | **`4m 53s` – `6m 29s`**, `147–149` qualified jobs/run | [docs/RESULTS.md](docs/RESULTS.md) |
| **Full All-Boards E2E Run (`task-4446` / `task-4802`)** | `1h 18m` – `1h 38m` (incl. `28–36m` pre-breaker blocked port-25 wait) | [docs/RESULTS.md](docs/RESULTS.md) |
| **Local Draft Generation (`qwen3.5:4b`)** | **`42.7s` – `47.4s`** per draft (`2s–39s` on Groq) | [docs/RESULTS.md](docs/RESULTS.md) |
| **Manual SMTP Batch Dispatch** | **`~5.3s` per email** (`6/6` in `32s`; `11/11` in `59s`), `0` errors | [docs/RESULTS.md](docs/RESULTS.md) |
| **Automated Test & Lint Suite** | **`ruff check src tests` + full `pytest` suite clean** | Verified on `main` |

---

## Architecture & Repository Layout

```text
src/konnekt/
├── cli.py                 # Typer CLI commands (doctor, run-all, watch, research-all, email, draft, review, send-manual)
├── config.py              # Pydantic Settings loaded cleanly from .env (KONNEKT_* prefix)
├── db.py                  # SQLite schema & connection helpers (data/cache/konnekt.db)
├── scoring.py             # Evidence tiers (A/B/C), confidence scoring, sendability gates
├── site_ledger.py         # Persistent per-domain path & link hint memory
├── outreach.py            # Suppression list checks, daily ramp caps, reply/bounce tracking
├── llm/                   # Local Ollama (/api/chat) + Groq client, JSON schemas, validators
├── osint/                 # Maigret, Holehe, theHarvester wrappers & isolated binary lookup
├── sources/               # 19 board adapters, ATS parsers, people_agent, crawl4ai, search waterfall
├── stages/                # Pipeline stages: discovery, job_intel_llm, research, people_e2e, email_e2e, draft_e2e, perpetual, postprocess, send_manual
├── tools/                 # MX/SMTP & passive verifiers, email pattern inference
└── web/                   # 3-tier Fetcher router, detect, denylist, robots, proxy pool, budget, SearXNG Docker bootstrap
kaggle/
├── qwythos_kaggle_worker.ipynb  # Autonomous Kaggle T4 GPU chunked Qwythos-9B extractor & packager
├── prepare_bundle.ps1     # Export unseen 200-OK pages to data/output/kaggle_qwythos_bundle/
└── import_intel.ps1       # Import Kaggle JSONL/zip findings into konnekt.db & KB reports
data/
├── boards.md              # Status ledger for all 19 job boards ([live], [blocked], [deferred])
├── domain_policy.toml     # Per-host tier ceilings, delays, daily caps, browser permissions
├── domain_overrides.json  # Resolved domain mappings for board listings
└── input/                 # Operator-local CSV targets, benchmark domains, and PDF resumes (gitignored where personal)
docs/
├── RESULTS.md             # Cumulative metrics & multi-run live benchmarks
├── D0_REPORT.md           # Single-company D0 validation report
├── DECISIONS.md           # Architectural policies (local-first LLM, timeouts, isolation)
├── SPEC.md                # System specification & invariants
├── RUNBOOK.md             # Operational runbook & troubleshooting
└── LIVE_RUN.md            # PowerShell operator guide for live execution
tests/                     # Automated unit, replay, and integration test suite
```

---

## Quickstart (Windows PowerShell)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev,fast,browser,search,osint]"
Copy-Item .env.example .env
.\.venv\Scripts\konnekt.exe doctor
```

> **Note:** Live discovery and drafting expect `data/input/companies.csv`, an ingested resume profile (`profile.json` / `profiles` table), and local Ollama (`ollama pull qwen3.5:4b`). See [docs/QUICKSTART.md](docs/QUICKSTART.md) and [docs/LIVE_RUN.md](docs/LIVE_RUN.md).

---

## Core CLI Commands

| Command | Purpose |
|---|---|
| `konnekt doctor` | Validate Python, `.env`, DB, Ollama/Groq LLMs, Docker/SearXNG, OSINT binaries, and port `25` |
| `konnekt run-all --board all --max-companies 25 --live` | Full E2E pipeline: board scrape -> discovery -> `job_intel` -> OSINT -> research -> people -> email -> draft -> review CSV |
| `konnekt research-all --max-companies 25 --live` | Run targeted open-web search & ledger research across already-discovered companies |
| `konnekt watch --boards all --all-locations --any-start --no-smtp --max-cycles 2 --live` | Bounded continuous discovery + agentic walk (`smtp_send_enabled=False`) |
| `konnekt deep-walk --resume --chunk-size 8` | Re-walk companies with 2x budgets + `site_intelligence` heuristics, then chunked `Qwythos-9B` scan |
| `konnekt hr-walk --resume` | Targeted fast HR + personal-email LLM walk across companies missing HR emails |
| `konnekt postprocess --deep --chunk-size 8` | Run ledger hygiene, pattern backfill, `discovered_source` build, & chunked `Qwythos-9B` page extraction |
| `konnekt kaggle-export` / `konnekt kaggle-import` | Export unseen pages for Kaggle GPU Qwythos processing and merge output back into SQLite |
| `konnekt clear-pauses` | Clear domain cooldown pauses (and optional daily counters) in `domain_state` |
| `konnekt single-check --company <name> --domain <domain>` | Diagnostic single-company check across discovery, dorks, and agentic walk (zero sends) |
| `konnekt send-manual --person-id <id> --to <email> --confirm-send` | Explicitly authorized single-email SMTP send with resume attachment |
| `konnekt export-run-summary` | Export aggregate stage counts to `data/output/run_summary.json` (PII-free) |

---

## Offline Replay Demo (Zero Network / Zero LLM)

Committed demo fixtures use reserved `.invalid` domains and run offline:

```powershell
.\.venv\Scripts\konnekt.exe enrich tests/fixtures/sample_contacts.csv --replay data/fixtures/sample --force
.\.venv\Scripts\konnekt.exe report --since 30
.\.venv\Scripts\konnekt.exe people --company Acme --domain acme.invalid --replay data/fixtures/people/sample
```

For tier benchmarking:

```powershell
Copy-Item data/input/benchmark_domains.template.txt data/input/benchmark_domains.txt
python scripts/benchmark_tiers.py --domains data/input/benchmark_domains.txt --dry-run
```

---

## Safety & Guardrails

- **No silent emailing:** No automated pipeline stage sends email (`smtp_send_enabled=False` by default); outbound sends require explicit operator approval and automatically skip entries in `suppression` or `outreach`.
- **PII & Credential Hygiene:** `.env`, SQLite DBs (`data/cache/`), personal resumes, and output drafts/CSVs are gitignored; `export-run-summary` excludes names, emails, and raw page bodies.
- **Policy-Governed Fetching:** Every request routes through `Fetcher`, enforcing denylists, rate-limit budgets, proxy rotation, and bounded challenge handling.
