"""Shared contracts for inventory, graph generation, and benchmark results."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class MarkdownHeading:
    title: str
    level: int
    start_line: int
    end_line: int


@dataclass(frozen=True)
class MarkdownLink:
    destination: str
    line: int


@dataclass(frozen=True)
class PythonImport:
    """One AST import reference.

    For `import x`, module is `x` and names is empty. For `from . import x`,
    module is None, level is 1, and names contains `x`. An unknown dynamic
    import has no module or names and a level of 0.
    """

    module: str | None
    line: int
    names: tuple[str, ...] = ()
    level: int = 0


@dataclass(frozen=True)
class FileRecord:
    path: Path
    kind: Literal["markdown", "python"]
    source_hash: str
    line_count: int
    headings: tuple[MarkdownHeading, ...] = ()
    links: tuple[MarkdownLink, ...] = ()
    module_name: str | None = None
    imports: tuple[PythonImport, ...] = ()


@dataclass(frozen=True)
class GraphNode:
    id: str
    kind: Literal["markdown", "python"]
    path: Path
    title: str
    start_line: int
    end_line: int
    source_hash: str
    required_ids: tuple[str, ...] = ()
    related_paths: tuple[Path, ...] = ()
    preview: str = ""


@dataclass(frozen=True)
class DependencyEdge:
    """An unresolved reference has no target path or ID."""

    kind: Literal["requires", "import", "link"]
    source_path: Path
    reference: str
    source_id: str | None = None
    target_path: Path | None = None
    target_id: str | None = None


@dataclass(frozen=True)
class BenchmarkResult:
    task_id: str
    mode: Literal["native", "context-only", "full"]
    status: Literal["passed", "failed", "timeout", "infrastructure_error"]
    elapsed_seconds: float
    setup_seconds: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    mcp_tool_calls: int | None = None
    critical_rule_missed: bool | None = None
