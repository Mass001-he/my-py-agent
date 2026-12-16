"""数据库查询工具（Handler 实现层），只读 + SQL 守卫 + 行数上限 + 租户隔离。

安全设计（纵深防御，任一层单独失效都不会造成跨租户读写）：
    1. Runtime 层：MEDIUM 风险 + tool.db.read 权限
    2. 本层 SQL 守卫：只允许单条 SELECT/WITH，禁止多语句、注释绕过、写关键字
    3. 连接层：sqlite 以 mode=ro 只读方式打开，物理上不可写
    4. 结果层：limit 上限 + Runtime 统一截断
    5. 租户层：数据库文件按 tenant_id 分目录，Handler 不持有任何全局路径
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from pathlib import Path
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field

from tool_runtime.context import ToolContext
from tool_runtime.errors import ToolErrorCode, ToolExecutionError, business_error

# 租户标识会被拼进文件路径，必须做白名单校验（防目录穿越与非法字符）
TENANT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

# 允许出现在 SELECT 子句中的写/管理关键字（一律拒绝）
_FORBIDDEN_KEYWORDS = (
    "insert",
    "update",
    "delete",
    "drop",
    "alter",
    "create",
    "replace",
    "attach",
    "detach",
    "pragma",
    "vacuum",
    "reindex",
    "trigger",
    "grant",
    "revoke",
    "commit",
    "rollback",
    "savepoint",
    "begin",
    "load_extension",
    "writefile",
    "readfile",
)
_FORBIDDEN_PATTERN = re.compile(r"\b(" + "|".join(_FORBIDDEN_KEYWORDS) + r")\b", re.IGNORECASE)
_ALLOWED_HEAD = re.compile(r"^(select|with)\b", re.IGNORECASE)


class DatabaseQueryArgs(BaseModel):
    """db_query 的参数契约（声明式约束越严，守卫压力越小）。"""

    # 禁止额外字段：模型多传参数会直接校验失败，而不是被默默忽略
    model_config = ConfigDict(extra="forbid")

    sql: str = Field(
        ...,
        min_length=6,
        max_length=2000,
        description="单条只读 SQL，必须以 SELECT 或 WITH 开头，不要带分号，不要写注释",
    )
    params: list[Any] = Field(
        default_factory=list,
        max_length=32,
        description="与 SQL 中 ? 占位符顺序对应的绑定参数（不要把值拼进 SQL 字符串）",
    )
    limit: int = Field(50, ge=1, le=200, description="最多返回行数（1-200）")


def validate_readonly_sql(sql: str) -> str:
    """SQL 守卫：把模型给的 SQL 收紧为“单条只读查询”。

    参数:
        sql: 模型生成的原始 SQL 文本。

    返回:
        去掉首尾空白与末尾分号后的 SQL（可直接交给 sqlite3 执行）。

    异常:
        ToolExecutionError(INVALID_ARGUMENTS): 任一守卫规则不通过，
            retryable=True，模型可改写后重试。

    守卫顺序（先便宜后昂贵，尽快失败）:
        1. 非空
        2. 不允许注释（防止用 ``--`` / ``/* */`` 遮挡后续语句）
        3. 只允许单句（除末尾分号外不得再出现 ``;``）
        4. 必须以 SELECT / WITH 开头
        5. 不得出现任何写/管理关键字（含 CTE 内藏写操作）
    """
    stripped = (sql or "").strip()
    # 1) 空 SQL 直接拒绝，避免无意义查询
    if not stripped:
        raise _invalid("SQL 不能为空", "empty_sql")

    # 2) 注释是常见的“绕过守卫”手法，一律不允许
    if "--" in stripped or "/*" in stripped or "*/" in stripped:
        raise _invalid("SQL 中不允许出现注释", "comment_not_allowed")

    # 3) 允许末尾单个分号，但去掉后内部仍不能有分号（防多语句）
    body = stripped[:-1].strip() if stripped.endswith(";") else stripped
    if ";" in body:
        raise _invalid("只允许执行单条 SQL，禁止多语句", "multiple_statements")

    # 4) 白名单开头：只接受 SELECT / WITH
    if not _ALLOWED_HEAD.match(body):
        raise _invalid("只允许 SELECT / WITH 查询", "not_a_select")

    # 5) 黑名单关键字：处理 WITH 子句里藏 insert/update 等写法
    match = _FORBIDDEN_PATTERN.search(body)
    if match:
        raise _invalid(f"检测到被禁止的关键字：{match.group(0).upper()}", "forbidden_keyword", keyword=match.group(0))

    return body


def _invalid(message: str, reason: str, **extra: Any) -> ToolExecutionError:
    """构造“SQL 不合规”的结构化错误（统一 reason 便于监控聚合）。

    参数:
        message: 面向模型/人的错误描述。
        reason: 细分原因码，如 comment_not_allowed / multiple_statements。
        **extra: 附加上下文（如命中的关键字）。

    返回:
        标为 retryable 的 INVALID_ARGUMENTS 错误，模型可改写 SQL 重试。
    """
    details = {"reason": "sql_not_allowed", "detail": reason, **extra}
    return ToolExecutionError(ToolErrorCode.INVALID_ARGUMENTS, message, details, retryable=True)


def tenant_db_path(data_root: str | Path, tenant_id: str) -> Path:
    """计算某租户的数据库文件路径（“每租户一个库”的隔离形态）。

    参数:
        data_root: 租户数据根目录，如 ``data/tenants``。
        tenant_id: 租户标识，必须匹配 TENANT_ID_PATTERN。

    返回:
        ``<data_root>/<tenant_id>/demo.db``。

    异常:
        ToolExecutionError(INTERNAL_ERROR): 租户标识非法（属于宿主装配错误，不是模型错误）。

    说明:
        选“每租户独立库”而不是“单库加 tenant_id 列”，是因为本工具允许模型写 SELECT，
        而 SQL 里是否带租户条件是模型行为，无法强制；库级隔离让“漏写条件”变成
        “查不到别人的表”，而不是“查到别人的数据”。
    """
    if not TENANT_ID_PATTERN.match(str(tenant_id)):
        raise ToolExecutionError(
            ToolErrorCode.INTERNAL_ERROR,
            "租户标识非法，已拒绝访问数据资源",
            internal_details={"reason": "invalid_tenant_id"},
        )
    return Path(data_root) / str(tenant_id) / "demo.db"


class DatabaseQueryHandler:
    """只读 sqlite 查询 Handler（按租户解析数据库文件）。

    属性:
        name: 工具名，与注册时使用的名字一致。
        ArgsModel: 参数模型（sql / params / limit）。
        data_root: 租户数据根目录；构造时注入，调用时再按 ctx.tenant_id 解析到具体库。
    """

    name = "db_query"
    ArgsModel = DatabaseQueryArgs

    def __init__(self, data_root: str | Path) -> None:
        """记录租户数据根目录（不建立连接，也不锁定具体租户）。

        参数:
            data_root: 存放各租户数据库的根目录，如 ``data/tenants``。
        """
        self.data_root = Path(data_root)

    def resolve_tenant_db(self, tenant_id: str) -> Path:
        """按租户解析本次查询应使用的数据库文件。

        参数:
            tenant_id: 当前调用者的租户标识（来自 ToolContext，绝不来自模型参数）。

        返回:
            该租户的 sqlite 文件路径。
        """
        return tenant_db_path(self.data_root, tenant_id)

    async def handle(self, args: DatabaseQueryArgs, ctx: ToolContext) -> Mapping[str, Any]:
        """执行一次只读查询（数据范围由 ctx.tenant_id 决定）。

        参数:
            args: 已通过 pydantic 校验的参数（sql / params / limit）。
            ctx: 调用上下文；本 Handler 只用它取 tenant_id，权限与超时由 Runtime 负责。

        返回:
            ``{columns, rows, row_count, truncated, sql}`` 形状的结果。

        异常:
            ToolExecutionError(INVALID_ARGUMENTS): SQL 未通过守卫。
            ToolExecutionError(BUSINESS_ERROR): 该租户数据库不存在或执行失败。
        """
        sql = validate_readonly_sql(args.sql)
        db_path = self.resolve_tenant_db(ctx.tenant_id)
        if not db_path.exists():
            # details 只给模型可操作的信息；具体路径属于内部信息，只进日志
            raise business_error(
                "当前租户的数据库尚未初始化",
                hint="请联系管理员完成租户初始化",
                internal_details={"tenant_id": ctx.tenant_id, "db_path": str(db_path)},
            )
        # sqlite 是阻塞库：必须丢到线程池，Runtime 的 wait_for 超时才有意义
        return await asyncio.to_thread(self._run_query, db_path, sql, list(args.params), args.limit)

    def _run_query(self, db_path: Path, sql: str, params: list[Any], limit: int) -> Mapping[str, Any]:
        """在线程池中同步执行查询（sqlite 为阻塞驱动，不能占用事件循环）。

        参数:
            db_path: 已按租户解析好的数据库文件。
            sql: 已通过守卫的 SQL。
            params: 绑定参数，按 ``?`` 顺序对应。
            limit: 最大返回行数。

        返回:
            ``{columns, rows, row_count, truncated, sql}``。

        异常:
            ToolExecutionError(BUSINESS_ERROR): sqlite 执行失败（语法错/表不存在等）。
        """
        # mode=ro 让连接本身只读：即使守卫被绕过也无法写入（第三层防御）
        uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        try:
            # 参数一律用 ? 绑定，不做字符串拼接，避免 SQL 注入
            cursor = conn.execute(sql, params)
            columns = [desc[0] for desc in (cursor.description or [])]
            # 多取一行用于判断“是否还有更多”，避免额外再查一次
            rows = cursor.fetchmany(limit + 1)
            truncated = len(rows) > limit
            rows = rows[:limit]
            return {
                "columns": columns,
                "rows": [list(row) for row in rows],
                "row_count": len(rows),
                "truncated": truncated,
                "sql": sql,
            }
        except sqlite3.Error as exc:
            raise business_error(
                f"SQL 执行失败：{exc}",
                reason="sqlite_error",
                sql=sql,
            ) from None
        finally:
            # 无论成败都要关闭连接，避免文件句柄泄漏
            conn.close()
