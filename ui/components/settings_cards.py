"""设置界面通用 Fluent 卡片与引导组件 — 自动适配浅/深主题"""

from typing import Optional

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    FluentIcon as FIF,
    IconWidget,
    SettingCard,
    StrongBodyLabel,
    SubtitleLabel,
    ToolButton,
    TransparentPushButton,
    isDarkTheme,
    setFont,
)


def theme_palette() -> dict:
    """返回当前主题下的辅助语义色板，统一卡片、状态徽章与引导横幅配色"""
    dark = isDarkTheme()
    if dark:
        return {
            "dark": True,
            "page_bg": "#202020",
            "surface": "rgba(255, 255, 255, 0.05)",
            "surface_border": "rgba(255, 255, 255, 0.09)",
            "surface_alt": "rgba(255, 255, 255, 0.03)",
            "text": "#f3f3f3",
            "subtext": "#b0b0b0",
            "accent": "#60cdff",
            "accent_bg": "rgba(96, 205, 255, 0.14)",
            "accent_border": "rgba(96, 205, 255, 0.32)",
            "success_fg": "#6ccb5f",
            "success_bg": "rgba(108, 203, 95, 0.14)",
            "success_border": "rgba(108, 203, 95, 0.32)",
            "warning_fg": "#fce100",
            "warning_bg": "rgba(252, 225, 0, 0.12)",
            "warning_border": "rgba(252, 225, 0, 0.30)",
            "muted_fg": "#9e9e9e",
            "muted_bg": "rgba(255, 255, 255, 0.07)",
            "error_fg": "#ff7875",
            "list_bg": "rgba(255, 255, 255, 0.04)",
            "list_border": "rgba(255, 255, 255, 0.09)",
            "list_hover": "rgba(255, 255, 255, 0.08)",
            "list_sel": "rgba(96, 205, 255, 0.22)",
        }
    return {
        "dark": False,
        "page_bg": "#f3f6fb",
        "surface": "rgba(255, 255, 255, 0.85)",
        "surface_border": "rgba(0, 0, 0, 0.08)",
        "surface_alt": "rgba(0, 0, 0, 0.025)",
        "text": "#1a1a1a",
        "subtext": "#5c6470",
        "accent": "#0067c0",
        "accent_bg": "rgba(0, 103, 192, 0.09)",
        "accent_border": "rgba(0, 103, 192, 0.24)",
        "success_fg": "#0f7b0f",
        "success_bg": "rgba(15, 123, 15, 0.10)",
        "success_border": "rgba(15, 123, 15, 0.25)",
        "warning_fg": "#9d5d00",
        "warning_bg": "rgba(247, 178, 0, 0.14)",
        "warning_border": "rgba(218, 140, 0, 0.30)",
        "muted_fg": "#6b7280",
        "muted_bg": "rgba(0, 0, 0, 0.055)",
        "error_fg": "#c42b1c",
        "list_bg": "#ffffff",
        "list_border": "rgba(0, 0, 0, 0.08)",
        "list_hover": "rgba(0, 103, 192, 0.07)",
        "list_sel": "rgba(0, 103, 192, 0.14)",
    }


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

    def refresh_theme(self):
        p = theme_palette()
        mapping = {
            "info": (p["accent"], p["accent_bg"], p["accent_border"]),
            "success": (p["success_fg"], p["success_bg"], p["success_border"]),
            "warning": (p["warning_fg"], p["warning_bg"], p["warning_border"]),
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


class GuideBanner(CardWidget):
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

    def refresh_theme(self):
        p = theme_palette()
        if self._kind == "warning":
            bg, bd, fg = p["warning_bg"], p["warning_border"], p["warning_fg"]
        elif self._kind == "success":
            bg, bd, fg = p["success_bg"], p["success_border"], p["success_fg"]
        else:
            bg, bd, fg = p["accent_bg"], p["accent_border"], p["accent"]

        self.setStyleSheet(
            f"GuideBanner {{ background: {bg}; border: 1px solid {bd}; border-radius: 10px; }}"
        )
        self.titleLabel.setStyleSheet(f"color: {fg}; background: transparent;")
        self.contentLabel.setTextColor(QColor(p["text"]), QColor(p["text"]))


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


class CollapsibleTipCard(CardWidget):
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
    card = SettingCard(icon, title, description, parent)
    card.setFixedHeight(height)
    setFont(card.titleLabel, 14, QFont.Weight.DemiBold)
    for idx, w in enumerate(right_widgets):
        card.hBoxLayout.addWidget(w, 0, Qt.AlignRight)
        if idx < len(right_widgets) - 1:
            card.hBoxLayout.addSpacing(8)
    card.hBoxLayout.addSpacing(16)
    return card
