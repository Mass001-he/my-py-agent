"""结构化日志：JSON Lines，一行一个事件，便于 grep / jq / 采集。

安全约束：
    - 绝不记录 API Key、密码等敏感值
    - 参数只记录键名与长度，敏感键打码，不落完整业务数据
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .errors import jsonable

LOGGER_NAME = "tool_runtime"

SENSITIVE_KEYWORDS = ("password", "passwd", "secret", "token", "api_key", "apikey", "authorization", "credential")


def mask_value(key: str, value: Any) -> Any:
    """按字段名判断是否需要打码，返回打码后的值。

    参数:
        key: 字段名（如 password / api_key / city）。
        value: 字段原值。

    返回:
        敏感字段名返回 ``"***"``，其余原样返回。用于任何“可能落盘”的场景。
    """
    lowered = str(key).lower()
    if any(word in lowered for word in SENSITIVE_KEYWORDS):
        return "***"
    return value


def summarize_arguments(arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    """把工具参数压成“日志安全摘要”：只留键名与长度。

    参数:
        arguments: 原始参数 dict，可能为 None（参数解析失败时）。

    返回:
        ``{"keys": [...], "lengths": {字段: 长度或 "***"}}``；
        不落具体值，避免城市名、SQL、手机号等业务数据进日志。
    """
    if not arguments:
        return {"keys": [], "lengths": {}}
    lengths: dict[str, Any] = {}
    for key, value in arguments.items():
        if any(word in str(key).lower() for word in SENSITIVE_KEYWORDS):
            # 敏感字段连长度都不保留，直接打码
            lengths[str(key)] = "***"
        else:
            # 有 __len__ 的（str/list/dict）记长度，没有的（int/float）记 1 占位
            lengths[str(key)] = len(value) if hasattr(value, "__len__") else 1
    return {"keys": sorted(str(k) for k in arguments), "lengths": lengths}


class JsonLineFormatter(logging.Formatter):
    """把 LogRecord 格式化为一行 JSON（JSON Lines）。"""

    def format(self, record: logging.LogRecord) -> str:
        """序列化一条日志记录。

        参数:
            record: 标准 LogRecord；约定通过 extra 传入 ``event`` 与 ``fields``。

        返回:
            单行 JSON 字符串，固定包含 ts / level / event，并展开 fields 中的业务字段。
        """
        payload: dict[str, Any] = {
            # 统一用 UTC + 毫秒，跨机器/跨时区可对齐
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            # 没有显式 event 时退回普通消息，保证任何日志至少可读
            "event": getattr(record, "event", record.getMessage()),
        }
        # fields 里的值可能是 pydantic/集合，先经 jsonable 降级再合并
        payload.update(jsonable(getattr(record, "fields", {})))
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(log_file: str | Path | None = None, level: str = "INFO") -> logging.Logger:
    """初始化 tool_runtime 专属 logger（幂等，重复调用会先清空旧 handler）。

    参数:
        log_file: 日志文件路径；传入 None 则只输出到控制台。
        level: logger 级别字符串（DEBUG / INFO / WARNING / ERROR）。

    返回:
        已配置好的 logger：文件 handler 记 DEBUG 及以上，控制台只记 ERROR 及以上
        （避免结构化日志沫没 CLI 演示输出）。
    """
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(level.upper())
    # 关闭向上传播，避免被根 logger 重复输出一套
    logger.propagate = False
    for handler in list(logger.handlers):
        # 先移除再关闭，否则 Windows 上文件可能被占用无法重开
        logger.removeHandler(handler)
        handler.close()

    formatter = JsonLineFormatter()

    if log_file is not None:
        path = Path(log_file)
        # 首次运行自动创建 logs/ 目录
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.DEBUG)
        logger.addHandler(file_handler)

    # 控制台只报 ERROR，避免结构化日志淹没 CLI 演示输出；完整调用日志看文件
    console_handler = logging.StreamHandler(stream=sys.stderr)
    console_handler.setFormatter(formatter)
    console_handler.setLevel(logging.ERROR)
    logger.addHandler(console_handler)
    return logger


def get_logger() -> logging.Logger:
    """获取全局共享的 tool_runtime logger（不修改任何配置）。"""
    return logging.getLogger(LOGGER_NAME)


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    """记录一条结构化事件（JSON Lines 的推荐写法）。

    参数:
        logger: 目标 logger，通常是 setup_logging() 的返回值。
        event: 事件名，如 tool.call / snapshot.build / tool.disable。
        level: 日志级别，默认 INFO；失败类事件可传 WARNING。
        **fields: 附加的业务字段（trace_id / tool / duration_ms 等）。

    说明:
        通过 extra 传递而不是拼字符串，保证 JSON formatter 能保留结构。
    """
    logger.log(level, event, extra={"event": event, "fields": fields})
