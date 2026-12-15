"""基于 aiohttp 的反向 WebSocket 客户端管理器（BOT_TO_MOD_WS / BOT_TO_MOD_WSS）。

按模组 1.1.5-beta 联调契约：
- 初始 HTTP WebSocket Upgrade 请求携带 ``Authorization: Bearer <server_token>``。
- 缺少或空 ``server_token`` 时拒绝建联，绝不回退到插件全局 ``ws_token``。
- 禁止连接 ``0.0.0.0``，禁止在 URL/日志/业务帧中暴露 ``server_token``。
- HTTP 101 升级成功后即视为鉴权完成，直接进入业务帧收发（复用 BridgeEnvelopeHandler）。
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import unquote

import aiohttp
from aiohttp import WSMsgType

from .action_dispatcher import ActionDispatcher
from .envelope_handler import BridgeEnvelopeHandler, EventCallback
from .instance_registry import BotEntry, InstanceRegistry, LiveConnection
from .protocol import (
    is_reverse_connection_mode,
    normalize_connection_mode,
    redact_url,
    validate_mod_ws_url,
)


@dataclass
class _ClientTarget:
    astrbot_id: str
    connection_mode: str
    mod_ws_url: str
    server_token: str

    def signature(self) -> tuple[str, str, str]:
        return (self.connection_mode, self.mod_ws_url, self.server_token)


@dataclass
class ClientLinkStatus:
    state: str = "idle"  # idle / config_error / connecting / connected / auth_rejected / disconnected
    error: str = ""


class BridgeWebSocketClientManager:
    """管理所有配置为 BOT_TO_MOD_WS / BOT_TO_MOD_WSS 的假人出站连接。"""

    def __init__(
        self,
        *,
        registry: InstanceRegistry,
        dispatcher: ActionDispatcher,
        on_game_event: EventCallback,
        logger: Any,
        on_connect: Callable[[str], Awaitable[None]] | None = None,
        on_disconnect: Callable[[str], Awaitable[None]] | None = None,
        initial_backoff_sec: float = 2.0,
        max_backoff_sec: float = 30.0,
        max_reconnect_window_sec: float = 300.0,
        connect_timeout_sec: float = 15.0,
    ) -> None:
        self.registry = registry
        self.dispatcher = dispatcher
        self.on_game_event = on_game_event
        self.logger = logger
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect
        self.initial_backoff_sec = max(0.05, float(initial_backoff_sec))
        self.max_backoff_sec = max(self.initial_backoff_sec, float(max_backoff_sec))
        self.max_reconnect_window_sec = max(0.1, float(max_reconnect_window_sec))
        self.connect_timeout_sec = max(1.0, float(connect_timeout_sec))

        self._envelope_handler = BridgeEnvelopeHandler(
            dispatcher=dispatcher,
            on_game_event=on_game_event,
            logger=logger,
            registry=registry,
        )
        self._session: aiohttp.ClientSession | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._targets: dict[str, _ClientTarget] = {}
        self._statuses: dict[str, ClientLinkStatus] = {}
        self._desired_online: set[str] = set()
        self._closed = False

    def is_active(self, astrbot_id: str) -> bool:
        return (astrbot_id or "").strip() in self._desired_online

    def get_status(self, astrbot_id: str) -> dict[str, Any]:
        aid = (astrbot_id or "").strip()
        st = self._statuses.get(aid)
        if st is None:
            return {"state": "idle", "error": "", "active": aid in self._desired_online}
        return {"state": st.state, "error": st.error, "active": aid in self._desired_online}

    def _validate_target(self, bot: BotEntry) -> tuple[_ClientTarget | None, str | None]:
        mode = normalize_connection_mode(getattr(bot, "connection_mode", ""))
        if not bot.enabled:
            return None, "该假人当前未启用"
        if not is_reverse_connection_mode(mode):
            return None, f"该假人当前模式为 {mode}，仅 BOT_TO_MOD_WS / BOT_TO_MOD_WSS 支持手动上线"

        valid_url, url_err = bot.resolved_mod_ws_url()
        if url_err:
            return None, url_err
        token = str(getattr(bot, "server_token", "") or "").strip()
        if not token:
            return None, "缺少目标 MC 服务器签发的 server_token，无法上线（不会回退使用全局 ws_token）"

        return (
            _ClientTarget(
                astrbot_id=bot.astrbot_id,
                connection_mode=mode,
                mod_ws_url=valid_url,
                server_token=token,
            ),
            None,
        )

    async def connect_bot(self, bot: BotEntry) -> tuple[bool, str]:
        """手动触发单个反向模式假人上线。"""
        if self._closed:
            return False, "反向客户端管理器已关闭"

        aid = bot.astrbot_id
        target, err = self._validate_target(bot)
        if target is None:
            self._desired_online.discard(aid)
            await self._stop_bot_task(aid)
            self._statuses[aid] = ClientLinkStatus(state="config_error", error=err or "配置无效")
            return False, err or "配置无效"

        existing = self._targets.get(aid)
        self._desired_online.add(aid)
        # 仅在当前已真实在线且配置未变时复用；若正在重连或已超时，点击上线将重置退避与 5 分钟总时限
        if (
            existing is not None
            and existing.signature() == target.signature()
            and self.registry.get_connection(aid) is not None
        ):
            task = self._tasks.get(aid)
            if task is not None and not task.done():
                return True, f"假人 '{aid}' 当前已在线"

        await self._stop_bot_task(aid)
        self._targets[aid] = target
        self._statuses[aid] = ClientLinkStatus(state="connecting", error="")
        self._tasks[aid] = asyncio.create_task(
            self._run_bot_loop(target),
            name=f"angel_avatar_ws_client_{aid}",
        )
        return True, f"已发起假人 '{aid}' 上线连接（断线重连总时限 {int(self.max_reconnect_window_sec)}s）"

    async def disconnect_bot(self, astrbot_id: str) -> None:
        """手动下线单个反向模式假人，立即停止连接与重连。"""
        aid = (astrbot_id or "").strip()
        if not aid:
            return
        self._desired_online.discard(aid)
        await self._stop_bot_task(aid)
        self._statuses[aid] = ClientLinkStatus(state="idle", error="")

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=None, connect=self.connect_timeout_sec)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def sync_bots(self, bots: list[BotEntry]) -> None:
        """同步配置变更：不自动发起新连接，仅维护/清理已手动上线的反向假人。"""
        if self._closed:
            return

        bot_map = {b.astrbot_id: b for b in bots}

        # 清理已删除、禁用、切回正向或配置失效的已上线假人
        for aid in list(self._desired_online):
            bot = bot_map.get(aid)
            if bot is None or not bot.enabled or not is_reverse_connection_mode(
                getattr(bot, "connection_mode", "")
            ):
                self._desired_online.discard(aid)
                await self._stop_bot_task(aid)
                self._statuses.pop(aid, None)
                continue

            target, err = self._validate_target(bot)
            if target is None:
                self._desired_online.discard(aid)
                await self._stop_bot_task(aid)
                self._statuses[aid] = ClientLinkStatus(
                    state="config_error", error=err or "配置无效"
                )
                self.logger.warning(
                    f"[angel_avatar] 假人 '{aid}' 反向配置变更后无效，已自动下线: {err}"
                )
                continue

            existing = self._targets.get(aid)
            if existing is None or existing.signature() != target.signature():
                await self._stop_bot_task(aid)
                self._targets[aid] = target
                self._statuses[aid] = ClientLinkStatus(state="connecting", error="")
                self._tasks[aid] = asyncio.create_task(
                    self._run_bot_loop(target),
                    name=f"angel_avatar_ws_client_{aid}",
                )

        # 清理非反向、已删除、已禁用或配置变更后已修复的残留状态
        for aid in list(self._statuses.keys()):
            bot = bot_map.get(aid)
            if bot is None or not is_reverse_connection_mode(getattr(bot, "connection_mode", "")):
                self._statuses.pop(aid, None)
                continue
            if aid in self._desired_online:
                continue
            st = self._statuses.get(aid)
            if st is None:
                continue
            if not bot.enabled:
                self._statuses.pop(aid, None)
                continue
            if st.state == "config_error":
                target, err = self._validate_target(bot)
                if target is not None:
                    self._statuses.pop(aid, None)
                else:
                    self._statuses[aid] = ClientLinkStatus(
                        state="config_error", error=err or "配置无效"
                    )
            elif st.state in ("auth_rejected", "occupied"):
                # 用户在离线状态下重新保存配置后清除旧鉴权/占用报错，便于重新点击上线验证
                self._statuses.pop(aid, None)

    async def _stop_bot_task(self, astrbot_id: str) -> None:
        self._targets.pop(astrbot_id, None)
        task = self._tasks.pop(astrbot_id, None)
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    async def close(self) -> None:
        self._closed = True
        self._desired_online.clear()
        for aid in list(self._tasks.keys()):
            await self._stop_bot_task(aid)
        self._targets.clear()
        self._statuses.clear()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _run_bot_loop(self, target: _ClientTarget) -> None:
        aid = target.astrbot_id
        safe_url = redact_url(target.mod_ws_url)
        backoff = self.initial_backoff_sec
        reconnect_started_at: float | None = None

        while not self._closed and aid in self._desired_online:
            self._statuses[aid] = ClientLinkStatus(state="connecting", error="")
            conn: LiveConnection | None = None
            connected_once = False
            last_state = "disconnected"
            try:
                session = await self._ensure_session()
                headers = {"Authorization": f"Bearer {target.server_token}"}
                async with session.ws_connect(
                    target.mod_ws_url,
                    headers=headers,
                    heartbeat=30.0,
                    max_msg_size=1024 * 1024,
                    autoping=True,
                ) as ws:
                    connected_once = True
                    backoff = self.initial_backoff_sec
                    reconnect_started_at = None
                    self._statuses[aid] = ClientLinkStatus(state="connected", error="")

                    async def _send(text: str) -> None:
                        await ws.send_str(text)

                    async def _close(code: int, reason: str) -> None:
                        await ws.close(
                            code=code,
                            message=reason.encode("utf-8", errors="ignore"),
                        )

                    resp_headers = getattr(getattr(ws, "_response", None), "headers", None) or {}
                    raw_hdr_pid = str(resp_headers.get("X-Avatar-Player-Id") or "").strip()
                    raw_hdr_dname = str(resp_headers.get("X-Avatar-Display-Name") or "").strip()
                    decoded_dname = unquote(raw_hdr_dname).strip() if raw_hdr_dname else ""
                    fallback_pid = str(getattr(self.registry.get_bot(aid), "mod_player_id", "") or "").strip()
                    resolved_pid = raw_hdr_pid or fallback_pid

                    conn = LiveConnection(
                        astrbot_id=aid,
                        send_text=_send,
                        close_ws=_close,
                        metadata={
                            "direction": target.connection_mode,
                            "remote_url": safe_url,
                            "player_id": resolved_pid,
                            "display_name": decoded_dname,
                        },
                    )
                    registered = await self.registry.register_connection(conn)
                    if not registered:
                        conn = None
                        last_state = "occupied"
                        self._statuses[aid] = ClientLinkStatus(
                            state="occupied",
                            error="本地该假人已有活跃连接占用，稍后重试",
                        )
                        await ws.close(code=4009, message=b"already_connected")
                        break
                    snap = self.registry.get_snapshot(aid)
                    if resolved_pid:
                        snap.mc_player_id = resolved_pid
                    if decoded_dname:
                        snap.mc_display_name = decoded_dname
                    if self.on_connect is not None:
                        try:
                            await self.on_connect(aid)
                        except Exception as exc:
                            self.logger.debug(f"[angel_avatar] 反向 on_connect 回调异常({aid}): {exc}")
                    self.logger.info(
                        f"[angel_avatar] 假人 '{aid}' 反向连接已建立 ({target.connection_mode} -> {safe_url})"
                    )

                    async for msg in ws:
                        if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                            await self._envelope_handler.handle_frame(aid, conn, msg.data)
                        elif msg.type == WSMsgType.ERROR:
                            self.logger.warning(
                                f"[angel_avatar] 假人 '{aid}' 反向连接异常({safe_url}): {ws.exception()}"
                            )
                            break

                self._statuses[aid] = ClientLinkStatus(
                    state="disconnected", error="对端关闭连接，等待重连"
                )
            except asyncio.CancelledError:
                raise
            except aiohttp.WSServerHandshakeError as exc:
                status_code = getattr(exc, "status", 0)
                if status_code in (401, 403):
                    last_state = "auth_rejected"
                    err_msg = f"握手鉴权被拒绝 (HTTP {status_code})，请核对目标 MC 服务器的 Server Token"
                    self._statuses[aid] = ClientLinkStatus(state="auth_rejected", error=err_msg)
                    self.logger.warning(
                        f"[angel_avatar] 假人 '{aid}' 反向握手失败({safe_url}): {err_msg}"
                    )
                    backoff = self.max_backoff_sec
                elif status_code == 409:
                    last_state = "occupied"
                    err_msg = "目标假人已被其他实例占用 (HTTP 409)，等待退避重试"
                    self._statuses[aid] = ClientLinkStatus(state="occupied", error=err_msg)
                    self.logger.info(
                        f"[angel_avatar] 假人 '{aid}' 反向握手被占用({safe_url}): {err_msg}"
                    )
                else:
                    err_msg = f"WebSocket 握手失败 (HTTP {status_code})"
                    self._statuses[aid] = ClientLinkStatus(state="disconnected", error=err_msg)
                    self.logger.warning(
                        f"[angel_avatar] 假人 '{aid}' 反向连接失败({safe_url}): {err_msg}"
                    )
            except Exception as exc:
                err_msg = f"连接失败: {type(exc).__name__}"
                self._statuses[aid] = ClientLinkStatus(state="disconnected", error=err_msg)
                exc_text = str(exc)
                if target.server_token:
                    exc_text = exc_text.replace(target.server_token, "***")
                self.logger.warning(
                    f"[angel_avatar] 假人 '{aid}' 反向连接异常({safe_url}): {type(exc).__name__}: {exc_text}"
                )
            finally:
                if conn is not None:
                    self.registry.unregister_connection(aid, conn)
                    self.logger.info(f"[angel_avatar] 假人 '{aid}' 反向连接已断开 ({safe_url})")
                    if (
                        self.registry.get_connection(aid) is None
                        and self.on_disconnect is not None
                    ):
                        try:
                            await self.on_disconnect(aid)
                        except Exception as exc:
                            self.logger.debug(
                                f"[angel_avatar] 反向断连清理回调异常({aid}): {exc}"
                            )

            if self._closed or aid not in self._desired_online:
                break

            now = time.monotonic()
            if reconnect_started_at is None:
                reconnect_started_at = now
            elapsed = now - reconnect_started_at
            remaining = self.max_reconnect_window_sec - elapsed
            if remaining <= 0:
                self._desired_online.discard(aid)
                self._targets.pop(aid, None)
                self._tasks.pop(aid, None)
                timeout_msg = (
                    f"连续重连已达 {int(self.max_reconnect_window_sec)}s 上限仍未恢复，"
                    "已自动停止重连；请检查对端后重新点击「上线」"
                )
                self._statuses[aid] = ClientLinkStatus(state=last_state, error=timeout_msg)
                self.logger.warning(f"[angel_avatar] 假人 '{aid}' {timeout_msg} ({safe_url})")
                break

            base_wait = self.initial_backoff_sec if connected_once else backoff
            jitter = random.uniform(0.0, min(1.0, base_wait * 0.2))
            wait_sec = min(base_wait + jitter, remaining)
            await asyncio.sleep(wait_sec)
            backoff = min(self.max_backoff_sec, backoff * 2.0)
