"""Structural experience summaries attached to code graph nodes.

These summaries are stored outside graph pickle files as a repo-scoped JSONL
overlay. A summary becomes visible for a task only when it predates the current
issue and still points at a node that exists in the current graph.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from utils.graph.models import KnowledgeGraph


@dataclass(frozen=True)
class StructuralSummary:
    """One reusable structural experience note for a graph node."""

    repo: str
    source_instance_id: str
    created_at: str
    owner_node_id: str
    task_type: str = ""
    subtype: Optional[str] = None
    summary: str = ""
    how_to_extend: str = ""
    check_nodes: Sequence[str] = ()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "StructuralSummary":
        check_nodes = payload.get("check_nodes") or []
        if not isinstance(check_nodes, list):
            check_nodes = []
        subtype = payload.get("subtype")
        return cls(
            repo=str(payload.get("repo") or ""),
            source_instance_id=str(payload.get("source_instance_id") or ""),
            created_at=str(payload.get("created_at") or ""),
            owner_node_id=str(payload.get("owner_node_id") or ""),
            task_type=str(payload.get("task_type") or ""),
            subtype=str(subtype) if subtype else None,
            summary=str(payload.get("summary") or ""),
            how_to_extend=str(payload.get("how_to_extend") or ""),
            check_nodes=tuple(str(node_id) for node_id in check_nodes if node_id),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "repo": self.repo,
            "source_instance_id": self.source_instance_id,
            "created_at": self.created_at,
            "owner_node_id": self.owner_node_id,
            "task_type": self.task_type,
            "subtype": self.subtype,
            "summary": self.summary,
            "how_to_extend": self.how_to_extend,
            "check_nodes": list(self.check_nodes),
        }

    def compact(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "summary": self.summary,
            "how_to_extend": self.how_to_extend,
            "check_nodes": list(self.check_nodes),
            "source_instance_id": self.source_instance_id,
            "created_at": self.created_at,
        }
        if self.task_type:
            result["task_type"] = self.task_type
        if self.subtype:
            result["subtype"] = self.subtype
        return result

    def search_text(self) -> str:
        return " ".join(
            [
                self.summary,
                self.how_to_extend,
                " ".join(self.check_nodes),
                self.task_type,
                self.subtype or "",
            ]
        )


def repo_to_key(repo: str) -> str:
    """Return a stable filename-safe key for a repository name."""

    normalized = repo.strip().replace("/", "__")
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", normalized) or "unknown"


def structural_summary_path(base_dir: str | Path, repo: str) -> Path:
    return Path(base_dir) / f"{repo_to_key(repo)}.jsonl"


def load_structural_summaries(
    base_dir: str | Path,
    repo: str,
) -> List[StructuralSummary]:
    """Load all parseable summary records for ``repo``."""

    path = structural_summary_path(base_dir, repo)
    if not path.exists():
        return []

    records: List[StructuralSummary] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                record = StructuralSummary.from_dict(payload)
                if record.repo == repo:
                    records.append(record)
    return records


def append_structural_summaries(
    base_dir: str | Path,
    records: Iterable[StructuralSummary | Mapping[str, Any]],
) -> int:
    """Append valid structural summaries to their repo JSONL files."""

    grouped: Dict[str, List[StructuralSummary]] = {}
    for item in records:
        record = (
            item
            if isinstance(item, StructuralSummary)
            else StructuralSummary.from_dict(item)
        )
        if not _is_writable(record):
            continue
        grouped.setdefault(record.repo, []).append(record)

    written = 0
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    for repo, repo_records in grouped.items():
        path = structural_summary_path(base, repo)
        with path.open("a", encoding="utf-8") as handle:
            for record in repo_records:
                handle.write(json.dumps(record.to_dict(), ensure_ascii=False) + "\n")
                written += 1
    return written


def eligible_structural_summaries(
    *,
    base_dir: str | Path,
    repo: str,
    current_issue_created_at: str,
    current_instance_id: str,
    graph: KnowledgeGraph,
) -> Dict[str, List[StructuralSummary]]:
    """Return summaries visible to the current task, grouped by owner node id."""

    current_time = _parse_timestamp(current_issue_created_at)
    if current_time is None:
        return {}

    latest_by_node: Dict[str, tuple[datetime, StructuralSummary]] = {}
    for record in load_structural_summaries(base_dir, repo):
        if record.source_instance_id and record.source_instance_id == current_instance_id:
            continue
        created_time = _parse_timestamp(record.created_at)
        if created_time is None or created_time >= current_time:
            continue
        if record.owner_node_id not in graph.nodes:
            continue
        existing_check_nodes = tuple(
            node_id for node_id in record.check_nodes if node_id in graph.nodes
        )
        visible = replace(record, check_nodes=existing_check_nodes)
        current_latest = latest_by_node.get(record.owner_node_id)
        if current_latest is None or (
            created_time,
            record.source_instance_id,
        ) > (
            current_latest[0],
            current_latest[1].source_instance_id,
        ):
            latest_by_node[record.owner_node_id] = (created_time, visible)

    return {
        node_id: [record]
        for node_id, (_, record) in latest_by_node.items()
    }


def compact_summaries_by_node(
    summaries_by_node: Mapping[str, Sequence[StructuralSummary]],
) -> Dict[str, List[Dict[str, Any]]]:
    return {
        node_id: [summary.compact() for summary in summaries]
        for node_id, summaries in summaries_by_node.items()
        if summaries
    }


def _is_writable(record: StructuralSummary) -> bool:
    return bool(
        record.repo
        and record.source_instance_id
        and record.created_at
        and record.owner_node_id
        and (record.summary or record.how_to_extend)
    )


def _parse_timestamp(value: str) -> Optional[datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(f"{text}T00:00:00+00:00")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


__all__ = [
    "StructuralSummary",
    "append_structural_summaries",
    "compact_summaries_by_node",
    "eligible_structural_summaries",
    "load_structural_summaries",
    "repo_to_key",
    "structural_summary_path",
]
