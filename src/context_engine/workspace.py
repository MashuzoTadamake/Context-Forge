"""Developer 1: context map, folder preview, and workspace manifest."""

from collections.abc import Sequence
from pathlib import Path

from .models import FileRecord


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
