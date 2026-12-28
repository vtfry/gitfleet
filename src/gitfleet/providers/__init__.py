"""Git hosting provider interfaces, implementations, and factory."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

from gitfleet.models import DEFAULT_MAX_RETRIES, DEFAULT_RETRY_BACKOFF, HostConfig
from gitfleet.providers.base import GitProvider, ProviderError
from gitfleet.providers.gitea import GiteaProvider
from gitfleet.providers.github import GitHubProvider
from gitfleet.providers.gitlab import GitLabProvider

__all__ = (
    "SUPPORTED_PROVIDERS",
    "GitHubProvider",
    "GitLabProvider",
    "GitProvider",
    "GiteaProvider",
    "ProviderError",
    "ProviderFactory",
    "create_provider",
)

ProviderFactory = Callable[[HostConfig], GitProvider]

_PROVIDER_REGISTRY: dict[str, ProviderFactory] = {
    "forgejo": GiteaProvider,
    "gitea": GiteaProvider,
    "github": GitHubProvider,
    "gitlab": GitLabProvider,
}

SUPPORTED_PROVIDERS: Final[frozenset[str]] = frozenset(_PROVIDER_REGISTRY)


def create_provider(
    host_cfg: HostConfig,
    *,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
) -> GitProvider:
    """Instantiate a GitProvider implementation matching host_cfg.provider.

    Raises:
        ProviderError: If host_cfg.provider is not registered in SUPPORTED_PROVIDERS.
    """
    provider_key = host_cfg.provider.strip().lower()
    factory = _PROVIDER_REGISTRY.get(provider_key)
    if factory is None:
        supported = ", ".join(sorted(_PROVIDER_REGISTRY))
        raise ProviderError(
            f"Unsupported provider '{host_cfg.provider}' for host '{host_cfg.host}'. "
            f"Supported providers: {supported}"
        )
    if factory in {GiteaProvider, GitHubProvider, GitLabProvider}:
        return factory(
            host_cfg,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
        )
    return factory(host_cfg)
