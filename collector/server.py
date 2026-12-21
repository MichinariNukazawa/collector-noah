"""Collector Noah のローカル受信サーバー。

ブラウザ拡張から `POST /api/collect` を受け取り、JSONLに追記する。
必要なら画像をダウンロードして `images/` に保存する。

標準ライブラリのみ。Windows / macOS / Linux で動く。
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import http.client
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import stat
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from collector.gaps import MAX_BODY as MAX_GAP_BODY
from collector.gaps import GapStore, decode_json, valid_submission

VERSION = "0.1.7"
MAX_BODY = 1_000_000
MAX_INLINE_IMAGE = 675_000
IMAGE_DATA_KEYS = ("data", "blob", "base64", "content", "image_data", "data_url")
OBSERVATION_ROUTES = {"image_click", "action", "sample", "page_collect", "context_menu", "tab", "item_link"}
MAX_IMAGE = 50 * 1024 * 1024
ACTIONS = {"seen", "like", "save", "bookmark", "click", "open", "comment", "follow"}
# 画像を保存する行動。click/open/seen はURLだけ残し、必要になったら後で取得する
DOWNLOAD_ACTIONS = {"like", "save", "bookmark", "comment"}
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif"}
IMAGE_RE = re.compile(r"\.(png|jpe?g|webp|gif|avif)(?:$|[?#])", re.I)
EXTENSION_ORIGIN = re.compile(r"(?:chrome|moz)-extension://[a-zA-Z0-9-]+")
ALLOWED_IMAGE_TYPES = {
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "image/avif",
}
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# 容量・保持の運用パラメータ既定値（2026-12-03 の実測に基づき固定。環境変数または引数で上書き可）
MIB = 1024 * 1024
GIB = 1024 * MIB
EVENT_RETENTION_DAYS: int | None = None          # イベント保持: 無期限
DEFAULT_MAX_DATA_BYTES = 20 * GIB                # 受信側データ全体の上限: 20 GiB
DEFAULT_MAX_IMAGES_BYTES = 10 * GIB              # 画像の累積上限: 10 GiB
DEFAULT_IMAGE_STOP_FREE_MB = 5 * 1024            # 空き 5 GiB 未満で画像保存を停止
DEFAULT_INGEST_STOP_FREE_MB = 1 * 1024           # 空き 1 GiB 未満で新規受付を停止

SEEN_IDS_FILENAME = "seen_ids.txt"
SEEN_TAIL_RECOVERY_BYTES = 65_536
HARDEN_MARKER_FILENAME = ".permissions_hardened"


class StorageLimitError(OSError):
    """Raised when receiver storage limits prevent accepting a new record."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


class _ImageStorageLimitError(OSError):
    """Raised when image saving must stop while event recording continues."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def disk_status(
    path: str | Path,
    threshold_mb: int | None = None,
    image_threshold_mb: int | None = None,
) -> dict[str, Any]:
    """Return free space and staged low-disk flags for a data directory.

    Thresholds are in MiB:
    - ``ATELIER_LOW_DISK_MB`` overrides the ingest-stop threshold (default 1024 MiB = 1 GiB).
    - ``ATELIER_IMAGE_LOW_DISK_MB`` overrides the image-stop threshold (default 5120 MiB = 5 GiB).
    """
    if threshold_mb is None:
        threshold_mb = _env_int("ATELIER_LOW_DISK_MB", DEFAULT_INGEST_STOP_FREE_MB)
    threshold_mb = max(0, threshold_mb)
    if image_threshold_mb is None:
        image_threshold_mb = _env_int("ATELIER_IMAGE_LOW_DISK_MB", DEFAULT_IMAGE_STOP_FREE_MB)
    image_threshold_mb = max(0, image_threshold_mb)
    try:
        free = shutil.disk_usage(str(path)).free
    except OSError:
        return {
            "free_mb": 0,
            "low": True,
            "image_low": True,
            "ingest_stop_free_mb": threshold_mb,
            "image_stop_free_mb": image_threshold_mb,
        }
    free_mb = int(free // MIB)
    return {
        "free_mb": free_mb,
        "low": free_mb < threshold_mb,
        "image_low": free_mb < image_threshold_mb,
        "ingest_stop_free_mb": threshold_mb,
        "image_stop_free_mb": image_threshold_mb,
    }


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _normalize_host(host: str) -> str:
    return host.strip().strip("[]").lower().rstrip(".")


def _ip_candidate(host: str):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        return ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(host)))
    except OSError:
        return None


def _is_private_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _resolve_host_ips(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    seen: set[str] = set()
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        raw_ip = str(info[4][0]).split("%", 1)[0]
        if raw_ip in seen:
            continue
        seen.add(raw_ip)
        addresses.append(ipaddress.ip_address(raw_ip))
    return addresses


def _is_private_host(host: str) -> bool:
    host = _normalize_host(host)
    if not host:
        return True
    if host in {"localhost", "metadata.google.internal"}:
        return True
    if host.endswith(".localhost") or host.endswith(".local") or host.endswith(".internal"):
        return True
    ip = _ip_candidate(host)
    if ip is not None:
        return _is_private_ip(ip)
    try:
        resolved = _resolve_host_ips(host)
    except (OSError, ValueError):
        return True
    if not resolved:
        return True
    return any(_is_private_ip(addr) for addr in resolved)


def is_safe_url(url: str | None) -> bool:
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not hostname or _is_private_host(hostname):
        return False
    return True


SEARCH_TERM_MAX_LEN = 200
# FR-24 第1段（x / pixiv / danbooru）および第2段（dmm / dlsite / melonbooks）の検索結果ページ URL ルール。
# 各要素は (site_id, hosts, result_path_patterns, query_param, path_term_patterns)。
# sites.json の search 設定との一致は tests/test_contracts.py で検証する。
SEARCH_URL_RULES: tuple[
    tuple[
        str,
        tuple[str, ...],
        tuple[re.Pattern[str], ...],
        str | None,
        tuple[re.Pattern[str], ...],
    ],
    ...,
] = (
    ("x", ("x.com", "twitter.com"), (re.compile(r"^/search(?:/|$)"),), "q", ()),
    ("pixiv", ("pixiv.net",), (re.compile(r"^/search\.php$"),), "word", ()),
    ("danbooru", ("danbooru.donmai.us",), (re.compile(r"^/posts/?$"),), "tags", ()),
    (
        "dmm",
        ("dmm.co.jp",),
        (re.compile(r"^/search(?:/|$)"), re.compile(r"/-/search(?:/|$)")),
        "searchstr",
        (re.compile(r"(?:^|/-)/search/=/(?:[^/]+/)*searchstr=([^/]+)(?:/|$)"),),
    ),
    (
        "dlsite",
        ("dlsite.com", "www.dlsite.com"),
        (re.compile(r"^/[^/]+/fsr(?:/|$)"),),
        None,
        (re.compile(r"^/[^/]+/fsr/=/(?:[^/]+/)*keyword/([^/]+)(?:/|$)"),),
    ),
    (
        "melonbooks",
        ("melonbooks.co.jp",),
        (re.compile(r"^/search/search\.php$"),),
        "name",
        (),
    ),
)

# FR-23 の author.id 誤抽出を防ぐ予約パス集合（受信側の最終防御）。
# sites.json の authorIdExclude との一致は tests/test_contracts.py で検証する。
RESERVED_AUTHOR_IDS_BY_SOURCE: dict[str, frozenset[str]] = {
    "x": frozenset(
        {
            "home",
            "i",
            "search",
            "explore",
            "notifications",
            "messages",
            "bookmarks",
            "compose",
            "settings",
            "hashtag",
            "login",
            "signup",
            "logout",
            "intent",
            "share",
            "tos",
            "privacy",
            "account",
            "oauth",
            "sessions",
            "status",
            "statuses",
            "lists",
            "communities",
            "who_to_follow",
            "direct_messages",
        }
    ),
}


def _sanitize_item_author(source: str, item: dict[str, Any]) -> None:
    author = item.get("author")
    if not isinstance(author, dict):
        return
    normalized_source = "x" if source.lower() == "twitter" else source.lower()
    reserved = RESERVED_AUTHOR_IDS_BY_SOURCE.get(normalized_source)
    if not reserved:
        return
    author_id = author.get("id")
    if isinstance(author_id, str) and author_id.strip().lower() in reserved:
        author.pop("id", None)
    if not author.get("name") and author.get("id") in (None, ""):
        item.pop("author", None)


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _normalize_search_term(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()[:SEARCH_TERM_MAX_LEN]


def _match_search_rule(
    host: str, path: str
) -> tuple[str | None, tuple[re.Pattern[str], ...]] | None:
    for _site_id, hosts, patterns, param, path_patterns in SEARCH_URL_RULES:
        if not any(_host_matches(host, domain) for domain in hosts):
            continue
        if not any(pattern.search(path) for pattern in patterns):
            continue
        return param, path_patterns
    return None


def _match_path_search_span(
    host: str, path: str, path_patterns: tuple[re.Pattern[str], ...] | None = None
) -> tuple[int, int, str] | None:
    patterns = path_patterns
    if patterns is None:
        matched_patterns: list[re.Pattern[str]] = []
        for _site_id, hosts, _rpp, _param, p_patterns in SEARCH_URL_RULES:
            if any(_host_matches(host, domain) for domain in hosts):
                matched_patterns.extend(p_patterns)
        patterns = tuple(matched_patterns)
    for pattern in patterns:
        m = pattern.search(path)
        if m and m.lastindex and m.lastindex >= 1:
            return m.start(1), m.end(1), m.group(1)
    return None


def _extract_allowed_search_query(host: str, path: str, query: str) -> str:
    if not query:
        return ""
    matched = _match_search_rule(host, path)
    if matched is None:
        return ""
    param, path_patterns = matched
    if _match_path_search_span(host, path, path_patterns) is not None:
        return ""
    if not param:
        return ""
    params = urllib.parse.parse_qs(query, keep_blank_values=False)
    values = params.get(param)
    if not values:
        return ""
    term = _normalize_search_term(values[0])
    if not term:
        return ""
    return urllib.parse.urlencode([(param, term)])


def canonical_url(value: str | None, *, allow_search_query: bool = True) -> str:
    """Strip query/fragment/userinfo and redact user/item identifiers in the path.

    When ``allow_search_query`` is True, keep only the configured search-term
    query parameter (or normalized path-embedded search term) on matching search
    result pages (FR-24 / §10.2 exception). When False, strip all query strings
    and redact path-embedded search terms to ``{search_term}``.
    """
    if not value:
        return ""
    try:
        parsed = urllib.parse.urlparse(str(value))
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    host = parsed.hostname.lower()
    raw_path = parsed.path or "/"
    rule = _match_search_rule(host, raw_path)
    path_span = (
        _match_path_search_span(host, raw_path, rule[1])
        if rule is not None
        else _match_path_search_span(host, raw_path)
    )
    kept_query = (
        _extract_allowed_search_query(host, raw_path, parsed.query)
        if allow_search_query
        else ""
    )
    if path_span is not None:
        start, end, raw_term = path_span
        prefix = re.sub(r"/\d{3,}", "/{id}", raw_path[:start])
        suffix = re.sub(r"/\d{3,}", "/{id}", raw_path[end:])
        if allow_search_query and rule is not None:
            term = _normalize_search_term(urllib.parse.unquote(raw_term))
            middle = urllib.parse.quote(term, safe="") if term else "{search_term}"
        else:
            middle = "{search_term}"
        path = f"{prefix}{middle}{suffix}"
    else:
        path = raw_path
        if _host_matches(host, "x.com") or _host_matches(host, "twitter.com"):
            path = re.sub(r"^/[^/]+/status/\d+", "/{user}/status/{id}", path)
        elif _host_matches(host, "pixiv.net"):
            path = re.sub(r"^/artworks/\d+", "/artworks/{id}", path)
            path = re.sub(r"^/users/\d+", "/users/{id}", path)
        elif _host_matches(host, "danbooru.donmai.us"):
            path = re.sub(r"^/posts/\d+", "/posts/{id}", path)
        path = re.sub(r"/\d{3,}", "/{id}", path)
    netloc = parsed.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[-1]
    return urllib.parse.urlunparse((parsed.scheme, netloc, path, "", kept_query, ""))


def referer_url(value: str | None) -> str:
    """Strip userinfo, query, and fragment while keeping scheme/host/port/path."""
    if not value:
        return ""
    try:
        parsed = urllib.parse.urlparse(str(value))
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    netloc = parsed.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[-1]
    return urllib.parse.urlunparse((parsed.scheme, netloc, parsed.path or "/", "", "", ""))


def _clean_error(value: Any) -> str:
    text = str(value or "")[:500]
    return re.sub(r"https?://\S+", "[url]", text)


def public_event(event: dict[str, Any]) -> dict[str, Any]:
    """Remove local paths, client IP, raw metadata, and URL query strings."""
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    images = event.get("images") if isinstance(event.get("images"), list) else []
    return {
        "id": event.get("id", ""),
        "created_at": event.get("created_at", ""),
        "received_at": event.get("received_at", ""),
        "source": event.get("source", ""),
        "action": event.get("action", ""),
        "site": event.get("site", ""),
        "item": {
            "type": item.get("type", ""),
            "id": item.get("id"),
            "url": canonical_url(str(item.get("url") or ""), allow_search_query=False),
        },
        "images": [
            {
                "url": canonical_url(str(image.get("url") or ""), allow_search_query=False),
                "hash": image.get("hash", ""),
                "content_type": image.get("content_type", ""),
                "width": image.get("width"),
                "height": image.get("height"),
                "order": image.get("order"),
                "download_error": _clean_error(image.get("download_error")),
            }
            for image in images
            if isinstance(image, dict)
        ],
    }


def _looks_like_image(data: bytes, content_type: str) -> bool:
    ctype = (content_type or "").lower()
    if ctype == "image/svg+xml" or ctype not in ALLOWED_IMAGE_TYPES:
        return False
    head = data[:32]
    if ctype == "image/png":
        return head.startswith(b"\x89PNG\r\n\x1a\n")
    if ctype == "image/jpeg":
        return head.startswith(b"\xff\xd8\xff")
    if ctype == "image/gif":
        return head.startswith(b"GIF8")
    if ctype == "image/webp":
        return len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ctype == "image/avif":
        return b"ftypavif" in head or b"ftypavis" in head
    return False


def _sanitize_signature(value: str) -> str:
    """Drop free text and DOM paths from inventory signatures."""
    parts = []
    for part in str(value or "").split("|"):
        part = part.strip()
        if not part or part.startswith(("text=", "class=", "path=", "aria=")):
            continue
        parts.append(part[:120])
    return " | ".join(parts)[:300]


def _safe_create_connection(
    address: tuple[str, int],
    timeout: float | None = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    """Resolve DNS once, verify all IPs are public, and connect directly to a validated IP."""
    host, port = address
    normalized = _normalize_host(str(host))
    if (
        not normalized
        or normalized in {"localhost", "metadata.google.internal"}
        or normalized.endswith(".localhost")
        or normalized.endswith(".local")
        or normalized.endswith(".internal")
    ):
        raise ValueError(f"unsafe host: {host!r}")
    ip = _ip_candidate(normalized)
    if ip is not None:
        if _is_private_ip(ip):
            raise ValueError(f"unsafe ip: {ip}")
        ips = [ip]
    else:
        ips = _resolve_host_ips(normalized)
        if not ips or any(_is_private_ip(addr) for addr in ips):
            raise ValueError(f"unsafe host: {host!r}")
    last_error: OSError | None = None
    for addr in ips:
        try:
            return socket.create_connection((str(addr), port), timeout, source_address)
        except OSError as exc:
            last_error = exc
    if last_error is not None:
        raise last_error
    raise OSError("no address resolved")


class _SafeHTTPConnection(http.client.HTTPConnection):
    _create_connection = staticmethod(_safe_create_connection)


class _SafeHTTPSConnection(http.client.HTTPSConnection):
    _create_connection = staticmethod(_safe_create_connection)


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_SafeHTTPConnection, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_SafeHTTPSConnection, req, context=self._context)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_safe_url(newurl):
            raise urllib.error.HTTPError(newurl, code, "unsafe redirect", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(
    _SafeHTTPHandler(),
    _SafeHTTPSHandler(),
    _SafeRedirectHandler(),
)


def _chmod_if_needed(path: Path, mode: int) -> bool:
    try:
        st = path.stat()
    except OSError:
        return False
    if stat.S_IMODE(st.st_mode) == mode:
        return False
    try:
        os.chmod(path, mode)
    except OSError:
        return False
    return True


def _dir_stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def _scan_dir_bytes(path: Path) -> tuple[int, bool]:
    total = 0
    has_subdirs = False
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            has_subdirs = True
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total, has_subdirs


def _encode_seen_id(event_id: str) -> str:
    if "\n" in event_id or "\r" in event_id or event_id.startswith('"'):
        return json.dumps(event_id, ensure_ascii=False)
    return event_id


def _decode_seen_id(line: str) -> str | None:
    text = line.rstrip("\r\n")
    if not text:
        return None
    if text.startswith('"'):
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            return text
        return value if isinstance(value, str) and value else None
    return text


def _read_harden_marker(data_dir: Path) -> dict[str, Any] | None:
    marker = data_dir / HARDEN_MARKER_FILENAME
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_harden_marker(data_dir: Path, stamp: tuple[int, int, int], has_subdirs: bool) -> None:
    marker = data_dir / HARDEN_MARKER_FILENAME
    payload = json.dumps(
        {
            "images_mtime_ns": stamp[0],
            "images_ctime_ns": stamp[1],
            "images_size": stamp[2],
            "has_subdirs": has_subdirs,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=data_dir, prefix=".permissions-", delete=False
        ) as tmp:
            temp_path = Path(tmp.name)
            tmp.write(payload)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, marker)
    except OSError:
        pass
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _marker_matches(marker: dict[str, Any] | None, stamp: tuple[int, int, int] | None) -> bool:
    if marker is None or stamp is None:
        return False
    return (
        marker.get("images_mtime_ns") == stamp[0]
        and marker.get("images_ctime_ns") == stamp[1]
        and marker.get("images_size") == stamp[2]
        and marker.get("has_subdirs") is False
    )


def _append_jsonl(path: Path, record: dict[str, Any], lock: threading.Lock) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with lock:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def _decode_jsonl_record(line: str) -> dict[str, Any] | None:
    try:
        value = json.loads(line.strip())
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _read_last_jsonl(path: Path, limit: int) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as fh:
        lines = fh.readlines()[-limit:]
    return [record for line in lines if (record := _decode_jsonl_record(line)) is not None]


def _event_datetime(value: Any) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]+)?)?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        raise ValueError("expected an ISO 8601 timestamp with timezone")
    return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)


def _event_bound(query: dict[str, list[str]], name: str) -> datetime | None:
    if name not in query:
        return None
    try:
        value = _event_datetime(query[name][0])
        if value.utcoffset() == timezone.utc.utcoffset(None):
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be an ISO 8601 UTC timestamp")


def _guess_extension(content_type: str, url: str) -> str:
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
        "image/gif": ".gif",
        "image/avif": ".avif",
    }
    if content_type in mapping:
        return mapping[content_type]
    suffix = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if suffix in IMAGE_SUFFIXES:
        return ".jpg" if suffix == ".jpeg" else suffix
    return mimetypes.guess_extension(content_type) or ".img"


class Collector:
    def __init__(
        self,
        data_dir: Path,
        token: str,
        download: bool = True,
        download_all: bool = False,
        token_path: Path | None = None,
        *,
        max_data_bytes: int | None = None,
        max_images_bytes: int | None = None,
        image_stop_free_mb: int | None = None,
        ingest_stop_free_mb: int | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.events_path = data_dir / "events.jsonl"
        self.seen_ids_path = data_dir / SEEN_IDS_FILENAME
        self.inventory_path = data_dir / "inventory.jsonl"
        self.images_dir = data_dir / "images"
        self.token = token
        self.token_path = token_path or (data_dir / "token")
        self.download = download
        self.download_all = download_all
        self.max_data_bytes = (
            max(0, max_data_bytes)
            if max_data_bytes is not None
            else _env_int("ATELIER_MAX_DATA_BYTES", DEFAULT_MAX_DATA_BYTES)
        )
        self.max_images_bytes = (
            max(0, max_images_bytes)
            if max_images_bytes is not None
            else _env_int("ATELIER_MAX_IMAGES_BYTES", DEFAULT_MAX_IMAGES_BYTES)
        )
        self.image_stop_free_mb = (
            max(0, image_stop_free_mb)
            if image_stop_free_mb is not None
            else _env_int("ATELIER_IMAGE_LOW_DISK_MB", DEFAULT_IMAGE_STOP_FREE_MB)
        )
        self.ingest_stop_free_mb = (
            max(0, ingest_stop_free_mb)
            if ingest_stop_free_mb is not None
            else _env_int("ATELIER_LOW_DISK_MB", DEFAULT_INGEST_STOP_FREE_MB)
        )
        self.lock = threading.Lock()
        self.seen_lock = threading.Lock()
        self._storage_lock = threading.Lock()
        self._seen_set: set[str] = set()
        self._event_index: list[tuple[int, int, bool, datetime | None]] = []
        self._non_blank_count = 0
        self._valid_count = 0
        self._events_synced = False
        self._events_ino: int | None = None
        self._events_size = 0
        self._events_mtime_ns = 0
        self._events_ends_newline = True
        self._images_bytes = 0
        self._images_dir_stamp: tuple[int, int, int] | None = None
        self._images_has_subdirs = False
        self._last_ingest_stop: str | None = None
        self._last_image_stop: str | None = None
        self.started_at = time.time()
        self._load_seen_ids()
        self.gaps = GapStore(data_dir)
        self._maintain_gaps()

    def _maintain_gaps(self) -> None:
        try:
            self.gaps.maintain()
        except OSError:
            print("[collector] gaps storage unavailable")

    def maintain_gaps_hourly(self, stop: threading.Event) -> None:
        while not stop.wait(3600):
            self._maintain_gaps()

    def _disk_status(self) -> dict[str, Any]:
        return disk_status(
            self.data_dir,
            threshold_mb=self.ingest_stop_free_mb,
            image_threshold_mb=self.image_stop_free_mb,
        )

    def _current_images_bytes(self, *, force_refresh: bool = False) -> int:
        with self._storage_lock:
            stamp = _dir_stamp(self.images_dir)
            if stamp is None:
                self._images_bytes = 0
                self._images_dir_stamp = None
                self._images_has_subdirs = False
                return 0
            need_scan = (
                force_refresh
                or self._images_dir_stamp != stamp
                or self._images_has_subdirs
                or (self.max_images_bytes > 0 and self._images_bytes >= self.max_images_bytes)
            )
            if need_scan:
                total, has_subdirs = _scan_dir_bytes(self.images_dir)
                self._images_bytes = total
                self._images_dir_stamp = _dir_stamp(self.images_dir)
                self._images_has_subdirs = has_subdirs
            return self._images_bytes

    def _current_data_bytes(self, *, force_refresh: bool = False) -> int:
        total = 0
        try:
            with os.scandir(self.data_dir) as entries:
                for entry in entries:
                    try:
                        if entry.name == "images" and entry.is_dir(follow_symlinks=False):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            total += _scan_dir_bytes(Path(entry.path))[0]
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            pass
        return total + self._current_images_bytes(force_refresh=force_refresh)

    def _log_ingest_transition(self, stop: tuple[str, str] | None) -> None:
        code = stop[0] if stop is not None else None
        if code == self._last_ingest_stop:
            return
        if stop is not None:
            print(f"[collector] WARNING: ingest stopped ({stop[0]}: {stop[1]})")
        else:
            print("[collector] INFO: ingest resumed (storage capacity recovered)")
        self._last_ingest_stop = code

    def _log_image_transition(self, code: str | None) -> None:
        if code == self._last_image_stop:
            return
        if code is not None:
            print(f"[collector] WARNING: image saving stopped ({code})")
        else:
            print("[collector] INFO: image saving resumed (storage capacity recovered)")
        self._last_image_stop = code

    def _ingest_stop_reason(self, extra_bytes: int = 0) -> tuple[str, str] | None:
        disk = self._disk_status()
        if disk["low"]:
            return (
                "low_disk_space",
                f"free disk space below {self.ingest_stop_free_mb} MiB",
            )
        if self.max_data_bytes > 0:
            data_bytes = self._current_data_bytes()
            over = (
                data_bytes >= self.max_data_bytes
                if extra_bytes == 0
                else data_bytes + extra_bytes > self.max_data_bytes
            )
            if over:
                data_bytes = self._current_data_bytes(force_refresh=True)
                over = (
                    data_bytes >= self.max_data_bytes
                    if extra_bytes == 0
                    else data_bytes + extra_bytes > self.max_data_bytes
                )
            if over:
                return (
                    "data_limit_exceeded",
                    f"collector data size limit reached ({self.max_data_bytes} bytes)",
                )
        return None

    def _check_ingest_capacity(self, extra_bytes: int = 0) -> None:
        stop = self._ingest_stop_reason(extra_bytes=extra_bytes)
        self._log_ingest_transition(stop)
        if stop is not None:
            raise StorageLimitError(stop[0], stop[1])

    def _image_stop_reason(self, extra_bytes: int = 0) -> str | None:
        disk = self._disk_status()
        if disk["image_low"]:
            self._log_image_transition("low_disk_space")
            return "low_disk_space"
        if self.max_images_bytes > 0:
            images_bytes = self._current_images_bytes()
            over = (
                images_bytes >= self.max_images_bytes
                if extra_bytes == 0
                else images_bytes + extra_bytes > self.max_images_bytes
            )
            if over:
                images_bytes = self._current_images_bytes(force_refresh=True)
                over = (
                    images_bytes >= self.max_images_bytes
                    if extra_bytes == 0
                    else images_bytes + extra_bytes > self.max_images_bytes
                )
            if over:
                self._log_image_transition("image_storage_limit")
                return "image_storage_limit"
        if extra_bytes > 0 and self.max_data_bytes > 0:
            data_bytes = self._current_data_bytes()
            if data_bytes + extra_bytes > self.max_data_bytes:
                data_bytes = self._current_data_bytes(force_refresh=True)
                if data_bytes + extra_bytes > self.max_data_bytes:
                    self._log_image_transition("image_storage_limit")
                    return "image_storage_limit"
        if extra_bytes == 0:
            self._log_image_transition(None)
        return None

    def storage_status(self) -> dict[str, Any]:
        disk = self._disk_status()
        images_bytes = self._current_images_bytes()
        data_bytes = self._current_data_bytes()
        data_limit_reached = self.max_data_bytes > 0 and data_bytes >= self.max_data_bytes
        images_limit_reached = self.max_images_bytes > 0 and images_bytes >= self.max_images_bytes
        return {
            "event_retention_days": EVENT_RETENTION_DAYS,
            "data_bytes": data_bytes,
            "max_data_bytes": self.max_data_bytes,
            "data_limit_reached": data_limit_reached,
            "images_bytes": images_bytes,
            "max_images_bytes": self.max_images_bytes,
            "images_limit_reached": images_limit_reached,
            "image_save_stopped": bool(disk["image_low"] or images_limit_reached),
            "ingest_stopped": bool(disk["low"] or data_limit_reached),
        }

    def _write_seen_ids_atomic(self, ids: list[str]) -> None:
        self.seen_ids_path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(_encode_seen_id(event_id) + "\n" for event_id in ids).encode("utf-8")
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=self.seen_ids_path.parent, prefix=".seen_ids-", delete=False
            ) as tmp:
                temp_path = Path(tmp.name)
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, self.seen_ids_path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def _append_seen_ids(self, ids: list[str]) -> None:
        if not ids:
            return
        self.seen_ids_path.parent.mkdir(parents=True, exist_ok=True)
        payload = "".join(_encode_seen_id(event_id) + "\n" for event_id in ids)
        with self.seen_lock:
            with self.seen_ids_path.open("a", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _chmod_if_needed(self.seen_ids_path, 0o600)

    def _recover_tail_seen_ids(self) -> None:
        if not self.events_path.exists():
            return
        try:
            with self.events_path.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                start = max(0, size - SEEN_TAIL_RECOVERY_BYTES)
                fh.seek(start)
                if start > 0:
                    fh.readline()
                data = fh.read().decode("utf-8", "ignore")
        except OSError:
            return
        missing: list[str] = []
        with self.seen_lock:
            for line in data.splitlines():
                record = _decode_jsonl_record(line)
                if record is None:
                    continue
                event_id = record.get("id")
                if isinstance(event_id, str) and event_id and event_id not in self._seen_set:
                    self._seen_set.add(event_id)
                    missing.append(event_id)
        if missing:
            try:
                self._append_seen_ids(missing)
            except OSError:
                pass

    def _load_seen_ids(self) -> None:
        if self.seen_ids_path.exists():
            try:
                with self.seen_ids_path.open("r", encoding="utf-8") as fh:
                    loaded = {
                        event_id
                        for line in fh
                        if (event_id := _decode_seen_id(line)) is not None
                    }
                with self.seen_lock:
                    self._seen_set.update(loaded)
            except OSError:
                pass
            self._recover_tail_seen_ids()
            return

        if not self.events_path.exists():
            return

        # 後方互換: seen_ids.txt 未作成の既存 events.jsonl から全件 ID を移行・復元する。
        # 同じ 1 パスでイベント索引も同時に構築する。
        backfilled: list[str] = []
        with self.lock:
            self._sync_events_index_locked(collect_ids=backfilled)
        if backfilled:
            unique_ids: list[str] = []
            with self.seen_lock:
                for event_id in backfilled:
                    if event_id not in self._seen_set:
                        self._seen_set.add(event_id)
                        unique_ids.append(event_id)
            try:
                self._write_seen_ids_atomic(unique_ids)
            except OSError:
                pass

    def _remember(self, event_id: str | None) -> None:
        if not event_id:
            return
        with self.seen_lock:
            self._seen_set.add(event_id)

    def _claim(self, event_id: str) -> bool:
        """IDを処理前に予約する。既に予約済みなら False。"""
        if not event_id:
            return True
        with self.seen_lock:
            if event_id in self._seen_set:
                return False
            self._seen_set.add(event_id)
            return True

    def _forget(self, event_id: str) -> None:
        """処理に失敗したIDを解放し、再送を受け付けられるようにする。"""
        with self.seen_lock:
            self._seen_set.discard(event_id)

    def _reset_events_index_locked(self) -> None:
        self._event_index = []
        self._non_blank_count = 0
        self._valid_count = 0
        self._events_ino = None
        self._events_size = 0
        self._events_mtime_ns = 0
        self._events_ends_newline = True
        self._events_synced = True

    def _index_lines_locked(
        self,
        fh,
        start_offset: int,
        collect_ids: list[str] | None = None,
    ) -> None:
        pos = start_offset
        last_byte_nl = self._events_ends_newline if start_offset > 0 else True
        while True:
            raw = fh.readline()
            if not raw:
                break
            length = len(raw)
            last_byte_nl = raw.endswith(b"\n")
            stripped = raw.strip()
            if not stripped:
                self._event_index.append((pos, length, False, None))
            else:
                self._non_blank_count += 1
                record = _decode_jsonl_record(raw.decode("utf-8", "replace"))
                if record is None:
                    self._event_index.append((pos, length, False, None))
                else:
                    self._valid_count += 1
                    try:
                        created_at = _event_datetime(record.get("created_at"))
                    except ValueError:
                        created_at = None
                    self._event_index.append((pos, length, True, created_at))
                    if collect_ids is not None:
                        event_id = record.get("id")
                        if isinstance(event_id, str) and event_id:
                            collect_ids.append(event_id)
            pos += length
        self._events_ends_newline = last_byte_nl

    def _sync_events_index_locked(self, collect_ids: list[str] | None = None) -> None:
        try:
            st = self.events_path.stat()
        except FileNotFoundError:
            self._reset_events_index_locked()
            return
        if (
            self._events_synced
            and collect_ids is None
            and self._events_ino == st.st_ino
            and self._events_size == st.st_size
            and self._events_mtime_ns == st.st_mtime_ns
        ):
            return

        incremental = (
            self._events_synced
            and collect_ids is None
            and self._events_ino == st.st_ino
            and st.st_size > self._events_size
            and self._events_ends_newline
        )
        start = self._events_size if incremental else 0
        if not incremental:
            self._event_index = []
            self._non_blank_count = 0
            self._valid_count = 0
            self._events_ends_newline = True

        with self.events_path.open("rb") as fh:
            if start > 0:
                fh.seek(start)
            self._index_lines_locked(fh, start, collect_ids=collect_ids)
            final_st = os.fstat(fh.fileno())
        self._events_ino = final_st.st_ino
        self._events_size = final_st.st_size
        self._events_mtime_ns = final_st.st_mtime_ns
        self._events_synced = True

    def _append_event_record(self, event: dict[str, Any], line_bytes: bytes) -> None:
        self.events_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            created_at = _event_datetime(event.get("created_at"))
        except ValueError:
            created_at = None
        with self.lock:
            can_update_index = False
            if self._events_synced:
                try:
                    pre_st = self.events_path.stat()
                    can_update_index = (
                        self._events_ino == pre_st.st_ino
                        and self._events_size == pre_st.st_size
                        and self._events_mtime_ns == pre_st.st_mtime_ns
                        and self._events_ends_newline
                    )
                except FileNotFoundError:
                    can_update_index = self._events_size == 0

            with self.events_path.open("ab") as fh:
                offset = fh.tell()
                fh.write(line_bytes)
                fh.flush()
                os.fsync(fh.fileno())
                post_st = os.fstat(fh.fileno())
            _chmod_if_needed(self.events_path, 0o600)

            if can_update_index:
                self._event_index.append((offset, len(line_bytes), True, created_at))
                self._non_blank_count += 1
                self._valid_count += 1
                self._events_ino = post_st.st_ino
                self._events_size = post_st.st_size
                self._events_mtime_ns = post_st.st_mtime_ns
                self._events_ends_newline = True
            else:
                self._events_synced = False

    def handle_event(self, payload: dict[str, Any], remote: str) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("event must be an object")

        action = str(payload.get("action") or "")
        if action not in ACTIONS:
            raise ValueError(f"unsupported action: {action!r}")

        event = self._normalize(payload)
        item = event["item"]
        item.pop("title", None)
        item.pop("alt", None)
        item_url = str(item.get("url") or "")
        if not is_safe_url(item_url):
            raise ValueError("item.url must be a public http(s) URL")

        images = event.get("images") or []
        for index, image in enumerate(images):
            image.setdefault("order", index)
            image.pop("alt", None)
            image.pop("title", None)
            image.pop("path", None)
            image.pop("referer", None)
            if not is_safe_url(str(image.get("url") or "")):
                raise ValueError("image url must be a public http(s) URL")

        if not isinstance(event.get("id"), str) or not event["id"].strip():
            event["id"] = secrets.token_hex(16)
        if not self._claim(event["id"]):
            return {"id": event["id"], "duplicate": True}

        try:
            self._check_ingest_capacity(extra_bytes=0)

            event.setdefault("created_at", now_iso())
            event.setdefault("source", "other")
            event.setdefault(
                "site", urllib.parse.urlparse(item_url).hostname or ""
            )
            _sanitize_item_author(str(event.get("source") or ""), item)
            event["received_at"] = now_iso()
            # Do not persist client IP, raw metadata, or URL query strings.
            event.pop("remote", None)
            route = event.get("route")
            metadata = event.pop("metadata", None)
            via = metadata.get("via") if isinstance(metadata, dict) else None
            if isinstance(route, str) and route in OBSERVATION_ROUTES:
                event["observation_route"] = route
            elif isinstance(via, str) and via in OBSERVATION_ROUTES:
                event["observation_route"] = via
            if "search_term" in event:
                raw_term = event.pop("search_term")
                if isinstance(raw_term, str):
                    normalized_term = _normalize_search_term(raw_term)
                    if normalized_term:
                        event["search_term"] = normalized_term
            item["url"] = canonical_url(item_url, allow_search_query=True)

            referer = referer_url(item_url)

            for image in images:
                original_url = str(image["url"])
                image["url"] = canonical_url(original_url, allow_search_query=False)
                image.pop("hash", None)
                de = image.get("download_error")
                if isinstance(de, str):
                    image["download_error"] = _clean_error(de)
                inline = image.get("data")
                for key in IMAGE_DATA_KEYS:
                    image.pop(key, None)
                if inline is not None:
                    stop_reason = self._image_stop_reason(extra_bytes=0)
                    if stop_reason is not None:
                        image["download_error"] = stop_reason
                    else:
                        self._save_inline_image(image, inline)
                elif not image.get("download_error") and self.download and (
                    self.download_all or action in DOWNLOAD_ACTIONS
                ):
                    stop_reason = self._image_stop_reason(extra_bytes=0)
                    if stop_reason is not None:
                        image["download_error"] = stop_reason
                    else:
                        try:
                            data, content_type = self._fetch_image(original_url, referer)
                            if not _looks_like_image(data, content_type):
                                raise ValueError("not a supported raster image")
                            self._save_image(image, data, content_type)
                        except _ImageStorageLimitError as exc:
                            image["download_error"] = exc.code
                        except Exception as exc:  # download failure is not fatal
                            image["download_error"] = _clean_error(exc)

            line_bytes = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            self._check_ingest_capacity(extra_bytes=len(line_bytes))
            self._append_event_record(event, line_bytes)
        except Exception:
            self._forget(event["id"])
            raise
        try:
            self._append_seen_ids([event["id"]])
        except OSError:
            print("[collector] WARNING: failed to persist seen_ids entry")
        return event

    def _save_inline_image(self, image: dict[str, Any], encoded: Any) -> None:
        content_type = image.get("content_type")
        try:
            if not isinstance(encoded, str) or len(encoded) > 900_000:
                raise ValueError("invalid image data size")
            data = base64.b64decode(encoded, validate=True)
            if len(data) > MAX_INLINE_IMAGE or not isinstance(content_type, str):
                raise ValueError("invalid image size or type")
            if not _looks_like_image(data, content_type):
                raise ValueError("not a supported raster image")
        except (ValueError, binascii.Error):
            image["download_error"] = "invalid_image_data"
            return

        try:
            self._save_image(image, data, content_type.lower())
        except _ImageStorageLimitError as exc:
            image["download_error"] = exc.code
        except OSError:
            image["download_error"] = "image_write_failed"
        else:
            image.pop("download_error", None)

    def _save_image(self, image: dict[str, Any], data: bytes, content_type: str) -> None:
        digest = hashlib.sha256(data).hexdigest()
        extension = _guess_extension(content_type, str(image["url"]))
        path = self.images_dir / f"{digest}{extension}"
        if not path.exists():
            stop_reason = self._image_stop_reason(extra_bytes=len(data))
            if stop_reason is not None:
                raise _ImageStorageLimitError(stop_reason)
            self.images_dir.mkdir(parents=True, exist_ok=True)
            pre_stamp = _dir_stamp(self.images_dir)
            marker = _read_harden_marker(self.data_dir)
            marker_was_clean = _marker_matches(marker, pre_stamp)
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=self.images_dir, delete=False) as output:
                    temporary = Path(output.name)
                    output.write(data)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(temporary, 0o600)
                temporary.replace(path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            post_stamp = _dir_stamp(self.images_dir)
            with self._storage_lock:
                if pre_stamp is not None and self._images_dir_stamp == pre_stamp:
                    self._images_bytes += len(data)
                    self._images_dir_stamp = post_stamp
                else:
                    self._images_dir_stamp = None
            if marker_was_clean and post_stamp is not None:
                _write_harden_marker(self.data_dir, post_stamp, has_subdirs=False)
        image["hash"] = digest
        image["content_type"] = content_type

    def handle_inventory(self, payload: dict[str, Any], remote: str) -> dict[str, Any]:
        """設計用の操作要素の棚卸し。本文は受け取らない。"""
        if not isinstance(payload, dict):
            raise ValueError("inventory must be an object")

        controls = payload.get("controls") or []
        if not isinstance(controls, list):
            raise ValueError("controls must be an array")

        cleaned = []
        for item in controls[:200]:
            if not isinstance(item, dict):
                continue
            signature = _sanitize_signature(str(item.get("signature") or ""))
            if not signature:
                continue
            try:
                count = int(item.get("count") or 0)
            except (TypeError, ValueError):
                count = 0
            cleaned.append({"signature": signature, "count": max(0, count)})

        try:
            total = int(payload.get("total") or 0)
        except (TypeError, ValueError):
            total = 0

        selectors = []
        raw_selectors = payload.get("selectors")
        if isinstance(raw_selectors, list):
            for item in raw_selectors[:100]:
                if not isinstance(item, dict):
                    continue
                selector = str(item.get("selector") or "").strip()[:300]
                if not selector:
                    continue
                try:
                    count = int(item.get("count") or 0)
                except (TypeError, ValueError):
                    count = 0
                selectors.append(
                    {
                        "action": str(item.get("action") or "")[:40],
                        "selector": selector,
                        "count": max(0, count),
                    }
                )

        record = {
            "ts": now_iso(),
            "url": canonical_url(str(payload.get("url") or ""), allow_search_query=False),
            "site": str(payload.get("site") or "")[:200],
            "source": str(payload.get("source") or "other")[:40],
            "total": total,
            "controls": cleaned,
            "item_page": bool(payload.get("itemPage")),
            "selectors": selectors,
            "build_hash": str(payload.get("buildHash") or "")[:40],
        }
        line_size = len((json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        self._check_ingest_capacity(extra_bytes=line_size)
        _append_jsonl(self.inventory_path, record, self.lock)
        return record

    def _normalize(self, payload: dict[str, Any]) -> dict[str, Any]:
        """v2（item単位）を受け取る。旧形式（画像1枚）は持ち上げる。"""
        if isinstance(payload.get("item"), dict):
            EVENT_KEYS = (
                "schema",
                "action",
                "source",
                "site",
                "id",
                "created_at",
                "route",
                "status",
                "sampling",
                "collector",
                "dwell_seconds",
                "surface",
                "removed",
                "search_term",
                "comment",
            )
            event = {}
            for key in EVENT_KEYS:
                if key in payload:
                    event[key] = payload.get(key)
            if "schema" not in event:
                event["schema"] = payload.get("schema", 2)
            event["item"] = dict(payload.get("item") or {})
            event["images"] = [dict(image) for image in (payload.get("images") or [])]
            event["metadata"] = dict(payload.get("metadata") or {})
            return event

        image_url = payload.get("image_url")
        page_url = payload.get("page_url")
        if not image_url and not page_url:
            raise ValueError("item is required")

        url = str(page_url or image_url)
        event: dict[str, Any] = {
            "schema": 2,
            "action": payload.get("action"),
            "source": payload.get("source") or "other",
            "site": payload.get("site") or "",
            "item": {"type": "image", "id": None, "url": url, "title": ""},
            "images": ([{"url": str(image_url)}] if image_url else []),
            "metadata": {**dict(payload.get("metadata") or {}), "legacy": True},
        }
        for key in ("id", "created_at"):
            if payload.get(key):
                event[key] = payload[key]
        for key in ("route", "status", "sampling", "collector", "dwell_seconds",
                    "surface", "removed", "search_term", "comment"):
            if key in payload:
                event[key] = payload.get(key)
        return event

    def _fetch_image(self, url: str, referer: str) -> tuple[bytes, str]:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    f"Chrome/131 Safari/537.36 AtelierCapture/{VERSION}"
                ),
                "Referer": referer_url(referer),
                "Accept": "image/avif,image/webp,image/png,image/jpeg,image/*;q=0.8",
            },
        )
        with _OPENER.open(request, timeout=30) as response:
            content_type = (response.headers.get_content_type() or "").lower()
            data = response.read(MAX_IMAGE + 1)
        if len(data) > MAX_IMAGE:
            raise ValueError("image too large")
        if content_type not in ALLOWED_IMAGE_TYPES:
            raise ValueError(f"not a supported raster image: {content_type or 'unknown'}")
        if not _looks_like_image(data, content_type):
            raise ValueError("image content does not match its type")
        return data, content_type

    def _read_indexed_spans(self, spans: list[tuple[int, int]]) -> list[dict[str, Any]]:
        if not spans or not self.events_path.exists():
            return []
        results: list[dict[str, Any]] = []
        with self.events_path.open("rb") as fh:
            for pos, length in spans:
                fh.seek(pos)
                raw = fh.read(length)
                record = _decode_jsonl_record(raw.decode("utf-8", "replace"))
                if record is not None:
                    results.append(record)
        return results

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self.lock:
            self._sync_events_index_locked()
            spans = [
                (pos, length)
                for pos, length, is_valid, _ in self._event_index[-limit:]
                if is_valid
            ]
        return self._read_indexed_spans(spans)

    def events_page(
        self, limit: int, offset: int, since: datetime | None, until: datetime | None
    ) -> tuple[list[dict[str, Any]], int]:
        ranged = since is not None or until is not None
        limit = max(1, min(limit, 10_000 if ranged else 500))
        with self.lock:
            self._sync_events_index_locked()
            if not self._event_index:
                return [], 0
            if ranged:
                matched = [
                    (pos, length)
                    for pos, length, is_valid, created_at in self._event_index
                    if is_valid
                    and created_at is not None
                    and (since is None or since <= created_at)
                    and (until is None or created_at < until)
                ]
                total = len(matched)
                end = max(0, total - offset)
                selected = matched[max(0, end - limit):end]
            else:
                # Without a range, retain the original tail slice even if a line is invalid.
                total = self._valid_count
                end = max(0, len(self._event_index) - offset)
                page_entries = self._event_index[max(0, end - limit):end]
                selected = [
                    (pos, length)
                    for pos, length, is_valid, _ in page_entries
                    if is_valid
                ]
        return self._read_indexed_spans(selected), total

    def events_count(self) -> int:
        with self.lock:
            self._sync_events_index_locked()
            return self._non_blank_count

    def diagnostics(self) -> dict[str, Any]:
        return {
            "ok": True,
            "version": VERSION,
            "uptime_sec": int(time.time() - self.started_at),
            "events_count": self.events_count(),
            "disk": self._disk_status(),
            "storage": self.storage_status(),
            "recent": [public_event(event) for event in self.recent(10)],
            **self.gaps.diagnostics(),
        }


class Handler(BaseHTTPRequestHandler):
    server_version = f"AtelierCollector/{VERSION}"

    @property
    def collector(self) -> Collector:
        return self.server.collector  # type: ignore[attr-defined]

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        if EXTENSION_ORIGIN.fullmatch(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header(
                "Access-Control-Allow-Headers", "Content-Type, X-Atelier-Token"
            )
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        token = self.headers.get("X-Atelier-Token", "")
        return bool(token) and secrets.compare_digest(
            token.encode("utf-8"), self.collector.token.encode("utf-8"),
        )

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors()
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/health":
            self._json(HTTPStatus.OK, {"ok": True, "version": VERSION})
            return
        if parsed.path == "/api/events":
            if not self._authorized():
                self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "invalid token"})
                return
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            try:
                limit = int(query.get("limit", ["50"])[0])
                offset = int(query.get("offset", ["0"])[0])
                if offset < 0:
                    raise ValueError("offset must be non-negative")
                since = _event_bound(query, "since")
                until = _event_bound(query, "until")
                if since is not None and until is not None and since > until:
                    raise ValueError("since must be at or before until")
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            events, total = self.collector.events_page(limit, offset, since, until)
            self._json(HTTPStatus.OK, {"ok": True, "events": events, "total": total})
            return
        if parsed.path == "/api/diagnostics":
            if not self._authorized():
                self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "invalid token"})
                return
            try:
                diagnostics = self.collector.diagnostics()
            except OSError:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": "storage_unavailable"})
                return
            self._json(HTTPStatus.OK, diagnostics)
            return
        self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/gaps":
            self._post_gap()
            return
        if parsed.path not in ("/api/collect", "/api/inventory"):
            self._json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if not self._authorized():
            self._json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "invalid token"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid body size"})
            return

        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": "invalid JSON"})
            return

        if parsed.path == "/api/inventory":
            try:
                record = self.collector.handle_inventory(payload, self.client_address[0])
            except ValueError as exc:
                self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                return
            except StorageLimitError as exc:
                self._json(
                    HTTPStatus.INSUFFICIENT_STORAGE,
                    {"ok": False, "error": exc.code, "reason": exc.reason},
                )
                return
            except Exception as exc:
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
                return
            self._json(HTTPStatus.CREATED, {"ok": True, "inventory": record})
            return

        try:
            event = self.collector.handle_event(payload, self.client_address[0])
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
            return
        except StorageLimitError as exc:
            self._json(
                HTTPStatus.INSUFFICIENT_STORAGE,
                {"ok": False, "error": exc.code, "reason": exc.reason},
            )
            return
        except Exception as exc:
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": str(exc)})
            return

        self._json(HTTPStatus.CREATED, {"ok": True, "event": event})

    def _gap_error(self, status: HTTPStatus, code: str) -> None:
        self._json(status, {"ok": False, "error": code})

    def _post_gap(self) -> None:
        if not self._authorized():
            self._gap_error(HTTPStatus.UNAUTHORIZED, "unauthorized")
            return
        if self.headers.get_content_type() != "application/json":
            self._gap_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_media_type")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > MAX_GAP_BODY:
            self._gap_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large")
            return
        if length <= 0:
            self._gap_error(HTTPStatus.BAD_REQUEST, "invalid_json")
            return
        raw = self.rfile.read(length)
        try:
            if len(raw) != length:
                raise ValueError("incomplete JSON")
            record = decode_json(raw)
        except (ValueError, RecursionError):
            self._gap_error(HTTPStatus.BAD_REQUEST, "invalid_json")
            return
        if not valid_submission(record):
            self._gap_error(HTTPStatus.BAD_REQUEST, "invalid_record")
            return
        try:
            duplicate = self.collector.gaps.put(record)
        except OSError:
            self._gap_error(HTTPStatus.SERVICE_UNAVAILABLE, "storage_unavailable")
            return
        if duplicate is None:
            self._gap_error(HTTPStatus.CONFLICT, "id_conflict")
            return
        status = HTTPStatus.OK if duplicate else HTTPStatus.CREATED
        self._json(status, {"ok": True, "id": record["id"], "duplicate": duplicate})

    def log_message(self, fmt: str, *args: Any) -> None:
        message = fmt % args
        message = message.split("?", 1)[0]
        print(f"[collector] {message}")


def load_or_create_token(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            return token
    token = secrets.token_urlsafe(24)
    path.write_text(token + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


def _harden_permissions(data_dir: Path, token_path: Path, *, force: bool = False) -> None:
    targets = [
        (data_dir, 0o700),
        (data_dir / "images", 0o700),
        (token_path, 0o600),
        (data_dir / "events.jsonl", 0o600),
        (data_dir / SEEN_IDS_FILENAME, 0o600),
        (data_dir / HARDEN_MARKER_FILENAME, 0o600),
        (data_dir / "inventory.jsonl", 0o600),
        (data_dir / "gaps", 0o700),
        (data_dir / "gaps" / "records.jsonl", 0o600),
    ]
    for path, mode in targets:
        _chmod_if_needed(path, mode)

    images_dir = data_dir / "images"
    stamp = _dir_stamp(images_dir)
    if stamp is None:
        return
    if not force:
        marker = _read_harden_marker(data_dir)
        if _marker_matches(marker, stamp):
            return

    has_subdirs = False
    for root, dirs, files in os.walk(images_dir):
        if dirs:
            has_subdirs = True
        for name in dirs:
            _chmod_if_needed(Path(root) / name, 0o700)
        for name in files:
            _chmod_if_needed(Path(root) / name, 0o600)
    final_stamp = _dir_stamp(images_dir)
    if final_stamp is not None:
        _write_harden_marker(data_dir, final_stamp, has_subdirs=has_subdirs)


def main() -> None:
    os.umask(0o077)
    default_data = Path.home() / ".local" / "share" / "collector-noah"
    parser = argparse.ArgumentParser(description="Collector Noah local collector")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default=str(default_data))
    parser.add_argument("--token-file", default="")
    download_mode = parser.add_mutually_exclusive_group()
    download_mode.add_argument("--no-download", action="store_true", help="取得元へ画像を要求しない（既定）")
    download_mode.add_argument("--download", action="store_true", help="従来どおり保存・いいね等の画像を取得元へ要求する")
    download_mode.add_argument("--download-all", action="store_true", help="click/open も含めて取得元へ画像を要求する")
    parser.add_argument("--harden-permissions", action="store_true", help="起動時に images/ 配下の権限を強制再検査する")
    parser.add_argument("--show-token", action="store_true", help="後方互換。値は表示しない")
    args = parser.parse_args()

    if args.host.strip("[]").lower() not in LOOPBACK_HOSTS:
        parser.error("--host must be a loopback address (127.0.0.1, localhost, or ::1)")

    data_dir = Path(args.data_dir).expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    token_path = Path(args.token_file).expanduser() if args.token_file else data_dir / "token"
    token = load_or_create_token(token_path)
    _harden_permissions(data_dir, token_path, force=args.harden_permissions)
    collector = Collector(
        data_dir,
        token,
        download=args.download or args.download_all,
        download_all=args.download_all,
        token_path=token_path,
    )

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.collector = collector  # type: ignore[attr-defined]

    policy = "none" if not collector.download else ("all" if collector.download_all else "strong")
    print(f"Atelier collector {VERSION}")
    print(f"  endpoint: http://{args.host}:{args.port}")
    print(f"  collect:  POST /api/collect")
    print(f"  events:   {collector.events_path}")
    print(f"  images:   {collector.images_dir} (download={policy})")
    print("  token:    設定済み（値とパスは表示しません）")
    if args.download_all:
        print("  警告: --download-all はクリック／別タブの画像も保存します")
    print("  extension options に endpoint と token を入れてください")
    print("  Ctrl+C で停止")
    stop_maintenance = threading.Event()
    maintenance = threading.Thread(
        target=collector.maintain_gaps_hourly, args=(stop_maintenance,), daemon=True,
    )
    maintenance.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_maintenance.set()
        maintenance.join()
        server.server_close()


if __name__ == "__main__":
    main()
