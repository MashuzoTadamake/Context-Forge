"""Developer 2: ObjectGraph generation and parsing."""

from collections.abc import Sequence
from pathlib import Path

from .models import FileRecord, GraphNode


def build_objectgraph(files: Sequence[FileRecord]) -> str:
    """Build .og text with an index, typed nodes, and explicit prerequisites."""
    # TODO: Index headings/modules, analyze dependencies, and serialize the supported subset.
    raise NotImplementedError


def read_objectgraph(path: Path) -> list[GraphNode]:
    """Load nodes and their prerequisite IDs and related paths from a .og file."""
    # TODO: Parse and validate the supported subset.
    raise NotImplementedError
