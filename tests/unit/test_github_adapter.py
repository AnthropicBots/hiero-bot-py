"""Contract, authentication, mapping and error tests for the GitHub adapter."""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.github.client import GitHubClient as LegacyGitHubClient
from app.utils.settings import settings
from app.vcs import protocols, provider_protocols
from app.vcs.auth import AuthContext
from app.vcs.errors import (
    ForgeMismatchError,
    UnsupportedOperationError,
    VcsAuthenticationError,
    VcsNotFoundError,
    VcsPermissionError,
    VcsRateLimitError,
    VcsResponseError,
    VcsTransportError,
)
from app.vcs.github import GitHubAdapter, GitHubClient
from app.vcs.types import RepositoryRef, TeamRef

REPO = RepositoryRef("github.com", "hiero", "sdk")
TEAM = TeamRef("github.com", "hiero", "core")
NOW = "2027-01-01T00:00:00Z"

CAPABILITY_PROTOCOLS = [
    protocols.IssuesCapability,
    protocols.PullRequestsCapability,
    protocols.ReviewsCapability,
    protocols.CommitsContributorsCapability,
    protocols.ChecksCapability,
    protocols.RepositoryFilesCapability,
]


@pytest.fixture(scope="module")
def pem() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


async def _adapter(handler, *, installation_id: int | None = 7) -> GitHubAdapter:
    """Return an adapter whose HTTP traffic is served by ``handler``."""
    credentials = {}
    if installation_id is not None:
        credentials["github_installation_id"] = installation_id
    adapter = GitHubAdapter(AuthContext(credentials=credentials))
    client = adapter.client
    await client._http.aclose()
    client._http = httpx.AsyncClient(
        base_url="https://api.github.com", transport=httpx.MockTransport(handler)
    )
    client._installation_tokens[7] = ("token", 9e12)
    client._app_headers = lambda: {"Authorization": "Bearer app"}
    return adapter


def _respond(payload, status: int = 200, headers: dict | None = None):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=payload, headers=headers)

    return handler, seen


def _issue(number: int = 1, **extra) -> dict:
    return {
        "number": number,
        "title": "Bug",
        "state": "open",
        "updated_at": NOW,
        **extra,
    }


def test_legacy_import_path_is_the_same_class() -> None:
    assert LegacyGitHubClient is GitHubClient
    assert GitHubClient.forge == "github.com"


@pytest.mark.parametrize(
    "protocol",
    [
        protocols.VCSClient,
        protocols.CapabilityProvider,
        provider_protocols.InstallationsCapability,
        provider_protocols.PaginationCapability,
        provider_protocols.RawApiCapability,
        *CAPABILITY_PROTOCOLS,
    ],
)
async def test_adapter_satisfies_protocol(protocol) -> None:
    adapter = GitHubAdapter()
    assert isinstance(adapter, protocol)
    await adapter.close()


@pytest.mark.parametrize("protocol", CAPABILITY_PROTOCOLS)
def test_adapter_signatures_match_protocol(protocol) -> None:
    # runtime_checkable only compares names, so compare signatures as well.
    def shape(function):
        return [
            (p.name, p.kind, p.default)
            for p in inspect.signature(function).parameters.values()
        ]

    for name, method in vars(protocol).items():
        if name.startswith("_") or not inspect.isfunction(method):
            continue
        assert shape(getattr(GitHubAdapter, name)) == shape(method), name


async def test_cross_forge_reference_is_rejected_before_any_request() -> None:
    handler, seen = _respond({})
    adapter = await _adapter(handler)

    with pytest.raises(ForgeMismatchError):
        await adapter.get_issue(RepositoryRef("gitlab.com", "a", "b"), 1)
    with pytest.raises(ForgeMismatchError):
        await adapter.list_team_members(TeamRef("gitlab.com", "a", "b"))

    assert seen == []
    await adapter.close()


async def test_missing_capability_is_rejected_before_any_request(monkeypatch) -> None:
    handler, seen = _respond({})
    adapter = await _adapter(handler)
    monkeypatch.setattr(
        GitHubAdapter, "capabilities", property(lambda self: frozenset())
    )

    with pytest.raises(UnsupportedOperationError):
        await adapter.list_labels(REPO)

    assert seen == []
    await adapter.close()


@pytest.mark.parametrize(
    "credentials, error",
    [
        ({"app_id": "1", "private_key": "x"}, ValueError),
        ({"github_app_id": "1"}, ValueError),
        ({"github_private_key": "x"}, ValueError),
        ({"github_app_id": "", "github_private_key": "x"}, ValueError),
        ({"github_app_id": True, "github_private_key": "x"}, TypeError),
        ({"github_app_id": "1", "github_private_key": b"x"}, TypeError),
        ({"github_app_id": "1", "github_private_key": "junk"}, RuntimeError),
        ({"github_installation_id": -1}, ValueError),
    ],
)
def test_bad_credentials_fail_at_construction(credentials, error) -> None:
    with pytest.raises(error):
        GitHubClient(AuthContext(credentials=credentials))


async def test_integer_app_id_signs_a_jwt(pem) -> None:
    client = GitHubClient(
        AuthContext(credentials={"github_app_id": 111, "github_private_key": pem})
    )
    claims = jwt.decode(client._make_jwt(), options={"verify_signature": False})
    assert claims["iss"] == "111"
    await client.close()


async def test_context_without_credentials_uses_settings(monkeypatch, pem) -> None:
    monkeypatch.setattr(settings, "github_app_id", "42")
    monkeypatch.setattr(settings, "github_private_key", pem)
    client = GitHubClient(AuthContext())
    claims = jwt.decode(client._make_jwt(), options={"verify_signature": False})
    assert claims["iss"] == "42"
    await client.close()


async def test_expired_context_is_rejected_even_with_a_cached_token() -> None:
    expired = datetime.now(UTC) - timedelta(seconds=1)
    adapter = GitHubAdapter(
        AuthContext(credentials={"github_installation_id": 7}, expires_at=expired)
    )
    adapter.client._installation_tokens[7] = ("token", 9e12)

    with pytest.raises(VcsAuthenticationError):
        await adapter.get_issue(REPO, 1)
    await adapter.close()


@pytest.mark.parametrize(
    "status, headers, error",
    [
        (401, None, VcsAuthenticationError),
        (403, None, VcsPermissionError),
        (404, None, VcsNotFoundError),
        (429, {"Retry-After": "999999"}, VcsRateLimitError),
    ],
)
async def test_http_failures_become_vcs_errors(status, headers, error) -> None:
    handler, _ = _respond({"message": "no"}, status, headers)
    adapter = await _adapter(handler)
    # A 401 triggers one token refresh, which must not reach real signing.
    adapter.client._invalidate_installation_token = _noop

    with pytest.raises(error):
        await adapter.get_issue(REPO, 1)
    await adapter.close()


async def _noop(*args) -> None:
    return None


async def test_network_failure_becomes_transport_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    adapter = await _adapter(handler)
    with pytest.raises(VcsTransportError):
        await adapter.post_comment(REPO, 1, "hi")
    await adapter.close()


@pytest.mark.parametrize(
    "call",
    [
        lambda a: a.list_team_members(TEAM),
        lambda a: a.create_pr_review_comment(REPO, 1, "b", "a.py", 1, "sha"),
    ],
)
async def test_failures_are_not_reported_as_success(call) -> None:
    handler, _ = _respond({"message": "no"}, 403)
    adapter = await _adapter(handler)
    with pytest.raises(VcsPermissionError):
        await call(adapter)
    await adapter.close()


async def test_malformed_payload_becomes_response_error() -> None:
    handler, _ = _respond({"unexpected": True})
    adapter = await _adapter(handler)
    with pytest.raises(VcsResponseError):
        await adapter.get_issue(REPO, 1)
    await adapter.close()


async def test_installation_is_looked_up_once_per_repository() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 7})
        return httpx.Response(200, json=_issue())

    adapter = await _adapter(handler, installation_id=None)
    await adapter.get_issue(REPO, 1)
    await adapter.get_issue(REPO, 1)

    assert paths.count("/repos/hiero/sdk/installation") == 1
    with pytest.raises(UnsupportedOperationError):
        await adapter.get_user("alice")
    await adapter.close()


async def test_list_issues_encodes_filters_and_excludes_pull_requests() -> None:
    handler, seen = _respond(
        [_issue(1, pull_request={}), _issue(2), _issue(3), _issue(4)]
    )
    adapter = await _adapter(handler)
    since = datetime(2026, 1, 1, tzinfo=UTC)

    issues = await adapter.list_issues(REPO, labels=("bug", "ui"), since=since, limit=2)

    assert [item.number for item in issues] == [2, 3]
    params = seen[0].url.params
    assert params["labels"] == "bug,ui"
    assert params["since"] == "2026-01-01T00:00:00+00:00"
    assert "limit" not in params
    assert await adapter.list_issues(REPO, until=since) == []
    await adapter.close()


async def test_truncated_collection_raises(monkeypatch) -> None:
    monkeypatch.setattr("app.vcs.github.adapter.MAX_PAGES", 2)
    handler, _ = _respond([{"login": str(i)} for i in range(100)])
    adapter = await _adapter(handler)
    with pytest.raises(VcsResponseError):
        await adapter.list_team_members(TEAM)
    await adapter.close()


async def test_add_label_can_create_a_missing_label() -> None:
    created: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200 if created else 404, json={})
        if request.url.path == "/repos/hiero/sdk/labels":
            created.append(json.loads(request.content))
        return httpx.Response(200, json={})

    adapter = await _adapter(handler)
    assert await adapter.add_label(REPO, 1, "new") is False
    assert await adapter.add_label(REPO, 1, "new", create_if_missing=True) is True
    assert created == [{"name": "new", "color": "ededed"}]
    await adapter.close()


async def test_pull_request_mapping_handles_list_payloads() -> None:
    handler, _ = _respond(
        [
            {
                "number": 5,
                "title": "Change ",
                "state": "closed",
                "user": None,
                "draft": False,
                "merged_at": NOW,
                "base": {"ref": "main"},
                "head": {"ref": "topic", "sha": "abc"},
                "labels": [{"name": "ready"}],
            }
        ]
    )
    adapter = await _adapter(handler)

    [pull] = await adapter.list_open_pull_requests(REPO)

    assert (pull.title, pull.merged, pull.author) == ("Change", True, None)
    assert (pull.base_branch, pull.head_revision, pull.labels) == (
        "main",
        "abc",
        ("ready",),
    )
    await adapter.close()


@pytest.mark.parametrize(
    "method, args, payload, check",
    [
        (
            "list_issue_comments",
            (REPO, 1),
            [{"id": 9, "body": None, "user": {"id": 1, "type": "Bot"}}],
            lambda r: r[0].comment_id == "9" and r[0].metadata["author_type"] == "Bot",
        ),
        (
            "list_issue_timeline",
            (REPO, 1),
            [{"event": "labeled", "label": {"name": "x"}, "created_at": NOW}],
            lambda r: r[0].subject == "x",
        ),
        ("list_labels", (REPO,), [{"name": "x"}], lambda r: r[0].name == "x"),
        (
            "list_pr_files",
            (REPO, 1),
            [{"filename": "a.py", "additions": 2}],
            lambda r: r[0].path == "a.py",
        ),
        (
            "list_commits",
            (REPO,),
            [{"sha": "abc", "commit": {"message": "m", "author": {"name": "n"}}}],
            lambda r: r[0].author.name == "n",
        ),
        (
            "list_pr_reviews",
            (REPO, 1),
            [{"state": "APPROVED", "user": {"login": "a"}}],
            lambda r: r[0].state == "approved",
        ),
        (
            "get_collaborator_permission",
            (REPO, "a"),
            {"permission": "write", "role_name": "maintain"},
            lambda r: (r.permission, r.role) == ("write", "maintain"),
        ),
        (
            "get_user",
            ("a",),
            {"id": 1, "login": "a"},
            lambda r: r.username == "a",
        ),
        (
            "list_check_runs",
            (REPO, "abc"),
            {"check_runs": [{"name": "ci", "status": "queued"}]},
            lambda r: r[0].revision == "abc",
        ),
        (
            "list_check_suites",
            (REPO, "abc"),
            {"check_suites": [{"id": 3, "status": "completed", "updated_at": NOW}]},
            lambda r: r[0].suite_id == "3" and r[0].completed_at is not None,
        ),
        (
            "get_combined_status",
            (REPO, "abc"),
            {
                "state": "success",
                "total_count": 1,
                "statuses": [{"context": "ci", "state": "success"}],
            },
            lambda r: r.state == "success" and r.statuses[0].revision == "abc",
        ),
        (
            "get_file_content",
            (REPO, "a.py"),
            {"encoding": "base64", "content": "eA=="},
            lambda r: r == "eA==",
        ),
    ],
)
async def test_operations_return_normalized_results(
    method, args, payload, check
) -> None:
    handler, _ = _respond(payload)
    adapter = await _adapter(handler)
    assert check(await getattr(adapter, method)(*args))
    await adapter.close()


@pytest.mark.parametrize(
    "method, args",
    [
        ("add_assignees", (REPO, 1, ["a"])),
        ("remove_assignees", (REPO, 1, ["a"])),
        ("remove_label", (REPO, 1, "x")),
        ("close_issue", (REPO, 1)),
        ("update_comment", (REPO, "9", "b")),
        ("request_reviewers", (REPO, 1, ["a"])),
    ],
)
async def test_mutations_reach_github(method, args) -> None:
    handler, seen = _respond({})
    adapter = await _adapter(handler)
    await getattr(adapter, method)(*args)
    assert seen[0].url.path.startswith("/repos/hiero/sdk/")
    await adapter.close()


async def test_missing_file_is_none_but_traversal_is_rejected() -> None:
    handler, seen = _respond({}, 404)
    adapter = await _adapter(handler)

    assert await adapter.get_file_content(REPO, "a.py") is None
    with pytest.raises(ValueError):
        await adapter.get_file_content(REPO, "../secrets")

    assert len(seen) == 1
    await adapter.close()


async def test_concurrent_first_calls_share_one_installation_lookup() -> None:
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        await asyncio.sleep(0.01)
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 7})
        return httpx.Response(200, json=_issue())

    adapter = await _adapter(handler, installation_id=None)
    await asyncio.gather(*(adapter.get_issue(REPO, 1) for _ in range(5)))

    assert paths.count("/repos/hiero/sdk/installation") == 1
    await adapter.close()


@pytest.mark.parametrize("first", ["network", 502, 429, 401])
async def test_installation_lookup_uses_the_retry_policy(monkeypatch, first) -> None:
    lookups = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal lookups
        if not request.url.path.endswith("/installation"):
            return httpx.Response(200, json=_issue())
        lookups += 1
        if lookups > 1:
            return httpx.Response(200, json={"id": 7})
        if first == "network":
            raise httpx.ConnectError("down", request=request)
        return httpx.Response(first, json={}, headers={"Retry-After": "1"})

    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr("app.vcs.github.client.asyncio.sleep", no_sleep)
    adapter = await _adapter(handler, installation_id=None)

    assert (await adapter.get_issue(REPO, 1)).number == 1
    assert lookups == 2
    await adapter.close()


async def test_failed_lookup_is_not_cached() -> None:
    answers = [httpx.Response(404, json={}), httpx.Response(200, json={"id": 7})]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/installation"):
            return answers.pop(0)
        return httpx.Response(200, json=_issue())

    adapter = await _adapter(handler, installation_id=None)
    with pytest.raises(VcsNotFoundError):
        await adapter.get_issue(REPO, 1)
    assert (await adapter.get_issue(REPO, 1)).number == 1
    await adapter.close()


async def test_concurrent_401s_refresh_the_token_once() -> None:
    mints = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal mints
        await asyncio.sleep(0.01)
        if request.url.path.endswith("/access_tokens"):
            mints += 1
            return httpx.Response(201, json={"token": "fresh"})
        if request.headers["Authorization"] == "Bearer token":
            return httpx.Response(401, json={})
        return httpx.Response(200, json=_issue())

    adapter = await _adapter(handler)
    adapter.client._make_jwt = lambda: "app-jwt"
    await asyncio.gather(*(adapter.get_issue(REPO, 1) for _ in range(5)))

    assert mints == 1
    await adapter.close()


async def test_collection_spans_pages_in_order() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        size = 100 if page == 1 else 3
        return httpx.Response(200, json=[{"name": f"{page}-{i}"} for i in range(size)])

    adapter = await _adapter(handler)
    labels = await adapter.list_labels(REPO)

    assert len(labels) == 103
    assert labels[-1].name == "2-2"
    await adapter.close()


@pytest.mark.parametrize(
    "method, args, verb, path, body",
    [
        ("post_comment", (REPO, 1, "hi"), "POST", "issues/1/comments", {"body": "hi"}),
        (
            "update_comment",
            (REPO, "9", "hi"),
            "PATCH",
            "issues/comments/9",
            {"body": "hi"},
        ),
        (
            "add_assignees",
            (REPO, 1, ["a"]),
            "POST",
            "issues/1/assignees",
            {"assignees": ["a"]},
        ),
        (
            "remove_assignees",
            (REPO, 1, ["a"]),
            "DELETE",
            "issues/1/assignees",
            {"assignees": ["a"]},
        ),
        ("remove_label", (REPO, 1, "x y"), "DELETE", "issues/1/labels/x y", None),
        (
            "close_issue",
            (REPO, 1),
            "PATCH",
            "issues/1",
            {"state": "closed", "state_reason": "not_planned"},
        ),
        (
            "request_reviewers",
            (REPO, 1, ["a"]),
            "POST",
            "pulls/1/requested_reviewers",
            {"reviewers": ["a"]},
        ),
        (
            "create_pr_review_comment",
            (REPO, 1, "b", "src/a.py", 3, "abc"),
            "POST",
            "pulls/1/comments",
            {
                "body": "b",
                "path": "src/a.py",
                "line": 3,
                "side": "RIGHT",
                "commit_id": "abc",
            },
        ),
    ],
)
async def test_mutation_sends_the_expected_request(
    method, args, verb, path, body
) -> None:
    handler, seen = _respond({})
    adapter = await _adapter(handler)
    await getattr(adapter, method)(*args)

    [request] = seen
    assert (request.method, request.url.path) == (verb, f"/repos/hiero/sdk/{path}")
    assert (json.loads(request.content) if request.content else None) == body
    await adapter.close()


@pytest.mark.parametrize(
    "method, args",
    [
        ("remove_label", (REPO, 1, ".")),
        ("remove_label", (REPO, 1, "..")),
        ("remove_label", (REPO, 1, "")),
        ("add_label", (REPO, 1, " ")),
        ("post_comment", (REPO, 1, "")),
        ("add_assignees", (REPO, 1, "alice")),
        ("request_reviewers", (REPO, 1, [""])),
        ("create_pr_review_comment", (REPO, 1, "b", "", 1, "abc")),
        ("create_pr_review_comment", (REPO, 1, "b", "../a", 1, "abc")),
        ("create_pr_review_comment", (REPO, 1, "b", "a.py", 1, " ")),
    ],
)
async def test_invalid_input_never_reaches_github(method, args) -> None:
    handler, seen = _respond({})
    adapter = await _adapter(handler)

    with pytest.raises((TypeError, ValueError)):
        await getattr(adapter, method)(*args)

    assert seen == []
    await adapter.close()


async def test_get_user_uses_the_supplied_installation_without_a_lookup() -> None:
    handler, seen = _respond({"id": 1, "login": "alice"})
    adapter = await _adapter(handler)

    assert (await adapter.get_user("alice")).username == "alice"
    assert [request.url.path for request in seen] == ["/users/alice"]
    await adapter.close()


@pytest.mark.parametrize(
    "payload",
    [
        {"state": "success"},
        {"state": "success", "statuses": {}},
        {"state": "success", "statuses": ["ci"]},
    ],
)
async def test_malformed_statuses_become_response_errors(payload) -> None:
    handler, _ = _respond(payload)
    adapter = await _adapter(handler)
    with pytest.raises(VcsResponseError):
        await adapter.get_combined_status(REPO, "abc")
    await adapter.close()


async def test_comments_are_complete_by_default(monkeypatch) -> None:
    handler, _ = _respond([{"id": i} for i in range(100)])
    adapter = await _adapter(handler)
    original = adapter.client.paginate

    async def two_pages(*args, **kwargs):
        return await original(*args, **{**kwargs, "max_pages": 2})

    monkeypatch.setattr(adapter.client, "paginate", two_pages)

    with pytest.raises(VcsResponseError):
        await adapter.list_issue_comments(REPO, 1)
    partial = await adapter.list_issue_comments(REPO, 1, require_complete=False)
    assert len(partial) == 200
    await adapter.close()


@pytest.mark.parametrize(
    "method, cap, field",
    [("list_pr_commits", 250, "commits"), ("list_pr_files", 3000, "changed_files")],
)
@pytest.mark.parametrize("extra", [0, 1])
async def test_github_pull_request_caps_are_detected(method, cap, field, extra) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls/1"):
            return httpx.Response(200, json={field: cap + extra})
        start = (int(request.url.params["page"]) - 1) * 100
        return httpx.Response(
            200,
            json=[
                {"sha": str(i), "filename": str(i)}
                for i in range(start, min(start + 100, cap))
            ],
        )

    adapter = await _adapter(handler)
    if extra:
        with pytest.raises(VcsResponseError):
            await getattr(adapter, method)(REPO, 1)
    else:
        assert len(await getattr(adapter, method)(REPO, 1)) == cap
    await adapter.close()


async def test_large_file_is_read_through_the_blob_api() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/git/blobs/" in request.url.path:
            return httpx.Response(200, json={"encoding": "base64", "content": "eA=="})
        return httpx.Response(
            200,
            json={"type": "file", "encoding": "none", "content": "", "sha": "abc"},
        )

    adapter = await _adapter(handler)
    assert await adapter.get_file_content(REPO, "big.bin") == "eA=="
    await adapter.close()


async def test_directory_is_not_reported_as_a_file() -> None:
    handler, _ = _respond([{"type": "file"}])
    adapter = await _adapter(handler)
    with pytest.raises(VcsResponseError):
        await adapter.get_file_content(REPO, "src")
    await adapter.close()


def _installation_handler(current: list[int], calls: list[str]):
    """Serve a repository whose live installation is ``current[0]``."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("/installation"):
            return httpx.Response(200, json={"id": current[0]})
        if request.headers["Authorization"] != f"Bearer token-{current[0]}":
            return httpx.Response(404, json={})
        if "/contents/" in path:
            return httpx.Response(200, json={"encoding": "base64", "content": "eA=="})
        return httpx.Response(200, json=_issue())

    return handler


async def _reinstallable(current: list[int], calls: list[str]) -> GitHubAdapter:
    adapter = await _adapter(
        _installation_handler(current, calls), installation_id=None
    )
    for installation in (7, 8):
        adapter.client._installation_tokens[installation] = (
            f"token-{installation}",
            9e12,
        )
    return adapter


async def test_refused_request_drops_the_cached_installation() -> None:
    current, calls = [7], []
    adapter = await _reinstallable(current, calls)
    await adapter.get_issue(REPO, 1)
    current[0] = 8

    with pytest.raises(VcsNotFoundError):
        await adapter.get_issue(REPO, 1)
    assert (await adapter.get_issue(REPO, 1)).number == 1
    await adapter.close()


async def test_stale_installation_does_not_make_a_file_look_absent() -> None:
    current, calls = [7], []
    adapter = await _reinstallable(current, calls)
    await adapter.get_file_content(REPO, "a.py")
    current[0] = 8

    assert await adapter.get_file_content(REPO, "a.py") == "eA=="
    await adapter.close()


async def test_cached_installation_expires(monkeypatch) -> None:
    clock = [0.0]
    monkeypatch.setattr("app.vcs.github.adapter.time.monotonic", lambda: clock[0])
    current, calls = [7], []
    adapter = await _reinstallable(current, calls)
    await adapter.get_issue(REPO, 1)
    clock[0] = 301.0
    await adapter.get_issue(REPO, 1)

    assert calls.count("/repos/hiero/sdk/installation") == 2
    await adapter.close()


@pytest.mark.parametrize(
    "refused_path, kept",
    [
        ("/repos/Hiero/SDK/issues/1", {"other", "team"}),
        ("/orgs/hiero/teams/core/members", {"sdk", "other"}),
        ("/app/installations/7/access_tokens", {"other"}),
        ("/users/alice", {"sdk", "other", "team"}),
    ],
)
async def test_refusal_only_drops_the_affected_installations(
    refused_path, kept
) -> None:
    adapter = GitHubAdapter()
    keys = {
        "sdk": "/repos/hiero/sdk/installation",
        "other": "/repos/hiero/other/installation",
        "team": "/orgs/hiero/installation",
    }
    ids = {"sdk": 7, "other": 8, "team": 7}
    adapter._installation_ids = {keys[n]: (ids[n], 9e12) for n in keys}

    adapter._forget_installations(refused_path)

    assert set(adapter._installation_ids) == {keys[name] for name in kept}
    await adapter.close()
