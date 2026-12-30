"""Developer 3: local MCP server over stdio."""

from pathlib import Path


def serve(repo_root: Path, *, output_dir: Path = Path(".agent-context")) -> None:
    """Load the repository graph and serve search_context and read_context."""
    # TODO: Register the tools with the MCP Python SDK and manage session state.
    raise NotImplementedError
