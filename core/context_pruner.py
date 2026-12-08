"""假人上下文按轮次与时效性裁剪器（控制长稳 Token 膨胀并保护前缀缓存）。"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

_DATETIME_RE = re.compile(r"Current datetime:\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})")
_EVENT_PREFIX_RE = re.compile(r"^\s*(?:\[MC事件:|\[MC状态触发:|\[自主空闲时刻\])")
_CHAT_PREFIX_RE = re.compile(r"^\s*\[MC聊天(?:/[^\]]+)?\]")


@dataclass(slots=True)
class PruneStats:
    """单次上下文裁剪统计，便于日志观测与单测断言。"""

    changed: bool
    turns_before: int
    turns_after: int
    expired_dropped: int
    overflow_dropped: int


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _parse_turn_timestamp(user_msg: dict[str, Any]) -> datetime | None:
    text = _extract_text_from_content(user_msg.get("content"))
    if not text:
        return None
    match = _DATETIME_RE.search(text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def _is_volatile_event_turn(user_msg: dict[str, Any]) -> bool:
    """判断是否为高时效 MC 状态/战斗/系统事件（非聊天）。"""
    text = _extract_text_from_content(user_msg.get("content")).strip()
    if not text:
        return False
    if _CHAT_PREFIX_RE.match(text):
        return False
    return bool(_EVENT_PREFIX_RE.match(text))


def _group_turns(
    contexts: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """将扁平 OpenAI 消息列表按 user 轮次分组，确保 assistant(tool_calls) 与 tool 成对不拆散。"""
    leading: list[dict[str, Any]] = []
    turns: list[list[dict[str, Any]]] = []
    current_turn: list[dict[str, Any]] | None = None

    for msg in contexts:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "")
        if role == "user":
            if current_turn is not None:
                turns.append(current_turn)
            current_turn = [msg]
        elif current_turn is not None:
            current_turn.append(msg)
        else:
            # 丢弃孤立的前置 tool 消息，保留 system/developer/checkpoint 等引导消息
            if role != "tool":
                leading.append(msg)

    if current_turn is not None:
        turns.append(current_turn)

    return leading, turns


def _estimate_turn_chars(turn: list[dict[str, Any]]) -> int:
    """估算单轮消息的字符体量（含 think 思考块与 tool 返回）。"""
    total = 0
    for msg in turn:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    for key in ("text", "think"):
                        val = part.get(key)
                        if isinstance(val, str):
                            total += len(val)
        rc = msg.get("reasoning_content")
        if isinstance(rc, str):
            total += len(rc)
    return total


def _compact_turn(
    turn: list[dict[str, Any]],
    *,
    max_tool_chars: int = 360,
    max_assistant_chars: int = 480,
) -> list[dict[str, Any]]:
    """压缩较旧轮次中的 think 思考块、超长 assistant 正文与超长 tool 返回，保留有效语义与工具调用配对。"""
    compacted: list[dict[str, Any]] = []
    for msg in turn:
        role = str(msg.get("role") or "")
        if role == "assistant":
            item = copy.copy(msg)
            item.pop("reasoning_content", None)
            content = item.get("content")
            if isinstance(content, list):
                kept_parts = []
                for p in content:
                    if isinstance(p, dict) and p.get("type") == "think":
                        continue
                    if (
                        isinstance(p, dict)
                        and p.get("type") == "text"
                        and isinstance(p.get("text"), str)
                        and len(p["text"]) > max_assistant_chars
                    ):
                        np = copy.copy(p)
                        np["text"] = p["text"][:max_assistant_chars] + "...[truncated]"
                        kept_parts.append(np)
                    else:
                        kept_parts.append(p)
                if kept_parts:
                    item["content"] = kept_parts
                elif item.get("tool_calls"):
                    item["content"] = ""
                else:
                    item["content"] = "[已执行]"
            elif isinstance(content, str) and len(content) > max_assistant_chars:
                item["content"] = content[:max_assistant_chars] + "...[truncated]"
            compacted.append(item)
        elif role == "tool":
            item = copy.copy(msg)
            content = item.get("content")
            if isinstance(content, str) and len(content) > max_tool_chars:
                item["content"] = content[:max_tool_chars] + "...[truncated]"
            compacted.append(item)
        else:
            compacted.append(msg)
    return compacted


def prune_avatar_contexts(
    contexts: list[dict[str, Any]],
    *,
    max_turns: int = 12,
    keep_turns: int = 6,
    chat_ttl_sec: float = 900.0,
    event_ttl_sec: float = 180.0,
    compact_keep_recent: int = 2,
    max_total_chars: int = 16000,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], PruneStats]:
    """裁剪假人历史上下文并淘汰过期游戏事件。

    采用高/低水位（High/Low Watermark）迟滞策略：
    - 当轮次数未超过 `max_turns`、无过期轮次且总字符量未超过 `max_total_chars` 时原样返回，100% 保护 LLM 前缀缓存；
    - 触发裁剪时：先淘汰超过 TTL 的旧游戏事件与旧聊天，再按 `keep_turns` 截断并压缩较旧轮次的 think/tool/超长回复冗余。
    """
    if not contexts:
        return contexts, PruneStats(False, 0, 0, 0, 0)

    leading, turns = _group_turns(contexts)
    turns_before = len(turns)
    if turns_before == 0:
        return contexts, PruneStats(False, 0, 0, 0, 0)

    ref_now = now if now is not None else datetime.now()

    expired_flags: list[bool] = []
    for turn in turns:
        user_msg = turn[0]
        ts = _parse_turn_timestamp(user_msg)
        if ts is None:
            expired_flags.append(False)
            continue
        age_sec = max(0.0, (ref_now - ts).total_seconds())
        ttl = event_ttl_sec if _is_volatile_event_turn(user_msg) else chat_ttl_sec
        expired_flags.append(ttl > 0 and age_sec > ttl)

    has_expired = any(expired_flags)
    over_high_watermark = max_turns > 0 and turns_before > max_turns
    total_chars = sum(_estimate_turn_chars(t) for t in turns)
    over_char_budget = max_total_chars > 0 and total_chars > max_total_chars

    if not has_expired and not over_high_watermark and not over_char_budget:
        return contexts, PruneStats(False, turns_before, turns_before, 0, 0)

    kept = [turn for turn, is_exp in zip(turns, expired_flags) if not is_exp]
    expired_dropped = turns_before - len(kept)

    overflow_dropped = 0
    if max_turns > 0 and len(kept) > max_turns:
        target = max(1, min(keep_turns, max_turns))
        overflow_dropped = len(kept) - target
        kept = kept[-target:]

    recent_n = max(0, compact_keep_recent)
    split_idx = max(0, len(kept) - recent_n) if recent_n > 0 else len(kept)

    result: list[dict[str, Any]] = list(leading)
    for idx, turn in enumerate(kept):
        if idx < split_idx:
            result.extend(_compact_turn(turn))
        else:
            result.extend(turn)

    changed = (
        has_expired
        or over_high_watermark
        or result != contexts
    )
    return result, PruneStats(
        changed=changed,
        turns_before=turns_before,
        turns_after=len(kept),
        expired_dropped=expired_dropped,
        overflow_dropped=overflow_dropped,
    )
