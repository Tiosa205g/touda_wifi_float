"""手动选课工作台标签页（会话复用 / 并行协同 / 学分限额 / 本地快筛 / 紧凑周课表冲突预览）。"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    Action,
    BodyLabel,
    CaptionLabel,
    CheckBox,
    ComboBox,
    FluentIcon as FIF,
    FlowLayout,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    RoundMenu,
    SegmentedWidget,
    SmoothScrollDelegate,
    StrongBodyLabel,
    TableWidget,
    isDarkTheme,
)

from plugin_sdk import configure_table_columns, install_row_hover
from src.touda import run_bg
from ui.components.frameless_dialog import FramelessDialog, _theme_colors, show_toast
from ui.components.settings_cards import ThemedCardWidget
from ui.theme import get_palette, parse_css_color

from .matcher import find_timetable_conflicts, map_general_category_to_szjylb, parse_sksj_slots
from .models import (
    BIG_PERIOD_PRESETS,
    CONCRETE_COURSE_TYPES,
    COURSE_TYPE_SHORT_LABELS,
    GrabTarget,
    PUBLIC_CATEGORIES,
    PUBLIC_CATEGORY_LABELS,
    WEEKDAY_LABELS,
)


def _m_apply_label_style(
    lbl: QLabel,
    color: str,
    *,
    pixel_size: Optional[int] = None,
    bold: Optional[bool] = None,
):
    c = parse_css_color(color, "#1a1f2c")
    if hasattr(lbl, "setTextColor"):
        try:
            lbl.setTextColor(c, c)
        except Exception:
            pass
    if pixel_size is not None or bold is not None:
        f = lbl.font()
        if pixel_size is not None:
            f.setPixelSize(int(pixel_size))
        if bold is not None:
            f.setBold(bool(bold))
        lbl.setFont(f)
    if not hasattr(lbl, "setTextColor"):
        parts = [f"color: {color};", "background: transparent;"]
        if pixel_size is not None:
            parts.append(f"font-size: {int(pixel_size)}px;")
        if bold is not None:
            parts.append(f"font-weight: {'600' if bold else 'normal'};")
        lbl.setStyleSheet(" ".join(parts))


def _m_toast(parent, content: str, *, kind: str = "info", title: str = "", duration: int = 3000):
    k = kind if kind in ("info", "success", "warning", "error") else "info"
    t = title or {"info": "提示", "success": "成功", "warning": "注意", "error": "错误"}.get(k, "提示")
    show_toast(k, t, str(content or ""), duration=duration, parent=parent)


def _m_setup_combo(combo: ComboBox):
    combo.setMinimumWidth(0)
    sp = combo.sizePolicy()
    sp.setHorizontalPolicy(QSizePolicy.Ignored)
    combo.setSizePolicy(sp)


def _single_line_text(text: str) -> str:
    """将多行文本折叠为单行展示，避免默认行高下纵向裁切（完整多行文本置于 ToolTip）。"""
    parts = [
        p.strip()
        for p in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if p.strip()
    ]
    return " / ".join(parts)


_DEPT_CODE_PREFIX_RE = re.compile(r"^(?:\[[^\]]+\]|\([^)]+\)|（[^）]+）|\d+[\s\-_.:、]+)\s*")


def _strip_dept_code_prefix(label: str) -> str:
    """剥离壳页开课单位下拉项可能带有的前导编码前缀（如 '[05]商学院' -> '商学院'）。"""
    s = str(label or "").strip()
    return _DEPT_CODE_PREFIX_RE.sub("", s).strip() or s


def _short_course_name(name: str, limit: int = 5) -> str:
    s = str(name or "").strip()
    if len(s) <= limit:
        return s
    return s[:limit] + "…"


def _row_tints() -> dict[str, tuple[QBrush, QBrush]]:
    p = get_palette()
    dark = bool(p.get("dark", isDarkTheme()))
    ok_fg = parse_css_color(p.get("success_fg"), "#15803d")
    err_fg = parse_css_color(p.get("error_fg"), "#b91c1c")
    acc_fg = parse_css_color(p.get("accent"), "#0284c7")

    def _tint(base: QColor, alpha: int) -> QColor:
        c = QColor(base)
        c.setAlpha(alpha)
        return c

    if dark:
        return {
            "enrolled": (QBrush(_tint(ok_fg, 68)), QBrush(ok_fg)),
            "conflict": (QBrush(_tint(err_fg, 72)), QBrush(err_fg)),
            "preview_free": (QBrush(_tint(ok_fg, 98)), QBrush(QColor("#dcfce7"))),
            "preview_conflict": (QBrush(_tint(err_fg, 108)), QBrush(QColor("#fee2e2"))),
            "slot_busy": (QBrush(_tint(acc_fg, 76)), QBrush(QColor("#f1f5f9"))),
        }
    return {
        "enrolled": (QBrush(_tint(ok_fg, 36)), QBrush(ok_fg)),
        "conflict": (QBrush(_tint(err_fg, 38)), QBrush(err_fg)),
        "preview_free": (QBrush(_tint(ok_fg, 62)), QBrush(QColor("#14532d"))),
        "preview_conflict": (QBrush(_tint(err_fg, 68)), QBrush(QColor("#7f1d1d"))),
        "slot_busy": (QBrush(_tint(acc_fg, 38)), QBrush(parse_css_color(p.get("text"), "#1a1f2c"))),
    }


def _slot_pairs(raw_time: str) -> set[tuple[int, int]]:
    pairs: set[tuple[int, int]] = set()
    for slot in parse_sksj_slots(raw_time):
        wd = int(slot.get("weekday") or 0)
        if 1 <= wd <= 7:
            for sec in slot.get("sections") or ():
                s = int(sec)
                if 1 <= s <= 13:
                    pairs.add((wd, s))
    return pairs


def _format_limit_pair(selected: str, limit: str) -> str:
    sel = str(selected or "0").strip() or "0"
    lim = str(limit or "").strip()
    if not lim or lim == "不控制":
        return f"{sel}/不限"
    return f"{sel}/{lim}"


def _load_catalog_enrichment_maps(plugin) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """读取共享课程库构建 (课程号->开课单位, 课程号->通选课类别, 单一开课单位列表)。"""
    try:
        from .ui_dialog import _load_local_course_catalog_map

        cat_map = _load_local_course_catalog_map(plugin)
    except Exception:
        cat_map = {}

    dept_by_code: dict[str, str] = {}
    pcat_by_code: dict[str, str] = {}
    dept_set: set[str] = set()
    for code, rec in (cat_map or {}).items():
        if not isinstance(rec, dict):
            continue
        ck = str(code or rec.get("code") or "").strip().upper()
        dept = str(rec.get("dept") or "").strip()
        gcat = str(rec.get("general_cat") or "").strip()
        if ck and dept:
            dept_by_code[ck] = dept
        if ck and gcat:
            pcat_by_code[ck] = gcat
        if dept and "," not in dept and "，" not in dept and dept != "校外课程":
            dept_set.add(dept)
    return dept_by_code, pcat_by_code, sorted(dept_set)


def _short_public_category_tag(name: str) -> str:
    s = str(name or "").strip()
    if not s:
        return ""
    cleaned = (
        s.replace("（劳动）课程", "")
        .replace("选修课", "")
        .replace("课程", "")
        .replace("课", "")
        .strip()
    )
    return (cleaned or s)[:4]


class CompactTimetablePreviewWidget(QWidget):
    """右侧可折叠紧凑周课表实时预览（周一–周日 × 1–13 节，支持绿空闲/红冲突高亮）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet("background: transparent;")
        self._enrolled_records: list[dict[str, Any]] = []
        self._enrolled_grid: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self._preview_cand: Optional[dict[str, Any]] = None
        self._last_conflicts: list[dict[str, Any]] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 0, 0, 0)
        lay.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(6)
        self.lblTitle = StrongBodyLabel("周课表预览", self)
        hdr_row.addWidget(self.lblTitle)
        hdr_row.addStretch(1)
        self.lblLegend = CaptionLabel("蓝=已选 · 绿=空闲 · 红=冲突", self)
        hdr_row.addWidget(self.lblLegend)
        lay.addLayout(hdr_row)

        self.lblPreviewStatus = CaptionLabel("选中任意教学班可实时预览上课节次与冲突", self)
        self.lblPreviewStatus.setWordWrap(True)
        lay.addWidget(self.lblPreviewStatus)

        self.table = QTableWidget(13, 7, self)
        self.table.setHorizontalHeaderLabels(["一", "二", "三", "四", "五", "六", "日"])
        self.table.setVerticalHeaderLabels([str(i) for i in range(1, 14)])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.NoFocus)
        h_hdr = self.table.horizontalHeader()
        h_hdr.setMinimumSectionSize(28)
        for c in range(7):
            h_hdr.setSectionResizeMode(c, QHeaderView.Stretch)
        v_hdr = self.table.verticalHeader()
        v_hdr.setFixedWidth(24)
        v_hdr.setDefaultSectionSize(26)
        v_hdr.setMinimumSectionSize(22)
        v_hdr.setSectionResizeMode(QHeaderView.Fixed)
        self.table.setMinimumWidth(230)
        self._scroll_delegate = SmoothScrollDelegate(self.table)
        lay.addWidget(self.table, 1)

        self.refresh_theme()
        self._render_grid()

    def refresh_theme(self):
        p = get_palette()
        text_c = str(p["text"])
        sec_c = str(p["subtext"])
        bg_c = str(p["table_bg"])
        grid_c = str(p["table_grid"])
        border_c = str(p["dialog_border"])
        hdr_bg = str(p["table_header_bg"])
        hdr_fg = str(p["table_header_fg"])
        _m_apply_label_style(self.lblTitle, text_c, pixel_size=13)
        _m_apply_label_style(self.lblLegend, sec_c)
        self.table.setStyleSheet(
            f"QTableWidget {{ background: {bg_c}; color: {text_c}; gridline-color: {grid_c}; border: 1px solid {border_c}; border-radius: 6px; font-size: 10px; }}"
            f"QHeaderView::section {{ background: {hdr_bg}; color: {hdr_fg}; border: none; border-bottom: 1px solid {grid_c}; border-right: 1px solid {grid_c}; padding: 2px; font-size: 10px; font-weight: 600; }}"
            f"QTableCornerButton::section {{ background: {hdr_bg}; border: none; border-bottom: 1px solid {grid_c}; border-right: 1px solid {grid_c}; }}"
        )
        self._render_grid()

    def set_enrolled_courses(self, records: list[dict[str, Any]]):
        self._enrolled_records = [dict(r) for r in (records or ()) if isinstance(r, dict)]
        grid: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for rec in self._enrolled_records:
            raw_t = str(rec.get("raw_time") or rec.get("time_text") or "")
            for pair in _slot_pairs(raw_t):
                grid.setdefault(pair, []).append(rec)
        self._enrolled_grid = grid
        self._render_grid()

    def set_preview_candidate(self, cand: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
        self._preview_cand = dict(cand) if isinstance(cand, dict) else None
        self._render_grid()
        return list(self._last_conflicts)

    def _render_grid(self):
        _, _text_c, sec_c, _ = _theme_colors()
        tints = _row_tints()
        cand = self._preview_cand
        cand_pairs: set[tuple[int, int]] = set()
        conflicts: list[dict[str, Any]] = []
        cand_lid = str((cand or {}).get("lesson_id") or "").strip()

        if cand is not None:
            raw_t = str(cand.get("raw_time") or cand.get("time_text") or "")
            cand_pairs = _slot_pairs(raw_t)
            # 预览已选课程自身时不把自己算成冲突
            other_enrolled = [
                r for r in self._enrolled_records
                if not (cand_lid and str(r.get("lesson_id") or "").strip() == cand_lid)
            ]
            conflicts = find_timetable_conflicts(other_enrolled, raw_t)
        self._last_conflicts = conflicts

        # 更新预览提示文案
        if cand is None:
            self.lblPreviewStatus.setText(f"已选 {len(self._enrolled_records)} 门 · 选中候选班实时高亮冲突")
            _m_apply_label_style(self.lblPreviewStatus, sec_c, bold=False)
        elif not cand_pairs:
            self.lblPreviewStatus.setText(f"预览：{cand.get('name', '')}（暂无具体排课节次）")
            _m_apply_label_style(self.lblPreviewStatus, sec_c, bold=False)
        elif conflicts:
            p = get_palette()
            first_c = conflicts[0]
            slot_txt = "、".join(first_c.get("overlap_slots") or ())
            extra = f" 等{len(conflicts)}门" if len(conflicts) > 1 else ""
            self.lblPreviewStatus.setText(
                f"⚠ 与已选「{first_c.get('name', '')}」{extra}在 {slot_txt} 冲突"
            )
            _m_apply_label_style(self.lblPreviewStatus, str(p["error_fg"]), bold=True)
        else:
            p = get_palette()
            self.lblPreviewStatus.setText(f"✓ 预览：{cand.get('name', '')}（无时间冲突）")
            _m_apply_label_style(self.lblPreviewStatus, str(p["success_fg"]), bold=True)

        self.table.setUpdatesEnabled(False)
        try:
            for row in range(13):
                sec = row + 1
                for col in range(7):
                    wd = col + 1
                    pair = (wd, sec)
                    busy_recs = [
                        r for r in (self._enrolled_grid.get(pair) or ())
                        if not (cand_lid and str(r.get("lesson_id") or "").strip() == cand_lid)
                    ]
                    in_preview = pair in cand_pairs
                    txt = ""
                    tips: list[str] = []
                    bg: Optional[QBrush] = None
                    fg: Optional[QBrush] = None

                    if in_preview and busy_recs:
                        bg, fg = tints["preview_conflict"]
                        txt = f"⚠{_short_course_name(str(cand.get('name') or ''), 3)}"
                        tips.append(f"【冲突预览】{cand.get('name', '')} ({cand.get('teacher', '')})")
                        for r in busy_recs:
                            tips.append(f"【已选】{r.get('name', '')} ({r.get('teacher', '')}) {r.get('location', '')}")
                    elif in_preview:
                        bg, fg = tints["preview_free"]
                        txt = _short_course_name(str(cand.get("name") or ""), 4)
                        tips.append(f"【预览空闲】{cand.get('name', '')} ({cand.get('teacher', '')}) {cand.get('location', '')}")
                    elif busy_recs:
                        bg, fg = tints["slot_busy"]
                        txt = _short_course_name(str(busy_recs[0].get("name") or ""), 4)
                        if len(busy_recs) > 1:
                            txt += f"+{len(busy_recs) - 1}"
                        for r in busy_recs:
                            tips.append(f"{r.get('name', '')} ({r.get('teacher', '')}) · {r.get('location', '')}")
                    elif cand_lid and any(
                        str(r.get("lesson_id") or "").strip() == cand_lid
                        for r in (self._enrolled_grid.get(pair) or ())
                    ):
                        bg, fg = tints["enrolled"]
                        txt = _short_course_name(str(cand.get("name") or ""), 4)
                        tips.append(f"【已选中】{cand.get('name', '')} ({cand.get('teacher', '')})")

                    it = QTableWidgetItem(txt)
                    it.setTextAlignment(Qt.AlignCenter)
                    if bg is not None:
                        it.setBackground(bg)
                    if fg is not None:
                        it.setForeground(fg)
                    if tips:
                        it.setToolTip("\n".join(tips))
                    self.table.setItem(row, col, it)
        finally:
            self.table.setUpdatesEnabled(True)


class ManualSelectTabWidget(QWidget):
    """仿教务网页选课中心的「手动选课」标签页（支持与自动抢课并行协同）。"""

    _PAGE_SIZE = 50

    def __init__(
        self,
        plugin,
        *,
        on_targets_changed: Optional[Callable[[], None]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.plugin = plugin
        self._on_targets_changed = on_targets_changed
        self._disposed = False
        self._initial_loaded = False
        self._mode = "inplan"
        self._raw_results: list[dict[str, Any]] = []
        self._displayed_rows: list[dict[str, Any]] = []
        self._selected_courses: list[dict[str, Any]] = []
        self._selected_by_lid: dict[str, dict[str, Any]] = {}
        self._credit_limits: dict[str, Any] = {}
        self._round_info: dict[str, Any] = {}
        self._lottery_mode = False
        self._page_start = 0
        self._page_total = 0
        self._is_paged = False
        self._search_seq = 0
        self._timetable_visible = True
        self._kkdw_options: list[dict[str, str]] = []
        self._kkdw_options_by_type: dict[str, list[dict[str, str]]] = {}
        self._public_cat_options: list[dict[str, str]] = []
        self._catalog_enriched_loaded = False
        self._dept_by_code: dict[str, str] = {}
        self._pcat_by_code: dict[str, str] = {}
        self._fallback_depts: list[str] = []
        self._last_query_mode = ""
        self._last_query_dept = ""
        self._last_query_pcat = 0
        self._local_filter_notice = ""
        self._table_layout_mode = ""
        self._theme_hdrs: list[QLabel] = []
        self._theme_secs: list[QLabel] = []

        self.setStyleSheet("background: transparent;")
        self._build_ui()
        self._populate_department_combo()
        self._populate_public_cat_combo()
        self._update_mode_ui()
        self.refresh_theme()

    def _build_ui(self):
        _, text_c, sec_c, _ = _theme_colors()
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # ── 顶部学分/门数限额摘要条 ──
        self.summaryCard = ThemedCardWidget(self)
        sl = QHBoxLayout(self.summaryCard)
        sl.setContentsMargins(12, 8, 12, 8)
        sl.setSpacing(8)
        self.lblCreditSummary = BodyLabel("尚未加载选课中心（首次切换到本页将自动同步）", self.summaryCard)
        self.lblCreditSummary.setWordWrap(True)
        self.btnToggleLimits = PushButton(FIF.INFO, "限额明细", self.summaryCard)
        self.btnToggleLimits.clicked.connect(self._toggle_limits_panel)
        self.btnRefreshWorkspace = PushButton(FIF.SYNC, "刷新已选", self.summaryCard)
        self.btnRefreshWorkspace.clicked.connect(lambda: self.refresh_workspace(force_round=True))
        self.btnToggleTimetable = PushButton(FIF.CALENDAR, "隐藏课表", self.summaryCard)
        self.btnToggleTimetable.clicked.connect(self._toggle_timetable)
        sl.addWidget(self.lblCreditSummary, 1)
        sl.addWidget(self.btnToggleLimits)
        sl.addWidget(self.btnRefreshWorkspace)
        sl.addWidget(self.btnToggleTimetable)
        root.addWidget(self.summaryCard)

        # ── 可展开限额明细卡 ──
        self.limitsDetailCard = ThemedCardWidget(self)
        ldl = QVBoxLayout(self.limitsDetailCard)
        ldl.setContentsMargins(12, 8, 12, 8)
        ldl.setSpacing(4)
        self.lblLimitsDetail = CaptionLabel("暂无限额明细", self.limitsDetailCard)
        self.lblLimitsDetail.setWordWrap(True)
        self._theme_secs.append(self.lblLimitsDetail)
        ldl.addWidget(self.lblLimitsDetail)
        self.limitsDetailCard.setVisible(False)
        root.addWidget(self.limitsDetailCard)

        # ── 主体左右可调分栏 ──
        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)

        left_pane = QWidget(self.splitter)
        left_pane.setStyleSheet("background: transparent;")
        ll = QVBoxLayout(left_pane)
        ll.setContentsMargins(0, 0, 4, 0)
        ll.setSpacing(6)

        self.pivotMode = SegmentedWidget(left_pane)
        self.pivotMode.addItem("inplan", "本学期计划", onClick=lambda: self._switch_mode("inplan"))
        self.pivotMode.addItem("public", "公选课", onClick=lambda: self._switch_mode("public"))
        self.pivotMode.addItem("knj", "跨年级", onClick=lambda: self._switch_mode("knj"))
        self.pivotMode.addItem("faw", "跨专业", onClick=lambda: self._switch_mode("faw"))
        self.pivotMode.addItem("all", "全部类型", onClick=lambda: self._switch_mode("all"))
        self.pivotMode.addItem("selected", "已选课程 (0)", onClick=lambda: self._switch_mode("selected"))
        ll.addWidget(self.pivotMode)

        # 搜索行
        self.searchRowWrap = QWidget(left_pane)
        self.searchRowWrap.setStyleSheet("background: transparent;")
        srl = QVBoxLayout(self.searchRowWrap)
        srl.setContentsMargins(0, 0, 0, 0)
        srl.setSpacing(6)

        sr_top = QHBoxLayout()
        sr_top.setSpacing(6)
        self.editKeyword = LineEdit(self.searchRowWrap)
        self.editKeyword.setPlaceholderText("课程编号或名称关键词（留空可按开课单位浏览）")
        self.editKeyword.setClearButtonEnabled(True)
        self.editKeyword.returnPressed.connect(lambda: self._on_search(reset_page=True))
        self.editTeacher = LineEdit(self.searchRowWrap)
        self.editTeacher.setPlaceholderText("教师（可选）")
        self.editTeacher.setClearButtonEnabled(True)
        self.editTeacher.setMaximumWidth(120)
        self.editTeacher.returnPressed.connect(lambda: self._on_search(reset_page=True))
        self.btnSearch = PrimaryPushButton(FIF.SEARCH, "查询", self.searchRowWrap)
        self.btnSearch.clicked.connect(lambda: self._on_search(reset_page=True))
        sr_top.addWidget(self.editKeyword, 1)
        sr_top.addWidget(self.editTeacher)
        sr_top.addWidget(self.btnSearch)
        srl.addLayout(sr_top)

        # 服务端过滤 + 本地即时快筛条
        filter_wrap = QWidget(self.searchRowWrap)
        filter_wrap.setStyleSheet("background: transparent;")
        fflow = FlowLayout(filter_wrap, needAni=False)
        fflow.setContentsMargins(0, 0, 0, 0)
        fflow.setHorizontalSpacing(8)
        fflow.setVerticalSpacing(4)
        self._filter_flow = fflow

        self._primaryFilterWrap = QWidget(filter_wrap)
        self._primaryFilterWrap.setStyleSheet("background: transparent;")
        pf_lay = QHBoxLayout(self._primaryFilterWrap)
        pf_lay.setContentsMargins(0, 0, 0, 0)
        pf_lay.setSpacing(0)

        self.cmbDepartment = ComboBox(self._primaryFilterWrap)
        self.cmbDepartment.addItem("全部开课单位", userData="")
        self.cmbDepartment.setMinimumWidth(128)
        self.cmbDepartment.setMaximumWidth(188)
        self.cmbDepartment.setToolTip("按开课单位筛选（查询时提交强智 kkdw，结果加载后可本地即时筛选）")
        self.cmbDepartment.currentIndexChanged.connect(self._apply_local_filters)

        self.cmbPublicCat = ComboBox(self._primaryFilterWrap)
        for val, label in PUBLIC_CATEGORIES:
            self.cmbPublicCat.addItem(label, userData=val)
        self.cmbPublicCat.setMinimumWidth(128)
        self.cmbPublicCat.setMaximumWidth(176)
        self.cmbPublicCat.setToolTip("公选课通选课类别筛选（查询时提交强智 szjylb，结果加载后可本地即时筛选）")
        self.cmbPublicCat.currentIndexChanged.connect(self._apply_local_filters)

        pf_lay.addWidget(self.cmbDepartment)
        pf_lay.addWidget(self.cmbPublicCat)

        self.chkFilterFull = CheckBox("请求滤满", filter_wrap)
        self.chkFilterConflict = CheckBox("请求滤冲突", filter_wrap)
        self.chkFilterRestricted = CheckBox("请求滤限选", filter_wrap)

        self.cmbLocalWeekday = ComboBox(filter_wrap)
        self.cmbLocalWeekday.addItem("全部星期", userData=0)
        for w in range(1, 8):
            self.cmbLocalWeekday.addItem(WEEKDAY_LABELS[w], userData=w)
        self.cmbLocalWeekday.setMinimumWidth(92)
        self.cmbLocalWeekday.currentIndexChanged.connect(self._apply_local_filters)

        self.cmbLocalSection = ComboBox(filter_wrap)
        self.cmbLocalSection.addItem("全部节次", userData=(0, 0))
        for lo, hi, lbl in BIG_PERIOD_PRESETS:
            self.cmbLocalSection.addItem(lbl, userData=(lo, hi))
        self.cmbLocalSection.setMinimumWidth(116)
        self.cmbLocalSection.currentIndexChanged.connect(self._apply_local_filters)

        self.chkLocalHideConflict = CheckBox("隐藏冲突", filter_wrap)
        self.chkLocalHideConflict.toggled.connect(self._apply_local_filters)
        self.chkLocalOnlyFree = CheckBox("仅看有余量", filter_wrap)
        self.chkLocalOnlyFree.toggled.connect(self._apply_local_filters)
        self.lblLocalCount = CaptionLabel("", filter_wrap)
        self._theme_secs.append(self.lblLocalCount)

        for w_item in (
            self._primaryFilterWrap,
            self.chkFilterFull,
            self.chkFilterConflict,
            self.chkFilterRestricted,
            self.cmbLocalWeekday,
            self.cmbLocalSection,
            self.chkLocalHideConflict,
            self.chkLocalOnlyFree,
            self.lblLocalCount,
        ):
            fflow.addWidget(w_item)
        srl.addWidget(filter_wrap)
        ll.addWidget(self.searchRowWrap)

        # 单类型 0 结果时的跨类型检索提示条
        self.emptyFallbackWrap = QWidget(left_pane)
        self.emptyFallbackWrap.setStyleSheet("background: transparent;")
        efl = QHBoxLayout(self.emptyFallbackWrap)
        efl.setContentsMargins(2, 0, 2, 0)
        efl.setSpacing(8)
        self.lblEmptyFallback = CaptionLabel("当前选课类型未查到相关课程", self.emptyFallbackWrap)
        self._theme_secs.append(self.lblEmptyFallback)
        self.btnCrossTypeSearch = PushButton(FIF.SEARCH, "跨全部类型检索", self.emptyFallbackWrap)
        self.btnCrossTypeSearch.clicked.connect(self._on_cross_type_search)
        efl.addWidget(self.lblEmptyFallback)
        efl.addWidget(self.btnCrossTypeSearch)
        efl.addStretch(1)
        self.emptyFallbackWrap.setVisible(False)
        ll.addWidget(self.emptyFallbackWrap)

        # 结果/已选大表
        self.tableResults = TableWidget(left_pane)
        self.tableResults.setColumnCount(7)
        self.tableResults.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableResults.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableResults.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tableResults.verticalHeader().setVisible(False)
        self.tableResults.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tableResults.customContextMenuRequested.connect(self._on_table_context_menu)
        self.tableResults.itemSelectionChanged.connect(self._on_selection_changed)
        self._apply_table_layout("search")
        install_row_hover(self.tableResults)
        ll.addWidget(self.tableResults, 1)

        # 底部翻页与操作栏
        bot_row = QHBoxLayout()
        bot_row.setSpacing(6)
        self.btnPrevPage = PushButton("上一页", left_pane)
        self.btnPrevPage.clicked.connect(lambda: self._on_turn_page(-1))
        self.lblPageInfo = CaptionLabel("", left_pane)
        self._theme_secs.append(self.lblPageInfo)
        self.btnNextPage = PushButton("下一页", left_pane)
        self.btnNextPage.clicked.connect(lambda: self._on_turn_page(1))
        bot_row.addWidget(self.btnPrevPage)
        bot_row.addWidget(self.lblPageInfo)
        bot_row.addWidget(self.btnNextPage)
        bot_row.addStretch(1)

        self.btnEnroll = PrimaryPushButton(FIF.ADD, "立即选课", left_pane)
        self.btnEnroll.clicked.connect(self._on_enroll_clicked)
        self.btnDrop = PushButton(FIF.DELETE, "退选课程", left_pane)
        self.btnDrop.clicked.connect(self._on_drop_clicked)
        self.btnAddTarget = PushButton(FIF.EDUCATION, "加入抢课", left_pane)
        self.btnAddTarget.clicked.connect(self._on_add_target_edit)
        bot_row.addWidget(self.btnEnroll)
        bot_row.addWidget(self.btnDrop)
        bot_row.addWidget(self.btnAddTarget)
        ll.addLayout(bot_row)

        self.splitter.addWidget(left_pane)

        # 右侧紧凑周课表预览
        self.timetablePreview = CompactTimetablePreviewWidget(self.splitter)
        self.splitter.addWidget(self.timetablePreview)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        self.splitter.setSizes([580, 310])
        root.addWidget(self.splitter, 1)

        self.pivotMode.setCurrentItem("inplan")

    def refresh_theme(self):
        p = get_palette()
        text_c = str(p["text"])
        sec_c = str(p["subtext"])
        for cw in (self.summaryCard, self.limitsDetailCard):
            try:
                cw.update()
            except RuntimeError:
                pass
        try:
            _m_apply_label_style(self.lblCreditSummary, text_c)
        except RuntimeError:
            pass
        self.splitter.setStyleSheet(
            f"QSplitter {{ background: transparent; }}"
            f"QSplitter::handle {{ background: {p['divider']}; width: 2px; margin: 6px 2px; border-radius: 1px; }}"
            f"QSplitter::handle:hover {{ background: {p['accent']}; }}"
        )
        for hdr in self._theme_hdrs:
            try:
                _m_apply_label_style(hdr, text_c, pixel_size=13)
            except RuntimeError:
                pass
        for lbl in self._theme_secs:
            try:
                _m_apply_label_style(lbl, sec_c)
            except RuntimeError:
                pass
        self.timetablePreview.refresh_theme()
        self._render_table()

    def dispose(self):
        self._disposed = True

    def ensure_initial_loaded(self):
        if self._initial_loaded or self._disposed:
            return
        self._initial_loaded = True
        self.refresh_workspace(force_round=False)

    def _switch_mode(self, mode: str):
        self._mode = mode if mode in (*CONCRETE_COURSE_TYPES, "all", "selected") else "inplan"
        self.pivotMode.setCurrentItem(self._mode)
        self._update_mode_ui()
        if self._mode == "selected":
            self._render_table()
        elif self._mode == "public" and not self._raw_results and not self.editKeyword.text().strip():
            # 切到公选课时无须关键词也可先浏览全部，不强行发包以免打扰，交由用户点查询
            self._render_table()
        else:
            self._render_table()

    def _ensure_catalog_enrichment(self):
        if self._catalog_enriched_loaded:
            return
        self._catalog_enriched_loaded = True
        self._dept_by_code, self._pcat_by_code, self._fallback_depts = _load_catalog_enrichment_maps(self.plugin)

    def _update_shell_filter_options(self, res: dict[str, Any]):
        if not isinstance(res, dict):
            return
        changed = False
        if "kkdw_options" in res and isinstance(res.get("kkdw_options"), list):
            self._kkdw_options = [
                {"value": str(it.get("value") or "").strip(), "label": str(it.get("label") or "").strip()}
                for it in res["kkdw_options"]
                if isinstance(it, dict) and str(it.get("value") or "").strip() and str(it.get("label") or "").strip()
            ]
            changed = True
        if "kkdw_options_by_type" in res and isinstance(res.get("kkdw_options_by_type"), dict):
            by_t: dict[str, list[dict[str, str]]] = {}
            for k, vl in res["kkdw_options_by_type"].items():
                if not isinstance(vl, list):
                    continue
                by_t[str(k)] = [
                    {"value": str(it.get("value") or "").strip(), "label": str(it.get("label") or "").strip()}
                    for it in vl
                    if isinstance(it, dict) and str(it.get("value") or "").strip() and str(it.get("label") or "").strip()
                ]
            self._kkdw_options_by_type = by_t
            changed = True
        if "public_cat_options" in res and isinstance(res.get("public_cat_options"), list):
            self._public_cat_options = [
                {"value": str(it.get("value") or "").strip(), "label": str(it.get("label") or "").strip()}
                for it in res["public_cat_options"]
                if isinstance(it, dict) and str(it.get("value") or "").strip() and str(it.get("label") or "").strip()
            ]
            changed = True
        if changed:
            self._populate_department_combo()
            self._populate_public_cat_combo()

    def _populate_department_combo(self):
        self._ensure_catalog_enrichment()
        prev_val = str(self.cmbDepartment.currentData() or "").strip()
        prev_lbl = "" if not prev_val else self.cmbDepartment.currentText().strip()

        source_opts: list[dict[str, str]] = []
        if self._mode in CONCRETE_COURSE_TYPES and self._mode != "public" and self._kkdw_options_by_type.get(self._mode):
            source_opts = self._kkdw_options_by_type[self._mode]
        elif self._kkdw_options:
            source_opts = self._kkdw_options
        elif self._fallback_depts:
            source_opts = [{"value": d, "label": d} for d in self._fallback_depts]

        self.cmbDepartment.blockSignals(True)
        try:
            self.cmbDepartment.clear()
            self.cmbDepartment.addItem("全部开课单位", userData="")
            seen: set[str] = set()
            restore_idx = 0
            for opt in source_opts:
                val = str(opt.get("value") or "").strip()
                lbl = str(opt.get("label") or "").strip()
                if not val or not lbl or val in seen:
                    continue
                seen.add(val)
                self.cmbDepartment.addItem(lbl, userData=val)
                idx = self.cmbDepartment.count() - 1
                if prev_val and val == prev_val:
                    restore_idx = idx
                elif restore_idx == 0 and prev_lbl and lbl == prev_lbl:
                    restore_idx = idx
            self.cmbDepartment.setCurrentIndex(restore_idx)
        finally:
            self.cmbDepartment.blockSignals(False)

    def _populate_public_cat_combo(self):
        prev_val = int(self.cmbPublicCat.currentData() or 0)
        parsed_opts: list[tuple[int, str]] = []
        seen_ids: set[int] = set()
        for opt in self._public_cat_options:
            val_s = str(opt.get("value") or "").strip()
            lbl = str(opt.get("label") or "").strip()
            if not lbl:
                continue
            cat_id = int(val_s) if val_s.isdigit() and 1 <= int(val_s) <= 7 else map_general_category_to_szjylb(lbl)
            if 1 <= cat_id <= 7 and cat_id not in seen_ids:
                seen_ids.add(cat_id)
                parsed_opts.append((cat_id, lbl))
        if not parsed_opts:
            parsed_opts = list(PUBLIC_CATEGORIES[1:])

        self.cmbPublicCat.blockSignals(True)
        try:
            self.cmbPublicCat.clear()
            self.cmbPublicCat.addItem(PUBLIC_CATEGORIES[0][1], userData=0)
            restore_idx = 0
            for cat_id, lbl in parsed_opts:
                self.cmbPublicCat.addItem(lbl, userData=cat_id)
                if cat_id == prev_val:
                    restore_idx = self.cmbPublicCat.count() - 1
            self.cmbPublicCat.setCurrentIndex(restore_idx)
        finally:
            self.cmbPublicCat.blockSignals(False)

    def _enrich_candidates(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        self._ensure_catalog_enrichment()
        enriched: list[dict[str, Any]] = []
        for raw in items:
            c = dict(raw)
            code = str(c.get("code") or "").strip().upper()
            if not str(c.get("department") or "").strip() and code in self._dept_by_code:
                c["department"] = self._dept_by_code[code]
            if str(c.get("course_type") or "").strip().lower() == "public":
                pcat_id = int(c.get("public_category") or 0)
                pcat_name = str(c.get("public_category_name") or "").strip()
                if not pcat_name and code in self._pcat_by_code:
                    pcat_name = self._pcat_by_code[code]
                    c["public_category_name"] = pcat_name
                if pcat_id <= 0 and pcat_name:
                    pcat_id = map_general_category_to_szjylb(pcat_name)
                    if pcat_id > 0:
                        c["public_category"] = pcat_id
                elif pcat_id > 0 and not pcat_name:
                    c["public_category_name"] = PUBLIC_CATEGORY_LABELS.get(pcat_id, "")
            enriched.append(c)
        return enriched

    def _apply_table_layout(self, mode_key: str):
        if self._table_layout_mode == mode_key:
            return
        self._table_layout_mode = mode_key
        if mode_key == "selected":
            self.tableResults.setHorizontalHeaderLabels(
                ["课程编号", "课程名称", "学分", "教师", "上课时间", "上课地点", "选课状态"]
            )
            configure_table_columns(
                self.tableResults,
                1,
                {0: 84, 2: 50, 3: 74, 4: 128, 5: 108, 6: 76},
                primary_min_width=136,
            )
        else:
            self.tableResults.setHorizontalHeaderLabels(
                ["课程编号", "课程名称", "教师", "上课时间", "开课单位/地点", "已选/余量", "状态/冲突"]
            )
            configure_table_columns(
                self.tableResults,
                1,
                {0: 84, 2: 72, 3: 122, 4: 106, 5: 72, 6: 84},
                primary_min_width=136,
            )

    def _update_mode_ui(self):
        is_sel = self._mode == "selected"
        is_pub = self._mode == "public"
        self.searchRowWrap.setVisible(not is_sel)
        self._primaryFilterWrap.setVisible(not is_sel)
        self.cmbDepartment.setVisible(not is_sel and not is_pub)
        self.cmbPublicCat.setVisible(is_pub)
        self.emptyFallbackWrap.setVisible(False)
        self.btnEnroll.setVisible(not is_sel)
        self.btnAddTarget.setVisible(not is_sel)
        self.btnPrevPage.setVisible(not is_sel and self._is_paged)
        self.btnNextPage.setVisible(not is_sel and self._is_paged)
        self.lblPageInfo.setVisible(not is_sel and bool(self._page_total))
        if not is_sel:
            if is_pub:
                self.editKeyword.setPlaceholderText("课程编号或名称关键词（留空可按通选课类别浏览）")
            else:
                self.editKeyword.setPlaceholderText("课程编号或名称关键词（留空可按开课单位浏览）")
                self._populate_department_combo()
        if hasattr(self, "_filter_flow"):
            self._filter_flow.invalidate()

        self._apply_table_layout("selected" if is_sel else "search")

    def _toggle_limits_panel(self):
        self.limitsDetailCard.setVisible(not self.limitsDetailCard.isVisible())

    def _toggle_timetable(self):
        self._timetable_visible = not self._timetable_visible
        self.timetablePreview.setVisible(self._timetable_visible)
        self.btnToggleTimetable.setText("隐藏课表" if self._timetable_visible else "显示课表")

    def _update_selected_tab_label(self):
        label = f"已选课程 ({len(self._selected_courses)})"
        try:
            items = getattr(self.pivotMode, "items", None)
            if isinstance(items, dict) and "selected" in items:
                items["selected"].setText(label)
        except Exception:
            pass

    def _update_credit_summary(self, status_override: str = ""):
        if status_override:
            self.lblCreditSummary.setText(status_override)
            return
        parts: list[str] = []
        rname = str(self._round_info.get("name") or "").strip()
        if rname:
            parts.append(rname)
        if self._lottery_mode:
            parts.append("抽签模式")
        lim = self._credit_limits or {}
        if lim.get("selected_credits") or lim.get("max_credits"):
            parts.append(f"已选 {_format_limit_pair(lim.get('selected_credits', '0'), lim.get('max_credits', ''))} 学分")
        if lim.get("public_selected_count") or lim.get("public_max_count"):
            parts.append(f"公选 {_format_limit_pair(lim.get('public_selected_count', '0'), lim.get('public_max_count', ''))} 门")
        parts.append(f"已选 {len(self._selected_courses)} 门")
        self.lblCreditSummary.setText(" · ".join(parts) if parts else "已连接选课中心")

        # 限额明细文本
        detail_lines: list[str] = []
        s_items = lim.get("summary_items") or []
        if s_items:
            brief = [
                f"{it['label']} {_format_limit_pair(it['credit_selected'], it['credit_limit'])}学分/{_format_limit_pair(it['count_selected'], it['count_limit'])}门"
                for it in s_items
                if it.get("label")
            ]
            detail_lines.append("分类限额：" + " ｜ ".join(brief))
        p_cats = lim.get("public_categories") or []
        if p_cats:
            pbrief = [
                f"{it['label']} {_format_limit_pair(it['count_selected'], it['count_limit'])}门"
                for it in p_cats
                if it.get("label")
            ]
            detail_lines.append("公选类别：" + " ｜ ".join(pbrief))
        self.lblLimitsDetail.setText("\n".join(detail_lines) if detail_lines else "暂未获取到限额控制明细")

    def refresh_workspace(self, *, force_round: bool = False):
        user, pwd = self.plugin.resolve_credentials()
        if not user or not pwd:
            self._update_credit_summary("未配置可用的教务账号或密码")
            return
        self.btnRefreshWorkspace.setEnabled(False)
        self._update_credit_summary("正在同步当轮已选课程与学分限额…")
        rk = self.plugin.settings.round_keyword

        def _job():
            return self.plugin.engine.manual_load_workspace(
                user, pwd, rk, force_refresh_round=force_round,
            )

        def _done(res):
            if self._disposed:
                return
            try:
                self.btnRefreshWorkspace.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(res, Exception) or not isinstance(res, dict) or not res.get("ok"):
                err = str(res) if isinstance(res, Exception) else str((res or {}).get("message") or "加载失败")
                self._update_credit_summary(err)
                return
            self._round_info = dict(res.get("round") or {})
            self._lottery_mode = bool(res.get("lottery_mode", False))
            self._credit_limits = dict(res.get("credit_limits") or {})
            self._update_shell_filter_options(res)
            self._selected_courses = [dict(r) for r in (res.get("selected_courses") or ()) if isinstance(r, dict)]
            self._selected_by_lid = {
                str(r.get("lesson_id") or "").strip(): r
                for r in self._selected_courses
                if str(r.get("lesson_id") or "").strip()
            }
            self.timetablePreview.set_enrolled_courses(self._selected_courses)
            self._update_selected_tab_label()
            self._update_credit_summary()
            self._render_table()

        run_bg(_job, "course_grabber_manual_workspace", _done, log_level=None)

    def _on_cross_type_search(self):
        self._switch_mode("all")
        self._on_search(reset_page=True)

    def _on_turn_page(self, delta: int):
        if not self._is_paged:
            return
        new_start = self._page_start + delta * self._PAGE_SIZE
        if new_start < 0 or new_start >= self._page_total:
            return
        self._page_start = new_start
        self._on_search(reset_page=False)

    def _on_search(self, *, reset_page: bool = True):
        if self._mode == "selected":
            self.refresh_workspace(force_round=False)
            return
        user, pwd = self.plugin.resolve_credentials()
        if not user or not pwd:
            _m_toast(self, "未配置可用的教务账号或密码", kind="warning")
            return
        if reset_page:
            self._page_start = 0

        ctype = self._mode
        kw = self.editKeyword.text().strip()
        teacher = self.editTeacher.text().strip()
        dept_val = "" if ctype == "public" else str(self.cmbDepartment.currentData() or "").strip()
        dept_lbl = "" if not dept_val else self.cmbDepartment.currentText().strip()
        pcat = int(self.cmbPublicCat.currentData() or 0) if ctype == "public" else 0
        f_full = self.chkFilterFull.isChecked()
        f_conf = self.chkFilterConflict.isChecked()
        f_rest = self.chkFilterRestricted.isChecked()
        rk = self.plugin.settings.round_keyword
        start = self._page_start
        page_size = self._PAGE_SIZE

        self._search_seq += 1
        seq = self._search_seq
        self.btnSearch.setEnabled(False)
        self.emptyFallbackWrap.setVisible(False)

        def _job():
            return self.plugin.engine.manual_search_courses(
                user,
                pwd,
                course_type=ctype,
                public_category=pcat,
                department=dept_val,
                keyword=kw,
                teacher=teacher,
                filter_full=f_full,
                filter_conflict=f_conf,
                filter_restricted=f_rest,
                start=start,
                page_size=page_size,
                round_keyword=rk,
            )

        def _done(res):
            if self._disposed or seq != self._search_seq:
                return
            try:
                self.btnSearch.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(res, Exception) or not isinstance(res, dict) or not res.get("ok"):
                err = str(res) if isinstance(res, Exception) else str((res or {}).get("message") or "检索失败")
                _m_toast(self, err, kind="error")
                return
            self._update_shell_filter_options(res)
            self._lottery_mode = bool(res.get("lottery_mode", self._lottery_mode))
            self._last_query_mode = ctype
            synced_dept = dept_val
            if dept_val and ctype != "public":
                now_val = str(self.cmbDepartment.currentData() or "").strip()
                now_lbl = "" if not now_val else self.cmbDepartment.currentText().strip()
                if now_val and (now_val == dept_val or (dept_lbl and now_lbl == dept_lbl)):
                    synced_dept = now_val
            self._last_query_dept = synced_dept
            self._last_query_pcat = pcat
            raw_list = [dict(c) for c in (res.get("candidates") or ()) if isinstance(c, dict)]
            self._raw_results = self._enrich_candidates(raw_list)
            self._page_total = int(res.get("total") or len(self._raw_results))
            self._is_paged = bool(res.get("paged", False))
            self._page_start = int(res.get("start") or 0)
            self._update_pagination()
            self._render_table()
            show_fallback = (
                ctype in CONCRETE_COURSE_TYPES
                and not self._raw_results
                and bool(kw or dept_val)
            )
            self.emptyFallbackWrap.setVisible(show_fallback)

        run_bg(_job, "course_grabber_manual_search", _done, log_level=None)

    def _update_pagination(self):
        if not self._is_paged or self._page_total <= 0:
            self.btnPrevPage.setVisible(False)
            self.btnNextPage.setVisible(False)
            self.lblPageInfo.setText(f"共 {len(self._raw_results)} 条" if self._raw_results else "")
            self.lblPageInfo.setVisible(bool(self._raw_results) and self._mode != "selected")
            return
        cur_page = (self._page_start // self._PAGE_SIZE) + 1
        total_pages = max(1, (self._page_total + self._PAGE_SIZE - 1) // self._PAGE_SIZE)
        self.lblPageInfo.setText(f"第 {cur_page}/{total_pages} 页 · 共 {self._page_total} 条")
        self.lblPageInfo.setVisible(self._mode != "selected")
        self.btnPrevPage.setVisible(self._mode != "selected")
        self.btnNextPage.setVisible(self._mode != "selected")
        self.btnPrevPage.setEnabled(self._page_start > 0)
        self.btnNextPage.setEnabled(self._page_start + self._PAGE_SIZE < self._page_total)

    def _is_candidate_enrolled(self, cand: dict[str, Any]) -> bool:
        lid = str(cand.get("lesson_id") or "").strip()
        if lid and lid in self._selected_by_lid:
            return True
        return str(cand.get("xkzt") or "").strip() == "9"

    def _cand_conflicts(self, cand: dict[str, Any]) -> list[dict[str, Any]]:
        if self._is_candidate_enrolled(cand):
            return []
        raw_t = str(cand.get("raw_time") or cand.get("time_text") or "")
        return find_timetable_conflicts(self._selected_courses, raw_t)

    def _apply_local_filters(self):
        if self._mode != "selected":
            self._render_table()

    def _filter_candidates_locally(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        is_pub = self._mode == "public"
        cur_dept_val = "" if is_pub else str(self.cmbDepartment.currentData() or "").strip()
        cur_dept_lbl = "" if not cur_dept_val else self.cmbDepartment.currentText().strip()
        cur_pcat = int(self.cmbPublicCat.currentData() or 0) if is_pub else 0
        wd_want = int(self.cmbLocalWeekday.currentData() or 0)
        sec_range = self.cmbLocalSection.currentData() or (0, 0)
        sec_lo, sec_hi = int(sec_range[0] or 0), int(sec_range[1] or 0)
        hide_conflict = self.chkLocalHideConflict.isChecked()
        only_free = self.chkLocalOnlyFree.isChecked()

        notices: list[str] = []
        apply_dept_local = False
        if not is_pub:
            if cur_dept_val:
                if self._last_query_dept:
                    if cur_dept_val != self._last_query_dept:
                        notices.append("筛选条件已变更，点击「查询」更新")
                    # 若 cur_dept_val == _last_query_dept，服务端已按 kkdw 过滤，严禁再做严格本地二次过滤
                else:
                    has_dept_meta = any(
                        str(c.get("department") or "").strip() or str(c.get("department_code") or "").strip()
                        for c in items
                    )
                    if has_dept_meta:
                        apply_dept_local = True
                    elif items:
                        notices.append("结果缺少开课单位字段，点击「查询」更新")
            elif self._last_query_dept and items:
                notices.append("筛选条件已变更，点击「查询」更新")

        apply_pcat_local = False
        if is_pub:
            if cur_pcat > 0:
                if self._last_query_pcat > 0:
                    if cur_pcat != self._last_query_pcat:
                        if "筛选条件已变更，点击「查询」更新" not in notices:
                            notices.append("筛选条件已变更，点击「查询」更新")
                    # 若 cur_pcat == _last_query_pcat，服务端已按 szjylb 过滤，不再本地二次误滤
                else:
                    has_pcat_meta = any(
                        int(c.get("public_category") or 0) > 0 or str(c.get("public_category_name") or "").strip()
                        for c in items
                    )
                    if has_pcat_meta:
                        apply_pcat_local = True
                    elif items:
                        notices.append("结果缺少通选类别字段，点击「查询」更新")
            elif self._last_query_pcat > 0 and items:
                if "筛选条件已变更，点击「查询」更新" not in notices:
                    notices.append("筛选条件已变更，点击「查询」更新")

        self._local_filter_notice = "；".join(notices)

        dept_val_l = cur_dept_val.lower()
        dept_lbl_l = cur_dept_lbl.lower()
        dept_lbl_clean_l = _strip_dept_code_prefix(cur_dept_lbl).lower()
        out: list[dict[str, Any]] = []
        for cand in items:
            if apply_dept_local:
                c_dept = str(cand.get("department") or "").strip().lower()
                c_code = str(cand.get("department_code") or "").strip().lower()
                hit_dept = (
                    (c_code and c_code == dept_val_l)
                    or (dept_lbl_l and dept_lbl_l in c_dept)
                    or (dept_lbl_clean_l and dept_lbl_clean_l in c_dept)
                    or (dept_val_l and dept_val_l in c_dept)
                )
                if not hit_dept:
                    continue
            if apply_pcat_local:
                c_pcat = int(cand.get("public_category") or 0)
                if c_pcat <= 0:
                    c_pcat = map_general_category_to_szjylb(str(cand.get("public_category_name") or ""))
                if c_pcat != cur_pcat:
                    continue
            if wd_want > 0 or (sec_lo > 0 and sec_hi > 0):
                pairs = _slot_pairs(str(cand.get("raw_time") or cand.get("time_text") or ""))
                if not pairs:
                    continue
                if not any(
                    (wd_want <= 0 or wd == wd_want)
                    and (sec_lo <= 0 or sec_lo <= sec <= sec_hi)
                    for wd, sec in pairs
                ):
                    continue
            if only_free:
                rem = cand.get("remaining_int")
                if rem is not None and int(rem) <= 0:
                    continue
            if hide_conflict:
                ctsm = str(cand.get("conflict_note") or "").strip()
                has_server_conf = bool(ctsm and ctsm not in ("无", "-", "--", "null", "None", "否"))
                if has_server_conf or self._cand_conflicts(cand):
                    continue
            out.append(cand)
        return out

    def _render_table(self):
        tints = _row_tints()
        if self._mode == "selected":
            self._displayed_rows = [dict(r) for r in self._selected_courses]
            self.lblLocalCount.setText("")
            self.tableResults.setUpdatesEnabled(False)
            try:
                self.tableResults.setRowCount(0)
                self.tableResults.setRowCount(len(self._displayed_rows))
                bg, fg = tints["enrolled"]
                for r_idx, rec in enumerate(self._displayed_rows):
                    code_txt = str(rec.get("code") or "")
                    name_txt = str(rec.get("name") or "")
                    credit_txt = str(rec.get("credit") or "")
                    teacher_txt = str(rec.get("teacher") or "")
                    raw_time = str(rec.get("time_text") or "")
                    raw_loc = str(rec.get("location") or rec.get("campus") or "")
                    st_txt = str(rec.get("status") or "已选")
                    tips: list[str] = []
                    if name_txt or code_txt:
                        tips.append(f"{name_txt} ({code_txt})" if (name_txt and code_txt) else (name_txt or code_txt))
                    if teacher_txt:
                        tips.append(f"教师：{teacher_txt}")
                    if raw_time.strip():
                        tips.append(f"时间：{raw_time.strip()}")
                    if raw_loc.strip():
                        tips.append(f"地点：{raw_loc.strip()}")
                    if st_txt:
                        tips.append(f"状态：{st_txt}")
                    tip_txt = "\n".join(tips)
                    vals = (
                        code_txt,
                        name_txt,
                        credit_txt,
                        teacher_txt,
                        _single_line_text(raw_time),
                        _single_line_text(raw_loc),
                        st_txt,
                    )
                    for c_idx, val in enumerate(vals):
                        it = QTableWidgetItem(val)
                        if c_idx in (0, 2, 6):
                            it.setTextAlignment(Qt.AlignCenter)
                        if c_idx == 6:
                            it.setBackground(bg)
                            it.setForeground(fg)
                        if tip_txt:
                            it.setToolTip(tip_txt)
                        self.tableResults.setItem(r_idx, c_idx, it)
            finally:
                self.tableResults.setUpdatesEnabled(True)
            self._on_selection_changed()
            return

        filtered = self._filter_candidates_locally(self._raw_results)
        self._displayed_rows = filtered
        if self._local_filter_notice:
            self.lblLocalCount.setText(self._local_filter_notice)
        elif self._raw_results:
            self.lblLocalCount.setText(f"筛选 {len(filtered)} / {len(self._raw_results)} 条")
        else:
            self.lblLocalCount.setText("")

        self.tableResults.setUpdatesEnabled(False)
        try:
            self.tableResults.setRowCount(0)
            self.tableResults.setRowCount(len(filtered))
            for r_idx, cand in enumerate(filtered):
                enrolled = self._is_candidate_enrolled(cand)
                confs = self._cand_conflicts(cand)
                ctsm = str(cand.get("conflict_note") or "").strip()
                has_server_conf = bool(ctsm and ctsm not in ("无", "-", "--", "null", "None", "否"))
                dept_txt = str(cand.get("department") or "").strip()
                loc_txt = str(cand.get("location") or "").strip()
                campus_txt = str(cand.get("campus") or "").strip()
                loc = " / ".join(x for x in (dept_txt, loc_txt) if x) or campus_txt
                cap = f"{cand.get('enrolled', '')}/{cand.get('remaining', '')}".strip("/")
                ctype_short = COURSE_TYPE_SHORT_LABELS.get(str(cand.get("course_type") or ""), "")
                pcat_id = int(cand.get("public_category") or 0)
                pcat_name = str(cand.get("public_category_name") or "").strip() or (
                    PUBLIC_CATEGORY_LABELS.get(pcat_id, "") if pcat_id > 0 else ""
                )
                name_txt = str(cand.get("name") or "")
                if self._mode == "all" and ctype_short:
                    name_txt = f"[{ctype_short}] {name_txt}"
                elif self._mode == "public" and pcat_name:
                    short_cat = _short_public_category_tag(pcat_name)
                    if short_cat:
                        name_txt = f"[{short_cat}] {name_txt}"

                if enrolled:
                    st_txt = "已选(可退)"
                    row_tint = tints["enrolled"]
                elif confs:
                    st_txt = "课表冲突"
                    row_tint = tints["conflict"]
                elif has_server_conf:
                    st_txt = ctsm[:10]
                    row_tint = tints["conflict"]
                elif cand.get("remaining_int") is not None and int(cand["remaining_int"]) <= 0:
                    st_txt = "已满(抽签)" if self._lottery_mode else "已满"
                    row_tint = None
                else:
                    st_txt = "可选"
                    row_tint = None

                raw_time = str(cand.get("time_text") or "")
                raw_name = str(cand.get("name") or "")
                teacher_txt = str(cand.get("teacher") or "")
                tips: list[str] = []
                if raw_name or cand.get("code"):
                    code_s = str(cand.get("code") or "")
                    tips.append(f"{raw_name} ({code_s})" if (raw_name and code_s) else (raw_name or code_s))
                if teacher_txt:
                    tips.append(f"教师：{teacher_txt}")
                if raw_time.strip():
                    tips.append(f"时间：{raw_time.strip()}")
                if dept_txt:
                    tips.append(f"开课单位：{dept_txt}")
                if loc_txt:
                    tips.append(f"地点：{loc_txt}")
                if pcat_name:
                    tips.append(f"通选课类别：{pcat_name}")
                if confs:
                    first_c = confs[0]
                    tips.append(f"与已选「{first_c.get('name', '')}」冲突（{'、'.join(first_c.get('overlap_slots') or ())}）")
                tip_txt = "\n".join(tips)

                vals = (
                    str(cand.get("code") or ""),
                    name_txt,
                    teacher_txt,
                    _single_line_text(raw_time),
                    _single_line_text(loc),
                    cap,
                    st_txt,
                )
                for c_idx, val in enumerate(vals):
                    it = QTableWidgetItem(val)
                    if c_idx in (0, 5, 6):
                        it.setTextAlignment(Qt.AlignCenter)
                    if row_tint is not None and c_idx in (0, 6):
                        it.setBackground(row_tint[0])
                        it.setForeground(row_tint[1])
                    if tip_txt:
                        it.setToolTip(tip_txt)
                    self.tableResults.setItem(r_idx, c_idx, it)
        finally:
            self.tableResults.setUpdatesEnabled(True)
        self._on_selection_changed()

    def _current_row_data(self) -> Optional[dict[str, Any]]:
        row = self.tableResults.currentRow()
        if 0 <= row < len(self._displayed_rows):
            return self._displayed_rows[row]
        return None

    def _on_selection_changed(self):
        row = self._current_row_data()
        if row is None:
            self.timetablePreview.set_preview_candidate(None)
            self.btnDrop.setEnabled(False)
            self.btnEnroll.setEnabled(False)
            self.btnAddTarget.setEnabled(False)
            return
        self.timetablePreview.set_preview_candidate(row)
        if self._mode == "selected":
            self.btnDrop.setEnabled(bool(row.get("lesson_id")))
            self.btnEnroll.setEnabled(False)
            self.btnAddTarget.setEnabled(False)
        else:
            enrolled = self._is_candidate_enrolled(row)
            self.btnEnroll.setEnabled(not enrolled)
            self.btnDrop.setEnabled(enrolled)
            self.btnAddTarget.setEnabled(True)

    def _on_table_context_menu(self, pos):
        idx = self.tableResults.indexAt(pos)
        if idx.isValid():
            self.tableResults.selectRow(idx.row())
        row = self._current_row_data()
        if row is None:
            return
        menu = RoundMenu(parent=self)
        if self._mode == "selected":
            act_drop = Action(FIF.DELETE, "退选此课", menu)
            act_drop.triggered.connect(self._on_drop_clicked)
            menu.addAction(act_drop)
        else:
            enrolled = self._is_candidate_enrolled(row)
            if not enrolled:
                act_en = Action(FIF.ADD, "立即选课", menu)
                act_en.triggered.connect(self._on_enroll_clicked)
                menu.addAction(act_en)
            else:
                act_dr = Action(FIF.DELETE, "退选此课", menu)
                act_dr.triggered.connect(self._on_drop_clicked)
                menu.addAction(act_dr)
            menu.addSeparator()
            act_edit = Action(FIF.EDIT, "加入抢课目标（编辑并锁类型）", menu)
            act_edit.triggered.connect(self._on_add_target_edit)
            menu.addAction(act_edit)
            act_qc = Action(FIF.EDUCATION, "一键静默加入（锁课程与类型）", menu)
            act_qc.triggered.connect(lambda: self._on_silent_add_target(exact_class=False))
            menu.addAction(act_qc)
            act_ql = Action(FIF.PIN, "一键加入此精确教学班", menu)
            act_ql.triggered.connect(lambda: self._on_silent_add_target(exact_class=True))
            menu.addAction(act_ql)
        menu.exec(self.tableResults.viewport().mapToGlobal(pos))

    def _on_enroll_clicked(self):
        cand = self._current_row_data()
        if cand is None or self._mode == "selected":
            _m_toast(self, "请先选择一个候选教学班", kind="warning")
            return
        if self._is_candidate_enrolled(cand):
            _m_toast(self, "该教学班已在当轮已选列表中", kind="info")
            return
        confs = self._cand_conflicts(cand)
        if confs:
            lines = [
                f"• {c.get('name', '')}（{c.get('teacher', '')}）：{'、'.join(c.get('overlap_slots') or ())}"
                for c in confs[:5]
            ]
            if not FramelessDialog.show_confirm(
                "检测到上课时间冲突",
                f"「{cand.get('name', '')}」与以下已选课程时间重叠：\n\n" + "\n".join(lines) + "\n\n仍要继续提交选课吗？",
                self.window() or self,
                ok_text="仍然提交",
                cancel_text="取消",
                tone="warning",
            ):
                return

        user, pwd = self.plugin.resolve_credentials()
        if not user or not pwd:
            _m_toast(self, "未配置可用的教务账号或密码", kind="warning")
            return
        self.btnEnroll.setEnabled(False)
        rk = self.plugin.settings.round_keyword

        def _done(res):
            if self._disposed:
                return
            try:
                self.btnEnroll.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(res, Exception):
                _m_toast(self, f"选课异常：{res}", kind="error")
                return
            ok, msg = res
            _m_toast(self, msg, kind="success" if ok else "warning")
            if ok:
                cand["xkzt"] = "9"
                self.refresh_workspace(force_round=False)

        run_bg(
            lambda: self.plugin.engine.manual_enroll_once(user, pwd, cand, rk),
            "course_grabber_manual_enroll_tab",
            _done,
            log_level=None,
        )

    def _on_drop_clicked(self):
        row = self._current_row_data()
        if row is None:
            _m_toast(self, "请先选择一门已选课程", kind="warning")
            return
        lid = str(row.get("lesson_id") or "").strip()
        rec = self._selected_by_lid.get(lid) if self._mode != "selected" else row
        if rec is None:
            _m_toast(self, "未找到该教学班的退课记录，请先点击「刷新已选」", kind="warning")
            return
        rid = str(rec.get("record_id") or "").strip()
        code = str(rec.get("code") or row.get("code") or "").strip()
        name = str(rec.get("name") or row.get("name") or "").strip()
        teacher = str(rec.get("teacher") or row.get("teacher") or "").strip()
        time_text = str(rec.get("time_text") or row.get("time_text") or "").strip()

        if not FramelessDialog.show_confirm(
            "确认退选课程",
            f"确定要退选以下课程吗？\n\n课程：{name} ({code})\n教师：{teacher}\n时间：{time_text}",
            self.window() or self,
            ok_text="确认退选",
            cancel_text="取消",
            tone="danger",
        ):
            return

        user, pwd = self.plugin.resolve_credentials()
        if not user or not pwd:
            _m_toast(self, "未配置可用的教务账号或密码", kind="warning")
            return
        self.btnDrop.setEnabled(False)
        rk = self.plugin.settings.round_keyword

        def _done(res):
            if self._disposed:
                return
            try:
                self.btnDrop.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(res, Exception):
                _m_toast(self, f"退课异常：{res}", kind="error")
                return
            ok, msg = res
            _m_toast(self, msg, kind="success" if ok else "warning")
            if ok:
                for item in self._raw_results:
                    if str(item.get("lesson_id") or "").strip() == lid:
                        item["xkzt"] = "0"
                self.refresh_workspace(force_round=False)

        run_bg(
            lambda: self.plugin.engine.manual_drop_once(
                user, pwd, lid, rid, course_code=code, course_name=name, round_keyword=rk,
            ),
            "course_grabber_manual_drop_tab",
            _done,
            log_level=None,
        )

    def _build_locked_target(self, cand: dict[str, Any], *, exact_class: bool = False) -> GrabTarget:
        ct = str(cand.get("course_type") or "inplan").strip().lower()
        if ct not in CONCRETE_COURSE_TYPES:
            ct = "inplan"
        pcat = int(cand.get("public_category") or 0) if ct == "public" else 0
        code = str(cand.get("code") or "").strip().upper()
        name = str(cand.get("name") or "").strip()
        teacher = str(cand.get("teacher") or "").strip()
        lid = str(cand.get("lesson_id") or "").strip()
        return GrabTarget(
            course_type=ct,
            public_category=pcat,
            keyword=code or name,
            course_code=code,
            course_name=name,
            lesson_id=lid if exact_class else "",
            teachers=[teacher] if (exact_class and teacher) else [],
            department="" if ct == "public" else (str(cand.get("department") or "").strip() if exact_class else ""),
            type_locked=True,
            note=f"来自手动选课（{'精确教学班' if exact_class else '已锁类型'}）",
        )

    def _on_silent_add_target(self, *, exact_class: bool = False):
        cand = self._current_row_data()
        if cand is None or self._mode == "selected":
            return
        t = self._build_locked_target(cand, exact_class=exact_class)
        ok, msg = self.plugin.add_target_from_manual(t)
        _m_toast(self, msg, kind="success" if ok else "error")
        if ok and callable(self._on_targets_changed):
            self._on_targets_changed()

    def _on_add_target_edit(self):
        cand = self._current_row_data()
        if cand is None or self._mode == "selected":
            return
        from .ui_dialog import TargetEditDialog

        t = self._build_locked_target(cand, exact_class=False)
        dlg = TargetEditDialog(self.plugin, target=t, source_candidate=cand, parent=self.window() or self)
        if dlg.exec() == QDialog.Accepted:
            nt = dlg.result_target()
            if nt is not None:
                ok, msg = self.plugin.add_target_from_manual(nt)
                _m_toast(self, msg, kind="success" if ok else "error")
                if ok and callable(self._on_targets_changed):
                    self._on_targets_changed()
