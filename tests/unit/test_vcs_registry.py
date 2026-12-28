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


async def test_registry_normalizes_forge_names() -> None:
    registry = VCSClientRegistry()

    def factory(auth: AuthContext) -> TrackedClient:
        assert isinstance(auth, AuthContext)
        return TrackedClient()

    registry.register("GitHub.COM", factory)

    assert registry.factory_for("github.com") is factory
    assert registry.factory_for("GITHUB.COM") is factory

    with pytest.raises(ValueError, match="already registered"):
        registry.register("github.com", factory)


@pytest.mark.parametrize(
    "forge",
    [
        "",
        " github.com",
        "github.com ",
        "github com",
        "github/com",
        "github\\com",
        "github:com",
    ],
)
def test_registry_rejects_invalid_forge_names(forge: str) -> None:
    registry = VCSClientRegistry()

    with pytest.raises(ValueError):
        registry.register(forge, lambda auth: TrackedClient())


async def test_registry_disposes_remaining_clients_after_failure() -> None:
    registry = VCSClientRegistry()
    clients: list[TrackedClient] = []

    class FailingClient(TrackedClient):
        async def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("close failed")

    def failing_factory(auth: AuthContext) -> FailingClient:
        client = FailingClient()
        clients.append(client)
        return client

    def working_factory(auth: AuthContext) -> TrackedClient:
        client = TrackedClient()
        clients.append(client)
        return client

    registry.register("failing", failing_factory)
    registry.register("working", working_factory)

    registry.create_client("failing", AuthContext())
    registry.create_client("working", AuthContext())

    with pytest.raises(RuntimeError, match="close failed"):
        await registry.dispose()

    assert clients[0].close_calls == 1
    assert clients[1].close_calls == 1

    # A subsequent disposal retries only the client whose cleanup failed.
    with pytest.raises(RuntimeError, match="close failed"):
        await registry.dispose()

    assert clients[0].close_calls == 2
    assert clients[1].close_calls == 1
