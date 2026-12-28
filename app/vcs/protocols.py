from __future__ import annotations

from typing import Any, Final, Literal, Protocol, runtime_checkable

MAX_PAGES: Final[int] = 50


@runtime_checkable
class IssuesCapability(Protocol):
    async def count_assigned_open_issues(
        self,
        owner: str,
        repo: str,
        login: str,
        installation_id: int,
        *,
        max_pages: int = MAX_PAGES,
    ) -> int: ...

    async def post_comment(
        self, owner: str, repo: str, number: int, body: str, installation_id: int
    ) -> None: ...

    async def list_issue_comments(
        self,
        owner: str,
        repo: str,
        number: int,
        installation_id: int,
        *,
        require_complete: bool = False,
    ) -> list[dict]: ...

    async def list_issue_timeline(
        self, owner: str, repo: str, number: int, installation_id: int
    ) -> list[dict]: ...

    async def update_comment(
        self,
        owner: str,
        repo: str,
        comment_id: int,
        body: str,
        installation_id: int,
    ) -> None: ...

    async def list_labels(
        self, owner: str, repo: str, installation_id: int
    ) -> list[dict]: ...

    async def add_label(
        self,
        owner: str,
        repo: str,
        number: int,
        label: str,
        installation_id: int,
        create_if_missing: Literal[False] = False,
    ) -> bool: ...

    async def remove_label(
        self, owner: str, repo: str, number: int, label: str, installation_id: int
    ) -> None: ...

    async def add_assignees(
        self,
        owner: str,
        repo: str,
        number: int,
        assignees: list[str],
        installation_id: int,
    ) -> None: ...

    async def remove_assignees(
        self,
        owner: str,
        repo: str,
        number: int,
        assignees: list[str],
        installation_id: int,
    ) -> None: ...

    async def get_issue(
        self, owner: str, repo: str, number: int, installation_id: int
    ) -> dict: ...

    async def close_issue(
        self, owner: str, repo: str, number: int, installation_id: int
    ) -> None: ...

    async def list_issues(
        self, owner: str, repo: str, installation_id: int, **params: Any
    ) -> list[dict]: ...


@runtime_checkable
class PullRequestsCapability(Protocol):
    async def get_pull_request(
        self, owner: str, repo: str, pr_number: int, installation_id: int
    ) -> dict: ...

    async def list_open_pull_requests(
        self,
        owner: str,
        repo: str,
        installation_id: int,
        *,
        base: str | None = None,
    ) -> list[dict]: ...

    async def list_pr_files(
        self, owner: str, repo: str, pr_number: int, installation_id: int
    ) -> list[dict]: ...

    async def list_pr_commits(
        self, owner: str, repo: str, pr_number: int, installation_id: int
    ) -> list[dict]: ...

    async def list_pull_requests_for_commit(
        self, owner: str, repo: str, sha: str, installation_id: int
    ) -> list[dict]: ...


@runtime_checkable
class ReviewsCapability(Protocol):
    async def request_reviewers(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        reviewers: list[str],
        installation_id: int,
    ) -> None: ...

    async def list_pr_reviews(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        installation_id: int,
        *,
        max_pages: int = MAX_PAGES,
    ) -> list[dict]: ...

    async def create_pr_review_comment(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str,
        path: str,
        line: int,
        commit_sha: str,
        installation_id: int,
    ) -> None: ...


@runtime_checkable
class CommitsContributorsCapability(Protocol):
    async def list_commits(
        self,
        owner: str,
        repo: str,
        installation_id: int,
        *,
        path: str | None = None,
        per_page: int = 30,
    ) -> list[dict]: ...

    async def get_user(self, login: str, installation_id: int) -> dict: ...

    async def get_collaborator_permission(
        self, owner: str, repo: str, login: str, installation_id: int
    ) -> str: ...

    async def get_collaborator_role(
        self, owner: str, repo: str, login: str, installation_id: int
    ) -> str | None: ...

    async def list_team_members(
        self, org: str, team_slug: str, installation_id: int
    ) -> list[dict]: ...


@runtime_checkable
class ChecksCapability(Protocol):
    async def list_check_runs(
        self, owner: str, repo: str, sha: str, installation_id: int
    ) -> list[dict]: ...

    async def list_check_suites(
        self, owner: str, repo: str, sha: str, installation_id: int
    ) -> list[dict]: ...

    async def get_combined_status(
        self, owner: str, repo: str, sha: str, installation_id: int
    ) -> dict: ...


@runtime_checkable
class PaginationCapability(Protocol):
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
    ) -> list[dict]: ...


@runtime_checkable
class RawApiCapability(Protocol):
    async def request(
        self, method: str, path: str, installation_id: int, **kwargs: Any
    ) -> Any: ...

    async def get(self, path: str, installation_id: int, **kwargs: Any) -> Any: ...

    async def post(self, path: str, installation_id: int, **kwargs: Any) -> Any: ...


@runtime_checkable
class RepositoryFilesCapability(Protocol):
    async def get_file_content(
        self,
        owner: str,
        repo: str,
        path: str,
        installation_id: int = 0,
        ref: str | None = None,
    ) -> str | None: ...


@runtime_checkable
class InstallationsCapability(Protocol):
    async def list_installations(self) -> list[dict]: ...

    async def list_installation_repos(self, installation_id: int) -> list[dict]: ...


@runtime_checkable
class ClientLifecycleCapability(Protocol):
    async def close(self) -> None: ...


@runtime_checkable
class VCSClient(
    IssuesCapability,
    PullRequestsCapability,
    ReviewsCapability,
    CommitsContributorsCapability,
    ChecksCapability,
    PaginationCapability,
    RawApiCapability,
    RepositoryFilesCapability,
    InstallationsCapability,
    ClientLifecycleCapability,
    Protocol,
):
    pass
