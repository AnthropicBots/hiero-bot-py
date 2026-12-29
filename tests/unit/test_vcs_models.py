import pytest

from app.vcs.models import (
    CiCheck,
    CiCheckSuite,
    CiStatus,
    Commit,
    Contributor,
    Issue,
    IssueComment,
    Label,
    PullRequest,
    PullRequestFile,
    Repository,
    Review,
    TimelineEvent,
    WebhookEvent,
)
from app.vcs.types import RepositoryRef


def test_vcs_models_can_be_created_with_provider_neutral_fields() -> None:
    repo_ref = RepositoryRef(forge="forge", owner="team", name="project")
    contributor = Contributor(name="Contributor")
    repository = Repository(ref=repo_ref)
    issue = Issue(
        repository=repo_ref,
        number=1,
        title="Issue",
        state="open",
        author=contributor,
    )
    pull_request = PullRequest(
        repository=repo_ref,
        number=2,
        title="Change",
        state="open",
        head_revision="revision-1",
    )
    review = Review(
        repository=repo_ref,
        pull_request_number=2,
        state="approved",
        reviewer=contributor,
    )
    commit = Commit(revision="revision-1", message="Initial change")
    check = CiCheck(
        name="build",
        status="completed",
        conclusion="success",
        repository=repo_ref,
    )
    status = CiStatus(
        context="build",
        state="success",
        repository=repo_ref,
    )
    event = WebhookEvent(
        event_type="pull_request",
        repository=repo_ref,
        action="opened",
        actor=contributor,
        entity=pull_request,
    )

    assert repository.ref == repo_ref
    assert issue.author == contributor
    assert pull_request.head_revision == "revision-1"
    assert review.reviewer == contributor
    assert commit.revision == "revision-1"
    assert check.conclusion == "success"
    assert check.repository == repo_ref
    assert status.state == "success"
    assert status.repository == repo_ref
    assert event.entity == pull_request
    assert event.repository == repo_ref


def test_webhook_event_accepts_all_supported_entity_types() -> None:
    repo_ref = RepositoryRef(forge="forge", owner="team", name="project")
    contributor = Contributor(name="Contributor")

    entities = (
        Repository(ref=repo_ref),
        Issue(
            repository=repo_ref,
            number=1,
            title="Issue",
            state="open",
        ),
        PullRequest(
            repository=repo_ref,
            number=2,
            title="Change",
            state="open",
        ),
        Review(
            repository=repo_ref,
            pull_request_number=2,
            state="approved",
        ),
        Commit(
            revision="revision-1",
            message="Initial change",
            repository=repo_ref,
        ),
        CiCheck(
            name="build",
            status="completed",
            repository=repo_ref,
        ),
        CiStatus(
            context="build",
            state="success",
            repository=repo_ref,
        ),
        IssueComment(
            repository=repo_ref,
            issue_number=1,
            comment_id="comment-1",
            body="Comment",
        ),
        TimelineEvent(
            repository=repo_ref,
            issue_number=1,
            event_type="closed",
        ),
        Label(repository=repo_ref, name="bug"),
        PullRequestFile(
            repository=repo_ref,
            pull_request_number=2,
            path="app/example.py",
        ),
        CiCheckSuite(
            repository=repo_ref,
            suite_id="suite-1",
            revision="revision-1",
        ),
    )

    for entity in entities:
        event = WebhookEvent(
            event_type="test_event",
            repository=repo_ref,
            actor=contributor,
            entity=entity,
        )

        assert event.entity is entity
        assert event.repository == repo_ref


def test_webhook_event_derives_repository_from_entity() -> None:
    repo_ref = RepositoryRef(forge="forge", owner="team", name="project")

    entity = Issue(
        repository=repo_ref,
        number=1,
        title="Issue",
        state="open",
    )

    event = WebhookEvent(
        event_type="issues",
        entity=entity,
    )

    assert event.repository == repo_ref
    assert event.entity is entity


def test_webhook_event_rejects_mismatched_repository() -> None:
    event_repo = RepositoryRef(
        forge="forge",
        owner="team",
        name="project",
    )
    entity_repo = RepositoryRef(
        forge="forge",
        owner="team",
        name="another-project",
    )

    entity = Issue(
        repository=entity_repo,
        number=1,
        title="Issue",
        state="open",
    )

    with pytest.raises(
        ValueError,
        match="webhook event repository must match the entity repository",
    ):
        WebhookEvent(
            event_type="issues",
            repository=event_repo,
            entity=entity,
        )


def test_webhook_event_rejects_entities_without_repository_identity() -> None:
    entities_without_repository = (
        Commit(
            revision="revision-1",
            message="Initial change",
        ),
        CiCheck(
            name="build",
            status="completed",
        ),
        CiStatus(
            context="build",
            state="success",
        ),
    )

    for entity in entities_without_repository:
        with pytest.raises(
            ValueError,
            match="webhook entity must include a repository reference",
        ):
            WebhookEvent(
                event_type="test_event",
                entity=entity,
            )


def test_ci_check_rejects_invalid_repository_reference() -> None:
    with pytest.raises(
        TypeError,
        match="repository must be a RepositoryRef",
    ):
        CiCheck(
            name="build",
            status="completed",
            repository="invalid",  # type: ignore[arg-type]
        )


def test_ci_status_rejects_invalid_repository_reference() -> None:
    with pytest.raises(
        TypeError,
        match="repository must be a RepositoryRef",
    ):
        CiStatus(
            context="build",
            state="success",
            repository="invalid",  # type: ignore[arg-type]
        )
