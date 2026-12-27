<<<<<<< HEAD
import asyncio
import threading
from datetime import UTC, datetime
from types import MappingProxyType

import pytest

from app.github.client import GitHubClient
from app.vcs.auth import AuthContext, ContributorIdentity
from app.vcs.errors import VcsError
from app.vcs.registry import VCSClientRegistry


class TrackedClient(GitHubClient):
    forge = "forge"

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


def test_contributor_identity_normalizes_forge_name() -> None:
    identity = ContributorIdentity(
        forge="GitHub.COM",
        account_id="user-1",
    )

    assert identity.forge == "github.com"
    assert identity.canonical_key == "github.com:user-1"


@pytest.mark.parametrize(
    "forge",
    [
        "",
        " ",
        " github.com",
        "github.com ",
        "github com",
        "github/com",
        "github\\com",
        "github:com",
    ],
)
def test_contributor_identity_rejects_invalid_forge(forge: str) -> None:
    with pytest.raises(ValueError):
        ContributorIdentity(forge=forge, account_id="user-1")


def test_contributor_identity_rejects_non_string_account_id() -> None:
    with pytest.raises(TypeError, match="account_id must be a string"):
        ContributorIdentity(
            forge="github.com",
            account_id=123,  # type: ignore[arg-type]
        )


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


async def test_registry_rejects_registering_same_client_instance_twice() -> None:
    registry = VCSClientRegistry()
    client = TrackedClient()

    def factory(auth: AuthContext) -> TrackedClient:
        assert isinstance(auth, AuthContext)
        return client

    registry.register("forge", factory)

    assert registry.create_client("forge", AuthContext()) is client

    with pytest.raises(
        ValueError,
        match="A VCS client instance cannot be registered more than once",
    ):
        registry.create_client("forge", AuthContext())

    await registry.dispose()

    assert client.close_calls == 1


async def test_registry_rejects_client_from_different_forge() -> None:
    registry = VCSClientRegistry()

    class GitHubTrackedClient(TrackedClient):
        forge = "github.com"

    client = GitHubTrackedClient()

    def factory(auth: AuthContext) -> GitHubTrackedClient:
        assert isinstance(auth, AuthContext)
        return client

    registry.register("gitlab.com", factory)

    with pytest.raises(
        ValueError,
        match="VCS client forge mismatch",
    ):
        registry.create_client("gitlab.com", AuthContext())

    # The rejected client remains owned by the registry and is closed.
    await registry.dispose()
    assert client.close_calls == 1


async def test_registry_recovers_after_rejected_forge_client() -> None:
    registry = VCSClientRegistry()

    class GitHubTrackedClient(TrackedClient):
        forge = "github.com"

    class GitLabTrackedClient(TrackedClient):
        forge = "gitlab.com"

    rejected_client = GitHubTrackedClient()
    accepted_client = GitLabTrackedClient()
    clients: list[TrackedClient] = [rejected_client, accepted_client]

    def factory(auth: AuthContext) -> TrackedClient:
        assert isinstance(auth, AuthContext)
        return clients.pop(0)

    registry.register("gitlab.com", factory)

    with pytest.raises(
        ValueError,
        match="VCS client forge mismatch",
    ):
        registry.create_client("gitlab.com", AuthContext())

    assert registry.create_client("gitlab.com", AuthContext()) is accepted_client

    await registry.dispose()

    assert rejected_client.close_calls == 1
    assert accepted_client.close_calls == 1


async def test_registry_rejects_reusing_rejected_client_instance() -> None:
    registry = VCSClientRegistry()

    class GitHubTrackedClient(TrackedClient):
        forge = "github.com"

    rejected_client = GitHubTrackedClient()

    def factory(auth: AuthContext) -> GitHubTrackedClient:
        assert isinstance(auth, AuthContext)
        return rejected_client

    registry.register("gitlab.com", factory)

    with pytest.raises(
        ValueError,
        match="VCS client forge mismatch",
    ):
        registry.create_client("gitlab.com", AuthContext())

    with pytest.raises(
        ValueError,
        match="A VCS client instance cannot be registered more than once",
    ):
        registry.create_client("gitlab.com", AuthContext())

    await registry.dispose()

    assert rejected_client.close_calls == 1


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


def test_registry_rejects_non_callable_factory() -> None:
    registry = VCSClientRegistry()

    with pytest.raises(
        TypeError,
        match="VCS client factory must be callable",
    ):
        registry.register("github.com", None)  # type: ignore[arg-type]

    with pytest.raises(
        VcsError,
        match="No VCS client factory",
    ):
        registry.factory_for("github.com")


def test_registry_rejects_invalid_auth_context() -> None:
    registry = VCSClientRegistry()

    registry.register("forge", lambda auth: TrackedClient())

    with pytest.raises(TypeError, match="auth must be an AuthContext"):
        registry.create_client("forge", None)  # type: ignore[arg-type]


async def test_registry_rejects_registration_after_disposal() -> None:
    registry = VCSClientRegistry()

    await registry.dispose()

    with pytest.raises(RuntimeError, match="has been disposed"):
        registry.register("forge", lambda auth: TrackedClient())


async def test_registry_rejects_client_creation_after_disposal() -> None:
    registry = VCSClientRegistry()
    registry.register("forge", lambda auth: TrackedClient())

    await registry.dispose()

    with pytest.raises(RuntimeError, match="has been disposed"):
        registry.create_client("forge", AuthContext())


async def test_registry_can_retry_disposal_after_failed_close() -> None:
    registry = VCSClientRegistry()

    class RetryClient(TrackedClient):
        def __init__(self) -> None:
            super().__init__()
            self.fail_first_close = True

        async def close(self) -> None:
            self.close_calls += 1
            if self.fail_first_close:
                self.fail_first_close = False
                raise RuntimeError("temporary close failure")

    client = RetryClient()
    registry.register("forge", lambda auth: client)
    registry.create_client("forge", AuthContext())

    with pytest.raises(RuntimeError, match="temporary close failure"):
        await registry.dispose()

    # The registry is terminal, but disposal can retry failed cleanup.
    with pytest.raises(RuntimeError, match="has been disposed"):
        registry.create_client("forge", AuthContext())

    await registry.dispose()

    assert client.close_calls == 2


async def test_registry_can_retry_disposal_after_cancelled_close() -> None:
    registry = VCSClientRegistry()
    close_started = asyncio.Event()

    class CancelledCloseClient(TrackedClient):
        async def close(self) -> None:
            self.close_calls += 1

            if self.close_calls == 1:
                close_started.set()
                await asyncio.Event().wait()

    client = CancelledCloseClient()
    registry.register("forge", lambda auth: client)
    registry.create_client("forge", AuthContext())

    disposal_task = asyncio.create_task(registry.dispose())

    await close_started.wait()

    disposal_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await disposal_task

    assert client.close_calls == 1

    # Cancellation must not discard ownership of the client.
    # A subsequent disposal retries the failed cleanup.
    await registry.dispose()

    assert client.close_calls == 2


async def test_registry_serializes_concurrent_disposal_calls() -> None:
    registry = VCSClientRegistry()
    close_started = asyncio.Event()
    allow_close = asyncio.Event()

    class BlockingClient(TrackedClient):
        async def close(self) -> None:
            self.close_calls += 1
            close_started.set()
            await allow_close.wait()

    client = BlockingClient()
    registry.register("forge", lambda auth: client)
    registry.create_client("forge", AuthContext())

    first_disposal = asyncio.create_task(registry.dispose())

    await close_started.wait()

    second_disposal = asyncio.create_task(registry.dispose())

    # Give the second disposal task an opportunity to start.
    await asyncio.sleep(0)

    # The second call must wait for the first call to finish.
    assert client.close_calls == 1

    allow_close.set()

    await asyncio.gather(first_disposal, second_disposal)

    # The client must only have been closed once.
    assert client.close_calls == 1


async def test_registry_disposal_waits_for_in_progress_client_creation() -> None:
    registry = VCSClientRegistry()
    factory_started = threading.Event()
    allow_factory_to_finish = threading.Event()
    client = TrackedClient()

    def blocking_factory(auth: AuthContext) -> TrackedClient:
        assert isinstance(auth, AuthContext)
        factory_started.set()

        if not allow_factory_to_finish.wait(timeout=5):
            raise TimeoutError("test did not release the client factory")

        return client

    registry.register("forge", blocking_factory)

    creation_task = asyncio.create_task(
        asyncio.to_thread(registry.create_client, "forge", AuthContext())
    )

    assert await asyncio.to_thread(factory_started.wait, 5)

    disposal_task = asyncio.create_task(registry.dispose())

    # Allow disposal to begin while the factory still owns the state lock.
    await asyncio.sleep(0)

    allow_factory_to_finish.set()

    created_client = await creation_task
    await disposal_task

    assert created_client is client
    assert client.close_calls == 1

    with pytest.raises(RuntimeError, match="has been disposed"):
        registry.create_client("forge", AuthContext())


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
        def __init__(self) -> None:
            super().__init__()
            self.forge = "failing"

        async def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError("close failed")

    def failing_factory(auth: AuthContext) -> FailingClient:
        client = FailingClient()
        clients.append(client)
        return client

    def working_factory(auth: AuthContext) -> TrackedClient:
        client = TrackedClient()
        client.forge = "working"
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


async def test_registry_preserves_all_client_close_failures() -> None:
    registry = VCSClientRegistry()
    clients: list[TrackedClient] = []

    class FailingClient(TrackedClient):
        def __init__(self, message: str, forge: str) -> None:
            super().__init__()
            self.message = message
            self.forge = forge

        async def close(self) -> None:
            self.close_calls += 1
            raise RuntimeError(self.message)

    def first_factory(auth: AuthContext) -> FailingClient:
        client = FailingClient("first close failed", "first")
        clients.append(client)
        return client

    def second_factory(auth: AuthContext) -> FailingClient:
        client = FailingClient("second close failed", "second")
        clients.append(client)
        return client

    registry.register("first", first_factory)
    registry.register("second", second_factory)

    registry.create_client("first", AuthContext())
    registry.create_client("second", AuthContext())

    with pytest.raises(ExceptionGroup) as exc_info:
        await registry.dispose()

    assert len(exc_info.value.exceptions) == 2
    assert str(exc_info.value.exceptions[0]) == "first close failed"
    assert str(exc_info.value.exceptions[1]) == "second close failed"

    assert clients[0].close_calls == 1
    assert clients[1].close_calls == 1


@pytest.mark.parametrize(
    "value",
    [
        [],
        {},
        {"nested": "value"},
        {"items": ["token"]},
        {"items": {"token"}},
        object(),
    ],
)
def test_auth_context_rejects_mutable_or_unsupported_credential_values(
    value: object,
) -> None:
    with pytest.raises(TypeError, match="immutable scalar"):
        AuthContext(credentials={"access_key": value})  # type: ignore[dict-item]


def test_auth_context_rejects_non_string_credential_keys() -> None:
    with pytest.raises(TypeError, match="credential keys must be strings"):
        AuthContext(credentials={1: "token"})  # type: ignore[dict-item]


def test_auth_context_rejects_non_mapping_credentials() -> None:
    with pytest.raises(TypeError, match="credentials must be a mapping"):
        AuthContext(credentials=["token"])  # type: ignore[arg-type]


def test_auth_context_accepts_immutable_credential_values() -> None:
    context = AuthContext(
        credentials={
            "token": "secret",
            "version": 1,
            "enabled": True,
            "binary": b"secret",
            "optional": None,
        }
    )

    assert context.credentials["token"] == "secret"
    assert context.credentials["version"] == 1
    assert context.credentials["enabled"] is True
    assert context.credentials["binary"] == b"secret"
    assert context.credentials["optional"] is None


@pytest.mark.parametrize(
    "username",
    [
        "",
        " ",
        " contributor",
        "contributor ",
    ],
)
def test_contributor_identity_rejects_invalid_username(username: str) -> None:
    with pytest.raises(ValueError, match="username must be non-empty and trimmed"):
        ContributorIdentity(
            forge="github.com",
            account_id="user-1",
            username=username,
        )


def test_contributor_identity_rejects_non_string_username() -> None:
    with pytest.raises(TypeError, match="username must be a string or None"):
        ContributorIdentity(
            forge="github.com",
            account_id="user-1",
            username=123,  # type: ignore[arg-type]
        )


def test_contributor_identity_accepts_optional_username() -> None:
    identity_without_username = ContributorIdentity(
        forge="github.com",
        account_id="user-1",
    )
    identity_with_username = ContributorIdentity(
        forge="github.com",
        account_id="user-2",
        username="contributor",
    )

    assert identity_without_username.username is None
    assert identity_with_username.username == "contributor"


@pytest.mark.parametrize(
    "principal",
    [
        "",
        " ",
        " service",
        "service ",
    ],
)
def test_auth_context_rejects_invalid_principal(principal: str) -> None:
    with pytest.raises(ValueError, match="principal must be non-empty and trimmed"):
        AuthContext(principal=principal)


def test_auth_context_rejects_non_string_principal() -> None:
    with pytest.raises(TypeError, match="principal must be a string or None"):
        AuthContext(principal=123)  # type: ignore[arg-type]


def test_auth_context_accepts_optional_principal() -> None:
    assert AuthContext().principal is None
    assert AuthContext(principal="service").principal == "service"


def test_auth_context_accepts_timezone_aware_expiration() -> None:
    expires_at = datetime(2027, 1, 1, tzinfo=UTC)

    context = AuthContext(expires_at=expires_at)

    assert context.expires_at == expires_at


def test_auth_context_accepts_missing_expiration() -> None:
    assert AuthContext().expires_at is None


def test_auth_context_rejects_naive_expiration() -> None:
    with pytest.raises(ValueError, match="expires_at must be timezone-aware"):
        AuthContext(expires_at=datetime.fromisoformat("2027-01-01"))


def test_auth_context_rejects_non_datetime_expiration() -> None:
    with pytest.raises(TypeError, match="expires_at must be a datetime or None"):
        AuthContext(expires_at="2027-01-01")  # type: ignore[arg-type]


async def test_registry_cleans_up_invalid_factory_result() -> None:
    registry = VCSClientRegistry()

    class InvalidClosable:
        def __init__(self) -> None:
            self.close_calls = 0

        async def close(self) -> None:
            self.close_calls += 1

    invalid_client = InvalidClosable()

    def factory(auth: AuthContext) -> InvalidClosable:
        assert isinstance(auth, AuthContext)
        return invalid_client

    registry.register("forge", factory)

    with pytest.raises(
        TypeError,
        match="VCS client factory must return an object implementing VCSClient",
    ):
        registry.create_client("forge", AuthContext())

    await registry.dispose()

    assert invalid_client.close_calls == 1
=======
import pytest

from app.vcs import VCSClient
from app.vcs.github import GitHubClient
from app.vcs.registry import FORGES, build_vcs_client


def test_build_vcs_client_defaults_to_github(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeGitHubClient:
        pass

    monkeypatch.setitem(FORGES, "github", FakeGitHubClient)

    assert isinstance(build_vcs_client(), FakeGitHubClient)
    assert isinstance(build_vcs_client("GitHub"), FakeGitHubClient)


def test_build_vcs_client_rejects_unknown_forge() -> None:
    with pytest.raises(ValueError, match="Unknown VCS forge"):
        build_vcs_client("unknown")


def test_vcs_package_exports() -> None:
    assert FORGES["github"] is GitHubClient
    assert issubclass(GitHubClient, VCSClient)
>>>>>>> 4acc60a (refactor: add VCS abstraction layer and registry (#70))
