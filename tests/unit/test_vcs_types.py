import pytest

from app.vcs.types import RepositoryRef, TeamRef, normalize_forge


def test_normalize_forge_casefolds_identifier() -> None:
    assert normalize_forge("GitLab.COM") == "gitlab.com"
    assert normalize_forge("GitHub.COM") == "github.com"


def test_normalize_forge_preserves_valid_identifier() -> None:
    assert normalize_forge("gitlab.example.com") == "gitlab.example.com"


def test_normalize_forge_accepts_custom_identifiers() -> None:
    assert normalize_forge("my_custom-forge") == "my_custom-forge"
    assert normalize_forge("internal.forge_01") == "internal.forge_01"


@pytest.mark.parametrize(
    "forge",
    [
        "",
        " ",
        " gitlab.com",
        "gitlab.com ",
        "git lab",
        "git:lab",
        "git/lab",
        "git\\lab",
        "github@com",
        "github!com",
        "github#com",
        "github?com",
        "github\ncom",
        "github\x00com",
        "éforge",
        "-github",
        "github-",
        ".github",
        "github.",
    ],
)
def test_normalize_forge_rejects_invalid_identifier(forge: str) -> None:
    with pytest.raises(ValueError):
        normalize_forge(forge)


def test_normalize_forge_rejects_non_string_value() -> None:
    with pytest.raises(TypeError, match="forge must be a string"):
        normalize_forge(123)  # type: ignore[arg-type]


def test_repository_ref_formats_identity() -> None:
    ref = RepositoryRef(forge="github", owner="hiero", name="bot")

    assert ref.full_name == "hiero/bot"
    assert ref.canonical_key == "github:hiero/bot"


def test_repository_ref_supports_nested_namespaces() -> None:
    ref = RepositoryRef(
        forge="gitlab.com",
        owner="department/platform",
        name="project",
    )

    assert ref.full_name == "department/platform/project"
    assert ref.canonical_key == "gitlab.com:department/platform/project"


def test_repository_ref_normalizes_forge_identifier() -> None:
    ref = RepositoryRef(
        forge="GitLab.COM",
        owner="department/platform",
        name="Project",
    )

    assert ref.forge == "gitlab.com"
    assert ref.canonical_key == "gitlab.com:department/platform/Project"


def test_repository_ref_preserves_owner_and_name_casing() -> None:
    ref = RepositoryRef(
        forge="github.com",
        owner="MyOrganization/SubTeam",
        name="MyRepository",
    )

    assert ref.owner == "MyOrganization/SubTeam"
    assert ref.name == "MyRepository"
    assert ref.full_name == "MyOrganization/SubTeam/MyRepository"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("forge", ""),
        ("forge", " "),
        ("forge", "git lab"),
        ("forge", "git:lab"),
        ("forge", "git/lab"),
        ("forge", "git\\lab"),
        ("owner", ""),
        ("owner", " "),
        ("owner", "team/"),
        ("owner", "/team"),
        ("owner", "team//subteam"),
        ("owner", "team\\subteam"),
        ("name", ""),
        ("name", " "),
        ("name", "bot "),
        ("name", "bot/api"),
        ("name", "bot\\api"),
    ],
)
def test_repository_ref_rejects_invalid_identity(
    field: str,
    value: str,
) -> None:
    parts = {"forge": "github", "owner": "hiero", "name": "bot"}
    parts[field] = value

    with pytest.raises(ValueError):
        RepositoryRef(**parts)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("forge", 123),
        ("owner", None),
        ("name", ["bot"]),
    ],
)
def test_repository_ref_rejects_non_string_values(
    field: str,
    value: object,
) -> None:
    parts = {"forge": "github", "owner": "hiero", "name": "bot"}
    parts[field] = value

    with pytest.raises(TypeError):
        RepositoryRef(**parts)


def test_team_ref_formats_identity() -> None:
    ref = TeamRef(
        forge="github",
        organization="hiero",
        team="maintainers",
    )

    assert ref.forge == "github"
    assert ref.canonical_key == "github:hiero/maintainers"


def test_team_ref_normalizes_forge_and_preserves_casing() -> None:
    ref = TeamRef(
        forge="GitHub.COM",
        organization="MyOrganization",
        team="CoreTeam",
    )

    assert ref.forge == "github.com"
    assert ref.organization == "MyOrganization"
    assert ref.team == "CoreTeam"
    assert ref.canonical_key == "github.com:MyOrganization/CoreTeam"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("forge", ""),
        ("forge", "git lab"),
        ("organization", ""),
        ("organization", " org"),
        ("organization", "org/team"),
        ("organization", "org\\team"),
        ("team", ""),
        ("team", " team"),
        ("team", "team/subteam"),
        ("team", "team\\subteam"),
    ],
)
def test_team_ref_rejects_invalid_identity(
    field: str,
    value: str,
) -> None:
    parts = {
        "forge": "github",
        "organization": "hiero",
        "team": "maintainers",
    }
    parts[field] = value

    with pytest.raises(ValueError):
        TeamRef(**parts)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("forge", 123),
        ("organization", None),
        ("team", ["maintainers"]),
    ],
)
def test_team_ref_rejects_non_string_values(
    field: str,
    value: object,
) -> None:
    parts = {
        "forge": "github",
        "organization": "hiero",
        "team": "maintainers",
    }
    parts[field] = value

    with pytest.raises(TypeError):
        TeamRef(**parts)



@pytest.mark.parametrize(
    "segment",
    [
        ".",
        "..",
        "name?query",
        "name#fragment",
        "name%2Fsegment",
        "name\\segment",
        "name\x00segment",
        "name\nsegment",
        "name\x7fsegment",
        "name\x85segment",
    ],
)
def test_repository_ref_rejects_unsafe_path_segments(segment: str) -> None:
    with pytest.raises(ValueError):
        RepositoryRef(
            forge="github.com",
            owner="hiero",
            name=segment,
        )


@pytest.mark.parametrize(
    "owner",
    [
        ".",
        "..",
        "department/..",
        "department/.",
        "department/team?query",
        "department/team#fragment",
        "department/team%2Fsubteam",
        "department/team\x00subteam",
        "department/team\x7fsubteam",
    ],
)
def test_repository_ref_rejects_unsafe_owner_segments(owner: str) -> None:
    with pytest.raises(ValueError):
        RepositoryRef(
            forge="gitlab.com",
            owner=owner,
            name="project",
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("organization", "."),
        ("organization", ".."),
        ("organization", "org?query"),
        ("organization", "org#fragment"),
        ("organization", "org%2Fteam"),
        ("organization", "org\x00team"),
        ("team", "."),
        ("team", ".."),
        ("team", "team?query"),
        ("team", "team#fragment"),
        ("team", "team%2Fsubteam"),
        ("team", "team\x7fsubteam"),
    ],
)
def test_team_ref_rejects_unsafe_path_segments(
    field: str,
    value: str,
) -> None:
    parts = {
        "forge": "github.com",
        "organization": "hiero",
        "team": "maintainers",
    }
    parts[field] = value

    with pytest.raises(ValueError):
        TeamRef(**parts)


def test_repository_ref_preserves_safe_nested_gitlab_namespace() -> None:
    ref = RepositoryRef(
        forge="gitlab.com",
        owner="department/platform/backend",
        name="project",
    )

    assert ref.owner == "department/platform/backend"
    assert ref.full_name == "department/platform/backend/project"
