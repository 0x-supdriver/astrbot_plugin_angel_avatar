"""上行游戏事件解析与天使之魂旁路上下文生成测试。"""

import json
import unittest

from bridge.instance_registry import BotEntry, WorldSnapshot
from bridge.protocol import DIR_C2S, MSG_EVENT, MSG_STATE_REPORT, make_envelope
from core.context_builder import (
    build_angelheart_context_json,
    format_avatar_system_instruction,
    format_temp_world_context,
    parse_incoming_envelope,
)


class ContextBuilderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.bot = BotEntry(
            astrbot_id="bot_001",
            display_name="天使一号机",
            persona_id="fox",
        )
        self.snapshot = WorldSnapshot()

    def test_chat_and_self_echo_suppression(self) -> None:
        env = make_envelope(
            MSG_EVENT,
            {
                "event": "chat",
                "data": {"sender_name": "Steve", "sender_id": "steve-uuid", "text": "跟我过来"},
            },
            direction=DIR_C2S,
        )
        parsed = parse_incoming_envelope(self.bot, env, self.snapshot, bot_player_id="angel_avatar_001")
        self.assertTrue(parsed.should_trigger)
        self.assertTrue(parsed.is_chat)
        self.assertIn("Steve: 跟我过来", parsed.prompt_text)

        # 自身消息不回环
        self_env = make_envelope(
            MSG_EVENT,
            {
                "event": "chat",
                "data": {"sender_name": "天使一号机", "sender_id": "angel_avatar_001", "text": "好的"},
            },
            direction=DIR_C2S,
        )
        parsed_self = parse_incoming_envelope(
            self.bot, self_env, self.snapshot, bot_player_id="angel_avatar_001"
        )
        self.assertFalse(parsed_self.should_trigger)

    def test_periodic_state_does_not_trigger_llm(self) -> None:
        env = make_envelope(
            MSG_STATE_REPORT,
            {
                "kind": "pose",
                "seq": 10,
                "reason": "periodic",
                "data": {"x": 12.0, "y": 64.0, "z": 5.0, "dim": "minecraft:overworld"},
            },
            direction=DIR_C2S,
        )
        parsed = parse_incoming_envelope(self.bot, env, self.snapshot)
        self.assertFalse(parsed.should_trigger)
        self.assertEqual(self.snapshot.pose["x"], 12.0)

    def test_angelheart_context_schema_for_angel_memory(self) -> None:
        env = make_envelope(
            MSG_EVENT,
            {
                "event": "damage",
                "data": {"source": "skeleton", "amount": 4.0, "health_after": 16.0},
            },
            direction=DIR_C2S,
        )
        parsed = parse_incoming_envelope(self.bot, env, self.snapshot)
        self.assertTrue(parsed.should_trigger)

        ctx_raw = build_angelheart_context_json(self.bot, parsed, self.snapshot, ts_sec=1750000000.0)
        ctx = json.loads(ctx_raw)
        self.assertIn("chat_records", ctx)
        self.assertIn("secretary_decision", ctx)
        self.assertTrue(ctx["secretary_decision"]["should_reply"])
        self.assertEqual(ctx["secretary_decision"]["topic"], "Minecraft:damage")
        self.assertIn("skeleton", format_temp_world_context(self.snapshot, self.bot))

    def test_sight_player_event_formatting(self) -> None:
        env = make_envelope(
            MSG_EVENT,
            {"event": "sight_player", "data": {"players": ["Alice", "Bob"]}},
            direction=DIR_C2S,
        )
        # 默认不触发 LLM（防玩家频繁进出视野烧 token 及污染记忆），仅静默更新事件缓存
        parsed_default = parse_incoming_envelope(self.bot, env, self.snapshot)
        self.assertFalse(parsed_default.should_trigger)
        self.assertEqual(len(self.snapshot.recent_events), 1)

        parsed_opt_in = parse_incoming_envelope(
            self.bot, env, self.snapshot, trigger_on_sight_player=True
        )
        self.assertTrue(parsed_opt_in.should_trigger)
        self.assertFalse(parsed_opt_in.is_high_priority)
        self.assertIn("Alice, Bob", parsed_opt_in.prompt_text)

    def test_state_triggered_excludes_raw_telemetry_from_angelmemory_context(self) -> None:
        env = make_envelope(
            MSG_STATE_REPORT,
            {"kind": "pose", "seq": 11, "reason": "triggered", "data": {"x": 99.0, "y": 64.0, "z": 12.0}},
            direction=DIR_C2S,
        )
        parsed = parse_incoming_envelope(self.bot, env, self.snapshot)
        self.assertTrue(parsed.should_trigger)
        ctx = json.loads(build_angelheart_context_json(self.bot, parsed, self.snapshot))
        self.assertEqual(ctx["chat_records"], [])
        self.assertEqual(ctx["secretary_decision"]["facts"], [])

    def test_capabilities_in_system_prompt_not_temp_context(self) -> None:
        self.snapshot.apply_state_report(
            "capabilities",
            {
                "capabilities": [
                    {
                        "name": "move",
                        "description": "移动",
                        "channel": "LOCOMOTION",
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "x": {"type": "number"},
                                "mode": {"type": "string", "enum": ["walk", "sprint"]},
                            },
                            "required": ["x"],
                        },
                    }
                ]
            },
            seq=1,
        )
        temp_ctx = format_temp_world_context(self.snapshot, self.bot)
        self.assertNotIn("[当前假人已启用能力", temp_ctx)

        sys_prompt = format_avatar_system_instruction(
            self.bot,
            60,
            capabilities_text=self.snapshot.format_capabilities_prompt(),
        )
        self.assertIn("[当前假人已启用能力", sys_prompt)
        self.assertIn("move(x*:number, mode?:string[walk|sprint]) [LOCOMOTION]: 移动", sys_prompt)
        self.assertNotIn('"properties"', sys_prompt)

    def test_inline_damage_context_updates_snapshot_and_prompt(self) -> None:
        env = make_envelope(
            MSG_EVENT,
            {
                "event": "damage",
                "data": {
                    "source": "mob",
                    "attacker": "Zombie",
                    "amount": 3.0,
                    "health_after": 14.0,
                    "max_hp": 20.0,
                    "food": 18,
                    "armor": 6,
                    "nearby": [
                        {"name": "Zombie", "type": "minecraft:zombie", "dist": 2.1},
                        {"name": "Dev", "type": "minecraft:player", "dist": 4.5},
                    ],
                },
            },
            direction=DIR_C2S,
        )
        parsed = parse_incoming_envelope(self.bot, env, self.snapshot)
        self.assertTrue(parsed.should_trigger)
        self.assertIn("Zombie", parsed.prompt_text)
        self.assertIn("14.0/20.0", parsed.prompt_text)
        self.assertIn("饱食18/20", parsed.prompt_text)
        self.assertIn("护甲6", parsed.prompt_text)
        self.assertIn("Zombie(2.1m), Dev(4.5m)", parsed.prompt_text)
        self.assertEqual(self.snapshot.vitals.get("hp"), 14.0)
        self.assertEqual(self.snapshot.vitals.get("armor"), 6)
        self.assertEqual(len(self.snapshot.nearby_entities), 2)

    def test_stale_recent_events_filtered_out(self) -> None:
        self.snapshot.recent_events.clear()
        self.snapshot.recent_events.append(
            {"event": "damage", "data": {"attacker": "OldZombie", "amount": 2}, "ts": 1000.0}
        )
        self.snapshot.recent_events.append(
            {"event": "chat", "data": {"sender_name": "Dev", "text": "hello now"}, "ts": 1250.0}
        )
        text = format_temp_world_context(
            self.snapshot,
            self.bot,
            recent_event_ttl_sec=180.0,
            now_ts=1300.0,
        )
        self.assertNotIn("OldZombie", text)
        self.assertIn("hello now", text)

    def test_sight_player_and_surroundings_hands_and_emote_guidance(self) -> None:
        env = make_envelope(
            MSG_EVENT,
            {
                "event": "sight_player",
                "data": {
                    "players": ["Steve", "Alex"],
                    "player_hands": {
                        "Steve": {
                            "main_hand": "minecraft:diamond_sword",
                            "off_hand": "minecraft:shield",
                        }
                    },
                },
            },
            direction=DIR_C2S,
        )
        parsed = parse_incoming_envelope(
            self.bot, env, self.snapshot, trigger_on_sight_player=True
        )
        self.assertTrue(parsed.should_trigger)
        self.assertIn("Steve(主手:diamond_sword, 副手:shield)", parsed.prompt_text)
        self.assertIn("Alex", parsed.prompt_text)

        self.snapshot.apply_state_report(
            "surroundings",
            {
                "entities": [
                    {
                        "name": "Steve",
                        "type": "minecraft:player",
                        "dist": 3.5,
                        "main_hand": "minecraft:poppy",
                    }
                ]
            },
            seq=2,
        )
        summary = self.snapshot.format_compact_summary()
        self.assertIn("Steve(3.5m, 主手:poppy)", summary)

        sys_prompt = format_avatar_system_instruction(self.bot, 60)
        self.assertIn("emote", sys_prompt)
        self.assertIn("同时执行", sys_prompt)
        self.assertIn("循环轮询", sys_prompt)

    def test_exclude_latest_event_in_temp_world_context(self) -> None:
        self.snapshot.record_event("chat", {"sender": "Dev", "text": "旧消息"})
        self.snapshot.record_event("damage", {"amount": 2.0, "source": "Zombie", "hp": 18.0})

        with_latest = format_temp_world_context(
            self.snapshot, self.bot, recent_event_ttl_sec=180.0, exclude_latest_event=False
        )
        without_latest = format_temp_world_context(
            self.snapshot, self.bot, recent_event_ttl_sec=180.0, exclude_latest_event=True
        )
        self.assertIn("Zombie", with_latest)
        self.assertNotIn("Zombie", without_latest)
        self.assertIn("旧消息", without_latest)

    def test_task_finished_event_with_text_and_fallback(self) -> None:
        env_with_text = make_envelope(
            MSG_EVENT,
            {
                "event": "task_finished",
                "data": {
                    "action": "follow",
                    "task_id": "550e8400-e29b-41d4-a716-446655440000",
                    "status": "completed",
                    "tick": 12345,
                    "target": "Steve",
                    "duration_ticks": 600,
                    "finish_cause": "timeout",
                    "text": "跟随 Steve 的定时已到，已自动停止跟随，可自行决定是否继续跟随或切换其他行动。",
                },
            },
            direction=DIR_C2S,
        )
        parsed = parse_incoming_envelope(self.bot, env_with_text, self.snapshot)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed.should_trigger)
        self.assertEqual(parsed.event_name, "task_finished")
        self.assertEqual(
            parsed.prompt_text,
            "[MC事件:任务结束] 跟随 Steve 的定时已到，已自动停止跟随，可自行决定是否继续跟随或切换其他行动。",
        )

        env_fallback = make_envelope(
            MSG_EVENT,
            {
                "event": "task_finished",
                "data": {
                    "action": "follow",
                    "task_id": "550e8400-e29b-41d4-a716-446655440001",
                    "status": "timeout",
                    "tick": 12400,
                    "target": "Alex",
                    "reason": "external end_time reached",
                },
            },
            direction=DIR_C2S,
        )
        parsed_fb = parse_incoming_envelope(self.bot, env_fallback, self.snapshot)
        self.assertIsNotNone(parsed_fb)
        self.assertTrue(parsed_fb.should_trigger)
        self.assertIn("[MC事件:任务结束]", parsed_fb.prompt_text)
        self.assertIn("follow", parsed_fb.prompt_text)
        self.assertIn("Alex", parsed_fb.prompt_text)
        self.assertIn("timeout", parsed_fb.prompt_text)
        self.assertIn("external end_time reached", parsed_fb.prompt_text)


if __name__ == "__main__":
    unittest.main()
