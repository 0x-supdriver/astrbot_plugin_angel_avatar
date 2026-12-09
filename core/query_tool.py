"""统一的 Minecraft 假人状态主动查询 LLM 工具（query_avatar_state）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from astrbot.api import FunctionTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext

try:
    from ..bridge.action_dispatcher import ActionDispatcher, ActionValidationError
except ImportError:
    from bridge.action_dispatcher import ActionDispatcher, ActionValidationError
from .cross_platform import resolve_target_bot_id
from .platform_utils import is_avatar_platform_event


def _strip_mc_ns(val: Any) -> Any:
    if isinstance(val, str) and val.startswith("minecraft:"):
        return val[len("minecraft:"):]
    return val


def _compact_query_result(
    target: str,
    result: dict[str, Any],
    *,
    max_entities: int = 16,
    max_json_chars: int = 2400,
) -> str:
    """精简实时查询返回值：去掉内部 request_id 与 minecraft: 前缀，并对实体列表和总长度设上限。"""
    if not isinstance(result, dict):
        raw = json.dumps(result, ensure_ascii=False)
        return raw[:max_json_chars] + "...[truncated]" if len(raw) > max_json_chars else raw

    cleaned: dict[str, Any] = {
        k: v for k, v in result.items() if k != "request_id"
    }
    data = cleaned.get("data")
    if isinstance(data, dict):
        data = dict(data)
        if target == "surroundings" and isinstance(data.get("entities"), list):
            ents = data["entities"]
            total = len(ents)
            compact_ents = []
            for ent in ents[:max_entities]:
                if isinstance(ent, dict):
                    e = dict(ent)
                    for key in ("type", "main_hand", "off_hand"):
                        if key in e:
                            e[key] = _strip_mc_ns(e[key])
                    compact_ents.append(e)
                else:
                    compact_ents.append(ent)
            data["entities"] = compact_ents
            if total > max_entities:
                data["total_entities"] = total
                data["truncated"] = True
        elif target in ("inventory", "hotbar"):
            for list_key in ("items", "slots"):
                if isinstance(data.get(list_key), list):
                    compact_list = []
                    for item in data[list_key][:36]:
                        if isinstance(item, dict):
                            it = dict(item)
                            for key in ("id", "item"):
                                if key in it:
                                    it[key] = _strip_mc_ns(it[key])
                            compact_list.append(it)
                        else:
                            compact_list.append(item)
                    data[list_key] = compact_list
        elif target == "hands":
            for hand_key in ("main_hand", "off_hand"):
                if isinstance(data.get(hand_key), dict):
                    h = dict(data[hand_key])
                    if "item" in h:
                        h["item"] = _strip_mc_ns(h["item"])
                    data[hand_key] = h
        cleaned["data"] = data

    serialized = json.dumps(cleaned, ensure_ascii=False)
    if len(serialized) > max_json_chars:
        return json.dumps(
            {
                "ok": bool(cleaned.get("ok", True)),
                "target": target,
                "truncated": True,
                "preview": serialized[: max_json_chars - 80] + "...",
            },
            ensure_ascii=False,
        )
    return serialized


def _query_avatar_state_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "enum": [
                    "summary",
                    "pose",
                    "vitals",
                    "runtime",
                    "hands",
                    "hotbar",
                    "inventory",
                    "world_env",
                    "surroundings",
                ],
                "description": "要查询的状态目标类型（summary 返回本地缓存综合摘要，其余向模组实时查询）",
            },
            "astrbot_id": {
                "type": "string",
                "description": "可选，跨端（如 QQ）查询且多个假人在线时指定目标假人 astrbot_id；单假人在线或 MC 内会话可省略",
            },
            "radius": {
                "type": "number",
                "minimum": 1.0,
                "maximum": 24.0,
                "description": "仅当 target 为 surroundings 时有效，查询半径（1.0~24.0，默认 8.0）",
            },
        },
        "required": ["target"],
    }


@dataclass
class QueryAvatarStateTool(FunctionTool[AstrAgentContext]):
    """唯一负责向 Minecraft 模组发起主动状态查询的 LLM 工具（支持 MC 内与授权 IM 跨端只读查询）。"""

    dispatcher: ActionDispatcher | None = None
    allow_im_query: Callable[[Any], bool] | None = None
    timeout_sec: float = 5.0

    name: str = "query_avatar_state"
    description: str = (
        "查询 Minecraft 假人的实时状态或本地缓存摘要。"
        "支持 target: summary / pose / vitals / runtime / hands / hotbar / inventory / world_env / surroundings。"
    )
    parameters: dict[str, Any] = field(default_factory=_query_avatar_state_schema)

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        if self.dispatcher is None:
            return json.dumps({"ok": False, "error": "查询分发器未初始化"}, ensure_ascii=False)

        event = getattr(context.context, "event", None)
        if event is None:
            return json.dumps({"ok": False, "error": "缺少事件上下文"}, ensure_ascii=False)

        is_mc = is_avatar_platform_event(event)
        if is_mc:
            astrbot_id = str(
                event.get_extra("angelavatar_bot_id") or event.get_session_id() or ""
            ).strip()
            if not astrbot_id:
                return json.dumps({"ok": False, "error": "无法识别当前假人 astrbot_id"}, ensure_ascii=False)
        else:
            if not (self.allow_im_query and self.allow_im_query(event)):
                return json.dumps(
                    {"ok": False, "error": "当前会话未开启跨端查询 MC 假人状态权限"},
                    ensure_ascii=False,
                )
            resolved_id, err = resolve_target_bot_id(
                self.dispatcher.registry,
                str(kwargs.get("astrbot_id") or ""),
            )
            if not resolved_id:
                return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
            astrbot_id = resolved_id

        target = str(kwargs.get("target") or "").strip().lower()
        if target == "summary":
            if self.dispatcher.registry.get_connection(astrbot_id) is None:
                return json.dumps(
                    {
                        "ok": False,
                        "online": False,
                        "astrbot_id": astrbot_id,
                        "target": "summary",
                        "error": f"假人 '{astrbot_id}' 当前未连接（不在线）",
                    },
                    ensure_ascii=False,
                )
            snap = self.dispatcher.registry.get_snapshot(astrbot_id)
            return json.dumps(
                {
                    "ok": True,
                    "astrbot_id": astrbot_id,
                    "target": "summary",
                    "summary": snap.format_compact_summary(),
                },
                ensure_ascii=False,
            )

        params: dict[str, Any] = {}
        if kwargs.get("radius") is not None:
            params["radius"] = kwargs["radius"]

        try:
            result = await self.dispatcher.query_state(
                astrbot_id=astrbot_id,
                target=target,
                params=params,
                timeout_sec=self.timeout_sec,
            )
            return _compact_query_result(target, result)
        except ActionValidationError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps(
                {"ok": False, "error": f"状态查询失败: {exc}"},
                ensure_ascii=False,
            )
