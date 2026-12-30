"""Unit tests for GET /api/v1/negotiations/{track_id}/diff."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient

from termnova.api.dependencies import get_db, get_tenant_context
from termnova.api.main import create_app
from termnova.config import Settings
from termnova.db.models import Chunk, NegotiationChange, NegotiationVersion
from termnova.security.tenancy import TenantContext


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._rows)

    def scalar_one_or_none(self) -> Any | None:
        return self._rows[0] if self._rows else None


class _QueuedAsyncSession:
    def __init__(self, queued_results: list[_FakeResult]) -> None:
        self._queued_results = list(queued_results)
        self.execute_count = 0

    async def execute(self, _stmt: Any) -> _FakeResult:
        self.execute_count += 1
        if not self._queued_results:
            raise AssertionError("Unexpected extra database execute() call")
        return self._queued_results.pop(0)


def _tenant() -> TenantContext:
    return TenantContext(
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_external_id="org-test",
        membership_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        subject="unit-test",
        display_name="Unit Test User",
        roles=frozenset({"legal-reviewer"}),
    )


def _build_client(fake_session: _QueuedAsyncSession) -> AsyncClient:
    settings = Settings(APP_ENV="test", AUTH_MODE="disabled")
    app = create_app(settings)

    def _override_tenant(request: Request) -> TenantContext:
        tenant = _tenant()
        request.state.tenant = tenant
        return tenant

    async def _override_db():
        yield fake_session

    app.dependency_overrides[get_tenant_context] = _override_tenant
    app.dependency_overrides[get_db] = _override_db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _make_version(
    track_id: uuid.UUID,
    doc_id: uuid.UUID,
    version_number: int,
    source: str,
) -> NegotiationVersion:
    return NegotiationVersion(
        id=uuid.uuid4(),
        track_id=track_id,
        document_id=doc_id,
        version_number=version_number,
        source=source,
        uploaded_by="Legal Counsel",
        uploaded_at=datetime.now(UTC),
    )


def _make_chunk(doc_id: uuid.UUID, header: str, content: str, index: int) -> Chunk:
    return Chunk(
        id=uuid.uuid4(),
        document_id=doc_id,
        content=content,
        section_header=header,
        page_number=1,
        chunk_index=index,
    )


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dynamic_diff_non_consecutive_versions_returns_valid_timestamps() -> None:
    track_id = uuid.uuid4()
    doc_v1 = uuid.uuid4()
    doc_v3 = uuid.uuid4()

    v1 = _make_version(track_id, doc_v1, 1, "internal")
    v3 = _make_version(track_id, doc_v3, 3, "counterparty")
    chunks_v1 = [
        _make_chunk(
            doc_v1,
            "ARTICLE 1: LIABILITY",
            "Total aggregate liability is capped at $500,000.",
            0,
        )
    ]
    chunks_v3 = [
        _make_chunk(
            doc_v3,
            "ARTICLE 1: LIABILITY",
            "Total aggregate liability is capped at $2,000,000.",
            0,
        )
    ]

    session = _QueuedAsyncSession(
        [
            _FakeResult([v1]),
            _FakeResult([v3]),
            _FakeResult(chunks_v1),
            _FakeResult(chunks_v3),
        ]
    )

    async with _build_client(session) as client:
        response = await client.get(
            f"/api/v1/negotiations/{track_id}/diff?from_version=1&to_version=3"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["track_id"] == str(track_id)
    assert payload["from_version"] == 1
    assert payload["to_version"] == 3
    assert payload["total_changes"] >= 1
    assert len(payload["changes"]) == payload["total_changes"]
    for change in payload["changes"]:
        parsed = datetime.fromisoformat(change["created_at"])
        assert parsed.tzinfo is not None
        assert change["from_version"] == 1
        assert change["to_version"] == 3
    assert session.execute_count == 4


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dynamic_diff_reverse_versions_returns_valid_timestamps() -> None:
    track_id = uuid.uuid4()
    doc_v1 = uuid.uuid4()
    doc_v2 = uuid.uuid4()

    v2 = _make_version(track_id, doc_v2, 2, "counterparty")
    v1 = _make_version(track_id, doc_v1, 1, "internal")
    chunks_v2 = [
        _make_chunk(doc_v2, "ARTICLE 2: PAYMENT", "Invoices are due Net 60 days.", 0),
    ]
    chunks_v1 = [
        _make_chunk(doc_v1, "ARTICLE 2: PAYMENT", "Invoices are due Net 30 days.", 0),
    ]

    session = _QueuedAsyncSession(
        [
            _FakeResult([v2]),
            _FakeResult([v1]),
            _FakeResult(chunks_v2),
            _FakeResult(chunks_v1),
        ]
    )

    async with _build_client(session) as client:
        response = await client.get(
            f"/api/v1/negotiations/{track_id}/diff?from_version=2&to_version=1"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["from_version"] == 2
    assert payload["to_version"] == 1
    assert payload["total_changes"] >= 1
    for change in payload["changes"]:
        parsed = datetime.fromisoformat(change["created_at"])
        assert parsed.tzinfo is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dynamic_diff_identical_non_consecutive_versions_returns_empty_changes() -> None:
    track_id = uuid.uuid4()
    doc_v1 = uuid.uuid4()
    doc_v3 = uuid.uuid4()

    text = "Invoices are due Net 30 days."
    session = _QueuedAsyncSession(
        [
            _FakeResult([_make_version(track_id, doc_v1, 1, "internal")]),
            _FakeResult([_make_version(track_id, doc_v3, 3, "internal")]),
            _FakeResult([_make_chunk(doc_v1, "ARTICLE 1: PAYMENT", text, 0)]),
            _FakeResult([_make_chunk(doc_v3, "ARTICLE 1: PAYMENT", text, 0)]),
        ]
    )

    async with _build_client(session) as client:
        response = await client.get(
            f"/api/v1/negotiations/{track_id}/diff?from_version=1&to_version=3"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["total_changes"] == 0
    assert payload["changes"] == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_consecutive_diff_returns_recorded_changes() -> None:
    track_id = uuid.uuid4()
    recorded_at = datetime(2026, 12, 30, 12, 0, 0, tzinfo=UTC)
    recorded = NegotiationChange(
        id=uuid.uuid4(),
        track_id=track_id,
        from_version=1,
        to_version=2,
        clause_category="liability",
        change_type="modified",
        original_text="Cap is $500,000.",
        modified_text="Cap is $1,000,000.",
        diff_html="<del>$500,000</del><ins>$1,000,000</ins>",
        risk_impact="increased_risk",
        concession_party="us",
        concession_summary="Liability cap increased.",
        significance="critical",
        created_at=recorded_at,
    )
    session = _QueuedAsyncSession([_FakeResult([recorded])])

    async with _build_client(session) as client:
        response = await client.get(
            f"/api/v1/negotiations/{track_id}/diff?from_version=1&to_version=2"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["total_changes"] == 1
    assert payload["changes"][0]["id"] == str(recorded.id)
    assert datetime.fromisoformat(payload["changes"][0]["created_at"]) == recorded_at
    assert session.execute_count == 1


@pytest.mark.unit
@pytest.mark.asyncio
async def test_diff_same_version_returns_400() -> None:
    track_id = uuid.uuid4()
    session = _QueuedAsyncSession([])

    async with _build_client(session) as client:
        response = await client.get(
            f"/api/v1/negotiations/{track_id}/diff?from_version=2&to_version=2"
        )

    assert response.status_code == 400
    assert session.execute_count == 0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dynamic_diff_missing_version_returns_404() -> None:
    track_id = uuid.uuid4()
    session = _QueuedAsyncSession(
        [
            _FakeResult([_make_version(track_id, uuid.uuid4(), 1, "internal")]),
            _FakeResult([]),
        ]
    )

    async with _build_client(session) as client:
        response = await client.get(
            f"/api/v1/negotiations/{track_id}/diff?from_version=1&to_version=99"
        )

    assert response.status_code == 404
    assert session.execute_count == 2
