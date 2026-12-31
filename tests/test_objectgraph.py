from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from context_engine.dependencies import SourceError, inspect_file
from context_engine.objectgraph import (
    GraphEdge,
    ObjectGraph,
    ObjectGraphError,
    UnresolvedReference,
    UnsupportedFormatError,
    build_objectgraph,
    create_objectgraph,
    load_objectgraph,
    parse_objectgraph,
    read_objectgraph,
    serialize_objectgraph,
    write_objectgraph,
)
from context_engine.resolve import read_context, search_context

SAMPLE_REPO = Path(__file__).parent / "fixtures" / "sample_repo"
EXAMPLE = Path(__file__).parents[1] / "examples" / "workspace.og"
RETRY = "docs/retries.md#retryable-responses"
CAP = "docs/retries.md#upload-retry-policy"
KEY = "docs/idempotency.md#idempotency-key"
HASH = "a" * 64


def inventory(root: Path):
    paths = sorted(p for p in root.rglob("*") if p.suffix in (".py", ".md"))
    return [inspect_file(root, path.relative_to(root)) for path in paths]


@pytest.fixture
def repo(tmp_path) -> Path:
    """Copy the fixture with LF endings, whatever Git checked out."""
    root = tmp_path / "repo"
    for path in SAMPLE_REPO.rglob("*"):
        if path.suffix in (".py", ".md"):
            target = root / path.relative_to(SAMPLE_REPO)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    return root


@pytest.fixture
def graph(repo) -> ObjectGraph:
    return create_objectgraph(inventory(repo), repo_root=repo)


def node_text(attributes: str = "", body: str = "") -> str:
    head = f"id=a.md#a kind=markdown path=a.md lines=1-2 source_hash={HASH}"
    return f"::node[{head}{attributes}]\n{body}::end\n"


# --- Generation ---


def test_one_node_per_heading_and_module_with_source_references(graph):
    assert [node.id for node in graph.nodes] == [
        "README.md#sample-upload-client",
        "docs/idempotency.md#upload-request-safety",
        KEY,
        CAP,
        RETRY,
        "src/uploads/__init__.py",
        "src/uploads/client.py",
        "src/uploads/http.py",
        "tests/test_uploads.py",
    ]
    retry = graph.node(RETRY)
    assert (retry.kind, retry.title) == ("markdown", "Retryable responses")
    assert (retry.path, retry.start_line, retry.end_line) == (Path("docs/retries.md"), 5, 9)
    assert retry.preview.startswith("Retry only HTTP 429")
    assert "Defines upload." in graph.node("src/uploads/client.py").preview


def test_retry_rule_requires_its_parent_and_the_cross_file_rule(graph):
    assert graph.node(RETRY).required_ids == (CAP, KEY)
    result = graph.prerequisites([RETRY])
    assert [node.id for node in result.nodes] == [CAP, KEY, RETRY]
    assert result.complete


def test_imports_and_links_are_related_but_not_required(graph):
    client = graph.node("src/uploads/client.py")
    assert client.required_ids == ()
    assert client.related_paths == (Path("src/uploads/http.py"),)
    assert graph.edges_from(client.id) == (
        GraphEdge(client.id, "import", "src/uploads/http.py"),
    )
    assert GraphEdge("README.md#sample-upload-client", "link", client.id) in graph.edges_to(
        client.id
    )


def test_without_repo_root_prerequisites_are_not_guessed(repo):
    graph = create_objectgraph(inventory(repo))
    assert graph.node(RETRY).required_ids == (CAP,)
    assert Path("docs/idempotency.md") in graph.node(RETRY).related_paths
    assert graph.node(RETRY).preview == ""


def test_output_is_deterministic_and_ids_survive_edits(repo):
    files = inventory(repo)
    before = build_objectgraph(files, repo_root=repo)
    assert build_objectgraph(files[::-1], repo_root=repo) == before
    path = repo / "docs" / "retries.md"
    path.write_text("Preface\n\n" + path.read_text(), newline="\n")
    after = create_objectgraph(inventory(repo), repo_root=repo)
    assert after.node(RETRY).start_line == 7
    # Text above the first heading gets a node of its own.
    assert after.node("docs/retries.md").preview == "Preface"


def test_documents_without_headings_and_empty_files_have_nodes(tmp_path):
    (tmp_path / "notes.md").write_text("Just text\n")
    (tmp_path / "empty.py").write_text("")
    graph = create_objectgraph(inventory(tmp_path), repo_root=tmp_path)
    assert [(n.id, n.start_line, n.end_line) for n in graph.nodes] == [
        ("empty.py", 1, 0),
        ("notes.md", 1, 1),
    ]
    assert parse_objectgraph(serialize_objectgraph(graph)) == graph


def test_invalid_inventories_are_rejected(repo):
    record = inventory(repo)[0]
    with pytest.raises(ValueError, match="twice"):
        create_objectgraph([record, record])
    with pytest.raises(ValueError, match="repository-relative"):
        create_objectgraph([replace(record, path=Path("../x.md"))])


# --- Round trip ---


def test_serialized_graph_reads_back_equal(graph, tmp_path):
    path = tmp_path / "workspace.og"
    write_objectgraph(graph, path)
    assert load_objectgraph(path) == graph
    assert read_objectgraph(path) == list(graph.nodes)
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    assert load_objectgraph(path) == graph


def test_hostile_text_survives_a_round_trip(tmp_path):
    (tmp_path / "b [1], c.md").write_text(
        '# A "quoted" \\ ] title\n'
        "::end\n::node[id=injected]\n```\n::end\n```\n"
        "[bad\\nlink](<no pe.md>)\n\n# A | b, c\n\\::end\n",
        newline="\n",
    )
    graph = create_objectgraph(inventory(tmp_path), repo_root=tmp_path)
    assert len(graph.nodes) == 2
    assert graph.nodes[0].id == "b%20%5B1%5D%2C%20c.md#a-quoted---title"
    assert graph.nodes[0].preview.startswith("::end ::node[id=injected]")
    assert parse_objectgraph(serialize_objectgraph(graph)) == graph


def test_unresolved_references_stay_visible(tmp_path):
    (tmp_path / "a.py").write_text("import json\nfrom .gone import x\n__import__('y')\n")
    (tmp_path / "a.md").write_text("# A\nRequires: [rule](rules.md#cap)\n")
    graph = create_objectgraph(inventory(tmp_path), repo_root=tmp_path)
    assert graph.unresolved == (
        UnresolvedReference("a.md#a", "requires", "unresolved", 2, "rules.md#cap"),
        UnresolvedReference("a.py", "import", "unresolved", 2, ".gone"),
        UnresolvedReference("a.py", "import", "dynamic", 3, "dynamic import"),
    )
    assert parse_objectgraph(serialize_objectgraph(graph)) == graph


def test_missing_prerequisites_reach_diagnostics_and_retrieval(tmp_path):
    (tmp_path / "a.md").write_text("# A\nRequires: [rule](rules.md#cap)\n")
    graph = create_objectgraph(inventory(tmp_path), repo_root=tmp_path)
    assert [(d.code, d.node_id) for d in graph.diagnostics()] == [
        ("missing_prerequisite", "rules.md#cap")
    ]
    assert not graph.prerequisites(["a.md#a"]).complete
    result = read_context(tmp_path, graph.nodes, ["a.md#a"])
    assert result["incomplete"]
    assert result["omissions"][0]["reason"] == "missing_prerequisite"


def test_prerequisite_cycles_across_files(tmp_path):
    (tmp_path / "a.md").write_text("# A\nRequires: [b](b.md#b)\n")
    (tmp_path / "b.md").write_text("# B\nRequires: [a](a.md#a)\n")
    graph = create_objectgraph(inventory(tmp_path), repo_root=tmp_path)
    assert graph.cycles() == [("a.md#a", "b.md#b", "a.md#a")]
    assert [n.id for n in graph.prerequisites(["a.md#a"]).nodes] == ["b.md#b", "a.md#a"]


def test_generated_graph_works_with_search_and_read(graph, repo):
    nodes = parse_objectgraph(serialize_objectgraph(graph)).nodes
    assert search_context(nodes, "retryable responses")[0]["id"] == RETRY
    result = read_context(repo, nodes, [RETRY])
    assert [item["id"] for item in result["excerpts"]] == [CAP, KEY, RETRY]
    assert not result["incomplete"]


# --- Lookup and staleness ---


def test_lookup_of_unknown_id(graph):
    with pytest.raises(KeyError):
        graph.node("nope")


def test_changed_and_missing_sources_are_identified(graph, repo):
    assert graph.stale_nodes(repo) == {}
    reference = graph.source_reference(KEY, repo_root=repo)
    lines = (repo / reference.path).read_text().splitlines()
    assert lines[reference.start_line - 1] == "## Idempotency key"
    assert reference.end_line == len(lines)

    with (repo / "docs" / "idempotency.md").open("a") as file:
        file.write("New rule\n")
    (repo / "src" / "uploads" / "http.py").unlink()
    stale = graph.stale_nodes(repo)
    assert set(stale) == {
        KEY,
        "docs/idempotency.md#upload-request-safety",
        "src/uploads/http.py",
    }
    assert "changed since it was indexed" in stale[KEY]
    with pytest.raises(SourceError, match="changed"):
        graph.source_reference(KEY, repo_root=repo)


def test_write_does_not_replace_a_file_it_did_not_generate(graph, tmp_path):
    path = tmp_path / "workspace.og"
    write_objectgraph(graph, path)
    write_objectgraph(graph, path)
    path.write_text("my notes")
    with pytest.raises(FileExistsError):
        write_objectgraph(graph, path)
    assert path.read_text() == "my notes"


# --- Malformed and foreign input ---


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("::end\n", "line 1: ::end without"),
        (node_text()[: -len("::end\n")], "never closed"),
        (node_text(body="::edges\n"), "never closed"),
        (node_text() + node_text(), "defined twice"),
        (node_text(body=node_text()), "::node inside node"),
        (node_text(body="::summary\n::edges\n"), "::edges inside ::summary"),
        ("::summary\n::end\n", "not allowed here"),
        ("::node[id=a\n::end\n", "malformed ::node tag"),
        ("::node[id=a.md]\n::end\n", "missing the kind"),
        (node_text(' title="open'), "malformed attributes"),
        (node_text(" id=b"), "repeated"),
        (node_text().replace("lines=1-2", "lines=2-1"), "invalid line range"),
        (node_text().replace("lines=1-2", "lines=0-2"), "invalid line range"),
        (node_text().replace("path=a.md", "path=../a.md"), "not repository-relative"),
        (node_text().replace("path=a.md", "path=C:/a.md"), "not repository-relative"),
        (node_text().replace(HASH, "abc"), "SHA-256"),
        (node_text().replace("kind=markdown", "kind=ruby"), "unknown node kind"),
        (node_text(body="::edges\nnonsense\n::end\n"), "unsupported edge"),
        (node_text(body="::edges\n->[:precedes] b\n::end\n"), "unsupported edge"),
        (node_text(body="::edges\n->[:link] ../../b\n::end\n"), "repository-relative"),
        (node_text(body="::note\ndynamic import line 1: {\n::end\n"), "malformed unres"),
        (node_text(body="```\n"), "fence is never closed"),
        ("::index\nother | concept\n::end\n" + node_text(), "disagree"),
        ("stray\n" + node_text(), "outside a node"),
    ],
)
def test_malformed_graphs_are_rejected(text, message):
    with pytest.raises(ObjectGraphError, match=message) as error:
        parse_objectgraph(text)
    assert not isinstance(error.value, UnsupportedFormatError)


def test_binary_and_other_formats(tmp_path):
    path = tmp_path / "workspace.og"
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ObjectGraphError, match="UTF-8"):
        read_objectgraph(path)
    # server._load_nodes switches to its own reader on NotImplementedError.
    path.write_text("node a.md path=a.md lines=1-2\n")
    with pytest.raises(NotImplementedError):
        read_objectgraph(path)
    assert parse_objectgraph("") == ObjectGraph(())


def test_unknown_attributes_blocks_and_fenced_tags_are_tolerated():
    body = (
        "::steps\n1. Run\n```\n::end\n```\n::end\n"
        "::code[raw]\n```\n::end\nProse with ::end inside it\n"
        "::edges\n->[:requires] b.md#b\n::end # edges\n"
    )
    (node,) = parse_objectgraph(node_text(" confidence=0.9 entry title='T'", body)).nodes
    assert (node.title, node.required_ids) == ("T", ("b.md#b",))


def test_example_graph_is_current(graph):
    text = EXAMPLE.read_bytes().replace(b"\r\n", b"\n").decode("utf-8")
    assert text == serialize_objectgraph(graph)
