"""汕大助手统一 Fluent 面板窗口（左侧导航栏 + 非模态单实例）。"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontMetrics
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
    Action,
    FluentIcon as FIF,
    RoundMenu,
    isDarkTheme,
)

from src.memory_utils import schedule_memory_reclaim
from ui.components.frameless_dialog import FramelessDialog
from ui.theme import get_palette
from . import config_store
from .jw_module import JwPageWidget
from .mail_module import MailPageWidget
from .mystu_module import MystuPageWidget
from .oa_module import OAPageWidget
from .power_module import PowerPageWidget
from .service_module import ServicePageWidget
from .settings_module import AssistantSettingsPage


class _NavButton(QPushButton):
    """左侧边栏单模块导航按钮（支持动态未读/状态角标文本与明暗主题图标着色）。"""

    def __init__(self, key: str, icon, label: str, parent=None):
        super().__init__(parent)
        self.nav_key = key
        self._fluent_icon = icon
        self._base_label = label
        self._badge = ""
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.NoFocus)
        self.setFixedHeight(38)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.refresh_icon()
        self._refresh_text()

    def refresh_icon(self, color: str | QColor | None = None):
        if self._fluent_icon is None or not hasattr(self._fluent_icon, "icon"):
            return
        try:
            if color is not None:
                self.setIcon(self._fluent_icon.icon(color=QColor(color)))
            else:
                self.setIcon(self._fluent_icon.icon())
        except Exception:
            try:
                self.setIcon(self._fluent_icon.icon())
            except Exception:
                pass

    def set_badge(self, badge: str):
        text = str(badge or "").strip()
        if text != self._badge:
            self._badge = text
            self._refresh_text()

    def _refresh_text(self):
        if self._badge:
            self.setText(f" {self._base_label} ({self._badge})")
        else:
            self.setText(f" {self._base_label}")


class StuAssistantWindow(FramelessDialog):
    """汕大助手统一非模态单实例窗口（左侧导航栏 + OA/邮箱/服务号/水电/教务/设置）。"""

    _NAV_ITEMS = (
        ("oa", FIF.MEGAPHONE, "OA 通知"),
        ("mail", FIF.MAIL, "校园邮箱"),
        ("service", FIF.APPLICATION, "服务号"),
        ("power", FIF.CALORIES, "水电系统"),
        ("jw", FIF.EDUCATION, "教务系统"),
        ("mystu", FIF.BOOK_SHELF, "MYSTU"),
    )

    def __init__(
        self,
        plugin,
        initial_module: str | None = None,
        parent=None,
        *,
        open_uid: Optional[str] = None,
        service_tab: Optional[str] = None,
        jw_tab: Optional[str] = None,
        mystu_tab: Optional[str] = None,
        mystu_course: Optional[str] = None,
        defer_initial_activate: bool = False,
    ):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self._closed = False
        self._pending_initial_activation: Optional[tuple[str, dict]] = None
        init_key = initial_module if initial_module is not None else config_store.resolve_startup_module()
        self._current_key = init_key if init_key in (*config_store.VALID_MODULES, "settings") else config_store.DEFAULT_MODULE
        self._last_content_module: str | None = (
            self._current_key if self._current_key in config_store.VALID_MODULES else None
        )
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
        self._nav_frame.setFixedWidth(176)
        nav_lay = QVBoxLayout(self._nav_frame)
        nav_lay.setContentsMargins(8, 10, 8, 10)
        nav_lay.setSpacing(6)

        for key, icon, label in self._NAV_ITEMS:
            btn = _NavButton(key, icon, label, self._nav_frame)
            btn.clicked.connect(lambda _checked=False, k=key: self.switch_to_module(k))
            nav_lay.addWidget(btn)
            self._nav_buttons[key] = btn

        nav_lay.addStretch(1)

        # 当前账号指示与快捷切换入口（与主程序账号切换双向联动）
        self._account_raw_name = ""
        self._btn_account = QPushButton(self._nav_frame)
        self._btn_account.setObjectName("stuAssistantAccountBtn")
        self._btn_account.setCursor(Qt.PointingHandCursor)
        self._btn_account.setFocusPolicy(Qt.NoFocus)
        self._btn_account.setFixedHeight(34)
        self._btn_account.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        try:
            self._btn_account.setIcon(FIF.PEOPLE.icon())
        except Exception:
            pass
        self._btn_account.clicked.connect(self._open_account_menu)
        nav_lay.addWidget(self._btn_account)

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

        self.refresh_account_display()
        self.refresh_badges()
        init_kwargs = {
            "open_uid": open_uid,
            "service_tab": service_tab,
            "jw_tab": jw_tab,
            "mystu_tab": mystu_tab,
            "mystu_course": mystu_course,
        }
        if defer_initial_activate:
            for k, btn in self._nav_buttons.items():
                btn.setChecked(k == self._current_key)
            self._refresh_nav_icons()
            page = self._ensure_page(self._current_key, open_uid=open_uid, service_tab=service_tab)
            self.stack.setCurrentWidget(page)
            self._pending_initial_activation = (self._current_key, init_kwargs)
            QTimer.singleShot(0, self._run_pending_initial_activation)
        else:
            self.switch_to_module(self._current_key, **init_kwargs)

    def _run_pending_initial_activation(self):
        pending = self._pending_initial_activation
        self._pending_initial_activation = None
        if self._closed or pending is None:
            return
        key, kw = pending
        page = self._pages.get(key)
        # Mail/Service 的 showEvent 已在 show() 时完成首轮加载，避免带参打开时二次触发请求
        if key == "mail" and kw.get("open_uid") and page is not None and getattr(page, "_initial_loaded", False):
            return
        if (
            key == "service"
            and kw.get("service_tab")
            and page is not None
            and getattr(page, "_initialized", False)
            and getattr(page, "_current_tab", None) == kw.get("service_tab")
        ):
            return
        self.switch_to_module(key, **kw)

    def _apply_nav_theme(self):
        p = get_palette()
        text_c = str(p["text"])
        sec_c = str(p["subtext"])
        border = str(p["dialog_border"])
        nav_bg = str(p["surface_alt"])
        btn_hov = str(p["list_hover"])
        btn_chk = str(p["accent_bg"])
        chk_fg = str(p["accent"])
        div_c = str(p["divider"])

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
        acc_ss = (
            f"QPushButton {{ text-align: left; padding: 0 10px; border: none; border-radius: 7px; "
            f"color: {sec_c}; background: transparent; font-size: 12px; font-weight: 500; }}"
            f"QPushButton:hover {{ background: {btn_hov}; color: {text_c}; }}"
        )
        self._btn_account.setStyleSheet(acc_ss)
        self._refresh_nav_icons()

    def _refresh_nav_icons(self):
        p = get_palette()
        text_c = str(p["text"])
        sec_c = str(p["subtext"])
        chk_fg = str(p["accent"])
        for btn in self._nav_buttons.values():
            btn.refresh_icon(chk_fg if btn.isChecked() else text_c)
        try:
            self._btn_account.setIcon(FIF.PEOPLE.icon(color=QColor(sec_c)))
        except Exception:
            try:
                self._btn_account.setIcon(FIF.PEOPLE.icon())
            except Exception:
                pass

    def _on_theme_changed(self):
        if getattr(self, "_nav_frame", None) is None:
            return
        self._apply_nav_theme()
        for page in self._pages.values():
            fn = getattr(page, "refresh_theme", None)
            if callable(fn):
                try:
                    fn()
                except RuntimeError:
                    pass

    def _ensure_page(
        self,
        key: str,
        *,
        open_uid: Optional[str] = None,
        service_tab: Optional[str] = None,
    ) -> QWidget:
        if key in self._pages:
            return self._pages[key]
        if key == "oa":
            page = OAPageWidget(self.plugin, parent=self.stack)
        elif key == "mail":
            page = MailPageWidget(self.plugin, open_uid=open_uid, parent=self.stack)
        elif key == "service":
            page = ServicePageWidget(self.plugin, initial_tab=service_tab or "smartcard", parent=self.stack)
        elif key == "power":
            page = PowerPageWidget(self.plugin, parent=self.stack)
        elif key == "jw":
            page = JwPageWidget(self.plugin, parent=self.stack)
        elif key == "mystu":
            page = MystuPageWidget(self.plugin, parent=self.stack)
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
        jw_tab: Optional[str] = None,
        mystu_tab: Optional[str] = None,
        mystu_course: Optional[str] = None,
    ):
        self._pending_initial_activation = None
        if key not in self._nav_buttons:
            key = config_store.DEFAULT_MODULE
        self._current_key = key
        if key in config_store.VALID_MODULES:
            self._last_content_module = key
        for k, btn in self._nav_buttons.items():
            btn.setChecked(k == key)
        self._refresh_nav_icons()

        page = self._ensure_page(key, open_uid=open_uid, service_tab=service_tab)
        self.stack.setCurrentWidget(page)

        if key == "mail" and open_uid and hasattr(page, "focus_and_open"):
            page.focus_and_open(open_uid=open_uid)
        elif key == "service" and service_tab and hasattr(page, "switch_to_tab"):
            page.switch_to_tab(service_tab)
            if hasattr(page, "on_activated"):
                page.on_activated()
        elif key == "jw" and jw_tab and hasattr(page, "switch_to_tab"):
            page.switch_to_tab(jw_tab)
            if hasattr(page, "on_activated"):
                page.on_activated()
        elif key == "mystu":
            if mystu_course and hasattr(page, "focus_course"):
                page.focus_course(mystu_course, preferred_tab=mystu_tab)
            elif mystu_tab and hasattr(page, "switch_to_tab"):
                page.switch_to_tab(mystu_tab)
                if hasattr(page, "on_activated"):
                    page.on_activated()
            elif hasattr(page, "on_activated"):
                page.on_activated()
        elif hasattr(page, "on_activated"):
            page.on_activated()

    def current_module(self) -> str:
        return self._current_key

    def get_page(self, key: str) -> Optional[QWidget]:
        return self._pages.get(key)

    def _sync_nav_width(self):
        """根据导航按钮文本与选中态粗体宽度自适应左侧栏，避免未读括号被裁切。"""
        base_min = 176
        max_cap = 240
        max_btn_w = base_min - 16

        bold_font = QFont(self.font())
        bold_font.setPixelSize(13)
        bold_font.setWeight(QFont.Weight.Bold)
        fm_bold = QFontMetrics(bold_font)

        for btn in self._nav_buttons.values():
            txt = btn.text()
            fm_cur = QFontMetrics(btn.font())
            text_w = max(fm_cur.horizontalAdvance(txt), fm_bold.horizontalAdvance(txt))
            # 图标(16) + 图标间距(8) + 按钮左右内边距(20) + 富余防裁切(14) = 58
            req_btn = max(text_w + 58, btn.sizeHint().width(), btn.minimumSizeHint().width())
            if req_btn > max_btn_w:
                max_btn_w = req_btn

        target = min(max_cap, max(base_min, max_btn_w + 16))
        if self._nav_frame.width() != target:
            self._nav_frame.setFixedWidth(target)
        self._apply_account_btn_text(target)

    def _apply_account_btn_text(self, nav_width: Optional[int] = None):
        w = int(nav_width or self._nav_frame.width() or 176)
        raw = self._account_raw_name or "未配置账号"
        avail = max(48, w - 16 - 56)
        acc_font = QFont(self._btn_account.font())
        acc_font.setPixelSize(12)
        elided = QFontMetrics(acc_font).elidedText(raw, Qt.ElideRight, avail)
        self._btn_account.setText(f" {elided}")
        if self._account_raw_name:
            self._btn_account.setToolTip(
                f"当前账号：{self._account_raw_name}\n点击切换主程序账号（同步校园网与汕大助手）"
            )
        else:
            self._btn_account.setToolTip("尚未配置主程序账号\n点击前往管理或切换账号")

    def refresh_account_display(self):
        name = ""
        getter = getattr(self.plugin, "get_current_account", None)
        if callable(getter):
            try:
                acc = getter()
                if isinstance(acc, dict):
                    name = str(acc.get("name") or "").strip()
            except Exception:
                name = ""
        self._account_raw_name = name
        self._sync_nav_width()

    def _open_account_menu(self):
        menu = RoundMenu(parent=self)
        accounts = []
        lister = getattr(self.plugin, "list_accounts", None)
        if callable(lister):
            try:
                raw_list = lister()
                if isinstance(raw_list, list):
                    accounts = [a for a in raw_list if isinstance(a, dict) and int(a.get("idx", -1)) >= 0]
            except Exception:
                accounts = []

        cur_name = (self._account_raw_name or "").strip().lower()
        cur_idx = None
        try:
            api = getattr(self.plugin, "api", None)
            main_cfg_path = getattr(api, "MAIN_CFG", "") if api is not None else ""
            if isinstance(main_cfg_path, str) and main_cfg_path:
                from src.config import CfgParse
                cur_idx = int(CfgParse(main_cfg_path).get("main", "current_account", 0) or 0)
        except Exception:
            cur_idx = None

        if accounts:
            for acc in accounts:
                idx = int(acc["idx"])
                name = str(acc.get("name") or "").strip()
                is_cur = (cur_idx is not None and idx == cur_idx) or (
                    cur_idx is None and bool(cur_name) and name.lower() == cur_name
                )
                label = f"✓ {name} (当前)" if is_cur else f"   切换为 {name}"
                act = Action(FIF.PEOPLE, label)
                if is_cur:
                    act.setEnabled(False)
                else:
                    act.triggered.connect(lambda _c=False, i=idx: self._switch_account_to(i))
                menu.addAction(act)
        else:
            empty_act = Action(FIF.PEOPLE, "暂无可切换账号")
            empty_act.setEnabled(False)
            menu.addAction(empty_act)

        parent_host = getattr(getattr(self.plugin, "api", None), "parent", None)
        tray = getattr(parent_host, "tray", None)
        open_settings = getattr(tray, "open_settings", None)
        if callable(open_settings):
            menu.addSeparator()
            manage_act = Action(FIF.SETTING, "管理账号…")
            manage_act.triggered.connect(
                lambda *_, fn=open_settings: QTimer.singleShot(0, lambda: fn("accountsInterface"))
            )
            menu.addAction(manage_act)

        pos = self._btn_account.mapToGlobal(QPoint(0, 0))
        menu.exec(pos)

    def _switch_account_to(self, idx: int):
        switcher = getattr(self.plugin, "switch_host_account", None)
        if callable(switcher):
            switcher(int(idx))

    def on_account_changed(self, defer_load: bool = False):
        """主程序账号切换时同步侧栏账号展示、角标与各已加载模块页。"""
        self.refresh_account_display()
        self.refresh_badges()
        for key in ("mail", "service", "power", "jw", "mystu"):
            page = self._pages.get(key)
            if page is None:
                continue
            fn = getattr(page, "on_account_changed", None)
            if callable(fn):
                try:
                    fn(is_active=(key == self._current_key), defer_load=defer_load)
                except RuntimeError:
                    pass

    def reload_active_account_page(self):
        """延迟重连结束后触发当前激活的账号相关页面加载新账号数据。"""
        page = self._pages.get(self._current_key)
        if page is None:
            return
        try:
            if self._current_key == "mail":
                if hasattr(page, "on_activated"):
                    page.on_activated()
            elif self._current_key == "service":
                if hasattr(page, "on_activated"):
                    page.on_activated()
            elif self._current_key == "power":
                if hasattr(page, "refresh_data"):
                    page.refresh_data(force=True)
            elif self._current_key == "jw":
                if hasattr(page, "refresh_current"):
                    page.refresh_current(force=False)
            elif self._current_key == "mystu":
                if hasattr(page, "refresh_current"):
                    page.refresh_current(force=False)
        except RuntimeError:
            pass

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

        if "jw" in self._nav_buttons:
            jw_sum = (getattr(self.plugin, "_jw_cache", None) or {}).get("summary") or {}
            d_exam = jw_sum.get("days_to_exam")
            if isinstance(d_exam, int) and 0 <= d_exam <= 3:
                self._nav_buttons["jw"].set_badge("今考" if d_exam == 0 else f"{d_exam}天考")
            else:
                self._nav_buttons["jw"].set_badge("")

        if "mystu" in self._nav_buttons:
            ms_sum = (getattr(self.plugin, "_mystu_cache", None) or {}).get("summary") or {}
            self._nav_buttons["mystu"].set_badge(str(ms_sum.get("badge_text") or ""))

        self._sync_nav_width()

    def _persist_geometry(self):
        if not self._is_maximized:
            config_store.save_win_size("assistant", self.width(), self.height())

    def _mark_closed(self):
        if self._closed:
            return
        self._closed = True
        self._pending_initial_activation = None
        self._persist_geometry()
        try:
            if self._last_content_module in config_store.VALID_MODULES:
                config_store.save_last_module(self._last_content_module)
        except Exception:
            pass
        for page in self._pages.values():
            fn = getattr(page, "dispose", None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
        # 面板关闭后裁剪大文本缓存至紧凑容量，并延迟回收工作集
        try:
            dc = getattr(self.plugin, "_detail_cache", None)
            if dc is not None:
                while len(dc) > 4:
                    dc.popitem(last=False)
            sc = getattr(self.plugin, "_search_cache", None)
            if sc is not None:
                while len(sc) > 2:
                    sc.popitem(last=False)
        except Exception:
            pass
        schedule_memory_reclaim(300, clear_pixmap_cache=True, trim_working_set=True)

    def closeEvent(self, event):
        self._mark_closed()
        super().closeEvent(event)

    def reject(self):
        self._mark_closed()
        super().reject()

    def accept(self):
        self._mark_closed()
        super().accept()
