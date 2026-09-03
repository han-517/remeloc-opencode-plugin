"""Runtime retrieval operations exposed to OpenCode as custom tools."""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Optional, Sequence, Tuple

from remeloc.compiler import classify_task
from remeloc.git_history import commit_patch, utc_now
from remeloc.repository import RepoLayout, load_graph, read_config
from remeloc.store import MemoryStore
from utils.retrieval.graph_search import build_relation_tree, render_relation_tree

GRAPH_RELATIONS = (
    "invokes",
    "invoked",
    "contains",
    "contained",
    "inherits",
    "inherited",
)

GRAPH_PATH_CONTEXT_SCHEMA_VERSION = 1
GRAPH_PATH_CONTEXT_MAX_ANCHORS = 6
GRAPH_PATH_CONTEXT_MAX_NEIGHBORS = 3
GRAPH_PATH_CONTEXT_MAX_FACTS = 6
_GRAPH_PATH_CONTEXT_RELATIONS = (
    ("imports", "imports", "out"),
    ("imported_by", "imports", "in"),
    ("invokes", "invokes", "out"),
    ("invoked_by", "invokes", "in"),
    ("inherits", "inherits", "out"),
    ("inherited_by", "inherits", "in"),
)

_RELEVANCE_STOPWORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "before",
    "by",
    "change",
    "code",
    "commit",
    "completed",
    "current",
    "do",
    "fix",
    "for",
    "from",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "repository",
    "run",
    "task",
    "the",
    "this",
    "to",
    "use",
    "when",
    "while",
    "with",
    "work",
}

_CJK_RUN_PATTERN = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]+"
)
_CJK_NGRAM_WIDTHS = (2, 3)
_MAX_CJK_RUN_CHARS = 64
_MAX_CJK_TOKENS = 256


def _relevance_tokens(text: str) -> set[str]:
    return {
        token
        for token in _tokens(text)
        if len(token) > 2 and token not in _RELEVANCE_STOPWORDS
    }


def _case_is_relevant(query: str, case: Any) -> bool:
    query_tokens = _relevance_tokens(query)
    if len(query_tokens) < 2:
        return True
    case_text = " ".join(
        [
            case.task_text,
            case.title,
            case.description,
            *case.changed_files,
            *case.changed_symbols,
        ]
    )
    overlap = query_tokens.intersection(_relevance_tokens(case_text))
    return len(overlap) >= 2


def _relation_node_ids(tree: Any) -> List[str]:
    result: List[str] = []
    stack = [tree]
    while stack:
        item = stack.pop()
        if not getattr(item, "is_omitted", False) and getattr(item, "node_id", ""):
            result.append(str(item.node_id))
        for children in getattr(item, "relations", {}).values():
            stack.extend(reversed(children))
    return result


def _tokens(text: str) -> List[str]:
    """Tokenize identifiers, paths, and bounded CJK phrases."""

    tokens: List[str] = []
    for raw_token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+", text):
        normalized = raw_token.lower()
        pieces = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw_token).lower()
        parts = [part for part in re.split(r"[_\W]+", pieces) if part]
        for token in [normalized, *parts]:
            tokens.append(token)
            if len(token) > 3 and token.endswith("s"):
                tokens.append(token[:-1])

    cjk_tokens: List[str] = []
    seen_cjk: set[str] = set()
    for raw_run in _CJK_RUN_PATTERN.findall(text):
        run = raw_run[:_MAX_CJK_RUN_CHARS]
        candidates = [raw_run] if 2 <= len(raw_run) <= _MAX_CJK_RUN_CHARS else []
        for width in _CJK_NGRAM_WIDTHS:
            candidates.extend(
                run[index : index + width]
                for index in range(max(0, len(run) - width + 1))
            )
        for candidate in candidates:
            if candidate in seen_cjk:
                continue
            seen_cjk.add(candidate)
            cjk_tokens.append(candidate)
            if len(cjk_tokens) >= _MAX_CJK_TOKENS:
                break
        if len(cjk_tokens) >= _MAX_CJK_TOKENS:
            break
    tokens.extend(cjk_tokens)
    return tokens


def _node_search_text(node_id: str, attributes: Dict[str, Any]) -> str:
    name = str(attributes.get("symbol_name") or "")
    code = str(attributes.get("code") or "")
    path = node_id.split(":", 1)[0]
    short_id = node_id.replace("/", " ").replace(".", " ").replace(":", " ")
    return " ".join([node_id, node_id, short_id, name, name, name, path, code[:2000]])


def _bm25_score(
    query_tokens: Sequence[str],
    document_tokens: Sequence[str],
    document_counts: Counter[str],
    document_frequencies: Counter[str],
    document_count: int,
    average_length: float,
) -> float:
    if not document_tokens or not average_length:
        return 0.0
    score = 0.0
    k1, b = 1.5, 0.75
    for token in query_tokens:
        term_frequency = document_counts.get(token, 0)
        if not term_frequency:
            continue
        document_frequency = document_frequencies.get(token, 0)
        inverse_frequency = math.log(
            1 + (document_count - document_frequency + 0.5) / (document_frequency + 0.5)
        )
        denominator = term_frequency + k1 * (
            1 - b + b * len(document_tokens) / average_length
        )
        score += inverse_frequency * (term_frequency * (k1 + 1)) / denominator
    return score


def _symbol_match_boost(query: str, node_id: str, name: str) -> float:
    normalized_query = query.strip().lower()
    normalized_id = node_id.lower()
    normalized_name = name.lower()
    if not normalized_query:
        return 0.0
    boost = 0.0
    if normalized_query == normalized_id:
        boost += 100.0
    if normalized_query == normalized_name:
        boost += 50.0
    if normalized_id.endswith(f":{normalized_query}") or normalized_id.endswith(
        f".{normalized_query}"
    ):
        boost += 25.0
    if normalized_query in normalized_id:
        boost += 5.0
    if normalized_query in normalized_name:
        boost += 5.0
    query_tokens = set(_tokens(query))
    if query_tokens and query_tokens.issubset(set(_tokens(node_id))):
        boost += 20.0
    return boost


def _rank_graph_nodes(graph: Any, query: str, limit: int) -> List[Tuple[float, str]]:
    query_tokens = _tokens(query)
    if not query_tokens:
        return []
    documents: List[Dict[str, Any]] = []
    document_frequencies: Counter[str] = Counter()
    for raw_node, raw_attributes in graph.nodes(data=True):
        attributes = dict(raw_attributes)
        node_type = str(attributes.get("type") or "")
        if node_type not in {"file", "class", "function"}:
            continue
        if node_type == "file" and attributes.get("symbol_kind") == "project_config":
            continue
        node_id = str(raw_node)
        tokens = _tokens(_node_search_text(node_id, attributes))
        token_counts = Counter(tokens)
        document_frequencies.update(token_counts.keys())
        documents.append(
            {
                "node_id": node_id,
                "name": str(attributes.get("symbol_name") or node_id),
                "tokens": tokens,
                "token_counts": token_counts,
            }
        )
    average_length = (
        sum(len(document["tokens"]) for document in documents) / len(documents)
        if documents
        else 0.0
    )
    scored: List[Tuple[float, str]] = []
    for document in documents:
        score = _bm25_score(
            query_tokens,
            document["tokens"],
            document["token_counts"],
            document_frequencies,
            len(documents),
            average_length,
        )
        score += _symbol_match_boost(query, document["node_id"], document["name"])
        if score > 0:
            scored.append((score, document["node_id"]))
    scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    return scored[: max(1, limit)]


def graph_symbol_search(
    layout: RepoLayout, query: str, *, max_results: int = 10
) -> Dict[str, Any]:
    graph = load_graph(layout)
    matches = []
    for score, node_id in _rank_graph_nodes(graph, query, max_results):
        attributes = graph.nodes[node_id]
        matches.append(
            {
                "node_id": node_id,
                "node_type": attributes.get("type"),
                "language": attributes.get("language"),
                "symbol_name": attributes.get("symbol_name"),
                "start_line": attributes.get("start_line"),
                "score": round(score, 4),
                "path": node_id.split(":", 1)[0],
            }
        )
    return {
        "query": query,
        "repository_root": str(layout.root),
        "path_semantics": "node paths are repository-relative",
        "matches": matches,
    }


def _validated_repository_relative_path(value: str) -> str:
    """Accept only exact, canonical repository-relative graph paths."""

    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("graph path must be a non-empty repository-relative path")
    if "\\" in value:
        raise ValueError("graph path must use repository-relative POSIX separators")
    posix_path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)
    if (
        posix_path.is_absolute()
        or windows_path.is_absolute()
        or bool(windows_path.drive)
        or any(part in {"", ".", ".."} for part in value.split("/"))
        or posix_path.as_posix() != value
    ):
        raise ValueError("graph path must be an exact repository-relative path")
    return value


def _path_context_descriptor(graph: Any, node_id: str) -> Dict[str, Any]:
    attributes = dict(graph.nodes[node_id])
    return {
        "path": str(node_id).split(":", 1)[0],
        "symbol": attributes.get("symbol_name"),
        "line": attributes.get("start_line"),
    }


def _path_context_relation_candidates(
    graph: Any,
    local_ids: Sequence[str],
    *,
    target_path: str,
    relation_name: str,
    edge_type: str,
    direction: str,
) -> List[Dict[str, Any]]:
    candidates: Dict[Tuple[Any, ...], Dict[str, Any]] = {}
    for local_id in local_ids:
        edges = (
            graph.in_edges(local_id, data=True)
            if direction == "in"
            else graph.out_edges(local_id, data=True)
        )
        for source, target, attributes in edges:
            if str(attributes.get("type") or "") != edge_type:
                continue
            neighbor_id = str(source if direction == "in" else target)
            anchor = _path_context_descriptor(graph, str(local_id))
            neighbor = _path_context_descriptor(graph, neighbor_id)
            if neighbor["path"] == target_path:
                continue
            candidate = {
                "kind": relation_name,
                "anchor_symbol": anchor["symbol"],
                "neighbor_path": neighbor["path"],
                "neighbor_symbol": neighbor["symbol"],
                "line": neighbor["line"],
                "_neighbor_id": neighbor_id,
            }
            key = (
                candidate["kind"],
                candidate["anchor_symbol"] or "",
                candidate["neighbor_path"],
                candidate["neighbor_symbol"] or "",
                candidate["line"] if candidate["line"] is not None else -1,
            )
            candidates[key] = candidate
    return [candidates[key] for key in sorted(candidates)]


def _contained_path_context_anchors(graph: Any, path: str) -> List[str]:
    """Collect and prioritize concrete symbols below one exact target file."""

    queue = [path]
    visited = {path}
    anchors: List[str] = []
    direct_owner_ids = {
        str(target)
        for _source, target, attributes in graph.out_edges(path, data=True)
        if str(attributes.get("type") or "") == "contains"
        and str(graph.nodes[target].get("type") or "") in {"class", "function"}
    }
    while queue:
        current = queue.pop(0)
        children = sorted(
            {
                str(target)
                for _source, target, attributes in graph.out_edges(current, data=True)
                if str(attributes.get("type") or "") == "contains"
                and target not in visited
            }
        )
        for child in children:
            visited.add(child)
            child_type = str(graph.nodes[child].get("type") or "")
            if child_type in {"class", "function"}:
                anchors.append(child)
            queue.append(child)
    target_stem = PurePosixPath(path).stem

    def priority(node_id: str) -> Tuple[Any, ...]:
        attributes = graph.nodes[node_id]
        symbol = str(attributes.get("symbol_name") or "")
        if symbol == target_stem:
            tier = 0
        elif symbol == f"{target_stem}.build":
            tier = 1
        elif node_id in direct_owner_ids:
            tier = 2
        elif symbol.startswith(f"{target_stem}."):
            tier = 3
        elif symbol.endswith(".build"):
            tier = 4
        else:
            tier = 5
        return (
            tier,
            attributes.get("start_line") is None,
            attributes.get("start_line") or 0,
            symbol,
            node_id,
        )

    return sorted(
        set(anchors),
        key=priority,
    )


def _bounded_path_context_facts(
    candidates: Dict[str, List[Dict[str, Any]]],
    anchor_ids: set[str],
    *,
    max_neighbors: int,
    max_facts: int,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    facts: List[Dict[str, Any]] = []
    selected_neighbors: List[str] = []
    selected_neighbor_set: set[str] = set()
    depth = 0
    while len(facts) < max_facts:
        added_at_depth = False
        for relation_name, _edge_type, _direction in _GRAPH_PATH_CONTEXT_RELATIONS:
            relation_candidates = candidates[relation_name]
            if depth >= len(relation_candidates):
                continue
            candidate = relation_candidates[depth]
            neighbor_id = candidate["_neighbor_id"]
            if (
                neighbor_id not in anchor_ids
                and neighbor_id not in selected_neighbor_set
            ):
                if len(selected_neighbors) >= max_neighbors:
                    continue
                selected_neighbors.append(neighbor_id)
                selected_neighbor_set.add(neighbor_id)
            facts.append(
                {
                    key: value
                    for key, value in candidate.items()
                    if not key.startswith("_")
                }
            )
            added_at_depth = True
            if len(facts) >= max_facts:
                break
        if not added_at_depth:
            break
        depth += 1
    return facts, selected_neighbors


def _graph_path_target_context(
    graph: Any,
    path: str,
    *,
    max_neighbors: int,
    max_facts: int,
) -> Dict[str, Any]:
    result = {
        "target": {"path": path},
        "found": False,
        "anchors": [],
        "neighbors": [],
        "facts": [],
        "omitted": {"anchors": 0, "neighbors": 0, "facts": 0},
    }
    if path not in graph or str(graph.nodes[path].get("type") or "") != "file":
        return result

    contained_anchor_ids = _contained_path_context_anchors(graph, path)
    selected_anchor_ids = contained_anchor_ids[:GRAPH_PATH_CONTEXT_MAX_ANCHORS]
    anchor_ids = {path, *selected_anchor_ids}
    relation_candidates: Dict[str, List[Dict[str, Any]]] = {}
    for relation_name, edge_type, direction in _GRAPH_PATH_CONTEXT_RELATIONS:
        if edge_type == "imports":
            local_ids = [path] if direction == "out" else [path, *selected_anchor_ids]
        else:
            local_ids = selected_anchor_ids
        relation_candidates[relation_name] = _path_context_relation_candidates(
            graph,
            local_ids,
            target_path=path,
            relation_name=relation_name,
            edge_type=edge_type,
            direction=direction,
        )

    facts, selected_neighbor_ids = _bounded_path_context_facts(
        relation_candidates,
        anchor_ids,
        max_neighbors=max_neighbors,
        max_facts=max_facts,
    )
    all_neighbor_ids = {
        candidate["_neighbor_id"]
        for relation_candidates_for_kind in relation_candidates.values()
        for candidate in relation_candidates_for_kind
        if candidate["_neighbor_id"] not in anchor_ids
    }
    all_fact_count = sum(len(items) for items in relation_candidates.values())
    return {
        "target": {"path": path},
        "found": True,
        "anchors": [
            {
                "symbol": graph.nodes[node_id].get("symbol_name"),
                "line": graph.nodes[node_id].get("start_line"),
            }
            for node_id in selected_anchor_ids
        ],
        "neighbors": [
            _path_context_descriptor(graph, node_id)
            for node_id in selected_neighbor_ids
        ],
        "facts": facts,
        "omitted": {
            "anchors": max(0, len(contained_anchor_ids) - len(selected_anchor_ids)),
            "neighbors": max(0, len(all_neighbor_ids) - len(selected_neighbor_ids)),
            "facts": max(0, all_fact_count - len(facts)),
        },
    }


def graph_path_context(
    layout: RepoLayout,
    paths: Sequence[str],
    *,
    max_neighbors: int = GRAPH_PATH_CONTEXT_MAX_NEIGHBORS,
    max_facts: int = GRAPH_PATH_CONTEXT_MAX_FACTS,
) -> Dict[str, Any]:
    """Return bounded structural context for exact repository-relative files."""

    if not 1 <= max_neighbors <= GRAPH_PATH_CONTEXT_MAX_NEIGHBORS:
        raise ValueError(
            f"max_neighbors must be between 1 and {GRAPH_PATH_CONTEXT_MAX_NEIGHBORS}"
        )
    if not 1 <= max_facts <= GRAPH_PATH_CONTEXT_MAX_FACTS:
        raise ValueError(
            f"max_facts must be between 1 and {GRAPH_PATH_CONTEXT_MAX_FACTS}"
        )
    if isinstance(paths, str):
        paths = [paths]
    normalized_paths = sorted(
        {_validated_repository_relative_path(path) for path in paths}
    )
    if not normalized_paths:
        raise ValueError("at least one graph path is required")
    graph = load_graph(layout)
    return {
        "schema_version": GRAPH_PATH_CONTEXT_SCHEMA_VERSION,
        "limits": {
            "max_neighbors": max_neighbors,
            "max_facts": max_facts,
        },
        "targets": [
            _graph_path_target_context(
                graph,
                path,
                max_neighbors=max_neighbors,
                max_facts=max_facts,
            )
            for path in normalized_paths
        ],
    }


def _concrete_contained_nodes(
    graph: Any, node_id: str, *, limit: int = 24
) -> Tuple[List[Dict[str, Any]], int]:
    """Return concrete owners below a coarse file/directory graph node."""

    concrete_types = {"class", "function"}
    queue = [node_id]
    visited = {node_id}
    matches: List[Dict[str, Any]] = []
    while queue:
        current = queue.pop(0)
        for _source, target, edge in graph.out_edges(current, data=True):
            if str(edge.get("type") or "") != "contains" or target in visited:
                continue
            visited.add(target)
            attributes = graph.nodes[target]
            target_type = str(attributes.get("type") or "")
            if target_type in concrete_types:
                matches.append(
                    {
                        "node_id": str(target),
                        "node_type": target_type,
                        "symbol_kind": attributes.get("symbol_kind"),
                        "start_line": attributes.get("start_line"),
                    }
                )
            queue.append(target)
    matches.sort(
        key=lambda item: (
            item["start_line"] is None,
            item["start_line"] or 0,
            item["node_id"],
        )
    )
    return matches[:limit], max(0, len(matches) - limit)


def _relation_resolution_is_confident(
    query: str, node_id: str, attributes: Dict[str, Any]
) -> bool:
    """Require relation expansion to resolve from identifier data, not source text."""

    normalized_query = query.strip().lower()
    normalized_id = node_id.lower()
    normalized_name = str(attributes.get("symbol_name") or "").lower()
    if not normalized_query:
        return False
    if normalized_query in {normalized_id, normalized_name}:
        return True
    if normalized_query in normalized_id:
        return True
    query_tokens = {token for token in _tokens(query) if len(token) > 2}
    identifier_tokens = {
        token for token in _tokens(f"{node_id} {normalized_name}") if len(token) > 2
    }
    return bool(query_tokens) and query_tokens.issubset(identifier_tokens)


def graph_relation_search(
    layout: RepoLayout, symbol: str, *, max_depth: int = 2
) -> Dict[str, Any]:
    graph = load_graph(layout)
    if symbol in graph:
        node_id = symbol
    else:
        ranked = _rank_graph_nodes(graph, symbol, 5)
        if not ranked:
            return {
                "ok": False,
                "query": symbol,
                "reason": "symbol_not_found",
                "repository_root": str(layout.root),
                "path_semantics": "node paths are repository-relative",
                "relation_satisfies_edit_gate": True,
                "matches": [],
            }
        node_id = ranked[0][1]
        if not _relation_resolution_is_confident(
            symbol, node_id, dict(graph.nodes[node_id])
        ):
            return {
                "ok": False,
                "query": symbol,
                "reason": "ambiguous_symbol",
                "repository_root": str(layout.root),
                "path_semantics": "node paths are repository-relative",
                "relation_satisfies_edit_gate": False,
                "guidance": (
                    "Relation expansion requires an exact/high-confidence node. "
                    "Use graph_symbol_search and retry one returned node_id."
                ),
                "matches": [
                    {
                        "node_id": candidate,
                        "node_type": graph.nodes[candidate].get("type"),
                        "score": round(score, 4),
                    }
                    for score, candidate in ranked
                ],
            }
    node_type = str(graph.nodes[node_id].get("type") or "")
    concrete_candidates: List[Dict[str, Any]] = []
    omitted_candidates = 0
    if node_type in {"directory", "file", "summary"}:
        concrete_candidates, omitted_candidates = _concrete_contained_nodes(
            graph, node_id
        )
    relation_satisfies_edit_gate = not concrete_candidates
    tree = build_relation_tree(
        graph,
        node_id,
        max_depth=max_depth,
        relations=GRAPH_RELATIONS,
    )
    store = MemoryStore(layout.database)
    fingerprint = read_config(layout)["repo_fingerprint"]
    structural: List[Dict[str, Any]] = []
    seen_memories: set[str] = set()
    for related_node in _relation_node_ids(tree):
        for item in store.list_structural_memories(fingerprint, related_node):
            if item.memory_id in seen_memories:
                continue
            seen_memories.add(item.memory_id)
            structural.append({**item.to_dict(), "matched_relation_node": related_node})
            if len(structural) >= 5:
                break
        if len(structural) >= 5:
            break
    return {
        "ok": True,
        "query": symbol,
        "node_id": node_id,
        "node_type": node_type,
        "repository_root": str(layout.root),
        "path_semantics": "node paths are repository-relative",
        "relation_satisfies_edit_gate": relation_satisfies_edit_gate,
        "edit_gate_guidance": (
            "This is a coarse file/directory node. Resolve and query the concrete "
            "class or operation that owns the intended behavior before editing."
            if concrete_candidates
            else "Relation lookup is concrete enough for the edit-boundary check."
        ),
        "more_specific_candidates": concrete_candidates,
        "more_specific_candidates_omitted": omitted_candidates,
        "relations": render_relation_tree(tree),
        "structural_memory": structural,
    }


def graph_node_source(
    layout: RepoLayout, node_id: str, *, max_lines: int = 80
) -> Dict[str, Any]:
    graph = load_graph(layout)
    if node_id not in graph:
        return {"ok": False, "error": f"graph node not found: {node_id}"}
    attributes = graph.nodes[node_id]
    code = str(attributes.get("code") or "")
    return {
        "ok": True,
        "node_id": node_id,
        "node_type": attributes.get("type"),
        "repository_root": str(layout.root),
        "path_semantics": "node paths are repository-relative",
        "source": "\n".join(code.splitlines()[:max_lines]),
        "truncated": len(code.splitlines()) > max_lines,
    }


def graph_search(
    layout: RepoLayout,
    query: str,
    *,
    max_depth: int = 2,
    max_results: int = 5,
) -> Dict[str, Any]:
    candidates = graph_symbol_search(layout, query, max_results=max_results)
    matches: List[Dict[str, Any]] = []
    for candidate in candidates["matches"]:
        relation = graph_relation_search(
            layout, candidate["node_id"], max_depth=max_depth
        )
        matches.append({**candidate, **relation})
    return {**candidates, "matches": matches}


def classify_current_task(
    problem_statement: str, hints_text: str = ""
) -> Dict[str, Any]:
    task_type, subtype = classify_task("\n".join([problem_statement, hints_text]))
    return {
        "task_type": task_type,
        "subtype": subtype,
        "source": "engineering taxonomy compatible with the paper task buckets",
    }


def get_experience(
    layout: RepoLayout,
    query: str,
    *,
    task_type: str,
    subtype: str,
) -> Dict[str, Any]:
    store = MemoryStore(layout.database)
    inventory = store.memory_inventory()
    fingerprint = read_config(layout)["repo_fingerprint"]
    memory = store.get_historical_memory(fingerprint, task_type, subtype)
    experiences: List[Dict[str, Any]] = []
    if memory is not None:
        evidence = [
            case
            for case_id in memory.evidence_case_ids
            if (case := store.get_historical_case(case_id)) is not None
            and case.status == "validated"
        ]
        if any(_case_is_relevant(query, case) for case in evidence):
            experiences.append(memory.to_dict())
    return {
        "query": query,
        "task_type": task_type,
        "subtype": subtype,
        "memory_available": bool(
            inventory["historical_cases"] or inventory["historical_memories"]
        ),
        "inventory": inventory,
        "experiences": experiences,
        "history_follow_up": (
            None
            if experiences
            else "No exact repository experience. Search compact same-repository historical cases once."
        ),
    }


def _compact_case(case: Any, *, include_patch: bool) -> Dict[str, Any]:
    payload = case.to_dict()
    if not include_patch:
        payload.pop("patch", None)
    return payload


def historical_case_search(
    layout: RepoLayout,
    query: str,
    *,
    task_type: Optional[str] = None,
    subtype: Optional[str] = None,
    limit: int = 3,
    include_patch: bool = False,
    case_ids: Sequence[str] = (),
) -> Dict[str, Any]:
    store = MemoryStore(layout.database)
    inventory = store.memory_inventory()
    selected_cases = []
    if include_patch and case_ids:
        selected_cases = [
            case
            for case_id in case_ids
            if (case := store.get_historical_case(case_id)) is not None
        ]
    else:
        selected_cases = store.search_historical_cases(
            query,
            limit=max(1, min(limit, 5)),
        )
    selected_cases = [case for case in selected_cases if _case_is_relevant(query, case)]
    if task_type:
        selected_cases = [
            case for case in selected_cases if case.task_type == task_type
        ]
    if subtype:
        selected_cases = [case for case in selected_cases if case.subtype == subtype]
    allowed_patch_ids = set(case_ids)
    return {
        "query": query,
        "memory_available": bool(
            inventory["historical_cases"] or inventory["historical_memories"]
        ),
        "inventory": inventory,
        "cases": [
            _compact_case(
                case,
                include_patch=include_patch and case.case_id in allowed_patch_ids,
            )
            for case in selected_cases
        ],
        "patch_policy": (
            "full patch returned only for selected case_ids"
            if include_patch
            else "compact cases only; select a case_id before requesting its full patch"
        ),
    }


def memory_search(
    layout: RepoLayout,
    query: str,
    *,
    task_type: Optional[str] = None,
    subtype: Optional[str] = None,
    limit: int = 8,
) -> Dict[str, Any]:
    """Compatibility aggregate; new agents should use the staged memory tools."""

    if not task_type or not subtype:
        classification = classify_current_task(query)
        task_type = task_type or str(classification["task_type"])
        subtype = subtype or str(classification["subtype"])
    experience = get_experience(
        layout,
        query,
        task_type=task_type,
        subtype=subtype,
    )
    history = historical_case_search(
        layout,
        query,
        task_type=task_type,
        subtype=subtype,
        limit=min(limit, 5),
    )
    return {
        "query": query,
        "task_type": task_type,
        "subtype": subtype,
        "memory_available": experience["memory_available"],
        "inventory": experience["inventory"],
        "historical_memories": experience["experiences"],
        "evidence_cases": history["cases"],
        "next_action": (
            "Reuse this result; do not search memory again in this session."
            if experience["memory_available"]
            else "Memory is empty. Inspect current source and use graph relations only after finding a concrete candidate."
        ),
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
    expanded = store.commit_usage(
        session_id, ("expanded", "source_confirmed", "applied")
    )
    selected_sha = next((item["sha"] for item in expanded), "")
    if selected_sha and selected_sha != candidate["sha"]:
        return {
            "ok": False,
            "error": "commit_expansion_limit_reached",
            "selected_sha": selected_sha,
        }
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
        "note": "Call commit-confirm only if this patch materially informed the final solution.",
    }


def commit_confirm(layout: RepoLayout, sha: str, session_id: str) -> Dict[str, Any]:
    """Mark the single expanded commit as evidence actually used by the task."""

    store = MemoryStore(layout.database)
    candidate = store.get_commit_candidate(sha)
    if candidate is None:
        return {"ok": False, "error": f"commit candidate not found: {sha}"}
    usage = store.commit_usage(session_id, ("expanded", "source_confirmed", "applied"))
    selected_shas = list(dict.fromkeys(item["sha"] for item in usage))
    if not selected_shas:
        return {
            "ok": False,
            "error": "commit_not_expanded",
            "sha": candidate["sha"],
        }
    if selected_shas[0] != candidate["sha"]:
        return {
            "ok": False,
            "error": "commit_expansion_limit_reached",
            "selected_sha": selected_shas[0],
        }
    usage_id = hashlib.sha256(
        f"{session_id}:commit:{candidate['sha']}:source_confirmed".encode("utf-8")
    ).hexdigest()
    store.record_evidence_usage(
        usage_id=usage_id,
        session_id=session_id,
        source_type="commit",
        source_id=candidate["sha"],
        state="source_confirmed",
        occurred_at=utc_now(),
        details={"confirmation": "materially_informed_final_solution"},
    )
    return {"ok": True, "sha": candidate["sha"], "state": "source_confirmed"}
