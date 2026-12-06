"""SQLite 存储、时间、加密与通用错误定义。

所有时间戳统一为 UTC epoch 秒；展示与配额日界按 Asia/Shanghai（UTC+8）计算。
测试可通过环境变量 LITGAP_CLOCK_OFFSET_SECONDS 注入时钟偏移。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("LITGAP_DATA_DIR", str(BASE_DIR / "data")))
DB_PATH = DATA_DIR / "app.db"
UPLOAD_DIR = DATA_DIR / "uploads"
TEXT_DIR = DATA_DIR / "texts"
TMP_DIR = DATA_DIR / "tmp"

SESSION_COOKIE = "litgap_session"
SESSION_TTL_SECONDS = 24 * 3600
RETENTION_SECONDS = 168 * 3600          # 7 天
SOFT_DELETE_GRACE_SECONDS = 24 * 3600   # 到期后保留 24h 元数据用于到期文案

TZ = timezone(timedelta(hours=8))

SESSION_LIMIT_PER_DAY = 20
IP_LIMIT_PER_DAY = 100
LOGIN_FAIL_LIMIT_PER_HOUR = 10


class ApiError(Exception):
    """统一的 API 错误，main.py 会转换为 {"error": {...}} 响应。"""

    def __init__(self, status_code: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra or {}


def now_ts() -> float:
    """当前时间，可被测试时钟偏移注入。"""
    try:
        offset = float(os.environ.get("LITGAP_CLOCK_OFFSET_SECONDS", "0") or 0)
    except ValueError:
        offset = 0.0
    return time.time() + offset


def to_local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, TZ)


def fmt_ts(ts: float | None) -> str | None:
    if ts is None:
        return None
    return to_local(ts).strftime("%Y-%m-%d %H:%M")


def fmt_ts_full(ts: float | None) -> str | None:
    if ts is None:
        return None
    return to_local(ts).strftime("%Y-%m-%d %H:%M:%S")


def day_key(ts: float) -> str:
    return to_local(ts).strftime("%Y-%m-%d")


def hour_key(ts: float) -> str:
    return to_local(ts).strftime("%Y-%m-%d %H")


def next_midnight_ts(ts: float) -> float:
    local = to_local(ts)
    tomorrow = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


def next_hour_ts(ts: float) -> float:
    local = to_local(ts)
    nxt = (local + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return nxt.timestamp()


def day_reset_info(ts: float) -> dict:
    reset_ts = next_midnight_ts(ts)
    return {
        "reset_at": reset_ts,
        "reset_at_text": fmt_ts(reset_ts),
        "reset_label": "每日 00:00（Asia/Shanghai）",
    }


@contextmanager
def db() -> Iterator[sqlite3.Connection]:
    """短事务连接。WAL 模式下支持后台 worker 与请求并发读写。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def query_one(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(sql, params).fetchone()


def query_all(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with db() as conn:
        return list(conn.execute(sql, params).fetchall())


def execute(sql: str, params: tuple = ()) -> None:
    with db() as conn:
        conn.execute(sql, params)


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS login_failures (
    ip TEXT NOT NULL,
    hour_bucket TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (ip, hour_bucket)
);

CREATE TABLE IF NOT EXISTS session_keys (
    session_id TEXT PRIMARY KEY,
    vendor TEXT NOT NULL,
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    api_key_enc TEXT NOT NULL,
    key_hint TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS system_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    vendor TEXT NOT NULL,
    base_url TEXT NOT NULL,
    model TEXT NOT NULL,
    api_key_enc TEXT NOT NULL,
    key_hint TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    updated_at REAL NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    verified_at REAL
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    upload_completed_at REAL,
    started_at REAL,
    completed_at REAL,
    expired_at REAL,
    prompt_version TEXT,
    idempotency_key TEXT,
    vendor TEXT,
    base_url TEXT,
    model TEXT,
    api_key_enc TEXT,
    key_hint TEXT,
    file_count INTEGER NOT NULL DEFAULT 0,
    parsable_count INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    summary_only INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    error_message TEXT,
    report_json TEXT,
    ip TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    rate_event_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_expiry ON tasks(created_at);

CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    paper_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT,
    status TEXT NOT NULL,
    fail_reason TEXT,
    pdf_path TEXT,
    text_path TEXT,
    char_count INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 0,
    summary_json TEXT,
    summary_status TEXT NOT NULL DEFAULT 'pending',
    summary_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(task_id, number),
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_papers_task ON papers(task_id, number);

CREATE TABLE IF NOT EXISTS gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    valid INTEGER NOT NULL DEFAULT 1,
    title TEXT,
    payload TEXT,
    reason TEXT,
    created_at REAL NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_gaps_task ON gaps(task_id, valid, idx);

CREATE TABLE IF NOT EXISTS discarded_topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    payload TEXT,
    reason TEXT,
    created_at REAL NOT NULL,
    FOREIGN KEY (task_id) REFERENCES tasks(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS rate_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    ip TEXT,
    day TEXT NOT NULL,
    created_at REAL NOT NULL,
    released INTEGER NOT NULL DEFAULT 0,
    outcome TEXT
);
CREATE INDEX IF NOT EXISTS idx_rate_session ON rate_events(day, session_id, released);
CREATE INDEX IF NOT EXISTS idx_rate_ip ON rate_events(day, ip, released);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    TEXT_DIR.mkdir(parents=True, exist_ok=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        # 迁移：旧库的 system_config 可能缺 verified / verified_at 列
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(system_config)")}
        if "verified" not in cols:
            conn.execute("ALTER TABLE system_config ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
        if "verified_at" not in cols:
            conn.execute("ALTER TABLE system_config ADD COLUMN verified_at REAL")


# ---------------------------------------------------------------------------
# API Key 加密（AES-256-GCM，密钥来自环境变量；开发环境有固定默认值）
# ---------------------------------------------------------------------------

def _aesgcm():
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    secret = os.environ.get("LITGAP_SECRET_KEY", "litgap-dev-only-secret-change-me")
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    return AESGCM(key)


def encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    nonce = os.urandom(12)
    ct = _aesgcm().encrypt(nonce, plain.encode("utf-8"), None)
    return base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_secret(blob: str) -> str:
    if not blob:
        return ""
    raw = base64.urlsafe_b64decode(blob.encode("ascii"))
    nonce, ct = raw[:12], raw[12:]
    return _aesgcm().decrypt(nonce, ct, None).decode("utf-8")


def key_hint(api_key: str) -> str:
    return "****" + api_key[-4:] if len(api_key) >= 4 else "****"


def get_model_config() -> sqlite3.Row | None:
    """全局模型接入配置（由 admin 配置保存，供所有账号复用）。"""
    with db() as conn:
        return conn.execute("SELECT * FROM system_config WHERE id=1").fetchone()


def save_model_config(
    vendor: str, base_url: str, model: str, api_key: str, updated_by: str,
    verified: int = 0,
) -> None:
    """保存全局模型接入配置（仅 admin 调用）。Key 只以密文落库。

    verified：本次保存是否已通过连接测试（1=测试通过，0=未通过/未测试）。
    """
    ts = now_ts()
    with db() as conn:
        conn.execute(
            """
            INSERT INTO system_config(id, vendor, base_url, model, api_key_enc,
                key_hint, updated_by, updated_at, verified, verified_at)
            VALUES(1,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                vendor=excluded.vendor,
                base_url=excluded.base_url,
                model=excluded.model,
                api_key_enc=excluded.api_key_enc,
                key_hint=excluded.key_hint,
                updated_by=excluded.updated_by,
                updated_at=excluded.updated_at,
                verified=excluded.verified,
                verified_at=excluded.verified_at
            """,
            (vendor, base_url, model, encrypt_secret(api_key),
             key_hint(api_key), updated_by, ts, verified,
             ts if verified else None),
        )


def split_origin(url: str) -> str:
    from urllib.parse import urlparse

    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# 限流计数
# ---------------------------------------------------------------------------

def rate_limit_status(session_id: str, ip: str | None, ts: float) -> dict:
    day = day_key(ts)
    with db() as conn:
        session_used = conn.execute(
            "SELECT COUNT(*) AS c FROM rate_events WHERE day=? AND session_id=? AND released=0",
            (day, session_id),
        ).fetchone()["c"]
        ip_used = conn.execute(
            "SELECT COUNT(*) AS c FROM rate_events WHERE day=? AND ip=? AND released=0",
            (day, ip or ""),
        ).fetchone()["c"]
    return {
        "day": day,
        "session_limit": SESSION_LIMIT_PER_DAY,
        "session_used": int(session_used),
        "session_remaining": max(0, SESSION_LIMIT_PER_DAY - int(session_used)),
        "ip_limit": IP_LIMIT_PER_DAY,
        "ip_used": int(ip_used),
        "ip_remaining": max(0, IP_LIMIT_PER_DAY - int(ip_used)),
        **day_reset_info(ts),
    }


def record_rate_event(task_id: str, session_id: str, ip: str | None, ts: float) -> int:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO rate_events(task_id, session_id, ip, day, created_at) VALUES(?,?,?,?,?)",
            (task_id, session_id, ip or "", day_key(ts), ts),
        )
        return int(cur.lastrowid)


def release_rate_event(task_id: str, outcome: str = "released") -> None:
    execute(
        "UPDATE rate_events SET released=1, outcome=? WHERE task_id=?",
        (outcome, task_id),
    )


def set_rate_outcome(task_id: str, outcome: str) -> None:
    execute("UPDATE rate_events SET outcome=? WHERE task_id=?", (outcome, task_id))


# ---------------------------------------------------------------------------
# 通用序列化
# ---------------------------------------------------------------------------

def loads_json(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def dumps_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
