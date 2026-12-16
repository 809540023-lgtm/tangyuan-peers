"""湯圓同行供貨與調貨獨立網站（FastAPI + SQLite + 圖片上傳）。"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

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


@contextmanager
def db_connect() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(get_db_path(), timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db_connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS peer_listings (
                id TEXT PRIMARY KEY,
                peer_name TEXT NOT NULL,
                line_id TEXT NOT NULL,
                phone TEXT NOT NULL,
                item_name TEXT NOT NULL,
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


def verify_admin_or_token(
    credentials: HTTPBasicCredentials | None = Depends(basic_security),
    x_radar_token: str | None = Header(default=None),
) -> None:
    expected_token = os.getenv("RADAR_WEBHOOK_TOKEN", "").strip()
    if expected_token and x_radar_token and secrets.compare_digest(x_radar_token, expected_token):
        return

    expected_pass = os.getenv("PORTAL_ADMIN_PASS", "").strip()
    if not expected_pass:
        # 若尚未設密碼且無 token 要求，允許管理檢視；若設了密碼則嚴格驗證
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


@app.get("/admin", response_class=HTMLResponse, dependencies=[Depends(verify_admin_or_token)])
def peer_admin_page() -> str:
    return (STATIC_DIR / "admin.html").read_text(encoding="utf-8")


@app.get("/uploads/{filename}")
def serve_uploaded_image(filename: str):
    safe_name = Path(filename).name
    target = get_upload_dir() / safe_name
    if not target.is_file():
        raise HTTPException(status_code=404, detail="找不到圖片")
    return FileResponse(target)


@app.post("/api/peers/listings")
async def create_peer_listing(
    peer_name: str = Form(...),
    line_id: str = Form(...),
    phone: str = Form(...),
    item_name: str = Form(...),
    category: str = Form("其他生財器具"),
    region: str = Form("雙北／宜蘭"),
    brand: str = Form("待確認"),
    model: str = Form("待確認"),
    voltage: str = Form("待確認"),
    asking_price: int = Form(..., ge=0),
    notes: str = Form(""),
    invite_code: str = Form(""),
    images: list[UploadFile] = File(default=[]),
) -> dict[str, Any]:
    init_db()
    required_invite = os.getenv("PEER_INVITE_CODE", "").strip()
    if required_invite and invite_code.strip() != required_invite:
        raise HTTPException(status_code=403, detail="同行邀請碼不正確")

    upload_dir = get_upload_dir()
    image_urls: list[str] = []
    for img in images[:6]:
        if not img.filename:
            continue
        ext = Path(img.filename).suffix.lower() or ".jpg"
        if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            ext = ".jpg"
        fname = f"{uuid.uuid4().hex[:16]}{ext}"
        content = await img.read()
        if content:
            (upload_dir / fname).write_bytes(content)
            image_urls.append(f"/uploads/{fname}")

    listing_id = f"PEER-{uuid.uuid4().hex[:8].upper()}"
    manage_code = secrets.token_hex(3).upper()
    now = utc_now_iso()

    with db_connect() as conn:
        conn.execute(
            """
            INSERT INTO peer_listings (
                id, peer_name, line_id, phone, item_name, category, region,
                brand, model, voltage, asking_price, notes, image_urls_json,
                status, manage_code, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'available', ?, ?, ?)
            """,
            (
                listing_id,
                peer_name.strip(),
                line_id.strip(),
                phone.strip(),
                item_name.strip(),
                category.strip() or "其他生財器具",
                region.strip() or "雙北／宜蘭",
                brand.strip() or "待確認",
                model.strip() or "待確認",
                voltage.strip() or "待確認",
                asking_price,
                notes.strip(),
                json.dumps(image_urls, ensure_ascii=False),
                manage_code,
                now,
                now,
            ),
        )

    record = {
        "id": listing_id,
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
        d["image_urls"] = json.loads(d.pop("image_urls_json", "[]") or "[]")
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


@app.get("/api/peers/wanted")
def fetch_radar_wanted_requests() -> dict[str, Any]:
    """從湯圓雷達讀取買家徵求需求（僅顯示設備品項、預算、地區與需求參考圖，絕不顯示買家個資）。"""
    radar_url = os.getenv("RADAR_PORTAL_URL", "https://tangyuan-radar.onrender.com").rstrip("/")
    try:
        r = httpx.get(f"{radar_url}/api/v6/public-wanted", timeout=8.0)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return {"items": []}
