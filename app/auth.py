"""内置账号、PBKDF2 密码、会话与登录失败限流。"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3

from fastapi import Request

from . import storage
from .storage import (
    ApiError,
    LOGIN_FAIL_LIMIT_PER_HOUR,
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    db,
    fmt_ts,
    hour_key,
    next_hour_ts,
    now_ts,
)

PBKDF2_ITERATIONS = 260_000
BUILTIN_USERS = ("admin", "user", "demo")
# 内置账号默认密码（仅用于生成初始哈希，绝不存明文）
BUILTIN_PASSWORDS = {
    "admin": "Admin123!@#",
    "user": "user123",
    "demo": "demo123",
}
# admin 旧默认密码（用于一次性迁移到新密码）
ADMIN_LEGACY_PASSWORD = "admin123"


def hash_password(password: str, *, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iterations_s, salt_hex, digest_hex = encoded.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt, int(iterations_s)
        )
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def seed_users() -> None:
    """创建内置 admin/user/demo 账号。密码只以 PBKDF2 哈希形式落库。"""
    ts = now_ts()
    with db() as conn:
        for username in BUILTIN_USERS:
            pwd = BUILTIN_PASSWORDS[username]
            existing = conn.execute(
                "SELECT username, password_hash FROM users WHERE username=?", (username,)
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO users(username, password_hash, created_at) VALUES(?,?,?)",
                    (username, hash_password(pwd), ts),
                )
            elif username == "admin" and verify_password(
                ADMIN_LEGACY_PASSWORD, existing["password_hash"]
            ):
                # 一次性迁移：admin 旧默认密码 admin123 → Admin123!@#
                conn.execute(
                    "UPDATE users SET password_hash=? WHERE username=?",
                    (hash_password(pwd), username),
                )


def authenticate(username: str, password: str) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT password_hash FROM users WHERE username=?", (username,)
        ).fetchone()
    if row is None:
        # 仍执行一次哈希，缩小用户名枚举的时间差。
        hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), b"litgap-dummy", 1000)
        return False
    return verify_password(password, row["password_hash"])


def create_session(username: str) -> tuple[str, float, bool]:
    """同一账号登录即同一会话（用户定义：同一浏览器+同一账号，不考虑 cookie/token）。

    落地规则：登录时复用该用户名下最近的活跃会话（未过期即可，无论浏览器是否持有
    其 cookie、无论其间是否登出）；没有活跃会话才新建。
    返回 (token, expires, reused)。
    """
    ts = now_ts()
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM sessions WHERE username=? AND expires_at>? "
            "ORDER BY expires_at DESC LIMIT 1",
            (username, ts),
        ).fetchone()
    if row is not None:
        # 同一账号已有活跃会话：沿用（任务归属不变，重登/换浏览器同账号均回到这里）
        return row["token"], float(row["expires_at"]), True
    token = secrets.token_urlsafe(32)
    expires = ts + SESSION_TTL_SECONDS
    with db() as conn:
        conn.execute(
            "INSERT INTO sessions(token, username, created_at, expires_at) VALUES(?,?,?,?)",
            (token, username, ts, expires),
        )
    return token, expires, False


def get_session_row(token: str | None) -> sqlite3.Row | None:
    if not token:
        return None
    with db() as conn:
        row = conn.execute("SELECT * FROM sessions WHERE token=?", (token,)).fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) <= now_ts():
            conn.execute("DELETE FROM sessions WHERE token=?", (token,))
            conn.execute("DELETE FROM session_keys WHERE session_id=?", (token,))
            return None
        return row


def delete_session(token: str | None) -> None:
    if not token:
        return
    with db() as conn:
        conn.execute("DELETE FROM sessions WHERE token=?", (token,))
        conn.execute("DELETE FROM session_keys WHERE session_id=?", (token,))


def current_session(request: Request) -> sqlite3.Row:
    """FastAPI 依赖：返回当前会话，无有效会话时 401。"""
    token = request.cookies.get(SESSION_COOKIE)
    row = get_session_row(token)
    if row is None:
        raise ApiError(401, "login_required", "登录已过期，请重新登录。")
    return row


def client_ip(request: Request) -> str:
    if os.environ.get("LITGAP_TRUST_PROXY", "0") == "1":
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def login_block_info(ip: str) -> dict:
    """若该 IP 本小时失败次数已达上限，返回 429 所需信息。"""
    ts = now_ts()
    bucket = hour_key(ts)
    with db() as conn:
        row = conn.execute(
            "SELECT count FROM login_failures WHERE ip=? AND hour_bucket=?",
            (ip, bucket),
        ).fetchone()
    used = int(row["count"]) if row else 0
    return {
        "blocked": used >= LOGIN_FAIL_LIMIT_PER_HOUR,
        "used": used,
        "limit": LOGIN_FAIL_LIMIT_PER_HOUR,
        "reset_at": next_hour_ts(ts),
        "reset_at_text": fmt_ts(next_hour_ts(ts)),
    }


def record_login_failure(ip: str) -> None:
    ts = now_ts()
    bucket = hour_key(ts)
    with db() as conn:
        conn.execute(
            """
            INSERT INTO login_failures(ip, hour_bucket, count) VALUES(?,?,1)
            ON CONFLICT(ip, hour_bucket) DO UPDATE SET count = count + 1
            """,
            (ip, bucket),
        )


def clear_login_failures(ip: str) -> None:
    ts = now_ts()
    bucket = hour_key(ts)
    with db() as conn:
        conn.execute(
            "DELETE FROM login_failures WHERE ip=? AND hour_bucket=?", (ip, bucket)
        )


def session_cookie_secure(request: Request) -> bool:
    """本地 http 调试不能使用 Secure，否则浏览器不回传 Cookie；生产默认开启。"""
    forced = os.environ.get("LITGAP_SECURE_COOKIES")
    if forced is not None:
        return forced == "1"
    return request.url.scheme == "https"


def public_session_info(row: sqlite3.Row) -> dict:
    return {
        "authenticated": True,
        "username": row["username"],
        "is_admin": row["username"] == "admin",
        "session_created_at": storage.fmt_ts_full(row["created_at"]),
        "session_expires_at": storage.fmt_ts_full(row["expires_at"]),
        "session_expires_ts": row["expires_at"],
    }
