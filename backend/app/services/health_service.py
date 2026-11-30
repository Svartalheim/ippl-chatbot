"""
Pemeriksaan kesehatan layanan untuk Dasbor Kesehatan Sistem.

Setiap pemeriksaan benar-benar menghubungi layanannya (dengan batas waktu pendek) dan
mengembalikan {"name", "status", "detail", ...}. Tidak ada nilai yang diisi bila
pemeriksaan gagal: statusnya menjadi "Gangguan" beserta alasannya.
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import urlparse

import httpx

from ..config import settings
from .security_service import _keycloak_admin_token

logger = logging.getLogger(__name__)

HEALTHY = "Sehat"
BUSY = "Sibuk"
DOWN = "Gangguan"

PROBE_TIMEOUT = 3.0

# Waktu proses backend dimulai (untuk uptime FastAPI)
PROCESS_STARTED_AT = datetime.now(timezone.utc)


def _short_error(e: Exception) -> str:
    if isinstance(e, httpx.TimeoutException):
        return "tidak merespons (timeout)"
    if isinstance(e, httpx.ConnectError):
        return "tidak dapat dihubungi"
    return f"{type(e).__name__}: {str(e)[:80]}"


def format_duration(seconds: float) -> str:
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} hari {hours} jam"
    if hours:
        return f"{hours} jam {minutes} mnt"
    return f"{minutes} mnt"


def fastapi_status() -> Dict[str, Any]:
    uptime = (datetime.now(timezone.utc) - PROCESS_STARTED_AT).total_seconds()
    return {
        "name": "FastAPI (backend)",
        "status": HEALTHY,  # endpoint ini sedang menjawab, jadi backend berjalan
        "detail": f"Berjalan {format_duration(uptime)}",
        "uptime_seconds": int(uptime),
    }


def ollama_has_model(installed: Iterable[str], model: str) -> bool:
    """Cocokkan nama model Ollama, termasuk tag implisit ':latest'."""
    names = set(installed)
    if model in names:
        return True
    if ":" not in model:
        return f"{model}:latest" in names
    return False


async def _probe_model(client: httpx.AsyncClient, provider: str, model: str) -> Dict[str, Any]:
    """Periksa bahwa penyedia model dapat dihubungi dan modelnya tersedia."""
    t0 = time.perf_counter()
    try:
        if provider == "custom":
            r = await client.get(
                f"{settings.custom_base_url.rstrip('/')}/models",
                headers={"Authorization": f"Bearer {settings.custom_api_key}"},
            )
            if r.status_code != 200:
                return {"status": DOWN, "detail": f"HTTP {r.status_code} dari {_host(settings.custom_base_url)}"}
            # Router seperti 9router tidak selalu mencantumkan semua alias model di /models,
            # jadi endpoint yang dapat dihubungi dianggap sehat.
            ms = int((time.perf_counter() - t0) * 1000)
            return {"status": HEALTHY, "detail": f"{_host(settings.custom_base_url)} · {ms} ms"}

        r = await client.get(f"{settings.ollama_url}/api/tags")
        if r.status_code != 200:
            return {"status": DOWN, "detail": f"Ollama HTTP {r.status_code}"}
        installed = [m.get("name", "") for m in r.json().get("models", [])]
        if not ollama_has_model(installed, model):
            return {"status": DOWN, "detail": f"model {model} belum diunduh"}
        ms = int((time.perf_counter() - t0) * 1000)
        return {"status": HEALTHY, "detail": f"Ollama lokal · {ms} ms"}
    except Exception as e:
        return {"status": DOWN, "detail": _short_error(e)}


def _host(url: str) -> str:
    parsed = urlparse(url)
    return parsed.netloc or url


async def check_llm(client: httpx.AsyncClient) -> Dict[str, Any]:
    provider = settings.llm_provider
    model = settings.custom_model if provider == "custom" else settings.ollama_model
    result = await _probe_model(client, provider, model)
    return {"name": f"LLM · {model}", "model": model, "provider": provider, **result}


async def check_embedding(client: httpx.AsyncClient) -> Dict[str, Any]:
    provider = settings.embedding_provider
    model = settings.custom_embed_model if provider == "custom" else settings.ollama_embed_model
    result = await _probe_model(client, provider, model)
    return {"name": f"Embedding · {model}", "model": model, "provider": provider, **result}


async def check_keycloak(client: httpx.AsyncClient) -> Dict[str, Any]:
    base = settings.keycloak_internal_url
    realm = settings.keycloak_realm
    out: Dict[str, Any] = {"name": "Keycloak (IdP)", "realm": realm, "active_sessions": None}
    try:
        r = await client.get(f"{base}/realms/{realm}/.well-known/openid-configuration")
    except Exception as e:
        return {**out, "status": DOWN, "detail": _short_error(e)}
    if r.status_code != 200:
        return {**out, "status": DOWN, "detail": f"realm '{realm}' HTTP {r.status_code}"}

    # Jumlah sesi login aktif untuk client aplikasi (butuh kredensial admin Keycloak)
    try:
        token = await _keycloak_admin_token(client)
        headers = {"Authorization": f"Bearer {token}"}
        clients = await client.get(
            f"{base}/admin/realms/{realm}/clients",
            params={"clientId": settings.keycloak_client_id},
            headers=headers,
        )
        clients.raise_for_status()
        client_uuid = clients.json()[0]["id"]
        count = await client.get(
            f"{base}/admin/realms/{realm}/clients/{client_uuid}/session-count", headers=headers
        )
        count.raise_for_status()
        out["active_sessions"] = int(count.json()["count"])
        detail = f"realm {realm} · {out['active_sessions']} sesi login aktif"
    except Exception as e:
        logger.info("Jumlah sesi Keycloak tidak tersedia: %s", e)
        detail = f"realm {realm} · jumlah sesi tidak tersedia"
    return {**out, "status": HEALTHY, "detail": detail}


async def check_external_services() -> Dict[str, Dict[str, Any]]:
    """Jalankan pemeriksaan LLM, embedding, dan Keycloak secara paralel."""
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as client:
        llm, embedding, keycloak = await asyncio.gather(
            check_llm(client), check_embedding(client), check_keycloak(client)
        )
    return {"llm": llm, "embedding": embedding, "keycloak": keycloak}


def build_hourly_slots(
    rows: Iterable[Any], now: datetime, tz: timezone, hours: int = 24
) -> List[Dict[str, Any]]:
    """
    Susun slot per jam untuk grafik dari hasil query (bucket_utc, p95_ms, count).
    Jam tanpa kueri bernilai latency_seconds=None dan queries_count=0.
    """
    by_bucket = {}
    for bucket, p95_ms, count in rows:
        key = bucket.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        by_bucket[key] = (p95_ms, count)

    current_hour = now.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    first = current_hour - timedelta(hours=hours - 1)
    slots = []
    for i in range(hours):
        slot = first + timedelta(hours=i)
        p95_ms, count = by_bucket.get(slot, (None, 0))
        slots.append({
            "hour": slot.astimezone(tz).strftime("%H:00"),
            "latency_seconds": round(float(p95_ms) / 1000.0, 1) if p95_ms is not None else None,
            "queries_count": int(count),
        })
    return slots


def p95_seconds(p95_ms: Optional[float]) -> Optional[float]:
    return round(float(p95_ms) / 1000.0, 1) if p95_ms is not None else None
