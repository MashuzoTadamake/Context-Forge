"""Developer 1: read-only repository inventory."""

import os
import subprocess
from collections.abc import Sequence
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath

from .dependencies import SourceError, inspect_file
from .models import FileRecord
from .resolve import BLOCKED_DIRS, BLOCKED_NAME_PATTERNS


_EXCLUDED_DIRS = BLOCKED_DIRS | {
    ".cache", ".nox", ".secrets", "cache", "caches", "env", "logs",
    "private", "private-exports", "private_exports", "runs", "secrets",
}
_EXCLUDED_NAMES = BLOCKED_NAME_PATTERNS + (
    "api_keys.*", "passwords.*", "secret.*", "secrets.*", "tokens.*",
)


def _approved_path(path: Path) -> bool:
    return (
        not path.is_absolute()
        and ".." not in path.parts
        and path.suffix.lower() in {".py", ".md", ".markdown"}
        and "\\" not in path.as_posix()
        and not PureWindowsPath(path).drive
        and not any(ord(char) < 32 for char in path.as_posix())
        and not any(part.lower() in _EXCLUDED_DIRS for part in path.parts[:-1])
        and not any(
            fnmatchcase(part.lower(), pattern)
            for part in path.parts
            for pattern in _EXCLUDED_NAMES
        )
    )


def scan_repository(
    repo_root: Path, *, roots: Sequence[Path] = ()
) -> list[FileRecord]:
    """Return tracked Python and Markdown records in path order.

    Roots select repository-relative files or subtrees; an empty selection
    means the whole repo. Missing, unreadable, binary, and symlinked files
    are skipped.
    """
    for root in roots:
        if root.is_absolute() or PureWindowsPath(root).drive or ".." in root.parts:
            raise ValueError(f"scan root must be repository-relative: {root}")

    repo_root = repo_root.resolve()
    tracked = subprocess.run(
        ["git", "ls-files", "--cached", "-z"],
        cwd=repo_root,
        check=True,
        stdout=subprocess.PIPE,
    ).stdout
    files: list[FileRecord] = []
    for name in sorted(set(os.fsdecode(tracked).split("\0")) - {""}):
        path = Path(name)
        if roots and not any(path.is_relative_to(root) for root in roots):
            continue
        if not _approved_path(path):
            continue
        candidate = repo_root / path
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError):
            continue
        try:
            if resolved != candidate or not candidate.is_file():
                continue
            if b"\0" in candidate.read_bytes():
                continue
            files.append(inspect_file(repo_root, path))
        except (OSError, SourceError):
            continue
    return files
