import pytest

from app.vcs.types import RepositoryRef, normalize_forge


def test_normalize_forge_casefolds_identifier() -> None:
    assert normalize_forge("GitLab.COM") == "gitlab.com"
    assert normalize_forge("GitHub.COM") == "github.com"


def test_normalize_forge_preserves_valid_identifier() -> None:
    assert normalize_forge("gitlab.example.com") == "gitlab.example.com"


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
