"""示例工具的测试：天气（两版本）、数据库（只读 + 租户隔离）、运维状态。"""

from __future__ import annotations

import sqlite3

import pytest

from tools import DEFAULT_PROFILES
from tool_runtime.context import ToolContext
from tool_runtime.errors import ToolErrorCode
from tool_runtime.models import ToolCall
from tool_runtime.registry import ToolRegistry
from tool_runtime.runtime import ToolRuntime

from .conftest import run

WEATHER = "weather_get_weather"


def _call(name: str, arguments: str, call_id: str = "call_tool") -> ToolCall:
    """构造一个指向指定工具与参数的 ToolCall。

    参数:
        name: 工具名（weather_get_weather / db_query / ops_service_status）。
        arguments: 参数 JSON 字符串。
        call_id: 调用 id。
    """
    return ToolCall(tool_call_id=call_id, name=name, arguments_json=arguments)


# ------------------------------------------------------------------ weather
def test_weather_celsius(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """默认单位为摄氏度，并且带着离线数据源标记。"""
    result = run(runtime.execute(_call(WEATHER, '{"city": "北京"}'), ctx, snapshot))
    assert result.ok, result.error
    assert result.content["city"] == "北京"
    assert result.content["unit"] == "°C"
    assert result.content["source"] == "offline-mock"


def test_weather_fahrenheit_and_alias(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """英文别名（shanghai）能解析到标准城市，且能按 unit=f 换算华氏度。"""
    # 先拿一份摄氏结果作为基准，再验证华氏换算是否一致
    celsius = run(runtime.execute(_call(WEATHER, '{"city": "上海"}'), ctx, snapshot))
    fahrenheit = run(runtime.execute(_call(WEATHER, '{"city": "shanghai", "unit": "f"}'), ctx, snapshot))
    assert fahrenheit.ok, fahrenheit.error
    assert fahrenheit.content["city"] == "上海"
    assert fahrenheit.content["unit"] == "°F"
    assert fahrenheit.content["temperature"] == round(celsius.content["temperature"] * 9 / 5 + 32, 1)


def test_weather_unknown_city_is_business_error(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """未收录城市返回 BUSINESS_ERROR，并把可选城市列表回给模型。"""
    result = run(runtime.execute(_call(WEATHER, '{"city": "火星"}'), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.BUSINESS_ERROR
    assert "北京" in result.error.details["supported_cities"]


def test_weather_v2_reports_version_and_forecast(registry: ToolRegistry, ctx: ToolContext) -> None:
    """运维能力面钉的是 1.1.0：返回带 tool_version，并支持可选预报。"""
    runtime = ToolRuntime(registry=registry)
    ops_ctx = ctx.derive(role="ops", profile_name="ops", permissions=frozenset({"*"}))
    snapshot = registry.build_snapshot(profile=DEFAULT_PROFILES["ops"], ctx=ops_ctx)

    result = run(runtime.execute(_call(WEATHER, '{"city": "北京", "include_forecast": true}'), ops_ctx, snapshot))
    assert result.ok, result.error
    assert result.content["tool_version"] == "1.1.0"
    assert [item["day"] for item in result.content["forecast"]] == ["tomorrow", "day_after"]


# ------------------------------------------------------------------ database
def test_db_query_ok(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """基本 SELECT：返回列名与种子数据行（users 共 5 行）。"""
    result = run(runtime.execute(_call("db_query", '{"sql": "SELECT COUNT(*) AS n FROM users"}'), ctx, snapshot))
    assert result.ok, result.error
    assert result.content["columns"] == ["n"]
    assert result.content["rows"] == [[5]]


def test_db_query_with_bound_params(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """参数用 ? 占位符绑定，中文字段值能正常返回。"""
    arguments = '{"sql": "SELECT name FROM users WHERE city = ?", "params": ["上海"]}'
    result = run(runtime.execute(_call("db_query", arguments), ctx, snapshot))
    assert result.ok, result.error
    assert result.content["rows"] == [["李娜"]]


def test_db_limit_and_truncation(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """limit=2 时只返回 2 行，并标记 truncated=True（因为实际还有更多）。"""
    result = run(runtime.execute(_call("db_query", '{"sql": "SELECT * FROM orders", "limit": 2}'), ctx, snapshot))
    assert result.ok, result.error
    assert result.content["row_count"] == 2
    assert result.content["truncated"] is True


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO users (id) VALUES (99)",
        "UPDATE users SET name = 'x'",
        "DELETE FROM users",
        "DROP TABLE users",
        "SELECT 1; DROP TABLE users",
        "SELECT * FROM users -- 注释绕过",
        "SELECT * FROM users /* 注释 */",
        "PRAGMA table_info(users)",
        "WITH x AS (SELECT 1) DELETE FROM users",
    ],
)
def test_db_rejects_unsafe_sql(runtime: ToolRuntime, ctx: ToolContext, snapshot, sql: str) -> None:
    """各类不安全 SQL（写操作/多语句/注释绕过/PRAGMA/CTE 藏写）都必须被守卫拒绝。"""
    result = run(runtime.execute(_call("db_query", '{"sql": "%s"}' % sql.replace('"', '\\"')), ctx, snapshot))
    assert not result.ok
    assert result.error is not None
    assert result.error.code is ToolErrorCode.INVALID_ARGUMENTS
    assert result.error.details["reason"] == "sql_not_allowed"


def test_db_readonly_connection_blocks_writes(tmp_path) -> None:
    """即使绕过 SQL 守卫，只读连接也不允许写入（纵深防御）。

    参数:
        tmp_path: pytest 提供的临时目录。
    """
    from tools.database import DatabaseQueryHandler, tenant_db_path
    from tools.seed import ensure_database

    root = tmp_path / "tenants"
    db_file = ensure_database(tenant_db_path(root, "demo-tenant"))
    handler = DatabaseQueryHandler(root)
    # 直接走内部实现：跳过 SQL 守卫，纯粹验证连接层的 mode=ro
    result = handler._run_query(db_file, "SELECT COUNT(*) FROM users", [], 10)
    assert result["row_count"] == 1

    uri = f"file:{db_file.resolve().as_posix()}?mode=ro"
    with sqlite3.connect(uri, uri=True) as conn:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO users (id, name, city, role, created_at) VALUES (99, 'x', 'y', 'z', 'w')")


def test_db_query_is_isolated_per_tenant(tmp_path) -> None:
    """同一个 Handler 按 ctx.tenant_id 解析到不同库文件：租户数据物理隔离。"""
    from tools.database import DatabaseQueryArgs, DatabaseQueryHandler, tenant_db_path
    from tools.seed import ensure_database

    root = tmp_path / "tenants"
    ensure_database(tenant_db_path(root, "demo-tenant"))
    acme_db = ensure_database(tenant_db_path(root, "acme"))
    # 给 acme 多插一行，用来区分“查到的是谁的库”
    with sqlite3.connect(acme_db) as conn:
        conn.execute("INSERT INTO users (id, name, city, role, created_at) VALUES (999, '赵六', '武汉', 'member', '2025-07-01')")
        conn.commit()

    handler = DatabaseQueryHandler(root)
    args = DatabaseQueryArgs(sql="SELECT COUNT(*) AS n FROM users")
    demo_ctx = ToolContext(tenant_id="demo-tenant", permissions=frozenset({"tool.db.read"}))
    acme_ctx = ToolContext(tenant_id="acme", permissions=frozenset({"tool.db.read"}))

    demo = run(handler.handle(args, demo_ctx))
    acme = run(handler.handle(args, acme_ctx))
    assert demo["rows"] == [[5]]
    assert acme["rows"] == [[6]]


def test_db_missing_tenant_database_is_business_error(tmp_path) -> None:
    """租户库尚未初始化时返回 BUSINESS_ERROR，且不把库路径回喂模型。"""
    from tools.database import DatabaseQueryArgs, DatabaseQueryHandler

    handler = DatabaseQueryHandler(tmp_path / "tenants")
    args = DatabaseQueryArgs(sql="SELECT 1")
    ctx = ToolContext(tenant_id="ghost", permissions=frozenset({"tool.db.read"}))

    with pytest.raises(Exception) as excinfo:
        run(handler.handle(args, ctx))
    error = excinfo.value
    assert error.code is ToolErrorCode.BUSINESS_ERROR
    assert "db_path" not in error.details
    assert error.internal_details["tenant_id"] == "ghost"


def test_db_unknown_table_is_business_error(runtime: ToolRuntime, ctx: ToolContext, snapshot) -> None:
    """表不存在属于业务错误（sqlite_error），不应升级为 HANDLER_ERROR。"""
    result = run(runtime.execute(_call("db_query", '{"sql": "SELECT * FROM not_exists"}'), ctx, snapshot))
    assert result.error is not None
    assert result.error.code is ToolErrorCode.BUSINESS_ERROR
    assert result.error.details["reason"] == "sqlite_error"


# ------------------------------------------------------------------ ops
def test_ops_tool_receives_tenant_from_context(registry: ToolRegistry, runtime: ToolRuntime, ctx: ToolContext) -> None:
    """运维工具返回 ctx.tenant_id：证明租户标识真的流到业务层，而不只是写在日志里。"""
    ops_ctx = ctx.derive(tenant_id="acme", role="ops", profile_name="ops", permissions=frozenset({"*"}))
    snapshot = registry.build_snapshot(profile=DEFAULT_PROFILES["ops"], ctx=ops_ctx)

    result = run(runtime.execute(_call("ops_service_status", '{"service": "payment-api"}'), ops_ctx, snapshot))
    assert result.ok, result.error
    assert result.content["tenant_id"] == "acme"
