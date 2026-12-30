"""全局统一主题与配色方案中心（Single Source of Truth）。

统一管理：
- 明暗主题模式（auto / light / dark）
- 8 套精选主题配色方案（ocean / teal / emerald / indigo / violet / rose / amber / slate）
- qfluentwidgets 全局主色（setThemeColor）与自定义语义色板（get_palette）的单一数据源同步
- 弱引用主题/配色变更监听（同时订阅 themeChanged 与 themeColorChanged，无循环引用）
- 通用 QTableWidget 样式表构建器
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import sys
from typing import Callable, Optional
import weakref

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QWidget

DEFAULT_THEME_MODE = "auto"
DEFAULT_COLOR_SCHEME = "ocean"
DEFAULT_ACCENT_MODE = "scheme"
DEFAULT_CUSTOM_ACCENT = "#0067c0"

THEME_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("auto", "自动"),
    ("light", "浅色"),
    ("dark", "深色"),
)

ACCENT_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("scheme", "跟随配色默认"),
    ("system", "跟随系统强调色"),
    ("custom", "自定义强调色"),
)


@dataclass(frozen=True)
class ColorScheme:
    """单套主题配色方案元信息与明/暗语义色板。"""

    id: str
    name: str
    description: str
    fluent_color: str
    swatch_light: str
    swatch_dark: str
    swatch_surface: str
    light: dict[str, object]
    dark: dict[str, object]


_RGBA_RE = re.compile(
    r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)(?:\s*,\s*([0-9.]+))?\s*\)$",
    re.IGNORECASE,
)


def _rgba(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha:.3g})"


def _blend_hex(base_hex: str, overlay_hex: str, alpha: float) -> str:
    """将前景强调色按 alpha 线性混合到不透明底色，生成干净的 #rrggbb 壳层表面色。"""
    a = max(0.0, min(1.0, float(alpha)))
    b = QColor(base_hex)
    o = QColor(overlay_hex)
    if not b.isValid():
        b = QColor("#202020")
    if not o.isValid():
        o = b
    r = int(round(b.red() * (1.0 - a) + o.red() * a))
    g = int(round(b.green() * (1.0 - a) + o.green() * a))
    bl = int(round(b.blue() * (1.0 - a) + o.blue() * a))
    return QColor(r, g, bl).name(QColor.NameFormat.HexRgb).lower()


def parse_css_color(value: object, fallback: str = "#000000") -> QColor:
    """将 #rgb/#rrggbb/#aarrggbb 或 rgb()/rgba() CSS 颜色安全解析为 QColor。"""
    if isinstance(value, QColor):
        return QColor(value) if value.isValid() else QColor(fallback)
    raw = str(value or "").strip()
    if raw:
        m = _RGBA_RE.match(raw)
        if m:
            r = max(0, min(255, int(m.group(1))))
            g = max(0, min(255, int(m.group(2))))
            b = max(0, min(255, int(m.group(3))))
            if m.group(4) is None:
                return QColor(r, g, b, 255)
            af = float(m.group(4))
            a = int(round(af * 255)) if af <= 1.0 else int(round(af))
            return QColor(r, g, b, max(0, min(255, a)))
        c = QColor(raw)
        if c.isValid():
            return c
    fb = QColor(str(fallback or "#000000"))
    return fb if fb.isValid() else QColor(0, 0, 0)


def _make_light_palette(
    *,
    scheme_id: str,
    scheme_name: str,
    page_bg: str,
    dialog_bg: str,
    dialog_border: str,
    accent: str,
    accent_hover: str,
    table_alt: str,
    table_grid: str,
    table_header_bg: str,
    hover_bg: str,
    card_bg_top: tuple[int, int, int],
    card_bg_bot: tuple[int, int, int],
    card_rim_start: tuple[int, int, int],
    card_rim_end: tuple[int, int, int],
    spark_down: str = "#059669",
    spark_up: str = "#0284c7",
    proxy_down: str = "#0891b2",
    proxy_up: str = "#7c3aed",
) -> dict[str, object]:
    return {
        "dark": False,
        "scheme_id": scheme_id,
        "scheme_name": scheme_name,
        "page_bg": page_bg,
        "dialog_bg": dialog_bg,
        "dialog_border": dialog_border,
        "close_hover": _rgba(accent, 0.12),
        "divider": "rgba(15, 23, 42, 0.10)",
        "surface": "rgba(255, 255, 255, 0.88)",
        "surface_border": "rgba(15, 23, 42, 0.09)",
        "surface_alt": _rgba(accent, 0.04),
        "text": "#1a1f2c",
        "subtext": "#5c6470",
        "accent": accent,
        "accent_hover": accent_hover,
        "accent_fg_on": "#ffffff",
        "accent_bg": _rgba(accent, 0.10),
        "accent_border": _rgba(accent, 0.26),
        "success_fg": "#0f7b0f",
        "success_bg": "rgba(15, 123, 15, 0.10)",
        "success_border": "rgba(15, 123, 15, 0.25)",
        "warning_fg": "#9d5d00",
        "warning_bg": "rgba(247, 178, 0, 0.14)",
        "warning_border": "rgba(218, 140, 0, 0.30)",
        "error_fg": "#c42b1c",
        "error_bg": "rgba(196, 43, 28, 0.11)",
        "error_border": "rgba(196, 43, 28, 0.26)",
        "muted_fg": "#6b7280",
        "muted_bg": "rgba(15, 23, 42, 0.055)",
        "list_bg": "#ffffff",
        "list_border": "rgba(15, 23, 42, 0.09)",
        "list_hover": _rgba(accent, 0.08),
        "list_sel": _rgba(accent, 0.15),
        "table_bg": "#ffffff",
        "table_alt": table_alt,
        "table_grid": table_grid,
        "table_header_bg": table_header_bg,
        "table_header_fg": accent,
        "table_sel_bg": accent,
        "table_sel_fg": "#ffffff",
        "hover_bg": hover_bg,
        "titlebar_bg": _rgba(accent, 0.065),
        "titlebar_solid": _blend_hex(table_header_bg, accent, 0.055),
        "titlebar_border": _rgba(accent, 0.16),
        "sidebar_bg": table_header_bg,
        "sidebar_border": dialog_border,
        "nav_fg": "#334155",
        "nav_hover_bg": _rgba(accent, 0.09),
        "nav_sel_bg": _rgba(accent, 0.14),
        "nav_sel_border": _rgba(accent, 0.28),
        "nav_sel_fg": accent,
        "nav_indicator": accent,
        "menu_bg": dialog_bg,
        "menu_border": dialog_border,
        "menu_hover": _rgba(accent, 0.10),
        "menu_sel": _rgba(accent, 0.16),
        "menu_sel_fg": accent,
        "card_bg": "rgba(255, 255, 255, 0.88)",
        "card_border": dialog_border,
        "accent_mode": DEFAULT_ACCENT_MODE,
        "accent_base": accent,
        "card_bg_top": card_bg_top,
        "card_bg_bot": card_bg_bot,
        "card_rim_start": card_rim_start,
        "card_rim_end": card_rim_end,
        "card_glow": accent,
        "spark_down": spark_down,
        "spark_up": spark_up,
        "proxy_down": proxy_down,
        "proxy_up": proxy_up,
    }


def _make_dark_palette(
    *,
    scheme_id: str,
    scheme_name: str,
    page_bg: str,
    dialog_bg: str,
    dialog_border: str,
    accent: str,
    accent_hover: str,
    table_bg: str,
    table_alt: str,
    table_grid: str,
    table_header_bg: str,
    table_sel_bg: str,
    hover_bg: str,
    card_bg_top: tuple[int, int, int],
    card_bg_bot: tuple[int, int, int],
    card_rim_start: tuple[int, int, int],
    card_rim_end: tuple[int, int, int],
    spark_down: str = "#34d399",
    spark_up: str = "#38bdf8",
    proxy_down: str = "#22d3ee",
    proxy_up: str = "#c4b5fd",
) -> dict[str, object]:
    return {
        "dark": True,
        "scheme_id": scheme_id,
        "scheme_name": scheme_name,
        "page_bg": page_bg,
        "dialog_bg": dialog_bg,
        "dialog_border": dialog_border,
        "close_hover": "rgba(255, 255, 255, 0.11)",
        "divider": "rgba(255, 255, 255, 0.10)",
        "surface": "rgba(255, 255, 255, 0.055)",
        "surface_border": "rgba(255, 255, 255, 0.095)",
        "surface_alt": _rgba(accent, 0.055),
        "text": "#f1f5f9",
        "subtext": "#a7b1c2",
        "accent": accent,
        "accent_hover": accent_hover,
        "accent_fg_on": "#0f172a",
        "accent_bg": _rgba(accent, 0.16),
        "accent_border": _rgba(accent, 0.34),
        "success_fg": "#6ccb5f",
        "success_bg": "rgba(108, 203, 95, 0.15)",
        "success_border": "rgba(108, 203, 95, 0.32)",
        "warning_fg": "#fbbf24",
        "warning_bg": "rgba(251, 191, 36, 0.14)",
        "warning_border": "rgba(251, 191, 36, 0.32)",
        "error_fg": "#ff7d7d",
        "error_bg": "rgba(239, 68, 68, 0.18)",
        "error_border": "rgba(248, 113, 113, 0.34)",
        "muted_fg": "#9ca3af",
        "muted_bg": "rgba(255, 255, 255, 0.08)",
        "list_bg": "rgba(255, 255, 255, 0.04)",
        "list_border": "rgba(255, 255, 255, 0.095)",
        "list_hover": "rgba(255, 255, 255, 0.08)",
        "list_sel": _rgba(accent, 0.22),
        "table_bg": table_bg,
        "table_alt": table_alt,
        "table_grid": table_grid,
        "table_header_bg": table_header_bg,
        "table_header_fg": accent,
        "table_sel_bg": table_sel_bg,
        "table_sel_fg": "#ffffff",
        "hover_bg": hover_bg,
        "titlebar_bg": _rgba(accent, 0.10),
        "titlebar_solid": _blend_hex(table_header_bg, accent, 0.085),
        "titlebar_border": _rgba(accent, 0.22),
        "sidebar_bg": _blend_hex(table_header_bg, accent, 0.045),
        "sidebar_border": dialog_border,
        "nav_fg": "#cbd5e1",
        "nav_hover_bg": _rgba(accent, 0.12),
        "nav_sel_bg": _rgba(accent, 0.18),
        "nav_sel_border": _rgba(accent, 0.34),
        "nav_sel_fg": accent,
        "nav_indicator": accent,
        "menu_bg": dialog_bg,
        "menu_border": dialog_border,
        "menu_hover": _rgba(accent, 0.18),
        "menu_sel": _rgba(accent, 0.26),
        "menu_sel_fg": accent,
        "card_bg": table_bg,
        "card_border": dialog_border,
        "accent_mode": DEFAULT_ACCENT_MODE,
        "accent_base": accent,
        "card_bg_top": card_bg_top,
        "card_bg_bot": card_bg_bot,
        "card_rim_start": card_rim_start,
        "card_rim_end": card_rim_end,
        "card_glow": accent,
        "spark_down": spark_down,
        "spark_up": spark_up,
        "proxy_down": proxy_down,
        "proxy_up": proxy_up,
    }


COLOR_SCHEMES: tuple[ColorScheme, ...] = (
    ColorScheme(
        id="ocean",
        name="海湾蓝",
        description="经典 Fluent 蔚蓝配色，清爽通透、层次分明",
        fluent_color="#0067C0",
        swatch_light="#0067c0",
        swatch_dark="#60cdff",
        swatch_surface="#e8f2fc",
        light=_make_light_palette(
            scheme_id="ocean",
            scheme_name="海湾蓝",
            page_bg="#f3f6fb",
            dialog_bg="#fafcff",
            dialog_border="#d4e1f0",
            accent="#0067c0",
            accent_hover="#005a9e",
            table_alt="#f6f9fe",
            table_grid="#e5eef8",
            table_header_bg="#edf4fc",
            hover_bg="#e3f0ff",
            card_bg_top=(252, 254, 255),
            card_bg_bot=(238, 246, 255),
            card_rim_start=(255, 255, 255),
            card_rim_end=(148, 163, 184),
        ),
        dark=_make_dark_palette(
            scheme_id="ocean",
            scheme_name="海湾蓝",
            page_bg="#1d2026",
            dialog_bg="#242830",
            dialog_border="#373e4c",
            accent="#60cdff",
            accent_hover="#7dd6ff",
            table_bg="#22262e",
            table_alt="#292e38",
            table_grid="#343b48",
            table_header_bg="#1b1f27",
            table_sel_bg="#1f6fb2",
            hover_bg="#323b4a",
            card_bg_top=(28, 38, 56),
            card_bg_bot=(15, 22, 36),
            card_rim_start=(255, 255, 255),
            card_rim_end=(148, 163, 184),
        ),
    ),
    ColorScheme(
        id="teal",
        name="青碧海韵",
        description="清透青碧海风色调，呼应海滨校园氛围",
        fluent_color="#009FAA",
        swatch_light="#00838f",
        swatch_dark="#4dd0e1",
        swatch_surface="#e5f6f7",
        light=_make_light_palette(
            scheme_id="teal",
            scheme_name="青碧海韵",
            page_bg="#f2f9f9",
            dialog_bg="#f9fdfd",
            dialog_border="#cbe4e6",
            accent="#00838f",
            accent_hover="#006d77",
            table_alt="#f4fbfb",
            table_grid="#dff1f2",
            table_header_bg="#e8f6f7",
            hover_bg="#dff4f5",
            card_bg_top=(250, 255, 255),
            card_bg_bot=(234, 248, 249),
            card_rim_start=(255, 255, 255),
            card_rim_end=(134, 182, 188),
            spark_up="#00838f",
        ),
        dark=_make_dark_palette(
            scheme_id="teal",
            scheme_name="青碧海韵",
            page_bg="#1a2224",
            dialog_bg="#212b2e",
            dialog_border="#314247",
            accent="#4dd0e1",
            accent_hover="#67dce8",
            table_bg="#1f282b",
            table_alt="#263236",
            table_grid="#304045",
            table_header_bg="#182022",
            table_sel_bg="#0e7c86",
            hover_bg="#293d42",
            card_bg_top=(23, 42, 46),
            card_bg_bot=(13, 25, 28),
            card_rim_start=(165, 243, 252),
            card_rim_end=(77, 148, 158),
            spark_up="#4dd0e1",
        ),
    ),
    ColorScheme(
        id="emerald",
        name="翠竹松绿",
        description="柔和护眼的森系松绿，长时间办公阅读更舒适",
        fluent_color="#0F8A5F",
        swatch_light="#0f8a5f",
        swatch_dark="#4ade80",
        swatch_surface="#e7f6ee",
        light=_make_light_palette(
            scheme_id="emerald",
            scheme_name="翠竹松绿",
            page_bg="#f3f9f5",
            dialog_bg="#fafdfb",
            dialog_border="#cde5d7",
            accent="#0f8a5f",
            accent_hover="#0c724e",
            table_alt="#f4fbf7",
            table_grid="#e1f2e8",
            table_header_bg="#e8f6ee",
            hover_bg="#e0f4e9",
            card_bg_top=(251, 255, 252),
            card_bg_bot=(236, 249, 241),
            card_rim_start=(255, 255, 255),
            card_rim_end=(134, 185, 158),
            spark_down="#0f8a5f",
        ),
        dark=_make_dark_palette(
            scheme_id="emerald",
            scheme_name="翠竹松绿",
            page_bg="#19221e",
            dialog_bg="#202c26",
            dialog_border="#30433a",
            accent="#4ade80",
            accent_hover="#6ee79c",
            table_bg="#1e2923",
            table_alt="#25332c",
            table_grid="#2f4138",
            table_header_bg="#17201b",
            table_sel_bg="#157a55",
            hover_bg="#283d33",
            card_bg_top=(24, 43, 35),
            card_bg_bot=(14, 26, 20),
            card_rim_start=(167, 243, 208),
            card_rim_end=(74, 148, 114),
            spark_down="#4ade80",
        ),
    ),
    ColorScheme(
        id="indigo",
        name="深空靛蓝",
        description="沉静利落的星夜靛蓝，与星环极光风格高度契合",
        fluent_color="#4F46E5",
        swatch_light="#4f46e5",
        swatch_dark="#818cf8",
        swatch_surface="#eceefe",
        light=_make_light_palette(
            scheme_id="indigo",
            scheme_name="深空靛蓝",
            page_bg="#f4f5fc",
            dialog_bg="#fbfbff",
            dialog_border="#d4d8f5",
            accent="#4f46e5",
            accent_hover="#4338ca",
            table_alt="#f6f7fe",
            table_grid="#e5e8fa",
            table_header_bg="#eceefe",
            hover_bg="#e5e8fd",
            card_bg_top=(252, 252, 255),
            card_bg_bot=(238, 240, 255),
            card_rim_start=(255, 255, 255),
            card_rim_end=(148, 155, 204),
            spark_up="#4f46e5",
        ),
        dark=_make_dark_palette(
            scheme_id="indigo",
            scheme_name="深空靛蓝",
            page_bg="#1b1d29",
            dialog_bg="#222534",
            dialog_border="#363b54",
            accent="#818cf8",
            accent_hover="#99a3fa",
            table_bg="#202332",
            table_alt="#272b3d",
            table_grid="#333850",
            table_header_bg="#191b27",
            table_sel_bg="#4338ca",
            hover_bg="#2e334d",
            card_bg_top=(28, 32, 54),
            card_bg_bot=(16, 19, 34),
            card_rim_start=(199, 210, 254),
            card_rim_end=(109, 118, 184),
            spark_up="#818cf8",
        ),
    ),
    ColorScheme(
        id="violet",
        name="星云紫韵",
        description="优雅灵动的紫罗兰基调，辨识度出众",
        fluent_color="#7C3AED",
        swatch_light="#7c3aed",
        swatch_dark="#a78bfa",
        swatch_surface="#f1ebfe",
        light=_make_light_palette(
            scheme_id="violet",
            scheme_name="星云紫韵",
            page_bg="#f7f4fc",
            dialog_bg="#fcfaff",
            dialog_border="#ddd2f5",
            accent="#7c3aed",
            accent_hover="#6d28d9",
            table_alt="#f9f6fe",
            table_grid="#ebe3fa",
            table_header_bg="#f1ebfe",
            hover_bg="#ebe2fd",
            card_bg_top=(253, 251, 255),
            card_bg_bot=(243, 237, 255),
            card_rim_start=(255, 255, 255),
            card_rim_end=(168, 152, 208),
            proxy_up="#7c3aed",
        ),
        dark=_make_dark_palette(
            scheme_id="violet",
            scheme_name="星云紫韵",
            page_bg="#1f1b29",
            dialog_bg="#272234",
            dialog_border="#3e3654",
            accent="#a78bfa",
            accent_hover="#bba4fc",
            table_bg="#241f30",
            table_alt="#2c263b",
            table_grid="#39324d",
            table_header_bg="#1c1826",
            table_sel_bg="#6d28d9",
            hover_bg="#342d4a",
            card_bg_top=(36, 29, 54),
            card_bg_bot=(21, 17, 34),
            card_rim_start=(221, 214, 254),
            card_rim_end=(139, 118, 194),
            proxy_up="#a78bfa",
        ),
    ),
    ColorScheme(
        id="rose",
        name="绯樱珊瑚",
        description="温润明快的樱粉绯红点缀，温暖而克制",
        fluent_color="#D92D5D",
        swatch_light="#d92d5d",
        swatch_dark="#fb7185",
        swatch_surface="#fcebf0",
        light=_make_light_palette(
            scheme_id="rose",
            scheme_name="绯樱珊瑚",
            page_bg="#fcf4f6",
            dialog_bg="#fffafb",
            dialog_border="#f2d2dc",
            accent="#d92d5d",
            accent_hover="#be1e4b",
            table_alt="#fdf6f8",
            table_grid="#f8e3ea",
            table_header_bg="#fcebf0",
            hover_bg="#fae2e9",
            card_bg_top=(255, 251, 252),
            card_bg_bot=(254, 239, 244),
            card_rim_start=(255, 255, 255),
            card_rim_end=(214, 154, 172),
        ),
        dark=_make_dark_palette(
            scheme_id="rose",
            scheme_name="绯樱珊瑚",
            page_bg="#251b1f",
            dialog_bg="#2e2227",
            dialog_border="#4a353e",
            accent="#fb7185",
            accent_hover="#fc8b9c",
            table_bg="#2b2025",
            table_alt="#34272d",
            table_grid="#45333b",
            table_header_bg="#21181c",
            table_sel_bg="#be1e4b",
            hover_bg="#422c35",
            card_bg_top=(48, 29, 37),
            card_bg_bot=(29, 17, 22),
            card_rim_start=(254, 205, 211),
            card_rim_end=(184, 108, 128),
        ),
    ),
    ColorScheme(
        id="amber",
        name="暖阳琥珀",
        description="暖金蜂蜜质感，与奶蛙皮肤和暖纸风格自然融汇",
        fluent_color="#D97706",
        swatch_light="#b45309",
        swatch_dark="#fbbf24",
        swatch_surface="#faf0dc",
        light=_make_light_palette(
            scheme_id="amber",
            scheme_name="暖阳琥珀",
            page_bg="#fbf7f0",
            dialog_bg="#fffdf8",
            dialog_border="#ebd8b5",
            accent="#b45309",
            accent_hover="#92400e",
            table_alt="#fcf8ef",
            table_grid="#f4e6ca",
            table_header_bg="#faf0dc",
            hover_bg="#f7e8cb",
            card_bg_top=(255, 253, 247),
            card_bg_bot=(252, 242, 218),
            card_rim_start=(255, 255, 255),
            card_rim_end=(206, 174, 118),
            spark_up="#c2410c",
        ),
        dark=_make_dark_palette(
            scheme_id="amber",
            scheme_name="暖阳琥珀",
            page_bg="#231f18",
            dialog_bg="#2c261d",
            dialog_border="#473d2d",
            accent="#fbbf24",
            accent_hover="#fcd34d",
            table_bg="#29241b",
            table_alt="#322c21",
            table_grid="#423929",
            table_header_bg="#201c15",
            table_sel_bg="#b45309",
            hover_bg="#3e3525",
            card_bg_top=(46, 38, 24),
            card_bg_bot=(27, 22, 14),
            card_rim_start=(253, 230, 138),
            card_rim_end=(180, 142, 68),
            spark_up="#fbbf24",
        ),
    ),
    ColorScheme(
        id="slate",
        name="极简石墨",
        description="低饱和度中性灰阶，极简克制、专注信息本身",
        fluent_color="#475569",
        swatch_light="#475569",
        swatch_dark="#94a3b8",
        swatch_surface="#eceff3",
        light=_make_light_palette(
            scheme_id="slate",
            scheme_name="极简石墨",
            page_bg="#f4f5f7",
            dialog_bg="#fafbfc",
            dialog_border="#d5dce5",
            accent="#475569",
            accent_hover="#334155",
            table_alt="#f7f8fa",
            table_grid="#e5e9ef",
            table_header_bg="#eceff3",
            hover_bg="#e5e9ef",
            card_bg_top=(252, 253, 254),
            card_bg_bot=(241, 244, 248),
            card_rim_start=(255, 255, 255),
            card_rim_end=(148, 163, 184),
        ),
        dark=_make_dark_palette(
            scheme_id="slate",
            scheme_name="极简石墨",
            page_bg="#1e2024",
            dialog_bg="#26282e",
            dialog_border="#3c404a",
            accent="#94a3b8",
            accent_hover="#cbd5e1",
            table_bg="#23262b",
            table_alt="#2b2e35",
            table_grid="#383c45",
            table_header_bg="#1b1d21",
            table_sel_bg="#475569",
            hover_bg="#343842",
            card_bg_top=(34, 37, 44),
            card_bg_bot=(20, 22, 27),
            card_rim_start=(226, 232, 240),
            card_rim_end=(100, 116, 139),
        ),
    ),
)

_SCHEME_MAP: dict[str, ColorScheme] = {s.id: s for s in COLOR_SCHEMES}

_current_theme_mode: str = DEFAULT_THEME_MODE
_current_scheme_id: str = DEFAULT_COLOR_SCHEME
_current_accent_mode: str = DEFAULT_ACCENT_MODE
_current_custom_accent: str = DEFAULT_CUSTOM_ACCENT
_menu_hook_installed: bool = False
_fluent_hooks_installed: bool = False


def normalize_theme_mode(value: Optional[str]) -> str:
    v = str(value or DEFAULT_THEME_MODE).strip().lower()
    if v in ("auto", "light", "dark"):
        return v
    return DEFAULT_THEME_MODE


def normalize_accent_mode(value: Optional[str]) -> str:
    v = str(value or DEFAULT_ACCENT_MODE).strip().lower()
    if v in ("scheme", "system", "custom"):
        return v
    return DEFAULT_ACCENT_MODE


def normalize_hex_color(value: Optional[str], fallback: str = DEFAULT_CUSTOM_ACCENT) -> str:
    raw = str(value or "").strip()
    if raw and not raw.startswith("#") and len(raw) in (3, 6, 8):
        raw = f"#{raw}"
    c = QColor(raw)
    if c.isValid():
        return c.name(QColor.NameFormat.HexRgb).lower()
    fb = QColor(str(fallback or DEFAULT_CUSTOM_ACCENT).strip())
    if fb.isValid():
        return fb.name(QColor.NameFormat.HexRgb).lower()
    return DEFAULT_CUSTOM_ACCENT


def get_system_accent_color(fallback: Optional[str] = None) -> str:
    """读取 Windows 系统强调色；异常或不可用时安全回退。"""
    try:
        from qframelesswindow.utils import getSystemAccentColor

        c = getSystemAccentColor()
        if isinstance(c, QColor) and c.isValid():
            return c.name(QColor.NameFormat.HexRgb).lower()
    except Exception:
        pass
    if fallback:
        return normalize_hex_color(fallback)
    return normalize_hex_color(get_color_scheme().fluent_color)


def get_current_accent_mode() -> str:
    return _current_accent_mode


def get_current_custom_accent() -> str:
    return _current_custom_accent


def _relative_luminance(c: QColor) -> float:
    def _lin(ch: float) -> float:
        return ch / 12.92 if ch <= 0.03928 else ((ch + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c.redF()) + 0.7152 * _lin(c.greenF()) + 0.0722 * _lin(c.blueF())


def _contrast_fg_for(hex_color: str) -> str:
    """按 WCAG 相对亮度为填充型强调色背景返回高对比度前景色。"""
    c = QColor(normalize_hex_color(hex_color))
    lum = _relative_luminance(c)
    contrast_white = (1.0 + 0.05) / (lum + 0.05)
    contrast_dark = (lum + 0.05) / (0.015 + 0.05)
    return "#ffffff" if contrast_white >= contrast_dark else "#0f172a"


def _hsl_hex(h: float, s: float, l: float) -> str:
    c = QColor()
    l_clamped = max(0.0, min(1.0, l))
    if h < 0.0 or s < 0.05:
        v = int(round(l_clamped * 255))
        c.setRgb(v, v, v)
    else:
        c.setHslF(h % 1.0, max(0.0, min(1.0, s)), l_clamped)
    return c.name(QColor.NameFormat.HexRgb).lower()


def adapt_accent_for_mode(base_hex: str, *, dark: bool) -> tuple[str, str, str]:
    """保留所选强调色的色相，按浅/深模式自动微调亮度确保文本、图标与选中态清晰可读。

    返回 (accent, accent_hover, table_sel_bg)。
    """
    c = QColor(normalize_hex_color(base_hex))
    h = c.hslHueF()
    s = c.hslSaturationF()
    l = c.lightnessF()

    if dark:
        acc_l = max(0.60, min(0.78, l if 0.60 <= l <= 0.78 else (0.68 if l < 0.60 else 0.76)))
        acc_s = s if (h < 0.0 or s < 0.05) else max(0.42, min(0.92, s))
        hov_l = min(0.86, acc_l + 0.06)
        sel_l = max(0.34, min(0.48, l if 0.34 <= l <= 0.48 else 0.40))
        sel_s = s if (h < 0.0 or s < 0.05) else max(0.38, min(0.85, s))
        accent = _hsl_hex(h, acc_s, acc_l)
        accent_hover = _hsl_hex(h, acc_s, hov_l)
        table_sel_bg = _hsl_hex(h, sel_s, sel_l)
        return accent, accent_hover, table_sel_bg

    acc_l = max(0.24, min(0.46, l if 0.24 <= l <= 0.46 else (0.36 if l > 0.46 else 0.28)))
    acc_s = s if (h < 0.0 or s < 0.05) else max(0.40, min(0.92, s))
    hov_l = max(0.18, acc_l - 0.06)
    accent = _hsl_hex(h, acc_s, acc_l)
    accent_hover = _hsl_hex(h, acc_s, hov_l)
    return accent, accent_hover, accent


def resolve_effective_accent(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> dict[str, str]:
    """解析当前生效强调色元信息（支持 scheme / system / custom 与明暗自适应）。"""
    use_dark = is_dark_theme() if dark is None else bool(dark)
    scheme = get_color_scheme(scheme_id)
    mode = _current_accent_mode if accent_mode is None else normalize_accent_mode(accent_mode)
    custom_hex = _current_custom_accent if custom_accent is None else normalize_hex_color(custom_accent)

    if mode == "scheme":
        src_pal = scheme.dark if use_dark else scheme.light
        accent = str(src_pal["accent"])
        accent_hover = str(src_pal["accent_hover"])
        table_sel_bg = str(src_pal["table_sel_bg"])
        return {
            "mode": "scheme",
            "base_hex": normalize_hex_color(scheme.fluent_color),
            "fluent_color": normalize_hex_color(scheme.fluent_color),
            "accent": accent,
            "accent_hover": accent_hover,
            "accent_fg_on": _contrast_fg_for(accent),
            "table_sel_bg": table_sel_bg,
            "swatch_light": scheme.swatch_light,
            "swatch_dark": scheme.swatch_dark,
        }

    base_hex = get_system_accent_color(fallback=scheme.fluent_color) if mode == "system" else custom_hex
    light_acc, _, _ = adapt_accent_for_mode(base_hex, dark=False)
    dark_acc, _, _ = adapt_accent_for_mode(base_hex, dark=True)
    accent, accent_hover, table_sel_bg = adapt_accent_for_mode(base_hex, dark=use_dark)
    return {
        "mode": mode,
        "base_hex": base_hex,
        "fluent_color": light_acc,
        "accent": accent,
        "accent_hover": accent_hover,
        "accent_fg_on": _contrast_fg_for(accent),
        "table_sel_bg": table_sel_bg,
        "swatch_light": light_acc,
        "swatch_dark": dark_acc,
    }


def parse_theme_mode(value: Optional[str]):
    from qfluentwidgets import Theme

    v = normalize_theme_mode(value)
    if v == "auto":
        return Theme.AUTO
    return Theme.LIGHT if v == "light" else Theme.DARK


def normalize_color_scheme(scheme_id: Optional[str]) -> str:
    key = str(scheme_id or DEFAULT_COLOR_SCHEME).strip().lower()
    return key if key in _SCHEME_MAP else DEFAULT_COLOR_SCHEME


def list_color_schemes() -> list[ColorScheme]:
    return list(COLOR_SCHEMES)


def get_color_scheme(scheme_id: Optional[str] = None) -> ColorScheme:
    key = _current_scheme_id if scheme_id is None else normalize_color_scheme(scheme_id)
    return _SCHEME_MAP.get(key, _SCHEME_MAP[DEFAULT_COLOR_SCHEME])


def get_current_color_scheme_id() -> str:
    return _current_scheme_id


def get_current_theme_mode() -> str:
    return _current_theme_mode


def is_dark_theme() -> bool:
    try:
        from qfluentwidgets import isDarkTheme

        return bool(isDarkTheme())
    except Exception:
        return False


def get_palette(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> dict[str, object]:
    """返回当前（或指定）明暗模式、配色方案与强调色覆盖的完整语义色板。"""
    use_dark = is_dark_theme() if dark is None else bool(dark)
    scheme = get_color_scheme(scheme_id)
    pal = dict(scheme.dark if use_dark else scheme.light)
    eff = resolve_effective_accent(
        dark=use_dark,
        scheme_id=scheme.id,
        accent_mode=accent_mode,
        custom_accent=custom_accent,
    )
    pal["accent_mode"] = eff["mode"]
    pal["accent_base"] = eff["base_hex"]
    if eff["mode"] != "scheme":
        acc = eff["accent"]
        acc_hov = eff["accent_hover"]
        tbl_sel = eff["table_sel_bg"]
        pal["accent"] = acc
        pal["accent_hover"] = acc_hov
        pal["accent_fg_on"] = eff["accent_fg_on"]
        pal["accent_bg"] = _rgba(acc, 0.16 if use_dark else 0.10)
        pal["accent_border"] = _rgba(acc, 0.34 if use_dark else 0.26)
        pal["close_hover"] = _rgba(acc, 0.18 if use_dark else 0.12)
        pal["surface_alt"] = _rgba(acc, 0.055 if use_dark else 0.04)
        pal["list_hover"] = _rgba(acc, 0.14 if use_dark else 0.08)
        pal["list_sel"] = _rgba(acc, 0.22 if use_dark else 0.15)
        pal["table_header_fg"] = acc
        pal["table_sel_bg"] = tbl_sel
        pal["table_sel_fg"] = _contrast_fg_for(tbl_sel)
        pal["hover_bg"] = _rgba(acc, 0.20 if use_dark else 0.13)
        pal["card_glow"] = acc
        pal["titlebar_bg"] = _rgba(acc, 0.10 if use_dark else 0.065)
        pal["titlebar_solid"] = _blend_hex(
            str(pal["table_header_bg"]), acc, 0.085 if use_dark else 0.055
        )
        pal["titlebar_border"] = _rgba(acc, 0.22 if use_dark else 0.16)
        pal["nav_hover_bg"] = _rgba(acc, 0.12 if use_dark else 0.09)
        pal["nav_sel_bg"] = _rgba(acc, 0.18 if use_dark else 0.14)
        pal["nav_sel_border"] = _rgba(acc, 0.34 if use_dark else 0.28)
        pal["nav_sel_fg"] = acc
        pal["nav_indicator"] = acc
        pal["menu_hover"] = _rgba(acc, 0.18 if use_dark else 0.10)
        pal["menu_sel"] = _rgba(acc, 0.26 if use_dark else 0.16)
        pal["menu_sel_fg"] = acc
    return pal


def get_dialog_colors(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
) -> tuple[str, str, str, str]:
    """返回无边框弹窗通用四元组 (bg, text, sec, border)。"""
    p = get_palette(dark=dark, scheme_id=scheme_id)
    return (
        str(p["dialog_bg"]),
        str(p["text"]),
        str(p["subtext"]),
        str(p["dialog_border"]),
    )


def build_table_stylesheet(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    *,
    hide_indicator: bool = False,
) -> str:
    """生成全软件风格一致的 QTableWidget 样式表。"""
    p = get_palette(dark=dark, scheme_id=scheme_id)
    extra = "QTableWidget::indicator { width: 0; height: 0; }\n" if hide_indicator else ""
    return (
        f"QTableWidget {{\n"
        f"    background: {p['table_bg']}; color: {p['text']};\n"
        f"    alternate-background-color: {p['table_alt']};\n"
        f"    border: 1px solid {p['dialog_border']}; border-radius: 6px;\n"
        f"    gridline-color: {p['table_grid']};\n"
        f"}}\n"
        f"QTableWidget::item:selected {{ background: {p['table_sel_bg']}; color: {p['table_sel_fg']}; }}\n"
        f"{extra}"
        f"QHeaderView::section {{\n"
        f"    background: {p['table_header_bg']}; color: {p['table_header_fg']}; border: none;\n"
        f"    padding: 6px; font-weight: bold;\n"
        f"}}\n"
    )


def build_menu_stylesheet(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> str:
    """生成全软件统一的 RoundMenu / TrayMenu / ComboBoxMenu 主题样式表。"""
    p = get_palette(
        dark=dark,
        scheme_id=scheme_id,
        accent_mode=accent_mode,
        custom_accent=custom_accent,
    )
    return f"""
RoundMenu {{
    background-color: transparent;
    border: none;
}}

MenuActionListWidget {{
    border: 1px solid {p['menu_border']};
    border-radius: 9px;
    background-color: {p['menu_bg']};
    outline: none;
    font: 14px --FontFamilies;
}}

MenuActionListWidget[transparent=true] {{
    background-color: transparent;
}}

MenuActionListWidget::item {{
    padding-left: 10px;
    padding-right: 10px;
    border-radius: 5px;
    margin-left: 6px;
    margin-right: 6px;
    border: none;
    color: {p['text']};
}}

MenuActionListWidget::item:disabled {{
    padding-left: 10px;
    padding-right: 10px;
    border-radius: 5px;
    border: none;
    color: {p['muted_fg']};
}}

MenuActionListWidget::item:hover {{
    background-color: {p['menu_hover']};
    color: {p['text']};
}}

MenuActionListWidget::item:selected {{
    background-color: {p['menu_sel']};
    color: {p['menu_sel_fg']};
}}

MenuActionListWidget::item:selected:active {{
    background-color: {p['menu_sel']};
    color: {p['menu_sel_fg']};
}}

#commandListWidget {{
    border-color: {p['menu_border']};
}}

#completerListWidget[dropDown=true],
#commandListWidget[dropDown=true][long=false] {{
    border-top-left-radius: 0px;
    border-top-right-radius: 0px;
}}

#commandListWidget[dropDown=true][long=true] {{
    border-top-left-radius: 9px;
    border-top-right-radius: 0px;
}}

#commandListWidget[dropDown=false][long=true] {{
    border-bottom-left-radius: 9px;
    border-bottom-right-radius: 0px;
}}

#completerListWidget[dropDown=false],
#commandListWidget[dropDown=false][long=false] {{
    border-bottom-left-radius: 0px;
    border-bottom-right-radius: 0px;
}}

#completerListWidget::item,
#comboListWidget::item {{
    margin-top: 4px;
}}

#checkableListWidget::item {{
    padding-left: 36px;
}}
"""


def build_infobar_stylesheet(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> str:
    """生成全软件统一的 InfoBar (Toast) 主题样式表（100% 不透明语义底色，跟随 8 套配色与强调色）。"""
    p = get_palette(
        dark=dark,
        scheme_id=scheme_id,
        accent_mode=accent_mode,
        custom_accent=custom_accent,
    )
    is_dark = bool(p["dark"])
    dialog_bg = str(p["dialog_bg"])
    dialog_border = str(p["dialog_border"])
    text = str(p["text"])
    content_fg = _blend_hex(text, str(p["subtext"]), 0.22)
    accent = str(p["accent"])
    success_fg = str(p["success_fg"])
    warning_fg = str(p["warning_fg"])
    warning_fill = warning_fg if is_dark else "#d97706"
    error_fg = str(p["error_fg"])

    info_bg = _blend_hex(dialog_bg, accent, 0.14 if is_dark else 0.08)
    info_border = _blend_hex(dialog_border, accent, 0.45 if is_dark else 0.38)
    success_bg = _blend_hex(dialog_bg, success_fg, 0.15 if is_dark else 0.09)
    success_border = _blend_hex(dialog_border, success_fg, 0.42 if is_dark else 0.36)
    warning_bg = _blend_hex(dialog_bg, warning_fill, 0.15 if is_dark else 0.11)
    warning_border = _blend_hex(dialog_border, warning_fg, 0.42 if is_dark else 0.38)
    error_bg = _blend_hex(dialog_bg, error_fg, 0.17 if is_dark else 0.09)
    error_border = _blend_hex(dialog_border, error_fg, 0.46 if is_dark else 0.38)

    close_hover = str(p["close_hover"])
    close_pressed = _rgba(text, 0.14 if is_dark else 0.10)

    return f"""
InfoBar {{
    border: 1px solid {info_border};
    border-radius: 10px;
    background-color: {info_bg};
}}

#titleLabel {{
    font: 13px --FontFamilies;
    font-weight: 600;
    color: {text};
    background-color: transparent;
}}

#contentLabel {{
    font: 13px --FontFamilies;
    color: {content_fg};
    background-color: transparent;
}}

InfoBar[type="Info"] {{
    background-color: {info_bg};
    border: 1px solid {info_border};
}}

InfoBar[type="Success"] {{
    background-color: {success_bg};
    border: 1px solid {success_border};
}}

InfoBar[type="Warning"] {{
    background-color: {warning_bg};
    border: 1px solid {warning_border};
}}

InfoBar[type="Error"] {{
    background-color: {error_bg};
    border: 1px solid {error_border};
}}

InfoBarCloseButton,
InfoBar > TransparentToolButton {{
    background-color: transparent;
    border-radius: 6px;
}}

InfoBarCloseButton:hover,
InfoBar > TransparentToolButton:hover {{
    background-color: {close_hover};
}}

InfoBarCloseButton:pressed,
InfoBar > TransparentToolButton:pressed {{
    background-color: {close_pressed};
}}
"""


def build_dialog_stylesheet(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> str:
    """生成全软件统一的 MessageBox / MessageBoxBase / Dialog 主题样式表。"""
    p = get_palette(
        dark=dark,
        scheme_id=scheme_id,
        accent_mode=accent_mode,
        custom_accent=custom_accent,
    )
    is_dark = bool(p["dark"])
    dialog_bg = str(p["dialog_bg"])
    dialog_border = str(p["dialog_border"])
    btn_group_bg = str(p["titlebar_solid"])
    text = str(p["text"])
    subtext = str(p["subtext"])
    muted_fg = str(p["muted_fg"])
    accent = str(p["accent"])
    accent_fg_on = str(p["accent_fg_on"])

    cancel_bg = _blend_hex(dialog_bg, "#ffffff", 0.06) if is_dark else "#ffffff"
    cancel_hover = _blend_hex(cancel_bg, accent, 0.10 if is_dark else 0.06)
    cancel_pressed = _blend_hex(cancel_bg, accent, 0.16 if is_dark else 0.11)
    cancel_border_bottom = _blend_hex(
        dialog_border, "#ffffff" if is_dark else "#0f172a", 0.08 if is_dark else 0.18
    )
    cancel_disabled_bg = _blend_hex(dialog_bg, "#ffffff" if is_dark else "#000000", 0.025)

    return f"""
QDialog {{
    background-color: {dialog_bg};
}}

#buttonGroup {{
    background-color: {btn_group_bg};
    border-top: 1px solid {dialog_border};
    border-left: none;
    border-right: none;
    border-bottom: none;
}}

MessageBoxBase #buttonGroup,
MessageBox #buttonGroup {{
    border-bottom-left-radius: 12px;
    border-bottom-right-radius: 12px;
}}

#centerWidget {{
    border: 1px solid {dialog_border};
    border-radius: 12px;
    background-color: {dialog_bg};
}}

QLabel {{
    color: {text};
    background-color: transparent;
    border: none;
}}

QLabel#titleLabel {{
    font: 18px --FontFamilies;
    font-weight: 600;
    color: {text};
    padding: 0;
}}

#contentLabel {{
    padding: 0;
    font: 13px --FontFamilies;
    color: {_blend_hex(text, subtext, 0.18)};
    border: none;
    selection-background-color: {accent};
    selection-color: {accent_fg_on};
}}

QLabel#windowTitleLabel {{
    font: 12px --FontFamilies;
    color: {text};
    padding: 6px 6px;
    background-color: {btn_group_bg};
}}

#cancelButton {{
    color: {text};
    background: {cancel_bg};
    border: 1px solid {dialog_border};
    border-bottom: 1px solid {cancel_border_bottom};
    border-radius: 6px;
    font: 14px --FontFamilies;
    padding: 5px 9px 6px 9px;
    outline: none;
}}

#cancelButton:hover {{
    background: {cancel_hover};
}}

#cancelButton:pressed {{
    color: {subtext};
    background: {cancel_pressed};
    border-bottom: 1px solid {dialog_border};
}}

#cancelButton:disabled {{
    color: {muted_fg};
    background: {cancel_disabled_bg};
    border: 1px solid {dialog_border};
}}
"""


def build_message_dialog_stylesheet(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> str:
    """生成全软件统一的 MessageDialog 主题样式表。"""
    p = get_palette(
        dark=dark,
        scheme_id=scheme_id,
        accent_mode=accent_mode,
        custom_accent=custom_accent,
    )
    is_dark = bool(p["dark"])
    dialog_bg = str(p["dialog_bg"])
    dialog_border = str(p["dialog_border"])
    text = str(p["text"])
    muted_fg = str(p["muted_fg"])
    hover_bg = str(p["hover_bg"])
    pressed_bg = str(p["menu_sel"])
    mask_rgba = "rgba(0, 0, 0, 0.56)" if is_dark else "rgba(15, 23, 42, 0.28)"

    return f"""
QWidget {{
    background-color: {dialog_bg};
    border: 1px solid {dialog_border};
}}

QWidget#windowMask {{
    background-color: {mask_rgba};
    border: none;
}}

QLabel {{
    background-color: transparent;
    color: {text};
    font-family: --FontFamilies;
    border: none;
}}

QLabel#titleLabel {{
    font-size: 18px;
    font-weight: 600;
}}

QLabel#contentLabel {{
    font-size: 14px;
}}

QPushButton {{
    background-color: {p['surface']};
    color: {text};
    font: 14px --FontFamilies;
    border: 1px solid {dialog_border};
    border-radius: 6px;
}}

QPushButton:hover {{
    background-color: {hover_bg};
}}

QPushButton:pressed:hover {{
    background-color: {pressed_bg};
}}

QPushButton:disabled {{
    background-color: {p['muted_bg']};
    color: {muted_fg};
}}
"""


def build_tooltip_stylesheet(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> str:
    """生成全软件统一的 ToolTip 主题样式表。"""
    p = get_palette(
        dark=dark,
        scheme_id=scheme_id,
        accent_mode=accent_mode,
        custom_accent=custom_accent,
    )
    return f"""
ToolTip {{
    border-radius: 6px;
}}

ToolTip > #container {{
    border: 1px solid {p['dialog_border']};
    background-color: {p['dialog_bg']};
    border-radius: 6px;
}}

ToolTip > #container[transparent=true] {{
    background-color: transparent;
    border: 1px solid {p['dialog_border']};
}}

QLabel {{
    background-color: transparent;
    font: 12px --FontFamilies;
    border: none;
    color: {p['text']};
}}
"""


def build_teaching_tip_stylesheet(
    dark: Optional[bool] = None,
    scheme_id: Optional[str] = None,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
) -> str:
    """生成全软件统一的 TeachingTip / PopupTeachingTip 主题样式表。"""
    p = get_palette(
        dark=dark,
        scheme_id=scheme_id,
        accent_mode=accent_mode,
        custom_accent=custom_accent,
    )
    text = str(p["text"])
    content_fg = _blend_hex(text, str(p["subtext"]), 0.22)
    return f"""
#titleLabel {{
    font: 14px --FontFamilies;
    font-weight: 600;
    color: {text};
    background-color: transparent;
}}

#contentLabel {{
    font: 13px --FontFamilies;
    color: {content_fg};
    background-color: transparent;
}}
"""


def _infobar_safe_insets(parent: Optional[QWidget], default_margin: int = 24) -> tuple[int, int, int]:
    """计算 InfoBar 在宿主窗口内避开阴影留白与标题栏按钮的安全边距 (top, left, right)。"""
    if not isinstance(parent, QWidget):
        return (default_margin, 12, default_margin)
    outer = getattr(parent, "_outer", None)
    tbar = getattr(parent, "_title_bar", None)
    if outer is not None and tbar is not None and not tbar.isHidden():
        lay = parent.layout()
        m = lay.contentsMargins() if lay is not None else None
        mt = m.top() if m is not None else 0
        ml = m.left() if m is not None else 0
        mr = m.right() if m is not None else 0
        th = tbar.height() or tbar.sizeHint().height() or 44
        return (mt + th + 10, ml + 12, mr + 14)
    fluent_tbar = getattr(parent, "titleBar", None)
    if isinstance(fluent_tbar, QWidget) and not fluent_tbar.isHidden():
        th = fluent_tbar.height() or fluent_tbar.sizeHint().height() or 48
        return (max(default_margin, th + 8), 12, default_margin)
    return (default_margin, 12, default_margin)


def _sync_mask_geometry(mask_dlg) -> int:
    """将 MaskDialogBase 的遮罩贴合宿主 _outer 圆角区域，返回遮罩圆角半径。"""
    parent = mask_dlg.parent()
    if isinstance(parent, QWidget):
        outer = getattr(parent, "_outer", None)
        if isinstance(outer, QWidget) and not outer.isHidden():
            mask_dlg.windowMask.setGeometry(outer.geometry())
            return 0 if getattr(parent, "_is_maximized", False) else 12
    mask_dlg.windowMask.setGeometry(mask_dlg.rect())
    return 0


def _apply_mask_style(mask_dlg, color: QColor) -> None:
    radius = _sync_mask_geometry(mask_dlg)
    alpha = max(0.0, min(1.0, color.alpha() / 255.0))
    mask_dlg.windowMask.setStyleSheet(
        f"background: rgba({color.red()}, {color.green()}, {color.blue()}, {alpha:.3g});"
        f" border-radius: {radius}px;"
    )


def install_fluent_theme_hooks() -> None:
    """幂等挂接 qfluentwidgets 全局样式与绘制钩子，使菜单、Toast、弹窗与气泡统一跟随主题配色。"""
    global _menu_hook_installed, _fluent_hooks_installed
    if _fluent_hooks_installed:
        return
    try:
        from PySide6.QtCore import QPoint
        from qfluentwidgets.common.style_sheet import FluentStyleSheet, Theme
        from qfluentwidgets.components.dialog_box.mask_dialog_base import MaskDialogBase
        from qfluentwidgets.components.widgets.info_bar import (
            InfoBarIcon,
            InfoIconWidget,
            TopInfoBarManager,
            TopRightInfoBarManager,
        )
        from qfluentwidgets.components.widgets.menu import MenuItemDelegate
        from qfluentwidgets.components.widgets.teaching_tip import TeachTipBubble

        orig_content = FluentStyleSheet.content

        def _themed_content(self, theme=Theme.AUTO):
            dark = is_dark_theme() if theme == Theme.AUTO else (theme == Theme.DARK)
            if self is FluentStyleSheet.MENU:
                return build_menu_stylesheet(dark=dark)
            if self is FluentStyleSheet.INFO_BAR:
                return build_infobar_stylesheet(dark=dark)
            if self is FluentStyleSheet.DIALOG:
                return build_dialog_stylesheet(dark=dark)
            if self is FluentStyleSheet.MESSAGE_DIALOG:
                return build_message_dialog_stylesheet(dark=dark)
            if self is FluentStyleSheet.TOOL_TIP:
                return build_tooltip_stylesheet(dark=dark)
            if self is FluentStyleSheet.TEACHING_TIP:
                return build_teaching_tip_stylesheet(dark=dark)
            return orig_content(self, theme)

        FluentStyleSheet.content = _themed_content  # type: ignore[method-assign]

        orig_paint = MenuItemDelegate.paint

        def _themed_sep_paint(self, painter, option, index):
            if not self._isSeparator(index):
                return orig_paint(self, painter, option, index)
            painter.save()
            pal = get_palette()
            sep_c = QColor(str(pal["dialog_border"]))
            sep_c.setAlpha(150 if pal["dark"] else 180)
            pen = QPen(sep_c, 1)
            pen.setCosmetic(True)
            painter.setPen(pen)
            rect = option.rect
            painter.drawLine(0, rect.y() + 4, rect.width() + 12, rect.y() + 4)
            painter.restore()

        MenuItemDelegate.paint = _themed_sep_paint  # type: ignore[method-assign]

        orig_icon_paint = InfoIconWidget.paintEvent

        def _themed_info_icon_paint(self, e):
            if not isinstance(self.icon, InfoBarIcon):
                return orig_icon_paint(self, e)
            pal = get_palette()
            is_dark = bool(pal["dark"])
            if self.icon == InfoBarIcon.INFORMATION:
                bg_hex = str(pal["accent"])
                fg_hex = str(pal["accent_fg_on"])
            elif self.icon == InfoBarIcon.SUCCESS:
                bg_hex = str(pal["success_fg"])
                fg_hex = _contrast_fg_for(bg_hex)
            elif self.icon == InfoBarIcon.WARNING:
                bg_hex = str(pal["warning_fg"]) if is_dark else "#d97706"
                fg_hex = _contrast_fg_for(bg_hex)
            else:
                bg_hex = str(pal["error_fg"])
                fg_hex = _contrast_fg_for(bg_hex)

            painter = QPainter(self)
            painter.setRenderHints(
                QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform
            )
            rect = QRectF(10.0, 10.0, 16.0, 16.0)
            cx, cy = rect.center().x(), rect.center().y()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(parse_css_color(bg_hex))
            painter.drawEllipse(rect)

            fg_c = parse_css_color(fg_hex)
            pen = QPen(fg_c, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            if self.icon == InfoBarIcon.INFORMATION:
                painter.setBrush(fg_c)
                painter.drawEllipse(QRectF(cx - 1.05, cy - 4.75, 2.1, 2.1))
                painter.setPen(pen)
                painter.drawLine(QPointF(cx, cy - 1.0), QPointF(cx, cy + 4.0))
            elif self.icon == InfoBarIcon.SUCCESS:
                from PySide6.QtGui import QPainterPath

                path = QPainterPath()
                path.moveTo(cx - 3.6, cy + 0.1)
                path.lineTo(cx - 1.0, cy + 2.7)
                path.lineTo(cx + 3.8, cy - 2.4)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(pen)
                painter.drawPath(path)
            elif self.icon == InfoBarIcon.WARNING:
                painter.setPen(pen)
                painter.drawLine(QPointF(cx, cy - 4.1), QPointF(cx, cy + 0.6))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(fg_c)
                painter.drawEllipse(QRectF(cx - 1.05, cy + 2.5, 2.1, 2.1))
            else:
                painter.setPen(pen)
                painter.drawLine(QPointF(cx - 2.9, cy - 2.9), QPointF(cx + 2.9, cy + 2.9))
                painter.drawLine(QPointF(cx + 2.9, cy - 2.9), QPointF(cx - 2.9, cy + 2.9))
            painter.end()

        InfoIconWidget.paintEvent = _themed_info_icon_paint  # type: ignore[method-assign]

        orig_top_right_pos = TopRightInfoBarManager._pos

        def _safe_top_right_pos(self, infoBar, parentSize=None):
            try:
                p = infoBar.parent()
                if p is None or p not in self.infoBars or infoBar not in self.infoBars[p]:
                    return orig_top_right_pos(self, infoBar, parentSize)
                ps = parentSize or p.size()
                top, left, right = _infobar_safe_insets(p, self.margin)
                x = max(left, ps.width() - infoBar.width() - right)
                y = top
                idx = self.infoBars[p].index(infoBar)
                for bar in self.infoBars[p][:idx]:
                    y += bar.height() + self.spacing
                return QPoint(int(x), int(y))
            except Exception:
                return orig_top_right_pos(self, infoBar, parentSize)

        TopRightInfoBarManager._pos = _safe_top_right_pos  # type: ignore[method-assign]

        orig_top_pos = TopInfoBarManager._pos

        def _safe_top_pos(self, infoBar, parentSize=None):
            try:
                p = infoBar.parent()
                if p is None or p not in self.infoBars or infoBar not in self.infoBars[p]:
                    return orig_top_pos(self, infoBar, parentSize)
                ps = parentSize or p.size()
                top, left, _right = _infobar_safe_insets(p, self.margin)
                x = max(left, (ps.width() - infoBar.width()) // 2)
                y = top
                idx = self.infoBars[p].index(infoBar)
                for bar in self.infoBars[p][:idx]:
                    y += bar.height() + self.spacing
                return QPoint(int(x), int(y))
            except Exception:
                return orig_top_pos(self, infoBar, parentSize)

        TopInfoBarManager._pos = _safe_top_pos  # type: ignore[method-assign]

        def _themed_tip_bubble_paint(self, e):
            painter = QPainter(self)
            painter.setRenderHints(QPainter.RenderHint.Antialiasing)
            pal = get_palette()
            painter.setBrush(parse_css_color(str(pal["dialog_bg"]), "#f8f8f8"))
            painter.setPen(parse_css_color(str(pal["dialog_border"]), "#d4e1f0"))
            self.manager.draw(self, painter)

        TeachTipBubble.paintEvent = _themed_tip_bubble_paint  # type: ignore[method-assign]

        orig_set_mask_color = MaskDialogBase.setMaskColor

        def _themed_set_mask_color(self, color: QColor):
            c = QColor(color) if not isinstance(color, QColor) else QColor(color)
            if not c.isValid():
                return orig_set_mask_color(self, color)
            self._last_mask_color = c
            try:
                _apply_mask_style(self, c)
            except Exception:
                orig_set_mask_color(self, color)

        MaskDialogBase.setMaskColor = _themed_set_mask_color  # type: ignore[method-assign]

        orig_mask_resize = MaskDialogBase.resizeEvent

        def _themed_mask_resize(self, e):
            orig_mask_resize(self, e)
            try:
                c = getattr(self, "_last_mask_color", None)
                if isinstance(c, QColor) and c.isValid():
                    _apply_mask_style(self, c)
                else:
                    _sync_mask_geometry(self)
            except Exception:
                pass

        MaskDialogBase.resizeEvent = _themed_mask_resize  # type: ignore[method-assign]

        _menu_hook_installed = True
        _fluent_hooks_installed = True
    except Exception:
        pass


def install_menu_theme_hook() -> None:
    """兼容入口：安装包含菜单、Toast、弹窗与气泡在内的全部 Fluent 主题钩子。"""
    install_fluent_theme_hooks()


def set_themed_label_style(widget: QWidget, color: str, *, extra_qss: str = "") -> None:
    """安全设置标签主题色，同步 FluentLabelBase lightColor/darkColor 并防止被 themeChanged/updateStyleSheet 覆盖。"""
    extra = f" {extra_qss.strip()}" if extra_qss and extra_qss.strip() else ""
    try:
        from qfluentwidgets import setCustomStyleSheet
        from qfluentwidgets.common.style_sheet import styleSheetManager

        c = parse_css_color(color, fallback="#1a1f2c")
        if hasattr(widget, "_lightColor") and hasattr(widget, "_darkColor"):
            widget._lightColor = c
            widget._darkColor = c
        if widget in styleSheetManager.widgets:
            qss = f"FluentLabelBase {{ color: {color}; background: transparent;{extra} }}"
            setCustomStyleSheet(widget, qss, qss)
            return
    except Exception:
        pass
    widget.setStyleSheet(f"color: {color}; background: transparent;{extra}")


def make_color_dot_icon(
    light_hex: str,
    dark_hex: Optional[str] = None,
    size: int = 16,
) -> QIcon:
    """绘制抗锯齿 2x HiDPI 圆形色点图标，用于右键菜单配色与强调色项。"""
    scale = 2
    px = max(12, int(size))
    pm = QPixmap(px * scale, px * scale)
    pm.setDevicePixelRatio(scale)
    pm.fill(Qt.GlobalColor.transparent)

    c_light = QColor(normalize_hex_color(light_hex))
    c_dark = QColor(normalize_hex_color(dark_hex)) if dark_hex else c_light

    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    rect = QRectF(1.5, 1.5, px - 3.0, px - 3.0)
    painter.setPen(Qt.PenStyle.NoPen)
    if c_light != c_dark:
        painter.setBrush(c_light)
        painter.drawPie(rect, 90 * 16, 180 * 16)
        painter.setBrush(c_dark)
        painter.drawPie(rect, -90 * 16, 180 * 16)
    else:
        painter.setBrush(c_light)
        painter.drawEllipse(rect)

    rim = QColor(255, 255, 255, 170) if is_dark_theme() else QColor(15, 23, 42, 65)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(rim, 1.0))
    painter.drawEllipse(rect)
    painter.end()
    return QIcon(pm)


def is_windows_taskbar_dark() -> bool:
    """检测 Windows 任务栏当前是否为深色（读取 SystemUsesLightTheme，0 表示深色）。"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "SystemUsesLightTheme")
            return int(val) == 0
    except Exception:
        return False


def tint_icon_pixmap(
    icon_or_path,
    color: QColor | str,
    size: int = 18,
    scale: int = 2,
) -> QPixmap:
    """将单色/剪影图标按目标颜色高 DPI 重着色，保留原透明通道。"""
    src_icon = icon_or_path if isinstance(icon_or_path, QIcon) else QIcon(str(icon_or_path or ""))
    px = max(8, int(size))
    dpr = max(1, int(scale))
    out = QPixmap(px * dpr, px * dpr)
    out.setDevicePixelRatio(dpr)
    out.fill(Qt.GlobalColor.transparent)
    if src_icon.isNull():
        return out

    src_pm = src_icon.pixmap(px * dpr, px * dpr)
    if src_pm.isNull():
        return out
    src_pm.setDevicePixelRatio(dpr)

    painter = QPainter(out)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawPixmap(0, 0, px, px, src_pm)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(0, 0, px, px, parse_css_color(color, fallback="#1a1f2c"))
    painter.end()
    return out


def make_tinted_icon(
    icon_or_path,
    color: QColor | str,
    sizes: tuple[int, ...] = (16, 20, 24, 32),
) -> QIcon:
    """生成多尺寸重着色 QIcon（适用于 Windows 任务栏托盘图标与窗口标题栏）。"""
    src_icon = icon_or_path if isinstance(icon_or_path, QIcon) else QIcon(str(icon_or_path or ""))
    if src_icon.isNull():
        return QIcon()
    out = QIcon()
    for sz in sizes:
        pm = tint_icon_pixmap(src_icon, color, size=sz, scale=2)
        if not pm.isNull():
            out.addPixmap(pm)
    return out


def apply_app_theme(
    theme_mode: Optional[str] = None,
    color_scheme: Optional[str] = None,
    *,
    accent_mode: Optional[str] = None,
    custom_accent: Optional[str] = None,
    cfg=None,
    save: bool = False,
    set_theme_fn=None,
    set_theme_color_fn=None,
) -> tuple[str, str]:
    """统一应用全局明暗主题、配色方案与强调色覆盖（同时变化时尽量单次 QSS 刷新）。"""
    global _current_theme_mode, _current_scheme_id, _current_accent_mode, _current_custom_accent

    install_fluent_theme_hooks()

    mode_changed = theme_mode is not None
    scheme_changed = color_scheme is not None
    accent_mode_changed = accent_mode is not None
    custom_accent_changed = custom_accent is not None
    accent_changed = accent_mode_changed or custom_accent_changed

    if mode_changed:
        _current_theme_mode = normalize_theme_mode(theme_mode)
    if scheme_changed:
        _current_scheme_id = normalize_color_scheme(color_scheme)
    if accent_mode_changed:
        _current_accent_mode = normalize_accent_mode(accent_mode)
    if custom_accent_changed:
        _current_custom_accent = normalize_hex_color(custom_accent, fallback=_current_custom_accent)

    if save and cfg is not None:
        ui_updates: dict[str, str] = {}
        if mode_changed:
            ui_updates["theme"] = _current_theme_mode
        if scheme_changed:
            ui_updates["color_scheme"] = _current_scheme_id
        if accent_mode_changed:
            ui_updates["accent_mode"] = _current_accent_mode
        if custom_accent_changed:
            ui_updates["custom_accent"] = _current_custom_accent
        if ui_updates:
            try:
                if hasattr(cfg, "write_many"):
                    cfg.write_many({"ui": ui_updates})
                else:
                    for k, v in ui_updates.items():
                        cfg.write("ui", k, v)
            except Exception:
                pass

    try:
        from qfluentwidgets import setTheme, setThemeColor
        from qfluentwidgets.common.config import qconfig
        from qfluentwidgets.common.style_sheet import updateStyleSheet

        eff_set_theme = set_theme_fn or setTheme
        eff_set_color = set_theme_color_fn or setThemeColor
        eff = resolve_effective_accent(
            scheme_id=_current_scheme_id,
            accent_mode=_current_accent_mode,
            custom_accent=_current_custom_accent,
        )
        new_qcolor = QColor(eff["fluent_color"])
        prev_qcolor = qconfig.themeColor.value
        same_fluent_color = (
            isinstance(prev_qcolor, QColor)
            and prev_qcolor.isValid()
            and prev_qcolor.name().lower() == new_qcolor.name().lower()
        )

        if mode_changed and (scheme_changed or accent_changed):
            qconfig.set(qconfig.themeColor, new_qcolor, save=False)
            eff_set_theme(parse_theme_mode(_current_theme_mode), save=False)
            if same_fluent_color:
                qconfig.themeColorChanged.emit(new_qcolor)
        elif scheme_changed or accent_changed:
            eff_set_color(new_qcolor, save=False)
            if same_fluent_color:
                # 仅切换底层配色方案而自定义/系统强调色未变时，qconfig.set 不会触发信号，手动通知刷新
                updateStyleSheet()
                qconfig.themeColorChanged.emit(new_qcolor)
        elif mode_changed:
            eff_set_theme(parse_theme_mode(_current_theme_mode), save=False)
    except Exception:
        pass

    return _current_theme_mode, _current_scheme_id


def _disconnect_theme_cb(cb):
    try:
        from qfluentwidgets.common.config import qconfig

        try:
            qconfig.themeChanged.disconnect(cb)
        except Exception:
            pass
        try:
            qconfig.themeColorChanged.disconnect(cb)
        except Exception:
            pass
    except Exception:
        pass


def connect_theme_watcher(widget: QWidget, callback_or_method: str | Callable) -> Optional[Callable]:
    """弱引用监听全局明暗主题与配色方案变更，销毁时自动解绑且绝不强捕获 widget。"""
    try:
        from qfluentwidgets.common.config import qconfig

        weak_w = weakref.ref(widget)
        is_name = isinstance(callback_or_method, str)

        def _cb(*_):
            obj = weak_w()
            if obj is None:
                _disconnect_theme_cb(_cb)
                return
            try:
                if is_name:
                    fn = getattr(obj, callback_or_method, None)
                    if callable(fn):
                        fn()
                elif callable(callback_or_method):
                    callback_or_method(obj)
            except RuntimeError:
                _disconnect_theme_cb(_cb)

        watchers = getattr(widget, "_theme_watch_cbs", None)
        if watchers is None:
            watchers = []
            setattr(widget, "_theme_watch_cbs", watchers)
        watchers.append(_cb)
        # 兼容既有代码/测试可能访问 _theme_watch_cb
        setattr(widget, "_theme_watch_cb", _cb)

        qconfig.themeChanged.connect(_cb)
        qconfig.themeColorChanged.connect(_cb)
        widget.destroyed.connect(lambda *_a, cb=_cb: _disconnect_theme_cb(cb))
        return _cb
    except Exception:
        return None
