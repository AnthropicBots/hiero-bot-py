from __future__ import annotations

from collections.abc import Collection

from app.vcs.types import RepositoryRef


class VcsError(Exception):
    """Base class for version-control integration errors."""


class CapabilityMismatchError(VcsError):
    """A forge does not provide a requested capability."""

    def __init__(
        self,
        *,
        forge: str,
        capability: str,
        repo: RepositoryRef | None = None,
    ) -> None:
        self.forge = forge
        self.capability = capability
        self.repo = repo

        repo_context = f" for repository '{repo.full_name}'" if repo else ""
        super().__init__(
            f"Forge '{forge}' does not support capability '{capability}'{repo_context}."
        )


class UnsupportedOperationError(CapabilityMismatchError):
    """An operation requires a capability the forge does not provide."""


def require_capability(
    capabilities: Collection[str],
    capability: str,
    *,
    forge: str,
    repo: RepositoryRef | None = None,
) -> None:
    """Raise when a forge's advertised capabilities omit the required one."""
    if isinstance(capabilities, str):
        raise TypeError(
            "capabilities must be a collection of capability identifiers, not a string"
        )

    if capability not in capabilities:
        raise UnsupportedOperationError(
            forge=forge,
            capability=capability,
            repo=repo,
        )
