"""教务自动抢课附属插件 Fluent UI 对话框（主控制台 / 目标编辑 / 本地课程库选择器）。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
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
    CheckBox,
    ComboBox,
    DoubleSpinBox,
    EditableComboBox,
    FluentIcon as FIF,
    FlowLayout,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
    RoundMenu,
    ScrollArea,
    SegmentedWidget,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
    TableWidget,
    TextEdit,
)

from plugin_sdk import configure_table_columns, install_row_hover
from src.touda import run_bg
from ui.components.frameless_dialog import (
    FramelessDialog,
    _theme_colors,
    show_toast,
)
from ui.components.settings_cards import StatusPill, ThemedCardWidget
from ui.theme import get_palette, parse_css_color

from .engine import STATE_LABELS, TARGET_STATUS_LABELS
from .matcher import (
    infer_target_from_catalog_item,
    infer_target_from_progress_course,
    is_course_unfinished,
)
from .models import (
    BIG_PERIOD_PRESETS,
    CONCRETE_COURSE_TYPES,
    COURSE_TYPES,
    COURSE_TYPE_LABELS,
    COURSE_TYPE_SHORT_LABELS,
    CRED_SOURCE_OPTIONS,
    GrabTarget,
    GrabberSettings,
    PUBLIC_CATEGORIES,
    PUBLIC_CATEGORY_LABELS,
    RATE_LIMIT_MODES,
    TIME_MATCH_MODES,
    WEEKDAY_LABELS,
    decode_b64,
    encode_b64,
    norm_username,
    parse_datetime_str,
    parse_hm_str,
    split_list_tokens,
)
from .manual_tab import ManualSelectTabWidget


def _toast(
    parent,
    content: str,
    *,
    kind: str = "info",
    title: str = "",
    duration: int = 3000,
):
    """适配 ui.components.frameless_dialog.show_toast(kind, title, content, ...)。"""
    k = kind if kind in ("info", "success", "warning", "error") else "info"
    t = title or {"info": "提示", "success": "成功", "warning": "注意", "error": "错误"}.get(k, "提示")
    show_toast(k, t, str(content or ""), duration=duration, parent=parent)


def _format_countdown(seconds: int) -> str:
    sec = max(0, int(seconds or 0))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}天 {hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _setup_combo(combo: ComboBox):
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


def _apply_label_style(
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


def _make_card(parent_vbox: QVBoxLayout, outer: QWidget, title: str, text_color: str, theme_hdrs: list):
    card = ThemedCardWidget(outer)
    card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(16, 12, 16, 12)
    lay.setSpacing(10)
    hdr = StrongBodyLabel(title, card)
    _apply_label_style(hdr, text_color, pixel_size=14)
    theme_hdrs.append((hdr, 14))
    lay.addWidget(hdr)
    parent_vbox.addWidget(card)
    return card, lay


def _make_switch_row(
    parent_lay: QVBoxLayout,
    card: QWidget,
    title: str,
    desc: str,
    sec_color: str,
    theme_secs: list[QLabel],
) -> SwitchButton:
    row = QHBoxLayout()
    row.setSpacing(12)
    left = QVBoxLayout()
    left.setSpacing(2)
    t_lbl = BodyLabel(title, card)
    t_lbl.setWordWrap(True)
    d_lbl = CaptionLabel(desc, card)
    d_lbl.setWordWrap(True)
    _apply_label_style(d_lbl, sec_color)
    theme_secs.append(d_lbl)
    left.addWidget(t_lbl)
    left.addWidget(d_lbl)
    sw = SwitchButton(card)
    sw.setOnText("开")
    sw.setOffText("关")
    row.addLayout(left, 1)
    row.addWidget(sw, 0, Qt.AlignVCenter)
    parent_lay.addLayout(row)
    return sw


def _load_local_course_catalog(plugin_or_api) -> list[dict[str, Any]]:
    """零网络开销读取汕大助手共享课程库（优先复用父插件内存缓存，避免重复解析 3MB+ JSON）。"""
    plugin, api = _resolve_plugin_and_api(plugin_or_api)
    parent_plg = _get_parent_assistant_plugin(plugin, api)
    jw_store = getattr(parent_plg, "jw_store", None) if parent_plg is not None else None
    if jw_store is not None and callable(getattr(jw_store, "load_course_catalog", None)):
        try:
            raw = jw_store.load_course_catalog()
            courses = raw.get("courses") if isinstance(raw, dict) else None
            if isinstance(courses, dict) and courses:
                out = [dict(v) for v in courses.values() if isinstance(v, dict)]
                out.sort(key=lambda x: str(x.get("code") or ""))
                return out
        except Exception:
            pass

    candidates: list[Path] = []
    cfg_dir = getattr(api, "CFG_DIR", "") if api is not None else ""
    if str(cfg_dir or "").strip():
        candidates.append(Path(str(cfg_dir)) / "stu_assistant_cache" / "jw" / "course_catalog.json")
    # 兼容测试或异常环境下无 CFG_DIR 时回退到插件目录
    parent_cache = Path(__file__).resolve().parent.parent.parent / ".cache" / "jw" / "course_catalog.json"
    candidates.append(parent_cache)

    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        courses = raw.get("courses") if isinstance(raw, dict) else None
        if not isinstance(courses, dict):
            continue
        out = [dict(v) for v in courses.values() if isinstance(v, dict)]
        out.sort(key=lambda x: str(x.get("code") or ""))
        return out
    return []


def _account_hash(account: str) -> str:
    norm = norm_username(account) or "anonymous"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def _fmt_credit(val: Any) -> str:
    try:
        fv = float(val or 0.0)
    except (ValueError, TypeError):
        return str(val or "0")
    if abs(fv - round(fv)) < 1e-6:
        return str(int(round(fv)))
    return f"{fv:.1f}".rstrip("0").rstrip(".")


def _resolve_plugin_and_api(plugin_or_api) -> tuple[Any, Any]:
    if plugin_or_api is not None and hasattr(plugin_or_api, "api") and hasattr(plugin_or_api, "resolve_credentials"):
        return plugin_or_api, getattr(plugin_or_api, "api", None)
    return None, plugin_or_api


def _get_parent_assistant_plugin(plugin: Any, api: Any) -> Any:
    if plugin is not None:
        getter = getattr(plugin, "_get_parent_plugin", None)
        if callable(getter):
            try:
                p = getter()
                if p is not None:
                    return p
            except Exception:
                pass
    if api is not None:
        getter = getattr(api, "get_plugin", None)
        if callable(getter):
            try:
                p = getter("汕大助手")
                if p is not None:
                    return p
            except Exception:
                pass
        pm = getattr(api, "pm", None)
        if pm is not None and callable(getattr(pm, "get_plugin_object", None)):
            try:
                return pm.get_plugin_object("汕大助手")
            except Exception:
                pass
    return None


def _is_valid_progress_dict(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    return any(k in data for k in ("categories", "general_edu", "outside_college"))


def _load_local_course_catalog_map(plugin_or_api) -> dict[str, dict[str, Any]]:
    plugin, api = _resolve_plugin_and_api(plugin_or_api)
    parent_plg = _get_parent_assistant_plugin(plugin, api)
    jw_store = getattr(parent_plg, "jw_store", None) if parent_plg is not None else None
    if jw_store is not None and callable(getattr(jw_store, "get_catalog_indices", None)):
        try:
            by_code, _by_name = jw_store.get_catalog_indices()
            if isinstance(by_code, dict) and by_code:
                return dict(by_code)
        except Exception:
            pass
    out: dict[str, dict[str, Any]] = {}
    for item in _load_local_course_catalog(plugin_or_api):
        code = str(item.get("code") or "").strip().upper()
        if code:
            out[code] = item
    return out


def _collect_department_choices(plugin_or_api) -> list[str]:
    """合并选课壳页缓存的开课单位与本地全校课程库单一开课单位（保序去重）。"""
    plugin, _api = _resolve_plugin_and_api(plugin_or_api)
    out: list[str] = []
    seen: set[str] = set()

    client = getattr(plugin, "client", None) if plugin is not None else None
    get_opts_fn = getattr(client, "get_shell_filter_options", None)
    if callable(get_opts_fn):
        try:
            shell_opts = get_opts_fn() or {}
            for _val, lbl in (shell_opts.get("kkdw_options") or ()):
                s = str(lbl or "").strip()
                if s and s not in seen:
                    seen.add(s)
                    out.append(s)
        except Exception:
            pass

    cat_depts: set[str] = set()
    for item in _load_local_course_catalog(plugin_or_api):
        d = str(item.get("dept") or "").strip()
        if d and "," not in d and "，" not in d and d != "校外课程":
            cat_depts.add(d)
    for d in sorted(cat_depts):
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _load_local_progress_data(plugin_or_api, account: str) -> Optional[dict[str, Any]]:
    """零网络开销读取指定账号的学业进度缓存（优先父插件 jw_store，其次 progress.json）。"""
    plugin, api = _resolve_plugin_and_api(plugin_or_api)
    acc = norm_username(account)
    if acc:
        parent_plg = _get_parent_assistant_plugin(plugin, api)
        jw_store = getattr(parent_plg, "jw_store", None) if parent_plg is not None else None
        if jw_store is not None and callable(getattr(jw_store, "load", None)):
            try:
                cached = jw_store.load(acc, "progress")
                if _is_valid_progress_dict(cached):
                    return cached
            except Exception:
                pass

    h = _account_hash(acc)
    candidates: list[Path] = []
    cfg_dir = getattr(api, "CFG_DIR", "") if api is not None else ""
    if str(cfg_dir or "").strip():
        candidates.append(Path(str(cfg_dir)) / "stu_assistant_cache" / "jw" / h / "progress.json")
    candidates.append(Path(__file__).resolve().parent.parent.parent / ".cache" / "jw" / h / "progress.json")

    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if _is_valid_progress_dict(raw):
            return raw
    return None


def _is_group_unfinished(group: dict[str, Any]) -> bool:
    st = str(group.get("status") or "").strip()
    try:
        rem = float(group.get("remaining") or 0.0)
    except (ValueError, TypeError):
        rem = 0.0
    if "已完成" in st and rem <= 0:
        return False
    if "未完成" in st or rem > 0:
        return True
    try:
        req = float(group.get("required") or 0.0)
        earn = float(group.get("earned") or 0.0)
        return req > earn
    except (ValueError, TypeError):
        return False


def _status_colors() -> tuple[QBrush, QBrush, QBrush]:
    try:
        p = get_palette()
        ok_c = str(p.get("success_fg") or "#15803d")
        warn_c = str(p.get("warning_fg") or "#b45309")
        err_c = str(p.get("error_fg") or "#b91c1c")
    except Exception:
        ok_c, warn_c, err_c = "#15803d", "#b45309", "#b91c1c"
    return QBrush(QColor(ok_c)), QBrush(QColor(warn_c)), QBrush(QColor(err_c))


# =========================================================================
# 学业进度课程选取器（优先入口：课程体系进度 + 通识与校外学分）
# =========================================================================

class ProgressCoursePickerDialog(FramelessDialog):
    """从学业进度（课程体系进度 / 通识与校外学分）选取待修课程作为抢课目标。"""

    def __init__(self, plugin_or_api, *, multi_select: bool = True, parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin, self.api = _resolve_plugin_and_api(plugin_or_api)
        self._multi_select = bool(multi_select)
        self._disposed = False
        self._current_view = "categories"
        self._progress_data: Optional[dict[str, Any]] = None
        self._catalog_map: dict[str, dict[str, Any]] = _load_local_course_catalog_map(self.plugin or self.api)
        self._cat_groups: list[dict[str, Any]] = []
        self._gen_groups: list[dict[str, Any]] = []
        self._cat_courses_displayed: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        self._gen_courses_displayed: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
        self._selected_prefills: list[dict[str, Any]] = []
        self._selected_action = ""
        self._theme_hdrs: list[QLabel] = []
        self._theme_secs: list[QLabel] = []

        self.setWindowTitle("从学业进度选取抢课目标")
        self._title_label.setText("从学业进度选取抢课目标")

        self._build_ui()
        self._load_and_render()

        self.fit_initial_size(880, 630, min_w=700, min_h=480, parent=parent)
        self.disable_auto_default()

    def _current_creds(self) -> tuple[str, str]:
        if self.plugin is not None and callable(getattr(self.plugin, "resolve_credentials", None)):
            try:
                u, p = self.plugin.resolve_credentials()
                return str(u or "").strip(), str(p or "")
            except Exception:
                pass
        parent_plg = _get_parent_assistant_plugin(self.plugin, self.api)
        if parent_plg is not None and callable(getattr(parent_plg, "get_current_account", None)):
            try:
                acc = parent_plg.get_current_account()
                if isinstance(acc, dict):
                    return norm_username(acc.get("name") or ""), str(acc.get("pwd") or "")
            except Exception:
                pass
        wf = getattr(self.api, "wifi", None) if self.api is not None else None
        wv = getattr(self.api, "webvpn", None) if self.api is not None else None
        name = str(getattr(wf, "name", "") or getattr(wv, "name", "") or "").strip()
        pwd = str(getattr(wf, "password", "") or getattr(wv, "password", "") or "")
        return norm_username(name), pwd

    def _build_ui(self):
        _, text_c, sec_c, _ = _theme_colors()

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        # 顶部信息与刷新栏
        info_card = ThemedCardWidget(root)
        il = QHBoxLayout(info_card)
        il.setContentsMargins(14, 10, 14, 10)
        il.setSpacing(10)
        info_col = QVBoxLayout()
        info_col.setSpacing(2)
        self.lblSummaryTitle = StrongBodyLabel("培养方案学业进度", info_card)
        _apply_label_style(self.lblSummaryTitle, text_c, pixel_size=13)
        self._theme_hdrs.append(self.lblSummaryTitle)
        self.lblSummary = CaptionLabel("正在读取本地学业进度缓存…", info_card)
        self.lblSummary.setWordWrap(True)
        _apply_label_style(self.lblSummary, sec_c)
        self._theme_secs.append(self.lblSummary)
        info_col.addWidget(self.lblSummaryTitle)
        info_col.addWidget(self.lblSummary)
        self.btnRefreshProgress = PushButton(FIF.SYNC, "刷新学业进度", info_card)
        self.btnRefreshProgress.clicked.connect(self._on_refresh_progress)
        il.addLayout(info_col, 1)
        il.addWidget(self.btnRefreshProgress)
        lay.addWidget(info_card)

        self.lblEmptyHint = CaptionLabel(
            "当前账号暂无本地学业进度缓存：可点击右上角「刷新学业进度」在线拉取，或先打开「汕大助手 → 教务系统 → 学业进度」加载一次后再来选取。",
            root,
        )
        self.lblEmptyHint.setWordWrap(True)
        _apply_label_style(self.lblEmptyHint, sec_c)
        self._theme_secs.append(self.lblEmptyHint)
        self.lblEmptyHint.setVisible(False)
        lay.addWidget(self.lblEmptyHint)

        # 视图切换与筛选栏
        nav_row = QHBoxLayout()
        nav_row.setSpacing(10)
        self.pivot = SegmentedWidget(root)
        self.pivot.addItem("categories", "课程体系进度", onClick=lambda: self._switch_view("categories"))
        self.pivot.addItem("general", "通识与校外学分", onClick=lambda: self._switch_view("general"))
        nav_row.addWidget(self.pivot)
        nav_row.addStretch(1)
        self.chkOnlyUnfinished = CheckBox("仅显示未完成课程", root)
        self.chkOnlyUnfinished.setChecked(True)
        self.chkOnlyUnfinished.toggled.connect(self._on_filter_changed)
        nav_row.addWidget(self.chkOnlyUnfinished)
        lay.addLayout(nav_row)

        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.editSearch = LineEdit(root)
        self.editSearch.setPlaceholderText("筛选课程编号 / 课程名称 / 性质 / 考核方式…")
        self.editSearch.setClearButtonEnabled(True)
        self.editSearch.textChanged.connect(self._on_filter_changed)
        self.lblCount = CaptionLabel("", root)
        _apply_label_style(self.lblCount, sec_c)
        self._theme_secs.append(self.lblCount)
        search_row.addWidget(self.editSearch, 1)
        search_row.addWidget(self.lblCount)
        lay.addLayout(search_row)

        sel_mode = QAbstractItemView.ExtendedSelection if self._multi_select else QAbstractItemView.SingleSelection

        self.stack = QStackedWidget(root)
        self.stack.setStyleSheet("background: transparent;")

        # 视图 1：课程体系进度
        cat_view = QWidget(self.stack)
        cat_view.setStyleSheet("background: transparent;")
        cvl = QVBoxLayout(cat_view)
        cvl.setContentsMargins(0, 0, 0, 0)
        cvl.setSpacing(6)
        self.tableCategories = TableWidget(cat_view)
        self.tableCategories.setColumnCount(6)
        self.tableCategories.setHorizontalHeaderLabels(["课程体系", "状态", "要求学分", "已修", "在修", "未修"])
        self.tableCategories.verticalHeader().setVisible(False)
        self.tableCategories.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableCategories.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableCategories.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tableCategories.setFixedHeight(175)
        configure_table_columns(self.tableCategories, 0, {1: 72, 2: 72, 3: 62, 4: 62, 5: 62})
        self.tableCategories.itemSelectionChanged.connect(self._render_cat_courses)
        install_row_hover(self.tableCategories)
        cvl.addWidget(self.tableCategories)

        self.lblCatHint = CaptionLabel("点击上方任意课程体系查看课程明细（未完成体系优先排列）", cat_view)
        _apply_label_style(self.lblCatHint, sec_c)
        self._theme_secs.append(self.lblCatHint)
        cvl.addWidget(self.lblCatHint)

        self.tableCatCourses = TableWidget(cat_view)
        self.tableCatCourses.setColumnCount(7)
        self.tableCatCourses.setHorizontalHeaderLabels(["课程编号", "课程名称", "学分", "性质/属性", "考核", "开课学期", "完成情况"])
        self.tableCatCourses.verticalHeader().setVisible(False)
        self.tableCatCourses.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableCatCourses.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableCatCourses.setSelectionMode(sel_mode)
        configure_table_columns(
            self.tableCatCourses,
            1,
            {0: 92, 2: 52, 3: 130, 4: 64, 5: 96, 6: 74},
            primary_min_width=140,
        )
        self.tableCatCourses.itemSelectionChanged.connect(self._update_action_buttons)
        self.tableCatCourses.cellDoubleClicked.connect(lambda _r, _c: self._on_edit_single())
        install_row_hover(self.tableCatCourses)
        cvl.addWidget(self.tableCatCourses, 1)
        self.stack.addWidget(cat_view)

        # 视图 2：通识与校外学分
        gen_view = QWidget(self.stack)
        gen_view.setStyleSheet("background: transparent;")
        gvl = QVBoxLayout(gen_view)
        gvl.setContentsMargins(0, 0, 0, 0)
        gvl.setSpacing(6)
        self.tableGeneral = TableWidget(gen_view)
        self.tableGeneral.setColumnCount(6)
        self.tableGeneral.setHorizontalHeaderLabels(["类别", "状态", "要求学分", "已修", "在修", "未修"])
        self.tableGeneral.verticalHeader().setVisible(False)
        self.tableGeneral.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableGeneral.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableGeneral.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tableGeneral.setFixedHeight(175)
        configure_table_columns(self.tableGeneral, 0, {1: 72, 2: 72, 3: 62, 4: 62, 5: 62})
        self.tableGeneral.itemSelectionChanged.connect(self._render_gen_courses)
        install_row_hover(self.tableGeneral)
        gvl.addWidget(self.tableGeneral)

        self.lblGenHint = CaptionLabel("包含全部通识素质类别与院外/校外学分（通识课将自动映射选课类别 szjylb）", gen_view)
        _apply_label_style(self.lblGenHint, sec_c)
        self._theme_secs.append(self.lblGenHint)
        gvl.addWidget(self.lblGenHint)

        self.tableGenCourses = TableWidget(gen_view)
        self.tableGenCourses.setColumnCount(7)
        self.tableGenCourses.setHorizontalHeaderLabels(["课程编号", "课程名称", "学分", "考核", "网络课", "性质", "完成情况"])
        self.tableGenCourses.verticalHeader().setVisible(False)
        self.tableGenCourses.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableGenCourses.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableGenCourses.setSelectionMode(sel_mode)
        configure_table_columns(
            self.tableGenCourses,
            1,
            {0: 92, 2: 52, 3: 64, 4: 58, 5: 105, 6: 74},
            primary_min_width=140,
        )
        self.tableGenCourses.itemSelectionChanged.connect(self._update_action_buttons)
        self.tableGenCourses.cellDoubleClicked.connect(lambda _r, _c: self._on_edit_single())
        install_row_hover(self.tableGenCourses)
        gvl.addWidget(self.tableGenCourses, 1)
        self.stack.addWidget(gen_view)

        lay.addWidget(self.stack, 1)
        self.add_content(root, 1)

        btn_cancel = PushButton("取消", self._outer)
        btn_cancel.clicked.connect(self.reject)
        if self._multi_select:
            self.btnBatchAdd = PushButton(FIF.ADD, "批量直接加入", self._outer)
            self.btnBatchAdd.clicked.connect(self._on_batch_add)
            self.btnEditSingle = PrimaryPushButton(FIF.CHECKBOX, "选取并配置时间/教师", self._outer)
            self.btnEditSingle.clicked.connect(self._on_edit_single)
            self.add_buttons(btn_cancel, self.btnBatchAdd, self.btnEditSingle)
        else:
            self.btnBatchAdd = None
            self.btnEditSingle = PrimaryPushButton(FIF.CHECKBOX, "导入所选课程", self._outer)
            self.btnEditSingle.clicked.connect(self._on_edit_single)
            self.add_buttons(btn_cancel, self.btnEditSingle)

        self.pivot.setCurrentItem("categories")
        self.stack.setCurrentIndex(0)

    def _on_theme_changed(self):
        _, text_c, sec_c, _ = _theme_colors()
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        for hdr in self._theme_hdrs:
            try:
                _apply_label_style(hdr, text_c, pixel_size=13)
            except RuntimeError:
                pass
        for lbl in self._theme_secs:
            try:
                _apply_label_style(lbl, sec_c)
            except RuntimeError:
                pass
        self._render_group_tables()
        self._on_filter_changed()

    def _switch_view(self, view: str):
        self._current_view = view if view in ("categories", "general") else "categories"
        self.pivot.setCurrentItem(self._current_view)
        self.stack.setCurrentIndex(0 if self._current_view == "categories" else 1)
        self._on_filter_changed()
        self._update_action_buttons()

    def _on_filter_changed(self):
        if self._current_view == "categories":
            self._render_cat_courses()
        else:
            self._render_gen_courses()

    def _load_and_render(self, data: Optional[dict[str, Any]] = None):
        user, _pwd = self._current_creds()
        self._progress_data = data if _is_valid_progress_dict(data) else _load_local_progress_data(self.plugin or self.api, user)
        if not self._progress_data:
            self.lblSummaryTitle.setText(f"培养方案学业进度{f' · {user}' if user else ''}")
            self.lblSummary.setText("未找到本地学业进度缓存")
            self.lblEmptyHint.setVisible(True)
            self._cat_groups = []
            self._gen_groups = []
            self.tableCategories.setRowCount(0)
            self.tableCatCourses.setRowCount(0)
            self.tableGeneral.setRowCount(0)
            self.tableGenCourses.setRowCount(0)
            self.lblCount.setText("0 门")
            self._update_action_buttons()
            return

        self.lblEmptyHint.setVisible(False)
        req = _fmt_credit(self._progress_data.get("required_total", 0))
        earn = _fmt_credit(self._progress_data.get("earned_total", 0))
        inp = _fmt_credit(self._progress_data.get("in_progress_total", 0))
        rem = _fmt_credit(self._progress_data.get("remaining_total", 0))
        cached_at = str(self._progress_data.get("cached_at") or "").strip()
        ts_part = f" · 更新于 {cached_at}" if cached_at else ""
        self.lblSummaryTitle.setText(f"{self._progress_data.get('title') or '培养方案学业进度'}{f' · {user}' if user else ''}")
        self.lblSummary.setText(f"要求 {req} · 已获 {earn} · 在修 {inp} · 未修 {rem}{ts_part}")

        raw_cats = [dict(c) for c in (self._progress_data.get("categories") or ()) if isinstance(c, dict)]
        # 未完成课程体系排前，保留原始相对顺序
        self._cat_groups = sorted(raw_cats, key=lambda g: 0 if _is_group_unfinished(g) else 1)

        raw_gen: list[dict[str, Any]] = []
        for g in (self._progress_data.get("general_edu") or ()):
            if isinstance(g, dict):
                item = dict(g)
                item["_section"] = "general"
                raw_gen.append(item)
        outside = self._progress_data.get("outside_college")
        outside_dict = dict(outside) if isinstance(outside, dict) else {}
        out_item = {
            "name": "院外/校外课程",
            "status": str(outside_dict.get("status") or (
                "未完成" if float(outside_dict.get("remaining") or 0.0) > 0 else (
                    "已完成" if float(outside_dict.get("required") or 0.0) > 0 else ""
                )
            )),
            "required": outside_dict.get("required", 0.0),
            "earned": outside_dict.get("earned", 0.0),
            "in_progress": outside_dict.get("in_progress", 0.0),
            "remaining": outside_dict.get("remaining", 0.0),
            "courses": list(outside_dict.get("courses") or ()),
            "_section": "outside",
        }
        raw_gen.append(out_item)
        self._gen_groups = sorted(raw_gen, key=lambda g: 0 if _is_group_unfinished(g) else 1)

        self._render_group_tables()
        if self._cat_groups:
            self.tableCategories.selectRow(0)
        if self._gen_groups:
            self.tableGeneral.selectRow(0)
        if self._current_view == "categories":
            self._render_cat_courses()
        else:
            self._render_gen_courses()
        self._update_action_buttons()

    def _render_group_tables(self):
        ok_brush, warn_brush, _err_brush = _status_colors()

        def _fill_table(tbl: TableWidget, groups: list[dict[str, Any]]):
            cur = tbl.currentRow()
            tbl.setUpdatesEnabled(False)
            try:
                tbl.blockSignals(True)
                tbl.setRowCount(len(groups))
                for r, g in enumerate(groups):
                    st = str(g.get("status") or "")
                    if not st:
                        st = "未完成" if _is_group_unfinished(g) else "—"
                    vals = (
                        str(g.get("name") or ""),
                        st,
                        _fmt_credit(g.get("required", 0)),
                        _fmt_credit(g.get("earned", 0)),
                        _fmt_credit(g.get("in_progress", 0)),
                        _fmt_credit(g.get("remaining", 0)),
                    )
                    for c, txt in enumerate(vals):
                        it = QTableWidgetItem(txt)
                        if c >= 1:
                            it.setTextAlignment(Qt.AlignCenter)
                        if c == 1:
                            if "已完成" in txt:
                                it.setForeground(ok_brush)
                            elif "未完成" in txt:
                                it.setForeground(warn_brush)
                        tbl.setItem(r, c, it)
                if 0 <= cur < len(groups):
                    tbl.selectRow(cur)
                tbl.blockSignals(False)
            finally:
                tbl.setUpdatesEnabled(True)

        _fill_table(self.tableCategories, self._cat_groups)
        _fill_table(self.tableGeneral, self._gen_groups)

    def _render_cat_courses(self):
        row = self.tableCategories.currentRow()
        if not (0 <= row < len(self._cat_groups)):
            self._cat_courses_displayed = []
            self.tableCatCourses.setRowCount(0)
            if self._current_view == "categories":
                self.lblCount.setText("0 门")
            return
        cat = self._cat_groups[row]
        grp_name = str(cat.get("name") or "")
        only_unfin = self.chkOnlyUnfinished.isChecked()
        kw = (self.editSearch.text() or "").strip().lower()

        raw_courses = list(cat.get("courses") or ())
        raw_courses.sort(key=lambda cr: 0 if is_course_unfinished(cr) else 1)

        displayed: list[tuple[dict[str, Any], dict[str, Any], str]] = []
        for cr in raw_courses:
            if not isinstance(cr, dict):
                continue
            if only_unfin and not is_course_unfinished(cr):
                continue
            code = str(cr.get("code") or "").strip().upper()
            info = self._catalog_map.get(code) or {}
            if kw:
                hay = " ".join(str(x or "") for x in (
                    code, cr.get("name"), cr.get("nature"), cr.get("attr"),
                    cr.get("term"), info.get("assess"), info.get("dept"),
                )).lower()
                if kw not in hay:
                    continue
            displayed.append((cr, info, grp_name))

        self._cat_courses_displayed = displayed
        if self._current_view == "categories":
            self.lblCount.setText(f"{len(displayed)} / {len(raw_courses)} 门")
        self.lblCatHint.setText(f"{grp_name} · 显示 {len(displayed)} / {len(raw_courses)} 门课程（双击可配置时间/教师）")

        ok_brush, warn_brush, err_brush = _status_colors()
        self.tableCatCourses.setUpdatesEnabled(False)
        try:
            self.tableCatCourses.setRowCount(len(displayed))
            for r, (cr, info, _gn) in enumerate(displayed):
                st = str(cr.get("status") or "")
                vals = (
                    str(cr.get("code") or ""),
                    str(cr.get("name") or ""),
                    _fmt_credit(cr.get("credit", 0)),
                    " / ".join(x for x in (str(cr.get("nature") or ""), str(cr.get("attr") or "")) if x),
                    str(info.get("assess") or "—"),
                    str(cr.get("term") or ""),
                    st,
                )
                for c, txt in enumerate(vals):
                    it = QTableWidgetItem(txt)
                    if c in (0, 2, 4, 5, 6):
                        it.setTextAlignment(Qt.AlignCenter)
                    if c in (1, 3, 5) and txt:
                        it.setToolTip(txt)
                    if c == 6:
                        if any(tok in st for tok in ("已完成", "已修", "通过")):
                            it.setForeground(ok_brush)
                        elif any(tok in st for tok in ("正修", "在修")):
                            it.setForeground(warn_brush)
                        elif any(tok in st for tok in ("未完成", "未修", "未通过")):
                            it.setForeground(err_brush)
                    self.tableCatCourses.setItem(r, c, it)
        finally:
            self.tableCatCourses.setUpdatesEnabled(True)
        self._update_action_buttons()

    def _render_gen_courses(self):
        row = self.tableGeneral.currentRow()
        if not (0 <= row < len(self._gen_groups)):
            self._gen_courses_displayed = []
            self.tableGenCourses.setRowCount(0)
            if self._current_view == "general":
                self.lblCount.setText("0 门")
            return
        grp = self._gen_groups[row]
        grp_name = str(grp.get("name") or "")
        section = str(grp.get("_section") or "general")
        only_unfin = self.chkOnlyUnfinished.isChecked()
        kw = (self.editSearch.text() or "").strip().lower()

        raw_courses = list(grp.get("courses") or ())
        raw_courses.sort(key=lambda cr: 0 if is_course_unfinished(cr) else 1)

        displayed: list[tuple[dict[str, Any], dict[str, Any], str, str]] = []
        for cr in raw_courses:
            if not isinstance(cr, dict):
                continue
            if only_unfin and not is_course_unfinished(cr):
                continue
            code = str(cr.get("code") or "").strip().upper()
            info = self._catalog_map.get(code) or {}
            if kw:
                hay = " ".join(str(x or "") for x in (
                    code, cr.get("name"), cr.get("nature"),
                    info.get("assess"), info.get("dept"),
                    "网络课" if info.get("is_online") == "是" else "",
                )).lower()
                if kw not in hay:
                    continue
            displayed.append((cr, info, grp_name, section))

        self._gen_courses_displayed = displayed
        if self._current_view == "general":
            self.lblCount.setText(f"{len(displayed)} / {len(raw_courses)} 门")
        if section == "outside" and not raw_courses:
            self.lblGenHint.setText("院外/校外课程 · 当前培养方案暂无院外/校外课程记录")
        else:
            self.lblGenHint.setText(f"{grp_name} · 显示 {len(displayed)} / {len(raw_courses)} 门课程（双击可配置时间/教师）")

        ok_brush, warn_brush, err_brush = _status_colors()
        self.tableGenCourses.setUpdatesEnabled(False)
        try:
            self.tableGenCourses.setRowCount(len(displayed))
            for r, (cr, info, _gn, _sec) in enumerate(displayed):
                st = str(cr.get("status") or "")
                vals = (
                    str(cr.get("code") or ""),
                    str(cr.get("name") or ""),
                    _fmt_credit(cr.get("credit", 0)),
                    str(info.get("assess") or "—"),
                    str(info.get("is_online") or "—"),
                    str(cr.get("nature") or ""),
                    st,
                )
                for c, txt in enumerate(vals):
                    it = QTableWidgetItem(txt)
                    if c in (0, 2, 3, 4, 6):
                        it.setTextAlignment(Qt.AlignCenter)
                    if c in (1, 5) and txt:
                        it.setToolTip(txt)
                    if c == 6:
                        if any(tok in st for tok in ("已完成", "已修", "通过")):
                            it.setForeground(ok_brush)
                        elif any(tok in st for tok in ("正修", "在修")):
                            it.setForeground(warn_brush)
                        elif any(tok in st for tok in ("未完成", "未修", "未通过")):
                            it.setForeground(err_brush)
                    self.tableGenCourses.setItem(r, c, it)
        finally:
            self.tableGenCourses.setUpdatesEnabled(True)
        self._update_action_buttons()

    def _selected_rows_prefills(self) -> list[dict[str, Any]]:
        if self._current_view == "categories":
            tbl = self.tableCatCourses
            rows = sorted({idx.row() for idx in tbl.selectedIndexes()})
            out = []
            for r in rows:
                if 0 <= r < len(self._cat_courses_displayed):
                    cr, info, gname = self._cat_courses_displayed[r]
                    out.append(infer_target_from_progress_course(cr, section="category", group_name=gname, catalog_item=info))
            return out
        tbl = self.tableGenCourses
        rows = sorted({idx.row() for idx in tbl.selectedIndexes()})
        out = []
        for r in rows:
            if 0 <= r < len(self._gen_courses_displayed):
                cr, info, gname, sec = self._gen_courses_displayed[r]
                out.append(infer_target_from_progress_course(cr, section=sec, group_name=gname, catalog_item=info))
        return out

    def _update_action_buttons(self):
        if self._multi_select and self.btnBatchAdd is not None:
            tbl = self.tableCatCourses if self._current_view == "categories" else self.tableGenCourses
            cnt = len({idx.row() for idx in tbl.selectedIndexes()})
            self.btnBatchAdd.setText(f"批量直接加入 ({cnt})" if cnt > 0 else "批量直接加入")

    def _on_edit_single(self):
        items = self._selected_rows_prefills()
        if not items:
            _toast(self, "请先选择一门课程", kind="warning")
            return
        self._selected_prefills = [items[0]]
        self._selected_action = "edit_single"
        self.accept()

    def _on_batch_add(self):
        items = self._selected_rows_prefills()
        if not items:
            _toast(self, "请先至少选择一门课程", kind="warning")
            return
        self._selected_prefills = items
        self._selected_action = "batch"
        self.accept()

    def _on_refresh_progress(self):
        user, pwd = self._current_creds()
        if not user or not pwd:
            _toast(self, "未配置可用的教务账号或密码", kind="warning")
            return
        parent_plg = _get_parent_assistant_plugin(self.plugin, self.api)
        jw_client = getattr(parent_plg, "jw_client", None) if parent_plg is not None else None
        jw_store = getattr(parent_plg, "jw_store", None) if parent_plg is not None else None
        if jw_client is None or not callable(getattr(jw_client, "fetch_progress_bundle", None)):
            _toast(self, "请先启用主插件「汕大助手」后再在线刷新学业进度", kind="warning")
            return

        self.btnRefreshProgress.setEnabled(False)
        self.lblSummary.setText("正在从教务系统拉取最新学业进度（约 5~10 秒）…")

        def _job():
            return jw_client.fetch_progress_bundle(user, pwd)

        def _done(res):
            if self._disposed:
                return
            try:
                self.btnRefreshProgress.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(res, Exception) or not _is_valid_progress_dict(res):
                err = str(res) if isinstance(res, Exception) else "返回数据为空"
                _toast(self, f"刷新学业进度失败：{err}", kind="error")
                self._load_and_render()
                return
            if jw_store is not None and callable(getattr(jw_store, "save", None)):
                try:
                    jw_store.save(user, "progress", res)
                except Exception:
                    pass
            _toast(self, "学业进度已更新", kind="success")
            self._load_and_render(res)

        run_bg(_job, "course_grabber_refresh_progress", _done, log_level=None)

    def selected_prefills(self) -> list[dict[str, Any]]:
        return list(self._selected_prefills)

    def selected_prefill(self) -> Optional[dict[str, Any]]:
        return self._selected_prefills[0] if self._selected_prefills else None

    def selected_action(self) -> str:
        return self._selected_action

    def closeEvent(self, event):
        self._disposed = True
        super().closeEvent(event)


# =========================================================================
# 本地全校课程库选择器
# =========================================================================

class CatalogPickerDialog(FramelessDialog):
    """从汕大助手共享 course_catalog.json 检索并一键填充课程字段。"""

    def __init__(self, api, parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.api = api
        self._all_items: list[dict[str, Any]] = _load_local_course_catalog(api)
        self._item_depts: list[str] = [str(it.get("dept") or "").strip() for it in self._all_items]
        self._item_gcats: list[str] = [str(it.get("general_cat") or "").strip() for it in self._all_items]
        # 预构建小写检索串与展示行元组，避免每次击键重复拼接 5,000+ 条记录
        self._search_haystacks: list[str] = [
            " ".join(
                str(it.get(k) or "")
                for k in ("code", "name", "short_name", "dept", "general_cat", "nature", "category", "leader")
            ).lower()
            for it in self._all_items
        ]
        self._row_tuples: list[tuple[str, ...]] = [
            (
                str(it.get("code") or ""),
                str(it.get("name") or it.get("short_name") or ""),
                str(it.get("credit") or ""),
                str(it.get("dept") or ""),
                str(it.get("general_cat") or "").strip()
                or str(it.get("nature") or "").strip()
                or str(it.get("category") or "").strip(),
                str(it.get("leader") or ""),
            )
            for it in self._all_items
        ]
        self._filtered: list[dict[str, Any]] = []
        self._selected_data: Optional[dict[str, Any]] = None
        self._theme_secs: list[QLabel] = []

        self.setWindowTitle("从本地课程库导入")
        self._title_label.setText("从本地全校课程库选择课程")

        _, _tc, sec_c, _ = _theme_colors()

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(self._apply_filter)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.editSearch = LineEdit(root)
        self.editSearch.setPlaceholderText("搜索课程编号 / 课程名称 / 开课单位 / 通选类别…")
        self.editSearch.setClearButtonEnabled(True)
        self.editSearch.textChanged.connect(lambda _t: self._search_timer.start())

        self.cmbDept = ComboBox(root)
        self.cmbDept.addItem("全部开课单位", userData="")
        single_depts = sorted({d for d in self._item_depts if d and "," not in d and "，" not in d})
        for d in single_depts:
            self.cmbDept.addItem(d, userData=d)
        self.cmbDept.setMinimumWidth(132)
        self.cmbDept.setMaximumWidth(188)
        self.cmbDept.currentIndexChanged.connect(self._apply_filter)

        self.cmbGeneralCat = ComboBox(root)
        self.cmbGeneralCat.addItem("全部通选类别", userData="")
        for _val, g_lbl in PUBLIC_CATEGORIES[1:]:
            self.cmbGeneralCat.addItem(g_lbl, userData=g_lbl)
        self.cmbGeneralCat.setMinimumWidth(128)
        self.cmbGeneralCat.setMaximumWidth(172)
        self.cmbGeneralCat.currentIndexChanged.connect(self._apply_filter)

        self.lblCount = CaptionLabel("", root)
        _apply_label_style(self.lblCount, sec_c)
        self._theme_secs.append(self.lblCount)
        bar.addWidget(self.editSearch, 1)
        bar.addWidget(self.cmbDept)
        bar.addWidget(self.cmbGeneralCat)
        bar.addWidget(self.lblCount)
        lay.addLayout(bar)

        self.lblEmptyHint = CaptionLabel(
            "本地课程库尚未同步：请先打开「汕大助手 → 教务系统」点击右上角「课程库」同步后即可一键检索导入；也可以直接手动填写目标课程。",
            root,
        )
        self.lblEmptyHint.setWordWrap(True)
        _apply_label_style(self.lblEmptyHint, sec_c)
        self._theme_secs.append(self.lblEmptyHint)
        self.lblEmptyHint.setVisible(not self._all_items)
        lay.addWidget(self.lblEmptyHint)

        self.table = TableWidget(root)
        self.table.setColumnCount(6)
        self.table.setHorizontalHeaderLabels(["课程编号", "课程名称", "学分", "开课单位", "性质 / 通选类别", "负责人"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        configure_table_columns(
            self.table,
            1,
            {0: 96, 2: 52, 3: 145, 4: 135, 5: 90},
            primary_min_width=140,
        )
        self.table.cellDoubleClicked.connect(lambda _r, _c: self._on_confirm())
        install_row_hover(self.table)
        lay.addWidget(self.table, 1)

        self.add_content(root, 1)

        btn_cancel = PushButton("取消", self._outer)
        btn_cancel.clicked.connect(self.reject)
        self.btnOk = PrimaryPushButton(FIF.CHECKBOX, "导入所选课程", self._outer)
        self.btnOk.clicked.connect(self._on_confirm)
        self.add_buttons(btn_cancel, self.btnOk)

        self.fit_initial_size(780, 520, min_w=600, min_h=380, parent=parent)
        self.disable_auto_default()
        self._apply_filter()

    def _on_theme_changed(self):
        _, _, sec_c, _ = _theme_colors()
        for lbl in self._theme_secs:
            try:
                _apply_label_style(lbl, sec_c)
            except RuntimeError:
                pass

    def _apply_filter(self):
        kw = self.editSearch.text().strip().lower()
        dept_want = str(self.cmbDept.currentData() or "").strip() if hasattr(self, "cmbDept") else ""
        gcat_want = str(self.cmbGeneralCat.currentData() or "").strip() if hasattr(self, "cmbGeneralCat") else ""
        max_display = 200
        if not kw and not dept_want and not gcat_want:
            matched_total = len(self._all_items)
            rows = self._all_items[:max_display]
            row_vals = self._row_tuples[:max_display]
        else:
            matched_total = 0
            rows = []
            row_vals = []
            for item, hay, vals, i_dept, i_gcat in zip(
                self._all_items,
                self._search_haystacks,
                self._row_tuples,
                self._item_depts,
                self._item_gcats,
            ):
                if dept_want and dept_want not in i_dept:
                    continue
                if gcat_want and i_gcat != gcat_want:
                    continue
                if kw and kw not in hay:
                    continue
                matched_total += 1
                if len(rows) < max_display:
                    rows.append(item)
                    row_vals.append(vals)

        self._filtered = rows
        if matched_total > len(rows):
            self.lblCount.setText(f"共 {len(self._all_items)} 门 · 显示前 {len(rows)} / {matched_total} 门")
        else:
            self.lblCount.setText(f"共 {len(self._all_items)} 门 · 命中 {matched_total} 门")

        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(0)
            self.table.setRowCount(len(rows))
            for r_idx, vals in enumerate(row_vals):
                for c_idx, val in enumerate(vals):
                    it = QTableWidgetItem(val)
                    if c_idx in (0, 2):
                        it.setTextAlignment(Qt.AlignCenter)
                    if c_idx in (1, 3, 4, 5) and val:
                        it.setToolTip(val)
                    self.table.setItem(r_idx, c_idx, it)
        finally:
            self.table.setUpdatesEnabled(True)

    def _on_confirm(self):
        row = self.table.currentRow()
        if row < 0 or row >= len(self._filtered):
            _toast(self, "请先选择一门课程", kind="warning")
            return
        self._selected_data = infer_target_from_catalog_item(self._filtered[row])
        self.accept()

    def selected_prefill(self) -> Optional[dict[str, Any]]:
        return self._selected_data

    def closeEvent(self, event):
        timer = getattr(self, "_search_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        super().closeEvent(event)


# =========================================================================
# 单条目标课程编辑弹窗
# =========================================================================

class TargetEditDialog(FramelessDialog):
    """添加或编辑单条抢课目标规则（科目 / 开课单位 / 通选课类别 / 教师 / 上课时间 / 互斥组 / 过滤）。"""

    def __init__(
        self,
        plugin_or_api,
        target: Optional[GrabTarget] = None,
        parent=None,
        *,
        source_candidate: Optional[dict[str, Any]] = None,
    ):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin, self.api = _resolve_plugin_and_api(plugin_or_api)
        self._orig = GrabTarget.from_dict(target.to_dict()) if target is not None else GrabTarget()
        self._source_candidate = dict(source_candidate) if isinstance(source_candidate, dict) else None
        self._result_target: Optional[GrabTarget] = None
        self._theme_hdrs: list[QLabel] = []
        self._theme_secs: list[QLabel] = []

        is_edit = target is not None
        title = "编辑抢课目标" if is_edit else "添加抢课目标"
        self.setWindowTitle(title)
        self._title_label.setText(title)

        self._build_ui()
        self._load_target(self._orig)
        self._update_preview()

        self.fit_initial_size(680, 690, min_w=560, min_h=500, parent=parent)
        self.disable_auto_default()

    def _build_ui(self):
        _, text_c, sec_c, _ = _theme_colors()

        scroll = ScrollArea(self._outer)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(ScrollArea.NoFrame)
        scroll.enableTransparentBackground()
        container = QWidget(scroll)
        container.setStyleSheet("background: transparent;")
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(2, 2, 6, 4)
        vbox.setSpacing(12)
        scroll.setWidget(container)
        self.add_content(scroll, 1)

        # 快捷导入条（优先从学业进度选取）
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.btnImportProgress = PrimaryPushButton(FIF.EDUCATION, "从学业进度选取填充", container)
        self.btnImportProgress.clicked.connect(self._on_pick_progress)
        self.btnImportCatalog = PushButton(FIF.BOOK_SHELF, "从全校课程库导入", container)
        self.btnImportCatalog.clicked.connect(self._on_pick_catalog)
        self.chkEnabled = CheckBox("启用此目标", container)
        self.chkEnabled.setChecked(True)
        top_row.addWidget(self.btnImportProgress)
        top_row.addWidget(self.btnImportCatalog)
        top_row.addStretch(1)
        top_row.addWidget(self.chkEnabled)
        vbox.addLayout(top_row)

        # 1. 课程与选课分类
        c1, l1 = _make_card(vbox, container, "课程与分类", text_c, self._theme_hdrs)
        r_type = QHBoxLayout()
        r_type.setSpacing(10)
        r_type.addWidget(BodyLabel("选课类型", c1))
        self.cmbType = ComboBox(c1)
        for key, label in COURSE_TYPES:
            self.cmbType.addItem(label, userData=key)
        _setup_combo(self.cmbType)
        self.cmbType.currentIndexChanged.connect(self._on_type_changed)
        r_type.addWidget(self.cmbType, 1)
        l1.addLayout(r_type)

        self.lblTypeHint = CaptionLabel("", c1)
        self.lblTypeHint.setWordWrap(True)
        _apply_label_style(self.lblTypeHint, sec_c)
        self._theme_secs.append(self.lblTypeHint)
        l1.addWidget(self.lblTypeHint)

        self.chkTypeLocked = CheckBox("🔒 锁定此选课类型（不再跨类型重探，改回「自动识别」自动解锁）", c1)
        self.chkTypeLocked.toggled.connect(self._update_preview)
        l1.addWidget(self.chkTypeLocked)

        self.chkOnlyTeacher: Optional[CheckBox] = None
        self.chkOnlyLesson: Optional[CheckBox] = None
        if self._source_candidate is not None:
            sc_row = QHBoxLayout()
            sc_row.setSpacing(12)
            sc_teacher = str(self._source_candidate.get("teacher") or "").strip()
            sc_lid = str(self._source_candidate.get("lesson_id") or "").strip()
            self.chkOnlyTeacher = CheckBox(f"仅限当前教师：{sc_teacher or '（无）'}", c1)
            self.chkOnlyTeacher.setEnabled(bool(sc_teacher))
            self.chkOnlyTeacher.toggled.connect(self._on_quick_lock_toggled)
            self.chkOnlyLesson = CheckBox(f"仅限当前教学班号：{sc_lid or '（无）'}", c1)
            self.chkOnlyLesson.setEnabled(bool(sc_lid))
            self.chkOnlyLesson.toggled.connect(self._on_quick_lock_toggled)
            sc_row.addWidget(self.chkOnlyTeacher)
            sc_row.addWidget(self.chkOnlyLesson)
            sc_row.addStretch(1)
            l1.addLayout(sc_row)

        self.catRowWrap = QWidget(c1)
        self.catRowWrap.setStyleSheet("background: transparent;")
        r_cat = QHBoxLayout(self.catRowWrap)
        r_cat.setContentsMargins(0, 0, 0, 0)
        r_cat.setSpacing(10)
        r_cat.addWidget(BodyLabel("通选课类别", self.catRowWrap))
        self.cmbPublicCat = ComboBox(self.catRowWrap)
        for val, label in PUBLIC_CATEGORIES:
            self.cmbPublicCat.addItem(f"{val} · {label}", userData=val)
        _setup_combo(self.cmbPublicCat)
        self.cmbPublicCat.currentIndexChanged.connect(self._update_preview)
        r_cat.addWidget(self.cmbPublicCat, 1)
        l1.addWidget(self.catRowWrap)

        self.deptRowWrap = QWidget(c1)
        self.deptRowWrap.setStyleSheet("background: transparent;")
        r_dept = QHBoxLayout(self.deptRowWrap)
        r_dept.setContentsMargins(0, 0, 0, 0)
        r_dept.setSpacing(10)
        lb_dept = BodyLabel("开课单位", self.deptRowWrap)
        lb_dept.setFixedWidth(84)
        self.cmbDepartment = EditableComboBox(self.deptRowWrap)
        self.cmbDepartment.setPlaceholderText("留空不限，可下拉选择或输入开课单位（如 商学院 / 土木与智慧建设工程系）")
        self.cmbDepartment.setClearButtonEnabled(True)
        for dept_name in _collect_department_choices(self.plugin or self.api):
            self.cmbDepartment.addItem(dept_name)
        self.cmbDepartment.setCurrentIndex(-1)
        self.cmbDepartment.setText("")
        self.cmbDepartment.textChanged.connect(self._update_preview)
        self.cmbDepartment.currentIndexChanged.connect(self._update_preview)
        r_dept.addWidget(lb_dept)
        r_dept.addWidget(self.cmbDepartment, 1)
        l1.addWidget(self.deptRowWrap)

        def _field_row(lay, card, lbl_txt, placeholder):
            r = QHBoxLayout()
            r.setSpacing(10)
            lb = BodyLabel(lbl_txt, card)
            lb.setFixedWidth(84)
            ed = LineEdit(card)
            ed.setPlaceholderText(placeholder)
            ed.textChanged.connect(self._update_preview)
            r.addWidget(lb)
            r.addWidget(ed, 1)
            lay.addLayout(r)
            return ed

        self.editKeyword = _field_row(l1, c1, "搜索关键词", "发给教务 kcxx 的关键词（留空则自动用课程编号/名称）")
        self.editCode = _field_row(l1, c1, "课程编号", "如 CST2010A（精确或前缀匹配，可选）")
        self.editName = _field_row(l1, c1, "课程名称", "如 操作系统（包含匹配，可选）")
        self.editLessonId = _field_row(l1, c1, "教学班号", "可选：精确锁定 jx0404id")

        # 2. 授课教师
        c2, l2 = _make_card(vbox, container, "授课教师（可选）", text_c, self._theme_hdrs)
        self.editTeachers = _field_row(l2, c2, "期望教师", "多位教师用逗号/顿号分隔，命中任一即可，如 张三, 李四")
        self.editExcludeTeachers = _field_row(l2, c2, "排除教师", "命中任一即跳过，逗号分隔")

        # 3. 上课时间
        c3, l3 = _make_card(vbox, container, "上课时间（可选）", text_c, self._theme_hdrs)
        wd_row = QHBoxLayout()
        wd_row.setSpacing(8)
        self.chkWeekdays: dict[int, CheckBox] = {}
        for w in range(1, 8):
            cb = CheckBox(WEEKDAY_LABELS[w], c3)
            cb.toggled.connect(self._update_preview)
            wd_row.addWidget(cb)
            self.chkWeekdays[w] = cb
        wd_row.addStretch(1)
        l3.addLayout(wd_row)

        sec_row = QHBoxLayout()
        sec_row.setSpacing(8)
        sec_row.addWidget(BodyLabel("起始节次", c3))
        self.spnStartSec = SpinBox(c3)
        self.spnStartSec.setRange(0, 13)
        self.spnStartSec.setSpecialValueText("不限")
        self.spnStartSec.valueChanged.connect(self._update_preview)
        sec_row.addWidget(self.spnStartSec)
        sec_row.addWidget(BodyLabel("结束节次", c3))
        self.spnEndSec = SpinBox(c3)
        self.spnEndSec.setRange(0, 13)
        self.spnEndSec.setSpecialValueText("不限")
        self.spnEndSec.valueChanged.connect(self._update_preview)
        sec_row.addWidget(self.spnEndSec)
        self.cmbTimeMode = ComboBox(c3)
        for key, label in TIME_MATCH_MODES:
            self.cmbTimeMode.addItem(label, userData=key)
        _setup_combo(self.cmbTimeMode)
        self.cmbTimeMode.currentIndexChanged.connect(self._update_preview)
        sec_row.addWidget(self.cmbTimeMode, 1)
        l3.addLayout(sec_row)

        preset_wrap = QWidget(c3)
        preset_wrap.setStyleSheet("background: transparent;")
        preset_flow = FlowLayout(preset_wrap, needAni=False)
        preset_flow.setContentsMargins(0, 0, 0, 0)
        preset_flow.setHorizontalSpacing(6)
        preset_flow.setVerticalSpacing(6)
        for s_lo, s_hi, p_label in BIG_PERIOD_PRESETS:
            b = PushButton(p_label, preset_wrap)
            b.clicked.connect(lambda _c=False, lo=s_lo, hi=s_hi: self._set_section_preset(lo, hi))
            preset_flow.addWidget(b)
        b_clr = PushButton("清空时间", preset_wrap)
        b_clr.clicked.connect(self._clear_time_fields)
        preset_flow.addWidget(b_clr)
        l3.addWidget(preset_wrap)

        self.editTimeContains = _field_row(l3, c3, "时间包含词", "如 1-16周 / 单周（可选）")
        self.editTimeExcludes = _field_row(l3, c3, "时间排除词", "如 周五 / 晚（可选）")

        # 4. 互斥组与过滤策略
        c4, l4 = _make_card(vbox, container, "互斥组与过滤", text_c, self._theme_hdrs)
        self.editGroup = _field_row(l4, c4, "互斥分组", "同组任一门抢到后自动跳过其余，如 通识二选一")
        self.editNote = _field_row(l4, c4, "备注", "仅本地展示")

        chk_row = QHBoxLayout()
        chk_row.setSpacing(14)
        self.chkFilterFull = CheckBox("过滤已满课程 (sfym)", c4)
        self.chkFilterConflict = CheckBox("过滤时间冲突 (sfct)", c4)
        self.chkFilterRestricted = CheckBox("过滤限选课程 (sfxx)", c4)
        self.chkFilterFull.toggled.connect(self._update_preview)
        self.chkFilterConflict.toggled.connect(self._update_preview)
        self.chkFilterRestricted.toggled.connect(self._update_preview)
        chk_row.addWidget(self.chkFilterFull)
        chk_row.addWidget(self.chkFilterConflict)
        chk_row.addWidget(self.chkFilterRestricted)
        chk_row.addStretch(1)
        l4.addLayout(chk_row)

        # 实时规则摘要
        self.lblPreview = CaptionLabel("", container)
        self.lblPreview.setWordWrap(True)
        _apply_label_style(self.lblPreview, sec_c)
        self._theme_secs.append(self.lblPreview)
        vbox.addWidget(self.lblPreview)
        vbox.addStretch(1)

        btn_cancel = PushButton("取消", self._outer)
        btn_cancel.clicked.connect(self.reject)
        self.btnSave = PrimaryPushButton(FIF.SAVE, "保存目标", self._outer)
        self.btnSave.clicked.connect(self._on_save)
        self.add_buttons(btn_cancel, self.btnSave)

    def _on_theme_changed(self):
        _, text_c, sec_c, _ = _theme_colors()
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        for item in self._theme_hdrs:
            hdr, sz = item if isinstance(item, tuple) else (item, 14)
            try:
                _apply_label_style(hdr, text_c, pixel_size=sz)
            except RuntimeError:
                pass
        for lbl in self._theme_secs:
            try:
                _apply_label_style(lbl, sec_c)
            except RuntimeError:
                pass

    def _on_type_changed(self):
        ctype = self.cmbType.currentData() or "auto"
        self.catRowWrap.setVisible(ctype == "public")
        if hasattr(self, "deptRowWrap"):
            self.deptRowWrap.setVisible(ctype != "public")
        if hasattr(self, "chkTypeLocked"):
            is_concrete = ctype in CONCRETE_COURSE_TYPES
            self.chkTypeLocked.setVisible(is_concrete)
            if not is_concrete:
                self.chkTypeLocked.setChecked(False)
        if hasattr(self, "lblTypeHint"):
            if ctype == "auto":
                self.lblTypeHint.setText(
                    "不确定课程在哪个选课标签页时保持此项，将依次检索本学期计划、公选/通识、专业跨年级与方案外/跨专业，命中后自动锁定并按对应接口提交。"
                )
            elif ctype == "public":
                self.lblTypeHint.setText(
                    "已指定公选/通识选课，可按通选课类别筛选；若开启「选课类型未命中时自动检索其他类型」且填写了关键词/编号，未命中时会自动放宽至全部通选课类别及其他类型。"
                )
            else:
                self.lblTypeHint.setText(
                    "将优先检索所选类型；若开启「选课类型未命中时自动检索其他类型」且填写了关键词/编号，未命中时会自动尝试其余选课类型。"
                )
        self._update_preview()

    def _on_quick_lock_toggled(self):
        sc = self._source_candidate
        if not sc:
            return
        if self.chkOnlyTeacher is not None:
            sc_t = str(sc.get("teacher") or "").strip()
            if self.chkOnlyTeacher.isChecked() and sc_t:
                self.editTeachers.setText(sc_t)
            elif self.editTeachers.text().strip() == sc_t:
                self.editTeachers.clear()
        if self.chkOnlyLesson is not None:
            sc_l = str(sc.get("lesson_id") or "").strip()
            if self.chkOnlyLesson.isChecked() and sc_l:
                self.editLessonId.setText(sc_l)
            elif self.editLessonId.text().strip() == sc_l:
                self.editLessonId.clear()

    def _set_section_preset(self, lo: int, hi: int):
        self.spnStartSec.setValue(lo)
        self.spnEndSec.setValue(hi)

    def _clear_time_fields(self):
        for cb in self.chkWeekdays.values():
            cb.setChecked(False)
        self.spnStartSec.setValue(0)
        self.spnEndSec.setValue(0)
        self.editTimeContains.clear()
        self.editTimeExcludes.clear()

    def _set_combo_data(self, combo: ComboBox, val):
        for i in range(combo.count()):
            if combo.itemData(i) == val:
                combo.setCurrentIndex(i)
                return

    def _load_target(self, t: GrabTarget):
        self.chkEnabled.setChecked(bool(t.enabled))
        self._set_combo_data(self.cmbType, t.course_type)
        self._set_combo_data(self.cmbPublicCat, int(t.public_category or 0))
        self.editKeyword.setText(t.keyword)
        self.editCode.setText(t.course_code)
        self.editName.setText(t.course_name)
        self.editLessonId.setText(t.lesson_id)
        self.editTeachers.setText(", ".join(t.teachers))
        self.editExcludeTeachers.setText(", ".join(t.exclude_teachers))
        for w, cb in self.chkWeekdays.items():
            cb.setChecked(w in (t.weekdays or ()))
        self.spnStartSec.setValue(int(t.start_section or 0))
        self.spnEndSec.setValue(int(t.end_section or 0))
        self._set_combo_data(self.cmbTimeMode, t.time_match_mode)
        self.editTimeContains.setText(t.time_contains)
        self.editTimeExcludes.setText(t.time_excludes)
        self.cmbDepartment.blockSignals(True)
        self.cmbDepartment.setCurrentIndex(-1)
        self.cmbDepartment.setText("" if t.course_type == "public" else str(t.department or "").strip())
        self.cmbDepartment.blockSignals(False)
        self.editGroup.setText(t.group_tag)
        self.editNote.setText(t.note)
        self.chkFilterFull.setChecked(bool(t.filter_full))
        self.chkFilterConflict.setChecked(bool(t.filter_conflict))
        self.chkFilterRestricted.setChecked(bool(t.filter_restricted))
        self.chkTypeLocked.setChecked(bool(t.type_locked) and (t.course_type in CONCRETE_COURSE_TYPES))
        self._on_type_changed()

    def _build_target_from_ui(self) -> GrabTarget:
        ctype = str(self.cmbType.currentData() or "auto")
        return GrabTarget(
            id=self._orig.id,
            enabled=self.chkEnabled.isChecked(),
            priority=self._orig.priority,
            course_type=ctype,
            public_category=int(self.cmbPublicCat.currentData() or 0),
            keyword=self.editKeyword.text().strip(),
            course_code=self.editCode.text().strip(),
            course_name=self.editName.text().strip(),
            lesson_id=self.editLessonId.text().strip(),
            teachers=split_list_tokens(self.editTeachers.text()),
            exclude_teachers=split_list_tokens(self.editExcludeTeachers.text()),
            weekdays=sorted(w for w, cb in self.chkWeekdays.items() if cb.isChecked()),
            start_section=int(self.spnStartSec.value()),
            end_section=int(self.spnEndSec.value()),
            time_match_mode=str(self.cmbTimeMode.currentData() or "overlap"),
            time_contains=self.editTimeContains.text().strip(),
            time_excludes=self.editTimeExcludes.text().strip(),
            department="" if ctype == "public" else self.cmbDepartment.text().strip(),
            group_tag=self.editGroup.text().strip(),
            filter_full=self.chkFilterFull.isChecked(),
            filter_conflict=self.chkFilterConflict.isChecked(),
            filter_restricted=self.chkFilterRestricted.isChecked(),
            type_locked=(self.chkTypeLocked.isChecked() and ctype in CONCRETE_COURSE_TYPES),
            note=self.editNote.text().strip(),
        )

    def _update_preview(self):
        t = self._build_target_from_ui()
        self.lblPreview.setText(f"规则预览：{t.summary_text()}")

    def _apply_prefill(self, prefill: dict[str, Any]):
        self._set_combo_data(self.cmbType, prefill.get("course_type") or "inplan")
        self._set_combo_data(self.cmbPublicCat, int(prefill.get("public_category") or 0))
        self.editCode.setText(str(prefill.get("course_code") or ""))
        self.editName.setText(str(prefill.get("course_name") or ""))
        self.editKeyword.setText(str(prefill.get("keyword") or ""))
        if prefill.get("note") and not self.editNote.text().strip():
            self.editNote.setText(str(prefill["note"]))
        self._on_type_changed()

    def _on_pick_progress(self):
        dlg = ProgressCoursePickerDialog(self.plugin or self.api, multi_select=False, parent=self)
        if dlg.exec() == QDialog.Accepted:
            prefill = dlg.selected_prefill()
            if prefill:
                self._apply_prefill(prefill)

    def _on_pick_catalog(self):
        dlg = CatalogPickerDialog(self.api, parent=self)
        if dlg.exec() == QDialog.Accepted:
            prefill = dlg.selected_prefill()
            if prefill:
                self._apply_prefill(prefill)

    def _on_save(self):
        s_sec = int(self.spnStartSec.value())
        e_sec = int(self.spnEndSec.value())
        if s_sec > 0 and e_sec > 0 and s_sec > e_sec:
            _toast(self, "起始节次不能大于结束节次", kind="warning")
            return
        t = self._build_target_from_ui()
        _empty_kw_labels = {
            "auto": "自动识别",
            "inplan": "计划选课",
            "knj": "专业跨年级选课",
            "faw": "方案外/跨专业选课",
        }
        if t.course_type in _empty_kw_labels and not t.has_query_criteria():
            kind_lbl = _empty_kw_labels[t.course_type]
            _toast(self, f"{kind_lbl}必须填写搜索关键词、课程编号、课程名称或开课单位", kind="warning")
            return
        self._result_target = t
        self.accept()

    def result_target(self) -> Optional[GrabTarget]:
        return self._result_target


# =========================================================================
# 教务自动抢课主控制台弹窗（非模态单实例）
# =========================================================================

class CourseGrabberDialog(FramelessDialog):
    """教务自动抢课附属插件主控台（目标管理 / 命中与日志 / 策略与凭据）。"""

    def __init__(self, plugin, parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self._disposed = False
        self._theme_hdrs: list[QLabel] = []
        self._theme_secs: list[QLabel] = []
        self._last_log_sig: tuple[int, str, str] = (-1, "", "")
        self._targets_render_sig = None
        self._last_target_states: dict[str, dict[str, Any]] = {}
        self._matched_rows: list[dict[str, Any]] = []

        self.setWindowTitle("教务自动抢课 - 汕大助手")
        self._title_label.setText("教务自动抢课")

        self._build_ui()
        self._load_settings_into_ui()
        self._refresh_target_table()
        self._refresh_from_snapshot()

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh_from_snapshot)
        self._timer.start()

        self.fit_initial_size(940, 680, min_w=760, min_h=540, parent=parent)
        self.disable_auto_default()

    def _build_ui(self):
        _, text_c, sec_c, _ = _theme_colors()

        root = QWidget(self._outer)
        root.setStyleSheet("background: transparent;")
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(10)

        # ── 顶部状态与控制卡 ──
        top_card = ThemedCardWidget(root)
        top_lay = QVBoxLayout(top_card)
        top_lay.setContentsMargins(14, 10, 14, 10)
        top_lay.setSpacing(8)

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        self.pillState = StatusPill("已就绪", "muted", top_card)
        self.lblStatusMsg = BodyLabel("尚未启动", top_card)
        self.lblStatusMsg.setWordWrap(True)
        self.lblMeta = CaptionLabel("", top_card)
        _apply_label_style(self.lblMeta, sec_c)
        self._theme_secs.append(self.lblMeta)
        row1.addWidget(self.pillState)
        row1.addWidget(self.lblStatusMsg, 1)
        row1.addWidget(self.lblMeta)
        top_lay.addLayout(row1)

        ctrl_wrap = QWidget(top_card)
        ctrl_wrap.setStyleSheet("background: transparent;")
        ctrl_flow = FlowLayout(ctrl_wrap, needAni=False)
        ctrl_flow.setContentsMargins(0, 0, 0, 0)
        ctrl_flow.setHorizontalSpacing(8)
        ctrl_flow.setVerticalSpacing(6)

        self.lblStats = CaptionLabel("轮次 0 · 命中 0 · 已抢 0 · 请求 0 · 限流 0 · 重登 0", ctrl_wrap)
        _apply_label_style(self.lblStats, sec_c)
        self._theme_secs.append(self.lblStats)

        self.swDryRun = SwitchButton(ctrl_wrap)
        self.swDryRun.setOnText("试运行(不提交)")
        self.swDryRun.setOffText("正式抢课")
        self.swDryRun.checkedChanged.connect(self._on_dry_run_toggled)

        self.btnStartStop = PrimaryPushButton(FIF.PLAY, "开始任务", ctrl_wrap)
        self.btnStartStop.clicked.connect(self._on_start_stop_clicked)

        self.btnCheckRounds = PushButton(FIF.SYNC, "检测轮次", ctrl_wrap)
        self.btnCheckRounds.clicked.connect(self._on_check_rounds)

        self.btnResetStates = PushButton(FIF.DELETE, "重置状态", ctrl_wrap)
        self.btnResetStates.clicked.connect(self._on_reset_states)

        ctrl_flow.addWidget(self.btnStartStop)
        ctrl_flow.addWidget(self.swDryRun)
        ctrl_flow.addWidget(self.btnCheckRounds)
        ctrl_flow.addWidget(self.btnResetStates)
        top_lay.addWidget(ctrl_wrap)
        top_lay.addWidget(self.lblStats)
        root_lay.addWidget(top_card)

        # ── 标签页导航 ──
        self.pivot = SegmentedWidget(root)
        self.pivot.addItem("targets", "目标课程", onClick=lambda: self._switch_tab("targets"))
        self.pivot.addItem("manual", "手动选课", onClick=lambda: self._switch_tab("manual"))
        self.pivot.addItem("logs", "命中与日志", onClick=lambda: self._switch_tab("logs"))
        self.pivot.addItem("settings", "策略与凭据", onClick=lambda: self._switch_tab("settings"))
        root_lay.addWidget(self.pivot)

        self.stack = QStackedWidget(root)
        self.stack.setStyleSheet("background: transparent;")
        self._page_targets = self._build_targets_page(text_c, sec_c)
        self._page_manual = ManualSelectTabWidget(
            self.plugin,
            on_targets_changed=lambda: self._refresh_target_table(force=True),
            parent=self.stack,
        )
        self._page_logs = self._build_logs_page(text_c, sec_c)
        self._page_settings = self._build_settings_page(text_c, sec_c)
        self.stack.addWidget(self._page_targets)
        self.stack.addWidget(self._page_manual)
        self.stack.addWidget(self._page_logs)
        self.stack.addWidget(self._page_settings)
        root_lay.addWidget(self.stack, 1)

        self.add_content(root, 1)

        self.btnClose = PushButton("关闭窗口", self._outer)
        self.btnClose.clicked.connect(self.close)
        self.add_buttons(self.btnClose)

        self.pivot.setCurrentItem("targets")
        self.stack.setCurrentWidget(self._page_targets)

    def _switch_tab(self, key: str):
        mapping = {
            "targets": self._page_targets,
            "manual": self._page_manual,
            "logs": self._page_logs,
            "settings": self._page_settings,
        }
        w = mapping.get(key, self._page_targets)
        self.pivot.setCurrentItem(key)
        self.stack.setCurrentWidget(w)
        if key == "manual":
            self._page_manual.ensure_initial_loaded()

    def _build_targets_page(self, _text_c: str, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        bar_wrap = QWidget(page)
        bar_wrap.setStyleSheet("background: transparent;")
        flow = FlowLayout(bar_wrap, needAni=False)
        flow.setContentsMargins(0, 0, 0, 0)
        flow.setHorizontalSpacing(8)
        flow.setVerticalSpacing(6)

        self.btnAddFromProgress = PrimaryPushButton(FIF.EDUCATION, "从学业进度选取", bar_wrap)
        self.btnAddFromProgress.clicked.connect(self._on_add_from_progress)
        self.btnAddTarget = PushButton(FIF.ADD, "手动添加", bar_wrap)
        self.btnAddTarget.clicked.connect(self._on_add_target)
        self.btnAddFromCatalog = PushButton(FIF.BOOK_SHELF, "全校课程库", bar_wrap)
        self.btnAddFromCatalog.clicked.connect(self._on_add_from_catalog)
        self.btnEditTarget = PushButton(FIF.EDIT, "编辑", bar_wrap)
        self.btnEditTarget.clicked.connect(self._on_edit_target)
        self.btnUpTarget = PushButton(FIF.UP, "上移", bar_wrap)
        self.btnUpTarget.clicked.connect(lambda: self._on_move_target(-1))
        self.btnDownTarget = PushButton(FIF.DOWN, "下移", bar_wrap)
        self.btnDownTarget.clicked.connect(lambda: self._on_move_target(1))
        self.btnDelTarget = PushButton(FIF.DELETE, "删除", bar_wrap)
        self.btnDelTarget.clicked.connect(self._on_delete_target)
        self.btnUnlockTarget = PushButton(FIF.SYNC, "解锁/重识类型", bar_wrap)
        self.btnUnlockTarget.setToolTip("解除当前目标的选课类型锁定并重置为「自动识别」")
        self.btnUnlockTarget.clicked.connect(self._on_unlock_target)
        for b in (
            self.btnAddFromProgress,
            self.btnAddTarget,
            self.btnAddFromCatalog,
            self.btnEditTarget,
            self.btnUnlockTarget,
            self.btnUpTarget,
            self.btnDownTarget,
            self.btnDelTarget,
        ):
            flow.addWidget(b)
        lay.addWidget(bar_wrap)

        hint = CaptionLabel("优先从学业进度（课程体系进度 / 通识与校外学分）选取待修课程；不确定课程所属选课类型时可选「自动识别」或开启跨类型自动检索。同互斥组任一门成功后自动跳过其余。", page)
        hint.setWordWrap(True)
        _apply_label_style(hint, sec_c)
        self._theme_secs.append(hint)
        lay.addWidget(hint)

        self.tableTargets = TableWidget(page)
        self.tableTargets.setColumnCount(8)
        self.tableTargets.setHorizontalHeaderLabels(["启用", "优先", "类型", "目标课程", "教师", "时间", "开课单位/分组", "状态"])
        self.tableTargets.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableTargets.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableTargets.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tableTargets.verticalHeader().setVisible(False)
        self.tableTargets.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tableTargets.customContextMenuRequested.connect(self._on_target_context_menu)
        configure_table_columns(
            self.tableTargets,
            3,
            {0: 50, 1: 48, 2: 110, 4: 94, 5: 126, 6: 104, 7: 86},
            primary_min_width=140,
        )
        self.tableTargets.itemChanged.connect(self._on_target_item_changed)
        self.tableTargets.cellDoubleClicked.connect(lambda _r, c: None if c == 0 else self._on_edit_target())
        install_row_hover(self.tableTargets)
        lay.addWidget(self.tableTargets, 1)
        return page

    def _build_logs_page(self, text_c: str, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        matched_hdr_row = QHBoxLayout()
        lbl_m = StrongBodyLabel("已命中候选教学班", page)
        _apply_label_style(lbl_m, text_c, pixel_size=13)
        self._theme_hdrs.append((lbl_m, 13))
        self.btnManualEnrollSelected = PushButton(FIF.SEND, "单次提交选中班", page)
        self.btnManualEnrollSelected.clicked.connect(lambda: self._on_manual_enroll_selected())
        matched_hdr_row.addWidget(lbl_m)
        matched_hdr_row.addStretch(1)
        matched_hdr_row.addWidget(self.btnManualEnrollSelected)
        lay.addLayout(matched_hdr_row)

        self.tableMatched = TableWidget(page)
        self.tableMatched.setColumnCount(7)
        self.tableMatched.setHorizontalHeaderLabels(["课程编号", "课程名称", "教师", "时间", "开课单位/地点", "余量", "状态"])
        self.tableMatched.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableMatched.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableMatched.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tableMatched.verticalHeader().setVisible(False)
        self.tableMatched.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tableMatched.customContextMenuRequested.connect(self._on_matched_context_menu)
        configure_table_columns(
            self.tableMatched,
            1,
            {0: 90, 2: 86, 3: 132, 4: 118, 5: 56, 6: 102},
            primary_min_width=140,
        )
        self.tableMatched.cellDoubleClicked.connect(lambda r, _c: self._on_manual_enroll_selected(r))
        install_row_hover(self.tableMatched)
        lay.addWidget(self.tableMatched, 2)

        log_hdr_row = QHBoxLayout()
        lbl_l = StrongBodyLabel("实时运行日志", page)
        _apply_label_style(lbl_l, text_c, pixel_size=13)
        self._theme_hdrs.append((lbl_l, 13))
        self.btnClearLogs = PushButton(FIF.DELETE, "清空日志", page)
        self.btnClearLogs.clicked.connect(self._on_clear_logs)
        log_hdr_row.addWidget(lbl_l)
        log_hdr_row.addStretch(1)
        log_hdr_row.addWidget(self.btnClearLogs)
        lay.addLayout(log_hdr_row)

        self.txtLogs = TextEdit(page)
        self.txtLogs.setReadOnly(True)
        mono = QFont("Consolas", 10)
        mono.setStyleHint(QFont.Monospace)
        self.txtLogs.setFont(mono)
        lay.addWidget(self.txtLogs, 3)
        return page

    def _build_settings_page(self, text_c: str, sec_c: str) -> QWidget:
        scroll = ScrollArea(self.stack)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(ScrollArea.NoFrame)
        scroll.enableTransparentBackground()
        container = QWidget(scroll)
        container.setStyleSheet("background: transparent;")
        vbox = QVBoxLayout(container)
        vbox.setContentsMargins(2, 2, 6, 4)
        vbox.setSpacing(12)
        scroll.setWidget(container)

        # 凭据来源
        c_cred, l_cred = _make_card(vbox, container, "教务登录凭据", text_c, self._theme_hdrs)
        sr = QHBoxLayout()
        sr.setSpacing(10)
        sr.addWidget(BodyLabel("凭据来源", c_cred))
        self.cmbCredSource = ComboBox(c_cred)
        for key, label in CRED_SOURCE_OPTIONS:
            self.cmbCredSource.addItem(label, userData=key)
        _setup_combo(self.cmbCredSource)
        self.cmbCredSource.currentIndexChanged.connect(self._update_custom_cred_visibility)
        sr.addWidget(self.cmbCredSource, 1)
        l_cred.addLayout(sr)

        self.customCredWrap = QWidget(c_cred)
        self.customCredWrap.setStyleSheet("background: transparent;")
        cw = QVBoxLayout(self.customCredWrap)
        cw.setContentsMargins(0, 4, 0, 0)
        cw.setSpacing(8)
        ur = QHBoxLayout()
        ur.addWidget(CaptionLabel("独立账号", self.customCredWrap))
        self.editCustomUser = LineEdit(self.customCredWrap)
        self.editCustomUser.setPlaceholderText("学号或邮箱前缀（不含 @stu.edu.cn）")
        ur.addWidget(self.editCustomUser, 1)
        cw.addLayout(ur)
        pr = QHBoxLayout()
        pr.addWidget(CaptionLabel("独立密码", self.customCredWrap))
        self.editCustomPwd = PasswordLineEdit(self.customCredWrap)
        self.editCustomPwd.setPlaceholderText("以 Base64 保存于 config.toml")
        pr.addWidget(self.editCustomPwd, 1)
        cw.addLayout(pr)
        l_cred.addWidget(self.customCredWrap)

        # 频控参数
        c_rate, l_rate = _make_card(vbox, container, "请求频控与轮次策略", text_c, self._theme_hdrs)

        r_rlmode = QHBoxLayout()
        r_rlmode.setSpacing(10)
        r_rlmode.addWidget(BodyLabel("限流方案", c_rate))
        self.cmbRateLimitMode = ComboBox(c_rate)
        for key, label in RATE_LIMIT_MODES:
            self.cmbRateLimitMode.addItem(label, userData=key)
        _setup_combo(self.cmbRateLimitMode)
        self.cmbRateLimitMode.currentIndexChanged.connect(self._update_rate_warning)
        r_rlmode.addWidget(self.cmbRateLimitMode, 1)
        l_rate.addLayout(r_rlmode)

        r_min = QHBoxLayout()
        r_min.setSpacing(10)
        r_min.addWidget(BodyLabel("全局最小请求间隔（秒）", c_rate))
        self.spnMinInterval = DoubleSpinBox(c_rate)
        self.spnMinInterval.setRange(0.3, 30.0)
        self.spnMinInterval.setSingleStep(0.5)
        self.spnMinInterval.setDecimals(1)
        self.spnMinInterval.valueChanged.connect(self._update_rate_warning)
        r_min.addWidget(self.spnMinInterval)
        r_min.addStretch(1)
        l_rate.addLayout(r_min)

        self.lblRateWarn = CaptionLabel("", c_rate)
        self.lblRateWarn.setWordWrap(True)
        l_rate.addWidget(self.lblRateWarn)

        def _spin_row(lay, card, label_txt, lo, hi, step):
            rr = QHBoxLayout()
            rr.setSpacing(10)
            rr.addWidget(BodyLabel(label_txt, card))
            sp = DoubleSpinBox(card)
            sp.setRange(lo, hi)
            sp.setSingleStep(step)
            sp.setDecimals(1)
            rr.addWidget(sp)
            rr.addStretch(1)
            lay.addLayout(rr)
            return sp

        self.spnCycleInterval = _spin_row(l_rate, c_rate, "每轮扫描间隔（秒）", 0.5, 120.0, 0.5)
        self.spnRoundWait = _spin_row(l_rate, c_rate, "未开窗探测间隔（秒）", 2.0, 300.0, 5.0)
        self.spnCooldown = _spin_row(l_rate, c_rate, "触发高频注销后冷却（秒）", 5.0, 600.0, 5.0)
        self.spnKeepalive = _spin_row(l_rate, c_rate, "会话保活间隔（秒，0=关闭）", 0.0, 600.0, 30.0)

        r_kw = QHBoxLayout()
        r_kw.setSpacing(10)
        r_kw.addWidget(BodyLabel("轮次筛选关键词（可选）", c_rate))
        self.editRoundKeyword = LineEdit(c_rate)
        self.editRoundKeyword.setPlaceholderText("多轮次并存时优先匹配名称/学期，如 2026-2027-2 / 正选")
        r_kw.addWidget(self.editRoundKeyword, 1)
        l_rate.addLayout(r_kw)

        # 选课开放时间与定时开抢
        c_open, l_open = _make_card(vbox, container, "选课开放时间与定时开抢", text_c, self._theme_hdrs)
        self.swScheduleEnabled = _make_switch_row(
            l_open, c_open,
            "预约定时开抢",
            "到达开始时间前自动休眠（零无效请求），临近开窗提前预登录热身并按教务服务器校时",
            sec_c, self._theme_secs,
        )
        self.swScheduleEnabled.checkedChanged.connect(lambda _c: self._update_open_time_visibility())

        self.scheduleWrap = QWidget(c_open)
        self.scheduleWrap.setStyleSheet("background: transparent;")
        swl = QVBoxLayout(self.scheduleWrap)
        swl.setContentsMargins(0, 2, 0, 0)
        swl.setSpacing(8)

        rs_row = QHBoxLayout()
        rs_row.setSpacing(8)
        lb_rs = CaptionLabel("开始时间", self.scheduleWrap)
        lb_rs.setFixedWidth(72)
        self.editScheduleStart = LineEdit(self.scheduleWrap)
        self.editScheduleStart.setPlaceholderText("YYYY-MM-DD HH:MM:SS，如 2026-12-30 12:30:00")
        self.btnFillDetectedRound = PushButton(FIF.CALENDAR, "填入检测轮次", self.scheduleWrap)
        self.btnFillDetectedRound.clicked.connect(self._on_fill_detected_round)
        rs_row.addWidget(lb_rs)
        rs_row.addWidget(self.editScheduleStart, 1)
        rs_row.addWidget(self.btnFillDetectedRound)
        swl.addLayout(rs_row)

        re_row = QHBoxLayout()
        re_row.setSpacing(8)
        lb_re = CaptionLabel("结束时间", self.scheduleWrap)
        lb_re.setFixedWidth(72)
        self.editScheduleEnd = LineEdit(self.scheduleWrap)
        self.editScheduleEnd.setPlaceholderText("可选，留空不自动结束，如 2027-01-05 17:00:00")
        re_row.addWidget(lb_re)
        re_row.addWidget(self.editScheduleEnd, 1)
        swl.addLayout(re_row)

        rp_row = QHBoxLayout()
        rp_row.setSpacing(8)
        lb_rp = CaptionLabel("提前预登录", self.scheduleWrap)
        lb_rp.setFixedWidth(72)
        self.spnPreLoginSec = SpinBox(self.scheduleWrap)
        self.spnPreLoginSec.setRange(15, 600)
        self.spnPreLoginSec.setSingleStep(15)
        self.spnPreLoginSec.setSuffix(" 秒")
        rp_row.addWidget(lb_rp)
        rp_row.addWidget(self.spnPreLoginSec)
        rp_row.addStretch(1)
        swl.addLayout(rp_row)
        l_open.addWidget(self.scheduleWrap)

        self.swAutoFollowRoundTime = _make_switch_row(
            l_open, c_open,
            "自动识别选课列表开放时间",
            "检测到 xklc_list 中的未开始/预告轮次时，自动倒计时并在开窗前预登录，无需手动填时间",
            sec_c, self._theme_secs,
        )

        self.swDailyWindow = _make_switch_row(
            l_open, c_open,
            "限制每日开放时段",
            "教务系统夜间关闭时自动休眠等待次日开窗（支持跨零点时段）",
            sec_c, self._theme_secs,
        )
        self.swDailyWindow.checkedChanged.connect(lambda _c: self._update_open_time_visibility())

        self.dailyWindowWrap = QWidget(c_open)
        self.dailyWindowWrap.setStyleSheet("background: transparent;")
        dwl = QHBoxLayout(self.dailyWindowWrap)
        dwl.setContentsMargins(0, 2, 0, 0)
        dwl.setSpacing(8)
        lb_dw = CaptionLabel("每日时段", self.dailyWindowWrap)
        lb_dw.setFixedWidth(72)
        self.editDailyStart = LineEdit(self.dailyWindowWrap)
        self.editDailyStart.setPlaceholderText("08:00")
        self.editDailyStart.setMaximumWidth(110)
        self.editDailyEnd = LineEdit(self.dailyWindowWrap)
        self.editDailyEnd.setPlaceholderText("23:00")
        self.editDailyEnd.setMaximumWidth(110)
        dwl.addWidget(lb_dw)
        dwl.addWidget(self.editDailyStart)
        dwl.addWidget(CaptionLabel("至", self.dailyWindowWrap))
        dwl.addWidget(self.editDailyEnd)
        dwl.addStretch(1)
        l_open.addWidget(self.dailyWindowWrap)

        open_tip = CaptionLabel("提示：开窗前预登录会自动通过教务响应 Date 头校准本机时钟偏差，避免本机时间慢/快导致错过准点。", c_open)
        open_tip.setWordWrap(True)
        _apply_label_style(open_tip, sec_c)
        self._theme_secs.append(open_tip)
        l_open.addWidget(open_tip)

        # 联动与保护
        c_sw, l_sw = _make_card(vbox, container, "安全保护与联动", text_c, self._theme_hdrs)
        self.swPauseParent = _make_switch_row(
            l_sw, c_sw,
            "抢课运行期间暂停汕大助手后台教务轮询",
            "强烈建议开启，避免课表/成绩后台定时拉取与抢课请求叠加触发高频强制注销",
            sec_c, self._theme_secs,
        )
        self.swAutoSkip = _make_switch_row(
            l_sw, c_sw,
            "自动跳过当前已选课程",
            "进入轮次时查询一次已选结果，避免对已选课程重复发起选课请求",
            sec_c, self._theme_secs,
        )
        self.swAutoFallbackType = _make_switch_row(
            l_sw, c_sw,
            "选课类型未命中时自动检索其他类型",
            "目标指定的选课类型（或指定通选课类别）未查到课程且填写了关键词/编号时，自动依次检索其余类型并锁定提交（选「自动识别」始终全类型检索）",
            sec_c, self._theme_secs,
        )
        self.swNotify = _make_switch_row(
            l_sw, c_sw,
            "桌面置顶通知（命中 / 成功 / 验证码暂停）",
            "通过汕大助手统一通知通道发出提醒",
            sec_c, self._theme_secs,
        )

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.btnSaveSettings = PrimaryPushButton(FIF.SAVE, "保存策略与凭据", container)
        self.btnSaveSettings.clicked.connect(self._on_save_settings)
        btn_row.addWidget(self.btnSaveSettings)
        vbox.addLayout(btn_row)
        vbox.addStretch(1)
        return scroll

    def _on_theme_changed(self):
        _, text_c, sec_c, _ = _theme_colors()
        try:
            self.pillState.refresh_theme()
        except RuntimeError:
            pass
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        for item in self._theme_hdrs:
            hdr, sz = item if isinstance(item, tuple) else (item, 14)
            try:
                _apply_label_style(hdr, text_c, pixel_size=sz)
            except RuntimeError:
                pass
        for lbl in self._theme_secs:
            try:
                _apply_label_style(lbl, sec_c)
            except RuntimeError:
                pass
        if hasattr(self, "_page_manual"):
            try:
                self._page_manual.refresh_theme()
            except RuntimeError:
                pass
        self._refresh_target_table(force=True)
        self._refresh_matched_table(self._matched_rows, force=True)
        self._update_rate_warning()

    def _update_rate_warning(self):
        mode = str(self.cmbRateLimitMode.currentData() or "adaptive") if hasattr(self, "cmbRateLimitMode") else "adaptive"
        val = float(self.spnMinInterval.value())
        p = get_palette()
        warn_c = str(p["warning_fg"])
        sec_c = str(p["subtext"])
        if mode == "adaptive":
            if val < 1.0:
                self.lblRateWarn.setText("当前为「自适应安全限流」：搜课按接口路径端到端节流（保底 0.45s），提交保底 1.2s；触发熔断将自动阶梯退避并上调间隔。")
                _apply_label_style(self.lblRateWarn, warn_c, bold=True)
            else:
                self.lblRateWarn.setText("当前为「自适应安全限流」（推荐）：同接口按响应完成时间端到端节流（读 ≥ 0.45s、写 ≥ 1.2s），支持同类型批量合并查询、跨接口交错与熔断阶梯指数退避自愈。")
                _apply_label_style(self.lblRateWarn, sec_c, bold=False)
        elif mode == "enroll_only":
            if val < 1.2:
                self.lblRateWarn.setText("当前为「高速检索 / 重点限流提交」：只读同接口仍保留 0.35s 防瞬崩底线；提交间隔低于 1.2s 易触发熔断，建议切回「自适应安全限流」。")
                _apply_label_style(self.lblRateWarn, warn_c, bold=True)
            else:
                self.lblRateWarn.setText("当前为「高速检索 / 重点限流提交」：不同接口可零等待切换，同接口保留 0.35s 防瞬崩底线；选退提交按最小间隔串行排队。若反复熔断请切回「自适应安全限流」。")
                _apply_label_style(self.lblRateWarn, sec_c, bold=False)
        elif val < 1.5:
            self.lblRateWarn.setText("风险提示：全部请求固定间隔低于 1.5s 且跨接口串行，建议切至「自适应安全限流」或调高至 ≥ 1.5s。")
            _apply_label_style(self.lblRateWarn, warn_c, bold=True)
        else:
            self.lblRateWarn.setText("当前为「全部请求统一串行限流」（保守固定间隔，按响应完成时间 end-to-start 排队）。")
            _apply_label_style(self.lblRateWarn, sec_c, bold=False)

    def _update_custom_cred_visibility(self):
        src = self.cmbCredSource.currentData() or "shared"
        self.customCredWrap.setVisible(src == "custom")

    def _update_open_time_visibility(self):
        self.scheduleWrap.setVisible(self.swScheduleEnabled.isChecked())
        self.dailyWindowWrap.setVisible(self.swDailyWindow.isChecked())

    def _on_fill_detected_round(self):
        rounds = self.plugin.engine.get_snapshot().get("last_rounds") or []
        if not rounds:
            _toast(self, "尚未检测到轮次，请先点击顶部「检测轮次」", kind="warning")
            return
        picked = None
        for want_status in ("not_started", "open", "preview"):
            for r in rounds:
                if r.get("status") == want_status and (r.get("start_time") or r.get("end_time")):
                    picked = r
                    break
            if picked is not None:
                break
        if picked is None:
            for r in rounds:
                if r.get("start_time") or r.get("end_time"):
                    picked = r
                    break
        if picked is None:
            _toast(self, "已检测到的轮次不包含可解析的具体起止时间", kind="warning")
            return
        if picked.get("start_time"):
            self.editScheduleStart.setText(str(picked["start_time"]))
        if picked.get("end_time"):
            self.editScheduleEnd.setText(str(picked["end_time"]))
        self.swScheduleEnabled.setChecked(True)
        self._update_open_time_visibility()
        _toast(
            self,
            f"已填入轮次「{picked.get('name') or picked.get('term') or '选课轮次'}」时间窗",
            kind="success",
        )

    def _set_combo_data(self, combo: ComboBox, val):
        for i in range(combo.count()):
            if combo.itemData(i) == val:
                combo.setCurrentIndex(i)
                return

    def _load_settings_into_ui(self):
        s: GrabberSettings = self.plugin.settings
        self.swDryRun.blockSignals(True)
        self.swDryRun.setChecked(bool(s.dry_run))
        self.swDryRun.blockSignals(False)

        self._set_combo_data(self.cmbCredSource, s.credential_source)
        self.editCustomUser.setText(s.custom_username)
        self.editCustomPwd.setText(decode_b64(s.custom_password_b64))
        self._update_custom_cred_visibility()

        self._set_combo_data(self.cmbRateLimitMode, s.rate_limit_mode)
        self.spnMinInterval.setValue(float(s.min_request_interval_sec))
        self.spnCycleInterval.setValue(float(s.poll_cycle_interval_sec))
        self.spnRoundWait.setValue(float(s.round_wait_interval_sec))
        self.spnCooldown.setValue(float(s.rate_limit_cooldown_sec))
        self.spnKeepalive.setValue(float(s.keepalive_interval_sec))
        self.editRoundKeyword.setText(s.round_keyword)
        self.swPauseParent.setChecked(bool(s.pause_parent_jw_poll))
        self.swAutoSkip.setChecked(bool(s.auto_skip_already_selected))
        self.swAutoFallbackType.setChecked(bool(s.auto_fallback_course_type))
        self.swNotify.setChecked(bool(s.notify_on_success))

        self.swScheduleEnabled.setChecked(bool(s.schedule_enabled))
        self.editScheduleStart.setText(str(s.schedule_start or ""))
        self.editScheduleEnd.setText(str(s.schedule_end or ""))
        self.spnPreLoginSec.setValue(int(s.pre_login_sec or 90))
        self.swAutoFollowRoundTime.setChecked(bool(s.auto_follow_round_time))
        self.swDailyWindow.setChecked(bool(s.daily_window_enabled))
        self.editDailyStart.setText(str(s.daily_window_start or "08:00"))
        self.editDailyEnd.setText(str(s.daily_window_end or "23:00"))
        self._update_open_time_visibility()
        self._update_rate_warning()

    def _collect_settings_from_ui(self) -> GrabberSettings:
        return GrabberSettings(
            credential_source=str(self.cmbCredSource.currentData() or "shared"),
            custom_username=self.editCustomUser.text().strip(),
            custom_password_b64=encode_b64(self.editCustomPwd.text()),
            dry_run=self.swDryRun.isChecked(),
            rate_limit_mode=str(self.cmbRateLimitMode.currentData() or "adaptive"),
            min_request_interval_sec=float(self.spnMinInterval.value()),
            poll_cycle_interval_sec=float(self.spnCycleInterval.value()),
            round_wait_interval_sec=float(self.spnRoundWait.value()),
            rate_limit_cooldown_sec=float(self.spnCooldown.value()),
            keepalive_interval_sec=float(self.spnKeepalive.value()),
            round_keyword=self.editRoundKeyword.text().strip(),
            pause_parent_jw_poll=self.swPauseParent.isChecked(),
            notify_on_success=self.swNotify.isChecked(),
            auto_skip_already_selected=self.swAutoSkip.isChecked(),
            auto_fallback_course_type=self.swAutoFallbackType.isChecked(),
            schedule_enabled=self.swScheduleEnabled.isChecked(),
            schedule_start=self.editScheduleStart.text().strip(),
            schedule_end=self.editScheduleEnd.text().strip(),
            pre_login_sec=int(self.spnPreLoginSec.value()),
            auto_follow_round_time=self.swAutoFollowRoundTime.isChecked(),
            daily_window_enabled=self.swDailyWindow.isChecked(),
            daily_window_start=self.editDailyStart.text().strip() or "08:00",
            daily_window_end=self.editDailyEnd.text().strip() or "23:00",
        )

    def _on_dry_run_toggled(self, checked: bool):
        self.plugin.settings.dry_run = bool(checked)
        self.plugin.save_settings(self.plugin.settings)
        tip = "已切为试运行模式（只检索匹配不提交）" if checked else "已切为正式抢课模式（命中目标后将自动提交）"
        _toast(self, tip, kind="info" if checked else "warning")

    def _on_save_settings(self):
        new_s = self._collect_settings_from_ui()
        if new_s.schedule_enabled:
            sdt = parse_datetime_str(new_s.schedule_start) if new_s.schedule_start else None
            edt = parse_datetime_str(new_s.schedule_end) if new_s.schedule_end else None
            if new_s.schedule_start and sdt is None:
                _toast(self, "预约开始时间格式无效，请使用 YYYY-MM-DD HH:MM:SS", kind="warning")
                return
            if new_s.schedule_end and edt is None:
                _toast(self, "预约结束时间格式无效，请使用 YYYY-MM-DD HH:MM:SS", kind="warning")
                return
            if sdt is not None and edt is not None and edt <= sdt:
                _toast(self, "预约结束时间必须晚于开始时间", kind="warning")
                return
        if new_s.daily_window_enabled:
            if parse_hm_str(new_s.daily_window_start) is None or parse_hm_str(new_s.daily_window_end) is None:
                _toast(self, "每日开放时段格式无效，请使用 HH:MM（如 08:00 与 23:00）", kind="warning")
                return
        ok, msg = self.plugin.save_settings(new_s)
        _toast(self, msg if ok else f"保存失败：{msg}", kind="success" if ok else "error")

    # ── 目标列表 CRUD ──

    def _build_targets_render_sig(
        self,
        targets: list[GrabTarget],
        states: dict[str, dict[str, Any]],
    ) -> tuple:
        return tuple(
            (
                t.id,
                bool(t.enabled),
                r_idx,
                t.course_type,
                int(t.public_category or 0),
                bool(t.type_locked),
                t.display_course(),
                tuple(t.teachers),
                tuple(t.exclude_teachers),
                t.display_time(),
                "" if t.course_type == "public" else t.department.strip(),
                t.group_tag.strip(),
                t.summary_text(),
                str((states.get(t.id) or {}).get("status") or "pending"),
                str((states.get(t.id) or {}).get("detail") or "").strip(),
                str((states.get(t.id) or {}).get("resolved_type") or ""),
            )
            for r_idx, t in enumerate(targets)
        )

    def _refresh_target_table(
        self,
        target_states: Optional[dict[str, dict[str, Any]]] = None,
        *,
        force: bool = False,
    ):
        targets: list[GrabTarget] = self.plugin.targets
        states = (
            target_states
            if target_states is not None
            else self.plugin.engine.get_snapshot().get("target_states", {})
        )
        self._last_target_states = dict(states)
        sig = self._build_targets_render_sig(targets, states)
        if not force and sig == self._targets_render_sig:
            return
        self._targets_render_sig = sig

        cur_row = self.tableTargets.currentRow()
        pal = get_palette()
        st_color_map = {
            "enrolled": QColor(str(pal["success_fg"])),
            "matched": QColor(str(pal["accent"])),
            "failed": QColor(str(pal["error_fg"])),
            "skipped_group": QColor(str(pal["subtext"])),
            "skipped_already": QColor(str(pal["subtext"])),
            "disabled": QColor(str(pal["subtext"])),
        }
        self.tableTargets.setUpdatesEnabled(False)
        self.tableTargets.blockSignals(True)
        try:
            self.tableTargets.setRowCount(0)
            self.tableTargets.setRowCount(len(targets))
            for r_idx, t in enumerate(targets):
                chk_item = QTableWidgetItem("")
                chk_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                chk_item.setCheckState(Qt.Checked if t.enabled else Qt.Unchecked)
                chk_item.setData(Qt.UserRole, t.id)
                chk_item.setToolTip("勾选启用此目标")
                self.tableTargets.setItem(r_idx, 0, chk_item)

                st_rec = states.get(t.id) or {}
                resolved_type = str(st_rec.get("resolved_type") or "").strip()

                t_lbl = COURSE_TYPE_SHORT_LABELS.get(t.course_type, COURSE_TYPE_LABELS.get(t.course_type, t.course_type))
                if t.course_type == "public" and t.public_category:
                    t_lbl = f"公选·{PUBLIC_CATEGORY_LABELS.get(t.public_category, str(t.public_category))[:4]}"
                type_tip = ""
                if t.type_locked and t.course_type in CONCRETE_COURSE_TYPES:
                    t_lbl = f"🔒 {t_lbl}"
                    type_tip = (
                        f"已锁定为「{COURSE_TYPE_LABELS.get(t.course_type, t.course_type)}」，不再跨类型重探。\n"
                        "如需重新自动识别，请选中后点击「解锁/重识类型」或在编辑窗中改回「自动识别」。"
                    )
                elif resolved_type and resolved_type in COURSE_TYPE_SHORT_LABELS:
                    res_short = COURSE_TYPE_SHORT_LABELS[resolved_type]
                    res_full = COURSE_TYPE_LABELS.get(resolved_type, resolved_type)
                    if t.course_type == "auto":
                        t_lbl = f"自动→{res_short}"
                        type_tip = f"已自动定位至：{res_full}"
                    elif resolved_type != t.course_type:
                        orig_full = COURSE_TYPE_LABELS.get(t.course_type, t.course_type)
                        t_lbl = f"{t_lbl}→{res_short}"
                        type_tip = f"原设定「{orig_full}」未命中，已自动定位至「{res_full}」"

                teacher_txt = " / ".join(t.teachers) if t.teachers else "不限"
                if t.exclude_teachers:
                    teacher_txt += f" (排:{'/'.join(t.exclude_teachers)})"
                cg_parts = []
                if t.course_type != "public" and t.department.strip():
                    cg_parts.append(t.department.strip())
                if t.group_tag.strip():
                    cg_parts.append(f"组:{t.group_tag.strip()}")
                cg_txt = " / ".join(cg_parts) if cg_parts else "—"
                time_txt = t.display_time()

                st_code = str(st_rec.get("status") or "pending")
                st_txt = TARGET_STATUS_LABELS.get(st_code, st_code)
                detail = str(st_rec.get("detail") or "").strip()
                st_item = QTableWidgetItem(st_txt)
                st_item.setTextAlignment(Qt.AlignCenter)
                if st_code in st_color_map:
                    st_item.setForeground(st_color_map[st_code])
                if detail:
                    st_item.setToolTip(detail)

                p_item = QTableWidgetItem(str(r_idx + 1))
                p_item.setTextAlignment(Qt.AlignCenter)
                self.tableTargets.setItem(r_idx, 1, p_item)
                type_item = QTableWidgetItem(t_lbl)
                if type_tip:
                    type_item.setToolTip(type_tip)
                self.tableTargets.setItem(r_idx, 2, type_item)
                course_item = QTableWidgetItem(t.display_course())
                course_item.setToolTip(t.summary_text())
                self.tableTargets.setItem(r_idx, 3, course_item)
                teacher_item = QTableWidgetItem(teacher_txt)
                if teacher_txt:
                    teacher_item.setToolTip(teacher_txt)
                self.tableTargets.setItem(r_idx, 4, teacher_item)
                time_item = QTableWidgetItem(_single_line_text(time_txt))
                if time_txt:
                    time_item.setToolTip(time_txt)
                self.tableTargets.setItem(r_idx, 5, time_item)
                cg_item = QTableWidgetItem(cg_txt)
                if cg_txt and cg_txt != "—":
                    cg_item.setToolTip(cg_txt)
                self.tableTargets.setItem(r_idx, 6, cg_item)
                self.tableTargets.setItem(r_idx, 7, st_item)

            if 0 <= cur_row < len(targets):
                self.tableTargets.selectRow(cur_row)
        finally:
            self.tableTargets.blockSignals(False)
            self.tableTargets.setUpdatesEnabled(True)

    def _on_target_context_menu(self, pos):
        idx = self.tableTargets.indexAt(pos)
        if not idx.isValid():
            return
        row = idx.row()
        if row < 0 or row >= len(self.plugin.targets):
            return
        self.tableTargets.selectRow(row)
        t = self.plugin.targets[row]
        menu = RoundMenu(parent=self)

        def _toggle_enabled():
            self._on_toggle_target_enabled(t.id, not t.enabled)
            self._refresh_target_table(force=True)

        act_toggle = Action(
            FIF.PAUSE if t.enabled else FIF.PLAY,
            "停用此目标" if t.enabled else "启用此目标",
            menu,
        )
        act_toggle.triggered.connect(_toggle_enabled)
        menu.addAction(act_toggle)

        act_edit = Action(FIF.EDIT, "编辑目标", menu)
        act_edit.triggered.connect(self._on_edit_target)
        menu.addAction(act_edit)

        act_unlock = Action(FIF.SYNC, "解锁/重识类型", menu)
        act_unlock.setEnabled(bool(t.type_locked or t.course_type != "auto"))
        act_unlock.triggered.connect(self._on_unlock_target)
        menu.addAction(act_unlock)

        menu.addSeparator()
        act_up = Action(FIF.UP, "上移", menu)
        act_up.setEnabled(row > 0)
        act_up.triggered.connect(lambda: self._on_move_target(-1))
        menu.addAction(act_up)

        act_down = Action(FIF.DOWN, "下移", menu)
        act_down.setEnabled(row < len(self.plugin.targets) - 1)
        act_down.triggered.connect(lambda: self._on_move_target(1))
        menu.addAction(act_down)

        menu.addSeparator()
        act_del = Action(FIF.DELETE, "删除目标", menu)
        act_del.triggered.connect(self._on_delete_target)
        menu.addAction(act_del)

        menu.exec(self.tableTargets.viewport().mapToGlobal(pos))

    def _on_target_item_changed(self, item: QTableWidgetItem):
        if item is None or item.column() != 0:
            return
        tid = str(item.data(Qt.UserRole) or "").strip()
        if not tid:
            return
        self._on_toggle_target_enabled(tid, item.checkState() == Qt.Checked)

    def _on_toggle_target_enabled(self, target_id: str, checked: bool):
        for t in self.plugin.targets:
            if t.id == target_id:
                t.enabled = bool(checked)
                break
        self.plugin.save_targets(self.plugin.targets)
        # 同步渲染签名，避免下一次定时轮询因 enabled 变化而重复重建整表
        self._targets_render_sig = self._build_targets_render_sig(
            self.plugin.targets,
            getattr(self, "_last_target_states", {}),
        )

    def _on_add_from_progress(self):
        picker = ProgressCoursePickerDialog(self.plugin, multi_select=True, parent=self)
        if picker.exec() != QDialog.Accepted:
            return
        prefills = picker.selected_prefills()
        action = picker.selected_action()
        if not prefills:
            return
        if action == "batch":
            for prefill in prefills:
                t = GrabTarget.from_dict(prefill, default_priority=len(self.plugin.targets) + 1)
                t.priority = len(self.plugin.targets) + 1
                self.plugin.targets.append(t)
            self.plugin.save_targets(self.plugin.targets)
            self._refresh_target_table()
            _toast(
                self,
                f"已从学业进度加入 {len(prefills)} 门目标课程（双击可补充期望教师与上课时间）",
                kind="success",
            )
            return
        t = GrabTarget.from_dict(prefills[0], default_priority=len(self.plugin.targets) + 1)
        editor = TargetEditDialog(self.plugin, target=t, parent=self)
        if editor.exec() == QDialog.Accepted:
            nt = editor.result_target()
            if nt is not None:
                nt.priority = len(self.plugin.targets) + 1
                self.plugin.targets.append(nt)
                self.plugin.save_targets(self.plugin.targets)
                self._refresh_target_table()
                _toast(self, f"已添加目标：{nt.display_course()}", kind="success")

    def _on_add_target(self):
        dlg = TargetEditDialog(self.plugin, parent=self)
        if dlg.exec() == QDialog.Accepted:
            t = dlg.result_target()
            if t is not None:
                t.priority = len(self.plugin.targets) + 1
                self.plugin.targets.append(t)
                self.plugin.save_targets(self.plugin.targets)
                self._refresh_target_table()
                _toast(self, f"已添加目标：{t.display_course()}", kind="success")

    def _on_add_from_catalog(self):
        picker = CatalogPickerDialog(self.plugin.api, parent=self)
        if picker.exec() == QDialog.Accepted:
            prefill = picker.selected_prefill()
            if prefill:
                t = GrabTarget.from_dict(prefill, default_priority=len(self.plugin.targets) + 1)
                editor = TargetEditDialog(self.plugin, target=t, parent=self)
                if editor.exec() == QDialog.Accepted:
                    nt = editor.result_target()
                    if nt is not None:
                        nt.priority = len(self.plugin.targets) + 1
                        self.plugin.targets.append(nt)
                        self.plugin.save_targets(self.plugin.targets)
                        self._refresh_target_table()
                        _toast(self, f"已导入目标：{nt.display_course()}", kind="success")

    def _on_edit_target(self):
        row = self.tableTargets.currentRow()
        if row < 0 or row >= len(self.plugin.targets):
            _toast(self, "请先选择一条目标课程", kind="warning")
            return
        cur = self.plugin.targets[row]
        dlg = TargetEditDialog(self.plugin, target=cur, parent=self)
        if dlg.exec() == QDialog.Accepted:
            nt = dlg.result_target()
            if nt is not None:
                nt.priority = row + 1
                self.plugin.targets[row] = nt
                self.plugin.save_targets(self.plugin.targets)
                self._refresh_target_table()
                _toast(self, f"已更新目标：{nt.display_course()}", kind="success")

    def _on_move_target(self, delta: int):
        row = self.tableTargets.currentRow()
        targets = self.plugin.targets
        if row < 0 or row >= len(targets):
            return
        new_row = row + delta
        if new_row < 0 or new_row >= len(targets):
            return
        targets[row], targets[new_row] = targets[new_row], targets[row]
        for idx, t in enumerate(targets, start=1):
            t.priority = idx
        self.plugin.save_targets(targets)
        self._refresh_target_table()
        self.tableTargets.selectRow(new_row)

    def _on_unlock_target(self):
        row = self.tableTargets.currentRow()
        if row < 0 or row >= len(self.plugin.targets):
            _toast(self, "请先选择一条目标课程", kind="warning")
            return
        cur = self.plugin.targets[row]
        ok, msg = self.plugin.unlock_target(cur.id)
        _toast(self, msg, kind="success" if ok else "error")
        self._refresh_target_table(force=True)

    def _on_delete_target(self):
        row = self.tableTargets.currentRow()
        if row < 0 or row >= len(self.plugin.targets):
            return
        removed = self.plugin.targets.pop(row)
        for idx, t in enumerate(self.plugin.targets, start=1):
            t.priority = idx
        self.plugin.save_targets(self.plugin.targets)
        self._refresh_target_table()
        _toast(self, f"已删除：{removed.display_course()}", kind="info")

    # ── 控制动作 ──

    def _on_start_stop_clicked(self):
        if self.plugin.engine.is_running():
            self.plugin.stop_grabber()
            _toast(self, "正在停止抢课任务…", kind="info")
            return
        # 启动前确保当前开关与模式一致
        self.plugin.settings.dry_run = self.swDryRun.isChecked()
        ok, msg = self.plugin.start_grabber()
        _toast(self, msg, kind="success" if ok else "warning")
        self._refresh_from_snapshot()

    def _on_check_rounds(self):
        self.btnCheckRounds.setEnabled(False)
        user, pwd = self.plugin.resolve_credentials()
        if not user or not pwd:
            self.btnCheckRounds.setEnabled(True)
            _toast(self, "未配置可用的教务账号或密码", kind="warning")
            return

        def done(res):
            if self._disposed:
                return
            try:
                self.btnCheckRounds.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(res, Exception):
                _toast(self, f"检测失败：{res}", kind="error")
            elif isinstance(res, dict):
                _toast(self, res.get("message") or "检测完成", kind="success" if res.get("ok") else "error")
            self._refresh_from_snapshot()

        run_bg(lambda: self.plugin.engine.test_connection_and_rounds(user, pwd), "course_grabber_check_rounds", done, log_level=None)

    def _on_reset_states(self):
        self.plugin.engine.reset_target_states()
        self._refresh_from_snapshot()
        _toast(self, "已重置所有目标状态与命中记录", kind="info")

    def _on_clear_logs(self):
        self.plugin.engine.clear_logs()
        self._last_log_sig = (-1, "", "")
        self.txtLogs.clear()

    def _on_manual_enroll_row(self, cand: dict[str, Any]):
        user, pwd = self.plugin.resolve_credentials()
        if not user or not pwd:
            _toast(self, "未配置可用的教务账号或密码", kind="warning")
            return

        def done(res):
            if self._disposed:
                return
            if isinstance(res, Exception):
                _toast(self, f"单次提交异常：{res}", kind="error")
                return
            ok, msg = res
            _toast(self, f"提交结果：{msg}", kind="success" if ok else "warning")
            self._refresh_from_snapshot()

        run_bg(
            lambda: self.plugin.engine.manual_enroll_once(user, pwd, cand, self.plugin.settings.round_keyword),
            "course_grabber_manual_enroll",
            done,
            log_level=None,
        )

    # ── 状态轮询刷新 ──

    def _refresh_from_snapshot(self):
        if self._disposed:
            return
        try:
            snap = self.plugin.engine.get_snapshot()
        except Exception:
            return
        state = str(snap.get("state") or "idle")
        st_label, st_kind = STATE_LABELS.get(state, (state, "muted"))
        self.pillState.set_state(st_label, st_kind)

        msg = str(snap.get("status_msg") or "")
        cd = int(snap.get("cooldown_remaining_sec") or 0)
        open_cd = int(snap.get("open_countdown_sec") or 0)
        if state == "cooldown" and cd > 0:
            msg = f"{msg}（剩余 {cd}s）"
        elif state in ("scheduled_wait", "outside_hours") and open_cd > 0:
            msg = f"{msg} · 倒计时 {_format_countdown(open_cd)}"
        self.lblStatusMsg.setText(msg or st_label)

        user, _pwd = self.plugin.resolve_credentials()
        rd = snap.get("active_round")
        meta_parts = []
        if user:
            meta_parts.append(f"账号：{user}")
        if isinstance(rd, dict) and (rd.get("name") or rd.get("xkid")):
            r_label = str(rd.get("name") or rd.get("xkid", "")[:8])
            tr = str(rd.get("time_range") or "").strip()
            if tr:
                r_label = f"{r_label}（{tr}）"
            meta_parts.append(f"轮次：{r_label}")
        if snap.get("lottery_mode"):
            meta_parts.append("抽签模式(含满员)")
        if snap.get("clock_synced"):
            off = float(snap.get("clock_offset_sec") or 0.0)
            if abs(off) >= 1.5:
                meta_parts.append(f"校时 {off:+.1f}s")
        self.lblMeta.setText(" · ".join(meta_parts))

        stats = snap.get("stats") or {}
        scale = float(snap.get("adaptive_scale") or 1.0)
        backoff_part = f" · 退避 {scale:.1f}×" if scale > 1.0 else ""
        self.lblStats.setText(
            f"轮次 {stats.get('cycle_count', 0)} · "
            f"命中 {stats.get('matched_count', 0)} · "
            f"已抢 {stats.get('enrolled_count', 0)} · "
            f"请求 {stats.get('request_count', 0)} · "
            f"限流 {stats.get('rate_limit_count', 0)} · "
            f"重登 {stats.get('relogin_count', 0)}{backoff_part}"
        )

        running = bool(snap.get("running"))
        self.btnStartStop.setText("停止任务" if running else "开始任务")
        self.btnStartStop.setIcon((FIF.PAUSE if running else FIF.PLAY).icon())
        self.swDryRun.setEnabled(not running)

        self._refresh_target_table(snap.get("target_states") or {})
        self._refresh_matched_table(snap.get("matched_candidates") or [])
        self._refresh_logs(snap.get("logs") or [])

    def _on_manual_enroll_selected(self, row: Optional[int] = None):
        idx = self.tableMatched.currentRow() if row is None else int(row)
        if idx < 0 or idx >= len(self._matched_rows):
            _toast(self, "请先选择一个已命中的候选教学班", kind="warning")
            return
        cand = dict(self._matched_rows[idx])
        if str(cand.get("status") or "") == "已抢到":
            _toast(self, "该教学班已抢到，无需重复提交", kind="info")
            return
        self._on_manual_enroll_row(cand)

    def _on_matched_context_menu(self, pos):
        idx = self.tableMatched.indexAt(pos)
        if not idx.isValid():
            return
        row = idx.row()
        if row < 0 or row >= len(self._matched_rows):
            return
        self.tableMatched.selectRow(row)
        cand = self._matched_rows[row]
        menu = RoundMenu(parent=self)
        act_submit = Action(FIF.SEND, "单次提交此教学班", menu)
        act_submit.setEnabled(str(cand.get("status") or "") != "已抢到")
        act_submit.triggered.connect(lambda: self._on_manual_enroll_selected(row))
        menu.addAction(act_submit)
        menu.exec(self.tableMatched.viewport().mapToGlobal(pos))

    def _refresh_matched_table(self, rows: list[dict[str, Any]], *, force: bool = False):
        if not force and len(rows) == len(self._matched_rows) and rows == self._matched_rows:
            return
        self._matched_rows = [dict(r) for r in rows]
        cur_row = self.tableMatched.currentRow()
        pal = get_palette()
        ok_c = QColor(str(pal["success_fg"]))
        err_c = QColor(str(pal["error_fg"]))
        warn_c = QColor(str(pal["warning_fg"]))
        accent_c = QColor(str(pal["accent"]))
        self.tableMatched.setUpdatesEnabled(False)
        try:
            self.tableMatched.setRowCount(0)
            self.tableMatched.setRowCount(len(self._matched_rows))
            for r_idx, c in enumerate(self._matched_rows):
                ctype = str(c.get("course_type") or "").strip()
                ctype_tip = f"所属选课类型：{COURSE_TYPE_LABELS.get(ctype, ctype)}" if ctype else ""
                code_item = QTableWidgetItem(str(c.get("code") or ""))
                code_item.setTextAlignment(Qt.AlignCenter)
                self.tableMatched.setItem(r_idx, 0, code_item)
                name_item = QTableWidgetItem(str(c.get("name") or ""))
                if ctype_tip:
                    name_item.setToolTip(ctype_tip)
                self.tableMatched.setItem(r_idx, 1, name_item)
                teacher_txt = str(c.get("teacher") or "")
                teacher_item = QTableWidgetItem(teacher_txt)
                if teacher_txt:
                    teacher_item.setToolTip(teacher_txt)
                self.tableMatched.setItem(r_idx, 2, teacher_item)
                raw_time = str(c.get("time_text") or "")
                time_item = QTableWidgetItem(_single_line_text(raw_time))
                if raw_time.strip():
                    time_item.setToolTip(raw_time.strip())
                self.tableMatched.setItem(r_idx, 3, time_item)
                loc = " / ".join(x for x in (str(c.get("department") or ""), str(c.get("location") or "")) if x) or str(c.get("campus") or "")
                loc_item = QTableWidgetItem(_single_line_text(loc))
                if loc.strip():
                    loc_item.setToolTip(loc.strip())
                self.tableMatched.setItem(r_idx, 4, loc_item)
                rem_item = QTableWidgetItem(str(c.get("remaining") or ""))
                rem_item.setTextAlignment(Qt.AlignCenter)
                self.tableMatched.setItem(r_idx, 5, rem_item)
                st_txt = str(c.get("status") or "")
                st_item = QTableWidgetItem(st_txt)
                st_item.setTextAlignment(Qt.AlignCenter)
                if st_txt == "已抢到":
                    st_item.setForeground(ok_c)
                elif "失败" in st_txt or "冲突" in st_txt:
                    st_item.setForeground(err_c)
                elif "满" in st_txt:
                    st_item.setForeground(warn_c)
                elif "命中" in st_txt:
                    st_item.setForeground(accent_c)
                tips = []
                if ctype_tip:
                    tips.append(ctype_tip)
                if st_txt != "已抢到":
                    tips.append("双击该行或点击右上角「单次提交选中班」提交")
                if tips:
                    st_item.setToolTip("\n".join(tips))
                self.tableMatched.setItem(r_idx, 6, st_item)
            if 0 <= cur_row < len(self._matched_rows):
                self.tableMatched.selectRow(cur_row)
        finally:
            self.tableMatched.setUpdatesEnabled(True)

    def _refresh_logs(self, logs: list[dict[str, str]]):
        if not logs:
            sig = (0, "", "")
            if sig != self._last_log_sig:
                self._last_log_sig = sig
                self.txtLogs.clear()
            return
        last = logs[-1]
        sig = (len(logs), str(last.get("time") or ""), str(last.get("message") or ""))
        if sig == self._last_log_sig:
            return
        self._last_log_sig = sig
        lines = [f"[{e.get('time', '')}] [{e.get('level', 'INFO')}] {e.get('message', '')}" for e in logs]
        self.txtLogs.setPlainText("\n".join(lines))
        sb = self.txtLogs.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    def closeEvent(self, event):
        self._disposed = True
        if hasattr(self, "_page_manual"):
            try:
                self._page_manual.dispose()
            except Exception:
                pass
        timer = getattr(self, "_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
        super().closeEvent(event)
