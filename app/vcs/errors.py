from __future__ import annotations

from collections.abc import Collection

from app.vcs.types import RepositoryRef, TeamRef, normalize_forge


class VcsError(Exception):
    """Base class for version-control integration errors."""


class ForgeMismatchError(VcsError):
    """A repository or team reference belongs to a different forge."""

    def __init__(
        self,
        *,
        client_forge: str,
        reference_forge: str,
    ) -> None:
        self.client_forge = client_forge
        self.reference_forge = reference_forge

        super().__init__(
            f"Forge mismatch: client serves {client_forge!r}, "
            f"but reference belongs to {reference_forge!r}"
        )


def require_forge_match(
    client_forge: str,
    reference: RepositoryRef | TeamRef,
) -> None:
    """Reject references that belong to a different forge instance."""
    normalized_client_forge = normalize_forge(client_forge)

    if not isinstance(reference, (RepositoryRef, TeamRef)):
        raise TypeError("reference must be a RepositoryRef or TeamRef")

    if normalized_client_forge != reference.forge:
        raise ForgeMismatchError(
            client_forge=normalized_client_forge,
            reference_forge=reference.forge,
        )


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
    """Require an exact advertised capability identifier.

    Normalized VCS capabilities use the ``resource.operation`` convention,
    such as ``issues.read`` and ``pull_requests.write``. Broad resource names
    such as ``issues`` are not aliases for operation-level identifiers.

    Capability checks use exact membership. Implementations must check the
    required capability before issuing the corresponding provider request.
    """
    if isinstance(capabilities, str):
        raise TypeError(
            "capabilities must be a collection of capability identifiers, not a string"
        )

    if not isinstance(capability, str):
        raise TypeError("capability must be a string")

    if not capability or capability != capability.strip():
        raise ValueError("capability must be non-empty and trimmed")

    if capability not in capabilities:
        raise UnsupportedOperationError(
            forge=forge,
            capability=capability,
            repo=repo,
        )
