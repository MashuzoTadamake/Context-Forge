"""The generated graph, served by the real MCP server over stdio."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from context_engine.dependencies import inspect_file
from context_engine.objectgraph import create_objectgraph, write_objectgraph

SAMPLE_REPO = Path(__file__).parent / "fixtures" / "sample_repo"
RETRY = "docs/retries.md#retryable-responses"
CAP = "docs/retries.md#upload-retry-policy"
KEY = "docs/idempotency.md#idempotency-key"


def _payload(result):
    structured = result.structuredContent
    if structured is None:
        return json.loads(result.content[0].text)
    return structured["result"] if set(structured) == {"result"} else structured


def test_server_serves_the_generated_graph(tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(SAMPLE_REPO, repo)
    paths = [p.relative_to(repo) for p in repo.rglob("*") if p.suffix in (".py", ".md")]
    files = [inspect_file(repo, path) for path in paths]
    workspace = repo / ".agent-context"
    workspace.mkdir()
    write_objectgraph(
        create_objectgraph(files, repo_root=repo), workspace / "workspace.og"
    )

    async def exercise() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "context_engine.server", "--repo", str(repo)],
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                async def call(tool: str, **arguments):
                    return _payload(await session.call_tool(tool, arguments))

                hits = await call("search_context", query="retryable responses")
                assert hits[0]["id"] == RETRY

                first = await call("read_context", ids=[RETRY])
                assert [item["id"] for item in first["excerpts"]] == [CAP, KEY, RETRY]
                assert "at most three attempts" in first["excerpts"][0]["text"]
                assert "idempotency key" in first["excerpts"][1]["text"]
                assert first["incomplete"] is False

                again = await call("read_context", ids=[RETRY])
                assert again["excerpts"] == []
                assert again["previously_delivered_ids"] == [CAP, KEY, RETRY]
                forced = await call("read_context", ids=[RETRY], force=True)
                assert len(forced["excerpts"]) == 3

                client = await call("read_context", ids=["src/uploads/client.py"])
                assert client["excerpts"][0]["related_paths"] == ["src/uploads/http.py"]

                # An edited rule is reported as changed, not served from the index.
                with (repo / "docs" / "idempotency.md").open("a") as file:
                    file.write("New rule\n")
                stale = await call("read_context", ids=[RETRY], force=True)
                assert stale["incomplete"] is True
                assert [(o["id"], o["reason"]) for o in stale["omissions"]] == [
                    (KEY, "source_changed")
                ]

    anyio.run(exercise)
