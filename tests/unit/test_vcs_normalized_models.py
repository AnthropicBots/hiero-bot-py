import pytest

from app.vcs.models import (
    CiCheckSuite,
    CiStatus,
    CombinedCiStatus,
    Contributor,
    Issue,
    IssueComment,
    Label,
    PullRequest,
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


def test_issue_labels_are_immutable_snapshot(
    repository: RepositoryRef,
) -> None:
    source_labels = ["bug", "documentation"]

    issue = Issue(
        repository=repository,
        number=42,
        title="Example issue",
        state="open",
        labels=source_labels,
    )

    source_labels.append("enhancement")

    assert issue.labels == ("bug", "documentation")
    assert isinstance(issue.labels, tuple)


def test_pull_request_labels_are_immutable_snapshot(
    repository: RepositoryRef,
) -> None:
    source_labels = ["bug", "feature"]

    pull_request = PullRequest(
        repository=repository,
        number=43,
        title="Example pull request",
        state="open",
        labels=source_labels,
    )

    source_labels.append("documentation")

    assert pull_request.labels == ("bug", "feature")
    assert isinstance(pull_request.labels, tuple)


def test_issue_and_pull_request_default_labels_are_tuples(
    repository: RepositoryRef,
) -> None:
    issue = Issue(
        repository=repository,
        number=42,
        title="Example issue",
        state="open",
    )
    pull_request = PullRequest(
        repository=repository,
        number=43,
        title="Example pull request",
        state="open",
    )

    assert issue.labels == ()
    assert pull_request.labels == ()
    assert isinstance(issue.labels, tuple)
    assert isinstance(pull_request.labels, tuple)


@pytest.mark.parametrize("labels", ["bug", b"bug", {"bug"}])
def test_issue_rejects_non_list_or_tuple_labels(
    repository: RepositoryRef,
    labels: object,
) -> None:
    with pytest.raises(TypeError, match="labels must be a list or tuple"):
        Issue(
            repository=repository,
            number=42,
            title="Example issue",
            state="open",
            labels=labels,  # type: ignore[arg-type]
        )


def test_issue_rejects_non_string_label(
    repository: RepositoryRef,
) -> None:
    with pytest.raises(TypeError, match="labels must contain only strings"):
        Issue(
            repository=repository,
            number=42,
            title="Example issue",
            state="open",
            labels=["bug", 123],  # type: ignore[list-item]
        )


def test_pull_request_rejects_non_string_label(
    repository: RepositoryRef,
) -> None:
    with pytest.raises(TypeError, match="labels must contain only strings"):
        PullRequest(
            repository=repository,
            number=43,
            title="Example pull request",
            state="open",
            labels=["feature", None],  # type: ignore[list-item]
        )


def test_combined_ci_status_snapshots_valid_statuses(
    repository: RepositoryRef,
) -> None:
    source_statuses = [
        CiStatus(context="lint", state="success"),
    ]

    combined = CombinedCiStatus(
        repository=repository,
        revision="abc123",
        state="success",
        statuses=source_statuses,
        total_count=1,
    )

    source_statuses.clear()

    assert len(combined.statuses) == 1
    assert isinstance(combined.statuses, tuple)


@pytest.mark.parametrize(
    "statuses",
    [
        "invalid",
        b"invalid",
        [object()],
        [None],
    ],
)
def test_combined_ci_status_rejects_invalid_statuses(
    repository: RepositoryRef,
    statuses: object,
) -> None:
    with pytest.raises(TypeError):
        CombinedCiStatus(
            repository=repository,
            revision="abc123",
            state="success",
            statuses=statuses,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("revision", 123),
        ("state", None),
    ],
)
def test_combined_ci_status_rejects_non_string_fields(
    repository: RepositoryRef,
    field: str,
    value: object,
) -> None:
    with pytest.raises(TypeError):
        CombinedCiStatus(
            repository=repository,
            revision="abc123",
            state="success",
            **{field: value},
        )


@pytest.mark.parametrize("total_count", [True, False, 1.5, "2"])
def test_combined_ci_status_rejects_non_integer_total_count(
    repository: RepositoryRef,
    total_count: object,
) -> None:
    with pytest.raises(TypeError, match="total_count must be an integer or None"):
        CombinedCiStatus(
            repository=repository,
            revision="abc123",
            state="success",
            total_count=total_count,  # type: ignore[arg-type]
        )
