from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from context_engine.objectgraph import build_objectgraph
from context_engine.resolve import estimate_tokens
from context_engine.scan import scan_repository
from context_engine.workspace import (
    build_manifest,
    compare_manifests,
    plan_workspace,
    render_context,
    write_workspace,
)


def test_context_stays_within_default_token_budget(tracked_sample_repo: Path) -> None:
    repo = tracked_sample_repo
    conventions = [f"Convention {number}: Use the documented project workflow." for number in range(50)]
    assert estimate_tokens("\n".join(conventions)) > 500

    context = render_context(repo, scan_repository(repo), conventions=conventions)

    assert context.startswith("# Sample upload client\n")
    assert "search_context" in context
    assert conventions[0] in context
    assert estimate_tokens(context) <= 500


def test_folder_plan_suggests_moves_without_changing_sources(tracked_sample_repo: Path) -> None:
    repo = tracked_sample_repo
    (repo / "retry_rules.md").write_text(
        "# Retry rules\n\nSee the [retry policy](docs/retries.md).\n", encoding="utf-8"
    )
    (repo / "test_extra.py").write_text("from uploads.client import upload\n", encoding="utf-8")
    subprocess.run(["git", "add", "--", "retry_rules.md", "test_extra.py"], cwd=repo, check=True)
    files = scan_repository(repo)

    plan = plan_workspace(files)

    assert "`retry_rules.md` → `docs/retry_rules.md`" in plan
    assert "`test_extra.py` → `tests/test_extra.py`" in plan
    assert "Markdown link `docs/retries.md` in `retry_rules.md`" in plan
    assert "Python import `uploads.client` in `test_extra.py`" in plan
    assert not (repo / "docs/retry_rules.md").exists()
    assert not (repo / "tests/test_extra.py").exists()
    assert scan_repository(repo) == files


def test_manifest_detects_added_modified_and_deleted_files(tracked_sample_repo: Path) -> None:
    repo = tracked_sample_repo
    previous = build_manifest(scan_repository(repo))
    with (repo / "README.md").open("a", encoding="utf-8") as readme:
        readme.write("\nA new README paragraph.\n")
    (repo / "docs/guide.md").write_text("# New guide\n", encoding="utf-8")
    (repo / "docs/idempotency.md").unlink()
    subprocess.run(["git", "add", "--", "docs/guide.md"], cwd=repo, check=True)

    changes = compare_manifests(previous, build_manifest(scan_repository(repo)))

    assert changes.added == ("docs/guide.md",)
    assert changes.modified == ("README.md",)
    assert changes.deleted == ("docs/idempotency.md",)
    assert "src/uploads/client.py" in changes.unchanged
    assert changes.context_needs_regeneration


def test_workspace_does_not_replace_unchanged_artifacts(tracked_sample_repo: Path) -> None:
    repo = tracked_sample_repo
    files = scan_repository(repo)
    graph = build_objectgraph(files, repo_root=repo)
    workspace = write_workspace(repo, files, graph)
    artifacts = sorted(workspace.iterdir())
    assert {path.name for path in artifacts} == {
        "context.md", "folder-plan.md", "workspace.og", "manifest.json",
    }
    assert (workspace / "workspace.og").read_bytes() == graph.encode("utf-8")
    before = [path.stat() for path in artifacts]

    assert write_workspace(repo, files, graph) == workspace

    after = [path.stat() for path in artifacts]
    assert [(info.st_ino, info.st_mtime_ns) for info in after] == [
        (info.st_ino, info.st_mtime_ns) for info in before
    ]


def test_workspace_protects_user_authored_files(tracked_sample_repo: Path) -> None:
    repo = tracked_sample_repo
    files = scan_repository(repo)
    graph = build_objectgraph(files, repo_root=repo)
    unowned = repo / "notes"
    unowned.mkdir()
    user_context = unowned / "context.md"
    user_context.write_text("My context\n", encoding="utf-8")

    with pytest.raises(FileExistsError, match="no recognized manifest"):
        write_workspace(repo, files, graph, output_dir=unowned)

    assert list(unowned.iterdir()) == [user_context]
    assert user_context.read_text(encoding="utf-8") == "My context\n"

    workspace = write_workspace(repo, files, graph)
    edited_context = workspace / "context.md"
    edited_context.write_text("My edits to the generated context\n", encoding="utf-8")
    with pytest.raises(FileExistsError, match="modified since it was generated"):
        write_workspace(repo, files, graph)
    assert edited_context.read_text(encoding="utf-8") == "My edits to the generated context\n"
