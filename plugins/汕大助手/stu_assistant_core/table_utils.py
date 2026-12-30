"""共享表格列宽控制器兼容重导出（实现已下沉至 plugin_sdk）。"""

from __future__ import annotations

from plugin_sdk import (
    _InteractiveTableColumnController,
    _configure_table_columns,
    _distribute_widths,
    configure_table_columns,
)

__all__ = [
    "_distribute_widths",
    "_InteractiveTableColumnController",
    "configure_table_columns",
    "_configure_table_columns",
]
