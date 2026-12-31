"""Developer 3: selective retrieval and per-session delivery tracking."""

from __future__ import annotations

import fnmatch
import hashlib
import math
import re
from collections.abc import MutableMapping, Sequence
from pathlib import Path
from typing import Any, TypedDict

from .models import GraphNode

DEFAULT_BUDGET = 1500
MAX_DEPTH = 2
MAX_EXCERPT_CHARS = 4000
MAX_PREVIEW_CHARS = 240
MAX_SOURCE_BYTES = 1_000_000
MIN_TRUNCATED_TOKENS = 24
MAX_SEARCH_LIMIT = 20
MAX_READ_IDS = 30

ALLOWED_SUFFIXES = {".md", ".markdown", ".py", ".txt", ".rst"}
BLOCKED_DIRS = {
    ".git",
    ".agent-context",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".tox",
}
BLOCKED_NAME_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "id_rsa*",
    "id_ed25519*",
    "credentials*",
    ".netrc",
    ".npmrc",
)
STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "do", "does", "for", "from",
    "how", "i", "in", "is", "it", "me", "my", "of", "on", "or", "our", "should",
    "that", "the", "this", "to", "use", "we", "what", "when", "where", "which",
    "who", "why", "with", "you", "your",
}
_TOK_RE = re.compile(r"[A-Za-z0-9_]+")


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


def estimate_tokens(text: str) -> int:
    """Estimate payload tokens from characters without calling a tokenizer."""
    if not text:
        return 0
    return max(1, math.ceil(len(text) / 4))


def _normalize_term(term: str) -> str:
    term = term.lower()
    if len(term) > 4 and term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 4 and term.endswith("es"):
        return term[:-2]
    if len(term) > 3 and term.endswith("s"):
        return term[:-1]
    return term


def _terms(text: str) -> list[str]:
    return [_normalize_term(tok) for tok in _TOK_RE.findall(text.lower())]


def _query_terms(query: str) -> list[str]:
    seen: dict[str, None] = {}
    for term in _terms(query):
        if term and term not in STOPWORDS and len(term) > 1:
            seen.setdefault(term, None)
    return list(seen)


def _path_str(path: Path) -> str:
    return path.as_posix()


def _collapse_preview(text: str, limit: int = MAX_PREVIEW_CHARS) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _estimate_node_tokens(node: GraphNode) -> int:
    preview_tokens = estimate_tokens(node.preview)
    line_span = max(0, node.end_line - node.start_line + 1)
    return max(1, preview_tokens + line_span * 8)


def _score_node(
    node: GraphNode, query_norm: str, qterms: list[str]
) -> tuple[float, float]:
    id_value = node.id.lower()
    title_value = node.title.lower()
    path_value = node.path.as_posix().lower()
    id_terms = set(_terms(node.id + " " + node.id.replace("-", " ").replace("_", " ")))
    title_terms = set(_terms(node.title))
    path_terms = set(_terms(path_value))
    preview_terms = set(_terms(node.preview[:4000]))
    score = 0.0
    matched = 0
    for term in qterms:
        hit = False
        if term in id_terms:
            score += 3.0
            hit = True
        if term in title_terms:
            score += 4.0
            hit = True
        if term in path_terms:
            score += 1.5
            hit = True
        if term in preview_terms:
            score += 1.0
            hit = True
        if hit:
            matched += 1
    coverage = matched / len(qterms) if qterms else 0.0
    id_norm = " ".join(_terms(node.id.replace("-", " ").replace("_", " ")))
    title_norm = " ".join(_terms(node.title))
    if query_norm:
        if query_norm == id_norm or query_norm == title_norm:
            score += 10.0
        elif query_norm in id_norm or query_norm in title_norm:
            score += 4.0
        elif len(query_norm) >= 4 and query_norm in (
            title_value + " " + path_value + " " + node.preview.lower()
        ):
            score += 2.0
    if score > 0:
        score += coverage * 2.0
    return score, coverage


def search_context(
    nodes: Sequence[GraphNode], query: str, limit: int = 5
) -> list[SearchHit]:
    """Return ranked node summaries without reading source bodies.

    Ranking is deterministic keyword matching over node IDs, titles, paths and
    previews. An empty or unmatched query returns an empty list so the caller
    can fall back to ordinary repository search.
    """
    if not isinstance(query, str) or not query.strip():
        return []
    try:
        limit_int = int(limit)
    except (TypeError, ValueError):
        limit_int = 5
    limit_int = max(1, min(limit_int, MAX_SEARCH_LIMIT))
    qterms = _query_terms(query.strip())
    if not qterms:
        return []
    query_norm = " ".join(qterms)
    scored: list[tuple[float, str, GraphNode]] = []
    for node in nodes:
        score, _coverage = _score_node(node, query_norm, qterms)
        if score > 0:
            scored.append((score, node.id, node))
    scored.sort(key=lambda item: (-item[0], item[1]))
    hits: list[SearchHit] = []
    for _score, _node_id, node in scored[:limit_int]:
        hits.append(
            SearchHit(
                id=node.id,
                path=_path_str(node.path),
                title=node.title,
                preview=_collapse_preview(node.preview),
                estimated_tokens=_estimate_node_tokens(node),
            )
        )
    return hits


def _is_blocked_relative(relative: Path) -> bool:
    if any(part in ("..", "") for part in relative.parts):
        return True
    if any(part.lower() in BLOCKED_DIRS for part in relative.parts):
        return True
    name = relative.name.lower()
    if any(fnmatch.fnmatch(name, pattern) for pattern in BLOCKED_NAME_PATTERNS):
        return True
    return relative.suffix.lower() not in ALLOWED_SUFFIXES


def _validated_source_path(
    repo_root: Path, raw_path: Path | str
) -> tuple[Path, Path] | None:
    raw = str(raw_path).replace("\\", "/").strip()
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return None
    relative = Path(raw)
    if _is_blocked_relative(relative):
        return None
    candidate = (repo_root / relative).resolve(strict=False)
    try:
        if not candidate.is_relative_to(repo_root):
            return None
        resolved_relative = candidate.relative_to(repo_root)
    except (OSError, ValueError):
        return None
    if _is_blocked_relative(resolved_relative):
        return None
    return relative, candidate


def _display_related_path(repo_root: Path, value: Path) -> str:
    if value.is_absolute():
        try:
            return value.resolve().relative_to(repo_root).as_posix()
        except ValueError:
            return value.as_posix()
    return value.as_posix()


def _read_excerpt(
    repo_root: Path, node: GraphNode
) -> tuple[str | None, str | None, str | None, bool]:
    """Return (excerpt, relative_path, omission_reason, bounded_by_max_chars)."""
    validated = _validated_source_path(repo_root, node.path)
    if validated is None:
        return None, _path_str(node.path), "path_blocked", False
    relative, candidate = validated
    relative_str = relative.as_posix()
    if not candidate.exists() or not candidate.is_file():
        return None, relative_str, "source_missing", False
    try:
        if candidate.stat().st_size > MAX_SOURCE_BYTES:
            return None, relative_str, "source_too_large", False
        data = candidate.read_bytes()
    except OSError:
        return None, relative_str, "source_unreadable", False
    if b"\x00" in data:
        return None, relative_str, "source_binary", False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, relative_str, "source_unreadable", False
    expected_hash = (node.source_hash or "").strip().lower()
    actual_hash = _sha256_bytes(data)
    if not expected_hash or actual_hash != expected_hash:
        return None, relative_str, "source_changed", False
    lines = text.splitlines()
    total = len(lines)
    start = node.start_line or 1
    end = node.end_line if node.end_line is not None else start
    if start < 1 or end < start or start > total or end > total:
        return None, relative_str, "line_range_out_of_bounds", False
    selected: list[str] = []
    used_chars = 0
    bounded = False
    for line in lines[start - 1:end]:
        addition = len(line) + (1 if selected else 0)
        if used_chars + addition > MAX_EXCERPT_CHARS:
            remaining = MAX_EXCERPT_CHARS - used_chars
            if remaining > 0 and not selected:
                selected.append(line[:remaining])
            bounded = True
            break
        selected.append(line)
        used_chars += addition
    excerpt = "\n".join(selected).rstrip()
    if not excerpt:
        return None, relative_str, "source_empty", False
    if bounded:
        excerpt += "\n…"
    return excerpt, relative_str, None, bounded


def _normalise_ids(ids: Sequence[str] | str) -> list[str]:
    if isinstance(ids, str):
        raw_items = [ids]
    elif isinstance(ids, Sequence):
        raw_items = [str(item) for item in ids]
    else:
        raw_items = []
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        value = item.strip()
        if value and value not in seen:
            seen.add(value)
            cleaned.append(value)
    return cleaned[:MAX_READ_IDS]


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
    root = Path(repo_root).expanduser().resolve()
    node_by_id = {node.id: node for node in nodes}
    try:
        budget_int = int(budget)
    except (TypeError, ValueError):
        budget_int = DEFAULT_BUDGET
    budget_int = max(0, budget_int)
    force_flag = bool(force)
    requested_ids = _normalise_ids(ids)

    omissions: list[ContextOmission] = []
    excerpts: list[ContextExcerpt] = []
    previously_delivered_ids: list[str] = []
    previously_delivered_set: set[str] = set()
    incomplete = False
    used_tokens = 0

    if not requested_ids:
        return ReadResult(
            excerpts=[],
            omissions=[ContextOmission(id="", path=None, reason="no_ids")],
            previously_delivered_ids=[],
            estimated_tokens=0,
            incomplete=True,
        )

    ordered: list[tuple[GraphNode, str, int]] = []
    emitted: set[str] = set()

    def emit_prerequisites(node: GraphNode, depth: int, ancestors: set[str]) -> None:
        nonlocal incomplete
        for req_id in node.required_ids:
            if req_id in ancestors:
                continue
            if req_id in emitted:
                continue
            target = node_by_id.get(req_id)
            if target is None:
                incomplete = True
                omissions.append(
                    ContextOmission(id=req_id, path=None, reason="missing_prerequisite")
                )
                continue
            if depth + 1 > MAX_DEPTH:
                incomplete = True
                omissions.append(
                    ContextOmission(
                        id=req_id,
                        path=_path_str(target.path),
                        reason="depth_limit",
                    )
                )
                continue
            emit_prerequisites(target, depth + 1, ancestors | {req_id})
            if req_id not in emitted:
                ordered.append((target, "prerequisite", depth + 1))
                emitted.add(req_id)

    for raw_id in requested_ids:
        node = node_by_id.get(raw_id)
        if node is None:
            incomplete = True
            fallback_path: str | None = None
            validated = _validated_source_path(root, raw_id)
            if validated is not None and validated[1].exists():
                fallback_path = validated[0].as_posix()
            omissions.append(
                ContextOmission(id=raw_id, path=fallback_path, reason="unknown_id")
            )
            continue
        emit_prerequisites(node, 0, {node.id})
        if node.id not in emitted:
            ordered.append((node, "requested", 0))
            emitted.add(node.id)

    for node, role, _depth in ordered:
        excerpt_text, relative_path, reason, bounded = _read_excerpt(root, node)
        path_for_result = relative_path or _path_str(node.path)
        if reason is not None or excerpt_text is None:
            incomplete = True
            omissions.append(
                ContextOmission(
                    id=node.id,
                    path=path_for_result,
                    reason=reason or "source_unavailable",
                )
            )
            continue

        full_hash = _sha256_text(excerpt_text)
        if (
            not force_flag
            and delivered is not None
            and delivered.get(node.id) == full_hash
        ):
            if node.id not in previously_delivered_set:
                previously_delivered_set.add(node.id)
                previously_delivered_ids.append(node.id)
            continue

        content_tokens = estimate_tokens(excerpt_text)
        remaining = budget_int - used_tokens
        if remaining <= 0 or content_tokens > remaining:
            if role == "prerequisite":
                incomplete = True
                omissions.append(
                    ContextOmission(id=node.id, path=path_for_result, reason="budget")
                )
                continue
            if remaining < MIN_TRUNCATED_TOKENS:
                incomplete = True
                omissions.append(
                    ContextOmission(id=node.id, path=path_for_result, reason="budget")
                )
                continue
            max_chars = remaining * 4
            truncated = excerpt_text[: max(0, max_chars - 1)].rstrip()
            cut = max(truncated.rfind("\n"), truncated.rfind(" "))
            if cut > max_chars * 0.6:
                truncated = truncated[:cut].rstrip()
            if not truncated:
                truncated = excerpt_text[: max(1, max_chars - 1)].rstrip()
            truncated += "…"
            truncated_tokens = estimate_tokens(truncated)
            while truncated_tokens > remaining and len(truncated) > 1:
                truncated = truncated[:-2].rstrip() + "…"
                truncated_tokens = estimate_tokens(truncated)
            text = truncated
            tokens = truncated_tokens
            incomplete = True
            omissions.append(
                ContextOmission(
                    id=node.id, path=path_for_result, reason="budget_truncated"
                )
            )
        else:
            text = excerpt_text
            tokens = content_tokens
            if bounded:
                incomplete = True
                omissions.append(
                    ContextOmission(
                        id=node.id, path=path_for_result, reason="excerpt_truncated"
                    )
                )

        excerpt = ContextExcerpt(
            id=node.id,
            path=path_for_result,
            text=text,
            required_ids=list(node.required_ids),
            related_paths=[
                _display_related_path(root, related)
                for related in node.related_paths
            ],
        )
        excerpts.append(excerpt)
        used_tokens += tokens
        if delivered is not None:
            delivered[node.id] = _sha256_text(text)

    return ReadResult(
        excerpts=excerpts,
        omissions=omissions,
        previously_delivered_ids=previously_delivered_ids,
        estimated_tokens=used_tokens,
        incomplete=incomplete,
    )
