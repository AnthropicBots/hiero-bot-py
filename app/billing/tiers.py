# app/billing/tiers.py — Operator-owned feature/subfeature tier map
#
# Issue #249: a single gating layer so features can be split free/premium
# later by editing this file, not by editing code. The map is loaded from
# disk (default path "billing-tiers.yml" at the process's working
# directory), not from a repository's .github/hiero-bot.yml — it belongs to
# the operator running the bot, not to the repositories it serves.

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

from app.utils.logger import get_logger
from app.utils.settings import settings

log = get_logger("billing.tiers")

Tier = Literal["free", "premium"]


class SubfeatureTier(BaseModel):
    tier: Tier = "free"


class FeatureTier(BaseModel):
    tier: Tier = "free"
    subfeatures: dict[str, SubfeatureTier] = Field(default_factory=dict)


class TierMap(BaseModel):
    """The operator's free/premium map.

    Missing features and missing subfeatures both default to free: an
    operator who never creates this file, or who ships a new feature
    without updating it, gets "everything free" behavior — never an
    unexpected lockout from a file they haven't gotten to yet.
    """

    features: dict[str, FeatureTier] = Field(default_factory=dict)

    def effective_tier(self, feature: str, subfeature: str | None = None) -> Tier:
        """Premium flows down: a feature tagged premium makes every one of
        its subfeatures premium, regardless of how (or whether) that
        subfeature is itself tagged. A feature tagged free (the default)
        defers to its subfeature's own tag, defaulting to free when the
        subfeature is untagged or the feature has no subfeatures at all.
        """
        feature_cfg = self.features.get(feature)
        if feature_cfg is None:
            return "free"
        if feature_cfg.tier == "premium":
            return "premium"
        if subfeature is None:
            return feature_cfg.tier
        sub_cfg = feature_cfg.subfeatures.get(subfeature)
        return sub_cfg.tier if sub_cfg is not None else "free"


_EMPTY_TIER_MAP = TierMap()

# Cached by resolved path, invalidated by mtime: a changed file is picked up
# without a restart, but an unchanged one isn't re-read and re-parsed on
# every gate check (this is called from hot webhook-handling paths).
_cache: dict[str, tuple[float, TierMap]] = {}


def clear_tier_map_cache() -> None:
    """Test-only: drop the cache so the next load_tier_map() re-reads disk."""
    _cache.clear()


def load_tier_map(path: str | Path | None = None) -> TierMap:
    """Load the operator's tier map.

    Defaults to "everything free" — not an exception — when the file is
    absent, empty, or fails to parse: a missing or broken tier map must
    never become an outage, only the absence of premium gating.
    """
    resolved = Path(path if path is not None else settings.billing_tier_map_file)

    try:
        mtime = resolved.stat().st_mtime
    except OSError:
        return _EMPTY_TIER_MAP

    cache_key = str(resolved.resolve())
    cached = _cache.get(cache_key)
    if cached is not None and cached[0] == mtime:
        return cached[1]

    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8")) or {}
        tier_map = TierMap.model_validate(raw)
    except Exception:
        log.exception(
            "Failed to load/parse tier map at %s; treating every feature as free",
            resolved,
        )
        return _EMPTY_TIER_MAP

    _cache[cache_key] = (mtime, tier_map)
    return tier_map
