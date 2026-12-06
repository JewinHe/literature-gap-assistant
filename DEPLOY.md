# 公网部署指南（Render）

> 目标：把「文献缺口分析工具」部署成一个公网可访问的真实环境，得到一个 `https://…onrender.com` 链接，老师/评审可直接打开使用。

## 一、前置条件

- 一个 GitHub 账号（已登录 `JewinHe`，仓库 `literature-gap-assistant` 已就绪）
- 一个 Render 账号（可在 render.com 用 GitHub 账号一键登录，无需信用卡即可用免费版）

## 二、部署步骤（约 5 分钟）

1. 打开 https://render.com → 点 **Sign up / Sign in** → 选择 **Continue with GitHub** 授权登录。
2. 登录后进入 Dashboard → 右上 **New +** → 选 **Blueprint**。
3. 在「Connect a repository」里选择 `JewinHe/literature-gap-assistant`（首次需授权 Render 访问你的 GitHub）。
4. Render 会自动读取仓库根目录的 `render.yaml`，识别出 1 个 web service（`literature-gap-assistant`）。
5. 点 **Apply / Create Resources**，等待构建（`pip install -r requirements.txt`）和部署完成。
6. 部署完成后，Dashboard 里该服务顶部会显示公网链接，形如：
   `https://literature-gap-assistant.onrender.com`
   （若该名字已被占用，Render 会自动加随机后缀，以实际显示的为准。）

## 三、验证

- 浏览器打开上面的链接 → 应出现「文献缺口分析工具」登录页。
- 用内置账号登录：`admin`（密码 `Admin123!@#`）/ `user`（`user123`）/ `demo`（`demo123`）。
- 先用 `admin` 登录，在「系统配置」里配置全局 API Key 并「保存配置」；之后 `user` / `demo` 登录即可直接上传 PDF → 开始分析 → 查看报告（无需各自填 Key）。
- 没有真实 Key 时，可先在 Render 的环境变量里临时加 `LITGAP_LLM_MOCK=1` 验证主线能跑通（验证完记得删掉或设为 0）。

## 四、免费版注意事项（如实告知）

| 事项 | 说明 |
| --- | --- |
| 冷启动 | 免费版 15 分钟无访问会休眠，下次首次打开约需 30–60 秒唤醒（属正常） |
| 数据 | 免费版磁盘为临时盘，重新部署/重启会清空上传的 PDF 与报告（本产品本就有 7 天清理，演示可接受） |
| PDF 导出 | 免费环境无 headless Chrome，点「导出 PDF」会自动降级为「网页打印为 PDF」；docx 导出正常 |
| 模型费用 | 用户自备 Key（BYOK），工具不代收费用；服务器成本由 Render 免费版承担 |

## 五、拿到链接后

把最终公网链接回填到 `06-MVP/github临时公网链接.md`（或直接告诉老师），与 GitHub 仓库链接一并提交，即为「代码仓库 + 公网可访问真实环境」双交付。

## 六、故障排查

- **构建失败**：多为依赖安装问题，进 Dashboard → 该服务 → Logs 查看 `pip install` 报错。
- **健康检查失败**：确认 `app/main.py` 的 `/api/health` 正常（本地 `python run_app.py` 自测）。
- **改了代码要更新**：仓库 `main` 分支有新的 commit 后，Render 会因 `autoDeploy: true` 自动重新部署。
