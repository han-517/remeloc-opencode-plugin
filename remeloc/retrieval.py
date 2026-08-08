"""Runtime retrieval operations exposed to OpenCode as custom tools."""

from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Sequence, Tuple

from remeloc.compiler import classify_task
from remeloc.git_history import commit_patch, utc_now
from remeloc.models import HistoricalCase, StructuralMemory
from remeloc.repository import RepoLayout, load_graph, read_config
from remeloc.store import MemoryStore
from utils.graph.incremental import GRAPH_INDEX_KEY, graph_status
from utils.retrieval.graph_search import build_relation_tree, render_relation_tree

TASK_TYPE_ALIASES = {
    "bug": "bug_fix",
    "bugfix": "bug_fix",
    "bug-fix": "bug_fix",
    "fix": "bug_fix",
    "feature": "feature_request",
    "feature-request": "feature_request",
    "docs": "documentation",
    "doc": "documentation",
    "tests": "test",
    "perf": "performance",
}


def normalize_task_type(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    normalized = value.strip().lower().replace(" ", "_")
    return TASK_TYPE_ALIASES.get(normalized, normalized)


def classify_task_details(task: str) -> Dict[str, Any]:
    """Expose the paper taxonomy as an explicit first-class tool result."""

    task_type, subtype = classify_task(task)
    first_line = next((line.strip() for line in task.splitlines() if line.strip()), "")
    confidence = (
        0.9 if task_type != "feature_request" or subtype != "other_feature" else 0.65
    )
    return {
        "task_type": task_type,
        "subtype": subtype,
        "confidence": confidence,
        "normalized_task": first_line[:500],
        "taxonomy": "paper-compatible",
        "next": "Call remeloc_memory_get with task_type and subtype.",
    }


def memory_get(
    layout: RepoLayout,
    task_type: str,
    subtype: str,
    *,
    include_drafts: bool = False,
) -> Dict[str, Any]:
    """Get one compiled Historical Memory, separate from raw evidence search."""

    normalized_type = normalize_task_type(task_type) or "feature_request"
    normalized_subtype = subtype.strip().lower().replace(" ", "_")
    store = MemoryStore(layout.database)
    fingerprint = read_config(layout)["repo_fingerprint"]
    memory = store.get_historical_memory(
        fingerprint, normalized_type, normalized_subtype
    )
    visible = memory is not None and (include_drafts or memory.status == "verified")
    alternatives = [
        {
            "task_type": item.task_type,
            "subtype": item.subtype,
            "status": item.status,
            "evidence_count": len(item.evidence_case_ids),
        }
        for item in store.list_historical_memories()
        if item.task_type == normalized_type
        and (include_drafts or item.status == "verified")
        and (item.subtype != normalized_subtype or not visible)
    ][:8]
    return {
        "task_type": normalized_type,
        "subtype": normalized_subtype,
        "found": visible,
        "historical_memory": memory.to_dict() if visible and memory else None,
        "draft_available": bool(memory and memory.status != "verified"),
        "alternatives": alternatives,
        "next": (
            "Use the note as guidance, then call remeloc_graph_symbol_search."
            if visible
            else "Call remeloc_evidence_search for compact source evidence."
        ),
    }


def _case_visible(case: HistoricalCase, include_drafts: bool) -> bool:
    return include_drafts or case.verification_status == "verified"


def _compact_case(case: HistoricalCase) -> Dict[str, Any]:
    return {
        "evidence_id": case.case_id,
        "source_type": case.source_type,
        "title": case.title or case.task_text.splitlines()[0][:200],
        "description": case.description[:800],
        "task_type": case.task_type,
        "subtype": case.subtype,
        "changed_files": case.changed_files[:20],
        "changed_symbols": case.changed_symbols[:20],
        "patch_surface": case.patch_surface[:20],
        "commit_shas": case.commit_shas,
        "evidence_quality": case.evidence_quality,
        "verification_status": case.verification_status,
        "patch_chars": len(case.patch),
    }


def _tokens(value: str) -> set[str]:
    return set(re.findall(r"[a-z0-9_./:-]+", value.lower()))


def _candidate_score(candidate: Dict[str, Any], query: str) -> Tuple[int, int, str]:
    haystack = " ".join(
        [
            str(candidate.get("subject", "")),
            str(candidate.get("body", "")),
            " ".join(candidate.get("files", [])),
        ]
    )
    overlap = len(_tokens(query).intersection(_tokens(haystack)))
    subject_hit = int(query.lower() in str(candidate.get("subject", "")).lower())
    return (subject_hit, overlap, str(candidate.get("authored_at", "")))


def _record_usage(
    store: MemoryStore,
    *,
    session_id: str,
    source_type: str,
    source_id: str,
    state: str,
    details: Dict[str, Any],
) -> None:
    seed = f"{session_id}:{source_type}:{source_id}:{state}:{details}"
    store.record_evidence_usage(
        usage_id=hashlib.sha256(seed.encode("utf-8")).hexdigest(),
        session_id=session_id,
        source_type=source_type,
        source_id=source_id,
        state=state,
        occurred_at=utc_now(),
        details=details,
    )


def evidence_search(
    layout: RepoLayout,
    query: str,
    session_id: str,
    *,
    source_types: Sequence[str] = ("issue_pr", "agent_task", "commit"),
    task_type: Optional[str] = None,
    subtype: Optional[str] = None,
    limit: int = 8,
    include_drafts: bool = False,
) -> Dict[str, Any]:
    """Search compact issue/PR, Agent Task, and commit evidence uniformly."""

    store = MemoryStore(layout.database)
    wanted = {item.strip().lower() for item in source_types if item.strip()}
    normalized_type = normalize_task_type(task_type)
    pool = store.search_historical_cases(query, limit=max(limit * 4, 20))
    cases = [
        case
        for case in pool
        if case.source_type in wanted and _case_visible(case, include_drafts)
    ]
    cases.sort(
        key=lambda case: (
            case.task_type == normalized_type if normalized_type else False,
            case.subtype == subtype if subtype else False,
            case.evidence_quality,
        ),
        reverse=True,
    )
    results: List[Dict[str, Any]] = []
    for case in cases:
        item = _compact_case(case)
        item["classification_match"] = {
            "task_type": not normalized_type or case.task_type == normalized_type,
            "subtype": not subtype or case.subtype == subtype,
        }
        results.append(item)

    if "commit" in wanted:
        commits = store.search_commit_candidates(query, limit=max(limit * 4, 20))
        commits.sort(key=lambda item: _candidate_score(item, query), reverse=True)
        for candidate in commits:
            results.append(
                {
                    "evidence_id": f"commit:{candidate['sha']}",
                    "source_type": "commit",
                    "title": candidate.get("subject", ""),
                    "description": str(candidate.get("body", ""))[:800],
                    "changed_files": candidate.get("files", [])[:20],
                    "commit_shas": [candidate["sha"]],
                    "memory_created": candidate.get("memory_created", False),
                    "verification_status": "lazy_candidate",
                }
            )

    selected = results[:limit]
    for item in selected:
        source_type = str(item["source_type"])
        source_id = str(item["evidence_id"])
        if source_type == "commit":
            source_id = source_id.removeprefix("commit:")
        _record_usage(
            store,
            session_id=session_id,
            source_type=source_type,
            source_id=source_id,
            state="retrieved",
            details={"query": query, "tool": "evidence_search"},
        )
    return {
        "query": query,
        "source_types": sorted(wanted),
        "results": selected,
        "returned": len(selected),
        "patches_included": False,
        "next": "Expand only a relevant evidence_id with remeloc_evidence_expand.",
    }


def evidence_expand(
    layout: RepoLayout,
    evidence_id: str,
    session_id: str,
    *,
    max_chars: int = 60000,
) -> Dict[str, Any]:
    """Expand one selected evidence record and mark it used by this task."""

    store = MemoryStore(layout.database)
    max_chars = max(2000, min(max_chars, 200000))
    if evidence_id.startswith("commit:"):
        sha = evidence_id.removeprefix("commit:")
        candidate = store.get_commit_candidate(sha)
        if candidate is None:
            return {"ok": False, "error": f"commit candidate not found: {sha}"}
        patch = commit_patch(layout.root, candidate["sha"])
        source_type = "commit"
        source_id = candidate["sha"]
        evidence: Dict[str, Any] = {"candidate": candidate}
    else:
        case = store.get_historical_case(evidence_id)
        if case is None:
            return {
                "ok": False,
                "error": f"historical evidence not found: {evidence_id}",
            }
        patch = case.patch
        source_type = case.source_type
        source_id = case.case_id
        evidence = case.to_dict()
        evidence["patch"] = ""
        evidence["task_text"] = case.task_text[:12000]

    truncated = len(patch) > max_chars
    rendered_patch = patch[:max_chars]
    if truncated:
        rendered_patch += f"\n\n... {len(patch) - max_chars} patch characters omitted"
    _record_usage(
        store,
        session_id=session_id,
        source_type=source_type,
        source_id=source_id,
        state="expanded",
        details={"patch_chars": len(patch), "tool": "evidence_expand"},
    )
    return {
        "ok": True,
        "evidence_id": evidence_id,
        "source_type": source_type,
        "evidence": evidence,
        "patch": rendered_patch,
        "patch_chars": len(patch),
        "truncated": truncated,
        "memory_created": False if source_type == "commit" else True,
        "note": (
            "Used commit conversion remains deferred to silent post-run."
            if source_type == "commit"
            else "This evidence already contributes to the two memory layers."
        ),
    }


def _symbol_score(query: str, node_id: str) -> float:
    lowered = query.lower()
    node_lower = node_id.lower()
    leaf = node_lower.rsplit(":", 1)[-1].rsplit(".", 1)[-1]
    if lowered == node_lower or lowered == leaf:
        return 1.0
    if lowered in leaf:
        return 0.95 - min(len(leaf) - len(lowered), 100) / 1000
    if lowered in node_lower:
        return 0.88 - min(len(node_lower) - len(lowered), 500) / 5000
    return SequenceMatcher(None, lowered, leaf).ratio() * 0.75


def _visible_structural(
    store: MemoryStore,
    memories: Sequence[StructuralMemory],
    include_drafts: bool,
) -> List[StructuralMemory]:
    if include_drafts:
        return list(memories)
    visible: List[StructuralMemory] = []
    for memory in memories:
        case = store.get_historical_case(memory.source_id)
        if case is not None and case.verification_status == "verified":
            visible.append(memory)
    return visible


def _memory_node_ids(graph: Any, node_id: str) -> List[str]:
    """Include former stable IDs that alias to the current graph node."""

    index = graph.graph.get(GRAPH_INDEX_KEY, {})
    aliases = index.get("node_aliases", {}) if isinstance(index, dict) else {}
    result = {node_id}
    changed = True
    while changed:
        changed = False
        for old_id, new_id in aliases.items():
            if new_id in result and old_id not in result:
                result.add(old_id)
                changed = True
    return sorted(result)


def _resolve_node_alias(graph: Any, node_id: str) -> str:
    index = graph.graph.get(GRAPH_INDEX_KEY, {})
    aliases = index.get("node_aliases", {}) if isinstance(index, dict) else {}
    resolved = node_id
    visited = {resolved}
    while resolved in aliases:
        candidate = str(aliases[resolved])
        if candidate in visited:
            break
        resolved = candidate
        visited.add(resolved)
    return resolved


def _node_structural_memories(
    store: MemoryStore,
    fingerprint: str,
    graph: Any,
    node_id: str,
    include_drafts: bool,
) -> List[StructuralMemory]:
    memories: Dict[str, StructuralMemory] = {}
    for candidate in _memory_node_ids(graph, node_id):
        for memory in store.list_structural_memories(fingerprint, candidate):
            memories[memory.memory_id] = memory
    return _visible_structural(store, list(memories.values()), include_drafts)


def graph_symbol_search(
    layout: RepoLayout,
    query: str,
    *,
    limit: int = 8,
    include_drafts: bool = False,
) -> Dict[str, Any]:
    """Return candidate graph nodes only; relation expansion is a separate tool."""

    graph = load_graph(layout)
    freshness = graph_status(graph, str(layout.root))
    store = MemoryStore(layout.database)
    fingerprint = read_config(layout)["repo_fingerprint"]
    scored = [(_symbol_score(query, str(node)), str(node)) for node in graph.nodes]
    scored = [item for item in scored if item[0] >= 0.3]
    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    matches = []
    for score, node_id in scored[:limit]:
        attributes = graph.nodes[node_id]
        structural = _node_structural_memories(
            store,
            fingerprint,
            graph,
            node_id,
            include_drafts,
        )
        matches.append(
            {
                "node_id": node_id,
                "score": round(score, 4),
                "node_type": attributes.get("type", "unknown"),
                "start_line": attributes.get("start_line"),
                "end_line": attributes.get("end_line"),
                "structural_memory_count": len(structural),
            }
        )
    return {
        "query": query,
        "matches": matches,
        "relations_included": False,
        "next": "Choose an exact node_id and call remeloc_graph_relation_search.",
        "graph": freshness,
    }


def graph_relation_search(
    layout: RepoLayout,
    node_id: str,
    *,
    max_depth: int = 2,
    max_children: int = 8,
    relations: Sequence[str] = (
        "invokes",
        "invoked",
        "contains",
        "contained",
        "imports",
    ),
    max_chars: int = 20000,
    include_drafts: bool = False,
) -> Dict[str, Any]:
    """Expand one exact node with bounded relations and attached Structural Memory."""

    graph = load_graph(layout)
    freshness = graph_status(graph, str(layout.root))
    requested_node_id = node_id
    node_id = _resolve_node_alias(graph, node_id)
    if node_id not in graph:
        suggestions = graph_symbol_search(
            layout, node_id, limit=5, include_drafts=include_drafts
        )["matches"]
        return {
            "ok": False,
            "error": f"graph node not found: {node_id}",
            "suggestions": suggestions,
        }
    max_depth = max(0, min(max_depth, 3))
    max_children = max(1, min(max_children, 20))
    max_chars = max(2000, min(max_chars, 50000))
    tree = build_relation_tree(
        graph,
        node_id,
        max_depth=max_depth,
        relations=relations,
        max_children=max_children,
    )
    rendered = render_relation_tree(tree)
    relation_chars_total = len(rendered)
    truncated = relation_chars_total > max_chars
    if truncated:
        marker = "\n... relation output truncated by character budget"
        rendered = rendered[: max_chars - len(marker)] + marker
    store = MemoryStore(layout.database)
    fingerprint = read_config(layout)["repo_fingerprint"]
    structural = _node_structural_memories(
        store,
        fingerprint,
        graph,
        node_id,
        include_drafts,
    )
    return {
        "ok": True,
        "requested_node_id": requested_node_id,
        "resolved_alias": node_id if node_id != requested_node_id else None,
        "node_id": node_id,
        "relations": rendered,
        "relation_chars": len(rendered),
        "relation_chars_total": relation_chars_total,
        "truncated": truncated,
        "max_depth": max_depth,
        "max_children": max_children,
        "structural_memory": [item.to_dict() for item in structural],
        "graph": freshness,
        "source_read": "Use OpenCode's native Read tool on the node's file and line range.",
    }


def graph_search(
    layout: RepoLayout,
    query: str,
    *,
    max_depth: int = 2,
    max_results: int = 5,
) -> Dict[str, Any]:
    graph = load_graph(layout)
    lowered = query.lower()
    scored: List[Any] = []
    for node in graph.nodes:
        node_text = str(node)
        node_lower = node_text.lower()
        if lowered == node_lower:
            score = 1.0
        elif lowered in node_lower:
            score = 0.9 - min(len(node_lower) - len(lowered), 1000) / 10000
        else:
            score = SequenceMatcher(None, lowered, node_lower).ratio()
        if score >= 0.35:
            scored.append((score, node_text))
    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))

    store = MemoryStore(layout.database)
    fingerprint = read_config(layout)["repo_fingerprint"]
    matches: List[Dict[str, Any]] = []
    for score, node_id in scored[:max_results]:
        tree = build_relation_tree(
            graph,
            node_id,
            max_depth=max_depth,
            relations=("invokes", "invoked", "contains", "contained", "imports"),
            max_children=8,
        )
        structural = [
            item.to_dict()
            for item in store.list_structural_memories(fingerprint, node_id)
        ]
        rendered = render_relation_tree(tree)
        if len(rendered) > 20000:
            rendered = rendered[:20000] + "\n... relation output truncated"
        matches.append(
            {
                "node_id": node_id,
                "score": round(score, 4),
                "relations": rendered,
                "structural_memory": structural,
            }
        )
    return {"query": query, "matches": matches}


def memory_search(
    layout: RepoLayout,
    query: str,
    *,
    task_type: Optional[str] = None,
    subtype: Optional[str] = None,
    limit: int = 8,
) -> Dict[str, Any]:
    store = MemoryStore(layout.database)
    cases = store.search_historical_cases(query, limit=limit)
    memories = store.list_historical_memories()
    if task_type:
        memories = [memory for memory in memories if memory.task_type == task_type]
    if subtype:
        memories = [memory for memory in memories if memory.subtype == subtype]
    relevant_keys = {(case.task_type, case.subtype) for case in cases}
    selected = [
        memory
        for memory in memories
        if not relevant_keys or (memory.task_type, memory.subtype) in relevant_keys
    ]
    return {
        "query": query,
        "historical_memories": [memory.to_dict() for memory in selected[:4]],
        "evidence_cases": [case.to_dict() for case in cases],
    }


def commit_search(
    layout: RepoLayout, query: str, session_id: str, limit: int = 8
) -> Dict[str, Any]:
    store = MemoryStore(layout.database)
    candidates = store.search_commit_candidates(query, limit=limit)
    for candidate in candidates:
        usage_id = hashlib.sha256(
            f"{session_id}:commit:{candidate['sha']}:retrieved:{query}".encode("utf-8")
        ).hexdigest()
        store.record_evidence_usage(
            usage_id=usage_id,
            session_id=session_id,
            source_type="commit",
            source_id=candidate["sha"],
            state="retrieved",
            occurred_at=utc_now(),
            details={"query": query},
        )
    return {
        "query": query,
        "candidates": candidates,
        "memory_created": False,
        "note": "Search only indexes commit metadata. Expand a relevant commit to use its patch.",
    }


def commit_expand(layout: RepoLayout, sha: str, session_id: str) -> Dict[str, Any]:
    store = MemoryStore(layout.database)
    candidate = store.get_commit_candidate(sha)
    if candidate is None:
        return {"ok": False, "error": f"commit candidate not found: {sha}"}
    patch = commit_patch(layout.root, candidate["sha"])
    usage_id = hashlib.sha256(
        f"{session_id}:commit:{candidate['sha']}:expanded".encode("utf-8")
    ).hexdigest()
    store.record_evidence_usage(
        usage_id=usage_id,
        session_id=session_id,
        source_type="commit",
        source_id=candidate["sha"],
        state="expanded",
        occurred_at=utc_now(),
        details={"patch_chars": len(patch)},
    )
    return {
        "ok": True,
        "candidate": candidate,
        "patch": patch,
        "memory_created": False,
        "note": "This commit is eligible for conversion only in the silent post-run stage.",
    }
