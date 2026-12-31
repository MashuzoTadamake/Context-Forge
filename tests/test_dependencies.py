from __future__ import annotations

from pathlib import Path

import pytest

from context_engine.dependencies import (
    Reference,
    SourceError,
    analyze_dependencies,
    dependency_cycles,
    extract_imports,
    extract_markdown,
    find_cycles,
    heading_slugs,
    inspect_file,
    load_sources,
    prerequisite_lines,
    resolve_prerequisites,
)
from context_engine.models import GraphNode, PythonImport
from context_engine.objectgraph import create_objectgraph


def analyze(root: Path, files: dict[str, str]) -> list[Reference]:
    """Write files, then analyze exactly those files."""
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    records = [inspect_file(root, Path(name)) for name in files]
    return analyze_dependencies(
        records,
        create_objectgraph(records, repo_root=root).nodes,
        sources=load_sources(records, root),
        repo_root=root,
    )


def summary(edges: list[Reference], source: str) -> list[tuple]:
    return [
        (e.reference, e.status, e.target_path.as_posix() if e.target_path else None)
        for e in edges
        if e.source_path == Path(source)
    ]


def graph_node(node_id: str, *required: str) -> GraphNode:
    return GraphNode(node_id, "markdown", Path("a.md"), node_id, 1, 1, "0" * 64, required)


# --- Python imports ---


def test_basic_and_from_imports_resolve_to_local_files(tmp_path):
    edges = analyze(
        tmp_path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/a.py": "",
            "src/pkg/b.py": "NAME = 1\n",
            "src/pkg/main.py": (
                "import pkg.a\n"
                "from pkg import b\n"
                "from pkg.b import NAME\n"
                "from pkg import VERSION\n"
                "from pkg.b import *\n"
            ),
        },
    )
    assert summary(edges, "src/pkg/main.py") == [
        ("pkg.a", "resolved", "src/pkg/a.py"),
        ("pkg.b", "resolved", "src/pkg/b.py"),
        ("pkg.b", "resolved", "src/pkg/b.py"),
        ("pkg", "resolved", "src/pkg/__init__.py"),
        ("pkg.b", "resolved", "src/pkg/b.py"),
    ]
    assert [e.line for e in edges if e.source_path.name == "main.py"] == [1, 2, 3, 4, 5]
    assert {e.kind for e in edges} == {"import"}


def test_relative_imports(tmp_path):
    edges = analyze(
        tmp_path,
        {
            "pkg/__init__.py": "from . import a\n",
            "pkg/a.py": "",
            "pkg/sub/__init__.py": "",
            "pkg/sub/c.py": (
                "from . import sibling\n"
                "from .. import a\n"
                "from ..a import thing\n"
                "from .missing import x\n"
                "from .... import beyond\n"
            ),
            "pkg/sub/sibling.py": "",
        },
    )
    assert summary(edges, "pkg/__init__.py") == [(".a", "resolved", "pkg/a.py")]
    assert summary(edges, "pkg/sub/c.py") == [
        (".sibling", "resolved", "pkg/sub/sibling.py"),
        ("..a", "resolved", "pkg/a.py"),
        ("..a", "resolved", "pkg/a.py"),
        (".missing", "unresolved", None),
        ("....", "unresolved", None),
    ]


def test_external_packages_are_not_unresolved_local_imports(tmp_path):
    edges = analyze(
        tmp_path,
        {
            "src/pkg/__init__.py": "",
            "src/pkg/a.py": "import os.path\nimport requests\nfrom yaml import load\n",
            "scripts/requests.py": "",
            "scripts/os.py": "",
        },
    )
    assert summary(edges, "src/pkg/a.py") == [
        ("os.path", "external", None),
        # An unrelated script has the same name, so no claim is made.
        ("requests", "ambiguous", None),
        ("yaml", "external", None),
    ]


def test_missing_local_modules_are_unresolved(tmp_path):
    edges = analyze(
        tmp_path,
        {"pkg/__init__.py": "", "pkg/a.py": "import pkg.gone\nfrom pkg.lost import x\n"},
    )
    assert summary(edges, "pkg/a.py") == [
        ("pkg.gone", "unresolved", None),
        ("pkg.lost", "unresolved", None),
    ]


def test_ambiguous_imports_have_no_target(tmp_path):
    edges = analyze(
        tmp_path,
        {
            "one/src/lib/__init__.py": "",
            "two/src/lib/__init__.py": "",
            "tool.py": "import lib\n",
            "one/src/user.py": "import lib\n",
            # A bare directory may share its name with an installed package.
            "alembic/env.py": "from alembic import context\n",
        },
    )
    assert summary(edges, "tool.py") == [("lib", "ambiguous", None)]
    # The importer's own source root settles it.
    assert summary(edges, "one/src/user.py") == [
        ("lib", "resolved", "one/src/lib/__init__.py")
    ]
    assert summary(edges, "alembic/env.py") == [("alembic", "ambiguous", None)]


def test_dynamic_imports_are_unknown(tmp_path):
    source = (
        "import importlib as il\n"
        "from importlib import import_module as load\n"
        "il.import_module('a')\n"
        "load(name)\n"
        "__import__('b')\n"
        "other.import_module('c')\n"
    )
    assert [i for i in extract_imports(source.encode()) if not i.module] == [
        PythonImport(None, 3),
        PythonImport(None, 4),
        PythonImport(None, 5),
    ]
    edges = analyze(tmp_path, {"a.py": source})
    dynamic = [e for e in edges if e.status == "dynamic"]
    assert [(e.line, e.target_path, e.target_id) for e in dynamic] == [
        (3, None, None),
        (4, None, None),
        (5, None, None),
    ]


@pytest.mark.parametrize("source", ["def broken(:\n", "x = 1\0\n", "\tx\n y\n"])
def test_invalid_python_is_reported_without_stopping_analysis(tmp_path, source):
    edges = analyze(tmp_path, {"bad.py": source, "good.py": "import bad\n"})
    (bad,) = [e for e in edges if e.source_path == Path("bad.py")]
    assert bad.status == "invalid"
    assert bad.reference.startswith("cannot parse: ")
    assert summary(edges, "good.py") == [("bad", "resolved", "bad.py")]


def test_analysis_never_executes_repository_code(tmp_path):
    marker = tmp_path / "executed"
    code = f"open({str(marker)!r}, 'w').close()\n"
    analyze(tmp_path, {"evil.py": code, "user.py": "import evil\n"})
    assert not marker.exists()


def test_circular_imports_are_detected(tmp_path):
    edges = analyze(
        tmp_path,
        {
            "a.py": "import b\n",
            "b.py": "import c\n",
            "c.py": "import a\n",
            "d.py": "import a\n",
        },
    )
    assert dependency_cycles(edges, "import") == [("a.py", "b.py", "c.py", "a.py")]
    assert dependency_cycles(edges, "requires") == []


def test_find_cycles_handles_self_loops_and_long_chains():
    chain = {str(n): [str(n + 1)] for n in range(5000)}
    assert find_cycles(chain) == []
    assert find_cycles({"a": ["a"], "b": ["c"], "c": ["b"], "x": ["b"]}) == [
        ("a", "a"),
        ("b", "c", "b"),
    ]


# --- Markdown ---


def test_heading_extraction_with_ranges_and_hierarchy():
    text = (
        "---\ntitle: Front matter\n---\n"
        "# Top `code`\n\nIntro\n\n"
        "## Child\nBody\n```md\n# not a heading\n```\n\n"
        "Setext\n------\n\nEnd\n"
    )
    headings = extract_markdown(text.encode()).headings
    assert [(h.title, h.level, h.start_line, h.end_line) for h in headings] == [
        ("Top code", 1, 4, 6),
        ("Child", 2, 8, 12),
        ("Setext", 2, 14, 17),
    ]
    crlf = extract_markdown(text.replace("\n", "\r\n").encode()).headings
    assert crlf == headings


def test_duplicate_heading_slugs_are_unique():
    assert heading_slugs(["Setup", "Setup", "Setup 1", "Setup", "!!!", "Été & co"]) == [
        "setup",
        "setup-1",
        "setup-1-1",
        "setup-2",
        "section",
        "été--co",
    ]


def test_links_resolve_to_sections_documents_and_source_files(tmp_path):
    (tmp_path / "LICENSE").write_text("text")
    edges = analyze(
        tmp_path,
        {
            "docs/a.md": (
                "# A\n[here](#part) and\n[there](../b%20c.md#Rule)\n"
                "[doc](../b%20c.md) `src/m.py`\n## Part\n"
                "[gone](nope.md) [anchor](../b%20c.md#nope)\n"
                "[license](/LICENSE) [web](https://example.com) [out](../../x.md)\n"
            ),
            "b c.md": "# Rule\ntext\n",
            "src/m.py": "",
        },
    )
    found = [(e.line, e.status, e.source_id, e.target_id) for e in edges if e.kind == "link"]
    assert found == [
        (2, "resolved", "docs/a.md#a", "docs/a.md#part"),
        (3, "resolved", "docs/a.md#a", "b%20c.md#rule"),
        (4, "resolved", "docs/a.md#a", None),
        (4, "resolved", "docs/a.md#a", "src/m.py"),
        (6, "unresolved", "docs/a.md#part", None),
        (6, "unresolved", "docs/a.md#part", None),
        (7, "unindexed", "docs/a.md#part", None),
        (7, "external", "docs/a.md#part", None),
        (7, "unresolved", "docs/a.md#part", None),
    ]
    document = next(e for e in edges if e.line == 4 and e.target_id is None)
    assert document.target_path == Path("b c.md")


def test_only_labelled_links_become_prerequisites(tmp_path):
    edges = analyze(
        tmp_path,
        {
            "a.md": (
                "# A\n"
                "See [plain](b.md#one).\n\n"
                "**Prerequisites:**\n\n- [two](b.md#two)\n- [three](b.md#three)\n\n"
                "Then [four](b.md#four).\n"
            ),
            "b.md": "# One\n# Two\n# Three\n# Four\n",
        },
    )
    assert [(e.kind, e.target_id) for e in edges] == [
        ("link", "b.md#one"),
        ("requires", "b.md#two"),
        ("requires", "b.md#three"),
        ("link", "b.md#four"),
    ]


def test_prerequisite_label_covers_its_wrapped_paragraph():
    lines = ["Requires: a long", "[wrapped](x.md)", "", "[other](y.md)", "It requires: no"]
    assert prerequisite_lines(lines) == {1, 2}


def test_requiring_a_section_includes_its_subsections(tmp_path):
    edges = analyze(
        tmp_path,
        {
            "a.md": "# A\nException: [rules](b.md#rules)\n",
            "b.md": "# Rules\n## Never do this\nbody\n# Unrelated\n",
        },
    )
    assert [e.target_id for e in edges if e.source_path == Path("a.md")] == [
        "b.md#rules",
        "b.md#never-do-this",
    ]


def test_sections_require_the_nearest_parent_that_has_text(tmp_path):
    edges = analyze(
        tmp_path,
        {"a.md": "# Top\nrule\n## Empty\n### Leaf\nx\n# Bare\n## Under bare\ny\n"},
    )
    assert [(e.source_id, e.target_id) for e in edges if e.kind == "requires"] == [
        ("a.md#empty", "a.md#top"),
        ("a.md#leaf", "a.md#top"),
    ]


def test_missing_prerequisite_keeps_the_id_it_asked_for(tmp_path):
    (edge,) = analyze(tmp_path, {"docs/a.md": "# A\nRequires: [x](b.md#Rule)\n"})
    assert (edge.kind, edge.status, edge.target_id) == ("requires", "unresolved", None)
    assert edge.expected_id == "docs/b.md#rule"


def test_changed_sources_and_escaping_paths_are_refused(tmp_path):
    (tmp_path / "repo").mkdir()
    source = tmp_path / "repo" / "a.py"
    source.write_text("x = 1\n")
    record = inspect_file(tmp_path / "repo", Path("a.py"))
    source.write_text("x = 2\n")
    with pytest.raises(SourceError, match="changed"):
        load_sources([record], tmp_path / "repo")
    (tmp_path / "secret.py").write_text("")
    with pytest.raises(SourceError, match="leaves the repository"):
        inspect_file(tmp_path / "repo", Path("../secret.py"))


# --- Prerequisite resolution ---


def test_prerequisites_come_first_and_shared_ones_once():
    nodes = [
        graph_node("top", "left", "right"),
        graph_node("left", "base"),
        graph_node("right", "base"),
        graph_node("base"),
    ]
    result = resolve_prerequisites(nodes, ["top"])
    assert [n.id for n in result.nodes] == ["base", "left", "right", "top"]
    assert result.complete and result.diagnostics == ()


def test_depth_limit_is_reported():
    nodes = [graph_node("a", "b"), graph_node("b", "c"), graph_node("c", "d"), graph_node("d")]
    result = resolve_prerequisites(nodes, ["a"])
    assert [n.id for n in result.nodes] == ["c", "b", "a"]
    assert [(d.code, d.node_id) for d in result.diagnostics] == [("depth_limit", "d")]
    assert not result.complete
    assert resolve_prerequisites(nodes, ["a"], max_depth=3).complete


def test_missing_and_unknown_ids_are_reported():
    result = resolve_prerequisites([graph_node("a", "gone")], ["a", "typo"])
    assert [n.id for n in result.nodes] == ["a"]
    assert [(d.code, d.node_id) for d in result.diagnostics] == [
        ("unknown_id", "typo"),
        ("missing_prerequisite", "gone"),
    ]
    assert not result.complete


def test_prerequisite_cycles_terminate_and_are_reported():
    nodes = [graph_node("a", "b"), graph_node("b", "a")]
    result = resolve_prerequisites(nodes, ["a"])
    assert [n.id for n in result.nodes] == ["b", "a"]
    assert [(d.code, d.message) for d in result.diagnostics] == [("cycle", "a -> b -> a")]
    assert result.complete
