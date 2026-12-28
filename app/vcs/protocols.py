from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from app.vcs.models import (
    CiCheck,
    CiCheckSuite,
    CombinedCiStatus,
    Commit,
    Contributor,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestFile,
    RepositoryPermission,
    Review,
    TimelineEvent,
)
from app.vcs.types import RepositoryRef

MAX_PAGES = 50


@runtime_checkable
class VCSClient(Protocol):
    """Minimal lifecycle contract shared by all forge clients."""

    async def close(self) -> None: ...


@runtime_checkable
class CapabilityProvider(Protocol):
    """Advertises the optional capabilities implemented by a forge client."""

    @property
    def capabilities(self) -> frozenset[str]: ...


@runtime_checkable
class IssuesCapability(Protocol):
    """Normalized issue and issue-comment operations."""

    async def count_assigned_open_issues(
        self,
        repository: RepositoryRef,
        login: str,
        *,
        max_pages: int = MAX_PAGES,
    ) -> int: ...

    async def post_comment(
        self,
        repository: RepositoryRef,
        issue_number: int,
        body: str,
    ) -> None: ...

    async def list_issue_comments(
        self,
        repository: RepositoryRef,
        issue_number: int,
        *,
        require_complete: bool = False,
    ) -> list[IssueComment]: ...

    async def list_issue_timeline(
        self,
        repository: RepositoryRef,
        issue_number: int,
    ) -> list[TimelineEvent]: ...

    async def update_comment(
        self,
        repository: RepositoryRef,
        comment_id: str,
        body: str,
    ) -> None: ...

    async def list_labels(
        self,
        repository: RepositoryRef,
    ) -> list[Label]: ...

    async def add_label(
        self,
        repository: RepositoryRef,
        issue_number: int,
        label: str,
        *,
        create_if_missing: bool = False,
    ) -> bool: ...

    async def remove_label(
        self,
        repository: RepositoryRef,
        issue_number: int,
        label: str,
    ) -> None: ...

    async def add_assignees(
        self,
        repository: RepositoryRef,
        issue_number: int,
        assignees: list[str],
    ) -> None: ...

    async def remove_assignees(
        self,
        repository: RepositoryRef,
        issue_number: int,
        assignees: list[str],
    ) -> None: ...

    async def get_issue(
        self,
        repository: RepositoryRef,
        issue_number: int,
    ) -> Issue: ...

    async def close_issue(
        self,
        repository: RepositoryRef,
        issue_number: int,
    ) -> None: ...

    async def list_issues(
        self,
        repository: RepositoryRef,
        *,
        state: str | None = None,
        assignee: str | None = None,
        labels: tuple[str, ...] = (),
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int | None = None,
    ) -> list[Issue]: ...


@runtime_checkable
class PullRequestsCapability(Protocol):
    """Normalized pull request operations."""

    async def get_pull_request(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
    ) -> PullRequest: ...

    async def list_open_pull_requests(
        self,
        repository: RepositoryRef,
        *,
        base: str | None = None,
    ) -> list[PullRequest]: ...

    async def list_pr_files(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
    ) -> list[PullRequestFile]: ...

    async def list_pr_commits(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
    ) -> list[Commit]: ...

    async def list_pull_requests_for_commit(
        self,
        repository: RepositoryRef,
        revision: str,
    ) -> list[PullRequest]: ...


@runtime_checkable
class ReviewsCapability(Protocol):
    """Pull request review and reviewer-management operations."""

    async def request_reviewers(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
        reviewers: list[str],
    ) -> None: ...

    async def list_pr_reviews(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
        *,
        max_pages: int = MAX_PAGES,
    ) -> list[Review]: ...

    async def create_pr_review_comment(
        self,
        repository: RepositoryRef,
        pull_request_number: int,
        body: str,
        path: str,
        line: int,
        revision: str,
    ) -> None: ...


@runtime_checkable
class CommitsContributorsCapability(Protocol):
    """Commit, contributor and repository-permission operations."""

    async def list_commits(
        self,
        repository: RepositoryRef,
        *,
        path: str | None = None,
        limit: int = 30,
    ) -> list[Commit]: ...

    async def get_user(self, login: str) -> Contributor: ...

    async def get_collaborator_permission(
        self,
        repository: RepositoryRef,
        login: str,
    ) -> RepositoryPermission: ...

    async def get_collaborator_role(
        self,
        repository: RepositoryRef,
        login: str,
    ) -> str | None: ...

    async def list_team_members(
        self,
        organization: str,
        team: str,
    ) -> list[Contributor]: ...


@runtime_checkable
class ChecksCapability(Protocol):
    """Normalized continuous-integration check operations."""

    async def list_check_runs(
        self,
        repository: RepositoryRef,
        revision: str,
    ) -> list[CiCheck]: ...

    async def list_check_suites(
        self,
        repository: RepositoryRef,
        revision: str,
    ) -> list[CiCheckSuite]: ...

    async def get_combined_status(
        self,
        repository: RepositoryRef,
        revision: str,
    ) -> CombinedCiStatus: ...


@runtime_checkable
class RepositoryFilesCapability(Protocol):
    """Repository file-content operations."""

    async def get_file_content(
        self,
        repository: RepositoryRef,
        path: str,
        *,
        revision: str | None = None,
    ) -> str | None: ...


@runtime_checkable
class InstallationsCapability(Protocol):
    """Optional forge installation-management operations.

    Installation identifiers and returned payloads are provider-specific.
    This capability is not required by the common VCS client contract.
    """

    async def list_installations(self) -> list[dict[str, Any]]: ...

    async def list_installation_repos(
        self,
        installation_id: int,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class PaginationCapability(Protocol):
    """Optional low-level pagination facility.

    Paths and extraction keys are transport-specific. Common VCS consumers
    should prefer the normalized operation capabilities.
    """

    async def paginate(
        self,
        path: str,
        installation_id: int,
        *,
        params: dict[str, Any] | None = None,
        per_page: int = 100,
        max_pages: int = MAX_PAGES,
        extract: str | None = None,
        require_complete: bool = False,
    ) -> list[dict[str, Any]]: ...


@runtime_checkable
class RawApiCapability(Protocol):
    """Optional provider-specific raw API escape hatch."""

    async def request(
        self,
        method: str,
        path: str,
        installation_id: int,
        **kwargs: Any,
    ) -> Any: ...

    async def get(
        self,
        path: str,
        installation_id: int,
        **kwargs: Any,
    ) -> Any: ...

    async def post(
        self,
        path: str,
        installation_id: int,
        **kwargs: Any,
    ) -> Any: ...
