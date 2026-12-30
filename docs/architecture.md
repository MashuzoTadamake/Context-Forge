# Architecture

The planned CLI orchestrates the modules below. Scanning and folder planning
are read-only; the graph and resolver point to existing files.

| Handoff | Interface |
|---|---|
| Repository → inventory | `scan.scan_repository(repo_root, roots=...)` returns `FileRecord` values for approved, tracked Python and Markdown files. |
| Inventory → workspace | `workspace.render_context` and `workspace.plan_workspace` return Markdown. `write_workspace(repo_root, files, graph_text)` writes `context.md`, `folder-plan.md`, `workspace.og`, and `manifest.json` under `.agent-context/` by default. |
| Inventory → graph | `objectgraph.build_objectgraph(files)` creates nodes and uses `dependencies.analyze_dependencies(files, nodes)` to classify references. `objectgraph.read_objectgraph(path)` returns `GraphNode` values. |
| Graph → Codex | `server.serve(repo_root)` exposes `search_context(query, limit=5)` and `read_context(ids, budget=1500, force=False)` over stdio. The server owns session state; `resolve` ranks nodes and retrieves excerpts. |
| Approved task → report | `evaluate.run_comparison(task_path)` returns observed `BenchmarkResult` values; `report.render_report(results)` returns Markdown. |

## Data conventions

- Paths on shared models are relative to the repository root. Use POSIX
  separators when serializing paths and SHA-256 hex digests of source bytes
  for `source_hash`. Source ranges are one-based and inclusive for non-empty
  content; a Markdown heading's range stops before the next heading.
- IDs are stable across builds: use a file path for a Python module and a
  path with a heading slug for Markdown, adding a suffix for duplicates.
  `requires` edges connect node IDs; ordinary links and imports contribute
  related paths. Keep unresolved references visible without traversing them.
- The resolver checks that a source is still approved and matches its indexed
  hash. Return prerequisites first, bound traversal to two edges, and mark the
  response incomplete when required content is missing or over budget. Use
  the session's delivered hashes for deduplication when session identity is
  known; `force=True` bypasses that check.
- A folder suggestion never changes an active source path. Refuse to write
  into an existing workspace without a recognized manifest. Keep source bodies
  in the original files and exclude generated artifacts, secrets, and private
  logs from the index.
- Benchmark the same task and checks in native, context-only, and full modes.
  Keep payload estimates separate from actual Codex usage. Report missing
  usage as unknown and flag timeouts and infrastructure failures.
