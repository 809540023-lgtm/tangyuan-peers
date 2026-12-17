"""湯圓同行供貨與調貨獨立網站（FastAPI + SQLite + 圖片上傳）。"""

from __future__ import annotations

import json
import os
import re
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

_CREATE_PEER_LISTINGS_SQL = """
CREATE TABLE IF NOT EXISTS {table_name} (
    id TEXT PRIMARY KEY,
    peer_name TEXT NOT NULL,
    line_id TEXT NOT NULL,
    phone TEXT NOT NULL,
    item_name TEXT NOT NULL DEFAULT '未命名設備',
    category TEXT NOT NULL DEFAULT '未分類',
    region TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT '待確認',
    model TEXT NOT NULL DEFAULT '待確認',
    voltage TEXT NOT NULL DEFAULT '待確認',
    asking_price INTEGER,
    notes TEXT DEFAULT '',
    image_urls_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'available',
    manage_code TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

# 遷移時只將 asking_price 從 INTEGER NOT NULL 放寬為 INTEGER，其餘 16 欄定義與舊版完全一致
_MIGRATED_PEER_LISTINGS_SQL = """
CREATE TABLE {table_name} (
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
    asking_price INTEGER,
    notes TEXT DEFAULT '',
    image_urls_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'available',
    manage_code TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

# 已明確驗證的舊版 schema 逐欄規格（對應 PRAGMA table_xinfo 回傳：cid, name, type, notnull, dflt_value, pk, hidden）
_LEGACY_PEER_LISTINGS_XINFO: tuple[tuple[int, str, str, int, str | None, int, int], ...] = (
    (0, "id", "TEXT", 0, None, 1, 0),
    (1, "peer_name", "TEXT", 1, None, 0, 0),
    (2, "line_id", "TEXT", 1, None, 0, 0),
    (3, "phone", "TEXT", 1, None, 0, 0),
    (4, "item_name", "TEXT", 1, None, 0, 0),
    (5, "category", "TEXT", 1, None, 0, 0),
    (6, "region", "TEXT", 1, "'雙北／宜蘭'", 0, 0),
    (7, "brand", "TEXT", 1, "'待確認'", 0, 0),
    (8, "model", "TEXT", 1, "'待確認'", 0, 0),
    (9, "voltage", "TEXT", 1, "'待確認'", 0, 0),
    (10, "asking_price", "INTEGER", 1, None, 0, 0),
    (11, "notes", "TEXT", 0, "''", 0, 0),
    (12, "image_urls_json", "TEXT", 1, "'[]'", 0, 0),
    (13, "status", "TEXT", 1, "'available'", 0, 0),
    (14, "manage_code", "TEXT", 1, None, 0, 0),
    (15, "created_at", "TEXT", 1, None, 0, 0),
    (16, "updated_at", "TEXT", 1, None, 0, 0),
)

_PEER_LISTINGS_COLUMNS = tuple(row[1] for row in _LEGACY_PEER_LISTINGS_XINFO)

_LEGACY_DDL_SOURCE = """
CREATE TABLE peer_listings (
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

_MIGRATION_TEMP_TABLE = "peer_listings_new"

_SQL_TOKEN_RE = re.compile(r"'(?:''|[^'])*'|\s+|[,()]|[^\s,()']+")


def _normalize_create_table_sql(sql: str) -> str:
    """正規化 CREATE TABLE DDL 以進行嚴格白名單比對；保留單引號字串常值原樣（區分大小寫與空白）。"""
    tokens: list[str] = []
    for tok in _SQL_TOKEN_RE.findall(sql or ""):
        if tok.isspace():
            continue
        if tok.startswith("'") and tok.endswith("'"):
            tokens.append(tok)
        else:
            tokens.append(tok.upper())

    # 移除開頭選用的 IF NOT EXISTS（僅允許緊接在 CREATE TABLE 後）
    if len(tokens) >= 5 and tokens[:5] == ["CREATE", "TABLE", "IF", "NOT", "EXISTS"]:
        tokens = ["CREATE", "TABLE", *tokens[5:]]

    # 忽略最外層選用結尾分號
    if tokens and tokens[-1] == ";":
        tokens.pop()

    return " ".join(tokens)


_CANONICAL_LEGACY_DDL = _normalize_create_table_sql(_LEGACY_DDL_SOURCE)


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


def _needs_nullable_asking_price_migration(conn: sqlite3.Connection) -> bool:
    cols = {row[1]: row for row in conn.execute("PRAGMA table_xinfo(peer_listings)").fetchall()}
    asking_col = cols.get("asking_price")
    # PRAGMA table_xinfo row: (cid, name, type, notnull, dflt_value, pk, hidden)
    return asking_col is not None and asking_col[3] == 1


def _assert_safe_to_migrate_peer_listings(conn: sqlite3.Connection) -> None:
    """保守 fail-closed 檢查：僅接受已明確驗證的舊版 schema，任何差異立即停止遷移。"""
    # 1. 若替代表名稱已存在（不分大小寫），絕不刪除或覆寫，直接安全停止
    conflict = conn.execute(
        "SELECT type, name FROM sqlite_master WHERE name = ? COLLATE NOCASE",
        (_MIGRATION_TEMP_TABLE,),
    ).fetchone()
    if conflict is not None:
        raise RuntimeError(
            f"遷移已安全停止：偵測到既存同名物件 {_MIGRATION_TEMP_TABLE} ({conflict[0]})，避免覆寫或刪除既有資料"
        )

    # 2. 使用 PRAGMA table_xinfo 完整逐欄比對（含生成／隱藏欄位 hidden、型別、NOT NULL、DEFAULT、主鍵與順序）
    actual_xinfo = tuple(
        (row[0], row[1], row[2], row[3], row[4], row[5], row[6])
        for row in conn.execute("PRAGMA table_xinfo(peer_listings)").fetchall()
    )
    if actual_xinfo != _LEGACY_PEER_LISTINGS_XINFO:
        raise RuntimeError("遷移已安全停止：peer_listings 欄位結構（型別／NOT NULL／預設值／主鍵／隱藏或生成欄位／順序）與已驗證舊版不完全一致")

    # 3. 檢查本表的外鍵定義與其他資料表參照本表的外鍵
    outgoing_fks = conn.execute("PRAGMA foreign_key_list(peer_listings)").fetchall()
    if outgoing_fks:
        raise RuntimeError("遷移已安全停止：peer_listings 含有外鍵定義")

    other_tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name != 'peer_listings' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    ]
    for tbl in other_tables:
        safe_tbl = tbl.replace('"', '""')
        for fk in conn.execute(f'PRAGMA foreign_key_list("{safe_tbl}")').fetchall():
            if str(fk[2]).lower() == "peer_listings":
                raise RuntimeError(f"遷移已安全停止：資料表 {tbl} 透過外鍵參照 peer_listings")

    # 4. 嚴格正規化 DDL 白名單比對（涵蓋 COLLATE、ON CONFLICT、CHECK、UNIQUE、表級約束、WITHOUT ROWID、STRICT 等未知選項）
    ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='peer_listings'"
    ).fetchone()
    table_ddl = ddl_row[0] if ddl_row and ddl_row[0] else ""
    if _normalize_create_table_sql(table_ddl) != _CANONICAL_LEGACY_DDL:
        raise RuntimeError("遷移已安全停止：peer_listings 建表 DDL 與已驗證舊版不完全一致（可能含 COLLATE／ON CONFLICT／約束／未知表選項）")


def _migrate_peer_listings_table(conn: sqlite3.Connection, _copy_hook: Any = None) -> bool:
    """在 BEGIN IMMEDIATE 鎖定下嚴格驗證並遷移舊版表，僅放寬 asking_price 為可空，完整保留資料、定義、索引與觸發器。"""
    cols_sql = ", ".join(_PEER_LISTINGS_COLUMNS)
    create_temp_sql = _MIGRATED_PEER_LISTINGS_SQL.format(table_name=_MIGRATION_TEMP_TABLE)

    conn.execute("BEGIN IMMEDIATE")
    try:
        if not _needs_nullable_asking_price_migration(conn):
            conn.execute("COMMIT")
            return False

        _assert_safe_to_migrate_peer_listings(conn)

        # 在鎖定內讀取所有自訂索引與觸發器 DDL（sql IS NOT NULL 自動排除系統 autoindex）
        schema_objects = conn.execute(
            """
            SELECT type, name, sql
            FROM sqlite_master
            WHERE tbl_name = 'peer_listings'
              AND type IN ('index', 'trigger')
              AND sql IS NOT NULL
            """
        ).fetchall()

        conn.execute(create_temp_sql)
        conn.execute(
            f"""
            INSERT INTO {_MIGRATION_TEMP_TABLE} ({cols_sql})
            SELECT {cols_sql} FROM peer_listings
            """
        )
        if _copy_hook is not None:
            _copy_hook(conn)
        conn.execute("DROP TABLE peer_listings")
        conn.execute(f"ALTER TABLE {_MIGRATION_TEMP_TABLE} RENAME TO peer_listings")
        for _, _, ddl in schema_objects:
            conn.execute(ddl)
        conn.execute("COMMIT")
        return True
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def init_db() -> None:
    conn = sqlite3.connect(get_db_path(), timeout=15.0, isolation_level=None)
    try:
        conn.execute(_CREATE_PEER_LISTINGS_SQL.format(table_name="peer_listings"))
        _migrate_peer_listings_table(conn)
    finally:
        conn.close()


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
    price_text = f"NT$ {item['asking_price']:,}" if item.get("asking_price") is not None else "私訊報價"
    text = (
        f"🤝【同行新上架貨源】\n"
        f"品名：{item['item_name']}\n"
        f"分類：{item['category']}｜地區：{item['region']}\n"
        f"預售價：{price_text}\n"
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


app = FastAPI(title="湯圓二手設備｜同行供貨與調貨平台", version="1.1.0")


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
    region: str = Form(...),
    item_name: str = Form(""),
    category: str = Form(""),
    brand: str = Form("待確認"),
    model: str = Form("待確認"),
    voltage: str = Form("待確認"),
    asking_price: str = Form(""),
    notes: str = Form(""),
    invite_code: str = Form(""),
    images: list[UploadFile] = File(default=[]),
) -> dict[str, Any]:
    init_db()

    # 必填欄位非空白驗證
    clean_peer_name = peer_name.strip()
    clean_line_id = line_id.strip()
    clean_phone = phone.strip()
    clean_region = region.strip()
    missing: list[str] = []
    if not clean_peer_name:
        missing.append("姓名（店名／稱呼）")
    if not clean_phone:
        missing.append("電話")
    if not clean_line_id:
        missing.append("LINE 帳號")
    if not clean_region:
        missing.append("所在地區")
    if missing:
        raise HTTPException(status_code=422, detail=f"請填寫必填欄位：{'、'.join(missing)}")

    required_invite = os.getenv("PEER_INVITE_CODE", "").strip()
    if required_invite and invite_code.strip() != required_invite:
        raise HTTPException(status_code=403, detail="同行邀請碼不正確")

    # 選填價格解析：空白存為 None，若填寫則須為 >= 0 整數
    parsed_price: int | None = None
    clean_price = asking_price.strip()
    if clean_price:
        try:
            parsed_price = int(clean_price)
        except ValueError:
            raise HTTPException(status_code=422, detail="預售價格請輸入整數數字")
        if parsed_price < 0:
            raise HTTPException(status_code=422, detail="預售價格不可小於 0")

    # 驗證並儲存產品圖片（至少 1 張，最多 6 張）
    valid_uploads: list[tuple[str, bytes]] = []
    for img in images[:6]:
        if not img.filename:
            continue
        content = await img.read()
        if not content:
            continue
        ext = Path(img.filename).suffix.lower() or ".jpg"
        if ext not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            ext = ".jpg"
        fname = f"{uuid.uuid4().hex[:16]}{ext}"
        valid_uploads.append((fname, content))

    if not valid_uploads:
        raise HTTPException(status_code=422, detail="請至少上傳 1 張產品圖片")

    upload_dir = get_upload_dir()
    image_urls: list[str] = []
    for fname, content in valid_uploads:
        (upload_dir / fname).write_bytes(content)
        image_urls.append(f"/uploads/{fname}")

    clean_item_name = item_name.strip() or "未命名設備"
    clean_category = category.strip() or "未分類"
    clean_brand = brand.strip() or "待確認"
    clean_model = model.strip() or "待確認"
    clean_voltage = voltage.strip() or "待確認"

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
                clean_peer_name,
                clean_line_id,
                clean_phone,
                clean_item_name,
                clean_category,
                clean_region,
                clean_brand,
                clean_model,
                clean_voltage,
                parsed_price,
                notes.strip(),
                json.dumps(image_urls, ensure_ascii=False),
                manage_code,
                now,
                now,
            ),
        )

    record = {
        "id": listing_id,
        "peer_name": clean_peer_name,
        "line_id": clean_line_id,
        "phone": clean_phone,
        "item_name": clean_item_name,
        "category": clean_category,
        "region": clean_region,
        "asking_price": parsed_price,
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
