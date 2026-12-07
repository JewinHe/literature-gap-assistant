"""FastAPI 入口：身份、上传解析、模型接入、异步任务、报告导出与运营护栏。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, File, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import auth, cleanup, llm, pdfparse, pipeline, report, storage
from .storage import (
    ApiError,
    RETENTION_SECONDS,
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    TEXT_DIR,
    TMP_DIR,
    UPLOAD_DIR,
    db,
    dumps_json,
    fmt_ts,
    fmt_ts_full,
    key_hint,
    loads_json,
    now_ts,
    query_all,
    query_one,
)

logging.basicConfig(
    level=os.environ.get("LITGAP_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("litgap.main")

STATIC_DIR = Path(__file__).resolve().parent / "static"

MIN_PARSABLE = 3


def _seed_model_config_from_env() -> None:
    """启动时从环境变量读取全局模型配置并写入 system_config（verified=1）。

    解决免费托管（如 Render）临时盘在重启/重新部署后丢失 admin 配置的 Key 的问题：
    环境变量在 Web Service 重启后仍保留，作为持久化配置来源。
    至少需设置 LITGAP_LLM_VENDOR + LITGAP_LLM_API_KEY；可选 LITGAP_LLM_BASE_URL / LITGAP_LLM_MODEL。
    未设置时保持现状（由 admin 在「系统配置」里配置，存 DB）。
    """
    vendor = os.environ.get("LITGAP_LLM_VENDOR", "").strip().lower()
    api_key = os.environ.get("LITGAP_LLM_API_KEY", "").strip()
    if not vendor or not api_key:
        return
    base_url = os.environ.get("LITGAP_LLM_BASE_URL", "").strip()
    model = os.environ.get("LITGAP_LLM_MODEL", "").strip()
    if not model:
        model = llm.default_model(vendor)
    storage.save_model_config(vendor, base_url, model, api_key, "环境变量", verified=1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    storage.init_db()
    auth.seed_users()
    _seed_model_config_from_env()
    try:
        await asyncio.to_thread(cleanup.cleanup_once)
    except Exception:
        log.exception("initial cleanup failed")
    await pipeline.manager.start()
    cleanup_task = asyncio.create_task(cleanup.cleanup_loop(), name="litgap-cleanup")
    try:
        yield
    finally:
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass
        await pipeline.manager.stop()


app = FastAPI(title="文献缺口分析工具", version="0.1.0", lifespan=lifespan)


# ---------------------------------------------------------------------------
# 错误与中间件
# ---------------------------------------------------------------------------

@app.exception_handler(ApiError)
async def api_error_handler(request: Request, exc: ApiError):
    payload = {"error": {"code": exc.code, "message": exc.message}}
    if exc.extra:
        payload.update(exc.extra)
    return JSONResponse(payload, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        {"error": {"code": "invalid_request", "message": "请求参数不合法，请检查后重试。"}},
        status_code=400,
    )


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException):
    if request.url.path.startswith("/api/"):
        detail = exc.detail if isinstance(exc.detail, str) else "请求失败"
        return JSONResponse(
            {"error": {"code": "http_error", "message": detail}},
            status_code=exc.status_code,
        )
    return JSONResponse({"error": {"code": "not_found", "message": str(exc.detail)}},
                        status_code=exc.status_code)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    # CSRF：SameSite=Lax Cookie + 对带 Origin 的写请求做同源校验。
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        if origin:
            netloc = urlparse(origin).netloc.lower()
            host = request.headers.get("host", "").lower()
            allowed = {
                x.strip().lower()
                for x in os.environ.get("LITGAP_ALLOWED_ORIGINS", "").split(",")
                if x.strip()
            }
            if netloc and netloc != host and origin.lower() not in allowed:
                return JSONResponse(
                    {"error": {"code": "csrf_rejected", "message": "跨站请求被拒绝。"}},
                    status_code=403,
                )
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------

class LoginIn(BaseModel):
    username: str
    password: str


class KeyIn(BaseModel):
    vendor: str = "zhipu"
    base_url: str | None = None
    model: str = ""
    api_key: str = ""


class StartIn(BaseModel):
    vendor: str = "zhipu"
    base_url: str | None = None
    model: str = ""
    api_key: str | None = None
    summary_only: bool = False
    confirm_cost: bool = False
    idempotency_key: str | None = None


class ResumeIn(BaseModel):
    vendor: str | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

def _safe_filename(name: str | None) -> str:
    base = Path(name or "file.pdf").name
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip()
    return (base[:120] or "file.pdf")


def _owned_task(task_id: str, session_id: str, *, allow_expired: bool = False):
    row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
    if row is None or row["session_id"] != session_id:
        raise ApiError(404, "not_found", "任务不存在。")
    if cleanup.is_expired(row):
        if row["status"] != "expired":
            cleanup.mark_expired(task_id)
            row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not allow_expired:
            expired_ts = row["expired_at"] or (float(row["created_at"]) + RETENTION_SECONDS)
            text = fmt_ts(expired_ts)
            raise ApiError(
                410, "expired",
                f"该任务已于 {text} 到期清理（数据保留 7 天）。请重新上传文献分析。",
                {"task_id": task_id, "expired_at": fmt_ts_full(expired_ts),
                 "expired_at_text": text, "retry_url": "/"},
            )
    return row


def _status_text(status: str) -> str:
    return {
        "draft": "待配置",
        "queued": "排队中",
        "parsing": "解析中",
        "analyzing": "逐篇摘要中",
        "synthesizing": "缺口识别与选题推导中",
        "report_ready": "报告已生成",
        "partial_ready": "报告已生成（部分篇目未纳入）",
        "paused_error": "已暂停",
        "failed_no_input": "未找到可解析文献",
        "cancelled": "已取消",
        "expired": "已到期",
    }.get(status, status)


def _phase_text(status: str) -> str:
    return {
        "queued": "排队中，等待开始",
        "parsing": "阶段 1/3：解析与准备文献",
        "analyzing": "阶段 1/3：逐篇结构化摘要",
        "synthesizing": "阶段 2/3：跨文献缺口识别与选题推导",
        "report_ready": "已完成",
        "partial_ready": "已完成（部分篇目未纳入）",
        "paused_error": "已暂停，可换 Key 续跑",
        "failed_no_input": "未找到可解析文献",
        "cancelled": "已取消",
        "expired": "已到期清理",
        "draft": "待配置",
    }.get(status, status)


def _remaining_days_text(expires_ts: float) -> str:
    seconds = max(0, int(expires_ts - now_ts()))
    if seconds >= 86400:
        return f"{seconds // 86400} 天 {(seconds % 86400) // 3600} 小时后到期"
    hours = seconds // 3600
    minutes = (seconds % 3600) // 60
    return f"{hours} 小时 {minutes} 分后到期"


def _task_view(row) -> dict:
    papers = query_all("SELECT * FROM papers WHERE task_id=? ORDER BY number", (row["id"],))
    total = int(row["parsable_count"] or 0)
    done = sum(1 for p in papers if p["status"] == "parsed" and p["summary_status"] == "done")
    failed = sum(1 for p in papers if p["status"] == "parsed" and p["summary_status"] == "failed")
    remaining = max(0, total - done - failed)

    # 三阶段统一进度刻度：逐篇摘要 0–70%，缺口识别 70–85%，选题推导 85–99%，完成 100%
    status = row["status"]
    if status in ("report_ready", "partial_ready"):
        percent = 100.0
    elif status == "synthesizing":
        # synthesizing 含缺口识别与选题推导两个子步骤，任务行暂不分步：
        # 由 updated_at 距离进入 synthesizing 的时间在 70%–99% 间线性推进（上限 99%）
        synth_started = float(row.get("synth_started_at") or 0) if "synth_started_at" in row.keys() else 0.0
        if not synth_started:
            synth_started = float(row["updated_at"] or 0)
        elapsed = max(0.0, now_ts() - synth_started)
        sub = min(0.99, elapsed / 180.0) if elapsed else 0.0  # 3 分钟走满 70→99%
        percent = round(70.0 + sub * 29.0, 1)
    else:
        base = (done + failed) / total if total else 0.0
        percent = round(min(base, 1.0) * 70.0, 1)

    eta_seconds = remaining * 45 if status in ("queued", "parsing", "analyzing") else (
        60 if status == "synthesizing" else 0
    )
    expires_ts = float(row["created_at"]) + RETENTION_SECONDS
    queue_ahead = 0
    if row["status"] == "queued":
        q = query_one(
            "SELECT COUNT(*) AS c FROM tasks WHERE status='queued' AND created_at < ?",
            (row["created_at"],),
        )
        queue_ahead = int(q["c"]) if q else 0

    error = None
    if row["error_code"] or row["error_message"]:
        error = {"code": row["error_code"], "message": row["error_message"]}

    return {
        "task_id": row["id"],
        "status": row["status"],
        "status_text": _status_text(row["status"]),
        "phase": _phase_text(row["status"]),
        "summary_only": bool(row["summary_only"]),
        "created_at": fmt_ts_full(row["created_at"]),
        "created_ts": row["created_at"],
        "started_at": fmt_ts_full(row["started_at"]),
        "completed_at": fmt_ts_full(row["completed_at"]),
        "expires_at": fmt_ts(expires_ts),
        "expires_ts": expires_ts,
        "remaining_seconds": max(0, int(expires_ts - now_ts())),
        "remaining_text": _remaining_days_text(expires_ts),
        "expires_soon": (expires_ts - now_ts()) <= 86400,
        "expired": row["status"] == "expired",
        "vendor": row["vendor"],
        "model": row["model"],
        "key_hint": row["key_hint"],
        "file_count": int(row["file_count"] or 0),
        "parsable_count": total,
        "queue_ahead": queue_ahead,
        "queue_note": (
            f"前面 {queue_ahead} 个任务，约 {max(1, queue_ahead * 8)} 分钟"
            if queue_ahead else ""
        ),
        "progress": {
            "total": total,
            "done": done,
            "failed": failed,
            "remaining": remaining,
            "percent": percent,
            "eta_seconds": eta_seconds,
            "eta_text": (f"约 {max(1, round(eta_seconds / 60))} 分钟" if eta_seconds else "—"),
            "formula": (
                "阶段刻度：逐篇摘要 0–70% · 缺口识别与选题推导 70–99%"
                if status == "synthesizing"
                else "预计耗时 = 剩余篇数 × 单篇均值（约 45 秒）"
            ),
        },
        "error": error,
        "papers": [
            {
                "paper_id": p["paper_id"],
                "number": p["paper_id"],
                "filename": p["filename"],
                "status": p["status"],
                "fail_reason": p["fail_reason"],
                "summary_status": p["summary_status"],
                "summary_error": p["summary_error"],
                "summary": loads_json(p["summary_json"], None),
                "page_count": p["page_count"],
                "char_count": p["char_count"],
            }
            for p in papers
        ],
    }


def _model_config_public() -> dict:
    cfg = storage.get_model_config()
    if cfg is None:
        return {"configured": False, "vendor": None, "base_url": None,
                "model": None, "key_hint": None, "updated_at": None, "updated_by": None,
                "verified": False, "verified_at": None}
    return {
        "configured": True,
        "vendor": cfg["vendor"],
        "base_url": cfg["base_url"],
        "model": cfg["model"],
        "key_hint": cfg["key_hint"],
        "updated_at": fmt_ts_full(cfg["updated_at"]),
        "updated_by": cfg["updated_by"],
        "verified": bool(cfg["verified"]),
        "verified_at": fmt_ts_full(cfg["verified_at"]) if cfg["verified_at"] else None,
    }


def _resolve_credentials(vendor: str | None = None, base_url: str | None = None,
                         model: str | None = None, api_key: str | None = None) -> dict:
    """解析模型接入凭证：优先用显式参数，否则回落到 admin 保存的全局配置。"""
    cfg = storage.get_model_config()
    vendor = (vendor or (cfg["vendor"] if cfg else "") or "zhipu").strip().lower()
    if vendor not in llm.VENDORS:
        raise ApiError(400, "invalid_vendor", "未知厂商，请从预设中选择或使用自定义。")
    key = (api_key or "").strip()
    if not key and cfg:
        key = storage.decrypt_secret(cfg["api_key_enc"])
    if not key:
        raise ApiError(400, "admin_not_configured",
                       "管理员尚未配置 API Key。请使用 admin 账号登录并在「系统配置」中配置后重试。")
    resolved_base = llm.resolve_base_url(vendor, base_url or (cfg["base_url"] if cfg else None))
    if vendor == "custom" and not resolved_base:
        raise ApiError(400, "missing_base_url", "自定义厂商必须填写 base_url。")
    resolved_model = (model or (cfg["model"] if cfg else "") or llm.default_model(vendor)).strip()
    if not resolved_model:
        raise ApiError(400, "missing_model", "请填写模型名。")
    return {
        "vendor": vendor,
        "base_url": resolved_base,
        "model": resolved_model,
        "api_key": key,
        "key_hint": key_hint(key),
    }


# ---------------------------------------------------------------------------
# 身份
# ---------------------------------------------------------------------------

@app.post("/api/auth/login")
async def login(body: LoginIn, request: Request):
    ip = auth.client_ip(request)
    block = auth.login_block_info(ip)
    if block["blocked"]:
        raise ApiError(
            429, "login_rate_limited",
            f"登录尝试过多，请稍后再试；将于 {block['reset_at_text']} 重置。",
            {"remaining": 0, "reset_at": block["reset_at"],
             "reset_at_text": block["reset_at_text"], "limit": block["limit"]},
        )
    username = (body.username or "").strip()
    if not auth.authenticate(username, body.password or ""):
        auth.record_login_failure(ip)
        raise ApiError(
            401, "bad_credentials",
            "用户名或密码不正确，请检查后重试。",
        )
    auth.clear_login_failures(ip)
    # 会话判定（用户定义 2026-12-01）：同一账号登录即同一会话，不考虑 cookie/token。
    # 复用该用户名下最近活跃会话（未过期即可，含登出后重登）；无活跃会话才新建。
    token, expires, reused = auth.create_session(username)
    response = JSONResponse({
        "authenticated": True,
        "username": username,
        "is_admin": username == "admin",
        "session_reused": reused,
        "session_note": "同一账号登录沿用同一会话",
        "session_expires_at": fmt_ts_full(expires),
        "session_expires_ts": expires,
    })
    response.set_cookie(
        key=SESSION_COOKIE,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        secure=auth.session_cookie_secure(request),
        samesite="lax",
        path="/",
    )
    return response


@app.get("/api/auth/me")
async def me(session=Depends(auth.current_session)):
    return auth.public_session_info(session)


@app.post("/api/auth/logout")
async def logout(request: Request):
    # 会话判定（用户定义 2026-12-01）：同一账号登录即同一会话。
    # 登出仅清除浏览器 cookie（结束本浏览器访问），会话记录保留，
    # 重新登录同一账号仍回到同一会话（任务可见）。
    response = JSONResponse({"ok": True})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ---------------------------------------------------------------------------
# 配置、厂商、额度与费用估算
# ---------------------------------------------------------------------------

@app.get("/api/health")
async def health():
    return {"status": "ok", "version": "0.1.0", "mock": os.environ.get("LITGAP_LLM_MOCK") == "1"}


@app.get("/api/vendors")
async def vendors():
    return {
        "vendors": llm.vendor_list(),
        "mock": os.environ.get("LITGAP_LLM_MOCK") == "1",
        "prompt_version": pipeline.PROMPT_VERSION,
        "limits": {
            "session_per_day": storage.SESSION_LIMIT_PER_DAY,
            "ip_per_day": storage.IP_LIMIT_PER_DAY,
            "min_parsable": MIN_PARSABLE,
            "retention_days": 7,
            "max_files": pdfparse.MAX_FILES,
            "max_file_mb": pdfparse.MAX_FILE_BYTES // (1024 * 1024),
            "max_total_mb": pdfparse.MAX_TOTAL_BYTES // (1024 * 1024),
            "max_pages": pdfparse.MAX_PAGES,
        },
    }


@app.get("/api/limits")
async def limits(request: Request, session=Depends(auth.current_session)):
    return storage.rate_limit_status(session["token"], auth.client_ip(request), now_ts())


def _require_admin(session) -> None:
    if session["username"] != "admin":
        raise ApiError(403, "admin_only", "仅 admin 账号可配置 API Key。")


@app.get("/api/keys")
async def get_keys(session=Depends(auth.current_session)):
    pub = _model_config_public()
    pub["is_admin"] = session["username"] == "admin"
    return pub


@app.post("/api/keys")
async def save_keys(body: KeyIn, session=Depends(auth.current_session)):
    _require_admin(session)
    cred = _resolve_credentials(body.vendor, body.base_url, body.model, body.api_key)
    # 保存前先测试连接：通过才落库并标记 verified，失败则拒绝保存
    result = await llm.test_connection(
        cred["vendor"], cred["base_url"], cred["model"], cred["api_key"]
    )
    if not result.get("ok"):
        raise ApiError(
            400, "key_test_failed",
            "连接测试失败：" + result.get("message", "未知错误") +
            "。配置未保存，请检查 API Key 后重试。",
        )
    storage.save_model_config(cred["vendor"], cred["base_url"], cred["model"],
                              cred["api_key"], session["username"], verified=1)
    pub = _model_config_public()
    pub["is_admin"] = True
    return {"ok": True, "verified": True,
            "test_message": result.get("message", ""), **pub}


@app.post("/api/keys/test")
async def test_key(body: KeyIn, session=Depends(auth.current_session)):
    _require_admin(session)
    cred = _resolve_credentials(body.vendor, body.base_url, body.model, body.api_key)
    result = await llm.test_connection(
        cred["vendor"], cred["base_url"], cred["model"], cred["api_key"]
    )
    return {**result, "vendor": cred["vendor"], "base_url": cred["base_url"]}


@app.get("/api/estimate")
async def estimate(
    session=Depends(auth.current_session),
    count: int = Query(0, ge=0, le=pdfparse.MAX_FILES),
    vendor: str = Query("zhipu"),
    model: str = Query(""),
    summary_only: bool = Query(False),
):
    vendor = vendor.lower()
    if vendor not in llm.VENDORS:
        raise ApiError(400, "invalid_vendor", "未知厂商。")
    model = model or llm.default_model(vendor)
    return llm.estimate_cost(count, vendor, model, summary_only)


# ---------------------------------------------------------------------------
# 上传与解析
# ---------------------------------------------------------------------------

@app.post("/api/uploads")
async def upload_files(
    request: Request,
    files: list[UploadFile] = File(...),
    session=Depends(auth.current_session),
):
    if not files:
        raise ApiError(400, "no_files", "请选择至少 1 个 PDF 文件。")
    session_id = session["token"]
    task_id = uuid.uuid4().hex
    ts = now_ts()
    with db() as conn:
        conn.execute(
            """INSERT INTO tasks(id, session_id, status, created_at, updated_at,
               prompt_version, file_count, parsable_count, total_bytes)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (task_id, session_id, "draft", ts, ts, pipeline.PROMPT_VERSION, 0, 0, 0),
        )

    task_upload_dir = UPLOAD_DIR / task_id
    task_text_dir = TEXT_DIR / task_id
    task_upload_dir.mkdir(parents=True, exist_ok=True)
    task_text_dir.mkdir(parents=True, exist_ok=True)

    selected = files[:pdfparse.MAX_FILES]
    extras = files[pdfparse.MAX_FILES:]
    for extra in extras:
        try:
            await extra.close()
        except Exception:
            pass

    entries: list[dict] = []
    seen_hash: dict[str, int] = {}
    parsable = 0
    total_bytes = 0

    for index, uf in enumerate(selected, start=1):
        paper_id = f"P{index}"
        filename = _safe_filename(uf.filename)
        dest = task_upload_dir / f"{paper_id}_{filename}"
        size = 0
        digest = hashlib.sha256()
        reason = None
        status = "failed"
        page_count = 0
        char_count = 0
        text_path = None
        pdf_path = None
        summary_error = None

        try:
            with dest.open("wb") as out:
                while True:
                    chunk = await uf.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > pdfparse.MAX_FILE_BYTES:
                        reason = "超过单文件 20MB 上限"
                        break
                    digest.update(chunk)
                    out.write(chunk)
            if reason is None and size <= 0:
                reason = "0 字节文件"
        except Exception:
            reason = "文件读取失败"
        finally:
            try:
                await uf.close()
            except Exception:
                pass

        total_bytes += size
        if reason is None and total_bytes > pdfparse.MAX_TOTAL_BYTES:
            reason = "任务总量超过 200MB 上限"

        if reason is None:
            sha = digest.hexdigest()
            if sha in seen_hash:
                reason = f"与 P{seen_hash[sha]} 内容重复（hash 相同，已保留编号）"
            else:
                result = await run_in_threadpool(pdfparse.inspect_pdf, dest, filename)
                if result.get("ok"):
                    status = "parsed"
                    page_count = int(result.get("page_count") or 0)
                    char_count = int(result.get("char_count") or 0)
                    text_path = task_text_dir / f"{paper_id}.txt"
                    text_path.write_text(result.get("text") or "", encoding="utf-8")
                    text_path = str(text_path)
                    pdf_path = str(dest)
                    seen_hash[sha] = index
                    parsable += 1
                else:
                    reason = result.get("reason") or "解析失败"

        if status != "parsed":
            try:
                if dest.exists():
                    dest.unlink()
            except OSError:
                pass
            pdf_path = None
            text_path = None
            summary_error = None

        with db() as conn:
            conn.execute(
                """INSERT INTO papers(task_id, number, paper_id, filename, size, sha256,
                   status, fail_reason, pdf_path, text_path, char_count, page_count,
                   summary_status, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task_id, index, paper_id, filename, size, digest.hexdigest(),
                 status, reason, pdf_path, text_path, char_count, page_count,
                 "pending", ts, ts),
            )
        entries.append({
            "number": paper_id,
            "paper_id": paper_id,
            "filename": filename,
            "size": size,
            "status": status,
            "reason": reason,
            "page_count": page_count,
            "char_count": char_count,
        })

    extras_info = [
        {"filename": _safe_filename(x.filename), "reason": "超过单次 20 篇上限，未加入本次任务"}
        for x in extras
    ]
    with db() as conn:
        conn.execute(
            "UPDATE tasks SET file_count=?, parsable_count=?, total_bytes=?, updated_at=? WHERE id=?",
            (len(selected), parsable, total_bytes, now_ts(), task_id),
        )

    return {
        "task_id": task_id,
        "status": "draft",
        "files": entries,
        "file_count": len(selected),
        "parsable_count": parsable,
        "failed_count": len(selected) - parsable,
        "total_bytes": total_bytes,
        "rejected_extra": extras_info,
        "min_parsable": MIN_PARSABLE,
        "limits": storage.rate_limit_status(session_id, auth.client_ip(request), now_ts()),
        "need_summary_only_confirm": 0 < parsable < MIN_PARSABLE,
    }


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------

@app.get("/api/tasks/recent")
async def recent_tasks(session=Depends(auth.current_session)):
    rows = query_all(
        "SELECT * FROM tasks WHERE session_id=? AND status NOT IN ('draft','expired') "
        "ORDER BY created_at DESC LIMIT 20",
        (session["token"],),
    )
    items = []
    for row in rows:
        if cleanup.is_expired(row):
            try:
                cleanup.mark_expired(row["id"])
            except Exception:
                pass
            continue
        data = loads_json(row["report_json"], {}) or {}
        items.append({
            "task_id": row["id"],
            "status": row["status"],
            "status_text": _status_text(row["status"]),
            "created_at": fmt_ts_full(row["created_at"]),
            "expires_at": fmt_ts(float(row["created_at"]) + RETENTION_SECONDS),
            "remaining_seconds": max(
                0, int(float(row["created_at"]) + RETENTION_SECONDS - now_ts())
            ),
            "remaining_text": _remaining_days_text(float(row["created_at"]) + RETENTION_SECONDS),
            "expires_soon": (float(row["created_at"]) + RETENTION_SECONDS - now_ts()) <= 86400,
            "file_count": int(row["file_count"] or 0),
            "parsable_count": int(row["parsable_count"] or 0),
            "gaps": (data.get("overview") or {}).get("gaps"),
            "topics": (data.get("overview") or {}).get("topics"),
            "partial": (data.get("overview") or {}).get("excluded", 0) > 0
                        if data else row["status"] == "partial_ready",
        })
    return {"tasks": items}


@app.get("/api/tasks/{task_id}")
async def get_task(task_id: str, session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    return _task_view(row)


@app.get("/api/tasks/{task_id}/events")
async def task_events(task_id: str, request: Request, session=Depends(auth.current_session)):
    _owned_task(task_id, session["token"])

    async def gen():
        last = None
        terminal = {"report_ready", "partial_ready", "paused_error", "failed_no_input",
                    "cancelled", "expired"}
        for _ in range(1200):
            row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
            if row is None or row["session_id"] != session["token"]:
                yield "data: " + json.dumps(
                    {"error": {"code": "not_found", "message": "任务不存在。"}},
                    ensure_ascii=False,
                ) + "\n\n"
                break
            if cleanup.is_expired(row) and row["status"] != "expired":
                cleanup.mark_expired(task_id)
                row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
            payload = json.dumps(_task_view(row), ensure_ascii=False)
            if payload != last:
                yield f"data: {payload}\n\n"
                last = payload
            if row["status"] in terminal:
                break
            if await request.is_disconnected():
                break
            await asyncio.sleep(1.0)
    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                 "Connection": "keep-alive"},
    )


@app.post("/api/tasks/{task_id}/start")
async def start_task(task_id: str, body: StartIn, request: Request,
                     session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    if row["status"] != "draft":
        if (body.idempotency_key and row["idempotency_key"]
                and body.idempotency_key == row["idempotency_key"]):
            return {"task": _task_view(row), "idempotent_replay": True}
        raise ApiError(409, "already_started", "该任务已启动，请查看任务状态或报告。")

    cred = _resolve_credentials()
    cfg = storage.get_model_config()
    if cfg is None or not int(cfg["verified"] or 0):
        raise ApiError(
            400, "key_not_verified",
            "管理员保存的 API Key 尚未通过连接测试，暂无法开始分析。"
            "请联系管理员（admin）在「系统配置」中重新测试并保存后再试。",
        )
    parsable = int(row["parsable_count"] or 0)
    if parsable == 0:
        with db() as conn:
            conn.execute(
                "UPDATE tasks SET status='failed_no_input', error_code='no_parsable', "
                "error_message=?, completed_at=?, updated_at=? WHERE id=?",
                ("未找到可解析文献（0 篇），本次任务未消耗当日额度。", now_ts(), now_ts(), task_id),
            )
        raise ApiError(
            400, "no_parsable",
            "未找到可解析文献（0 篇）。请检查文件是否为文本型 PDF；本次任务不消耗当日额度。",
            {"task_id": task_id, "parsable_count": 0},
        )
    if parsable < MIN_PARSABLE and not body.summary_only:
        raise ApiError(
            400, "min_papers",
            f"可解析文献不足 {MIN_PARSABLE} 篇：跨文献缺口识别至少需要 {MIN_PARSABLE} 篇。"
            "可返回补充文献，或选择「仅生成摘要」。",
            {"task_id": task_id, "parsable_count": parsable,
             "options": ["more_files", "summary_only"]},
        )
    if not body.confirm_cost:
        raise ApiError(
            400, "cost_not_confirmed",
            "请先确认费用预估后再开始分析。",
            {"task_id": task_id},
        )

    lim = storage.rate_limit_status(session["token"], auth.client_ip(request), now_ts())
    if lim["session_remaining"] <= 0:
        raise ApiError(
            429, "session_daily_limit",
            f"今日会话任务额度已用完（{lim['session_limit']} 次/日），剩余 0 次；"
            f"将于 {lim['reset_at_text']} 重置。",
            {"remaining": 0, "dimension": "session", "reset_at": lim["reset_at"],
             "reset_at_text": lim["reset_at_text"], "limit": lim["session_limit"]},
        )
    if lim["ip_remaining"] <= 0:
        raise ApiError(
            429, "ip_daily_limit",
            f"当前网络今日任务额度已用完（{lim['ip_limit']} 次/日），剩余 0 次；"
            f"将于 {lim['reset_at_text']} 重置。",
            {"remaining": 0, "dimension": "ip", "reset_at": lim["reset_at"],
             "reset_at_text": lim["reset_at_text"], "limit": lim["ip_limit"]},
        )

    ts = now_ts()
    with db() as conn:
        conn.execute(
            """UPDATE tasks SET status='queued', vendor=?, base_url=?, model=?,
               api_key_enc=?, key_hint=?, summary_only=?, idempotency_key=?,
               started_at=?, updated_at=?, ip=?, error_code=NULL, error_message=NULL
               WHERE id=?""",
            (cred["vendor"], cred["base_url"], cred["model"],
             storage.encrypt_secret(cred["api_key"]), cred["key_hint"],
             1 if body.summary_only else 0, body.idempotency_key,
             ts, ts, auth.client_ip(request), task_id),
        )
    event_id = storage.record_rate_event(task_id, session["token"], auth.client_ip(request), ts)
    with db() as conn:
        conn.execute("UPDATE tasks SET rate_event_id=? WHERE id=?", (event_id, task_id))

    row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
    await pipeline.manager.enqueue(task_id)
    return {"task": _task_view(row)}


@app.post("/api/tasks/{task_id}/resume")
async def resume_task(task_id: str, body: ResumeIn, request: Request,
                      session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    if row["status"] != "paused_error":
        raise ApiError(409, "not_paused", "该任务当前不在暂停状态，无需续跑。")
    vendor = body.vendor or row["vendor"] or "zhipu"
    base_url = body.base_url or row["base_url"]
    model = body.model or row["model"] or llm.default_model(vendor)
    if body.api_key and body.api_key.strip():
        cred = _resolve_credentials(vendor, base_url, model, body.api_key)
    else:
        key = storage.decrypt_secret(row["api_key_enc"] or "")
        if key:
            cred = {
                "vendor": vendor,
                "base_url": llm.resolve_base_url(vendor, base_url),
                "model": model,
                "api_key": key,
                "key_hint": key_hint(key),
            }
        else:
            cred = _resolve_credentials(vendor, base_url, model, None)
    if cred["vendor"] == "custom" and not cred["base_url"]:
        raise ApiError(400, "missing_base_url", "自定义厂商必须填写 base_url。")

    ts = now_ts()
    with db() as conn:
        conn.execute(
            """UPDATE tasks SET status='queued', vendor=?, base_url=?, model=?,
               api_key_enc=?, key_hint=?, cancel_requested=0,
               error_code=NULL, error_message=NULL, updated_at=? WHERE id=?""",
            (cred["vendor"], cred["base_url"], cred["model"],
             storage.encrypt_secret(cred["api_key"]), cred["key_hint"], ts, task_id),
        )
    row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
    await pipeline.manager.enqueue(task_id)
    return {
        "task": _task_view(row),
        "resume_note": "续跑仅处理未完成篇目，已完成摘要不会重复调用模型；新增 token 由你承担。",
    }


@app.post("/api/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    if row["status"] in ("report_ready", "partial_ready", "failed_no_input", "expired", "cancelled"):
        raise ApiError(409, "not_cancellable", "该任务当前状态不可取消。")
    if row["status"] in ("draft", "queued", "paused_error"):
        with db() as conn:
            conn.execute(
                "UPDATE tasks SET status='cancelled', cancel_requested=1, completed_at=?, updated_at=? WHERE id=?",
                (now_ts(), now_ts(), task_id),
            )
    else:
        with db() as conn:
            conn.execute(
                "UPDATE tasks SET cancel_requested=1, updated_at=? WHERE id=?",
                (now_ts(), task_id),
            )
    row = query_one("SELECT * FROM tasks WHERE id=?", (task_id,))
    return {"task": _task_view(row)}


# ---------------------------------------------------------------------------
# 报告与导出
# ---------------------------------------------------------------------------

def _report_data(row) -> dict:
    data = loads_json(row["report_json"], None)
    if not data:
        data = report.build_report(row, [], [])
    data["task_id"] = row["id"]
    data["expires_at"] = fmt_ts(float(row["created_at"]) + RETENTION_SECONDS)
    data["expires_ts"] = float(row["created_at"]) + RETENTION_SECONDS
    data["remaining_seconds"] = max(
        0, int(float(row["created_at"]) + RETENTION_SECONDS - now_ts())
    )
    data["remaining_text"] = _remaining_days_text(float(row["created_at"]) + RETENTION_SECONDS)
    return data


def _ready_report(row):
    if row["status"] not in ("report_ready", "partial_ready"):
        if row["status"] == "paused_error":
            raise ApiError(
                409, "task_paused",
                "任务暂停中，完成或续跑后才能查看报告。",
                {"task_id": row["id"], "status": row["status"]},
            )
        raise ApiError(
            409, "report_not_ready",
            "报告尚未生成，请等待分析完成。",
            {"task_id": row["id"], "status": row["status"]},
        )
    return _report_data(row)


@app.get("/api/sample-report")
async def sample_report(session=Depends(auth.current_session)):
    return report.sample_report()


@app.get("/api/tasks/{task_id}/report")
async def get_report(task_id: str, session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    return _ready_report(row)


@app.get("/api/tasks/{task_id}/export/docx")
async def export_docx(task_id: str, session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    data = _ready_report(row)
    content = await run_in_threadpool(report.build_docx, data)
    stamp = time.strftime("%Y%m%d%H%M%S")
    filename = f"文献缺口分析报告_{stamp}_{task_id[:8]}.docx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


@app.get("/api/tasks/{task_id}/export/print")
async def export_print(task_id: str, session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    data = _ready_report(row)
    return HTMLResponse(report.render_print_html(data))


@app.get("/api/tasks/{task_id}/export/pdf")
async def export_pdf(task_id: str, session=Depends(auth.current_session)):
    row = _owned_task(task_id, session["token"])
    data = _ready_report(row)
    chrome = report.find_chrome()
    print_url = f"/api/tasks/{task_id}/export/print"
    if not chrome:
        return JSONResponse({
            "fallback": "print",
            "print_url": print_url,
            "message": "本机未检测到 headless Chrome，已降级为「网页打印为 PDF」："
                       "打开打印页后选择「另存为 PDF」。",
        })
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    out_path = TMP_DIR / f"{task_id}_{uuid.uuid4().hex}.pdf"
    html_text = report.render_print_html(data)
    ok, err = await run_in_threadpool(report.html_to_pdf, html_text, out_path)
    if not ok:
        try:
            out_path.unlink(missing_ok=True)
        except Exception:
            pass
        if err == "no_chrome":
            return JSONResponse({
                "fallback": "print", "print_url": print_url,
                "message": "未检测到 headless Chrome，已降级为「网页打印为 PDF」。",
            })
        raise ApiError(
            500, "export_failed",
            "PDF 导出失败，请重试；未生成损坏文件。",
            {"fallback": "print", "print_url": print_url},
        )
    content = out_path.read_bytes()
    try:
        out_path.unlink(missing_ok=True)
    except Exception:
        pass
    stamp = time.strftime("%Y%m%d%H%M%S")
    filename = f"文献缺口分析报告_{stamp}_{task_id[:8]}.pdf"
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"},
    )


# ---------------------------------------------------------------------------
# 静态页
# ---------------------------------------------------------------------------

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/index.html", include_in_schema=False)
async def index_html():
    return FileResponse(STATIC_DIR / "index.html")
