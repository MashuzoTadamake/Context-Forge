"""Developer 3: local MCP server over stdio."""

from __future__ import annotations

import argparse
import hashlib
import logging
import re
import shlex
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .models import GraphNode
from .objectgraph import read_objectgraph
from .resolve import read_context, search_context

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _MCPServer

logger = logging.getLogger("context_engine.server")

_INLINE_ATTR_RE = re.compile(
    r"([A-Za-z_][\w-]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\]]+))"
)
_BRACKET_EDGE_RE = re.compile(r"^\[:([A-Za-z_-]+)\]\s*(?:->\s*)?(.+)$")
_ARROW_EDGE_RE = re.compile(r"^->\s*(?:\[:?\s*([A-Za-z_-]+)\s*\])?\s*(.+)$")
_NAMED_ARROW_RE = re.compile(r"^(requires|depends|related|link|import)\s*->\s*(.+)$")
_RANGE_RE = re.compile(r"^l?(\d+)\s*(?:-|\.\.|,)\s*l?(\d+)$")
_KNOWN_SUBLINE_KEYS = {
    "path", "file", "source", "relative_path", "p",
    "lines", "line", "line_range", "line-range", "start_line", "end_line",
    "title", "heading", "name", "preview", "description", "summary", "body",
    "hash", "source_hash", "sha256", "digest", "kind", "type",
    "requires", "required", "required_ids", "depends", "dependencies",
    "related", "related_paths", "links",
}
_REQUIRE_EDGE_KINDS = {
    "requires", "require", "prerequisite", "depends", "depends_on", "depends-on",
}
_RELATED_EDGE_KINDS = {"related", "link", "import"}


def _split_list(value: str) -> list[str]:
    return [part for part in re.split(r"[\s,]+", value.strip()) if part]


def _parse_range(value: str) -> tuple[int, int] | None:
    value = value.strip()
    if not value:
        return None
    match = _RANGE_RE.fullmatch(value)
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        return (start, end) if start <= end else (end, start)
    if value.isdigit():
        number = int(value)
        return number, number
    return None


def _parse_inline_attrs(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _INLINE_ATTR_RE.finditer(raw):
        key = match.group(1).lower()
        value = match.group(2)
        if value is None:
            value = match.group(3) if match.group(3) is not None else match.group(4)
        attrs[key] = (value or "").strip()
    return attrs


def _parse_node_header(line: str) -> tuple[str | None, dict[str, str]]:
    try:
        tokens = shlex.split(line)
    except ValueError:
        tokens = line.split()
    if not tokens or tokens[0] != "node":
        return None, {}
    node_id: str | None = None
    attrs: dict[str, str] = {}
    for token in tokens[1:]:
        if token.startswith("id="):
            node_id = token[3:]
        elif "=" in token:
            key, value = token.split("=", 1)
            attrs[key.strip().lower()] = value.strip()
        elif node_id is None:
            node_id = token
    return node_id, attrs


def _fallback_read_objectgraph(path: Path, repo_root: Path | None = None) -> list[GraphNode]:
    """Parse a forgiving .og subset until objectgraph.read_objectgraph is ready.

    Supports both ``node ... key=value`` blocks with ``[:requires] target``
    edges and ``::node[key=value]`` blocks with ``->[:requires] target`` edges.
    Unsupported lines are ignored so a partial graph still yields search hits.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []

    specs: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_edges = False

    def finish() -> None:
        nonlocal current, in_edges
        if current is not None:
            specs.append(current)
        current = None
        in_edges = False

    def add_edge(edge_kind: str, target_text: str, split_targets: bool) -> None:
        assert current is not None
        raw_targets = _split_list(target_text) if split_targets else [target_text.strip()]
        for raw_target in raw_targets:
            target = raw_target.strip().strip('"').strip("'")
            if not target:
                continue
            if edge_kind in _REQUIRE_EDGE_KINDS:
                current["requires"].append(target)
            elif edge_kind in _RELATED_EDGE_KINDS:
                current["related"].append(target)

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("//"):
            continue
        if stripped.startswith("node "):
            finish()
            node_id, attrs = _parse_node_header(stripped)
            if node_id:
                current = {
                    "id": node_id,
                    "attrs": attrs,
                    "requires": [],
                    "related": [],
                    "body": [],
                }
            continue
        if stripped.startswith("::node["):
            finish()
            end = stripped.find("]")
            attrs = _parse_inline_attrs(stripped[len("::node["):end if end != -1 else None])
            node_id = attrs.get("id")
            if node_id:
                current = {
                    "id": node_id,
                    "attrs": attrs,
                    "requires": [],
                    "related": [],
                    "body": [],
                }
            continue
        if current is None:
            continue
        if stripped == "::edges":
            in_edges = True
            continue
        if stripped.startswith("::end"):
            if in_edges:
                in_edges = False
            else:
                finish()
            continue

        edge_match = _BRACKET_EDGE_RE.match(stripped)
        split_targets = False
        if edge_match is not None:
            add_edge(edge_match.group(1).lower(), edge_match.group(2), True)
            continue
        edge_match = _ARROW_EDGE_RE.match(stripped)
        if edge_match is not None:
            add_edge((edge_match.group(1) or "related").lower(), edge_match.group(2), True)
            continue
        edge_match = _NAMED_ARROW_RE.match(stripped)
        if edge_match is not None:
            add_edge(edge_match.group(1).lower(), edge_match.group(2), True)
            continue
        if in_edges:
            continue

        if ":" in stripped:
            key, value = stripped.split(":", 1)
            key_lower = key.strip().lower()
            if key_lower in _KNOWN_SUBLINE_KEYS and value.strip():
                current["attrs"].setdefault(key_lower, value.strip().strip('"').strip("'"))
                continue
        current["body"].append(raw_line.rstrip())

    finish()

    parsed: list[dict[str, Any]] = []
    for spec in specs:
        attrs = spec["attrs"]
        node_id = spec["id"]
        raw_path = (
            attrs.get("path")
            or attrs.get("file")
            or attrs.get("source")
            or attrs.get("p")
            or attrs.get("relative_path")
        )
        if raw_path and re.search(r":\d+(?:-\d+)?$", raw_path):
            raw_path = re.sub(r":\d+(?:-\d+)?$", "", raw_path)
        node_path = Path(raw_path) if raw_path else Path(".")
        raw_type = (attrs.get("kind") or attrs.get("type") or "").lower()
        if raw_type in {"markdown", "python"}:
            node_kind = raw_type
        elif node_path.suffix.lower() == ".py":
            node_kind = "python"
        else:
            node_kind = "markdown"
        body = "\n".join(spec["body"]).strip()
        title = (
            attrs.get("title")
            or attrs.get("heading")
            or attrs.get("name")
            or attrs.get("preview")
            or (body.splitlines()[0] if body else node_id)
        )
        line_range = _parse_range(
            attrs.get("lines")
            or attrs.get("line")
            or attrs.get("line_range")
            or attrs.get("line-range")
            or ""
        )
        start_line = (
            int(attrs["start_line"]) if attrs.get("start_line", "").isdigit() else None
        )
        end_line = (
            int(attrs["end_line"]) if attrs.get("end_line", "").isdigit() else None
        )
        if line_range is not None:
            if start_line is None:
                start_line = line_range[0]
            if end_line is None:
                end_line = line_range[1]
        if start_line is None:
            start_line = 1
        if end_line is None:
            end_line = start_line
        requires = list(spec["requires"])
        for key in ("requires", "required", "required_ids", "depends", "dependencies"):
            if key in attrs:
                requires.extend(_split_list(attrs[key]))
        related_targets = list(spec["related"])
        for key in ("related", "related_paths", "links"):
            if key in attrs:
                related_targets.extend(_split_list(attrs[key]))
        preview = (
            attrs.get("preview")
            or attrs.get("description")
            or attrs.get("summary")
            or attrs.get("body")
            or body
        ).replace("\\n", "\n")
        source_hash = (
            attrs.get("hash")
            or attrs.get("source_hash")
            or attrs.get("sha256")
            or attrs.get("digest")
            or ""
        )
        parsed.append(
            {
                "id": node_id,
                "kind": node_kind,
                "path": node_path,
                "title": title,
                "start_line": start_line,
                "end_line": end_line,
                "source_hash": source_hash,
                "required_ids": tuple(
                    dict.fromkeys(item for item in requires if item and item != "none")
                ),
                "related_targets": related_targets,
                "preview": preview,
            }
        )

    path_by_id = {item["id"]: item["path"] for item in parsed}
    resolved_root = repo_root
    if resolved_root is None:
        resolved_root = (
            path.parent.parent if path.parent.name == ".agent-context" else path.parent
        )
    result: list[GraphNode] = []
    for item in parsed:
        related_paths: list[Path] = []
        for target in item["related_targets"]:
            related = path_by_id.get(target, Path(target))
            if related not in related_paths:
                related_paths.append(related)
        source_hash = item["source_hash"]
        if not source_hash and resolved_root is not None:
            source_file = resolved_root / item["path"]
            try:
                if source_file.is_file():
                    source_hash = hashlib.sha256(source_file.read_bytes()).hexdigest()
            except OSError:
                source_hash = ""
        result.append(
            GraphNode(
                id=item["id"],
                kind=item["kind"],
                path=item["path"],
                title=item["title"],
                start_line=int(item["start_line"]),
                end_line=int(item["end_line"]),
                source_hash=source_hash,
                required_ids=item["required_ids"],
                related_paths=tuple(related_paths),
                preview=item["preview"],
            )
        )
    return result


def _load_nodes(repo_root: Path, workspace_dir: Path) -> list[GraphNode]:
    graph_path = workspace_dir / "workspace.og"
    if not graph_path.is_file():
        logger.warning(
            "workspace graph not found at %s; serving an empty index", graph_path
        )
        return []
    try:
        return list(read_objectgraph(graph_path))
    except NotImplementedError:
        nodes = _fallback_read_objectgraph(graph_path, repo_root)
        logger.warning(
            "objectgraph.read_objectgraph is not implemented yet; parsed %d fallback nodes",
            len(nodes),
        )
        return nodes
    except Exception as exc:
        logger.warning("could not read workspace graph %s: %s", graph_path, exc)
        return []


def _build_server(repo_root: Path, nodes: Sequence[GraphNode]) -> Any:
    node_list = list(nodes)
    delivered: dict[str, str] = {}
    lock = threading.Lock()

    mcp = _MCPServer(
        name="context-engine",
        instructions=(
            "Search the repository graph first, then read selected node IDs. "
            "Read results order prerequisites first, enforce the token budget, "
            "and omit unchanged content already delivered in this session."
        ),
    )

    @mcp.tool(
        name="search_context",
        description=(
            "Search the repository graph without reading source bodies. Returns ranked "
            "node IDs, paths, previews, and estimated token costs."
        ),
    )
    def search(query: str, limit: int = 5) -> list[dict[str, Any]]:
        return [dict(hit) for hit in search_context(node_list, query, limit=limit)]

    @mcp.tool(
        name="read_context",
        description=(
            "Read full source excerpts and their prerequisites by node ID. Returns "
            "excerpts, omissions with paths/reasons, and previously delivered IDs."
        ),
    )
    def read(
        ids: list[str] | str, budget: int = 1500, force: bool = False
    ) -> dict[str, Any]:
        with lock:
            result = read_context(
                repo_root,
                node_list,
                ids,
                budget=budget,
                force=force,
                delivered=delivered,
            )
        return dict(result)

    return mcp


def serve(repo_root: Path, *, output_dir: Path = Path(".agent-context")) -> None:
    """Load the repository graph and serve search_context and read_context."""
    root = Path(repo_root).expanduser().resolve()
    workspace_dir = output_dir if output_dir.is_absolute() else root / output_dir
    nodes = _load_nodes(root, workspace_dir)
    mcp = _build_server(root, nodes)
    mcp.run(transport="stdio")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="context-engine-server",
        description="Serve Context Engine retrieval tools over stdio MCP.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--output-dir", type=Path, default=Path(".agent-context"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    serve(args.repo, output_dir=args.output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
