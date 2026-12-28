"""Gitea and Forgejo REST API v1 provider implementation."""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote, urlencode, urlparse

from gitfleet.models import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF,
    HostConfig,
    RepoMeta,
)
from gitfleet.providers._http import (
    DEFAULT_TIMEOUT,
    extract_next_url,
    fetch_json_object,
    fetch_json_page,
)
from gitfleet.providers.base import ProviderError

__all__ = ("GiteaProvider",)

_PER_PAGE = 50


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

    def __init__(
        self,
        host_cfg: HostConfig,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    ) -> None:
        """Initialize the provider with host configuration and HTTP retry settings."""
        self._cfg = host_cfg
        self._timeout = timeout
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._token = os.environ.get(host_cfg.token_env, "").strip()
        parsed_api = urlparse(host_cfg.api_url)
        self._expected_origin = (parsed_api.scheme, parsed_api.netloc)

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

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "gitfleet",
        }
        if self._token:
            headers["Authorization"] = f"token {self._token}"
        return headers

    def _request_page(self, url: str) -> tuple[list[dict[str, Any]], str | None]:
        items, resp_headers = fetch_json_page(
            url,
            headers=self._build_headers(),
            expected_origin=self._expected_origin,
            host=self._cfg.host,
            provider_label="Gitea/Forgejo",
            timeout=self._timeout,
            max_retries=self._max_retries,
            retry_backoff=self._retry_backoff,
            item_label="repository",
        )
        return items, extract_next_url(resp_headers.get("Link"))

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

    def fetch_repo(self, full_name: str) -> RepoMeta:
        """Fetch metadata for a single repository by its 'owner/repo' name.

        Raises:
            ProviderError: If full_name is invalid or the API request fails.
        """
        parts = [part for part in full_name.strip("/").split("/") if part]
        if len(parts) != 2:
            raise ProviderError(
                f"Invalid Gitea/Forgejo repository full_name '{full_name}': expected 'owner/repo'."
            )
        encoded_path = "/".join(quote(part, safe="") for part in parts)
        url = f"{self._cfg.api_url.rstrip('/')}/repos/{encoded_path}"
        raw, _ = fetch_json_object(
            url,
            headers=self._build_headers(),
            expected_origin=self._expected_origin,
            host=self._cfg.host,
            provider_label="Gitea/Forgejo",
            timeout=self._timeout,
            max_retries=self._max_retries,
            retry_backoff=self._retry_backoff,
        )
        return _parse_repo_item(raw)
