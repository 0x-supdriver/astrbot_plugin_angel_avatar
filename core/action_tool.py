"""唯一的 Minecraft 动作下发 LLM 工具（mc_action，动态对齐模组能力集）。"""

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


def _mc_action_schema() -> dict[str, Any]:
    action_task_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "description": "模组已启用的能力名称（以当前上下文 [当前假人已启用能力] 为准）",
            },
            "args": {
                "type": "object",
                "description": "能力参数对象，严格遵循模组上报的 parameters 定义（如 move 使用 x/y/z/mode）",
            },
            "start_time": {
                "type": "integer",
                "minimum": 0,
                "description": "可选，MC 服务端 gameTime tick 开始时刻，0 表示立即执行",
            },
            "end_time": {
                "type": "integer",
                "minimum": 0,
                "description": "可选，MC 服务端 gameTime tick 截止强停时刻，0 表示不限时",
            },
        },
        "required": ["action"],
    }

    schedule_item_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "delay_sec": {
                "type": "number",
                "minimum": 0,
                "description": "相对当前时刻的延迟秒数（与 at_sec 二选一）",
            },
            "at_sec": {
                "type": "number",
                "description": "绝对 Unix 秒级时间戳（与 delay_sec 二选一）",
            },
            "action": {
                "type": "string",
                "description": "单条动作能力名称（若提供 actions 数组则可省略）",
            },
            "args": {
                "type": "object",
                "description": "单条动作参数对象",
            },
            "start_time": {
                "type": "integer",
                "minimum": 0,
                "description": "可选，MC 服务端 gameTime tick 开始时刻",
            },
            "end_time": {
                "type": "integer",
                "minimum": 0,
                "description": "可选，MC 服务端 gameTime tick 截止时刻",
            },
            "actions": {
                "type": "array",
                "items": action_task_schema,
                "description": "到点后整批投递给模组任务队列的动作列表",
            },
        },
    }

    return {
        "type": "object",
        "properties": {
            "astrbot_id": {
                "type": "string",
                "description": "可选，仅跨端远程动作且多假人在线时指定目标假人 astrbot_id；MC 内会话可省略",
            },
            "actions": {
                "type": "array",
                "items": action_task_schema,
                "description": "立即投递给模组任务队列的动作列表（预输入）",
            },
            "schedule": {
                "type": "array",
                "items": schedule_item_schema,
                "description": "插件侧定时投递的任务列表，支持相对延时 delay_sec 与绝对时间 at_sec",
            },
            "clear_pending_schedule": {
                "type": "boolean",
                "description": "是否先取消该假人此前尚未触发的插件侧定时任务",
            },
        },
    }


def _has_nonempty_say_text(item: dict[str, Any]) -> bool:
    if str(item.get("action") or "").strip().lower() != "say":
        return False
    args = item.get("args")
    text = args.get("text") if isinstance(args, dict) and "text" in args else item.get("text")
    return isinstance(text, str) and bool(text.strip())


def _contains_say_action(actions: Any, schedule: Any) -> bool:
    if isinstance(actions, list):
        for item in actions:
            if isinstance(item, dict) and _has_nonempty_say_text(item):
                return True
    if isinstance(schedule, list):
        for item in schedule:
            if not isinstance(item, dict):
                continue
            if _has_nonempty_say_text(item):
                return True
            sub = item.get("actions")
            if isinstance(sub, list):
                for s_item in sub:
                    if isinstance(s_item, dict) and _has_nonempty_say_text(s_item):
                        return True
    return False


@dataclass
class McActionTool(FunctionTool[AstrAgentContext]):
    """唯一负责向 Minecraft 假人下发动作任务队列与定时任务的 LLM 工具。"""

    dispatcher: ActionDispatcher | None = None
    get_window_limit: Callable[[], float] | None = None
    allow_im_remote_action: Callable[[Any], bool] | None = None

    name: str = "mc_action"
    description: str = (
        "向当前 Minecraft 假人下发动作任务队列（预输入）。"
        "可用能力与参数结构以上下文中模组实时上报的 [当前假人已启用能力] 为准；"
        "支持立即投递动作列表（actions），也支持相对时间（delay_sec）与绝对时间（at_sec）定时任务（schedule）。"
    )
    parameters: dict[str, Any] = field(default_factory=_mc_action_schema)

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs: Any) -> str:
        if self.dispatcher is None:
            return json.dumps({"ok": False, "error": "动作分发器未初始化"}, ensure_ascii=False)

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
            if not (self.allow_im_remote_action and self.allow_im_remote_action(event)):
                return json.dumps(
                    {"ok": False, "error": "当前 IM 会话未获远程控制假人动作权限（默认关闭且需命中白名单）"},
                    ensure_ascii=False,
                )
            resolved_id, err = resolve_target_bot_id(
                self.dispatcher.registry,
                str(kwargs.get("astrbot_id") or ""),
            )
            if not resolved_id:
                return json.dumps({"ok": False, "error": err}, ensure_ascii=False)
            astrbot_id = resolved_id

        window_limit = float(self.get_window_limit()) if self.get_window_limit else 60.0
        try:
            result = await self.dispatcher.dispatch(
                astrbot_id=astrbot_id,
                actions=kwargs.get("actions"),
                schedule=kwargs.get("schedule"),
                max_window_sec=window_limit,
                clear_pending_schedule=bool(kwargs.get("clear_pending_schedule", False)),
            )
            if (
                is_mc
                and result.get("ok")
                and _contains_say_action(kwargs.get("actions"), kwargs.get("schedule"))
            ):
                event.set_extra("angelavatar_say_called", True)
            return json.dumps(result, ensure_ascii=False)
        except ActionValidationError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps(
                {"ok": False, "error": f"动作下发失败: {exc}"},
                ensure_ascii=False,
            )
