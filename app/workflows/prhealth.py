# app/workflows/prhealth.py — PR health scoring (new workflow)

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.schema import PRHealthConfig
from app.db.models import PRHealthScore
from app.github.client import GitHubClient
from app.utils import audit
from app.utils.comments import find_bot_comment
from app.utils.logger import get_logger
from app.utils.path_globs import matches_path
from app.utils.pr_checks import (
    TEST_FILE_PATTERNS,
    commits_have_signoff,
    has_linked_issue,
    is_test_file,
)

log = get_logger("workflow.prhealth")

HEALTH_MARKER = "<!-- hiero-bot:pr-health -->"
SIGNAL_LABELS = {
    "tests": "Test coverage",
    "ci_passing": "Passing CI",
    "dco": "DCO sign-off",
    "linked_issue": "Linked issue",
}


class PRHealthWorkflow:
    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh

    async def score_pr(
        self, ctx: dict, payload: dict, *, ci_passing: bool | None = None,
        before_publish: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        cfg = ctx["config"].workflows.pr_health
        weights = {
            name: signal.weight
            for name, signal in cfg.signals
            if signal.enabled and signal.weight > 0
        }
        if not cfg.enabled:
            return

        pr = payload.get("pull_request", {})
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db: AsyncSession = ctx["db"]
        pr_number = pr["number"]
        author = (pr.get("user") or {}).get("login") or ""
        if not author:
            return

        if not weights:
            if before_publish is None or await before_publish():
                await self._clear_score(ctx, pr_number)
            return

        # Gather signals
        files = await self._gh.list_pr_files(owner, repo, pr_number, inst)
        reviews = await self._gh.list_pr_reviews(owner, repo, pr_number, inst)
        sha = pr.get("head", {}).get("sha", "")
        status_data = await self._gh.get_combined_status(owner, repo, sha, inst) if sha else {}
        try:
            commits = await self._gh.list_pr_commits(owner, repo, pr_number, inst)
        except Exception:
            commits = []

        test_cfg = cfg.signals.tests
        patterns = test_cfg.test_file_patterns
        if patterns is None:
            patterns = ctx["config"].workflows.pull_request.quality_gates.test_file_patterns
        signals = self._compute_signals(pr, files, reviews, status_data, commits, patterns)
        docs_only = bool(files) and all(
            any(matches_path(file["filename"], glob) for glob in test_cfg.skip_when_only)
            for file in files
        )
        health_signals = {
            "tests": None if docs_only else signals["has_tests"],
            "ci_passing": ci_passing,
            "dco": signals["dco_signed"],
            "linked_issue": signals["has_linked_issue"],
        }
        score = self._compute_score(health_signals, weights)
        if before_publish is not None and not await before_publish():
            return
        if score is None:
            await self._clear_score(ctx, pr_number)
            return

        previous_score = await self._find_score(
            db, owner, repo, pr_number
        )
        score_changed = (
            previous_score is None
            or round(previous_score.score, 1) != round(score, 1)
        )

        visible_signals = {
            name: health_signals[name] for name, signal in cfg.signals if signal.enabled
        }
        labels = ctx["config"].labels
        healthy = score >= cfg.healthy_at_or_above
        label = labels.health_healthy if healthy else labels.health_needs_work
        stale_label = labels.health_needs_work if healthy else labels.health_healthy
        applied = await self._gh.add_label(
            owner, repo, pr_number, label, inst, create_if_missing=False,
        )
        if applied and stale_label.casefold() != label.casefold():
            await self._gh.remove_label(owner, repo, pr_number, stale_label, inst)

        fields = {
            "pr_author": author,
            "score": round(score, 1),
            "has_tests": health_signals["tests"],
            "ci_passing": ci_passing if "ci_passing" in weights else None,
            "has_linked_issue": signals["has_linked_issue"],
            "has_description": signals["has_description"],
            "dco_signed": signals["dco_signed"],
            "review_count": signals["review_count"],
            "files_changed": len(files),
            "label_applied": label if applied else None,
            "created_at": datetime.now(UTC),
        }
        await self._upsert_score(db, owner, repo, pr_number, fields)

        # Comment when below the comment threshold. Labels are governed
        # separately by healthy_at_or_above so the two knobs stay independent.
        # One comment per PR: later pushes edit it rather than stacking new ones.
        if score_changed:
            await self._sync_health_comment(
                ctx, pr_number, score, visible_signals, cfg,
                due=score < cfg.comment_below,
            )

        await audit.record(
            db, action="pr.health_scored", owner=owner, repo=repo,
            target_number=pr_number, target_login=author,
            reason=f"PR health score: {score:.0f}/100",
            metadata={"score": round(score, 1), "signals": visible_signals},
        )
        await db.commit()
        log.info("PR #%d health score: %.0f/100 (%s)", pr_number, score, fields["label_applied"])

    async def _clear_score(self, ctx: dict, pr_number: int) -> None:
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db: AsyncSession = ctx["db"]
        existing = await self._find_score(db, owner, repo, pr_number)

        # GitHub changes can outlive a failed database transaction.
        labels = ctx["config"].labels
        health_labels = {labels.health_healthy.casefold(), labels.health_needs_work.casefold()}
        if existing and existing.label_applied:
            health_labels.add(existing.label_applied.casefold())
        issue = await self._gh.get_issue(owner, repo, pr_number, inst)
        for label in issue.get("labels", []):
            name = label["name"]
            if name.casefold() in health_labels:
                await self._gh.remove_label(owner, repo, pr_number, name, inst)

        comments = await self._gh.list_issue_comments(owner, repo, pr_number, inst)
        comment = find_bot_comment(comments, marker=HEALTH_MARKER)
        body = f"{HEALTH_MARKER}\n## PR Health Score: N/A\n\nNo health signals apply to this PR."
        if comment and comment.get("body") != body:
            try:
                await self._gh.update_comment(owner, repo, comment["id"], body, inst)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404:
                    raise

        # Keep the row until GitHub cleanup succeeds so another event can retry it.
        if existing is not None:
            await db.delete(existing)
            await db.commit()

    async def _sync_health_comment(
        self, ctx: dict, pr_number: int, score: float, signals: dict[str, bool | None],
        cfg: PRHealthConfig, *, due: bool,
    ) -> None:
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]

        comments = await self._gh.list_issue_comments(owner, repo, pr_number, inst)
        existing = find_bot_comment(comments, marker=HEALTH_MARKER)

        if due:
            body = f"{HEALTH_MARKER}\n" + self._build_health_comment(
                score, signals, cfg.comment_below
            )
        elif existing:
            # The PR reached the comment threshold: replace the stale warning.
            body = (
                f"{HEALTH_MARKER}\n## 💚 PR Health Score: {score:.0f}/100\n\n"
                f"This PR has reached or exceeded the "
                f"**{cfg.comment_below}/100** comment threshold. "
                "Thanks for the improvements!"
            )
        else:
            return

        if existing:
            try:
                await self._gh.update_comment(owner, repo, existing["id"], body, inst)
                return
            except httpx.HTTPStatusError as exc:
                log.warning(
                    "Could not edit health comment on PR #%d (%s); posting a new one",
                    pr_number, exc.response.status_code,
                )
        await self._gh.post_comment(owner, repo, pr_number, body, inst)

    @staticmethod
    async def _find_score(
        db: AsyncSession, owner: str, repo: str, pr_number: int
    ) -> PRHealthScore | None:
        return await db.scalar(
            select(PRHealthScore).where(
                PRHealthScore.owner == owner,
                PRHealthScore.repo == repo,
                PRHealthScore.pr_number == pr_number,
            )
        )

    @classmethod
    async def _upsert_score(
        cls, db: AsyncSession, owner: str, repo: str, pr_number: int, fields: dict
    ) -> None:
        try:
            async with db.begin_nested():
                db.add(PRHealthScore(owner=owner, repo=repo, pr_number=pr_number, **fields))
                await db.flush()
            return
        except IntegrityError:
            pass

        existing = await cls._find_score(db, owner, repo, pr_number)
        if existing is None:
            db.add(PRHealthScore(owner=owner, repo=repo, pr_number=pr_number, **fields))
            return

        for key, value in fields.items():
            setattr(existing, key, value)

    # ── Signal extraction ─────────────────────────────────────

    @staticmethod
    def _compute_signals(
        pr: dict,
        files: list[dict],
        reviews: list[dict],
        status: dict,
        commits: list[dict] | None = None,
        test_file_patterns: Sequence[str] = TEST_FILE_PATTERNS,
    ) -> dict:
        body = pr.get("body") or ""

        # DCO passes on Signed-off-by trailers (same rule as the quality gate in
        # PullRequestWorkflow), falling back to a DCO commit status.
        statuses = status.get("statuses", [])
        status_ok = any(
            "dco" in s.get("context", "").lower() and s["state"] == "success"
            for s in statuses
        )
        dco_ok = commits_have_signoff(commits or []) or status_ok

        # GitHub returns submitted reviews in chronological order. Count each
        # reviewer's effective approval once; comments do not replace a decision.
        approvers: set[str] = set()
        for review in reviews:
            login = (review.get("user") or {}).get("login")
            if not login:
                continue
            reviewer = login.casefold()
            if review.get("state") == "APPROVED":
                approvers.add(reviewer)
            elif review.get("state") in {"CHANGES_REQUESTED", "DISMISSED"}:
                approvers.discard(reviewer)

        return {
            "has_tests": any(is_test_file(f["filename"], test_file_patterns) for f in files),
            "has_linked_issue": has_linked_issue(body),
            "has_description": len(body.strip()) >= 50,
            "dco_signed": dco_ok,
            "review_count": len(approvers),
        }

    @staticmethod
    def _compute_score(signals: dict[str, bool | None], weights: dict[str, float]) -> float | None:
        applicable = {name: weight for name, weight in weights.items() if signals[name] is not None}
        largest = max(applicable.values(), default=0)
        if largest == 0:
            return None
        scaled = {name: weight / largest for name, weight in applicable.items()}
        earned = sum(weight for name, weight in scaled.items() if signals[name])
        return 100 * earned / sum(scaled.values())

    @staticmethod
    def _build_health_comment(
        score: float, signals: dict[str, bool | None], comment_threshold: int,
    ) -> str:
        emoji = "🔴" if score < 50 else "🟡"
        rows = []
        for name, value in signals.items():
            if value is None:
                status = "N/A (docs-only)" if name == "tests" else "N/A"
            else:
                status = "✅" if value else "❌"
            rows.append(f"| {status} | {SIGNAL_LABELS[name]} |")

        table = "\n".join(rows)
        return f"""## {emoji} PR Health Score: {score:.0f}/100

This PR's health score is below the **{comment_threshold}/100** comment threshold.

| Status | Signal |
|--------|--------|
{table}

Improving these signals will help reviewers engage faster and raise your score. 💪"""

    # ── Dashboard query ────────────────────────────────────────

    @staticmethod
    async def get_recent_scores(db: AsyncSession, owner: str, repo: str, limit: int = 20):
        result = await db.execute(
            select(PRHealthScore)
            .where(PRHealthScore.owner == owner, PRHealthScore.repo == repo)
            .order_by(PRHealthScore.created_at.desc())
            .limit(limit)
        )
        return result.scalars().all()

    @staticmethod
    async def get_average_score(db: AsyncSession, owner: str, repo: str) -> float:
        from sqlalchemy import func
        result = await db.execute(
            select(func.avg(PRHealthScore.score))
            .where(PRHealthScore.owner == owner, PRHealthScore.repo == repo)
        )
        avg = result.scalar()
        return round(float(avg), 1) if avg else 0.0
