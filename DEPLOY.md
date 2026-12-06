# 公网部署指南（Render，免费 Web Service）

> 目标：把「文献缺口分析工具」部署成一个公网可访问的真实环境，得到一个 `https://…onrender.com` 链接，老师/评审可直接打开使用。
> 说明：使用 Render 免费的 **Web Service** 方式（**不要用 Blueprint，Blueprint 是收费功能**）。

## 一、前置条件

- 一个 GitHub 账号（已登录 `JewinHe`，仓库 `literature-gap-assistant` 已就绪）
- 一个 Render 账号（在 render.com 用 GitHub 账号一键登录，免费版无需信用卡）

## 二、部署步骤（免费 Web Service，约 5 分钟）

1. 打开 https://render.com → **Sign in** → 选 **Continue with GitHub** 授权登录。
2. 进入 Dashboard → 右上 **New +** → 选 **Web Service**（**不是 Blueprint**）。
3. 在「Connect a repository」里选 `JewinHe/literature-gap-assistant`（首次需授权 Render 访问你的 GitHub）。
4. 手动填写服务配置：

   | 项 | 值 |
   | --- | --- |
   | Name | `literature-gap-assistant`（可改） |
   | Runtime | Python 3（Render 自动识别） |
   | Build Command | `pip install -r requirements.txt` |
   | Start Command | `uvicorn app.main:app --host 0.0.0.0 --port $PORT` |
   | Instance Type | **Free** |

5. 展开 **Advanced → Environment Variables**，添加（Add Environment Variable）：

   | Key | Value |
   | --- | --- |
   | `LITGAP_SECRET_KEY` | 任意长随机字符串（用于加密保存 API Key） |
   | `LITGAP_LLM_MOCK`（可选） | `1`（无真实 Key 时演示主线用，验证完可删） |

6. 点 **Create Web Service**，等待构建（`pip install`）与部署完成。
7. 部署完成后，Dashboard 该服务顶部显示公网链接，形如：
   `https://literature-gap-assistant.onrender.com`
   （若名字被占用，Render 会自动加随机后缀，以实际显示的为准。）

> 注：仓库里的 `render.yaml` 是 Blueprint 的配置文件，仅作参考；免费部署用上面第 2–6 步的 Web Service 手动配置即可。

## 三、验证

- 浏览器打开上面的链接 → 出现「文献缺口分析工具」登录页。
- 账号：`admin`（`Admin123!@#`，管理员）/ `user`（`user123`）/ `demo`（`demo123`）。
- 先 `admin` 登录 → 「系统配置」里配置全局 API Key 并「保存配置」（保存前会自动测试连接，通过才落库）；之后 `user` / `demo` 登录直接上传 PDF → 开始分析 → 查看报告（无需各自填 Key）。
- 无真实 Key 时，用 `LITGAP_LLM_MOCK=1` 验证主线能跑通。

## 四、免费版注意事项（如实告知）

| 事项 | 说明 |
| --- | --- |
| 冷启动 | 免费版 15 分钟无访问会休眠，下次首次打开约需 30–60 秒唤醒（正常） |
| 数据 | 免费版磁盘为临时盘，重新部署/重启会清空上传的 PDF 与报告（本产品本就有 7 天清理） |
| PDF 导出 | 免费环境无 headless Chrome，点「导出 PDF」自动降级为「网页打印为 PDF」；docx 导出正常 |
| 模型费用 | API Key 由 admin 统一配置；服务器成本由 Render 免费版承担 |

## 五、当前部署地址（已上线）

**公网可访问地址：https://literature-gap-assistant.onrender.com/**

> 已完成部署并回填到 `06-MVP/github临时公网链接.md` 与 README，与 GitHub 仓库链接一并提交，即为「代码仓库 + 公网可访问真实环境」双交付。

## 六、故障排查

- **构建失败**：进 Dashboard → 该服务 → Logs 查看 `pip install` 报错。
- **健康检查失败**：确认 `app/main.py` 的 `/api/health` 正常（本地 `python run_app.py` 自测）。
- **改了代码要更新**：Web Service 默认开启 Auto-Deploy，`main` 分支有新的 commit 后会自动重新部署。
