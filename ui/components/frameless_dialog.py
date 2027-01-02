"""通用无边框弹窗基类 — 支持深浅主题、拖拽、按钮自定义"""

from html import escape as html_escape
from PySide6.QtCore import Qt, QPoint, QPointF, QRect, QRectF, QEvent, QEasingCurve, QPropertyAnimation
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QVBoxLayout, QHBoxLayout, QLabel,
    QScrollArea, QWidget, QTextBrowser, QAbstractButton,
)
from qfluentwidgets import (
    PrimaryPushButton, PushButton, InfoBar, IconWidget,
    FluentIcon as FIF, isDarkTheme, setCustomStyleSheet,
)
from typing import Optional

from ui.components.window_controls import WindowControlButton
from ui.theme import (
    adapt_accent_for_mode,
    connect_theme_watcher,
    get_dialog_colors,
    get_palette,
    install_fluent_theme_hooks,
    normalize_hex_color,
    parse_css_color,
)


def _theme_colors():
    """根据当前主题与配色方案返回 (bg, text, sec, border)"""
    return get_dialog_colors()


def _remove_native_border(widget: QWidget):
    """移除 Win11 给无边框窗口默认绘制的系统边框（圆角外的一圈矩形直角边框）"""
    try:
        import ctypes
        hwnd = int(widget.winId())
        # DWMWA_BORDER_COLOR=34, DWMWA_COLOR_NONE=0xFFFFFFFF
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 34, ctypes.byref(ctypes.c_ulong(0xFFFFFFFF)), 4)
    except Exception:
        pass


def _position_dialog(widget: QWidget, parent: Optional[QWidget] = None):
    """智能定位弹窗

    父窗口可见 → 在父窗口中央弹出（跟随父窗口所在屏幕，多屏友好）；
    否则 → 以鼠标位置为中心弹出（贴近用户操作点，避免突兀地飞到屏幕中央）。
    最终位置始终钳制在对应屏幕的可用区域内（避开任务栏）。
    """
    anchor_center = None
    if isinstance(parent, QWidget):
        top = parent.window()
        if top is not widget and top.isVisible():
            anchor_center = top.geometry().center()

    if anchor_center is None:
        anchor_center = QCursor.pos()

    screen = QGuiApplication.screenAt(anchor_center) or QGuiApplication.primaryScreen()
    if screen is None:
        return
    sg = screen.availableGeometry()
    w, h = widget.width(), widget.height()
    x = max(sg.left(), min(anchor_center.x() - w // 2, sg.right() + 1 - w))
    y = max(sg.top(), min(anchor_center.y() - h // 2, sg.bottom() + 1 - h))
    widget.move(x, y)


def _center_on_screen(widget, width: int, height: int):
    """兼容入口：旧版本导出过此函数，统一改走 _position_dialog"""
    _position_dialog(widget, None)


_NON_STANDARD_TOAST_HOST_NAMES = frozenset({"FloatBall", "TrafficCapsule", "TrafficPopover"})


def is_standard_toast_host(widget: Optional[QWidget]) -> bool:
    """判断控件是否属于可见的标准窗口/对话框（排除悬浮球、流量浮窗、菜单等非标准窗口）"""
    if not isinstance(widget, QWidget):
        return False
    try:
        import shiboken6

        if not shiboken6.isValid(widget):
            return False
        if not widget.isVisible():
            return False
        top = widget.window()
        if not isinstance(top, QWidget) or not shiboken6.isValid(top):
            return False
        if not top.isVisible() or top.isMinimized():
            return False
        if top.objectName() in _NON_STANDARD_TOAST_HOST_NAMES:
            return False
        return top.windowType() in (Qt.Window, Qt.Dialog)
    except Exception:
        return False


def find_toast_parent() -> Optional[QWidget]:
    """查找当前可见的标准窗口宿主（排除悬浮球、流量浮窗、菜单等非标准窗口）"""
    try:
        w = QApplication.activeWindow()
        if is_standard_toast_host(w):
            return w
        for top in QApplication.topLevelWidgets():
            if is_standard_toast_host(top):
                return top
    except Exception:
        pass
    return None


def show_toast(
    kind: str,
    title: str,
    content: str,
    duration: int = 3000,
    parent: Optional[QWidget] = None,
    logger=None,
):
    """统一安全 InfoBar 提示入口（仅在显式提供可见标准窗口 parent 时显示）"""
    if not is_standard_toast_host(parent):
        if logger is not None:
            logger.info(f"[Toast/{kind}] {title}: {content}")
        return
    install_fluent_theme_hooks()
    try:
        getattr(InfoBar, kind)(
            title=title,
            content=content,
            duration=duration,
            parent=parent,
        )
    except Exception:
        if logger is not None:
            logger.info(f"[Toast/{kind}] {title}: {content}")


class _ToneBadge(QWidget):
    """快捷弹窗语义图标徽章（动态读取全局色板绘制，实时响应主题与配色切换）。"""

    _TONE_KEYS = {
        "info": ("accent", "accent_bg", "accent_border"),
        "link": ("accent", "accent_bg", "accent_border"),
        "success": ("success_fg", "success_bg", "success_border"),
        "warning": ("warning_fg", "warning_bg", "warning_border"),
        "danger": ("error_fg", "error_bg", "error_border"),
    }

    def __init__(self, tone: str = "info", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._tone = tone if tone in self._TONE_KEYS else "info"
        self.setFixedSize(36, 36)

    def paintEvent(self, event):
        p = get_palette()
        fg_key, bg_key, bd_key = self._TONE_KEYS.get(self._tone, self._TONE_KEYS["info"])
        fg = parse_css_color(p[fg_key], fallback="#0067c0")
        bg = parse_css_color(p[bg_key], fallback="#e8f2fc")
        bd = parse_css_color(p[bd_key], fallback="#b8d4f0")

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(1.0, 1.0, self.width() - 2.0, self.height() - 2.0)
        painter.setBrush(bg)
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(rect, 10.0, 10.0)

        cx, cy = self.width() / 2.0, self.height() / 2.0
        pen = QPen(fg, 2.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        if self._tone == "success":
            path = QPainterPath()
            path.moveTo(cx - 5.5, cy + 0.3)
            path.lineTo(cx - 1.6, cy + 4.2)
            path.lineTo(cx + 5.8, cy - 3.8)
            painter.setBrush(Qt.NoBrush)
            painter.setPen(pen)
            painter.drawPath(path)
        elif self._tone in ("warning", "danger"):
            painter.setPen(pen)
            painter.drawLine(QPointF(cx, cy - 6.0), QPointF(cx, cy + 1.2))
            painter.setPen(Qt.NoPen)
            painter.setBrush(fg)
            painter.drawEllipse(QRectF(cx - 1.3, cy + 3.6, 2.6, 2.6))
        elif self._tone == "link":
            painter.setBrush(Qt.NoBrush)
            painter.setPen(pen)
            painter.drawLine(QPointF(cx - 4.8, cy + 4.8), QPointF(cx + 4.8, cy - 4.8))
            path = QPainterPath()
            path.moveTo(cx - 1.2, cy - 4.8)
            path.lineTo(cx + 4.8, cy - 4.8)
            path.lineTo(cx + 4.8, cy + 1.2)
            painter.drawPath(path)
        else:
            painter.setPen(Qt.NoPen)
            painter.setBrush(fg)
            painter.drawEllipse(QRectF(cx - 1.3, cy - 6.4, 2.6, 2.6))
            painter.setPen(pen)
            painter.drawLine(QPointF(cx, cy - 1.4), QPointF(cx, cy + 6.0))
        painter.end()


def _danger_button_stylesheet(dark: bool) -> str:
    if dark:
        bg, hov, prs, dis = "#d13438", "#e04347", "#b52b2f", "#6e393b"
    else:
        bg, hov, prs, dis = "#c42b1c", "#a82316", "#8f1d12", "#e5a9a3"
    return (
        f"PrimaryPushButton {{"
        f" background-color: {bg}; color: #ffffff;"
        f" border: 1px solid {bg}; border-radius: 6px;"
        f" padding: 5px 12px 6px 12px; font-size: 14px; }}"
        f"PrimaryPushButton:hover {{ background-color: {hov}; border-color: {hov}; }}"
        f"PrimaryPushButton:pressed {{ background-color: {prs}; border-color: {prs}; color: rgba(255, 255, 255, 0.85); }}"
        f"PrimaryPushButton:disabled {{ background-color: {dis}; border-color: {dis}; color: rgba(255, 255, 255, 0.72); }}"
    )


class FramelessDialog(QDialog):
    """通用无边框弹窗

    快速创建风格统一的确认/信息/输入弹窗。

    show_message(title, content)  → 信息弹窗
    show_confirm(title, content)  → 确认弹窗，返回 bool
    """

    _RESIZE_MARGIN = 6
    _OUTER_RESIZE_MARGIN = 6
    _NORMAL_MARGINS = (16, 10, 16, 16)

    def __init__(
        self,
        parent=None,
        resizable: bool = False,
        stay_on_top: bool = True,
        minimizable: Optional[bool] = None,
    ):
        super().__init__(parent)
        install_fluent_theme_hooks()
        self._resizable = bool(resizable)
        self._stay_on_top = bool(stay_on_top)
        self._minimizable = (
            (self._resizable and not self._stay_on_top)
            if minimizable is None
            else bool(minimizable)
        )
        self._is_dragging = False
        self._drag_pos = QPoint()
        self._resize_edges = ""
        self._resize_start_global = QPoint()
        self._resize_start_geo = QRect()
        self._is_maximized = False
        self._normal_geo: Optional[QRect] = None
        self._min_btn: Optional[WindowControlButton] = None
        self._max_btn: Optional[WindowControlButton] = None
        self._close_btn: Optional[WindowControlButton] = None
        self._title_accent: Optional[QLabel] = None
        self._result_value = False
        self._title_bar: Optional[QWidget] = None
        self._fade_anim: Optional[QPropertyAnimation] = None

        # 默认置顶（小弹窗不被悬浮球遮挡）；大工作台窗口可设 stay_on_top=False 以保持普通 Z 序
        if self._stay_on_top:
            self.setWindowFlags(
                Qt.FramelessWindowHint | Qt.Dialog | Qt.WindowStaysOnTopHint)
            if isinstance(parent, QWidget):
                top = parent.window()
                if (
                    top is not None
                    and top is not self
                    and top.objectName() not in _NON_STANDARD_TOAST_HOST_NAMES
                    and top.windowType() in (Qt.Window, Qt.Dialog)
                ):
                    # 仅阻塞父窗口，避免应用级模态锁死其它独立功能窗口
                    self.setWindowModality(Qt.WindowModal)
        else:
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setObjectName("framelessDialog")

        # 主布局：四周留出阴影绘制空间
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(*self._NORMAL_MARGINS)
        self._layout.setSpacing(0)

        # ── outer 容器：真正 clip 圆角（投影改由轻量 paintEvent 绘制，避免大窗 CPU 高斯模糊卡顿） ──
        self._outer = QWidget(self)
        self._outer.setObjectName("fdOuter")
        self._outerLayout = QVBoxLayout(self._outer)
        self._outerLayout.setContentsMargins(0, 0, 0, 0)
        self._outerLayout.setSpacing(0)
        self._layout.addWidget(self._outer)

        self._content_layout: Optional[QVBoxLayout] = None

        self._setup_theme()
        self._build_title_bar()
        connect_theme_watcher(self, "refresh_theme")

        if self._resizable:
            # WA_Hover 可确保鼠标在子控件上移动时也通知顶层弹窗，避免边缘缩放指针卡死
            self.setAttribute(Qt.WA_Hover, True)
            self.setMouseTracking(True)

    def _setup_theme(self, radius: int = 12):
        p = get_palette()
        bg = str(p["dialog_bg"])
        border = str(p["dialog_border"])
        self._outer.setStyleSheet(f"""
            #fdOuter {{
                background: {bg};
                border: 1px solid {border};
                border-radius: {radius}px;
            }}
        """)
        if getattr(self, "_title_bar", None) is not None:
            self._title_bar.setStyleSheet(f"""
                #fdTitleBar {{
                    background: {p['titlebar_bg']};
                    border-bottom: 1px solid {p['titlebar_border']};
                    border-top-left-radius: {radius}px;
                    border-top-right-radius: {radius}px;
                }}
            """)
        if getattr(self, "_title_accent", None) is not None:
            self._title_accent.setStyleSheet(
                f"background: {p['accent']}; border-radius: 2px;"
            )

    def _refresh_title_buttons(self, palette: Optional[dict] = None):
        p = palette if palette is not None else get_palette()
        for btn in (self._min_btn, self._max_btn, self._close_btn):
            if btn is not None:
                btn.apply_theme(p, variant="dialog")

    def refresh_theme(self):
        """响应全局明暗主题与配色方案切换，实时刷新弹窗外框、标题栏与子类内容"""
        radius = 0 if self._is_maximized else 12
        self._setup_theme(radius=radius)
        _, text, _, _ = _theme_colors()
        if getattr(self, "_title_label", None) is not None:
            self._title_label.setStyleSheet(
                f"color: {text}; font-size: 14px; font-weight: bold; background: transparent;"
            )
        self._refresh_title_buttons(get_palette())
        self._on_theme_changed()

    def _on_theme_changed(self):
        """供子类覆写的主题变更刷新钩子"""
        pass

    def _build_title_bar(self):
        p = get_palette()
        text = str(p["text"])

        bar = QWidget(self._outer)
        bar.setObjectName("fdTitleBar")
        bar.setFixedHeight(44)
        bar.setStyleSheet(f"""
            #fdTitleBar {{
                background: {p['titlebar_bg']};
                border-bottom: 1px solid {p['titlebar_border']};
                border-top-left-radius: 12px;
                border-top-right-radius: 12px;
            }}
        """)
        tb = QHBoxLayout(bar)
        tb.setContentsMargins(16, 0, 8, 0)
        tb.setSpacing(8)

        accent_bar = QLabel(bar)
        accent_bar.setFixedSize(3, 14)
        accent_bar.setStyleSheet(f"background: {p['accent']}; border-radius: 2px;")
        tb.addWidget(accent_bar, 0, Qt.AlignVCenter)
        self._title_accent = accent_bar

        self._title_label = QLabel("提示", bar)
        self._title_label.setStyleSheet(
            f"color: {text}; font-size: 14px; font-weight: bold; background: transparent;"
        )
        tb.addWidget(self._title_label, 0, Qt.AlignVCenter)
        tb.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(4)

        if self._minimizable:
            min_btn = WindowControlButton(
                "min",
                parent=bar,
                radius=6.0,
                icon_size=10.0,
                cursor=Qt.PointingHandCursor,
            )
            min_btn.setFixedSize(34, 28)
            min_btn.clicked.connect(self.showMinimized)
            btn_row.addWidget(min_btn, 0, Qt.AlignVCenter)
            self._min_btn = min_btn

        if self._resizable:
            max_btn = WindowControlButton(
                "max",
                parent=bar,
                radius=6.0,
                icon_size=10.0,
                cursor=Qt.PointingHandCursor,
            )
            max_btn.setFixedSize(34, 28)
            max_btn.clicked.connect(self.toggle_maximize)
            btn_row.addWidget(max_btn, 0, Qt.AlignVCenter)
            self._max_btn = max_btn

        close_btn = WindowControlButton(
            "close",
            parent=bar,
            radius=6.0,
            icon_size=10.0,
            cursor=Qt.PointingHandCursor,
        )
        close_btn.setFixedSize(34, 28)
        close_btn.clicked.connect(self.reject)
        btn_row.addWidget(close_btn, 0, Qt.AlignVCenter)
        self._close_btn = close_btn

        tb.addLayout(btn_row)
        self._refresh_title_buttons(p)
        self._outerLayout.addWidget(bar)
        self._title_bar = bar

    def fit_initial_size(
        self,
        width: int,
        height: int,
        min_w: int = 480,
        min_h: int = 360,
        parent: Optional[QWidget] = None,
    ):
        """按布局真实最小尺寸与屏幕可用区域计算初始与最小尺寸（应在所有子控件添加完成后调用）"""
        anchor = None
        if isinstance(parent, QWidget):
            top = parent.window()
            if top is not self and top.isVisible():
                anchor = top.geometry().center()
        if anchor is None:
            anchor = QCursor.pos()
        screen = QGuiApplication.screenAt(anchor) or QGuiApplication.primaryScreen()

        # 先激活布局以获取所有子控件真实的 minimumSizeHint，确保最小尺寸绝不挤压任何组件
        if self._layout is not None:
            self._layout.activate()
        layout_min = self.minimumSizeHint()
        eff_min_w = max(int(min_w), layout_min.width())
        eff_min_h = max(int(min_h), layout_min.height())

        w = max(int(width), eff_min_w)
        h = max(int(height), eff_min_h)
        if screen is not None:
            sg = screen.availableGeometry()
            eff_min_w = min(eff_min_w, sg.width())
            eff_min_h = min(eff_min_h, sg.height())
            max_init_w = max(eff_min_w, int(sg.width() * 0.92))
            max_init_h = max(eff_min_h, int(sg.height() * 0.90))
            w = max(eff_min_w, min(w, max_init_w, sg.width()))
            h = max(eff_min_h, min(h, max_init_h, sg.height()))

        self.setMinimumSize(eff_min_w, eff_min_h)
        self.resize(w, h)
        _position_dialog(self, parent)

    def hasHeightForWidth(self) -> bool:
        """可缩放顶层弹窗禁用基于首选 heightForWidth 的硬性高度下限。

        Qt 的 QWidgetItem::minimumHeightForWidth 会退回调用子控件的首选 heightForWidth()
        （如 QStackedWidget/FlowLayout + TableWidget 会把表格首选 sizeHint 高度当成最小高度），
        导致 Windows 端 QWindowsWindow::setGeometry 收到高于 minimumSize/MINMAXINFO 的高度反弹与警告。
        内部子布局仍完整保留 heightForWidth 换行能力。
        """
        if self._resizable:
            return False
        return super().hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:
        if self._resizable:
            return -1
        return super().heightForWidth(width)

    def disable_auto_default(self):
        """取消弹窗内所有按钮的 autoDefault/default，防止输入框按回车误触工具栏按钮"""
        for btn in self.findChildren(QAbstractButton):
            if hasattr(btn, "setAutoDefault"):
                btn.setAutoDefault(False)
            if hasattr(btn, "setDefault"):
                btn.setDefault(False)

    def toggle_maximize(self):
        """最大化与还原切换（仅 resizable=True 弹窗有效）"""
        if not self._resizable:
            return
        if self._is_maximized:
            self._is_maximized = False
            self._layout.setContentsMargins(*self._NORMAL_MARGINS)
            self._setup_theme(radius=12)
            if self._normal_geo is not None:
                self.setGeometry(self._normal_geo)
            if self._max_btn is not None:
                self._max_btn.setMaxState(False)
        else:
            self._normal_geo = self.geometry()
            self._is_maximized = True
            self._layout.setContentsMargins(0, 0, 0, 0)
            self._setup_theme(radius=0)
            screen = (
                QGuiApplication.screenAt(self.geometry().center())
                or QGuiApplication.primaryScreen()
            )
            if screen is not None:
                self.setGeometry(screen.availableGeometry())
            if self._max_btn is not None:
                self._max_btn.setMaxState(True)
        self._resize_edges = ""
        if self._is_maximized:
            self.unsetCursor()
        else:
            self._update_resize_cursor(self.mapFromGlobal(QCursor.pos()))

    def add_content(self, widget: QWidget, stretch: int = 1):
        """向内容区添加控件"""
        if self._content_layout is None:
            content = QWidget(self._outer)
            content.setObjectName("fdContent")
            content.setStyleSheet("background: transparent;")
            self._content_layout = QVBoxLayout(content)
            self._content_layout.setContentsMargins(24, 12, 24, 20)
            self._content_layout.setSpacing(16)
            self._outerLayout.addWidget(content, 1)

        self._content_layout.addWidget(widget, stretch)

    def add_buttons(self, *buttons: QWidget):
        """添加按钮行（右对齐，复用 fdContent 外边距避免双倍缩进）"""
        row = QWidget(self._outer)
        row.setObjectName("fdBtnRow")
        row.setStyleSheet("background: transparent;")
        br = QHBoxLayout(row)
        br.setContentsMargins(0, 4, 0, 0)
        br.setSpacing(12)
        br.addStretch(1)
        for b in buttons:
            br.addWidget(b)
        self.add_content(row, 0)

    # ── 边缘拖拽缩放 & 标题栏拖拽 ──

    def _hit_resize_edges(self, pos_in_self: QPoint) -> str:
        """判断鼠标相对 _outer 边缘命中的缩放方向（组合 n/s/w/e）"""
        if not self._resizable or self._is_maximized:
            return ""
        child = self.childAt(pos_in_self)
        ctrl_btns = tuple(
            b for b in (self._min_btn, self._max_btn, self._close_btn) if b is not None
        )
        if child is not None and child in ctrl_btns:
            return ""
        r = self._outer.geometry()
        m_in = self._RESIZE_MARGIN
        m_out = self._OUTER_RESIZE_MARGIN
        # 允许命中 _outer 外扩阴影边缘及内缩 _RESIZE_MARGIN 像素
        if not r.adjusted(-m_out, -m_out, m_out, m_out).contains(pos_in_self):
            return ""
        edges = ""
        if pos_in_self.y() <= r.top() + m_in:
            edges += "n"
        elif pos_in_self.y() >= r.bottom() - m_in:
            edges += "s"
        if pos_in_self.x() <= r.left() + m_in:
            edges += "w"
        elif pos_in_self.x() >= r.right() - m_in:
            edges += "e"
        return edges

    @staticmethod
    def _cursor_for_edges(edges: str):
        if edges in ("n", "s"):
            return Qt.SizeVerCursor
        if edges in ("w", "e"):
            return Qt.SizeHorCursor
        if edges in ("nw", "se"):
            return Qt.SizeFDiagCursor
        if edges in ("ne", "sw"):
            return Qt.SizeBDiagCursor
        return None

    def _update_resize_cursor(self, pos_in_self: QPoint):
        cur = self._cursor_for_edges(self._hit_resize_edges(pos_in_self))
        if cur is not None:
            if self.cursor().shape() != cur:
                self.setCursor(cur)
        elif self.cursor().shape() != Qt.ArrowCursor:
            self.unsetCursor()

    def _apply_resize(self, global_pos: QPoint):
        dx = global_pos.x() - self._resize_start_global.x()
        dy = global_pos.y() - self._resize_start_global.y()
        geo = QRect(self._resize_start_geo)
        layout_min = self.minimumSizeHint()
        min_w = max(self.minimumWidth(), layout_min.width(), 320)
        min_h = max(self.minimumHeight(), layout_min.height(), 240)

        if "e" in self._resize_edges:
            geo.setRight(max(geo.left() + min_w - 1, geo.right() + dx))
        if "s" in self._resize_edges:
            geo.setBottom(max(geo.top() + min_h - 1, geo.bottom() + dy))
        if "w" in self._resize_edges:
            new_left = min(geo.right() - min_w + 1, geo.left() + dx)
            geo.setLeft(new_left)
        if "n" in self._resize_edges:
            new_top = min(geo.bottom() - min_h + 1, geo.top() + dy)
            geo.setTop(new_top)
        self.setGeometry(geo)

    def event(self, event):
        if self._resizable:
            t = event.type()
            if t == QEvent.HoverMove:
                if (
                    not self._resize_edges
                    and not self._is_dragging
                    and QApplication.mouseButtons() == Qt.NoButton
                ):
                    self._update_resize_cursor(event.position().toPoint())
            elif t in (QEvent.HoverLeave, QEvent.WindowDeactivate):
                if not self._resize_edges:
                    self._is_dragging = False
                    self.unsetCursor()
        return super().event(event)

    def leaveEvent(self, event):
        if self._resizable and not self._resize_edges:
            self.unsetCursor()
        super().leaveEvent(event)

    def hideEvent(self, event):
        self._resize_edges = ""
        self._is_dragging = False
        if self._resizable:
            self.unsetCursor()
        super().hideEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent):
        if (
            self._resizable
            and event.button() == Qt.LeftButton
            and self._title_bar is not None
        ):
            pos = event.position().toPoint()
            child = self.childAt(pos)
            ctrl_btns = tuple(
                b for b in (self._min_btn, self._max_btn, self._close_btn) if b is not None
            )
            if child is not None and child in ctrl_btns:
                event.accept()
                return
            pos_in_outer = self._outer.mapFrom(self, pos)
            if self._title_bar.geometry().contains(pos_in_outer):
                self._is_dragging = False
                self._resize_edges = ""
                self.toggle_maximize()
                event.accept()
                return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent):
        if event.button() == Qt.LeftButton:
            pos = event.position().toPoint()
            edges = self._hit_resize_edges(pos)
            if edges:
                self._resize_edges = edges
                self._resize_start_global = event.globalPosition().toPoint()
                self._resize_start_geo = self.geometry()
                event.accept()
                return
            # 按下点落在标题栏内才开始拖拽（需换算到 _outer 坐标，主布局有阴影留白）
            if self._title_bar is not None:
                pos_in_outer = self._outer.mapFrom(self, pos)
                if self._title_bar.geometry().contains(pos_in_outer):
                    self._is_dragging = True
                    self._drag_pos = event.globalPosition().toPoint() - self.pos()
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent):
        if not (event.buttons() & Qt.LeftButton):
            if self._resize_edges or self._is_dragging:
                self._resize_edges = ""
                self._is_dragging = False
                if self._resizable:
                    self._update_resize_cursor(event.position().toPoint())
        if self._resize_edges:
            self._apply_resize(event.globalPosition().toPoint())
            event.accept()
            return
        if self._is_dragging:
            gpos = event.globalPosition().toPoint()
            if self._is_maximized:
                # 最大化状态拖拽标题栏：先还原并让鼠标落在新标题栏比例位置
                ratio = event.position().x() / max(self.width(), 1)
                self.toggle_maximize()
                new_x = int(gpos.x() - self.width() * ratio)
                new_y = gpos.y() - 24
                self.move(new_x, new_y)
                self._drag_pos = gpos - self.pos()
            else:
                self.move(gpos - self._drag_pos)
            event.accept()
            return
        if self._resizable and event.buttons() == Qt.NoButton:
            self._update_resize_cursor(event.position().toPoint())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        if self._resize_edges:
            self._resize_edges = ""
            self._update_resize_cursor(event.position().toPoint())
            event.accept()
            return
        if self._is_dragging:
            self._is_dragging = False
            if self._resizable:
                self._update_resize_cursor(event.position().toPoint())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        if not self._is_maximized and self._outer is not None:
            outer_r = QRectF(self._outer.geometry())
            if outer_r.width() > 2.0 and outer_r.height() > 2.0:
                painter = QPainter(self)
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.setPen(Qt.NoPen)
                dark = bool(get_palette().get("dark", False))
                alphas = (24, 38, 54) if dark else (16, 26, 38)
                for (spread, dy), alpha in zip(((8.0, 4.0), (5.0, 2.5), (2.5, 1.2)), alphas):
                    sr = outer_r.adjusted(
                        -spread * 0.85,
                        -spread * 0.55 + dy,
                        spread * 0.85,
                        spread * 0.90 + dy,
                    )
                    painter.setBrush(QColor(0, 0, 0, alpha))
                    painter.drawRoundedRect(sr, 12.0 + spread * 0.45, 12.0 + spread * 0.45)
                painter.end()
        super().paintEvent(event)

    def showEvent(self, event):
        # 兜底确保非固定尺寸弹窗展示前不小于自身布局最小尺寸，防止部分控件被裁切
        if not self._is_maximized and self.minimumWidth() != self.maximumWidth():
            if self._layout is not None:
                self._layout.activate()
            lm = self.minimumSizeHint()
            req_min_w = max(self.minimumWidth(), lm.width())
            req_min_h = max(self.minimumHeight(), lm.height())
            screen = (
                QGuiApplication.screenAt(self.geometry().center())
                or QGuiApplication.primaryScreen()
            )
            if screen is not None:
                sg = screen.availableGeometry()
                req_min_w = min(req_min_w, sg.width())
                req_min_h = min(req_min_h, sg.height())
            if req_min_w > self.minimumWidth() or req_min_h > self.minimumHeight():
                self.setMinimumSize(req_min_w, req_min_h)
            if self.width() < req_min_w or self.height() < req_min_h:
                self.resize(max(self.width(), req_min_w), max(self.height(), req_min_h))
        super().showEvent(event)
        _remove_native_border(self)
        # 置顶窗之间后显者在上：确保弹窗盖住悬浮球等既有顶层窗
        self.raise_()
        self.activateWindow()
        # 避免淡入动画重叠；系统自发事件（如最小化还原）直接确保不透明
        prev_anim = self._fade_anim
        if prev_anim is not None:
            try:
                prev_anim.stop()
            except RuntimeError:
                pass
            self._fade_anim = None
        if event is not None and event.spontaneous():
            if self.windowOpacity() < 1.0:
                self.setWindowOpacity(1.0)
            return
        # 淡入过渡，缓解弹窗突然出现的突兀感
        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(150)
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._fade_anim.start()

    # ── 快捷静态方法 ──
    @staticmethod
    def show_message(
        title: str,
        content: str,
        parent=None,
        *,
        ok_text: str = "确定",
        tone: str = "info",
    ):
        """显示信息弹窗"""
        dlg = _PromptDialog(title, content, parent=parent, tone=tone, min_width=436, max_width=520)
        btn = PrimaryPushButton(FIF.ACCEPT, ok_text, dlg._outer)
        btn.setMinimumWidth(100)
        btn.setDefault(True)
        btn.setAutoDefault(True)
        btn.clicked.connect(dlg.accept)
        if dlg._tone == "danger":
            btn.setIcon(FIF.ACCEPT.icon(color=QColor("#ffffff")))
            dlg.mark_danger_button(btn)
        dlg.add_buttons(btn)
        dlg.finalize_size(parent)
        btn.setFocus()
        return dlg.exec()

    @staticmethod
    def show_confirm(
        title: str,
        content: str,
        parent=None,
        *,
        ok_text: str = "确定",
        cancel_text: str = "取消",
        tone: str = "info",
    ) -> bool:
        """显示确认弹窗，返回 True=确认 / False=取消"""
        dlg = _PromptDialog(title, content, parent=parent, tone=tone, min_width=452, max_width=520)
        cancel_btn = PushButton(FIF.CANCEL, cancel_text, dlg._outer)
        cancel_btn.setMinimumWidth(100)
        cancel_btn.setAutoDefault(False)
        cancel_btn.clicked.connect(dlg.reject)
        ok_btn = PrimaryPushButton(FIF.ACCEPT, ok_text, dlg._outer)
        ok_btn.setMinimumWidth(104)
        ok_btn.setDefault(True)
        ok_btn.setAutoDefault(True)
        ok_btn.clicked.connect(dlg.accept)
        if dlg._tone == "danger":
            ok_btn.setIcon(FIF.ACCEPT.icon(color=QColor("#ffffff")))
            dlg.mark_danger_button(ok_btn)
        dlg.add_buttons(cancel_btn, ok_btn)
        dlg.finalize_size(parent, button_widths=(100, max(104, ok_btn.sizeHint().width())))
        ok_btn.setFocus()
        dlg.raise_()
        dlg.activateWindow()
        return bool(dlg.exec())

    @staticmethod
    def show_link_choice(title: str, content: str, parent=None) -> str:
        """显示三态链接打开方式弹窗，返回 'webvpn' | 'direct' | 'cancel'（Esc/✕ 安全取消）"""
        dlg = _PromptDialog(title, content, parent=parent, tone="link", min_width=486, max_width=540)
        choice = ["cancel"]

        def _choose(val: str):
            choice[0] = val
            dlg.accept()

        cancel_btn = PushButton(FIF.CANCEL, "取消", dlg._outer)
        cancel_btn.setFixedWidth(88)
        cancel_btn.setAutoDefault(False)
        cancel_btn.clicked.connect(dlg.reject)

        direct_btn = PushButton(FIF.GLOBE, "直连打开", dlg._outer)
        direct_btn.setFixedWidth(112)
        direct_btn.setAutoDefault(False)
        direct_btn.clicked.connect(lambda: _choose("direct"))

        vpn_btn = PrimaryPushButton(FIF.VPN, "WebVPN 打开", dlg._outer)
        vpn_btn.setFixedWidth(132)
        vpn_btn.setDefault(True)
        vpn_btn.setAutoDefault(True)
        vpn_btn.clicked.connect(lambda: _choose("webvpn"))

        dlg.add_buttons(cancel_btn, direct_btn, vpn_btn)
        dlg.finalize_size(parent, button_widths=(88, 112, 132))
        vpn_btn.setFocus()
        if dlg.exec() == QDialog.Accepted:
            return choice[0]
        return "cancel"


class _PromptDialog(FramelessDialog):
    """统一语义提示/确认/选择弹窗：左侧语义徽章、自适应高度/长文本滚动、危险操作按钮与实时换肤。"""

    _ACCENT_KEY_BY_TONE = {
        "info": "accent",
        "link": "accent",
        "success": "success_fg",
        "warning": "warning_fg",
        "danger": "error_fg",
    }

    def __init__(
        self,
        title: str,
        content: str,
        parent=None,
        *,
        tone: str = "info",
        min_width: int = 440,
        max_width: int = 520,
    ):
        self._tone = tone if tone in self._ACCENT_KEY_BY_TONE else "info"
        self._content_text = str(content or "")
        self._min_width = int(min_width)
        self._max_width = int(max_width)
        self._danger_btns: list[PrimaryPushButton] = []
        self._scroll: Optional[QScrollArea] = None
        self._measured_body_h = 36
        super().__init__(parent)
        self.setWindowTitle(title)
        self._title_label.setText(title)

        row = QWidget(self._outer)
        row.setStyleSheet("background: transparent;")
        hl = QHBoxLayout(row)
        hl.setContentsMargins(0, 2, 0, 0)
        hl.setSpacing(14)

        self._badge = _ToneBadge(self._tone, row)
        hl.addWidget(self._badge, 0, Qt.AlignTop)

        self._content_label = QLabel(self._content_text, self._outer)
        self._content_label.setWordWrap(True)
        self._content_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        font = self._content_label.font()
        font.setPixelSize(13)
        self._content_label.setFont(font)

        fm = QFontMetrics(font)
        # 预估初始文本宽度：外框留白 32 + 内容边距 48 + 徽章及间距 50 = 130
        base_text_w = max(240, self._max_width - 130)
        br = fm.boundingRect(QRect(0, 0, base_text_w, 10000), Qt.TextWordWrap | Qt.AlignLeft, self._content_text)
        raw_h = max(36, br.height() + 14)
        self._measured_body_h = raw_h

        if raw_h > 280:
            scroll = QScrollArea(row)
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
            scroll.viewport().setStyleSheet("background: transparent;")
            wrap = QWidget(scroll)
            wrap.setStyleSheet("background: transparent;")
            wl = QVBoxLayout(wrap)
            wl.setContentsMargins(0, 0, 6, 0)
            wl.setSpacing(0)
            wl.addWidget(self._content_label)
            wl.addStretch(1)
            scroll.setWidget(wrap)
            scroll.setMinimumHeight(200)
            scroll.setMaximumHeight(300)
            self._scroll = scroll
            hl.addWidget(scroll, 1)
        else:
            self._content_label.setParent(row)
            hl.addWidget(self._content_label, 1)

        self.add_content(row, 1)
        self._apply_prompt_theme()

    def mark_danger_button(self, btn: PrimaryPushButton):
        if btn not in self._danger_btns:
            self._danger_btns.append(btn)
        setCustomStyleSheet(
            btn,
            _danger_button_stylesheet(False),
            _danger_button_stylesheet(True),
        )

    def finalize_size(self, parent=None, button_widths: tuple[int, ...] = (100,)):
        btn_row_w = sum(button_widths) + max(0, len(button_widths) - 1) * 12 + 80
        fm = QFontMetrics(self._content_label.font())
        # 长文本适当展宽至 max_width，短文本贴合 min_width
        line_probe = fm.boundingRect(
            QRect(0, 0, max(240, self._min_width - 130), 10000),
            Qt.TextWordWrap | Qt.AlignLeft,
            self._content_text,
        )
        target_w = self._min_width
        if line_probe.height() > 110 or "\n" in self._content_text:
            target_w = self._max_width
        dlg_w = max(self._min_width, btn_row_w, min(target_w, self._max_width))

        scroll_buf = 18 if self._scroll is not None else 0
        text_w = max(200, dlg_w - 130 - scroll_buf)
        br = fm.boundingRect(QRect(0, 0, text_w, 10000), Qt.TextWordWrap | Qt.AlignLeft, self._content_text)
        body_h = max(36, br.height() + 14)
        if self._scroll is not None:
            body_h = min(300, max(200, body_h))

        # 外框上下边距 26 + 标题栏 44 + fdContent 上下边距 32 + 间距 16 + 按钮行 42 = 160
        raw_dlg_h = 160 + body_h
        anchor = None
        if isinstance(parent, QWidget):
            top = parent.window()
            if top is not self and top.isVisible():
                anchor = top.geometry().center()
        if anchor is None:
            anchor = QCursor.pos()
        screen = QGuiApplication.screenAt(anchor) or QGuiApplication.primaryScreen()
        max_h = 520
        max_w = self._max_width
        if screen is not None:
            sg = screen.availableGeometry()
            max_h = min(520, max(240, sg.height() - 40))
            max_w = max(self._min_width, min(max_w, sg.width() - 40))
        dlg_w = min(dlg_w, max_w)
        dlg_h = max(204, min(raw_dlg_h, max_h))
        self.setFixedSize(int(dlg_w), int(dlg_h))
        _position_dialog(self, parent)

    def _apply_prompt_theme(self):
        p = get_palette()
        is_dark = bool(p.get("dark", False))
        accent_key = self._ACCENT_KEY_BY_TONE.get(self._tone, "accent")
        accent_c = str(p[accent_key])
        if getattr(self, "_title_accent", None) is not None:
            self._title_accent.setStyleSheet(f"background: {accent_c}; border-radius: 2px;")
        if getattr(self, "_content_label", None) is not None:
            self._content_label.setStyleSheet(
                f"color: {p['text']}; font-size: 13px; background: transparent;"
            )
        if getattr(self, "_badge", None) is not None:
            self._badge.update()
        if getattr(self, "_scroll", None) is not None:
            thumb = "rgba(255, 255, 255, 0.22)" if is_dark else "rgba(15, 23, 42, 0.18)"
            thumb_hover = "rgba(255, 255, 255, 0.36)" if is_dark else "rgba(15, 23, 42, 0.32)"
            self._scroll.setStyleSheet(f"""
                QScrollArea {{ background: transparent; border: none; }}
                QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px 0; }}
                QScrollBar::handle:vertical {{ background: {thumb}; border-radius: 3px; min-height: 24px; }}
                QScrollBar::handle:vertical:hover {{ background: {thumb_hover}; }}
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}
                QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
            """)
        for btn in self._danger_btns:
            try:
                setCustomStyleSheet(
                    btn,
                    _danger_button_stylesheet(False),
                    _danger_button_stylesheet(True),
                )
            except RuntimeError:
                pass

    def _on_theme_changed(self):
        self._apply_prompt_theme()


class UpdateDialog(FramelessDialog):
    """版本更新弹窗 — 基于 FramelessDialog"""

    def __init__(
        self,
        current_version: str,
        latest_tag: str,
        release_body: str,
        download_url: str,
        parent=None,
    ):
        super().__init__(parent)
        self._download_url = download_url

        self.setWindowTitle("发现新版本")
        # 尺寸 = 内容区 + 阴影留白（四周约 16px）
        self.setFixedSize(572, 508)
        self._title_label.setText("发现新版本")
        _position_dialog(self, parent)

        bg, text, sec, border = _theme_colors()
        dark = isDarkTheme()

        # 版本对比头
        headerRow = QWidget(self._outer)
        hr = QHBoxLayout(headerRow)
        hr.setContentsMargins(0, 0, 0, 0)
        hr.setSpacing(12)

        iconLabel = IconWidget(FIF.UPDATE, headerRow)
        iconLabel.setFixedSize(36, 36)
        hr.addWidget(iconLabel, 0, Qt.AlignVCenter)

        vInfo = QVBoxLayout()
        vInfo.setSpacing(4)
        self._release_body = release_body
        self._main_title = QLabel("有新版本可用", headerRow)
        mtFont = QFont()
        mtFont.setPointSize(18)
        mtFont.setBold(True)
        self._main_title.setFont(mtFont)
        vInfo.addWidget(self._main_title)

        self._ver_label = QLabel(f"{current_version}  →  {latest_tag}", headerRow)
        vf = QFont()
        vf.setPointSize(13)
        self._ver_label.setFont(vf)
        vInfo.addWidget(self._ver_label)
        hr.addLayout(vInfo, 1)
        self.add_content(headerRow, 0)

        # 更新说明
        self._body_area = QTextBrowser(self._outer)
        self._body_area.setOpenExternalLinks(True)
        self._body_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._body_area.setMinimumHeight(180)
        self._apply_update_theme()
        self.add_content(self._body_area, 1)

        # 按钮
        btnLater = PushButton(FIF.CANCEL, "稍后再说", self._outer)
        btnLater.setFixedWidth(110)
        btnLater.clicked.connect(self.reject)
        btnDownload = PrimaryPushButton(FIF.DOWNLOAD, "去下载", self._outer)
        btnDownload.setFixedWidth(110)
        btnDownload.clicked.connect(self._on_download)
        self.add_buttons(btnLater, btnDownload)

    def _apply_update_theme(self):
        p = get_palette()
        text = str(p["text"])
        sec = str(p["subtext"])
        border = str(p["surface_border"])
        surface_bg = str(p["surface_alt"])
        accent = str(p["accent"])
        thumb = "rgba(255, 255, 255, 0.22)" if isDarkTheme() else "rgba(15, 23, 42, 0.18)"
        thumb_hover = "rgba(255, 255, 255, 0.36)" if isDarkTheme() else "rgba(15, 23, 42, 0.32)"
        self._main_title.setStyleSheet(f"color: {text}; background: transparent;")
        self._ver_label.setStyleSheet(f"color: {sec}; background: transparent;")
        self._body_area.setStyleSheet(f"""
            QTextBrowser {{
                border: 1px solid {border};
                border-radius: 8px;
                background-color: {surface_bg};
                color: {text};
                padding: 12px 16px;
                font-size: 13px;
                selection-background-color: {accent};
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 8px;
                margin: 4px 2px 4px 0px;
            }}
            QScrollBar::handle:vertical {{
                background: {thumb};
                border-radius: 4px;
                min-height: 28px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: {thumb_hover};
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                background: transparent;
            }}
        """)
        self._body_area.setHtml(self._format_release_body(self._release_body, text))

    def _on_theme_changed(self):
        if getattr(self, "_body_area", None) is not None:
            self._apply_update_theme()

    def _format_release_body(self, body: str, text_color: str) -> str:
        p = get_palette()
        sec = str(p["subtext"])
        accent = str(p["accent"])
        code_bg = "rgba(255, 255, 255, 0.08)" if isDarkTheme() else "rgba(15, 23, 42, 0.06)"
        head_css = (
            "<head><style>"
            f"body {{ font-family: -apple-system, 'Microsoft YaHei UI', 'Microsoft YaHei', sans-serif; line-height: 1.6; color: {text_color}; margin: 0; }}"
            "h1 { font-size: 17px; margin: 8px 0 6px 0; }"
            "h2 { font-size: 15px; margin: 8px 0 6px 0; }"
            "h3, h4 { font-size: 14px; margin: 8px 0 4px 0; }"
            "p { margin: 4px 0; }"
            "ul, ol { margin: 4px 0 6px 0; padding-left: 20px; }"
            "li { margin: 3px 0; }"
            f"code {{ background-color: {code_bg}; padding: 1px 4px; border-radius: 3px; font-family: Consolas, 'Courier New', monospace; font-size: 12px; }}"
            f"pre {{ background-color: {code_bg}; padding: 8px 10px; border-radius: 6px; font-family: Consolas, 'Courier New', monospace; font-size: 12px; white-space: pre-wrap; }}"
            f"blockquote {{ margin: 6px 0; padding-left: 10px; border-left: 3px solid {accent}; color: {sec}; }}"
            f"a {{ color: {accent}; text-decoration: none; }}"
            "</style></head>"
        )

        normalized = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not normalized:
            return (
                f"<html>{head_css}<body>"
                f"<p style='color:{sec};'>暂无更新说明，可点击下方「去下载」前往发布页查看详情。</p>"
                "</body></html>"
            )

        import re

        def _inline(text: str) -> str:
            # 先保护行内代码，避免内部星号/链接被二次解析
            inline_codes = []

            def _save_inline_code(m):
                inline_codes.append(f"<code>{html_escape(m.group(1), quote=False)}</code>")
                return f"\x00ICODE{len(inline_codes) - 1}\x00"

            s = re.sub(r"`([^`]+)`", _save_inline_code, text)
            escaped = html_escape(s, quote=False)
            escaped = re.sub(
                r"\[([^\]]+)\]\((https?://[^\s)]+)\)",
                lambda m: (
                    f'<a href="{m.group(2).replace(chr(34), "&quot;").replace(chr(39), "&#x27;")}">'
                    f"{m.group(1)}</a>"
                ),
                escaped,
            )
            escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
            for idx, snippet in enumerate(inline_codes):
                escaped = escaped.replace(f"\x00ICODE{idx}\x00", snippet)
            return escaped

        # 保护代码块，防止内部被解析
        _codes = []

        def _save_cb(m):
            _codes.append(html_escape(m.group(2), quote=False))
            return f"\x00CODE{len(_codes) - 1}\x00"

        normalized = re.sub(r"```(\w*)\n(.*?)```", _save_cb, normalized, flags=re.DOTALL)

        lines = normalized.split("\n")
        out = []
        list_tag: Optional[str] = None

        def _close_list():
            nonlocal list_tag
            if list_tag is not None:
                out.append(f"</{list_tag}>")
                list_tag = None

        for line in lines:
            s = line.strip()

            # 还原代码块
            m = re.match(r"^\x00CODE(\d+)\x00$", s)
            if m:
                _close_list()
                out.append(f"<pre><code>{_codes[int(m.group(1))]}</code></pre>")
                continue

            if not s:
                _close_list()
                continue

            # 标题 (h1-h4)
            m = re.match(r"^(#{1,4})\s+(.+)$", s)
            if m:
                _close_list()
                lvl = len(m.group(1))
                out.append(f"<h{lvl}>{_inline(m.group(2).strip())}</h{lvl}>")
                continue

            # 引用块
            m = re.match(r"^>\s?(.*)$", s)
            if m:
                _close_list()
                out.append(f"<blockquote>{_inline(m.group(1).strip())}</blockquote>")
                continue

            # 无序列表项（兼容缩进子项）
            m = re.match(r"^\s*[-*+]\s+(.+)$", line)
            if m:
                if list_tag != "ul":
                    _close_list()
                    out.append("<ul>")
                    list_tag = "ul"
                out.append(f"<li>{_inline(m.group(1).strip())}</li>")
                continue

            # 有序列表项
            m = re.match(r"^\s*\d+[.)]\s+(.+)$", line)
            if m:
                if list_tag != "ol":
                    _close_list()
                    out.append("<ol>")
                    list_tag = "ol"
                out.append(f"<li>{_inline(m.group(1).strip())}</li>")
                continue

            # 普通段落
            _close_list()
            out.append(f"<p>{_inline(s)}</p>")

        _close_list()

        html_body = "\n".join(out)
        return (
            f"<html>{head_css}"
            f'<body style="color: {text_color};">'
            f"{html_body}"
            "</body></html>"
        )

    def _on_download(self):
        import webbrowser
        webbrowser.open(self._download_url)
        self.accept()


class AccentColorDialog(FramelessDialog):
    """独立无边框强调色选取弹窗（兼容设置页、引导页与悬浮球右键菜单，不依赖父窗体尺寸）。"""

    def __init__(
        self,
        initial_hex: str = "#0067c0",
        title: str = "选择自定义强调色",
        parent: Optional[QWidget] = None,
    ):
        super().__init__(parent=parent, resizable=False, stay_on_top=True)
        self.setWindowTitle(title)
        self._title_label.setText(title)
        self._syncing = False
        self._color = QColor(normalize_hex_color(initial_hex))

        from qfluentwidgets.components.dialog_box.color_dialog import (
            BrightnessSlider,
            ColorCard,
            HexColorLineEdit,
            HuePanel,
        )

        body = QWidget(self._outer)
        body.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(18, 12, 18, 10)
        lay.setSpacing(12)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(14)

        self.huePanel = HuePanel(self._color, body)
        self.huePanel.setFixedSize(230, 230)
        top_row.addWidget(self.huePanel)

        right_col = QVBoxLayout()
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(10)

        self.newColorCard = ColorCard(self._color, body, enableAlpha=False)
        self.newColorCard.setFixedSize(112, 64)
        right_col.addWidget(self.newColorCard)

        self._hex_title = QLabel("HEX 色值", body)
        right_col.addWidget(self._hex_title)

        self.hexEdit = HexColorLineEdit(self._color, body, enableAlpha=False)
        self.hexEdit.setFixedWidth(112)
        right_col.addWidget(self.hexEdit)

        self._adapt_title = QLabel("明暗自适应预览", body)
        right_col.addWidget(self._adapt_title)

        preview_row = QHBoxLayout()
        preview_row.setContentsMargins(0, 0, 0, 0)
        preview_row.setSpacing(6)
        self._lightChip = QLabel("浅色", body)
        self._lightChip.setAlignment(Qt.AlignCenter)
        self._lightChip.setFixedSize(53, 24)
        self._darkChip = QLabel("深色", body)
        self._darkChip.setAlignment(Qt.AlignCenter)
        self._darkChip.setFixedSize(53, 24)
        preview_row.addWidget(self._lightChip)
        preview_row.addWidget(self._darkChip)
        right_col.addLayout(preview_row)
        right_col.addStretch(1)

        top_row.addLayout(right_col)
        lay.addLayout(top_row)

        self._bright_label = QLabel("亮度调节", body)
        lay.addWidget(self._bright_label)

        self.brightSlider = BrightnessSlider(self._color, body)
        lay.addWidget(self.brightSlider)

        self.add_content(body, 1)
        btn_cancel = PushButton("取消", self)
        btn_cancel.clicked.connect(self.reject)
        btn_ok = PrimaryPushButton("确定", self)
        btn_ok.clicked.connect(self.accept)
        self.add_buttons(btn_cancel, btn_ok)

        self.huePanel.colorChanged.connect(self._on_panel_color_changed)
        self.brightSlider.colorChanged.connect(self._on_slider_color_changed)
        self.hexEdit.valueChanged.connect(self._on_hex_changed)
        self.hexEdit.textChanged.connect(self._on_hex_changed)

        self._apply_dialog_text_theme()
        self._refresh_preview_chips()
        self.fit_initial_size(406, 412, min_w=390, min_h=390, parent=parent)

    def selected_hex(self) -> str:
        return self._color.name(QColor.NameFormat.HexRgb).lower()

    def set_color(self, color: QColor | str):
        c = QColor(color) if isinstance(color, str) else QColor(color)
        if not c.isValid():
            return
        c.setAlpha(255)
        self._color = c
        self._syncing = True
        try:
            self.huePanel.setColor(c)
            self.brightSlider.setColor(c)
            self.hexEdit.setColor(c)
            self.newColorCard.setColor(c)
        finally:
            self._syncing = False
        self._refresh_preview_chips()

    def _on_panel_color_changed(self, color: QColor):
        if self._syncing or not color.isValid():
            return
        self._syncing = True
        try:
            c = QColor(color)
            c.setAlpha(255)
            self._color = c
            self.brightSlider.setColor(c)
            self.hexEdit.setColor(c)
            self.newColorCard.setColor(c)
        finally:
            self._syncing = False
        self._refresh_preview_chips()

    def _on_slider_color_changed(self, color: QColor):
        if self._syncing or not color.isValid():
            return
        self._syncing = True
        try:
            c = QColor(color)
            c.setAlpha(255)
            self._color = c
            self.huePanel.setColor(c)
            self.hexEdit.setColor(c)
            self.newColorCard.setColor(c)
        finally:
            self._syncing = False
        self._refresh_preview_chips()

    def _on_hex_changed(self, value: str):
        if self._syncing:
            return
        raw = str(value).strip().lstrip("#")
        if len(raw) != 6:
            return
        c = QColor(f"#{raw}")
        if not c.isValid():
            return
        self._syncing = True
        try:
            c.setAlpha(255)
            self._color = c
            self.huePanel.setColor(c)
            self.brightSlider.setColor(c)
            self.newColorCard.setColor(c)
        finally:
            self._syncing = False
        self._refresh_preview_chips()

    def _refresh_preview_chips(self):
        base = self.selected_hex()
        light_acc, _, _ = adapt_accent_for_mode(base, dark=False)
        dark_acc, _, _ = adapt_accent_for_mode(base, dark=True)
        self._lightChip.setStyleSheet(
            f"QLabel {{ background: #f8fafc; color: {light_acc}; "
            f"border: 1px solid {light_acc}; border-radius: 6px; font-size: 11px; font-weight: 600; }}"
        )
        self._darkChip.setStyleSheet(
            f"QLabel {{ background: #1e2430; color: {dark_acc}; "
            f"border: 1px solid {dark_acc}; border-radius: 6px; font-size: 11px; font-weight: 600; }}"
        )

    def _apply_dialog_text_theme(self):
        _, _, sec, _ = _theme_colors()
        sub_ss = f"color: {sec}; font-size: 12px; background: transparent;"
        self._hex_title.setStyleSheet(sub_ss)
        self._adapt_title.setStyleSheet(sub_ss)
        self._bright_label.setStyleSheet(sub_ss)

    def _on_theme_changed(self):
        self._apply_dialog_text_theme()


def pick_accent_color(
    initial_hex: str = "#0067c0",
    parent: Optional[QWidget] = None,
    title: str = "选择自定义强调色",
) -> Optional[str]:
    """弹出强调色选择对话框，确认时返回 #rrggbb，取消返回 None。"""
    dlg = AccentColorDialog(initial_hex=initial_hex, title=title, parent=parent)
    if dlg.exec() == QDialog.Accepted:
        return dlg.selected_hex()
    return None
