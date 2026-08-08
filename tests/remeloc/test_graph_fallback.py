from pathlib import Path

from utils.graph.incremental import build_graph, graph_status, update_graph


def test_configurable_direct_file_limit_triggers_safe_full_fallback(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "first.py").write_text("def first():\n    return 1\n", encoding="utf-8")
    (root / "second.py").write_text("def second():\n    return 2\n", encoding="utf-8")
    graph = build_graph(str(root))

    (root / "first.py").write_text("def first():\n    return 10\n", encoding="utf-8")
    (root / "second.py").write_text("def second():\n    return 20\n", encoding="utf-8")
    rebuilt, result = update_graph(
        str(root),
        graph,
        max_direct_files=1,
        reason="test_threshold",
    )

    assert result.mode == "full_fallback"
    assert result.fallback_reason == "direct_file_limit"
    assert result.modified_files == ["first.py", "second.py"]
    assert "return 10" in rebuilt.nodes["first.py:first"]["code"]
    assert "return 20" in rebuilt.nodes["second.py:second"]["code"]


def test_initial_parse_error_is_explicitly_stale(tmp_path: Path) -> None:
    root = tmp_path / "repo-invalid"
    root.mkdir()
    (root / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

    graph = build_graph(str(root))
    status = graph_status(graph, str(root))

    assert graph.nodes["broken.py"]["parse_status"] == "error"
    assert graph.nodes["broken.py"]["stale"] is True
    assert status["state"] == "stale"
    assert status["stale_files"] == ["broken.py"]
