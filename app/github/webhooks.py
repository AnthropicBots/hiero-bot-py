# app/github/webhooks.py — Webhook router

from __future__ import annotations

import csv
import difflib
import hashlib
import hmac
import time  # #5
from datetime import UTC, date, datetime
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.billing.gating import is_premium
from app.config.loader import ConfigInvalid, ConfigLoader
from app.db.models import Account, AccountRepo
from app.github.client import GitHubClient
from app.github.replay_guard import is_replay, release_delivery
from app.messaging.renderer import render
from app.utils.logger import get_logger
from app.utils.settings import settings
from app.workflows.conflict_label import ConflictLabelWorkflow
from app.workflows.counters import (
    contributor_id,
    lock_contribution_repository,
    merge_rank,
    record_activity_day,
    record_contribution_event,
    review_count,
)
from app.workflows.issuemanagement import IssueManagementWorkflow
from app.workflows.milestone_notices import deliver_milestone, queue_milestone
from app.workflows.onboarding import OnboardingWorkflow
from app.workflows.pr_actionable import is_actionable_pr
from app.workflows.pr_health_ci import (
    cancel_pending_health_checks,
    handle_ci_event,
    locked_pr_session,
    queue_health_check,
    wait_for_ci,
)
from app.workflows.pr_size import PRSizeWorkflow
from app.workflows.prhealth import PRHealthWorkflow
from app.workflows.progression import ProgressionWorkflow
from app.workflows.pullrequest import PullRequestWorkflow
from app.workflows.reviewerassignment import ReviewerAssignmentWorkflow

log = get_logger("github.webhooks")
ACTIVITY_EVENTS = frozenset({
    "issues",
    "issue_comment",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "push",
    "commit_comment",
})


def _activity_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _activity_entries(
    event: str, payload: dict[str, Any]
) -> list[tuple[dict, str | None]]:
    action = payload.get("action")
    if (event == "issues" and action == "deleted") or (
        event in {
            "issue_comment",
            "pull_request_review_comment",
            "commit_comment",
        }
        and action == "deleted"
    ) or (event == "pull_request_review" and action == "dismissed"):
        return []

    if event == "push":
        return [
            (commit.get("author") or {}, commit.get("timestamp"))
            for commit in payload.get("commits") or []
        ]

    sender = payload.get("sender") or {}
    if event == "issues":
        return [(sender, (payload.get("issue") or {}).get("updated_at"))]
    if event == "pull_request":
        pull_request = payload.get("pull_request") or {}
        timestamp = (
            pull_request.get("merged_at")
            if payload.get("action") == "closed"
            and pull_request.get("merged") is True
            else pull_request.get("updated_at") or pull_request.get("created_at")
        )
        return [(sender, timestamp)]

    object_key = {
        "issue_comment": "comment",
        "pull_request_review_comment": "comment",
        "commit_comment": "comment",
        "pull_request_review": "review",
    }.get(event)
    if object_key:
        activity = payload.get(object_key) or {}
        if event == "pull_request_review" and payload.get("action") == "submitted":
            timestamp = activity.get("submitted_at") or activity.get("created_at")
        elif payload.get("action") == "edited":
            # Deliberately no `or activity.get("created_at")` fallback here:
            # created_at describes when the comment/review was originally
            # posted, not when this edit happened, and crediting the editor
            # on the original creation day (possibly a prior UTC day, or
            # before this repo's tracking window even started) would be
            # wrong, not just imprecise. GitHub populates updated_at on
            # every comment/review object even when it has never been
            # edited (equal to created_at at creation time), so a missing
            # updated_at here means an unexpected/incomplete payload. The
            # caller already treats a None timestamp as "skip this entry"
            # (see the `occurred_at is None` check in handle()), so
            # rejecting rather than guessing is the safe default.
            timestamp = activity.get("updated_at")
        else:
            timestamp = activity.get("created_at") or activity.get("updated_at")
        return [(sender or activity.get("user") or {}, timestamp)]
    return []


def _utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def _activity_tracking_since(
    db: AsyncSession,
    installation_id: int,
    owner: str,
    repo: str,
) -> datetime | None:
    tracking = (
        await db.execute(
            select(Account.installed_at, AccountRepo.created_at)
            .join(AccountRepo, AccountRepo.account_id == Account.id)
            .where(
                Account.github_installation_id == installation_id,
                func.lower(Account.org_login) == owner.lower(),
                func.lower(AccountRepo.repo_name) == repo.lower(),
            )
        )
    ).first()
    if tracking is None:
        return None
    installed_at, repo_created_at = tracking
    return max(_utc_datetime(installed_at), _utc_datetime(repo_created_at))



def build_help_message(ctx: dict, intro_template: str | None = None) -> str:
    """
    Dynamically generate the command list for /help:
    - Include only commands that are enabled in config.
    - Include only commands allowed for the account's tier (premium commands hidden on free accounts).
    - Use the help_intro template for the surrounding text.
    """
    account = ctx.get("account")
    premium = is_premium(account)
    cfg = ctx.get("config")

    commands: list[tuple[str, str]] = []

    # Onboarding workflow commands (/assign, /unassign)
    onboarding_enabled = True
    if cfg and hasattr(cfg, "workflows") and hasattr(cfg.workflows, "onboarding"):
        onboarding_enabled = cfg.workflows.onboarding.enabled

    if onboarding_enabled:
        commands.append(("/assign", "Self-assign this issue (eligibility checked)"))
        commands.append(("/unassign", "Remove yourself from this issue"))

    # Progression workflow command (/check-eligibility) - premium gate
    progression_enabled = True
    if cfg and hasattr(cfg, "workflows") and hasattr(cfg.workflows, "progression"):
        progression_enabled = cfg.workflows.progression.enabled

    if premium and progression_enabled:
        commands.append(("/check-eligibility", "View your role progression status"))

    # General commands available across tiers
    commands.append(("/label <name>", "Add a label to this issue (maintainers only)"))
    commands.append(("/help", "Show this message"))

    rows = "\n".join(f"| `{cmd}` | {desc} |" for cmd, desc in commands)

    overrides = (
        {"help_intro": intro_template} if intro_template is not None
        else getattr(cfg, "messages", None)
    )
    intro = render("help_intro", overrides=overrides)
    return f"""{intro}

| Command | Description |
|---------|-------------|
{rows}

_Powered by [Maintainer Bot](https://github.com/AnthropicBots)_"""


def _parse_label_names(raw: str) -> list[str]:
    """
    Parse label names from a /label command string.
    Commas separate multiple labels.
    Quotes are optional around label names.
    """
    if not raw or not raw.strip():
        return []
    try:
        reader = csv.reader([raw], skipinitialspace=True)
        items = next(reader, [])
    except Exception:
        items = raw.split(",")

    labels = []
    for item in items:
        cleaned = item.strip()
        if (cleaned.startswith('"') and cleaned.endswith('"')) or (
            cleaned.startswith("'") and cleaned.endswith("'")
        ):
            cleaned = cleaned[1:-1].strip()
        if cleaned:
            labels.append(cleaned)
    return labels


class WebhookRouter:
    def __init__(self, gh: GitHubClient, config_loader: ConfigLoader) -> None:
        self._gh = gh
        self._config_loader = config_loader

    async def handle(self, request: Request, db: AsyncSession) -> dict:
        # Signature verification (supports current & rotated secret)
        if settings.github_webhook_secret or settings.github_webhook_secret_old or settings.is_production:
            self._verify_signature(request, await request.body())

        delivery_id = request.headers.get("X-GitHub-Delivery", "").strip()
        if not delivery_id:
            raise HTTPException(status_code=400, detail="Missing X-GitHub-Delivery header")

        # #5 — skew check, defense-in-depth alongside signature and replay checks
        date_header = request.headers.get("Date")
        delivery_sent_at: datetime | None = None
        if date_header:
            try:
                from email.utils import parsedate_to_datetime

                parsed_date = parsedate_to_datetime(date_header)
                sent_at = parsed_date.timestamp()
                skew = abs(time.time() - sent_at)
                if skew > settings.webhook_max_skew_seconds:
                    log.warning(
                        "Webhook delivery %s exceeded max skew (%.0fs)",
                        delivery_id,
                        skew,
                    )
                    raise HTTPException(
                        status_code=401, detail="Delivery timestamp out of range"
                    )
                delivery_sent_at = _activity_timestamp(parsed_date.isoformat())
            except (TypeError, ValueError):
                pass  # unparseable Date header — skip, don't fail the request

        event = request.headers.get("X-GitHub-Event", "")
        if await is_replay(db, delivery_id, event):
            log.debug("Skipped duplicate webhook delivery")
            return {"status": "duplicate"}

        payload: dict[str, Any] = await request.json()

        # Handle installation lifecycle events (which do not require repository payload)
        if event == "installation":
            return await self._handle_installation(payload, db)
        elif event == "installation_repositories":
            try:
                return await self._handle_installation_repositories(
                    payload, db, delivery_sent_at
                )
            except HTTPException as exc:
                if exc.status_code == 409:
                    try:
                        await release_delivery(db, delivery_id)
                    except Exception:
                        log.exception(
                            "Failed to release webhook delivery %s after retryable error",
                            delivery_id,
                        )
                raise
            except Exception:
                # HTTPException (validation failures: malformed payload,
                # bad installation ID, etc.) is handled above and is NOT
                # released here — retrying the same malformed delivery
                # would just fail the same way. Anything else reaching
                # this point is a transient failure (a DB/connection error
                # inside the account/repo transaction, say): the
                # transaction itself has already rolled back, but the
                # delivery claim that is_replay() committed before this
                # handler ran is still marked processed. Release it too,
                # matching the activity-day and pull_request(_review)
                # handlers below, so GitHub's retry of this delivery is
                # not mistaken for a duplicate.
                try:
                    await release_delivery(db, delivery_id)
                except Exception:
                    log.exception(
                        "Failed to release webhook delivery %s after retryable error",
                        delivery_id,
                    )
                raise

        repo_data = payload.get("repository")
        installation_data = payload.get("installation")
        if not repo_data or not installation_data:
            return {"ok": True, "skipped": "no repo/installation"}

        owner = repo_data["owner"]["login"]
        repo = repo_data["name"]
        installation_id = installation_data["id"]

        if event in ACTIVITY_EVENTS:
            try:
                activity_since = await _activity_tracking_since(
                    db, installation_id, owner, repo
                )
                activity_days: dict[tuple[int, date], datetime] = {}
                user_cache: dict[str, dict] = {}
                for activity_actor, timestamp in _activity_entries(event, payload):
                    occurred_at = _activity_timestamp(timestamp)
                    if (
                        occurred_at is None
                        or activity_since is None
                        or occurred_at < activity_since
                    ):
                        continue

                    # Attribution policy note (see the matching note on the
                    # "commits" branch of
                    # app.workflows.contribution_backfill._reconcile_repo_activity,
                    # which recovers push activity when a webhook delivery
                    # was missed): both paths share the same underlying
                    # rule — credit a commit only to a GitHub-linked
                    # identity, never to a different human (e.g. whoever
                    # pushed/merged/rebased it) merely to fill an
                    # attribution gap — but they are NOT equivalent in what
                    # they can recover, and this is an intentional,
                    # documented recovery limitation rather than parity
                    # between the two paths:
                    #
                    # This (push webhook) path additionally resolves a
                    # best-effort `username`/`login` guess that GitHub
                    # includes on the push payload's commit.author even
                    # when it has not resolved a full linked account, by
                    # looking that username up via the API. The
                    # commits-list API used for branch-commit reconciliation
                    # does not expose any such username candidate per
                    # commit — only a pre-resolved (possibly null)
                    # top-level author/committer account object — so there
                    # is nothing for that path to look up.
                    #
                    # Consequence: a commit whose push webhook is delivered
                    # can be credited here via the username lookup, while
                    # the *same* commit, if that webhook is missed and it
                    # is instead recovered later by reconciliation, may go
                    # uncredited because reconciliation has no username to
                    # resolve. This is a best-effort recovery gap, not a
                    # wrong-attribution bug: reconciliation never guesses a
                    # different identity, it simply has strictly less
                    # information available to it than a live webhook
                    # delivery did.
                    actor_id = contributor_id(activity_actor)
                    if actor_id is None and event == "push":
                        login = activity_actor.get("username") or activity_actor.get(
                            "login"
                        )
                        if isinstance(login, str) and login:
                            if login not in user_cache:
                                user_cache[login] = await self._gh.get_user(
                                    login, installation_id
                                )
                            actor_id = contributor_id(user_cache[login])

                    if actor_id is not None:
                        activity_days[(actor_id, occurred_at.date())] = occurred_at

                for (actor_id, _), occurred_at in activity_days.items():
                    await record_activity_day(
                        db, owner, repo, actor_id, occurred_at
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                if delivery_id:
                    try:
                        await release_delivery(db, delivery_id)
                    except Exception:
                        log.exception(
                            "Failed to release webhook delivery %s after activity error",
                            delivery_id,
                        )
                raise

        new_contribution = False
        backfill_page = None
        notice_id = None
        if event in {"pull_request", "pull_request_review"}:
            try:
                pr = payload.get("pull_request") or {}
                actor: dict[str, Any] = {}
                if event == "pull_request_review" and payload.get("action") == "submitted":
                    actor = (payload.get("review") or {}).get("user") or {}
                elif event == "pull_request" and payload.get("action") == "closed" and pr.get("merged") is True:
                    actor = pr.get("user") or {}
                user_id = contributor_id(actor)
                if user_id is not None:
                    backfill_page = await lock_contribution_repository(db, installation_id, repo)
                new_contribution = await record_contribution_event(
                    db,
                    owner,
                    repo,
                    event,
                    payload,
                    activity_since=activity_since,
                    record_activity=activity_since is not None,
                )
                login = actor.get("login")
                if new_contribution and backfill_page is not None and user_id is not None and login:
                    kind = "review" if event == "pull_request_review" else "merge"
                    if kind == "review":
                        milestone_count = await review_count(db, owner, repo, user_id)
                    else:
                        milestone_count = await merge_rank(
                            db, owner, repo, user_id, pr["number"], datetime.fromisoformat(pr["merged_at"]),
                        )
                    notice_id = queue_milestone(
                        db, owner, repo, installation_id, pr["number"], kind, login, milestone_count, backfill_page > 0,
                        author_id=user_id if kind == "merge" else None,
                    )
                await db.commit()
            except Exception:
                await db.rollback()
                if delivery_id:
                    try:
                        await release_delivery(db, delivery_id)
                    except Exception:
                        log.exception("Failed to release webhook delivery %s", delivery_id)
                raise
            if notice_id is not None:
                await deliver_milestone(db, self._gh, notice_id, self._config_loader)
            if event == "pull_request_review":
                return {"ok": True}

        # Invalidate config cache before loading so config changes are
        # discovered even when a negative-cache entry exists.
        if event == "push":
            commits = payload.get("commits", [])
            config_changed = any(
                ".github/hiero-bot.yml"
                in (
                    commit.get("modified", [])
                    + commit.get("added", [])
                    + commit.get("removed", [])
                )
                for commit in commits
            )
            if config_changed:
                self._config_loader.invalidate(owner, repo)
                log.info("Config cache invalidated for %s/%s", owner, repo)

        try:
            config = await self._config_loader.load(owner, repo, installation_id)
        except ConfigInvalid:
            # ConfigLoader logs the invalid config when it is first cached.
            # Avoid repeating an ERROR for every webhook delivery that
            # encounters the cached invalid configuration.
            return {"ok": True, "skipped": "invalid config"}
        except Exception:
            # Unlike ConfigInvalid (a permanent, already-logged condition),
            # anything else here — a transient I/O error loading config,
            # say — deserves a chance to succeed on retry. The activity-day
            # block above may already have committed and released its own
            # concerns; this release is for the *rest* of this event's
            # processing, which has not run yet.
            if delivery_id:
                try:
                    await release_delivery(db, delivery_id)
                except Exception:
                    log.exception(
                        "Failed to release webhook delivery %s after config load error",
                        delivery_id,
                    )
            raise

        if config is None:
            log.debug("No config for %s/%s — skipping", owner, repo)
            return {"ok": True, "skipped": "no config"}

        # Look up the Account so downstream handlers can check plan_tier.
        try:
            account = await db.scalar(
                select(Account).where(
                    Account.github_installation_id == installation_id
                )
            )
        except Exception:
            if delivery_id:
                try:
                    await release_delivery(db, delivery_id)
                except Exception:
                    log.exception(
                        "Failed to release webhook delivery %s after account lookup error",
                        delivery_id,
                    )
            raise

        ctx = {
            "owner": owner,
            "repo": repo,
            "installation_id": installation_id,
            "config": config,
            "db": db,
            "account": account,
            "new_contribution": new_contribution,
            "delivery_id": delivery_id,
        }

        await self._dispatch(event, payload, ctx)
        return {"ok": True}

    async def _dispatch(self, event: str, payload: dict, ctx: dict) -> None:
        action = payload.get("action", "")
        owner, repo = ctx["owner"], ctx["repo"]

        try:
            if event == "issues":
                await self._handle_issues(action, payload, ctx)

            elif event == "pull_request":
                await self._handle_pull_request(action, payload, ctx)

            elif event in {"check_run", "check_suite", "status"}:
                await handle_ci_event(self._gh, ctx, event, payload)

            elif event == "issue_comment":
                if action == "created":
                    body = payload.get("comment", {}).get("body", "")
                    if body.startswith("/"):
                        await self._handle_slash_command(body, payload, ctx)

            elif event == "push":
                await ConflictLabelWorkflow(self._gh).handle_push(ctx, payload)
                log.debug("Processed push event for %s/%s", owner, repo)

            else:
                log.debug("No handler for event=%s", event)

        except Exception:
            log.exception(
                "Error in %s handler for %s/%s",
                event,
                owner,
                repo,
            )
            # This intentionally still returns normally (see the comment
            # on handle()'s _dispatch() call): a bug in one workflow must
            # not turn into a 500 that GitHub retries forever, since a
            # deterministic bug would fail identically on every retry and
            # repeated 5xx responses risk GitHub disabling the webhook.
            # However, the delivery claim committed by is_replay() before
            # this handler ran would otherwise stay marked processed
            # forever even though the actual workflow (onboarding, issue
            # label handling, slash commands, push-based conflict
            # labeling, CI event handling, ...) never completed — with no
            # way to recover short of a human noticing the logged
            # exception and manually re-triggering a GitHub redelivery,
            # which would itself be silently dropped as a duplicate while
            # the claim is held. Release it so that a manual redelivery
            # (or any future automatic retry policy) is not blocked by our
            # own idempotency guard.
            #
            # This assumes the handlers above tolerate at-least-once
            # delivery of the same event; that has not been separately
            # audited here, and is a pre-existing property of this code,
            # not something introduced by this change — swallowing the
            # exception without releasing the claim, as before, simply
            # discarded the retry opportunity entirely rather than
            # guaranteeing idempotence.
            delivery_id = ctx.get("delivery_id")
            db = ctx.get("db")
            if delivery_id and db is not None:
                try:
                    await release_delivery(db, delivery_id)
                except Exception:
                    log.exception(
                        "Failed to release webhook delivery %s after handler error",
                        delivery_id,
                    )

    #  Event handlers

    async def _handle_issues(self, action: str, payload: dict, ctx: dict) -> None:
        wf_onboard = OnboardingWorkflow(self._gh)
        wf_issue = IssueManagementWorkflow(self._gh)

        if action == "opened":
            await wf_onboard.handle_new_contributor(ctx, payload)
        elif action == "labeled":
            await wf_issue.handle_label_escalation(ctx, payload)

    async def _handle_pull_request(self, action: str, payload: dict, ctx: dict) -> None:
        wf_pr = PullRequestWorkflow(self._gh)
        wf_reviewer = ReviewerAssignmentWorkflow(self._gh)
        wf_prog = ProgressionWorkflow(self._gh)

        pr = payload.get("pull_request", {})
        if not pr:
            return

        if action == "converted_to_draft":
            number = pr.get("number")
            if isinstance(number, int) and not isinstance(number, bool):
                await cancel_pending_health_checks(ctx, number)
            return

        if action == "opened" and pr.get("draft"):
            return

        account = ctx.get("account")
        premium = account is not None and is_premium(account)

        # Each step is isolated: one failing (e.g. GitHub rejecting a reviewer
        # request with 422) must not silently skip the steps after it. Any
        # step names collected into `failed_steps` are raised as a single
        # exception once every step has had a chance to run, so _dispatch()'s
        # existing failure handling (log + release the delivery claim for
        # retry) still applies, without abandoning the step-isolation
        # guarantee above.
        failed_steps: list[str] = []

        if action in ("opened", "ready_for_review", "synchronize", "reopened"):
            if not await self._run_step(
                "quality gates", wf_pr.handle_pr_opened(ctx, payload, action), ctx
            ):
                failed_steps.append("quality gates")

            if not is_actionable_pr(pr):
                return

            # Reviewer assignment is a Premium feature (AI-powered rota).
            if action in ("opened", "ready_for_review"):
                if premium:
                    if not await self._run_step(
                        "reviewer assignment", wf_reviewer.handle_pr_opened(ctx, payload), ctx
                    ):
                        failed_steps.append("reviewer assignment")
                else:
                    log.debug(
                        "Skipping reviewer assignment for %s/%s — account is not premium",
                        ctx.get("owner"),
                        ctx.get("repo"),
                    )

            # PR health scoring is available to all accounts (free feature).
            if not await self._run_step(
                "health scoring", self._schedule_health_score(ctx, payload), ctx
            ):
                failed_steps.append("health scoring")
            if not pr.get("draft") and not await self._run_step(
                "PR size labeling", PRSizeWorkflow(self._gh).label_pr(ctx, pr.get("number")), ctx
            ):
                failed_steps.append("PR size labeling")

            if not pr.get("draft") and not await self._run_step(
                "conflict labeling",
                ConflictLabelWorkflow(self._gh).handle_pr_event(ctx, payload, action),
                ctx,
            ):
                failed_steps.append("conflict labeling")

        elif action == "edited" and not pr.get("draft") and "body" in (payload.get("changes") or {}):
            if not await self._run_step(
                "health scoring", self._schedule_health_score(ctx, payload), ctx
            ):
                failed_steps.append("health scoring")

        elif action == "closed" and pr.get("merged"):
            await wf_prog.handle_merged_pr(ctx, payload)

        if failed_steps:
            # Re-raising here (rather than inside _run_step) is what lets
            # _dispatch()'s existing except-Exception block see the failure
            # and release the webhook delivery claim, without losing the
            # per-step isolation above: every step was already attempted.
            #
            # Of the five steps above, quality gates, health scoring, PR-size
            # labeling, and conflict labeling all re-sync current PR state
            # (editing an existing bot comment / re-applying the same label)
            # rather than appending, so re-running them on retry is already
            # safe. Reviewer assignment was the one exception — see the
            # idempotency guard added to ReviewerAssignmentWorkflow.handle_pr_opened.
            raise RuntimeError(
                f"PR step(s) failed for {ctx.get('owner')}/{ctx.get('repo')}#"
                f"{pr.get('number')}: {', '.join(failed_steps)}"
            )

    async def _schedule_health_score(self, ctx: dict, payload: dict) -> None:
        pr = payload["pull_request"]

        if wait_for_ci(ctx["config"]):
            await queue_health_check(ctx, pr, self._gh)
            return

        number = pr.get("number")
        expected_sha = (pr.get("head") or {}).get("sha")
        if not isinstance(expected_sha, str) or not expected_sha:
            log.warning(
                "Skipping PR health scoring for #%s: webhook payload has no head SHA",
                number,
            )
            return
        if not isinstance(number, int) or isinstance(number, bool):
            log.warning(
                "Skipping PR health scoring: webhook payload has an invalid PR number"
            )
            return

        async def before_publish() -> bool:
            current = await self._gh.get_pull_request(
                ctx["owner"],
                ctx["repo"],
                number,
                ctx["installation_id"],
            )
            return (
                is_actionable_pr(current)
                and (current.get("head") or {}).get("sha") == expected_sha
            )

        # Share the same per-PR lock used by CI queueing and worker publication.
        async with locked_pr_session(ctx, number) as publish_db:
            publish_ctx = {
                **ctx,
                "db": publish_db,
            }

            await PRHealthWorkflow(self._gh).score_pr(
                publish_ctx,
                payload,
                before_publish=before_publish,
            )

    @staticmethod
    async def _run_step(name: str, step, ctx: dict) -> bool:
        """Run one PR substep in isolation. Returns False (and logs) on any
        exception instead of raising, so a failure here never skips the
        remaining steps for this delivery; the caller collects failed step
        names and raises once, after every step has been attempted, so
        _dispatch() can still see the failure and release the delivery claim
        for retry (see _handle_pull_request)."""
        try:
            await step
        except Exception:
            log.exception(
                "PR step '%s' failed for %s/%s; continuing with remaining steps",
                name,
                ctx.get("owner"),
                ctx.get("repo"),
            )
            return False
        return True

    #  Slash commands

    async def _handle_slash_command(self, body: str, payload: dict, ctx: dict) -> None:
        parts = body.strip().split(maxsplit=1)
        command = parts[0].lower()
        issue_number = (payload.get("issue") or {}).get("number")
        commenter = (payload.get("comment") or {}).get("user", {}).get("login")

        log.info("Slash command %s by @%s on #%s", command, commenter, issue_number)

        wf_onboard = OnboardingWorkflow(self._gh)
        wf_prog = ProgressionWorkflow(self._gh)
        gh = self._gh

        if command == "/assign":
            await wf_onboard.handle_self_assign(ctx, payload)

        elif command == "/unassign":
            if issue_number and commenter:
                await gh.remove_assignees(
                    ctx["owner"],
                    ctx["repo"],
                    issue_number,
                    [commenter],
                    ctx["installation_id"],
                )
                await gh.post_comment(
                    ctx["owner"],
                    ctx["repo"],
                    issue_number,
                    render(
                        "unassign_confirmed", overrides=ctx["config"].messages, login=commenter,
                    ),
                    ctx["installation_id"],
                )

        elif command == "/check-eligibility":
            account = ctx.get("account")
            if not is_premium(account):
                log.info(
                    "Silently ignoring /check-eligibility for %s/%s — account is not premium",
                    ctx.get("owner"),
                    ctx.get("repo"),
                )
                return
            await wf_prog.check_and_report(ctx, payload)

        elif command == "/help":
            if issue_number:
                help_text = build_help_message(ctx)
                await gh.post_comment(
                    ctx["owner"],
                    ctx["repo"],
                    issue_number,
                    help_text,
                    ctx["installation_id"],
                )

        elif command == "/label":
            raw_args = parts[1].strip() if len(parts) > 1 else ""
            if raw_args:
                await self._handle_label_command(raw_args, payload, ctx)

        else:
            log.debug("Unknown slash command: %s", command)

    async def _handle_label_command(
        self, raw_labels: str, payload: dict, ctx: dict
    ) -> None:
        issue = payload.get("issue") or {}
        issue_number = issue.get("number")
        commenter = (payload.get("comment") or {}).get("user", {}).get("login")

        if not issue_number or not commenter:
            return

        inst = ctx["installation_id"]

        permission = await self._gh.get_collaborator_permission(
            ctx["owner"],
            ctx["repo"],
            commenter,
            inst,
        )
        allowed = permission in {"admin", "maintain", "write"}

        if not allowed:
            await self._gh.post_comment(
                ctx["owner"],
                ctx["repo"],
                issue_number,
                f"⛔ @{commenter} — only committers and maintainers can add labels via `/label`.",
                inst,
            )
            return

        requested_labels = _parse_label_names(raw_labels)
        if not requested_labels:
            return

        repo_labels = await self._gh.list_labels(ctx["owner"], ctx["repo"], inst)
        existing_names = [
            lbl["name"] if isinstance(lbl, dict) else str(lbl)
            for lbl in (repo_labels or [])
        ]
        canonical_map = {name.lower(): name for name in existing_names}

        valid_labels: list[str] = []
        unknown_labels: list[str] = []

        for req in requested_labels:
            lower_req = req.lower()
            if lower_req in canonical_map:
                canonical_name = canonical_map[lower_req]
                if canonical_name not in valid_labels:
                    valid_labels.append(canonical_name)
            else:
                if req not in unknown_labels:
                    unknown_labels.append(req)

        for label in valid_labels:
            await self._gh.add_label(
                ctx["owner"],
                ctx["repo"],
                issue_number,
                label,
                inst,
                create_if_missing=False,
            )

        if unknown_labels:
            if len(unknown_labels) == 1:
                unk = unknown_labels[0]
                matches = difflib.get_close_matches(unk, existing_names, n=3, cutoff=0.6)
                if matches:
                    suggestions = ", ".join(f"`{m}`" for m in matches)
                    msg = f"⚠️ Label `{unk}` does not exist in this repository. Did you mean: {suggestions}?"
                else:
                    msg = f"⚠️ Label `{unk}` does not exist in this repository."
            else:
                lines = ["⚠️ The following label(s) do not exist in this repository:"]
                for unk in unknown_labels:
                    matches = difflib.get_close_matches(unk, existing_names, n=3, cutoff=0.6)
                    if matches:
                        suggestions = ", ".join(f"`{m}`" for m in matches)
                        lines.append(f"- `{unk}` (did you mean: {suggestions}?)")
                    else:
                        lines.append(f"- `{unk}`")
                msg = "\n".join(lines)

            await self._gh.post_comment(
                ctx["owner"],
                ctx["repo"],
                issue_number,
                msg,
                inst,
            )

    #  Signature verification

    @staticmethod
    def _verify_signature(request: Request, body: bytes) -> None:
        sig_header = request.headers.get("X-Hub-Signature-256", "")
        if not sig_header:
            raise HTTPException(status_code=401, detail="Missing signature")

        secrets = [s for s in (settings.github_webhook_secret, settings.github_webhook_secret_old) if s]

        for secret in secrets:
            expected = (
                "sha256="
                + hmac.new(
                    secret.encode("utf-8"),
                    body,
                    hashlib.sha256,
                ).hexdigest()
            )
            if hmac.compare_digest(
                sig_header.encode("utf-8"), expected.encode("utf-8")
            ):
                return

        raise HTTPException(status_code=401, detail="Invalid signature")

    # ── Installation Webhook Handlers ──────────────────────────

    @staticmethod
    def _installation_insert(table: Any, dialect: str) -> Any:
        if dialect == "sqlite":
            return sqlite_insert(table)

        if dialect == "postgresql":
            return postgresql_insert(table)

        raise RuntimeError(
            f"Unsupported database dialect for installation upsert: {dialect}"
        )

    @staticmethod
    def _installation_transaction(db: AsyncSession) -> Any:
        """Return a transaction context appropriate for the current session."""
        if db.in_transaction():
            return db.begin_nested()

        return db.begin()

    async def _upsert_installation_account(
        self,
        db: AsyncSession,
        installation_id: int,
        account_info: dict,
        error_detail: str,
        installed_at: datetime | None,
    ) -> Account:
        github_account_id = account_info.get("id")
        org_login = account_info.get("login")
        account_type = account_info.get("type", "Organization")

        if (
            isinstance(github_account_id, bool)
            or not isinstance(github_account_id, int)
            or github_account_id <= 0
            or not isinstance(org_login, str)
            or not org_login.strip()
            or not isinstance(account_type, str)
            or not account_type.strip()
        ):
            raise HTTPException(status_code=400, detail=error_detail)

        org_login = org_login.strip()
        account_type = account_type.strip()
        dialect = db.get_bind().dialect.name

        account_stmt = (
            self._installation_insert(Account, dialect)
            .values(
                github_installation_id=installation_id,
                github_account_id=github_account_id,
                org_login=org_login,
                account_type=account_type,
                plan_tier="free",
                installed_at=installed_at or datetime.now(UTC),
                suspended_at=None,
            )
            .on_conflict_do_update(
                index_elements=[Account.github_installation_id],
                set_={
                    "github_account_id": github_account_id,
                    "org_login": org_login,
                    "account_type": account_type,
                    "suspended_at": None,
                    **(
                        {"installed_at": installed_at}
                        if installed_at is not None
                        else {}
                    ),
                },
            )
        )

        await db.execute(account_stmt)

        account = await db.scalar(
            select(Account)
            .where(Account.github_installation_id == installation_id)
            .execution_options(populate_existing=True)
        )

        if account is None:
            raise RuntimeError(
                f"Installation account {installation_id} was not available after upsert"
            )

        return account

    async def _handle_installation(self, payload: dict, db: AsyncSession) -> dict:
        action = payload.get("action", "")
        inst = payload.get("installation")

        if not isinstance(inst, dict):
            raise HTTPException(
                status_code=400,
                detail="Invalid installation payload: installation object is missing",
            )

        inst_id = inst.get("id")

        if inst_id is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid installation payload: installation ID is missing",
            )

        if isinstance(inst_id, bool) or not isinstance(inst_id, int) or inst_id <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid installation payload: installation ID must be a positive integer",
            )

        if action in ("created", "unsuspend", "unsuspended"):
            account_info = inst.get("account")

            if not isinstance(account_info, dict):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid installation payload: account information is missing",
                )

            repos = payload.get("repositories", [])

            if not isinstance(repos, list):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid installation payload: repositories must be a list",
                )

            repo_names = set()

            for repo_data in repos:
                if not isinstance(repo_data, dict):
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid installation payload: repository entry must be an object",
                    )

                repo_name = repo_data.get("name")

                if not isinstance(repo_name, str):
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid installation payload: repository name must be a string",
                    )

                normalized_name = repo_name.strip()

                if not normalized_name or len(normalized_name) > 128:
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid installation payload: repository name is empty or too long",
                    )

                repo_names.add(normalized_name)

            async with self._installation_transaction(db):
                installed_at = _activity_timestamp(inst.get("created_at"))
                repo_tracking_since = installed_at or datetime.now(UTC)
                acc = await self._upsert_installation_account(
                    db,
                    inst_id,
                    account_info,
                    "Invalid installation payload: account information is invalid",
                    installed_at,
                )
                org_login = acc.org_login

                if repo_names:
                    dialect = db.get_bind().dialect.name

                    repo_values = [
                        {
                            "account_id": acc.id,
                            "repo_name": repo_name,
                            "created_at": repo_tracking_since,
                        }
                        for repo_name in sorted(repo_names)
                    ]

                    repo_stmt = (
                        self._installation_insert(AccountRepo, dialect)
                        .values(repo_values)
                        .on_conflict_do_update(
                            index_elements=[
                                AccountRepo.account_id,
                                AccountRepo.repo_name,
                            ],
                            set_={"created_at": repo_tracking_since},
                        )
                    )

                    await db.execute(repo_stmt)

            log.info(
                "Installation %s (%s) upserted with %d repos",
                inst_id,
                org_login,
                len(repo_names),
            )

        elif action in ("deleted", "suspend"):
            async with self._installation_transaction(db):
                existing_account = await db.scalar(
                    select(Account).where(
                        Account.github_installation_id == inst_id
                    )
                )

                if existing_account:
                    existing_account.suspended_at = datetime.now(UTC)

        return {"ok": True, "action": action}

    async def _handle_installation_repositories(
        self,
        payload: dict,
        db: AsyncSession,
        delivery_sent_at: datetime | None = None,
    ) -> dict:
        action = payload.get("action", "")
        installation = payload.get("installation")

        if not isinstance(installation, dict):
            raise HTTPException(
                status_code=400,
                detail="Invalid repository event: installation object is missing",
            )

        inst_id = installation.get("id")

        if inst_id is None:
            raise HTTPException(
                status_code=400,
                detail="Invalid repository event: installation ID is missing",
            )

        if isinstance(inst_id, bool) or not isinstance(inst_id, int) or inst_id <= 0:
            raise HTTPException(
                status_code=400,
                detail="Invalid repository event: installation ID must be a positive integer",
            )

        if action not in ("added", "removed"):
            return {"ok": True, "action": action}

        if action == "added":
            repositories = payload.get("repositories_added")
        else:
            repositories = payload.get("repositories_removed")

        if not isinstance(repositories, list):
            raise HTTPException(
                status_code=400,
                detail="Invalid repository event: repositories must be a list",
            )

        repo_names = set()

        for repo_data in repositories:
            if not isinstance(repo_data, dict):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid repository event: repository entry must be an object",
                )

            repo_name = repo_data.get("name")

            if not isinstance(repo_name, str):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid repository event: repository name must be a string",
                )

            normalized_name = repo_name.strip()

            if not normalized_name or len(normalized_name) > 128:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid repository event: repository name is empty or too long",
                )

            repo_names.add(normalized_name)

        async with self._installation_transaction(db):
            acc = await db.scalar(
                select(Account).where(
                    Account.github_installation_id == inst_id
                )
            )

            if acc is None:
                account_info = installation.get("account")

                if not isinstance(account_info, dict):
                    log.warning(
                        "Installation %s not found and repository event has no account information",
                        inst_id,
                    )
                    raise HTTPException(
                        status_code=409,
                        detail="Installation account not found; retry delivery",
                    )

                acc = await self._upsert_installation_account(
                    db,
                    inst_id,
                    account_info,
                    "Invalid repository event: installation account information is invalid",
                    _activity_timestamp(installation.get("created_at"))
                    or datetime.now(UTC),
                )

                log.info(
                    "Recovered missing installation account %s (%s) from repository event",
                    inst_id,
                    acc.org_login,
                )
            else:
                installed_at = _activity_timestamp(
                    installation.get("created_at")
                )
                if installed_at is not None:
                    acc.installed_at = installed_at

            if action == "added" and repo_names:
                dialect = db.get_bind().dialect.name

                # GitHub's installation_repositories payload carries no
                # per-repository timestamp, so there is no exact moment at
                # which the repository was actually added to the
                # installation. The best available signal is when GitHub
                # sent this webhook (the Date header), which is captured
                # close to the real event and is not pushed later by
                # whatever delayed this delivery's processing. Fall back to
                # "now" only when that header is missing or unparsable, and
                # treat it as an explicit, logged fallback rather than
                # silently relying on the AccountRepo.created_at column
                # default (which would use DB-write time and can be
                # arbitrarily later than when GitHub actually granted
                # access).
                repo_tracking_since = delivery_sent_at
                if repo_tracking_since is None:
                    repo_tracking_since = datetime.now(UTC)
                    log.warning(
                        "No usable webhook Date header for installation %s "
                        "repository addition; using processing time %s as "
                        "the repository tracking boundary",
                        inst_id,
                        repo_tracking_since.isoformat(),
                    )

                repo_values = [
                    {
                        "account_id": acc.id,
                        "repo_name": repo_name,
                        "created_at": repo_tracking_since,
                    }
                    for repo_name in sorted(repo_names)
                ]

                repo_stmt = (
                    self._installation_insert(AccountRepo, dialect)
                    .values(repo_values)
                    .on_conflict_do_nothing(
                        index_elements=[
                            AccountRepo.account_id,
                            AccountRepo.repo_name,
                        ]
                    )
                )

                await db.execute(repo_stmt)

            elif action == "removed" and repo_names:
                await db.execute(
                    delete(AccountRepo).where(
                        AccountRepo.account_id == acc.id,
                        AccountRepo.repo_name.in_(repo_names),
                    )
                )

        log.info(
            "%s %d repos for installation %s",
            "Added" if action == "added" else "Removed",
            len(repo_names),
            inst_id,
        )

        return {"ok": True, "action": action}
