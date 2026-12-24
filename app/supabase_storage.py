"""Lightweight Supabase Storage REST client (no extra SDK required; uses httpx)."""

from __future__ import annotations

import os
from urllib.parse import quote

import httpx


def _base_url() -> str:
    return os.getenv("SUPABASE_URL", "").strip().rstrip("/")


def _service_key() -> str:
    return os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()


def is_configured() -> bool:
    return bool(_base_url() and _service_key())


def _headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    key = _service_key()
    headers = {
        "Authorization": f"Bearer {key}",
        "apikey": key,
    }
    if extra:
        headers.update(extra)
    return headers


def _object_url(bucket: str, object_key: str, *, authenticated: bool = False) -> str:
    prefix = "authenticated/" if authenticated else ""
    safe_bucket = quote(bucket.strip("/"), safe="")
    safe_key = quote(object_key.lstrip("/"), safe="/")
    return f"{_base_url()}/storage/v1/object/{prefix}{safe_bucket}/{safe_key}"


def upload_object(bucket: str, object_key: str, content: bytes, content_type: str = "image/jpeg") -> None:
    if not is_configured():
        raise RuntimeError("Supabase Storage 尚未設定")
    resp = httpx.post(
        _object_url(bucket, object_key),
        headers=_headers({"Content-Type": content_type, "x-upsert": "true"}),
        content=content,
        timeout=20.0,
    )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"Supabase Storage 上傳失敗（HTTP {resp.status_code}）")


def download_object(bucket: str, object_key: str) -> bytes | None:
    if not is_configured():
        raise RuntimeError("Supabase Storage 尚未設定")
    resp = httpx.get(
        _object_url(bucket, object_key, authenticated=True),
        headers=_headers(),
        timeout=20.0,
    )
    if resp.status_code == 404:
        return None
    if resp.status_code == 400:
        # Supabase Storage reports a missing object as HTTP 400 with
        # {"statusCode": "404", "error": "not_found", ...} in the body.
        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if str(payload.get("statusCode")) == "404" or payload.get("error") == "not_found":
            return None
    if resp.status_code != 200:
        raise RuntimeError(f"Supabase Storage 讀取失敗（HTTP {resp.status_code}）")
    return resp.content


def delete_object(bucket: str, object_key: str) -> None:
    if not is_configured():
        return
    try:
        httpx.delete(
            _object_url(bucket, object_key),
            headers=_headers(),
            timeout=10.0,
        )
    except httpx.HTTPError:
        pass
