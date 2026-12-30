"""Developer 4: Context Engine's command-line entry point."""

import argparse
from collections.abc import Sequence
from pathlib import Path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="context-engine", description="Local context for AI coding agents."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    descriptions = {
        "plan": "Preview folder organization.",
        "build": "Generate the repository workspace.",
        "serve": "Start the local MCP server.",
    }
    for name, description in descriptions.items():
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument("--repo", type=Path, default=Path("."))

    compare = commands.add_parser("compare", help="Compare Codex benchmark modes.")
    compare.add_argument("--task", type=Path, required=True)

    args = parser.parse_args(argv)
    # TODO: Dispatch to the workspace, server, and evaluation modules.
    parser.exit(1, f"{parser.prog}: {args.command} is not implemented yet.\n")
