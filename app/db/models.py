# app/db/models.py — ORM models

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.db.database import Base


class UTCDateTime(TypeDecorator):
    """Timezone-safe DateTime.

    The columns are TIMESTAMP WITHOUT TIME ZONE but the app writes
    timezone-aware UTC datetimes. SQLite tolerates that; PostgreSQL (asyncpg)
    rejects it. Normalise to naive UTC on the way in and return UTC-aware
    values on the way out, so behaviour is identical on both backends.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is not None:
            value = value.astimezone(UTC).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(UTC),
        index=True,
    )
    action: Mapped[str] = mapped_column(String(64), index=True)
    owner: Mapped[str] = mapped_column(String(128), index=True)
    repo: Mapped[str] = mapped_column(String(128), index=True)
    actor: Mapped[str] = mapped_column(
        String(64), default="hiero-bot", server_default="hiero-bot"
    )
    target_number: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_login: Mapped[str | None] = mapped_column(
        String(128), nullable=True, index=True
    )
    reason: Mapped[str] = mapped_column(Text)
    metadata_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    __table_args__ = (Index("ix_audit_owner_repo", "owner", "repo"),)


class PRHealthScore(Base):
    __tablename__ = "pr_health_scores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(UTC),
    )
    owner: Mapped[str] = mapped_column(String(128), index=True)
    repo: Mapped[str] = mapped_column(String(128), index=True)
    pr_number: Mapped[int] = mapped_column(Integer)
    pr_author: Mapped[str] = mapped_column(String(128))
    score: Mapped[float] = mapped_column(Float)
    has_tests: Mapped[bool | None] = mapped_column(
        Boolean().evaluates_none(), default=False, server_default=false()
    )
    ci_passing: Mapped[bool | None] = mapped_column(Boolean)
    has_linked_issue: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    has_description: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    dco_signed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    review_count: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    files_changed: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    label_applied: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_pr_health_owner_repo", "owner", "repo"),
        UniqueConstraint(
            "owner", "repo", "pr_number", name="uq_pr_health_owner_repo_pr_number"
        ),
    )


class PendingPRHealthCheck(Base):
    __tablename__ = "pending_pr_health_checks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner: Mapped[str] = mapped_column(String(128))
    repo: Mapped[str] = mapped_column(String(128))
    pr_number: Mapped[int] = mapped_column(Integer)
    head_sha: Mapped[str] = mapped_column(String(40))
    installation_id: Mapped[int] = mapped_column(BigInteger)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime)
    run_after: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    lease_until: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    version: Mapped[int] = mapped_column(Integer)

    __table_args__ = (
        UniqueConstraint(
            "owner", "repo", "pr_number", "head_sha", name="uq_pending_pr_health_head"
        ),
    )


class ContributorSnapshot(Base):
    __tablename__ = "contributor_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    recorded_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    owner: Mapped[str] = mapped_column(String(128), index=True)
    repo: Mapped[str] = mapped_column(String(128), index=True)
    login: Mapped[str] = mapped_column(String(128), index=True)
    merged_prs: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    reviews_given: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    months_active: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    current_role: Mapped[str] = mapped_column(
        String(32), default="contributor", server_default="contributor"
    )
    eligible_for: Mapped[str | None] = mapped_column(String(32), nullable=True)


class StaleActionLog(Base):
    __tablename__ = "stale_action_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    owner: Mapped[str] = mapped_column(String(128))
    repo: Mapped[str] = mapped_column(String(128))
    issue_number: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(
        String(32)
    )  # marked_stale | closed | unassigned
    days_inactive: Mapped[int] = mapped_column(Integer)

    __table_args__ = (Index("ix_stale_owner_repo", "owner", "repo"),)


class LifecycleAction(Base):
    """A housekeeping action the bot took on an issue (unassign or stale).

    It is stored before the action's notice is posted, so the notice can be
    retried and the issue's activity from before the action is never lost, and
    it remembers the update time GitHub stamped, so a later edit by a person can
    be told apart from the bot's own change.
    """

    __tablename__ = "lifecycle_actions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(UTC),
    )
    owner: Mapped[str] = mapped_column(String(128))
    repo: Mapped[str] = mapped_column(String(128))
    issue_number: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(16))  # unassigned | stale
    detail: Mapped[str] = mapped_column(Text)  # @mentions, or the stale label
    last_activity: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # pending -> applied -> delivered | notice_failed; or abandoned (unreconcilable).
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending"
    )
    # Current owner and lease; taken over only once released or expired.
    claimed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    # Set when the change is confirmed; until then the row is only an intent.
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    notice_delivered_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    notice_attempts: Mapped[int] = mapped_column(Integer, default=0)
    settled_updated_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )

    __table_args__ = (
        Index("ix_lifecycle_action_issue", "owner", "repo", "issue_number"),
        # One pending intent per issue and action type; leases decide ownership.
        Index(
            "uq_lifecycle_action_pending",
            "owner",
            "repo",
            "issue_number",
            "action",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
    )


class PendingIssueCloseNotice(Base):
    __tablename__ = "pending_issue_close_notices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(UTC),
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    owner: Mapped[str] = mapped_column(String(128))
    repo: Mapped[str] = mapped_column(String(128))
    issue_number: Mapped[int] = mapped_column(Integer)
    days_inactive: Mapped[int] = mapped_column(Integer)
    last_activity: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    claimed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )

    __table_args__ = (
        UniqueConstraint(
            "owner",
            "repo",
            "issue_number",
            name="uq_pending_close_notice_owner_repo_issue",
        ),
        Index("ix_pending_close_notice_owner_repo", "owner", "repo"),
    )


class ReviewerRecommendation(Base):
    __tablename__ = "reviewer_recommendations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    owner: Mapped[str] = mapped_column(String(128))
    repo: Mapped[str] = mapped_column(String(128))
    pr_number: Mapped[int] = mapped_column(Integer)
    recommended_reviewer: Mapped[str] = mapped_column(String(128))
    reason: Mapped[str] = mapped_column(Text)
    score: Mapped[float] = mapped_column(Float)
    was_assigned: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )


class StripeEvent(Base):
    __tablename__ = "stripe_events"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(128), index=True)
    processed_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(UTC),
        index=True,
    )


class WebhookDelivery(Base):
    __tablename__ = "webhook_deliveries"

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    event: Mapped[str | None] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(UTC),
        index=True,
    )


class Account(Base):
    __tablename__ = "accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    github_installation_id: Mapped[int] = mapped_column(
        BigInteger, unique=True, index=True
    )
    github_account_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, index=True
    )
    org_login: Mapped[str] = mapped_column(String(128), index=True)
    account_type: Mapped[str] = mapped_column(
        String(32),
        default="Organization",
        server_default="Organization",
    )
    plan_tier: Mapped[str] = mapped_column(
        String(32), default="free", server_default="free"
    )
    stripe_customer_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, unique=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    installed_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    suspended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    github_user_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    github_login: Mapped[str] = mapped_column(String(128), index=True)
    github_email: Mapped[str | None] = mapped_column(String(256), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class UserOAuthToken(Base):
    __tablename__ = "user_oauth_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), unique=True, index=True
    )
    encrypted_access_token: Mapped[str] = mapped_column(Text)
    scope: Mapped[str] = mapped_column(String(256), default="read:org")
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )


class Session(Base):
    __tablename__ = "sessions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )


class AccountUser(Base):
    __tablename__ = "account_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    authorized: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=true()
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        UniqueConstraint("account_id", "user_id", name="uq_account_user"),
    )


class AccountRepo(Base):
    __tablename__ = "account_repos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.id", ondelete="CASCADE"), index=True
    )
    repo_name: Mapped[str] = mapped_column(String(128), index=True)
    contribution_backfill_page: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1"
    )
    activity_backfill_page: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1"
    )
    activity_reconcile_source: Mapped[str | None] = mapped_column(
        String(16), nullable=True
    )
    activity_reconcile_page: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    activity_reconcile_since: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    activity_reconcile_branch: Mapped[str | None] = mapped_column(Text, nullable=True)
    activity_reconcile_branch_cursor: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    activity_reconcile_branch_page: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1"
    )
    activity_reconcile_branch_index: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0"
    )
    milestone_baseline_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        UniqueConstraint("account_id", "repo_name", name="uq_account_repo"),
    )


class CountedMerge(Base):
    __tablename__ = "counted_merges"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    repo: Mapped[str] = mapped_column(String(128), primary_key=True)
    pr_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    author_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    merged_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    webhook_seen: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )

    __table_args__ = (Index("ix_counted_merge_author", "owner", "repo", "author_id"),)


class CountedReview(Base):
    __tablename__ = "counted_reviews"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    repo: Mapped[str] = mapped_column(String(128), primary_key=True)
    pr_number: Mapped[int] = mapped_column(Integer, primary_key=True)
    reviewer_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    webhook_seen: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=false(),
        nullable=False,
    )

    __table_args__ = (
        Index("ix_counted_review_reviewer", "owner", "repo", "reviewer_id"),
    )


class ContributorActivityDay(Base):
    __tablename__ = "contributor_activity_days"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    repo: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    activity_date: Mapped[date] = mapped_column(Date, primary_key=True)


class ContributorProgression(Base):
    """Persist eligibility progression state for each repository contributor."""

    __tablename__ = "contributor_progressions"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    repo: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)

    highest_announced_role: Mapped[str | None] = mapped_column(
        String(32),
        nullable=True,
    )
    max_active_days_seen: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )


class ProgressionNotification(Base):
    """Durable outbox entry for contributor eligibility announcements."""

    __tablename__ = "progression_notifications"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), nullable=False)
    repo: Mapped[str] = mapped_column(String(128), nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    installation_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    pr_number: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)

    status: Mapped[str] = mapped_column(
        String(16),
        default="pending",
        server_default="pending",
        nullable=False,
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default=text("0"),
        nullable=False,
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        UTCDateTime,
        default=lambda: datetime.now(UTC),
        server_default=text("CURRENT_TIMESTAMP"),
        nullable=False,
        index=True,
    )
    lease_until: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )
    delivered_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime,
        nullable=True,
    )

    __table_args__ = (
        UniqueConstraint(
            "owner",
            "repo",
            "user_id",
            "role",
            name="uq_progression_notification_contributor_role",
        ),
        Index(
            "ix_progression_notification_due",
            "status",
            "next_attempt_at",
        ),
    )


class PendingMilestoneNotice(Base):
    __tablename__ = "pending_milestone_notices"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128))
    repo: Mapped[str] = mapped_column(String(128))
    installation_id: Mapped[int] = mapped_column(BigInteger)
    pr_number: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(8))
    login: Mapped[str] = mapped_column(String(128))
    author_id: Mapped[int | None] = mapped_column(BigInteger)
    count: Mapped[int] = mapped_column(Integer)
    history_pending: Mapped[bool] = mapped_column(Boolean)
    body: Mapped[str | None] = mapped_column(Text)
    post_started: Mapped[bool] = mapped_column(Boolean, default=False)
    available_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)


class MilestoneAward(Base):
    __tablename__ = "milestone_awards"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    repo: Mapped[str] = mapped_column(String(128), primary_key=True)
    author_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    threshold: Mapped[int] = mapped_column(Integer, primary_key=True)
