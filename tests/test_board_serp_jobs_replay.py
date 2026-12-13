import asyncio
from pathlib import Path
from types import SimpleNamespace

from konnekt.config import Settings
from konnekt.sources.search_jobs import fetch_serp_jobs

FIXTURE = Path(__file__).parent / "fixtures" / "boards" / "serp-jobs" / "linkedin_guest.html"


def test_serp_jobs_replay_extracts_jobs(monkeypatch) -> None:
    html = FIXTURE.read_text(encoding="utf-8")

    class FakeFetcher:
        settings = Settings(_env_file=None)

        async def fetch(self, url: str, **_kwargs):
            return SimpleNamespace(html=html)

    class EmptySearchProvider:
        async def search(self, query: str):
            return []

    monkeypatch.setattr(
        "konnekt.sources.search_jobs.build_search_provider",
        lambda *_args, **_kwargs: ("mock", EmptySearchProvider()),
    )
    profile = SimpleNamespace(target_titles=["ai/ml intern"], locations=["Bengaluru"])
    jobs = list(asyncio.run(fetch_serp_jobs(profile, fetcher=FakeFetcher())))
    assert len(jobs) >= 1
    assert all(j.url.startswith("http") for j in jobs)
    assert all(j.title for j in jobs)
    assert all(j.source == "linkedin-guest" for j in jobs)
