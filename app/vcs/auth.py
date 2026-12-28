from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Protocol

from app.vcs.models import Contributor
from app.vcs.types import RepositoryRef, normalize_forge


@dataclass(frozen=True)
class AuthContext:
    """Opaque credentials and caller context supplied to a VCS client factory."""

    credentials: Mapping[str, object] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )
    principal: str | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "credentials",
            MappingProxyType(dict(self.credentials)),
        )


class AuthProvider(Protocol):
    async def get_auth_context(self, repository: RepositoryRef) -> AuthContext: ...


@dataclass(frozen=True)
class ContributorIdentity:
    """A contributor account identity scoped to its originating forge."""

    forge: str
    account_id: str
    username: str | None = None

    def __post_init__(self) -> None:
        normalized_forge = normalize_forge(self.forge)

        if (
            not isinstance(self.account_id, str)
            or not self.account_id
            or self.account_id != self.account_id.strip()
        ):
            raise ValueError("account_id must be non-empty and trimmed")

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
