from types import MappingProxyType

import pytest

from app.github.client import GitHubClient
from app.vcs.auth import AuthContext, ContributorIdentity
from app.vcs.errors import VcsError
from app.vcs.registry import VCSClientRegistry


class TrackedClient(GitHubClient):
    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


def test_auth_context_hides_and_freezes_credentials() -> None:
    source_credentials = {"access_key": "sensitive-value"}
    context = AuthContext(credentials=source_credentials)
    source_credentials["access_key"] = "changed"

    assert context.credentials["access_key"] == "sensitive-value"
    assert "sensitive-value" not in repr(context)
    assert isinstance(context.credentials, MappingProxyType)


def test_contributor_identity_has_forge_qualified_key() -> None:
    identity = ContributorIdentity(
        forge="forge",
        account_id="user-1",
        username="contributor",
    )

    assert identity.canonical_key == "forge:user-1"


async def test_registry_registers_looks_up_creates_and_disposes_clients() -> None:
    registry = VCSClientRegistry()
    created: list[TrackedClient] = []

    def factory(auth: AuthContext) -> TrackedClient:
        assert auth.principal == "service"
        client = TrackedClient()
        created.append(client)
        return client

    registry.register("forge", factory)
    assert registry.factory_for("forge") is factory
    client = registry.create_client("forge", AuthContext(principal="service"))
    assert client is created[0]

    await registry.dispose()
    assert created[0].close_calls == 1


def test_registry_rejects_duplicate_and_unknown_forges() -> None:
    registry = VCSClientRegistry()

    def factory(auth: AuthContext) -> TrackedClient:
        assert isinstance(auth, AuthContext)
        return TrackedClient()

    registry.register("forge", factory)

    with pytest.raises(ValueError, match="already registered"):
        registry.register("forge", factory)
    with pytest.raises(VcsError, match="No VCS client factory"):
        registry.factory_for("unknown")
