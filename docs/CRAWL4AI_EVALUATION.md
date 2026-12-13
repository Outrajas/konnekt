# Evaluation & Integration Roadmap: Crawl4AI for Konnekt

## 1. Executive Summary

[Crawl4AI](https://github.com/unclecode/crawl4ai) is an open-source, asynchronous web crawling framework tailored for LLMs and AI agent workflows. This document evaluates how Crawl4AI can be integrated into `konnekt` to enhance web discovery, contact extraction, and agentic website navigation while upholding the system's local-first and zero-budget principles.

---

## 2. Core Capabilities Relevant to Konnekt

| Crawl4AI Capability | Konnekt Use Case | Current Konnekt Component |
| :--- | :--- | :--- |
| **LLM-Ready Markdown Output** | Clean, denoised markdown representation of career & about pages | `trafilatura` + custom BeautifulSoup extraction |
| **Multi-URL Async Crawling** | Batch traversal of company team / people directories | `stages/walk.py` & `stages/research.py` |
| **Stealth & Anti-Bot Mitigations** | Header randomization, canvas spoofing, user-data directory reuse | `web/tiers/browser.py` (Patchright/Playwright) |
| **Structured JSON Extraction** | Extracting job listings or team members without custom regex selectors | Custom parser per source (`sources/*.py`) |
| **Dynamic Content / JS Execution** | Handling client-side rendered Single Page Apps (React/Next.js job boards) | Tier 3 Headed Browser |

---

## 3. Potential Advantages for Konnekt

1. **Token Cost Reduction for LLM Stages**:
   - `konnekt` feeds scraped page snippets into LLMs during `people_agent.py` and `job_intel_llm.py`.
   - Crawl4AI provides semantic filtering and `fit_markdown`, stripping navigation bars, cookie banners, SVGs, and footers before context is fed to the model. This preserves the local model context window and prevents daily token cap exhaustion.

2. **Unified Extraction for Hard-to-Scrape Career Portals**:
   - Modern startup career pages often load job listings via GraphQL or internal JSON APIs embedded in dynamic DOM. Crawl4AI's `JsonCssExtractionStrategy` allows declarative extraction schemas without building one-off bespoke scrapers.

3. **Streamlined Tier 3 Browser Pipeline**:
   - Konnekt currently maintains bespoke lifecycle management for Playwright contexts and human-in-the-loop pauses in `web/tiers/browser.py`. Crawl4AI can wrap the browser transport while preserving persistent session folders and proxy egress.

---

## 4. Integration Constraints & Guidelines

To align with `konnekt`'s design rules (as outlined in `docs/SPEC.md` and `docs/DECISIONS.md`), any Crawl4AI integration must adhere to:

1. **Host Policy & Budget Router Priority**:
   - Every fetch must still pass through `DomainPolicy` and `BudgetTracker` (`web/budget.py`) to enforce daily request quotas, robots.txt compliance, and spacing intervals. Crawl4AI should not crawl autonomously outside configured budgets.
2. **Deterministic Offline Replay**:
   - Offline modes (`--replay` and test fixtures) must remain completely decoupled from network or browser runtimes.
3. **Optional Dependency**:
   - Crawl4AI should be packaged as an optional extra in `pyproject.toml` (e.g. `[project.optional-dependencies] crawl4ai = ["crawl4ai>=0.4"]`), keeping the core CLI lightweight.
4. **Human-in-the-Loop Challenge Policy**:
   - No automated CAPTCHA bypassing. If an anti-bot challenge is encountered, execution must pause for manual clearance or fail safe.

---

## 5. Recommended Implementation Plan

1. **Phase 1 (Scraper Adapter)**: Add an experimental adapter in `src/konnekt/sources/crawl4ai_adapter.py` for dynamic career page extraction.
2. **Phase 2 (Agentic Walk Upgrade)**: Integrate Crawl4AI's markdown converter into `src/konnekt/sources/people_agent.py` to condense candidate profile pages for LLM evaluation.
3. **Phase 3 (Benchmark & Verification)**: Run side-by-side latency, token count, and extraction accuracy tests against existing Trafilatura / Playwright implementations.
