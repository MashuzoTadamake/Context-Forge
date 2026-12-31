"""Developer 2: ObjectGraph generation and parsing.

Implements a documented subset of the .og text format from arXiv 2604.27820v2.
See docs/objectgraph.md for the schema, the subset, and the known gaps.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path, PurePosixPath
from typing import Literal, cast, get_args
from urllib.parse import unquote

from .dependencies import (
    MAX_DEPTH,
    Diagnostic,
    Reference,
    Resolution,
    SourceError,
    Status,
    analyze_dependencies,
    encode_path,
    find_cycles,
    hash_bytes,
    heading_slugs,
    load_sources,
    parse_python,
    read_repository_file,
    resolve_prerequisites,
    section_body,
    source_lines,
)
from .models import FileRecord, GraphNode

EdgeKind = Literal["requires", "import", "link"]

MAX_PREVIEW_CHARS = 240
MAX_KEYWORDS = 8
_GENERATED_HEADER = "::meta\ngenerator: context-engine\n"


class ObjectGraphError(ValueError):
    """The graph is malformed. The message includes a line number if known."""


class UnsupportedFormatError(ObjectGraphError, NotImplementedError):
    """The file has no .og tag lines at all, so it is some other format.

    This is also a ``NotImplementedError`` because that is what tells
    ``server._load_nodes`` to try its own reader for older graph files.
    """


@dataclass(frozen=True)
class GraphEdge:
    """A directed edge. ``target`` is a node ID, or an encoded path without a node.

    A ``requires`` target that has no node is a missing prerequisite.
    """

    source_id: str
    kind: EdgeKind
    target: str


@dataclass(frozen=True)
class UnresolvedReference:
    """A reference that has no trustworthy target, kept visible in the graph."""

    source_id: str
    kind: EdgeKind
    status: Status
    line: int
    reference: str


@dataclass(frozen=True)
class SourceReference:
    """Where a node's text lives, and the hash the file had when indexed."""

    path: Path
    start_line: int
    end_line: int
    source_hash: str


@dataclass(frozen=True)
class ObjectGraph:
    """Nodes and edges, with lookups for selective retrieval."""

    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...] = ()
    unresolved: tuple[UnresolvedReference, ...] = ()

    @cached_property
    def _by_id(self) -> dict[str, GraphNode]:
        return {node.id: node for node in self.nodes}

    def node(self, node_id: str) -> GraphNode:
        """Return a node, or raise ``KeyError`` for an unknown ID."""
        return self._by_id[node_id]

    def edges_from(
        self, node_id: str, kind: EdgeKind | None = None
    ) -> tuple[GraphEdge, ...]:
        """Return a node's outgoing edges, optionally of one kind."""
        return tuple(
            edge
            for edge in self.edges
            if edge.source_id == node_id and kind in (None, edge.kind)
        )

    def edges_to(
        self, node_id: str, kind: EdgeKind | None = None
    ) -> tuple[GraphEdge, ...]:
        """Return incoming edges, such as the documentation that links to a module."""
        return tuple(
            edge
            for edge in self.edges
            if edge.target == node_id and kind in (None, edge.kind)
        )

    def prerequisites(
        self, ids: Sequence[str], *, max_depth: int = MAX_DEPTH
    ) -> Resolution:
        """Return the nodes with prerequisites first, plus diagnostics."""
        return resolve_prerequisites(self.nodes, ids, max_depth=max_depth)

    def cycles(self, kind: EdgeKind = "requires") -> list[tuple[str, ...]]:
        """Return cycles among edges of one kind."""
        targets: dict[str, list[str]] = {}
        for edge in self.edges:
            if edge.kind == kind and edge.target in self._by_id:
                targets.setdefault(edge.source_id, []).append(edge.target)
        return find_cycles(targets)

    def diagnostics(self) -> list[Diagnostic]:
        """Return every missing prerequisite and prerequisite cycle."""
        found = [
            Diagnostic(
                "missing_prerequisite",
                edge.target,
                f"{edge.source_id} requires {edge.target}, which is not in the graph",
            )
            for edge in self.edges
            if edge.kind == "requires" and edge.target not in self._by_id
        ]
        found += [Diagnostic("cycle", c[0], " -> ".join(c)) for c in self.cycles()]
        return found

    def source_reference(
        self, node_id: str, *, repo_root: Path | None = None
    ) -> SourceReference:
        """Return a node's location.

        With ``repo_root``, raise ``SourceError`` if the file no longer matches
        the indexed hash. Without it, the location is unverified.
        """
        node = self.node(node_id)
        if repo_root is not None:
            problem = check_source(repo_root, node)
            if problem:
                raise SourceError(problem)
        return SourceReference(
            node.path, node.start_line, node.end_line, node.source_hash
        )

    def stale_nodes(self, repo_root: Path) -> dict[str, str]:
        """Map the ID of each node whose source is stale to the reason."""
        by_file: dict[tuple[Path, str], str | None] = {}
        stale = {}
        for node in self.nodes:
            key = (node.path, node.source_hash)
            if key not in by_file:
                by_file[key] = check_source(repo_root, node)
            problem = by_file[key]
            if problem:
                stale[node.id] = problem
        return stale


def check_source(repo_root: Path, node: GraphNode) -> str | None:
    """Return why a node's source cannot be trusted, or None if it is current."""
    try:
        data = read_repository_file(repo_root, node.path)
    except SourceError as exc:
        return str(exc)
    if hash_bytes(data) != node.source_hash:
        return f"{node.path.as_posix()}: changed since it was indexed"
    return None


# --- Building ---------------------------------------------------------------


def create_objectgraph(
    files: Sequence[FileRecord], *, repo_root: Path | None = None
) -> ObjectGraph:
    """Build the graph for an inventory.

    Pass ``repo_root`` to read the sources. Without it there are no previews,
    and explicitly marked prerequisites cannot be confirmed: they stay links.
    Raises ``SourceError`` if a file no longer matches its record.
    """
    _check_inventory(files)
    ordered = sorted(files, key=lambda record: record.path.as_posix())
    sources = load_sources(ordered, repo_root) if repo_root is not None else {}
    nodes = [
        node for record in ordered for node in _file_nodes(record, sources.get(record.path))
    ]
    references = analyze_dependencies(
        ordered, nodes, sources=sources, repo_root=repo_root
    )

    edges: dict[GraphEdge, None] = {}
    unresolved: dict[UnresolvedReference, None] = {}
    for item in references:
        reference = cast(Reference, item)
        if reference.source_id is None:
            continue
        target = reference.target_id or reference.expected_id
        if target is None and reference.target_path is not None:
            target = encode_path(reference.target_path)
        if target is not None:
            edges[GraphEdge(reference.source_id, reference.kind, target)] = None
        # Installed packages and URLs are expected, so they would only add noise.
        if reference.status != "resolved" and (
            reference.status != "external" or reference.kind == "requires"
        ):
            unresolved[
                UnresolvedReference(
                    reference.source_id,
                    reference.kind,
                    reference.status,
                    reference.line,
                    reference.reference,
                )
            ] = None
    return _assemble(nodes, edges, unresolved)


def build_objectgraph(
    files: Sequence[FileRecord], *, repo_root: Path | None = None
) -> str:
    """Build .og text with an index, typed nodes, and explicit prerequisites.

    See ``create_objectgraph`` for what ``repo_root`` adds.
    """
    return serialize_objectgraph(create_objectgraph(files, repo_root=repo_root))


def _check_inventory(files: Sequence[FileRecord]) -> None:
    seen = set()
    for record in files:
        path = record.path.as_posix()
        if not _is_repository_path(path):
            raise ValueError(f"{path}: inventory paths must be repository-relative")
        if path in seen:
            raise ValueError(f"{path}: listed twice in the inventory")
        seen.add(path)


def _is_repository_path(path: str) -> bool:
    pure = PurePosixPath(path)
    return bool(
        pure.parts
        and not pure.is_absolute()
        and ".." not in pure.parts
        and "\\" not in path
        and not re.match(r"[A-Za-z]:", path)
        and not re.search(r"[\x00-\x1f]", path)
    )


def _file_nodes(record: FileRecord, data: bytes | None) -> list[GraphNode]:
    base_id = encode_path(record.path)
    whole_file = GraphNode(
        id=base_id,
        kind=record.kind,
        path=record.path,
        title=_one_line(record.module_name or record.path.as_posix()),
        start_line=1,
        end_line=record.line_count,
        source_hash=record.source_hash,
    )
    if record.kind == "python":
        preview = _python_preview(data) if data is not None else ""
        return [replace(whole_file, preview=preview)]

    lines = source_lines(data) if data is not None else None

    def preview_of(body: Iterable[str]) -> str:
        return _shorten(" ".join(body))

    if not record.headings:
        return [replace(whole_file, preview=preview_of(lines or []))]
    nodes = []
    first = record.headings[0].start_line
    if first > 1 and (lines is None or any(line.strip() for line in lines[: first - 1])):
        # Text above the first heading would otherwise be unreachable.
        nodes.append(
            replace(
                whole_file,
                end_line=first - 1,
                preview=preview_of((lines or [])[: first - 1]),
            )
        )
    slugs = heading_slugs(heading.title for heading in record.headings)
    for heading, slug in zip(record.headings, slugs):
        section = (lines or [])[heading.start_line - 1 : heading.end_line]
        nodes.append(
            replace(
                whole_file,
                id=f"{base_id}#{slug}",
                title=_one_line(heading.title) or slug,
                start_line=heading.start_line,
                end_line=heading.end_line,
                preview=preview_of(section_body(section)),
            )
        )
    return nodes


def _python_preview(data: bytes) -> str:
    """Describe a module by its docstring and its public top-level names."""
    tree, _, _ = parse_python(data)
    if tree is None:
        return ""
    names = [
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and not node.name.startswith("_")
    ]
    docstring = (ast.get_docstring(tree) or "").split("\n\n")[0]
    defines = f"Defines {', '.join(names)}." if names else ""
    return _shorten(f"{docstring} {defines}")


def _one_line(text: str) -> str:
    return re.sub(r"[\s\x00-\x1f]+", " ", text).strip()


def _shorten(text: str) -> str:
    # Fence runs are dropped because a fence would hide the block's ::end.
    text = _one_line(re.sub(r"`{3,}|~{3,}", " ", text))
    if len(text) <= MAX_PREVIEW_CHARS:
        return text
    return text[: MAX_PREVIEW_CHARS - 1].rstrip() + "…"


def _assemble(
    nodes: Iterable[GraphNode],
    edges: Iterable[GraphEdge],
    unresolved: Iterable[UnresolvedReference],
) -> ObjectGraph:
    """Derive each node's required IDs and related paths from the edges."""
    nodes, edges = tuple(nodes), tuple(edges)
    paths = {node.id: node.path for node in nodes}
    required: dict[str, dict[str, None]] = {node.id: {} for node in nodes}
    related: dict[str, dict[Path, None]] = {node.id: {} for node in nodes}
    for edge in edges:
        if edge.kind == "requires":
            required[edge.source_id][edge.target] = None
            continue
        path = paths.get(edge.target) or Path(unquote(edge.target.partition("#")[0]))
        if path != paths[edge.source_id]:
            related[edge.source_id][path] = None
    return ObjectGraph(
        tuple(
            replace(
                node,
                required_ids=tuple(required[node.id]),
                related_paths=tuple(related[node.id]),
            )
            for node in nodes
        ),
        edges,
        tuple(unresolved),
    )


# --- Writing ----------------------------------------------------------------


def serialize_objectgraph(graph: ObjectGraph) -> str:
    """Return deterministic .og text that ``parse_objectgraph`` reads back."""
    out = [
        _GENERATED_HEADER.rstrip("\n"),
        f"nodes: {len(graph.nodes)}",
        "::end",
        "",
        "::index",
    ]
    out += [
        f"{node.id} | concept | all | 1.00 | {','.join(_keywords(node))}"
        for node in graph.nodes
    ]
    out.append("::end")
    edges: dict[str, list[GraphEdge]] = {}
    unresolved: dict[str, list[UnresolvedReference]] = {}
    for edge in graph.edges:
        edges.setdefault(edge.source_id, []).append(edge)
    for item in graph.unresolved:
        unresolved.setdefault(item.source_id, []).append(item)

    for node in graph.nodes:
        out += ["", _node_tag(node)]
        preview = _shorten(node.preview)
        if preview:
            out += ["::summary", re.sub(r"^(?=\\*::)", r"\\", preview), "::end"]
        if node.id in edges:
            out.append("::edges")
            out += [f"->[:{edge.kind}] {edge.target}" for edge in edges[node.id]]
            out.append("::end")
        if node.id in unresolved:
            out.append("::note")
            out += [
                f"{item.status} {item.kind} line {item.line}: "
                f"{json.dumps(item.reference, ensure_ascii=False)}"
                for item in unresolved[node.id]
            ]
            out.append("::end")
        out.append("::end")
    return "\n".join(out) + "\n"


def write_objectgraph(graph: ObjectGraph, path: Path) -> None:
    """Write a graph as UTF-8 with LF line endings.

    Only a file that this module generated is replaced; for any other existing
    file, raise ``FileExistsError``.
    """
    if path.exists():
        with path.open("rb") as existing:
            head = existing.read(200).replace(b"\r\n", b"\n")
        if not head.startswith(_GENERATED_HEADER.encode()):
            raise FileExistsError(f"{path}: not a generated graph, so not replaced")
    path.write_text(serialize_objectgraph(graph), encoding="utf-8", newline="\n")


def _node_tag(node: GraphNode) -> str:
    title = _one_line(node.title).replace("\\", "\\\\").replace('"', '\\"')
    path = node.path.as_posix().replace("\\", "\\\\").replace('"', '\\"')
    return (
        f"::node[id={node.id} type=concept kind={node.kind} "
        f'path="{path}" lines={node.start_line}-{node.end_line} '
        f'source_hash={node.source_hash} title="{title}"]'
    )


def _keywords(node: GraphNode) -> list[str]:
    words = re.findall(r"\w+", f"{node.title} {node.path.stem}".lower())
    unique = dict.fromkeys(word for word in words if len(word) > 1)
    return list(unique)[:MAX_KEYWORDS] or [node.id]


# --- Reading ----------------------------------------------------------------

_BLOCKS = set(
    "dense summary full steps list code table warning note example reference "
    "policy edges assertion changelog route tests".split()
)
_TAG = re.compile(r"^ {0,3}::([a-z]+)(?:\[(.*)\])?\s*$")
_END = re.compile(r"^ {0,3}::end(?:\s+#.*)?\s*$")
_TAG_START = re.compile(r"^ {0,3}::([a-z]+)\b")
_FENCE = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)*(`{3,}|~{3,})(.*)$")
_ATTRIBUTE = re.compile(
    r"\s*([A-Za-z_][A-Za-z0-9_-]*)"
    r"(?:=(?:\"((?:\\.|[^\"\\])*)\"|'([^']*)'|([^\s\"'\]]+)))?(?=\s|$)"
)
_EDGE = re.compile(r"^->\[:([a-z-]+)\]\s+(\S+)$")
_NOTE = re.compile(r"^([a-z]+) ([a-z]+) line (\d+): (.+)$")


def read_objectgraph(path: Path) -> list[GraphNode]:
    """Load nodes and their prerequisite IDs and related paths from a .og file.

    A prerequisite without a node stays in ``required_ids``, so retrieval can
    report it as missing. Raises ``ObjectGraphError`` for a malformed graph.
    """
    return list(load_objectgraph(path).nodes)


def load_objectgraph(path: Path) -> ObjectGraph:
    """Load a .og file, including its edges and unresolved references."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ObjectGraphError(f"{path}: not UTF-8 text") from exc
    return parse_objectgraph(text)


def parse_objectgraph(text: str) -> ObjectGraph:
    """Parse the supported .og subset, or raise ``ObjectGraphError``.

    Nothing is dropped silently: malformed or unsupported nodes and edges are
    errors. Content blocks that this project does not generate are skipped.
    """
    reader = _Reader()
    lines = text.replace("\r\n", "\n").split("\n")
    if text.strip() and not any(_TAG_START.match(line) for line in lines):
        raise UnsupportedFormatError("no .og tag lines found")
    for number, line in enumerate(lines, 1):
        reader.feed(number, line)
    return reader.finish()


class _Reader:
    """The three states are: file level, inside a node, and inside a block."""

    def __init__(self) -> None:
        self.nodes: dict[str, GraphNode] = {}
        self.edges: dict[GraphEdge, None] = {}
        self.unresolved: dict[UnresolvedReference, None] = {}
        self.index: list[str] | None = None
        self.node: GraphNode | None = None
        self.block: str | None = None
        self.opened = 0
        self.fence: str | None = None
        self.raw = False
        self.body: list[str] = []
        self.number = 0

    def fail(self, message: str) -> ObjectGraphError:
        return ObjectGraphError(f"line {self.number}: {message}")

    def feed(self, number: int, line: str) -> None:
        self.number = number
        if not self.raw and self._in_fence(line):
            self._content(line)
        elif _END.match(line):
            self._end()
        elif self.raw:
            self._content(line)
        elif (start := _TAG_START.match(line)) and (
            start[1] in _BLOCKS or start[1] in ("node", "meta", "schema", "index")
        ):
            tag = _TAG.match(line)
            if tag is None:
                raise self.fail(f"malformed ::{start[1]} tag")
            self._open(tag[1], tag[2])
        else:
            self._content(re.sub(r"^(\s*)\\(?=\\*::)", r"\1", line))

    def _in_fence(self, line: str) -> bool:
        match = _FENCE.match(line)
        if self.fence is None:
            if match is None or (match[1][0] == "`" and "`" in match[2]):
                return False
            self.fence = match[1]
        elif match and match[1].startswith(self.fence) and not match[2].strip():
            self.fence = None
        return True

    def _open(self, name: str, attributes: str | None) -> None:
        if self.block is not None:
            raise self.fail(
                f"::{name} inside ::{self.block}, opened on line {self.opened}"
            )
        if name == "node":
            if self.node is not None:
                raise self.fail(f"::node inside node {self.node.id}")
            self.node = self._parse_node(attributes or "")
            return
        file_level = name in ("meta", "schema", "index")
        if file_level == (self.node is not None):
            raise self.fail(f"::{name} is not allowed here")
        self.block, self.opened, self.body = name, self.number, []
        self.raw = "raw" in self._attributes(attributes or "")

    def _content(self, line: str) -> None:
        if self.block == "edges" and self.node is not None:
            if line.strip():
                self._edge(line.strip(), self.node.id)
        elif self.block == "note" and self.node is not None:
            self._note(line.strip(), self.node.id)
        elif self.block is not None:
            self.body.append(line)
        elif self.node is None and line.strip():
            raise self.fail("text outside a node is not supported")

    def _end(self) -> None:
        if self.block is not None:
            if self.block == "index":
                self._index()
            elif self.block == "summary" and self.node is not None:
                self.node = replace(self.node, preview=_one_line(" ".join(self.body)))
            self.block, self.raw = None, False
        elif self.node is not None:
            self.nodes[self.node.id] = self.node
            self.node = None
        else:
            raise self.fail("::end without an open block")

    def _attributes(self, text: str) -> dict[str, str]:
        found: dict[str, str] = {}
        position = 0
        text = text.rstrip()
        while position < len(text):
            match = _ATTRIBUTE.match(text, position)
            if match is None:
                raise self.fail(f"malformed attributes near {text[position:][:40]!r}")
            key, double, single, bare = match.groups()
            if key in found:
                raise self.fail(f"attribute {key} is repeated")
            if double is not None:
                found[key] = re.sub(r"\\(.)", r"\1", double)
            else:
                found[key] = next((v for v in (single, bare) if v is not None), "true")
            position = match.end()
        return found

    def _parse_node(self, text: str) -> GraphNode:
        attributes = self._attributes(text)
        for key in ("id", "kind", "path", "lines", "source_hash"):
            if not attributes.get(key):
                raise self.fail(f"node is missing the {key} attribute")
        node_id, kind = attributes["id"], attributes["kind"]
        if re.search(r"\s", node_id):
            raise self.fail(f"node ID {node_id!r} contains whitespace")
        if node_id in self.nodes:
            raise self.fail(f"node {node_id} is defined twice")
        if kind not in ("markdown", "python"):
            raise self.fail(f"unknown node kind {kind!r}")
        if not _is_repository_path(attributes["path"]):
            raise self.fail(f"path {attributes['path']!r} is not repository-relative")
        if not re.fullmatch(r"[0-9a-f]{64}", attributes["source_hash"]):
            raise self.fail("source_hash is not a SHA-256 hex digest")
        lines = re.fullmatch(r"([0-9]{1,9})-([0-9]{1,9})", attributes["lines"])
        start, end = (int(lines[1]), int(lines[2])) if lines else (0, 0)
        # An empty file has the range 1-0.
        if start < 1 or (end < start and (start, end) != (1, 0)):
            raise self.fail(f"invalid line range {attributes['lines']!r}")
        return GraphNode(
            id=node_id,
            kind=cast(Literal["markdown", "python"], kind),
            path=Path(attributes["path"]),
            title=attributes.get("title", node_id),
            start_line=start,
            end_line=end,
            source_hash=attributes["source_hash"],
        )

    def _edge(self, line: str, source_id: str) -> None:
        match = _EDGE.match(line)
        if match is None or match[1] not in get_args(EdgeKind):
            raise self.fail(f"unsupported edge {line!r}")
        kind = cast(EdgeKind, match[1])
        if kind != "requires" and not _is_repository_path(
            unquote(match[2].partition("#")[0])
        ):
            raise self.fail(f"edge target {match[2]!r} is not repository-relative")
        self.edges[GraphEdge(source_id, kind, match[2])] = None

    def _note(self, line: str, source_id: str) -> None:
        """Read a generated note; any other note is prose and is skipped."""
        match = _NOTE.match(line)
        if (
            match is None
            or match[1] not in get_args(Status)
            or match[2] not in get_args(EdgeKind)
        ):
            return
        try:
            reference = json.loads(match[4])
        except ValueError as exc:
            raise self.fail("malformed unresolved reference") from exc
        if not isinstance(reference, str):
            raise self.fail("malformed unresolved reference")
        self.unresolved[
            UnresolvedReference(
                source_id,
                cast(EdgeKind, match[2]),
                cast(Status, match[1]),
                int(match[3]),
                reference,
            )
        ] = None

    def _index(self) -> None:
        if self.index is not None:
            raise self.fail("::index is repeated")
        rows = [line.strip() for line in self.body if line.strip()]
        self.index = [row.partition("|")[0].strip() for row in rows]

    def finish(self) -> ObjectGraph:
        if self.fence is not None and (self.block or self.node):
            raise self.fail("a code fence is never closed")
        if self.block is not None:
            raise self.fail(f"::{self.block} from line {self.opened} is never closed")
        if self.node is not None:
            raise self.fail(f"node {self.node.id} is never closed")
        if self.index is not None and sorted(self.index) != sorted(self.nodes):
            different = sorted(set(self.index) ^ set(self.nodes))
            raise ObjectGraphError(
                f"::index and nodes disagree, for example on {different[:3]}"
            )
        return _assemble(self.nodes.values(), self.edges, self.unresolved)
