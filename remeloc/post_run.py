"""Silent, idempotent post-run memory learning."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from remeloc.agent_tasks import (
    agent_task_eligibility,
    decompose_agent_task,
    load_agent_task_file,
)
from remeloc.compiler import classify_task, compile_case, episode_to_case
from remeloc.git_history import commit_to_case
from remeloc.repository import RepoLayout, load_graph, read_config
from remeloc.store import MemoryStore
from utils.graph.incremental import graph_status


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write_log(
    layout: RepoLayout, session_id: str, run_id: str, data: Dict[str, Any]
) -> Path:
    directory = layout.logs / "post-run" / session_id
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{run_id}.json"
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    temporary.replace(path)
    return path


def run_post_run(
    layout: RepoLayout, session_file: Path, *, trust_selected: bool = False
) -> Dict[str, Any]:
    """Learn without creating an OpenCode message or child conversation."""

    config = read_config(layout)
    store = MemoryStore(layout.database)
    store.initialize()
    task = load_agent_task_file(
        session_file,
        repo_fingerprint=config["repo_fingerprint"],
        root=layout.root,
    )
    source_bytes = session_file.read_bytes()
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    current_head = _capture_value(session_file, "current_head") or (
        task.commit_shas[-1] if task.commit_shas else source_hash[:12]
    )
    lifecycle = "verified" if trust_selected else "draft"
    run_seed = f"{lifecycle}:{task.session_id}:{current_head}:{source_hash}"
    run_id = hashlib.sha256(run_seed.encode("utf-8")).hexdigest()[:20]
    idempotency_key = f"post_run:{lifecycle}:{task.session_id}:{current_head}"
    started_at = _now()

    if store.get_metadata(idempotency_key):
        return {
            "ok": True,
            "skipped": True,
            "reason": "already processed this session/head",
            "run_id": run_id,
        }

    eligible, reasons = agent_task_eligibility(
        task,
        require_commit=bool(config.get("post_run", {}).get("require_new_commit", True)),
    )
    log: Dict[str, Any] = {
        "run_id": run_id,
        "session_id": task.session_id,
        "status": "running",
        "started_at": started_at,
        "finished_at": "",
        "reads": [
            {
                "kind": "agent_task_capture",
                "path": str(session_file),
                "sha256": source_hash,
            }
        ],
        "generated": {
            "historical_cases": [],
            "historical_memories": [],
            "structural_memories": [],
        },
        "skipped": [],
        "error": "",
        "verification_status": lifecycle,
    }
    if not eligible:
        log["status"] = "skipped"
        log["finished_at"] = _now()
        log["skipped"] = reasons
        path = _write_log(layout, task.session_id, run_id, log)
        return {"ok": True, "skipped": True, "reasons": reasons, "log": str(path)}

    try:
        graph: Optional[Any] = None
        if layout.graph.exists():
            loaded_graph = load_graph(layout)
            freshness = graph_status(loaded_graph, str(layout.root))
            log["reads"].append(
                {
                    "kind": "repository_graph",
                    "path": str(layout.graph),
                    "nodes": loaded_graph.number_of_nodes(),
                    "edges": loaded_graph.number_of_edges(),
                    "revision": freshness.get("revision"),
                    "state": freshness.get("state"),
                    "stale_files": freshness.get("stale_files", []),
                }
            )
            if freshness.get("state") == "fresh":
                graph = loaded_graph
            else:
                log["skipped"].append(
                    {
                        "kind": "structural_memory",
                        "reason": "repository graph is stale",
                        "graph": freshness,
                    }
                )

        episodes = decompose_agent_task(task, layout.root)
        max_structural = int(
            config.get("agent_tasks", {}).get("max_structural_per_task", 15)
        )
        remaining = max_structural
        for episode in episodes:
            case = episode_to_case(episode, verification_status=lifecycle)
            built = compile_case(
                store=store,
                case=case,
                graph=graph,
                max_structural=max(0, remaining),
            )
            remaining -= len(built.structural_memory_ids)
            _merge_build(log, built.to_dict())

        task_text = (
            "\n\n".join(
                str(message.get("text", ""))
                for message in task.messages
                if message.get("role") == "user" and message.get("text")
            )
            or task.title
        )
        task_type, subtype = classify_task(task_text)
        seen_commits = set()
        for usage in store.eligible_commit_usage(task.session_id):
            sha = usage["sha"]
            if sha in seen_commits:
                continue
            seen_commits.add(sha)
            candidate = store.get_commit_candidate(sha)
            if candidate is None or candidate.get("memory_created"):
                log["skipped"].append(
                    {
                        "kind": "commit",
                        "id": sha,
                        "reason": "missing or already converted",
                    }
                )
                continue
            log["reads"].append(
                {"kind": "used_commit_patch", "sha": sha, "usage_state": usage["state"]}
            )
            commit_case = commit_to_case(
                root=layout.root,
                repo_fingerprint=config["repo_fingerprint"],
                candidate=candidate,
                session_id=task.session_id,
                task_text=task_text,
                task_type=task_type,
                subtype=subtype,
                verification_status=lifecycle,
            )
            built = compile_case(
                store=store,
                case=commit_case,
                graph=graph,
                max_structural=max(0, remaining),
            )
            remaining -= len(built.structural_memory_ids)
            store.mark_commit_memory_created(sha)
            _merge_build(log, built.to_dict())

        store.record_agent_task_import(
            task.session_id,
            task.repo_fingerprint,
            str(session_file),
            source_hash,
            _now(),
            [episode.episode_id for episode in episodes],
        )
        store.set_metadata(idempotency_key, _now())
        log["status"] = "completed"
        log["finished_at"] = _now()
        path = _write_log(layout, task.session_id, run_id, log)
        store.record_build_run(
            {
                "run_id": run_id,
                "session_id": task.session_id,
                "status": log["status"],
                "started_at": started_at,
                "finished_at": log["finished_at"],
                "input": {
                    "session_file": str(session_file),
                    "source_hash": source_hash,
                },
                "output": log["generated"],
                "error": "",
            }
        )
        return {"ok": True, "run_id": run_id, "log": str(path), **log["generated"]}
    except Exception as error:
        log["status"] = "failed"
        log["finished_at"] = _now()
        log["error"] = f"{type(error).__name__}: {error}"
        path = _write_log(layout, task.session_id, run_id, log)
        store.record_build_run(
            {
                "run_id": run_id,
                "session_id": task.session_id,
                "status": "failed",
                "started_at": started_at,
                "finished_at": log["finished_at"],
                "input": {
                    "session_file": str(session_file),
                    "source_hash": source_hash,
                },
                "output": log["generated"],
                "error": log["error"],
            }
        )
        return {"ok": False, "run_id": run_id, "log": str(path), "error": log["error"]}


def _capture_value(path: Path, key: str) -> str:
    try:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
        return str((payload.get("capture") or {}).get(key) or "")
    except (OSError, json.JSONDecodeError):
        return ""


def _merge_build(log: Dict[str, Any], built: Dict[str, Any]) -> None:
    log["generated"]["historical_cases"].extend(built["historical_case_ids"])
    log["generated"]["historical_memories"].extend(built["historical_memory_keys"])
    log["generated"]["structural_memories"].extend(built["structural_memory_ids"])
    log["reads"].extend(built["reads"])
    log["skipped"].extend(built["skipped"])
