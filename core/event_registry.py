"""统一的 Minecraft 游戏事件类型抽象与事件注册中心。

集中维护所有上行 MC 事件的：
- 规范事件名与兼容别名（如 dimension_changed / dimension_change）
- 调度优先级（chat > death > damage > normal）
- 管道触发冷却策略（bypass / damage / normal）
- 内联视野（data.sight）与 task_ack 标记
- 发送者提取、快照副作用钩子、触发判定与文本格式化器
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum, IntEnum
from typing import Any, Callable

EVENT_CHAT = "chat"
EVENT_DAMAGE = "damage"
EVENT_DEATH = "death"
EVENT_TASK_FINISHED = "task_finished"
EVENT_INVENTORY_CHANGED = "inventory_changed"
EVENT_NEARBY_PLAYER_DEATH = "nearby_player_death"
EVENT_KILL_PLAYER = "kill_player"
EVENT_ORE_SPOTTED = "ore_spotted"
EVENT_DIMENSION_CHANGED = "dimension_changed"
EVENT_STRUCTURE_CHANGED = "structure_changed"
EVENT_ENVIRONMENT_CHANGED = "environment_changed"
EVENT_JOIN = "join"
EVENT_LEAVE = "leave"
EVENT_ADVANCEMENT = "advancement"


class EventPriority(IntEnum):
    """事件队列调度优先级（数值越小优先级越高）。"""

    CHAT = 0
    DEATH = 1
    DAMAGE = 2
    NORMAL = 3


class CooldownPolicy(str, Enum):
    """事件触发 LLM 主管道的节流冷却策略。"""

    BYPASS = "bypass"
    DAMAGE = "damage"
    NORMAL = "normal"


EventFormatter = Callable[[dict[str, Any]], str]
SenderExtractor = Callable[[dict[str, Any]], tuple[str, str]]
SnapshotHook = Callable[[Any, dict[str, Any]], None]
TriggerPredicate = Callable[[dict[str, Any]], bool]


@dataclass(frozen=True, slots=True)
class EventSpec:
    """单个 MC 游戏事件类型的声明式规格。"""

    name: str
    aliases: tuple[str, ...] = ()
    priority: int = EventPriority.NORMAL
    cooldown: CooldownPolicy = CooldownPolicy.NORMAL
    high_priority: bool = False
    supports_inline_sight: bool = False
    requires_task_ack: bool = False
    formatter: EventFormatter | None = None
    sender_extractor: SenderExtractor | None = None
    snapshot_hook: SnapshotHook | None = None
    trigger_predicate: TriggerPredicate | None = None


class GameEventRegistry:
    """统一游戏事件注册中心（单一事实源）。"""

    def __init__(self) -> None:
        self._specs: dict[str, EventSpec] = {}
        self._aliases: dict[str, str] = {}

    def register(self, spec: EventSpec) -> EventSpec:
        canonical = spec.name.strip().lower()
        if not canonical:
            raise ValueError("事件规范名不能为空")
        self._specs[canonical] = spec
        self._aliases[canonical] = canonical
        for alias in spec.aliases:
            al = alias.strip().lower()
            if al:
                self._aliases[al] = canonical
        return spec

    def canonical_name(self, event_name: str) -> str:
        key = (event_name or "").strip().lower()
        return self._aliases.get(key, key)

    def get(self, event_name: str) -> EventSpec | None:
        canonical = self.canonical_name(event_name)
        return self._specs.get(canonical)

    def list_specs(self) -> list[EventSpec]:
        return list(self._specs.values())

    def priority_of(self, event_name: str) -> int:
        spec = self.get(event_name)
        return int(spec.priority) if spec is not None else int(EventPriority.NORMAL)

    def cooldown_of(self, event_name: str) -> CooldownPolicy:
        spec = self.get(event_name)
        return spec.cooldown if spec is not None else CooldownPolicy.NORMAL

    def is_high_priority(self, event_name: str) -> bool:
        spec = self.get(event_name)
        return bool(spec.high_priority) if spec is not None else False

    def supports_inline_sight(self, event_name: str) -> bool:
        spec = self.get(event_name)
        return bool(spec.supports_inline_sight) if spec is not None else False

    def requires_task_ack(self, event_name: str) -> bool:
        spec = self.get(event_name)
        return bool(spec.requires_task_ack) if spec is not None else False

    def extract_sender(self, event_name: str, data: dict[str, Any]) -> tuple[str, str]:
        """返回 (sender_id, sender_name)。"""
        spec = self.get(event_name)
        if spec is not None and spec.sender_extractor is not None:
            sid, sname = spec.sender_extractor(data)
            if sid or sname:
                return sid or f"mc_event:{spec.name}", sname or "Minecraft世界"

        ev_key = (event_name or "unknown").strip().lower()
        sender_name = str(
            data.get("player")
            or data.get("player_name")
            or data.get("victim_name")
            or data.get("attacker")
            or data.get("source")
            or "Minecraft世界"
        ).strip()
        sender_id = str(
            data.get("sender_id")
            or data.get("player_id")
            or data.get("victim_id")
            or f"mc_event:{ev_key}"
        ).strip()
        return sender_id, sender_name

    def apply_snapshot_hook(self, event_name: str, snapshot: Any, data: dict[str, Any]) -> None:
        spec = self.get(event_name)
        if spec is not None and spec.snapshot_hook is not None:
            spec.snapshot_hook(snapshot, data)

    def should_trigger(self, event_name: str, data: dict[str, Any]) -> bool:
        spec = self.get(event_name)
        if spec is not None and spec.trigger_predicate is not None:
            return bool(spec.trigger_predicate(data))
        return True

    def format_event(self, event_name: str, data: dict[str, Any]) -> str:
        spec = self.get(event_name)
        if spec is not None and spec.formatter is not None:
            return spec.formatter(data)
        key = (event_name or "unknown").strip().lower()
        return f"[MC事件:{key}] {json.dumps(data, ensure_ascii=False)}"


# ---------------------------------------------------------------------------
# 通用格式化与钩子辅助函数
# ---------------------------------------------------------------------------

def compact_item_id(item_id: Any) -> str:
    text = str(item_id or "").strip()
    if text.startswith("minecraft:"):
        return text[len("minecraft:"):]
    return text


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


def _format_item_delta_list(items: Any) -> str:
    if not isinstance(items, list) or not items:
        return ""
    parts: list[str] = []
    for entry in items[:12]:
        if not isinstance(entry, dict):
            continue
        item_id = compact_item_id(entry.get("item") or entry.get("id") or "")
        if not item_id:
            continue
        count = entry.get("count", 1)
        desc = f"{item_id}x{count}"
        ench = entry.get("enchantments")
        if isinstance(ench, dict) and ench:
            e_str = ",".join(f"{compact_item_id(k)}:{v}" for k, v in list(ench.items())[:4])
            desc += f"[{e_str}]"
        elif isinstance(ench, list) and ench:
            e_str = ",".join(compact_item_id(e) for e in ench[:4] if compact_item_id(e))
            if e_str:
                desc += f"[{e_str}]"
        parts.append(desc)
    return ", ".join(parts)


def _format_pos_dim(data: dict[str, Any]) -> str:
    dim = compact_item_id(data.get("dim") or "")
    x, y, z = data.get("x"), data.get("y"), data.get("z")
    pos = ""
    if all(isinstance(v, (int, float)) for v in (x, y, z)):
        if all(isinstance(v, int) or float(v).is_integer() for v in (x, y, z)):
            pos = f"({int(x)},{int(y)},{int(z)})"
        else:
            pos = f"({float(x):.1f},{float(y):.1f},{float(z):.1f})"
    if dim and pos:
        return f"{dim}{pos}"
    return dim or pos


def _merge_inline_damage_snapshot(snapshot: Any, data: dict[str, Any]) -> None:
    """将模组 damage 事件内联的血量/饱食/护甲同步回本地快照。

    1.2.0-beta：damage.nearby 仅用于当次受击上下文（8 格内至多 5 条），
    禁止写回 snapshot.nearby_entities，避免覆盖完整的 entities 缓存。
    """
    vitals = getattr(snapshot, "vitals", None)
    if not isinstance(vitals, dict):
        return
    hp = data.get("health_after", data.get("health"))
    if isinstance(hp, (int, float)):
        vitals["hp"] = hp
    if isinstance(data.get("max_hp"), (int, float)):
        vitals["max_hp"] = data["max_hp"]
    if isinstance(data.get("food"), (int, float)):
        vitals["food"] = data["food"]
    if isinstance(data.get("armor"), (int, float)):
        vitals["armor"] = data["armor"]


def _format_damage(data: dict[str, Any]) -> str:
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
    inline_sight = str(data.get("sight") or "").strip()
    if inline_sight:
        extras.append(f"眼前视野: {inline_sight}")
    extra_tail = f"（{', '.join(extras)}）" if extras else ""
    return f"[MC事件:受击] 受到来自 {src} 的 {amount} 点伤害，当前生命 {hp_str}{extra_tail}"


def _format_death(data: dict[str, Any]) -> str:
    cause = data.get("message") or data.get("source") or "未知原因"
    inline_sight = str(data.get("sight") or "").strip()
    sight_tail = f"，眼前视野: {inline_sight}" if inline_sight else ""
    return f"[MC事件:死亡] 假人已死亡（{cause}{sight_tail}）"


def _format_inventory_changed(data: dict[str, Any]) -> str:
    player = str(data.get("player") or data.get("player_name") or "玩家").strip()
    added_s = _format_item_delta_list(data.get("added"))
    removed_s = _format_item_delta_list(data.get("removed"))
    segs: list[str] = []
    if added_s:
        segs.append(f"放入: {added_s}")
    if removed_s:
        segs.append(f"拿走: {removed_s}")
    detail = "；".join(segs) if segs else "背包发生变动"
    if data.get("truncated"):
        detail += "（部分条目已省略）"
    return f"[MC事件:背包存取] 玩家 {player} 存取了你的物品（{detail}）"


def _format_nearby_player_death(data: dict[str, Any]) -> str:
    victim = str(data.get("victim_name") or data.get("player_name") or "玩家").strip()
    loc = _format_pos_dim(data)
    msg = str(data.get("message") or "").strip()
    dmg_src = str(data.get("damage_source") or "").strip()
    reason_parts = [p for p in (msg, f"来源:{dmg_src}" if dmg_src and dmg_src not in msg else "") if p]
    loc_part = f"在 {loc} " if loc else ""
    reason_tail = f"（{'，'.join(reason_parts)}）" if reason_parts else ""
    return f"[MC事件:附近玩家死亡] 玩家 {victim} {loc_part}死亡{reason_tail}"


def _format_kill_player(data: dict[str, Any]) -> str:
    victim = str(data.get("victim_name") or data.get("player_name") or data.get("target") or "玩家").strip()
    loc = _format_pos_dim(data)
    msg = str(data.get("message") or "").strip()
    dmg_src = str(data.get("damage_source") or "").strip()
    meta = [
        p
        for p in (
            f"位置:{loc}" if loc else "",
            msg,
            f"来源:{dmg_src}" if dmg_src and dmg_src not in msg else "",
        )
        if p
    ]
    meta_tail = f"（{'，'.join(meta)}）" if meta else ""
    return f"[MC事件:击杀玩家] 击杀了玩家 {victim}{meta_tail}"


def _format_ore_spotted(data: dict[str, Any]) -> str:
    dim = compact_item_id(data.get("dim") or "")
    ores_raw = data.get("ores")
    ore_parts: list[str] = []
    if isinstance(ores_raw, list):
        for o in ores_raw[:16]:
            if not isinstance(o, dict):
                continue
            blk = compact_item_id(o.get("block") or "")
            if not blk:
                continue
            dx, dy, dz = o.get("dx"), o.get("dy"), o.get("dz")
            if all(isinstance(v, (int, float)) for v in (dx, dy, dz)):
                ore_parts.append(f"{blk}(偏移{int(dx):+d},{int(dy):+d},{int(dz):+d})")
            else:
                ore_parts.append(blk)
    dim_prefix = f"在 {dim} " if dim else ""
    ore_str = ", ".join(ore_parts) if ore_parts else "未知矿石"
    return f"[MC事件:发现矿石] {dim_prefix}视野内发现矿石: {ore_str}"


def _format_join(data: dict[str, Any]) -> str:
    player = data.get("player_name") or data.get("sender") or "玩家"
    return f"[MC事件:加入] 玩家 {player} 加入了游戏"


def _format_leave(data: dict[str, Any]) -> str:
    player = data.get("player_name") or data.get("sender") or "玩家"
    return f"[MC事件:离开] 玩家 {player} 离开了游戏"


def _format_advancement(data: dict[str, Any]) -> str:
    player = data.get("player_name") or ""
    adv = data.get("advancement") or data.get("title") or ""
    return f"[MC事件:成就] {player} 达成成就 {adv}".strip()


def _format_dimension_changed(data: dict[str, Any]) -> str:
    dim_from = compact_item_id(data.get("from") or "")
    dim_to = compact_item_id(data.get("to") or data.get("dimension") or "")
    if dim_from and dim_to:
        return f"[MC事件:切换维度] 从 {dim_from} 进入 {dim_to}"
    return f"[MC事件:切换维度] 当前进入 {dim_to or '未知维度'}"


def _format_structure_changed(data: dict[str, Any]) -> str:
    dim = compact_item_id(data.get("dim") or "")
    entered = [
        compact_item_id(s)
        for s in (data.get("entered") if isinstance(data.get("entered"), list) else [])
        if compact_item_id(s)
    ]
    exited = [
        compact_item_id(s)
        for s in (data.get("exited") if isinstance(data.get("exited"), list) else [])
        if compact_item_id(s)
    ]
    segs: list[str] = []
    if entered:
        segs.append(f"进入: {', '.join(entered)}")
    if exited:
        segs.append(f"离开: {', '.join(exited)}")
    dim_prefix = f"在 {dim} " if dim else ""
    detail = "；".join(segs) if segs else "结构区域发生变化"
    return f"[MC事件:结构变化] {dim_prefix}{detail}"


def _format_environment_changed(data: dict[str, Any]) -> str:
    dim = compact_item_id(data.get("dim") or "")
    env_labels = {"surface": "地表", "cave": "地下洞穴"}
    raw_from = str(data.get("from") or "").strip()
    raw_to = str(data.get("to") or "").strip()
    env_from = env_labels.get(raw_from.lower(), raw_from)
    env_to = env_labels.get(raw_to.lower(), raw_to)
    dim_prefix = f"在 {dim} " if dim else ""
    if env_from and env_to:
        return f"[MC事件:环境变化] {dim_prefix}从{env_from}进入{env_to}"
    return f"[MC事件:环境变化] {dim_prefix}当前环境变为{env_to or '未知'}"


def _format_task_finished(data: dict[str, Any]) -> str:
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


def _should_trigger_task_finished(data: dict[str, Any]) -> bool:
    if "notify" in data:
        return bool(data.get("notify"))
    st = str(data.get("status") or "").strip().lower()
    return st == "failed" or bool(data.get("text"))


def _build_default_registry() -> GameEventRegistry:
    reg = GameEventRegistry()
    reg.register(
        EventSpec(
            name=EVENT_CHAT,
            priority=EventPriority.CHAT,
            cooldown=CooldownPolicy.BYPASS,
            high_priority=True,
            supports_inline_sight=True,
        )
    )
    reg.register(
        EventSpec(
            name=EVENT_DEATH,
            priority=EventPriority.DEATH,
            cooldown=CooldownPolicy.BYPASS,
            high_priority=True,
            supports_inline_sight=True,
            formatter=_format_death,
        )
    )
    reg.register(
        EventSpec(
            name=EVENT_DAMAGE,
            priority=EventPriority.DAMAGE,
            cooldown=CooldownPolicy.DAMAGE,
            high_priority=True,
            supports_inline_sight=True,
            formatter=_format_damage,
            snapshot_hook=_merge_inline_damage_snapshot,
        )
    )
    reg.register(
        EventSpec(
            name=EVENT_TASK_FINISHED,
            requires_task_ack=True,
            formatter=_format_task_finished,
            trigger_predicate=_should_trigger_task_finished,
        )
    )
    reg.register(EventSpec(name=EVENT_INVENTORY_CHANGED, formatter=_format_inventory_changed))
    reg.register(EventSpec(name=EVENT_NEARBY_PLAYER_DEATH, formatter=_format_nearby_player_death))
    reg.register(EventSpec(name=EVENT_KILL_PLAYER, formatter=_format_kill_player))
    reg.register(EventSpec(name=EVENT_ORE_SPOTTED, formatter=_format_ore_spotted))
    reg.register(
        EventSpec(
            name=EVENT_DIMENSION_CHANGED,
            aliases=("dimension_change",),
            formatter=_format_dimension_changed,
        )
    )
    reg.register(EventSpec(name=EVENT_STRUCTURE_CHANGED, formatter=_format_structure_changed))
    reg.register(EventSpec(name=EVENT_ENVIRONMENT_CHANGED, formatter=_format_environment_changed))
    reg.register(EventSpec(name=EVENT_JOIN, formatter=_format_join))
    reg.register(EventSpec(name=EVENT_LEAVE, formatter=_format_leave))
    reg.register(EventSpec(name=EVENT_ADVANCEMENT, formatter=_format_advancement))
    return reg


GAME_EVENT_REGISTRY = _build_default_registry()
