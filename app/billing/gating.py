# app/billing/gating.py — Premium feature entitlement checks

from __future__ import annotations

from fastapi import HTTPException, status

from app.billing.tiers import load_tier_map
from app.db.models import Account
from app.utils.logger import get_logger
from app.utils.settings import settings

log = get_logger("billing.gating")


def require_premium_account(account: Account) -> None:
    """Enforce premium subscription entitlement check."""
    if account.plan_tier != "premium":
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail={
                "error": "Payment Required",
                "message": f"Account '{account.org_login}' is on the '{account.plan_tier}' plan. This feature requires a Premium subscription.",
                "upsell_url": "https://github.com/marketplace/hydra-maintainer",
            },
        )


def is_premium(account: Account | None) -> bool:
    """Return True if the account has premium access, False otherwise.

    Use this in webhook workflows where a hard HTTP error is inappropriate
    (the webhook must return 200 to GitHub regardless of tier) and we
    simply want to skip premium-only logic.

    Returns False for a missing account (None) so callers don't need to
    guard against that case separately.
    """
    if account is None:
        return False
    return account.plan_tier == "premium"


def can_use(feature: str, subfeature: str | None, account: Account | None) -> bool:
    """The one gate every feature/subfeature should call (issue #249).

    Returns True (allowed) unless billing is enabled for this deployment
    AND the feature/subfeature's effective tier (from the operator's tier
    map) is premium AND the account isn't premium. A denial must always be
    handled silently by the caller — no reply, no label, no nag — exactly
    as if the feature were disabled in the repository's own config.

    With ``settings.billing_enabled`` at its default (False), this always
    returns True: an operator who hasn't opted in to monetizing this
    deployment gets every feature unlocked for every account, regardless of
    ``plan_tier`` or what the tier map says.
    """
    if not settings.billing_enabled:
        return True
    tier = load_tier_map().effective_tier(feature, subfeature)
    if tier == "free":
        return True
    return is_premium(account)
