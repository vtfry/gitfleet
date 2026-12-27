"""Shared HTTP JSON pagination helpers for Git hosting providers."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from contextlib import suppress
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from gitfleet.providers.base import ProviderError

__all__ = (
    "DEFAULT_TIMEOUT",
    "extract_next_url",
    "fetch_json_object",
    "fetch_json_page",
    "validate_page_url",
)

DEFAULT_TIMEOUT = 30.0
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def extract_next_url(link_header: str | None) -> str | None:
    """Extract the 'next' pagination URL from an HTTP Link header."""
    if not link_header:
        return None
    match = _NEXT_LINK_RE.search(link_header)
    return match.group(1) if match else None


def validate_page_url(url: str, expected_origin: tuple[str, str], host: str) -> None:
    """Ensure a pagination URL matches the expected (scheme, netloc) origin."""
    parsed = urlparse(url)
    if (parsed.scheme, parsed.netloc) != expected_origin:
        raise ProviderError(f"Pagination URL origin mismatch for {host}: {url}")


def _extract_http_error_detail(exc: HTTPError) -> str:
    with suppress(UnicodeDecodeError, json.JSONDecodeError, HTTPException, OSError):
        err_body = exc.read().decode("utf-8", errors="replace").strip()
        if err_body:
            parsed_err = json.loads(err_body)
            if isinstance(parsed_err, dict):
                msg = parsed_err.get("message") or parsed_err.get("error")
                if msg is not None:
                    return f": {msg}"
    return ""


def _request_json_payload(
    url: str,
    *,
    headers: Mapping[str, str],
    expected_origin: tuple[str, str],
    host: str,
    provider_label: str,
    timeout: float = DEFAULT_TIMEOUT,
    on_http_error: Callable[[HTTPError], None] | None = None,
) -> tuple[Any, Mapping[str, str]]:
    validate_page_url(url, expected_origin, host)
    request = Request(url, headers=dict(headers), method="GET")

    try:
        with urlopen(request, timeout=timeout) as response:
            status = response.getcode()
            if status != 200:
                raise ProviderError(f"Unexpected HTTP {status} from {provider_label} API: {url}")
            body = response.read().decode("utf-8")
            resp_headers = response.headers
    except HTTPError as exc:
        if on_http_error is not None:
            on_http_error(exc)
        detail = _extract_http_error_detail(exc)
        raise ProviderError(f"{provider_label} API HTTP {exc.code} for {host}{detail}") from exc
    except URLError as exc:
        raise ProviderError(f"Network error connecting to {host}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise ProviderError(f"Request timed out for {host}: {url}") from exc
    except (HTTPException, OSError) as exc:
        raise ProviderError(f"HTTP connection error for {host}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ProviderError(f"Invalid UTF-8 response from {host}: {exc}") from exc

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"Invalid JSON returned by {host}: {exc}") from exc

    return payload, resp_headers


def fetch_json_object(
    url: str,
    *,
    headers: Mapping[str, str],
    expected_origin: tuple[str, str],
    host: str,
    provider_label: str,
    timeout: float = DEFAULT_TIMEOUT,
    on_http_error: Callable[[HTTPError], None] | None = None,
) -> tuple[dict[str, Any], Mapping[str, str]]:
    """Fetch a single JSON object over HTTP GET and return it with response headers.

    Raises:
        ProviderError: If origin validation fails, the request errors, or JSON is invalid.
    """
    payload, resp_headers = _request_json_payload(
        url,
        headers=headers,
        expected_origin=expected_origin,
        host=host,
        provider_label=provider_label,
        timeout=timeout,
        on_http_error=on_http_error,
    )
    if not isinstance(payload, dict):
        raise ProviderError(f"Expected JSON object from {host}, got {type(payload).__name__}")
    return payload, resp_headers


def fetch_json_page(
    url: str,
    *,
    headers: Mapping[str, str],
    expected_origin: tuple[str, str],
    host: str,
    provider_label: str,
    timeout: float = DEFAULT_TIMEOUT,
    item_label: str = "repository",
    on_http_error: Callable[[HTTPError], None] | None = None,
) -> tuple[list[dict[str, Any]], Mapping[str, str]]:
    """Fetch a JSON array page over HTTP GET and return parsed items with response headers.

    Raises:
        ProviderError: If origin validation fails, the request errors, or JSON is invalid.
    """
    payload, resp_headers = _request_json_payload(
        url,
        headers=headers,
        expected_origin=expected_origin,
        host=host,
        provider_label=provider_label,
        timeout=timeout,
        on_http_error=on_http_error,
    )
    if not isinstance(payload, list):
        raise ProviderError(f"Expected JSON array from {host}, got {type(payload).__name__}")

    items: list[dict[str, Any]] = []
    for entry in payload:
        if not isinstance(entry, dict):
            raise ProviderError(f"Expected JSON object inside {item_label} list")
        items.append(entry)

    return items, resp_headers
