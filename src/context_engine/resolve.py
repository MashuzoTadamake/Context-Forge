"""Developer 3: selective retrieval and per-session delivery tracking."""

from collections.abc import MutableMapping, Sequence
from pathlib import Path
from typing import TypedDict

from .models import GraphNode


class SearchHit(TypedDict):
    id: str
    path: str
    title: str
    preview: str
    estimated_tokens: int


class ContextExcerpt(TypedDict):
    id: str
    path: str
    text: str
    required_ids: list[str]
    related_paths: list[str]


class ContextOmission(TypedDict):
    id: str
    path: str | None
    reason: str


class ReadResult(TypedDict):
    excerpts: list[ContextExcerpt]
    omissions: list[ContextOmission]
    previously_delivered_ids: list[str]
    estimated_tokens: int
    incomplete: bool


def search_context(
    nodes: Sequence[GraphNode], query: str, limit: int = 5
) -> list[SearchHit]:
    """Return ranked node summaries without reading source bodies."""
    # TODO: Rank titles, paths, and previews.
    raise NotImplementedError


def read_context(
    repo_root: Path,
    nodes: Sequence[GraphNode],
    ids: Sequence[str],
    budget: int = 1500,
    force: bool = False,
    *,
    delivered: MutableMapping[str, str] | None = None,
) -> ReadResult:
    """Return bounded excerpts, prerequisites first, and report omissions.

    The optional mapping stores node IDs to last-delivered hashes for one
    session. When no session mapping is available, resend the content.
    """
    # TODO: Validate paths and hashes, traverse prerequisites, and track delivery.
    raise NotImplementedError
