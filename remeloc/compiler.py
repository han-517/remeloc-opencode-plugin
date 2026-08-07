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
    """Classify the task intent without letting evaluator boilerplate dominate."""

    lowered = text.lower()
    feature_action = bool(
        re.search(r"\b(implement|introduce|support|expose)\b", lowered)
        or re.search(
            r"\badd\s+(?!(?:(?:an?|the)\s+)?(?:unit\s+)?"
            r"(?:tests?|documentation|docs?|readme|examples?)\b)",
            lowered,
        )
    )
    top_rules = [
        ("security", ("security", "vulnerability", "cve", "permission leak")),
        ("performance", ("performance", "faster", "latency", "memory usage")),
        ("refactor", ("refactor", "cleanup", "restructure")),
        ("bug_fix", ("fix", "bug", "regression", "incorrect", "crash", "error")),
        ("documentation", ("documentation", "readme", "docs", "example")),
        ("test", ("test only", "add tests", "test coverage")),
    ]
    task_type = "feature_request"
    for label, terms in top_rules:
        if any(term in lowered for term in terms):
            if feature_action and label in {"documentation", "test"}:
                continue
            task_type = label
            break
    if task_type != "feature_request":
        return task_type, "general"

    if re.search(
        r"\b(?:implement|introduce|add|expose)\s+`?[a-z_][a-z0-9_]*\s*\(",
        lowered,
    ):
        return task_type, "api_new"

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


def episode_to_case(
    episode: TaskEpisode, *, verification_status: str = "draft"
) -> HistoricalCase:
    task_type, subtype = classify_task(episode.task_text)
    episode.task_type = task_type
    episode.subtype = subtype
    quality = 0.95 if verification_status == "verified" else 0.75
    if not episode.commit_shas or episode.validation.get("has_error"):
        quality = min(quality, 0.65)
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
        verification_status=verification_status,
    )


def compile_case(
    *,
    store: MemoryStore,
    case: HistoricalCase,
    graph: Optional[Any] = None,
    max_structural: int = 15,
) -> MemoryBuildResult:
    """Update one Historical Memory and zero-to-many Structural Memories."""

    result = MemoryBuildResult(source_id=case.case_id)
    store.upsert_historical_case(case)
    result.historical_case_ids.append(case.case_id)
    result.reads.append(
        {
            "kind": "historical_case",
            "id": case.case_id,
            "source_type": case.source_type,
        }
    )

    existing = store.get_historical_memory(
        case.repo_fingerprint, case.task_type, case.subtype
    )
    evidence_ids = list(existing.evidence_case_ids) if existing else []
    if case.case_id not in evidence_ids:
        evidence_ids.append(case.case_id)
    evidence = [
        found
        for found in (store.get_historical_case(case_id) for case_id in evidence_ids)
        if found is not None
    ]
    verified_evidence = [
        item for item in evidence if item.verification_status == "verified"
    ]
    memory_status = "verified" if verified_evidence else "draft"
    rendered_evidence = verified_evidence or evidence
    memory = HistoricalMemory(
        repo_fingerprint=case.repo_fingerprint,
        task_type=case.task_type,
        subtype=case.subtype,
        content=render_historical_memory(
            case.repo_fingerprint,
            case.task_type,
            case.subtype,
            rendered_evidence,
            status=memory_status,
        ),
        evidence_case_ids=evidence_ids,
        status=memory_status,
        last_updated=utc_now(),
    )
    store.upsert_historical_memory(memory)
    result.historical_memory_keys.append(memory.memory_key)

    structural = structural_memories_from_case(case, graph=graph, limit=max_structural)
    for item in structural:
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


def render_historical_memory(
    repo_fingerprint: str,
    task_type: str,
    subtype: str,
    cases: Sequence[HistoricalCase],
    *,
    status: str = "draft",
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
2. Inspect `{related}` and use graph relations to find higher-level entry points, callers, registries, wrappers, or shared helpers.
3. Check consistency across callers, defaults, schemas, tests, and public APIs represented in the historical patch surface.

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


def structural_memories_from_case(
    case: HistoricalCase,
    *,
    graph: Optional[Any],
    limit: int,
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
    all_owners = list(owners)[:limit]
    for owner in all_owners:
        check_nodes = (
            _check_nodes(graph, owner, all_owners) if graph is not None else []
        )
        node_type = "code node"
        if graph is not None and owner in graph:
            node_type = str(graph.nodes[owner].get("type") or node_type)
        summary = (
            f"`{owner}` is a {node_type} that participated in a "
            f"`{case.task_type}/{case.subtype}` change evidenced by {case.source_type}."
        )
        how_to_extend = (
            f"For similar work, inspect `{owner}` as an ownership point, trace its graph relations, "
            "and keep the related nodes and patch surface consistent before editing leaf code."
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
    leaf = candidates[0][1]
    symbol = leaf[len(prefix) :]
    if "." in symbol:
        class_owner = prefix + symbol.split(".", 1)[0]
        if class_owner in graph:
            return class_owner
    return leaf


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
