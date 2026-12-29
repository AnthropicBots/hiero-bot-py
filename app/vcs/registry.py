from __future__ import annotations

import asyncio
from typing import Protocol

from app.vcs.auth import AuthContext
from app.vcs.errors import VcsError
from app.vcs.protocols import VCSClient
from app.vcs.types import normalize_forge


class VCSClientFactory(Protocol):
    def __call__(self, auth: AuthContext) -> VCSClient: ...


class VCSClientRegistry:
    """Register forge client factories and manage their client lifecycle."""

    def __init__(self) -> None:
        self._factories: dict[str, VCSClientFactory] = {}
        self._clients: dict[int, VCSClient] = {}
        self._disposed = False
        self._dispose_lock = asyncio.Lock()

    def _require_active(self) -> None:
        if self._disposed:
            raise RuntimeError("VCS client registry has been disposed")

    def register(self, forge: str, factory: VCSClientFactory) -> None:
        self._require_active()
        normalized_forge = normalize_forge(forge)

        if not callable(factory):
            raise TypeError("VCS client factory must be callable")

        if normalized_forge in self._factories:
            raise ValueError(
                f"A VCS client factory is already registered for {normalized_forge!r}"
            )

        self._factories[normalized_forge] = factory

    def factory_for(self, forge: str) -> VCSClientFactory:
        normalized_forge = normalize_forge(forge)

        try:
            return self._factories[normalized_forge]
        except KeyError:
            raise VcsError(
                f"No VCS client factory is registered for {normalized_forge!r}"
            ) from None

    def create_client(self, forge: str, auth: AuthContext) -> VCSClient:
        self._require_active()

        if not isinstance(auth, AuthContext):
            raise TypeError("auth must be an AuthContext")

        normalized_forge = normalize_forge(forge)
        client = self.factory_for(normalized_forge)(auth)

        if not isinstance(client, VCSClient):
            raise TypeError(
                "VCS client factory must return an object implementing VCSClient"
            )

        if not callable(client.close):
            raise TypeError("VCS client must expose a callable close method")

        client_id = id(client)

        if client_id in self._clients:
            raise ValueError(
                "A VCS client instance cannot be registered more than once"
            )

        # Retain ownership before forge validation so rejected clients
        # can still be closed during disposal.
        self._clients[client_id] = client

        client_forge = client.forge
        if not isinstance(client_forge, str):
            raise TypeError("VCS client must expose a string forge identity")

        normalized_client_forge = normalize_forge(client_forge)
        if normalized_client_forge != normalized_forge:
            raise ValueError(
                f"VCS client forge mismatch: requested {normalized_forge!r}, "
                f"received {normalized_client_forge!r}"
            )

        return client

    async def dispose(self) -> None:
        # Serialize disposal so concurrent callers cannot close the same
        # client instance more than once at the same time.
        async with self._dispose_lock:
            # Disposal is terminal for new registrations and client creation.
            # Failed closes remain owned and can be retried by calling dispose().
            self._disposed = True
            failures: list[Exception] = []

            for client_id, client in tuple(self._clients.items()):
                try:
                    await client.close()
                except Exception as exc:
                    failures.append(exc)
                else:
                    del self._clients[client_id]

            if len(failures) == 1:
                raise failures[0]

            if failures:
                raise ExceptionGroup(
                    "Multiple VCS clients failed to close",
                    failures,
                )
