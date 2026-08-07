import json
import pickle
import re
import subprocess
from pathlib import Path

import networkx as nx

from remeloc.compiler import classify_task, compile_case
from remeloc.initialize import initialize_repository
from remeloc.models import HistoricalCase
from remeloc.repository import RepoLayout
from remeloc.retrieval import (
    evidence_expand,
    evidence_search,
    graph_relation_search,
    graph_symbol_search,
    memory_get,
)
from remeloc.store import MemoryStore


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


def _layout(tmp_path: Path) -> RepoLayout:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "ReMeLoc Test")
    (root / "service.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    _git(root, "add", "service.py")
    _git(root, "commit", "-m", "initial service")
    layout = RepoLayout(root)
    initialize_repository(layout, components=[])
    return layout


def _case(layout: RepoLayout, *, status: str = "draft") -> HistoricalCase:
    config = json.loads(layout.config.read_text(encoding="utf-8"))
    return HistoricalCase(
        case_id="agent_task:episode:retry-hook",
        source_type="agent_task",
        repo_fingerprint=config["repo_fingerprint"],
        created_at="2026-01-01T00:00:00+00:00",
        task_text="Fix incorrect retry hook handling in the service",
        title="Fix retry hook handling",
        task_type="bug_fix",
        subtype="general",
        changed_files=["service.py"],
        patch_surface=["service.py"],
        patch="diff --git a/service.py b/service.py\n+retry = True\n",
        commit_shas=["a" * 40],
        evidence_quality=0.95 if status == "verified" else 0.75,
        verification_status=status,
    )


def test_classifier_ignores_test_prohibition_in_bug_issue() -> None:
    task = (
        "Fix incorrect retry hook handling when the service is restarted.\n"
        "Do not edit or add tests. Do not stage evaluator files."
    )

    assert classify_task(task) == ("bug_fix", "general")


def test_draft_memory_is_hidden_until_selected_or_verified(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    store = MemoryStore(layout.database)
    draft = _case(layout)
    compile_case(store=store, case=draft)

    hidden = memory_get(layout, "bugfix", "general")
    visible_draft = memory_get(layout, "bug_fix", "general", include_drafts=True)

    assert hidden["found"] is False
    assert hidden["draft_available"] is True
    assert visible_draft["historical_memory"]["status"] == "draft"

    verified = _case(layout, status="verified")
    compile_case(store=store, case=verified)
    promoted = memory_get(layout, "bug_fix", "general")

    assert promoted["found"] is True
    assert promoted["historical_memory"]["status"] == "verified"
    assert "status: verified" in promoted["historical_memory"]["content"]


def test_evidence_search_is_compact_and_expand_is_explicit(tmp_path: Path) -> None:
    layout = _layout(tmp_path)
    store = MemoryStore(layout.database)
    compile_case(store=store, case=_case(layout, status="verified"))

    found = evidence_search(
        layout,
        "retry hook",
        "ses-evidence",
        source_types=["agent_task"],
        task_type="bugfix",
    )

    assert found["returned"] == 1
    assert found["patches_included"] is False
    assert "patch" not in found["results"][0]
    assert found["results"][0]["verification_status"] == "verified"

    expanded = evidence_expand(
        layout,
        found["results"][0]["evidence_id"],
        "ses-evidence",
        max_chars=2000,
    )

    assert expanded["ok"] is True
    assert "+retry = True" in expanded["patch"]
    assert expanded["memory_created"] is True


def test_graph_tools_separate_candidates_from_bounded_relations(
    tmp_path: Path,
) -> None:
    layout = _layout(tmp_path)
    graph = nx.MultiDiGraph()
    graph.add_node("service.py", type="file")
    graph.add_node("service.py:run", type="function", start_line=1, end_line=2)
    graph.add_edge("service.py", "service.py:run", type="contains")
    for index in range(12):
        child = f"consumer_{index}.py:call"
        graph.add_node(child, type="function")
        graph.add_edge("service.py:run", child, type="invokes")
    with layout.graph.open("wb") as handle:
        pickle.dump(graph, handle)

    symbols = graph_symbol_search(layout, "run", limit=3)
    assert symbols["matches"][0]["node_id"] == "service.py:run"
    assert symbols["relations_included"] is False
    assert "relations" not in symbols["matches"][0]

    relations = graph_relation_search(
        layout,
        "service.py:run",
        max_depth=2,
        max_children=2,
        max_chars=2000,
    )
    assert relations["ok"] is True
    assert "10 omitted invokes" in relations["relations"]
    assert len(relations["relations"]) <= 2000


def test_opencode_registry_exposes_exactly_six_restored_tools() -> None:
    source = (
        Path(__file__).parents[2] / "remeloc" / "assets" / "remeloc.ts"
    ).read_text(encoding="utf-8")
    tools = re.findall(r"^      (remeloc_[a-z_]+): tool", source, re.MULTILINE)

    assert tools == [
        "remeloc_classify_task",
        "remeloc_memory_get",
        "remeloc_evidence_search",
        "remeloc_evidence_expand",
        "remeloc_graph_symbol_search",
        "remeloc_graph_relation_search",
    ]
