import json
import socket
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import collector.server as server_mod
from collector.server import Collector, Handler


class EventsApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        data_dir = Path(directory.name)
        records = [
            {"id": "before", "created_at": "2026-11-17T23:59:59.999Z"},
            {"id": "start", "created_at": "2026-11-18T00:00:00+00:00"},
            *(
                {"id": str(index), "created_at": "2026-11-18T12:00:00.123Z"}
                for index in range(10_000)
            ),
            {"id": "after", "created_at": "2026-11-19T00:00:00Z"},
        ]
        (data_dir / "events.jsonl").write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.addClassCleanup(cls.server.server_close)
        cls.server.collector = Collector(data_dir, "test-token", download=False)
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        cls.day = "since=2026-11-18T00:00:00Z&until=2026-11-19T00:00:00%2B00:00"

    def request_events(self, query="", token="test-token"):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request("GET", "/api/events?" + query, headers={"X-Atelier-Token": token})
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()

    def page(self, query, total):
        status, body = self.request_events(query)
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["total"], total)
        return [event["id"] for event in body["events"]]

    def test_range_boundaries_total_and_cap(self):
        ids = self.page(self.day + "&limit=10001", 10_001)
        self.assertEqual(ids, [str(index) for index in range(10_000)])
        self.assertEqual(self.page(self.day + "&offset=10000", 10_001), ["start"])
        self.assertEqual(self.page(self.day + "&offset=10001", 10_001), [])
        self.assertEqual(self.page("since=2026-11-20T00:00:00Z", 0), [])

    def test_one_sided_ranges(self):
        self.assertEqual(self.page("since=2026-11-19T00:00:00Z", 1), ["after"])
        self.assertEqual(self.page("until=2026-11-18T00:00:00Z", 1), ["before"])

    def test_offset_pages_follow_append_order(self):
        self.assertEqual(self.page(self.day + "&limit=2", 10_001), ["9998", "9999"])
        self.assertEqual(self.page(self.day + "&limit=2&offset=2", 10_001), ["9996", "9997"])
        self.assertEqual(self.page("limit=2&offset=1", 10_003), ["9998", "9999"])

    def test_legacy_limit(self):
        self.assertEqual(len(self.page("", 10_003)), 50)
        self.assertEqual(len(self.page("limit=10000", 10_003)), 500)
        self.assertEqual(self.page("limit=0", 10_003), ["after"])
        self.assertEqual(self.page("limit=-1", 10_003), ["after"])

    def test_invalid_query(self):
        for query in (
            "since=bad", "since=", "since=2026-11-18",
            "until=2026-11-19T00:00:00%2B09:00",
            "since=2026-11-19T00:00:00Z&until=2026-11-18T00:00:00Z",
            "offset=-1", "offset=no", "offset=", "limit=no", "limit=",
        ):
            with self.subTest(query=query):
                status, body = self.request_events(query)
                self.assertEqual(status, 400)
                self.assertFalse(body["ok"])
                self.assertTrue(body["error"])

    def test_authentication_precedes_query_validation(self):
        status, body = self.request_events("offset=-1", token="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(body, {"ok": False, "error": "invalid token"})

    def test_ranged_query_avoids_full_reparse(self):
        with patch.object(
            server_mod, "_decode_jsonl_record", wraps=server_mod._decode_jsonl_record
        ) as spy:
            ids = self.page(self.day + "&limit=2", 10_001)
        self.assertEqual(ids, ["9998", "9999"])
        self.assertEqual(spy.call_count, 2)

    def test_unranged_query_avoids_full_reparse(self):
        with patch.object(
            server_mod, "_decode_jsonl_record", wraps=server_mod._decode_jsonl_record
        ) as spy:
            ids = self.page("limit=3&offset=1", 10_003)
        self.assertEqual(ids, ["9997", "9998", "9999"])
        self.assertEqual(spy.call_count, 3)


class EventsApiIncrementalAndEdgeTest(unittest.TestCase):
    def test_post_collect_updates_events_and_diagnostics_incrementally(self):
        real_getaddrinfo = socket.getaddrinfo

        def fake_addrinfo(host, port, *args, **kwargs):
            if host in ("127.0.0.1", "localhost", "::1"):
                return real_getaddrinfo(host, port, *args, **kwargs)
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port or 0))]

        with tempfile.TemporaryDirectory() as tmp, patch("collector.server.socket.getaddrinfo", fake_addrinfo):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.collector = Collector(Path(tmp), "tok", download=False)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for idx, ts in enumerate(("2026-12-01T10:00:00Z", "2026-12-02T10:00:00Z", "2026-12-03T10:00:00Z")):
                    payload = {
                        "schema": 3,
                        "id": f"inc-{idx}",
                        "source": "x",
                        "action": "click",
                        "created_at": ts,
                        "item": {"type": "post", "id": str(idx), "url": f"https://example.com/post/{idx}"},
                        "images": [],
                    }
                    conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    conn.request(
                        "POST",
                        "/api/collect",
                        body=json.dumps(payload).encode("utf-8"),
                        headers={"Content-Type": "application/json", "X-Atelier-Token": "tok"},
                    )
                    resp = conn.getresponse()
                    resp.read()
                    conn.close()
                    self.assertEqual(resp.status, 201)

                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.request(
                    "GET",
                    "/api/events?since=2026-12-02T00:00:00Z&until=2026-12-03T00:00:00Z",
                    headers={"X-Atelier-Token": "tok"},
                )
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertEqual(body["total"], 1)
                self.assertEqual([e["id"] for e in body["events"]], ["inc-1"])

                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                conn.request("GET", "/api/diagnostics", headers={"X-Atelier-Token": "tok"})
                resp = conn.getresponse()
                diag = json.loads(resp.read().decode("utf-8"))
                conn.close()
                self.assertEqual(resp.status, 200)
                self.assertEqual(diag["events_count"], 3)
                self.assertIn("disk", diag)
                self.assertIn("storage", diag)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_invalid_and_blank_lines_preserve_tail_slice_semantics(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            lines = [
                json.dumps({"id": "a", "created_at": "2026-12-01T00:00:00Z"}) + "\n",
                "not-json\n",
                "\n",
                json.dumps({"id": "b", "created_at": "2026-12-02T00:00:00Z"}) + "\n",
                json.dumps({"id": "c", "created_at": "2026-12-03T00:00:00Z"}) + "\n",
            ]
            (data_dir / "events.jsonl").write_text("".join(lines), encoding="utf-8")
            collector = Collector(data_dir, "tok", download=False)
            self.assertEqual(collector.events_count(), 4)
            events, total = collector.events_page(limit=2, offset=0, since=None, until=None)
            self.assertEqual(total, 3)
            self.assertEqual([e["id"] for e in events], ["b", "c"])
            events2, total2 = collector.events_page(limit=2, offset=2, since=None, until=None)
            self.assertEqual(total2, 3)
            self.assertEqual([e["id"] for e in events2], [])
