# app/workflows/prhealth.py — PR health scoring (new workflow)

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import PRHealthScore
from app.github.client import GitHubClient
from app.utils import audit
from app.utils.comments import find_bot_comment
from app.utils.logger import get_logger
from app.utils.pr_checks import (
    TEST_FILE_PATTERNS,
    commits_have_signoff,
    has_linked_issue,
    is_test_file,
)

log = get_logger("workflow.prhealth")

HEALTH_MARKER = "<!-- hiero-bot:pr-health -->"


class PRHealthWorkflow:
    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh

    async def score_pr(self, ctx: dict, payload: dict) -> None:
        cfg = ctx["config"].workflows.pr_health
        if not cfg.enabled:
            return

        pr = payload.get("pull_request", {})
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db: AsyncSession = ctx["db"]
        pr_number = pr["number"]
        author = (pr.get("user") or {}).get("login") or ""
        if not author:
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

        patterns = ctx["config"].workflows.pull_request.quality_gates.test_file_patterns
        signals = self._compute_signals(pr, files, reviews, status_data, commits, patterns)
        score = self._compute_score(signals, cfg.score_weights)

        labels = ctx["config"].labels
        healthy = score >= cfg.label_healthy_above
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
            "has_tests": signals["has_tests"],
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
        # separately by label_healthy_above so the two knobs stay independent.
        # One comment per PR: later pushes edit it rather than stacking new ones.
        await self._sync_health_comment(
            ctx, pr_number, score, signals, cfg,
            due=score < cfg.comment_threshold,
        )

        await audit.record(
            db, action="pr.health_scored", owner=owner, repo=repo,
            target_number=pr_number, target_login=author,
            reason=f"PR health score: {score:.0f}/100",
            metadata={"score": round(score, 1), "signals": signals},
        )
        await db.commit()
        log.info("PR #%d health score: %.0f/100 (%s)", pr_number, score, fields["label_applied"])

    async def _sync_health_comment(
        self, ctx: dict, pr_number: int, score: float, signals: dict, cfg, *, due: bool
    ) -> None:
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]

        comments = await self._gh.list_issue_comments(owner, repo, pr_number, inst)
        existing = find_bot_comment(comments, marker=HEALTH_MARKER)

        if due:
            body = f"{HEALTH_MARKER}\n" + self._build_health_comment(
                score, signals, cfg.comment_threshold
            )
        elif existing:
            # The PR reached the comment threshold: replace the stale warning.
            body = (
                f"{HEALTH_MARKER}\n## 💚 PR Health Score: {score:.0f}/100\n\n"
                f"This PR has reached or exceeded the "
                f"**{cfg.comment_threshold}/100** comment threshold. "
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
    async def _upsert_score(
        db: AsyncSession, owner: str, repo: str, pr_number: int, fields: dict
    ) -> None:
        try:
            async with db.begin_nested():
                db.add(PRHealthScore(owner=owner, repo=repo, pr_number=pr_number, **fields))
                await db.flush()
            return
        except IntegrityError:
            pass

        result = await db.execute(
            select(PRHealthScore).where(
                PRHealthScore.owner == owner,
                PRHealthScore.repo == repo,
                PRHealthScore.pr_number == pr_number,
            )
        )
        existing = result.scalar_one_or_none()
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
            "small_diff": (pr.get("additions", 0) + pr.get("deletions", 0)) < 400,
        }

    @staticmethod
    def _compute_score(signals: dict, weights: dict) -> float:
        score = 0.0
        for key, weight in weights.items():
            value = signals.get(key, False)
            if key == "review_count":
                score += weight * min(value / 2.0, 1.0) * 100
            elif isinstance(value, bool):
                score += weight * (100 if value else 0)
        return min(max(score, 0), 100)

    @staticmethod
    def _build_health_comment(
        score: float, signals: dict, comment_threshold: int
    ) -> str:
        emoji = "🔴" if score < 50 else "🟡"
        rows = []
        labels = {
            "has_tests": "Test coverage",
            "has_linked_issue": "Linked issue",
            "has_description": "PR description (≥50 chars)",
            "dco_signed": "DCO sign-off",
            "review_count": "Approvals",
            "small_diff": "Diff size < 400 lines",
        }
        for key, label in labels.items():
            val = signals.get(key, False)
            if key == "review_count":
                status_str = f"{'✅' if val >= 1 else '⬜'} {val} approval(s)"
            else:
                status_str = "✅" if val else "❌"
            rows.append(f"| {status_str} | {label} |")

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
