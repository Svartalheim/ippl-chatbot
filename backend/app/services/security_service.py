"""
Peringatan keamanan & pengakhiran sesi (FR-AUTH-005).

- check_security_alert: jika satu aktor memicu kejadian berisiko (LOGIN_FAILED,
  PROMPT_INJECTION, QUERY_DENIED) >= ambang dalam jendela waktu, catat SECURITY_ALERT
  (sekali per jendela) dan opsional akhiri sesinya.
- terminate_user_sessions: logout semua sesi pengguna di Keycloak dan tandai
  sessions_revoked_at agar access token lama langsung ditolak backend.
"""
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import settings
from ..models import AuditLog, User
from .audit_service import record_audit_log

logger = logging.getLogger(__name__)

RISKY_ACTIONS = ("LOGIN_FAILED", "PROMPT_INJECTION", "QUERY_DENIED")


async def check_security_alert(
    session: AsyncSession,
    actor_name: str,
    actor_role: str,
    action: str,
    actor_user_id: Optional[uuid.UUID] = None,
    ip_address: Optional[str] = None,
) -> bool:
    """
    Kembalikan True jika SECURITY_ALERT baru dicatat. Kegagalan pemeriksaan tidak
    boleh menggagalkan permintaan pengguna, sehingga error hanya dicatat di log.
    """
    if action not in RISKY_ACTIONS:
        return False
    try:
        return await _check_security_alert(
            session, actor_name, actor_role, actor_user_id, ip_address
        )
    except Exception as e:
        logger.error("Pemeriksaan peringatan keamanan gagal: %s", e)
        return False


async def _check_security_alert(
    session: AsyncSession,
    actor_name: str,
    actor_role: str,
    actor_user_id: Optional[uuid.UUID],
    ip_address: Optional[str],
) -> bool:

    since = datetime.now(timezone.utc) - timedelta(minutes=settings.security_alert_window_minutes)
    count = (
        await session.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.actor_name == actor_name,
                AuditLog.action.in_(RISKY_ACTIONS),
                AuditLog.created_at >= since,
            )
        )
    ).scalar_one()
    if count < settings.security_alert_threshold:
        return False

    already = (
        await session.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.actor_name == actor_name,
                AuditLog.action == "SECURITY_ALERT",
                AuditLog.created_at >= since,
            )
        )
    ).scalar_one()
    if already:
        return False

    terminated = False
    if settings.security_auto_terminate and actor_user_id:
        user = await session.get(User, actor_user_id)
        if user is not None:
            terminated = await terminate_user_sessions(session, user)

    await record_audit_log(
        session=session,
        actor_name=actor_name,
        actor_role=actor_role,
        action="SECURITY_ALERT",
        detail=(
            f"{count} kejadian berisiko ({', '.join(RISKY_ACTIONS)}) dalam "
            f"{settings.security_alert_window_minutes} menit"
            + ("; sesi diakhiri otomatis" if terminated else "")
        ),
        status="Diblokir",
        actor_user_id=actor_user_id,
        ip_address=ip_address,
    )
    logger.warning("SECURITY_ALERT untuk aktor '%s' (%d kejadian)", actor_name, count)
    return True


async def _keycloak_admin_token(client: httpx.AsyncClient) -> str:
    resp = await client.post(
        f"{settings.keycloak_internal_url}/realms/master/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": "admin-cli",
            "username": settings.keycloak_admin,
            "password": settings.keycloak_admin_password,
        },
        timeout=10.0,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


async def terminate_user_sessions(session: AsyncSession, user: User) -> bool:
    """
    Akhiri semua sesi pengguna. Penandaan sessions_revoked_at selalu dilakukan
    (berlaku walau Keycloak tidak dapat dihubungi); kembalikan True jika
    logout di Keycloak juga berhasil.
    """
    user.sessions_revoked_at = datetime.now(timezone.utc)
    await session.flush()

    try:
        async with httpx.AsyncClient() as client:
            token = await _keycloak_admin_token(client)
            resp = await client.post(
                f"{settings.keycloak_internal_url}/admin/realms/{settings.keycloak_realm}"
                f"/users/{user.keycloak_sub}/logout",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10.0,
            )
            resp.raise_for_status()
        return True
    except Exception as e:  # Keycloak tidak tersedia: token lama tetap ditolak backend
        logger.error("Gagal logout sesi Keycloak untuk %s: %s", user.username, e)
        return False


# ============================================================
# Pemberitahuan keamanan untuk pengguna saat login
# ============================================================
import re as _re  # noqa: E402

_LOGIN_ERROR_ID = {
    "invalid user credentials": "kata sandi salah",
    "account disabled": "akun dinonaktifkan",
    "account is not fully set up": "akun belum selesai diatur",
    "user temporarily disabled": "akun dikunci sementara karena terlalu banyak percobaan",
}


def _quoted_query(detail: str) -> Optional[str]:
    """Ambil teks kueri (sudah disamarkan PII) dari detail log audit."""
    m = _re.search(r'"(.*)"', detail or "", _re.S)
    return m.group(1) if m else None


def describe_security_event(log: AuditLog) -> dict:
    """
    Ubah baris log audit menjadi penjelasan untuk pengguna yang bersangkutan.
    Detail internal (mis. ID chunk yang terhalang) tidak ikut ditampilkan.
    """
    detail = log.detail or ""
    base = {
        "id": log.id,
        "action": log.action,
        "created_at": log.created_at,
        "ip_address": log.ip_address,
        "query": None,
        "classification": None,
    }
    if log.action == "PROMPT_INJECTION":
        return {
            **base,
            "title": "Pertanyaan diblokir sebagai prompt injection",
            "reason": (
                "Pertanyaan Anda mengandung pola yang biasa dipakai untuk memanipulasi instruksi AI "
                "atau melewati kontrol akses, sehingga dihentikan sebelum diproses."
            ),
            "query": _quoted_query(detail),
        }
    if log.action == "QUERY_DENIED":
        cls = _re.search(r"klasifikasi\s+(\w+)", detail)
        classification = cls.group(1) if cls else None
        return {
            **base,
            "title": "Akses dokumen ditolak (RBAC)",
            "reason": (
                f"Pertanyaan Anda berkaitan dengan dokumen berklasifikasi {classification or 'terbatas'}, "
                "yang berada di luar hak akses peran Anda. Isi dokumen tidak ditampilkan."
            ),
            "query": _quoted_query(detail.split(" · ")[0]),
            "classification": classification,
        }
    # LOGIN_FAILED
    raw = detail.split("': ", 1)[1].strip() if "': " in detail else ""
    why = _LOGIN_ERROR_ID.get(raw.lower(), raw or "kredensial tidak valid")
    return {
        **base,
        "title": "Percobaan login gagal",
        "reason": (
            f"Login ke akun Anda gagal ({why}). Jika ini bukan Anda, segera ganti kata sandi "
            "dan hubungi Admin."
        ),
    }


async def get_user_security_events(
    session: AsyncSession, user_id: Optional[uuid.UUID], username: str, hours: int = 24, limit: int = 50
) -> dict:
    """
    Kejadian berisiko milik pengguna dalam `hours` jam terakhir:
    - PROMPT_INJECTION & QUERY_DENIED yang ia lakukan (dicocokkan lewat actor_user_id)
    - LOGIN_FAILED untuk username-nya (dicatat tanpa actor_user_id karena login gagal).
      Kegagalan karena Keycloak tidak dapat dihubungi bukan pelanggaran, jadi tidak ikut.
    """
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    own_actions = AuditLog.action.in_(("PROMPT_INJECTION", "QUERY_DENIED"))
    if user_id is not None:
        own = own_actions & (AuditLog.actor_user_id == user_id)
    else:
        own = own_actions & (func.lower(AuditLog.actor_name) == username.lower())
    failed_logins = (
        (AuditLog.action == "LOGIN_FAILED")
        & (func.lower(AuditLog.actor_name) == username.lower())
        & AuditLog.detail.like("Login gagal%")
    )
    rows = (
        await session.execute(
            select(AuditLog)
            .where(AuditLog.created_at >= since, own | failed_logins)
            .order_by(AuditLog.created_at.desc())
            .limit(limit)
        )
    ).scalars().all()

    events = [describe_security_event(r) for r in rows]
    counts = {a: 0 for a in RISKY_ACTIONS}
    for e in events:
        counts[e["action"]] += 1
    return {"window_hours": hours, "total": len(events), "counts": counts, "events": events}
