"""Translate GitHub REST payloads into normalized VCS models."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.vcs.models import (
    CiCheck,
    CiCheckSuite,
    CiStatus,
    Commit,
    Contributor,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestFile,
    Review,
    TimelineEvent,
)
from app.vcs.types import RepositoryRef

Payload = dict[str, Any]


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _text(value: str | None, fallback: str) -> str:
    return (value or "").strip() or fallback


def _label_names(data: Payload) -> tuple[str, ...]:
    return tuple(label["name"] for label in data.get("labels") or ())


def contributor(data: Payload | None) -> Contributor | None:
    """Map a user object; deleted accounts arrive as null."""
    if not data:
        return None
    user_id = data.get("id")
    return Contributor(
        id=None if user_id is None else str(user_id),
        name=data.get("name"),
        username=data.get("login"),
        email=data.get("email"),
        web_url=data.get("html_url"),
    )


def issue(repository: RepositoryRef, data: Payload) -> Issue:
    return Issue(
        repository=repository,
        number=data["number"],
        title=_text(data.get("title"), "(no title)"),
        state=data["state"],
        body=data.get("body"),
        author=contributor(data.get("user")),
        labels=_label_names(data),
        created_at=_time(data.get("created_at")),
        updated_at=_time(data.get("updated_at")),
        closed_at=_time(data.get("closed_at")),
        web_url=data.get("html_url"),
    )


def issue_comment(
    repository: RepositoryRef, issue_number: int, data: Payload
) -> IssueComment:
    user = data.get("user") or {}
    app = data.get("performed_via_github_app") or {}
    return IssueComment(
        repository=repository,
        issue_number=issue_number,
        comment_id=str(data["id"]),
        body=data.get("body") or "",
        author=contributor(data.get("user")),
        created_at=_time(data.get("created_at")),
        updated_at=_time(data.get("updated_at")),
        web_url=data.get("html_url"),
        # Needed to tell the bot's own comments from look-alikes.
        metadata={"author_type": user.get("type"), "app_id": app.get("id")},
    )


def timeline_event(
    repository: RepositoryRef, issue_number: int, data: Payload
) -> TimelineEvent:
    actor = data.get("actor") or data.get("user")
    app = data.get("performed_via_github_app") or {}
    label = data.get("label") or {}
    assignee = data.get("assignee") or {}
    event_id = data.get("id")
    return TimelineEvent(
        repository=repository,
        issue_number=issue_number,
        event_type=data["event"],
        event_id=None if event_id is None else str(event_id),
        actor=contributor(actor),
        occurred_at=_time(data.get("created_at") or data.get("submitted_at")),
        subject=label.get("name") or assignee.get("login"),
        metadata={"actor_type": (actor or {}).get("type"), "app_id": app.get("id")},
    )


def label(repository: RepositoryRef, data: Payload) -> Label:
    label_id = data.get("id")
    return Label(
        repository=repository,
        name=data["name"].strip(),
        label_id=None if label_id is None else str(label_id),
        description=data.get("description"),
        color=data.get("color"),
    )


def pull_request(repository: RepositoryRef, data: Payload) -> PullRequest:
    base = data.get("base") or {}
    head = data.get("head") or {}
    merged = data.get("merged")
    return PullRequest(
        repository=repository,
        number=data["number"],
        title=_text(data.get("title"), "(no title)"),
        state=data["state"],
        body=data.get("body"),
        author=contributor(data.get("user")),
        labels=_label_names(data),
        base_branch=base.get("ref"),
        head_branch=head.get("ref"),
        head_revision=head.get("sha"),
        draft=data.get("draft"),
        # List endpoints omit "merged" but always include "merged_at".
        merged=data.get("merged_at") is not None if merged is None else merged,
        created_at=_time(data.get("created_at")),
        updated_at=_time(data.get("updated_at")),
        closed_at=_time(data.get("closed_at")),
        merged_at=_time(data.get("merged_at")),
        web_url=data.get("html_url"),
    )


def pull_request_file(
    repository: RepositoryRef, number: int, data: Payload
) -> PullRequestFile:
    return PullRequestFile(
        repository=repository,
        pull_request_number=number,
        path=data["filename"],
        status=data.get("status"),
        additions=data.get("additions"),
        deletions=data.get("deletions"),
        changes=data.get("changes"),
        previous_path=data.get("previous_filename"),
        patch=data.get("patch"),
        web_url=data.get("blob_url"),
    )


def commit(repository: RepositoryRef, data: Payload) -> Commit:
    detail = data.get("commit") or {}
    git_author = detail.get("author") or {}
    author = contributor(data.get("author"))
    if author is None and git_author:
        author = Contributor(name=git_author.get("name"), email=git_author.get("email"))
    return Commit(
        revision=data["sha"],
        message=detail.get("message") or "",
        repository=repository,
        author=author,
        committed_at=_time((detail.get("committer") or {}).get("date")),
        web_url=data.get("html_url"),
    )


def review(repository: RepositoryRef, number: int, data: Payload) -> Review:
    return Review(
        repository=repository,
        pull_request_number=number,
        state=data["state"].lower(),
        reviewer=contributor(data.get("user")),
        body=data.get("body"),
        submitted_at=_time(data.get("submitted_at")),
        web_url=data.get("html_url"),
    )


def check_run(repository: RepositoryRef, revision: str, data: Payload) -> CiCheck:
    return CiCheck(
        name=data["name"],
        status=data["status"],
        revision=data.get("head_sha") or revision,
        conclusion=data.get("conclusion"),
        details_url=data.get("details_url"),
        started_at=_time(data.get("started_at")),
        completed_at=_time(data.get("completed_at")),
        repository=repository,
    )


def check_suite(
    repository: RepositoryRef, revision: str, data: Payload
) -> CiCheckSuite:
    status = data.get("status")
    return CiCheckSuite(
        repository=repository,
        suite_id=str(data["id"]),
        revision=data.get("head_sha") or revision,
        status=status,
        conclusion=data.get("conclusion"),
        checks_count=data.get("latest_check_runs_count"),
        created_at=_time(data.get("created_at")),
        completed_at=(_time(data.get("updated_at")) if status == "completed" else None),
        details_url=data.get("url"),
    )


def commit_status(repository: RepositoryRef, revision: str, data: Payload) -> CiStatus:
    return CiStatus(
        context=data["context"],
        state=data["state"],
        revision=revision,
        description=data.get("description"),
        target_url=data.get("target_url"),
        updated_at=_time(data.get("updated_at")),
        repository=repository,
    )
