"""Muse 注册辅助 - Playwright 浏览器自动化与会话挂起/唤醒逻辑。

安全边界（不可放宽）：
- 只接收用户自己的邮箱地址与用户手动回填的验证码；
- 不收集、不存储任何邮箱密码或 OAuth 凭证；
- 不自动兑换邀请码，不访问任何兑换接口；
- 不代填生日 / 信用卡 / 年龄验证等敏感信息。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import unquote, urlparse

REDEEM_NOTICE = (
    "注册已完成。如需兑换邀请码，请在 48 小时内前往 Muse 设置页面"
    "（Settings → General → Usage → Redeem invite code）手动输入。"
)

# 邮件地址只做格式校验，绝不处理密码相关字段
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")

# 代理 / 网络层错误特征，命中后将该席位标记为异常并释放
PROXY_ERROR_MARKERS = (
    "err_proxy_connection_failed",
    "err_tunnel_connection_failed",
    "err_proxy_auth",
    "err_proxy_unsupported_protocol",
    "err_connection_refused",
    "err_connection_timed_out",
    "err_name_not_resolved",
    "err_network_changed",
    "proxy error",
    "proxyauthentication",
    "tunnel",
)

# 目标站点不可达特征（浏览器侧超时 / 连接中断）
NETWORK_ERROR_MARKERS = (
    "err_timed_out",
    "err_connection_reset",
    "err_connection_aborted",
    "err_empty_response",
    "err_internet_disconnected",
)

# 可覆盖的页面选择器，适配 Muse 前端改版
DEFAULT_EMAIL_SELECTORS = [
    'input[type="email"]',
    'input[autocomplete="email"]',
    'input[name="email"]',
    'input[placeholder*="Mobile number or email" i]',
    'input[placeholder*="email" i]',
    'input[placeholder*="邮箱" i]',
]

DEFAULT_CONTINUE_SELECTORS = [
    'button[type="submit"]',
    'button:has-text("Continue")',
    'button:has-text("继续")',
    'button:has-text("Get started")',
    '[role="button"]:has-text("Continue")',
]

DEFAULT_CODE_SELECTORS = [
    'input[autocomplete="one-time-code"]',
    'input[name="code"]',
    'input[placeholder*="Enter your code" i]',
    'input[placeholder*="code" i]',
    'input[placeholder*="验证码" i]',
    'input[inputmode="numeric"]',
]

DEFAULT_CONFIRM_SELECTORS = [
    'button[type="submit"]',
    'button:has-text("Confirm")',
    'button:has-text("Next")',
    'button:has-text("确认")',
    'button:has-text("Continue")',
    '[role="button"]:has-text("Confirm")',
    '[role="button"]:has-text("Next")',
]

FAILURE_TEXT_MARKERS = (
    "incorrect code",
    "invalid code",
    "wrong code",
    "code doesn't match",
    "code did not match",
    "that code",
    "code expired",
    "expired code",
    "code is invalid",
    "invalid or expired",
    "verification failed",
    "please check the code",
    "too many attempts",
    "try again",
    "invalid email",
    "already have an account",
    "already registered",
    "waitlist",
    "not available in your",
    "something went wrong",
    "too many requests",
    "rate limit",
    "验证码错误",
    "验证码无效",
    "验证码不正确",
    "邮箱格式",
    "已注册",
    "候补名单",
)

# Muse 账户创建门禁（地区 / 年龄 / 风控 / 邮箱状态），与验证码错误区分
ACCOUNT_CREATION_BLOCKED_MARKERS = (
    "can't create a new account",
    "cannot create a new account",
    "unable to create a new account",
    "无法创建新账户",
    "无法建立新账户",
    "アカウントを作成できません",
    "加入 muse 等候名单",
    "not available in your country",
)

SUCCESS_TEXT_MARKERS = (
    "what's your birthday",
    "a few things to know",
    "we need to confirm your age",
    "finish creating your account",
    "why do i need to provide my birthday",
    "first name (required)",
    "last name (required)",
    "birthday month",
    "get started",
    "welcome to muse",
    "create your muse",
)


class SeatState(str, Enum):
    IDLE = "idle"                # 空闲
    PROCESSING = "processing"    # 处理中
    WAITING_CODE = "waiting_code"  # 待验码
    COMPLETED = "completed"      # 已完成
    ERROR = "error"              # 异常


class SessionState(str, Enum):
    STARTING = "starting"          # 正在启动浏览器 / 提交邮箱
    WAITING_CODE = "waiting_code"  # 已触发验证码，等待用户回填
    VERIFYING = "verifying"        # 正在提交验证码
    COMPLETED = "completed"        # 注册（邮箱验证）完成
    FAILED = "failed"              # 失败
    TIMEOUT = "timeout"            # 超时清理


class RegistrationError(Exception):
    """注册流程中的可分类异常。"""

    def __init__(self, message: str, kind: str = "unknown") -> None:
        super().__init__(message)
        self.kind = kind


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_dotenv_file(path: Path | None = None) -> None:
    """轻量 .env 加载器，不引入额外依赖；已存在的环境变量优先。"""
    candidates = [path] if path else [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
    ]
    for candidate in candidates:
        if candidate is None or not candidate.is_file():
            continue
        for raw_line in candidate.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
        break


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default


@dataclass
class AppConfig:
    proxy_url: str = ""
    seat_count: int = 3
    session_timeout_seconds: int = 600
    muse_register_url: str = "https://muse.ai"
    email_selector: str = ""
    continue_selector: str = ""
    code_selector: str = ""
    confirm_selector: str = ""
    page_timeout_ms: int = 45000
    verify_result_timeout_ms: int = 45000
    headless: bool = True
    chromium_executable: str = ""
    log_buffer_size: int = 200
    # 浏览器后端：local（本机 Playwright）| browseruse（Browser Use Cloud）| lexmount（Lexmount 云浏览器）
    browser_provider: str = "local"
    # 本地模式探测到目标站点不可达时，是否自动降级到已配置凭证的云端浏览器
    auto_fallback_cloud: bool = True
    # 指定降级目标（browseruse / lexmount）；留空则按凭证自动选择
    fallback_provider: str = ""
    browser_use_api_base: str = "https://api.browser-use.com"
    browser_use_api_key: str = ""
    browser_use_proxy_country: str = "us"
    browser_use_timeout_minutes: int = 15
    lexmount_api_key: str = ""
    lexmount_project_id: str = ""
    lexmount_base_url: str = "https://api.lexmount.com"
    lexmount_browser_mode: str = "normal"
    lexmount_official_proxy: bool = True
    # 云端会话自定义上游代理；留空时回退到 PROXY_URL，设置后自动关闭官方代理
    lexmount_proxy_url: str = ""

    @property
    def email_selectors(self) -> list[str]:
        return [self.email_selector] + DEFAULT_EMAIL_SELECTORS if self.email_selector else list(DEFAULT_EMAIL_SELECTORS)

    @property
    def continue_selectors(self) -> list[str]:
        return [self.continue_selector] + DEFAULT_CONTINUE_SELECTORS if self.continue_selector else list(DEFAULT_CONTINUE_SELECTORS)

    @property
    def code_selectors(self) -> list[str]:
        return [self.code_selector] + DEFAULT_CODE_SELECTORS if self.code_selector else list(DEFAULT_CODE_SELECTORS)

    @property
    def confirm_selectors(self) -> list[str]:
        return [self.confirm_selector] + DEFAULT_CONFIRM_SELECTORS if self.confirm_selector else list(DEFAULT_CONFIRM_SELECTORS)


def load_config(path: Path | None = None) -> AppConfig:
    load_dotenv_file(path)
    return AppConfig(
        proxy_url=os.getenv("PROXY_URL", "").strip(),
        seat_count=_int_env("SEAT_COUNT", 3, 1),
        session_timeout_seconds=_int_env("SESSION_TIMEOUT_SECONDS", 600, 30),
        muse_register_url=os.getenv("MUSE_REGISTER_URL", "https://muse.ai").strip(),
        email_selector=os.getenv("MUSE_EMAIL_SELECTOR", "").strip(),
        continue_selector=os.getenv("MUSE_CONTINUE_SELECTOR", "").strip(),
        code_selector=os.getenv("MUSE_CODE_SELECTOR", "").strip(),
        confirm_selector=os.getenv("MUSE_CONFIRM_SELECTOR", "").strip(),
        page_timeout_ms=_int_env("MUSE_PAGE_TIMEOUT_MS", 90000, 5000),
        verify_result_timeout_ms=_int_env("MUSE_VERIFY_RESULT_TIMEOUT_MS", 45000, 5000),
        headless=os.getenv("MUSE_HEADLESS", "true").strip().lower() not in ("0", "false", "no"),
        chromium_executable=os.getenv("MUSE_CHROMIUM_EXECUTABLE", "").strip(),
        log_buffer_size=_int_env("LOG_BUFFER_SIZE", 200, 30),
        browser_provider=os.getenv("BROWSER_PROVIDER", "local").strip().lower(),
        auto_fallback_cloud=os.getenv("BROWSER_AUTO_FALLBACK", "true").strip().lower() not in ("0", "false", "no"),
        fallback_provider=os.getenv("BROWSER_FALLBACK_PROVIDER", "").strip().lower(),
        browser_use_api_base=os.getenv("BROWSER_USE_API_BASE", "https://api.browser-use.com").strip().rstrip("/"),
        browser_use_api_key=os.getenv("BROWSER_USE_API_KEY", "").strip(),
        browser_use_proxy_country=os.getenv("BROWSER_USE_PROXY_COUNTRY", "us").strip(),
        browser_use_timeout_minutes=_int_env("BROWSER_USE_TIMEOUT_MINUTES", 15, 5),
        lexmount_api_key=os.getenv("LEXMOUNT_API_KEY", "").strip(),
        lexmount_project_id=os.getenv("LEXMOUNT_PROJECT_ID", "").strip(),
        lexmount_base_url=os.getenv("LEXMOUNT_BASE_URL", "https://api.lexmount.com").strip().rstrip("/"),
        lexmount_browser_mode=os.getenv("LEXMOUNT_BROWSER_MODE", "normal").strip(),
        lexmount_official_proxy=os.getenv("LEXMOUNT_OFFICIAL_PROXY", "true").strip().lower() not in ("0", "false", "no"),
        lexmount_proxy_url=(
            os.getenv("LEXMOUNT_PROXY_URL", "").strip()
            or os.getenv("PROXY_URL", "").strip()
        ),
    )


@dataclass
class Seat:
    seat_id: int
    status: SeatState = SeatState.IDLE
    available: bool = True
    session_id: str | None = None
    email: str | None = None
    started_at: str | None = None
    started_monotonic: float | None = None
    last_error: str | None = None
    context: Any = None

    def to_dict(self, now_monotonic: float | None = None) -> dict[str, Any]:
        now = now_monotonic if now_monotonic is not None else time.monotonic()
        elapsed = (
            round(max(0.0, now - self.started_monotonic), 1)
            if self.started_monotonic is not None
            else 0.0
        )
        return {
            "seat_id": self.seat_id,
            "status": self.status.value,
            "available": self.available,
            "session_id": self.session_id,
            "email": self.email,
            "started_at": self.started_at,
            "elapsed_seconds": elapsed,
            "last_error": self.last_error,
        }


@dataclass
class Session:
    session_id: str
    seat_id: int
    email: str
    started_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    started_monotonic: float = field(default_factory=time.monotonic)
    status: SessionState = SessionState.STARTING
    message: str = "已分配席位，正在启动浏览器..."
    code: str | None = None
    code_ready: asyncio.Event = field(default_factory=asyncio.Event)
    done_event: asyncio.Event = field(default_factory=asyncio.Event)
    timed_out: bool = False
    cancelled: bool = False
    result: dict[str, Any] | None = None

    def set_status(self, status: SessionState, message: str) -> None:
        self.status = status
        self.message = message
        self.updated_at = _now_iso()

    def to_dict(self, timeout_seconds: int, now_monotonic: float | None = None) -> dict[str, Any]:
        now = now_monotonic if now_monotonic is not None else time.monotonic()
        elapsed = max(0.0, now - self.started_monotonic)
        remaining = max(0.0, timeout_seconds - elapsed)
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "seat_id": self.seat_id,
            "email": self.email,
            "status": self.status.value,
            "message": self.message,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "elapsed_seconds": round(elapsed, 1),
            "remaining_seconds": round(remaining, 1),
        }
        if self.status == SessionState.COMPLETED:
            payload["redeem_notice"] = REDEEM_NOTICE
        if self.result:
            payload["result"] = self.result
        return payload


LogFn = Callable[[str], None]


async def _find_visible(locator: Any) -> bool:
    try:
        if await locator.count() == 0:
            return False
        return bool(await locator.is_visible())
    except Exception:
        return False


async def _locate_first_visible(page: Any, selectors: list[str], timeout_ms: int) -> Any | None:
    """在 SPA 动态渲染场景下轮询等待首个可见元素。"""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if await _find_visible(locator):
                    return locator
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(0.35)


async def _page_text(page: Any) -> str:
    try:
        return (await page.locator("body").inner_text(timeout=2000)).lower()
    except Exception:
        return ""


def _short_text(text: str, limit: int = 140) -> str:
    """把页面文本压成单行摘要，避免日志区域被多行文本撑乱。"""
    flat = " ".join(text.split())
    return flat[:limit] + ("..." if len(flat) > limit else "")


def _is_proxy_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in PROXY_ERROR_MARKERS)


def _classify_error(exc: BaseException) -> tuple[str, str]:
    text = str(exc).lower()
    if _is_proxy_error(exc):
        return "proxy", f"代理连接失败：{_short_text(str(exc), 180)}；请检查 PROXY_URL 是否可用"
    if any(marker in text for marker in NETWORK_ERROR_MARKERS):
        return "network", (
            f"无法连接 Muse 站点（{_short_text(str(exc), 90)}）：当前网络无法直连，"
            "请在 .env 中配置可用的 PROXY_URL 代理后重启服务"
        )
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout", "浏览器操作超时"
    return "unknown", _short_text(str(exc), 260)


async def _is_enabled(locator: Any) -> bool:
    try:
        return bool(await locator.is_enabled())
    except Exception:
        return False


async def _fill_code(page: Any, config: AppConfig, code: str) -> None:
    """兼容单个验证码输入框与 6 位分格 OTP 输入框。

    使用真实键盘逐字符输入而非直接 fill()，以兼容 React/Vue 的 OTP 组件：
    这类组件常依赖 keydown/input 事件推进焦点并更新提交按钮状态。
    """
    # 先收集可见的分格 OTP 输入框（autocomplete=one-time-code 或 maxlength=1）
    visible_boxes: list[Any] = []
    try:
        otp_boxes = page.locator('input[autocomplete="one-time-code"], input[maxlength="1"]')
        count = await otp_boxes.count()
        for index in range(count):
            box = otp_boxes.nth(index)
            if await _find_visible(box):
                visible_boxes.append(box)
    except Exception:
        visible_boxes = []

    if len(visible_boxes) >= 4:
        chars = code[: len(visible_boxes)]
        await visible_boxes[0].click()
        try:
            await page.keyboard.type(chars, delay=70)  # 触发自动跳格
        except Exception:
            pass
        # 逐个核对，未生效的格子用 click + press 补齐
        for index, char in enumerate(chars):
            try:
                current = await visible_boxes[index].input_value()
            except Exception:
                current = ""
            if current != char:
                await visible_boxes[index].click()
                await visible_boxes[index].press(char)
        return

    single = await _locate_first_visible(page, config.code_selectors, timeout_ms=8000)
    if single is not None:
        await single.click()
        try:
            await single.press("Control+A")
            await single.press("Backspace")
        except Exception:
            pass
        await single.press_sequentially(code, delay=60)
        try:
            await single.dispatch_event("input")
            await single.dispatch_event("change")
        except Exception:
            pass
        return
    raise RegistrationError("未找到验证码输入框，请检查 MUSE_CODE_SELECTOR 配置", "selector")


# Muse 入口可能出现下载落地页 / AYMH 门禁，需要点击这些元素才能进入邮箱表单
ENTRY_BUTTON_SELECTORS = [
    'button[data-pel-click="login_aymh_skip_click"]',
    'button:has-text("Use phone or email")',
    'button:has-text("Continue with email")',
    'button:has-text("Log in or create an account")',
    'a:has-text("Open on web")',
]


async def _wait_for_hydration(page: Any, timeout_ms: int = 30000) -> None:
    """等待 Next.js 客户端脚本加载并执行完毕，避免 SSR 静态表单上的输入被 hydration 重置。

    Muse 首页包含 50+ 个 JS chunk，慢网络下需要 20~40 秒才触发 load。
    在 domcontentloaded 后立刻输入会导致 DOM 值变化但 React 状态仍为空，Continue 按钮永远禁用。
    """
    deadline = time.monotonic() + timeout_ms / 1000.0
    while time.monotonic() < deadline:
        try:
            state = await page.evaluate("""() => {
                const btn = document.querySelector('button[type="submit"]');
                return {
                    ready: document.readyState,
                    pending: performance.getEntriesByType('resource')
                        .filter(r => r.name.includes('/_next/static/') && !(r.responseEnd > 0)).length,
                    btnDisabled: btn ? btn.disabled : null
                };
            }""")
            if state.get("ready") == "complete" and state.get("pending", 0) == 0:
                await asyncio.sleep(0.8)
                return
        except Exception:
            pass
        await asyncio.sleep(0.4)


async def _ensure_email_form(page: Any, config: AppConfig, log: LogFn, seat_id: int) -> Any:
    """自适应 Muse 的多种入口形态，直到邮箱输入框出现。"""
    parsed = urlparse(config.muse_register_url)
    home_url = f"{parsed.scheme}://{parsed.netloc}"
    for step in range(5):
        email_box = await _locate_first_visible(page, config.email_selectors, timeout_ms=2500 if step else 6000)
        if email_box is not None:
            return email_box
        clicked = False
        for selector in ENTRY_BUTTON_SELECTORS:
            try:
                entry = page.locator(selector).first
                if await _find_visible(entry) and await _is_enabled(entry):
                    label = _short_text((await entry.inner_text()) or selector, 60)
                    log(f"[{seat_id}号席位] 检测到入口引导「{label}」，点击进入注册表单")
                    await entry.click(timeout=10000)
                    clicked = True
                    break
            except Exception:
                continue
        if not clicked and page.url.rstrip("/") != home_url:
            log(f"[{seat_id}号席位] 未找到邮箱输入框，跳转 {home_url}")
            await page.goto(home_url, wait_until="load", timeout=max(config.page_timeout_ms, 90000))
            clicked = True
        if not clicked:
            break
        await _wait_for_hydration(page, timeout_ms=config.page_timeout_ms)
        await asyncio.sleep(1.2)
    raise RegistrationError(
        "未找到邮箱输入框（Muse 入口形态可能已变化）："
        f"{_short_text(await _page_text(page), 180) or '<空>'}；可检查 MUSE_EMAIL_SELECTOR 配置",
        "selector",
    )


async def _wait_for_code_page(page: Any, config: AppConfig) -> None:
    """等待 Muse 展示验证码输入页（避免把邮箱页的手机号输入框误判为验证码框）。"""
    strict_code_selectors = [
        'input[autocomplete="one-time-code"]',
        'input[name="code"]',
        'input[placeholder*="Enter your code" i]',
        'input[placeholder*="code" i]',
        'input[placeholder*="验证码" i]',
    ]
    if config.code_selector:
        strict_code_selectors.insert(0, config.code_selector)
    code_screen_markers = (
        "enter your code",
        "enter the code",
        "verification code",
        "check your email",
        "check your inbox",
        "sent a code",
        "code sent",
        "verify your email",
        "6-digit",
        "six-digit",
        "验证码",
    )
    deadline = time.monotonic() + config.page_timeout_ms / 1000.0
    last_text = ""
    while time.monotonic() < deadline:
        text = await _page_text(page)
        last_text = text
        if any(marker in text for marker in FAILURE_TEXT_MARKERS):
            raise RegistrationError(f"Muse 拒绝了邮箱提交：{_short_text(text, 200)}", "muse")
        strict_input = await _locate_first_visible(page, strict_code_selectors, timeout_ms=0)
        if strict_input is not None and any(marker in text for marker in code_screen_markers):
            return
        code_input = await _locate_first_visible(page, config.code_selectors, timeout_ms=0)
        if code_input is not None and any(marker in text for marker in code_screen_markers):
            return
        await asyncio.sleep(0.4)
    raise RegistrationError(
        "等待验证码页面超时（Muse 未进入验证码输入页），当前页面内容："
        f"{_short_text(last_text, 220) or '<空>'}；可检查 MUSE_EMAIL_SELECTOR / MUSE_CONTINUE_SELECTOR",
        "selector",
    )


async def _wait_for_verify_result(page: Any, config: AppConfig) -> tuple[bool, str]:
    """等待验证码提交后的页面变化，判断邮箱验证是否已通过。"""
    deadline = time.monotonic() + config.verify_result_timeout_ms / 1000.0
    while time.monotonic() < deadline:
        text = await _page_text(page)
        if any(marker in text for marker in ACCOUNT_CREATION_BLOCKED_MARKERS):
            return False, f"Muse 拒绝创建账户（地区 / 年龄 / 风控或邮箱状态限制）：{_short_text(text)}"
        if any(marker in text for marker in FAILURE_TEXT_MARKERS):
            return False, f"Muse 提示验证码无效或已失效：{_short_text(text)}"
        code_input = await _locate_first_visible(page, config.code_selectors, timeout_ms=0)
        if code_input is None and text:
            if any(marker in text for marker in SUCCESS_TEXT_MARKERS):
                return True, "邮箱验证码已通过；Muse 后续可能仍要求完成生日 / 年龄验证"
            return True, "验证码输入框已消失，邮箱验证提交成功"
        await asyncio.sleep(0.5)
    return False, f"等待验证码提交结果超时（页面可能未跳转）：{_short_text(await _page_text(page), 200) or '<空>'}"


def _browseruse_api_request(method: str, path: str, body: Any, config: AppConfig) -> dict[str, Any]:
    """调用 Browser Use Cloud API V4（只读/创建/停止，不打印密钥）。"""
    req = urllib.request.Request(
        config.browser_use_api_base + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        method=method,
        headers={
            "X-Browser-Use-API-Key": config.browser_use_api_key,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = _short_text(exc.read().decode("utf-8", errors="ignore"), 200)
        raise RegistrationError(f"Browser Use Cloud API {exc.code}：{detail}", "cloud") from exc
    except Exception as exc:
        raise RegistrationError(f"Browser Use Cloud API 不可达：{_short_text(str(exc), 160)}", "cloud") from exc


def _browseruse_create(config: AppConfig) -> dict[str, Any]:
    body = {
        "proxyCountryCode": config.browser_use_proxy_country,
        "timeout": config.browser_use_timeout_minutes,
    }
    return _browseruse_api_request("POST", "/api/v4/browsers", body, config)


def _browseruse_stop(session_id: str | None, config: AppConfig) -> None:
    if not session_id:
        return
    _browseruse_api_request("PATCH", f"/api/v4/browsers/{session_id}", {"action": "stop"}, config)


def _parse_lexmount_proxy(proxy_url: str) -> dict[str, str]:
    """把 http://user:pass@host:port 转成 Lexmount sessions.create 的 proxy 配置（不含日志回显）。"""
    parsed = urlparse(proxy_url.strip())
    scheme = (parsed.scheme or "http").lower()
    if scheme not in ("http", "https", "socks5", "socks5h"):
        raise RegistrationError("LEXMOUNT_PROXY_URL 仅支持 http / https / socks5 协议", "config")
    if not parsed.hostname or not parsed.port:
        raise RegistrationError("LEXMOUNT_PROXY_URL 必须包含主机与端口，例如 http://user:pass@host:port", "config")
    proxy_cfg: dict[str, str] = {
        "type": "external",
        "server": f"{scheme}://{parsed.hostname}:{parsed.port}",
    }
    if parsed.username:
        proxy_cfg["username"] = unquote(parsed.username)
    if parsed.password:
        proxy_cfg["password"] = unquote(parsed.password)
    return proxy_cfg


def _lexmount_create(config: AppConfig) -> tuple[Any, Any]:
    """通过 Lexmount Python SDK 创建云端会话；凭证由环境变量传入，不写入代码或日志。"""
    os.environ["LEXMOUNT_API_KEY"] = config.lexmount_api_key
    os.environ["LEXMOUNT_PROJECT_ID"] = config.lexmount_project_id
    os.environ["LEXMOUNT_BASE_URL"] = config.lexmount_base_url
    try:
        from lexmount import Lexmount
    except ImportError as exc:
        raise RegistrationError("使用 Lexmount 需先安装依赖：pip install lexmount", "cloud") from exc
    client = Lexmount()
    kwargs: dict[str, Any] = {"browser_mode": config.lexmount_browser_mode}
    if config.lexmount_proxy_url:
        # 自定义代理与官方代理互斥，传入 proxy 时不设置 official_proxy
        kwargs["proxy"] = _parse_lexmount_proxy(config.lexmount_proxy_url)
    elif config.lexmount_official_proxy:
        kwargs["official_proxy"] = True
    try:
        session = client.sessions.create(**kwargs)
    except TypeError as exc:
        if "proxy" in kwargs:
            raise RegistrationError(
                "当前 lexmount SDK 不支持自定义 proxy 参数，请升级到 >=0.12.0",
                "cloud",
            ) from exc
        session = client.sessions.create(browser_mode=config.lexmount_browser_mode)
    return client, session


def _lexmount_close(client: Any, session: Any) -> None:
    for obj in (session, client):
        if obj is None:
            continue
        close = getattr(obj, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        elif hasattr(obj, "__exit__"):
            try:
                obj.__exit__(None, None, None)
            except Exception:
                pass


def cloud_credentials_ready(config: AppConfig, provider: str) -> bool:
    """检查指定云端后端凭证是否齐全（只判断是否配置，不打印凭证）。"""
    if provider == "browseruse":
        return bool(config.browser_use_api_key)
    if provider == "lexmount":
        return bool(config.lexmount_api_key and config.lexmount_project_id)
    return False


def pick_cloud_fallback(config: AppConfig) -> str:
    """按配置与凭证情况挑选自动降级目标；没有可用凭证时返回空字符串。"""
    if config.fallback_provider:
        if config.fallback_provider in ("browseruse", "lexmount") and cloud_credentials_ready(config, config.fallback_provider):
            return config.fallback_provider
        return ""
    for provider in ("browseruse", "lexmount"):
        if cloud_credentials_ready(config, provider):
            return provider
    return ""


def check_provider_reachable(config: AppConfig, timeout: float = 5.0) -> tuple[bool, str]:
    """云端模式只探测云厂商 API 与凭证；目标站点由云端浏览器负责访问。"""
    if config.browser_provider == "browseruse":
        if not config.browser_use_api_key:
            return False, "未配置 BROWSER_USE_API_KEY"
        try:
            _browseruse_api_request("GET", "/api/v4/browsers?filterBy=active", None, config)
            return True, "Browser Use Cloud API 可达，密钥有效"
        except Exception as exc:
            return False, _short_text(str(exc), 160)
    if config.browser_provider == "lexmount":
        if not config.lexmount_api_key or not config.lexmount_project_id:
            return False, "未配置 LEXMOUNT_API_KEY / LEXMOUNT_PROJECT_ID"
        probe_url = config.lexmount_base_url.rstrip("/") + "/v1/region/probe"
        req = urllib.request.Request(
            probe_url,
            headers={
                "API-Key": config.lexmount_api_key,
                "Project-Id": config.lexmount_project_id,
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return True, "Lexmount API 可达且凭证有效，由云端浏览器出口访问 Muse"
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "ignore")
            except Exception:
                pass
            if exc.code == 403 and ("client_ip_geo_blocked" in body or "not available from this region" in body):
                return False, "Lexmount 当前出口 IP 被地区限制（client_ip_geo_blocked），需更换海外出口"
            if exc.code == 401:
                return False, "Lexmount 凭证无效（HTTP 401），请检查 API-Key / Project-Id"
            if exc.code == 404:
                # 兼容无该探测端点的环境，退回根路径判断
                try:
                    with urllib.request.urlopen(config.lexmount_base_url, timeout=timeout) as resp:
                        return True, f"Lexmount API 可达（HTTP {resp.status}），由云端浏览器出口访问 Muse"
                except urllib.error.HTTPError as root_exc:
                    return root_exc.code < 500, f"Lexmount API 可达（HTTP {root_exc.code}）"
                except Exception as root_exc:
                    return False, _short_text(str(root_exc), 160)
            return False, f"Lexmount 探测失败（HTTP {exc.code}）：{_short_text(body, 120)}"
        except Exception as exc:
            return False, _short_text(str(exc), 160)
    return False, f"未知 BROWSER_PROVIDER={config.browser_provider}"


class BrowserBackend:
    """统一封装本地 Playwright 与云端浏览器（Browser Use Cloud / Lexmount）的席位创建与销毁。"""

    def __init__(self, config: AppConfig, log: LogFn) -> None:
        self.config = config
        self.log = log
        self._playwright: Any = None
        self.browser: Any = None  # 仅 local 模式持有共享 Chromium

    @property
    def provider(self) -> str:
        return self.config.browser_provider

    async def start(self) -> None:
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        if self.provider == "local":
            launch_kwargs: dict[str, Any] = {
                "headless": self.config.headless,
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            if self.config.chromium_executable:
                launch_kwargs["executable_path"] = self.config.chromium_executable
            self.browser = await self._playwright.chromium.launch(**launch_kwargs)
            self.log("浏览器后端：本机 Playwright Chromium 已就绪")
        elif self.provider == "browseruse":
            if not self.config.browser_use_api_key:
                raise RuntimeError("BROWSER_PROVIDER=browseruse 时必须配置 BROWSER_USE_API_KEY")
            self.log(
                f"浏览器后端：Browser Use Cloud（出口地区 {self.config.browser_use_proxy_country}，"
                "按席位创建独立云端会话）"
            )
        elif self.provider == "lexmount":
            if not self.config.lexmount_api_key or not self.config.lexmount_project_id:
                raise RuntimeError("BROWSER_PROVIDER=lexmount 时必须配置 LEXMOUNT_API_KEY 与 LEXMOUNT_PROJECT_ID")
            self.log("浏览器后端：Lexmount 云浏览器（按席位创建独立云端会话）")
        else:
            raise RuntimeError(f"不支持的 BROWSER_PROVIDER={self.provider}（可选 local / browseruse / lexmount）")

    async def stop(self) -> None:
        if self.browser is not None:
            try:
                await self.browser.close()
            except Exception:
                pass
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass

    async def create_context(self, seat_id: int) -> tuple[Any, Callable[[], Awaitable[None]]]:
        """返回一个独立浏览器上下文及其 async 清理函数。"""
        if self.provider == "local":
            if self.browser is None:
                raise RegistrationError("Playwright 浏览器尚未就绪（请确认已执行 playwright install chromium）", "browser")
            proxy = {"server": self.config.proxy_url} if self.config.proxy_url else None
            ctx = await self.browser.new_context(
                proxy=proxy,
                locale="en-US",
                timezone_id="America/New_York",
                viewport={"width": 1280, "height": 800},
            )
            return ctx, ctx.close

        if self.provider == "browseruse":
            session = await asyncio.to_thread(_browseruse_create, self.config)
            session_id = session.get("id")
            cdp_url = session.get("cdpUrl")
            if not cdp_url:
                try:
                    await asyncio.to_thread(_browseruse_stop, session_id, self.config)
                except Exception:
                    pass
                raise RegistrationError("Browser Use Cloud 未返回 cdpUrl（受限密钥需先签发 access token）", "cloud")
            try:
                pw_browser = await self._playwright.chromium.connect_over_cdp(cdp_url, timeout=30000)
            except Exception:
                # 云端会话已创建但 CDP 连接失败，必须主动停止以免持续计费
                try:
                    await asyncio.to_thread(_browseruse_stop, session_id, self.config)
                except Exception:
                    pass
                raise
            ctx = pw_browser.contexts[0] if pw_browser.contexts else await pw_browser.new_context()
            self.log(f"[{seat_id}号席位] 已连接 Browser Use Cloud 云端浏览器会话")

            async def cleanup_browseruse() -> None:
                try:
                    await pw_browser.close()  # 仅断开 CDP，不会停止云端计费
                except Exception:
                    pass
                try:
                    await asyncio.to_thread(_browseruse_stop, session_id, self.config)
                except Exception as exc:
                    self.log(f"[{seat_id}号席位] 停止云端会话失败：{_short_text(str(exc), 140)}")

            return ctx, cleanup_browseruse

        if self.provider == "lexmount":
            client, session = await asyncio.to_thread(_lexmount_create, self.config)
            cdp_url = getattr(session, "connect_url", None)
            if not cdp_url:
                await asyncio.to_thread(_lexmount_close, client, session)
                raise RegistrationError("Lexmount 会话未返回 connect_url", "cloud")
            try:
                pw_browser = await self._playwright.chromium.connect_over_cdp(cdp_url, timeout=30000)
            except Exception:
                await asyncio.to_thread(_lexmount_close, client, session)
                raise
            ctx = pw_browser.contexts[0] if pw_browser.contexts else await pw_browser.new_context()
            self.log(f"[{seat_id}号席位] 已连接 Lexmount 云端浏览器会话")

            async def cleanup_lexmount() -> None:
                try:
                    await pw_browser.close()
                except Exception:
                    pass
                try:
                    await asyncio.to_thread(_lexmount_close, client, session)
                except Exception as exc:
                    self.log(f"[{seat_id}号席位] 释放 Lexmount 会话失败：{_short_text(str(exc), 140)}")

            return ctx, cleanup_lexmount

        raise RegistrationError(f"不支持的 BROWSER_PROVIDER={self.provider}", "cloud")


async def run_registration(
    backend: BrowserBackend,
    config: AppConfig,
    seat: Seat,
    session: Session,
    log: LogFn,
    on_release: Callable[[Seat, Session, bool, str], None] | None = None,
) -> None:
    """单个席位的完整注册流程：提交邮箱 → 挂起 → 唤醒回填验证码 → 完成。

    context 的创建与关闭全部在 try/finally 中完成，保证任何异常或超时都会释放席位与云端会话。
    """
    context = None
    cleanup: Callable[[], Awaitable[None]] | None = None
    success = False
    error_message = ""

    try:
        try:
            context, cleanup = await backend.create_context(seat.seat_id)
        except RegistrationError:
            raise
        except Exception as exc:
            kind, message = _classify_error(exc)
            raise RegistrationError(message, kind) from exc

        seat.context = context
        page = await context.new_page()
        log(f"[{seat.seat_id}号席位] 独立浏览器环境已就绪，访问 {config.muse_register_url}")

        try:
            await page.goto(
                config.muse_register_url,
                wait_until="load",
                timeout=max(config.page_timeout_ms, 90000),
            )
        except Exception as exc:
            kind, message = _classify_error(exc)
            raise RegistrationError(message, kind) from exc

        # 等待客户端脚本完成 hydration，否则 SSR 表单不会响应输入
        await _wait_for_hydration(page, timeout_ms=config.page_timeout_ms)
        log(f"[{seat.seat_id}号席位] 页面脚本加载完成")

        # 1. 填写邮箱地址并触发验证码（绝不接触密码）
        email_box = await _ensure_email_form(page, config, log, seat.seat_id)

        # 使用真实键盘逐字符输入触发 React 表单校验（fill() 不会启用 Continue 按钮）
        await email_box.click()
        try:
            await email_box.press("Control+A")
            await email_box.press("Backspace")
        except Exception:
            pass
        await email_box.press_sequentially(session.email, delay=25)
        try:
            await email_box.dispatch_event("input")
            await email_box.dispatch_event("change")
        except Exception:
            pass

        # 等待 Continue 按钮变为 enabled
        continue_btn: Any = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            for selector in config.continue_selectors:
                try:
                    locator = page.locator(selector).first
                    if await _find_visible(locator) and await _is_enabled(locator):
                        continue_btn = locator
                        break
                except Exception:
                    continue
            if continue_btn is not None:
                break
            await asyncio.sleep(0.25)
        if continue_btn is None:
            text = _short_text(await _page_text(page), 180)
            raise RegistrationError(
                "邮箱填入后 Continue 按钮仍处于禁用状态（页面脚本可能未加载完成，或邮箱被站点策略拒绝）："
                f"{text or '<空>'}；可检查 MUSE_PAGE_TIMEOUT_MS / MUSE_CONTINUE_SELECTOR",
                "selector",
            )
        await continue_btn.click(timeout=15000)

        await _wait_for_code_page(page, config)
        log(f"[{seat.seat_id}号席位] 已向 {session.email} 触发验证码，会话挂起等待回填")

        seat.status = SeatState.WAITING_CODE
        session.set_status(SessionState.WAITING_CODE, "验证码已发送至您的邮箱，请查收并在网页中回填")

        # 2. 挂起：等待 POST /api/verify 唤醒，或等待会话超时
        remaining = config.session_timeout_seconds - (time.monotonic() - session.started_monotonic)
        if remaining <= 0:
            session.timed_out = True
            raise RegistrationError("会话超时，未收到验证码回填", "timeout")
        try:
            await asyncio.wait_for(session.code_ready.wait(), timeout=remaining)
        except asyncio.TimeoutError as exc:
            session.timed_out = True
            raise RegistrationError(
                f"验证码回填超时（{config.session_timeout_seconds} 秒内未提交），浏览器会话已清理",
                "timeout",
            ) from exc

        if session.cancelled:
            raise RegistrationError("用户主动取消，席位已释放", "cancelled")
        if session.timed_out or not session.code:
            raise RegistrationError("会话已超时或被取消", "timeout")

        # 3. 唤醒：回填验证码并提交
        session.set_status(SessionState.VERIFYING, "正在向 Muse 提交验证码...")
        log(f"[{seat.seat_id}号席位] 会话唤醒，回填验证码并提交")
        await _fill_code(page, config, session.code)

        # Muse 的 OTP 输入框在输满 6 位后可能自动提交并跳转到后续注册页，
        # 此时页面上已没有验证码框与确认按钮，不能再按「确认按钮禁用」处理。
        auto_verified = False
        for _ in range(12):
            await asyncio.sleep(0.5)
            text = await _page_text(page)
            if any(marker in text for marker in ACCOUNT_CREATION_BLOCKED_MARKERS):
                raise RegistrationError(
                    f"Muse 拒绝创建账户（地区 / 年龄 / 风控或邮箱状态限制）：{_short_text(text)}",
                    "muse",
                )
            if any(marker in text for marker in SUCCESS_TEXT_MARKERS):
                code_input = await _locate_first_visible(page, config.code_selectors, timeout_ms=0)
                if code_input is None:
                    auto_verified = True
                    log(f"[{seat.seat_id}号席位] 检测到验证码已自动提交并进入后续注册步骤")
                    break
            if any(marker in text for marker in FAILURE_TEXT_MARKERS):
                break

        if not auto_verified:
            # 等待确认按钮从 disabled 变为 enabled（React 校验状态更新可能有延迟）
            confirm_btn: Any = None
            saw_disabled = False
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                for selector in config.confirm_selectors:
                    try:
                        locator = page.locator(selector).first
                        if await _find_visible(locator):
                            if await _is_enabled(locator):
                                confirm_btn = locator
                                break
                            saw_disabled = True
                    except Exception:
                        continue
                if confirm_btn is not None:
                    break
                await asyncio.sleep(0.25)

            if confirm_btn is not None:
                await confirm_btn.click(timeout=10000)
            elif saw_disabled:
                text = _short_text(await _page_text(page), 160)
                raise RegistrationError(
                    "验证码回填后确认按钮仍处于禁用状态（验证码可能无效或输入未被页面识别）；"
                    f"请核对验证码后重新提交：{text}",
                    "muse",
                )
            else:
                await page.keyboard.press("Enter")

        ok, detail = await _wait_for_verify_result(page, config)
        if not ok:
            raise RegistrationError(detail, "muse")

        success = True
        session.result = {
            "detail": detail,
            "note": "本应用仅完成邮箱验证码验证；若 Muse 随后要求填写姓名/生日/年龄验证或提示「无法创建新账户」，需由用户在 Muse 官方页面自行完成，最终结果以 Muse 服务端为准。",
        }
        session.set_status(SessionState.COMPLETED, "注册完成")
        log(f"[{seat.seat_id}号席位] {session.email} 邮箱验证完成（未执行任何邀请码兑换）")

    except RegistrationError as exc:
        error_message = str(exc)
        status = SessionState.TIMEOUT if exc.kind == "timeout" else SessionState.FAILED
        session.set_status(status, error_message)
        log(f"[{seat.seat_id}号席位] {status.value}：{error_message}")
    except Exception as exc:
        kind, error_message = _classify_error(exc)
        error_message = f"[{kind}] {error_message}"
        status = SessionState.TIMEOUT if kind == "timeout" else SessionState.FAILED
        session.set_status(status, error_message)
        log(f"[{seat.seat_id}号席位] {status.value}：{error_message}")
    finally:
        session.code = None  # 验证码仅存于内存，用后即焚
        if cleanup is not None:
            try:
                await cleanup()
            except Exception:
                pass
        seat.context = None
        seat.session_id = None
        seat.email = None
        seat.started_at = None
        seat.started_monotonic = None
        if on_release is not None:
            on_release(seat, session, success, error_message)
        else:
            seat.status = SeatState.COMPLETED if success else SeatState.ERROR
            seat.last_error = None if success else error_message
            seat.available = True
        session.done_event.set()
