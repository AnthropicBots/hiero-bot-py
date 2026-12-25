# tests/integration/test_api.py

from copy import copy

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routes import router as api_router
from app.auth.dependencies import get_current_user, get_current_user_optional
from app.auth.session import SESSION_COOKIE_NAME, create_db_session
from app.db.database import Base, get_db
from app.db.models import (
    Account,
    AccountRepo,
    AccountUser,
    AuditLog,
    ContributorSnapshot,
    PRHealthScore,
    User,
)
from app.main import app
from app.utils.access import get_authorized_owners


@pytest_asyncio.fixture
async def test_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        # Seed test user and accounts
        user = User(id=1, github_user_id=1001, github_login="test_user")
        session.add(user)
        acc_hiero = Account(id=1, github_installation_id=111, org_login="hiero", plan_tier="free")
        acc_other = Account(id=2, github_installation_id=222, org_login="other", plan_tier="free")
        session.add_all([acc_hiero, acc_other])
        await session.commit()
        session.add_all([
            AccountUser(account_id=1, user_id=1, authorized=True),
            AccountUser(account_id=2, user_id=1, authorized=True),
            AccountRepo(account_id=1, repo_name="sdk"),
            AccountRepo(account_id=2, repo_name="other-repo"),
        ])
        await session.commit()
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def client(test_db):
    test_user = User(id=1, github_user_id=1001, github_login="test_user")
    app.dependency_overrides[get_db] = lambda: test_db
    app.dependency_overrides[get_current_user] = lambda: test_user
    app.dependency_overrides[get_current_user_optional] = lambda: test_user
    app.dependency_overrides[get_authorized_owners] = lambda: {"hiero", "other"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_healthz(client):
    r = await client.get("/healthz")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"
    assert data["database"] == "ok"
    assert data["version"] == "2.0.0"
    assert "environment" not in data


@pytest.mark.asyncio
async def test_api_health():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/api/v1/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "service": "hiero-maintainer-bot"}


@pytest.mark.asyncio
async def test_api_router_requires_authentication_by_default(test_db):
    # Test a new endpoint that has no explicit route-level auth dependency.
    test_router = copy(api_router)
    test_router.routes = []

    @test_router.get("/auth-regression")
    async def endpoint():
        return {"ok": True}

    test_app = FastAPI()
    test_app.include_router(test_router)
    test_app.dependency_overrides[get_db] = lambda: test_db

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        denied = await client.get("/api/v1/auth-regression")
        assert denied.status_code == 401
        assert denied.json()["detail"] == "Authentication required"

        _, cookie_value = await create_db_session(test_db, user_id=1)
        client.cookies.set(SESSION_COOKIE_NAME, cookie_value)
        allowed = await client.get("/api/v1/auth-regression")
        assert allowed.status_code == 200
        assert allowed.json() == {"ok": True}


@pytest.mark.asyncio
async def test_audit_log_empty(client):
    r = await client.get("/api/v1/audit")
    assert r.status_code == 200
    assert r.json() == []


@pytest.mark.asyncio
async def test_audit_log_with_data(client, test_db):
    test_db.add(AuditLog(
        action="issue.assigned", owner="hiero", repo="sdk",
        reason="Self-assigned", target_login="alice", target_number=1,
    ))
    await test_db.commit()
    r = await client.get("/api/v1/audit")
    data = r.json()
    assert len(data) == 1
    assert data[0]["action"] == "issue.assigned"


@pytest.mark.asyncio
async def test_audit_filtered_by_owner(client, test_db):
    for owner in ["hiero", "other"]:
        test_db.add(AuditLog(action="pr.labeled", owner=owner, repo="sdk", reason="test"))
    await test_db.commit()
    r = await client.get("/api/v1/audit?owner=hiero")
    assert all(e["owner"] == "hiero" for e in r.json())


@pytest.mark.asyncio
async def test_pr_health_empty(client):
    r = await client.get("/api/v1/pr-health")
    assert r.status_code == 200
    assert r.json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("has_tests,ci_passing", [(True, False), (False, True), (None, None)])
async def test_pr_health_with_data(client, test_db, has_tests, ci_passing):
    test_db.add(PRHealthScore(
        owner="hiero", repo="sdk", pr_number=7, pr_author="bob",
        score=82.5, has_tests=has_tests, ci_passing=ci_passing, has_linked_issue=True,
        has_description=True, dco_signed=True, review_count=1,
        files_changed=3, label_applied="health: healthy",
    ))
    await test_db.commit()
    r = await client.get("/api/v1/pr-health?owner=hiero")
    data = r.json()
    assert len(data) == 1
    assert data[0]["score"] == 82.5
    assert data[0]["has_tests"] is has_tests
    assert data[0]["ci_passing"] is ci_passing


@pytest.mark.asyncio
async def test_pr_health_stats(client, test_db):
    for score in [60.0, 80.0, 90.0]:
        test_db.add(PRHealthScore(
            owner="hiero", repo="sdk", pr_number=int(score),
            pr_author="alice", score=score, has_tests=True,
            has_linked_issue=True, has_description=True,
            dco_signed=True, review_count=1, files_changed=2,
        ))
    await test_db.commit()
    r = await client.get("/api/v1/pr-health/stats?owner=hiero&repo=sdk")
    assert r.status_code == 200
    data = r.json()
    assert data["total_prs"] == 3
    assert data["min_score"] == 60.0
    assert data["max_score"] == 90.0


@pytest.mark.asyncio
async def test_contributors_endpoint(client, test_db):
    test_db.add(ContributorSnapshot(
        owner="hiero", repo="sdk", login="charlie",
        merged_prs=5, reviews_given=3, months_active=2,
        current_role="contributor", eligible_for="triager",
    ))
    await test_db.commit()
    r = await client.get("/api/v1/contributors?owner=hiero")
    data = r.json()
    assert len(data) == 1
    assert data[0]["eligible_for"] == "triager"


@pytest.mark.asyncio
async def test_repo_stats(client, test_db):
    test_db.add(PRHealthScore(
        owner="hiero", repo="sdk", pr_number=1, pr_author="dave",
        score=75.0, has_tests=True, has_linked_issue=False,
        has_description=True, dco_signed=True, review_count=1, files_changed=2,
    ))
    test_db.add(AuditLog(
        action="contributor.welcomed", owner="hiero", repo="sdk", reason="First",
    ))
    await test_db.commit()
    r = await client.get("/api/v1/repos/stats?owner=hiero&repo=sdk")
    assert r.status_code == 200
    d = r.json()
    assert d["total_prs_scored"] == 1
    assert d["total_contributors_welcomed"] == 1


@pytest.mark.asyncio
async def test_dashboard_renders(client):
    r = await client.get("/")
    assert r.status_code == 200
    assert "Hydra Maintainer" in r.text
    assert 'src="/brand/logo.svg"' in r.text
    assert 'srcset="/brand/symbol.svg"' in r.text
    assert 'href="/brand/favicon.svg"' in r.text
    assert "chart.js" in r.text.lower() or "Chart" in r.text


@pytest.mark.asyncio
async def test_sign_in_branding_is_public(client, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_current_user_optional, lambda: None)
    page = await client.get("/")
    assert page.status_code == 200
    assert 'alt="Hydra Maintainer"' in page.text
    assert 'href="/auth/login"' in page.text
    assert 'src="/brand/logo.svg"' in page.text
    assert 'href="/brand/apple-touch-icon.png"' in page.text

    for filename in ("logo.svg", "symbol.svg", "favicon.svg", "apple-touch-icon.png"):
        asset = await client.get(f"/brand/{filename}")
        assert asset.status_code == 200
        expected = "image/svg+xml" if filename.endswith(".svg") else "image/png"
        assert asset.headers["content-type"] == expected
        assert asset.content

    assert (await client.get("/brand/index.html")).status_code == 404
    assert app.openapi()["info"]["title"] == "Hydra Maintainer"
    assert "/brand/{filename}" not in app.openapi()["paths"]
