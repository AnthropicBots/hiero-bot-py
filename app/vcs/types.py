from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RepositoryRef:
    """Forge-qualified identity for a repository."""

    forge: str
    owner: str
    name: str

    def __post_init__(self) -> None:
        for field_name, value in (
            ("forge", self.forge),
            ("owner", self.owner),
            ("name", self.name),
        ):
            if not isinstance(value, str):
                raise TypeError(f"{field_name} must be a string")
            if not value or value != value.strip():
                raise ValueError(f"{field_name} must be non-empty and trimmed")

        if "/" in self.owner or "/" in self.name:
            raise ValueError("owner and name must not contain '/'")
        if ":" in self.forge:
            raise ValueError("forge must not contain ':'")

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def canonical_key(self) -> str:
        return f"{self.forge}:{self.full_name}"
