"""Developer 1: context map, folder preview, and workspace manifest."""

import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from html import escape
from pathlib import Path
from textwrap import shorten

from markdown_it import MarkdownIt
from markdown_it.token import Token

from .dependencies import SourceError, analyze_dependencies, hash_bytes, read_repository_file
from .models import DependencyEdge, FileRecord, MarkdownHeading
from .resolve import estimate_tokens


_DIRECTORY_ROLES = {
    "src": "Python source",
    "test": "Tests",
    "tests": "Tests",
    "doc": "Documentation",
    "docs": "Documentation",
    "scripts": "Scripts",
    "tools": "Tooling",
    "examples": "Examples",
}
_ENTRY_POINT_NAMES = {
    "__main__", "main", "cli", "manage", "app", "asgi", "wsgi",
}
_CONVENTION_DOCUMENTS = {
    "agents", "contributing", "conventions", "coding-standards",
    "style-guide", "styleguide",
}
_CONVENTION_HEADINGS = {
    "code style", "coding standards", "contributing", "style guide",
}
_ROOT_DOCUMENTS = {
    "authors", "changelog", "changes", "code-of-conduct", "copying", "governance",
    "index", "license", "licence", "notice", "security", "support", "third-party-notices",
}
_TEST_COMMAND = re.compile(
    r"(?:(?:uv|poetry|pipenv) run )?"
    r"(?:pytest|python(?:3(?:\.\d+)?)? -m (?:pytest|unittest)|tox|nox|make test)"
    r"(?: [\w./:=,-]+)*",
    re.ASCII,
)


@dataclass(frozen=True)
class RepositoryAnalysis:
    """Navigation clues from the inventory and explicitly supplied conventions."""

    directory_roles: tuple[tuple[Path, str], ...]
    entry_points: tuple[Path, ...]
    important_modules: tuple[Path, ...]
    documentation: tuple[Path, ...]
    readmes: tuple[Path, ...]
    tests: tuple[Path, ...]
    conventions: tuple[str, ...]
    convention_sources: tuple[tuple[Path, MarkdownHeading | None], ...]


def _is_test_file(path: Path) -> bool:
    stem = path.stem.lower()
    if stem == "conftest" or stem.startswith("test_") or stem.endswith("_test"):
        return True
    for parent in path.parents:
        name = parent.name.lower()
        if name in {"src", "test", "tests"}:
            return name != "src"
    return False


def analyze_repository(
    files: Sequence[FileRecord], *, conventions: Sequence[str] = ()
) -> RepositoryAnalysis:
    """Identify likely roles without reading or executing source files.

    Entry points are filename-based candidates. Important modules are ranked by
    distinct local importers and README links. Convention sources point to
    inventoried documents or headings; only supplied text is returned as rules.
    """
    directory_contents: dict[Path, set[str]] = defaultdict(set)
    entry_points: list[Path] = []
    modules: set[Path] = set()
    documentation: list[Path] = []
    readmes: set[Path] = set()
    tests: list[Path] = []
    convention_sources: list[tuple[Path, MarkdownHeading | None]] = []

    for record in sorted(files, key=lambda record: record.path.as_posix()):
        path = record.path
        stem = path.stem.lower()
        if record.kind == "markdown":
            role = "Documentation"
            documentation.append(path)
            if stem == "readme" or stem.startswith("readme."):
                readmes.add(path)
            if stem.replace("_", "-") in _CONVENTION_DOCUMENTS:
                convention_sources.append((path, None))
            else:
                for heading in record.headings:
                    title = heading.title.casefold().strip()
                    if title in _CONVENTION_HEADINGS or "conventions" in title.split():
                        convention_sources.append((path, heading))
        elif _is_test_file(path):
            role = "Tests"
            tests.append(path)
        else:
            role = "Python source"
            modules.add(path)
            if stem in _ENTRY_POINT_NAMES:
                entry_points.append(path)

        for parent in path.parents:
            if parent.parts:
                directory_contents[parent].add(role)

    references: dict[Path, set[Path]] = defaultdict(set)
    for edge in analyze_dependencies(files, ()):
        target = edge.target_path
        if target is not None and target in modules and (
            edge.kind == "import" or edge.source_path in readmes
        ):
            references[target].add(edge.source_path)

    return RepositoryAnalysis(
        directory_roles=tuple(
            (path, _DIRECTORY_ROLES.get(path.name.lower(), ", ".join(sorted(roles))))
            for path, roles in sorted(
                directory_contents.items(), key=lambda item: item[0].as_posix()
            )
        ),
        entry_points=tuple(entry_points),
        important_modules=tuple(
            sorted(references, key=lambda path: (-len(references[path]), path.as_posix()))
        ),
        documentation=tuple(documentation),
        readmes=tuple(sorted(readmes, key=Path.as_posix)),
        tests=tuple(tests),
        conventions=tuple(dict.fromkeys(conventions)),
        convention_sources=tuple(convention_sources),
    )


def _document_tokens(repo_root: Path, record: FileRecord) -> list[Token]:
    try:
        data = read_repository_file(repo_root, record.path)
        if hash_bytes(data) == record.source_hash:
            return MarkdownIt("commonmark").parse(data.decode("utf-8-sig"))
    except (SourceError, OSError, RuntimeError, UnicodeDecodeError):
        pass
    return []


def _readme_intro(tokens: Sequence[Token]) -> str:
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and token.tag != "h1":
            break
        if token.type == "paragraph_open" and token.level == 0:
            parts = tokens[index + 1].children or []
            text = "".join(
                " " if child.type in {"softbreak", "hardbreak"} else child.content
                for child in parts
                if child.type in {"text", "code_inline", "softbreak", "hardbreak"}
            ).strip()
            if text and not any(
                child.type == "code_inline" and _TEST_COMMAND.fullmatch(child.content)
                for child in parts
            ):
                return shorten(text, width=220, placeholder="…")
    return ""


def _documented_test_command(tokens: Sequence[Token]) -> str | None:
    for token in tokens:
        if token.type in {"fence", "code_block"} and token.info.strip() in {
            "", "sh", "bash", "shell", "console", "text",
        }:
            candidates = token.content.splitlines()
        elif token.type == "inline":
            candidates = [
                child.content for child in token.children or () if child.type == "code_inline"
            ]
        else:
            continue
        for candidate in candidates:
            command = " ".join(candidate.strip().removeprefix("$ ").split())
            if _TEST_COMMAND.fullmatch(command):
                return command
    return None


def _markdown_text(text: str) -> str:
    return re.sub(r"([\\`*_{}\[\]#])", r"\\\1", escape(" ".join(text.split()), quote=False))


def _code(text: str) -> str:
    fence = "`" * (1 + max((len(run) for run in re.findall(r"`+", text)), default=0))
    return f"{fence} {text} {fence}" if "`" in text else f"`{text}`"


def _paths(paths: Sequence[Path]) -> str:
    return ", ".join(_code(path.as_posix()) for path in paths)


def render_context(
    repo_root: Path,
    files: Sequence[FileRecord],
    *,
    conventions: Sequence[str] = (),
    budget: int = 500,
) -> str:
    """Return a grounded Markdown map within an estimated token budget."""
    if budget <= 0:
        return ""

    analysis = analyze_repository(files, conventions=conventions)
    records = {record.path: record for record in files}
    readme = min(
        analysis.readmes, key=lambda path: (len(path.parts), path.as_posix()), default=None
    )
    docs = sorted(
        (path for path in analysis.documentation if path not in analysis.readmes),
        key=lambda path: (len(path.parts), path.as_posix()),
    )[:3]
    readme_tokens = _document_tokens(repo_root, records[readme]) if readme else []
    title = ""
    if readme and readme_tokens:
        title = next(
            (heading.title for heading in records[readme].headings if heading.level == 1), ""
        )
    intro = _readme_intro(readme_tokens)

    command = _documented_test_command(readme_tokens)
    command_source = readme if command else None
    for path in docs:
        if command:
            break
        command = _documented_test_command(_document_tokens(repo_root, records[path]))
        if command:
            command_source = path

    heading = f"# {_markdown_text(title) or 'Project map'}\n\n"
    if estimate_tokens(heading) > budget:
        heading = "# Project map\n\n"
    if estimate_tokens(heading) > budget:
        return ""

    lines = [
        f"- Purpose ({_paths((readme,))}): {_markdown_text(intro)}"
        if readme and intro else "- Purpose: not stated in the indexed README.",
        "- MCP: Use `search_context` to find node IDs, then `read_context` for selected excerpts and prerequisites.",
    ]
    lines.extend(
        f"- Convention: {_markdown_text(rule)}" for rule in analysis.conventions if rule.strip()
    )
    lines.append(
        f"- Entry points (likely): {_paths(analysis.entry_points[:2])}"
        if analysis.entry_points else "- Entry points: none identified."
    )
    if analysis.important_modules:
        lines.append(f"- Key modules: {_paths(analysis.important_modules[:3])}")
    if analysis.tests:
        lines.append(f"- Tests: {_paths(analysis.tests[:2])}")
    if command and command_source:
        lines.append(f"- Documented test command ({_paths((command_source,))}): {_code(command)}")
    elif analysis.tests:
        lines.append("- Test command: not found in the selected documentation.")
    if readme or docs:
        lines.append(f"- Documentation: {_paths(([readme] if readme else []) + docs)}")

    role_order = {role: index for index, role in enumerate(_DIRECTORY_ROLES.values())}
    directories = sorted(
        analysis.directory_roles,
        key=lambda item: (
            role_order.get(item[1], len(_DIRECTORY_ROLES)),
            len(item[0].parts),
            item[0].as_posix(),
        ),
    )
    seen_roles = set()
    for path, role in directories:
        if role in seen_roles:
            continue
        seen_roles.add(role)
        lines.append(f"- {_paths((path,))}: {role}.")
        if len(seen_roles) == 3:
            break
    if analysis.convention_sources:
        locations = (
            f"{path.as_posix()}:{section.start_line}" if section else path.as_posix()
            for path, section in analysis.convention_sources[:2]
        )
        lines.append("- Project instructions: " + ", ".join(map(_code, locations)))

    context = heading
    for line in lines:
        candidate = context + line + "\n"
        if estimate_tokens(candidate) <= budget:
            context = candidate
    return context.rstrip() + "\n"


def plan_workspace(files: Sequence[FileRecord]) -> str:
    """Preview clear documentation and test groupings from the inventory only."""
    analysis = analyze_repository(files)
    directory_roles = dict(analysis.directory_roles)
    occupied = {record.path for record in files} | set(directory_roles)
    documentation = set(analysis.documentation)
    instructions = {path for path, section in analysis.convention_sources if section is None}
    loose_docs = [
        path for path in analysis.documentation
        if path not in analysis.readmes and path not in instructions
        and path.stem.lower().replace("_", "-") not in _ROOT_DOCUMENTS
    ]
    loose_tests = [path for path in analysis.tests if path.stem.lower() != "conftest"]

    references: dict[Path, list[DependencyEdge]] = defaultdict(list)
    for edge in analyze_dependencies(files, ()):
        if edge.target_path is not None and edge.target_path != edge.source_path:
            references[edge.source_path].append(edge)
            references[edge.target_path].append(edge)

    moves: dict[Path, tuple[Path, str]] = {}
    for paths, area_names, role in (
        (loose_docs, ("docs", "doc"), "documentation"),
        (loose_tests, ("tests", "test"), "tests"),
    ):
        areas: dict[Path, set[Path]] = defaultdict(set)
        for directory in directory_roles:
            if directory.name.lower() in area_names:
                areas[directory.parent].add(directory)
        root_count = sum(not path.parent.parts for path in paths)
        for path in paths:
            if any(part.lower() in area_names for part in path.parts[:-1]):
                continue
            existing = areas[path.parent]
            related_directories = set()
            if role == "documentation":
                for edge in references[path]:
                    other = edge.target_path if edge.source_path == path else edge.source_path
                    if (
                        edge.kind == "link"
                        and other is not None
                        and other in documentation
                        and any(other.is_relative_to(directory) for directory in existing)
                    ):
                        related_directories.add(other.parent)

            if len(related_directories) == 1:
                directory = next(iter(related_directories))
                reason = "Group this document with related pages connected by indexed links."
            elif len(existing) == 1:
                directory = next(iter(existing))
                reason = f"Group loose {role} in the existing {_paths((directory,))} directory."
            elif not existing and not path.parent.parts and root_count >= 2:
                directory = Path(area_names[0])
                if directory in occupied:
                    continue
                reason = f"Group loose root-level {role} in one dedicated directory."
            else:
                continue

            destination = directory / path.name
            if destination not in occupied:
                moves[path] = (destination, reason)
                occupied.add(destination)

    lines = ["# Folder plan", "", "## Current organization", ""]
    if files:
        python_count = len(files) - len(analysis.documentation)
        lines.append(
            f"Inventory: {python_count} Python files ({len(analysis.tests)} in test locations)"
            f" and {len(analysis.documentation)} Markdown files."
        )
        for path, role in analysis.directory_roles:
            if len(path.parts) == 1:
                lines.append(f"- {_paths((path,))}: {role}.")
    else:
        lines.append("No Python or Markdown files in the inventory.")

    lines.extend(("", "## Recommended directory structure", ""))
    if not moves:
        lines.append("Keep the current layout. No clear improvement was found in the inventory.")
        return "\n".join(lines) + "\n"

    destinations: dict[Path, list[Path]] = defaultdict(list)
    for destination, _ in moves.values():
        destinations[destination.parent].append(Path(destination.name))
    for directory, names in sorted(destinations.items(), key=lambda item: item[0].as_posix()):
        status = "existing" if directory in directory_roles else "new"
        lines.append(f"- {_code(directory.as_posix() + '/')} ({status})")
        for name in sorted(names, key=Path.as_posix):
            lines.append(f"  - {_paths((name,))}")

    lines.extend(("", "## Proposed changes and affected references", ""))
    for path, (destination, reason) in sorted(moves.items(), key=lambda item: item[0].as_posix()):
        lines.append(f"- {_paths((path,))} → {_paths((destination,))}. {reason}")
        affected = set()
        for edge in references[path]:
            kind = "Python import" if edge.kind == "import" else "Markdown link"
            affected.add(
                f"  - {kind} {_code(edge.reference)} in {_paths((edge.source_path,))}."
            )
        lines.extend(sorted(affected) or ["  - No resolved imports or Markdown links found."])
    lines.extend(("", "Reference impact is based on resolved imports and Markdown links in the inventory."))
    return "\n".join(lines) + "\n"


def write_workspace(
    repo_root: Path,
    files: Sequence[FileRecord],
    graph_text: str,
    *,
    output_dir: Path = Path(".agent-context"),
    conventions: Sequence[str] = (),
) -> Path:
    """Write the four generated files and return the workspace directory."""
    # TODO: Verify ownership, write the artifacts, and record paths, hashes, and version.
    raise NotImplementedError
