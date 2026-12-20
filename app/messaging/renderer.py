# app/messaging/renderer.py

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jinja2 import StrictUndefined, nodes
from jinja2.sandbox import SandboxedEnvironment, SecurityError

from app.utils.logger import get_logger

log = get_logger("messaging.renderer")


@dataclass(frozen=True)
class MessageSpec:
    """Default template and allowed placeholder contract for one bot message."""

    default: str
    placeholders: frozenset[str]

_MAX_TEMPLATE_LENGTH = 16_384
MAX_PLACEHOLDER_LENGTH = 16_384
_MAX_RENDERED_LENGTH = 65_536

MESSAGE_SPECS: dict[str, MessageSpec] = {
    "welcome": MessageSpec(
        default=(
            "## 👋 Welcome to {{ project_name }}, @{{ login }}!\n\n"
            "Thanks for your first contribution — we're thrilled to have you here."
            "{% if welcome_message is defined and welcome_message %}\n\n"
            "{{ welcome_message }}"
            "{% endif %}"
            "{% if checklist %}\n\n"
            "**Getting Started Checklist:**\n{{ checklist }}"
            "{% endif %}\n\n"
            "**Quick tips:**\n"
            "- 📖 Read [CONTRIBUTING.md](CONTRIBUTING.md) before you start\n"
            "- 💬 Use `/assign` on any open issue to pick it up\n"
            "- ❓ Use `/help` to see all available bot commands\n"
            "- 🙋 Ask questions freely — no question is too basic!\n\n"
            "We look forward to working with you! 🚀"
        ),
        placeholders=frozenset(
            {"login", "project_name", "welcome_message", "checklist"}
        ),
    ),
    "assign_confirmed": MessageSpec(
        default="Assigned #{{ issue_number }} to @{{ login }}.",
        placeholders=frozenset({"login", "issue_number"}),
    ),
    "assign_denied": MessageSpec(
        default="Could not assign #{{ issue_number }} to @{{ login }}: {{ reason }}",
        placeholders=frozenset({"login", "issue_number", "reason"}),
    ),
    "unassigned": MessageSpec(
        default="Removed @{{ login }} from #{{ issue_number }}.",
        placeholders=frozenset({"login", "issue_number"}),
    ),
    "quality_report": MessageSpec(
        default=(
            "## 🔍 Quality Gate Report\n\n"
            "{% if all_passed %}"
            "✅ All quality gates passed!"
            "{% else %}"
            "❌ Some gates need attention."
            "{% endif %}\n\n"
            "{{ checks_table }}"
            "{% if not all_passed %}\n\n"
            "> Please address failing checks before requesting a review."
            "{% endif %}"
        ),
        placeholders=frozenset(
            {"checks_table", "all_passed", "passed_count", "total_count"}
        ),
    ),
    "quality_linked_issue_failed": MessageSpec(
        default="Add `Closes #N` to your PR description ❌",
        placeholders=frozenset(),
    ),
    "quality_tests_failed": MessageSpec(
        default="Please add or update tests for your changes ❌",
        placeholders=frozenset(),
    ),
    "quality_dco_failed": MessageSpec(
        default="Sign your commits with `git commit -s` — see [DCO](https://developercertificate.org/) ❌",
        placeholders=frozenset(),
    ),
    "quality_gpg_failed": MessageSpec(
        default="Commits must be GPG signed — see [GitHub Docs](https://docs.github.com/en/authentication/managing-commit-signature-verification) ❌",
        placeholders=frozenset(),
    ),
    "quality_max_files_failed": MessageSpec(
        default="PR too large ({{ changed_files }} files > {{ max_files_changed }}). Please split ❌",
        placeholders=frozenset({"changed_files", "max_files_changed"}),
    ),
    "quality_branch_failed": MessageSpec(
        default="Branch `{{ branch }}` must match `{{ allowed_branch_pattern }}` ❌",
        placeholders=frozenset({"branch", "allowed_branch_pattern"}),
    ),
    "quality_changelog_failed": MessageSpec(
        default="Please add a CHANGELOG entry ❌",
        placeholders=frozenset(),
    ),
    "health_cleared": MessageSpec(
        default=(
            "## 💚 PR Health Score: {{ score }}/100\n\n"
            "This PR has reached or exceeded the **{{ comment_threshold }}/100** "
            "comment threshold. Thanks for the improvements!"
        ),
        placeholders=frozenset({"score", "comment_threshold", "healthy"}),
    ),
    "health_no_signals": MessageSpec(
        default="## PR Health Score: N/A\n\nNo health signals apply to this PR.",
        placeholders=frozenset(),
    ),
    "reviewer_recommended": MessageSpec(
        default="Suggested reviewers for PR #{{ pr_number }}: {{ reviewers }}",
        placeholders=frozenset({"pr_number", "reviewers"}),
    ),
    "pr_health": MessageSpec(
        default=(
            "## {% if emoji is defined %}{{ emoji }} {% endif %}PR Health Score: {{ score }}/100\n\n"
            "{% if comment_threshold is defined %}"
            "This PR's health score is below the **{{ comment_threshold }}/100** comment threshold.\n\n"
            "{% endif %}{{ signals_table }}\n\n"
            "Improving these signals will help reviewers engage faster and raise your score. 💪"
        ),
        placeholders=frozenset(
            {"score", "grade", "signals_table", "healthy", "comment_threshold", "emoji"}
        ),
    ),
    "issue_stale": MessageSpec(
        default=(
            "⚠️ This issue has been marked **stale** due to inactivity.\n\n"
            "If it's still relevant please comment to keep it open. "
            "Remove the `{{ stale_label }}` label to exempt it permanently."
        ),
        placeholders=frozenset({"stale_label"}),
    ),
    "issue_closed_stale": MessageSpec(
        default="Closing this issue after remaining inactive with the `{{ stale_label }}` label.",
        placeholders=frozenset({"author", "stale_label"}),
    ),
    "issue_unassigned_inactive": MessageSpec(
        default=(
            "⏰ {{ assignees }} — auto-unassigned due to inactivity. "
            "Re-assign yourself with `/assign` if you're still working on this!"
        ),
        placeholders=frozenset({"assignees"}),
    ),
    "issue_escalated": MessageSpec(
        default=(
            "🔔 {{ team_mention }} — issue #{{ issue_number }} labeled "
            "`{{ label }}` requires your attention.\n\n"
            "> **{{ title }}**"
        ),
        placeholders=frozenset(
            {"team_mention", "issue_number", "label", "title"}
        ),
    ),
    "milestone": MessageSpec(
        default="@{{ login }} reached {{ count }} {{ kind }} in this repository!",
        placeholders=frozenset({"login", "kind", "count"}),
    ),
    "eligibility_notice": MessageSpec(
        default=(
            "🎉 @{{ login }} — based on your contributions you may now be eligible "
            "for the **{{ role }}** role!\n\n"
            "Ask a maintainer to review your nomination."
            "{% if check_eligibility_available is not defined or check_eligibility_available %}\n\n"
            "Use `/check-eligibility` to see the full breakdown."
            "{% endif %}"
        ),
        placeholders=frozenset(
            {"login", "role", "merged_prs", "reviews", "check_eligibility_available"}
        ),
    ),
    "progression_report": MessageSpec(
        default=(
            "## 📊 Progression Report for @{{ login }}\n\n"
            "**Current repository role:** {{ current_role }}\n\n"
            "**Your stats in this repo:**\n"
            "- 📦 Merged PRs: **{{ merged_prs }}**\n"
            "- 👀 Distinct PRs reviewed: **{{ reviews }}**\n"
            "{% if active_days is defined %}"
            "- 📅 Active days (UTC): **{{ active_days }}**\n"
            "{% endif %}"
            "- 🗓️ Months active: **{{ months_active }}**\n\n"
            "**Role eligibility:**\n\n"
            "{{ details }}"
            "\n\n> 💡 Meeting the requirements makes you eligible for a nomination; "
            "it does not automatically grant repository permissions. Ask an "
            "authorized maintainer to review your nomination."
            "{% if partial %}\n\n"
            "> ℹ️ Your history is large, so only part of it was inspected — "
            "these counts are lower bounds."
            "{% endif %}"
        ),
        placeholders=frozenset(
            {
                "login",
                "current_role",
                "merged_prs",
                "reviews",
                "active_days",
                "months_active",
                "details",
                "partial",
            }
        ),
    ),
    "help_intro": MessageSpec(
        default="## Maintainer Bot Help\n\nAvailable commands:",
        placeholders=frozenset(),
    ),
    "assign_already_assigned": MessageSpec(
        default="@{{ login }} You're already assigned! 🎉",
        placeholders=frozenset({"login"}),
    ),
    "assign_taken": MessageSpec(
        default="@{{ login }} This issue is already assigned to @{{ assignee }}. Try another one!",
        placeholders=frozenset({"login", "assignee"}),
    ),
    "mentor_assigned": MessageSpec(
        default="👋 @{{ mentor }} has been assigned as mentor to support @{{ contributor }}.",
        placeholders=frozenset({"mentor", "contributor"}),
    ),
    "eligibility_unavailable": MessageSpec(
        default=(
            "@{{ login }} — `/check-eligibility` is temporarily unavailable because "
            "I couldn't verify your current repository role. Please try again later."
        ),
        placeholders=frozenset({"login"}),
    ),
    "suggested_issues": MessageSpec(
        default=(
            "🎉 Great work @{{ login }}! Here are some suggested next issues:\n\n"
            "{{ issue_list }}\n\nUse `/assign` to pick one up!"
        ),
        placeholders=frozenset({"login", "issue_list"}),
    ),
    "ai_review_failed": MessageSpec(
        default=(
            "## 🤖 AI Code Review\n\n"
            "{{ summary }}\n\n"
            "---\n_Automated AI review — a human maintainer will also review._"
        ),
        placeholders=frozenset({"summary"}),
    ),
    "ai_review_result": MessageSpec(
        default=(
            "## 🤖 AI Code Review\n\n"
            "{{ emoji }} **Score: {{ score }}/100** | `{{ verdict }}`\n\n"
            "{{ summary }}\n\n"
            "---\n_Automated AI review — a human maintainer will also review._"
        ),
        placeholders=frozenset({"emoji", "score", "verdict", "summary"}),
    ),
    "reviewer_assignment_notice": MessageSpec(
        default="{{ reviewers }} please review this PR 🙏",
        placeholders=frozenset({"reviewers"}),
    ),
    "issue_closed_inactive": MessageSpec(
        default=(
            "🔒 This issue has been **automatically closed** due to "
            "continued inactivity.\n\nFeel free to re-open if still relevant."
        ),
        placeholders=frozenset(),
    ),
    "unassign_confirmed": MessageSpec(
        default="✅ @{{ login }} removed from this issue.",
        placeholders=frozenset({"login"}),
    ),
    "assign_count_unavailable": MessageSpec(
        default=(
            "⚠️ @{{ login }} We couldn't verify your current issue "
            "assignments. Please try again later."
        ),
        placeholders=frozenset({"login"}),
    ),
    "assign_limit_reached": MessageSpec(
        default=(
            "⚠️ @{{ login }} You already have {{ current }} open issue(s) "
            "assigned in this repository. Please finish one before "
            "taking another issue."
        ),
        placeholders=frozenset({"login", "current"}),
    ),
    "assign_account_too_new": MessageSpec(
        default=(
            "⚠️ @{{ login }} Your account must be at least "
            "**{{ minimum_age_days }} days old** to self-assign "
            "(current: {{ age_days }} days)."
        ),
        placeholders=frozenset({"login", "minimum_age_days", "age_days"}),
    ),
    "assign_insufficient_public_repos": MessageSpec(
        default=(
            "⚠️ @{{ login }} Your account needs at least "
            "**{{ minimum_public_repos }} public repos** to qualify."
        ),
        placeholders=frozenset({"login", "minimum_public_repos"}),
    ),
    "assign_cla_required": MessageSpec(
        default=(
            "⚠️ @{{ login }} This repository requires a signed Contributor License "
            "Agreement before you can be assigned an issue."
            "{% if cla_document_url %}\n\nSign it here: {{ cla_document_url }}{% endif %}"
            "\n\nOnce your signature appears in `{{ cla_signatures_file }}`, "
            "comment `/assign` again."
        ),
        placeholders=frozenset(
            {"login", "cla_document_url", "cla_signatures_file"}
        ),
    ),
}

_SANDBOX_ENV = SandboxedEnvironment(
    undefined=StrictUndefined,
    autoescape=False,
)
_SANDBOX_ENV.globals.clear()
_SANDBOX_ENV.filters.clear()
_SANDBOX_ENV.tests = {
    "defined": _SANDBOX_ENV.tests["defined"],
}

_ALLOWED_TEMPLATE_NODES = (
    nodes.Template,
    nodes.Output,
    nodes.TemplateData,
    nodes.Name,
    nodes.Const,
    nodes.If,
    nodes.Not,
    nodes.And,
    nodes.Or,
    nodes.Test,
)


def _render_template(template_text: str, safe_context: dict[str, Any]) -> str:
    if len(template_text) > _MAX_TEMPLATE_LENGTH:
        raise SecurityError("Template exceeds the maximum allowed size")

    parsed = _SANDBOX_ENV.parse(template_text)

    if any(
        not isinstance(node, _ALLOWED_TEMPLATE_NODES)
        for node in parsed.find_all(nodes.Node)
    ):
        raise SecurityError("Template uses a disallowed operation")

    compiled = _SANDBOX_ENV.from_string(template_text)
    chunks = []
    total_length = 0

    for chunk in compiled.generate(**safe_context):
        total_length += len(chunk)
        if total_length > _MAX_RENDERED_LENGTH:
            raise SecurityError(
                "Rendered message exceeds the maximum allowed size"
            )
        chunks.append(chunk)

    return "".join(chunks)


def truncate_text(value: str, limit: int = MAX_PLACEHOLDER_LENGTH) -> str:
    """Shorten display text explicitly at composition sites, before strict validation."""
    if len(value) <= limit:
        return value
    return value[:limit - 1] + "…" if limit > 0 else ""


def default_template(key: str) -> str:
    """Return the brand-neutral default template string for a known message key."""
    return MESSAGE_SPECS[key].default


def allowed_placeholders(key: str) -> frozenset[str]:
    """Return the allowed template variable names for a known message key."""
    return MESSAGE_SPECS[key].placeholders


def _lookup_override(
    overrides: Mapping[str, Any] | object | None, key: str
) -> str | None:
    if overrides is None:
        return None

    raw = overrides.get(key) if isinstance(overrides, Mapping) else getattr(overrides, key, None)
    if raw is None:
        return None
    if type(raw) is not str:
        raise TypeError(f"Message override for {key!r} must be a string")

    return raw


def render(
    key: str,
    *,
    overrides: Mapping[str, Any] | object | None = None,
    **context: Any,
) -> str:
    """Render a message key in SandboxedEnvironment, falling back to default on errors.

    Only variables declared in ``MESSAGE_SPECS[key].placeholders`` are exposed to the
    template. Hidden HTML tracking markers (``<!-- ... -->``) remain core-managed and
    are appended by callers after rendering the visible body.
    """
    spec = MESSAGE_SPECS.get(key)
    if spec is None:
        raise KeyError(f"Unknown message template key: {key!r}")

    safe_context = {}
    for name in spec.placeholders:
        if name not in context:
            continue

        value = context[name]
        if value is not None and type(value) not in (str, int, float, bool):
            raise TypeError(
                f"Unsafe value for message placeholder {name!r}: "
                "expected a string, number, boolean, or None"
            )

        if isinstance(value, str) and len(value) > MAX_PLACEHOLDER_LENGTH:
            raise ValueError(
                f"Message placeholder {name!r} exceeds the maximum allowed size"
            )

        safe_context[name] = value
    override = _lookup_override(overrides, key)

    if override is not None and override != spec.default:
        try:
            return _render_template(override, safe_context)
        except Exception as exc:
            log.warning(
                "Invalid override template for message %r (%s); falling back to default",
                key,
                exc,
            )

    return _render_template(spec.default, safe_context)


def append_marker(body: str, marker: str) -> str:
    """Attach a core-managed HTML marker comment outside user-editable template bodies."""
    clean_body = body.rstrip()
    clean_marker = marker.strip()
    if not clean_body:
        return clean_marker
    return f"{clean_body}\n\n{clean_marker}"


class MessageRenderer:
    """Convenience wrapper bound to a repository's MessagesConfig or dict overrides."""

    def __init__(self, overrides: Mapping[str, Any] | object | None = None) -> None:
        self._overrides = overrides

    def render(self, key: str, **context: Any) -> str:
        return render(key, overrides=self._overrides, **context)
