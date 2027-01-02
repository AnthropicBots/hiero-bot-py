# tests/unit/test_premium_gating.py
"""Verify the is_premium() soft-check helper and the generalized can_use()
feature gate (issue #249): master switch, tier-map inheritance, and
silent-deny/YAML-AND-tier enforcement."""

import types

import pytest
import yaml

from app.billing.gating import can_use, is_premium
from app.billing.tiers import TierMap, clear_tier_map_cache, load_tier_map


@pytest.mark.parametrize(
    "plan_tier, expected",
    [
        ("premium", True),
        ("free", False),
        ("enterprise", False),  # unknown tier should not be treated as premium
    ],
)
def test_is_premium(plan_tier, expected):
    # Use a plain namespace so we don't trigger SQLAlchemy instrumentation.
    account = types.SimpleNamespace(plan_tier=plan_tier)
    assert is_premium(account) is expected


def test_is_premium_none_returns_false():
    """is_premium(None) must return False, not raise AttributeError."""
    assert is_premium(None) is False


# ── can_use(): master switch ────────────────────────────────────────────


def test_switch_off_means_everything_free(monkeypatch):
    """BILLING_ENABLED off (the default) means every feature is unlocked for
    every account, regardless of plan_tier or what the tier map says."""
    monkeypatch.setattr("app.billing.gating.settings.billing_enabled", False)
    free_account = types.SimpleNamespace(plan_tier="free")
    assert can_use("reviewer_assignment", None, free_account) is True
    assert can_use("reviewer_assignment", None, None) is True


def test_switch_on_gates_a_premium_feature_for_a_free_account(monkeypatch, tmp_path):
    tier_file = tmp_path / "billing-tiers.yml"
    tier_file.write_text(yaml.safe_dump({"features": {"reviewer_assignment": {"tier": "premium"}}}))
    monkeypatch.setattr("app.billing.gating.settings.billing_enabled", True)
    monkeypatch.setattr("app.billing.tiers.settings.billing_tier_map_file", str(tier_file))
    clear_tier_map_cache()

    free_account = types.SimpleNamespace(plan_tier="free")
    premium_account = types.SimpleNamespace(plan_tier="premium")
    assert can_use("reviewer_assignment", None, free_account) is False
    assert can_use("reviewer_assignment", None, premium_account) is True
    assert can_use("reviewer_assignment", None, None) is False


# ── TierMap.effective_tier(): inheritance ───────────────────────────────


def test_missing_feature_defaults_free():
    assert TierMap().effective_tier("anything", "at_all") == "free"


def test_premium_feature_flows_down_to_every_subfeature():
    """A premium feature makes every subfeature premium, even one explicitly
    tagged free, and even one that isn't listed at all."""
    tier_map = TierMap.model_validate(
        {
            "features": {
                "pull_request": {
                    "tier": "premium",
                    "subfeatures": {"ai_review": {"tier": "free"}},
                }
            }
        }
    )
    assert tier_map.effective_tier("pull_request", "ai_review") == "premium"
    assert tier_map.effective_tier("pull_request", "unlisted_subfeature") == "premium"
    assert tier_map.effective_tier("pull_request") == "premium"


def test_free_feature_uses_its_own_subfeature_tag():
    tier_map = TierMap.model_validate(
        {
            "features": {
                "pull_request": {
                    "tier": "free",
                    "subfeatures": {
                        "ai_review": {"tier": "premium"},
                        "reviewer_recommendation": {"tier": "premium"},
                    },
                }
            }
        }
    )
    assert tier_map.effective_tier("pull_request", "ai_review") == "premium"
    assert tier_map.effective_tier("pull_request", "reviewer_recommendation") == "premium"


def test_free_feature_with_unlisted_subfeature_defaults_free():
    tier_map = TierMap.model_validate(
        {"features": {"progression": {"tier": "free", "subfeatures": {}}}}
    )
    assert tier_map.effective_tier("progression", "check_eligibility") == "free"


# ── load_tier_map(): file handling ──────────────────────────────────────


def test_missing_tier_map_file_is_all_free(monkeypatch):
    monkeypatch.setattr(
        "app.billing.tiers.settings.billing_tier_map_file",
        "/nonexistent/path/billing-tiers.yml",
    )
    clear_tier_map_cache()
    tier_map = load_tier_map()
    assert tier_map.effective_tier("reviewer_assignment") == "free"


def test_malformed_tier_map_file_is_all_free_not_a_crash(monkeypatch, tmp_path):
    tier_file = tmp_path / "billing-tiers.yml"
    tier_file.write_text("not: [valid, yaml: structure")
    monkeypatch.setattr("app.billing.tiers.settings.billing_tier_map_file", str(tier_file))
    clear_tier_map_cache()
    tier_map = load_tier_map()
    assert tier_map.effective_tier("reviewer_assignment") == "free"


def test_tier_map_reloads_after_file_changes(tmp_path):
    tier_file = tmp_path / "billing-tiers.yml"
    tier_file.write_text(yaml.safe_dump({"features": {"reviewer_assignment": {"tier": "free"}}}))
    clear_tier_map_cache()
    assert load_tier_map(tier_file).effective_tier("reviewer_assignment") == "free"

    tier_file.write_text(yaml.safe_dump({"features": {"reviewer_assignment": {"tier": "premium"}}}))
    assert load_tier_map(tier_file).effective_tier("reviewer_assignment") == "premium"


# ── can_use(): matches the shape of the user's own draft billing-tiers.yml ──


EXAMPLE_TIER_MAP = {
    "features": {
        "pull_request": {
            "tier": "free",
            "subfeatures": {
                "ai_review": {"tier": "premium"},
                "reviewer_recommendation": {"tier": "premium"},
            },
        },
        "reviewer_assignment": {"tier": "premium"},
        "progression": {
            "tier": "free",
            "subfeatures": {"check_eligibility": {"tier": "premium"}},
        },
    }
}


@pytest.fixture
def example_tier_map(monkeypatch, tmp_path):
    tier_file = tmp_path / "billing-tiers.yml"
    tier_file.write_text(yaml.safe_dump(EXAMPLE_TIER_MAP))
    monkeypatch.setattr("app.billing.gating.settings.billing_enabled", True)
    monkeypatch.setattr("app.billing.tiers.settings.billing_tier_map_file", str(tier_file))
    clear_tier_map_cache()
    yield
    clear_tier_map_cache()


def test_example_tier_map_free_account(example_tier_map):
    free_account = types.SimpleNamespace(plan_tier="free")
    assert can_use("pull_request", "ai_review", free_account) is False
    assert can_use("pull_request", "reviewer_recommendation", free_account) is False
    assert can_use("reviewer_assignment", None, free_account) is False
    assert can_use("progression", "check_eligibility", free_account) is False


def test_example_tier_map_premium_account(example_tier_map):
    premium_account = types.SimpleNamespace(plan_tier="premium")
    assert can_use("pull_request", "ai_review", premium_account) is True
    assert can_use("pull_request", "reviewer_recommendation", premium_account) is True
    assert can_use("reviewer_assignment", None, premium_account) is True
    assert can_use("progression", "check_eligibility", premium_account) is True


def test_silent_deny_is_a_plain_false_not_an_exception(example_tier_map):
    """Enforcement must act as if the feature were off in YAML — a plain
    False for the caller to act on silently, never an exception."""
    free_account = types.SimpleNamespace(plan_tier="free")
    result = can_use("reviewer_assignment", None, free_account)
    assert result is False
