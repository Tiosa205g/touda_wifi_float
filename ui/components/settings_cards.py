"""设置界面通用 Fluent 卡片与引导组件 — 自动适配浅/深主题"""

from typing import Optional

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (
    QAbstractItemView,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    Action,
    BodyLabel,
    CaptionLabel,
    CardWidget,
    FluentIcon as FIF,
    IconWidget,
    LineEdit,
    PillPushButton,
    PushButton,
    RoundMenu,
    SettingCard,
    StrongBodyLabel,
    SubtitleLabel,
    ToolButton,
    TransparentPushButton,
    setFont,
)

from src.fullscreen_monitor import (
    FULLSCREEN_HIDE_MODE_ALL,
    FULLSCREEN_HIDE_MODE_LIST,
    FULLSCREEN_HIDE_MODE_OFF,
    enumerate_running_window_apps,
    normalize_fullscreen_hide_apps,
    normalize_fullscreen_hide_mode,
    normalize_fullscreen_rule,
)

from ui.theme import (
    ACCENT_MODE_OPTIONS,
    ColorScheme,
    get_color_scheme,
    get_current_accent_mode,
    get_current_color_scheme_id,
    get_current_custom_accent,
    get_palette,
    get_system_accent_color,
    list_color_schemes,
    normalize_accent_mode,
    normalize_color_scheme,
    normalize_hex_color,
    parse_css_color,
    resolve_effective_accent,
)


def theme_palette() -> dict:
    """返回当前主题与配色方案下的语义色板，统一卡片、状态徽章与引导横幅配色"""
    return get_palette()


class ThemedCardWidget(CardWidget):
    """直接读取全局语义色板绘制背景与边框的 Fluent 卡片，解决原生 CardWidget 忽略 QSS 配色问题。"""

    def __init__(self, parent=None, radius: int = 10):
        super().__init__(parent)
        self._card_radius = radius
        self.setBorderRadius(radius)

    def paintEvent(self, event):
        p = theme_palette()
        bg = parse_css_color(p["card_bg"], fallback="#ffffff")
        bd = parse_css_color(p["card_border"], fallback="#d4e1f0")
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(bg)
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(rect, self._card_radius, self._card_radius)


class ThemedSettingCard(SettingCard):
    """直接读取全局语义色板绘制背景、边框与标题/说明文字颜色的标准 SettingCard。"""

    def __init__(self, icon, title: str, content: Optional[str] = None, parent=None):
        super().__init__(icon, title, content, parent)
        self.refresh_theme()

    def refresh_theme(self):
        p = theme_palette()
        self.titleLabel.setStyleSheet(f"color: {p['text']}; background: transparent;")
        self.contentLabel.setStyleSheet(f"color: {p['subtext']}; background: transparent;")
        self.update()

    def paintEvent(self, event):
        p = theme_palette()
        bg = parse_css_color(p["card_bg"], fallback="#ffffff")
        bd = parse_css_color(p["card_border"], fallback="#d4e1f0")
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(bg)
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(rect, 8, 8)


class StatusPill(QLabel):
    """圆角语义状态徽章（info / success / warning / muted）"""

    def __init__(self, text: str = "", kind: str = "info", parent=None):
        super().__init__(text, parent)
        self._kind = kind
        self.setAlignment(Qt.AlignCenter)
        self.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.setFixedHeight(24)
        self.refresh_theme()

    def set_state(self, text: str, kind: str = "info"):
        self._kind = kind
        self.setText(text)
        self.refresh_theme()
        self.adjustSize()
        self.updateGeometry()

    def refresh_theme(self):
        p = theme_palette()
        mapping = {
            "info": (p["accent"], p["accent_bg"], p["accent_border"]),
            "success": (p["success_fg"], p["success_bg"], p["success_border"]),
            "warning": (p["warning_fg"], p["warning_bg"], p["warning_border"]),
            "error": (p["error_fg"], p["error_bg"], p["error_border"]),
            "muted": (p["muted_fg"], p["muted_bg"], p["surface_border"]),
        }
        fg, bg, bd = mapping.get(self._kind, mapping["info"])
        self.setStyleSheet(
            f"QLabel {{ color: {fg}; background: {bg}; border: 1px solid {bd}; "
            f"border-radius: 12px; padding: 2px 10px; font-size: 12px; font-weight: 600; }}"
        )


class PageHeader(QWidget):
    """设置页面统一顶部标题区：主标题 + 简短副标题 + 可选右侧扩展区"""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 4)
        root.setSpacing(12)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(3)

        self.titleLabel = SubtitleLabel(title, self)
        left.addWidget(self.titleLabel)

        self.subtitleLabel = CaptionLabel(subtitle, self)
        self.subtitleLabel.setWordWrap(True)
        left.addWidget(self.subtitleLabel)
        if not subtitle:
            self.subtitleLabel.hide()

        root.addLayout(left, 1)

        self.rightLayout = QHBoxLayout()
        self.rightLayout.setContentsMargins(0, 0, 0, 0)
        self.rightLayout.setSpacing(8)
        root.addLayout(self.rightLayout)

        self.refresh_theme()

    def add_right_widget(self, widget: QWidget):
        self.rightLayout.addWidget(widget)

    def refresh_theme(self):
        p = theme_palette()
        self.subtitleLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))


class GuideBanner(ThemedCardWidget):
    """页面顶部轻量引导横幅（带图标、说明文案、可选操作按钮）"""

    actionClicked = Signal()

    def __init__(
        self,
        title: str,
        content: str,
        icon=FIF.INFO,
        kind: str = "info",
        action_text: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self._kind = kind
        self._icon = icon

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)

        self.iconWidget = IconWidget(icon, self)
        self.iconWidget.setFixedSize(20, 20)
        layout.addWidget(self.iconWidget, 0, Qt.AlignTop)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        self.titleLabel = StrongBodyLabel(title, self)
        self.contentLabel = CaptionLabel(content, self)
        self.contentLabel.setWordWrap(True)
        text_col.addWidget(self.titleLabel)
        text_col.addWidget(self.contentLabel)
        layout.addLayout(text_col, 1)

        self.actionBtn = None
        if action_text:
            self.actionBtn = TransparentPushButton(action_text, self)
            self.actionBtn.clicked.connect(self.actionClicked.emit)
            layout.addWidget(self.actionBtn, 0, Qt.AlignVCenter)

        self.refresh_theme()

    def set_content(self, title: str, content: str, kind: Optional[str] = None):
        self.titleLabel.setText(title)
        self.contentLabel.setText(content)
        if kind is not None:
            self._kind = kind
            self.refresh_theme()

    def _semantic_colors(self) -> tuple[str, str, str]:
        p = theme_palette()
        if self._kind == "warning":
            return str(p["warning_bg"]), str(p["warning_border"]), str(p["warning_fg"])
        if self._kind == "success":
            return str(p["success_bg"]), str(p["success_border"]), str(p["success_fg"])
        return str(p["accent_bg"]), str(p["accent_border"]), str(p["accent"])

    def paintEvent(self, event):
        bg_s, bd_s, _fg = self._semantic_colors()
        bg = parse_css_color(bg_s, fallback="#e8f2fc")
        bd = parse_css_color(bd_s, fallback="#93c5fd")
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = self.rect().adjusted(1, 1, -1, -1)
        painter.setBrush(bg)
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(rect, 10, 10)

    def refresh_theme(self):
        p = theme_palette()
        bg, bd, fg = self._semantic_colors()
        self.setStyleSheet(
            f"GuideBanner {{ background: {bg}; border: 1px solid {bd}; border-radius: 10px; }}"
        )
        self.titleLabel.setStyleSheet(f"color: {fg}; background: transparent;")
        self.contentLabel.setTextColor(QColor(p["text"]), QColor(p["text"]))
        self.update()


class FormFieldRow(QWidget):
    """表单内对齐的“标签 + 控件 + 可选后缀”行，用于 CardWidget 内部"""

    def __init__(
        self,
        label: str,
        field: QWidget,
        label_width: int = 96,
        hint: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)

        self.labelWidget = BodyLabel(label, self)
        self.labelWidget.setFixedWidth(label_width)
        row.addWidget(self.labelWidget)
        if field.sizePolicy().horizontalPolicy() == QSizePolicy.Fixed or field.maximumWidth() < 16777215:
            row.addWidget(field)
            row.addStretch(1)
        else:
            row.addWidget(field, 1)
        outer.addLayout(row)

        self.hintLabel = None
        if hint:
            hint_row = QHBoxLayout()
            hint_row.setContentsMargins(label_width + 12, 0, 0, 0)
            self.hintLabel = CaptionLabel(hint, self)
            self.hintLabel.setWordWrap(True)
            hint_row.addWidget(self.hintLabel, 1)
            outer.addLayout(hint_row)

    def refresh_theme(self):
        if self.hintLabel is not None:
            p = theme_palette()
            self.hintLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))


class CollapsibleTipCard(ThemedCardWidget):
    """可展开的新手提示/教程卡片，默认收起或按需展开"""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        subtitle: str,
        steps: list[str],
        expanded: bool = False,
        icon=FIF.HELP,
        parent=None,
    ):
        super().__init__(parent)
        self._expanded = expanded

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        header = QWidget(self)
        header.setStyleSheet("background: transparent;")
        header.setCursor(Qt.PointingHandCursor)
        hl = QHBoxLayout(header)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(12)

        ic = IconWidget(icon, header)
        ic.setFixedSize(18, 18)
        hl.addWidget(ic)

        tc = QVBoxLayout()
        tc.setContentsMargins(0, 0, 0, 0)
        tc.setSpacing(2)
        self.titleLabel = StrongBodyLabel(title, header)
        self.subLabel = CaptionLabel(subtitle, header)
        self.subLabel.setWordWrap(True)
        tc.addWidget(self.titleLabel)
        tc.addWidget(self.subLabel)
        hl.addLayout(tc, 1)

        self.toggleBtn = ToolButton(
            FIF.CARE_UP_SOLID if expanded else FIF.CARE_DOWN_SOLID, header
        )
        self.toggleBtn.setFixedSize(28, 28)
        self.toggleBtn.clicked.connect(self.toggle)
        hl.addWidget(self.toggleBtn)
        header.mousePressEvent = lambda _e: self.toggle()
        root.addWidget(header)

        self.bodyWidget = QWidget(self)
        self.bodyWidget.setObjectName("tipCardBody")
        bl = QVBoxLayout(self.bodyWidget)
        bl.setContentsMargins(12, 10, 12, 10)
        bl.setSpacing(6)
        self._stepLabels: list[CaptionLabel] = []
        for idx, text in enumerate(steps, 1):
            lbl = CaptionLabel(f"{idx}. {text}", self.bodyWidget)
            lbl.setWordWrap(True)
            bl.addWidget(lbl)
            self._stepLabels.append(lbl)
        self.bodyWidget.setVisible(expanded)
        root.addWidget(self.bodyWidget)

        self.refresh_theme()

    def toggle(self):
        self._expanded = not self._expanded
        self.bodyWidget.setVisible(self._expanded)
        self.toggleBtn.setIcon(
            FIF.CARE_UP_SOLID if self._expanded else FIF.CARE_DOWN_SOLID
        )
        self.bodyWidget.updateGeometry()
        if self.layout() is not None:
            self.layout().activate()
        self.updateGeometry()
        self.toggled.emit(self._expanded)

    def set_expanded(self, expanded: bool):
        if self._expanded != expanded:
            self.toggle()

    def refresh_theme(self):
        p = theme_palette()
        self.subLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))
        self.bodyWidget.setStyleSheet(
            f"#tipCardBody {{ background: {p['surface_alt']}; "
            f"border: 1px solid {p['surface_border']}; border-radius: 8px; }}"
        )
        for lbl in self._stepLabels:
            lbl.setTextColor(QColor(p["text"]), QColor(p["text"]))


def make_setting_card(
    icon,
    title: str,
    description: str,
    *right_widgets: QWidget,
    parent=None,
    height: int = 72,
) -> SettingCard:
    """创建带图标、标题、说明与右侧控件的标准 Fluent SettingCard"""
    card = ThemedSettingCard(icon, title, description, parent)
    card.setFixedHeight(height)
    setFont(card.titleLabel, 14, QFont.Weight.DemiBold)
    for idx, w in enumerate(right_widgets):
        card.hBoxLayout.addWidget(w, 0, Qt.AlignRight)
        if idx < len(right_widgets) - 1:
            card.hBoxLayout.addSpacing(8)
    card.hBoxLayout.addSpacing(16)
    return card


class _ColorSwatchDot(QWidget):
    """双色圆点预览控件（左半浅色主色 + 右半深色主色 + 柔光描边）"""

    def __init__(self, scheme: ColorScheme, parent=None):
        super().__init__(parent)
        self._scheme = scheme
        self.setFixedSize(22, 22)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect().adjusted(2, 2, -2, -2)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(self._scheme.swatch_light))
        painter.drawPie(r, 90 * 16, 180 * 16)
        painter.setBrush(QColor(self._scheme.swatch_dark))
        painter.drawPie(r, -90 * 16, 180 * 16)
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 160), 1.2))
        painter.drawEllipse(r)


class _ColorSchemeItem(QWidget):
    """单个可点击主题配色色卡"""

    clicked = Signal(str)

    def __init__(self, scheme: ColorScheme, parent=None):
        super().__init__(parent)
        self.scheme = scheme
        self._selected = False
        self._hovered = False
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setObjectName(f"colorSchemeItem_{scheme.id}")
        self.setToolTip(f"{scheme.name}：{scheme.description}")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(8)

        self.dot = _ColorSwatchDot(scheme, self)
        lay.addWidget(self.dot, 0, Qt.AlignVCenter)

        self.nameLabel = BodyLabel(scheme.name, self)
        setFont(self.nameLabel, 13, QFont.Weight.DemiBold)
        lay.addWidget(self.nameLabel, 1)

        self.checkLabel = CaptionLabel("✓", self)
        self.checkLabel.setFixedWidth(14)
        self.checkLabel.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.checkLabel, 0, Qt.AlignVCenter)

        self.refresh_theme()

    def set_selected(self, selected: bool):
        flag = bool(selected)
        if self._selected != flag:
            self._selected = flag
            self.refresh_theme()

    def enterEvent(self, event):
        self._hovered = True
        self.refresh_theme()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self.refresh_theme()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.scheme.id)
            event.accept()
            return
        super().mousePressEvent(event)

    def refresh_theme(self):
        p = theme_palette()
        swatch = self.scheme.swatch_dark if p["dark"] else self.scheme.swatch_light
        if self._selected:
            bg = p["accent_bg"]
            bd = swatch
            bd_w = 2
            fg = swatch
            self.checkLabel.setVisible(True)
        elif self._hovered:
            bg = p["list_hover"]
            bd = p["accent_border"]
            bd_w = 1
            fg = p["text"]
            self.checkLabel.setVisible(False)
        else:
            bg = p["surface_alt"]
            bd = p["surface_border"]
            bd_w = 1
            fg = p["text"]
            self.checkLabel.setVisible(False)

        self.setStyleSheet(
            f"#{self.objectName()} {{ background: {bg}; border: {bd_w}px solid {bd}; border-radius: 10px; }}"
        )
        self.nameLabel.setStyleSheet(f"color: {fg}; background: transparent;")
        self.checkLabel.setStyleSheet(f"color: {swatch}; font-weight: bold; background: transparent;")


class ColorSchemePicker(ThemedCardWidget):
    """4×2 可视化主题配色方案选择器卡片"""

    schemeSelected = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._current_id = get_current_color_scheme_id()
        self._items: dict[str, _ColorSchemeItem] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(10)

        ic = IconWidget(FIF.PALETTE, self)
        ic.setFixedSize(18, 18)
        head.addWidget(ic, 0, Qt.AlignVCenter)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)
        self.titleLabel = StrongBodyLabel("主题配色方案", self)
        setFont(self.titleLabel, 14, QFont.Weight.DemiBold)
        self.descLabel = CaptionLabel("", self)
        self.descLabel.setWordWrap(True)
        title_col.addWidget(self.titleLabel)
        title_col.addWidget(self.descLabel)
        head.addLayout(title_col, 1)

        self.currentPill = StatusPill("", "info", self)
        head.addWidget(self.currentPill, 0, Qt.AlignVCenter)
        root.addLayout(head)

        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(10)
        for idx, scheme in enumerate(list_color_schemes()):
            item = _ColorSchemeItem(scheme, self)
            item.clicked.connect(self._on_item_clicked)
            self._items[scheme.id] = item
            grid.addWidget(item, idx // 4, idx % 4)
        root.addLayout(grid)

        self.set_current_scheme(self._current_id, emit=False)
        self.refresh_theme()
        self._sync_card_height()

    def _sync_card_height(self):
        """显式同步卡片高度，避免被 SettingCardGroup 的 ExpandLayout 按初始 30px 裁切。"""
        lay = self.layout()
        if lay is not None:
            lay.activate()
        target_h = max(164, self.sizeHint().height())
        if self.height() != target_h or self.minimumHeight() != target_h:
            self.setFixedHeight(target_h)
            parent = self.parentWidget()
            if parent is not None and hasattr(parent, "adjustSize"):
                try:
                    parent.adjustSize()
                    parent.updateGeometry()
                except Exception:
                    pass

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_card_height()

    def _on_item_clicked(self, scheme_id: str):
        norm = normalize_color_scheme(scheme_id)
        if norm != self._current_id:
            self.set_current_scheme(norm, emit=True)

    def current_scheme(self) -> str:
        return self._current_id

    def set_current_scheme(self, scheme_id: str, *, emit: bool = False):
        norm = normalize_color_scheme(scheme_id)
        self._current_id = norm
        for sid, item in self._items.items():
            item.set_selected(sid == norm)
        scheme = get_color_scheme(norm)
        self.descLabel.setText(f"当前：{scheme.name} — {scheme.description}")
        self.currentPill.set_state(scheme.name, "info")
        self._sync_card_height()
        if emit:
            self.schemeSelected.emit(norm)

    def refresh_theme(self):
        p = theme_palette()
        self.descLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))
        self.currentPill.refresh_theme()
        for item in self._items.values():
            item.refresh_theme()


class AccentSwatchDot(QWidget):
    """通用单色/双色强调色圆点预览控件（用于强调色卡片与引导页）。"""

    def __init__(self, light_hex: str = "#0067c0", dark_hex: Optional[str] = None, size: int = 22, parent=None):
        super().__init__(parent)
        self._light_hex = normalize_hex_color(light_hex)
        self._dark_hex = normalize_hex_color(dark_hex) if dark_hex else self._light_hex
        self.setFixedSize(size, size)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

    def set_colors(self, light_hex: str, dark_hex: Optional[str] = None):
        self._light_hex = normalize_hex_color(light_hex)
        self._dark_hex = normalize_hex_color(dark_hex) if dark_hex else self._light_hex
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect().adjusted(2, 2, -2, -2)
        painter.setPen(Qt.NoPen)
        c_light = QColor(self._light_hex)
        c_dark = QColor(self._dark_hex)
        if c_light != c_dark:
            painter.setBrush(c_light)
            painter.drawPie(r, 90 * 16, 180 * 16)
            painter.setBrush(c_dark)
            painter.drawPie(r, -90 * 16, 180 * 16)
        else:
            painter.setBrush(c_light)
            painter.drawEllipse(r)
        painter.setBrush(Qt.NoBrush)
        p = theme_palette()
        rim = QColor(255, 255, 255, 175) if p["dark"] else QColor(15, 23, 42, 70)
        painter.setPen(QPen(rim, 1.2))
        painter.drawEllipse(r)


class AccentColorCard(ThemedCardWidget):
    """独立强调色覆盖卡片：支持跟随配色默认 / 跟随系统 / 自定义取色。"""

    accentChanged = Signal(str, str)  # (accent_mode, custom_accent_hex)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._accent_mode = get_current_accent_mode()
        self._custom_accent = get_current_custom_accent()

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(10)

        ic = IconWidget(FIF.BRUSH, self)
        ic.setFixedSize(18, 18)
        head.addWidget(ic, 0, Qt.AlignVCenter)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)
        self.titleLabel = StrongBodyLabel("强调色", self)
        setFont(self.titleLabel, 14, QFont.Weight.DemiBold)
        self.descLabel = CaptionLabel("", self)
        self.descLabel.setWordWrap(True)
        title_col.addWidget(self.titleLabel)
        title_col.addWidget(self.descLabel)
        head.addLayout(title_col, 1)

        self.statusPill = StatusPill("", "info", self)
        head.addWidget(self.statusPill, 0, Qt.AlignVCenter)
        root.addLayout(head)

        ctrl = QHBoxLayout()
        ctrl.setContentsMargins(0, 2, 0, 0)
        ctrl.setSpacing(8)

        self._modeButtons: dict[str, PillPushButton] = {}
        short_labels = {
            "scheme": "跟随配色默认",
            "system": "跟随系统",
            "custom": "自定义",
        }
        for m_id, _full in ACCENT_MODE_OPTIONS:
            btn = PillPushButton(short_labels.get(m_id, _full), self)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _c=False, mode=m_id: self._on_mode_clicked(mode))
            ctrl.addWidget(btn)
            self._modeButtons[m_id] = btn

        ctrl.addStretch(1)

        self.swatchPreview = AccentSwatchDot(size=24, parent=self)
        ctrl.addWidget(self.swatchPreview, 0, Qt.AlignVCenter)

        self.hexLabel = CaptionLabel("", self)
        hex_font = QFont("Consolas")
        hex_font.setPointSize(10)
        self.hexLabel.setFont(hex_font)
        ctrl.addWidget(self.hexLabel, 0, Qt.AlignVCenter)

        self.btnPickColor = PushButton(FIF.PALETTE, "选择颜色", self)
        self.btnPickColor.clicked.connect(self._on_pick_color)
        ctrl.addWidget(self.btnPickColor, 0, Qt.AlignVCenter)
        root.addLayout(ctrl)

        self.set_accent_state(self._accent_mode, self._custom_accent, emit=False)
        self.refresh_theme()
        self._sync_card_height()

    def _sync_card_height(self):
        lay = self.layout()
        if lay is not None:
            lay.activate()
        target_h = max(112, self.sizeHint().height())
        if self.height() != target_h or self.minimumHeight() != target_h:
            self.setFixedHeight(target_h)
            parent = self.parentWidget()
            if parent is not None and hasattr(parent, "adjustSize"):
                try:
                    parent.adjustSize()
                    parent.updateGeometry()
                except Exception:
                    pass

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_card_height()

    def current_accent_mode(self) -> str:
        return self._accent_mode

    def current_custom_accent(self) -> str:
        return self._custom_accent

    def _on_mode_clicked(self, mode: str):
        norm = normalize_accent_mode(mode)
        if norm != self._accent_mode:
            self.set_accent_state(norm, self._custom_accent, emit=True)
        else:
            # 保持单选选中态不被二次点击取消
            self._sync_mode_buttons()

    def _on_pick_color(self):
        from ui.components.frameless_dialog import pick_accent_color

        init_hex = (
            self._custom_accent
            if self._accent_mode == "custom"
            else resolve_effective_accent()["base_hex"]
        )
        chosen = pick_accent_color(init_hex, parent=self.window(), title="选择自定义强调色")
        if chosen:
            self.set_accent_state("custom", chosen, emit=True)

    def _sync_mode_buttons(self):
        for m_id, btn in self._modeButtons.items():
            btn.blockSignals(True)
            btn.setChecked(m_id == self._accent_mode)
            btn.blockSignals(False)

    def set_accent_state(
        self,
        accent_mode: str,
        custom_accent: Optional[str] = None,
        *,
        emit: bool = False,
    ):
        self._accent_mode = normalize_accent_mode(accent_mode)
        if custom_accent is not None:
            self._custom_accent = normalize_hex_color(custom_accent, fallback=self._custom_accent)
        self._sync_mode_buttons()
        self.refresh_theme()
        self._sync_card_height()
        if emit:
            self.accentChanged.emit(self._accent_mode, self._custom_accent)

    def refresh_theme(self):
        p = theme_palette()
        eff = resolve_effective_accent(
            dark=bool(p["dark"]),
            accent_mode=self._accent_mode,
            custom_accent=self._custom_accent,
        )
        self.swatchPreview.set_colors(eff["swatch_light"], eff["swatch_dark"])
        self.hexLabel.setText(eff["base_hex"].upper())
        self.hexLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))
        self.descLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))

        scheme = get_color_scheme()
        if self._accent_mode == "system":
            sys_hex = get_system_accent_color().upper()
            self.descLabel.setText(
                f"已覆盖为 Windows 系统强调色（{sys_hex}），切换预置配色时仍保持生效"
            )
            self.statusPill.set_state("系统覆盖", "info")
        elif self._accent_mode == "custom":
            self.descLabel.setText(
                f"已覆盖为自定义强调色（{self._custom_accent.upper()}），明暗模式自动适配对比度"
            )
            self.statusPill.set_state("自定义覆盖", "info")
        else:
            self.descLabel.setText(
                f"跟随当前预置配色「{scheme.name}」默认强调色，也可自由覆盖按钮与高亮色"
            )
            self.statusPill.set_state("跟随配色", "muted")
        self.statusPill.refresh_theme()


class FullscreenHideListCard(ThemedCardWidget):
    """指定全屏隐藏窗口规则管理卡片：支持手动输入、选择当前运行窗口、双击/Delete 移除与清空。"""

    appsChanged = Signal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._mode = FULLSCREEN_HIDE_MODE_LIST
        self._apps: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(10)

        ic = IconWidget(FIF.APPLICATION, self)
        ic.setFixedSize(18, 18)
        head.addWidget(ic, 0, Qt.AlignVCenter)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)
        self.titleLabel = StrongBodyLabel("指定全屏隐藏窗口", self)
        setFont(self.titleLabel, 14, QFont.Weight.DemiBold)
        self.descLabel = CaptionLabel("", self)
        self.descLabel.setWordWrap(True)
        title_col.addWidget(self.titleLabel)
        title_col.addWidget(self.descLabel)
        head.addLayout(title_col, 1)

        self.statusPill = StatusPill("", "muted", self)
        head.addWidget(self.statusPill, 0, Qt.AlignVCenter)
        root.addLayout(head)

        add_row = QHBoxLayout()
        add_row.setContentsMargins(0, 0, 0, 0)
        add_row.setSpacing(8)
        self.editApp = LineEdit(self)
        self.editApp.setPlaceholderText("输入进程名，如 chrome.exe 或 YuanShen.exe")
        self.editApp.setClearButtonEnabled(True)
        self.editApp.returnPressed.connect(self._on_add_clicked)
        self.btnAdd = PushButton(FIF.ADD, "添加", self)
        self.btnAdd.clicked.connect(self._on_add_clicked)
        self.btnPickWindow = PushButton(FIF.APPLICATION, "选择窗口", self)
        self.btnPickWindow.clicked.connect(self._open_window_picker)
        add_row.addWidget(self.editApp, 1)
        add_row.addWidget(self.btnAdd)
        add_row.addWidget(self.btnPickWindow)
        root.addLayout(add_row)

        self.appList = QListWidget(self)
        self.appList.setSelectionMode(QAbstractItemView.SingleSelection)
        self.appList.setFixedHeight(128)
        self.appList.itemSelectionChanged.connect(self._sync_action_buttons)
        self.appList.itemDoubleClicked.connect(lambda _item: self.remove_selected())
        self.appList.installEventFilter(self)
        root.addWidget(self.appList)

        foot = QHBoxLayout()
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(8)
        self.hintLabel = CaptionLabel(
            "在全屏窗口中右键悬浮球，也可一键将该窗口加入此列表",
            self,
        )
        self.hintLabel.setWordWrap(True)
        foot.addWidget(self.hintLabel, 1)
        self.btnRemove = PushButton(FIF.DELETE, "移除选中", self)
        self.btnRemove.clicked.connect(self.remove_selected)
        self.btnClear = TransparentPushButton(FIF.DELETE, "清空", self)
        self.btnClear.clicked.connect(self.clear_all)
        foot.addWidget(self.btnRemove)
        foot.addWidget(self.btnClear)
        root.addLayout(foot)

        self.set_state(self._mode, self._apps)
        self.refresh_theme()
        self._sync_card_height()

    def eventFilter(self, obj, event):
        app_list = getattr(self, "appList", None)
        if app_list is not None and obj is app_list and event.type() == QEvent.Type.KeyPress:
            if event.key() in (Qt.Key_Delete, Qt.Key_Backspace):
                self.remove_selected()
                return True
        return super().eventFilter(obj, event)

    def _sync_card_height(self):
        lay = self.layout()
        if lay is not None:
            lay.activate()
        target_h = max(248, self.sizeHint().height())
        if self.height() != target_h or self.minimumHeight() != target_h:
            self.setFixedHeight(target_h)
            parent = self.parentWidget()
            if parent is not None and hasattr(parent, "adjustSize"):
                try:
                    parent.adjustSize()
                    parent.updateGeometry()
                except Exception:
                    pass

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_card_height()

    def _sync_action_buttons(self):
        has_sel = self.appList.currentRow() >= 0 and len(self._apps) > 0
        self.btnRemove.setEnabled(has_sel)
        self.btnClear.setEnabled(len(self._apps) > 0)

    def _render_list(self, select_rule: Optional[str] = None):
        self.appList.clear()
        for idx, rule in enumerate(self._apps):
            item = QListWidgetItem(rule)
            item.setData(Qt.UserRole, rule)
            self.appList.addItem(item)
            if select_rule is not None and rule == select_rule:
                self.appList.setCurrentRow(idx)
        self._sync_action_buttons()

    def _sync_status(self):
        count = len(self._apps)
        if self._mode == FULLSCREEN_HIDE_MODE_ALL:
            self.descLabel.setText(
                "当前为「隐藏所有全屏窗口」模式，以下列表暂不单独限制，切换回指定模式后生效"
            )
            self.statusPill.set_state("全局生效", "success")
        elif self._mode == FULLSCREEN_HIDE_MODE_OFF:
            self.descLabel.setText(
                "当前已关闭全屏自动隐藏，你仍可提前编辑列表，开启后自动按此列表生效"
            )
            self.statusPill.set_state("已关闭", "muted")
        else:
            self.descLabel.setText(
                "仅当下列进程或窗口类处于全屏状态时自动隐藏悬浮球（支持 class:窗口类名）"
            )
            self.statusPill.set_state(
                f"已配置 {count} 项",
                "info" if count > 0 else "muted",
            )
        self.statusPill.refresh_theme()

    def set_state(self, mode: str, apps):
        self._mode = normalize_fullscreen_hide_mode(mode)
        self._apps = normalize_fullscreen_hide_apps(apps)
        self._render_list()
        self._sync_status()
        self._sync_card_height()

    def apps(self) -> list[str]:
        return list(self._apps)

    def add_rule(self, raw: str) -> tuple[bool, str]:
        rule = normalize_fullscreen_rule(raw)
        if not rule:
            return False, "请输入有效的进程名或 class:窗口类名"
        if rule in self._apps:
            self._render_list(select_rule=rule)
            return False, f"「{rule}」已在列表中"
        self._apps.append(rule)
        self._render_list(select_rule=rule)
        self._sync_status()
        self.appsChanged.emit(list(self._apps))
        return True, rule

    def _on_add_clicked(self):
        ok, _msg = self.add_rule(self.editApp.text())
        if ok:
            self.editApp.clear()

    def _open_window_picker(self):
        menu = RoundMenu(parent=self)
        running = enumerate_running_window_apps()
        existing = set(self._apps)
        if not running:
            empty_act = Action("（未检测到其他运行窗口）", parent=menu)
            empty_act.setEnabled(False)
            menu.addAction(empty_act)
        else:
            for app_info in running:
                title_part = app_info.title.strip()
                if len(title_part) > 28:
                    title_part = title_part[:27] + "…"
                label = (
                    f"{app_info.process_name} — {title_part}"
                    if title_part
                    else app_info.process_name
                )
                already = app_info.rule_key in existing
                if already:
                    label = f"✓ {label}"
                act = Action(
                    label,
                    parent=menu,
                    triggered=lambda _c=False, rk=app_info.rule_key: self.add_rule(rk),
                )
                act.setEnabled(not already)
                menu.addAction(act)
        pos = self.btnPickWindow.mapToGlobal(self.btnPickWindow.rect().bottomLeft())
        menu.closedSignal.connect(menu.deleteLater)
        menu.exec(pos)

    def remove_selected(self) -> Optional[str]:
        item = self.appList.currentItem()
        if item is None:
            return None
        rule = str(item.data(Qt.UserRole) or item.text()).strip()
        if rule not in self._apps:
            return None
        self._apps = [a for a in self._apps if a != rule]
        self._render_list()
        self._sync_status()
        self.appsChanged.emit(list(self._apps))
        return rule

    def clear_all(self) -> int:
        count = len(self._apps)
        if count == 0:
            return 0
        self._apps = []
        self._render_list()
        self._sync_status()
        self.appsChanged.emit([])
        return count

    def refresh_theme(self):
        p = theme_palette()
        self.descLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))
        self.hintLabel.setTextColor(QColor(p["subtext"]), QColor(p["subtext"]))
        self.appList.setStyleSheet(
            f"QListWidget {{ background: {p['list_bg']}; border: 1px solid {p['list_border']}; "
            f"border-radius: 8px; outline: none; padding: 4px; }}"
            f"QListWidget::item {{ padding: 6px 10px; border-radius: 6px; color: {p['text']}; }}"
            f"QListWidget::item:hover {{ background: {p['list_hover']}; color: {p['text']}; }}"
            f"QListWidget::item:selected {{ background: {p['list_sel']}; color: {p['accent']}; font-weight: 600; }}"
        )
        self._sync_status()
