import re
from pathlib import Path


def test_production_source_has_no_email_sending_path() -> None:
    patterns = (
        re.compile(r"\bsendmail\s*\(", re.IGNORECASE),
        re.compile(r"\bsend_message\s*\(", re.IGNORECASE),
        re.compile(r"gmail\.users\.messages\.send", re.IGNORECASE),
        re.compile(r"\bDATA\b"),
    )
    violations = []
    for path in Path("src/konnekt").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        for line_number, line in enumerate(source.splitlines(), start=1):
            code = line.split("#", maxsplit=1)[0]
            if any(pattern.search(code) for pattern in patterns):
                violations.append(f"{path}:{line_number}: {line.strip()}")

    assert not violations, "Production email-sending path detected:\n" + "\n".join(violations)


def test_automated_pipeline_never_imports_manual_sender() -> None:
    for path in Path("src/konnekt").rglob("*.py"):
        if path.name in {"send_manual.py", "cli.py"}:
            continue
        source = path.read_text(encoding="utf-8")
        assert "send_manual" not in source, f"Automated module {path} must not import send_manual"
        assert "aiosmtplib.send" not in source, f"Automated module {path} must not send mail"
