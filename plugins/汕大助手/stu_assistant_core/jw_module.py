"""汕头大学教务系统原生 Fluent UI（课表与周历 / 成绩与 GPA / 考试安排 / 学业进度与培养方案）。"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import re
from typing import Any, Optional
import webbrowser

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QPixmap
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
from ui.components.settings_cards import StatusPill, theme_palette

from . import jw_client
from .jw_client import (
    BIG_PERIOD_META,
    JW_BASE_URL,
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
    build_jw_summary,
    calculate_gpa_stats,
    diff_new_grades,
    export_exams_ics,
    export_timetable_ics,
)

__all__ = [
    "JwClient",
    "JwSnapshotStore",
    "JwSystemError",
    "JW_BASE_URL",
    "JW_HOME_URL",
    "JW_WEB_SHORTCUTS",
    "STU_PERIOD_TIMES",
    "BIG_PERIOD_META",
    "WEEKDAY_NAMES",
    "VALID_POLL_MINUTES",
    "build_jw_summary",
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
    "JwPageWidget",
    "_group_day_section_clusters",
]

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


# =========================================================================
# 课程详情弹窗
# =========================================================================

class CourseDetailDialog(FramelessDialog):
    """点击课表课程卡片后弹出的详情窗（支持网课链接复制/打开与懒加载二维码）。"""

    def __init__(self, plugin, course: dict[str, Any], parent=None):
        super().__init__(parent, resizable=False, stay_on_top=False)
        self.plugin = plugin
        self.course = dict(course or {})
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
        pill = StatusPill("实验课" if is_lab else "理论课", "info" if is_lab else "accent", root)
        hdr.addWidget(pill, 0, Qt.AlignTop)
        lay.addLayout(hdr)

        info_card = CardWidget(root)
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
            il.addWidget(lk, idx, 0, Qt.AlignTop)
            il.addWidget(lv, idx, 1)
        il.setColumnStretch(1, 1)
        lay.addWidget(info_card)

        online = str(self.course.get("online_info") or "").strip()
        if online:
            ol_card = CardWidget(root)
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
            qr_card = CardWidget(root)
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
        foot.addStretch(1)
        btn_close = PushButton("关闭", root)
        btn_close.clicked.connect(self.accept)
        _ensure_btn_min_width(btn_close)
        foot.addWidget(btn_close)
        lay.addLayout(foot)

        self.add_content(root, 1)
        self.fit_initial_size(460, 420 if qr_url else 320, min_w=380, min_h=240, parent=parent)
        self.disable_auto_default()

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

    def __init__(self, course: dict[str, Any], parent=None, *, show_weeks: bool = False):
        super().__init__(parent)
        self.course = dict(course)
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
    """汕头大学教务系统原生 Fluent 工作页（课表 / 成绩 / 考试 / 学业进度）。"""

    _SUB_KEYS = ("timetable", "grades", "exams", "progress")

    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._disposed = False
        self._account_gen = 0
        self._current_sub = "timetable"
        self._busy_count = 0
        self._inflight_loads: set = set()
        self._detail_dlgs: list[CourseDetailDialog] = []

        # 各子页内存数据与加载标记
        self._tt_data: Optional[dict[str, Any]] = None
        self._tt_loaded = False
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
        self._privacy_hidden = bool(_get_privacy_hidden())

        # 动态着色引用的控件列表
        self._progress_from_cache = False
        self._sub_labels: list[QLabel] = []
        self._course_cards: list[_CourseCard] = []
        self._grid_headers: list[QLabel] = []
        self._grid_cells: list[QFrame] = []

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

        # ── 子页面导航 ──
        self.pivot = SegmentedWidget(self)
        self.pivot.addItem("timetable", "课表", onClick=lambda: self.switch_to_tab("timetable"))
        self.pivot.addItem("grades", "成绩", onClick=lambda: self.switch_to_tab("grades"))
        self.pivot.addItem("exams", "考试", onClick=lambda: self.switch_to_tab("exams"))
        self.pivot.addItem("progress", "学业进度", onClick=lambda: self.switch_to_tab("progress"))
        root.addWidget(self.pivot)

        self.stack = QStackedWidget(self)
        self.stack.setStyleSheet("background: transparent;")
        self._page_timetable = self._build_timetable_page()
        self._page_grades = self._build_grades_page()
        self._page_exams = self._build_exams_page()
        self._page_progress = self._build_progress_page()
        self.stack.addWidget(self._page_timetable)
        self.stack.addWidget(self._page_grades)
        self.stack.addWidget(self._page_exams)
        self.stack.addWidget(self._page_progress)
        root.addWidget(self.stack, 1)

        self.pivot.setCurrentItem("timetable")
        self.stack.setCurrentWidget(self._page_timetable)
        self._sync_account_header()
        self._apply_theme_styles()

    # ── 内部工具 ──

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

        # 7×13 小节周课表滚动区
        self._tt_scroll = QScrollArea(page)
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
        lay.addWidget(self._tt_scroll, 1)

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
        self.tableNoSched.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3):
            self.tableNoSched.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        install_row_hover(self.tableNoSched)
        tables_row.addWidget(self.tableNoSched, 1)

        self.tableChanges = TableWidget(self.ttExtrasBox)
        self.tableChanges.setColumnCount(5)
        self.tableChanges.setHorizontalHeaderLabels(["调停课课程", "类型", "调前时间/地点", "调后时间/地点", "状态"])
        self.tableChanges.verticalHeader().hide()
        self.tableChanges.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableChanges.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableChanges.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3, 4):
            self.tableChanges.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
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
            if _is_valid_timetable_data(cached):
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
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self._begin_busy("加载课表中…")

        def _job():
            return cli.fetch_timetable_bundle(user, pwd, term=term)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if self._disposed or gen != self._account_gen:
                return
            try:
                self._end_busy()
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    self._toast("error", "课表查询失败", str(res))
                    return
                self._tt_loaded = True
                if store is not None and _is_valid_timetable_data(res):
                    if not term:
                        store.save(user, "timetable_current", res)
                    if res.get("term"):
                        store.save(user, f"timetable_{res['term']}", res)
                self._apply_timetable_data(res, from_cache=False)
                self._sync_plugin_summary()
            except RuntimeError:
                pass

        run_bg(_job, "jw_timetable", _done)

    def _apply_timetable_data(self, data: dict[str, Any], *, from_cache: bool):
        self._tt_data = data
        self._set_cached_pill(str(data.get("cached_at") or ""), from_cache=from_cache)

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

        self._render_timetable_grid()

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
                        card = _CourseCard(course, box, show_weeks=True)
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

    def _open_course_detail(self, course: dict[str, Any]):
        dlg = CourseDetailDialog(self.plugin, course, parent=self.window())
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
        page = QWidget(self.stack)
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
        self.tableGrades.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        for col in (0, 1, 3, 4, 5, 6, 7, 8):
            self.tableGrades.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        install_row_hover(self.tableGrades)

        self.tableLevelExams = TableWidget(self.gradesStack)
        self.tableLevelExams.setColumnCount(6)
        self.tableLevelExams.setHorizontalHeaderLabels(["考级课程(等级)", "笔试", "机试", "总成绩", "等级总评", "考试时间"])
        self.tableLevelExams.verticalHeader().hide()
        self.tableLevelExams.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableLevelExams.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableLevelExams.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3, 4, 5):
            self.tableLevelExams.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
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
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self._begin_busy("加载成绩中…")

        def _job():
            return cli.fetch_grades_bundle(user, pwd)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if self._disposed or gen != self._account_gen:
                return
            try:
                self._end_busy()
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    self._toast("error", "成绩查询失败", str(res))
                    return
                self._grades_loaded = True
                if store is not None and _is_valid_grades_data(res):
                    store.save(user, "grades", res)
                self._apply_grades_data(res, from_cache=False)
            except RuntimeError:
                pass

        run_bg(_job, "jw_grades", _done)

    def _apply_grades_data(self, data: dict[str, Any], *, from_cache: bool):
        self._grades_data = data
        self._set_cached_pill(str(data.get("cached_at") or ""), from_cache=from_cache)

        grades = list(data.get("grades") or [])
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
        page = QWidget(self.stack)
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
        self.tableExams.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        for col in (0, 2, 3, 4, 5, 6, 7, 8):
            self.tableExams.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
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
        user, pwd = self._current_creds()
        if not user:
            self.pillStatus.set_state("未配置账号", "warning")
            return
        store = self._snapshot_store()
        cache_key = f"exams_{term}" if term else "exams_current"
        if not force and store is not None:
            cached = store.load(user, cache_key)
            if _is_valid_exams_data(cached):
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
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self._begin_busy("加载考试安排中…")

        def _job():
            return cli.fetch_exams_bundle(user, pwd, term=term)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if self._disposed or gen != self._account_gen:
                return
            try:
                self._end_busy()
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    self._toast("error", "考试查询失败", str(res))
                    return
                self._exams_loaded = True
                if store is not None and _is_valid_exams_data(res):
                    if not term:
                        store.save(user, "exams_current", res)
                    if res.get("term"):
                        store.save(user, f"exams_{res['term']}", res)
                self._apply_exams_data(res, from_cache=False)
                self._sync_plugin_summary()
            except RuntimeError:
                pass

        run_bg(_job, "jw_exams", _done)

    def _apply_exams_data(self, data: dict[str, Any], *, from_cache: bool):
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
        page = QWidget(self.stack)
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
        self.editPlanKw = LineEdit(page)
        self.editPlanKw.setPlaceholderText("筛选执行计划课程 / 学期…")
        self.editPlanKw.setClearButtonEnabled(True)
        self.editPlanKw.setFixedWidth(220)
        self.editPlanKw.setVisible(False)
        self.editPlanKw.textChanged.connect(self._render_plan_table)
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
        self.tableProgCats.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3, 4, 5):
            self.tableProgCats.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.tableProgCats.itemSelectionChanged.connect(self._on_prog_cat_selected)
        install_row_hover(self.tableProgCats)
        cvl.addWidget(self.tableProgCats)

        self.lblProgCatDetail = CaptionLabel("点击上方任意课程体系查看对应课程明细", cat_view)
        self._sub_labels.append(self.lblProgCatDetail)
        cvl.addWidget(self.lblProgCatDetail)

        self.tableProgCourses = TableWidget(cat_view)
        self.tableProgCourses.setColumnCount(6)
        self.tableProgCourses.setHorizontalHeaderLabels(["课程编号", "课程名称", "学分", "性质/属性", "开课学期", "完成情况"])
        self.tableProgCourses.verticalHeader().hide()
        self.tableProgCourses.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableProgCourses.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableProgCourses.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        for col in (0, 2, 3, 4, 5):
            self.tableProgCourses.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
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
        self.tableProgGen.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3, 4):
            self.tableProgGen.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.tableProgGen.itemSelectionChanged.connect(self._on_prog_gen_selected)
        install_row_hover(self.tableProgGen)
        gvl.addWidget(self.tableProgGen)

        self.tableProgGenCourses = TableWidget(gen_view)
        self.tableProgGenCourses.setColumnCount(5)
        self.tableProgGenCourses.setHorizontalHeaderLabels(["课程编号", "课程名称", "性质", "学分", "完成情况"])
        self.tableProgGenCourses.verticalHeader().hide()
        self.tableProgGenCourses.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableProgGenCourses.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableProgGenCourses.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        for col in (0, 2, 3, 4):
            self.tableProgGenCourses.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        install_row_hover(self.tableProgGenCourses)
        gvl.addWidget(self.tableProgGenCourses, 1)
        self.progStack.addWidget(gen_view)

        # 视图 C：执行计划
        self.tablePlan = TableWidget(self.progStack)
        self.tablePlan.setColumnCount(8)
        self.tablePlan.setHorizontalHeaderLabels(["开课学期", "课程编号", "课程名称", "开课单位", "学分", "学时", "考核", "性质/属性"])
        self.tablePlan.verticalHeader().hide()
        self.tablePlan.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tablePlan.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tablePlan.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        for col in (0, 1, 3, 4, 5, 6, 7):
            self.tablePlan.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeToContents)
        install_row_hover(self.tablePlan)
        self.progStack.addWidget(self.tablePlan)

        lay.addWidget(self.progStack, 1)
        return page

    def _set_progress_mode(self, mode: str):
        self._progress_view_mode = mode
        self.btnProgCat.setChecked(mode == "categories")
        self.btnProgGen.setChecked(mode == "general")
        self.btnProgPlan.setChecked(mode == "plan")
        self.editPlanKw.setVisible(mode == "plan")
        idx = {"categories": 0, "general": 1, "plan": 2}.get(mode, 0)
        self.progStack.setCurrentIndex(idx)

    def _load_progress(self, *, force: bool = False):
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
        self._inflight_loads.add(load_key)

        gen = self._account_gen
        self.lblProgCredits.setText("培养方案页面较大，正在加载（预计约 5~10 秒）…")
        self._begin_busy("加载学业进度…")

        def _job():
            return cli.fetch_progress_bundle(user, pwd)

        def _done(res):
            self._inflight_loads.discard(load_key)
            if self._disposed or gen != self._account_gen:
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
                    store.save(user, "progress", res)
                self._apply_progress_data(res, from_cache=False)
            except RuntimeError:
                pass

        run_bg(_job, "jw_progress", _done)

    def _apply_progress_data(self, data: dict[str, Any], *, from_cache: bool):
        self._progress_data = data
        self._progress_from_cache = bool(from_cache)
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
            self._render_prog_courses(cats[0])
        else:
            self.tableProgCourses.setRowCount(0)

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
            self._render_gen_courses(gen_rows[0])
        else:
            self.tableProgGenCourses.setRowCount(0)

        self._render_plan_table()

    def _on_prog_cat_selected(self):
        cats = list((self._progress_data or {}).get("categories") or [])
        row = self.tableProgCats.currentRow()
        if 0 <= row < len(cats):
            self._render_prog_courses(cats[row])

    def _render_prog_courses(self, cat: dict[str, Any]):
        courses = list(cat.get("courses") or [])
        self.lblProgCatDetail.setText(f"{cat.get('name', '')} · 共 {len(courses)} 门课程")
        p = theme_palette()
        ok_brush = QBrush(QColor(str(p["success_fg"])))
        err_brush = QBrush(QColor(str(p["error_fg"])))
        self.tableProgCourses.setUpdatesEnabled(False)
        try:
            self.tableProgCourses.setRowCount(len(courses))
            for r, cr in enumerate(courses):
                st = str(cr.get("status") or "")
                vals = [
                    cr.get("code", ""),
                    cr.get("name", ""),
                    _fmt_credit(cr.get("credit", 0)),
                    " / ".join(x for x in (cr.get("nature", ""), cr.get("attr", "")) if x),
                    cr.get("term", ""),
                    st,
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (0, 2, 4, 5):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 5:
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

    def _render_gen_courses(self, row_obj: dict[str, Any]):
        def _status_rank(cr: dict[str, Any]) -> int:
            st = str(cr.get("status") or "")
            if "已完成" in st or "已修" in st or "通过" in st:
                return 0
            if "正修" in st or "在修" in st:
                return 1
            return 2

        courses = sorted(list(row_obj.get("courses") or []), key=_status_rank)
        p = theme_palette()
        ok_brush = QBrush(QColor(str(p["success_fg"])))
        warn_brush = QBrush(QColor(str(p["warning_fg"])))
        self.tableProgGenCourses.setUpdatesEnabled(False)
        try:
            self.tableProgGenCourses.setRowCount(len(courses))
            for r, cr in enumerate(courses):
                st = str(cr.get("status") or "")
                vals = [
                    cr.get("code", ""),
                    cr.get("name", ""),
                    cr.get("nature", ""),
                    _fmt_credit(cr.get("credit", 0)),
                    st,
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (0, 3, 4):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c == 4:
                        if "已完成" in st or "已修" in st or "通过" in st:
                            item.setForeground(ok_brush)
                        elif "正修" in st or "在修" in st:
                            item.setForeground(warn_brush)
                    self.tableProgGenCourses.setItem(r, c, item)
        finally:
            self.tableProgGenCourses.setUpdatesEnabled(True)

    def _render_plan_table(self):
        plan = list((self._progress_data or {}).get("plan") or [])
        kw = (self.editPlanKw.text() or "").strip().lower()
        if kw:
            plan = [
                p_it for p_it in plan
                if kw in f"{p_it.get('term', '')} {p_it.get('name', '')} {p_it.get('code', '')} {p_it.get('dept', '')}".lower()
            ]
        self.tablePlan.setUpdatesEnabled(False)
        try:
            self.tablePlan.setRowCount(len(plan))
            for r, it in enumerate(plan):
                vals = [
                    it.get("term", ""),
                    it.get("code", ""),
                    it.get("name", ""),
                    it.get("dept", ""),
                    it.get("credit", ""),
                    it.get("hours", ""),
                    it.get("assess", ""),
                    " / ".join(x for x in (it.get("nature", ""), it.get("attr", "")) if x),
                ]
                for c, txt in enumerate(vals):
                    item = QTableWidgetItem(str(txt))
                    if c in (0, 1, 4, 5, 6):
                        item.setTextAlignment(Qt.AlignCenter)
                    self.tablePlan.setItem(r, c, item)
        finally:
            self.tablePlan.setUpdatesEnabled(True)

    # =========================================================================
    # 宿主导航联动与生命周期
    # =========================================================================

    def _sync_plugin_summary(self):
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
        self._ensure_current_loaded(force=False)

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
        self._ensure_current_loaded(force=force)

    def on_activated(self):
        self._sync_account_header()
        self._ensure_current_loaded(force=False)

    def on_account_changed(self, is_active: bool = False, defer_load: bool = False):
        self._account_gen += 1
        self._inflight_loads.clear()
        self._busy_count = 0
        self.btnRefresh.setEnabled(True)
        self.progressBar.stop()
        self.progressBar.setVisible(False)
        self._sync_account_header()

        for dlg in list(self._detail_dlgs):
            try:
                dlg.close()
            except RuntimeError:
                pass
        self._detail_dlgs.clear()

        self._tt_data = None
        self._tt_loaded = False
        self._grades_data = None
        self._grades_loaded = False
        self._grades_filtered = []
        self._exams_data = None
        self._exams_loaded = False
        self._progress_data = None
        self._progress_loaded = False
        self._gen_display_rows = []

        self._clear_timetable_grid()
        self.tableNoSched.setRowCount(0)
        self.tableChanges.setRowCount(0)
        self.lblTtMeta.setText("")
        self.lblTtRemarks.setText("")
        self.btnTtExtras.setText("备注 / 无课表 / 调停课 (0)")

        self.tableGrades.setRowCount(0)
        self.tableLevelExams.setRowCount(0)
        self.lblGpaVal.setText("—")
        self.lblCreditsVal.setText("—")
        self.lblAvgScoreVal.setText("—")

        self.tableExams.setRowCount(0)
        self.lblExamCountdown.setText("暂无待考安排")
        self.lblExamNextDetail.setText("点击右上角刷新获取最新考场与座位号")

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
        if self._tt_data is not None:
            self._render_timetable_grid()
        if self._grades_data is not None:
            self._render_grades_view()
        if self._exams_data is not None:
            self._render_exams_table()
        if self._progress_data is not None:
            self._apply_progress_data(self._progress_data, from_cache=self._progress_from_cache)

    def dispose(self):
        self._disposed = True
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
