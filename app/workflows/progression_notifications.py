from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update

from app.db.models import ProgressionNotification
from app.github.client import GitHubClient
from app.utils.logger import get_logger

log = get_logger("workflow.progression_notifications")

_BATCH_SIZE = 25
_LEASE_DURATION = timedelta(minutes=5)
_LEASE_RENEW_INTERVAL = timedelta(minutes=1)
_MAX_RETRY_DELAY = timedelta(hours=1)


class _LeaseLostError(RuntimeError):
    """Raised when a worker no longer owns its notification lease."""


async def _claim_notification(
    sessions,
    notification_id: str,
) -> dict | None:
    """Atomically claim one due notification and return its data."""
    now = datetime.now(UTC)

    async with sessions() as db:
        result = await db.execute(
            update(ProgressionNotification)
            .where(
                ProgressionNotification.id == notification_id,
                ProgressionNotification.status == "pending",
                ProgressionNotification.next_attempt_at <= now,
                or_(
                    ProgressionNotification.lease_until.is_(None),
                    ProgressionNotification.lease_until <= now,
                ),
            )
            .values(
                lease_until=now + _LEASE_DURATION,
                attempts=ProgressionNotification.attempts + 1,
            )
            .returning(
                ProgressionNotification.id,
                ProgressionNotification.owner,
                ProgressionNotification.repo,
                ProgressionNotification.installation_id,
                ProgressionNotification.pr_number,
                ProgressionNotification.body,
                ProgressionNotification.attempts,
            )
        )

        claimed = result.mappings().one_or_none()

        if claimed is None:
            await db.rollback()
            return None

        await db.commit()
        return dict(claimed)


async def _renew_lease(
    sessions,
    notification_id: str,
    attempts: int,
) -> bool:
    """Extend the lease only while this worker still owns an active claim."""
    now = datetime.now(UTC)

    async with sessions() as db:
        result = await db.execute(
            update(ProgressionNotification)
            .where(
                ProgressionNotification.id == notification_id,
                ProgressionNotification.status == "pending",
                ProgressionNotification.attempts == attempts,
                ProgressionNotification.lease_until > now,
            )
            .values(lease_until=now + _LEASE_DURATION)
        )
        await db.commit()

        return result.rowcount == 1


async def _lease_heartbeat(
    sessions,
    notification_id: str,
    attempts: int,
) -> None:
    """Keep the current claim alive until delivery finishes."""
    while True:
        await asyncio.sleep(_LEASE_RENEW_INTERVAL.total_seconds())

        try:
            renewed = await _renew_lease(
                sessions,
                notification_id,
                attempts,
            )
        except Exception as exc:
            raise _LeaseLostError(
                f"Could not renew notification lease {notification_id}"
            ) from exc

        if not renewed:
            raise _LeaseLostError(
                f"Notification lease {notification_id} is no longer owned"
            )


async def _run_with_lease_heartbeat(
    operation,
    sessions,
    notification_id: str,
    attempts: int,
):
    """Run an operation while monitoring ownership of its notification lease."""
    heartbeat_task = asyncio.create_task(
        _lease_heartbeat(
            sessions,
            notification_id,
            attempts,
        )
    )
    operation_task = asyncio.create_task(operation)

    try:
        done, _ = await asyncio.wait(
            {heartbeat_task, operation_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        if heartbeat_task in done:
            # A completed heartbeat means ownership was lost or renewal failed.
            await heartbeat_task
            raise _LeaseLostError(
                f"Notification heartbeat stopped unexpectedly: {notification_id}"
            )

        return await operation_task

    finally:
        for task in (heartbeat_task, operation_task):
            if not task.done():
                task.cancel()

        await asyncio.gather(
            heartbeat_task,
            operation_task,
            return_exceptions=True,
        )


async def _mark_delivered(
    sessions,
    notification_id: str,
    attempts: int,
) -> bool:
    """Persist successful delivery only for the current, active claim."""
    now = datetime.now(UTC)

    async with sessions() as db:
        result = await db.execute(
            update(ProgressionNotification)
            .where(
                ProgressionNotification.id == notification_id,
                ProgressionNotification.status == "pending",
                ProgressionNotification.attempts == attempts,
                ProgressionNotification.lease_until > now,
            )
            .values(
                status="delivered",
                delivered_at=now,
                lease_until=None,
            )
        )
        await db.commit()

        return result.rowcount == 1


async def _schedule_retry(
    sessions,
    notification_id: str,
    attempts: int,
) -> bool:
    """Schedule a retry only if this worker still owns an active claim."""
    exponent = min(max(attempts - 1, 0), 6)
    delay = min(
        timedelta(minutes=2**exponent),
        _MAX_RETRY_DELAY,
    )
    now = datetime.now(UTC)

    async with sessions() as db:
        result = await db.execute(
            update(ProgressionNotification)
            .where(
                ProgressionNotification.id == notification_id,
                ProgressionNotification.status == "pending",
                ProgressionNotification.attempts == attempts,
                ProgressionNotification.lease_until > now,
            )
            .values(
                next_attempt_at=now + delay,
                lease_until=None,
            )
        )
        await db.commit()

        return result.rowcount == 1


async def _deliver_to_github(
    gh: GitHubClient,
    notice: dict,
) -> None:
    """Reconcile an existing marker and post the notification if necessary."""
    marker = f"<!-- hiero-bot:progression:{notice['id']} -->"

    comments = await gh.list_issue_comments(
        notice["owner"],
        notice["repo"],
        notice["pr_number"],
        notice["installation_id"],
        require_complete=True,
    )

    already_posted = any(marker in (comment.get("body") or "") for comment in comments)

    if not already_posted:
        body = notice["body"].rstrip()
        await gh.post_comment(
            notice["owner"],
            notice["repo"],
            notice["pr_number"],
            f"{body}\n\n{marker}",
            notice["installation_id"],
        )


async def _deliver_notification(
    gh: GitHubClient,
    sessions,
    notification_id: str,
) -> bool:
    """Deliver one notification with lease renewal and marker reconciliation."""
    notice = await _claim_notification(sessions, notification_id)
    if notice is None:
        return False

    try:
        await _run_with_lease_heartbeat(
            _deliver_to_github(gh, notice),
            sessions,
            notice["id"],
            notice["attempts"],
        )

    except _LeaseLostError:
        log.warning(
            "Lost lease for progression notification %s; leaving it for a later retry",
            notice["id"],
        )
        return False

    except Exception:
        log.exception(
            "Progression notification %s delivery failed; scheduling retry",
            notice["id"],
        )

        try:
            scheduled = await _schedule_retry(
                sessions,
                notice["id"],
                notice["attempts"],
            )
            if not scheduled:
                log.warning(
                    "Could not schedule retry for progression notification %s "
                    "because its claim is no longer active",
                    notice["id"],
                )
        except Exception:
            log.exception(
                "Could not schedule retry for progression notification %s; "
                "its lease will expire",
                notice["id"],
            )

        return False

    try:
        delivered = await _mark_delivered(
            sessions,
            notice["id"],
            notice["attempts"],
        )
    except Exception:
        log.exception(
            "Could not mark progression notification %s as delivered; "
            "marker reconciliation will handle the retry",
            notice["id"],
        )
        return False

    if not delivered:
        log.warning(
            "Could not mark progression notification %s as delivered "
            "because its claim is no longer active",
            notice["id"],
        )

    return delivered


async def retry_progression_notifications(
    gh: GitHubClient,
    sessions,
) -> None:
    """Retry due contributor eligibility announcements."""
    now = datetime.now(UTC)

    async with sessions() as db:
        result = await db.execute(
            select(ProgressionNotification.id)
            .where(
                ProgressionNotification.status == "pending",
                ProgressionNotification.next_attempt_at <= now,
                or_(
                    ProgressionNotification.lease_until.is_(None),
                    ProgressionNotification.lease_until <= now,
                ),
            )
            .order_by(ProgressionNotification.next_attempt_at)
            .limit(_BATCH_SIZE)
        )
        notification_ids = list(result.scalars())

    for notification_id in notification_ids:
        await _deliver_notification(
            gh,
            sessions,
            notification_id,
        )
