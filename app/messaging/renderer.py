# app/messaging/renderer.py

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from jinja2 import StrictUndefined, TemplateError
from jinja2.sandbox import SandboxedEnvironment

from app.utils.logger import get_logger

log = get_logger("messaging.renderer")


@dataclass(frozen=True)
class MessageSpec:
    """Default template and allowed placeholder contract for one bot message."""

    default: str
    placeholders: frozenset[str]


MESSAGE_SPECS: dict[str, MessageSpec] = {
    "welcome": MessageSpec(
        default="Welcome @{{ login }} to {{ project_name }}! Thanks for contributing.",
        placeholders=frozenset({"login", "project_name", "checklist"}),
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
        default="## Quality Gate Report\n\n{{ checks_table }}",
        placeholders=frozenset({"checks_table", "all_passed", "passed_count", "total_count"}),
    ),
    "reviewer_recommended": MessageSpec(
        default="Suggested reviewers for PR #{{ pr_number }}: {{ reviewers }}",
        placeholders=frozenset({"pr_number", "reviewers"}),
    ),
    "pr_health": MessageSpec(
        default="## PR Health Score: {{ score }}/100\n\n{{ signals_table }}",
        placeholders=frozenset({"score", "grade", "signals_table", "healthy"}),
    ),
    "issue_stale": MessageSpec(
        default=(
            "This issue has had no activity for {{ stale_days }} days and has been marked "
            "`{{ stale_label }}`. It may be closed after {{ close_days }} more days without updates."
        ),
        placeholders=frozenset({"author", "stale_days", "close_days", "stale_label"}),
    ),
    "issue_closed_stale": MessageSpec(
        default="Closing this issue after remaining inactive with the `{{ stale_label }}` label.",
        placeholders=frozenset({"author", "stale_label"}),
    ),
    "issue_unassigned_inactive": MessageSpec(
        default=(
            "Unassigned @{{ assignee }} from #{{ issue_number }} after "
            "{{ inactive_days }} days without updates."
        ),
        placeholders=frozenset({"assignee", "issue_number", "inactive_days"}),
    ),
    "issue_escalated": MessageSpec(
        default="Issue #{{ issue_number }} has label `{{ label }}`; notifying {{ notify_team }}.",
        placeholders=frozenset({"issue_number", "label", "notify_team"}),
    ),
    "milestone": MessageSpec(
        default="@{{ login }} reached {{ count }} {{ kind }} in this repository!",
        placeholders=frozenset({"login", "kind", "count"}),
    ),
    "eligibility_notice": MessageSpec(
        default="@{{ login }} meets the requirements for the **{{ role }}** role.",
        placeholders=frozenset({"login", "role", "merged_prs", "reviews"}),
    ),
    "progression_report": MessageSpec(
        default=(
            "Progression for @{{ login }} (current role: {{ current_role }}): "
            "{{ merged_prs }} merged PRs, {{ reviews }} reviews."
        ),
        placeholders=frozenset({"login", "current_role", "merged_prs", "reviews", "details"}),
    ),
    "help_intro": MessageSpec(
        default="## Maintainer Bot Help\n\nAvailable commands:",
        placeholders=frozenset(),
    ),
}

_SANDBOX_ENV = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)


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
    return str(raw)


def _render_template(template_text: str, safe_context: dict[str, Any]) -> str:
    compiled = _SANDBOX_ENV.from_string(template_text)
    return str(compiled.render(**safe_context))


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

    safe_context = {name: context[name] for name in spec.placeholders if name in context}
    override = _lookup_override(overrides, key)

    if override is not None and override != spec.default:
        try:
            return _render_template(override, safe_context)
        except TemplateError as exc:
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
