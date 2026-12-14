"""通用无边框弹窗基类 — 支持深浅主题、拖拽、按钮自定义"""

from html import escape as html_escape
from PySide6.QtCore import Qt, QPoint, QRect, QEvent, QEasingCurve, QPropertyAnimation
from PySide6.QtGui import QColor, QCursor, QFont, QGuiApplication, QMouseEvent
from PySide6.QtWidgets import (
    QApplication, QDialog, QVBoxLayout, QHBoxLayout, QLabel,
    QWidget, QTextBrowser, QGraphicsDropShadowEffect, QAbstractButton,
)
from qfluentwidgets import (
    PrimaryPushButton, PushButton, InfoBar, IconWidget,
    FluentIcon as FIF, isDarkTheme,
)
from typing import Optional


def _theme_colors():
    """根据当前主题返回 (bg, text, sec, border)"""
    dark = isDarkTheme()
    return (
        "#2a2a2a" if dark else "#ffffff",
        "#e0e0e0" if dark else "#1f1f1f",
        "#a0a0a0" if dark else "#666666",
        "#3b3b3b" if dark else "#d0d0d0",
    )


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


class FramelessDialog(QDialog):
    """通用无边框弹窗

    快速创建风格统一的确认/信息/输入弹窗。

    show_message(title, content)  → 信息弹窗
    show_confirm(title, content)  → 确认弹窗，返回 bool
    """

    _RESIZE_MARGIN = 6
    _OUTER_RESIZE_MARGIN = 6
    _NORMAL_MARGINS = (16, 10, 16, 16)

    def __init__(self, parent=None, resizable: bool = False, stay_on_top: bool = True):
        super().__init__(parent)
        self._resizable = bool(resizable)
        self._stay_on_top = bool(stay_on_top)
        self._is_dragging = False
        self._drag_pos = QPoint()
        self._resize_edges = ""
        self._resize_start_global = QPoint()
        self._resize_start_geo = QRect()
        self._is_maximized = False
        self._normal_geo: Optional[QRect] = None
        self._max_btn: Optional[QLabel] = None
        self._close_btn: Optional[QLabel] = None
        self._result_value = False
        self._title_bar: Optional[QWidget] = None
        self._fade_anim: Optional[QPropertyAnimation] = None

        # 默认置顶（小弹窗不被悬浮球遮挡）；大工作台窗口可设 stay_on_top=False 以保持普通 Z 序
        if self._stay_on_top:
            self.setWindowFlags(
                Qt.FramelessWindowHint | Qt.Dialog | Qt.WindowStaysOnTopHint)
        else:
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setObjectName("framelessDialog")

        # 主布局：四周留出阴影绘制空间
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(*self._NORMAL_MARGINS)
        self._layout.setSpacing(0)

        # ── outer 容器：真正 clip 圆角 ──
        self._outer = QWidget(self)
        self._outer.setObjectName("fdOuter")
        # 无边框窗口没有系统阴影，补一层柔和投影，避免弹窗"贴"在屏幕上的突兀感
        shadow = QGraphicsDropShadowEffect(self._outer)
        shadow.setBlurRadius(32)
        shadow.setOffset(0, 8)
        shadow.setColor(QColor(0, 0, 0, 100))
        self._outer.setGraphicsEffect(shadow)
        self._outerLayout = QVBoxLayout(self._outer)
        self._outerLayout.setContentsMargins(0, 0, 0, 0)
        self._outerLayout.setSpacing(0)
        self._layout.addWidget(self._outer)

        self._content_layout: Optional[QVBoxLayout] = None

        self._setup_theme()
        self._build_title_bar()

        if self._resizable:
            # WA_Hover 可确保鼠标在子控件上移动时也通知顶层弹窗，避免边缘缩放指针卡死
            self.setAttribute(Qt.WA_Hover, True)
            self.setMouseTracking(True)

    def _setup_theme(self, radius: int = 12):
        bg, text, sec, border = _theme_colors()
        self._outer.setStyleSheet(f"""
            #fdOuter {{
                background: {bg};
                border: 1px solid {border};
                border-radius: {radius}px;
            }}
        """)

    def _build_title_bar(self):
        bg, text, sec, border = _theme_colors()
        dark = isDarkTheme()

        bar = QWidget(self._outer)
        bar.setObjectName("fdTitleBar")
        bar.setFixedHeight(44)
        bar.setStyleSheet("background: transparent;")
        tb = QHBoxLayout(bar)
        tb.setContentsMargins(16, 2, 12, 0)
        tb.setSpacing(4)

        self._title_label = QLabel("提示", bar)
        self._title_label.setStyleSheet(
            f"color: {text}; font-size: 14px; font-weight: bold; background: transparent;"
        )
        tb.addWidget(self._title_label)
        tb.addStretch(1)

        btn_style = f"""
            QLabel {{
                color: {sec}; background: transparent;
                border-radius: 14px; font-size: 14px;
            }}
            QLabel:hover {{
                background: {"#3a3a3a" if dark else "#e0e0e0"};
                color: {text};
            }}
        """

        if self._resizable:
            max_btn = QLabel("□", bar)
            max_btn.setFixedSize(28, 28)
            max_btn.setAlignment(Qt.AlignCenter)
            max_btn.setCursor(Qt.PointingHandCursor)
            max_btn.setToolTip("最大化 / 还原")
            max_btn.setStyleSheet(btn_style)
            max_btn.mousePressEvent = self._on_max_btn_press
            max_btn.mouseDoubleClickEvent = lambda e: e.accept()
            tb.addWidget(max_btn)
            self._max_btn = max_btn

        close_btn = QLabel("✕", bar)
        close_btn.setFixedSize(28, 28)
        close_btn.setAlignment(Qt.AlignCenter)
        close_btn.setCursor(Qt.PointingHandCursor)
        close_btn.setToolTip("关闭")
        close_btn.setStyleSheet(btn_style)
        close_btn.mousePressEvent = self._on_close_btn_press
        close_btn.mouseDoubleClickEvent = lambda e: e.accept()
        tb.addWidget(close_btn)
        self._close_btn = close_btn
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
                self._max_btn.setText("□")
                self._max_btn.setToolTip("最大化")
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
                self._max_btn.setText("❐")
                self._max_btn.setToolTip("还原")
        self._resize_edges = ""
        if self._is_maximized:
            self.unsetCursor()
        else:
            self._update_resize_cursor(self.mapFromGlobal(QCursor.pos()))

    def _on_max_btn_press(self, event):
        if event is None or event.button() == Qt.LeftButton:
            if event is not None:
                event.accept()
            self.toggle_maximize()

    def _on_close_btn_press(self, event):
        if event is None or event.button() == Qt.LeftButton:
            if event is not None:
                event.accept()
            self.reject()

    def add_content(self, widget: QWidget, stretch: int = 1):
        """向内容区添加控件"""
        if self._content_layout is None:
            content = QWidget(self._outer)
            content.setObjectName("fdContent")
            content.setStyleSheet("background: transparent;")
            self._content_layout = QVBoxLayout(content)
            self._content_layout.setContentsMargins(24, 12, 24, 20)
            self._content_layout.setSpacing(16)
            self._outerLayout.addWidget(content, stretch)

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
        if child is not None and child in (self._max_btn, self._close_btn):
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
            pos_in_outer = self._outer.mapFrom(self, event.position().toPoint())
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
        # 淡入过渡，缓解弹窗突然出现的突兀感
        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(150)
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._fade_anim.start()

    # ── 快捷静态方法 ──
    @staticmethod
    def show_message(title: str, content: str, parent=None):
        """显示信息弹窗"""
        dlg = FramelessDialog(parent)
        dlg.setWindowTitle(title)
        # 尺寸 = 内容区 + 阴影留白（四周约 16px）
        dlg.setFixedSize(432, 248)
        dlg._title_label.setText(title)
        _position_dialog(dlg, parent)

        label = QLabel(content, dlg._outer)
        label.setWordWrap(True)
        bg, text, sec, border = _theme_colors()
        label.setStyleSheet(f"color: {text}; font-size: 13px; background: transparent;")
        dlg.add_content(label)

        btn = PrimaryPushButton(FIF.ACCEPT, "确定", dlg._outer)
        btn.setFixedWidth(100)
        btn.setDefault(True)
        btn.setAutoDefault(True)
        btn.clicked.connect(dlg.accept)
        dlg.add_buttons(btn)
        btn.setFocus()
        return dlg.exec()

    @staticmethod
    def show_confirm(title: str, content: str, parent=None) -> bool:
        """显示确认弹窗，返回 True=确认 / False=取消"""
        dlg = FramelessDialog(parent)
        dlg.setWindowTitle(title)
        # 尺寸 = 内容区 + 阴影留白（四周约 16px）
        dlg.setFixedSize(452, 228)
        dlg._title_label.setText(title)
        _position_dialog(dlg, parent)

        label = QLabel(content, dlg._outer)
        label.setWordWrap(True)
        bg, text, sec, border = _theme_colors()
        label.setStyleSheet(f"color: {text}; font-size: 13px; background: transparent;")
        dlg.add_content(label)

        cancel_btn = PushButton(FIF.CANCEL, "取消", dlg._outer)
        cancel_btn.setFixedWidth(100)
        cancel_btn.setAutoDefault(False)
        cancel_btn.clicked.connect(dlg.reject)
        ok_btn = PrimaryPushButton(FIF.ACCEPT, "确定", dlg._outer)
        ok_btn.setFixedWidth(100)
        ok_btn.setDefault(True)
        ok_btn.setAutoDefault(True)
        ok_btn.clicked.connect(dlg.accept)
        dlg.add_buttons(cancel_btn, ok_btn)
        ok_btn.setFocus()
        return bool(dlg.exec())

    @staticmethod
    def show_link_choice(title: str, content: str, parent=None) -> str:
        """显示三态链接打开方式弹窗，返回 'webvpn' | 'direct' | 'cancel'（Esc/✕ 安全取消）"""
        dlg = FramelessDialog(parent)
        dlg.setWindowTitle(title)
        dlg.setFixedSize(486, 236)
        dlg._title_label.setText(title)
        _position_dialog(dlg, parent)

        label = QLabel(content, dlg._outer)
        label.setWordWrap(True)
        bg, text, sec, border = _theme_colors()
        label.setStyleSheet(f"color: {text}; font-size: 13px; background: transparent;")
        dlg.add_content(label)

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
        vpn_btn.setFocus()
        if dlg.exec() == QDialog.Accepted:
            return choice[0]
        return "cancel"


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
        mainTitle = QLabel("有新版本可用", headerRow)
        mtFont = QFont()
        mtFont.setPointSize(18)
        mtFont.setBold(True)
        mainTitle.setFont(mtFont)
        mainTitle.setStyleSheet(f"color: {text}; background: transparent;")
        vInfo.addWidget(mainTitle)

        verLabel = QLabel(f"{current_version}  →  {latest_tag}", headerRow)
        vf = QFont()
        vf.setPointSize(13)
        verLabel.setFont(vf)
        verLabel.setStyleSheet(f"color: {sec}; background: transparent;")
        vInfo.addWidget(verLabel)
        hr.addLayout(vInfo, 1)
        self.add_content(headerRow, 0)

        # 更新说明
        bodyArea = QTextBrowser(self._outer)
        bodyArea.setOpenExternalLinks(True)
        bodyArea.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        bodyArea.setMinimumHeight(180)
        bodyArea.setStyleSheet(f"""
            QTextBrowser {{
                border: 1px solid {border};
                border-radius: 8px;
                background: transparent;
                color: {text};
                padding: 12px 16px;
                font-size: 13px;
            }}
        """)
        bodyArea.setHtml(self._format_release_body(release_body, text))
        self.add_content(bodyArea, 1)

        # 按钮
        btnLater = PushButton(FIF.CANCEL, "稍后再说", self._outer)
        btnLater.setFixedWidth(110)
        btnLater.clicked.connect(self.reject)
        btnDownload = PrimaryPushButton(FIF.DOWNLOAD, "去下载", self._outer)
        btnDownload.setFixedWidth(110)
        btnDownload.clicked.connect(self._on_download)
        self.add_buttons(btnLater, btnDownload)

    def _format_release_body(self, body: str, text_color: str) -> str:
        if not body or not body.strip():
            return "<p style='color:#888;'>暂无更新说明</p>"

        import re
        body = body.lstrip('\n\r ')

        def _inline(text: str) -> str:
            escaped = html_escape(text, quote=False)
            escaped = re.sub(r'`([^`]+)`', r'<code>\1</code>', escaped)
            escaped = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', escaped)
            return escaped

        # 保护代码块，防止内部被解析
        _codes = []
        def _save_cb(m):
            _codes.append(html_escape(m.group(2), quote=False))
            return f"\x00CODE{len(_codes)-1}\x00"
        body = re.sub(r'```(\w*)\n(.*?)```', _save_cb, body, flags=re.DOTALL)

        lines = body.split('\n')
        out = []
        in_ul = False

        for line in lines:
            s = line.strip()

            # 还原代码块
            m = re.match(r'\x00CODE(\d+)\x00', s)
            if m:
                if in_ul: out.append('</ul>'); in_ul = False
                out.append(f'<pre><code>{_codes[int(m.group(1))]}</code></pre>')
                continue

            if not s:
                if in_ul: out.append('</ul>'); in_ul = False
                continue

            # 标题
            m = re.match(r'^(#{1,3})\s+(.+)$', line)
            if m:
                if in_ul: out.append('</ul>'); in_ul = False
                out.append(f'<h{len(m.group(1))}>{_inline(m.group(2))}</h{len(m.group(1))}>')
                continue

            # 列表项
            m = re.match(r'^[-*]\s+(.+)$', line)
            if m:
                if not in_ul: out.append('<ul>'); in_ul = True
                out.append(f'<li>{_inline(m.group(1))}</li>')
                continue

            # 普通段落
            if in_ul: out.append('</ul>'); in_ul = False
            out.append(f'<p>{_inline(line)}</p>')

        if in_ul: out.append('</ul>')

        html_body = '\n'.join(out)
        return (
            f'<html><body style="font-family: -apple-system, Microsoft YaHei, sans-serif; '
            f'line-height: 1.6; color: {text_color};">'
            f'{html_body}'
            '</body></html>'
        )

    def _on_download(self):
        import webbrowser
        webbrowser.open(self._download_url)
        self.accept()
