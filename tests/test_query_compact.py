"""查询结果压缩：实体上限默认值与可配置值测试。"""

import json
import unittest

from core.query_compact import DEFAULT_MAX_ENTITIES, compact_query_result


def _entities_result(count: int) -> dict:
    return {
        "ok": True,
        "target": "entities",
        "data": {
            "radius": 16.0,
            "entities": [
                {
                    "uuid": f"00000000-0000-0000-0000-{i:012d}",
                    "channel": "HOSTILE",
                    "name": f"e{i}",
                    "type": "minecraft:zombie",
                    "dist": float(i),
                    "x": 0.0,
                    "y": 64.0,
                    "z": 0.0,
                    "equipment": {"head": "minecraft:iron_helmet"},
                }
                for i in range(count)
            ],
        },
    }


class CompactQueryResultTests(unittest.TestCase):
    def test_default_limit_is_16(self) -> None:
        self.assertEqual(DEFAULT_MAX_ENTITIES, 16)
        data = json.loads(
            compact_query_result("entities", _entities_result(30), max_json_chars=100000)
        )
        self.assertEqual(len(data["data"]["entities"]), 16)
        self.assertEqual(data["data"]["total_entities"], 30)
        self.assertTrue(data["data"]["truncated"])

    def test_custom_limit_truncates(self) -> None:
        data = json.loads(
            compact_query_result("entities", _entities_result(30), max_entities=5)
        )
        self.assertEqual(len(data["data"]["entities"]), 5)
        self.assertEqual(data["data"]["total_entities"], 30)
        self.assertTrue(data["data"]["truncated"])

    def test_larger_limit_keeps_all_entities(self) -> None:
        data = json.loads(
            compact_query_result(
                "entities", _entities_result(30), max_entities=40, max_json_chars=100000
            )
        )
        self.assertEqual(len(data["data"]["entities"]), 30)
        self.assertNotIn("total_entities", data["data"])
        self.assertNotIn("truncated", data["data"])

    def test_minecraft_namespace_stripped(self) -> None:
        data = json.loads(compact_query_result("entities", _entities_result(1)))
        ent = data["data"]["entities"][0]
        self.assertEqual(ent["type"], "zombie")
        self.assertEqual(ent["equipment"]["head"], "iron_helmet")

    def test_json_length_cap_still_applies(self) -> None:
        big = {"ok": True, "data": {"blob": "x" * 5000}}
        text = compact_query_result("pose", big, max_json_chars=300)
        data = json.loads(text)
        self.assertTrue(data["truncated"])
        self.assertIn("preview", data)


if __name__ == "__main__":
    unittest.main()
