# app/workflows/progression.py

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.gating import is_premium
from app.db.models import AuditLog, ContributorSnapshot
from app.github.client import GitHubClient
from app.messaging.renderer import render
from app.utils import audit
from app.utils.logger import get_logger
from app.workflows.counters import (
    activity_backfill_complete,
    activity_days_count,
    backfill_complete,
    contribution_counts,
    contributor_id,
    first_merge_time,
)
from app.workflows.onboarding import BoundedLockRegistry, looks_like_bot

log = get_logger("workflow.progression")

DAYS_PER_MONTH = 30

# #122: a progression check runs inside the webhook request and any commenter
# can trigger one, so the GitHub calls it makes must be bounded. Past these
# caps the stats are reported as a lower bound (`partial`) instead of crawling.
MAX_REVIEWED_PRS_INSPECTED = 50
MAX_REST_PR_PAGES = 10
MAX_REVIEW_PAGES_PER_PR = 2
REVIEW_FETCH_CONCURRENCY = 5

# Repeated /check-eligibility calls reuse recent stats instead of recomputing.
_STATS_CACHE_TTL = 300  # 5 minutes
_MAX_STATS_CACHE_ENTRIES = 512
_stats_cache: OrderedDict[tuple[str, str, str], tuple[float, dict]] = OrderedDict()

ROLE_ORDER = ("contributor", "triager", "committer", "maintainer", "admin")

PERMISSION_ROLES = {
    "none": "contributor",
    "read": "contributor",
    "triage": "triager",
    "write": "committer",
    "maintain": "maintainer",
    "admin": "admin",
}


# Serialises the eligibility-notice check per (owner, repo, login).
_suggestion_locks = BoundedLockRegistry(max_capacity=2048)


def clear_stats_cache() -> None:
    _stats_cache.clear()


def _parse_ts(value: str | None) -> datetime | None:
    """Parse a GitHub ISO-8601 timestamp, returning None on anything unusable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except (ValueError, AttributeError):
        return None


def _months_since(start: datetime | None) -> int:
    if start is None:
        return 0
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    days = (datetime.now(UTC) - start).days
    return max(0, days // DAYS_PER_MONTH)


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
            log.info("Skipping progression for bot-authored PR #%s (@%s)", pr_number, login)
            return
        user_id = contributor_id(author)
        if user_id is not None and ctx.get("new_contribution") is False:
            return

        # A merge must see fresh counts: cached stats would repeat or miss
        # milestone celebrations when merges land close together.
        stats = await self._stored_stats(ctx, author)
        if stats is None:
            stats = await self._collect_stats(owner, repo, login, inst, use_cache=False, merged_pr=pr)

        role = await self._repository_role(owner, repo, login, inst)
        current_role = role

        # Recommend next issues
        if cfg.recommend_issues_after_merge:
            await self._recommend_issues(ctx, pr_number, login, cfg.recommendation_count)

        # Check & announce role eligibility — only for a role above the one the
        # contributor already holds, and only once per login and role.
        eligible_for = self._next_eligible_role(stats, cfg, role) if role is not None else None

        # Two merges for the same contributor can be handled concurrently. Hold
        # the lock from the audit-log check until the audit row is committed so
        # the second one sees the first's notice instead of posting its own.
        async with _suggestion_locks.get((owner, repo, login.lower())).acquire():
            announced = False
            if eligible_for and not await self._already_suggested(
                db, owner, repo, login, eligible_for
            ):
                await self._gh.post_comment(
                    owner,
                    repo,
                    pr_number,
                    self._build_eligibility_notice(
                        login,
                        eligible_for,
                        merged_prs=stats["merged_prs"],
                        reviews=stats["reviews_given"],
                        check_eligibility_available=is_premium(ctx.get("account")),
                        overrides=ctx["config"].messages,
                    ),
                    inst,
                )
                announced = True

            # Persist snapshots only when the repository role is verified.
            if current_role is not None:
                snapshot = ContributorSnapshot(
                    owner=owner,
                    repo=repo,
                    login=login,
                    merged_prs=stats["merged_prs"],
                    reviews_given=stats["reviews_given"],
                    months_active=stats["months_active"],
                    current_role=current_role,
                    eligible_for=eligible_for,
                )
                db.add(snapshot)

            reason = f"Post-merge check: eligible_for={eligible_for}"
            if eligible_for and not announced:
                reason += " (already suggested)"
            await audit.record(
                db, action="contributor.role_suggested" if announced else "workflow.skipped",
                owner=owner, repo=repo, target_login=login, target_number=pr_number,
                reason=reason,
                metadata={**stats, "current_role": current_role, "eligible_for": eligible_for},
            )
            await db.commit()

    async def check_and_report(self, ctx: dict, payload: dict) -> None:
        account = ctx.get("account")
        if not is_premium(account):
            log.info("Silently ignoring /check-eligibility: account is not premium")
            return

        cfg = ctx["config"].workflows.progression
        if not cfg.enabled:
            return

        user = (payload.get("comment") or {}).get("user") or {}
        login = user.get("login", "")
        issue_number = (payload.get("issue") or {}).get("number")
        if not login or not issue_number:
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        current_role = await self._repository_role(owner, repo, login, inst)
        if current_role is None:
            await self._gh.post_comment(
                owner, repo, issue_number,
                f"@{login} — `/check-eligibility` is temporarily unavailable because "
                "I couldn't verify your current repository role. Please try again later.",
                inst,
            )
            return

        stats = await self._stored_stats(ctx, user)
        if stats is None:
            stats = await self._collect_stats(owner, repo, login, inst)

        report = self._build_full_report(
            login,
            stats,
            cfg,
            current_role,
            overrides=ctx["config"].messages,
        )
        await self._gh.post_comment(owner, repo, issue_number, report, inst)

        eligible_for = self._next_eligible_role(stats, cfg, current_role)

        await audit.record(
            ctx["db"],
            action="contributor.role_suggested" if eligible_for else "workflow.skipped",
            owner=owner, repo=repo, target_login=login, target_number=issue_number,
            reason="User invoked /check-eligibility",
            metadata={**stats, "eligible_for": eligible_for},
        )
        await ctx["db"].commit()

    # ── Helpers ───────────────────────────────────────────────

    @staticmethod
    async def _stored_stats(ctx: dict, user: dict) -> dict | None:
        user_id = contributor_id(user)
        account_id = getattr(ctx.get("account"), "id", None)
        if user_id is None or account_id is None:
            return None

        db: AsyncSession = ctx["db"]
        owner, repo = ctx["owner"], ctx["repo"]

        if not await backfill_complete(db, account_id, repo):
            return None

        merges, reviews = await contribution_counts(db, owner, repo, user_id)
        first_merge = await first_merge_time(db, owner, repo, user_id)

        stats = {
            "merged_prs": merges,
            "reviews_given": reviews,
            "months_active": _months_since(first_merge),
            "login": user["login"],
            "source": "stored",
            "partial": False,
            "activity_complete": False,
        }

        if await activity_backfill_complete(db, account_id, repo):
            stats["active_days"] = await activity_days_count(
                db, owner, repo, user_id
            )
            stats["activity_complete"] = True

        return stats

    async def _collect_stats(
        self,
        owner: str,
        repo: str,
        login: str,
        inst: int,
        *,
        use_cache: bool = True,
        merged_pr: dict | None = None,
    ) -> dict:
        """
        Gather a contributor's merged-PR count, reviews given, and tenure.

        Prefers the search API — one request answers a question that would
        otherwise need the repo's entire PR history — and falls back to
        paginated REST when search is unavailable or rate limited. Both paths
        are bounded; `partial` is set when a cap cut the count short.

        `merged_pr` is the pull request whose merge triggered this call. The
        search index lags merges, so it is counted even when search has not
        caught up with it yet (#149).
        """
        key = (owner.lower(), repo.lower(), login.lower())

        if use_cache:
            cached = _stats_cache.get(key)
            if cached is not None and time.monotonic() < cached[0]:
                _stats_cache.move_to_end(key)
                return dict(cached[1])

        stats = await self._collect_stats_via_search(
            owner, repo, login, inst, merged_pr=merged_pr
        )
        if stats is None:
            stats = await self._collect_stats_via_rest(owner, repo, login, inst)

        _stats_cache[key] = (time.monotonic() + _STATS_CACHE_TTL, dict(stats))
        _stats_cache.move_to_end(key)
        while len(_stats_cache) > _MAX_STATS_CACHE_ENTRIES:
            _stats_cache.popitem(last=False)

        return stats

    async def _collect_stats_via_search(
        self,
        owner: str,
        repo: str,
        login: str,
        inst: int,
        *,
        merged_pr: dict | None = None,
    ) -> dict | None:
        slug = f"{owner}/{repo}"

        try:
            merged = await self._gh.search_issues(
                f"repo:{slug} type:pr author:{login} is:merged",
                inst,
                per_page=1,
                sort="created",
                order="asc",
            )
        except Exception as exc:
            log.warning("Search-based merged-PR stats unavailable for @%s: %s", login, exc)
            return None

        merged_prs = int(merged.get("total_count") or 0)

        if merged_pr is not None:
            indexed = await self._merged_pr_indexed(slug, login, merged_pr, inst)
            if indexed is False:
                merged_prs += 1
            elif indexed is None:
                # Can't tell whether search has caught up, but this PR was
                # merged, so the contributor has at least one merged PR.
                merged_prs = max(merged_prs, 1)

        first_contribution = None
        items = merged.get("items") or []
        if items:
            first_contribution = _parse_ts(
                items[0].get("closed_at") or items[0].get("created_at")
            )

        try:
            reviews_given, partial = await self._count_reviews_via_search(
                owner, repo, login, inst
            )
        except Exception as exc:
            log.warning("Search-based review stats unavailable for @%s: %s", login, exc)
            return None

        return {
            "merged_prs": merged_prs,
            "reviews_given": reviews_given,
            "months_active": _months_since(first_contribution),
            "login": login,
            "source": "search",
            "partial": partial,
        }

    async def _count_reviews_via_search(
        self, owner: str, repo: str, login: str, inst: int
    ) -> tuple[int, bool]:
        """
        Count distinct PRs matching the contributor's reviewed-by search.

        Inspect the most recently updated candidates to verify review
        details where possible. Search results still count when inspection
        fails, but the result is marked incomplete.
        """
        slug = f"{owner}/{repo}"

        result = await self._gh.search_issues(
            f"repo:{slug} type:pr reviewed-by:{login}",
            inst,
            per_page=MAX_REVIEWED_PRS_INSPECTED,
            sort="updated",
            order="desc",
        )
        items = (result.get("items") or [])[:MAX_REVIEWED_PRS_INSPECTED]
        total = max(int(result.get("total_count") or 0), len(items))

        pr_numbers = [item["number"] for item in items if item.get("number")]
        _counts, incomplete = await self._fetch_review_counts(
            owner, repo, pr_numbers, login, inst
        )

        uninspected = total - len(pr_numbers)
        return total, incomplete or uninspected > 0

    async def _merged_pr_indexed(
        self, slug: str, login: str, merged_pr: dict, inst: int
    ) -> bool | None:
        """
        Whether the search index already includes a just-merged pull request.

        GitHub indexes a merge for search a few seconds after the webhook
        fires, so the merged-PR count can still be missing it. Returns None
        when this cannot be determined.
        """
        number = merged_pr.get("number")
        merged_at = merged_pr.get("merged_at")
        if not number or not merged_at:
            return None

        try:
            result = await self._gh.search_issues(
                f"repo:{slug} type:pr author:{login} is:merged merged:>={merged_at}",
                inst,
            )
        except Exception as exc:
            log.warning("Could not check search indexing of PR #%s: %s", number, exc)
            return None

        return any(item.get("number") == number for item in result.get("items") or [])

    async def _collect_stats_via_rest(
        self, owner: str, repo: str, login: str, inst: int
    ) -> dict:
        merged_prs = 0
        first_contribution: datetime | None = None
        partial = False

        try:
            # #41: this listing used to stop at the first 100 closed PRs, so on
            # any busy repo a long-standing contributor's merged count silently
            # capped out (usually at 0, since page one is the most recent PRs).
            # #122: it is still capped, but far higher, and flagged when hit.
            prs = await self._gh.paginate(
                f"/repos/{owner}/{repo}/pulls",
                inst,
                params={"state": "closed"},
                max_pages=MAX_REST_PR_PAGES,
            )
            partial = len(prs) >= MAX_REST_PR_PAGES * 100
            merged = [
                p
                for p in prs
                if (p.get("user") or {}).get("login") == login and p.get("merged_at")
            ]
            merged_prs = len(merged)

            dates = [_parse_ts(p["merged_at"]) for p in merged]
            dates = [d for d in dates if d]
            if dates:
                first_contribution = min(dates)
        except Exception as exc:
            log.warning("Could not read PR history for @%s: %s", login, exc)
            partial = True

        reviews_given, reviews_partial = await self._count_reviews_via_rest(
            owner, repo, login, inst
        )

        return {
            "merged_prs": merged_prs,
            "reviews_given": reviews_given,
            "months_active": _months_since(first_contribution),
            "login": login,
            "source": "rest",
            "partial": partial or reviews_partial,
        }

    async def _count_reviews_via_rest(
        self, owner: str, repo: str, login: str, inst: int
    ) -> tuple[int, bool]:
        """
        Count distinct PRs reviewed by the contributor.

        Without search there is no index of who reviewed what, so the fallback
        inspects the MAX_REVIEWED_PRS_INSPECTED most recently updated pull
        requests. Each PR counts once if the contributor submitted at least
        one review. Older history is not walked; the result is flagged as
        partial when more pull requests exist or any review history is unreadable.
        """
        try:
            prs = await self._gh.paginate(
                f"/repos/{owner}/{repo}/pulls",
                inst,
                params={"state": "all", "sort": "updated", "direction": "desc"},
                per_page=MAX_REVIEWED_PRS_INSPECTED,
                max_pages=1,
            )
        except Exception as exc:
            log.warning("Could not read PR history for @%s: %s", login, exc)
            return 0, True

        pr_numbers = [
            pr["number"] for pr in prs[:MAX_REVIEWED_PRS_INSPECTED] if pr.get("number")
        ]
        counts, incomplete = await self._fetch_review_counts(
            owner, repo, pr_numbers, login, inst
        )

        return (
            sum(1 for count in counts if count is not None and count > 0),
            incomplete or len(prs) >= MAX_REVIEWED_PRS_INSPECTED,
        )

    async def _fetch_review_counts(
        self, owner: str, repo: str, pr_numbers: list[int], login: str, inst: int
    ) -> tuple[list[int | None], bool]:
        """
        Count the contributor's submitted reviews on each PR, a few at a time.

        A PR whose reviews could not be read yields None so the caller decides
        how to count it. Each PR's reviews are read up to
        MAX_REVIEW_PAGES_PER_PR pages. The flag is True when any count is
        incomplete — a failed read or a PR with more reviews than the cap.
        """
        semaphore = asyncio.Semaphore(REVIEW_FETCH_CONCURRENCY)
        review_cap = MAX_REVIEW_PAGES_PER_PR * 100
        incomplete = False

        async def count(pr_number: int) -> int | None:
            nonlocal incomplete
            async with semaphore:
                try:
                    reviews = await self._gh.list_pr_reviews(
                        owner, repo, pr_number, inst,
                        max_pages=MAX_REVIEW_PAGES_PER_PR,
                    )
                except Exception as exc:
                    log.warning(
                        "Could not read reviews for PR #%s (@%s): %s",
                        pr_number,
                        login,
                        exc,
                    )
                    incomplete = True
                    return None

            if len(reviews) >= review_cap:
                incomplete = True
            return sum(
                1
                for review in reviews
                if (review.get("user") or {}).get("login") == login
            )

        counts = list(await asyncio.gather(*(count(n) for n in pr_numbers)))
        return counts, incomplete

    async def _repository_role(
        self, owner: str, repo: str, login: str, inst: int
    ) -> str | None:
        """Return the current GitHub role, withholding recognition on a failed lookup."""
        try:
            permission = await self._gh.get_collaborator_role(owner, repo, login, inst)
            return PERMISSION_ROLES.get(permission or "")
        except Exception as exc:
            log.warning("Could not read repo permission for @%s: %s", login, exc)
            return None

    @staticmethod
    async def _already_suggested(
        db: AsyncSession, owner: str, repo: str, login: str, role: str
    ) -> bool:
        """True when the audit log shows this role was already suggested."""
        suggested_roles = {role}
        if role == "triager":
            # Preserve deduplication across the junior-committer rename.
            suggested_roles.add("junior-committer")

        result = await db.execute(
            select(AuditLog).where(
                AuditLog.action == "contributor.role_suggested",
                AuditLog.owner == owner,
                AuditLog.repo == repo,
                # GitHub logins are case-insensitive, but `==` is not on
                # Postgres (#149).
                func.lower(AuditLog.target_login) == login.lower(),
            )
        )
        for entry in result.scalars():
            # Entries written before #122 carry the role only in the reason.
            if (entry.metadata_json or {}).get("eligible_for") in suggested_roles:
                return True
            if any(
                (entry.reason or "").endswith(f"eligible_for={suggested_role}")
                for suggested_role in suggested_roles
            ):
                return True
        return False

    @staticmethod
    def _check_eligibility(stats: dict, cfg) -> str | None:
        """Return the highest role the contributor is eligible for, or None."""
        roles = [
            ("maintainer", cfg.requirements_for_maintainer),
            ("committer", cfg.requirements_for_committer),
            ("triager", cfg.requirements_for_triager),
        ]

        for role, reqs in roles:
            reviews = stats.get("reviews_given", stats.get("reviews", 0))

            if (
                reqs.min_active_days > 0
                and (
                    "active_days" not in stats
                    or not stats.get("activity_complete", False)
                )
            ):
                continue

            if (
                stats.get("merged_prs", 0) >= reqs.min_merged_prs
                and reviews >= reqs.min_reviews_given
                and (
                    reqs.min_active_days == 0
                    or stats["active_days"] >= reqs.min_active_days
                )
                and (
                    reqs.min_months_active is None
                    or stats.get("months_active", 0) >= reqs.min_months_active
                )
            ):
                return role

        return None

    def _next_eligible_role(self, stats: dict, cfg, current_role: str) -> str | None:
        eligible_for = self._check_eligibility(stats, cfg)
        if eligible_for and ROLE_ORDER.index(eligible_for) > ROLE_ORDER.index(current_role):
            return eligible_for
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
        current_role: str = "contributor",
        overrides=None,
    ) -> str:
        def row(role: str, reqs) -> str:
            if ROLE_ORDER.index(role) <= ROLE_ORDER.index(current_role):
                return f"| **{role}** | Already covered by your current role | — |"

            missing = []
            merged = stats.get("merged_prs", 0)
            if merged < reqs.min_merged_prs:
                missing.append(f"{reqs.min_merged_prs - merged} more PRs")

            reviews = stats.get("reviews_given", stats.get("reviews", 0))
            if reviews < reqs.min_reviews_given:
                missing.append(f"{reqs.min_reviews_given - reviews} more reviews")

            if reqs.min_active_days > 0:
                if (
                    not stats.get("activity_complete", False)
                    or "active_days" not in stats
                ):
                    missing.append("active-day history unavailable or incomplete")
                elif stats["active_days"] < reqs.min_active_days:
                    missing.append(
                        f"{reqs.min_active_days - stats['active_days']} more active days"
                    )

            if reqs.min_months_active is not None:
                months_active = stats.get("months_active", 0)
                if months_active < reqs.min_months_active:
                    missing.append(
                        f"{reqs.min_months_active - months_active} more months active"
                    )

            eligible = not missing
            detail = "Meets all requirements!" if eligible else "; ".join(missing)
            status = "✅ Eligible" if eligible else "⏳ Not yet"
            return f"| **{role}** | {status} | {detail} |"

        details = "\n".join(
            [
                "| Role | Status | Details |",
                "|------|--------|---------|",
                row("triager", cfg.requirements_for_triager),
                row("committer", cfg.requirements_for_committer),
                row("maintainer", cfg.requirements_for_maintainer),
                "| **admin** | Manual assignment | Requires an authorized maintainer |",
            ]
        )

        active_days = (
            str(stats["active_days"])
            if stats.get("activity_complete", False) and "active_days" in stats
            else "Unavailable"
        )

        return render(
            "progression_report",
            overrides=overrides,
            login=login,
            current_role=current_role,
            merged_prs=stats.get("merged_prs", 0),
            reviews=stats.get("reviews_given", stats.get("reviews", 0)),
            active_days=active_days,
            months_active=stats.get("months_active", 0),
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
                owner, repo, inst,
                state="open", labels=label, assignee="none"
            )
            issues = [i for i in issues if not i.get("pull_request")][:count]
            if not issues:
                return
            issue_list = "\n".join(
                f"- [#{i['number']} — {i['title']}]({i['html_url']})" for i in issues
            )
            await self._gh.post_comment(
                owner, repo, pr_number,
                f"🎉 Great work @{login}! Here are some suggested next issues:\n\n"
                f"{issue_list}\n\nUse `/assign` to pick one up!",
                inst,
            )
        except Exception as exc:
            log.warning("Issue recommendation failed: %s", exc)
