---
title: Muse 注册辅助
emoji: 🎭
colorFrom: indigo
colorTo: pink
sdk: docker
app_port: 7860
---

# Muse 注册辅助

> Hugging Face Space / Render 部署说明：容器使用 `Dockerfile` 监听 `7860` 端口；仅需注入两个运行时密钥 `LEXMOUNT_API_KEY` 与 `LEXMOUNT_PROJECT_ID`（Lexmount `.com` 读写 Key 及同项目 ID），其余默认值已在 Dockerfile 中预设。

帮助用户用**自己的邮箱**完成 Muse（`https://muse.ai`）网页版注册：后端用独立浏览器环境触发邮件验证码，用户手动回填验证码，后端将验证码提交给 Muse 完成邮箱验证。

## 安全边界（设计约束）

- 只接触**用户邮箱地址**与**用户手动回填的验证码**；没有密码输入框、不存储邮箱密码、不接入 OAuth 凭证。
- 所有会话状态仅保存在内存，进程重启即清空；无数据库。
- 后端**不调用任何邀请码兑换接口**，不自动套用运营方邀请码，不替用户做兑换决定。
- 不代填生日、信用卡、年龄验证等敏感信息；如 Muse 在这些步骤要求额外操作，需由用户自行在 Muse 官方页面完成。
- 验证码在 `POST /api/verify` 使用后立即从内存清除。

## 文件结构

| 文件 | 说明 |
| --- | --- |
| `main.py` | FastAPI 应用、席位池管理、内存会话、日志缓冲、超时看门狗、API 端点与静态页面托管 |
| `browser_worker.py` | 本机/云端浏览器后端、Playwright 自动化、可配置选择器、挂起/唤醒机制、异常分类 |
| `index.html` | 单文件深色前端（内联 CSS + JS，无外部 CDN） |
| `requirements.txt` | Python 依赖 |
| `.env.example` | 配置项样例（复制为 `.env` 使用） |

## 部署步骤

### 1. 安装 Python 依赖与 Chromium

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

Linux 服务器如缺少系统依赖，先执行 `playwright install-deps chromium`。

云端浏览器模式**无需下载本地 Chromium**（`playwright install chromium` 可跳过），只需 `pip install -r requirements.txt`，并在使用 Lexmount 时额外执行 `pip install lexmount`。

### 2. 配置环境变量

```bash
cp .env.example .env
```

按需编辑 `.env`：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `BROWSER_PROVIDER` | `local` | 浏览器后端：`local` / `browseruse` / `lexmount` |
| `BROWSER_AUTO_FALLBACK` | `true` | `local` 模式探测到 `muse.ai` 不可达时，自动降级到已配置凭证的云端浏览器 |
| `BROWSER_FALLBACK_PROVIDER` | 空 | 指定降级目标（`browseruse` / `lexmount`）；留空则按凭证自动选择，优先 Browser Use |
| `PROXY_URL` | 空 | 可选代理地址，如 `http://127.0.0.1:7890` 或 `socks5://user:pass@host:port`；仅 `local` 模式生效 |
| `BROWSER_USE_API_KEY` | 空 | `browseruse` 模式必填；[获取地址](https://cloud.browser-use.com/settings?tab=api-keys) |
| `BROWSER_USE_PROXY_COUNTRY` | `us` | 云端浏览器出口国家，需位于 Muse 开放地区（如 `us` / `ca` / `jp`） |
| `BROWSER_USE_TIMEOUT_MINUTES` | `15` | 云端会话自动停止时间（分钟），须大于 `SESSION_TIMEOUT_SECONDS / 60` |
| `LEXMOUNT_API_KEY` / `LEXMOUNT_PROJECT_ID` | 空 | `lexmount` 模式必填 |
| `LEXMOUNT_BASE_URL` | `https://api.lexmount.com` | 海外环境用 `.com`，国内环境用 `https://api.lexmount.cn` |
| `LEXMOUNT_OFFICIAL_PROXY` | `true` | 使用 Lexmount 官方代理出口（需账户有代理流量额度） |
| `SEAT_COUNT` | `3` | 席位（独立 BrowserContext）数量 |
| `SESSION_TIMEOUT_SECONDS` | `600` | 会话超时（秒），超时未回填验证码则清理上下文并释放席位 |
| `MUSE_REGISTER_URL` | `https://muse.ai` | Muse 网页版注册入口（`/join` 现为下载落地页，程序可自动引导到网页版） |
| `MUSE_EMAIL_SELECTOR` 等 | 空 | 覆盖内置 CSS 选择器以适配 Muse 页面改版 |
| `MUSE_PAGE_TIMEOUT_MS` | `90000` | 页面 `load` + hydration 等待超时（毫秒），慢网络下请勿调低 |
| `MUSE_HEADLESS` | `true` | 调试时可设为 `false` 观察浏览器行为 |
| `MUSE_CHROMIUM_EXECUTABLE` | 空 | 可选：指定已有 Chromium/Chrome 可执行文件绝对路径，留空则使用 Playwright 自带浏览器 |

系统环境变量优先级高于 `.env`。

### 3. 启动服务

```bash
uvicorn main:app --host 127.0.0.1 --port 8000
```

浏览器打开 `http://127.0.0.1:8000/`（服务同时托管 `index.html`）。若从本地文件直接打开 `index.html`，需保证 `CONFIG.API_BASE` 指向可访问的后端地址，且后端已开启 CORS（默认允许）。

生产环境建议置于 Nginx 反向代理之后并启用 HTTPS；不要将服务暴露到公网而不加访问控制。

## 自动降级：本地 503 → 云端浏览器

`BROWSER_PROVIDER=local` 且 `BROWSER_AUTO_FALLBACK=true`（默认）时，只要 `.env` 中填好了任一云端凭证，服务会在以下时机自动完成切换，无需手动改 `BROWSER_PROVIDER` 或重启：

1. **服务启动时**：本机出口探测失败 → 立即降级到云端并写入日志；
2. **提交注册前**：本地探测失败（原本会返回 503）→ 先尝试降级，降级成功则继续注册；
3. **点击页面「Muse 可达 / 不可达」标签**（`GET /api/diagnostics`）→ 触发重测与降级。

切换规则：

- 目标按 `BROWSER_FALLBACK_PROVIDER` 指定，未指定时优先 `browseruse`（有 `BROWSER_USE_API_KEY`），其次 `lexmount`（有 `LEXMOUNT_API_KEY` + `LEXMOUNT_PROJECT_ID`）；
- 切换前会探测云厂商 API 与凭证，**探测不通过则不切换**，仍按原逻辑返回 503；
- 仅在没有进行中会话时切换，避免中断已挂起等验证码的用户；
- 切换成功后前端「后端」标签显示 `Browser Use · 自动降级` 或 `Lexmount · 自动降级`，`/api/seats` 的 `fallback_active` 为 `true`；
- 停用自动降级：设置 `BROWSER_AUTO_FALLBACK=false`。

## 云端浏览器模式（本机无法直连 Muse 时推荐）

云端浏览器运行在目标地区，可绕开本机网络出口限制。两种模式都通过 Playwright `connect_over_cdp()` 连接，**每个席位对应一个独立的云端浏览器会话**，会话挂起/唤醒与超时清理逻辑完全复用。

### 方案 A：Browser Use Cloud

```bash
# .env
BROWSER_PROVIDER=browseruse
BROWSER_USE_API_KEY=你的_full_access_key
BROWSER_USE_PROXY_COUNTRY=us
BROWSER_USE_TIMEOUT_MINUTES=15
```

实现细节：创建会话调用 `POST {BROWSER_USE_API_BASE}/api/v4/browsers`，头 `X-Browser-Use-API-Key`，请求体 `{"proxyCountryCode": "us", "timeout": 15}`，返回 `id` 与 `cdpUrl`；释放时调用 `PATCH /api/v4/browsers/{id}`、`{"action": "stop"}` 停止计费（仅断开 CDP 不会停止云端会话）。若使用受限密钥导致响应中没有 `cdpUrl`，需先签发一次性 access token。

### 方案 B：Lexmount 云浏览器

```bash
pip install lexmount
# .env
BROWSER_PROVIDER=lexmount
LEXMOUNT_API_KEY=你的_key
LEXMOUNT_PROJECT_ID=你的_project_id
LEXMOUNT_BASE_URL=https://api.lexmount.com   # 国内环境改为 https://api.lexmount.cn
LEXMOUNT_OFFICIAL_PROXY=true
```

实现细节：通过 `lexmount` Python SDK 的 `client.sessions.create(browser_mode="normal", official_proxy=True)` 创建会话，取 `session.connect_url` 连接 CDP，结束时调用 `session.close()` 释放会话。

> 凭证与 CDP URL 均不打印到日志；`GET /api/diagnostics` 在云端模式下只探测云厂商 API 与凭证是否有效，不会在探测阶段创建付费会话。

## API 接口

| 方法与路径 | 请求体 | 响应 |
| --- | --- | --- |
| `POST /api/register` | `{"email": "user@gmail.com"}` | `{"session_id": "...", "seat_id": 1}` |
| `POST /api/verify` | `{"session_id": "...", "code": "123456"}` | `{"session_id": "...", "seat_id": 1, "status": "completed", "success": true, "message": "...", "redeem_notice": "..."}` |
| `GET /api/seats` | — | 所有席位状态（状态、邮箱、开始时间、耗时、最近异常）+ 最近 30 条日志 |
| `GET /api/session/{session_id}` | — | 会话进度、剩余超时时间、完成后的兑换提示 |
| `GET /api/diagnostics` | — | 探测当前后端（本地探测 Muse / 云端探测厂商 API），必要时触发自动降级，返回 `reachable` / `browser_provider` / `fallback_active` / `detail` |

## 会话挂起 / 唤醒机制

1. `POST /api/register` 分配空闲席位，创建独立 `BrowserContext`，访问注册页，填入邮箱并点击 Continue。
2. 检测到验证码输入页后，席位进入 `waiting_code`，会话在 `asyncio.Event` 上挂起（带剩余超时时间的 `wait_for`）。
3. `POST /api/verify` 写入验证码并 `set()` 事件唤醒会话，浏览器回填验证码并提交，等待页面结果。
4. 成功或失败都会关闭 `BrowserContext`、清理内存中的验证码并释放席位；超时由会话自身 `wait_for` 与后台看门狗双重兜底。
5. 若代理连接失败（如 `ERR_PROXY_CONNECTION_FAILED`），席位标记为 `error` 并立即释放，可继续承接后续任务。

## 常见问题

**`会话已结束：Page.goto: net::ERR_TIMED_OUT at https://muse.ai/join`**

这是网络出口问题，不是注册流程错误：浏览器无法建立到 `muse.ai` 的连接。可先访问 `GET /api/diagnostics` 或点击页面顶部的「Muse 可达 / 不可达」标签查看探测结果，并按以下顺序排查：

1. 方案一：在 `.env` 中配置可用的代理（需能访问 Muse 且位于 Muse 开放地区），例如 `PROXY_URL=http://127.0.0.1:7890` 或 `PROXY_URL=socks5://127.0.0.1:1080`，然后**重启服务**（代理在启动时读取）。
2. 方案二（无需本机代理、无需手动切换）：保持 `BROWSER_PROVIDER=local`，在 `.env` 中填入 `BROWSER_USE_API_KEY`（或 `LEXMOUNT_API_KEY` + `LEXMOUNT_PROJECT_ID`），重启服务后会自动降级到云端；也可直接设置 `BROWSER_PROVIDER=browseruse` / `lexmount`。
3. 重启后日志应出现「连通性检测通过」或「自动降级：…已切换至 …」，页面顶部显示「可达」，再提交邮箱。
4. 若本机模式仍然超时，确认代理软件已开启、系统代理端口与 `PROXY_URL` 一致，且代理未拦截 Chromium 的 TLS 连接。

`ERR_PROXY_CONNECTION_FAILED` 表示代理本身连不上（检查 `PROXY_URL`）；`ERR_TIMED_OUT` 表示目标站点连不上（检查出口网络 / 代理节点地区）。两种情况下席位都会标记为「异常」并立即释放，不会卡死席位池。

服务在提交注册前会先做一次连通性探测（结果缓存 30 秒），不可达时直接返回 `503` 并给出配置提示，不会占用席位或启动无意义的浏览器等待；点击页面「Muse 可达 / 不可达」标签可立即重新探测。

## 页面适配说明

Muse 前端可能调整 DOM 结构。若日志中出现「未找到邮箱输入框 / Continue 按钮 / 验证码输入框」，可用浏览器开发者工具检查注册页元素，然后在 `.env` 中设置对应 CSS 选择器（如 `MUSE_EMAIL_SELECTOR=input[name="email"]`），重启服务即可。

当前默认选择器面向 Muse 网页版的 `Mobile number or email` → `Continue` → `Enter your code` → `Next` 流程，兼容单输入框与 6 位分格 OTP 输入框；输入统一采用真实键盘逐字符输入以触发 React 表单校验（直接 `fill()` 不会启用 Continue / Next 按钮）。

**重要：页面加载耗时**。Muse 首页是 Next.js 应用，包含 50+ 个 JS chunk，慢网络下需要 20~40 秒才完成 `load` + hydration。程序会等待 `load` 与静态资源加载完成后才输入邮箱，因此提交后约 30~45 秒才会进入「待验码」状态；若超过 `MUSE_PAGE_TIMEOUT_MS`（默认 90000）仍未就绪，请适当调大该值或检查网络出口。若在 hydration 完成前输入，DOM 值虽会变化但 React 状态仍为空，Continue 按钮会一直保持禁用——这也是「收不到验证码」的常见根因。

## 兑换提示（不自动执行）

注册完成后前端显示：

> 注册已完成。如需兑换邀请码，请在 48 小时内前往 Muse 设置页面（Settings → General → Usage → Redeem invite code）手动输入。

后端不执行任何兑换操作。邀请码由用户自行获取并手动输入；Muse 的邀请码兑换窗口、地区限制与年龄验证策略以官方页面为准。
