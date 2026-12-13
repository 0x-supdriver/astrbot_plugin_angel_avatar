"""Minecraft 假人本地状态摘要查询 LLM 工具（query_avatar_state）。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from astrbot.api import FunctionTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.astr_agent_context import AstrAgentContext

try:
    from ..bridge.action_dispatcher import ActionDispatcher
except ImportError:
    from bridge.action_dispatcher import ActionDispatcher
from .cross_platform import resolve_target_bot_id
from .platform_utils import is_avatar_platform_event

DEFAULT_MAX_ENTITIES = 16


def _query_avatar_state_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "astrbot_id": {
                "type": "string",
                "description": "可选，跨端（如 QQ）查询且多个假人在线时指定目标假人 astrbot_id；单假人在线或 MC 内会话可省略",
            },
        },
        "required": [],
    }


@dataclass
class QueryAvatarStateTool(FunctionTool[AstrAgentContext]):
    """读取假人本地实时同步的状态摘要（支持 MC 内与授权 IM 跨端只读查询，不走额外网络往返）。"""

    dispatcher: ActionDispatcher | None = None
    allow_im_query: Callable[[Any], bool] | None = None
    max_entities_getter: Callable[[], int] | None = None

    name: str = "query_avatar_state"
    description: str = (
        "查询 Minecraft 假人的最新状态摘要（summary，含位置、生命、装备、快捷栏、全量背包、世界环境、附近实体与运行态）。"
    )
    parameters: dict[str, Any] = field(default_factory=_query_avatar_state_schema)

    def _resolve_max_entities(self) -> int:
        """summary 返回给 LLM 的附近实体条数上限；配置缺失或非法时保持默认 16。"""
        if self.max_entities_getter is None:
            return DEFAULT_MAX_ENTITIES
        try:
            return max(1, min(64, int(self.max_entities_getter())))
        except (TypeError, ValueError):
            return DEFAULT_MAX_ENTITIES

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
                "summary": snap.format_compact_summary(
                    max_entities=self._resolve_max_entities()
                ),
            },
            ensure_ascii=False,
        )
