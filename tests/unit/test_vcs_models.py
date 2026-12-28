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
    check = CiCheck(name="build", status="completed", conclusion="success")
    status = CiStatus(context="build", state="success")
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
    assert status.state == "success"
    assert event.entity == pull_request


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
        Commit(revision="revision-1", message="Initial change"),
        CiCheck(name="build", status="completed"),
        CiStatus(context="build", state="success"),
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
