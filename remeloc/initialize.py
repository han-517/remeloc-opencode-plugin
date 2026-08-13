"""Composable repository initialization used by the CLI and tests."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

from remeloc.compiler import compile_case, review_memory_build
from remeloc.git_history import scan_commit_candidates
from remeloc.models import HistoricalCase
from remeloc.post_run import run_post_run
from remeloc.repository import (
    RepoLayout,
    build_and_save_graph,
    default_config,
    legacy_repo_fingerprint,
    load_graph,
    repositories_share_history,
    repository_identity,
    write_config,
)
from remeloc.store import MemoryStore

VALID_COMPONENTS = {"graph", "commit-index", "agent-tasks", "issue-pr", "plugin"}
SUPPORTED_PLUGIN_HOSTS = ("opencode", "deveco")
PLUGIN_DIRECTORIES = {
    "opencode": ".opencode",
    "deveco": ".deveco",
}


def initialize_repository(
    layout: RepoLayout,
    *,
    components: Sequence[str],
    agent_task_files: Sequence[Path] = (),
    issue_pr_files: Sequence[Path] = (),
    commit_limit: int = 5000,
    plugin_hosts: Sequence[str] = ("opencode",),
) -> Dict[str, Any]:
    unknown = set(components) - VALID_COMPONENTS
    if unknown:
        raise ValueError(f"unknown init components: {', '.join(sorted(unknown))}")
    normalized_hosts = list(dict.fromkeys(plugin_hosts))
    unsupported_hosts = set(normalized_hosts) - set(SUPPORTED_PLUGIN_HOSTS)
    if unsupported_hosts:
        raise ValueError(
            "unsupported plugin hosts: " + ", ".join(sorted(unsupported_hosts))
        )
    if "plugin" in components and not normalized_hosts:
        raise ValueError("at least one plugin host is required")

    layout.create()
    config = default_config(layout.root)
    config["agent_hosts"] = normalized_hosts
    for name in config["components"]:
        cli_name = name.replace("_", "-")
        config["components"][name] = cli_name in components
    write_config(layout, config)
    store = MemoryStore(layout.database)
    store.initialize()
    previous_fingerprint = store.get_metadata("repo_fingerprint")
    current_identity = repository_identity(layout.root)
    previous_identity = store.get_metadata("repository_identity")
    previous_root_value = store.get_metadata("repository_root")
    migration: Dict[str, Any] = {}
    if previous_fingerprint and previous_fingerprint != config["repo_fingerprint"]:
        verified = previous_identity == current_identity
        candidates = [layout.root]
        if previous_root_value:
            candidates.append(Path(previous_root_value))
        for candidate in candidates:
            if verified or not candidate.exists():
                continue
            try:
                legacy_matches = (
                    legacy_repo_fingerprint(candidate) == previous_fingerprint
                )
                verified = legacy_matches and (
                    repository_identity(candidate) == current_identity
                    or repositories_share_history(candidate, layout.root)
                )
            except (OSError, RuntimeError):
                continue
        if verified:
            migration = {
                "from": previous_fingerprint,
                "to": config["repo_fingerprint"],
                **store.rekey_repository(
                    previous_fingerprint, config["repo_fingerprint"]
                ),
            }
    for key, value in (
        ("schema_version", "1"),
        ("repo_fingerprint", config["repo_fingerprint"]),
        ("repository_identity", current_identity),
        ("repository_root", str(layout.root)),
    ):
        store.set_metadata(key, value)

    result: Dict[str, Any] = {
        "root": str(layout.root),
        "components": list(components),
        "repo_fingerprint": config["repo_fingerprint"],
        "repository_identity": current_identity,
        "repository_migration": migration,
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
        result["plugin"] = install_agent_plugins(layout, normalized_hosts)
    if "agent-tasks" in components:
        imports = []
        for path in agent_task_files:
            built = run_post_run(layout, path.resolve())
            if built.get("ok") and built.get("run_id") and not built.get("skipped"):
                built["review"] = review_memory_build(
                    store=store,
                    run_id=str(built["run_id"]),
                    decision="validated",
                    reviewer="user-selected-init",
                    reason=(
                        "user explicitly selected this completed Agent Task during init"
                    ),
                )
            imports.append(built)
        result["agent_tasks"] = imports
    if "issue-pr" in components:
        result["issue_pr"] = import_issue_pr_files(layout, issue_pr_files)
    return result


def install_agent_plugins(
    layout: RepoLayout, hosts: Sequence[str]
) -> Dict[str, Any]:
    """Install the host-neutral TypeScript plugin for selected agent hosts."""

    source_candidates = [
        Path(__file__).resolve().parent / "assets" / "remeloc.ts",
        Path(__file__).resolve().parent.parent / "opencode-plugin" / "remeloc.ts",
    ]
    source = next((path for path in source_candidates if path.exists()), None)
    if source is None:
        raise FileNotFoundError("agent plugin template was not packaged")
    installed: Dict[str, str] = {}
    for host in dict.fromkeys(hosts):
        if host not in PLUGIN_DIRECTORIES:
            raise ValueError(f"unsupported plugin host: {host}")
        destination = (
            layout.root / PLUGIN_DIRECTORIES[host] / "plugins" / "remeloc.ts"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        installed[host] = str(destination)
    first_destination = next(iter(installed.values()), "")
    return {
        "source": str(source),
        "installed": first_destination,
        "installed_by_host": installed,
    }


def install_opencode_plugin(layout: RepoLayout) -> Dict[str, Any]:
    """Backward-compatible single-host installer."""

    return install_agent_plugins(layout, ("opencode",))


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
