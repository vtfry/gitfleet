"""Unit tests for GitHub REST API provider."""

from __future__ import annotations

import io
import json
import os
import unittest
from http.client import IncompleteRead
from unittest.mock import patch
from urllib.error import HTTPError

from gitfleet.models import HostConfig
from gitfleet.providers.base import ProviderError
from gitfleet.providers.github import GitHubProvider


class _FakeHTTPResponse:
    def __init__(self, payload: object, link_header: str | None = None, status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self._status = status
        self.headers: dict[str, str] = {}
        if link_header is not None:
            self.headers["Link"] = link_header

    def getcode(self) -> int:
        return self._status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


def _sample_repo_payload(repo_id: int, name: str, owner: str = "alice") -> dict[str, object]:
    full_name = f"{owner}/{name}"
    return {
        "id": repo_id,
        "name": name,
        "full_name": full_name,
        "ssh_url": f"git@github.com:{full_name}.git",
        "clone_url": f"https://github.com/{full_name}.git",
        "private": False,
        "archived": False,
        "fork": False,
        "disabled": False,
        "default_branch": "main",
        "topics": ["python", "cli"],
        "pushed_at": "2026-12-18T12:00:00Z",
    }


class GitHubProviderTests(unittest.TestCase):
    def test_fetch_repos_paginates_and_deduplicates(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="TEST_GH_TOKEN",
            api_url="https://api.github.com",
        )
        requested_urls: list[str] = []

        def fake_urlopen(request: object, timeout: float = 30.0) -> _FakeHTTPResponse:
            url = request.full_url
            headers = dict(request.headers)
            self.assertEqual(headers.get("Authorization"), "Bearer secret-token")
            requested_urls.append(url)

            if len(requested_urls) == 1:
                return _FakeHTTPResponse(
                    [_sample_repo_payload(1, "alpha")],
                    link_header='<https://api.github.com/user/repos?page=2>; rel="next"',
                )
            return _FakeHTTPResponse(
                [
                    _sample_repo_payload(1, "alpha"),
                    _sample_repo_payload(2, "beta"),
                ]
            )

        with (
            patch.dict(os.environ, {"TEST_GH_TOKEN": "secret-token"}, clear=False),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            provider = GitHubProvider(cfg)
            repos = provider.fetch_repos()

        self.assertEqual(len(requested_urls), 2)
        self.assertIn("/user/repos?", requested_urls[0])
        self.assertEqual(requested_urls[1], "https://api.github.com/user/repos?page=2")
        self.assertEqual([r.remote_id for r in repos], ["1", "2"])
        self.assertEqual([r.name for r in repos], ["alpha", "beta"])
        self.assertEqual(repos[0].topics, ("python", "cli"))

    def test_owner_mode_works_without_token(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="MISSING_GH_TOKEN",
            owner="octocat",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request: object, timeout: float = 30.0) -> _FakeHTTPResponse:
            url = request.full_url
            headers = dict(request.headers)
            self.assertNotIn("Authorization", headers)
            captured_urls.append(url)
            return _FakeHTTPResponse([_sample_repo_payload(10, "Hello-World", owner="octocat")])

        env_without_token = {k: v for k, v in os.environ.items() if k != "MISSING_GH_TOKEN"}
        with (
            patch.dict(os.environ, env_without_token, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            provider = GitHubProvider(cfg)
            repos = provider.fetch_repos()

        self.assertEqual(len(captured_urls), 1)
        self.assertIn("/users/octocat/repos?", captured_urls[0])
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0].full_name, "octocat/Hello-World")

    def test_missing_token_without_owner_raises_provider_error(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="UNSET_GH_TOKEN",
            owner=None,
        )
        env_clean = {k: v for k, v in os.environ.items() if k != "UNSET_GH_TOKEN"}
        with patch.dict(os.environ, env_clean, clear=True):
            provider = GitHubProvider(cfg)
            with self.assertRaises(ProviderError):
                provider.fetch_repos()

    def test_http_error_extracts_api_message(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="TEST_GH_TOKEN",
        )

        def fake_urlopen(request: object, timeout: float = 30.0) -> _FakeHTTPResponse:
            err_stream = io.BytesIO(b'{"message": "Bad credentials"}')
            raise HTTPError(
                url="https://api.github.com/user/repos",
                code=401,
                msg="Unauthorized",
                hdrs=None,  # type: ignore[arg-type]
                fp=err_stream,
            )

        with (
            patch.dict(os.environ, {"TEST_GH_TOKEN": "bad-token"}, clear=False),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            provider = GitHubProvider(cfg)
            with self.assertRaises(ProviderError) as ctx:
                provider.fetch_repos()

        self.assertIn("401", str(ctx.exception))
        self.assertIn("Bad credentials", str(ctx.exception))

    def test_rejects_cross_origin_pagination_link(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="TEST_GH_TOKEN",
        )

        def fake_urlopen(request: object, timeout: float = 30.0) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                [_sample_repo_payload(1, "alpha")],
                link_header='<https://example.com>; rel="next"',
            )

        with (
            patch.dict(os.environ, {"TEST_GH_TOKEN": "secret-token"}, clear=False),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
            self.assertRaises(ProviderError),
        ):
            GitHubProvider(cfg).fetch_repos()

    def test_owner_is_url_encoded_in_initial_url(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="MISSING_GH_TOKEN",
            owner="acme/team one",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request: object, timeout: float = 30.0) -> _FakeHTTPResponse:
            captured_urls.append(request.full_url)
            return _FakeHTTPResponse([])

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            GitHubProvider(cfg).fetch_repos()

        self.assertEqual(len(captured_urls), 1)
        self.assertIn("/users/acme%2Fteam%20one/repos?", captured_urls[0])

    def test_http_exception_and_os_error_raise_provider_error(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="TEST_GH_TOKEN",
        )

        with (
            patch.dict(os.environ, {"TEST_GH_TOKEN": "secret-token"}, clear=False),
            patch(
                "gitfleet.providers._http.urlopen",
                side_effect=IncompleteRead(b'[{"id": 1'),
            ),
            self.assertRaises(ProviderError) as http_ctx,
        ):
            GitHubProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("HTTP connection error", str(http_ctx.exception))

        with (
            patch.dict(os.environ, {"TEST_GH_TOKEN": "secret-token"}, clear=False),
            patch(
                "gitfleet.providers._http.urlopen",
                side_effect=ConnectionResetError("connection reset by peer"),
            ),
            self.assertRaises(ProviderError) as os_ctx,
        ):
            GitHubProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("HTTP connection error", str(os_ctx.exception))

    def test_fetch_repo_returns_single_repository(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="MISSING_GH_TOKEN",
            api_url="https://api.github.com",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request: object, timeout: float = 30.0) -> _FakeHTTPResponse:
            captured_urls.append(request.full_url)
            self.assertNotIn("Authorization", dict(request.headers))
            return _FakeHTTPResponse(_sample_repo_payload(42, "octocat", owner="octocat"))

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repo = GitHubProvider(cfg).fetch_repo("/octocat/octocat/")

        self.assertEqual(captured_urls, ["https://api.github.com/repos/octocat/octocat"])
        self.assertEqual(repo.remote_id, "42")
        self.assertEqual(repo.full_name, "octocat/octocat")

    def test_fetch_repo_validates_full_name_and_payload_type(self) -> None:
        cfg = HostConfig(
            host="github.com",
            provider="github",
            token_env="MISSING_GH_TOKEN",
        )

        with self.assertRaises(ProviderError) as invalid_ctx:
            GitHubProvider(cfg).fetch_repo("only-owner")
        self.assertIn("Invalid GitHub repository full_name", str(invalid_ctx.exception))

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", return_value=_FakeHTTPResponse([])),
            self.assertRaises(ProviderError) as type_ctx,
        ):
            GitHubProvider(cfg).fetch_repo("octocat/octocat")
        self.assertIn("Expected JSON object", str(type_ctx.exception))


if __name__ == "__main__":
    unittest.main()
