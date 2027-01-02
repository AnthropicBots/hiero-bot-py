# app/config/schema.py

from __future__ import annotations

from string import Formatter
from typing import Annotated, Literal, get_args

from pydantic import (
    AliasChoices,
    BaseModel,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from app.messaging.renderer import default_template
from app.utils.logger import get_logger
from app.utils.pr_checks import TEST_FILE_PATTERNS
from app.utils.safe_regex import validate_pattern

log = get_logger("config.schema")

# Literal Types
FocusArea = Literal["security", "performance", "style", "logic", "tests"]
AIProvider = Literal["auto", "anthropic", "openai", "ollama"]
MentorStrategy = Literal["round-robin", "least-busy", "expertise-match"]
ReviewerAssignmentStrategy = Literal["round-robin", "random"]
ReviewerNotifyComment = Literal["off", "mention"]
Verdict = Literal["approve", "request_changes", "comment"]


# Role Requirements
class RoleRequirements(BaseModel):
    min_merged_prs: int = Field(ge=0)
    min_reviews: int = Field(ge=0)
    min_active_days: int = Field(default=0, ge=0)


class RoleThresholds(BaseModel):
    triager: RoleRequirements = Field(
        default_factory=lambda: RoleRequirements(
            min_merged_prs=50,
            min_reviews=25,
            min_active_days=30,
        )
    )
    admin: RoleRequirements = Field(
        default_factory=lambda: RoleRequirements(
            min_merged_prs=70,
            min_reviews=50,
            min_active_days=60,
        )
    )
    maintainer: RoleRequirements = Field(
        default_factory=lambda: RoleRequirements(
            min_merged_prs=100,
            min_reviews=50,
            min_active_days=90,
        )
    )


# Onboarding
class OnboardingConfig(BaseModel):
    enabled: bool = True

    # When true, heuristic bot-login detection runs on top of GitHub's own
    # account type, catching bots that present as `type: User`. When false only
    # accounts GitHub reports as `type: Bot` are skipped.
    check_human_contributors: bool = True

    # Gate `/assign` on the contributor appearing in the repo's CLA signature
    # file. Fails closed: an unreadable or missing signature file blocks
    # assignment rather than waving it through.
    require_signed_cla: bool = False
    cla_signatures_file: str = ".github/cla-signatures.json"
    cla_document_url: str | None = None

    # Post the welcome comment only for genuine first-time contributors.
    welcome_first_time_only: bool = True

    minimum_account_age_days: int = Field(default=0, ge=0)
    minimum_public_contributions: int = Field(default=0, ge=0)
    # Maximum number of open issues a contributor can hold in this repository.
    # Set to null to disable the limit.
    max_concurrent_assignments: int | None = Field(default=None, ge=1)
    auto_assign_mentor: bool = False
    mentor_assignment_strategy: MentorStrategy = "round-robin"
    welcome_message: str | None = None
    onboarding_checklist: list[str] = []


# Pull Request - AI Review
class AIReviewConfig(BaseModel):
    enabled: bool = False
    model: str = "claude-sonnet-4-20250514"
    max_comments: int = Field(default=5, ge=1, le=20)
    focus_areas: list[FocusArea] = ["security", "logic"]

    # Which model backend answers. "auto" picks the first configured backend
    # in the registry order; naming one explicitly fails loudly if it is not
    # configured, rather than quietly reviewing with a different model.
    provider: AIProvider = "auto"

    # Retries apply to transient backend failures only — a missing API key is
    # never retried.
    max_retries: int = Field(default=2, ge=0, le=5)

    # Maximum time allowed for each backend request.
    timeout_seconds: int = Field(default=60, ge=5, le=600)


# Quality Gates
class QualityGatesConfig(BaseModel):
    require_tests: bool = True
    test_file_patterns: list[str] = Field(
        default_factory=lambda: list(TEST_FILE_PATTERNS)
    )
    require_dco: bool = True
    require_gpg_signature: bool = False
    max_files_changed: int | None = Field(default=None, gt=0)
    require_changelog_entry: bool = False
    require_linked_issue: bool = False
    allowed_branch_pattern: str | None = None

    # Matched against branch names chosen by PR authors on the event loop
    # shared by every repository, so reject what cannot be matched safely.
    @field_validator("allowed_branch_pattern")
    @classmethod
    def _branch_pattern_must_be_usable(
        cls,
        pattern: str | None,
    ) -> str | None:
        return None if pattern is None else validate_pattern(pattern)


# Pull Request Configuration
class ConflictLabelConfig(BaseModel):
    enabled: bool = False


class PullRequestConfig(BaseModel):
    enabled: bool = True
    ai_review: AIReviewConfig = Field(default_factory=AIReviewConfig)
    quality_gates: QualityGatesConfig = Field(default_factory=QualityGatesConfig)
    auto_label: bool = True
    reviewer_recommendation: bool = True  # NEW
    conflict_label: ConflictLabelConfig = Field(default_factory=ConflictLabelConfig)


# Progression
class MergeMilestone(BaseModel):
    at: int = Field(gt=0)
    message: str = Field(min_length=1)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Milestone messages cannot be blank")
        for _, field, spec, conversion in Formatter().parse(value):
            if field is not None and (
                field not in {"author", "merged_prs"} or spec or conversion
            ):
                raise ValueError(
                    "Use only the {author} and {merged_prs} milestone placeholders"
                )
        return value


_LEGACY_PROGRESSION_ROLE_FIELDS = {
    "requirements_for_junior_committer": "triager",
    "requirements_for_triager": "triager",
    "requirements_for_committer": "admin",
    "requirements_for_maintainer": "maintainer",
}


class ProgressionConfig(BaseModel):
    enabled: bool = True
    recommend_issues_after_merge: bool = True
    recommendation_count: int = Field(default=3, ge=1, le=10)

    roles: RoleThresholds = Field(default_factory=RoleThresholds)

    celebrate_milestones: bool = True
    milestone_thresholds: list[Annotated[int, Field(gt=0)]] = Field(
        default_factory=lambda: [1, 5, 10, 25, 50],
    )
    milestones: list[MergeMilestone] | None = None

    @field_validator("milestones")
    @classmethod
    def unique_milestones(
        cls,
        milestones: list[MergeMilestone] | None,
    ) -> list[MergeMilestone] | None:
        if milestones is not None and len({entry.at for entry in milestones}) != len(
            milestones
        ):
            raise ValueError("Merge milestone thresholds must be unique")
        return milestones

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_role_requirements(cls, value):
        if not isinstance(value, dict):
            return value

        data = dict(value)
        raw_roles = data.get("roles", {})

        if isinstance(raw_roles, RoleThresholds):
            roles = raw_roles.model_dump()
        elif isinstance(raw_roles, dict):
            roles = dict(raw_roles)
        else:
            raise TypeError("roles must be a mapping when provided")

        legacy_values = {}

        for legacy_field, role in _LEGACY_PROGRESSION_ROLE_FIELDS.items():
            if legacy_field not in data:
                continue

            legacy = data.pop(legacy_field)

            # Explicit modern configuration always takes precedence.
            if role in roles:
                log.warning(
                    "Ignoring deprecated %s because roles.%s is configured",
                    legacy_field,
                    role,
                )
                continue

            if role in legacy_values:
                previous_field = legacy_values[role][0]
                raise ValueError(
                    "Multiple legacy progression fields "
                    f"({previous_field}, {legacy_field}) map to roles.{role}"
                )

            if not isinstance(legacy, dict):
                raise TypeError(
                    f"{legacy_field} must be a mapping when provided"
                )

            legacy_values[role] = (legacy_field, dict(legacy))

        for role, (_, requirements) in legacy_values.items():
            if "min_reviews_given" in requirements:
                requirements.setdefault(
                    "min_reviews",
                    requirements.pop("min_reviews_given"),
                )
                requirements.pop("min_reviews_given", None)

            # The former tenure metric is no longer part of eligibility.
            requirements.pop("min_months_active", None)

            roles[role] = requirements

        if roles:
            data["roles"] = roles

        return data


_LEGACY_FIELD_ALIASES: dict[type[BaseModel], dict[str, str]] = {}


# Issue Management
class LabelEscalationRule(BaseModel):
    label: str
    notify_team: str


class IssueManagementConfig(BaseModel):
    # Opt-in: this workflow closes issues and unassigns people, so a config file
    # that never mentions it must not switch it on.
    enabled: bool = False
    stale_issue_days: int = Field(default=60, gt=0)
    close_stale_after_days: int = Field(default=7, gt=0)
    stale_label: str = "stale"
    exempt_labels: list[str] = ["pinned", "security", "in-progress"]
    auto_unassign_inactive_days: int = Field(default=14, gt=0)

    # Other bots (CI, Dependabot, etc.) do not count as genuine issue activity
    # by default. Repositories can opt in if they want bot comments to reset
    # inactivity timers.
    count_bot_comments_as_activity: bool = False

    label_escalation_rules: list[LabelEscalationRule] = []


# PR Health
class HealthSignalConfig(BaseModel):
    weight: float = Field(ge=0, allow_inf_nan=False)
    enabled: bool = True


class HealthTestsConfig(HealthSignalConfig):
    weight: float = Field(default=0.30, ge=0, allow_inf_nan=False)
    test_file_patterns: list[str] | None = None
    skip_when_only: list[str] = ["docs/**", "**/*.md", "**/*.rst", "**/*.adoc"]


class HealthCISignalConfig(HealthSignalConfig):
    weight: float = Field(default=0.30, ge=0, allow_inf_nan=False)


class HealthQualitySignalConfig(HealthSignalConfig):
    weight: float = Field(default=0.20, ge=0, allow_inf_nan=False)


class HealthSignalsConfig(BaseModel):
    tests: HealthTestsConfig = Field(default_factory=HealthTestsConfig)
    ci_passing: HealthCISignalConfig = Field(default_factory=HealthCISignalConfig)
    dco: HealthQualitySignalConfig = Field(default_factory=HealthQualitySignalConfig)
    linked_issue: HealthQualitySignalConfig = Field(
        default_factory=HealthQualitySignalConfig
    )


_LEGACY_HEALTH_SIGNALS = {
    "has_tests": "tests",
    "ci_passing": "ci_passing",
    "dco_signed": "dco",
    "has_linked_issue": "linked_issue",
}


class PRHealthConfig(BaseModel):
    enabled: bool = True
    signals: HealthSignalsConfig = Field(default_factory=HealthSignalsConfig)
    comment_below: int = Field(
        default=60,
        ge=0,
        le=100,
        validation_alias=AliasChoices("comment_below", "comment_threshold"),
    )
    healthy_at_or_above: int = Field(
        default=75,
        ge=0,
        le=100,
        validation_alias=AliasChoices("healthy_at_or_above", "label_healthy_above"),
    )

    @model_validator(mode="before")
    @classmethod
    def _convert_legacy_weights(cls, data: object) -> object:
        if (
            not isinstance(data, dict)
            or "score_weights" not in data
            or "signals" in data
        ):
            return data

        weights = TypeAdapter(dict[str, float]).validate_python(data["score_weights"])

        dropped = sorted(set(weights) - _LEGACY_HEALTH_SIGNALS.keys())
        if dropped:
            log.warning(
                "Ignoring retired or unknown pr_health.score_weights keys: %s", dropped
            )
        signals: dict[str, dict] = {}
        for old, new in _LEGACY_HEALTH_SIGNALS.items():
            if old in weights:
                signals[new] = {"weight": weights[old]}
            else:
                signals[new] = {"weight": 0, "enabled": False}
        parsed = HealthSignalsConfig.model_validate(signals)
        if not any(getattr(parsed, name).weight > 0 for name in signals):
            raise ValueError(
                "score_weights needs at least one supported signal with a positive weight"
            )
        return {**data, "signals": parsed}


class PrSizeBuckets(BaseModel):
    s: int = Field(default=49, ge=0)
    m: int = Field(default=199, ge=0)
    l: int = Field(default=499, ge=0)

    @model_validator(mode="after")
    def _increasing_limits(self) -> PrSizeBuckets:
        if not self.s < self.m < self.l:
            raise ValueError("PR size bucket limits must increase from S to M to L")
        return self


class PrSizeConfig(BaseModel):
    enabled: bool = False
    measure: Literal["total"] = "total"
    buckets: PrSizeBuckets = Field(default_factory=PrSizeBuckets)
    ignore_paths: list[str] = Field(default_factory=list)


# Reviewer Assignment
class ReviewerAssignmentConfig(BaseModel):
    enabled: bool = False
    availability_file: str = ".github/reviewers.yml"
    reviewers_count: int = Field(default=1, ge=1)
    strategy: ReviewerAssignmentStrategy = "round-robin"
    exclude_pr_author: bool = True
    fallback_to_all_if_none_available: bool = True
    notify_comment: ReviewerNotifyComment = "off"


# Teams and Labels
class BrandingConfig(BaseModel):
    name: str = "this project"


class LabelsConfig(BaseModel):
    health_healthy: str = "health: 💚 healthy"
    health_needs_work: str = "health: 🔧 needs work"
    quality_passed: str = "quality: ✅ passed"
    quality_failed: str = "quality: ❌ needs work"
    size_s: str = "size: S"
    size_m: str = "size: M"
    size_l: str = "size: L"
    size_xl: str = "size: XL"
    conflict: str = "conflict"
    stale: str = "stale"
    difficulty_beginner: str = "beginner"
    difficulty_intermediate: str = "intermediate"
    difficulty_advanced: str = "advanced"
    mentor_team: str = "mentors"


class TeamsConfig(BaseModel):
    mentors: str = "mentors"


class DifficultyLabels(BaseModel):
    intermediate: str = "intermediate"


# Root Workflow Configuration
class MessagesConfig(BaseModel):
    welcome: str = Field(default_factory=lambda: default_template("welcome"))
    assign_confirmed: str = Field(
        default_factory=lambda: default_template("assign_confirmed")
    )
    assign_denied: str = Field(
        default_factory=lambda: default_template("assign_denied")
    )
    unassigned: str = Field(default_factory=lambda: default_template("unassigned"))
    quality_report: str = Field(
        default_factory=lambda: default_template("quality_report")
    )
    quality_linked_issue_failed: str = Field(
        default_factory=lambda: default_template("quality_linked_issue_failed")
    )
    quality_tests_failed: str = Field(
        default_factory=lambda: default_template("quality_tests_failed")
    )
    quality_dco_failed: str = Field(
        default_factory=lambda: default_template("quality_dco_failed")
    )
    quality_gpg_failed: str = Field(
        default_factory=lambda: default_template("quality_gpg_failed")
    )
    quality_max_files_failed: str = Field(
        default_factory=lambda: default_template("quality_max_files_failed")
    )
    quality_branch_failed: str = Field(
        default_factory=lambda: default_template("quality_branch_failed")
    )
    quality_changelog_failed: str = Field(
        default_factory=lambda: default_template("quality_changelog_failed")
    )
    health_cleared: str = Field(
        default_factory=lambda: default_template("health_cleared")
    )
    health_no_signals: str = Field(
        default_factory=lambda: default_template("health_no_signals")
    )
    reviewer_recommended: str = Field(
        default_factory=lambda: default_template("reviewer_recommended")
    )
    pr_health: str = Field(default_factory=lambda: default_template("pr_health"))
    issue_stale: str = Field(default_factory=lambda: default_template("issue_stale"))
    issue_closed_stale: str = Field(
        default_factory=lambda: default_template("issue_closed_stale")
    )
    issue_unassigned_inactive: str = Field(
        default_factory=lambda: default_template("issue_unassigned_inactive")
    )
    issue_escalated: str = Field(
        default_factory=lambda: default_template("issue_escalated")
    )
    milestone: str = Field(default_factory=lambda: default_template("milestone"))
    eligibility_notice: str = Field(
        default_factory=lambda: default_template("eligibility_notice")
    )
    progression_report: str = Field(
        default_factory=lambda: default_template("progression_report")
    )
    help_intro: str = Field(default_factory=lambda: default_template("help_intro"))
    assign_already_assigned: str = Field(
        default_factory=lambda: default_template("assign_already_assigned")
    )
    assign_taken: str = Field(default_factory=lambda: default_template("assign_taken"))
    mentor_assigned: str = Field(
        default_factory=lambda: default_template("mentor_assigned")
    )
    eligibility_unavailable: str = Field(
        default_factory=lambda: default_template("eligibility_unavailable")
    )
    suggested_issues: str = Field(
        default_factory=lambda: default_template("suggested_issues")
    )
    ai_review_failed: str = Field(
        default_factory=lambda: default_template("ai_review_failed")
    )
    ai_review_result: str = Field(
        default_factory=lambda: default_template("ai_review_result")
    )
    reviewer_assignment_notice: str = Field(
        default_factory=lambda: default_template("reviewer_assignment_notice")
    )
    issue_closed_inactive: str = Field(
        default_factory=lambda: default_template("issue_closed_inactive")
    )
    unassign_confirmed: str = Field(
        default_factory=lambda: default_template("unassign_confirmed")
    )
    assign_count_unavailable: str = Field(
        default_factory=lambda: default_template("assign_count_unavailable")
    )
    assign_limit_reached: str = Field(
        default_factory=lambda: default_template("assign_limit_reached")
    )
    assign_account_too_new: str = Field(
        default_factory=lambda: default_template("assign_account_too_new")
    )
    assign_insufficient_public_repos: str = Field(
        default_factory=lambda: default_template("assign_insufficient_public_repos")
    )
    assign_cla_required: str = Field(
        default_factory=lambda: default_template("assign_cla_required")
    )


# Root Workflow Configuration
class WorkflowsConfig(BaseModel):
    onboarding: OnboardingConfig = Field(default_factory=OnboardingConfig)
    pull_request: PullRequestConfig = Field(default_factory=PullRequestConfig)
    progression: ProgressionConfig = Field(default_factory=ProgressionConfig)
    issue_management: IssueManagementConfig = Field(
        default_factory=IssueManagementConfig
    )
    pr_health: PRHealthConfig = Field(default_factory=PRHealthConfig)
    pr_size: PrSizeConfig = Field(default_factory=PrSizeConfig)
    reviewer_assignment: ReviewerAssignmentConfig = Field(
        default_factory=ReviewerAssignmentConfig
    )


DEFAULT_FORGE = "github.com"

# Forge prefixes a config may use, mapped to the forge they name. Only forges
# with an adapter belong here.
CONFIG_FORGES = {"github": DEFAULT_FORGE, "github.com": DEFAULT_FORGE}


class RepoConfig(BaseModel):
    # "owner/repository", optionally prefixed with a forge: "github:owner/repo".
    # GitHub has no nested namespaces. Allow them here, as RepositoryRef does,
    # when a forge that has them is added to CONFIG_FORGES.
    repo: str = Field(
        pattern=r"^(?:[a-zA-Z0-9.\-]+:)?[a-zA-Z0-9_.\-]+/[a-zA-Z0-9_.\-]+$"
    )
    workflows: WorkflowsConfig = Field(default_factory=WorkflowsConfig)
    difficulty_labels: DifficultyLabels = Field(default_factory=DifficultyLabels)
    teams: TeamsConfig = Field(default_factory=TeamsConfig)
    branding: BrandingConfig = Field(default_factory=BrandingConfig)
    labels: LabelsConfig = Field(default_factory=LabelsConfig)
    messages: MessagesConfig = Field(default_factory=MessagesConfig)

    @field_validator("repo")
    @classmethod
    def _require_supported_forge(cls, value: str) -> str:
        prefix, separator, _ = value.partition(":")
        if separator and prefix.casefold() not in CONFIG_FORGES:
            raise ValueError(f"unsupported forge {prefix!r}")
        return value

    @property
    def forge(self) -> str:
        prefix, separator, _ = self.repo.partition(":")
        return CONFIG_FORGES[prefix.casefold()] if separator else DEFAULT_FORGE

    @property
    def repo_full_name(self) -> str:
        """``owner/repository`` without any forge prefix."""
        return self.repo.rpartition(":")[2]

    @property
    def stale_label(self) -> str:
        if "stale" in self.labels.model_fields_set:
            return self.labels.stale
        return self.workflows.issue_management.stale_label

    @property
    def intermediate_label(self) -> str:
        if "difficulty_intermediate" in self.labels.model_fields_set:
            return self.labels.difficulty_intermediate
        return self.difficulty_labels.intermediate

    @property
    def mentor_team(self) -> str:
        if "mentor_team" in self.labels.model_fields_set:
            return self.labels.mentor_team
        return self.teams.mentors


# Unknown-Key Detection
def _model_types(annotation: object) -> list[type[BaseModel]]:
    """Every pydantic model mentioned in a type annotation (Optional, list, ...)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return [annotation]
    found: list[type[BaseModel]] = []
    for arg in get_args(annotation):
        found.extend(_model_types(arg))
    return found


def find_unknown_keys(
    data: object, model: type[BaseModel], prefix: str = ""
) -> list[str]:
    """Paths of keys in ``data`` that ``model`` (and its nested models) don't define.

    Pydantic ignores unknown keys, so a typo such as ``quality_gate:`` silently
    leaves the defaults in force. Callers report these so the owner can fix them.
    Supported legacy aliases are checked against their canonical field.
    """
    unknown: list[str] = []
    if not isinstance(data, dict):
        return unknown

    aliases = dict(_LEGACY_FIELD_ALIASES.get(model, {}))
    for field_name, field in model.model_fields.items():
        if isinstance(field.validation_alias, AliasChoices):
            for alias in field.validation_alias.choices:
                if isinstance(alias, str):
                    aliases[alias] = field_name

    for key, value in data.items():
        # The PR health validator handles legacy weight keys and their warnings.
        if model is PRHealthConfig and key == "score_weights":
            continue

        path = f"{prefix}{key}"

        # Legacy progression requirements were top-level fields containing
        # RoleRequirements. Validate their nested keys without treating the
        # removed tenure field as an unknown key.
        if model is ProgressionConfig and key in _LEGACY_PROGRESSION_ROLE_FIELDS:
            if isinstance(value, dict):
                allowed_legacy_fields = {
                    *RoleRequirements.model_fields,
                    "min_reviews_given",
                    "min_months_active",
                }
                for nested_key in value:
                    if nested_key not in allowed_legacy_fields:
                        unknown.append(f"{path}.{nested_key}")
            continue

        field_name = aliases.get(key, key)
        field = model.model_fields.get(field_name)

        if field is None:
            unknown.append(path)
            continue

        nested = _model_types(field.annotation)
        if not nested:
            continue

        if isinstance(value, dict):
            unknown.extend(find_unknown_keys(value, nested[0], f"{path}."))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                unknown.extend(find_unknown_keys(item, nested[0], f"{path}[{index}]."))

    return unknown
