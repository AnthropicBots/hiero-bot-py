"""Forge-aware configuration, caching and legacy compatibility."""

from __future__ import annotations

import base64
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import ValidationError

from app.config.loader import ConfigLoader
from app.config.schema import RepoConfig
from app.github.client import GitHubClient
from app.vcs.errors import (
    VcsAuthenticationError,
    VcsError,
    VcsNotFoundError,
    VcsPermissionError,
    VcsTransportError,
)
from app.vcs.types import RepositoryRef


def _encoded(repo: str) -> str:
    return base64.b64encode(f'repo: "{repo}"\n'.encode()).decode()


@pytest.mark.parametrize(
    "repo", ["hiero/sdk", "github:hiero/sdk", "GitHub.com:hiero/sdk"]
)
def test_repo_accepts_optional_github_prefix(repo) -> None:
    config = RepoConfig.model_validate({"repo": repo})
    assert config.repo == repo
    assert config.forge == "github.com"
    assert config.repo_full_name == "hiero/sdk"


@pytest.mark.parametrize("repo", ["gitlab:hiero/sdk", ":hiero/sdk", "a:b:c/d"])
def test_repo_rejects_unsupported_or_malformed_prefix(repo) -> None:
    with pytest.raises(ValidationError):
        RepoConfig.model_validate({"repo": repo})


async def test_each_forge_is_loaded_cached_and_invalidated_separately() -> None:
    github, other = AsyncMock(), AsyncMock()
    github.get_file_content.return_value = _encoded("hiero/sdk")
    other.get_file_content.return_value = _encoded("hiero/sdk")
    loader = ConfigLoader(github, providers={"example.org": other})

    for _ in range(2):
        await loader.load("hiero", "sdk", 7)
        await loader.load("hiero", "sdk", forge="example.org")

    github.get_file_content.assert_awaited_once_with(
        "hiero", "sdk", ".github/hiero-bot.yml", 7
    )
    other.get_file_content.assert_awaited_once_with(
        RepositoryRef("example.org", "hiero", "sdk"), ".github/hiero-bot.yml"
    )

    loader.invalidate("hiero", "sdk", forge="example.org")
    await loader.load("hiero", "sdk", 7, forge="github")
    await loader.load("hiero", "sdk", forge="example.org")

    assert github.get_file_content.await_count == 1
    assert other.get_file_content.await_count == 2


async def test_unconfigured_forge_never_falls_back_to_github() -> None:
    github = AsyncMock()
    loader = ConfigLoader(github)

    with pytest.raises(VcsError):
        await loader.load("hiero", "sdk", forge="gitlab.com")

    github.get_file_content.assert_not_awaited()


async def test_legacy_sleep_patch_path_reaches_the_transport() -> None:
    answers = [httpx.Response(502), httpx.Response(200, json={"ok": True})]
    client = GitHubClient()
    await client._http.aclose()
    client._http = httpx.AsyncClient(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(lambda request: answers.pop(0)),
    )
    client._installation_tokens[7] = ("token", 9e12)

    with patch("app.github.client.asyncio.sleep", new=AsyncMock()) as sleep:
        assert await client.get("/x", 7) == {"ok": True}

    sleep.assert_awaited_once_with(1.0)
    await client.close()


def test_legacy_time_patch_path_reaches_the_transport() -> None:
    response = httpx.Response(
        429, headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1120"}
    )
    with patch("app.github.client.time.time", return_value=1000.0):
        assert GitHubClient._rate_limit_wait(response, secondary_limit=False) == 120


async def test_legacy_helpers_keep_their_tolerant_error_behavior() -> None:
    client = GitHubClient()
    with patch.object(client, "get", AsyncMock(side_effect=RuntimeError)):
        assert await client.list_team_members("hiero", "core", 7) == []
    with patch.object(client, "post", AsyncMock(side_effect=RuntimeError)):
        assert (
            await client.create_pr_review_comment(
                "hiero", "sdk", 1, "b", "a.py", 1, "abc", 7
            )
            is None
        )
    await client.close()


def _loader_raising(error: Exception) -> tuple[ConfigLoader, AsyncMock]:
    provider = AsyncMock()
    provider.get_file_content.side_effect = error
    return ConfigLoader(providers={"example.org": provider}), provider


async def test_provider_not_found_means_no_config_and_is_cached() -> None:
    loader, provider = _loader_raising(
        VcsNotFoundError("missing", forge="example.org", status_code=404)
    )

    assert await loader.load("hiero", "sdk", forge="example.org") is None
    assert await loader.load("hiero", "sdk", forge="example.org") is None
    provider.get_file_content.assert_awaited_once()


@pytest.mark.parametrize(
    "error", [VcsAuthenticationError, VcsPermissionError, VcsTransportError]
)
async def test_other_provider_failures_propagate_uncached(error) -> None:
    loader, provider = _loader_raising(error("no", forge="example.org"))

    for _ in range(2):
        with pytest.raises(error):
            await loader.load("hiero", "sdk", forge="example.org")
    assert provider.get_file_content.await_count == 2


async def test_loader_works_without_a_github_client() -> None:
    provider = AsyncMock()
    provider.get_file_content.return_value = _encoded("hiero/sdk")
    loader = ConfigLoader(providers={"example.org": provider})

    config = await loader.load("hiero", "sdk", forge="example.org")

    assert config is not None and config.repo == "hiero/sdk"
    with pytest.raises(VcsError):
        await loader.load("hiero", "sdk")


def test_loader_needs_some_provider() -> None:
    with pytest.raises(ValueError):
        ConfigLoader()


def test_nested_namespace_is_not_yet_accepted() -> None:
    with pytest.raises(ValidationError):
        RepoConfig.model_validate({"repo": "group/subgroup/repo"})
