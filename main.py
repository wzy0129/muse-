"""Muse 注册辅助 - FastAPI 服务与席位池管理。

启动：
    uvicorn main:app --host 127.0.0.1 --port 8000

安全边界：
- 只接收用户邮箱地址与用户手动回填的验证码，不接收也不存储邮箱密码 / OAuth 凭证；
- 不自动兑换邀请码，不实现任何运营方邀请码套用逻辑；
- 所有会话状态仅保存在内存中，进程退出即清空。
"""

from __future__ import annotations

import asyncio
import re
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from browser_worker import (
    EMAIL_RE,
    REDEEM_NOTICE,
    AppConfig,
    BrowserBackend,
    Seat,
    SeatState,
    Session,
    SessionState,
    _short_text,
    check_provider_reachable,
    load_config,
    pick_cloud_fallback,
    run_registration,
)

BASE_DIR = Path(__file__).resolve().parent
CODE_RE = re.compile(r"^[A-Za-z0-9]{4,12}$")
ACTIVE_STATES = {SessionState.STARTING, SessionState.WAITING_CODE, SessionState.VERIFYING}
TERMINAL_STATES = {SessionState.COMPLETED, SessionState.FAILED, SessionState.TIMEOUT}
MAX_SESSIONS_IN_MEMORY = 200


def check_target_reachable(url: str, proxy_url: str, timeout: float = 8.0) -> tuple[bool, str]:
    """通过当前代理配置（或直连）做一次轻量 HTTP 连通性探测。"""
    handlers = urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}) if proxy_url else urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(handlers)
    try:
        with opener.open(urllib.request.Request(url, method="GET"), timeout=timeout) as resp:
            return True, f"HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return True, f"HTTP {exc.code}（站点已响应）"
    except Exception as exc:
        return False, _short_text(str(exc), 140)


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=254)


class VerifyRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=100)
    code: str = Field(..., min_length=4, max_length=20)


class CancelRequest(BaseModel):
    session_id: str = Field("", max_length=100)
    email: str = Field("", max_length=254)


class SeatPool:
    """内存席位池：每个席位持有一个独立浏览器上下文（本机或云端会话）。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.seats: list[Seat] = [Seat(seat_id=i + 1) for i in range(config.seat_count)]
        self.sessions: dict[str, Session] = {}
        self.logs: deque[dict[str, str]] = deque(maxlen=config.log_buffer_size)
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.backend = BrowserBackend(config, self.log)
        self._lock = asyncio.Lock()
        self._watchdog_task: asyncio.Task[None] | None = None
        self._reset_tasks: set[asyncio.Task[None]] = set()
        self._reachability_cache: tuple[float, bool, str] | None = None
        self.fallback_active: bool = False
        self._missing_cloud_hint_logged: bool = False

    def log(self, message: str) -> None:
        entry = {
            "ts": datetime.now().strftime("%H:%M:%S"),
            "message": message,
        }
        self.logs.append(entry)
        print(f"[{entry['ts']}] {message}", flush=True)

    async def start(self) -> None:
        proxy_info = (
            f"，本机代理：{self.config.proxy_url}"
            if self.config.browser_provider == "local" and self.config.proxy_url
            else "，未使用本机代理"
        )
        self.log(
            f"席位池启动：{len(self.seats)} 个席位，后端 {self.config.browser_provider}，"
            f"超时 {self.config.session_timeout_seconds}s{proxy_info}"
        )
        try:
            await self.backend.start()
        except Exception as exc:
            self.log(f"浏览器后端启动失败：{_short_text(str(exc), 240)}")
        await self.maybe_auto_fallback()
        reachable, detail = await self.probe_reachability()
        if reachable:
            self.log(f"连通性检测通过：{detail}")
        else:
            self.log(f"警告：连通性检测未通过（{detail}）")
        self._watchdog_task = asyncio.create_task(self._watchdog(), name="seat-watchdog")

    async def stop(self) -> None:
        if self._watchdog_task:
            self._watchdog_task.cancel()
        for task in list(self._reset_tasks):
            task.cancel()
        for task in list(self.tasks.values()):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        await self.backend.stop()
        self.log("席位池已停止")

    def _on_release(self, seat: Seat, session: Session, success: bool, error_message: str) -> None:
        """席位释放回调：成功短暂显示「已完成」后回到「空闲」，异常保留「异常」标记但仍可分配。"""
        seat.available = True
        if success:
            seat.status = SeatState.COMPLETED
            seat.last_error = None
            task = asyncio.create_task(self._reset_completed_seat(seat))
            self._reset_tasks.add(task)
            task.add_done_callback(self._reset_tasks.discard)
        else:
            seat.status = SeatState.ERROR
            seat.last_error = error_message[:300]

    async def _reset_completed_seat(self, seat: Seat) -> None:
        try:
            await asyncio.sleep(3)
            if seat.available and seat.session_id is None and seat.status == SeatState.COMPLETED:
                seat.status = SeatState.IDLE
        except asyncio.CancelledError:
            pass

    def _prune_sessions(self) -> None:
        if len(self.sessions) <= MAX_SESSIONS_IN_MEMORY:
            return
        terminal = [
            (s.started_monotonic, sid)
            for sid, s in self.sessions.items()
            if s.status in TERMINAL_STATES
        ]
        terminal.sort()
        for _, sid in terminal[: len(self.sessions) - MAX_SESSIONS_IN_MEMORY]:
            self.sessions.pop(sid, None)
            self.tasks.pop(sid, None)

    async def probe_reachability(self) -> tuple[bool, str]:
        """按当前浏览器后端探测出口：本机模式测 Muse，云端模式测云厂商 API。"""
        if self.config.browser_provider == "local":
            return await asyncio.to_thread(
                check_target_reachable, self.config.muse_register_url, self.config.proxy_url, 5.0
            )
        return await asyncio.to_thread(check_provider_reachable, self.config, 5.0)

    async def _switch_provider(self, provider: str, reason: str) -> tuple[bool, str]:
        """运行时切换整个席位池的浏览器后端；存在活跃会话时拒绝切换以保证安全。"""
        async with self._lock:
            active = [s for s in self.sessions.values() if s.status in ACTIVE_STATES]
            if active:
                return False, f"仍有 {len(active)} 个进行中的会话，暂不切换后端"

            probe_config = replace(self.config, browser_provider=provider)
            ok, detail = await asyncio.to_thread(check_provider_reachable, probe_config, 5.0)
            if not ok:
                return False, detail

            old_provider = self.config.browser_provider
            await self.backend.stop()
            self.config.browser_provider = provider
            self.backend = BrowserBackend(self.config, self.log)
            try:
                await self.backend.start()
            except Exception as exc:
                self.config.browser_provider = old_provider
                self.backend = BrowserBackend(self.config, self.log)
                await self.backend.start()
                return False, f"切换后浏览器后端启动失败：{_short_text(str(exc), 160)}"

            self.fallback_active = provider != "local"
            self._reachability_cache = None
            self.log(f"自动降级：本地出口不可达（{reason}），已切换至 {provider}（{detail}）")
            return True, detail

    async def maybe_auto_fallback(self, local_detail: str | None = None) -> bool:
        """本地模式探测不可达时，自动切换到已配置凭证的云端浏览器。"""
        if self.config.browser_provider != "local" or not self.config.auto_fallback_cloud:
            return False
        if local_detail is None:
            reachable, local_detail = await asyncio.to_thread(
                check_target_reachable, self.config.muse_register_url, self.config.proxy_url, 5.0
            )
            if reachable:
                return False
        candidate = pick_cloud_fallback(self.config)
        if not candidate:
            if not self._missing_cloud_hint_logged:
                self.log(
                    "自动降级未启用：本地出口不可达且未检测到云端凭证；"
                    "可在 .env 中配置 BROWSER_USE_API_KEY 或 LEXMOUNT_API_KEY / LEXMOUNT_PROJECT_ID 启用自动切换"
                )
                self._missing_cloud_hint_logged = True
            return False
        ok, detail = await self._switch_provider(candidate, local_detail)
        if not ok:
            self.log(f"自动降级至 {candidate} 未成功：{_short_text(detail, 180)}")
        return ok

    async def _ensure_reachable(self) -> None:
        """提交注册前快速探测出口，不可达时尝试自动降级云端，仍失败则快速返回 503。"""
        now = time.monotonic()
        cached = self._reachability_cache
        if cached and now - cached[0] < 30 and cached[1]:
            return
        reachable, detail = await self.probe_reachability()
        self._reachability_cache = (now, reachable, detail)
        if not reachable and self.config.browser_provider == "local":
            if await self.maybe_auto_fallback(local_detail=detail):
                reachable, detail = await self.probe_reachability()
                self._reachability_cache = (time.monotonic(), reachable, detail)
        if not reachable:
            if self.config.browser_provider == "local":
                if self.config.auto_fallback_cloud and pick_cloud_fallback(self.config):
                    hint = "自动降级云端失败，请检查云端凭证与额度"
                elif self.config.proxy_url:
                    hint = "请检查 PROXY_URL 是否可用，或配置云端凭证启用自动降级"
                else:
                    hint = "请配置 PROXY_URL，或配置 BROWSER_USE_API_KEY / LEXMOUNT_* 以启用自动降级云端"
                prefix = f"无法连接 Muse 站点（{detail}）；"
            else:
                if ("地区限制" in detail or "client_ip_geo_blocked" in detail
                        or "not available from this region" in detail):
                    hint = "云端浏览器凭证有效，但当前出口 IP 被地区限制，需更换海外出口（如 Cloudflare Workers 代理或 Render 美国机房）"
                else:
                    hint = "请检查云端浏览器凭证与额度后重启服务"
                prefix = "云端浏览器未就绪："
            self.log(f"快速拦截：{prefix}{hint}（{detail}）")
            raise HTTPException(status_code=503, detail=f"{prefix}{hint}（{detail}）")

    async def allocate(self, email: str) -> tuple[str, int]:
        await self._ensure_reachable()
        async with self._lock:
            active = [s for s in self.sessions.values() if s.status in ACTIVE_STATES and s.email.lower() == email.lower()]
            if active:
                raise HTTPException(status_code=409, detail="该邮箱已有一个进行中的注册会话，请勿重复提交")

            seat = next((s for s in self.seats if s.available and s.status == SeatState.IDLE), None)
            if seat is None:
                seat = next((s for s in self.seats if s.available), None)
            if seat is None:
                raise HTTPException(status_code=503, detail="所有席位均被占用，请稍后重试")

            session_id = uuid.uuid4().hex[:16]
            now = time.monotonic()
            session = Session(
                session_id=session_id,
                seat_id=seat.seat_id,
                email=email,
                started_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                updated_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                started_monotonic=now,
            )
            seat.available = False
            seat.status = SeatState.PROCESSING
            seat.session_id = session_id
            seat.email = email
            seat.started_at = session.started_at
            seat.started_monotonic = now
            seat.last_error = None

            self.sessions[session_id] = session
            self.log(f"[{seat.seat_id}号席位] 开始处理 {email}，会话 {session_id}")
            task = asyncio.create_task(
                run_registration(
                    backend=self.backend,
                    config=self.config,
                    seat=seat,
                    session=session,
                    log=self.log,
                    on_release=self._on_release,
                ),
                name=f"register-{session_id}",
            )
            self.tasks[session_id] = task
            self._prune_sessions()
            return session_id, seat.seat_id

    async def verify(self, session_id: str, code: str) -> dict[str, Any]:
        session = self.sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="会话不存在或已清理")
        if session.status != SessionState.WAITING_CODE:
            raise HTTPException(
                status_code=409,
                detail=f"当前会话状态为 {session.status.value}，无法提交验证码（{session.message}）",
            )
        session.code = code
        session.code_ready.set()
        try:
            await asyncio.wait_for(session.done_event.wait(), timeout=90)
        except asyncio.TimeoutError as exc:
            raise HTTPException(status_code=504, detail="验证码已提交，Muse 页面仍在处理中，请查询会话状态") from exc

        success = session.status == SessionState.COMPLETED
        return {
            "session_id": session_id,
            "seat_id": session.seat_id,
            "email": session.email,
            "status": session.status.value,
            "success": success,
            "message": session.message,
            "redeem_notice": REDEEM_NOTICE if success else None,
        }

    async def cancel(self, session_id: str = "", email: str = "") -> dict[str, Any]:
        """主动取消进行中的会话并立即释放席位，无需等待超时清理。"""
        session_id = session_id.strip()
        email = email.strip().lower()
        session = self.sessions.get(session_id) if session_id else None
        if session is None and email:
            matches = [
                s for s in self.sessions.values()
                if s.status in ACTIVE_STATES and s.email.lower() == email
            ]
            if matches:
                session = max(matches, key=lambda s: s.started_monotonic)
        if session is None:
            return {"cancelled": False, "message": "没有找到进行中的会话"}
        if session.status not in ACTIVE_STATES:
            return {
                "cancelled": False,
                "session_id": session.session_id,
                "message": f"会话已结束（{session.status.value}），无需取消",
            }
        session.cancelled = True
        session.set_status(SessionState.FAILED, "用户主动取消，席位已释放")
        session.code_ready.set()
        session.done_event.set()
        task = self.tasks.get(session.session_id)
        if task and not task.done():
            task.cancel()
        self.log(f"[{session.seat_id}号席位] 用户主动取消会话 {session.session_id}，立即释放席位")
        return {
            "cancelled": True,
            "session_id": session.session_id,
            "seat_id": session.seat_id,
            "message": "已取消，席位已释放，可重新提交",
        }

    def get_seats_payload(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "seats": [seat.to_dict(now) for seat in self.seats],
            "seat_count": len(self.seats),
            "browser_provider": self.config.browser_provider,
            "fallback_active": self.fallback_active,
            "auto_fallback_enabled": self.config.auto_fallback_cloud,
            "cloud_fallback_candidate": pick_cloud_fallback(self.config),
            "proxy_configured": bool(self.config.proxy_url),
            "session_timeout_seconds": self.config.session_timeout_seconds,
            "server_time": datetime.now().astimezone().isoformat(timespec="seconds"),
            "logs": list(self.logs)[-30:],
        }

    def get_session_payload(self, session_id: str) -> dict[str, Any]:
        session = self.sessions.get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="会话不存在或已清理")
        return session.to_dict(self.config.session_timeout_seconds)

    async def _watchdog(self) -> None:
        """兜底看门狗：清理异常卡死的会话，确保席位不会永久泄漏。"""
        try:
            while True:
                await asyncio.sleep(1)
                now = time.monotonic()
                for session in list(self.sessions.values()):
                    if session.status not in ACTIVE_STATES:
                        continue
                    if now - session.started_monotonic > self.config.session_timeout_seconds + 10:
                        session.timed_out = True
                        session.set_status(SessionState.TIMEOUT, "会话超时，强制清理浏览器上下文并释放席位")
                        session.code_ready.set()
                        session.done_event.set()
                        task = self.tasks.get(session.session_id)
                        if task and not task.done():
                            task.cancel()
                        self.log(f"[{session.seat_id}号席位] 看门狗强制清理超时会话 {session.session_id}")
        except asyncio.CancelledError:
            pass


config = load_config()
pool = SeatPool(config)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await pool.start()
    try:
        yield
    finally:
        await pool.stop()


app = FastAPI(title="Muse 注册辅助", version="1.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def no_cache_middleware(request, call_next):
    """避免部署更新后浏览器继续使用旧版前端或缓存诊断结果。"""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    return response


@app.post("/api/register")
async def api_register(payload: RegisterRequest) -> dict[str, Any]:
    email = payload.email.strip()
    if not EMAIL_RE.fullmatch(email):
        raise HTTPException(status_code=422, detail="请输入有效的邮箱地址")
    session_id, seat_id = await pool.allocate(email)
    return {"session_id": session_id, "seat_id": seat_id}


@app.post("/api/verify")
async def api_verify(payload: VerifyRequest) -> dict[str, Any]:
    code = payload.code.strip().replace(" ", "")
    if not CODE_RE.fullmatch(code):
        raise HTTPException(status_code=422, detail="验证码应为 4-12 位字母或数字")
    return await pool.verify(payload.session_id.strip(), code)


@app.post("/api/cancel")
async def api_cancel(payload: CancelRequest) -> dict[str, Any]:
    return await pool.cancel(payload.session_id, payload.email)


@app.get("/api/seats")
async def api_seats() -> dict[str, Any]:
    return pool.get_seats_payload()


@app.get("/api/diagnostics")
async def api_diagnostics() -> dict[str, Any]:
    await pool.maybe_auto_fallback()
    reachable, detail = await pool.probe_reachability()
    pool._reachability_cache = (time.monotonic(), reachable, detail)
    return {
        "target": config.muse_register_url,
        "browser_provider": config.browser_provider,
        "fallback_active": pool.fallback_active,
        "auto_fallback_enabled": config.auto_fallback_cloud,
        "cloud_fallback_candidate": pick_cloud_fallback(config),
        "proxy_configured": bool(config.proxy_url),
        "reachable": reachable,
        "detail": detail,
    }


@app.get("/api/session/{session_id}")
async def api_session(session_id: str) -> dict[str, Any]:
    return pool.get_session_payload(session_id)


@app.get("/")
@app.get("/index.html")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html", media_type="text/html; charset=utf-8")
