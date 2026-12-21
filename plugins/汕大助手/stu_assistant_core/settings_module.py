"""汕大助手统一设置页面（OA 通知设置 / 校园邮箱设置 / 水电与历史通知日志）。"""

from __future__ import annotations

import webbrowser
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    FluentIcon as FIF,
    PrimaryPushButton,
    PushButton,
    StrongBodyLabel,
)

from ui.components.frameless_dialog import _theme_colors, show_toast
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


class AssistantSettingsPage(QScrollArea):
    """汕大助手统一设置与通知日志页。"""

    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self.setWidgetResizable(True)
        self.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.viewport().setStyleSheet("background: transparent;")

        _, text_c, sec_c, _border = _theme_colors()

        container = QWidget(self)
        container.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(container)
        lay.setContentsMargins(0, 0, 8, 12)
        lay.setSpacing(12)

        # ── 卡片 1：OA 通知设置 ──
        oa_card = CardWidget(container)
        ol = QVBoxLayout(oa_card)
        ol.setContentsMargins(16, 14, 16, 14)
        ol.setSpacing(10)
        ol.addWidget(StrongBodyLabel("OA 通知公告设置", oa_card))

        row_oa_poll = QHBoxLayout()
        row_oa_poll.addWidget(BodyLabel("新通知定时检查:", oa_card))
        row_oa_poll.addStretch(1)
        self.cmbOaPoll = ComboBox(oa_card)
        self.cmbOaPoll.setFixedWidth(180)
        for mins, lbl in OA_POLL_OPTIONS:
            self.cmbOaPoll.addItem(lbl, userData=mins)
        row_oa_poll.addWidget(self.cmbOaPoll)
        ol.addLayout(row_oa_poll)

        row_oa_ps = QHBoxLayout()
        row_oa_ps.addWidget(BodyLabel("列表每页显示条数:", oa_card))
        row_oa_ps.addStretch(1)
        self.cmbOaPagesize = ComboBox(oa_card)
        self.cmbOaPagesize.setFixedWidth(180)
        for val, lbl in PAGESIZE_OPTIONS:
            self.cmbOaPagesize.addItem(lbl, userData=val)
        row_oa_ps.addWidget(self.cmbOaPagesize)
        ol.addLayout(row_oa_ps)

        row_oa_scope = QHBoxLayout()
        row_oa_scope.addWidget(BodyLabel("默认跨页搜索范围:", oa_card))
        row_oa_scope.addStretch(1)
        self.cmbOaScope = ComboBox(oa_card)
        self.cmbOaScope.setFixedWidth(180)
        for val, lbl in oa_module.SEARCH_SCOPES:
            self.cmbOaScope.addItem(lbl, userData=val)
        row_oa_scope.addWidget(self.cmbOaScope)
        ol.addLayout(row_oa_scope)
        lay.addWidget(oa_card)

        # ── 卡片 2：校园邮箱设置 ──
        mail_card = CardWidget(container)
        ml = QVBoxLayout(mail_card)
        ml.setContentsMargins(16, 14, 16, 14)
        ml.setSpacing(10)
        ml.addWidget(StrongBodyLabel("校园邮箱设置", mail_card))

        row_mail_poll = QHBoxLayout()
        row_mail_poll.addWidget(BodyLabel("新邮件定时检查:", mail_card))
        row_mail_poll.addStretch(1)
        self.cmbMailPoll = ComboBox(mail_card)
        self.cmbMailPoll.setFixedWidth(180)
        for mins, lbl in MAIL_POLL_OPTIONS:
            self.cmbMailPoll.addItem(lbl, userData=mins)
        row_mail_poll.addWidget(self.cmbMailPoll)
        ml.addLayout(row_mail_poll)

        row_mail_ps = QHBoxLayout()
        row_mail_ps.addWidget(BodyLabel("收件箱每页显示封数:", mail_card))
        row_mail_ps.addStretch(1)
        self.cmbMailPagesize = ComboBox(mail_card)
        self.cmbMailPagesize.setFixedWidth(180)
        for val, lbl in PAGESIZE_OPTIONS:
            self.cmbMailPagesize.addItem(lbl, userData=val)
        row_mail_ps.addWidget(self.cmbMailPagesize)
        ml.addLayout(row_mail_ps)

        self._mail_tip = CaptionLabel(
            "邮箱默认复用主程序当前校园网/WebVPN 账号（@stu.edu.cn）。", mail_card
        )
        self._mail_tip.setStyleSheet(f"color: {sec_c}; background: transparent;")
        ml.addWidget(self._mail_tip)
        lay.addWidget(mail_card)

        # ── 卡片 3：水电系统说明与快捷操作 ──
        power_card = CardWidget(container)
        pl = QVBoxLayout(power_card)
        pl.setContentsMargins(16, 14, 16, 14)
        pl.setSpacing(8)
        pl.addWidget(StrongBodyLabel("水电系统", power_card))
        self._power_tip = CaptionLabel(
            "水电系统（http://power.stu.edu.cn/）仅在软件启动预热或打开水电面板时按需刷新，不做后台周期轮询与桌面弹窗提醒。",
            power_card,
        )
        self._power_tip.setWordWrap(True)
        self._power_tip.setStyleSheet(f"color: {sec_c}; background: transparent;")
        pl.addWidget(self._power_tip)

        p_btns = QHBoxLayout()
        btn_power_web = PushButton(FIF.GLOBE, "打开水电网页", power_card)
        btn_power_web.clicked.connect(
            lambda *_: webbrowser.open(self.plugin.power_client.resolve_web_url(power_module.POWER_HOME_URL))
        )
        btn_mail_web = PushButton(FIF.MAIL, "打开网页版邮箱", power_card)
        btn_mail_web.clicked.connect(lambda *_: self.plugin.open_webmail())
        p_btns.addWidget(btn_power_web)
        p_btns.addWidget(btn_mail_web)
        p_btns.addStretch(1)
        pl.addLayout(p_btns)
        lay.addWidget(power_card)

        # ── 保存按钮行 ──
        save_row = QHBoxLayout()
        save_row.addStretch(1)
        self.btnSave = PrimaryPushButton(FIF.SAVE, "保存设置", container)
        self.btnSave.clicked.connect(self._on_save)
        save_row.addWidget(self.btnSave)
        lay.addLayout(save_row)

        # ── 卡片 4：最近通知记录（OA & 邮箱） ──
        log_card = CardWidget(container)
        ll = QVBoxLayout(log_card)
        ll.setContentsMargins(16, 14, 16, 14)
        ll.setSpacing(8)
        log_hdr = QHBoxLayout()
        log_hdr.addWidget(StrongBodyLabel("最近桌面通知记录", log_card))
        log_hdr.addStretch(1)
        btn_refresh_log = PushButton(FIF.SYNC, "刷新记录", log_card)
        btn_refresh_log.clicked.connect(self._refresh_logs)
        log_hdr.addWidget(btn_refresh_log)
        ll.addLayout(log_hdr)

        self.lblNotifyLog = CaptionLabel("暂无通知记录", log_card)
        self.lblNotifyLog.setWordWrap(True)
        self.lblNotifyLog.setStyleSheet(f"color: {sec_c}; background: transparent;")
        ll.addWidget(self.lblNotifyLog)
        lay.addWidget(log_card)

        lay.addStretch(1)
        self.setWidget(container)

        self.load_from_config()

    def _select_combo_data(self, combo: ComboBox, target):
        for i in range(combo.count()):
            if combo.itemData(i) == target:
                combo.setCurrentIndex(i)
                return

    def load_from_config(self):
        self._select_combo_data(self.cmbOaPoll, oa_module._get_poll_minutes())
        oa_ps_val = 0 if oa_module._is_auto_pagesize() else oa_module._get_pagesize()
        self._select_combo_data(self.cmbOaPagesize, oa_ps_val)
        self._select_combo_data(self.cmbOaScope, oa_module._get_search_scope())

        self._select_combo_data(self.cmbMailPoll, mail_module._get_poll_minutes())
        mail_ps_val = 0 if mail_module._is_auto_pagesize() else mail_module._get_pagesize()
        self._select_combo_data(self.cmbMailPagesize, mail_ps_val)
        self._refresh_logs()

    def _refresh_logs(self):
        oa_logs = oa_module._load_notify_log()[-6:]
        mail_logs = mail_module._load_notify_log()[-6:]
        lines = []
        if oa_logs:
            lines.append("【OA 通知】")
            for it in reversed(oa_logs):
                lines.append(f"  · [{it.get('time', '')}] {it.get('title', '')}")
        if mail_logs:
            lines.append("【校园邮箱】")
            for it in reversed(mail_logs):
                lines.append(f"  · [{it.get('time', '')}] {it.get('title', '')}")
        self.lblNotifyLog.setText("\n".join(lines) if lines else "暂无通知记录")

    def _on_save(self):
        oa_poll = int(self.cmbOaPoll.currentData() or 0)
        oa_ps = int(self.cmbOaPagesize.currentData() or 0)
        oa_scope = int(self.cmbOaScope.currentData() if self.cmbOaScope.currentData() is not None else oa_module.DEFAULT_SEARCH_SCOPE)
        oa_updates = {
            "poll_minutes": oa_poll,
            "auto_pagesize": oa_ps == 0,
        }
        if oa_ps > 0:
            oa_updates["pagesize"] = oa_ps
        if oa_scope in oa_module._VALID_SEARCH_SCOPES:
            oa_updates["search_scope"] = oa_scope

        mail_poll = int(self.cmbMailPoll.currentData() or 0)
        mail_ps = int(self.cmbMailPagesize.currentData() or 0)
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

        self.plugin.apply_settings()
        show_toast("success", "已保存", "汕大助手设置已生效", parent=self.window(), logger=self.plugin.api.logger)

    def refresh_theme(self):
        _, _, sec_c, _ = _theme_colors()
        for lbl in (self._mail_tip, self._power_tip, self.lblNotifyLog):
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")

    def on_activated(self):
        self.load_from_config()

    def dispose(self):
        pass
