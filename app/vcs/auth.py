from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Protocol

from app.vcs.models import Contributor
from app.vcs.types import RepositoryRef, TeamRef, normalize_forge

CredentialValue = str | int | float | bool | bytes | None


def _require_optional_non_empty_string(
    value: object,
    field_name: str,
) -> None:
    """Validate an optional string when a value is supplied."""
    if value is None:
        return

    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string or None")

    if not value or value != value.strip():
        raise ValueError(f"{field_name} must be non-empty and trimmed")


@dataclass(frozen=True)
class AuthContext:
    """Opaque immutable credentials and caller context for a VCS client.

    Credential values must be immutable scalars. Provider-specific structured
    configuration must be serialized by the authentication layer before it
    is placed in this context. The context stores a read-only snapshot and
    does not interpret or transform credential values.
    """

    credentials: Mapping[str, CredentialValue] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )
    principal: str | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.credentials, Mapping):
            raise TypeError("credentials must be a mapping")

        copied_credentials: dict[str, CredentialValue] = {}

        for key, value in self.credentials.items():
            if not isinstance(key, str):
                raise TypeError("credential keys must be strings")

            if not isinstance(value, (str, int, float, bool, bytes, type(None))):
                raise TypeError(
                    f"credential value for {key!r} must be an immutable scalar"
                )

            copied_credentials[key] = value

        _require_optional_non_empty_string(self.principal, "principal")

        if self.expires_at is not None:
            if not isinstance(self.expires_at, datetime):
                raise TypeError("expires_at must be a datetime or None")

            if self.expires_at.utcoffset() is None:
                raise ValueError("expires_at must be timezone-aware")

        object.__setattr__(
            self,
            "credentials",
            MappingProxyType(copied_credentials),
        )


class AuthProvider(Protocol):
    """Resolve authentication for repository, team, or global operations.

    Pass a RepositoryRef for repository-scoped authentication.
    Pass a TeamRef for team-scoped authentication.
    Pass None for global authentication.

    A single scope argument prevents repository and team references
    from being supplied simultaneously.
    """

    async def get_auth_context(
        self,
        scope: RepositoryRef | TeamRef | None,
    ) -> AuthContext: ...


@dataclass(frozen=True)
class ContributorIdentity:
    """A contributor account identity scoped to its originating forge."""

    forge: str
    account_id: str
    username: str | None = None

    def __post_init__(self) -> None:
        normalized_forge = normalize_forge(self.forge)

        if not isinstance(self.account_id, str):
            raise TypeError("account_id must be a string")

        if not self.account_id or self.account_id != self.account_id.strip():
            raise ValueError("account_id must be non-empty and trimmed")

        _require_optional_non_empty_string(self.username, "username")

        object.__setattr__(self, "forge", normalized_forge)

    @property
    def canonical_key(self) -> str:
        return f"{self.forge}:{self.account_id}"


class ContributorIdentityResolver(Protocol):
    def resolve(
        self,
        repository: RepositoryRef,
        contributor: Contributor,
    ) -> ContributorIdentity | None: ...
