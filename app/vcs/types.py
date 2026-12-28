from __future__ import annotations

from dataclasses import dataclass


def normalize_forge(forge: str) -> str:
    """Validate and normalize a forge instance identifier.

    Identifiers are case-insensitive ASCII strings. They must start and
    end with an alphanumeric character and may contain dots, underscores,
    and hyphens internally.
    """
    if not isinstance(forge, str):
        raise TypeError("forge must be a string")
    if not forge or forge != forge.strip():
        raise ValueError("forge must be non-empty and trimmed")

    if not forge.isascii():
        raise ValueError(
            "forge must contain only ASCII letters, digits, '.', '_' "
            "or '-', and must start and end with a letter or digit"
        )

    normalized = forge.casefold()

    if not (
        normalized[0].isalnum()
        and normalized[-1].isalnum()
        and all(char.isalnum() or char in "._-" for char in normalized)
    ):
        raise ValueError(
            "forge must contain only ASCII letters, digits, '.', '_' "
            "or '-', and must start and end with a letter or digit"
        )

    return normalized


@dataclass(frozen=True)
class RepositoryRef:
    """Canonical forge-qualified identity for a repository.

    ``forge`` identifies a forge instance, such as ``github.com`` or
    ``gitlab.example.com``. ``owner`` contains the complete namespace path,
    including nested groups where supported by the forge.
    """

    forge: str
    owner: str
    name: str

    def __post_init__(self) -> None:
        normalized_forge = normalize_forge(self.forge)

        for field_name, value in (
            ("owner", self.owner),
            ("name", self.name),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{field_name} must be a string")
            if not value or value != value.strip():
                raise ValueError(f"{field_name} must be non-empty and trimmed")

        if "\\" in self.owner:
            raise ValueError("owner must use '/' as its namespace separator")
        if self.owner.startswith("/") or self.owner.endswith("/"):
            raise ValueError("owner must not start or end with '/'")
        if any(not segment for segment in self.owner.split("/")):
            raise ValueError("owner must not contain empty namespace segments")

        if "/" in self.name or "\\" in self.name:
            raise ValueError("name must represent exactly one repository segment")

        object.__setattr__(self, "forge", normalized_forge)

    @property
    def full_name(self) -> str:
        """Return the complete namespace and repository path."""
        return f"{self.owner}/{self.name}"

    @property
    def canonical_key(self) -> str:
        """Return the forge-qualified canonical repository identity."""
        return f"{self.forge}:{self.full_name}"


@dataclass(frozen=True)
class TeamRef:
    """Canonical forge-qualified identity for an organization team."""

    forge: str
    organization: str
    team: str

    def __post_init__(self) -> None:
        normalized_forge = normalize_forge(self.forge)

        for field_name, value in (
            ("organization", self.organization),
            ("team", self.team),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{field_name} must be a string")
            if not value or value != value.strip():
                raise ValueError(f"{field_name} must be non-empty and trimmed")

        if "/" in self.organization or "\\" in self.organization:
            raise ValueError("organization must identify exactly one namespace")

        if "/" in self.team or "\\" in self.team:
            raise ValueError("team must identify exactly one team")

        object.__setattr__(self, "forge", normalized_forge)

    @property
    def canonical_key(self) -> str:
        """Return the forge-qualified canonical team identity."""
        return f"{self.forge}:{self.organization}/{self.team}"
