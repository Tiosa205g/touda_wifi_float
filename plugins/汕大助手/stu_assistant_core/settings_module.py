"""汕大助手统一设置页面（OA 通知 / 校园邮箱 / 水电系统 / 教务系统 / 最近桌面通知记录）。"""

from __future__ import annotations

import webbrowser
from pathlib import Path
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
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
from . import config_store, jw_module, mail_module, mystu_module, oa_module, power_module


DEFAULT_MODULE_OPTIONS = [
    ("oa", "OA 通知（默认）"),
    ("mail", "校园邮箱"),
    ("service", "服务号"),
    ("power", "水电系统"),
    ("jw", "教务系统"),
    ("mystu", "MYSTU"),
    ("last", "记住上次页面"),
]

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

JW_POLL_OPTIONS = [
    (0, "关闭（默认）"),
    (15, "每 15 分钟"),
    (30, "每 30 分钟"),
    (60, "每 60 分钟"),
]

MYSTU_POLL_OPTIONS = [
    (0, "关闭"),
    (15, "每 15 分钟"),
    (30, "每 30 分钟（默认）"),
    (60, "每 60 分钟"),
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
        self._saved_state: tuple[str, int, int, int, int, int, int, int, str] | None = None
        self._loaded_cfg_revs: tuple | None = None
        self._last_logs_sig: tuple | None = None
        self._mystu_download_dir = ""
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
        root.setSpacing(7)

        # ── 顶部标题栏 + 未保存状态 + 保存按钮 ──
        self._header = PageHeader(
            "汕大助手设置",
            "统一配置工作台默认页及 OA、邮箱、教务、MYSTU 的轮询与缓存偏好",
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

        # ── 工作台默认打开页 ──
        workbench_card = ThemedCardWidget(self)
        self._cards.append(workbench_card)
        wbl = QHBoxLayout(workbench_card)
        wbl.setContentsMargins(14, 6, 14, 6)
        wbl.setSpacing(8)

        wb_ic = IconWidget(FIF.APPLICATION, workbench_card)
        wb_ic.setFixedSize(16, 16)
        wbl.addWidget(wb_ic, 0, Qt.AlignVCenter)
        wb_title = StrongBodyLabel("工作台", workbench_card)
        self._primary_labels.append(wb_title)
        wbl.addWidget(wb_title)
        wb_lbl = CaptionLabel("打开默认页", workbench_card)
        self._secondary_labels.append(wb_lbl)
        wbl.addWidget(wb_lbl)
        self.cmbDefaultModule = self._make_combo(workbench_card, DEFAULT_MODULE_OPTIONS)
        self.cmbDefaultModule.setMinimumWidth(148)
        wbl.addWidget(self.cmbDefaultModule)
        wbl.addWidget(self._make_v_divider(workbench_card))
        wb_tip = CaptionLabel("点击「打开汕大助手」或浮卡快捷入口时默认进入的模块", workbench_card)
        wb_tip.setWordWrap(True)
        self._secondary_labels.append(wb_tip)
        wbl.addWidget(wb_tip, 1)
        root.addWidget(workbench_card, 0)

        # ── 第二行：OA 通知 & 校园邮箱 双栏等宽卡片 ──
        top_grid = QHBoxLayout()
        top_grid.setContentsMargins(0, 0, 0, 0)
        top_grid.setSpacing(10)

        # 左卡：OA 通知公告
        oa_card = ThemedCardWidget(self)
        self._cards.append(oa_card)
        ol = QVBoxLayout(oa_card)
        ol.setContentsMargins(14, 8, 14, 8)
        ol.setSpacing(5)

        oa_hdr = QHBoxLayout()
        oa_hdr.setContentsMargins(0, 0, 0, 0)
        oa_hdr.setSpacing(8)
        oa_hdr_w = QWidget(oa_card)
        oa_hdr_w.setStyleSheet("background: transparent;")
        oa_hdr_w.setFixedHeight(28)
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
        ml.setContentsMargins(14, 8, 14, 8)
        ml.setSpacing(5)

        mail_hdr = QHBoxLayout()
        mail_hdr.setContentsMargins(0, 0, 0, 0)
        mail_hdr.setSpacing(8)
        mail_hdr_w = QWidget(mail_card)
        mail_hdr_w.setStyleSheet("background: transparent;")
        mail_hdr_w.setFixedHeight(28)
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

        # ── 第三行：水电系统 & 教务系统 双栏等宽紧凑卡片 ──
        mid_grid = QHBoxLayout()
        mid_grid.setContentsMargins(0, 0, 0, 0)
        mid_grid.setSpacing(10)

        power_card = ThemedCardWidget(self)
        self._cards.append(power_card)
        pl = QVBoxLayout(power_card)
        pl.setContentsMargins(14, 7, 14, 7)
        pl.setSpacing(5)

        power_hdr = QHBoxLayout()
        power_hdr.setSpacing(6)
        power_ic = IconWidget(FIF.CALORIES, power_card)
        power_ic.setFixedSize(16, 16)
        power_hdr.addWidget(power_ic, 0, Qt.AlignVCenter)
        power_title = StrongBodyLabel("水电系统", power_card)
        self._primary_labels.append(power_title)
        power_hdr.addWidget(power_title)
        power_hdr.addStretch(1)
        self.btnPowerWeb = PushButton(FIF.GLOBE, "网页", power_card)
        self.btnPowerWeb.clicked.connect(
            lambda *_: webbrowser.open(self.plugin.power_client.resolve_web_url(power_module.POWER_HOME_URL))
        )
        self._ensure_btn_min_width(self.btnPowerWeb)
        power_hdr.addWidget(self.btnPowerWeb)
        pl.addLayout(power_hdr)
        pl.addWidget(self._make_h_divider(power_card))

        self._power_tip = CaptionLabel(
            "按需刷新，不做周期轮询与弹窗提醒。",
            power_card,
        )
        self._power_tip.setWordWrap(True)
        self._secondary_labels.append(self._power_tip)
        pl.addWidget(self._power_tip)
        mid_grid.addWidget(power_card, 1)

        # 右卡：教务系统
        jw_card = ThemedCardWidget(self)
        self._cards.append(jw_card)
        jl = QVBoxLayout(jw_card)
        jl.setContentsMargins(14, 7, 14, 7)
        jl.setSpacing(5)

        jw_hdr = QHBoxLayout()
        jw_hdr.setSpacing(6)
        jw_ic = IconWidget(FIF.EDUCATION, jw_card)
        jw_ic.setFixedSize(16, 16)
        jw_hdr.addWidget(jw_ic, 0, Qt.AlignVCenter)
        jw_title = StrongBodyLabel("教务系统", jw_card)
        self._primary_labels.append(jw_title)
        jw_hdr.addWidget(jw_title)
        jw_hdr.addStretch(1)
        self.btnJwClearCache = PushButton(FIF.DELETE, "清缓存", jw_card)
        self.btnJwClearCache.clicked.connect(self._clear_jw_cache)
        self._ensure_btn_min_width(self.btnJwClearCache)
        jw_hdr.addWidget(self.btnJwClearCache)
        self.btnJwWeb = PushButton(FIF.GLOBE, "网页", jw_card)
        self.btnJwWeb.clicked.connect(self._open_jw_web)
        self._ensure_btn_min_width(self.btnJwWeb)
        jw_hdr.addWidget(self.btnJwWeb)
        jl.addLayout(jw_hdr)
        jl.addWidget(self._make_h_divider(jw_card))

        jw_row = QHBoxLayout()
        jw_row.setContentsMargins(0, 0, 0, 0)
        jw_row.setSpacing(6)
        jw_poll_lbl = BodyLabel("出分", jw_card)
        self._primary_labels.append(jw_poll_lbl)
        jw_row.addWidget(jw_poll_lbl)
        self._jw_tip = CaptionLabel("不含分数", jw_card)
        self._secondary_labels.append(self._jw_tip)
        jw_row.addWidget(self._jw_tip)
        jw_row.addStretch(1)
        self.cmbJwPoll = self._make_combo(jw_card, JW_POLL_OPTIONS)
        self.cmbJwPoll.setMinimumWidth(116)
        jw_row.addWidget(self.cmbJwPoll)
        jl.addLayout(jw_row)
        mid_grid.addWidget(jw_card, 1)

        root.addLayout(mid_grid, 0)

        # ── 第五行：MYSTU 课程平台 全宽紧凑卡片 ──
        mystu_card = ThemedCardWidget(self)
        self._cards.append(mystu_card)
        msl = QHBoxLayout(mystu_card)
        msl.setContentsMargins(14, 6, 14, 6)
        msl.setSpacing(8)

        ms_ic = IconWidget(FIF.BOOK_SHELF, mystu_card)
        ms_ic.setFixedSize(16, 16)
        msl.addWidget(ms_ic, 0, Qt.AlignVCenter)
        ms_title = StrongBodyLabel("MYSTU", mystu_card)
        self._primary_labels.append(ms_title)
        msl.addWidget(ms_title)

        ms_poll_lbl = CaptionLabel("检查", mystu_card)
        self._secondary_labels.append(ms_poll_lbl)
        msl.addWidget(ms_poll_lbl)
        self.cmbMystuPoll = self._make_combo(mystu_card, MYSTU_POLL_OPTIONS)
        self.cmbMystuPoll.setMinimumWidth(116)
        msl.addWidget(self.cmbMystuPoll)

        msl.addWidget(self._make_v_divider(mystu_card))
        self.lblMystuDir = CaptionLabel("课件目录", mystu_card)
        self._secondary_labels.append(self.lblMystuDir)
        msl.addWidget(self.lblMystuDir, 1)
        self.btnMystuDir = PushButton(FIF.FOLDER, "选择目录", mystu_card)
        self.btnMystuDir.clicked.connect(self._choose_mystu_dir)
        self._ensure_btn_min_width(self.btnMystuDir)
        msl.addWidget(self.btnMystuDir)

        self.btnMystuClearCache = PushButton(FIF.DELETE, "清缓存", mystu_card)
        self.btnMystuClearCache.clicked.connect(self._clear_mystu_cache)
        self._ensure_btn_min_width(self.btnMystuClearCache)
        msl.addWidget(self.btnMystuClearCache)
        self.btnMystuWeb = PushButton(FIF.GLOBE, "网页", mystu_card)
        self.btnMystuWeb.clicked.connect(self._open_mystu_web)
        self._ensure_btn_min_width(self.btnMystuWeb)
        msl.addWidget(self.btnMystuWeb)

        root.addWidget(mystu_card, 0)

        # 避免空间紧张（如 800×600）时表单卡片被压缩，由底部可滚动记录区吸收高度变化
        for card in self._cards:
            card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Minimum)

        # ── 第六行：弹性底部卡片（最近桌面通知记录，四栏展示） ──
        log_card = ThemedCardWidget(self)
        self._cards.append(log_card)
        ll = QVBoxLayout(log_card)
        ll.setContentsMargins(14, 6, 14, 6)
        ll.setSpacing(4)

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
        self._log_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self._log_scroll.setMinimumHeight(40)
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

        log_cols.addWidget(self._make_v_divider(log_body))

        jw_col_w = QWidget(log_body)
        jw_col_w.setStyleSheet("background: transparent;")
        jw_col = QVBoxLayout(jw_col_w)
        jw_col.setContentsMargins(0, 0, 0, 0)
        jw_col.setSpacing(6)
        jw_log_hdr = BodyLabel("教务出分", jw_col_w)
        self._primary_labels.append(jw_log_hdr)
        jw_col.addWidget(jw_log_hdr)
        self._jw_log_container = QVBoxLayout()
        self._jw_log_container.setContentsMargins(0, 0, 0, 0)
        self._jw_log_container.setSpacing(4)
        jw_col.addLayout(self._jw_log_container)
        jw_col.addStretch(1)
        log_cols.addWidget(jw_col_w, 1)

        log_cols.addWidget(self._make_v_divider(log_body))

        mystu_col_w = QWidget(log_body)
        mystu_col_w.setStyleSheet("background: transparent;")
        mystu_col = QVBoxLayout(mystu_col_w)
        mystu_col.setContentsMargins(0, 0, 0, 0)
        mystu_col.setSpacing(6)
        mystu_log_hdr = BodyLabel("MYSTU 提醒", mystu_col_w)
        self._primary_labels.append(mystu_log_hdr)
        mystu_col.addWidget(mystu_log_hdr)
        self._mystu_log_container = QVBoxLayout()
        self._mystu_log_container.setContentsMargins(0, 0, 0, 0)
        self._mystu_log_container.setSpacing(4)
        mystu_col.addLayout(self._mystu_log_container)
        mystu_col.addStretch(1)
        log_cols.addWidget(mystu_col_w, 1)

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

    def _make_setting_row(self, parent: QWidget, title: str, desc: str, control: QWidget) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)

        left = QVBoxLayout()
        left.setContentsMargins(0, 0, 0, 0)
        left.setSpacing(1)
        lbl_t = BodyLabel(title, parent)
        self._primary_labels.append(lbl_t)
        left.addWidget(lbl_t)
        if desc:
            lbl_d = CaptionLabel(desc, parent)
            self._secondary_labels.append(lbl_d)
            left.addWidget(lbl_d)

        row.addLayout(left, 1)
        control.setMinimumWidth(152)
        row.addWidget(control, 0, Qt.AlignVCenter)
        return row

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

    def _resolve_panel_cfg_path(self):
        """测试仅 patch oa_module/mail_module.PLUGIN_CFG 时自动跟随临时配置，避免污染仓库 config.toml。"""
        base = config_store.PLUGIN_CFG
        if oa_module.PLUGIN_CFG != base:
            return oa_module.PLUGIN_CFG
        if mail_module.PLUGIN_CFG != base:
            return mail_module.PLUGIN_CFG
        return base

    def _resolve_jw_cfg_path(self):
        """测试仅 patch oa_module/mail_module.PLUGIN_CFG 时自动跟随临时配置，避免污染仓库 config.toml。"""
        base = config_store.PLUGIN_CFG
        if jw_module.jw_client.PLUGIN_CFG != base:
            return jw_module.jw_client.PLUGIN_CFG
        if oa_module.PLUGIN_CFG != base:
            return oa_module.PLUGIN_CFG
        if mail_module.PLUGIN_CFG != base:
            return mail_module.PLUGIN_CFG
        return jw_module.jw_client.PLUGIN_CFG

    def _resolve_mystu_cfg_path(self):
        base = config_store.PLUGIN_CFG
        if mystu_module.mystu_client.PLUGIN_CFG != base:
            return mystu_module.mystu_client.PLUGIN_CFG
        if oa_module.PLUGIN_CFG != base:
            return oa_module.PLUGIN_CFG
        if mail_module.PLUGIN_CFG != base:
            return mail_module.PLUGIN_CFG
        return mystu_module.mystu_client.PLUGIN_CFG

    def _open_jw_web(self):
        cli = getattr(self.plugin, "jw_client", None)
        url = cli.resolve_web_url(jw_module.JW_HOME_URL) if cli is not None else jw_module.JW_HOME_URL
        webbrowser.open(url)

    def _open_mystu_web(self):
        cli = getattr(self.plugin, "mystu_client", None)
        url = cli.resolve_web_url(mystu_module.MYSTU_BASE_URL) if cli is not None else mystu_module.MYSTU_BASE_URL
        webbrowser.open(url)

    def _choose_mystu_dir(self):
        cur = self._mystu_download_dir or mystu_module._get_download_dir(cfg_path=self._resolve_mystu_cfg_path())
        picked = QFileDialog.getExistingDirectory(self.window(), "选择 MYSTU 课件同步目录", cur)
        if not picked:
            return
        self._mystu_download_dir = picked
        self._refresh_mystu_dir_label()
        self._update_dirty_state()

    def _refresh_mystu_dir_label(self):
        path_str = self._mystu_download_dir or mystu_module._get_download_dir(cfg_path=self._resolve_mystu_cfg_path())
        p = Path(path_str)
        self.lblMystuDir.setText(p.name if len(path_str) > 22 else path_str)
        self.lblMystuDir.setToolTip(path_str)

    def _clear_jw_cache(self):
        store = getattr(self.plugin, "jw_store", None)
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        if store is None:
            show_toast("warning", "无缓存", "教务离线缓存未启用", parent=self.window(), logger=logger)
            return
        acc = self.plugin.get_current_account() if callable(getattr(self.plugin, "get_current_account", None)) else {}
        name = str((acc or {}).get("name") or "").strip()
        removed = store.clear_account(name) if name else 0
        if hasattr(self.plugin, "_jw_cache"):
            self.plugin._jw_cache = None
        cli = getattr(self.plugin, "jw_client", None)
        reset_fn = getattr(cli, "reset_session", None) if cli is not None else None
        if callable(reset_fn):
            try:
                reset_fn()
            except Exception:
                pass
        win = getattr(self.plugin, "_panel_win", None)
        if win is not None:
            try:
                if not getattr(win, "_closed", True):
                    jw_page = win.get_page("jw")
                    if jw_page is not None and callable(getattr(jw_page, "on_account_changed", None)):
                        jw_page.on_account_changed(is_active=False, defer_load=False)
            except RuntimeError:
                pass
        notify_fn = getattr(self.plugin, "_notify_host_changed", None)
        if callable(notify_fn):
            try:
                notify_fn()
            except Exception:
                pass
        show_toast("success", "已清空缓存", f"已清理当前账号 {removed} 份教务离线快照", parent=self.window(), logger=logger)

    def _clear_mystu_cache(self):
        store = getattr(self.plugin, "mystu_store", None)
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        if store is None:
            show_toast("warning", "无缓存", "MYSTU 离线缓存未启用", parent=self.window(), logger=logger)
            return
        acc = self.plugin.get_current_account() if callable(getattr(self.plugin, "get_current_account", None)) else {}
        name = str((acc or {}).get("name") or "").strip()
        removed = store.clear_account(name) if name else 0
        if hasattr(self.plugin, "_mystu_cache"):
            self.plugin._mystu_cache = None
        cli = getattr(self.plugin, "mystu_client", None)
        reset_fn = getattr(cli, "reset_session", None) if cli is not None else None
        if callable(reset_fn):
            try:
                reset_fn()
            except Exception:
                pass
        win = getattr(self.plugin, "_panel_win", None)
        if win is not None:
            try:
                if not getattr(win, "_closed", True):
                    ms_page = win.get_page("mystu")
                    if ms_page is not None and callable(getattr(ms_page, "on_account_changed", None)):
                        ms_page.on_account_changed(is_active=False, defer_load=False)
            except RuntimeError:
                pass
        notify_fn = getattr(self.plugin, "_notify_host_changed", None)
        if callable(notify_fn):
            try:
                notify_fn()
            except Exception:
                pass
        show_toast("success", "已清空缓存", f"已清理当前账号 {removed} 份 MYSTU 离线快照", parent=self.window(), logger=logger)

    def _current_state(self) -> tuple[str, int, int, int, int, int, int, int, str]:
        default_mod = str(self.cmbDefaultModule.currentData() or config_store.DEFAULT_MODULE)
        oa_poll = int(self.cmbOaPoll.currentData() or 0)
        oa_ps = int(self.cmbOaPagesize.currentData() or 0)
        oa_scope = int(
            self.cmbOaScope.currentData()
            if self.cmbOaScope.currentData() is not None
            else oa_module.DEFAULT_SEARCH_SCOPE
        )
        mail_poll = int(self.cmbMailPoll.currentData() or 0)
        mail_ps = int(self.cmbMailPagesize.currentData() or 0)
        jw_poll = int(self.cmbJwPoll.currentData() or 0)
        ms_poll = int(
            self.cmbMystuPoll.currentData()
            if self.cmbMystuPoll.currentData() is not None
            else mystu_module.DEFAULT_POLL_MINUTES
        )
        return (default_mod, oa_poll, oa_ps, oa_scope, mail_poll, mail_ps, jw_poll, ms_poll, self._mystu_download_dir)

    def _update_dirty_state(self):
        if self._saved_state is None:
            self.pillDirty.setVisible(False)
            return
        self.pillDirty.setVisible(self._current_state() != self._saved_state)

    def load_from_config(self):
        for cmb in self._combos:
            cmb.blockSignals(True)
        try:
            panel_cfg = self._resolve_panel_cfg_path()
            self._select_combo_data(
                self.cmbDefaultModule,
                config_store.get_default_module_pref(cfg_path=panel_cfg),
            )

            self._select_combo_data(self.cmbOaPoll, oa_module._get_poll_minutes())
            oa_ps_val = 0 if oa_module._is_auto_pagesize() else oa_module._get_pagesize()
            self._select_combo_data(self.cmbOaPagesize, oa_ps_val)
            self._select_combo_data(self.cmbOaScope, oa_module._get_search_scope())

            self._select_combo_data(self.cmbMailPoll, mail_module._get_poll_minutes())
            mail_ps_val = 0 if mail_module._is_auto_pagesize() else mail_module._get_pagesize()
            self._select_combo_data(self.cmbMailPagesize, mail_ps_val)

            jw_cfg = self._resolve_jw_cfg_path()
            self._select_combo_data(self.cmbJwPoll, jw_module._get_poll_minutes(cfg_path=jw_cfg))

            ms_cfg = self._resolve_mystu_cfg_path()
            self._select_combo_data(self.cmbMystuPoll, mystu_module._get_poll_minutes(cfg_path=ms_cfg))
            self._mystu_download_dir = mystu_module._get_download_dir(cfg_path=ms_cfg)
            self._refresh_mystu_dir_label()
        finally:
            for cmb in self._combos:
                cmb.blockSignals(False)

        self._saved_state = self._current_state()
        self._loaded_cfg_revs = self._cfg_revisions()
        self.pillDirty.setVisible(False)
        self._refresh_logs()

    def _cfg_revisions(self) -> tuple:
        paths = (
            self._resolve_panel_cfg_path(),
            oa_module.PLUGIN_CFG,
            mail_module.PLUGIN_CFG,
            self._resolve_jw_cfg_path(),
            self._resolve_mystu_cfg_path(),
        )
        revs = []
        for p in paths:
            try:
                revs.append(config_store.cfg_obj(p).get_revision())
            except Exception:
                revs.append(-1)
        return tuple(revs)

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
            lbl = QLabel(empty_text, parent)
            lbl.setStyleSheet(f"color: {sec_c}; font-size: 12px; background: transparent;")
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
            lbl_ts = QLabel(ts_short or "--", row)
            lbl_ts.setFixedWidth(74)
            lbl_ts.setStyleSheet(f"color: {sec_c}; font-size: 12px; background: transparent;")
            self._log_time_labels.append(lbl_ts)
            rl.addWidget(lbl_ts, 0, Qt.AlignTop)

            title = str(it.get("title") or "(无标题)").strip()
            lbl_title = QLabel(title, row)
            lbl_title.setWordWrap(True)
            lbl_title.setToolTip(f"[{ts}] {title}" if ts else title)
            lbl_title.setStyleSheet(f"color: {text_c}; font-size: 12px; background: transparent;")
            self._log_title_labels.append(lbl_title)
            rl.addWidget(lbl_title, 1)
            layout.addWidget(row)

    def _refresh_logs(self):
        oa_logs = oa_module._load_notify_log()[-_LOG_DISPLAY_LIMIT:]
        mail_logs = mail_module._load_notify_log()[-_LOG_DISPLAY_LIMIT:]
        jw_cfg = self._resolve_jw_cfg_path()
        jw_logs = jw_module._load_notify_log(cfg_path=jw_cfg)[-_LOG_DISPLAY_LIMIT:]
        ms_cfg = self._resolve_mystu_cfg_path()
        ms_logs = mystu_module._load_notify_log(cfg_path=ms_cfg)[-_LOG_DISPLAY_LIMIT:]

        logs_sig = tuple(
            tuple((str(it.get("time") or ""), str(it.get("title") or "")) for it in group)
            for group in (oa_logs, mail_logs, jw_logs, ms_logs)
        )
        if logs_sig == self._last_logs_sig:
            return
        self._last_logs_sig = logs_sig

        self._log_time_labels.clear()
        self._log_title_labels.clear()
        self._clear_layout(self._oa_log_container)
        self._clear_layout(self._mail_log_container)
        self._clear_layout(self._jw_log_container)
        self._clear_layout(self._mystu_log_container)

        self._populate_log_column(self._oa_log_container, oa_logs, "暂无 OA 通知记录")
        self._populate_log_column(self._mail_log_container, mail_logs, "暂无邮件通知记录")
        self._populate_log_column(self._jw_log_container, jw_logs, "暂无教务出分记录")
        self._populate_log_column(self._mystu_log_container, ms_logs, "暂无 MYSTU 提醒记录")

        total = len(oa_logs) + len(mail_logs) + len(jw_logs) + len(ms_logs)
        self.pillLogCount.set_state(f"{total} 条", "info" if total > 0 else "muted")
        self.btnClearLog.setEnabled(total > 0)

    def _clear_logs(self):
        jw_cfg = self._resolve_jw_cfg_path()
        ms_cfg = self._resolve_mystu_cfg_path()
        if oa_module.PLUGIN_CFG == mail_module.PLUGIN_CFG == jw_cfg == ms_cfg:
            oa_module._cfg_obj().write_many(
                {"notify": {"oa_log_json": "[]", "mail_log_json": "[]", "jw_log_json": "[]", "mystu_log_json": "[]"}},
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
            config_store.set_cfg_many(
                {"notify": {"jw_log_json": "[]"}},
                cfg_path=jw_cfg,
                fsync=False,
            )
            config_store.set_cfg_many(
                {"notify": {"mystu_log_json": "[]"}},
                cfg_path=ms_cfg,
                fsync=False,
            )
        self._refresh_logs()
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        show_toast("success", "已清空", "桌面通知记录已清空", parent=self.window(), logger=logger)

    def _on_save(self):
        default_mod, oa_poll, oa_ps, oa_scope, mail_poll, mail_ps, jw_poll, ms_poll, ms_dir = self._current_state()
        panel_cfg = self._resolve_panel_cfg_path()
        panel_updates = {"default_module": default_mod}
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

        jw_cfg = self._resolve_jw_cfg_path()
        jw_updates = {"poll_minutes": jw_poll}

        ms_cfg = self._resolve_mystu_cfg_path()
        ms_updates = {"poll_minutes": ms_poll, "download_dir": ms_dir}

        if oa_module.PLUGIN_CFG == mail_module.PLUGIN_CFG == jw_cfg == ms_cfg == panel_cfg:
            oa_module._cfg_obj().write_many(
                {
                    "panel": panel_updates,
                    "oa": oa_updates,
                    "mail": mail_updates,
                    "jw": jw_updates,
                    "mystu": ms_updates,
                },
                reload_first=False,
            )
        else:
            config_store.set_cfg_many({"panel": panel_updates}, cfg_path=panel_cfg)
            oa_module._cfg_obj().write_many({"oa": oa_updates}, reload_first=False)
            mail_module._cfg_obj().write_many({"mail": mail_updates}, reload_first=False)
            config_store.set_cfg_many({"jw": jw_updates}, cfg_path=jw_cfg)
            config_store.set_cfg_many({"mystu": ms_updates}, cfg_path=ms_cfg)

        self._saved_state = (default_mod, oa_poll, oa_ps, oa_scope, mail_poll, mail_ps, jw_poll, ms_poll, ms_dir)
        self._loaded_cfg_revs = self._cfg_revisions()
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
            lbl.setStyleSheet(f"color: {sec_c}; font-size: 12px; background: transparent;")
        for lbl in self._log_title_labels:
            lbl.setStyleSheet(f"color: {text_c}; font-size: 12px; background: transparent;")

    def on_activated(self):
        if self._loaded_cfg_revs is not None and self._loaded_cfg_revs == self._cfg_revisions():
            self._refresh_logs()
            return
        self.load_from_config()

    def dispose(self):
        pass
