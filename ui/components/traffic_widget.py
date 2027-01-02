"""悬浮球实时流量展示组件：迷你波形图、常驻网速胶囊与悬停详细浮卡。"""

from __future__ import annotations

import sys
import weakref
from typing import Optional, Sequence

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from src.traffic_monitor import (
    ProxyTrafficSnapshot,
    TrafficRate,
    TrafficSnapshot,
    format_bytes,
    format_speed,
    format_speed_pill,
)
from ui.skins.base import status_palette
from ui.theme import connect_theme_watcher, get_palette


def _is_dark() -> bool:
    try:
        from qfluentwidgets import isDarkTheme

        return bool(isDarkTheme())
    except Exception:
        return False


def _connect_weak_theme(widget: QWidget, method_name: str):
    """弱引用绑定全局明暗主题与配色方案变更，避免窗口销毁后触发悬空回调。"""
    connect_theme_watcher(widget, method_name)


def _resolve_shortcut_icon(icon_obj):
    """解析快捷入口图标：支持 FluentIconBase 或默认回退 FIF.APPLICATION。"""
    if icon_obj is not None and hasattr(icon_obj, "icon"):
        return icon_obj
    try:
        from qfluentwidgets import FluentIcon as FIF

        if isinstance(icon_obj, str) and icon_obj.strip():
            cand = getattr(FIF, icon_obj.strip().upper(), None)
            if cand is not None:
                return cand
        return FIF.APPLICATION
    except Exception:
        return None


class TrafficSparkline(QWidget):
    """近 30 秒实时网速迷你折线图（下行渐变面积 + 上行折线 + 峰值标尺）。"""

    def __init__(
        self,
        down_color: QColor | None = None,
        up_color: QColor | None = None,
        height: int = 40,
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent)
        self._down_series: tuple[float, ...] = ()
        self._up_series: tuple[float, ...] = ()
        self._down_color = down_color or QColor(16, 185, 129)
        self._up_color = up_color or QColor(56, 189, 248)
        self._dark = _is_dark()
        self._bg_color: Optional[QColor] = None
        self._border_color: Optional[QColor] = None
        self._grid_color: Optional[QColor] = None
        self._text_color: Optional[QColor] = None
        self.setFixedHeight(height)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setAttribute(Qt.WA_TranslucentBackground)
        _connect_weak_theme(self, "refresh_theme")

    def refresh_theme(self):
        self._dark = _is_dark()
        self.update()

    def set_theme(self, dark: bool):
        self._dark = bool(dark)
        self._bg_color = None
        self._border_color = None
        self._grid_color = None
        self._text_color = None
        self.update()

    def set_style(
        self,
        *,
        dark: bool,
        bg: Optional[QColor] = None,
        border: Optional[QColor] = None,
        grid: Optional[QColor] = None,
        text: Optional[QColor] = None,
        down_color: Optional[QColor] = None,
        up_color: Optional[QColor] = None,
    ):
        self._dark = bool(dark)
        self._bg_color = QColor(bg) if bg is not None else None
        self._border_color = QColor(border) if border is not None else None
        self._grid_color = QColor(grid) if grid is not None else None
        self._text_color = QColor(text) if text is not None else None
        if down_color is not None:
            self._down_color = QColor(down_color)
        if up_color is not None:
            self._up_color = QColor(up_color)
        self.update()

    def set_series(self, down: Sequence[float], up: Sequence[float]):
        self._down_series = tuple(max(0.0, float(v)) for v in down)
        self._up_series = tuple(max(0.0, float(v)) for v in up)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        bg = (
            self._bg_color
            if self._bg_color is not None
            else (QColor(255, 255, 255, 14) if self._dark else QColor(15, 23, 42, 10))
        )
        bd = (
            self._border_color
            if self._border_color is not None
            else (QColor(255, 255, 255, 24) if self._dark else QColor(15, 23, 42, 22))
        )
        painter.setPen(QPen(bd, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 6.0, 6.0)

        plot = rect.adjusted(4.0, 5.0, -4.0, -4.0)
        if plot.width() <= 4.0 or plot.height() <= 4.0:
            return

        # 中线辅助栅格
        grid_c = (
            self._grid_color
            if self._grid_color is not None
            else (QColor(255, 255, 255, 18) if self._dark else QColor(15, 23, 42, 18))
        )
        grid_pen = QPen(grid_c, 0.8, Qt.DashLine)
        painter.setPen(grid_pen)
        mid_y = plot.top() + plot.height() * 0.5
        painter.drawLine(QPointF(plot.left(), mid_y), QPointF(plot.right(), mid_y))

        n = max(len(self._down_series), len(self._up_series))
        peak = max(
            max(self._down_series, default=0.0),
            max(self._up_series, default=0.0),
            1024.0,  # 最低标尺 1 KB/s，避免极小噪点顶满画布
        )
        scale_max = peak * 1.15

        if n >= 2:
            self._paint_curve(painter, plot, self._down_series, scale_max, self._down_color, fill=True)
            self._paint_curve(painter, plot, self._up_series, scale_max, self._up_color, fill=False)

        # 右上角峰值标尺
        scale_txt = format_speed(peak, compact=True)
        font = QFont(painter.font())
        font.setPointSizeF(7.5)
        painter.setFont(font)
        txt_c = (
            self._text_color
            if self._text_color is not None
            else (QColor(180, 190, 204, 195) if self._dark else QColor(71, 85, 105, 195))
        )
        painter.setPen(txt_c)
        painter.drawText(
            rect.adjusted(4.0, 2.0, -5.0, -2.0),
            Qt.AlignTop | Qt.AlignRight,
            scale_txt,
        )

    @staticmethod
    def _paint_curve(
        painter: QPainter,
        plot: QRectF,
        values: Sequence[float],
        scale_max: float,
        color: QColor,
        fill: bool,
    ):
        if len(values) < 2:
            return
        step_x = plot.width() / float(len(values) - 1)
        pts: list[QPointF] = []
        for idx, v in enumerate(values):
            x = plot.left() + idx * step_x
            ratio = max(0.0, min(1.0, v / scale_max))
            y = plot.bottom() - ratio * plot.height()
            pts.append(QPointF(x, y))

        line_path = QPainterPath(pts[0])
        for i in range(1, len(pts)):
            prev = pts[i - 1]
            cur = pts[i]
            cx = (prev.x() + cur.x()) * 0.5
            line_path.cubicTo(QPointF(cx, prev.y()), QPointF(cx, cur.y()), cur)

        if fill:
            area = QPainterPath(line_path)
            area.lineTo(QPointF(pts[-1].x(), plot.bottom()))
            area.lineTo(QPointF(pts[0].x(), plot.bottom()))
            area.closeSubpath()
            grad = QLinearGradient(plot.topLeft(), plot.bottomLeft())
            c_top = QColor(color)
            c_top.setAlpha(95)
            c_bot = QColor(color)
            c_bot.setAlpha(6)
            grad.setColorAt(0.0, c_top)
            grad.setColorAt(1.0, c_bot)
            painter.save()
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(grad))
            painter.drawPath(area)
            painter.restore()

        painter.save()
        pen = QPen(color, 1.5)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(line_path)
        painter.restore()


class TrafficCapsule(QWidget):
    """悬浮球常驻紧凑网速胶囊（无焦点顶置透明工具窗，视觉材质与当前皮肤联动）。

    - 预留 6px 透明外投影边距，使胶囊拥有与悬浮球一致的立体浮空光影；
    - 单行/双行保持统一视觉宽度 112px（画布宽 124px），避免启停代理或跨屏 DPI 切换时尺寸忽大忽小；
    - 未开启代理插件：视觉尺寸 112×22（画布 124×34）；
    - 已开启代理插件：视觉尺寸 112×40（画布 124×52），双行呈现本机 + WebVPN 代理速率。
    """

    hoveredChanged = Signal(bool)
    clicked = Signal()
    contextMenuRequested = Signal(QPoint)

    _SHADOW_PAD = 6
    _SINGLE_SIZE = QSize(124, 34)
    _DUAL_SIZE = QSize(124, 52)
    _IDLE_THRESHOLD_BPS = 512.0

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("TrafficCapsule")
        self.setWindowFlags(
            Qt.WindowStaysOnTopHint
            | Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)

        self._dark = _is_dark()
        self._hovered = False
        self._skin_id = "crystal"
        self._wifi_progress = 100.0
        self._wifi_state = "已登录"
        self._is_active = False

        self._sys_up_text = "0B"
        self._sys_down_text = "0B"
        self._sys_up_zero = True
        self._sys_down_zero = True
        self._has_proxy = False
        self._proxy_running = False
        self._proxy_up_text = "0B"
        self._proxy_down_text = "0B"
        self._proxy_up_zero = True
        self._proxy_down_zero = True
        self._proxy_status_text = ""
        self._screen_watched = False

        self.setFixedSize(self._SINGLE_SIZE)
        _connect_weak_theme(self, "refresh_theme")

    def shadow_pad(self) -> int:
        """胶囊外围透明投影留白像素（供宿主按视觉边缘精确对齐）。"""
        return self._SHADOW_PAD

    def expected_size(self) -> QSize:
        """返回当前模式下的标准逻辑尺寸（不受跨屏 DPI 漂移影响）。"""
        return QSize(self._DUAL_SIZE if self._has_proxy else self._SINGLE_SIZE)

    def set_has_proxy(self, has_proxy: bool) -> bool:
        """同步预设是否存在代理流量行（用于启动及插件启停时避免先小后大跳变）。"""
        flag = bool(has_proxy)
        old = self._has_proxy
        self._has_proxy = flag
        if not flag:
            self._proxy_running = False
            self._proxy_status_text = ""
        elif not self._proxy_running and not self._proxy_status_text:
            self._proxy_status_text = "未启动"
        target_size = self.expected_size()
        resized = self.size() != target_size or old != flag
        self._enforce_logical_size()
        if resized:
            self.update()
        return resized

    def _connect_screen_watcher(self):
        if self._screen_watched:
            return
        wh = self.windowHandle()
        if wh is None:
            return
        self._screen_watched = True
        weak_self = weakref.ref(self)

        def _on_scr(screen):
            obj = weak_self()
            if obj is not None:
                obj._on_screen_changed(screen)

        self._screen_watch_cb = _on_scr
        try:
            wh.screenChanged.connect(_on_scr)
        except Exception:
            self._screen_watched = False

    def _on_screen_changed(self, screen=None):
        self._enforce_logical_size(screen)
        weak_self = weakref.ref(self)

        def _post_dpi():
            obj = weak_self()
            if obj is not None:
                obj._enforce_logical_size(screen)

        QTimer.singleShot(0, _post_dpi)

    def _sync_native_dpi_size(self, screen=None):
        """Windows 跨不同缩放比屏幕时，校验并纠正无边框工具窗物理像素尺寸。"""
        if sys.platform != "win32" or not self.testAttribute(Qt.WA_WState_Created):
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = int(self.winId())
            if not hwnd:
                return
            user32 = ctypes.windll.user32
            rect = wintypes.RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return

            scale = 0.0
            get_dpi = getattr(user32, "GetDpiForWindow", None)
            if get_dpi is not None:
                try:
                    dpi = int(get_dpi(hwnd))
                    if dpi > 0:
                        scale = dpi / 96.0
                except Exception:
                    scale = 0.0
            if scale <= 0.0:
                if screen is not None:
                    scale = float(screen.devicePixelRatio() or 1.0)
                else:
                    scale = float(self.devicePixelRatioF() or 1.0)

            expected = self.expected_size()
            phys_w = max(1, int(round(expected.width() * scale)))
            phys_h = max(1, int(round(expected.height() * scale)))
            cur_w = rect.right - rect.left
            cur_h = rect.bottom - rect.top
            if abs(cur_w - phys_w) > 1 or abs(cur_h - phys_h) > 1:
                SWP_NOMOVE = 0x0002
                SWP_NOZORDER = 0x0004
                SWP_NOACTIVATE = 0x0010
                user32.SetWindowPos(
                    hwnd,
                    None,
                    0,
                    0,
                    phys_w,
                    phys_h,
                    SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE,
                )
        except Exception:
            pass

    def _enforce_logical_size(self, screen=None):
        expected = self.expected_size()
        if (
            self.minimumSize() != expected
            or self.maximumSize() != expected
            or self.size() != expected
        ):
            self.setFixedSize(expected)
            if self.size() != expected:
                self.resize(expected)
        self._sync_native_dpi_size(screen)

    def sync_geometry(self, target: QPoint, screen=None):
        """统一同步目标屏幕、精确逻辑尺寸与坐标，避免多屏 DPI 缩放导致胶囊变形。"""
        expected = self.expected_size()
        wh = self.windowHandle()
        screen_changed = False
        if wh is not None and screen is not None and wh.screen() is not screen:
            screen_changed = True
            if not self.isVisible():
                try:
                    wh.setScreen(screen)
                except Exception:
                    pass
        if (
            self.minimumSize() != expected
            or self.maximumSize() != expected
            or self.size() != expected
        ):
            self.setFixedSize(expected)
        if self.pos() != target:
            self.move(target)
        if screen_changed or self.size() != expected:
            self._enforce_logical_size(screen)
            if self.pos() != target:
                self.move(target)
        elif self.isVisible():
            self._sync_native_dpi_size(screen)

    def showEvent(self, event):
        super().showEvent(event)
        self._connect_screen_watcher()
        self._enforce_logical_size()

    def event(self, ev):
        ev_type = ev.type()
        dpi_ev = getattr(QEvent, "DevicePixelRatioChange", None)
        scr_ev = getattr(QEvent, "ScreenChangeInternal", None)
        res = super().event(ev)
        if (dpi_ev is not None and ev_type == dpi_ev) or (scr_ev is not None and ev_type == scr_ev):
            self._enforce_logical_size()
            self.update()
        return res

    def set_skin_id(self, skin_id: str):
        sid = str(skin_id or "crystal")
        if self._skin_id != sid:
            self._skin_id = sid
            self.update()

    def get_skin_id(self) -> str:
        return self._skin_id

    def set_wifi_status(self, progress: float, wifi_state: str):
        p = max(0.0, min(100.0, float(progress)))
        st = str(wifi_state or "已登录")
        if abs(self._wifi_progress - p) > 0.5 or self._wifi_state != st:
            self._wifi_progress = p
            self._wifi_state = st
            self.update()

    def refresh_theme(self):
        self._dark = _is_dark()
        self.update()

    def has_proxy_row(self) -> bool:
        return self._has_proxy

    def update_snapshot(self, snap: TrafficSnapshot) -> bool:
        """更新实时速率文本；返回尺寸是否发生变化（便于宿主重新对齐坐标）。"""
        s_up = float(snap.system.up_bps or 0.0)
        s_down = float(snap.system.down_bps or 0.0)
        self._sys_up_text = format_speed_pill(s_up)
        self._sys_down_text = format_speed_pill(s_down)
        self._sys_up_zero = s_up < 1.0
        self._sys_down_zero = s_down < 1.0

        proxy = snap.proxy
        old_has_proxy = self._has_proxy
        p_active_rate = 0.0
        if proxy is not None and proxy.enabled:
            self._has_proxy = True
            self._proxy_running = proxy.running
            if proxy.running:
                p_up = float(proxy.proxy_up_bps or 0.0)
                p_down = float(proxy.proxy_down_bps or 0.0)
                self._proxy_up_text = format_speed_pill(p_up)
                self._proxy_down_text = format_speed_pill(p_down)
                self._proxy_up_zero = p_up < 1.0
                self._proxy_down_zero = p_down < 1.0
                self._proxy_status_text = ""
                p_active_rate = max(p_up, p_down)
            else:
                self._proxy_up_text = ""
                self._proxy_down_text = ""
                self._proxy_up_zero = True
                self._proxy_down_zero = True
                self._proxy_status_text = "未启动"
        else:
            self._has_proxy = False
            self._proxy_running = False
            self._proxy_status_text = ""

        self._is_active = max(s_up, s_down, p_active_rate) >= self._IDLE_THRESHOLD_BPS

        target_size = self.expected_size()
        resized = self.size() != target_size or (old_has_proxy != self._has_proxy)
        self._enforce_logical_size()
        self.update()
        return resized

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        self.hoveredChanged.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.update()
        self.hoveredChanged.emit(False)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        if event.button() == Qt.RightButton:
            self.contextMenuRequested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)

        pad = float(self._SHADOW_PAD)
        rect = QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
        radius = 10.5 if self._has_proxy else rect.height() / 2.0

        is_naiwa = self._skin_id == "naiwa"
        is_aurora = self._skin_id == "aurora"
        dark = self._dark
        light_c, _, crest_c = status_palette(self._wifi_progress, self._wifi_state)

        # 静默无流量且未悬停时柔和降噪，避免在桌面上过于抢眼
        if not self._hovered and not self._is_active:
            painter.setOpacity(0.84)

        # 1. 与 WaterBall 同源的柔和多层外投影 + 悬停微光
        painter.save()
        painter.setPen(Qt.NoPen)
        sh_r, sh_g, sh_b = (58, 38, 10) if is_naiwa else (0, 0, 0)
        shadow_steps = (
            ((4.0, 1.8, 22), (2.2, 1.2, 36), (1.0, 0.7, 50))
            if dark
            else ((4.0, 1.8, 14), (2.2, 1.2, 24), (1.0, 0.7, 34))
        )
        for spread, dy, alpha in shadow_steps:
            sr = rect.adjusted(-spread * 0.7, -spread * 0.35 + dy, spread * 0.7, spread * 0.75 + dy)
            painter.setBrush(QColor(sh_r, sh_g, sh_b, alpha))
            painter.drawRoundedRect(sr, radius + spread * 0.45, radius + spread * 0.45)

        if self._hovered:
            if is_naiwa:
                glow_c = QColor(250, 204, 21, 52 if dark else 64)
            elif is_aurora:
                glow_c = QColor(56, 189, 248, 52 if dark else 48)
            else:
                p_cap = get_palette(dark=dark)
                accent_q = QColor(str(p_cap["card_glow"]))
                glow_c = QColor(accent_q.red(), accent_q.green(), accent_q.blue(), 50 if dark else 46)
            gr = rect.adjusted(-2.6, -2.0, 2.6, 2.4)
            painter.setBrush(glow_c)
            painter.drawRoundedRect(gr, radius + 2.0, radius + 2.0)
        painter.restore()

        # 2. 匹配各皮肤材质且随浅/深主题自适应的半透明玻璃主体
        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)

        bg_grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        if is_naiwa:
            if dark:
                a_top = 224 if self._hovered else 208
                a_bot = 238 if self._hovered else 224
                bg_grad.setColorAt(0.0, QColor(42, 34, 20, a_top))
                bg_grad.setColorAt(1.0, QColor(22, 18, 12, a_bot))
                txt_primary = QColor(255, 251, 235, 245)
                txt_zero = QColor(235, 224, 198, 165)
                txt_muted = QColor(198, 184, 154, 190)
                down_c = QColor(110, 231, 183)
                up_c = QColor(253, 224, 71)
                proxy_down_c = QColor(103, 232, 249)
                proxy_up_c = QColor(196, 181, 253)
                sheen_top = QColor(255, 248, 220, 34 if self._hovered else 24)
                sep_mid = QColor(254, 240, 138, 48)
                badge_run_pen = QColor(103, 232, 249, 115)
                badge_run_bg = QColor(56, 189, 248, 36)
                badge_run_fg = QColor(125, 211, 252)
                badge_off_pen = QColor(198, 184, 154, 80)
                badge_off_bg = QColor(250, 204, 21, 24)
            else:
                a_top = 244 if self._hovered else 234
                a_bot = 250 if self._hovered else 242
                bg_grad.setColorAt(0.0, QColor(255, 252, 238, a_top))
                bg_grad.setColorAt(1.0, QColor(252, 234, 174, a_bot))
                txt_primary = QColor(58, 40, 16, 246)
                txt_zero = QColor(124, 90, 36, 185)
                txt_muted = QColor(124, 90, 36, 205)
                down_c = QColor(4, 120, 87)
                up_c = QColor(194, 65, 12)
                proxy_down_c = QColor(14, 116, 144)
                proxy_up_c = QColor(124, 58, 237)
                sheen_top = QColor(255, 255, 255, 145 if self._hovered else 115)
                sep_mid = QColor(186, 134, 22, 72)
                badge_run_pen = QColor(14, 116, 144, 140)
                badge_run_bg = QColor(14, 116, 144, 30)
                badge_run_fg = QColor(14, 116, 144)
                badge_off_pen = QColor(124, 90, 36, 95)
                badge_off_bg = QColor(186, 134, 22, 28)
        elif is_aurora:
            if dark:
                a_top = 232 if self._hovered else 216
                a_bot = 246 if self._hovered else 234
                bg_grad.setColorAt(0.0, QColor(22, 31, 52, a_top))
                bg_grad.setColorAt(1.0, QColor(10, 15, 29, a_bot))
                txt_primary = QColor(241, 245, 249, 246)
                txt_zero = QColor(178, 194, 214, 170)
                txt_muted = QColor(148, 163, 184, 195)
                down_c = QColor(52, 211, 153)
                up_c = QColor(56, 189, 248)
                proxy_down_c = QColor(34, 211, 238)
                proxy_up_c = QColor(196, 181, 253)
                sheen_top = QColor(186, 230, 253, 34 if self._hovered else 24)
                sep_mid = QColor(125, 211, 252, 52)
                badge_run_pen = QColor(103, 232, 249, 125)
                badge_run_bg = QColor(56, 189, 248, 40)
                badge_run_fg = QColor(125, 211, 252)
                badge_off_pen = QColor(148, 163, 184, 75)
                badge_off_bg = QColor(148, 163, 184, 24)
            else:
                a_top = 244 if self._hovered else 234
                a_bot = 250 if self._hovered else 242
                bg_grad.setColorAt(0.0, QColor(244, 250, 255, a_top))
                bg_grad.setColorAt(1.0, QColor(233, 241, 255, a_bot))
                txt_primary = QColor(15, 23, 42, 246)
                txt_zero = QColor(71, 85, 105, 180)
                txt_muted = QColor(100, 116, 139, 205)
                down_c = QColor(5, 150, 105)
                up_c = QColor(2, 132, 199)
                proxy_down_c = QColor(8, 145, 178)
                proxy_up_c = QColor(124, 58, 237)
                sheen_top = QColor(255, 255, 255, 155 if self._hovered else 125)
                sep_mid = QColor(99, 102, 241, 56)
                badge_run_pen = QColor(2, 132, 199, 135)
                badge_run_bg = QColor(14, 165, 233, 30)
                badge_run_fg = QColor(3, 105, 161)
                badge_off_pen = QColor(100, 116, 139, 95)
                badge_off_bg = QColor(99, 102, 241, 20)
        elif dark:
            p_cap = get_palette(dark=True)
            t_r, t_g, t_b = p_cap["card_bg_top"]
            b_r, b_g, b_b = p_cap["card_bg_bot"]
            acc_q = QColor(str(p_cap["accent"]))
            a_top = 228 if self._hovered else 210
            a_bot = 242 if self._hovered else 228
            bg_grad.setColorAt(0.0, QColor(t_r, t_g, t_b, a_top))
            bg_grad.setColorAt(1.0, QColor(b_r, b_g, b_b, a_bot))
            txt_primary = QColor(244, 247, 252, 246)
            txt_zero = QColor(186, 198, 214, 168)
            txt_muted = QColor(148, 163, 184, 195)
            down_c = QColor(str(p_cap["spark_down"]))
            up_c = QColor(str(p_cap["spark_up"]))
            proxy_down_c = QColor(str(p_cap["proxy_down"]))
            proxy_up_c = QColor(str(p_cap["proxy_up"]))
            sheen_top = QColor(255, 255, 255, 34 if self._hovered else 24)
            sep_mid = QColor(255, 255, 255, 42)
            badge_run_pen = QColor(acc_q.red(), acc_q.green(), acc_q.blue(), 120)
            badge_run_bg = QColor(acc_q.red(), acc_q.green(), acc_q.blue(), 38)
            badge_run_fg = acc_q
            badge_off_pen = QColor(148, 163, 184, 75)
            badge_off_bg = QColor(148, 163, 184, 24)
        else:
            p_cap = get_palette(dark=False)
            t_r, t_g, t_b = p_cap["card_bg_top"]
            b_r, b_g, b_b = p_cap["card_bg_bot"]
            acc_q = QColor(str(p_cap["accent"]))
            a_top = 246 if self._hovered else 234
            a_bot = 250 if self._hovered else 242
            bg_grad.setColorAt(0.0, QColor(t_r, t_g, t_b, a_top))
            bg_grad.setColorAt(1.0, QColor(b_r, b_g, b_b, a_bot))
            txt_primary = QColor(15, 23, 42, 246)
            txt_zero = QColor(100, 116, 139, 185)
            txt_muted = QColor(100, 116, 139, 205)
            down_c = QColor(str(p_cap["spark_down"]))
            up_c = QColor(str(p_cap["spark_up"]))
            proxy_down_c = QColor(str(p_cap["proxy_down"]))
            proxy_up_c = QColor(str(p_cap["proxy_up"]))
            sheen_top = QColor(255, 255, 255, 160 if self._hovered else 125)
            sep_mid = QColor(15, 23, 42, 34)
            badge_run_pen = QColor(acc_q.red(), acc_q.green(), acc_q.blue(), 130)
            badge_run_bg = QColor(acc_q.red(), acc_q.green(), acc_q.blue(), 28)
            badge_run_fg = acc_q
            badge_off_pen = QColor(100, 116, 139, 95)
            badge_off_bg = QColor(15, 23, 42, 18)

        painter.save()
        painter.setClipPath(clip)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(bg_grad))
        painter.drawRoundedRect(rect, radius, radius)

        if is_aurora:
            aurora_wash = QLinearGradient(rect.topLeft(), rect.bottomRight())
            aurora_wash.setColorAt(0.0, QColor(56, 189, 248, 28 if dark else 24))
            aurora_wash.setColorAt(1.0, QColor(167, 139, 250, 24 if dark else 22))
            painter.setBrush(QBrush(aurora_wash))
            painter.drawRect(rect)

        # 顶部柔和玻璃反光层（呼应琉璃水球高光）
        sheen_rect = QRectF(rect.left(), rect.top(), rect.width(), rect.height() * 0.46)
        sheen = QLinearGradient(sheen_rect.topLeft(), sheen_rect.bottomLeft())
        sheen.setColorAt(0.0, sheen_top)
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(QBrush(sheen))
        painter.drawRect(sheen_rect)
        painter.restore()

        # 3. 精致金属玻璃渐变异色描边
        painter.save()
        rim_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        if is_naiwa:
            if dark:
                rim_grad.setColorAt(0.0, QColor(254, 240, 138, 185 if self._hovered else 125))
                rim_grad.setColorAt(0.5, QColor(245, 198, 66, 150 if self._hovered else 85))
                rim_grad.setColorAt(1.0, QColor(255, 251, 235, 95))
            else:
                rim_grad.setColorAt(0.0, QColor(217, 158, 28, 225 if self._hovered else 190))
                rim_grad.setColorAt(0.5, QColor(186, 134, 22, 190 if self._hovered else 155))
                rim_grad.setColorAt(1.0, QColor(217, 158, 28, 175))
        elif is_aurora:
            if dark:
                rim_grad.setColorAt(0.0, QColor(56, 189, 248, 210 if self._hovered else 145))
                rim_grad.setColorAt(0.5, QColor(129, 140, 248, 175 if self._hovered else 110))
                rim_grad.setColorAt(1.0, QColor(167, 139, 250, 155 if self._hovered else 95))
            else:
                rim_grad.setColorAt(0.0, QColor(14, 165, 233, 210 if self._hovered else 160))
                rim_grad.setColorAt(0.5, QColor(99, 102, 241, 180 if self._hovered else 130))
                rim_grad.setColorAt(1.0, QColor(139, 92, 246, 180 if self._hovered else 135))
        elif dark:
            if self._hovered:
                rim_grad.setColorAt(0.0, QColor(255, 255, 255, 200))
                rim_grad.setColorAt(0.5, QColor(crest_c.red(), crest_c.green(), crest_c.blue(), 195))
                rim_grad.setColorAt(1.0, QColor(255, 255, 255, 115))
            else:
                rim_grad.setColorAt(0.0, QColor(255, 255, 255, 125))
                rim_grad.setColorAt(0.5, QColor(148, 163, 184, 62))
                rim_grad.setColorAt(1.0, QColor(255, 255, 255, 75))
        else:
            if self._hovered:
                rim_grad.setColorAt(0.0, QColor(light_c.red(), light_c.green(), light_c.blue(), 195))
                rim_grad.setColorAt(0.5, QColor(crest_c.red(), crest_c.green(), crest_c.blue(), 210))
                rim_grad.setColorAt(1.0, QColor(148, 163, 184, 155))
            else:
                rim_grad.setColorAt(0.0, QColor(255, 255, 255, 225))
                rim_grad.setColorAt(0.5, QColor(148, 163, 184, 140))
                rim_grad.setColorAt(1.0, QColor(148, 163, 184, 165))
        painter.setPen(QPen(QBrush(rim_grad), 1.0))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(rect, radius, radius)
        painter.restore()

        # 4. 速率文字与矢量微箭头（使用像素字号避免跨屏 DPI / 系统字体缩放引起胶囊内文字忽大忽小）
        font = QFont("Segoe UI")
        font.setPixelSize(10)
        font.setWeight(QFont.DemiBold)
        font.setStyleHint(QFont.SansSerif)
        painter.setFont(font)

        if not self._has_proxy:
            inner = QRectF(rect.left() + 8.0, rect.top(), rect.width() - 16.0, rect.height())
            self._draw_speed_pair(
                painter,
                inner,
                self._sys_down_text,
                self._sys_up_text,
                down_c,
                up_c,
                txt_zero if self._sys_down_zero else txt_primary,
                txt_zero if self._sys_up_zero else txt_primary,
            )
            return

        # 双行布局：第 1 行本机，居中渐隐细分割线，第 2 行 WebVPN 代理
        mid_y = rect.top() + rect.height() * 0.5
        sep_edge = QColor(sep_mid.red(), sep_mid.green(), sep_mid.blue(), 0)
        sep_grad = QLinearGradient(rect.left() + 10.0, mid_y, rect.right() - 10.0, mid_y)
        sep_grad.setColorAt(0.0, sep_edge)
        sep_grad.setColorAt(0.5, sep_mid)
        sep_grad.setColorAt(1.0, sep_edge)
        painter.save()
        painter.setPen(QPen(QBrush(sep_grad), 0.8))
        painter.drawLine(QPointF(rect.left() + 10.0, mid_y), QPointF(rect.right() - 10.0, mid_y))
        painter.restore()

        row1 = QRectF(rect.left() + 9.0, rect.top() + 1.0, rect.width() - 18.0, rect.height() * 0.5 - 1.5)
        self._draw_speed_pair(
            painter,
            row1,
            self._sys_down_text,
            self._sys_up_text,
            down_c,
            up_c,
            txt_zero if self._sys_down_zero else txt_primary,
            txt_zero if self._sys_up_zero else txt_primary,
        )

        row2 = QRectF(rect.left() + 7.5, mid_y + 1.0, rect.width() - 15.0, rect.height() * 0.5 - 1.5)
        # 左侧柔和青蓝半透微标“代”（告别厚重实心紫块）
        badge_rect = QRectF(row2.left(), row2.center().y() - 6.0, 13.5, 12.0)
        painter.save()
        painter.setPen(QPen(badge_run_pen if self._proxy_running else badge_off_pen, 0.8))
        painter.setBrush(badge_run_bg if self._proxy_running else badge_off_bg)
        painter.drawRoundedRect(badge_rect, 4.0, 4.0)
        b_font = QFont("Microsoft YaHei UI")
        b_font.setPixelSize(9)
        b_font.setWeight(QFont.DemiBold)
        painter.setFont(b_font)
        painter.setPen(badge_run_fg if self._proxy_running else txt_muted)
        painter.drawText(badge_rect, Qt.AlignCenter, "代")
        painter.restore()

        painter.setFont(font)
        content_r2 = QRectF(
            badge_rect.right() + 4.5,
            row2.top(),
            row2.right() - badge_rect.right() - 4.5,
            row2.height(),
        )
        if not self._proxy_running:
            painter.setPen(txt_muted)
            painter.drawText(content_r2, Qt.AlignVCenter | Qt.AlignLeft, self._proxy_status_text or "未启动")
        else:
            self._draw_speed_pair(
                painter,
                content_r2,
                self._proxy_down_text,
                self._proxy_up_text,
                proxy_down_c,
                proxy_up_c,
                txt_zero if self._proxy_down_zero else txt_primary,
                txt_zero if self._proxy_up_zero else txt_primary,
            )

    @staticmethod
    def _draw_mini_arrow(painter: QPainter, cx: float, cy: float, down: bool, color: QColor):
        """绘制 5×6px 抗锯齿矢量箭头，高 DPI 下居中锐利不偏移。"""
        painter.save()
        pen = QPen(color, 1.25)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        if down:
            painter.drawLine(QPointF(cx, cy - 2.6), QPointF(cx, cy + 2.4))
            head = QPainterPath(QPointF(cx - 2.1, cy + 0.4))
            head.lineTo(QPointF(cx, cy + 2.6))
            head.lineTo(QPointF(cx + 2.1, cy + 0.4))
            painter.drawPath(head)
        else:
            painter.drawLine(QPointF(cx, cy + 2.6), QPointF(cx, cy - 2.4))
            head = QPainterPath(QPointF(cx - 2.1, cy - 0.4))
            head.lineTo(QPointF(cx, cy - 2.6))
            head.lineTo(QPointF(cx + 2.1, cy - 0.4))
            painter.drawPath(head)
        painter.restore()

    @classmethod
    def _draw_speed_pair(
        cls,
        painter: QPainter,
        rect: QRectF,
        down_txt: str,
        up_txt: str,
        down_c: QColor,
        up_c: QColor,
        down_txt_c: QColor,
        up_txt_c: QColor,
    ):
        half = rect.width() * 0.5
        left_r = QRectF(rect.left(), rect.top(), half - 1.0, rect.height())
        right_r = QRectF(rect.left() + half + 1.5, rect.top(), half - 1.5, rect.height())
        cy = rect.center().y()

        # ↓ 下载在左，↑ 上传在右
        arrow_slot = 8.5
        cls._draw_mini_arrow(painter, left_r.left() + 3.0, cy, down=True, color=down_c)
        painter.setPen(down_txt_c)
        painter.drawText(
            QRectF(left_r.left() + arrow_slot, left_r.top(), left_r.width() - arrow_slot, left_r.height()),
            Qt.AlignVCenter | Qt.AlignLeft,
            down_txt,
        )

        cls._draw_mini_arrow(painter, right_r.left() + 3.0, cy, down=False, color=up_c)
        painter.setPen(up_txt_c)
        painter.drawText(
            QRectF(right_r.left() + arrow_slot, right_r.top(), right_r.width() - arrow_slot, right_r.height()),
            Qt.AlignVCenter | Qt.AlignLeft,
            up_txt,
        )


class TrafficPopover(QWidget):
    """悬浮球悬停/点击弹出的详细实时流量浮卡（单/双栏自适应 + 代理快捷控制 + 插件快捷条）。"""

    hoveredChanged = Signal(bool)
    resetRequested = Signal()
    proxyModeRequested = Signal(str)
    proxySwitchRequested = Signal(str, bool)
    proxyDaemonRequested = Signal(bool)
    shortcutTriggered = Signal(object)

    _CARD_WIDTH = 308
    _CARD_WIDTH_SINGLE = 308
    _CARD_WIDTH_DUAL = 600
    _LEFT_COL_DUAL_WIDTH = 266
    _SHORTCUT_SPACING = 6
    _SHORTCUT_ROW_SPACING = 5
    _FOOTER_GAP = 8
    _FOOTER_MIN_INLINE_WIDTH = 110
    _MODE_ITEMS: tuple[tuple[str, str, str, int], ...] = (
        ("campus", "校内+学术", "仅校内系统与学术资源走 WebVPN（推荐）", 4),
        ("all", "全局", "除绕过名单外全部 Web 流量走 WebVPN", 3),
        ("direct", "直连", "全部流量按直连规则处理，暂不经过 WebVPN", 3),
    )

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.setObjectName("TrafficPopover")
        self.setWindowFlags(
            Qt.WindowStaysOnTopHint
            | Qt.FramelessWindowHint
            | Qt.Tool
            | Qt.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._dual_mode = False
        self.setFixedWidth(self._CARD_WIDTH_SINGLE)

        self._dark = _is_dark()
        self._skin_id = "crystal"
        self._last_snapshot: Optional[TrafficSnapshot] = None
        self._wifi_summary = "校园网状态初始化中…"

        # 代理快捷控制状态
        self._proxy_controllable = True
        self._proxy_action_busy = False
        self._proxy_busy_text = ""
        self._proxy_error_text = ""
        self._proxy_daemon_running = False
        self._proxy_mode = ""
        self._last_mode_label = "未运行"
        self._proxy_local_on = False
        self._proxy_sys_on = False
        self._proxy_sys_occupied = False
        self._proxy_sys_external = ""
        self._proxy_tun_on = False
        self._proxy_tun_running = False
        self._proxy_clash_bridge = False
        self._proxy_tun_standby = False
        self._proxy_direct_passthrough = True

        self._direct_detail_raw_text = "直连透传  ↓ 0B/s (0B) · ↑ 0B/s (0B)"
        self._direct_detail_tooltip = "直连透传  ↓ 0 B/s (0 B) · ↑ 0 B/s (0 B)"

        self._pill_styles: dict[str, str] = {}
        self._shortcut_styles: dict[str, str] = {}
        self._shortcut_fg_colors: dict[str, str] = {}
        self._shortcut_items: list[dict] = []
        self._shortcut_buttons: list[tuple[QPushButton, dict]] = []
        self._shortcut_rows: list[QHBoxLayout] = []
        self._shortcut_stacked = False
        self._power_start_ss = ""
        self._power_stop_ss = ""

        self._busy_guard_timer = QTimer(self)
        self._busy_guard_timer.setSingleShot(True)
        self._busy_guard_timer.setInterval(20000)
        self._busy_guard_timer.timeout.connect(self._on_busy_guard_timeout)

        self._error_clear_timer = QTimer(self)
        self._error_clear_timer.setSingleShot(True)
        self._error_clear_timer.setInterval(3000)
        self._error_clear_timer.timeout.connect(self._on_error_clear_timeout)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(0)

        self._card = QFrame(self)
        self._card.setObjectName("trafficPopoverCard")
        self._card.setFrameShape(QFrame.NoFrame)
        card_lay = QVBoxLayout(self._card)
        card_lay.setContentsMargins(15, 13, 15, 12)
        card_lay.setSpacing(9)

        # ── 主内容区：无代理时单栏，启用代理时 50/50 严格对齐的横向双栏（左本机流量 / 右 WebVPN 代理） ──
        main_row = QHBoxLayout()
        main_row.setContentsMargins(0, 0, 0, 0)
        main_row.setSpacing(12)

        self.sysContainer = QWidget(self._card)
        self.sysContainer.setStyleSheet("background: transparent;")
        sys_lay = QVBoxLayout(self.sysContainer)
        sys_lay.setContentsMargins(0, 0, 0, 0)
        sys_lay.setSpacing(7)

        # ── 左栏第 1 行：标题 + 活动网卡徽章 + 重置按钮 ──
        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        self.lblTitle = QLabel("实时网络流量", self.sysContainer)
        self.lblAdapter = QLabel("检测中", self.sysContainer)
        self.lblAdapter.setAlignment(Qt.AlignCenter)
        self.btnReset = QPushButton("重置", self.sysContainer)
        self.btnReset.setCursor(Qt.PointingHandCursor)
        self.btnReset.setFocusPolicy(Qt.NoFocus)
        self.btnReset.setFixedHeight(22)
        self.btnReset.clicked.connect(self.resetRequested.emit)
        hdr.addWidget(self.lblTitle)
        hdr.addWidget(self.lblAdapter)
        hdr.addStretch(1)
        hdr.addWidget(self.btnReset)
        sys_lay.addLayout(hdr)

        # ── 左栏第 2 行：本机流量数值双列 ──
        sys_row = QHBoxLayout()
        sys_row.setContentsMargins(0, 0, 0, 0)
        sys_row.setSpacing(10)

        down_col = QVBoxLayout()
        down_col.setSpacing(1)
        self.lblSysDownTitle = QLabel("↓ 下载速率", self.sysContainer)
        self.lblSysDownVal = QLabel("0 B/s", self.sysContainer)
        self.lblSysDownTot = QLabel("本次 0 B", self.sysContainer)
        down_col.addWidget(self.lblSysDownTitle)
        down_col.addWidget(self.lblSysDownVal)
        down_col.addWidget(self.lblSysDownTot)

        up_col = QVBoxLayout()
        up_col.setSpacing(1)
        self.lblSysUpTitle = QLabel("↑ 上传速率", self.sysContainer)
        self.lblSysUpVal = QLabel("0 B/s", self.sysContainer)
        self.lblSysUpTot = QLabel("本次 0 B", self.sysContainer)
        up_col.addWidget(self.lblSysUpTitle)
        up_col.addWidget(self.lblSysUpVal)
        up_col.addWidget(self.lblSysUpTot)

        sys_row.addLayout(down_col, 1)
        sys_row.addLayout(up_col, 1)
        sys_lay.addLayout(sys_row)

        # ── 左栏第 3 行：本机 30 秒迷你波形（与右栏代理波形等高对齐） ──
        self.sysSparkline = TrafficSparkline(
            down_color=QColor(16, 185, 129),
            up_color=QColor(56, 189, 248),
            height=50,
            parent=self.sysContainer,
        )
        sys_lay.addWidget(self.sysSparkline)

        # ── 左栏第 4 行：直连透传流量明细（启用代理时显示在实时网络流量下方，与右栏模式条等高） ──
        self.lblDirectDetail = QLabel(self._direct_detail_raw_text, self.sysContainer)
        direct_font = QFont("Microsoft YaHei UI")
        direct_font.setPixelSize(10)
        self.lblDirectDetail.setFont(direct_font)
        self.lblDirectDetail.setWordWrap(False)
        self.lblDirectDetail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.lblDirectDetail.setFixedHeight(24)
        self.lblDirectDetail.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self.lblDirectDetail.setVisible(False)
        sys_lay.addWidget(self.lblDirectDetail)
        main_row.addWidget(self.sysContainer, 1)

        # ── 双栏竖向分隔线（仅代理可见时显示） ──
        self.columnDivider = QFrame(self._card)
        self.columnDivider.setFixedWidth(1)
        self.columnDivider.setVisible(False)
        self.proxyDivider = self.columnDivider
        main_row.addWidget(self.columnDivider)

        # ── 右栏：WebVPN 代理流量与分流模式（与左栏 4 行严格水平对齐） ──
        self.proxyContainer = QWidget(self._card)
        self.proxyContainer.setStyleSheet("background: transparent;")
        p_lay = QVBoxLayout(self.proxyContainer)
        p_lay.setContentsMargins(0, 0, 0, 0)
        p_lay.setSpacing(7)

        # ── 右栏第 1 行：代理标题 + 状态胶囊 + 内核启停按钮 ──
        p_hdr = QHBoxLayout()
        p_hdr.setContentsMargins(0, 0, 0, 0)
        p_hdr.setSpacing(6)
        self.lblProxyTitle = QLabel("WebVPN 代理", self.proxyContainer)
        self.lblProxyMode = QLabel("未运行", self.proxyContainer)
        self.lblProxyMode.setAlignment(Qt.AlignCenter)

        self.btnProxyPower = QPushButton("启动内核", self.proxyContainer)
        self.btnProxyPower.setCursor(Qt.PointingHandCursor)
        self.btnProxyPower.setFocusPolicy(Qt.NoFocus)
        self.btnProxyPower.setFixedHeight(22)
        self.btnProxyPower.clicked.connect(self._on_proxy_power_clicked)

        p_hdr.addWidget(self.lblProxyTitle)
        p_hdr.addWidget(self.lblProxyMode)
        p_hdr.addStretch(1)
        p_hdr.addWidget(self.btnProxyPower)
        p_lay.addLayout(p_hdr)

        # ── 右栏第 2 行：代理流量数值双列（与左栏本机速率同高对齐） ──
        p_row = QHBoxLayout()
        p_row.setContentsMargins(0, 0, 0, 0)
        p_row.setSpacing(10)

        p_down_col = QVBoxLayout()
        p_down_col.setSpacing(1)
        self.lblProxyDownTitle = QLabel("↓ 代理下载", self.proxyContainer)
        self.lblProxyDownVal = QLabel("0 B/s", self.proxyContainer)
        self.lblProxyDownTot = QLabel("累计 0 B", self.proxyContainer)
        p_down_col.addWidget(self.lblProxyDownTitle)
        p_down_col.addWidget(self.lblProxyDownVal)
        p_down_col.addWidget(self.lblProxyDownTot)

        p_up_col = QVBoxLayout()
        p_up_col.setSpacing(1)
        self.lblProxyUpTitle = QLabel("↑ 代理上传", self.proxyContainer)
        self.lblProxyUpVal = QLabel("0 B/s", self.proxyContainer)
        self.lblProxyUpTot = QLabel("累计 0 B", self.proxyContainer)
        p_up_col.addWidget(self.lblProxyUpTitle)
        p_up_col.addWidget(self.lblProxyUpVal)
        p_up_col.addWidget(self.lblProxyUpTot)

        p_row.addLayout(p_down_col, 1)
        p_row.addLayout(p_up_col, 1)
        p_lay.addLayout(p_row)

        # ── 右栏第 3 行：代理 30 秒迷你波形（与左栏等高 50px） ──
        self.proxySparkline = TrafficSparkline(
            down_color=QColor(6, 182, 212),
            up_color=QColor(167, 139, 250),
            height=50,
            parent=self.proxyContainer,
        )
        p_lay.addWidget(self.proxySparkline)

        # ── 右栏第 4 行：分流模式 3 段式切换条（与左栏直连透传条等高 24px） ──
        self._modeSegFrame = QFrame(self.proxyContainer)
        self._modeSegFrame.setObjectName("proxyModeSegFrame")
        self._modeSegFrame.setFrameShape(QFrame.NoFrame)
        self._modeSegFrame.setFixedHeight(24)
        seg_lay = QHBoxLayout(self._modeSegFrame)
        seg_lay.setContentsMargins(2, 2, 2, 2)
        seg_lay.setSpacing(2)

        self._mode_buttons: dict[str, QPushButton] = {}
        for key, text, tip, stretch in self._MODE_ITEMS:
            btn = QPushButton(text, self._modeSegFrame)
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setFixedHeight(20)
            btn.setToolTip(tip)
            btn.clicked.connect(lambda _checked=False, m=key: self._on_mode_btn_clicked(m))
            seg_lay.addWidget(btn, stretch)
            self._mode_buttons[key] = btn
        self.btnModeCampus = self._mode_buttons["campus"]
        self.btnModeAll = self._mode_buttons["all"]
        self.btnModeDirect = self._mode_buttons["direct"]
        p_lay.addWidget(self._modeSegFrame)

        self.proxyContainer.setVisible(False)
        main_row.addWidget(self.proxyContainer, 1)
        card_lay.addLayout(main_row)

        # ── 全宽 1×4 代理开关通栏（仅双栏且可控时显示，与底部 1×4 快捷入口严格四列对齐） ──
        self.proxyControlsBox = QWidget(self._card)
        self.proxyControlsBox.setStyleSheet("background: transparent;")
        sw_lay = QHBoxLayout(self.proxyControlsBox)
        sw_lay.setContentsMargins(0, 0, 0, 0)
        sw_lay.setSpacing(6)

        self.btnProxyLocal = QPushButton("本地代理", self.proxyControlsBox)
        self.btnProxySystem = QPushButton("系统代理", self.proxyControlsBox)
        self.btnProxyTun = QPushButton("TUN 网卡", self.proxyControlsBox)
        self.btnProxyDirect = QPushButton("允许直连透传", self.proxyControlsBox)
        for kind, btn in (
            ("local", self.btnProxyLocal),
            ("system_proxy", self.btnProxySystem),
            ("tun", self.btnProxyTun),
            ("direct_passthrough", self.btnProxyDirect),
        ):
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setFixedHeight(25)
            btn.setMinimumWidth(0)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            btn.clicked.connect(
                lambda _checked=False, k=kind, b=btn: self._on_switch_btn_clicked(k, b)
            )
            sw_lay.addWidget(btn, 1)

        self.proxyControlsBox.setVisible(False)
        card_lay.addWidget(self.proxyControlsBox)

        # ── 底部校园网状态摘要 + 右下角插件快捷入口（如「汕大助手」） ──
        self.footerDivider = QFrame(self._card)
        self.footerDivider.setFixedHeight(1)
        card_lay.addWidget(self.footerDivider)

        self._footerBox = QVBoxLayout()
        self._footerBox.setContentsMargins(0, 0, 0, 0)
        self._footerBox.setSpacing(0)

        self._footerRow = QHBoxLayout()
        self._footerRow.setContentsMargins(0, 0, 0, 0)
        self._footerRow.setSpacing(self._FOOTER_GAP)

        self.lblFooter = QLabel(self._wifi_summary, self._card)
        self.lblFooter.setWordWrap(True)
        self.lblFooter.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        self._footerRow.addWidget(self.lblFooter, 1)

        self.shortcutContainer = QWidget(self._card)
        self.shortcutContainer.setStyleSheet("background: transparent;")
        self.shortcutContainer.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self._shortcut_layout = QVBoxLayout(self.shortcutContainer)
        self._shortcut_layout.setContentsMargins(0, 0, 0, 0)
        self._shortcut_layout.setSpacing(self._SHORTCUT_ROW_SPACING)
        self.shortcutContainer.setVisible(False)
        self._footerRow.addWidget(self.shortcutContainer, 0, Qt.AlignRight | Qt.AlignVCenter)
        self._footerBox.addLayout(self._footerRow)
        card_lay.addLayout(self._footerBox)

        outer.addWidget(self._card)
        self.refresh_theme()
        self._sync_proxy_controls()
        self._apply_direct_detail_text(self._direct_detail_raw_text, self._direct_detail_tooltip)
        self.adjustSize()
        _connect_weak_theme(self, "refresh_theme")

    def closeEvent(self, event):
        self._busy_guard_timer.stop()
        self._error_clear_timer.stop()
        super().closeEvent(event)

    def _on_busy_guard_timeout(self):
        if self._proxy_action_busy:
            self._proxy_action_busy = False
            self._proxy_busy_text = ""
            self._sync_proxy_controls()

    def _on_error_clear_timeout(self):
        if self._proxy_error_text:
            self._proxy_error_text = ""
            self._sync_proxy_controls()

    def _on_mode_btn_clicked(self, mode: str):
        # 立即恢复受控视觉态，待后端确认或进入 busy 后再由状态驱动
        self._sync_proxy_controls()
        if self._proxy_action_busy or not self._proxy_daemon_running:
            return
        if mode == self._proxy_mode:
            return
        self.proxyModeRequested.emit(mode)

    def _on_switch_btn_clicked(self, kind: str, btn: QPushButton):
        target = bool(btn.isChecked())
        self._sync_proxy_controls()
        if self._proxy_action_busy or not self._proxy_daemon_running:
            return
        self.proxySwitchRequested.emit(kind, target)

    def _on_proxy_power_clicked(self):
        if self._proxy_action_busy:
            return
        self.proxyDaemonRequested.emit(not self._proxy_daemon_running)

    def set_proxy_controllable(self, controllable: bool):
        flag = bool(controllable)
        show_switches = bool(self._dual_mode and flag)
        changed = (
            (self._proxy_controllable != flag)
            or ((not self.proxyControlsBox.isHidden()) != show_switches)
            or ((not self._modeSegFrame.isHidden()) != flag)
        )
        self._proxy_controllable = flag
        self.proxyControlsBox.setVisible(show_switches)
        self._modeSegFrame.setVisible(flag)
        self.btnProxyPower.setVisible(flag)
        self._sync_proxy_controls()
        if changed:
            self.adjustSize()

    def is_proxy_controllable(self) -> bool:
        return self._proxy_controllable

    def begin_proxy_action(self, status_text: str = "切换中…", timeout_ms: int = 20000):
        self._proxy_action_busy = True
        self._proxy_busy_text = str(status_text or "切换中…")
        self._proxy_error_text = ""
        self._error_clear_timer.stop()
        self._busy_guard_timer.setInterval(max(3000, int(timeout_ms)))
        self._busy_guard_timer.start()
        self._sync_proxy_controls()

    def finish_proxy_action(self, ok: bool, message: str = ""):
        self._busy_guard_timer.stop()
        self._proxy_action_busy = False
        self._proxy_busy_text = ""
        if not ok:
            self._proxy_error_text = "操作失败"
            self.lblProxyMode.setToolTip(str(message or "代理操作失败"))
            self._error_clear_timer.start()
        else:
            self._proxy_error_text = ""
            self._error_clear_timer.stop()
            self.lblProxyMode.setToolTip("")
        self._sync_proxy_controls()

    def _left_col_width(self) -> int:
        if self._dual_mode:
            return self._LEFT_COL_DUAL_WIDTH
        return max(120, self._CARD_WIDTH_SINGLE - 12 - 30)

    def _right_col_width(self) -> int:
        if self._dual_mode:
            # 600 - outer(12) - card_margins(30) - left(266) - divider(1) - 2*spacing(24) = 267
            return max(
                180,
                self._CARD_WIDTH_DUAL - 12 - 30 - self._LEFT_COL_DUAL_WIDTH - 1 - 24,
            )
        return max(120, self._CARD_WIDTH_SINGLE - 12 - 30)

    def _content_width(self) -> int:
        card_w = self._CARD_WIDTH_DUAL if self._dual_mode else self._CARD_WIDTH_SINGLE
        return max(120, card_w - 12 - 30)

    def _clear_shortcut_rows(self):
        for row in self._shortcut_rows:
            while row.count():
                item = row.takeAt(0)
                if item.widget() is None and item.layout() is not None:
                    item.layout().deleteLater()
            self._shortcut_layout.removeItem(row)
            row.deleteLater()
        self._shortcut_rows.clear()

    def _relayout_shortcuts(self):
        self._clear_shortcut_rows()
        if not self._shortcut_buttons:
            if self._shortcut_stacked:
                self._footerBox.removeWidget(self.shortcutContainer)
                self._footerRow.addWidget(self.shortcutContainer, 0, Qt.AlignRight | Qt.AlignVCenter)
                self._shortcut_stacked = False
            self.shortcutContainer.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            self._footerBox.setSpacing(0)
            return

        avail_w = self._content_width()
        widths: list[int] = []
        for btn, _meta in self._shortcut_buttons:
            btn.ensurePolished()
            widths.append(max(btn.sizeHint().width(), btn.minimumSizeHint().width(), 1))
        total_w = sum(widths) + self._SHORTCUT_SPACING * max(0, len(widths) - 1)
        can_inline = (total_w + self._FOOTER_GAP + self._FOOTER_MIN_INLINE_WIDTH) <= avail_w

        if can_inline:
            if self._shortcut_stacked:
                self._footerBox.removeWidget(self.shortcutContainer)
                self._footerRow.addWidget(self.shortcutContainer, 0, Qt.AlignRight | Qt.AlignVCenter)
                self._shortcut_stacked = False
            self.shortcutContainer.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            self._footerBox.setSpacing(0)
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(self._SHORTCUT_SPACING)
            for btn, _meta in self._shortcut_buttons:
                row.addWidget(btn)
            self._shortcut_layout.addLayout(row)
            self._shortcut_rows.append(row)
            return

        if not self._shortcut_stacked:
            self._footerRow.removeWidget(self.shortcutContainer)
            self._footerBox.addWidget(self.shortcutContainer)
            self._shortcut_stacked = True
        self.shortcutContainer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self._footerBox.setSpacing(6)

        lines: list[list[QPushButton]] = []
        cur_line: list[QPushButton] = []
        cur_w = 0
        for (btn, _meta), bw in zip(self._shortcut_buttons, widths):
            need = bw if not cur_line else (self._SHORTCUT_SPACING + bw)
            if cur_line and cur_w + need > avail_w:
                lines.append(cur_line)
                cur_line = [btn]
                cur_w = bw
            else:
                cur_line.append(btn)
                cur_w += need
        if cur_line:
            lines.append(cur_line)

        for line in lines:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(self._SHORTCUT_SPACING)
            row.addStretch(1)
            for btn in line:
                row.addWidget(btn)
            self._shortcut_layout.addLayout(row)
            self._shortcut_rows.append(row)

    def _set_dual_mode(self, dual: bool) -> bool:
        flag = bool(dual)
        show_switches = bool(flag and self._proxy_controllable)
        changed = (
            (self._dual_mode != flag)
            or ((not self.columnDivider.isHidden()) != flag)
            or ((not self.proxyControlsBox.isHidden()) != show_switches)
        )
        self._dual_mode = flag
        self.columnDivider.setVisible(flag)
        self.proxyControlsBox.setVisible(show_switches)
        if flag:
            self.sysContainer.setFixedWidth(self._LEFT_COL_DUAL_WIDTH)
            self.setFixedWidth(self._CARD_WIDTH_DUAL)
        else:
            self.sysContainer.setMinimumWidth(0)
            self.sysContainer.setMaximumWidth(16777215)
            self.setFixedWidth(self._CARD_WIDTH_SINGLE)
        if changed and self._shortcut_buttons:
            self._relayout_shortcuts()
        return changed

    def is_dual_mode(self) -> bool:
        return self._dual_mode

    def set_shortcuts(self, items: list[dict]):
        """更新底部状态栏右下角插件快捷按钮（默认隐藏，插件注册后显示）。"""
        normalized: list[dict] = []
        for raw in (items or []):
            if not isinstance(raw, dict):
                continue
            cb = raw.get("callback")
            label = str(raw.get("label") or "").strip()
            if not label or not callable(cb):
                continue
            tone = str(raw.get("tone") or "default").strip().lower()
            if tone not in ("default", "accent", "warning", "success"):
                tone = "default"
            normalized.append({
                "id": str(raw.get("id") or label),
                "label": label,
                "icon": _resolve_shortcut_icon(raw.get("icon")),
                "badge": str(raw.get("badge") or "").strip(),
                "tone": tone,
                "tooltip": str(raw.get("tooltip") or label),
                "callback": cb,
            })

        self._shortcut_items = normalized
        fingerprint = [
            (
                m["id"],
                m["label"],
                m["badge"],
                m["tone"],
                id(m["icon"]) if m["icon"] is not None else None,
            )
            for m in normalized
        ]
        prev_fp = getattr(self, "_shortcut_fingerprint", None)
        if prev_fp == fingerprint and len(self._shortcut_buttons) == len(normalized):
            for (btn, meta), new_meta in zip(self._shortcut_buttons, normalized):
                meta["callback"] = new_meta["callback"]
                meta["tooltip"] = new_meta["tooltip"]
                if btn.toolTip() != new_meta["tooltip"]:
                    btn.setToolTip(new_meta["tooltip"])
            return

        self._shortcut_fingerprint = fingerprint
        self._clear_shortcut_rows()
        for btn, _meta in self._shortcut_buttons:
            btn.setParent(None)
            btn.deleteLater()
        self._shortcut_buttons.clear()

        has_items = bool(normalized)
        vis_changed = ((not self.shortcutContainer.isHidden()) != has_items)
        self.shortcutContainer.setVisible(has_items)

        for meta in normalized:
            text = f"{meta['label']} · {meta['badge']}" if meta["badge"] else meta["label"]
            btn = QPushButton(text, self.shortcutContainer)
            btn.setObjectName(f"popoverShortcut_{meta['id']}")
            btn.setCursor(Qt.PointingHandCursor)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setFixedHeight(23)
            btn.setIconSize(QSize(12, 12))
            btn.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            btn.setToolTip(meta["tooltip"])
            btn.clicked.connect(
                lambda _checked=False, m=meta: self.shortcutTriggered.emit(m["callback"])
            )
            self._shortcut_buttons.append((btn, meta))

        if has_items:
            self._apply_shortcut_styles()
        self._relayout_shortcuts()
        if vis_changed or has_items:
            self._shortcut_layout.activate()
            self._footerBox.activate()
            self.adjustSize()

    def _apply_shortcut_styles(self):
        default_ss = self._shortcut_styles.get("default", "")
        default_fg = self._shortcut_fg_colors.get("default", "#0f172a")
        for btn, meta in self._shortcut_buttons:
            tone = meta.get("tone", "default")
            ss = self._shortcut_styles.get(tone) or default_ss
            if ss:
                btn.setStyleSheet(ss)
            icon_obj = meta.get("icon")
            if icon_obj is not None and hasattr(icon_obj, "icon"):
                fg = self._shortcut_fg_colors.get(tone) or default_fg
                try:
                    btn.setIcon(icon_obj.icon(color=QColor(fg)))
                except Exception:
                    try:
                        btn.setIcon(icon_obj.icon())
                    except Exception:
                        pass

    def _apply_direct_detail_text(self, text: str, tooltip: str = ""):
        raw = str(text or "")
        self._direct_detail_raw_text = raw
        self._direct_detail_tooltip = str(tooltip or raw)
        self.lblDirectDetail.setToolTip(self._direct_detail_tooltip)
        avail = max(80, self._left_col_width() - 16)
        fm = self.lblDirectDetail.fontMetrics()
        shown = fm.elidedText(raw, Qt.ElideRight, avail) if fm.horizontalAdvance(raw) > avail else raw
        self.lblDirectDetail.setText(shown)

    def _sync_proxy_controls(self):
        busy = self._proxy_action_busy
        running = self._proxy_daemon_running

        # 1. 状态胶囊（lblProxyMode）
        if busy:
            pill_text = self._proxy_busy_text or "切换中…"
            pill_tone = "info"
        elif self._proxy_error_text:
            pill_text = self._proxy_error_text
            pill_tone = "error"
        elif not running:
            pill_text = "未运行"
            pill_tone = "muted"
        elif not self._proxy_controllable:
            pill_text = self._last_mode_label or "运行中"
            pill_tone = "info"
        elif self._proxy_tun_running:
            pill_text = "TUN 接管"
            pill_tone = "active"
        elif self._proxy_clash_bridge:
            pill_text = "Clash 接力"
            pill_tone = "active"
        elif self._proxy_tun_standby:
            pill_text = "Clash 避让"
            pill_tone = "info"
        elif self._proxy_sys_on:
            pill_text = "系统代理"
            pill_tone = "active"
        elif self._proxy_local_on:
            pill_text = "本地代理"
            pill_tone = "info"
        else:
            pill_text = "已关闭"
            pill_tone = "muted"

        self.lblProxyMode.setText(pill_text)
        pill_ss = self._pill_styles.get(pill_tone) or self._pill_styles.get("info", "")
        if pill_ss:
            self.lblProxyMode.setStyleSheet(pill_ss)

        # 2. 内核启停按钮
        if running:
            self.btnProxyPower.setText("停止")
            self.btnProxyPower.setToolTip("停止 WebVPN 代理内核")
            if self._power_stop_ss:
                self.btnProxyPower.setStyleSheet(self._power_stop_ss)
        else:
            self.btnProxyPower.setText("启动内核")
            self.btnProxyPower.setToolTip("启动 WebVPN 代理内核")
            if self._power_start_ss:
                self.btnProxyPower.setStyleSheet(self._power_start_ss)
        self.btnProxyPower.setEnabled(not busy)
        self.btnProxyPower.setCursor(Qt.ArrowCursor if busy else Qt.PointingHandCursor)

        # 3. 代理模式分段按钮
        ctrl_enabled = running and not busy
        for key, _text, tip, _stretch in self._MODE_ITEMS:
            btn = self._mode_buttons[key]
            btn.blockSignals(True)
            btn.setChecked(running and (key == self._proxy_mode))
            btn.setEnabled(ctrl_enabled)
            btn.blockSignals(False)
            btn.setCursor(Qt.PointingHandCursor if ctrl_enabled else Qt.ArrowCursor)
            btn.setToolTip(tip if running else "请先启动代理内核")

        # 4. 代理开关按钮（本地代理 / 系统代理 / TUN 网卡 / 允许直连透传）
        local_on = running and self._proxy_local_on
        sys_on = running and self._proxy_sys_on
        tun_on = running and (self._proxy_tun_on or self._proxy_tun_running)
        direct_on = running and self._proxy_direct_passthrough

        self.btnProxyLocal.blockSignals(True)
        self.btnProxyLocal.setChecked(local_on)
        self.btnProxyLocal.setEnabled(ctrl_enabled)
        self.btnProxyLocal.setText("● 本地代理" if local_on else "本地代理")
        self.btnProxyLocal.blockSignals(False)
        self.btnProxyLocal.setCursor(Qt.PointingHandCursor if ctrl_enabled else Qt.ArrowCursor)
        self.btnProxyLocal.setToolTip(
            "开启/关闭本地 HTTP/SOCKS5 混合代理端口（关闭时同步关闭系统代理）"
            if running else "请先启动代理内核"
        )

        self.btnProxySystem.blockSignals(True)
        self.btnProxySystem.setChecked(sys_on)
        self.btnProxySystem.setEnabled(ctrl_enabled)
        self.btnProxySystem.setText("● 系统代理" if sys_on else "系统代理")
        self.btnProxySystem.blockSignals(False)
        self.btnProxySystem.setCursor(Qt.PointingHandCursor if ctrl_enabled else Qt.ArrowCursor)
        if not running:
            self.btnProxySystem.setToolTip("请先启动代理内核")
        elif self._proxy_sys_occupied and not sys_on:
            ext = self._proxy_sys_external or "外部代理"
            self.btnProxySystem.setToolTip(f"当前系统代理被外部占用 ({ext})，点击可切换为 WebVPN 系统代理")
        else:
            self.btnProxySystem.setToolTip("开启/关闭 Windows 系统代理（开启时将自动启用本地代理端口）")

        self.btnProxyTun.blockSignals(True)
        self.btnProxyTun.setChecked(tun_on)
        self.btnProxyTun.setEnabled(ctrl_enabled)
        self.btnProxyTun.setText("● TUN 网卡" if tun_on else "TUN 网卡")
        self.btnProxyTun.blockSignals(False)
        self.btnProxyTun.setCursor(Qt.PointingHandCursor if ctrl_enabled else Qt.ArrowCursor)
        if not running:
            self.btnProxyTun.setToolTip("请先启动代理内核")
        elif self._proxy_tun_standby:
            self.btnProxyTun.setToolTip("检测到 Clash TUN，已自动避让并启用本地接力（点击可关闭 TUN）")
        else:
            self.btnProxyTun.setToolTip("开启/关闭 TUN 虚拟网卡全系统接管（首次开启可能需要管理员权限）")

        self.btnProxyDirect.blockSignals(True)
        self.btnProxyDirect.setChecked(direct_on)
        self.btnProxyDirect.setEnabled(ctrl_enabled)
        self.btnProxyDirect.setText("● 允许直连透传" if direct_on else "允许直连透传")
        self.btnProxyDirect.blockSignals(False)
        self.btnProxyDirect.setCursor(Qt.PointingHandCursor if ctrl_enabled else Qt.ArrowCursor)
        if not running:
            self.btnProxyDirect.setToolTip("请先启动代理内核")
        elif direct_on:
            self.btnProxyDirect.setToolTip(
                "允许直连透传（已开启）：非 WebVPN 站点、游戏 UDP、非 Web 协议及 TLS 不兼容自动直连透传；点击关闭以统一阻断"
            )
        else:
            self.btnProxyDirect.setToolTip(
                "允许直连透传（已关闭）：已阻断非 WebVPN 流量以防消耗校园网流量；点击开启允许直连透传"
            )

    def set_wifi_summary(self, text: str):
        self._wifi_summary = text or ""
        self.lblFooter.setText(self._wifi_summary)

    def set_skin_id(self, skin_id: str):
        sid = str(skin_id or "crystal")
        if self._skin_id != sid:
            self._skin_id = sid
            self.refresh_theme()

    def get_skin_id(self) -> str:
        return self._skin_id

    def refresh_theme(self):
        self._dark = _is_dark()
        is_naiwa = self._skin_id == "naiwa"
        is_aurora = self._skin_id == "aurora"

        if is_naiwa:
            if self._dark:
                text_pri = "#fffbeb"
                text_sec = "#d6c198"
                div_bg = "rgba(245, 198, 66, 52)"
                pill_bg = "rgba(250, 204, 21, 48)"
                pill_fg = "#fde047"
                btn_bg = "rgba(250, 204, 21, 28)"
                btn_hover = "rgba(250, 204, 21, 52)"
                down_fg = "#6ee7b7"
                up_fg = "#fcd34d"
                p_down_fg = "#67e8f9"
                p_up_fg = "#c4b5fd"
                direct_bg = "rgba(250, 204, 21, 22)"
                sp_bg = QColor(255, 244, 206, 18)
                sp_bd = QColor(245, 198, 66, 62)
                sp_grid = QColor(245, 198, 66, 32)
                sp_txt = QColor(235, 215, 170, 210)
                sys_dc, sys_uc = QColor(110, 231, 183), QColor(252, 211, 77)
                px_dc, px_uc = QColor(103, 232, 249), QColor(196, 181, 253)
                sp_dark = True
                seg_bg = "rgba(255, 244, 206, 16)"
                seg_bd = "rgba(245, 198, 66, 50)"
                seg_act_bg = "rgba(250, 204, 21, 78)"
                seg_act_fg = "#fef08a"
                sw_on_bg = "rgba(16, 185, 129, 40)"
                sw_on_fg = "#6ee7b7"
                sw_on_bd = "rgba(52, 211, 153, 72)"
                sw_off_bd = "rgba(245, 198, 66, 26)"
                pill_act_bg = "rgba(16, 185, 129, 48)"
                pill_act_fg = "#6ee7b7"
                pill_mut_bg = "rgba(255, 244, 206, 20)"
                pill_mut_fg = "#c4b088"
                pill_err_bg = "rgba(239, 68, 68, 56)"
                pill_err_fg = "#fca5a5"
                pwr_start_bg = "rgba(250, 204, 21, 64)"
                pwr_start_fg = "#fef08a"
                pwr_start_hov = "rgba(250, 204, 21, 96)"
                pwr_stop_hov_bg = "rgba(239, 68, 68, 52)"
                pwr_stop_hov_fg = "#fecaca"
            else:
                text_pri = "#3a2810"
                text_sec = "#7c5a24"
                div_bg = "rgba(186, 134, 22, 55)"
                pill_bg = "rgba(242, 198, 56, 86)"
                pill_fg = "#854d0e"
                btn_bg = "rgba(186, 134, 22, 34)"
                btn_hover = "rgba(217, 158, 28, 66)"
                down_fg = "#047857"
                up_fg = "#c2410c"
                p_down_fg = "#0e7490"
                p_up_fg = "#7c3aed"
                direct_bg = "rgba(186, 134, 22, 26)"
                sp_bg = QColor(255, 253, 244, 190)
                sp_bd = QColor(217, 158, 28, 100)
                sp_grid = QColor(186, 134, 22, 50)
                sp_txt = QColor(124, 90, 36, 215)
                sys_dc, sys_uc = QColor(4, 120, 87), QColor(194, 65, 12)
                px_dc, px_uc = QColor(14, 116, 144), QColor(124, 58, 237)
                sp_dark = False
                seg_bg = "rgba(186, 134, 22, 24)"
                seg_bd = "rgba(186, 134, 22, 62)"
                seg_act_bg = "rgba(245, 158, 11, 86)"
                seg_act_fg = "#713f12"
                sw_on_bg = "rgba(5, 150, 105, 30)"
                sw_on_fg = "#047857"
                sw_on_bd = "rgba(5, 150, 105, 66)"
                sw_off_bd = "rgba(186, 134, 22, 32)"
                pill_act_bg = "rgba(5, 150, 105, 34)"
                pill_act_fg = "#047857"
                pill_mut_bg = "rgba(124, 90, 36, 22)"
                pill_mut_fg = "#7c5a24"
                pill_err_bg = "rgba(220, 38, 38, 32)"
                pill_err_fg = "#b91c1c"
                pwr_start_bg = "rgba(245, 158, 11, 78)"
                pwr_start_fg = "#713f12"
                pwr_start_hov = "rgba(245, 158, 11, 115)"
                pwr_stop_hov_bg = "rgba(220, 38, 38, 34)"
                pwr_stop_hov_fg = "#b91c1c"
        elif is_aurora:
            if self._dark:
                text_pri = "#f1f5f9"
                text_sec = "#94a3b8"
                div_bg = "rgba(125, 211, 252, 34)"
                pill_bg = "rgba(56, 189, 248, 38)"
                pill_fg = "#7dd3fc"
                btn_bg = "rgba(255, 255, 255, 18)"
                btn_hover = "rgba(56, 189, 248, 42)"
                down_fg = "#34d399"
                up_fg = "#38bdf8"
                p_down_fg = "#22d3ee"
                p_up_fg = "#c4b5fd"
                direct_bg = "rgba(56, 189, 248, 16)"
                sp_bg = QColor(14, 22, 42, 165)
                sp_bd = QColor(56, 189, 248, 52)
                sp_grid = QColor(125, 211, 252, 26)
                sp_txt = QColor(186, 230, 253, 205)
                sys_dc, sys_uc = QColor(52, 211, 153), QColor(56, 189, 248)
                px_dc, px_uc = QColor(34, 211, 238), QColor(196, 181, 253)
                sp_dark = True
                seg_bg = "rgba(14, 22, 42, 150)"
                seg_bd = "rgba(56, 189, 248, 44)"
                seg_act_bg = "rgba(56, 189, 248, 66)"
                seg_act_fg = "#bae6fd"
                sw_on_bg = "rgba(16, 185, 129, 40)"
                sw_on_fg = "#6ee7b7"
                sw_on_bd = "rgba(52, 211, 153, 72)"
                sw_off_bd = "rgba(125, 211, 252, 22)"
                pill_act_bg = "rgba(16, 185, 129, 46)"
                pill_act_fg = "#6ee7b7"
                pill_mut_bg = "rgba(148, 163, 184, 28)"
                pill_mut_fg = "#94a3b8"
                pill_err_bg = "rgba(239, 68, 68, 56)"
                pill_err_fg = "#fca5a5"
                pwr_start_bg = "rgba(56, 189, 248, 64)"
                pwr_start_fg = "#bae6fd"
                pwr_start_hov = "rgba(56, 189, 248, 96)"
                pwr_stop_hov_bg = "rgba(239, 68, 68, 52)"
                pwr_stop_hov_fg = "#fecaca"
            else:
                text_pri = "#0f172a"
                text_sec = "#475569"
                div_bg = "rgba(99, 102, 241, 36)"
                pill_bg = "rgba(14, 165, 233, 30)"
                pill_fg = "#0369a1"
                btn_bg = "rgba(99, 102, 241, 16)"
                btn_hover = "rgba(14, 165, 233, 34)"
                down_fg = "#059669"
                up_fg = "#0284c7"
                p_down_fg = "#0891b2"
                p_up_fg = "#7c3aed"
                direct_bg = "rgba(14, 165, 233, 18)"
                sp_bg = QColor(255, 255, 255, 195)
                sp_bd = QColor(56, 189, 248, 86)
                sp_grid = QColor(99, 102, 241, 38)
                sp_txt = QColor(71, 85, 105, 215)
                sys_dc, sys_uc = QColor(5, 150, 105), QColor(2, 132, 199)
                px_dc, px_uc = QColor(8, 145, 178), QColor(124, 58, 237)
                sp_dark = False
                seg_bg = "rgba(99, 102, 241, 14)"
                seg_bd = "rgba(99, 102, 241, 42)"
                seg_act_bg = "rgba(14, 165, 233, 46)"
                seg_act_fg = "#0369a1"
                sw_on_bg = "rgba(5, 150, 105, 28)"
                sw_on_fg = "#047857"
                sw_on_bd = "rgba(5, 150, 105, 62)"
                sw_off_bd = "rgba(99, 102, 241, 22)"
                pill_act_bg = "rgba(5, 150, 105, 30)"
                pill_act_fg = "#047857"
                pill_mut_bg = "rgba(100, 116, 139, 22)"
                pill_mut_fg = "#64748b"
                pill_err_bg = "rgba(220, 38, 38, 30)"
                pill_err_fg = "#b91c1c"
                pwr_start_bg = "rgba(14, 165, 233, 44)"
                pwr_start_fg = "#0369a1"
                pwr_start_hov = "rgba(14, 165, 233, 74)"
                pwr_stop_hov_bg = "rgba(220, 38, 38, 30)"
                pwr_stop_hov_fg = "#b91c1c"
        elif self._dark:
            pal = get_palette(dark=True)
            acc = str(pal["accent"])
            acc_q = QColor(acc)
            text_pri = str(pal["text"])
            text_sec = str(pal["subtext"])
            div_bg = "rgba(255, 255, 255, 24)"
            pill_bg = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 40)"
            pill_fg = acc
            btn_bg = "rgba(255, 255, 255, 18)"
            btn_hover = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 36)"
            down_fg = str(pal["spark_down"])
            up_fg = str(pal["spark_up"])
            p_down_fg = str(pal["proxy_down"])
            p_up_fg = str(pal["proxy_up"])
            direct_bg = "rgba(255, 255, 255, 12)"
            sp_bg = sp_bd = sp_grid = sp_txt = None
            sys_dc, sys_uc = QColor(down_fg), QColor(up_fg)
            px_dc, px_uc = QColor(p_down_fg), QColor(p_up_fg)
            sp_dark = True
            seg_bg = "rgba(255, 255, 255, 12)"
            seg_bd = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 44)"
            seg_act_bg = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 64)"
            seg_act_fg = acc
            sw_on_bg = "rgba(16, 185, 129, 38)"
            sw_on_fg = "#6ee7b7"
            sw_on_bd = "rgba(52, 211, 153, 68)"
            sw_off_bd = "rgba(255, 255, 255, 18)"
            pill_act_bg = "rgba(16, 185, 129, 46)"
            pill_act_fg = "#6ee7b7"
            pill_mut_bg = "rgba(148, 163, 184, 28)"
            pill_mut_fg = "#94a3b8"
            pill_err_bg = "rgba(239, 68, 68, 56)"
            pill_err_fg = "#fca5a5"
            pwr_start_bg = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 60)"
            pwr_start_fg = acc
            pwr_start_hov = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 94)"
            pwr_stop_hov_bg = "rgba(239, 68, 68, 52)"
            pwr_stop_hov_fg = "#fecaca"
        else:
            pal = get_palette(dark=False)
            acc = str(pal["accent"])
            acc_q = QColor(acc)
            text_pri = "#0f172a"
            text_sec = "#64748b"
            div_bg = "rgba(15, 23, 42, 18)"
            pill_bg = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 28)"
            pill_fg = acc
            btn_bg = "rgba(15, 23, 42, 12)"
            btn_hover = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 26)"
            down_fg = str(pal["spark_down"])
            up_fg = str(pal["spark_up"])
            p_down_fg = str(pal["proxy_down"])
            p_up_fg = str(pal["proxy_up"])
            direct_bg = "rgba(15, 23, 42, 10)"
            sp_bg = sp_bd = sp_grid = sp_txt = None
            sys_dc, sys_uc = QColor(down_fg), QColor(up_fg)
            px_dc, px_uc = QColor(p_down_fg), QColor(p_up_fg)
            sp_dark = False
            seg_bg = "rgba(15, 23, 42, 10)"
            seg_bd = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 44)"
            seg_act_bg = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 46)"
            seg_act_fg = acc
            sw_on_bg = "rgba(5, 150, 105, 26)"
            sw_on_fg = "#047857"
            sw_on_bd = "rgba(5, 150, 105, 60)"
            sw_off_bd = "rgba(15, 23, 42, 16)"
            pill_act_bg = "rgba(5, 150, 105, 28)"
            pill_act_fg = "#047857"
            pill_mut_bg = "rgba(100, 116, 139, 22)"
            pill_mut_fg = "#64748b"
            pill_err_bg = "rgba(220, 38, 38, 28)"
            pill_err_fg = "#b91c1c"
            pwr_start_bg = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 42)"
            pwr_start_fg = acc
            pwr_start_hov = f"rgba({acc_q.red()}, {acc_q.green()}, {acc_q.blue()}, 74)"
            pwr_stop_hov_bg = "rgba(220, 38, 38, 28)"
            pwr_stop_hov_fg = "#b91c1c"

        self._card.setStyleSheet("#trafficPopoverCard { background: transparent; border: none; }")
        self.lblTitle.setStyleSheet(f"color: {text_pri}; font-size: 13px; font-weight: 700; background: transparent;")
        self.lblProxyTitle.setStyleSheet(f"color: {text_pri}; font-size: 13px; font-weight: 700; background: transparent;")
        pill_ss = (
            f"QLabel {{ color: {pill_fg}; background: {pill_bg}; border-radius: 8px; "
            f"padding: 1px 7px; font-size: 10px; font-weight: 600; }}"
        )
        self._pill_styles = {
            "info": pill_ss,
            "active": (
                f"QLabel {{ color: {pill_act_fg}; background: {pill_act_bg}; border-radius: 8px; "
                f"padding: 1px 7px; font-size: 10px; font-weight: 600; }}"
            ),
            "muted": (
                f"QLabel {{ color: {pill_mut_fg}; background: {pill_mut_bg}; border-radius: 8px; "
                f"padding: 1px 7px; font-size: 10px; font-weight: 600; }}"
            ),
            "error": (
                f"QLabel {{ color: {pill_err_fg}; background: {pill_err_bg}; border-radius: 8px; "
                f"padding: 1px 7px; font-size: 10px; font-weight: 600; }}"
            ),
        }
        self.lblAdapter.setStyleSheet(pill_ss)
        self.lblProxyMode.setStyleSheet(pill_ss)

        btn_ss = (
            f"QPushButton {{ color: {text_sec}; background: {btn_bg}; border: none; border-radius: 6px; "
            f"padding: 1px 6px; font-size: 10px; font-weight: 600; }}"
            f"QPushButton:hover {{ background: {btn_hover}; color: {text_pri}; }}"
            f"QPushButton:checked {{ background: {pill_bg}; color: {pill_fg}; }}"
            f"QPushButton:disabled {{ color: {pill_mut_fg}; background: {pill_mut_bg}; }}"
        )
        self.btnReset.setStyleSheet(btn_ss)

        self._power_start_ss = (
            f"QPushButton {{ color: {pwr_start_fg}; background: {pwr_start_bg}; border: none; border-radius: 6px; "
            f"padding: 1px 7px; font-size: 10px; font-weight: 600; }}"
            f"QPushButton:hover {{ background: {pwr_start_hov}; }}"
            f"QPushButton:disabled {{ color: {pill_mut_fg}; background: {pill_mut_bg}; }}"
        )
        self._power_stop_ss = (
            f"QPushButton {{ color: {text_sec}; background: {btn_bg}; border: none; border-radius: 6px; "
            f"padding: 1px 7px; font-size: 10px; font-weight: 600; }}"
            f"QPushButton:hover {{ background: {pwr_stop_hov_bg}; color: {pwr_stop_hov_fg}; }}"
            f"QPushButton:disabled {{ color: {pill_mut_fg}; background: {pill_mut_bg}; }}"
        )

        self._modeSegFrame.setStyleSheet(
            f"#proxyModeSegFrame {{ background: {seg_bg}; border: 1px solid {seg_bd}; border-radius: 7px; }}"
        )
        seg_btn_ss = (
            f"QPushButton {{ color: {text_sec}; background: transparent; border: none; border-radius: 5px; "
            f"padding: 0px 4px; font-size: 10px; font-weight: 600; }}"
            f"QPushButton:hover:!checked:enabled {{ background: {btn_hover}; color: {text_pri}; }}"
            f"QPushButton:checked {{ background: {seg_act_bg}; color: {seg_act_fg}; }}"
            f"QPushButton:disabled {{ color: {pill_mut_fg}; }}"
        )
        for btn in self._mode_buttons.values():
            btn.setStyleSheet(seg_btn_ss)

        sw_btn_ss = (
            f"QPushButton {{ color: {text_sec}; background: {btn_bg}; border: 1px solid {sw_off_bd}; "
            f"border-radius: 6px; padding: 0px 4px; font-size: 10px; font-weight: 600; }}"
            f"QPushButton:hover:!checked:enabled {{ background: {btn_hover}; color: {text_pri}; }}"
            f"QPushButton:checked {{ background: {sw_on_bg}; color: {sw_on_fg}; border: 1px solid {sw_on_bd}; }}"
            f"QPushButton:disabled {{ color: {pill_mut_fg}; background: {pill_mut_bg}; border: 1px solid transparent; }}"
        )
        for btn in (self.btnProxyLocal, self.btnProxySystem, self.btnProxyTun, self.btnProxyDirect):
            btn.setStyleSheet(sw_btn_ss)

        warn_bg = "rgba(245, 158, 11, 36)" if self._dark else "rgba(245, 158, 11, 26)"
        warn_fg = "#fde047" if self._dark else "#b45309"
        warn_bd = "rgba(251, 191, 36, 72)" if self._dark else "rgba(217, 119, 6, 60)"
        warn_hov = "rgba(245, 158, 11, 58)" if self._dark else "rgba(245, 158, 11, 44)"
        self._shortcut_fg_colors = {
            "default": text_pri,
            "accent": pill_fg,
            "warning": warn_fg,
            "success": sw_on_fg,
        }
        self._shortcut_styles = {
            "default": (
                f"QPushButton {{ color: {text_pri}; background: {btn_bg}; border: 1px solid {sw_off_bd}; "
                f"border-radius: 7px; padding: 0px 8px; font-size: 10px; font-weight: 600; }}"
                f"QPushButton:hover {{ background: {btn_hover}; border: 1px solid {seg_bd}; }}"
            ),
            "accent": (
                f"QPushButton {{ color: {pill_fg}; background: {pill_bg}; border: 1px solid {seg_bd}; "
                f"border-radius: 7px; padding: 0px 8px; font-size: 10px; font-weight: 600; }}"
                f"QPushButton:hover {{ background: {seg_act_bg}; color: {seg_act_fg}; }}"
            ),
            "warning": (
                f"QPushButton {{ color: {warn_fg}; background: {warn_bg}; border: 1px solid {warn_bd}; "
                f"border-radius: 7px; padding: 0px 8px; font-size: 10px; font-weight: 600; }}"
                f"QPushButton:hover {{ background: {warn_hov}; }}"
            ),
            "success": (
                f"QPushButton {{ color: {sw_on_fg}; background: {sw_on_bg}; border: 1px solid {sw_on_bd}; "
                f"border-radius: 7px; padding: 0px 8px; font-size: 10px; font-weight: 600; }}"
                f"QPushButton:hover {{ background: {pill_act_bg}; }}"
            ),
        }
        self._apply_shortcut_styles()
        if self._shortcut_buttons:
            self._relayout_shortcuts()

        sub_ss = f"color: {text_sec}; font-size: 10px; background: transparent;"
        self.lblSysDownTitle.setStyleSheet(f"color: {down_fg}; font-size: 10px; font-weight: 600; background: transparent;")
        self.lblSysUpTitle.setStyleSheet(f"color: {up_fg}; font-size: 10px; font-weight: 600; background: transparent;")
        self.lblProxyDownTitle.setStyleSheet(f"color: {p_down_fg}; font-size: 10px; font-weight: 600; background: transparent;")
        self.lblProxyUpTitle.setStyleSheet(f"color: {p_up_fg}; font-size: 10px; font-weight: 600; background: transparent;")

        val_ss = f"color: {text_pri}; font-size: 15px; font-weight: 700; background: transparent;"
        self.lblSysDownVal.setStyleSheet(val_ss)
        self.lblSysUpVal.setStyleSheet(val_ss)
        self.lblProxyDownVal.setStyleSheet(val_ss)
        self.lblProxyUpVal.setStyleSheet(val_ss)

        self.lblSysDownTot.setStyleSheet(sub_ss)
        self.lblSysUpTot.setStyleSheet(sub_ss)
        self.lblProxyDownTot.setStyleSheet(sub_ss)
        self.lblProxyUpTot.setStyleSheet(sub_ss)
        self.lblFooter.setStyleSheet(sub_ss)
        self.lblDirectDetail.setStyleSheet(
            f"color: {text_sec}; background: {direct_bg}; border-radius: 6px; "
            f"padding: 2px 8px; font-size: 10px;"
        )

        self.columnDivider.setStyleSheet(f"background: {div_bg}; border: none;")
        self.footerDivider.setStyleSheet(f"background: {div_bg}; border: none;")

        self.sysSparkline.set_style(
            dark=sp_dark,
            bg=sp_bg,
            border=sp_bd,
            grid=sp_grid,
            text=sp_txt,
            down_color=sys_dc,
            up_color=sys_uc,
        )
        self.proxySparkline.set_style(
            dark=sp_dark,
            bg=sp_bg,
            border=sp_bd,
            grid=sp_grid,
            text=sp_txt,
            down_color=px_dc,
            up_color=px_uc,
        )
        self._sync_proxy_controls()
        self._apply_direct_detail_text(self._direct_detail_raw_text, self._direct_detail_tooltip)
        self.update()

    def _activate_popover_layout(self):
        for lay in (
            self.layout(),
            self._card.layout(),
            self.proxyControlsBox.layout(),
        ):
            if lay is not None:
                lay.invalidate()
        self.adjustSize()
        for lay in (
            self.layout(),
            self._card.layout(),
            self.proxyControlsBox.layout(),
        ):
            if lay is not None:
                lay.activate()

    def apply_proxy_control_state(self, state: dict):
        """立即将插件缓存的代理控制态同步至浮卡控件，无需等待下一帧流量采样。"""
        if not isinstance(state, dict):
            return
        has_proxy = bool(state.get("enabled", True))
        vis_changed = (
            ((not self.proxyContainer.isHidden()) != has_proxy)
            or ((not self.lblDirectDetail.isHidden()) != has_proxy)
        )
        self.proxyContainer.setVisible(has_proxy)
        self.lblDirectDetail.setVisible(has_proxy)
        layout_changed = self._set_dual_mode(has_proxy)

        if has_proxy:
            running = bool(state.get("running", False))
            self._proxy_daemon_running = running
            self._proxy_mode = str(state.get("mode") or "") if running else ""
            self._last_mode_label = str(
                state.get("mode_label") or ("运行中" if running else "未运行")
            )
            self._proxy_local_on = bool(state.get("proxy_running", False)) if running else False
            self._proxy_sys_on = bool(state.get("system_proxy_active", False)) if running else False
            self._proxy_sys_occupied = bool(state.get("system_proxy_occupied", False)) if running else False
            self._proxy_sys_external = str(state.get("system_proxy_external") or "") if running else ""
            self._proxy_tun_on = bool(state.get("tun_enabled", False)) if running else False
            self._proxy_tun_running = bool(state.get("tun_running", False)) if running else False
            self._proxy_clash_bridge = bool(state.get("clash_bridge_active", False)) if running else False
            self._proxy_tun_standby = (
                (not self._proxy_tun_running) and bool(state.get("tun_standby_for_clash", False))
                if running else False
            )
            self._proxy_direct_passthrough = bool(state.get("direct_passthrough", True)) if running else False

            if not running:
                self.lblProxyDownVal.setText("0 B/s")
                self.lblProxyUpVal.setText("0 B/s")
                self.lblProxyDownTot.setText("累计 0 B")
                self.lblProxyUpTot.setText("累计 0 B")
                self._apply_direct_detail_text("直连透传  代理内核未运行")
            self._sync_proxy_controls()

        if vis_changed or layout_changed:
            self._activate_popover_layout()

    def update_snapshot(self, snap: TrafficSnapshot) -> bool:
        self._last_snapshot = snap
        if snap.active_adapters:
            nic = snap.active_adapters[0]
            if len(snap.active_adapters) > 1:
                nic = f"{nic} +{len(snap.active_adapters) - 1}"
            if len(nic) > 14:
                nic = nic[:13] + "…"
            self.lblAdapter.setText(nic)
        else:
            self.lblAdapter.setText("无活动网卡")

        self.lblSysDownVal.setText(format_speed(snap.system.down_bps))
        self.lblSysUpVal.setText(format_speed(snap.system.up_bps))
        self.lblSysDownTot.setText(f"本次 {format_bytes(snap.system.session_down_bytes)}")
        self.lblSysUpTot.setText(f"本次 {format_bytes(snap.system.session_up_bytes)}")
        self.sysSparkline.set_series(snap.history_down, snap.history_up)

        proxy = snap.proxy
        has_proxy = proxy is not None and proxy.enabled
        vis_changed = (
            ((not self.proxyContainer.isHidden()) != has_proxy)
            or ((not self.lblDirectDetail.isHidden()) != has_proxy)
        )
        self.proxyContainer.setVisible(has_proxy)
        self.lblDirectDetail.setVisible(has_proxy)
        layout_changed = self._set_dual_mode(has_proxy)
        if has_proxy and proxy is not None:
            self._proxy_daemon_running = bool(proxy.running)
            self._proxy_mode = str(proxy.mode or "")
            self._last_mode_label = str(proxy.mode_label or ("运行中" if proxy.running else "未运行"))
            self._proxy_local_on = bool(getattr(proxy, "proxy_running", proxy.active))
            self._proxy_sys_on = bool(getattr(proxy, "system_proxy_active", False))
            self._proxy_sys_occupied = bool(getattr(proxy, "system_proxy_occupied", False))
            self._proxy_sys_external = str(getattr(proxy, "system_proxy_external", "") or "")
            self._proxy_tun_on = bool(getattr(proxy, "tun_enabled", False))
            self._proxy_tun_running = bool(getattr(proxy, "tun_running", False))
            self._proxy_clash_bridge = bool(getattr(proxy, "clash_bridge_active", False))
            self._proxy_tun_standby = bool(getattr(proxy, "tun_standby_for_clash", False))
            self._proxy_direct_passthrough = bool(getattr(proxy, "direct_passthrough", True))

            if not proxy.running:
                self.lblProxyDownVal.setText("0 B/s")
                self.lblProxyUpVal.setText("0 B/s")
                self.lblProxyDownTot.setText("累计 0 B")
                self.lblProxyUpTot.setText("累计 0 B")
                self._apply_direct_detail_text("直连透传  代理内核未运行")
            else:
                self.lblProxyDownVal.setText(format_speed(proxy.proxy_down_bps))
                self.lblProxyUpVal.setText(format_speed(proxy.proxy_up_bps))
                self.lblProxyDownTot.setText(f"累计 {format_bytes(proxy.proxy_total_down)}")
                self.lblProxyUpTot.setText(f"累计 {format_bytes(proxy.proxy_total_up)}")
                d_spd = format_speed(proxy.direct_down_bps, compact=True).replace(" ", "")
                u_spd = format_speed(proxy.direct_up_bps, compact=True).replace(" ", "")
                d_tot = format_bytes(proxy.direct_total_down, compact=True)
                u_tot = format_bytes(proxy.direct_total_up, compact=True)
                compact_txt = f"直连透传  ↓ {d_spd} ({d_tot}) · ↑ {u_spd} ({u_tot})"
                state_tag = "已开启" if self._proxy_direct_passthrough else "已阻断"
                verbose_txt = (
                    f"直连透传（{state_tag}）  ↓ {format_speed(proxy.direct_down_bps)} ({format_bytes(proxy.direct_total_down)})"
                    f" · ↑ {format_speed(proxy.direct_up_bps)} ({format_bytes(proxy.direct_total_up)})"
                )
                self._apply_direct_detail_text(compact_txt, verbose_txt)
            self._sync_proxy_controls()
            self.proxySparkline.set_series(snap.proxy_history_down, snap.proxy_history_up)

        if vis_changed or layout_changed:
            self._activate_popover_layout()
            return True
        return False

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        card_r = QRectF(self._card.geometry())
        if card_r.width() <= 2.0 or card_r.height() <= 2.0:
            card_r = QRectF(self.rect()).adjusted(6.0, 6.0, -6.0, -6.0)

        is_naiwa = self._skin_id == "naiwa"
        is_aurora = self._skin_id == "aurora"

        # 1. 柔和多层外投影
        painter.save()
        painter.setPen(Qt.NoPen)
        sh_r, sh_g, sh_b = (58, 38, 10) if is_naiwa else (0, 0, 0)
        for spread, dy, alpha in ((5.0, 2.2, 16), (3.0, 1.4, 26), (1.4, 0.8, 36)):
            sr = card_r.adjusted(-spread * 0.7, -spread * 0.35 + dy, spread * 0.7, spread * 0.75 + dy)
            painter.setBrush(QColor(sh_r, sh_g, sh_b, alpha))
            painter.drawRoundedRect(sr, 12.5 + spread * 0.4, 12.5 + spread * 0.4)
        painter.restore()

        # 2. 卡片主体分层材质（奶蛙奶黄糖釉 / 星环深空极光 / 琉璃磨砂玻璃）
        body_r = card_r.adjusted(0.5, 0.5, -0.5, -0.5)
        radius = 12.5
        clip = QPainterPath()
        clip.addRoundedRect(body_r, radius, radius)

        painter.save()
        painter.setClipPath(clip)
        painter.setPen(Qt.NoPen)

        bg_grad = QLinearGradient(body_r.topLeft(), body_r.bottomLeft())
        if is_naiwa:
            if self._dark:
                bg_grad.setColorAt(0.0, QColor(54, 41, 22, 246))
                bg_grad.setColorAt(0.55, QColor(36, 27, 15, 248))
                bg_grad.setColorAt(1.0, QColor(26, 20, 12, 250))
            else:
                bg_grad.setColorAt(0.0, QColor(255, 252, 238, 250))
                bg_grad.setColorAt(0.55, QColor(254, 244, 206, 248))
                bg_grad.setColorAt(1.0, QColor(252, 232, 168, 246))
            painter.setBrush(QBrush(bg_grad))
            painter.drawRoundedRect(body_r, radius, radius)

            # 右上角暖阳柔光晕
            bloom_r = body_r.width() * 0.62
            bloom = QRadialGradient(body_r.right() - body_r.width() * 0.16, body_r.top() + 18.0, bloom_r)
            bloom.setColorAt(0.0, QColor(250, 204, 21, 46 if self._dark else 62))
            bloom.setColorAt(1.0, QColor(250, 204, 21, 0))
            painter.setBrush(QBrush(bloom))
            painter.drawRect(body_r)

            # 顶部柔和釉面高光
            sheen_r = QRectF(body_r.left(), body_r.top(), body_r.width(), body_r.height() * 0.28)
            sheen = QLinearGradient(sheen_r.topLeft(), sheen_r.bottomLeft())
            sheen.setColorAt(0.0, QColor(255, 248, 220, 26) if self._dark else QColor(255, 255, 255, 150))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setBrush(QBrush(sheen))
            painter.drawRect(sheen_r)

            # 顶部 3px 奶蛙蜂蜜金饰条
            bar_r = QRectF(body_r.left(), body_r.top(), body_r.width(), 3.0)
            bar_grad = QLinearGradient(bar_r.topLeft(), bar_r.topRight())
            if self._dark:
                bar_grad.setColorAt(0.0, QColor("#fde047"))
                bar_grad.setColorAt(0.5, QColor("#f59e0b"))
                bar_grad.setColorAt(1.0, QColor("#d97706"))
            else:
                bar_grad.setColorAt(0.0, QColor("#fde047"))
                bar_grad.setColorAt(0.5, QColor("#f59e0b"))
                bar_grad.setColorAt(1.0, QColor("#fbbf24"))
            painter.setBrush(QBrush(bar_grad))
            painter.drawRect(bar_r)
        elif is_aurora:
            if self._dark:
                bg_grad.setColorAt(0.0, QColor(22, 29, 48, 246))
                bg_grad.setColorAt(1.0, QColor(11, 16, 30, 250))
            else:
                bg_grad.setColorAt(0.0, QColor(245, 250, 255, 250))
                bg_grad.setColorAt(1.0, QColor(235, 242, 255, 248))
            painter.setBrush(QBrush(bg_grad))
            painter.drawRoundedRect(body_r, radius, radius)

            # 左上青蓝 + 右下紫罗兰双极光晕
            g1 = QRadialGradient(body_r.left() + 26.0, body_r.top() + 18.0, body_r.width() * 0.58)
            g1.setColorAt(0.0, QColor(56, 189, 248, 38) if self._dark else QColor(14, 165, 233, 38))
            g1.setColorAt(1.0, QColor(56, 189, 248, 0) if self._dark else QColor(14, 165, 233, 0))
            painter.setBrush(QBrush(g1))
            painter.drawRect(body_r)

            g2 = QRadialGradient(body_r.right() - 24.0, body_r.bottom() - 20.0, body_r.width() * 0.54)
            g2.setColorAt(0.0, QColor(167, 139, 250, 30) if self._dark else QColor(139, 92, 246, 32))
            g2.setColorAt(1.0, QColor(167, 139, 250, 0) if self._dark else QColor(139, 92, 246, 0))
            painter.setBrush(QBrush(g2))
            painter.drawRect(body_r)

            if not self._dark:
                sheen_r = QRectF(body_r.left(), body_r.top(), body_r.width(), body_r.height() * 0.28)
                sheen = QLinearGradient(sheen_r.topLeft(), sheen_r.bottomLeft())
                sheen.setColorAt(0.0, QColor(255, 255, 255, 150))
                sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
                painter.setBrush(QBrush(sheen))
                painter.drawRect(sheen_r)

            # 顶部 2.5px 极光霓虹饰条
            bar_r = QRectF(body_r.left(), body_r.top(), body_r.width(), 2.5)
            bar_grad = QLinearGradient(bar_r.topLeft(), bar_r.topRight())
            if self._dark:
                bar_grad.setColorAt(0.0, QColor("#38bdf8"))
                bar_grad.setColorAt(0.5, QColor("#818cf8"))
                bar_grad.setColorAt(1.0, QColor("#2dd4bf"))
            else:
                bar_grad.setColorAt(0.0, QColor("#0284c7"))
                bar_grad.setColorAt(0.5, QColor("#6366f1"))
                bar_grad.setColorAt(1.0, QColor("#0d9488"))
            painter.setBrush(QBrush(bar_grad))
            painter.drawRect(bar_r)
        else:
            p_pop = get_palette(dark=self._dark)
            t_r, t_g, t_b = p_pop["card_bg_top"]
            b_r, b_g, b_b = p_pop["card_bg_bot"]
            if self._dark:
                bg_grad.setColorAt(0.0, QColor(t_r, t_g, t_b, 244))
                bg_grad.setColorAt(1.0, QColor(b_r, b_g, b_b, 248))
                sheen_alpha = 26
            else:
                bg_grad.setColorAt(0.0, QColor(t_r, t_g, t_b, 248))
                bg_grad.setColorAt(1.0, QColor(b_r, b_g, b_b, 244))
                sheen_alpha = 150
            painter.setBrush(QBrush(bg_grad))
            painter.drawRoundedRect(body_r, radius, radius)

            sheen_r = QRectF(body_r.left(), body_r.top(), body_r.width(), body_r.height() * 0.28)
            sheen = QLinearGradient(sheen_r.topLeft(), sheen_r.bottomLeft())
            sheen.setColorAt(0.0, QColor(255, 255, 255, sheen_alpha))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setBrush(QBrush(sheen))
            painter.drawRect(sheen_r)
        painter.restore()

        # 3. 精致渐变外框描边
        painter.save()
        rim_grad = QLinearGradient(body_r.topLeft(), body_r.bottomRight())
        if is_naiwa:
            if self._dark:
                rim_grad.setColorAt(0.0, QColor(245, 198, 66, 185))
                rim_grad.setColorAt(1.0, QColor(186, 134, 22, 140))
                rim_w = 1.2
            else:
                rim_grad.setColorAt(0.0, QColor(217, 158, 28, 220))
                rim_grad.setColorAt(1.0, QColor(180, 122, 18, 195))
                rim_w = 1.25
        elif is_aurora:
            if self._dark:
                rim_grad.setColorAt(0.0, QColor(56, 189, 248, 130))
                rim_grad.setColorAt(1.0, QColor(167, 139, 250, 88))
                rim_w = 1.1
            else:
                rim_grad.setColorAt(0.0, QColor(14, 165, 233, 165))
                rim_grad.setColorAt(1.0, QColor(139, 92, 246, 135))
                rim_w = 1.15
        elif self._dark:
            p_rim = get_palette(dark=True)
            rs_r, rs_g, rs_b = p_rim["card_rim_start"]
            re_r, re_g, re_b = p_rim["card_rim_end"]
            rim_grad.setColorAt(0.0, QColor(rs_r, rs_g, rs_b, 92))
            rim_grad.setColorAt(1.0, QColor(re_r, re_g, re_b, 56))
            rim_w = 1.0
        else:
            p_rim = get_palette(dark=False)
            rs_r, rs_g, rs_b = p_rim["card_rim_start"]
            re_r, re_g, re_b = p_rim["card_rim_end"]
            rim_grad.setColorAt(0.0, QColor(rs_r, rs_g, rs_b, 210))
            rim_grad.setColorAt(1.0, QColor(re_r, re_g, re_b, 105))
            rim_w = 1.0
        painter.setPen(QPen(QBrush(rim_grad), rim_w))
        painter.setBrush(Qt.NoBrush)
        painter.drawRoundedRect(body_r, radius, radius)
        painter.restore()
        super().paintEvent(event)

    def enterEvent(self, event):
        self.hoveredChanged.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.hoveredChanged.emit(False)
        super().leaveEvent(event)
