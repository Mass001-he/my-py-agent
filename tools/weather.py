"""天气查询工具（Handler 实现层）。

注意：本文件只实现"怎么查"，不决定"能不能调"。
风险等级、权限、超时、schema 全部由 tools/__init__.py 在注册时声明，由 Runtime 强制执行。
"""

from __future__ import annotations

from typing import Any, Mapping, Literal

from pydantic import BaseModel, ConfigDict, Field

from mock import weather_mock
from tool_runtime.context import ToolContext
from tool_runtime.errors import business_error


class WeatherArgs(BaseModel):
    """参数契约：pydantic 模型既是校验器，也是下发给模型的 JSON Schema 来源。"""

    model_config = ConfigDict(extra="forbid")

    city: str = Field(..., min_length=1, max_length=32, description="城市名，如 北京 / 上海 / Tokyo")
    # Literal 在 JSON Schema 中体现为 enum，模型只能从 c / f 中二选一
    unit: Literal["c", "f"] = Field("c", description="温度单位：c=摄氏度，f=华氏度")


class WeatherArgsV2(BaseModel):
    """1.1.0 版本的参数契约：在 1.0.0 基础上增加可选的预报开关。

    这个类的存在方式本身就是示例：同名工具的不同版本各自持有一套 ArgsModel，
    参数校验、下发的 JSON Schema 与契约指纹都跟着版本走，不会互相污染。
    """

    model_config = ConfigDict(extra="forbid")

    city: str = Field(..., min_length=1, max_length=32, description="城市名，如 北京 / 上海 / Tokyo")
    unit: Literal["c", "f"] = Field("c", description="温度单位：c=摄氏度，f=华氏度")
    include_forecast: bool = Field(False, description="是否附带未来两天的简要预报")


def _build_report(city: str, unit: str, ctx: ToolContext) -> dict[str, Any]:
    """按城市与单位组装基础天气结果（两个版本共用，避免复制粘贴。

    参数:
        city: 用户输入的城市（含别名，由 mock 层归一化）。
        unit: ``c`` 或 ``f``。
        ctx: 调用上下文，仅用于回传 trace_id 便于串联日志。

    返回:
        天气记录 dict（城市、天气现象、温度、单位、湿度、风力、AQI、数据源、观测时间）。

    异常:
        ToolExecutionError(BUSINESS_ERROR): 城市未收录，details 附可选城市列表。
    """
    # lookup 内部会做别名与大小写归一化（如 tokyo -> 东京）
    record = weather_mock.lookup(city)
    if record is None:
        # 业务失败：结构化返回，模型可以换一个城市重试
        raise business_error(
            f"未收录城市：{city}",
            supported_cities=weather_mock.supported_cities(),
            hint="请从 supported_cities 中选择城市",
        )

    temp_c = float(record["temp_c"])
    # 数据集统一存摄氏度，只在输出时按参数换算，避免双份数据漂移
    if unit == "f":
        temperature = weather_mock.celsius_to_fahrenheit(temp_c)
        unit_label = "°F"
    else:
        temperature = temp_c
        unit_label = "°C"

    return {
        "city": record["city"],
        "condition": record["condition"],
        "temperature": temperature,
        "unit": unit_label,
        "humidity_pct": record["humidity_pct"],
        "wind": record["wind"],
        "aqi": record["aqi"],
        "source": record["source"],
        "observed_at": record["observed_at"],
        "trace_id": ctx.trace_id,
    }


class WeatherHandler:
    """离线 mock 天气查询 Handler（只关心“怎么查”，不管“能不能调”）。

    属性:
        name: 工具名，必须与注册时使用的名字一致（Registry 会校验）。
        ArgsModel: 参数模型，Runtime 据此校验 arguments 并生成 schema。
    """

    name = "weather_get_weather"
    ArgsModel = WeatherArgs

    async def handle(self, args: WeatherArgs, ctx: ToolContext) -> Mapping[str, Any]:
        """查询城市当前天气（纯离线数据，不发网络请求）。

        参数:
            args: 已通过 pydantic 校验的参数（city 必填，unit 默认为摄氏度）。
            ctx: 调用上下文，这里仅用于回传 trace_id 便于串联日志。

        返回:
            天气记录 dict：城市、天气现象、温度、单位、湿度、风力、AQI、数据源与观测时间。

        异常:
            ToolExecutionError(BUSINESS_ERROR): 城市未收录，details 中附带可选城市列表，
                retryable=True，模型可换城市重试。
        """
        return _build_report(args.city, args.unit, ctx)


class WeatherHandlerV2:
    """天气工具的 1.1.0 版本：多一个可选预报字段。

    这是“同名多版本共存”的最小真实样本：注册键是 ``weather_get_weather@1.1.0``，
    与 1.0.0 并存；哪个版本被使用完全由能力面（profile）钉死，执行期不重新选择。

    属性:
        name: 与 1.0.0 相同的工具名（族名），版本差异由注册键承载。
        ArgsModel: 1.1.0 自己的参数模型（含 include_forecast）。
    """

    name = "weather_get_weather"
    ArgsModel = WeatherArgsV2

    async def handle(self, args: WeatherArgsV2, ctx: ToolContext) -> Mapping[str, Any]:
        """查询天气，并按需附带两天预报。

        参数:
            args: 1.1.0 参数（city / unit / include_forecast）。
            ctx: 调用上下文，用于回传 trace_id。

        返回:
            1.0.0 的全部字段；include_forecast=True 时额外带 ``forecast`` 列表，
            以及 ``tool_version`` 标记，便于在输出里直接看出跑的是哪个版本。
        """
        report = _build_report(args.city, args.unit, ctx)
        report["tool_version"] = "1.1.0"
        if args.include_forecast:
            # 离线 mock 没有真实预报：用确定性规则生成两条稳定的假数据，
            # 保证测试可断言，而不是每次随机
            offset = 1.0 if args.unit == "c" else 1.8
            report["forecast"] = [
                {"day": "tomorrow", "condition": "多云", "temperature": round(float(report["temperature"]) + offset, 1)},
                {"day": "day_after", "condition": "晴", "temperature": round(float(report["temperature"]) + offset * 2, 1)},
            ]
        return report
