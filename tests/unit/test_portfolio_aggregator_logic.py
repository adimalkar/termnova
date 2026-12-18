"""Standalone unit tests for PortfolioAggregator contract-type filtering and trend metrics."""

import datetime as dt
import uuid
from typing import Any

import pytest

from termnova.db.models import Chunk, Document, TriageResult
from termnova.intelligence.aggregator import PortfolioAggregator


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


class _FakeSession:
    def __init__(self, queued_results: list[_FakeResult]) -> None:
        self._queued_results = list(queued_results)

    async def execute(self, stmt: Any) -> _FakeResult:
        return self._queued_results.pop(0)


def _make_doc(
    *,
    filename: str,
    file_type: str = "pdf",
    contract_type_detected: str | None = None,
    urgency_score: int = 30,
    financial_value: float | None = None,
    metadata: dict[str, Any] | None = None,
    chunks: list[str] | None = None,
    created_at: dt.datetime | None = None,
    processing_status: str = "completed",
) -> Document:
    doc_id = uuid.uuid4()
    doc = Document(
        id=doc_id,
        filename=filename,
        file_type=file_type,
        processing_status=processing_status,
        metadata_=metadata or {},
        created_at=created_at or dt.datetime(2026, 6, 1, tzinfo=dt.UTC),
    )
    doc.chunks = [
        Chunk(
            id=uuid.uuid4(),
            document_id=doc_id,
            chunk_index=idx,
            content=text,
            page_number=1,
        )
        for idx, text in enumerate(chunks or [])
    ]
    if contract_type_detected is not None:
        factors: dict[str, Any] = {"parties": ["Acme Corp"]}
        if financial_value is not None:
            factors["financial_value"] = financial_value
        doc.triage_result = TriageResult(
            document_id=doc_id,
            contract_type_detected=contract_type_detected,
            urgency_score=urgency_score,
            urgency_factors=factors,
        )
    else:
        doc.triage_result = None
    return doc


@pytest.mark.unit
@pytest.mark.asyncio
async def test_clause_heatmap_filters_by_detected_contract_type_not_file_extension() -> None:
    msa_pdf = _make_doc(
        filename="acme_master_services.pdf",
        file_type="pdf",
        contract_type_detected="msa",
        chunks=["Limitation of liability is capped at $1,000,000."],
    )
    nda_docx = _make_doc(
        filename="acme_mutual_nda.docx",
        file_type="docx",
        contract_type_detected="nda",
        chunks=["Confidentiality applies to all proprietary information."],
    )
    legacy_msa = _make_doc(
        filename="legacy_msa.pdf",
        file_type="msa",
        contract_type_detected=None,
        chunks=["Termination requires 30 days notice."],
    )

    aggregator = PortfolioAggregator(
        _FakeSession([_FakeResult([msa_pdf, nda_docx, legacy_msa])])  # type: ignore[arg-type]
    )
    heatmap = await aggregator.compute_clause_heatmap(contract_type="MSA")

    assert heatmap.total_documents == 2
    assert {row.document_id for row in heatmap.rows} == {msa_pdf.id, legacy_msa.id}
    assert all(row.contract_type.lower() == "msa" for row in heatmap.rows)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_detect_gaps_filters_by_detected_contract_type_not_file_extension() -> None:
    msa_pdf = _make_doc(
        filename="vendor_msa.pdf",
        file_type="pdf",
        contract_type_detected="msa",
        chunks=["Confidentiality obligations survive termination."],
    )
    nda_pdf = _make_doc(
        filename="vendor_nda.pdf",
        file_type="pdf",
        contract_type_detected="nda",
        chunks=["Confidentiality obligations survive termination."],
    )

    aggregator = PortfolioAggregator(
        _FakeSession([_FakeResult([msa_pdf, nda_pdf])])  # type: ignore[arg-type]
    )
    gaps = await aggregator.detect_gaps(contract_type="msa")

    assert [gap.document_id for gap in gaps] == [msa_pdf.id]
    assert gaps[0].contract_type == "msa"
    assert "liability" in gaps[0].missing_clauses
    assert gaps[0].severity == "critical"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compute_trends_value_metric_extracts_triage_and_metadata_values() -> None:
    doc_triage_val = _make_doc(
        filename="msa_jan.pdf",
        file_type="pdf",
        contract_type_detected="msa",
        financial_value=200_000.0,
        created_at=dt.datetime(2026, 1, 10, tzinfo=dt.UTC),
    )
    doc_meta_val = _make_doc(
        filename="sow_feb.pdf",
        file_type="pdf",
        contract_type_detected="sow",
        financial_value=None,
        metadata={"contract_value": 300_000.0},
        created_at=dt.datetime(2026, 2, 15, tzinfo=dt.UTC),
    )

    aggregator = PortfolioAggregator(
        _FakeSession([_FakeResult([doc_triage_val, doc_meta_val])])  # type: ignore[arg-type]
    )
    trends = await aggregator.compute_trends(metric="value", period="monthly", months=12)

    assert trends.metric == "value"
    assert [(pt.period, pt.value) for pt in trends.data_points] == [
        ("2026-01", 200_000.0),
        ("2026-02", 300_000.0),
    ]
    assert trends.change_pct == 50.0
    assert trends.trend_direction == "improving"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_compute_trends_respects_months_lookback_and_clamps_compliance() -> None:
    docs = [
        _make_doc(
            filename=f"doc_m{month}.pdf",
            file_type="pdf",
            contract_type_detected="msa",
            urgency_score=20 * month,
            created_at=dt.datetime(2026, month, 1, tzinfo=dt.UTC),
        )
        for month in (1, 2, 3, 4)
    ]
    failed_docs = [
        _make_doc(
            filename=f"failed_{idx}.pdf",
            file_type="pdf",
            contract_type_detected="msa",
            processing_status="failed",
            created_at=dt.datetime(2026, 5, 1, tzinfo=dt.UTC),
        )
        for idx in range(30)
    ]

    aggregator_risk = PortfolioAggregator(
        _FakeSession([_FakeResult(docs)])  # type: ignore[arg-type]
    )
    risk_trends = await aggregator_risk.compute_trends(metric="risk", period="monthly", months=2)
    assert [(pt.period, pt.value) for pt in risk_trends.data_points] == [
        ("2026-03", 0.6),
        ("2026-04", 0.8),
    ]
    assert risk_trends.trend_direction == "declining"

    aggregator_compliance = PortfolioAggregator(
        _FakeSession([_FakeResult(failed_docs)])  # type: ignore[arg-type]
    )
    compliance_trends = await aggregator_compliance.compute_trends(
        metric="compliance", period="monthly", months=12
    )
    assert len(compliance_trends.data_points) == 1
    assert compliance_trends.data_points[0].value == 0.0
