# app/workflows/pullrequest.py

from __future__ import annotations

import asyncio
import re

import httpx
from sqlalchemy import select

from app.ai.reviewer import AIReviewer
from app.billing.gating import can_use
from app.db.models import ReviewerRecommendation
from app.github.client import GitHubClient
from app.messaging.renderer import (
    MAX_PLACEHOLDER_LENGTH,
    append_marker,
    render,
    truncate_text,
)
from app.utils import audit
from app.utils.logger import get_logger
from app.utils.pr_checks import commits_have_signoff, has_linked_issue, is_test_file
from app.utils.safe_regex import bounded_match
from app.workflows.issuemanagement import _is_own_comment

log = get_logger("workflow.pullrequest")

# Reviewer recommendation budget. A PR spreading across more than a handful of
# directories has no sharp ownership signal, so querying more of them buys
# noise rather than accuracy — and every extra directory is another API call.
MAX_PATHS_QUERIED = 5
COMMITS_PER_PATH = 30
MAX_RECOMMENDATIONS = 2

QUALITY_MARKER = "<!-- hiero-bot:quality-report -->"


def _find_quality_report(comments: list[dict]) -> dict | None:
    """Prefer a terminal marker from this app, then its pre-template heading."""
    legacy = None
    for comment in comments:
        if not _is_own_comment(comment):
            continue
        body = (comment.get("body") or "").rstrip()
        if body == QUALITY_MARKER or body.endswith("\n" + QUALITY_MARKER):
            return comment
        if legacy is None and body.startswith("## 🔍 Quality Gate Report"):
            legacy = comment
    return legacy


class QualityCheck:
    def __init__(self, name: str, passed: bool, detail: str) -> None:
        self.name = name
        self.passed = passed
        self.detail = detail


class PullRequestWorkflow:
    def __init__(self, gh: GitHubClient) -> None:
        self._gh = gh
        self._ai = AIReviewer()

    async def handle_pr_opened(self, ctx: dict, payload: dict, action: str = "opened") -> None:
        cfg = ctx["config"].workflows.pull_request
        if not cfg.enabled:
            return

        pr = payload.get("pull_request", {})
        if not pr:
            return

        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        db = ctx["db"]
        pr_number = pr["number"]
        author = (pr.get("user") or {}).get("login") or ""
        if not author:
            return

        checks = await self._run_quality_checks(ctx, pr)
        all_passed = all(c.passed for c in checks)

        # Post or update quality report
        if checks:
            report = append_marker(self._build_report(checks, ctx["config"].messages), QUALITY_MARKER)
            comments = await self._gh.list_issue_comments(
                owner, repo, pr_number, inst
            )

            existing_comment = _find_quality_report(comments)

            updated = False
            if existing_comment:
                try:
                    await self._gh.update_comment(
                        owner,
                        repo,
                        existing_comment["id"],
                        report,
                        inst,
                    )
                    updated = True
                except httpx.HTTPStatusError as exc:
                    # Deleted or otherwise uneditable: post a fresh report instead.
                    log.warning(
                        "Could not edit quality report on PR #%d (%s); posting a new one",
                        pr_number,
                        exc.response.status_code,
                    )
            if not updated:
                await self._gh.post_comment(
                    owner,
                    repo,
                    pr_number,
                    report,
                    inst,
                )

        # No gates enabled -> nothing was evaluated, so don't claim "passed":
        # skip the label and the audit row entirely (issue #123).
        if checks:
            applied = False
            if cfg.auto_label:
                labels = ctx["config"].labels
                label = labels.quality_passed if all_passed else labels.quality_failed
                stale_label = labels.quality_failed if all_passed else labels.quality_passed
                applied = await self._gh.add_label(
                    owner, repo, pr_number, label, inst, create_if_missing=False,
                )
                if applied and stale_label.casefold() != label.casefold():
                    await self._gh.remove_label(owner, repo, pr_number, stale_label, inst)

            await audit.record(
                db,
                action="pr.labeled" if applied else "pr.quality_evaluated",
                owner=owner,
                repo=repo,
                target_number=pr_number,
                target_login=author,
                reason="Quality gates evaluated",
                metadata={
                    "passed": all_passed,
                    "failed_checks": [c.name for c in checks if not c.passed],
                },
            )

        # AI review (Premium only)
        if (
            action in ("opened", "reopened")
            and cfg.ai_review.enabled
            and can_use("pull_request", "ai_review", ctx.get("account"))
        ):
            try:
                await self._run_ai_review(ctx, pr)
            finally:
                # PullRequestWorkflow owns its AIReviewer, so always release
                # provider connections after the review attempt completes.
                await self._ai.close()

        # Reviewer recommendation (Premium only)
        if (
            action in ("opened", "reopened")
            and cfg.reviewer_recommendation
            and can_use("pull_request", "reviewer_recommendation", ctx.get("account"))
        ):
            await self._recommend_reviewers(ctx, pr)

        await db.commit()

    # ── Quality gates ─────────────────────────────────────────

    async def _run_quality_checks(self, ctx: dict, pr: dict) -> list[QualityCheck]:
        messages = ctx["config"].messages
        gates = ctx["config"].workflows.pull_request.quality_gates
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        pr_number = pr["number"]
        checks: list[QualityCheck] = []
        _cached_files: list[dict] | None = None

        async def get_files() -> list[dict]:
            nonlocal _cached_files
            if _cached_files is None:
                _cached_files = await self._gh.list_pr_files(owner, repo, pr_number, inst)
            return _cached_files

        _cached_commits: list[dict] | None = None

        async def get_commits() -> list[dict]:
            nonlocal _cached_commits
            if _cached_commits is None:
                try:
                    _cached_commits = await self._gh.list_pr_commits(
                        owner, repo, pr_number, inst
                    )
                except Exception:
                    _cached_commits = []
            return _cached_commits

        # Linked issue
        if gates.require_linked_issue:
            body = pr.get("body") or ""
            linked = has_linked_issue(body)
            checks.append(
                QualityCheck(
                    "Linked Issue",
                    linked,
                    (
                        "PR description references a closing issue ✅"
                        if linked
                        else render("quality_linked_issue_failed", overrides=messages)
                    ),
                )
            )

        # Tests
        if gates.require_tests:
            files = await get_files()
            has_tests = any(is_test_file(f["filename"], gates.test_file_patterns) for f in files)
            checks.append(
                QualityCheck(
                    "Tests",
                    has_tests,
                    (
                        "Changes include test coverage ✅"
                        if has_tests
                        else render("quality_tests_failed", overrides=messages)
                    ),
                )
            )

        # DCO
        if gates.require_dco:
            sha = pr.get("head", {}).get("sha", "")
            passed = await self._check_dco(ctx, pr, sha, await get_commits())
            checks.append(
                QualityCheck(
                    "DCO Sign-off",
                    passed,
                    (
                        "All commits are signed-off ✅"
                        if passed
                        else render("quality_dco_failed", overrides=messages)
                    ),
                )
            )

        # GPG
        if gates.require_gpg_signature:
            commits = await get_commits()
            signed = bool(commits) and all(
                (c.get("commit") or {}).get("verification", {}).get("verified")
                for c in commits
            )
            checks.append(
                QualityCheck(
                    "GPG Signature",
                    signed,
                    (
                        "All commits are GPG signed ✅"
                        if signed
                        else render("quality_gpg_failed", overrides=messages)
                    ),
                )
            )

        # Max files
        if gates.max_files_changed:
            n = pr.get("changed_files", 0)
            ok = n <= gates.max_files_changed
            checks.append(
                QualityCheck(
                    "PR Size",
                    ok,
                    (
                        f"PR size is fine ({n} files) ✅"
                        if ok
                        else render(
                            "quality_max_files_failed", overrides=messages,
                            changed_files=n, max_files_changed=gates.max_files_changed,
                        )
                    ),
                )
            )

        # Branch pattern
        if gates.allowed_branch_pattern:
            branch = pr.get("head", {}).get("ref", "")
            ok = bounded_match(gates.allowed_branch_pattern, branch)
            checks.append(
                QualityCheck(
                    "Branch Name",
                    ok,
                    (
                        f"Branch `{branch}` matches required pattern ✅"
                        if ok
                        else render(
                            "quality_branch_failed", overrides=messages,
                            branch=branch, allowed_branch_pattern=gates.allowed_branch_pattern,
                        )
                    ),
                )
            )

        # Changelog
        if gates.require_changelog_entry:
            files = await get_files()
            has_cl = any(
                re.search(
                    r"(?:^|/)(?:CHANGELOG|CHANGES|HISTORY)(?:\.(?:md|rst|txt))?$"
                    r"|(?:^|/)(?:CHANGELOG|CHANGES|HISTORY)/.+$",
                    f["filename"],
                    re.IGNORECASE,
                )
                for f in files
            )
            checks.append(
                QualityCheck(
                    "Changelog",
                    has_cl,
                    (
                        "CHANGELOG entry included ✅"
                        if has_cl
                        else render("quality_changelog_failed", overrides=messages)
                    ),
                )
            )

        return checks

    async def _check_dco(
        self, ctx: dict, pr: dict, sha: str, commits: list[dict]
    ) -> bool:
        """DCO passes if every non-merge commit carries a Signed-off-by trailer,
        or (fallback) a DCO commit status reports success."""
        if commits_have_signoff(commits):
            return True
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        return await self._check_status(owner, repo, sha, "DCO", inst)

    async def _check_status(
        self, owner: str, repo: str, sha: str, context: str, inst: int
    ) -> bool:
        try:
            data = await self._gh.get_combined_status(owner, repo, sha, inst)
            statuses = data.get("statuses", [])
            match = next((s for s in statuses if context in s.get("context", "")), None)
            return match is not None and match["state"] == "success"
        except Exception:
            return True  # Fail open

    @staticmethod
    def _build_report(checks: list[QualityCheck], overrides=None) -> str:
        all_passed = all(c.passed for c in checks)
        header = "| Status | Check | Details |\n|--------|-------|---------|"
        prefixes = [f"\n| {'✅' if c.passed else '❌'} | **{c.name}** | " for c in checks]
        # Reserve all row headings and delimiters. Keep short details intact
        # and share the remaining space between oversized overrides.
        remaining = MAX_PLACEHOLDER_LENGTH - len(header) - sum(len(p) + 2 for p in prefixes)
        details = [c.detail for c in checks]
        for i, index in enumerate(sorted(range(len(details)), key=lambda j: len(details[j]))):
            details[index] = truncate_text(details[index], remaining // (len(details) - i))
            remaining -= len(details[index])
        rows = "".join(f"{prefix}{detail} |" for prefix, detail in zip(prefixes, details))
        return render(
            "quality_report", overrides=overrides, checks_table=header + rows,
            all_passed=all_passed, passed_count=sum(c.passed for c in checks),
            total_count=len(checks),
        )

    # ── AI Review & Recommendation ───────────────────────────────────────────── 

    async def _run_ai_review(self, ctx: dict, pr: dict) -> None:
        import base64

        cfg = ctx["config"].workflows.pull_request.ai_review
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        pr_number = pr["number"]
        sha = pr.get("head", {}).get("sha", "")

        files = await self._gh.list_pr_files(owner, repo, pr_number, inst)
        diffs = [
            {"path": f["filename"], "diff": f.get("patch", "")}
            for f in files
            if f.get("patch")
        ][:15]

        file_contents = []
        for f in files[:8]:
            if f.get("status") == "removed":
                continue
            try:
                raw = await self._gh.get_file_content(
                    owner, repo, f["filename"], inst, ref=sha
                )
                if raw:
                    decoded = base64.b64decode(raw).decode("utf-8", errors="replace")
                    if len(decoded) <= 15000:
                        file_contents.append(
                            {"path": f["filename"], "content": decoded}
                        )
            except Exception:
                log.exception(
                    "Failed to fetch file content for %s/%s: %s",
                    owner,
                    repo,
                    f["filename"],
                )
                continue

        result = await self._ai.review(
            cfg, pr.get("title", ""), pr.get("body") or "", diffs, file_contents
        )

        if result.get("failed"):
            # A review that never happened must not surface as an invented
            # score. Post a plain notice and audit it as a failure instead of
            # `pr.reviewed`, so dashboards don't count it (issue #124).
            body = render(
                "ai_review_failed", overrides=ctx["config"].messages, summary=result["summary"],
            )
            try:
                await self._gh.post_comment(
                    owner,
                    repo,
                    pr_number,
                    body,
                    inst,
                )
            except Exception:
                log.exception("Failed to post AI review failure notice")
            await audit.record(
                ctx["db"],
                action="pr.review_failed",
                owner=owner,
                repo=repo,
                target_number=pr_number,
                target_login=(pr.get("user") or {}).get("login") or "",
                reason="AI review failed",
                metadata={"summary": result["summary"][:200]},
            )
            return

        emoji = (
            "🟢" if result["score"] >= 80 else "🟡" if result["score"] >= 60 else "🔴"
        )
        body = render(
            "ai_review_result", overrides=ctx["config"].messages, emoji=emoji,
            score=result["score"], verdict=result["verdict"], summary=result["summary"],
        )
        await self._gh.post_comment(
            owner,
            repo,
            pr_number,
            body,
            inst,
        )

        # One bad inline comment (GitHub answers 422 when the line is not part
        # of the diff) must not abort the remaining comments or skip the audit
        # record, so each post is guarded and the audit lives in a finally
        # (issue #124).
        try:
            for comment in result.get("comments", [])[: cfg.max_comments]:
                try:
                    await self._gh.create_pr_review_comment(
                        owner,
                        repo,
                        pr_number,
                        f"{_sev_emoji(comment['severity'])} {comment['body']}",
                        comment["path"],
                        comment["line"],
                        sha,
                        inst,
                    )
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code if exc.response else exc
                    log.warning(
                        "Skipping inline comment on %s:%s after GitHub error %s",
                        comment["path"],
                        comment["line"],
                        status,
                    )
                except Exception:
                    log.exception(
                        "Skipping inline comment on %s:%s",
                        comment["path"],
                        comment["line"],
                    )
        finally:
            await audit.record(
                ctx["db"],
                action="pr.reviewed",
                owner=owner,
                repo=repo,
                target_number=pr_number,
                target_login=(pr.get("user") or {}).get("login") or "",
                reason=f"AI review score={result['score']}",
                metadata={"score": result["score"], "verdict": result["verdict"]},
            )

    # ── Reviewer recommendation ───────────────────────────────

    async def _recommend_reviewers(self, ctx: dict, pr: dict) -> None:
        """
        Suggest reviewers from the commit history of the directories this PR touches.

        The previous implementation listed the 50 most recent closed PRs and
        then fetched the file list of every one of them — up to 51 API calls per
        opened PR, serially, and it only ever saw whoever *authored* those PRs
        rather than who reviewed them. This asks GitHub for the commit history of
        each touched directory instead: a handful of concurrent requests, and the
        answer is real file history rather than a proxy for it.
        """
        owner, repo, inst = ctx["owner"], ctx["repo"], ctx["installation_id"]
        pr_number = pr["number"]
        author = (pr.get("user") or {}).get("login") or ""
        if not author:
            return

        try:
            files = await self._gh.list_pr_files(owner, repo, pr_number, inst)
            directories = _touched_directories(files)
            if not directories:
                return

            histories = await asyncio.gather(
                *(
                    self._gh.list_commits(
                        owner, repo, inst, path=directory, per_page=COMMITS_PER_PATH
                    )
                    for directory in directories
                ),
                return_exceptions=True,
            )

            scores = _score_candidates(histories, exclude=author)
            if not scores:
                return

            top = sorted(scores.items(), key=lambda item: item[1], reverse=True)[
                :MAX_RECOMMENDATIONS
            ]
            best = top[0][1]

            for login, hits in top:
                reason = (
                    f"{hits} recent commit(s) in "
                    f"{', '.join(sorted(directories))}"
                )
                score = round(hits / best, 3)

                existing = await ctx["db"].scalar(
                    select(ReviewerRecommendation).where(
                        ReviewerRecommendation.owner == owner,
                        ReviewerRecommendation.repo == repo,
                        ReviewerRecommendation.pr_number == pr_number,
                        ReviewerRecommendation.recommended_reviewer == login,
                    )
                )

                if existing is None:
                    ctx["db"].add(
                        ReviewerRecommendation(
                            owner=owner,
                            repo=repo,
                            pr_number=pr_number,
                            recommended_reviewer=login,
                            reason=reason,
                            score=score,
                            was_assigned=False,
                        )
                    )
                else:
                    existing.reason = reason
                    existing.score = score

            names = ", ".join(f"@{login}" for login, _ in top)
            await self._gh.post_comment(
                owner,
                repo,
                pr_number,
                render(
                    "reviewer_recommended", overrides=ctx["config"].messages,
                    pr_number=pr_number, reviewers=names,
                ),
                inst,
            )

            await audit.record(
                ctx["db"],
                action="pr.reviewer_recommended",
                owner=owner,
                repo=repo,
                target_number=pr_number,
                reason="Reviewer recommendation based on directory commit history",
                metadata={
                    "recommendations": [login for login, _ in top],
                    "directories": sorted(directories),
                    "api_calls": len(directories) + 1,
                },
            )
        except Exception as exc:
            log.warning("Reviewer recommendation failed: %s", exc)


def _touched_directories(files: list[dict]) -> list[str]:
    """
    The directories this PR changes, most-touched first, capped.

    Files at the repository root collapse to "", which GitHub rejects as a path
    filter, so they are dropped — a root-only PR has no meaningful ownership
    signal to extract anyway.
    """
    counts: dict[str, int] = {}
    for f in files:
        filename = f.get("filename") or ""
        if "/" not in filename:
            continue
        directory = filename.rsplit("/", 1)[0]
        counts[directory] = counts.get(directory, 0) + 1

    ranked = sorted(
        counts.items(),
        key=lambda item: (-item[1], item[0]),
    )
    return [directory for directory, _ in ranked[:MAX_PATHS_QUERIED]]


def _score_candidates(histories: list, exclude: str) -> dict[str, int]:
    """Count unique commits per author across the fetched histories, skipping bots."""
    scores: dict[str, int] = {}
    seen_shas: set[str] = set()

    for history in histories:
        if isinstance(history, BaseException):
            log.debug("Commit history lookup failed: %s", history)
            continue

        for commit in history or []:
            sha = commit.get("sha")
            if sha:
                if sha in seen_shas:
                    continue
                seen_shas.add(sha)

            login = ((commit.get("author") or {}).get("login") or "").strip()
            if not login or login.lower() == (exclude or "").lower():
                continue
            if login.lower().endswith("[bot]"):
                continue
            scores[login] = scores.get(login, 0) + 1

    return scores


def _sev_emoji(sev: str) -> str:
    return {"error": "🔴", "warning": "🟡", "info": "ℹ️"}.get(sev, "ℹ️")
