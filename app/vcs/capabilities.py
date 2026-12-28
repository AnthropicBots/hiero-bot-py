
"""Canonical capability identifiers for normalized VCS operations.

Capability identifiers use the format ``resource.operation``.
Read operations use ``.read`` and mutations use ``.write``.
"""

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
