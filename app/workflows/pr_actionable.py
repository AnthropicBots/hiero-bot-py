from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def is_actionable_pr(pr: Mapping[str, Any] | None) -> bool:
    """Return whether a PR is open and not a draft."""
    if not isinstance(pr, Mapping):
        return False

    state = pr.get("state")
    if not isinstance(state, str) or state.strip().lower() != "open":
        return False

    return pr.get("draft") is not True
