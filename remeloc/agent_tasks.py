"""Discovery, normalization, selection, and decomposition of agent tasks."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from remeloc.git_history import commit_patch
from remeloc.models import AgentTask, TaskEpisode
from remeloc.repository import ReMeLocError, git

_SHA = re.compile(r"(?<![0-9a-f])([0-9a-f]{7,40})(?![0-9a-f])", re.I)
SUPPORTED_AGENT_HOSTS = ("opencode", "deveco")


def _iso(value: Any) -> str:
    if value is None or value == "":
        return datetime.now(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value) / 1000, timezone.utc).isoformat()
    return str(value)


def _part_text(parts: Sequence[Dict[str, Any]]) -> str:
    return "\n".join(
        str(part.get("text", ""))
        for part in parts
        if part.get("type") == "text" and part.get("text")
    ).strip()


def _changed_path(tool: str, payload: Dict[str, Any]) -> Optional[str]:
    lowered = tool.lower()
    if not any(name in lowered for name in ("edit", "write", "patch", "create")):
        return None
    for key in ("filePath", "filepath", "path", "file", "target"):
        value = payload.get(key)
        if isinstance(value, str) and value and "\n" not in value:
            return value.replace("\\", "/")
    return None


def _normalize_classification(value: Any) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}
    task_type = str(value.get("task_type") or value.get("taskType") or "").strip()
    subtype = str(value.get("subtype") or "").strip()
    if not task_type or not subtype:
        return {}
    result = {"task_type": task_type, "subtype": subtype}
    source = str(value.get("source") or "").strip()
    if source:
        result["source"] = source
    return result


def _classification_from_tool_events(
    tool_events: Sequence[Dict[str, Any]],
) -> Dict[str, str]:
    """Recover classification from older captures with partial tool events."""

    for event in reversed(tool_events):
        tool = str(event.get("tool") or "").lower()
        if any(name in tool for name in ("get_experience", "historical_search")):
            classification = _normalize_classification(event.get("input"))
            if classification:
                classification.setdefault("source", "session_tool_input")
                return classification
        if "classify_task" not in str(event.get("tool") or "").lower():
            continue
        output = event.get("output")
        if isinstance(output, str):
            try:
                output = json.loads(output)
            except json.JSONDecodeError:
                continue
        classification = _normalize_classification(output)
        if classification:
            classification.setdefault("source", "session_tool_output")
            return classification
    return {}


def _task_summary_from_tool_events(tool_events: Sequence[Dict[str, Any]]) -> str:
    for event in reversed(tool_events):
        if "classify_task" not in str(event.get("tool") or "").lower():
            continue
        payload = event.get("input")
        if not isinstance(payload, dict):
            continue
        for key in ("problemStatement", "problem_statement"):
            value = str(payload.get(key) or "").strip()
            if value:
                return value
    return ""


def normalize_opencode_export(
    payload: Dict[str, Any],
    *,
    repo_fingerprint: str,
    root: Path,
    capture: Optional[Dict[str, Any]] = None,
) -> AgentTask:
    """Normalize current and legacy ``opencode export`` JSON shapes."""

    capture = capture or {}
    session = payload.get("session") or payload.get("info") or {}
    session_id = str(session.get("id") or capture.get("session_id") or "")
    if not session_id:
        raise ReMeLocError("agent task export has no session id")

    normalized_messages: List[Dict[str, Any]] = []
    tool_events: List[Dict[str, Any]] = []
    diff_snapshots: List[Dict[str, Any]] = list(capture.get("diff_snapshots", []))
    started_values: List[Any] = []
    ended_values: List[Any] = []
    has_error = False

    for index, item in enumerate(payload.get("messages", [])):
        info = item.get("info", item)
        parts = item.get("parts", [])
        time = info.get("time", {})
        created = time.get("created")
        completed = time.get("completed", created)
        if created is not None:
            started_values.append(created)
        if completed is not None:
            ended_values.append(completed)
        message_id = str(info.get("id") or f"{session_id}:message:{index}")
        error = info.get("error")
        has_error = has_error or bool(error)
        normalized_messages.append(
            {
                "id": message_id,
                "role": str(info.get("role") or "unknown"),
                "parent_id": info.get("parentID"),
                "created_at": _iso(created),
                "completed_at": _iso(completed),
                "text": _part_text(parts),
                "error": error,
            }
        )
        summary = info.get("summary") or {}
        if summary.get("diffs"):
            diff_snapshots.append(
                {
                    "message_id": message_id,
                    "created_at": _iso(created),
                    "diffs": summary["diffs"],
                }
            )
        for part_index, part in enumerate(parts):
            if part.get("type") != "tool":
                continue
            state = part.get("state") or {}
            tool = str(part.get("tool") or "unknown")
            tool_input = state.get("input") or {}
            event = {
                "id": str(
                    part.get("callID")
                    or part.get("id")
                    or f"{message_id}:tool:{part_index}"
                ),
                "message_id": message_id,
                "tool": tool,
                "status": state.get("status"),
                "input": tool_input,
                "output": state.get("output", ""),
                "changed_path": _changed_path(tool, tool_input),
                "created_at": _iso((state.get("time") or {}).get("start", created)),
            }
            tool_events.append(event)

    captured_task_text = str(capture.get("task_text") or "").strip()
    if captured_task_text:
        user_messages = [
            message for message in normalized_messages if message.get("role") == "user"
        ]
        if len(user_messages) == 1:
            user_messages[0]["text"] = captured_task_text

    last_assistant = next(
        (
            message
            for message in reversed(normalized_messages)
            if message.get("role") == "assistant"
        ),
        None,
    )
    has_error = bool(last_assistant and last_assistant.get("error"))
    tool_events.extend(capture.get("tool_events", []))
    started_at = _iso(
        capture.get("started_at")
        or (
            min(started_values)
            if started_values
            else session.get("time", {}).get("created")
        )
    )
    ended_at = _iso(
        capture.get("ended_at")
        or (
            max(ended_values)
            if ended_values
            else session.get("time", {}).get("updated")
        )
    )

    commit_shas = list(capture.get("commit_shas", []))
    if not commit_shas:
        commit_shas = infer_commit_shas(root, started_at, ended_at, tool_events)
    validation = dict(capture.get("validation", {}))
    if "has_error" not in validation:
        validation["has_error"] = has_error
    patch = str(capture.get("patch") or "")
    if patch:
        diff_snapshots.append(
            {"created_at": ended_at, "kind": "unified_patch", "patch": patch}
        )
    classification = _normalize_classification(capture.get("classification"))
    if not classification:
        classification = _classification_from_tool_events(tool_events)

    task_summary = str(
        capture.get("task_summary")
        or captured_task_text
        or _task_summary_from_tool_events(tool_events)
    ).strip()
    return AgentTask(
        session_id=session_id,
        repo_fingerprint=repo_fingerprint,
        started_at=started_at,
        ended_at=ended_at,
        title=task_summary.splitlines()[0][:200]
        if task_summary
        else str(session.get("title") or capture.get("title") or session_id),
        agent_host=str(capture.get("agent_host") or "opencode"),
        messages=normalized_messages,
        task_summary=task_summary,
        tool_events=tool_events,
        diff_snapshots=diff_snapshots,
        commit_shas=list(dict.fromkeys(commit_shas)),
        classification=classification,
        validation=validation,
        status="failed" if has_error else str(capture.get("status") or "completed"),
    )


def infer_commit_shas(
    root: Path,
    started_at: str,
    ended_at: str,
    tool_events: Sequence[Dict[str, Any]],
) -> List[str]:
    """Infer commits conservatively from tool output, then the task time window."""

    tool_shas: Set[str] = set()
    commit_tool_seen = False
    for event in tool_events:
        text = json.dumps(event, ensure_ascii=False)
        if "git commit" in text.lower():
            commit_tool_seen = True
            tool_shas.update(match.group(1) for match in _SHA.finditer(text))
    verified: List[str] = []
    for sha in tool_shas:
        result = git(root, ["rev-parse", "--verify", f"{sha}^{{commit}}"], check=False)
        if result.returncode == 0:
            verified.append(result.stdout.strip())
    if verified or not commit_tool_seen:
        return sorted(set(verified))

    result = git(
        root,
        [
            "log",
            "--format=%H",
            f"--since={started_at}",
            f"--until={ended_at}",
            "--all",
        ],
        check=False,
    )
    return sorted({line.strip() for line in result.stdout.splitlines() if line.strip()})


def _agent_host_executable(host: str) -> str | None:
    if host not in SUPPORTED_AGENT_HOSTS:
        raise ReMeLocError(
            f"unsupported agent host {host!r}; expected one of "
            + ", ".join(SUPPORTED_AGENT_HOSTS)
        )
    return shutil.which(host)


def discover_agent_sessions(
    root: Path, *, host: str, limit: int = 100
) -> List[Dict[str, Any]]:
    """Discover sessions exposed by an OpenCode-compatible host CLI."""

    executable = _agent_host_executable(host)
    if not executable:
        return []
    result = subprocess.run(
        [executable, "session", "list", "--format", "json", "-n", str(limit)],
        cwd=str(root),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise ReMeLocError(result.stderr.strip() or f"{host} session list failed")
    try:
        sessions = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ReMeLocError(f"invalid {host} session list JSON: {error}") from error
    return list(sessions) if isinstance(sessions, list) else []


def export_agent_session(root: Path, session_id: str, *, host: str) -> Dict[str, Any]:
    """Export a session from an OpenCode-compatible host CLI."""

    executable = _agent_host_executable(host)
    if not executable:
        raise ReMeLocError(f"{host} executable was not found")
    result = subprocess.run(
        [executable, "export", session_id],
        cwd=str(root),
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise ReMeLocError(
            result.stderr.strip() or f"{host} export {session_id} failed"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ReMeLocError(
            f"invalid {host} export for {session_id}: {error}"
        ) from error
    if not isinstance(payload, dict):
        raise ReMeLocError(f"{host} export {session_id} was not a JSON object")
    return payload


def discover_opencode_sessions(root: Path, limit: int = 100) -> List[Dict[str, Any]]:
    """Backward-compatible OpenCode-specific discovery wrapper."""

    return discover_agent_sessions(root, host="opencode", limit=limit)


def export_opencode_session(root: Path, session_id: str) -> Dict[str, Any]:
    """Backward-compatible OpenCode-specific export wrapper."""

    return export_agent_session(root, session_id, host="opencode")


def load_agent_task_file(path: Path, *, repo_fingerprint: str, root: Path) -> AgentTask:
    with path.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    if "repo_fingerprint" in payload and "session_id" in payload:
        task = AgentTask.from_dict(payload)
        if task.repo_fingerprint != repo_fingerprint:
            raise ReMeLocError(f"agent task belongs to a different repository: {path}")
        return task
    export = payload.get("export") or payload
    capture = payload.get("capture") or {}
    return normalize_opencode_export(
        export,
        repo_fingerprint=repo_fingerprint,
        root=root,
        capture=capture,
    )


def agent_task_eligibility(
    task: AgentTask, require_commit: bool = True
) -> Tuple[bool, List[str]]:
    reasons: List[str] = []
    if task.status not in ("completed", "success"):
        reasons.append(f"status={task.status}")
    if task.validation.get("has_error"):
        reasons.append("session contains an error")
    if require_commit and not task.commit_shas:
        reasons.append("no completed code commit is associated")
    if not task.messages:
        reasons.append("conversation is empty")
    return not reasons, reasons


def decompose_agent_task(task: AgentTask, root: Path) -> List[TaskEpisode]:
    """Split one broad task into conservative, independently evidenced episodes.

    Priority is: explicit episodes, coherent user work units with distinct edit
    surfaces, commit boundaries, then one whole-task episode.  A single episode
    may still produce many Structural Memories.
    """

    if task.episodes:
        return task.episodes

    patch_by_commit: Dict[str, str] = {}
    files_by_commit: Dict[str, List[str]] = {}
    for sha in task.commit_shas:
        patch_by_commit[sha] = commit_patch(root, sha)
        files = git(root, ["show", "--format=", "--name-only", sha]).stdout
        files_by_commit[sha] = sorted(
            {line.strip() for line in files.splitlines() if line.strip()}
        )

    user_messages = [
        message
        for message in task.messages
        if message.get("role") == "user" and message.get("text")
    ]
    turn_units = _turn_units(user_messages, task.tool_events)
    meaningful_turns = [unit for unit in turn_units if unit["changed_files"]]

    specs: List[Dict[str, Any]] = []
    if len(meaningful_turns) > 1 and _distinct_surfaces(meaningful_turns):
        for unit in meaningful_turns:
            matching = [
                sha
                for sha, files in files_by_commit.items()
                if set(files).intersection(unit["changed_files"])
            ]
            specs.append(
                {
                    "task_text": unit["task_text"],
                    "message_ids": unit["message_ids"],
                    "tool_event_ids": unit["tool_event_ids"],
                    "changed_files": sorted(unit["changed_files"]),
                    "commit_shas": matching,
                }
            )
    elif len(task.commit_shas) > 1:
        for index, sha in enumerate(task.commit_shas):
            text = (
                user_messages[min(index, len(user_messages) - 1)]["text"]
                if user_messages
                else task.title
            )
            specs.append(
                {
                    "task_text": text,
                    "message_ids": (
                        [user_messages[min(index, len(user_messages) - 1)]["id"]]
                        if user_messages
                        else []
                    ),
                    "tool_event_ids": [],
                    "changed_files": files_by_commit[sha],
                    "commit_shas": [sha],
                }
            )
    else:
        all_files = sorted(
            {path for files in files_by_commit.values() for path in files}
        )
        if not all_files:
            all_files = sorted(_paths_from_snapshots(task.diff_snapshots))
        specs.append(
            {
                "task_text": task.task_summary
                or "\n\n".join(message["text"] for message in user_messages)
                or task.title,
                "message_ids": [message["id"] for message in user_messages],
                "tool_event_ids": [str(event.get("id")) for event in task.tool_events],
                "changed_files": all_files,
                "commit_shas": list(task.commit_shas),
            }
        )

    episodes: List[TaskEpisode] = []
    for index, spec in enumerate(specs, start=1):
        shas = list(spec["commit_shas"])
        patch = "\n".join(patch_by_commit[sha] for sha in shas)
        if patch and spec["changed_files"]:
            patch = _patch_from_snapshots(
                [{"patch": patch}], set(spec["changed_files"])
            )
        elif not patch:
            patch = _patch_from_snapshots(
                task.diff_snapshots, set(spec["changed_files"])
            )
        # Generated prose belongs in the evidence payload, not its identity. Include
        # durable code evidence as a guard against episode-order collisions.
        evidence_key = "|".join(
            [",".join(sorted(shas)), ",".join(sorted(spec["changed_files"]))]
        )
        seed = f"{task.repo_fingerprint}:{task.session_id}:{index}:{evidence_key}"
        episode_id = "episode:" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]
        episodes.append(
            TaskEpisode(
                episode_id=episode_id,
                source_session_id=task.session_id,
                repo_fingerprint=task.repo_fingerprint,
                started_at=task.started_at,
                ended_at=task.ended_at,
                task_text=str(spec["task_text"]),
                message_ids=list(spec["message_ids"]),
                tool_event_ids=list(spec["tool_event_ids"]),
                changed_files=list(spec["changed_files"]),
                patch=patch,
                patch_hunk_ids=_patch_hunk_ids(patch),
                commit_shas=shas,
                task_type=task.classification.get("task_type", "feature_request"),
                subtype=task.classification.get("subtype", "general"),
                classification=dict(task.classification),
                validation=dict(task.validation),
                decomposition_confidence=0.9 if shas else 0.65,
            )
        )
    task.episodes = episodes
    return episodes


def _turn_units(
    users: Sequence[Dict[str, Any]], tool_events: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    units: List[Dict[str, Any]] = []
    for user in users:
        message_id = str(user["id"])
        matching = [
            event
            for event in tool_events
            if event.get("parent_user_message_id") == message_id
            or event.get("user_message_id") == message_id
        ]
        paths = {
            str(event["changed_path"])
            for event in matching
            if event.get("changed_path")
        }
        units.append(
            {
                "task_text": user["text"],
                "message_ids": [message_id],
                "tool_event_ids": [str(event.get("id")) for event in matching],
                "changed_files": paths,
            }
        )
    if len(units) == 1 and tool_events:
        units[0]["tool_event_ids"] = [str(event.get("id")) for event in tool_events]
        units[0]["changed_files"] = {
            str(event["changed_path"])
            for event in tool_events
            if event.get("changed_path")
        }
    return units


def _distinct_surfaces(units: Sequence[Dict[str, Any]]) -> bool:
    surfaces = [set(unit["changed_files"]) for unit in units]
    return any(
        left.isdisjoint(right)
        for index, left in enumerate(surfaces)
        for right in surfaces[index + 1 :]
    )


def _paths_from_snapshots(snapshots: Iterable[Dict[str, Any]]) -> Set[str]:
    paths: Set[str] = set()
    for snapshot in snapshots:
        for diff in snapshot.get("diffs", []):
            path = diff.get("file") or diff.get("path") or diff.get("filename")
            if path:
                paths.add(str(path).replace("\\", "/"))
        patch = snapshot.get("patch", "")
        paths.update(_patch_files(str(patch)))
    return paths


def _patch_files(patch: str) -> Set[str]:
    return {
        match.group(1)
        for match in re.finditer(r"^\+\+\+ b/(.+)$", patch, flags=re.MULTILINE)
        if match.group(1) != "/dev/null"
    }


def _patch_from_snapshots(snapshots: Iterable[Dict[str, Any]], files: Set[str]) -> str:
    patches = [
        str(snapshot.get("patch", ""))
        for snapshot in snapshots
        if snapshot.get("patch")
    ]
    joined = "\n".join(patches)
    if not files:
        return joined
    sections = re.split(r"(?=^diff --git )", joined, flags=re.MULTILINE)
    return "".join(
        section
        for section in sections
        if not section.startswith("diff --git")
        or any(f" b/{path}" in section.splitlines()[0] for path in files)
    )


def _patch_hunk_ids(patch: str) -> List[str]:
    ids: List[str] = []
    current_file = ""
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            current_file = line[6:]
        elif line.startswith("@@"):
            digest = hashlib.sha256(
                f"{current_file}:{line}".encode("utf-8")
            ).hexdigest()[:16]
            ids.append(f"hunk:{digest}")
    return ids
