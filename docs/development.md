# Developer setup

From the checkout root, using Python 3.11 or newer:

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
context-engine --help
```

The scaffold exposes help for `plan`, `build`, `serve`, and `compare`.
Codex CLI and Git worktrees are needed for integration and evaluation work.
Once `serve` is implemented, the project-specific Codex MCP config should use
the absolute path to `context-engine` as the command and
`["serve", "--repo", "/absolute/path/to/target-repo"]` as its arguments.

## First handoffs

| Owner | Start here |
|---|---|
| Developer 1 | Scan the upload fixture and produce inventory records, a context map, a folder preview, and a manifest. |
| Developer 2 | Start with hand-built inventory records. Verify that the retry section points to both the parent attempt cap and the cross-file idempotency rule. |
| Developer 3 | Start with hand-built graph nodes. Wire up the two MCP tools and exercise prerequisite ordering, budget omissions, and same-session rereads. |
| Developer 4 | Wire up CLI dispatch, define approved tasks under `benchmarks/tasks/` and checks under `benchmarks/checks/`, and capture real `codex exec --json` usage in `runs/`. |

See [architecture.md](architecture.md) for the interfaces. Run package tests
with `python -m pytest` as they are added. The sample repository has its own
tests so it can also be developed in isolation:

```sh
cd tests/fixtures/sample_repo
python -m pytest
```

The fixture has a single-attempt upload client; the linked docs describe
the intended retry behavior. For a tracked-file scan, use the fixture as a
selected root within this checkout once its files are tracked. Put shareable
examples in `examples/` and keep raw responses, patches, and reports from
benchmark runs in `runs/`.
