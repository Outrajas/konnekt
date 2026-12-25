import ast
import json
from pathlib import Path
from typing import Any


def _load_nb_cells() -> list[str]:
    nb = json.loads(Path("kaggle/qwythos_kaggle_worker.ipynb").read_text(encoding="utf-8"))
    return ["".join(c["source"]) for c in nb["cells"] if c.get("cell_type") == "code"]


def test_kaggle_worker_cells_valid_python_and_dual_gpu_configured(tmp_path: Path) -> None:
    import subprocess
    import sys

    cells = _load_nb_cells()
    assert len(cells) == 3
    for i, src in enumerate(cells):
        ast.parse(src)
        cell_file = tmp_path / f"cell_{i}.py"
        cell_file.write_text(src, encoding="utf-8")
        # Catch undefined names (F821) across every notebook code cell
        res = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--select", "F821", str(cell_file)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"Cell {i} has undefined names:\n{res.stdout}\n{res.stderr}"
    assert "CUDA_VISIBLE_DEVICES" in cells[0]
    assert "11435" in cells[0]
    assert "from pathlib import Path" in cells[0]
    assert "ThreadPoolExecutor" in cells[1]
    assert "os.replace(tmp_zip, OUT_ZIP)" in cells[1]
    assert "MAX_WALL_SECONDS" in cells[1]
    assert "SAVE_EVERY_CHUNKS" in cells[1]
    assert "_seed_prior_checkpoints" in cells[1]


def test_kaggle_worker_coerces_malformed_llm_json_and_runs_dual_workers(
    tmp_path: Path, monkeypatch
) -> None:
    cells = _load_nb_cells()
    cell2 = cells[1]
    # Split out corpus-loading lines cleanly so schemas + helpers load without /kaggle/input.
    pre_corpus, rest = cell2.split("corpus_path = find_input_jsonl()", 1)
    post_load = rest.split("def strip_json(", 1)[1]
    helpers_and_schemas = (
        pre_corpus
        + "\ndef strip_json("
        + post_load.split("chunks, cur, cur_chars", 1)[0]
    )
    ns: dict[str, Any] = {}
    exec(helpers_and_schemas, ns)

    DeepChunkFindings = ns["DeepChunkFindings"]
    DeepPageFinding = ns["DeepPageFinding"]
    strip_json = ns["strip_json"]

    # Coerce string heuristics, dict people, None strings, string idx, wrapped list
    raw = strip_json(
        'Here is JSON:\n```json\n'
        '[{"idx": "1", "people": [{"name": "Alice", "role": "CTO"}], '
        '"emails": "alice@acme.ai", "processed_summary": null, '
        '"search_heuristics": "dork github\\nsite:acme.ai", '
        '"notes": ["a", "b"]}]\n```'
    )
    parsed = DeepChunkFindings.model_validate_json(raw)
    assert len(parsed.items) == 1
    assert parsed.items[0].idx == 1
    assert parsed.items[0].people == ["Alice - CTO"]
    assert parsed.items[0].emails == ["alice@acme.ai"]
    assert parsed.items[0].processed_summary == ""
    assert parsed.items[0].search_heuristics == ["dork github", "site:acme.ai"]
    assert parsed.items[0].notes == "a; b"

    page_obj = DeepPageFinding.model_validate(
        {"people": None, "emails": ["bob@acme.ai"], "site_intel": {"arch": "nextjs"}}
    )
    assert page_obj.people == []
    assert page_obj.site_intel == "arch: nextjs"

    # End-to-end mock dual-worker run with 20 synthetic pages -> atomic zip + jsonl
    corpus_dir = tmp_path / "kaggle" / "input" / "ds"
    corpus_dir.mkdir(parents=True)
    corpus_file = corpus_dir / "unseen_pages.jsonl"
    with corpus_file.open("w", encoding="utf-8") as fh:
        for i in range(20):
            fh.write(
                json.dumps(
                    {
                        "host": f"co{i}.ai",
                        "url": f"https://co{i}.ai/about",
                        "text": f"Company {i} AI Platform. Contact hr@co{i}.ai.",
                    }
                )
                + "\n"
            )

    work_dir = tmp_path / "working"
    work_dir.mkdir()
    tail_code = cell2.replace("Path('/kaggle/working')", f"Path(r'{work_dir}')")
    tail_code = tail_code.replace("Path('/kaggle/input')", f"Path(r'{corpus_dir.parent}')")

    used_urls: list[str] = []

    def fake_discover():
        return [
            "http://127.0.0.1:11434/api/chat",
            "http://127.0.0.1:11435/api/chat",
        ]

    class FakeResp:
        status_code = 200

        def __init__(self, content: str):
            self._content = content

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"message": {"content": self._content}}

    def fake_post(url: str, json: dict[str, Any], timeout: int = 300):  # noqa: A002
        used_urls.append(url)
        user_msg = json["messages"][1]["content"]
        items_out = []
        for idx in range(1, 9):
            if f"=== PAGE {idx} ===" in user_msg:
                items_out.append(
                    {
                        "idx": idx,
                        "people": ["Jane Doe - CTO"],
                        "emails": ["jane@co.ai"],
                        "processed_summary": "AI company",
                    }
                )
        import json as _json

        return FakeResp(_json.dumps({"items": items_out}))

    run_ns: dict[str, Any] = {}
    # Patch _discover_endpoints right after definition and requests.post before execution
    patched = tail_code.replace(
        "ENDPOINTS = _discover_endpoints()",
        "ENDPOINTS = ['http://127.0.0.1:11434/api/chat', 'http://127.0.0.1:11435/api/chat']",
    )
    import requests as _real_requests

    monkeypatch.setattr(_real_requests, "post", fake_post)
    exec(patched, run_ns)

    out_zip = work_dir / "qwythos_intel_output.zip"
    out_jsonl = work_dir / "postprocess_deep_findings.jsonl"
    assert out_zip.is_file()
    assert out_jsonl.is_file()
    lines = out_jsonl.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 20
    assert set(used_urls) == {
        "http://127.0.0.1:11434/api/chat",
        "http://127.0.0.1:11435/api/chat",
    }
