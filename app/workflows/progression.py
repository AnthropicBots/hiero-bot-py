# app/workflows/progression.py

from __future__ import annotations

from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.gating import can_use
from app.db.models import ContributorProgression, ProgressionNotification
from app.github.client import GitHubClient
from app.messaging.renderer import render
from app.utils import audit
from app.utils.logger import get_logger
from app.workflows.counters import (
    activity_backfill_complete,
    activity_days_count_in_window,
    backfill_complete,
    contribution_counts,
    contributor_id,
)
from app.workflows.onboarding import BoundedLockRegistry, looks_like_bot

log = get_logger("workflow.progression")
ROLE_ORDER = ("triager", "admin", "maintainer")


# Serialises the eligibility-notice check per (owner, repo, login).
_suggestion_locks = BoundedLockRegistry(max_capacity=2048)


class ProgressionWorkflow:
    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh

    async def handle_merged_pr(self, ctx: dict, payload: dict) -> None:
        cfg = ctx["config"].workflows.progression
        if not cfg.enabled:
            return

        pr = payload.get("pull_request", {})
        if not pr.get("merged_at"):
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db: AsyncSession = ctx["db"]
        pr_number = pr["number"]
        author = pr.get("user") or {}
        login = author.get("login") or ""

        if not login or looks_like_bot(login, author.get("type") or ""):
            log.info(
                "Skipping progression for bot-authored PR #%s (@%s)", pr_number, login
            )
            return

        user_id = contributor_id(author)
        if user_id is None:
            log.warning(
                "Cannot evaluate progression for @%s without a GitHub user ID", login
            )
            return

        is_new_contribution = ctx.get("new_contribution") is not False

        # Issue recommendations are tied to newly recorded contributions.
        # Eligibility evaluation must also run for duplicate deliveries so
        # a previously failed eligibility notice can be retried.
        if is_new_contribution and cfg.recommend_issues_after_merge:
            await self._recommend_issues(
                ctx, pr_number, login, cfg.recommendation_count
            )

        stats = await self._stored_stats(ctx, author)
        if stats is None:
            log.info(
                "Skipping eligibility evaluation for @%s: contribution backfill is incomplete",
                login,
            )
            return

        # Serialize checks for the same contributor within this process.
        lock_key = (owner.lower(), repo.lower(), str(user_id))

        async with _suggestion_locks.get(lock_key).acquire():
            state = await self._get_progression_state(
                db,
                owner,
                repo,
                user_id,
            )

            # Active-day eligibility becomes permanent once the contributor
            # has reached a threshold, even when older activity leaves the
            # rolling 365-day window.
            effective_stats = self._effective_active_day_stats(
                stats,
                state,
                cfg,
            )

            eligible_for = self._check_eligibility(effective_stats, cfg)

            previous_role = state.highest_announced_role
            previous_index = (
                ROLE_ORDER.index(previous_role) if previous_role in ROLE_ORDER else -1
            )

            queued = False

            if (
                eligible_for is not None
                and ROLE_ORDER.index(eligible_for) > previous_index
            ):
                notice_id = uuid4().hex
                notice_body = self._build_eligibility_notice(
                    login,
                    eligible_for,
                    merged_prs=effective_stats["merged_prs"],
                    reviews=effective_stats["reviews_given"],
                    check_eligibility_available=can_use(
                        "progression", "check_eligibility", ctx.get("account")
                    ),
                    overrides=ctx["config"].messages,
                )

                dialect = db.get_bind().dialect.name

                if dialect == "sqlite":
                    insert_stmt = sqlite_insert(ProgressionNotification)
                elif dialect == "postgresql":
                    insert_stmt = postgresql_insert(ProgressionNotification)
                else:
                    raise RuntimeError(
                        "Unsupported database dialect for progression "
                        f"notifications: {dialect}"
                    )

                await db.execute(
                    insert_stmt.values(
                        id=notice_id,
                        owner=owner,
                        repo=repo,
                        user_id=user_id,
                        installation_id=inst,
                        pr_number=pr_number,
                        role=eligible_for,
                        body=notice_body,
                    ).on_conflict_do_nothing(
                        index_elements=[
                            ProgressionNotification.owner,
                            ProgressionNotification.repo,
                            ProgressionNotification.user_id,
                            ProgressionNotification.role,
                        ],
                    )
                )

                # The outbox intent and contributor state are committed
                # together. Delivery is handled by the retry worker.
                # A successful insert or a uniqueness conflict both mean
                # that a durable notification exists for this role.
                state.highest_announced_role = eligible_for
                queued = True

            reason = (
                f"Post-merge eligibility check: eligible_for={eligible_for}, "
                f"previously_announced={previous_role}"
            )

            if eligible_for and not queued:
                reason += " (no higher role to queue)"

            await audit.record(
                db,
                action=(
                    "contributor.role_suggested" if queued else "workflow.skipped"
                ),
                owner=owner,
                repo=repo,
                target_login=login,
                target_number=pr_number,
                reason=reason,
                metadata={
                    **effective_stats,
                    "previously_announced": previous_role,
                    "eligible_for": eligible_for,
                    "queued": queued,
                    "outbox_recorded": queued,
                },
            )

            await db.commit()

    async def check_and_report(self, ctx: dict, payload: dict) -> None:
        account = ctx.get("account")
        if not can_use("progression", "check_eligibility", account):
            log.info("Silently ignoring /check-eligibility: account is not entitled")
            return

        cfg = ctx["config"].workflows.progression
        if not cfg.enabled:
            return

        user = (payload.get("comment") or {}).get("user") or {}
        login = user.get("login", "")
        issue_number = (payload.get("issue") or {}).get("number")

        if not login or not issue_number:
            return

        user_id = contributor_id(user)
        if user_id is None:
            await self._gh.post_comment(
                ctx["owner"],
                ctx["repo"],
                issue_number,
                render(
                    "eligibility_unavailable",
                    overrides=ctx["config"].messages,
                    login=login,
                ),
                ctx["installation_id"],
            )
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db: AsyncSession = ctx["db"]

        stats = await self._stored_stats(ctx, user)

        if stats is None:
            await self._gh.post_comment(
                owner,
                repo,
                issue_number,
                render(
                    "eligibility_unavailable",
                    overrides=ctx["config"].messages,
                    login=login,
                ),
                inst,
            )
            return

        lock_key = (owner.lower(), repo.lower(), str(user_id))

        async with _suggestion_locks.get(lock_key).acquire():
            state = await self._get_progression_state(
                db,
                owner,
                repo,
                user_id,
            )

            effective_stats = self._effective_active_day_stats(
                stats,
                state,
                cfg,
            )

            report = self._build_full_report(
                login,
                effective_stats,
                cfg,
                overrides=ctx["config"].messages,
            )

            await self._gh.post_comment(
                owner,
                repo,
                issue_number,
                report,
                inst,
            )

            eligible_for = self._check_eligibility(effective_stats, cfg)

            await audit.record(
                db,
                action="workflow.skipped",
                owner=owner,
                repo=repo,
                target_login=login,
                target_number=issue_number,
                reason="User invoked /check-eligibility",
                metadata={
                    **effective_stats,
                    "eligible_for": eligible_for,
                    "highest_announced_role": state.highest_announced_role,
                },
            )

            await db.commit()

    # ── Helpers ───────────────────────────────────────────────

    @staticmethod
    async def _stored_stats(ctx: dict, user: dict) -> dict | None:
        """Return complete eligibility statistics from persisted counters only."""
        user_id = contributor_id(user)
        account_id = getattr(ctx.get("account"), "id", None)

        if user_id is None or account_id is None:
            return None

        db: AsyncSession = ctx["db"]
        owner, repo = ctx["owner"], ctx["repo"]

        # Eligibility must not be evaluated against partially backfilled data.
        if not await backfill_complete(db, account_id, repo):
            return None

        if not await activity_backfill_complete(db, account_id, repo):
            return None

        merges, reviews = await contribution_counts(
            db,
            owner,
            repo,
            user_id,
        )

        active_days = await activity_days_count_in_window(
            db,
            owner,
            repo,
            user_id,
            window_days=365,
        )

        return {
            "user_id": user_id,
            "login": user["login"],
            "merged_prs": merges,
            "reviews_given": reviews,
            "active_days": active_days,
            "activity_complete": True,
            "partial": False,
            "source": "stored",
        }

    @staticmethod
    async def _get_progression_state(
        db: AsyncSession,
        owner: str,
        repo: str,
        user_id: int,
    ) -> ContributorProgression:
        """Get or create contributor state safely across concurrent workers."""
        values = {
            "owner": owner,
            "repo": repo,
            "user_id": user_id,
            "highest_announced_role": None,
            "max_active_days_seen": 0,
        }

        dialect = db.get_bind().dialect.name

        if dialect == "sqlite":
            insert_stmt = sqlite_insert(ContributorProgression)
        elif dialect == "postgresql":
            insert_stmt = postgresql_insert(ContributorProgression)
        else:
            raise RuntimeError(
                f"Unsupported database dialect for progression state: {dialect}"
            )

        await db.execute(
            insert_stmt.values(**values).on_conflict_do_nothing(
                index_elements=[
                    ContributorProgression.owner,
                    ContributorProgression.repo,
                    ContributorProgression.user_id,
                ],
            )
        )

        result = await db.execute(
            select(ContributorProgression)
            .where(
                ContributorProgression.owner == owner,
                ContributorProgression.repo == repo,
                ContributorProgression.user_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        return result.scalar_one()

    @staticmethod
    def _effective_active_day_stats(
        stats: dict,
        state: ContributorProgression,
        cfg,
    ) -> dict:
        """Preserve the highest observed active-day count across rolling windows."""
        state.max_active_days_seen = max(
            state.max_active_days_seen,
            stats["active_days"],
        )

        return {
            **stats,
            "active_days": state.max_active_days_seen,
        }

    @staticmethod
    def _check_eligibility(stats: dict, cfg) -> str | None:
        """Return the highest role whose three requirements are satisfied."""
        if not stats.get("activity_complete", False):
            return None

        merged_prs = stats.get("merged_prs", 0)
        reviews = stats.get("reviews_given", 0)
        active_days = stats.get("active_days", 0)

        for role in reversed(ROLE_ORDER):
            reqs = getattr(cfg.roles, role)

            if (
                merged_prs >= reqs.min_merged_prs
                and reviews >= reqs.min_reviews
                and active_days >= reqs.min_active_days
            ):
                return role

        return None

    @staticmethod
    def _build_eligibility_notice(
        login: str,
        role: str,
        *,
        merged_prs: int = 0,
        reviews: int = 0,
        check_eligibility_available: bool = True,
        overrides=None,
    ) -> str:
        return render(
            "eligibility_notice",
            overrides=overrides,
            login=login,
            role=role,
            merged_prs=merged_prs,
            reviews=reviews,
            check_eligibility_available=check_eligibility_available,
        )

    @staticmethod
    def _build_full_report(
        login: str,
        stats: dict,
        cfg,
        overrides=None,
    ) -> str:
        def row(role: str) -> str:
            reqs = getattr(cfg.roles, role)
            missing = []

            merged = stats.get("merged_prs", 0)
            reviews = stats.get("reviews_given", 0)
            active_days = stats.get("active_days", 0)

            if merged < reqs.min_merged_prs:
                missing.append(f"{reqs.min_merged_prs - merged} more merged PRs")

            if reviews < reqs.min_reviews:
                missing.append(f"{reqs.min_reviews - reviews} more reviews")

            if reqs.min_active_days > 0:
                if not stats.get("activity_complete", False):
                    missing.append("active-day history unavailable")
                elif active_days < reqs.min_active_days:
                    missing.append(
                        f"{reqs.min_active_days - active_days} more active days"
                    )

            if missing:
                return f"| **{role}** | ⏳ Not yet | {'; '.join(missing)} |"

            return f"| **{role}** | ✅ Eligible | Meets all requirements! |"

        details = "\n".join(
            [
                "| Role | Status | Remaining requirements |",
                "|------|--------|------------------------|",
                *(row(role) for role in ROLE_ORDER),
            ]
        )

        active_days = (
            str(stats["active_days"])
            if stats.get("activity_complete", False)
            else "Unavailable"
        )

        return render(
            "progression_report",
            overrides=overrides,
            login=login,
            # These legacy template variables are retained for compatibility.
            # Eligibility is suggest-only; no GitHub role is assigned.
            current_role="Suggest-only",
            merged_prs=stats.get("merged_prs", 0),
            reviews=stats.get("reviews_given", 0),
            active_days=active_days,
            months_active=0,
            details=details,
            partial=bool(stats.get("partial")),
        )

    async def _recommend_issues(
        self, ctx: dict, pr_number: int, login: str, count: int
    ) -> None:
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        label = ctx["config"].intermediate_label
        try:
            issues = await self._gh.list_issues(
                owner, repo, inst, state="open", labels=label, assignee="none"
            )
            issues = [i for i in issues if not i.get("pull_request")][:count]
            if not issues:
                return
            issue_list = "\n".join(
                f"- [#{i['number']} — {i['title']}]({i['html_url']})" for i in issues
            )
            await self._gh.post_comment(
                owner,
                repo,
                pr_number,
                render(
                    "suggested_issues",
                    overrides=ctx["config"].messages,
                    login=login,
                    issue_list=issue_list,
                ),
                inst,
            )
        except Exception as exc:
            log.warning("Issue recommendation failed: %s", exc)
