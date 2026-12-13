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


HIGH_PRIORITY_EVENTS = frozenset({"chat", "damage", "death"})


@dataclass(slots=True)
class ParsedGameInput:
    """规范化后的上行游戏消息。"""

    prompt_text: str
    sender_id: str
    sender_name: str
    event_name: str
    is_chat: bool
    should_trigger: bool

    @property
    def is_high_priority(self) -> bool:
        return self.is_chat or self.event_name in HIGH_PRIORITY_EVENTS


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
        event_name = str(payload.get("event") or "unknown").strip().lower()
        data = payload.get("data")
        data_dict = data if isinstance(data, dict) else {"raw": data}
        snapshot.record_event(event_name, data_dict)

        if event_name == "chat":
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
            if not text or _is_self_sender(bot, sender_id, sender_name, bot_player_id):
                return ParsedGameInput(
                    prompt_text="",
                    sender_id=sender_id or "mc_player",
                    sender_name=sender_name,
                    event_name="chat",
                    is_chat=True,
                    should_trigger=False,
                )
            prefix = f"[MC聊天/{channel}]" if channel and channel != "global" else "[MC聊天]"
            return ParsedGameInput(
                prompt_text=f"{prefix} {sender_name}: {text}",
                sender_id=sender_id or sender_name,
                sender_name=sender_name,
                event_name="chat",
                is_chat=True,
                should_trigger=True,
            )

        sender_name = str(
            data_dict.get("player_name")
            or data_dict.get("attacker")
            or data_dict.get("source")
            or "Minecraft世界"
        ).strip()
        sender_id = str(data_dict.get("sender_id") or f"mc_event:{event_name}").strip()

        # 消费模组在 damage 事件中内联的 vitals 与 nearby 实体，避免 LLM 二次调用 query_avatar_state
        if event_name == "damage":
            _merge_inline_damage_snapshot(snapshot, data_dict)

        summary = _format_non_chat_event(event_name, data_dict)
        should_trigger = True
        if event_name == "task_finished":
            if "notify" in data_dict:
                should_trigger = bool(data_dict.get("notify"))
            else:
                st = str(data_dict.get("status") or "").strip().lower()
                should_trigger = st == "failed" or bool(data_dict.get("text"))
        return ParsedGameInput(
            prompt_text=summary,
            sender_id=sender_id,
            sender_name=sender_name,
            event_name=event_name,
            is_chat=False,
            should_trigger=should_trigger,
        )

    return ParsedGameInput(
        prompt_text="",
        sender_id="mc_system",
        sender_name="Minecraft",
        event_name=envelope.type,
        is_chat=False,
        should_trigger=False,
    )


def _merge_inline_damage_snapshot(snapshot: WorldSnapshot, data: dict[str, Any]) -> None:
    """将模组 damage 事件内联的血量/饱食/护甲同步回本地快照。

    1.2.0-beta：damage.nearby 仅用于当次受击上下文（8 格内至多 5 条），
    禁止写回 snapshot.nearby_entities，避免覆盖完整的 entities 缓存。
    """
    hp = data.get("health_after", data.get("health"))
    if isinstance(hp, (int, float)):
        snapshot.vitals["hp"] = hp
    if isinstance(data.get("max_hp"), (int, float)):
        snapshot.vitals["max_hp"] = data["max_hp"]
    if isinstance(data.get("food"), (int, float)):
        snapshot.vitals["food"] = data["food"]
    if isinstance(data.get("armor"), (int, float)):
        snapshot.vitals["armor"] = data["armor"]


def _compact_item_id(item_id: Any) -> str:
    text = str(item_id or "").strip()
    if text.startswith("minecraft:"):
        return text[len("minecraft:"):]
    return text


def _format_hands_suffix(main_hand: Any, off_hand: Any) -> str:
    parts: list[str] = []
    mh = _compact_item_id(main_hand)
    oh = _compact_item_id(off_hand)
    if mh:
        parts.append(f"主手:{mh}")
    if oh:
        parts.append(f"副手:{oh}")
    return ", ".join(parts)


def _format_inline_nearby(nearby: Any) -> str:
    if not isinstance(nearby, list) or not nearby:
        return ""
    items: list[str] = []
    for ent in nearby[:5]:
        if not isinstance(ent, dict):
            continue
        name = ent.get("name") or ent.get("type") or "unknown"
        dist = ent.get("dist")
        items.append(f"{name}({dist:.1f}m)" if isinstance(dist, (int, float)) else str(name))
    return ", ".join(items)


def _format_non_chat_event(event_name: str, data: dict[str, Any]) -> str:
    if event_name == "damage":
        src = data.get("attacker") or data.get("source") or "未知来源"
        amount = data.get("amount", "?")
        hp = data.get("health_after", data.get("health", "?"))
        max_hp = data.get("max_hp")
        hp_str = f"{hp}/{max_hp}" if max_hp is not None else f"{hp}"
        extras: list[str] = []
        if data.get("food") is not None:
            extras.append(f"饱食{data['food']}/20")
        if data.get("armor") is not None:
            extras.append(f"护甲{data['armor']}")
        nearby_str = _format_inline_nearby(data.get("nearby"))
        if nearby_str:
            extras.append(f"8格内实体: {nearby_str}")
        extra_tail = f"（{', '.join(extras)}）" if extras else ""
        return f"[MC事件:受击] 受到来自 {src} 的 {amount} 点伤害，当前生命 {hp_str}{extra_tail}"
    if event_name == "death":
        cause = data.get("message") or data.get("source") or "未知原因"
        return f"[MC事件:死亡] 假人已死亡（{cause}）"
    if event_name == "join":
        player = data.get("player_name") or data.get("sender") or "玩家"
        return f"[MC事件:加入] 玩家 {player} 加入了游戏"
    if event_name == "leave":
        player = data.get("player_name") or data.get("sender") or "玩家"
        return f"[MC事件:离开] 玩家 {player} 离开了游戏"
    if event_name == "advancement":
        player = data.get("player_name") or ""
        adv = data.get("advancement") or data.get("title") or ""
        return f"[MC事件:成就] {player} 达成成就 {adv}".strip()
    if event_name == "dimension_change":
        dim = data.get("to") or data.get("dimension") or ""
        return f"[MC事件:切换维度] 当前进入 {dim}".strip()
    if event_name == "task_finished":
        text = str(data.get("text") or "").strip()
        if text:
            return f"[MC事件:任务结束] {text}"
        action = str(data.get("action") or "未知动作").strip()
        status = str(data.get("status") or "completed").strip().lower()
        target = str(data.get("target") or "").strip()
        target_uuid = str(data.get("target_uuid") or "").strip()
        finish_cause = str(data.get("finish_cause") or "").strip()
        message = str(data.get("message") or "").strip()
        reason = str(data.get("reason") or "").strip()
        req_id = str(data.get("request_id") or "").strip()
        task_idx = data.get("task_index")
        tick = data.get("tick")
        result_obj = data.get("result")

        detail = f"动作 {action}"
        if target:
            detail += f"（目标: {target}）"
        elif target_uuid:
            detail += f"（目标UUID: {target_uuid[:8]}）"
        detail += f" 已结束（状态: {status}"
        if finish_cause:
            detail += f", cause={finish_cause}"
        if tick is not None:
            detail += f", tick={tick}"
        if req_id:
            detail += f", req={req_id}"
            if isinstance(task_idx, int):
                detail += f"#{task_idx}"
        if message:
            detail += f", 说明: {message}"
        if reason:
            detail += f", 原因: {reason}"
        if isinstance(result_obj, dict) and result_obj:
            res_s = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
            if len(res_s) > 240:
                res_s = res_s[:237] + "..."
            detail += f", 结果: {res_s}"
        detail += "）"
        return f"[MC事件:任务结束] {detail}"
    return f"[MC事件:{event_name}] {json.dumps(data, ensure_ascii=False)}"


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
) -> str:
    """生成写入 extra_user_content_parts 的临时动态游戏环境与运行态上下文（不含稳定能力集，保护前缀缓存）。"""
    parts = [f"[化身身份] astrbot_id={bot.astrbot_id} 名称={bot.display_name}"]
    parts.append(snapshot.format_compact_summary())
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
        "- 你当前正作为一名 Minecraft 游戏内假人实体与玩家共处同一世界。\n"
        "- 如需执行任何游戏内动作或发言，必须调用唯一工具 `mc_action`，且只能使用下方 `[当前假人已启用能力]` 中列出的能力名与参数。\n"
        "- 参数请使用标准嵌套结构（所有能力参数放入 `args` 对象），例如：`mc_action(actions=[{\"action\":\"look_dir\",\"args\":{\"yaw\":90,\"pitch\":0,\"relative\":true}},{\"action\":\"say\",\"args\":{\"text\":\"转好啦！\"}}])`。\n"
        "- **快速响应与表情配合原则（重要）**：\n"
        "  - 所有需要让玩家在游戏公屏看到的话（包括动作执行后的简短反馈）**必须**放进 `mc_action` 的 `say` 动作中（可在同一次 `actions` 批次末尾附带 `say`）。\n"
        "  - `emote` 是表达情绪的绝佳方式，**可与 `say` 在同一批 `actions` 中同时执行**（例如边做动作边说话），请在合适情绪下自然配合使用。\n"
        "  - 模组支持 `use_item(hold_ticks)`（拉弓/蓄弩/举盾/喝药水/三叉戟）、`wander(anchor=\"home\")`（围绕家巡回）及 `0..35` 全背包槽位；其中 `eat`/`eat_slot` 会真实等待进食完成。\n"
        "  - 遇到普通打招呼、闲聊或当前上下文已有答案的问题，请**直接调用一次 `mc_action(actions=[{\"action\":\"say\",...}])` 回复**，不要先调用 `query_avatar_state` 查周围实体或背包。\n"
        "  - `damage` 受击事件已内联当前血量、饱食、护甲与 8 格内附近实体，**无需再调用 `query_avatar_state`**，请直接用 `mc_action` 做出避险、反击或呼救反应。\n"
        "  - 仅在玩家明确询问背包物品、远处未知目标或当前快照确实缺少关键信息时，才调用 `query_avatar_state`。\n"
        "  - **严禁在单轮内用 `wait` + `query_avatar_state` 循环轮询**：下发 `mc_action` 后若需等待动作完成或外界变化，请直接结束本回合，不要反复等待与查询拉长单轮上下文。\n"
        "- `mc_action` 支持 `actions`（立即投递给模组任务队列；**禁止传入 `start_time`/`end_time`/`timeout_ticks`**，可用 `args.queue`、`args.preempt` 与原语声明的 `duration_ticks`，建议小批投递以免挤占 10 条未确认回执配额）与 `schedule`（插件侧定时 `delay_sec`/`at_sec`，上限 "
        f"{max_window_sec} 秒）。工具返回 `ok=true` 仅代表已投递（对应 `request_id`），**不代表已执行成功**。\n"
        "- 请留意 `[当前游戏状态]` 中的 `动作运行态`（`runtime` 含 `running`/`queued`/可选 `cooldowns`，队列条目含 `task_id`/`action`/可选 `target_uuid`；`target_uuid` 仅关联最新 `entities[].uuid`，未命中时切勿沿用旧位置）与 `最近完成任务`（来自 `task_finished` 终态：`completed`/`failed`/`rejected`/`cancelled`/`preempted`/`skipped`，`follow` 定时结束仍为 `completed` 并可带 `finish_cause=timeout`；成功可带 `message`、失败/拒绝/中断可带 `reason`、原语返回数据在 `result` 对象中；仅 `notify=true` 时唤醒思考，拒绝等终态默认静默记录）；不需要行动时可不调用工具。\n"
        "- 调用完包含 `say` 的 `mc_action` 后，最终文本输出只需极简确认（如「已执行」），不要重复复述状态或写长段总结，以尽快结束本回合释放下一条消息。\n"
        "- **实体感知字段说明（`entities` 快照与 `query_avatar_state(target=\"entities\", radius=1..24)`，默认半径 16 格）**：\n"
        "  - 每次 `entities` 均为完整快照（空列表表示范围内无实体；缺失的可选字段表示当前无该状态，**切勿沿用旧快照的值**；原版物品/类型 ID 省略 `minecraft:`）。\n"
        "  - `uuid` 与大写 `channel`（`PLAYER`/`FAKE_PLAYER`/`HOSTILE`/`NEUTRAL`/`PASSIVE`/`GOLEM`/`ITEM`/`VEHICLE`/`PRIMED_TNT`/`AREA_EFFECT_CLOUD`/`ENDER_DRAGON`/`ARMOR_STAND`）：跨快照请用 `uuid` 关联，勿用 `name` 去重（真人与假人可同为 `type=player`，本模组假人通道为 `FAKE_PLAYER` 并附 `player_id`）；引用的 `uuid`（如 `target_uuid`/`passengers`）可能超出本次返回配额。\n"
        "  - `facing_deg` ∈ `[-180, 180)`：实体相对「正对假人」的水平偏角，正值沿 MC yaw 增大方向，`0` 为正对、`-180` 为背对（生物取头部朝向，其余取实体 yaw；无视觉实体不可据此推断注视）。\n"
        "  - 相对速度（实体减假人，单位格/tick）：`radial_speed` 负=靠近/正=远离；`tangential_speed` 正=俯视顺时针（+X 转 +Z）；`vertical_speed` 正=上升；水平重合时仅保留垂直速度，偏角与水平分量未定义；`dist` 为三维距离。\n"
        "  - 附加字段：活体含 `hp`/`max_hp`，生物含 `baby` 及可选 `target_uuid`/`angry`/`tamed`；`PLAYER`/`FAKE_PLAYER` 含 `sneaking`，两者与 `ARMOR_STAND` 的 `equipment` 仅列非空护甲槽（`head`/`chest`/`legs`/`feet`）；`ITEM` 含 `item`/`count`；`PRIMED_TNT` 含 `fuse_ticks`；`AREA_EFFECT_CLOUD` 含 `radius`/`effects`/`remaining_ticks`（-1 无限）；`VEHICLE` 含 `empty`/`passengers`；`ENDER_DRAGON` 含 `dragon_phase`；特殊生物含苦力怕 `charged`/`swelling`、史莱姆 `size`、末影人 `stared_at`。\n"
    )
    if capabilities_text:
        return f"{base}\n{capabilities_text}\n"
    return base
