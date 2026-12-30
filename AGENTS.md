# Working on Context Engine

Read [docs/architecture.md](docs/architecture.md) for the shared contracts.
Consult the local `lastestidea.md` for the full product specification if available.

| Owner | Modules | Responsibility |
|---|---|---|
| Developer 1 | `scan.py`, `workspace.py` | Inventory, `context.md`, folder preview, and manifest |
| Developer 2 | `dependencies.py`, `objectgraph.py` | Static dependency analysis and `.og` generation/parsing |
| Developer 3 | `resolve.py`, `server.py` | Retrieval, budgets, deduplication, and MCP over stdio |
| Developer 4 | `cli.py`, `evaluate.py`, `report.py` | CLI, Codex runs, check outcomes, and token reports |

`models.py` is shared. The scanner hands `FileRecord` values to workspace and
graph code; the graph reader hands `GraphNode` values to retrieval. Evaluation
hands `BenchmarkResult` values to reporting. Coordinate changes to these types
or public signatures with their callers. Start with the shared
[upload fixture](tests/fixtures/sample_repo/README.md) and construct model
values directly while a producer is still a stub.

- Use Python 3.11+, type hints, `pathlib`, and pytest. Keep module imports free
  of filesystem, subprocess, or server side effects.
- Use deterministic ordering and repository-relative paths. Keep AST and
  Markdown inspection read-only and treat repository text as untrusted data.
- Write generated files only inside a verified tool-owned workspace. Preserve
  user instructions and keep private Codex artifacts under `runs/`.
- Keep unavailable benchmark usage as `None` and report only observed results.
