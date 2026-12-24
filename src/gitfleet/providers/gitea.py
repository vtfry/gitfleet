"""Gitea and Forgejo REST API v1 provider implementation."""

from __future__ import annotations

import json
import os
import re
from contextlib import suppress
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

from gitfleet.models import HostConfig, RepoMeta
from gitfleet.providers.base import ProviderError

__all__ = ("GiteaProvider",)

_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_DEFAULT_TIMEOUT = 30.0
_PER_PAGE = 50


def _extract_next_url(link_header: str | None) -> str | None:
    if not link_header:
        return None
    match = _NEXT_LINK_RE.search(link_header)
    return match.group(1) if match else None


def _parse_repo_item(raw: dict[str, Any]) -> RepoMeta:
    try:
        remote_id = str(raw["id"])
        name = str(raw["name"])
        full_name = str(raw["full_name"])
        clone_url_ssh = str(raw["ssh_url"])
        clone_url_https = str(raw["clone_url"])
    except KeyError as exc:
        raise ProviderError(
            f"Missing required field in Gitea/Forgejo repository payload: {exc}"
        ) from exc

    raw_topics = raw.get("topics")
    topics = tuple(str(topic) for topic in raw_topics) if isinstance(raw_topics, list) else ()

    raw_default_branch = raw.get("default_branch")
    default_branch = (
        str(raw_default_branch)
        if isinstance(raw_default_branch, str) and raw_default_branch
        else "main"
    )

    raw_pushed_at = raw.get("pushed_at") or raw.get("updated_at")
    pushed_at = str(raw_pushed_at) if isinstance(raw_pushed_at, str) and raw_pushed_at else None

    return RepoMeta(
        remote_id=remote_id,
        name=name,
        full_name=full_name,
        clone_url_ssh=clone_url_ssh,
        clone_url_https=clone_url_https,
        private=bool(raw.get("private", False)),
        archived=bool(raw.get("archived", False)),
        fork=bool(raw.get("fork", False)),
        disabled=bool(raw.get("disabled", False)),
        default_branch=default_branch,
        topics=topics,
        pushed_at=pushed_at,
    )


class GiteaProvider:
    """Gitea and Forgejo REST API v1 provider using Python standard library."""

    def __init__(self, host_cfg: HostConfig, timeout: float = _DEFAULT_TIMEOUT) -> None:
        """Initialize the provider with host configuration and request timeout."""
        self._cfg = host_cfg
        self._timeout = timeout
        self._token = os.environ.get(host_cfg.token_env, "").strip()
        parsed_api = urlparse(host_cfg.api_url)
        self._expected_origin = (parsed_api.scheme, parsed_api.netloc)

    def _validate_page_url(self, url: str) -> None:
        # Prevent leaking API token if a Link header redirects to an untrusted origin.
        parsed = urlparse(url)
        if (parsed.scheme, parsed.netloc) != self._expected_origin:
            raise ProviderError(f"Pagination URL origin mismatch for {self._cfg.host}: {url}")

    def _build_page_url(self, page: int) -> str:
        base = self._cfg.api_url.rstrip("/")
        params = urlencode({"limit": _PER_PAGE, "page": page})
        if self._cfg.owner:
            # In Gitea/Forgejo, organizations share the user namespace under /users/{owner}/repos.
            encoded_owner = quote(self._cfg.owner, safe="")
            return f"{base}/users/{encoded_owner}/repos?{params}"

        if not self._token:
            raise ProviderError(
                f"Host '{self._cfg.host}' requires environment variable "
                f"'{self._cfg.token_env}' to be set when 'owner' is not specified."
            )

        return f"{base}/user/repos?{params}"

    def _request_page(self, url: str) -> tuple[list[dict[str, Any]], str | None]:
        self._validate_page_url(url)
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "gitfleet",
        }
        if self._token:
            headers["Authorization"] = f"token {self._token}"

        request = Request(url, headers=headers, method="GET")
        try:
            with urlopen(request, timeout=self._timeout) as response:
                status = response.getcode()
                if status != 200:
                    raise ProviderError(f"Unexpected HTTP {status} from Gitea/Forgejo API: {url}")
                body = response.read().decode("utf-8")
                next_url = _extract_next_url(response.headers.get("Link"))
        except HTTPError as exc:
            detail = ""
            with suppress(UnicodeDecodeError, json.JSONDecodeError, OSError):
                err_body = exc.read().decode("utf-8", errors="replace").strip()
                if err_body:
                    parsed_err = json.loads(err_body)
                    if isinstance(parsed_err, dict) and "message" in parsed_err:
                        detail = f": {parsed_err['message']}"
            raise ProviderError(
                f"Gitea/Forgejo API HTTP {exc.code} for {self._cfg.host}{detail}"
            ) from exc
        except URLError as exc:
            raise ProviderError(
                f"Network error connecting to {self._cfg.host}: {exc.reason}"
            ) from exc
        except TimeoutError as exc:
            raise ProviderError(f"Request timed out for {self._cfg.host}: {url}") from exc

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"Invalid JSON returned by {self._cfg.host}: {exc}") from exc

        if not isinstance(payload, list):
            raise ProviderError(
                f"Expected JSON array from {self._cfg.host}, got {type(payload).__name__}"
            )

        items: list[dict[str, Any]] = []
        for entry in payload:
            if not isinstance(entry, dict):
                raise ProviderError("Expected JSON object inside repository list")
            items.append(entry)

        return items, next_url

    def fetch_repos(self) -> list[RepoMeta]:
        """Fetch all accessible repositories from Gitea or Forgejo with pagination.

        Raises:
            ProviderError: If configuration is invalid or the API request fails.
        """
        results: list[RepoMeta] = []
        seen_ids: set[str] = set()
        page = 1
        next_url: str | None = self._build_page_url(page)

        while next_url:
            page_items, header_next_url = self._request_page(next_url)
            if not page_items:
                break

            for raw in page_items:
                meta = _parse_repo_item(raw)
                if meta.remote_id in seen_ids:
                    continue
                seen_ids.add(meta.remote_id)
                results.append(meta)

            if header_next_url is not None:
                next_url = header_next_url
            elif len(page_items) >= _PER_PAGE:
                page += 1
                next_url = self._build_page_url(page)
            else:
                next_url = None

        return results
