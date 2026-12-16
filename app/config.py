"""应用配置：统一从 .env / 环境变量读取，缺关键项时给出可操作提示（绝不回显密钥值）。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _env(key: str, default: str = "") -> str:
    """读取字符串型环境变量。

    参数:
        key: 环境变量名。
        default: 未设置（或为空）时的兜底值。

    返回:
        去除首尾空白的字符串；未设置时返回 default。
    """
    return (os.getenv(key) or default).strip()


def _env_float(key: str, default: float) -> float:
    """读取浮点型环境变量（解析失败时静默回退默认值）。

    参数:
        key: 环境变量名。
        default: 未设置或解析失败时的兜底值。

    返回:
        float 值。
    """
    raw = _env(key)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        # 配置写错不应导致启动失败，回退默认值即可
        return default


def _env_bool(key: str, default: bool = False) -> bool:
    """读取布尔型环境变量（1/true/yes/on 视为真，其余为假）。

    参数:
        key: 环境变量名。
        default: 未设置时的兜底值。

    返回:
        bool 值。
    """
    raw = _env(key).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_csv(key: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """读取逗号分隔的字符串列表环境变量（自动去空白与空项）。

    参数:
        key: 环境变量名。
        default: 未设置时的兜底元组。

    返回:
        字符串元组，如 ``"a, b"`` -> ``("a", "b")``。
    """
    raw = _env(key)
    if not raw:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


@dataclass(frozen=True)
class Settings:
    """运行时配置。所有字段都有兜底值，只有 api_key 在真实调用时强制必需。

    多租户相关字段的定位：
        tenant_id / role —— 本次进程扮演的“谁”，只能来自配置，绝不来自模型；
        tool_profile     —— 显式指定能力面；留空则按 tenant + role 自动解析；
        tenant_data_root —— 各租户数据（含 sqlite 库）的根目录。
    """

    app_name: str = "agent-tool-runtime"
    app_version: str = "0.1.0"
    environment: str = "development"
    log_level: str = "INFO"
    debug: bool = False

    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"

    request_timeout_s: float = 60.0
    max_tokens: int = 4096
    max_turns: int = 6
    max_result_chars: int = 4000

    # 多租户身份与能力面
    tenant_id: str = "demo-tenant"
    role: str = "ops"
    # 留空表示“按 tenant + role 从租户策略解析”，非空则直接按名取能力面
    tool_profile: str = ""

    # 数据与日志
    tenant_data_root: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "tenants")
    tool_state_file: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "tool_state.json")
    log_file: Path = field(default_factory=lambda: PROJECT_ROOT / "logs" / "agent.log")

    # 权限默认给全，便于演示；真实环境应由服务端按身份下发
    permissions: frozenset[str] = frozenset({"tool.weather.read", "tool.db.read", "tool.ops.read"})
    allow_high_risk: bool = False
    # 启动即停用的工具族（按 name，作用于该工具的所有版本）
    disabled_tool_names: tuple[str, ...] = ()

    @property
    def llm_provider(self) -> str:
        """当前 LLM 供应商标识（仅用于展示，实际客户端由 create_llm_client 决定）。"""
        return _env("LLM_PROVIDER", "deepseek")

    def require_api_key(self) -> str:
        """取 API Key，缺失时抛出可操作提示（不回显任何密钥片段）。

        返回:
            DEEPSEEK_API_KEY 的值。

        异常:
            RuntimeError: 未配置密钥；提示可用 --offline 跑离线闭环。
        """
        if not self.deepseek_api_key:
            raise RuntimeError(
                "缺少 DEEPSEEK_API_KEY：请在 .env 中配置，或使用 --offline 以 Fake LLM 运行离线闭环"
            )
        return self.deepseek_api_key


def load_settings(dotenv_path: str | Path | None = None) -> Settings:
    """加载 .env 并组装 Settings。

    参数:
        dotenv_path: .env 路径；传 None 时使用项目根目录下的 .env。

    返回:
        填好的不可变 Settings；任何项缺失都用默认值兜底。

    说明:
        ``override=False``：已存在的进程环境变量优先于 .env，便于 CI/容器注入覆盖。
    """
    path = Path(dotenv_path) if dotenv_path else PROJECT_ROOT / ".env"
    if path.exists():
        load_dotenv(path, override=False)

    return Settings(
        app_name=_env("APP_NAME", "agent-tool-runtime"),
        app_version=_env("APP_VERSION", "0.1.0"),
        environment=_env("ENVIRONMENT", "development"),
        log_level=_env("LOG_LEVEL", "INFO"),
        debug=_env_bool("DEBUG", False),
        deepseek_api_key=_env("DEEPSEEK_API_KEY"),
        deepseek_base_url=_env("DEEPSEEK_BASE_URL", "https://api.deepseek.com"),
        deepseek_model=_env("DEEPSEEK_MODEL", "deepseek-chat"),
        request_timeout_s=_env_float("REQUEST_TIMEOUT", 60.0),
        max_tokens=int(_env_float("MAX_TOKENS_DEFAULT", 4096)),
        max_turns=int(_env_float("MAX_TURNS", 6)),
        max_result_chars=int(_env_float("MAX_RESULT_CHARS", 4000)),
        tenant_id=_env("TENANT_ID", "demo-tenant"),
        role=_env("TENANT_ROLE", "ops"),
        tool_profile=_env("TOOL_PROFILE", ""),
        tenant_data_root=Path(_env("TENANT_DATA_ROOT", str(PROJECT_ROOT / "data" / "tenants"))),
        tool_state_file=Path(_env("TOOL_STATE_FILE", str(PROJECT_ROOT / "data" / "tool_state.json"))),
        log_file=Path(_env("LOG_FILE", str(PROJECT_ROOT / "logs" / "agent.log"))),
        permissions=frozenset(_env_csv("TOOL_PERMISSIONS", ("tool.weather.read", "tool.db.read", "tool.ops.read"))),
        allow_high_risk=_env_bool("TOOL_ALLOW_HIGH_RISK", False),
        disabled_tool_names=_env_csv("TOOL_DISABLE", ()),
    )
