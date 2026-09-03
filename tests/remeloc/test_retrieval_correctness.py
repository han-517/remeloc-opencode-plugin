from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import networkx as nx

from remeloc.retrieval import (
    _MAX_CJK_RUN_CHARS,
    _MAX_CJK_TOKENS,
    _rank_graph_nodes,
    _tokens,
    graph_symbol_search,
)


class RetrievalCorrectnessTests(unittest.TestCase):
    def test_symbol_search_preserves_existing_symbol_and_line_metadata(self) -> None:
        graph = nx.DiGraph()
        graph.add_node(
            "entry/src/main/ets/pages/CheckoutPage.ets:CheckoutPage",
            type="class",
            language="arkts",
            symbol_name="CheckoutPage",
            start_line=27,
            code="@Component struct CheckoutPage {}",
        )
        layout = SimpleNamespace(root=Path("repository"))

        with patch("remeloc.retrieval.load_graph", return_value=graph):
            result = graph_symbol_search(layout, "CheckoutPage", max_results=1)

        self.assertEqual(result["matches"][0]["symbol_name"], "CheckoutPage")
        self.assertEqual(result["matches"][0]["start_line"], 27)

    def test_cjk_tokens_include_deduplicated_phrase_bigrams_and_trigrams(self) -> None:
        tokens = _tokens("首页需要新增场景推荐卡片，场景推荐！")

        self.assertIn("首页需要新增场景推荐卡片", tokens)
        self.assertIn("场景", tokens)
        self.assertIn("推荐", tokens)
        self.assertIn("场景推", tokens)
        self.assertEqual(tokens.count("场景"), 1)

    def test_mixed_arkts_identifier_and_cjk_copy_are_both_tokenized(self) -> None:
        tokens = _tokens("ProfilePage：个人中心 / 订单卡片")

        self.assertIn("profilepage", tokens)
        self.assertIn("profile", tokens)
        self.assertIn("page", tokens)
        self.assertIn("个人中心", tokens)
        self.assertIn("订单", tokens)

    def test_single_cjk_characters_and_punctuation_do_not_create_tokens(self) -> None:
        self.assertEqual(_tokens("中，文！"), [])

    def test_cjk_tokenization_is_bounded_for_long_input(self) -> None:
        runs = [
            "".join(
                chr(0x4E00 + block * _MAX_CJK_RUN_CHARS + index)
                for index in range(_MAX_CJK_RUN_CHARS + 20)
            )
            for block in range(20)
        ]
        tokens = _tokens("，".join(runs))

        self.assertEqual(len(tokens), _MAX_CJK_TOKENS)
        self.assertTrue(all(len(token) in (2, 3) for token in tokens))

    def test_chinese_ui_copy_ranks_owning_arkts_symbol_first(self) -> None:
        graph = nx.DiGraph()
        graph.add_node(
            "products/phone/src/main/ets/pages/HomePage.ets:HomePage",
            type="class",
            language="arkts",
            symbol_name="HomePage",
            code='Text("场景推荐") Text("回家模式")',
        )
        graph.add_node(
            "products/phone/src/main/ets/pages/ProfilePage.ets:ProfilePage",
            type="class",
            language="arkts",
            symbol_name="ProfilePage",
            code='Text("个人中心") Text("设置")',
        )

        ranked = _rank_graph_nodes(graph, "场景推荐", 5)

        self.assertTrue(ranked)
        self.assertTrue(ranked[0][1].endswith("HomePage.ets:HomePage"))


if __name__ == "__main__":
    unittest.main()
