"""湯圓同行供貨與調貨獨立網站（FastAPI + SQLite + 圖片上傳）。"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import uuid
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urljoin, urlsplit

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from PIL import Image

from app import supabase_storage

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

basic_security = HTTPBasic(auto_error=False)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db_path() -> Path:
    p = Path(os.getenv("PEERS_DB_PATH", "data/peers.db"))
    if not p.parent.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
    return p


def get_upload_dir() -> Path:
    p = Path(os.getenv("PEERS_UPLOAD_DIR", "data/uploads"))
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_database_url() -> str:
    url = os.getenv("DATABASE_URL", "").strip()
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    return url


def is_postgres() -> bool:
    return get_database_url().startswith("postgresql://")


class _PgCompatConn:
    def __init__(self, raw_conn: Any) -> None:
        self._conn = raw_conn

    def execute(self, sql: str, params: Any = ()) -> Any:
        pg_sql = sql.replace("?", "%s")
        return self._conn.execute(pg_sql, tuple(params) if params else None)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


@contextmanager
def db_connect() -> Iterator[Any]:
    if is_postgres():
        import psycopg
        from psycopg.rows import dict_row

        raw = psycopg.connect(
            get_database_url(), row_factory=dict_row, connect_timeout=15, prepare_threshold=None
        )
        conn = _PgCompatConn(raw)
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return
    conn = sqlite3.connect(get_db_path(), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db_connect() as conn:
        if is_postgres():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS peer_listings (
                    id TEXT PRIMARY KEY,
                    peer_name TEXT NOT NULL CHECK (BTRIM(peer_name) <> ''),
                    line_id TEXT NOT NULL CHECK (BTRIM(line_id) <> ''),
                    phone TEXT NOT NULL CHECK (BTRIM(phone) <> ''),
                    item_name TEXT NOT NULL CHECK (BTRIM(item_name) <> ''),
                    wanted_id BIGINT,
                    wanted_equipment_name TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '其他生財器具',
                    region TEXT NOT NULL DEFAULT '雙北／宜蘭',
                    brand TEXT NOT NULL DEFAULT '待確認',
                    model TEXT NOT NULL DEFAULT '待確認',
                    voltage TEXT NOT NULL DEFAULT '待確認',
                    asking_price INTEGER NOT NULL CHECK (asking_price >= 0),
                    notes TEXT NOT NULL DEFAULT '',
                    image_urls_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'available',
                    manage_code TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("ALTER TABLE peer_listings ADD COLUMN IF NOT EXISTS wanted_id BIGINT")
            conn.execute("ALTER TABLE peer_listings ADD COLUMN IF NOT EXISTS wanted_equipment_name TEXT NOT NULL DEFAULT ''")
            return
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS peer_listings (
                id TEXT PRIMARY KEY,
                peer_name TEXT NOT NULL,
                line_id TEXT NOT NULL,
                phone TEXT NOT NULL,
                item_name TEXT NOT NULL,
                wanted_id INTEGER,
                wanted_equipment_name TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL,
                region TEXT NOT NULL DEFAULT '雙北／宜蘭',
                brand TEXT NOT NULL DEFAULT '待確認',
                model TEXT NOT NULL DEFAULT '待確認',
                voltage TEXT NOT NULL DEFAULT '待確認',
                asking_price INTEGER NOT NULL,
                notes TEXT DEFAULT '',
                image_urls_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'available',
                manage_code TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(peer_listings)")}
        if "wanted_id" not in cols:
            conn.execute("ALTER TABLE peer_listings ADD COLUMN wanted_id INTEGER")
        if "wanted_equipment_name" not in cols:
            conn.execute("ALTER TABLE peer_listings ADD COLUMN wanted_equipment_name TEXT NOT NULL DEFAULT ''")


def verify_admin_or_token(
    credentials: HTTPBasicCredentials | None = Depends(basic_security),
    x_radar_token: str | None = Header(default=None),
) -> None:
    expected_token = os.getenv("RADAR_WEBHOOK_TOKEN", "").strip()
    if expected_token and x_radar_token and secrets.compare_digest(x_radar_token, expected_token):
        return

    expected_pass = os.getenv("PORTAL_ADMIN_PASS", "").strip() or os.getenv("PEER_ADMIN_PASS", "").strip()
    if not expected_pass:
        if expected_token:
            raise HTTPException(401, "需要管理者驗證")
        if os.getenv("RENDER") == "true":
            raise HTTPException(503, "尚未設定後台驗證")
        return
    expected_user = os.getenv("PORTAL_ADMIN_USER", "admin").strip()
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="需要管理者驗證",
            headers={"WWW-Authenticate": "Basic"},
        )
    ok_user = secrets.compare_digest(credentials.username.encode("utf-8"), expected_user.encode("utf-8"))
    ok_pass = secrets.compare_digest(credentials.password.encode("utf-8"), expected_pass.encode("utf-8"))
    if not (ok_user and ok_pass):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="帳號或密碼錯誤",
            headers={"WWW-Authenticate": "Basic"},
        )


def notify_telegram_new_peer_listing(item: dict[str, Any]) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    text = (
        f"🤝【同行新上架貨源】\n"
        f"品名：{item['item_name']}\n"
        f"分類：{item['category']}｜地區：{item['region']}\n"
        f"預售價：NT$ {item['asking_price']:,}\n"
        f"同行：{item['peer_name']}\n"
        f"LINE：{item['line_id']}｜電話：{item['phone']}"
    )
    if item.get("wanted_id") is not None:
        text += f"\n對應需求：#{item['wanted_id']} {item['wanted_equipment_name']}"
    try:
        httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=6.0,
        )
    except Exception:
        pass


app = FastAPI(title="湯圓二手設備｜同行供貨與調貨平台", version="1.0.0")


@app.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "service": "tangyuan-peers"}


@app.get("/", response_class=HTMLResponse)
def peer_upload_page() -> str:
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/manage", response_class=HTMLResponse)
def peer_manage_page() -> str:
    return (STATIC_DIR / "manage.html").read_text(encoding="utf-8")


@app.get("/admin", response_class=HTMLResponse)
def peer_admin_page(
    credentials: HTTPBasicCredentials | None = Depends(basic_security),
    x_radar_token: str | None = Header(default=None),
) -> HTMLResponse:
    expected_token = os.getenv("RADAR_WEBHOOK_TOKEN", "").strip()
    if expected_token and x_radar_token and secrets.compare_digest(x_radar_token, expected_token):
        return HTMLResponse((STATIC_DIR / "admin.html").read_text(encoding="utf-8"))

    expected_pass = os.getenv("PORTAL_ADMIN_PASS", "").strip() or os.getenv("PEER_ADMIN_PASS", "").strip()
    if not expected_pass:
        if expected_token or os.getenv("RENDER") == "true":
            html = """<!doctype html>
<html lang="zh-Hant"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>後台尚未完成驗證設定｜湯圓二手設備</title>
<style>body{font-family:-apple-system,BlinkMacSystemFont,"Noto Sans TC",sans-serif;background:#f8fafc;color:#0f172a;padding:32px;line-height:1.6}
.card{max-width:560px;margin:40px auto;background:#fff;border:1px solid #e2e8f0;border-radius:12px;padding:24px}
code{background:#f1f5f9;padding:2px 6px;border-radius:4px}</style></head>
<body><div class="card"><h2>管理者後台尚未完成驗證設定</h2>
<p>請至 Render 後台的 <strong>Environment</strong> 設定 <code>PORTAL_ADMIN_PASS</code>（或 <code>PEER_ADMIN_PASS</code>），並確認 <code>DATABASE_URL</code> 已連上 Supabase。</p>
<p>設定完成並重新部署後，重新整理此頁面即可看到登入視窗。</p>
<p><a href="/">← 回同行上傳首頁</a></p></div></body></html>"""
            return HTMLResponse(content=html, status_code=503)
        return HTMLResponse((STATIC_DIR / "admin.html").read_text(encoding="utf-8"))

    verify_admin_or_token(credentials=credentials, x_radar_token=x_radar_token)
    return HTMLResponse((STATIC_DIR / "admin.html").read_text(encoding="utf-8"))


def get_peer_bucket() -> str:
    return os.getenv("SUPABASE_PEER_BUCKET", "peer-uploads").strip() or "peer-uploads"


@app.get("/uploads/{filename}")
def serve_uploaded_image(filename: str):
    safe_name = Path(filename).name
    headers = {"X-Content-Type-Options": "nosniff"}
    target = get_upload_dir() / safe_name
    if target.is_file():
        return FileResponse(target, headers=headers)
    if supabase_storage.is_configured():
        data = supabase_storage.download_object(get_peer_bucket(), safe_name)
        if data is not None:
            ext = Path(safe_name).suffix.lower()
            media = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "application/octet-stream")
            return Response(data, media_type=media, headers=headers)
    raise HTTPException(status_code=404, detail="找不到圖片")


def read_listing_photo(upload: UploadFile) -> tuple[bytes, str]:
    limit = 10 * 1024 * 1024
    content = upload.file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(413, "每張相片不可超過 10 MB")
    formats = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "GIF": ".gif"}
    try:
        with Image.open(BytesIO(content), formats=list(formats)) as image:
            if image.width * image.height > 25_000_000:
                raise HTTPException(422, "每張相片請縮小至 2500 萬像素以內")
            image.load()
            return content, formats[image.format]
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise HTTPException(422, "無法讀取設備相片，請選擇 JPG、PNG、WebP 或 GIF") from exc


async def submitted_wanted_id(
    request: Request,
    wanted_id: str | None = Form(None, pattern=r"^[1-9][0-9]{0,15}$"),
) -> int | None:
    # FastAPI normalizes empty form strings to None. Only an omitted ID means general supply.
    values = (await request.form()).getlist("wanted_id")
    if not values:
        return None
    if len(values) != 1 or not wanted_id or int(wanted_id) > 2**53 - 1:
        raise HTTPException(422, "請指定一筆有效的買家需求")
    return int(wanted_id)


@app.post("/api/peers/listings")
def create_peer_listing(
    peer_name: str = Form(...),
    line_id: str = Form(...),
    phone: str = Form(...),
    item_name: str = Form(...),
    category: str = Form("其他生財器具"),
    region: str = Form("雙北／宜蘭"),
    brand: str = Form("待確認"),
    model: str = Form("待確認"),
    voltage: str = Form("待確認"),
    asking_price: int = Form(..., ge=0, le=2**63 - 1),
    wanted_id: int | None = Depends(submitted_wanted_id),
    notes: str = Form(""),
    invite_code: str = Form(""),
    images: list[UploadFile] = File(default=[]),
) -> dict[str, Any]:
    init_db()
    required_invite = os.getenv("PEER_INVITE_CODE", "").strip()
    if required_invite and invite_code.strip() != required_invite:
        raise HTTPException(status_code=403, detail="同行邀請碼不正確")

    if not all(value.strip() for value in (peer_name, line_id, phone, item_name)):
        raise HTTPException(422, "請填寫同行稱呼、LINE、電話及設備名稱")
    if len(images) > 6:
        raise HTTPException(422, "最多上傳 6 張相片")
    # Only the ID comes from the form. Resolve the current demand before writing any files.
    wanted_name = ""
    if wanted_id is not None:
        current = fetch_radar_wanted_requests()["items"]
        demand = next((w for w in current if w["id"] == wanted_id), None)
        if demand is None:
            raise HTTPException(409, "此需求已結束或不存在，請重新選擇需求")
        wanted_name = demand["equipment_name"]

    listing_id = f"PEER-{uuid.uuid4().hex[:8].upper()}"
    manage_code = secrets.token_hex(3).upper()
    now = utc_now_iso()
    image_urls: list[str] = []
    with ExitStack() as cleanup:
        for img in images:
            if not img.filename:
                continue
            content, ext = read_listing_photo(img)
            fname = f"{uuid.uuid4().hex}{ext}"
            if supabase_storage.is_configured():
                bucket = get_peer_bucket()
                ctype = {".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "image/jpeg")
                cleanup.callback(supabase_storage.delete_object, bucket, fname)
                supabase_storage.upload_object(bucket, fname, content, content_type=ctype)
                image_urls.append(f"/uploads/{fname}")
            else:
                path = get_upload_dir() / fname
                cleanup.callback(path.unlink, missing_ok=True)
                path.write_bytes(content)
                image_urls.append(f"/uploads/{path.name}")

        with db_connect() as conn:
            conn.execute(
                """
                INSERT INTO peer_listings (
                    id, peer_name, line_id, phone, item_name, category, region,
                    brand, model, voltage, asking_price, notes, image_urls_json,
                    status, manage_code, created_at, updated_at, wanted_id, wanted_equipment_name
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'available', ?, ?, ?, ?, ?)
                """,
                (
                    listing_id, peer_name.strip(), line_id.strip(), phone.strip(), item_name.strip(),
                    category.strip() or "其他生財器具", region.strip() or "雙北／宜蘭",
                    brand.strip() or "待確認", model.strip() or "待確認", voltage.strip() or "待確認",
                    asking_price, notes.strip(), json.dumps(image_urls, ensure_ascii=False),
                    manage_code, now, now, wanted_id, wanted_name,
                ),
            )
        cleanup.pop_all()

    record = {
        "id": listing_id,
        "wanted_id": wanted_id,
        "wanted_equipment_name": wanted_name,
        "peer_name": peer_name.strip(),
        "line_id": line_id.strip(),
        "phone": phone.strip(),
        "item_name": item_name.strip(),
        "category": category.strip() or "其他生財器具",
        "region": region.strip() or "雙北／宜蘭",
        "asking_price": asking_price,
        "image_urls": image_urls,
        "manage_code": manage_code,
        "status": "available",
    }
    notify_telegram_new_peer_listing(record)
    return {"saved": True, **record}


@app.get("/api/peers/listings", dependencies=[Depends(verify_admin_or_token)])
def list_peer_listings(category: str = "", status_filter: str = "") -> list[dict[str, Any]]:
    init_db()
    sql = "SELECT * FROM peer_listings WHERE 1=1"
    params: list[Any] = []
    if category:
        sql += " AND category = ?"
        params.append(category)
    if status_filter:
        sql += " AND status = ?"
        params.append(status_filter)
    sql += " ORDER BY created_at DESC"

    with db_connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            images = json.loads(d.pop("image_urls_json", "[]") or "[]")
        except ValueError:
            images = []
        d["image_urls"] = images if isinstance(images, list) else []
        out.append(d)
    return out


@app.post("/api/peers/listings/{listing_id}/status")
def update_peer_listing_status(
    listing_id: str,
    new_status: str = Form(...),
    manage_code: str = Form(""),
    credentials: HTTPBasicCredentials | None = Depends(basic_security),
    x_radar_token: str | None = Header(default=None),
) -> dict[str, Any]:
    init_db()
    if new_status not in {"available", "reserved", "sold"}:
        raise HTTPException(status_code=422, detail="無效的狀態")

    with db_connect() as conn:
        row = conn.execute("SELECT manage_code FROM peer_listings WHERE id = ?", (listing_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="找不到此供貨編號")

        # 允許同行憑 manage_code 修改，或管理者驗證修改
        is_peer_owner = bool(manage_code and secrets.compare_digest(manage_code.strip().upper(), row["manage_code"]))
        if not is_peer_owner:
            verify_admin_or_token(credentials=credentials, x_radar_token=x_radar_token)

        conn.execute(
            "UPDATE peer_listings SET status = ?, updated_at = ? WHERE id = ?",
            (new_status, utc_now_iso(), listing_id),
        )
    return {"saved": True, "id": listing_id, "status": new_status}


@app.delete("/api/peers/listings/{listing_id}", dependencies=[Depends(verify_admin_or_token)])
def delete_peer_listing(listing_id: str) -> dict[str, Any]:
    init_db()
    with db_connect() as conn:
        cur = conn.execute("DELETE FROM peer_listings WHERE id = ?", (listing_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="找不到此供貨編號")
    return {"deleted": True, "id": listing_id}


def wanted_photo_url(base: str, value: str) -> str:
    if not value or value.startswith("//") or "\\" in value:
        return ""
    try:
        url = urljoin(base + "/", value)
        parts = urlsplit(url)
        if parts.scheme in {"http", "https"} and parts.hostname and not parts.username and not parts.password:
            return url
    except ValueError:
        pass
    return ""


@app.get("/api/peers/wanted")
def fetch_radar_wanted_requests() -> dict[str, Any]:
    """Use only Radar's active public feed, including when validating an offer."""
    radar_url = os.getenv("RADAR_PORTAL_URL", "https://tangyuan-radar.onrender.com").strip().rstrip("/")
    try:
        response = None
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                response = httpx.get(f"{radar_url}/api/v6/public-wanted", timeout=25.0)
                if response.status_code >= 500 and attempt == 0:
                    continue
                break
            except httpx.TimeoutException as exc:
                last_exc = exc
                if attempt == 0:
                    continue
                raise
        if response is None:
            raise last_exc or ValueError("unavailable")
        if response.status_code != 200:
            raise ValueError("unavailable")
        data = response.json()
        if not isinstance(data, dict) or data.get("error") or not isinstance(data.get("items"), list):
            raise ValueError("invalid feed")
        items = []
        seen = set()
        for row in data["items"]:
            if not isinstance(row, dict):
                raise ValueError("invalid demand")
            if row.get("status", "active") != "active":
                continue
            key = row.get("id")
            if type(key) is not int or not 0 < key <= 2**53 - 1 or key in seen:
                raise ValueError("invalid demand ID")
            seen.add(key)
            # Explicit whitelist also protects against an upstream response containing private fields.
            public = {k: row.get(k) for k in ("id", "category", "max_budget", "region", "notes", "created_at")}
            name = str(row.get("equipment_name") or "").strip() or str(row.get("category") or "").strip()
            public["equipment_name"] = name or "設備名稱待確認"
            public["photo_url"] = wanted_photo_url(radar_url, str(row.get("photo_url") or "").strip())
            items.append(public)
        return {"items": items}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        raise HTTPException(503, "暫時無法確認買家需求，請稍後重試") from exc
