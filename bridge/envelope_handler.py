"""正向服务端与反向客户端共享的 WebSocket 业务信封分发器。"""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from .action_dispatcher import ActionDispatcher
from .instance_registry import InstanceRegistry, LiveConnection
try:
    from ..core.event_registry import GAME_EVENT_REGISTRY
except ImportError:
    from core.event_registry import GAME_EVENT_REGISTRY
from .protocol import (
    DIR_S2C,
    MSG_BATCH,
    MSG_EVENT,
    MSG_HEARTBEAT,
    MSG_STATE_REPORT,
    Envelope,
    ProtocolError,
    build_error,
    build_task_ack,
    make_envelope,
    parse_envelope,
)

EventCallback = Callable[[str, Envelope], Awaitable[None]]


class BridgeEnvelopeHandler:
    """统一处理模组发来的业务帧（不随建联方向改变）。"""

    def __init__(
        self,
        *,
        dispatcher: ActionDispatcher,
        on_game_event: EventCallback,
        logger: Any,
        registry: InstanceRegistry | None = None,
    ) -> None:
        self.dispatcher = dispatcher
        self.on_game_event = on_game_event
        self.logger = logger
        self.registry = registry

    async def handle_frame(
        self, astrbot_id: str, conn: LiveConnection, raw: str | bytes
    ) -> None:
        try:
            env = parse_envelope(raw)
        except ProtocolError as exc:
            await conn.send_text(build_error(exc.code, exc.message).to_json())
            return
        await self.dispatch_envelope(astrbot_id, conn, env)

    async def dispatch_envelope(
        self, astrbot_id: str, conn: LiveConnection, env: Envelope
    ) -> None:
        # 旧连接隔离：若注册表当前活跃连接已不是此 conn，忽略迟到业务帧
        if self.registry is not None:
            current = self.registry.get_connection(astrbot_id)
            if current is not None and current is not conn:
                return

        if env.type == MSG_HEARTBEAT:
            conn.last_heartbeat_at = time.time()
            reply = make_envelope(
                MSG_HEARTBEAT,
                {"seq": env.payload.get("seq", 0), "server_ts": int(time.time() * 1000)},
                direction=DIR_S2C,
            )
            await conn.send_text(reply.to_json())
            return

        if env.type == MSG_BATCH:
            items = env.payload.get("items")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    try:
                        sub_env = Envelope(
                            v=env.v,
                            id=str(item.get("id") or env.id),
                            dir=env.dir,
                            type=str(item.get("type") or MSG_STATE_REPORT),
                            ts=int(item.get("ts") or env.ts),
                            payload=dict(item.get("payload") or {}),
                        )
                        await self.dispatch_envelope(astrbot_id, conn, sub_env)
                    except Exception as exc:
                        self.logger.debug(f"[angel_avatar] 跳过无效 batch 项: {exc}")
            return

        if env.type == MSG_EVENT:
            ev_name = str(env.payload.get("event") or env.payload.get("name") or "").strip().lower()
            if GAME_EVENT_REGISTRY.requires_task_ack(ev_name) and self.registry is not None:
                data = env.payload.get("data")
                data_dict = data if isinstance(data, dict) else env.payload
                task_id = str(data_dict.get("task_id") or "").strip()
                if task_id:
                    try:
                        is_first, should_ack = self.registry.record_task_finished(
                            astrbot_id, data_dict
                        )
                    except Exception as exc:
                        # 写缓存失败不发 ACK
                        self.logger.error(
                            f"[angel_avatar] 记录 task_finished({task_id}) 失败，跳过 ACK: {exc}"
                        )
                        return

                    if should_ack:
                        try:
                            await conn.send_text(build_task_ack(task_id).to_json())
                        except Exception as exc:
                            self.logger.debug(
                                f"[angel_avatar] 发送 task_ack({task_id}) 失败: {exc}"
                            )

                    if not is_first:
                        return

                    status = str(data_dict.get("status") or "").strip().lower()
                    should_notify = (
                        bool(data_dict["notify"])
                        if "notify" in data_dict
                        else status == "failed"
                    )
                    if not should_notify:
                        return

            await self.on_game_event(astrbot_id, env)
            return

        if env.type == MSG_STATE_REPORT:
            await self.on_game_event(astrbot_id, env)
            return
