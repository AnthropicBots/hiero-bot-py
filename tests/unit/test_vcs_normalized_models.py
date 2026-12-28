import pytest

from app.vcs.models import (
    CiCheckSuite,
    Contributor,
    IssueComment,
    Label,
    PullRequestFile,
    RepositoryPermission,
    TimelineEvent,
)
from app.vcs.types import RepositoryRef


@pytest.fixture
def repository() -> RepositoryRef:
    return RepositoryRef(
        forge="github.com",
        owner="hiero",
        name="bot",
    )


def build_models(
    repository: RepositoryRef,
    metadata: dict[str, object],
) -> list[object]:
    contributor = Contributor(
        id="user-1",
        username="contributor",
    )

    return [
        IssueComment(
            repository=repository,
            issue_number=42,
            comment_id="comment-1",
            body="Example comment",
            metadata=metadata,
        ),
        TimelineEvent(
            repository=repository,
            issue_number=42,
            event_type="labeled",
            metadata=metadata,
        ),
        Label(
            repository=repository,
            name="bug",
            metadata=metadata,
        ),
        PullRequestFile(
            repository=repository,
            pull_request_number=42,
            path="app/example.py",
            metadata=metadata,
        ),
        CiCheckSuite(
            repository=repository,
            suite_id="suite-1",
            revision="abc123",
            metadata=metadata,
        ),
        RepositoryPermission(
            repository=repository,
            contributor=contributor,
            permission="write",
            metadata=metadata,
        ),
    ]


def test_normalized_models_preserve_metadata_snapshot(
    repository: RepositoryRef,
) -> None:
    source_metadata: dict[str, object] = {
        "provider": "example-forge",
        "provider_id": 123,
    }

    models = build_models(repository, source_metadata)

    source_metadata["provider"] = "modified"
    source_metadata["new_field"] = "new value"

    for model in models:
        assert model.metadata["provider"] == "example-forge"
        assert model.metadata["provider_id"] == 123
        assert "new_field" not in model.metadata


def test_normalized_models_expose_read_only_metadata(
    repository: RepositoryRef,
) -> None:
    models = build_models(
        repository,
        {"provider": "example-forge"},
    )

    for model in models:
        with pytest.raises(TypeError):
            model.metadata["provider"] = "modified"


def test_normalized_models_use_independent_default_metadata(
    repository: RepositoryRef,
) -> None:
    first = Label(repository=repository, name="bug")
    second = Label(repository=repository, name="feature")

    assert first.metadata == {}
    assert second.metadata == {}
    assert first.metadata is not second.metadata

    with pytest.raises(TypeError):
        first.metadata["provider"] = "example-forge"

    assert second.metadata == {}
