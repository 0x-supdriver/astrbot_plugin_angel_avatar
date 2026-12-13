"""WebSocket 通信协议定义与帧校验。"""

from __future__ import annotations

import hmac
import json
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

PROTOCOL_VERSION = 1

DIR_C2S = "c2s"
DIR_S2C = "s2c"

VALID_DIRS = frozenset({DIR_C2S, DIR_S2C})

MSG_AUTH = "auth"
MSG_AUTH_RESULT = "auth_result"
MSG_HEARTBEAT = "heartbeat"
MSG_ACTION = "action"
MSG_QUERY = "query"
MSG_QUERY_RESULT = "query_result"
MSG_STATE_REPORT = "state_report"
MSG_EVENT = "event"
MSG_ERROR = "error"
MSG_BATCH = "batch"
MSG_TASK_ACK = "task_ack"

CONN_MODE_MOD_TO_BOT = "MOD_TO_BOT"
CONN_MODE_BOT_TO_MOD_WS = "BOT_TO_MOD_WS"
CONN_MODE_BOT_TO_MOD_WSS = "BOT_TO_MOD_WSS"

VALID_CONNECTION_MODES = frozenset(
    {
        CONN_MODE_MOD_TO_BOT,
        CONN_MODE_BOT_TO_MOD_WS,
        CONN_MODE_BOT_TO_MOD_WSS,
    }
)

VALID_TYPES = frozenset(
    {
        MSG_AUTH,
        MSG_AUTH_RESULT,
        MSG_HEARTBEAT,
        MSG_ACTION,
        MSG_QUERY,
        MSG_QUERY_RESULT,
        MSG_STATE_REPORT,
        MSG_EVENT,
        MSG_ERROR,
        MSG_BATCH,
        MSG_TASK_ACK,
    }
)


class ProtocolError(ValueError):
    """协议解析或校验失败。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(slots=True)
class Envelope:
    """统一 JSON 协议信封。"""

    v: int
    id: str
    dir: str
    type: str
    ts: int
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": self.v,
            "id": self.id,
            "dir": self.dir,
            "type": self.type,
            "ts": self.ts,
            "payload": self.payload,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)


def now_ms() -> int:
    return int(time.time() * 1000)


def make_envelope(
    msg_type: str,
    payload: dict[str, Any] | None = None,
    *,
    direction: str = DIR_S2C,
    msg_id: str | None = None,
    ts_ms: int | None = None,
) -> Envelope:
    if msg_type not in VALID_TYPES:
        raise ProtocolError("invalid_type", f"不支持的消息类型: {msg_type}")
    if direction not in VALID_DIRS:
        raise ProtocolError("invalid_dir", f"不支持的消息方向: {direction}")
    return Envelope(
        v=PROTOCOL_VERSION,
        id=msg_id or uuid.uuid4().hex,
        dir=direction,
        type=msg_type,
        ts=ts_ms if ts_ms is not None else now_ms(),
        payload=dict(payload or {}),
    )


def parse_envelope(raw: str | bytes) -> Envelope:
    """解析并校验客户端上行信封。"""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProtocolError("invalid_encoding", f"UTF-8 解码失败: {exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError("invalid_json", f"JSON 解析失败: {exc}") from exc

    if not isinstance(data, dict):
        raise ProtocolError("invalid_envelope", "消息信封必须为 JSON 对象")

    v = data.get("v")
    if v != PROTOCOL_VERSION:
        raise ProtocolError("unsupported_version", f"不支持的协议版本: {v!r}")

    msg_id = str(data.get("id") or "").strip()
    if not msg_id:
        raise ProtocolError("missing_id", "信封缺少非空 id")

    direction = data.get("dir", DIR_C2S)
    if direction not in VALID_DIRS:
        raise ProtocolError("invalid_dir", f"非法方向字段 dir: {direction!r}")

    msg_type = data.get("type")
    if msg_type not in VALID_TYPES:
        raise ProtocolError("invalid_type", f"未知消息类型 type: {msg_type!r}")

    ts_raw = data.get("ts")
    ts = int(ts_raw) if isinstance(ts_raw, (int, float)) else now_ms()

    payload = data.get("payload")
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ProtocolError("invalid_payload", "payload 必须为 JSON 对象")

    return Envelope(
        v=v,
        id=msg_id,
        dir=direction,
        type=msg_type,
        ts=ts,
        payload=payload,
    )


def extract_astrbot_id(payload: dict[str, Any]) -> str:
    """从 auth payload 中读取唯一事实源 astrbot_id。"""
    val = payload.get("astrbot_id")
    return val.strip() if isinstance(val, str) and val.strip() else ""


def generate_ws_token() -> str:
    """生成默认的高强度随机鉴权 Token。"""
    return secrets.token_urlsafe(24)


def validate_port(port: Any, default: int = 6199) -> tuple[int, str | None]:
    """校验端口号有效性（1024~65535）；留空或 None 时静默使用默认值。"""
    if port is None or (isinstance(port, str) and not port.strip()):
        return default, None
    try:
        if isinstance(port, bool):
            raise ValueError("bool")
        val = int(port)
    except (TypeError, ValueError):
        return default, f"端口号 {port!r} 不是有效整数，已回退默认端口 {default}"
    if not (1024 <= val <= 65535):
        return default, f"端口号 {val} 超出有效范围 (1024~65535)，已回退默认端口 {default}"
    return val, None


def verify_token(expected_token: str, provided_token: Any) -> bool:
    """恒定时间比较鉴权 Token；服务端未配置 token 时一律拒绝。"""
    expected = (expected_token or "").strip()
    if not expected:
        return False
    if not isinstance(provided_token, str):
        return False
    provided = provided_token.strip()
    if not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


def check_protocol_range(payload: dict[str, Any]) -> tuple[bool, str]:
    """校验模组声明的协议版本范围是否兼容 v1。"""
    p_min = payload.get("protocol_min", PROTOCOL_VERSION)
    p_max = payload.get("protocol_max", PROTOCOL_VERSION)
    try:
        p_min_i = int(p_min)
        p_max_i = int(p_max)
    except (TypeError, ValueError):
        return False, "protocol_min/protocol_max 必须为整数"
    if p_min_i > p_max_i:
        return False, f"无效的协议范围: [{p_min_i}, {p_max_i}]"
    if not (p_min_i <= PROTOCOL_VERSION <= p_max_i):
        return False, f"协议版本不兼容，需要包含 v{PROTOCOL_VERSION}，收到 [{p_min_i}, {p_max_i}]"
    return True, ""


def build_auth_result(
    *,
    ok: bool,
    astrbot_id: str = "",
    error: str = "",
    server_tick_ms: int = 50,
    plugin_policy: dict[str, Any] | None = None,
) -> Envelope:
    payload: dict[str, Any] = {
        "ok": ok,
        "protocol": PROTOCOL_VERSION,
        "server_tick_ms": server_tick_ms,
    }
    if astrbot_id:
        payload["astrbot_id"] = astrbot_id
    if plugin_policy is not None and ok:
        payload["plugin_policy"] = dict(plugin_policy)
    if error:
        payload["error"] = error
    return make_envelope(MSG_AUTH_RESULT, payload, direction=DIR_S2C)


def build_error(code: str, message: str, *, fatal: bool = False) -> Envelope:
    return make_envelope(
        MSG_ERROR,
        {"code": code, "message": message, "fatal": fatal},
        direction=DIR_S2C,
    )


def build_task_ack(task_id: str) -> Envelope:
    """构造 s2c 独立 task_ack 回执信封。"""
    return make_envelope(
        MSG_TASK_ACK,
        {"task_id": str(task_id).strip()},
        direction=DIR_S2C,
    )


def normalize_connection_mode(raw: Any) -> str:
    """规范化插件侧假人连接模式（三模式镜像：MOD_TO_BOT / BOT_TO_MOD_WS / BOT_TO_MOD_WSS）。"""
    val = str(raw or "").strip().upper()
    if val in VALID_CONNECTION_MODES:
        return val
    # 兼容误填模组侧正向模式名
    if val in ("MOD_TO_BOT_WS", "MOD_TO_BOT_WSS"):
        return CONN_MODE_MOD_TO_BOT
    return CONN_MODE_MOD_TO_BOT


def is_reverse_connection_mode(mode: Any) -> bool:
    return normalize_connection_mode(mode) in (
        CONN_MODE_BOT_TO_MOD_WS,
        CONN_MODE_BOT_TO_MOD_WSS,
    )


def normalize_ws_path(raw: Any, default: str = "/") -> tuple[str, str | None]:
    """规范化 WebSocket 服务端监听路径，默认 '/'。"""
    if raw is None:
        return default, None
    s = str(raw).strip()
    if not s:
        return default, None
    if any(ch in s for ch in ("?", "#", " ", "\t", "\r", "\n")):
        return default, f"WS 路径 {s!r} 不能包含空白、'?' 或 '#'"
    if ".." in s:
        return default, f"WS 路径 {s!r} 不能包含 '..'"
    if not s.startswith("/"):
        s = "/" + s
    while "//" in s:
        s = s.replace("//", "/")
    if len(s) > 1 and s.endswith("/"):
        s = s.rstrip("/")
    return s, None


_FORBIDDEN_CONNECT_HOSTS = frozenset({"0.0.0.0", "::", "[::]", ""})
_SENSITIVE_QUERY_KEYS = frozenset({"token", "server_token", "bot_token", "auth", "authorization", "key"})


def redact_url(url: str) -> str:
    """对 URL 做日志脱敏：移除 userinfo 与查询参数。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        return urlunsplit((parsed.scheme, netloc, parsed.path or "/", "", ""))
    except Exception:
        return "<invalid-url>"


def validate_mod_ws_url(url: Any, mode: str) -> tuple[str, str | None]:
    """校验反向连接（BOT_TO_MOD_WS / BOT_TO_MOD_WSS）的目标 MC 桥接地址。"""
    norm_mode = normalize_connection_mode(mode)
    raw = str(url or "").strip()
    if not raw:
        return "", "反向连接地址不能为空"

    try:
        parsed = urlsplit(raw)
    except Exception as exc:
        return "", f"反向连接地址格式无效: {exc}"

    scheme = (parsed.scheme or "").lower()
    expected_scheme = "wss" if norm_mode == CONN_MODE_BOT_TO_MOD_WSS else "ws"
    if scheme != expected_scheme:
        return "", f"{norm_mode} 模式要求地址以 {expected_scheme}:// 开头（当前为 {scheme or '无协议头'}）"

    if parsed.username or parsed.password:
        return "", "连接地址禁止包含用户名或密码凭证，请使用独立的 Server Token"

    host = (parsed.hostname or "").strip().lower()
    if host in _FORBIDDEN_CONNECT_HOSTS:
        return "", f"连接目标主机不能为 {host or '空'}（0.0.0.0 不能作为连接目标）"

    try:
        port = parsed.port
    except ValueError:
        return "", "连接地址端口号无效"
    if port is not None and not (1 <= port <= 65535):
        return "", f"连接地址端口 {port} 超出有效范围 (1~65535)"

    if parsed.query:
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True):
            if key.strip().lower() in _SENSITIVE_QUERY_KEYS:
                return "", "禁止将 Token 放入 URL 查询参数中，请填写到 Server Token 字段"

    if parsed.fragment:
        return "", "连接地址不能包含 '#' 片段"

    return raw, None


DEFAULT_MOD_WS_PATH = "/avatar"


def normalize_mod_path(raw: Any, default: str = DEFAULT_MOD_WS_PATH) -> tuple[str, str | None]:
    """规范化 B2M 路径前缀（默认 /avatar）。"""
    if raw is None:
        return default, None
    s = str(raw).strip()
    if not s:
        return default, None
    return normalize_ws_path(s, default=default)


def build_mod_ws_url(
    mode: str,
    address: Any,
    path: Any = DEFAULT_MOD_WS_PATH,
    player_id: Any = "",
) -> tuple[str, str | None]:
    """根据连接模式、服务地址、路径前缀与目标 player_id 组装完整的 B2M WebSocket URL。"""
    norm_mode = normalize_connection_mode(mode)
    scheme = "wss" if norm_mode == CONN_MODE_BOT_TO_MOD_WSS else "ws"

    raw_addr = str(address or "").strip()
    if not raw_addr:
        return "", "对端 MC 服务地址不能为空（例如 127.0.0.1:6200 或 mc.example.org）"

    # 兼容用户习惯性带入 ws:// 或 wss:// 前缀
    if raw_addr.lower().startswith("ws://"):
        raw_addr = raw_addr[5:].strip()
    elif raw_addr.lower().startswith("wss://"):
        raw_addr = raw_addr[6:].strip()
    elif "://" in raw_addr:
        return "", "对端 MC 服务地址无需填写 http:// 等非 WS 协议头，直接填 主机:端口 或 域名"

    raw_addr = raw_addr.rstrip("/")
    if "/" in raw_addr:
        return "", "服务地址仅填写 主机:端口 或 域名，路径请填在「路径前缀」字段"

    norm_path, path_err = normalize_mod_path(path, default=DEFAULT_MOD_WS_PATH)
    if path_err:
        return "", path_err

    pid = str(player_id or "").strip().strip("/")
    if not pid:
        return "", "目标假人 player_id 不能为空"
    if any(ch in pid for ch in ("/", "?", "#", " ", "\t", "\r", "\n")) or ".." in pid:
        return "", f"目标假人 player_id {pid!r} 不能包含 '/', '?', '#', '..' 或空白字符"

    full_path = f"/{pid}" if norm_path == "/" else f"{norm_path}/{pid}"
    assembled = f"{scheme}://{raw_addr}{full_path}"
    return validate_mod_ws_url(assembled, norm_mode)


def split_mod_ws_url(url: Any) -> tuple[str, str, str]:
    """将旧版完整 mod_ws_url 拆解为 (address, path_prefix, player_id)，便于旧配置平滑迁移。"""
    raw = str(url or "").strip()
    if not raw:
        return "", DEFAULT_MOD_WS_PATH, ""
    try:
        parsed = urlsplit(raw)
        host = parsed.hostname or ""
        if not host:
            return "", DEFAULT_MOD_WS_PATH, ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        addr = f"{host}:{parsed.port}" if parsed.port else host
        segs = [seg for seg in (parsed.path or "").split("/") if seg]
        if not segs:
            return addr, DEFAULT_MOD_WS_PATH, ""
        pid = segs[-1]
        prefix = "/" + "/".join(segs[:-1]) if len(segs) > 1 else "/"
        return addr, prefix, pid
    except Exception:
        return "", DEFAULT_MOD_WS_PATH, ""
