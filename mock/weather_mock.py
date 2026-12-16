"""天气服务的离线 mock 数据集。

刻意做成"不会变"的数据：不读网络、不读系统时间，测试断言与演示输出完全可复现。
需要真实天气时，替换 WeatherHandler 内对 lookup() 的调用即可，Runtime / Schema 无需改动。
"""

from __future__ import annotations

from typing import Any, Mapping

# 城市 -> 观测记录（温度单位为摄氏度）
_WEATHER_DB: dict[str, dict[str, Any]] = {
    "北京": {"condition": "晴", "temp_c": 6.0, "humidity_pct": 32, "wind": "西北风 3 级", "aqi": 58},
    "上海": {"condition": "多云", "temp_c": 13.5, "humidity_pct": 68, "wind": "东风 2 级", "aqi": 45},
    "广州": {"condition": "小雨", "temp_c": 21.0, "humidity_pct": 85, "wind": "南风 2 级", "aqi": 39},
    "深圳": {"condition": "阴", "temp_c": 22.5, "humidity_pct": 78, "wind": "东南风 3 级", "aqi": 34},
    "成都": {"condition": "雾", "temp_c": 11.0, "humidity_pct": 88, "wind": "静风", "aqi": 96},
    "杭州": {"condition": "晴转多云", "temp_c": 14.0, "humidity_pct": 60, "wind": "东北风 2 级", "aqi": 51},
    "哈尔滨": {"condition": "小雪", "temp_c": -12.0, "humidity_pct": 74, "wind": "西北风 4 级", "aqi": 62},
    "纽约": {"condition": "light rain", "temp_c": 8.0, "humidity_pct": 81, "wind": "NW 12 km/h", "aqi": 41},
    "东京": {"condition": "clear", "temp_c": 10.5, "humidity_pct": 55, "wind": "N 8 km/h", "aqi": 29},
}

# 常见别名 / 英文名 -> 标准城市名
_ALIASES: dict[str, str] = {
    "beijing": "北京",
    "peking": "北京",
    "shanghai": "上海",
    "guangzhou": "广州",
    "shenzhen": "深圳",
    "chengdu": "成都",
    "hangzhou": "杭州",
    "harbin": "哈尔滨",
    "new york": "纽约",
    "nyc": "纽约",
    "tokyo": "东京",
}

_DATA_SOURCE = "offline-mock"
_OBSERVED_AT = "2026-01-01T08:00:00+08:00"


def resolve_city(name: str) -> str | None:
    """把用户/模型给的城市名归一化为标准名。

    参数:
        name: 原始输入，可能是中文名、英文名或别名（如 beijing / nyc）。

    返回:
        数据集中的标准城市名；未收录或空输入返回 None。

    匹配顺序（先精确后模糊）:
        1. 先去空白后与标准名完全相等
        2. 查别名表（不区分大小写）
        3. 比较标准城市名的小写形式（兼容 ``Beijing`` 这类写法）
    """
    if not name:
        return None
    key = name.strip()
    if key in _WEATHER_DB:
        return key
    lowered = key.lower()
    if lowered in _ALIASES:
        return _ALIASES[lowered]
    for city in _WEATHER_DB:
        if city.lower() == lowered:
            return city
    return None


def lookup(name: str) -> Mapping[str, Any] | None:
    """返回城市天气记录（含标准城市名与数据来源元信息）。

    参数:
        name: 城市名（支持别名与大小写差异）。

    返回:
        天气记录 dict；未收录城市返回 None（由 Handler 转成 BUSINESS_ERROR）。

    说明:
        返回副本并补上 city/source/observed_at，调用方无法修改内部数据集。
    """
    city = resolve_city(name)
    if city is None:
        return None
    record = dict(_WEATHER_DB[city])
    # 元信息在这里统一注入，保证所有城市字段形状一致
    record.update({"city": city, "source": _DATA_SOURCE, "observed_at": _OBSERVED_AT})
    return record


def supported_cities() -> list[str]:
    """返回支持的城市名列表（已排序），用于提示模型可选范围。"""
    return sorted(_WEATHER_DB)


def celsius_to_fahrenheit(celsius: float) -> float:
    """摄氏度转华氏度。

    参数:
        celsius: 摄氏温度值。

    返回:
        华氏温度，保留 1 位小数（与数据集的精度保持一致）。
    """
    return round(celsius * 9 / 5 + 32, 1)
