from pathlib import Path

from konnekt.sources.instahyre import parse_instahyre

FIXTURE = Path(__file__).parent / "fixtures" / "boards" / "instahyre" / "response.json"


def test_instahyre_replay_extracts_jobs() -> None:
    jobs = list(parse_instahyre(FIXTURE.read_text(encoding="utf-8")))
    assert len(jobs) >= 1
    assert all(j.url.startswith("http") for j in jobs)
    assert all(j.title for j in jobs)
    assert all(j.company for j in jobs)
