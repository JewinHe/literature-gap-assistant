"""Test 角色独立测试：API Key 全局配置改造（admin 配置，user/demo 复用）。

覆盖验收点 A1–A4：
  A1 admin/Admin123!@#、user/user123、demo/demo123 可登录；admin 旧密码 admin123 失败。
  A2 admin POST /api/keys 保存全局配置；GET /api/keys 返回 configured=true 且 is_admin 正确。
  A3 非 admin（user/demo）POST /api/keys 与 /api/keys/test 均 403 code=admin_only。
  A4 全局配置为空时启动任务 400 code=admin_not_configured；admin 配置后 user 上传 3 篇 PDF
     并启动任务成功，任务使用的 Key 来自全局配置（而非会话 Key / 请求体 Key）。

运行（项目根目录）：
    python tests/test_apikey_global.py

环境完全自包含：临时 LITGAP_DATA_DIR、LITGAP_LLM_MOCK=1、随机 LITGAP_SECRET_KEY，
用 pymupdf 生成 3 份文本 PDF 作为上传夹具；不访问网络、不写入项目 data/。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:  # Windows 控制台/管道下避免中文输出编码错误
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 必须在 import app.* 之前设置环境变量（storage.DATA_DIR 在 import 时求值）。
DATA_DIR = tempfile.mkdtemp(prefix="litgap_apikey_test_")
os.environ["LITGAP_DATA_DIR"] = DATA_DIR
os.environ["LITGAP_LLM_MOCK"] = "1"
os.environ["LITGAP_SECRET_KEY"] = "test-secret-key-for-apikey-global-change"
os.environ["LITGAP_SECURE_COOKIES"] = "0"
os.environ["LITGAP_LLM_MOCK_SCRIPT_JSON"] = json.dumps({"delay": 0.0})

try:  # PyMuPDF 1.24+ 推荐 import pymupdf，旧版本仍是 fitz
    import pymupdf  # noqa: E402
except Exception:  # pragma: no cover
    import fitz as pymupdf  # type: ignore # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import storage  # noqa: E402
from app.main import app  # noqa: E402

GLOBAL_KEY = "sk-global-admin-configured-1234"
SESSION_BOGUS_KEY = "sk-session-bogus-should-be-ignored"
REQUEST_BODY_KEY = "sk-request-body-should-be-ignored"

RESULTS: list[tuple[str, bool, str]] = []


def check(case: str, condition: bool, detail: str = "") -> bool:
    RESULTS.append((case, bool(condition), detail))
    flag = "PASS" if condition else "FAIL"
    print(f"[{flag}] {case}" + (f" — {detail}" if detail else ""))
    return bool(condition)


def login(client: TestClient, username: str, password: str):
    return client.post("/api/auth/login", json={"username": username, "password": password})


def make_pdf(path: Path, index: int) -> None:
    """生成 1 页纯文本 PDF（ASCII，避免内置字体缺字），文字量远超 MIN_TEXT_CHARS=30。"""
    text = (
        f"Academic Paper {index}: Research on Topic {index}.\n"
        "This study investigates the core research question and its boundary conditions.\n"
        "The methods include a systematic literature review and an empirical analysis of 120 samples.\n"
        "The main conclusion is that the proposed framework improves outcomes in the target setting.\n"
        "A key limitation is that the sample is limited, and future work should validate the "
        "findings across scenarios and languages.\n"
    )
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 545, 800), text, fontsize=11)
    doc.save(str(path))
    doc.close()


def upload_three_pdfs(client: TestClient, workdir: Path) -> dict:
    files = []
    for i in range(1, 4):
        pdf_path = workdir / f"paper_{i}.pdf"
        make_pdf(pdf_path, i)
        data = pdf_path.read_bytes()
        files.append(("files", (f"paper_{i}.pdf", data, "application/pdf")))
    resp = client.post("/api/uploads", files=files)
    return resp


def session_token(username: str) -> str:
    row = storage.query_one(
        "SELECT token FROM sessions WHERE username=? ORDER BY expires_at DESC LIMIT 1",
        (username,),
    )
    return row["token"] if row else ""


def test_a1_logins(client: TestClient) -> None:
    print("\n--- A1 内置账号登录 ---")
    cases = [
        ("admin", "Admin123!@#"),
        ("user", "user123"),
        ("demo", "demo123"),
    ]
    for username, password in cases:
        resp = login(client, username, password)
        body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        check(
            f"A1 {username} 使用正确密码登录",
            resp.status_code == 200 and body.get("authenticated") is True and body.get("username") == username,
            f"HTTP {resp.status_code}, username={body.get('username')}",
        )
    resp = login(client, "admin", "admin123")
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    check(
        "A1 admin 旧密码 admin123 登录失败",
        resp.status_code == 401 and (body.get("error") or {}).get("code") == "bad_credentials",
        f"HTTP {resp.status_code}, code={(body.get('error') or {}).get('code')}",
    )


def test_a4a_not_configured(client: TestClient, workdir: Path) -> None:
    print("\n--- A4(a) 全局配置为空时启动任务 ---")
    login(client, "user", "user123")

    resp = client.get("/api/keys")
    body = resp.json()
    check(
        "A4a 配置为空时 GET /api/keys configured=false 且 is_admin=false",
        resp.status_code == 200 and body.get("configured") is False and body.get("is_admin") is False,
        f"HTTP {resp.status_code}, configured={body.get('configured')}, is_admin={body.get('is_admin')}",
    )

    up = upload_three_pdfs(client, workdir)
    up_body = up.json()
    check(
        "A4a user 上传 3 篇文本 PDF 可解析",
        up.status_code == 200 and up_body.get("parsable_count") == 3,
        f"HTTP {up.status_code}, parsable={up_body.get('parsable_count')}",
    )
    task_id = up_body.get("task_id")
    if not task_id:
        check("A4a 上传返回 task_id", False, "缺少 task_id，后续用例无法执行")
        return

    start = client.post(
        f"/api/tasks/{task_id}/start",
        json={"confirm_cost": True},
    )
    start_body = start.json()
    check(
        "A4a 全局配置为空时启动任务返回 400 code=admin_not_configured",
        start.status_code == 400
        and (start_body.get("error") or {}).get("code") == "admin_not_configured",
        f"HTTP {start.status_code}, code={(start_body.get('error') or {}).get('code')}",
    )


def test_a2_admin_saves_config(client: TestClient) -> None:
    print("\n--- A2 admin 保存全局配置 / is_admin 随账号变化 ---")
    resp = login(client, "admin", "Admin123!@#")
    check("A2 admin 登录", resp.status_code == 200, f"HTTP {resp.status_code}")

    save = client.post(
        "/api/keys",
        json={"vendor": "zhipu", "model": "glm-4-flash", "api_key": GLOBAL_KEY},
    )
    save_body = save.json()
    check(
        "A2 admin POST /api/keys 保存全局配置成功",
        save.status_code == 200
        and save_body.get("ok") is True
        and save_body.get("configured") is True,
        f"HTTP {save.status_code}, ok={save_body.get('ok')}, configured={save_body.get('configured')}",
    )

    got = client.get("/api/keys")
    got_body = got.json()
    check(
        "A2 admin GET /api/keys configured=true 且 is_admin=true",
        got.status_code == 200
        and got_body.get("configured") is True
        and got_body.get("is_admin") is True
        and got_body.get("vendor") == "zhipu"
        and got_body.get("model") == "glm-4-flash",
        f"HTTP {got.status_code}, configured={got_body.get('configured')}, "
        f"is_admin={got_body.get('is_admin')}, key_hint={got_body.get('key_hint')}",
    )
    check(
        "A2 GET /api/keys 不返回明文 Key",
        "api_key" not in got_body,
        f"keys={sorted(got_body.keys())}",
    )

    for username, password in (("user", "user123"), ("demo", "demo123")):
        login(client, username, password)
        resp = client.get("/api/keys")
        body = resp.json()
        check(
            f"A2 {username} GET /api/keys configured=true 且 is_admin=false",
            resp.status_code == 200 and body.get("configured") is True and body.get("is_admin") is False,
            f"HTTP {resp.status_code}, configured={body.get('configured')}, is_admin={body.get('is_admin')}",
        )


def test_a3_non_admin_forbidden(client: TestClient) -> None:
    print("\n--- A3 非 admin 配置接口返回 403 ---")
    for username, password in (("user", "user123"), ("demo", "demo123")):
        login(client, username, password)
        save = client.post(
            "/api/keys",
            json={"vendor": "zhipu", "model": "glm-4-flash", "api_key": "sk-non-admin"},
        )
        save_body = save.json()
        check(
            f"A3 {username} POST /api/keys 返回 403 code=admin_only",
            save.status_code == 403 and (save_body.get("error") or {}).get("code") == "admin_only",
            f"HTTP {save.status_code}, code={(save_body.get('error') or {}).get('code')}",
        )

        test = client.post(
            "/api/keys/test",
            json={"vendor": "zhipu", "model": "glm-4-flash", "api_key": "sk-non-admin"},
        )
        test_body = test.json()
        check(
            f"A3 {username} POST /api/keys/test 返回 403 code=admin_only",
            test.status_code == 403 and (test_body.get("error") or {}).get("code") == "admin_only",
            f"HTTP {test.status_code}, code={(test_body.get('error') or {}).get('code')}",
        )


def test_a4b_user_uses_global_key(client: TestClient, workdir: Path) -> None:
    print("\n--- A4(b) admin 配置后 user 启动任务使用全局 Key ---")
    login(client, "user", "user123")

    # 预置一条伪造的会话 Key，证明启动任务不读取 session_keys。
    token = session_token("user")
    with storage.db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO session_keys"
            "(session_id, vendor, base_url, model, api_key_enc, key_hint, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                token,
                "zhipu",
                "https://open.bigmodel.cn/api/paas/v4",
                "glm-4-flash",
                storage.encrypt_secret(SESSION_BOGUS_KEY),
                storage.key_hint(SESSION_BOGUS_KEY),
                storage.now_ts(),
            ),
        )

    up = upload_three_pdfs(client, workdir)
    up_body = up.json()
    check(
        "A4b user 上传 3 篇文本 PDF 可解析",
        up.status_code == 200 and up_body.get("parsable_count") == 3,
        f"HTTP {up.status_code}, parsable={up_body.get('parsable_count')}",
    )
    task_id = up_body.get("task_id")
    if not task_id:
        check("A4b 上传返回 task_id", False, "缺少 task_id，无法启动")
        return

    start = client.post(
        f"/api/tasks/{task_id}/start",
        json={
            "confirm_cost": True,
            "api_key": REQUEST_BODY_KEY,
            "vendor": "openai",
            "model": "gpt-4o-mini",
        },
    )
    start_body = start.json()
    start_status = (start_body.get("task") or {}).get("status")
    check(
        "A4b user 启动任务成功（HTTP 200，status=queued）",
        start.status_code == 200 and start_status in ("queued", "parsing", "analyzing"),
        f"HTTP {start.status_code}, status={start_status}, "
        f"error={(start_body.get('error') or {}).get('code')}",
    )

    row = storage.query_one(
        "SELECT api_key_enc, vendor, base_url, model FROM tasks WHERE id=?", (task_id,)
    )
    used_key = storage.decrypt_secret(row["api_key_enc"] or "") if row else ""
    check(
        "A4b 任务落库 Key 等于 admin 全局 Key",
        bool(row) and used_key == GLOBAL_KEY,
        f"used_key={used_key!r}, vendor={row['vendor'] if row else None}, "
        f"model={row['model'] if row else None}",
    )
    check(
        "A4b 任务不使用会话 Key / 请求体 Key",
        used_key != SESSION_BOGUS_KEY and used_key != REQUEST_BODY_KEY,
        f"used_key={used_key!r}",
    )

    # 轮询任务状态，确认 Mock 模式下确实跑起来（不要求必须跑到 report_ready）。
    seen: list[str] = []
    final_status = ""
    error_code = None
    deadline = time.time() + 30.0
    while time.time() < deadline:
        resp = client.get(f"/api/tasks/{task_id}")
        if resp.status_code != 200:
            final_status = f"HTTP {resp.status_code}"
            break
        body = resp.json()
        status = body.get("status")
        if status not in seen:
            seen.append(status)
        final_status = status
        if (body.get("error") or {}).get("code"):
            error_code = body["error"]["code"]
        if status in (
            "analyzing", "synthesizing", "report_ready", "partial_ready",
            "paused_error", "failed_no_input", "cancelled",
        ):
            break
        time.sleep(0.2)

    succeeded = final_status in ("analyzing", "synthesizing", "report_ready", "partial_ready")
    check(
        "A4b Mock 模式下任务跑通（进入 analyzing/synthesizing 或已完成，且无暂停错误）",
        succeeded and final_status != "paused_error",
        f"observed={seen}, final={final_status}, error={error_code}",
    )


def main() -> int:
    print("API Key 全局配置改造 — 独立测试")
    print(f"Python: {sys.version.split()[0]}")
    print(f"LITGAP_DATA_DIR: {DATA_DIR}")
    print(f"LITGAP_LLM_MOCK={os.environ.get('LITGAP_LLM_MOCK')}")

    workdir = Path(DATA_DIR) / "pdf_fixtures"
    workdir.mkdir(parents=True, exist_ok=True)

    with TestClient(app) as client:
        test_a1_logins(client)
        test_a4a_not_configured(client, workdir)
        test_a2_admin_saves_config(client)
        test_a3_non_admin_forbidden(client)
        test_a4b_user_uses_global_key(client, workdir)

    total = len(RESULTS)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = total - passed
    print("\n================ 汇总 ================")
    print(f"总计 {total} 项，PASS {passed}，FAIL {failed}")
    if failed:
        print("失败项：")
        for case, ok, detail in RESULTS:
            if not ok:
                print(f"  - {case} | {detail}")
    print(f"测试数据目录：{DATA_DIR}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
