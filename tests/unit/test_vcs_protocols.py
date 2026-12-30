import inspect
from typing import get_type_hints

import pytest

from app.github.client import MAX_PAGES as GITHUB_MAX_PAGES
from app.github.client import GitHubClient
from app.vcs.auth import AuthContext, AuthProvider
from app.vcs.capabilities import (
    VCS_OPERATION_CAPABILITIES,
    VCS_OPERATION_SCOPES,
    VcsCapability,
)
from app.vcs.constants import MAX_PAGES
from app.vcs.errors import UnsupportedOperationError, require_capability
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
from app.vcs.protocols import (
    CapabilityProvider,
    ChecksCapability,
    CommitsContributorsCapability,
    IssuesCapability,
    PullRequestsCapability,
    RepositoryFilesCapability,
    ReviewsCapability,
    VCSClient,
)
from app.vcs.provider_protocols import (
    InstallationsCapability,
    PaginationCapability,
    RawApiCapability,
)
from app.vcs.types import RepositoryRef, TeamRef


class MinimalVCSClient:
    forge = "github.com"

    async def close(self) -> None:
        pass


class IssuesOnlyClient(MinimalVCSClient):
    @property
    def capabilities(self) -> frozenset[str]:
        return frozenset({VcsCapability.ISSUES_READ})


def test_vcs_client_requires_only_lifecycle() -> None:
    client = MinimalVCSClient()

    assert isinstance(client, VCSClient)
    assert not isinstance(client, CapabilityProvider)
    assert not isinstance(client, IssuesCapability)


def test_auth_provider_supports_repository_team_and_global_scopes() -> None:
    method = AuthProvider.get_auth_context
    signature = inspect.signature(method)
    hints = get_type_hints(method)

    assert "scope" in signature.parameters
    assert signature.parameters["scope"].default is inspect.Parameter.empty
    assert hints["scope"] == RepositoryRef | TeamRef | None
    assert hints["return"] is AuthContext


def test_auth_provider_scope_is_a_single_argument() -> None:
    signature = inspect.signature(AuthProvider.get_auth_context)

    parameters = set(signature.parameters)

    assert parameters == {"self", "scope"}


def test_capability_provider_is_independent_of_vcs_client() -> None:
    client = IssuesOnlyClient()

    assert isinstance(client, VCSClient)
    assert isinstance(client, CapabilityProvider)
    assert client.capabilities == frozenset({VcsCapability.ISSUES_READ})


@pytest.mark.parametrize(
    "capability",
    [
        IssuesCapability,
        PullRequestsCapability,
        ReviewsCapability,
        CommitsContributorsCapability,
        ChecksCapability,
        RepositoryFilesCapability,
    ],
)
def test_optional_capabilities_require_capability_provider(
    capability: type,
) -> None:
    assert CapabilityProvider in capability.__mro__


def test_github_client_satisfies_minimal_lifecycle_contract() -> None:
    client = object.__new__(GitHubClient)

    assert isinstance(client, VCSClient)
    assert client.forge == "github.com"


def test_optional_capabilities_are_independent() -> None:
    client = IssuesOnlyClient()

    assert not isinstance(client, PullRequestsCapability)
    assert not isinstance(client, ReviewsCapability)
    assert not isinstance(client, CommitsContributorsCapability)
    assert not isinstance(client, ChecksCapability)
    assert not isinstance(client, RepositoryFilesCapability)
    assert not isinstance(client, InstallationsCapability)
    assert not isinstance(client, PaginationCapability)
    assert not isinstance(client, RawApiCapability)


def test_pagination_limit_remains_consistent() -> None:
    from app.vcs.provider_protocols import MAX_PAGES as PROVIDER_MAX_PAGES

    assert MAX_PAGES == GITHUB_MAX_PAGES == PROVIDER_MAX_PAGES == 50


@pytest.mark.parametrize(
    ("capability", "method_name", "expected_return"),
    [
        (IssuesCapability, "get_issue", Issue),
        (IssuesCapability, "list_issues", list[Issue]),
        (IssuesCapability, "list_issue_comments", list[IssueComment]),
        (IssuesCapability, "list_issue_timeline", list[TimelineEvent]),
        (IssuesCapability, "list_labels", list[Label]),
        (PullRequestsCapability, "get_pull_request", PullRequest),
        (PullRequestsCapability, "list_open_pull_requests", list[PullRequest]),
        (PullRequestsCapability, "list_pr_files", list[PullRequestFile]),
        (PullRequestsCapability, "list_pr_commits", list[Commit]),
        (
            PullRequestsCapability,
            "list_pull_requests_for_commit",
            list[PullRequest],
        ),
        (ReviewsCapability, "list_pr_reviews", list[Review]),
        (CommitsContributorsCapability, "list_commits", list[Commit]),
        (CommitsContributorsCapability, "get_user", Contributor),
        (
            CommitsContributorsCapability,
            "get_collaborator_permission",
            RepositoryPermission,
        ),
        (
            CommitsContributorsCapability,
            "list_team_members",
            list[Contributor],
        ),
        (ChecksCapability, "list_check_runs", list[CiCheck]),
        (ChecksCapability, "list_check_suites", list[CiCheckSuite]),
        (ChecksCapability, "get_combined_status", CombinedCiStatus),
    ],
)
def test_common_capability_return_types_are_normalized(
    capability: type,
    method_name: str,
    expected_return: object,
) -> None:
    method = getattr(capability, method_name)
    hints = get_type_hints(method)

    assert hints["return"] == expected_return


@pytest.mark.parametrize(
    ("capability", "method_name"),
    [
        (IssuesCapability, "count_assigned_open_issues"),
        (IssuesCapability, "post_comment"),
        (IssuesCapability, "list_issue_comments"),
        (IssuesCapability, "list_issue_timeline"),
        (IssuesCapability, "update_comment"),
        (IssuesCapability, "list_labels"),
        (IssuesCapability, "add_label"),
        (IssuesCapability, "remove_label"),
        (IssuesCapability, "add_assignees"),
        (IssuesCapability, "remove_assignees"),
        (IssuesCapability, "get_issue"),
        (IssuesCapability, "close_issue"),
        (IssuesCapability, "list_issues"),
        (PullRequestsCapability, "get_pull_request"),
        (PullRequestsCapability, "list_open_pull_requests"),
        (PullRequestsCapability, "list_pr_files"),
        (PullRequestsCapability, "list_pr_commits"),
        (PullRequestsCapability, "list_pull_requests_for_commit"),
        (ReviewsCapability, "request_reviewers"),
        (ReviewsCapability, "list_pr_reviews"),
        (ReviewsCapability, "create_pr_review_comment"),
        (CommitsContributorsCapability, "list_commits"),
        (CommitsContributorsCapability, "get_collaborator_permission"),
        (CommitsContributorsCapability, "get_collaborator_role"),
        (ChecksCapability, "list_check_runs"),
        (ChecksCapability, "list_check_suites"),
        (ChecksCapability, "get_combined_status"),
        (RepositoryFilesCapability, "get_file_content"),
    ],
)
def test_repository_operations_use_repository_ref(
    capability: type,
    method_name: str,
) -> None:
    method = getattr(capability, method_name)
    signature = inspect.signature(method)
    hints = get_type_hints(method)

    assert "repository" in signature.parameters
    assert hints["repository"] is RepositoryRef


def test_require_capability_accepts_supported_capability() -> None:
    require_capability(
        frozenset(
            {
                VcsCapability.ISSUES_READ,
                VcsCapability.PULL_REQUESTS_READ,
            }
        ),
        VcsCapability.ISSUES_READ,
        forge="github.com",
    )


def test_require_capability_accepts_set_collection() -> None:
    require_capability(
        {VcsCapability.ISSUES_READ, VcsCapability.REVIEWS_READ},
        VcsCapability.REVIEWS_READ,
        forge="github.com",
    )


def test_require_capability_rejects_missing_capability() -> None:
    with pytest.raises(
        UnsupportedOperationError,
        match="does not support capability 'reviews.read'",
    ):
        require_capability(
            frozenset({VcsCapability.ISSUES_READ}),
            VcsCapability.REVIEWS_READ,
            forge="github.com",
        )


def test_require_capability_rejects_string_collection() -> None:
    with pytest.raises(TypeError, match="not a string"):
        require_capability(
            "pull_requests.read",
            "read",
            forge="github.com",
        )


def test_require_capability_rejects_legacy_broad_identifier() -> None:
    with pytest.raises(
        UnsupportedOperationError,
        match="does not support capability 'issues.read'",
    ):
        require_capability(
            {"issues"},
            VcsCapability.ISSUES_READ,
            forge="github.com",
        )


def test_every_vcs_operation_has_an_explicit_capability_mapping() -> None:
    expected = {
        # IssuesCapability
        "issues.count_assigned_open_issues": VcsCapability.ISSUES_READ,
        "issues.post_comment": VcsCapability.ISSUES_WRITE,
        "issues.list_issue_comments": VcsCapability.ISSUES_READ,
        "issues.list_issue_timeline": VcsCapability.ISSUES_READ,
        "issues.update_comment": VcsCapability.ISSUES_WRITE,
        "issues.list_labels": VcsCapability.ISSUES_READ,
        "issues.add_label": VcsCapability.ISSUES_WRITE,
        "issues.remove_label": VcsCapability.ISSUES_WRITE,
        "issues.add_assignees": VcsCapability.ISSUES_WRITE,
        "issues.remove_assignees": VcsCapability.ISSUES_WRITE,
        "issues.get_issue": VcsCapability.ISSUES_READ,
        "issues.close_issue": VcsCapability.ISSUES_WRITE,
        "issues.list_issues": VcsCapability.ISSUES_READ,
        # PullRequestsCapability
        "pull_requests.get_pull_request": VcsCapability.PULL_REQUESTS_READ,
        "pull_requests.list_open_pull_requests": (VcsCapability.PULL_REQUESTS_READ),
        "pull_requests.list_pr_files": VcsCapability.PULL_REQUESTS_READ,
        "pull_requests.list_pr_commits": VcsCapability.PULL_REQUESTS_READ,
        "pull_requests.list_pull_requests_for_commit": (
            VcsCapability.PULL_REQUESTS_READ
        ),
        # ReviewsCapability
        "reviews.request_reviewers": VcsCapability.REVIEWS_WRITE,
        "reviews.list_pr_reviews": VcsCapability.REVIEWS_READ,
        "reviews.create_pr_review_comment": VcsCapability.REVIEWS_WRITE,
        # CommitsContributorsCapability
        "commits.list_commits": VcsCapability.COMMITS_READ,
        "contributors.get_user": VcsCapability.CONTRIBUTORS_READ,
        "repository_permissions.get_collaborator_permission": (
            VcsCapability.REPOSITORY_PERMISSIONS_READ
        ),
        "repository_permissions.get_collaborator_role": (
            VcsCapability.REPOSITORY_PERMISSIONS_READ
        ),
        "teams.list_team_members": VcsCapability.TEAMS_READ,
        # ChecksCapability
        "checks.list_check_runs": VcsCapability.CHECKS_READ,
        "checks.list_check_suites": VcsCapability.CHECKS_READ,
        "checks.get_combined_status": VcsCapability.CHECKS_READ,
        # RepositoryFilesCapability
        "repository_files.get_file_content": (VcsCapability.REPOSITORY_FILES_READ),
    }

    assert dict(VCS_OPERATION_CAPABILITIES) == expected
    assert len(VCS_OPERATION_CAPABILITIES) == 30


def test_every_vcs_operation_has_an_explicit_scope_mapping() -> None:
    expected = {
        # IssuesCapability
        "issues.count_assigned_open_issues": "repository",
        "issues.post_comment": "repository",
        "issues.list_issue_comments": "repository",
        "issues.list_issue_timeline": "repository",
        "issues.update_comment": "repository",
        "issues.list_labels": "repository",
        "issues.add_label": "repository",
        "issues.remove_label": "repository",
        "issues.add_assignees": "repository",
        "issues.remove_assignees": "repository",
        "issues.get_issue": "repository",
        "issues.close_issue": "repository",
        "issues.list_issues": "repository",
        # PullRequestsCapability
        "pull_requests.get_pull_request": "repository",
        "pull_requests.list_open_pull_requests": "repository",
        "pull_requests.list_pr_files": "repository",
        "pull_requests.list_pr_commits": "repository",
        "pull_requests.list_pull_requests_for_commit": "repository",
        # ReviewsCapability
        "reviews.request_reviewers": "repository",
        "reviews.list_pr_reviews": "repository",
        "reviews.create_pr_review_comment": "repository",
        # CommitsContributorsCapability
        "commits.list_commits": "repository",
        "contributors.get_user": "global",
        "repository_permissions.get_collaborator_permission": "repository",
        "repository_permissions.get_collaborator_role": "repository",
        "teams.list_team_members": "team",
        # ChecksCapability
        "checks.list_check_runs": "repository",
        "checks.list_check_suites": "repository",
        "checks.get_combined_status": "repository",
        # RepositoryFilesCapability
        "repository_files.get_file_content": "repository",
    }

    assert dict(VCS_OPERATION_SCOPES) == expected
    assert set(VCS_OPERATION_SCOPES) == set(VCS_OPERATION_CAPABILITIES)
    assert len(VCS_OPERATION_SCOPES) == 30


def test_vcs_operation_capability_mapping_is_immutable() -> None:
    with pytest.raises(TypeError):
        VCS_OPERATION_CAPABILITIES["issues.get_issue"] = VcsCapability.ISSUES_WRITE
