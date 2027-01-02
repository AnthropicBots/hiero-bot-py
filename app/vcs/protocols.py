from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from app.vcs.constants import MAX_PAGES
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
from app.vcs.types import RepositoryRef, TeamRef


@runtime_checkable
class VCSClient(Protocol):
    """Minimal lifecycle and forge-identity contract shared by all forge clients."""

    @property
    def forge(self) -> str:
        """Return the normalized forge instance served by this client."""
        ...

    async def close(self) -> None: ...


@runtime_checkable
class CapabilityProvider(Protocol):
    """Advertises optional normalized VCS capabilities.

    Any VCS client that exposes one or more optional operation capability
    protocols must also implement CapabilityProvider to advertise its
    supported operations.

    The capabilities property must return a frozenset of canonical
    capability identifiers defined by VcsCapability.

    Every public operation declared by an optional capability protocol
    must have an explicit required capability in
    VCS_OPERATION_CAPABILITIES. Mapping keys use the
    ``resource.method_name`` convention.

    This protocol defines an implementation contract; it does not
    enforce capability checks at runtime. Concrete normalized adapters
    are responsible for enforcing every operation through
    ``require_operation_capability`` before issuing provider requests.

    The operation identifier must match the corresponding mapping key.
    Repository and team references must be supplied to the helper so
    cross-forge requests are rejected before reaching the provider.

    Broad resource names such as ``issues`` are not valid normalized
    capability identifiers.
    """

    @property
    def capabilities(self) -> frozenset[str]: ...


@runtime_checkable
class IssuesCapability(CapabilityProvider, Protocol):
    """Normalized issue and issue-comment operations.

    Implementations must enforce each operation using
    require_operation_capability before issuing provider requests.

    Repository-scoped operations must supply the repository reference
    and the owning client's forge identity to the helper.

    Read operations use issues.read; mutations use issues.write.

    List operations, here and in the other capability protocols, return the
    complete result or raise. Partial results are returned only when the
    caller asks, with ``limit`` or ``require_complete=False``.
    """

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
        require_complete: bool = True,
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
class PullRequestsCapability(CapabilityProvider, Protocol):
    """Normalized pull request operations.

    All operations are read operations and use pull_requests.read.

    Implementations must enforce each operation using
    require_operation_capability before issuing provider requests.
    Repository-scoped operations must supply the repository reference
    and owning client's forge identity to the helper.
    """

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
class ReviewsCapability(CapabilityProvider, Protocol):
    """Pull request review and reviewer-management operations.

    Implementations must enforce each operation using
    require_operation_capability before issuing provider requests.

    Review retrieval uses reviews.read. Reviewer management and review
    comment mutations use reviews.write.
    """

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
class CommitsContributorsCapability(CapabilityProvider, Protocol):
    """Commit, contributor and repository-permission operations.

    Implementations must enforce each operation using
    require_operation_capability before issuing provider requests.

    Repository-scoped operations must supply the repository reference.
    Team-scoped operations must supply the TeamRef. Both must be checked
    against the owning client's forge identity.
    """

    async def list_commits(
        self,
        repository: RepositoryRef,
        *,
        path: str | None = None,
        limit: int = 30,
    ) -> list[Commit]: ...

    async def get_user(self, login: str) -> Contributor:
        """Fetch a user outside any repository.

        A client that cannot authenticate a global request must not advertise
        contributors.read.
        """
        ...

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
        team: TeamRef,
    ) -> list[Contributor]: ...


@runtime_checkable
class ChecksCapability(CapabilityProvider, Protocol):
    """Normalized continuous-integration check operations.

    All operations use checks.read.

    Implementations must enforce each operation using
    require_operation_capability before issuing provider requests.
    Repository-scoped operations must supply the repository reference
    and owning client's forge identity to the helper.
    """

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
class RepositoryFilesCapability(CapabilityProvider, Protocol):
    """Repository file-content operations.

    All operations use repository_files.read.

    Implementations must enforce each operation using
    require_operation_capability before issuing provider requests.
    Repository-scoped operations must supply the repository reference
    and owning client's forge identity to the helper.
    """

    async def get_file_content(
        self,
        repository: RepositoryRef,
        path: str,
        *,
        revision: str | None = None,
    ) -> str | None:
        """Return the file's bytes as a base64 string, or None if absent.

        Every adapter must return base64, whatever its forge sends, so that
        consumers decode one representation and binary files survive.
        """
        ...
