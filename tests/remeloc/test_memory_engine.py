import json
import subprocess
from pathlib import Path

import networkx as nx

from remeloc.agent_tasks import decompose_agent_task
from remeloc.compiler import compile_case
from remeloc.initialize import initialize_repository
from remeloc.models import AgentTask, HistoricalCase
from remeloc.post_run import run_post_run
from remeloc.repository import RepoLayout, repo_fingerprint
from remeloc.retrieval import commit_expand, commit_search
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


def _repository(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "ReMeLoc Test")
    (root / "service.py").write_text(
        "def existing():\n    return 'old'\n", encoding="utf-8"
    )
    _git(root, "add", "service.py")
    _git(root, "commit", "-m", "initial service")
    return root


def test_commit_init_indexes_metadata_without_creating_memory(tmp_path: Path) -> None:
    root = _repository(tmp_path)
    layout = RepoLayout(root)
    result = initialize_repository(
        layout, components=["commit-index", "plugin"], commit_limit=50
    )

    assert result["commit_index"]["candidates"] == 1
    assert result["commit_index"]["memories_created"] == 0
    assert (root / ".opencode" / "plugins" / "remeloc.ts").exists()

    store = MemoryStore(layout.database)
    assert store.search_commit_candidates("initial service")
    assert store.list_historical_memories() == []
    assert store.list_structural_memories(repo_fingerprint(root)) == []


def test_one_case_updates_historical_and_multiple_structural_memories(
    tmp_path: Path,
) -> None:
    store = MemoryStore(tmp_path / "memory.sqlite3")
    store.initialize()
    graph = nx.MultiDiGraph()
    graph.add_node("api.py", type="file")
    graph.add_node("api.py:Router", type="class", start_line=1, end_line=20)
    graph.add_node("config.py", type="file")
    graph.add_edge("api.py", "api.py:Router", type="contains")
    graph.add_edge("api.py:Router", "config.py", type="imports")
    patch = """diff --git a/api.py b/api.py
--- a/api.py
+++ b/api.py
@@ -2,1 +2,2 @@
+    plugin = load_plugin()
diff --git a/config.py b/config.py
--- a/config.py
+++ b/config.py
@@ -1,1 +1,2 @@
+PLUGIN_ENABLED = True
"""
    case = HistoricalCase(
        case_id="agent_task:episode:test",
        source_type="agent_task",
        repo_fingerprint="repo-test",
        created_at="2026-01-01T00:00:00+00:00",
        task_text="Add a plugin hook and persistent configuration",
        task_type="feature_request",
        subtype="plugin_extension",
        changed_files=["api.py", "config.py"],
        patch=patch,
        commit_shas=["a" * 40],
    )

    result = compile_case(store=store, case=case, graph=graph)

    assert result.historical_memory_keys == [
        "repo-test:feature_request:plugin_extension"
    ]
    assert len(result.structural_memory_ids) == 2
    memory = store.get_historical_memory(
        "repo-test", "feature_request", "plugin_extension"
    )
    assert memory is not None
    assert "## Practical Strategy" in memory.content
    assert "## Historical Evidence" in memory.content
    owners = {
        item.owner_node_id for item in store.list_structural_memories("repo-test")
    }
    assert owners == {"api.py:Router", "config.py"}


def test_agent_task_with_multiple_commits_becomes_multiple_episodes(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path)
    (root / "service.py").write_text(
        "def existing():\n    return 'new'\n", encoding="utf-8"
    )
    _git(root, "add", "service.py")
    _git(root, "commit", "-m", "change service behavior")
    first = _git(root, "rev-parse", "HEAD")
    (root / "cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    _git(root, "add", "cli.py")
    _git(root, "commit", "-m", "add cli command")
    second = _git(root, "rev-parse", "HEAD")
    fingerprint = repo_fingerprint(root)
    task = AgentTask(
        session_id="ses-multi",
        repo_fingerprint=fingerprint,
        started_at="2026-01-01T00:00:00+00:00",
        ended_at="2026-01-01T01:00:00+00:00",
        title="two tasks",
        messages=[
            {"id": "u1", "role": "user", "text": "Change service behavior"},
            {"id": "u2", "role": "user", "text": "Add a CLI command"},
        ],
        commit_shas=[first, second],
        status="completed",
    )

    episodes = decompose_agent_task(task, root)

    assert len(episodes) == 2
    assert episodes[0].commit_shas == [first]
    assert episodes[1].commit_shas == [second]
    assert episodes[0].changed_files == ["service.py"]
    assert episodes[1].changed_files == ["cli.py"]


def test_post_run_is_silent_idempotent_and_converts_only_expanded_commits(
    tmp_path: Path,
) -> None:
    root = _repository(tmp_path)
    historical_sha = _git(root, "rev-parse", "HEAD")
    layout = RepoLayout(root)
    initialize_repository(layout, components=["commit-index"], commit_limit=50)

    searched = commit_search(layout, "initial service", "ses-post")
    assert searched["candidates"][0]["sha"] == historical_sha
    assert MemoryStore(layout.database).list_historical_memories() == []
    expanded = commit_expand(layout, historical_sha, "ses-post")
    assert expanded["ok"] is True
    assert MemoryStore(layout.database).list_historical_memories() == []

    (root / "service.py").write_text(
        "def existing():\n    return 'old'\n\ndef plugin_hook():\n    return True\n",
        encoding="utf-8",
    )
    _git(root, "add", "service.py")
    _git(root, "commit", "-m", "add plugin hook")
    current_sha = _git(root, "rev-parse", "HEAD")
    patch = _git(root, "show", "--format=", current_sha)
    capture = {
        "session_id": "ses-post",
        "repo_fingerprint": repo_fingerprint(root),
        "started_at": "2026-01-01T00:00:00+00:00",
        "ended_at": "2026-01-01T01:00:00+00:00",
        "title": "Add plugin hook",
        "messages": [
            {"id": "u1", "role": "user", "text": "Add a plugin hook"},
            {"id": "a1", "role": "assistant", "text": "Implemented and committed."},
        ],
        "tool_events": [],
        "diff_snapshots": [{"kind": "unified_patch", "patch": patch}],
        "commit_shas": [current_sha],
        "validation": {"has_error": False, "committed": True},
        "status": "completed",
        "episodes": [],
    }
    capture_path = layout.inbox / "agent-tasks" / "ses-post.json"
    capture_path.parent.mkdir(parents=True, exist_ok=True)
    capture_path.write_text(json.dumps(capture), encoding="utf-8")

    first = run_post_run(layout, capture_path)
    second = run_post_run(layout, capture_path)

    assert first["ok"] is True
    assert len(first["historical_cases"]) == 2
    assert second["skipped"] is True
    assert Path(first["log"]).exists()
    log = json.loads(Path(first["log"]).read_text(encoding="utf-8"))
    assert log["status"] == "completed"
    assert any(item["kind"] == "used_commit_patch" for item in log["reads"])
    store = MemoryStore(layout.database)
    source_types = {
        store.get_historical_case(case_id).source_type
        for case_id in first["historical_cases"]
    }
    assert source_types == {"agent_task", "commit"}
