import pytest

from app.vcs.types import RepositoryRef


def test_repository_ref_formats_identity() -> None:
    ref = RepositoryRef(forge="github", owner="hiero", name="bot")

    assert ref.full_name == "hiero/bot"
    assert ref.canonical_key == "github:hiero/bot"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("forge", ""),
        ("owner", " "),
        ("name", "bot "),
        ("owner", "team/subteam"),
        ("name", "bot/api"),
        ("forge", "git:hub"),
    ],
)
def test_repository_ref_rejects_invalid_identity(field: str, value: str) -> None:
    parts = {"forge": "github", "owner": "hiero", "name": "bot"}
    parts[field] = value

    with pytest.raises(ValueError):
        RepositoryRef(**parts)
