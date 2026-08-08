"""File-granular construction and incremental maintenance of the code graph."""

from __future__ import annotations

import ast
import hashlib
import os
import subprocess
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import networkx as nx

from utils.graph.analyzer import (
    analyze_source,
    find_imports,
    is_skip_dir,
    read_python_source,
)
from utils.graph.builder import (
    add_imports,
    analyze_init,
    analyze_invokes,
    find_all_possible_callee,
)
from utils.graph.models import EdgeType, NodeType

GRAPH_INDEX_KEY = "remeloc_index"
GRAPH_FORMAT_VERSION = 2
SEMANTIC_EDGE_TYPES = {
    EdgeType.IMPORTS.value,
    EdgeType.INVOKES.value,
    EdgeType.INHERITS.value,
}


@dataclass(frozen=True)
class ParsedFile:
    """Serializable inputs needed to replace one file-owned graph unit."""

    filename: str
    path: Path
    code: str
    source_hash: str
    nodes: List[Dict[str, Any]]
    imports: List[Dict[str, Any]]


@dataclass(frozen=True)
class ParseOutcome:
    filename: str
    path: Path
    source_hash: str
    code: str
    parsed: Optional[ParsedFile]
    error: Optional[str]


@dataclass(frozen=True)
class GraphUpdateResult:
    mode: str
    reason: str
    revision: int
    direct_files: List[str]
    affected_files: List[str]
    added_files: List[str]
    modified_files: List[str]
    deleted_files: List[str]
    stale_files: List[str]
    nodes: int
    edges: int
    changed: bool = True
    fallback_reason: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mode": self.mode,
            "reason": self.reason,
            "revision": self.revision,
            "direct_files": self.direct_files,
            "affected_files": self.affected_files,
            "added_files": self.added_files,
            "modified_files": self.modified_files,
            "deleted_files": self.deleted_files,
            "stale_files": self.stale_files,
            "nodes": self.nodes,
            "edges": self.edges,
            "changed": self.changed,
            "fallback_reason": self.fallback_reason,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _head_sha(repo_path: str) -> str:
    result = subprocess.run(
        ["git", "-C", repo_path, "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def _is_supported_path(filename: str) -> bool:
    return filename.endswith(".py") and not is_skip_dir(filename)


def discover_source_files(repo_path: str) -> List[str]:
    """Return Git-visible Python files, falling back to a pruned filesystem walk."""

    result = subprocess.run(
        [
            "git",
            "-C",
            repo_path,
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            "*.py",
        ],
        check=False,
        capture_output=True,
    )
    files: Set[str] = set()
    if result.returncode == 0:
        for raw in result.stdout.split(b"\0"):
            if not raw:
                continue
            filename = os.path.normpath(os.fsdecode(raw))
            path = Path(repo_path, filename)
            if (
                _is_supported_path(filename)
                and path.is_file()
                and not path.is_symlink()
            ):
                files.add(filename)
        return sorted(files)

    for root, directories, names in os.walk(repo_path):
        directories[:] = [
            name
            for name in directories
            if not is_skip_dir(os.path.relpath(Path(root, name), repo_path))
        ]
        for name in names:
            path = Path(root, name)
            filename = os.path.normpath(os.path.relpath(path, repo_path))
            if (
                _is_supported_path(filename)
                and path.is_file()
                and not path.is_symlink()
            ):
                files.add(filename)
    return sorted(files)


def _hash_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _scope_hash(files: Iterable[str]) -> str:
    value = "\0".join(sorted(files)).encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(value).hexdigest()


def _parse_file(repo_path: str, filename: str) -> ParseOutcome:
    path = Path(repo_path, filename)
    try:
        source_hash = _hash_bytes(path)
    except OSError as exc:
        return ParseOutcome(filename, path, "", "", None, str(exc))
    try:
        code = read_python_source(str(path))
        nodes = analyze_source(code, str(path))
        imports = find_imports(str(path), repo_path)
    except (LookupError, SyntaxError, UnicodeDecodeError, OSError) as exc:
        code = ""
        try:
            code = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        return ParseOutcome(filename, path, source_hash, code, None, str(exc))
    parsed = ParsedFile(filename, path, code, source_hash, nodes, imports)
    return ParseOutcome(filename, path, source_hash, code, parsed, None)


def _owner_for_node(graph: nx.MultiDiGraph, node: str) -> Optional[str]:
    attributes = graph.nodes.get(node, {})
    owner = attributes.get("owner_file")
    if owner:
        return str(owner)
    node_type = attributes.get("type")
    if node_type == NodeType.FILE.value:
        return str(node)
    if ":" in str(node):
        return str(node).split(":", 1)[0]
    return None


def _edge_owner(
    graph: nx.MultiDiGraph, source: str, attributes: Mapping[str, Any]
) -> Optional[str]:
    value = attributes.get("owner_file")
    return str(value) if value else _owner_for_node(graph, source)


def _has_typed_edge(
    graph: nx.MultiDiGraph, source: str, target: str, edge_type: str
) -> bool:
    data = graph.get_edge_data(source, target, default={})
    return any(item.get("type") == edge_type for item in data.values())


def _add_contains(
    graph: nx.MultiDiGraph,
    source: str,
    target: str,
    owner_file: Optional[str] = None,
) -> None:
    if _has_typed_edge(graph, source, target, EdgeType.CONTAINS.value):
        return
    attributes: Dict[str, Any] = {"type": EdgeType.CONTAINS.value}
    if owner_file:
        attributes["owner_file"] = owner_file
    graph.add_edge(source, target, **attributes)


def _ensure_file_directory(
    graph: nx.MultiDiGraph, filename: str, *, link_file: bool = True
) -> str:
    graph.add_node("/", type=NodeType.DIRECTORY.value)
    parent = "/"
    current = ""
    parts = Path(filename).parts[:-1]
    for part in parts:
        current = os.path.join(current, part) if current else part
        graph.add_node(current, type=NodeType.DIRECTORY.value)
        _add_contains(graph, parent, current)
        parent = current
    if link_file:
        _add_contains(graph, parent, filename, filename)
    return parent


def _add_file_structure(graph: nx.MultiDiGraph, parsed: ParsedFile) -> None:
    filename = parsed.filename
    graph.add_node(
        filename,
        type=NodeType.FILE.value,
        code=parsed.code,
        owner_file=filename,
        content_hash=parsed.source_hash,
        parse_status="ok",
        stale=False,
    )
    _ensure_file_directory(graph, filename)
    for node in parsed.nodes:
        full_name = f"{filename}:{node['name']}"
        graph.add_node(
            full_name,
            type=node["type"].value,
            code=node["code"],
            start_line=node["start_line"],
            end_line=node["end_line"],
            owner_file=filename,
            stale=False,
        )
    for node in parsed.nodes:
        full_name = f"{filename}:{node['name']}"
        name_parts = node["name"].split(".")
        parent = (
            filename
            if len(name_parts) == 1
            else f"{filename}:{'.'.join(name_parts[:-1])}"
        )
        if parent in graph:
            _add_contains(graph, parent, full_name, filename)


def _add_invalid_file(
    graph: nx.MultiDiGraph, outcome: ParseOutcome, *, stale: bool
) -> None:
    graph.add_node(
        outcome.filename,
        type=NodeType.FILE.value,
        code=outcome.code,
        owner_file=outcome.filename,
        content_hash=outcome.source_hash,
        parse_status="error",
        parse_error=outcome.error,
        stale=stale,
    )
    _ensure_file_directory(graph, outcome.filename)


def _file_record(outcome: ParseOutcome) -> Dict[str, Any]:
    parsed = outcome.parsed
    if parsed is None:
        return {
            "source_hash": outcome.source_hash,
            "indexed_hash": "",
            "parse_status": "error",
            "error": outcome.error,
            "raw_imports": [],
            "exported_symbols": [],
        }
    return {
        "source_hash": parsed.source_hash,
        "indexed_hash": parsed.source_hash,
        "parse_status": "ok",
        "error": None,
        "raw_imports": parsed.imports,
        "exported_symbols": [str(node["name"]) for node in parsed.nodes],
    }


def _annotate_edge_owners(graph: nx.MultiDiGraph) -> None:
    for source, _, _, attributes in graph.edges(keys=True, data=True):
        if attributes.get("owner_file"):
            continue
        owner = _owner_for_node(graph, source)
        if owner:
            attributes["owner_file"] = owner


def _resolve_imports(
    graph: nx.MultiDiGraph,
    repo_path: str,
    files: Iterable[str],
    records: Mapping[str, Mapping[str, Any]],
) -> None:
    for filename in sorted(set(files)):
        record = records.get(filename, {})
        if filename not in graph or record.get("parse_status") != "ok":
            continue
        imports = list(record.get("raw_imports", []))
        add_imports(filename, imports, graph, repo_path)


def _global_names(graph: nx.MultiDiGraph) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = defaultdict(list)
    for node in graph.nodes:
        result[str(node).split(":")[-1].split(".")[-1]].append(str(node))
    return result


def _resolve_relations(
    graph: nx.MultiDiGraph,
    repo_path: str,
    files: Iterable[str],
    *,
    fuzzy_search: bool,
    global_import: bool,
) -> None:
    selected = set(files)
    global_name_dict = _global_names(graph) if global_import else {}
    candidates = [
        (str(node), dict(attributes))
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") in {NodeType.CLASS.value, NodeType.FUNCTION.value}
        and _owner_for_node(graph, str(node)) in selected
    ]
    for node, attributes in candidates:
        caller_code_tree = ast.parse(graph.nodes[node]["code"])
        callee_nodes, callee_alias = find_all_possible_callee(node, graph)
        if fuzzy_search:
            callee_name_dict: Dict[str, Any] = defaultdict(list)
            for callee_node in set(callee_nodes):
                callee_name = callee_node.split(":")[-1].split(".")[-1]
                callee_name_dict[callee_name].append(callee_node)
            for alias, callee_node in callee_alias.items():
                callee_name_dict[alias].append(callee_node)
        else:
            callee_name_dict = {
                callee_node.split(":")[-1].split(".")[-1]: callee_node
                for callee_node in callee_nodes[::-1]
            }
            callee_name_dict.update(callee_alias)

        if attributes.get("type") == NodeType.CLASS.value:
            invocations, inheritances = analyze_init(
                node, caller_code_tree, graph, repo_path
            )
        else:
            invocations = analyze_invokes(node, caller_code_tree, graph, repo_path)
            inheritances = []
        owner = _owner_for_node(graph, node)
        for edge_type, names in (
            (EdgeType.INVOKES.value, invocations),
            (EdgeType.INHERITS.value, inheritances),
        ):
            for callee_name in set(names):
                resolved = callee_name_dict.get(callee_name)
                if resolved:
                    targets = resolved if isinstance(resolved, list) else [resolved]
                elif global_import:
                    targets = global_name_dict.get(callee_name, [])
                else:
                    targets = []
                for target in targets:
                    graph.add_edge(
                        node,
                        target,
                        type=edge_type,
                        owner_file=owner,
                    )


def _clear_owned_semantic_edges(
    graph: nx.MultiDiGraph, owner_files: Iterable[str]
) -> None:
    owners = set(owner_files)
    removals = []
    for source, target, key, attributes in graph.edges(keys=True, data=True):
        if (
            attributes.get("type") in SEMANTIC_EDGE_TYPES
            and _edge_owner(graph, str(source), attributes) in owners
        ):
            removals.append((source, target, key))
    graph.remove_edges_from(removals)


def _remove_owned_nodes(graph: nx.MultiDiGraph, filename: str) -> None:
    removals = [
        node for node in graph.nodes if _owner_for_node(graph, str(node)) == filename
    ]
    graph.remove_nodes_from(removals)


def _rebuild_directories(graph: nx.MultiDiGraph) -> None:
    directories = [
        node
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.DIRECTORY.value
    ]
    graph.remove_nodes_from(directories)
    graph.add_node("/", type=NodeType.DIRECTORY.value)
    files = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.FILE.value
    ]
    for filename in sorted(files):
        _ensure_file_directory(graph, filename)


def _base_index(
    repo_path: str,
    files: Sequence[str],
    records: Dict[str, Dict[str, Any]],
    *,
    fuzzy_search: bool,
    global_import: bool,
    revision: int,
    mode: str,
    aliases: Optional[Dict[str, str]] = None,
    last_update: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    stale_files = sorted(
        filename
        for filename, record in records.items()
        if record.get("parse_status") != "ok"
    )
    return {
        "format_version": GRAPH_FORMAT_VERSION,
        "revision": revision,
        "mode": mode,
        "updated_at": _utc_now(),
        "head_sha": _head_sha(repo_path),
        "source_scope_hash": _scope_hash(files),
        "options": {
            "fuzzy_search": fuzzy_search,
            "global_import": global_import,
        },
        "files": records,
        "stale_files": stale_files,
        "node_aliases": aliases or {},
        "last_update": last_update or {},
    }


def build_graph(
    repo_path: str, fuzzy_search: bool = True, global_import: bool = False
) -> nx.MultiDiGraph:
    """Build the same graph semantics while attaching file-owned index metadata."""

    files = discover_source_files(repo_path)
    graph = nx.MultiDiGraph()
    graph.add_node("/", type=NodeType.DIRECTORY.value)
    records: Dict[str, Dict[str, Any]] = {}
    valid_files: List[str] = []
    for filename in files:
        outcome = _parse_file(repo_path, filename)
        records[filename] = _file_record(outcome)
        if outcome.parsed is None:
            _add_invalid_file(graph, outcome, stale=True)
            continue
        _add_file_structure(graph, outcome.parsed)
        valid_files.append(filename)
    _resolve_imports(graph, repo_path, valid_files, records)
    _resolve_relations(
        graph,
        repo_path,
        valid_files,
        fuzzy_search=fuzzy_search,
        global_import=global_import,
    )
    _annotate_edge_owners(graph)
    graph.graph[GRAPH_INDEX_KEY] = _base_index(
        repo_path,
        files,
        records,
        fuzzy_search=fuzzy_search,
        global_import=global_import,
        revision=1,
        mode="full",
        last_update={
            "reason": "initial_build",
            "direct_files": files,
            "affected_files": files,
        },
    )
    return graph


def _normalize_changed_path(repo_path: str, value: str) -> Optional[str]:
    root = Path(repo_path).resolve()
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve(strict=False)
    try:
        relative = candidate.relative_to(root)
    except ValueError:
        return None
    filename = os.path.normpath(str(relative))
    return filename if _is_supported_path(filename) else None


def _detect_changes(
    graph: nx.MultiDiGraph,
    repo_path: str,
    changed_paths: Optional[Sequence[str]],
) -> Tuple[Set[str], Set[str], Set[str], List[str]]:
    index = graph.graph.get(GRAPH_INDEX_KEY, {})
    records: Dict[str, Dict[str, Any]] = index.get("files", {})
    current_files = discover_source_files(repo_path)
    current = set(current_files)
    stored = set(records)
    added = current - stored
    deleted = stored - current
    modified: Set[str] = set()
    if changed_paths is None:
        candidates = current & stored
    else:
        candidates = {
            normalized
            for value in changed_paths
            if (normalized := _normalize_changed_path(repo_path, value)) is not None
        } & current
    for filename in candidates:
        try:
            current_hash = _hash_bytes(Path(repo_path, filename))
        except OSError:
            continue
        if current_hash != records.get(filename, {}).get("source_hash"):
            modified.add(filename)
    return added, modified, deleted, current_files


def _old_dependents(graph: nx.MultiDiGraph, changed_files: Iterable[str]) -> Set[str]:
    changed = set(changed_files)
    affected = set(changed)
    queue: deque[str] = deque(
        str(node)
        for node in graph.nodes
        if _owner_for_node(graph, str(node)) in changed
    )
    visited: Set[str] = set(queue)
    while queue:
        target = queue.popleft()
        for source, _, _, attributes in graph.in_edges(target, keys=True, data=True):
            edge_type = attributes.get("type")
            if edge_type not in SEMANTIC_EDGE_TYPES:
                continue
            owner = _owner_for_node(graph, str(source))
            if owner:
                affected.add(owner)
            if edge_type == EdgeType.IMPORTS.value and owner:
                owner_node = owner
                if owner_node in graph and owner_node not in visited:
                    visited.add(owner_node)
                    queue.append(owner_node)
    return affected


def _module_name(filename: str) -> str:
    normalized = filename.replace("\\", "/")
    if normalized.endswith("/__init__.py"):
        normalized = normalized[: -len("/__init__.py")]
    elif normalized.endswith(".py"):
        normalized = normalized[:-3]
    return normalized.replace("/", ".")


def _import_candidates(raw_import: Mapping[str, Any]) -> Set[str]:
    module = str(raw_import.get("module") or "")
    if raw_import.get("type") == "import":
        return {module} if module else set()
    candidates = {module} if module else set()
    for entity in raw_import.get("entities", []):
        name = str(entity.get("name") or "")
        if name and name != "*":
            candidates.add(f"{module}.{name}" if module else name)
    return candidates


def _unresolved_dependents(
    records: Mapping[str, Mapping[str, Any]], new_files: Iterable[str]
) -> Set[str]:
    modules = {_module_name(filename) for filename in new_files}
    affected: Set[str] = set()
    for filename, record in records.items():
        for raw_import in record.get("raw_imports", []):
            candidates = _import_candidates(raw_import)
            if any(
                module == candidate
                or module.startswith(candidate + ".")
                or candidate.startswith(module + ".")
                for module in modules
                for candidate in candidates
                if module and candidate
            ):
                affected.add(filename)
                break
    return affected


def _rename_aliases(
    graph: nx.MultiDiGraph,
    records: Mapping[str, Mapping[str, Any]],
    deleted: Set[str],
    outcomes: Mapping[str, ParseOutcome],
    added: Set[str],
) -> Dict[str, str]:
    aliases: Dict[str, str] = {}
    old_by_hash: Dict[str, List[str]] = defaultdict(list)
    new_by_hash: Dict[str, List[str]] = defaultdict(list)
    for filename in deleted:
        digest = str(records.get(filename, {}).get("indexed_hash") or "")
        if digest:
            old_by_hash[digest].append(filename)
    for filename in added:
        outcome = outcomes.get(filename)
        if outcome and outcome.parsed:
            new_by_hash[outcome.source_hash].append(filename)
    for digest, old_files in old_by_hash.items():
        new_files = new_by_hash.get(digest, [])
        if len(old_files) != 1 or len(new_files) != 1:
            continue
        old_file, new_file = old_files[0], new_files[0]
        aliases[old_file] = new_file
        old_nodes = [
            str(node)
            for node in graph.nodes
            if _owner_for_node(graph, str(node)) == old_file and ":" in str(node)
        ]
        new_parsed = outcomes[new_file].parsed
        if new_parsed is None:
            continue
        new_names = {str(item["name"]) for item in new_parsed.nodes}
        for old_node in old_nodes:
            suffix = old_node.split(":", 1)[1]
            if suffix in new_names:
                aliases[old_node] = f"{new_file}:{suffix}"
    return aliases


def _full_fallback(
    repo_path: str,
    old_graph: nx.MultiDiGraph,
    *,
    reason: str,
    fallback_reason: str,
    direct: Set[str],
    added: Set[str],
    modified: Set[str],
    deleted: Set[str],
    fuzzy_search: bool,
    global_import: bool,
    new_aliases: Mapping[str, str],
) -> Tuple[nx.MultiDiGraph, GraphUpdateResult]:
    graph = build_graph(repo_path, fuzzy_search, global_import)
    old_index = old_graph.graph.get(GRAPH_INDEX_KEY, {})
    index = graph.graph[GRAPH_INDEX_KEY]
    index["revision"] = int(old_index.get("revision", 0)) + 1
    index["mode"] = "full_fallback"
    aliases = dict(old_index.get("node_aliases", {}))
    aliases.update(new_aliases)
    index["node_aliases"] = aliases
    index["last_update"] = {
        "reason": reason,
        "fallback_reason": fallback_reason,
        "direct_files": sorted(direct),
        "affected_files": discover_source_files(repo_path),
    }
    result = GraphUpdateResult(
        mode="full_fallback",
        reason=reason,
        revision=index["revision"],
        direct_files=sorted(direct),
        affected_files=discover_source_files(repo_path),
        added_files=sorted(added),
        modified_files=sorted(modified),
        deleted_files=sorted(deleted),
        stale_files=list(index.get("stale_files", [])),
        nodes=graph.number_of_nodes(),
        edges=graph.number_of_edges(),
        fallback_reason=fallback_reason,
    )
    return graph, result


def update_graph(
    repo_path: str,
    graph: nx.MultiDiGraph,
    *,
    changed_paths: Optional[Sequence[str]] = None,
    reason: str = "manual_sync",
    force_full: bool = False,
    max_direct_files: int = 64,
    max_affected_files: int = 256,
    max_affected_ratio: float = 0.2,
) -> Tuple[nx.MultiDiGraph, GraphUpdateResult]:
    """Update changed file-owned units and conservatively re-resolve dependents."""

    index = graph.graph.get(GRAPH_INDEX_KEY)
    if (
        not isinstance(index, dict)
        or index.get("format_version") != GRAPH_FORMAT_VERSION
    ):
        rebuilt = build_graph(repo_path)
        result = GraphUpdateResult(
            mode="full_fallback",
            reason=reason,
            revision=1,
            direct_files=[],
            affected_files=discover_source_files(repo_path),
            added_files=[],
            modified_files=[],
            deleted_files=[],
            stale_files=list(rebuilt.graph[GRAPH_INDEX_KEY].get("stale_files", [])),
            nodes=rebuilt.number_of_nodes(),
            edges=rebuilt.number_of_edges(),
            fallback_reason="legacy_graph_format",
        )
        return rebuilt, result

    options = index.get("options", {})
    fuzzy_search = bool(options.get("fuzzy_search", True))
    global_import = bool(options.get("global_import", False))
    records: Dict[str, Dict[str, Any]] = {
        filename: dict(record) for filename, record in index.get("files", {}).items()
    }
    added, modified, deleted, current_files = _detect_changes(
        graph, repo_path, changed_paths
    )
    direct = added | modified | deleted
    head_changed = _head_sha(repo_path) != index.get("head_sha", "")
    if not direct:
        if head_changed:
            index["head_sha"] = _head_sha(repo_path)
            index["updated_at"] = _utc_now()
        result = GraphUpdateResult(
            mode="metadata" if head_changed else "noop",
            reason=reason,
            revision=int(index.get("revision", 1)),
            direct_files=[],
            affected_files=[],
            added_files=[],
            modified_files=[],
            deleted_files=[],
            stale_files=list(index.get("stale_files", [])),
            nodes=graph.number_of_nodes(),
            edges=graph.number_of_edges(),
            changed=head_changed,
        )
        return graph, result

    outcomes = {
        filename: _parse_file(repo_path, filename)
        for filename in sorted(added | modified)
    }
    successful = {filename for filename, outcome in outcomes.items() if outcome.parsed}
    failed = set(outcomes) - successful
    rename_aliases = _rename_aliases(graph, records, deleted, outcomes, added)
    affected = _old_dependents(graph, deleted | successful)
    affected.update(successful)
    affected.update(_unresolved_dependents(records, added & successful))
    total_files = max(len(current_files), 1)
    fallback_reason: Optional[str] = None
    if force_full:
        fallback_reason = "forced"
    elif len(direct) > max_direct_files:
        fallback_reason = "direct_file_limit"
    elif len(affected) > max_affected_files:
        fallback_reason = "affected_file_limit"
    elif total_files >= 20 and len(affected) / total_files > max_affected_ratio:
        fallback_reason = "affected_ratio_limit"
    elif global_import and (added or deleted):
        fallback_reason = "global_import_symbol_set_changed"
    if fallback_reason and not failed:
        return _full_fallback(
            repo_path,
            graph,
            reason=reason,
            fallback_reason=fallback_reason,
            direct=direct,
            added=added,
            modified=modified,
            deleted=deleted,
            fuzzy_search=fuzzy_search,
            global_import=global_import,
            new_aliases=rename_aliases,
        )

    aliases = dict(index.get("node_aliases", {}))
    aliases.update(rename_aliases)
    for filename in sorted(deleted | successful):
        _remove_owned_nodes(graph, filename)
        records.pop(filename, None)
    for filename in sorted(successful):
        outcome = outcomes[filename]
        assert outcome.parsed is not None
        _add_file_structure(graph, outcome.parsed)
        records[filename] = _file_record(outcome)
    for filename in sorted(failed):
        outcome = outcomes[filename]
        old_record = records.get(filename)
        if old_record and filename in graph:
            old_record["source_hash"] = outcome.source_hash
            old_record["parse_status"] = "error"
            old_record["error"] = outcome.error
            records[filename] = old_record
            graph.nodes[filename]["content_hash"] = outcome.source_hash
            graph.nodes[filename]["parse_status"] = "error"
            graph.nodes[filename]["parse_error"] = outcome.error
            graph.nodes[filename]["stale"] = True
        else:
            _add_invalid_file(graph, outcome, stale=True)
            records[filename] = _file_record(outcome)

    _rebuild_directories(graph)
    active_affected = {
        filename
        for filename in affected
        if filename in records and records[filename].get("parse_status") == "ok"
    }
    _clear_owned_semantic_edges(graph, active_affected)
    _resolve_imports(graph, repo_path, active_affected, records)
    _resolve_relations(
        graph,
        repo_path,
        active_affected,
        fuzzy_search=fuzzy_search,
        global_import=global_import,
    )
    _annotate_edge_owners(graph)
    revision = int(index.get("revision", 1)) + 1
    graph.graph[GRAPH_INDEX_KEY] = _base_index(
        repo_path,
        current_files,
        records,
        fuzzy_search=fuzzy_search,
        global_import=global_import,
        revision=revision,
        mode="incremental",
        aliases=aliases,
        last_update={
            "reason": reason,
            "direct_files": sorted(direct),
            "affected_files": sorted(active_affected),
            "failed_files": sorted(failed),
        },
    )
    result = GraphUpdateResult(
        mode="incremental",
        reason=reason,
        revision=revision,
        direct_files=sorted(direct),
        affected_files=sorted(active_affected),
        added_files=sorted(added),
        modified_files=sorted(modified),
        deleted_files=sorted(deleted),
        stale_files=list(graph.graph[GRAPH_INDEX_KEY].get("stale_files", [])),
        nodes=graph.number_of_nodes(),
        edges=graph.number_of_edges(),
    )
    return graph, result


def graph_status(graph: nx.MultiDiGraph, repo_path: str) -> Dict[str, Any]:
    """Return read-only freshness information for tools and diagnostics."""

    index = graph.graph.get(GRAPH_INDEX_KEY)
    if not isinstance(index, dict):
        return {
            "state": "legacy",
            "format_version": 0,
            "revision": 0,
            "pending_files": [],
            "stale_files": [],
            "warning": "Run remeloc graph-rebuild before incremental updates.",
        }
    added, modified, deleted, _ = _detect_changes(graph, repo_path, None)
    pending = sorted(added | modified | deleted)
    stale = list(index.get("stale_files", []))
    state = "stale" if pending or stale else "fresh"
    return {
        "state": state,
        "format_version": index.get("format_version"),
        "revision": index.get("revision"),
        "mode": index.get("mode"),
        "indexed_head": index.get("head_sha"),
        "current_head": _head_sha(repo_path),
        "pending_files": pending,
        "stale_files": stale,
        "last_update": index.get("last_update", {}),
    }


__all__ = [
    "GRAPH_FORMAT_VERSION",
    "GRAPH_INDEX_KEY",
    "GraphUpdateResult",
    "build_graph",
    "discover_source_files",
    "graph_status",
    "update_graph",
]
