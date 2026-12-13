"""ActionDispatcher 动态能力校验、tasks 队列非阻塞下发与定时窗口上限测试。"""

import asyncio
import json
import time
import unittest

from bridge.action_dispatcher import (
    ActionDispatcher,
    ActionValidationError,
    validate_action_payload,
)
from bridge.instance_registry import InstanceRegistry, LiveConnection


class _DummyLogger:
    def debug(self, *_args, **_kwargs) -> None: ...
    def info(self, *_args, **_kwargs) -> None: ...
    def warning(self, *_args, **_kwargs) -> None: ...
    def error(self, *_args, **_kwargs) -> None: ...


class ActionDispatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.registry = InstanceRegistry()
        self.registry.sync_from_config(
            {
                "auto_discover_bots": False,
                "bots": [
                    {
                        "__template_key": "bot",
                        "astrbot_id": "bot_001",
                        "display_name": "一号机",
                        "persona_id": "default",
                        "enabled": True,
                    }
                ],
            }
        )
        self.dispatcher = ActionDispatcher(self.registry, _DummyLogger())

    async def asyncTearDown(self) -> None:
        await self.dispatcher.shutdown()

    def test_validate_dynamic_capabilities_and_window_limits(self) -> None:
        now = 1_750_000_000.0
        allowed = {"move", "look_at", "say", "emote", "posture"}

        tasks, jobs = validate_action_payload(
            actions=[
                {"action": "look_at", "args": {"x": 10, "y": 65, "z": -5}},
                {"action": "move", "args": {"x": 10, "y": 64, "z": -5, "mode": "walk", "queue": True}},
                {"action": "say", "args": {"text": "hello"}},
            ],
            schedule=[
                {"delay_sec": 15, "action": "emote", "args": {"anim": "wave"}},
                {
                    "at_sec": now + 45,
                    "actions": [{"action": "posture", "args": {"pose": "sneak"}}],
                },
            ],
            max_window_sec=60,
            allowed_actions=allowed,
            now_sec=now,
        )
        self.assertEqual(len(tasks), 3)
        self.assertEqual(tasks[2].args, {"text": "hello"})
        self.assertEqual(len(jobs), 2)

        # 不在模组上报能力列表中的动作被拒绝
        with self.assertRaises(ActionValidationError):
            validate_action_payload(
                actions=[{"action": "fly_to_moon", "args": {}}],
                schedule=None,
                max_window_sec=60,
                allowed_actions=allowed,
                now_sec=now,
            )

        # 模组尚未上报能力时（allowed_actions=None）允许自定义新能力名
        open_tasks, _ = validate_action_payload(
            actions=[{"action": "custom_mod_skill", "args": {"power": 2}}],
            schedule=None,
            max_window_sec=60,
            allowed_actions=None,
            now_sec=now,
        )
        self.assertEqual(open_tasks[0].action, "custom_mod_skill")

        # 超出相对时间窗口上限
        with self.assertRaises(ActionValidationError):
            validate_action_payload(
                actions=None,
                schedule=[{"delay_sec": 61, "action": "say", "args": {"text": "late"}}],
                max_window_sec=60,
                allowed_actions=allowed,
                now_sec=now,
            )

        # 绝对时间过期
        with self.assertRaises(ActionValidationError):
            validate_action_payload(
                actions=None,
                schedule=[{"at_sec": now - 1, "action": "say", "args": {"text": "past"}}],
                max_window_sec=60,
                allowed_actions=allowed,
                now_sec=now,
            )

        # 绝对时间超出窗口上限
        with self.assertRaises(ActionValidationError):
            validate_action_payload(
                actions=None,
                schedule=[{"at_sec": now + 120, "action": "say", "args": {"text": "far"}}],
                max_window_sec=60,
                allowed_actions=allowed,
                now_sec=now,
            )

        # 已移除的 start_time / end_time / timeout_ticks（含 0）一律拒绝
        for bad_item in (
            {"action": "move", "args": {}, "start_time": 0},
            {"action": "move", "args": {}, "end_time": 100},
            {"action": "move", "args": {"timeout_ticks": 0}},
        ):
            with self.assertRaises(ActionValidationError):
                validate_action_payload(
                    actions=[bad_item],
                    schedule=None,
                    max_window_sec=60,
                    allowed_actions=allowed,
                    now_sec=now,
                )

    async def test_dispatch_non_blocking_tasks_queue_and_schedule(self) -> None:
        # 先缓存模组上报的能力集
        snap = self.registry.get_snapshot("bot_001")
        snap.apply_state_report(
            "capabilities",
            {
                "player_id": "angel_avatar_001",
                "capabilities": [
                    {"name": "move", "description": "移动", "channel": "LOCOMOTION", "parameters": {}},
                    {"name": "say", "description": "发言", "channel": "SPEECH", "parameters": {}},
                    {"name": "emote", "description": "表情", "channel": "ANIMATION", "parameters": {}},
                ],
            },
            seq=1,
        )

        sent_envelopes: list[dict] = []

        async def _send_text(raw: str) -> None:
            sent_envelopes.append(json.loads(raw))

        async def _close(_code: int, _reason: str) -> None:
            return None

        await self.registry.register_connection(
            LiveConnection(astrbot_id="bot_001", send_text=_send_text, close_ws=_close)
        )

        # 未启用的能力会被拦截
        with self.assertRaises(ActionValidationError):
            await self.dispatcher.dispatch(
                astrbot_id="bot_001",
                actions=[{"action": "attack", "args": {}}],
                schedule=None,
                max_window_sec=60,
            )

        # 立即动作整批投递为单帧 {"tasks": [...]}（不阻塞等 ACK），定时任务到点后再发一帧
        res = await self.dispatcher.dispatch(
            astrbot_id="bot_001",
            actions=[
                {"action": "move", "args": {"x": 10, "y": 64, "z": -5, "mode": "walk"}},
                {"action": "say", "args": {"text": "我到了！"}},
            ],
            schedule=[{"delay_sec": 0.05, "action": "emote", "args": {"anim": "wave"}}],
            max_window_sec=60,
            now_sec=time.time(),
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["dispatched_only"])
        self.assertEqual(res["request_id"], sent_envelopes[0]["id"])
        self.assertEqual(res["immediate_actions"], ["move", "say"])
        self.assertEqual(len(sent_envelopes), 1)
        first_tasks = sent_envelopes[0]["payload"]["tasks"]
        self.assertEqual(len(first_tasks), 2)
        self.assertEqual(first_tasks[0], {"action": "move", "args": {"x": 10, "y": 64, "z": -5, "mode": "walk"}})
        self.assertEqual(first_tasks[1], {"action": "say", "args": {"text": "我到了！"}})

        await asyncio.sleep(0.12)
        self.assertEqual(len(sent_envelopes), 2)
        self.assertEqual(
            sent_envelopes[1]["payload"]["tasks"],
            [{"action": "emote", "args": {"anim": "wave"}}],
        )

    async def test_query_state_roundtrip_and_validation(self) -> None:
        async def _send_text(raw: str) -> None:
            env = json.loads(raw)
            if env["type"] == "query":
                req_id = env["payload"]["request_id"]
                target = env["payload"]["target"]
                asyncio.get_running_loop().call_soon(
                    self.dispatcher.handle_query_result,
                    "bot_001",
                    {
                        "request_id": req_id,
                        "target": target,
                        "ok": True,
                        "data": {"entities": [{"name": "Zombie", "type": "minecraft:zombie", "dist": 4.2}]},
                    },
                )

        async def _close(_code: int, _reason: str) -> None:
            return None

        await self.registry.register_connection(
            LiveConnection(astrbot_id="bot_001", send_text=_send_text, close_ws=_close)
        )

        res = await self.dispatcher.query_state(
            astrbot_id="bot_001",
            target="entities",
            params={"radius": 12.0},
            timeout_sec=2.0,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["entities"][0]["name"], "Zombie")
        self.assertIn("Zombie(4.2m)", self.registry.get_snapshot("bot_001").format_compact_summary())

        # 超出半径应报错
        with self.assertRaises(ActionValidationError):
            await self.dispatcher.query_state(
                astrbot_id="bot_001",
                target="entities",
                params={"radius": 50.0},
            )

        # 旧名称 surroundings 不再支持
        with self.assertRaises(ActionValidationError):
            await self.dispatcher.query_state(
                astrbot_id="bot_001",
                target="surroundings",
                params={"radius": 8.0},
            )

    def test_flattened_and_nested_args_equivalence(self) -> None:
        flat_tasks, flat_jobs = validate_action_payload(
            actions=[
                {"action": "look_dir", "yaw": 90, "pitch": 0, "relative": True},
                {"action": "say", "text": "你好！"},
            ],
            schedule=[{"delay_sec": 2.0, "action": "say", "text": "稍后再见"}],
            max_window_sec=60.0,
            allowed_actions={"look_dir", "say"},
        )
        nested_tasks, nested_jobs = validate_action_payload(
            actions=[
                {"action": "look_dir", "args": {"yaw": 90, "pitch": 0, "relative": True}},
                {"action": "say", "args": {"text": "你好！"}},
            ],
            schedule=[{"delay_sec": 2.0, "action": "say", "args": {"text": "稍后再见"}}],
            max_window_sec=60.0,
            allowed_actions={"look_dir", "say"},
        )
        self.assertEqual(
            [t.to_task_dict() for t in flat_tasks],
            [t.to_task_dict() for t in nested_tasks],
        )
        self.assertEqual(
            [t.to_task_dict() for t in flat_jobs[0].tasks],
            [t.to_task_dict() for t in nested_jobs[0].tasks],
        )
        self.assertNotIn("delay_sec", flat_jobs[0].tasks[0].args)


if __name__ == "__main__":
    unittest.main()
