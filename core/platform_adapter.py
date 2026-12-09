"""虚拟平台适配器：让 AstrBot 的主动发送（send_message_to_user / cron 投递等）能找到 angelavatar 平台。

本插件自己维护 WebSocket 服务并向事件队列推送合成事件，从未注册真实平台实例，
导致 ``Context.send_message`` 遍历 ``platform_manager.platform_insts`` 时找不到
``angelavatar``。该适配器不接管任何收发循环，仅把「发给某假人会话的文本」转成游戏内 say。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from astrbot.api.platform import Platform, PlatformMetadata
from astrbot.core.message.components import Plain
from astrbot.core.platform.platform import PlatformStatus

from .platform_utils import AVATAR_PLATFORM_ID

SayCallback = Callable[[str, str], Awaitable[None]]


class AngelAvatarPlatform(Platform):
    def __init__(self, event_queue: asyncio.Queue, say_callback: SayCallback) -> None:
        super().__init__({"id": AVATAR_PLATFORM_ID, "type": AVATAR_PLATFORM_ID}, event_queue)
        self._say_callback = say_callback
        self._stop = asyncio.Event()
        self.status = PlatformStatus.RUNNING

    def meta(self) -> PlatformMetadata:
        return PlatformMetadata(
            name=AVATAR_PLATFORM_ID,
            description="Angel Avatar Minecraft Bridge (virtual platform)",
            id=AVATAR_PLATFORM_ID,
            support_streaming_message=False,
            support_proactive_message=True,
        )

    async def run(self) -> None:
        await self._stop.wait()

    async def terminate(self) -> None:
        self._stop.set()
        self.status = PlatformStatus.STOPPED

    async def send_by_session(self, session: Any, message_chain: Any) -> None:
        await super().send_by_session(session, message_chain)
        bot_id = str(getattr(session, "session_id", "") or "").strip()
        if not bot_id:
            return
        texts = [
            comp.text.strip()
            for comp in (getattr(message_chain, "chain", None) or [])
            if isinstance(comp, Plain) and getattr(comp, "text", None) and comp.text.strip()
        ]
        if texts:
            await self._say_callback(bot_id, " ".join(texts))
