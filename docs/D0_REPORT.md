# Phase D0 Validation Report (2026-12-14)

## Executive Verdict: **PASS**
All D0 acceptance criteria are met cleanly on an isolated scratch DB (`data/cache/d0b.db`) against `uniphore.com` with `KONNEKT_SMTP_VERIFY_MODE="off"` and no shell LLM overrides:

| Metric | D0b (Baseline) | D0c (Pre-Commit 5) | D0f (Pre-`ee5921c`) | **D0g (Final, `ee5921c`)** |
|---|---|---|---|---|
| Total Wall Runtime | 9m 59s (599s) | 28m 08s (1687.5s) | 18m 27s (1107.3s) | **6m 50s (`409.8s`)** |
| Drafts Generated / Persisted | 3 / 5 | 0 / 5 | 5 / 5 | **5 / 5** |
| False `cigna.com` / `Benefits` Job | Yes | No | No | **No** |
| `404` / Homepage Marketing Job Leaks | Yes (`Page not found`) | Yes (`21` homepage headings) | No (`0` fake jobs) | **No (`0` fake jobs)** |
| Blocked Port-25 `>> email` Stall | Yes (`~150s`) | Yes (`~150s`) | Yes (`~150s`) | **No (`<1s` for 60 candidates)** |
| `Qwythos-9B` Timeout Stalls in Pipeline | N/A | `3 × 120s` | `3 × 120s` (`6m`) | **0 (post-processing only)** |
| Groq `400 json_validate_failed` Drops | 2 unhandled | Every call | Resolved (`2s`, `9s`) | **Resolved (4/5 Groq, 1/5 local)** |

---

## Work Completed Since Commit 3 (`5a6d8f2`)

1. **`5a6d8f2` — Skip 404 careers pages & capture Groq 400 body**
   - Updated `careers.py` and `discovery.py` to skip HTTP `>= 400` responses and `"Page not found"` headings/titles.
   - Added HTTP 400 response body logging and `LLMProviderBadRequest` (separate from `RateLimitError` so 400s never mark remote quota exhausted).
2. **`e41afac` — Per-role draft tuning & Qwen fallback**
   - Added `llm_draft_max_tokens=600`, `llm_draft_timeout_s=120`, `llm_draft_retry_timeout_s=90`, and bounded `MAX_PERSON_CONTEXT_CHARS=1500` in `draft_e2e.py`.
   - Allowed `draft_e2e.py` to draft researched contacts when a target company has `0` scraped ATS jobs (e.g., unsupported Workday).
3. **`ed44590` — Root-cause fixes for Groq 400, Ollama thinking hangs, & homepage leaks**
   - Extended `_unsupported_json_mode()` to catch Groq `json_validate_failed` and retry automatically without `response_format`, plus omitted `max_tokens` clamping on remote reasoning models (`openai/gpt-oss-20b` returned valid JSON in 2s–9s).
   - Routed local `qwen3*` calls through Ollama `/api/chat` with `"think": false` (falling back to `/v1/chat/completions` on 404), cutting local response latency from `120s` timeouts down to `19.9s` (`qwen3.5:2b`) and `45–52s` (`qwen3.5:4b`).
   - Updated `discovery.py` to stop scanning additional paths on `myworkdayjobs.com` detection and never scrape generic headings from root `/`.
4. **`753ba10` & `0d1ef31` — Target CSV preservation**
   - Preserved explicit `source='csv'` target companies in `company` / `run_research` even when ATS job discovery returns `0` rows.
5. **`ee5921c` — Qwythos-9B post-processing isolation & `smtp_verify_mode=off` fix**
   - Reserved `hf.co/empero-ai/Qwythos-9B-Claude-Mythos-5-1M-GGUF:Q4_K_M` strictly for offline post-run ledger/JS analysis (`role="postprocess"`, `KONNEKT_LLM_POSTPROCESS_MODEL`), leaving live pipeline roles on small fast Qwen (`qwen3.5:4b` -> `qwen3.5:2b`) + Groq accelerator (`openai/gpt-oss-20b`).
   - Updated `e2e.py` (`smtp_enabled=(not dry_run) and (settings.smtp_verify_mode != "off")`) so `KONNEKT_SMTP_VERIFY_MODE=off` skips blocked outbound port-25 probes cleanly.

---

## Final D0g Stage Breakdown (`data/cache/d0g_run.log`, `ELAPSED_S=409.8`)

- **`discovery`**: `0 jobs` (`uniphore.com/careers/` detected unsupported Workday cleanly and stopped; `0` Cigna/404/homepage noise).
- **`job_intel`**: `0 jobs enriched, 0 domains scored`.
- **`research`**: `12 people, 0 emails across 1 companies` (`site-ledger` cached WordPress `/about` and `/our-team/` paths; Bing fallback + page walk).
- **`email`**: `60 candidates, 60 persisted` in `<1s` (`11:15:33` -> `11:15:33`).
- **`draft`**: `5 drafted, 5 persisted`:
  - `uniphore__umesh_sachdev.md` (`openai/gpt-oss-20b`, 2s)
  - `uniphore__frank_pettersen.md` (`openai/gpt-oss-20b`, 39s)
  - `uniphore__claire_darling.md` (`openai/gpt-oss-20b`, 22s)
  - `uniphore__stephane_berthier.md` (`openai/gpt-oss-20b`, 22s)
  - `uniphore__stephanie_garcia.md` (Groq hit HTTP 429 -> marked exhausted for today -> completed locally on `qwen3.5:4b` `/api/chat think:false` in 45s)
- **`review`**: `5 rows -> data/output/review_20261214_111805.csv` (all marked `unverified (score 0.10)` with `to_alternatives`).
- **`run_summary.json`**: `enrich: 22 llm_calls, 5 people, 60 tier_c`; `people: 9`.

---

## Outreach Execution Status (Separate Production DB `data/cache/konnekt.db`)
- **Total sent in `outreach`**: `56` (`20` Bengaluru on `2026-12-08` + `36` Bengaluru/Remote & non-Bengaluru curated `found_on_web=1` leads on `2026-12-14`, attaching `data/input/ojas_apratim_resume.pdf`, `0` SMTP failures).
- **Exclusions respected**: WITCH/outsourcing firms, vendor-RFP / non-recruiting `info@` dead-ends, test fixture `Jane Smith @ granica.ai`, and unverified `0.10 pattern_only` Uniphore guesses.

---

## Verification & Open Phase D Backlog
- **Lint & Tests (`ee5921c`)**: `ruff check src tests` passed; `pytest -q` passed (`637 passed, 10 warnings in 68.21s`).
- **Remaining non-blocking Phase D items** (documented in `docs/PHASE_D_BACKLOG.md`):
  - Workday JSON ATS adapter (`*.myworkdayjobs.com`).
  - `Budget.acquire()` holding SQLite open across `await sleep(...)` during concurrent board dorks.
  - `single_check` wide-web target domain filtering, `people_agent` nav-label denylist, `unstop` filter audit, and preferring `ddgs`/Bing before `lite.duckduckgo.com` when SearXNG is offline.
  - Person-specific job selection and tighter cross-project metric separation in draft subjects.
