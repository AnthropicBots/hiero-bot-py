from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from app.vcs.constants import MAX_PAGES


@runtime_checkable
class InstallationsCapability(Protocol):
    """Provider-specific installation management operations.

    Installation identifiers and returned payloads depend on the provider.
    """

    async def list_installations(self) -> list[dict[str, Any]]: ...

    async def list_installation_repos(
        self,
        installation_id: int,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class PaginationCapability(Protocol):
    """Provider-specific low-level pagination facility.

    Paths, installation identifiers, and extraction keys are transport-specific.
    Common VCS consumers should prefer normalized operation capabilities.
    """

    async def paginate(
        self,
        path: str,
        installation_id: int,
        *,
        params: dict[str, Any] | None = None,
        per_page: int = 100,
        max_pages: int = MAX_PAGES,
        extract: str | None = None,
        require_complete: bool = False,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class RawApiCapability(Protocol):
    """Provider-specific raw API escape hatch."""

    async def request(
        self,
        method: str,
        path: str,
        installation_id: int,
        **kwargs: Any,
    ) -> Any: ...

    async def get(
        self,
        path: str,
        installation_id: int,
        **kwargs: Any,
    ) -> Any: ...

    async def post(
        self,
        path: str,
        installation_id: int,
        **kwargs: Any,
    ) -> Any: ...
