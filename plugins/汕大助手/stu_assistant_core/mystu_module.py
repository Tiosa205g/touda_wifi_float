"""汕大助手 · MYSTU 课程平台（作业与平时分 / 双源课件资料 / 课程动态）Fluent UI 模块。"""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import threading
from typing import Any, Optional
import webbrowser

import requests

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QCursor, QDesktopServices
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QSplitter,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    Action,
    BodyLabel,
    CaptionLabel,
    CardWidget,
    CheckBox,
    ComboBox,
    DropDownPushButton,
    FluentIcon as FIF,
    IndeterminateProgressBar,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    RoundMenu,
    ScrollArea,
    SegmentedWidget,
    StrongBodyLabel,
    SubtitleLabel,
    TableWidget,
    TransparentPushButton,
)

from src.touda import run_bg
from ui.components.frameless_dialog import FramelessDialog, show_toast
from ui.components.settings_cards import StatusPill, ThemedCardWidget, theme_palette

from . import mystu_client
from .table_utils import configure_table_columns
from .mystu_client import (
    DEFAULT_POLL_MINUTES,
    MYSTU_BASE_URL,
    MYSTU_POST_WEB_URL,
    MYSTU_V3_URL,
    MYSTU_WEB_SHORTCUTS,
    MOODLE_MY_URL,
    VALID_POLL_MINUTES,
    MystuClient,
    MystuSnapshotStore,
    MystuSystemError,
    _append_notify_log,
    _get_download_dir,
    _get_poll_minutes,
    _get_privacy_hidden,
    _load_notify_log,
    _set_download_dir,
    _set_poll_minutes,
    _set_privacy_hidden,
    build_mystu_summary,
    check_local_file_exists,
    diff_due_soon_assignments,
    diff_new_assignments,
    diff_new_posts,
    export_assignments_ics,
    match_mystu_course,
    normalize_assignment_status,
    resolve_sync_path,
    sanitize_filename,
)


_STATUS_PILL_TONE = {
    "graded": "success",
    "submitted": "info",
    "draft": "warning",
    "unsubmitted": "warning",
    "overdue": "error",
}

_STATUS_FILTERS = (
    ("all", "全部状态"),
    ("active", "待提交"),
    ("submitted", "已提交"),
    ("graded", "已评分"),
    ("overdue", "已逾期"),
)


def _ensure_btn_min_width(btn):
    btn.setMinimumWidth(max(btn.sizeHint().width(), btn.minimumSizeHint().width()))


def _mask_score(val: Any, hidden: bool) -> str:
    txt = str(val or "").strip()
    if not txt or txt in ("-", "--"):
        return "—"
    return "***" if hidden else txt


def _open_local_path(path: Path | str):
    p = Path(path)
    if not p.exists():
        return False
    try:
        if os.name == "nt":
            os.startfile(str(p))  # type: ignore[attr-defined]
            return True
    except Exception:
        pass
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))


def _status_summary_counts(assignments: list[dict[str, Any]]) -> tuple[int, int, int, int]:
    active = 0
    due48 = 0
    submitted = 0
    graded = 0
    for raw in assignments or []:
        a = normalize_assignment_status(raw)
        if a.get("is_graded"):
            graded += 1
        if a.get("is_submitted"):
            submitted += 1
        elif a.get("is_active_pending"):
            active += 1
            hrs = a.get("hours_left")
            if hrs is not None and hrs <= 48.0:
                due48 += 1
    return active, due48, submitted, graded


# =========================================================================
# 作业详情弹窗（纯只读 + 附件下载 + 一键跳转网页端提交）
# =========================================================================

class AssignmentDetailDialog(FramelessDialog):
    """查看 Moodle 作业（新版/2.2旧版）详情、提交文件、评分反馈与一键跳网页端提交。"""

    def __init__(
        self,
        plugin,
        assignment: dict[str, Any],
        *,
        privacy_hidden: bool = False,
        on_download=None,
        parent=None,
    ):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self.assignment = normalize_assignment_status(dict(assignment or {}))
        self._privacy_hidden = bool(privacy_hidden)
        self._on_download = on_download
        self._closed = False

        title = str(self.assignment.get("title") or "作业详情")
        self.setWindowTitle(title)
        self._title_label.setText("作业详情")

        p = theme_palette()
        sec_c = str(p["subtext"])
        text_c = str(p["text"])

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        lbl_t = SubtitleLabel(title, root)
        lbl_t.setWordWrap(True)
        hdr.addWidget(lbl_t, 1)
        st_code = str(self.assignment.get("status_code") or "unsubmitted")
        st_lbl = str(self.assignment.get("status_label") or "待提交")
        self._theme_sec_lbls: list[QLabel] = []
        self._theme_text_lbls: list[QLabel] = []
        self._status_pill = StatusPill(st_lbl, _STATUS_PILL_TONE.get(st_code, "muted"), root)
        hdr.addWidget(self._status_pill, 0, Qt.AlignTop)
        lay.addLayout(hdr)

        scroll = ScrollArea(root)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setStyleSheet("background: transparent;")
        body = QWidget(scroll)
        body.setStyleSheet("background: transparent;")
        blay = QVBoxLayout(body)
        blay.setContentsMargins(0, 0, 4, 0)
        blay.setSpacing(10)

        # 元信息卡片
        meta_card = ThemedCardWidget(body)
        ml = QGridLayout(meta_card)
        ml.setContentsMargins(14, 12, 14, 12)
        ml.setHorizontalSpacing(14)
        ml.setVerticalSpacing(7)

        rows = [
            ("所属课程", str(self.assignment.get("course_name") or "—")),
            ("作业类型", "Moodle 2.2 旧版作业" if self.assignment.get("kind") == "assignment22" else "Moodle 作业"),
            ("提交状态", str(self.assignment.get("submission_status") or st_lbl)),
            ("截止时间", " · ".join(x for x in (self.assignment.get("due_text"), self.assignment.get("countdown_text")) if x) or "未注明"),
        ]
        if self.assignment.get("open_text"):
            rows.append(("开放时间", str(self.assignment["open_text"])))
        if self.assignment.get("last_modified"):
            rows.append(("最后修改", str(self.assignment["last_modified"])))
        if self.assignment.get("grade"):
            rows.append(("批改成绩", _mask_score(self.assignment["grade"], self._privacy_hidden)))
        if self.assignment.get("grader"):
            rows.append(("批改人", str(self.assignment["grader"])))
        if self.assignment.get("graded_at"):
            rows.append(("批改时间", str(self.assignment["graded_at"])))

        for idx, (k, v) in enumerate(rows):
            lk = CaptionLabel(k, meta_card)
            lk.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._theme_sec_lbls.append(lk)
            lv = BodyLabel(v, meta_card)
            lv.setWordWrap(True)
            lv.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lv.setStyleSheet(f"color: {text_c}; background: transparent;")
            self._theme_text_lbls.append(lv)
            ml.addWidget(lk, idx, 0, Qt.AlignTop)
            ml.addWidget(lv, idx, 1)
        ml.setColumnStretch(1, 1)
        blay.addWidget(meta_card)

        # 作业要求
        desc = str(self.assignment.get("description") or "").strip()
        if desc:
            d_card = ThemedCardWidget(body)
            dl = QVBoxLayout(d_card)
            dl.setContentsMargins(14, 10, 14, 10)
            dl.setSpacing(6)
            dl.addWidget(StrongBodyLabel("作业要求", d_card))
            lbl_d = BodyLabel(desc, d_card)
            lbl_d.setWordWrap(True)
            lbl_d.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lbl_d.setStyleSheet(f"color: {text_c}; background: transparent;")
            self._theme_text_lbls.append(lbl_d)
            dl.addWidget(lbl_d)
            blay.addWidget(d_card)

        # 附件组（题目附件 / 已提交文件 / 反馈附件）
        for heading, field in (
            ("题目附件", "intro_files"),
            ("已提交文件", "submitted_files"),
            ("批改反馈附件", "feedback_files"),
        ):
            files = list(self.assignment.get(field) or [])
            if not files:
                continue
            f_card = ThemedCardWidget(body)
            fl = QVBoxLayout(f_card)
            fl.setContentsMargins(14, 10, 14, 10)
            fl.setSpacing(6)
            fl.addWidget(StrongBodyLabel(heading, f_card))
            for f in files:
                row_w = QHBoxLayout()
                fn_lbl = BodyLabel(str(f.get("filename") or "附件"), f_card)
                fn_lbl.setWordWrap(True)
                row_w.addWidget(fn_lbl, 1)
                btn_dl = PushButton(FIF.DOWNLOAD, "下载", f_card)
                _ensure_btn_min_width(btn_dl)
                btn_dl.clicked.connect(lambda _c=False, ff=f: self._trigger_download(ff))
                row_w.addWidget(btn_dl)
                fl.addLayout(row_w)
            blay.addWidget(f_card)

        fb = str(self.assignment.get("feedback_text") or "").strip()
        if fb:
            fb_card = ThemedCardWidget(body)
            fbl = QVBoxLayout(fb_card)
            fbl.setContentsMargins(14, 10, 14, 10)
            fbl.setSpacing(6)
            fbl.addWidget(StrongBodyLabel("教师评语 / 反馈", fb_card))
            lbl_fb = BodyLabel(fb, fb_card)
            lbl_fb.setWordWrap(True)
            lbl_fb.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lbl_fb.setStyleSheet(f"color: {text_c}; background: transparent;")
            self._theme_text_lbls.append(lbl_fb)
            fbl.addWidget(lbl_fb)
            blay.addWidget(fb_card)

        blay.addStretch(1)
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)

        foot = QHBoxLayout()
        url = str(self.assignment.get("url") or "").strip()
        if url:
            btn_web = PrimaryPushButton(FIF.GLOBE, "去网页端提交 / 查看", root)
            btn_web.clicked.connect(lambda *_: self._open_web(url))
            _ensure_btn_min_width(btn_web)
            foot.addWidget(btn_web)
        foot.addStretch(1)
        btn_close = PushButton("关闭", root)
        btn_close.clicked.connect(self.accept)
        _ensure_btn_min_width(btn_close)
        foot.addWidget(btn_close)
        lay.addLayout(foot)

        self.add_content(root, 1)
        self.fit_initial_size(580, 520, min_w=440, min_h=340, parent=parent)
        self.disable_auto_default()

    def _on_theme_changed(self):
        from ui.theme import set_themed_label_style

        p = theme_palette()
        sec_c = str(p["subtext"])
        text_c = str(p["text"])
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        if getattr(self, "_status_pill", None) is not None:
            try:
                self._status_pill.refresh_theme()
            except RuntimeError:
                pass
        for lbl in getattr(self, "_theme_sec_lbls", ()):
            try:
                set_themed_label_style(lbl, sec_c)
            except RuntimeError:
                pass
        for lbl in getattr(self, "_theme_text_lbls", ()):
            try:
                set_themed_label_style(lbl, text_c)
            except RuntimeError:
                pass

    def _trigger_download(self, file_info: dict[str, Any]):
        if callable(self._on_download):
            self._on_download({
                "filename": str(file_info.get("filename") or "download"),
                "url": str(file_info.get("url") or ""),
                "course_name": str(self.assignment.get("course_name") or "作业附件"),
                "term_label": str(self.assignment.get("term_label") or ""),
                "subpath": "作业附件",
            })
        elif file_info.get("url"):
            self._open_web(str(file_info["url"]))

    def _open_web(self, url: str):
        cli = getattr(self.plugin, "mystu_client", None)
        target = cli.resolve_web_url(url) if cli is not None else url
        webbrowser.open(target)

    def _mark_closed(self):
        self._closed = True

    def closeEvent(self, event):
        self._mark_closed()
        super().closeEvent(event)

    def accept(self):
        self._mark_closed()
        super().accept()

    def reject(self):
        self._mark_closed()
        super().reject()


# =========================================================================
# 课程讨论帖详情弹窗（纯只读 + 附件下载 + 一键跳网页端回复）
# =========================================================================

class PostDetailDialog(FramelessDialog):
    """查看 MYSTU v3 课程讨论帖正文、附件、投票选项与评论列表。"""

    def __init__(self, plugin, post: dict[str, Any], *, on_download=None, parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self.post = dict(post or {})
        self._on_download = on_download
        self._closed = False

        cname = str(self.post.get("course_name") or "课程动态")
        self.setWindowTitle(cname)
        self._title_label.setText("课程动态详情")

        p = theme_palette()
        sec_c = str(p["subtext"])
        text_c = str(p["text"])

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(10)

        self._pills: list[StatusPill] = []
        self._theme_sec_lbls: list[QLabel] = []
        self._theme_text_lbls: list[QLabel] = []
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        c_pill = StatusPill(cname, "accent", root)
        self._pills.append(c_pill)
        hdr.addWidget(c_pill)
        if self.post.get("sticky"):
            s_pill = StatusPill("置顶", "warning", root)
            self._pills.append(s_pill)
            hdr.addWidget(s_pill)
        meta = CaptionLabel(f"{self.post.get('author') or '未知用户'} · {self.post.get('create_time') or ''}", root)
        meta.setStyleSheet(f"color: {sec_c}; background: transparent;")
        self._theme_sec_lbls.append(meta)
        hdr.addWidget(meta, 1)
        lay.addLayout(hdr)

        scroll = ScrollArea(root)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setStyleSheet("background: transparent;")
        body = QWidget(scroll)
        body.setStyleSheet("background: transparent;")
        blay = QVBoxLayout(body)
        blay.setContentsMargins(0, 0, 4, 0)
        blay.setSpacing(10)

        txt = str(self.post.get("content_text") or "").strip() or "（无正文内容，请查看附件或网页端）"
        c_card = ThemedCardWidget(body)
        cl = QVBoxLayout(c_card)
        cl.setContentsMargins(14, 12, 14, 12)
        lbl_txt = BodyLabel(txt, c_card)
        lbl_txt.setWordWrap(True)
        lbl_txt.setTextInteractionFlags(Qt.TextSelectableByMouse)
        lbl_txt.setStyleSheet(f"color: {text_c}; background: transparent;")
        self._theme_text_lbls.append(lbl_txt)
        cl.addWidget(lbl_txt)
        blay.addWidget(c_card)

        files = list(self.post.get("files") or [])
        if files:
            f_card = ThemedCardWidget(body)
            fl = QVBoxLayout(f_card)
            fl.setContentsMargins(14, 10, 14, 10)
            fl.setSpacing(6)
            fl.addWidget(StrongBodyLabel(f"附件（{len(files)}）", f_card))
            for att in files:
                row = QHBoxLayout()
                lbl_f = BodyLabel(str(att.get("filename") or "附件"), f_card)
                lbl_f.setWordWrap(True)
                row.addWidget(lbl_f, 1)
                btn_dl = PushButton(FIF.DOWNLOAD, "下载", f_card)
                _ensure_btn_min_width(btn_dl)
                btn_dl.clicked.connect(lambda _c=False, a=att: self._trigger_download(a))
                row.addWidget(btn_dl)
                fl.addLayout(row)
            blay.addWidget(f_card)

        polls = list(self.post.get("polls") or [])
        if polls:
            p_card = ThemedCardWidget(body)
            pl = QVBoxLayout(p_card)
            pl.setContentsMargins(14, 10, 14, 10)
            pl.setSpacing(4)
            pl.addWidget(StrongBodyLabel("投票选项", p_card))
            for idx, opt in enumerate(polls, 1):
                pl.addWidget(BodyLabel(f"{idx}. {opt}", p_card))
            blay.addWidget(p_card)

        comments = list(self.post.get("comments") or [])
        cm_cnt = int(self.post.get("comments_count") or len(comments))
        cm_card = ThemedCardWidget(body)
        cml = QVBoxLayout(cm_card)
        cml.setContentsMargins(14, 10, 14, 10)
        cml.setSpacing(6)
        cml.addWidget(StrongBodyLabel(f"评论（{cm_cnt}）", cm_card))
        if not comments:
            empty = CaptionLabel("暂无评论", cm_card)
            empty.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._theme_sec_lbls.append(empty)
            cml.addWidget(empty)
        else:
            for cm in comments:
                cm_hdr = CaptionLabel(f"{cm.get('author') or '用户'} · {cm.get('create_time') or ''}", cm_card)
                cm_hdr.setStyleSheet(f"color: {sec_c}; background: transparent;")
                self._theme_sec_lbls.append(cm_hdr)
                cm_body = BodyLabel(str(cm.get("content") or ""), cm_card)
                cm_body.setWordWrap(True)
                cm_body.setTextInteractionFlags(Qt.TextSelectableByMouse)
                cm_body.setStyleSheet(f"color: {text_c}; background: transparent;")
                self._theme_text_lbls.append(cm_body)
                cml.addWidget(cm_hdr)
                cml.addWidget(cm_body)
        blay.addWidget(cm_card)

        blay.addStretch(1)
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)

        foot = QHBoxLayout()
        web_url = str(self.post.get("web_url") or "").strip()
        if web_url:
            btn_web = PrimaryPushButton(FIF.GLOBE, "在 MYSTU 网页查看 / 回复", root)
            btn_web.clicked.connect(lambda *_: self._open_web(web_url))
            _ensure_btn_min_width(btn_web)
            foot.addWidget(btn_web)
        foot.addStretch(1)
        btn_close = PushButton("关闭", root)
        btn_close.clicked.connect(self.accept)
        _ensure_btn_min_width(btn_close)
        foot.addWidget(btn_close)
        lay.addLayout(foot)

        self.add_content(root, 1)
        self.fit_initial_size(580, 520, min_w=440, min_h=340, parent=parent)
        self.disable_auto_default()

    def _on_theme_changed(self):
        from ui.theme import set_themed_label_style

        p = theme_palette()
        sec_c = str(p["subtext"])
        text_c = str(p["text"])
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        for pill in getattr(self, "_pills", ()):
            try:
                pill.refresh_theme()
            except RuntimeError:
                pass
        for lbl in getattr(self, "_theme_sec_lbls", ()):
            try:
                set_themed_label_style(lbl, sec_c)
            except RuntimeError:
                pass
        for lbl in getattr(self, "_theme_text_lbls", ()):
            try:
                set_themed_label_style(lbl, text_c)
            except RuntimeError:
                pass

    def _trigger_download(self, att: dict[str, Any]):
        if callable(self._on_download):
            self._on_download({
                "filename": str(att.get("filename") or "download"),
                "url": str(att.get("url") or ""),
                "course_name": str(self.post.get("course_name") or "课程讨论"),
                "term_label": str(self.post.get("term_label") or ""),
                "subpath": "讨论帖附件",
            })
        elif att.get("url"):
            self._open_web(str(att["url"]))

    def _open_web(self, url: str):
        cli = getattr(self.plugin, "mystu_client", None)
        target = cli.resolve_web_url(url) if cli is not None else url
        webbrowser.open(target)

    def _mark_closed(self):
        self._closed = True

    def closeEvent(self, event):
        self._mark_closed()
        super().closeEvent(event)

    def accept(self):
        self._mark_closed()
        super().accept()

    def reject(self):
        self._mark_closed()
        super().reject()


# =========================================================================
# MYSTU 主页面（作业与平时分 / 课件资料 / 课程动态）
# =========================================================================

class MystuPageWidget(QWidget):
    """MYSTU 课程平台统一只读工作台（含课件本地增量同步与隐私打码）。"""

    _SUB_KEYS = ("assignments", "files", "posts")
    _sync_progress_sig = Signal(int, int, str)

    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._disposed = False
        self._account_gen = 0
        self._current_sub = "assignments"
        self._busy_count = 0
        self._child_dlgs: list[FramelessDialog] = []

        self._privacy_hidden = bool(_get_privacy_hidden(cfg_path=self._cfg_path()))
        self._download_dir = _get_download_dir(cfg_path=self._cfg_path())
        self._assign_view_mode = "assignments"  # "assignments" | "grades"
        self._selected_term = ""
        self._selected_course_filter = ""
        self._selected_file_course = "__all__"

        # 各标签页数据与加载标记
        self._assign_data: Optional[dict[str, Any]] = None
        self._assign_loaded = False
        self._assign_filtered: list[dict[str, Any]] = []
        self._grades_filtered: list[dict[str, Any]] = []

        self._files_data: Optional[dict[str, Any]] = None
        self._files_loaded = False
        self._files_filtered: list[dict[str, Any]] = []
        self._local_file_map: dict[tuple[str, str, str, str], Optional[Path]] = {}
        self._local_scan_gen = 0

        self._posts_data: Optional[dict[str, Any]] = None
        self._posts_loaded = False
        self._posts_filtered: list[dict[str, Any]] = []
        self._posts_page_no = 1
        self._posts_total_page = 1

        self._files_search_timer = QTimer(self)
        self._files_search_timer.setSingleShot(True)
        self._files_search_timer.setInterval(150)
        self._files_search_timer.timeout.connect(self._render_files_table)

        self._posts_search_timer = QTimer(self)
        self._posts_search_timer.setSingleShot(True)
        self._posts_search_timer.setInterval(150)
        self._posts_search_timer.timeout.connect(self._render_posts_table)

        # 批量同步任务状态
        self._syncing = False
        self._sync_cancel_event: Optional[threading.Event] = None
        self._inflight_loads: set = set()
        self._load_gens: dict[str, int] = {}

        # 跨模块跳转待匹配目标
        self._pending_focus_course: Optional[tuple[str, str, Optional[str]]] = None

        # 主题动态更新引用
        self._sub_labels: list[QLabel] = []
        self._kpi_vals: list[StrongBodyLabel] = []
        self._kpi_cards: list[CardWidget] = []

        self._sync_progress_sig.connect(self._on_sync_progress)

        self.setStyleSheet("background: transparent;")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # ── 顶部栏 ──
        top_card = CardWidget(self)
        tl = QHBoxLayout(top_card)
        tl.setContentsMargins(14, 10, 14, 10)
        tl.setSpacing(8)

        self.lblTitle = StrongBodyLabel("MYSTU 课程平台", top_card)
        self.lblAccount = CaptionLabel("", top_card)
        self._sub_labels.append(self.lblAccount)
        self.pillStatus = StatusPill("未加载", "muted", top_card)

        self.btnWebMenu = DropDownPushButton(FIF.GLOBE, "MYSTU 网页", top_card)
        self.btnWebMenu.setToolTip("根据当前网络环境自动选择直连或 WebVPN 打开 MYSTU / Moodle")
        web_menu = RoundMenu(parent=self.btnWebMenu)
        for label, url in MYSTU_WEB_SHORTCUTS:
            act = Action(FIF.LINK, label)
            act.triggered.connect(lambda _c=False, u=url: self._open_web(u))
            web_menu.addAction(act)
        self.btnWebMenu.setMenu(web_menu)

        self.btnRefresh = PrimaryPushButton(FIF.SYNC, "刷新", top_card)
        self.btnRefresh.clicked.connect(lambda *_: self.refresh_current(force=True))
        _ensure_btn_min_width(self.btnWebMenu)
        _ensure_btn_min_width(self.btnRefresh)

        tl.addWidget(self.lblTitle)
        tl.addWidget(self.lblAccount)
        tl.addWidget(self.pillStatus)
        tl.addStretch(1)
        tl.addWidget(self.btnWebMenu)
        tl.addWidget(self.btnRefresh)
        root.addWidget(top_card)

        self.progressBar = IndeterminateProgressBar(self)
        self.progressBar.setFixedHeight(3)
        self.progressBar.setVisible(False)
        root.addWidget(self.progressBar)

        # ── 子标签页切换 ──
        self.pivot = SegmentedWidget(self)
        self.pivot.addItem("assignments", "作业与平时分", onClick=lambda: self.switch_to_tab("assignments"))
        self.pivot.addItem("files", "课件资料", onClick=lambda: self.switch_to_tab("files"))
        self.pivot.addItem("posts", "课程动态", onClick=lambda: self.switch_to_tab("posts"))
        root.addWidget(self.pivot)

        self.stack = QStackedWidget(self)
        self.stack.setStyleSheet("background: transparent;")
        self._page_assignments = self._build_assignments_page()
        self._page_files = self._build_files_page()
        self._page_posts = self._build_posts_page()
        self.stack.addWidget(self._page_assignments)
        self.stack.addWidget(self._page_files)
        self.stack.addWidget(self._page_posts)
        root.addWidget(self.stack, 1)

        self.pivot.setCurrentItem("assignments")
        self.stack.setCurrentWidget(self._page_assignments)
        self._sync_account_header()
        self.refresh_theme()

    # ── 内部工具 ──

    def _cfg_path(self):
        return mystu_client.PLUGIN_CFG

    def _current_creds(self) -> tuple[str, str]:
        getter = getattr(self.plugin, "get_current_account", None)
        if callable(getter):
            try:
                acc = getter() or {}
                return str(acc.get("name") or "").strip(), str(acc.get("pwd") or "")
            except Exception:
                pass
        return "", ""

    def _snapshot_store(self) -> Optional[MystuSnapshotStore]:
        return getattr(self.plugin, "mystu_store", None)

    def _mystu_client(self) -> Optional[MystuClient]:
        return getattr(self.plugin, "mystu_client", None)

    def _sync_account_header(self):
        user, _ = self._current_creds()
        self.lblAccount.setText(user if user else "未登录账号")

    def _open_web(self, url: str):
        cli = self._mystu_client()
        target = cli.resolve_web_url(url) if cli is not None else url
        webbrowser.open(target)

    def _begin_busy(self):
        self._busy_count += 1
        self.progressBar.setVisible(True)
        self.btnRefresh.setEnabled(False)

    def _end_busy(self):
        self._busy_count = max(0, self._busy_count - 1)
        if self._busy_count == 0:
            self.progressBar.setVisible(False)
            self.btnRefresh.setEnabled(True)

    def _toast(self, level: str, title: str, content: str):
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        show_toast(level, title, content, parent=self.window(), logger=logger)

    def _set_cached_pill(self, data: Optional[dict[str, Any]], *, from_cache: bool, extra: str = ""):
        if not data:
            self.pillStatus.set_state("未加载", "muted")
            return
        if from_cache:
            ts = str(data.get("cached_at") or data.get("fetched_at") or "")
            self.pillStatus.set_state(f"已缓存 {ts[5:16]}" if len(ts) >= 16 else "已缓存", "info")
            return
        if extra:
            self.pillStatus.set_state(extra, "success")
        else:
            ts = str(data.get("fetched_at") or "")
            self.pillStatus.set_state(f"已更新 {ts[11:16]}" if len(ts) >= 16 else "已同步", "success")

    def _make_kpi_card(self, parent: QWidget, label: str, value: str = "0") -> CardWidget:
        card = CardWidget(parent)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(12, 8, 12, 8)
        cl.setSpacing(2)
        lv = StrongBodyLabel(value, card)
        lk = CaptionLabel(label, card)
        self._kpi_vals.append(lv)
        self._sub_labels.append(lk)
        self._kpi_cards.append(card)
        cl.addWidget(lv)
        cl.addWidget(lk)
        return card

    # =========================================================================
    # 子页 1：作业与平时分
    # =========================================================================

    def _build_assignments_page(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        # 筛选与工具栏
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.cmbAssignTerm = ComboBox(page)
        self.cmbAssignTerm.setMinimumWidth(112)
        self.cmbAssignTerm.currentIndexChanged.connect(self._on_assign_term_changed)

        self.cmbAssignCourse = ComboBox(page)
        self.cmbAssignCourse.setMinimumWidth(160)
        self.cmbAssignCourse.currentIndexChanged.connect(lambda *_: self._render_assignments_and_grades())

        self.assignModeSeg = SegmentedWidget(page)
        self.assignModeSeg.addItem("assignments", "作业 DDL", onClick=lambda: self._switch_assign_mode("assignments"))
        self.assignModeSeg.addItem("grades", "平时成绩", onClick=lambda: self._switch_assign_mode("grades"))
        self.assignModeSeg.setCurrentItem("assignments")

        self.cmbAssignStatus = ComboBox(page)
        self.cmbAssignStatus.setMinimumWidth(104)
        for val, lbl in _STATUS_FILTERS:
            self.cmbAssignStatus.addItem(lbl, userData=val)
        self.cmbAssignStatus.currentIndexChanged.connect(lambda *_: self._render_assignments_table())

        self.btnPrivacy = PushButton(
            FIF.VIEW if self._privacy_hidden else FIF.HIDE,
            "显示分数" if self._privacy_hidden else "隐藏分数",
            page,
        )
        self.btnPrivacy.clicked.connect(self._toggle_privacy)
        _ensure_btn_min_width(self.btnPrivacy)

        self.btnExportIcs = PushButton(FIF.CALENDAR, "导出 .ics", page)
        self.btnExportIcs.clicked.connect(self._export_assignments_ics)
        _ensure_btn_min_width(self.btnExportIcs)

        bar.addWidget(self.cmbAssignTerm)
        bar.addWidget(self.cmbAssignCourse)
        bar.addWidget(self.assignModeSeg)
        bar.addWidget(self.cmbAssignStatus)
        bar.addStretch(1)
        bar.addWidget(self.btnPrivacy)
        bar.addWidget(self.btnExportIcs)
        lay.addLayout(bar)

        # KPI 统计条
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(8)
        self.cardKpiActive = self._make_kpi_card(page, "有效待交", "0")
        self.cardKpiSoon = self._make_kpi_card(page, "48h 内截止", "0")
        self.cardKpiSubmitted = self._make_kpi_card(page, "已提交", "0")
        self.cardKpiGraded = self._make_kpi_card(page, "已评分", "0")
        kpi_row.addWidget(self.cardKpiActive, 1)
        kpi_row.addWidget(self.cardKpiSoon, 1)
        kpi_row.addWidget(self.cardKpiSubmitted, 1)
        kpi_row.addWidget(self.cardKpiGraded, 1)
        lay.addLayout(kpi_row)

        # 双子视图表格栈
        self.assignStack = QStackedWidget(page)
        self.assignStack.setStyleSheet("background: transparent;")

        self.tblAssignments = TableWidget(self.assignStack)
        self.tblAssignments.setColumnCount(6)
        self.tblAssignments.setHorizontalHeaderLabels(["状态", "课程", "作业标题", "截止时间 / 倒计时", "得分", "操作"])
        self.tblAssignments.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tblAssignments.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tblAssignments.verticalHeader().setVisible(False)
        configure_table_columns(self.tblAssignments, 2, {0: 84, 1: 150, 3: 168, 4: 88, 5: 112})
        self.tblAssignments.cellClicked.connect(self._on_assignment_cell_clicked)
        self.tblAssignments.cellDoubleClicked.connect(self._on_assignment_double_clicked)
        self.assignStack.addWidget(self.tblAssignments)

        self.tblGrades = TableWidget(self.assignStack)
        self.tblGrades.setColumnCount(7)
        self.tblGrades.setHorizontalHeaderLabels(["课程", "成绩项", "权重", "成绩", "满分范围", "百分比", "教师反馈"])
        self.tblGrades.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tblGrades.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tblGrades.verticalHeader().setVisible(False)
        configure_table_columns(self.tblGrades, 1, {0: 140, 2: 64, 3: 76, 4: 84, 5: 76, 6: 160})
        self.assignStack.addWidget(self.tblGrades)

        lay.addWidget(self.assignStack, 1)
        return page

    def _switch_assign_mode(self, mode: str):
        self._assign_view_mode = "grades" if mode == "grades" else "assignments"
        self.cmbAssignStatus.setVisible(self._assign_view_mode == "assignments")
        self.btnExportIcs.setVisible(self._assign_view_mode == "assignments")
        self.assignStack.setCurrentIndex(1 if self._assign_view_mode == "grades" else 0)
        self._render_assignments_and_grades()

    def _toggle_privacy(self):
        self._privacy_hidden = not self._privacy_hidden
        _set_privacy_hidden(self._privacy_hidden, cfg_path=self._cfg_path())
        self.btnPrivacy.setText("显示分数" if self._privacy_hidden else "隐藏分数")
        try:
            self.btnPrivacy.setIcon((FIF.VIEW if self._privacy_hidden else FIF.HIDE).icon())
        except Exception:
            pass
        _ensure_btn_min_width(self.btnPrivacy)
        self._render_assignments_and_grades()

    def _export_assignments_ics(self):
        items = list((self._assign_data or {}).get("assignments") or [])
        with_due = [a for a in items if str(a.get("due_iso") or "").strip()]
        if not with_due:
            self._toast("warning", "暂无可导出作业", "当前学期没有带截止时间的 Moodle 作业")
            return
        term_lbl = str((self._assign_data or {}).get("term_label") or "MYSTU")
        default_name = sanitize_filename(f"MYSTU作业_{term_lbl}.ics", "mystu_assignments.ics")
        save_path, _ = QFileDialog.getSaveFileName(
            self.window(),
            "导出作业 DDL 日历",
            str(Path(self._download_dir) / default_name),
            "iCalendar (*.ics)",
        )
        if not save_path:
            return
        try:
            content = export_assignments_ics(with_due, term_label=term_lbl)
            Path(save_path).parent.mkdir(parents=True, exist_ok=True)
            Path(save_path).write_text(content, encoding="utf-8", newline="")
            self._toast("success", "导出成功", f"已导出 {len(with_due)} 项作业 DDL 到日历文件")
        except Exception as e:
            self._toast("error", "导出失败", str(e))

    def _on_assign_term_changed(self):
        tk = str(self.cmbAssignTerm.currentData() or "").strip()
        if not tk or tk == self._selected_term:
            return
        self._selected_term = tk
        self._sync_term_combos(tk)
        self._load_assignments(term_key=tk, force=False)

    def _sync_term_combos(self, term_key: str):
        for cmb in (self.cmbAssignTerm, self.cmbFilesTerm, self.cmbPostsTerm):
            cmb.blockSignals(True)
            try:
                for i in range(cmb.count()):
                    if str(cmb.itemData(i) or "") == term_key:
                        cmb.setCurrentIndex(i)
                        break
            finally:
                cmb.blockSignals(False)

    def _populate_term_combos(self, terms: list[dict[str, str]], selected_key: str):
        if not terms:
            return
        for cmb in (self.cmbAssignTerm, self.cmbFilesTerm, self.cmbPostsTerm):
            cmb.blockSignals(True)
            try:
                cmb.clear()
                if cmb is self.cmbPostsTerm:
                    cmb.addItem("全部学期", userData="")
                for t in terms:
                    cmb.addItem(str(t.get("label") or t.get("key")), userData=str(t.get("key") or ""))
                target = selected_key if cmb is not self.cmbPostsTerm else self._posts_term_filter()
                matched = False
                for i in range(cmb.count()):
                    if str(cmb.itemData(i) or "") == target:
                        cmb.setCurrentIndex(i)
                        matched = True
                        break
                if not matched and cmb.count() > 0:
                    cmb.setCurrentIndex(0)
            finally:
                cmb.blockSignals(False)

    def _populate_assign_course_combo(self, courses: list[dict[str, Any]]):
        prev = str(self.cmbAssignCourse.currentData() or "")
        self.cmbAssignCourse.blockSignals(True)
        try:
            self.cmbAssignCourse.clear()
            self.cmbAssignCourse.addItem("全部课程", userData="")
            for c in courses:
                self.cmbAssignCourse.addItem(str(c.get("name") or ""), userData=str(c.get("name") or ""))
            for i in range(self.cmbAssignCourse.count()):
                if str(self.cmbAssignCourse.itemData(i) or "") == prev:
                    self.cmbAssignCourse.setCurrentIndex(i)
                    break
        finally:
            self.cmbAssignCourse.blockSignals(False)

    def _apply_assignments_data(self, data: dict[str, Any], *, from_cache: bool = False):
        self._assign_data = dict(data or {})
        self._assign_loaded = True
        tk = str(self._assign_data.get("term_key") or "")
        if tk:
            self._selected_term = tk
        self._populate_term_combos(list(self._assign_data.get("terms") or []), tk)
        self._populate_assign_course_combo(list(self._assign_data.get("courses") or []))
        self._render_assignments_and_grades()
        self._set_cached_pill(self._assign_data, from_cache=from_cache)
        if not from_cache and self._assign_data.get("warnings"):
            warns = self._assign_data["warnings"]
            self._toast("warning", "部分课程未完整加载", f"共 {len(warns)} 条提示，可点击刷新重试")
        self._try_apply_pending_focus()

    def _render_assignments_and_grades(self):
        all_a = list((self._assign_data or {}).get("assignments") or [])
        active, soon, submitted, graded = _status_summary_counts(all_a)
        self._kpi_vals[0].setText(str(active))
        self._kpi_vals[1].setText(str(soon))
        self._kpi_vals[2].setText(str(submitted))
        self._kpi_vals[3].setText(str(graded))
        if self._assign_view_mode == "grades":
            self._render_grades_table()
        else:
            self._render_assignments_table()

    @staticmethod
    def _is_right_half_click(table: TableWidget, row: int, col: int) -> bool:
        try:
            vp = table.viewport()
            if vp is None:
                return False
            pos = vp.mapFromGlobal(QCursor.pos())
            rect = table.visualRect(table.model().index(row, col))
            if rect.isValid() and rect.contains(pos):
                return pos.x() >= rect.center().x()
        except Exception:
            pass
        return False

    def _render_assignments_table(self):
        all_a = list((self._assign_data or {}).get("assignments") or [])
        course_f = str(self.cmbAssignCourse.currentData() or "").strip()
        status_f = str(self.cmbAssignStatus.currentData() or "all")
        now = datetime.now()
        rows: list[dict[str, Any]] = []
        for raw in all_a:
            a = normalize_assignment_status(raw, now=now)
            if course_f and str(a.get("course_name") or "") != course_f:
                continue
            if status_f == "active" and not a.get("is_active_pending"):
                continue
            if status_f == "submitted" and not a.get("is_submitted"):
                continue
            if status_f == "graded" and not a.get("is_graded"):
                continue
            if status_f == "overdue" and not a.get("is_overdue"):
                continue
            rows.append(a)

        self._assign_filtered = rows
        p = theme_palette()
        accent_c = QColor(str(p["accent"]))
        ok_c = QColor(str(p["success_fg"]))
        err_c = QColor(str(p["error_fg"]))
        warn_c = QColor(str(p["warning_fg"]))

        self.tblAssignments.setUpdatesEnabled(False)
        try:
            self.tblAssignments.setRowCount(0)
            self.tblAssignments.setRowCount(len(rows))
            for r, a in enumerate(rows):
                st_item = QTableWidgetItem(str(a.get("status_label") or ""))
                st_code = str(a.get("status_code") or "")
                if st_code == "graded":
                    st_item.setForeground(ok_c)
                elif st_code == "overdue":
                    st_item.setForeground(err_c)
                elif st_code in ("unsubmitted", "draft"):
                    st_item.setForeground(warn_c)
                self.tblAssignments.setItem(r, 0, st_item)
                self.tblAssignments.setItem(r, 1, QTableWidgetItem(str(a.get("course_name") or "")))
                self.tblAssignments.setItem(r, 2, QTableWidgetItem(str(a.get("title") or "")))
                due_str = " · ".join(x for x in (a.get("due_text"), a.get("countdown_text")) if x) or "未注明"
                self.tblAssignments.setItem(r, 3, QTableWidgetItem(due_str))
                self.tblAssignments.setItem(r, 4, QTableWidgetItem(_mask_score(a.get("grade"), self._privacy_hidden)))

                act_item = QTableWidgetItem("详情  |  网页")
                act_item.setTextAlignment(Qt.AlignCenter)
                act_item.setForeground(accent_c)
                act_item.setToolTip("点击左侧打开详情，点击右侧打开网页")
                self.tblAssignments.setItem(r, 5, act_item)
        finally:
            self.tblAssignments.setUpdatesEnabled(True)

    def _on_assignment_cell_clicked(self, row: int, col: int):
        if col != 5 or not (0 <= row < len(self._assign_filtered)):
            return
        item = self._assign_filtered[row]
        if self._is_right_half_click(self.tblAssignments, row, col):
            url = str(item.get("url") or "")
            if url:
                self._open_web(url)
                return
        self._open_assignment_detail(item)

    def _render_grades_table(self):
        all_g = list((self._assign_data or {}).get("grades") or [])
        course_f = str(self.cmbAssignCourse.currentData() or "").strip()
        rows = [g for g in all_g if not course_f or str(g.get("course_name") or "") == course_f]
        self._grades_filtered = rows
        self.tblGrades.setUpdatesEnabled(False)
        try:
            self.tblGrades.setRowCount(0)
            self.tblGrades.setRowCount(len(rows))
            for r, g in enumerate(rows):
                is_total = bool(g.get("is_total"))
                vals = [
                    str(g.get("course_name") or ""),
                    str(g.get("item_name") or ""),
                    str(g.get("weight") or "—"),
                    _mask_score(g.get("grade"), self._privacy_hidden),
                    str(g.get("range") or "—"),
                    _mask_score(g.get("percentage"), self._privacy_hidden),
                    str(g.get("feedback") or ""),
                ]
                for c_idx, txt in enumerate(vals):
                    it = QTableWidgetItem(txt)
                    if is_total:
                        f = it.font()
                        f.setBold(True)
                        it.setFont(f)
                    self.tblGrades.setItem(r, c_idx, it)
        finally:
            self.tblGrades.setUpdatesEnabled(True)

    def _on_assignment_double_clicked(self, row: int, _col: int):
        if 0 <= row < len(self._assign_filtered):
            self._open_assignment_detail(self._assign_filtered[row])

    def _open_assignment_detail(self, item: dict[str, Any]):
        dlg = AssignmentDetailDialog(
            self.plugin,
            item,
            privacy_hidden=self._privacy_hidden,
            on_download=self._download_single_file,
            parent=self.window(),
        )
        self._track_dialog(dlg)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _load_assignments(self, *, term_key: str = "", force: bool = False):
        user, pwd = self._current_creds()
        store = self._snapshot_store()
        target_term = term_key or self._selected_term
        cache_key = f"assignments_{target_term}" if target_term else "assignments_current"

        if not force and store is not None and user:
            cached = store.load(user, cache_key)
            if isinstance(cached, dict) and (cached.get("courses") or cached.get("assignments") or cached.get("grades")):
                self._apply_assignments_data(cached, from_cache=True)
                return

        cli = self._mystu_client()
        if cli is None or not user or not pwd:
            self.pillStatus.set_state("缺少凭据", "warning")
            return
        load_key = ("assignments", target_term)
        if load_key in self._inflight_loads:
            return
        self._inflight_loads.add(load_key)
        req_gen = self._load_gens.get("assignments", 0) + 1
        self._load_gens["assignments"] = req_gen
        gen = self._account_gen
        self._begin_busy()

        def _job():
            return cli.fetch_term_assignments_and_grades(user, pwd, target_term)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if self._disposed or gen != self._account_gen:
                return
            self._end_busy()
            if req_gen != self._load_gens.get("assignments"):
                return
            if isinstance(res, Exception):
                self.pillStatus.set_state("加载失败", "error")
                self._toast("error", "作业/平时分加载失败", str(res))
                return
            if store is not None:
                tk = str(res.get("term_key") or "")
                if tk:
                    store.save(user, f"assignments_{tk}", res, async_write=True)
                if not target_term or tk == (res.get("terms") or [{}])[0].get("key"):
                    store.save(user, "assignments_current", res, async_write=True)
            self._apply_assignments_data(res, from_cache=False)
            if hasattr(self.plugin, "update_mystu_cache") and (
                not target_term or str(res.get("term_key") or "") == (res.get("terms") or [{}])[0].get("key")
            ):
                cur_cache = dict(getattr(self.plugin, "_mystu_cache", None) or {})
                cur_cache.update({
                    "term_key": res.get("term_key"),
                    "assignments": res.get("assignments"),
                    "grades": res.get("grades"),
                    "courses": res.get("courses"),
                    "summary": build_mystu_summary(res.get("assignments") or [], cur_cache.get("posts")),
                })
                self.plugin.update_mystu_cache(cur_cache)

        run_bg(_job, "mystu_load_assignments", _done, log_level=None)

    # =========================================================================
    # 子页 2：课件资料（双源聚合 + 本地增量同步）
    # =========================================================================

    def _build_files_page(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(6)
        self.cmbFilesTerm = ComboBox(page)
        self.cmbFilesTerm.setMinimumWidth(112)
        self.cmbFilesTerm.currentIndexChanged.connect(self._on_files_term_changed)

        self.editFilesKeyword = LineEdit(page)
        self.editFilesKeyword.setPlaceholderText("搜索文件名 / 章节 / 课程…")
        self.editFilesKeyword.setClearButtonEnabled(True)
        self.editFilesKeyword.textChanged.connect(lambda *_: self._files_search_timer.start())

        self.lblDownloadDir = CaptionLabel("", page)
        self._sub_labels.append(self.lblDownloadDir)
        self._refresh_dir_label()

        self.btnChooseDir = PushButton(FIF.FOLDER, "更改目录", page)
        self.btnChooseDir.clicked.connect(self._choose_download_dir)
        self.btnOpenDir = PushButton(FIF.LINK, "打开目录", page)
        self.btnOpenDir.clicked.connect(self._open_download_dir)
        _ensure_btn_min_width(self.btnChooseDir)
        _ensure_btn_min_width(self.btnOpenDir)

        top_bar.addWidget(self.cmbFilesTerm)
        top_bar.addWidget(self.editFilesKeyword, 1)
        top_bar.addWidget(self.lblDownloadDir)
        top_bar.addWidget(self.btnChooseDir)
        top_bar.addWidget(self.btnOpenDir)
        lay.addLayout(top_bar)

        splitter = QSplitter(Qt.Horizontal, page)
        splitter.setChildrenCollapsible(False)

        # 左栏：课程列表
        self.listFileCourses = QListWidget(splitter)
        self.listFileCourses.setMinimumWidth(190)
        self.listFileCourses.setMaximumWidth(280)
        self.listFileCourses.currentItemChanged.connect(self._on_file_course_selected)
        splitter.addWidget(self.listFileCourses)

        # 右栏：批量操作 + 文件表格 + 同步进度条
        right_w = QWidget(splitter)
        right_w.setStyleSheet("background: transparent;")
        rl = QVBoxLayout(right_w)
        rl.setContentsMargins(6, 0, 0, 0)
        rl.setSpacing(6)

        act_bar = QHBoxLayout()
        act_bar.setSpacing(6)
        self.btnFilesSelectAll = PushButton("全选 / 反选", right_w)
        self.btnFilesSelectAll.clicked.connect(self._toggle_select_all_files)
        self.btnDownloadChecked = PushButton(FIF.DOWNLOAD, "下载勾选", right_w)
        self.btnDownloadChecked.clicked.connect(self._download_checked_files)
        self.btnSyncCourse = PrimaryPushButton(FIF.SYNC, "一键同步本课", right_w)
        self.btnSyncCourse.clicked.connect(self._sync_current_course_files)
        self.btnCancelSync = PushButton("取消同步", right_w)
        self.btnCancelSync.setVisible(False)
        self.btnCancelSync.clicked.connect(self._cancel_sync)
        for b in (self.btnFilesSelectAll, self.btnDownloadChecked, self.btnSyncCourse, self.btnCancelSync):
            _ensure_btn_min_width(b)

        self.lblSyncStatus = CaptionLabel("", right_w)
        self._sub_labels.append(self.lblSyncStatus)

        act_bar.addWidget(self.btnFilesSelectAll)
        act_bar.addWidget(self.btnDownloadChecked)
        act_bar.addWidget(self.btnSyncCourse)
        act_bar.addWidget(self.btnCancelSync)
        act_bar.addStretch(1)
        act_bar.addWidget(self.lblSyncStatus)
        rl.addLayout(act_bar)

        self.syncProgressBar = QProgressBar(right_w)
        self.syncProgressBar.setFixedHeight(6)
        self.syncProgressBar.setTextVisible(False)
        self.syncProgressBar.setVisible(False)
        rl.addWidget(self.syncProgressBar)

        self.tblFiles = TableWidget(right_w)
        self.tblFiles.setColumnCount(6)
        self.tblFiles.setHorizontalHeaderLabels(["选", "文件名", "来源", "章节 / 目录", "本地状态", "操作"])
        self.tblFiles.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tblFiles.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tblFiles.verticalHeader().setVisible(False)
        configure_table_columns(self.tblFiles, 1, {0: 38, 2: 92, 3: 130, 4: 74, 5: 74})
        self.tblFiles.cellClicked.connect(self._on_file_cell_clicked)
        self.tblFiles.cellDoubleClicked.connect(self._on_file_double_clicked)
        rl.addWidget(self.tblFiles, 1)

        splitter.addWidget(right_w)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        lay.addWidget(splitter, 1)
        return page

    def _refresh_dir_label(self):
        p = Path(self._download_dir)
        short = p.name if len(str(p)) > 32 else str(p)
        self.lblDownloadDir.setText(f"保存至：{short}")
        self.lblDownloadDir.setToolTip(str(p))

    def _choose_download_dir(self):
        picked = QFileDialog.getExistingDirectory(self.window(), "选择 MYSTU 课件同步目录", self._download_dir)
        if not picked:
            return
        self._download_dir = picked
        self._local_file_map.clear()
        _set_download_dir(picked, cfg_path=self._cfg_path())
        self._refresh_dir_label()
        self._render_files_table()
        self._schedule_local_files_scan()

    def _open_download_dir(self):
        p = Path(self._download_dir)
        p.mkdir(parents=True, exist_ok=True)
        _open_local_path(p)

    def _on_files_term_changed(self):
        tk = str(self.cmbFilesTerm.currentData() or "").strip()
        if not tk or tk == self._selected_term:
            return
        self._selected_term = tk
        self._sync_term_combos(tk)
        self._load_files(term_key=tk, force=False)

    def _on_file_course_selected(self, current: Optional[QListWidgetItem], _prev):
        if current is None:
            return
        self._selected_file_course = str(current.data(Qt.UserRole) or "__all__")
        self._render_files_table()

    @staticmethod
    def _file_local_key(f: dict[str, Any], default_term_lbl: str) -> tuple[str, str, str, str]:
        return (
            str(f.get("term_label") or default_term_lbl or "默认学期"),
            str(f.get("course_name") or "未分类课程"),
            str(f.get("subpath") or ""),
            str(f.get("filename") or f.get("title") or "download"),
        )

    def _schedule_local_files_scan(self):
        all_files = list((self._files_data or {}).get("files") or [])
        self._local_scan_gen += 1
        scan_gen = self._local_scan_gen
        root_dir = self._download_dir
        default_term_lbl = str((self._files_data or {}).get("term_label") or "默认学期")
        if not all_files:
            self._local_file_map = {}
            return
        keys = list({self._file_local_key(f, default_term_lbl) for f in all_files})

        def _job():
            results: dict[tuple[str, str, str, str], Optional[Path]] = {}
            try:
                root = Path(root_dir).expanduser().resolve()
            except Exception:
                return results
            dir_cache: dict[str, tuple[dict[str, Path], dict[str, Path]]] = {}

            def _scan_dir(parent: Path) -> tuple[dict[str, Path], dict[str, Path]]:
                p_key = os.path.normcase(str(parent))
                cached = dir_cache.get(p_key)
                if cached is not None:
                    return cached
                by_name: dict[str, Path] = {}
                by_stem: dict[str, Path] = {}
                try:
                    with os.scandir(parent) as it:
                        for entry in it:
                            try:
                                if not entry.is_file():
                                    continue
                                if entry.stat().st_size <= 0:
                                    continue
                            except OSError:
                                continue
                            ep = Path(entry.path)
                            by_name[entry.name.lower()] = ep
                            suf = ep.suffix
                            if suf and suf.lower() != ".part":
                                by_stem.setdefault(ep.stem.lower(), ep)
                except OSError:
                    pass
                pair = (by_name, by_stem)
                dir_cache[p_key] = pair
                return pair

            for key in keys:
                term_lbl, cname, subpath, fname = key
                parts = [
                    sanitize_filename(term_lbl or "默认学期", "默认学期"),
                    sanitize_filename(cname or "未分类课程", "未分类课程"),
                ]
                if subpath:
                    for seg in re.split(r"[\\/]+", str(subpath)):
                        seg_c = seg.strip()
                        if seg_c and seg_c not in (".", ".."):
                            parts.append(sanitize_filename(seg_c, "folder"))
                safe_name = sanitize_filename(fname or "download", "download")
                target = Path(os.path.normpath(str(root.joinpath(*parts) / safe_name)))
                try:
                    target.relative_to(root)
                except ValueError:
                    target = Path(os.path.normpath(str(root / safe_name)))
                by_name, by_stem = _scan_dir(target.parent)
                hit = by_name.get(target.name.lower())
                if hit is None and not target.suffix:
                    hit = by_stem.get(target.name.lower())
                results[key] = hit
            return results

        def _done(res):
            if self._disposed or scan_gen != self._local_scan_gen or root_dir != self._download_dir:
                return
            if isinstance(res, dict):
                self._local_file_map = res
                self._refresh_files_local_status_cells()

        run_bg(_job, "mystu_scan_local_files", _done, log_level=None)

    def _refresh_files_local_status_cells(self):
        if not self._files_filtered:
            return
        default_term_lbl = str((self._files_data or {}).get("term_label") or "默认学期")
        p = theme_palette()
        ok_c = QColor(str(p["success_fg"]))
        sec_c = QColor(str(p["subtext"]))
        accent_c = QColor(str(p["accent"]))
        row_cnt = min(self.tblFiles.rowCount(), len(self._files_filtered))
        self.tblFiles.setUpdatesEnabled(False)
        try:
            for r in range(row_cnt):
                f = self._files_filtered[r]
                local_hit = self._local_file_map.get(self._file_local_key(f, default_term_lbl))
                st_item = self.tblFiles.item(r, 4)
                if st_item is not None:
                    st_item.setText("已下载" if local_hit else "未下载")
                    st_item.setForeground(ok_c if local_hit else sec_c)
                act_item = self.tblFiles.item(r, 5)
                if act_item is not None:
                    act_item.setText("打开" if local_hit else "下载")
                    act_item.setForeground(ok_c if local_hit else accent_c)
                    act_item.setData(Qt.UserRole, str(local_hit) if local_hit else "")
                    act_item.setToolTip("点击打开本地文件" if local_hit else "点击下载到本地目录")
        finally:
            self.tblFiles.setUpdatesEnabled(True)

    def _apply_files_data(self, data: dict[str, Any], *, from_cache: bool = False):
        self._files_data = dict(data or {})
        self._files_loaded = True
        tk = str(self._files_data.get("term_key") or "")
        if tk:
            self._selected_term = tk
        self._populate_term_combos(list(self._files_data.get("terms") or []), tk)
        self._populate_file_courses_list()
        self._render_files_table()
        self._schedule_local_files_scan()
        self._set_cached_pill(self._files_data, from_cache=from_cache)
        self._try_apply_pending_focus()

    def _populate_file_courses_list(self):
        all_files = list((self._files_data or {}).get("files") or [])
        counts: dict[str, int] = {}
        for f in all_files:
            cn = str(f.get("course_name") or "未分类课程")
            counts[cn] = counts.get(cn, 0) + 1

        prev = self._selected_file_course
        self.listFileCourses.blockSignals(True)
        try:
            self.listFileCourses.clear()
            all_it = QListWidgetItem(f"全部课程 ({len(all_files)})")
            all_it.setData(Qt.UserRole, "__all__")
            self.listFileCourses.addItem(all_it)
            target_row = 0
            for idx, (cn, cnt) in enumerate(sorted(counts.items(), key=lambda x: (-x[1], x[0])), 1):
                it = QListWidgetItem(f"{cn} ({cnt})")
                it.setData(Qt.UserRole, cn)
                self.listFileCourses.addItem(it)
                if cn == prev:
                    target_row = idx
            self.listFileCourses.setCurrentRow(target_row)
            self._selected_file_course = str(self.listFileCourses.item(target_row).data(Qt.UserRole) or "__all__")
        finally:
            self.listFileCourses.blockSignals(False)

    def _render_files_table(self):
        all_files = list((self._files_data or {}).get("files") or [])
        default_term_lbl = str((self._files_data or {}).get("term_label") or "默认学期")
        kw = self.editFilesKeyword.text().strip().lower()
        cf = self._selected_file_course
        rows: list[dict[str, Any]] = []
        for f in all_files:
            if cf and cf != "__all__" and str(f.get("course_name") or "") != cf:
                continue
            if kw:
                hay = f"{f.get('filename', '')} {f.get('section', '')} {f.get('course_name', '')}".lower()
                if kw not in hay:
                    continue
            rows.append(f)

        self._files_filtered = rows
        p = theme_palette()
        ok_c = QColor(str(p["success_fg"]))
        sec_c = QColor(str(p["subtext"]))
        accent_c = QColor(str(p["accent"]))

        self.tblFiles.setUpdatesEnabled(False)
        try:
            self.tblFiles.setRowCount(0)
            self.tblFiles.setRowCount(len(rows))
            for r, f in enumerate(rows):
                chk_it = QTableWidgetItem()
                chk_it.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                chk_it.setCheckState(Qt.Unchecked)
                self.tblFiles.setItem(r, 0, chk_it)

                self.tblFiles.setItem(r, 1, QTableWidgetItem(str(f.get("filename") or f.get("title") or "")))
                self.tblFiles.setItem(r, 2, QTableWidgetItem(str(f.get("source_label") or "")))
                self.tblFiles.setItem(r, 3, QTableWidgetItem(str(f.get("section") or f.get("subpath") or "")))

                local_hit = self._local_file_map.get(self._file_local_key(f, default_term_lbl))
                st_item = QTableWidgetItem("已下载" if local_hit else "未下载")
                st_item.setTextAlignment(Qt.AlignCenter)
                st_item.setForeground(ok_c if local_hit else sec_c)
                self.tblFiles.setItem(r, 4, st_item)

                act_item = QTableWidgetItem("打开" if local_hit else "下载")
                act_item.setTextAlignment(Qt.AlignCenter)
                act_item.setForeground(ok_c if local_hit else accent_c)
                act_item.setData(Qt.UserRole, str(local_hit) if local_hit else "")
                act_item.setToolTip("点击打开本地文件" if local_hit else "点击下载到本地目录")
                self.tblFiles.setItem(r, 5, act_item)
        finally:
            self.tblFiles.setUpdatesEnabled(True)

    def _trigger_file_row_action(self, row: int):
        if not (0 <= row < len(self._files_filtered)):
            return
        act_item = self.tblFiles.item(row, 5)
        local_path = str(act_item.data(Qt.UserRole) or "") if act_item is not None else ""
        if local_path:
            _open_local_path(local_path)
        else:
            self._download_single_file(self._files_filtered[row])

    def _on_file_cell_clicked(self, row: int, col: int):
        if col == 5:
            self._trigger_file_row_action(row)

    def _on_file_double_clicked(self, row: int, col: int):
        if col != 0:
            self._trigger_file_row_action(row)

    def _toggle_select_all_files(self):
        n = self.tblFiles.rowCount()
        if n == 0:
            return
        any_unchecked = any(
            self.tblFiles.item(r, 0) is not None and self.tblFiles.item(r, 0).checkState() != Qt.Checked
            for r in range(n)
        )
        new_state = Qt.Checked if any_unchecked else Qt.Unchecked
        for r in range(n):
            it = self.tblFiles.item(r, 0)
            if it is not None:
                it.setCheckState(new_state)

    def _download_single_file(self, item: dict[str, Any]):
        self._start_batch_download([item], label=str(item.get("filename") or "文件"))

    def _download_checked_files(self):
        selected = [
            self._files_filtered[r]
            for r in range(len(self._files_filtered))
            if self.tblFiles.item(r, 0) is not None and self.tblFiles.item(r, 0).checkState() == Qt.Checked
        ]
        if not selected:
            self._toast("warning", "未勾选文件", "请先勾选要下载的课件或附件")
            return
        self._start_batch_download(selected, label=f"{len(selected)} 个文件")

    def _sync_current_course_files(self):
        if not self._files_filtered:
            self._toast("warning", "暂无课件", "当前筛选条件下没有可同步的文件")
            return
        lbl = self._selected_file_course if self._selected_file_course != "__all__" else "当前列表全部课程"
        self._start_batch_download(list(self._files_filtered), label=lbl)

    def _cancel_sync(self):
        if self._sync_cancel_event is not None:
            self._sync_cancel_event.set()
            cli = self._mystu_client()
            abort_fn = getattr(cli, "abort_active_download", None) if cli is not None else None
            if callable(abort_fn):
                try:
                    abort_fn()
                except Exception:
                    pass
            self.lblSyncStatus.setText("正在取消…")

    def _on_sync_progress(self, done_cnt: int, total: int, cur_name: str):
        if self._disposed:
            return
        self.syncProgressBar.setMaximum(max(1, total))
        self.syncProgressBar.setValue(done_cnt)
        self.lblSyncStatus.setText(f"({done_cnt}/{total}) {cur_name[:22]}")

    def _start_batch_download(self, items: list[dict[str, Any]], *, label: str):
        if self._syncing:
            self._toast("warning", "同步进行中", "请等待当前下载完成或先取消")
            return
        cli = self._mystu_client()
        user, pwd = self._current_creds()
        if cli is None or not user or not pwd:
            self._toast("error", "无法下载", "缺少 MYSTU 账号凭据")
            return

        cancel_ev = threading.Event()
        self._sync_cancel_event = cancel_ev
        self._syncing = True
        self.btnCancelSync.setVisible(True)
        self.btnSyncCourse.setEnabled(False)
        self.btnDownloadChecked.setEnabled(False)
        self.syncProgressBar.setVisible(True)
        self.syncProgressBar.setMaximum(max(1, len(items)))
        self.syncProgressBar.setValue(0)
        self.lblSyncStatus.setText(f"准备同步 {label}…")
        root_dir = self._download_dir
        default_term_lbl = str((self._files_data or {}).get("term_label") or "默认学期")
        gen = self._account_gen

        def _job():
            dl_ok = 0
            skipped = 0
            failed = 0
            cancelled = False
            aborted_by_network = False
            consec_net_errors = 0
            last_path = ""
            total = len(items)
            for idx, f in enumerate(items, 1):
                if cancel_ev.is_set():
                    cancelled = True
                    break
                fname = str(f.get("filename") or f.get("title") or "download")
                self._sync_progress_sig.emit(idx - 1, total, fname)
                dest = resolve_sync_path(
                    root_dir,
                    str(f.get("term_label") or default_term_lbl),
                    str(f.get("course_name") or "未分类课程"),
                    str(f.get("subpath") or ""),
                    fname,
                )
                try:
                    res = cli.download_file(
                        user,
                        pwd,
                        str(f.get("url") or ""),
                        dest,
                        overwrite=False,
                        cancel_event=cancel_ev,
                    )
                    st = res.get("status")
                    if st == "downloaded":
                        dl_ok += 1
                        consec_net_errors = 0
                        last_path = str(res.get("path") or "")
                    elif st == "skipped":
                        skipped += 1
                        consec_net_errors = 0
                        last_path = str(res.get("path") or "")
                    elif st == "cancelled":
                        cancelled = True
                        break
                except Exception as e:
                    failed += 1
                    cause = getattr(e, "__cause__", None)
                    if isinstance(e, requests.RequestException) or isinstance(cause, requests.RequestException):
                        consec_net_errors += 1
                        if consec_net_errors >= 3:
                            aborted_by_network = True
                            break
                    else:
                        consec_net_errors = 0
            end_msg = "完成"
            if cancelled:
                end_msg = "已取消"
            elif aborted_by_network:
                end_msg = "网络异常已中止"
            self._sync_progress_sig.emit(total, total, end_msg)
            return {
                "downloaded": dl_ok,
                "skipped": skipped,
                "failed": failed,
                "cancelled": cancelled,
                "aborted_by_network": aborted_by_network,
                "last_path": last_path,
            }

        def _done(res):
            if self._disposed or gen != self._account_gen:
                return
            self._syncing = False
            self._sync_cancel_event = None
            self.btnCancelSync.setVisible(False)
            self.btnSyncCourse.setEnabled(True)
            self.btnDownloadChecked.setEnabled(True)
            self.syncProgressBar.setVisible(False)
            if isinstance(res, Exception):
                self.lblSyncStatus.setText("同步失败")
                self._toast("error", "同步失败", str(res))
                return
            dl_ok = int(res.get("downloaded") or 0)
            skipped = int(res.get("skipped") or 0)
            failed = int(res.get("failed") or 0)
            cancelled = bool(res.get("cancelled"))
            aborted_by_network = bool(res.get("aborted_by_network"))
            msg = f"新下载 {dl_ok} · 跳过已存在 {skipped}"
            if failed:
                msg += f" · 失败 {failed}"
            if cancelled:
                msg = f"已取消（{msg}）"
            elif aborted_by_network:
                msg = f"网络异常已提前中止剩余文件（{msg}）"
            self.lblSyncStatus.setText(msg)
            self._toast("warning" if (failed or cancelled or aborted_by_network) else "success", "课件同步完成", msg)
            self._schedule_local_files_scan()

        run_bg(_job, "mystu_sync_files", _done, log_level=None)

    def _load_files(self, *, term_key: str = "", force: bool = False):
        user, pwd = self._current_creds()
        store = self._snapshot_store()
        target_term = term_key or self._selected_term
        cache_key = f"files_{target_term}" if target_term else "files_current"

        if not force and store is not None and user:
            cached = store.load(user, cache_key)
            if isinstance(cached, dict) and (cached.get("courses") or cached.get("files")):
                self._apply_files_data(cached, from_cache=True)
                return

        cli = self._mystu_client()
        if cli is None or not user or not pwd:
            self.pillStatus.set_state("缺少凭据", "warning")
            return
        load_key = ("files", target_term)
        if load_key in self._inflight_loads:
            return
        self._inflight_loads.add(load_key)
        req_gen = self._load_gens.get("files", 0) + 1
        self._load_gens["files"] = req_gen
        gen = self._account_gen
        self._begin_busy()

        def _job():
            return cli.fetch_term_files(user, pwd, target_term, include_posts=True)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if self._disposed or gen != self._account_gen:
                return
            self._end_busy()
            if req_gen != self._load_gens.get("files"):
                return
            if isinstance(res, Exception):
                self.pillStatus.set_state("课件加载失败", "error")
                self._toast("error", "课件加载失败", str(res))
                return
            if store is not None:
                tk = str(res.get("term_key") or "")
                if tk:
                    store.save(user, f"files_{tk}", res, async_write=True)
                if not target_term or tk == (res.get("terms") or [{}])[0].get("key"):
                    store.save(user, "files_current", res, async_write=True)
            self._apply_files_data(res, from_cache=False)

        run_bg(_job, "mystu_load_files", _done, log_level=None)

    # =========================================================================
    # 子页 3：课程动态
    # =========================================================================

    def _build_posts_page(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.cmbPostsTerm = ComboBox(page)
        self.cmbPostsTerm.setMinimumWidth(112)
        self.cmbPostsTerm.currentIndexChanged.connect(lambda *_: self._render_posts_table())

        self.cmbPostsCourse = ComboBox(page)
        self.cmbPostsCourse.setMinimumWidth(160)
        self.cmbPostsCourse.addItem("全部课程", userData="")
        self.cmbPostsCourse.currentIndexChanged.connect(lambda *_: self._render_posts_table())

        self.editPostsKeyword = LineEdit(page)
        self.editPostsKeyword.setPlaceholderText("搜索动态内容 / 发布者 / 附件名…")
        self.editPostsKeyword.setClearButtonEnabled(True)
        self.editPostsKeyword.textChanged.connect(lambda *_: self._posts_search_timer.start())

        self.chkPostsHasFile = CheckBox("仅看含附件", page)
        self.chkPostsHasFile.stateChanged.connect(lambda *_: self._render_posts_table())

        self.btnPostsMore = PushButton("加载更多", page)
        self.btnPostsMore.clicked.connect(lambda *_: self._load_posts(page_no=self._posts_page_no + 1, append=True, force=True))
        _ensure_btn_min_width(self.btnPostsMore)

        bar.addWidget(self.cmbPostsTerm)
        bar.addWidget(self.cmbPostsCourse)
        bar.addWidget(self.editPostsKeyword, 1)
        bar.addWidget(self.chkPostsHasFile)
        bar.addWidget(self.btnPostsMore)
        lay.addLayout(bar)

        self.tblPosts = TableWidget(page)
        self.tblPosts.setColumnCount(6)
        self.tblPosts.setHorizontalHeaderLabels(["时间", "课程", "发布者", "内容摘要", "附件/评论", "操作"])
        self.tblPosts.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tblPosts.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tblPosts.verticalHeader().setVisible(False)
        configure_table_columns(self.tblPosts, 3, {0: 122, 1: 140, 2: 84, 4: 86, 5: 112})
        self.tblPosts.cellClicked.connect(self._on_post_cell_clicked)
        self.tblPosts.cellDoubleClicked.connect(self._on_post_double_clicked)
        lay.addWidget(self.tblPosts, 1)
        return page

    def _posts_term_filter(self) -> str:
        return str(self.cmbPostsTerm.currentData() or "").strip()

    def _populate_posts_course_combo(self, posts: list[dict[str, Any]]):
        prev = str(self.cmbPostsCourse.currentData() or "")
        names = sorted({str(p.get("course_name") or "").strip() for p in posts if p.get("course_name")})
        self.cmbPostsCourse.blockSignals(True)
        try:
            self.cmbPostsCourse.clear()
            self.cmbPostsCourse.addItem("全部课程", userData="")
            for nm in names:
                self.cmbPostsCourse.addItem(nm, userData=nm)
            for i in range(self.cmbPostsCourse.count()):
                if str(self.cmbPostsCourse.itemData(i) or "") == prev:
                    self.cmbPostsCourse.setCurrentIndex(i)
                    break
        finally:
            self.cmbPostsCourse.blockSignals(False)

    def _apply_posts_data(self, data: dict[str, Any], *, from_cache: bool = False):
        self._posts_data = dict(data or {})
        self._posts_loaded = True
        self._posts_page_no = int(self._posts_data.get("page_no") or 1)
        self._posts_total_page = int(self._posts_data.get("total_page") or 1)
        self.btnPostsMore.setEnabled(self._posts_page_no < self._posts_total_page)
        posts = list(self._posts_data.get("posts") or [])
        self._populate_posts_course_combo(posts)
        self._render_posts_table()
        self._set_cached_pill(self._posts_data, from_cache=from_cache)

    def _render_posts_table(self):
        all_posts = list((self._posts_data or {}).get("posts") or [])
        tf = self._posts_term_filter()
        cf = str(self.cmbPostsCourse.currentData() or "").strip()
        kw = self.editPostsKeyword.text().strip().lower()
        only_file = self.chkPostsHasFile.isChecked()

        rows: list[dict[str, Any]] = []
        for post in all_posts:
            if tf and post.get("term_key") and str(post["term_key"]) != tf:
                continue
            if cf and str(post.get("course_name") or "") != cf:
                continue
            if only_file and not post.get("files"):
                continue
            if kw:
                file_names = " ".join(str(f.get("filename") or "") for f in (post.get("files") or []))
                hay = f"{post.get('content_text', '')} {post.get('author', '')} {post.get('course_name', '')} {file_names}".lower()
                if kw not in hay:
                    continue
            rows.append(post)

        self._posts_filtered = rows
        p = theme_palette()
        accent_c = QColor(str(p["accent"]))
        self.tblPosts.setUpdatesEnabled(False)
        try:
            self.tblPosts.setRowCount(0)
            self.tblPosts.setRowCount(len(rows))
            for r, post in enumerate(rows):
                self.tblPosts.setItem(r, 0, QTableWidgetItem(str(post.get("create_time") or "")))
                self.tblPosts.setItem(r, 1, QTableWidgetItem(str(post.get("course_name") or "")))
                self.tblPosts.setItem(r, 2, QTableWidgetItem(str(post.get("author") or "")))
                summary = str(post.get("content_text") or "").replace("\n", " ").strip()
                if not summary and post.get("files"):
                    summary = f"[附件] {post['files'][0].get('filename', '')}"
                if len(summary) > 72:
                    summary = summary[:72] + "…"
                if post.get("sticky"):
                    summary = f"[置顶] {summary}"
                self.tblPosts.setItem(r, 3, QTableWidgetItem(summary))
                fc = len(post.get("files") or [])
                cc = int(post.get("comments_count") or len(post.get("comments") or []))
                badge_parts = []
                if fc:
                    badge_parts.append(f"{fc}附件")
                if cc:
                    badge_parts.append(f"{cc}评")
                self.tblPosts.setItem(r, 4, QTableWidgetItem(" · ".join(badge_parts) or "—"))

                act_item = QTableWidgetItem("详情  |  网页")
                act_item.setTextAlignment(Qt.AlignCenter)
                act_item.setForeground(accent_c)
                act_item.setToolTip("点击左侧打开详情，点击右侧打开网页")
                self.tblPosts.setItem(r, 5, act_item)
        finally:
            self.tblPosts.setUpdatesEnabled(True)

    def _on_post_cell_clicked(self, row: int, col: int):
        if col != 5 or not (0 <= row < len(self._posts_filtered)):
            return
        post = self._posts_filtered[row]
        if self._is_right_half_click(self.tblPosts, row, col):
            url = str(post.get("web_url") or "")
            if url:
                self._open_web(url)
                return
        self._open_post_detail(post)

    def _on_post_double_clicked(self, row: int, _col: int):
        if 0 <= row < len(self._posts_filtered):
            self._open_post_detail(self._posts_filtered[row])

    def _open_post_detail(self, post: dict[str, Any]):
        dlg = PostDetailDialog(
            self.plugin,
            post,
            on_download=self._download_single_file,
            parent=self.window(),
        )
        self._track_dialog(dlg)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _load_posts(self, *, page_no: int = 1, append: bool = False, force: bool = False):
        user, pwd = self._current_creds()
        store = self._snapshot_store()
        if not force and not append and store is not None and user:
            cached = store.load(user, "posts_latest")
            if isinstance(cached, dict) and cached.get("posts") is not None:
                self._apply_posts_data(cached, from_cache=True)
                return

        cli = self._mystu_client()
        if cli is None or not user or not pwd:
            self.pillStatus.set_state("缺少凭据", "warning")
            return
        load_key = ("posts", page_no, append)
        if load_key in self._inflight_loads:
            return
        self._inflight_loads.add(load_key)
        req_gen = self._load_gens.get("posts", 0) + 1
        self._load_gens["posts"] = req_gen
        gen = self._account_gen
        self._begin_busy()

        def _job():
            return cli.fetch_course_posts(user, pwd, page_no=page_no, page_size=50)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if self._disposed or gen != self._account_gen:
                return
            self._end_busy()
            if req_gen != self._load_gens.get("posts"):
                return
            if isinstance(res, Exception):
                self.pillStatus.set_state("动态加载失败", "error")
                self._toast("error", "课程动态加载失败", str(res))
                return
            merged = dict(res)
            if append and isinstance(self._posts_data, dict):
                old_list = list(self._posts_data.get("posts") or [])
                seen = {str(p.get("id") or "") for p in old_list}
                for p in res.get("posts") or []:
                    if str(p.get("id") or "") not in seen:
                        old_list.append(p)
                merged["posts"] = old_list
            if store is not None and not append:
                store.save(user, "posts_latest", merged, async_write=True)
            self._apply_posts_data(merged, from_cache=False)

        run_bg(_job, "mystu_load_posts", _done, log_level=None)

    # =========================================================================
    # 生命周期、联动与主题
    # =========================================================================

    def _track_dialog(self, dlg: FramelessDialog):
        self._child_dlgs.append(dlg)

        def _rm(*_a, d=dlg):
            if d in self._child_dlgs:
                self._child_dlgs.remove(d)

        dlg.finished.connect(_rm)
        dlg.destroyed.connect(_rm)

    def switch_to_tab(self, tab_key: str):
        key = tab_key if tab_key in self._SUB_KEYS else "assignments"
        self._current_sub = key
        self.pivot.setCurrentItem(key)
        idx = self._SUB_KEYS.index(key)
        self.stack.setCurrentIndex(idx)
        if key == "assignments" and not self._assign_loaded:
            self._load_assignments(force=False)
        elif key == "files" and not self._files_loaded:
            self._load_files(force=False)
        elif key == "posts" and not self._posts_loaded:
            self._load_posts(force=False)

    def focus_course(self, course_name: str, course_code: str = "", preferred_tab: Optional[str] = None):
        """从教务课表弹窗一键跳转定位到 MYSTU 对应课程。"""
        if preferred_tab in self._SUB_KEYS:
            self.switch_to_tab(preferred_tab)
        else:
            self.switch_to_tab("files")
        self._pending_focus_course = (course_name, course_code, preferred_tab)
        self._try_apply_pending_focus()

    def _try_apply_pending_focus(self):
        if self._pending_focus_course is None:
            return
        cname, ccode, _tab = self._pending_focus_course
        courses_pool: list[dict[str, Any]] = []
        if isinstance(self._files_data, dict):
            courses_pool.extend(self._files_data.get("courses") or [])
        if isinstance(self._assign_data, dict):
            courses_pool.extend(self._assign_data.get("courses") or [])
        matched = match_mystu_course(courses_pool, cname, ccode)
        if matched is None:
            return
        target_name = str(matched.get("name") or "")
        if not target_name:
            return
        self._pending_focus_course = None
        # 同步课件页课程列表选中项
        for i in range(self.listFileCourses.count()):
            it = self.listFileCourses.item(i)
            if str(it.data(Qt.UserRole) or "") == target_name:
                self.listFileCourses.setCurrentRow(i)
                break
        # 同步作业页课程下拉框
        for i in range(self.cmbAssignCourse.count()):
            if str(self.cmbAssignCourse.itemData(i) or "") == target_name:
                self.cmbAssignCourse.setCurrentIndex(i)
                break

    def refresh_current(self, force: bool = False):
        if self._current_sub == "assignments":
            self._load_assignments(term_key=self._selected_term, force=force)
        elif self._current_sub == "files":
            self._load_files(term_key=self._selected_term, force=force)
        else:
            self._load_posts(page_no=1, append=False, force=force)

    def on_activated(self):
        self._sync_account_header()
        if self._current_sub == "assignments" and not self._assign_loaded:
            self._load_assignments(force=False)
        elif self._current_sub == "files" and not self._files_loaded:
            self._load_files(force=False)
        elif self._current_sub == "posts" and not self._posts_loaded:
            self._load_posts(force=False)

    def on_account_changed(self, is_active: bool = False, defer_load: bool = False):
        self._account_gen += 1
        self._local_scan_gen += 1
        self._files_search_timer.stop()
        self._posts_search_timer.stop()
        self._local_file_map.clear()
        self._inflight_loads.clear()
        self._load_gens.clear()
        self._cancel_sync()
        self._busy_count = 0
        self.progressBar.setVisible(False)
        self.btnRefresh.setEnabled(True)
        self._assign_data = None
        self._assign_loaded = False
        self._files_data = None
        self._files_loaded = False
        self._posts_data = None
        self._posts_loaded = False
        self._selected_term = ""
        self._selected_file_course = "__all__"
        self.tblAssignments.setRowCount(0)
        self.tblGrades.setRowCount(0)
        self.tblFiles.setRowCount(0)
        self.tblPosts.setRowCount(0)
        self.listFileCourses.clear()
        for v in self._kpi_vals:
            v.setText("0")
        self.pillStatus.set_state("切换账号中" if defer_load else "未加载", "muted")
        self._sync_account_header()
        if is_active and not defer_load:
            self.refresh_current(force=False)

    def refresh_theme(self):
        p = theme_palette()
        sec_c = str(p["subtext"])
        border_c = str(p["dialog_border"])
        surf_c = str(p["surface_alt"])
        text_c = str(p["text"])
        accent_c = QColor(str(p["accent"]))
        for lbl in self._sub_labels:
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
        for lv in self._kpi_vals:
            lv.setStyleSheet(f"color: {text_c}; background: transparent;")
        self.listFileCourses.setStyleSheet(
            f"QListWidget {{ background: {surf_c}; border: 1px solid {border_c}; border-radius: 8px; padding: 4px; color: {text_c}; }}"
            f"QListWidget::item {{ padding: 6px 8px; border-radius: 5px; }}"
        )
        self.pillStatus.refresh_theme()
        if self._current_sub == "assignments" and self._assign_data is not None and self._assign_view_mode == "assignments":
            self.tblAssignments.setUpdatesEnabled(False)
            try:
                for r in range(self.tblAssignments.rowCount()):
                    it = self.tblAssignments.item(r, 5)
                    if it is not None:
                        it.setForeground(accent_c)
            finally:
                self.tblAssignments.setUpdatesEnabled(True)
        elif self._current_sub == "files" and self._files_data is not None:
            self._refresh_files_local_status_cells()
        elif self._current_sub == "posts" and self._posts_data is not None:
            self.tblPosts.setUpdatesEnabled(False)
            try:
                for r in range(self.tblPosts.rowCount()):
                    it = self.tblPosts.item(r, 5)
                    if it is not None:
                        it.setForeground(accent_c)
            finally:
                self.tblPosts.setUpdatesEnabled(True)

    def dispose(self):
        self._disposed = True
        self._local_scan_gen += 1
        self._files_search_timer.stop()
        self._posts_search_timer.stop()
        self._cancel_sync()
        store = self._snapshot_store()
        flush_fn = getattr(store, "flush", None) if store is not None else None
        if callable(flush_fn):
            try:
                flush_fn(timeout=1.5)
            except Exception:
                pass
        for dlg in list(self._child_dlgs):
            try:
                dlg.close()
            except RuntimeError:
                pass
        self._child_dlgs.clear()
