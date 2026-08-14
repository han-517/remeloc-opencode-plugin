"""Domain models for the two paper-compatible memory layers.

Issue/PR pairs, agent tasks, and commits are evidence sources.  They are not
additional memory types: they become ``HistoricalCase`` records that update a
Historical Memory, and may also yield Structural Memories attached to graph
nodes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class HistoricalCase:
    """Normalized evidence used to update a Historical Memory note."""

    case_id: str
    source_type: str
    repo_fingerprint: str
    created_at: str
    task_text: str
    title: str = ""
    description: str = ""
    task_type: str = "feature_request"
    subtype: str = "general"
    changed_files: List[str] = field(default_factory=list)
    changed_symbols: List[str] = field(default_factory=list)
    patch_surface: List[str] = field(default_factory=list)
    patch: str = ""
    status: str = "draft"
    commit_shas: List[str] = field(default_factory=list)
    source_session_id: Optional[str] = None
    source_episode_id: Optional[str] = None
    evidence_quality: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "HistoricalCase":
        return cls(**data)


@dataclass
class HistoricalMemory:
    """Paper-compatible repository/task/subtype experience note."""

    repo_fingerprint: str
    task_type: str
    subtype: str
    content: str
    evidence_case_ids: List[str] = field(default_factory=list)
    status: str = "draft"
    last_updated: str = ""

    @property
    def memory_key(self) -> str:
        return f"{self.repo_fingerprint}:{self.task_type}:{self.subtype}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class StructuralMemory:
    """Paper-compatible experience attached to one code graph node."""

    memory_id: str
    repo_fingerprint: str
    source_id: str
    created_at: str
    owner_node_id: str
    task_type: str
    subtype: str
    summary: str
    how_to_extend: str
    status: str = "draft"
    check_nodes: List[str] = field(default_factory=list)
    source_commit_shas: List[str] = field(default_factory=list)
    content_hash: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TaskEpisode:
    """One coherent sub-task extracted from a possibly broad agent task."""

    episode_id: str
    source_session_id: str
    repo_fingerprint: str
    started_at: str
    ended_at: str
    task_text: str
    message_ids: List[str] = field(default_factory=list)
    tool_event_ids: List[str] = field(default_factory=list)
    changed_files: List[str] = field(default_factory=list)
    changed_symbols: List[str] = field(default_factory=list)
    patch: str = ""
    patch_hunk_ids: List[str] = field(default_factory=list)
    commit_shas: List[str] = field(default_factory=list)
    task_type: str = "feature_request"
    subtype: str = "general"
    classification: Dict[str, str] = field(default_factory=dict)
    validation: Dict[str, Any] = field(default_factory=dict)
    decomposition_confidence: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class AgentTask:
    """Portable export format for completed work from any agent client."""

    session_id: str
    repo_fingerprint: str
    started_at: str
    ended_at: str
    title: str
    agent_host: str = "unknown"
    task_summary: str = ""
    messages: List[Dict[str, Any]] = field(default_factory=list)
    tool_events: List[Dict[str, Any]] = field(default_factory=list)
    diff_snapshots: List[Dict[str, Any]] = field(default_factory=list)
    commit_shas: List[str] = field(default_factory=list)
    classification: Dict[str, str] = field(default_factory=dict)
    validation: Dict[str, Any] = field(default_factory=dict)
    status: str = "unknown"
    episodes: List[TaskEpisode] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["episodes"] = [episode.to_dict() for episode in self.episodes]
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AgentTask":
        raw = dict(data)
        raw["episodes"] = [
            episode if isinstance(episode, TaskEpisode) else TaskEpisode(**episode)
            for episode in raw.get("episodes", [])
        ]
        return cls(**raw)


@dataclass
class MemoryBuildResult:
    """Auditable output of one silent memory build."""

    source_id: str
    historical_case_ids: List[str] = field(default_factory=list)
    historical_memory_candidate_keys: List[str] = field(default_factory=list)
    historical_memory_keys: List[str] = field(default_factory=list)
    structural_memory_ids: List[str] = field(default_factory=list)
    skipped: List[Dict[str, str]] = field(default_factory=list)
    reads: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
