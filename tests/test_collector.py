from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import unittest
import urllib.parse
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from collector.server import (
    DEFAULT_IMAGE_STOP_FREE_MB,
    DEFAULT_INGEST_STOP_FREE_MB,
    DEFAULT_MAX_DATA_BYTES,
    DEFAULT_MAX_IMAGES_BYTES,
    EVENT_RETENTION_DAYS,
    Collector,
    Handler,
    StorageLimitError,
    _safe_create_connection,
    canonical_url,
    disk_status,
    is_safe_url,
    referer_url,
)

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


def _fake_addrinfo(*ips: str):
    real_getaddrinfo = socket.getaddrinfo

    def _resolver(host, port, *args, **kwargs):
        if host in ("127.0.0.1", "localhost", "::1"):
            return real_getaddrinfo(host, port, *args, **kwargs)
        result = []
        for ip in ips:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port or 0, 0, 0) if family == socket.AF_INET6 else (ip, port or 0)
            result.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
        return result

    return _resolver


def _disk_usage(free_bytes: int):
    return shutil._ntuple_diskusage(total=100 * 1024**3, used=100 * 1024**3 - free_bytes, free=free_bytes)


def _event(action: str) -> dict:
    return {
        "schema": 2,
        "source": "x",
        "action": action,
        "item": {"type": "post", "id": "1", "url": "https://example.com/post/1"},
        "images": [{"url": "https://example.com/a.jpg"}],
        "metadata": {},
    }


class _PublicDnsMixin:
    def setUp(self) -> None:
        super().setUp()
        patcher = patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34"))
        patcher.start()
        self.addCleanup(patcher.stop)


class CollectorImagePolicyTest(_PublicDnsMixin, unittest.TestCase):
    def _run(self, action: str, download_all: bool = False) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=True, download_all=download_all)
            collector._fetch_image = lambda url, referer: (
                b"\x89PNG\r\n\x1a\n",
                "image/png",
            )
            return collector.handle_event(_event(action), "127.0.0.1")

    def test_click_keeps_url_only(self) -> None:
        event = self._run("click")
        self.assertNotIn("path", event["images"][0])

    def test_like_downloads(self) -> None:
        event = self._run("like")
        image = event["images"][0]
        self.assertIn("hash", image)
        self.assertEqual(image["content_type"], "image/png")
        self.assertNotIn("path", image)
        self.assertNotIn("remote", event)

    def test_download_all_overrides(self) -> None:
        event = self._run("click", download_all=True)
        self.assertIn("hash", event["images"][0])
        self.assertNotIn("path", event["images"][0])


class SafeUrlTest(unittest.TestCase):
    def test_public_urls_allowed(self) -> None:
        with patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")):
            for url in ("https://example.com/a.jpg", "http://example.com:8080/x"):
                self.assertTrue(is_safe_url(url), url)
        self.assertTrue(is_safe_url("https://93.184.216.34/a.jpg"))

    def test_private_and_obfuscated_rejected(self) -> None:
        urls = (
            "http://127.0.0.1/x",
            "http://127.0.0.1./x",
            "http://127.1/x",
            "http://2130706433/x",
            "http://0x7f000001/x",
            "http://localhost/x",
            "http://localhost./x",
            "http://sub.localhost/x",
            "http://[::1]/x",
            "http://[::ffff:127.0.0.1]/x",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/x",
            "http://printer.local/x",
            "http://service.internal/x",
            "file:///etc/passwd",
        )
        for url in urls:
            self.assertFalse(is_safe_url(url), url)

    def test_dns_resolving_to_private_ips_rejected(self) -> None:
        private_ips = (
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.5",
            "192.168.1.10",
            "169.254.169.254",
            "::1",
            "::ffff:127.0.0.1",
            "fe80::1%eth0",
            "fc00::1",
        )
        for ip in private_ips:
            with self.subTest(ip=ip):
                with patch("collector.server.socket.getaddrinfo", _fake_addrinfo(ip)):
                    self.assertFalse(is_safe_url("https://rebind.example/a.png"))

    def test_dns_mixed_public_and_private_rejected(self) -> None:
        with patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34", "127.0.0.1")):
            self.assertFalse(is_safe_url("https://dual.example/a.png"))

    def test_dns_resolution_failure_fails_closed(self) -> None:
        with patch("collector.server.socket.getaddrinfo", side_effect=socket.gaierror("offline")):
            self.assertFalse(is_safe_url("https://offline.example/a.png"))

    def test_safe_create_connection_pins_ip_and_blocks_rebinding(self) -> None:
        connected = []

        def fake_connect(addr, timeout=None, source_address=None):
            connected.append(addr)
            return object()

        with (
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
            patch("collector.server.socket.create_connection", fake_connect),
        ):
            _safe_create_connection(("example.com", 443), timeout=5)
        self.assertEqual(connected, [("93.184.216.34", 443)])

        with patch("collector.server.socket.getaddrinfo", _fake_addrinfo("127.0.0.1")):
            with self.assertRaises(ValueError):
                _safe_create_connection(("rebind.example", 80), timeout=5)


class FilePermissionTest(_PublicDnsMixin, unittest.TestCase):
    def test_files_are_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=True)
            collector._fetch_image = lambda url, referer: (b"\x89PNG\r\n\x1a\n", "image/png")
            event = collector.handle_event(_event("like"), "127.0.0.1")

            digest = event["images"][0]["hash"]
            image_path = next(collector.images_dir.glob(f"{digest}.*"))
            self.assertEqual(stat.S_IMODE(image_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(collector.events_path.stat().st_mode), 0o600)


class TokenPathTest(unittest.TestCase):
    def test_custom_token_path_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "custom-token"
            collector = Collector(Path(tmp), "token", download=False, token_path=path)
            self.assertEqual(collector.token_path, path)

    def test_default_token_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=False)
            self.assertEqual(collector.token_path, Path(tmp) / "token")


class EventIdempotencyTest(_PublicDnsMixin, unittest.TestCase):
    def test_same_event_is_stored_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=False)
            event = _event("like")
            event["id"] = "same-id"

            first = collector.handle_event(dict(event), "127.0.0.1")
            second = collector.handle_event(dict(event), "127.0.0.1")

            self.assertNotIn("duplicate", first)
            self.assertTrue(second.get("duplicate"))
            self.assertEqual(len(collector.events_path.read_text(encoding="utf-8").splitlines()), 1)

    def test_recent_ids_are_loaded_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            event = _event("like")
            event["id"] = "same-id"
            collector = Collector(Path(tmp), "token", download=False)
            collector.handle_event(dict(event), "127.0.0.1")

            restarted = Collector(Path(tmp), "token", download=False)
            again = restarted.handle_event(dict(event), "127.0.0.1")
            self.assertTrue(again.get("duplicate"))

    def test_empty_event_id_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=False)
            first = _event("like")
            first["id"] = ""
            second = _event("like")
            second["id"] = ""

            stored_first = collector.handle_event(first, "127.0.0.1")
            stored_second = collector.handle_event(second, "127.0.0.1")

            self.assertTrue(stored_first["id"])
            self.assertTrue(stored_second["id"])
            self.assertNotEqual(stored_first["id"], stored_second["id"])
            self.assertEqual(
                len(collector.events_path.read_text(encoding="utf-8").splitlines()), 2
            )

    def test_non_string_event_id_is_replaced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=False)
            event = _event("like")
            event["id"] = 123

            stored = collector.handle_event(event, "127.0.0.1")
            self.assertIsInstance(stored["id"], str)
            self.assertTrue(stored["id"])

    def test_concurrent_same_event_is_stored_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=False)
            results: list[dict] = []
            barrier = threading.Barrier(8)

            def send() -> None:
                event = _event("like")
                event["id"] = "race-id"
                barrier.wait()
                results.append(collector.handle_event(event, "127.0.0.1"))

            threads = [threading.Thread(target=send) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(
                len(collector.events_path.read_text(encoding="utf-8").splitlines()), 1
            )
            self.assertEqual(sum(1 for r in results if r.get("duplicate")), 7)

    def test_seen_ids_persist_beyond_2000_and_256kib_after_restart(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
        ):
            collector = Collector(Path(tmp), "token", download=False)
            padding = "x" * 200
            for idx in range(2100):
                ev = _event("click")
                ev["id"] = f"evt-{idx:05d}"
                ev["item"]["body"] = padding
                collector.handle_event(ev, "127.0.0.1")

            self.assertGreater(collector.events_path.stat().st_size, 262_144)
            self.assertTrue(collector.seen_ids_path.exists())
            self.assertEqual(stat.S_IMODE(collector.seen_ids_path.stat().st_mode), 0o600)

            restarted = Collector(Path(tmp), "token", download=False)
            first_again = _event("click")
            first_again["id"] = "evt-00000"
            result = restarted.handle_event(first_again, "127.0.0.1")
            self.assertTrue(result.get("duplicate"))
            self.assertEqual(restarted.events_count(), 2100)

    def test_legacy_events_jsonl_without_seen_ids_is_backfilled_on_startup(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
        ):
            data_dir = Path(tmp)
            padding = "y" * 200
            lines = [
                json.dumps(
                    {
                        "schema": 3,
                        "id": f"legacy-{idx:05d}",
                        "source": "x",
                        "action": "click",
                        "created_at": "2026-12-03T00:00:00Z",
                        "item": {"type": "post", "id": str(idx), "url": "https://example.com/post/1", "body": padding},
                        "images": [],
                    },
                    separators=(",", ":"),
                )
                + "\n"
                for idx in range(2100)
            ]
            (data_dir / "events.jsonl").write_text("".join(lines), encoding="utf-8")
            self.assertGreater((data_dir / "events.jsonl").stat().st_size, 262_144)
            self.assertFalse((data_dir / "seen_ids.txt").exists())

            collector = Collector(data_dir, "token", download=False)
            self.assertTrue(collector.seen_ids_path.exists())
            self.assertEqual(stat.S_IMODE(collector.seen_ids_path.stat().st_mode), 0o600)
            dup = _event("click")
            dup["id"] = "legacy-00000"
            self.assertTrue(collector.handle_event(dup, "127.0.0.1").get("duplicate"))

    def test_crash_tail_recovery_from_events_jsonl(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
        ):
            data_dir = Path(tmp)
            (data_dir / "seen_ids.txt").write_text("id-1\n", encoding="utf-8")
            records = [
                {"id": "id-1", "created_at": "2026-12-03T00:00:00Z"},
                {"id": "id-2", "created_at": "2026-12-03T00:00:01Z"},
            ]
            (data_dir / "events.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8"
            )
            collector = Collector(data_dir, "token", download=False)
            ev = _event("click")
            ev["id"] = "id-2"
            self.assertTrue(collector.handle_event(ev, "127.0.0.1").get("duplicate"))
            self.assertIn("id-2", collector.seen_ids_path.read_text(encoding="utf-8").splitlines())

    def test_special_chars_in_id_roundtrip(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
        ):
            collector = Collector(Path(tmp), "token", download=False)
            weird_id = '"quoted"\nline2'
            ev = _event("click")
            ev["id"] = weird_id
            collector.handle_event(ev, "127.0.0.1")

            restarted = Collector(Path(tmp), "token", download=False)
            ev2 = _event("click")
            ev2["id"] = weird_id
            self.assertTrue(restarted.handle_event(ev2, "127.0.0.1").get("duplicate"))


class DiskStatusTest(unittest.TestCase):
    def test_threshold_override_marks_low(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"ATELIER_LOW_DISK_MB": "999999999"}):
                status = disk_status(tmp)
        self.assertGreaterEqual(status["free_mb"], 0)
        self.assertTrue(status["low"])

    def test_zero_threshold_is_not_low(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ,
                {"ATELIER_LOW_DISK_MB": "0", "ATELIER_IMAGE_LOW_DISK_MB": "0"},
            ):
                status = disk_status(tmp)
        self.assertFalse(status["low"])
        self.assertFalse(status["image_low"])

    def test_staged_thresholds_and_diagnostics_wiring(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.shutil.disk_usage", return_value=_disk_usage(3 * 1024**3)),
        ):
            collector = Collector(Path(tmp), "token", download=False)
            diag = collector.diagnostics()
        self.assertEqual(diag["disk"]["free_mb"], 3 * 1024)
        self.assertFalse(diag["disk"]["low"])
        self.assertTrue(diag["disk"]["image_low"])
        self.assertEqual(diag["disk"]["ingest_stop_free_mb"], 1024)
        self.assertEqual(diag["disk"]["image_stop_free_mb"], 5 * 1024)
        self.assertTrue(diag["storage"]["image_save_stopped"])
        self.assertFalse(diag["storage"]["ingest_stopped"])
        self.assertIsNone(diag["storage"]["event_retention_days"])


class StorageCapacityTest(unittest.TestCase):
    def test_defaults_match_2026_12_03_measurement(self) -> None:
        self.assertIsNone(EVENT_RETENTION_DAYS)
        self.assertEqual(DEFAULT_MAX_DATA_BYTES, 20 * 1024**3)
        self.assertEqual(DEFAULT_MAX_IMAGES_BYTES, 10 * 1024**3)
        self.assertEqual(DEFAULT_IMAGE_STOP_FREE_MB, 5 * 1024)
        self.assertEqual(DEFAULT_INGEST_STOP_FREE_MB, 1024)

    def test_image_limit_stops_images_but_keeps_events_and_recovers(self) -> None:
        img1 = b"\x89PNG\r\n\x1a\n" + b"A" * 24
        img2 = b"\x89PNG\r\n\x1a\n" + b"B" * 24
        img3 = b"\x89PNG\r\n\x1a\n" + b"C" * 24
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
            patch("collector.server.shutil.disk_usage", return_value=_disk_usage(20 * 1024**3)),
        ):
            collector = Collector(
                Path(tmp),
                "token",
                download=True,
                max_images_bytes=len(img1),
                max_data_bytes=10 * 1024**2,
            )
            fetch_calls = []

            def fake_fetch(url, referer):
                fetch_calls.append(url)
                return img2, "image/png"

            collector._fetch_image = fake_fetch

            ev1 = _event("like")
            ev1["id"] = "img-1"
            ev1["images"][0]["data"] = base64.b64encode(img1).decode("ascii")
            ev1["images"][0]["content_type"] = "image/png"
            stored1 = collector.handle_event(ev1, "127.0.0.1")
            self.assertIn("hash", stored1["images"][0])

            # Inline image blocked by cumulative image limit, event still recorded
            ev2 = _event("like")
            ev2["id"] = "img-2"
            ev2["images"][0]["data"] = base64.b64encode(img2).decode("ascii")
            ev2["images"][0]["content_type"] = "image/png"
            stored2 = collector.handle_event(ev2, "127.0.0.1")
            self.assertNotIn("hash", stored2["images"][0])
            self.assertEqual(stored2["images"][0]["download_error"], "image_storage_limit")

            # Download path also skips origin fetch when image limit reached
            ev3 = _event("like")
            ev3["id"] = "img-3"
            stored3 = collector.handle_event(ev3, "127.0.0.1")
            self.assertEqual(fetch_calls, [])
            self.assertEqual(stored3["images"][0]["download_error"], "image_storage_limit")
            self.assertEqual(collector.events_count(), 3)

            # Freeing image space resumes image saving
            for p in collector.images_dir.iterdir():
                p.unlink()
            ev4 = _event("like")
            ev4["id"] = "img-4"
            ev4["images"][0]["data"] = base64.b64encode(img3).decode("ascii")
            ev4["images"][0]["content_type"] = "image/png"
            stored4 = collector.handle_event(ev4, "127.0.0.1")
            self.assertIn("hash", stored4["images"][0])
            self.assertNotIn("download_error", stored4["images"][0])

    def test_low_disk_5gib_stops_images_but_keeps_events(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
            patch("collector.server.shutil.disk_usage", return_value=_disk_usage(4 * 1024**3)),
        ):
            collector = Collector(Path(tmp), "token", download=True)
            collector._fetch_image = lambda *a: (_ for _ in ()).throw(AssertionError("should not fetch"))
            ev = _event("like")
            ev["id"] = "low5g-1"
            ev["images"][0]["data"] = base64.b64encode(PNG_BYTES).decode("ascii")
            ev["images"][0]["content_type"] = "image/png"
            stored = collector.handle_event(ev, "127.0.0.1")
            self.assertNotIn("hash", stored["images"][0])
            self.assertEqual(stored["images"][0]["download_error"], "low_disk_space")
            self.assertEqual(collector.events_count(), 1)

    def test_low_disk_1gib_stops_ingest_http_507_and_allows_retry_after_recovery(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
        ):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.collector = Collector(Path(tmp), "tok", download=False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                body = json.dumps({**_event("click"), "id": "retry-after-disk"}).encode("utf-8")
                with patch("collector.server.shutil.disk_usage", return_value=_disk_usage(512 * 1024**2)):
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request(
                        "POST",
                        "/api/collect",
                        body=body,
                        headers={"Content-Type": "application/json", "X-Atelier-Token": "tok"},
                    )
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                self.assertEqual(resp.status, 507)
                self.assertFalse(data["ok"])
                self.assertEqual(data["error"], "low_disk_space")
                self.assertEqual(server.collector.events_count(), 0)
                self.assertFalse(server.collector.seen_ids_path.exists())

                with patch("collector.server.shutil.disk_usage", return_value=_disk_usage(10 * 1024**3)):
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request(
                        "POST",
                        "/api/collect",
                        body=body,
                        headers={"Content-Type": "application/json", "X-Atelier-Token": "tok"},
                    )
                    resp = conn.getresponse()
                    data = json.loads(resp.read().decode("utf-8"))
                    conn.close()
                self.assertEqual(resp.status, 201)
                self.assertTrue(data["ok"])
                self.assertNotIn("duplicate", data["event"])
                self.assertEqual(server.collector.events_count(), 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_total_data_limit_stops_ingest_and_preserves_existing(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
            patch("collector.server.shutil.disk_usage", return_value=_disk_usage(20 * 1024**3)),
        ):
            collector = Collector(Path(tmp), "tok", download=False, max_data_bytes=500)
            ev1 = _event("click")
            ev1["id"] = "cap-1"
            collector.handle_event(ev1, "127.0.0.1")
            before = collector.events_path.read_bytes()

            ev2 = _event("click")
            ev2["id"] = "cap-2"
            with self.assertRaises(StorageLimitError) as ctx:
                collector.handle_event(ev2, "127.0.0.1")
            self.assertEqual(ctx.exception.code, "data_limit_exceeded")
            self.assertEqual(collector.events_path.read_bytes(), before)
            self.assertEqual(collector.events_count(), 1)

            # Raising limit allows retry with the same ID
            collector.max_data_bytes = 10_000
            stored = collector.handle_event(ev2, "127.0.0.1")
            self.assertNotIn("duplicate", stored)
            self.assertEqual(collector.events_count(), 2)


class EventsCountCacheTest(unittest.TestCase):
    def test_events_count_avoids_full_rescan_and_tracks_updates(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
        ):
            collector = Collector(Path(tmp), "token", download=False)
            self.assertEqual(collector.events_count(), 0)
            with patch.object(collector, "_index_lines_locked", wraps=collector._index_lines_locked) as spy:
                for idx in range(5):
                    ev = _event("click")
                    ev["id"] = f"cnt-{idx}"
                    collector.handle_event(ev, "127.0.0.1")
                self.assertEqual(collector.events_count(), 5)
                self.assertEqual(collector.events_count(), 5)
                self.assertEqual(spy.call_count, 0)

            # External append is picked up incrementally
            with collector.events_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"id": "ext-1", "created_at": "2026-12-03T00:00:00Z"}) + "\n")
            self.assertEqual(collector.events_count(), 6)


def _v3_event() -> dict:
    return {
        "schema": 3,
        "id": "v3-id",
        "source": "x",
        "action": "like",
        "route": "action",
        "status": "confirmed",
        "item": {
            "type": "post",
            "id": "1",
            "url": "https://example.com/post/1",
            "body": "hello body",
            "body_truncated": True,
            "tags": ["tag1", "tag2"],
            "tags_truncated": True,
            "author": {"name": "Alice", "id": "alice", "truncated": True},
        },
        "images": [{"url": "https://example.com/a.jpg", "variant": "original", "targeted": True}],
        "sampling": {"selected": 1, "candidates": 2, "capped": False, "conditions": "cond"},
        "collector": {"schema_version": 3, "extension_version": "1.0", "build_hash": "abc"},
        "dwell_seconds": 5.5,
        "surface": "timeline",
        "removed": True,
        "search_term": "query",
        "comment": {"body": "my comment", "truncated": True},
        "gaps": {"dropped": 2},
        "metadata": {"via": "sample"},
    }


class SchemaV3Test(_PublicDnsMixin, unittest.TestCase):
    def _run(self, payload: dict) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=False)
            collector.handle_event(payload, "127.0.0.1")
            lines = collector.events_path.read_text(encoding="utf-8").splitlines()
            return json.loads(lines[-1])

    def test_v3_fields_preserved(self) -> None:
        payload = _v3_event()
        stored = self._run(payload)
        self.assertEqual(stored.get("route"), "action")
        self.assertEqual(stored.get("status"), "confirmed")
        self.assertEqual(stored.get("sampling"), payload["sampling"])
        self.assertEqual(stored.get("collector"), payload["collector"])
        self.assertEqual(stored.get("dwell_seconds"), 5.5)
        self.assertEqual(stored.get("surface"), "timeline")
        self.assertTrue(stored.get("removed"))
        self.assertEqual(stored.get("search_term"), "query")
        self.assertEqual(stored.get("comment"), payload["comment"])
        self.assertNotIn("gaps", stored)
        item = stored["item"]
        self.assertEqual(item.get("body"), "hello body")
        self.assertTrue(item.get("body_truncated"))
        self.assertEqual(item.get("tags"), ["tag1", "tag2"])
        self.assertTrue(item.get("tags_truncated"))
        self.assertEqual(item.get("author"), payload["item"]["author"])
        img = stored["images"][0]
        self.assertEqual(img.get("variant"), "original")
        self.assertTrue(img.get("targeted"))
        self.assertEqual(stored.get("observation_route"), "action")
        self.assertNotIn("metadata", stored)
        self.assertNotIn("title", item)
        self.assertNotIn("alt", item)

    def test_v2_backward_compat(self) -> None:
        payload = _event("like")
        payload["metadata"] = {"via": "item_link"}
        payload["id"] = "v2-id"
        stored = self._run(payload)
        self.assertEqual(stored.get("observation_route"), "item_link")
        self.assertNotIn("route", stored)
        self.assertNotIn("status", stored)

    def test_v3_route_priority(self) -> None:
        payload = _v3_event()
        payload["route"] = "page_collect"
        payload["metadata"] = {"via": "sample"}
        stored = self._run(payload)
        self.assertEqual(stored.get("observation_route"), "page_collect")
        self.assertEqual(stored.get("route"), "page_collect")

    def test_legacy_v1_drops_gaps_key(self) -> None:
        payload = {
            "source": "x",
            "action": "click",
            "page_url": "https://example.com/post/1",
            "image_url": "https://example.com/a.jpg",
            "gaps": {"dropped": 1},
        }
        stored = self._run(payload)
        self.assertNotIn("gaps", stored)

    def test_x_reserved_author_ids_are_dropped(self) -> None:
        reserved_samples = (
            "home",
            "Home",
            "i",
            "search",
            "SEARCH",
            "explore",
            "notifications",
            "messages",
            "bookmarks",
            "compose",
            "settings",
            "hashtag",
        )
        for idx, bad_id in enumerate(reserved_samples):
            for source in ("x", "twitter"):
                payload = _v3_event()
                payload["id"] = f"reserved-{source}-{idx}"
                payload["source"] = source
                payload["item"]["author"] = {"id": bad_id}
                stored = self._run(payload)
                self.assertNotIn("author", stored["item"], (source, bad_id))

        # Keep author.name when only author.id is a reserved path.
        payload_with_name = _v3_event()
        payload_with_name["id"] = "reserved-keep-name"
        payload_with_name["item"]["author"] = {"name": "Real Display", "id": "home"}
        stored_name = self._run(payload_with_name)
        self.assertEqual(stored_name["item"].get("author"), {"name": "Real Display"})

        # Non-reserved X handles and non-X sources are preserved.
        payload_valid = _v3_event()
        payload_valid["id"] = "valid-x-author"
        payload_valid["item"]["author"] = {"id": "artist_01"}
        stored_valid = self._run(payload_valid)
        self.assertEqual(stored_valid["item"].get("author"), {"id": "artist_01"})

        payload_pixiv = _v3_event()
        payload_pixiv["id"] = "pixiv-author"
        payload_pixiv["source"] = "pixiv"
        payload_pixiv["item"]["author"] = {"id": "12345"}
        stored_pixiv = self._run(payload_pixiv)
        self.assertEqual(stored_pixiv["item"].get("author"), {"id": "12345"})


class CanonicalUrlTest(unittest.TestCase):
    def test_userinfo_removed(self) -> None:
        self.assertEqual(
            canonical_url("http://user:pass@example.com/path"),
            "http://example.com/path",
        )
        self.assertEqual(
            canonical_url("http://user@example.com:8080/path?q=1#frag"),
            "http://example.com:8080/path",
        )

    def test_x_status_url_is_canonicalized_as_specified(self) -> None:
        self.assertEqual(
            canonical_url("https://x.com/artist_handle/status/1234567890123456789?s=20#top"),
            "https://x.com/{user}/status/{id}",
        )
        self.assertEqual(
            canonical_url("https://twitter.com/artist_handle/status/1234567890123456789/photo/1"),
            "https://twitter.com/{user}/status/{id}/photo/1",
        )

    def test_search_query_exception_for_phase1_sites(self) -> None:
        self.assertEqual(
            canonical_url("https://user:pass@x.com/search?q=blue+sky&src=typed_query&token=secret#top"),
            "https://x.com/search?q=blue+sky",
        )
        self.assertEqual(
            canonical_url("https://www.pixiv.net/search.php?word=%E9%A2%A8%E6%99%AF+%E7%A9%BA&s_mode=s_tag&secret=1#frag"),
            "https://www.pixiv.net/search.php?word=%E9%A2%A8%E6%99%AF+%E7%A9%BA",
        )
        self.assertEqual(
            canonical_url("https://danbooru.donmai.us/posts?tags=1girl+solo&page=2&api_key=secret#frag"),
            "https://danbooru.donmai.us/posts?tags=1girl+solo",
        )

    def test_search_query_exception_for_phase2_sites(self) -> None:
        # DMM: query-param form (book.dmm.co.jp / www.dmm.co.jp/search/?searchstr=...)
        self.assertEqual(
            canonical_url("https://user:pass@book.dmm.co.jp/search/?searchstr=%E9%A2%A8%E6%99%AF+%E7%A9%BA&service=ebook&n1=secret#frag"),
            "https://book.dmm.co.jp/search/?searchstr=%E9%A2%A8%E6%99%AF+%E7%A9%BA",
        )
        self.assertEqual(
            canonical_url("https://www.dmm.co.jp/search/?category=mono&searchstr=cat&redirect=1&secret=1"),
            "https://www.dmm.co.jp/search/?searchstr=cat",
        )
        # DMM: path-segment form (www.dmm.co.jp/search/=/searchstr=... & /-/search/=/searchstr=...)
        self.assertEqual(
            canonical_url("https://user:pass@www.dmm.co.jp/search/=/searchstr=%E9%A2%A8%E6%99%AF%20%E7%A9%BA/sort=ranking/?token=secret#frag"),
            "https://www.dmm.co.jp/search/=/searchstr=%E9%A2%A8%E6%99%AF%20%E7%A9%BA/sort=ranking/",
        )
        self.assertEqual(
            canonical_url("https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr=2026/limit=100/?secret=1#frag"),
            "https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr=2026/limit=100/",
        )
        # DLsite: path-segment form (/fsr/=/.../keyword/<term>/...)
        self.assertEqual(
            canonical_url("https://user:pass@www.dlsite.com/maniax/fsr/=/language/jp/keyword/%E9%A2%A8%E6%99%AF%20%E7%A9%BA/order/trend/from/fs.header?utm=secret#frag"),
            "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/%E9%A2%A8%E6%99%AF%20%E7%A9%BA/order/trend/from/fs.header",
        )
        self.assertEqual(
            canonical_url("https://www.dlsite.com/home/fsr/=/keyword/2026/from/100/?utm=secret"),
            "https://www.dlsite.com/home/fsr/=/keyword/2026/from/{id}/",
        )
        # Melonbooks: query-param form (/search/search.php?name=...)
        self.assertEqual(
            canonical_url("https://user:pass@www.melonbooks.co.jp/search/search.php?mode=search&name=%E9%A2%A8%E6%99%AF+%E7%A9%BA&text_type=all&token=secret#frag"),
            "https://www.melonbooks.co.jp/search/search.php?name=%E9%A2%A8%E6%99%AF+%E7%A9%BA",
        )

    def test_search_query_truncated_and_normalized(self) -> None:
        raw = "  " + ("a" * 120) + "   " + ("b" * 120) + "  "
        out = canonical_url(f"https://x.com/search?q={raw}&secret=1")
        expected_term = ("a" * 120) + " " + ("b" * 79)
        self.assertEqual(out, f"https://x.com/search?q={expected_term.replace(' ', '+')}")

        # Path-embedded search terms are also normalized and truncated to 200 chars.
        out_dl = canonical_url(
            f"https://www.dlsite.com/maniax/fsr/=/keyword/{urllib.parse.quote(raw, safe='')}/order/trend/?secret=1"
        )
        self.assertEqual(
            out_dl,
            f"https://www.dlsite.com/maniax/fsr/=/keyword/{urllib.parse.quote(expected_term, safe='')}/order/trend/",
        )
        out_dmm = canonical_url(
            f"https://www.dmm.co.jp/search/=/searchstr={urllib.parse.quote(raw, safe='')}/sort=ranking/?secret=1"
        )
        self.assertEqual(
            out_dmm,
            f"https://www.dmm.co.jp/search/=/searchstr={urllib.parse.quote(expected_term, safe='')}/sort=ranking/",
        )

    def test_search_query_stripped_outside_search_pages_and_when_disabled(self) -> None:
        self.assertEqual(
            canonical_url("https://x.com/home?q=not_search&secret=1"),
            "https://x.com/home",
        )
        self.assertEqual(
            canonical_url("https://danbooru.donmai.us/posts/12345?tags=not_search&api_key=secret"),
            "https://danbooru.donmai.us/posts/{id}",
        )
        self.assertEqual(
            canonical_url("https://www.pixiv.net/artworks/12345?word=not_search"),
            "https://www.pixiv.net/artworks/{id}",
        )
        self.assertEqual(
            canonical_url("https://evilx.com/search?q=not_search"),
            "https://evilx.com/search",
        )
        # Phase 2 non-search paths, lookalike hosts, and unverified query formats must strip everything.
        self.assertEqual(
            canonical_url("https://www.dmm.co.jp/dc/doujin/-/detail/=/cid=d_123/?searchstr=not_search&secret=1"),
            "https://www.dmm.co.jp/dc/doujin/-/detail/=/cid=d_123/",
        )
        self.assertEqual(
            canonical_url("https://evildmm.co.jp/search/?searchstr=not_search"),
            "https://evildmm.co.jp/search/",
        )
        self.assertEqual(
            canonical_url("https://www.dlsite.com/maniax/work/=/product_id/RJ123.html?keyword=not_search&secret=1"),
            "https://www.dlsite.com/maniax/work/=/product_id/RJ123.html",
        )
        self.assertEqual(
            canonical_url("https://www.dlsite.com/home/fsr/?keyword=unverified_query&secret=1"),
            "https://www.dlsite.com/home/fsr/",
        )
        self.assertEqual(
            canonical_url("https://www.melonbooks.co.jp/detail/detail.php?product_id=999&name=not_search&secret=1"),
            "https://www.melonbooks.co.jp/detail/detail.php",
        )
        self.assertEqual(
            canonical_url("https://www.melonbooks.co.jp/search_list.php?search_list[search_word]=old_estimate&secret=1"),
            "https://www.melonbooks.co.jp/search_list.php",
        )
        self.assertEqual(
            canonical_url("https://evilmelonbooks.co.jp/search/search.php?name=not_search"),
            "https://evilmelonbooks.co.jp/search/search.php",
        )
        # allow_search_query=False strips query params AND redacts path-embedded search terms.
        self.assertEqual(
            canonical_url("https://x.com/search?q=cat", allow_search_query=False),
            "https://x.com/search",
        )
        self.assertEqual(
            canonical_url("https://book.dmm.co.jp/search/?searchstr=secret", allow_search_query=False),
            "https://book.dmm.co.jp/search/",
        )
        self.assertEqual(
            canonical_url("https://www.dmm.co.jp/search/=/searchstr=secret/sort=ranking/", allow_search_query=False),
            "https://www.dmm.co.jp/search/=/searchstr={search_term}/sort=ranking/",
        )
        self.assertEqual(
            canonical_url("https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr=secret/", allow_search_query=False),
            "https://www.dmm.co.jp/dc/doujin/-/search/=/searchstr={search_term}/",
        )
        self.assertEqual(
            canonical_url("https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/secret/order/trend/", allow_search_query=False),
            "https://www.dlsite.com/maniax/fsr/=/language/jp/keyword/{search_term}/order/trend/",
        )
        self.assertEqual(
            canonical_url("https://www.melonbooks.co.jp/search/search.php?mode=search&name=secret", allow_search_query=False),
            "https://www.melonbooks.co.jp/search/search.php",
        )

    def test_handle_event_normalizes_search_term_and_keeps_search_url_param(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("collector.server.socket.getaddrinfo", _fake_addrinfo("93.184.216.34")),
        ):
            collector = Collector(Path(tmp), "token", download=False)
            payload = {
                "schema": 3,
                "id": "search-norm-1",
                "source": "x",
                "action": "click",
                "item": {
                    "type": "image",
                    "id": None,
                    "url": "https://user:pass@x.com/search?q=blue+sky&token=secret#frag",
                },
                "images": [{"url": "https://pbs.twimg.com/media/AAA?format=jpg&token=img_secret"}],
                "search_term": "  " + ("あ" * 210) + "  ",
            }
            stored = collector.handle_event(payload, "127.0.0.1")
            self.assertEqual(stored["item"]["url"], "https://x.com/search?q=blue+sky")
            self.assertEqual(stored["images"][0]["url"], "https://pbs.twimg.com/media/AAA")
            self.assertEqual(stored["search_term"], "あ" * 200)

            blank = {
                **payload,
                "id": "search-norm-2",
                "search_term": "   \t\n  ",
            }
            stored_blank = collector.handle_event(blank, "127.0.0.1")
            self.assertNotIn("search_term", stored_blank)


class RefererTest(_PublicDnsMixin, unittest.TestCase):
    def test_referer_canonicalized_arg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=True)
            captured = {}

            def fake(url, referer):
                captured["referer"] = referer
                return (b"\x89PNG\r\n\x1a\n", "image/png")

            collector._fetch_image = fake
            event = {
                "schema": 3,
                "source": "x",
                "action": "like",
                "item": {"type": "post", "id": "1", "url": "http://user:pass@example.com/post/1?q=secret#frag"},
                "images": [{"url": "https://example.com/a.jpg"}],
            }
            collector.handle_event(event, "127.0.0.1")
            ref = captured["referer"]
            self.assertNotIn("user:pass", ref)
            self.assertNotIn("?", ref)
            self.assertNotIn("#", ref)
            self.assertIn("example.com", ref)
            self.assertIn("/post/1", ref)

    def test_fetch_image_referer_header(self) -> None:
        captured = {}

        class FakeResp:
            class _Headers:
                def get_content_type(self):
                    return "image/png"

            headers = _Headers()

            def read(self, n):
                return b"\x89PNG\r\n\x1a\n"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(request, timeout=30):
            captured["referer"] = request.get_header("Referer")
            return FakeResp()

        with patch("collector.server._OPENER.open", fake_open):
            with tempfile.TemporaryDirectory() as tmp:
                collector = Collector(Path(tmp), "token", download=False)
                collector._fetch_image(
                    "https://example.com/a.jpg",
                    "http://user:pass@example.com/post/1?q=1#frag",
                )
        ref = captured["referer"]
        self.assertNotIn("user:pass", ref)
        self.assertNotIn("?", ref)
        self.assertNotIn("#", ref)


class DownloadErrorTest(_PublicDnsMixin, unittest.TestCase):
    def _run(self, de) -> str | None:
        with tempfile.TemporaryDirectory() as tmp:
            collector = Collector(Path(tmp), "token", download=False)
            event = {
                "schema": 3,
                "source": "x",
                "action": "seen",
                "item": {"type": "image", "id": None, "url": "https://example.com/post/1"},
                "images": [{"url": "https://example.com/a.jpg", "download_error": de}],
            }
            collector.handle_event(event, "127.0.0.1")
            stored = json.loads(collector.events_path.read_text(encoding="utf-8").splitlines()[0])
            return stored["images"][0].get("download_error")

    def test_word_only(self) -> None:
        self.assertEqual(self._run("not_displayed"), "not_displayed")

    def test_word_with_description(self) -> None:
        self.assertEqual(self._run("cors_blocked: 取得できません"), "cors_blocked: 取得できません")

    def test_url_replaced(self) -> None:
        self.assertEqual(self._run("failed: https://example.com/x.jpg"), "failed: [url]")


if __name__ == "__main__":
    unittest.main()
