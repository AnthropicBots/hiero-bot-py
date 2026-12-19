# tests/unit/test_ai_reviewer.py

import json

import pytest

from app.ai import reviewer as reviewer_module
from app.ai.backends import (
    BackendError,
    BackendPermanentError,
    BackendTransientError,
    BackendUnavailable,
    ReviewBackend,
)
from app.ai.reviewer import AIReviewer
from app.config.schema import AIReviewConfig

CFG = AIReviewConfig(enabled=True, max_comments=5, focus_areas=["security", "logic"])
DIFFS = [{"path": "src/auth.py", "diff": "+password = 'admin123'"}]


class StubBackend(ReviewBackend):
    """A backend that replays canned responses, so no provider SDK is involved."""

    name = "stub"

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.close_calls = 0

    @classmethod
    def available(cls):
        return True

    async def complete(self, request):
        self.requests.append(request)
        result = self.responses.pop(0) if self.responses else ""
        if isinstance(result, Exception):
            raise result
        return result

    async def close(self):
        self.close_calls += 1


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    monkeypatch.setattr(reviewer_module, "RETRY_BASE_DELAY", 0)


def review_json(**overrides):
    payload = {
        "summary": "Hardcoded credential found.",
        "verdict": "request_changes",
        "score": 35,
        "comments": [
            {
                "path": "src/auth.py",
                "line": 1,
                "body": "Never hardcode passwords.",
                "severity": "error",
            }
        ],
    }
    payload.update(overrides)
    return json.dumps(payload)


# ── Review flow ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_raises_when_disabled():
    disabled = AIReviewConfig(enabled=False)
    with pytest.raises(ValueError, match="disabled"):
        await AIReviewer(StubBackend()).review(disabled, "title", "body", DIFFS)


@pytest.mark.asyncio
async def test_returns_parsed_review():
    result = await AIReviewer(StubBackend(review_json())).review(
        CFG, "feat: auth", "Adds login", DIFFS
    )

    assert result["verdict"] == "request_changes"
    assert result["score"] == 35
    assert len(result["comments"]) == 1
    assert result["comments"][0]["severity"] == "error"


@pytest.mark.asyncio
async def test_strips_markdown_fences():
    fenced = '```json\n{"summary":"ok","verdict":"approve","score":90,"comments":[]}\n```'

    result = await AIReviewer(StubBackend(fenced)).review(CFG, "PR", "", DIFFS)

    assert result["verdict"] == "approve"
    assert result["score"] == 90


@pytest.mark.asyncio
async def test_request_carries_config_model_and_timeout():
    backend = StubBackend(review_json())
    cfg = AIReviewConfig(enabled=True, model="local-model:7b", timeout_seconds=120)

    await AIReviewer(backend).review(cfg, "PR", "", DIFFS)

    assert backend.requests[0].model == "local-model:7b"
    assert backend.requests[0].timeout_seconds == 120


@pytest.mark.asyncio
async def test_logs_provider_and_model(hiero_caplog):
    import logging

    backend = StubBackend(review_json())
    cfg = AIReviewConfig(
        enabled=True,
        model="local-model:7b",
        provider="auto",
    )

    with hiero_caplog.at_level(logging.INFO, logger="hiero.ai.reviewer"):
        await AIReviewer(backend).review(cfg, "PR", "", DIFFS)

    assert "provider=stub" in hiero_caplog.text
    assert "model=local-model:7b" in hiero_caplog.text


@pytest.mark.asyncio
async def test_logs_configured_provider_and_model_on_backend_creation(
    monkeypatch, hiero_caplog
):
    import logging

    class ConfiguredBackend(StubBackend):
        name = "anthropic"

    backend = ConfiguredBackend(review_json())
    requested_providers = []

    def fake_build_backend(provider):
        requested_providers.append(provider)
        return backend

    monkeypatch.setattr(reviewer_module, "build_backend", fake_build_backend)

    cfg = AIReviewConfig(
        enabled=True,
        model="claude-test-model",
        provider="anthropic",
    )

    with hiero_caplog.at_level(logging.INFO, logger="hiero.ai.reviewer"):
        await AIReviewer().review(cfg, "PR", "", DIFFS)

    assert requested_providers == ["anthropic"]
    assert "provider=anthropic" in hiero_caplog.text
    assert "model=claude-test-model" in hiero_caplog.text


@pytest.mark.asyncio
async def test_request_does_not_force_temperature():
    backend = StubBackend(review_json())

    await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert backend.requests[0].temperature is None


@pytest.mark.asyncio
async def test_prompt_contains_the_diff():
    backend = StubBackend(review_json())

    await AIReviewer(backend).review(CFG, "feat: auth", "Adds login", DIFFS)

    assert "src/auth.py" in backend.requests[0].prompt
    assert "admin123" in backend.requests[0].prompt


# ── Failure handling ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_graceful_fallback_on_backend_error():
    backend = StubBackend(BackendError("network"))

    result = await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert result["verdict"] == "comment"
    assert result["comments"] == []
    assert result["score"] == 50
    assert len(backend.requests) == 1


@pytest.mark.asyncio
async def test_transient_failures_are_retried():
    backend = StubBackend(
        BackendTransientError("429"),
        review_json(),
    )

    result = await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert result["score"] == 35
    assert len(backend.requests) == 2


@pytest.mark.asyncio
async def test_permanent_failures_are_not_retried():
    backend = StubBackend(
        BackendPermanentError("401 unauthorized"),
        review_json(),
        review_json(),
    )

    result = await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert result["verdict"] == "comment"
    assert result["score"] == 50
    assert len(backend.requests) == 1


@pytest.mark.asyncio
async def test_retry_count_is_configurable():
    cfg = AIReviewConfig(enabled=True, max_retries=4)
    backend = StubBackend(
        BackendTransientError("boom 1"),
        BackendTransientError("boom 2"),
        BackendTransientError("boom 3"),
        BackendTransientError("boom 4"),
        BackendTransientError("boom 5"),
    )

    await AIReviewer(backend).review(cfg, "PR", "", DIFFS)

    assert len(backend.requests) == 5


@pytest.mark.asyncio
async def test_zero_retries_means_one_attempt():
    cfg = AIReviewConfig(enabled=True, max_retries=0)
    backend = StubBackend(
        BackendTransientError("temporary failure"),
        review_json(),
    )

    result = await AIReviewer(backend).review(cfg, "PR", "", DIFFS)

    assert result["verdict"] == "comment"
    assert len(backend.requests) == 1


@pytest.mark.asyncio
async def test_misconfiguration_is_not_retried():
    """A missing API key will not fix itself; retrying just delays the PR."""
    backend = StubBackend(
        BackendUnavailable("no key"),
        BackendUnavailable("no key"),
        BackendUnavailable("no key"),
    )

    result = await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert result["score"] == 50
    assert len(backend.requests) == 1


@pytest.mark.asyncio
async def test_unexpected_errors_do_not_escape_or_retry():
    backend = StubBackend(RuntimeError("something odd"))

    result = await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert result["verdict"] == "comment"
    assert len(backend.requests) == 1


@pytest.mark.asyncio
async def test_final_transient_failure_returns_fallback():
    cfg = AIReviewConfig(enabled=True, max_retries=2)
    backend = StubBackend(
        BackendTransientError("temporary 1"),
        BackendTransientError("temporary 2"),
        BackendTransientError("temporary 3"),
        review_json(),
    )

    result = await AIReviewer(backend).review(cfg, "PR", "", DIFFS)

    assert result["verdict"] == "comment"
    assert result["score"] == 50
    assert len(backend.requests) == 3


@pytest.mark.asyncio
async def test_backend_close_is_forwarded():
    backend = StubBackend(review_json())
    reviewer = AIReviewer(backend)

    await reviewer.review(CFG, "PR", "", DIFFS)
    await reviewer.close()

    assert backend.close_calls == 1


@pytest.mark.asyncio
async def test_close_without_backend_is_safe():
    await AIReviewer().close()


@pytest.mark.asyncio
async def test_unparseable_response_degrades_gracefully():
    result = await AIReviewer(StubBackend("I'm afraid I can't do that")).review(
        CFG, "PR", "", DIFFS
    )

    assert result["verdict"] == "comment"
    assert result["comments"] == []


# ── Parsing ───────────────────────────────────────────────────


def test_parse_invalid_verdict_defaults_to_comment():
    r = AIReviewer(StubBackend())
    result = r._parse('{"summary":"x","verdict":"blah","score":50,"comments":[]}')
    assert result["verdict"] == "comment"


def test_parse_clamps_score():
    r = AIReviewer(StubBackend())
    result = r._parse('{"summary":"x","verdict":"approve","score":999,"comments":[]}')
    assert result["score"] == 100

    result2 = r._parse('{"summary":"x","verdict":"approve","score":-50,"comments":[]}')
    assert result2["score"] == 0


def test_parse_caps_comments_at_20():
    many = [
        {
            "path": f"f{i}.py",
            "line": i + 1,
            "body": "issue",
            "severity": "info",
        }
        for i in range(30)
    ]
    r = AIReviewer(StubBackend())
    result = r._parse(
        json.dumps(
            {
                "summary": "many issues",
                "verdict": "request_changes",
                "score": 20,
                "comments": many,
            }
        )
    )
    assert len(result["comments"]) <= 20


def test_parse_filters_empty_comments():
    r = AIReviewer(StubBackend())
    result = r._parse(
        json.dumps(
            {
                "summary": "ok",
                "verdict": "comment",
                "score": 50,
                "comments": [
                    {
                        "path": "",
                        "line": 1,
                        "body": "has no path",
                        "severity": "info",
                    },
                    {
                        "path": "real.py",
                        "line": 1,
                        "body": "",
                        "severity": "info",
                    },
                    {
                        "path": "real.py",
                        "line": 2,
                        "body": "valid comment",
                        "severity": "warning",
                    },
                ],
            }
        )
    )
    assert len(result["comments"]) == 1
    assert result["comments"][0]["body"] == "valid comment"

# ── Failure marking (issue #124) ──────────────────────────────


@pytest.mark.asyncio
async def test_backend_failure_marks_result_as_failed():
    backend = StubBackend(BackendError("network"))

    result = await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert result["failed"] is True


@pytest.mark.asyncio
async def test_unparseable_response_marks_result_as_failed():
    backend = StubBackend("this is not json at all")

    result = await AIReviewer(backend).review(CFG, "PR", "", DIFFS)

    assert result["failed"] is True


@pytest.mark.asyncio
async def test_successful_review_is_not_marked_failed():
    result = await AIReviewer(StubBackend(review_json())).review(
        CFG, "PR", "", DIFFS
    )

    assert result["failed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {},
        {"summary": "ok", "verdict": "approve", "comments": []},
        {"summary": "ok", "verdict": "approve", "score": "50", "comments": []},
        {"summary": "ok", "verdict": "approve", "score": 80},
    ],
)
async def test_incomplete_review_is_marked_failed(response):
    result = await AIReviewer(StubBackend(json.dumps(response))).review(
        CFG, "PR", "", DIFFS
    )

    assert result["failed"] is True
    assert result["comments"] == []
    assert result["verdict"] == "comment"


@pytest.mark.parametrize(
    "invalid_line",
    [
        None,
        True,
        False,
        12.5,
        12.0,
        [],
        {"start": 1},
        "",
        "   ",
        "N/A",
        "10-12",
        "12.5",
        "1_000",
        "9" * 5000,
    ],
)
def test_parse_skips_comment_with_invalid_line_and_preserves_review(invalid_line):
    r = AIReviewer(StubBackend())
    result = r._parse(
        json.dumps(
            {
                "summary": "Overall solid change.",
                "verdict": "request_changes",
                "score": 68,
                "comments": [
                    {
                        "path": "src/bad.py",
                        "line": invalid_line,
                        "body": "Malformed line comment",
                        "severity": "warning",
                    },
                    {
                        "path": "src/good.py",
                        "line": 14,
                        "body": "Valid sibling comment",
                        "severity": "error",
                    },
                ],
            }
        )
    )

    assert result["failed"] is False
    assert result["summary"] == "Overall solid change."
    assert result["verdict"] == "request_changes"
    assert result["score"] == 68
    assert result["comments"] == [
        {
            "path": "src/good.py",
            "line": 14,
            "body": "Valid sibling comment",
            "severity": "error",
        }
    ]


@pytest.mark.parametrize(
    ("raw_line", "expected_line"),
    [
        (1, 1),
        (42, 42),
        (0, 1),
        (-5, 1),
        ("42", 42),
        (" 7 ", 7),
        ("+15", 15),
        ("0", 1),
        ("-3", 1),
    ],
)
def test_parse_accepts_and_clamps_valid_comment_lines(raw_line, expected_line):
    r = AIReviewer(StubBackend())
    result = r._parse(
        json.dumps(
            {
                "summary": "Checked line normalization.",
                "verdict": "comment",
                "score": 80,
                "comments": [
                    {
                        "path": "src/app.py",
                        "line": raw_line,
                        "body": "Check this line",
                        "severity": "info",
                    }
                ],
            }
        )
    )

    assert result["failed"] is False
    assert len(result["comments"]) == 1
    assert result["comments"][0]["line"] == expected_line


def test_parse_defaults_omitted_comment_line_to_one():
    r = AIReviewer(StubBackend())
    result = r._parse(
        json.dumps(
            {
                "summary": "Missing line key defaults to 1.",
                "verdict": "comment",
                "score": 75,
                "comments": [
                    {
                        "path": "src/app.py",
                        "body": "No line provided",
                        "severity": "unknown-level",
                    }
                ],
            }
        )
    )

    assert result["failed"] is False
    assert result["comments"] == [
        {
            "path": "src/app.py",
            "line": 1,
            "body": "No line provided",
            "severity": "info",
        }
    ]


@pytest.mark.asyncio
async def test_review_flow_survives_invalid_comment_line_with_stub_backend():
    payload = json.dumps(
        {
            "summary": "Needs one fix.",
            "verdict": "request_changes",
            "score": 60,
            "comments": [
                {
                    "path": "src/auth.py",
                    "line": None,
                    "body": "General file feedback",
                    "severity": "info",
                },
                {
                    "path": "src/auth.py",
                    "line": " 1 ",
                    "body": "Hardcoded password.",
                    "severity": "error",
                },
            ],
        }
    )

    result = await AIReviewer(StubBackend(payload)).review(
        CFG, "fix: auth", "Updates auth", DIFFS
    )

    assert result["failed"] is False
    assert result["summary"] == "Needs one fix."
    assert result["verdict"] == "request_changes"
    assert result["score"] == 60
    assert result["comments"] == [
        {
            "path": "src/auth.py",
            "line": 1,
            "body": "Hardcoded password.",
            "severity": "error",
        }
    ]


def test_parse_skips_comment_with_unquoted_oversized_int_line():
    oversized = "9" * 5000
    raw_json = (
        "{"
        '"summary": "Overall solid change.", '
        '"verdict": "request_changes", '
        '"score": 68, '
        '"comments": ['
        f'{{"path": "src/bad.py", "line": {oversized}, "body": "Huge int line", "severity": "warning"}}, '
        '{"path": "src/good.py", "line": 14, "body": "Valid sibling comment", "severity": "error"}'
        "]"
        "}"
    )

    result = AIReviewer(StubBackend())._parse(raw_json)

    assert result["failed"] is False
    assert result["summary"] == "Overall solid change."
    assert result["verdict"] == "request_changes"
    assert result["score"] == 68
    assert result["comments"] == [
        {
            "path": "src/good.py",
            "line": 14,
            "body": "Valid sibling comment",
            "severity": "error",
        }
    ]
