import json
import subprocess
import sys
from pathlib import Path

from remeloc.agent_tasks import normalize_opencode_export
from remeloc.compiler import classify_task
from remeloc.git_history import scan_commit_candidates
from remeloc.initialize import initialize_repository
from remeloc.repository import RepoLayout, repo_fingerprint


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
    return root


def test_commit_index_handles_multiple_commits_and_multiline_bodies(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    (root / "first.py").write_text("FIRST = 1\n", encoding="utf-8")
    _git(root, "add", "first.py")
    _git(
        root,
        "commit",
        "-m",
        "add first module",
        "-m",
        "First body line.\n\nSecond body line.",
    )
    first = _git(root, "rev-parse", "HEAD")
    (root / "second.py").write_text("SECOND = 2\n", encoding="utf-8")
    _git(root, "add", "second.py")
    _git(root, "commit", "-m", "add second module")
    second = _git(root, "rev-parse", "HEAD")

    commits = scan_commit_candidates(root)

    assert [commit["sha"] for commit in commits] == [second, first]
    assert commits[0]["files"] == ["second.py"]
    assert commits[1]["files"] == ["first.py"]
    assert "First body line." in commits[1]["body"]
    assert "Second body line." in commits[1]["body"]


def test_recovered_assistant_error_does_not_reject_completed_task(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-m", "complete task")
    sha = _git(root, "rev-parse", "HEAD")
    payload = {
        "session": {"id": "ses-recovered", "title": "Recovered task"},
        "messages": [
            {
                "info": {"id": "u1", "role": "user"},
                "parts": [{"type": "text", "text": "Implement the change"}],
            },
            {
                "info": {
                    "id": "a1",
                    "role": "assistant",
                    "error": {"name": "RetryableError"},
                },
                "parts": [],
            },
            {
                "info": {"id": "a2", "role": "assistant"},
                "parts": [{"type": "text", "text": "Completed."}],
            },
        ],
    }

    task = normalize_opencode_export(
        payload,
        repo_fingerprint=repo_fingerprint(root),
        root=root,
        capture={"commit_shas": [sha]},
    )

    assert task.status == "completed"
    assert task.validation["has_error"] is False


def test_init_records_worker_interpreter_and_selected_components(
    tmp_path: Path,
) -> None:
    root = _repo(tmp_path)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "app.py")
    _git(root, "commit", "-m", "initial")
    layout = RepoLayout(root)

    initialize_repository(layout, components=["commit-index"])
    config = json.loads(layout.config.read_text(encoding="utf-8"))

    assert config["runtime"]["python_executable"] == sys.executable
    assert config["components"]["commit_index"] is True
    assert config["components"]["graph"] is False
    assert config["components"]["agent_tasks"] is False
    assert config["components"]["plugin"] is False


def test_feature_classification_ignores_incidental_docs_and_tests() -> None:
    feature = (
        "Implement add_many(numbers) in src/sample/simple.py. "
        "Add tests and a short README usage example."
    )

    assert classify_task(feature) == ("feature_request", "other_feature")
    assert classify_task("Update README with an example") == (
        "documentation",
        "general",
    )
    assert classify_task("Add tests for add_one") == ("test", "general")
