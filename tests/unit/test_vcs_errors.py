import pytest

from app.vcs.errors import (
    CapabilityMismatchError,
    UnsupportedOperationError,
    VcsError,
    require_capability,
)
from app.vcs.types import RepositoryRef


def test_require_capability_accepts_advertised_capability() -> None:
    require_capability(
        {"pull_requests.read"},
        "pull_requests.read",
        forge="github",
    )


def test_unsupported_operation_preserves_context_without_transport_details() -> None:
    repo = RepositoryRef(forge="github", owner="hiero", name="bot")

    with pytest.raises(UnsupportedOperationError) as raised:
        require_capability(
            {"issues.read"},
            "pull_requests.read",
            forge="github",
            repo=repo,
        )

    error = raised.value
    assert isinstance(error, VcsError)
    assert isinstance(error, CapabilityMismatchError)
    assert error.forge == "github"
    assert error.capability == "pull_requests.read"
    assert error.repo is repo
    assert str(error) == (
        "Forge 'github' does not support capability "
        "'pull_requests.read' for repository 'hiero/bot'."
    )
    assert error.__cause__ is None
