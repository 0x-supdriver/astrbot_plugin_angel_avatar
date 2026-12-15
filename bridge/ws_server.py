"""基于 aiohttp.web 的 WebSocket 服务端（端口默认 6199，根路径 /，首帧 auth 鉴权）。"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from aiohttp import WSMsgType, web

from .action_dispatcher import ActionDispatcher
from .envelope_handler import BridgeEnvelopeHandler, EventCallback
from .instance_registry import InstanceRegistry, LiveConnection
from .protocol import (
    CONN_MODE_MOD_TO_BOT,
    MSG_AUTH,
    ProtocolError,
    build_auth_result,
    check_protocol_range,
    extract_astrbot_id,
    normalize_connection_mode,
    normalize_ws_path,
    parse_envelope,
    verify_token,
)


class BridgeWebSocketServer:
    """监听模组长连接并路由上行消息。"""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        token: str,
        path: str = "/",
        registry: InstanceRegistry,
        dispatcher: ActionDispatcher,
        on_game_event: EventCallback,
        logger: Any,
        auth_timeout_sec: float = 10.0,
        policy_provider: Callable[[], dict[str, Any]] | None = None,
        on_connect: Callable[[str], Awaitable[None]] | None = None,
        on_disconnect: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.token = token
        norm_path, _ = normalize_ws_path(path)
        self.path = norm_path
        self.registry = registry
        self.dispatcher = dispatcher
        self.on_game_event = on_game_event
        self.logger = logger
        self.auth_timeout_sec = auth_timeout_sec
        self.policy_provider = policy_provider
        self.on_connect = on_connect
        self.on_disconnect = on_disconnect
        self._envelope_handler = BridgeEnvelopeHandler(
            dispatcher=dispatcher,
            on_game_event=on_game_event,
            logger=logger,
            registry=registry,
        )

        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._actual_port: int | None = None

    @property
    def actual_port(self) -> int:
        return self._actual_port if self._actual_port is not None else self.port

    def update_token(self, token: str) -> None:
        self.token = token

    async def start(self) -> None:
        self._app = web.Application()
        self._app.router.add_get(self.path, self._handle_ws)
        if self.path != "/":
            self._app.router.add_get(self.path + "/", self._handle_ws)
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        if self._site._server and self._site._server.sockets:
            self._actual_port = self._site._server.sockets[0].getsockname()[1]
        self.logger.info(
            f"[angel_avatar] WebSocket 服务已启动: ws://{self.host}:{self.actual_port}{self.path}"
        )

    async def close(self) -> None:
        for astrbot_id in list(self.registry.list_online_ids()):
            conn = self.registry.get_connection(astrbot_id)
            if conn:
                try:
                    await conn.close_ws(1001, "server shutting down")
                except Exception:
                    pass
                self.registry.unregister_connection(astrbot_id, conn)
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
            self._app = None
        self.logger.info("[angel_avatar] WebSocket 服务已停止")

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=1024 * 1024)
        await ws.prepare(request)

        astrbot_id = ""
        conn: LiveConnection | None = None

        try:
            astrbot_id, conn = await self._authenticate(ws)
            if not conn:
                return ws

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await self._handle_text_frame(astrbot_id, conn, msg.data)
                elif msg.type == WSMsgType.BINARY:
                    await self._handle_text_frame(astrbot_id, conn, msg.data)
                elif msg.type == WSMsgType.ERROR:
                    self.logger.warning(
                        f"[angel_avatar] WebSocket({astrbot_id}) 连接异常: {ws.exception()}"
                    )
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.error(f"[angel_avatar] WebSocket 处理异常: {exc}", exc_info=True)
        finally:
            if astrbot_id and conn is not None:
                self.registry.unregister_connection(astrbot_id, conn)
                self.logger.info(f"[angel_avatar] 假人 '{astrbot_id}' 已断开连接")
                if self.registry.get_connection(astrbot_id) is None and self.on_disconnect is not None:
                    try:
                        await self.on_disconnect(astrbot_id)
                    except Exception as exc:
                        self.logger.debug(f"[angel_avatar] 断连清理回调异常({astrbot_id}): {exc}")
        return ws

    async def _authenticate(
        self, ws: web.WebSocketResponse
    ) -> tuple[str, LiveConnection | None]:
        """校验首帧 auth；失败后发送 auth_result(ok=False) 并关闭。"""
        try:
            first_msg = await asyncio.wait_for(ws.receive(), timeout=self.auth_timeout_sec)
        except asyncio.TimeoutError:
            await self._send_safe(
                ws, build_auth_result(ok=False, error="首帧 auth 超时").to_json()
            )
            await ws.close(code=4001, message=b"auth timeout")
            return "", None

        if first_msg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):
            await ws.close(code=4001, message=b"expected auth frame")
            return "", None

        try:
            env = parse_envelope(first_msg.data)
        except ProtocolError as exc:
            await self._send_safe(
                ws, build_auth_result(ok=False, error=exc.message).to_json()
            )
            await ws.close(code=4002, message=exc.code.encode("utf-8"))
            return "", None

        if env.type != MSG_AUTH:
            await self._send_safe(
                ws,
                build_auth_result(ok=False, error="首帧必须为 auth").to_json(),
            )
            await ws.close(code=4002, message=b"first frame must be auth")
            return "", None

        if not verify_token(self.token, env.payload.get("token")):
            await self._send_safe(
                ws,
                build_auth_result(
                    ok=False, error="token 无效或服务端尚未配置 ws_token"
                ).to_json(),
            )
            await ws.close(code=4003, message=b"unauthorized")
            return "", None

        ok_proto, proto_err = check_protocol_range(env.payload)
        if not ok_proto:
            await self._send_safe(
                ws, build_auth_result(ok=False, error=proto_err).to_json()
            )
            await ws.close(code=4004, message=b"incompatible protocol")
            return "", None

        astrbot_id = extract_astrbot_id(env.payload)
        bot = self.registry.get_bot(astrbot_id)
        if bot is None or not bot.enabled:
            known = ", ".join(b.astrbot_id for b in self.registry.list_bots() if b.enabled)
            await self._send_safe(
                ws,
                build_auth_result(
                    ok=False,
                    error=f"未识别或未启用的 astrbot_id={astrbot_id!r}，请在插件配置面板核对可用 ID（当前已启用: {known or '无'}）",
                ).to_json(),
            )
            await ws.close(code=4003, message=b"unknown astrbot_id")
            return "", None

        bot_mode = normalize_connection_mode(getattr(bot, "connection_mode", CONN_MODE_MOD_TO_BOT))
        if bot_mode != CONN_MODE_MOD_TO_BOT:
            await self._send_safe(
                ws,
                build_auth_result(
                    ok=False,
                    error=f"假人 {astrbot_id!r} 当前已配置为反向连接模式 ({bot_mode})，不接受模组正向接入",
                ).to_json(),
            )
            await ws.close(code=4003, message=b"bot configured for reverse mode")
            return "", None

        async def _send(text: str) -> None:
            await ws.send_str(text)

        async def _close(code: int, reason: str) -> None:
            await ws.close(code=code, message=reason.encode("utf-8", errors="ignore"))

        conn = LiveConnection(
            astrbot_id=astrbot_id,
            send_text=_send,
            close_ws=_close,
            metadata={
                "client": env.payload.get("client", "angel-avatar"),
                "mc_version": env.payload.get("mc_version", ""),
                "mod_version": env.payload.get("mod_version", ""),
                "player_id": env.payload.get("player_id", ""),
                "display_name": env.payload.get("display_name") or env.payload.get("player_name") or "",
            },
        )
        registered = await self.registry.register_connection(conn)
        if not registered:
            await self._send_safe(
                ws,
                build_auth_result(
                    ok=False,
                    astrbot_id=astrbot_id,
                    error="already_connected",
                ).to_json(),
            )
            await ws.close(code=4009, message=b"already_connected")
            self.logger.info(
                f"[angel_avatar] 拒绝重复正向连接 '{astrbot_id}'（已有健康连接占用，返回 already_connected）"
            )
            return "", None

        snap = self.registry.get_snapshot(astrbot_id)
        init_pid = str(conn.metadata.get("player_id") or "").strip()
        init_dname = str(conn.metadata.get("display_name") or "").strip()
        if init_pid:
            snap.mc_player_id = init_pid
        if init_dname:
            snap.mc_display_name = init_dname
        if self.on_connect is not None:
            try:
                await self.on_connect(astrbot_id)
            except Exception as exc:
                self.logger.debug(f"[angel_avatar] on_connect 回调异常({astrbot_id}): {exc}")

        policy = self.policy_provider() if self.policy_provider else None
        await ws.send_str(
            build_auth_result(ok=True, astrbot_id=astrbot_id, plugin_policy=policy).to_json()
        )
        self.logger.info(
            f"[angel_avatar] 假人 '{astrbot_id}'({bot.display_name}) 鉴权接入成功"
        )
        return astrbot_id, conn

    async def _handle_text_frame(
        self, astrbot_id: str, conn: LiveConnection, raw: str | bytes
    ) -> None:
        await self._envelope_handler.handle_frame(astrbot_id, conn, raw)

    @staticmethod
    async def _send_safe(ws: web.WebSocketResponse, text: str) -> None:
        if not ws.closed:
            try:
                await ws.send_str(text)
            except Exception:
                pass
