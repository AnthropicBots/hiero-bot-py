"""Compatibility exports for the GitHub client.

The implementation lives in ``app.vcs.github.client``. This module remains
until Phase 4 removes temporary compatibility paths.
"""

# asyncio and time are re-exported because callers patch them through this path.
import asyncio
import time

from app.vcs.constants import MAX_PAGES
from app.vcs.github.client import (
    GITHUB_API,
    MAX_RETRY_WAIT_SECONDS,
    STANDARD_REPOSITORY_ROLES,
    GitHubClient,
    GitHubPrivateKeyError,
    _normalize_private_key,
)

__all__ = [
    "GITHUB_API",
    "MAX_PAGES",
    "MAX_RETRY_WAIT_SECONDS",
    "STANDARD_REPOSITORY_ROLES",
    "GitHubClient",
    "GitHubPrivateKeyError",
    "_normalize_private_key",
    "asyncio",
    "time",
]
