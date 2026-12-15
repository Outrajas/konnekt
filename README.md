# konnekt

Self-hosted email enrichment pipeline for job-search outreach.

Validated end-to-end (see [docs/D0_REPORT.md](docs/D0_REPORT.md) and [docs/RESULTS.md](docs/RESULTS.md)) — 346 jobs across 222 companies, 159 people, 82 grounded drafts, and 79 tracked outreach sends.

## Quickstart (Windows PowerShell)

The operator uses `.\.venv`; the agent uses `.\.venv-agent`. The agent environment is a workspace copy configured for the Codex Python runtime.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev]"
Copy-Item .env.example .env
konnekt doctor
```

## Offline demo

The committed demo inputs are fictional and use the reserved `.invalid` domain.
Run the end-to-end replay without network, SMTP, or LLM calls:

```powershell
konnekt enrich tests/fixtures/sample_contacts.csv --replay data/fixtures/sample --force
konnekt report --since 30
konnekt people --company Acme --domain acme.invalid --replay data/fixtures/people/sample
```

`konnekt verify` and live `konnekt enrich` require a real
`KONNEKT_SMTP_MAIL_FROM` only when `KONNEKT_SMTP_VERIFY_MODE=domain`. Live
discovery, people search, walk, and enrichment also require the operator's
`data/input/companies.csv` and an ingested resume profile. Preview network work
with each command's `--dry-run` option. All web requests go through the policy
router; no command sends email.

To seed a candidate company file from the approved public hiring sources, review
the request plan with `konnekt seed-companies --dry-run`, then run
`konnekt seed-companies`. At least 8 companies must pass the official-domain,
DNS, homepage, hiring-signal, role, and deduplication checks.
`konnekt run-daily --seed` can seed first when the companies file is missing
or empty. See [docs/LIVE_RUN.md](docs/LIVE_RUN.md) for the operator's full
PowerShell sequence and host-stop behavior.

`konnekt export-run-summary` writes only aggregate counts to
`data/output/run_summary.json`; it excludes names, emails, URLs, and page text.

For optional live people search, configure `KONNEKT_SEARXNG_BASE_URL` to use
local SearxNG; otherwise the logged-out DuckDuckGo adapter parses search
snippets through the policy router. Search result URLs are never fetched.

The tier benchmark uses `data/input/benchmark_domains.txt` (falling back to
`data/input/benchmark_domains.template.txt` with a notice if absent; copy with
`Copy-Item data/input/benchmark_domains.template.txt data/input/benchmark_domains.txt`):

```powershell
python scripts/benchmark_tiers.py --domains data/input/benchmark_domains.txt --dry-run
```

The live benchmark has not been run.
