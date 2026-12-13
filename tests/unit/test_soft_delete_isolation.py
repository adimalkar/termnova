"""Unit tests verifying soft-deleted documents are excluded from retrieval, analytics, graph, and caches."""

import datetime as dt
import uuid
from typing import Any

import pytest
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import postgresql

from termnova.api.dependencies import get_redis_client, get_repository, get_tenant_context
from termnova.api.main import create_app
from termnova.config import Settings
from termnova.db.models import Chunk, Document, DocumentRelationship, StoredObject
from termnova.db.repository import ContractRepository
from termnova.graph.builder import GraphBuilder
from termnova.intelligence.aggregator import PortfolioAggregator
from termnova.security.tenancy import TenantContext


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any | None:
        return self._rows[0] if self._rows else None


class _FakeResult:
    def __init__(self, rows: list[Any], scalar_value: Any = 0) -> None:
        self._rows = rows
        self._scalar_value = scalar_value

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._rows)

    def scalar(self) -> Any:
        return self._scalar_value

    def scalar_one_or_none(self) -> Any | None:
        return self._rows[0] if self._rows else None


class _RecordingSession:
    """Minimal async session capturing compiled PostgreSQL SQL statements."""

    def __init__(self, queued_results: list[_FakeResult] | None = None) -> None:
        self.statements: list[str] = []
        self._queued_results = list(queued_results or [])
        self.objects: dict[tuple[type[Any], Any], Any] = {}
        self.added: list[Any] = []
        self.committed = False

    async def execute(self, stmt: Any) -> _FakeResult:
        compiled = str(
            stmt.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": False},
            )
        )
        self.statements.append(compiled)
        if self._queued_results:
            return self._queued_results.pop(0)
        return _FakeResult([])

    async def get(self, model: type[Any], key: Any) -> Any | None:
        return self.objects.get((model, key))

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.committed = True

    async def refresh(self, obj: Any) -> None:
        return None


def _has_deleted_at_filter(sql: str) -> bool:
    normalized = " ".join(sql.lower().split())
    return "documents.deleted_at is null" in normalized


@pytest.mark.unit
@pytest.mark.asyncio
async def test_repository_chunk_and_search_queries_filter_soft_deleted_documents() -> None:
    session = _RecordingSession(
        queued_results=[
            _FakeResult([], scalar_value=0),
            _FakeResult([]),
            _FakeResult([]),
            _FakeResult([]),
            _FakeResult([]),
            _FakeResult([]),
        ]
    )
    repo = ContractRepository(session)  # type: ignore[arg-type]
    doc_id = uuid.uuid4()

    await repo.count_document_chunks(doc_id)
    await repo.get_chunks_by_document(doc_id)
    await repo.get_all_chunks([doc_id])
    await repo.vector_search([0.1, 0.2, 0.3], top_k=5, document_ids=[doc_id])
    await repo.full_text_search("limitation of liability", top_k=5, document_ids=[doc_id])
    await repo.text_search("liability", top_k=5)

    assert len(session.statements) == 6
    for sql in session.statements:
        assert "join documents" in sql.lower()
        assert _has_deleted_at_filter(sql), f"Missing deleted_at filter in SQL: {sql}"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_portfolio_aggregator_queries_exclude_soft_deleted_documents() -> None:
    active_doc = Document(
        id=uuid.uuid4(),
        filename="active_msa.pdf",
        file_type="msa",
        processing_status="completed",
        metadata_={"parties": ["Acme Corp"]},
        created_at=dt.datetime(2026, 1, 15, tzinfo=dt.UTC),
    )
    active_doc.chunks = [
        Chunk(
            id=uuid.uuid4(),
            document_id=active_doc.id,
            chunk_index=0,
            content="Limitation of liability is capped at $500,000.",
        )
    ]
    active_doc.triage_result = None

    unlabeled_doc = Document(
        id=uuid.uuid4(),
        filename="unlabeled.pdf",
        file_type="msa",
        processing_status="completed",
        metadata_={},
        created_at=dt.datetime(2026, 1, 16, tzinfo=dt.UTC),
    )
    unlabeled_doc.chunks = []
    unlabeled_doc.triage_result = None

    session = _RecordingSession(
        queued_results=[
            _FakeResult([active_doc, unlabeled_doc]),  # compute_clause_heatmap
            _FakeResult([]),  # compute_vendor_scorecard EntityNode lookup
            _FakeResult([active_doc]),  # compute_vendor_scorecard (no entity -> all docs)
            _FakeResult([active_doc]),  # compute_benchmark target
            _FakeResult([active_doc]),  # compute_benchmark portfolio
            _FakeResult([active_doc]),  # compute_trends
            _FakeResult([active_doc]),  # detect_gaps
            _FakeResult([active_doc]),  # compute_portfolio_summary
        ]
    )
    aggregator = PortfolioAggregator(session)  # type: ignore[arg-type]

    heatmap = await aggregator.compute_clause_heatmap(counterparty="Acme")
    assert [row.document_id for row in heatmap.rows] == [active_doc.id]

    await aggregator.compute_vendor_scorecard(entity_name="Acme")
    await aggregator.compute_benchmark(active_doc.id)
    await aggregator.compute_trends()
    await aggregator.detect_gaps()
    await aggregator.compute_portfolio_summary()

    doc_statements = [sql for sql in session.statements if "from documents" in sql.lower()]
    assert len(doc_statements) == 7
    for sql in doc_statements:
        assert _has_deleted_at_filter(sql), f"Missing deleted_at filter in SQL: {sql}"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_graph_builder_excludes_soft_deleted_documents() -> None:
    root_id = uuid.uuid4()
    active_child_id = uuid.uuid4()
    deleted_child_id = uuid.uuid4()

    root_doc = Document(
        id=root_id,
        filename="msa.pdf",
        file_type="pdf",
        metadata_={"contract_type": "msa"},
        deleted_at=None,
    )
    active_child = Document(
        id=active_child_id,
        filename="sow_active.pdf",
        file_type="pdf",
        metadata_={"contract_type": "sow"},
        deleted_at=None,
    )
    deleted_child = Document(
        id=deleted_child_id,
        filename="sow_deleted.pdf",
        file_type="pdf",
        metadata_={"contract_type": "sow"},
        deleted_at=dt.datetime.now(dt.UTC),
    )

    rels = [
        DocumentRelationship(
            id=uuid.uuid4(),
            source_document_id=root_id,
            target_document_id=active_child_id,
            relationship_type="parent_sow",
            metadata_={},
        ),
        DocumentRelationship(
            id=uuid.uuid4(),
            source_document_id=root_id,
            target_document_id=deleted_child_id,
            relationship_type="parent_sow",
            metadata_={},
        ),
    ]

    session = _RecordingSession(
        queued_results=[
            _FakeResult(rels),  # get_document_stack relationships
            _FakeResult([]),  # detect_relationships other_docs
            _FakeResult([]),  # get_graph_data all_docs
            _FakeResult([]),  # get_graph_data rels
        ]
    )
    session.objects[(Document, root_id)] = root_doc
    session.objects[(Document, active_child_id)] = active_child
    session.objects[(Document, deleted_child_id)] = deleted_child

    builder = GraphBuilder(session, Settings(APP_ENV="test"))  # type: ignore[arg-type]

    stack = await builder.get_document_stack(root_id)
    assert [child.document_id for child in stack.stack.children] == [active_child_id]

    await builder.detect_relationships(root_id)
    await builder.get_graph_data(include_entities=False)
    assert _has_deleted_at_filter(session.statements[1])
    assert _has_deleted_at_filter(session.statements[2])

    deleted_root_id = uuid.uuid4()
    session.objects[(Document, deleted_root_id)] = Document(
        id=deleted_root_id,
        filename="deleted_msa.pdf",
        file_type="pdf",
        deleted_at=dt.datetime.now(dt.UTC),
    )
    with pytest.raises(ValueError, match="not found"):
        await builder.get_document_stack(deleted_root_id)


class _FakeRedis:
    def __init__(self, events: list[str], *, fail: bool = False) -> None:
        self.events = events
        self.fail = fail
        self.deleted_keys: list[str] = []
        self.incremented_keys: list[str] = []

    async def keys(self, pattern: str) -> list[str]:
        if self.fail:
            raise ConnectionError("Redis unavailable")
        return [f"{pattern.removesuffix('*')}key1"]

    async def delete(self, *keys: str) -> int:
        if self.fail:
            raise ConnectionError("Redis unavailable")
        self.events.append("redis.delete")
        self.deleted_keys.extend(keys)
        return len(keys)

    async def incr(self, key: str) -> int:
        if self.fail:
            raise ConnectionError("Redis unavailable")
        if key.startswith("rag:"):
            self.events.append(f"redis.incr:{key}")
            self.incremented_keys.append(key)
        return 1

    async def expire(self, key: str, ttl: int) -> bool:
        return True


class _FakeRepoSession:
    def __init__(self, events: list[str], stored_objects: list[StoredObject]) -> None:
        self.events = events
        self.stored_objects = stored_objects
        self.added: list[Any] = []

    async def execute(self, stmt: Any) -> _FakeResult:
        return _FakeResult(self.stored_objects)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.events.append("db.commit")


class _FakeContractRepo:
    def __init__(self, session: _FakeRepoSession, doc: Document, events: list[str]) -> None:
        self.session = session
        self.doc = doc
        self.events = events
        self.deleted_ids: list[uuid.UUID] = []

    async def get_document(self, document_id: uuid.UUID) -> Document | None:
        return self.doc if document_id == self.doc.id else None

    async def delete_document(self, document_id: uuid.UUID) -> bool:
        if document_id != self.doc.id:
            return False
        self.events.append("repo.delete_document")
        self.deleted_ids.append(document_id)
        return True


def _tenant() -> TenantContext:
    return TenantContext(
        organization_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        organization_external_id="org-test",
        membership_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        subject="reviewer-1",
        display_name="Reviewer",
        roles=frozenset({"legal-reviewer"}),
    )


def _override_tenant(request: Request) -> TenantContext:
    tenant = _tenant()
    request.state.tenant = tenant
    return tenant


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delete_contract_commits_then_invalidates_rag_and_intelligence_caches(
    tmp_path,
) -> None:
    events: list[str] = []
    doc_id = uuid.uuid4()
    doc = Document(
        id=doc_id,
        filename="secret.pdf",
        file_type="pdf",
        metadata_={"storage_key": "k1"},
    )
    stored = StoredObject(
        id=uuid.uuid4(),
        organization_id=_tenant().organization_id,
        document_id=doc_id,
        object_key="missing/key.pdf",
        object_kind="original",
        sha256="a" * 64,
        mime_type="application/pdf",
        size_bytes=10,
        scan_status="clean",
        scan_engine="disabled",
        scan_details={},
        encryption="filesystem",
    )
    fake_session = _FakeRepoSession(events, [stored])
    fake_repo = _FakeContractRepo(fake_session, doc, events)
    fake_redis = _FakeRedis(events)

    settings = Settings(
        APP_ENV="test",
        AUTH_MODE="disabled",
        STORAGE_BACKEND="local",
        UPLOAD_DIR=str(tmp_path),
    )
    app = create_app(settings)
    app.dependency_overrides[get_tenant_context] = _override_tenant
    app.dependency_overrides[get_repository] = lambda: fake_repo
    app.dependency_overrides[get_redis_client] = lambda: fake_redis

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/v1/documents/{doc_id}")

    assert response.status_code == 204
    assert fake_repo.deleted_ids == [doc_id]
    assert stored.deleted_at is not None
    assert events == [
        "repo.delete_document",
        "db.commit",
        "redis.delete",
        f"redis.incr:rag:corpus_version:{_tenant().organization_id}",
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delete_contract_blocked_by_legal_hold_does_not_invalidate_caches() -> None:
    events: list[str] = []
    doc_id = uuid.uuid4()
    doc = Document(id=doc_id, filename="held.pdf", file_type="pdf", metadata_={})
    held_obj = StoredObject(
        id=uuid.uuid4(),
        organization_id=_tenant().organization_id,
        document_id=doc_id,
        object_key="held/key.pdf",
        object_kind="original",
        sha256="b" * 64,
        mime_type="application/pdf",
        size_bytes=10,
        scan_status="clean",
        scan_engine="disabled",
        scan_details={},
        encryption="filesystem",
        legal_hold=True,
    )
    fake_session = _FakeRepoSession(events, [held_obj])
    fake_repo = _FakeContractRepo(fake_session, doc, events)
    fake_redis = _FakeRedis(events)

    app = create_app(Settings(APP_ENV="test", AUTH_MODE="disabled"))
    app.dependency_overrides[get_tenant_context] = _override_tenant
    app.dependency_overrides[get_repository] = lambda: fake_repo
    app.dependency_overrides[get_redis_client] = lambda: fake_redis

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/v1/documents/{doc_id}")

    assert response.status_code == 409
    assert fake_repo.deleted_ids == []
    assert fake_redis.deleted_keys == []
    assert fake_redis.incremented_keys == []


@pytest.mark.unit
@pytest.mark.asyncio
async def test_delete_contract_succeeds_even_when_redis_cache_invalidation_fails(
    tmp_path,
) -> None:
    events: list[str] = []
    doc_id = uuid.uuid4()
    doc = Document(id=doc_id, filename="contract.pdf", file_type="pdf", metadata_={})
    fake_session = _FakeRepoSession(events, [])
    fake_repo = _FakeContractRepo(fake_session, doc, events)
    failing_redis = _FakeRedis(events, fail=True)

    app = create_app(
        Settings(
            APP_ENV="test",
            AUTH_MODE="disabled",
            STORAGE_BACKEND="local",
            UPLOAD_DIR=str(tmp_path),
        )
    )
    app.dependency_overrides[get_tenant_context] = _override_tenant
    app.dependency_overrides[get_repository] = lambda: fake_repo
    app.dependency_overrides[get_redis_client] = lambda: failing_redis

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.delete(f"/api/v1/documents/{doc_id}")

    assert response.status_code == 204
    assert fake_repo.deleted_ids == [doc_id]
    assert "db.commit" in events


@pytest.mark.unit
@pytest.mark.asyncio
async def test_repository_empty_inputs_return_empty_lists() -> None:
    session = _RecordingSession(queued_results=[])
    repo = ContractRepository(session)  # type: ignore[arg-type]
    assert await repo.vector_search([], top_k=5) == []
    assert await repo.full_text_search("   ", top_k=5) == []
    assert await repo.text_search("   ", top_k=5) == []
    assert await repo.get_all_chunks([]) == []
