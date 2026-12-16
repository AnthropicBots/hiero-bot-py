"""Seed contribution counters and UTC activity days one page at a time."""

from datetime import datetime

from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Account, AccountRepo
from app.github.client import GitHubClient
from app.utils.logger import get_logger
from app.workflows.counters import (
    contributor_id,
    record_activity_day,
    record_merge,
    record_review,
)

log = get_logger("contributions.backfill")
PULLS_PER_PAGE = 25
REVIEWS_PER_PAGE = 100


async def backfill_contribution_counts(
    gh: GitHubClient, sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions() as db:
        targets = (await db.execute(
            select(
                AccountRepo.id,
                Account.org_login,
                AccountRepo.repo_name,
                Account.github_installation_id,
                AccountRepo.contribution_backfill_page,
                AccountRepo.activity_backfill_page,
            )
            .join(Account)
            .where(Account.suspended_at.is_(None))
            .where(
                (AccountRepo.contribution_backfill_page > 0)
                | (AccountRepo.activity_backfill_page > 0)
            )
            .order_by(AccountRepo.id)
        )).all()

    for (
        repo_id,
        owner,
        repo,
        installation_id,
        contribution_page,
        activity_page,
    ) in targets:
        if contribution_page > 0:
            try:
                await _backfill_page(
                    gh,
                    sessions,
                    repo_id,
                    owner,
                    repo,
                    installation_id,
                    contribution_page,
                )
            except Exception:
                log.exception(
                    "Could not backfill contributions for %s/%s page %d",
                    owner,
                    repo,
                    contribution_page,
                )

        if activity_page > 0 and activity_page != contribution_page:
            try:
                await _backfill_activity_page(
                    gh,
                    sessions,
                    repo_id,
                    owner,
                    repo,
                    installation_id,
                    activity_page,
                )
            except Exception:
                log.exception(
                    "Could not backfill activity days for %s/%s page %d",
                    owner,
                    repo,
                    activity_page,
                )


async def _fetch_page(
    gh: GitHubClient,
    owner: str,
    repo: str,
    installation_id: int,
    page: int,
) -> list[tuple[int, int | None, datetime | None, list[tuple[int, datetime]]]]:
    pulls_path = f"/repos/{owner}/{repo}/pulls"
    pulls = await gh.get(
        pulls_path,
        installation_id,
        params={
            "state": "all",
            "sort": "created",
            "direction": "asc",
            "per_page": PULLS_PER_PAGE,
            "page": page,
        },
    )

    contributions = []

    for pr in pulls:
        number = pr["number"]
        author_id = contributor_id(pr.get("user") or {})
        merged_at = None

        if author_id is not None and pr.get("state") == "closed":
            merged = pr
            if "merged_at" not in pr:
                merged = await gh.get(
                    f"{pulls_path}/{number}",
                    installation_id,
                )
            if merged.get("merged_at"):
                merged_at = datetime.fromisoformat(merged["merged_at"])

        reviewers: list[tuple[int, datetime]] = []
        review_page = 1

        while True:
            reviews = await gh.get(
                f"{pulls_path}/{number}/reviews",
                installation_id,
                params={
                    "per_page": REVIEWS_PER_PAGE,
                    "page": review_page,
                },
            )

            for review in reviews:
                reviewer_id = contributor_id(review.get("user") or {})
                submitted_at = review.get("submitted_at")

                if reviewer_id is not None and submitted_at:
                    reviewers.append(
                        (reviewer_id, datetime.fromisoformat(submitted_at))
                    )

            if len(reviews) < REVIEWS_PER_PAGE:
                break

            review_page += 1

        contributions.append(
            (number, author_id, merged_at, reviewers)
        )

    return contributions


async def _backfill_page(
    gh: GitHubClient,
    sessions: async_sessionmaker[AsyncSession],
    repo_id: int,
    owner: str,
    repo: str,
    installation_id: int,
    page: int,
) -> None:
    contributions = await _fetch_page(
        gh, owner, repo, installation_id, page
    )

    next_page = page + 1 if len(contributions) == PULLS_PER_PAGE else 0

    async with sessions.begin() as db:
        advanced = await db.execute(
            update(AccountRepo)
            .where(
                AccountRepo.id == repo_id,
                AccountRepo.contribution_backfill_page == page,
            )
            .values(
                contribution_backfill_page=next_page,
                activity_backfill_page=case(
                    (
                        AccountRepo.activity_backfill_page == page,
                        next_page,
                    ),
                    else_=AccountRepo.activity_backfill_page,
                ),
            )
        )

        if not advanced.rowcount:
            return

        for number, author_id, merged_at, reviewers in contributions:
            if author_id is not None and merged_at is not None:
                await record_merge(
                    db, owner, repo, number, author_id, merged_at
                )

            for reviewer_id, submitted_at in reviewers:
                await record_review(
                    db,
                    owner,
                    repo,
                    number,
                    reviewer_id,
                    submitted_at,
                )


async def _backfill_activity_page(
    gh: GitHubClient,
    sessions: async_sessionmaker[AsyncSession],
    repo_id: int,
    owner: str,
    repo: str,
    installation_id: int,
    page: int,
) -> None:
    contributions = await _fetch_page(
        gh, owner, repo, installation_id, page
    )

    next_page = page + 1 if len(contributions) == PULLS_PER_PAGE else 0

    async with sessions.begin() as db:
        advanced = await db.execute(
            update(AccountRepo)
            .where(
                AccountRepo.id == repo_id,
                AccountRepo.activity_backfill_page == page,
            )
            .values(activity_backfill_page=next_page)
        )

        if not advanced.rowcount:
            return

        for _, author_id, merged_at, reviewers in contributions:
            if author_id is not None and merged_at is not None:
                await record_activity_day(
                    db, owner, repo, author_id, merged_at
                )

            for reviewer_id, submitted_at in reviewers:
                await record_activity_day(
                    db, owner, repo, reviewer_id, submitted_at
                )
