# app/workflows/conflict_label.py

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from app.github.client import GitHubClient
from app.utils.logger import get_logger

log = get_logger("workflow.conflict_label")

ACTIONABLE_PR_ACTIONS = frozenset({"opened", "synchronize", "reopened", "ready_for_review"})
RESOLVED_MERGEABLE_STATES = frozenset({"clean", "unstable", "blocked", "behind", "has_hooks"})
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (1.5, 3.0)


def _classify_conflict(pr: dict[str, Any]) -> bool | None:
    """Return True if PR has merge conflicts, False if clean, or None if unknown."""
    state = str(pr.get("mergeable_state") or "").strip().lower()
    mergeable = pr.get("mergeable")
    if state == "dirty" or mergeable is False:
        return True
    if mergeable is True or state in RESOLVED_MERGEABLE_STATES:
        return False
    return None


def _is_enabled(ctx: dict[str, Any]) -> bool:
    pr_cfg = ctx["config"].workflows.pull_request
    return bool(pr_cfg.enabled and pr_cfg.conflict_label.enabled)


class ConflictLabelWorkflow:
    """Apply or remove the configured conflict label based on PR mergeability."""

    def __init__(
        self,
        gh: GitHubClient,
        retry_delays: Sequence[float] = DEFAULT_RETRY_DELAYS,
    ) -> None:
        self._gh = gh
        self._retry_delays = tuple(retry_delays)

    async def handle_pr_event(
        self, ctx: dict[str, Any], payload: dict[str, Any], action: str = "opened"
    ) -> None:
        if not _is_enabled(ctx) or action not in ACTIONABLE_PR_ACTIONS:
            return
        pr = payload.get("pull_request") or {}
        if not pr or pr.get("draft") or not pr.get("number"):
            return
        await self._sync_conflict_label(ctx, pr)

    async def handle_push(self, ctx: dict[str, Any], payload: dict[str, Any]) -> None:
        if not _is_enabled(ctx) or payload.get("deleted"):
            return
        ref = str(payload.get("ref") or "")
        if not ref.startswith("refs/heads/"):
            return
        base_branch = ref.removeprefix("refs/heads/")
        if not base_branch:
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        open_prs = await self._gh.list_open_pull_requests(owner, repo, inst, base=base_branch)
        for pr in open_prs:
            if not pr.get("draft") and pr.get("number"):
                await self._sync_conflict_label(ctx, pr)

    async def _resolve_pr_state(
        self, ctx: dict[str, Any], pr: dict[str, Any]
    ) -> tuple[dict[str, Any], bool | None]:
        has_conflict = _classify_conflict(pr)
        if has_conflict is not None:
            return pr, has_conflict

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        pr_number = int(pr["number"])
        current = pr
        for delay in self._retry_delays:
            if delay > 0:
                await asyncio.sleep(delay)
            refreshed = await self._gh.get_pull_request(owner, repo, pr_number, inst)
            if not refreshed:
                continue
            current = refreshed
            if current.get("draft") or str(current.get("state") or "").lower() == "closed":
                return current, None
            has_conflict = _classify_conflict(current)
            if has_conflict is not None:
                return current, has_conflict

        return current, None

    async def _sync_conflict_label(self, ctx: dict[str, Any], pr: dict[str, Any]) -> None:
        current, has_conflict = await self._resolve_pr_state(ctx, pr)
        pr_number = int(current.get("number") or pr["number"])
        if current.get("draft"):
            return
        if has_conflict is None:
            log.debug(
                "Mergeable state unavailable for %s/%s#%d after retries; skipping conflict label",
                ctx["owner"],
                ctx["repo"],
                pr_number,
            )
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        label = ctx["config"].labels.conflict
        raw_labels = current.get("labels")
        present = (
            {
                str(item.get("name", "")).casefold()
                for item in raw_labels
                if isinstance(item, dict)
            }
            if isinstance(raw_labels, list)
            else None
        )

        if has_conflict:
            if present is None or label.casefold() not in present:
                # Never auto-create missing repo labels (#242 / #233 safeguard).
                await self._gh.add_label(
                    owner, repo, pr_number, label, inst, create_if_missing=False
                )
        else:
            if present is None or label.casefold() in present:
                await self._gh.remove_label(owner, repo, pr_number, label, inst)
