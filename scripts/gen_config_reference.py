"""Generate ``hiero-bot.reference.yml`` and ``hiero-bot.schema.json`` from
``app/config/schema.py``.

Pydantic remains the single source of truth for every field, default, and
constraint. This script never hand-encodes a value a model already declares —
it only renders what the models produce, plus human-written documentation
strings layered on top by dotted field path (``FIELD_DOCS`` below). Editing
``app/config/schema.py`` and re-running this script is the only supported way
to change either generated file; editing them by hand will be undone by the
next run, and ``tests/unit/test_config_reference.py`` fails CI if they ever
drift from what the models currently produce.

Usage:
    python scripts/gen_config_reference.py          # (re)write both files
    python scripts/gen_config_reference.py --check  # exit 1 if either is stale

Issue: https://github.com/AnthropicBots/hiero-bot-py/issues/236
"""

from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path
from typing import get_args, get_origin

import yaml
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from app.config.schema import RepoConfig
from app.messaging.renderer import allowed_placeholders

REFERENCE_PATH = REPO_ROOT / "hiero-bot.reference.yml"
SCHEMA_PATH = REPO_ROOT / "hiero-bot.schema.json"

# The ``repo:`` field has no default — every real installation must set its
# own. This placeholder is documented as an example, never presented as a
# real default, in both the generated YAML and this script's own docstring.
EXAMPLE_REPO = "your-org/your-repo"

# A raw-content URL, not the GitHub HTML blob-viewer page: editors and
# schema-aware tools that dereference $id expect it to resolve directly to
# the JSON document itself.
SCHEMA_ID = (
    "https://raw.githubusercontent.com/AnthropicBots/hiero-bot-py/main/"
    "hiero-bot.schema.json"
)


def build_default_config() -> RepoConfig:
    """The one instance every generated artifact is derived from.

    ``model_validate`` (rather than reading ``FieldInfo.default`` directly)
    resolves every ``default_factory`` — including the message templates,
    which are supplied dynamically by ``default_template()`` — so nothing
    here can drift from what the application actually constructs at runtime.
    """
    return RepoConfig.model_validate({"repo": EXAMPLE_REPO})


# ---------------------------------------------------------------------------
# Human-written documentation, keyed by dotted field path. Never redefines a
# default or a type — only explains what a field does, when that isn't
# already obvious from its name and value. A path with no entry here still
# renders (with its value and, for nested objects, a generic section
# comment); it just doesn't get additional prose.
# ---------------------------------------------------------------------------

FIELD_DOCS: dict[str, str] = {
    "repo": (
        "Repository identifier: \"owner/repository\", optionally prefixed\n"
        "with a forge name (\"github:owner/repository\"). There is no\n"
        "default — every installation must set its own. The value below is\n"
        "an example, not a real default."
    ),
    "workflows": "Every bot workflow. Each one can be turned fully off with its own `enabled`.",
    "workflows.onboarding": (
        "Runs when a new contributor interacts with an issue or PR for the\n"
        "first time: posts a welcome comment, optionally gates /assign on a\n"
        "signed CLA, and can auto-assign a mentor."
    ),
    "workflows.onboarding.check_human_contributors": (
        "When true, a heuristic login check runs on top of GitHub's own\n"
        "`type: Bot` flag, to catch bot accounts that present as `User`.\n"
        "When false, only accounts GitHub itself reports as Bot are skipped."
    ),
    "workflows.onboarding.require_signed_cla": (
        "Gate /assign on the contributor's login appearing in\n"
        "`cla_signatures_file`. Fails closed: a missing or unreadable\n"
        "signature file blocks assignment rather than waving it through."
    ),
    "workflows.onboarding.cla_document_url": "Linked in the CLA-required message. Null disables the link.",
    "workflows.onboarding.welcome_first_time_only": (
        "Post the welcome comment only the first time a contributor is seen\n"
        "in this repository, not on every subsequent issue/PR."
    ),
    "workflows.onboarding.max_concurrent_assignments": (
        "Maximum number of open issues one contributor may hold in this\n"
        "repository at once. Null means unlimited."
    ),
    "workflows.onboarding.mentor_assignment_strategy": (
        "How a mentor is picked when `auto_assign_mentor` is on:\n"
        "round-robin, least-busy, or expertise-match."
    ),
    "workflows.onboarding.welcome_message": "Null uses the `messages.welcome` template below.",
    "workflows.onboarding.onboarding_checklist": (
        "Extra bullet points appended to the welcome comment, e.g. links to\n"
        "a contributing guide. Empty by default."
    ),
    "workflows.pull_request": "Everything that reacts to pull request events.",
    "workflows.pull_request.ai_review": (
        "Optional AI-assisted code review. `provider: auto` picks the first\n"
        "configured backend in the registry's order; naming one explicitly\n"
        "(anthropic/openai/ollama) fails loudly if that backend isn't\n"
        "configured, rather than silently reviewing with a different model."
    ),
    "workflows.pull_request.ai_review.model": "Backend-specific model identifier, used as-is by whichever `provider` is selected.",
    "workflows.pull_request.ai_review.focus_areas": "Which categories of issue the review looks for: security, performance, style, logic, tests.",
    "workflows.pull_request.ai_review.max_retries": "Retries apply only to transient backend errors; a missing API key is never retried.",
    "workflows.pull_request.ai_review.timeout_seconds": "Maximum time allowed for each backend request, in seconds.",
    "workflows.pull_request.quality_gates": (
        "Pass/fail checks a PR must clear (tests present, DCO sign-off,\n"
        "etc.) before it's treated as mergeable-quality. Independent of PR\n"
        "health scoring below."
    ),
    "workflows.pull_request.quality_gates.test_file_patterns": (
        "Glob patterns a changed file must match to count as a test file for\n"
        "this gate. Null uses the same built-in multi-language default\n"
        "patterns as `pr_health.signals.tests` below."
    ),
    "workflows.pull_request.quality_gates.max_files_changed": "Null means no limit on how many files a PR may touch.",
    "workflows.pull_request.quality_gates.allowed_branch_pattern": (
        "Regular expression the PR's source branch name must match. Null\n"
        "disables this check. Patterns are validated at config-load time for\n"
        "safety against catastrophic backtracking."
    ),
    "workflows.pull_request.conflict_label": (
        "Adds a label when a PR has merge conflicts and removes it once\n"
        "resolved. The label itself must already exist in the repo — see\n"
        "labels: below; it is never created automatically."
    ),
    "workflows.progression": (
        "Contributor milestones and role-eligibility suggestions. Neither\n"
        "grants GitHub permissions — both are suggest-only comments; any\n"
        "actual promotion is the repo owner's decision."
    ),
    "workflows.progression.roles": (
        "Three fixed roles — triager, admin, maintainer. The names are not\n"
        "configurable (they mirror GitHub's own permission vocabulary so\n"
        "contributors recognize them), but every threshold under each role\n"
        "is. A contributor is eligible for the highest role whose merged-PR,\n"
        "review, and active-day thresholds are all met. `min_active_days` is\n"
        "measured over a rolling 1-year window, recomputed each time a\n"
        "contributor's progression is evaluated (on their merged PRs) — the\n"
        "highest count observed at any such evaluation is persisted and used\n"
        "for every eligibility check after that. So a threshold, once met at\n"
        "some evaluation, stays met even if the rolling window's own count\n"
        "later drops from inactivity; it does not update continuously as\n"
        "activity happens between evaluations."
    ),
    "workflows.progression.milestone_thresholds": (
        "Merge counts that fire a default congratulatory comment (uses the\n"
        "`messages.milestone` template below). Superseded per-threshold by\n"
        "`milestones` when both name the same count."
    ),
    "workflows.progression.milestones": (
        "Optional custom milestones, overriding or extending\n"
        "`milestone_thresholds` with their own message text, e.g.:\n"
        "  - at: 10\n"
        "    message: \"{author} just merged PR number {merged_prs}!\"\n"
        "Only `{author}` and `{merged_prs}` are supported placeholders.\n"
        "Null (the default) uses `milestone_thresholds` with the standard\n"
        "message for every threshold."
    ),
    "workflows.progression.milestones.at": "Merge count this custom milestone fires at. Must be unique across the whole `milestones` list.",
    "workflows.progression.milestones.message": "Custom message for this milestone. Only `{author}` and `{merged_prs}` are supported placeholders.",
    "workflows.issue_management": (
        "Off by default: this workflow closes issues and unassigns inactive\n"
        "contributors, so a config that never mentions it must not switch\n"
        "it on. When enabled, it marks issues stale after\n"
        "`stale_issue_days` and closes them `close_stale_after_days` later\n"
        "unless they carry an `exempt_labels` entry."
    ),
    "workflows.issue_management.exempt_labels": "Issues carrying any of these labels are never marked stale or closed by this workflow.",
    "workflows.issue_management.count_bot_comments_as_activity": (
        "Other bots (CI, Dependabot, etc.) don't reset the inactivity timer\n"
        "by default. Opt in if bot comments should count as activity."
    ),
    "workflows.issue_management.label_escalation_rules": (
        "When a listed label is applied to an issue, notify the named team.\n"
        "Empty by default — no escalation rules. Shown below is the shape of\n"
        "one entry if you add any (the list itself stays empty unless you\n"
        "add entries in your own `.github/hiero-bot.yml`)."
    ),
    "workflows.issue_management.label_escalation_rules.label": "The GitHub label that triggers this escalation rule.",
    "workflows.issue_management.label_escalation_rules.notify_team": "Team to notify (mentioned in a comment) when `label` is applied.",
    "workflows.pr_health": (
        "Scores each pull request on a weighted set of signals and posts a\n"
        "scorecard comment. A signal with `enabled: false` is dropped and\n"
        "the remaining enabled signals' weights are renormalized to sum\n"
        "to 1 — this never changes numeric weights below, only which ones\n"
        "count at scoring time."
    ),
    "workflows.pr_health.signals.tests.weight": (
        "Relative weight in the score (default signal weights sum to 1:\n"
        "tests 0.30, ci_passing 0.30, dco 0.20, linked_issue 0.20). Weights\n"
        "of disabled or dropped signals are not redistributed at config\n"
        "time — see `pr_health` above for the renormalization that happens\n"
        "per-PR at scoring time instead."
    ),
    "workflows.pr_health.signals.tests.test_file_patterns": "Null uses the built-in multi-language default patterns (Python, Go, Ruby, JS/TS, etc.).",
    "workflows.pr_health.signals.tests.skip_when_only": "If every changed file matches one of these globs (a docs-only PR), this signal is dropped from the score entirely rather than scored as a failure.",
    "workflows.pr_health.signals.tests": (
        "Did the PR touch a recognized test file? `test_file_patterns: null`\n"
        "uses the built-in multi-language default patterns (Python, Go,\n"
        "Ruby, JS/TS, etc.). If every changed file matches `skip_when_only`\n"
        "(docs-only PR), this signal is dropped entirely for that PR rather\n"
        "than scored as a failure."
    ),
    "workflows.pr_health.signals.ci_passing": (
        "All CI checks for the PR's current commit must pass for this to\n"
        "score 1; any failure scores 0. The bot waits indefinitely for CI\n"
        "to conclude before posting — it never posts a partial score. If a\n"
        "PR has no CI checks at all, this signal is dropped and the rest\n"
        "score normally."
    ),
    "workflows.pr_health.signals.dco": "Did every commit carry a DCO sign-off line?",
    "workflows.pr_health.signals.linked_issue": (
        "Does the PR body reference a closing issue with one of: close(s),\n"
        "fix(es), resolve(s), optionally followed by a colon, then #<number>\n"
        "(e.g. \"Fixes #123\")? A body edit updates what's *displayed* for\n"
        "this signal but never changes the posted score — only a new commit\n"
        "re-scores a PR."
    ),
    "workflows.pr_health.comment_below": "Post the scorecard comment only when the score is below this (0-100).",
    "workflows.pr_health.healthy_at_or_above": "Score at or above this applies `labels.health_healthy` instead of `labels.health_needs_work`.",
    "workflows.pr_size": (
        "Off by default. Labels each PR S/M/L/XL from its raw\n"
        "additions+deletions diff count (`measure: total`, the only\n"
        "supported value today). Adds one size label and removes the other\n"
        "three; applies a label only if it already exists in the repo."
    ),
    "workflows.pr_size.buckets": (
        "Upper bound (inclusive) of changed-line count for S, M, and L;\n"
        "anything above `l` is XL. Must strictly increase from S to M to L."
    ),
    "workflows.pr_size.ignore_paths": "Glob patterns whose changed lines are excluded from the size count. Empty by default (the full raw diff counts).",
    "workflows.reviewer_assignment": (
        "Off by default. Picks reviewer(s) from `availability_file` when a\n"
        "PR opens."
    ),
    "workflows.reviewer_assignment.availability_file": "Path (relative to the repo root) of the YAML file listing which reviewers are currently available.",
    "workflows.reviewer_assignment.strategy": "How reviewer(s) are picked from the available pool: round-robin or random.",
    "workflows.reviewer_assignment.fallback_to_all_if_none_available": "If the availability file lists no one as available, fall back to treating every listed reviewer as available rather than assigning no one.",
    "workflows.reviewer_assignment.notify_comment": "\"off\" posts nothing extra; \"mention\" also @-mentions the assigned reviewer(s) in a comment.",
    "difficulty_labels": (
        "Legacy label-name block, superseded by `labels.difficulty_*`\n"
        "below when both are set (see labels: note)."
    ),
    "teams": "Legacy team-name block, superseded by `labels.mentor_team` below when both are set.",
    "branding": "Display name substituted into default message templates that don't name the bot itself.",
    "labels": (
        "Every GitHub label the bot applies, as placeholders with\n"
        "brand-neutral defaults. The bot NEVER creates labels in the repo —\n"
        "create each one you enable a workflow for in repo settings first,\n"
        "or that workflow silently skips its labeling step and logs a\n"
        "warning rather than crashing."
    ),
    "messages": (
        "Every bot-posted comment, as a sandboxed Jinja2 template\n"
        "(`{{ placeholder }}` syntax; no function calls or attribute\n"
        "access — a broken override falls back to the default below rather\n"
        "than crashing the workflow). Each field's comment lists its\n"
        "available placeholders, generated from the same\n"
        "MESSAGE_SPECS contract the renderer enforces at runtime."
    ),
}


# Field paths deliberately left without their own comment: each is a plain
# boolean/count/label whose name, together with its already-documented
# parent section (see FIELD_DOCS above), fully explains it. Every other path
# in RepoConfig must appear in FIELD_DOCS, in this set, or under the
# `messages.` prefix (which is auto-documented from MESSAGE_SPECS) —
# test_config_reference.py's documentation-coverage test enforces this, so a
# newly added field forces an explicit decision rather than shipping silently
# undocumented.
SELF_EXPLANATORY: frozenset[str] = frozenset(
    {
        "workflows.onboarding.enabled",
        "workflows.onboarding.cla_signatures_file",
        "workflows.onboarding.minimum_account_age_days",
        "workflows.onboarding.minimum_public_contributions",
        "workflows.onboarding.auto_assign_mentor",
        "workflows.pull_request.enabled",
        "workflows.pull_request.ai_review.enabled",
        "workflows.pull_request.ai_review.max_comments",
        "workflows.pull_request.ai_review.provider",
        "workflows.pull_request.quality_gates.require_tests",
        "workflows.pull_request.quality_gates.require_dco",
        "workflows.pull_request.quality_gates.require_gpg_signature",
        "workflows.pull_request.quality_gates.require_changelog_entry",
        "workflows.pull_request.quality_gates.require_linked_issue",
        "workflows.pull_request.auto_label",
        "workflows.pull_request.reviewer_recommendation",
        "workflows.pull_request.conflict_label.enabled",
        "workflows.progression.enabled",
        "workflows.progression.recommend_issues_after_merge",
        "workflows.progression.recommendation_count",
        "workflows.progression.celebrate_milestones",
        "workflows.progression.roles.triager",
        "workflows.progression.roles.triager.min_merged_prs",
        "workflows.progression.roles.triager.min_reviews",
        "workflows.progression.roles.triager.min_active_days",
        "workflows.progression.roles.admin",
        "workflows.progression.roles.admin.min_merged_prs",
        "workflows.progression.roles.admin.min_reviews",
        "workflows.progression.roles.admin.min_active_days",
        "workflows.progression.roles.maintainer",
        "workflows.progression.roles.maintainer.min_merged_prs",
        "workflows.progression.roles.maintainer.min_reviews",
        "workflows.progression.roles.maintainer.min_active_days",
        "workflows.issue_management.enabled",
        "workflows.issue_management.stale_issue_days",
        "workflows.issue_management.close_stale_after_days",
        "workflows.issue_management.stale_label",
        "workflows.issue_management.auto_unassign_inactive_days",
        "workflows.pr_health.enabled",
        "workflows.pr_health.signals",
        "workflows.pr_health.signals.tests.enabled",
        "workflows.pr_health.signals.ci_passing.enabled",
        "workflows.pr_health.signals.ci_passing.weight",
        "workflows.pr_health.signals.dco.enabled",
        "workflows.pr_health.signals.dco.weight",
        "workflows.pr_health.signals.linked_issue.enabled",
        "workflows.pr_health.signals.linked_issue.weight",
        "workflows.pr_size.enabled",
        "workflows.pr_size.measure",
        "workflows.pr_size.buckets.s",
        "workflows.pr_size.buckets.m",
        "workflows.pr_size.buckets.l",
        "workflows.reviewer_assignment.enabled",
        "workflows.reviewer_assignment.reviewers_count",
        "workflows.reviewer_assignment.exclude_pr_author",
        "difficulty_labels.intermediate",
        "teams.mentors",
        "branding.name",
        "labels.health_healthy",
        "labels.health_needs_work",
        "labels.quality_passed",
        "labels.quality_failed",
        "labels.size_s",
        "labels.size_m",
        "labels.size_l",
        "labels.size_xl",
        "labels.conflict",
        "labels.stale",
        "labels.difficulty_beginner",
        "labels.difficulty_intermediate",
        "labels.difficulty_advanced",
        "labels.mentor_team",
    }
)


# Worked examples for fields whose default is an empty list (or None), shown
# as *commented-out* YAML beneath the real `field: []` / `field: null` line.
# The default itself stays empty/None — this never changes default
# equivalence — but a reader otherwise never sees the item shape these
# fields' own FIELD_DOCS entries describe in prose (issue #236 PR #278
# review finding 1: the reference claimed to show a shape it never actually
# rendered). Each example is validated against its item model at generation
# time (see `generate()`/`render_yaml()`), so a typo or a renamed field here
# fails the generator outright rather than shipping a silently-wrong example.
EXAMPLE_ITEMS: dict[str, list[dict[str, object]]] = {
    "workflows.issue_management.label_escalation_rules": [
        {"label": "security", "notify_team": "security-team"},
    ],
    "workflows.progression.milestones": [
        {"at": 10, "message": "{author} just merged PR number {merged_prs}!"},
    ],
}


def _field_doc(path: str) -> str | None:
    return FIELD_DOCS.get(path)


def _message_field_doc(message_key: str) -> str:
    """Document the template *contract*, not the default template's own usage.

    ``allowed_placeholders()`` is the renderer's allowlist for what an
    override may reference — it is not a claim that the built-in default
    below uses every one of them (some defaults use only a subset). Calling
    these out as "allowed" rather than "available" keeps that distinction
    honest for anyone customizing the template.
    """
    placeholders = sorted(allowed_placeholders(message_key))
    if not placeholders:
        return "No template variables are supported for this message."
    return "Allowed template variables: " + ", ".join(
        f"{{{name}}}" for name in placeholders
    )


def _unwrap_optional(annotation: object) -> object:
    """``X | None`` -> ``X``. Leaves anything else (including real unions) alone."""
    if get_origin(annotation) is types.UnionType:
        args = [arg for arg in get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _direct_model_type(annotation: object) -> type[BaseModel] | None:
    """The BaseModel this field *is* (through ``Optional``), not a collection of them."""
    annotation = _unwrap_optional(annotation)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    return None


def _list_item_model_type(annotation: object) -> type[BaseModel] | None:
    """The BaseModel a ``list[...]`` (optionally ``| None``) field holds, if any."""
    annotation = _unwrap_optional(annotation)
    if get_origin(annotation) is list:
        (item,) = get_args(annotation)
        if isinstance(item, type) and issubclass(item, BaseModel):
            return item
    return None


def _dump_scalar(value: object) -> str:
    """Render one leaf value as it would appear after a ``key: `` prefix.

    Delegates all quoting/escaping decisions to PyYAML rather than
    reimplementing them. ``safe_dump`` appends a ``...`` document-end marker
    for bare top-level scalars (null/bool/number/plain string), which this
    strips back off; a list is dumped in flow style (``[a, b, c]``), which
    needs no such stripping.
    """
    flow = isinstance(value, list)
    dumped = yaml.safe_dump(
        value,
        default_flow_style=flow,
        allow_unicode=True,
        sort_keys=False,
        width=1_000_000,
    ).strip()
    if dumped.endswith("..."):
        dumped = dumped[: -len("...")].rstrip()
    return dumped


def _comment_lines(doc: str, indent: str) -> list[str]:
    return [f"{indent}# {line}" for line in doc.splitlines()]


def _comment_out(lines: list[str]) -> list[str]:
    """Turn already-rendered YAML lines into comments, preserving indentation
    (a blank separator line stays blank rather than becoming a bare ``#``)."""
    out = []
    for line in lines:
        if not line.strip():
            out.append(line)
            continue
        stripped = line.lstrip(" ")
        prefix = line[: len(line) - len(stripped)]
        out.append(f"{prefix}# {stripped}")
    return out


def _render_model_item(
    model: type[BaseModel],
    instance: BaseModel,
    path: str,
    indent: str,
) -> list[str]:
    """Render one list entry's fields as a ``- first_field: ...`` block.

    ``path`` is the list field's own canonical dotted path (e.g.
    ``workflows.issue_management.label_escalation_rules``) — the same path
    ``all_field_paths()`` reports for its item fields — so a ``FIELD_DOCS``
    entry like ``"...label_escalation_rules.label"`` actually attaches to
    each rendered entry, instead of being silently skipped because the
    lookup key never matched anything.
    """
    item_lines: list[str] = []
    _render_model(model, instance, path, indent + "    ", item_lines)

    # The first field may carry a doc comment (field_path is canonical, so
    # FIELD_DOCS entries for item fields do attach) rendered as a leading
    # blank separator line plus one or more "# ..." lines, all at the
    # mapping indent (indent+4) used for every field in this item. Left
    # there, the comment reads as floating above the whole list, detached
    # from the `- key: value` line it actually documents. Re-indent that
    # leading block to the list marker's own indent (indent+2) and drop the
    # separator blank line, so the comment sits immediately above its field:
    #   # The GitHub label that triggers this escalation rule.
    #   - label: security
    #     notify_team: security-team
    first = next(
        i
        for i, line in enumerate(item_lines)
        if line.strip() and not line.strip().startswith("#")
    )
    leading = [line for line in item_lines[:first] if line.strip()]
    leading = [f"{indent}  {line.strip()}" for line in leading]

    item_lines[first] = indent + "  - " + item_lines[first][len(indent) + 4 :]
    return leading + item_lines[first:]


def _render_model(
    model: type[BaseModel],
    instance: BaseModel,
    path: str,
    indent: str,
    lines: list[str],
) -> None:
    for name, field in model.model_fields.items():
        value = getattr(instance, name)
        field_path = f"{path}.{name}" if path else name
        direct_model = _direct_model_type(field.annotation)
        list_item_model = _list_item_model_type(field.annotation)

        doc = _field_doc(field_path)
        if path == "messages":
            doc = _message_field_doc(name)
        if doc:
            lines.append("")
            lines.extend(_comment_lines(doc, indent))

        if direct_model is not None and isinstance(value, BaseModel):
            lines.append(f"{indent}{name}:")
            _render_model(direct_model, value, field_path, indent + "  ", lines)
        elif list_item_model is not None and isinstance(value, list) and value:
            # A non-empty list of nested models: render each entry's own
            # fields recursively (issue #236 finding 2), instead of falling
            # through to _dump_scalar, which can't represent BaseModel
            # instances and would only ever be exercised once a model in
            # app/config/schema.py ships a non-empty default for such a list.
            lines.append(f"{indent}{name}:")
            for item in value:
                lines.extend(
                    _render_model_item(list_item_model, item, field_path, indent)
                )
        else:
            lines.append(f"{indent}{name}: {_dump_scalar(value)}")
            if list_item_model is not None and field_path in EXAMPLE_ITEMS:
                # The default is empty/None, so the line above never shows
                # what an entry looks like. Render one as a commented-out
                # example instead — validated against the item model right
                # here, so a typo in EXAMPLE_ITEMS fails the generator.
                examples = [
                    list_item_model.model_validate(raw)
                    for raw in EXAMPLE_ITEMS[field_path]
                ]
                # Indented to match the list marker ("- ") that would start
                # this block if uncommented — the same indent the heading's
                # own comment lines sit at below — rather than the shallower
                # indent of the `field: []` line above it, so the whole
                # example reads (and pastes) as one consistently indented
                # unit, starting exactly where real content would begin.
                lines.append(f"{indent}  # Example (the list itself is empty by default):")
                for item in examples:
                    item_lines = _render_model_item(list_item_model, item, "", indent)
                    lines.extend(_comment_out(item_lines))


def all_field_paths(model: type[BaseModel] = RepoConfig, path: str = "") -> set[str]:
    """Every dotted field path in the config tree, including nested models and
    nested-model list items (each counted once, not once per list entry).
    Used by the documentation-coverage test to make sure new fields don't
    ship without a documentation decision.
    """
    paths: set[str] = set()
    for name, field in model.model_fields.items():
        field_path = f"{path}.{name}" if path else name
        paths.add(field_path)
        nested = _direct_model_type(field.annotation) or _list_item_model_type(
            field.annotation
        )
        if nested is not None:
            paths |= all_field_paths(nested, field_path)
    return paths


def render_yaml(config: RepoConfig) -> str:
    header = """\
# Hydra Maintainer configuration reference
#
# This is the COMPLETE reference: every configurable option, at its default
# value. Copy only the settings you actually want to change into your own
# .github/hiero-bot.yml — that file should stay lean; this one documents
# what exists.
#
# Generated from app/config/schema.py by scripts/gen_config_reference.py.
# Do not hand-edit this file: run the generator again after changing the
# Pydantic models, which remain the single source of truth for every
# default, type, and constraint below.
"""
    lines: list[str] = [header]
    _render_model(RepoConfig, config, "", "", lines)
    return "\n".join(lines).strip("\n") + "\n"


def render_schema() -> str:
    # Pydantic's own schema is spread FIRST, so the overrides below (title,
    # description, $schema, $id) win: the reverse order silently let
    # `**schema`'s own "title": "RepoConfig" clobber the product-facing
    # title, which is exactly the bug this ordering fixes.
    schema = {
        **RepoConfig.model_json_schema(),
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": "Hydra Maintainer Repository Configuration",
        "description": (
            "Configuration schema for .github/hiero-bot.yml. "
            "Generated from app/config/schema.py — see "
            "hiero-bot.reference.yml for a fully commented example."
        ),
    }
    return json.dumps(schema, indent=2, sort_keys=False) + "\n"


def generate() -> dict[Path, str]:
    config = build_default_config()
    return {
        REFERENCE_PATH: render_yaml(config),
        SCHEMA_PATH: render_schema(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if either generated file is stale, without writing anything",
    )
    args = parser.parse_args()

    generated = generate()

    if args.check:
        stale = [
            path
            for path, content in generated.items()
            if not path.exists() or path.read_text(encoding="utf-8") != content
        ]
        if stale:
            names = ", ".join(p.name for p in stale)
            print(
                f"Stale: {names}\n"
                "Run `python scripts/gen_config_reference.py` and commit the result.",
                file=sys.stderr,
            )
            return 1
        print("Up to date.")
        return 0

    for path, content in generated.items():
        path.write_text(content, encoding="utf-8")
        print(f"Wrote {path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
