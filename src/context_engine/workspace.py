"""Developer 1: context map, folder preview, and workspace manifest."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .dependencies import analyze_dependencies
from .models import FileRecord, MarkdownHeading


_DIRECTORY_ROLES = {
    "src": "Python source",
    "doc": "Documentation",
    "docs": "Documentation",
    "test": "Tests",
    "tests": "Tests",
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


def render_context(
    repo_root: Path,
    files: Sequence[FileRecord],
    *,
    conventions: Sequence[str] = (),
    budget: int = 500,
) -> str:
    """Return a grounded Markdown map within an estimated token budget."""
    # TODO: Summarize approved README text, entry points, tests, and conventions.
    raise NotImplementedError


def plan_workspace(files: Sequence[FileRecord]) -> str:
    """Return a Markdown folder preview with reasons and affected references."""
    # TODO: Propose a tree with current and suggested paths without moving files.
    raise NotImplementedError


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
