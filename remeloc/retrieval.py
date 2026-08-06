"""Runtime retrieval operations exposed to OpenCode as custom tools."""

from __future__ import annotations

import hashlib
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from remeloc.git_history import commit_patch, utc_now
from remeloc.repository import RepoLayout, load_graph, read_config
from remeloc.store import MemoryStore
from utils.retrieval.graph_search import build_relation_tree, render_relation_tree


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
        )
        structural = [
            item.to_dict()
            for item in store.list_structural_memories(fingerprint, node_id)
        ]
        matches.append(
            {
                "node_id": node_id,
                "score": round(score, 4),
                "relations": render_relation_tree(tree),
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
