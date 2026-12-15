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


def _is_explicitly_mentioned(
    text: str,
    bot: BotEntry,
    extra_aliases: tuple[str, ...] | list[str] = (),
) -> bool:
    """判断公屏聊天文本是否直接点名了当前假人（支持 @ 或直呼名称/ID）。

    自动匹配范围：``bot.astrbot_id``、``bot.display_name``、``bot.mod_player_id``
    以及运行时从模组获取的 ``player_id`` / ``display_name``（免去用户在天使之心逐个手填别名）。
    - 纯 ASCII 英文/数字名称按词边界匹配（不区分大小写，防止 ``ava1`` 误匹配 ``ava10`` 或邮箱）；
    - 含中文等非 ASCII 字符的名称支持直接子串匹配（如「验收A在线吗」命中「验收A」）。
    """
    raw = str(text or "")
    if not raw.strip():
        return False
    lower = raw.lower()
    candidates: set[str] = set()
    for val in (bot.astrbot_id, bot.display_name, bot.mod_player_id, *extra_aliases):
        s = str(val or "").strip().lower()
        # 跳过过短或泛指默认名，避免误唤醒
        if len(s) >= 2 and s not in {"default", "bot", "ai"}:
            candidates.add(s)

    for name in candidates:
        is_ascii_ident = all(ch.isascii() and (ch.isalnum() or ch in "_-") for ch in name)
        start = 0
        while True:
            idx = lower.find(name, start)
            if idx < 0:
                break
            if is_ascii_ident:
                before_ok = (
                    idx == 0
                    or lower[idx - 1] == "@"
                    or not (lower[idx - 1].isascii() and (lower[idx - 1].isalnum() or lower[idx - 1] == "_"))
                )
                end_idx = idx + len(name)
                after_ok = (
                    end_idx >= len(lower)
                    or not (lower[end_idx].isascii() and (lower[end_idx].isalnum() or lower[end_idx] == "_"))
                )
                # 排除邮箱 foo@name.com（@ 紧挨前面字母数字）
                if idx > 1 and lower[idx - 1] == "@" and (
                    lower[idx - 2].isascii() and (lower[idx - 2].isalnum() or lower[idx - 2] == "_")
                ):
                    before_ok = False
                if before_ok and after_ok:
                    return True
            else:
                return True
            start = idx + 1
    return False


def create_synthetic_event(
    *,
    bot: BotEntry,
    parsed: ParsedGameInput,
    envelope: Envelope,
    snapshot: WorldSnapshot,
    bypass_angelheart: bool = False,
    route_chat_to_angelheart: bool = False,
    forward_reply_as_say: bool = False,
    say_callback: SayCallback | None = None,
    mention_aliases: tuple[str, ...] | list[str] = (),
) -> AngelAvatarEvent:
    """构造可安全进入 AstrBot 主管道的合成事件，并挂载天使之魂所需旁路上下文。

    - 统一使用 ``MessageType.GROUP_MESSAGE`` + ``Group(bot.astrbot_id, bot.display_name)``，
      让每个假人具备稳定的模拟群组会话身份（``angelavatar:GroupMessage:<astrbot_id>``）。
    - 当 ``route_chat_to_angelheart=True`` 且本事件为非私聊公屏聊天（``parsed.is_chat`` 且非 ``parsed.is_private_chat``）时：
      不强行注入 ``At(self)`` / ``is_wake=True``，仅在文本显式 ``@假人`` 时附带 ``At``，
      其余交由天使之心的离场/在场两态、唤醒词与轻量秘书模型决定是否接话。
    - 私聊消息与非聊天游戏事件（受击/死亡/任务完成等）始终设置 ``angelavatar_bypass_angelheart=True``，
      确保 0 延迟直通主脑，不被群聊防抖延迟或丢弃。
    """
    use_angelheart = bool(
        route_chat_to_angelheart
        and parsed.is_chat
        and not parsed.is_private_chat
        and not bypass_angelheart
    )
    effective_bypass = not use_angelheart

    msg = AstrBotMessage()
    msg.type = getattr(MessageType, "GROUP_MESSAGE", MessageType.OTHER_MESSAGE)
    msg.self_id = bot.astrbot_id
    msg.session_id = bot.astrbot_id
    msg.message_id = envelope.id
    msg.group = Group(group_id=bot.astrbot_id, group_name=bot.display_name)
    msg.sender = MessageMember(user_id=parsed.sender_id, nickname=parsed.sender_name)

    if use_angelheart:
        # 交由天使之心处理时使用干净的原始聊天正文，避免账本重复拼出两层昵称前缀
        payload = envelope.payload if isinstance(envelope.payload, dict) else {}
        ev_data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw_chat_text = str(
            ev_data.get("text") or ev_data.get("message") or ""
        ).strip() or parsed.prompt_text
        explicit_at = _is_explicitly_mentioned(raw_chat_text, bot, extra_aliases=mention_aliases)
        msg.message = (
            [At(qq=bot.astrbot_id), Plain(text=raw_chat_text)]
            if explicit_at
            else [Plain(text=raw_chat_text)]
        )
        msg.message_str = raw_chat_text
    else:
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
        message_str=msg.message_str,
        message_obj=msg,
        platform_meta=platform_meta,
        session_id=bot.astrbot_id,
        forward_reply_as_say=forward_reply_as_say,
        say_callback=say_callback,
    )
    if use_angelheart:
        explicit_at = any(isinstance(c, At) for c in msg.message)
        event.is_wake = explicit_at
        event.is_at_or_wake_command = explicit_at
    else:
        event.is_wake = True
        event.is_at_or_wake_command = True
    event.set_extra("angelavatar_bot_id", bot.astrbot_id)
    event.set_extra("angelavatar_event_name", parsed.event_name)
    event.set_extra("angelavatar_has_inline_sight", bool(parsed.inline_sight))
    event.set_extra("angelavatar_bypass_angelheart", effective_bypass)
    event.set_extra("angelavatar_routed_to_angelheart", use_angelheart)
    # 延迟到 on_llm_request 按用户配置的 context_event_ttl_sec 与最新快照动态生成临时上下文，
    # 避免写死 180s TTL 或在排队后使用陈旧快照。

    # 跳过天使之心时显式标记未经重写，避免天使之魂误判格式；走天使之心时由天使之心自行标记。
    if effective_bypass:
        event.set_extra("angelheart_prompt_rewritten", False)
    event.angelheart_context = build_angelheart_context_json(
        bot,
        parsed,
        snapshot,
    )
    return event
