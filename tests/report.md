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
