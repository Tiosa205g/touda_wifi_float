"""汕大助手统一 Fluent 面板窗口（左侧导航栏 + 非模态单实例）。"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    FluentIcon as FIF,
    isDarkTheme,
)

from ui.components.frameless_dialog import FramelessDialog, _theme_colors
from . import config_store
from .mail_module import MailPageWidget
from .oa_module import OAPageWidget
from .power_module import PowerPageWidget
from .service_module import ServicePageWidget
from .settings_module import AssistantSettingsPage


class _NavButton(QPushButton):
    """左侧边栏单模块导航按钮（支持动态未读/状态角标文本）。"""

    def __init__(self, key: str, icon, label: str, parent=None):
        super().__init__(parent)
        self.nav_key = key
        self._base_label = label
        self._badge = ""
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(38)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        try:
            self.setIcon(icon.icon())
        except Exception:
            pass
        self._refresh_text()

    def set_badge(self, badge: str):
        text = str(badge or "").strip()
        if text != self._badge:
            self._badge = text
            self._refresh_text()

    def _refresh_text(self):
        if self._badge:
            self.setText(f"  {self._base_label}  ({self._badge})")
        else:
            self.setText(f"  {self._base_label}")


class StuAssistantWindow(FramelessDialog):
    """汕大助手统一非模态单实例窗口（左侧导航栏 + OA/邮箱/服务号/水电/设置）。"""

    _NAV_ITEMS = (
        ("oa", FIF.MEGAPHONE, "OA 通知"),
        ("mail", FIF.MAIL, "校园邮箱"),
        ("service", FIF.APPLICATION, "服务号"),
        ("power", FIF.CALORIES, "水电系统"),
    )

    def __init__(self, plugin, initial_module: str = "oa", parent=None):
        super().__init__(parent, resizable=True)
        self.plugin = plugin
        self._closed = False
        self._current_key = initial_module if initial_module in ("oa", "mail", "service", "power", "settings") else "oa"
        self._pages: dict[str, QWidget] = {}
        self._nav_buttons: dict[str, _NavButton] = {}

        self.setWindowTitle("汕大助手")
        self._title_label.setText("汕大助手 · 校园一站式工作台")

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        root_lay = QHBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(10)

        # ── 左侧导航栏 ──
        self._nav_frame = QFrame(root)
        self._nav_frame.setObjectName("stuAssistantNav")
        self._nav_frame.setFixedWidth(148)
        nav_lay = QVBoxLayout(self._nav_frame)
        nav_lay.setContentsMargins(8, 10, 8, 10)
        nav_lay.setSpacing(6)

        for key, icon, label in self._NAV_ITEMS:
            btn = _NavButton(key, icon, label, self._nav_frame)
            btn.clicked.connect(lambda _checked=False, k=key: self.switch_to_module(k))
            nav_lay.addWidget(btn)
            self._nav_buttons[key] = btn

        nav_lay.addStretch(1)

        self._nav_divider = QFrame(self._nav_frame)
        self._nav_divider.setFixedHeight(1)
        nav_lay.addWidget(self._nav_divider)

        btn_settings = _NavButton("settings", FIF.SETTING, "设置", self._nav_frame)
        btn_settings.clicked.connect(lambda _checked=False: self.switch_to_module("settings"))
        nav_lay.addWidget(btn_settings)
        self._nav_buttons["settings"] = btn_settings

        root_lay.addWidget(self._nav_frame, 0)

        # ── 右侧内容栈（按需懒加载模块页） ──
        self.stack = QStackedWidget(root)
        self.stack.setStyleSheet("background: transparent;")
        root_lay.addWidget(self.stack, 1)

        self.add_content(root, 1)
        self._apply_nav_theme()

        w, h = config_store.get_win_size("assistant", 1180, 740, min_w=980, min_h=600)
        self.fit_initial_size(w, h, min_w=980, min_h=600, parent=parent)
        self.disable_auto_default()

        self.refresh_badges()
        self.switch_to_module(self._current_key)

    def _apply_nav_theme(self):
        dark = isDarkTheme()
        _, text_c, sec_c, border = _theme_colors()
        if dark:
            nav_bg = "rgba(255, 255, 255, 0.04)"
            btn_hov = "rgba(255, 255, 255, 0.08)"
            btn_chk = "rgba(56, 189, 248, 0.20)"
            chk_fg = "#7dd3fc"
            div_c = "rgba(255, 255, 255, 0.10)"
        else:
            nav_bg = "rgba(15, 23, 42, 0.035)"
            btn_hov = "rgba(15, 23, 42, 0.065)"
            btn_chk = "rgba(0, 120, 212, 0.13)"
            chk_fg = "#0067c0"
            div_c = "rgba(15, 23, 42, 0.10)"

        self._nav_frame.setStyleSheet(
            f"#stuAssistantNav {{ background: {nav_bg}; border: 1px solid {border}; border-radius: 10px; }}"
        )
        self._nav_divider.setStyleSheet(f"background: {div_c}; border: none;")
        btn_ss = (
            f"QPushButton {{ text-align: left; padding: 0 10px; border: none; border-radius: 7px; "
            f"color: {text_c}; background: transparent; font-size: 13px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {btn_hov}; }}"
            f"QPushButton:checked {{ background: {btn_chk}; color: {chk_fg}; font-weight: 700; }}"
        )
        for btn in self._nav_buttons.values():
            btn.setStyleSheet(btn_ss)

    def _ensure_page(self, key: str) -> QWidget:
        if key in self._pages:
            return self._pages[key]
        if key == "oa":
            page = OAPageWidget(self.plugin, parent=self.stack)
        elif key == "mail":
            page = MailPageWidget(self.plugin, parent=self.stack)
        elif key == "service":
            page = ServicePageWidget(self.plugin, parent=self.stack)
        elif key == "power":
            page = PowerPageWidget(self.plugin, parent=self.stack)
        else:
            page = AssistantSettingsPage(self.plugin, parent=self.stack)
        self._pages[key] = page
        self.stack.addWidget(page)
        return page

    def switch_to_module(
        self,
        key: str,
        *,
        open_uid: Optional[str] = None,
        service_tab: Optional[str] = None,
    ):
        if key not in self._nav_buttons:
            key = "oa"
        self._current_key = key
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == key)

        page = self._ensure_page(key)
        self.stack.setCurrentWidget(page)

        if key == "mail" and open_uid and hasattr(page, "focus_and_open"):
            page.focus_and_open(open_uid=open_uid)
        elif key == "service" and service_tab and hasattr(page, "switch_to_tab"):
            page.switch_to_tab(service_tab)
            if hasattr(page, "on_activated"):
                page.on_activated()
        elif hasattr(page, "on_activated"):
            page.on_activated()

    def current_module(self) -> str:
        return self._current_key

    def get_page(self, key: str) -> Optional[QWidget]:
        return self._pages.get(key)

    def refresh_badges(self):
        oa_new = int(getattr(self.plugin, "_oa_new_count", 0) or 0)
        mail_unread = int(getattr(self.plugin, "_mail_unread", 0) or 0)
        power_summary = (getattr(self.plugin, "_power_cache", None) or {}).get("summary") or {}

        self._nav_buttons["oa"].set_badge(f"{oa_new}新" if oa_new > 0 else "")
        self._nav_buttons["mail"].set_badge(f"{mail_unread}" if mail_unread > 0 else "")

        unpaid = int(power_summary.get("unpaid_count") or 0)
        checks = int(power_summary.get("check_count") or 0)
        if unpaid > 0:
            self._nav_buttons["power"].set_badge(f"{unpaid}待缴")
        elif checks > 0:
            self._nav_buttons["power"].set_badge(f"{checks}待核对")
        else:
            self._nav_buttons["power"].set_badge("")

    def _persist_geometry(self):
        if not self._is_maximized:
            config_store.save_win_size("assistant", self.width(), self.height())

    def _mark_closed(self):
        if self._closed:
            return
        self._closed = True
        self._persist_geometry()
        for page in self._pages.values():
            fn = getattr(page, "dispose", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass

    def closeEvent(self, event):
        self._mark_closed()
        super().closeEvent(event)

    def reject(self):
        self._mark_closed()
        super().reject()

    def accept(self):
        self._mark_closed()
        super().accept()
