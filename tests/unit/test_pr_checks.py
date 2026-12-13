# tests/unit/test_pr_checks.py — shared helpers used by both PR workflows (issue #123)

import pytest

from app.utils.pr_checks import commits_have_signoff, is_test_file


@pytest.mark.parametrize(
    "filename, expected",
    [
        ("tests/unit/test_foo.py", True),
        ("test/foo.js", True),
        ("app/foo_test.py", True),
        ("test_foo.py", True),
        ("web/src/a.test.ts", True),
        ("web/src/a.spec.tsx", True),
        ("web/__tests__/a.js", True),
        ("service_test.go", True),
        ("spec/payment_spec.rb", True),
        ("lib/ruby/worker_test.rb", True),
        ("lib/ruby/test_worker.rb", True),
        ("crates/core/src/parser_test.rs", True),
        ("backend/OrdersTests.cs", True),
        ("src/com/example/PaymentTest.java", True),
        ("src/com/example/TestPayment.java", True),
        ("src/com/example/PaymentTests.java", True),
        ("swift/PaymentTests.swift", True),
        ("swift/PaymentTest.swift", True),
        ("native/test_payment.c", True),
        ("native/payment_test.cpp", True),
        ("native/test_payment.cc", True),
        ("native/payment_test.cxx", True),
        ("modules/test/gateway/api.go", True),
        ("service/fixtures/math.spec.mjs", True),
        # false positives the unanchored regexes used to accept
        ("contest/app.py", False),
        ("contest_utils.py", False),
        ("src/latest/handler.py", False),
        ("app/attest.py", False),
        ("app/main.py", False),
        ("test_utils/ordinary.py", False),
        ("client.test/helpers.js", False),
        ("/tests/test_foo.py", False),
        ("./tests/test_foo.py", False),
        ("src/../tests/test_foo.py", False),
        ("src//tests/test_foo.py", False),
        ("", False),
    ],
)
def test_is_test_file(filename, expected):
    assert is_test_file(filename) is expected


def test_custom_test_file_globs_replace_defaults():
    patterns = ["checks/**/*.scenario"]
    assert is_test_file("checks/main.scenario", patterns)
    assert is_test_file("checks/payments/card.scenario", patterns)
    assert not is_test_file("other/checks/card.scenario", patterns)
    assert not is_test_file("tests/test_payments.py", patterns)
    assert not is_test_file("tests/test_payments.py", [])


@pytest.mark.parametrize(
    "filename, pattern, expected",
    [
        ("checks/main.scenario", "checks/**/main.scenario", True),
        ("checks/a/b/main.scenario", "checks/**/main.scenario", True),
        ("checks/main.scenario", "checks/**/**/main.scenario", True),
        ("checks/a/b/main.scenario", "**/checks/**/main.scenario", True),
        ("checks/a/b/c/d/e/f/g/h/main.scenario", "**/**/**/other.scenario", False),
        ("checks/main.scenario", "checks/*.scenario", True),
        ("checks/a/main.scenario", "checks/*.scenario", False),
        ("checks/case1.scenario", "checks/case?.scenario", True),
        ("checks/case12.scenario", "checks/case?.scenario", False),
        ("checks/case2.scenario", "checks/case[12].scenario", True),
        ("checks/case3.scenario", "checks/case[12].scenario", False),
    ],
)
def test_custom_path_globs(filename, pattern, expected):
    assert is_test_file(filename, [pattern]) is expected


def _commit(message, parents=1):
    return {"commit": {"message": message}, "parents": [{}] * parents}


def test_signoff_present():
    assert commits_have_signoff(
        [_commit("fix\n\nSigned-off-by: Alice <alice@example.com>")]
    )


def test_signoff_is_case_insensitive():
    assert commits_have_signoff(
        [_commit("fix\n\nsigned-off-by: Alice <alice@example.com>")]
    )


def test_missing_signoff_on_any_commit_fails():
    assert not commits_have_signoff(
        [_commit("a\n\nSigned-off-by: A <a@b.co>"), _commit("b")]
    )


def test_merge_commits_are_ignored():
    assert commits_have_signoff(
        [
            _commit("a\n\nSigned-off-by: A <a@b.co>"),
            _commit("Merge branch 'main'", parents=2),
        ]
    )


@pytest.mark.parametrize("commits", [[], [_commit("Merge x", parents=2)]])
def test_no_non_merge_commits_is_not_a_pass(commits):
    assert commits_have_signoff(commits) is False
