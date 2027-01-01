"""Developer 1: context map, folder preview, and workspace manifest."""

import json
import os
import re
import stat
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html import escape
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from textwrap import shorten
from typing import Literal, TypedDict, cast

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
_CONTEXT_BUDGET = 500
_WORKSPACE_OWNER = "context-engine"
_MANIFEST_SCHEMA_VERSION = 1
# Bump when a generator change invalidates artifacts made from the same inputs.
_WORKSPACE_GENERATOR_VERSION = "0.1.0"
_ARTIFACT_NAMES = ("context.md", "folder-plan.md", "workspace.og")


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
    budget: int = _CONTEXT_BUDGET,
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


class _ManifestSource(TypedDict):
    kind: Literal["markdown", "python"]
    sha256: str


class _ManifestSettings(TypedDict):
    conventions: list[str]
    context_budget: int


class _ManifestArtifact(TypedDict):
    sha256: str | None


class WorkspaceManifest(TypedDict):
    owner: str
    schema_version: int
    generator_version: str
    sources: dict[str, _ManifestSource]
    settings: _ManifestSettings
    artifacts: dict[str, _ManifestArtifact]


@dataclass(frozen=True)
class ManifestChanges:
    added: tuple[str, ...]
    modified: tuple[str, ...]
    deleted: tuple[str, ...]
    unchanged: tuple[str, ...]
    context_needs_regeneration: bool


def build_manifest(
    files: Sequence[FileRecord],
    *,
    conventions: Sequence[str] = (),
    budget: int = _CONTEXT_BUDGET,
    artifacts: Mapping[str, str] | None = None,
) -> WorkspaceManifest:
    """Build JSON-ready metadata without reading or writing any files.

    Artifact keys are workspace-relative names. Hashes describe the UTF-8
    payloads supplied by the caller, or are unknown before rendering. The
    manifest does not hash itself.
    """
    sources: dict[str, _ManifestSource] = {}
    for record in sorted(files, key=lambda record: record.path.as_posix()):
        path = record.path
        name = path.as_posix()
        if (
            not path.parts
            or path.is_absolute()
            or PureWindowsPath(path).drive
            or ".." in path.parts
            or "\\" in name
            or any(ord(char) < 32 for char in name)
        ):
            raise ValueError(f"manifest source must be repository-relative: {name!r}")
        if name in sources:
            raise ValueError(f"duplicate manifest source: {name!r}")
        if not re.fullmatch(r"[0-9a-f]{64}", record.source_hash):
            raise ValueError(f"invalid SHA-256 hash for manifest source: {name!r}")
        sources[name] = {"kind": record.kind, "sha256": record.source_hash}

    payloads = artifacts if artifacts is not None else {}
    unknown_artifacts = payloads.keys() - _ARTIFACT_NAMES
    if unknown_artifacts:
        raise ValueError(f"unknown workspace artifacts: {', '.join(sorted(unknown_artifacts))}")

    return {
        "owner": _WORKSPACE_OWNER,
        "schema_version": _MANIFEST_SCHEMA_VERSION,
        "generator_version": _WORKSPACE_GENERATOR_VERSION,
        "sources": sources,
        "settings": {"conventions": list(conventions), "context_budget": budget},
        "artifacts": {
            name: {
                "sha256": hash_bytes(payloads[name].encode("utf-8")) if name in payloads else None
            }
            for name in _ARTIFACT_NAMES
        },
    }


def compare_manifests(
    previous: WorkspaceManifest | None, current: WorkspaceManifest
) -> ManifestChanges:
    """Compare generation inputs before rendering; None means a first build."""
    if current["owner"] != _WORKSPACE_OWNER or (
        previous is not None and previous["owner"] != _WORKSPACE_OWNER
    ):
        raise ValueError("cannot compare manifests owned by another tool")

    old_sources = previous["sources"] if previous is not None else {}
    new_sources = current["sources"]
    added = tuple(sorted(new_sources.keys() - old_sources.keys()))
    deleted = tuple(sorted(old_sources.keys() - new_sources.keys()))
    modified = []
    unchanged = []
    for path in sorted(old_sources.keys() & new_sources.keys()):
        if old_sources[path] == new_sources[path]:
            unchanged.append(path)
        else:
            modified.append(path)

    context_needs_regeneration = (
        previous is None
        or bool(added or modified or deleted)
        or previous["schema_version"] != current["schema_version"]
        or previous["generator_version"] != current["generator_version"]
        or previous["settings"] != current["settings"]
    )
    return ManifestChanges(
        added=added,
        modified=tuple(modified),
        deleted=deleted,
        unchanged=tuple(unchanged),
        context_needs_regeneration=context_needs_regeneration,
    )


def _workspace_path(repo_root: Path, output_dir: Path) -> Path:
    workspace = repo_root / output_dir
    if (
        ".." in output_dir.parts
        or "\\" in output_dir.as_posix()
        or PureWindowsPath(output_dir).drive
        or not workspace.is_relative_to(repo_root)
        or workspace == repo_root
        or any(part.lower() == ".git" for part in workspace.relative_to(repo_root).parts)
        or workspace.resolve() != workspace
    ):
        raise ValueError(f"unsafe workspace path: {output_dir}")
    return workspace


def _read_artifact(path: Path) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError(f"workspace artifact is not a regular file: {path}")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(descriptor)


def _owned_manifest(workspace: Path, data: bytes | None) -> WorkspaceManifest:
    message = f"{workspace}: existing workspace has no recognized manifest; choose another path"
    try:
        manifest = json.loads(data) if data is not None else None
    except ValueError as exc:
        raise FileExistsError(message) from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("owner") != _WORKSPACE_OWNER
        or type(manifest.get("schema_version")) is not int
        or manifest["schema_version"] != _MANIFEST_SCHEMA_VERSION
        or not isinstance(manifest.get("generator_version"), str)
        or not isinstance(manifest.get("sources"), dict)
        or not isinstance(manifest.get("settings"), dict)
        or not isinstance(manifest.get("artifacts"), dict)
    ):
        raise FileExistsError(message)
    artifacts = manifest["artifacts"]
    if set(artifacts) != set(_ARTIFACT_NAMES) or any(
        not isinstance(metadata, dict)
        or not isinstance(metadata.get("sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", metadata["sha256"])
        for metadata in artifacts.values()
    ):
        raise FileExistsError(message)
    return cast(WorkspaceManifest, manifest)


def _write_owned_workspace(
    workspace: Path,
    repo_root: Path,
    files: Sequence[FileRecord],
    graph_text: str,
    conventions: Sequence[str],
) -> None:
    manifest_name = "manifest.json"
    names = (*_ARTIFACT_NAMES, manifest_name)
    relative = workspace.relative_to(repo_root)
    if any(record.path.parent == relative and record.path.name in names for record in files):
        raise ValueError(f"{workspace}: a workspace artifact is also an inventoried source")

    exists = workspace.exists()
    if exists and not workspace.is_dir():
        raise FileExistsError(f"{workspace}: workspace path is not a directory")
    old_manifest = _read_artifact(workspace / manifest_name) if exists else None
    previous = _owned_manifest(workspace, old_manifest) if exists else None
    existing = {
        name: _read_artifact(workspace / name) if exists else None for name in _ARTIFACT_NAMES
    }
    manifest = build_manifest(files, conventions=conventions)
    rebuild = compare_manifests(previous, manifest).context_needs_regeneration
    old_hashes = {
        name: hash_bytes(data) for name, data in existing.items() if data is not None
    }
    owned_hashes = previous["artifacts"] if previous is not None else {}

    payloads = {"workspace.og": graph_text.encode("utf-8")}
    for name in ("context.md", "folder-plan.md"):
        data = existing[name]
        if not rebuild and data is not None and old_hashes[name] == owned_hashes[name]["sha256"]:
            payloads[name] = data
        elif name == "context.md":
            payloads[name] = render_context(repo_root, files, conventions=conventions).encode("utf-8")
        else:
            payloads[name] = plan_workspace(files).encode("utf-8")

    for name, payload in payloads.items():
        if name in old_hashes and existing[name] != payload and (
            old_hashes[name] != owned_hashes[name]["sha256"]
        ):
            raise FileExistsError(f"{workspace / name}: modified since it was generated")
        manifest["artifacts"][name]["sha256"] = hash_bytes(payload)
    payloads[manifest_name] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    existing[manifest_name] = old_manifest
    changed = [name for name in names if existing[name] != payloads[name]]
    if not changed:
        return

    _workspace_path(repo_root, relative)
    workspace.parent.mkdir(parents=True, exist_ok=True)
    staging_parent = workspace if exists else workspace.parent
    with TemporaryDirectory(prefix=".context-engine-", dir=staging_parent) as temp:
        staged = Path(temp) / "artifacts"
        staged.mkdir()
        for name in changed:
            (staged / name).write_bytes(payloads[name])
        _workspace_path(repo_root, relative)
        if exists:
            for name in names:
                if _read_artifact(workspace / name) != existing[name]:
                    raise FileExistsError(f"{workspace / name}: changed during generation")
            for name in changed:
                (staged / name).replace(workspace / name)
        else:
            if workspace.exists() or workspace.is_symlink():
                raise FileExistsError(f"{workspace}: workspace path appeared during generation")
            staged.rename(workspace)


def write_workspace(
    repo_root: Path,
    files: Sequence[FileRecord],
    graph_text: str,
    *,
    output_dir: Path = Path(".agent-context"),
    conventions: Sequence[str] = (),
) -> Path:
    """Safely update generated artifacts and return their absolute directory."""
    from fcntl import LOCK_EX, flock

    root = repo_root.resolve(strict=True)
    # Lock the repository directory so simultaneous builds cannot mix artifacts.
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        flock(descriptor, LOCK_EX)
        workspace = _workspace_path(root, output_dir)
        _write_owned_workspace(workspace, root, files, graph_text, conventions)
        return workspace
    finally:
        os.close(descriptor)
