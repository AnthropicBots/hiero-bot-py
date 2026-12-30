import pytest

from app.vcs.capabilities import VcsCapability
from app.vcs.errors import (
    CapabilityMismatchError,
    ForgeMismatchError,
    UnsupportedOperationError,
    VcsError,
    require_capability,
    require_forge_match,
    require_operation_capability,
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


@pytest.mark.parametrize("capabilities", [None, 123])
def test_require_capability_rejects_non_collection(
    capabilities: object,
) -> None:
    with pytest.raises(
        TypeError,
        match="capabilities must be a collection",
    ):
        require_capability(
            capabilities,  # type: ignore[arg-type]
            VcsCapability.ISSUES_READ,
            forge="github",
        )


@pytest.mark.parametrize("capabilities", [[123], [None]])
def test_require_capability_rejects_non_string_collection_entries(
    capabilities: list[object],
) -> None:
    with pytest.raises(
        TypeError,
        match="capability identifiers must be strings",
    ):
        require_capability(
            capabilities,  # type: ignore[arg-type]
            VcsCapability.ISSUES_READ,
            forge="github",
        )


@pytest.mark.parametrize("capabilities", [{"issues.read "}, {""}])
def test_require_capability_rejects_invalid_collection_entries(
    capabilities: set[str],
) -> None:
    with pytest.raises(
        ValueError,
        match="capability identifiers must be non-empty and trimmed",
    ):
        require_capability(
            capabilities,
            VcsCapability.ISSUES_READ,
            forge="github",
        )


@pytest.mark.parametrize("capabilities", [None, 123, [123]])
def test_require_operation_capability_rejects_malformed_capabilities(
    capabilities: object,
) -> None:
    with pytest.raises(
        (TypeError, ValueError),
        match="capabilit",
    ):
        require_operation_capability(
            capabilities,  # type: ignore[arg-type]
            "contributors.get_user",
            forge="github",
        )


def test_require_operation_capability_accepts_supported_operation() -> None:
    repository = RepositoryRef(
        forge="github",
        owner="hiero",
        name="bot",
    )

    require_operation_capability(
        {VcsCapability.PULL_REQUESTS_READ},
        "pull_requests.get_pull_request",
        forge="github",
        repository=repository,
    )


def test_require_operation_capability_rejects_missing_write_capability() -> None:
    repository = RepositoryRef(
        forge="github",
        owner="hiero",
        name="bot",
    )

    with pytest.raises(UnsupportedOperationError) as raised:
        require_operation_capability(
            {VcsCapability.ISSUES_READ},
            "issues.post_comment",
            forge="github",
            repository=repository,
        )

    assert raised.value.capability == VcsCapability.ISSUES_WRITE
    assert raised.value.repo is repository


def test_require_operation_capability_rejects_cross_forge_repository() -> None:
    repository = RepositoryRef(
        forge="gitlab.com",
        owner="hiero",
        name="bot",
    )

    with pytest.raises(ForgeMismatchError):
        require_operation_capability(
            {VcsCapability.ISSUES_READ},
            "issues.get_issue",
            forge="github.com",
            repository=repository,
        )


def test_require_operation_capability_rejects_unknown_operation() -> None:
    with pytest.raises(
        ValueError,
        match="No capability mapping exists for VCS operation",
    ):
        require_operation_capability(
            {VcsCapability.ISSUES_READ},
            "issues.unknown_operation",
            forge="github",
        )


def test_require_operation_capability_supports_team_scope() -> None:
    team = TeamRef(
        forge="github.com",
        organization="hiero",
        team="maintainers",
    )

    require_operation_capability(
        {VcsCapability.TEAMS_READ},
        "teams.list_team_members",
        forge="github.com",
        team=team,
    )


def test_require_operation_capability_rejects_missing_repository_scope() -> None:
    with pytest.raises(ValueError, match="requires a repository reference"):
        require_operation_capability(
            {VcsCapability.ISSUES_READ},
            "issues.get_issue",
            forge="github",
        )


def test_require_operation_capability_rejects_missing_team_scope() -> None:
    with pytest.raises(ValueError, match="requires a team reference"):
        require_operation_capability(
            {VcsCapability.TEAMS_READ},
            "teams.list_team_members",
            forge="github",
        )


def test_require_operation_capability_rejects_repository_for_team_operation() -> None:
    repository = RepositoryRef(
        forge="github",
        owner="hiero",
        name="bot",
    )

    with pytest.raises(ValueError, match="requires a team reference"):
        require_operation_capability(
            {VcsCapability.TEAMS_READ},
            "teams.list_team_members",
            forge="github",
            repository=repository,
        )


def test_require_operation_capability_rejects_team_for_repository_operation() -> None:
    team = TeamRef(
        forge="github",
        organization="hiero",
        team="maintainers",
    )

    with pytest.raises(ValueError, match="requires a repository reference"):
        require_operation_capability(
            {VcsCapability.ISSUES_READ},
            "issues.get_issue",
            forge="github",
            team=team,
        )


def test_require_operation_capability_accepts_global_operation() -> None:
    require_operation_capability(
        {VcsCapability.CONTRIBUTORS_READ},
        "contributors.get_user",
        forge="github",
    )


def test_require_operation_capability_rejects_scope_for_global_operation() -> None:
    repository = RepositoryRef(
        forge="github",
        owner="hiero",
        name="bot",
    )

    with pytest.raises(ValueError, match="Global operation"):
        require_operation_capability(
            {VcsCapability.CONTRIBUTORS_READ},
            "contributors.get_user",
            forge="github",
            repository=repository,
        )
