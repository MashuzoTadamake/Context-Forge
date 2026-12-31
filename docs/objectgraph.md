# ObjectGraph and dependency engine

`dependencies.py` finds relationships by static analysis. `objectgraph.py` turns
them into `workspace.og` and reads that file back. Repository code is parsed with
`ast` and never imported or executed.

```python
graph = create_objectgraph(files, repo_root=repo)   # files: list[FileRecord]
write_objectgraph(graph, workspace / "workspace.og")

graph = load_objectgraph(workspace / "workspace.og")
graph.prerequisites(["docs/retries.md#retryable-responses"]).nodes
```

**Pass `repo_root` when building.** `FileRecord` holds link targets but not the
text around them. Without the sources there are no previews, and a link labelled
"Required prerequisite" stays an ordinary link.

## Public interface

### `objectgraph.py`

| Name | Returns | Errors |
|---|---|---|
| `build_objectgraph(files, *, repo_root=None)` | `.og` text | As `create_objectgraph` |
| `create_objectgraph(files, *, repo_root=None)` | `ObjectGraph` | `SourceError` if a file differs from its record; `ValueError` for duplicate or non-relative paths |
| `serialize_objectgraph(graph)` | Deterministic `.og` text | |
| `write_objectgraph(graph, path)` | `None` | `FileExistsError` if the existing file was not generated here |
| `parse_objectgraph(text)` | `ObjectGraph` | `ObjectGraphError`, with a line number where possible |
| `load_objectgraph(path)` | `ObjectGraph` | `ObjectGraphError`, or `OSError` if unreadable |
| `read_objectgraph(path)` | `list[GraphNode]` | As `load_objectgraph` |
| `check_source(repo_root, node)` | Why the source is stale, or `None` | |

`ObjectGraph` holds `nodes`, `edges`, and `unresolved`. Its methods are
`node(id)`, `edges_from(id, kind)`, `edges_to(id, kind)`,
`prerequisites(ids, max_depth=2)`, `cycles(kind)`, `diagnostics()`,
`source_reference(id, repo_root=None)`, and `stale_nodes(repo_root)`.
`source_reference` checks the hash only when given `repo_root`, and then raises
`SourceError` instead of returning an outdated location.

A file with no `.og` tags raises `UnsupportedFormatError`. That is both an
`ObjectGraphError` and a `NotImplementedError`, because the server switches to its
reader for older graph files on `NotImplementedError`.

### `dependencies.py`

| Name | Purpose |
|---|---|
| `analyze_dependencies(files, nodes, *, sources=None, repo_root=None)` | Returns `Reference` values: `DependencyEdge` plus `line`, `status`, and `expected_id` |
| `load_sources(files, repo_root)` | Reads the inventoried files and verifies their hashes |
| `inspect_file(repo_root, path)` | Builds one `FileRecord`. It does not decide what is tracked or safe to index |
| `extract_imports(data)`, `extract_markdown(data)` | Extract from raw bytes |
| `resolve_prerequisites(nodes, ids, *, max_depth=2)` | Returns a `Resolution`: ordered nodes and diagnostics |
| `dependency_cycles(edges, kind)`, `find_cycles(graph)` | Return cycles such as `("a", "b", "a")` |

## Graph schema

There is one node per Markdown heading and per Python module. Text above the first
heading, or a document without headings, gets a node whose ID is the file path.

| Field | `GraphNode` | In `workspace.og` |
|---|---|---|
| ID | `id` | `id`: the path, plus `#slug` for a heading |
| Kind | `kind` | `kind`: `markdown` or `python` |
| Relative path | `path` | `path` |
| Heading or symbol | `title` | `title` |
| Line range | `start_line`, `end_line` | `lines=5-9`, one-based and inclusive; `1-0` for an empty file |
| Source hash | `source_hash` | `source_hash`: SHA-256 of the raw bytes |
| Required IDs | `required_ids` | `requires` edges |
| Related paths | `related_paths` | `import` and `link` edges |
| Preview | `preview` | `::summary`, at most 240 characters |

Slugs follow GitHub's anchor style, with `-1`, `-2` for duplicates. Characters in a
path that would break an unquoted ID are percent-encoded in the ID. Source bodies
stay in the repository.

| Edge | Meaning | Followed when resolving |
|---|---|---|
| `requires` | Confirmed prerequisite | Yes |
| `import` | Python import of a local module | No |
| `link` | Markdown link, or a code span naming an indexed file | No |

### What counts as a prerequisite

- A section requires its nearest parent heading that has text of its own.
- Links are required when their paragraph or list item starts with one of these
  labels and a colon: `Required prerequisite`, `Prerequisite`, `Requires`,
  `Depends on`, or `Exception` (plurals work for the nouns). If nothing follows the
  label, it covers the list below it.
- Requiring a section includes its subsections. Requiring a document includes all
  of its sections.

A required target that does not exist stays in `required_ids`, so retrieval reports
`missing_prerequisite`.

### Reference status

| Status | Meaning |
|---|---|
| `resolved` | The target is in the inventory |
| `external` | URL, standard library, or third-party package |
| `unindexed` | The file exists but is not in the inventory |
| `unresolved` | A local target that does not exist |
| `ambiguous` | Several plausible targets, or a local name that may be an installed package |
| `dynamic` | `import_module` or `__import__` call |
| `invalid` | The file is not valid Python |

The graph records everything except `resolved` and ordinary `external` references in
the source node's `::note` block. Line numbers for resolved references are available
from `analyze_dependencies`, not from the graph.

Imports are matched against the repository root, `src` directories, the directory
above each package, and `FileRecord.module_name`. Other `sys.path` changes are not
modelled. `from package import name` resolves to the package when `name` is not a
submodule; whether that attribute exists is not checked.

## Supported `.og` subset

The syntax follows the grammar in Appendix A of the
[ObjectGraph paper](https://arxiv.org/abs/2604.27820v2). This is a subset, and **full
format compatibility is not claimed**.

- **Written:** `::meta`, `::index`, and `::node` with `::summary`, `::edges`, and
  `::note`.
- **Read:** the above, plus quoted attributes, `::end # comment`, code fences, `raw`
  blocks, and backslash-escaped tags. Unknown attributes and other content blocks are
  skipped.
- **Rejected:** `<-` and `<>` arrows, conditional edges, other edge labels, implicit
  nodes made from plain Markdown headings, and nodes without `kind`, `path`, `lines`,
  and `source_hash`.

Known gaps:

- `import` and `link` are not among the paper's core edge labels. It allows a document
  to declare more, but the grammar does not show how, so they are undeclared.
- Our heading IDs contain `#`, which the paper uses in edge targets to separate a file
  from a node ID. Another reader may take them for cross-file references.
- [Hachi](https://github.com/OpenGigantic/hachi) uses an earlier dialect that puts a
  bare ID in `::node[...]`, so its parser treats our whole attribute list as the node
  name. This comes from reading its source; the graph has not been run through it.

[`examples/workspace.og`](../examples/workspace.og) is the graph of
`tests/fixtures/sample_repo`. Its hashes are for LF line endings. Git on Windows may
check files out with CRLF, and those files then count as changed.
