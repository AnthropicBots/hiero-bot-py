# app/workflows/conflict_label.py

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from app.github.client import GitHubClient
from app.utils.logger import get_logger

log = get_logger("workflow.conflict_label")

ACTIONABLE_PR_ACTIONS = frozenset({"opened", "synchronize", "reopened", "ready_for_review"})
DEFAULT_RETRY_DELAYS: tuple[float, ...] = (1.5, 3.0)


def _is_ineligible(pr: dict[str, Any]) -> bool:
    """Return True when a PR is draft or closed and must not have labels mutated."""
    return bool(pr.get("draft")) or str(pr.get("state") or "").strip().lower() == "closed"


def _classify_conflict(pr: dict[str, Any]) -> bool | None:
    """Return True if PR has merge conflicts, False if clean, or None if unresolved."""
    mergeable = pr.get("mergeable")
    if not isinstance(mergeable, bool):
        return None
    return not mergeable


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
        if not pr or not pr.get("number") or _is_ineligible(pr):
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
            pr_number = pr.get("number")
            if not pr_number or _is_ineligible(pr):
                continue
            try:
                await self._sync_conflict_label(ctx, pr)
            except Exception:
                log.exception(
                    "Failed evaluating conflict label for %s/%s#%s (base=%s)",
                    owner,
                    repo,
                    pr_number,
                    base_branch,
                )

    async def _resolve_pr_state(
        self, ctx: dict[str, Any], pr: dict[str, Any]
    ) -> tuple[dict[str, Any], bool | None]:
        if _is_ineligible(pr):
            return pr, None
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
            if _is_ineligible(current):
                return current, None
            has_conflict = _classify_conflict(current)
            if has_conflict is not None:
                return current, has_conflict

        return current, None

    async def _sync_conflict_label(self, ctx: dict[str, Any], pr: dict[str, Any]) -> None:
        if _is_ineligible(pr):
            return
        current, has_conflict = await self._resolve_pr_state(ctx, pr)
        pr_number = int(current.get("number") or pr["number"])
        if _is_ineligible(current):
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
