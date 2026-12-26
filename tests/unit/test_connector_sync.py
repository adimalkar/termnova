"""Unit tests for ConnectorSyncService reconciliation state transitions."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from termnova.connectors import ConnectorSyncService, SourceItemSnapshot
from termnova.connectors.sync import PENDING_FETCH_STATUSES
from termnova.db.models import ConnectorConnection, ConnectorSourceItem, LogicalDocument


class _ScalarList:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return list(self._items)


class _ExecuteResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalars(self) -> _ScalarList:
        return _ScalarList(self._items)


class _FakeAsyncSession:
    def __init__(
        self,
        connection: ConnectorConnection,
        items: list[ConnectorSourceItem] | None = None,
        logical_docs: dict[uuid.UUID, LogicalDocument] | None = None,
    ) -> None:
        self.connection = connection
        self.items = list(items or [])
        self.logical_docs = dict(logical_docs or {})
        self.added: list[Any] = []

    async def get(self, model: type[Any], ident: uuid.UUID) -> Any:
        if model is ConnectorConnection and ident == self.connection.id:
            return self.connection
        if model is LogicalDocument:
            return self.logical_docs.get(ident)
        return None

    async def execute(self, _stmt: Any) -> _ExecuteResult:
        return _ExecuteResult(self.items)

    def add(self, obj: Any) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if isinstance(obj, ConnectorSourceItem) and obj not in self.items:
            self.items.append(obj)
        self.added.append(obj)

    async def flush(self) -> None:
        return None


def _make_connection() -> ConnectorConnection:
    return ConnectorConnection(
        id=uuid.uuid4(),
        organization_id=uuid.uuid4(),
        provider="google-drive",
        credential_reference="secret://google/conn",
        scopes=["drive.readonly"],
        status="active",
    )


def _make_item(
    connection: ConnectorConnection,
    *,
    external_item_id: str = "file-1",
    name: str = "MSA.docx",
    source_revision: str | None = "2",
    content_hash: str | None = "a" * 64,
    container_path: str | None = "/Legal",
    permissions_hash: str | None = "p" * 64,
    status: str = "current",
    logical_document_id: uuid.UUID | None = None,
) -> ConnectorSourceItem:
    return ConnectorSourceItem(
        id=uuid.uuid4(),
        organization_id=connection.organization_id,
        connection_id=connection.id,
        external_item_id=external_item_id,
        name=name,
        source_revision=source_revision,
        content_hash=content_hash,
        container_path=container_path,
        permissions_hash=permissions_hash,
        status=status,
        logical_document_id=logical_document_id,
    )


@pytest.mark.unit
@pytest.mark.parametrize("initial_status", sorted(PENDING_FETCH_STATUSES))
async def test_pending_fetch_stays_retry_fetch_across_repeated_reconciliations(
    initial_status: str,
) -> None:
    connection = _make_connection()
    item = _make_item(connection, status=initial_status)
    session = _FakeAsyncSession(connection, [item])
    service = ConnectorSyncService(session)  # type: ignore[arg-type]
    snapshot = SourceItemSnapshot(
        external_item_id="file-1",
        name="MSA.docx",
        source_revision="2",
        content_hash="a" * 64,
        container_path="/Legal",
        permissions_hash="p" * 64,
    )

    first = await service.reconcile(
        connection.id,
        [snapshot],
        next_cursor="c-1",
        full_snapshot=False,
        actor_subject="worker",
    )
    second = await service.reconcile(
        connection.id,
        [snapshot],
        next_cursor="c-2",
        full_snapshot=False,
        actor_subject="worker",
    )

    assert first.counts == {"retry_fetch": 1}
    assert first.actions[0].requires_fetch is True
    assert second.counts == {"retry_fetch": 1}
    assert second.actions[0].requires_fetch is True
    assert item.status == "retry_fetch"


@pytest.mark.unit
async def test_retry_fetch_stops_once_worker_marks_item_current() -> None:
    connection = _make_connection()
    item = _make_item(connection, status="retry_fetch")
    session = _FakeAsyncSession(connection, [item])
    service = ConnectorSyncService(session)  # type: ignore[arg-type]
    snapshot = SourceItemSnapshot(
        external_item_id="file-1",
        name="MSA.docx",
        source_revision="2",
        content_hash="a" * 64,
        container_path="/Legal",
        permissions_hash="p" * 64,
    )

    # Worker completes ingestion and updates status to current.
    item.status = "current"
    plan = await service.reconcile(
        connection.id,
        [snapshot],
        next_cursor="c-3",
        full_snapshot=False,
        actor_subject="worker",
    )

    assert plan.counts == {"unchanged": 1}
    assert plan.actions[0].requires_fetch is False
    assert item.status == "unchanged"


@pytest.mark.unit
async def test_retry_fetch_survives_metadata_move_until_fetched() -> None:
    connection = _make_connection()
    item = _make_item(connection, status="retry_fetch", name="Draft.docx")
    session = _FakeAsyncSession(connection, [item])
    service = ConnectorSyncService(session)  # type: ignore[arg-type]

    plan = await service.reconcile(
        connection.id,
        [
            SourceItemSnapshot(
                external_item_id="file-1",
                name="Executed.docx",
                source_revision="2",
                content_hash="a" * 64,
                container_path="/Executed",
                permissions_hash="p" * 64,
            )
        ],
        next_cursor="c-4",
        full_snapshot=False,
        actor_subject="worker",
    )

    assert plan.counts == {"retry_fetch": 1}
    assert plan.actions[0].requires_fetch is True
    assert item.status == "retry_fetch"
    assert item.name == "Executed.docx"
    assert item.container_path == "/Executed"


@pytest.mark.unit
async def test_omitted_revision_and_hash_preserve_existing_values() -> None:
    connection = _make_connection()
    item = _make_item(
        connection,
        status="current",
        source_revision="2",
        content_hash="a" * 64,
    )
    session = _FakeAsyncSession(connection, [item])
    service = ConnectorSyncService(session)  # type: ignore[arg-type]

    partial = await service.reconcile(
        connection.id,
        [
            SourceItemSnapshot(
                external_item_id="file-1",
                name="MSA.docx",
                source_revision=None,
                content_hash=None,
                container_path="/Legal",
                permissions_hash="p" * 64,
            )
        ],
        next_cursor="c-5",
        full_snapshot=False,
        actor_subject="worker",
    )
    assert partial.counts == {"unchanged": 1}
    assert item.source_revision == "2"
    assert item.content_hash == "a" * 64

    subsequent = await service.reconcile(
        connection.id,
        [
            SourceItemSnapshot(
                external_item_id="file-1",
                name="MSA.docx",
                source_revision="2",
                content_hash="a" * 64,
                container_path="/Legal",
                permissions_hash="p" * 64,
            )
        ],
        next_cursor="c-6",
        full_snapshot=False,
        actor_subject="worker",
    )
    assert subsequent.counts == {"unchanged": 1}
    assert subsequent.actions[0].requires_fetch is False


@pytest.mark.unit
async def test_access_revoked_takes_precedence_over_retry_fetch() -> None:
    connection = _make_connection()
    logical = LogicalDocument(id=uuid.uuid4(), title="Vendor MSA", status="active")
    item = _make_item(connection, status="retry_fetch", logical_document_id=logical.id)
    session = _FakeAsyncSession(connection, [item], {logical.id: logical})
    service = ConnectorSyncService(session)  # type: ignore[arg-type]

    plan = await service.reconcile(
        connection.id,
        [
            SourceItemSnapshot(
                external_item_id="file-1",
                name="MSA.docx",
                source_revision="2",
                content_hash="a" * 64,
                container_path="/Legal",
                permissions_hash="p" * 64,
                accessible=False,
            )
        ],
        next_cursor="c-7",
        full_snapshot=False,
        actor_subject="worker",
    )

    assert plan.counts == {"access_revoked": 1}
    assert plan.actions[0].requires_fetch is False
    assert item.status == "access_revoked"
    assert logical.status == "source_access_revoked"
