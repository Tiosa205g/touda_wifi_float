"""统一自绘矢量窗口控制按钮（最小化 / 最大化 / 还原 / 关闭）。

特点：
- 基于 qframelesswindow 的 TitleBarButton，无缝兼容 Win11 Snap Layout（HTMAXBUTTON）与拖拽区计算
- 全部采用矢量绘制并按 devicePixelRatio 像素中心对齐，彻底消除 Unicode 字形差异与 SVG 拉伸偏移
- 严格区分正常 / 悬浮 / 按压三态与关闭红底语义反馈，且支持浅深主题与自定义强调色板同步
"""

from __future__ import annotations

from typing import Literal, Optional

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from qframelesswindow.titlebar.title_bar_buttons import (
    TitleBarButton,
    TitleBarButtonState,
)

from ui.theme import get_palette, parse_css_color

ControlButtonKind = Literal["min", "max", "close"]

_DEFAULT_TOOLTIPS: dict[str, str] = {
    "min": "最小化",
    "max": "最大化",
    "close": "关闭",
}


def _snap_half(val: float, dpr: float) -> float:
    """将逻辑坐标对齐到物理像素中心（避免 1px 描边在 1x/HiDPI 下发虚或粗细不均）。"""
    scale = max(1.0, float(dpr or 1.0))
    return (round(val * scale - 0.5) + 0.5) / scale


class WindowControlButton(TitleBarButton):
    """统一矢量窗口控制按钮（最小化 / 最大化-还原 / 关闭）。"""

    def __init__(
        self,
        kind: ControlButtonKind,
        parent=None,
        *,
        radius: float = 0.0,
        bottom_inset: int = 0,
        icon_size: float = 10.0,
        cursor: Qt.CursorShape = Qt.ArrowCursor,
    ):
        if kind not in ("min", "max", "close"):
            raise ValueError(f"Unsupported WindowControlButton kind: {kind!r}")
        super().__init__(parent=parent)
        self._kind: ControlButtonKind = kind
        self._is_max: bool = False
        self._radius: float = float(radius)
        self._bottom_inset: int = int(bottom_inset)
        self._icon_size: float = float(icon_size)
        self.setFocusPolicy(Qt.NoFocus)
        self.setCursor(cursor)
        self.setToolTip(_DEFAULT_TOOLTIPS[kind])
        self.apply_theme()

    @property
    def kind(self) -> ControlButtonKind:
        return self._kind

    @property
    def is_maximized(self) -> bool:
        return self._is_max

    def setMaxState(self, isMax: bool):
        """同步最大化/还原状态与提示文案（兼容 TitleBarBase.eventFilter）。"""
        flag = bool(isMax)
        self._is_max = flag
        if self._kind == "max":
            self.setToolTip("还原" if flag else "最大化")
        self.setState(TitleBarButtonState.NORMAL)

    def apply_theme(self, palette: Optional[dict] = None, *, variant: str = "dialog"):
        """根据当前语义色板刷新正常 / 悬浮 / 按压三态颜色。"""
        p = palette if palette is not None else get_palette()
        is_dark = bool(p.get("dark", False))
        fg_full = parse_css_color(
            p.get("text"),
            fallback="#f1f5f9" if is_dark else "#1a1f2c",
        )
        fg_normal = QColor(fg_full)
        fg_normal.setAlpha(220 if variant == "titlebar" else 196)
        fg_pressed = QColor(fg_full)
        fg_pressed.setAlpha(185)

        hover_bg = parse_css_color(p.get("close_hover"), fallback="#d4e1f0")
        pressed_bg = QColor(hover_bg)
        pressed_bg.setAlpha(min(255, int(hover_bg.alpha() * 1.55) + 12))

        if self._kind == "close":
            self.setNormalColor(fg_normal)
            self.setHoverColor(QColor("#ffffff"))
            self.setPressedColor(QColor(255, 255, 255, 230))
            self.setNormalBackgroundColor(QColor(0, 0, 0, 0))
            self.setHoverBackgroundColor(QColor("#c42b1c"))
            self.setPressedBackgroundColor(QColor("#b1271a" if is_dark else "#a82216"))
        else:
            self.setNormalColor(fg_normal)
            self.setHoverColor(fg_full)
            self.setPressedColor(fg_pressed)
            self.setNormalBackgroundColor(QColor(0, 0, 0, 0))
            self.setHoverBackgroundColor(hover_bg)
            self.setPressedBackgroundColor(pressed_bg)

    def mouseReleaseEvent(self, e):
        if self._state == TitleBarButtonState.PRESSED:
            pos = e.position().toPoint() if hasattr(e, "position") else e.pos()
            next_state = (
                TitleBarButtonState.HOVER
                if self.rect().contains(pos)
                else TitleBarButtonState.NORMAL
            )
            self.setState(next_state)
        super().mouseReleaseEvent(e)

    def mouseDoubleClickEvent(self, e):
        # 吞掉双击事件，防止双击最大化/关闭按钮二次触发或冒泡到标题栏
        e.accept()

    def hideEvent(self, e):
        if self._state != TitleBarButtonState.NORMAL:
            self.setState(TitleBarButtonState.NORMAL)
        super().hideEvent(e)

    def changeEvent(self, e):
        if e.type() == QEvent.EnabledChange and not self.isEnabled():
            self.setState(TitleBarButtonState.NORMAL)
        super().changeEvent(e)

    def paintEvent(self, e):
        painter = QPainter(self)
        color, bg_color = self._getColors()

        bg_rect = QRectF(self.rect())
        if self._bottom_inset > 0:
            bg_rect.adjust(0.0, 0.0, 0.0, -float(self._bottom_inset))

        # ── 背景绘制 ──
        if bg_color.alpha() > 0:
            painter.setPen(Qt.NoPen)
            painter.setBrush(bg_color)
            if self._radius > 0.0:
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.drawRoundedRect(bg_rect, self._radius, self._radius)
            else:
                painter.drawRect(bg_rect)

        # ── 矢量图标绘制（严格居中、等比、无拉伸） ──
        dpr = float(self.devicePixelRatioF() or 1.0)
        cx = bg_rect.center().x()
        cy = bg_rect.center().y()
        s = self._icon_size
        # 下限 1.1px 避开 Qt 光栅引擎 1.0px RoundCap 斜线的纵向偏长渲染瑕疵，同时让小尺寸弹窗更清晰
        stroke = max(1.1, round(s * 0.115, 2))

        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setBrush(Qt.NoBrush)
        pen = QPen(color, stroke, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        painter.setPen(pen)

        if self._kind == "min":
            half_w = s * 0.47
            y = _snap_half(cy, dpr)
            painter.drawLine(QPointF(cx - half_w, y), QPointF(cx + half_w, y))
        elif self._kind == "max":
            if not self._is_max:
                box = s * 0.92
                x0 = _snap_half(cx - box * 0.5, dpr)
                y0 = _snap_half(cy - box * 0.5, dpr)
                x1 = _snap_half(x0 + box, dpr)
                y1 = _snap_half(y0 + box, dpr)
                r = s * 0.16
                painter.drawRoundedRect(QRectF(x0, y0, x1 - x0, y1 - y0), r, r)
            else:
                front_sz = s * 0.76
                r_front = s * 0.13
                fx0 = _snap_half(cx - s * 0.48, dpr)
                fy1 = _snap_half(cy + s * 0.48, dpr)
                fx1 = _snap_half(fx0 + front_sz, dpr)
                fy0 = _snap_half(fy1 - front_sz, dpr)

                off = max(2.0, round(s * 0.20))
                bx0 = _snap_half(fx0 + off, dpr)
                by0 = _snap_half(fy0 - off, dpr)
                bx1 = _snap_half(fx1 + off, dpr)
                by1 = _snap_half(fy1 - off, dpr)
                r_back = s * 0.18
                r_bend = min(1.0, off * 0.5)

                # 先绘后层右上露边路径，与前层边框自然衔接且无重叠残影
                back_path = QPainterPath()
                back_path.moveTo(QPointF(bx0, fy0))
                back_path.lineTo(QPointF(bx0, by0 + r_bend))
                back_path.quadTo(QPointF(bx0, by0), QPointF(bx0 + r_bend, by0))
                back_path.lineTo(QPointF(bx1 - r_back, by0))
                back_path.quadTo(QPointF(bx1, by0), QPointF(bx1, by0 + r_back))
                back_path.lineTo(QPointF(bx1, by1 - r_bend))
                back_path.quadTo(QPointF(bx1, by1), QPointF(bx1 - r_bend, by1))
                back_path.lineTo(QPointF(fx1, by1))
                painter.drawPath(back_path)

                painter.drawRoundedRect(
                    QRectF(fx0, fy0, fx1 - fx0, fy1 - fy0),
                    r_front,
                    r_front,
                )
        else:
            d = s * 0.45
            painter.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
            painter.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))

        painter.end()
