"""Developer 4: matched Codex runs and independent acceptance checks."""

from pathlib import Path

from .models import BenchmarkResult


def run_comparison(
    task_path: Path, *, runs_dir: Path = Path("runs")
) -> list[BenchmarkResult]:
    """Run an approved task in native, context-only, and full-system modes."""
    # TODO: Isolate each run, capture Codex JSONL, and record actual check outcomes.
    raise NotImplementedError
