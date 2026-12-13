from pathlib import Path

from konnekt.sources.wellfound import parse_wellfound

FIXTURE = Path(__file__).parent / "fixtures" / "boards" / "wellfound" / "response.html"


def test_wellfound_replay_extracts_jobs() -> None:
    jobs = list(parse_wellfound(FIXTURE.read_text(encoding="utf-8")))
    assert len(jobs) >= 1
    assert all(j.url.startswith("http") for j in jobs)
    assert all(j.title for j in jobs)
    assert all(j.company for j in jobs)
