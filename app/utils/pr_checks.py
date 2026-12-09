# app/utils/pr_checks.py — PR check logic shared by PullRequestWorkflow (quality
# gates) and PRHealthWorkflow (health score) so the two never disagree (issue #123).

from __future__ import annotations

import re
from collections.abc import Sequence
from fnmatch import fnmatchcase

TEST_FILE_PATTERNS = (
    "**/*.test.*",
    "**/*.spec.*",
    "**/test/**/*",
    "**/tests/**/*",
    "**/__tests__/**/*",
    "**/test_*.py",
    "**/*_test.py",
    "**/*_test.go",
    "**/*_test.rb",
    "**/*_spec.rb",
    "**/*_test.rs",
    "**/*Test.java",
    "**/*Test.kt",
    "**/*Test.php",
    "**/*Test.cs",
    "**/*Tests.cs",
)

SIGNED_OFF_RE = re.compile(
    r"^Signed-off-by:\s+\S.*<[^<>\s]+@[^<>\s]+>\s*$", re.IGNORECASE | re.MULTILINE
)

LINKED_ISSUE_RE = re.compile(
    r"\b(?:closes?|fix(?:es)?|resolves?):?\s+#[0-9]+\b",
    re.IGNORECASE,
)


def has_linked_issue(body: str) -> bool:
    """True when the PR body contains a closing keyword with an issue number."""
    return bool(LINKED_ISSUE_RE.search(body or ""))


def _matches_path(parts: list[str], pattern: list[str]) -> bool:
    for index, token in enumerate(pattern):
        if token == "**":
            # Recursive wildcards match zero or more directories.
            rest = pattern[index + 1 :]
            return any(_matches_path(parts[offset:], rest) for offset in range(index, len(parts) + 1))
        if index >= len(parts) or not fnmatchcase(parts[index], token):
            return False
    return len(parts) == len(pattern)


def is_test_file(filename: str, patterns: Sequence[str] = TEST_FILE_PATTERNS) -> bool:
    """Match a repo-relative filename against case-sensitive POSIX path globs."""
    return bool(filename) and any(
        _matches_path(filename.split("/"), pattern.split("/")) for pattern in patterns
    )


def commits_have_signoff(commits: list[dict]) -> bool:
    """True if there is at least one non-merge commit and every non-merge commit
    carries a `Signed-off-by:` trailer."""
    relevant = [c for c in commits if len(c.get("parents") or []) <= 1]
    return bool(relevant) and all(
        SIGNED_OFF_RE.search((c.get("commit") or {}).get("message") or "")
        for c in relevant
    )
