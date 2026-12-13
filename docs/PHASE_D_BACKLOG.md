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
| Groq `HTTP 400` on `Umesh Sachdev` / `Stephanie Garcia` draft prompts | D0b run (`3/5 drafted, 2 HTTP 400`) | **Low** — remote-only symptom; local Ollama is primary path | Phase D |
| Person-specific job selection — `Frank Pettersen` and `Umesh Sachdev` received the same subject line; best job is picked globally instead of matched per person | D0c review (`uniphore__frank_pettersen.md`, `uniphore__umesh_sachdev.md`) | **Low** — quality optimization for `draft_e2e.py` | Phase D |
| `hirist` completed with `bot_flags=10`, `rate_blocks=8` and Step 3 retries (documented as `[live: 0 matches, fragile]` in `data/boards.md`) | `hirist.log` Step 6 report | **Low** — works via Tier 3 Chrome, but fragile | Phase D |

## Suggested Phase D Priorities
1. Close the SQLite connection before sleeping in `Budget.acquire()` (`src/konnekt/web/budget.py`) and reopen afterward.
2. Restrict `single_check` target selection (`_select_target`) away from encyclopedias/quiz/reference domains and prefer actual company domains or `companies.csv`.
3. Add a common UI nav-label filter (`Menu`, `Mobile Menu`, `Skip to content`, `Search`) to `people_agent` candidate extraction.
4. Inspect sample `unstop` payloads (141 -> 0) to see whether role/location filtering is over-dropping valid India intern roles.
5. Prefer `ddgs` / Bing before `lite.duckduckgo.com` when SearXNG is unreachable.
