"""天使化身独立配置页后端 API（与 AstrBot 原生配置共享同一份 AstrBotConfig）。"""

from __future__ import annotations

import asyncio
import math
import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.web import error_response, json_response, request

from ..bridge.instance_registry import generate_default_astrbot_id, validate_mc_id
from ..bridge.protocol import (
    CONN_MODE_MOD_TO_BOT,
    DEFAULT_MOD_WS_PATH,
    build_mod_ws_url,
    generate_ws_token,
    is_reverse_connection_mode,
    normalize_connection_mode,
    normalize_mod_path,
    normalize_ws_path,
    validate_port,
)
from ..core.event_factory import discover_available_astrbot_bots

if TYPE_CHECKING:
    from astrbot.api.star import Context

PLUGIN_NAME = "astrbot_plugin_angel_avatar"


def _ok(data: Any = None, message: str = ""):
    return json_response({"status": "ok", "message": message, "data": data})


def _err(message: str, status_code: int = 400):
    return error_response(message, status_code=status_code)


def _clean_str_list(raw: Any) -> list[str]:
    items: list[str] = []
    if isinstance(raw, str):
        items = [line.strip() for line in raw.replace(",", "\n").splitlines() if line.strip()]
    elif isinstance(raw, list):
        for entry in raw:
            for part in str(entry).replace(",", "\n").splitlines():
                p = part.strip()
                if p:
                    items.append(p)
    # 去重保序
    seen: set[str] = set()
    deduped: list[str] = []
    for p in items:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    return deduped


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float) -> float:
    if isinstance(val, bool) or val is None:
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _format_ws_url(host: str, port: int, path: str) -> str:
    h = host.strip() or "0.0.0.0"
    if ":" in h and not (h.startswith("[") and h.endswith("]")):
        h = f"[{h}]"
    return f"ws://{h}:{port}{path}"


async def _read_json_body() -> Any:
    """兼容 AstrBot FastAPI/Starlette (request.json) 与旧版 Quart (request.get_json)。"""
    try:
        if hasattr(request, "json"):
            return await request.json()
        if hasattr(request, "get_json"):
            return await request.get_json(silent=True)
    except Exception:
        return None
    return None


def _resolve_astrbot_db_path() -> Path | None:
    candidates: list[Path] = []
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        candidates.append(Path(get_astrbot_data_path()) / "data_v4.db")
    except Exception:
        pass
    candidates.extend([Path("/AstrBot/data/data_v4.db"), Path("data/data_v4.db")])
    for path in candidates:
        if path.is_file():
            return path
    return None


def _calc_cache_rate(input_other: int, input_cached: int) -> float:
    total_in = input_other + input_cached
    if total_in <= 0:
        return 0.0
    return round(input_cached * 100.0 / total_in, 1)


def _query_token_stats() -> dict[str, Any]:
    """从 AstrBot 的 data_v4.db (provider_stats) 只读汇总天使化身 Token 消耗与缓存命中率。"""
    empty_bucket = {
        "calls": 0,
        "input_other": 0,
        "input_cached": 0,
        "output": 0,
        "avg_duration_sec": 0.0,
        "cache_hit_rate": 0.0,
    }
    result: dict[str, Any] = {
        "available": False,
        "total": dict(empty_bucket),
        "last_24h": dict(empty_bucket),
        "by_bot": [],
    }
    db_path = _resolve_astrbot_db_path()
    if db_path is None:
        return result

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)

        def _agg(where_extra: str = "") -> dict[str, Any]:
            sql = (
                "SELECT COUNT(*), "
                "COALESCE(SUM(token_input_other), 0), "
                "COALESCE(SUM(token_input_cached), 0), "
                "COALESCE(SUM(token_output), 0), "
                "COALESCE(AVG(CASE WHEN end_time > start_time THEN end_time - start_time END), 0.0) "
                "FROM provider_stats WHERE umo LIKE 'angelavatar:%'"
                + where_extra
            )
            row = conn.execute(sql).fetchone()
            calls = int(row[0] or 0)
            in_other = int(row[1] or 0)
            in_cached = int(row[2] or 0)
            out_tok = int(row[3] or 0)
            avg_dur = round(float(row[4] or 0.0), 2)
            return {
                "calls": calls,
                "input_other": in_other,
                "input_cached": in_cached,
                "output": out_tok,
                "avg_duration_sec": avg_dur,
                "cache_hit_rate": _calc_cache_rate(in_other, in_cached),
            }

        result["total"] = _agg()
        result["last_24h"] = _agg(" AND created_at >= datetime('now', '-1 day')")

        rows = conn.execute(
            "SELECT umo, "
            "COUNT(*), "
            "COALESCE(SUM(token_input_other), 0), "
            "COALESCE(SUM(token_input_cached), 0), "
            "COALESCE(SUM(token_output), 0), "
            "COALESCE(AVG(CASE WHEN end_time > start_time THEN end_time - start_time END), 0.0), "
            "MAX(provider_model) "
            "FROM provider_stats WHERE umo LIKE 'angelavatar:%' "
            "GROUP BY umo ORDER BY COUNT(*) DESC LIMIT 20"
        ).fetchall()
        by_bot: list[dict[str, Any]] = []
        for r in rows:
            umo = str(r[0] or "")
            parts = umo.split(":")
            aid = parts[-1] if parts else umo
            in_other = int(r[2] or 0)
            in_cached = int(r[3] or 0)
            by_bot.append(
                {
                    "astrbot_id": aid,
                    "umo": umo,
                    "calls": int(r[1] or 0),
                    "input_other": in_other,
                    "input_cached": in_cached,
                    "output": int(r[4] or 0),
                    "avg_duration_sec": round(float(r[5] or 0.0), 2),
                    "cache_hit_rate": _calc_cache_rate(in_other, in_cached),
                    "model": str(r[6] or ""),
                }
            )
        result["by_bot"] = by_bot
        result["available"] = True
    except Exception as exc:
        logger.debug(f"[angel_avatar] 读取 provider_stats 失败（忽略）: {exc}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return result


class AvatarPanelAPI:
    """独立管理页 API 处理器。"""

    def __init__(self, context: Context, plugin: Any) -> None:
        self.context = context
        self.plugin = plugin

    async def _build_state_payload(self, *, refresh_registry: bool = False) -> dict[str, Any]:
        if refresh_registry:
            await self.plugin._refresh_registry_from_astrbot()
        discovered = await discover_available_astrbot_bots(self.context)
        personas = sorted({item["persona_id"] for item in discovered if item.get("persona_id")})
        if "default" not in personas:
            personas.insert(0, "default")

        cfg = self.plugin.config
        ws_server = getattr(self.plugin, "_ws_server", None)
        ws_client_mgr = getattr(self.plugin, "_ws_client_mgr", None)
        ws_host = str(cfg.get("ws_host") or "0.0.0.0")
        ws_port, _ = validate_port(cfg.get("ws_port", 6199))
        ws_path, _ = normalize_ws_path(cfg.get("ws_path", "/"))
        actual_port = ws_server.actual_port if ws_server is not None else ws_port
        actual_path = ws_server.path if ws_server is not None else ws_path

        global_wl_enabled = False
        global_wl_set: set[str] = set()
        try:
            global_cfg = self.context.get_config()
            psettings = global_cfg.get("platform_settings", {}) if isinstance(global_cfg, dict) else {}
            if isinstance(psettings, dict) and psettings.get("enable_id_white_list", False):
                global_wl_set = {
                    str(item).strip()
                    for item in (psettings.get("id_whitelist") or [])
                    if str(item).strip()
                }
                global_wl_enabled = bool(global_wl_set)
        except Exception:
            pass

        online_ids = set(self.plugin.registry.list_online_ids())
        bots_view: list[dict[str, Any]] = []
        for bot in self.plugin.registry.list_bots():
            conn = self.plugin.registry.get_connection(bot.astrbot_id)
            snap = self.plugin.registry.get_snapshot(bot.astrbot_id)
            link_status = (
                ws_client_mgr.get_status(bot.astrbot_id)
                if ws_client_mgr is not None and is_reverse_connection_mode(bot.connection_mode)
                else {"state": "idle", "error": "", "active": False}
            )
            assembled_url = ""
            if is_reverse_connection_mode(bot.connection_mode):
                assembled_url, _ = bot.resolved_mod_ws_url()
            in_global_wl = (
                (not global_wl_enabled)
                or (bot.umo in global_wl_set)
                or (bot.astrbot_id in global_wl_set)
            )
            bots_view.append(
                {
                    "astrbot_id": bot.astrbot_id,
                    "display_name": bot.display_name,
                    "persona_id": bot.persona_id,
                    "astrbot_ref": bot.astrbot_ref,
                    "enabled": bot.enabled,
                    "connection_mode": bot.connection_mode,
                    "mod_address": bot.mod_address,
                    "mod_path": bot.mod_path or DEFAULT_MOD_WS_PATH,
                    "mod_player_id": bot.mod_player_id,
                    "mod_ws_url": assembled_url,
                    "server_token": bot.server_token,
                    "has_server_token": bool(bot.server_token),
                    "client_status": link_status["state"],
                    "client_error": link_status["error"],
                    "client_active": bool(link_status.get("active", False)),
                    "online": bot.astrbot_id in online_ids,
                    "umo": bot.umo,
                    "in_global_whitelist": in_global_wl,
                    "player_id": snap.mc_player_id or str((conn.metadata if conn else {}).get("player_id") or ""),
                    "mc_display_name": snap.mc_display_name or str((conn.metadata if conn else {}).get("display_name") or ""),
                    "capabilities_count": len(snap.capabilities),
                }
            )

        cp = cfg.get("cross_platform") if isinstance(cfg.get("cross_platform"), dict) else {}
        tc = cfg.get("token_consumption") if isinstance(cfg.get("token_consumption"), dict) else {}
        token_stats = await asyncio.to_thread(_query_token_stats)
        return {
            "ws": {
                "running": ws_server is not None,
                "host": ws_host,
                "port": actual_port,
                "path": actual_path,
                "url": _format_ws_url(ws_host, actual_port, actual_path),
            },
            "global_whitelist_enabled": global_wl_enabled,
            "config": {
                "ws_host": ws_host,
                "ws_port": ws_port,
                "ws_path": ws_path,
                "ws_token": str(cfg.get("ws_token") or ""),
                "action_time_window_sec": _safe_int(cfg.get("action_time_window_sec"), 60),
                "event_rate_limit_sec": _safe_float(cfg.get("event_rate_limit_sec"), 1.5),
                "damage_cooldown_sec": _safe_float(cfg.get("damage_cooldown_sec"), 2.5),
                "bypass_angelheart": bool(cfg.get("bypass_angelheart", False)),
                "forward_llm_reply_as_say": bool(cfg.get("forward_llm_reply_as_say", False)),
                "auto_discover_bots": bool(cfg.get("auto_discover_bots", True)),
                "token_consumption": {
                    "surroundings_max_entities": max(
                        1, min(64, _safe_int(tc.get("surroundings_max_entities"), 16))
                    ),
                },
                "cross_platform": {
                    "enable_im_query": bool(cp.get("enable_im_query", False)),
                    "im_query_whitelist": _clean_str_list(cp.get("im_query_whitelist")),
                    "enable_im_remote_action": bool(cp.get("enable_im_remote_action", False)),
                    "im_remote_action_whitelist": _clean_str_list(cp.get("im_remote_action_whitelist")),
                },
            },
            "bots": bots_view,
            "personas": personas,
            "discovered_sources": discovered,
            "token_stats": token_stats,
        }

    def _build_live_status_payload(self) -> dict[str, Any]:
        """轻量只读运行态快照（不触碰磁盘/SQLite、不回传 Token，供面板慢刷新轮询）。"""
        cfg = self.plugin.config
        ws_server = getattr(self.plugin, "_ws_server", None)
        ws_client_mgr = getattr(self.plugin, "_ws_client_mgr", None)
        ws_host = str(cfg.get("ws_host") or "0.0.0.0")
        ws_port, _ = validate_port(cfg.get("ws_port", 6199))
        ws_path, _ = normalize_ws_path(cfg.get("ws_path", "/"))
        actual_port = ws_server.actual_port if ws_server is not None else ws_port
        actual_path = ws_server.path if ws_server is not None else ws_path

        online_ids = set(self.plugin.registry.list_online_ids())
        bots_status: dict[str, dict[str, Any]] = {}
        for bot in self.plugin.registry.list_bots():
            conn = self.plugin.registry.get_connection(bot.astrbot_id)
            snap = self.plugin.registry.get_snapshot(bot.astrbot_id)
            link_status = (
                ws_client_mgr.get_status(bot.astrbot_id)
                if ws_client_mgr is not None and is_reverse_connection_mode(bot.connection_mode)
                else {"state": "idle", "error": "", "active": False}
            )
            bots_status[bot.astrbot_id] = {
                "online": bot.astrbot_id in online_ids,
                "client_status": link_status["state"],
                "client_error": link_status["error"],
                "client_active": bool(link_status.get("active", False)),
                "player_id": snap.mc_player_id or str((conn.metadata if conn else {}).get("player_id") or ""),
                "mc_display_name": snap.mc_display_name or str((conn.metadata if conn else {}).get("display_name") or ""),
                "capabilities_count": len(snap.capabilities),
            }
        return {
            "ws": {
                "running": ws_server is not None,
                "host": ws_host,
                "port": actual_port,
                "path": actual_path,
                "url": _format_ws_url(ws_host, actual_port, actual_path),
            },
            "bots": bots_status,
        }

    async def get_live_status(self):
        try:
            return _ok(self._build_live_status_payload())
        except Exception as exc:
            logger.error(f"[angel_avatar] WebUI 读取实时在线状态失败: {exc}", exc_info=True)
            return _err(f"读取实时在线状态失败: {exc}", status_code=500)

    async def get_state(self):
        try:
            # 每次进入独立配置页都扫描 AstrBot 人格，自动为新增人格追加默认假人条目
            return _ok(await self._build_state_payload(refresh_registry=True))
        except Exception as exc:
            logger.error(f"[angel_avatar] WebUI 读取状态失败: {exc}", exc_info=True)
            return _err(f"读取配置状态失败: {exc}", status_code=500)

    async def get_token_stats(self):
        try:
            return _ok(await asyncio.to_thread(_query_token_stats))
        except Exception as exc:
            logger.error(f"[angel_avatar] WebUI 读取 Token 统计失败: {exc}", exc_info=True)
            return _err(f"读取 Token 统计失败: {exc}", status_code=500)

    async def regenerate_token(self):
        try:
            new_token = generate_ws_token()
            self.plugin.config["ws_token"] = new_token
            self.plugin._save_config_if_supported()
            await self.plugin._ensure_ws_server()
            return _ok({"ws_token": new_token}, message="已重新生成鉴权 Token 并立即生效")
        except Exception as exc:
            logger.error(f"[angel_avatar] 重新生成 Token 失败: {exc}", exc_info=True)
            return _err(f"重新生成 Token 失败: {exc}", status_code=500)

    async def generate_bot_id(self):
        try:
            body = await _read_json_body()
            body = body if isinstance(body, dict) else {}
            seed = str(body.get("seed") or body.get("persona_id") or "").strip()
            return _ok({"astrbot_id": generate_default_astrbot_id(seed)})
        except Exception as exc:
            return _err(f"生成 ID 失败: {exc}", status_code=500)

    async def connect_bot(self):
        try:
            body = await _read_json_body()
            body = body if isinstance(body, dict) else {}
            aid = str(body.get("astrbot_id") or "").strip()
            if not aid:
                return _err("缺少 astrbot_id")
            bot = self.plugin.registry.get_bot(aid)
            if bot is None:
                return _err(f"未找到假人 '{aid}'，请先保存配置")
            ws_client_mgr = getattr(self.plugin, "_ws_client_mgr", None)
            if ws_client_mgr is None:
                return _err("反向 WebSocket 客户端管理器未初始化", status_code=500)
            ok, msg = await ws_client_mgr.connect_bot(bot)
            if not ok:
                return _err(msg)
            return _ok(await self._build_state_payload(refresh_registry=False), message=msg)
        except Exception as exc:
            logger.error(f"[angel_avatar] 手动上线假人失败: {exc}", exc_info=True)
            return _err(f"上线失败: {exc}", status_code=500)

    async def disconnect_bot(self):
        try:
            body = await _read_json_body()
            body = body if isinstance(body, dict) else {}
            aid = str(body.get("astrbot_id") or "").strip()
            if not aid:
                return _err("缺少 astrbot_id")
            ws_client_mgr = getattr(self.plugin, "_ws_client_mgr", None)
            if ws_client_mgr is None:
                return _err("反向 WebSocket 客户端管理器未初始化", status_code=500)
            await ws_client_mgr.disconnect_bot(aid)
            return _ok(
                await self._build_state_payload(refresh_registry=False),
                message=f"已下线假人 '{aid}'",
            )
        except Exception as exc:
            logger.error(f"[angel_avatar] 手动下线假人失败: {exc}", exc_info=True)
            return _err(f"下线失败: {exc}", status_code=500)

    async def save_config(self):
        try:
            body = await _read_json_body()
            if not isinstance(body, dict):
                return _err("请求体必须为 JSON 对象")

            cfg_in = body.get("config")
            bots_in = body.get("bots")
            if not isinstance(cfg_in, dict):
                return _err("缺少 config 字段")

            # 1. 严格校验端口号（1024~65535）
            raw_port = cfg_in.get("ws_port", 6199)
            port_val, port_err = validate_port(raw_port)
            if port_err is not None:
                return _err(f"端口无效：{port_err}")

            ws_host = str(cfg_in.get("ws_host") or "0.0.0.0").strip() or "0.0.0.0"
            ws_path, path_err = normalize_ws_path(cfg_in.get("ws_path", "/"))
            if path_err is not None:
                return _err(f"WS 路径无效：{path_err}")
            ws_token = str(cfg_in.get("ws_token") or "").strip()
            if not ws_token:
                ws_token = generate_ws_token()

            try:
                raw_aw = cfg_in.get("action_time_window_sec", 60)
                if isinstance(raw_aw, bool):
                    raise ValueError("bool")
                aw_f = float(raw_aw)
                if not math.isfinite(aw_f) or not aw_f.is_integer():
                    return _err("动作时间窗口上限必须为整数")
                action_window = int(aw_f)
                if action_window < 1 or action_window > 3600:
                    return _err("动作时间窗口上限必须在 1~3600 秒之间")
            except (TypeError, ValueError):
                return _err("动作时间窗口上限必须为整数")

            try:
                raw_er = cfg_in.get("event_rate_limit_sec", 1.5)
                raw_dc = cfg_in.get("damage_cooldown_sec", 2.5)
                if isinstance(raw_er, bool) or isinstance(raw_dc, bool):
                    raise ValueError("bool")
                event_rate = float(raw_er)
                damage_cd = float(raw_dc)
                if not (math.isfinite(event_rate) and math.isfinite(damage_cd)):
                    return _err("冷却间隔必须为有效数字")
                if event_rate < 0 or damage_cd < 0:
                    return _err("冷却间隔不能为负数")
            except (TypeError, ValueError):
                return _err("冷却间隔必须为数字")

            tc_in = cfg_in.get("token_consumption")
            tc_in = tc_in if isinstance(tc_in, dict) else {}
            try:
                raw_me = tc_in.get("surroundings_max_entities", 16)
                if isinstance(raw_me, bool):
                    raise ValueError("bool")
                me_f = float(raw_me)
                if not math.isfinite(me_f) or not me_f.is_integer():
                    return _err("状态查询实体上限必须为 1~64 的整数")
                max_entities = int(me_f)
            except (TypeError, ValueError):
                return _err("状态查询实体上限必须为 1~64 的整数")
            if not (1 <= max_entities <= 64):
                return _err("状态查询实体上限必须为 1~64 的整数")

            cp_in = cfg_in.get("cross_platform")
            cp_in = cp_in if isinstance(cp_in, dict) else {}

            # 2. 校验并规整假人列表（保证全局唯一 ID 不重复，且同步校验反向连接配置）
            normalized_bots: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            reverse_warnings: list[str] = []
            if isinstance(bots_in, list):
                for idx, item in enumerate(bots_in):
                    if not isinstance(item, dict):
                        continue
                    persona_id = str(item.get("persona_id") or "default").strip() or "default"
                    display_name = str(item.get("display_name") or persona_id).strip() or persona_id
                    aid = str(item.get("astrbot_id") or "").strip()
                    if not aid:
                        aid = generate_default_astrbot_id(persona_id)
                        while aid in seen_ids:
                            aid = generate_default_astrbot_id(persona_id)
                    aid_ok, aid_err = validate_mc_id(aid)
                    if not aid_ok:
                        return _err(f"第 {idx + 1} 行假人 ID '{aid}' 不符合 MC 玩家 ID 规范：{aid_err}")
                    if aid in seen_ids:
                        return _err(f"第 {idx + 1} 行假人 ID '{aid}' 重复，服务器与插件全局唯一 ID 不能重复")
                    seen_ids.add(aid)

                    raw_ref = str(item.get("astrbot_ref") or "").strip()
                    if not raw_ref or raw_ref.startswith("persona:"):
                        astrbot_ref = f"persona:{persona_id}"
                    else:
                        astrbot_ref = raw_ref

                    conn_mode = normalize_connection_mode(
                        item.get("connection_mode", CONN_MODE_MOD_TO_BOT)
                    )
                    mod_address = str(item.get("mod_address") or "").strip()
                    mod_path, mp_err = normalize_mod_path(
                        item.get("mod_path"), default=DEFAULT_MOD_WS_PATH
                    )
                    if mp_err:
                        return _err(f"第 {idx + 1} 行假人 '{aid}' 路径前缀无效：{mp_err}")
                    mod_player_id = str(item.get("mod_player_id") or "").strip()
                    server_token = str(item.get("server_token") or "").strip()
                    enabled = bool(item.get("enabled", True))
                    assembled_url = ""

                    if is_reverse_connection_mode(conn_mode):
                        if mod_address and mod_player_id:
                            assembled_url, url_err = build_mod_ws_url(
                                conn_mode, mod_address, mod_path, mod_player_id
                            )
                            if url_err:
                                return _err(f"第 {idx + 1} 行假人 '{aid}' 反向地址无效：{url_err}")
                        elif mod_address or mod_player_id:
                            # 仅填了一半时仍校验已填部分是否含非法字符，并提醒补全
                            if mod_address:
                                _, addr_err = build_mod_ws_url(
                                    conn_mode, mod_address, mod_path, "check"
                                )
                                if addr_err:
                                    return _err(f"第 {idx + 1} 行假人 '{aid}' 服务地址无效：{addr_err}")
                            if enabled:
                                reverse_warnings.append(
                                    f"假人 {aid} 尚未同时填写服务地址与目标 player_id（暂不可上线）"
                                )
                        elif enabled:
                            reverse_warnings.append(f"假人 {aid} 未填写反向连接地址与 player_id")
                        if enabled and not server_token:
                            reverse_warnings.append(f"假人 {aid} 缺少 Server Token（暂不可上线）")

                    normalized_bots.append(
                        {
                            "__template_key": "bot",
                            "astrbot_id": aid,
                            "display_name": display_name,
                            "persona_id": persona_id,
                            "astrbot_ref": astrbot_ref,
                            "enabled": enabled,
                            "connection_mode": conn_mode,
                            "mod_address": mod_address,
                            "mod_path": mod_path,
                            "mod_player_id": mod_player_id,
                            "mod_ws_url": assembled_url,
                            "server_token": server_token,
                        }
                    )

            cfg = self.plugin.config
            cfg["ws_host"] = ws_host
            cfg["ws_port"] = port_val
            cfg["ws_path"] = ws_path
            cfg["ws_token"] = ws_token
            cfg["action_time_window_sec"] = action_window
            cfg["event_rate_limit_sec"] = event_rate
            cfg["damage_cooldown_sec"] = damage_cd
            cfg["bypass_angelheart"] = bool(cfg_in.get("bypass_angelheart", False))
            cfg["forward_llm_reply_as_say"] = bool(cfg_in.get("forward_llm_reply_as_say", False))
            cfg["auto_discover_bots"] = bool(cfg_in.get("auto_discover_bots", True))
            existing_tc = cfg.get("token_consumption") if isinstance(cfg.get("token_consumption"), dict) else {}
            cfg["token_consumption"] = {
                **existing_tc,
                "surroundings_max_entities": max_entities,
            }
            existing_cp = cfg.get("cross_platform") if isinstance(cfg.get("cross_platform"), dict) else {}
            cfg["cross_platform"] = {
                **existing_cp,
                "enable_im_query": bool(cp_in.get("enable_im_query", False)),
                "im_query_whitelist": _clean_str_list(cp_in.get("im_query_whitelist")),
                "enable_im_remote_action": bool(cp_in.get("enable_im_remote_action", False)),
                "im_remote_action_whitelist": _clean_str_list(cp_in.get("im_remote_action_whitelist")),
            }
            if isinstance(bots_in, list):
                cfg["bots"] = normalized_bots

            self.plugin._save_config_if_supported()
            await self.plugin._on_config_saved_async()
            msg = "配置已保存并热生效"
            if reverse_warnings:
                msg += "（提醒：" + "；".join(reverse_warnings) + "）"
            return _ok(await self._build_state_payload(refresh_registry=False), message=msg)
        except Exception as exc:
            logger.error(f"[angel_avatar] WebUI 保存配置失败: {exc}", exc_info=True)
            return _err(f"保存配置失败: {exc}", status_code=500)


def register_all_routes(context: Context, plugin: Any) -> None:
    """将独立管理页 API 注册到 AstrBot。"""
    api = AvatarPanelAPI(context, plugin)
    routes = [
        (f"/{PLUGIN_NAME}/state", api.get_state, ["GET"], "读取天使化身配置与在线状态"),
        (f"/{PLUGIN_NAME}/live_status", api.get_live_status, ["GET"], "轻量读取天使化身实时在线状态"),
        (f"/{PLUGIN_NAME}/token_stats", api.get_token_stats, ["GET"], "读取天使化身 Token 消耗与缓存命中率"),
        (f"/{PLUGIN_NAME}/save", api.save_config, ["POST"], "保存天使化身配置并热生效"),
        (f"/{PLUGIN_NAME}/regenerate_token", api.regenerate_token, ["POST"], "重新随机生成鉴权 Token"),
        (f"/{PLUGIN_NAME}/generate_bot_id", api.generate_bot_id, ["POST"], "随机生成假人全局唯一 ID"),
        (f"/{PLUGIN_NAME}/connect_bot", api.connect_bot, ["POST"], "手动上线反向模式假人"),
        (f"/{PLUGIN_NAME}/disconnect_bot", api.disconnect_bot, ["POST"], "手动下线反向模式假人"),
    ]
    for path, handler, methods, description in routes:
        context.register_web_api(path, handler, methods, description)
