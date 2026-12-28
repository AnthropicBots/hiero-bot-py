from app.vcs.models import (
    CiCheck,
    CiStatus,
    Commit,
    Contributor,
    Issue,
    PullRequest,
    Repository,
    Review,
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
