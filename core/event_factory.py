"""合成 AstrMessageEvent 并接入 AstrBot 主管道（方案 A）。"""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable

from astrbot.core.message.components import At, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, Group, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata

try:
    from ..bridge.instance_registry import BotEntry, WorldSnapshot
    from ..bridge.protocol import Envelope
except ImportError:
    from bridge.instance_registry import BotEntry, WorldSnapshot
    from bridge.protocol import Envelope
from .context_builder import (
    ParsedGameInput,
    build_angelheart_context_json,
    format_temp_world_context,
)

SayCallback = Callable[[str, str], Awaitable[None]]

PLATFORM_ID = "angelavatar"
PLATFORM_NAME = "angelavatar"


class AngelAvatarEvent(AstrMessageEvent):
    """代表一条来自 Minecraft 假人的合成消息事件。"""

    def __init__(
        self,
        message_str: str,
        message_obj: AstrBotMessage,
        platform_meta: PlatformMetadata,
        session_id: str,
        *,
        forward_reply_as_say: bool = False,
        say_callback: SayCallback | None = None,
    ) -> None:
        super().__init__(
            message_str=message_str,
            message_obj=message_obj,
            platform_meta=platform_meta,
            session_id=session_id,
        )
        self._forward_reply_as_say = forward_reply_as_say
        self._say_callback = say_callback

    async def send(self, message: MessageChain | None) -> None:
        """将主模型纯文本回复按需转为假人游戏内 say（含 chat 轮次未调用 say 时的兜底转发）。"""
        already_said = bool(self.get_extra("angelavatar_say_called", False))
        is_chat_turn = str(self.get_extra("angelavatar_event_name") or "").lower() == "chat"
        should_forward = self._forward_reply_as_say or (is_chat_turn and not already_said)

        if message is not None and should_forward and self._say_callback is not None:
            text_parts = [
                comp.text.strip()
                for comp in (getattr(message, "chain", None) or [])
                if isinstance(comp, Plain) and getattr(comp, "text", None) and comp.text.strip()
            ]
            if text_parts:
                bot_id = str(self.get_extra("angelavatar_bot_id") or self.get_session_id() or "")
                if bot_id:
                    self.set_extra("angelavatar_say_called", True)
                    await self._say_callback(bot_id, " ".join(text_parts))
        await super().send(message)


def resolve_memory_scope_hook(bot: BotEntry) -> str | None:
    """社区扩展钩子占位：按假人实例返回自定义记忆隔离 scope（默认返回 None 走共享记忆）。

    如社区开发者需要按 astrbot_id 为每个假人隔离「天使之魂」长期记忆，
    可在此处结合 plugin_context.resolve_memory_scope() 与 conversation_scope_map 扩展。
    """
    _ = bot
    return None


async def sync_bot_persona(context: Any, bot: BotEntry) -> None:
    """将配置面板中该假人绑定的 persona_id 同步到其会话记录中。"""
    persona_id = (bot.persona_id or "").strip()
    if not persona_id:
        return
    conv_mgr = getattr(context, "conversation_manager", None)
    if conv_mgr is None:
        return

    umo = bot.umo
    cid = await conv_mgr.get_curr_conversation_id(umo)
    if not cid:
        await conv_mgr.new_conversation(umo, persona_id=persona_id)
        return

    conv = await conv_mgr.get_conversation(umo, cid)
    current_persona = getattr(conv, "persona_id", None) if conv else None
    if current_persona != persona_id:
        await conv_mgr.update_conversation_persona_id(umo, persona_id)


async def discover_available_astrbot_bots(context: Any) -> list[dict[str, str]]:
    """读取 AstrBot 中可用的机器人/人格，供配置面板自动生成唯一 astrbot_id。"""
    discovered: list[dict[str, str]] = []
    seen_refs: set[str] = set()

    persona_mgr = getattr(context, "persona_manager", None)
    if persona_mgr is not None:
        personas: list[Any] = []
        get_all = getattr(persona_mgr, "get_all_personas", None)
        if callable(get_all):
            res = get_all()
            if inspect.isawaitable(res):
                res = await res
            if isinstance(res, list):
                personas = res
        if not personas:
            personas = list(getattr(persona_mgr, "personas_v3", []) or [])

        for item in personas:
            if isinstance(item, dict):
                pid = str(item.get("name") or item.get("persona_id") or "").strip()
            else:
                pid = str(getattr(item, "persona_id", "") or getattr(item, "name", "") or "").strip()
            if not pid:
                continue
            ref = f"persona:{pid}"
            if ref in seen_refs:
                continue
            seen_refs.add(ref)
            discovered.append(
                {
                    "astrbot_ref": ref,
                    "persona_id": pid,
                    "display_name": pid,
                    "source_type": "persona",
                }
            )

    if not discovered:
        discovered.append(
            {
                "astrbot_ref": "persona:default",
                "persona_id": "default",
                "display_name": "default",
                "source_type": "persona",
            }
        )
    return discovered


def create_synthetic_event(
    *,
    bot: BotEntry,
    parsed: ParsedGameInput,
    envelope: Envelope,
    snapshot: WorldSnapshot,
    bypass_angelheart: bool = True,
    forward_reply_as_say: bool = False,
    say_callback: SayCallback | None = None,
) -> AngelAvatarEvent:
    """构造可安全进入 AstrBot 主管道的合成事件，并挂载天使之魂所需旁路上下文。"""
    msg = AstrBotMessage()
    msg.type = MessageType.OTHER_MESSAGE
    msg.self_id = bot.astrbot_id
    msg.session_id = bot.astrbot_id
    msg.message_id = envelope.id
    msg.group = Group(group_id=bot.astrbot_id, group_name=bot.display_name)
    msg.sender = MessageMember(user_id=parsed.sender_id, nickname=parsed.sender_name)
    msg.message = [
        At(qq=bot.astrbot_id),
        Plain(text=parsed.prompt_text),
    ]
    msg.message_str = parsed.prompt_text
    msg.raw_message = {
        "source": PLATFORM_NAME,
        "astrbot_id": bot.astrbot_id,
        "sender": {"role": "member"},
        "envelope": envelope.to_dict(),
    }

    platform_meta = PlatformMetadata(
        name=PLATFORM_NAME,
        description="Angel Avatar Minecraft Bridge",
        id=PLATFORM_ID,
        support_streaming_message=False,
    )

    event = AngelAvatarEvent(
        message_str=parsed.prompt_text,
        message_obj=msg,
        platform_meta=platform_meta,
        session_id=bot.astrbot_id,
        forward_reply_as_say=forward_reply_as_say,
        say_callback=say_callback,
    )
    event.is_wake = True
    event.is_at_or_wake_command = True
    event.set_extra("angelavatar_bot_id", bot.astrbot_id)
    event.set_extra("angelavatar_event_name", parsed.event_name)
    event.set_extra("angelavatar_has_inline_sight", bool(parsed.inline_sight))
    event.set_extra("angelavatar_bypass_angelheart", bypass_angelheart)
    # 延迟到 on_llm_request 按用户配置的 context_event_ttl_sec 与最新快照动态生成临时上下文，
    # 避免写死 180s TTL 或在排队后使用陈旧快照。

    # 显式标记未经天使之心重写，避免天使之魂误判格式；并挂上秘书级结构化摘要供 RAG 召回
    event.set_extra("angelheart_prompt_rewritten", False)
    event.angelheart_context = build_angelheart_context_json(
        bot,
        parsed,
        snapshot,
    )
    return event
