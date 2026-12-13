"""1.2.0-beta runtime 快照与 task_finished / task_ack 回执去重测试。"""

from __future__ import annotations

import json
import unittest
from typing import Any

from bridge.action_dispatcher import ActionDispatcher
from bridge.envelope_handler import BridgeEnvelopeHandler
from bridge.instance_registry import InstanceRegistry, LiveConnection
from bridge.protocol import (
    DIR_C2S,
    DIR_S2C,
    MSG_BATCH,
    MSG_EVENT,
    MSG_TASK_ACK,
    Envelope,
    make_envelope,
    parse_envelope,
)


class _DummyLogger:
    def info(self, *a: Any, **kw: Any) -> None:
        pass

    def warning(self, *a: Any, **kw: Any) -> None:
        pass

    def error(self, *a: Any, **kw: Any) -> None:
        pass

    def debug(self, *a: Any, **kw: Any) -> None:
        pass


class TaskAckAndRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.logger = _DummyLogger()
        self.registry = InstanceRegistry()
        self.dispatcher = ActionDispatcher(self.registry, self.logger)
        self.triggered_events: list[tuple[str, Envelope]] = []

        async def _on_event(aid: str, env: Envelope) -> None:
            self.triggered_events.append((aid, env))

        self.handler = BridgeEnvelopeHandler(
            dispatcher=self.dispatcher,
            on_game_event=_on_event,
            logger=self.logger,
            registry=self.registry,
        )

    async def _make_conn(self, aid: str) -> tuple[LiveConnection, list[dict[str, Any]]]:
        sent: list[dict[str, Any]] = []

        async def _send(text: str) -> None:
            sent.append(json.loads(text))

        async def _close(_code: int, _reason: str) -> None:
            return None

        conn = LiveConnection(astrbot_id=aid, send_text=_send, close_ws=_close)
        ok = await self.registry.register_connection(conn)
        self.assertTrue(ok)
        return conn, sent

    async def test_runtime_cooldown_clear_and_target_uuid_lookup(self) -> None:
        snap = self.registry.get_snapshot("ava1")
        snap.apply_state_report(
            "entities",
            {
                "radius": 16.0,
                "entities": [
                    {
                        "uuid": "uuid-zombie-1",
                        "channel": "HOSTILE",
                        "name": "Zombie",
                        "type": "zombie",
                        "dist": 4.5,
                    }
                ],
            },
            seq=1,
        )
        snap.apply_state_report(
            "runtime",
            {
                "player_id": "angel_avatar_001",
                "tick": 100,
                "running": [{"task_id": "t1", "action": "attack", "target_uuid": "uuid-zombie-1"}],
                "queued": [],
                "cooldowns": {"attack": 10},
                # 旧 done 字段应被忽略
                "done": [{"action": "legacy", "status": "completed"}],
            },
            seq=1,
        )
        s1 = snap.format_compact_summary()
        self.assertIn("attack(target=Zombie(4.5m))", s1)
        self.assertIn("attack:10t", s1)
        self.assertEqual(len(snap.recent_done_tasks), 0)

        # entities 清空 + runtime 缺失 cooldowns：不再沿用旧位置且清空冷却
        snap.apply_state_report("entities", {"radius": 16.0, "entities": []}, seq=2)
        snap.apply_state_report(
            "runtime",
            {
                "player_id": "angel_avatar_001",
                "tick": 105,
                "running": [{"task_id": "t1", "action": "attack", "target_uuid": "uuid-zombie-1"}],
                "queued": [],
            },
            seq=2,
        )
        s2 = snap.format_compact_summary()
        self.assertIn("target_uuid=uuid-zom", s2)
        self.assertNotIn("Zombie(4.5m)", s2)
        self.assertNotIn("冷却=", s2)

    async def test_task_finished_silent_ack_dedup_limit_and_reconnect_persistence(self) -> None:
        conn1, sent1 = await self._make_conn("ava1")
        tid = "550e8400-e29b-41d4-a716-446655440000"
        ev = make_envelope(
            MSG_EVENT,
            {
                "event": "task_finished",
                "data": {
                    "task_id": tid,
                    "action": "follow",
                    "status": "preempted",
                    "tick": 123,
                    "reason": "被同通道新任务抢占",
                    "notify": False,
                },
            },
            direction=DIR_C2S,
        )

        # 1. 首次收到 notify=false：静默入库 + 发第 1 次 s2c task_ack，不唤醒模型
        await self.handler.dispatch_envelope("ava1", conn1, ev)
        snap = self.registry.get_snapshot("ava1")
        self.assertEqual(len(snap.recent_done_tasks), 1)
        first_recorded_at = snap.recent_done_tasks[0]["_recorded_at"]
        self.assertEqual(len(self.triggered_events), 0)
        self.assertEqual(len(sent1), 1)
        self.assertEqual(sent1[0]["type"], MSG_TASK_ACK)
        self.assertEqual(sent1[0]["dir"], DIR_S2C)
        self.assertEqual(sent1[0]["payload"]["task_id"], tid)
        # 确保 task_ack 可被协议解析器识别
        parsed_ack = parse_envelope(json.dumps(sent1[0]))
        self.assertEqual(parsed_ack.type, MSG_TASK_ACK)

        # 2. 重复投递 3 次（含首次共 4 次 ACK），第 5 次超过限额不再发 ACK，且不重复入库/不刷新 TTL
        for _ in range(4):
            await self.handler.dispatch_envelope("ava1", conn1, ev)
        self.assertEqual(len(sent1), 4)
        self.assertEqual(len(snap.recent_done_tasks), 1)
        self.assertEqual(snap.recent_done_tasks[0]["_recorded_at"], first_recorded_at)
        self.assertEqual(len(self.triggered_events), 0)

        # 3. 写入超过 32 条其他任务挤出展示缓存 + 模拟断线重连后，旧 tid 仍应被去重
        for i in range(40):
            snap.record_task_finished({"task_id": f"other-{i}", "action": "move", "status": "completed"})
        self.assertEqual(len(snap.recent_done_tasks), 32)

        self.registry.unregister_connection("ava1", conn1)
        conn2, sent2 = await self._make_conn("ava1")

        # 迟到的旧连接 conn1 发来帧应被隔离忽略
        ev_new_on_old_conn = make_envelope(
            MSG_EVENT,
            {"event": "task_finished", "data": {"task_id": "stale-conn-task", "action": "say", "status": "failed", "notify": True}},
            direction=DIR_C2S,
        )
        await self.handler.dispatch_envelope("ava1", conn1, ev_new_on_old_conn)
        self.assertEqual(len(self.triggered_events), 0)

        # 新连接 conn2 重发已满 4 次的旧 tid -> 仅去重，不再 ACK、不入库、不触发模型
        await self.handler.dispatch_envelope("ava1", conn2, ev)
        self.assertEqual(len(sent2), 0)
        self.assertEqual(len(self.triggered_events), 0)

    async def test_task_finished_notify_true_in_batch_and_write_failure_no_ack(self) -> None:
        conn, sent = await self._make_conn("ava2")
        batch_env = make_envelope(
            MSG_BATCH,
            {
                "items": [
                    {
                        "id": "sub-1",
                        "type": MSG_EVENT,
                        "payload": {
                            "event": "task_finished",
                            "data": {
                                "task_id": "tid-fail-1",
                                "action": "mine",
                                "status": "failed",
                                "tick": 500,
                                "reason": "目标方块不可达",
                                "notify": True,
                            },
                        },
                    }
                ]
            },
            direction=DIR_C2S,
        )
        await self.handler.dispatch_envelope("ava2", conn, batch_env)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["type"], MSG_TASK_ACK)
        self.assertEqual(sent[0]["payload"]["task_id"], "tid-fail-1")
        self.assertEqual(len(self.triggered_events), 1)

        # 模拟写缓存失败：不得发 ACK
        orig_fn = self.registry.record_task_finished

        def _boom(*_a: Any, **_kw: Any) -> tuple[bool, bool]:
            raise RuntimeError("disk/cache error")

        self.registry.record_task_finished = _boom  # type: ignore[method-assign]
        try:
            ev_err = make_envelope(
                MSG_EVENT,
                {"event": "task_finished", "data": {"task_id": "tid-boom", "action": "move", "status": "failed", "notify": True}},
                direction=DIR_C2S,
            )
            await self.handler.dispatch_envelope("ava2", conn, ev_err)
            self.assertEqual(len(sent), 1)  # 未新增 ACK
            self.assertEqual(len(self.triggered_events), 1)
        finally:
            self.registry.record_task_finished = orig_fn  # type: ignore[method-assign]


if __name__ == "__main__":
    unittest.main()
