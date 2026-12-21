# app/workflows/onboarding.py

from __future__ import annotations

import asyncio
import base64
import json
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.db.models import AuditLog
from app.github.client import GitHubClient
from app.utils import audit
from app.utils.logger import get_logger

log = get_logger("workflow.onboarding")


class _TrackedLock:
    """Track active users of an underlying asyncio lock."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._users = 0

    @asynccontextmanager
    async def acquire(self):
        self._users += 1
        try:
            await self._lock.acquire()
            try:
                yield
            finally:
                self._lock.release()
        finally:
            self._users -= 1

    @property
    def users(self) -> int:
        return self._users


class BoundedLockRegistry:
    """Bounded registry for asyncio locks with LRU eviction."""

    def __init__(self, max_capacity: int = 1024) -> None:
        if max_capacity < 1:
            raise ValueError("max_capacity must be at least 1")

        self._max_capacity = max_capacity
        self._locks: OrderedDict[tuple, _TrackedLock] = OrderedDict()

    def get(self, key: tuple) -> _TrackedLock:
        if key in self._locks:
            self._locks.move_to_end(key)
            return self._locks[key]

        if len(self._locks) >= self._max_capacity:
            for existing_key in list(self._locks.keys()):
                lock = self._locks[existing_key]
                if lock.users == 0:
                    del self._locks[existing_key]
                    break
            else:
                raise RuntimeError(
                    "Lock registry is at capacity and all locks are currently in use"
                )

        lock = _TrackedLock()
        self._locks[key] = lock
        return lock


_assign_locks = BoundedLockRegistry(max_capacity=2048)
_contributor_assign_locks = BoundedLockRegistry(max_capacity=2048)
# One mentor pick per repo at a time, so concurrent first-time contributors
# see each other's assignment instead of reading the same counts (#148).
_mentor_assign_locks = BoundedLockRegistry(max_capacity=2048)


def _get_assign_lock(
    owner: str,
    repo: str,
    issue_number: int,
) -> _TrackedLock:
    return _assign_locks.get((owner, repo, issue_number))


def _get_contributor_assign_lock(
    owner: str,
    repo: str,
    login: str,
) -> _TrackedLock:
    return _contributor_assign_locks.get((owner, repo, login.lower()))


# Bot detection. Substring matching is deliberately avoided — "bot" appears in
# plenty of human logins (robotics-sam, abbot, talbot), and silently skipping
# those people is worse than occasionally welcoming a bot.
BOT_LOGIN_SUFFIXES = ("[bot]",)
BOT_LOGIN_EXACT = frozenset(
    {
        "dependabot",
        "renovate",
        "renovate-bot",
        "github-actions",
        "codecov",
        "codecov-io",
        "greenkeeper",
        "snyk-bot",
        "imgbot",
        "allcontributors",
        "mergify",
        "stale",
        "semantic-release-bot",
        "pre-commit-ci",
    }
)

# GitHub reports how the author relates to the repository. Anyone in this set
# has demonstrably interacted with the project before, so they are not new.
ESTABLISHED_ASSOCIATIONS = frozenset(
    {"OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR"}
)


def looks_like_bot(login: str, account_type: str = "") -> bool:
    """True when the account is a bot by GitHub's own reckoning or by login shape."""
    if account_type == "Bot":
        return True

    normalized = login.lower()
    if any(normalized.endswith(suffix) for suffix in BOT_LOGIN_SUFFIXES):
        return True

    # Strip a trailing "-bot"/"bot" style qualifier before the exact match so
    # both "renovate" and "renovate-bot" resolve to a known automation account.
    return normalized in BOT_LOGIN_EXACT


class OnboardingWorkflow:
    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh

    async def handle_new_contributor(self, ctx: dict, payload: dict) -> None:
        cfg = ctx["config"].workflows.onboarding
        if not cfg.enabled:
            return

        sender = payload.get("sender", {})
        login: str = sender.get("login", "")
        issue = payload.get("issue") or {}
        issue_number: int | None = issue.get("number")
        if not login or not issue_number:
            return

        # `check_human_contributors: false` still respects GitHub's own account
        # type — it only turns off the heuristic login matching on top of it.
        if sender.get("type") == "Bot" or (
            cfg.check_human_contributors and looks_like_bot(login)
        ):
            log.debug("Skipping bot account: %s", login)
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db = ctx["db"]

        # Retry-safety: a GitHub redelivery of this *same* issue-opened
        # event can arrive after an earlier attempt already posted the
        # welcome comment and committed its audit record, but then failed
        # before mentor assignment completed (the delivery claim is
        # released on any dispatch-handler failure — see _dispatch() in
        # app.github.webhooks — which makes such a redelivery possible).
        # Scoping this check to the exact issue_number, not just the
        # login, is what distinguishes "this exact event already partially
        # ran" from "this login was welcomed on some earlier, unrelated
        # issue" (the latter is _already_welcomed()'s job, used below for
        # first-time detection, and must not short-circuit this check).
        retrying_completed_welcome = await self._welcome_recorded_for_issue(
            ctx, login, issue_number
        )

        if not retrying_completed_welcome:
            if cfg.welcome_first_time_only:
                first_time = await self._is_first_time(ctx, login, issue_number, issue)
                if not first_time:
                    log.debug(
                        "@%s is an established contributor in %s/%s — no welcome",
                        login,
                        owner,
                        repo,
                    )
                    return

            msg = self._build_welcome(login, cfg, ctx["config"].branding.name)
            await self._gh.post_comment(owner, repo, issue_number, msg, inst)

            await audit.record(
                db,
                action="contributor.welcomed",
                owner=owner,
                repo=repo,
                target_number=issue_number,
                target_login=login,
                reason="First-time contributor",
            )
            await db.commit()

        # Assign mentor. This check is independently retry-safe rather than
        # relying on whether the welcome block above just ran: a redelivery
        # that finds the welcome already recorded for this issue (above)
        # still needs to complete mentor assignment if an earlier attempt
        # never got that far.
        if (
            cfg.auto_assign_mentor
            and ctx["config"].mentor_team
            and not await self._already_mentor_assigned(ctx, issue_number, login)
        ):
            await self._assign_mentor(ctx, issue_number, login)

    async def handle_self_assign(self, ctx: dict, payload: dict) -> None:
        cfg = ctx["config"].workflows.onboarding
        if not cfg.enabled:
            return

        login: str = (payload.get("comment") or {}).get("user", {}).get("login", "")
        issue = payload.get("issue") or {}
        issue_number: int | None = issue.get("number")
        if not login or not issue_number:
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db = ctx["db"]

        async with _get_assign_lock(owner, repo, issue_number).acquire():
            live_issue = await self._gh.get(
                f"/repos/{owner}/{repo}/issues/{issue_number}", inst
            )
            assignees = [a["login"] for a in (live_issue.get("assignees") or [])]

            if assignees:
                if login in assignees:
                    msg = f"@{login} You're already assigned! 🎉"
                else:
                    msg = f"@{login} This issue is already assigned to @{assignees[0]}. Try another one!"
                await self._gh.post_comment(owner, repo, issue_number, msg, inst)
                return

            if cfg.max_concurrent_assignments is not None:
                async with _get_contributor_assign_lock(owner, repo, login).acquire():
                    ok, reason = await self._check_eligibility(ctx, login)
                    if not ok:
                        await self._gh.post_comment(
                            owner, repo, issue_number, reason, inst
                        )
                        return

                    await self._gh.add_assignees(
                        owner, repo, issue_number, [login], inst
                    )
            else:
                ok, reason = await self._check_eligibility(ctx, login)
                if not ok:
                    await self._gh.post_comment(
                        owner, repo, issue_number, reason, inst
                    )
                    return

                await self._gh.add_assignees(
                    owner, repo, issue_number, [login], inst
                )

            await self._gh.post_comment(
                owner,
                repo,
                issue_number,
                f"✅ @{login} has been assigned! Good luck — ask questions any time.",
                inst,
            )
            await audit.record(
                db,
                action="issue.assigned",
                owner=owner,
                repo=repo,
                target_number=issue_number,
                target_login=login,
                reason="Self-assignment via /assign",
            )
            await db.commit()

    # ── First-time detection ──────────────────────────────────

    async def _is_first_time(
        self, ctx: dict, login: str, issue_number: int, issue: dict
    ) -> bool:
        """
        Decide whether this is the contributor's first interaction with the repo.

        Three independent signals, cheapest first:

        1. `author_association` — GitHub already tells us when the author is an
           owner, member, collaborator or past contributor.
        2. The audit trail — if we welcomed them before, don't do it again, even
           if GitHub's view of them has since changed.
        3. Their issue/PR history in this repo — the only signal that catches
           someone who has opened issues but never had a PR merged, which is
           exactly the case the old code got wrong.
        """
        association = (issue.get("author_association") or "").upper()
        if association in ESTABLISHED_ASSOCIATIONS:
            return False

        if await self._already_welcomed(ctx, login):
            return False

        return await self._has_no_prior_issues(ctx, login, issue_number)

    async def _already_welcomed(self, ctx: dict, login: str) -> bool:
        try:
            result = await ctx["db"].execute(
                select(AuditLog.id)
                .where(
                    AuditLog.owner == ctx["owner"],
                    AuditLog.repo == ctx["repo"],
                    func.lower(AuditLog.target_login) == login.lower(),
                    AuditLog.action == "contributor.welcomed",
                )
                .limit(1)
            )
            return result.scalar() is not None
        except Exception as exc:
            log.warning("Could not check welcome history for @%s: %s", login, exc)
            return False

    async def _welcome_recorded_for_issue(
        self, ctx: dict, login: str, issue_number: int
    ) -> bool:
        """Unlike _already_welcomed() (any issue, for first-time detection),
        this is scoped to the exact issue — it answers "did *this* event's
        welcome step already complete", which is what retry-safety needs."""
        try:
            result = await ctx["db"].execute(
                select(AuditLog.id)
                .where(
                    AuditLog.owner == ctx["owner"],
                    AuditLog.repo == ctx["repo"],
                    AuditLog.target_number == issue_number,
                    func.lower(AuditLog.target_login) == login.lower(),
                    AuditLog.action == "contributor.welcomed",
                )
                .limit(1)
            )
            return result.scalar() is not None
        except Exception as exc:
            log.warning(
                "Could not check welcome history for @%s on #%s: %s",
                login,
                issue_number,
                exc,
            )
            return False

    async def _already_mentor_assigned(
        self, ctx: dict, issue_number: int, login: str
    ) -> bool:
        try:
            result = await ctx["db"].execute(
                select(AuditLog.id)
                .where(
                    AuditLog.owner == ctx["owner"],
                    AuditLog.repo == ctx["repo"],
                    AuditLog.target_number == issue_number,
                    func.lower(AuditLog.target_login) == login.lower(),
                    AuditLog.action == "contributor.mentor_assigned",
                )
                .limit(1)
            )
            return result.scalar() is not None
        except Exception as exc:
            log.warning(
                "Could not check mentor-assignment history for @%s on #%s: %s",
                login,
                issue_number,
                exc,
            )
            return False

    async def _has_no_prior_issues(
        self, ctx: dict, login: str, issue_number: int
    ) -> bool:
        """True when the issue being handled is the only one this login has opened."""
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        try:
            created = await self._gh.get(
                f"/repos/{owner}/{repo}/issues",
                inst,
                params={
                    "creator": login,
                    "state": "all",
                    "per_page": 5,
                    "sort": "created",
                    "direction": "asc",
                },
            )
        except Exception as exc:
            # If contributor history cannot be verified, do not claim that this
            # is a first-time contributor.
            log.warning("Could not read issue history for @%s: %s", login, exc)
            return False

        others = [
            item
            for item in (created or [])
            if item.get("number") != issue_number
        ]
        return not others

    # ── Eligibility ───────────────────────────────────────────

    async def _check_eligibility(self, ctx: dict, login: str) -> tuple[bool, str]:
        cfg = ctx["config"].workflows.onboarding
        if cfg.max_concurrent_assignments is not None:
            owner = ctx["owner"]
            repo = ctx["repo"]
            installation_id = ctx["installation_id"]

            try:
                current = await self._gh.count_assigned_open_issues(
                    owner,
                    repo,
                    login,
                    installation_id,
                )
            except Exception as exc:
                log.error(
                    "Could not check concurrent assignments for @%s in %s/%s: %s",
                    login,
                    owner,
                    repo,
                    exc,
                )
                return (
                    False,
                    (
                        f"⚠️ @{login} We couldn't verify your current issue "
                        "assignments. Please try again later."
                    ),
                )

            if current >= cfg.max_concurrent_assignments:
                return (
                    False,
                    (
                        f"⚠️ @{login} You already have {current} open issue(s) "
                        f"assigned in this repository. Please finish one before "
                        "taking another issue."
                    ),
                )

        # Account-quality checks fail open: a GitHub hiccup should not stop a
        # legitimate contributor from picking up an issue.
        try:
            user = await self._gh.get_user(login, ctx["installation_id"])
            created = datetime.fromisoformat(user["created_at"])
            age_days = (datetime.now(UTC) - created).days

            if age_days < cfg.minimum_account_age_days:
                return False, (
                    f"⚠️ @{login} Your account must be at least "
                    f"**{cfg.minimum_account_age_days} days old** to self-assign "
                    f"(current: {age_days} days)."
                )
            if (user.get("public_repos") or 0) < cfg.minimum_public_contributions:
                return False, (
                    f"⚠️ @{login} Your account needs at least "
                    f"**{cfg.minimum_public_contributions} public repos** to qualify."
                )
        except Exception as exc:
            log.warning("Account checks skipped for @%s: %s", login, exc)

        # The CLA gate fails closed — "required" has to mean required.
        if cfg.require_signed_cla and not await self._has_signed_cla(ctx, login):
            return False, self._cla_notice(login, cfg)

        return True, ""

    async def _has_signed_cla(self, ctx: dict, login: str) -> bool:
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        path = ctx["config"].workflows.onboarding.cla_signatures_file

        try:
            raw_b64 = await self._gh.get_file_content(owner, repo, path, inst)
        except Exception as exc:
            log.error("CLA signature file %s unreadable: %s", path, exc)
            return False

        if not raw_b64:
            log.warning(
                "require_signed_cla is on but %s is missing in %s/%s", path, owner, repo
            )
            return False

        try:
            document = json.loads(base64.b64decode(raw_b64).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            log.error("CLA signature file %s is not valid JSON: %s", path, exc)
            return False

        return login.lower() in self._signatory_logins(document)

    @staticmethod
    def _signatory_logins(document: object) -> set[str]:
        """
        Extract signatory logins from the common CLA-file shapes.

        Supports cla-assistant's `{"signedContributors": [{"name": "..."}]}`, a
        bare list of logins, and a list of `{"login": "..."}` objects.
        """
        if isinstance(document, dict):
            entries = document.get("signedContributors") or document.get("signatures")
        else:
            entries = document

        if not isinstance(entries, list):
            return set()

        logins: set[str] = set()
        for entry in entries:
            if isinstance(entry, str):
                logins.add(entry.lower())
            elif isinstance(entry, dict):
                name = entry.get("name") or entry.get("login") or entry.get("username")
                if isinstance(name, str):
                    logins.add(name.lower())
        return logins

    @staticmethod
    def _cla_notice(login: str, cfg) -> str:
        link = (
            f"\n\nSign it here: {cfg.cla_document_url}" if cfg.cla_document_url else ""
        )
        return (
            f"⚠️ @{login} This repository requires a signed Contributor License "
            f"Agreement before you can be assigned an issue.{link}\n\n"
            f"Once your signature appears in `{cfg.cla_signatures_file}`, comment "
            f"`/assign` again."
        )

    # ── Mentors ───────────────────────────────────────────────

    async def _assign_mentor(
        self, ctx: dict, issue_number: int, contributor: str
    ) -> None:
        org = ctx["owner"]
        team_slug = ctx["config"].mentor_team
        inst = ctx["installation_id"]
        db = ctx["db"]

        members = await self._gh.list_team_members(org, team_slug, inst)
        if not members:
            return

        strategy = ctx["config"].workflows.onboarding.mentor_assignment_strategy
        effective_strategy = "least-assigned"

        if strategy != "round-robin":
            log.info(
                "Mentor strategy %r is not implemented; using %s",
                strategy,
                effective_strategy,
            )

        async with _mentor_assign_locks.get(
            (ctx["owner"].lower(), ctx["repo"].lower())
        ).acquire():
            counts = await self._mentor_assignment_counts(
                db, ctx["owner"], ctx["repo"]
            )
            mentor = self._select_mentor(members, counts)
            if not mentor:
                return

            await self._gh.add_assignees(
                ctx["owner"], ctx["repo"], issue_number, [mentor], inst
            )
            await self._gh.post_comment(
                ctx["owner"],
                ctx["repo"],
                issue_number,
                f"👋 @{mentor} has been assigned as mentor to support @{contributor}.",
                inst,
            )
            await audit.record(
                db,
                action="contributor.mentor_assigned",
                owner=ctx["owner"],
                repo=ctx["repo"],
                target_number=issue_number,
                target_login=contributor,
                reason=f"Mentor @{mentor} assigned via {effective_strategy}",
                metadata={"mentor": mentor},
            )
            await db.commit()

    @staticmethod
    async def _mentor_assignment_counts(db, owner: str, repo: str) -> dict[str, int]:
        """How many contributors each mentor has been assigned in this repo."""
        result = await db.execute(
            select(AuditLog.metadata_json).where(
                AuditLog.action == "contributor.mentor_assigned",
                AuditLog.owner == owner,
                AuditLog.repo == repo,
            )
        )

        counts: dict[str, int] = {}
        for metadata in result.scalars():
            mentor = (metadata or {}).get("mentor")
            if mentor:
                key = mentor.lower()
                counts[key] = counts.get(key, 0) + 1
        return counts

    @staticmethod
    def _select_mentor(members: list[dict], counts: dict[str, int]) -> str | None:
        """
        Pick the team member with the fewest mentor assignments so far.

        Ties go to the alphabetically first login, so consecutive new
        contributors rotate through the team in a stable order.
        """
        logins = [m["login"] for m in members if m.get("login")]
        if not logins:
            return None
        return min(logins, key=lambda login: (counts.get(login.lower(), 0), login.lower()))

    @staticmethod
    def _build_welcome(login: str, cfg, brand_name: str = "Hiero") -> str:
        checklist = ""
        if cfg.onboarding_checklist:
            items = "\n".join(f"- [ ] {item}" for item in cfg.onboarding_checklist)
            checklist = f"\n\n**Getting Started Checklist:**\n{items}"

        custom = f"\n\n{cfg.welcome_message}" if cfg.welcome_message else ""

        return f"""## 👋 Welcome to {brand_name}, @{login}!

Thanks for your first contribution — we're thrilled to have you here.{custom}{checklist}

**Quick tips:**
- 📖 Read [CONTRIBUTING.md](CONTRIBUTING.md) before you start
- 💬 Use `/assign` on any open issue to pick it up
- ❓ Use `/help` to see all available bot commands
- 🙋 Ask questions freely — no question is too basic!

We look forward to working with you! 🚀"""
