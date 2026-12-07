# 缺口挖掘助手（文献缺口分析工具）

> 面向研究生的网页版 AI 工具：批量上传学术论文 PDF → AI 识别研究缺口 → 产出候选研究选题报告。
> 作业「缺口挖掘助手」六阶段完整交付（需求 → 形态 → 竞品 → PRD → 原型 → MVP）。

## 一句话

上传 ≤20 篇中英文学术论文 PDF，AI 三步分析（逐篇结构化摘要 → 跨文献缺口识别 → 选题推导），产出可溯源、可回看、可导出 docx/pdf 的选题建议报告。免费，模型费用由管理员配置的 API Key 承担。

## 交付物索引

| 阶段 | 交付物 | 文件 |
| --- | --- | --- |
| 一 | 需求确认清单 | `01-需求确认清单.md` |
| 二 | 产品形态说明书 | `02-产品形态说明书.md` |
| 三 | 竞品分析报告 | `03-竞品分析报告.md` |
| 四 | PRD（含变更记录） | `04-PRD.md` |
| 五 | 原型 + 试用记录 | `prototype.html`、`05-试用脚本.md` |
| 六 | MVP + 测试与验收 | `app/`、`tests/report.md`、`06-开发计划.md` |
| 过程 | 关键对话记录 / 决策台账 | `dialog.md`、`CHANGELOG.md` |

## 快速运行 MVP

```bash
pip install -r requirements.txt
python run_app.py            # http://localhost:8000
```

测试账号 `admin`（密码 `Admin123!@#`）/ `user`（`user123`）/ `demo`（`demo123`）。全局 API Key 有两种配置方式：① **环境变量**（持久、重启不丢）：`LITGAP_LLM_VENDOR` / `LITGAP_LLM_API_KEY` / `LITGAP_LLM_BASE_URL`（可选）/ `LITGAP_LLM_MODEL`（可选）② admin 登录后在「系统配置」配置并保存（重启后丢失）。无真实 Key 时用 `LITGAP_LLM_MOCK=1` 端到端演示。

## 公网访问

已部署到 Render（免费 Web Service），公网可访问地址：**https://literature-gap-assistant.onrender.com/**

- 老师/评审可直接打开使用；测试账号见上（`admin` 配置全局 API Key，`user` / `demo` 直接使用）。
- 部署步骤见 [DEPLOY.md](DEPLOY.md)。

> **免费版休眠与数据说明**：免费版 15 分钟无访问会休眠，首次打开需 30–60 秒冷启动唤醒（正常）；磁盘为临时盘，重新部署/重启会清空 admin 配置的 API Key 与上传数据（内置账号不丢）。详见 [DEPLOY.md](DEPLOY.md) 第四节。

## 工作纪律

本项目遵循 `CLAUDE.md` 四条纪律：决策留痕（`dialog.md`）、纯文件版本管理（`versions/` + `CHANGELOG.md`）、代码开发三权分立（Dev/Test/Accept）、范围纪律。所有决策与迭代均有据可查。
