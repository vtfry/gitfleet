"""GitLab REST API v4 provider implementation."""

from __future__ import annotations

import os
from http import HTTPStatus
from typing import Any
from urllib.error import HTTPError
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

__all__ = ("GitLabProvider",)

_PER_PAGE = 100


def _parse_repo_item(raw: dict[str, Any]) -> RepoMeta:
    try:
        remote_id = str(raw["id"])
        name = str(raw["name"])
        full_name = str(raw["path_with_namespace"])
        clone_url_ssh = str(raw["ssh_url_to_repo"])
        clone_url_https = str(raw["http_url_to_repo"])
    except KeyError as exc:
        raise ProviderError(f"Missing required field in GitLab project payload: {exc}") from exc

    raw_topics = raw.get("topics")
    if not isinstance(raw_topics, list):
        raw_topics = raw.get("tag_list")
    topics = tuple(str(topic) for topic in raw_topics) if isinstance(raw_topics, list) else ()

    raw_default_branch = raw.get("default_branch")
    default_branch = (
        str(raw_default_branch)
        if isinstance(raw_default_branch, str) and raw_default_branch
        else "main"
    )

    raw_visibility = raw.get("visibility")
    private = raw_visibility != "public" if isinstance(raw_visibility, str) else True

    forked_from = raw.get("forked_from_project")
    is_fork = isinstance(forked_from, dict) and bool(forked_from)

    is_disabled = bool(raw.get("marked_for_deletion_on") or raw.get("marked_for_deletion_at"))

    raw_pushed_at = raw.get("last_activity_at")
    pushed_at = str(raw_pushed_at) if isinstance(raw_pushed_at, str) and raw_pushed_at else None

    return RepoMeta(
        remote_id=remote_id,
        name=name,
        full_name=full_name,
        clone_url_ssh=clone_url_ssh,
        clone_url_https=clone_url_https,
        private=private,
        archived=bool(raw.get("archived", False)),
        fork=is_fork,
        disabled=is_disabled,
        default_branch=default_branch,
        topics=topics,
        pushed_at=pushed_at,
    )


class _OwnerNotFoundError(ProviderError):
    """Internal signal when /users/{owner}/projects returns HTTP 404."""


class GitLabProvider:
    """GitLab REST API v4 provider using Python standard library."""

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

    def _build_page_url(self, page: int, owner_kind: str = "users") -> str:
        base = self._cfg.api_url.rstrip("/")
        if self._cfg.owner:
            encoded_owner = quote(self._cfg.owner, safe="")
            query: dict[str, Any] = {
                "per_page": _PER_PAGE,
                "page": page,
                "order_by": "path",
                "sort": "asc",
            }
            if owner_kind == "groups":
                query["include_subgroups"] = "true"
            params = urlencode(query)
            return f"{base}/{owner_kind}/{encoded_owner}/projects?{params}"

        if not self._token:
            raise ProviderError(
                f"Host '{self._cfg.host}' requires environment variable "
                f"'{self._cfg.token_env}' to be set when 'owner' is not specified."
            )

        params = urlencode(
            {
                "membership": "true",
                "per_page": _PER_PAGE,
                "page": page,
                "order_by": "path",
                "sort": "asc",
            }
        )
        return f"{base}/projects?{params}"

    def _build_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": "gitfleet",
        }
        if self._token:
            headers["PRIVATE-TOKEN"] = self._token
        return headers

    def _request_page(
        self,
        url: str,
        allow_404: bool = False,
    ) -> tuple[list[dict[str, Any]], str | None, str | None]:
        def _handle_http_error(exc: HTTPError) -> None:
            if exc.code == HTTPStatus.NOT_FOUND and allow_404:
                raise _OwnerNotFoundError(f"GitLab owner not found at {url}") from exc

        items, resp_headers = fetch_json_page(
            url,
            headers=self._build_headers(),
            expected_origin=self._expected_origin,
            host=self._cfg.host,
            provider_label="GitLab",
            timeout=self._timeout,
            max_retries=self._max_retries,
            retry_backoff=self._retry_backoff,
            item_label="project",
            on_http_error=_handle_http_error if allow_404 else None,
        )
        next_url = extract_next_url(resp_headers.get("Link"))
        next_page_hdr = resp_headers.get("X-Next-Page")
        next_page = next_page_hdr.strip() if isinstance(next_page_hdr, str) else ""
        return items, next_url, next_page or None

    def _fetch_paginated(self, owner_kind: str = "users") -> list[RepoMeta]:
        results: list[RepoMeta] = []
        seen_ids: set[str] = set()
        page = 1
        next_url: str | None = self._build_page_url(page, owner_kind=owner_kind)
        allow_404 = bool(self._cfg.owner and owner_kind == "users")

        while next_url:
            page_items, header_next_url, header_next_page = self._request_page(
                next_url,
                allow_404=allow_404,
            )
            allow_404 = False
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
            elif header_next_page is not None and header_next_page.isdigit():
                page = int(header_next_page)
                next_url = self._build_page_url(page, owner_kind=owner_kind)
            elif len(page_items) >= _PER_PAGE:
                page += 1
                next_url = self._build_page_url(page, owner_kind=owner_kind)
            else:
                next_url = None

        return results

    def fetch_repos(self) -> list[RepoMeta]:
        """Fetch all accessible projects from GitLab with pagination.

        Raises:
            ProviderError: If configuration is invalid or the API request fails.
        """
        if self._cfg.owner:
            if "/" in self._cfg.owner:
                return self._fetch_paginated(owner_kind="groups")
            try:
                return self._fetch_paginated(owner_kind="users")
            except _OwnerNotFoundError:
                return self._fetch_paginated(owner_kind="groups")

        return self._fetch_paginated()

    def fetch_repo(self, full_name: str) -> RepoMeta:
        """Fetch metadata for a single project by its 'namespace/project' path.

        Raises:
            ProviderError: If full_name is invalid or the API request fails.
        """
        parts = [part for part in full_name.strip("/").split("/") if part]
        if len(parts) < 2:
            raise ProviderError(
                f"Invalid GitLab project full_name '{full_name}': expected 'namespace/project'."
            )
        normalized = "/".join(parts)
        encoded_path = quote(normalized, safe="")
        url = f"{self._cfg.api_url.rstrip('/')}/projects/{encoded_path}"
        raw, _ = fetch_json_object(
            url,
            headers=self._build_headers(),
            expected_origin=self._expected_origin,
            host=self._cfg.host,
            provider_label="GitLab",
            timeout=self._timeout,
            max_retries=self._max_retries,
            retry_backoff=self._retry_backoff,
        )
        return _parse_repo_item(raw)
