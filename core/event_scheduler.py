"""按假人实例隔离的优先级事件调度器（chat 优先、积压低优事件自动合并/丢弃）。"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

DispatchFn = Callable[[], Awaitable[None]]

PRIO_CHAT = 0
PRIO_DEATH = 1
PRIO_DAMAGE = 2
PRIO_OTHER = 3


def event_priority(event_name: str) -> int:
    name = (event_name or "").strip().lower()
    if name == "chat":
        return PRIO_CHAT
    if name == "death":
        return PRIO_DEATH
    if name == "damage":
        return PRIO_DAMAGE
    return PRIO_OTHER


@dataclass(slots=True)
class PendingEvent:
    event_name: str
    priority: int
    dispatch: DispatchFn
    enqueued_at: float = field(default_factory=time.monotonic)


@dataclass
class _BotQueueState:
    in_flight_since: float | None = None
    pending: list[PendingEvent] = field(default_factory=list)
    watchdog_task: asyncio.Task[None] | None = None


class BotEventScheduler:
    """避免低优先级事件（damage/join/state）积压阻塞玩家 chat 对话。

    规则：
    - 同一假人空闲时，事件 0ms 立即推入 AstrBot 主管道；
    - 假人当前有事件在管道内执行时，新事件进入轻量优先级缓冲：
      1. 新 `chat` 到达时，立即丢弃缓冲中所有非 `chat` 事件（damage/join/sight_player 等），最多保留最近 3 条 `chat`；
      2. 新 `death` 到达时，丢弃缓冲中的 `damage` 及低优事件，并合并同类 `death`；
      3. 新 `damage` 到达时，若已有 `chat`/`death` 等待则直接丢弃（快照已更新），否则替换旧的待处理 `damage`；
      4. 其他低优事件若已有更高优事件等待则丢弃，否则仅保留最新 1 条。
    - 当前回合结束（`on_turn_finished`）或超过安全兜底超时（`in_flight_timeout_sec`）后，自动放出最高优先级待处理事件。
    """

    def __init__(
        self,
        *,
        in_flight_timeout_sec: float = 45.0,
        max_pending_chats: int = 3,
    ) -> None:
        self._timeout = max(1.0, float(in_flight_timeout_sec))
        self._max_chats = max(1, int(max_pending_chats))
        self._states: dict[str, _BotQueueState] = {}

    def _get_state(self, astrbot_id: str) -> _BotQueueState:
        st = self._states.get(astrbot_id)
        if st is None:
            st = _BotQueueState()
            self._states[astrbot_id] = st
        return st

    def _cancel_watchdog(self, st: _BotQueueState) -> None:
        task = st.watchdog_task
        st.watchdog_task = None
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            # 严禁取消当前正在执行的 watchdog 自身，否则后续 await dispatch() 会立即抛 CancelledError 吞掉事件
            if task is not current:
                task.cancel()

    def _arm_watchdog(self, astrbot_id: str, st: _BotQueueState) -> None:
        self._cancel_watchdog(st)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _watchdog() -> None:
            try:
                await asyncio.sleep(self._timeout)
                await self.on_turn_finished(astrbot_id)
            except asyncio.CancelledError:
                return

        st.watchdog_task = loop.create_task(_watchdog())

    async def enqueue(
        self,
        astrbot_id: str,
        event_name: str,
        dispatch: DispatchFn,
    ) -> str:
        st = self._get_state(astrbot_id)
        now = time.monotonic()

        # 若上一回合超时未收到完成回调，自动释放槽位防止死锁
        if st.in_flight_since is not None and (now - st.in_flight_since) >= self._timeout:
            st.in_flight_since = None
            self._cancel_watchdog(st)

        if st.in_flight_since is None:
            st.in_flight_since = now
            self._arm_watchdog(astrbot_id, st)
            await dispatch()
            return "dispatched"

        prio = event_priority(event_name)
        item = PendingEvent(event_name=event_name, priority=prio, dispatch=dispatch, enqueued_at=now)

        if prio == PRIO_CHAT:
            # 丢弃所有积压的非 chat 事件
            chats = [p for p in st.pending if p.priority == PRIO_CHAT]
            chats.append(item)
            if len(chats) > self._max_chats:
                chats = chats[-self._max_chats :]
            st.pending = chats
            return "queued_high"

        if prio == PRIO_DEATH:
            kept = [p for p in st.pending if p.priority < PRIO_DEATH]
            kept.append(item)
            st.pending = kept
            return "queued"

        if prio == PRIO_DAMAGE:
            if any(p.priority < PRIO_DAMAGE for p in st.pending):
                return "dropped_by_higher"
            # 仅保留最新 1 条受击事件（旧受击被合并替换，低优事件被丢弃）
            st.pending = [item]
            return "coalesced"

        # PRIO_OTHER
        if any(p.priority < PRIO_OTHER for p in st.pending):
            return "dropped_by_higher"
        st.pending = [item]
        return "coalesced"

    async def on_turn_finished(self, astrbot_id: str) -> bool:
        """当前回合结束后弹出最高优先级待处理事件；返回是否派发了下一条。"""
        st = self._states.get(astrbot_id)
        if st is None:
            return False

        self._cancel_watchdog(st)
        if not st.pending:
            st.in_flight_since = None
            return False

        # 取优先级最高（数值最小）且最早入队的一条
        st.pending.sort(key=lambda p: (p.priority, p.enqueued_at))
        next_item = st.pending.pop(0)
        st.in_flight_since = time.monotonic()
        self._arm_watchdog(astrbot_id, st)
        try:
            await next_item.dispatch()
        except Exception:
            st.in_flight_since = None
            self._cancel_watchdog(st)
            raise
        return True

    def touch_in_flight(self, astrbot_id: str) -> None:
        """工具调用期间刷新活跃心跳，避免长 tool loop 被误判超时。"""
        st = self._states.get(astrbot_id)
        if st is not None and st.in_flight_since is not None:
            st.in_flight_since = time.monotonic()
            self._arm_watchdog(astrbot_id, st)

    def clear_bot(self, astrbot_id: str) -> None:
        st = self._states.pop(astrbot_id, None)
        if st is not None:
            self._cancel_watchdog(st)

    def shutdown(self) -> None:
        for st in self._states.values():
            self._cancel_watchdog(st)
        self._states.clear()

    def pending_count(self, astrbot_id: str) -> int:
        st = self._states.get(astrbot_id)
        return len(st.pending) if st is not None else 0

    def is_busy(self, astrbot_id: str) -> bool:
        st = self._states.get(astrbot_id)
        if st is None:
            return False
        if st.pending:
            return True
        if st.in_flight_since is not None and (time.monotonic() - st.in_flight_since) < self._timeout:
            return True
        return False
