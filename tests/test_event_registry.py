import unittest

from core.event_registry import (
    CooldownPolicy,
    EVENT_CHAT,
    EVENT_DAMAGE,
    EVENT_DEATH,
    EVENT_DIMENSION_CHANGED,
    EVENT_ENVIRONMENT_CHANGED,
    EVENT_INVENTORY_CHANGED,
    EVENT_KILL_PLAYER,
    EVENT_NEARBY_PLAYER_DEATH,
    EVENT_ORE_SPOTTED,
    EVENT_STRUCTURE_CHANGED,
    EVENT_TASK_FINISHED,
    EventPriority,
    EventSpec,
    GAME_EVENT_REGISTRY,
    GameEventRegistry,
)


class EventRegistryTests(unittest.TestCase):
    def test_builtin_specs_and_aliases(self) -> None:
        names = {spec.name for spec in GAME_EVENT_REGISTRY.list_specs()}
        for expected in (
            EVENT_CHAT,
            EVENT_DAMAGE,
            EVENT_DEATH,
            EVENT_TASK_FINISHED,
            EVENT_INVENTORY_CHANGED,
            EVENT_NEARBY_PLAYER_DEATH,
            EVENT_KILL_PLAYER,
            EVENT_ORE_SPOTTED,
            EVENT_DIMENSION_CHANGED,
            EVENT_STRUCTURE_CHANGED,
            EVENT_ENVIRONMENT_CHANGED,
        ):
            self.assertIn(expected, names)

        # 别名归一
        self.assertEqual(GAME_EVENT_REGISTRY.canonical_name("dimension_change"), EVENT_DIMENSION_CHANGED)
        self.assertEqual(GAME_EVENT_REGISTRY.canonical_name("DIMENSION_CHANGED"), EVENT_DIMENSION_CHANGED)

        # 优先级与冷却策略
        self.assertEqual(GAME_EVENT_REGISTRY.priority_of("chat"), EventPriority.CHAT)
        self.assertEqual(GAME_EVENT_REGISTRY.priority_of("death"), EventPriority.DEATH)
        self.assertEqual(GAME_EVENT_REGISTRY.priority_of("damage"), EventPriority.DAMAGE)
        self.assertEqual(GAME_EVENT_REGISTRY.priority_of("ore_spotted"), EventPriority.NORMAL)

        self.assertEqual(GAME_EVENT_REGISTRY.cooldown_of("chat"), CooldownPolicy.BYPASS)
        self.assertEqual(GAME_EVENT_REGISTRY.cooldown_of("death"), CooldownPolicy.BYPASS)
        self.assertEqual(GAME_EVENT_REGISTRY.cooldown_of("damage"), CooldownPolicy.DAMAGE)
        self.assertEqual(GAME_EVENT_REGISTRY.cooldown_of("structure_changed"), CooldownPolicy.NORMAL)

        # 内联 sight 与 task_ack 标记
        self.assertTrue(GAME_EVENT_REGISTRY.supports_inline_sight("chat"))
        self.assertTrue(GAME_EVENT_REGISTRY.supports_inline_sight("damage"))
        self.assertTrue(GAME_EVENT_REGISTRY.supports_inline_sight("death"))
        self.assertFalse(GAME_EVENT_REGISTRY.supports_inline_sight("ore_spotted"))
        self.assertTrue(GAME_EVENT_REGISTRY.requires_task_ack("task_finished"))
        self.assertFalse(GAME_EVENT_REGISTRY.requires_task_ack("chat"))

    def test_custom_registration_and_unknown_fallback(self) -> None:
        reg = GameEventRegistry()
        hook_called: list[dict] = []
        reg.register(
            EventSpec(
                name="custom_ping",
                aliases=("ping_v1",),
                priority=EventPriority.DEATH,
                cooldown=CooldownPolicy.BYPASS,
                high_priority=True,
                formatter=lambda d: f"[自定义Ping] {d.get('msg', '')}",
                sender_extractor=lambda d: ("uid_ping", str(d.get("from", "PingBot"))),
                snapshot_hook=lambda snap, d: hook_called.append(dict(d)),
                trigger_predicate=lambda d: bool(d.get("wake", True)),
            )
        )
        self.assertEqual(reg.canonical_name("ping_v1"), "custom_ping")
        self.assertEqual(reg.priority_of("ping_v1"), EventPriority.DEATH)
        self.assertEqual(reg.cooldown_of("ping_v1"), CooldownPolicy.BYPASS)
        self.assertTrue(reg.is_high_priority("ping_v1"))
        self.assertEqual(reg.format_event("ping_v1", {"msg": "hi"}), "[自定义Ping] hi")
        self.assertEqual(reg.extract_sender("ping_v1", {"from": "Alice"}), ("uid_ping", "Alice"))
        self.assertFalse(reg.should_trigger("ping_v1", {"wake": False}))

        reg.apply_snapshot_hook("ping_v1", object(), {"k": 1})
        self.assertEqual(hook_called, [{"k": 1}])

        # 未知事件兜底
        self.assertEqual(reg.priority_of("future_event"), EventPriority.NORMAL)
        self.assertEqual(reg.cooldown_of("future_event"), CooldownPolicy.NORMAL)
        self.assertTrue(reg.should_trigger("future_event", {}))
        self.assertIn("[MC事件:future_event]", reg.format_event("future_event", {"a": 1}))


if __name__ == "__main__":
    unittest.main()
