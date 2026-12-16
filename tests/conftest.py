"""pytest 公共夹具：全部离线，不访问网络、不依赖真实 LLM。

夹具的分层与生产装配一致：
    data_root  —— 租户数据根目录（每租户一个 sqlite 文件）
    registry   —— 多版本工具目录（无状态持久化，避免用例间互相污染）
    profile    —— 能力面（白名单 + 钉版），决定“能看到哪些工具”
    ctx        —— 可信上下文（租户/角色/权限），决定“数据范围与能否调用”
    snapshot   —— 由 profile ∧ ctx 裁剪出的模型视图
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Coroutine

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# 把项目根目录加入 sys.path，使 pytest 在任意目录下运行都能 import 到 tool_runtime 等包
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from tools import DEFAULT_PROFILES, DEFAULT_TENANT_ID, build_default_registry  # noqa: E402
from tools.database import tenant_db_path  # noqa: E402
from tools.seed import ensure_database  # noqa: E402
from tool_runtime.capability import CapabilityProfile  # noqa: E402
from tool_runtime.context import ToolContext  # noqa: E402
from tool_runtime.models import ToolSnapshot  # noqa: E402
from tool_runtime.policy import PolicyConfig, ToolPolicy  # noqa: E402
from tool_runtime.registry import ToolRegistry  # noqa: E402
from tool_runtime.runtime import ToolRuntime  # noqa: E402

TEST_TENANT_ID = DEFAULT_TENANT_ID


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    """同步执行协程并返回结果。

    参数:
        coro: 待执行的协程对象。

    返回:
        协程的返回值。

    说明:
        每个用例自建事件循环（asyncio.run），避免引入 pytest-asyncio 依赖。
    """
    return asyncio.run(coro)


def profile_of(*pairs: tuple[str, str], name: str = "test") -> CapabilityProfile:
    """用 (工具名, 版本) 对构造一个临时能力面。

    参数:
        *pairs: 形如 ``("demo_slow", "1")`` 的钉版对。
        name: 能力面名称，仅用于日志与快照 id 归因。

    返回:
        CapabilityProfile；用例注册自定义 Handler 后用它精确控制可见范围。

    说明:
        测试不依赖 DEFAULT_PROFILES：动态注册的工具只有显式列进来才会进快照，
        这正好也验证了“注册 ≠ 可见”这条不变量。
    """
    return CapabilityProfile(name=name, tools=dict(pairs))


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    """提供租户数据根目录，并按默认租户建好其 sqlite 库。"""
    root = tmp_path / "tenants"
    ensure_database(tenant_db_path(root, TEST_TENANT_ID))
    return root


@pytest.fixture
def registry(data_root: Path) -> ToolRegistry:
    """提供装好 4 个工具版本（含同名多版本）的注册表。"""
    return build_default_registry(data_root=data_root)


@pytest.fixture
def runtime(registry: ToolRegistry) -> ToolRuntime:
    """提供默认策略的执行器；max_result_chars=4000，便于断言完整结果内容。"""
    return ToolRuntime(registry=registry, policy=ToolPolicy(), max_result_chars=4000)


@pytest.fixture
def ctx() -> ToolContext:
    """提供客服视角的可信上下文：租户 demo-tenant、天气与数据库读权限。"""
    return ToolContext(
        session_id="test",
        user_id="tester",
        tenant_id=TEST_TENANT_ID,
        role="customer_service",
        profile_name="customer_service",
        permissions=frozenset({"tool.weather.read", "tool.db.read"}),
    )


@pytest.fixture
def profile() -> CapabilityProfile:
    """提供客服能力面：weather 1.0.0 + db_query 1.0.0（看不到运维工具）。"""
    return DEFAULT_PROFILES["customer_service"]


@pytest.fixture
def snapshot(registry: ToolRegistry, profile: CapabilityProfile, ctx: ToolContext) -> ToolSnapshot:
    """提供客服视角的快照（两个可见工具），供只读断言与执行用例使用。"""
    return registry.build_snapshot(profile=profile, ctx=ctx)


@pytest.fixture
def strict_policy() -> ToolPolicy:
    """提供不允许高风险工具的严格策略（用于验证审批拦截路径）。"""
    return ToolPolicy(PolicyConfig(allow_high_risk=False))
