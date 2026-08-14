"""Build and incrementally update the repository code knowledge graph."""

from __future__ import annotations

import hashlib
import os
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import json5
import networkx as nx

from utils.graph.analyzer import is_skip_path
from utils.graph.language_adapters import FileAnalysis, analyze_source, detect_language
from utils.graph.models import EdgeType, NodeType

GRAPH_SCHEMA_VERSION = 3
HARMONY_CONFIG_NAMES = {
    "app.json5",
    "build-profile.json5",
    "module.json5",
    "oh-package.json5",
    "main_pages.json",
    "route_map.json",
    "router_map.json",
}
ARKTS_EXTENSIONS = (".d.ets", ".d.ts", ".ets", ".ts")
EXTERNAL_ARKTS_PREFIXES = (
    "@kit.",
    "@ohos.",
    "@system.",
    "@arkts.",
    "@hms.",
    "@normalized:",
)


def _normalize(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def _digest_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _is_relevant(path: Path) -> bool:
    return detect_language(path) is not None or path.name in HARMONY_CONFIG_NAMES


def _repository_files(root: Path) -> Dict[str, Path]:
    result: Dict[str, Path] = {}
    for current, directories, files in os.walk(root):
        current_path = Path(current)
        directories[:] = [
            directory
            for directory in directories
            if not is_skip_path(_normalize(current_path / directory, root))
        ]
        for filename in files:
            path = current_path / filename
            relative = _normalize(path, root)
            if path.is_symlink() or is_skip_path(relative) or not _is_relevant(path):
                continue
            result[relative] = path
    return result


def _read_source(path: Path) -> Tuple[bytes, str]:
    raw = path.read_bytes()
    return raw, raw.decode("utf-8-sig", errors="replace")


def _ensure_directories(graph: nx.MultiDiGraph, filename: str) -> None:
    graph.add_node("/", type=NodeType.DIRECTORY.value)
    parent = "/"
    parts = PurePosixPath(filename).parts[:-1]
    cumulative: List[str] = []
    for part in parts:
        cumulative.append(part)
        directory = "/".join(cumulative)
        graph.add_node(directory, type=NodeType.DIRECTORY.value)
        _add_unique_edge(graph, parent, directory, EdgeType.CONTAINS.value)
        parent = directory
    _add_unique_edge(graph, parent, filename, EdgeType.CONTAINS.value)


def _analysis_attributes(analysis: FileAnalysis) -> Dict[str, Any]:
    return {
        "language": analysis.language,
        "parser": analysis.parser,
        "raw_parse_error": analysis.parse_error,
        "parse_error": analysis.parse_quality == "fatal",
        "parse_quality": analysis.parse_quality,
        "parse_error_count": analysis.error_count,
        "recovered_symbol_count": analysis.recovered_symbol_count,
        "imports": [item.to_dict() for item in analysis.imports],
    }


def _add_file(graph: nx.MultiDiGraph, root: Path, filename: str, path: Path) -> None:
    raw, code = _read_source(path)
    language = detect_language(path)
    base: Dict[str, Any] = {
        "type": NodeType.FILE.value,
        "code": code,
        "content_hash": _digest_bytes(raw),
        "language": language or "harmony_config",
        "symbol_kind": "source_file" if language else "project_config",
        "raw_parse_error": False,
        "parse_error": False,
        "parse_quality": "clean",
        "parse_error_count": 0,
        "imports": [],
    }
    analysis: Optional[FileAnalysis] = None
    if language:
        try:
            analysis = analyze_source(path, code)
            base.update(_analysis_attributes(analysis))
        except (SyntaxError, RuntimeError, ValueError) as exc:
            base.update(
                {
                    "parser": "unavailable",
                    "raw_parse_error": True,
                    "parse_error": True,
                    "parse_quality": "fatal",
                    "parse_error_count": 1,
                    "analysis_error": str(exc),
                }
            )
    graph.add_node(filename, **base)
    _ensure_directories(graph, filename)
    if analysis is None:
        return
    for symbol in analysis.symbols:
        node_id = f"{filename}:{symbol.name}"
        graph.add_node(
            node_id,
            type=symbol.type.value,
            code=symbol.code,
            start_line=symbol.start_line,
            end_line=symbol.end_line,
            language=analysis.language,
            symbol_kind=symbol.symbol_kind,
            symbol_name=symbol.name,
            parent_symbol=symbol.parent,
            invocations=symbol.invocations,
            inheritances=symbol.inheritances,
        )
    for symbol in analysis.symbols:
        node_id = f"{filename}:{symbol.name}"
        parent = f"{filename}:{symbol.parent}" if symbol.parent else filename
        if parent not in graph:
            parent = filename
        _add_unique_edge(graph, parent, node_id, EdgeType.CONTAINS.value)


def _remove_file(graph: nx.MultiDiGraph, filename: str) -> None:
    prefix = f"{filename}:"
    targets = [
        node
        for node in graph.nodes
        if str(node) == filename or str(node).startswith(prefix)
    ]
    graph.remove_nodes_from(targets)


def _reset_directory_nodes(graph: nx.MultiDiGraph) -> None:
    directories = [
        node
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.DIRECTORY.value
    ]
    graph.remove_nodes_from(directories)
    files = sorted(
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.FILE.value
    )
    for filename in files:
        _ensure_directories(graph, filename)


def _add_unique_edge(
    graph: nx.MultiDiGraph,
    source: str,
    target: str,
    edge_type: str,
    **attributes: Any,
) -> None:
    if source not in graph or target not in graph:
        return
    data = graph.get_edge_data(source, target, default={})
    for existing in data.values():
        if existing.get("type") == edge_type and all(
            existing.get(key) == value for key, value in attributes.items()
        ):
            return
    graph.add_edge(source, target, type=edge_type, **attributes)


def resolve_module(module_name: str, repo_path: str) -> Optional[str]:
    """Compatibility resolver for Python absolute module imports."""

    root = Path(repo_path).resolve()
    base = root.joinpath(*module_name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return str(candidate)
    return None


def _resolve_python_import(
    root: Path, source_file: str, reference: Dict[str, Any]
) -> Optional[str]:
    module = str(reference.get("source") or "")
    level = int(reference.get("level") or 0)
    if level:
        base = (root / source_file).parent
        for _ in range(max(level - 1, 0)):
            base = base.parent
    else:
        base = root
    target = base.joinpath(*[part for part in module.split(".") if part])
    for candidate in (target.with_suffix(".py"), target / "__init__.py"):
        if candidate.is_file():
            return _normalize(candidate, root)
    return None


def _load_json5(path: Path) -> Dict[str, Any]:
    try:
        value = json5.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _harmony_aliases(root: Path) -> Dict[str, Path]:
    aliases: Dict[str, Path] = {}
    for path in root.rglob("oh-package.json5"):
        try:
            relative = _normalize(path, root)
        except ValueError:
            continue
        if is_skip_path(relative):
            continue
        payload = _load_json5(path)
        package_name = payload.get("name")
        if isinstance(package_name, str) and package_name:
            aliases.setdefault(package_name, path.parent.resolve())
        for section in ("dependencies", "devDependencies", "dynamicDependencies"):
            dependencies = payload.get(section)
            if not isinstance(dependencies, dict):
                continue
            for alias, value in dependencies.items():
                if not isinstance(alias, str) or not isinstance(value, str):
                    continue
                local = value[5:] if value.startswith("file:") else value
                if value.startswith("file:") or local.startswith(("./", "../")):
                    aliases[alias] = (path.parent / local).resolve()
    return aliases


def _arkts_candidates(path: Path) -> Iterable[Path]:
    yield path
    lowered = path.name.lower()
    if lowered.endswith((".js", ".mjs", ".cjs")):
        stem = path.with_suffix("")
        for suffix in ARKTS_EXTENSIONS:
            yield Path(f"{stem}{suffix}")
    if not any(lowered.endswith(suffix) for suffix in ARKTS_EXTENSIONS):
        for suffix in ARKTS_EXTENSIONS:
            yield Path(f"{path}{suffix}")
    for suffix in ARKTS_EXTENSIONS:
        yield path / f"index{suffix}"
        yield path / f"Index{suffix}"


def _resolve_package_entry(path: Path) -> Iterable[Path]:
    config = path / "oh-package.json5"
    if config.is_file():
        payload = _load_json5(config)
        for key in ("main", "module", "types", "typings"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                yield path / value
    yield path / "Index.ets"
    yield path / "src" / "main" / "ets" / "Index.ets"


def _resolve_arkts_import(
    root: Path,
    source_file: str,
    specifier: str,
    aliases: Dict[str, Path],
) -> Tuple[Optional[str], str]:
    if specifier.startswith(EXTERNAL_ARKTS_PREFIXES):
        return None, "external"
    source_path = root / source_file
    resolution = "relative"
    if specifier.startswith("."):
        target = (source_path.parent / specifier).resolve()
    else:
        target = None
        resolution = "package"
        for alias in sorted(aliases, key=len, reverse=True):
            if specifier == alias or specifier.startswith(f"{alias}/"):
                remainder = specifier[len(alias) :].lstrip("/")
                target = aliases[alias] / remainder if remainder else aliases[alias]
                break
        if target is None:
            return None, "external"
    candidates = list(_arkts_candidates(target))
    if target.is_dir():
        for entry in _resolve_package_entry(target):
            candidates.extend(_arkts_candidates(entry))
    for candidate in candidates:
        if candidate.is_file():
            try:
                return _normalize(candidate, root), resolution
            except ValueError:
                return None, "external"
    return None, "unresolved"


def _symbol_nodes_for_file(graph: nx.MultiDiGraph, filename: str) -> List[str]:
    prefix = f"{filename}:"
    return [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if str(node).startswith(prefix)
        and attributes.get("type") in {NodeType.CLASS.value, NodeType.FUNCTION.value}
    ]


def _leaf(graph: nx.MultiDiGraph, node: str) -> str:
    name = str(graph.nodes[node].get("symbol_name") or node.split(":", 1)[-1])
    return name.rsplit(".", 1)[-1]


def _import_target(
    graph: nx.MultiDiGraph,
    target_file: str,
    name: str,
    alias: Optional[str],
) -> str:
    symbols = _symbol_nodes_for_file(graph, target_file)
    if name not in {"*", "default"}:
        matches = [node for node in symbols if _leaf(graph, node) == name]
        if matches:
            return min(matches, key=lambda node: node.count("."))
    if name == "default" and alias:
        stem = PurePosixPath(target_file).name.split(".", 1)[0]
        matches = [node for node in symbols if _leaf(graph, node) in {alias, stem}]
        if matches:
            return min(matches, key=lambda node: node.count("."))
    return target_file


def _remove_derived_edges(graph: nx.MultiDiGraph) -> None:
    derived = {
        EdgeType.IMPORTS.value,
        EdgeType.INVOKES.value,
        EdgeType.INHERITS.value,
    }
    targets = [
        (source, target, key)
        for source, target, key, attributes in graph.edges(keys=True, data=True)
        if attributes.get("type") in derived
    ]
    graph.remove_edges_from(targets)


def _candidate_symbols(
    graph: nx.MultiDiGraph,
    source_node: str,
    name: str,
    imported: Dict[str, List[str]],
    global_index: Dict[Tuple[str, str], List[str]],
    *,
    global_import: bool,
) -> Tuple[List[str], str, float]:
    filename = source_node.split(":", 1)[0]
    caller_parent = str(graph.nodes[source_node].get("parent_symbol") or "")
    local = [
        node
        for node in _symbol_nodes_for_file(graph, filename)
        if node != source_node and _leaf(graph, node) == name
    ]
    if caller_parent:
        scoped = [
            node
            for node in local
            if str(graph.nodes[node].get("symbol_name") or "").startswith(
                f"{caller_parent}."
            )
        ]
        if scoped:
            return scoped, "same_owner", 1.0
    if local:
        return local, "same_file", 0.98
    if name in imported:
        return imported[name], "import", 0.97
    if global_import:
        language = str(graph.nodes[source_node].get("language") or "")
        return global_index.get((language, name), []), "same_language_global", 0.7
    return [], "unresolved", 0.0


def _rebuild_relations(
    graph: nx.MultiDiGraph, root: Path, *, global_import: bool = False
) -> None:
    _remove_derived_edges(graph)
    aliases = _harmony_aliases(root)
    imported_by_file: Dict[str, Dict[str, List[str]]] = defaultdict(
        lambda: defaultdict(list)
    )
    files = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.FILE.value
    ]
    canonical_files = {filename.casefold(): filename for filename in files}
    for filename in files:
        attributes = graph.nodes[filename]
        unresolved: List[str] = []
        external: List[str] = []
        for reference in attributes.get("imports") or []:
            kind = reference.get("kind")
            source = str(reference.get("source") or "")
            if kind == "python":
                target_file = _resolve_python_import(root, filename, reference)
                resolution = "python_module" if target_file else "external"
            else:
                target_file, resolution = _resolve_arkts_import(
                    root, filename, source, aliases
                )
            if target_file:
                target_file = canonical_files.get(target_file.casefold(), target_file)
            if not target_file or target_file not in graph:
                (external if resolution == "external" else unresolved).append(source)
                continue
            names = reference.get("names") or [{"name": "*", "alias": None}]
            for item in names:
                name = str(item.get("name") or "*")
                alias = item.get("alias")
                target = _import_target(graph, target_file, name, alias)
                _add_unique_edge(
                    graph,
                    filename,
                    target,
                    EdgeType.IMPORTS.value,
                    alias=alias,
                    imported_name=name,
                    resolution=resolution,
                    confidence=1.0,
                )
                if alias:
                    imported_by_file[filename][str(alias)].append(target)
                if name not in {"*", "default"}:
                    imported_by_file[filename][name].append(target)
        attributes["unresolved_imports"] = sorted(set(unresolved))
        attributes["external_imports"] = sorted(set(external))

    global_index: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    symbols = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") in {NodeType.CLASS.value, NodeType.FUNCTION.value}
    ]
    for node in symbols:
        key = (str(graph.nodes[node].get("language") or ""), _leaf(graph, node))
        global_index[key].append(node)
    for node in symbols:
        filename = node.split(":", 1)[0]
        imported = imported_by_file[filename]
        for callee_name in graph.nodes[node].get("invocations") or []:
            targets, resolution, confidence = _candidate_symbols(
                graph,
                node,
                callee_name,
                imported,
                global_index,
                global_import=global_import,
            )
            for target in targets:
                _add_unique_edge(
                    graph,
                    node,
                    target,
                    EdgeType.INVOKES.value,
                    resolution=resolution,
                    confidence=confidence,
                )
        for parent_name in graph.nodes[node].get("inheritances") or []:
            targets, resolution, confidence = _candidate_symbols(
                graph,
                node,
                parent_name,
                imported,
                global_index,
                global_import=global_import,
            )
            for target in targets:
                if graph.nodes[target].get("type") == NodeType.CLASS.value:
                    _add_unique_edge(
                        graph,
                        node,
                        target,
                        EdgeType.INHERITS.value,
                        resolution=resolution,
                        confidence=confidence,
                    )


def _metadata(graph: nx.MultiDiGraph, root: Path, files: Dict[str, Path]) -> None:
    hashes: Dict[str, str] = {}
    for filename, path in files.items():
        try:
            hashes[filename] = _digest_bytes(path.read_bytes())
        except OSError:
            continue
    graph.graph.update(
        {
            "schema_version": GRAPH_SCHEMA_VERSION,
            "repository_root": str(root),
            "file_hashes": hashes,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "languages": sorted(
                {
                    str(attributes.get("language"))
                    for _, attributes in graph.nodes(data=True)
                    if attributes.get("type") == NodeType.FILE.value
                    and attributes.get("language")
                }
            ),
        }
    )


def build_graph(
    repo_path: str, fuzzy_search: bool = True, global_import: bool = False
) -> nx.MultiDiGraph:
    """Build one language-attributed graph for Python, ArkTS, and TypeScript."""

    del fuzzy_search  # Kept for backwards API compatibility.
    root = Path(repo_path).resolve()
    graph = nx.MultiDiGraph()
    files = _repository_files(root)
    for filename, path in sorted(files.items()):
        _add_file(graph, root, filename, path)
    _rebuild_relations(graph, root, global_import=global_import)
    _metadata(graph, root, files)
    return graph


def _changed_selection(
    root: Path,
    files: Dict[str, Path],
    old_hashes: Dict[str, str],
    changed_paths: Sequence[str],
) -> List[str]:
    if not changed_paths:
        current_hashes = {
            filename: _digest_bytes(path.read_bytes())
            for filename, path in files.items()
        }
        return sorted(
            filename
            for filename in set(old_hashes) | set(current_hashes)
            if old_hashes.get(filename) != current_hashes.get(filename)
        )
    selected: set[str] = set()
    for value in changed_paths:
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = root / candidate
        try:
            relative = _normalize(candidate, root)
        except ValueError:
            continue
        if is_skip_path(relative):
            if candidate.is_dir():
                prefix = f"{relative.rstrip('/')}/"
                selected.update(name for name in old_hashes if name.startswith(prefix))
            elif relative in old_hashes:
                selected.add(relative)
            continue
        if candidate.is_dir():
            prefix = f"{relative.rstrip('/')}/"
            selected.update(name for name in files if name.startswith(prefix))
            selected.update(name for name in old_hashes if name.startswith(prefix))
        elif _is_relevant(candidate) or relative in old_hashes:
            selected.add(relative)
    # Deleted and renamed files cannot always be reported by an editor hook.
    selected.update(name for name in old_hashes if name not in files)
    return sorted(selected)


def update_graph(
    repo_path: str,
    graph: nx.MultiDiGraph,
    changed_paths: Sequence[str] = (),
    *,
    global_import: bool = False,
) -> Tuple[nx.MultiDiGraph, Dict[str, Any]]:
    """Reparse only dirty files, then cheaply relink repository relations.

    Tree-sitter supports edit-level incremental ASTs in a long-lived process.
    ReMeLoc's OpenCode hook launches a short CLI process, so persisted content
    hashes provide the correct process-safe boundary: unchanged files retain
    their AST-derived nodes, while dirty files are reparsed.
    """

    root = Path(repo_path).resolve()
    stored_root = Path(str(graph.graph.get("repository_root") or root)).resolve()
    if graph.graph.get("schema_version") != GRAPH_SCHEMA_VERSION or stored_root != root:
        rebuilt = build_graph(str(root), global_import=global_import)
        return rebuilt, {
            "full_rebuild": True,
            "reason": "graph_schema_changed",
            "files_reparsed": len(rebuilt.graph.get("file_hashes") or {}),
            "files_removed": 0,
        }

    files = _repository_files(root)
    old_hashes = dict(graph.graph.get("file_hashes") or {})
    selected = _changed_selection(root, files, old_hashes, changed_paths)
    removed = 0
    reparsed = 0
    for filename in selected:
        if filename in graph:
            _remove_file(graph, filename)
        path = files.get(filename)
        if path is None:
            removed += 1
            continue
        _add_file(graph, root, filename, path)
        reparsed += 1
    if selected:
        _reset_directory_nodes(graph)
        _rebuild_relations(graph, root, global_import=global_import)
    _metadata(graph, root, files)
    parse_errors = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.FILE.value
        and attributes.get("parse_error")
    ]
    recovered = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.FILE.value
        and attributes.get("parse_quality") == "recovered"
    ]
    diagnostics = [
        str(node)
        for node, attributes in graph.nodes(data=True)
        if attributes.get("type") == NodeType.FILE.value
        and attributes.get("raw_parse_error")
    ]
    return graph, {
        "full_rebuild": False,
        "changed_paths": selected,
        "files_reparsed": reparsed,
        "files_removed": removed,
        "parse_error_files": parse_errors,
        "recovered_parse_files": recovered,
        "raw_parse_diagnostic_files": diagnostics,
    }


def get_inner_nodes(query_node: str, src_node: str, graph: nx.MultiDiGraph) -> List[str]:
    """Compatibility helper used by older research scripts."""

    result: List[str] = []
    for _, target, attributes in graph.edges(src_node, data=True):
        if attributes.get("type") != EdgeType.CONTAINS.value or target == query_node:
            continue
        result.append(str(target))
        if graph.nodes[target].get("type") == NodeType.CLASS.value:
            result.extend(get_inner_nodes(query_node, str(target), graph))
    return result


def find_all_possible_callee(
    node: str, graph: nx.MultiDiGraph
) -> Tuple[List[str], Dict[str, str]]:
    """Compatibility view over the deterministic relation resolver."""

    filename = node.split(":", 1)[0]
    candidates = _symbol_nodes_for_file(graph, filename)
    aliases: Dict[str, str] = {}
    for _, target, attributes in graph.edges(filename, data=True):
        if attributes.get("type") == EdgeType.IMPORTS.value:
            candidates.append(str(target))
            if attributes.get("alias"):
                aliases[str(attributes["alias"])] = str(target)
    return list(dict.fromkeys(candidates)), aliases
