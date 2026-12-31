from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from context_engine.models import GraphNode
from context_engine.resolve import estimate_tokens, read_context, search_context

SAMPLE_REPO = Path(__file__).parent / "fixtures" / "sample_repo"


def file_hash(repo: Path, rel: str) -> str:
    return hashlib.sha256((repo / rel).read_bytes()).hexdigest()


def make_node(
    repo: Path,
    node_id: str,
    rel: str,
    title: str,
    start: int,
    end: int,
    *,
    required: tuple[str, ...] = (),
    related: tuple[str, ...] = (),
    preview: str = "",
    source_hash: str | None = None,
) -> GraphNode:
    return GraphNode(
        id=node_id,
        kind="python" if rel.endswith(".py") else "markdown",
        path=Path(rel),
        title=title,
        start_line=start,
        end_line=end,
        source_hash=file_hash(repo, rel) if source_hash is None else source_hash,
        required_ids=required,
        related_paths=tuple(Path(item) for item in related),
        preview=preview,
    )


@pytest.fixture
def nodes() -> list[GraphNode]:
    return [
        make_node(
            SAMPLE_REPO,
            "docs/retries.md#upload-retry-policy",
            "docs/retries.md",
            "Upload retry policy",
            1,
            3,
            related=("docs/idempotency.md",),
            preview="Use at most three attempts, including the initial upload.",
        ),
        make_node(
            SAMPLE_REPO,
            "docs/retries.md#retryable-responses",
            "docs/retries.md",
            "Retryable responses",
            5,
            7,
            required=(
                "docs/retries.md#upload-retry-policy",
                "docs/idempotency.md#idempotency-key",
            ),
            preview="Retry only HTTP 429, 502, 503, and 504.",
        ),
        make_node(
            SAMPLE_REPO,
            "docs/idempotency.md#idempotency-key",
            "docs/idempotency.md",
            "Idempotency key",
            3,
            6,
            preview="Reuse the same key for every attempt.",
        ),
        make_node(
            SAMPLE_REPO,
            "src/uploads/client.py",
            "src/uploads/client.py",
            "Upload client",
            1,
            7,
            related=("src/uploads/http.py",),
            preview="from .http import Transport, post",
        ),
        make_node(
            SAMPLE_REPO,
            "src/uploads/http.py",
            "src/uploads/http.py",
            "HTTP helper",
            1,
            7,
            preview="def post(body: bytes, send: Transport, *, idempotency_key: str | None) -> int:",
        ),
    ]


def test_search_ranks_relevant_nodes_without_reading_sources(nodes):
    hits = search_context(nodes, "retryable responses", limit=3)
    assert hits
    assert hits[0]["id"] == "docs/retries.md#retryable-responses"
    assert set(hits[0]) == {"id", "path", "title", "preview", "estimated_tokens"}
    assert hits[0]["path"] == "docs/retries.md"

    broken = GraphNode(
        id="docs/missing.md#rule",
        kind="markdown",
        path=Path("docs/missing.md"),
        title="Missing rule",
        start_line=1,
        end_line=2,
        source_hash="0" * 64,
        preview="critical retry rule",
    )
    assert [hit["id"] for hit in search_context([broken], "critical retry rule")] == [
        "docs/missing.md#rule"
    ]


def test_search_is_deterministic_and_handles_blank_or_unmatched_queries(nodes):
    assert search_context(nodes, "   ") == []
    assert search_context(nodes, "kubernetes helm chart") == []
    first = [hit["id"] for hit in search_context(nodes, "upload", limit=2)]
    second = [hit["id"] for hit in search_context(nodes, "upload", limit=2)]
    assert first == second
    assert len(first) <= 2


def test_read_orders_prerequisites_first_and_cross_file(nodes):
    result = read_context(
        SAMPLE_REPO,
        nodes,
        ["docs/retries.md#retryable-responses"],
        budget=1500,
    )
    assert [excerpt["id"] for excerpt in result["excerpts"]] == [
        "docs/retries.md#upload-retry-policy",
        "docs/idempotency.md#idempotency-key",
        "docs/retries.md#retryable-responses",
    ]
    assert result["incomplete"] is False
    assert result["omissions"] == []
    assert "three attempts" in result["excerpts"][0]["text"]
    assert "reuse that same key" in result["excerpts"][1]["text"]
    assert "429" in result["excerpts"][2]["text"]
    assert result["excerpts"][0]["related_paths"] == ["docs/idempotency.md"]
    assert result["excerpts"][2]["required_ids"] == [
        "docs/retries.md#upload-retry-policy",
        "docs/idempotency.md#idempotency-key",
    ]


def test_read_honors_parent_prerequisite_before_child(nodes):
    result = read_context(
        SAMPLE_REPO,
        nodes,
        ["docs/retries.md#upload-retry-policy"],
        budget=500,
    )
    assert [item["id"] for item in result["excerpts"]] == [
        "docs/retries.md#upload-retry-policy"
    ]
    assert result["excerpts"][0]["text"].startswith("# Upload retry policy")


def test_depth_limit_omits_deeper_prerequisite(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.md").write_text("alpha\nbeta\ngamma\ndelta\n", encoding="utf-8")
    chain = [
        make_node(repo, "n1", "a.md", "one", 1, 1, required=("n2",)),
        make_node(repo, "n2", "a.md", "two", 2, 2, required=("n3",)),
        make_node(repo, "n3", "a.md", "three", 3, 3, required=("n4",)),
        make_node(repo, "n4", "a.md", "four", 4, 4),
    ]
    result = read_context(repo, chain, ["n1"], budget=500)
    assert [item["id"] for item in result["excerpts"]] == ["n3", "n2", "n1"]
    assert result["omissions"] == [
        {"id": "n4", "path": "a.md", "reason": "depth_limit"}
    ]
    assert result["incomplete"] is True


def test_cycle_is_bounded(nodes):
    a = make_node(
        SAMPLE_REPO, "a", "docs/retries.md", "A", 1, 1, required=("b",)
    )
    b = make_node(
        SAMPLE_REPO, "b", "docs/retries.md", "B", 3, 3, required=("a",)
    )
    result = read_context(SAMPLE_REPO, [a, b], ["a"], budget=500)
    assert [item["id"] for item in result["excerpts"]] == ["b", "a"]
    assert result["incomplete"] is False


def test_missing_prerequisite_is_reported(nodes):
    root = make_node(
        SAMPLE_REPO,
        "root",
        "docs/retries.md",
        "Root",
        1,
        3,
        required=("ghost",),
    )
    result = read_context(SAMPLE_REPO, [root, *nodes], ["root"], budget=500)
    assert [item["id"] for item in result["excerpts"]] == ["root"]
    assert {"id": "ghost", "path": None, "reason": "missing_prerequisite"} in result["omissions"]
    assert result["incomplete"] is True


def test_budget_omits_prerequisites_and_requested_content(nodes):
    root = make_node(
        SAMPLE_REPO,
        "root",
        "src/uploads/client.py",
        "Root",
        1,
        7,
        required=("docs/retries.md#upload-retry-policy",),
    )
    result = read_context(SAMPLE_REPO, [*nodes, root], ["root"], budget=10)
    assert result["excerpts"] == []
    reasons = {(item["id"], item["reason"]) for item in result["omissions"]}
    assert ("docs/retries.md#upload-retry-policy", "budget") in reasons
    assert ("root", "budget") in reasons
    assert result["incomplete"] is True
    assert result["estimated_tokens"] == 0


def test_budget_truncates_requested_excerpt_and_tracks_estimate(nodes):
    result = read_context(
        SAMPLE_REPO, nodes, ["src/uploads/client.py"], budget=25
    )
    assert len(result["excerpts"]) == 1
    excerpt = result["excerpts"][0]
    assert excerpt["text"].endswith("…")
    assert result["estimated_tokens"] <= 25
    assert result["estimated_tokens"] == estimate_tokens(excerpt["text"])
    assert {"id": "src/uploads/client.py", "path": "src/uploads/client.py", "reason": "budget_truncated"} in result["omissions"]
    assert result["incomplete"] is True


def test_stale_source_hash_is_omitted(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(SAMPLE_REPO, repo)
    stale = make_node(
        repo,
        "stale",
        "docs/retries.md",
        "Stale",
        1,
        3,
        preview="old content",
    )
    retry = repo / "docs" / "retries.md"
    retry.write_text(retry.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8")
    result = read_context(repo, [stale], ["stale"], budget=500)
    assert result["excerpts"] == []
    assert result["omissions"] == [
        {"id": "stale", "path": "docs/retries.md", "reason": "source_changed"}
    ]
    assert result["incomplete"] is True


def test_missing_source_and_out_of_range_lines_are_omitted(nodes):
    missing = make_node(
        SAMPLE_REPO,
        "missing",
        "docs/retries.md",
        "Missing",
        1,
        3,
        source_hash="a" * 64,
    )
    out_of_range = make_node(
        SAMPLE_REPO,
        "range",
        "docs/retries.md",
        "Range",
        900,
        999,
        source_hash=file_hash(SAMPLE_REPO, "docs/retries.md"),
    )
    result = read_context(
        SAMPLE_REPO, [missing, out_of_range], ["missing", "range"], budget=500
    )
    reasons = {item["reason"] for item in result["omissions"]}
    assert "source_changed" in reasons
    assert "line_range_out_of_bounds" in reasons
    assert result["excerpts"] == []

    absent = GraphNode(
        id="absent",
        kind="markdown",
        path=Path("docs/absent.md"),
        title="Absent",
        start_line=1,
        end_line=1,
        source_hash="b" * 64,
    )
    absent_result = read_context(SAMPLE_REPO, [absent], ["absent"], budget=500)
    assert absent_result["omissions"] == [
        {"id": "absent", "path": "docs/absent.md", "reason": "source_missing"}
    ]


@pytest.mark.parametrize(
    "rel",
    [
        "/etc/passwd",
        "../outside.md",
        ".env",
        "docs/secret.pem",
        ".git/config",
        "docs/script.pyc",
    ],
)
def test_unsafe_paths_are_omitted(rel, tmp_path):
    node = GraphNode(
        id="unsafe",
        kind="markdown",
        path=Path(rel),
        title="Unsafe",
        start_line=1,
        end_line=1,
        source_hash="c" * 64,
    )
    result = read_context(tmp_path, [node], ["unsafe"], budget=500)
    assert result["excerpts"] == []
    assert result["omissions"][0]["reason"] == "path_blocked"
    assert result["incomplete"] is True


def test_symlink_escape_is_blocked(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("secret outside repo\n", encoding="utf-8")
    link = repo / "link.md"
    link.symlink_to(outside)
    node = GraphNode(
        id="link",
        kind="markdown",
        path=Path("link.md"),
        title="Link",
        start_line=1,
        end_line=1,
        source_hash=hashlib.sha256(outside.read_bytes()).hexdigest(),
    )
    result = read_context(repo, [node], ["link"], budget=500)
    assert result["excerpts"] == []
    assert result["omissions"][0]["reason"] == "path_blocked"


def test_symlink_into_blocked_target_is_refused(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    secret = repo / ".git" / "config"
    secret.write_text("[core]\n", encoding="utf-8")
    link = repo / "docs.md"
    link.symlink_to(secret)
    node = GraphNode(
        id="link-blocked",
        kind="markdown",
        path=Path("docs.md"),
        title="Blocked target",
        start_line=1,
        end_line=1,
        source_hash=hashlib.sha256(secret.read_bytes()).hexdigest(),
    )
    result = read_context(repo, [node], ["link-blocked"], budget=500)
    assert result["excerpts"] == []
    assert result["omissions"][0]["reason"] == "path_blocked"


def test_unknown_and_empty_ids_are_reported(nodes):
    result = read_context(
        SAMPLE_REPO,
        nodes,
        ["docs/retries.md", "does-not-exist"],
        budget=500,
    )
    assert result["excerpts"] == []
    assert {"id": "docs/retries.md", "path": "docs/retries.md", "reason": "unknown_id"} in result["omissions"]
    assert {"id": "does-not-exist", "path": None, "reason": "unknown_id"} in result["omissions"]
    assert result["incomplete"] is True

    empty = read_context(SAMPLE_REPO, nodes, [], budget=500)
    assert empty["excerpts"] == []
    assert empty["omissions"] == [{"id": "", "path": None, "reason": "no_ids"}]
    assert empty["incomplete"] is True


def test_same_session_deduplicates_and_force_bypasses(nodes):
    delivered: dict[str, str] = {}
    first = read_context(
        SAMPLE_REPO,
        nodes,
        ["docs/retries.md#retryable-responses"],
        budget=1500,
        delivered=delivered,
    )
    assert [item["id"] for item in first["excerpts"]] == [
        "docs/retries.md#upload-retry-policy",
        "docs/idempotency.md#idempotency-key",
        "docs/retries.md#retryable-responses",
    ]
    assert len(delivered) == 3

    second = read_context(
        SAMPLE_REPO,
        nodes,
        ["docs/retries.md#retryable-responses"],
        budget=1500,
        delivered=delivered,
    )
    assert second["excerpts"] == []
    assert second["previously_delivered_ids"] == [
        "docs/retries.md#upload-retry-policy",
        "docs/idempotency.md#idempotency-key",
        "docs/retries.md#retryable-responses",
    ]
    assert second["incomplete"] is False

    forced = read_context(
        SAMPLE_REPO,
        nodes,
        ["docs/retries.md#retryable-responses"],
        budget=1500,
        force=True,
        delivered=delivered,
    )
    assert len(forced["excerpts"]) == 3
    assert forced["previously_delivered_ids"] == []

    without_session = read_context(
        SAMPLE_REPO,
        nodes,
        ["docs/retries.md#retryable-responses"],
        budget=1500,
    )
    assert len(without_session["excerpts"]) == 3


def test_long_excerpt_is_bounded_and_flagged(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    long_line = "word " * 2000
    (repo / "long.md").write_text(f"# Long\n\n{long_line}\n", encoding="utf-8")
    node = make_node(repo, "long", "long.md", "Long", 1, 3)
    result = read_context(repo, [node], ["long"], budget=5000)
    assert len(result["excerpts"]) == 1
    assert len(result["excerpts"][0]["text"]) <= 4002
    assert result["excerpts"][0]["text"].endswith("…")
    assert result["incomplete"] is True
    assert result["omissions"][0]["reason"] == "excerpt_truncated"
