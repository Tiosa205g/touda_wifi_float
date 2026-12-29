"""大物实验助手主窗口（双标签分页架构：防挤压错位、防抖搜索、cid 图片零重复解码、无阻塞异步保存与 64 位安全置顶）。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
from typing import Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QScrollArea, QSizePolicy,
    QStackedWidget, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel, CaptionLabel, FlowLayout, FluentIcon as FIF,
    LineEdit, PrimaryPushButton, PushButton, SegmentedWidget,
    StrongBodyLabel, SwitchButton, TogglePushButton,
)

from plugin_sdk import RichHtmlBrowser
from ui.components.frameless_dialog import (
    FramelessDialog, _remove_native_border, _theme_colors, show_toast,
)
from ui.components.settings_cards import StatusPill, ThemedCardWidget
from ui.theme import get_palette

from .parser import ParsedPaper, ParsedReportScore, render_paper_rich

_HWND_TOPMOST = ctypes.c_void_p(-1)
_HWND_NOTOPMOST = ctypes.c_void_p(-2)
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010


class PhysicsLabDialog(FramelessDialog):
    """大物实验助手无边框独立窗口。"""

    def __init__(self, plugin, parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self._disposed = False
        self._busy = False
        self._pinned = False
        self._refreshing = False
        self._last_render_sig: Optional[tuple] = None
        self._theme_hdrs: list[QLabel] = []
        self._theme_secs: list[QLabel] = []
        self._theme_cards: list[ThemedCardWidget] = []

        self.setWindowTitle("大物实验助手")
        self._title_label.setText("大物实验助手")

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._apply_paper_filter)

        self._build_ui(parent)
        self._load_cfg_into_ui()
        self._render_status(self.plugin.get_status_snapshot())
        self._render_score(self.plugin.get_latest_score())
        self._render_paper(self.plugin.get_latest_paper())

        self._timer = QTimer(self)
        self._timer.setInterval(2500)
        self._timer.timeout.connect(self._refresh_status_async)
        self._timer.start()

        QTimer.singleShot(50, self._refresh_status_async)

    @staticmethod
    def _configure_wrap_label(label: QLabel) -> QLabel:
        """启用自动换行并忽略单行最小宽约束，确保窄窗下高度按宽度正确展开且不裁切。"""
        label.setWordWrap(True)
        sp = label.sizePolicy()
        sp.setHorizontalPolicy(QSizePolicy.Ignored)
        sp.setVerticalPolicy(QSizePolicy.Preferred)
        sp.setHeightForWidth(True)
        label.setSizePolicy(sp)
        return label

    def _make_card(self, parent: QWidget) -> ThemedCardWidget:
        card = ThemedCardWidget(parent)
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._theme_cards.append(card)
        return card

    def _build_ui(self, parent=None):
        _, text_color, sec_color, _ = _theme_colors()
        p = get_palette()
        border = str(p["dialog_border"])

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(10)

        # ── 1. 顶部状态与快捷操作卡片（两行结构，避免与长文案争抢宽度） ──
        top_card = self._make_card(root)
        top_lay = QVBoxLayout(top_card)
        top_lay.setContentsMargins(14, 10, 14, 10)
        top_lay.setSpacing(8)

        status_row = QHBoxLayout()
        status_row.setSpacing(8)
        self.pillState = StatusPill("初始化中", "info", top_card)
        self.lblSummary = self._configure_wrap_label(BodyLabel("正在读取监听状态…", top_card))
        status_row.addWidget(self.pillState, 0, Qt.AlignVCenter)
        status_row.addWidget(self.lblSummary, 1)
        top_lay.addLayout(status_row)

        act_wrap = QWidget(top_card)
        act_wrap.setStyleSheet("background: transparent;")
        act_flow = FlowLayout(act_wrap, needAni=False)
        act_flow.setContentsMargins(0, 0, 0, 0)
        act_flow.setHorizontalSpacing(8)
        act_flow.setVerticalSpacing(6)

        self.btnPin = TogglePushButton(FIF.PIN, "置顶", act_wrap)
        self.btnPin.toggled.connect(self._on_pin_toggled)
        self.btnClear = PushButton(FIF.DELETE, "清空当前", act_wrap)
        self.btnClear.clicked.connect(self._on_clear_clicked)
        act_flow.addWidget(self.btnPin)
        act_flow.addWidget(self.btnClear)
        top_lay.addWidget(act_wrap)
        root_lay.addWidget(top_card)

        # ── 2. 分页导航（答案与成绩 / 监听设置） ──
        self.pivot = SegmentedWidget(root)
        self.pivot.addItem("viewer", "答案与成绩", onClick=lambda: self._switch_tab("viewer"))
        self.pivot.addItem("settings", "监听设置", onClick=lambda: self._switch_tab("settings"))
        root_lay.addWidget(self.pivot)

        self.stack = QStackedWidget(root)
        self.stack.setStyleSheet("background: transparent;")
        self._page_viewer = self._build_viewer_page(text_color, sec_color, border, p)
        self._page_settings = self._build_settings_page(text_color, sec_color)
        self.stack.addWidget(self._page_viewer)
        self.stack.addWidget(self._page_settings)
        root_lay.addWidget(self.stack, 1)

        self.add_content(root, 1)

        self.btnClose = PushButton("关闭", self._outer)
        self.btnClose.clicked.connect(self.accept)
        self.add_buttons(self.btnClose)

        self.pivot.setCurrentItem("viewer")
        self.stack.setCurrentWidget(self._page_viewer)

        self.fit_initial_size(760, 680, min_w=540, min_h=540, parent=parent)
        self.disable_auto_default()

    def _build_viewer_page(self, text_color: str, sec_color: str, border: str, palette: dict) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        # 报告机改分数卡片（两行排版，确保窄窗下绝不截断）
        score_card = self._make_card(page)
        score_lay = QVBoxLayout(score_card)
        score_lay.setContentsMargins(14, 10, 14, 10)
        score_lay.setSpacing(4)

        self.lblScoreBadge = self._configure_wrap_label(StrongBodyLabel("暂未捕获报告分数", score_card))
        self.lblScoreBadge.setStyleSheet(f"color: {text_color}; font-size: 14px; background: transparent;")
        self._theme_hdrs.append(self.lblScoreBadge)

        self.lblScoreMeta = self._configure_wrap_label(
            CaptionLabel('提交实验报告并收到 {"Score":...} 响应后自动更新（仅纯内存保留最新一条）', score_card)
        )
        self.lblScoreMeta.setStyleSheet(f"color: {sec_color}; background: transparent;")
        self._theme_secs.append(self.lblScoreMeta)

        score_lay.addWidget(self.lblScoreBadge)
        score_lay.addWidget(self.lblScoreMeta)
        lay.addWidget(score_card)

        # 预习答案工具栏（元信息一行 + 搜索与开关一行）
        toolbar = QVBoxLayout()
        toolbar.setContentsMargins(2, 0, 2, 0)
        toolbar.setSpacing(6)

        self.lblPaperMeta = self._configure_wrap_label(CaptionLabel("等待捕获预习试卷…", page))
        self.lblPaperMeta.setStyleSheet(f"color: {sec_color}; background: transparent;")
        self._theme_secs.append(self.lblPaperMeta)
        toolbar.addWidget(self.lblPaperMeta)

        ctrl_row = QHBoxLayout()
        ctrl_row.setSpacing(10)
        self.editSearch = LineEdit(page)
        self.editSearch.setMinimumWidth(0)
        self.editSearch.setPlaceholderText("搜索题干 / 答案 / 题号…")
        self.editSearch.setClearButtonEnabled(True)
        self.editSearch.textChanged.connect(self._on_search_text_changed)
        ctrl_row.addWidget(self.editSearch, 1)

        lbl_compact = CaptionLabel("仅看答案", page)
        lbl_compact.setStyleSheet(f"color: {sec_color}; background: transparent;")
        self._theme_secs.append(lbl_compact)
        self.swCompact = SwitchButton(page)
        self.swCompact.setOnText("开")
        self.swCompact.setOffText("关")
        self.swCompact.checkedChanged.connect(self._apply_paper_filter)
        ctrl_row.addWidget(lbl_compact, 0, Qt.AlignVCenter)
        ctrl_row.addWidget(self.swCompact, 0, Qt.AlignVCenter)
        toolbar.addLayout(ctrl_row)
        lay.addLayout(toolbar)

        self.answerView = RichHtmlBrowser(page, bg_name="phys_img")
        self.answerView.setStyleSheet(
            f"QTextBrowser {{ background: #ffffff; color: #1f1f1f;"
            f" border: 1px solid {border}; border-radius: 6px; padding: 10px;"
            f" selection-background-color: {palette['accent']}; }}"
        )
        # 纵向采用 Ignored + 0 最小高度：正常尺寸下按 stretch=1 占满剩余空间，
        # 窄窗下即使上方多行换行文案动态撑高，也能平滑让出高度而不越界裁切
        self.answerView.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.answerView.setMinimumHeight(0)
        lay.addWidget(self.answerView, 1)
        return page

    def _build_settings_page(self, text_color: str, sec_color: str) -> QWidget:
        scroll = QScrollArea(self.stack)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        try:
            scroll.viewport().setStyleSheet("background: transparent;")
        except Exception:
            pass

        body = QWidget(scroll)
        body.setStyleSheet("background: transparent;")
        vbox = QVBoxLayout(body)
        vbox.setContentsMargins(2, 2, 6, 4)
        vbox.setSpacing(12)

        cfg_card = self._make_card(body)
        cfg_lay = QVBoxLayout(cfg_card)
        cfg_lay.setContentsMargins(16, 14, 16, 14)
        cfg_lay.setSpacing(12)

        cfg_hdr = self._configure_wrap_label(StrongBodyLabel("监听与弹出设置", cfg_card))
        cfg_hdr.setStyleSheet(f"color: {text_color}; font-size: 14px; background: transparent;")
        self._theme_hdrs.append(cfg_hdr)
        cfg_lay.addWidget(cfg_hdr)

        host_row = QHBoxLayout()
        host_row.setSpacing(10)
        lbl_host = BodyLabel("目标主机", cfg_card)
        self.editHosts = LineEdit(cfg_card)
        self.editHosts.setMinimumWidth(0)
        self.editHosts.setPlaceholderText("多个 IP/域名用逗号分隔，默认 192.168.70.28")
        host_row.addWidget(lbl_host, 0, Qt.AlignVCenter)
        host_row.addWidget(self.editHosts, 1)
        cfg_lay.addLayout(host_row)

        self.swDirectIntercept = self._make_switch_row(
            cfg_lay, cfg_card,
            "校内直连模式定向捕获",
            "直连模式下仅对目标实验服务器做 HTTP 定向监听（含本地局域网 IP），其余流量保持透传",
            sec_color,
        )
        self.swAutoPopup = self._make_switch_row(
            cfg_lay, cfg_card,
            "捕获后自动弹出窗口",
            "关闭后仅发右下角通知卡片，点击通知或从控制台手动打开",
            sec_color,
        )
        self.swAllowLan = self._make_switch_row(
            cfg_lay, cfg_card,
            "允许局域网设备流量触发捕获（默认关闭）",
            "仅在局域网共享代理且希望其他设备也触发捕获时开启",
            sec_color,
        )

        save_row = QHBoxLayout()
        save_row.addStretch(1)
        self.btnSaveCfg = PrimaryPushButton(FIF.SAVE, "保存并应用", cfg_card)
        self.btnSaveCfg.clicked.connect(self._on_save_clicked)
        save_row.addWidget(self.btnSaveCfg)
        cfg_lay.addLayout(save_row)
        vbox.addWidget(cfg_card)

        note_card = self._make_card(body)
        note_lay = QVBoxLayout(note_card)
        note_lay.setContentsMargins(16, 12, 16, 12)
        note_lay.setSpacing(4)
        note_hdr = self._configure_wrap_label(StrongBodyLabel("说明", note_card))
        note_hdr.setStyleSheet(f"color: {text_color}; font-size: 13px; background: transparent;")
        self._theme_hdrs.append(note_hdr)
        note_txt = self._configure_wrap_label(
            CaptionLabel(
                "本插件仅通过 WebVPN 代理内核被动捕获 FindPaperContentByPaperID 预习试卷与 "
                '{"Score":...} 机改成绩响应，不发起任何主动请求、不需要配置学号。'
                "所有试卷与图片均仅保存在运行期内存中，关闭/禁用后自动释放。",
                note_card,
            )
        )
        note_txt.setStyleSheet(f"color: {sec_color}; background: transparent;")
        self._theme_secs.append(note_txt)
        note_lay.addWidget(note_hdr)
        note_lay.addWidget(note_txt)
        vbox.addWidget(note_card)

        vbox.addStretch(1)
        scroll.setWidget(body)
        return scroll

    def _switch_tab(self, key: str):
        target = self._page_settings if key == "settings" else self._page_viewer
        self.pivot.setCurrentItem(key)
        self.stack.setCurrentWidget(target)

    def _make_switch_row(self, parent_lay: QVBoxLayout, card: QWidget, title: str, desc: str, sec_color: str) -> SwitchButton:
        row_widget = QWidget(card)
        row_widget.setStyleSheet("background: transparent;")
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(0, 2, 0, 2)
        row.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(2)
        t_lbl = self._configure_wrap_label(BodyLabel(title, row_widget))
        d_lbl = self._configure_wrap_label(CaptionLabel(desc, row_widget))
        d_lbl.setStyleSheet(f"color: {sec_color}; background: transparent;")
        self._theme_secs.append(d_lbl)
        left.addWidget(t_lbl)
        left.addWidget(d_lbl)

        sw = SwitchButton(row_widget)
        sw.setOnText("开")
        sw.setOffText("关")
        row.addLayout(left, 1)
        row.addWidget(sw, 0, Qt.AlignVCenter)
        parent_lay.addWidget(row_widget)
        return sw

    def _on_theme_changed(self):
        _, text_color, sec_color, _ = _theme_colors()
        p = get_palette()
        try:
            self.pillState.refresh_theme()
        except RuntimeError:
            pass
        for card in getattr(self, "_theme_cards", ()):
            try:
                card.update()
            except RuntimeError:
                pass
        for hdr in getattr(self, "_theme_hdrs", ()):
            try:
                hdr.setStyleSheet(f"color: {text_color}; font-size: 14px; background: transparent;")
            except RuntimeError:
                pass
        for lbl in getattr(self, "_theme_secs", ()):
            try:
                lbl.setStyleSheet(f"color: {sec_color}; background: transparent;")
            except RuntimeError:
                pass
        try:
            self.answerView.setStyleSheet(
                f"QTextBrowser {{ background: #ffffff; color: #1f1f1f;"
                f" border: 1px solid {p['dialog_border']}; border-radius: 6px; padding: 10px;"
                f" selection-background-color: {p['accent']}; }}"
            )
        except RuntimeError:
            pass

    def _load_cfg_into_ui(self):
        p = self.plugin
        self.editHosts.setText(", ".join(p.target_hosts))
        self.swDirectIntercept.setChecked(p.direct_mode_intercept)
        self.swAutoPopup.setChecked(p.auto_popup)
        self.swAllowLan.setChecked(p.allow_lan)

    # ── 状态与数据渲染 ──

    def _render_status(self, st: dict):
        state = st.get("state") or "idle"
        if state == "waiting_parent":
            self.pillState.set_state("等待主插件", "warning")
            self.lblSummary.setText("WebVPN全局代理主插件未启用，当前待机")
        elif state == "daemon_offline":
            self.pillState.set_state("内核未运行", "muted")
            self.lblSummary.setText("等待 WebVPN 代理内核启动后自动注册监听")
        elif state == "listening":
            hosts = ", ".join(st.get("target_hosts") or [])
            cnt = int(st.get("event_count") or 0)
            direct_txt = "直连定向:开" if st.get("direct_mode_intercept") else "直连定向:关"
            self.pillState.set_state("监听中", "success")
            self.lblSummary.setText(f"被动监听 {hosts} · {direct_txt} · 已捕获 {cnt} 次")
        elif st.get("last_error"):
            self.pillState.set_state("注册失败", "error")
            self.lblSummary.setText(str(st["last_error"]))
        else:
            self.pillState.set_state("等待注册", "info")
            self.lblSummary.setText(str(st.get("last_result") or "正在同步 Tap 监听规则…"))

    def _render_score(self, score: Optional[ParsedReportScore]):
        if score is None:
            self.lblScoreBadge.setText("暂未捕获报告分数")
            self.lblScoreMeta.setText('提交实验报告并收到 {"Score":...} 响应后自动更新（仅纯内存保留最新一条）')
            return
        self.lblScoreBadge.setText(f"最新实验报告机改成绩：{score.score_text} 分")
        extras = [
            f"{k}={v}"
            for k, v in score.raw_data.items()
            if str(k).lower() != "score" and v not in (None, "")
        ]
        meta_parts = []
        if score.captured_at:
            meta_parts.append(f"捕获时间 {score.captured_at}")
        if extras:
            meta_parts.append(" · ".join(extras[:4]))
        self.lblScoreMeta.setText(" · ".join(meta_parts) if meta_parts else "已捕获最新实验报告分数")

    def _render_paper(self, paper: Optional[ParsedPaper], *, force: bool = False):
        if paper is None:
            sig = ("empty",)
            if not force and sig == self._last_render_sig:
                return
            self._last_render_sig = sig
            self.lblPaperMeta.setText("等待捕获预习试卷（仅纯内存保留最新一份，不落盘）")
            self.answerView.show_message(
                "尚未捕获到大物实验预习试卷。\n\n"
                "请确保 WebVPN 全局代理内核已启动，然后直接打开预习客户端进入实验预习，"
                "本窗口会自动捕获 FindPaperContentByPaperID 响应并解析题目与图片。"
            )
            return
        compact = bool(self.swCompact.isChecked())
        keyword = self.editSearch.text().strip()
        sig = (id(paper), compact, keyword)
        if not force and sig == self._last_render_sig:
            return
        self._last_render_sig = sig
        html_str, attachments, shown, total = render_paper_rich(paper, compact=compact, keyword=keyword)
        meta = [paper.paper_name, f"显示 {shown}/{total} 题"]
        if paper.total_images > 0:
            meta.append(f"含 {paper.total_images} 张图")
        if paper.captured_at:
            meta.append(paper.captured_at)
        self.lblPaperMeta.setText(" · ".join(meta))
        self.answerView.show_content(html_str, attachments=attachments)

    def update_paper(self, paper: Optional[ParsedPaper]):
        if not self._disposed:
            self._render_paper(paper, force=True)

    def update_score(self, score: Optional[ParsedReportScore]):
        if not self._disposed:
            self._render_score(score)

    # ── 交互 ──

    def _on_search_text_changed(self, *_args):
        if self._disposed:
            return
        self._search_timer.start()

    def _apply_paper_filter(self, *_args):
        if self._disposed:
            return
        self._render_paper(self.plugin.get_latest_paper())

    def _set_pinned(self, pinned: bool):
        self._pinned = bool(pinned)
        applied_win32 = False
        if sys.platform == "win32" and self.isVisible():
            try:
                user32 = ctypes.windll.user32
                swp = user32.SetWindowPos
                swp.argtypes = [
                    wintypes.HWND,
                    ctypes.c_void_p,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    wintypes.UINT,
                ]
                swp.restype = wintypes.BOOL
                hwnd = int(self.winId())
                insert_after = _HWND_TOPMOST if self._pinned else _HWND_NOTOPMOST
                applied_win32 = bool(
                    swp(
                        hwnd, insert_after, 0, 0, 0, 0,
                        _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE,
                    )
                )
            except Exception:
                applied_win32 = False
        if not applied_win32:
            self.setWindowFlag(Qt.WindowStaysOnTopHint, self._pinned)
            if self.isVisible():
                self.show()
                _remove_native_border(self)
        self.btnPin.setText("已置顶" if self._pinned else "置顶")

    def _on_pin_toggled(self, checked: bool):
        self._set_pinned(checked)

    def _on_clear_clicked(self):
        self._search_timer.stop()
        self.plugin.clear_latest()
        self._render_score(None)
        self._render_paper(None, force=True)
        show_toast("info", "大物实验助手", "已清空当前内存中的试卷与分数", parent=self, logger=self.plugin.api.logger)

    def _on_save_clicked(self):
        if self._busy:
            return
        raw_hosts = self.editHosts.text().replace("，", ",")
        hosts = [h.strip() for h in raw_hosts.split(",") if h.strip()]
        updates = {
            "target_hosts": hosts or ["192.168.70.28"],
            "direct_mode_intercept": bool(self.swDirectIntercept.isChecked()),
            "auto_popup": bool(self.swAutoPopup.isChecked()),
            "allow_lan": bool(self.swAllowLan.isChecked()),
        }
        self._busy = True
        self.btnSaveCfg.setEnabled(False)
        from src.touda import run_bg

        def done(res):
            self._busy = False
            if self._disposed:
                return
            try:
                self.btnSaveCfg.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(res, tuple) and len(res) >= 2:
                ok, msg = bool(res[0]), str(res[1] or "")
            elif isinstance(res, Exception):
                ok, msg = False, str(res)
            else:
                ok, msg = False, str(res)
            show_toast(
                "success" if ok else "warning",
                "保存设置",
                msg,
                parent=self,
                logger=self.plugin.api.logger,
            )
            if ok:
                self._load_cfg_into_ui()
            self._render_status(self.plugin.get_status_snapshot())

        run_bg(
            lambda u=updates: self.plugin.save_and_apply_settings_bg(u),
            "保存并应用大物实验监听配置",
            done,
        )

    def _refresh_status_async(self):
        if self._disposed or self._refreshing or self._busy:
            return
        checker = getattr(self.plugin, "is_daemon_known_running", None)
        if callable(checker) and not checker():
            try:
                if self.isVisible():
                    self._render_status(self.plugin.get_status_snapshot())
            except RuntimeError:
                pass
            return
        self._refreshing = True
        from src.touda import run_bg

        def done(st):
            self._refreshing = False
            if self._disposed or not isinstance(st, dict):
                return
            try:
                if self.isVisible():
                    self._render_status(st)
            except RuntimeError:
                pass

        run_bg(self.plugin.fetch_status_snapshot, "大物实验助手状态刷新", done, log_level=None)

    def _cleanup(self):
        self._disposed = True
        if self._search_timer is not None:
            try:
                self._search_timer.stop()
            except Exception:
                pass
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer = None
        try:
            self.answerView.release_resources()
        except Exception:
            pass

    def closeEvent(self, event):
        self._cleanup()
        super().closeEvent(event)

    def reject(self):
        self._cleanup()
        super().reject()

    def accept(self):
        self._cleanup()
        super().accept()
