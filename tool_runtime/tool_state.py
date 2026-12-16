"""工具启停与发布状态的持久化存储（JSON 文件）。

为什么需要它：
    enabled / release_status 是运维在运行期做的决定，如果只存在内存里，
    一次重启就把“我刚刚下线了那个工具”抹掉，这在生产上等于没有下线能力。

粒度设计（两级，缺一不可）：
    families  —— 工具族（按 name），用于“整个工具连同所有版本一起停掉”
    versions  —— 具体版本（name@version），用于“只摘掉某个灰度版本”或退役

存储只负责读写与格式校验，不判断业务语义；合并与生效由 ToolRegistry 完成。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .models import ToolReleaseStatus


@dataclass(frozen=True)
class FamilyState:
    """工具族的运行期状态（作用于该名字下的所有版本）。"""

    enabled: bool = True
    reason: str = ""


@dataclass(frozen=True)
class VersionState:
    """单个版本的状态：启停 + 发布状态。"""

    enabled: bool = True
    reason: str = ""
    status: ToolReleaseStatus = ToolReleaseStatus.ACTIVE


def version_key(name: str, version: str) -> str:
    """把（工具名, 版本）压成持久化用的字符串键。

    参数:
        name: 工具名。
        version: 版本号。

    返回:
        ``name@version`` 形式的键（与 v2 示例的写法一致，便于人读日志与配置）。
    """
    return f"{name}@{version}"


class ToolStateStore:
    """把启停/发布状态落到一个 JSON 文件（原子写，避免半截文件）。"""

    def __init__(self, path: str | Path) -> None:
        """记录状态文件路径（不立即读写）。"""
        self.path = Path(path)

    def load_families(self) -> dict[str, FamilyState]:
        """读取工具族状态。

        返回:
            名字到 FamilyState 的映射；文件不存在或格式异常时返回空 dict
            （宁可退回默认“启用”，也不要因为状态文件损坏而让整个服务起不来）。
        """
        raw = self._load()
        result: dict[str, FamilyState] = {}
        for name, item in (raw.get("families") or {}).items():
            if not isinstance(item, Mapping):
                continue
            result[str(name)] = FamilyState(
                enabled=bool(item.get("enabled", True)),
                reason=str(item.get("reason", "")),
            )
        return result

    def load_versions(self) -> dict[str, VersionState]:
        """读取版本状态，键为 ``name@version``。

        返回:
            键到 VersionState 的映射；无法识别的 status 回退为 ACTIVE。
        """
        raw = self._load()
        result: dict[str, VersionState] = {}
        for key, item in (raw.get("versions") or {}).items():
            if not isinstance(item, Mapping):
                continue
            result[str(key)] = VersionState(
                enabled=bool(item.get("enabled", True)),
                reason=str(item.get("reason", "")),
                status=_parse_status(item.get("status")),
            )
        return result

    def write(self, families: Mapping[str, FamilyState], versions: Mapping[str, VersionState]) -> None:
        """全量覆盖写入状态（原子替换：先写临时文件再 rename）。"""
        payload = {
            "families": {name: {"enabled": state.enabled, "reason": state.reason} for name, state in families.items()},
            "versions": {
                key: {"enabled": state.enabled, "reason": state.reason, "status": state.status.value}
                for key, state in versions.items()
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 同目录临时文件 + os.replace：Windows 上也能保证替换的原子性
        handle, temp_name = tempfile.mkstemp(prefix=".tool_state_", dir=str(self.path.parent))
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(temp_name, self.path)
        except BaseException:
            # 写失败必须清理临时文件，否则下次启动会留下垃圾
            Path(temp_name).unlink(missing_ok=True)
            raise

    def _load(self) -> dict[str, Any]:
        """读取并解析 JSON；任何异常都退化为空结构。"""
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}


def _parse_status(raw: Any) -> ToolReleaseStatus:
    """把配置里的字符串解析成发布状态，非法值回退 ACTIVE。"""
    try:
        return ToolReleaseStatus(str(raw))
    except ValueError:
        return ToolReleaseStatus.ACTIVE
