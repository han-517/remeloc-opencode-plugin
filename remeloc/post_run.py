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
from remeloc.compiler import (
    classify_task,
    compile_case,
    episode_to_case,
    review_memory_build,
)
from remeloc.git_history import commit_to_case
from remeloc.repository import RepoLayout, load_graph, read_config
from remeloc.store import MemoryStore
from remeloc.version import MEMORY_PIPELINE_VERSION, runtime_build_info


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
    layout: RepoLayout,
    session_file: Path,
    *,
    auto_validate: Optional[bool] = None,
    force: bool = False,
) -> Dict[str, Any]:
    """Learn without creating a host message or child conversation."""

    config = read_config(layout)
    post_config = config.get("post_run", {})
    runtime = runtime_build_info()
    if auto_validate is None:
        auto_validate = bool(post_config.get("auto_validate", True))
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
    build_id = runtime["build_id"]
    run_seed = f"{MEMORY_PIPELINE_VERSION}:{build_id}:{task.session_id}:{current_head}:{source_hash}"
    if force:
        run_seed += f":force:{_now()}"
    run_id = hashlib.sha256(run_seed.encode("utf-8")).hexdigest()[:20]
    idempotency_key = f"post_run:{MEMORY_PIPELINE_VERSION}:{build_id}:{task.session_id}:{current_head}:{source_hash[:12]}"
    started_at = _now()

    if not force and store.get_metadata(idempotency_key):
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
        "agent_host": task.agent_host,
        "status": "running",
        "runtime": runtime,
        "classification": dict(task.classification),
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
            "historical_memory_candidates": [],
        },
        "skipped": [],
        "error": "",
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
            graph = load_graph(layout)
            log["reads"].append(
                {
                    "kind": "repository_graph",
                    "path": str(layout.graph),
                    "nodes": graph.number_of_nodes(),
                    "edges": graph.number_of_edges(),
                }
            )

        episodes = decompose_agent_task(task, layout.root)
        if bool(
            config.get("agent_tasks", {}).get("require_nonempty_patch", True)
        ) and not any(episode.patch.strip() for episode in episodes):
            reason = "completed task has no non-empty patch evidence"
            log["status"] = "skipped"
            log["finished_at"] = _now()
            log["skipped"].append(reason)
            path = _write_log(layout, task.session_id, run_id, log)
            return {"ok": True, "skipped": True, "reasons": [reason], "log": str(path)}
        log["cleanup"] = store.remove_unpublished_session_artifacts(task.session_id)
        max_structural = min(
            5,
            int(config.get("agent_tasks", {}).get("max_structural_per_task", 5)),
        )
        agent_remaining = max_structural
        for episode in episodes:
            case = episode_to_case(episode)
            built = compile_case(
                store=store,
                case=case,
                graph=graph,
                max_structural=max(0, agent_remaining),
                publication_status="draft",
            )
            agent_remaining -= len(built.structural_memory_ids)
            _merge_build(log, built.to_dict())

        task_text = (
            "\n\n".join(
                str(message.get("text", ""))
                for message in task.messages
                if message.get("role") == "user" and message.get("text")
            )
            or task.title
        )
        task_type = str(task.classification.get("task_type") or "").strip()
        subtype = str(task.classification.get("subtype") or "").strip()
        if not task_type or not subtype:
            task_type, subtype = classify_task(task_text)
        commit_remaining = min(
            5, int(post_config.get("max_structural_from_commits", 2))
        )
        relevance_paths = sorted(
            {path for episode in episodes for path in episode.changed_files}
        )
        seen_commits = set()
        for usage in store.eligible_commit_usage(task.session_id):
            sha = usage["sha"]
            if sha in seen_commits:
                continue
            seen_commits.add(sha)
            candidate = store.get_commit_candidate(sha)
            if candidate is None or store.has_validated_commit_conversion(
                sha, task_type, subtype
            ):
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
            )
            built = compile_case(
                store=store,
                case=commit_case,
                graph=graph,
                max_structural=max(0, commit_remaining),
                publication_status="draft",
                relevance_paths=relevance_paths,
                relevance_text=task_text,
            )
            commit_remaining -= len(built.structural_memory_ids)

            _merge_build(log, built.to_dict())

        store.record_agent_task_import(
            task.session_id,
            task.repo_fingerprint,
            str(session_file),
            source_hash,
            _now(),
            [episode.episode_id for episode in episodes],
        )
        log["status"] = "completed"
        log["finished_at"] = _now()
        path = _write_log(layout, task.session_id, run_id, log)
        store.record_build_run(
            {
                "run_id": run_id,
                "session_id": task.session_id,
                "status": "draft",
                "started_at": started_at,
                "finished_at": log["finished_at"],
                "input": {
                    "session_file": str(session_file),
                    "source_hash": source_hash,
                    "runtime": runtime,
                },
                "output": log["generated"],
                "error": "",
            }
        )
        review_status = "draft"
        if auto_validate:
            review = review_memory_build(
                store=store,
                run_id=run_id,
                decision="validated",
                reviewer="post-run-quality-gate",
                reason="completed task with commit, no error, and non-empty patch",
            )
            log["generated"]["historical_memories"] = list(
                dict.fromkeys(review["historical_memories"])
            )
            log["review"] = review
            review_status = "validated"
            log["status"] = "validated"
        else:
            log["review"] = {"decision": "draft", "reviewer": ""}
        store.update_build_run_output(run_id, log["generated"])
        store.set_metadata(idempotency_key, _now())
        path = _write_log(layout, task.session_id, run_id, log)
        return {
            "ok": True,
            "run_id": run_id,
            "review_status": review_status,
            "log": str(path),
            **log["generated"],
        }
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
    log["generated"]["historical_memory_candidates"].extend(
        built["historical_memory_candidate_keys"]
    )
    log["generated"]["historical_memories"].extend(built["historical_memory_keys"])
    log["generated"]["structural_memories"].extend(built["structural_memory_ids"])
    for key in log["generated"]:
        log["generated"][key] = list(dict.fromkeys(log["generated"][key]))
    log["reads"].extend(built["reads"])
    log["skipped"].extend(built["skipped"])
