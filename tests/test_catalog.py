"""ToolCatalog 与来源契约测试：overlay 治理、能力面合并、刷新协调、版本治理与协议契约。"""

from __future__ import annotations

import pytest

from mcp_source import FakeMCPClient, MCPConfig, MCPHost
from tool_runtime.capability import CapabilityProfile
from tool_runtime.catalog import ToolCatalog, ToolCatalogError
from tool_runtime.models import RiskLevel, ToolReleaseStatus, ToolSource
from tool_runtime.registry import ToolRegistry, build_external_definition
from tool_runtime.sources import ToolRefresher, ToolSourceProvider

from .conftest import run
from .mcp_helpers import FakeClock, server_config, tool_info

EXTERNAL_PARAMS = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}


class _ExternalHandler:
    """测试用外部 Handler（ArgsModel=None，参数由外部 JSON Schema 校验）。"""

    ArgsModel = None

    def __init__(self, name: str) -> None:
        self.name = name

    async def handle(self, args, ctx) -> dict:
        """回显收到的参数。"""
        return {"echo": args}


def _external_definition(
    *,
    name: str = "ext_echo",
    version: str = "v1",
    source: ToolSource | None = None,
    parameters: dict | None = None,
):
    """构造测试用外部来源工具定义（默认带 mcp 来源元数据）。"""
    return build_external_definition(
        handler=_ExternalHandler(name),
        name=name,
        description="外部回声工具。",
        parameters=dict(EXTERNAL_PARAMS if parameters is None else parameters),
        risk_level=RiskLevel.LOW,
        source=source or ToolSource(kind="mcp", server_id="demo", original_name="echo", transport="stdio"),
        ttl_s=30.0,
        version=version,
    )


class _FakeRefresher:
    """测试用刷新器：记录 ensure_fresh 调用次数（不含 aclose）。"""

    def __init__(self) -> None:
        self.calls = 0

    async def ensure_fresh(self) -> None:
        self.calls += 1


class _FailingRefresher:
    """测试用刷新器：ensure_fresh 总是失败，用于验证失败隔离。"""

    def __init__(self) -> None:
        self.calls = 0

    async def ensure_fresh(self) -> None:
        self.calls += 1
        raise RuntimeError("boom")


class _ClosableRefresher:
    """测试用刷新器：带 aclose（可选失败），用于验证关闭协调。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.closed = 0
        self.fail = fail

    async def ensure_fresh(self) -> None:
        pass

    async def aclose(self) -> None:
        self.closed += 1
        if self.fail:
            raise RuntimeError("close boom")


# ------------------------------------------------------------------ overlay 治理
def test_overlay_pin_unpin_repin_and_deep_copy() -> None:
    """pin / repin / unpin 维护 overlay 并返回受影响能力面；overlays 返回深拷贝。"""
    catalog = ToolCatalog(ToolRegistry())
    catalog.pin("ops", "ext_echo", "v1")
    catalog.pin("cs", "ext_echo", "v1")

    snapshot = catalog.overlays
    snapshot["ops"]["ext_echo"] = "tampered"
    assert catalog.overlays == {"ops": {"ext_echo": "v1"}, "cs": {"ext_echo": "v1"}}

    # repin 只切换钉在 old_version 的项
    assert catalog.repin("ext_echo", "v1", "v2") == ["cs", "ops"]
    assert catalog.overlays == {"ops": {"ext_echo": "v2"}, "cs": {"ext_echo": "v2"}}
    assert catalog.repin("ext_echo", "v1", "v3") == []

    # 按版本精确移除：不匹配版本的项不受影响；为空的能力面同步剪掉
    assert catalog.unpin("ext_echo", version="v1") == []
    assert catalog.unpin("ext_echo", version="v2") == ["cs", "ops"]
    assert catalog.overlays == {}

    # 不带 version 移除任意钉版
    catalog.pin("ops", "ext_echo", "v1")
    assert catalog.unpin("ext_echo") == ["ops"]
    assert catalog.overlays == {}


# ------------------------------------------------------------------ 能力面合并
def test_merge_profiles_and_profile_resolution() -> None:
    """merge_profiles 合并基础能力面 + overlay 且不修改入参；profile 按名解析合并结果。"""
    registry = ToolRegistry()
    base = {"ops": CapabilityProfile(name="ops", tools={"local_a": "1"})}
    catalog = ToolCatalog(registry, base_profiles=base)
    catalog.pin("ops", "ext_echo", "v1")

    merged = catalog.profiles()
    assert merged["ops"].tools == {"local_a": "1", "ext_echo": "v1"}
    # 基础能力面未被就地修改
    assert base["ops"].tools == {"local_a": "1"}
    assert catalog.profile("ops").tools == {"local_a": "1", "ext_echo": "v1"}

    with pytest.raises(ToolCatalogError, match="能力面未定义"):
        catalog.profile("ghost")

    # 构造时未注入基础能力面时，可显式传入 base_profiles 合并
    bare = ToolCatalog(registry)
    bare.pin("ops", "ext_echo", "v1")
    explicit = bare.merge_profiles({"ops": CapabilityProfile(name="ops", tools={})})
    assert explicit["ops"].tools == {"ext_echo": "v1"}


def test_merge_profiles_rejects_unknown_profile_and_pin_conflict() -> None:
    """overlay 指向未知能力面或与基础钉版冲突：抛 ToolCatalogError。"""
    registry = ToolRegistry()
    catalog = ToolCatalog(registry, base_profiles={"ops": CapabilityProfile(name="ops", tools={})})
    catalog.pin("ghost", "ext_echo", "v1")
    with pytest.raises(ToolCatalogError, match="不存在的能力面"):
        catalog.merge_profiles()

    conflicting = ToolCatalog(
        registry,
        base_profiles={"ops": CapabilityProfile(name="ops", tools={"ext_echo": "old"})},
    )
    conflicting.pin("ops", "ext_echo", "v1")
    with pytest.raises(ToolCatalogError, match="冲突"):
        conflicting.merge_profiles()


# ------------------------------------------------------------------ 刷新协调
def test_refresh_coordination_dedupes_and_isolates_failures() -> None:
    """add_refresher 去重；ensure_fresh 依次刷新，单个来源失败不影响其它来源。"""
    catalog = ToolCatalog(ToolRegistry())
    first = _FakeRefresher()
    failing = _FailingRefresher()
    last = _FakeRefresher()
    catalog.add_refresher(first)
    catalog.add_refresher(first)  # 重复登记同一实例被忽略
    catalog.add_refresher(failing)
    catalog.add_refresher(last)

    run(catalog.ensure_fresh())
    assert (first.calls, failing.calls, last.calls) == (1, 1, 1)

    run(catalog.ensure_fresh())
    assert (first.calls, failing.calls, last.calls) == (2, 2, 2)


def test_aclose_closes_only_refreshers_with_aclose_and_isolates_failures() -> None:
    """aclose 仅调用提供 aclose 的刷新器；单个关闭失败不影响后续关闭。"""
    catalog = ToolCatalog(ToolRegistry())
    no_close = _FakeRefresher()  # 只有 ensure_fresh，没有 aclose
    failing = _ClosableRefresher(fail=True)
    healthy = _ClosableRefresher()
    catalog.add_refresher(no_close)
    catalog.add_refresher(failing)
    catalog.add_refresher(healthy)

    run(catalog.aclose())
    assert failing.closed == 1
    assert healthy.closed == 1


# ------------------------------------------------------------------ 版本治理
def test_version_governance_reuse_allocate_and_retire() -> None:
    """版本治理：同源同签名可复用；占用/退役时退避分配新版本；retire 委托 Registry。"""
    registry = ToolRegistry()
    catalog = ToolCatalog(registry)
    source = ToolSource(kind="mcp", server_id="demo", original_name="echo", transport="stdio")
    other_source = ToolSource(kind="mcp", server_id="other", original_name="echo", transport="stdio")

    definition = _external_definition(name="ext_echo", version="v1", source=source)
    signature = definition.signature()

    # 未注册前：基础版本空闲直接分配
    assert catalog.allocate_version("ext_echo", "v1", source=source, signature=signature) == "v1"

    registry.register(definition)
    assert catalog.is_reusable_version("ext_echo", "v1", source=source, signature=signature) is True
    # 来源不同 / 契约指纹不同：不可复用
    assert catalog.is_reusable_version("ext_echo", "v1", source=other_source, signature=signature) is False
    assert catalog.is_reusable_version("ext_echo", "v1", source=source, signature="different") is False
    # 同源同签名：复用基础版本
    assert catalog.allocate_version("ext_echo", "v1", source=source, signature=signature) == "v1"
    # 被占用且契约不同：追加确定性退避后缀
    assert catalog.allocate_version("ext_echo", "v1", source=source, signature="different") == "v1-1"

    # 退役后不可复用：同源同签名也要分配新版本
    catalog.retire("ext_echo", "v1", reason="test")
    assert registry.release_status("ext_echo", "v1") is ToolReleaseStatus.RETIRED
    assert catalog.is_reusable_version("ext_echo", "v1", source=source, signature=signature) is False
    assert catalog.allocate_version("ext_echo", "v1", source=source, signature=signature) == "v1-1"


# ------------------------------------------------------------------ 协议契约
def test_catalog_satisfies_tool_refresher_and_mcp_host_satisfies_source_provider() -> None:
    """协议契约：ToolCatalog 满足 ToolRefresher；MCPHost 结构化满足 ToolSourceProvider。"""
    clock = FakeClock()
    registry = ToolRegistry(clock=clock)
    catalog = ToolCatalog(registry)
    assert isinstance(catalog, ToolRefresher)

    client = FakeMCPClient("demo", [tool_info("echo")])
    host = MCPHost(registry, MCPConfig(servers=(server_config(),)), lambda _cfg: client, catalog=catalog)
    assert isinstance(host, ToolSourceProvider)
    assert isinstance(host, ToolRefresher)
