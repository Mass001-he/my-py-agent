"""MCP 远端工具名 → 本地工具名映射。

背景:
    LLM function calling 的 name 只允许 ``[a-zA-Z0-9_-]`` 且最长 64 字符，
    而 MCP server 的工具名可能包含点号、斜杠、空格、中文或超长。
    映射必须满足：合法、确定性（同输入同输出）、跨 server 可区分、可逆（原始名保留在 ToolSource）。
"""

from __future__ import annotations

import hashlib
import re

from tool_runtime.models import TOOL_NAME_PATTERN

_INVALID_CHARS = re.compile(r"[^A-Za-z0-9_-]")
MAX_NAME_LENGTH = 64


def _sanitize(value: str) -> str:
    """把任意字符串清洗为只含允许字符的片段（空串保持为空，由调用方兜底）。"""
    return _INVALID_CHARS.sub("_", str(value))


def map_tool_name(server_id: str, remote_name: str) -> str:
    """把 (server_id, remote_name) 映射为符合 TOOL_NAME_PATTERN 的本地工具名。

    参数:
        server_id: MCP server 标识（宿主配置，非远端提供）。
        remote_name: 远端工具原名（不可信输入）。

    返回:
        ``mcp_<server>_<tool>`` 形式的合法工具名；
        清洗后超长或仍非法时，截断并附带 8 位哈希后缀保证唯一性与合法性。

    说明:
        仅做名称映射，不做来源/冲突校验；冲突检测由 Host 结合 Registry 完成。
    """
    sanitized_server = _sanitize(server_id) or "server"
    sanitized_tool = _sanitize(remote_name) or "tool"
    base = f"mcp_{sanitized_server}_{sanitized_tool}"
    if len(base) <= MAX_NAME_LENGTH and TOOL_NAME_PATTERN.match(base):
        return base

    digest = hashlib.sha256(f"{server_id}:{remote_name}".encode("utf-8")).hexdigest()[:8]
    prefix = f"mcp_{sanitized_server[:16]}_"
    room = max(1, MAX_NAME_LENGTH - len(prefix) - len(digest) - 1)
    tail = sanitized_tool[:room].rstrip("_") or "tool"
    candidate = f"{prefix}{tail}_{digest}"
    if TOOL_NAME_PATTERN.match(candidate):
        return candidate[:MAX_NAME_LENGTH]
    # 极端兜底：保证一定满足 function name 约束
    return f"mcp_{digest}"
