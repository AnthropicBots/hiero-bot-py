from __future__ import annotations

import base64
import random

import yaml
from pydantic import BaseModel, ValidationError
from sqlalchemy import select

from app.config.schema import ReviewerAssignmentStrategy
from app.db.models import AuditLog
from app.github.client import GitHubClient
from app.utils import audit
from app.utils.logger import get_logger

log = get_logger("workflow.reviewerassignment")


class Reviewer(BaseModel):
    login: str
    available: bool = True


class ReviewersFile(BaseModel):
    reviewers: list[Reviewer]


class ReviewerAssignmentWorkflow:
    """Automatically assign reviewers to newly opened pull requests."""

    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh

    async def _load_reviewers(
        self,
        owner: str,
        repo: str,
        installation_id: int,
        path: str,
    ) -> list[Reviewer]:
        """Load reviewers from the repository availability file."""
        raw_b64 = await self._gh.get_file_content(
            owner,
            repo,
            path,
            installation_id,
        )

        if raw_b64 is None:
            log.warning("Reviewer availability file %s not found", path)
            return []

        try:
            content = base64.b64decode(raw_b64).decode("utf-8")
            data = yaml.safe_load(content) or {}
            reviewers = ReviewersFile.model_validate(data)
            return reviewers.reviewers
        except (ValidationError, yaml.YAMLError) as exc:
            log.warning(
                "Failed to load reviewer availability file %s: %s",
                path,
                exc,
            )
            return []

    @staticmethod
    def _select_reviewers(
        reviewers: list[Reviewer],
        *,
        reviewers_count: int,
        strategy: ReviewerAssignmentStrategy,
        assignment_counts: dict[str, int] | None = None,
    ) -> list[str]:
        """Select reviewers using the configured strategy."""
        if not reviewers:
            return []

        reviewers_count = min(reviewers_count, len(reviewers))

        if strategy == "random":
            return [
                reviewer.login
                for reviewer in random.sample(reviewers, reviewers_count)
            ]

        counts = assignment_counts or {}
        ordered = sorted(
            reviewers,
            key=lambda reviewer: (
                counts.get(reviewer.login.lower(), 0),
                reviewer.login.lower(),
            ),
        )

        return [
            reviewer.login
            for reviewer in ordered[:reviewers_count]
        ]

    async def _get_assignment_counts(
        self,
        db,
        *,
        owner: str,
        repo: str,
    ) -> dict[str, int]:
        """Return reviewer assignment counts for this repository."""
        result = await db.execute(
            select(AuditLog.metadata_json).where(
                AuditLog.action == "pr.reviewer_assigned",
                AuditLog.owner == owner,
                AuditLog.repo == repo,
            )
        )

        counts: dict[str, int] = {}

        for metadata in result.scalars():
            if not metadata:
                continue

            for reviewer in metadata.get("reviewers", []):
                key = reviewer.lower()
                counts[key] = counts.get(key, 0) + 1

        return counts

    async def handle_pr_opened(self, ctx: dict, payload: dict) -> None:
        cfg = ctx["config"].workflows.reviewer_assignment
        if not cfg.enabled:
            return

        pr = payload.get("pull_request", {})
        if not pr:
            return

        owner = ctx["owner"]
        repo = ctx["repo"]
        installation_id = ctx["installation_id"]
        db = ctx["db"]

        pr_number = pr["number"]
        author = (pr.get("user") or {}).get("login") or ""
        if not author:
            return

        # Idempotency guard: unlike the other PR-opened steps (quality
        # gates, health scoring, PR-size/conflict labeling), this step has
        # no natural "re-sync to current state" behavior — re-running it
        # would call request_reviewers() again and could post a second
        # "@reviewer please review" comment, and would double-count this
        # PR in the round-robin assignment_counts used for future
        # assignments. A webhook redelivery for the same PR (e.g. after a
        # later step in _handle_pull_request failed and the delivery claim
        # was released for retry) must not repeat an assignment that
        # already succeeded.
        if await db.scalar(
            select(AuditLog.id).where(
                AuditLog.action == "pr.reviewer_assigned",
                AuditLog.owner == owner,
                AuditLog.repo == repo,
                AuditLog.target_number == pr_number,
            )
        ):
            log.debug(
                "Reviewers already assigned for %s/%s#%s; skipping (likely a redelivery)",
                owner,
                repo,
                pr_number,
            )
            return

        reviewers = await self._load_reviewers(
            owner,
            repo,
            installation_id,
            cfg.availability_file,
        )

        if not reviewers:
            log.info("No reviewers available for assignment")
            return

        available_reviewers = [
            reviewer
            for reviewer in reviewers
            if reviewer.available
        ]

        if cfg.exclude_pr_author:
            available_reviewers = [
                reviewer
                for reviewer in available_reviewers
                if reviewer.login.lower() != author.lower()
            ]

        if (
            not available_reviewers
            and cfg.fallback_to_all_if_none_available
        ):
            available_reviewers = reviewers

            if cfg.exclude_pr_author:
                available_reviewers = [
                    reviewer
                    for reviewer in available_reviewers
                    if reviewer.login.lower() != author.lower()
                ]

        if not available_reviewers:
            log.info(
                "No eligible reviewers found for PR #%s",
                pr_number,
            )
            return

        assignment_counts = await self._get_assignment_counts(
            db,
            owner=owner,
            repo=repo,
        )

        selected_reviewers = self._select_reviewers(
            available_reviewers,
            reviewers_count=cfg.reviewers_count,
            strategy=cfg.strategy,
            assignment_counts=assignment_counts,
        )

        if not selected_reviewers:
            return

        await self._gh.request_reviewers(
            owner,
            repo,
            pr_number,
            selected_reviewers,
            installation_id,
        )

        # The idempotency guard above only protects a retry that starts
        # fresh — it does nothing for a failure *between* request_reviewers()
        # succeeding and this audit record landing. request_reviewers()
        # itself is reasonably safe to repeat (GitHub does not duplicate an
        # already-requested reviewer), but the notify_comment below is not:
        # it creates a new, visible PR comment every time it runs. So the
        # audit record — which is what the guard above checks — is written
        # and committed here, immediately after the GitHub assignment call
        # and *before* the notification comment, rather than after both.
        #
        # The tradeoff this accepts: if posting the notification comment
        # itself fails (or the process dies between the commit above and
        # that call), a redelivery will see this audit row, take the early
        # return above, and the mention comment is simply never posted —
        # a silently skipped notification, not a duplicate one. That is a
        # deliberate choice: a missed "please review" mention is low-harm
        # and easily noticed by the reviewer checking the PR directly,
        # whereas a duplicated public comment is visible noise with no
        # clean way to retract it. Making the notification itself
        # independently recoverable (e.g. its own completion marker) would
        # close this remaining gap but is not attempted here.
        await audit.record(
            db,
            action="pr.reviewer_assigned",
            owner=owner,
            repo=repo,
            target_number=pr_number,
            target_login=author,
            reason="Automatically assigned reviewers",
            metadata={
                "reviewers": selected_reviewers,
                "reviewers_count": len(selected_reviewers),
                "strategy": cfg.strategy,
            },
        )
        await db.commit()

        if cfg.notify_comment == "mention":
            mentions = " ".join(
                f"@{reviewer}"
                for reviewer in selected_reviewers
            )

            await self._gh.post_comment(
                owner,
                repo,
                pr_number,
                f"{mentions} please review this PR 🙏",
                installation_id,
            )