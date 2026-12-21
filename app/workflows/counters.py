"""Persist distinct human contributions inside the caller's transaction."""

from datetime import UTC, date, datetime, timedelta
from typing import cast

from sqlalchemy import Table, and_, func, or_, select
from sqlalchemy.dialects.postgresql import Insert as PostgreSQLInsert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import Insert as SQLiteInsert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Account,
    AccountRepo,
    ContributorActivityDay,
    CountedMerge,
    CountedReview,
)
from app.workflows.onboarding import looks_like_bot


def contributor_id(user: dict) -> int | None:
    user_id = user.get("id")
    if type(user_id) is not int or user_id < 1:
        return None
    if looks_like_bot(user.get("login") or "", user.get("type") or ""):
        return None
    return user_id


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def record_activity_day(
    db: AsyncSession,
    owner: str,
    repo: str,
    user_id: int,
    occurred_at: datetime,
) -> None:
    if occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)
    else:
        occurred_at = occurred_at.astimezone(UTC)

    values = {
        "owner": owner.lower(),
        "repo": repo.lower(),
        "user_id": user_id,
        "activity_date": occurred_at.date(),
    }

    table = cast(Table, ContributorActivityDay.__table__)
    dialect = db.get_bind().dialect.name
    statement: PostgreSQLInsert | SQLiteInsert
    if dialect == "postgresql":
        statement = postgresql_insert(table)
    elif dialect == "sqlite":
        statement = sqlite_insert(table)
    else:
        raise ValueError(f"Unsupported activity-day database: {dialect}")

    await db.execute(
        statement.values(**values).on_conflict_do_nothing(
            index_elements=list(table.primary_key.columns),
        )
    )


async def _record(
    db: AsyncSession,
    model,
    *,
    from_webhook: bool = False,
    **values: str | int | datetime | bool,
) -> bool:
    dialect = db.get_bind().dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        raise ValueError(f"Unsupported contribution-counter database: {dialect}")

    table = model.__table__
    statement = postgresql_insert(table) if dialect == "postgresql" else sqlite_insert(table)
    statement = statement.values(**values, webhook_seen=from_webhook)

    if from_webhook:
        statement = statement.on_conflict_do_update(
            index_elements=list(table.primary_key.columns),
            set_={"webhook_seen": True},
            where=table.c.webhook_seen.is_(False),
        )
    else:
        statement = statement.on_conflict_do_nothing(
            index_elements=list(table.primary_key.columns),
        )

    recorded = await db.scalar(
        statement.returning(table.c.pr_number)
    )
    return recorded is not None


async def record_merge(
    db: AsyncSession,
    owner: str,
    repo: str,
    number: int,
    author_id: int,
    merged_at: datetime,
    *,
    from_webhook: bool = False,
    activity_since: datetime | None = None,
    record_activity: bool = True,
) -> bool:
    recorded = await _record(
        db,
        CountedMerge,
        from_webhook=from_webhook,
        owner=owner.lower(),
        repo=repo.lower(),
        pr_number=number,
        author_id=author_id,
        merged_at=merged_at,
    )
    if record_activity and (
        activity_since is None or _utc(merged_at) >= _utc(activity_since)
    ):
        await record_activity_day(db, owner, repo, author_id, merged_at)
    return recorded


async def record_review(
    db: AsyncSession,
    owner: str,
    repo: str,
    number: int,
    reviewer_id: int,
    submitted_at: datetime,
    *,
    from_webhook: bool = False,
    activity_since: datetime | None = None,
    record_activity: bool = True,
) -> bool:
    recorded = await _record(
        db,
        CountedReview,
        from_webhook=from_webhook,
        owner=owner.lower(),
        repo=repo.lower(),
        pr_number=number,
        reviewer_id=reviewer_id,
    )
    if record_activity and (
        activity_since is None or _utc(submitted_at) >= _utc(activity_since)
    ):
        await record_activity_day(db, owner, repo, reviewer_id, submitted_at)
    return recorded


async def record_contribution_event(
    db: AsyncSession,
    owner: str,
    repo: str,
    event: str,
    payload: dict,
    *,
    activity_since: datetime | None = None,
    record_activity: bool = True,
) -> bool:
    pr = payload.get("pull_request") or {}
    number = pr.get("number")
    if type(number) is not int or number < 1:
        return False

    action = payload.get("action")
    if (event, action) == ("pull_request", "closed") and pr.get("merged") is True:
        author_id = contributor_id(pr.get("user") or {})
        merged_at = pr.get("merged_at")
        if author_id is not None and merged_at:
            return await record_merge(
                db,
                owner,
                repo,
                number,
                author_id,
                datetime.fromisoformat(merged_at),
                from_webhook=True,
                activity_since=activity_since,
                record_activity=record_activity,
            )
    elif (event, action) == ("pull_request_review", "submitted"):
        review = payload.get("review") or {}
        reviewer_id = contributor_id(review.get("user") or {})
        submitted_at = review.get("submitted_at")
        if reviewer_id is not None and submitted_at:
            return await record_review(
                db,
                owner,
                repo,
                number,
                reviewer_id,
                datetime.fromisoformat(submitted_at),
                from_webhook=True,
                activity_since=activity_since,
                record_activity=record_activity,
            )
    return False


async def contribution_counts(
    db: AsyncSession, owner: str, repo: str, user_id: int,
) -> tuple[int, int]:
    owner, repo = owner.lower(), repo.lower()
    merges = await db.scalar(select(func.count()).select_from(CountedMerge).where(
        CountedMerge.owner == owner, CountedMerge.repo == repo, CountedMerge.author_id == user_id,
    ))
    return merges or 0, await review_count(db, owner, repo, user_id)


async def review_count(db: AsyncSession, owner: str, repo: str, user_id: int) -> int:
    reviews = await db.scalar(select(func.count()).select_from(CountedReview).where(
        CountedReview.owner == owner.lower(), CountedReview.repo == repo.lower(),
        CountedReview.reviewer_id == user_id,
    ))
    return reviews or 0


async def lock_contribution_repository(db: AsyncSession, installation_id: int, repo: str) -> int | None:
    """Read the backfill cursor while serializing contribution updates."""
    return await db.scalar(
        select(AccountRepo.contribution_backfill_page)
        .join(Account, Account.id == AccountRepo.account_id)
        .where(Account.github_installation_id == installation_id, func.lower(AccountRepo.repo_name) == repo.lower())
        .with_for_update(of=AccountRepo)
    )


async def backfill_complete(db: AsyncSession, account_id: int, repo: str) -> bool:
    page = await db.scalar(select(AccountRepo.contribution_backfill_page).where(
        AccountRepo.account_id == account_id, func.lower(AccountRepo.repo_name) == repo.lower(),
    ))
    return page == 0


async def activity_backfill_complete(
    db: AsyncSession, account_id: int, repo: str,
) -> bool:
    page = await db.scalar(
        select(AccountRepo.activity_backfill_page).where(
            AccountRepo.account_id == account_id,
            func.lower(AccountRepo.repo_name) == repo.lower(),
        )
    )
    return page == 0


async def activity_days_count(
    db: AsyncSession,
    owner: str,
    repo: str,
    user_id: int,
) -> int:
    count = await db.scalar(
        select(func.count()).select_from(ContributorActivityDay).where(
            ContributorActivityDay.owner == owner.lower(),
            ContributorActivityDay.repo == repo.lower(),
            ContributorActivityDay.user_id == user_id,
        )
    )
    return count or 0


async def activity_days_count_in_window(
    db: AsyncSession,
    owner: str,
    repo: str,
    user_id: int,
    window_days: int,
    *,
    as_of: date | None = None,
) -> int:
    if window_days < 1:
        raise ValueError("window_days must be at least 1")

    end = as_of if as_of is not None else datetime.now(UTC).date()
    start = end - timedelta(days=window_days - 1)
    count = await db.scalar(
        select(func.count()).select_from(ContributorActivityDay).where(
            ContributorActivityDay.owner == owner.lower(),
            ContributorActivityDay.repo == repo.lower(),
            ContributorActivityDay.user_id == user_id,
            ContributorActivityDay.activity_date.between(start, end),
        )
    )
    return count or 0


async def first_merge_time(db: AsyncSession, owner: str, repo: str, user_id: int) -> datetime | None:
    return await db.scalar(select(func.min(CountedMerge.merged_at)).where(
        CountedMerge.owner == owner.lower(), CountedMerge.repo == repo.lower(), CountedMerge.author_id == user_id,
    ))


async def merge_rank(
    db: AsyncSession, owner: str, repo: str, user_id: int, number: int, merged_at: datetime,
) -> int:
    return await db.scalar(select(func.count()).select_from(CountedMerge).where(
        CountedMerge.owner == owner.lower(), CountedMerge.repo == repo.lower(), CountedMerge.author_id == user_id,
        or_(CountedMerge.merged_at < merged_at,
            and_(CountedMerge.merged_at == merged_at, CountedMerge.pr_number <= number)),
    )) or 0
