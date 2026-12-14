# Phase D Backlog (Phase C Triage Defects)

Recorded during Phase C live India board triage (`docs/triage/*.log`, 2026-12-13). Kept separate from Phase A/B/C per Phase C guardrails.

| Defect | Evidence | Severity | Blocker for |
|---|---|---|---|
| `budget.py` `Budget.acquire()` holds SQLite connection open during `await self.sleep(...)`, causing `OperationalError` retries under concurrent dorks | `yc.log`, `instahyre.log`, `wellfound.log`, `unstop.log`, `hirist.log` Step 3 | **High** — slows/blocks multi-dork board triage | Phase D |
| `single_check` target selection chose `en.wikipedia.org` and `play.howstuffworks.com` as target "companies" from wide-web Bing dorks | `hn.log`, `wellfound.log`, `cutshort.log`, `hirist.log`, `foundit.log`, `serp-jobs.log` | **High** — pollutes discovery/walk | Phase D |
| `people_agent` extracted nav string `Mobile Menu` as a person candidate | `hn.log` Step 3 / Step 5 table | **Medium** — false-positive person rows | Phase D |
| SearXNG (`127.0.0.1:8888`) offline by default -> DDG `lite.duckduckgo.com` `202`/`403` challenges -> Bing fallback wins | All 9 `docs/triage/*.log` runs | **Medium** — latency & challenge noise | Phase D |
| `unstop` 141 raw jobs -> 0 profile matches — filter may be too strict or title/location extraction drops valid roles | `unstop.log` Step 1 (`0 jobs (filtered from 141)`) | **Medium** — false-negative risk | Phase D |
| `atlan.com` careers parser extracted benefits/nav headings (`Open positions`, `Offer and Decision`, `Equal Opportunity Employer`) as job titles | D0 run discovery (`atlan.com: 7 jobs`) | **Medium** — noisy careers discovery | Phase D |
| `sarvam.ai` person extractor saved page header `"Sarvam AI — Products Developers Resources Company"` as a person candidate | D0 run people (`sarvam.ai`: 1 person) | **Medium** — denylist nav words (`Products`, `Developers`, `Resources`, `Company`) and reject separators (`—`, `-`, `|`) in candidate names | Phase D |
| Workday ATS adapter — `uniphore` and many enterprise India companies host jobs on `*.myworkdayjobs.com` (currently skipped as unsupported) | D0b run (`uniphore.wd503.myworkdayjobs.com`) | **Medium** — requires JSON `/wday/cxs/{tenant}/{site}/jobs` adapter | Phase D |
| Groq `HTTP 400` on `Umesh Sachdev` / `Stephanie Garcia` draft prompts (`json_validate_failed` under `response_format` + reasoning `max_tokens` starvation) | D0b/D0c runs (`ed44590`) | **Resolved** (`ed44590`) — strips `response_format` on `json_validate_failed` & uncapped remote reasoning tokens | Done |
| Person-specific job selection — `Frank Pettersen` and `Umesh Sachdev` received the same subject line; best job is picked globally instead of matched per person | D0c review (`uniphore__frank_pettersen.md`, `uniphore__umesh_sachdev.md`) | **Low** — quality optimization for `draft_e2e.py` | Phase D |
| `draft_e2e` prompt metric isolation — subject generation occasionally blends `hm_ex` MPJPE metric into `Madtales.ai` (`_SYSTEM_PROMPT`) | Outreach batch (2026-12-14) | **Low** — tighten `_SYSTEM_PROMPT` rule: never combine metrics from two different projects | Phase D |
| `hirist` completed with `bot_flags=10`, `rate_blocks=8` and Step 3 retries (documented as `[live: 0 matches, fragile]` in `data/boards.md`) | `hirist.log` Step 6 report | **Low** — works via Tier 3 Chrome, but fragile | Phase D |

## Resolved During D0 Hardening (Post Commit 3/4)
- `5a6d8f2`: Skip HTTP 404 careers pages & `"Page not found"` headings; capture HTTP 400 body in `LLMClient`.
- `e41afac`: Per-role draft budget (`max_tokens=600`, `120s/90s` timeout ladder) + `MAX_PERSON_CONTEXT_CHARS=1500`; never mark remote exhausted on HTTP 400.
- `ed44590`: Retry Groq `json_validate_failed` without `response_format`, avoid starving remote reasoning models on `max_tokens`, route local `qwen3*` via Ollama `/api/chat` (`think: false`), and stop discovery on Workday without scraping `/` homepage headings.
- `753ba10` & `0d1ef31`: Keep explicit target CSV companies (`source='csv'`) in `company` / `run_research` even when job discovery returns 0 (e.g., unsupported Workday).
- `ee5921c`: Isolate `Qwythos-9B` strictly to offline post-processing (`role="postprocess"`, `KONNEKT_LLM_POSTPROCESS_MODEL`), run live drafting on fast local Qwen (`qwen3.5:4b` -> `qwen3.5:2b`), and skip blocked port-25 probes in `e2e.py` when `smtp_verify_mode="off"`.

## Outreach Spot-Check Audit (2026-12-14, 36 Sent Emails)
- **Generated & sent post-`ee5921c`**: All 36 emails sent on 2026-12-14 (`02:02–02:37 IST`) used the final short `75–120` word prompt via `openai/gpt-oss-20b` + `qwen3.5:4b` (`think: false`), attaching `data/input/ojas_apratim_resume.pdf`.
- **Safety checks verified in SQLite**: `found_on_web=1` for all `36/36`; `0` had `Email unverified` markers in the sent body; `0` Uniphore `0.10` pattern guesses were sent.
- **Content spot-check (5/5 pass)**: Inspected `Cerebras` (`raju.das@cerebras.net`), `RISA Labs` (`kj@risalabs.ai`), `Kuku FM` (`kanika.nagpal@kukufm.com`), `Quadeye` (`earlycareers@quadeye.com`), and `Bain & Company` (`vectorrecruiting@bain.com`). All 5 cite verified `profile.json` metrics (`Madtales.ai` 91%/600K/-70%, `hm_ex`, `CompiSMART`) and reference real hiring posts/roles (1 minor defect noted: `Quadeye` subject blended `hm_ex` MPJPE `27%` with `Madtales.ai`, logged above for future prompt hardening).

## Suggested Phase D Priorities
1. Close the SQLite connection before sleeping in `Budget.acquire()` (`src/konnekt/web/budget.py`) and reopen afterward.
2. Restrict `single_check` target selection (`_select_target`) away from encyclopedias/quiz/reference domains and prefer actual company domains or `companies.csv`.
3. Add a common UI nav-label filter (`Menu`, `Mobile Menu`, `Skip to content`, `Search`) to `people_agent` candidate extraction.
4. Inspect sample `unstop` payloads (141 -> 0) to see whether role/location filtering is over-dropping valid India intern roles.
5. Prefer `ddgs` / Bing before `lite.duckduckgo.com` when SearXNG is unreachable.
6. Implement Workday ATS adapter (`*.myworkdayjobs.com`) and tighten `_SYSTEM_PROMPT` against blending metrics across two projects in subjects.
