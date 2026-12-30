"""Developer 1: read-only repository inventory."""

from collections.abc import Sequence
from pathlib import Path

from .models import FileRecord


def scan_repository(
    repo_root: Path, *, roots: Sequence[Path] = ()
) -> list[FileRecord]:
    """Return tracked Python and Markdown records in path order.

    Roots are repository-relative; an empty selection means the whole repo,
    subject to the tracked-file and sensitive-path restrictions.
    """
    # TODO: Enumerate approved tracked paths, hash bytes, and parse AST and Markdown.
    raise NotImplementedError
