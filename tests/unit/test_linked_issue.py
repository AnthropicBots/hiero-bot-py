import pytest

from app.utils.pr_checks import has_linked_issue


@pytest.mark.parametrize("keyword", ["cLoSe", "CLOSES", "fIx", "FIXES", "rEsOlVe", "RESOLVES"])
@pytest.mark.parametrize("separator", [" ", ": ", "\t", ":\n"])
def test_closes_variants_match(keyword, separator):
    assert has_linked_issue(f"{keyword}{separator}#123")


@pytest.mark.parametrize(
    "body",
    [
        "#123",
        "See #123 for context",
        "This PR mentions issue #123",
        "Fixed #34",
        "Closed #34",
        "Resolved: #7",
        "Fixes owner/repo#45",
        "Closes: https://github.com/owner/repo/issues/45",
        "Prefixfixes #123",
        "Fixes #123abc",
        "Fixes #0",
        "Fixes #123.45",
        "Fixes #123-45",
        "Fixes #123/45",
        "Fixes #-12",
    ],
)
def test_unsupported_references_do_not_match(body):
    assert not has_linked_issue(body)


def test_linked_issue_matching_is_case_insensitive():
    assert has_linked_issue("RESOLVES #123")
    assert has_linked_issue("fIxEs: #123")


def test_linked_issue_matches_after_an_invalid_reference():
    assert has_linked_issue("Fixes #123abc. Closes #42, resolves #43.")
