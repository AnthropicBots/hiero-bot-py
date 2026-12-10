from __future__ import annotations

from fnmatch import fnmatchcase

from app.config.schema import RepoConfig
from app.github.client import GitHubClient
from app.utils.logger import get_logger
from app.workflows.onboarding import BoundedLockRegistry

log = get_logger("workflow.pr_size")
_pr_size_locks = BoundedLockRegistry()
# GitHub's List pull requests files endpoint caps its response at 3,000 files.
_MAX_LISTED_FILES = 3_000


def _matches_path(filename: str, pattern: str) -> bool:
    parts = filename.split("/")
    positions = {0}
    for segment in pattern.split("/"):
        if segment == "**":
            # All positions after the earliest match are reachable recursively.
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {index + 1 for index in positions
                         if index < len(parts) and fnmatchcase(parts[index], segment)}
        if not positions:
            return False
    return len(parts) in positions


class PRSizeWorkflow:
    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh

    async def label_pr(self, ctx: dict, number: int | None) -> None:
        config: RepoConfig = ctx["config"]
        size = config.workflows.pr_size
        if not size.enabled or size.measure != "total" or number is None:
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        async with _pr_size_locks.get((owner, repo, number)).acquire():
            pr = await self._gh.get(f"/repos/{owner}/{repo}/pulls/{number}", inst)
            if pr.get("state") != "open" or pr.get("draft"):
                return
            await self._sync_label(ctx, number, pr)

    async def _sync_label(self, ctx: dict, number: int, pr: dict) -> None:
        config: RepoConfig = ctx["config"]
        size = config.workflows.pr_size
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        additions, deletions = pr.get("additions"), pr.get("deletions")
        if size.ignore_paths or additions is None or deletions is None:
            changed_files = pr.get("changed_files")
            files = await self._gh.list_pr_files(owner, repo, number, inst)
            if (changed_files is not None and len(files) != changed_files) or (
                changed_files is None and len(files) >= _MAX_LISTED_FILES
            ):
                log.warning("Skipping PR size for %s/%s#%s because its file count could not be verified", owner, repo, number)
                return
            total = sum(
                file["additions"] + file["deletions"]
                for file in files
                if not any(_matches_path(file["filename"], pattern) for pattern in size.ignore_paths)
            )
        else:
            total = additions + deletions

        labels = config.labels
        buckets = (
            (size.buckets.s, labels.size_s),
            (size.buckets.m, labels.size_m),
            (size.buckets.l, labels.size_l),
        )
        target = next((label for limit, label in buckets if total <= limit), labels.size_xl)
        target_key = target.casefold()
        size_names = {label.casefold() for _, label in buckets} | {labels.size_xl.casefold()}
        attached = {label["name"].casefold(): label["name"] for label in pr.get("labels", [])}
        if target_key not in attached:
            applied = await self._gh.add_label(owner, repo, number, target, inst, create_if_missing=False)
            if not applied:
                return

        for name in sorted((attached.keys() & size_names) - {target_key}):
            await self._gh.remove_label(owner, repo, number, attached[name], inst)
