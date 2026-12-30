"""Plugin SDK - 为插件提供通用工具类，消除各插件间的重复代码"""

from ui.components.frameless_dialog import FramelessDialog, show_toast
from pathlib import Path
from typing import Optional, Callable
from urllib.parse import unquote, urljoin
import base64
import html as _html
import queue
import re
import threading
import weakref
import webbrowser

from PySide6.QtCore import QObject, QEvent, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QBrush, QImage, QTextDocument, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QWidget, QStyle, QStyledItemDelegate,
    QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QGraphicsDropShadowEffect, QTextBrowser, QFileDialog,
    QHeaderView,
)
import shiboken6


class PluginMenu:
    """插件菜单构建器"""

    def __init__(self):
        self.menu = []

    def add_func(self, func_name: str, func):
        """添加单个菜单项"""
        self.menu.append({'function': func_name, 'object': func})

    def add_funcs(self, funcs: list[dict]):
        """批量添加菜单项"""
        self.menu.extend(funcs)

    def del_func(self, func_name: str) -> bool:
        """删除指定名称的菜单项"""
        count = len(self.menu)
        self.menu = [x for x in self.menu if x['function'] != func_name]
        return len(self.menu) != count

    def get_all(self) -> list[dict]:
        return self.menu


class PluginSDK:
    """插件 SDK 基类，提供日志、弹窗等通用功能"""

    def __init__(self, api, plugin_name=""):
        self.api = api
        self._plugin_name = plugin_name

    def logger_info(self, msg: str):
        self.api.logger.info(f'[{self._plugin_name}] {msg}')

    def logger_error(self, msg: str):
        self.api.logger.error(f'[{self._plugin_name}] {msg}')

    # ── 弹窗接口 ──

    def show_message(self, title: str, content: str, parent=None):
        """显示信息弹窗"""
        try:
            from ui.components.frameless_dialog import FramelessDialog
            FramelessDialog.show_message(title, content, parent=parent)
        except Exception as e:
            self.logger_error(f"show_message 失败: {e}")

    def show_confirm(self, title: str, content: str, parent=None) -> bool:
        """显示确认弹窗，返回 True=确认 / False=取消"""
        try:
            from ui.components.frameless_dialog import FramelessDialog
            return FramelessDialog.show_confirm(title, content, parent=parent)
        except Exception as e:
            self.logger_error(f"show_confirm 失败: {e}")
            return False

    def show_input_list(self, title: str, prompt: str, items: list[str]) -> Optional[str]:
        """显示列表选择弹窗，返回选中项或 None"""
        try:
            from PySide6.QtWidgets import QDialog
            from qfluentwidgets import (
                PrimaryPushButton, PushButton,
                ListWidget, FluentIcon as FIF,
            )
            from ui.components.frameless_dialog import _position_dialog
            from ui.theme import get_palette

            class _InputListDialog(FramelessDialog):
                def __init__(self):
                    super().__init__()
                    self._prompt_lbl = None
                    self._list_widget = None

                def _on_theme_changed(self):
                    pal = get_palette()
                    txt = str(pal["text"])
                    if self._prompt_lbl is not None:
                        self._prompt_lbl.setStyleSheet(
                            f"color: {txt}; font-size: 13px; background: transparent;"
                        )
                    if self._list_widget is not None:
                        self._list_widget.setStyleSheet(
                            f"background: {pal['list_bg']}; color: {txt};"
                            f" border: 1px solid {pal['list_border']}; border-radius: 6px;"
                        )

            dlg = _InputListDialog()
            dlg.setWindowTitle(title)
            dlg._title_label.setText(title)
            dlg.setFixedSize(412, 432)
            _position_dialog(dlg, None)

            p = get_palette()
            text = str(p["text"])

            lbl = QLabel(prompt, dlg._outer)
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {text}; font-size: 13px; background: transparent;")
            dlg._prompt_lbl = lbl
            dlg.add_content(lbl, 0)

            list_widget = ListWidget(dlg._outer)
            list_widget.addItems(items)
            list_widget.setStyleSheet(
                f"background: {p['list_bg']}; color: {text}; border: 1px solid {p['list_border']}; border-radius: 6px;"
            )
            dlg._list_widget = list_widget
            dlg.add_content(list_widget, 1)

            cancel_btn = PushButton(FIF.CANCEL, "取消", dlg._outer)
            cancel_btn.setFixedWidth(100)
            cancel_btn.clicked.connect(dlg.reject)
            ok_btn = PrimaryPushButton(FIF.ACCEPT, "确定", dlg._outer)
            ok_btn.setFixedWidth(100)
            ok_btn.clicked.connect(dlg.accept)
            dlg.add_buttons(cancel_btn, ok_btn)

            if dlg.exec() == QDialog.Accepted and list_widget.currentItem():
                return list_widget.currentItem().text()
            return None
        except Exception as e:
            self.logger_error(f"show_input_list 失败: {e}")
            return None


# =========================================================================
# 列表整行悬停高亮（全插件共享）
# =========================================================================

def _hover_bg_color() -> QColor:
    """按当前主题与配色方案返回悬停行背景色"""
    try:
        from ui.theme import get_palette

        return QColor(str(get_palette()["hover_bg"]))
    except Exception:
        return QColor('#e3f0ff')


class _StripCellHoverDelegate(QStyledItemDelegate):
    """去掉原生样式对鼠标下单个单元格的 hover 绘制

    windows11 等原生样式会给 State_MouseOver 的单元格单独铺一层
    hover 颜色，叠在整行高亮上就出现了"单元格效果"。
    这里绘制前清掉该状态，悬停只表现为整行背景；选中态不受影响。
    """

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        option.state &= ~QStyle.State_MouseOver


def _has_fluent_row_delegate(view) -> bool:
    """判断视图是否自带 qfluentwidgets 整行委托（TableItemDelegate / ListItemDelegate）。

    qfluentwidgets 的 TableWidget / TableView / ListWidget / ListView 在
    entered / pressed / leaveEvent / updateSelectedRows 中直接调用
    self.delegate.setHoverRow / setPressedRow / setSelectedRows，
    不能用普通 QStyledItemDelegate 覆盖其委托，且本身已支持 Fluent 整行悬停高亮。
    """
    delegate = getattr(view, 'delegate', None)
    if delegate is None and hasattr(view, 'itemDelegate'):
        delegate = view.itemDelegate()
    return delegate is not None and hasattr(delegate, 'setHoverRow')


class RowHoverTracker(QObject):
    """跟踪鼠标所在行，整行铺悬停背景色

    QSS 的 ::item:hover 只高亮鼠标下单个单元格；这里在悬停行变化时
    给行内所有单元格设置 BackgroundRole，整行一起高亮。
    同时挂 _StripCellHoverDelegate 压掉原生单格 hover 绘制。
    不与样式表/选中色冲突。

    对于自带整行悬停委托的 qfluentwidgets 视图（TableWidget / ListWidget 等），
    保留其原生 Fluent 委托，避免覆盖 delegate 导致 setHoverRow AttributeError。
    """

    def __init__(self, view, hover_color: Optional[QColor] = None):
        super().__init__(view)
        self._view = view
        self._fluent_managed = _has_fluent_row_delegate(view)
        self._custom_color = hover_color is not None
        self.hover_color = hover_color or _hover_bg_color()
        self.hover_row = -1
        if self._fluent_managed:
            self._delegate = getattr(view, 'delegate', None) or view.itemDelegate()
            if self._custom_color:
                view.setMouseTracking(True)
                view.viewport().setMouseTracking(True)
                view.viewport().installEventFilter(self)
            return
        # 压掉原生样式对鼠标下单格的 hover 绘制（悬停只保留整行效果）
        self._delegate = _StripCellHoverDelegate(view)
        view.setItemDelegate(self._delegate)
        view.setMouseTracking(True)
        view.viewport().setMouseTracking(True)
        view.viewport().installEventFilter(self)

    # ── 鼠标跟踪 ──

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseMove:
            idx = self._view.indexAt(event.position().toPoint())
            self.set_hover_row(idx.row() if idx.isValid() else -1)
        elif event.type() == QEvent.Leave:
            self.set_hover_row(-1)
        return False

    def set_hover_row(self, row: int):
        if row == self.hover_row:
            return
        if self._fluent_managed and not self._custom_color:
            self.hover_row = row
            if hasattr(self._view, '_setHoverRow'):
                self._view._setHoverRow(row)
            return
        self._paint_row(self.hover_row, False)
        self.hover_row = row
        self._paint_row(row, True)

    # ── 背景铺设 ──

    def _paint_row(self, row: int, hover: bool):
        if row is None or row < 0:
            return
        color = self.hover_color if self._custom_color else _hover_bg_color()
        brush = QBrush(color) if hover else QBrush()
        for item in self._row_items(row):
            item.setBackground(brush)

    def _row_items(self, row: int) -> list:
        v = self._view
        try:
            if hasattr(v, 'columnCount'):  # QTableWidget
                return [v.item(row, c) for c in range(v.columnCount())
                        if v.item(row, c) is not None]
            item = v.item(row)  # QListWidget
            return [item] if item is not None else []
        except Exception:
            return []


def _distribute_widths(targets: list[int], avail: int, min_w: int, anchor_col: int) -> list[int]:
    """按权重将可用总宽精确分配至各列，保证总和等于 avail 且每列不低于 min_w。"""
    n = len(targets)
    if n == 0:
        return []
    if avail <= n * min_w:
        return [min_w] * n
    free = avail - n * min_w
    weights = [max(0, int(w) - min_w) for w in targets]
    w_sum = sum(weights)
    if w_sum <= 0:
        q, r = divmod(free, n)
        res = [min_w + q] * n
        order = (
            [anchor_col] + [c for c in range(n) if c != anchor_col]
            if 0 <= anchor_col < n
            else list(range(n))
        )
        for idx in order[:r]:
            res[idx] += 1
        return res
    res = [min_w + (free * wt) // w_sum for wt in weights]
    rem = avail - sum(res)
    if rem > 0:
        order = sorted(
            range(n),
            key=lambda c: (-((free * weights[c]) % w_sum), 0 if c == anchor_col else 1, c),
        )
        for idx in order[:rem]:
            res[idx] += 1
    return res


class _InteractiveTableColumnController(QObject):
    """固定总宽相邻列拖动控制器：总宽度锁定视口，拖动分隔线仅等量调整左右相邻两列。"""

    MIN_COL_WIDTH = 36

    def __init__(
        self,
        table,
        primary_col: int,
        col_widths: dict[int, int],
        primary_min_width: int = 160,
    ):
        super().__init__(table)
        self._table = table
        self._primary_col = int(primary_col)
        self._col_widths = {int(k): max(self.MIN_COL_WIDTH, int(v)) for k, v in col_widths.items()}
        self._primary_min_width = max(self.MIN_COL_WIDTH, int(primary_min_width))
        self._user_resized = False
        self._saved_widths: Optional[list[int]] = None
        self._syncing = False

    def _default_targets(self, col_cnt: int) -> list[int]:
        return [
            self._primary_min_width if c == self._primary_col else self._col_widths.get(c, 80)
            for c in range(col_cnt)
        ]

    def _apply_widths(self, widths: list[int]):
        self._syncing = True
        try:
            for col, width in enumerate(widths):
                if self._table.columnWidth(col) != width:
                    self._table.setColumnWidth(col, width)
        finally:
            self._syncing = False

    def apply_initial(self):
        hh = self._table.horizontalHeader()
        self._table.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        hh.setStretchLastSection(False)
        hh.setCascadingSectionResizes(False)
        hh.setMinimumSectionSize(self.MIN_COL_WIDTH)
        col_cnt = self._table.columnCount()
        for col in range(col_cnt):
            mode = QHeaderView.Interactive if col < col_cnt - 1 else QHeaderView.Fixed
            hh.setSectionResizeMode(col, mode)
        self._apply_widths(self._default_targets(col_cnt))
        hh.sectionResized.connect(self._on_section_resized)
        self._table.viewport().installEventFilter(self)
        self.fit_to_viewport()

    def detach(self):
        """安全解绑表头信号与视口事件过滤器，避免切换表头布局时多控制器叠加。"""
        table = self._table
        self._table = None
        if table is None:
            return
        try:
            if not shiboken6.isValid(table):
                return
            hh = table.horizontalHeader()
            if hh is not None and shiboken6.isValid(hh):
                try:
                    hh.sectionResized.disconnect(self._on_section_resized)
                except (RuntimeError, TypeError):
                    pass
            vp = table.viewport()
            if vp is not None and shiboken6.isValid(vp):
                try:
                    vp.removeEventFilter(self)
                except (RuntimeError, TypeError):
                    pass
        except (RuntimeError, TypeError):
            pass

    def fit_to_viewport(self):
        if self._table is None or not shiboken6.isValid(self._table):
            return
        vp = self._table.viewport()
        if vp is None or not shiboken6.isValid(vp):
            return
        avail = vp.width()
        col_cnt = self._table.columnCount()
        if avail <= 0 or col_cnt <= 0:
            return
        if self._user_resized and self._saved_widths and len(self._saved_widths) == col_cnt:
            target_widths = _distribute_widths(
                self._saved_widths, avail, self.MIN_COL_WIDTH, self._primary_col
            )
            self._apply_widths(target_widths)
            return
        defaults = self._default_targets(col_cnt)
        other_sum = sum(defaults[c] for c in range(col_cnt) if c != self._primary_col)
        if 0 <= self._primary_col < col_cnt and avail >= other_sum + self._primary_min_width:
            target_widths = list(defaults)
            target_widths[self._primary_col] = avail - other_sum
        else:
            target_widths = _distribute_widths(
                defaults, avail, self.MIN_COL_WIDTH, self._primary_col
            )
        self._apply_widths(target_widths)

    def _on_section_resized(self, logical_index: int, old_size: int, new_size: int):
        if self._syncing or new_size == old_size:
            return
        if self._table is None or not shiboken6.isValid(self._table):
            return
        hh = self._table.horizontalHeader()
        col_cnt = self._table.columnCount()
        if logical_index < 0 or logical_index >= col_cnt - 1:
            self._syncing = True
            try:
                hh.resizeSection(logical_index, old_size)
            finally:
                self._syncing = False
            return
        next_idx = logical_index + 1
        next_w = hh.sectionSize(next_idx)
        pair_total = old_size + next_w
        min_w = self.MIN_COL_WIDTH
        if pair_total <= 2 * min_w:
            clamped_i = old_size
            clamped_next = next_w
        else:
            clamped_i = max(min_w, min(pair_total - min_w, new_size))
            clamped_next = pair_total - clamped_i
        self._syncing = True
        try:
            if clamped_i != new_size:
                hh.resizeSection(logical_index, clamped_i)
            if clamped_next != next_w:
                hh.resizeSection(next_idx, clamped_next)
        finally:
            self._syncing = False
        self._user_resized = True
        self._saved_widths = [self._table.columnWidth(c) for c in range(col_cnt)]

    def eventFilter(self, obj, event):
        try:
            table = self._table
            if table is None or not shiboken6.isValid(table) or not shiboken6.isValid(self):
                return False
            vp = table.viewport()
            if vp is not None and shiboken6.isValid(vp) and obj is vp and event.type() in (QEvent.Resize, QEvent.Show):
                self.fit_to_viewport()
            return super().eventFilter(obj, event)
        except RuntimeError:
            return False


def configure_table_columns(
    table,
    stretch_col: int,
    col_widths: dict[int, int],
    *,
    primary_min_width: int = 160,
):
    """配置总宽锁定视口且相邻列成对拖动调整的列宽模式，兼顾常规体验与避免 ResizeToContents 卡死。"""
    prev = getattr(table, "_col_controller", None)
    if prev is not None:
        try:
            if shiboken6.isValid(prev):
                prev.detach()
                prev.setParent(None)
                prev.deleteLater()
        except (RuntimeError, TypeError):
            pass
    ctrl = _InteractiveTableColumnController(
        table, stretch_col, col_widths, primary_min_width=primary_min_width
    )
    table._col_controller = ctrl
    ctrl.apply_initial()


_configure_table_columns = configure_table_columns


def install_row_hover(view, hover_color: Optional[QColor] = None) -> RowHoverTracker:
    """给表格/列表装上整行悬停高亮（QTableWidget / QListWidget 通用）

    直接操作单元格背景（BackgroundRole），与 QSS 样式表共存稳定；
    同时压掉原生样式对鼠标下单格的 hover 绘制，悬停只有整行效果。
    """
    return RowHoverTracker(view, hover_color)


def calc_table_pagesize(
    table,
    min_rows: int = 5,
    max_rows: int = 100,
    fallback: int = 20,
) -> int:
    """根据表格当前可视高度与行高计算恰好铺满一页的条数（无多余空白且不溢出滚动条）"""
    try:
        row_h = max(int(table.verticalHeader().defaultSectionSize()), 1)
        vp = table.viewport()
        vp_h = int(vp.height()) if vp is not None else 0
        if vp_h <= 0:
            header = table.horizontalHeader()
            header_h = (
                int(header.height() or header.sizeHint().height())
                if header is not None else 0
            )
            frame = int(table.frameWidth()) * 2
            vp_h = int(table.height()) - header_h - frame
        if vp_h < row_h:
            return max(min_rows, min(max_rows, int(fallback)))
        return max(min_rows, min(max_rows, vp_h // row_h))
    except Exception:
        return max(min_rows, min(max_rows, int(fallback)))


class RowHoverStyler(QObject):
    """普通 QWidget 行的整行悬停（附件行这类非 item 视图用）

    挂在行容器上监听 Enter/Leave（含子控件冒泡），悬停时铺行背景色。
    """

    def __init__(self, row: QWidget, hover_color: Optional[QColor] = None,
                 radius: int = 6):
        super().__init__(row)
        self._row = row
        self._custom_color = hover_color is not None
        self._color = hover_color or _hover_bg_color()
        self._radius = radius
        self._depth = 0
        row.installEventFilter(self)
        for child in row.findChildren(QWidget):
            child.installEventFilter(self)

    def eventFilter(self, obj, event):
        t = event.type()
        if t == QEvent.Enter:
            self._depth += 1
            self._apply(True)
        elif t == QEvent.Leave:
            self._depth = max(0, self._depth - 1)
            if self._depth == 0:
                self._apply(False)
        return False

    def _apply(self, hover: bool):
        rgba = (self._color if self._custom_color else _hover_bg_color()).name()
        if hover:
            self._row.setStyleSheet(
                f'background: {rgba}; border-radius: {self._radius}px;')
        else:
            self._row.setStyleSheet('background: transparent;')


def install_widget_row_hover(row: QWidget, hover_color: Optional[QColor] = None,
                             radius: int = 6) -> RowHoverStyler:
    """给普通 QWidget 行装整行悬停效果（悬停子控件同样触发）"""
    return RowHoverStyler(row, hover_color, radius)


# =========================================================================
# 通知中枢（自绘置顶弹窗，全插件共享单例）
# =========================================================================

class _NotifyPopup(QWidget):
    """自绘置顶通知弹窗 — 不依赖 Windows 系统通知设置，确保可见

    · 无边框 + 置顶 + 不抢焦点，出现在屏幕右下角
    · 自动关闭（默认 10 s）；点击主体执行 on_click；✕ 关闭
    · 多条通知从下往上堆叠
    · 弹出时播放系统提示音
    """

    _stack: list = []          # 当前存活的弹窗（保持引用防 GC）
    _W = 340
    _MARGIN = 16
    _GAP = 10

    def __init__(self, title: str, body: str,
                 on_click: Optional[Callable] = None,
                 msecs: int = 10000):
        super().__init__(None)
        self._on_click = on_click if callable(on_click) else None

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
            | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedWidth(self._W)

        # ── 主题色（与主程序主题配色方案完全一致） ──
        from ui.theme import connect_theme_watcher

        # ── 圆角背景卡片 ──
        card = QWidget(self)
        card.setObjectName('npCard')
        self._card = card
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(6)

        # 标题行：强调色竖条 + 图标 + 标题 + 关闭
        trow = QWidget(card)
        trow.setStyleSheet('background: transparent;')
        tl = QHBoxLayout(trow)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(8)

        accent_bar = QLabel('', trow)
        accent_bar.setFixedSize(3, 14)
        self._accent_bar = accent_bar
        tl.addWidget(accent_bar, 0, Qt.AlignVCenter)

        self._fallback_icon = None
        try:
            from qfluentwidgets import FluentIcon as _FIF, IconWidget as _IconWidget
            icon = _IconWidget(_FIF.RINGER, trow)
            icon.setFixedSize(16, 16)
        except Exception:
            icon = QLabel('', trow)
            icon.setFixedSize(8, 8)
            self._fallback_icon = icon
        tl.addWidget(icon, 0, Qt.AlignVCenter)

        title_lbl = QLabel(str(title)[:80], trow)
        self._title_lbl = title_lbl
        tl.addWidget(title_lbl, 1)

        from ui.components.window_controls import WindowControlButton

        self._btn_close = WindowControlButton(
            "close",
            parent=trow,
            radius=6.0,
            icon_size=8.5,
            cursor=Qt.PointingHandCursor,
        )
        self._btn_close.setFixedSize(24, 24)
        self._btn_close.clicked.connect(self._dismiss)
        tl.addWidget(self._btn_close, 0, Qt.AlignVCenter)
        lay.addWidget(trow)

        # 正文
        body_lbl = QLabel(str(body)[:300], card)
        body_lbl.setWordWrap(True)
        self._body_lbl = body_lbl
        lay.addWidget(body_lbl)

        # 点击提示
        self._hint_lbl = None
        if self._on_click:
            hint = QLabel('\u70b9\u51fb\u67e5\u770b', card)
            self._hint_lbl = hint
            lay.addWidget(hint)

        self._apply_theme()
        connect_theme_watcher(self, "_apply_theme")

        outer = QVBoxLayout(self)
        # 四周留白给柔和投影（与主程序弹窗一致）
        outer.setContentsMargins(12, 10, 12, 16)
        outer.addWidget(card)
        shadow = QGraphicsDropShadowEffect(card)
        shadow.setBlurRadius(28)
        shadow.setOffset(0, 6)
        shadow.setColor(QColor(0, 0, 0, 90))
        card.setGraphicsEffect(shadow)

        # 子控件鼠标事件透传到弹窗（关闭按钮除外）
        for w in self.findChildren(QWidget):
            if w is not self._btn_close:
                w.installEventFilter(self)

        # 自动关闭
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._dismiss)
        self._timer.start(max(int(msecs), 2000))

        # 堆叠定位
        self.adjustSize()
        _NotifyPopup._stack.append(self)
        _NotifyPopup._reposition_all()

        self._beep()
        self.show()

    def _apply_theme(self):
        from ui.theme import _blend_hex, get_palette

        p = get_palette()
        bg = str(p["dialog_bg"])
        text = str(p["text"])
        subtext = str(p["subtext"])
        body_fg = _blend_hex(text, subtext, 0.22)
        border = str(p["dialog_border"])
        accent = str(p["accent"])

        self._card.setStyleSheet(
            f'#npCard {{ background: {bg}; border: 1px solid {border};'
            f' border-radius: 10px; }}'
        )
        if self._accent_bar is not None:
            self._accent_bar.setStyleSheet(
                f'background: {accent}; border-radius: 2px;'
            )
        if self._fallback_icon is not None:
            self._fallback_icon.setStyleSheet(
                f'background: {accent}; border-radius: 4px;'
            )
        self._title_lbl.setStyleSheet(
            f'color: {text}; font-size: 13px; font-weight: 600;'
            f' background: transparent;'
        )
        self._body_lbl.setStyleSheet(
            f'color: {body_fg}; font-size: 12px; background: transparent;'
        )
        if self._hint_lbl is not None:
            self._hint_lbl.setStyleSheet(
                f'color: {accent}; font-size: 11px; background: transparent;'
            )
        if self._btn_close is not None:
            self._btn_close.apply_theme(p, variant="popup")

    # ── 堆叠定位 ──

    @classmethod
    def _reposition_all(cls):
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.right() - cls._W - cls._MARGIN
        y = geo.bottom() - cls._MARGIN
        for p in reversed(cls._stack):
            y -= p.height()
            p.move(x, y)
            y -= cls._GAP

    # ── 关闭与点击 ──

    def _dismiss(self):
        self._timer.stop()
        if self in _NotifyPopup._stack:
            _NotifyPopup._stack.remove(self)
        _NotifyPopup._reposition_all()
        self.close()
        self.deleteLater()

    def eventFilter(self, obj, event):
        if event.type() == QEvent.MouseButtonPress:
            self._activate()
            return True
        return False

    def mousePressEvent(self, event):
        self._activate()

    def _activate(self):
        on_click = self._on_click
        self._dismiss()
        if on_click:
            # 延迟到下一事件循环再执行 on_click，确保当前 mousePressEvent/eventFilter
            # 完整退出调用栈后再打开弹窗，避免 self.deleteLater() 导致 C++ 悬垂指针崩溃
            def _run(cb=on_click):
                try:
                    cb()
                except Exception:
                    pass
            QTimer.singleShot(0, _run)

    # ── 提示音 ──

    @staticmethod
    def _beep():
        try:
            import winsound
            winsound.PlaySound('SystemNotification',
                               winsound.SND_ALIAS | winsound.SND_ASYNC)
        except Exception:
            try:
                QApplication.beep()
            except Exception:
                pass


class _NotifyRelay(QObject):
    """将后台线程的 notify() 调用安全转发至 Qt 主线程创建弹窗"""

    _dispatch = Signal(str, str, object, int)

    def __init__(self, hub: "_NotifyHub"):
        super().__init__()
        app = QApplication.instance()
        if app is not None and self.thread() is not app.thread():
            self.moveToThread(app.thread())
        self._hub = hub
        self._dispatch.connect(self._hub._notify_on_main, Qt.QueuedConnection)


class _NotifyHub:
    """通知中枢

    - notify(): 弹出自绘置顶弹窗（不依赖 Windows 通知设置）
    - 点击弹窗执行 on_click（如直达列表 / 页面）
    - 全插件共享单例
    """

    MAX_PENDING = 20

    def __init__(self):
        self._tray = None
        self._connected = False
        self._relay: Optional[_NotifyRelay] = None
        self._relay_lock = threading.Lock()

    def bind(self, api) -> bool:
        """绑定主程序托盘（幂等，保留兼容）。返回是否绑定成功。"""
        if self._connected:
            return True
        tray = getattr(getattr(api, 'parent', None), 'tray', None)
        if tray is None:
            return False
        self._tray = tray
        self._connected = True
        return True

    def _get_relay(self) -> _NotifyRelay:
        with self._relay_lock:
            relay = self._relay
            app = QApplication.instance()
            if relay is None or (app is not None and relay.thread() is not app.thread()):
                relay = _NotifyRelay(self)
                self._relay = relay
            return relay

    def _notify_on_main(self, title: str, body: str,
                        on_click: Optional[Callable] = None,
                        msecs: int = 10000):
        try:
            _NotifyPopup(title, body,
                         on_click=on_click if callable(on_click) else None,
                         msecs=msecs)
        except Exception:
            # 极端兜底：弹窗创建失败时退回系统通知
            tray = self._tray
            if tray is not None:
                try:
                    from PySide6.QtWidgets import QSystemTrayIcon
                    tray.showMessage(str(title), str(body),
                                     QSystemTrayIcon.Information, 8000)
                    return
                except Exception:
                    pass
            try:
                from ui.components.frameless_dialog import FramelessDialog
                FramelessDialog.show_message(title, body)
            except Exception:
                pass

    def notify(self, title: str, body: str,
               on_click: Optional[Callable] = None,
               msecs: int = 10000):
        """弹出通知（自绘置顶弹窗；若从非主线程调用则自动排队到 Qt 主线程执行）。

        on_click: 点击弹窗主体时执行的动作（如打开列表/页面）。
        """
        app = QApplication.instance()
        if app is not None and QThread.currentThread() is not app.thread():
            try:
                self._get_relay()._dispatch.emit(
                    str(title),
                    str(body),
                    on_click if callable(on_click) else None,
                    int(msecs),
                )
            except RuntimeError:
                pass
            return
        self._notify_on_main(title, body, on_click=on_click, msecs=msecs)


_hub = _NotifyHub()


def get_notifier() -> _NotifyHub:
    """获取共享通知中枢（各插件共用同一个实例）"""
    return _hub


# =========================================================================
# 文件名清理与防覆盖工具（全插件共享）
# =========================================================================

_ILLEGAL_FNAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def sanitize_filename(name: str, fallback: str = 'attachment') -> str:
    """清理 Windows 非法文件名字符，保留纯文件名部分"""
    raw = str(name or '').strip()
    # 兼容正反斜杠路径，只取末端文件名
    raw = raw.replace('\\', '/').rsplit('/', 1)[-1]
    cleaned = _ILLEGAL_FNAME_RE.sub('_', raw).strip(' .')
    return cleaned or fallback


def unique_path(base_dir: Path, filename: str) -> Path:
    """在 base_dir 下生成不覆盖已有文件的唯一路径"""
    safe = sanitize_filename(filename)
    target = base_dir / safe
    if not target.exists():
        return target
    stem = target.stem
    suffix = target.suffix
    idx = 1
    while True:
        cand = base_dir / f'{stem} ({idx}){suffix}'
        if not cand.exists():
            return cand
        idx += 1


def _guess_image_ext(data: bytes) -> str:
    """根据魔数推断常见图片扩展名"""
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return '.png'
    if data.startswith(b'\xff\xd8\xff'):
        return '.jpg'
    if data.startswith((b'GIF87a', b'GIF89a')):
        return '.gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return '.webp'
    if data.startswith(b'BM'):
        return '.bmp'
    return '.png'


# =========================================================================
# 富文本 HTML 渲染器（OA 通知 / 邮箱正文共用）
# =========================================================================

_IMG_TAG_RE = re.compile(r'(?is)<img\b[^>]*>')
_SRC_QUOTED_RE = re.compile(r'(?is)(\bsrc\s*=\s*)(["\'])(.*?)\2')
_SRC_UNQUOTED_RE = re.compile(r'(?is)(\bsrc\s*=\s*)([^\s"\'>]+)')
_DATA_IMG_RE = re.compile(
    r'(?is)^data:image/[^;\s]+(?:;[^;\s]+)*;base64,(.*)$')
_STYLE_ATTR_RE = re.compile(r'(?is)(\bstyle\s*=\s*)(["\'])(.*?)\2')
_DIM_ATTR_RE = re.compile(
    r'(?i)\b(width|height)\s*=\s*(?:["\']([^"\']*)["\']|([^\s"\'>]+))')
_TABLE_TAG_RE = re.compile(r'(?is)<(table|td|th)\b[^>]*>')


def _parse_px_value(val: str) -> Optional[float]:
    s = str(val or '').strip().lower()
    if not s or s.endswith('%'):
        return None
    m = re.match(r'^(\d+(?:\.\d+)?)\s*(px)?$', s)
    if m:
        return float(m.group(1))
    return None


def _strip_css_props(style_str: str, props: set[str]) -> str:
    parts = []
    for seg in (style_str or '').split(';'):
        s = seg.strip()
        if not s:
            continue
        k = s.split(':', 1)[0].strip().lower()
        if k in props:
            continue
        parts.append(s)
    return '; '.join(parts)


def _extract_css_px(style_str: str, prop: str) -> Optional[float]:
    for seg in (style_str or '').split(';'):
        if ':' not in seg:
            continue
        k, v = seg.split(':', 1)
        if k.strip().lower() == prop:
            return _parse_px_value(v)
    return None


def prepare_rich_html(
    html_str: str,
    base_url: str = '',
    inline_res: Optional[dict] = None,
    max_img_attr_width: int = 360,
    max_table_width: int = 480,
) -> str:
    """清洗并规范化富文本 HTML（适配 Qt QTextBrowser）：

    - 去除脚本、Word 条件注释、普通注释、<xml>、<base>
    - 将 <img src="data:image/...;base64,..."> 解码存入 inline_res（替换为
      inline-data://img-N），避开 QTextDocument 对超长/换行/缺 padding
      base64 的解析缺陷，并支持自动缩放与右键保存
    - 可选按 base_url 补全相对路径图片链接
    - 裁掉超宽 <img> / <table> / <td> 固定像素宽度，防止撑出横向滚动条，
      同时保留小尺寸图片（如 130x130 二维码）的原始尺寸
    """
    s = html_str or ''
    s = re.sub(r'(?is)<!--\[if.*?<!\[endif\]-->', '', s)
    s = re.sub(r'(?is)<!--.*?-->', '', s)
    s = re.sub(r'(?is)<(script|xml|iframe|object)[^>]*>.*?</\1>', '', s)
    s = re.sub(r'(?is)<(base|link|embed|iframe|object)\b[^>]*>', '', s)

    counter = [0]

    def _rewrite_img(match: re.Match) -> str:
        tag = match.group(0)

        stm = _STYLE_ATTR_RE.search(tag)
        style_raw = stm.group(3) if stm else ''
        # 隐藏的跟踪像素（display:none / visibility:hidden）直接剔除，避免显示占位图标或发无用请求
        if style_raw and re.search(
            r'(?i)(?:\bdisplay\s*:\s*none\b|\bvisibility\s*:\s*hidden\b)',
            style_raw,
        ):
            return ''

        # 1) 提取并改写 src
        def _handle_src(raw_src: str) -> str:
            src_val = _html.unescape(raw_src or '').strip()
            # 拦截本地 file:// 或 Windows UNC 路径（\\host\...），防止触发任何本地/SMB 访问
            if src_val.startswith('\\\\') or src_val.lower().startswith('file:'):
                return ''
            dm = _DATA_IMG_RE.match(src_val)
            if dm and inline_res is not None:
                b64 = re.sub(r'\s+', '', dm.group(1))
                if b64:
                    try:
                        raw_bytes = base64.b64decode(
                            b64 + '=' * (-len(b64) % 4))
                        if raw_bytes:
                            key = f'inline-data://img-{counter[0]}'
                            counter[0] += 1
                            inline_res[key] = raw_bytes
                            return key
                    except Exception:
                        pass
            if src_val.startswith('//'):
                scheme = 'http:' if (base_url and base_url.startswith('http:')) else 'https:'
                return scheme + src_val
            if base_url and src_val and not src_val.startswith((
                'http://', 'https://', 'cid:', 'data:',
                'inline-data://', 'mailto:', '//',
            )):
                return urljoin(base_url, src_val)
            return src_val

        sm = _SRC_QUOTED_RE.search(tag)
        if sm:
            new_src = _handle_src(sm.group(3))
            tag = (tag[:sm.start()]
                   + f'{sm.group(1)}"{_html.escape(new_src, quote=True)}"'
                   + tag[sm.end():])
        else:
            sm2 = _SRC_UNQUOTED_RE.search(tag)
            if sm2:
                new_src = _handle_src(sm2.group(2))
                tag = (tag[:sm2.start()]
                       + f'{sm2.group(1)}"{_html.escape(new_src, quote=True)}"'
                       + tag[sm2.end():])

        # 2) 解析 HTML 属性与内联 CSS 尺寸：
        #    Qt QTextBrowser 会忽略 <img> 的 style="width:24px; height:24px"，
        #    导致高分屏小图标（如 140x140 的 24px 图标、572x160 的 143px Logo）按原图巨大渲染。
        #    因此：小/中尺寸 CSS 宽高需提升为 HTML width/height 属性；超宽或无上限百分比宽高则剥离，
        #    交由 loadResource 按视口宽度等比缩放。
        attr_w: Optional[float] = None
        attr_h: Optional[float] = None
        has_pct_w = False
        for dm in _DIM_ATTR_RE.finditer(tag):
            dim_name = dm.group(1).lower()
            dim_raw = (dm.group(2) if dm.group(2) is not None else dm.group(3) or '').strip()
            if dim_name == 'width':
                if dim_raw.endswith('%'):
                    has_pct_w = True
                else:
                    attr_w = _parse_px_value(dim_raw)
            elif dim_name == 'height':
                if not dim_raw.endswith('%'):
                    attr_h = _parse_px_value(dim_raw)

        stm = _STYLE_ATTR_RE.search(tag)
        style_raw = stm.group(3) if stm else ''
        css_w = _extract_css_px(style_raw, 'width') if style_raw else None
        css_h = _extract_css_px(style_raw, 'height') if style_raw else None
        css_max_w = _extract_css_px(style_raw, 'max-width') if style_raw else None
        css_max_h = _extract_css_px(style_raw, 'max-height') if style_raw else None
        if style_raw and re.search(r'(?i)\bwidth\s*:\s*[^;]*%', style_raw):
            has_pct_w = True

        # 确定有效目标像素尺寸（优先具体 px，其次 max-width/max-height 约束）
        eff_w = css_w if css_w is not None else attr_w
        if eff_w is None and css_max_w is not None:
            eff_w = css_max_w
        elif eff_w is not None and css_max_w is not None:
            eff_w = min(eff_w, css_max_w)

        eff_h = css_h if css_h is not None else attr_h
        if eff_h is None and css_max_h is not None:
            eff_h = css_max_h
        elif eff_h is not None and css_max_h is not None:
            eff_h = min(eff_h, css_max_h)

        # 极小 1-2px 跟踪像素直接跳过，避免渲染异常占位
        if (eff_w is not None and eff_w <= 2) and (eff_h is not None and eff_h <= 2):
            return ''

        oversized = (
            (eff_w is not None and eff_w > max_img_attr_width)
            or (has_pct_w and eff_w is None)
        )

        # 统一清理旧的 width/height 属性及 style 中的尺寸声明，按决策重写
        need_rewrite_dims = oversized or css_w is not None or css_h is not None or css_max_w is not None or has_pct_w
        if need_rewrite_dims:
            tag = _DIM_ATTR_RE.sub('', tag)
            if stm:
                def _clean_img_style(m2: re.Match) -> str:
                    cleaned = _strip_css_props(
                        m2.group(3), {'width', 'height', 'max-width', 'max-height'}
                    )
                    return f'{m2.group(1)}"{cleaned}"' if cleaned else ''
                tag = _STYLE_ATTR_RE.sub(_clean_img_style, tag, count=1)

            if not oversized:
                inject = []
                if eff_w is not None and eff_w > 0:
                    inject.append(f'width="{max(1, int(round(eff_w)))}"')
                if eff_h is not None and 0 < eff_h <= 800:
                    inject.append(f'height="{max(1, int(round(eff_h)))}"')
                if inject:
                    attr_str = ' ' + ' '.join(inject)
                    if tag.endswith('/>'):
                        tag = tag[:-2].rstrip() + attr_str + ' />'
                    else:
                        tag = tag[:-1].rstrip() + attr_str + '>'

        return tag

    s = _IMG_TAG_RE.sub(_rewrite_img, s)

    # 3) 规范化超宽 <table> / <td> / <th> 固定像素宽度，避免 OA/邮件外层 980px 表格撑爆视图
    def _rewrite_table(match: re.Match) -> str:
        tag = match.group(0)
        tag_name = match.group(1).lower()

        def _fix_dim(dm: re.Match) -> str:
            attr = dm.group(1).lower()
            raw = (dm.group(2) if dm.group(2) is not None else dm.group(3) or '').strip()
            if attr != 'width':
                return dm.group(0)
            px = _parse_px_value(raw)
            if px is not None and px > max_table_width:
                return 'width="100%"' if tag_name == 'table' else ''
            return dm.group(0)

        tag = _DIM_ATTR_RE.sub(_fix_dim, tag)

        def _fix_style(sm: re.Match) -> str:
            w_css = _extract_css_px(sm.group(3), 'width')
            if w_css is not None and w_css > max_table_width:
                cleaned = _strip_css_props(sm.group(3), {'width', 'min-width'})
                if tag_name == 'table':
                    cleaned = (cleaned + '; width: 100%') if cleaned else 'width: 100%'
                return f'{sm.group(1)}"{cleaned}"' if cleaned else ''
            return sm.group(0)

        tag = _STYLE_ATTR_RE.sub(_fix_style, tag, count=1)
        return tag

    s = _TABLE_TAG_RE.sub(_rewrite_table, s)
    return s


# 有界守护线程池（供 RichHtmlBrowser 异步拉取外链图，避免多图邮件并发创建大量 QThread 或阻塞退出）
_REMOTE_IMG_QUEUE: queue.Queue = queue.Queue()
_REMOTE_IMG_WORKERS_STARTED = False
_REMOTE_IMG_WORKERS_LOCK = threading.Lock()
_REMOTE_IMG_MAX_WORKERS = 4


def _remote_img_worker_loop():
    while True:
        wref, gen, url, fetcher = _REMOTE_IMG_QUEUE.get()
        try:
            browser = wref()
            if browser is None or browser._closed or browser._render_gen != gen:
                continue
            try:
                data = fetcher(url) or b''
            except Exception:
                data = b''
            decoded_img = None
            if data:
                try:
                    img = QImage.fromData(data)
                    if not img.isNull():
                        decoded_img = img
                except Exception:
                    decoded_img = None
            browser = wref()
            if browser is None or browser._closed or browser._render_gen != gen:
                continue
            try:
                browser._remote_img_ready.emit(gen, url, (data, decoded_img))
            except RuntimeError:
                pass
        except Exception:
            pass
        finally:
            _REMOTE_IMG_QUEUE.task_done()


def _ensure_remote_img_workers():
    global _REMOTE_IMG_WORKERS_STARTED
    if _REMOTE_IMG_WORKERS_STARTED:
        return
    with _REMOTE_IMG_WORKERS_LOCK:
        if _REMOTE_IMG_WORKERS_STARTED:
            return
        for i in range(_REMOTE_IMG_MAX_WORKERS):
            t = threading.Thread(
                target=_remote_img_worker_loop,
                name=f'rich_img_worker_{i}',
                daemon=True,
            )
            t.start()
        _REMOTE_IMG_WORKERS_STARTED = True


class RichHtmlBrowser(QTextBrowser):
    """通用富文本阅读器（支持内嵌 base64 / cid / 外链图片异步加载与右键保存图片）

    - 白底深字阅读画布：确保黑字排版与黑底透明二维码在深/浅主题下都清晰可扫
    - 支持 data:image base64 内嵌图、cid:/文件名附件图、http(s) 外链图后台异步拉取
    - 代际号 (_render_gen) 隔离：切换内容时晚到的旧外链图回调自动丢弃，不串图
    - 超宽图片自动缩放到阅读区宽度，窗口调整大小时自适应重排
    - 右键图片提供「保存图片…」菜单
    """

    _remote_img_ready = Signal(int, str, object)
    _MAX_PENDING_REMOTE = 48
    _PLACEHOLDER_IMG: Optional[QImage] = None

    @classmethod
    def _placeholder_image(cls) -> QImage:
        if cls._PLACEHOLDER_IMG is None:
            img = QImage(1, 1, QImage.Format_ARGB32)
            img.fill(QColor(0, 0, 0, 0))
            cls._PLACEHOLDER_IMG = img
        return cls._PLACEHOLDER_IMG

    def __init__(
        self,
        parent=None,
        *,
        base_url: str = '',
        image_fetcher: Optional[Callable[[str], bytes]] = None,
        link_handler: Optional[Callable[[str], None]] = None,
        bg_name: str = 'rich_img',
    ):
        super().__init__(parent)
        self._base_url = base_url
        self._image_fetcher = image_fetcher
        self._link_handler = link_handler
        self._bg_name = bg_name
        self._res: dict[str, bytes] = {}
        self._res_urls: dict[str, set[str]] = {}
        self._decoded_res: dict[str, QImage] = {}
        self._scaled_cache: dict[tuple[str, int], QImage] = {}
        self._applied_res_limits: dict[str, int] = {}
        self._remote_bad: set[str] = set()
        self._remote_pending: set[str] = set()
        self._relayout_timer: Optional[QTimer] = None
        self._render_gen: int = 0
        self._last_viewport_w: int = 0
        self._closed: bool = False

        self._remote_img_ready.connect(self._on_remote_img_ready, Qt.QueuedConnection)

        self.setReadOnly(True)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(self._on_anchor_clicked)
        f = self.font()
        f.setPointSize(10)
        self.setFont(f)

    # ── 内容入口 ──

    def show_message(self, msg: str):
        self._closed = False
        self._render_gen += 1
        self._res = {}
        self._res_urls = {}
        self._decoded_res = {}
        self._scaled_cache = {}
        self._applied_res_limits = {}
        self._remote_pending.clear()
        try:
            self.document().clear()
        except Exception:
            pass
        self.setHtml(f'<div style="color:#8a8a8a;">{_html.escape(msg or "")}</div>')

    def show_content(
        self,
        html_str: str,
        text: str = '',
        attachments: Optional[list] = None,
        base_url: Optional[str] = None,
    ):
        self._closed = False
        self._render_gen += 1
        self._res = {}
        self._res_urls = {}
        self._decoded_res = {}
        self._scaled_cache = {}
        self._applied_res_limits = {}
        self._remote_pending.clear()
        try:
            self.document().clear()
        except Exception:
            pass
        eff_base = self._base_url if base_url is None else base_url

        img_datas = []
        for a in attachments or []:
            data = a.get('data') or b''
            if not data:
                continue
            self._put_res(a.get('content_id'), data)
            self._put_res(a.get('filename'), data)
            if a.get('inline') or a.get('content_id'):
                if not QImage.fromData(data).isNull():
                    img_datas.append(data)

        if html_str:
            inline_data_map: dict[str, bytes] = {}
            prepared = prepare_rich_html(
                html_str,
                base_url=eff_base,
                inline_res=inline_data_map,
            )
            for k, raw in inline_data_map.items():
                self._put_res(k, raw)
            self._map_orphan_cids(prepared, img_datas)
            self.setHtml(prepared)
        else:
            body = _html.escape(text or '').replace('\n', '<br>')
            self.setHtml(f'<div>{body}</div>')

    @staticmethod
    def _cid_refs(html_str: str) -> list[str]:
        return re.findall(
            r'(?is)<img[^>]+?src\s*=\s*["\']?cid:([^"\'>\s]+)',
            html_str or '',
        )

    def _map_orphan_cids(self, html_str: str, img_datas: list):
        if not img_datas:
            return
        orphans = []
        seen = set()
        for ref in self._cid_refs(html_str):
            k = self._norm_key(ref)
            if k and k not in self._res and k not in seen:
                seen.add(k)
                orphans.append(k)
        if not orphans:
            return
        uniq = []
        for d in img_datas:
            if all(d is not u for u in uniq):
                uniq.append(d)
        if len(orphans) == 1 and uniq:
            self._res[orphans[0]] = uniq[0]
        elif len(orphans) == len(uniq):
            for k, d in zip(orphans, uniq):
                self._res[k] = d

    # ── 资源解析 ──

    @staticmethod
    def _norm_key(key) -> str:
        k = str(key or '').strip()
        for _ in range(2):
            ku = unquote(k)
            if ku == k:
                break
            k = ku
        k = k.strip().strip('<>').lower()
        if k.startswith('inline-data://'):
            return k
        if ':' in k and not k.startswith(('http://', 'https://')):
            k = k.split(':', 1)[1]
        if k.startswith(('http://', 'https://')):
            return k.split('#', 1)[0]
        return k.split('?', 1)[0].split('#', 1)[0]

    def _put_res(self, key, data: bytes):
        k = self._norm_key(key)
        if k and data:
            self._res[k] = data
            raw = str(key or '').strip()
            if raw:
                self._res_urls.setdefault(k, set()).add(raw)

    def _lookup_res(self, name) -> Optional[bytes]:
        cands = []
        if isinstance(name, QUrl):
            for getter in (
                lambda: name.toString(),
                lambda: unquote(name.toString()),
                lambda: bytes(name.toEncoded()).decode('utf-8', 'ignore'),
                lambda: name.path(),
            ):
                try:
                    cands.append(getter())
                except Exception:
                    pass
        else:
            cands.append(str(name))
        for c in cands:
            data = self._res.get(self._norm_key(c))
            if data:
                return data
        return None

    def loadResource(self, rtype, name):
        try:
            if rtype == QTextDocument.ImageResource:
                raw_url = name.toString() if isinstance(name, QUrl) else str(name)
                norm = self._norm_key(raw_url)
                if norm and raw_url:
                    self._res_urls.setdefault(norm, set()).add(raw_url)
                data = self._lookup_res(name)
                if data:
                    img = self._to_scaled_image(data, key=norm)
                    if img is not None:
                        if norm:
                            self._applied_res_limits[norm] = self._current_img_limit()
                        return img
                if raw_url.startswith(('http://', 'https://')) and self._image_fetcher is not None:
                    if raw_url not in self._remote_bad:
                        self._fetch_remote_async(raw_url)
                # 必须返回 1x1 透明占位 QImage 而非 None：
                # Qt C++ QTextImageHandler 在 loadResource 返回空时会直接把 src 当本地路径调用 QImage(name)，
                # Windows 下遇到 //host/... 或 \\host\... 会触发同步 SMB 探测冻结主线程数十秒（“未响应”）。
                return self._placeholder_image()
        except Exception:
            if rtype == QTextDocument.ImageResource:
                return self._placeholder_image()
        return None

    def _fetch_remote_async(self, url: str):
        if self._closed or url in self._remote_pending:
            return
        if len(self._remote_pending) >= self._MAX_PENDING_REMOTE:
            return
        self._remote_pending.add(url)
        _ensure_remote_img_workers()
        _REMOTE_IMG_QUEUE.put((weakref.ref(self), self._render_gen, url, self._image_fetcher))

    def _on_remote_img_ready(self, gen: int, url: str, payload):
        self._remote_pending.discard(url)
        if self._closed or gen != self._render_gen:
            return
        if isinstance(payload, tuple) and len(payload) == 2:
            data, decoded_img = payload
        else:
            data, decoded_img = payload, None
        if not data:
            self._remote_bad.add(url)
            return
        self._put_res(url, data)
        k = self._norm_key(url)
        if k:
            if decoded_img is not None and not decoded_img.isNull():
                self._decoded_res[k] = decoded_img
            else:
                self._decoded_res.pop(k, None)
            self._applied_res_limits.pop(k, None)
            for ck in [ck for ck in self._scaled_cache if ck[0] == k]:
                self._scaled_cache.pop(ck, None)
        self._schedule_relayout()

    def cancel_pending(self):
        """取消挂起的异步图片重排（关闭对话框时调用）"""
        self._closed = True
        self._render_gen += 1
        self._remote_pending.clear()
        if self._relayout_timer is not None:
            try:
                self._relayout_timer.stop()
            except RuntimeError:
                pass

    def release_resources(self):
        """释放挂起任务、原始图片字节字典及 QTextDocument 内部图像缓存"""
        self.cancel_pending()
        self._res.clear()
        self._res_urls.clear()
        self._decoded_res.clear()
        self._scaled_cache.clear()
        self._applied_res_limits.clear()
        self._remote_bad.clear()
        try:
            self.document().clear()
        except RuntimeError:
            pass

    def closeEvent(self, event):
        self.release_resources()
        super().closeEvent(event)

    def _schedule_relayout(self):
        if self._closed:
            return
        try:
            if self._relayout_timer is None:
                t = QTimer(self)
                t.setSingleShot(True)
                t.setInterval(180)
                t.timeout.connect(self._do_relayout)
                self._relayout_timer = t
            self._relayout_timer.start()
        except RuntimeError:
            pass

    def _do_relayout(self):
        if self._closed:
            return
        try:
            doc = self.document()
            limit = self._current_img_limit()
            # 仅对新到达图片或视口宽度变化后的图片执行解码/缩放并写入 QTextDocument，避免 O(N^2) 重复全量缩放
            for k, data in list(self._res.items()):
                if self._applied_res_limits.get(k) == limit:
                    continue
                img = self._to_scaled_image(data, key=k)
                if img is None:
                    continue
                for raw_url in self._res_urls.get(k, (k,)):
                    doc.addResource(QTextDocument.ImageResource, QUrl(raw_url), img)
                self._applied_res_limits[k] = limit
            vsb = self.verticalScrollBar()
            hsb = self.horizontalScrollBar()
            vpos = vsb.value() if vsb is not None else 0
            hpos = hsb.value() if hsb is not None else 0
            # QTextDocument 无 markDirty()；需 markContentsDirty + 重算文档宽度才会刷新图片占位框，防止异步图片重叠
            doc.markContentsDirty(0, max(doc.characterCount(), 0))
            vw = self.viewport().width()
            if vw > 0:
                self._last_viewport_w = vw
                doc.setTextWidth(vw)
            else:
                doc.adjustSize()
            if vsb is not None:
                vsb.setValue(min(vpos, vsb.maximum()))
            if hsb is not None:
                hsb.setValue(min(hpos, hsb.maximum()))
            self.viewport().update()
        except RuntimeError:
            pass

    def resizeEvent(self, event):
        super().resizeEvent(event)
        w = self.viewport().width()
        if self._res and abs(w - self._last_viewport_w) >= 24:
            self._last_viewport_w = w
            self._schedule_relayout()

    def _current_img_limit(self) -> int:
        return max(self.viewport().width() - 28, 240)

    def _to_scaled_image(self, data: bytes, key: str = ""):
        limit = self._current_img_limit()
        if key:
            cached_scaled = self._scaled_cache.get((key, limit))
            if cached_scaled is not None:
                return cached_scaled
            img = self._decoded_res.get(key)
            if img is None:
                img = QImage.fromData(data)
                if img.isNull():
                    return None
                self._decoded_res[key] = img
        else:
            img = QImage.fromData(data)
            if img.isNull():
                return None
        if img.width() > limit:
            img = img.scaledToWidth(limit, Qt.SmoothTransformation)
        if key:
            self._scaled_cache[(key, limit)] = img
        return img

    def _on_anchor_clicked(self, url: QUrl):
        u = url.toString()
        if not u:
            return
        if self._link_handler is not None:
            try:
                self._link_handler(u)
                return
            except Exception:
                pass
        if u.startswith(('http://', 'https://', 'mailto:')):
            webbrowser.open(u)

    # ── 右键保存图片 ──

    def _image_at_pos(self, pos) -> Optional[bytes]:
        cursor = self.cursorForPosition(pos)
        for cur in (cursor,):
            fmt = cur.charFormat()
            if fmt.isImageFormat():
                data = self._lookup_res(fmt.toImageFormat().name())
                if data:
                    return data
        # 光标常落在图片字符的左/右边界，两侧各探一步
        for move in (QTextCursor.Right, QTextCursor.Left):
            c2 = QTextCursor(cursor)
            if c2.movePosition(move, QTextCursor.KeepAnchor, 1):
                fmt = c2.charFormat()
                if fmt.isImageFormat():
                    data = self._lookup_res(fmt.toImageFormat().name())
                    if data:
                        return data
        return None

    def contextMenuEvent(self, event):
        menu = self.createStandardContextMenu(event.pos())
        img_data = self._image_at_pos(event.pos())
        if img_data is None and len(self._res) == 1:
            only_bytes = next(iter(self._res.values()))
            if not QImage.fromData(only_bytes).isNull():
                img_data = only_bytes
        if img_data:
            menu.addSeparator()
            act = menu.addAction('保存图片…')
            act.triggered.connect(lambda _=False, d=img_data: self._save_image_bytes(d))
        menu.exec(event.globalPos())

    def _save_image_bytes(self, data: bytes):
        ext = _guess_image_ext(data)
        path, _ = QFileDialog.getSaveFileName(
            self, '保存图片', f'image{ext}',
            '图片文件 (*.png *.jpg *.jpeg *.gif *.webp *.bmp);;所有文件 (*)',
        )
        if not path:
            return
        try:
            Path(path).write_bytes(data)
        except Exception:
            pass
