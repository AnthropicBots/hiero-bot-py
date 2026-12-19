# tests/security/test_api_exposure.py — REST API attack surface (#20)

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import health_router
from app.api.routes import router as api_router
from app.auth.session import SESSION_COOKIE_NAME, create_db_session, delete_db_session
from app.auth.sync import clear_sync_cache
from app.db.database import Base, get_db
from app.db.models import (
    Account,
    AccountRepo,
    AccountUser,
    AuditLog,
    ContributorSnapshot,
    PRHealthScore,
    StaleActionLog,
    User,
)
from app.main import app
from app.utils.access import AuthorizedAccess, get_authorized_access


@pytest_asyncio.fixture
async def api_db():
    clear_sync_cache()

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with factory() as session:
        session.add_all(
            [
                AuditLog(
                    action="issue.assigned",
                    owner="hiero",
                    repo="sdk-js",
                    reason="seed",
                    target_login="alice",
                ),
                AuditLog(
                    action="issue.assigned",
                    owner="hiero",
                    repo="secret",
                    reason="unauthorized repository",
                    target_login="bob",
                ),
                AuditLog(
                    action="issue.assigned",
                    owner="other",
                    repo="other-repo",
                    reason="second tenant",
                    target_login="charlie",
                ),
                PRHealthScore(
                    owner="hiero",
                    repo="sdk-js",
                    pr_number=1,
                    pr_author="alice",
                    score=90.0,
                ),
                PRHealthScore(
                    owner="hiero",
                    repo="secret",
                    pr_number=2,
                    pr_author="bob",
                    score=50.0,
                ),
                PRHealthScore(
                    owner="other",
                    repo="other-repo",
                    pr_number=3,
                    pr_author="charlie",
                    score=40.0,
                ),
                ContributorSnapshot(
                    owner="hiero",
                    repo="sdk-js",
                    login="alice",
                ),
                ContributorSnapshot(
                    owner="hiero",
                    repo="secret",
                    login="bob",
                ),
                ContributorSnapshot(
                    owner="other",
                    repo="other-repo",
                    login="charlie",
                ),
                StaleActionLog(
                    owner="hiero",
                    repo="sdk-js",
                    issue_number=10,
                    action="marked_stale",
                    days_inactive=60,
                ),
                StaleActionLog(
                    owner="hiero",
                    repo="secret",
                    issue_number=11,
                    action="marked_stale",
                    days_inactive=90,
                ),
                StaleActionLog(
                    owner="other",
                    repo="other-repo",
                    issue_number=12,
                    action="closed",
                    days_inactive=120,
                ),
            ]
        )
        await session.commit()

        yield session

    await engine.dispose()
    clear_sync_cache()


@pytest_asyncio.fixture
async def api_user(api_db):
    user = User(
        github_user_id=123456789,
        github_login="maintainer",
        github_email="maintainer@example.com",
    )

    account = Account(
        github_installation_id=987654321,
        github_account_id=987654321,
        org_login="hiero",
        account_type="Organization",
        plan_tier="free",
    )

    api_db.add_all([user, account])
    await api_db.commit()
    await api_db.refresh(user)
    await api_db.refresh(account)

    account_user = AccountUser(
        account_id=account.id,
        user_id=user.id,
        authorized=True,
    )

    account_repo = AccountRepo(
        account_id=account.id,
        repo_name="sdk-js",
    )

    api_db.add_all([account_user, account_repo])
    await api_db.commit()

    return user


@pytest_asyncio.fixture
async def client(api_db, api_user):
    _, cookie_value = await create_db_session(api_db, api_user.id)

    app.dependency_overrides[get_db] = lambda: api_db

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        cookies={SESSION_COOKIE_NAME: cookie_value},
    ) as c:
        yield c

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def unauthenticated_client(api_db):
    app.dependency_overrides[get_db] = lambda: api_db

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as c:
        yield c

    app.dependency_overrides.clear()


# ── Authentication ────────────────────────────────────────────


PROTECTED_API_PATHS = (
    "/api/v1/audit",
    "/api/v1/pr-health",
    "/api/v1/pr-health/stats?owner=hiero&repo=sdk-js",
    "/api/v1/contributors",
    "/api/v1/repos/stats?owner=hiero&repo=sdk-js",
    "/api/v1/stale-log",
    "/api/v1/me/accounts",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", PROTECTED_API_PATHS)
async def test_api_requires_authentication(unauthenticated_client, endpoint):
    response = await unauthenticated_client.get(endpoint)

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_api_rejects_invalid_bearer_token(unauthenticated_client):
    response = await unauthenticated_client.get(
        "/api/v1/audit",
        headers={"Authorization": "Bearer invalid-session-token"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_api_rejects_signed_session_cookie_as_bearer_token(
    api_db, api_user, unauthenticated_client
):
    _, cookie_value = await create_db_session(api_db, api_user.id)
    response = await unauthenticated_client.get(
        "/api/v1/audit",
        headers={"Authorization": f"Bearer {cookie_value}"},
    )

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", PROTECTED_API_PATHS)
@pytest.mark.parametrize("session_state", ["malformed", "tampered", "expired", "revoked"])
async def test_api_rejects_invalid_sessions(
    api_db, api_user, unauthenticated_client, endpoint, session_state
):
    if session_state == "malformed":
        cookie_value = "not-a-signed-session"
    else:
        raw_id, cookie_value = await create_db_session(
            api_db, api_user.id, ttl_seconds=-1 if session_state == "expired" else 3600
        )
        if session_state == "tampered":
            cookie_value = "tampered-" + cookie_value
        elif session_state == "revoked":
            await delete_db_session(api_db, raw_id)

    unauthenticated_client.cookies.set(SESSION_COOKIE_NAME, cookie_value)
    response = await unauthenticated_client.get(endpoint)

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", PROTECTED_API_PATHS)
async def test_api_accepts_valid_session(client, endpoint):
    response = await client.get(endpoint)

    assert response.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("cookie_value", [None, "invalid-session"])
async def test_health_remains_public(unauthenticated_client, cookie_value):
    if cookie_value is not None:
        unauthenticated_client.cookies.set(SESSION_COOKIE_NAME, cookie_value)

    response = await unauthenticated_client.get("/api/v1/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "hiero-maintainer-bot"}


# ── The API is read-only ──────────────────────────────────────


def _registered_methods(router) -> set[str]:
    methods: set[str] = set()

    for route in router.routes:
        if hasattr(route, "methods"):
            methods.update(route.methods)
        elif hasattr(route, "routes"):
            methods.update(_registered_methods(route))

    return methods


def test_no_mutating_routes_are_registered():
    """
    Nothing under /api/v1 may create, change or delete state.
    """
    methods = _registered_methods(api_router) | _registered_methods(health_router)
    methods.difference_update({"HEAD", "OPTIONS"})

    assert methods == {"GET"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
async def test_write_methods_are_refused(client, method):
    response = await getattr(client, method)("/api/v1/audit")

    assert response.status_code == 405


# ── Injection attempts ────────────────────────────────────────


@pytest.mark.parametrize(
    "value",
    [
        "hiero' OR '1'='1",
        "'; DROP TABLE audit_logs; --",
        "hiero%' UNION SELECT * FROM audit_logs --",
        "../../etc/passwd",
        "<script>alert(1)</script>",
        "\x00null-byte",
    ],
)
@pytest.mark.asyncio
async def test_hostile_filter_values_are_rejected(client, value):
    response = await client.get(
        "/api/v1/audit",
        params={"owner": value},
    )

    assert response.status_code == 403
    assert "Access denied" in response.json()["detail"]


@pytest.mark.asyncio
async def test_injection_attempt_does_not_destroy_the_table(client):
    malicious_owner = "'; DROP TABLE audit_logs; --"

    malicious_response = await client.get(
        "/api/v1/audit",
        params={"owner": malicious_owner},
    )

    assert malicious_response.status_code == 403

    response = await client.get(
        "/api/v1/audit",
        params={"owner": "hiero"},
    )

    assert response.status_code == 200

    rows = response.json()

    assert len(rows) == 1
    assert rows[0]["owner"] == "hiero"
    assert rows[0]["repo"] == "sdk-js"


@pytest.mark.asyncio
async def test_legitimate_filters_still_work(client):
    response = await client.get(
        "/api/v1/audit",
        params={"owner": "hiero", "repo": "sdk-js"},
    )

    assert response.status_code == 200

    rows = response.json()

    assert len(rows) == 1
    assert rows[0]["owner"] == "hiero"
    assert rows[0]["repo"] == "sdk-js"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/audit",
        "/api/v1/pr-health",
        "/api/v1/contributors",
        "/api/v1/stale-log",
    ],
)
async def test_list_endpoints_only_return_authorized_repositories(
    client,
    endpoint,
):
    response = await client.get(endpoint)

    assert response.status_code == 200

    rows = response.json()

    assert len(rows) == 1
    assert rows[0]["owner"] == "hiero"
    assert rows[0]["repo"] == "sdk-js"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/audit",
        "/api/v1/pr-health",
        "/api/v1/contributors",
        "/api/v1/stale-log",
    ],
)
async def test_list_endpoints_exclude_unauthorized_repo_filter(
    client,
    endpoint,
):
    response = await client.get(
        endpoint,
        params={"repo": "secret"},
    )

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/audit",
        "/api/v1/pr-health",
        "/api/v1/contributors",
        "/api/v1/stale-log",
    ],
)
async def test_list_endpoints_reject_explicit_unauthorized_repo(
    client,
    endpoint,
):
    response = await client.get(
        endpoint,
        params={"owner": "hiero", "repo": "secret"},
    )

    assert response.status_code == 403
    assert "Access denied" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/audit",
        "/api/v1/pr-health",
        "/api/v1/contributors",
        "/api/v1/stale-log",
    ],
)
async def test_list_endpoints_return_empty_for_empty_repo_inventory(
    client,
    endpoint,
):
    app.dependency_overrides[get_authorized_access] = lambda: AuthorizedAccess(
        {"hiero"},
        {"hiero": set()},
    )

    try:
        response = await client.get(endpoint)

        assert response.status_code == 200
        assert response.json() == []

        denied_response = await client.get(
            endpoint,
            params={"owner": "hiero", "repo": "sdk-js"},
        )

        assert denied_response.status_code == 403
    finally:
        app.dependency_overrides.pop(get_authorized_access, None)


# ── Resource bounds ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_audit_limit_is_capped(client):
    """An unbounded limit must be rejected."""
    response = await client.get(
        "/api/v1/audit",
        params={"limit": 100_000},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_pr_health_limit_is_capped(client):
    response = await client.get(
        "/api/v1/pr-health",
        params={"limit": 100_000},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_contributors_limit_is_capped(client):
    response = await client.get(
        "/api/v1/contributors",
        params={"limit": 100_000},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_negative_offset_is_refused(client):
    response = await client.get(
        "/api/v1/audit",
        params={"offset": -1},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_non_numeric_limit_is_refused(client):
    response = await client.get(
        "/api/v1/audit",
        params={"limit": "all"},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_stats_endpoints_require_their_scope(client):
    """Aggregate endpoints require owner and repo parameters."""
    assert (
        await client.get("/api/v1/pr-health/stats")
    ).status_code == 422

    assert (
        await client.get("/api/v1/repos/stats")
    ).status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/v1/pr-health/stats",
        "/api/v1/repos/stats",
    ],
)
async def test_stats_endpoints_enforce_repo_access(client, endpoint):
    authorized_response = await client.get(
        endpoint,
        params={"owner": "hiero", "repo": "sdk-js"},
    )

    assert authorized_response.status_code == 200

    unauthorized_response = await client.get(
        endpoint,
        params={"owner": "hiero", "repo": "secret"},
    )

    assert unauthorized_response.status_code == 403
    assert "Access denied" in unauthorized_response.json()["detail"]

    app.dependency_overrides[get_authorized_access] = lambda: AuthorizedAccess(
        {"hiero"},
        {"hiero": set()},
    )

    try:
        empty_inventory_response = await client.get(
            endpoint,
            params={"owner": "hiero", "repo": "sdk-js"},
        )

        assert empty_inventory_response.status_code == 403
        assert "Access denied" in empty_inventory_response.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_authorized_access, None)


# ── Responses leak nothing sensitive ──────────────────────────


@pytest.mark.asyncio
async def test_audit_response_carries_no_credentials(client):
    body = (
        await client.get("/api/v1/audit")
    ).text.lower()

    for secret_marker in [
        "private_key",
        "webhook_secret",
        "authorization",
        "bearer ",
    ]:
        assert secret_marker not in body


@pytest.mark.asyncio
async def test_health_endpoint_exposes_no_configuration(client):
    payload = (
        await client.get("/api/v1/health")
    ).json()

    assert set(payload) == {"status", "service"}


@pytest.mark.asyncio
async def test_openapi_available_in_non_production(unauthenticated_client):
    response = await unauthenticated_client.get("/openapi.json")
    assert response.status_code == 200
    assert "openapi" in response.json()


@pytest.mark.asyncio
async def test_openapi_disabled_in_production():
    from cryptography.fernet import Fernet
    from fastapi import FastAPI

    from app.utils.settings import Settings

    prod_settings = Settings(
        _env_file=None,
        environment="production",
        github_app_id="123456",
        github_private_key="test-private-key",
        session_secret_key="session-secret-key-that-is-long-enough",
        token_encryption_key=Fernet.generate_key().decode(),
        github_webhook_secret="sec",
    )
    assert prod_settings.is_production is True

    prod_app = FastAPI(
        openapi_url=None if prod_settings.is_production else "/openapi.json",
        docs_url=None if prod_settings.is_production else "/docs",
        redoc_url=None if prod_settings.is_production else "/redoc",
    )

    async with AsyncClient(
        transport=ASGITransport(app=prod_app),
        base_url="http://test",
    ) as c:
        assert (await c.get("/openapi.json")).status_code == 404
        assert (await c.get("/docs")).status_code == 404
        assert (await c.get("/redoc")).status_code == 404
