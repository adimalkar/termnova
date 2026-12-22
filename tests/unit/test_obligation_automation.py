"""Unit tests for ObligationAutomationService scheduling guards and validation."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy.dialects import postgresql

from termnova.obligations.automation import (
    ACTIVE_STATES,
    TERMINAL_STATES,
    ObligationAutomationService,
)


class _EmptyScalarsResult:
    def all(self) -> list[object]:
        return []


class _RecordingAsyncSession:
    def __init__(self) -> None:
        self.statements: list[object] = []

    async def scalars(self, statement: object) -> _EmptyScalarsResult:
        self.statements.append(statement)
        return _EmptyScalarsResult()

    def add(self, obj: object) -> None:
        raise AssertionError(f"Unexpected add call: {obj!r}")

    async def flush(self) -> None:
        raise AssertionError("Unexpected flush call")


@pytest.mark.unit
async def test_schedule_alerts_instance_query_joins_active_tenant_scoped_parent() -> None:
    session = _RecordingAsyncSession()
    org_id = uuid.uuid4()
    service = ObligationAutomationService(session, org_id)  # type: ignore[arg-type]

    created = await service._schedule_alerts(horizon_end=datetime(2026, 10, 1, tzinfo=UTC))

    assert created == 0
    assert len(session.statements) == 2

    instance_sql = str(
        session.statements[1].compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "JOIN obligations ON obligations.id = obligation_instances.obligation_id" in instance_sql
    assert f"obligation_instances.organization_id = '{org_id}'" in instance_sql
    assert f"obligations.organization_id = '{org_id}'" in instance_sql
    for state in ACTIVE_STATES:
        assert f"'{state}'" in instance_sql
    for state in TERMINAL_STATES:
        assert f"'{state}'" not in instance_sql


@pytest.mark.unit
@pytest.mark.parametrize(
    ("now", "horizon_days", "lookback_days", "message"),
    [
        (datetime(2026, 9, 12, 12), 30, 0, "must include a timezone"),
        (datetime(2026, 9, 12, 12, tzinfo=UTC), 0, 0, "between 1 and 366 days"),
        (datetime(2026, 9, 12, 12, tzinfo=UTC), 30, -1, "between 1 and 366 days"),
        (datetime(2026, 9, 12, 12, tzinfo=UTC), 366, 1, "between 1 and 366 days"),
    ],
)
async def test_run_cycle_rejects_invalid_window_inputs(
    now: datetime,
    horizon_days: int,
    lookback_days: int,
    message: str,
) -> None:
    service = ObligationAutomationService(_RecordingAsyncSession(), uuid.uuid4())  # type: ignore[arg-type]

    with pytest.raises(ValueError, match=message):
        await service.run_cycle(
            now=now,
            horizon_days=horizon_days,
            lookback_days=lookback_days,
        )
