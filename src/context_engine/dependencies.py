"""Developer 2: static dependency analysis.

Everything here inspects text. Repository modules are parsed with ``ast`` and
are never imported or executed. See docs/objectgraph.md for the rules.
"""

from __future__ import annotations

import ast
import hashlib
import posixpath
import re
import sys
import warnings
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Literal
from urllib.parse import unquote

from markdown_it import MarkdownIt

from .models import (
    DependencyEdge,
    FileRecord,
    GraphNode,
    MarkdownHeading,
    MarkdownLink,
    PythonImport,
)

MAX_DEPTH = 2

Status = Literal[
    "resolved",  # the target is in the inventory
    "external",  # a URL, the standard library, or a third-party package
    "unindexed",  # an existing repository file that is not in the inventory
    "unresolved",  # a local target that does not exist
    "ambiguous",  # more than one plausible target
    "dynamic",  # computed at run time, so statically unknown
    "invalid",  # the source file is not valid Python
]


class SourceError(ValueError):
    """A source is missing, outside the repository, or not what was indexed."""


@dataclass(frozen=True)
class Reference(DependencyEdge):
    """A ``DependencyEdge`` with its source line and resolution status.

    ``expected_id`` names the node a broken ``requires`` reference asked for,
    so that the missing prerequisite can still be reported by ID.
    """

    line: int = 0
    status: Status = "resolved"
    expected_id: str | None = None


# --- IDs and hashes ---------------------------------------------------------


def encode_path(path: Path | str) -> str:
    """Return a POSIX path that is safe as an unquoted .og identifier."""
    text = path.as_posix() if isinstance(path, Path) else path
    return re.sub(
        r"[\s\x00-\x1f\"'\[\]|,%#\\]",
        lambda match: "".join(f"%{byte:02X}" for byte in match[0].encode("utf-8")),
        text,
    )


def heading_slugs(titles: Iterable[str]) -> list[str]:
    """Return GitHub-style anchors in order, suffixing duplicates with -1, -2..."""
    used: dict[str, int] = {}
    slugs = []
    for title in titles:
        base = re.sub(r"[^\w\- ]", "", title.strip().lower()).replace(" ", "-")
        base = slug = base or "section"
        while slug in used:
            used[base] += 1
            slug = f"{base}-{used[base]}"
        used[slug] = 0
        slugs.append(slug)
    return slugs


def hash_bytes(data: bytes) -> str:
    """Return the project's source hash: a SHA-256 hex digest of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def read_repository_file(repo_root: Path, path: Path) -> bytes:
    """Read a repository-relative file, refusing paths that leave the root."""
    root = repo_root.resolve()
    target = (root / path).resolve()
    if path.is_absolute() or not target.is_relative_to(root):
        raise SourceError(f"{path.as_posix()}: path leaves the repository")
    try:
        return target.read_bytes()
    except OSError as exc:
        raise SourceError(f"{path.as_posix()}: cannot read source ({exc})") from exc


def load_sources(files: Sequence[FileRecord], repo_root: Path) -> dict[Path, bytes]:
    """Read every inventoried file, raising ``SourceError`` if one has changed."""
    sources = {}
    for record in files:
        data = read_repository_file(repo_root, record.path)
        if hash_bytes(data) != record.source_hash:
            raise SourceError(f"{record.path.as_posix()}: changed since it was scanned")
        sources[record.path] = data
    return sources


def source_lines(data: bytes) -> list[str]:
    """Split source into lines numbered the way Markdown and AST lines are."""
    text = data.decode("utf-8-sig", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


# --- Extraction -------------------------------------------------------------


def parse_python(data: bytes) -> tuple[ast.Module | None, str | None, int]:
    """Parse Python without running it. Return (tree, error, error_line)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return ast.parse(data), None, 0
    except SyntaxError as exc:
        return None, exc.msg or "invalid syntax", exc.lineno or 1
    except (ValueError, RecursionError, MemoryError) as exc:
        return None, str(exc) or type(exc).__name__, 1


def extract_imports(data: bytes) -> tuple[PythonImport, ...]:
    """Return imports in line order; invalid Python yields none.

    ``import_module`` and ``__import__`` calls become a ``PythonImport`` with
    no module or names, even when their argument is a literal.
    """
    tree, _, _ = parse_python(data)
    if tree is None:
        return ()
    imports: list[PythonImport] = []
    importlib_names, loader_names = {"importlib"}, {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(PythonImport(alias.name, node.lineno))
                if alias.name == "importlib" and alias.asname:
                    importlib_names.add(alias.asname)
        elif isinstance(node, ast.ImportFrom):
            names = tuple(alias.name for alias in node.names)
            imports.append(PythonImport(node.module, node.lineno, names, node.level))
            if node.module == "importlib" and not node.level:
                loader_names.update(
                    alias.asname or alias.name
                    for alias in node.names
                    if alias.name == "import_module"
                )
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (isinstance(func, ast.Name) and func.id in loader_names) or (
            isinstance(func, ast.Attribute)
            and func.attr == "import_module"
            and isinstance(func.value, ast.Name)
            and func.value.id in importlib_names
        ):
            imports.append(PythonImport(None, node.lineno))
    return tuple(
        sorted(imports, key=lambda i: (i.line, i.level, i.module or "", i.names))
    )


@dataclass(frozen=True)
class MarkdownStructure:
    headings: tuple[MarkdownHeading, ...]
    links: tuple[MarkdownLink, ...]
    code_spans: tuple[MarkdownLink, ...]  # possible file mentions such as `src/a.py`


def extract_markdown(data: bytes) -> MarkdownStructure:
    """Return headings with one-based ranges, plus links and inline code spans.

    A heading's range stops before the next heading, without trailing blank
    lines. YAML front matter, code fences, and images are ignored.
    """
    lines = source_lines(data)
    body = list(lines)
    if body[0].rstrip() == "---":
        for index, line in enumerate(body[1:], 1):
            if line.rstrip() in ("---", "..."):
                body[: index + 1] = [""] * (index + 1)
                break

    starts: list[tuple[str, int, int]] = []
    links: list[MarkdownLink] = []
    spans: list[MarkdownLink] = []
    tokens = MarkdownIt("commonmark").parse("\n".join(body))
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.level == 0 and token.map:
            children = tokens[index + 1].children or []
            title = "".join(
                " " if child.type in ("softbreak", "hardbreak") else child.content
                for child in children
                if child.type != "html_inline"
            )
            starts.append((title.strip(), int(token.tag[1:]), token.map[0] + 1))
        if token.type == "inline" and token.map:
            line = token.map[0] + 1
            for child in token.children or []:
                if child.type in ("softbreak", "hardbreak"):
                    line += 1
                elif child.type == "link_open":
                    links.append(MarkdownLink(str(child.attrGet("href") or ""), line))
                elif child.type == "code_inline":
                    spans.append(MarkdownLink(child.content, line))

    headings = []
    for index, (title, level, start) in enumerate(starts):
        end = starts[index + 1][2] - 1 if index + 1 < len(starts) else len(lines)
        while end > start and not lines[end - 1].strip():
            end -= 1
        headings.append(MarkdownHeading(title, level, start, end))
    return MarkdownStructure(tuple(headings), tuple(links), tuple(spans))


def inspect_file(repo_root: Path, path: Path) -> FileRecord:
    """Build the inventory record for one approved Python or Markdown file.

    This does not decide which files are tracked or safe to index; that is the
    scanner's job. It exists so the graph can be built from explicit paths.
    """
    data = read_repository_file(repo_root, path)
    line_count = len(data.decode("utf-8-sig", errors="replace").splitlines())
    suffix = path.suffix.lower()
    if suffix == ".py":
        parts = _module_parts(path)
        if "src" in parts[:-1]:
            parts = parts[len(parts) - parts[::-1].index("src") :]
        return FileRecord(
            path,
            "python",
            hash_bytes(data),
            line_count,
            module_name=".".join(parts) or None,
            imports=extract_imports(data),
        )
    if suffix in (".md", ".markdown"):
        structure = extract_markdown(data)
        return FileRecord(
            path,
            "markdown",
            hash_bytes(data),
            line_count,
            headings=structure.headings,
            links=structure.links,
        )
    raise ValueError(f"{path.as_posix()}: expected a Python or Markdown file")


# --- Python imports ---------------------------------------------------------


def _module_parts(path: Path) -> tuple[str, ...]:
    parts = path.with_suffix("").parts
    return parts[:-1] if parts[-1] == "__init__" else parts


class _ImportResolver:
    """Map import names to inventoried files without consulting sys.path."""

    def __init__(self, files: Sequence[FileRecord]) -> None:
        self.paths = {PurePosixPath(f.path.as_posix()): f.path for f in files}
        # Module name -> {directory that must be on sys.path: file}.
        self.modules: dict[str, dict[PurePosixPath, Path]] = {}
        self.namespaces: set[str] = set()
        for record in files:
            self._add(record)

    def _add(self, record: FileRecord) -> None:
        path = PurePosixPath(record.path.as_posix())
        parts = _module_parts(record.path)
        # Candidate roots: the repository, each `src`, and the directory above
        # the outermost package that contains this file.
        roots = {PurePosixPath(".")}
        for index, part in enumerate(path.parent.parts, 1):
            if part == "src":
                roots.add(PurePosixPath(*path.parts[:index]))
        package = path.parent
        while package.parts and package / "__init__.py" in self.paths:
            package = package.parent
        roots.add(package)
        named = tuple((record.module_name or "").split("."))
        if record.module_name and parts[-len(named) :] == named:
            roots.add(PurePosixPath(*parts[: len(parts) - len(named)]))

        for root in roots:
            name_parts = parts[len(root.parts) :]
            if not name_parts or not all(part.isidentifier() for part in name_parts):
                continue
            by_root = self.modules.setdefault(".".join(name_parts), {})
            # A package wins over a module of the same name, as it does in Python.
            if root not in by_root or path.name == "__init__.py":
                by_root[root] = record.path
            for length in range(1, len(name_parts)):
                self.namespaces.add(".".join(name_parts[:length]))

    def _lookup(self, name: str, importer: PurePosixPath) -> tuple[list[Path], bool]:
        """Return the candidate files for a name and whether a root is plausible.

        The nearest source root that encloses the importer wins. The repository
        root encloses everything, so it does not win over a `src` directory.
        """
        here = importer.parent
        top = PurePosixPath(".")
        by_root = self.modules.get(name, {})
        enclosing = [r for r in by_root if r != top and (r == here or r in here.parents)]
        if enclosing:
            return [by_root[max(enclosing, key=lambda root: len(root.parts))]], True
        plausible = {path for r, path in by_root.items() if r == top or r.name == "src"}
        if plausible:
            return sorted(plausible), True
        return sorted(set(by_root.values())), False

    def absolute(
        self, name: str, importer: PurePosixPath
    ) -> tuple[Status, Path | None]:
        """Classify an absolute module name and find its file."""
        top = name.partition(".")[0]
        paths, plausible = self._lookup(name, importer)
        if top in sys.stdlib_module_names:
            # A nearby file can shadow the standard library, depending on sys.path.
            return ("ambiguous", None) if plausible else ("external", None)
        if len(paths) == 1 and (plausible or "." in name):
            return "resolved", paths[0]
        if paths:
            # Several matches, or `import yaml` next to an unrelated tools/yaml.py.
            return "ambiguous", None
        packages, plausible = self._lookup(top, importer)
        if plausible or any(path.name == "__init__.py" for path in packages):
            return "unresolved", None
        if top in self.namespaces:
            # A bare directory may share its name with an installed package.
            return "ambiguous", None
        return "external", None

    def relative(self, base: PurePosixPath) -> Path | None:
        """Return the file for a module path given without its suffix."""
        for candidate in (base / "__init__.py", base.parent / f"{base.name}.py"):
            if candidate in self.paths:
                return self.paths[candidate]
        return None


def _resolve_import(
    record: FileRecord, item: PythonImport, resolver: _ImportResolver
) -> list[tuple[str, Status, Path | None]]:
    """Return (reference, status, target) for each module an import names."""
    importer = PurePosixPath(record.path.as_posix())
    if item.module is None and not item.names:
        return [("dynamic import", "dynamic", None)]

    prefix = "." * item.level + (item.module or "")
    joiner = "" if prefix.endswith(".") else "."
    names = [name for name in item.names if name != "*"]
    base_dir: PurePosixPath | None = None
    if item.level:
        if item.level > len(importer.parent.parts) + 1:
            return [(prefix, "unresolved", None)]
        base_dir = PurePosixPath(
            *importer.parts[: len(importer.parts) - item.level],
            *(item.module.split(".") if item.module else ()),
        )
        base = resolver.relative(base_dir) if base_dir.parts else None
        base_status: Status = "resolved" if base else "unresolved"
    else:
        base_status, base = resolver.absolute(prefix, importer)

    # `from package import name` may name a submodule or an attribute.
    found: list[tuple[str, Status, Path | None]] = []
    attributes = []
    base_is_module = base is not None and base.name != "__init__.py"
    for name in names:
        if base_dir is not None:
            target = resolver.relative(base_dir / name)
        else:
            status, target = resolver.absolute(f"{prefix}.{name}", importer)
            target = target if status == "resolved" else None
        if target is not None and not base_is_module:
            found.append((f"{prefix}{joiner}{name}", "resolved", target))
        else:
            attributes.append(name)
    if attributes or not names:
        if base is None and item.level and attributes and not item.module:
            # `from . import x` in a directory without __init__.py.
            found += [(f"{prefix}{name}", "unresolved", None) for name in attributes]
        else:
            found.append((prefix, base_status, base))
    return found


# --- Markdown links ---------------------------------------------------------

_LIST_ITEM = re.compile(r"^\s*(?:>\s*)*(?:[-*+]|\d+[.)])\s+")
_PREREQUISITE = re.compile(
    r"^\s*(?:>\s*)*(?:(?:[-*+]|\d+[.)])\s+)?[*_]{0,3}"
    r"(?:required prerequisites?|prerequisites?|requires|depends on|exceptions?)"
    r"[*_]{0,3}\s*:[*_]{0,3}(?P<rest>.*)$",
    re.IGNORECASE,
)


def prerequisite_lines(lines: Sequence[str]) -> set[int]:
    """Return one-based lines whose links are explicitly marked as required.

    A label such as ``Required prerequisite:`` covers the rest of its
    paragraph. A label with nothing after it also covers the list below it.
    """
    marked: set[int] = set()
    mode: Literal["", "paragraph", "list"] = ""
    for number, line in enumerate(lines, 1):
        match = _PREREQUISITE.match(line)
        if match:
            mode = "paragraph" if match["rest"].strip() else "list"
        elif line.lstrip().startswith("#"):
            mode = ""
        elif not line.strip():
            mode = "list" if mode == "list" else ""
        elif _LIST_ITEM.match(line):
            mode = "list" if mode == "list" else ""
        elif mode == "list" and not line[0].isspace() and not lines[number - 2].strip():
            mode = ""
        if mode and line.strip():
            marked.add(number)
    return marked


def _split_destination(record: FileRecord, destination: str) -> tuple[str | None, str]:
    """Return (repository path, fragment); the path is None for a URL."""
    if re.match(r"^(?:[A-Za-z][A-Za-z0-9+.\-]*:|//)", destination):
        return None, ""
    location, _, fragment = destination.partition("#")
    location = unquote(location.partition("?")[0])
    here = record.path.as_posix()
    if not location:
        return here, unquote(fragment)
    base = "" if location.startswith("/") else posixpath.dirname(here)
    return posixpath.normpath(posixpath.join(base, location.lstrip("/"))), unquote(
        fragment
    )


class _MarkdownResolver:
    def __init__(self, files: Sequence[FileRecord], nodes: Sequence[GraphNode]) -> None:
        self.files = {record.path.as_posix(): record for record in files}
        self.nodes: dict[str, list[GraphNode]] = {}
        for node in nodes:
            self.nodes.setdefault(node.path.as_posix(), []).append(node)
        for group in self.nodes.values():
            group.sort(key=lambda node: (node.start_line, node.id))

    def enclosing(self, path: Path, line: int) -> GraphNode | None:
        """Return the node whose section holds a line."""
        found = None
        for node in self.nodes.get(path.as_posix(), []):
            if node.start_line <= line:
                found = node
        return found

    def target(self, path: str, fragment: str) -> tuple[bool, GraphNode | None]:
        """Return (found, node). A whole Markdown document has no single node."""
        record = self.files.get(path)
        if record is None:
            return False, None
        by_id = {node.id: node for node in self.nodes.get(path, [])}
        if record.kind == "python" or not fragment:
            return True, by_id.get(encode_path(path))
        node = by_id.get(f"{encode_path(path)}#{fragment.lower()}")
        return node is not None, node

    def ancestors(self, node: GraphNode) -> list[GraphNode]:
        """Return the headings that contain a section, nearest first."""
        levels = self._levels(node.path)
        level = levels.get(node.start_line)
        if level is None:
            return []
        found = []
        for other in reversed(self.nodes[node.path.as_posix()]):
            other_level = levels.get(other.start_line)
            if (
                other.start_line < node.start_line
                and other_level is not None
                and other_level < level
            ):
                found.append(other)
                level = other_level
        return found

    def subtree(self, path: str, node: GraphNode | None) -> list[GraphNode]:
        """Return a section and its subsections, or a whole document."""
        group = self.nodes.get(path, [])
        if node is None or node.kind == "python" or "#" not in node.id:
            return list(group)
        levels = self._levels(node.path)
        found = [node]
        for other in group[group.index(node) + 1 :]:
            if levels.get(other.start_line, 0) <= levels.get(node.start_line, 0):
                break
            found.append(other)
        return found

    def _levels(self, path: Path) -> dict[int, int]:
        record = self.files[path.as_posix()]
        return {heading.start_line: heading.level for heading in record.headings}


def _parent_edges(
    record: FileRecord, markdown: _MarkdownResolver, lines: list[str] | None
) -> list[Reference]:
    """Make each section require the nearest parent that states something."""
    edges = []
    for node in markdown.nodes.get(record.path.as_posix(), []):
        for parent in markdown.ancestors(node):
            if lines is None:
                has_body = parent.end_line > parent.start_line
            else:
                has_body = bool(
                    section_body(lines[parent.start_line - 1 : parent.end_line])
                )
            if has_body:
                edges.append(
                    Reference(
                        "requires",
                        record.path,
                        "parent section",
                        node.id,
                        parent.path,
                        parent.id,
                        line=node.start_line,
                    )
                )
                break
    return edges


def section_body(lines: Sequence[str]) -> list[str]:
    """Return the non-blank lines below a section's heading."""
    body = [line for line in lines[1:] if line.strip()]
    if lines and not lines[0].lstrip().startswith("#"):
        # A setext heading ends with its underline.
        for index, line in enumerate(body):
            if re.fullmatch(r"\s{0,3}(?:=+|-+)\s*", line):
                return body[index + 1 :]
    return body


def _link_edges(
    record: FileRecord,
    link: MarkdownLink,
    required: bool,
    markdown: _MarkdownResolver,
    repo_root: Path | None,
) -> list[Reference]:
    source = markdown.enclosing(record.path, link.line)
    source_id = source.id if source else None
    kind: Literal["requires", "link"] = "requires" if required else "link"

    def edge(
        status: Status, target: GraphNode | None = None, path: Path | None = None
    ) -> Reference:
        return Reference(
            kind,
            record.path,
            link.destination,
            source_id,
            path,
            target.id if target else None,
            line=link.line,
            status=status,
        )

    path, fragment = _split_destination(record, link.destination)
    if path is None:
        return [edge("external")]
    found, node = markdown.target(path, fragment)
    if not found:
        inside = path != ".." and not path.startswith("../")
        status: Status = "unresolved"
        if inside and path not in markdown.files and repo_root is not None:
            root = repo_root.resolve()
            target = (root / path).resolve()
            if target.is_relative_to(root) and target.exists():
                status = "unindexed"
        expected = encode_path(path)
        if fragment:
            expected += f"#{encode_path(fragment.lower())}"
        return [replace(edge(status), expected_id=expected if required else None)]
    target_path = markdown.files[path].path
    if not required:
        return [edge("resolved", node, target_path)]
    if source and node in markdown.ancestors(source):
        targets = [node]
    else:
        targets = markdown.subtree(path, node)
    return [
        edge("resolved", target, target_path)
        for target in targets
        if target is not None and target.id != source_id
    ]


# --- Analysis ---------------------------------------------------------------

_KIND_ORDER = {"requires": 0, "import": 1, "link": 2}


def analyze_dependencies(
    files: Sequence[FileRecord],
    nodes: Sequence[GraphNode],
    *,
    sources: Mapping[Path, bytes] | None = None,
    repo_root: Path | None = None,
) -> list[DependencyEdge]:
    """Resolve references against the inventory and graph node IDs.

    Every returned edge is a ``Reference``. Without ``sources`` (see
    ``load_sources``) the wording around a link is unknown, so explicitly
    marked prerequisites are reported as plain links. ``repo_root`` only lets
    links to existing, unindexed files be told apart from broken ones.
    """
    sources = sources or {}
    ordered = sorted(files, key=lambda record: record.path.as_posix())
    imports = _ImportResolver([f for f in ordered if f.kind == "python"])
    markdown = _MarkdownResolver(ordered, nodes)
    edges: list[Reference] = []

    for record in ordered:
        data = sources.get(record.path)
        if record.kind == "python":
            node = markdown.enclosing(record.path, 1)
            node_id = node.id if node else None
            if data is not None:
                _, error, line = parse_python(data)
                if error:
                    edges.append(
                        Reference(
                            "import",
                            record.path,
                            f"cannot parse: {error}",
                            node_id,
                            line=line,
                            status="invalid",
                        )
                    )
            for item in record.imports:
                for reference, status, target in _resolve_import(record, item, imports):
                    if target == record.path:
                        continue
                    _, target_node = (
                        markdown.target(target.as_posix(), "")
                        if target
                        else (False, None)
                    )
                    edges.append(
                        Reference(
                            "import",
                            record.path,
                            reference,
                            node_id,
                            target,
                            target_node.id if target_node else None,
                            line=item.line,
                            status=status,
                        )
                    )
            continue

        lines = source_lines(data) if data is not None else None
        edges += _parent_edges(record, markdown, lines)
        required = prerequisite_lines(lines) if lines is not None else set()
        links = list(record.links)
        if data is not None:
            links += _file_mentions(record, extract_markdown(data), markdown)
        for link in links:
            edges += _link_edges(
                record, link, link.line in required, markdown, repo_root
            )

    unique = {
        (e.source_path, e.source_id, e.kind, e.reference, e.target_id, e.line): e
        for e in edges
    }
    # Parent rules share a section's first line, so they sort before its links.
    return sorted(
        unique.values(),
        key=lambda e: (e.source_path.as_posix(), e.line, _KIND_ORDER[e.kind]),
    )


def _file_mentions(
    record: FileRecord, structure: MarkdownStructure, markdown: _MarkdownResolver
) -> list[MarkdownLink]:
    """Turn code spans that exactly name an inventoried file into links."""
    mentions = []
    for span in structure.code_spans:
        name = span.destination.strip()
        if not name.lower().endswith((".py", ".md", ".markdown")):
            continue
        nearby = posixpath.normpath(
            posixpath.join(posixpath.dirname(record.path.as_posix()), name)
        )
        for candidate in (posixpath.normpath(name), nearby):
            if candidate in markdown.files and candidate != record.path.as_posix():
                mentions.append(MarkdownLink(f"/{encode_path(candidate)}", span.line))
                break
    return mentions


# --- Traversal --------------------------------------------------------------


def find_cycles(graph: Mapping[str, Iterable[str]]) -> list[tuple[str, ...]]:
    """Return one cycle for each group of mutually dependent nodes.

    A cycle starts and ends with its smallest ID, e.g. ``("a", "b", "a")``.
    """
    adjacency = {node: sorted(set(targets)) for node, targets in graph.items()}
    cycles = []
    for component in _components(adjacency):
        start = min(component)
        # Breadth-first search gives a shortest path back to the start.
        previous: dict[str, str] = {}
        queue = [start]
        for node in queue:
            for target in adjacency.get(node, []):
                if target == start:
                    path = [start]
                    while node != start:
                        path.append(node)
                        node = previous[node]
                    cycles.append((start, *reversed(path[1:]), start))
                    break
                if target in component and target not in previous:
                    previous[target] = node
                    queue.append(target)
            else:
                continue
            break
    return sorted(cycles)


def _components(adjacency: Mapping[str, Sequence[str]]) -> list[set[str]]:
    """Return strongly connected components (Tarjan's algorithm, iterative)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components = []
    for root in sorted(adjacency):
        if root in index:
            continue
        work = [(root, iter(adjacency[root]))]
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        while work:
            node, targets = work[-1]
            for target in targets:
                if target not in index:
                    index[target] = low[target] = len(index)
                    stack.append(target)
                    on_stack.add(target)
                    work.append((target, iter(adjacency.get(target, ()))))
                    break
                if target in on_stack:
                    low[node] = min(low[node], index[target])
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == index[node]:
                    component: set[str] = set()
                    while node not in component:
                        member = stack.pop()
                        on_stack.discard(member)
                        component.add(member)
                    components.append(component)
    return components


def dependency_cycles(
    edges: Iterable[DependencyEdge], kind: Literal["requires", "import", "link"]
) -> list[tuple[str, ...]]:
    """Return cycles among resolved edges of one kind."""
    graph: dict[str, list[str]] = {}
    for edge in edges:
        if edge.kind == kind and edge.source_id and edge.target_id:
            graph.setdefault(edge.source_id, []).append(edge.target_id)
    return find_cycles(graph)


@dataclass(frozen=True)
class Diagnostic:
    """A problem that a caller must not mistake for a complete answer."""

    code: Literal["unknown_id", "missing_prerequisite", "depth_limit", "cycle"]
    node_id: str
    message: str


@dataclass(frozen=True)
class Resolution:
    """Prerequisites first, then the nodes that need them."""

    nodes: tuple[GraphNode, ...]
    diagnostics: tuple[Diagnostic, ...] = ()

    @property
    def complete(self) -> bool:
        """True unless something required was left out. A cycle omits nothing."""
        return all(item.code == "cycle" for item in self.diagnostics)


def resolve_prerequisites(
    nodes: Sequence[GraphNode], ids: Sequence[str], *, max_depth: int = MAX_DEPTH
) -> Resolution:
    """Order the requested nodes after everything they require.

    Only ``required_ids`` are followed, up to ``max_depth`` edges from a
    requested node. Unknown IDs, missing or too-distant prerequisites, and
    cycles are each reported as a ``Diagnostic``.
    """
    by_id = {node.id: node for node in nodes}
    diagnostics: list[Diagnostic] = []
    depths: dict[str, int] = {}
    for node_id in dict.fromkeys(ids):
        if node_id in by_id:
            depths[node_id] = 0
        else:
            diagnostics.append(
                Diagnostic("unknown_id", node_id, f"no node has the ID {node_id}")
            )

    # Breadth first, so each node is reached by its shortest path.
    queue = list(depths)
    skipped: dict[str, Diagnostic] = {}
    for node_id in queue:
        for required in by_id[node_id].required_ids:
            if required in depths or required in skipped:
                continue
            if required not in by_id:
                skipped[required] = Diagnostic(
                    "missing_prerequisite",
                    required,
                    f"{node_id} requires {required}, which is not in the graph",
                )
            elif depths[node_id] >= max_depth:
                skipped[required] = Diagnostic(
                    "depth_limit",
                    required,
                    f"{node_id} requires {required}, beyond depth {max_depth}",
                )
            else:
                depths[required] = depths[node_id] + 1
                queue.append(required)
    diagnostics += skipped.values()

    # Depth first, so a node is emitted once everything it requires has been.
    ordered: list[GraphNode] = []
    visited: set[str] = set()
    for root in depths:
        if root in visited:
            continue
        visited.add(root)
        work = [(root, iter(by_id[root].required_ids))]
        while work:
            node_id, pending = work[-1]
            for required in pending:
                if required in depths and required not in visited:
                    visited.add(required)
                    work.append((required, iter(by_id[required].required_ids)))
                    break
            else:
                work.pop()
                ordered.append(by_id[node_id])

    included = {
        node_id: [r for r in by_id[node_id].required_ids if r in depths]
        for node_id in depths
    }
    for cycle in find_cycles(included):
        diagnostics.append(Diagnostic("cycle", cycle[0], " -> ".join(cycle)))
    return Resolution(tuple(ordered), tuple(diagnostics))
