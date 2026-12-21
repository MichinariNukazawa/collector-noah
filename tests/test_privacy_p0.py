from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from collector.server import Collector, Handler, HARDEN_MARKER_FILENAME, SEEN_IDS_FILENAME, _harden_permissions


def _event() -> dict:
    return {
        "schema": 2,
        "source": "x",
        "action": "like",
        "item": {
            "type": "post",
            "id": "1",
            "url": "https://example.com/post/12345?token=secret",
            "title": "秘密のタイトル",
        },
        "images": [
            {"url": "https://example.com/a.jpg?token=secret", "alt": "秘密のalt"}
        ],
        "metadata": {"alt": "秘密の作品名", "title": "Alice"},
    }


class CollectorPrivacyTest(unittest.TestCase):
    def setUp(self) -> None:
        real_getaddrinfo = socket.getaddrinfo

        def fake_addrinfo(host, port, *args, **kwargs):
            if host in ("127.0.0.1", "localhost", "::1"):
                return real_getaddrinfo(host, port, *args, **kwargs)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port or 0))]

        patcher = patch("collector.server.socket.getaddrinfo", fake_addrinfo)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.collector = Collector(Path(self.tmp.name), "token", download=True)
        self.collector._fetch_image = lambda url, referer: (
            b"\x89PNG\r\n\x1a\n",
            "image/png",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_event_drops_query_alt_ip_and_path(self) -> None:
        event = self.collector.handle_event(_event(), "203.0.113.9")
        self.assertNotIn("remote", event)
        self.assertNotIn("metadata", event)
        self.assertNotIn("path", event["images"][0])
        self.assertNotIn("token=secret", event["item"]["url"])
        self.assertNotIn("token=secret", event["images"][0]["url"])
        stored = self.collector.events_path.read_text(encoding="utf-8")
        self.assertNotIn("token=secret", stored)
        self.assertNotIn("203.0.113.9", stored)
        self.assertNotIn("秘密の作品名", stored)
        self.assertNotIn("秘密のタイトル", stored)
        self.assertNotIn("秘密のalt", stored)
        self.assertNotIn(str(self.tmp.name), stored)

    def test_svg_is_not_saved(self) -> None:
        self.collector._fetch_image = lambda url, referer: (
            b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
            "image/svg+xml",
        )
        event = self.collector.handle_event(_event(), "127.0.0.1")
        self.assertNotIn("hash", event["images"][0])
        self.assertTrue(event["images"][0].get("download_error"))

    def test_existing_images_are_hardened(self) -> None:
        images = Path(self.tmp.name) / "images"
        images.mkdir()
        path = images / "old.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n")
        path.chmod(0o664)
        seen_ids = Path(self.tmp.name) / SEEN_IDS_FILENAME
        seen_ids.write_text("id-1\n", encoding="utf-8")
        seen_ids.chmod(0o644)

        _harden_permissions(Path(self.tmp.name), Path(self.tmp.name) / "token")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(seen_ids.stat().st_mode), 0o600)
        marker = Path(self.tmp.name) / HARDEN_MARKER_FILENAME
        self.assertTrue(marker.exists())
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)

        # Second run with unchanged images/ must skip os.walk completely
        with patch("collector.server.os.walk", side_effect=AssertionError("unexpected full walk")):
            _harden_permissions(Path(self.tmp.name), Path(self.tmp.name) / "token")

        # Adding a new unhardened image triggers differential hardening
        new_path = images / "new.png"
        new_path.write_bytes(b"\x89PNG\r\n\x1a\n")
        new_path.chmod(0o644)
        st = images.stat()
        os.utime(images, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        _harden_permissions(Path(self.tmp.name), Path(self.tmp.name) / "token")
        self.assertEqual(stat.S_IMODE(new_path.stat().st_mode), 0o600)

        # force=True hardens in-place mode changes even when images/ dir mtime is unchanged
        path.chmod(0o644)
        _harden_permissions(Path(self.tmp.name), Path(self.tmp.name) / "token", force=True)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_dns_ssrf_hostname_resolving_to_loopback_is_rejected(self) -> None:
        def fake_addrinfo(host, port, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port or 0))]

        event = _event()
        event["item"]["url"] = "https://127.0.0.1.nip.io/post/1"
        with patch("collector.server.socket.getaddrinfo", fake_addrinfo):
            with self.assertRaises(ValueError):
                self.collector.handle_event(event, "127.0.0.1")

    def test_search_term_excluded_from_diagnostics_and_inventory(self) -> None:
        event = {
            "schema": 3,
            "id": "priv-search-1",
            "source": "x",
            "action": "click",
            "item": {
                "type": "image",
                "id": None,
                "url": "https://alice:pw@x.com/search?q=SECRET_SEARCH_TERM&token=SECRET_Q#SECRET_F",
            },
            "images": [{"url": "https://bob:pw@pbs.twimg.com/media/AAA?token=IMG_SECRET"}],
            "search_term": "SECRET_SEARCH_TERM",
        }
        stored = self.collector.handle_event(event, "127.0.0.1")
        self.assertEqual(stored["item"]["url"], "https://x.com/search?q=SECRET_SEARCH_TERM")
        self.assertEqual(stored["search_term"], "SECRET_SEARCH_TERM")
        events_raw = self.collector.events_path.read_text(encoding="utf-8")
        for forbidden in ("alice:pw", "bob:pw", "SECRET_Q", "SECRET_F", "IMG_SECRET"):
            self.assertNotIn(forbidden, events_raw)

        diag_raw = json.dumps(self.collector.diagnostics(), ensure_ascii=False)
        self.assertNotIn("SECRET_SEARCH_TERM", diag_raw)
        self.assertNotIn("SECRET_Q", diag_raw)
        self.assertNotIn("alice:pw", diag_raw)
        self.assertEqual(self.collector.diagnostics()["recent"][-1]["item"]["url"], "https://x.com/search")

        inv = self.collector.handle_inventory(
            {
                "url": "https://x.com/search?q=SECRET_SEARCH_TERM&token=SECRET_Q",
                "site": "x.com",
                "source": "x",
                "controls": [],
            },
            "127.0.0.1",
        )
        self.assertEqual(inv["url"], "https://x.com/search")
        inv_raw = self.collector.inventory_path.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_SEARCH_TERM", inv_raw)
        self.assertNotIn("SECRET_Q", inv_raw)

    def test_phase2_search_terms_excluded_from_diagnostics_and_inventory(self) -> None:
        cases = [
            (
                "priv-dmm-q",
                "dmm",
                "https://alice:pw@book.dmm.co.jp/search/?searchstr=SECRET_DMM_Q&service=ebook&n1=SECRET_NONSEARCH#FRAG_DMM",
                "https://book.dmm.co.jp/search/?searchstr=SECRET_DMM_Q",
                "https://book.dmm.co.jp/search/",
                "SECRET_DMM_Q",
                "https://bob:pw@pics.dmm.co.jp/digital/book/a.jpg?token=IMG_DMM_SECRET",
            ),
            (
                "priv-dmm-path",
                "dmm",
                "https://alice:pw@www.dmm.co.jp/dc/doujin/-/search/=/searchstr=SECRET_DMM_PATH/sort=ranking/?token=SECRET_NONSEARCH#FRAG_DMM2",
                "https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr=SECRET_DMM_PATH/sort=ranking/",
                "https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr={search_term}/sort=ranking/",
                "SECRET_DMM_PATH",
                "https://bob:pw@pics.dmm.co.jp/digital/doujin/b.jpg?token=IMG_DMM_SECRET2",
            ),
            (
                "priv-dlsite-path",
                "dlsite",
                "https://alice:pw@www.dlsite.com/maniax/fsr/=/language/jp/keyword/SECRET_DLSITE_PATH/order/trend/?utm=SECRET_NONSEARCH#FRAG_DL",
                "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/SECRET_DLSITE_PATH/order/trend/",
                "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/{search_term}/order/trend/",
                "SECRET_DLSITE_PATH",
                "https://bob:pw@img.dlsite.jp/modpub/images2/work/doujin/RJ123.jpg?token=IMG_DL_SECRET",
            ),
            (
                "priv-melon-q",
                "melonbooks",
                "https://alice:pw@www.melonbooks.co.jp/search/search.php?mode=search&name=SECRET_MELON_Q&category_id=0&token=SECRET_NONSEARCH#FRAG_MB",
                "https://www.melonbooks.co.jp/search/search.php?name=SECRET_MELON_Q",
                "https://www.melonbooks.co.jp/search/search.php",
                "SECRET_MELON_Q",
                "https://bob:pw@melonbooks.akamaized.net/item/999.jpg?token=IMG_MB_SECRET",
            ),
        ]
        for event_id, source, raw_url, expected_url, expected_diag_url, secret_term, img_url in cases:
            event = {
                "schema": 3,
                "id": event_id,
                "source": source,
                "action": "click",
                "item": {"type": "image", "id": None, "url": raw_url},
                "images": [{"url": img_url}],
                "search_term": secret_term,
            }
            stored = self.collector.handle_event(event, "127.0.0.1")
            self.assertEqual(stored["item"]["url"], expected_url, event_id)
            self.assertEqual(stored["search_term"], secret_term, event_id)

            diag_raw = json.dumps(self.collector.diagnostics(), ensure_ascii=False)
            self.assertNotIn(secret_term, diag_raw, event_id)
            self.assertNotIn("SECRET_NONSEARCH", diag_raw, event_id)
            self.assertNotIn("alice:pw", diag_raw, event_id)
            self.assertEqual(
                self.collector.diagnostics()["recent"][-1]["item"]["url"],
                expected_diag_url,
                event_id,
            )

            inv = self.collector.handle_inventory(
                {"url": raw_url, "site": source, "source": source, "controls": []},
                "127.0.0.1",
            )
            self.assertEqual(inv["url"], expected_diag_url, event_id)

        events_raw = self.collector.events_path.read_text(encoding="utf-8")
        for forbidden in (
            "alice:pw",
            "bob:pw",
            "SECRET_NONSEARCH",
            "FRAG_DMM",
            "FRAG_DL",
            "FRAG_MB",
            "IMG_DMM_SECRET",
            "IMG_DL_SECRET",
            "IMG_MB_SECRET",
        ):
            self.assertNotIn(forbidden, events_raw)

        inv_raw = self.collector.inventory_path.read_text(encoding="utf-8")
        for forbidden in (
            "SECRET_DMM_Q",
            "SECRET_DMM_PATH",
            "SECRET_DLSITE_PATH",
            "SECRET_MELON_Q",
            "SECRET_NONSEARCH",
        ):
            self.assertNotIn(forbidden, inv_raw)

    def test_diagnostics_includes_disk_without_leaking_paths_or_token(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.collector = self.collector  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
            conn.request("GET", "/api/diagnostics", headers={"X-Atelier-Token": "token"})
            response = conn.getresponse()
            raw = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertNotIn(str(self.tmp.name), raw)
            body = json.loads(raw)
            self.assertIn("disk", body)
            self.assertIn("free_mb", body["disk"])
            self.assertIn("low", body["disk"])
            self.assertIn("image_low", body["disk"])
            self.assertIn("storage", body)
            self.assertIn("max_data_bytes", body["storage"])
            self.assertIn("max_images_bytes", body["storage"])
        finally:
            server.shutdown()
            server.server_close()

    def test_non_loopback_host_is_rejected(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "collector.server", "--host", "0.0.0.0"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("loopback", result.stderr)

    def test_health_and_cors(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.collector = self.collector  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
            conn.request("GET", "/api/health")
            response = conn.getresponse()
            body = response.read().decode("utf-8")
            self.assertEqual(response.status, 200)
            self.assertNotIn("token_path", body)
            self.assertNotIn("disk", body)
            self.assertNotIn("Access-Control-Allow-Origin", response.headers)

            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
            conn.request(
                "OPTIONS",
                "/api/collect",
                headers={"Origin": "chrome-extension://abcdef"},
            )
            response = conn.getresponse()
            response.read()
            self.assertEqual(
                response.getheader("Access-Control-Allow-Origin"),
                "chrome-extension://abcdef",
            )

            conn = HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
            conn.request(
                "OPTIONS",
                "/api/collect",
                headers={"Origin": "https://evil.example"},
            )
            response = conn.getresponse()
            response.read()
            self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
