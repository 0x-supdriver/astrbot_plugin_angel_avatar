"""实时查询结果的精简与截断（纯函数，便于单元测试）。"""

from __future__ import annotations

import json
from typing import Any

DEFAULT_MAX_ENTITIES = 16
DEFAULT_MAX_JSON_CHARS = 2400


def strip_mc_ns(val: Any) -> Any:
    if isinstance(val, str) and val.startswith("minecraft:"):
        return val[len("minecraft:"):]
    return val


def compact_query_result(
    target: str,
    result: dict[str, Any],
    *,
    max_entities: int = DEFAULT_MAX_ENTITIES,
    max_json_chars: int = DEFAULT_MAX_JSON_CHARS,
) -> str:
    """精简实时查询返回值：去掉内部 request_id 与 minecraft: 前缀，并对实体列表和总长度设上限。"""
    if not isinstance(result, dict):
        raw = json.dumps(result, ensure_ascii=False)
        return raw[:max_json_chars] + "...[truncated]" if len(raw) > max_json_chars else raw

    cleaned: dict[str, Any] = {
        k: v for k, v in result.items() if k != "request_id"
    }
    data = cleaned.get("data")
    if isinstance(data, dict):
        data = dict(data)
        if target == "entities" and isinstance(data.get("entities"), list):
            ents = data["entities"]
            total = len(ents)
            compact_ents = []
            for ent in ents[:max_entities]:
                if isinstance(ent, dict):
                    e = dict(ent)
                    for key in ("type", "main_hand", "off_hand", "item"):
                        if key in e:
                            e[key] = strip_mc_ns(e[key])
                    if isinstance(e.get("equipment"), dict):
                        e["equipment"] = {
                            slot: strip_mc_ns(val) for slot, val in e["equipment"].items()
                        }
                    if isinstance(e.get("effects"), list):
                        e["effects"] = [strip_mc_ns(eff) for eff in e["effects"]]
                    compact_ents.append(e)
                else:
                    compact_ents.append(ent)
            data["entities"] = compact_ents
            if total > max_entities:
                data["total_entities"] = total
                data["truncated"] = True
        elif target in ("inventory", "hotbar"):
            for list_key in ("items", "slots"):
                if isinstance(data.get(list_key), list):
                    compact_list = []
                    for item in data[list_key][:36]:
                        if isinstance(item, dict):
                            it = dict(item)
                            for key in ("id", "item"):
                                if key in it:
                                    it[key] = strip_mc_ns(it[key])
                            compact_list.append(it)
                        else:
                            compact_list.append(item)
                    data[list_key] = compact_list
        elif target == "hands":
            for hand_key in ("main_hand", "off_hand"):
                if isinstance(data.get(hand_key), dict):
                    h = dict(data[hand_key])
                    if "item" in h:
                        h["item"] = strip_mc_ns(h["item"])
                    data[hand_key] = h
        cleaned["data"] = data

    serialized = json.dumps(cleaned, ensure_ascii=False)
    if len(serialized) > max_json_chars:
        return json.dumps(
            {
                "ok": bool(cleaned.get("ok", True)),
                "target": target,
                "truncated": True,
                "preview": serialized[: max_json_chars - 80] + "...",
            },
            ensure_ascii=False,
        )
    return serialized
