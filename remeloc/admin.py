"""Deterministic administrative actions used by global slash commands."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import shutil
from pathlib import Path
from typing import Any, Dict, Sequence

from remeloc.agent_tasks import discover_agent_sessions, export_agent_session
from remeloc.git_history import scan_commit_candidates
from remeloc.initialize import import_issue_pr_files, initialize_repository
from remeloc.plugin_install import global_plugin_status
from remeloc.post_run import run_post_run
from remeloc.repository import (
    ReMeLocError,
    RepoLayout,
    build_and_save_graph,
    git,
    load_graph,
    read_config,
    repositories_share_history,
    repository_identity,
    update_and_save_graph,
    write_config,
)
from remeloc.store import MemoryStore

ADMIN_ACTIONS = (
    "init_prepare",
    "init_import_tasks",
    "status",
    "update",
    "graph_rebuild",
    "task_list",
    "task_import",
    "issue_pr_import",
    "post_run_set",
)
AGENT_HOSTS = ("opencode", "deveco")


def is_initialized(layout: RepoLayout) -> bool:
    return layout.config.is_file() and layout.database.is_file()


def _result(
    layout: RepoLayout,
    action: str,
    *,
    changed: Dict[str, Any] | None = None,
    warnings: Sequence[str] = (),
    next_actions: Sequence[str] = (),
) -> Dict[str, Any]:
    return {
        "ok": True,
        "action": action,
        "initialized": is_initialized(layout),
        "repo_root": str(layout.root),
        "changed": changed or {},
        "warnings": list(warnings),
        "next_actions": list(next_actions),
    }


def _normalize_hosts(host: str | None) -> list[str]:
    if not host or host == "both":
        return list(AGENT_HOSTS)
    if host not in AGENT_HOSTS:
        raise ReMeLocError(f"unsupported agent host: {host}")
    return [host]


def _session_directory(session: Dict[str, Any]) -> str:
    project = session.get("project") or {}
    return str(
        session.get("directory")
        or session.get("worktree")
        or session.get("path")
        or (project.get("worktree") if isinstance(project, dict) else "")
        or (project.get("directory") if isinstance(project, dict) else "")
        or ""
    )


def _belongs_to_repository(root: Path, session: Dict[str, Any]) -> tuple[bool, str]:
    value = _session_directory(session)
    if not value:
        return True, "host-current-directory"
    candidate = Path(value).expanduser()
    try:
        candidate = candidate.resolve()
        expected = root.resolve()
    except OSError:
        return False, "invalid-directory"
    if candidate == expected:
        return True, "exact-directory"
    if candidate.exists():
        try:
            if repositories_share_history(candidate, expected):
                return True, "shared-git-history"
        except (OSError, RuntimeError):
            pass
    return False, "different-directory"


def list_agent_task_candidates(
    layout: RepoLayout, *, host: str | None = "both", limit: int = 100
) -> Dict[str, Any]:
    candidates: list[Dict[str, Any]] = []
    warnings: list[str] = []
    for agent_host in _normalize_hosts(host):
        try:
            sessions = discover_agent_sessions(layout.root, host=agent_host, limit=limit)
        except ReMeLocError as error:
            warnings.append(str(error))
            continue
        for session in sessions:
            session_id = str(session.get("id") or "")
            if not session_id:
                continue
            matches, basis = _belongs_to_repository(layout.root, session)
            if not matches:
                continue
            summary = session.get("summary") or {}
            time = session.get("time") or {}
            candidates.append(
                {
                    "task_id": f"{agent_host}:{session_id}",
                    "host": agent_host,
                    "session_id": session_id,
                    "title": str(session.get("title") or session_id),
                    "updated": time.get("updated", ""),
                    "files": summary.get("files"),
                    "repository_match": basis,
                }
            )
    candidates.sort(key=lambda item: str(item.get("updated", "")), reverse=True)
    return {"candidates": candidates, "warnings": warnings}


def _write_session_import(layout: RepoLayout, host: str, session_id: str) -> Path:
    payload = export_agent_session(layout.root, session_id, host=host)
    session = payload.get("session") or payload.get("info") or {}
    matches, match_basis = _belongs_to_repository(layout.root, session)
    if not matches:
        raise ReMeLocError(
            f"{host} session {session_id} belongs to a different repository"
        )
    path = layout.imports / f"{host}-{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    wrapper = {
        "schema_version": 1,
        "export": payload,
        "capture": {
            "session_id": session_id,
            "agent_host": host,
            "repository_root": str(layout.root),
            "repository_identity": repository_identity(layout.root),
            "repository_match": match_basis,
            "publication_reviewer": "user-selected-init",
        },
    }
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(wrapper, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(path)
    return path


def import_agent_tasks(
    layout: RepoLayout, task_ids: Sequence[str]
) -> Dict[str, Any]:
    if not is_initialized(layout):
        raise ReMeLocError("run /remeloc-init before importing Agent Tasks")
    available = {
        item["task_id"]: item
        for item in list_agent_task_candidates(layout, host="both")["candidates"]
    }
    results = []
    for task_id in dict.fromkeys(task_ids):
        candidate = available.get(task_id)
        if candidate is None:
            results.append(
                {"task_id": task_id, "ok": False, "reason": "not a current-repository candidate"}
            )
            continue
        path = _write_session_import(
            layout, str(candidate["host"]), str(candidate["session_id"])
        )
        built = run_post_run(layout, path, reviewer="user-selected-init")
        results.append({"task_id": task_id, **built})
    return {"imports": results}


def _add_local_git_exclude(layout: RepoLayout) -> Dict[str, Any]:
    result = git(layout.root, ["rev-parse", "--git-path", "info/exclude"])
    path = Path(result.stdout.strip())
    if not path.is_absolute():
        path = (layout.root / path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    entry = "/.remeloc/"
    lines = {line.strip() for line in text.splitlines()}
    if entry in lines or ".remeloc/" in lines:
        return {"path": str(path), "changed": False}
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        if text and not text.endswith("\n"):
            handle.write("\n")
        handle.write(f"{entry}\n")
    return {"path": str(path), "changed": True}


def _migrate_project_plugins(layout: RepoLayout) -> Dict[str, Any]:
    moved: Dict[str, str] = {}
    for host in AGENT_HOSTS:
        source = layout.root / f".{host}" / "plugins" / "remeloc.ts"
        if not source.is_file():
            continue
        digest = hashlib.sha256(source.read_bytes()).hexdigest()[:12]
        destination = (
            layout.state_dir
            / "backups"
            / "legacy-plugins"
            / host
            / f"remeloc-{digest}.ts"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            source.unlink()
        else:
            shutil.move(str(source), str(destination))
        moved[host] = str(destination)
    return {"moved": moved, "restart_required": bool(moved)}


def _refresh_commits(layout: RepoLayout, limit: int = 5000) -> Dict[str, Any]:
    store = MemoryStore(layout.database)
    store.initialize()
    commits = scan_commit_candidates(layout.root, limit=limit)
    store.replace_commit_candidates(commits)
    return {"candidates": len(commits), "patches_expanded": 0}


def project_status(layout: RepoLayout) -> Dict[str, Any]:
    installation = global_plugin_status(("both",))["hosts"]
    if not is_initialized(layout):
        return _result(
            layout,
            "status",
            changed={"global_plugin": installation},
            warnings=["ReMeLoc is not initialized in this repository"],
            next_actions=["run /remeloc-init"],
        )
    config = read_config(layout)
    counts: Dict[str, int] = {}
    with sqlite3.connect(str(layout.database)) as connection:
        for table in (
            "commit_candidates",
            "historical_cases",
            "historical_memories",
            "structural_memories",
            "imported_agent_tasks",
            "memory_build_runs",
        ):
            counts[table] = connection.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
    graph_status: Dict[str, Any] = {"exists": layout.graph.exists()}
    if layout.graph.exists():
        graph = load_graph(layout)
        graph_status.update(
            {
                "schema_version": graph.graph.get("schema_version"),
                "languages": graph.graph.get("languages") or [],
                "files": len(graph.graph.get("file_hashes") or {}),
                "nodes": graph.number_of_nodes(),
                "edges": graph.number_of_edges(),
            }
        )
    return _result(
        layout,
        "status",
        changed={
            "global_plugin": installation,
            "config": config,
            "counts": counts,
            "graph": graph_status,
        },
    )


def run_admin_action(
    layout: RepoLayout,
    action: str,
    *,
    task_ids: Sequence[str] = (),
    paths: Sequence[str] = (),
    input_files: Sequence[Path] = (),
    enabled: bool | None = None,
    host: str | None = "both",
) -> Dict[str, Any]:
    if action not in ADMIN_ACTIONS:
        raise ReMeLocError(f"unsupported admin action: {action}")
    if action == "status":
        return project_status(layout)
    if action == "init_prepare":
        normalized_hosts = _normalize_hosts(host)
        if is_initialized(layout):
            config = read_config(layout)
            config["agent_hosts"] = normalized_hosts
            components = config.setdefault("components", {})
            components.update(
                {
                    "graph": True,
                    "commit_index": True,
                    "agent_tasks": True,
                    "plugin": False,
                }
            )
            post_run = config.setdefault("post_run", {})
            post_run.setdefault("enabled", True)
            post_run["publication_policy"] = "direct"
            write_config(layout, config)
            initialized = {
                "root": str(layout.root),
                "components": ["graph", "commit-index", "agent-tasks"],
                "repo_fingerprint": config.get("repo_fingerprint"),
                "repository_identity": repository_identity(layout.root),
                "repository_migration": {},
                "graph": build_and_save_graph(layout),
                "commit_index": _refresh_commits(layout),
                "agent_tasks": [],
                "reinitialized": True,
            }
        else:
            initialized = initialize_repository(
                layout,
                components=("graph", "commit-index", "agent-tasks"),
                plugin_hosts=normalized_hosts,
            )
        exclude = _add_local_git_exclude(layout)
        migration = _migrate_project_plugins(layout)
        discovered = list_agent_task_candidates(layout, host=host)
        warnings = list(discovered["warnings"])
        if migration["restart_required"]:
            warnings.append(
                "project-local ReMeLoc plugin was backed up; restart the agent host once"
            )
        return _result(
            layout,
            action,
            changed={
                "initialization": initialized,
                "git_exclude": exclude,
                "legacy_plugin_migration": migration,
                "agent_task_candidates": discovered["candidates"],
            },
            warnings=warnings,
            next_actions=(
                ["select task_ids and call init_import_tasks"]
                if discovered["candidates"]
                else ["initialization is complete; no Agent Task candidates were found"]
            ),
        )
    if not is_initialized(layout):
        raise ReMeLocError("ReMeLoc is not initialized; run /remeloc-init first")
    if action in {"init_import_tasks", "task_import"}:
        return _result(layout, action, changed=import_agent_tasks(layout, task_ids))
    if action == "task_list":
        discovered = list_agent_task_candidates(layout, host=host)
        return _result(
            layout,
            action,
            changed={"agent_task_candidates": discovered["candidates"]},
            warnings=discovered["warnings"],
        )
    if action == "graph_rebuild":
        return _result(
            layout, action, changed={"graph": build_and_save_graph(layout)}
        )
    if action == "update":
        validated_paths = []
        for value in paths:
            candidate = Path(value).expanduser()
            if not candidate.is_absolute():
                candidate = layout.root / candidate
            try:
                relative = candidate.resolve().relative_to(layout.root.resolve())
            except (OSError, ValueError) as error:
                raise ReMeLocError(
                    f"graph update path is outside the repository: {value}"
                ) from error
            validated_paths.append(relative.as_posix())
        graph = (
            update_and_save_graph(layout, validated_paths)
            if layout.graph.exists()
            else build_and_save_graph(layout)
        )
        commits = _refresh_commits(layout)
        discovered = list_agent_task_candidates(layout, host=host)
        return _result(
            layout,
            action,
            changed={
                "graph": graph,
                "commit_index": commits,
                "agent_task_candidates": discovered["candidates"],
            },
            warnings=discovered["warnings"],
        )
    if action == "issue_pr_import":
        files = []
        for value in input_files:
            resolved = value.expanduser().resolve()
            if not resolved.is_file():
                raise ReMeLocError(f"issue/PR import file does not exist: {resolved}")
            files.append(resolved)
        return _result(
            layout,
            action,
            changed={"issue_pr": import_issue_pr_files(layout, files)},
        )
    if action == "post_run_set":
        if enabled is None:
            raise ReMeLocError("post_run_set requires enabled=true or enabled=false")
        config = read_config(layout)
        post_run = config.setdefault("post_run", {})
        post_run["enabled"] = enabled
        post_run["publication_policy"] = "direct"
        write_config(layout, config)
        return _result(
            layout,
            action,
            changed={"post_run": {"enabled": enabled, "publication_policy": "direct"}},
        )
    raise AssertionError(action)
