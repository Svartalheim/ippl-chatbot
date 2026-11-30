"""
Router Admin untuk Dasbor Kesehatan Sistem, Kelola Dokumen, Matriks Peran & Izin RBAC, serta Manajemen Pengguna.
Dilindungi oleh autentikasi dengan peran Admin.
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
import uuid

import httpx
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from sqlalchemy import func, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from fastapi.responses import FileResponse

from ..auth import UserInfo, current_user, get_user_allowed_classifications, require_permission
from ..config import settings
from ..db import get_session
from ..models import ChatMessage, Document, DocumentChunk, Feedback, Role, User
from ..schemas import (
    ClassificationType,
    DashboardHealthResponse,
    DocumentItemResponse,
    DocumentListResponse,
    DocumentResponse,
    DocumentUpdate,
    RoleCreate,
    RoleResponse,
    RoleUpdate,
    RoleWithUserCountResponse,
    UserResponse,
    UserRoleUpdate,
)
from ..services.audit_service import record_audit_log
from ..services.ingestion_service import (
    STORAGE_DIR,
    UploadValidationError,
    compute_sha256,
    find_duplicate,
    ingest_document,
    reindex_all_documents,
    sanitize_filename,
    validate_upload,
)
from ..services.document_access import get_viewable_document
from ..services.security_service import terminate_user_sessions
from ..services.health_service import (
    build_hourly_slots,
    check_external_services,
    fastapi_status,
    p95_seconds,
)

router = APIRouter(
    prefix="/admin",
    tags=["Admin"],
    # Konsol Admin terbuka bagi peran dengan izin Kelola dokumen ATAU Kelola RBAC;
    # tiap endpoint di bawah mempersempit sesuai izinnya.
    dependencies=[Depends(require_permission("can_manage_docs", "can_manage_rbac"))],
)


# ========================================================
# 1. Dasbor Kesehatan Sistem (Gambar 4)
# ========================================================
@router.get("/dashboard/health", response_model=DashboardHealthResponse, summary="Dasbor kesehatan sistem")
async def get_dashboard_health(session: AsyncSession = Depends(get_session)):
    """
    Metrik dasbor kesehatan sistem. Semua nilai dihitung dari data nyata:
    - Kueri hari ini & kemarin (batas hari mengikuti DASHBOARD_UTC_OFFSET_HOURS)
    - Latensi p95 24 jam terakhir & per jam (None bila belum ada kueri)
    - Pengguna aktif 24 jam (aktor unik di log audit), akun terdaftar, sesi login Keycloak
    - Rasio umpan balik positif (None bila belum ada penilaian)
    - Status layanan hasil pemeriksaan langsung (FastAPI, PostgreSQL, LLM, embedding, Keycloak, worker)
    - Jumlah dokumen per klasifikasi & kejadian keamanan 24 jam
    """
    from ..models import AuditLog

    tz = timezone(timedelta(hours=settings.dashboard_utc_offset_hours))
    now = datetime.now(timezone.utc)
    start_of_today = now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    start_of_yesterday = start_of_today - timedelta(days=1)
    last_24h = now - timedelta(hours=24)

    # Pemeriksaan layanan eksternal berjalan paralel dengan query database di bawah
    external_task = asyncio.create_task(check_external_services())

    # 1. PostgreSQL: ukur waktu respons
    t0 = time.perf_counter()
    await session.execute(select(1))
    db_ping_ms = int((time.perf_counter() - t0) * 1000)

    # 2. Kueri hari ini & kemarin
    async def count_user_queries(since: datetime, until: Optional[datetime] = None) -> int:
        stmt = select(func.count(ChatMessage.id)).where(
            ChatMessage.sender == "user", ChatMessage.created_at >= since
        )
        if until is not None:
            stmt = stmt.where(ChatMessage.created_at < until)
        return (await session.execute(stmt)).scalar_one() or 0

    queries_today = await count_user_queries(start_of_today)
    queries_yesterday = await count_user_queries(start_of_yesterday, start_of_today)

    # 3. Latensi p95 (24 jam) dan per jam
    answered = (
        ChatMessage.sender == "assistant",
        ChatMessage.latency_ms.isnot(None),
        ChatMessage.created_at >= last_24h,
    )
    p95_expr = func.percentile_cont(0.95).within_group(ChatMessage.latency_ms.asc())
    p95_ms = (await session.execute(select(p95_expr).where(*answered))).scalar_one_or_none()

    bucket = func.date_trunc(literal_column("'hour'"), ChatMessage.created_at)
    hourly_rows = (
        await session.execute(
            select(bucket, p95_expr, func.count(ChatMessage.id))
            .where(
                ChatMessage.sender == "assistant",
                ChatMessage.latency_ms.isnot(None),
                ChatMessage.created_at >= now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=23),
            )
            .group_by(bucket)
        )
    ).all()
    hourly_p95_latency = build_hourly_slots(hourly_rows, now, tz)

    # 4. Pengguna: aktif 24 jam (aktor unik di log audit) & akun terdaftar
    active_users_24h = (
        await session.execute(
            select(func.count(func.distinct(AuditLog.actor_user_id))).where(
                AuditLog.created_at >= last_24h, AuditLog.actor_user_id.isnot(None)
            )
        )
    ).scalar_one() or 0
    registered_accounts = (
        await session.execute(select(func.count(User.id)).where(User.is_active.is_(True)))
    ).scalar_one() or 0

    # 5. Umpan balik positif (None bila belum ada penilaian)
    total_feedbacks = (await session.execute(select(func.count(Feedback.id)))).scalar_one() or 0
    positive_feedbacks = (
        await session.execute(select(func.count(Feedback.id)).where(Feedback.is_positive.is_(True)))
    ).scalar_one() or 0
    positive_feedback_ratio = (
        round(positive_feedbacks / total_feedbacks * 100, 1) if total_feedbacks else None
    )

    # 6. Dokumen, vektor, antrean ingestion
    total_docs = (await session.execute(select(func.count(Document.id)))).scalar_one() or 0
    total_chunks = (await session.execute(select(func.count(DocumentChunk.id)))).scalar_one() or 0
    processing_count = (
        await session.execute(select(func.count(Document.id)).where(Document.status == "Memproses"))
    ).scalar_one() or 0

    class_res = (
        await session.execute(
            select(Document.classification, func.count(Document.id)).group_by(Document.classification)
        )
    ).all()
    class_map = {row[0]: row[1] for row in class_res}
    documents_by_classification = {
        "Public": class_map.get("Public", 0),
        "HR": class_map.get("HR", 0),
        "Finance": class_map.get("Finance", 0),
        "Legal": class_map.get("Legal", 0),
        "Confidential": class_map.get("Confidential", 0),
        "total": total_docs,
    }

    # 7. Kejadian keamanan 24 jam
    async def count_action(action: str) -> int:
        return (
            await session.execute(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == action, AuditLog.created_at >= last_24h
                )
            )
        ).scalar_one() or 0

    security_events_24h = {
        "security_alerts": await count_action("SECURITY_ALERT"),
        "prompt_injection_blocked": await count_action("PROMPT_INJECTION"),
        "rbac_denied": await count_action("QUERY_DENIED"),
        "keycloak_login_failed": await count_action("LOGIN_FAILED"),
    }

    # 8. Status layanan
    external = await external_task
    services_status = {
        "fastapi": fastapi_status(),
        "postgres": {
            "name": "PostgreSQL + pgvector",
            "status": "Sehat",  # query di atas berhasil, jadi database dapat diakses
            "detail": f"{total_docs} dokumen · {total_chunks} vektor · {db_ping_ms} ms",
            "documents_count": total_docs,
            "vectors_count": total_chunks,
        },
        "llm": external["llm"],
        "embedding": external["embedding"],
        "keycloak": external["keycloak"],
        "worker": {
            "name": "Worker ingestion",
            "status": "Sibuk" if processing_count else "Sehat",
            "detail": f"{processing_count} dokumen dalam antrean",
            "queue_count": processing_count,
        },
    }
    unhealthy_services = [
        svc["name"] for svc in services_status.values() if svc["status"] == "Gangguan"
    ]

    return DashboardHealthResponse(
        queries_today=queries_today,
        queries_yesterday=queries_yesterday,
        p95_latency_seconds=p95_seconds(p95_ms),
        p95_target_seconds=5.0,
        active_users_count=active_users_24h,
        registered_accounts_count=registered_accounts,
        active_sessions_count=external["keycloak"].get("active_sessions"),
        positive_feedback_ratio=positive_feedback_ratio,
        positive_feedbacks_count=positive_feedbacks,
        total_feedbacks_count=total_feedbacks,
        hourly_p95_latency=hourly_p95_latency,
        services_status=services_status,
        unhealthy_services=unhealthy_services,
        documents_by_classification=documents_by_classification,
        security_events_24h=security_events_24h,
    )


# ========================================================
# 2. Kelola Dokumen (Gambar 5)
# ========================================================
@router.get("/documents", dependencies=[Depends(require_permission("can_manage_docs"))], response_model=DocumentListResponse, summary="Daftar dokumen terkelola")
async def list_documents(
    search: Optional[str] = None,
    classification: Optional[str] = "Semua",
    status_filter: Optional[str] = Query("Semua", alias="status"),
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
):
    """
    Mengambil daftar dokumen dengan filter search, klasifikasi, status, pagination,
    beserta agregasi ringkasan jumlah per klasifikasi.
    """
    # 1. Ringkasan seluruh klasifikasi
    stmt_summary = select(Document.classification, func.count(Document.id)).group_by(
        Document.classification
    )
    summary_rows = (await session.execute(stmt_summary)).all()
    summary_map = {row[0]: row[1] for row in summary_rows}
    total_all = sum(summary_map.values())

    summary = {
        "Semua": total_all,
        "Public": summary_map.get("Public", 0),
        "HR": summary_map.get("HR", 0),
        "Finance": summary_map.get("Finance", 0),
        "Legal": summary_map.get("Legal", 0),
        "Confidential": summary_map.get("Confidential", 0),
    }

    # 2. Query filter dokumen
    stmt = (
        select(Document)
        .options(selectinload(Document.uploader))
        .order_by(Document.created_at.desc())
    )

    if search:
        stmt = stmt.where(Document.filename.ilike(f"%{search}%"))

    if classification and classification != "Semua":
        stmt = stmt.where(Document.classification == classification)

    if status_filter and status_filter != "Semua":
        stmt = stmt.where(Document.status == status_filter)

    # Hitung total filter
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total_filtered = (await session.execute(count_stmt)).scalar_one() or 0

    # Paginate
    offset = (page - 1) * page_size
    stmt = stmt.offset(offset).limit(page_size)
    docs = (await session.execute(stmt)).scalars().all()

    doc_items = []
    for d in docs:
        uploader_name = (
            d.uploader.full_name or d.uploader.username if d.uploader else "Admin Sistem"
        )
        doc_items.append(
            DocumentItemResponse(
                id=d.id,
                filename=d.filename,
                file_type=d.file_type,
                file_size_bytes=d.file_size_bytes,
                classification=d.classification,
                status=d.status,
                error_message=d.error_message,
                chunk_count=d.chunk_count,
                uploaded_by=d.uploaded_by,
                uploader_name=uploader_name,
                created_at=d.created_at,
                updated_at=d.updated_at,
            )
        )

    total_pages = max(1, (total_filtered + page_size - 1) // page_size)

    return DocumentListResponse(
        documents=doc_items,
        total=total_filtered,
        page=page,
        total_pages=total_pages,
        summary=summary,
    )


@router.post("/documents/upload", dependencies=[Depends(require_permission("can_manage_docs"))], response_model=DocumentResponse, summary="Unggah dokumen baru")
async def upload_document(
    request: Request,
    file: UploadFile = File(...),
    classification: ClassificationType = Form(...),
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    """
    Mengunggah dokumen PDF/DOCX (maksimal 20 MB), mengekstrak teks,
    membuat chunking & embedding, serta mencatat event DOC_UPLOAD ke audit_logs.
    """
    user_id = uuid.UUID(user.db_id) if user.db_id else None
    client_ip = request.client.host if request.client else None

    # Validasi: nama file aman, ekstensi, ukuran, tanda tangan file (NFR-SEC-006/013)
    filename = sanitize_filename(file.filename or "dokumen")
    file_bytes = await file.read()
    try:
        ext = validate_upload(filename, file_bytes)
    except UploadValidationError as e:
        await record_audit_log(
            session=session,
            actor_name=user.full_name or user.username,
            actor_role="Admin",
            action="DOC_UPLOAD",
            detail=f"Unggahan '{filename}' ditolak validasi: {e}",
            status="Gagal",
            actor_user_id=user_id,
            ip_address=client_ip,
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # Deteksi duplikat berdasarkan SHA-256 isi file
    duplicate = await find_duplicate(session, compute_sha256(file_bytes))
    if duplicate is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Dokumen dengan isi yang sama sudah ada: '{duplicate.filename}'.",
        )

    # Jalankan ingestion
    doc = await ingest_document(
        session=session,
        filename=filename,
        file_type=ext,
        file_bytes=file_bytes,
        classification=classification,
        uploaded_by=user_id,
    )

    # Catat audit log
    await record_audit_log(
        session=session,
        actor_name=user.full_name or user.username,
        actor_role="Admin",
        action="DOC_UPLOAD",
        detail=f"Dokumen '{filename}' ({classification}) berhasil diunggah ({len(file_bytes)} bytes)",
        status="Berhasil" if doc.status == "Terindeks" else "Gagal",
        actor_user_id=user_id,
        ip_address=client_ip,
    )

    return doc


@router.post("/documents/reindex-all", dependencies=[Depends(require_permission("can_manage_docs"))], summary="Indeks ulang seluruh dokumen")
async def reindex_all(
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    """
    Mengindeks ulang seluruh dokumen yang ada di sistem ke pgvector.
    """
    user_id = uuid.UUID(user.db_id) if user.db_id else None
    client_ip = request.client.host if request.client else None

    result = await reindex_all_documents(session)

    await record_audit_log(
        session=session,
        actor_name=user.full_name or user.username,
        actor_role="Admin",
        action="DOC_REINDEX",
        detail=f"Indeks ulang seluruh dokumen: {result['reindexed']} berhasil, {result['failed']} gagal",
        status="Berhasil",
        actor_user_id=user_id,
        ip_address=client_ip,
    )

    return {"status": "ok", "message": "Proses indeks ulang selesai.", "result": result}


@router.patch("/documents/{doc_id}", dependencies=[Depends(require_permission("can_manage_docs"))], response_model=DocumentResponse, summary="Ubah klasifikasi dokumen")
async def update_document(
    doc_id: uuid.UUID,
    body: DocumentUpdate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    """
    Mengubah klasifikasi dokumen (serta menyelaraskan metadata seluruh chunk di pgvector).
    """
    user_id = uuid.UUID(user.db_id) if user.db_id else None
    client_ip = request.client.host if request.client else None

    stmt = select(Document).where(Document.id == doc_id)
    res = await session.execute(stmt)
    doc = res.scalar_one_or_none()
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dokumen tidak ditemukan.",
        )

    old_class = doc.classification
    if body.classification and body.classification != old_class:
        doc.classification = body.classification
        # Update seluruh chunk dokumen
        await session.execute(
            update(DocumentChunk)
            .where(DocumentChunk.document_id == doc_id)
            .values(classification=body.classification)
        )
        await session.commit()
        await session.refresh(doc)

        await record_audit_log(
            session=session,
            actor_name=user.full_name or user.username,
            actor_role="Admin",
            action="DOC_RECLASSIFY",
            detail=f"Klasifikasi dokumen '{doc.filename}' diubah dari [{old_class}] menjadi [{body.classification}]",
            status="Berhasil",
            actor_user_id=user_id,
            ip_address=client_ip,
        )

    if body.legal_hold is not None and body.legal_hold != doc.legal_hold:
        doc.legal_hold = body.legal_hold
        await session.commit()
        await session.refresh(doc)
        await record_audit_log(
            session=session,
            actor_name=user.full_name or user.username,
            actor_role="Admin",
            action="LEGAL_HOLD",
            detail=f"Legal hold dokumen '{doc.filename}' {'diaktifkan' if doc.legal_hold else 'dicabut'}",
            status="Berhasil",
            actor_user_id=user_id,
            ip_address=client_ip,
        )

    return doc


_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


@router.get("/documents/{doc_id}/preview", dependencies=[Depends(require_permission("can_manage_docs"))], summary="Pratinjau isi dokumen (teks per chunk)")
async def preview_document(
    doc_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    """
    Mengembalikan metadata dokumen, apakah file aslinya tersimpan, dan teks hasil ekstraksi
    per chunk. Dipakai untuk dokumen tanpa file asli (seed) dan DOCX (tidak bisa dirender browser).
    """
    doc = await get_viewable_document(doc_id, request, session, user, default_role="Admin")
    chunks = (
        await session.execute(
            select(DocumentChunk)
            .where(DocumentChunk.document_id == doc.id)
            .order_by(DocumentChunk.chunk_index.asc())
        )
    ).scalars().all()
    return {
        "id": str(doc.id),
        "filename": doc.filename,
        "file_type": doc.file_type,
        "classification": doc.classification,
        "has_file": (STORAGE_DIR / f"{doc.id}_{doc.filename}").exists(),
        "chunks": [
            {
                "chunk_index": c.chunk_index,
                "page_number": c.page_number,
                "section_title": c.section_title,
                "content": c.content,
            }
            for c in chunks
        ],
    }


@router.get("/documents/{doc_id}/file", dependencies=[Depends(require_permission("can_manage_docs"))], summary="Buka file asli dokumen")
async def get_document_file(
    doc_id: uuid.UUID,
    request: Request,
    download: bool = Query(False, description="true = unduh sebagai lampiran"),
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    doc = await get_viewable_document(doc_id, request, session, user, default_role="Admin")
    path = STORAGE_DIR / f"{doc.id}_{doc.filename}"
    if not path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="File asli tidak tersimpan (mis. dokumen seed). Gunakan pratinjau teks.",
        )
    return FileResponse(
        path,
        media_type=_MEDIA_TYPES.get(doc.file_type, "application/octet-stream"),
        filename=doc.filename,
        content_disposition_type="attachment" if download else "inline",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.delete("/documents/{doc_id}", dependencies=[Depends(require_permission("can_manage_docs"))], summary="Hapus dokumen")
async def delete_document(
    doc_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    """
    Menghapus dokumen dari sistem beserta chunks di pgvector dan mencatat event DOC_DELETE.
    """
    user_id = uuid.UUID(user.db_id) if user.db_id else None
    client_ip = request.client.host if request.client else None

    stmt = select(Document).where(Document.id == doc_id)
    res = await session.execute(stmt)
    doc = res.scalar_one_or_none()
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dokumen tidak ditemukan.",
        )

    if doc.legal_hold:
        raise HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail="Dokumen sedang dalam legal hold dan tidak dapat dihapus.",
        )

    filename = doc.filename
    classification = doc.classification

    # Hapus file fisik jika ada
    saved_path = STORAGE_DIR / f"{doc.id}_{doc.filename}"
    if saved_path.exists():
        try:
            saved_path.unlink()
        except Exception:
            pass

    await session.delete(doc)
    await session.commit()

    await record_audit_log(
        session=session,
        actor_name=user.full_name or user.username,
        actor_role="Admin",
        action="DOC_DELETE",
        detail=f"Dokumen '{filename}' (Klasifikasi: {classification}) dihapus oleh Admin",
        status="Berhasil",
        actor_user_id=user_id,
        ip_address=client_ip,
    )

    return {"status": "deleted", "id": str(doc_id), "filename": filename}


# ========================================================
# 3. Kelola Peran & Izin RBAC (Gambar 6)
# ========================================================
async def _rbac_managers_remaining(
    session: AsyncSession,
    exclude_role_id: Optional[int] = None,
    exclude_user_id: Optional[uuid.UUID] = None,
) -> int:
    """Jumlah pengguna aktif yang tetap memegang izin Kelola RBAC setelah perubahan."""
    stmt = (
        select(func.count(User.id))
        .join(Role, Role.id == User.role_id)
        .where(User.is_active.is_(True), Role.can_manage_rbac.is_(True))
    )
    if exclude_role_id is not None:
        stmt = stmt.where(Role.id != exclude_role_id)
    if exclude_user_id is not None:
        stmt = stmt.where(User.id != exclude_user_id)
    return (await session.execute(stmt)).scalar_one() or 0


_LOCKOUT_DETAIL = (
    "Perubahan ditolak: tidak akan ada lagi pengguna aktif dengan izin Kelola RBAC, "
    "sehingga halaman Peran & Izin tidak bisa diakses siapa pun. "
    "Berikan izin ini ke peran/pengguna lain terlebih dahulu."
)


@router.get("/roles", dependencies=[Depends(require_permission("can_manage_rbac"))], response_model=List[RoleWithUserCountResponse], summary="Daftar peran & matriks RBAC")
async def list_roles(session: AsyncSession = Depends(get_session)):
    """
    Mengambil seluruh peran dan matriks izin RBAC beserta jumlah pengguna aktif per peran.
    """
    stmt = (
        select(Role, func.count(User.id).label("user_count"))
        .outerjoin(User, User.role_id == Role.id)
        .group_by(Role.id)
        .order_by(Role.id.asc())
    )
    res = await session.execute(stmt)
    role_list = []
    for role, count in res.all():
        role_list.append(
            RoleWithUserCountResponse(
                id=role.id,
                name=role.name,
                description=role.description,
                allowed_classifications=role.allowed_classifications,
                can_manage_docs=role.can_manage_docs,
                can_manage_rbac=role.can_manage_rbac,
                can_view_audit=role.can_view_audit,
                created_at=role.created_at,
                user_count=count,
            )
        )
    return role_list


@router.post("/roles", dependencies=[Depends(require_permission("can_manage_rbac"))], response_model=RoleResponse, summary="Buat peran baru")
async def create_role(
    body: RoleCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    """
    Membuat peran baru beserta penetapan izin dokumen dan sistem.
    """
    user_id = uuid.UUID(user.db_id) if user.db_id else None
    client_ip = request.client.host if request.client else None

    if (await session.execute(select(Role.id).where(Role.name == body.name))).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Nama peran sudah dipakai.")

    new_role = Role(
        name=body.name,
        description=body.description,
        allowed_classifications=body.allowed_classifications,
        can_manage_docs=body.can_manage_docs,
        can_manage_rbac=body.can_manage_rbac,
        can_view_audit=body.can_view_audit,
    )
    session.add(new_role)
    await session.commit()
    await session.refresh(new_role)

    await record_audit_log(
        session=session,
        actor_name=user.full_name or user.username,
        actor_role="Admin",
        action="ROLE_UPDATE",
        detail=f"Peran baru '{body.name}' dibuat dengan izin: {body.allowed_classifications}",
        status="Berhasil",
        actor_user_id=user_id,
        ip_address=client_ip,
    )

    return new_role


@router.put("/roles/{role_id}", dependencies=[Depends(require_permission("can_manage_rbac"))], response_model=RoleResponse, summary="Perbarui izin peran")
async def update_role(
    role_id: int,
    body: RoleUpdate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(current_user),
):
    """
    Memperbarui konfigurasi matriks akses peran (Gambar 6).
    """
    user_id = uuid.UUID(user.db_id) if user.db_id else None
    client_ip = request.client.host if request.client else None

    stmt = select(Role).where(Role.id == role_id)
    res = await session.execute(stmt)
    role = res.scalar_one_or_none()
    if not role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Peran tidak ditemukan.",
        )

    if body.name is not None:
        role.name = body.name
    if body.description is not None:
        role.description = body.description
    if body.allowed_classifications is not None:
        role.allowed_classifications = body.allowed_classifications
    if body.can_manage_docs is not None:
        role.can_manage_docs = body.can_manage_docs
    if body.can_manage_rbac is not None:
        if role.can_manage_rbac and not body.can_manage_rbac:
            if await _rbac_managers_remaining(session, exclude_role_id=role.id) == 0:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_LOCKOUT_DETAIL)
        role.can_manage_rbac = body.can_manage_rbac
    if body.can_view_audit is not None:
        role.can_view_audit = body.can_view_audit

    await session.commit()
    await session.refresh(role)

    await record_audit_log(
        session=session,
        actor_name=user.full_name or user.username,
        actor_role="Admin",
        action="ROLE_UPDATE",
        detail=f"Izin peran '{role.name}' diperbarui: izin dokumen {role.allowed_classifications}",
        status="Berhasil",
        actor_user_id=user_id,
        ip_address=client_ip,
    )

    return role


# ========================================================
# 4. Manajemen Pengguna (Gambar 6 - Bagian Bawah)
# ========================================================
@router.get("/users", dependencies=[Depends(require_permission("can_manage_rbac"))], summary="Daftar pengguna tersinkron")
async def list_users(
    search: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
):
    """
    Mengambil daftar pengguna yang tersinkron dari Keycloak beserta perannya.
    """
    stmt = (
        select(User)
        .options(selectinload(User.role))
        .order_by(User.last_login_at.desc().nullslast())
    )

    if search:
        stmt = stmt.where(
            (User.username.ilike(f"%{search}%"))
            | (User.full_name.ilike(f"%{search}%"))
            | (User.email.ilike(f"%{search}%"))
        )

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total_users = (await session.execute(count_stmt)).scalar_one() or 0

    offset = (page - 1) * page_size
    stmt = stmt.offset(offset).limit(page_size)
    users = (await session.execute(stmt)).scalars().all()

    user_items = [
        UserResponse(
            id=u.id,
            keycloak_sub=u.keycloak_sub,
            username=u.username,
            full_name=u.full_name,
            email=u.email,
            role_id=u.role_id,
            is_active=u.is_active,
            last_login_at=u.last_login_at,
            created_at=u.created_at,
            role=RoleResponse.model_validate(u.role) if u.role else None,
        )
        for u in users
    ]

    total_pages = max(1, (total_users + page_size - 1) // page_size)
    return {
        "users": user_items,
        "total": total_users,
        "page": page,
        "total_pages": total_pages,
    }


@router.put("/users/{user_id}/role", dependencies=[Depends(require_permission("can_manage_rbac"))], response_model=UserResponse, summary="Ubah peran pengguna")
async def update_user_role(
    user_id: uuid.UUID,
    body: UserRoleUpdate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    admin_user: UserInfo = Depends(current_user),
):
    """
    Mengubah peran pengguna di sistem dan mencatat perubahan ke audit log.
    """
    admin_id = uuid.UUID(admin_user.db_id) if admin_user.db_id else None
    client_ip = request.client.host if request.client else None

    # Cari user
    stmt = select(User).options(selectinload(User.role)).where(User.id == user_id)
    res = await session.execute(stmt)
    target_user = res.scalar_one_or_none()
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Pengguna tidak ditemukan.",
        )

    # Cari role tujuan
    if body.role_id:
        role_stmt = select(Role).where(Role.id == body.role_id)
    elif body.role_name:
        role_stmt = select(Role).where(Role.name == body.role_name)
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Harap cantumkan role_id atau role_name.",
        )

    role_res = await session.execute(role_stmt)
    new_role = role_res.scalar_one_or_none()
    if not new_role:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Peran yang dituju tidak ditemukan.",
        )

    if target_user.role and target_user.role.can_manage_rbac and not new_role.can_manage_rbac:
        if await _rbac_managers_remaining(session, exclude_user_id=target_user.id) == 0:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_LOCKOUT_DETAIL)

    old_role_name = target_user.role.name if target_user.role else "Tanpa Peran"
    target_user.role_id = new_role.id
    await session.commit()
    await session.refresh(target_user)

    await record_audit_log(
        session=session,
        actor_name=admin_user.full_name or admin_user.username,
        actor_role="Admin",
        action="ROLE_UPDATE",
        detail=f"Peran pengguna '{target_user.username}' diubah dari [{old_role_name}] ke [{new_role.name}]",
        status="Berhasil",
        actor_user_id=admin_id,
        ip_address=client_ip,
    )

    return target_user


@router.post("/users/{user_id}/terminate-sessions", dependencies=[Depends(require_permission("can_manage_rbac"))], summary="Akhiri semua sesi pengguna")
async def terminate_sessions(
    user_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
    admin_user: UserInfo = Depends(current_user),
):
    """
    Mengakhiri semua sesi aktif pengguna: logout di Keycloak dan menolak access token
    yang diterbitkan sebelumnya (sessions_revoked_at). Dicatat sebagai SESSION_TERMINATE.
    """
    admin_id = uuid.UUID(admin_user.db_id) if admin_user.db_id else None
    client_ip = request.client.host if request.client else None

    target_user = await session.get(User, user_id)
    if not target_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pengguna tidak ditemukan.")
    if admin_id is not None and target_user.id == admin_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Gunakan Logout untuk mengakhiri sesi Anda sendiri.",
        )

    keycloak_ok = await terminate_user_sessions(session, target_user)
    await session.commit()

    await record_audit_log(
        session=session,
        actor_name=admin_user.full_name or admin_user.username,
        actor_role="Admin",
        action="SESSION_TERMINATE",
        detail=(
            f"Semua sesi pengguna '{target_user.username}' diakhiri"
            + ("" if keycloak_ok else " (Keycloak tidak dapat dihubungi; token lama tetap ditolak backend)")
        ),
        status="Berhasil",
        actor_user_id=admin_id,
        ip_address=client_ip,
    )
    return {"status": "terminated", "user_id": str(user_id), "keycloak_logout": keycloak_ok}
