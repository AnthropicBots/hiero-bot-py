"""Seed a repository's counters one committed page at a time."""

from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Account, AccountRepo
from app.github.client import GitHubClient
from app.utils.logger import get_logger
from app.workflows.counters import contributor_id, record_merge, record_review

log = get_logger("contributions.backfill")
PULLS_PER_PAGE = 25
REVIEWS_PER_PAGE = 100


async def backfill_contribution_counts(
    gh: GitHubClient, sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as db:
        targets = (await db.execute(select(
            AccountRepo.id, Account.org_login, AccountRepo.repo_name,
            Account.github_installation_id, AccountRepo.contribution_backfill_page,
        ).join(Account).where(
            Account.suspended_at.is_(None), AccountRepo.contribution_backfill_page > 0,
        ).order_by(AccountRepo.id))).all()

    for repo_id, owner, repo, installation_id, page in targets:
        try:
            await _backfill_page(gh, sessions, repo_id, owner, repo, installation_id, page)
        except Exception:
            log.exception("Could not backfill contributions for %s/%s page %d", owner, repo, page)


async def _backfill_page(
    gh: GitHubClient,
    sessions: async_sessionmaker[AsyncSession],
    repo_id: int,
    owner: str,
    repo: str,
    installation_id: int,
    page: int,
) -> None:
    pulls_path = f"/repos/{owner}/{repo}/pulls"
    pulls = await gh.get(pulls_path, installation_id, params={
        "state": "all", "sort": "created", "direction": "asc",
        "per_page": PULLS_PER_PAGE, "page": page,
    })

    contributions: list[tuple[int, int | None, datetime | None, set[int]]] = []
    for pr in pulls:
        number = pr["number"]
        author_id = contributor_id(pr.get("user") or {})
        merged_at = None
        if author_id is not None and pr.get("state") == "closed":
            merged = pr
            if "merged_at" not in pr:
                merged = await gh.get(f"{pulls_path}/{number}", installation_id)
            if merged.get("merged_at"):
                merged_at = datetime.fromisoformat(merged["merged_at"])

        reviewers: set[int] = set()
        review_page = 1
        while True:
            reviews = await gh.get(f"{pulls_path}/{number}/reviews", installation_id, params={
                "per_page": REVIEWS_PER_PAGE, "page": review_page,
            })
            for review in reviews:
                reviewer = contributor_id(review.get("user") or {})
                if reviewer is not None and review.get("submitted_at"):
                    reviewers.add(reviewer)
            if len(reviews) < REVIEWS_PER_PAGE:
                break
            review_page += 1
        contributions.append((number, author_id, merged_at, reviewers))

    next_page = page + 1 if len(pulls) == PULLS_PER_PAGE else 0
    async with sessions.begin() as db:
        advanced = await db.execute(update(AccountRepo).where(
            AccountRepo.id == repo_id, AccountRepo.contribution_backfill_page == page,
        ).values(contribution_backfill_page=next_page))
        if not advanced.rowcount:
            return

        for number, author_id, merged_at, reviewers in contributions:
            if author_id is not None and merged_at is not None:
                await record_merge(db, owner, repo, number, author_id, merged_at)
            for reviewer in reviewers:
                await record_review(db, owner, repo, number, reviewer)
