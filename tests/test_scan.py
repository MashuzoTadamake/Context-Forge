from __future__ import annotations

import subprocess
from pathlib import Path

from context_engine.scan import scan_repository


def test_scan_selects_roots_and_excludes_unapproved_files(tracked_sample_repo: Path) -> None:
    repo = tracked_sample_repo
    (repo / "docs/credentials.md").write_text("Sensitive credentials\n", encoding="utf-8")
    (repo / "docs/draft.md").write_text("# Untracked draft\n", encoding="utf-8")
    (repo / ".agent-context").mkdir()
    (repo / ".agent-context/context.md").write_text("# Generated\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "-f", "--", "docs/credentials.md", ".agent-context/context.md"],
        cwd=repo,
        check=True,
    )

    assert [record.path for record in scan_repository(repo)] == [
        Path("README.md"),
        Path("docs/idempotency.md"),
        Path("docs/retries.md"),
        Path("src/uploads/__init__.py"),
        Path("src/uploads/client.py"),
        Path("src/uploads/http.py"),
        Path("tests/test_uploads.py"),
    ]
    assert [record.path for record in scan_repository(repo, roots=(Path("docs"),))] == [
        Path("docs/idempotency.md"),
        Path("docs/retries.md"),
    ]
