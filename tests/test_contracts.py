"""受信側と契約（schema・sites.json）の語彙が一致することを確認する。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from collector.server import ACTIONS, RESERVED_AUTHOR_IDS_BY_SOURCE, SEARCH_URL_RULES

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
            query_param = search.get("queryParam")
            if query_param is not None:
                self.assertIsInstance(query_param, str, site_id)
                self.assertTrue(query_param, site_id)
            path_term_patterns = search.get("pathTermPatterns", [])
            self.assertIsInstance(path_term_patterns, list, site_id)
            self.assertTrue(
                all(isinstance(p, str) and p for p in path_term_patterns),
                site_id,
            )
            self.assertTrue(query_param is not None or bool(path_term_patterns), site_id)
            self.assertEqual(search.get("displaySelectors"), [], site_id)
            expected[site_id] = (
                tuple(search["resultPathPatterns"]),
                query_param,
                tuple(path_term_patterns),
                set(cfg["hosts"]),
            )

        actual = {}
        for site_id, hosts, patterns, param, path_patterns in SEARCH_URL_RULES:
            self.assertIn(site_id, expected)
            self.assertTrue(set(hosts).issubset(expected[site_id][3]), site_id)
            actual[site_id] = (
                tuple(p.pattern for p in patterns),
                param,
                tuple(p.pattern for p in path_patterns),
            )

        self.assertEqual(set(actual.keys()), set(expected.keys()))
        for site_id, (patterns, param, path_patterns, _hosts) in expected.items():
            self.assertEqual(actual[site_id], (patterns, param, path_patterns), site_id)

    def test_sites_author_exclude_rules_match_collector(self) -> None:
        sites = json.loads(SITES.read_text(encoding="utf-8"))
        expected = {}
        for site_id, cfg in sites.items():
            if "authorIdSelectors" in cfg:
                selectors = cfg["authorIdSelectors"]
                self.assertIsInstance(selectors, list, site_id)
                self.assertTrue(all(isinstance(s, str) and s for s in selectors), site_id)
            exclude = cfg.get("authorIdExclude")
            if exclude is None:
                continue
            self.assertIsInstance(exclude, list, site_id)
            self.assertTrue(exclude, site_id)
            self.assertTrue(all(isinstance(x, str) and x for x in exclude), site_id)
            expected[site_id] = frozenset(x.lower() for x in exclude)
        self.assertEqual(RESERVED_AUTHOR_IDS_BY_SOURCE, expected)

    def test_image_fetch_hosts_and_manifest_permissions_are_strict(self) -> None:
        sites = json.loads(SITES.read_text(encoding="utf-8"))
        expected_hosts = ["http://127.0.0.1:8765/*"]
        for site_id, cfg in sites.items():
            hosts = cfg.get("imageFetchHosts")
            self.assertIsInstance(hosts, list, site_id)
            self.assertTrue(hosts, site_id)
            for host in hosts:
                self.assertIsInstance(host, str, site_id)
                self.assertNotIn("*", host, site_id)
                self.assertNotIn("/", host, site_id)
                perm = f"https://{host}/*"
                if perm not in expected_hosts:
                    expected_hosts.append(perm)
        for manifest_name in ("manifest.chrome.json", "manifest.firefox.json"):
            manifest = json.loads((ROOT / manifest_name).read_text(encoding="utf-8"))
            perms = manifest.get("permissions", [])
            host_perms = manifest.get("host_permissions", [])
            self.assertIn("declarativeNetRequestWithHostAccess", perms, manifest_name)
            self.assertNotIn("declarativeNetRequest", perms, manifest_name)
            self.assertNotIn("<all_urls>", host_perms, manifest_name)
            self.assertEqual(host_perms, expected_hosts, manifest_name)


if __name__ == "__main__":
    unittest.main()
