from __future__ import annotations

from collections.abc import Collection

from app.vcs.capabilities import (
    VCS_OPERATION_CAPABILITIES,
    VCS_OPERATION_SCOPES,
)
from app.vcs.types import RepositoryRef, TeamRef, normalize_forge


class VcsError(Exception):
    """Base class for version-control integration errors."""


class VcsProviderError(VcsError):
    """A provider request failed or returned something unusable."""

    def __init__(
        self,
        message: str,
        *,
        forge: str,
        status_code: int | None = None,
    ) -> None:
        self.forge = forge
        self.status_code = status_code
        super().__init__(message)


class VcsAuthenticationError(VcsProviderError):
    """Credentials are missing, invalid, expired or rejected."""


class VcsPermissionError(VcsProviderError):
    """The authenticated identity may not perform the operation."""


class VcsNotFoundError(VcsProviderError):
    """The resource does not exist or is hidden from this identity."""


class VcsRateLimitError(VcsProviderError):
    """The provider rate limit was hit and retries did not recover."""


class VcsTransportError(VcsProviderError):
    """The provider could not be reached."""


class VcsResponseError(VcsProviderError):
    """The provider returned an unexpected or incomplete response."""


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

    if not isinstance(capabilities, Collection):
        raise TypeError("capabilities must be a collection of capability identifiers")

    for advertised_capability in capabilities:
        if not isinstance(advertised_capability, str):
            raise TypeError("capability identifiers must be strings")

        if (
            not advertised_capability
            or advertised_capability != advertised_capability.strip()
        ):
            raise ValueError("capability identifiers must be non-empty and trimmed")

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


def require_operation_capability(
    capabilities: Collection[str],
    operation: str,
    *,
    forge: str,
    repository: RepositoryRef | None = None,
    team: TeamRef | None = None,
) -> None:
    """Enforce the canonical capability and forge scope for an operation."""
    if not isinstance(operation, str):
        raise TypeError("operation must be a string")

    if not operation or operation != operation.strip():
        raise ValueError("operation must be non-empty and trimmed")

    if repository is not None and team is not None:
        raise ValueError("provide repository or team, not both")

    try:
        required_capability = VCS_OPERATION_CAPABILITIES[operation]
        required_scope = VCS_OPERATION_SCOPES[operation]
    except KeyError:
        raise ValueError(
            f"No capability mapping exists for VCS operation {operation!r}"
        ) from None

    normalized_forge = normalize_forge(forge)

    if required_scope == "repository":
        if repository is None or team is not None:
            raise ValueError(f"Operation {operation!r} requires a repository reference")
        require_forge_match(normalized_forge, repository)

    elif required_scope == "team":
        if team is None or repository is not None:
            raise ValueError(f"Operation {operation!r} requires a team reference")
        require_forge_match(normalized_forge, team)

    elif required_scope == "global":
        if repository is not None or team is not None:
            raise ValueError(
                f"Global operation {operation!r} must not receive "
                "a repository or team reference"
            )

    else:
        raise ValueError(
            f"Invalid scope {required_scope!r} for operation {operation!r}"
        )

    require_capability(
        capabilities,
        required_capability,
        forge=normalized_forge,
        repo=repository,
    )
