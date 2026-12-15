"""测试公屏聊天接入天使之心与非聊天游戏事件强制隔离逻辑。"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.isdir("/AstrBot") and "/AstrBot" not in sys.path:
    sys.path.insert(0, "/AstrBot")

from bridge.instance_registry import BotEntry, WorldSnapshot  # noqa: E402
from bridge.protocol import DIR_C2S, MSG_EVENT, make_envelope  # noqa: E402
from core.context_builder import ParsedGameInput  # noqa: E402


class AngelHeartChatRoutingTests(unittest.TestCase):
    def test_bot_umo_uses_group_message(self) -> None:
        bot = BotEntry(astrbot_id="ava1", display_name="一号机")
        self.assertEqual(bot.umo, "angelavatar:GroupMessage:ava1")

    def test_chat_routed_to_angelheart_without_at_does_not_force_wake(self) -> None:
        from astrbot.api.platform import MessageType
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_b", display_name="二号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "chat", "data": {"sender": "supdriver", "sender_uuid": "u1", "text": "一号机你去挖点铁"}},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC聊天] supdriver: 一号机你去挖点铁",
            sender_id="u1",
            sender_name="supdriver",
            event_name="chat",
            is_chat=True,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
        )
        self.assertEqual(ev.message_obj.type, MessageType.GROUP_MESSAGE)
        self.assertEqual(ev.message_str, "一号机你去挖点铁")
        self.assertFalse(ev.is_wake)
        self.assertFalse(ev.is_at_or_wake_command)
        self.assertFalse(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertFalse(ev.get_extra("angelavatar_bypass_angelheart", True))
        self.assertTrue(ev.get_extra("angelavatar_routed_to_angelheart", False))

    def test_chat_explicit_mention_sets_at_and_wake(self) -> None:
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_a", display_name="一号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "chat", "data": {"sender": "supdriver", "sender_uuid": "u1", "text": "@一号机 过来帮忙"}},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC聊天] supdriver: @一号机 过来帮忙",
            sender_id="u1",
            sender_name="supdriver",
            event_name="chat",
            is_chat=True,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
        )
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertFalse(ev.get_extra("angelavatar_bypass_angelheart", True))

    def test_chat_plain_name_and_mod_aliases_auto_wake_without_at(self) -> None:
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot_a = BotEntry(astrbot_id="lab_001", display_name="lba001")
        bot_b = BotEntry(astrbot_id="lab_002", display_name="lab002", mod_player_id="angel_avatar_002")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "chat", "data": {"sender": "Dev", "sender_uuid": "u1", "text": "验收A在线吗"}},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC聊天] Dev: 验收A在线吗",
            sender_id="u1",
            sender_name="Dev",
            event_name="chat",
            is_chat=True,
            should_trigger=True,
        )
        ev_a = create_synthetic_event(
            bot=bot_a,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
            mention_aliases=["angel_avatar_001", "验收A"],
        )
        ev_b = create_synthetic_event(
            bot=bot_b,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
            mention_aliases=["angel_avatar_002", "验收B"],
        )
        self.assertTrue(ev_a.is_wake)
        self.assertTrue(any(isinstance(c, At) for c in ev_a.message_obj.message))
        self.assertFalse(ev_b.is_wake)
        self.assertFalse(any(isinstance(c, At) for c in ev_b.message_obj.message))

    def test_non_chat_game_event_always_bypasses_angelheart(self) -> None:
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_a", display_name="一号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "damage", "amount": 4.0, "source": "zombie"},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC事件:受击] 受到 zombie 伤害 4.0",
            sender_id="mc_event:damage",
            sender_name="Minecraft世界",
            event_name="damage",
            is_chat=False,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=True,
        )
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertTrue(ev.get_extra("angelavatar_bypass_angelheart", False))
        self.assertFalse(ev.get_extra("angelavatar_routed_to_angelheart", True))
        self.assertIs(ev.get_extra("angelheart_prompt_rewritten"), False)

    def test_private_chat_always_bypasses_angelheart(self) -> None:
        from astrbot.core.message.components import At
        from core.context_builder import parse_incoming_envelope
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_b", display_name="二号机")
        snap = WorldSnapshot()
        for ch in ("private", "whisper", "tell", "dm"):
            env = make_envelope(
                MSG_EVENT,
                {
                    "event": "chat",
                    "data": {
                        "sender_name": "验收B",
                        "sender_id": "angel_avatar_002",
                        "text": "悄悄告诉你",
                        "channel": ch,
                    },
                },
                direction=DIR_C2S,
            )
            parsed = parse_incoming_envelope(bot, env, snap)
            self.assertTrue(parsed.is_chat)
            self.assertTrue(parsed.is_private_chat)
            self.assertIn("sender_id=angel_avatar_002", parsed.prompt_text)
            ev = create_synthetic_event(
                bot=bot,
                parsed=parsed,
                envelope=env,
                snapshot=snap,
                bypass_angelheart=False,
                route_chat_to_angelheart=True,
            )
            self.assertTrue(ev.is_wake)
            self.assertTrue(ev.is_at_or_wake_command)
            self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
            self.assertTrue(ev.get_extra("angelavatar_bypass_angelheart", False))
            self.assertFalse(ev.get_extra("angelavatar_routed_to_angelheart", True))
            self.assertIs(ev.get_extra("angelheart_prompt_rewritten"), False)

    def test_chat_fallback_when_angelheart_unavailable(self) -> None:
        from astrbot.core.message.components import At
        from core.event_factory import create_synthetic_event

        bot = BotEntry(astrbot_id="ava_a", display_name="一号机")
        snap = WorldSnapshot()
        env = make_envelope(
            MSG_EVENT,
            {"event": "chat", "sender": "supdriver", "sender_uuid": "u1", "text": "你好"},
            direction=DIR_C2S,
        )
        parsed = ParsedGameInput(
            prompt_text="[MC聊天] supdriver: 你好",
            sender_id="u1",
            sender_name="supdriver",
            event_name="chat",
            is_chat=True,
            should_trigger=True,
        )
        ev = create_synthetic_event(
            bot=bot,
            parsed=parsed,
            envelope=env,
            snapshot=snap,
            bypass_angelheart=False,
            route_chat_to_angelheart=False,
        )
        self.assertTrue(ev.is_wake)
        self.assertTrue(ev.is_at_or_wake_command)
        self.assertTrue(any(isinstance(c, At) for c in ev.message_obj.message))
        self.assertTrue(ev.get_extra("angelavatar_bypass_angelheart", False))

    def test_snapshot_display_name_and_angelheart_alias_sync_lifecycle(self) -> None:
        from core.angelheart_sync import sync_angel_heart_profile_aliases
        from core.context_builder import format_temp_world_context

        class _FakeProfileStore:
            def __init__(self) -> None:
                self.templates: dict[str, dict] = {}
                self.bindings: dict[str, str] = {}
                self._seq = 0

            def list_templates(self):
                return list(self.templates.values())

            def get_template(self, tid: str):
                return self.templates.get(tid)

            def create_template(self, name: str, description: str = "", config=None):
                self._seq += 1
                tid = f"tpl_{self._seq}"
                tpl = {"id": tid, "name": name, "description": description, "config": dict(config or {})}
                self.templates[tid] = tpl
                return tpl

            def update_template(self, tid: str, patch: dict):
                tpl = self.templates[tid]
                tpl.update(patch)
                return tpl

            def set_binding(self, chat_id: str, tid: str) -> bool:
                self.bindings[chat_id] = tid
                return True

            def get_binding(self, chat_id: str) -> str:
                return self.bindings.get(chat_id, "")

        class _FakeCfgMgr:
            def __init__(self) -> None:
                self.changed_count = 0

            def mark_changed(self) -> None:
                self.changed_count += 1

        class _FakeAH:
            def __init__(self) -> None:
                self.profile_store = _FakeProfileStore()
                self.config_manager = _FakeCfgMgr()

        bot = BotEntry(astrbot_id="lab_001", display_name="lba001")
        snap = WorldSnapshot()
        snap.apply_state_report(
            "capabilities",
            {"player_id": "angel_avatar_001", "display_name": "验收A", "capabilities": []},
            seq=1,
        )
        self.assertEqual(snap.mc_player_id, "angel_avatar_001")
        self.assertEqual(snap.mc_display_name, "验收A")
        ctx_text = format_temp_world_context(snap, bot)
        self.assertIn("名称=验收A (真实游戏id: angel_avatar_001)", ctx_text)

        ah = _FakeAH()
        # 1. 上线同步 -> 创建托管模板并绑定 UMO
        changed = sync_angel_heart_profile_aliases(
            ah, bot, mc_display_name=snap.mc_display_name, mc_player_id=snap.mc_player_id, online=True
        )
        self.assertTrue(changed)
        tid = ah.profile_store.get_binding(bot.umo)
        self.assertTrue(tid)
        self.assertEqual(
            ah.profile_store.get_template(tid)["config"]["wake_interaction"]["alias"],
            "验收A|angel_avatar_001|lba001|lab_001",
        )
        self.assertEqual(ah.config_manager.changed_count, 1)

        # 2. 模组 runtime 改名 -> 原地更新托管模板唤醒词
        snap.apply_state_report(
            "runtime",
            {"player_id": "angel_avatar_001", "display_name": "验收一号", "tick": 100},
            seq=2,
        )
        changed2 = sync_angel_heart_profile_aliases(
            ah, bot, mc_display_name=snap.mc_display_name, mc_player_id=snap.mc_player_id, online=True
        )
        self.assertTrue(changed2)
        self.assertEqual(
            ah.profile_store.get_template(tid)["config"]["wake_interaction"]["alias"],
            "验收一号|angel_avatar_001|lba001|lab_001",
        )

        # 3. 下线 -> 清除旧连接运行时名称，恢复静态配置别名
        changed3 = sync_angel_heart_profile_aliases(ah, bot, online=False)
        self.assertTrue(changed3)
        self.assertEqual(
            ah.profile_store.get_template(tid)["config"]["wake_interaction"]["alias"],
            "lba001|lab_001",
        )

        # 4. 若用户手动绑定了自定义模板 -> 不强行覆盖
        user_tpl = ah.profile_store.create_template(
            name="自定义", description="用户手建", config={"wake_interaction": {"alias": "自定义词"}}
        )
        ah.profile_store.set_binding(bot.umo, user_tpl["id"])
        changed4 = sync_angel_heart_profile_aliases(
            ah, bot, mc_display_name="验收A", mc_player_id="angel_avatar_001", online=True
        )
        self.assertFalse(changed4)
        self.assertEqual(
            ah.profile_store.get_template(user_tpl["id"])["config"]["wake_interaction"]["alias"],
            "自定义词",
        )


if __name__ == "__main__":
    unittest.main()
