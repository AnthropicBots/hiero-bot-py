from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TypeAlias

from app.vcs.types import RepositoryRef


def _readonly_metadata(metadata: Mapping[str, object]) -> Mapping[str, object]:
    """Return a shallow read-only snapshot of forge-specific metadata."""
    return MappingProxyType(dict(metadata))


@dataclass(frozen=True)
class Contributor:
    id: str | None = None
    name: str | None = None
    username: str | None = None
    email: str | None = None
    web_url: str | None = None


@dataclass(frozen=True)
class Repository:
    ref: RepositoryRef
    description: str | None = None
    web_url: str | None = None
    default_branch: str | None = None
    archived: bool | None = None


@dataclass(frozen=True)
class Issue:
    repository: RepositoryRef
    number: int
    title: str
    state: str
    body: str | None = None
    author: Contributor | None = None
    labels: tuple[str, ...] = ()
    created_at: datetime | None = None
    updated_at: datetime | None = None
    closed_at: datetime | None = None
    web_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", tuple(self.labels))


@dataclass(frozen=True)
class PullRequest:
    repository: RepositoryRef
    number: int
    title: str
    state: str
    body: str | None = None
    author: Contributor | None = None
    labels: tuple[str, ...] = ()
    base_branch: str | None = None
    head_branch: str | None = None
    head_revision: str | None = None
    draft: bool | None = None
    merged: bool | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    closed_at: datetime | None = None
    merged_at: datetime | None = None
    web_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "labels", tuple(self.labels))


@dataclass(frozen=True)
class Review:
    repository: RepositoryRef
    pull_request_number: int
    state: str
    reviewer: Contributor | None = None
    body: str | None = None
    submitted_at: datetime | None = None
    web_url: str | None = None


@dataclass(frozen=True)
class Commit:
    revision: str
    message: str
    repository: RepositoryRef | None = None
    author: Contributor | None = None
    committed_at: datetime | None = None
    web_url: str | None = None


@dataclass(frozen=True)
class CiCheck:
    name: str
    status: str
    revision: str | None = None
    conclusion: str | None = None
    details_url: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


@dataclass(frozen=True)
class CiStatus:
    context: str
    state: str
    revision: str | None = None
    description: str | None = None
    target_url: str | None = None
    updated_at: datetime | None = None


WebhookEntity: TypeAlias = (
    Repository | Issue | PullRequest | Review | Commit | CiCheck | CiStatus
)


@dataclass(frozen=True)
class CombinedCiStatus:
    """Aggregate CI status for a specific repository revision."""

    repository: RepositoryRef
    revision: str
    state: str
    statuses: tuple[CiStatus, ...] = ()
    total_count: int | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "statuses", tuple(self.statuses))

        if not self.revision or self.revision != self.revision.strip():
            raise ValueError("revision must be non-empty and trimmed")

        if not self.state or self.state != self.state.strip():
            raise ValueError("state must be non-empty and trimmed")

        if self.total_count is not None:
            if self.total_count < 0:
                raise ValueError("total_count must not be negative")
            if self.total_count < len(self.statuses):
                raise ValueError(
                    "total_count cannot be less than the number of statuses"
                )


@dataclass(frozen=True)
class WebhookEvent:
    event_type: str
    repository: RepositoryRef | None = None
    action: str | None = None
    actor: Contributor | None = None
    entity: WebhookEntity | None = None
    occurred_at: datetime | None = None


@dataclass(frozen=True)
class IssueComment:
    """Normalized comment attached to an issue or pull request."""

    repository: RepositoryRef
    issue_number: int
    comment_id: str
    body: str
    author: Contributor | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    web_url: str | None = None
    metadata: Mapping[str, object] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))


@dataclass(frozen=True)
class TimelineEvent:
    """Normalized event from an issue or pull request timeline."""

    repository: RepositoryRef
    issue_number: int
    event_type: str
    event_id: str | None = None
    actor: Contributor | None = None
    occurred_at: datetime | None = None
    subject: str | None = None
    metadata: Mapping[str, object] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))


@dataclass(frozen=True)
class Label:
    """Normalized repository label."""

    repository: RepositoryRef
    name: str
    label_id: str | None = None
    description: str | None = None
    color: str | None = None
    metadata: Mapping[str, object] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))


@dataclass(frozen=True)
class PullRequestFile:
    """A file changed by a pull request."""

    repository: RepositoryRef
    pull_request_number: int
    path: str
    status: str | None = None
    additions: int | None = None
    deletions: int | None = None
    changes: int | None = None
    previous_path: str | None = None
    patch: str | None = None
    web_url: str | None = None
    metadata: Mapping[str, object] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))


@dataclass(frozen=True)
class CiCheckSuite:
    """Normalized CI check suite associated with a commit."""

    repository: RepositoryRef
    suite_id: str
    revision: str
    status: str | None = None
    conclusion: str | None = None
    checks_count: int | None = None
    created_at: datetime | None = None
    completed_at: datetime | None = None
    details_url: str | None = None
    metadata: Mapping[str, object] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))


@dataclass(frozen=True)
class RepositoryPermission:
    """Normalized permission granted to a contributor on a repository."""

    repository: RepositoryRef
    contributor: Contributor
    permission: str
    role: str | None = None
    metadata: Mapping[str, object] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))
