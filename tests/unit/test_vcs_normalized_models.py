from collections.abc import Mapping
from datetime import UTC, datetime

import pytest

from app.vcs.models import (
    CiCheck,
    CiCheckSuite,
    CiStatus,
    CombinedCiStatus,
    Commit,
    Contributor,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestFile,
    Repository,
    RepositoryPermission,
    Review,
    TimelineEvent,
    WebhookEntity,
    WebhookEvent,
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


# Contributor validation


@pytest.mark.parametrize(
    "field",
    ["id", "name", "username", "email", "web_url"],
)
@pytest.mark.parametrize("value", [123, True, object()])
def test_contributor_rejects_non_string_optional_fields(
    field: str,
    value: object,
) -> None:
    values: dict[str, object] = {
        "id": None,
        "name": None,
        "username": None,
        "email": None,
        "web_url": None,
    }
    values[field] = value

    with pytest.raises(
        TypeError,
        match=f"{field} must be a string or None",
    ):
        Contributor(**values)  # type: ignore[arg-type]


def test_contributor_accepts_optional_string_fields() -> None:
    contributor = Contributor(
        id="user-1",
        name="Example User",
        username="example",
        email="example@example.com",
        web_url="https://example.com/users/example",
    )

    assert contributor.id == "user-1"
    assert contributor.name == "Example User"
    assert contributor.username == "example"
    assert contributor.email == "example@example.com"
    assert contributor.web_url == "https://example.com/users/example"


def test_contributor_accepts_none_for_optional_fields() -> None:
    contributor = Contributor()

    assert contributor.id is None
    assert contributor.name is None
    assert contributor.username is None
    assert contributor.email is None
    assert contributor.web_url is None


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


@pytest.mark.parametrize("number", [0, -1])
def test_issue_rejects_non_positive_number(
    repository: RepositoryRef,
    number: int,
) -> None:
    with pytest.raises(ValueError, match="number must be positive"):
        Issue(
            repository=repository,
            number=number,
            title="Example issue",
            state="open",
        )


@pytest.mark.parametrize("number", [True, False, 1.5, "42"])
def test_issue_rejects_non_integer_number(
    repository: RepositoryRef,
    number: object,
) -> None:
    with pytest.raises(TypeError, match="number must be a positive integer"):
        Issue(
            repository=repository,
            number=number,  # type: ignore[arg-type]
            title="Example issue",
            state="open",
        )


@pytest.mark.parametrize("number", [0, -1])
def test_pull_request_rejects_non_positive_number(
    repository: RepositoryRef,
    number: int,
) -> None:
    with pytest.raises(ValueError, match="number must be positive"):
        PullRequest(
            repository=repository,
            number=number,
            title="Example pull request",
            state="open",
        )


@pytest.mark.parametrize("number", [True, False, 1.5, "43"])
def test_pull_request_rejects_non_integer_number(
    repository: RepositoryRef,
    number: object,
) -> None:
    with pytest.raises(TypeError, match="number must be a positive integer"):
        PullRequest(
            repository=repository,
            number=number,  # type: ignore[arg-type]
            title="Example pull request",
            state="open",
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", ""),
        ("title", " "),
        ("state", ""),
        ("state", " "),
    ],
)
def test_issue_rejects_empty_or_untrimmed_required_strings(
    repository: RepositoryRef,
    field: str,
    value: str,
) -> None:
    values = {
        "number": 42,
        "title": "Example issue",
        "state": "open",
    }
    values[field] = value

    with pytest.raises(ValueError, match="must be non-empty and trimmed"):
        Issue(repository=repository, **values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", 123),
        ("state", None),
    ],
)
def test_issue_rejects_non_string_required_fields(
    repository: RepositoryRef,
    field: str,
    value: object,
) -> None:
    values = {
        "number": 42,
        "title": "Example issue",
        "state": "open",
    }
    values[field] = value

    with pytest.raises(TypeError, match="must be a string"):
        Issue(repository=repository, **values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", ""),
        ("title", " "),
        ("state", ""),
        ("state", " "),
    ],
)
def test_pull_request_rejects_empty_or_untrimmed_required_strings(
    repository: RepositoryRef,
    field: str,
    value: str,
) -> None:
    values = {
        "number": 43,
        "title": "Example pull request",
        "state": "open",
    }
    values[field] = value

    with pytest.raises(ValueError, match="must be non-empty and trimmed"):
        PullRequest(repository=repository, **values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", 123),
        ("state", None),
    ],
)
def test_pull_request_rejects_non_string_required_fields(
    repository: RepositoryRef,
    field: str,
    value: object,
) -> None:
    values = {
        "number": 43,
        "title": "Example pull request",
        "state": "open",
    }
    values[field] = value

    with pytest.raises(TypeError, match="must be a string"):
        PullRequest(repository=repository, **values)


@pytest.mark.parametrize("number", [0, -1])
def test_review_rejects_non_positive_pull_request_number(
    repository: RepositoryRef,
    number: int,
) -> None:
    with pytest.raises(ValueError, match="pull_request_number must be positive"):
        Review(
            repository=repository,
            pull_request_number=number,
            state="approved",
        )


@pytest.mark.parametrize(
    "number",
    [True, False, 1.5, "42"],
)
def test_review_rejects_non_integer_pull_request_number(
    repository: RepositoryRef,
    number: object,
) -> None:
    with pytest.raises(
        TypeError,
        match="pull_request_number must be a positive integer",
    ):
        Review(
            repository=repository,
            pull_request_number=number,  # type: ignore[arg-type]
            state="approved",
        )


@pytest.mark.parametrize("state", ["", " "])
def test_review_rejects_empty_or_untrimmed_state(
    repository: RepositoryRef,
    state: str,
) -> None:
    with pytest.raises(ValueError, match="state must be non-empty and trimmed"):
        Review(
            repository=repository,
            pull_request_number=42,
            state=state,
        )


@pytest.mark.parametrize("state", [123, None])
def test_review_rejects_non_string_state(
    repository: RepositoryRef,
    state: object,
) -> None:
    with pytest.raises(TypeError, match="state must be a string"):
        Review(
            repository=repository,
            pull_request_number=42,
            state=state,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("revision", ["", " "])
def test_commit_rejects_empty_or_untrimmed_revision(
    revision: str,
) -> None:
    with pytest.raises(ValueError, match="revision must be non-empty and trimmed"):
        Commit(revision=revision, message="Example commit")


@pytest.mark.parametrize("revision", [123, None])
def test_commit_rejects_non_string_revision(
    revision: object,
) -> None:
    with pytest.raises(TypeError, match="revision must be a string"):
        Commit(
            revision=revision,  # type: ignore[arg-type]
            message="Example commit",
        )


@pytest.mark.parametrize("message", [123, None])
def test_commit_rejects_non_string_message(
    message: object,
) -> None:
    with pytest.raises(TypeError, match="message must be a string"):
        Commit(
            revision="abc123",
            message=message,  # type: ignore[arg-type]
        )


def test_commit_allows_empty_message() -> None:
    commit = Commit(revision="abc123", message="")

    assert commit.message == ""


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", ""),
        ("name", " "),
        ("status", ""),
        ("status", " "),
    ],
)
def test_ci_check_rejects_empty_or_untrimmed_required_strings(
    field: str,
    value: str,
) -> None:
    values = {
        "name": "lint",
        "status": "success",
    }
    values[field] = value

    with pytest.raises(ValueError, match="must be non-empty and trimmed"):
        CiCheck(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("name", 123),
        ("status", None),
    ],
)
def test_ci_check_rejects_non_string_required_fields(
    field: str,
    value: object,
) -> None:
    values = {
        "name": "lint",
        "status": "success",
    }
    values[field] = value

    with pytest.raises(TypeError, match="must be a string"):
        CiCheck(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("context", ""),
        ("context", " "),
        ("state", ""),
        ("state", " "),
    ],
)
def test_ci_status_rejects_empty_or_untrimmed_required_strings(
    field: str,
    value: str,
) -> None:
    values = {
        "context": "lint",
        "state": "success",
    }
    values[field] = value

    with pytest.raises(ValueError, match="must be non-empty and trimmed"):
        CiStatus(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("context", 123),
        ("state", None),
    ],
)
def test_ci_status_rejects_non_string_required_fields(
    field: str,
    value: object,
) -> None:
    values = {
        "context": "lint",
        "state": "success",
    }
    values[field] = value

    with pytest.raises(TypeError, match="must be a string"):
        CiStatus(**values)


# WebhookEvent validation


@pytest.mark.parametrize("event_type", ["", " "])
def test_webhook_event_rejects_empty_or_untrimmed_event_type(
    event_type: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="event_type must be non-empty and trimmed",
    ):
        WebhookEvent(event_type=event_type)


@pytest.mark.parametrize("event_type", [123, None])
def test_webhook_event_rejects_non_string_event_type(
    event_type: object,
) -> None:
    with pytest.raises(TypeError, match="event_type must be a string"):
        WebhookEvent(event_type=event_type)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "entity",
    [
        None,
        Repository(
            ref=RepositoryRef(
                forge="github.com",
                owner="owner",
                name="repo",
            )
        ),
        Issue(
            repository=RepositoryRef(
                forge="github.com",
                owner="owner",
                name="repo",
            ),
            number=1,
            title="Test issue",
            state="open",
        ),
    ],
)
def test_webhook_event_accepts_supported_entity_types(
    entity: WebhookEntity | None,
) -> None:
    event = WebhookEvent(
        event_type="issues",
        entity=entity,
    )

    assert event.entity is entity


def test_webhook_event_rejects_unsupported_entity() -> None:
    with pytest.raises(
        TypeError,
        match="entity must be a supported WebhookEntity or None",
    ):
        WebhookEvent(
            event_type="issues",
            entity=object(),  # type: ignore[arg-type]
        )


# IssueComment validation


@pytest.mark.parametrize("number", [0, -1])
def test_issue_comment_rejects_non_positive_issue_number(
    repository: RepositoryRef,
    number: int,
) -> None:
    with pytest.raises(ValueError, match="issue_number must be positive"):
        IssueComment(
            repository=repository,
            issue_number=number,
            comment_id="comment-1",
            body="Example comment",
        )


@pytest.mark.parametrize("number", [True, False, 1.5, "42"])
def test_issue_comment_rejects_non_integer_issue_number(
    repository: RepositoryRef,
    number: object,
) -> None:
    with pytest.raises(
        TypeError,
        match="issue_number must be a positive integer",
    ):
        IssueComment(
            repository=repository,
            issue_number=number,  # type: ignore[arg-type]
            comment_id="comment-1",
            body="Example comment",
        )


@pytest.mark.parametrize("comment_id", ["", " "])
def test_issue_comment_rejects_empty_or_untrimmed_comment_id(
    repository: RepositoryRef,
    comment_id: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="comment_id must be non-empty and trimmed",
    ):
        IssueComment(
            repository=repository,
            issue_number=42,
            comment_id=comment_id,
            body="Example comment",
        )


@pytest.mark.parametrize("comment_id", [123, None])
def test_issue_comment_rejects_non_string_comment_id(
    repository: RepositoryRef,
    comment_id: object,
) -> None:
    with pytest.raises(TypeError, match="comment_id must be a string"):
        IssueComment(
            repository=repository,
            issue_number=42,
            comment_id=comment_id,  # type: ignore[arg-type]
            body="Example comment",
        )


# TimelineEvent validation


@pytest.mark.parametrize("number", [0, -1])
def test_timeline_event_rejects_non_positive_issue_number(
    repository: RepositoryRef,
    number: int,
) -> None:
    with pytest.raises(ValueError, match="issue_number must be positive"):
        TimelineEvent(
            repository=repository,
            issue_number=number,
            event_type="labeled",
        )


@pytest.mark.parametrize("number", [True, False, 1.5, "42"])
def test_timeline_event_rejects_non_integer_issue_number(
    repository: RepositoryRef,
    number: object,
) -> None:
    with pytest.raises(
        TypeError,
        match="issue_number must be a positive integer",
    ):
        TimelineEvent(
            repository=repository,
            issue_number=number,  # type: ignore[arg-type]
            event_type="labeled",
        )


@pytest.mark.parametrize("event_type", ["", " "])
def test_timeline_event_rejects_empty_or_untrimmed_event_type(
    repository: RepositoryRef,
    event_type: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="event_type must be non-empty and trimmed",
    ):
        TimelineEvent(
            repository=repository,
            issue_number=42,
            event_type=event_type,
        )


@pytest.mark.parametrize("event_type", [123, None])
def test_timeline_event_rejects_non_string_event_type(
    repository: RepositoryRef,
    event_type: object,
) -> None:
    with pytest.raises(TypeError, match="event_type must be a string"):
        TimelineEvent(
            repository=repository,
            issue_number=42,
            event_type=event_type,  # type: ignore[arg-type]
        )


# Label validation


@pytest.mark.parametrize("name", ["", " "])
def test_label_rejects_empty_or_untrimmed_name(
    repository: RepositoryRef,
    name: str,
) -> None:
    with pytest.raises(ValueError, match="name must be non-empty and trimmed"):
        Label(repository=repository, name=name)


@pytest.mark.parametrize("name", [123, None])
def test_label_rejects_non_string_name(
    repository: RepositoryRef,
    name: object,
) -> None:
    with pytest.raises(TypeError, match="name must be a string"):
        Label(
            repository=repository,
            name=name,  # type: ignore[arg-type]
        )


# PullRequestFile validation


@pytest.mark.parametrize("number", [0, -1])
def test_pull_request_file_rejects_non_positive_number(
    repository: RepositoryRef,
    number: int,
) -> None:
    with pytest.raises(
        ValueError,
        match="pull_request_number must be positive",
    ):
        PullRequestFile(
            repository=repository,
            pull_request_number=number,
            path="app/example.py",
        )


@pytest.mark.parametrize("number", [True, False, 1.5, "42"])
def test_pull_request_file_rejects_non_integer_number(
    repository: RepositoryRef,
    number: object,
) -> None:
    with pytest.raises(
        TypeError,
        match="pull_request_number must be a positive integer",
    ):
        PullRequestFile(
            repository=repository,
            pull_request_number=number,  # type: ignore[arg-type]
            path="app/example.py",
        )


@pytest.mark.parametrize("path", ["", " "])
def test_pull_request_file_rejects_empty_or_untrimmed_path(
    repository: RepositoryRef,
    path: str,
) -> None:
    with pytest.raises(ValueError, match="path must be non-empty and trimmed"):
        PullRequestFile(
            repository=repository,
            pull_request_number=42,
            path=path,
        )


@pytest.mark.parametrize("path", [123, None])
def test_pull_request_file_rejects_non_string_path(
    repository: RepositoryRef,
    path: object,
) -> None:
    with pytest.raises(TypeError, match="path must be a string"):
        PullRequestFile(
            repository=repository,
            pull_request_number=42,
            path=path,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "field",
    ["additions", "deletions", "changes"],
)
@pytest.mark.parametrize("value", [-1, -10])
def test_pull_request_file_rejects_negative_counters(
    repository: RepositoryRef,
    field: str,
    value: int,
) -> None:
    values: dict[str, object] = {
        "repository": repository,
        "pull_request_number": 42,
        "path": "app/example.py",
        "additions": 1,
        "deletions": 1,
        "changes": 2,
    }
    values[field] = value

    with pytest.raises(
        ValueError,
        match=f"{field} must not be negative",
    ):
        PullRequestFile(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "field",
    ["additions", "deletions", "changes"],
)
@pytest.mark.parametrize("value", [True, False, 1.5, "2"])
def test_pull_request_file_rejects_non_integer_counters(
    repository: RepositoryRef,
    field: str,
    value: object,
) -> None:
    values: dict[str, object] = {
        "repository": repository,
        "pull_request_number": 42,
        "path": "app/example.py",
        "additions": 1,
        "deletions": 1,
        "changes": 2,
    }
    values[field] = value

    with pytest.raises(
        TypeError,
        match=f"{field} must be a non-negative integer",
    ):
        PullRequestFile(**values)  # type: ignore[arg-type]


def test_pull_request_file_allows_none_counters(
    repository: RepositoryRef,
) -> None:
    file = PullRequestFile(
        repository=repository,
        pull_request_number=42,
        path="app/example.py",
    )

    assert file.additions is None
    assert file.deletions is None
    assert file.changes is None


# CiCheckSuite validation


@pytest.mark.parametrize("suite_id", ["", " "])
def test_ci_check_suite_rejects_empty_or_untrimmed_suite_id(
    repository: RepositoryRef,
    suite_id: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="suite_id must be non-empty and trimmed",
    ):
        CiCheckSuite(
            repository=repository,
            suite_id=suite_id,
            revision="abc123",
        )


@pytest.mark.parametrize("suite_id", [123, None])
def test_ci_check_suite_rejects_non_string_suite_id(
    repository: RepositoryRef,
    suite_id: object,
) -> None:
    with pytest.raises(TypeError, match="suite_id must be a string"):
        CiCheckSuite(
            repository=repository,
            suite_id=suite_id,  # type: ignore[arg-type]
            revision="abc123",
        )


@pytest.mark.parametrize("revision", ["", " "])
def test_ci_check_suite_rejects_empty_or_untrimmed_revision(
    repository: RepositoryRef,
    revision: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="revision must be non-empty and trimmed",
    ):
        CiCheckSuite(
            repository=repository,
            suite_id="suite-1",
            revision=revision,
        )


@pytest.mark.parametrize("revision", [123, None])
def test_ci_check_suite_rejects_non_string_revision(
    repository: RepositoryRef,
    revision: object,
) -> None:
    with pytest.raises(TypeError, match="revision must be a string"):
        CiCheckSuite(
            repository=repository,
            suite_id="suite-1",
            revision=revision,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("checks_count", [-1, -10])
def test_ci_check_suite_rejects_negative_checks_count(
    repository: RepositoryRef,
    checks_count: int,
) -> None:
    with pytest.raises(
        ValueError,
        match="checks_count must not be negative",
    ):
        CiCheckSuite(
            repository=repository,
            suite_id="suite-1",
            revision="abc123",
            checks_count=checks_count,
        )


@pytest.mark.parametrize("checks_count", [True, False, 1.5, "2"])
def test_ci_check_suite_rejects_non_integer_checks_count(
    repository: RepositoryRef,
    checks_count: object,
) -> None:
    with pytest.raises(
        TypeError,
        match="checks_count must be a non-negative integer",
    ):
        CiCheckSuite(
            repository=repository,
            suite_id="suite-1",
            revision="abc123",
            checks_count=checks_count,  # type: ignore[arg-type]
        )


def test_ci_check_suite_allows_none_checks_count(
    repository: RepositoryRef,
) -> None:
    suite = CiCheckSuite(
        repository=repository,
        suite_id="suite-1",
        revision="abc123",
    )

    assert suite.checks_count is None


# RepositoryPermission validation


@pytest.mark.parametrize("permission", ["", " "])
def test_repository_permission_rejects_empty_or_untrimmed_permission(
    repository: RepositoryRef,
    permission: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="permission must be non-empty and trimmed",
    ):
        RepositoryPermission(
            repository=repository,
            contributor=Contributor(username="contributor"),
            permission=permission,
        )


@pytest.mark.parametrize("permission", [123, None])
def test_repository_permission_rejects_non_string_permission(
    repository: RepositoryRef,
    permission: object,
) -> None:
    with pytest.raises(TypeError, match="permission must be a string"):
        RepositoryPermission(
            repository=repository,
            contributor=Contributor(username="contributor"),
            permission=permission,  # type: ignore[arg-type]
        )


def test_normalized_models_freeze_nested_metadata(
    repository: RepositoryRef,
) -> None:
    source_metadata: dict[str, object] = {
        "provider": "example-forge",
        "nested": {
            "settings": {
                "enabled": True,
            },
            "tags": ["bug", "security"],
        },
        "items": ["first", "second"],
    }

    models = build_models(repository, source_metadata)

    for model in models:
        nested = model.metadata["nested"]
        assert isinstance(nested, Mapping)

        settings = nested["settings"]
        assert isinstance(settings, Mapping)
        assert settings["enabled"] is True

        assert nested["tags"] == ("bug", "security")
        assert model.metadata["items"] == ("first", "second")

        with pytest.raises(TypeError):
            nested["new_key"] = "value"

        with pytest.raises(TypeError):
            settings["enabled"] = False

        with pytest.raises(AttributeError):
            nested["tags"].append("new-tag")

        with pytest.raises(AttributeError):
            model.metadata["items"].append("third")


def test_normalized_models_snapshot_nested_source_metadata(
    repository: RepositoryRef,
) -> None:
    source_nested = {
        "settings": {
            "enabled": True,
        },
        "tags": ["bug", "security"],
    }
    source_metadata: dict[str, object] = {
        "nested": source_nested,
    }

    models = build_models(repository, source_metadata)

    source_nested["settings"]["enabled"] = False
    source_nested["tags"].append("modified")
    source_metadata["new_field"] = "new value"

    for model in models:
        nested = model.metadata["nested"]
        assert isinstance(nested, Mapping)

        settings = nested["settings"]
        assert isinstance(settings, Mapping)

        assert settings["enabled"] is True
        assert nested["tags"] == ("bug", "security")
        assert "new_field" not in model.metadata


@pytest.mark.parametrize(
    "metadata",
    [
        {"unsupported": {"value"}},
        {"unsupported": object()},
        {"nested": {1: "invalid-key"}},
    ],
)
def test_normalized_models_reject_unsupported_metadata_values(
    repository: RepositoryRef,
    metadata: dict[str, object],
) -> None:
    with pytest.raises(TypeError):
        Label(
            repository=repository,
            name="bug",
            metadata=metadata,
        )


def test_normalized_models_reject_cyclic_metadata(
    repository: RepositoryRef,
) -> None:
    cyclic_metadata: dict[str, object] = {}
    cyclic_metadata["self"] = cyclic_metadata

    with pytest.raises(ValueError, match="metadata must not contain cyclic references"):
        Label(
            repository=repository,
            name="bug",
            metadata=cyclic_metadata,
        )


# WebhookEvent repository consistency validation


def test_webhook_event_rejects_mismatched_issue_repository() -> None:
    repository_a = RepositoryRef(
        forge="github.com",
        owner="owner",
        name="repo-a",
    )
    repository_b = RepositoryRef(
        forge="github.com",
        owner="owner",
        name="repo-b",
    )

    issue = Issue(
        repository=repository_b,
        number=1,
        title="Test issue",
        state="open",
    )

    with pytest.raises(
        ValueError,
        match="webhook event repository must match",
    ):
        WebhookEvent(
            event_type="issues",
            repository=repository_a,
            entity=issue,
        )


def test_webhook_event_accepts_matching_repository() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="owner",
        name="repo",
    )

    issue = Issue(
        repository=repository,
        number=1,
        title="Test issue",
        state="open",
    )

    event = WebhookEvent(
        event_type="issues",
        repository=repository,
        entity=issue,
    )

    assert event.repository == issue.repository


def test_webhook_event_accepts_missing_event_repository() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="owner",
        name="repo",
    )

    issue = Issue(
        repository=repository,
        number=1,
        title="Test issue",
        state="open",
    )

    event = WebhookEvent(
        event_type="issues",
        entity=issue,
    )

    assert event.repository == repository


def test_webhook_event_rejects_mismatched_repository_entity() -> None:
    repository_a = RepositoryRef(
        forge="github.com",
        owner="owner",
        name="repo-a",
    )
    repository_b = RepositoryRef(
        forge="github.com",
        owner="owner",
        name="repo-b",
    )

    entity = Repository(ref=repository_b)

    with pytest.raises(
        ValueError,
        match="webhook event repository must match",
    ):
        WebhookEvent(
            event_type="repository",
            repository=repository_a,
            entity=entity,
        )


def test_normalized_models_reject_naive_datetimes(
    repository: RepositoryRef,
) -> None:
    value = datetime(2026, 12, 30)

    with pytest.raises(
        ValueError,
        match="created_at must be timezone-aware",
    ):
        Issue(
            repository=repository,
            number=1,
            title="Issue",
            state="open",
            created_at=value,
        )


def test_normalized_models_accept_timezone_aware_datetimes(
    repository: RepositoryRef,
) -> None:
    value = datetime(2026, 12, 30, tzinfo=UTC)

    issue = Issue(
        repository=repository,
        number=1,
        title="Issue",
        state="open",
        created_at=value,
    )

    assert issue.created_at == value
