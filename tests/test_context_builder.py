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
        # 先写入完整 entities 缓存，验证 damage.nearby 不会覆盖它
        self.snapshot.apply_state_report(
            "entities",
            {"radius": 16.0, "entities": [{"uuid": "u-keep", "channel": "PASSIVE", "name": "Sheep", "dist": 12.0}]},
            seq=1,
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
        self.assertEqual(len(self.snapshot.nearby_entities), 1)
        self.assertEqual(self.snapshot.nearby_entities[0]["uuid"], "u-keep")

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

    def test_entities_hands_and_emote_guidance(self) -> None:
        self.snapshot.apply_state_report(
            "entities",
            {
                "radius": 16.0,
                "entities": [
                    {
                        "uuid": "00000000-0000-0000-0000-000000000001",
                        "channel": "PLAYER",
                        "name": "Steve",
                        "type": "player",
                        "dist": 3.5,
                        "facing_deg": 0.0,
                        "radial_speed": -0.125,
                        "main_hand": "poppy",
                        "sneaking": True,
                    }
                ],
            },
            seq=2,
        )
        summary = self.snapshot.format_compact_summary()
        self.assertIn("Steve(id:00000000, PLAYER, 3.5m, 面朝:0°, 径向:-0.12, 主手:poppy, 潜行)", summary)

        sys_prompt = format_avatar_system_instruction(self.bot, 60)
        self.assertIn("emote", sys_prompt)
        self.assertIn("同时执行", sys_prompt)
        self.assertIn("循环轮询", sys_prompt)
        self.assertIn("facing_deg", sys_prompt)
        self.assertIn("radial_speed", sys_prompt)
        self.assertIn("FAKE_PLAYER", sys_prompt)
        self.assertIn("rejected", sys_prompt)
        self.assertIn("要么全中文，要么全英文", sys_prompt)
        self.assertNotIn("surroundings", sys_prompt)
        self.assertNotIn("可选 `start_time`", sys_prompt)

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
                    "action": "craft",
                    "task_id": "550e8400-e29b-41d4-a716-446655440001",
                    "request_id": "req-abc",
                    "task_index": 0,
                    "status": "failed",
                    "tick": 12400,
                    "reason": "材料不足",
                    "result": {"crafted_count": 0, "missing": {"oak_planks": 2}},
                    "notify": True,
                },
            },
            direction=DIR_C2S,
        )
        parsed_fb = parse_incoming_envelope(self.bot, env_fallback, self.snapshot)
        self.assertIsNotNone(parsed_fb)
        self.assertTrue(parsed_fb.should_trigger)
        self.assertIn("[MC事件:任务结束]", parsed_fb.prompt_text)
        self.assertIn("craft", parsed_fb.prompt_text)
        self.assertIn("req=req-abc#0", parsed_fb.prompt_text)
        self.assertIn("材料不足", parsed_fb.prompt_text)
        self.assertIn("oak_planks", parsed_fb.prompt_text)

        # rejected 默认静默（notify=false）
        env_rejected = make_envelope(
            MSG_EVENT,
            {
                "event": "task_finished",
                "data": {
                    "action": "move",
                    "task_id": "550e8400-e29b-41d4-a716-446655440002",
                    "status": "rejected",
                    "reason": "cooldown",
                    "notify": False,
                },
            },
            direction=DIR_C2S,
        )
        parsed_rej = parse_incoming_envelope(self.bot, env_rejected, self.snapshot)
        self.assertFalse(parsed_rej.should_trigger)

    def test_sight_inline_dedup_and_suspended_follow(self) -> None:
        # 1. state_report(kind="sight") 更新缓存并展示；空串清除缓存
        self.snapshot.apply_state_report("sight", {"summary": "正前方3格是橡木门，左侧有工作台"}, seq=1)
        self.assertIn("眼前视野: 正前方3格是橡木门，左侧有工作台", self.snapshot.format_compact_summary())

        # chat 带内联 data.sight 时，事件文本包含最新视野，且 include_sight=False 避免临时上下文重复注入
        chat_env = make_envelope(
            MSG_EVENT,
            {
                "event": "chat",
                "data": {
                    "sender_name": "Alex",
                    "sender_id": "u-alex",
                    "text": "你面前是什么？",
                    "sight": "正前方1格是钻石矿",
                },
            },
            direction=DIR_C2S,
        )
        parsed_chat = parse_incoming_envelope(self.bot, chat_env, self.snapshot)
        self.assertEqual(parsed_chat.inline_sight, "正前方1格是钻石矿")
        self.assertIn("眼前视野: 正前方1格是钻石矿", parsed_chat.prompt_text)

        temp_no_dup = format_temp_world_context(
            self.snapshot,
            self.bot,
            include_sight=not bool(parsed_chat.inline_sight),
        )
        self.assertNotIn("眼前视野:", temp_no_dup)

        # 不带内联 sight 时回退读取缓存
        temp_with_cache = format_temp_world_context(self.snapshot, self.bot, include_sight=True)
        self.assertIn("眼前视野: 正前方3格是橡木门，左侧有工作台", temp_with_cache)

        # 空串清除缓存
        self.snapshot.apply_state_report("sight", {"summary": ""}, seq=2)
        self.assertNotIn("眼前视野:", self.snapshot.format_compact_summary())

        # 2. runtime.running.suspended 展示
        self.snapshot.apply_state_report(
            "runtime",
            {
                "player_id": "bot_1",
                "tick": 200,
                "running": [
                    {"task_id": "t1", "action": "attack", "target_uuid": "zzzz1111"},
                    {"task_id": "t2", "action": "follow", "suspended": True, "target_uuid": "aaaa2222"},
                ],
                "queued": [],
            },
            seq=1,
        )
        rt_summary = self.snapshot.format_compact_summary()
        self.assertIn("follow(已暂停, target_uuid=aaaa2222)", rt_summary)
        # 恢复时省略 suspended
        self.snapshot.apply_state_report(
            "runtime",
            {
                "player_id": "bot_1",
                "tick": 210,
                "running": [{"task_id": "t2", "action": "follow", "target_uuid": "aaaa2222"}],
                "queued": [],
            },
            seq=2,
        )
        self.assertNotIn("已暂停", self.snapshot.format_compact_summary())

    def test_inventory_changed_nearby_death_kill_and_ore_spotted(self) -> None:
        # 预置背包缓存，确保 inventory_changed 不会修改缓存
        self.snapshot.apply_state_report(
            "inventory",
            {"items": [{"slot": 9, "id": "minecraft:apple", "count": 5}]},
            seq=1,
        )
        inv_env = make_envelope(
            MSG_EVENT,
            {
                "event": "inventory_changed",
                "data": {
                    "player": "Alex",
                    "player_id": "550e8400-e29b-41d4-a716-446655440000",
                    "added": [
                        {"item": "minecraft:diamond_sword", "count": 1, "enchantments": {"minecraft:sharpness": 5}},
                        {"item": "diamond", "count": 3},
                    ],
                    "removed": [{"item": "apple", "count": 2}],
                    "truncated": True,
                },
            },
            direction=DIR_C2S,
        )
        parsed_inv = parse_incoming_envelope(self.bot, inv_env, self.snapshot)
        self.assertTrue(parsed_inv.should_trigger)
        self.assertEqual(parsed_inv.sender_name, "Alex")
        self.assertEqual(parsed_inv.sender_id, "550e8400-e29b-41d4-a716-446655440000")
        self.assertIn("[MC事件:背包存取]", parsed_inv.prompt_text)
        self.assertIn("diamond_swordx1[sharpness:5]", parsed_inv.prompt_text)
        self.assertIn("拿走: applex2", parsed_inv.prompt_text)
        self.assertIn("部分条目已省略", parsed_inv.prompt_text)
        # 禁止将差量再次加减到状态缓存上
        self.assertEqual(self.snapshot.inventory, [{"slot": 9, "id": "minecraft:apple", "count": 5}])

        # nearby_player_death
        npd_env = make_envelope(
            MSG_EVENT,
            {
                "event": "nearby_player_death",
                "data": {
                    "victim_name": "Steve",
                    "victim_id": "u-steve",
                    "dim": "overworld",
                    "x": 100,
                    "y": 64,
                    "z": -20,
                    "message": "Steve fell from a high place",
                    "damage_source": "fall",
                },
            },
            direction=DIR_C2S,
        )
        parsed_npd = parse_incoming_envelope(self.bot, npd_env, self.snapshot)
        self.assertEqual(parsed_npd.sender_name, "Steve")
        self.assertIn("[MC事件:附近玩家死亡]", parsed_npd.prompt_text)
        self.assertIn("overworld(100,64,-20)", parsed_npd.prompt_text)
        self.assertIn("Steve fell from a high place", parsed_npd.prompt_text)

        # kill_player 带位置字段
        kp_env = make_envelope(
            MSG_EVENT,
            {
                "event": "kill_player",
                "data": {
                    "victim_name": "Bandit",
                    "dim": "the_nether",
                    "x": 12,
                    "y": 70,
                    "z": -8,
                    "message": "Bandit was slain by Bot",
                    "damage_source": "player",
                },
            },
            direction=DIR_C2S,
        )
        parsed_kp = parse_incoming_envelope(self.bot, kp_env, self.snapshot)
        self.assertIn("[MC事件:击杀玩家]", parsed_kp.prompt_text)
        self.assertIn("the_nether(12,70,-8)", parsed_kp.prompt_text)

        # ore_spotted 整条合并
        ore_env = make_envelope(
            MSG_EVENT,
            {
                "event": "ore_spotted",
                "data": {
                    "dim": "overworld",
                    "ores": [
                        {"block": "deepslate_diamond_ore", "dx": -2, "dy": 1, "dz": 3},
                        {"block": "create:zinc_ore", "dx": 4, "dy": 0, "dz": -1},
                    ],
                },
            },
            direction=DIR_C2S,
        )
        parsed_ore = parse_incoming_envelope(self.bot, ore_env, self.snapshot)
        self.assertIn("[MC事件:发现矿石]", parsed_ore.prompt_text)
        self.assertIn("deepslate_diamond_ore(偏移-2,+1,+3)", parsed_ore.prompt_text)
        self.assertIn("create:zinc_ore(偏移+4,+0,-1)", parsed_ore.prompt_text)

    def test_dimension_structure_and_environment_changed_events(self) -> None:
        dim_env = make_envelope(
            MSG_EVENT,
            {
                "event": "dimension_changed",
                "data": {"from": "overworld", "to": "the_nether"},
            },
            direction=DIR_C2S,
        )
        parsed_dim = parse_incoming_envelope(self.bot, dim_env, self.snapshot)
        self.assertTrue(parsed_dim.should_trigger)
        self.assertEqual(parsed_dim.prompt_text, "[MC事件:切换维度] 从 overworld 进入 the_nether")

        struct_env = make_envelope(
            MSG_EVENT,
            {
                "event": "structure_changed",
                "data": {
                    "dim": "overworld",
                    "entered": ["village_plains", "modid:sky_fortress"],
                    "exited": ["village_plains"],
                },
            },
            direction=DIR_C2S,
        )
        parsed_struct = parse_incoming_envelope(self.bot, struct_env, self.snapshot)
        self.assertTrue(parsed_struct.should_trigger)
        self.assertIn("[MC事件:结构变化]", parsed_struct.prompt_text)
        self.assertIn("进入: village_plains, modid:sky_fortress", parsed_struct.prompt_text)
        self.assertIn("离开: village_plains", parsed_struct.prompt_text)

        env_chg = make_envelope(
            MSG_EVENT,
            {
                "event": "environment_changed",
                "data": {"dim": "overworld", "from": "surface", "to": "cave"},
            },
            direction=DIR_C2S,
        )
        parsed_env = parse_incoming_envelope(self.bot, env_chg, self.snapshot)
        self.assertTrue(parsed_env.should_trigger)
        self.assertEqual(parsed_env.prompt_text, "[MC事件:环境变化] 在 overworld 从地表进入地下洞穴")


if __name__ == "__main__":
    unittest.main()
