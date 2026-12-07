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
   | `LITGAP_LLM_VENDOR` | 厂商，如 `zhipu` / `deepseek` / `openai` / `custom` |
   | `LITGAP_LLM_API_KEY` | 你的真实 API Key |
   | `LITGAP_LLM_BASE_URL`（可选） | 自定义厂商时填 base_url，如 `https://your-host/v1` |
   | `LITGAP_LLM_MODEL`（可选） | 模型名，如 `glm-4-flash`（不填用厂商默认模型） |
   | `LITGAP_LLM_MOCK`（可选） | `1`（无真实 Key 时演示主线用，验证完可删） |

   > 前四个环境变量用于**持久化全局 Key 配置**（解决免费版临时盘重启丢 Key 的问题）：应用启动时会自动读取并写入全局配置、标记为「已通过测试」。设了它们，就不必每次重启后让 admin 重新在页面里配 Key。

6. 点 **Create Web Service**，等待构建（`pip install`）与部署完成。
7. 部署完成后，Dashboard 该服务顶部显示公网链接，形如：
   `https://literature-gap-assistant.onrender.com`
   （若名字被占用，Render 会自动加随机后缀，以实际显示的为准。）

> 注：仓库里的 `render.yaml` 是 Blueprint 的配置文件，仅作参考；免费部署用上面第 2–6 步的 Web Service 手动配置即可。

## 三、验证

- 浏览器打开上面的链接 → 出现「文献缺口分析工具」登录页。
- 账号：`admin`（`Admin123!@#`，管理员）/ `user`（`user123`）/ `demo`（`demo123`）。
- **推荐（重启不丢）**：用第 5 步的 `LITGAP_LLM_VENDOR` / `LITGAP_LLM_API_KEY` 等环境变量配置 Key，`user` / `demo` 登录直接上传 PDF → 开始分析 → 查看报告（无需各自填 Key）。
- **可选（重启会丢）**：用 `admin` 登录在「系统配置」里配置 Key（保存前自动测试连接）；这种方式配置的 Key 在重启/重新部署后会被清空。
- 无真实 Key 时，用 `LITGAP_LLM_MOCK=1` 验证主线能跑通。

## 四、免费版休眠与数据说明（如实告知）

### 4.1 休眠（冷启动）

- 免费版 **15 分钟无人访问 → 服务自动休眠**（spin down），实例被停止。
- 之后**首次访问触发「冷启动」**，通常 **30–60 秒**（偶发 1–2 分钟）才能唤醒，期间页面会一直转圈/空白，**不是故障**。

### 4.2 临时磁盘（数据会丢）

免费版文件系统是**临时的**，`data/`（SQLite 数据库）就放在上面，**重新部署 / 重启后会被清空**：

| 数据 | 命运 |
| --- | --- |
| 全局 API Key（`system_config` 表） | 若用**环境变量**（`LITGAP_LLM_API_KEY` 等）配置则**不丢**；若用 admin 页面「保存配置」则重新部署/重启后**丢失** |
| 上传的 PDF、任务、报告 | 丢失（产品本就有 7 天清理，影响小） |
| 内置账号 admin / user / demo | 不丢（启动时自动重建） |

> 提示：每次向 GitHub `main` 分支 push 都会触发 Render **Auto-Deploy → 重新部署 → 临时盘清空**。因此**建议用环境变量配置 Key**（见第 5 步），这样重新部署后 Key 仍在，无需手动重配。

### 4.3 免费额度

免费版每月有免费实例小时额度（约 750 小时）。正常一个 demo 用不满；若超额，服务会被暂停到下月初。

### 4.4 其他

- **PDF 导出**：免费环境无 headless Chrome，点「导出 PDF」自动降级为「网页打印为 PDF」；docx 导出正常。
- **模型费用**：API Key 由 admin 统一配置；服务器成本由 Render 免费版承担。

### 4.5 演示建议

1. **演示前 5 分钟自己先访问一次**，把它唤醒，并确认 Key 还在。
2. 演示当天用 `admin` 登录把 Key「保存配置」一次，保证当天可用。
3. 若老师看到「管理员尚未配置 API Key」，即临时盘被清过，让 admin 重新配一次即可。
4. 要长期稳定、不丢 Key、不冷启动，可加 Render 付费**持久化磁盘**或升级付费实例；作业演示用免费版 + 上述预热即可。

## 五、当前部署地址（已上线）

**公网可访问地址：https://literature-gap-assistant.onrender.com/**

> 已完成部署并回填到 `06-MVP/github临时公网链接.md` 与 README，与 GitHub 仓库链接一并提交，即为「代码仓库 + 公网可访问真实环境」双交付。

## 六、故障排查

- **构建失败**：进 Dashboard → 该服务 → Logs 查看 `pip install` 报错。
- **健康检查失败**：确认 `app/main.py` 的 `/api/health` 正常（本地 `python run_app.py` 自测）。
- **改了代码要更新**：Web Service 默认开启 Auto-Deploy，`main` 分支有新的 commit 后会自动重新部署。
