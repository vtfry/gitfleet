"""Shared HTTP JSON pagination helpers for Git hosting providers."""

from __future__ import annotations

import json
import random
import re
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from gitfleet.log import get_logger
from gitfleet.models import DEFAULT_MAX_RETRIES, DEFAULT_RETRY_BACKOFF
from gitfleet.providers.base import ProviderError

__all__ = (
    "DEFAULT_TIMEOUT",
    "MAX_RETRY_AFTER",
    "RETRYABLE_STATUS_CODES",
    "extract_next_url",
    "fetch_json_object",
    "fetch_json_page",
    "parse_retry_after",
    "validate_page_url",
)

DEFAULT_TIMEOUT = 30.0
MAX_RETRY_AFTER = 60.0
RETRYABLE_STATUS_CODES: frozenset[int] = frozenset(
    {
        HTTPStatus.TOO_MANY_REQUESTS,
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
        HTTPStatus.GATEWAY_TIMEOUT,
    }
)
_NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
_LOGGER = get_logger()


def extract_next_url(link_header: str | None) -> str | None:
    """Extract the 'next' pagination URL from an HTTP Link header."""
    if not link_header:
        return None
    match = _NEXT_LINK_RE.search(link_header)
    return match.group(1) if match else None


def validate_page_url(url: str, expected_origin: tuple[str, str], host: str) -> None:
    """Ensure a pagination URL uses http(s) and matches the expected (scheme, netloc) origin."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or (parsed.scheme, parsed.netloc) != expected_origin:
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


def parse_retry_after(
    header_value: str | None,
    *,
    now: datetime | None = None,
    max_delay: float = MAX_RETRY_AFTER,
) -> float | None:
    """Parse an HTTP Retry-After header (seconds or HTTP-date) into delay seconds."""
    if not header_value:
        return None
    raw = header_value.strip()
    if not raw:
        return None

    with suppress(ValueError):
        seconds = float(raw)
        if seconds < 0:
            return 0.0
        return min(seconds, max_delay)

    with suppress(TypeError, ValueError, OverflowError):
        target = parsedate_to_datetime(raw)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        ref = now if now is not None else datetime.now(UTC)
        delta = (target - ref).total_seconds()
        if delta <= 0:
            return 0.0
        return min(delta, max_delay)

    return None


def _compute_retry_delay(
    attempt: int,
    retry_backoff: float,
    retry_after: float | None = None,
) -> float:
    base = max(0.0, retry_backoff) * (2**attempt)
    jitter = random.uniform(0.0, base * 0.25) if base > 0 else 0.0
    delay = base + jitter
    if retry_after is not None:
        return max(delay, retry_after)
    return delay


def _request_json_payload(
    url: str,
    *,
    headers: Mapping[str, str],
    expected_origin: tuple[str, str],
    host: str,
    provider_label: str,
    timeout: float = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    on_http_error: Callable[[HTTPError], None] | None = None,
    sleep: Callable[[float], None] | None = None,
) -> tuple[Any, Mapping[str, str]]:
    validate_page_url(url, expected_origin, host)
    sleep_fn = time.sleep if sleep is None else sleep
    attempts = max(0, max_retries) + 1

    for attempt in range(attempts):
        request = Request(url, headers=dict(headers), method="GET")
        retry_after: float | None = None
        reason_label: str

        try:
            with urlopen(request, timeout=timeout) as response:
                status = response.getcode()
                if status != HTTPStatus.OK:
                    raise ProviderError(
                        f"Unexpected HTTP {status} from {provider_label} API: {url}"
                    )
                body = response.read().decode("utf-8")
                resp_headers = response.headers
            break
        except HTTPError as exc:
            is_retryable = exc.code in RETRYABLE_STATUS_CODES
            if is_retryable and attempt + 1 < attempts:
                header_val = exc.headers.get("Retry-After") if exc.headers is not None else None
                retry_after = parse_retry_after(header_val)
                reason_label = f"HTTP {exc.code}"
            else:
                if on_http_error is not None:
                    on_http_error(exc)
                detail = _extract_http_error_detail(exc)
                raise ProviderError(
                    f"{provider_label} API HTTP {exc.code} for {host}{detail}"
                ) from exc
        except URLError as exc:
            if attempt + 1 >= attempts:
                raise ProviderError(f"Network error connecting to {host}: {exc.reason}") from exc
            reason_label = f"network error ({exc.reason})"
        except TimeoutError as exc:
            if attempt + 1 >= attempts:
                raise ProviderError(f"Request timed out for {host}: {url}") from exc
            reason_label = "timeout"
        except (HTTPException, OSError) as exc:
            if attempt + 1 >= attempts:
                raise ProviderError(f"HTTP connection error for {host}: {exc}") from exc
            reason_label = f"connection error ({exc})"
        except UnicodeDecodeError as exc:
            raise ProviderError(f"Invalid UTF-8 response from {host}: {exc}") from exc

        delay = _compute_retry_delay(attempt, retry_backoff, retry_after=retry_after)
        _LOGGER.debug(
            "Retrying %s request to %s (%s), attempt %d/%d in %.2fs",
            provider_label,
            host,
            reason_label,
            attempt + 1,
            attempts - 1,
            delay,
        )
        sleep_fn(delay)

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
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    on_http_error: Callable[[HTTPError], None] | None = None,
    sleep: Callable[[float], None] | None = None,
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
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        on_http_error=on_http_error,
        sleep=sleep,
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
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    item_label: str = "repository",
    on_http_error: Callable[[HTTPError], None] | None = None,
    sleep: Callable[[float], None] | None = None,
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
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        on_http_error=on_http_error,
        sleep=sleep,
    )
    if not isinstance(payload, list):
        raise ProviderError(f"Expected JSON array from {host}, got {type(payload).__name__}")

    items: list[dict[str, Any]] = []
    for entry in payload:
        if not isinstance(entry, dict):
            raise ProviderError(f"Expected JSON object inside {item_label} list")
        items.append(entry)

    return items, resp_headers
