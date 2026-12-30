from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import TypeAlias

from app.vcs.types import RepositoryRef


def _freeze_metadata_value(
    value: object,
    active_ids: set[int],
) -> object:
    """Recursively freeze supported metadata values."""
    if isinstance(value, Mapping):
        object_id = id(value)
        if object_id in active_ids:
            raise ValueError("metadata must not contain cyclic references")

        active_ids.add(object_id)
        try:
            frozen_mapping: dict[str, object] = {}

            for key, nested_value in value.items():
                if not isinstance(key, str):
                    raise TypeError("metadata mapping keys must be strings")

                frozen_mapping[key] = _freeze_metadata_value(
                    nested_value,
                    active_ids,
                )

            return MappingProxyType(frozen_mapping)
        finally:
            active_ids.remove(object_id)

    if isinstance(value, (list, tuple)):
        object_id = id(value)
        if object_id in active_ids:
            raise ValueError("metadata must not contain cyclic references")

        active_ids.add(object_id)
        try:
            return tuple(_freeze_metadata_value(item, active_ids) for item in value)
        finally:
            active_ids.remove(object_id)

    if isinstance(value, (str, int, float, bool, bytes, type(None))):
        return value

    raise TypeError(f"unsupported metadata value type: {type(value).__name__}")


def _readonly_metadata(metadata: Mapping[str, object]) -> Mapping[str, object]:
    """Return a recursively immutable snapshot of forge-specific metadata."""
    if not isinstance(metadata, Mapping):
        raise TypeError("metadata must be a mapping")

    frozen = _freeze_metadata_value(metadata, set())

    if not isinstance(frozen, Mapping):
        raise TypeError("metadata must be a mapping")

    return frozen


def _require_non_empty_string(value: object, field_name: str) -> None:
    """Require a non-empty, trimmed string."""
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    if not value or value != value.strip():
        raise ValueError(f"{field_name} must be non-empty and trimmed")


def _require_optional_string(value: object, field_name: str) -> None:
    """Require a string or None."""
    if value is not None and not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string or None")


def _require_optional_datetime(value: object, field_name: str) -> None:
    """Require a timezone-aware datetime or None."""
    if value is None:
        return

    if not isinstance(value, datetime):
        raise TypeError(f"{field_name} must be a datetime or None")

    if value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")


def _require_optional_bool(value: object, field_name: str) -> None:
    """Require a boolean or None."""
    if value is not None and not isinstance(value, bool):
        raise TypeError(f"{field_name} must be a bool or None")


def _require_repository_ref(value: object, field_name: str) -> None:
    """Require a repository reference."""
    if not isinstance(value, RepositoryRef):
        raise TypeError(f"{field_name} must be a RepositoryRef")


def _require_optional_repository_ref(value: object, field_name: str) -> None:
    """Require a repository reference or None."""
    if value is not None:
        _require_repository_ref(value, field_name)


def _require_contributor(value: object, field_name: str) -> None:
    """Require a contributor instance."""
    if not isinstance(value, Contributor):
        raise TypeError(f"{field_name} must be a Contributor")


def _require_optional_contributor(value: object, field_name: str) -> None:
    """Require a contributor instance or None."""
    if value is not None:
        _require_contributor(value, field_name)


def _require_positive_int(value: object, field_name: str) -> None:
    """Require a positive integer, excluding booleans."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be a positive integer")
    if value <= 0:
        raise ValueError(f"{field_name} must be positive")


def _require_non_negative_int(value: object, field_name: str) -> None:
    """Require a non-negative integer, excluding booleans."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{field_name} must be a non-negative integer")
    if value < 0:
        raise ValueError(f"{field_name} must not be negative")


@dataclass(frozen=True)
class Contributor:
    id: str | None = None
    name: str | None = None
    username: str | None = None
    email: str | None = None
    web_url: str | None = None

    def __post_init__(self) -> None:
        _require_optional_string(self.id, "id")
        _require_optional_string(self.name, "name")
        _require_optional_string(self.username, "username")
        _require_optional_string(self.email, "email")
        _require_optional_string(self.web_url, "web_url")


@dataclass(frozen=True)
class Repository:
    ref: RepositoryRef
    description: str | None = None
    web_url: str | None = None
    default_branch: str | None = None
    archived: bool | None = None

    def __post_init__(self) -> None:
        _require_repository_ref(self.ref, "ref")
        _require_optional_string(self.description, "description")
        _require_optional_string(self.web_url, "web_url")
        _require_optional_string(self.default_branch, "default_branch")
        _require_optional_bool(self.archived, "archived")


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
        _require_repository_ref(self.repository, "repository")
        _require_optional_contributor(self.author, "author")
        _require_positive_int(self.number, "number")
        _require_non_empty_string(self.title, "title")
        _require_non_empty_string(self.state, "state")
        _require_optional_string(self.body, "body")
        _require_optional_string(self.web_url, "web_url")
        _require_optional_datetime(self.created_at, "created_at")
        _require_optional_datetime(self.updated_at, "updated_at")
        _require_optional_datetime(self.closed_at, "closed_at")
        object.__setattr__(
            self,
            "labels",
            _immutable_string_tuple(self.labels, "labels"),
        )


@dataclass(frozen=True)
class PullRequest:
    """Normalized pull request data.

    ``state`` preserves the provider's normalized lifecycle state, while
    ``merged`` represents the separate merge outcome. They are intentionally
    independent because forge APIs may expose different state vocabularies.
    """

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
        _require_repository_ref(self.repository, "repository")
        _require_optional_contributor(self.author, "author")
        _require_positive_int(self.number, "number")
        _require_non_empty_string(self.title, "title")
        _require_non_empty_string(self.state, "state")
        _require_optional_string(self.body, "body")
        _require_optional_string(self.base_branch, "base_branch")
        _require_optional_string(self.head_branch, "head_branch")
        _require_optional_string(self.head_revision, "head_revision")
        _require_optional_string(self.web_url, "web_url")
        _require_optional_bool(self.draft, "draft")
        _require_optional_bool(self.merged, "merged")
        _require_optional_datetime(self.created_at, "created_at")
        _require_optional_datetime(self.updated_at, "updated_at")
        _require_optional_datetime(self.closed_at, "closed_at")
        _require_optional_datetime(self.merged_at, "merged_at")
        object.__setattr__(
            self,
            "labels",
            _immutable_string_tuple(self.labels, "labels"),
        )


@dataclass(frozen=True)
class Review:
    repository: RepositoryRef
    pull_request_number: int
    state: str
    reviewer: Contributor | None = None
    body: str | None = None
    submitted_at: datetime | None = None
    web_url: str | None = None

    def __post_init__(self) -> None:
        _require_repository_ref(self.repository, "repository")
        _require_optional_contributor(self.reviewer, "reviewer")
        _require_positive_int(self.pull_request_number, "pull_request_number")
        _require_non_empty_string(self.state, "state")
        _require_optional_string(self.body, "body")
        _require_optional_string(self.web_url, "web_url")
        _require_optional_datetime(self.submitted_at, "submitted_at")


@dataclass(frozen=True)
class Commit:
    revision: str
    message: str
    repository: RepositoryRef | None = None
    author: Contributor | None = None
    committed_at: datetime | None = None
    web_url: str | None = None

    def __post_init__(self) -> None:
        _require_optional_repository_ref(self.repository, "repository")
        _require_optional_contributor(self.author, "author")
        _require_non_empty_string(self.revision, "revision")
        if not isinstance(self.message, str):
            raise TypeError("message must be a string")
        _require_optional_datetime(self.committed_at, "committed_at")
        _require_optional_string(self.web_url, "web_url")


@dataclass(frozen=True)
class CiCheck:
    """Normalized CI check data.

    ``status`` describes execution state and ``conclusion`` describes the
    resulting outcome. Their values are kept provider-neutral rather than
    constrained to one forge's status vocabulary.
    """

    name: str
    status: str
    revision: str | None = None
    conclusion: str | None = None
    details_url: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    repository: RepositoryRef | None = None

    def __post_init__(self) -> None:
        _require_non_empty_string(self.name, "name")
        _require_non_empty_string(self.status, "status")
        _require_optional_string(self.revision, "revision")
        _require_optional_string(self.conclusion, "conclusion")
        _require_optional_string(self.details_url, "details_url")
        _require_optional_datetime(self.started_at, "started_at")
        _require_optional_datetime(self.completed_at, "completed_at")
        _require_optional_repository_ref(self.repository, "repository")


@dataclass(frozen=True)
class CiStatus:
    context: str
    state: str
    revision: str | None = None
    description: str | None = None
    target_url: str | None = None
    updated_at: datetime | None = None
    repository: RepositoryRef | None = None

    def __post_init__(self) -> None:
        _require_non_empty_string(self.context, "context")
        _require_non_empty_string(self.state, "state")
        _require_optional_string(self.revision, "revision")
        _require_optional_string(self.description, "description")
        _require_optional_string(self.target_url, "target_url")
        _require_optional_datetime(self.updated_at, "updated_at")
        _require_optional_repository_ref(self.repository, "repository")


def _immutable_string_tuple(
    values: tuple[str, ...] | list[str],
    field_name: str,
) -> tuple[str, ...]:
    """Validate and snapshot a collection of strings."""
    if isinstance(values, (str, bytes)) or not isinstance(values, (tuple, list)):
        raise TypeError(f"{field_name} must be a list or tuple of strings")

    if any(not isinstance(value, str) for value in values):
        raise TypeError(f"{field_name} must contain only strings")

    return tuple(values)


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
        _require_repository_ref(self.repository, "repository")
        _require_optional_datetime(self.updated_at, "updated_at")

        if not isinstance(self.revision, str):
            raise TypeError("revision must be a string")
        if not self.revision or self.revision != self.revision.strip():
            raise ValueError("revision must be non-empty and trimmed")

        if not isinstance(self.state, str):
            raise TypeError("state must be a string")
        if not self.state or self.state != self.state.strip():
            raise ValueError("state must be non-empty and trimmed")

        if isinstance(self.statuses, (str, bytes)) or not isinstance(
            self.statuses, (tuple, list)
        ):
            raise TypeError("statuses must be a list or tuple of CiStatus")

        if any(not isinstance(status, CiStatus) for status in self.statuses):
            raise TypeError("statuses must contain only CiStatus instances")

        for status in self.statuses:
            if status.repository is not None and status.repository != self.repository:
                raise ValueError(
                    "CI status repository must match the combined status repository"
                )

            if status.revision is not None and status.revision != self.revision:
                raise ValueError(
                    "CI status revision must match the combined status revision"
                )

        object.__setattr__(self, "statuses", tuple(self.statuses))

        if self.total_count is not None:
            if isinstance(self.total_count, bool) or not isinstance(
                self.total_count, int
            ):
                raise TypeError("total_count must be an integer or None")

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

    def __post_init__(self) -> None:
        _require_non_empty_string(self.event_type, "event_type")

        if self.entity is not None and not isinstance(
            self.entity,
            WebhookEntity,
        ):
            raise TypeError("entity must be a supported WebhookEntity or None")

        _require_optional_repository_ref(self.repository, "repository")
        _require_optional_contributor(self.actor, "actor")
        _require_optional_string(self.action, "action")
        _require_optional_datetime(self.occurred_at, "occurred_at")

        if self.entity is None:
            return

        entity_repository = (
            self.entity.ref
            if isinstance(self.entity, Repository)
            else getattr(self.entity, "repository", None)
        )

        if entity_repository is None:
            raise ValueError("webhook entity must include a repository reference")

        if self.repository is None:
            object.__setattr__(self, "repository", entity_repository)
        elif entity_repository != self.repository:
            raise ValueError(
                "webhook event repository must match the entity repository"
            )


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
        _require_repository_ref(self.repository, "repository")
        _require_optional_contributor(self.author, "author")
        _require_positive_int(self.issue_number, "issue_number")
        _require_non_empty_string(self.comment_id, "comment_id")
        if not isinstance(self.body, str):
            raise TypeError("body must be a string")
        _require_optional_datetime(self.created_at, "created_at")
        _require_optional_datetime(self.updated_at, "updated_at")
        _require_optional_string(self.web_url, "web_url")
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
        _require_repository_ref(self.repository, "repository")
        _require_optional_contributor(self.actor, "actor")
        _require_positive_int(self.issue_number, "issue_number")
        _require_non_empty_string(self.event_type, "event_type")
        _require_optional_string(self.event_id, "event_id")
        _require_optional_string(self.subject, "subject")
        _require_optional_datetime(self.occurred_at, "occurred_at")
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
        _require_repository_ref(self.repository, "repository")
        _require_non_empty_string(self.name, "name")
        _require_optional_string(self.label_id, "label_id")
        _require_optional_string(self.description, "description")
        _require_optional_string(self.color, "color")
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
        _require_repository_ref(self.repository, "repository")
        _require_positive_int(self.pull_request_number, "pull_request_number")
        _require_non_empty_string(self.path, "path")
        _require_optional_string(self.status, "status")
        _require_optional_string(self.previous_path, "previous_path")
        _require_optional_string(self.patch, "patch")
        _require_optional_string(self.web_url, "web_url")

        if self.additions is not None:
            _require_non_negative_int(self.additions, "additions")
        if self.deletions is not None:
            _require_non_negative_int(self.deletions, "deletions")
        if self.changes is not None:
            _require_non_negative_int(self.changes, "changes")

        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))


@dataclass(frozen=True)
class CiCheckSuite:
    """Normalized CI check-suite data.

    Status and conclusion values retain provider-neutral semantics.
    Provider-specific state transitions are handled by adapters.
    """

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
        _require_repository_ref(self.repository, "repository")
        _require_non_empty_string(self.suite_id, "suite_id")
        _require_non_empty_string(self.revision, "revision")
        _require_optional_string(self.status, "status")
        _require_optional_string(self.conclusion, "conclusion")
        _require_optional_string(self.details_url, "details_url")
        _require_optional_datetime(self.created_at, "created_at")
        _require_optional_datetime(self.completed_at, "completed_at")

        if self.checks_count is not None:
            _require_non_negative_int(self.checks_count, "checks_count")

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
        _require_repository_ref(self.repository, "repository")
        _require_contributor(self.contributor, "contributor")
        _require_non_empty_string(self.permission, "permission")
        _require_optional_string(self.role, "role")
        object.__setattr__(self, "metadata", _readonly_metadata(self.metadata))


WebhookEntity: TypeAlias = (
    Repository
    | Issue
    | PullRequest
    | Review
    | Commit
    | CiCheck
    | CiStatus
    | IssueComment
    | TimelineEvent
    | Label
    | PullRequestFile
    | CiCheckSuite
)
