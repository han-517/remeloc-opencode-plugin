"""Composable repository initialization used by the CLI and tests."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

from remeloc.compiler import compile_case
from remeloc.git_history import scan_commit_candidates
from remeloc.models import HistoricalCase
from remeloc.post_run import run_post_run
from remeloc.repository import (
    RepoLayout,
    build_and_save_graph,
    default_config,
    load_graph,
    write_config,
)
from remeloc.store import MemoryStore

VALID_COMPONENTS = {"graph", "commit-index", "agent-tasks", "issue-pr", "plugin"}


def initialize_repository(
    layout: RepoLayout,
    *,
    components: Sequence[str],
    agent_task_files: Sequence[Path] = (),
    issue_pr_files: Sequence[Path] = (),
    commit_limit: int = 5000,
) -> Dict[str, Any]:
    unknown = set(components) - VALID_COMPONENTS
    if unknown:
        raise ValueError(f"unknown init components: {', '.join(sorted(unknown))}")

    layout.create()
    config = default_config(layout.root)
    for name in config["components"]:
        cli_name = name.replace("_", "-")
        config["components"][name] = cli_name in components
    write_config(layout, config)
    store = MemoryStore(layout.database)
    store.initialize()
    for key, value in (
        ("schema_version", "1"),
        ("repo_fingerprint", config["repo_fingerprint"]),
        ("repository_root", str(layout.root)),
    ):
        store.set_metadata(key, value)

    result: Dict[str, Any] = {
        "root": str(layout.root),
        "components": list(components),
        "repo_fingerprint": config["repo_fingerprint"],
    }
    if "graph" in components:
        result["graph"] = build_and_save_graph(layout)
    if "commit-index" in components:
        commits = scan_commit_candidates(layout.root, limit=commit_limit)
        store.replace_commit_candidates(commits)
        result["commit_index"] = {
            "candidates": len(commits),
            "memories_created": 0,
        }
    if "plugin" in components:
        result["plugin"] = install_opencode_plugin(layout)
    if "agent-tasks" in components:
        imports = []
        for path in agent_task_files:
            imports.append(run_post_run(layout, path.resolve(), trust_selected=True))
        result["agent_tasks"] = imports
    if "issue-pr" in components:
        result["issue_pr"] = import_issue_pr_files(layout, issue_pr_files)
    return result


def install_opencode_plugin(layout: RepoLayout) -> Dict[str, str]:
    source_candidates = [
        Path(__file__).resolve().parent.parent / "opencode-plugin" / "remeloc.ts",
        Path(__file__).resolve().parent / "assets" / "remeloc.ts",
    ]
    source = next((path for path in source_candidates if path.exists()), None)
    if source is None:
        raise FileNotFoundError("OpenCode plugin template was not packaged")
    destination = layout.root / ".opencode" / "plugins" / "remeloc.ts"
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    return {"source": str(source), "installed": str(destination)}


def import_issue_pr_files(
    layout: RepoLayout, paths: Sequence[Path]
) -> List[Dict[str, Any]]:
    """Keep the paper source supported when issue/PR exports are available."""

    if not paths:
        return []
    store = MemoryStore(layout.database)
    config = json.loads(layout.config.read_text(encoding="utf-8"))
    graph = load_graph(layout) if layout.graph.exists() else None
    results: List[Dict[str, Any]] = []
    for path in paths:
        for index, payload in enumerate(_read_records(path)):
            raw = dict(payload)
            raw["source_type"] = "issue_pr"
            raw.setdefault("verification_status", "verified")
            raw.setdefault(
                "case_id",
                "issue_pr:"
                + hashlib.sha256(
                    f"{path}:{index}:{raw.get('title', '')}".encode("utf-8")
                ).hexdigest()[:20],
            )
            raw.setdefault("repo_fingerprint", config["repo_fingerprint"])
            raw.setdefault("created_at", "")
            raw.setdefault(
                "task_text", raw.get("description") or raw.get("title") or ""
            )
            allowed = set(HistoricalCase.__dataclass_fields__)
            case = HistoricalCase(
                **{key: value for key, value in raw.items() if key in allowed}
            )
            results.append(compile_case(store=store, case=case, graph=graph).to_dict())
    return results


def _read_records(path: Path) -> Iterable[Dict[str, Any]]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".jsonl":
        for line in text.splitlines():
            if line.strip():
                payload = json.loads(line)
                if isinstance(payload, dict):
                    yield payload
        return
    payload = json.loads(text)
    records = payload if isinstance(payload, list) else [payload]
    for record in records:
        if isinstance(record, dict):
            yield record
