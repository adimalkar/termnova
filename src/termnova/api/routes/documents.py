"""Document upload, listing, inspection, and deletion endpoints."""

import asyncio
import hashlib
import io
import uuid
from datetime import UTC, datetime
from pathlib import Path

import structlog
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from termnova.api.dependencies import (
    get_db_session,
    get_redis_client,
    get_repository,
    get_settings,
    get_tenant_context,
)
from termnova.api.schemas import (
    BulkUploadItemResponse,
    BulkUploadResponse,
    DocumentListResponse,
    DocumentResponse,
    TaskStatusResponse,
    UploadResponse,
)
from termnova.config import Settings
from termnova.db.models import (
    BackgroundJob,
    ConnectorSourceItem,
    DeletionRequest,
    DocumentVersion,
    LogicalDocument,
    StoredObject,
)
from termnova.db.repository import ContractRepository
from termnova.intelligence.cache import IntelligenceCache
from termnova.language import detect_language
from termnova.operations.jobs import create_ingestion_job, mark_outbox_published
from termnova.pipeline.celery_app import celery_app
from termnova.security.archive import read_safe_archive
from termnova.security.intake import MalwareScanner, validate_content_type
from termnova.security.tenancy import TenantContext, record_audit_event, require_permission
from termnova.storage import DocumentStorage

logger = structlog.get_logger(__name__)
router = APIRouter(prefix="/api/v1/documents", tags=["Document Management"])

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".txt", ".md"}


@router.post(
    "/upload",
    response_model=UploadResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("document:write"))],
)
async def upload_contract(
    file: UploadFile = File(...),
    logical_document_id: uuid.UUID | None = Query(default=None),
    connector_source_item_id: uuid.UUID | None = Query(default=None),
    source_system: str = Query(default="upload", max_length=50),
    source_revision: str | None = Query(default=None, max_length=500),
    tenant: TenantContext = Depends(get_tenant_context),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> UploadResponse:
    """Persist an original and enqueue idempotent ingestion on the Celery worker."""
    import re

    raw_filename = Path(file.filename or "uploaded_contract.pdf").name
    safe_filename = re.sub(r"[^a-zA-Z0-9._-]", "_", raw_filename)
    ext = Path(safe_filename).suffix.lower()

    if ext not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unsupported file format '{ext}'. Allowed: {', '.join(ALLOWED_EXTENSIONS)}",
        )

    content = await file.read()

    max_bytes = settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds maximum allowed size of {settings.MAX_UPLOAD_SIZE_MB}MB.",
        )

    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty."
        )

    try:
        detected_mime = validate_content_type(safe_filename, content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    repo = ContractRepository(session)
    file_hash = hashlib.sha256(content).hexdigest()
    source_item = (
        await session.get(ConnectorSourceItem, connector_source_item_id)
        if connector_source_item_id
        else None
    )
    if connector_source_item_id and source_item is None:
        raise HTTPException(status_code=404, detail="Connector source item not found")
    if source_item and source_item.logical_document_id:
        if logical_document_id and logical_document_id != source_item.logical_document_id:
            raise HTTPException(
                status_code=409,
                detail="Connector source item already belongs to another logical document",
            )
        logical_document_id = source_item.logical_document_id
    existing = await repo.get_document_by_hash(file_hash)
    if existing:
        existing_version = await session.scalar(
            select(DocumentVersion).where(DocumentVersion.document_id == existing.id)
        )
        if source_item and existing_version:
            source_item.logical_document_id = existing_version.logical_document_id
            source_item.latest_version_id = existing_version.id
            source_item.content_hash = file_hash
            source_item.status = "duplicate"
            await session.commit()
        return UploadResponse(
            document_id=existing.id,
            logical_document_id=existing_version.logical_document_id if existing_version else None,
            document_version_id=existing_version.id if existing_version else None,
            version_number=existing_version.version_number if existing_version else None,
            filename=existing.filename,
            file_type=existing.file_type,
            status=existing.processing_status,
            message="This exact document already exists; no duplicate job was created.",
        )

    doc = await repo.create_document(
        filename=safe_filename,
        file_type=ext.lstrip("."),
        file_size_bytes=len(content),
        file_hash=file_hash,
        metadata={"mime_type": detected_mime},
    )
    logical_document = (
        await session.get(LogicalDocument, logical_document_id) if logical_document_id else None
    )
    if logical_document_id and logical_document is None:
        raise HTTPException(status_code=404, detail="Logical document not found")
    if logical_document is None:
        logical_document = LogicalDocument(title=safe_filename)
        session.add(logical_document)
        await session.flush()
    current_version = await session.scalar(
        select(func.max(DocumentVersion.version_number)).where(
            DocumentVersion.logical_document_id == logical_document.id
        )
    )
    text_sample = content.decode("utf-8", errors="ignore") if ext in {".txt", ".md"} else ""
    language_tag, language_confidence = detect_language(text_sample)
    version = DocumentVersion(
        logical_document_id=logical_document.id,
        document_id=doc.id,
        version_number=(current_version or 0) + 1,
        content_hash=file_hash,
        source_system=source_system,
        source_revision=source_revision,
        language_tag=language_tag,
    )
    session.add(version)
    await session.flush()
    if source_item:
        source_item.logical_document_id = logical_document.id
        source_item.latest_version_id = version.id
        source_item.content_hash = file_hash
        source_item.source_revision = source_revision or source_item.source_revision
        source_item.status = "processing"
    base_key = f"organizations/{tenant.organization_id}/contracts/{doc.id}"
    quarantine_key = f"{base_key}/quarantine/{safe_filename}"
    object_key = f"{base_key}/original/{safe_filename}"
    doc.metadata_ = {**doc.metadata_, "storage_key": object_key, "mime_type": detected_mime}
    storage = DocumentStorage(settings)
    try:
        await storage.put(
            quarantine_key,
            content,
            metadata={"intake-status": "quarantined", "sha256": file_hash},
        )
        scan = await MalwareScanner(settings).scan(content)
        if not scan.clean:
            await storage.delete(quarantine_key)
            raise HTTPException(status_code=422, detail="Upload rejected by malware scanner")
        await storage.move(quarantine_key, object_key)
        stored_object = StoredObject(
            organization_id=tenant.organization_id,
            document_id=doc.id,
            object_key=object_key,
            object_kind="original",
            sha256=file_hash,
            mime_type=detected_mime,
            size_bytes=len(content),
            scan_status="clean" if scan.engine != "disabled" else "not_scanned",
            scan_engine=scan.engine,
            scan_details={"result": scan.details},
            encryption=settings.STORAGE_SSE_ALGORITHM
            if settings.STORAGE_BACKEND == "s3"
            else "filesystem",
        )
        session.add(stored_object)
        job = await create_ingestion_job(
            session,
            settings,
            document_id=doc.id,
            storage_key=object_key,
            file_hash=file_hash,
        )
        version.processing_snapshot_id = job.processing_snapshot_id
        doc.metadata_ = {
            **doc.metadata_,
            "logical_document_id": str(logical_document.id),
            "document_version_id": str(version.id),
            "version_number": version.version_number,
            "language_tag": language_tag,
            "language_confidence": language_confidence,
        }
        await record_audit_event(
            session,
            tenant,
            action="document.uploaded",
            resource_type="document",
            resource_id=str(doc.id),
            details={"filename": safe_filename, "sha256": file_hash},
        )
        await session.commit()
        if settings.APP_ENV == "test":
            from termnova.pipeline.tasks import ingest_document_task

            task = await asyncio.to_thread(
                ingest_document_task.apply,
                args=[object_key, str(doc.id), str(doc.organization_id), str(job.id)],
                task_id=job.task_id,
            )
            if not task.successful():
                raise RuntimeError(f"Local ingestion ended in {task.state}: {task.result}")
        else:
            task = celery_app.send_task(
                "termnova.pipeline.tasks.ingest_document_task",
                args=[object_key, str(doc.id), str(doc.organization_id), str(job.id)],
                task_id=job.task_id,
            )
        await mark_outbox_published(session, job.id)
        await session.commit()
    except HTTPException:
        await session.rollback()
        await storage.delete(quarantine_key)
        await storage.delete(object_key)
        raise
    except Exception as exc:
        await session.rollback()
        await repo.delete_document(doc.id)
        await session.commit()
        await storage.delete(object_key)
        logger.error("Document job enqueue failed", error=str(exc), filename=safe_filename)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The document could not be queued for ingestion. Please retry.",
        ) from exc
    return UploadResponse(
        document_id=doc.id,
        logical_document_id=logical_document.id,
        document_version_id=version.id,
        version_number=version.version_number,
        filename=doc.filename,
        file_type=doc.file_type,
        status="pending",
        task_id=job.task_id,
        message="Contract stored and queued for background parsing and indexing.",
    )


@router.post(
    "/bulk-upload",
    response_model=BulkUploadResponse,
    status_code=status.HTTP_207_MULTI_STATUS,
    dependencies=[Depends(require_permission("document:write"))],
)
async def bulk_upload_contracts(
    archive: UploadFile = File(...),
    tenant: TenantContext = Depends(get_tenant_context),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> BulkUploadResponse:
    """Safely inventory a ZIP and enqueue each supported contract with per-file results."""
    content = await archive.read()
    if len(content) > settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024:
        raise HTTPException(status_code=413, detail="ZIP archive exceeds the upload size limit")
    try:
        entries = read_safe_archive(
            content,
            allowed_extensions=ALLOWED_EXTENSIONS,
            max_files=settings.MAX_BULK_FILES,
            max_uncompressed_bytes=settings.MAX_BULK_UNCOMPRESSED_MB * 1024 * 1024,
            max_compression_ratio=settings.MAX_ZIP_COMPRESSION_RATIO,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    results: list[BulkUploadItemResponse] = []
    for entry in entries:
        upload = UploadFile(file=io.BytesIO(entry.content), filename=entry.filename)
        try:
            response = await upload_contract(
                file=upload,
                logical_document_id=None,
                connector_source_item_id=None,
                source_system="bulk-zip",
                source_revision=None,
                tenant=tenant,
                session=session,
                settings=settings,
            )
            results.append(
                BulkUploadItemResponse(
                    filename=entry.filename,
                    status="accepted",
                    document_id=response.document_id,
                    logical_document_id=response.logical_document_id,
                    document_version_id=response.document_version_id,
                    task_id=response.task_id,
                )
            )
        except HTTPException as exc:
            results.append(
                BulkUploadItemResponse(
                    filename=entry.filename,
                    status="rejected",
                    detail=str(exc.detail),
                )
            )
        finally:
            await upload.close()
    rejected = sum(item.status == "rejected" for item in results)
    return BulkUploadResponse(
        accepted=len(results) - rejected,
        rejected=rejected,
        items=results,
    )


@router.get(
    "/{document_id}/download",
    dependencies=[Depends(require_permission("document:read"))],
)
async def download_original(
    document_id: uuid.UUID,
    repo: ContractRepository = Depends(get_repository),
    settings: Settings = Depends(get_settings),
):
    """Download an original through a tenant check or a short-lived signed URL."""
    document = await repo.get_document(document_id)
    if document is None:
        raise HTTPException(status_code=404, detail="Document not found")
    result = await repo.session.execute(
        select(StoredObject).where(
            StoredObject.document_id == document_id,
            StoredObject.object_kind == "original",
            StoredObject.deleted_at.is_(None),
        )
    )
    stored_object = result.scalar_one_or_none()
    if stored_object is None:
        raise HTTPException(status_code=404, detail="Original object not found")
    storage = DocumentStorage(settings)
    signed_url = await storage.signed_download_url(stored_object.object_key)
    if signed_url:
        return {"url": signed_url, "expires_in": settings.STORAGE_SIGNED_URL_TTL_SECONDS}
    content = await storage.get(stored_object.object_key)
    return Response(
        content=content,
        media_type=stored_object.mime_type,
        headers={"Content-Disposition": f'attachment; filename="{document.filename}"'},
    )


@router.get("/tasks/{task_id}", response_model=TaskStatusResponse)
async def get_ingestion_task(
    task_id: str, session: AsyncSession = Depends(get_db_session)
) -> TaskStatusResponse:
    """Return durable job state, falling back to the broker result when necessary."""
    durable = (
        await session.execute(select(BackgroundJob).where(BackgroundJob.task_id == task_id))
    ).scalar_one_or_none()
    if durable:
        return TaskStatusResponse(
            task_id=task_id,
            status=durable.status,
            result=durable.payload if durable.status == "completed" else None,
            error=durable.last_error,
        )
    from celery.result import AsyncResult

    result = AsyncResult(task_id, app=celery_app)
    payload = result.result if result.successful() and isinstance(result.result, dict) else None
    error = str(result.result) if result.failed() else None
    return TaskStatusResponse(task_id=task_id, status=result.status, result=payload, error=error)


@router.get("", response_model=DocumentListResponse)
async def list_contracts(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    repo: ContractRepository = Depends(get_repository),
) -> DocumentListResponse:
    """Retrieve paginated list of all indexed contracts."""
    docs = await repo.list_documents(status=status_filter, limit=limit, offset=offset)
    total = await repo.count_documents(status=status_filter)

    items: list[DocumentResponse] = []
    for d, chunk_count in docs:
        items.append(
            DocumentResponse(
                id=d.id,
                filename=d.filename,
                file_type=d.file_type,
                file_size_bytes=d.file_size_bytes,
                page_count=d.page_count,
                processing_status=d.processing_status,
                processing_error=d.processing_error,
                metadata_=d.metadata_ or {},
                created_at=d.created_at,
                chunk_count=chunk_count,
            )
        )

    return DocumentListResponse(documents=items, total_count=total)


@router.get("/{document_id}", response_model=DocumentResponse)
async def get_contract_detail(
    document_id: uuid.UUID,
    repo: ContractRepository = Depends(get_repository),
) -> DocumentResponse:
    """Retrieve full metadata for a specific contract."""
    d = await repo.get_document(document_id)
    if not d:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Document with ID {document_id} not found.",
        )

    chunk_count = await repo.count_document_chunks(document_id)
    return DocumentResponse(
        id=d.id,
        filename=d.filename,
        file_type=d.file_type,
        file_size_bytes=d.file_size_bytes,
        page_count=d.page_count,
        processing_status=d.processing_status,
        processing_error=d.processing_error,
        metadata_=d.metadata_ or {},
        created_at=d.created_at,
        chunk_count=chunk_count,
    )


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_permission("document:write"))],
)
async def delete_contract(
    document_id: uuid.UUID,
    tenant: TenantContext = Depends(get_tenant_context),
    repo: ContractRepository = Depends(get_repository),
    settings: Settings = Depends(get_settings),
    redis_client=Depends(get_redis_client),
):
    """Delete a contract and its associated vector chunks from the database."""
    document = await repo.get_document(document_id)
    objects = list(
        (
            await repo.session.execute(
                select(StoredObject).where(
                    StoredObject.document_id == document_id,
                    StoredObject.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    now = datetime.now(UTC)
    blocked = next(
        (
            item
            for item in objects
            if item.legal_hold or (item.retention_until and item.retention_until > now)
        ),
        None,
    )
    if blocked:
        deletion = DeletionRequest(
            organization_id=tenant.organization_id,
            resource_type="document",
            resource_id=str(document_id),
            requested_by=tenant.subject,
            reason="API deletion request",
            status="blocked",
            blocked_reason="legal_hold" if blocked.legal_hold else "retention_period",
        )
        repo.session.add(deletion)
        await record_audit_event(
            repo.session,
            tenant,
            action="document.deletion_blocked",
            resource_type="document",
            resource_id=str(document_id),
            details={"reason": deletion.blocked_reason},
        )
        await repo.session.commit()
        raise HTTPException(
            status_code=409, detail=f"Deletion blocked by {deletion.blocked_reason}"
        )
    success = await repo.delete_document(document_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Document {document_id} not found for deletion.",
        )
    object_key = (document.metadata_ or {}).get("storage_key") if document else None
    await record_audit_event(
        repo.session,
        tenant,
        action="document.deleted",
        resource_type="document",
        resource_id=str(document_id),
        details={"storage_key": object_key},
    )
    storage = DocumentStorage(settings)
    for stored_object in objects:
        try:
            await storage.delete(stored_object.object_key)
            stored_object.deleted_at = now
        except Exception as exc:
            logger.warning(
                "Original object deletion failed", key=stored_object.object_key, error=str(exc)
            )
    await repo.session.commit()
    if redis_client is not None:
        try:
            await IntelligenceCache.invalidate_org(tenant.organization_id, redis_client)
            await redis_client.incr(f"rag:corpus_version:{tenant.organization_id}")
        except Exception as exc:
            logger.warning("Cache invalidation after document deletion failed", error=str(exc))
    return None


@router.post(
    "/seed",
    summary="Ingest authentic commercial contracts dataset into database",
    dependencies=[Depends(require_permission("tenant:admin"))],
)
async def seed_documents(
    limit: int = Query(30, ge=1, le=100, description="Number of contracts to index"),
    force: bool = Query(False, description="Force re-indexing of already existing files"),
    session: AsyncSession = Depends(get_db_session),
) -> dict:
    """Trigger on-demand batch seeding of authentic commercial enterprise contracts."""
    from termnova.scripts.seed_real_contracts import seed_real_contracts

    try:
        stats = await seed_real_contracts(limit=limit, force_reindex=force, session=session)
        return {
            "status": "success",
            "message": f"Indexed {stats['indexed']} authentic enterprise contracts ({stats['skipped']} skipped, {stats['failed']} failed).",
            "stats": stats,
        }
    except Exception as exc:
        logger.error("seed_documents_endpoint_error", error=str(exc))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to seed contracts: {str(exc)}",
        ) from exc
