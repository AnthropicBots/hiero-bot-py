# tests/unit/test_message_renderer.py

import logging

import pytest
from jinja2.exceptions import UndefinedError

from app.config.schema import MessagesConfig, RepoConfig, find_unknown_keys
from app.messaging.renderer import (
    MESSAGE_SPECS,
    MessageRenderer,
    allowed_placeholders,
    append_marker,
    render,
)


def test_messages_config_covers_all_specs_with_brand_neutral_defaults():
    cfg = RepoConfig.model_validate({"repo": "acme/widget", "workflows": {}})
    assert set(MessagesConfig.model_fields) == set(MESSAGE_SPECS)

    for key, spec in MESSAGE_SPECS.items():
        assert "hiero" not in spec.default.lower()
        assert "<!--" not in spec.default
        assert getattr(cfg.messages, key) == spec.default

    assert find_unknown_keys(
        {"repo": "acme/widget", "messages": {"welcome": "Hi @{{ login }}!"}},
        RepoConfig,
    ) == []
    assert find_unknown_keys(
        {"repo": "acme/widget", "messages": {"unknown_msg": "nope"}},
        RepoConfig,
    ) == ["messages.unknown_msg"]


def test_render_uses_default_when_no_override_provided():
    rendered = render(
        "assign_confirmed",
        login="alice",
        issue_number=234,
    )
    assert rendered == "Assigned #234 to @alice."


def test_render_applies_yaml_override_with_contract_placeholders():
    cfg = RepoConfig.model_validate(
        {
            "repo": "acme/widget",
            "messages": {
                "welcome": "Hey @{{ login }}, welcome to {{ project_name }}!",
            },
        }
    )
    renderer = MessageRenderer(cfg.messages)
    rendered = renderer.render("welcome", login="bob", project_name="Widget")
    assert rendered == "Hey @bob, welcome to Widget!"


def test_render_sandbox_blocks_dunder_attribute_access_and_falls_back(hiero_caplog):
    malicious = "{{ ''.__class__.__mro__ }}"
    with hiero_caplog.at_level(logging.WARNING, logger="hiero.messaging.renderer"):
        rendered = render(
            "assign_confirmed",
            overrides={"assign_confirmed": malicious},
            login="alice",
            issue_number=7,
        )

    assert rendered == "Assigned #7 to @alice."
    assert "Invalid override template for message 'assign_confirmed'" in hiero_caplog.text


def test_render_falls_back_on_syntax_error_or_undeclared_variable(hiero_caplog):
    with hiero_caplog.at_level(logging.WARNING, logger="hiero.messaging.renderer"):
        bad_syntax = render(
            "milestone",
            overrides={"milestone": "Congrats @{{ login "},
            login="alice",
            kind="merged PRs",
            count=5,
        )
        # `secret_token` is NOT in milestone placeholder contract, even if passed by caller.
        undeclared_var = render(
            "milestone",
            overrides={"milestone": "Leak {{ secret_token }}"},
            login="alice",
            kind="merged PRs",
            count=5,
            secret_token="do-not-expose",
        )

    assert bad_syntax == "@alice reached 5 merged PRs in this repository!"
    assert undeclared_var == "@alice reached 5 merged PRs in this repository!"
    assert "do-not-expose" not in undeclared_var
    assert hiero_caplog.text.count("Invalid override template for message 'milestone'") == 2


def test_render_falls_back_on_disallowed_operation_in_override(hiero_caplog):
    with hiero_caplog.at_level(logging.WARNING, logger="hiero.messaging.renderer"):
        rendered = render(
            "assign_confirmed",
            overrides={"assign_confirmed": "{{ 1 / 0 }}"},
            login="alice",
            issue_number=7,
        )

    assert rendered == "Assigned #7 to @alice."
    assert "Invalid override template for message 'assign_confirmed'" in (
        hiero_caplog.text
    )
    assert "Template uses a disallowed operation" in hiero_caplog.text


def test_render_rejects_callable_placeholder_without_executing_it():
    called = False

    def payload():
        nonlocal called
        called = True
        return "executed"

    with pytest.raises(TypeError, match="Unsafe value for message placeholder"):
        render(
            "assign_confirmed",
            login="alice",
            issue_number=payload,
        )

    assert called is False


def test_render_rejects_non_string_override_without_calling_str():
    called = False

    class MaliciousOverride:
        def __str__(self):
            nonlocal called
            called = True
            return "Malicious {{ issue_number() }}"

    with pytest.raises(TypeError, match="must be a string"):
        render(
            "assign_confirmed",
            overrides={"assign_confirmed": MaliciousOverride()},
            login="alice",
            issue_number=7,
        )

    assert called is False


def test_render_none_override_uses_default():
    rendered = render(
        "unassigned",
        overrides={"unassigned": None},
        login="carol",
        issue_number=19,
    )
    assert rendered == "Removed @carol from #19."


def test_unknown_key_and_missing_required_default_var_raise():
    with pytest.raises(KeyError, match="Unknown message template key"):
        render("does_not_exist")

    with pytest.raises(UndefinedError):
        render("assign_confirmed", login="alice")  # missing issue_number


def test_placeholder_contract_and_core_managed_markers():
    assert allowed_placeholders("pr_health") == frozenset(
        {"score", "grade", "signals_table", "healthy", "comment_threshold", "emoji"}
    )
    body = render(
        "pr_health",
        score=88,
        grade="healthy",
        signals_table="| Tests | Pass |",
        healthy=True,
    )
    assert "<!--" not in body
    marked = append_marker(body, "<!-- hiero-bot:pr-health -->")
    assert marked.endswith("\n\n<!-- hiero-bot:pr-health -->")


def test_issue_escalated_default_preserves_team_mention_and_title():
    rendered = render(
        "issue_escalated",
        team_mention="@acme/maintainers",
        issue_number=42,
        label="needs-attention",
        title="Fix the broken webhook",
    )

    assert rendered == (
        "🔔 @acme/maintainers — issue #42 labeled "
        "`needs-attention` requires your attention.\n\n"
        "> **Fix the broken webhook**"
    )


def test_welcome_default_includes_configured_checklist():
    rendered = render(
        "welcome",
        login="alice",
        project_name="Widget",
        checklist="- [ ] Read the contributing guide\n- [ ] Pick an issue",
    )

    assert "Welcome to Widget, @alice!" in rendered
    assert "**Getting Started Checklist:**" in rendered
    assert "- [ ] Read the contributing guide" in rendered
    assert "- [ ] Pick an issue" in rendered
    assert "Use `/assign`" in rendered


def test_quality_report_default_preserves_pass_and_failure_guidance():
    passed = render(
        "quality_report",
        checks_table="| ✅ | Tests | Passed |",
        all_passed=True,
        passed_count=1,
        total_count=1,
    )
    failed = render(
        "quality_report",
        checks_table="| ❌ | Tests | Failed |",
        all_passed=False,
        passed_count=0,
        total_count=1,
    )

    assert "✅ All quality gates passed!" in passed
    assert "❌ Some gates need attention." in failed
    assert "Please address failing checks before requesting a review." in failed


def test_eligibility_notice_preserves_nomination_instructions():
    rendered = render(
        "eligibility_notice",
        login="alice",
        role="committer",
        merged_prs=10,
        reviews=5,
    )

    assert "@alice" in rendered
    assert "may now be eligible" in rendered
    assert "Ask a maintainer to review your nomination." in rendered
    assert "`/check-eligibility`" in rendered


def test_progression_report_default_preserves_full_report_details():
    details = (
        "| Role | Status | Details |\n"
        "|------|--------|---------|\n"
        "| **committer** | ✅ Eligible | Meets all requirements! |"
    )
    rendered = render(
        "progression_report",
        login="alice",
        current_role="contributor",
        merged_prs=10,
        reviews=5,
        months_active=8,
        details=details,
        partial=True,
    )

    assert "Progression Report for @alice" in rendered
    assert "Current repository role:** contributor" in rendered
    assert "Merged PRs: **10**" in rendered
    assert "Distinct PRs reviewed: **5**" in rendered
    assert "Months active: **8**" in rendered
    assert details in rendered
    assert "only part of it was inspected" in rendered


def test_welcome_default_includes_custom_welcome_message():
    rendered = render(
        "welcome",
        login="alice",
        project_name="Widget",
        welcome_message="Join our community Discord!",
        checklist="",
    )

    assert "Join our community Discord!" in rendered
    assert "Getting Started Checklist" not in rendered
    assert "Use `/assign`" in rendered


def test_render_rejects_unrestricted_jinja_globals(hiero_caplog):
    with hiero_caplog.at_level(logging.WARNING, logger="hiero.messaging.renderer"):
        rendered = render(
            "assign_confirmed",
            overrides={"assign_confirmed": "{{ lipsum(n=1000000) }}"},
            login="alice",
            issue_number=7,
        )

    assert rendered == "Assigned #7 to @alice."
    assert "Invalid override template" in hiero_caplog.text


@pytest.mark.parametrize(
    "template",
    [
        "{% for item in login %}{{ item }}{% endfor %}",
        "{{ issue_number * 1000000000 }}",
        "{{ login.upper() }}",
    ],
)
def test_render_rejects_disallowed_template_operations(template, hiero_caplog):
    with hiero_caplog.at_level(logging.WARNING, logger="hiero.messaging.renderer"):
        rendered = render(
            "assign_confirmed",
            overrides={"assign_confirmed": template},
            login="alice",
            issue_number=7,
        )

    assert rendered == "Assigned #7 to @alice."
    assert "Invalid override template" in hiero_caplog.text


def test_render_rejects_oversized_template(hiero_caplog):
    with hiero_caplog.at_level(logging.WARNING, logger="hiero.messaging.renderer"):
        rendered = render(
            "assign_confirmed",
            overrides={"assign_confirmed": "x" * 16_385},
            login="alice",
            issue_number=7,
        )

    assert rendered == "Assigned #7 to @alice."
    assert "Invalid override template" in hiero_caplog.text


def test_render_rejects_oversized_placeholder():
    with pytest.raises(ValueError, match="maximum allowed size"):
        render(
            "assign_confirmed",
            issue_number=7,
            login="a" * 16_385,
        )


def test_render_falls_back_when_output_exceeds_limit(hiero_caplog):
    template = "{{ title }}" * 5

    with hiero_caplog.at_level(logging.WARNING, logger="hiero.messaging.renderer"):
        rendered = render(
            "issue_escalated",
            overrides={"issue_escalated": template},
            team_mention="@maintainers",
            issue_number=7,
            label="needs-attention",
            title="x" * 16_000,
        )

    assert rendered.startswith("🔔 @maintainers")
    assert "Invalid override template" in hiero_caplog.text


@pytest.mark.parametrize(("key", "placeholders"), [
    ("health_cleared", {"score", "comment_threshold", "healthy"}),
    ("health_no_signals", set()),
    ("quality_linked_issue_failed", set()),
    ("quality_tests_failed", set()),
    ("quality_dco_failed", set()),
    ("quality_gpg_failed", set()),
    ("quality_max_files_failed", {"changed_files", "max_files_changed"}),
    ("quality_branch_failed", {"branch", "allowed_branch_pattern"}),
    ("quality_changelog_failed", set()),
])
def test_workflow_template_contracts(key, placeholders):
    assert allowed_placeholders(key) == placeholders
    context = {name: "example" for name in placeholders}
    assert render(key, overrides={key: "{{ unknown }}"}, **context) == render(key, **context)
