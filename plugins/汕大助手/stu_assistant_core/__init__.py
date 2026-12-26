"""汕大助手核心子包（OA 通知 / 校园邮箱 / 汕大服务号 / 水电系统 / 教务系统 / MYSTU / 统一面板）。"""

from pathlib import Path

PLUGIN_NAME = "汕大助手"
PLUGIN_VERSION = "1.0.0"
PLUGIN_AUTHOR = "tiosa"
PLUGIN_PATH = Path(__file__).resolve().parent.parent
PLUGIN_CFG = PLUGIN_PATH / "config.toml"
