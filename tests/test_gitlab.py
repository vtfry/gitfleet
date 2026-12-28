"""Unit tests for the GitLab provider implementation."""

from __future__ import annotations

import io
import json
import os
import unittest
from http.client import RemoteDisconnected
from typing import Any
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from gitfleet.models import HostConfig
from gitfleet.providers import (
    SUPPORTED_PROVIDERS,
    GitLabProvider,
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


def _sample_project(
    project_id: int = 101,
    name: str = "gitfleet",
    namespace: str = "alice",
    visibility: str = "private",
    archived: bool = False,
    forked: bool = False,
    marked_for_deletion_on: str | None = None,
    topics: list[str] | None = None,
) -> dict[str, Any]:
    full_path = f"{namespace}/{name}"
    return {
        "id": project_id,
        "name": name,
        "path_with_namespace": full_path,
        "ssh_url_to_repo": f"git@gitlab.com:{full_path}.git",
        "http_url_to_repo": f"https://gitlab.com/{full_path}.git",
        "visibility": visibility,
        "archived": archived,
        "forked_from_project": {"id": 55} if forked else None,
        "marked_for_deletion_on": marked_for_deletion_on,
        "default_branch": "main",
        "topics": topics if topics is not None else ["cli", "python"],
        "last_activity_at": "2026-03-20T10:30:00Z",
    }


class GitLabProviderTests(unittest.TestCase):
    def test_factory_registers_gitlab(self) -> None:
        self.assertIn("gitlab", SUPPORTED_PROVIDERS)
        cfg = HostConfig(
            host="gitlab.com",
            provider="gitlab",
            token_env="GITLAB_TOKEN",
            api_url="https://gitlab.com/api/v4",
        )
        self.assertIsInstance(create_provider(cfg), GitLabProvider)

    def test_requires_token_when_owner_not_specified(self) -> None:
        cfg = HostConfig(
            host="gitlab.com",
            provider="gitlab",
            token_env="TEST_GITLAB_MISSING_TOKEN",
            api_url="https://gitlab.com/api/v4",
        )
        with (
            patch.dict(os.environ, {}, clear=True),
            self.assertRaises(ProviderError) as ctx,
        ):
            GitLabProvider(cfg).fetch_repos()

        self.assertIn("TEST_GITLAB_MISSING_TOKEN", str(ctx.exception))

    def test_fetches_authenticated_projects_with_link_and_x_next_page(self) -> None:
        cfg = HostConfig(
            host="gitlab.com",
            provider="gitlab",
            token_env="GITLAB_TOKEN",
            api_url="https://gitlab.com/api/v4",
        )
        seen_urls: list[str] = []
        seen_tokens: list[str | None] = []

        page_1 = [
            _sample_project(1, "alpha", visibility="public"),
            _sample_project(2, "beta", visibility="private"),
        ]
        page_2 = [
            _sample_project(2, "beta", visibility="private"),  # duplicate across pages
            _sample_project(
                3,
                "gamma",
                namespace="acme-group/subteam",
                visibility="internal",
                archived=True,
                forked=True,
                marked_for_deletion_on="2026-04-01",
            ),
        ]

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            seen_urls.append(request.full_url)
            seen_tokens.append(request.headers.get("Private-token"))
            if len(seen_urls) == 1:
                next_link = (
                    "<https://gitlab.com/api/v4/projects?membership=true&order_by=path"
                    '&page=2&per_page=100&sort=asc>; rel="next"'
                )
                return _FakeHTTPResponse(page_1, headers={"Link": next_link})
            return _FakeHTTPResponse(page_2, headers={"X-Next-Page": ""})

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "glpat-secret"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repos = GitLabProvider(cfg).fetch_repos()

        self.assertEqual(len(seen_urls), 2)
        self.assertEqual(
            seen_urls[0],
            "https://gitlab.com/api/v4/projects?membership=true&per_page=100&page=1"
            "&order_by=path&sort=asc",
        )
        self.assertEqual(seen_tokens, ["glpat-secret", "glpat-secret"])

        self.assertEqual([r.remote_id for r in repos], ["1", "2", "3"])
        self.assertFalse(repos[0].private)
        self.assertTrue(repos[1].private)
        self.assertTrue(repos[2].private)
        self.assertTrue(repos[2].archived)
        self.assertTrue(repos[2].fork)
        self.assertTrue(repos[2].disabled)
        self.assertEqual(repos[2].full_name, "acme-group/subteam/gamma")

    def test_owner_falls_back_from_user_404_to_group(self) -> None:
        cfg = HostConfig(
            host="gitlab.com",
            provider="gitlab",
            token_env="GITLAB_TOKEN",
            api_url="https://gitlab.com/api/v4",
            owner="acme-org",
        )
        seen_urls: list[str] = []

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            seen_urls.append(request.full_url)
            self.assertNotIn("Private-token", request.headers)
            if len(seen_urls) == 1:
                raise HTTPError(
                    url=request.full_url,
                    code=404,
                    msg="Not Found",
                    hdrs=None,  # type: ignore[arg-type]
                    fp=io.BytesIO(b'{"message": "404 User Not Found"}'),
                )
            return _FakeHTTPResponse([_sample_project(10, "service", namespace="acme-org")])

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repos = GitLabProvider(cfg).fetch_repos()

        self.assertEqual(
            seen_urls,
            [
                "https://gitlab.com/api/v4/users/acme-org/projects"
                "?per_page=100&page=1&order_by=path&sort=asc",
                "https://gitlab.com/api/v4/groups/acme-org/projects"
                "?per_page=100&page=1&order_by=path&sort=asc&include_subgroups=true",
            ],
        )
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0].full_name, "acme-org/service")

    def test_subgroup_owner_queries_groups_directly_with_url_encoding(self) -> None:
        cfg = HostConfig(
            host="gitlab.example.org",
            provider="gitlab",
            token_env="GITLAB_TOKEN",
            api_url="https://gitlab.example.org/api/v4",
            owner="acme-org/platform/core",
        )
        seen_urls: list[str] = []

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            seen_urls.append(request.full_url)
            return _FakeHTTPResponse(
                [_sample_project(20, "infra", namespace="acme-org/platform/core")]
            )

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repos = GitLabProvider(cfg).fetch_repos()

        self.assertEqual(
            seen_urls,
            [
                "https://gitlab.example.org/api/v4/groups/acme-org%2Fplatform%2Fcore/projects"
                "?per_page=100&page=1&order_by=path&sort=asc&include_subgroups=true",
            ],
        )
        self.assertEqual(len(repos), 1)

    def test_rejects_untrusted_pagination_origin(self) -> None:
        cfg = HostConfig(
            host="gitlab.com",
            provider="gitlab",
            token_env="GITLAB_TOKEN",
            api_url="https://gitlab.com/api/v4",
        )
        evil_next = '<https://evil.example.com/api/v4/projects?page=2>; rel="next"'

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            return _FakeHTTPResponse([_sample_project(1)], headers={"Link": evil_next})

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "glpat-secret"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
            self.assertRaises(ProviderError) as ctx,
        ):
            GitLabProvider(cfg).fetch_repos()

        self.assertIn("origin mismatch", str(ctx.exception))

    def test_handles_http_network_and_payload_errors(self) -> None:
        cfg = HostConfig(
            host="gitlab.com",
            provider="gitlab",
            token_env="GITLAB_TOKEN",
            api_url="https://gitlab.com/api/v4",
        )
        http_err = HTTPError(
            url="https://gitlab.com/api/v4/projects",
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"message": "401 Unauthorized"}'),
        )

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "bad"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=http_err),
            self.assertRaises(ProviderError) as http_ctx,
        ):
            GitLabProvider(cfg).fetch_repos()
        self.assertIn("HTTP 401", str(http_ctx.exception))
        self.assertIn("401 Unauthorized", str(http_ctx.exception))

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "tok"}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=URLError("dns failure")),
            self.assertRaises(ProviderError) as net_ctx,
        ):
            GitLabProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("Network error", str(net_ctx.exception))

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                return_value=_FakeHTTPResponse({"error": "not a list"}),
            ),
            self.assertRaises(ProviderError) as type_ctx,
        ):
            GitLabProvider(cfg).fetch_repos()
        self.assertIn("Expected JSON array", str(type_ctx.exception))

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                return_value=_FakeHTTPResponse([{"id": 1, "name": "incomplete"}]),
            ),
            self.assertRaises(ProviderError) as field_ctx,
        ):
            GitLabProvider(cfg).fetch_repos()
        self.assertIn("Missing required field", str(field_ctx.exception))

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                side_effect=RemoteDisconnected("remote end closed connection"),
            ),
            self.assertRaises(ProviderError) as conn_ctx,
        ):
            GitLabProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("HTTP connection error", str(conn_ctx.exception))

        with (
            patch.dict(os.environ, {"GITLAB_TOKEN": "tok"}, clear=True),
            patch(
                "gitfleet.providers._http.urlopen",
                side_effect=ConnectionResetError("connection reset"),
            ),
            self.assertRaises(ProviderError) as reset_ctx,
        ):
            GitLabProvider(cfg, max_retries=0).fetch_repos()
        self.assertIn("HTTP connection error", str(reset_ctx.exception))

    def test_fetch_repo_returns_single_project_including_subgroups(self) -> None:
        cfg = HostConfig(
            host="gitlab.example.org",
            provider="gitlab",
            token_env="MISSING_GITLAB_TOKEN",
            api_url="https://gitlab.example.org/api/v4",
        )
        seen_urls: list[str] = []

        def fake_urlopen(request: Any, timeout: float = 30.0) -> _FakeHTTPResponse:
            seen_urls.append(request.full_url)
            self.assertNotIn("Private-token", request.headers)
            return _FakeHTTPResponse(
                _sample_project(
                    77,
                    "infra",
                    namespace="acme-org/platform/core",
                    visibility="public",
                )
            )

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", side_effect=fake_urlopen),
        ):
            repo = GitLabProvider(cfg).fetch_repo("/acme-org/platform/core/infra/")

        self.assertEqual(
            seen_urls,
            [
                "https://gitlab.example.org/api/v4/projects/acme-org%2Fplatform%2Fcore%2Finfra",
            ],
        )
        self.assertEqual(repo.remote_id, "77")
        self.assertEqual(repo.full_name, "acme-org/platform/core/infra")

    def test_fetch_repo_validates_full_name_and_payload_type(self) -> None:
        cfg = HostConfig(
            host="gitlab.com",
            provider="gitlab",
            token_env="MISSING_GITLAB_TOKEN",
            api_url="https://gitlab.com/api/v4",
        )

        with self.assertRaises(ProviderError) as invalid_ctx:
            GitLabProvider(cfg).fetch_repo("single-segment")
        self.assertIn("Invalid GitLab project full_name", str(invalid_ctx.exception))

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("gitfleet.providers._http.urlopen", return_value=_FakeHTTPResponse([])),
            self.assertRaises(ProviderError) as type_ctx,
        ):
            GitLabProvider(cfg).fetch_repo("acme-org/service")
        self.assertIn("Expected JSON object", str(type_ctx.exception))


if __name__ == "__main__":
    unittest.main()
