import json
import os
import subprocess
from pathlib import Path
from typing import Any

import networkx as nx

from remeloc.repository import (
    RepoLayout,
    build_and_save_graph,
    load_graph,
    read_graph_status,
    update_and_save_graph,
)
from utils.graph.incremental import (
    GRAPH_INDEX_KEY,
    build_graph,
    discover_source_files,
    graph_status,
    update_graph,
)
from utils.graph.models import EdgeType


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "graph@example.com")
    _git(root, "config", "user.name", "Graph Test")
    return root


def _write(root: Path, filename: str, content: str) -> None:
    path = root / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _edge_exists(
    graph: nx.MultiDiGraph,
    source: str,
    target: str,
    edge_type: str,
) -> bool:
    return any(
        attributes.get("type") == edge_type
        for attributes in graph.get_edge_data(source, target, default={}).values()
    )


def _canonical(graph: nx.MultiDiGraph) -> tuple[list[Any], list[Any]]:
    nodes = sorted(
        (
            str(node),
            json.dumps(dict(attributes), sort_keys=True, default=str),
        )
        for node, attributes in graph.nodes(data=True)
    )
    edges = sorted(
        (
            str(source),
            str(target),
            json.dumps(dict(attributes), sort_keys=True, default=str),
        )
        for source, target, attributes in graph.edges(data=True)
    )
    return nodes, edges


def _assert_full_equivalent(root: Path, graph: nx.MultiDiGraph) -> None:
    rebuilt = build_graph(str(root))
    assert _canonical(graph) == _canonical(rebuilt)


def test_discovery_uses_git_scope_skip_dirs_and_source_encoding(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, ".gitignore", "ignored.py\n")
    _write(root, "visible.py", "def visible():\n    return 1\n")
    _write(root, "ignored.py", "def ignored():\n    return 2\n")
    _write(root, ".venv/hidden.py", "def hidden():\n    return 3\n")
    (root / "latin.py").write_bytes(
        b"# -*- coding: latin-1 -*-\ndef greeting():\n    return 'ol\xe1'\n"
    )
    _git(root, "add", ".gitignore", "visible.py", "latin.py")
    _git(root, "add", "-f", ".venv/hidden.py")

    files = discover_source_files(str(root))
    graph = build_graph(str(root))

    assert files == ["latin.py", "visible.py"]
    assert "ignored.py" not in graph
    assert os.path.normpath(".venv/hidden.py") not in graph
    assert "olá" in graph.nodes["latin.py"]["code"]
    assert graph.graph[GRAPH_INDEX_KEY]["format_version"] == 2


def test_modified_file_replaces_owned_nodes_and_reresolves_dependents(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(root, "callee.py", "def helper():\n    return 1\n")
    _write(
        root,
        "consumer.py",
        "from callee import helper\n\ndef run():\n    return helper()\n",
    )
    graph = build_graph(str(root))
    assert _edge_exists(
        graph,
        "consumer.py:run",
        "callee.py:helper",
        EdgeType.INVOKES.value,
    )

    _write(root, "callee.py", "def replacement():\n    return 2\n")
    updated, result = update_graph(
        str(root),
        graph,
        changed_paths=["callee.py"],
        reason="test_modify",
    )

    assert result.mode == "incremental"
    assert result.modified_files == ["callee.py"]
    assert "callee.py:helper" not in updated
    assert "callee.py:replacement" in updated
    assert not any(
        target == "callee.py:helper"
        for _, target in updated.out_edges("consumer.py:run")
    )
    _assert_full_equivalent(root, updated)


def test_added_module_resolves_old_unresolved_import_and_delete_cleans_edges(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    _write(
        root,
        "consumer.py",
        "from missing import helper\n\ndef run():\n    return helper()\n",
    )
    graph = build_graph(str(root))
    assert "missing.py:helper" not in graph

    _write(root, "missing.py", "def helper():\n    return 42\n")
    updated, added = update_graph(
        str(root),
        graph,
        changed_paths=["missing.py"],
        reason="test_add",
    )

    assert added.added_files == ["missing.py"]
    assert "consumer.py" in added.affected_files
    assert _edge_exists(
        updated,
        "consumer.py:run",
        "missing.py:helper",
        EdgeType.INVOKES.value,
    )
    _assert_full_equivalent(root, updated)

    (root / "missing.py").unlink()
    deleted_graph, deleted = update_graph(
        str(root),
        updated,
        changed_paths=["missing.py"],
        reason="test_delete",
    )

    assert deleted.deleted_files == ["missing.py"]
    assert "missing.py:helper" not in deleted_graph
    assert not any(
        target == "missing.py:helper"
        for _, target in deleted_graph.out_edges("consumer.py:run")
    )
    _assert_full_equivalent(root, deleted_graph)


def test_rename_preserves_exact_content_aliases(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, "old_name.py", "def stable_symbol():\n    return 'same'\n")
    graph = build_graph(str(root))

    (root / "old_name.py").rename(root / "new_name.py")
    updated, result = update_graph(
        str(root),
        graph,
        changed_paths=["old_name.py", "new_name.py"],
        reason="test_rename",
        max_direct_files=1,
    )
    aliases = updated.graph[GRAPH_INDEX_KEY]["node_aliases"]

    assert result.mode == "full_fallback"
    assert result.added_files == ["new_name.py"]
    assert result.deleted_files == ["old_name.py"]
    assert aliases["old_name.py"] == "new_name.py"
    assert aliases["old_name.py:stable_symbol"] == "new_name.py:stable_symbol"
    _assert_full_equivalent(root, updated)


def test_syntax_error_keeps_last_known_good_until_recovery(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, "service.py", "def stable():\n    return 1\n")
    _write(root, "helper.py", "def original_helper():\n    return 1\n")
    graph = build_graph(str(root))

    _write(root, "service.py", "def broken(:\n    return 2\n")
    _write(root, "helper.py", "def changed_helper():\n    return 2\n")
    stale_graph, failed = update_graph(
        str(root),
        graph,
        changed_paths=["service.py", "helper.py"],
        reason="test_syntax_error",
        max_direct_files=1,
    )
    status = graph_status(stale_graph, str(root))

    assert failed.stale_files == ["service.py"]
    assert "service.py:stable" in stale_graph
    assert failed.mode == "incremental"
    assert "helper.py:changed_helper" in stale_graph
    assert stale_graph.nodes["service.py"]["stale"] is True
    assert status["state"] == "stale"
    assert status["pending_files"] == []

    _write(root, "service.py", "def recovered():\n    return 3\n")
    recovered_graph, recovered = update_graph(
        str(root),
        stale_graph,
        changed_paths=["service.py"],
        reason="test_recovery",
    )

    assert recovered.stale_files == []
    assert "service.py:stable" not in recovered_graph
    assert "service.py:recovered" in recovered_graph
    assert graph_status(recovered_graph, str(root))["state"] == "fresh"
    _assert_full_equivalent(root, recovered_graph)


def test_noop_sync_and_legacy_graph_fallback(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, "app.py", "def main():\n    return 0\n")
    graph = build_graph(str(root))

    unchanged, noop = update_graph(str(root), graph, reason="test_noop")
    assert unchanged is graph
    assert noop.mode == "noop"
    assert noop.changed is False
    assert noop.revision == 1

    legacy = nx.MultiDiGraph()
    legacy.add_node("obsolete.py", type="file")
    rebuilt, fallback = update_graph(str(root), legacy, reason="test_legacy")
    assert fallback.mode == "full_fallback"
    assert fallback.fallback_reason == "legacy_graph_format"
    assert "app.py:main" in rebuilt


def test_repository_graph_update_is_atomic_logged_and_queryable(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    _write(root, "service.py", "def first():\n    return 1\n")
    layout = RepoLayout(root)

    built = build_and_save_graph(layout)
    assert built["revision"] == 1
    assert not layout.graph_lock.exists()

    _write(root, "service.py", "def second():\n    return 2\n")
    changed = update_and_save_graph(
        layout,
        changed_paths=["service.py"],
        reason="test_repository",
    )
    rebuilt = build_and_save_graph(layout)
    persisted = load_graph(layout)
    log_lines = (
        (layout.logs / "graph-updates.jsonl").read_text(encoding="utf-8").splitlines()
    )

    assert changed["revision"] == 2
    assert rebuilt["revision"] == 3
    assert changed["modified_files"] == ["service.py"]
    assert "service.py:second" in persisted
    assert read_graph_status(layout)["state"] == "fresh"
    assert [json.loads(line)["event"] for line in log_lines] == [
        "graph_build",
        "graph_update",
        "graph_build",
    ]
    assert not layout.graph_lock.exists()
