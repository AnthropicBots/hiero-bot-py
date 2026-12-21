# tests/unit/test_config_schema.py

import ast
import pathlib
from typing import get_args

import pytest
from pydantic import BaseModel, ValidationError

from app.config.schema import RepoConfig, find_unknown_keys

MINIMAL = {"repo": "hiero/sdk-js", "workflows": {}}


def test_minimal_config_valid():
    cfg = RepoConfig.model_validate(MINIMAL)
    assert cfg.repo == "hiero/sdk-js"


def test_invalid_repo_format():
    with pytest.raises(ValidationError):
        RepoConfig.model_validate({"repo": "not-valid", "workflows": {}})


def test_defaults_applied():
    cfg = RepoConfig.model_validate(MINIMAL)
    assert cfg.workflows.onboarding.enabled is True
    assert cfg.workflows.onboarding.minimum_account_age_days == 0
    assert cfg.workflows.onboarding.max_concurrent_assignments is None
    assert cfg.workflows.issue_management.stale_issue_days == 60
    assert cfg.workflows.pr_health.enabled is True


def test_legacy_progression_config_remains_valid():
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/sdk",
            "workflows": {
                "progression": {
                    "requirements_for_junior_committer": {
                        "min_merged_prs": 3,
                        "min_reviews_given": 2,
                        "min_months_active": 1,
                    },
                    "requirements_for_committer": {
                        "min_merged_prs": 15,
                        "min_reviews_given": 10,
                        "min_months_active": 6,
                    },
                    "requirements_for_maintainer": {
                        "min_merged_prs": 50,
                        "min_reviews_given": 30,
                        "min_months_active": 12,
                    },
                }
            },
        }
    )

    roles = cfg.workflows.progression.roles

    assert roles.triager.min_merged_prs == 3
    assert roles.triager.min_reviews == 2
    assert roles.triager.min_active_days == 0

    assert roles.admin.min_merged_prs == 15
    assert roles.admin.min_reviews == 10
    assert roles.admin.min_active_days == 0

    assert roles.maintainer.min_merged_prs == 50
    assert roles.maintainer.min_reviews == 30
    assert roles.maintainer.min_active_days == 0


@pytest.mark.parametrize(
    "legacy_value",
    [
        50,
        "invalid",
        [],
        True,
    ],
)
def test_legacy_progression_requirement_must_be_a_mapping(legacy_value):
    with pytest.raises(TypeError, match="must be a mapping"):
        RepoConfig.model_validate(
            {
                "repo": "hiero/sdk",
                "workflows": {
                    "progression": {
                        "requirements_for_committer": legacy_value,
                    }
                },
            }
        )


def test_conflicting_legacy_triager_aliases_are_rejected():
    with pytest.raises(ValidationError, match="Multiple legacy progression fields"):
        RepoConfig.model_validate(
            {
                "repo": "hiero/sdk",
                "workflows": {
                    "progression": {
                        "requirements_for_junior_committer": {
                            "min_merged_prs": 10,
                            "min_reviews_given": 5,
                        },
                        "requirements_for_triager": {
                            "min_merged_prs": 50,
                            "min_reviews_given": 25,
                        },
                    }
                },
            }
        )


def test_explicit_role_configuration_takes_precedence_over_legacy_alias():
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/sdk",
            "workflows": {
                "progression": {
                    "roles": {
                        "triager": {
                            "min_merged_prs": 20,
                            "min_reviews": 10,
                            "min_active_days": 15,
                        }
                    },
                    "requirements_for_junior_committer": {
                        "min_merged_prs": 50,
                        "min_reviews_given": 25,
                    },
                }
            },
        }
    )

    triager = cfg.workflows.progression.roles.triager

    assert triager.min_merged_prs == 20
    assert triager.min_reviews == 10
    assert triager.min_active_days == 15


def test_legacy_progression_key_is_not_reported_as_unknown():
    unknown = find_unknown_keys(
        {
            "workflows": {
                "progression": {
                    "requirements_for_junior_committer": {
                        "min_merged_prs": 3,
                        "min_reviews_given": 2,
                        "min_months_active": 1,
                    },
                    "requirements_for_committer": {
                        "min_merged_prs": 15,
                        "min_reviews_given": 10,
                        "min_months_active": 6,
                    },
                    "requirements_for_maintainer": {
                        "min_merged_prs": 50,
                        "min_reviews_given": 30,
                        "min_months_active": 12,
                    },
                },
            },
        },
        RepoConfig,
    )

    assert unknown == []


def test_unknown_nested_key_inside_legacy_progression_config_is_reported():
    unknown = find_unknown_keys(
        {
            "workflows": {
                "progression": {
                    "requirements_for_junior_committer": {
                        "min_merged_prs": 3,
                        "min_reviews_given": 2,
                        "unexpected_requirement": 10,
                    },
                },
            },
        },
        RepoConfig,
    )

    assert unknown == [
        (
            "workflows.progression.requirements_for_junior_committer."
            "unexpected_requirement"
        )
    ]


@pytest.mark.parametrize(
    "milestones",
    [
        [{"at": 0, "message": "First"}],
        [{"at": 5, "message": "One"}, {"at": 5, "message": "Two"}],
        [{"at": 5, "message": " "}],
        [{"at": 5, "message": "{unknown}"}],
        [{"at": 5, "message": "{author!r}"}],
    ],
)
def test_invalid_configured_merge_milestones(milestones):
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/sdk-js",
                "workflows": {"progression": {"milestones": milestones}},
            }
        )


def test_max_concurrent_assignments_validation():
    unlimited = RepoConfig.model_validate(
        {
            "repo": "hiero/x",
            "workflows": {
                "onboarding": {
                    "max_concurrent_assignments": None,
                }
            },
        }
    )
    assert unlimited.workflows.onboarding.max_concurrent_assignments is None

    limited = RepoConfig.model_validate(
        {
            "repo": "hiero/x",
            "workflows": {
                "onboarding": {
                    "max_concurrent_assignments": 5,
                }
            },
        }
    )
    assert limited.workflows.onboarding.max_concurrent_assignments == 5

    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/x",
                "workflows": {
                    "onboarding": {
                        "max_concurrent_assignments": 0,
                    }
                },
            }
        )


def test_ai_review_defaults():
    cfg = RepoConfig.model_validate(MINIMAL).workflows.pull_request.ai_review

    assert cfg.enabled is False
    assert cfg.model == "claude-sonnet-4-20250514"
    assert cfg.max_comments == 5
    assert cfg.focus_areas == ["security", "logic"]
    assert cfg.provider == "auto"
    assert cfg.max_retries == 2
    assert cfg.timeout_seconds == 60


@pytest.mark.parametrize("provider", ["auto", "anthropic", "openai", "ollama"])
def test_ai_review_provider_values(provider):
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/x",
            "workflows": {
                "pull_request": {
                    "ai_review": {
                        "provider": provider,
                    }
                }
            },
        }
    )

    assert cfg.workflows.pull_request.ai_review.provider == provider


def test_ai_review_provider_rejects_unknown_value():
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/x",
                "workflows": {
                    "pull_request": {
                        "ai_review": {
                            "provider": "unknown",
                        }
                    }
                },
            }
        )


@pytest.mark.parametrize("max_retries", [0, 1, 2, 5])
def test_ai_review_max_retries_accepts_valid_values(max_retries):
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/x",
            "workflows": {
                "pull_request": {
                    "ai_review": {
                        "max_retries": max_retries,
                    }
                }
            },
        }
    )

    assert cfg.workflows.pull_request.ai_review.max_retries == max_retries


@pytest.mark.parametrize("max_retries", [-1, 6])
def test_ai_review_max_retries_rejects_out_of_range_values(max_retries):
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/x",
                "workflows": {
                    "pull_request": {
                        "ai_review": {
                            "max_retries": max_retries,
                        }
                    }
                },
            }
        )


@pytest.mark.parametrize("timeout_seconds", [5, 60, 600])
def test_ai_review_timeout_accepts_valid_values(timeout_seconds):
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/x",
            "workflows": {
                "pull_request": {
                    "ai_review": {
                        "timeout_seconds": timeout_seconds,
                    }
                }
            },
        }
    )

    assert cfg.workflows.pull_request.ai_review.timeout_seconds == timeout_seconds


@pytest.mark.parametrize("timeout_seconds", [4, 601])
def test_ai_review_timeout_rejects_out_of_range_values(timeout_seconds):
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/x",
                "workflows": {
                    "pull_request": {
                        "ai_review": {
                            "timeout_seconds": timeout_seconds,
                        }
                    }
                },
            }
        )


def test_ai_review_max_comments_capped():
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/x",
                "workflows": {"pull_request": {"ai_review": {"max_comments": 999}}},
            }
        )


def test_invalid_ai_focus_area():
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/x",
                "workflows": {
                    "pull_request": {"ai_review": {"focus_areas": ["invalid"]}}
                },
            }
        )


def test_close_stale_period_can_exceed_stale_threshold():
    """The close period is additional time after an issue becomes stale."""
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/x",
            "workflows": {
                "issue_management": {
                    "stale_issue_days": 7,
                    "close_stale_after_days": 60,
                }
            },
        }
    )
    assert cfg.workflows.issue_management.close_stale_after_days == 60


def test_mentor_strategy_validated():
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/x",
                "workflows": {"onboarding": {"mentor_assignment_strategy": "magic"}},
            }
        )


def test_full_valid_config():
    data = {
        "repo": "hiero/sdk-ts",
        "workflows": {
            "onboarding": {
                "enabled": True,
                "minimum_account_age_days": 30,
                "auto_assign_mentor": True,
                "mentor_assignment_strategy": "round-robin",
                "onboarding_checklist": ["Read CONTRIBUTING.md"],
            },
            "pull_request": {
                "enabled": True,
                "ai_review": {
                    "enabled": True,
                    "max_comments": 8,
                    "focus_areas": ["security", "tests"],
                },
                "quality_gates": {
                    "require_dco": True,
                    "require_tests": True,
                },
                "reviewer_recommendation": True,
            },
            "progression": {
                "requirements_for_triager": {
                    "min_merged_prs": 10,
                    "min_reviews_given": 20,
                    "min_active_days": 30,
                },
                "requirements_for_committer": {
                    "min_merged_prs": 20,
                    "min_reviews_given": 30,
                    "min_active_days": 60,
                },
                "requirements_for_maintainer": {
                    "min_merged_prs": 100,
                    "min_reviews_given": 150,
                    "min_active_days": 90,
                },
            },
            "issue_management": {
                "stale_issue_days": 90,
                "close_stale_after_days": 14,
                "label_escalation_rules": [
                    {
                        "label": "security",
                        "notify_team": "sec-team",
                    }
                ],
            },
        },
        "teams": {
            "mentors": "mentors",
        },
    }
    cfg = RepoConfig.model_validate(data)
    assert cfg.workflows.pull_request.ai_review.max_comments == 8
    assert len(cfg.workflows.issue_management.label_escalation_rules) == 1


def test_issue_management_is_opt_in():
    cfg = RepoConfig.model_validate(MINIMAL)

    assert cfg.workflows.issue_management.enabled is False


def test_issue_management_can_be_enabled():
    cfg = RepoConfig.model_validate(
        {"repo": "hiero/sdk-js", "workflows": {"issue_management": {"enabled": True}}}
    )

    assert cfg.workflows.issue_management.enabled is True


def _health_config(**settings):
    return RepoConfig.model_validate(
        {"repo": "hiero/sdk-js", "workflows": {"pr_health": settings}}
    ).workflows.pr_health


def test_legacy_score_weights_and_thresholds_still_load():
    cfg = _health_config(
        score_weights={"has_tests": 0.5, "has_description": 0.25, "has_test": 9.0},
        comment_threshold=53,
        label_healthy_above=81,
    )
    assert cfg.comment_below == 53
    assert cfg.healthy_at_or_above == 81
    assert {name: signal.weight for name, signal in cfg.signals if signal.enabled} == {
        "tests": 0.5
    }


def test_default_signal_weights():
    cfg = _health_config()
    assert {name: signal.weight for name, signal in cfg.signals} == {
        "tests": 0.30,
        "ci_passing": 0.30,
        "dco": 0.20,
        "linked_issue": 0.20,
    }


def test_canonical_signal_settings_override_legacy_values():
    cfg = _health_config(
        signals={"tests": {"enabled": False}, "ci_passing": {"weight": 0.8}},
        score_weights={"has_tests": 1},
        comment_below=45,
        comment_threshold=30,
    )
    assert cfg.signals.tests.enabled is False
    assert cfg.signals.tests.weight == 0.30
    assert cfg.signals.ci_passing.weight == 0.8
    assert cfg.signals.dco.enabled and cfg.signals.linked_issue.enabled
    assert cfg.comment_below == 45


@pytest.mark.parametrize("weights", [{"has_tests": -1.0}, {"has_test": 1.0}, {}])
def test_unusable_score_weights_are_rejected(weights):
    with pytest.raises(ValidationError):
        _health_config(score_weights=weights)


@pytest.mark.parametrize("weight", [-1, float("inf"), float("nan")])
def test_invalid_current_signal_weight_is_rejected(weight):
    with pytest.raises(ValidationError):
        _health_config(signals={"tests": {"weight": weight}})


@pytest.mark.parametrize("pattern", ["[", "a" * 201])
def test_unusable_branch_pattern_is_rejected(pattern):
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {
                "repo": "hiero/sdk-js",
                "workflows": {
                    "pull_request": {
                        "quality_gates": {"allowed_branch_pattern": pattern}
                    }
                },
            }
        )


def test_valid_branch_pattern_is_accepted():
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/sdk-js",
            "workflows": {
                "pull_request": {
                    "quality_gates": {"allowed_branch_pattern": "^(feat|fix)/"}
                }
            },
        }
    )

    assert (
        cfg.workflows.pull_request.quality_gates.allowed_branch_pattern
        == "^(feat|fix)/"
    )


def test_find_unknown_keys_reports_typos_at_every_level():
    data = {
        "repo": "hiero/sdk-js",
        "workflow": {},
        "workflows": {
            "pull_request": {"quality_gate": {"require_dco": False}},
            "issue_management": {
                "label_escalation_rules": [
                    {"label": "x", "notify_team": "t", "oops": 1}
                ]
            },
        },
    }

    assert sorted(find_unknown_keys(data, RepoConfig)) == [
        "workflow",
        "workflows.issue_management.label_escalation_rules[0].oops",
        "workflows.pull_request.quality_gate",
    ]


def test_find_unknown_keys_is_empty_for_a_valid_config():
    assert find_unknown_keys(MINIMAL, RepoConfig) == []


@pytest.mark.parametrize("path", ["templates/hiero-bot.yml", ".github/hiero-bot.yml"])
def test_shipped_configs_use_only_known_keys(path):
    import yaml

    root = pathlib.Path(__file__).resolve().parents[2]
    data = yaml.safe_load((root / path).read_text(encoding="utf-8"))

    assert find_unknown_keys(data, RepoConfig) == []

    config = RepoConfig.model_validate(data)

    assert config.workflows.reviewer_assignment.notify_comment == "off"
    assert config.workflows.pull_request.conflict_label.enabled is False


def test_every_schema_field_has_a_runtime_reader():
    """Check schema field paths against configuration-derived runtime reads."""
    root = pathlib.Path(__file__).resolve().parents[2]
    app_root = root / "app"
    schema_path = app_root / "config" / "schema.py"
    runtime_paths = set()

    def config_path(node, aliases):
        """Return a dotted path only when an expression derives from config."""
        if isinstance(node, ast.Name):
            return aliases.get(node.id)

        if isinstance(node, ast.Subscript) and (
            isinstance(node.value, ast.Name)
            and node.value.id == "ctx"
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "config"
        ):
            return ""

        if isinstance(node, ast.Attribute):
            parent = config_path(node.value, aliases)
            if parent is not None:
                return f"{parent}.{node.attr}" if parent else node.attr

        return None

    for path in app_root.rglob("*.py"):
        if path == schema_path:
            continue

        tree = ast.parse(path.read_text(encoding="utf-8"))

        # The renderer looks up messages dynamically from literal template keys.
        for call in ast.walk(tree):
            if (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "render"
                and call.args
                and isinstance(call.args[0], ast.Constant)
                and any(kw.arg == "overrides" for kw in call.keywords)
            ):
                runtime_paths.add(f"messages.{call.args[0].value}")

        scopes = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]

        for scope in scopes:
            aliases = {}

            for _ in range(len(scope.body) + 1):
                changed = False

                for node in ast.walk(scope):
                    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                        continue

                    value = node.value
                    if value is None:
                        continue

                    resolved = config_path(value, aliases)
                    if resolved is None:
                        continue

                    targets = (
                        node.targets if isinstance(node, ast.Assign) else [node.target]
                    )

                    for target in targets:
                        if not isinstance(target, ast.Name):
                            continue

                        existing = aliases.get(target.id)

                        if existing is None:
                            aliases[target.id] = resolved
                            changed = True
                        elif existing != resolved:
                            continue

                if not changed:
                    break

            for node in ast.walk(scope):
                resolved = config_path(node, aliases)
                if resolved:
                    runtime_paths.add(resolved)

    def nested_models(annotation):
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return {annotation}

        models = set()
        for argument in get_args(annotation):
            models.update(nested_models(argument))
        return models

    def collect_field_paths(model, prefix="", seen=None):
        if seen is None:
            seen = set()

        if model in seen:
            return set()

        seen = {*seen, model}
        paths = set()

        for name, field in model.model_fields.items():
            field_path = f"{prefix}.{name}" if prefix else name
            paths.add(field_path)

            for nested_model in nested_models(field.annotation):
                paths.update(collect_field_paths(nested_model, field_path, seen))

        return paths

    schema_paths = collect_field_paths(RepoConfig)

    indirect_reader_contracts = {
        "workflows.progression.celebrate_milestones": [
            (
                "app/workflows/milestone_notices.py",
                None,
                "deliver_milestone",
                "cfg.celebrate_milestones",
            ),
        ],
        "workflows.progression.milestone_thresholds": [
            (
                "app/workflows/milestone_notices.py",
                None,
                "_expand_crossings",
                "cfg.milestone_thresholds",
            ),
            (
                "app/workflows/milestone_notices.py",
                None,
                "_qualify",
                "cfg.milestone_thresholds",
            ),
        ],
        "workflows.progression.milestones": [
            (
                "app/workflows/milestone_notices.py",
                None,
                "_expand_crossings",
                "cfg.milestones",
            ),
        ],
        "workflows.progression.milestones.at": [
            (
                "app/workflows/milestone_notices.py",
                None,
                "_expand_crossings",
                "milestone.at",
            ),
        ],
        "workflows.progression.milestones.message": [
            (
                "app/workflows/milestone_notices.py",
                None,
                "_expand_crossings",
                "milestone.message",
            ),
        ],
        "labels.stale": [
            ("app/config/schema.py", "RepoConfig", "stale_label", "self.labels.stale"),
        ],
        "labels.difficulty_intermediate": [
            (
                "app/config/schema.py",
                "RepoConfig",
                "intermediate_label",
                "self.labels.difficulty_intermediate",
            ),
        ],
        "labels.mentor_team": [
            (
                "app/config/schema.py",
                "RepoConfig",
                "mentor_team",
                "self.labels.mentor_team",
            ),
        ],
        "difficulty_labels.intermediate": [
            (
                "app/config/schema.py",
                "RepoConfig",
                "intermediate_label",
                "self.difficulty_labels.intermediate",
            ),
        ],
        "teams.mentors": [
            ("app/config/schema.py", "RepoConfig", "mentor_team", "self.teams.mentors"),
        ],
        "workflows.issue_management.close_stale_after_days": [
            (
                "app/workflows/issuemanagement.py",
                "IssueManagementWorkflow",
                "_decide",
                "cfg.close_stale_after_days",
            ),
        ],
        "workflows.issue_management.exempt_labels": [
            (
                "app/workflows/issuemanagement.py",
                "IssueManagementWorkflow",
                "_decide",
                "cfg.exempt_labels",
            ),
        ],
        "workflows.issue_management.stale_label": [
            (
                "app/workflows/issuemanagement.py",
                "IssueManagementWorkflow",
                "_decide",
                'ctx["config"].stale_label',
            ),
        ],
        "workflows.issue_management.label_escalation_rules.label": [
            (
                "app/workflows/issuemanagement.py",
                "IssueManagementWorkflow",
                "handle_label_escalation",
                "r.label",
            ),
        ],
        "workflows.issue_management.label_escalation_rules.notify_team": [
            (
                "app/workflows/issuemanagement.py",
                "IssueManagementWorkflow",
                "handle_label_escalation",
                "rule.notify_team",
            ),
        ],
        "workflows.onboarding.cla_document_url": [
            (
                "app/workflows/onboarding.py",
                "OnboardingWorkflow",
                "_cla_notice",
                "cfg.cla_document_url",
            ),
        ],
        "workflows.onboarding.onboarding_checklist": [
            (
                "app/workflows/onboarding.py",
                "OnboardingWorkflow",
                "_build_welcome",
                "cfg.onboarding_checklist",
            ),
        ],
        "workflows.onboarding.welcome_message": [
            (
                "app/workflows/onboarding.py",
                "OnboardingWorkflow",
                "_build_welcome",
                "cfg.welcome_message",
            ),
        ],
        "workflows.progression.roles.triager.min_merged_prs": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_merged_prs",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_merged_prs",
            ),
        ],
        "workflows.progression.roles.triager.min_reviews": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_reviews",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_reviews",
            ),
        ],
        "workflows.progression.roles.triager.min_active_days": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_active_days",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_active_days",
            ),
        ],
        "workflows.progression.roles.admin.min_merged_prs": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_merged_prs",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_merged_prs",
            ),
        ],
        "workflows.progression.roles.admin.min_reviews": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_reviews",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_reviews",
            ),
        ],
        "workflows.progression.roles.admin.min_active_days": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_active_days",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_active_days",
            ),
        ],
        "workflows.progression.roles.maintainer.min_merged_prs": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_merged_prs",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_merged_prs",
            ),
        ],
        "workflows.progression.roles.maintainer.min_reviews": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_reviews",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_reviews",
            ),
        ],
        "workflows.progression.roles.maintainer.min_active_days": [
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_check_eligibility",
                "reqs.min_active_days",
            ),
            (
                "app/workflows/progression.py",
                "ProgressionWorkflow",
                "_build_full_report",
                "reqs.min_active_days",
            ),
        ],
        "workflows.pull_request.ai_review.focus_areas": [
            ("app/ai/reviewer.py", "AIReviewer", "_build_prompt", "cfg.focus_areas"),
        ],
        "workflows.pull_request.ai_review.max_retries": [
            (
                "app/ai/reviewer.py",
                "AIReviewer",
                "_complete_with_retries",
                'getattr(cfg, "max_retries", 2)',
            ),
        ],
        "workflows.pull_request.ai_review.model": [
            ("app/ai/reviewer.py", "AIReviewer", "review", "cfg.model"),
        ],
        "workflows.pull_request.ai_review.provider": [
            (
                "app/ai/reviewer.py",
                "AIReviewer",
                "_get_backend",
                'getattr(cfg, "provider", "auto")',
            ),
        ],
        "workflows.pull_request.ai_review.timeout_seconds": [
            (
                "app/ai/reviewer.py",
                "AIReviewer",
                "review",
                'getattr(cfg, "timeout_seconds", 60)',
            ),
        ],
    }

    # PR health walks the signal model and reads these options for every signal.
    for signal_name in ("tests", "ci_passing", "dco", "linked_issue"):
        path = f"workflows.pr_health.signals.{signal_name}"
        method = ("app/workflows/prhealth.py", "PRHealthWorkflow", "score_pr")
        indirect_reader_contracts[path] = [(*method, "cfg.signals")]
        indirect_reader_contracts[f"{path}.enabled"] = [(*method, "signal.enabled")]
        indirect_reader_contracts[f"{path}.weight"] = [(*method, "signal.weight")]

    # These configuration keys reserve names for workflows that do not yet apply them.
    schema_only_fields = {
        "repo",
        "labels.size_s",
        "labels.size_m",
        "labels.size_l",
        "labels.size_xl",
        "labels.difficulty_beginner",
        "labels.difficulty_advanced",
        # Generic alternatives without posting paths, and the separate milestone workflow.
        "messages.assign_denied",
        "messages.unassigned",
        "messages.issue_closed_stale",
        "messages.milestone",
    }
    source_trees = {}

    def find_method(tree, class_name, method_name):
        if class_name is None:
            return next(
                (
                    node
                    for node in tree.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == method_name
                ),
                None,
            )

        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or node.name != class_name:
                continue

            for child in node.body:
                if (
                    isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and child.name == method_name
                ):
                    return child

        return None

    def has_expression(function, expression):
        expected = ast.dump(ast.parse(expression, mode="eval").body)

        return any(ast.dump(node) == expected for node in ast.walk(function))

    def has_role_requirements(function, role, method_name):
        expected_lookup = ast.dump(
            ast.parse(
                "getattr(cfg.roles, role)",
                mode="eval",
            ).body
        )

        has_dynamic_lookup = any(
            isinstance(node, ast.Call) and ast.dump(node) == expected_lookup
            for node in ast.walk(function)
        )

        if not has_dynamic_lookup:
            return False

        if method_name == "_check_eligibility":
            return any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "reversed"
                and len(node.args) == 1
                and ast.dump(node.args[0])
                == ast.dump(ast.parse("ROLE_ORDER", mode="eval").body)
                for node in ast.walk(function)
            )

        if method_name == "_build_full_report":
            return any(
                isinstance(node, ast.GeneratorExp)
                and node.generators
                and isinstance(node.generators[0].iter, ast.Name)
                and node.generators[0].iter.id == "ROLE_ORDER"
                for node in ast.walk(function)
            )

        return False

    for field_path, contracts in indirect_reader_contracts.items():
        for source_file, class_name, method_name, expression in contracts:
            if source_file not in source_trees:
                source_path = root / source_file
                source_trees[source_file] = ast.parse(
                    source_path.read_text(encoding="utf-8")
                )

            function = find_method(
                source_trees[source_file],
                class_name,
                method_name,
            )

            assert function is not None, (
                f"Reader method {class_name}.{method_name} for "
                f"{field_path!r} was not found in {source_file!r}"
            )
            assert has_expression(function, expression), (
                f"Expected {expression!r} in "
                f"{class_name}.{method_name} for {field_path!r}"
            )

    progression_tree = source_trees.get("app/workflows/progression.py")
    assert progression_tree is not None

    for role in ("triager", "admin", "maintainer"):
        for method_name in ("_check_eligibility", "_build_full_report"):
            function = find_method(
                progression_tree,
                "ProgressionWorkflow",
                method_name,
            )

            assert function is not None
            assert has_role_requirements(function, role, method_name), (
                f"{method_name} does not associate {role!r} with cfg.roles.{role}"
            )

    for path in tuple(indirect_reader_contracts):
        parts = path.split(".")
        runtime_paths.update(".".join(parts[:index]) for index in range(1, len(parts)))

    for path in tuple(runtime_paths):
        parts = path.split(".")
        runtime_paths.update(".".join(parts[:index]) for index in range(1, len(parts)))

    unused = sorted(
        schema_paths
        - runtime_paths
        - set(indirect_reader_contracts)
        - {"teams", "difficulty_labels"}
        - schema_only_fields
    )

    assert unused == [], (
        f"Schema fields without detected configuration readers: {unused}"
    )


@pytest.mark.parametrize(
    "field",
    ["stale_issue_days", "close_stale_after_days", "auto_unassign_inactive_days"],
)
@pytest.mark.parametrize("value", [0, -1, "soon", None, 1.5])
def test_lifecycle_thresholds_reject_unusable_values(field, value):
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(
            {"repo": "hiero/x", "workflows": {"issue_management": {field: value}}}
        )


@pytest.mark.parametrize("value", [1, 365, 100_000])
def test_lifecycle_thresholds_accept_boundary_values(value):
    cfg = RepoConfig.model_validate(
        {
            "repo": "hiero/x",
            "workflows": {
                "issue_management": {
                    "stale_issue_days": value,
                    "close_stale_after_days": value,
                    "auto_unassign_inactive_days": value,
                }
            },
        }
    )
    assert cfg.workflows.issue_management.stale_issue_days == value


def test_config_without_lifecycle_settings_keeps_the_documented_defaults():
    cfg = RepoConfig.model_validate({"repo": "hiero/x", "workflows": {}})
    im = cfg.workflows.issue_management
    assert (im.enabled, im.stale_issue_days, im.close_stale_after_days) == (
        False,
        60,
        7,
    )
    assert im.auto_unassign_inactive_days == 14
    assert im.count_bot_comments_as_activity is False


def test_configured_labels_take_precedence_over_legacy_settings():
    old = {
        "repo": "hiero/x",
        "teams": {"mentors": "old-mentors"},
        "difficulty_labels": {"intermediate": "old-level"},
        "workflows": {"issue_management": {"stale_label": "old-stale"}},
    }
    legacy = RepoConfig.model_validate(old)
    assert (legacy.mentor_team, legacy.intermediate_label, legacy.stale_label) == (
        "old-mentors",
        "old-level",
        "old-stale",
    )

    config = RepoConfig.model_validate(
        {
            **old,
            "branding": {"name": "Example"},
            "labels": {
                "mentor_team": "new-mentors",
                "difficulty_intermediate": "new-level",
                "stale": "stale",
                "quality_passed": "checks-ready",
            },
        }
    )
    assert config.branding.name == "Example"
    assert config.labels.quality_passed == "checks-ready"
    assert (config.mentor_team, config.intermediate_label, config.stale_label) == (
        "new-mentors",
        "new-level",
        "stale",
    )
