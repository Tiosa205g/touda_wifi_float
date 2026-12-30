"""汕头大学教务系统原生 Fluent UI（课表与周历 / 成绩与 GPA / 考试安排 / 学业进度与培养方案）。"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import re
import threading
from typing import Any, Optional
import webbrowser

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, QUrl, Signal
import shiboken6
from PySide6.QtGui import QBrush, QColor, QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QScrollArea,
    QSizePolicy,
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
    ComboBox,
    DropDownPushButton,
    FluentIcon as FIF,
    IndeterminateProgressBar,
    LineEdit,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    RoundMenu,
    SegmentedWidget,
    StrongBodyLabel,
    SubtitleLabel,
    TableWidget,
    TogglePushButton,
    isDarkTheme,
)

from plugin_sdk import install_row_hover
from src.touda import run_bg
from ui.components.frameless_dialog import FramelessDialog, _theme_colors, show_toast
from ui.components.settings_cards import StatusPill, ThemedCardWidget, theme_palette

from . import jw_client
from .table_utils import (
    _InteractiveTableColumnController,
    _distribute_widths,
    configure_table_columns as _configure_table_columns,
)
from .jw_client import (
    BIG_PERIOD_META,
    JW_BASE_URL,
    JW_COURSE_CATALOG_URL,
    JW_HOME_URL,
    JW_WEB_SHORTCUTS,
    STU_PERIOD_TIMES,
    VALID_POLL_MINUTES,
    WEEKDAY_NAMES,
    JwClient,
    JwSnapshotStore,
    JwSystemError,
    _append_notify_log,
    _get_poll_minutes,
    _get_privacy_hidden,
    _load_notify_log,
    _set_poll_minutes,
    _set_privacy_hidden,
    build_course_lookup_indices,
    build_jw_summary,
    calculate_gpa_stats,
    diff_new_grades,
    export_exams_ics,
    export_timetable_ics,
    match_timetable_course_code,
    matches_assess_filter,
    merge_timetable_snapshot,
    resolve_course_info,
    timetable_needs_selected_backfill,
)

__all__ = [
    "JwClient",
    "JwSnapshotStore",
    "JwSystemError",
    "JW_BASE_URL",
    "JW_HOME_URL",
    "JW_COURSE_CATALOG_URL",
    "JW_WEB_SHORTCUTS",
    "STU_PERIOD_TIMES",
    "BIG_PERIOD_META",
    "WEEKDAY_NAMES",
    "VALID_POLL_MINUTES",
    "build_jw_summary",
    "build_course_lookup_indices",
    "resolve_course_info",
    "match_timetable_course_code",
    "matches_assess_filter",
    "merge_timetable_snapshot",
    "timetable_needs_selected_backfill",
    "calculate_gpa_stats",
    "diff_new_grades",
    "export_exams_ics",
    "export_timetable_ics",
    "_get_poll_minutes",
    "_set_poll_minutes",
    "_get_privacy_hidden",
    "_set_privacy_hidden",
    "_load_notify_log",
    "_append_notify_log",
    "CourseDetailDialog",
    "CourseCatalogDetailDialog",
    "JwPageWidget",
    "_group_day_section_clusters",
]

_ASSESS_FILTER_OPTIONS: tuple[tuple[str, str], ...] = (
    ("all", "全部考核"),
    ("exam", "仅看考试"),
    ("non_exam", "考查 / 其他"),
    ("unknown", "未知 / 未同步"),
)

_MASK_TEXT = "••••"
_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

# 柔和的明暗主题课程卡片配色表（(bg_hex, border_hex, accent_hex)）
_LIGHT_COURSE_COLORS: tuple[tuple[str, str, str], ...] = (
    ("#EBF3FF", "#BFD6FF", "#1D4ED8"),
    ("#ECFDF5", "#A7F3D0", "#047857"),
    ("#FFF7ED", "#FED7AA", "#C2410C"),
    ("#F5F3FF", "#DDD6FE", "#6D28D9"),
    ("#FEF2F2", "#FECACA", "#B91C1C"),
    ("#ECFEFF", "#A5F3FC", "#0E7490"),
    ("#FDF4FF", "#F5D0FE", "#A21CAF"),
    ("#FEFCE8", "#FEF08A", "#A16207"),
)

_DARK_COURSE_COLORS: tuple[tuple[str, str, str], ...] = (
    ("#1E2C42", "#2F4A73", "#93C5FD"),
    ("#18332B", "#27584A", "#6EE7B7"),
    ("#3A271B", "#634129", "#FDBA74"),
    ("#2A2240", "#4A3B73", "#C4B5FD"),
    ("#3A2024", "#66333B", "#FCA5A5"),
    ("#183038", "#275463", "#67E8F9"),
    ("#36203B", "#5E3366", "#F0ABFC"),
    ("#352E1A", "#5B4F28", "#FDE047"),
)


def _course_palette(name: str, *, is_lab: bool = False, dark: bool = False) -> tuple[str, str, str]:
    pal = _DARK_COURSE_COLORS if dark else _LIGHT_COURSE_COLORS
    if is_lab:
        # 实验课固定使用偏青/绿的醒目辨识色
        return ("#16343A", "#2A6B78", "#67E8F9") if dark else ("#ECFEFF", "#67E8F9", "#0E7490")
    h = int(hashlib.md5(str(name or "").encode("utf-8")).hexdigest()[:6], 16)
    return pal[h % len(pal)]


def _fmt_credit(val: Any) -> str:
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return str(val or "0")
    if abs(fv - round(fv)) < 1e-6:
        return str(int(round(fv)))
    return f"{fv:.1f}".rstrip("0").rstrip(".")


def _ensure_btn_min_width(btn):
    btn.setMinimumWidth(max(btn.sizeHint().width(), btn.minimumSizeHint().width()))


def _is_valid_timetable_data(data: Any) -> bool:
    return isinstance(data, dict) and bool(data.get("term") or data.get("courses"))


def _is_valid_grades_data(data: Any) -> bool:
    return isinstance(data, dict) and bool(data.get("grades") or data.get("level_exams"))


def _is_valid_exams_data(data: Any) -> bool:
    return isinstance(data, dict) and bool(data.get("term") or data.get("exams") or data.get("in_class_exams"))


def _is_valid_progress_data(data: Any) -> bool:
    return isinstance(data, dict) and bool(data.get("categories") or data.get("plan"))


def _extract_first_url(text: str) -> str:
    m = _URL_RE.search(str(text or ""))
    return m.group(0).rstrip("。，；;.,)") if m else ""


def _assess_display_and_tone(assess: str) -> tuple[str, str]:
    val = str(assess or "").strip()
    if val == "考试":
        return ("考试", "warning")
    if val:
        return (val, "info")
    return ("—", "muted")


def _assess_foreground_brush(assess: str, palette: dict[str, Any]) -> Optional[QBrush]:
    val = str(assess or "").strip()
    if val == "考试":
        return QBrush(QColor(str(palette["warning_fg"])))
    if val:
        return QBrush(QColor(str(palette["accent"])))
    return QBrush(QColor(str(palette["subtext"])))


def _assess_tooltip(info: dict[str, Any]) -> str:
    assess = str(info.get("assess") or "").strip()
    src = str(info.get("assess_source") or "").strip()
    cat_assess = str(info.get("catalog_assess") or "").strip()
    if not assess:
        return "考核方式未知（可双击查询或同步课程库）"
    tip = f"考核方式：{assess}（来源：{src}）" if src else f"考核方式：{assess}"
    if cat_assess and cat_assess != assess:
        tip += f"\n课程信息库标注：{cat_assess}"
    return tip


def _format_hours_summary(info: dict[str, Any]) -> str:
    total = str(info.get("total_hours") or "").strip()
    unit = str(info.get("hours_unit") or "学时").strip()
    parts = []
    for label, key in (("讲课", "lecture_hours"), ("实践", "practice_hours"), ("讲座", "seminar_hours"), ("实验", "lab_hours")):
        val = str(info.get(key) or "").strip()
        if val:
            parts.append(f"{label}:{val}")
    if total and parts:
        return f"{total} {unit}（{' / '.join(parts)}）"
    if total:
        return f"{total} {unit}" if unit else total
    return " / ".join(parts)


def _sanitize_pdf_filename(name: str) -> str:
    raw = str(name or "syllabus.pdf").strip() or "syllabus.pdf"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", raw).strip(" ._")
    if not cleaned:
        cleaned = "syllabus.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    return cleaned


def _open_local_path(path: Path | str) -> bool:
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


def _online_badge_text(val: str) -> str:
    s = str(val or "").strip()
    if s == "是":
        return "是"
    if s == "否":
        return "否"
    return "—"


# =========================================================================
# 课程信息完整详情弹窗（kcxx_list 25 列 + 查看详情 + 教学大纲 PDF）
# =========================================================================

class CourseCatalogDetailDialog(FramelessDialog):
    """完整课程信息详情弹窗（支持按需补齐目录、查看详情及教学大纲预览/下载）。"""

    def __init__(
        self,
        plugin,
        course_seed: dict[str, Any],
        resolved_info: dict[str, Any],
        *,
        on_catalog_updated=None,
        parent=None,
    ):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self._seed = dict(course_seed or {})
        self._info = dict(resolved_info or {})
        self._on_catalog_updated = on_catalog_updated
        self._closed = False
        self._loading_catalog = False
        self._loading_detail = False
        self._loading_syllabi = False
        self._syllabus_downloading: set[str] = set()

        cname = str(self._info.get("name") or self._seed.get("course_name") or self._seed.get("name") or "课程信息详情")
        self.setWindowTitle(cname)
        self._title_label.setText("课程信息详情")

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(10)

        # 头部
        hdr = QVBoxLayout()
        hdr.setSpacing(4)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._lbl_title = SubtitleLabel(cname, root)
        self._lbl_title.setWordWrap(True)
        title_row.addWidget(self._lbl_title, 1)

        self._pill_code = StatusPill("", "muted", root)
        self._pill_assess = StatusPill("", "muted", root)
        self._pill_online = StatusPill("网络课", "info", root)
        title_row.addWidget(self._pill_code, 0, Qt.AlignTop)
        title_row.addWidget(self._pill_assess, 0, Qt.AlignTop)
        title_row.addWidget(self._pill_online, 0, Qt.AlignTop)
        hdr.addLayout(title_row)

        self._lbl_subtitle = CaptionLabel("", root)
        self._lbl_subtitle.setWordWrap(True)
        hdr.addWidget(self._lbl_subtitle)
        lay.addLayout(hdr)

        # 可滚动主体
        self._scroll = QScrollArea(root)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        self._scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._scroll.viewport().setStyleSheet("background: transparent;")
        self._body = QWidget(self._scroll)
        self._body.setStyleSheet("background: transparent;")
        self._body_lay = QVBoxLayout(self._body)
        self._body_lay.setContentsMargins(0, 0, 6, 0)
        self._body_lay.setSpacing(10)

        # 1. 目录状态提示条
        self._sync_banner = ThemedCardWidget(self._body)
        sbl = QHBoxLayout(self._sync_banner)
        sbl.setContentsMargins(12, 8, 12, 8)
        sbl.setSpacing(8)
        self._lbl_sync_tip = CaptionLabel("", self._sync_banner)
        self._lbl_sync_tip.setWordWrap(True)
        sbl.addWidget(self._lbl_sync_tip, 1)
        self._btn_fetch_catalog = PrimaryPushButton(FIF.SYNC, "从课程信息库查询", self._sync_banner)
        self._btn_fetch_catalog.clicked.connect(lambda *_: self._fetch_catalog_entry())
        _ensure_btn_min_width(self._btn_fetch_catalog)
        sbl.addWidget(self._btn_fetch_catalog)
        self._body_lay.addWidget(self._sync_banner)

        # 2. 完整 25 列字段卡片
        self._cat_card = ThemedCardWidget(self._body)
        cat_outer = QVBoxLayout(self._cat_card)
        cat_outer.setContentsMargins(14, 10, 14, 10)
        cat_outer.setSpacing(8)
        cat_hdr = QHBoxLayout()
        cat_hdr.addWidget(StrongBodyLabel("课程目录信息", self._cat_card))
        cat_hdr.addStretch(1)
        self._btn_refresh_cat = PushButton(FIF.SYNC, "重新拉取", self._cat_card)
        self._btn_refresh_cat.clicked.connect(lambda *_: self._fetch_catalog_entry())
        _ensure_btn_min_width(self._btn_refresh_cat)
        cat_hdr.addWidget(self._btn_refresh_cat)
        cat_outer.addLayout(cat_hdr)
        self._cat_grid = QGridLayout()
        self._cat_grid.setHorizontalSpacing(14)
        self._cat_grid.setVerticalSpacing(6)
        cat_outer.addLayout(self._cat_grid)
        self._body_lay.addWidget(self._cat_card)

        # 3. 二级「查看详情」卡片
        self._detail_card = ThemedCardWidget(self._body)
        det_outer = QVBoxLayout(self._detail_card)
        det_outer.setContentsMargins(14, 10, 14, 10)
        det_outer.setSpacing(8)
        det_hdr = QHBoxLayout()
        det_hdr.addWidget(StrongBodyLabel("扩展详情（先修 / 简介 / 全英 / 难易度）", self._detail_card))
        det_hdr.addStretch(1)
        self._btn_load_detail = PushButton(FIF.INFO, "加载查看详情", self._detail_card)
        self._btn_load_detail.clicked.connect(lambda *_: self._fetch_secondary_detail())
        _ensure_btn_min_width(self._btn_load_detail)
        det_hdr.addWidget(self._btn_load_detail)
        det_outer.addLayout(det_hdr)
        self._det_content = QVBoxLayout()
        self._det_content.setSpacing(6)
        det_outer.addLayout(self._det_content)
        self._body_lay.addWidget(self._detail_card)

        # 4. 教学大纲卡片
        self._syl_card = ThemedCardWidget(self._body)
        syl_outer = QVBoxLayout(self._syl_card)
        syl_outer.setContentsMargins(14, 10, 14, 10)
        syl_outer.setSpacing(8)
        syl_hdr = QHBoxLayout()
        syl_hdr.addWidget(StrongBodyLabel("教学大纲", self._syl_card))
        syl_hdr.addStretch(1)
        self._btn_load_syl = PushButton(FIF.DOCUMENT, "加载教学大纲", self._syl_card)
        self._btn_load_syl.clicked.connect(lambda *_: self._fetch_syllabi())
        _ensure_btn_min_width(self._btn_load_syl)
        syl_hdr.addWidget(self._btn_load_syl)
        syl_outer.addLayout(syl_hdr)
        self._syl_content = QVBoxLayout()
        self._syl_content.setSpacing(6)
        syl_outer.addLayout(self._syl_content)
        self._body_lay.addWidget(self._syl_card)

        self._body_lay.addStretch(1)
        self._scroll.setWidget(self._body)
        lay.addWidget(self._scroll, 1)

        # 底部操作
        foot = QHBoxLayout()
        btn_mystu = PushButton(FIF.BOOK_SHELF, "MYSTU 课件/作业", root)
        btn_mystu.clicked.connect(self._open_in_mystu)
        _ensure_btn_min_width(btn_mystu)
        foot.addWidget(btn_mystu)
        btn_web = PushButton(FIF.GLOBE, "教务课程查询页", root)
        btn_web.clicked.connect(self._open_catalog_web)
        _ensure_btn_min_width(btn_web)
        foot.addWidget(btn_web)
        foot.addStretch(1)
        btn_close = PushButton("关闭", root)
        btn_close.clicked.connect(self.accept)
        _ensure_btn_min_width(btn_close)
        foot.addWidget(btn_close)
        lay.addLayout(foot)

        self.add_content(root, 1)
        self.fit_initial_size(640, 620, min_w=480, min_h=400, parent=parent)
        self.disable_auto_default()

        self._render_all()

        # 未命中共享课程库且具备账号密码时自动触发一次单课查询（约 3 秒）
        if not self._info.get("catalog_hit"):
            user, pwd = self._creds()
            q = self._lookup_query()
            if user and pwd and q and getattr(self.plugin, "jw_client", None) is not None:
                self._fetch_catalog_entry(auto=True)

    def _creds(self) -> tuple[str, str]:
        getter = getattr(self.plugin, "get_current_account", None)
        if callable(getter):
            try:
                acc = getter() or {}
                return str(acc.get("name") or "").strip(), str(acc.get("pwd") or "")
            except Exception:
                pass
        return "", ""

    def _lookup_query(self) -> str:
        code = str(self._info.get("code") or self._seed.get("course_code") or self._seed.get("code") or "").strip()
        if code:
            return code
        return str(self._info.get("name") or self._seed.get("course_name") or self._seed.get("name") or "").strip()

    def _on_theme_changed(self):
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        for pill in (self._pill_code, self._pill_assess, self._pill_online):
            try:
                pill.refresh_theme()
            except RuntimeError:
                pass
        self._render_all()

    @staticmethod
    def _clear_layout(layout):
        while layout.count():
            it = layout.takeAt(0)
            w = it.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            elif it.layout() is not None:
                CourseCatalogDetailDialog._clear_layout(it.layout())

    def _render_all(self):
        p = theme_palette()
        sec_c = str(p["subtext"])
        text_c = str(p["text"])

        code = str(self._info.get("code") or "").strip()
        self._pill_code.setVisible(bool(code))
        if code:
            self._pill_code.set_state(code, "muted")

        assess_txt, assess_tone = _assess_display_and_tone(str(self._info.get("assess") or ""))
        self._pill_assess.set_state(f"考核：{assess_txt}" if assess_txt != "—" else "考核未知", assess_tone)
        self._pill_online.setVisible(str(self._info.get("is_online") or "") == "是")

        sub_parts = []
        if self._info.get("en_name"):
            sub_parts.append(str(self._info["en_name"]))
        if self._info.get("assess_source"):
            sub_parts.append(f"考核方式来源：{self._info['assess_source']}")
        if self._info.get("catalog_assess") and self._info.get("catalog_assess") != self._info.get("assess"):
            sub_parts.append(f"课程信息库标注：{self._info['catalog_assess']}")
        self._lbl_subtitle.setText(" · ".join(sub_parts) if sub_parts else "尚未同步课程信息库扩展字段")
        self._lbl_subtitle.setStyleSheet(f"color: {sec_c}; background: transparent;")

        cat_hit = bool(self._info.get("catalog_hit"))
        self._btn_refresh_cat.setVisible(cat_hit)
        self._btn_refresh_cat.setEnabled(not self._loading_catalog)
        if not cat_hit:
            self._sync_banner.setVisible(True)
            if self._loading_catalog:
                self._lbl_sync_tip.setText("正在从教务系统课程信息库查询该课程（约 3 秒）…")
                self._btn_fetch_catalog.setEnabled(False)
            else:
                self._lbl_sync_tip.setText("该课程尚未录入本地课程信息库（可在顶部点击「课程库」同步全校或在此单课查询）。")
                self._btn_fetch_catalog.setEnabled(True)
        else:
            self._sync_banner.setVisible(False)
        self._lbl_sync_tip.setStyleSheet(f"color: {sec_c}; background: transparent;")

        # 填充 25 列字段网格
        self._clear_layout(self._cat_grid)
        assess_val = str(self._info.get("assess") or "").strip() or "—"
        if self._info.get("assess_source"):
            assess_val = f"{assess_val}（{self._info['assess_source']}）"
        fields = [
            ("课程编号", self._info.get("code") or "—"),
            ("课程简称", self._info.get("short_name") or ""),
            ("英文名称", self._info.get("en_name") or ""),
            ("开课单位", self._info.get("dept") or "—"),
            ("课程类别", self._info.get("category") or "—"),
            ("通选课类别", self._info.get("general_cat") or ""),
            ("课程性质", self._info.get("nature") or "—"),
            ("课程属性", self._info.get("attr") or "—"),
            ("考核方式", assess_val),
            ("是否网络课", _online_badge_text(str(self._info.get("is_online") or ""))),
            ("学分", _fmt_credit(self._info.get("credit")) if self._info.get("credit") else "—"),
            ("学时明细", _format_hours_summary(self._info) or "—"),
            ("课程负责人", self._info.get("leader") or ""),
            ("课程层次", self._info.get("level") or ""),
            ("课程分类", self._info.get("classification") or ""),
            ("版本号", self._info.get("version") or ""),
            ("状态", self._info.get("status") or ""),
        ]
        if self._info.get("catalog_assess") and self._info.get("catalog_assess") != self._info.get("assess"):
            fields.append(("库内考核方式", str(self._info["catalog_assess"])))
        row_i = 0
        for k, v in fields:
            val_s = str(v or "").strip()
            if not val_s:
                continue
            lk = CaptionLabel(k, self._cat_card)
            lk.setStyleSheet(f"color: {sec_c}; background: transparent;")
            lv = BodyLabel(val_s, self._cat_card)
            lv.setWordWrap(True)
            lv.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lv.setStyleSheet(f"color: {text_c}; background: transparent;")
            self._cat_grid.addWidget(lk, row_i, 0, Qt.AlignTop)
            self._cat_grid.addWidget(lv, row_i, 1)
            row_i += 1
        self._cat_grid.setColumnStretch(1, 1)

        # 二级详情区
        jx02id = str(self._info.get("jx02id") or "").strip()
        self._btn_load_detail.setEnabled(bool(jx02id) and not self._loading_detail)
        self._btn_load_detail.setText("重新加载详情" if self._info.get("detail") else "加载查看详情")
        _ensure_btn_min_width(self._btn_load_detail)
        self._clear_layout(self._det_content)
        det = self._info.get("detail")
        if self._loading_detail:
            lbl = CaptionLabel("正在加载课程查看详情…", self._detail_card)
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._det_content.addWidget(lbl)
        elif isinstance(det, dict) and det:
            dgrid = QGridLayout()
            dgrid.setHorizontalSpacing(14)
            dgrid.setVerticalSpacing(6)
            det_fields = [
                ("全英课程", det.get("is_english")),
                ("课程难易程度", det.get("difficulty")),
                ("课程大类", det.get("course_group")),
                ("学位课程", det.get("is_degree")),
                ("指导性意见课程", det.get("is_guideline")),
                ("周学时", det.get("weekly_hours")),
                ("申请人", " / ".join(x for x in (det.get("applicant"), det.get("applicant_dept")) if x)),
                ("先修课程", det.get("prerequisites")),
                ("课程简介", det.get("intro")),
                ("新增课程原因", det.get("create_reason")),
            ]
            dr = 0
            for k, v in det_fields:
                vs = str(v or "").strip()
                if not vs:
                    continue
                lk = CaptionLabel(k, self._detail_card)
                lk.setStyleSheet(f"color: {sec_c}; background: transparent;")
                lv = BodyLabel(vs, self._detail_card)
                lv.setWordWrap(True)
                lv.setTextInteractionFlags(Qt.TextSelectableByMouse)
                lv.setStyleSheet(f"color: {text_c}; background: transparent;")
                dgrid.addWidget(lk, dr, 0, Qt.AlignTop)
                dgrid.addWidget(lv, dr, 1)
                dr += 1
            if dr == 0:
                lbl = CaptionLabel("教务详情页未填写更多扩展信息。", self._detail_card)
                lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
                self._det_content.addWidget(lbl)
            else:
                dgrid.setColumnStretch(1, 1)
                self._det_content.addLayout(dgrid)
        else:
            msg = "点击右上角「加载查看详情」按需获取先修课程、课程简介、全英标识与难易程度。" if jx02id else "需先从课程信息库获取到课程 ID 后才可加载查看详情。"
            lbl = CaptionLabel(msg, self._detail_card)
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._det_content.addWidget(lbl)

        # 教学大纲区
        self._btn_load_syl.setEnabled(bool(jx02id) and not self._loading_syllabi)
        self._btn_load_syl.setText("刷新教学大纲" if self._info.get("syllabi") is not None else "加载教学大纲")
        _ensure_btn_min_width(self._btn_load_syl)
        self._clear_layout(self._syl_content)
        syls = self._info.get("syllabi")
        if self._loading_syllabi:
            lbl = CaptionLabel("正在加载教学大纲列表…", self._syl_card)
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._syl_content.addWidget(lbl)
        elif isinstance(syls, list):
            if not syls:
                lbl = CaptionLabel("教务系统暂无该课程的教学大纲附件。", self._syl_card)
                lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
                self._syl_content.addWidget(lbl)
            else:
                for syl in syls:
                    row = QHBoxLayout()
                    row.setSpacing(6)
                    fname = str(syl.get("name") or "教学大纲.pdf")
                    fn_lbl = BodyLabel(fname, self._syl_card)
                    fn_lbl.setWordWrap(True)
                    fn_lbl.setStyleSheet(f"color: {text_c}; background: transparent;")
                    row.addWidget(fn_lbl, 1)

                    btn_open = PrimaryPushButton(FIF.DOCUMENT, "打开 PDF", self._syl_card)
                    btn_save = PushButton(FIF.SAVE, "另存为", self._syl_card)
                    btn_pv = PushButton(FIF.GLOBE, "网页预览", self._syl_card)
                    for b in (btn_open, btn_save, btn_pv):
                        _ensure_btn_min_width(b)
                    fjid = str(syl.get("fjid") or "")
                    busy = fjid in self._syllabus_downloading
                    btn_open.setEnabled(not busy)
                    btn_save.setEnabled(not busy)
                    btn_open.clicked.connect(lambda _c=False, s=syl: self._download_syllabus(s, save_as=False))
                    btn_save.clicked.connect(lambda _c=False, s=syl: self._download_syllabus(s, save_as=True))
                    pv_url = str(syl.get("preview_url") or "")
                    btn_pv.setEnabled(bool(pv_url))
                    btn_pv.clicked.connect(lambda _c=False, u=pv_url: self._open_web(u))
                    row.addWidget(btn_open)
                    row.addWidget(btn_save)
                    row.addWidget(btn_pv)
                    self._syl_content.addLayout(row)
        else:
            msg = "点击右上角「加载教学大纲」按需获取官方 PDF 大纲。" if jx02id else "需先从课程信息库获取到课程 ID 后才可加载教学大纲。"
            lbl = CaptionLabel(msg, self._syl_card)
            lbl.setWordWrap(True)
            lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
            self._syl_content.addWidget(lbl)

    def _merge_and_refresh_info(self, updated_catalog: Optional[dict[str, Any]] = None):
        if callable(self._on_catalog_updated):
            new_info = self._on_catalog_updated(
                str(self._info.get("code") or self._seed.get("course_code") or self._seed.get("code") or ""),
                str(self._info.get("name") or self._seed.get("course_name") or self._seed.get("name") or ""),
                updated_catalog,
            )
            if isinstance(new_info, dict):
                self._info = new_info
                return
        if isinstance(updated_catalog, dict):
            courses = updated_catalog.get("courses") or {}
            ck = str(self._info.get("code") or "").strip().upper()
            if ck and ck in courses:
                self._info = resolve_course_info(
                    ck,
                    str(self._info.get("name") or ""),
                    catalog_courses=courses,
                )

    def _fetch_catalog_entry(self, *, auto: bool = False):
        if self._loading_catalog:
            return
        user, pwd = self._creds()
        cli = getattr(self.plugin, "jw_client", None)
        store = getattr(self.plugin, "jw_store", None)
        q = self._lookup_query()
        if not user or not pwd or cli is None or not q:
            if not auto:
                self._toast("warning", "无法查询", "缺少账号凭据或课程编号/名称")
            return
        self._loading_catalog = True
        self._render_all()

        def _job():
            return cli.query_course_catalog(user, pwd, q, page_index=1)

        def _done(res):
            self._loading_catalog = False
            if self._closed:
                return
            try:
                if isinstance(res, Exception):
                    self._render_all()
                    if not auto:
                        self._toast("error", "查询课程信息失败", str(res))
                    return
                items = list((res or {}).get("items") or [])
                if items and store is not None:
                    updated_cat = store.merge_course_catalog_items(items)
                    target_code = str(self._info.get("code") or "").strip().upper()
                    if not target_code:
                        norm_nm = jw_client.normalize_course_name(str(self._info.get("name") or ""))
                        matched = next(
                            (it for it in items if jw_client.normalize_course_name(str(it.get("name") or "")) == norm_nm),
                            items[0],
                        )
                        self._info["code"] = str(matched.get("code") or "").strip().upper()
                    self._merge_and_refresh_info(updated_cat)
                    if not auto:
                        self._toast("success", "已更新", "已从课程信息库同步该课程数据")
                elif not auto:
                    self._toast("warning", "未找到记录", f"课程信息库中未查询到「{q}」")
                self._render_all()
            except RuntimeError:
                pass

        run_bg(_job, "jw_catalog_one", _done)

    def _fetch_secondary_detail(self):
        jx02id = str(self._info.get("jx02id") or "").strip()
        user, pwd = self._creds()
        cli = getattr(self.plugin, "jw_client", None)
        store = getattr(self.plugin, "jw_store", None)
        if not jx02id or not user or not pwd or cli is None or self._loading_detail:
            return
        self._loading_detail = True
        self._render_all()

        def _job():
            return cli.fetch_course_detail(user, pwd, jx02id)

        def _done(res):
            self._loading_detail = False
            if self._closed:
                return
            try:
                if isinstance(res, Exception):
                    self._render_all()
                    self._toast("error", "加载查看详情失败", str(res))
                    return
                self._info["detail"] = dict(res or {})
                ck = str(self._info.get("code") or "").strip().upper()
                if store is not None and ck:
                    updated_cat = store.update_course_catalog_extra(ck, detail=self._info["detail"])
                    self._merge_and_refresh_info(updated_cat)
                self._render_all()
            except RuntimeError:
                pass

        run_bg(_job, "jw_course_detail", _done)

    def _fetch_syllabi(self):
        jx02id = str(self._info.get("jx02id") or "").strip()
        user, pwd = self._creds()
        cli = getattr(self.plugin, "jw_client", None)
        store = getattr(self.plugin, "jw_store", None)
        if not jx02id or not user or not pwd or cli is None or self._loading_syllabi:
            return
        self._loading_syllabi = True
        self._render_all()

        def _job():
            return cli.fetch_course_syllabi(user, pwd, jx02id)

        def _done(res):
            self._loading_syllabi = False
            if self._closed:
                return
            try:
                if isinstance(res, Exception):
                    self._render_all()
                    self._toast("error", "加载教学大纲失败", str(res))
                    return
                self._info["syllabi"] = list(res or [])
                ck = str(self._info.get("code") or "").strip().upper()
                if store is not None and ck:
                    updated_cat = store.update_course_catalog_extra(ck, syllabi=self._info["syllabi"])
                    self._merge_and_refresh_info(updated_cat)
                self._render_all()
            except RuntimeError:
                pass

        run_bg(_job, "jw_course_syllabi", _done)

    def _download_syllabus(self, syl: dict[str, str], *, save_as: bool):
        jx02id = str(syl.get("jx02id") or self._info.get("jx02id") or "").strip()
        fjid = str(syl.get("fjid") or "").strip()
        safe_name = _sanitize_pdf_filename(str(syl.get("name") or "syllabus.pdf"))
        user, pwd = self._creds()
        cli = getattr(self.plugin, "jw_client", None)
        store = getattr(self.plugin, "jw_store", None)
        if not jx02id or not fjid or not user or not pwd or cli is None:
            self._toast("warning", "无法下载", "缺少教学大纲参数或账号凭据")
            return

        target_path: Optional[Path] = None
        if save_as:
            chosen, _ = QFileDialog.getSaveFileName(self, "另存教学大纲 PDF", safe_name, "PDF (*.pdf)")
            if not chosen:
                return
            target_path = Path(chosen)
        else:
            import tempfile
            base_dir = (store.base_dir / "syllabi") if store is not None else (Path(tempfile.gettempdir()) / "stu_jw_syllabi")
            code_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", str(self._info.get("code") or "course"))
            target_path = base_dir / f"{code_tag}_{fjid[:8]}_{safe_name}"
            if target_path.is_file() and target_path.stat().st_size > 0:
                _open_local_path(target_path)
                return

        self._syllabus_downloading.add(fjid)
        self._render_all()

        def _job():
            return cli.download_course_syllabus(user, pwd, jx02id, fjid)

        def _done(res):
            self._syllabus_downloading.discard(fjid)
            if self._closed:
                return
            try:
                if isinstance(res, Exception) or not res:
                    self._render_all()
                    self._toast("error", "下载教学大纲失败", str(res or "空文件"))
                    return
                assert target_path is not None
                target_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = target_path.with_suffix(target_path.suffix + ".tmp")
                tmp.write_bytes(bytes(res))
                os.replace(tmp, target_path)
                self._render_all()
                if save_as:
                    self._toast("success", "已保存", f"教学大纲已保存至 {target_path}")
                else:
                    _open_local_path(target_path)
            except Exception as e:
                self._render_all()
                self._toast("error", "保存失败", str(e))

        run_bg(_job, "jw_syllabus_dl", _done)

    def _toast(self, level: str, title: str, content: str):
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        show_toast(level, title, content, parent=self, logger=logger)

    def _open_web(self, url: str):
        if not url:
            return
        cli = getattr(self.plugin, "jw_client", None)
        final_url = cli.resolve_web_url(url) if cli is not None else url
        webbrowser.open(final_url)

    def _open_catalog_web(self):
        self._open_web(JW_COURSE_CATALOG_URL)

    def _open_in_mystu(self):
        cname = str(self._info.get("name") or self._seed.get("course_name") or "").strip()
        if cname and callable(getattr(self.plugin, "show_panel", None)):
            self.plugin.show_panel("mystu", mystu_course=cname)
        self.accept()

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
# 课程详情弹窗
# =========================================================================

class CourseDetailDialog(FramelessDialog):
    """点击课表课程卡片后弹出的详情窗（支持网课链接复制/打开、课程信息与懒加载二维码）。"""

    def __init__(
        self,
        plugin,
        course: dict[str, Any],
        parent=None,
        *,
        resolved_info: Optional[dict[str, Any]] = None,
        on_open_catalog_detail=None,
    ):
        super().__init__(parent, resizable=False, stay_on_top=False)
        self.plugin = plugin
        self.course = dict(course or {})
        self._resolved_info = dict(resolved_info or {})
        self._on_open_catalog_detail = on_open_catalog_detail
        self._closed = False

        cname = str(self.course.get("course_name") or "课程详情")
        is_lab = self.course.get("kind") == "lab"
        self.setWindowTitle(cname)
        self._title_label.setText("课程详情")

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(6, 4, 6, 4)
        lay.setSpacing(10)

        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title_lbl = SubtitleLabel(cname, root)
        title_lbl.setWordWrap(True)
        hdr.addWidget(title_lbl, 1)
        self._pills: list[StatusPill] = []
        self._info_keys: list[CaptionLabel] = []
        self._info_vals: list[BodyLabel] = []
        assess_raw = str(self._resolved_info.get("assess") or "").strip()
        if assess_raw:
            a_txt, a_tone = _assess_display_and_tone(assess_raw)
            a_pill = StatusPill(a_txt, a_tone, root)
            self._pills.append(a_pill)
            hdr.addWidget(a_pill, 0, Qt.AlignTop)
        pill = StatusPill("实验课" if is_lab else "理论课", "info" if is_lab else "accent", root)
        self._pills.append(pill)
        hdr.addWidget(pill, 0, Qt.AlignTop)
        lay.addLayout(hdr)

        info_card = ThemedCardWidget(root)
        il = QGridLayout(info_card)
        il.setContentsMargins(14, 12, 14, 12)
        il.setHorizontalSpacing(14)
        il.setVerticalSpacing(8)

        wd = int(self.course.get("weekday") or 0)
        wd_txt = WEEKDAY_NAMES[wd - 1] if 1 <= wd <= 7 else "—"
        sec_lbl = str(self.course.get("section_label") or "")
        tr_lbl = str(self.course.get("time_range") or "")
        time_display = " · ".join(x for x in (wd_txt, sec_lbl, tr_lbl) if x) or "—"
        weeks_list = list(self.course.get("weeks") or [])
        weeks_raw = str(self.course.get("week_sec_raw") or "")
        if not weeks_raw and weeks_list:
            weeks_raw = f"第 {','.join(str(w) for w in weeks_list)} 周"

        rows = [
            ("授课教师", str(self.course.get("teacher") or "未注明")),
            ("上课地点", str(self.course.get("room") or "未注明")),
            ("上课时间", time_display),
            ("周次信息", weeks_raw or "—"),
        ]
        if self._resolved_info.get("code"):
            rows.append(("课程编号", str(self._resolved_info["code"])))
        if assess_raw:
            src = str(self._resolved_info.get("assess_source") or "").strip()
            rows.append(("考核方式", f"{assess_raw}（{src}）" if src else assess_raw))
        cat_txt = str(self._resolved_info.get("category") or "").strip()
        if str(self._resolved_info.get("is_online") or "") == "是":
            cat_txt = f"{cat_txt} · 网络课" if cat_txt else "网络课"
        if cat_txt:
            rows.append(("课程类别", cat_txt))
        cr_parts = []
        if self._resolved_info.get("credit"):
            cr_parts.append(f"{_fmt_credit(self._resolved_info['credit'])} 学分")
        if self._resolved_info.get("total_hours"):
            cr_parts.append(f"{self._resolved_info['total_hours']} {self._resolved_info.get('hours_unit') or '学时'}")
        if cr_parts:
            rows.append(("学分 / 学时", " · ".join(cr_parts)))
        if self._resolved_info.get("dept"):
            rows.append(("开课单位", str(self._resolved_info["dept"])))
        if self.course.get("class_group"):
            rows.append(("班级 / 分组", str(self.course["class_group"])))
        if self.course.get("extra"):
            rows.append(("补充信息", str(self.course["extra"])))

        p = theme_palette()
        sec_c = str(p["subtext"])
        text_c = str(p["text"])
        for idx, (k, v) in enumerate(rows):
            lk = CaptionLabel(k, info_card)
            lk.setStyleSheet(f"color: {sec_c}; background: transparent;")
            lv = BodyLabel(v, info_card)
            lv.setWordWrap(True)
            lv.setTextInteractionFlags(Qt.TextSelectableByMouse)
            lv.setStyleSheet(f"color: {text_c}; background: transparent;")
            self._info_keys.append(lk)
            self._info_vals.append(lv)
            il.addWidget(lk, idx, 0, Qt.AlignTop)
            il.addWidget(lv, idx, 1)
        il.setColumnStretch(1, 1)
        lay.addWidget(info_card)

        online = str(self.course.get("online_info") or "").strip()
        if online:
            ol_card = ThemedCardWidget(root)
            oll = QVBoxLayout(ol_card)
            oll.setContentsMargins(14, 10, 14, 10)
            oll.setSpacing(6)
            oll.addWidget(StrongBodyLabel("网课群号与链接", ol_card))
            ol_txt = BodyLabel(online, ol_card)
            ol_txt.setWordWrap(True)
            ol_txt.setTextInteractionFlags(Qt.TextSelectableByMouse)
            oll.addWidget(ol_txt)

            btn_row = QHBoxLayout()
            btn_copy = PushButton(FIF.COPY, "复制信息", ol_card)
            btn_copy.clicked.connect(lambda *_: self._copy_text(online))
            btn_row.addWidget(btn_copy)
            found_url = _extract_first_url(online)
            if found_url:
                btn_open = PrimaryPushButton(FIF.LINK, "打开链接", ol_card)
                btn_open.clicked.connect(lambda *_, u=found_url: webbrowser.open(u))
                btn_row.addWidget(btn_open)
            btn_row.addStretch(1)
            oll.addLayout(btn_row)
            lay.addWidget(ol_card)

        qr_url = str(self.course.get("qr_url") or "").strip()
        self._qr_label: Optional[QLabel] = None
        if qr_url:
            qr_card = ThemedCardWidget(root)
            ql = QVBoxLayout(qr_card)
            ql.setContentsMargins(14, 10, 14, 10)
            ql.setSpacing(6)
            ql.addWidget(StrongBodyLabel("课程二维码", qr_card))
            self._qr_label = QLabel("正在加载二维码…", qr_card)
            self._qr_label.setAlignment(Qt.AlignCenter)
            self._qr_label.setMinimumHeight(140)
            self._qr_label.setStyleSheet(f"color: {sec_c}; background: transparent;")
            ql.addWidget(self._qr_label)
            lay.addWidget(qr_card)
            self._load_qr(qr_url)

        foot = QHBoxLayout()
        btn_mystu = PushButton(FIF.BOOK_SHELF, "MYSTU 课件/作业", root)
        btn_mystu.clicked.connect(self._open_in_mystu)
        _ensure_btn_min_width(btn_mystu)
        foot.addWidget(btn_mystu)
        if self._resolved_info.get("code") or self.course.get("course_name"):
            btn_cat = PushButton(FIF.INFO, "完整课程信息 / 教学大纲", root)
            btn_cat.clicked.connect(self._open_full_catalog_detail)
            _ensure_btn_min_width(btn_cat)
            foot.addWidget(btn_cat)
        foot.addStretch(1)
        btn_close = PushButton("关闭", root)
        btn_close.clicked.connect(self.accept)
        _ensure_btn_min_width(btn_close)
        foot.addWidget(btn_close)
        lay.addLayout(foot)

        self.add_content(root, 1)
        self.fit_initial_size(500, 480 if qr_url else 380, min_w=400, min_h=260, parent=parent)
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
        for lk in getattr(self, "_info_keys", ()):
            try:
                set_themed_label_style(lk, sec_c)
            except RuntimeError:
                pass
        for lv in getattr(self, "_info_vals", ()):
            try:
                set_themed_label_style(lv, text_c)
            except RuntimeError:
                pass
        if getattr(self, "_qr_label", None) is not None:
            self._qr_label.setStyleSheet(f"color: {sec_c}; background: transparent;")

    def _open_full_catalog_detail(self):
        if callable(self._on_open_catalog_detail):
            self._on_open_catalog_detail(self.course, self._resolved_info)
        else:
            info = self._resolved_info or resolve_course_info(
                str(self.course.get("course_code") or ""),
                str(self.course.get("course_name") or ""),
            )
            dlg = CourseCatalogDetailDialog(self.plugin, self.course, info, parent=self.parentWidget())
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        self.accept()

    def _open_in_mystu(self):
        cname = str(self.course.get("course_name") or "").strip()
        if cname and callable(getattr(self.plugin, "show_panel", None)):
            self.plugin.show_panel("mystu", mystu_course=cname)
        self.accept()

    def _copy_text(self, text: str):
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        show_toast("success", "已复制", "已复制到剪贴板", parent=self, logger=logger)

    def _load_qr(self, qr_url: str):
        acc = self.plugin.get_current_account() if callable(getattr(self.plugin, "get_current_account", None)) else {}
        user = str((acc or {}).get("name") or "").strip()
        pwd = str((acc or {}).get("pwd") or "")
        cli = getattr(self.plugin, "jw_client", None)
        if not user or not pwd or cli is None:
            if self._qr_label is not None:
                self._qr_label.setText("无法加载二维码（缺少账号凭据）")
            return

        def _job():
            return cli.fetch_qr_image_bytes(user, pwd, qr_url)

        def _done(res):
            if self._closed or self._qr_label is None:
                return
            try:
                if isinstance(res, Exception) or not res:
                    self._qr_label.setText("二维码加载失败")
                    return
                pix = QPixmap()
                if pix.loadFromData(bytes(res)):
                    self._qr_label.setPixmap(pix.scaled(180, 180, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                    self._qr_label.setText("")
                else:
                    self._qr_label.setText("无法解析二维码图片")
            except RuntimeError:
                pass

        run_bg(_job, "jw_load_qr", _done, log_level=None)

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
# 课表单元格内的课程卡片
# =========================================================================

class _CourseCard(QFrame):
    clicked = Signal(dict)

    def __init__(
        self,
        course: dict[str, Any],
        parent=None,
        *,
        show_weeks: bool = False,
        resolved_info: Optional[dict[str, Any]] = None,
    ):
        super().__init__(parent)
        self.course = dict(course)
        self.resolved_info = dict(resolved_info or {})
        self.setCursor(Qt.PointingHandCursor)
        self.setObjectName("jwCourseCard")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 5, 6, 5)
        lay.setSpacing(2)

        is_lab = self.course.get("kind") == "lab"
        cname = str(self.course.get("course_name") or "")
        display_name = f"[实验] {cname}" if is_lab else cname
        self._lbl_name = QLabel(display_name, self)
        self._lbl_name.setWordWrap(True)
        lay.addWidget(self._lbl_name)

        # 紧凑考核方式 / 网络课标签
        assess_txt = str(self.resolved_info.get("assess") or "").strip()
        is_online = str(self.resolved_info.get("is_online") or "") == "是"
        self._lbl_assess: Optional[QLabel] = None
        self._lbl_online: Optional[QLabel] = None
        if assess_txt or is_online:
            badge_row = QHBoxLayout()
            badge_row.setContentsMargins(0, 1, 0, 1)
            badge_row.setSpacing(3)
            if assess_txt:
                self._lbl_assess = QLabel(assess_txt, self)
                self._lbl_assess.setObjectName("jwCourseAssessTag")
                self._lbl_assess.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
                badge_row.addWidget(self._lbl_assess)
            if is_online:
                self._lbl_online = QLabel("网络", self)
                self._lbl_online.setObjectName("jwCourseOnlineTag")
                self._lbl_online.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
                badge_row.addWidget(self._lbl_online)
            badge_row.addStretch(1)
            lay.addLayout(badge_row)

        meta_parts: list[str] = []
        if self.course.get("room"):
            meta_parts.append(f"@{self.course['room']}")
        if self.course.get("teacher"):
            meta_parts.append(str(self.course["teacher"]))
        if show_weeks:
            wk_raw = re.sub(r"\[[^\]]*\]", "", str(self.course.get("week_sec_raw") or "")).strip()
            if not wk_raw and self.course.get("weeks"):
                wk_raw = f"第{','.join(str(w) for w in self.course['weeks'])}周"
            if wk_raw:
                meta_parts.append(wk_raw)
        if self.course.get("time_range") and not show_weeks:
            meta_parts.append(str(self.course["time_range"]))
        self._lbl_meta = QLabel("\n".join(meta_parts), self)
        self._lbl_meta.setWordWrap(True)
        lay.addWidget(self._lbl_meta)
        lay.addStretch(1)

        tip_lines = [display_name]
        if self.resolved_info.get("code"):
            tip_lines.append(f"编号：{self.resolved_info['code']}")
        if assess_txt:
            src = str(self.resolved_info.get("assess_source") or "").strip()
            tip_lines.append(f"考核：{assess_txt}（{src}）" if src else f"考核：{assess_txt}")
        if self.resolved_info.get("category"):
            tip_lines.append(f"类别：{self.resolved_info['category']}")
        if self.resolved_info.get("credit"):
            tip_lines.append(f"学分：{_fmt_credit(self.resolved_info['credit'])}")
        if is_online:
            tip_lines.append("形式：网络课")
        if self.course.get("teacher"):
            tip_lines.append(f"教师：{self.course['teacher']}")
        if self.course.get("room"):
            tip_lines.append(f"地点：{self.course['room']}")
        if self.course.get("time_range"):
            tip_lines.append(f"时间：{self.course.get('section_label', '')} {self.course['time_range']}")
        if self.course.get("week_sec_raw"):
            tip_lines.append(f"排课：{self.course['week_sec_raw']}")
        tip_lines.append("点击查看课程详情")
        self.setToolTip("\n".join(tip_lines))

        self.apply_theme()

    def apply_theme(self):
        dark = isDarkTheme()
        is_lab = self.course.get("kind") == "lab"
        bg, border, accent = _course_palette(str(self.course.get("course_name") or ""), is_lab=is_lab, dark=dark)
        sub_c = "#CBD5E1" if dark else "#475569"
        self.setStyleSheet(
            f"#jwCourseCard {{ background: {bg}; border: 1px solid {border}; border-left: 3px solid {accent}; border-radius: 6px; }}"
            f"#jwCourseCard:hover {{ border: 1px solid {accent}; border-left: 3px solid {accent}; }}"
        )
        self._lbl_name.setStyleSheet(f"color: {accent}; font-size: 11px; font-weight: 700; background: transparent; border: none;")
        self._lbl_meta.setStyleSheet(f"color: {sub_c}; font-size: 10px; background: transparent; border: none;")
        if self._lbl_assess is not None:
            assess_txt = self._lbl_assess.text().strip()
            if assess_txt == "考试":
                t_bg = "#4A2C16" if dark else "#FEF3C7"
                t_bd = "#B45309" if dark else "#F59E0B"
                t_fg = "#FCD34D" if dark else "#B45309"
            else:
                t_bg = "#1E3A4C" if dark else "#E0F2FE"
                t_bd = "#0284C7" if dark else "#7DD3FC"
                t_fg = "#7DD3FC" if dark else "#0369A1"
            self._lbl_assess.setStyleSheet(
                f"color: {t_fg}; background: {t_bg}; border: 1px solid {t_bd}; "
                f"border-radius: 3px; padding: 0px 4px; font-size: 9px; font-weight: 700;"
            )
        if self._lbl_online is not None:
            o_bg = "#1E332B" if dark else "#DCFCE7"
            o_bd = "#15803D" if dark else "#86EFAC"
            o_fg = "#86EFAC" if dark else "#15803D"
            self._lbl_online.setStyleSheet(
                f"color: {o_fg}; background: {o_bg}; border: 1px solid {o_bd}; "
                f"border-radius: 3px; padding: 0px 4px; font-size: 9px; font-weight: 600;"
            )

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.course)
        super().mouseReleaseEvent(event)


def _group_day_section_clusters(courses: list[dict[str, Any]]) -> list[tuple[int, int, list[dict[str, Any]]]]:
    """将单日课程归一化为 [start_sec, end_sec]（1..13）并合并重叠区间为跨行簇。"""
    norm: list[tuple[int, int, str, dict[str, Any]]] = []
    for c in courses or []:
        raw_secs = c.get("sections") or []
        secs = sorted({max(1, min(13, int(s))) for s in raw_secs})
        if not secs:
            bp = max(0, min(len(BIG_PERIOD_META) - 1, int(c.get("big_period") or 0)))
            secs = list(BIG_PERIOD_META[bp]["sections"])
        norm.append((secs[0], secs[-1], str(c.get("course_name") or ""), c))
    norm.sort(key=lambda t: (t[0], t[1], t[2]))

    clusters: list[tuple[int, int, list[dict[str, Any]]]] = []
    for start_s, end_s, _nm, course in norm:
        if clusters and start_s <= clusters[-1][1]:
            prev_s, prev_e, items = clusters[-1]
            items.append(course)
            clusters[-1] = (prev_s, max(prev_e, end_s), items)
        else:
            clusters.append((start_s, end_s, [course]))
    return clusters


# =========================================================================
# 教务系统主页面（嵌入「汕大助手」左侧导航）
# =========================================================================

class JwPageWidget(QWidget):
    """汕头大学教务系统原生 Fluent 工作页（课表与已选课程 / 成绩 / 考试 / 学业进度）。"""

    _SUB_KEYS = ("timetable", "grades", "exams", "progress")
    _LAZY_SUB_ATTRS: dict[str, str] = {
        # grades
        "lblGpaVal": "grades",
        "lblGpaSub": "grades",
        "lblCreditsVal": "grades",
        "lblCreditsSub": "grades",
        "lblAvgScoreVal": "grades",
        "lblAvgScoreSub": "grades",
        "cmbGradeTerm": "grades",
        "cmbGradeAttr": "grades",
        "cmbGradeNature": "grades",
        "editGradeKw": "grades",
        "btnPrivacy": "grades",
        "btnGradesCourses": "grades",
        "btnGradesLevel": "grades",
        "lblGradesTip": "grades",
        "gradesStack": "grades",
        "tableGrades": "grades",
        "tableLevelExams": "grades",
        # exams
        "examBanner": "exams",
        "lblExamCountdown": "exams",
        "lblExamNextDetail": "exams",
        "btnExamExport": "exams",
        "cmbExamTerm": "exams",
        "chkExamUpcoming": "exams",
        "btnExamsUnified": "exams",
        "btnExamsInClass": "exams",
        "tableExams": "exams",
        # progress
        "lblProgTitle": "progress",
        "lblProgCredits": "progress",
        "progTotalBar": "progress",
        "btnProgCat": "progress",
        "btnProgGen": "progress",
        "btnProgPlan": "progress",
        "cmbProgAssess": "progress",
        "editPlanKw": "progress",
        "progStack": "progress",
        "tableProgCats": "progress",
        "lblProgCatDetail": "progress",
        "tableProgCourses": "progress",
        "tableProgGen": "progress",
        "tableProgGenCourses": "progress",
        "tablePlan": "progress",
    }
    _catalog_sync_progress = Signal(int, int, int, int, int)  # page, total_pages, total_count, synced_count, cached_count
    _catalog_enrich_tick = Signal()

    def __getattr__(self, name: str):
        sub = self._LAZY_SUB_ATTRS.get(name)
        if sub is not None and "_sub_hosts" in self.__dict__:
            self._ensure_sub_built(sub)
            if name in self.__dict__:
                return self.__dict__[name]
        raise AttributeError(f"{type(self).__name__!r} object has no attribute {name!r}")

    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._disposed = False
        self._account_gen = 0
        self._active_account: str = jw_client._norm_user(self._current_creds()[0])
        self._tt_default_term: str = ""
        self._exam_default_term: str = ""
        self._current_sub = "timetable"
        self._busy_count = 0
        self._inflight_loads: set = set()
        self._detail_dlgs: list[FramelessDialog] = []

        # 各子页内存数据与加载标记
        self._tt_data: Optional[dict[str, Any]] = None
        self._tt_loaded = False
        self._tt_view_mode = "grid"
        self._selected_needs_backfill = False
        self._selected_backfill_terms: set[str] = set()
        self._selected_displayed: list[dict[str, Any]] = []
        self._grades_data: Optional[dict[str, Any]] = None
        self._grades_loaded = False
        self._grades_filtered: list[dict[str, Any]] = []
        self._grades_view_mode = "courses"
        self._exams_data: Optional[dict[str, Any]] = None
        self._exams_loaded = False
        self._exams_view_mode = "unified"
        self._progress_data: Optional[dict[str, Any]] = None
        self._progress_loaded = False
        self._progress_view_mode = "categories"
        self._prog_courses_displayed: list[dict[str, Any]] = []
        self._gen_courses_displayed: list[dict[str, Any]] = []
        self._plan_displayed: list[dict[str, Any]] = []
        self._gen_display_rows: list[dict[str, Any]] = []
        self._privacy_hidden = bool(_get_privacy_hidden())

        # 跨账号共享课程库与被动本地缓存索引（零网络开销）
        self._catalog_data: dict[str, Any] = {
            "courses": {},
            "sync_state": {"next_page": 1, "total_pages": 0, "total_count": 0, "complete": False, "updated_at": ""},
            "updated_at": "",
        }
        self._passive_grades_rows: list[dict[str, Any]] = []
        self._passive_plan_rows: list[dict[str, Any]] = []
        self._course_indices: dict[str, Any] = build_course_lookup_indices()
        self._course_data_ver = 0
        self._prog_cat_render_sig = None
        self._prog_gen_render_sig = None
        self._prog_plan_render_sig = None
        self._tt_grid_render_ver = -1
        self._selected_render_ver = -1
        self._catalog_syncing = False
        self._catalog_sync_is_refresh = False
        self._catalog_sync_cancel: Optional[threading.Event] = None
        self._catalog_checkpoint_lock = threading.Lock()
        self._catalog_checkpoint_snapshot: Optional[dict[str, Any]] = None
        self._catalog_enriching = False
        self._catalog_enrich_cancel: Optional[threading.Event] = None
        self._catalog_enrich_attempted: set[str] = set()

        # 动态着色引用的控件列表
        self._progress_from_cache = False
        self._sub_labels: list[QLabel] = []
        self._course_cards: list[_CourseCard] = []
        self._grid_headers: list[QLabel] = []
        self._grid_cells: list[QFrame] = []

        self._enrich_refresh_timer = QTimer(self)
        self._enrich_refresh_timer.setSingleShot(True)
        self._enrich_refresh_timer.setInterval(400)
        self._enrich_refresh_timer.timeout.connect(self._flush_catalog_enrich_ui)

        self._catalog_sync_progress.connect(self._on_catalog_sync_progress)
        self._catalog_enrich_tick.connect(self._on_catalog_enrich_tick)

        self.setStyleSheet("background: transparent;")
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # ── 顶部标题栏与操作按钮 ──
        top_card = CardWidget(self)
        tl = QHBoxLayout(top_card)
        tl.setContentsMargins(14, 10, 14, 10)
        tl.setSpacing(8)

        self.lblTitle = StrongBodyLabel("教务系统", top_card)
        self.lblAccount = CaptionLabel("", top_card)
        self._sub_labels.append(self.lblAccount)
        self.pillStatus = StatusPill("未加载", "muted", top_card)

        self.btnCatalogSync = PushButton(FIF.BOOK_SHELF, "课程库 (0)", top_card)
        self.btnCatalogSync.clicked.connect(lambda *_: self._toggle_catalog_sync())

        self.btnCourseGrabber = PushButton(FIF.SEND, "自动抢课", top_card)
        self.btnCourseGrabber.setToolTip("打开「教务自动抢课」附属插件控制台")
        self.btnCourseGrabber.clicked.connect(lambda *_: self._open_course_grabber())

        self.btnWebMenu = DropDownPushButton(FIF.GLOBE, "教务网页", top_card)
        self.btnWebMenu.setToolTip("根据当前网络环境自动选择直连或 WebVPN 打开教务网页")
        web_menu = RoundMenu(parent=self.btnWebMenu)
        for label, url in JW_WEB_SHORTCUTS:
            act = Action(FIF.LINK, label)
            act.triggered.connect(lambda _c=False, u=url: self._open_web(u))
            web_menu.addAction(act)
        self.btnWebMenu.setMenu(web_menu)

        self.btnRefresh = PrimaryPushButton(FIF.SYNC, "刷新", top_card)
        self.btnRefresh.clicked.connect(lambda *_: self.refresh_current(force=True))
        _ensure_btn_min_width(self.btnCatalogSync)
        _ensure_btn_min_width(self.btnCourseGrabber)
        _ensure_btn_min_width(self.btnWebMenu)
        _ensure_btn_min_width(self.btnRefresh)

        tl.addWidget(self.lblTitle)
        tl.addWidget(self.lblAccount)
        tl.addWidget(self.pillStatus)
        tl.addStretch(1)
        tl.addWidget(self.btnCatalogSync)
        tl.addWidget(self.btnCourseGrabber)
        tl.addWidget(self.btnWebMenu)
        tl.addWidget(self.btnRefresh)
        root.addWidget(top_card)

        self.progressBar = IndeterminateProgressBar(self)
        self.progressBar.setFixedHeight(3)
        self.progressBar.setVisible(False)
        root.addWidget(self.progressBar)

        # 全校课程库同步内联进度条（仅同步期间显示）
        self.catalogSyncBar = CardWidget(self)
        self.catalogSyncBar.setVisible(False)
        csl = QHBoxLayout(self.catalogSyncBar)
        csl.setContentsMargins(12, 6, 12, 6)
        csl.setSpacing(10)
        self.lblCatalogSync = CaptionLabel("正在准备同步全校课程库…", self.catalogSyncBar)
        self._sub_labels.append(self.lblCatalogSync)
        self.progCatalogSync = ProgressBar(self.catalogSyncBar)
        self.progCatalogSync.setRange(0, 100)
        self.progCatalogSync.setValue(0)
        self.btnCancelCatalogSync = PushButton("暂停/取消", self.catalogSyncBar)
        self.btnCancelCatalogSync.clicked.connect(lambda *_: self._cancel_catalog_sync())
        _ensure_btn_min_width(self.btnCancelCatalogSync)
        csl.addWidget(self.lblCatalogSync)
        csl.addWidget(self.progCatalogSync, 1)
        csl.addWidget(self.btnCancelCatalogSync)
        root.addWidget(self.catalogSyncBar)

        # ── 子页面导航 ──
        self.pivot = SegmentedWidget(self)
        self.pivot.addItem("timetable", "课表", onClick=lambda: self.switch_to_tab("timetable"))
        self.pivot.addItem("grades", "成绩", onClick=lambda: self.switch_to_tab("grades"))
        self.pivot.addItem("exams", "考试", onClick=lambda: self.switch_to_tab("exams"))
        self.pivot.addItem("progress", "学业进度", onClick=lambda: self.switch_to_tab("progress"))
        root.addWidget(self.pivot)

        self.stack = QStackedWidget(self)
        self.stack.setStyleSheet("background: transparent;")
        self._built_subs: set[str] = {"timetable"}
        self._sub_hosts: dict[str, tuple[QWidget, QVBoxLayout]] = {}
        self._page_timetable = self._build_timetable_page()
        self.stack.addWidget(self._page_timetable)
        for sub_key in ("grades", "exams", "progress"):
            host = QWidget(self.stack)
            host.setStyleSheet("background: transparent;")
            hlay = QVBoxLayout(host)
            hlay.setContentsMargins(0, 0, 0, 0)
            hlay.setSpacing(0)
            self._sub_hosts[sub_key] = (host, hlay)
            setattr(self, f"_page_{sub_key}", host)
            self.stack.addWidget(host)
        root.addWidget(self.stack, 1)

        self.pivot.setCurrentItem("timetable")
        self.stack.setCurrentWidget(self._page_timetable)
        self._sync_account_header()
        self._hydrate_local_course_sources()
        self._update_catalog_sync_button()
        self.refresh_grabber_entry()
        self._apply_theme_styles()

    def _ensure_sub_built(self, tab_key: str):
        if tab_key in self._built_subs:
            return
        pair = self._sub_hosts.get(tab_key)
        if pair is None:
            return
        host, hlay = pair
        self._built_subs.add(tab_key)
        before_labels = len(self._sub_labels)
        if tab_key == "grades":
            real_page = self._build_grades_page()
        elif tab_key == "exams":
            real_page = self._build_exams_page()
        elif tab_key == "progress":
            real_page = self._build_progress_page()
        else:
            return
        hlay.addWidget(real_page, 1)
        sec_c = str(theme_palette()["subtext"])
        for lbl in self._sub_labels[before_labels:]:
            try:
                lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
            except RuntimeError:
                pass

    # ── 内部工具 ──

    @property
    def _selected_backfilling(self) -> bool:
        return bool(self._selected_backfill_terms)

    def _current_creds(self) -> tuple[str, str]:
        getter = getattr(self.plugin, "get_current_account", None)
        if callable(getter):
            try:
                acc = getter()
                if isinstance(acc, dict):
                    return str(acc.get("name") or "").strip(), str(acc.get("pwd") or "")
            except Exception:
                pass
        return "", ""

    def _snapshot_store(self) -> Optional[JwSnapshotStore]:
        return getattr(self.plugin, "jw_store", None)

    def _jw_client(self) -> Optional[JwClient]:
        return getattr(self.plugin, "jw_client", None)

    def _sync_account_header(self):
        name, _pwd = self._current_creds()
        self.lblAccount.setText(f"· {name}" if name else "")

    @staticmethod
    def _should_update_current_snapshot(
        store: Optional[JwSnapshotStore],
        user: str,
        current_key: str,
        requested_term: str,
        result_term: str,
        default_term: str,
    ) -> bool:
        if not requested_term:
            return True
        eff_term = str(result_term or requested_term or "")
        if eff_term and default_term and eff_term == default_term:
            return True
        if store is None:
            return False
        existing = store.load(user, current_key)
        if not isinstance(existing, dict) or not existing.get("term"):
            return True
        return str(existing.get("term")) == eff_term

    def _ensure_account_synced(self, *, is_active: bool = True, trigger_load: bool = True) -> bool:
        cur = jw_client._norm_user(self._current_creds()[0])
        if cur != self._active_account:
            cli = self._jw_client()
            reset_fn = getattr(cli, "reset_session", None) if cli is not None else None
            if callable(reset_fn):
                try:
                    reset_fn()
                except Exception:
                    pass
            self.on_account_changed(is_active=(is_active and trigger_load), defer_load=False)
            return True
        return False

    def _open_web(self, url: str):
        try:
            cli = self._jw_client()
            final_url = cli.resolve_web_url(url) if cli is not None else url
            webbrowser.open(final_url)
        except Exception as e:
            logger = getattr(getattr(self.plugin, "sdk", None), "logger_error", None)
            if callable(logger):
                logger(f"打开教务网页失败: {e}")

    def _begin_busy(self, status_text: str = "查询中…"):
        self._busy_count += 1
        self.btnRefresh.setEnabled(False)
        self.pillStatus.set_state(status_text, "muted")
        self.progressBar.setVisible(True)
        self.progressBar.start()

    def _end_busy(self):
        self._busy_count = max(0, self._busy_count - 1)
        if self._busy_count == 0:
            self.btnRefresh.setEnabled(True)
            self.progressBar.stop()
            self.progressBar.setVisible(False)

    def _toast(self, level: str, title: str, content: str):
        logger = getattr(getattr(self.plugin, "api", None), "logger", None)
        show_toast(level, title, content, parent=self.window(), logger=logger)

    def _set_cached_pill(self, cached_at: str, *, from_cache: bool):
        ts = str(cached_at or "").strip()
        short_ts = ts[5:16] if len(ts) >= 16 and ts[4] == "-" else ts
        if from_cache:
            self.pillStatus.set_state(f"缓存 · {short_ts}" if short_ts else "离线缓存", "info")
        else:
            self.pillStatus.set_state(f"已更新 · {short_ts}" if short_ts else "已更新", "success")

    # =========================================================================
    # 子页 1：课表与周历
    # =========================================================================

    def _build_timetable_page(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        # 控制栏
        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(8)

        bar.addWidget(BodyLabel("学期:", page))
        self.cmbTtTerm = ComboBox(page)
        self.cmbTtTerm.setMinimumWidth(145)
        self.cmbTtTerm.currentIndexChanged.connect(self._on_tt_term_changed)
        bar.addWidget(self.cmbTtTerm)

        bar.addWidget(BodyLabel("周次:", page))
        self.cmbTtWeek = ComboBox(page)
        self.cmbTtWeek.setMinimumWidth(112)
        self.cmbTtWeek.currentIndexChanged.connect(lambda *_: self._render_timetable_grid())
        bar.addWidget(self.cmbTtWeek)

        self.btnTtToday = PushButton(FIF.CALENDAR, "回到本周", page)
        self.btnTtToday.clicked.connect(self._jump_to_current_week)
        bar.addWidget(self.btnTtToday)

        self.btnTtExport = PushButton(FIF.DOWNLOAD, "导出 .ics", page)
        self.btnTtExport.clicked.connect(self._export_timetable_ics)
        bar.addWidget(self.btnTtExport)

        for b in (self.btnTtToday, self.btnTtExport):
            _ensure_btn_min_width(b)

        bar.addStretch(1)
        self.lblTtMeta = CaptionLabel("", page)
        self._sub_labels.append(self.lblTtMeta)
        bar.addWidget(self.lblTtMeta)
        lay.addLayout(bar)

        # 视图切换条（周课表 / 本学期已选课程）
        view_bar = QHBoxLayout()
        view_bar.setContentsMargins(0, 0, 0, 0)
        view_bar.setSpacing(8)
        self.btnTtGrid = TogglePushButton("周课表", page)
        self.btnTtGrid.setChecked(True)
        self.btnTtGrid.clicked.connect(lambda *_: self._set_tt_view_mode("grid"))
        self.btnTtSelected = TogglePushButton("已选课程 (0)", page)
        self.btnTtSelected.clicked.connect(lambda *_: self._set_tt_view_mode("selected"))
        _ensure_btn_min_width(self.btnTtGrid)
        _ensure_btn_min_width(self.btnTtSelected)
        view_bar.addWidget(self.btnTtGrid)
        view_bar.addWidget(self.btnTtSelected)
        view_bar.addStretch(1)
        self.lblTtViewHint = CaptionLabel("考核优先级：成绩记录 > 执行计划 > 课程信息库 · 双击已选课程可查看详情与大纲", page)
        self._sub_labels.append(self.lblTtViewHint)
        view_bar.addWidget(self.lblTtViewHint)
        lay.addLayout(view_bar)

        self.ttViewStack = QStackedWidget(page)
        self.ttViewStack.setStyleSheet("background: transparent;")

        # 7×13 小节周课表滚动区
        self._tt_scroll = QScrollArea(self.ttViewStack)
        self._tt_scroll.setWidgetResizable(True)
        self._tt_scroll.setFrameShape(QFrame.NoFrame)
        self._tt_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._tt_scroll.viewport().setStyleSheet("background: transparent;")

        self._tt_grid_host = QWidget(self._tt_scroll)
        self._tt_grid_host.setStyleSheet("background: transparent;")
        self._tt_grid = QGridLayout(self._tt_grid_host)
        self._tt_grid.setContentsMargins(0, 0, 4, 0)
        self._tt_grid.setSpacing(4)
        self._tt_scroll.setWidget(self._tt_grid_host)
        self.ttViewStack.addWidget(self._tt_scroll)

        # 本学期已选课程视图
        selected_view = QWidget(self.ttViewStack)
        selected_view.setStyleSheet("background: transparent;")
        svl = QVBoxLayout(selected_view)
        svl.setContentsMargins(0, 0, 0, 0)
        svl.setSpacing(6)

        sel_bar = QHBoxLayout()
        sel_bar.setSpacing(8)
        self.cmbSelectedAssess = ComboBox(selected_view)
        self.cmbSelectedAssess.setMinimumWidth(120)
        for key, label in _ASSESS_FILTER_OPTIONS:
            self.cmbSelectedAssess.addItem(label, userData=key)
        self.cmbSelectedAssess.currentIndexChanged.connect(lambda *_: self._render_selected_courses_table())
        sel_bar.addWidget(self.cmbSelectedAssess)

        self.editSelectedKw = LineEdit(selected_view)
        self.editSelectedKw.setPlaceholderText("搜索已选课程 / 编号 / 教师 / 类别…")
        self.editSelectedKw.setClearButtonEnabled(True)
        self.editSelectedKw.setFixedWidth(260)
        self.editSelectedKw.textChanged.connect(lambda *_: self._render_selected_courses_table())
        sel_bar.addWidget(self.editSelectedKw)

        sel_bar.addStretch(1)
        self.lblSelectedMeta = CaptionLabel("", selected_view)
        self._sub_labels.append(self.lblSelectedMeta)
        sel_bar.addWidget(self.lblSelectedMeta)
        svl.addLayout(sel_bar)

        self.tableSelected = TableWidget(selected_view)
        self.tableSelected.setColumnCount(10)
        self.tableSelected.setHorizontalHeaderLabels(
            ["课程编号", "课程名称", "教师", "学分", "总学时", "考核方式", "课程类别", "网络课", "开课单位", "性质/属性"]
        )
        self.tableSelected.verticalHeader().hide()
        self.tableSelected.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableSelected.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(
            self.tableSelected, 1, {0: 84, 2: 88, 3: 46, 4: 52, 5: 68, 6: 116, 7: 54, 8: 124, 9: 112}
        )
        self.tableSelected.cellDoubleClicked.connect(self._on_selected_course_double_clicked)
        install_row_hover(self.tableSelected)
        svl.addWidget(self.tableSelected, 1)

        self.ttViewStack.addWidget(selected_view)
        lay.addWidget(self.ttViewStack, 1)

        # 底部可折叠附加区（备注 / 无课表课程 / 调停课变动）
        self.btnTtExtras = PushButton(FIF.DOCUMENT, "备注 / 无课表 / 调停课 (0)", page)
        self.btnTtExtras.setCheckable(True)
        self.btnTtExtras.setChecked(False)
        self.btnTtExtras.clicked.connect(self._toggle_tt_extras)
        lay.addWidget(self.btnTtExtras)

        self.ttExtrasBox = CardWidget(page)
        self.ttExtrasBox.setVisible(False)
        self.ttExtrasBox.setMaximumHeight(200)
        el = QVBoxLayout(self.ttExtrasBox)
        el.setContentsMargins(12, 8, 12, 8)
        el.setSpacing(6)

        self.lblTtRemarks = CaptionLabel("", self.ttExtrasBox)
        self.lblTtRemarks.setWordWrap(True)
        self._sub_labels.append(self.lblTtRemarks)
        el.addWidget(self.lblTtRemarks)

        tables_row = QHBoxLayout()
        tables_row.setSpacing(10)

        self.tableNoSched = TableWidget(self.ttExtrasBox)
        self.tableNoSched.setColumnCount(4)
        self.tableNoSched.setHorizontalHeaderLabels(["无课表课程", "教师", "性质", "班级"])
        self.tableNoSched.verticalHeader().hide()
        self.tableNoSched.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableNoSched.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(self.tableNoSched, 0, {1: 88, 2: 96, 3: 96}, primary_min_width=140)
        install_row_hover(self.tableNoSched)
        tables_row.addWidget(self.tableNoSched, 1)

        self.tableChanges = TableWidget(self.ttExtrasBox)
        self.tableChanges.setColumnCount(5)
        self.tableChanges.setHorizontalHeaderLabels(["调停课课程", "类型", "调前时间/地点", "调后时间/地点", "状态"])
        self.tableChanges.verticalHeader().hide()
        self.tableChanges.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableChanges.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(self.tableChanges, 0, {1: 72, 2: 120, 3: 120, 4: 68}, primary_min_width=140)
        install_row_hover(self.tableChanges)
        tables_row.addWidget(self.tableChanges, 1)

        el.addLayout(tables_row, 1)
        lay.addWidget(self.ttExtrasBox)
        return page

    def _toggle_tt_extras(self):
        self.ttExtrasBox.setVisible(self.btnTtExtras.isChecked())

    def _on_tt_term_changed(self):
        term = str(self.cmbTtTerm.currentData() or "")
        if not term or self._tt_data is None:
            return
        if term == str(self._tt_data.get("term") or ""):
            return
        self._load_timetable(term=term, force=False)

    def _jump_to_current_week(self):
        cw = self._resolve_active_current_week()
        if cw <= 0:
            cw = 1
        self._select_combo_data(self.cmbTtWeek, cw)
        self._render_timetable_grid()

    def _resolve_active_current_week(self) -> int:
        if not isinstance(self._tt_data, dict):
            return 0
        today_iso = datetime.now().strftime("%Y-%m-%d")
        cal = self._tt_data.get("calendar") or {}
        hit = (cal.get("date_to_week") or {}).get(today_iso)
        if isinstance(hit, dict) and hit.get("week"):
            return int(hit["week"])
        return int(self._tt_data.get("current_week") or 0)

    def _load_timetable(self, *, term: str = "", force: bool = False):
        user, pwd = self._current_creds()
        if not user:
            self.pillStatus.set_state("未配置账号", "warning")
            self.lblTtMeta.setText("请先配置主程序账号")
            return
        store = self._snapshot_store()
        cache_key = f"timetable_{term}" if term else "timetable_current"

        if not force and store is not None:
            cached = store.load(user, cache_key)
            if not _is_valid_timetable_data(cached) and term:
                cur_snap = store.load(user, "timetable_current")
                if _is_valid_timetable_data(cur_snap) and str(cur_snap.get("term") or "") == term:
                    cached = cur_snap
            if _is_valid_timetable_data(cached):
                cached_term = str(cached.get("term") or term or "")
                peer_key = (
                    f"timetable_{cached_term}"
                    if not term and cached_term
                    else ("timetable_current" if term else "")
                )
                if peer_key and peer_key != cache_key:
                    peer = store.load(user, peer_key)
                    if _is_valid_timetable_data(peer):
                        cached = merge_timetable_snapshot(peer, cached)
                if not term and cached.get("term"):
                    self._tt_default_term = str(cached["term"])
                self._tt_loaded = True
                self._apply_timetable_data(cached, from_cache=True)
                return

        if not pwd:
            self.pillStatus.set_state("未配置密码", "warning")
            return
        cli = self._jw_client()
        if cli is None:
            return
        load_key = ("timetable", term)
        if load_key in self._inflight_loads:
            return
        if force:
            reset_fn = getattr(cli, "reset_session", None)
            if callable(reset_fn):
                reset_fn()
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self._begin_busy("加载课表中…")

        def _job():
            return cli.fetch_timetable_bundle(user, pwd, term=term)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if (
                self._disposed
                or gen != self._account_gen
                or jw_client._norm_user(self._current_creds()[0]) != jw_client._norm_user(user)
            ):
                return
            try:
                self._end_busy()
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    self._toast("error", "课表查询失败", str(res))
                    return
                self._tt_loaded = True
                if store is not None and _is_valid_timetable_data(res):
                    res_term = str(res.get("term") or "")
                    if not term and res_term:
                        self._tt_default_term = res_term
                    if res_term:
                        res = merge_timetable_snapshot(store.load(user, f"timetable_{res_term}"), res)
                    res = merge_timetable_snapshot(store.load(user, "timetable_current"), res)
                    if self._should_update_current_snapshot(
                        store, user, "timetable_current", term, res_term, self._tt_default_term
                    ):
                        store.save(user, "timetable_current", res, async_write=True)
                    if res_term:
                        store.save(user, f"timetable_{res_term}", res, async_write=True)
                self._apply_timetable_data(res, from_cache=False)
                self._sync_plugin_summary()
            except RuntimeError:
                pass

        run_bg(_job, "jw_timetable", _done)

    def _set_tt_view_mode(self, mode: str):
        self._tt_view_mode = "selected" if mode == "selected" else "grid"
        self.btnTtGrid.setChecked(self._tt_view_mode == "grid")
        self.btnTtSelected.setChecked(self._tt_view_mode == "selected")
        self.ttViewStack.setCurrentIndex(1 if self._tt_view_mode == "selected" else 0)
        self.cmbTtWeek.setEnabled(self._tt_view_mode == "grid")
        self.btnTtToday.setEnabled(self._tt_view_mode == "grid")
        if self._tt_view_mode == "selected":
            if self._tt_data is not None and self._selected_render_ver != self._course_data_ver:
                self._render_selected_courses_table()
            cur_term = str((self._tt_data or {}).get("term") or "")
            if self._selected_needs_backfill and cur_term and cur_term not in self._selected_backfill_terms:
                self._backfill_selected_courses()
        elif self._tt_data is not None and self._tt_grid_render_ver != self._course_data_ver:
            self._render_timetable_grid()

    def _hydrate_local_course_sources(self):
        store = self._snapshot_store()
        if store is None:
            self._passive_grades_rows = []
            self._passive_plan_rows = []
            self._rebuild_course_indices()
            return

        has_cat_fn = getattr(store, "has_cached_catalog", None)
        cat_size_fn = getattr(store, "catalog_file_size", None)
        is_cold_large = False
        try:
            if callable(has_cat_fn) and callable(cat_size_fn):
                is_cold_large = (not has_cat_fn()) and (cat_size_fn() >= 256 * 1024)
        except Exception:
            is_cold_large = False

        user, _pwd = self._current_creds()
        if is_cold_large:
            self._passive_grades_rows = []
            self._passive_plan_rows = []
            self._rebuild_course_indices()
            gen = self._account_gen

            def _job():
                cat = store.load_course_catalog()
                idx_fn = getattr(store, "get_catalog_indices", None)
                if callable(idx_fn):
                    idx_fn()
                g_rows: list[dict[str, Any]] = []
                p_rows: list[dict[str, Any]] = []
                if user:
                    try:
                        g_snap = store.load(user, "grades")
                        g_rows = list((g_snap or {}).get("grades") or [])
                    except Exception:
                        g_rows = []
                    try:
                        p_snap = store.load(user, "progress")
                        p_rows = list((p_snap or {}).get("plan") or [])
                    except Exception:
                        p_rows = []
                return (cat, g_rows, p_rows)

            def _done(res):
                if self._disposed or gen != self._account_gen or isinstance(res, Exception) or not isinstance(res, tuple):
                    return
                cat, g_rows, p_rows = res
                if isinstance(cat, dict):
                    self._catalog_data = cat
                self._passive_grades_rows = g_rows
                self._passive_plan_rows = p_rows
                self._rebuild_course_indices()
                self._update_catalog_sync_button()
                self._refresh_all_course_views()

            run_bg(_job, "jw_hydrate_local_sources", _done, log_level=None)
            return

        try:
            self._catalog_data = store.load_course_catalog()
        except Exception:
            pass
        if user:
            try:
                g_snap = store.load(user, "grades")
                self._passive_grades_rows = list((g_snap or {}).get("grades") or [])
            except Exception:
                self._passive_grades_rows = []
            try:
                p_snap = store.load(user, "progress")
                self._passive_plan_rows = list((p_snap or {}).get("plan") or [])
            except Exception:
                self._passive_plan_rows = []
        else:
            self._passive_grades_rows = []
            self._passive_plan_rows = []
        self._rebuild_course_indices()

    def _invalidate_course_render_cache(self):
        self._course_data_ver += 1
        self._prog_cat_render_sig = None
        self._prog_gen_render_sig = None
        self._prog_plan_render_sig = None

    def _rebuild_course_indices(self):
        grades_rows = (
            list(self._grades_data.get("grades") or [])
            if isinstance(self._grades_data, dict)
            else self._passive_grades_rows
        )
        plan_rows = (
            list(self._progress_data.get("plan") or [])
            if isinstance(self._progress_data, dict)
            else self._passive_plan_rows
        )
        catalog_courses = (self._catalog_data or {}).get("courses") or {}
        prebuilt_cat = None
        store = self._snapshot_store()
        if (
            store is not None
            and callable(getattr(store, "has_cached_catalog", None))
            and store.has_cached_catalog()
            and callable(getattr(store, "get_catalog_indices", None))
        ):
            try:
                cached_view = store.load_course_catalog()
                if cached_view.get("courses") is catalog_courses:
                    prebuilt_cat = store.get_catalog_indices()
            except Exception:
                prebuilt_cat = None
        self._course_indices = build_course_lookup_indices(
            grades_rows=grades_rows,
            plan_rows=plan_rows,
            catalog_courses=None if prebuilt_cat is not None else catalog_courses,
            prebuilt_cat_indices=prebuilt_cat,
        )
        self._invalidate_course_render_cache()

    def _update_catalog_sync_button(self):
        courses = (self._catalog_data or {}).get("courses") or {}
        ss = (self._catalog_data or {}).get("sync_state") or {}
        cnt = len(courses)
        if self._catalog_syncing:
            self.btnCatalogSync.setText(f"同步中 ({cnt})")
            self.btnCatalogSync.setToolTip("正在串行同步全校课程库，点击可暂停/取消（进度自动保留断点）")
        else:
            self.btnCatalogSync.setText(f"课程库 ({cnt})")
            total_pages = int(ss.get("total_pages") or 0)
            next_page = int(ss.get("next_page") or 1)
            updated_at = str((self._catalog_data or {}).get("updated_at") or "")
            if ss.get("complete"):
                tip = f"已缓存 {cnt} 门课程（全校已同步完成）"
                if updated_at:
                    tip += f"\n上次更新：{updated_at}"
                tip += "\n点击可重新全量刷新全校课程库（约 2 分钟）"
            elif total_pages > 0 and next_page > 1:
                tip = f"已缓存 {cnt} 门课程（断点：第 {next_page}/{total_pages} 页）\n点击继续同步全校课程库"
            else:
                tip = f"已缓存 {cnt} 门课程（跨账号共享）\n点击同步全校课程信息库（约 2 分钟，可随时暂停/续传）"
            self.btnCatalogSync.setToolTip(tip)
        _ensure_btn_min_width(self.btnCatalogSync)

    def _toggle_catalog_sync(self):
        if self._catalog_syncing:
            self._cancel_catalog_sync()
        else:
            self._start_full_catalog_sync()

    def _cancel_catalog_sync(self):
        ev = self._catalog_sync_cancel
        if ev is not None:
            ev.set()
            self.lblCatalogSync.setText("正在停止全校课程库同步并保存断点…")

    def _start_full_catalog_sync(self):
        if self._catalog_syncing:
            return
        user, pwd = self._current_creds()
        cli = self._jw_client()
        store = self._snapshot_store()
        if not user or not pwd or cli is None:
            self._toast("warning", "无法同步课程库", "请先配置主程序账号与密码")
            return

        if store is not None:
            self._catalog_data = store.load_course_catalog()
        courses_snapshot = (self._catalog_data or {}).get("courses") or {}
        known_codes: set[str] = {
            str(k or "").strip().upper()
            for k in courses_snapshot.keys()
            if str(k or "").strip()
        }
        ss = (self._catalog_data or {}).get("sync_state") or {}
        prev_total_pages = int(ss.get("total_pages") or 0)
        prev_total_count = int(ss.get("total_count") or 0)
        if not ss.get("complete") and int(ss.get("next_page") or 1) > 1:
            start_page = int(ss["next_page"])
        else:
            start_page = 1

        is_refresh = bool(known_codes) and (
            bool(ss.get("complete"))
            or (prev_total_count > 0 and len(known_codes) >= prev_total_count)
        )
        init_pct = (
            int(min(100, round((start_page - 1) / prev_total_pages * 100)))
            if (start_page > 1 and prev_total_pages > 0)
            else 0
        )

        cancel_ev = threading.Event()
        with self._catalog_checkpoint_lock:
            self._catalog_checkpoint_snapshot = None
        self._catalog_sync_cancel = cancel_ev
        self._catalog_syncing = True
        self._catalog_sync_is_refresh = is_refresh
        self.catalogSyncBar.setVisible(True)
        self.progCatalogSync.setValue(init_pct)
        action_verb = "刷新" if is_refresh else "同步"
        prep_verb = "继续" if start_page > 1 else "开始"
        self.lblCatalogSync.setText(f"正在{action_verb}全校课程库：准备从第 {start_page} 页{prep_verb}…")
        self._update_catalog_sync_button()

        gen = self._account_gen
        pending_items: list[dict[str, Any]] = []
        fetched_in_run = 0
        inferred_page_size = 0

        def _on_page(page_no: int, total_pages: int, total_count: int, items: list[dict[str, Any]]):
            nonlocal fetched_in_run, inferred_page_size
            pending_items.extend(items)
            fetched_in_run += len(items)
            if items and (total_pages <= 0 or page_no < total_pages):
                inferred_page_size = len(items)
            for it in items:
                if isinstance(it, dict):
                    ck = str(it.get("code") or "").strip().upper()
                    if ck:
                        known_codes.add(ck)
            if store is not None and (page_no % 10 == 0 or (total_pages > 0 and page_no >= total_pages)):
                next_pg = 1 if (total_pages > 0 and page_no >= total_pages) else page_no + 1
                is_done = total_pages > 0 and page_no >= total_pages
                merged_cat = store.merge_course_catalog_items(
                    pending_items,
                    sync_state={
                        "next_page": next_pg,
                        "total_pages": total_pages,
                        "total_count": total_count,
                        "complete": is_done,
                    },
                )
                pending_items.clear()
                merged_courses = (merged_cat or {}).get("courses") or {}
                known_codes.update(merged_courses.keys())
                cached_cnt = len(merged_courses)
                with self._catalog_checkpoint_lock:
                    self._catalog_checkpoint_snapshot = merged_cat
            else:
                cached_cnt = len(known_codes)
            if start_page == 1:
                synced_cnt = fetched_in_run
                if total_count > 0:
                    synced_cnt = min(synced_cnt, total_count)
            elif total_pages > 0 and page_no >= total_pages and total_count > 0:
                synced_cnt = total_count
            else:
                ps = inferred_page_size
                if ps <= 0 and total_pages > 0 and total_count > 0:
                    ps = (total_count + total_pages - 1) // total_pages
                synced_cnt = ((page_no - 1) * ps + len(items)) if ps > 0 else fetched_in_run
                if total_count > 0:
                    synced_cnt = min(synced_cnt, total_count)
            if not self._disposed:
                self._catalog_sync_progress.emit(page_no, total_pages, total_count, synced_cnt, cached_cnt)

        def _job():
            try:
                summary = dict(
                    cli.sync_course_catalog_pages(
                        user,
                        pwd,
                        start_page=start_page,
                        on_page=_on_page,
                        cancel_event=cancel_ev,
                    )
                    or {}
                )
            except Exception:
                if store is not None and pending_items:
                    merged_err = store.merge_course_catalog_items(pending_items)
                    pending_items.clear()
                    with self._catalog_checkpoint_lock:
                        self._catalog_checkpoint_snapshot = merged_err
                raise
            final_catalog = None
            if store is not None:
                pages_done = int(summary.get("pages_done") or 0)
                is_complete = bool(summary.get("complete"))
                if pages_done > 0 or is_complete:
                    final_catalog = store.merge_course_catalog_items(
                        pending_items,
                        sync_state={
                            "next_page": int(summary.get("next_page") or 1),
                            "total_pages": int(summary.get("total_pages") or prev_total_pages),
                            "total_count": int(summary.get("total_count") or prev_total_count),
                            "complete": is_complete,
                        },
                    )
                    pending_items.clear()
                elif pending_items:
                    final_catalog = store.merge_course_catalog_items(pending_items)
                    pending_items.clear()
                else:
                    final_catalog = store.load_course_catalog()
            return {"_jw_sync_result": True, "summary": summary, "catalog": final_catalog}

        def _done(res):
            self._catalog_syncing = False
            self._catalog_sync_is_refresh = False
            self._catalog_sync_cancel = None
            with self._catalog_checkpoint_lock:
                snap = self._catalog_checkpoint_snapshot
                self._catalog_checkpoint_snapshot = None
            if self._disposed:
                return
            try:
                if isinstance(res, Exception):
                    if snap is not None:
                        self._catalog_data = snap
                    elif store is not None and pending_items:
                        self._catalog_data = store.merge_course_catalog_items(pending_items)
                        pending_items.clear()
                    self.catalogSyncBar.setVisible(False)
                    self._update_catalog_sync_button()
                    self._toast("error", "课程库同步失败", str(res))
                    return
                if isinstance(res, dict) and res.get("_jw_sync_result"):
                    summary = dict(res.get("summary") or {})
                    if isinstance(res.get("catalog"), dict):
                        self._catalog_data = res["catalog"]
                else:
                    summary = dict(res or {})
                    if store is not None:
                        pages_done_fb = int(summary.get("pages_done") or 0)
                        is_complete_fb = bool(summary.get("complete"))
                        if pages_done_fb > 0 or is_complete_fb:
                            self._catalog_data = store.merge_course_catalog_items(
                                pending_items,
                                sync_state={
                                    "next_page": int(summary.get("next_page") or 1),
                                    "total_pages": int(summary.get("total_pages") or prev_total_pages),
                                    "total_count": int(summary.get("total_count") or prev_total_count),
                                    "complete": is_complete_fb,
                                },
                            )
                        elif pending_items:
                            self._catalog_data = store.merge_course_catalog_items(pending_items)
                        else:
                            self._catalog_data = store.load_course_catalog()
                        pending_items.clear()
                pages_done = int(summary.get("pages_done") or 0)
                is_complete = bool(summary.get("complete"))
                is_cancelled = bool(summary.get("cancelled"))
                self._rebuild_course_indices()
                self._refresh_all_course_views()
                self.catalogSyncBar.setVisible(False)
                self._update_catalog_sync_button()
                if gen == self._account_gen:
                    total_cached = len((self._catalog_data or {}).get("courses") or {})
                    if is_cancelled and pages_done == 0:
                        self._toast("info", "已取消同步", f"同步尚未开始即已取消，当前共缓存 {total_cached} 门课程")
                    elif is_cancelled:
                        self._toast("info", "已暂停同步", f"已保存断点（第 {summary.get('next_page', 1)} 页），当前共缓存 {total_cached} 门课程")
                    elif not is_complete and pages_done == 0:
                        self._toast("warning", "同步未获取到数据", f"教务系统未返回有效课程页，当前共缓存 {total_cached} 门课程")
                    else:
                        self._toast("success", "同步完成", f"全校课程库同步完成，当前共缓存 {total_cached} 门课程")
            except RuntimeError:
                pass

        run_bg(_job, "jw_catalog_sync", _done)

    def _on_catalog_sync_progress(self, page_no: int, total_pages: int, total_count: int, synced_cnt: int, cached_cnt: int):
        if self._disposed:
            return
        is_checkpoint = (page_no % 10 == 0) or (total_pages > 0 and page_no >= total_pages)
        if is_checkpoint and self._catalog_syncing:
            with self._catalog_checkpoint_lock:
                snap = self._catalog_checkpoint_snapshot
                self._catalog_checkpoint_snapshot = None
            if snap is None:
                store = self._snapshot_store()
                if store is not None:
                    snap = store.load_course_catalog()
            if snap is not None:
                self._catalog_data = snap
                self._rebuild_course_indices()
                self._refresh_all_course_views()
                self._update_catalog_sync_button()
        if not self._catalog_syncing or (self._catalog_sync_cancel is not None and self._catalog_sync_cancel.is_set()):
            return
        pct = int(min(100, round(page_no / total_pages * 100))) if total_pages > 0 else 0
        self.progCatalogSync.setValue(pct)
        action_verb = "刷新" if self._catalog_sync_is_refresh else "同步"
        show_cached_suffix = self._catalog_sync_is_refresh or (cached_cnt > synced_cnt)
        if total_pages > 0:
            if show_cached_suffix:
                self.lblCatalogSync.setText(
                    f"正在{action_verb}全校课程库：第 {page_no} / {total_pages} 页（约 {synced_cnt} / {total_count or '?'} 门，已缓存 {cached_cnt} 门）"
                )
            else:
                self.lblCatalogSync.setText(
                    f"正在{action_verb}全校课程库：第 {page_no} / {total_pages} 页（约 {synced_cnt} / {total_count or '?'} 门）"
                )
        else:
            if show_cached_suffix:
                self.lblCatalogSync.setText(
                    f"正在{action_verb}全校课程库：第 {page_no} 页（约 {synced_cnt} 门，已缓存 {cached_cnt} 门）"
                )
            else:
                self.lblCatalogSync.setText(
                    f"正在{action_verb}全校课程库：第 {page_no} 页（约 {synced_cnt} 门）"
                )

    def _on_catalog_enrich_tick(self):
        if self._disposed:
            return
        if not self._enrich_refresh_timer.isActive():
            self._enrich_refresh_timer.start()

    def _flush_catalog_enrich_ui(self):
        if self._disposed:
            return
        store = self._snapshot_store()
        if store is not None:
            self._catalog_data = store.load_course_catalog()
            self._rebuild_course_indices()
            self._refresh_all_course_views()
            self._update_catalog_sync_button()

    def _refresh_all_course_views(self):
        if self._current_sub == "timetable" and self._tt_data is not None:
            if self._tt_view_mode == "selected":
                self._render_selected_courses_table()
            else:
                self._render_timetable_grid()
        elif self._current_sub == "progress" and self._progress_data is not None:
            self._on_progress_filter_changed()

    def _backfill_selected_courses(self):
        if not isinstance(self._tt_data, dict):
            return
        user, pwd = self._current_creds()
        cli = self._jw_client()
        store = self._snapshot_store()
        term = str(self._tt_data.get("term") or "")
        if not user or not term or term in self._selected_backfill_terms:
            return

        if store is not None:
            merged = dict(self._tt_data)
            merged = merge_timetable_snapshot(store.load(user, f"timetable_{term}"), merged)
            merged = merge_timetable_snapshot(store.load(user, "timetable_current"), merged)
            if not timetable_needs_selected_backfill(merged):
                self._tt_data = merged
                self._selected_needs_backfill = False
                sel_list = list(merged.get("selected_courses") or [])
                self.btnTtSelected.setText(f"已选课程 ({len(sel_list)})")
                _ensure_btn_min_width(self.btnTtSelected)
                self._render_timetable_grid()
                self._render_selected_courses_table()
                self._sync_plugin_summary()
                if sel_list:
                    self._start_selected_catalog_enrichment(sel_list)
                return

        if not pwd or cli is None:
            return
        self._selected_backfill_terms.add(term)
        self.btnTtSelected.setText("已选课程 (加载中…)")
        _ensure_btn_min_width(self.btnTtSelected)
        self.lblSelectedMeta.setText("正在补充拉取本学期已选课程…")
        gen = self._account_gen

        def _job():
            return cli.fetch_selected_courses(user, pwd, term)

        def _done(res):
            self._selected_backfill_terms.discard(term)
            if (
                self._disposed
                or gen != self._account_gen
                or jw_client._norm_user(self._current_creds()[0]) != jw_client._norm_user(user)
            ):
                return
            try:
                cur_term = str((self._tt_data or {}).get("term") or "") if isinstance(self._tt_data, dict) else ""
                if isinstance(res, Exception):
                    if cur_term == term:
                        self.btnTtSelected.setText("已选课程")
                        _ensure_btn_min_width(self.btnTtSelected)
                        self.lblSelectedMeta.setText("补充拉取已选课程失败，可点击右上角刷新")
                    return
                sel_list = list(res or [])
                if cur_term == term and isinstance(self._tt_data, dict):
                    if not self._selected_needs_backfill:
                        return
                    self._selected_needs_backfill = False
                    self._tt_data["selected_courses"] = sel_list
                    self._tt_data["selected_courses_loaded"] = True
                    if store is not None:
                        if self._should_update_current_snapshot(
                            store, user, "timetable_current", term, term, self._tt_default_term
                        ):
                            store.save(user, "timetable_current", self._tt_data, async_write=True)
                        store.save(user, f"timetable_{term}", self._tt_data, async_write=True)
                    self.btnTtSelected.setText(f"已选课程 ({len(sel_list)})")
                    _ensure_btn_min_width(self.btnTtSelected)
                    self._render_timetable_grid()
                    self._render_selected_courses_table()
                    self._sync_plugin_summary()
                    self._start_selected_catalog_enrichment(sel_list)
                elif store is not None:
                    term_snap = store.load(user, f"timetable_{term}")
                    if isinstance(term_snap, dict) and timetable_needs_selected_backfill(term_snap):
                        updated_term = dict(term_snap)
                        updated_term["selected_courses"] = sel_list
                        updated_term["selected_courses_loaded"] = True
                        store.save(user, f"timetable_{term}", updated_term, async_write=True)
                    cur_snap = store.load(user, "timetable_current")
                    if (
                        isinstance(cur_snap, dict)
                        and str(cur_snap.get("term") or "") == term
                        and timetable_needs_selected_backfill(cur_snap)
                    ):
                        updated_cur = dict(cur_snap)
                        updated_cur["selected_courses"] = sel_list
                        updated_cur["selected_courses_loaded"] = True
                        store.save(user, "timetable_current", updated_cur, async_write=True)
            except RuntimeError:
                pass

        run_bg(_job, "jw_selected_backfill", _done)

    def _start_selected_catalog_enrichment(self, selected_courses: list[dict[str, Any]]):
        if not selected_courses or self._catalog_enriching or self._catalog_syncing:
            return
        user, pwd = self._current_creds()
        cli = self._jw_client()
        store = self._snapshot_store()
        if not user or not pwd or cli is None or store is None:
            return
        cat_courses = (self._catalog_data or {}).get("courses") or {}
        missing_codes: list[str] = []
        seen: set[str] = set()
        for sc in selected_courses:
            ck = str(sc.get("course_code") or "").strip().upper()
            if ck and ck not in seen and ck not in cat_courses and ck not in self._catalog_enrich_attempted:
                seen.add(ck)
                missing_codes.append(ck)
        if not missing_codes:
            return

        self._catalog_enrich_attempted.update(missing_codes)
        cancel_ev = threading.Event()
        self._catalog_enrich_cancel = cancel_ev
        self._catalog_enriching = True
        gen = self._account_gen
        self._render_selected_courses_table()

        def _on_item(_code: str, _matched, page_items: list[dict[str, Any]]):
            if page_items:
                store.merge_course_catalog_items(page_items, async_write=True)
            if not self._disposed:
                self._catalog_enrich_tick.emit()

        def _job():
            return cli.fetch_course_catalog_for_codes(
                user,
                pwd,
                missing_codes,
                on_item=_on_item,
                cancel_event=cancel_ev,
            )

        def _done(_res):
            self._catalog_enriching = False
            self._catalog_enrich_cancel = None
            if self._enrich_refresh_timer.isActive():
                self._enrich_refresh_timer.stop()
            if self._disposed or gen != self._account_gen:
                return
            try:
                self._flush_catalog_enrich_ui()
            except RuntimeError:
                pass

        run_bg(_job, "jw_catalog_enrich", _done, log_level=None)

    def _on_catalog_updated_from_dialog(self, code: str, name: str, updated_catalog: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if isinstance(updated_catalog, dict):
            self._catalog_data = updated_catalog
        else:
            store = self._snapshot_store()
            if store is not None:
                self._catalog_data = store.load_course_catalog()
        self._rebuild_course_indices()
        self._refresh_all_course_views()
        self._update_catalog_sync_button()
        return resolve_course_info(code, name, indices=self._course_indices)

    def _open_catalog_detail(self, seed: dict[str, Any], info: Optional[dict[str, Any]] = None):
        code = str((info or {}).get("code") or seed.get("course_code") or seed.get("code") or "")
        name = str((info or {}).get("name") or seed.get("course_name") or seed.get("name") or "")
        resolved = info if isinstance(info, dict) and info else resolve_course_info(code, name, indices=self._course_indices)
        dlg = CourseCatalogDetailDialog(
            self.plugin,
            seed,
            resolved,
            on_catalog_updated=self._on_catalog_updated_from_dialog,
            parent=self.window(),
        )
        self._detail_dlgs.append(dlg)

        def _cleanup(*_a, d=dlg):
            if d in self._detail_dlgs:
                self._detail_dlgs.remove(d)

        dlg.finished.connect(_cleanup)
        dlg.destroyed.connect(_cleanup)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_selected_course_double_clicked(self, row: int, _col: int):
        if 0 <= row < len(self._selected_displayed):
            seed, info = self._selected_displayed[row]
            self._open_catalog_detail(seed, info)

    def _render_selected_courses_table(self):
        data = self._tt_data or {}
        selected = list(data.get("selected_courses") or [])
        assess_f = str(self.cmbSelectedAssess.currentData() or "all")
        kw = (self.editSelectedKw.text() or "").strip().lower()

        p = theme_palette()
        displayed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        exam_cnt = 0
        non_exam_cnt = 0
        unknown_cnt = 0
        for sc in selected:
            code = str(sc.get("course_code") or "").strip().upper()
            cname = str(sc.get("course_name") or "").strip()
            info = resolve_course_info(code, cname, indices=self._course_indices)
            assess_val = str(info.get("assess") or "").strip()
            if assess_val == "考试":
                exam_cnt += 1
            elif assess_val:
                non_exam_cnt += 1
            else:
                unknown_cnt += 1
            if not matches_assess_filter(assess_val, assess_f):
                continue
            if kw:
                hay = " ".join(str(x or "") for x in (
                    code, cname, sc.get("teacher"), info.get("category"),
                    info.get("dept"), assess_val, "网络课" if info.get("is_online") == "是" else "",
                )).lower()
                if kw not in hay:
                    continue
            displayed.append((sc, info))

        self._selected_displayed = displayed
        self._selected_render_ver = self._course_data_ver
        cur_term = str(data.get("term") or "")
        is_backfilling = bool(cur_term and cur_term in self._selected_backfill_terms)
        if self._selected_needs_backfill and not selected:
            self.btnTtSelected.setText("已选课程 (加载中…)" if is_backfilling else "已选课程")
        else:
            self.btnTtSelected.setText(f"已选课程 ({len(selected)})")
        _ensure_btn_min_width(self.btnTtSelected)

        self.tableSelected.setUpdatesEnabled(False)
        try:
            self.tableSelected.setRowCount(len(displayed))
            for r, (sc, info) in enumerate(displayed):
                assess_val = str(info.get("assess") or "").strip()
                assess_disp = assess_val or "—"
                cat_disp = str(info.get("category") or "").strip() or "—"
                online_disp = _online_badge_text(str(info.get("is_online") or ""))
                dept_disp = str(info.get("dept") or "").strip() or "—"
                nature = str(sc.get("course_nature") or info.get("nature") or "").strip()
                attr = str(sc.get("course_attr") or info.get("attr") or "").strip()
                na_disp = " / ".join(x for x in (nature, attr) if x) or "—"
                credit_disp = _fmt_credit(sc.get("credit") or info.get("credit") or "") if (sc.get("credit") or info.get("credit")) else "—"
                hours_disp = str(sc.get("hours") or info.get("total_hours") or "").strip() or "—"
                vals = [
                    str(sc.get("course_code") or info.get("code") or ""),
                    str(sc.get("course_name") or info.get("name") or ""),
                    str(sc.get("teacher") or ""),
                    credit_disp,
                    hours_disp,
                    assess_disp,
                    cat_disp,
                    online_disp,
                    dept_disp,
                    na_disp,
                ]
                a_brush = _assess_foreground_brush(assess_val, p)
                a_tip = _assess_tooltip(info)
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(txt)
                    if c in (0, 3, 4, 5, 7):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 5:
                        if a_brush is not None:
                            item.setForeground(a_brush)
                        item.setToolTip(a_tip)
                    elif c in (1, 6, 8) and not info.get("catalog_hit"):
                        item.setToolTip("双击可从课程信息库补齐完整信息与教学大纲")
                    self.tableSelected.setItem(r, c, item)
        finally:
            self.tableSelected.setUpdatesEnabled(True)

        meta_parts = [f"共 {len(selected)} 门"]
        if len(displayed) != len(selected):
            meta_parts.append(f"筛选显示 {len(displayed)} 门")
        meta_parts.append(f"考试 {exam_cnt}")
        meta_parts.append(f"考查/其他 {non_exam_cnt}")
        if unknown_cnt > 0:
            meta_parts.append(f"未知 {unknown_cnt}")
        if self._catalog_enriching:
            meta_parts.append("正在后台补齐课程信息…")
        elif is_backfilling and not selected:
            meta_parts.append("正在补充拉取本学期已选课程…")
        elif self._selected_needs_backfill and not selected:
            meta_parts.append("缓存未含选课列表，切换后自动补拉")
        self.lblSelectedMeta.setText(" · ".join(meta_parts))

    def _apply_timetable_data(self, data: dict[str, Any], *, from_cache: bool):
        self._tt_data = data
        self._set_cached_pill(str(data.get("cached_at") or ""), from_cache=from_cache)

        self._selected_needs_backfill = timetable_needs_selected_backfill(data)

        # 填充学期下拉
        terms = list(data.get("terms") or [])
        active_term = str(data.get("term") or "")
        self.cmbTtTerm.blockSignals(True)
        try:
            self.cmbTtTerm.clear()
            for val, txt in terms:
                if val:
                    self.cmbTtTerm.addItem(txt or val, userData=val)
            if self.cmbTtTerm.count() == 0 and active_term:
                self.cmbTtTerm.addItem(active_term, userData=active_term)
            self._select_combo_data(self.cmbTtTerm, active_term)
        finally:
            self.cmbTtTerm.blockSignals(False)

        # 填充周次下拉（第 1..N 周 + 全部周次）
        cal_weeks = (data.get("calendar") or {}).get("weeks") or []
        max_w = max([int(w.get("week") or 0) for w in cal_weeks] + [20])
        cw = self._resolve_active_current_week()
        self.cmbTtWeek.blockSignals(True)
        try:
            self.cmbTtWeek.clear()
            self.cmbTtWeek.addItem("全部周次", userData=0)
            for w in range(1, max_w + 1):
                tag = f"第{w}周（本周）" if w == cw else f"第{w}周"
                self.cmbTtWeek.addItem(tag, userData=w)
            target_w = cw if (1 <= cw <= max_w) else 0
            self._select_combo_data(self.cmbTtWeek, target_w)
        finally:
            self.cmbTtWeek.blockSignals(False)

        # 附加区：备注 / 无课表 / 调停课
        remarks = list(data.get("remarks") or [])
        no_sched = list(data.get("no_schedule_courses") or [])
        changes = list(data.get("changes") or [])
        extra_cnt = len(remarks) + len(no_sched) + len(changes)
        self.btnTtExtras.setText(f"备注 / 无课表 / 调停课 ({extra_cnt})")
        self.lblTtRemarks.setText("备注：" + "；".join(remarks) if remarks else "备注：无")

        self.tableNoSched.setRowCount(len(no_sched))
        for r, item in enumerate(no_sched):
            vals = [item.get("course_name", ""), item.get("teacher", ""), item.get("course_nature", ""), item.get("class_name", "")]
            for c, txt in enumerate(vals):
                self.tableNoSched.setItem(r, c, QTableWidgetItem(txt))

        self.tableChanges.setRowCount(len(changes))
        for r, item in enumerate(changes):
            vals = [
                item.get("course_name", ""),
                item.get("change_type", ""),
                f"{item.get('orig_time', '')} {item.get('orig_room', '')}".strip(),
                f"{item.get('new_time', '')} {item.get('new_room', '')}".strip(),
                item.get("status", ""),
            ]
            for c, txt in enumerate(vals):
                self.tableChanges.setItem(r, c, QTableWidgetItem(txt))

        selected = list(data.get("selected_courses") or [])
        self._render_timetable_grid()
        self._render_selected_courses_table()
        if selected:
            self._start_selected_catalog_enrichment(selected)
        elif self._selected_needs_backfill and from_cache:
            self._backfill_selected_courses()

    def _clear_timetable_grid(self):
        self._course_cards.clear()
        self._grid_headers.clear()
        self._grid_cells.clear()
        while self._tt_grid.count():
            item = self._tt_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _render_timetable_grid(self):
        if not isinstance(self._tt_data, dict):
            self._clear_timetable_grid()
            return
        self._tt_grid_host.setUpdatesEnabled(False)
        try:
            self._render_timetable_grid_inner()
        finally:
            self._tt_grid_host.setUpdatesEnabled(True)

    def _render_timetable_grid_inner(self):
        self._clear_timetable_grid()
        if not isinstance(self._tt_data, dict):
            return

        selected_week = int(self.cmbTtWeek.currentData() or 0)
        cal = self._tt_data.get("calendar") or {}
        week_dates: list[str] = []
        if selected_week > 0:
            for wk in cal.get("weeks") or []:
                if int(wk.get("week") or 0) == selected_week:
                    week_dates = list(wk.get("dates") or [])
                    break

        today_iso = datetime.now().strftime("%Y-%m-%d")
        p = theme_palette()
        hdr_bg = str(p["surface_alt"])
        cell_bg = str(p.get("card_bg") or p["surface_alt"])
        border = str(p["dialog_border"])
        accent = str(p["accent"])
        accent_bg = str(p["accent_bg"])
        text_c = str(p["text"])
        sec_c = str(p["subtext"])

        # 左上角（显示当前月份与周次）
        first_iso = next((d for d in week_dates if len(str(d or "")) == 10), "")
        if selected_week > 0 and first_iso:
            month_num = int(first_iso[5:7])
            corner_text = f"{month_num}月\n第{selected_week}周"
        elif selected_week > 0:
            corner_text = f"第{selected_week}周"
        else:
            corner_text = "全部周次"
        corner = QLabel(corner_text, self._tt_grid_host)
        corner.setAlignment(Qt.AlignCenter)
        corner.setFixedHeight(40)
        corner.setFixedWidth(68)
        corner.setStyleSheet(
            f"background: {hdr_bg}; color: {sec_c}; border: 1px solid {border}; border-radius: 6px; font-size: 11px; font-weight: 600;"
        )
        self._grid_headers.append(corner)
        self._tt_grid.addWidget(corner, 0, 0)

        today_col = -1
        for d_idx, wname in enumerate(WEEKDAY_NAMES):
            iso = week_dates[d_idx] if d_idx < len(week_dates) else ""
            is_today = bool(iso and iso == today_iso)
            if is_today:
                today_col = d_idx + 1
            sub_dt = f"\n{iso[5:]}" if len(iso) == 10 else ""
            lbl = QLabel(f"{wname}{sub_dt}", self._tt_grid_host)
            lbl.setAlignment(Qt.AlignCenter)
            lbl.setFixedHeight(40)
            if is_today:
                lbl.setStyleSheet(
                    f"background: {accent_bg}; color: {accent}; border: 1px solid {accent}; border-radius: 6px; font-size: 12px; font-weight: 700;"
                )
            else:
                lbl.setStyleSheet(
                    f"background: {hdr_bg}; color: {text_c}; border: 1px solid {border}; border-radius: 6px; font-size: 12px; font-weight: 600;"
                )
            self._grid_headers.append(lbl)
            self._tt_grid.addWidget(lbl, 0, d_idx + 1)

        # 按星期分组课程
        all_courses = list(self._tt_data.get("courses") or []) + list(self._tt_data.get("lab_courses") or [])
        shown_count = 0
        day_buckets: dict[int, list[dict[str, Any]]] = {}
        for c in all_courses:
            wks = list(c.get("weeks") or [])
            if selected_week > 0 and wks and selected_week not in wks:
                continue
            wd = int(c.get("weekday") or 0)
            if not (1 <= wd <= 7):
                continue
            day_buckets.setdefault(wd, []).append(c)
            shown_count += 1

        # 左侧 1–13 小节时间轴
        row_min_h = 54
        self._tt_grid.setSpacing(4)
        for sec in range(1, 14):
            start_t, end_t = STU_PERIOD_TIMES.get(sec, ("", ""))
            time_lbl = f"{sec}\n{start_t}\n{end_t}" if start_t and end_t else str(sec)
            row_lbl = QLabel(time_lbl, self._tt_grid_host)
            row_lbl.setAlignment(Qt.AlignCenter)
            row_lbl.setFixedWidth(68)
            row_lbl.setMinimumHeight(row_min_h)
            row_lbl.setStyleSheet(
                f"background: {hdr_bg}; color: {sec_c}; border: 1px solid {border}; border-radius: 6px; font-size: 10px;"
            )
            self._grid_headers.append(row_lbl)
            self._tt_grid.addWidget(row_lbl, sec, 0)
            self._tt_grid.setRowMinimumHeight(sec, row_min_h)

        # 7 列课程区域（按小节精准跨行）
        selected_courses = list(self._tt_data.get("selected_courses") or [])

        def _resolve_card_info(course_obj: dict[str, Any]) -> dict[str, Any]:
            m_code, _m_sel = match_timetable_course_code(
                course_obj, selected_courses, indices=self._course_indices
            )
            return resolve_course_info(
                m_code,
                str(course_obj.get("course_name") or ""),
                indices=self._course_indices,
            )

        for wd in range(1, 8):
            is_today_col = wd == today_col
            clusters = _group_day_section_clusters(day_buckets.get(wd, []))
            occupied: set[int] = set()
            for c_start, c_end, _items in clusters:
                occupied.update(range(c_start, c_end + 1))

            for sec in range(1, 14):
                if sec in occupied:
                    continue
                empty_cell = QFrame(self._tt_grid_host)
                empty_cell.setMinimumHeight(row_min_h)
                empty_cell.setStyleSheet(
                    f"background: {accent_bg if is_today_col else cell_bg}; "
                    f"border: 1px solid {accent if is_today_col else border}; border-radius: 6px;"
                )
                self._grid_cells.append(empty_cell)
                self._tt_grid.addWidget(empty_cell, sec, wd, 1, 1)

            for c_start, c_end, cluster_courses in clusters:
                span = max(1, c_end - c_start + 1)
                if len(cluster_courses) == 1:
                    card = _CourseCard(
                        cluster_courses[0],
                        self._tt_grid_host,
                        show_weeks=(selected_week == 0),
                        resolved_info=_resolve_card_info(cluster_courses[0]),
                    )
                    card.clicked.connect(self._open_course_detail)
                    self._course_cards.append(card)
                    self._tt_grid.addWidget(card, c_start, wd, span, 1)
                else:
                    box = QFrame(self._tt_grid_host)
                    box.setStyleSheet(
                        f"background: {accent_bg if is_today_col else cell_bg}; "
                        f"border: 1px solid {accent if is_today_col else border}; border-radius: 6px;"
                    )
                    bl = QVBoxLayout(box)
                    bl.setContentsMargins(2, 2, 2, 2)
                    bl.setSpacing(3)
                    for course in cluster_courses:
                        card = _CourseCard(
                            course,
                            box,
                            show_weeks=True,
                            resolved_info=_resolve_card_info(course),
                        )
                        card.clicked.connect(self._open_course_detail)
                        self._course_cards.append(card)
                        bl.addWidget(card)
                    self._grid_cells.append(box)
                    self._tt_grid.addWidget(box, c_start, wd, span, 1)

        for col in range(1, 8):
            self._tt_grid.setColumnStretch(col, 1)

        lab_cnt = len(self._tt_data.get("lab_courses") or [])
        week_desc = f"第 {selected_week} 周" if selected_week > 0 else "全部周次"
        self.lblTtMeta.setText(f"{week_desc} · 显示 {shown_count} 门次（实验课 {lab_cnt}）")
        self._tt_grid_render_ver = self._course_data_ver

    def _open_course_detail(self, course: dict[str, Any]):
        selected_courses = list((self._tt_data or {}).get("selected_courses") or [])
        m_code, _m_sel = match_timetable_course_code(
            course, selected_courses, indices=self._course_indices
        )
        info = resolve_course_info(
            m_code,
            str(course.get("course_name") or ""),
            indices=self._course_indices,
        )
        dlg = CourseDetailDialog(
            self.plugin,
            course,
            parent=self.window(),
            resolved_info=info,
            on_open_catalog_detail=self._open_catalog_detail,
        )
        self._detail_dlgs.append(dlg)

        def _cleanup(*_a, d=dlg):
            if d in self._detail_dlgs:
                self._detail_dlgs.remove(d)

        dlg.finished.connect(_cleanup)
        dlg.destroyed.connect(_cleanup)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _export_timetable_ics(self):
        if not isinstance(self._tt_data, dict):
            self._toast("warning", "暂无课表", "请先加载课表后再导出 .ics 日历")
            return
        term = str(self._tt_data.get("term") or "stu")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出课表日历 (.ics)", f"stu_timetable_{term}.ics", "iCalendar (*.ics)"
        )
        if not path:
            return
        try:
            content = export_timetable_ics(self._tt_data, self._tt_data.get("calendar") or {}, term_label=term)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            self._toast("success", "导出成功", f"课表已导出至 {path}")
        except Exception as e:
            self._toast("error", "导出失败", str(e))

    # =========================================================================
    # 子页 2：成绩与 GPA
    # =========================================================================

    def _build_grades_page(self) -> QWidget:
        page = QWidget(self._sub_hosts["grades"][0])
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        # 动态 GPA 指标卡
        m_row = QHBoxLayout()
        m_row.setSpacing(10)
        _, self.lblGpaVal, self.lblGpaSub = self._make_metric_card(page, "加权平均绩点 (GPA)")
        _, self.lblCreditsVal, self.lblCreditsSub = self._make_metric_card(page, "已获 / 筛选学分")
        _, self.lblAvgScoreVal, self.lblAvgScoreSub = self._make_metric_card(page, "加权平均分")
        for card_w in (self.lblGpaVal.parentWidget(), self.lblCreditsVal.parentWidget(), self.lblAvgScoreVal.parentWidget()):
            m_row.addWidget(card_w, 1)
        lay.addLayout(m_row)

        # 筛选栏 + 隐私开关
        f_bar = QHBoxLayout()
        f_bar.setSpacing(8)

        self.cmbGradeTerm = ComboBox(page)
        self.cmbGradeTerm.setMinimumWidth(135)
        self.cmbGradeTerm.addItem("全部学期", userData="")
        self.cmbGradeTerm.currentIndexChanged.connect(self._render_grades_view)
        f_bar.addWidget(self.cmbGradeTerm)

        self.cmbGradeAttr = ComboBox(page)
        self.cmbGradeAttr.setMinimumWidth(100)
        self.cmbGradeAttr.addItem("全部属性", userData="")
        self.cmbGradeAttr.currentIndexChanged.connect(self._render_grades_view)
        f_bar.addWidget(self.cmbGradeAttr)

        self.cmbGradeNature = ComboBox(page)
        self.cmbGradeNature.setMinimumWidth(115)
        self.cmbGradeNature.addItem("全部性质", userData="")
        self.cmbGradeNature.currentIndexChanged.connect(self._render_grades_view)
        f_bar.addWidget(self.cmbGradeNature)

        self.editGradeKw = LineEdit(page)
        self.editGradeKw.setPlaceholderText("搜索课程名称 / 编号…")
        self.editGradeKw.setClearButtonEnabled(True)
        self.editGradeKw.textChanged.connect(self._render_grades_view)
        f_bar.addWidget(self.editGradeKw, 1)

        self.btnPrivacy = TogglePushButton(
            FIF.VIEW if self._privacy_hidden else FIF.HIDE,
            "显示成绩" if self._privacy_hidden else "隐私隐藏",
            page,
        )
        self.btnPrivacy.setChecked(self._privacy_hidden)
        self.btnPrivacy.clicked.connect(self._toggle_privacy)
        _ensure_btn_min_width(self.btnPrivacy)
        f_bar.addWidget(self.btnPrivacy)
        lay.addLayout(f_bar)

        # 课程成绩 / 等级考试 切换
        sub_bar = QHBoxLayout()
        sub_bar.setSpacing(8)
        self.btnGradesCourses = TogglePushButton("课程成绩 (0)", page)
        self.btnGradesCourses.setChecked(True)
        self.btnGradesCourses.clicked.connect(lambda *_: self._set_grades_mode("courses"))
        self.btnGradesLevel = TogglePushButton("等级考试 (0)", page)
        self.btnGradesLevel.clicked.connect(lambda *_: self._set_grades_mode("level"))
        sub_bar.addWidget(self.btnGradesCourses)
        sub_bar.addWidget(self.btnGradesLevel)
        sub_bar.addStretch(1)
        self.lblGradesTip = CaptionLabel("注：GPA 与均分按当前筛选实时加权计算，自动跳过无绩点项", page)
        self._sub_labels.append(self.lblGradesTip)
        sub_bar.addWidget(self.lblGradesTip)
        lay.addLayout(sub_bar)

        self.gradesStack = QStackedWidget(page)
        self.tableGrades = TableWidget(self.gradesStack)
        self.tableGrades.setColumnCount(9)
        self.tableGrades.setHorizontalHeaderLabels(
            ["开课学期", "课程编号", "课程名称", "成绩", "学分", "绩点", "考试性质", "属性", "课程性质"]
        )
        self.tableGrades.verticalHeader().hide()
        self.tableGrades.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableGrades.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(
            self.tableGrades, 2, {0: 112, 1: 86, 3: 56, 4: 50, 5: 52, 6: 76, 7: 56, 8: 96}
        )
        install_row_hover(self.tableGrades)

        self.tableLevelExams = TableWidget(self.gradesStack)
        self.tableLevelExams.setColumnCount(6)
        self.tableLevelExams.setHorizontalHeaderLabels(["考级课程(等级)", "笔试", "机试", "总成绩", "等级总评", "考试时间"])
        self.tableLevelExams.verticalHeader().hide()
        self.tableLevelExams.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableLevelExams.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(self.tableLevelExams, 0, {1: 68, 2: 68, 3: 72, 4: 84, 5: 104})
        install_row_hover(self.tableLevelExams)

        self.gradesStack.addWidget(self.tableGrades)
        self.gradesStack.addWidget(self.tableLevelExams)
        lay.addWidget(self.gradesStack, 1)
        return page

    def _make_metric_card(self, parent: QWidget, title: str) -> tuple[CardWidget, SubtitleLabel, CaptionLabel]:
        card = CardWidget(parent)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(14, 10, 14, 10)
        cl.setSpacing(2)
        lt = CaptionLabel(title, card)
        lv = SubtitleLabel("—", card)
        ls = CaptionLabel("", card)
        ls.setWordWrap(True)
        self._sub_labels.extend([lt, ls])
        cl.addWidget(lt)
        cl.addWidget(lv)
        cl.addWidget(ls)
        return card, lv, ls

    def _toggle_privacy(self):
        self._privacy_hidden = bool(self.btnPrivacy.isChecked())
        _set_privacy_hidden(self._privacy_hidden)
        self.btnPrivacy.setText("显示成绩" if self._privacy_hidden else "隐私隐藏")
        self.btnPrivacy.setIcon((FIF.VIEW if self._privacy_hidden else FIF.HIDE).icon())
        _ensure_btn_min_width(self.btnPrivacy)
        self._render_grades_view()

    def _set_grades_mode(self, mode: str):
        self._grades_view_mode = mode
        self.btnGradesCourses.setChecked(mode == "courses")
        self.btnGradesLevel.setChecked(mode == "level")
        self.gradesStack.setCurrentWidget(self.tableGrades if mode == "courses" else self.tableLevelExams)

    def _load_grades(self, *, force: bool = False):
        self._ensure_sub_built("grades")
        user, pwd = self._current_creds()
        if not user:
            self.pillStatus.set_state("未配置账号", "warning")
            return
        store = self._snapshot_store()
        if not force and store is not None:
            cached = store.load(user, "grades")
            if _is_valid_grades_data(cached):
                self._grades_loaded = True
                self._apply_grades_data(cached, from_cache=True)
                return
        if not pwd:
            self.pillStatus.set_state("未配置密码", "warning")
            return
        cli = self._jw_client()
        if cli is None:
            return
        load_key = ("grades",)
        if load_key in self._inflight_loads:
            return
        if force:
            reset_fn = getattr(cli, "reset_session", None)
            if callable(reset_fn):
                reset_fn()
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self._begin_busy("加载成绩中…")

        def _job():
            return cli.fetch_grades_bundle(user, pwd)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if (
                self._disposed
                or gen != self._account_gen
                or jw_client._norm_user(self._current_creds()[0]) != jw_client._norm_user(user)
            ):
                return
            try:
                self._end_busy()
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    self._toast("error", "成绩查询失败", str(res))
                    return
                self._grades_loaded = True
                if store is not None and _is_valid_grades_data(res):
                    store.save(user, "grades", res, async_write=True)
                self._apply_grades_data(res, from_cache=False)
            except RuntimeError:
                pass

        run_bg(_job, "jw_grades", _done)

    def _apply_grades_data(self, data: dict[str, Any], *, from_cache: bool):
        self._ensure_sub_built("grades")
        self._grades_data = data
        self._set_cached_pill(str(data.get("cached_at") or ""), from_cache=from_cache)

        grades = list(data.get("grades") or [])
        self._passive_grades_rows = grades
        self._rebuild_course_indices()
        self._refresh_all_course_views()
        terms = sorted({str(g.get("term") or "") for g in grades if g.get("term")}, reverse=True)
        attrs = sorted({str(g.get("course_attr") or "") for g in grades if g.get("course_attr")})
        natures = sorted({str(g.get("course_nature") or "") for g in grades if g.get("course_nature")})

        for cmb, label, vals in (
            (self.cmbGradeTerm, "全部学期", terms),
            (self.cmbGradeAttr, "全部属性", attrs),
            (self.cmbGradeNature, "全部性质", natures),
        ):
            cur = cmb.currentData()
            cmb.blockSignals(True)
            try:
                cmb.clear()
                cmb.addItem(label, userData="")
                for v in vals:
                    cmb.addItem(v, userData=v)
                self._select_combo_data(cmb, cur or "")
            finally:
                cmb.blockSignals(False)

        self._render_grades_view()

    def _render_grades_view(self):
        data = self._grades_data or {}
        grades = list(data.get("grades") or [])
        level_exams = list(data.get("level_exams") or [])

        term_f = str(self.cmbGradeTerm.currentData() or "")
        attr_f = str(self.cmbGradeAttr.currentData() or "")
        nat_f = str(self.cmbGradeNature.currentData() or "")
        kw = (self.editGradeKw.text() or "").strip().lower()

        filtered = []
        for g in grades:
            if term_f and g.get("term") != term_f:
                continue
            if attr_f and g.get("course_attr") != attr_f:
                continue
            if nat_f and g.get("course_nature") != nat_f:
                continue
            if kw:
                hay = f"{g.get('course_name', '')} {g.get('course_code', '')} {g.get('term', '')}".lower()
                if kw not in hay:
                    continue
            filtered.append(g)

        self._grades_filtered = filtered
        self.btnGradesCourses.setText(f"课程成绩 ({len(filtered)})")
        self.btnGradesLevel.setText(f"等级考试 ({len(level_exams)})")

        stats = calculate_gpa_stats(filtered)
        hidden = self._privacy_hidden
        if hidden:
            self.lblGpaVal.setText(_MASK_TEXT)
            self.lblAvgScoreVal.setText(_MASK_TEXT)
        else:
            self.lblGpaVal.setText(f"{stats['weighted_gpa']:.3f}" if stats["gpa_credits"] > 0 else "—")
            ws = stats.get("weighted_score")
            self.lblAvgScoreVal.setText(f"{ws:.2f}" if isinstance(ws, (int, float)) else "—")

        self.lblGpaSub.setText(f"参与计算 {_fmt_credit(stats['gpa_credits'])} 学分 · 跳过 {stats['skipped_gpa_count']} 门")
        self.lblCreditsVal.setText(f"{_fmt_credit(stats['earned_credits'])} / {_fmt_credit(stats['total_credits'])}")
        self.lblCreditsSub.setText(f"共筛选出 {stats['course_count']} 门课程成绩")
        self.lblAvgScoreSub.setText(f"按百分制学分加权（{_fmt_credit(stats['score_credits'])} 学分）")

        p = theme_palette()
        err_brush = QBrush(QColor(str(p["error_fg"])))

        self.tableGrades.setUpdatesEnabled(False)
        try:
            self.tableGrades.setRowCount(len(filtered))
            for r, g in enumerate(filtered):
                sc_disp = _MASK_TEXT if hidden else str(g.get("score") or "")
                gpa_disp = _MASK_TEXT if hidden else str(g.get("gpa") or "")
                vals = [
                    g.get("term", ""),
                    g.get("course_code", ""),
                    g.get("course_name", ""),
                    sc_disp,
                    g.get("credit", ""),
                    gpa_disp,
                    g.get("exam_nature", ""),
                    g.get("course_attr", ""),
                    g.get("course_nature", ""),
                ]
                sc_num = g.get("score_num")
                is_fail = (not hidden) and (
                    (isinstance(sc_num, (int, float)) and sc_num < 60.0)
                    or any(tok in str(g.get("score") or "") for tok in ("不及格", "不通过", "缺考"))
                )
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (1, 3, 4, 5, 6, 7):
                        item.setTextAlignment(Qt.AlignCenter)
                    if is_fail and c in (3, 5):
                        item.setForeground(err_brush)
                    self.tableGrades.setItem(r, c, item)
        finally:
            self.tableGrades.setUpdatesEnabled(True)

        self.tableLevelExams.setUpdatesEnabled(False)
        try:
            self.tableLevelExams.setRowCount(len(level_exams))
            for r, ex in enumerate(level_exams):
                vals = [
                    ex.get("name", ""),
                    _MASK_TEXT if hidden else ex.get("score_written", ""),
                    _MASK_TEXT if hidden else ex.get("score_lab", ""),
                    _MASK_TEXT if hidden else ex.get("score_total", ""),
                    _MASK_TEXT if hidden else (ex.get("grade_total") or ex.get("score_non_pct") or ""),
                    ex.get("start_date", ""),
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c >= 1:
                        item.setTextAlignment(Qt.AlignCenter)
                    self.tableLevelExams.setItem(r, c, item)
        finally:
            self.tableLevelExams.setUpdatesEnabled(True)

    # =========================================================================
    # 子页 3：考试安排
    # =========================================================================

    def _build_exams_page(self) -> QWidget:
        page = QWidget(self._sub_hosts["exams"][0])
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        # 考试倒计时横幅
        self.examBanner = CardWidget(page)
        bl = QHBoxLayout(self.examBanner)
        bl.setContentsMargins(14, 10, 14, 10)
        bl.setSpacing(10)
        self.lblExamCountdown = SubtitleLabel("暂无待考安排", self.examBanner)
        self.lblExamNextDetail = CaptionLabel("点击右上角刷新获取最新考场与座位号", self.examBanner)
        self._sub_labels.append(self.lblExamNextDetail)
        bl_col = QVBoxLayout()
        bl_col.setSpacing(2)
        bl_col.addWidget(self.lblExamCountdown)
        bl_col.addWidget(self.lblExamNextDetail)
        bl.addLayout(bl_col, 1)
        self.btnExamExport = PushButton(FIF.DOWNLOAD, "导出考试 .ics", self.examBanner)
        self.btnExamExport.clicked.connect(self._export_exams_ics)
        _ensure_btn_min_width(self.btnExamExport)
        bl.addWidget(self.btnExamExport)
        lay.addWidget(self.examBanner)

        # 工具栏
        bar = QHBoxLayout()
        bar.setSpacing(8)
        bar.addWidget(BodyLabel("学期:", page))
        self.cmbExamTerm = ComboBox(page)
        self.cmbExamTerm.setMinimumWidth(145)
        self.cmbExamTerm.currentIndexChanged.connect(self._on_exam_term_changed)
        bar.addWidget(self.cmbExamTerm)

        self.chkExamUpcoming = TogglePushButton("仅看未考", page)
        self.chkExamUpcoming.clicked.connect(lambda *_: self._render_exams_table())
        bar.addWidget(self.chkExamUpcoming)

        self.btnExamsUnified = TogglePushButton("统一考试 (0)", page)
        self.btnExamsUnified.setChecked(True)
        self.btnExamsUnified.clicked.connect(lambda *_: self._set_exams_mode("unified"))
        self.btnExamsInClass = TogglePushButton("随堂考试 (0)", page)
        self.btnExamsInClass.clicked.connect(lambda *_: self._set_exams_mode("in_class"))
        bar.addWidget(self.btnExamsUnified)
        bar.addWidget(self.btnExamsInClass)
        bar.addStretch(1)
        lay.addLayout(bar)

        self.tableExams = TableWidget(page)
        self.tableExams.setColumnCount(9)
        self.tableExams.setHorizontalHeaderLabels(
            ["倒计时", "课程名称", "考试时间", "考场", "座位号", "校区", "场次", "教师", "准考证号 / 备注"]
        )
        self.tableExams.verticalHeader().hide()
        self.tableExams.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableExams.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(
            self.tableExams, 1, {0: 68, 2: 148, 3: 110, 4: 58, 5: 76, 6: 76, 7: 76, 8: 110}
        )
        install_row_hover(self.tableExams)
        lay.addWidget(self.tableExams, 1)
        return page

    def _set_exams_mode(self, mode: str):
        self._exams_view_mode = mode
        self.btnExamsUnified.setChecked(mode == "unified")
        self.btnExamsInClass.setChecked(mode == "in_class")
        self._render_exams_table()

    def _on_exam_term_changed(self):
        term = str(self.cmbExamTerm.currentData() or "")
        if not term or self._exams_data is None:
            return
        if term == str(self._exams_data.get("term") or ""):
            return
        self._load_exams(term=term, force=False)

    def _load_exams(self, *, term: str = "", force: bool = False):
        self._ensure_sub_built("exams")
        user, pwd = self._current_creds()
        if not user:
            self.pillStatus.set_state("未配置账号", "warning")
            return
        store = self._snapshot_store()
        cache_key = f"exams_{term}" if term else "exams_current"
        if not force and store is not None:
            cached = store.load(user, cache_key)
            if _is_valid_exams_data(cached):
                if not term and cached.get("term"):
                    self._exam_default_term = str(cached["term"])
                self._exams_loaded = True
                self._apply_exams_data(cached, from_cache=True)
                return
        if not pwd:
            self.pillStatus.set_state("未配置密码", "warning")
            return
        cli = self._jw_client()
        if cli is None:
            return
        load_key = ("exams", term)
        if load_key in self._inflight_loads:
            return
        if force:
            reset_fn = getattr(cli, "reset_session", None)
            if callable(reset_fn):
                reset_fn()
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self._begin_busy("加载考试安排中…")

        def _job():
            return cli.fetch_exams_bundle(user, pwd, term=term)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if (
                self._disposed
                or gen != self._account_gen
                or jw_client._norm_user(self._current_creds()[0]) != jw_client._norm_user(user)
            ):
                return
            try:
                self._end_busy()
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    self._toast("error", "考试查询失败", str(res))
                    return
                self._exams_loaded = True
                if store is not None and _is_valid_exams_data(res):
                    res_term = str(res.get("term") or "")
                    if not term and res_term:
                        self._exam_default_term = res_term
                    if self._should_update_current_snapshot(
                        store, user, "exams_current", term, res_term, self._exam_default_term
                    ):
                        store.save(user, "exams_current", res, async_write=True)
                    if res_term:
                        store.save(user, f"exams_{res_term}", res, async_write=True)
                self._apply_exams_data(res, from_cache=False)
                self._sync_plugin_summary()
            except RuntimeError:
                pass

        run_bg(_job, "jw_exams", _done)

    def _apply_exams_data(self, data: dict[str, Any], *, from_cache: bool):
        self._ensure_sub_built("exams")
        self._exams_data = data
        self._set_cached_pill(str(data.get("cached_at") or ""), from_cache=from_cache)

        terms = list(data.get("terms") or [])
        active_term = str(data.get("term") or "")
        self.cmbExamTerm.blockSignals(True)
        try:
            self.cmbExamTerm.clear()
            for val, txt in terms:
                if val:
                    self.cmbExamTerm.addItem(txt or val, userData=val)
            if self.cmbExamTerm.count() == 0 and active_term:
                self.cmbExamTerm.addItem(active_term, userData=active_term)
            self._select_combo_data(self.cmbExamTerm, active_term)
        finally:
            self.cmbExamTerm.blockSignals(False)

        self._render_exams_table()

    def _render_exams_table(self):
        data = self._exams_data or {}
        unified = list(data.get("exams") or [])
        in_class = list(data.get("in_class_exams") or [])
        self.btnExamsUnified.setText(f"统一考试 ({len(unified)})")
        self.btnExamsInClass.setText(f"随堂考试 ({len(in_class)})")

        now = datetime.now()
        source = unified if self._exams_view_mode == "unified" else in_class

        enriched = []
        for ex in source:
            s_iso = str(ex.get("start_iso") or "")
            ex_dt: Optional[datetime] = None
            if s_iso:
                try:
                    ex_dt = datetime.fromisoformat(s_iso)
                except ValueError:
                    ex_dt = None
            is_past = ex_dt is not None and ex_dt < now - timedelta(hours=2)
            days_left = (ex_dt.date() - now.date()).days if ex_dt is not None else None
            enriched.append((is_past, ex_dt or datetime.max, days_left, ex))

        # 未考置前，按时间升序；已考置于其后
        enriched.sort(key=lambda t: (t[0], t[1]))

        # 更新倒计时横幅（始终从全部考试中找最近一场未考）
        upcoming_all = []
        for ex in unified + in_class:
            s_iso = str(ex.get("start_iso") or "")
            if not s_iso:
                continue
            try:
                dt = datetime.fromisoformat(s_iso)
            except ValueError:
                continue
            if dt >= now - timedelta(hours=2):
                upcoming_all.append((dt, ex))
        if upcoming_all:
            upcoming_all.sort(key=lambda t: t[0])
            dt0, ex0 = upcoming_all[0]
            d_left = (dt0.date() - now.date()).days
            d_txt = "今天开考" if d_left <= 0 else ("明天开考" if d_left == 1 else f"距下场考试 {d_left} 天")
            self.lblExamCountdown.setText(f"{d_txt} · {ex0.get('course_name', '')}")
            self.lblExamNextDetail.setText(
                f"{ex0.get('exam_time', '')} · {ex0.get('room', '')}"
                + (f" · 座位 {ex0['seat']}" if ex0.get("seat") else "")
            )
        else:
            self.lblExamCountdown.setText("当前无待考安排")
            self.lblExamNextDetail.setText("本学期暂无即将到来的考试记录" if source else "当前学期未查询到考试安排")

        only_up = bool(self.chkExamUpcoming.isChecked())
        rows = [t for t in enriched if (not only_up or not t[0])]

        p = theme_palette()
        warn_brush = QBrush(QColor(str(p["warning_fg"])))
        sec_brush = QBrush(QColor(str(p["subtext"])))

        self.tableExams.setUpdatesEnabled(False)
        try:
            self.tableExams.setRowCount(len(rows))
            for r, (is_past, _dt, days_left, ex) in enumerate(rows):
                if is_past:
                    cd_txt = "已结束"
                elif days_left is None:
                    cd_txt = "待定"
                elif days_left <= 0:
                    cd_txt = "今天"
                elif days_left == 1:
                    cd_txt = "明天"
                else:
                    cd_txt = f"{days_left}天后"

                tail_parts = [x for x in (ex.get("ticket", ""), ex.get("note", "")) if x]
                vals = [
                    cd_txt,
                    ex.get("course_name", ""),
                    ex.get("exam_time", ""),
                    ex.get("room", ""),
                    ex.get("seat", ""),
                    ex.get("exam_campus") or ex.get("campus", ""),
                    ex.get("session") or ex.get("exam_type", ""),
                    ex.get("teacher", ""),
                    " · ".join(tail_parts),
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (0, 2, 4, 5, 6):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 0 and not is_past and days_left is not None and days_left <= 3:
                        item.setForeground(warn_brush)
                    elif is_past:
                        item.setForeground(sec_brush)
                    self.tableExams.setItem(r, c, item)
        finally:
            self.tableExams.setUpdatesEnabled(True)

    def _export_exams_ics(self):
        data = self._exams_data or {}
        all_exams = list(data.get("exams") or []) + list(data.get("in_class_exams") or [])
        if not all_exams:
            self._toast("warning", "暂无考试", "当前没有可导出的考试安排")
            return
        term = str(data.get("term") or "stu")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出考试日程 (.ics)", f"stu_exams_{term}.ics", "iCalendar (*.ics)"
        )
        if not path:
            return
        try:
            content = export_exams_ics(all_exams, term_label=term)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(content)
            self._toast("success", "导出成功", f"考试日程已导出至 {path}")
        except Exception as e:
            self._toast("error", "导出失败", str(e))

    # =========================================================================
    # 子页 4：学业进度与培养方案（按需加载，不进启动预热）
    # =========================================================================

    def _build_progress_page(self) -> QWidget:
        page = QWidget(self._sub_hosts["progress"][0])
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        # 总学分进度卡
        summary_card = CardWidget(page)
        sl = QVBoxLayout(summary_card)
        sl.setContentsMargins(14, 12, 14, 12)
        sl.setSpacing(6)
        sh = QHBoxLayout()
        self.lblProgTitle = StrongBodyLabel("培养方案学业进度", summary_card)
        self.lblProgCredits = CaptionLabel("打开本页或点击刷新后按需加载（首次约 5~10 秒）", summary_card)
        self._sub_labels.append(self.lblProgCredits)
        sh.addWidget(self.lblProgTitle)
        sh.addStretch(1)
        sh.addWidget(self.lblProgCredits)
        sl.addLayout(sh)

        self.progTotalBar = ProgressBar(summary_card)
        self.progTotalBar.setRange(0, 100)
        self.progTotalBar.setValue(0)
        sl.addWidget(self.progTotalBar)
        lay.addWidget(summary_card)

        # 视图切换
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.btnProgCat = TogglePushButton("课程体系进度", page)
        self.btnProgCat.setChecked(True)
        self.btnProgCat.clicked.connect(lambda *_: self._set_progress_mode("categories"))
        self.btnProgGen = TogglePushButton("通识与院外学分", page)
        self.btnProgGen.clicked.connect(lambda *_: self._set_progress_mode("general"))
        self.btnProgPlan = TogglePushButton("执行计划", page)
        self.btnProgPlan.clicked.connect(lambda *_: self._set_progress_mode("plan"))
        bar.addWidget(self.btnProgCat)
        bar.addWidget(self.btnProgGen)
        bar.addWidget(self.btnProgPlan)
        bar.addStretch(1)
        self.cmbProgAssess = ComboBox(page)
        self.cmbProgAssess.setMinimumWidth(116)
        for key, label in _ASSESS_FILTER_OPTIONS:
            self.cmbProgAssess.addItem(label, userData=key)
        self.cmbProgAssess.currentIndexChanged.connect(lambda *_: self._on_progress_filter_changed())
        bar.addWidget(self.cmbProgAssess)
        self.editPlanKw = LineEdit(page)
        self.editPlanKw.setPlaceholderText("筛选课程 / 编号 / 单位 / 网络课…")
        self.editPlanKw.setClearButtonEnabled(True)
        self.editPlanKw.setFixedWidth(220)
        self.editPlanKw.textChanged.connect(lambda *_: self._on_progress_filter_changed())
        bar.addWidget(self.editPlanKw)
        lay.addLayout(bar)

        self.progStack = QStackedWidget(page)

        # 视图 A：课程体系表 + 选中体系叶子课程表
        cat_view = QWidget(self.progStack)
        cvl = QVBoxLayout(cat_view)
        cvl.setContentsMargins(0, 0, 0, 0)
        cvl.setSpacing(6)
        self.tableProgCats = TableWidget(cat_view)
        self.tableProgCats.setColumnCount(6)
        self.tableProgCats.setHorizontalHeaderLabels(["课程体系", "状态", "要求学分", "已修", "在修", "未修"])
        self.tableProgCats.verticalHeader().hide()
        self.tableProgCats.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableProgCats.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableProgCats.setFixedHeight(190)
        _configure_table_columns(self.tableProgCats, 0, {1: 76, 2: 76, 3: 64, 4: 64, 5: 64})
        self.tableProgCats.itemSelectionChanged.connect(self._on_prog_cat_selected)
        install_row_hover(self.tableProgCats)
        cvl.addWidget(self.tableProgCats)

        self.lblProgCatDetail = CaptionLabel("点击上方任意课程体系查看对应课程明细（双击课程可查看完整信息与大纲）", cat_view)
        self._sub_labels.append(self.lblProgCatDetail)
        cvl.addWidget(self.lblProgCatDetail)

        self.tableProgCourses = TableWidget(cat_view)
        self.tableProgCourses.setColumnCount(8)
        self.tableProgCourses.setHorizontalHeaderLabels(["课程编号", "课程名称", "学分", "考核方式", "课程类别", "性质/属性", "开课学期", "完成情况"])
        self.tableProgCourses.verticalHeader().hide()
        self.tableProgCourses.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableProgCourses.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(
            self.tableProgCourses, 1, {0: 88, 2: 50, 3: 72, 4: 128, 5: 124, 6: 92, 7: 76}
        )
        self.tableProgCourses.cellDoubleClicked.connect(self._on_prog_course_double_clicked)
        install_row_hover(self.tableProgCourses)
        cvl.addWidget(self.tableProgCourses, 1)
        self.progStack.addWidget(cat_view)

        # 视图 B：通识与院外学分
        gen_view = QWidget(self.progStack)
        gvl = QVBoxLayout(gen_view)
        gvl.setContentsMargins(0, 0, 0, 0)
        gvl.setSpacing(6)
        self.tableProgGen = TableWidget(gen_view)
        self.tableProgGen.setColumnCount(5)
        self.tableProgGen.setHorizontalHeaderLabels(["类别", "要求学分", "已修", "在修", "未修"])
        self.tableProgGen.verticalHeader().hide()
        self.tableProgGen.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableProgGen.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableProgGen.setFixedHeight(190)
        _configure_table_columns(self.tableProgGen, 0, {1: 76, 2: 64, 3: 64, 4: 64})
        self.tableProgGen.itemSelectionChanged.connect(self._on_prog_gen_selected)
        install_row_hover(self.tableProgGen)
        gvl.addWidget(self.tableProgGen)

        self.tableProgGenCourses = TableWidget(gen_view)
        self.tableProgGenCourses.setColumnCount(8)
        self.tableProgGenCourses.setHorizontalHeaderLabels(["课程编号", "课程名称", "考核方式", "课程类别", "网络课", "性质", "学分", "完成情况"])
        self.tableProgGenCourses.verticalHeader().hide()
        self.tableProgGenCourses.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableProgGenCourses.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(
            self.tableProgGenCourses, 1, {0: 88, 2: 72, 3: 128, 4: 58, 5: 104, 6: 50, 7: 76}
        )
        self.tableProgGenCourses.cellDoubleClicked.connect(self._on_gen_course_double_clicked)
        install_row_hover(self.tableProgGenCourses)
        gvl.addWidget(self.tableProgGenCourses, 1)
        self.progStack.addWidget(gen_view)

        # 视图 C：执行计划
        self.tablePlan = TableWidget(self.progStack)
        self.tablePlan.setColumnCount(10)
        self.tablePlan.setHorizontalHeaderLabels(["开课学期", "课程编号", "课程名称", "开课单位", "学分", "学时", "考核方式", "课程类别", "网络课", "性质/属性"])
        self.tablePlan.verticalHeader().hide()
        self.tablePlan.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tablePlan.setSelectionBehavior(QAbstractItemView.SelectRows)
        _configure_table_columns(
            self.tablePlan, 2, {0: 110, 1: 86, 3: 130, 4: 46, 5: 50, 6: 68, 7: 118, 8: 54, 9: 112}
        )
        self.tablePlan.cellDoubleClicked.connect(self._on_plan_course_double_clicked)
        install_row_hover(self.tablePlan)
        self.progStack.addWidget(self.tablePlan)

        lay.addWidget(self.progStack, 1)
        return page

    def _set_progress_mode(self, mode: str):
        self._ensure_sub_built("progress")
        self._progress_view_mode = mode
        self.btnProgCat.setChecked(mode == "categories")
        self.btnProgGen.setChecked(mode == "general")
        self.btnProgPlan.setChecked(mode == "plan")
        idx = {"categories": 0, "general": 1, "plan": 2}.get(mode, 0)
        self.progStack.setCurrentIndex(idx)
        self._on_progress_filter_changed()

    def _on_progress_filter_changed(self):
        if self._progress_data is None:
            return
        if self._progress_view_mode == "categories":
            self._on_prog_cat_selected()
        elif self._progress_view_mode == "general":
            self._on_prog_gen_selected()
        else:
            self._render_plan_table()

    def _load_progress(self, *, force: bool = False):
        self._ensure_sub_built("progress")
        user, pwd = self._current_creds()
        if not user:
            self.pillStatus.set_state("未配置账号", "warning")
            return
        store = self._snapshot_store()
        if not force and store is not None:
            cached = store.load(user, "progress")
            if _is_valid_progress_data(cached):
                self._progress_loaded = True
                self._apply_progress_data(cached, from_cache=True)
                return
        if not pwd:
            self.pillStatus.set_state("未配置密码", "warning")
            return
        cli = self._jw_client()
        if cli is None:
            return
        load_key = ("progress",)
        if load_key in self._inflight_loads:
            return
        if force:
            reset_fn = getattr(cli, "reset_session", None)
            if callable(reset_fn):
                reset_fn()
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self.lblProgCredits.setText("培养方案页面较大，正在加载（预计约 5~10 秒）…")
        self._begin_busy("加载学业进度…")

        def _job():
            return cli.fetch_progress_bundle(user, pwd)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if (
                self._disposed
                or gen != self._account_gen
                or jw_client._norm_user(self._current_creds()[0]) != jw_client._norm_user(user)
            ):
                return
            try:
                self._end_busy()
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    self.lblProgCredits.setText("加载失败，可点击右上角刷新重试")
                    self._toast("error", "学业进度查询失败", str(res))
                    return
                self._progress_loaded = True
                if store is not None and _is_valid_progress_data(res):
                    store.save(user, "progress", res, async_write=True)
                self._apply_progress_data(res, from_cache=False)
            except RuntimeError:
                pass

        run_bg(_job, "jw_progress", _done)

    def _apply_progress_data(self, data: dict[str, Any], *, from_cache: bool):
        self._ensure_sub_built("progress")
        self._progress_data = data
        self._progress_from_cache = bool(from_cache)
        self._passive_plan_rows = list(data.get("plan") or [])
        self._rebuild_course_indices()
        if self._current_sub == "timetable" and self._tt_data is not None:
            if self._tt_view_mode == "selected":
                self._render_selected_courses_table()
            else:
                self._render_timetable_grid()
        self._set_cached_pill(str(data.get("cached_at") or ""), from_cache=from_cache)

        req = float(data.get("required_total") or 0.0)
        earn = float(data.get("earned_total") or 0.0)
        inp = float(data.get("in_progress_total") or 0.0)
        rem = float(data.get("remaining_total") or 0.0)
        pct = int(min(100, round(earn / req * 100))) if req > 0 else 0
        src_note = "完整进度" if data.get("source") == "topyfajd" else "审核报告"
        self.lblProgTitle.setText(f"{data.get('title') or '培养方案学业进度'}（{src_note}）")
        self.lblProgCredits.setText(
            f"要求 {_fmt_credit(req)} · 已获 {_fmt_credit(earn)} · 在修 {_fmt_credit(inp)} · 未修 {_fmt_credit(rem)}（{pct}%）"
        )
        self.progTotalBar.setValue(pct)

        p = theme_palette()
        ok_brush = QBrush(QColor(str(p["success_fg"])))
        warn_brush = QBrush(QColor(str(p["warning_fg"])))

        cats = list(data.get("categories") or [])
        self.tableProgCats.setUpdatesEnabled(False)
        self.tableProgCats.blockSignals(True)
        try:
            self.tableProgCats.setRowCount(len(cats))
            for r, cat in enumerate(cats):
                vals = [
                    cat.get("name", ""),
                    cat.get("status", ""),
                    _fmt_credit(cat.get("required", 0)),
                    _fmt_credit(cat.get("earned", 0)),
                    _fmt_credit(cat.get("in_progress", 0)),
                    _fmt_credit(cat.get("remaining", 0)),
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c >= 1:
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 1:
                        if "已完成" in txt:
                            item.setForeground(ok_brush)
                        elif "未完成" in txt:
                            item.setForeground(warn_brush)
                    self.tableProgCats.setItem(r, c, item)
            if cats:
                self.tableProgCats.selectRow(0)
        finally:
            self.tableProgCats.blockSignals(False)
            self.tableProgCats.setUpdatesEnabled(True)

        # 通识与院外
        gen_rows = list(data.get("general_edu") or [])
        outside = data.get("outside_college") or {}
        if outside and (outside.get("required") or outside.get("earned") or outside.get("courses")):
            gen_rows = gen_rows + [{
                "name": "院外课程",
                "required": outside.get("required", 0),
                "earned": outside.get("earned", 0),
                "in_progress": outside.get("in_progress", 0),
                "remaining": outside.get("remaining", 0),
                "courses": outside.get("courses") or [],
            }]
        self._gen_display_rows = gen_rows
        self.tableProgGen.setUpdatesEnabled(False)
        self.tableProgGen.blockSignals(True)
        try:
            self.tableProgGen.setRowCount(len(gen_rows))
            for r, gr in enumerate(gen_rows):
                vals = [
                    gr.get("name", ""),
                    _fmt_credit(gr.get("required", 0)),
                    _fmt_credit(gr.get("earned", 0)),
                    _fmt_credit(gr.get("in_progress", 0)),
                    _fmt_credit(gr.get("remaining", 0)),
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c >= 1:
                        item.setTextAlignment(Qt.AlignCenter)
                    self.tableProgGen.setItem(r, c, item)
            if gen_rows:
                self.tableProgGen.selectRow(0)
        finally:
            self.tableProgGen.blockSignals(False)
            self.tableProgGen.setUpdatesEnabled(True)

        # 仅渲染当前可见子视图，隐藏视图留待切入时按版本脏标记按需渲染
        if self._progress_view_mode == "categories":
            if cats:
                self._render_prog_courses(cats[0])
            else:
                self.tableProgCourses.setRowCount(0)
        elif self._progress_view_mode == "general":
            if gen_rows:
                self._render_gen_courses(gen_rows[0])
            else:
                self.tableProgGenCourses.setRowCount(0)
        else:
            self._render_plan_table()

    def _on_prog_cat_selected(self):
        cats = list((self._progress_data or {}).get("categories") or [])
        row = self.tableProgCats.currentRow()
        if 0 <= row < len(cats):
            self._render_prog_courses(cats[row])
        else:
            self._prog_courses_displayed = []
            self.tableProgCourses.setRowCount(0)

    def _on_prog_course_double_clicked(self, row: int, _col: int):
        if 0 <= row < len(self._prog_courses_displayed):
            seed, info = self._prog_courses_displayed[row]
            self._open_catalog_detail(seed, info)

    def _render_prog_courses(self, cat: dict[str, Any]):
        all_courses = list(cat.get("courses") or [])
        assess_f = str(self.cmbProgAssess.currentData() or "all")
        kw = (self.editPlanKw.text() or "").strip().lower()
        sig = (self._course_data_ver, id(cat), assess_f, kw)
        if sig == self._prog_cat_render_sig:
            return
        self._prog_cat_render_sig = sig

        p = theme_palette()
        ok_brush = QBrush(QColor(str(p["success_fg"])))
        err_brush = QBrush(QColor(str(p["error_fg"])))

        displayed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for cr in all_courses:
            code = str(cr.get("code") or "").strip().upper()
            cname = str(cr.get("name") or "").strip()
            info = resolve_course_info(code, cname, indices=self._course_indices)
            assess_val = str(info.get("assess") or "").strip()
            if not matches_assess_filter(assess_val, assess_f):
                continue
            if kw:
                hay = " ".join(str(x or "") for x in (
                    code, cname, cr.get("nature"), cr.get("term"), info.get("category"),
                    info.get("dept"), assess_val, "网络课" if info.get("is_online") == "是" else "",
                )).lower()
                if kw not in hay:
                    continue
            displayed.append((cr, info))

        self._prog_courses_displayed = displayed
        if len(displayed) != len(all_courses):
            self.lblProgCatDetail.setText(f"{cat.get('name', '')} · 筛选显示 {len(displayed)} / {len(all_courses)} 门课程（双击查看详情与大纲）")
        else:
            self.lblProgCatDetail.setText(f"{cat.get('name', '')} · 共 {len(all_courses)} 门课程（双击查看详情与大纲）")

        self.tableProgCourses.setUpdatesEnabled(False)
        try:
            self.tableProgCourses.setRowCount(0)
            self.tableProgCourses.setRowCount(len(displayed))
            for r, (cr, info) in enumerate(displayed):
                st = str(cr.get("status") or "")
                assess_val = str(info.get("assess") or "").strip()
                cat_disp = str(info.get("category") or "").strip() or "—"
                vals = [
                    cr.get("code", ""),
                    cr.get("name", ""),
                    _fmt_credit(cr.get("credit", 0)),
                    assess_val or "—",
                    cat_disp,
                    " / ".join(x for x in (cr.get("nature", ""), cr.get("attr", "")) if x),
                    cr.get("term", ""),
                    st,
                ]
                a_brush = _assess_foreground_brush(assess_val, p)
                a_tip = _assess_tooltip(info)
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (0, 2, 3, 6, 7):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 3:
                        if a_brush is not None:
                            item.setForeground(a_brush)
                        item.setToolTip(a_tip)
                    elif c == 7:
                        if "已完成" in st or "已修" in st or "通过" in st:
                            item.setForeground(ok_brush)
                        elif "未修" in st or "未通过" in st:
                            item.setForeground(err_brush)
                    self.tableProgCourses.setItem(r, c, item)
        finally:
            self.tableProgCourses.setUpdatesEnabled(True)

    def _on_prog_gen_selected(self):
        rows = getattr(self, "_gen_display_rows", [])
        row = self.tableProgGen.currentRow()
        if 0 <= row < len(rows):
            self._render_gen_courses(rows[row])
        else:
            self._gen_courses_displayed = []
            self._prog_gen_render_sig = None
            self.tableProgGenCourses.setRowCount(0)

    def _on_gen_course_double_clicked(self, row: int, _col: int):
        if 0 <= row < len(self._gen_courses_displayed):
            seed, info = self._gen_courses_displayed[row]
            self._open_catalog_detail(seed, info)

    def _render_gen_courses(self, row_obj: dict[str, Any]):
        def _status_rank(cr: dict[str, Any]) -> int:
            st = str(cr.get("status") or "")
            if "已完成" in st or "已修" in st or "通过" in st:
                return 0
            if "正修" in st or "在修" in st:
                return 1
            return 2

        assess_f = str(self.cmbProgAssess.currentData() or "all")
        kw = (self.editPlanKw.text() or "").strip().lower()
        sig = (self._course_data_ver, id(row_obj), assess_f, kw)
        if sig == self._prog_gen_render_sig:
            return
        self._prog_gen_render_sig = sig

        courses = sorted(list(row_obj.get("courses") or []), key=_status_rank)
        p = theme_palette()
        ok_brush = QBrush(QColor(str(p["success_fg"])))
        warn_brush = QBrush(QColor(str(p["warning_fg"])))

        displayed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for cr in courses:
            code = str(cr.get("code") or "").strip().upper()
            cname = str(cr.get("name") or "").strip()
            info = resolve_course_info(code, cname, indices=self._course_indices)
            assess_val = str(info.get("assess") or "").strip()
            if not matches_assess_filter(assess_val, assess_f):
                continue
            if kw:
                hay = " ".join(str(x or "") for x in (
                    code, cname, cr.get("nature"), info.get("category"),
                    info.get("dept"), assess_val, "网络课" if info.get("is_online") == "是" else "",
                )).lower()
                if kw not in hay:
                    continue
            displayed.append((cr, info))

        self._gen_courses_displayed = displayed
        self.tableProgGenCourses.setUpdatesEnabled(False)
        try:
            self.tableProgGenCourses.setRowCount(0)
            self.tableProgGenCourses.setRowCount(len(displayed))
            for r, (cr, info) in enumerate(displayed):
                st = str(cr.get("status") or "")
                assess_val = str(info.get("assess") or "").strip()
                cat_disp = str(info.get("category") or "").strip() or "—"
                online_disp = _online_badge_text(str(info.get("is_online") or ""))
                vals = [
                    cr.get("code", ""),
                    cr.get("name", ""),
                    assess_val or "—",
                    cat_disp,
                    online_disp,
                    cr.get("nature", ""),
                    _fmt_credit(cr.get("credit", 0)),
                    st,
                ]
                a_brush = _assess_foreground_brush(assess_val, p)
                a_tip = _assess_tooltip(info)
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (0, 2, 4, 6, 7):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 2:
                        if a_brush is not None:
                            item.setForeground(a_brush)
                        item.setToolTip(a_tip)
                    elif c == 7:
                        if "已完成" in st or "已修" in st or "通过" in st:
                            item.setForeground(ok_brush)
                        elif "正修" in st or "在修" in st:
                            item.setForeground(warn_brush)
                    self.tableProgGenCourses.setItem(r, c, item)
        finally:
            self.tableProgGenCourses.setUpdatesEnabled(True)

    def _on_plan_course_double_clicked(self, row: int, _col: int):
        if 0 <= row < len(self._plan_displayed):
            seed, info = self._plan_displayed[row]
            self._open_catalog_detail(seed, info)

    def _render_plan_table(self):
        plan = list((self._progress_data or {}).get("plan") or [])
        assess_f = str(self.cmbProgAssess.currentData() or "all")
        kw = (self.editPlanKw.text() or "").strip().lower()
        sig = (self._course_data_ver, assess_f, kw)
        if sig == self._prog_plan_render_sig:
            return
        self._prog_plan_render_sig = sig

        p = theme_palette()

        displayed: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for it in plan:
            code = str(it.get("code") or "").strip().upper()
            cname = str(it.get("name") or "").strip()
            info = resolve_course_info(code, cname, indices=self._course_indices)
            assess_val = str(info.get("assess") or "").strip()
            if not matches_assess_filter(assess_val, assess_f):
                continue
            if kw:
                hay = " ".join(str(x or "") for x in (
                    it.get("term"), cname, code, it.get("dept"), info.get("category"),
                    assess_val, "网络课" if info.get("is_online") == "是" else "",
                )).lower()
                if kw not in hay:
                    continue
            displayed.append((it, info))

        self._plan_displayed = displayed
        self.tablePlan.setUpdatesEnabled(False)
        try:
            self.tablePlan.setRowCount(0)
            self.tablePlan.setRowCount(len(displayed))
            for r, (it, info) in enumerate(displayed):
                assess_val = str(info.get("assess") or "").strip()
                cat_disp = str(info.get("category") or "").strip() or "—"
                online_disp = _online_badge_text(str(info.get("is_online") or ""))
                vals = [
                    it.get("term", ""),
                    it.get("code", ""),
                    it.get("name", ""),
                    it.get("dept", ""),
                    it.get("credit", ""),
                    it.get("hours", ""),
                    assess_val or "—",
                    cat_disp,
                    online_disp,
                    " / ".join(x for x in (it.get("nature", ""), it.get("attr", "")) if x),
                ]
                a_brush = _assess_foreground_brush(assess_val, p)
                a_tip = _assess_tooltip(info)
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (0, 1, 4, 5, 6, 8):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 6:
                        if a_brush is not None:
                            item.setForeground(a_brush)
                        item.setToolTip(a_tip)
                    self.tablePlan.setItem(r, c, item)
        finally:
            self.tablePlan.setUpdatesEnabled(True)

    # =========================================================================
    # 宿主导航联动与生命周期
    # =========================================================================

    def _sync_plugin_summary(self):
        if self._active_account != jw_client._norm_user(self._current_creds()[0]):
            return
        updater = getattr(self.plugin, "update_jw_cache", None)
        if callable(updater) and isinstance(self._tt_data, dict):
            summary = build_jw_summary(
                self._tt_data,
                self._tt_data.get("calendar") or {},
                self._exams_data,
            )
            updater({
                "term": self._tt_data.get("term") or "",
                "timetable": self._tt_data,
                "exams": self._exams_data,
                "summary": summary,
            })

    @staticmethod
    def _select_combo_data(combo: ComboBox, target):
        for i in range(combo.count()):
            if combo.itemData(i) == target:
                combo.setCurrentIndex(i)
                return

    def switch_to_tab(self, tab_key: str):
        if tab_key not in self._SUB_KEYS:
            tab_key = "timetable"
        self._current_sub = tab_key
        self._ensure_sub_built(tab_key)
        page_map = {
            "timetable": self._page_timetable,
            "grades": self._page_grades,
            "exams": self._page_exams,
            "progress": self._page_progress,
        }
        self.stack.setCurrentWidget(page_map[tab_key])
        try:
            self.pivot.setCurrentItem(tab_key)
        except Exception:
            pass
        self._ensure_account_synced(is_active=True, trigger_load=False)
        self._ensure_current_loaded(force=False)
        if tab_key == "timetable" and self._tt_data is not None:
            if self._tt_view_mode == "selected":
                if self._selected_render_ver != self._course_data_ver:
                    self._render_selected_courses_table()
            elif self._tt_grid_render_ver != self._course_data_ver:
                self._render_timetable_grid()
        elif tab_key == "progress" and self._progress_data is not None:
            self._on_progress_filter_changed()

    def _ensure_current_loaded(self, *, force: bool = False):
        if self._current_sub == "timetable":
            if force or not self._tt_loaded:
                term = str(self.cmbTtTerm.currentData() or "") if force else ""
                self._load_timetable(term=term, force=force)
        elif self._current_sub == "grades":
            if force or not self._grades_loaded:
                self._load_grades(force=force)
        elif self._current_sub == "exams":
            if force or not self._exams_loaded:
                term = str(self.cmbExamTerm.currentData() or "") if force else ""
                self._load_exams(term=term, force=force)
        elif self._current_sub == "progress":
            if force or not self._progress_loaded:
                self._load_progress(force=force)

    def refresh_current(self, force: bool = True):
        self._ensure_account_synced(is_active=True, trigger_load=not force)
        self._ensure_current_loaded(force=force)

    def refresh_grabber_entry(self):
        btn = getattr(self, "btnCourseGrabber", None)
        if btn is None:
            return
        getter = getattr(self.plugin, "get_course_grabber_plugin", None)
        grabber = getter() if callable(getter) else None
        try:
            btn.setVisible(grabber is not None)
        except RuntimeError:
            pass

    def _open_course_grabber(self):
        getter = getattr(self.plugin, "get_course_grabber_plugin", None)
        grabber = getter() if callable(getter) else None
        if grabber is None:
            return
        opener = getattr(grabber, "on_setting", None)
        if callable(opener):
            opener()

    def on_activated(self):
        self._sync_account_header()
        self.refresh_grabber_entry()
        self._ensure_account_synced(is_active=True, trigger_load=False)
        self._ensure_current_loaded(force=False)

    def on_account_changed(self, is_active: bool = False, defer_load: bool = False):
        self._account_gen += 1
        self._active_account = jw_client._norm_user(self._current_creds()[0])
        self._tt_default_term = ""
        self._exam_default_term = ""
        self._inflight_loads.clear()
        self._busy_count = 0
        self.btnRefresh.setEnabled(True)
        self.progressBar.stop()
        self.progressBar.setVisible(False)
        if self._catalog_enrich_cancel is not None:
            self._catalog_enrich_cancel.set()
            self._catalog_enrich_cancel = None
        if self._catalog_sync_cancel is not None:
            self._catalog_sync_cancel.set()
            self._catalog_sync_cancel = None
        self._enrich_refresh_timer.stop()
        self._catalog_sync_is_refresh = False
        with self._catalog_checkpoint_lock:
            self._catalog_checkpoint_snapshot = None
        self._catalog_enriching = False
        self._catalog_enrich_attempted.clear()
        self._selected_needs_backfill = False
        self._selected_backfill_terms.clear()
        self.catalogSyncBar.setVisible(False)
        self._sync_account_header()

        clear_combos: list[tuple[ComboBox, Optional[str]]] = [
            (self.cmbTtTerm, None),
            (self.cmbTtWeek, None),
        ]
        if "exams" in self._built_subs:
            clear_combos.append((self.cmbExamTerm, None))
        if "grades" in self._built_subs:
            clear_combos.extend([
                (self.cmbGradeTerm, "全部学期"),
                (self.cmbGradeAttr, "全部属性"),
                (self.cmbGradeNature, "全部性质"),
            ])
        for cmb, default_label in clear_combos:
            cmb.blockSignals(True)
            try:
                cmb.clear()
                if default_label is not None:
                    cmb.addItem(default_label, userData="")
            finally:
                cmb.blockSignals(False)

        for dlg in list(self._detail_dlgs):
            try:
                dlg.close()
            except RuntimeError:
                pass
        self._detail_dlgs.clear()

        self._tt_data = None
        self._tt_loaded = False
        self._selected_displayed = []
        self._grades_data = None
        self._grades_loaded = False
        self._grades_filtered = []
        self._exams_data = None
        self._exams_loaded = False
        self._progress_data = None
        self._progress_loaded = False
        self._prog_courses_displayed = []
        self._gen_courses_displayed = []
        self._plan_displayed = []
        self._gen_display_rows = []
        self._hydrate_local_course_sources()
        self._update_catalog_sync_button()

        self._clear_timetable_grid()
        self.tableSelected.setRowCount(0)
        self.btnTtSelected.setText("已选课程 (0)")
        self.lblSelectedMeta.setText("")
        self.tableNoSched.setRowCount(0)
        self.tableChanges.setRowCount(0)
        self.lblTtMeta.setText("")
        self.lblTtRemarks.setText("")
        self.btnTtExtras.setText("备注 / 无课表 / 调停课 (0)")

        if "grades" in self._built_subs:
            self.tableGrades.setRowCount(0)
            self.tableLevelExams.setRowCount(0)
            self.lblGpaVal.setText("—")
            self.lblCreditsVal.setText("—")
            self.lblAvgScoreVal.setText("—")

        if "exams" in self._built_subs:
            self.tableExams.setRowCount(0)
            self.lblExamCountdown.setText("暂无待考安排")
            self.lblExamNextDetail.setText("点击右上角刷新获取最新考场与座位号")

        if "progress" in self._built_subs:
            self.tableProgCats.setRowCount(0)
            self.tableProgCourses.setRowCount(0)
            self.tableProgGen.setRowCount(0)
            self.tableProgGenCourses.setRowCount(0)
            self.tablePlan.setRowCount(0)
            self.progTotalBar.setValue(0)
            self.lblProgCredits.setText("打开本页或点击刷新后按需加载（首次约 5~10 秒）")

        if is_active and not defer_load:
            self._ensure_current_loaded(force=False)
        elif defer_load:
            self.pillStatus.set_state("切换账号中…", "muted")
        else:
            self.pillStatus.set_state("未加载", "muted")

    def _apply_theme_styles(self):
        p = theme_palette()
        sec_c = str(p["subtext"])
        for lbl in self._sub_labels:
            try:
                lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
            except RuntimeError:
                pass
        self.pillStatus.refresh_theme()

    def refresh_theme(self):
        self._apply_theme_styles()
        self._invalidate_course_render_cache()
        if self._tt_data is not None:
            self._render_timetable_grid()
            self._render_selected_courses_table()
        if "grades" in self._built_subs and self._grades_data is not None:
            self._render_grades_view()
        if "exams" in self._built_subs and self._exams_data is not None:
            self._render_exams_table()
        if "progress" in self._built_subs and self._progress_data is not None:
            self._apply_progress_data(self._progress_data, from_cache=self._progress_from_cache)

    def dispose(self):
        self._disposed = True
        self._enrich_refresh_timer.stop()
        if self._catalog_sync_cancel is not None:
            self._catalog_sync_cancel.set()
        if self._catalog_enrich_cancel is not None:
            self._catalog_enrich_cancel.set()
        store = self._snapshot_store()
        flush_fn = getattr(store, "flush", None) if store is not None else None
        if callable(flush_fn):
            try:
                flush_fn(timeout=1.5)
            except Exception:
                pass
        try:
            self.progressBar.stop()
        except Exception:
            pass
        for dlg in list(self._detail_dlgs):
            try:
                dlg.close()
            except RuntimeError:
                pass
        self._detail_dlgs.clear()
