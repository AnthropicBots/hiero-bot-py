from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TypeAlias

from app.vcs.types import RepositoryRef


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
class WebhookEvent:
    event_type: str
    repository: RepositoryRef | None = None
    action: str | None = None
    actor: Contributor | None = None
    entity: WebhookEntity | None = None
    occurred_at: datetime | None = None
