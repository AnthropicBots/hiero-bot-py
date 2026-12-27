from __future__ import annotations

<<<<<<< HEAD
import asyncio
import inspect
import threading
from typing import Protocol, cast

from app.vcs.auth import AuthContext
from app.vcs.errors import VcsError
from app.vcs.protocols import VCSClient
from app.vcs.types import normalize_forge


class VCSClientFactory(Protocol):
    def __call__(self, auth: AuthContext) -> VCSClient: ...


class _Closable(Protocol):
    def close(self) -> object: ...


class VCSClientRegistry:
    """Register forge client factories and manage their client lifecycle."""

    def __init__(self) -> None:
        self._factories: dict[str, VCSClientFactory] = {}
        self._clients: dict[int, VCSClient] = {}
        self._rejected_clients: dict[int, object] = {}
        self._disposed = False
        self._state_lock = threading.RLock()
        self._dispose_lock = asyncio.Lock()

    def _require_active(self) -> None:
        if self._disposed:
            raise RuntimeError("VCS client registry has been disposed")

    def register(self, forge: str, factory: VCSClientFactory) -> None:
        normalized_forge = normalize_forge(forge)

        if not callable(factory):
            raise TypeError("VCS client factory must be callable")

        with self._state_lock:
            self._require_active()

            if normalized_forge in self._factories:
                raise ValueError(
                    f"A VCS client factory is already registered for {normalized_forge!r}"
                )

            self._factories[normalized_forge] = factory

    def factory_for(self, forge: str) -> VCSClientFactory:
        normalized_forge = normalize_forge(forge)

        with self._state_lock:
            try:
                return self._factories[normalized_forge]
            except KeyError:
                raise VcsError(
                    f"No VCS client factory is registered for {normalized_forge!r}"
                ) from None

    def create_client(self, forge: str, auth: AuthContext) -> VCSClient:
        if not isinstance(auth, AuthContext):
            raise TypeError("auth must be an AuthContext")

        normalized_forge = normalize_forge(forge)

        # Factory execution and ownership registration must be atomic
        # with respect to disposal.
        with self._state_lock:
            self._require_active()
            client = self.factory_for(normalized_forge)(auth)

            if not isinstance(client, VCSClient):
                close = getattr(client, "close", None)

                # Retain resource-owning invalid results so dispose()
                # can clean them up even though creation is rejected.
                if callable(close):
                    client_id = id(client)

                    if (
                        client_id not in self._clients
                        and client_id not in self._rejected_clients
                    ):
                        self._rejected_clients[client_id] = client

                raise TypeError(
                    "VCS client factory must return an object implementing VCSClient"
                )

            if not callable(client.close):
                raise TypeError("VCS client must expose a callable close method")

            client_id = id(client)

            if (
                client_id in self._clients
                or client_id in self._rejected_clients
            ):
                raise ValueError(
                    "A VCS client instance cannot be registered more than once"
                )

            # Retain ownership before forge validation so rejected clients
            # can still be closed during disposal.
            self._rejected_clients[client_id] = client

            client_forge = client.forge
            if not isinstance(client_forge, str):
                raise TypeError("VCS client must expose a string forge identity")

            normalized_client_forge = normalize_forge(client_forge)
            if normalized_client_forge != normalized_forge:
                raise ValueError(
                    f"VCS client forge mismatch: requested {normalized_forge!r}, "
                    f"received {normalized_client_forge!r}"
                )

            # The client is valid. Move it from rejected ownership
            # into the active client registry.
            self._rejected_clients.pop(client_id)
            self._clients[client_id] = client

            return client

    def _begin_disposal(self) -> tuple[tuple[int, object], ...]:
        """Atomically prevent new clients and snapshot owned clients."""
        with self._state_lock:
            self._disposed = True

            return (*self._clients.items(), *self._rejected_clients.items())

    async def dispose(self) -> None:
        # Serialize disposal so concurrent callers cannot close the same
        # client instance more than once at the same time.
        async with self._dispose_lock:
            # Waiting for a synchronous factory must not block the event loop.
            clients = await asyncio.to_thread(self._begin_disposal)
            failures: list[Exception] = []

            for client_id, client in clients:
                try:
                    close = cast(_Closable, client).close
                    result = close()

                    if inspect.isawaitable(result):
                        await result

                except Exception as exc:
                    failures.append(exc)
                else:
                    with self._state_lock:
                        self._clients.pop(client_id, None)
                        self._rejected_clients.pop(client_id, None)

            if len(failures) == 1:
                raise failures[0]

            if failures:
                raise ExceptionGroup(
                    "Multiple VCS clients failed to close",
                    failures,
                )
=======
from app.vcs.base import VCSClient
from app.vcs.github import GitHubClient

FORGES: dict[str, type[VCSClient]] = {
    "github": GitHubClient,
}


def build_vcs_client(forge: str = "github") -> VCSClient:
    """Construct the VCS client for the selected forge."""
    forge = (forge or "github").lower()
    client_cls = FORGES.get(forge)
    if client_cls is None:
        raise ValueError(
            f"Unknown VCS forge {forge!r}. "
            f"Supported: {', '.join(sorted(FORGES))}."
        )
    return client_cls()
>>>>>>> 4acc60a (refactor: add VCS abstraction layer and registry (#70))
