from datetime import UTC, datetime

import pytest

from app.vcs.models import CiStatus, CombinedCiStatus
from app.vcs.types import RepositoryRef


def test_combined_ci_status_stores_aggregate_and_individual_statuses() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )
    updated_at = datetime(2026, 12, 28, tzinfo=UTC)
    status = CiStatus(
        context="unit-tests",
        state="success",
        revision="abc123",
    )

    combined = CombinedCiStatus(
        repository=repository,
        revision="abc123",
        state="success",
        statuses=(status,),
        total_count=1,
        updated_at=updated_at,
    )

    assert combined.repository == repository
    assert combined.revision == "abc123"
    assert combined.state == "success"
    assert combined.statuses == (status,)
    assert combined.total_count == 1
    assert combined.updated_at == updated_at


def test_combined_ci_status_supports_empty_status_collection() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )

    combined = CombinedCiStatus(
        repository=repository,
        revision="abc123",
        state="pending",
    )

    assert combined.statuses == ()
    assert combined.total_count is None
    assert combined.updated_at is None


def test_combined_ci_status_is_immutable() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )
    combined = CombinedCiStatus(
        repository=repository,
        revision="abc123",
        state="success",
    )

    try:
        combined.state = "failure"
    except AttributeError:
        pass
    else:
        raise AssertionError("CombinedCiStatus must be immutable")


@pytest.mark.parametrize(
    ("revision", "state"),
    [
        ("", "success"),
        (" abc123", "success"),
        ("abc123 ", "success"),
        ("abc123", ""),
        ("abc123", " success"),
        ("abc123", "success "),
    ],
)
def test_combined_ci_status_rejects_invalid_revision_or_state(
    revision: str,
    state: str,
) -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )

    with pytest.raises(ValueError):
        CombinedCiStatus(
            repository=repository,
            revision=revision,
            state=state,
        )


@pytest.mark.parametrize("total_count", [-1, 0])
def test_combined_ci_status_rejects_invalid_total_count(
    total_count: int,
) -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )
    status = CiStatus(
        context="unit-tests",
        state="success",
    )

    with pytest.raises(ValueError):
        CombinedCiStatus(
            repository=repository,
            revision="abc123",
            state="success",
            statuses=(status,),
            total_count=total_count,
        )


def test_combined_ci_status_allows_partial_status_collection() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )
    status = CiStatus(
        context="unit-tests",
        state="success",
    )

    combined = CombinedCiStatus(
        repository=repository,
        revision="abc123",
        state="success",
        statuses=(status,),
        total_count=5,
    )

    assert len(combined.statuses) == 1
    assert combined.total_count == 5


def test_combined_ci_status_normalizes_statuses_to_tuple() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )
    status = CiStatus(
        context="unit-tests",
        state="success",
        revision="abc123",
    )
    statuses = [status]

    combined = CombinedCiStatus(
        repository=repository,
        revision="abc123",
        state="success",
        statuses=statuses,
    )

    statuses.clear()

    assert combined.statuses == (status,)
    assert isinstance(combined.statuses, tuple)


def test_combined_ci_status_rejects_child_from_different_repository() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )
    other_repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="other-project",
    )

    status = CiStatus(
        context="unit-tests",
        state="success",
        repository=other_repository,
    )

    with pytest.raises(
        ValueError,
        match="CI status repository must match",
    ):
        CombinedCiStatus(
            repository=repository,
            revision="abc123",
            state="success",
            statuses=(status,),
        )


def test_combined_ci_status_rejects_child_from_different_revision() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )

    status = CiStatus(
        context="unit-tests",
        state="success",
        revision="different-revision",
    )

    with pytest.raises(
        ValueError,
        match="CI status revision must match",
    ):
        CombinedCiStatus(
            repository=repository,
            revision="abc123",
            state="success",
            statuses=(status,),
        )


def test_combined_ci_status_accepts_child_without_repository_or_revision() -> None:
    repository = RepositoryRef(
        forge="github.com",
        owner="example",
        name="project",
    )

    status = CiStatus(
        context="unit-tests",
        state="success",
    )

    combined = CombinedCiStatus(
        repository=repository,
        revision="abc123",
        state="success",
        statuses=(status,),
    )

    assert combined.statuses == (status,)
