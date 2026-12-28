import pytest

from app.vcs.capabilities import VcsCapability
from app.vcs.errors import (
    CapabilityMismatchError,
    ForgeMismatchError,
    UnsupportedOperationError,
    VcsError,
    require_capability,
    require_forge_match,
)
from app.vcs.types import RepositoryRef, TeamRef


def test_require_forge_match_accepts_matching_repository() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="hiero",
        name="bot",
    )

    require_forge_match("github.com", repository)


def test_require_forge_match_rejects_mismatched_repository() -> None:
    repository = RepositoryRef(
        forge="gitlab.com",
        owner="hiero",
        name="bot",
    )

    with pytest.raises(ForgeMismatchError) as raised:
        require_forge_match("github.com", repository)

    error = raised.value
    assert isinstance(error, VcsError)
    assert error.client_forge == "github.com"
    assert error.reference_forge == "gitlab.com"
    assert "github.com" in str(error)
    assert "gitlab.com" in str(error)


def test_require_forge_match_accepts_matching_team() -> None:
    team = TeamRef(
        forge="github.com",
        organization="hiero",
        team="maintainers",
    )

    require_forge_match("github.com", team)


def test_require_forge_match_rejects_mismatched_team() -> None:
    team = TeamRef(
        forge="gitlab.com",
        organization="hiero",
        team="maintainers",
    )

    with pytest.raises(ForgeMismatchError):
        require_forge_match("github.com", team)


def test_require_forge_match_normalizes_client_forge() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="hiero",
        name="bot",
    )

    require_forge_match("GitHub.COM", repository)


def test_require_capability_accepts_advertised_capability() -> None:
    require_capability(
        {VcsCapability.PULL_REQUESTS_READ},
        VcsCapability.PULL_REQUESTS_READ,
        forge="github",
    )


def test_unsupported_operation_preserves_context_without_transport_details() -> None:
    repo = RepositoryRef(forge="github", owner="hiero", name="bot")

    with pytest.raises(UnsupportedOperationError) as raised:
        require_capability(
            {VcsCapability.ISSUES_READ},
            VcsCapability.PULL_REQUESTS_READ,
            forge="github",
            repo=repo,
        )

    error = raised.value
    assert isinstance(error, VcsError)
    assert isinstance(error, CapabilityMismatchError)
    assert error.forge == "github"
    assert error.capability == VcsCapability.PULL_REQUESTS_READ
    assert error.repo is repo
    assert str(error) == (
        "Forge 'github' does not support capability "
        "'pull_requests.read' for repository 'hiero/bot'."
    )
    assert error.__cause__ is None


def test_require_capability_rejects_legacy_broad_identifier() -> None:
    with pytest.raises(
        UnsupportedOperationError,
        match="does not support capability 'pull_requests.read'",
    ):
        require_capability(
            {"pull_requests"},
            VcsCapability.PULL_REQUESTS_READ,
            forge="github",
        )


def test_require_capability_rejects_empty_identifier() -> None:
    with pytest.raises(ValueError, match="non-empty and trimmed"):
        require_capability(
            {VcsCapability.ISSUES_READ},
            "",
            forge="github",
        )


def test_require_capability_rejects_non_string_identifier() -> None:
    with pytest.raises(TypeError, match="capability must be a string"):
        require_capability(
            {VcsCapability.ISSUES_READ},
            123,  # type: ignore[arg-type]
            forge="github",
        )
