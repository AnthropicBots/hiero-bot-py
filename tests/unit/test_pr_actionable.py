import pytest

from app.workflows.pr_actionable import is_actionable_pr


@pytest.mark.parametrize(
    "pr",
    [
        None,
        {},
        {"draft": False},
        {"state": None, "draft": False},
        {"state": "closed", "draft": False},
        {"state": "merged", "draft": False},
        {"state": "unexpected", "draft": False},
        {"state": "open", "draft": True},
    ],
)
def test_is_actionable_pr_rejects_ineligible_prs(pr):
    assert is_actionable_pr(pr) is False


@pytest.mark.parametrize(
    "state",
    ["open", "OPEN", " Open "],
)
def test_is_actionable_pr_accepts_open_non_draft_prs(state):
    assert is_actionable_pr({"state": state, "draft": False}) is True
