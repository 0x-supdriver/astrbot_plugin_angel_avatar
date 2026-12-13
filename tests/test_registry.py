"""InstanceRegistry 配置面板唯一事实源同步与世界快照测试。"""

import json
import unittest

from bridge.instance_registry import (
    InstanceRegistry,
    LiveConnection,
    generate_default_astrbot_id,
    validate_mc_id,
)


class InstanceRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_discover_and_preserve_user_edited_id(self) -> None:
        reg = InstanceRegistry()
        cfg: dict = {"auto_discover_bots": True, "bots": []}
        discovered = [
            {"astrbot_ref": "persona:default", "persona_id": "default", "display_name": "default"},
            {"astrbot_ref": "persona:fox", "persona_id": "fox", "display_name": "fox"},
        ]

        changed, removed = reg.sync_from_config(cfg, discovered_bots=discovered)
        self.assertTrue(changed)
        self.assertEqual(removed, [])
        self.assertEqual(len(cfg["bots"]), 2)
        for item in cfg["bots"]:
            self.assertEqual(item["__template_key"], "bot")
            self.assertTrue(item["astrbot_id"].startswith("bot_"))
            ok, err = validate_mc_id(item["astrbot_id"])
            self.assertTrue(ok, err)
            self.assertLessEqual(len(item["astrbot_id"]), 16)

        # 用户在配置面板自行修改 astrbot_id，插件重启/保存配置后应保留用户修改作为唯一事实源
        cfg["bots"][0]["astrbot_id"] = "custom_bot_001"
        changed2, _ = reg.sync_from_config(cfg, discovered_bots=discovered)
        self.assertTrue(changed2)  # summary JSON 更新
        self.assertIsNotNone(reg.get_bot("custom_bot_001"))

        summary = json.loads(cfg["available_astrbot_bots"])
        ids = {row["astrbot_id"] for row in summary["configured_bots"]}
        self.assertIn("custom_bot_001", ids)

    async def test_removed_or_disabled_bot_closes_connection(self) -> None:
        reg = InstanceRegistry()
        cfg = {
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
        reg.sync_from_config(cfg, discovered_bots=[])

        async def _noop_send(_: str) -> None:
            return None

        async def _noop_close(_code: int, _reason: str) -> None:
            return None

        await reg.register_connection(
            LiveConnection(astrbot_id="bot_001", send_text=_noop_send, close_ws=_noop_close)
        )
        self.assertIn("bot_001", reg.list_online_ids())

        cfg["bots"][0]["enabled"] = False
        _, removed = reg.sync_from_config(cfg, discovered_bots=[])
        self.assertEqual(removed, ["bot_001"])

    async def test_snapshot_seq_dedup_and_summary(self) -> None:
        reg = InstanceRegistry()
        snap = reg.get_snapshot("bot_001")
        self.assertTrue(snap.apply_state_report("pose", {"x": 10.2, "y": 64.0, "z": -5.5, "dim": "overworld"}, seq=2))
        self.assertFalse(snap.apply_state_report("pose", {"x": 0, "y": 0, "z": 0}, seq=1))

        # 能力集与运行态上报
        self.assertTrue(
            snap.apply_state_report(
                "capabilities",
                {
                    "player_id": "angel_avatar_001",
                    "capabilities": [
                        {
                            "name": "move",
                            "description": "移动到目标坐标",
                            "channel": "LOCOMOTION",
                            "parameters": {"type": "object", "properties": {"x": {"type": "number"}}},
                        }
                    ],
                },
                seq=1,
            )
        )
        self.assertEqual(snap.capability_names, {"move"})
        self.assertIn("LOCOMOTION", snap.format_capabilities_prompt())

        self.assertTrue(
            snap.apply_state_report(
                "runtime",
                {
                    "player_id": "angel_avatar_001",
                    "tick": 1200,
                    "running": [{"task_id": "t1", "action": "move"}],
                    "queued": [{"task_id": "t2", "action": "say"}],
                    "cooldowns": {"ping": 15},
                },
                seq=2,
            )
        )
        snap.record_task_finished(
            {
                "task_id": "done-1",
                "action": "query_blocks",
                "status": "completed",
                "tick": 1190,
                "message": "扫描完成",
                "result": {"counts": {"oak_log": 4}},
            }
        )
        snap.record_task_finished(
            {"task_id": "done-2", "action": "emote", "status": "failed", "tick": 1195, "reason": "Fox 播放失败"}
        )
        summary = snap.format_compact_summary()
        self.assertIn("10.2, 64.0, -5.5", summary)
        self.assertIn("tick=1200", summary)
        self.assertIn("执行中=[move]", summary)
        self.assertIn("emote:failed@1195(Fox 播放失败)", summary)
        self.assertIn("oak_log", summary)
        self.assertIn("ping:15t", summary)

        # 超过 60s TTL 的旧完成态任务不再注入
        expired_summary = snap.format_compact_summary(done_ttl_sec=60.0, now_ts=snap.updated_at + 120.0)
        self.assertNotIn("emote:failed@1195", expired_summary)

        # vitals(hp/max_hp)、hands(air 判空)、hotbar、surroundings(含坐标与空列表不脏)
        snap.apply_state_report("vitals", {"hp": 18.5, "max_hp": 20.0, "food": 19, "armor": 6}, seq=3)
        snap.apply_state_report(
            "hands",
            {
                "main_hand": {"item": "minecraft:diamond_sword", "count": 1},
                "off_hand": {"item": "minecraft:air", "count": 0},
            },
            seq=4,
        )
        snap.apply_state_report(
            "hotbar",
            {"selected_slot": 0, "slots": [{"slot": 0, "item": "minecraft:diamond_sword", "count": 1}]},
            seq=5,
        )
        snap.apply_state_report(
            "entities",
            {
                "radius": 16.0,
                "entities": [
                    {
                        "uuid": "u1",
                        "channel": "PLAYER",
                        "name": "Steve",
                        "type": "player",
                        "dist": 3.5,
                        "x": 12.0,
                        "y": 64.0,
                        "z": -4.0,
                        "sneaking": True,
                    }
                ],
            },
            seq=6,
        )
        snap.apply_state_report(
            "inventory",
            {
                "items": [
                    {"slot": 0, "id": "minecraft:diamond_sword", "count": 1},
                    {"slot": 9, "id": "minecraft:cooked_beef", "count": 16},
                ]
            },
            seq=7,
        )
        full_summary = snap.format_compact_summary()
        self.assertIn("18.5/20.0 HP", full_summary)
        self.assertIn("主手=diamond_swordx1, 副手=空", full_summary)
        self.assertIn("快捷栏(当前槽0): [0]diamond_swordx1", full_summary)
        self.assertIn("背包(非快捷栏): [9]cooked_beefx16", full_summary)
        self.assertNotIn("[0]diamond_swordx1, [9]", full_summary)
        self.assertIn("Steve(id:u1, PLAYER, 3.5m, @(12.0,64.0,-4.0), 潜行)", full_summary)

        # 新快照缺失可选字段（sneaking）时整体替换，不能沿用旧值
        snap.apply_state_report(
            "entities",
            {"radius": 16.0, "entities": [{"uuid": "u1", "channel": "PLAYER", "name": "Steve", "type": "player", "dist": 3.5}]},
            seq=7,
        )
        self.assertNotIn("潜行", snap.format_compact_summary())

        # 背包全量输出非空槽位（>10 格不截断）+ 护甲装备 + 跳过 air/count=0
        full_inv_items = [
            {"slot": 0, "id": "minecraft:diamond_sword", "count": 1},
            {"slot": 9, "id": "minecraft:air", "count": 0},
        ] + [
            {"slot": slot, "id": f"minecraft:item_{slot}", "count": slot - 8}
            for slot in range(10, 36)
        ]
        snap.apply_state_report(
            "inventory",
            {
                "armor": {
                    "head": "minecraft:diamond_helmet",
                    "chest": "minecraft:iron_chestplate",
                    "legs": "minecraft:air",
                },
                "items": full_inv_items,
            },
            seq=8,
        )
        inv_summary = snap.format_compact_summary()
        self.assertIn("护甲装备: head=diamond_helmet, chest=iron_chestplate", inv_summary)
        self.assertNotIn("legs=", inv_summary)
        self.assertNotIn("[9]air", inv_summary)
        self.assertIn("[10]item_10x2", inv_summary)
        self.assertIn("[35]item_35x27", inv_summary)

        # entities 1.2.0-beta 扩展通道字段与 max_entities 上限提示
        snap.apply_state_report(
            "entities",
            {
                "radius": 16.0,
                "entities": [
                    {
                        "uuid": "11111111-aaaa",
                        "channel": "PLAYER",
                        "name": "Alex",
                        "dist": 4.0,
                        "tangential_speed": 0.12,
                        "vertical_speed": -0.08,
                        "equipment": {"head": "minecraft:netherite_helmet", "feet": "minecraft:diamond_boots"},
                    },
                    {
                        "uuid": "22222222-bbbb",
                        "channel": "HOSTILE",
                        "name": "Slime",
                        "dist": 5.5,
                        "baby": True,
                        "tamed": False,
                        "target_uuid": "11111111-aaaa",
                        "size": 3,
                    },
                    {
                        "uuid": "33333333-cccc",
                        "channel": "AREA_EFFECT_CLOUD",
                        "name": "Cloud",
                        "dist": 2.0,
                        "radius": 3.0,
                        "effects": ["minecraft:poison"],
                        "remaining_ticks": 80,
                    },
                    {
                        "uuid": "44444444-dddd",
                        "channel": "VEHICLE",
                        "name": "Boat",
                        "dist": 6.0,
                        "empty": False,
                        "passengers": ["11111111-aaaa"],
                    },
                    {
                        "uuid": "55555555-eeee",
                        "channel": "ENDER_DRAGON",
                        "name": "Dragon",
                        "dist": 14.0,
                        "dragon_phase": 2,
                    },
                ],
            },
            seq=8,
        )
        ent_summary = snap.format_compact_summary(max_entities=16)
        self.assertIn("切向:+0.12", ent_summary)
        self.assertIn("垂直:-0.08", ent_summary)
        self.assertIn("装备:head=netherite_helmet/feet=diamond_boots", ent_summary)
        self.assertIn("幼年", ent_summary)
        self.assertIn("目标:11111111", ent_summary)
        self.assertIn("体型:3", ent_summary)
        self.assertIn("半径:3.0", ent_summary)
        self.assertIn("效果:poison", ent_summary)
        self.assertIn("剩余:80t", ent_summary)
        self.assertIn("乘客:[11111111]", ent_summary)
        self.assertIn("阶段:2", ent_summary)

        limited_summary = snap.format_compact_summary(max_entities=2)
        self.assertIn("…(共5个)", limited_summary)
        self.assertNotIn("Dragon", limited_summary)

        # 空列表清空缓存，且缺失 armor 时清除旧 inventory_meta
        snap.apply_state_report("entities", {"radius": 16.0, "entities": []}, seq=9)
        snap.apply_state_report("inventory", {"items": []}, seq=10)
        self.assertEqual(snap.nearby_entities, [])
        self.assertEqual(snap.inventory, [])
        self.assertNotIn("护甲装备", snap.format_compact_summary())

        # 重连换代后清空旧世界状态并重置 seq 水位，但保留跨重连 task_ack 去重表
        snap.apply_state_report("sight", {"summary": "旧视野"}, seq=1)
        snap.record_task_finished({"task_id": "keep-ack-1", "action": "move", "status": "completed"})

        async def _noop_send(_: str) -> None:
            return None

        async def _noop_close(_code: int, _reason: str) -> None:
            return None

        await reg.register_connection(
            LiveConnection(astrbot_id="bot_001", send_text=_noop_send, close_ws=_noop_close)
        )
        self.assertEqual(snap.sight_summary, "")
        self.assertEqual(snap.pose, {})
        self.assertIn("keep-ack-1", snap.task_ack_counts)
        self.assertTrue(snap.apply_state_report("pose", {"x": 1.0, "y": 64.0, "z": 1.0, "dim": "overworld"}, seq=1))

    async def test_high_priority_and_damage_storm_guard(self) -> None:
        reg = InstanceRegistry()
        # 普通事件受 min_interval_sec 节流
        self.assertTrue(reg.should_trigger_pipeline("bot_001", event_name="join", min_interval_sec=10.0))
        self.assertFalse(reg.should_trigger_pipeline("bot_001", event_name="leave", min_interval_sec=10.0))
        # chat / death 免冷却
        self.assertTrue(reg.should_trigger_pipeline("bot_001", event_name="chat", min_interval_sec=10.0))
        self.assertTrue(reg.should_trigger_pipeline("bot_001", event_name="death", min_interval_sec=10.0))
        # damage 独立防风暴冷却：首次放行，短时间内连续受击被节流
        self.assertTrue(reg.should_trigger_pipeline("bot_001", event_name="damage", damage_cooldown_sec=2.5))
        self.assertFalse(reg.should_trigger_pipeline("bot_001", event_name="damage", damage_cooldown_sec=2.5))

    def test_mc_id_validation_and_generation(self) -> None:
        # 合法 MC 玩家 ID（3~16 位 ASCII 字母/数字/下划线）
        for valid in ("abc", "Bot_01", "Angel_Avatar_16", "a" * 16):
            ok, err = validate_mc_id(valid)
            self.assertTrue(ok, f"{valid} should be valid: {err}")

        # 非法 ID：中文、超长(>16)、过短(<3)、连字符、空格
        for invalid in ("", "ab", "a" * 17, "小天使", "bot_中文", "bot-01", "bot 01", "bot@1"):
            ok, _ = validate_mc_id(invalid)
            self.assertFalse(ok, f"{invalid!r} should be invalid")

        # 随机生成器在各种种子（含中文、超长英文、空串、符号）下均须生成合法 <=16 位 MC ID
        for seed in ("", "default", "林小汐", "mc_avatar_very_long_persona_name", "测试-123!@#"):
            gid = generate_default_astrbot_id(seed)
            ok, err = validate_mc_id(gid)
            self.assertTrue(ok, f"generated {gid!r} from {seed!r} invalid: {err}")
            self.assertLessEqual(len(gid), 16)
            self.assertTrue(gid.isascii())


if __name__ == "__main__":
    unittest.main()
