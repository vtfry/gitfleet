"""Integration tests for HTTP retry logic against a local ThreadingHTTPServer."""

from __future__ import annotations

import json
import threading
import unittest
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

from gitfleet.models import HostConfig
from gitfleet.providers._http import (
    fetch_json_object,
    fetch_json_page,
    parse_retry_after,
)
from gitfleet.providers.base import ProviderError
from gitfleet.providers.github import GitHubProvider


class _MockApiState:
    """Thread-safe scripted responses for the local test HTTP server."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[str] = []
        self.scripted: list[dict[str, Any]] = []

    def enqueue(
        self,
        *,
        status: int = 200,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        drop_connection: bool = False,
    ) -> None:
        with self.lock:
            self.scripted.append(
                {
                    "status": status,
                    "payload": payload,
                    "headers": headers or {},
                    "drop_connection": drop_connection,
                }
            )

    def next_step(self, path: str) -> dict[str, Any]:
        with self.lock:
            self.requests.append(path)
            if not self.scripted:
                return {
                    "status": 500,
                    "payload": {"message": "No scripted response left"},
                    "headers": {},
                    "drop_connection": False,
                }
            return self.scripted.pop(0)


class _ScriptedHandler(BaseHTTPRequestHandler):
    state: _MockApiState

    def do_GET(self) -> None:
        step = self.state.next_step(self.path)
        if step["drop_connection"]:
            self.close_connection = True
            self.connection.close()
            return

        status: int = step["status"]
        headers: dict[str, str] = step["headers"]
        payload = step["payload"]

        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


class LocalHttpRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = _MockApiState()

        class _BoundHandler(_ScriptedHandler):
            state = self.state

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _BoundHandler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.expected_origin = ("http", f"127.0.0.1:{self.port}")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)

    def test_parse_retry_after_seconds_and_http_date(self) -> None:
        self.assertIsNone(parse_retry_after(None))
        self.assertIsNone(parse_retry_after("   "))
        self.assertIsNone(parse_retry_after("not-a-date"))
        self.assertEqual(parse_retry_after("-5"), 0.0)
        self.assertEqual(parse_retry_after("3.5"), 3.5)
        self.assertEqual(parse_retry_after("999", max_delay=60.0), 60.0)

        fixed_now = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
        future_hdr = format_datetime(fixed_now + timedelta(seconds=12), usegmt=True)
        past_hdr = format_datetime(fixed_now - timedelta(seconds=10), usegmt=True)

        self.assertEqual(parse_retry_after(future_hdr, now=fixed_now), 12.0)
        self.assertEqual(parse_retry_after(past_hdr, now=fixed_now), 0.0)

    def test_retries_transient_http_statuses_and_honors_retry_after(self) -> None:
        self.state.enqueue(
            status=HTTPStatus.TOO_MANY_REQUESTS,
            payload={"message": "rate limited"},
            headers={"Retry-After": "4"},
        )
        self.state.enqueue(
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            payload={"message": "temporarily unavailable"},
        )
        self.state.enqueue(
            status=HTTPStatus.OK,
            payload={"id": 42, "name": "gitfleet"},
        )

        delays: list[float] = []
        data, _ = fetch_json_object(
            f"{self.base_url}/repos/alice/gitfleet",
            headers={"Accept": "application/json"},
            expected_origin=self.expected_origin,
            host="127.0.0.1",
            provider_label="Test",
            max_retries=3,
            retry_backoff=0.5,
            sleep=delays.append,
        )

        self.assertEqual(data["id"], 42)
        self.assertEqual(len(self.state.requests), 3)
        self.assertEqual(len(delays), 2)
        self.assertGreaterEqual(delays[0], 4.0)
        self.assertGreaterEqual(delays[1], 1.0)

    def test_retries_abrupt_connection_drop_and_succeeds(self) -> None:
        self.state.enqueue(drop_connection=True)
        self.state.enqueue(status=HTTPStatus.BAD_GATEWAY, payload={"message": "bad gateway"})
        self.state.enqueue(status=HTTPStatus.OK, payload=[{"id": 1}, {"id": 2}])

        delays: list[float] = []
        items, _ = fetch_json_page(
            f"{self.base_url}/user/repos",
            headers={"Accept": "application/json"},
            expected_origin=self.expected_origin,
            host="127.0.0.1",
            provider_label="Test",
            max_retries=2,
            retry_backoff=0.1,
            sleep=delays.append,
        )

        self.assertEqual([item["id"] for item in items], [1, 2])
        self.assertEqual(len(self.state.requests), 3)
        self.assertEqual(len(delays), 2)

    def test_stops_after_max_retries_exhausted(self) -> None:
        for _ in range(3):
            self.state.enqueue(
                status=HTTPStatus.GATEWAY_TIMEOUT,
                payload={"message": "gateway timeout"},
            )

        delays: list[float] = []
        with self.assertRaises(ProviderError) as ctx:
            fetch_json_object(
                f"{self.base_url}/repos/alice/gitfleet",
                headers={"Accept": "application/json"},
                expected_origin=self.expected_origin,
                host="127.0.0.1",
                provider_label="Test",
                max_retries=2,
                retry_backoff=0.1,
                sleep=delays.append,
            )

        self.assertIn("HTTP 504", str(ctx.exception))
        self.assertEqual(len(self.state.requests), 3)
        self.assertEqual(len(delays), 2)

    def test_does_not_retry_non_retryable_client_error(self) -> None:
        self.state.enqueue(
            status=HTTPStatus.FORBIDDEN,
            payload={"message": "bad credentials"},
        )

        delays: list[float] = []
        with self.assertRaises(ProviderError) as ctx:
            fetch_json_object(
                f"{self.base_url}/user/repos",
                headers={"Accept": "application/json"},
                expected_origin=self.expected_origin,
                host="127.0.0.1",
                provider_label="Test",
                max_retries=3,
                retry_backoff=0.1,
                sleep=delays.append,
            )

        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertEqual(len(self.state.requests), 1)
        self.assertEqual(delays, [])

    def test_github_provider_end_to_end_with_local_server_and_pagination(self) -> None:
        page_2_url = f"{self.base_url}/users/alice/repos?page=2"
        self.state.enqueue(
            status=HTTPStatus.SERVICE_UNAVAILABLE,
            payload={"message": "maintenance"},
        )
        self.state.enqueue(
            status=HTTPStatus.OK,
            payload=[
                {
                    "id": 1,
                    "name": "repo-one",
                    "full_name": "alice/repo-one",
                    "ssh_url": "git@example.org:alice/repo-one.git",
                    "clone_url": f"{self.base_url}/alice/repo-one.git",
                }
            ],
            headers={"Link": f'<{page_2_url}>; rel="next"'},
        )
        self.state.enqueue(
            status=HTTPStatus.TOO_MANY_REQUESTS,
            payload={"message": "slow down"},
            headers={"Retry-After": "0"},
        )
        self.state.enqueue(
            status=HTTPStatus.OK,
            payload=[
                {
                    "id": 2,
                    "name": "repo-two",
                    "full_name": "alice/repo-two",
                    "ssh_url": "git@example.org:alice/repo-two.git",
                    "clone_url": f"{self.base_url}/alice/repo-two.git",
                }
            ],
        )

        cfg = HostConfig(
            host="127.0.0.1",
            provider="github",
            api_url=self.base_url,
            owner="alice",
        )
        with patch("gitfleet.providers._http.time.sleep", return_value=None) as sleep_mock:
            provider = GitHubProvider(cfg, max_retries=2, retry_backoff=0.05)
            repos = provider.fetch_repos()

        self.assertEqual([r.full_name for r in repos], ["alice/repo-one", "alice/repo-two"])
        self.assertEqual(len(self.state.requests), 4)
        self.assertEqual(sleep_mock.call_count, 2)

    def test_rejects_non_http_url_schemes(self) -> None:
        from gitfleet.providers._http import validate_page_url

        with self.assertRaises(ProviderError):
            validate_page_url(
                "file:///etc/passwd",
                expected_origin=("file", ""),
                host="127.0.0.1",
            )


if __name__ == "__main__":
    unittest.main()
