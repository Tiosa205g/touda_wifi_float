"""教务自动抢课附属插件核心子包（数据模型、时间匹配、强智选课客户端、引擎与 Fluent UI）。"""

from .models import (
    BIG_PERIOD_PRESETS,
    COURSE_TYPE_LABELS,
    COURSE_TYPES,
    CRED_SOURCE_LABELS,
    CRED_SOURCE_OPTIONS,
    CourseCandidate,
    GrabTarget,
    GrabberConfigStore,
    GrabberSettings,
    PUBLIC_CATEGORIES,
    PUBLIC_CATEGORY_LABELS,
    RoundInfo,
    TIME_MATCH_MODES,
    WEEKDAY_LABELS,
    decode_b64,
    encode_b64,
    format_datetime_str,
    is_within_daily_window,
    norm_username,
    parse_datetime_str,
    parse_hm_str,
    parse_time_range,
)

PLUGIN_NAME = "教务自动抢课"
PARENT_PLUGIN_ID = "汕大助手"
PLUGIN_VERSION = "1.0.0"

__all__ = [
    "PLUGIN_NAME",
    "PARENT_PLUGIN_ID",
    "PLUGIN_VERSION",
    "COURSE_TYPES",
    "COURSE_TYPE_LABELS",
    "PUBLIC_CATEGORIES",
    "PUBLIC_CATEGORY_LABELS",
    "BIG_PERIOD_PRESETS",
    "CRED_SOURCE_OPTIONS",
    "CRED_SOURCE_LABELS",
    "TIME_MATCH_MODES",
    "WEEKDAY_LABELS",
    "GrabTarget",
    "GrabberSettings",
    "RoundInfo",
    "CourseCandidate",
    "GrabberConfigStore",
    "encode_b64",
    "decode_b64",
    "norm_username",
    "parse_datetime_str",
    "format_datetime_str",
    "parse_time_range",
    "parse_hm_str",
    "is_within_daily_window",
]
