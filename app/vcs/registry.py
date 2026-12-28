from __future__ import annotations

from typing import Protocol

from app.vcs.auth import AuthContext
from app.vcs.errors import VcsError
from app.vcs.protocols import VCSClient


class VCSClientFactory(Protocol):
    def __call__(self, auth: AuthContext) -> VCSClient: ...


class VCSClientRegistry:
    """Register forge client factories and manage the clients they create."""

    def __init__(self) -> None:
        self._factories: dict[str, VCSClientFactory] = {}
        self._clients: dict[int, VCSClient] = {}

    def register(self, forge: str, factory: VCSClientFactory) -> None:
        if not forge or forge != forge.strip() or ":" in forge:
            raise ValueError("forge must be non-empty, trimmed, and omit ':'")
        if forge in self._factories:
            raise ValueError(
                f"A VCS client factory is already registered for {forge!r}"
            )
        self._factories[forge] = factory

    def factory_for(self, forge: str) -> VCSClientFactory:
        try:
            return self._factories[forge]
        except KeyError:
            raise VcsError(
                f"No VCS client factory is registered for {forge!r}"
            ) from None

    def create_client(self, forge: str, auth: AuthContext) -> VCSClient:
        client = self.factory_for(forge)(auth)
        self._clients[id(client)] = client
        return client

    async def dispose(self) -> None:
        for client_id, client in tuple(self._clients.items()):
            await client.close()
            del self._clients[client_id]
