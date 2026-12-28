from __future__ import annotations

from typing import Protocol

from app.vcs.auth import AuthContext
from app.vcs.errors import VcsError
from app.vcs.protocols import VCSClient
from app.vcs.types import normalize_forge


class VCSClientFactory(Protocol):
    def __call__(self, auth: AuthContext) -> VCSClient: ...


class VCSClientRegistry:
    """Register forge client factories and manage the clients they create."""

    def __init__(self) -> None:
        self._factories: dict[str, VCSClientFactory] = {}
        self._clients: dict[int, VCSClient] = {}

    def register(self, forge: str, factory: VCSClientFactory) -> None:
        normalized_forge = normalize_forge(forge)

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
        client = self.factory_for(forge)(auth)
        client_id = id(client)

        if client_id in self._clients:
            raise ValueError(
                "A VCS client instance cannot be registered more than once"
            )

        self._clients[client_id] = client
        return client

    async def dispose(self) -> None:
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
