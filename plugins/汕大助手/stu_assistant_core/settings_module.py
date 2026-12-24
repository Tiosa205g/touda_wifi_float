"""汕大助手统一设置页面（OA 通知 / 校园邮箱 / 水电系统 / 最近桌面通知记录）。"""

from __future__ import annotations

import webbrowser
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    ComboBox,
    FluentIcon as FIF,
    IconWidget,
    PrimaryPushButton,
    PushButton,
    StrongBodyLabel,
)

from ui.components.frameless_dialog import show_toast
from ui.components.settings_cards import (
    PageHeader,
    StatusPill,
    ThemedCardWidget,
    theme_palette,
)
from . import mail_module, oa_module, power_module


OA_POLL_OPTIONS = [
    (0, "关闭"),
    (5, "每 5 分钟"),
    (10, "每 10 分钟（默认）"),
    (30, "每 30 分钟"),
    (60, "每 60 分钟"),
]

MAIL_POLL_OPTIONS = [
    (0, "关闭"),
    (1, "每 1 分钟"),
    (3, "每 3 分钟（默认）"),
    (5, "每 5 分钟"),
    (10, "每 10 分钟"),
]

PAGESIZE_OPTIONS = [
    (0, "自动（随窗口高度）"),
    (15, "固定 15 条/页"),
    (20, "固定 20 条/页"),
    (30, "固定 30 条/页"),
    (50, "固定 50 条/页"),
]

_LOG_DISPLAY_LIMIT = 8


class AssistantSettingsPage(QWidget):
    """汕大助手统一设置与通知日志页（适配宽屏工作台的双栏卡片布局）。"""

    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._saved_state: tuple[int, int, int, int, int] | None = None
        self._cards: list[ThemedCardWidget] = []
        self._dividers: list[QFrame] = []
        self._primary_labels: list = []
        self._secondary_labels: list = []
        self._log_time_labels: list = []
        self._log_title_labels: list = []
        self._combos: list[ComboBox] = []

        self.setStyleSheet("background: transparent;")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 2, 0)
        root.setSpacing(10)

        # ── 顶部标题栏 + 未保存状态 + 保存按钮 ──
        self._header = PageHeader(
            "汕大助手设置",
            "统一配置 OA 通知与校园邮箱的轮询频率、分页及检索偏好",
            self,
        )
        self.pillDirty = StatusPill("有未保存更改", "warning", self._header)
        self.pillDirty.setVisible(False)
        self.btnSave = PrimaryPushButton(FIF.SAVE, "保存设置", self._header)
        self.btnSave.clicked.connect(self._on_save)
        self._ensure_btn_min_width(self.btnSave)
        self._header.add_right_widget(self.pillDirty)
        self._header.add_right_widget(self.btnSave)
        root.addWidget(self._header, 0)

        # ── 第二行：OA 通知 & 校园邮箱 双栏等宽卡片 ──
        top_grid = QHBoxLayout()
        top_grid.setContentsMargins(0, 0, 0, 0)
        top_grid.setSpacing(10)

        # 左卡：OA 通知公告
        oa_card = ThemedCardWidget(self)
        self._cards.append(oa_card)
        ol = QVBoxLayout(oa_card)
        ol.setContentsMargins(14, 10, 14, 10)
        ol.setSpacing(8)

        oa_hdr = QHBoxLayout()
        oa_hdr.setContentsMargins(0, 0, 0, 0)
        oa_hdr.setSpacing(8)
        oa_hdr_w = QWidget(oa_card)
        oa_hdr_w.setStyleSheet("background: transparent;")
        oa_hdr_w.setFixedHeight(32)
        oa_hdr_w.setLayout(oa_hdr)
        oa_ic = IconWidget(FIF.MEGAPHONE, oa_hdr_w)
        oa_ic.setFixedSize(16, 16)
        oa_hdr.addWidget(oa_ic, 0, Qt.AlignVCenter)
        oa_title = StrongBodyLabel("OA 通知公告", oa_hdr_w)
        self._primary_labels.append(oa_title)
        oa_hdr.addWidget(oa_title)
        oa_hdr.addStretch(1)
        oa_sub = CaptionLabel("公开通知栏", oa_hdr_w)
        self._secondary_labels.append(oa_sub)
        oa_hdr.addWidget(oa_sub)
        ol.addWidget(oa_hdr_w)
        ol.addWidget(self._make_h_divider(oa_card))

        self.cmbOaPoll = self._make_combo(oa_card, OA_POLL_OPTIONS)
        self.cmbOaPagesize = self._make_combo(oa_card, PAGESIZE_OPTIONS)
        self.cmbOaScope = self._make_combo(oa_card, oa_module.SEARCH_SCOPES)

        ol.addLayout(self._make_setting_row(oa_card, "新通知定时检查", "后台检查并提醒", self.cmbOaPoll))
        ol.addLayout(self._make_setting_row(oa_card, "每页显示条数", "默认随窗口自适应", self.cmbOaPagesize))
        ol.addLayout(self._make_setting_row(oa_card, "默认跨页搜索范围", "覆盖历史条数", self.cmbOaScope))
        ol.addStretch(1)
        top_grid.addWidget(oa_card, 1)

        # 右卡：校园邮箱
        mail_card = ThemedCardWidget(self)
        self._cards.append(mail_card)
        ml = QVBoxLayout(mail_card)
        ml.setContentsMargins(14, 10, 14, 10)
        ml.setSpacing(8)

        mail_hdr = QHBoxLayout()
        mail_hdr.setContentsMargins(0, 0, 0, 0)
        mail_hdr.setSpacing(8)
        mail_hdr_w = QWidget(mail_card)
        mail_hdr_w.setStyleSheet("background: transparent;")
        mail_hdr_w.setFixedHeight(32)
        mail_hdr_w.setLayout(mail_hdr)
        mail_ic = IconWidget(FIF.MAIL, mail_hdr_w)
        mail_ic.setFixedSize(16, 16)
        mail_hdr.addWidget(mail_ic, 0, Qt.AlignVCenter)
        mail_title = StrongBodyLabel("校园邮箱", mail_hdr_w)
        self._primary_labels.append(mail_title)
        mail_hdr.addWidget(mail_title)
        mail_hdr.addStretch(1)
        self.btnMailWeb = PushButton(FIF.GLOBE, "网页版邮箱", mail_hdr_w)
        self.btnMailWeb.clicked.connect(lambda *_: self.plugin.open_webmail())
        self._ensure_btn_min_width(self.btnMailWeb)
        mail_hdr.addWidget(self.btnMailWeb)
        ml.addWidget(mail_hdr_w)
        ml.addWidget(self._make_h_divider(mail_card))

        self.cmbMailPoll = self._make_combo(mail_card, MAIL_POLL_OPTIONS)
        self.cmbMailPagesize = self._make_combo(mail_card, PAGESIZE_OPTIONS)

        ml.addLayout(self._make_setting_row(mail_card, "新邮件定时检查", "后台检查并提醒", self.cmbMailPoll))
        ml.addLayout(self._make_setting_row(mail_card, "每页显示封数", "默认随窗口自适应", self.cmbMailPagesize))
        ml.addStretch(1)
        ml.addWidget(self._make_h_divider(mail_card))

        mail_tip_row = QHBoxLayout()
        mail_tip_row.setContentsMargins(0, 0, 0, 0)
        mail_tip_row.setSpacing(6)
        info_ic = IconWidget(FIF.INFO, mail_card)
        info_ic.setFixedSize(14, 14)
        mail_tip_row.addWidget(info_ic, 0, Qt.AlignVCenter)
        self._mail_tip = CaptionLabel(
            "默认复用主程序当前校园网/WebVPN 账号（@stu.edu.cn）。", mail_card
        )
        self._mail_tip.setWordWrap(True)
        self._secondary_labels.append(self._mail_tip)
        mail_tip_row.addWidget(self._mail_tip, 1)
        ml.addLayout(mail_tip_row)
        top_grid.addWidget(mail_card, 1)

        root.addLayout(top_grid, 0)

        # ── 第三行：水电系统紧凑横向信息条 ──
        power_card = ThemedCardWidget(self)
        self._cards.append(power_card)
        pl = QHBoxLayout(power_card)
        pl.setContentsMargins(14, 10, 14, 10)
        pl.setSpacing(10)

        power_ic = IconWidget(FIF.CALORIES, power_card)
        power_ic.setFixedSize(18, 18)
        pl.addWidget(power_ic, 0, Qt.AlignVCenter)

        power_text_col = QVBoxLayout()
        power_text_col.setContentsMargins(0, 0, 0, 0)
        power_text_col.setSpacing(2)
        power_title = StrongBodyLabel("水电系统", power_card)
        self._primary_labels.append(power_title)
        power_text_col.addWidget(power_title)
        self._power_tip = CaptionLabel(
            "仅在软件启动预热或打开水电面板时按需刷新，不做后台周期轮询与桌面弹窗提醒。",
            power_card,
        )
        self._power_tip.setWordWrap(True)
        self._secondary_labels.append(self._power_tip)
        power_text_col.addWidget(self._power_tip)
        pl.addLayout(power_text_col, 1)

        self.btnPowerWeb = PushButton(FIF.GLOBE, "打开水电网页", power_card)
        self.btnPowerWeb.clicked.connect(
            lambda *_: webbrowser.open(self.plugin.power_client.resolve_web_url(power_module.POWER_HOME_URL))
        )
        self._ensure_btn_min_width(self.btnPowerWeb)
        pl.addWidget(self.btnPowerWeb, 0, Qt.AlignVCenter)
        root.addWidget(power_card, 0)

        # ── 第四行：弹性底部卡片（最近桌面通知记录，双栏展示） ──
        log_card = ThemedCardWidget(self)
        self._cards.append(log_card)
        ll = QVBoxLayout(log_card)
        ll.setContentsMargins(14, 10, 14, 10)
        ll.setSpacing(8)

        log_hdr = QHBoxLayout()
        log_hdr.setSpacing(8)
        log_ic = IconWidget(FIF.RINGER, log_card)
        log_ic.setFixedSize(16, 16)
        log_hdr.addWidget(log_ic, 0, Qt.AlignVCenter)
        log_title = StrongBodyLabel("最近桌面通知记录", log_card)
        self._primary_labels.append(log_title)
        log_hdr.addWidget(log_title)
        self.pillLogCount = StatusPill("0 条", "muted", log_card)
        log_hdr.addWidget(self.pillLogCount)
        log_hdr.addStretch(1)

        self.btnClearLog = PushButton(FIF.DELETE, "清空记录", log_card)
        self.btnClearLog.clicked.connect(self._clear_logs)
        self._ensure_btn_min_width(self.btnClearLog)
        log_hdr.addWidget(self.btnClearLog)

        self.btnRefreshLog = PushButton(FIF.SYNC, "刷新", log_card)
        self.btnRefreshLog.clicked.connect(self._refresh_logs)
        self._ensure_btn_min_width(self.btnRefreshLog)
        log_hdr.addWidget(self.btnRefreshLog)
        ll.addLayout(log_hdr)
        ll.addWidget(self._make_h_divider(log_card))

        # 仅放置纯文本内容的透明滚动区，避免出现被滚动区裁切的交互按钮
        self._log_scroll = QScrollArea(log_card)
        self._log_scroll.setWidgetResizable(True)
        self._log_scroll.setFrameShape(QFrame.NoFrame)
        self._log_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._log_scroll.viewport().setStyleSheet("background: transparent;")

        log_body = QWidget(self._log_scroll)
        log_body.setStyleSheet("background: transparent;")
        log_cols = QHBoxLayout(log_body)
        log_cols.setContentsMargins(0, 2, 4, 2)
        log_cols.setSpacing(14)

        oa_col_w = QWidget(log_body)
        oa_col_w.setStyleSheet("background: transparent;")
        oa_col = QVBoxLayout(oa_col_w)
        oa_col.setContentsMargins(0, 0, 0, 0)
        oa_col.setSpacing(6)
        oa_log_hdr = BodyLabel("OA 通知", oa_col_w)
        self._primary_labels.append(oa_log_hdr)
        oa_col.addWidget(oa_log_hdr)
        self._oa_log_container = QVBoxLayout()
        self._oa_log_container.setContentsMargins(0, 0, 0, 0)
        self._oa_log_container.setSpacing(4)
        oa_col.addLayout(self._oa_log_container)
        oa_col.addStretch(1)
        log_cols.addWidget(oa_col_w, 1)

        log_cols.addWidget(self._make_v_divider(log_body))

        mail_col_w = QWidget(log_body)
        mail_col_w.setStyleSheet("background: transparent;")
        mail_col = QVBoxLayout(mail_col_w)
        mail_col.setContentsMargins(0, 0, 0, 0)
        mail_col.setSpacing(6)
        mail_log_hdr = BodyLabel("校园邮箱", mail_col_w)
        self._primary_labels.append(mail_log_hdr)
        mail_col.addWidget(mail_log_hdr)
        self._mail_log_container = QVBoxLayout()
        self._mail_log_container.setContentsMargins(0, 0, 0, 0)
        self._mail_log_container.setSpacing(4)
        mail_col.addLayout(self._mail_log_container)
        mail_col.addStretch(1)
        log_cols.addWidget(mail_col_w, 1)

        self._log_scroll.setWidget(log_body)
        ll.addWidget(self._log_scroll, 1)
        root.addWidget(log_card, 1)

        # 绑定脏状态监听
        for cmb in self._combos:
            cmb.currentIndexChanged.connect(self._update_dirty_state)

        self.refresh_theme()
        self.load_from_config()

    @staticmethod
    def _ensure_btn_min_width(btn):
        btn.setMinimumWidth(max(btn.sizeHint().width(), btn.minimumSizeHint().width()))

    def _make_combo(self, parent: QWidget, options) -> ComboBox:
        cmb = ComboBox(parent)
        cmb.setMinimumWidth(140)
        for val, lbl in options:
            cmb.addItem(lbl, userData=val)
        self._combos.append(cmb)
        return cmb

    def _make_setting_row(self, parent: QWidget, title: str, desc: str, control: QWidget) -> QVBoxLayout:
        col = QVBoxLayout()
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(3)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(6)
        lbl_t = BodyLabel(title, parent)
        self._primary_labels.append(lbl_t)
        hdr.addWidget(lbl_t)
        hdr.addStretch(1)
        if desc:
            lbl_d = CaptionLabel(desc, parent)
            self._secondary_labels.append(lbl_d)
            hdr.addWidget(lbl_d)

        col.addLayout(hdr)
        col.addWidget(control)
        return col

    def _make_h_divider(self, parent: QWidget) -> QFrame:
        line = QFrame(parent)
        line.setFrameShape(QFrame.NoFrame)
        line.setFixedHeight(1)
        self._dividers.append(line)
        return line

    def _make_v_divider(self, parent: QWidget) -> QFrame:
        line = QFrame(parent)
        line.setFrameShape(QFrame.NoFrame)
        line.setFixedWidth(1)
        self._dividers.append(line)
        return line

    def _select_combo_data(self, combo: ComboBox, target):
        for i in range(combo.count()):
            if combo.itemData(i) == target:
                combo.setCurrentIndex(i)
                return

    def _current_state(self) -> tuple[int, int, int, int, int]:
        oa_poll = int(self.cmbOaPoll.currentData() or 0)
        oa_ps = int(self.cmbOaPagesize.currentData() or 0)
        oa_scope = int(
            self.cmbOaScope.currentData()
            if self.cmbOaScope.currentData() is not None
            else oa_module.DEFAULT_SEARCH_SCOPE
        )
        mail_poll = int(self.cmbMailPoll.currentData() or 0)
        mail_ps = int(self.cmbMailPagesize.currentData() or 0)
        return (oa_poll, oa_ps, oa_scope, mail_poll, mail_ps)

    def _update_dirty_state(self):
        if self._saved_state is None:
            self.pillDirty.setVisible(False)
            return
        self.pillDirty.setVisible(self._current_state() != self._saved_state)

    def load_from_config(self):
        for cmb in self._combos:
            cmb.blockSignals(True)
        try:
            self._select_combo_data(self.cmbOaPoll, oa_module._get_poll_minutes())
            oa_ps_val = 0 if oa_module._is_auto_pagesize() else oa_module._get_pagesize()
            self._select_combo_data(self.cmbOaPagesize, oa_ps_val)
            self._select_combo_data(self.cmbOaScope, oa_module._get_search_scope())

            self._select_combo_data(self.cmbMailPoll, mail_module._get_poll_minutes())
            mail_ps_val = 0 if mail_module._is_auto_pagesize() else mail_module._get_pagesize()
            self._select_combo_data(self.cmbMailPagesize, mail_ps_val)
        finally:
            for cmb in self._combos:
                cmb.blockSignals(False)

        self._saved_state = self._current_state()
        self.pillDirty.setVisible(False)
        self._refresh_logs()

    @staticmethod
    def _clear_layout(layout: QVBoxLayout):
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _populate_log_column(self, layout: QVBoxLayout, items: list[dict], empty_text: str):
        p = theme_palette()
        text_c = str(p["text"])
        sec_c = str(p["subtext"])
        parent = self._log_scroll.widget()

        if not items:
            lbl = CaptionLabel(empty_text, parent)
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._log_time_labels.append(lbl)
            layout.addWidget(lbl)
            return

        for it in reversed(items):
            row = QWidget(parent)
            row.setStyleSheet("background: transparent;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 1, 0, 1)
            rl.setSpacing(8)

            ts = str(it.get("time") or "").strip()
            ts_short = ts[5:16] if len(ts) >= 16 and ts[4] == "-" else ts
            lbl_ts = CaptionLabel(ts_short or "--", row)
            lbl_ts.setFixedWidth(74)
            lbl_ts.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._log_time_labels.append(lbl_ts)
            rl.addWidget(lbl_ts, 0, Qt.AlignTop)

            title = str(it.get("title") or "(无标题)").strip()
            lbl_title = CaptionLabel(title, row)
            lbl_title.setWordWrap(True)
            lbl_title.setToolTip(f"[{ts}] {title}" if ts else title)
            lbl_title.setStyleSheet(f"color: {text_c}; background: transparent;")
            self._log_title_labels.append(lbl_title)
            rl.addWidget(lbl_title, 1)
            layout.addWidget(row)

    def _refresh_logs(self):
        oa_logs = oa_module._load_notify_log()[-_LOG_DISPLAY_LIMIT:]
        mail_logs = mail_module._load_notify_log()[-_LOG_DISPLAY_LIMIT:]

        self._log_time_labels.clear()
        self._log_title_labels.clear()
        self._clear_layout(self._oa_log_container)
        self._clear_layout(self._mail_log_container)

        self._populate_log_column(self._oa_log_container, oa_logs, "暂无 OA 通知记录")
        self._populate_log_column(self._mail_log_container, mail_logs, "暂无邮件通知记录")

        total = len(oa_logs) + len(mail_logs)
        self.pillLogCount.set_state(f"{total} 条", "info" if total > 0 else "muted")
        self.btnClearLog.setEnabled(total > 0)

    def _clear_logs(self):
        if oa_module.PLUGIN_CFG == mail_module.PLUGIN_CFG:
            oa_module._cfg_obj().write_many(
                {"notify": {"oa_log_json": "[]", "mail_log_json": "[]"}},
                reload_first=False,
                fsync=False,
            )
        else:
            oa_module._cfg_obj().write_many(
                {"notify": {"oa_log_json": "[]"}},
                reload_first=False,
                fsync=False,
            )
            mail_module._cfg_obj().write_many(
                {"notify": {"mail_log_json": "[]"}},
                reload_first=False,
                fsync=False,
            )
        self._refresh_logs()
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        show_toast("success", "已清空", "桌面通知记录已清空", parent=self.window(), logger=logger)

    def _on_save(self):
        oa_poll, oa_ps, oa_scope, mail_poll, mail_ps = self._current_state()
        oa_updates = {
            "poll_minutes": oa_poll,
            "auto_pagesize": oa_ps == 0,
        }
        if oa_ps > 0:
            oa_updates["pagesize"] = oa_ps
        if oa_scope in oa_module._VALID_SEARCH_SCOPES:
            oa_updates["search_scope"] = oa_scope

        mail_updates = {
            "poll_minutes": mail_poll,
            "auto_pagesize": mail_ps == 0,
        }
        if mail_ps > 0:
            mail_updates["pagesize"] = mail_ps

        if oa_module.PLUGIN_CFG == mail_module.PLUGIN_CFG:
            oa_module._cfg_obj().write_many(
                {"oa": oa_updates, "mail": mail_updates},
                reload_first=False,
            )
        else:
            oa_module._cfg_obj().write_many({"oa": oa_updates}, reload_first=False)
            mail_module._cfg_obj().write_many({"mail": mail_updates}, reload_first=False)

        self._saved_state = (oa_poll, oa_ps, oa_scope, mail_poll, mail_ps)
        self.pillDirty.setVisible(False)
        self.plugin.apply_settings()
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        show_toast("success", "已保存", "汕大助手设置已生效", parent=self.window(), logger=logger)

    def refresh_theme(self):
        p = theme_palette()
        text_c = str(p["text"])
        sec_c = str(p["subtext"])
        div_c = str(p["divider"])

        self._header.refresh_theme()
        self.pillDirty.refresh_theme()
        self.pillLogCount.refresh_theme()
        for card in self._cards:
            card.update()
        for div in self._dividers:
            div.setStyleSheet(f"background: {div_c}; border: none;")
        for lbl in self._primary_labels:
            lbl.setStyleSheet(f"color: {text_c}; background: transparent;")
        for lbl in self._secondary_labels:
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
        for lbl in self._log_time_labels:
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
        for lbl in self._log_title_labels:
            lbl.setStyleSheet(f"color: {text_c}; background: transparent;")

    def on_activated(self):
        self.load_from_config()

    def dispose(self):
        pass
