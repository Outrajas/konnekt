# konnekt — target board sources

All 19 keys below are wired in `cli.py`'s `_board_dispatch()` (`konnekt test-run --boards <slug>` or `konnekt run-all --board <slug>`). Status reflects wiring + live practical availability (run Phase C live triage to verify current India yield per board).

## All Dispatched Boards (`_board_dispatch`)

| Slug | Board | Region / Focus | Status | Notes |
|---|---|---|---|---|
| `wellfound` | Wellfound (Apollo cache) | India + startup ML/SWE | `[wired: Tier 1]` | Live Apollo JSON; rate-limited on heavy runs |
| `instahyre` | Instahyre | India tech/ML | `[wired: Tier 1]` | Structured API JSON; primary India source |
| `hn` | Hacker News "Who is hiring" | Global + Remote | `[wired: Tier 1]` | Algolia/Firebase JSON; public comments |
| `yc` | Y Combinator Work at a Startup | Global + Remote/India | `[wired: Tier 1]` | Algolia index (`45bwzj1sbz-dsn.algolia.net`) |
| `cutshort` | CutShort | India startups | `[wired: Tier 3]` | Escalates to headed Chrome |
| `hirist` | Hirist | India tech | `[wired: Tier 3]` | Anti-bot challenges on un-warmed HTTP |
| `foundit` | Foundit | India | `[wired: Tier 3]` | Requires Tier 3 browser on challenge pages |
| `naukri` | Naukri | India high-volume | `[wired: Tier 3]` | Needs signed-in `data/browser-profile/` / Akamai warming |
| `unstop` | Unstop | India entry-level | `[wired: Tier 1]` | Public JSON search API |
| `remotive` | Remotive | Remote global | `[wired: Tier 1]` | Clean JSON; mostly US/EU remote |
| `remoteok` | RemoteOK | Remote global | `[wired: Tier 1]` | JSON array; low India/Bengaluru yield |
| `himalayas` | Himalayas | Remote global | `[wired: Tier 1]` | Cursor JSON; low India yield |
| `weworkremotely` | We Work Remotely | Remote global | `[wired: Tier 1]` | RSS feed; low India yield |
| `wtj` | Welcome to the Jungle | EU/US/Remote | `[wired: Tier 3]` | Apollo state; EU-heavy |
| `startup.jobs` | startup.jobs | Global startups | `[wired: Tier 3]` | HTML/JS; mostly US/global |
| `serp-jobs` | Wide-web SERP job dorks | India/Bengaluru | `[wired: waterfall]` | SearXNG / DDG / `ddgs` / Bing / Mojeek |
| `linkedin` | LinkedIn | Global + India | `[wired: Tier 3]` | Needs signed-in `data/browser-profile/`; 8-25s delay, 120/day |
| `indeed` | Indeed | India + Global | `[wired: Tier 3]` | Aggressive bot checks; 8-20s delay, 120/day |
| `glassdoor` | Glassdoor | India + Global | `[wired: Tier 3]` | Cloudflare/challenge heavy; 10-25s delay, 80/day |

## Roadmapped Aggregators (Not Wired)
- `[deferred]` Simplify (requires paid/gated API key)
