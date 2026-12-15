"""假人实例注册表、可用机器人同步与世界状态快照存储。"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .protocol import (
    CONN_MODE_MOD_TO_BOT,
    DEFAULT_MOD_WS_PATH,
    build_mod_ws_url,
    is_reverse_connection_mode,
    normalize_connection_mode,
    normalize_mod_path,
    redact_url,
    split_mod_ws_url,
)

try:
    from ..core.event_registry import CooldownPolicy, GAME_EVENT_REGISTRY
except ImportError:
    from core.event_registry import CooldownPolicy, GAME_EVENT_REGISTRY


SendTextFn = Callable[[str], Awaitable[None]]
CloseWsFn = Callable[[int, str], Awaitable[None]]


@dataclass
class BotEntry:
    """配置面板中的单个假人实例定义（唯一事实源）。"""

    astrbot_id: str
    display_name: str = "天使化身"
    persona_id: str = "default"
    astrbot_ref: str = ""
    enabled: bool = True
    connection_mode: str = CONN_MODE_MOD_TO_BOT
    mod_address: str = ""
    mod_path: str = DEFAULT_MOD_WS_PATH
    mod_player_id: str = ""
    mod_ws_url: str = ""
    server_token: str = field(default="", repr=False)

    @property
    def umo(self) -> str:
        """合成事件在 AstrBot 中对应的 unified_msg_origin（统一模拟群聊身份）。"""
        return f"angelavatar:GroupMessage:{self.astrbot_id}"

    def resolved_mod_ws_url(self) -> tuple[str, str | None]:
        """优先用 (mod_address, mod_path, mod_player_id) 组装完整 URL；兼容旧 mod_ws_url。"""
        if self.mod_address or self.mod_player_id:
            return build_mod_ws_url(
                self.connection_mode,
                self.mod_address,
                self.mod_path or DEFAULT_MOD_WS_PATH,
                self.mod_player_id,
            )
        if self.mod_ws_url:
            addr, prefix, pid = split_mod_ws_url(self.mod_ws_url)
            if addr and pid:
                return build_mod_ws_url(self.connection_mode, addr, prefix, pid)
        return build_mod_ws_url(
            self.connection_mode,
            self.mod_address,
            self.mod_path or DEFAULT_MOD_WS_PATH,
            self.mod_player_id,
        )


@dataclass
class WorldSnapshot:
    """假人最新游戏世界状态、能力集与运行态缓存（用于压缩注入上下文）。"""

    pose: dict[str, Any] = field(default_factory=dict)
    vitals: dict[str, Any] = field(default_factory=dict)
    hands: dict[str, Any] = field(default_factory=dict)
    hotbar: dict[str, Any] = field(default_factory=dict)
    inventory: list[dict[str, Any]] = field(default_factory=list)
    nearby_entities: list[dict[str, Any]] = field(default_factory=list)
    time_weather: dict[str, Any] = field(default_factory=dict)
    sight_summary: str = ""
    capabilities: list[dict[str, Any]] = field(default_factory=list)
    capability_names: set[str] = field(default_factory=set)
    task_queue_format: str = ""
    runtime_state: dict[str, Any] = field(default_factory=dict)
    mc_player_id: str = ""
    mc_display_name: str = ""
    recent_done_tasks: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=32))
    # 跨重连保留的 task_id -> 已发送 ACK 次数（含首次最多 4 次），不依赖 32 条展示缓存
    task_ack_counts: OrderedDict[str, int] = field(default_factory=OrderedDict)
    extra_states: dict[str, Any] = field(default_factory=dict)
    recent_events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=10))
    last_seq_by_kind: dict[str, int] = field(default_factory=dict)
    updated_at: float = 0.0

    def reset_for_new_connection(self) -> None:
        """连接换代时清空易变世界状态与 seq 水位，保留跨重连的 task_ack 去重记录。"""
        self.pose.clear()
        self.vitals.clear()
        self.hands.clear()
        self.hotbar.clear()
        self.inventory.clear()
        self.nearby_entities.clear()
        self.time_weather.clear()
        self.sight_summary = ""
        self.capabilities.clear()
        self.capability_names.clear()
        self.task_queue_format = ""
        self.runtime_state.clear()
        self.mc_player_id = ""
        self.mc_display_name = ""
        self.extra_states.clear()
        self.last_seq_by_kind.clear()
        self.updated_at = 0.0

    def apply_state_report(self, kind: str, data: dict[str, Any], seq: int | None = None) -> bool:
        """合并状态上报，若 seq 乱序/重复则返回 False。"""
        if seq is not None and kind:
            prev_seq = self.last_seq_by_kind.get(kind)
            if prev_seq is not None and seq <= prev_seq:
                return False
            self.last_seq_by_kind[kind] = seq

        self.updated_at = time.time()
        kind_l = (kind or "").strip().lower()
        if kind_l == "pose":
            self.pose = dict(data)
        elif kind_l == "vitals":
            self.vitals = dict(data)
        elif kind_l == "hands":
            self.hands = dict(data)
        elif kind_l == "hotbar":
            self.hotbar = dict(data)
        elif kind_l == "inventory":
            items = data.get("items") if isinstance(data.get("items"), list) else []
            self.inventory = list(items)
            if "armor" in data or "off_hand" in data:
                self.extra_states["inventory_meta"] = {
                    k: data[k] for k in ("armor", "off_hand") if k in data
                }
            else:
                self.extra_states.pop("inventory_meta", None)
        elif kind_l == "entities":
            entities = data.get("entities") if isinstance(data.get("entities"), list) else []
            self.nearby_entities = [dict(e) if isinstance(e, dict) else e for e in entities]
        elif kind_l == "world_env":
            self.time_weather = dict(data)
        elif kind_l == "sight":
            # 1.2.0-beta：第一人称方块感知短句（最多 100 字），空串清除缓存
            self.sight_summary = str(data.get("summary") or "").strip()
        elif kind_l == "capabilities":
            raw_caps = data.get("capabilities")
            if isinstance(raw_caps, list):
                self.capabilities = [dict(c) for c in raw_caps if isinstance(c, dict)]
                self.capability_names = {
                    str(c.get("name") or "").strip()
                    for c in self.capabilities
                    if str(c.get("name") or "").strip()
                }
            tqf = data.get("task_queue_format")
            if isinstance(tqf, str):
                self.task_queue_format = tqf
            pid = str(data.get("player_id") or "").strip()
            if pid:
                self.mc_player_id = pid
            dname = str(data.get("display_name") or "").strip()
            if dname:
                self.mc_display_name = dname
        elif kind_l == "runtime":
            # 1.2.0-beta：runtime 为完整可覆盖快照，移除 done 与 active_targets；缺失 cooldowns 时清空
            pid = str(data.get("player_id") or "").strip()
            if pid:
                self.mc_player_id = pid
            dname = str(data.get("display_name") or "").strip()
            if dname:
                self.mc_display_name = dname
            self.runtime_state = {
                "player_id": data.get("player_id"),
                "display_name": data.get("display_name"),
                "tick": data.get("tick"),
                "running": [dict(r) for r in data.get("running") if isinstance(r, dict)]
                if isinstance(data.get("running"), list)
                else [],
                "queued": [dict(q) for q in data.get("queued") if isinstance(q, dict)]
                if isinstance(data.get("queued"), list)
                else [],
                "cooldowns": dict(data.get("cooldowns"))
                if isinstance(data.get("cooldowns"), dict)
                else {},
            }
        else:
            self.extra_states[kind_l or "custom"] = dict(data)
        return True

    def record_task_finished(
        self,
        data: dict[str, Any],
        *,
        max_acks: int = 4,
        max_dedup_entries: int = 2048,
        now_ts: float | None = None,
    ) -> tuple[bool, bool]:
        """按 task_id 去重写入 recent_done_tasks，并返回 (is_first_seen, should_send_ack)。

        - 首次见到 task_id：写入展示缓存后记录 ack_count=1，返回 (True, True)。
        - 重复投递：不重复入库、不刷新 TTL；若已发 ACK < max_acks（默认 4，含首次 + 最多 3 次重发）则补发 ACK。
        - 写缓存失败直接抛异常，调用方不得发送 ACK。
        """
        task_id = str(data.get("task_id") or "").strip()
        if not task_id:
            return False, False

        existing_count = self.task_ack_counts.get(task_id)
        if existing_count is not None:
            if existing_count < max_acks:
                self.task_ack_counts[task_id] = existing_count + 1
                self.task_ack_counts.move_to_end(task_id)
                return False, True
            return False, False

        recorded_at = time.time() if now_ts is None else now_ts
        entry = dict(data)
        entry["task_id"] = task_id
        entry["_recorded_at"] = recorded_at
        self.recent_done_tasks.append(entry)
        self.updated_at = recorded_at

        self.task_ack_counts[task_id] = 1
        while len(self.task_ack_counts) > max_dedup_entries:
            self.task_ack_counts.popitem(last=False)
        return True, True

    def record_event(self, event_name: str, data: dict[str, Any]) -> None:
        self.updated_at = time.time()
        self.recent_events.append(
            {"event": event_name, "data": dict(data), "ts": self.updated_at}
        )

    @staticmethod
    def _format_compact_params(params: dict[str, Any]) -> str:
        """将 JSON Schema 参数压缩为紧凑签名，显著降低 LLM system_prompt token 占用。"""
        props = params.get("properties")
        if not isinstance(props, dict):
            return json.dumps(params, ensure_ascii=False, separators=(",", ":"))
        if not props:
            return ""
        required = set(params.get("required") or []) if isinstance(params.get("required"), list) else set()
        parts: list[str] = []
        for pname, pspec in props.items():
            if not isinstance(pspec, dict):
                parts.append(str(pname))
                continue
            ptype = str(pspec.get("type") or "any")
            mark = "*" if pname in required else "?"
            enum_vals = pspec.get("enum")
            if isinstance(enum_vals, list) and enum_vals:
                type_str = "|".join(str(v) for v in enum_vals[:8])
                parts.append(f"{pname}{mark}:{ptype}[{type_str}]")
            else:
                parts.append(f"{pname}{mark}:{ptype}")
        return ", ".join(parts)

    def format_capabilities_prompt(self) -> str:
        """将模组上报的当前假人已启用能力清单格式化为超紧凑 LLM 提示文本（保留全部参数名与类型）。"""
        if not self.capabilities:
            return "[当前可用能力] 模组尚未上报 capabilities，请等待连接同步后再下发复杂动作。"

        lines = ["[当前假人已启用能力（*为必填参数，仅允许调用以下能力）]"]
        for cap in self.capabilities:
            name = str(cap.get("name") or "").strip()
            if not name:
                continue
            channel = str(cap.get("channel") or "").strip()
            desc = str(cap.get("description") or "").strip()
            params = cap.get("parameters")
            sig = self._format_compact_params(params) if isinstance(params, dict) else ""
            header = f"- {name}({sig})" if sig else f"- {name}()"
            if channel:
                header += f" [{channel}]"
            if desc:
                header += f": {desc}"
            lines.append(header)
        return "\n".join(lines)

    def format_compact_summary(
        self,
        *,
        done_ttl_sec: float = 60.0,
        now_ts: float | None = None,
        max_entities: int = 16,
        include_sight: bool = True,
    ) -> str:
        """压缩为省 token 的当前世界状态与运行态文本块。"""
        lines: list[str] = []
        if self.pose:
            x = self.pose.get("x")
            y = self.pose.get("y")
            z = self.pose.get("z")
            dim = self.pose.get("dim", "overworld")
            yaw = self.pose.get("yaw")
            pitch = self.pose.get("pitch")
            pos_str = f"({x:.1f}, {y:.1f}, {z:.1f})" if all(
                isinstance(v, (int, float)) for v in (x, y, z)
            ) else str(self.pose)
            look_str = (
                f" 朝向({yaw:.0f}, {pitch:.0f})"
                if isinstance(yaw, (int, float)) and isinstance(pitch, (int, float))
                else ""
            )
            lines.append(f"- 位置: {dim} {pos_str}{look_str}")

        if self.vitals:
            hp = self.vitals.get("hp", "?")
            max_hp = self.vitals.get("max_hp", 20)
            food = self.vitals.get("food", "?")
            vital_str = f"- 生命/饥饿: {hp}/{max_hp} HP, {food}/20 饱食"
            if "armor" in self.vitals:
                vital_str += f", {self.vitals['armor']} 护甲"
            if "air" in self.vitals:
                vital_str += f", 氧气 {self.vitals['air']}/{self.vitals.get('max_air', 300)}"
            lines.append(vital_str)

        def _strip_ns(val: Any) -> str:
            text = str(val or "").strip()
            if text.startswith("minecraft:"):
                return text[len("minecraft:"):]
            return text

        if self.hands:
            def _fmt_hand(h: Any) -> str:
                if not isinstance(h, dict):
                    return "空"
                item = str(h.get("item") or "").strip()
                count = h.get("count", 0)
                if not item or item in ("minecraft:air", "air") or not count:
                    return "空"
                return f"{_strip_ns(item)}x{count}"

            lines.append(
                f"- 双手: 主手={_fmt_hand(self.hands.get('main_hand'))}, "
                f"副手={_fmt_hand(self.hands.get('off_hand'))}"
            )

        hotbar_slots_shown: set[int] = set()
        if self.hotbar:
            sel = self.hotbar.get("selected_slot", 0)
            slots = self.hotbar.get("slots") if isinstance(self.hotbar.get("slots"), list) else []
            hb_items = []
            for s in slots[:9]:
                if not isinstance(s, dict):
                    continue
                slot_idx = s.get("slot", "?")
                if isinstance(slot_idx, int):
                    hotbar_slots_shown.add(slot_idx)
                hb_items.append(
                    f"[{slot_idx}]{_strip_ns(s.get('item', 'empty'))}x{s.get('count', 1)}"
                )
            hb_str = ", ".join(hb_items) if hb_items else "空"
            lines.append(f"- 快捷栏(当前槽{sel}): {hb_str}")

        if self.time_weather:
            t_val = self.time_weather.get("day_time", "")
            weather = ""
            if self.time_weather.get("thundering"):
                weather = "雷暴"
            elif self.time_weather.get("raining"):
                weather = "下雨"
            elif "is_day" in self.time_weather:
                weather = "白天" if self.time_weather["is_day"] else "夜晚"
            biome = self.time_weather.get("biome", "")
            env_parts = [str(p) for p in (t_val, weather, biome) if p != ""]
            lines.append(f"- 世界环境: {' '.join(env_parts)}".strip())

        if include_sight and self.sight_summary:
            lines.append(f"- 眼前视野: {self.sight_summary}")

        if self.nearby_entities:
            ent_limit = max(1, int(max_entities))
            compact_entities = []
            for ent in self.nearby_entities[:ent_limit]:
                if not isinstance(ent, dict):
                    continue
                name = ent.get("name") or ent.get("type") or "unknown"
                ch = str(ent.get("channel") or "").strip().upper()
                dist = ent.get("dist")
                ex, ey, ez = ent.get("x"), ent.get("y"), ent.get("z")
                suffix = []
                euuid = str(ent.get("uuid") or "").strip()
                if euuid:
                    suffix.append(f"id:{euuid[:8]}")
                if ch:
                    suffix.append(ch)
                if ch == "FAKE_PLAYER" and ent.get("player_id"):
                    suffix.append(f"pid:{ent['player_id']}")
                if isinstance(dist, (int, float)):
                    suffix.append(f"{dist:.1f}m")
                if all(isinstance(v, (int, float)) for v in (ex, ey, ez)):
                    suffix.append(f"@({ex:.1f},{ey:.1f},{ez:.1f})")
                hp, max_hp = ent.get("hp"), ent.get("max_hp")
                if isinstance(hp, (int, float)) and isinstance(max_hp, (int, float)):
                    suffix.append(f"HP:{hp:.0f}/{max_hp:.0f}")
                if isinstance(ent.get("facing_deg"), (int, float)):
                    suffix.append(f"面朝:{ent['facing_deg']:.0f}°")
                rs = ent.get("radial_speed")
                if isinstance(rs, (int, float)) and abs(rs) >= 0.01:
                    suffix.append(f"径向:{rs:+.2f}")
                ts = ent.get("tangential_speed")
                if isinstance(ts, (int, float)) and abs(ts) >= 0.01:
                    suffix.append(f"切向:{ts:+.2f}")
                vs = ent.get("vertical_speed")
                if isinstance(vs, (int, float)) and abs(vs) >= 0.01:
                    suffix.append(f"垂直:{vs:+.2f}")
                mh = _strip_ns(ent.get("main_hand"))
                oh = _strip_ns(ent.get("off_hand"))
                if mh:
                    suffix.append(f"主手:{mh}")
                if oh:
                    suffix.append(f"副手:{oh}")
                equip = ent.get("equipment")
                if isinstance(equip, dict) and equip:
                    eq_parts = [
                        f"{slot}={_strip_ns(val)}"
                        for slot, val in equip.items()
                        if _strip_ns(val) and _strip_ns(val) not in ("air", "empty")
                    ]
                    if eq_parts:
                        suffix.append(f"装备:{'/'.join(eq_parts)}")
                if ent.get("blocked"):
                    suffix.append("遮挡")
                if ent.get("sneaking"):
                    suffix.append("潜行")
                if ent.get("baby"):
                    suffix.append("幼年")
                if ent.get("tamed"):
                    suffix.append("已驯服")
                if ent.get("angry"):
                    suffix.append("激怒")
                if ent.get("charged"):
                    suffix.append("高压")
                if ent.get("swelling"):
                    suffix.append("蓄爆")
                if ent.get("stared_at"):
                    suffix.append("被注视")
                tuuid = str(ent.get("target_uuid") or "").strip()
                if tuuid:
                    suffix.append(f"目标:{tuuid[:8]}")
                if isinstance(ent.get("size"), int) and not isinstance(ent.get("size"), bool):
                    suffix.append(f"体型:{ent['size']}")
                if isinstance(ent.get("fuse_ticks"), int) and not isinstance(ent.get("fuse_ticks"), bool):
                    suffix.append(f"引信:{ent['fuse_ticks']}t")
                if isinstance(ent.get("dragon_phase"), int) and not isinstance(ent.get("dragon_phase"), bool):
                    suffix.append(f"阶段:{ent['dragon_phase']}")
                if ch == "VEHICLE":
                    if ent.get("empty"):
                        suffix.append("空载")
                    passengers = ent.get("passengers")
                    if isinstance(passengers, list) and passengers:
                        p_ids = [str(p)[:8] for p in passengers if str(p).strip()]
                        if p_ids:
                            suffix.append(f"乘客:[{','.join(p_ids)}]")
                if ch == "AREA_EFFECT_CLOUD":
                    if isinstance(ent.get("radius"), (int, float)):
                        suffix.append(f"半径:{ent['radius']:.1f}")
                    effects = ent.get("effects")
                    if isinstance(effects, list) and effects:
                        eff_names = [_strip_ns(e) for e in effects if _strip_ns(e)]
                        if eff_names:
                            suffix.append(f"效果:{','.join(eff_names)}")
                    rem = ent.get("remaining_ticks")
                    if isinstance(rem, int) and not isinstance(rem, bool):
                        suffix.append("剩余:无限" if rem < 0 else f"剩余:{rem}t")
                if ch == "ITEM" and ent.get("item"):
                    suffix.append(f"{_strip_ns(ent['item'])}x{ent.get('count', 1)}")
                compact_entities.append(f"{name}({', '.join(suffix)})" if suffix else str(name))
            if compact_entities:
                extra_cnt = (
                    f" …(共{len(self.nearby_entities)}个)"
                    if len(self.nearby_entities) > ent_limit
                    else ""
                )
                lines.append(f"- 附近实体: {', '.join(compact_entities)}{extra_cnt}")

        inv_meta = self.extra_states.get("inventory_meta")
        if isinstance(inv_meta, dict) and inv_meta.get("armor"):
            armor_raw = inv_meta["armor"]
            armor_parts: list[str] = []
            if isinstance(armor_raw, dict):
                for slot_name, val in armor_raw.items():
                    if isinstance(val, dict):
                        aid = _strip_ns(val.get("id") or val.get("item") or "")
                        acnt = val.get("count", 1)
                        if aid and aid not in ("air", "empty") and acnt:
                            armor_parts.append(f"{slot_name}={aid}")
                    else:
                        aid = _strip_ns(val)
                        if aid and aid not in ("air", "empty"):
                            armor_parts.append(f"{slot_name}={aid}")
            elif isinstance(armor_raw, list):
                for entry in armor_raw:
                    if isinstance(entry, dict):
                        aid = _strip_ns(entry.get("id") or entry.get("item") or "")
                        acnt = entry.get("count", 1)
                        if aid and aid not in ("air", "empty") and acnt:
                            slot_label = entry.get("slot")
                            armor_parts.append(f"{slot_label}={aid}" if slot_label is not None else aid)
                    else:
                        aid = _strip_ns(entry)
                        if aid and aid not in ("air", "empty"):
                            armor_parts.append(aid)
            if armor_parts:
                lines.append(f"- 护甲装备: {', '.join(armor_parts)}")

        if self.inventory:
            compact_inv = []
            skip_hotbar = bool(self.hotbar)
            for item in self.inventory:
                if not isinstance(item, dict):
                    continue
                slot = item.get("slot", "?")
                # 若上方已输出快捷栏，则跳过 0..8 槽位避免整行重复
                if skip_hotbar and isinstance(slot, int) and (0 <= slot <= 8 or slot in hotbar_slots_shown):
                    continue
                item_id = _strip_ns(item.get("id") or item.get("item") or "")
                count = item.get("count", 1)
                if not item_id or item_id in ("air", "empty") or (isinstance(count, (int, float)) and count <= 0):
                    continue
                compact_inv.append(f"[{slot}]{item_id}x{count}")
            if compact_inv:
                label = "背包(非快捷栏)" if skip_hotbar else "快捷栏/背包"
                lines.append(f"- {label}: {', '.join(compact_inv)}")

        if self.runtime_state:
            tick = self.runtime_state.get("tick")
            running = self.runtime_state.get("running") or []
            queued = self.runtime_state.get("queued") or []
            cooldowns = self.runtime_state.get("cooldowns") or {}
            # 仅用最新 entities[].uuid 关联 target_uuid，未命中时不沿用旧位置
            entity_by_uuid = {
                str(e.get("uuid")): e
                for e in self.nearby_entities
                if isinstance(e, dict) and e.get("uuid")
            }

            def _fmt_task(t: dict[str, Any]) -> str:
                act = t.get("action", "?")
                meta: list[str] = []
                if t.get("suspended"):
                    meta.append("已暂停")
                tuuid = str(t.get("target_uuid") or "").strip()
                if tuuid:
                    ent = entity_by_uuid.get(tuuid)
                    if ent is not None:
                        ename = ent.get("name") or ent.get("type") or tuuid[:8]
                        edist = ent.get("dist")
                        meta.append(
                            f"target={ename}({edist:.1f}m)"
                            if isinstance(edist, (int, float))
                            else f"target={ename}"
                        )
                    else:
                        meta.append(f"target_uuid={tuuid[:8]}")
                return f"{act}({', '.join(meta)})" if meta else str(act)

            rt_parts: list[str] = []
            if tick is not None:
                rt_parts.append(f"tick={tick}")
            if running:
                run_s = ", ".join(_fmt_task(r) for r in running[:6] if isinstance(r, dict))
                if run_s:
                    rt_parts.append(f"执行中=[{run_s}]")
            if queued:
                q_s = ", ".join(_fmt_task(q) for q in queued[:6] if isinstance(q, dict))
                if q_s:
                    rt_parts.append(f"排队中=[{q_s}]")
            if cooldowns:
                cd_s = ", ".join(f"{k}:{v}t" for k, v in list(cooldowns.items())[:6])
                rt_parts.append(f"冷却=[{cd_s}]")
            if rt_parts:
                lines.append(f"- 动作运行态: {' | '.join(rt_parts)}")

        if self.recent_done_tasks:
            now_val = time.time() if now_ts is None else now_ts
            fresh_done = [
                item
                for item in self.recent_done_tasks
                if done_ttl_sec <= 0
                or (now_val - float(item.get("_recorded_at", now_val))) <= done_ttl_sec
            ]
            done_strs: list[str] = []
            for item in fresh_done[-6:]:
                act = item.get("action", "?")
                status = item.get("status", "?")
                tick = item.get("tick")
                finish_cause = str(item.get("finish_cause") or "").strip()
                msg_or_reason = str(item.get("reason") or item.get("message") or "").strip()
                result_obj = item.get("result")
                entry = f"{act}:{status}"
                if finish_cause:
                    entry += f"[{finish_cause}]"
                if tick is not None:
                    entry += f"@{tick}"
                details: list[str] = []
                if msg_or_reason:
                    details.append(msg_or_reason[:60])
                if isinstance(result_obj, dict) and result_obj:
                    res_s = json.dumps(result_obj, ensure_ascii=False, separators=(",", ":"))
                    if len(res_s) > 80:
                        res_s = res_s[:77] + "..."
                    details.append(f"result={res_s}")
                if details:
                    entry += f"({'; '.join(details)})"
                done_strs.append(entry)
            if done_strs:
                lines.append(f"- 最近完成任务: {', '.join(done_strs)}")

        if not lines:
            return "[游戏状态] 暂无详细快照上报。"
        return "[当前游戏状态]\n" + "\n".join(lines)


@dataclass
class LiveConnection:
    """已通过 auth 鉴权的活跃 WebSocket 连接。"""

    astrbot_id: str
    send_text: SendTextFn
    close_ws: CloseWsFn
    connected_at: float = field(default_factory=time.time)
    last_heartbeat_at: float = field(default_factory=time.time)
    metadata: dict[str, Any] = field(default_factory=dict)


MC_ID_PATTERN = re.compile(r"^[A-Za-z0-9_]{3,16}$")


def validate_mc_id(value: Any) -> tuple[bool, str]:
    """校验假人 ID 是否符合 Minecraft Java 版玩家 ID 规范（3~16 位英文字母/数字/下划线）。"""
    if not isinstance(value, str):
        return False, "必须为字符串"
    s = value.strip()
    if not s:
        return False, "不能为空"
    if not (3 <= len(s) <= 16):
        return False, f"长度需为 3~16 个字符（当前 {len(s)} 位）"
    if not MC_ID_PATTERN.match(s):
        return False, "仅允许英文字母 (A-Z, a-z)、数字 (0-9) 和下划线 (_)，不能包含中文、空格或特殊字符"
    return True, ""


def generate_default_astrbot_id(seed_name: str = "") -> str:
    """为假人配置生成符合 Minecraft 规范（3~16 位 ASCII 字母/数字/下划线）的默认唯一 ID。"""
    clean = "".join(
        ch.lower() if (ch.isascii() and ch.isalnum()) else "_"
        for ch in (seed_name or "").strip()
    )
    clean = "_".join(part for part in clean.split("_") if part)[:5].strip("_")
    if clean:
        suffix = uuid.uuid4().hex[:6]
        return f"bot_{clean}_{suffix}"[:16]
    suffix = uuid.uuid4().hex[:8]
    return f"bot_{suffix}"


class InstanceRegistry:
    """管理所有假人配置项与实时连接路由，确保配置面板 ID 为唯一事实源。"""

    def __init__(self) -> None:
        self._bots: dict[str, BotEntry] = {}
        self._connections: dict[str, LiveConnection] = {}
        self._snapshots: dict[str, WorldSnapshot] = {}
        self._last_trigger_ts: dict[str, float] = {}
        self._last_damage_trigger_ts: dict[str, float] = {}

    def sync_from_config(
        self,
        config: dict[str, Any],
        discovered_bots: list[dict[str, str]] | None = None,
    ) -> tuple[bool, list[str]]:
        """从插件配置同步假人条目，必要时补全默认生成的 astrbot_id 与可用机器人对照表。

        Returns:
            (config_changed, removed_online_ids)
        """
        changed = False
        raw_bots = config.get("bots")
        if not isinstance(raw_bots, list):
            raw_bots = []
            config["bots"] = raw_bots
            changed = True

        existing_refs: set[str] = set()
        used_ids: set[str] = set()
        normalized_entries: list[dict[str, Any]] = []

        for item in raw_bots:
            if not isinstance(item, dict):
                changed = True
                continue
            entry = dict(item)
            if entry.get("__template_key") != "bot":
                entry["__template_key"] = "bot"
                changed = True

            persona_id = str(entry.get("persona_id") or "default").strip() or "default"
            display_name = str(entry.get("display_name") or persona_id).strip() or persona_id
            astrbot_ref = str(entry.get("astrbot_ref") or f"persona:{persona_id}").strip()
            aid = str(entry.get("astrbot_id") or "").strip()
            aid_ok, _ = validate_mc_id(aid)
            if not aid_ok or aid in used_ids:
                aid = generate_default_astrbot_id(persona_id)
                while aid in used_ids:
                    aid = generate_default_astrbot_id(persona_id)
                entry["astrbot_id"] = aid
                changed = True

            if "enabled" not in entry:
                entry["enabled"] = True
                changed = True
            conn_mode = normalize_connection_mode(entry.get("connection_mode"))
            mod_address = str(entry.get("mod_address") or "").strip()
            mod_path, _ = normalize_mod_path(entry.get("mod_path"), default=DEFAULT_MOD_WS_PATH)
            mod_player_id = str(entry.get("mod_player_id") or "").strip()
            mod_ws_url = str(entry.get("mod_ws_url") or "").strip()
            # 兼容旧配置：若仅填了 mod_ws_url 而三字段为空，自动拆解回填
            if not mod_address and not mod_player_id and mod_ws_url:
                s_addr, s_path, s_pid = split_mod_ws_url(mod_ws_url)
                if s_addr:
                    mod_address = s_addr
                    mod_path = s_path
                    mod_player_id = s_pid
            server_token = str(entry.get("server_token") or "").strip()
            for k, v in (
                ("connection_mode", conn_mode),
                ("mod_address", mod_address),
                ("mod_path", mod_path),
                ("mod_player_id", mod_player_id),
                ("mod_ws_url", mod_ws_url),
                ("server_token", server_token),
            ):
                if k not in entry or entry.get(k) != v:
                    entry[k] = v
                    changed = True
            entry["persona_id"] = persona_id
            entry["display_name"] = display_name
            entry["astrbot_ref"] = astrbot_ref

            used_ids.add(aid)
            existing_refs.add(astrbot_ref)
            normalized_entries.append(entry)

        auto_discover = bool(config.get("auto_discover_bots", True))
        if auto_discover and discovered_bots:
            for disc in discovered_bots:
                ref = str(disc.get("astrbot_ref") or "").strip()
                persona_id = str(disc.get("persona_id") or "default").strip() or "default"
                display_name = str(disc.get("display_name") or persona_id).strip() or persona_id
                if ref and ref in existing_refs:
                    continue
                aid = generate_default_astrbot_id(persona_id)
                while aid in used_ids:
                    aid = generate_default_astrbot_id(persona_id)
                used_ids.add(aid)
                if ref:
                    existing_refs.add(ref)
                normalized_entries.append(
                    {
                        "__template_key": "bot",
                        "astrbot_id": aid,
                        "display_name": display_name,
                        "persona_id": persona_id,
                        "astrbot_ref": ref or f"persona:{persona_id}",
                        "enabled": True,
                        "connection_mode": CONN_MODE_MOD_TO_BOT,
                        "mod_address": "",
                        "mod_path": DEFAULT_MOD_WS_PATH,
                        "mod_player_id": "",
                        "mod_ws_url": "",
                        "server_token": "",
                    }
                )
                changed = True

        if normalized_entries != raw_bots:
            config["bots"] = normalized_entries
            changed = True

        new_bots: dict[str, BotEntry] = {}
        for entry in normalized_entries:
            bot = BotEntry(
                astrbot_id=entry["astrbot_id"],
                display_name=entry["display_name"],
                persona_id=entry["persona_id"],
                astrbot_ref=entry["astrbot_ref"],
                enabled=bool(entry.get("enabled", True)),
                connection_mode=normalize_connection_mode(entry.get("connection_mode")),
                mod_address=str(entry.get("mod_address") or "").strip(),
                mod_path=str(entry.get("mod_path") or DEFAULT_MOD_WS_PATH).strip() or DEFAULT_MOD_WS_PATH,
                mod_player_id=str(entry.get("mod_player_id") or "").strip(),
                mod_ws_url=str(entry.get("mod_ws_url") or "").strip(),
                server_token=str(entry.get("server_token") or "").strip(),
            )
            new_bots[bot.astrbot_id] = bot
            self._snapshots.setdefault(bot.astrbot_id, WorldSnapshot())

        removed_or_disabled = [
            aid
            for aid in list(self._connections.keys())
            if aid not in new_bots or not new_bots[aid].enabled
        ]
        self._bots = new_bots

        summary_json = self.build_available_summary_json(discovered_bots or [])
        if config.get("available_astrbot_bots") != summary_json:
            config["available_astrbot_bots"] = summary_json
            changed = True

        return changed, removed_or_disabled

    def build_available_summary_json(self, discovered_bots: list[dict[str, str]]) -> str:
        """生成插件配置面板中展示的可用机器人与唯一 astrbot_id 对照 JSON。"""
        rows: list[dict[str, Any]] = []
        for bot in self._bots.values():
            rows.append(
                {
                    "astrbot_id": bot.astrbot_id,
                    "display_name": bot.display_name,
                    "persona_id": bot.persona_id,
                    "astrbot_ref": bot.astrbot_ref,
                    "enabled": bot.enabled,
                    "connection_mode": bot.connection_mode,
                    "mod_address": bot.mod_address,
                    "mod_path": bot.mod_path,
                    "mod_player_id": bot.mod_player_id,
                    "mod_ws_url": redact_url(bot.resolved_mod_ws_url()[0]) if is_reverse_connection_mode(bot.connection_mode) else "",
                    "has_server_token": bool(bot.server_token),
                    "online": bot.astrbot_id in self._connections,
                }
            )
        summary = {
            "configured_bots": rows,
            "discovered_astrbot_sources": discovered_bots,
        }
        return json.dumps(summary, ensure_ascii=False, indent=2)

    def get_bot(self, astrbot_id: str) -> BotEntry | None:
        return self._bots.get((astrbot_id or "").strip())

    def list_bots(self) -> list[BotEntry]:
        return list(self._bots.values())

    def get_connection(self, astrbot_id: str) -> LiveConnection | None:
        return self._connections.get((astrbot_id or "").strip())

    def list_online_ids(self) -> list[str]:
        return list(self._connections.keys())

    async def register_connection(self, conn: LiveConnection) -> bool:
        """按 astrbot_id 原子占用连接，健康旧连接优先。

        已存在其他连接时只拒绝新连接并返回 False，不重置旧快照 seq、不断开旧连接、不触发旧会话清理。
        """
        old = self._connections.get(conn.astrbot_id)
        if old is not None and old is not conn:
            return False
        self._connections[conn.astrbot_id] = conn
        snapshot = self._snapshots.setdefault(conn.astrbot_id, WorldSnapshot())
        # 新建连接（旧连接已释放）换代时清空旧状态与 seq 水位，保留跨重连 task_ack 去重表
        if old is not conn:
            snapshot.reset_for_new_connection()
        return True

    def unregister_connection(self, astrbot_id: str, conn: LiveConnection | None = None) -> None:
        current = self._connections.get(astrbot_id)
        if current is None:
            return
        if conn is None or current is conn:
            self._connections.pop(astrbot_id, None)

    def get_snapshot(self, astrbot_id: str) -> WorldSnapshot:
        return self._snapshots.setdefault(astrbot_id, WorldSnapshot())

    def record_task_finished(
        self, astrbot_id: str, data: dict[str, Any]
    ) -> tuple[bool, bool]:
        """按假人与 task_id 去重记录任务终态并返回 (is_first_seen, should_send_ack)。"""
        return self.get_snapshot(astrbot_id).record_task_finished(data)

    def should_trigger_pipeline(
        self,
        astrbot_id: str,
        *,
        event_name: str = "",
        min_interval_sec: float = 1.5,
        damage_cooldown_sec: float = 2.5,
        high_priority: bool = False,
    ) -> bool:
        """判断当前上行事件是否应触发主管道 LLM 思考（含受击防风暴冷却）。"""
        ev = (event_name or "").strip().lower()
        now = time.monotonic()
        policy = GAME_EVENT_REGISTRY.cooldown_of(ev)

        if policy == CooldownPolicy.BYPASS or (high_priority and policy != CooldownPolicy.DAMAGE):
            self._last_trigger_ts[astrbot_id] = now
            return True

        if policy == CooldownPolicy.DAMAGE:
            last_dmg = self._last_damage_trigger_ts.get(astrbot_id, 0.0)
            if now - last_dmg < max(0.0, damage_cooldown_sec):
                return False
            self._last_damage_trigger_ts[astrbot_id] = now
            self._last_trigger_ts[astrbot_id] = now
            return True

        last = self._last_trigger_ts.get(astrbot_id, 0.0)
        if now - last < max(0.0, min_interval_sec):
            return False
        self._last_trigger_ts[astrbot_id] = now
        return True
