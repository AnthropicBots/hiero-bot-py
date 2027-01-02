from app.vcs.github.adapter import GitHubAdapter
from app.vcs.github.client import GitHubClient
from app.vcs.registry import VCSClientRegistry


def register_github_client(registry: VCSClientRegistry) -> None:
    """Register the GitHub adapter with a VCS client registry."""
    registry.register("github.com", GitHubAdapter)


__all__ = ["GitHubAdapter", "GitHubClient", "register_github_client"]
