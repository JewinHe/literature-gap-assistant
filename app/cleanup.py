"""7 天留存清理：每日定时 + 访问时惰性校验；软删 24h 后物理删除。"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

from . import storage
from .storage import (
    RETENTION_SECONDS,
    SOFT_DELETE_GRACE_SECONDS,
    TEXT_DIR,
    TMP_DIR,
    UPLOAD_DIR,
    db,
    fmt_ts,
    now_ts,
    query_all,
)

log = logging.getLogger("litgap.cleanup")


def mark_expired(task_id: str) -> bool:
    """标记任务到期并删除论文正文、摘要、报告与 Key 快照。"""
    now = now_ts()
    with db() as conn:
        row = conn.execute(
            "SELECT id, status, expired_at FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        if row is None:
            return False
        if row["status"] == "expired":
            return True
        conn.execute(
            """UPDATE tasks SET status='expired', expired_at=?, updated_at=?,
               report_json=NULL, api_key_enc=NULL, key_hint=NULL,
               error_code=NULL, error_message=NULL
               WHERE id=?""",
            (now, now, task_id),
        )
        conn.execute(
            """UPDATE papers SET pdf_path=NULL, text_path=NULL, summary_json=NULL,
               summary_status='expired', updated_at=? WHERE task_id=?""",
            (now, task_id),
        )
        conn.execute("DELETE FROM gaps WHERE task_id=?", (task_id,))
        conn.execute("DELETE FROM discarded_topics WHERE task_id=?", (task_id,))
    for base in (UPLOAD_DIR, TEXT_DIR):
        shutil.rmtree(base / task_id, ignore_errors=True)
    log.info("task %s expired at %s", task_id, fmt_ts(now))
    return True


def _physical_delete(task_id: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))
    for base in (UPLOAD_DIR, TEXT_DIR):
        shutil.rmtree(base / task_id, ignore_errors=True)
    log.info("task %s physically deleted", task_id)


def _cleanup_orphan_dirs() -> None:
    known = {r["id"] for r in query_all("SELECT id FROM tasks")}
    for base in (UPLOAD_DIR, TEXT_DIR):
        if not base.exists():
            return
        for child in base.iterdir():
            if child.is_dir() and child.name not in known:
                shutil.rmtree(child, ignore_errors=True)
                log.warning("removed orphan directory %s", child)
    if TMP_DIR.exists():
        cutoff = time.time() - 3600
        for child in TMP_DIR.iterdir():
            try:
                if child.is_file() and child.stat().st_mtime < cutoff:
                    child.unlink(missing_ok=True)
            except OSError:
                pass


def cleanup_once() -> dict:
    now = now_ts()
    stats = {"expired": 0, "purged": 0, "sessions": 0, "failures": 0}

    rows = query_all(
        "SELECT id FROM tasks WHERE status != 'expired' AND created_at <= ?",
        (now - RETENTION_SECONDS,),
    )
    for row in rows:
        try:
            if mark_expired(row["id"]):
                stats["expired"] += 1
        except Exception:
            stats["failures"] += 1
            log.exception("failed to expire task %s", row["id"])

    rows = query_all(
        "SELECT id FROM tasks WHERE status='expired' AND expired_at IS NOT NULL AND expired_at <= ?",
        (now - SOFT_DELETE_GRACE_SECONDS,),
    )
    for row in rows:
        try:
            _physical_delete(row["id"])
            stats["purged"] += 1
        except Exception:
            stats["failures"] += 1
            log.exception("failed to purge task %s", row["id"])

    with db() as conn:
        cur = conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        stats["sessions"] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.execute(
            "DELETE FROM session_keys WHERE session_id NOT IN (SELECT token FROM sessions)"
        )
        # 登录失败计数只保留最近 3 小时
        cutoff = storage.to_local(now - 3 * 3600).strftime("%Y-%m-%d %H")
        conn.execute("DELETE FROM login_failures WHERE hour_bucket < ?", (cutoff,))

    _cleanup_orphan_dirs()
    if stats["expired"] or stats["purged"] or stats["failures"]:
        log.info("cleanup stats: %s", stats)
    return stats


async def cleanup_loop() -> None:
    while True:
        try:
            await asyncio.to_thread(cleanup_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("cleanup cycle failed")
        await asyncio.sleep(3600)


def is_expired(task_row) -> bool:
    if task_row is None:
        return False
    if task_row["status"] == "expired":
        return True
    return float(task_row["created_at"]) + RETENTION_SECONDS <= now_ts()
