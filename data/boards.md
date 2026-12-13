# konnekt — target board sources

All 19 keys below are wired in `cli.py`'s `_board_dispatch()` (`konnekt test-run --boards <slug>` or `konnekt run-all --board <slug>`). Status reflects live Phase C triage (see `docs/triage/*.log` and `docs/PHASE_D_BACKLOG.md`).

## All Dispatched Boards (`_board_dispatch`)

| Slug | Board | Region / Focus | Status | Tier Observed | Notes | Verified |
|---|---|---|---|---|---|---|
| `instahyre` | Instahyre | India tech/ML | `[live]` | 1 (JSON API) | 13 India jobs (36 raw); cached API | 2026-12-13 |
| `wellfound` | Wellfound (Apollo cache) | India + startup ML/SWE | `[live]` | 1 (HTML) | 13 India jobs (19 raw); completed despite Step 3 search rate blocks | 2026-12-13 |
| `foundit` | Foundit | India | `[live]` | 3 + 1 (SERP fallback) | 14 India jobs via SERP fallback; `/search/*` challenge -> `/srp/results` Vue card fallback added in `foundit.py` | 2026-12-13 |
| `serp-jobs` | Wide-web SERP job dorks | India/Bengaluru | `[live]` | 1 (LinkedIn guest + Bing SERP) | 23 India jobs (`glassdoor.co.in`, `naukri.com`, `in.indeed.com`, `wellfound.com/jobs`) | 2026-12-13 |
| `hn` | Hacker News "Who is hiring" | Global + Remote | `[live: 0 matches]` | 1 (Algolia) | Algolia API works; 3 raw -> 0 after profile filter | 2026-12-13 |
| `yc` | Y Combinator Work at a Startup | Global + Remote/India | `[live: 0 matches]` | 1 (Algolia POST + cached HTML) | 20 raw -> 0 after profile filter | 2026-12-13 |
| `unstop` | Unstop | India entry-level | `[live: 0 matches]` | 1 (JSON API) | 141 raw -> 0 after profile filter; investigate filter/title match (Phase D) | 2026-12-13 |
| `cutshort` | CutShort | India startups | `[live: 0 matches]` | 3 (headed Chrome) | 9 raw -> 0 after profile filter | 2026-12-13 |
| `hirist` | Hirist | India tech | `[live: 0 matches, fragile]` | 3 (headed Chrome) | 20 raw -> 0; completed (`bot_flags=10`, `rate_blocks=8` in Step 3) | 2026-12-13 |
| `linkedin` | LinkedIn | Global + India | `[blocked: policy]` | — | Not triaged directly; logged-out guest API path covered by `serp-jobs` | — |
| `indeed` | Indeed | India + Global | `[blocked: policy]` | — | Not triaged — aggressive anti-bot / Cloudflare; 8-20s delay, 120/day | — |
| `glassdoor` | Glassdoor | India + Global | `[blocked: policy]` | — | Not triaged — Cloudflare/challenge heavy; 10-25s delay, 80/day | — |
| `naukri` | Naukri | India high-volume | `[blocked: policy]` | — | Not triaged — needs signed-in `data/browser-profile/` / Akamai warming | — |
| `startup.jobs` | startup.jobs | Global startups | `[deferred: EU/US, 0 India matches]` | — | Global/US focus | — |
| `remotive` | Remotive | Remote global | `[deferred: EU/US, 0 India matches]` | — | Clean JSON; mostly US/EU remote | — |
| `remoteok` | RemoteOK | Remote global | `[deferred: EU/US, 0 India matches]` | — | JSON array; 0 India matches | — |
| `himalayas` | Himalayas | Remote global | `[deferred: EU/US, 0 India matches]` | — | Cursor JSON; 0 India matches | — |
| `weworkremotely` | We Work Remotely | Remote global | `[deferred: EU/US, 0 India matches]` | — | RSS feed; 0 India matches | — |
| `wtj` | Welcome to the Jungle | EU/US/Remote | `[deferred: EU/US, 0 India matches]` | — | Apollo state; EU-heavy | — |

## Roadmapped Aggregators (Not Wired)
- `[deferred]` Simplify (requires paid/gated API key)
