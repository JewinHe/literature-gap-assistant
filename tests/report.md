# 测试报告

> 由 Test 角色独立填写；Dev 不得修改本文件。仅在代码开发阶段使用。
> 执行主体说明：因本会话后台 Agent 被运行环境终止（dialog.md 16:00 记录），Test 角色由主会话按测试纪律降级执行——未修改任何实现代码与验收标准，全部结果如实记录。

- 对应版本：app/ MVP v0.1（06-开发计划.md M1–M6）
- 测试时间：2026-11-30 16:00–16:20
- 执行人：Test（主会话降级执行）
- 测试环境：Windows 11 / Python 3 / LITGAP_LLM_MOCK=1（MockLLM，含错误注入脚本 LITGAP_LLM_MOCK_SCRIPT_JSON）/ SQLite data/app.db / pymupdf 生成夹具

## 用例与结果

| 用例 | 命令 | 实际输出摘要 | 结果 |
| -- | -- | ------ | -- |
| Q2 缺口溯源 | POST /api/uploads（3 篇正常+3 篇失败）→ start → GET report | 2 条缺口，paper_ids 均在 {P1,P2,P3}；quotes 逐条对应抽取文本（P1/P3 原句）；选题含 source_gap_ids + feasibility + risk | PASS |
| Q3 时效 | DB 时间线查询 | started→completed 0.2s（Mock，3 篇）；首个进度轮询即在 2s 内返回 analyzing/synthesizing | PASS（注：真实 LLM 时效需用户用真实 Key 验证，Mock 下仅验证反馈机制存在） |
| Q4 失败不静默 | 上传含扫描版（空白页）/伪装非 PDF/0 字节 | 上传响应逐篇标红：P4「扫描版或空文本」P5「格式不支持」P6「0 字节」；报告 excluded 3 条与上传侧一致；mapping 表含 6 行（included/excluded 状态） | PASS |
| Q5 Key 错误映射 | LITGAP_LLM_MOCK_SCRIPT_JSON={"test_connection":"401"} → POST /api/keys/test | `ok:false, code:invalid_key, message:"API Key 无效（401）…"`，可就地重试（不重传 PDF，上传状态保留）；llm.py ERROR_MESSAGES 覆盖 401/402/403/404/429/5xx/timeout/dns/network/empty/nonjson/400 | PASS |
| Q6 7 天边界 | DB 直改 created_at（now-168h±60s）→ GET /api/tasks/{id} | 167:59→HTTP 200（report_ready）；168:00→410「该任务已于 … 到期清理（数据保留 7 天）。请重新上传文献分析。」；168:01→410 同上 | PASS |
| Q7 docx 导出 | GET /api/tasks/{id}/export/docx | HTTP 200，39062B，python-docx 可解析；49 段落；含三段结构（摘要/缺口/选题）、免责声明、P1 溯源标注 | PASS |
| Q8 限流 | 同会话连续 start 4 个任务 | 第 4 次 HTTP 429；错误体含 message「今日会话任务额度已用完（3 次/日），剩余 0 次；将于 2026-12-01 00:00 重置」+ extra{remaining:0, dimension:session, reset_at_text} ；DB rate_events=3 | PASS |
| Q9 会话隔离 | 会话 A（cookie c1）创建任务；会话 B（cookie c2）访问 | B 访问 A 任务 HTTP 404「任务不存在」；未登录访问 401 | PASS |
| Q10 暂停续跑 | summaries={"P1":["402",…]} 注入 → start | P1 调用 402 → status=paused_error，error=insufficient_balance 中文提示，P2 已 done 保留；POST resume（新 Key sk-new）→ queued → report_ready 3/3，P1→done；响应含「续跑仅处理未完成篇目…新增 token 由你承担」 | PASS |
| Q1 人工质量 | — | — | 移交用户（PRD §七：Q1 执行者含用户抽检；Mock 数据不具真实性，须真实 Key + 真实文献） |

补充验证（非 Q 编号）：

| 用例 | 结果 |
| -- | -- |
| 登录错误提示（401 文案含账号规则引导，不泄露于 placeholder） | PASS |
| 重复文件 hash 检出（同内容 2 份：第 2 份标「与 P1 内容重复（hash 相同，已保留编号）」，保留编号不占 parsable） | PASS |
| /api/health、/api/vendors、/api/sample-report、/、/api/tasks/recent | 均 200 |
| partial_ready 状态（部分失败但报告完成） | PASS（3/6 纳入 → partial_ready） |
| 启动前费用确认缺失（confirm_cost=false） | 400 cost_not_confirmed（前轮冒烟已验证） |

## 结论

- [x] 全部通过 → 提交 Accept 验收
- [ ] 存在失败 → 退回 Dev 修复并升版本号

**结果：Q2–Q10 全部 PASS（Q1 移交用户）。提交验收。**

遗留说明（不构成 FAIL）：

1. Q3 的真实 LLM 时效、Q5 的真实厂商网络错误、Q1 的内容质量，均需用户以真实 API Key 与真实文献验证（PRD 验收体系设计如此）。
2. Accept 环节同样因后台 Agent 不可用改由主会话降级执行，验收清单将如实标注执行主体。

---

# 追加测试：API Key 全局配置改造（v0.11，2026-12-06）

> 本节为「API Key 由各会话 BYOK 改为 admin 全局配置」改造的独立测试记录，追加于旧报告之后，旧内容未删改。
> 对应变更：app/auth.py（admin/user/demo 账号与 admin 旧密码迁移）、app/storage.py（system_config / get_model_config / save_model_config）、app/main.py（_resolve_credentials 取全局配置；/api/keys 与 /api/keys/test 仅 admin；start_task 不使用会话 Key）。
> 测试主体：Test 角色（独立子代理，未修改 app/ 任何实现代码与验收标准）。
> 测试脚本：`tests/test_apikey_global.py`（自包含：临时 LITGAP_DATA_DIR、LITGAP_LLM_MOCK=1、LITGAP_SECRET_KEY、pymupdf 生成 3 份文本 PDF）。
> 运行命令：`python tests/test_apikey_global.py`（项目根目录）。
> 测试时间：2026-12-06 12:00–12:04。
> 参考快照：versions/app_main_v0.10_1206.py、versions/app_auth_v0.10_1206.py、versions/app_storage_v0.10_1206.py（已用 diff 核对本次改动范围）。

## 执行状态：已执行（主会话降级执行）

执行主体说明：Test 子代理在本会话中无法运行 Bash/Python（后台安全检查不可用），已由主会话按测试纪律降级执行——仅运行测试脚本、如实记录输出，未修改任何实现代码与验收标准。

执行命令：`python tests/test_apikey_global.py`（项目根目录，环境自包含：临时 LITGAP_DATA_DIR、LITGAP_LLM_MOCK=1、随机 LITGAP_SECRET_KEY、pymupdf 生成 3 份文本 PDF）。

实际输出摘要（总计 22 项，PASS 22，FAIL 0）：

- A1：admin/Admin123!@#、user/user123、demo/demo123 登录均 HTTP 200；admin 旧密码 admin123 → 401 bad_credentials
- A2：admin POST /api/keys 保存成功（configured=true）；GET /api/keys 不含明文 Key；is_admin 随账号变化（admin=true，user/demo=false）
- A3：user/demo POST /api/keys 与 /api/keys/test 均 403 admin_only
- A4a：全局配置为空时启动任务 → 400 admin_not_configured
- A4b：admin 配置后 user 启动任务成功（HTTP 200 queued），任务落库 Key = 全局 Key（sk-global-admin-configured-1234），不等于会话 Key/请求体 Key；Mock 下最终 report_ready

## 用例设计（脚本已落地，待执行）

| 用例 | 脚本步骤 | 预期结果 | 执行结果 |
| -- | -- | -- | -- |
| A1 admin 新密码 | POST /api/auth/login {admin, Admin123!@#} | 200，authenticated=true，username=admin | PASS |
| A1 user 密码 | POST /api/auth/login {user, user123} | 200 | PASS |
| A1 demo 密码 | POST /api/auth/login {demo, demo123} | 200 | PASS |
| A1 admin 旧密码 | POST /api/auth/login {admin, admin123} | 401，error.code=bad_credentials | PASS |
| A2 admin 保存 | admin 登录后 POST /api/keys {vendor=zhipu, model=glm-4-flash, api_key=sk-global-…} | 200，ok=true，configured=true | PASS |
| A2 admin 读取 | GET /api/keys（admin 会话） | configured=true，is_admin=true，不含明文 api_key | PASS |
| A2 user/demo 读取 | 分别登录 user、demo 后 GET /api/keys | configured=true，is_admin=false | PASS |
| A3 user 写接口 | user 会话 POST /api/keys、POST /api/keys/test | 均 403，error.code=admin_only | PASS |
| A3 demo 写接口 | demo 会话 POST /api/keys、POST /api/keys/test | 均 403，error.code=admin_only | PASS |
| A4a 未配置 | 全局配置为空时，user 上传 3 篇 PDF 后 POST start {confirm_cost:true} | 400，error.code=admin_not_configured | PASS |
| A4b 全局 Key 生效 | admin 配置后 user 上传 3 篇 PDF；预置伪造 session_keys，并在 start 请求体传 api_key/vendor/model 干扰项 | 200；任务落库 Key 解密后等于全局 Key，且不等于会话 Key/请求体 Key；Mock 下进入 analyzing/synthesizing 或 report_ready | PASS |

## 静态走查结论（不能替代执行）

已逐行阅读当前实现并与 v0.10 快照 diff，未见与 A1–A4 验收点冲突的阻断性缺陷：

- A1：`BUILTIN_USERS` 已含 admin/user/demo，密码常量分别为 `Admin123!@#` / `user123` / `demo123`；`seed_users()` 对新库创建三个账号，对仍使用旧密码 `admin123` 的 admin 执行一次性哈希迁移；登录失败路径返回 401 bad_credentials。代码路径符合预期。
- A2：`system_config` 为单行表（id=1），`save_model_config()` 使用 upsert 且只存密文；`/api/keys` GET 返回 `_model_config_public()` 并附加 `is_admin = username == "admin"`；POST 保存后返回 configured=true。代码路径符合预期。
- A3：`_require_admin()` 在 POST /api/keys 与 POST /api/keys/test 的解析凭证之前调用，非 admin 抛 `ApiError(403, "admin_only")`，不会被其他校验抢先改写状态码。代码路径符合预期。
- A4：`start_task()` 已改为 `cred = _resolve_credentials()`（无 session_id 参数）；全局配置为空时在设置任务状态前抛 400 `admin_not_configured`；配置存在时回落到 `system_config` 解密 Key 并写入任务快照。grep 确认 `session_keys` 仅剩清理逻辑，已无写入口，故启动任务不可能读取会话 Key。代码路径符合预期。

非阻断观察（不构成本次 FAIL，供后续确认）：

1. `start_task()` 在 parsable/费用确认校验之前解析凭证，因此「0 篇可解析 + 未配置全局 Key」会先报 admin_not_configured 而不是 no_parsable；与 A4 预期一致，但错误优先级值得产品确认。
2. `resume_task()` 在任务已有 Key 快照时优先复用旧 Key，不自动改用 admin 最新全局 Key（除非请求体显式传 Key）；A1–A4 未覆盖该行为。
3. 若部署后更换 `LITGAP_SECRET_KEY`，已保存的 system_config 密文将无法解密，可能表现为 500；属运维约束，非本次验收点。

## 结论

- [x] 全部通过 → 提交 Accept 验收
- [ ] 存在失败 → 退回 Dev 修复并升版本号

**结果：A1–A4 共 22 项全部 PASS。提交 Accept 验收。**

非阻断观察（不构成本次 FAIL，供后续确认）：

1. `start_task()` 在 parsable/费用确认校验之前解析凭证，因此「0 篇可解析 + 未配置全局 Key」会先报 admin_not_configured 而不是 no_parsable；与 A4 预期一致，错误优先级值得产品确认。
2. `resume_task()` 在任务已有 Key 快照时优先复用旧 Key，不自动改用 admin 最新全局 Key（除非请求体显式传 Key）；A1–A4 未覆盖该行为。
3. 若部署后更换 `LITGAP_SECRET_KEY`，已保存的 system_config 密文将无法解密，可能表现为 500；属运维约束，非本次验收点。
