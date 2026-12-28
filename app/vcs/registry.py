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

    @staticmethod
    def _normalize_forge(forge: str) -> str:
        if not isinstance(forge, str):
            raise TypeError("forge must be a string")
        if not forge or forge != forge.strip():
            raise ValueError("forge must be non-empty and trimmed")

        normalized = forge.casefold()

        if any(char.isspace() for char in normalized):
            raise ValueError("forge must not contain whitespace")
        if any(char in normalized for char in ("/", "\\", ":")):
            raise ValueError("forge must identify one instance")

        return normalized

    def register(self, forge: str, factory: VCSClientFactory) -> None:
        normalized_forge = self._normalize_forge(forge)

        if normalized_forge in self._factories:
            raise ValueError(
                f"A VCS client factory is already registered for {normalized_forge!r}"
            )

        self._factories[normalized_forge] = factory

    def factory_for(self, forge: str) -> VCSClientFactory:
        normalized_forge = self._normalize_forge(forge)

        try:
            return self._factories[normalized_forge]
        except KeyError:
            raise VcsError(
                f"No VCS client factory is registered for {normalized_forge!r}"
            ) from None

    def create_client(self, forge: str, auth: AuthContext) -> VCSClient:
        client = self.factory_for(forge)(auth)
        self._clients[id(client)] = client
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

        if failures:
            raise failures[0]
