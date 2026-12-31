from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from context_engine.models import GraphNode
from context_engine.server import _fallback_read_objectgraph

SAMPLE_REPO = Path(__file__).parent / "fixtures" / "sample_repo"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_workspace(repo: Path) -> None:
    workspace = repo / ".agent-context"
    workspace.mkdir(exist_ok=True)
    retries_hash = _sha(repo / "docs" / "retries.md")
    idempotency_hash = _sha(repo / "docs" / "idempotency.md")
    graph = f"""[:index] test graph
node docs/retries.md#upload-retry-policy path=docs/retries.md lines=1-3 kind=markdown title="Upload retry policy" hash={retries_hash}
  preview: Use at most three attempts, including the initial upload.
  related: docs/idempotency.md
node docs/idempotency.md#idempotency-key path=docs/idempotency.md lines=3-6 kind=markdown title="Idempotency key" hash={idempotency_hash}
  preview: Reuse the same key for every attempt.
node docs/retries.md#retryable-responses path=docs/retries.md lines=5-7 kind=markdown title="Retryable responses" hash={retries_hash}
  preview: Retry only HTTP 429, 502, 503, and 504.
  [:requires] docs/retries.md#upload-retry-policy
  [:requires] docs/idempotency.md#idempotency-key
"""
    (workspace / "workspace.og").write_text(graph, encoding="utf-8")


def _payload(result):
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if structured is not None:
        if set(structured) == {"result"}:
            return structured["result"]
        return structured
    return json.loads(result.content[0].text)


def test_fallback_graph_parser_maps_shared_graph_nodes(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(SAMPLE_REPO, repo)
    _write_workspace(repo)
    nodes = _fallback_read_objectgraph(
        repo / ".agent-context" / "workspace.og", repo
    )
    assert [node.id for node in nodes] == [
        "docs/retries.md#upload-retry-policy",
        "docs/idempotency.md#idempotency-key",
        "docs/retries.md#retryable-responses",
    ]
    retry = nodes[2]
    assert isinstance(retry, GraphNode)
    assert retry.path == Path("docs/retries.md")
    assert retry.kind == "markdown"
    assert (retry.start_line, retry.end_line) == (5, 7)
    assert retry.required_ids == (
        "docs/retries.md#upload-retry-policy",
        "docs/idempotency.md#idempotency-key",
    )
    assert retry.related_paths == ()
    assert nodes[0].related_paths == (Path("docs/idempotency.md"),)
    assert retry.preview == "Retry only HTTP 429, 502, 503, and 504."


def test_fallback_graph_parser_supports_compact_objectgraph_syntax(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(SAMPLE_REPO, repo)
    graph = repo / ".agent-context" / "workspace.og"
    graph.parent.mkdir()
    graph.write_text(
        f"""
::node[id=attempt-cap type=markdown path=docs/retries.md lines=1-3 heading="Upload retry policy" source_hash={_sha(repo / 'docs' / 'retries.md')}]
Use at most three attempts.
::edges
->[:related] docs/idempotency.md
::end
::end
::node[id=idempotency-rule path=docs/idempotency.md lines=3-6 heading="Idempotency key"]
Reuse the same key.
::end
::node[id=retry-section path=docs/retries.md lines=5-7 heading="Retryable responses"]
Retry only HTTP 429, 502, 503, and 504.
::edges
->[:requires] attempt-cap
->[:requires] idempotency-rule
::end
::end
""",
        encoding="utf-8",
    )
    nodes = _fallback_read_objectgraph(graph, repo)
    assert [node.id for node in nodes] == [
        "attempt-cap",
        "idempotency-rule",
        "retry-section",
    ]
    retry = nodes[2]
    assert retry.required_ids == ("attempt-cap", "idempotency-rule")
    assert retry.title == "Retryable responses"
    assert retry.preview == "Retry only HTTP 429, 502, 503, and 504."
    assert (retry.start_line, retry.end_line) == (5, 7)
    assert nodes[0].related_paths == (Path("docs/idempotency.md"),)
    # A missing per-node hash is filled from the current source in fallback mode.
    assert len(nodes[1].source_hash) == 64


def test_fallback_graph_parser_handles_missing_file(tmp_path):
    assert _fallback_read_objectgraph(tmp_path / "missing.og", tmp_path) == []


def test_stdio_server_exposes_tools_and_tracks_session(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(SAMPLE_REPO, repo)
    _write_workspace(repo)

    async def exercise() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "context_engine.server", "--repo", str(repo)],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert {tool.name for tool in tools.tools} == {
                    "search_context",
                    "read_context",
                }

                search = _payload(
                    await session.call_tool(
                        "search_context",
                        {"query": "retryable responses", "limit": 3},
                    )
                )
                assert search[0]["id"] == "docs/retries.md#retryable-responses"
                assert search[0]["path"] == "docs/retries.md"

                first = _payload(
                    await session.call_tool(
                        "read_context",
                        {
                            "ids": ["docs/retries.md#retryable-responses"],
                            "budget": 1500,
                        },
                    )
                )
                assert [item["id"] for item in first["excerpts"]] == [
                    "docs/retries.md#upload-retry-policy",
                    "docs/idempotency.md#idempotency-key",
                    "docs/retries.md#retryable-responses",
                ]
                assert first["previously_delivered_ids"] == []
                assert first["incomplete"] is False

                second = _payload(
                    await session.call_tool(
                        "read_context",
                        {
                            "ids": ["docs/retries.md#retryable-responses"],
                            "budget": 1500,
                        },
                    )
                )
                assert second["excerpts"] == []
                assert second["previously_delivered_ids"] == [
                    "docs/retries.md#upload-retry-policy",
                    "docs/idempotency.md#idempotency-key",
                    "docs/retries.md#retryable-responses",
                ]

                forced = _payload(
                    await session.call_tool(
                        "read_context",
                        {
                            "ids": ["docs/retries.md#retryable-responses"],
                            "budget": 1500,
                            "force": True,
                        },
                    )
                )
                assert len(forced["excerpts"]) == 3

                tight = _payload(
                    await session.call_tool(
                        "read_context",
                        {
                            "ids": ["docs/retries.md#retryable-responses"],
                            "budget": 10,
                            "force": True,
                        },
                    )
                )
                assert tight["excerpts"] == []
                assert tight["incomplete"] is True
                assert {item["reason"] for item in tight["omissions"]} == {"budget"}

                unknown = _payload(
                    await session.call_tool("read_context", {"ids": ["nope"]})
                )
                assert unknown["excerpts"] == []
                assert unknown["omissions"] == [
                    {"id": "nope", "path": None, "reason": "unknown_id"}
                ]

    anyio.run(exercise)


def test_stdio_server_starts_without_workspace_graph(tmp_path):
    repo = tmp_path / "empty"
    repo.mkdir()

    async def exercise() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "context_engine.server", "--repo", str(repo)],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert len(tools.tools) == 2
                hits = _payload(
                    await session.call_tool("search_context", {"query": "anything"})
                )
                assert hits == []
                read = _payload(
                    await session.call_tool("read_context", {"ids": ["anything"]})
                )
                assert read["omissions"][0]["reason"] == "unknown_id"
                assert read["incomplete"] is True

    anyio.run(exercise)
