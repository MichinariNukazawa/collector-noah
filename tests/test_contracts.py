"""受信側と契約（schema・sites.json）の語彙が一致することを確認する。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from collector.server import ACTIONS, SEARCH_URL_RULES

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "schemas" / "collection_event.schema.json"
SITES = ROOT / "sites.json"


def _schema_actions() -> set[str]:
    data = json.loads(SCHEMA.read_text(encoding="utf-8"))
    return set(data["properties"]["action"]["enum"])


class ContractTest(unittest.TestCase):
    def test_schema_and_collector_actions_match(self) -> None:
        self.assertEqual(_schema_actions(), ACTIONS)

    def test_sites_use_known_actions(self) -> None:
        sites = json.loads(SITES.read_text(encoding="utf-8"))
        for site_id, cfg in sites.items():
            for action in cfg.get("actions", []):
                self.assertIn(action["action"], _schema_actions(), site_id)

    def test_sites_search_rules_match_collector(self) -> None:
        sites = json.loads(SITES.read_text(encoding="utf-8"))
        expected = {}
        for site_id, cfg in sites.items():
            search = cfg.get("search")
            if search is None:
                continue
            self.assertIsInstance(search.get("resultPathPatterns"), list, site_id)
            self.assertTrue(search["resultPathPatterns"], site_id)
            self.assertIsInstance(search.get("queryParam"), str, site_id)
            self.assertTrue(search["queryParam"], site_id)
            self.assertEqual(search.get("displaySelectors"), [], site_id)
            expected[site_id] = (
                tuple(search["resultPathPatterns"]),
                search["queryParam"],
                set(cfg["hosts"]),
            )

        actual = {}
        for site_id, hosts, patterns, param in SEARCH_URL_RULES:
            self.assertIn(site_id, expected)
            self.assertTrue(set(hosts).issubset(expected[site_id][2]), site_id)
            actual[site_id] = (tuple(p.pattern for p in patterns), param)

        self.assertEqual(set(actual.keys()), set(expected.keys()))
        for site_id, (patterns, param, _hosts) in expected.items():
            self.assertEqual(actual[site_id], (patterns, param), site_id)


if __name__ == "__main__":
    unittest.main()
