import subprocess
from pathlib import Path

from remeloc.agent_tasks import decompose_agent_task, normalize_opencode_export
from remeloc.models import AgentTask
from remeloc.repository import repo_fingerprint


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / "api.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "cli.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial")
    return root


def test_distinct_work_units_share_commit_but_receive_only_their_patch(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    (root / "api.py").write_text("VALUE = 2\n", encoding="utf-8")
    (root / "cli.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "implement api and cli requests")
    sha = _git(root, "rev-parse", "HEAD")
    task = AgentTask(
        session_id="ses-one-commit",
        repo_fingerprint=repo_fingerprint(root),
        started_at="2026-01-01T00:00:00+00:00",
        ended_at="2026-01-01T01:00:00+00:00",
        title="API and CLI",
        messages=[
            {"id": "u-api", "role": "user", "text": "Update the API"},
            {"id": "u-cli", "role": "user", "text": "Update the CLI"},
        ],
        tool_events=[
            {
                "id": "t-api",
                "parent_user_message_id": "u-api",
                "changed_path": "api.py",
            },
            {
                "id": "t-cli",
                "parent_user_message_id": "u-cli",
                "changed_path": "cli.py",
            },
        ],
        commit_shas=[sha],
        status="completed",
    )

    episodes = decompose_agent_task(task, root)

    assert len(episodes) == 2
    assert episodes[0].changed_files == ["api.py"]
    assert "b/api.py" in episodes[0].patch
    assert "b/cli.py" not in episodes[0].patch
    assert episodes[1].changed_files == ["cli.py"]
    assert "b/cli.py" in episodes[1].patch
    assert "b/api.py" not in episodes[1].patch


def test_opencode_export_normalizes_conversation_and_tool_trace(tmp_path: Path) -> None:
    root = _repo(tmp_path)
    sha = _git(root, "rev-parse", "HEAD")
    payload = {
        "session": {"id": "ses-export", "title": "Change API"},
        "messages": [
            {
                "info": {
                    "id": "u1",
                    "role": "user",
                    "time": {"created": 1_700_000_000_000},
                },
                "parts": [{"type": "text", "text": "Change the API"}],
            },
            {
                "info": {
                    "id": "a1",
                    "role": "assistant",
                    "parentID": "u1",
                    "time": {
                        "created": 1_700_000_000_100,
                        "completed": 1_700_000_000_200,
                    },
                },
                "parts": [
                    {
                        "type": "tool",
                        "callID": "call1",
                        "tool": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "git commit -m change"},
                            "output": f"[main {sha[:7]}] change",
                        },
                    }
                ],
            },
        ],
    }

    task = normalize_opencode_export(
        payload,
        repo_fingerprint=repo_fingerprint(root),
        root=root,
    )

    assert task.session_id == "ses-export"
    assert task.messages[0]["text"] == "Change the API"
    assert task.tool_events[0]["tool"] == "bash"
    assert task.commit_shas == [sha]
    assert task.status == "completed"
