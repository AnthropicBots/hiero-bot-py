from app.github.client import MAX_PAGES, GitHubClient
from app.vcs.protocols import MAX_PAGES as VCS_MAX_PAGES
from app.vcs.protocols import (
    ChecksCapability,
    CommitsContributorsCapability,
    InstallationsCapability,
    IssuesCapability,
    PaginationCapability,
    PullRequestsCapability,
    RawApiCapability,
    RepositoryFilesCapability,
    ReviewsCapability,
    VCSClient,
)


def test_github_client_conforms_to_composed_vcs_protocol() -> None:
    client: VCSClient = object.__new__(GitHubClient)

    assert isinstance(client, VCSClient)
    assert isinstance(client, IssuesCapability)
    assert isinstance(client, PullRequestsCapability)
    assert isinstance(client, ReviewsCapability)
    assert isinstance(client, CommitsContributorsCapability)
    assert isinstance(client, ChecksCapability)
    assert isinstance(client, PaginationCapability)
    assert isinstance(client, RawApiCapability)
    assert isinstance(client, RepositoryFilesCapability)
    assert isinstance(client, InstallationsCapability)
    assert MAX_PAGES == VCS_MAX_PAGES == 50
