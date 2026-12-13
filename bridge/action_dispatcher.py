"""动作任务队列校验、定时调度与非阻塞下发器（对齐模组能力集与 tasks 队列协议）。"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .instance_registry import InstanceRegistry
from .protocol import DIR_S2C, MSG_ACTION, MSG_QUERY, make_envelope

QUERY_TARGETS = frozenset(
    {
        "pose",
        "vitals",
        "runtime",
        "hands",
        "hotbar",
        "inventory",
        "world_env",
        "entities",
    }
)


class ActionValidationError(ValueError):
    """动作参数、能力校验或时间窗口校验失败。"""


@dataclass(slots=True)
class ActionTask:
    """对齐模组任务队列格式的单条动作任务。"""

    action: str
    args: dict[str, Any] = field(default_factory=dict)

    def to_task_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "args": dict(self.args),
        }


@dataclass(slots=True)
class ScheduledJob:
    """校验通过后的插件侧定时下发任务（到点后以整批 tasks 队列投递给模组）。"""

    delay_sec: float
    tasks: list[ActionTask]


_TASK_ENVELOPE_KEYS = frozenset({"action", "args"})
_FORBIDDEN_TIME_KEYS = frozenset({"start_time", "end_time", "timeout_ticks"})
_SCHEDULE_ENVELOPE_KEYS = frozenset({"delay_sec", "at_sec", "actions"})


def _coerce_action_task(
    raw: Any,
    index_label: str,
    allowed_actions: set[str] | None = None,
    *,
    reserved_keys: frozenset[str] = _TASK_ENVELOPE_KEYS,
) -> ActionTask:
    if not isinstance(raw, dict):
        raise ActionValidationError(f"{index_label} 必须为 JSON 对象")

    action = str(raw.get("action") or "").strip()
    if not action:
        raise ActionValidationError(f"{index_label} 缺少非空 action 字段")
    if allowed_actions and action not in allowed_actions:
        raise ActionValidationError(
            f"{index_label} 中的动作 '{action}' 不在当前假人已启用能力列表中，"
            f"可用能力: {sorted(allowed_actions)}"
        )

    for bad_key in _FORBIDDEN_TIME_KEYS:
        if bad_key in raw:
            raise ActionValidationError(
                f"{index_label} 不允许携带已移除字段 '{bad_key}'（含 0 也会被模组拒绝）；"
                "请改用 schedule 或原语自身的 duration_ticks / args.queue / args.preempt"
            )

    raw_args = raw.get("args")
    if raw_args is not None and not isinstance(raw_args, dict):
        raise ActionValidationError(f"{index_label}.args 必须为 JSON 对象")

    if isinstance(raw_args, dict):
        for bad_key in _FORBIDDEN_TIME_KEYS:
            if bad_key in raw_args:
                raise ActionValidationError(
                    f"{index_label}.args 不允许携带已移除字段 '{bad_key}'（含 0 也会被模组拒绝）；"
                    "请改用 schedule 或原语自身的 duration_ticks / args.queue / args.preempt"
                )

    # 兼容 LLM 将动作参数拍平到顶层的写法（如 {"action":"say","text":"..."}）；显式 args 字段优先
    normalized_args: dict[str, Any] = {
        k: v for k, v in raw.items() if k not in reserved_keys
    }
    if isinstance(raw_args, dict):
        normalized_args.update(raw_args)

    return ActionTask(
        action=action,
        args=normalized_args,
    )


def validate_action_payload(
    *,
    actions: list[dict[str, Any]] | None,
    schedule: list[dict[str, Any]] | None,
    max_window_sec: float,
    allowed_actions: set[str] | None = None,
    now_sec: float | None = None,
) -> tuple[list[ActionTask], list[ScheduledJob]]:
    """动态校验动作列表与相对/绝对定时任务，强制插件侧时间窗口上限。"""
    if max_window_sec <= 0:
        raise ActionValidationError("action_time_window_sec 配置必须大于 0")

    current_time = time.time() if now_sec is None else float(now_sec)
    immediate_tasks: list[ActionTask] = []
    if actions is not None:
        if not isinstance(actions, list):
            raise ActionValidationError("actions 必须为数组")
        for idx, item in enumerate(actions):
            immediate_tasks.append(
                _coerce_action_task(item, f"actions[{idx}]", allowed_actions=allowed_actions)
            )

    scheduled_jobs: list[ScheduledJob] = []
    if schedule is not None:
        if not isinstance(schedule, list):
            raise ActionValidationError("schedule 必须为数组")
        for idx, item in enumerate(schedule):
            if not isinstance(item, dict):
                raise ActionValidationError(f"schedule[{idx}] 必须为 JSON 对象")

            has_delay = item.get("delay_sec") is not None
            has_at = item.get("at_sec") is not None
            if has_delay == has_at:
                raise ActionValidationError(
                    f"schedule[{idx}] 必须且只能指定 delay_sec（相对秒）或 at_sec（绝对秒）之一"
                )

            if has_delay:
                delay_raw = item["delay_sec"]
                if not isinstance(delay_raw, (int, float)) or isinstance(delay_raw, bool):
                    raise ActionValidationError(f"schedule[{idx}].delay_sec 必须为数字")
                delay_sec = float(delay_raw)
                if delay_sec < 0:
                    raise ActionValidationError(f"schedule[{idx}].delay_sec 不能小于 0")
            else:
                at_raw = item["at_sec"]
                if not isinstance(at_raw, (int, float)) or isinstance(at_raw, bool):
                    raise ActionValidationError(f"schedule[{idx}].at_sec 必须为数字（Unix 秒）")
                delay_sec = float(at_raw) - current_time
                if delay_sec < 0:
                    raise ActionValidationError(
                        f"schedule[{idx}].at_sec 已过期（落后当前 {-delay_sec:.2f}s）"
                    )

            if delay_sec > max_window_sec:
                raise ActionValidationError(
                    f"schedule[{idx}] 触发延时 {delay_sec:.2f}s 超过配置的时间窗口上限 {max_window_sec}s"
                )

            sub_actions = item.get("actions")
            if sub_actions is not None:
                if not isinstance(sub_actions, list) or not sub_actions:
                    raise ActionValidationError(f"schedule[{idx}].actions 必须为非空数组")
                job_tasks = [
                    _coerce_action_task(
                        sub,
                        f"schedule[{idx}].actions[{j}]",
                        allowed_actions=allowed_actions,
                    )
                    for j, sub in enumerate(sub_actions)
                ]
            else:
                job_tasks = [
                    _coerce_action_task(
                        item,
                        f"schedule[{idx}]",
                        allowed_actions=allowed_actions,
                        reserved_keys=_TASK_ENVELOPE_KEYS | _SCHEDULE_ENVELOPE_KEYS,
                    )
                ]

            scheduled_jobs.append(ScheduledJob(delay_sec=delay_sec, tasks=job_tasks))

    if not immediate_tasks and not scheduled_jobs:
        raise ActionValidationError("actions 与 schedule 不能同时为空")

    return immediate_tasks, scheduled_jobs


class ActionDispatcher:
    """负责向在线假人直接投递 tasks 任务队列并管理插件侧定时任务（无阻塞强 ACK）。"""

    def __init__(self, registry: InstanceRegistry, logger: Any) -> None:
        self.registry = registry
        self.logger = logger
        self._bot_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._pending_queries: dict[str, asyncio.Future[dict[str, Any]]] = {}

    def _track_task(self, astrbot_id: str, task: asyncio.Task[Any]) -> None:
        bucket = self._bot_tasks.setdefault(astrbot_id, set())
        bucket.add(task)

        def _cleanup(done: asyncio.Task[Any]) -> None:
            bucket.discard(done)
            if not done.cancelled():
                exc = done.exception()
                if exc is not None:
                    self.logger.error(
                        f"[angel_avatar] 假人 {astrbot_id} 定时任务异常: {exc}",
                        exc_info=True,
                    )

        task.add_done_callback(_cleanup)

    async def cancel_bot_tasks(self, astrbot_id: str) -> int:
        """取消指定假人尚未触发的插件侧定时任务。"""
        tasks = list(self._bot_tasks.get(astrbot_id, set()))
        if not tasks:
            return 0
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return len(tasks)

    async def shutdown(self) -> None:
        for astrbot_id in list(self._bot_tasks.keys()):
            await self.cancel_bot_tasks(astrbot_id)
        for fut in list(self._pending_queries.values()):
            if not fut.done():
                fut.cancel()
        self._pending_queries.clear()

    def handle_query_result(self, astrbot_id: str, payload: dict[str, Any]) -> None:
        """处理模组上行 query_result，按 request_id 唤醒对应异步查询。"""
        request_id = str(payload.get("request_id") or "").strip()
        if not request_id:
            return
        fut = self._pending_queries.pop(request_id, None)
        if fut is not None and not fut.done():
            fut.set_result(dict(payload))

        if payload.get("ok") and isinstance(payload.get("data"), dict):
            target = str(payload.get("target") or "").strip().lower()
            if target:
                self.registry.get_snapshot(astrbot_id).apply_state_report(
                    target, payload["data"], seq=None
                )

    async def query_state(
        self,
        *,
        astrbot_id: str,
        target: str,
        params: dict[str, Any] | None = None,
        timeout_sec: float = 5.0,
    ) -> dict[str, Any]:
        """向在线假人发送统一主动查询请求并等待结果。"""
        target_l = (target or "").strip().lower()
        if target_l not in QUERY_TARGETS:
            raise ActionValidationError(
                f"不支持的查询 target '{target}'，允许值: {sorted(QUERY_TARGETS)}"
            )

        conn = self.registry.get_connection(astrbot_id)
        if conn is None:
            raise ActionValidationError(f"假人 '{astrbot_id}' 当前未连接（不在线）")

        clean_params: dict[str, Any] = {}
        if target_l == "entities" and params and params.get("radius") is not None:
            radius_raw = params["radius"]
            if not isinstance(radius_raw, (int, float)) or isinstance(radius_raw, bool):
                raise ActionValidationError("entities.radius 必须为数字")
            radius = float(radius_raw)
            if not (1.0 <= radius <= 24.0):
                raise ActionValidationError("entities.radius 必须在 1.0 ~ 24.0 之间")
            clean_params["radius"] = radius

        request_id = f"req_{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_queries[request_id] = fut

        env = make_envelope(
            MSG_QUERY,
            {
                "request_id": request_id,
                "target": target_l,
                "params": clean_params,
            },
            direction=DIR_S2C,
            msg_id=request_id,
        )
        try:
            await conn.send_text(env.to_json())
            return await asyncio.wait_for(fut, timeout=timeout_sec)
        except asyncio.TimeoutError as exc:
            self._pending_queries.pop(request_id, None)
            raise ActionValidationError(
                f"查询 {target_l} 超时（>{timeout_sec:.1f}s）"
            ) from exc
        except Exception:
            self._pending_queries.pop(request_id, None)
            raise

    async def _send_tasks_batch(self, astrbot_id: str, tasks: list[ActionTask]) -> str | None:
        conn = self.registry.get_connection(astrbot_id)
        if conn is None:
            self.logger.warning(
                f"[angel_avatar] 假人 {astrbot_id} 已断开连接，跳过投递 {len(tasks)} 条任务"
            )
            return None

        batch_id = uuid.uuid4().hex[:12]
        env = make_envelope(
            MSG_ACTION,
            {"tasks": [t.to_task_dict() for t in tasks]},
            direction=DIR_S2C,
            msg_id=batch_id,
        )
        await conn.send_text(env.to_json())
        return batch_id

    async def dispatch(
        self,
        *,
        astrbot_id: str,
        actions: list[dict[str, Any]] | None,
        schedule: list[dict[str, Any]] | None,
        max_window_sec: float,
        clear_pending_schedule: bool = False,
        now_sec: float | None = None,
    ) -> dict[str, Any]:
        """按模组能力集动态校验并投递 tasks 队列与定时任务，立即返回摘要。"""
        conn = self.registry.get_connection(astrbot_id)
        if conn is None:
            raise ActionValidationError(f"假人 '{astrbot_id}' 当前未连接（不在线）")

        snapshot = self.registry.get_snapshot(astrbot_id)
        allowed_actions = snapshot.capability_names if snapshot.capability_names else None

        immediate_tasks, scheduled_jobs = validate_action_payload(
            actions=actions,
            schedule=schedule,
            max_window_sec=max_window_sec,
            allowed_actions=allowed_actions,
            now_sec=now_sec,
        )

        cancelled_count = 0
        if clear_pending_schedule:
            cancelled_count = await self.cancel_bot_tasks(astrbot_id)

        dispatched_batch_id: str | None = None
        if immediate_tasks:
            dispatched_batch_id = await self._send_tasks_batch(astrbot_id, immediate_tasks)

        scheduled_summary: list[dict[str, Any]] = []
        for job in scheduled_jobs:
            scheduled_summary.append(
                {
                    "delay_sec": round(job.delay_sec, 3),
                    "actions": [t.action for t in job.tasks],
                }
            )
            task = asyncio.create_task(
                self._run_scheduled_job(astrbot_id, job.delay_sec, job.tasks)
            )
            self._track_task(astrbot_id, task)

        return {
            "ok": True,
            "dispatched_only": True,
            "astrbot_id": astrbot_id,
            "request_id": dispatched_batch_id,
            "dispatched_batch_id": dispatched_batch_id,
            "cancelled_previous": cancelled_count,
            "immediate_actions": [t.action for t in immediate_tasks],
            "scheduled": scheduled_summary,
        }

    async def _run_scheduled_job(
        self,
        astrbot_id: str,
        delay_sec: float,
        tasks: list[ActionTask],
    ) -> None:
        if delay_sec > 0:
            await asyncio.sleep(delay_sec)
        try:
            await self._send_tasks_batch(astrbot_id, tasks)
        except Exception as exc:
            self.logger.warning(
                f"[angel_avatar] 假人 {astrbot_id} 定时任务投递失败: {exc}"
            )
