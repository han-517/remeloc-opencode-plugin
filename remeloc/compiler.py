"""Compile evidence into the paper's Historical and Structural Memories."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from remeloc.models import (
    HistoricalCase,
    HistoricalMemory,
    MemoryBuildResult,
    StructuralMemory,
    TaskEpisode,
)
from remeloc.store import MemoryStore


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def classify_task(text: str) -> Tuple[str, str]:
    """Conservative engineering fallback for the paper taxonomy."""

    lowered = text.lower()
    top_rules = [
        ("security", ("security", "vulnerability", "cve", "permission leak")),
        ("documentation", ("documentation", "readme", "docs", "example")),
        ("test", ("test only", "add tests", "test coverage")),
        ("refactor", ("refactor", "cleanup", "restructure")),
        (
            "bug_fix",
            (
                "fix",
                "bug",
                "regression",
                "incorrect",
                "crash",
                "error",
                "causes a ",
                "causes the ",
                "fails to ",
                "does not ",
                "doesn't ",
                "loses ",
                "unnecessary ",
                "unexpected ",
                "visible flash",
                "workaround",
                "修复",
                "解决",
                "纠正",
                "错误",
                "故障",
                "崩溃",
                "异常",
                "不正确",
                "失败",
            ),
        ),
        ("performance", ("performance", "faster", "latency", "memory usage")),
    ]
    task_type = "feature_request"
    for label, terms in top_rules:
        if any(term in lowered for term in terms):
            task_type = label
            break
    if task_type != "feature_request":
        return task_type, "general"

    subtype_rules = [
        ("plugin_extension", ("plugin", "hook", "middleware", "extension point")),
        ("cli_command", ("subcommand", "cli command", "command-line command")),
        ("cli_option", ("cli option", "command-line option", " flag ")),
        ("api_parameter", ("parameter", "keyword argument", "configuration option")),
        ("api_new", ("new api", "endpoint", "exported symbol")),
        ("storage_persistence", ("sqlite", "database", "persist", "storage", "memory")),
        ("workflow_automation", ("workflow", "background", "post-run", "automation")),
        ("observability", ("logging", "metrics", "trace", "diagnostic")),
        ("data_format", ("schema", "json", "serialization", "import", "export")),
        ("compatibility_platform", ("macos", "windows", "linux", "runtime")),
        ("ui_behavior", ("ui", "interface", "button", "render")),
    ]
    for label, terms in subtype_rules:
        if any(term in lowered for term in terms):
            return task_type, label
    return task_type, "other_feature"


def episode_to_case(episode: TaskEpisode) -> HistoricalCase:
    task_type = str(episode.classification.get("task_type") or "").strip()
    subtype = str(episode.classification.get("subtype") or "").strip()
    if not task_type or not subtype:
        task_type, subtype = classify_task(episode.task_text)
        episode.classification = {
            "task_type": task_type,
            "subtype": subtype,
            "source": "fallback_rules",
        }
    episode.task_type = task_type
    episode.subtype = subtype
    quality = (
        0.95
        if episode.commit_shas and not episode.validation.get("has_error")
        else 0.65
    )
    return HistoricalCase(
        case_id=f"agent_task:{episode.episode_id}",
        source_type="agent_task",
        repo_fingerprint=episode.repo_fingerprint,
        created_at=episode.ended_at or utc_now(),
        task_text=episode.task_text,
        title=episode.task_text.splitlines()[0][:200],
        task_type=task_type,
        subtype=subtype,
        changed_files=episode.changed_files,
        changed_symbols=episode.changed_symbols,
        patch_surface=episode.changed_files,
        patch=episode.patch,
        commit_shas=episode.commit_shas,
        source_session_id=episode.source_session_id,
        source_episode_id=episode.episode_id,
        evidence_quality=quality,
    )


def _publish_historical_projection(
    store: MemoryStore,
    repo_fingerprint: str,
    task_type: str,
    subtype: str,
) -> Optional[HistoricalMemory]:
    """Rebuild the published note only from externally validated evidence."""

    evidence = store.list_historical_cases(
        repo_fingerprint, task_type, subtype, status="validated"
    )
    if not evidence:
        store.delete_historical_memory(repo_fingerprint, task_type, subtype)
        return None
    memory = HistoricalMemory(
        repo_fingerprint=repo_fingerprint,
        task_type=task_type,
        subtype=subtype,
        content=render_historical_memory(
            repo_fingerprint,
            task_type,
            subtype,
            evidence,
            status="validated",
        ),
        evidence_case_ids=[case.case_id for case in evidence],
        status="validated",
        last_updated=utc_now(),
    )
    store.upsert_historical_memory(memory)
    return memory


def compile_case(
    *,
    store: MemoryStore,
    case: HistoricalCase,
    graph: Optional[Any] = None,
    max_structural: int = 5,
    publication_status: str = "validated",
    relevance_paths: Sequence[str] = (),
    relevance_text: str = "",
) -> MemoryBuildResult:
    """Compile evidence without exposing an unvalidated post-run candidate."""

    if publication_status not in {"draft", "validated"}:
        raise ValueError(f"unsupported publication status: {publication_status}")
    result = MemoryBuildResult(source_id=case.case_id)
    affected_before: Set[Tuple[str, str, str]] = set()
    if case.source_type == "agent_task" and case.source_session_id:
        equivalent = [
            stored
            for stored in store.list_agent_task_cases(case.source_session_id)
            if _same_agent_task_evidence(stored, case)
        ]
        if equivalent:
            canonical = next(
                (stored for stored in equivalent if stored.case_id == case.case_id),
                equivalent[0],
            )
            affected_before.update(
                (stored.repo_fingerprint, stored.task_type, stored.subtype)
                for stored in equivalent
            )
            duplicates = [
                stored.case_id
                for stored in equivalent
                if stored.case_id != canonical.case_id
            ]
            cleanup = store.delete_case_artifacts(duplicates)
            case.case_id = canonical.case_id
            case.source_episode_id = canonical.source_episode_id
            result.source_id = canonical.case_id
            if cleanup["historical_cases"]:
                result.reads.append(
                    {
                        "kind": "agent_task_deduplication",
                        "canonical_case_id": canonical.case_id,
                        "removed": cleanup,
                    }
                )
    existing = store.get_historical_case(case.case_id)
    if (
        existing is not None
        and existing.status == "validated"
        and publication_status == "draft"
    ):
        # Refresh descriptive fields from the current normalizer while preserving
        # the externally validated state and stable evidence identity.
        case.status = "validated"
        store.upsert_historical_case(case)
        affected_before.add((case.repo_fingerprint, case.task_type, case.subtype))
        published_keys: List[str] = []
        for repo_fingerprint, task_type, subtype in sorted(affected_before):
            memory = _publish_historical_projection(
                store, repo_fingerprint, task_type, subtype
            )
            if memory is not None:
                published_keys.append(memory.memory_key)
        memory_key = f"{case.repo_fingerprint}:{case.task_type}:{case.subtype}"
        result.historical_case_ids.append(case.case_id)
        result.historical_memory_candidate_keys.append(memory_key)
        result.historical_memory_keys.extend(published_keys)
        result.reads.append(
            {
                "kind": "historical_case",
                "id": case.case_id,
                "status": "validated_refreshed",
            }
        )
        return result
    case.status = publication_status
    store.upsert_historical_case(case)
    result.historical_case_ids.append(case.case_id)
    result.reads.append(
        {
            "kind": "historical_case",
            "id": case.case_id,
            "source_type": case.source_type,
            "status": publication_status,
        }
    )

    memory_key = f"{case.repo_fingerprint}:{case.task_type}:{case.subtype}"
    result.historical_memory_candidate_keys.append(memory_key)
    if publication_status == "validated":
        memory = _publish_historical_projection(
            store, case.repo_fingerprint, case.task_type, case.subtype
        )
        if memory is not None:
            result.historical_memory_keys.append(memory.memory_key)

    structural = structural_memories_from_case(
        case,
        graph=graph,
        limit=max_structural,
        relevance_paths=relevance_paths,
        relevance_text=relevance_text,
    )
    for item in structural:
        item.status = publication_status
        if store.upsert_structural_memory(item):
            result.structural_memory_ids.append(item.memory_id)
        else:
            result.skipped.append(
                {
                    "kind": "structural_memory",
                    "reason": "duplicate",
                    "id": item.memory_id,
                }
            )
    return result


def _same_agent_task_evidence(left: HistoricalCase, right: HistoricalCase) -> bool:
    """Match rebuilds by durable code evidence, never by generated prose."""

    if (
        left.source_type != "agent_task"
        or right.source_type != "agent_task"
        or left.repo_fingerprint != right.repo_fingerprint
        or left.source_session_id != right.source_session_id
        or sorted(left.changed_files) != sorted(right.changed_files)
    ):
        return False
    left_commits = sorted(set(left.commit_shas))
    right_commits = sorted(set(right.commit_shas))
    if left_commits or right_commits:
        return bool(left_commits) and left_commits == right_commits
    if not left.patch.strip() or not right.patch.strip():
        return False

    def normalize(value: str) -> str:
        return value.replace("\r\n", "\n").strip()

    return (
        hashlib.sha256(normalize(left.patch).encode("utf-8")).digest()
        == hashlib.sha256(normalize(right.patch).encode("utf-8")).digest()
    )


def review_memory_build(
    *,
    store: MemoryStore,
    run_id: str,
    decision: str,
    reviewer: str,
    reason: str = "",
) -> Dict[str, Any]:
    """Validate or reject one silent post-run build without a new memory layer."""

    if decision not in {"validated", "rejected"}:
        raise ValueError("decision must be validated or rejected")
    build = store.get_build_run(run_id)
    if build is None:
        raise ValueError(f"memory build run not found: {run_id}")
    previous = store.get_build_review(run_id)
    if previous is not None:
        if previous["decision"] != decision:
            raise ValueError(
                f"memory build {run_id} was already {previous['decision']}"
            )
        return {"ok": True, "idempotent": True, **previous}

    output = build.get("output") or {}
    case_ids = list(output.get("historical_cases") or [])
    structural_ids = list(output.get("structural_memories") or [])
    affected: Set[Tuple[str, str, str]] = set()
    cases: List[HistoricalCase] = []
    for case_id in case_ids:
        case = store.get_historical_case(str(case_id))
        if case is None:
            continue
        cases.append(case)
        affected.add((case.repo_fingerprint, case.task_type, case.subtype))
        store.set_historical_case_status(case.case_id, decision)
    for memory_id in structural_ids:
        store.set_structural_memory_status(str(memory_id), decision)

    published_keys: List[str] = []
    if decision == "validated":
        for repo_fingerprint, task_type, subtype in sorted(affected):
            memory = _publish_historical_projection(
                store, repo_fingerprint, task_type, subtype
            )
            if memory is not None:
                published_keys.append(memory.memory_key)
        for case in cases:
            for sha in case.commit_shas:
                store.record_commit_conversion(
                    sha=sha,
                    task_type=case.task_type,
                    subtype=case.subtype,
                    evidence_version=case.case_id,
                    status="validated",
                )

    reviewed_at = utc_now()
    store.record_build_review(
        run_id=run_id,
        decision=decision,
        reviewer=reviewer,
        reason=reason,
        reviewed_at=reviewed_at,
    )
    return {
        "ok": True,
        "run_id": run_id,
        "decision": decision,
        "reviewer": reviewer,
        "reason": reason,
        "reviewed_at": reviewed_at,
        "historical_cases": case_ids,
        "historical_memories": published_keys,
        "structural_memories": structural_ids,
    }


def render_historical_memory(
    repo_fingerprint: str,
    task_type: str,
    subtype: str,
    cases: Sequence[HistoricalCase],
    *,
    status: str = "validated",
) -> str:
    """Render the original Task Experience Note sections from mixed evidence."""

    path_counts = Counter(path for case in cases for path in case.changed_files)
    symbol_counts = Counter(symbol for case in cases for symbol in case.changed_symbols)
    top_paths = path_counts.most_common(8)
    top_symbols = symbol_counts.most_common(5)
    primary = top_paths[0][0] if top_paths else "the repository entry point"
    related = (
        top_paths[1][0] if len(top_paths) > 1 else "callers, configuration, and tests"
    )

    signals = (
        "\n".join(
            f"- `{path}` (from {count} evidence case{'s' if count != 1 else ''})"
            for path, count in top_paths
        )
        or "- No stable path signal yet; retrieve current code and graph relations first."
    )
    if top_symbols:
        signals += "\n" + "\n".join(
            f"- `{symbol}` (symbol signal from {count} evidence case{'s' if count != 1 else ''})"
            for symbol, count in top_symbols
        )

    surfaces = "\n".join(
        "- {case_id}: {title}; files: {files}; source: {source}.".format(
            case_id=case.case_id,
            title=case.title or case.task_text.splitlines()[0][:120],
            files=", ".join(f"`{path}`" for path in case.changed_files[:12])
            or "unknown",
            source=case.source_type,
        )
        for case in cases[-12:]
    )
    evidence_lines = "\n".join(
        f"- {case.created_at}: {case.case_id} ({case.source_type}): {case.title or case.task_text[:120]}"
        for case in cases[-20:]
    )
    latest_query = cases[-1].task_text if cases else ""
    implementation_patterns = "\n".join(
        _historical_pattern(case) for case in cases[-12:]
    )

    return f"""---
repo: {repo_fingerprint}
task_type: {task_type}
subtype: {subtype}
status: {status}
last_updated: {utc_now()[:10]}
---

# {repo_fingerprint} - {task_type}/{subtype}

## When This Applies

Use this note when the current task matches `{task_type}/{subtype}`.

## Practical Strategy

1. Start localization from `{primary}`, then verify the current implementation rather than copying an old patch.
2. Use the validated implementation patterns below to recover the prior root cause, state/control-flow change, and verification surface.
3. Inspect `{related}` and use graph relations to confirm callers, containers, shared helpers, and boundaries before editing.

## Validated Implementation Patterns

{implementation_patterns or "- No compact patch pattern could be extracted; inspect the selected case patch lazily."}

## Localization Signals

The retrieved historical cases most often changed:

{signals}

## Historical Patch Surface

{surfaces or "- No reusable patch surface has been recorded."}

## Decision Checklist

- Inspect likely shared entry points before patching leaf implementations.
- Check wrappers, registries, schema/config layers, and tests when the task crosses boundaries.
- If historical evidence names a stale or missing file, use it as a concept clue, not as the final location.

Before editing, run a graph relation search on at least one concrete candidate file, class, function, or method from the task, source reads, or the file list above. Use the graph output to look for higher-level entry points, callers, registries, configuration layers, exports, and sibling handlers.

## Common Failure Modes

- Do not assume the first matching symbol is the only required change.
- Do not patch only a low-level parser/helper until the higher-level initialization and override flow has been inspected.
- Treat this note as guidance; current repository code is the source of truth.

## Historical Evidence

{evidence_lines or "- No evidence recorded."}

## Source Query

{latest_query}
"""


def _relevance_tokens(text: str) -> Set[str]:
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return set(re.findall(r"[a-z0-9]+", expanded.lower()))


def structural_memories_from_case(
    case: HistoricalCase,
    *,
    graph: Optional[Any],
    limit: int,
    relevance_paths: Sequence[str] = (),
    relevance_text: str = "",
) -> List[StructuralMemory]:
    changed_lines = _changed_lines(case.patch)
    owners: Dict[str, Set[str]] = {}
    for path in case.changed_files:
        lines = changed_lines.get(path, set())
        if graph is None or path not in graph:
            owners.setdefault(path, set()).add(path)
            continue
        if not lines:
            owners.setdefault(path, set()).add(path)
            continue
        for line in sorted(lines):
            owner = _owner_for_line(graph, path, line)
            owners.setdefault(owner, set()).add(path)

    memories: List[StructuralMemory] = []
    normalized_relevance_paths = tuple(
        path.replace("\\", "/") for path in relevance_paths
    )
    normalized_relevance_lower = tuple(
        path.lower() for path in normalized_relevance_paths
    )
    relevance_tokens = _relevance_tokens(relevance_text)

    def relevance_score(
        item: Tuple[int, Tuple[str, Set[str]]],
    ) -> Tuple[int, int, int, int]:
        index, (owner, changed_paths) = item
        owner_path = owner.split(":", 1)[0].replace("\\", "/")
        owner_tokens = _relevance_tokens(owner_path)
        exact = int(
            owner_path.lower() in normalized_relevance_lower
            or any(path.lower() in normalized_relevance_lower for path in changed_paths)
        )
        path_overlap = max(
            (
                len(owner_tokens.intersection(_relevance_tokens(path)))
                for path in normalized_relevance_paths
            ),
            default=0,
        )
        text_overlap = len(owner_tokens.intersection(relevance_tokens))
        return (-exact, -path_overlap, -text_overlap, index)

    ranked_owners = sorted(enumerate(owners.items()), key=relevance_score)
    all_owners = [owner for _, (owner, _) in ranked_owners[:limit]]
    for owner in all_owners:
        check_nodes = (
            _check_nodes(graph, owner, all_owners) if graph is not None else []
        )
        node_type = "code node"
        if graph is not None and owner in graph:
            node_type = str(graph.nodes[owner].get("type") or node_type)
        task = _compact_text(case.title or case.task_text, 180)
        changed_paths = sorted(owners[owner])
        digest = _patch_change_digest(case.patch, paths=set(changed_paths))
        summary = (
            f"`{owner}` is a {node_type} changed for `{task}`. "
            f"Validated patch evidence in {', '.join(f'`{path}`' for path in changed_paths)}"
            f"{': ' + digest if digest else '.'}"
        )
        how_to_extend = (
            f"For similar `{case.task_type}/{case.subtype}` work, inspect `{owner}` as the ownership point, "
            "confirm the evidence pattern against current source, then check the related nodes before editing. "
            "Keep the observed state/control-flow update and its callers or UI consumers consistent."
        )
        canonical = "\n".join([owner, summary, how_to_extend, *check_nodes])
        content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        memory_seed = f"{case.case_id}:{owner}:{content_hash}"
        memory_id = (
            "structural:" + hashlib.sha256(memory_seed.encode("utf-8")).hexdigest()[:20]
        )
        memories.append(
            StructuralMemory(
                memory_id=memory_id,
                repo_fingerprint=case.repo_fingerprint,
                source_id=case.case_id,
                created_at=case.created_at,
                owner_node_id=owner,
                task_type=case.task_type,
                subtype=case.subtype,
                summary=summary,
                how_to_extend=how_to_extend,
                check_nodes=check_nodes,
                source_commit_shas=case.commit_shas,
                content_hash=content_hash,
            )
        )
    return memories


def _historical_pattern(case: HistoricalCase) -> str:
    task = _compact_text(case.title or case.task_text, 180)
    paths = ", ".join(f"`{path}`" for path in case.changed_files[:5]) or "unknown files"
    digest = _patch_change_digest(case.patch)
    detail = digest or "no compact line-level change was extractable"
    return f"- `{case.case_id}` — {task}; changed {paths}; {detail}."


def _patch_change_digest(
    patch: str,
    *,
    paths: Optional[Set[str]] = None,
    max_each: int = 3,
) -> str:
    """Return bounded, verbatim patch evidence without inventing a rationale."""

    current_path = ""
    added: List[str] = []
    removed: List[str] = []
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            current_path = line[6:]
            continue
        if line.startswith("diff --git ") or line.startswith("--- a/"):
            continue
        if paths is not None and current_path not in paths:
            continue
        target: Optional[List[str]] = None
        if line.startswith("+") and not line.startswith("+++"):
            target = added
        elif line.startswith("-") and not line.startswith("---"):
            target = removed
        if target is None:
            continue
        snippet = _compact_text(line[1:], 140)
        if not snippet or snippet in target:
            continue
        target.append(snippet)

    parts: List[str] = []
    if added:
        parts.append("added " + "; ".join(f"`{item}`" for item in added[:max_each]))
    if removed:
        parts.append(
            "replaced/removed " + "; ".join(f"`{item}`" for item in removed[:max_each])
        )
    return "; ".join(parts)


def _compact_text(text: str, limit: int) -> str:
    compact = re.sub(r"\s+", " ", text).strip().replace("`", "'")
    if len(compact) <= limit:
        return compact
    return compact[: max(0, limit - 1)].rstrip() + "…"


def _changed_lines(patch: str) -> Dict[str, Set[int]]:
    result: Dict[str, Set[int]] = {}
    current = ""
    current_line = 0
    for line in patch.splitlines():
        if line.startswith("+++ b/"):
            current = line[6:]
            result.setdefault(current, set())
            continue
        hunk = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
        if hunk:
            current_line = int(hunk.group(1))
            continue
        if not current:
            continue
        if line.startswith("+") and not line.startswith("+++"):
            result[current].add(current_line)
            current_line += 1
        elif line.startswith("-") and not line.startswith("---"):
            continue
        elif not line.startswith("\\"):
            current_line += 1
    return result


def _owner_for_line(graph: Any, path: str, line: int) -> str:
    candidates: List[Tuple[int, str]] = []
    prefix = f"{path}:"
    for node_id, attributes in graph.nodes(data=True):
        if not str(node_id).startswith(prefix):
            continue
        start = attributes.get("start_line")
        end = attributes.get("end_line")
        if isinstance(start, int) and isinstance(end, int) and start <= line <= end:
            candidates.append((end - start, str(node_id)))
    if not candidates:
        return path
    candidates.sort()
    return candidates[0][1]


def _check_nodes(graph: Any, owner: str, cochanged: Sequence[str]) -> List[str]:
    related: List[str] = [node for node in cochanged if node != owner]
    if owner in graph:
        related.extend(str(node) for node in graph.successors(owner))
        related.extend(str(node) for node in graph.predecessors(owner))
    result: List[str] = []
    for node in related:
        if node not in result and node in graph:
            result.append(node)
        if len(result) == 6:
            break
    return result
