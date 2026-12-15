"""将 MC 上行状态/事件转为 Prompt、压缩上下文与天使之魂兼容的 angelheart_context。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

try:
    from ..bridge.instance_registry import BotEntry, WorldSnapshot
    from ..bridge.protocol import MSG_EVENT, MSG_STATE_REPORT, Envelope
except ImportError:
    from bridge.instance_registry import BotEntry, WorldSnapshot
    from bridge.protocol import MSG_EVENT, MSG_STATE_REPORT, Envelope
from .event_registry import EVENT_CHAT, GAME_EVENT_REGISTRY


HIGH_PRIORITY_EVENTS = frozenset(
    spec.name for spec in GAME_EVENT_REGISTRY.list_specs() if spec.high_priority
)


PRIVATE_CHAT_CHANNELS = frozenset({"private", "whisper", "tell", "direct", "dm", "pm"})


@dataclass(slots=True)
class ParsedGameInput:
    """规范化后的上行游戏消息。"""

    prompt_text: str
    sender_id: str
    sender_name: str
    event_name: str
    is_chat: bool
    should_trigger: bool
    inline_sight: str = ""
    chat_channel: str = ""

    @property
    def is_private_chat(self) -> bool:
        return self.is_chat and self.chat_channel.strip().lower() in PRIVATE_CHAT_CHANNELS

    @property
    def is_high_priority(self) -> bool:
        return self.is_chat or GAME_EVENT_REGISTRY.is_high_priority(self.event_name)


def _is_self_sender(bot: BotEntry, sender_id: str, sender_name: str, player_id: str = "") -> bool:
    candidates = {
        v.strip().lower()
        for v in (bot.astrbot_id, bot.display_name, player_id)
        if isinstance(v, str) and v.strip()
    }
    if sender_id and sender_id.strip().lower() in candidates:
        return True
    if sender_name and sender_name.strip().lower() in candidates:
        return True
    return False


def parse_incoming_envelope(
    bot: BotEntry,
    envelope: Envelope,
    snapshot: WorldSnapshot,
    *,
    bot_player_id: str = "",
) -> ParsedGameInput:
    """解析 mod 上报的 event / state_report 并更新快照。"""
    payload = envelope.payload

    if envelope.type == MSG_STATE_REPORT:
        kind = str(payload.get("kind") or "custom").strip()
        seq_raw = payload.get("seq")
        seq = int(seq_raw) if isinstance(seq_raw, (int, float)) else None
        data = payload.get("data")
        data_dict = data if isinstance(data, dict) else {"value": data}
        accepted = snapshot.apply_state_report(kind, data_dict, seq=seq)
        reason = str(payload.get("reason") or "periodic").strip().lower()
        should_trigger = bool(accepted and reason == "triggered")
        prompt_text = f"[MC状态触发:{kind}] {json.dumps(data_dict, ensure_ascii=False)}"
        return ParsedGameInput(
            prompt_text=prompt_text,
            sender_id=f"mc_world:{bot.astrbot_id}",
            sender_name="Minecraft世界",
            event_name=f"state_{kind}",
            is_chat=False,
            should_trigger=should_trigger,
        )

    if envelope.type == MSG_EVENT:
        raw_event_name = str(payload.get("event") or "unknown").strip().lower()
        event_name = GAME_EVENT_REGISTRY.canonical_name(raw_event_name)
        data = payload.get("data")
        data_dict = data if isinstance(data, dict) else {"raw": data}
        snapshot.record_event(event_name, data_dict)

        if event_name == EVENT_CHAT:
            sender_name = str(
                data_dict.get("sender_name")
                or data_dict.get("sender")
                or data_dict.get("player_name")
                or "玩家"
            ).strip()
            sender_id = str(
                data_dict.get("sender_id")
                or data_dict.get("uuid")
                or sender_name
            ).strip()
            text = str(data_dict.get("text") or data_dict.get("message") or "").strip()
            channel = str(data_dict.get("channel") or "global").strip()
            if data_dict.get("is_private") is True and channel.lower() not in PRIVATE_CHAT_CHANNELS:
                channel = "private"
            if not text or _is_self_sender(bot, sender_id, sender_name, bot_player_id):
                return ParsedGameInput(
                    prompt_text="",
                    sender_id=sender_id or "mc_player",
                    sender_name=sender_name,
                    event_name=EVENT_CHAT,
                    is_chat=True,
                    should_trigger=False,
                    chat_channel=channel,
                )
            prefix = f"[MC聊天/{channel}]" if channel and channel != "global" else "[MC聊天]"
            is_private = channel.lower() in PRIVATE_CHAT_CHANNELS
            sender_label = sender_name
            if sender_id and (is_private or data_dict.get("sender_is_avatar") is True):
                if sender_id != sender_name:
                    sender_label = f"{sender_name}(sender_id={sender_id})"
                elif is_private:
                    sender_label = f"{sender_name}(sender_id={sender_id})"
            inline_sight = (
                str(data_dict.get("sight") or "").strip()
                if GAME_EVENT_REGISTRY.supports_inline_sight(event_name)
                else ""
            )
            chat_prompt = f"{prefix} {sender_label}: {text}"
            if inline_sight:
                chat_prompt += f"（眼前视野: {inline_sight}）"
            return ParsedGameInput(
                prompt_text=chat_prompt,
                sender_id=sender_id or sender_name,
                sender_name=sender_name,
                event_name=EVENT_CHAT,
                is_chat=True,
                should_trigger=True,
                inline_sight=inline_sight,
                chat_channel=channel,
            )

        sender_id, sender_name = GAME_EVENT_REGISTRY.extract_sender(event_name, data_dict)
        GAME_EVENT_REGISTRY.apply_snapshot_hook(event_name, snapshot, data_dict)
        inline_sight = (
            str(data_dict.get("sight") or "").strip()
            if GAME_EVENT_REGISTRY.supports_inline_sight(event_name)
            else ""
        )
        summary = GAME_EVENT_REGISTRY.format_event(event_name, data_dict)
        should_trigger = GAME_EVENT_REGISTRY.should_trigger(event_name, data_dict)
        return ParsedGameInput(
            prompt_text=summary,
            sender_id=sender_id,
            sender_name=sender_name,
            event_name=event_name,
            is_chat=False,
            should_trigger=should_trigger,
            inline_sight=inline_sight,
        )

    return ParsedGameInput(
        prompt_text="",
        sender_id="mc_system",
        sender_name="Minecraft",
        event_name=envelope.type,
        is_chat=False,
        should_trigger=False,
    )


def _format_non_chat_event(event_name: str, data: dict[str, Any]) -> str:
    return GAME_EVENT_REGISTRY.format_event(event_name, data)


def build_angelheart_context_json(
    bot: BotEntry,
    parsed: ParsedGameInput,
    snapshot: WorldSnapshot,
    *,
    ts_sec: float | None = None,
) -> str:
    """生成与天使之魂兼容的 event.angelheart_context JSON 字符串。"""
    now = ts_sec if ts_sec is not None else time.time()
    entities: list[str] = [bot.display_name]
    if parsed.sender_name and parsed.sender_name not in entities:
        entities.append(parsed.sender_name)
    dim = snapshot.pose.get("dim")
    if isinstance(dim, str) and dim:
        entities.append(dim)

    keywords = [parsed.event_name, "Minecraft"]
    for tok in parsed.prompt_text.replace(":", " ").split():
        cleaned = tok.strip("[](),.!?，。！？")
        if 2 <= len(cleaned) <= 24 and cleaned not in keywords:
            keywords.append(cleaned)
        if len(keywords) >= 6:
            break

    # 非聊天/纯世界状态事件不把原始坐标/数值 JSON 塞进 chat_records 或 facts，避免污染天使之魂长期记忆库
    if parsed.event_name.startswith("state_"):
        context_obj = {
            "chat_records": [],
            "secretary_decision": {
                "should_reply": True,
                "is_questioned": False,
                "is_interesting": False,
                "topic": "Minecraft:游戏状态",
                "reply_target": "",
                "entities": [bot.display_name],
                "facts": [],
                "keywords": ["Minecraft"],
                "reply_strategy": "仅结合当前临时游戏状态决定动作，不记录环境数值到长期记忆",
            },
        }
        return json.dumps(context_obj, ensure_ascii=False)

    context_obj = {
        "chat_records": [
            {
                "role": "user",
                "content": [{"type": "text", "text": parsed.prompt_text}],
                "sender_id": parsed.sender_id,
                "sender_name": parsed.sender_name,
                "sender_role": "群友",
                "timestamp": now,
            }
        ],
        "secretary_decision": {
            "should_reply": True,
            "is_questioned": parsed.is_chat,
            "is_interesting": True,
            "topic": f"Minecraft:{parsed.event_name}",
            "reply_target": parsed.sender_name,
            "entities": entities[:8],
            "facts": [parsed.prompt_text[:120]],
            "keywords": keywords[:6],
            "reply_strategy": "结合长期记忆与当前游戏世界状态，通过 mc_action 工具做出自然反应与动作决策",
        },
    }
    return json.dumps(context_obj, ensure_ascii=False)


def format_temp_world_context(
    snapshot: WorldSnapshot,
    bot: BotEntry,
    *,
    recent_event_ttl_sec: float = 180.0,
    now_ts: float | None = None,
    exclude_latest_event: bool = False,
    max_entities: int = 16,
    include_sight: bool = True,
) -> str:
    """生成写入 extra_user_content_parts 的临时动态游戏环境与运行态上下文（不含稳定能力集，保护前缀缓存）。"""
    mc_dname = (snapshot.mc_display_name or "").strip()
    mc_pid = (snapshot.mc_player_id or "").strip()
    id_line = f"[化身身份] astrbot_id={bot.astrbot_id} 名称={mc_dname or bot.display_name}"
    if mc_pid:
        id_line += f" (真实游戏id: {mc_pid})"
    parts = [id_line]
    parts.append(
        snapshot.format_compact_summary(
            max_entities=max_entities,
            include_sight=include_sight,
        )
    )
    if snapshot.recent_events:
        now = now_ts if now_ts is not None else time.time()
        ev_list = list(snapshot.recent_events)
        if exclude_latest_event and ev_list:
            ev_list = ev_list[:-1]
        recent_lines = []
        for ev in ev_list[-3:]:
            ev_ts = ev.get("ts")
            if (
                recent_event_ttl_sec > 0
                and isinstance(ev_ts, (int, float))
                and (now - float(ev_ts)) > recent_event_ttl_sec
            ):
                continue
            ev_name = str(ev.get("event") or "event")
            ev_data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
            if ev_name == "chat":
                sender = ev_data.get("sender_name") or ev_data.get("sender") or "玩家"
                text = str(ev_data.get("text") or ev_data.get("message") or "")[:80]
                recent_lines.append(f"  - chat: {sender}: {text}")
            else:
                recent_lines.append(f"  - {_format_non_chat_event(ev_name, ev_data)}")
        if recent_lines:
            parts.append("[近期游戏事件]\n" + "\n".join(recent_lines))
    return "\n".join(parts)


def format_avatar_system_instruction(
    bot: BotEntry,
    max_window_sec: int,
    capabilities_text: str = "",
) -> str:
    """注入 system_prompt 的稳定假人控制规范与模组能力集（利于命中 LLM 前缀缓存）。"""
    base = (
        f"\n# Minecraft 天使化身控制说明 ({bot.display_name} / {bot.astrbot_id})\n"
        "- 你当前作为一名 Minecraft 游戏内假人实体与玩家共处同一世界。\n"
        "- **工具与动作规范**：\n"
        "  - 所有游戏内动作与公屏发言必须通过唯一工具 `mc_action` 执行，且只能使用下方 `[当前假人已启用能力]` 列出的能力名与参数。\n"
        "  - 参数统一使用嵌套 `args` 对象，例如：`mc_action(actions=[{\"action\":\"look_dir\",\"args\":{\"yaw\":90,\"pitch\":0,\"relative\":true}},{\"action\":\"say\",\"args\":{\"text\":\"转好啦！\"}}])`。\n"
        "  - `actions` 立即投递给模组任务队列：**禁止传入 `start_time`/`end_time`/`timeout_ticks`**，可使用 `args.queue`、`args.preempt` 与原语声明的 `duration_ticks`，建议按需小批投递；`schedule` 为插件侧定时（`delay_sec`/`at_sec`，上限 "
        f"{max_window_sec} 秒）。工具返回 `ok=true` 仅代表已投递（对应 `request_id`），**不代表已执行成功**；不需要行动时可不调用工具。\n"
        "- **发言、语言与响应节奏（重要）**：\n"
        "  - 需要让玩家在游戏公屏看到的话（含动作后的简短反馈）**必须**放进 `mc_action` 的 `say` 动作中（可在同批 `actions` 末尾附带）；收到私聊（如 `[MC聊天/private]`/`[MC聊天/whisper]`，抬头含 `sender_id=...`）时，若要私聊回复对方，**必须使用 `say` 的 `target_player` 参数并严格填写该 `sender_id`**（勿填中文昵称）。\n"
        "  - **回复语言必须纯粹（严禁中英混杂）**：无论是游戏公屏发言还是回复文本，**要么全中文，要么全英文，绝不混杂**。状态摘要与视野中的英文方块/物品/实体/生物群系 ID（如 `oak_planks`、`stone_bricks`、`deepslate_iron_ore`、`swamp`、`zombie`）**仅用于工具参数与内部识别**；用中文回答时**必须全部翻译成自然中文**（如“橡木木板”、“石砖”、“深板岩铁矿石”、“沼泽”、“僵尸”），严禁在中文句子里夹带英文方块名、物品名、生物名或群系 ID（仅玩家 ID 允许保留原文）。\n"
        "  - `emote` 可与 `say` 在同一批 `actions` 中同时执行（边做动作边说话），请在合适情绪下自然配合使用。\n"
        "  - 调用完包含 `say` 的 `mc_action` 后，最终文本输出只需极简确认（如「已执行」），不要复述状态或写长段总结，以尽快结束本回合。\n"
        "  - `[当前游戏状态]` 已实时同步位置、生命、护甲装备、快捷栏与 `0..35` 全量非空背包、世界环境、眼前视野（`sight`）、附近实体与运行态；普通闲聊、受击（已内联血量与 8 格内实体）或上下文已有答案时请直接调用 `mc_action`，无需额外调用 `query_avatar_state`。\n"
        "  - `query_avatar_state` 仅读取本地缓存的最新状态摘要（`summary`）；**严禁在单轮内用 `wait` + `query_avatar_state` 循环轮询**，下发动作后如需等待结果请直接结束本回合。\n"
        "- **运行态、视野与事件回执说明**：\n"
        "  - `动作运行态`（`runtime`）包含 `running`/`queued`/可选 `cooldowns`，队列条目含 `task_id`/`action`/可选 `target_uuid`；`target_uuid` 仅关联最新 `entities[].uuid`，未命中时切勿沿用旧位置。若 `follow` 附带 `已暂停`（`suspended=true`），说明正在攻击目标，攻击结束后会自动恢复，无需重发跟随。\n"
        "  - `最近完成任务` 来自 `task_finished` 终态（`completed`/`failed`/`rejected`/`cancelled`/`preempted`/`skipped`；`follow` 定时结束仍为 `completed` 并可带 `finish_cause=timeout`）；成功可带 `message`、失败/拒绝/中断可带 `reason`、原语返回数据在 `result` 中（如 `query_blocks` 半径 1~4 格环视可见方块的 `counts`/`samples`）；仅 `notify=true` 时唤醒思考，拒绝等终态默认静默记录。\n"
        "  - `眼前视野`（`sight`）为第一人称方块感知短句（每 20 tick 自动更新，`chat`/`damage`/`death` 已内联最新一份，也可下发 `sight` 动作提前刷新）；`[MC事件:发现矿石]`（`ore_spotted`）中的偏移 `(dx,dy,dz)` 以采样时假人脚下方块为原点沿世界坐标轴计算；`[MC事件:背包存取]`（`inventory_changed`）仅描述玩家刚刚放入/拿走的净变化；`[MC事件:环境变化]`（`environment_changed`）仅反映地表与地下洞穴切换，不代表发现了废弃矿井。\n"
        "- **实体感知字段说明（`entities` 主动同步快照，默认半径 16 格）**：\n"
        "  - 每次 `entities` 均为完整快照（空列表表示范围内无实体；缺失的可选字段表示当前无该状态，**切勿沿用旧快照的值**；原版物品/类型 ID 省略 `minecraft:`）。\n"
        "  - `id`（`uuid` 前 8 位）与大写通道 `channel`（`PLAYER`/`FAKE_PLAYER`/`HOSTILE`/`NEUTRAL`/`PASSIVE`/`GOLEM`/`ITEM`/`VEHICLE`/`PRIMED_TNT`/`AREA_EFFECT_CLOUD`/`ENDER_DRAGON`/`ARMOR_STAND`）：跨快照按 `uuid` 关联，勿用 `name` 去重（真人与假人可同为 `type=player`，本模组假人通道为 `FAKE_PLAYER` 并附 `pid` 即 `player_id`）；引用的 `uuid`（`目标`/`乘客`）可能超出展示配额。\n"
        "  - `面朝`（`facing_deg` ∈ `[-180, 180)`）：实体相对「正对假人」的水平偏角，正值沿 MC yaw 增大方向，`0` 正对、`-180` 背对（生物取头部朝向，其余取实体 yaw；无视觉实体不可据此推断注视）。\n"
        "  - 相对速度（实体减假人，格/tick）：`径向`（`radial_speed`，负=靠近/正=远离）、`切向`（`tangential_speed`，正=俯视顺时针 +X→+Z）、`垂直`（`vertical_speed`，正=上升）；水平重合时仅保留垂直速度，偏角与水平分量未定义；距离为三维 `dist`。\n"
        "  - 附加字段：活体含 `HP`（`hp`/`max_hp`），生物含 `幼年`（`baby`）及可选 `目标`（`target_uuid`）/`激怒`（`angry`）/`已驯服`（`tamed`）；`PLAYER`/`FAKE_PLAYER` 含 `潜行`（`sneaking`），两者与 `ARMOR_STAND` 的 `装备`（`equipment`）仅列非空护甲槽；`ITEM` 含物品与数量；`PRIMED_TNT` 含 `引信`（`fuse_ticks`）；`AREA_EFFECT_CLOUD` 含 `半径`/`效果`/`剩余`（-1 为无限）；`VEHICLE` 含 `空载`/`乘客`；`ENDER_DRAGON` 含 `阶段`（`dragon_phase`）；特殊生物含苦力怕 `高压`/`蓄爆`、史莱姆 `体型`（`size`）、末影人 `被注视`。\n"
    )
    if capabilities_text:
        return f"{base}\n{capabilities_text}\n"
    return base
