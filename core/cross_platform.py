"""QQ / IM 跨端查询与远程动作权限校验及目标假人解析。"""

from __future__ import annotations

from typing import Any

try:
    from ..bridge.instance_registry import InstanceRegistry
except ImportError:
    from bridge.instance_registry import InstanceRegistry


def _normalize_id_set(raw: Any) -> set[str]:
    if not isinstance(raw, list):
        return set()
    return {str(item).strip() for item in raw if str(item).strip()}


def _event_identity_tokens(event: Any) -> set[str]:
    tokens: set[str] = set()
    umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if umo:
        tokens.add(umo)
    get_sender_id = getattr(event, "get_sender_id", None)
    if callable(get_sender_id):
        try:
            sid = str(get_sender_id() or "").strip()
            if sid:
                tokens.add(sid)
        except Exception:
            pass
    return tokens


def _cross_platform_cfg(config: dict[str, Any]) -> dict[str, Any]:
    cp = config.get("cross_platform")
    return cp if isinstance(cp, dict) else {}


def can_im_query(event: Any, config: dict[str, Any]) -> bool:
    """判断非 angelavatar 的 IM 会话是否被允许只读查询 MC 假人状态（默认关闭；开启后白名单为空则放行）。"""
    cp = _cross_platform_cfg(config)
    if not bool(cp.get("enable_im_query", False)):
        return False
    whitelist = _normalize_id_set(cp.get("im_query_whitelist"))
    if not whitelist:
        return True
    return bool(_event_identity_tokens(event) & whitelist)


def can_im_remote_action(event: Any, config: dict[str, Any]) -> bool:
    """判断非 angelavatar 的 IM 会话是否被允许远程下发动作（默认关闭且强制白名单）。"""
    cp = _cross_platform_cfg(config)
    if not bool(cp.get("enable_im_remote_action", False)):
        return False
    whitelist = _normalize_id_set(cp.get("im_remote_action_whitelist"))
    # 强制白名单：未配置白名单时一律拒绝，防止误操作或越权
    if not whitelist:
        return False
    return bool(_event_identity_tokens(event) & whitelist)


def resolve_target_bot_id(
    registry: InstanceRegistry,
    requested_id: str = "",
) -> tuple[str | None, str]:
    """在跨端场景下解析目标在线假人 astrbot_id。

    Returns:
        (astrbot_id 或 None, 错误提示)
    """
    req = (requested_id or "").strip()
    online_ids = registry.list_online_ids()
    if not online_ids:
        return None, "当前没有在线的 Minecraft 假人实例"
    if req:
        if req in online_ids:
            return req, ""
        return None, f"指定的假人 '{req}' 当前不在线，在线列表: {online_ids}"
    if len(online_ids) == 1:
        return online_ids[0], ""
    return None, f"当前有多个在线假人，请指定 astrbot_id: {online_ids}"
