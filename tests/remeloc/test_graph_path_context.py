from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import networkx as nx

from remeloc.cli import run
from remeloc.repository import RepoLayout
from remeloc.retrieval import graph_path_context

TARGET = "entry/src/main/ets/pages/CheckoutPage.ets"


def _all_mapping_keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(
            *(_all_mapping_keys(item) for item in value.values()), set()
        )
    if isinstance(value, list):
        return set().union(*(_all_mapping_keys(item) for item in value), set())
    return set()


def _node(
    graph: nx.MultiDiGraph,
    node_id: str,
    node_type: str,
    *,
    symbol_name: str | None = None,
    start_line: int | None = None,
) -> None:
    graph.add_node(
        node_id,
        type=node_type,
        symbol_name=symbol_name,
        start_line=start_line,
    )


def _edge(graph: nx.MultiDiGraph, source: str, target: str, edge_type: str) -> None:
    graph.add_edge(source, target, type=edge_type)


class GraphPathContextTests(unittest.TestCase):
    def _layout(self) -> RepoLayout:
        return RepoLayout(Path("repository"))

    def test_exact_file_lookup_ignores_file_node_first_search_order(self) -> None:
        graph = nx.MultiDiGraph()
        _node(graph, TARGET, "file")
        symbol = f"{TARGET}:CheckoutPage"
        _node(
            graph,
            symbol,
            "class",
            symbol_name="CheckoutPage",
            start_line=27,
        )
        _edge(graph, TARGET, symbol, "contains")

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            result = graph_path_context(self._layout(), [TARGET])

        self.assertEqual(result["schema_version"], 1)
        target = result["targets"][0]
        self.assertEqual(target["target"], {"path": TARGET})
        self.assertEqual(target["anchors"][0], {"symbol": "CheckoutPage", "line": 27})
        self.assertTrue(
            {
                "query",
                "root",
                "repository_root",
                "source",
                "node_id",
                "score",
            }.isdisjoint(_all_mapping_keys(result))
        )

    def test_nested_contains_adds_component_build_as_anchor(self) -> None:
        graph = nx.MultiDiGraph()
        _node(graph, TARGET, "file")
        component = f"{TARGET}:Index"
        build = f"{TARGET}:Index.build"
        _node(graph, component, "class", symbol_name="Index", start_line=7)
        _node(graph, build, "function", symbol_name="Index.build", start_line=19)
        _edge(graph, TARGET, component, "contains")
        _edge(graph, component, build, "contains")

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            target = graph_path_context(self._layout(), [TARGET])["targets"][0]

        self.assertEqual(
            target["anchors"],
            [
                {"symbol": "Index", "line": 7},
                {"symbol": "Index.build", "line": 19},
            ],
        )

    def test_helper_before_main_still_keeps_stem_owner_and_build(self) -> None:
        target_path = "entry/src/main/ets/pages/Index.ets"
        graph = nx.MultiDiGraph()
        _node(graph, target_path, "file")
        helper = f"{target_path}:ComponentListItem"
        owner = f"{target_path}:Index"
        _node(
            graph,
            helper,
            "class",
            symbol_name="ComponentListItem",
            start_line=3,
        )
        _node(graph, owner, "class", symbol_name="Index", start_line=91)
        _edge(graph, target_path, helper, "contains")
        _edge(graph, target_path, owner, "contains")
        nested = (
            (helper, "ComponentListItem.get", 15),
            (helper, "ComponentListItem.build", 24),
            (owner, "Index.aboutToAppear", 112),
            (owner, "Index.aboutToDisappear", 128),
            (owner, "Index.CustomTitleBuilder", 149),
            (owner, "Index.build", 173),
            (owner, "Index.handleTap", 201),
        )
        for parent, symbol_name, line in nested:
            node_id = f"{target_path}:{symbol_name}"
            _node(
                graph,
                node_id,
                "function",
                symbol_name=symbol_name,
                start_line=line,
            )
            _edge(graph, parent, node_id, "contains")

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            target = graph_path_context(self._layout(), [target_path])["targets"][0]

        selected = [anchor["symbol"] for anchor in target["anchors"]]
        self.assertEqual(len(selected), 6)
        self.assertEqual(selected[:3], ["Index", "Index.build", "ComponentListItem"])
        self.assertIn("Index", selected)
        self.assertIn("Index.build", selected)
        self.assertEqual(target["omitted"]["anchors"], 3)

    def test_same_file_relations_are_not_neighbors_or_external_facts(self) -> None:
        graph = nx.MultiDiGraph()
        _node(graph, TARGET, "file")
        component = f"{TARGET}:Index"
        build = f"{TARGET}:Index.build"
        helper = f"{TARGET}:ComponentListItem.get"
        _node(graph, component, "class", symbol_name="Index", start_line=7)
        _node(graph, build, "function", symbol_name="Index.build", start_line=19)
        _node(
            graph,
            helper,
            "function",
            symbol_name="ComponentListItem.get",
            start_line=42,
        )
        _edge(graph, TARGET, component, "contains")
        _edge(graph, component, build, "contains")
        _edge(graph, component, helper, "contains")
        _edge(graph, build, helper, "invokes")
        _edge(graph, helper, build, "invokes")

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            target = graph_path_context(self._layout(), [TARGET])["targets"][0]

        self.assertEqual(
            [anchor["symbol"] for anchor in target["anchors"]],
            ["Index", "Index.build", "ComponentListItem.get"],
        )
        self.assertEqual(target["neighbors"], [])
        self.assertEqual(target["facts"], [])
        self.assertEqual(target["omitted"]["neighbors"], 0)
        self.assertEqual(target["omitted"]["facts"], 0)

    def test_contains_and_all_direct_relation_kinds_are_structured(self) -> None:
        graph = nx.MultiDiGraph()
        _node(graph, TARGET, "file")
        owner = f"{TARGET}:CheckoutPage"
        build = f"{TARGET}:CheckoutPage.build"
        import_neighbor = "shared/src/main/ets/CartStore.ets"
        symbol_neighbor = "shared/src/main/ets/BasePage.ets:BasePage"
        _node(graph, owner, "class", symbol_name="CheckoutPage", start_line=5)
        _node(
            graph,
            build,
            "function",
            symbol_name="CheckoutPage.build",
            start_line=20,
        )
        _node(graph, import_neighbor, "file")
        _node(
            graph,
            symbol_neighbor,
            "class",
            symbol_name="BasePage",
            start_line=8,
        )
        _edge(graph, TARGET, owner, "contains")
        _edge(graph, TARGET, build, "contains")
        _edge(graph, TARGET, import_neighbor, "imports")
        _edge(graph, import_neighbor, TARGET, "imports")
        _edge(graph, owner, symbol_neighbor, "invokes")
        _edge(graph, symbol_neighbor, owner, "invokes")
        _edge(graph, owner, symbol_neighbor, "inherits")
        _edge(graph, symbol_neighbor, owner, "inherits")

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            target = graph_path_context(self._layout(), [TARGET])["targets"][0]

        self.assertEqual(
            [item["symbol"] for item in target["anchors"]],
            ["CheckoutPage", "CheckoutPage.build"],
        )
        self.assertLessEqual(len(target["neighbors"]), 3)
        self.assertLessEqual(len(target["facts"]), 6)
        self.assertEqual(
            {fact["kind"] for fact in target["facts"]},
            {
                "imports",
                "imported_by",
                "invokes",
                "invoked_by",
                "inherits",
                "inherited_by",
            },
        )
        self.assertTrue(
            all(
                set(fact)
                == {
                    "kind",
                    "anchor_symbol",
                    "neighbor_path",
                    "neighbor_symbol",
                    "line",
                }
                for fact in target["facts"]
            )
        )

    def test_output_is_stable_and_enforces_all_limits(self) -> None:
        def make_graph(reverse: bool) -> nx.MultiDiGraph:
            graph = nx.MultiDiGraph()
            _node(graph, TARGET, "file")
            symbols = [f"{TARGET}:symbol{index}" for index in range(9)]
            neighbors = [f"shared/Neighbor{index}.ets" for index in range(7)]
            nodes = [(node_id, "function") for node_id in symbols] + [
                (node_id, "file") for node_id in neighbors
            ]
            for node_id, node_type in reversed(nodes) if reverse else nodes:
                _node(
                    graph,
                    node_id,
                    node_type,
                    symbol_name=(
                        node_id.rsplit(":", 1)[-1] if node_type == "function" else None
                    ),
                )
            edge_rows = [(TARGET, symbol, "contains") for symbol in symbols] + [
                (TARGET, neighbor, "imports") for neighbor in neighbors
            ]
            for source, target, edge_type in (
                reversed(edge_rows) if reverse else edge_rows
            ):
                _edge(graph, source, target, edge_type)
            return graph

        outputs = []
        for reverse in (False, True):
            with patch(
                "remeloc.retrieval.load_graph", return_value=make_graph(reverse)
            ):
                outputs.append(graph_path_context(self._layout(), [TARGET]))

        self.assertEqual(outputs[0], outputs[1])
        target = outputs[0]["targets"][0]
        self.assertEqual(len(target["anchors"]), 6)
        self.assertEqual(len(target["neighbors"]), 3)
        self.assertLessEqual(len(target["facts"]), 6)
        self.assertEqual(target["omitted"]["anchors"], 3)
        self.assertEqual(target["omitted"]["neighbors"], 4)

    def test_multiple_targets_are_deduplicated_and_sorted(self) -> None:
        other = "entry/src/main/ets/pages/AboutPage.ets"
        graph = nx.MultiDiGraph()
        _node(graph, TARGET, "file")
        _node(graph, other, "file")

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            result = graph_path_context(self._layout(), [TARGET, other, TARGET])

        self.assertEqual(
            [item["target"]["path"] for item in result["targets"]],
            [other, TARGET],
        )

    def test_missing_exact_file_is_reported_without_fuzzy_match(self) -> None:
        graph = nx.MultiDiGraph()
        _node(graph, f"{TARGET}:CheckoutPage", "class")

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            target = graph_path_context(self._layout(), [TARGET])["targets"][0]

        self.assertFalse(target["found"])
        self.assertEqual(target["facts"], [])

    def test_rejects_absolute_traversal_and_noncanonical_paths(self) -> None:
        invalid = (
            "",
            "/etc/passwd",
            "C:/Windows/System32/config",
            "../secret.ets",
            "entry/../../secret.ets",
            "./entry/src/Page.ets",
            "entry//src/Page.ets",
            r"entry\..\secret.ets",
        )
        for path in invalid:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    graph_path_context(self._layout(), [path])

    def test_rejects_limits_above_security_caps(self) -> None:
        for kwargs in ({"max_neighbors": 4}, {"max_facts": 7}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    graph_path_context(self._layout(), [TARGET], **kwargs)

    def test_cli_accepts_repeated_paths_and_bounded_limits(self) -> None:
        other = "entry/src/main/ets/pages/AboutPage.ets"
        graph = nx.MultiDiGraph()
        _node(graph, TARGET, "file")
        _node(graph, other, "file")

        with (
            patch("remeloc.cli._layout", return_value=self._layout()),
            patch("remeloc.retrieval.load_graph", return_value=graph),
        ):
            result = run(
                [
                    "graph-path-context",
                    "--path",
                    TARGET,
                    "--path",
                    other,
                    "--max-neighbors",
                    "2",
                    "--max-facts",
                    "4",
                ]
            )

        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(result["limits"], {"max_neighbors": 2, "max_facts": 4})
        self.assertEqual(len(result["targets"]), 2)
        self.assertTrue(
            {
                "query",
                "root",
                "repository_root",
                "source",
                "node_id",
                "score",
            }.isdisjoint(_all_mapping_keys(result))
        )


if __name__ == "__main__":
    unittest.main()
