"""Read-only MCP tool definitions and handlers for wechat-mcp."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import db


@dataclass
class ToolContext:
    conn: Any
    key_id: str
    scopes: list[str]
    now: int


class ToolError(Exception):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(code)


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


_DAY = {"type": "string", "description": "日期，格式 YYYY-MM-DD"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "chat_whoami",
        "title": "确认接入范围与脱敏状态",
        "description": "返回当前只读 Key 的权限、云端微信与 QQ 聊天会话/消息总量、覆盖起止日期与当前脱敏档位。同一只读 Key 默认可同时访问微信与 QQ（qq: 前缀）聊天记录。",
        "inputSchema": _schema({}),
    },
    {
        "name": "chat_overview",
        "title": "聊天库总览（微信 + QQ）",
        "description": "返回全量微信/QQ 私聊与群聊总量、按来源汇总（by_source）、语音与转文字条数、分类汇总以及消息量 Top 10 会话。",
        "inputSchema": _schema({}),
    },
    {
        "name": "chat_list_sessions",
        "title": "列出联系人与群聊会话（微信 + QQ）",
        "description": "按消息量或最近活跃时间列出已同步的微信与 QQ 会话，支持按来源(wechat/qq)、类型与关键词筛选。",
        "inputSchema": _schema({
            "source": {"type": "string", "enum": ["wechat", "qq", ""], "description": "留空返回微信+QQ全部会话"},
            "kind": {"type": "string", "enum": ["私聊", "群聊", "公众号", "其他", ""]},
            "keyword": {"type": "string", "description": "备注/昵称/wxid/qq号 关键词"},
            "sort_by": {"type": "string", "enum": ["msg_count", "last_ts"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
            "offset": {"type": "integer", "minimum": 0},
        }),
    },
    {
        "name": "chat_timeline",
        "title": "年度或月度聊天主线时间线",
        "description": "统计每年或每月和谁聊得最多（返回各周期总量与 Top N 会话）。",
        "inputSchema": _schema({
            "granularity": {"type": "string", "enum": ["year", "month"]},
            "kind": {"type": "string", "description": "默认 私聊；传空字符串查全部"},
            "from": _DAY,
            "to": _DAY,
            "top_n": {"type": "integer", "minimum": 1, "maximum": 10},
        }),
    },
    {
        "name": "chat_stats",
        "title": "单会话或全局统计分析",
        "description": "返回总量、我方占比、活跃天数、语音数、深夜(23–03点)占比、24 小时分布与月度曲线。",
        "inputSchema": _schema({
            "session_id": {"type": "string", "description": "留空则统计全库"},
            "from": _DAY,
            "to": _DAY,
        }),
    },
    {
        "name": "chat_search",
        "title": "关键词搜索聊天记录",
        "description": "基于本地预分词 FTS5 + 子串兜底搜索正文与语音转文字结果，默认最多 30 条（上限 100）。",
        "inputSchema": _schema({
            "keyword": {"type": "string", "description": "搜索词，最长 64 字"},
            "session_id": {"type": "string"},
            "from": _DAY,
            "to": _DAY,
            "is_send": {"type": "integer", "enum": [0, 1], "description": "1=仅我方，0=仅对方"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "offset": {"type": "integer", "minimum": 0},
        }, ["keyword"]),
    },
    {
        "name": "chat_messages",
        "title": "分页查看会话消息",
        "description": "按时间范围分页读取指定会话的脱敏消息与语音转文字（单次最多 100 条）。",
        "inputSchema": _schema({
            "session_id": {"type": "string"},
            "from": _DAY,
            "to": _DAY,
            "order": {"type": "string", "enum": ["asc", "desc"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "offset": {"type": "integer", "minimum": 0},
        }, ["session_id"]),
    },
    {
        "name": "chat_context",
        "title": "查看某条消息上下文",
        "description": "根据 session_id 与 msg_uid 返回前后各 window 条消息（最大 40）。",
        "inputSchema": _schema({
            "session_id": {"type": "string"},
            "msg_uid": {"type": "string"},
            "window": {"type": "integer", "minimum": 1, "maximum": 40},
        }, ["session_id", "msg_uid"]),
    },
]


def definitions() -> list[dict[str, Any]]:
    return [{"name": t["name"], "title": t["title"], "description": t["description"], "inputSchema": t["inputSchema"]} for t in TOOLS]


def _s(args: dict[str, Any], key: str, default: str = "", max_len: int = 128) -> str:
    val = args.get(key)
    if val is None:
        return default
    return str(val).strip()[:max_len]


def _i(args: dict[str, Any], key: str, default: int) -> int:
    val = args.get(key)
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        raise ToolError("bad_arguments", f"{key} 必须是整数")


def call(name: str, arguments: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    if "read" not in ctx.scopes:
        raise ToolError("insufficient_scope", "当前 Key 缺少 read 权限")
    if not isinstance(arguments, dict):
        raise ToolError("bad_arguments", "arguments 必须是对象")
    try:
        if name == "chat_whoami":
            ov = db.overview(ctx.conn)
            return {
                "server": "wechat-mcp",
                "key_id": ctx.key_id,
                "scopes": ctx.scopes,
                "sessions": ov["sessions"],
                "messages": ov["messages"],
                "first_day": ov["first_day"],
                "last_day": ov["last_day"],
                "redaction_level": ov["redaction_level"],
            }
        if name == "chat_overview":
            return db.overview(ctx.conn)
        if name == "chat_list_sessions":
            return db.list_sessions(
                ctx.conn,
                source=_s(arguments, "source", "", 16),
                kind=_s(arguments, "kind", "", 16),
                keyword=_s(arguments, "keyword", "", 64),
                sort_by=_s(arguments, "sort_by", "msg_count", 16),
                limit=_i(arguments, "limit", 50),
                offset=_i(arguments, "offset", 0),
            )
        if name == "chat_timeline":
            return db.timeline(
                ctx.conn,
                granularity=_s(arguments, "granularity", "year", 16),
                kind=_s(arguments, "kind", "私聊", 16) if "kind" in arguments else "私聊",
                from_day=_s(arguments, "from", "", 10),
                to_day=_s(arguments, "to", "", 10),
                top_n=_i(arguments, "top_n", 5),
            )
        if name == "chat_stats":
            return db.stats(
                ctx.conn,
                session_id=_s(arguments, "session_id", "", 128),
                from_day=_s(arguments, "from", "", 10),
                to_day=_s(arguments, "to", "", 10),
            )
        if name == "chat_search":
            is_send_raw = arguments.get("is_send")
            is_send = int(is_send_raw) if is_send_raw in (0, 1) else None
            return db.search_messages(
                ctx.conn,
                keyword=_s(arguments, "keyword", "", 64),
                session_id=_s(arguments, "session_id", "", 128),
                from_day=_s(arguments, "from", "", 10),
                to_day=_s(arguments, "to", "", 10),
                is_send=is_send,
                limit=_i(arguments, "limit", 30),
                offset=_i(arguments, "offset", 0),
            )
        if name == "chat_messages":
            return db.get_messages(
                ctx.conn,
                session_id=_s(arguments, "session_id", "", 128),
                from_day=_s(arguments, "from", "", 10),
                to_day=_s(arguments, "to", "", 10),
                order=_s(arguments, "order", "desc", 8),
                limit=_i(arguments, "limit", 50),
                offset=_i(arguments, "offset", 0),
            )
        if name == "chat_context":
            return db.get_context(
                ctx.conn,
                session_id=_s(arguments, "session_id", "", 128),
                msg_uid=_s(arguments, "msg_uid", "", 96),
                window=_i(arguments, "window", 10),
            )
    except db.StoreError as exc:
        raise ToolError(exc.code, exc.message) from exc
    raise ToolError("unknown_tool", f"未知工具: {name}")
