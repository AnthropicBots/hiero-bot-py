"""Canonical capability identifiers for normalized VCS operations.

Capability identifiers use the format ``resource.operation``.
Read operations use ``.read`` and mutations use ``.write``.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final


class VcsCapability:
    """Canonical identifiers advertised by normalized VCS clients."""

    ISSUES_READ: Final = "issues.read"
    ISSUES_WRITE: Final = "issues.write"

    PULL_REQUESTS_READ: Final = "pull_requests.read"
    PULL_REQUESTS_WRITE: Final = "pull_requests.write"

    REVIEWS_READ: Final = "reviews.read"
    REVIEWS_WRITE: Final = "reviews.write"

    COMMITS_READ: Final = "commits.read"
    CONTRIBUTORS_READ: Final = "contributors.read"
    REPOSITORY_PERMISSIONS_READ: Final = "repository_permissions.read"
    TEAMS_READ: Final = "teams.read"

    CHECKS_READ: Final = "checks.read"
    REPOSITORY_FILES_READ: Final = "repository_files.read"


# Maps every normalized protocol operation to its required capability.
#
# Keys use the format "<resource>.<method_name>" so implementations
# can identify the exact capability required by each protocol method.
VCS_OPERATION_CAPABILITIES: Final[Mapping[str, str]] = MappingProxyType(
    {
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
        "pull_requests.list_open_pull_requests": VcsCapability.PULL_REQUESTS_READ,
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
)


# Scope required by each normalized VCS operation.
#
# Repository operations require a RepositoryRef.
# Team operations require a TeamRef.
# Global operations must not receive either reference.
VCS_OPERATION_SCOPES: Final[Mapping[str, str]] = MappingProxyType(
    {
        **{
            operation: "repository"
            for operation in VCS_OPERATION_CAPABILITIES
            if operation != "contributors.get_user"
            and operation != "teams.list_team_members"
        },
        "teams.list_team_members": "team",
        "contributors.get_user": "global",
    }
)
