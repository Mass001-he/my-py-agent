"""契约层测试：证明"工具实现不会暴露给模型"，以及能力面白名单真的生效。"""

from __future__ import annotations

import json
from typing import Any

from tools import DEFAULT_PROFILES
from tool_runtime.context import ToolContext
from tool_runtime.models import ToolSnapshot
from tool_runtime.registry import ToolRegistry

WEATHER = "weather_get_weather"


def _assert_no_callable(node: Any, path: str = "$") -> None:
    """递归断言结构里不含任何可调用对象（函数 / handler）。

    参数:
        node: 待检查的任意嵌套结构。
        path: 当前位置，仅在断言失败时用于定位"漏点"。

    说明:
        模型可见结构一旦出现可调用对象，说明工具实现泄漏到了契约层。
    """
    assert not callable(node), f"{path} 是可调用对象，说明实现泄漏进了模型可见结构"
    if isinstance(node, dict):
        for key, value in node.items():
            _assert_no_callable(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _assert_no_callable(value, f"{path}[{index}]")


def test_public_tools_only_contain_contract(snapshot: ToolSnapshot) -> None:
    """下发给模型的工具只能有 type/function/name/description/parameters 这些契约字段。"""
    tools = snapshot.public_tools()

    # 客服能力面两个工具按名排序下发，顺序稳定便于断言
    assert len(tools) == 2
    assert [tool["function"]["name"] for tool in tools] == ["db_query", WEATHER]

    for tool in tools:
        # 字段白名单：多一个字段就多一个潜在的泄漏入口
        assert set(tool) == {"type", "function"}
        assert set(tool["function"]) == {"name", "description", "parameters"}
        assert tool["function"]["parameters"]["type"] == "object"
        assert tool["function"]["parameters"]["additionalProperties"] is False

    _assert_no_callable(tools)


def test_public_tools_are_json_serializable_and_leak_free(snapshot: ToolSnapshot) -> None:
    """下发的工具必须是纯 JSON，且不出现 handler / sqlite / mock 等实现痕迹。"""
    payload = json.dumps(snapshot.public_tools(), ensure_ascii=False)

    for forbidden in ("handler", "Handler", "WeatherHandler", "DatabaseQueryHandler", "sqlite3.connect", "mock.weather_mock"):
        assert forbidden not in payload


def test_snapshot_id_is_deterministic_and_changes_with_toolset(registry: ToolRegistry, profile, ctx: ToolContext) -> None:
    """快照 id 同内容同值；工具集变化后新快照 id 变化，但旧快照不被篡改。"""
    first = registry.build_snapshot(profile=profile, ctx=ctx)
    second = registry.build_snapshot(profile=profile, ctx=ctx)
    assert first.snapshot_id == second.snapshot_id
    assert first.snapshot_id.startswith("snap-")

    registry.disable("db_query", reason="test")
    third = registry.build_snapshot(profile=profile, ctx=ctx)
    assert third.snapshot_id != first.snapshot_id
    assert "db_query" not in third.names()
    assert "db_query" in first.names()  # 已发出的快照不受影响


def test_handler_never_reachable_from_snapshot(registry: ToolRegistry, snapshot: ToolSnapshot) -> None:
    """快照条目里没有 handler；只有 ToolDefinition 才持有它，且不流向模型。"""
    entry = snapshot.get(WEATHER)
    assert entry is not None
    assert not hasattr(entry, "handler")
    # 版本随快照一起下发，执行期据此取定义，不重新决策用哪一版
    assert entry.version == "1.0.0"
    assert hasattr(registry.require(WEATHER, "1.0.0"), "handler")


def test_capability_profile_is_a_whitelist(registry: ToolRegistry) -> None:
    """能力面是白名单：客服看不到运维工具，运维能看到；同一工具钉的版本也不同。"""
    # 两个角色都给足权限，确保差异只来自能力面而不是权限裁剪
    cs_ctx = ToolContext(role="customer_service", profile_name="customer_service", permissions=frozenset({"*"}))
    ops_ctx = ToolContext(role="ops", profile_name="ops", permissions=frozenset({"*"}))

    cs = registry.build_snapshot(profile=DEFAULT_PROFILES["customer_service"], ctx=cs_ctx)
    ops = registry.build_snapshot(profile=DEFAULT_PROFILES["ops"], ctx=ops_ctx)

    assert "ops_service_status" not in cs.names()
    assert "ops_service_status" in ops.names()
    # 同名多版本：客服钉 1.0.0，运维钉 1.1.0
    assert cs.get(WEATHER).version == "1.0.0"
    assert ops.get(WEATHER).version == "1.1.0"
    # 视图不同 -> 指纹必须不同，否则日志无法归因
    assert cs.snapshot_id != ops.snapshot_id


def test_snapshot_id_changes_with_tenant(registry: ToolRegistry, profile, ctx: ToolContext) -> None:
    """换租户即换视图：即使工具集相同，snapshot_id 也必须变化。"""
    other = ctx.derive(tenant_id="acme")
    first = registry.build_snapshot(profile=profile, ctx=ctx)
    second = registry.build_snapshot(profile=profile, ctx=other)
    assert first.snapshot_id != second.snapshot_id
    assert second.tenant_id == "acme"
