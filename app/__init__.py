"""应用基础设施层：配置与运行期装配。"""

from .config import Settings, load_settings

__all__ = ["Settings", "load_settings"]
