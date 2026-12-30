"""Developer 4: Markdown reporting for observed benchmark results."""

from collections.abc import Sequence

from .models import BenchmarkResult


def render_report(results: Sequence[BenchmarkResult]) -> str:
    """Report outcomes, timings, and token comparisons where usage is known."""
    # TODO: Apply the comparison rules in lastestidea.md, including failed runs.
    raise NotImplementedError
