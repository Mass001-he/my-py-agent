"""离线 mock 数据源集合。

本包内的一切数据都是**静态、无网络、可复现**的，用于保证示例与测试无需外部依赖即可运行。
"""

from . import weather_mock

__all__ = ["weather_mock"]
