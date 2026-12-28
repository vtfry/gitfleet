"""Unit tests for the Gitea and Forgejo provider implementation."""

from __future__ import annotations

import io
import json
import os
import unittest
from http.client import IncompleteRead
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from gitfleet.models import HostConfig
from gitfleet.providers import (
    SUPPORTED_PROVIDERS,
    GiteaProvider,
    ProviderError,
    create_provider,
)


class _FakeHTTPResponse:
    def __init__(
        self,
        payload: Any,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self._status = status
        self.headers = headers or {}

    def getcode(self) -> int:
        return self._status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


def _sample_repo(
    repo_id: int = 10,
    name: str = "dotforge",
    owner: str = "alice",
    private: bool = False,
    archived: bool = False,
    fork: bool = False,
    topics: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "id": repo_id,
        "name": name,
        "full_name": f"{owner}/{name}",
        "ssh_url": f"git@codeberg.org:{owner}/{name}.git",
        "clone_url": f"https://codeberg.org/{owner}/{name}.git",
        "private": private,
        "archived": archived,
        "fork": fork,
        "disabled": False,
        "default_branch": "main",
        "topics": topics if topics is not None else ["cli", "python"],
        "pushed_at": "2026-03-15T12:00:00Z",
    }


class GiteaProviderTests(unittest.TestCase):
    def test_factory_registers_gitea_and_forgejo(self) -> None:
        self.assertIn("gitea", SUPPORTED_PROVIDERS)
        self.assertIn("forgejo", SUPPORTED_PROVIDERS)

        gitea_cfg = HostConfig(
            host="gitea.com",
            provider="gitea",
            token_env="GITEA_TOKEN",
            api_url="https://gitea.com/api/v1",
        )
        forgejo_cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="FORGEJO_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )

        self.assertIsInstance(create_provider(gitea_cfg), GiteaProvider)
        self.assertIsInstance(create_provider(forgejo_cfg), GiteaProvider)

    def test_requires_token_when_owner_not_specified(self) -> None:
        cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="TEST_FORGEJO_MISSING_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaises(ProviderError) as ctx,
        ):
            GiteaProvider(cfg).fetch_repos()

        self.assertIn("TEST_FORGEJO_MISSING_TOKEN", str(ctx.exception))

    def test_fetches_authenticated_user_repos_with_link_pagination(self) -> None:
        cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="FORGEJO_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )
        seen_urls: list[str] = []
        seen_auth: list[str | None] = []

        page_1 = [_sample_repo(1, "repo-one"), _sample_repo(2, "repo-two", private=True)]
        page_2 = [
            _sample_repo(2, "repo-two", private=True),  # duplicate across pages
            _sample_repo(3, "repo-three", archived=True, fork=True),
        ]

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            seen_urls.append(request.full_url)
            seen_auth.append(request.headers.get("Authorization"))
            if len(seen_urls) == 1:
                next_link = '<https://codeberg.org/api/v1/user/repos?limit=50&page=2>; rel="next"'
                return _FakeHTTPResponse(page_1, headers={"Link": next_link})
            return _FakeHTTPResponse(page_2)

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "secret-token"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repos = GiteaProvider(cfg).fetch_repos()

        self.assertEqual(len(seen_urls), 2)
        self.assertEqual(seen_urls[0], "https://codeberg.org/api/v1/user/repos?limit=50&page=1")
        self.assertEqual(seen_urls[1], "https://codeberg.org/api/v1/user/repos?limit=50&page=2")
        self.assertEqual(seen_auth, ["token secret-token", "token secret-token"])

        self.assertEqual([r.remote_id for r in repos], ["1", "2", "3"])
        self.assertTrue(repos[1].private)
        self.assertTrue(repos[2].archived)
        self.assertTrue(repos[2].fork)
        self.assertEqual(repos[0].topics, ("cli", "python"))

    def test_fetches_public_owner_repos_without_token_and_page_fallback(self) -> None:
        cfg = HostConfig(
            host="gitea.example.org",
            provider="gitea",
            token_env="GITEA_TOKEN",
            api_url="https://gitea.example.org/api/v1",
            owner="acme-org",
        )
        seen_urls: list[str] = []

        # Full first page of 50 items without Link header triggers page=2 fallback.
        page_1 = [_sample_repo(i, f"repo-{i}", owner="acme-org") for i in range(1, 51)]
        page_2 = [_sample_repo(51, "repo-51", owner="acme-org")]

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            seen_urls.append(request.full_url)
            self.assertNotIn("Authorization", request.headers)
            if len(seen_urls) == 1:
                return _FakeHTTPResponse(page_1)
            return _FakeHTTPResponse(page_2)

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repos = GiteaProvider(cfg).fetch_repos()

        self.assertEqual(
            seen_urls,
            [
                "https://gitea.example.org/api/v1/users/acme-org/repos?limit=50&page=1",
                "https://gitea.example.org/api/v1/users/acme-org/repos?limit=50&page=2",
            ],
        )
        self.assertEqual(len(repos), 51)
        self.assertEqual(repos[-1].full_name, "acme-org/repo-51")

    def test_rejects_untrusted_pagination_origin(self) -> None:
        cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="FORGEJO_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )
        evil_next = '<https://evil.example.com/api/v1/user/repos?page=2>; rel="next"'

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            return _FakeHTTPResponse([_sample_repo(1)], headers={"Link": evil_next})

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "secret-token"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
            self.assertRaises(ProviderError) as ctx,
        ):
            GiteaProvider(cfg).fetch_repos()

        self.assertIn("origin mismatch", str(ctx.exception))

    def test_handles_http_error_with_json_message(self) -> None:
        cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="FORGEJO_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )
        err_stream = io.BytesIO(b'{"message": "token does not have required scope"}')
        http_err = HTTPError(
            url="https://codeberg.org/api/v1/user/repos",
            code=403,
            msg="Forbidden",
            hdrs=None,  # type: ignore[arg-type]
            fp=err_stream,
        )

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "bad-token"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=http_err),
            self.assertRaises(ProviderError) as ctx,
        ):
            GiteaProvider(cfg).fetch_repos()

        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertIn("token does not have required scope", str(ctx.exception))

    def test_handles_network_and_payload_errors(self) -> None:
        cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="FORGEJO_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "tok"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=URLError("connection refused")),
            self.assertRaises(ProviderError) as net_ctx,
        ):
            GiteaProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("Network error", str(net_ctx.exception))

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                return_value=_FakeHTTPResponse({"unexpected": "object"}),
            ),
            self.assertRaises(ProviderError) as type_ctx,
        ):
            GiteaProvider(cfg).fetch_repos()
        self.assertIn("Expected JSON array", str(type_ctx.exception))

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                return_value=_FakeHTTPResponse([{"id": 1, "name": "incomplete"}]),
            ),
            self.assertRaises(ProviderError) as field_ctx,
        ):
            GiteaProvider(cfg).fetch_repos()
        self.assertIn("Missing required field", str(field_ctx.exception))

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                side_effect=IncompleteRead(b"[{"),
            ),
            self.assertRaises(ProviderError) as inc_ctx,
        ):
            GiteaProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("HTTP connection error", str(inc_ctx.exception))

        with (
            patch.dict(os.environ, {"FORGEJO_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                side_effect=ConnectionResetError("connection reset by peer"),
            ),
            self.assertRaises(ProviderError) as reset_ctx,
        ):
            GiteaProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("HTTP connection error", str(reset_ctx.exception))

    def test_fetch_repo_returns_single_repository(self) -> None:
        cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="MISSING_FORGEJO_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )
        seen_urls: list[str] = []

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            seen_urls.append(request.full_url)
            self.assertNotIn("Authorization", request.headers)
            return _FakeHTTPResponse(_sample_repo(15, "dotforge", owner="alice"))

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repo = GiteaProvider(cfg).fetch_repo("/alice/dotforge/")

        self.assertEqual(seen_urls, ["https://codeberg.org/api/v1/repos/alice/dotforge"])
        self.assertEqual(repo.remote_id, "15")
        self.assertEqual(repo.full_name, "alice/dotforge")

    def test_fetch_repo_validates_full_name_and_payload_type(self) -> None:
        cfg = HostConfig(
            host="codeberg.org",
            provider="forgejo",
            token_env="MISSING_FORGEJO_TOKEN",
            api_url="https://codeberg.org/api/v1",
        )

        with self.assertRaises(ProviderError) as invalid_ctx:
            GiteaProvider(cfg).fetch_repo("only-owner")
        self.assertIn("Invalid Gitea/Forgejo repository full_name", str(invalid_ctx.exception))

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", return_value=_FakeHTTPResponse([])),
            self.assertRaises(ProviderError) as type_ctx,
        ):
            GiteaProvider(cfg).fetch_repo("alice/dotforge")
        self.assertIn("Expected JSON object", str(type_ctx.exception))


if __name__ == "__main__":
    unittest.main()
