from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from remeloc.agent_tasks import normalize_opencode_export
from remeloc.compiler import classify_task, structural_memories_from_case
from remeloc.git_history import scan_commit_candidates
from remeloc.models import HistoricalCase
from remeloc.post_run import run_post_run
from remeloc.repository import RepoLayout, default_config
from remeloc.retrieval import commit_confirm, commit_expand
from remeloc.store import MemoryStore


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout.strip()


class TemporaryRepository(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        git(self.root, "init")
        git(self.root, "config", "user.name", "ReMeLoc Test")
        git(self.root, "config", "user.email", "remeloc@example.test")
        source = self.root / "WebDavService.ets"
        source.write_text(
            "export function lengthOf(value: string) { return value.length }\n",
            encoding="utf-8",
        )
        git(self.root, "add", "WebDavService.ets")
        git(self.root, "commit", "-m", "initial implementation")
        self.base_sha = git(self.root, "rev-parse", "HEAD")
        source.write_text(
            "export function lengthOf(value: string) { return new TextEncoder().encode(value).length }\n",
            encoding="utf-8",
        )
        git(self.root, "add", "WebDavService.ets")
        git(self.root, "commit", "-m", "fix WebDAV UTF-8 byte length")
        self.fix_sha = git(self.root, "rev-parse", "HEAD")
        self.layout = RepoLayout(self.root)
        self.layout.create()
        config = default_config(self.root)
        config["repo_fingerprint"] = "test-repository"
        self.layout.config.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()


class ClassificationTests(TemporaryRepository):
    def test_chinese_failure_question_is_bug_fix(self) -> None:
        self.assertEqual(
            classify_task("为什么memory构建失败，请你详细检查并分析原因"),
            ("bug_fix", "general"),
        )

    def test_capture_classification_wins_and_old_tool_output_is_recovered(self) -> None:
        export = {
            "session": {"id": "session-classification", "title": "task"},
            "messages": [
                {
                    "info": {"id": "u1", "role": "user"},
                    "parts": [{"type": "text", "text": "memory task"}],
                }
            ],
        }
        direct = normalize_opencode_export(
            export,
            repo_fingerprint="test-repository",
            root=self.root,
            capture={
                "commit_shas": [self.fix_sha],
                "classification": {
                    "task_type": "bug_fix",
                    "subtype": "general",
                    "source": "session_tool",
                },
            },
        )
        self.assertEqual(direct.classification["task_type"], "bug_fix")

        recovered = normalize_opencode_export(
            {**export, "session": {"id": "session-legacy", "title": "task"}},
            repo_fingerprint="test-repository",
            root=self.root,
            capture={
                "commit_shas": [self.fix_sha],
                "tool_events": [
                    {
                        "tool": "remeloc_classify_task",
                        "input": {"problemStatement": "Fix WebDAV UTF-8 chunk parsing"},
                    },
                    {
                        "tool": "remeloc_get_experience",
                        "input": {"taskType": "bug_fix", "subtype": "general"},
                    },
                ],
            },
        )
        self.assertEqual(recovered.classification["task_type"], "bug_fix")
        self.assertEqual(recovered.classification["source"], "session_tool_input")
        self.assertEqual(recovered.task_summary, "Fix WebDAV UTF-8 chunk parsing")


class PostRunTests(TemporaryRepository):
    def capture_file(self) -> Path:
        path = self.layout.inbox / "session-post-run.json"
        payload = {
            "session_id": "session-post-run",
            "repo_fingerprint": "test-repository",
            "started_at": "2026-08-14T00:00:00+00:00",
            "ended_at": "2026-08-14T00:05:00+00:00",
            "title": "修复 WebDAV chunked UTF-8 byte length",
            "agent_host": "opencode",
            "messages": [
                {
                    "id": "u1",
                    "role": "user",
                    "text": "修复 WebDAV chunked UTF-8 byte length",
                }
            ],
            "tool_events": [],
            "diff_snapshots": [],
            "commit_shas": [self.fix_sha],
            "classification": {
                "task_type": "bug_fix",
                "subtype": "general",
                "source": "session_tool",
            },
            "validation": {"has_error": False, "committed": True},
            "status": "completed",
            "episodes": [],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def test_post_run_publishes_real_memory_and_is_idempotent(self) -> None:
        capture = self.capture_file()
        result = run_post_run(self.layout, capture)
        self.assertTrue(result["ok"])
        self.assertEqual(result["review_status"], "validated")
        self.assertEqual(len(result["historical_memory_candidates"]), 1)
        self.assertEqual(len(result["historical_memories"]), 1)
        store = MemoryStore(self.layout.database)
        self.assertEqual(store.memory_inventory()["historical_memories"], 1)
        case = store.get_historical_case(result["historical_cases"][0])
        self.assertIsNotNone(case)
        self.assertEqual((case.task_type, case.subtype), ("bug_fix", "general"))
        second = run_post_run(self.layout, capture)
        self.assertTrue(second["skipped"])

        payload = json.loads(capture.read_text(encoding="utf-8"))
        payload["task_summary"] = "Fix WebDAV UTF-8 byte length"
        capture.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        rebuilt = run_post_run(self.layout, capture, force=True)
        self.assertTrue(rebuilt["ok"])
        self.assertEqual(rebuilt["historical_cases"], result["historical_cases"])
        self.assertEqual(store.memory_inventory()["historical_cases"], 1)
        refreshed = store.get_historical_case(result["historical_cases"][0])
        self.assertIsNotNone(refreshed)
        self.assertEqual(refreshed.task_text, "Fix WebDAV UTF-8 byte length")

    def test_commit_requires_explicit_confirmation_and_enforces_one_sha(self) -> None:
        store = MemoryStore(self.layout.database)
        store.initialize()
        store.replace_commit_candidates(scan_commit_candidates(self.root))
        first = commit_expand(self.layout, self.base_sha, "session-commit")
        self.assertTrue(first["ok"])
        blocked = commit_expand(self.layout, self.fix_sha, "session-commit")
        self.assertEqual(blocked["error"], "commit_expansion_limit_reached")
        self.assertEqual(store.eligible_commit_usage("session-commit"), [])
        confirmed = commit_confirm(self.layout, self.base_sha, "session-commit")
        self.assertTrue(confirmed["ok"])
        self.assertEqual(
            store.eligible_commit_usage("session-commit")[0]["state"],
            "source_confirmed",
        )


class StructuralMemoryTests(unittest.TestCase):
    def test_relevant_service_and_test_are_ranked_before_unrelated_paths(self) -> None:
        case = HistoricalCase(
            case_id="commit:abc",
            source_type="commit",
            repo_fingerprint="test-repository",
            created_at="2026-08-14T00:00:00+00:00",
            task_text="fix parseRawHttpPropfindResponse UTF-8 byte length",
            task_type="bug_fix",
            subtype="general",
            changed_files=[
                "entry/src/test/TrackPresentationTest.ets",
                "entry/src/napi/NapiBridge.ets",
                "entry/src/main/ets/services/WebDavService.ets",
                "entry/src/test/WebDavServiceTest.ets",
            ],
        )
        memories = structural_memories_from_case(
            case,
            graph=None,
            limit=2,
            relevance_paths=["entry/src/main/ets/services/WebDavService.ets"],
            relevance_text=case.task_text,
        )
        self.assertEqual(
            [memory.owner_node_id for memory in memories],
            [
                "entry/src/main/ets/services/WebDavService.ets",
                "entry/src/test/WebDavServiceTest.ets",
            ],
        )


class PluginContractTests(unittest.TestCase):
    def test_hook_captures_classification_and_exposes_commit_confirm(self) -> None:
        source = (
            Path(__file__).parents[2] / "remeloc" / "assets" / "remeloc.ts"
        ).read_text(encoding="utf-8")
        self.assertIn("classification: state.classification", source)
        self.assertIn("remeloc_commit_confirm", source)
        self.assertIn('"commit-confirm"', source)


if __name__ == "__main__":
    unittest.main()
