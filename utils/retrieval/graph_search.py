"""Graph retrieval helpers for knowledge graphs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple, Union

import networkx as nx

from utils.graph.models import EdgeType, KnowledgeGraph


@dataclass
class RelationTree:
    """Tree structure describing relation expansions from a root node.

    A tree node with ``is_omitted=True`` is a synthetic marker that signals
    ``omitted_count`` siblings were truncated by ``max_children``. The renderer
    formats it as ``"<N> omitted <relation>"`` so the consumer knows the cap
    was hit and how many children were dropped for that relation branch.
    """

    node_id: str
    relations: Dict[str, List["RelationTree"]] = field(default_factory=dict)
    is_omitted: bool = False
    omitted_count: int = 0

    def to_dict(self) -> Dict[str, object]:
        result: Dict[str, object] = {
            "node_id": self.node_id,
            "relations": {
                key: [child.to_dict() for child in children]
                for key, children in self.relations.items()
            },
        }
        if self.is_omitted:
            result["is_omitted"] = True
            result["omitted_count"] = self.omitted_count
        return result


def _edge_maps(graph: Union[KnowledgeGraph, nx.MultiDiGraph]) -> Tuple[dict, dict]:
    outgoing: Dict[str, Dict[str, List[str]]] = {}
    incoming: Dict[str, Dict[str, List[str]]] = {}

    def add_edge(src: str, dst: str, edge_type: str) -> None:
        outgoing.setdefault(src, {}).setdefault(edge_type, []).append(dst)
        incoming.setdefault(dst, {}).setdefault(edge_type, []).append(src)

    if isinstance(graph, KnowledgeGraph):
        for edge in graph.edges:
            edge_type = (
                edge.type.value if hasattr(edge.type, "value") else str(edge.type)
            )
            add_edge(edge.source_id, edge.target_id, edge_type)
    else:
        for src, dst, data in graph.edges(data=True):
            edge_type = data.get("type")
            if not edge_type:
                continue
            add_edge(src, dst, edge_type)

    return outgoing, incoming


def _relation_spec(relations: Sequence[str]) -> List[Tuple[str, str, str]]:
    relation_map = {
        "invokes": (EdgeType.INVOKES.value, "out"),
        "invoked": (EdgeType.INVOKES.value, "in"),
        "contains": (EdgeType.CONTAINS.value, "out"),
        "contained": (EdgeType.CONTAINS.value, "in"),
        "imports": (EdgeType.IMPORTS.value, "out"),
        "inherits": (EdgeType.INHERITS.value, "out"),
        "inherited": (EdgeType.INHERITS.value, "in"),
    }
    specs = []
    for relation in relations:
        edge_type, direction = relation_map.get(relation, (relation, "out"))
        specs.append((relation, edge_type, direction))
    return specs


def build_relation_tree(
    graph: Union[KnowledgeGraph, nx.MultiDiGraph],
    root_node_id: str,
    max_depth: int = 2,
    relations: Optional[Sequence[str]] = None,
    max_children: Optional[int] = 8,
) -> RelationTree:
    """Expand a node into a relation tree using graph edges.

    When ``max_children`` is set and a relation branch has more unique targets
    than the cap, the kept children are followed by a synthetic
    :class:`RelationTree` with ``is_omitted=True`` and ``omitted_count`` set to
    the dropped count. The renderer surfaces this as ``"... <N> omitted
    <relation>"`` so consumers know the branch was truncated.
    """
    if max_depth < 0:
        raise ValueError("max_depth must be >= 0")

    outgoing, incoming = _edge_maps(graph)
    relation_specs = _relation_spec(relations or ("invokes", "invoked", "contains"))

    def neighbors(node_id: str, edge_type: str, direction: str) -> List[str]:
        if direction == "in":
            targets = incoming.get(node_id, {}).get(edge_type, [])
        else:
            targets = outgoing.get(node_id, {}).get(edge_type, [])
        return sorted(set(targets))

    def expand(node_id: str, depth: int, visited: Set[str]) -> RelationTree:
        if depth == 0:
            return RelationTree(node_id=node_id)

        relation_map: Dict[str, List[RelationTree]] = {}
        for relation_name, edge_type, direction in relation_specs:
            all_targets = neighbors(node_id, edge_type, direction)
            if not all_targets:
                continue
            kept_targets = (
                all_targets
                if max_children is None
                else all_targets[:max_children]
            )
            children: List[RelationTree] = []
            for child_id in kept_targets:
                if child_id in visited:
                    continue
                child_tree = expand(child_id, depth - 1, visited | {child_id})
                children.append(child_tree)
            if max_children is not None and len(all_targets) > max_children:
                children.append(
                    RelationTree(
                        node_id="",
                        is_omitted=True,
                        omitted_count=len(all_targets) - max_children,
                    )
                )
            if children:
                relation_map[relation_name] = children
        return RelationTree(node_id=node_id, relations=relation_map)

    return expand(root_node_id, max_depth, {root_node_id})


def render_relation_tree(tree: RelationTree, use_unicode: bool = True) -> str:
    """Render a relation tree using an ASCII or unicode tree layout."""
    if use_unicode:
        branch = "├──"
        last_branch = "└──"
        pipe = "│"
        indent = "    "
    else:
        branch = "|--"
        last_branch = "`--"
        pipe = "|"
        indent = "    "

    lines: List[str] = [tree.node_id]

    def render_relations(relations: Dict[str, List[RelationTree]], prefix: str) -> None:
        relation_items = list(relations.items())
        for rel_index, (relation_name, children) in enumerate(relation_items):
            is_last_relation = rel_index == len(relation_items) - 1
            rel_connector = last_branch if is_last_relation else branch
            lines.append(f"{prefix}{rel_connector} {relation_name}")
            next_prefix = prefix + (indent if is_last_relation else f"{pipe}   ")

            for child_index, child in enumerate(children):
                is_last_child = child_index == len(children) - 1
                child_connector = last_branch if is_last_child else branch
                if child.is_omitted:
                    lines.append(
                        f"{next_prefix}{child_connector} "
                        f"... {child.omitted_count} omitted {relation_name}"
                    )
                    continue
                lines.append(f"{next_prefix}{child_connector} {child.node_id}")
                child_prefix = next_prefix + (indent if is_last_child else f"{pipe}   ")
                if child.relations:
                    render_relations(child.relations, child_prefix)

    if tree.relations:
        render_relations(tree.relations, "")

    return "\n".join(lines)


def render_relation_tree_inline(tree: RelationTree, use_unicode: bool = True) -> str:
    """Render a relation tree as relation-labelled edges."""
    if use_unicode:
        branch = "├──"
        last_branch = "└──"
        pipe = "│"
        indent = "    "
        arrow = "──"
    else:
        branch = "|--"
        last_branch = "`--"
        pipe = "|"
        indent = "    "
        arrow = "--"

    lines: List[str] = [tree.node_id]

    def child_edges(node: RelationTree) -> List[Tuple[str, RelationTree]]:
        edges: List[Tuple[str, RelationTree]] = []
        for relation_name, children in node.relations.items():
            for child in children:
                edges.append((relation_name, child))
        return edges

    def render_children(node: RelationTree, prefix: str) -> None:
        edges = child_edges(node)
        for edge_index, (relation_name, child) in enumerate(edges):
            is_last = edge_index == len(edges) - 1
            connector = last_branch if is_last else branch
            if child.is_omitted:
                lines.append(
                    f"{prefix}{connector} "
                    f"... {child.omitted_count} omitted {relation_name}"
                )
                next_prefix = prefix + (indent if is_last else f"{pipe}   ")
                continue
            lines.append(f"{prefix}{connector} {relation_name} {arrow} {child.node_id}")
            next_prefix = prefix + (indent if is_last else f"{pipe}   ")
            render_children(child, next_prefix)

    render_children(tree, "")
    return "\n".join(lines)


__all__ = [
    "RelationTree",
    "build_relation_tree",
    "render_relation_tree",
    "render_relation_tree_inline",
]
