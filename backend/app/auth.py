"""
Modul autentikasi dan validasi JWT dengan Keycloak
Menyediakan sinkronisasi user ke basis data, verifikasi RBAC, dan dependency user.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from .config import settings
from .db import get_session
from .models import Role, User

# Bearer token extractor
_bearer = HTTPBearer(auto_error=False)

# Keycloak JWKS client untuk validasi signature
_realm = settings.keycloak_realm
_jwks = jwt.PyJWKClient(
    f"{settings.keycloak_internal_url}/realms/{_realm}/protocol/openid-connect/certs",
    cache_keys=True,  # Cache public keys untuk performa
    max_cached_keys=16,
)
_valid_issuers = list(
    dict.fromkeys(
        [
            f"{settings.keycloak_public_url}/realms/{_realm}",
            f"{settings.keycloak_internal_url}/realms/{_realm}",
            f"http://keycloak:8080/realms/{_realm}",
            f"http://localhost:8080/realms/{_realm}",
            f"http://127.0.0.1:8080/realms/{_realm}",
            f"http://100.102.226.75:8080/realms/{_realm}",
        ]
    )
)

KNOWN_ROLES = ["Admin", "Manajemen", "Legal", "Finance", "HR", "Auditor", "Karyawan"]
PERMISSIONS = ("can_manage_docs", "can_manage_rbac", "can_view_audit")


class UserInfo:
    """Model informasi user dari JWT token dengan metadata RBAC basis data"""

    def __init__(self, token_data: dict):
        self._data = token_data
        self.db_user: Optional[User] = None
        self.db_id: Optional[str] = None
        self.role_name: str = "Karyawan"
        self.allowed_classifications: List[str] = ["Public"]
        # Izin dari matriks Peran & Izin (tabel roles), diisi oleh sync_user_to_db
        self.permissions: dict = {p: False for p in PERMISSIONS}

    @property
    def username(self) -> str:
        """Username dari Keycloak"""
        return self._data.get("preferred_username", "")

    @property
    def email(self) -> Optional[str]:
        """Email user"""
        return self._data.get("email")

    @property
    def first_name(self) -> Optional[str]:
        """Nama depan"""
        return self._data.get("given_name")

    @property
    def last_name(self) -> Optional[str]:
        """Nama belakang"""
        return self._data.get("family_name")

    @property
    def full_name(self) -> str:
        """Nama lengkap"""
        return self._data.get("name", self.username)

    @property
    def subject(self) -> str:
        """Subject ID (unique user ID dari Keycloak)"""
        return self._data.get("sub", "")

    @property
    def roles(self) -> list[str]:
        """Roles dari realm Keycloak"""
        realm_access = self._data.get("realm_access", {})
        return realm_access.get("roles", [])

    @property
    def client_roles(self) -> dict[str, list[str]]:
        """Roles per client"""
        return self._data.get("resource_access", {})

    @property
    def email_verified(self) -> bool:
        """Apakah email sudah diverifikasi"""
        return self._data.get("email_verified", False)

    @property
    def expires_at(self) -> Optional[datetime]:
        """Waktu expired token"""
        exp = self._data.get("exp")
        return datetime.fromtimestamp(exp, tz=timezone.utc) if exp else None

    @property
    def issued_at(self) -> Optional[datetime]:
        """Waktu token diterbitkan"""
        iat = self._data.get("iat")
        return datetime.fromtimestamp(iat, tz=timezone.utc) if iat else None

    @property
    def raw(self) -> dict:
        """Raw token data untuk akses field custom"""
        return self._data

    def has_role(self, role: str) -> bool:
        """Apakah token memuat realm role ini (klaim Keycloak).
        Untuk otorisasi gunakan role_name / require_roles, yang memakai peran di database."""
        return role in self.roles

    def has_client_role(self, client: str, role: str) -> bool:
        """Check apakah user memiliki role tertentu di client tertentu"""
        client_access = self.client_roles.get(client, {})
        return role in client_access.get("roles", [])

    def to_dict(self) -> dict:
        """Convert ke dictionary untuk response API"""
        return {
            "id": str(self.db_id) if self.db_id else None,
            "username": self.username,
            "email": self.email,
            "full_name": self.full_name,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "subject": self.subject,
            "roles": self.roles,
            "role": self.role_name,
            "allowed_classifications": self.allowed_classifications,
            "permissions": self.permissions,
            "email_verified": self.email_verified,
        }


def decode_token(token: str) -> dict:
    """
    Decode dan validasi JWT token dari Keycloak.
    """
    try:
        # Ambil public key dari JWKS endpoint
        key = _jwks.get_signing_key_from_jwt(token).key

        # Decode dan validasi token
        payload = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=_valid_issuers,
            options={
                "verify_aud": False,  # Keycloak default aud = "account"
                "verify_iss": True,
                "verify_exp": True,
                "verify_iat": True,
                "verify_nbf": True,
            },
        )
        return payload

    except jwt.ExpiredSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token sudah expired",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidIssuerError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token issuer tidak valid",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.InvalidSignatureError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token signature tidak valid",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except jwt.DecodeError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token format tidak valid",
            headers={"WWW-Authenticate": "Bearer"},
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token tidak valid: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )


async def _role_from_keycloak(session: AsyncSession, user_info: "UserInfo") -> Optional[Role]:
    """
    Petakan realm role Keycloak ke baris tabel roles. Hanya dipakai saat pengguna
    pertama kali login (provisioning), bukan pada setiap request.
    Peran bawaan punya prioritas; peran kustom cocok bila ada realm role bernama sama.
    """
    matched = next((r for r in KNOWN_ROLES if r in user_info.roles), None)
    if matched is None and user_info.roles:
        custom = await session.execute(
            select(Role.name).where(Role.name.in_(user_info.roles)).order_by(Role.id).limit(1)
        )
        matched = custom.scalar_one_or_none()
    res = await session.execute(select(Role).where(Role.name == (matched or "Karyawan")))
    return res.scalar_one_or_none()


async def sync_user_to_db(session: AsyncSession, user_info: UserInfo) -> User:
    """
    Sinkronisasi pengguna dari klaim JWT ke tabel users.

    Sumber kebenaran peran adalah database (halaman Admin -> Peran & Izin):
    - Pengguna baru: peran awal diambil dari realm role Keycloak.
    - Pengguna lama: profil (nama, email) diperbarui dari token, tetapi peran TIDAK ditimpa,
      sehingga perubahan peran oleh Admin tetap berlaku.
    """
    user_stmt = (
        select(User)
        .options(selectinload(User.role))
        .where((User.keycloak_sub == user_info.subject) | (User.username == user_info.username))
    )
    user = (await session.execute(user_stmt)).scalar_one_or_none()
    now_utc = datetime.now(timezone.utc)

    if user is None:
        role = await _role_from_keycloak(session, user_info)
        user = User(
            keycloak_sub=user_info.subject,
            username=user_info.username,
            full_name=user_info.full_name,
            email=user_info.email,
            role_id=role.id if role else None,
            is_active=True,
            last_login_at=now_utc,
        )
        session.add(user)
    else:
        user.keycloak_sub = user_info.subject
        user.username = user_info.username
        user.full_name = user_info.full_name
        user.email = user_info.email
        user.last_login_at = now_utc
        role = user.role
        if role is None:
            # Peran pernah dihapus / belum ada: isi dari Keycloak sekali
            role = await _role_from_keycloak(session, user_info)
            user.role_id = role.id if role else None

    await session.commit()
    await session.refresh(user)

    user_info.db_user = user
    user_info.db_id = str(user.id)
    user_info.role_name = role.name if role else "Karyawan"
    user_info.allowed_classifications = role.allowed_classifications if role else ["Public"]
    user_info.permissions = {p: bool(getattr(role, p, False)) for p in PERMISSIONS}

    return user


async def get_user_allowed_classifications(
    session: AsyncSession, role_name: str
) -> List[str]:
    """
    Mengambil daftar allowed_classifications milik user dari tabel roles di basis data.
    """
    stmt = select(Role.allowed_classifications).where(Role.name == role_name)
    res = await session.execute(stmt)
    classifications = res.scalar_one_or_none()
    if classifications is not None:
        return classifications

    rbac_defaults = {
        "Karyawan": ["Public"],
        "HR": ["Public", "HR"],
        "Finance": ["Public", "Finance"],
        "Manajemen": ["Public", "HR", "Finance", "Legal", "Confidential"],
        "Legal": ["Public", "Legal"],
        "Admin": ["Public"],
        "Auditor": [],
    }
    return rbac_defaults.get(role_name, ["Public"])


async def current_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
) -> UserInfo:
    """
    Dependency untuk mendapatkan dan mensinkronkan user dari JWT token ke basis data.
    """
    if creds is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token tidak ada. Gunakan header: Authorization: Bearer <token>",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload = decode_token(creds.credentials)
    user = UserInfo(payload)
    db_user = await sync_user_to_db(session, user)
    ensure_session_active(db_user, payload)
    return user


def ensure_session_active(db_user: User, payload: dict) -> None:
    """
    Tolak token milik pengguna nonaktif atau token yang diterbitkan sebelum sesi
    diakhiri administrator / peringatan keamanan (FR-AUTH-005).
    """
    if not db_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Akun dinonaktifkan. Hubungi administrator.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    revoked_at = db_user.sessions_revoked_at
    iat = payload.get("iat")
    if revoked_at is not None and iat is not None:
        if revoked_at.tzinfo is None:
            revoked_at = revoked_at.replace(tzinfo=timezone.utc)
        if datetime.fromtimestamp(iat, tz=timezone.utc) <= revoked_at:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sesi telah diakhiri. Silakan login kembali.",
                headers={"WWW-Authenticate": "Bearer"},
            )


async def optional_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
    session: AsyncSession = Depends(get_session),
) -> Optional[UserInfo]:
    """
    Dependency untuk mendapatkan user dari JWT token (optional).
    """
    if creds is None:
        return None

    try:
        payload = decode_token(creds.credentials)
        user = UserInfo(payload)
        await sync_user_to_db(session, user)
        return user
    except Exception:
        return None


def require_roles(*allowed_roles: str):
    """
    Helper dependency untuk memvalidasi user memiliki salah satu peran yang diizinkan.
    """
    async def role_checker(user: UserInfo = Depends(current_user)) -> UserInfo:
        # Hanya peran di database yang dihitung: realm role di token bisa usang setelah
        # Admin mengubah peran pengguna, dan tidak boleh memberi akses tambahan.
        if user.role_name not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Akses ditolak. Endpoint ini memerlukan salah satu peran: {list(allowed_roles)}",
            )
        return user

    return role_checker


def require_permission(*permissions: str):
    """
    Dependency: lolos bila peran pengguna (di database) memiliki SALAH SATU izin ini,
    sesuai kotak centang di halaman Peran & Izin. Nama peran tidak berpengaruh.
    """
    unknown = set(permissions) - set(PERMISSIONS)
    if unknown:
        raise ValueError(f"Izin tidak dikenal: {unknown}")

    labels = {
        "can_manage_docs": "Kelola dokumen",
        "can_manage_rbac": "Kelola RBAC",
        "can_view_audit": "Lihat log audit",
    }

    async def permission_checker(user: UserInfo = Depends(current_user)) -> UserInfo:
        if not any(user.permissions.get(p) for p in permissions):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Akses ditolak. Peran {user.role_name} memerlukan izin: "
                    + " atau ".join(labels[p] for p in permissions)
                ),
            )
        return user

    return permission_checker


def require_role(role: str):
    """Kompatibilitas mundur untuk pengecekan peran tunggal"""
    return require_roles(role)
