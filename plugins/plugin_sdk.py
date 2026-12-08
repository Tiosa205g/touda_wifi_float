"""Plugin SDK - 为插件提供通用工具类，消除各插件间的重复代码"""

from ui.components.frameless_dialog import FramelessDialog, show_toast
from pathlib import Path
from typing import Optional, Callable
from urllib.parse import unquote, urljoin
import base64
import html as _html
import re
import webbrowser

from PySide6.QtCore import QObject, QEvent, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QBrush, QImage, QTextDocument, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QWidget, QStyle, QStyledItemDelegate,
    QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
    QGraphicsDropShadowEffect, QTextBrowser, QFileDialog,
)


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

    def show_message(self, title: str, content: str):
        """显示信息弹窗"""
        try:
            from ui.components.frameless_dialog import FramelessDialog
            FramelessDialog.show_message(title, content)
        except Exception as e:
            self.logger_error(f"show_message 失败: {e}")

    def show_confirm(self, title: str, content: str) -> bool:
        """显示确认弹窗，返回 True=确认 / False=取消"""
        try:
            from ui.components.frameless_dialog import FramelessDialog
            return FramelessDialog.show_confirm(title, content)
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
            from ui.components.frameless_dialog import _position_dialog, _theme_colors

            dlg = FramelessDialog()
            dlg.setWindowTitle(title)
            dlg._title_label.setText(title)
            dlg.setFixedSize(412, 432)
            _position_dialog(dlg, None)

            bg, text, _sec, border = _theme_colors()

            lbl = QLabel(prompt, dlg._outer)
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {text}; font-size: 13px; background: transparent;")
            dlg.add_content(lbl, 0)

            list_widget = ListWidget(dlg._outer)
            list_widget.addItems(items)
            list_widget.setStyleSheet(
                f"background: {bg}; color: {text}; border: 1px solid {border}; border-radius: 6px;"
            )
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
    """按主题返回悬停行背景色"""
    try:
        from qfluentwidgets import isDarkTheme
        return QColor('#3a3a3a' if isDarkTheme() else '#e3f0ff')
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


class RowHoverTracker(QObject):
    """跟踪鼠标所在行，整行铺悬停背景色

    QSS 的 ::item:hover 只高亮鼠标下单个单元格；这里在悬停行变化时
    给行内所有单元格设置 BackgroundRole，整行一起高亮。
    同时挂 _StripCellHoverDelegate 压掉原生单格 hover 绘制。
    不与样式表/选中色冲突。
    """

    def __init__(self, view, hover_color: Optional[QColor] = None):
        super().__init__(view)
        self._view = view
        self.hover_color = hover_color or _hover_bg_color()
        self.hover_row = -1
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
        self._paint_row(self.hover_row, False)
        self.hover_row = row
        self._paint_row(row, True)

    # ── 背景铺设 ──

    def _paint_row(self, row: int, hover: bool):
        if row is None or row < 0:
            return
        brush = QBrush(self.hover_color) if hover else QBrush()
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


def install_row_hover(view, hover_color: Optional[QColor] = None) -> RowHoverTracker:
    """给表格/列表装上整行悬停高亮（QTableWidget / QListWidget 通用）

    直接操作单元格背景（BackgroundRole），与 QSS 样式表共存稳定；
    同时压掉原生样式对鼠标下单格的 hover 绘制，悬停只有整行效果。
    """
    return RowHoverTracker(view, hover_color)


class RowHoverStyler(QObject):
    """普通 QWidget 行的整行悬停（附件行这类非 item 视图用）

    挂在行容器上监听 Enter/Leave（含子控件冒泡），悬停时铺行背景色。
    """

    def __init__(self, row: QWidget, hover_color: Optional[QColor] = None,
                 radius: int = 6):
        super().__init__(row)
        self._row = row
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
        rgba = self._color.name()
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

        # ── 主题色（与主程序弹窗一致） ──
        from ui.components.frameless_dialog import _theme_colors
        bg, text, sec, border = _theme_colors()
        try:
            from qfluentwidgets import isDarkTheme
            dark = isDarkTheme()
        except Exception:
            dark = False
        hint_color = '#6a9fff' if dark else '#0078D4'
        close_hover = '#3a3a3a' if dark else '#e0e0e0'

        # ── 圆角背景卡片 ──
        card = QWidget(self)
        card.setObjectName('npCard')
        card.setStyleSheet(
            f'#npCard {{ background: {bg}; border: 1px solid {border};'
            f' border-radius: 10px; }}')
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(6)

        # 标题行：图标 + 标题 + 关闭
        trow = QWidget(card)
        trow.setStyleSheet('background: transparent;')
        tl = QHBoxLayout(trow)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(8)

        icon = QLabel('\U0001F514', trow)
        icon.setStyleSheet('background: transparent; font-size: 14px;')
        icon.setFixedWidth(24)
        tl.addWidget(icon)

        title_lbl = QLabel(str(title)[:80], trow)
        title_lbl.setStyleSheet(
            f'color: {text}; font-size: 13px; font-weight: 600;'
            f' background: transparent;')
        tl.addWidget(title_lbl, 1)

        self._btn_close = QPushButton('\u2715', trow)
        self._btn_close.setFixedSize(22, 22)
        self._btn_close.setStyleSheet(
            f'QPushButton {{ color: {sec}; background: transparent;'
            f' border: none; font-size: 13px; border-radius: 11px; }}'
            f'QPushButton:hover {{ background: {close_hover};'
            f' color: {text}; }}')
        self._btn_close.clicked.connect(self._dismiss)
        tl.addWidget(self._btn_close)
        lay.addWidget(trow)

        # 正文
        body_lbl = QLabel(str(body)[:300], card)
        body_lbl.setWordWrap(True)
        body_lbl.setStyleSheet(
            f'color: {text}; font-size: 12px; background: transparent;')
        lay.addWidget(body_lbl)

        # 点击提示
        if self._on_click:
            hint = QLabel('\u70b9\u51fb\u67e5\u770b', card)
            hint.setStyleSheet(
                f'color: {hint_color}; font-size: 11px;'
                f' background: transparent;')
            lay.addWidget(hint)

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
            try:
                on_click()
            except Exception:
                pass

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

    def notify(self, title: str, body: str,
               on_click: Optional[Callable] = None,
               msecs: int = 10000):
        """弹出通知（自绘置顶弹窗）。

        on_click: 点击弹窗主体时执行的动作（如打开列表/页面）。
        """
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
    s = re.sub(r'(?is)<(script|xml)[^>]*>.*?</\1>', '', s)
    s = re.sub(r'(?is)<base[^>]*>', '', s)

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
            if base_url and src_val and not src_val.startswith((
                'http://', 'https://', 'cid:', 'data:',
                'inline-data://', 'mailto:', '//',
            )):
                return urljoin(base_url, src_val)
            if base_url and src_val.startswith('//'):
                scheme = 'https:' if base_url.startswith('https:') else 'http:'
                return scheme + src_val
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


class RichHtmlBrowser(QTextBrowser):
    """通用富文本阅读器（支持内嵌 base64 / cid / 外链图片异步加载与右键保存图片）

    - 白底深字阅读画布：确保黑字排版与黑底透明二维码在深/浅主题下都清晰可扫
    - 支持 data:image base64 内嵌图、cid:/文件名附件图、http(s) 外链图后台异步拉取
    - 代际号 (_render_gen) 隔离：切换内容时晚到的旧外链图回调自动丢弃，不串图
    - 超宽图片自动缩放到阅读区宽度，窗口调整大小时自适应重排
    - 右键图片提供「保存图片…」菜单
    """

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
        self._remote_bad: set[str] = set()
        self._remote_pending: set[str] = set()
        self._relayout_timer: Optional[QTimer] = None
        self._render_gen: int = 0
        self._last_viewport_w: int = 0

        self.setReadOnly(True)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.anchorClicked.connect(self._on_anchor_clicked)
        f = self.font()
        f.setPointSize(10)
        self.setFont(f)

    # ── 内容入口 ──

    def show_message(self, msg: str):
        self._render_gen += 1
        self._res = {}
        self._remote_pending.clear()
        self.setHtml(f'<div style="color:#8a8a8a;">{_html.escape(msg or "")}</div>')

    def show_content(
        self,
        html_str: str,
        text: str = '',
        attachments: Optional[list] = None,
        base_url: Optional[str] = None,
    ):
        self._render_gen += 1
        self._res = {}
        self._remote_pending.clear()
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
                data = self._lookup_res(name)
                if data:
                    return self._to_scaled_image(data)
                url = name.toString() if isinstance(name, QUrl) else str(name)
                if url.startswith(('http://', 'https://')) and self._image_fetcher is not None:
                    if url not in self._remote_bad:
                        self._fetch_remote_async(url)
        except Exception:
            pass
        return super().loadResource(rtype, name)

    def _fetch_remote_async(self, url: str):
        if url in self._remote_pending:
            return
        self._remote_pending.add(url)
        gen = self._render_gen
        fetcher = self._image_fetcher

        def job():
            return url, fetcher(url)

        def done(result):
            self._remote_pending.discard(url)
            if gen != self._render_gen:
                return
            if isinstance(result, Exception):
                self._remote_bad.add(url)
                return
            try:
                _, data = result
            except Exception:
                data = b''
            if not data:
                self._remote_bad.add(url)
                return
            self._put_res(url, data)
            self._schedule_relayout()

        from src.touda import run_bg
        run_bg(job, self._bg_name, done, log_level=None)

    def _schedule_relayout(self):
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
        try:
            doc = self.document()
            vsb = self.verticalScrollBar()
            hsb = self.horizontalScrollBar()
            vpos = vsb.value() if vsb is not None else 0
            hpos = hsb.value() if hsb is not None else 0
            # QTextDocument 无 markDirty()；需 markContentsDirty + 重算文档宽度才会刷新图片占位框，防止异步图片重叠
            doc.markContentsDirty(0, max(doc.characterCount(), 0))
            vw = self.viewport().width()
            if vw > 0:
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

    def _to_scaled_image(self, data: bytes):
        img = QImage.fromData(data)
        if img.isNull():
            return None
        limit = max(self.viewport().width() - 28, 240)
        if img.width() > limit:
            img = img.scaledToWidth(limit, Qt.SmoothTransformation)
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
