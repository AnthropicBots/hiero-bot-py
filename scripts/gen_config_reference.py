#!/usr/bin/env python3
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

SCHEMA_ID = (
    "https://github.com/AnthropicBots/hiero-bot-py/blob/main/hiero-bot.schema.json"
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
    "workflows.pull_request.ai_review.max_retries": "Retries apply only to transient backend errors; a missing API key is never retried.",
    "workflows.pull_request.quality_gates": (
        "Pass/fail checks a PR must clear (tests present, DCO sign-off,\n"
        "etc.) before it's treated as mergeable-quality. Independent of PR\n"
        "health scoring below."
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
        "counted over a rolling 1-year window, but once met it stays met\n"
        "even through later inactivity."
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
    "workflows.issue_management": (
        "Off by default: this workflow closes issues and unassigns inactive\n"
        "contributors, so a config that never mentions it must not switch\n"
        "it on. When enabled, it marks issues stale after\n"
        "`stale_issue_days` and closes them `close_stale_after_days` later\n"
        "unless they carry an `exempt_labels` entry."
    ),
    "workflows.issue_management.count_bot_comments_as_activity": (
        "Other bots (CI, Dependabot, etc.) don't reset the inactivity timer\n"
        "by default. Opt in if bot comments should count as activity."
    ),
    "workflows.pr_health": (
        "Scores each pull request on a weighted set of signals and posts a\n"
        "scorecard comment. A signal with `enabled: false` is dropped and\n"
        "the remaining enabled signals' weights are renormalized to sum\n"
        "to 1 — this never changes numeric weights below, only which ones\n"
        "count at scoring time."
    ),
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
    "workflows.pr_size.ignore_paths": "Glob patterns whose changed lines are excluded from the size count. Empty by default (the full raw diff counts).",
    "workflows.reviewer_assignment": (
        "Off by default. Picks reviewer(s) from `availability_file` when a\n"
        "PR opens."
    ),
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


def _field_doc(path: str) -> str | None:
    return FIELD_DOCS.get(path)


def _message_field_doc(message_key: str) -> str:
    placeholders = sorted(allowed_placeholders(message_key))
    if not placeholders:
        return "No placeholders."
    return "Available placeholders: " + ", ".join(f"{{{name}}}" for name in placeholders)


def _is_model_type(annotation: object) -> type[BaseModel] | None:
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    origin = get_origin(annotation)
    if origin is not None:
        for arg in get_args(annotation):
            found = _is_model_type(arg)
            if found is not None:
                return found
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
        nested_model = _is_model_type(field.annotation)

        doc = _field_doc(field_path)
        if path == "messages":
            doc = _message_field_doc(name)
        if doc:
            lines.append("")
            lines.extend(_comment_lines(doc, indent))

        if nested_model is not None and isinstance(value, BaseModel):
            lines.append(f"{indent}{name}:")
            _render_model(nested_model, value, field_path, indent + "  ", lines)
        else:
            lines.append(f"{indent}{name}: {_dump_scalar(value)}")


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
    schema = RepoConfig.model_json_schema()
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": "Hydra Maintainer Repository Configuration",
        "description": (
            "Configuration schema for .github/hiero-bot.yml. "
            "Generated from app/config/schema.py — see "
            "hiero-bot.reference.yml for a fully commented example."
        ),
        **schema,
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
