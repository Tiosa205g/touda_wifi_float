"""新用户引导与快速上手页面 — 分步配置校园网、WebVPN、外观习惯并介绍核心交互"""

import base64
import os
import webbrowser
from typing import Callable, Optional

import pyotp
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    FluentIcon as FIF,
    HorizontalSeparator,
    IconWidget,
    InfoBar,
    LineEdit,
    PasswordLineEdit,
    PopupTeachingTip,
    PrimaryPushButton,
    ProgressBar,
    PushButton,
    ScrollArea,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
    TeachingTipTailPosition,
    TransparentPushButton,
    setFont,
)

from src.config import CfgParse
from src.logging_config import is_source, logger
from ui.components.frameless_dialog import pick_accent_color
from ui.components.settings_cards import (
    AccentSwatchDot,
    FormFieldRow,
    PageHeader,
    StatusPill,
    ThemedCardWidget,
    theme_palette,
)
from ui.components.waterball import WaterBall
from ui.skins import list_skins
from ui.theme import (
    ACCENT_MODE_OPTIONS,
    DEFAULT_ACCENT_MODE,
    DEFAULT_COLOR_SCHEME,
    DEFAULT_CUSTOM_ACCENT,
    apply_app_theme,
    get_current_accent_mode,
    get_current_custom_accent,
    list_color_schemes,
    normalize_accent_mode,
    normalize_color_scheme,
    normalize_hex_color,
    resolve_effective_accent,
)


def _b64_decode(s: str) -> str:
    try:
        return base64.b64decode(s.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""


def _b64_encode(s: str) -> str:
    try:
        return base64.b64encode(s.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""


def _parse_bool(val, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() == "true"


def is_first_run_guide_needed(config_dir: str) -> bool:
    """判断是否需要为新用户默认展示设置引导。

    仅当 [guide].completed 不为 True 且 account_0 尚未填写账号时返回 True，
    避免打扰已经配置过账号的老用户。
    """
    try:
        main_path = os.path.join(config_dir, "main.toml")
        if os.path.exists(main_path):
            main_cfg = CfgParse(main_path)
            if _parse_bool(main_cfg.get("guide", "completed", False), False):
                return False
            # 仅校外代理模式或已配置 WebVPN 凭据的用户同样视为已完成首启配置
            net_mode = str(main_cfg.get("network", "mode", "auto") or "auto").strip().lower()
            if net_mode == "proxy_only":
                return False
            vpn_name = str(main_cfg.get("webvpn", "name", "") or "").strip()
            vpn_key = str(main_cfg.get("webvpn", "key", "") or "").strip()
            if vpn_name and vpn_key:
                return False

        acc0_path = os.path.join(config_dir, "account_0.toml")
        if os.path.exists(acc0_path):
            acc0_cfg = CfgParse(acc0_path)
            name = str(acc0_cfg.get("setting", "name", "") or "").strip()
            if name:
                return False
        return True
    except Exception:
        return False


class _StepPill(QWidget):
    """顶部步骤条单个可点击步骤按钮"""

    clicked = Signal(int)

    def __init__(self, index: int, title: str, parent=None):
        super().__init__(parent)
        self._index = index
        self._active = False
        self._done = False
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setObjectName(f"guideStepPill_{index}")

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(8)

        self.badgeLabel = CaptionLabel(str(index + 1), self)
        self.badgeLabel.setFixedSize(22, 22)
        self.badgeLabel.setAlignment(Qt.AlignCenter)
        self.textLabel = BodyLabel(title, self)

        lay.addWidget(self.badgeLabel)
        lay.addWidget(self.textLabel, 1)
        self.refresh_theme()

    def set_state(self, active: bool, done: bool):
        self._active = active
        self._done = done
        self.badgeLabel.setText("✓" if (done and not active) else str(self._index + 1))
        self.refresh_theme()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self._index)
            event.accept()

    def refresh_theme(self):
        p = theme_palette()
        if self._active:
            bg, bd, fg = p["accent_bg"], p["accent_border"], p["accent"]
            badge_bg, badge_fg = p["accent"], "#ffffff" if not p["dark"] else "#101418"
        elif self._done:
            bg, bd, fg = p["success_bg"], p["success_border"], p["success_fg"]
            badge_bg, badge_fg = p["success_fg"], "#ffffff" if not p["dark"] else "#101418"
        else:
            bg, bd, fg = p["surface_alt"], p["surface_border"], p["subtext"]
            badge_bg, badge_fg = p["muted_bg"], p["subtext"]

        self.setStyleSheet(
            f"#{self.objectName()} {{ background: {bg}; border: 1px solid {bd}; border-radius: 10px; }}"
        )
        self.badgeLabel.setStyleSheet(
            f"QLabel {{ background: {badge_bg}; color: {badge_fg}; border-radius: 11px; "
            f"font-size: 11px; font-weight: bold; }}"
        )
        weight = "600" if self._active else "500"
        self.textLabel.setStyleSheet(
            f"QLabel {{ color: {fg}; background: transparent; font-weight: {weight}; font-size: 13px; }}"
        )


class _AutoHeightStackedWidget(QStackedWidget):
    """按当前可见页动态计算尺寸的 QStackedWidget，避免矮页面被最高页撑出空白"""

    def sizeHint(self):
        cur = self.currentWidget()
        return cur.sizeHint() if cur is not None else super().sizeHint()

    def minimumSizeHint(self):
        cur = self.currentWidget()
        return cur.minimumSizeHint() if cur is not None else super().minimumSizeHint()


class _GuideExtensionSection(QWidget):
    """嵌入引导步骤内部的插件额外配置区块（支持折叠/展开与主题同步）"""

    def __init__(
        self,
        title: str,
        ext_widget: QWidget,
        subtitle: str = "",
        icon=None,
        collapsible: bool = True,
        expanded: bool = True,
        header_actions: Optional[list] = None,
        on_height_changed: Optional[Callable[[], None]] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setObjectName("guideExtSection")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._ext_widget = ext_widget
        self._collapsible = bool(collapsible)
        self._expanded = True if not self._collapsible else bool(expanded)
        self._on_height_changed = on_height_changed
        self._has_subtitle = bool((subtitle or "").strip())

        outer = QVBoxLayout(self)
        outer.setContentsMargins(14, 10, 14, 10)
        outer.setSpacing(8)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)

        ic = IconWidget(icon or FIF.DEVELOPER_TOOLS, self)
        ic.setFixedSize(16, 16)
        head.addWidget(ic)

        self.titleLabel = StrongBodyLabel(title, self)
        setFont(self.titleLabel, 14, QFont.Weight.DemiBold)
        head.addWidget(self.titleLabel)

        self.headerPill: Optional[StatusPill] = None
        if callable(getattr(ext_widget, "get_header_status", None)):
            self.headerPill = StatusPill("", "muted", self)
            head.addWidget(self.headerPill)

        head.addStretch(1)

        for act in header_actions or []:
            if isinstance(act, QWidget):
                act.setParent(self)
                head.addWidget(act)

        self.btnToggle: Optional[TransparentPushButton] = None
        if self._collapsible:
            self.btnToggle = TransparentPushButton(FIF.UP, "收起", self)
            self.btnToggle.clicked.connect(self.toggle_expanded)
            head.addWidget(self.btnToggle)

        outer.addLayout(head)

        self._collapsedHint = CaptionLabel((subtitle or "").strip(), self)
        self._collapsedHint.setWordWrap(True)
        outer.addWidget(self._collapsedHint)

        self._body = QWidget(self)
        self._body.setStyleSheet("background: transparent;")
        body_lay = QVBoxLayout(self._body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(8)
        body_lay.addWidget(HorizontalSeparator(self._body))
        ext_widget.setParent(self._body)
        body_lay.addWidget(ext_widget)
        outer.addWidget(self._body)

        self._apply_expanded_ui()
        self.refresh_theme()

    def is_expanded(self) -> bool:
        return self._expanded

    def _apply_expanded_ui(self):
        self._body.setVisible(self._expanded)
        self._collapsedHint.setVisible((not self._expanded) and self._has_subtitle)
        if self.btnToggle is not None:
            if self._expanded:
                self.btnToggle.setIcon(FIF.UP)
                self.btnToggle.setText("收起")
            else:
                self.btnToggle.setIcon(FIF.DOWN)
                self.btnToggle.setText("展开配置")

    def set_expanded(self, expanded: bool):
        if not self._collapsible:
            return
        new_val = bool(expanded)
        if new_val == self._expanded:
            return
        self._expanded = new_val
        self._apply_expanded_ui()
        lay = self.layout()
        if lay is not None:
            lay.invalidate()
            lay.activate()
        self.updateGeometry()
        self.adjustSize()
        if callable(self._on_height_changed):
            try:
                self._on_height_changed()
            except Exception:
                pass

    def toggle_expanded(self):
        self.set_expanded(not self._expanded)

    def refresh_theme(self):
        p = theme_palette()
        self.setStyleSheet(
            f"#guideExtSection {{ background: {p['surface_alt']}; "
            f"border: 1px solid {p['surface_border']}; border-radius: 10px; }}"
        )
        if self.headerPill is not None:
            self.headerPill.refresh_theme()
        fn = getattr(self._ext_widget, "refresh_theme", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                logger.exception("引导扩展区块 refresh_theme 异常")


class GuideInterface(ScrollArea):
    """新用户引导页面：实时配置进度 + 4步交互向导 + 悬浮球交互教学"""

    _STEP_IDS = ("wifi", "webvpn", "appearance", "usage")

    navigateRequested = Signal(str)  # 请求跳转到指定设置页 objectName
    configChanged = Signal()         # 在向导中保存配置后通知其他设置页同步刷新
    guideFinished = Signal()         # 用户完成或跳过引导时触发

    def __init__(
        self,
        parent=None,
        version: str = "v1.0.0",
        config_dir_getter: Optional[Callable[[], str]] = None,
        host=None,
        pm=None,
    ):
        super().__init__(parent)
        self._version = version
        self._get_config_dir = config_dir_getter or (
            lambda: os.path.join(os.getcwd(), "config")
        )
        self._host = host
        self._pm = pm
        self._current_step = 0
        self._syncing = False
        self._ext_containers: dict[str, QWidget] = {}
        self._step_extensions: dict[str, list[dict]] = {sid: [] for sid in self._STEP_IDS}
        self._plugin_sig: list[tuple[str, int]] = []
        self._plugin_chips: dict[str, StatusPill] = {}
        self._prefSections: list[QWidget] = []

        self.scrollWidget = QWidget()
        self.scrollWidget.setObjectName("guideScrollContent")
        self.scrollWidget.setStyleSheet("#guideScrollContent { background: transparent; }")
        self.vLayout = QVBoxLayout(self.scrollWidget)
        self.vLayout.setContentsMargins(32, 12, 32, 14)
        self.vLayout.setSpacing(10)
        self.setWidget(self.scrollWidget)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        try:
            self.viewport().setStyleSheet("background: transparent;")
            self.setAttribute(Qt.WA_NativeWindow, False)
            self.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
            self.scrollWidget.setAttribute(Qt.WA_NativeWindow, False)
            self.viewport().setAttribute(Qt.WA_NativeWindow, False)
        except Exception:
            pass

        self._build_ui()
        self.refresh_state()

    def _main_cfg(self) -> CfgParse:
        return CfgParse(os.path.join(self._get_config_dir(), "main.toml"))

    def _acc0_path(self) -> str:
        return os.path.join(self._get_config_dir(), "account_0.toml")

    def _build_ui(self):
        # ── 顶部标题区 ──
        self.pageHeader = PageHeader(
            "快速上手与新手引导",
            "跟随 4 个步骤完成校园网账号、WebVPN 与个性化设置，1 分钟即可投入使用",
            self.scrollWidget,
        )
        self.guideStatusPill = StatusPill("待完成引导", "info", self.pageHeader)
        self.btnSkipGuide = TransparentPushButton("跳过引导", self.pageHeader)
        self.btnSkipGuide.clicked.connect(self.mark_completed)
        self.pageHeader.add_right_widget(self.guideStatusPill)
        self.pageHeader.add_right_widget(self.btnSkipGuide)
        self.vLayout.addWidget(self.pageHeader)

        # ── 欢迎与配置完成度卡片 ──
        self.heroCard = ThemedCardWidget(self.scrollWidget)
        hl = QHBoxLayout(self.heroCard)
        hl.setContentsMargins(16, 10, 16, 10)
        hl.setSpacing(14)

        self.previewBall = WaterBall(56, parent=self.heroCard)
        self.previewBall.setFixedSize(56, 56)
        self.previewBall.set_progress(76)
        hl.addWidget(self.previewBall, 0, Qt.AlignVCenter)

        heroMid = QVBoxLayout()
        heroMid.setContentsMargins(0, 0, 0, 0)
        heroMid.setSpacing(4)

        titleRow = QHBoxLayout()
        titleRow.setSpacing(10)
        self.lblWelcome = StrongBodyLabel("欢迎使用 Touda WiFi 悬浮球", self.heroCard)
        setFont(self.lblWelcome, 16, QFont.Weight.Bold)
        self.versionPill = StatusPill(self._version, "muted", self.heroCard)
        titleRow.addWidget(self.lblWelcome)
        titleRow.addWidget(self.versionPill)
        titleRow.addStretch(1)
        heroMid.addLayout(titleRow)

        self.lblProgressDesc = CaptionLabel("", self.heroCard)
        self.lblProgressDesc.setWordWrap(True)
        heroMid.addWidget(self.lblProgressDesc)

        self.progressBar = ProgressBar(self.heroCard)
        self.progressBar.setRange(0, 100)
        self.progressBar.setFixedHeight(6)
        heroMid.addWidget(self.progressBar)

        self._chipsRow = QHBoxLayout()
        self._chipsRow.setSpacing(8)
        self.chipWifi = StatusPill("校园网账号: 未配置", "warning", self.heroCard)
        self.chipVpn = StatusPill("WebVPN: 未配置(可选)", "muted", self.heroCard)
        self.chipSkin = StatusPill("外观: 水晶球", "info", self.heroCard)
        self._chipsRow.addWidget(self.chipWifi)
        self._chipsRow.addWidget(self.chipVpn)
        self._chipsRow.addWidget(self.chipSkin)
        self._chipsRow.addStretch(1)
        heroMid.addLayout(self._chipsRow)

        hl.addLayout(heroMid, 1)
        self.vLayout.addWidget(self.heroCard)

        # ── 步骤导航条（固定 4 步） ──
        stepBar = QWidget(self.scrollWidget)
        stepBar.setStyleSheet("background: transparent;")
        sbl = QHBoxLayout(stepBar)
        sbl.setContentsMargins(0, 0, 0, 0)
        sbl.setSpacing(10)
        self.stepPills: list[_StepPill] = []
        for idx, title in enumerate(("校园网账号", "WebVPN (可选)", "外观与偏好", "悬浮球玩法")):
            pill = _StepPill(idx, title, stepBar)
            pill.clicked.connect(self.set_step)
            sbl.addWidget(pill, 1)
            self.stepPills.append(pill)
        self.vLayout.addWidget(stepBar)

        # ── 步骤内容卡片 ──
        self.wizardCard = ThemedCardWidget(self.scrollWidget)
        wl = QVBoxLayout(self.wizardCard)
        wl.setContentsMargins(18, 12, 18, 12)
        wl.setSpacing(8)

        self.stack = _AutoHeightStackedWidget(self.wizardCard)
        self.stack.setStyleSheet("background: transparent;")
        self.stack.addWidget(self._build_step_wifi())
        self.stack.addWidget(self._build_step_webvpn())
        self.stack.addWidget(self._build_step_appearance())
        self.stack.addWidget(self._build_step_usage())
        wl.addWidget(self.stack)

        self.vLayout.addWidget(self.wizardCard)
        self.vLayout.addStretch(1)
        self._rebuild_plugin_extensions(force=True)
        self.set_step(0)

    def _create_ext_container(self, step_id: str, parent: QWidget) -> QWidget:
        container = QWidget(parent)
        container.setStyleSheet("background: transparent;")
        c_lay = QVBoxLayout(container)
        c_lay.setContentsMargins(0, 4, 0, 0)
        c_lay.setSpacing(8)
        container.hide()
        self._ext_containers[step_id] = container
        return container

    def _sync_stack_size(self):
        """按当前步骤页的真实内容高度精确设置堆叠容器高度，消除多余留白"""
        cur = self.stack.currentWidget()
        for i in range(self.stack.count()):
            w = self.stack.widget(i)
            if w is cur:
                w.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            else:
                w.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        if cur is not None:
            if 0 <= self._current_step < len(self._STEP_IDS):
                ext_box = self._ext_containers.get(self._STEP_IDS[self._current_step])
                if ext_box is not None and not ext_box.isHidden():
                    ext_lay = ext_box.layout()
                    if ext_lay is not None:
                        ext_lay.invalidate()
                        ext_lay.activate()
                    ext_box.updateGeometry()
            avail_w = max(560, self.wizardCard.width() - 40)
            lay = cur.layout()
            if lay is not None:
                lay.invalidate()
                lay.activate()
                if lay.hasHeightForWidth():
                    h = lay.totalHeightForWidth(avail_w)
                else:
                    h = cur.sizeHint().height()
            else:
                h = cur.sizeHint().height()
            self.stack.setFixedHeight(max(120, h))
        self.stack.updateGeometry()
        self.wizardCard.updateGeometry()
        self.wizardCard.adjustSize()
        self.scrollWidget.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        self._call_step_ext_hook(self._current_step, "on_enter")
        if self._current_step == 1:
            self._update_totp_preview(self.editVpnKey.text())
        self._sync_stack_size()

    def hideEvent(self, event):
        if getattr(self, "_otp_timer", None) is not None and self._otp_timer.isActive():
            self._otp_timer.stop()
        self._call_step_ext_hook(self._current_step, "on_leave")
        super().hideEvent(event)

    def cleanup(self):
        """关闭设置窗口时释放动画与插件扩展区块资源（如轮询定时器）"""
        try:
            if getattr(self, "_otp_timer", None) is not None and self._otp_timer.isActive():
                self._otp_timer.stop()
        except Exception:
            pass
        try:
            if getattr(self, "previewBall", None) is not None:
                self.previewBall.stop_animation()
        except Exception:
            pass
        for exts in self._step_extensions.values():
            for ext in list(exts):
                w = ext.get("ext_widget")
                self._safe_widget_call(w, "on_leave")
                self._safe_widget_call(w, "cleanup")

    @staticmethod
    def _safe_widget_call(widget, method_name: str, *args, default=None):
        if widget is None:
            return default
        fn = getattr(widget, method_name, None)
        if not callable(fn):
            return default
        try:
            return fn(*args)
        except Exception:
            logger.exception(f"引导扩展区块调用 {method_name} 异常")
            return default

    def _call_step_ext_hook(self, step_index: int, method_name: str):
        if 0 <= step_index < len(self._STEP_IDS):
            sid = self._STEP_IDS[step_index]
            for ext in self._step_extensions.get(sid, []):
                self._safe_widget_call(ext.get("ext_widget"), method_name)

    def _get_guide_providers(self) -> list[dict]:
        pm = self._pm
        if pm is None:
            return []
        getter = getattr(pm, "get_guide_providers", None)
        if not callable(getter):
            return []
        try:
            res = getter()
            return list(res) if res else []
        except Exception:
            logger.exception("获取新手引导扩展插件列表失败")
            return []

    def sync_plugin_extensions(self):
        """检测已启用引导扩展插件是否变化；若有变化则重建步骤内嵌扩展区块"""
        self._rebuild_plugin_extensions(force=False)

    def get_step_extensions(self, step_id: str) -> list[dict]:
        """返回指定步骤下挂载的插件扩展条目快照"""
        return list(self._step_extensions.get(step_id, []))

    def _rebuild_plugin_extensions(self, force: bool = False):
        providers = self._get_guide_providers()
        sig = [(str(p.get("id") or ""), id(p.get("object"))) for p in providers]
        if not force and sig == self._plugin_sig:
            return
        self._plugin_sig = sig

        # 清理旧扩展区块
        for sid, exts in self._step_extensions.items():
            container = self._ext_containers.get(sid)
            c_lay = container.layout() if container is not None else None
            for ext in exts:
                w = ext.get("ext_widget")
                self._safe_widget_call(w, "on_leave")
                self._safe_widget_call(w, "cleanup")
                sec = ext.get("section")
                if sec is not None:
                    if c_lay is not None:
                        c_lay.removeWidget(sec)
                    sec.hide()
                    sec.deleteLater()
            exts.clear()
            if container is not None:
                container.hide()

        for chip in self._plugin_chips.values():
            self._chipsRow.removeWidget(chip)
            chip.hide()
            chip.deleteLater()
        self._plugin_chips.clear()

        chip_insert_idx = 2  # 插入在 chipWifi、chipVpn 之后，chipSkin 之前
        context_base = {
            "parent": self.stack,
            "guide": self,
            "config_dir": self._get_config_dir(),
            "has_step_input": self._has_webvpn_inputs,
            "get_step_credentials": self._get_guide_stu_credentials,
            "save_step_credentials": self._save_vpn_account_only,
            "save_step_config": lambda: self._save_vpn_config(
                show_warning=True, show_success_toast=False
            ),
            "on_state_changed": self._on_plugin_ext_state_changed,
            "on_height_changed": self._sync_stack_size,
        }

        collected: list[tuple[int, int, str, str, dict]] = []
        for idx, prov in enumerate(providers):
            pid = str(prov.get("id") or "")
            pname = str(prov.get("name") or pid or "插件")
            obj = prov.get("object")
            try:
                spec = obj.get_guide_section(dict(context_base))
            except Exception:
                logger.exception(f"插件 {pid} 的 get_guide_section 异常")
                continue
            if not isinstance(spec, dict):
                continue
            ext_widget = spec.get("widget")
            if not isinstance(ext_widget, QWidget):
                continue
            try:
                order = int(spec.get("order", 100))
            except Exception:
                order = 100
            collected.append((order, idx, pid, pname, spec))

        collected.sort(key=lambda item: (item[0], item[1]))

        for _order, _idx, pid, pname, spec in collected:
            ext_widget = spec["widget"]
            raw_id = str(spec.get("id") or pid or pname).strip() or "plugin_ext"
            target_step = str(spec.get("step") or "webvpn").strip()
            if target_step not in self._ext_containers:
                target_step = "webvpn"

            container = self._ext_containers[target_step]
            section = _GuideExtensionSection(
                title=str(spec.get("title") or f"额外配置 · {pname}").strip(),
                ext_widget=ext_widget,
                subtitle=str(spec.get("subtitle") or "").strip(),
                icon=spec.get("icon"),
                collapsible=bool(spec.get("collapsible", True)),
                expanded=bool(spec.get("expanded", True)),
                header_actions=spec.get("header_actions") or [],
                on_height_changed=self._sync_stack_size,
                parent=container,
            )
            container.layout().addWidget(section)
            container.show()

            self._step_extensions[target_step].append({
                "id": raw_id,
                "plugin_id": pid,
                "step": target_step,
                "section": section,
                "ext_widget": ext_widget,
            })

            if callable(getattr(ext_widget, "get_status_chip", None)):
                chip = StatusPill("", "muted", self.heroCard)
                self._chipsRow.insertWidget(chip_insert_idx, chip)
                chip_insert_idx += 1
                self._plugin_chips[raw_id] = chip

        self._update_plugin_indicators()
        self._sync_stack_size()
        if self.isVisible():
            self._call_step_ext_hook(self._current_step, "on_enter")

    def _update_plugin_indicators(self):
        """刷新所有插件扩展区块的标题徽章与顶部欢迎卡片状态芯片"""
        for exts in self._step_extensions.values():
            for ext in exts:
                w = ext.get("ext_widget")
                sec: Optional[_GuideExtensionSection] = ext.get("section")
                if sec is not None and sec.headerPill is not None:
                    res = self._safe_widget_call(w, "get_header_status")
                    if isinstance(res, tuple) and len(res) >= 2:
                        sec.headerPill.set_state(str(res[0]), str(res[1]))
                        sec.headerPill.show()
                    else:
                        sec.headerPill.hide()
                chip = self._plugin_chips.get(ext["id"])
                if chip is not None:
                    res = self._safe_widget_call(w, "get_status_chip")
                    if isinstance(res, tuple) and len(res) >= 2:
                        chip.set_state(str(res[0]), str(res[1]))
                        chip.show()
                    else:
                        chip.hide()

    def _on_plugin_ext_state_changed(self):
        """插件扩展内部状态变化后，同步刷新徽章与当前页高度"""
        self._update_plugin_indicators()
        self._sync_stack_size()

    # ── Step 1: 校园网账号 ──
    def _build_step_wifi(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        head = QHBoxLayout()
        self._titleWifi = StrongBodyLabel("第 1 步 · 配置校园网主账号 (account_0)", page)
        setFont(self._titleWifi, 15, QFont.Weight.DemiBold)
        self.lblWifiSavedState = StatusPill("尚未填写", "warning", page)
        head.addWidget(self._titleWifi)
        head.addStretch(1)
        head.addWidget(self.lblWifiSavedState)
        lay.addLayout(head)

        desc = CaptionLabel(
            "填写你的汕大校园网账号（一般为学号，如 24sanzhang）与密码。保存后软件启动即自动登录，并在悬浮球实时显示已用/剩余流量。",
            page,
        )
        desc.setWordWrap(True)
        lay.addWidget(desc)

        # 校外网络自动感知提示横幅（校内隐藏）
        self.offCampusBanner = QWidget(page)
        self.offCampusBanner.setObjectName("guideOffCampusBanner")
        self.offCampusBanner.setAttribute(Qt.WA_StyledBackground, True)
        oc_lay = QHBoxLayout(self.offCampusBanner)
        oc_lay.setContentsMargins(12, 8, 12, 8)
        oc_lay.setSpacing(10)
        self.pillOffCampus = StatusPill("校外网络", "info", self.offCampusBanner)
        self.lblOffCampusBanner = CaptionLabel("", self.offCampusBanner)
        self.lblOffCampusBanner.setWordWrap(True)
        oc_lay.addWidget(self.pillOffCampus, 0, Qt.AlignVCenter)
        oc_lay.addWidget(self.lblOffCampusBanner, 1)
        p = theme_palette()
        self.offCampusBanner.setStyleSheet(
            f"#guideOffCampusBanner {{ background: {p['accent_bg']}; "
            f"border: 1px solid {p['accent_border']}; border-radius: 8px; }}"
        )
        self.lblOffCampusBanner.setStyleSheet(f"color: {p['text']}; background: transparent;")
        self.offCampusBanner.hide()
        lay.addWidget(self.offCampusBanner)

        self.editWifiName = LineEdit(page)
        self.editWifiName.setPlaceholderText("请输入校园网账号（如 24sanzhang）")
        self.editWifiName.setClearButtonEnabled(True)
        lay.addWidget(FormFieldRow("校园网账号", self.editWifiName, 96, parent=page))

        self.editWifiPwd = PasswordLineEdit(page)
        self.editWifiPwd.setPlaceholderText("请输入校园网登录密码")
        self.editWifiName.returnPressed.connect(self.editWifiPwd.setFocus)
        self.editWifiPwd.returnPressed.connect(self._on_save_wifi_and_next)
        lay.addWidget(FormFieldRow("校园网密码", self.editWifiPwd, 96, parent=page))

        lay.addWidget(self._create_ext_container("wifi", page))

        lay.addSpacing(4)
        lay.addWidget(HorizontalSeparator(page))
        btnRow = QHBoxLayout()
        btnRow.setSpacing(10)
        btnManageAcc = TransparentPushButton(FIF.PEOPLE, "管理多个账号", page)
        btnManageAcc.clicked.connect(lambda: self.navigateRequested.emit("accountsInterface"))
        self.btnSaveWifiStep = PrimaryPushButton(FIF.RIGHT_ARROW, "保存并下一步", page)
        self.btnSaveWifiStep.clicked.connect(self._on_save_wifi_and_next)
        btnSkip1 = PushButton("先跳过这步", page)
        btnSkip1.clicked.connect(lambda: self.set_step(1))
        btnRow.addWidget(btnManageAcc)
        btnRow.addStretch(1)
        btnRow.addWidget(btnSkip1)
        btnRow.addWidget(self.btnSaveWifiStep)
        lay.addLayout(btnRow)
        return page

    # ── Step 2: WebVPN ──
    def _build_step_webvpn(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        head = QHBoxLayout()
        self._titleWebvpn = StrongBodyLabel("第 2 步 · 配置 WebVPN（校外访问校园网，可选）", page)
        setFont(self._titleWebvpn, 15, QFont.Weight.DemiBold)
        self.btnFillSameUser = TransparentPushButton(FIF.SYNC, "填入相同学号和密码", page)
        self.btnFillSameUser.clicked.connect(self._copy_wifi_user_to_vpn)
        head.addWidget(self._titleWebvpn)
        head.addStretch(1)
        head.addWidget(self.btnFillSameUser)
        lay.addLayout(head)

        desc = CaptionLabel(
            "填写后可在校外免扫码一键登录 WebVPN、自动转换剪贴板链接、生成 6 位动态口令。不需要可点击下方「跳过」。",
            page,
        )
        desc.setWordWrap(True)
        lay.addWidget(desc)

        self.editVpnName = LineEdit(page)
        self.editVpnName.setPlaceholderText("WebVPN 用户名（通常为学号，如 24sanzhang）")
        self.editVpnName.setClearButtonEnabled(True)
        self.editVpnName.textChanged.connect(self._on_webvpn_inputs_changed)
        lay.addWidget(FormFieldRow("用户名", self.editVpnName, 96, parent=page))

        self.editVpnPwd = PasswordLineEdit(page)
        self.editVpnPwd.setPlaceholderText("WebVPN 登录密码")
        self.editVpnPwd.textChanged.connect(self._on_webvpn_inputs_changed)
        lay.addWidget(FormFieldRow("密码", self.editVpnPwd, 96, parent=page))

        self.editVpnKey = LineEdit(page)
        self.editVpnKey.setPlaceholderText("数盾动态口令密钥 (Base32)，如 JBSWY3DPEHPK3PXP")
        self.editVpnKey.setClearButtonEnabled(True)
        self.editVpnKey.textChanged.connect(self._update_totp_preview)
        self.editVpnKey.textChanged.connect(self._on_webvpn_inputs_changed)
        self.editVpnName.returnPressed.connect(self.editVpnPwd.setFocus)
        self.editVpnPwd.returnPressed.connect(self.editVpnKey.setFocus)
        self.editVpnKey.returnPressed.connect(self._on_save_vpn_and_next)
        lay.addWidget(FormFieldRow("数盾密钥", self.editVpnKey, 96, parent=page))

        self._otp_timer = QTimer(self)
        self._otp_timer.setSingleShot(True)
        self._otp_timer.setTimerType(Qt.PreciseTimer)
        self._otp_timer.timeout.connect(self._tick_totp_preview)

        otpRow = QHBoxLayout()
        otpRow.setContentsMargins(108, 0, 0, 0)
        otpRow.setSpacing(8)
        self.lblOtpPreview = StatusPill("输入密钥后可实时验证 6 位动态口令", "muted", page)
        self.btnCopyVpnOtp = TransparentPushButton(FIF.COPY, "复制口令", page)
        self.btnCopyVpnOtp.setEnabled(False)
        self.btnCopyVpnOtp.clicked.connect(self._copy_vpn_otp)
        otpRow.addWidget(self.lblOtpPreview)
        otpRow.addWidget(self.btnCopyVpnOtp)
        otpRow.addStretch(1)
        lay.addLayout(otpRow)

        vpnHelperRow = QHBoxLayout()
        vpnHelperRow.setContentsMargins(108, 0, 0, 0)
        vpnHelperRow.setSpacing(8)
        self.btnOpenWebVpn = TransparentPushButton(FIF.GLOBE, "打开 WebVPN", page)
        self.btnOpenWebVpn.clicked.connect(self._open_webvpn_portal)
        self.btnImportVpnKey = TransparentPushButton(FIF.QRCODE, "扫码 / 链接导入", page)
        self.btnImportVpnKey.clicked.connect(self._on_import_vpn_key)
        self.btnVpnKeyHelp = TransparentPushButton(FIF.HELP, "如何获取数盾密钥？", page)
        self.btnVpnKeyHelp.clicked.connect(self._show_vpn_key_tip)
        vpnHelperRow.addWidget(self.btnOpenWebVpn)
        vpnHelperRow.addWidget(self.btnImportVpnKey)
        vpnHelperRow.addWidget(self.btnVpnKeyHelp)
        vpnHelperRow.addStretch(1)
        lay.addLayout(vpnHelperRow)

        lay.addWidget(self._create_ext_container("webvpn", page))

        lay.addSpacing(4)
        lay.addWidget(HorizontalSeparator(page))
        btnRow = QHBoxLayout()
        btnRow.setSpacing(10)
        btnPrev = PushButton(FIF.LEFT_ARROW, "上一步", page)
        btnPrev.clicked.connect(lambda: self.set_step(0))
        btnSkip = PushButton("暂时跳过", page)
        btnSkip.clicked.connect(lambda: self.set_step(2))
        self.btnSaveVpnStep = PrimaryPushButton(FIF.RIGHT_ARROW, "保存并下一步", page)
        self.btnSaveVpnStep.clicked.connect(self._on_save_vpn_and_next)
        btnRow.addWidget(btnPrev)
        btnRow.addStretch(1)
        btnRow.addWidget(btnSkip)
        btnRow.addWidget(self.btnSaveVpnStep)
        lay.addLayout(btnRow)
        return page

    def _create_pref_section(self, icon, title: str, parent: QWidget) -> tuple[QWidget, QVBoxLayout]:
        """创建第 3 步内的轻量分组卡片容器（与插件扩展区块保持统一圆角与主题边框）"""
        box = QWidget(parent)
        box.setObjectName("guidePrefSection")
        box.setAttribute(Qt.WA_StyledBackground, True)
        sl = QVBoxLayout(box)
        sl.setContentsMargins(14, 12, 14, 12)
        sl.setSpacing(10)

        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        ic = IconWidget(icon, box)
        ic.setFixedSize(16, 16)
        head.addWidget(ic)
        lbl = StrongBodyLabel(title, box)
        setFont(lbl, 13, QFont.Weight.DemiBold)
        head.addWidget(lbl)
        head.addStretch(1)
        sl.addLayout(head)

        p = theme_palette()
        box.setStyleSheet(
            f"#guidePrefSection {{ background: {p['surface_alt']}; "
            f"border: 1px solid {p['surface_border']}; border-radius: 10px; }}"
        )
        self._prefSections.append(box)
        return box, sl

    # ── Step 3: 外观与偏好 ──
    def _build_step_appearance(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self._titleAppearance = StrongBodyLabel("第 3 步 · 外观显示与启动偏好", page)
        setFont(self._titleAppearance, 15, QFont.Weight.DemiBold)
        lay.addWidget(self._titleAppearance)

        desc = CaptionLabel(
            "以下偏好均即时保存并生效，之后也可在左侧「外观与皮肤」「常规」页面随时调整。",
            page,
        )
        desc.setWordWrap(True)
        lay.addWidget(desc)

        # ── 分组 1：外观与显示 ──
        secDisplay, dispLay = self._create_pref_section(FIF.PALETTE, "外观与显示", page)

        self.cmbGuideSkin = ComboBox(secDisplay)
        try:
            self.cmbGuideSkin.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbGuideSkin.currentIndexChanged.connect(self._on_guide_skin_changed)
        dispLay.addWidget(FormFieldRow("悬浮球皮肤", self.cmbGuideSkin, 110, parent=secDisplay))

        self.cmbGuideTheme = ComboBox(secDisplay)
        self.cmbGuideTheme.addItems(["跟随系统 (自动)", "浅色模式", "深色模式"])
        try:
            self.cmbGuideTheme.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbGuideTheme.currentIndexChanged.connect(self._on_guide_theme_changed)
        dispLay.addWidget(FormFieldRow("界面主题", self.cmbGuideTheme, 110, parent=secDisplay))

        self.cmbGuideColorScheme = ComboBox(secDisplay)
        for sch in list_color_schemes():
            self.cmbGuideColorScheme.addItem(sch.name, userData=sch.id)
        try:
            self.cmbGuideColorScheme.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbGuideColorScheme.currentIndexChanged.connect(self._on_guide_color_scheme_changed)
        dispLay.addWidget(FormFieldRow("主题配色", self.cmbGuideColorScheme, 110, parent=secDisplay))

        accentWrap = QWidget(secDisplay)
        accentWrap.setStyleSheet("background: transparent;")
        accentLay = QHBoxLayout(accentWrap)
        accentLay.setContentsMargins(0, 0, 0, 0)
        accentLay.setSpacing(8)
        self.cmbGuideAccentMode = ComboBox(accentWrap)
        for m_id, m_label in ACCENT_MODE_OPTIONS:
            self.cmbGuideAccentMode.addItem(m_label, userData=m_id)
        try:
            self.cmbGuideAccentMode.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbGuideAccentMode.currentIndexChanged.connect(self._on_guide_accent_mode_changed)
        self._guideAccentDot = AccentSwatchDot(size=20, parent=accentWrap)
        self.btnGuidePickAccent = PushButton(FIF.PALETTE, "选色", accentWrap)
        self.btnGuidePickAccent.clicked.connect(self._on_guide_pick_accent)
        accentLay.addWidget(self.cmbGuideAccentMode, 1)
        accentLay.addWidget(self._guideAccentDot, 0, Qt.AlignVCenter)
        accentLay.addWidget(self.btnGuidePickAccent, 0, Qt.AlignVCenter)
        dispLay.addWidget(FormFieldRow("强调色", accentWrap, 110, parent=secDisplay))

        dockSwitches = QGridLayout()
        dockSwitches.setContentsMargins(0, 2, 0, 0)
        dockSwitches.setHorizontalSpacing(24)
        dockSwitches.setVerticalSpacing(8)
        dockSwitches.setColumnStretch(0, 1)
        dockSwitches.setColumnStretch(1, 1)

        self.swGuideSnap = SwitchButton(secDisplay)
        self.swGuideSnap.setOnText("开")
        self.swGuideSnap.setOffText("关")
        self.swGuideSnap.checkedChanged.connect(self._on_guide_snap_changed)

        self.swGuideAutoHide = SwitchButton(secDisplay)
        self.swGuideAutoHide.setOnText("开")
        self.swGuideAutoHide.setOffText("关")
        self.swGuideAutoHide.checkedChanged.connect(self._on_guide_autohide_changed)

        self._add_switch_cell(dockSwitches, 0, 0, "屏幕吸边", "靠近屏幕边缘自动吸附", self.swGuideSnap)
        self._add_switch_cell(dockSwitches, 0, 1, "贴边自动隐藏", "吸附后鼠标移开收缩为状态条", self.swGuideAutoHide)
        dispLay.addLayout(dockSwitches)

        dispLay.addWidget(HorizontalSeparator(secDisplay))

        self.cmbGuideTraffic = ComboBox(secDisplay)
        for m_id, m_label in (
            ("always", "胶囊与悬停浮卡"),
            ("capsule", "仅网速胶囊"),
            ("hover", "仅悬停浮卡"),
            ("off", "关闭"),
        ):
            self.cmbGuideTraffic.addItem(m_label, userData=m_id)
        try:
            self.cmbGuideTraffic.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbGuideTraffic.currentIndexChanged.connect(self._on_guide_traffic_mode_changed)
        dispLay.addWidget(FormFieldRow("实时网速显示", self.cmbGuideTraffic, 110, parent=secDisplay))
        lay.addWidget(secDisplay)

        # ── 分组 2：启动与后台 ──
        secStartup, startLay = self._create_pref_section(FIF.SETTING, "启动与后台", page)

        intervalWrap = QWidget(secStartup)
        intervalWrap.setStyleSheet("background: transparent;")
        iwLay = QHBoxLayout(intervalWrap)
        iwLay.setContentsMargins(0, 0, 0, 0)
        iwLay.setSpacing(10)

        self.spinGuideInterval = SpinBox(intervalWrap)
        self.spinGuideInterval.setRange(10, 3600)
        self.spinGuideInterval.setSingleStep(10)
        self.spinGuideInterval.setKeyboardTracking(False)
        self.spinGuideInterval.setFixedWidth(136)
        self.spinGuideInterval.valueChanged.connect(self._on_guide_interval_changed)
        iwLay.addWidget(self.spinGuideInterval)

        intervalHint = CaptionLabel("秒 · 定期检测校园网在线状态与剩余流量", intervalWrap)
        iwLay.addWidget(intervalHint)
        iwLay.addStretch(1)
        startLay.addWidget(FormFieldRow("状态检查间隔", intervalWrap, 110, parent=secStartup))

        startLay.addWidget(HorizontalSeparator(secStartup))

        startupSwitches = QGridLayout()
        startupSwitches.setContentsMargins(0, 2, 0, 0)
        startupSwitches.setHorizontalSpacing(24)
        startupSwitches.setVerticalSpacing(10)
        startupSwitches.setColumnStretch(0, 1)
        startupSwitches.setColumnStretch(1, 1)

        self.swGuideSilent = SwitchButton(secStartup)
        self.swGuideSilent.setOnText("开")
        self.swGuideSilent.setOffText("关")
        self.swGuideSilent.checkedChanged.connect(self._on_guide_silent_changed)

        self.swGuideAutoStart = SwitchButton(secStartup)
        self.swGuideAutoStart.setOnText("开")
        self.swGuideAutoStart.setOffText("关")
        self.swGuideAutoStart.checkedChanged.connect(self._on_guide_autostart_changed)

        self.swGuideAdmin = SwitchButton(secStartup)
        self.swGuideAdmin.setOnText("开")
        self.swGuideAdmin.setOffText("关")
        self.swGuideAdmin.checkedChanged.connect(self._on_guide_admin_changed)

        self.swGuideAutoUpdate = SwitchButton(secStartup)
        self.swGuideAutoUpdate.setOnText("开")
        self.swGuideAutoUpdate.setOffText("关")
        self.swGuideAutoUpdate.checkedChanged.connect(self._on_guide_autoupdate_changed)

        self._add_switch_cell(startupSwitches, 0, 0, "静默启动", "启动后自动隐藏到系统托盘", self.swGuideSilent)
        self._add_switch_cell(startupSwitches, 0, 1, "开机自启", "登录 Windows 时自动运行", self.swGuideAutoStart)
        self._add_switch_cell(
            startupSwitches,
            1,
            0,
            "管理员启动",
            "切换 IP / 全局代理推荐（打包版生效）",
            self.swGuideAdmin,
        )
        self._add_switch_cell(
            startupSwitches,
            1,
            1,
            "自动检查更新",
            "启动约 3 秒后静默检测新版本",
            self.swGuideAutoUpdate,
        )
        startLay.addLayout(startupSwitches)
        lay.addWidget(secStartup)

        lay.addWidget(self._create_ext_container("appearance", page))

        lay.addSpacing(4)
        lay.addWidget(HorizontalSeparator(page))
        btnRow = QHBoxLayout()
        btnRow.setSpacing(10)
        btnPrev = PushButton(FIF.LEFT_ARROW, "上一步", page)
        btnPrev.clicked.connect(lambda: self.set_step(1))
        btnMoreSkin = TransparentPushButton(FIF.PALETTE, "前往皮肤详情页", page)
        btnMoreSkin.clicked.connect(lambda: self.navigateRequested.emit("skinInterface"))
        btnNext = PrimaryPushButton(FIF.RIGHT_ARROW, "下一步：功能速览", page)
        btnNext.clicked.connect(lambda: self.set_step(3))
        btnRow.addWidget(btnPrev)
        btnRow.addWidget(btnMoreSkin)
        btnRow.addStretch(1)
        btnRow.addWidget(btnNext)
        lay.addLayout(btnRow)
        return page

    @staticmethod
    def _build_switch_cell(title: str, hint: str, sw: SwitchButton, parent=None) -> QWidget:
        cell = QWidget(parent)
        cell.setStyleSheet("background: transparent;")
        cell.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        cl = QHBoxLayout(cell)
        cl.setContentsMargins(0, 2, 0, 2)
        cl.setSpacing(10)
        tc = QVBoxLayout()
        tc.setContentsMargins(0, 0, 0, 0)
        tc.setSpacing(2)
        tc.addWidget(BodyLabel(title, cell))
        cap = CaptionLabel(hint, cell)
        cap.setWordWrap(True)
        tc.addWidget(cap)
        cl.addLayout(tc, 1)
        cl.addWidget(sw, 0, Qt.AlignVCenter)
        return cell

    @classmethod
    def _add_switch_cell(cls, grid: QGridLayout, row: int, col: int, title: str, hint: str, sw: SwitchButton):
        cell = cls._build_switch_cell(title, hint, sw)
        grid.addWidget(cell, row, col, Qt.AlignTop)

    # ── Step 4: 悬浮球操作指南 ──
    def _build_step_usage(self) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self._titleUsage = StrongBodyLabel("第 4 步 · 认识悬浮球与常用操作", page)
        setFont(self._titleUsage, 15, QFont.Weight.DemiBold)
        lay.addWidget(self._titleUsage)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(12)
        tips = [
            (FIF.MOVE, "左键拖拽与贴边", "按住悬浮球拖动到任意位置；靠近屏幕四边会自动吸附并收缩为状态条，悬停即展开。"),
            (FIF.SYNC, "左键双击刷新", "双击悬浮球立即检测最新校园网在线状态与剩余流量百分比。"),
            (FIF.MENU, "右键快捷菜单", "打开常用校园链接、转换剪贴板 WebVPN 链接、复制 6 位动态口令、切换账号与插件。"),
            (FIF.PIN, "系统托盘管理", "左键托盘图标可快速显示/隐藏悬浮球；右键托盘可随时打开「设置」或退出程序。"),
        ]
        self._tipCards: list[CardWidget] = []
        for idx, (icon, t, d) in enumerate(tips):
            card = ThemedCardWidget(page)
            cl = QHBoxLayout(card)
            cl.setContentsMargins(14, 12, 14, 12)
            cl.setSpacing(10)
            ic = IconWidget(icon, card)
            ic.setFixedSize(20, 20)
            cl.addWidget(ic, 0, Qt.AlignTop)
            tc = QVBoxLayout()
            tc.setSpacing(3)
            tc.addWidget(StrongBodyLabel(t, card))
            cap = CaptionLabel(d, card)
            cap.setWordWrap(True)
            tc.addWidget(cap)
            cl.addLayout(tc, 1)
            grid.addWidget(card, idx // 2, idx % 2)
            self._tipCards.append(card)
        lay.addLayout(grid)

        lay.addWidget(self._create_ext_container("usage", page))

        lay.addSpacing(4)
        lay.addWidget(HorizontalSeparator(page))
        btnRow = QHBoxLayout()
        btnRow.setSpacing(10)
        btnPrev = PushButton(FIF.LEFT_ARROW, "上一步", page)
        btnPrev.clicked.connect(lambda: self.set_step(2))
        btnLinks = TransparentPushButton(FIF.LINK, "去配置常用链接", page)
        btnLinks.clicked.connect(lambda: self.navigateRequested.emit("linksInterface"))
        self.btnFinishGuide = PrimaryPushButton(FIF.ACCEPT, "完成新手引导", page)
        self.btnFinishGuide.clicked.connect(self.finish_and_go_general)
        btnRow.addWidget(btnPrev)
        btnRow.addWidget(btnLinks)
        btnRow.addStretch(1)
        btnRow.addWidget(self.btnFinishGuide)
        lay.addLayout(btnRow)
        return page

    # ── 状态加载与同步 ──

    def set_step(self, index: int):
        index = max(0, min(len(self._STEP_IDS) - 1, int(index)))
        prev = self._current_step
        if prev != index:
            if prev == 1 and getattr(self, "_otp_timer", None) is not None and self._otp_timer.isActive():
                self._otp_timer.stop()
            self._call_step_ext_hook(prev, "on_leave")
        self._current_step = index
        self.stack.setCurrentIndex(index)
        if prev != index:
            if index == 1 and self.isVisible():
                self._update_totp_preview(self.editVpnKey.text())
            self._call_step_ext_hook(index, "on_enter")
        self._sync_stack_size()
        self._refresh_step_pills()

    def _is_off_campus(self) -> bool:
        host = self._host
        if host is not None and callable(getattr(host, "get_network_env", None)):
            try:
                env = host.get_network_env()
                if isinstance(env, dict):
                    if env.get("in_proxy_mode"):
                        return True
                    if env.get("on_campus") is False:
                        return True
            except Exception:
                pass
        try:
            net_mode = str(self._main_cfg().get("network", "mode", "auto") or "auto").strip().lower()
            return net_mode == "proxy_only"
        except Exception:
            return False

    def _refresh_step_pills(self):
        wifi_ok, vpn_ok, completed = self._compute_completion()
        done_flags = [
            wifi_ok,
            vpn_ok,
            completed or self._current_step > 2,
            completed,
        ]
        for idx, pill in enumerate(self.stepPills):
            pill.set_state(active=(idx == self._current_step), done=done_flags[idx])

    def _update_progress_and_desc(self):
        wifi_ok, vpn_ok, completed = self._compute_completion()
        net_mode = str(self._main_cfg().get("network", "mode", "auto") or "auto").strip().lower()
        is_proxy_only = (net_mode == "proxy_only")
        off_campus = self._is_off_campus()
        score = (45 if wifi_ok else 0) + (30 if vpn_ok else 0) + (25 if completed else 0)
        if wifi_ok and vpn_ok and completed:
            score = 100
        self.progressBar.setValue(score)

        if completed:
            self.guideStatusPill.set_state("已完成引导", "success")
            self.btnSkipGuide.hide()
            self.lblProgressDesc.setText("初始配置引导已完成！你可以随时使用下方步骤卡片修改核心设置或温习功能。")
        else:
            self.guideStatusPill.set_state("新手引导中", "info")
            self.btnSkipGuide.show()
            if is_proxy_only:
                if not vpn_ok:
                    self.lblProgressDesc.setText(
                        "已切换为校外代理模式！请继续完成第 2 步「WebVPN」配置（若尚未绑定数盾，可先在下方通过汕大服务号激活/解绑后再获取密钥）。"
                    )
                else:
                    self.lblProgressDesc.setText(
                        "校外 WebVPN 已就绪！你可以继续调整外观与偏好，或直接点击右上角完成引导。"
                    )
            elif not wifi_ok:
                if off_campus:
                    self.lblProgressDesc.setText(
                        "检测到当前不在校园网内：可先填写校园网账号，或直接跳过前往第 2 步配置 WebVPN。"
                    )
                else:
                    self.lblProgressDesc.setText(
                        "建议先完成第 1 步「校园网账号」，即可自动登录校园网并开启悬浮球流量监控。"
                    )
            elif off_campus and not vpn_ok:
                self.lblProgressDesc.setText(
                    "校园网账号已保存！当前处于校外网络，建议继续完成第 2 步「WebVPN」以访问校内资源。"
                )
            else:
                self.lblProgressDesc.setText(
                    "校园网账号已就绪！你可以继续设置 WebVPN 与悬浮球外观，或直接点击右上角完成引导。"
                )

    def _compute_completion(self) -> tuple[bool, bool, bool]:
        acc0_path = self._acc0_path()
        wifi_name = ""
        if os.path.exists(acc0_path):
            wifi_name = str(CfgParse(acc0_path).get("setting", "name", "") or "").strip()

        main_cfg = self._main_cfg()
        net_mode = str(main_cfg.get("network", "mode", "auto") or "auto").strip().lower()
        vpn_name = str(main_cfg.get("webvpn", "name", "") or "").strip()
        vpn_key = str(main_cfg.get("webvpn", "key", "") or "").strip()
        completed = _parse_bool(main_cfg.get("guide", "completed", False), False)
        return bool(wifi_name) or (net_mode == "proxy_only"), bool(vpn_name and vpn_key), completed

    def _sync_network_context_ui(self):
        """仅同步网络模式/校外提示/步骤标题与进度徽章，不覆写用户尚未保存的输入框文本。"""
        acc0_path = self._acc0_path()
        wifi_name = ""
        if os.path.exists(acc0_path):
            wifi_name = str(CfgParse(acc0_path).get("setting", "name", "") or "").strip()

        main_cfg = self._main_cfg()
        net_mode = str(main_cfg.get("network", "mode", "auto") or "auto").strip().lower()
        is_proxy_only = (net_mode == "proxy_only")
        off_campus = self._is_off_campus()
        vpn_name = str(main_cfg.get("webvpn", "name", "") or "").strip()

        self.editWifiName.setEnabled(not is_proxy_only)
        self.editWifiPwd.setEnabled(not is_proxy_only)
        self.btnSaveWifiStep.setText("下一步：配置 WebVPN 与代理" if is_proxy_only else "保存并下一步")

        if is_proxy_only:
            self.pillOffCampus.set_state("校外代理模式", "info")
            self.lblOffCampusBanner.setText(
                "当前为「仅校外代理模式」：已关闭校园网登录与轮询，点击下方按钮前往第 2 步配置 WebVPN。"
            )
            self.offCampusBanner.show()
        elif off_campus:
            self.pillOffCampus.set_state("当前在校外", "info")
            self.lblOffCampusBanner.setText(
                "检测到当前不在校园网内：可直接点「先跳过这步」前往第 2 步配置 WebVPN；若长期不使用校园网，可在「常规 → 网络工作模式」切换为「仅校外代理模式」。此处填写的学号密码也会自动同步用于绑定汕大服务号。"
            )
            self.offCampusBanner.show()
        else:
            self.offCampusBanner.hide()

        vpn_recommended = is_proxy_only or off_campus
        if len(self.stepPills) > 1:
            self.stepPills[1].textLabel.setText("WebVPN (推荐)" if vpn_recommended else "WebVPN (可选)")
        self._titleWebvpn.setText(
            "第 2 步 · 配置 WebVPN（校外访问校园网，推荐）"
            if vpn_recommended
            else "第 2 步 · 配置 WebVPN（校外访问校园网，可选）"
        )

        wifi_ok, vpn_ok, _completed = self._compute_completion()
        if is_proxy_only:
            self.chipWifi.set_state("校外代理模式", "info")
            self.lblWifiSavedState.set_state("已选校外代理模式", "info")
        elif wifi_ok:
            self.chipWifi.set_state(f"校园网: {wifi_name}", "success")
            self.lblWifiSavedState.set_state(f"已配置: {wifi_name}", "success")
        else:
            self.chipWifi.set_state("校园网: 待配置", "warning")
            self.lblWifiSavedState.set_state("尚未填写", "warning")

        if vpn_ok:
            self.chipVpn.set_state(f"WebVPN: {vpn_name}", "success")
        elif vpn_recommended:
            self.chipVpn.set_state("WebVPN: 待配置(校外推荐)", "warning")
        else:
            self.chipVpn.set_state("WebVPN: 未配置(可选)", "muted")

        self._update_progress_and_desc()
        self._refresh_step_pills()
        self._sync_stack_size()

    def refresh_network_context(self):
        """网络环境变化后轻量刷新引导提示与插件状态，不清空未保存表单。"""
        prev_syncing = self._syncing
        self._syncing = True
        try:
            self._sync_network_context_ui()
            for exts in self._step_extensions.values():
                for ext in exts:
                    self._safe_widget_call(ext.get("ext_widget"), "refresh_state")
            self._update_plugin_indicators()
        finally:
            self._syncing = prev_syncing

    def refresh_state(self):
        """从配置文件重载向导状态并刷新进度条与表单"""
        self._syncing = True
        try:
            acc0_path = self._acc0_path()
            wifi_name, wifi_pwd = "", ""
            if os.path.exists(acc0_path):
                acc0 = CfgParse(acc0_path)
                wifi_name = str(acc0.get("setting", "name", "") or "")
                wifi_pwd = _b64_decode(acc0.get("setting", "password", "") or "")
            self.editWifiName.setText(wifi_name)
            self.editWifiPwd.setText(wifi_pwd)

            main_cfg = self._main_cfg()
            vpn_name = str(main_cfg.get("webvpn", "name", "") or "")
            vpn_pwd = _b64_decode(main_cfg.get("webvpn", "password", "") or "")
            vpn_key = str(main_cfg.get("webvpn", "key", "") or "")
            self.editVpnName.setText(vpn_name)
            self.editVpnPwd.setText(vpn_pwd)
            self.editVpnKey.setText(vpn_key)
            self._update_totp_preview(vpn_key)

            # 皮肤 & 主题 & 开关
            cur_skin = str(main_cfg.get("ui", "skin", "crystal") or "crystal")
            self.previewBall.set_skin(cur_skin)
            skins = list_skins()
            self.cmbGuideSkin.blockSignals(True)
            self.cmbGuideSkin.clear()
            sel_skin_idx = 0
            skin_label = cur_skin
            for i, sk in enumerate(skins):
                self.cmbGuideSkin.addItem(sk.metadata.name, userData=sk.metadata.id)
                if sk.metadata.id == cur_skin:
                    sel_skin_idx = i
                    skin_label = sk.metadata.name
            if self.cmbGuideSkin.count() > 0:
                self.cmbGuideSkin.setCurrentIndex(sel_skin_idx)
            self.cmbGuideSkin.blockSignals(False)

            theme_val = str(main_cfg.get("ui", "theme", "auto") or "auto").lower()
            self.cmbGuideTheme.blockSignals(True)
            self.cmbGuideTheme.setCurrentIndex({"auto": 0, "light": 1, "dark": 2}.get(theme_val, 0))
            self.cmbGuideTheme.blockSignals(False)

            scheme_val = normalize_color_scheme(
                main_cfg.get("ui", "color_scheme", DEFAULT_COLOR_SCHEME)
            )
            self.cmbGuideColorScheme.blockSignals(True)
            sch_idx = self.cmbGuideColorScheme.findData(scheme_val)
            self.cmbGuideColorScheme.setCurrentIndex(sch_idx if sch_idx >= 0 else 0)
            self.cmbGuideColorScheme.blockSignals(False)

            accent_mode = normalize_accent_mode(
                main_cfg.get("ui", "accent_mode", DEFAULT_ACCENT_MODE)
            )
            custom_accent = normalize_hex_color(
                main_cfg.get("ui", "custom_accent", DEFAULT_CUSTOM_ACCENT)
            )
            self.cmbGuideAccentMode.blockSignals(True)
            acc_idx = self.cmbGuideAccentMode.findData(accent_mode)
            self.cmbGuideAccentMode.setCurrentIndex(acc_idx if acc_idx >= 0 else 0)
            self.cmbGuideAccentMode.blockSignals(False)
            eff_acc = resolve_effective_accent(
                scheme_id=scheme_val,
                accent_mode=accent_mode,
                custom_accent=custom_accent,
            )
            self._guideAccentDot.set_colors(eff_acc["swatch_light"], eff_acc["swatch_dark"])

            tr_mode = str(main_cfg.get("ui", "traffic_display", "always") or "always").strip().lower()
            self.cmbGuideTraffic.blockSignals(True)
            tr_idx = self.cmbGuideTraffic.findData(tr_mode)
            self.cmbGuideTraffic.setCurrentIndex(tr_idx if tr_idx >= 0 else 0)
            self.cmbGuideTraffic.blockSignals(False)

            snap_on = _parse_bool(main_cfg.get("ui", "edge_snap", True), True)
            hide_on = _parse_bool(main_cfg.get("ui", "edge_auto_hide", True), True)
            silent_on = _parse_bool(main_cfg.get("startup", "silent", False), False)
            admin_on = _parse_bool(main_cfg.get("startup", "run_as_admin", False), False)
            auto_update_on = _parse_bool(main_cfg.get("update", "auto_check", True), True)

            interval_ms = main_cfg.get("main", "timer_interval", 60000)
            try:
                interval_s = max(10, min(3600, int(int(interval_ms) / 1000)))
            except Exception:
                interval_s = 60
            self.spinGuideInterval.blockSignals(True)
            self.spinGuideInterval.setValue(interval_s)
            self.spinGuideInterval.blockSignals(False)

            self.swGuideSnap.blockSignals(True)
            self.swGuideAutoHide.blockSignals(True)
            self.swGuideSilent.blockSignals(True)
            self.swGuideAutoStart.blockSignals(True)
            self.swGuideAdmin.blockSignals(True)
            self.swGuideAutoUpdate.blockSignals(True)
            self.swGuideSnap.setChecked(snap_on)
            self.swGuideAutoHide.setChecked(hide_on)
            self.swGuideAutoHide.setEnabled(snap_on)
            self.swGuideSilent.setChecked(silent_on)
            self.swGuideAdmin.setChecked(admin_on)
            self.swGuideAutoUpdate.setChecked(auto_update_on)
            try:
                from ui.windows.settings_window import is_auto_start_enabled

                self.swGuideAutoStart.setChecked(is_auto_start_enabled())
            except Exception:
                pass
            self.swGuideSnap.blockSignals(False)
            self.swGuideAutoHide.blockSignals(False)
            self.swGuideSilent.blockSignals(False)
            self.swGuideAutoStart.blockSignals(False)
            self.swGuideAdmin.blockSignals(False)
            self.swGuideAutoUpdate.blockSignals(False)

            # 刷新所有插件扩展区块状态与徽章
            for exts in self._step_extensions.values():
                for ext in exts:
                    self._safe_widget_call(ext.get("ext_widget"), "refresh_state")
            self._update_plugin_indicators()

            self.chipSkin.set_state(f"皮肤: {skin_label}", "info")
            self._sync_network_context_ui()
        finally:
            self._syncing = False

    def _show_vpn_key_tip(self):
        PopupTeachingTip.create(
            target=self.btnVpnKeyHelp,
            title="获取数盾动态口令密钥 (Key) 教程",
            content=(
                "1. 若尚未激活 WebVPN 或此前绑定过数盾，可直接在下方「WebVPN 服务办理」一键激活或解绑旧动态口令。\n"
                "2. 浏览器登录 WebVPN 进入绑定页面，在二维码下方点「切换为另一种格式 / 无法扫码」。\n"
                "3. 复制密钥粘贴到上方输入框，确认实时 6 位口令与数盾一致后，继续扫码完成绑定。"
            ),
            icon=FIF.HELP,
            isClosable=True,
            duration=-1,
            tailPosition=TeachingTipTailPosition.BOTTOM,
            parent=self.window(),
        )

    def refresh_theme(self):
        self.pageHeader.refresh_theme()
        for p in (
            self.guideStatusPill,
            self.versionPill,
            self.chipWifi,
            self.chipVpn,
            self.chipSkin,
            self.lblWifiSavedState,
            self.lblOtpPreview,
            self.pillOffCampus,
        ):
            p.refresh_theme()
        for chip in self._plugin_chips.values():
            chip.refresh_theme()
        for sp in self.stepPills:
            sp.refresh_theme()
        p = theme_palette()
        if getattr(self, "offCampusBanner", None) is not None:
            self.offCampusBanner.setStyleSheet(
                f"#guideOffCampusBanner {{ background: {p['accent_bg']}; "
                f"border: 1px solid {p['accent_border']}; border-radius: 8px; }}"
            )
            self.lblOffCampusBanner.setStyleSheet(f"color: {p['text']}; background: transparent;")
        pref_qss = (
            f"#guidePrefSection {{ background: {p['surface_alt']}; "
            f"border: 1px solid {p['surface_border']}; border-radius: 10px; }}"
        )
        for sec_box in self._prefSections:
            sec_box.setStyleSheet(pref_qss)
        if getattr(self, "_guideAccentDot", None) is not None:
            eff_acc = resolve_effective_accent()
            self._guideAccentDot.set_colors(eff_acc["swatch_light"], eff_acc["swatch_dark"])
        if getattr(self, "cmbGuideAccentMode", None) is not None:
            self.cmbGuideAccentMode.blockSignals(True)
            acc_idx = self.cmbGuideAccentMode.findData(get_current_accent_mode())
            if acc_idx >= 0:
                self.cmbGuideAccentMode.setCurrentIndex(acc_idx)
            self.cmbGuideAccentMode.blockSignals(False)
        for exts in self._step_extensions.values():
            for ext in exts:
                sec = ext.get("section")
                if sec is not None:
                    sec.refresh_theme()

    # ── 交互处理 ──

    def _on_save_wifi_and_next(self):
        net_mode = str(self._main_cfg().get("network", "mode", "auto") or "auto").strip().lower()
        if net_mode == "proxy_only":
            self.set_step(1)
            return
        name = self.editWifiName.text().strip()
        pwd = self.editWifiPwd.text()
        if not name or not pwd:
            InfoBar.warning(
                title="请填写完整",
                content="请输入校园网账号和密码（若暂不配置可点「先跳过这步」）",
                duration=2200,
                parent=self,
            )
            return
        acc0_path = self._acc0_path()
        if not os.path.exists(acc0_path):
            open(acc0_path, "w", encoding="utf-8").close()
        cfg = CfgParse(acc0_path)
        cfg.write_many({"setting": {"name": name, "password": _b64_encode(pwd)}})
        main_cfg = self._main_cfg()
        try:
            cur_acc = int(main_cfg.get("main", "current_account", 0))
        except Exception:
            cur_acc = 0
        if cur_acc == 0:
            try:
                from src.touda import wifi as WifiCls
                WifiCls.update_config(name, pwd)
                timer = getattr(self._host, "update_timer", None)
                if timer is not None and callable(getattr(timer, "update", None)):
                    timer.update(manual=False)
            except Exception:
                pass
            pm = self._pm or getattr(self._host, "pm", None)
            if pm is not None and hasattr(pm, "notify_account_changed"):
                try:
                    pm.notify_account_changed({"index": 0, "name": name, "source": "wifi", "reconnecting": False})
                except Exception:
                    pass
        InfoBar.success(title="已保存", content=f"校园网账号 {name} 已保存", duration=1500, parent=self)
        self.configChanged.emit()
        self.refresh_network_context()
        self.set_step(1)

    def _copy_wifi_user_to_vpn(self):
        name = self.editWifiName.text().strip()
        pwd = self.editWifiPwd.text()
        if not name and not pwd:
            InfoBar.info(title="提示", content="第 1 步尚未填写校园网账号和密码", duration=1500, parent=self)
            return
        if name:
            self.editVpnName.setText(name)
        if pwd:
            self.editVpnPwd.setText(pwd)
        elif name:
            InfoBar.info(title="提示", content="已填入账号，第 1 步尚未填写密码", duration=1500, parent=self)

    def _tick_totp_preview(self):
        if not self.isVisible() or self._current_step != 1:
            if getattr(self, "_otp_timer", None) is not None:
                self._otp_timer.stop()
            return
        self._update_totp_preview(self.editVpnKey.text())

    def _update_totp_preview(self, key_text: str):
        key = (key_text or "").strip().replace(" ", "")
        timer = getattr(self, "_otp_timer", None)
        btn_copy = getattr(self, "btnCopyVpnOtp", None)
        if not key:
            if timer is not None and timer.isActive():
                timer.stop()
            self.lblOtpPreview.set_state("输入密钥后可实时验证 6 位动态口令", "muted")
            if btn_copy is not None:
                btn_copy.setEnabled(False)
            return
        try:
            from src.totp_utils import generate_totp, get_totp_now, ms_until_next_second

            now = get_totp_now()
            code, remain, _ = generate_totp(key, at_time=now)
            kind = "warning" if remain <= 5 else "success"
            self.lblOtpPreview.set_state(f"当前 6 位口令预览: {code} ({remain}s，格式有效)", kind)
            if btn_copy is not None:
                btn_copy.setEnabled(True)
            if timer is not None and self.isVisible() and self._current_step == 1:
                timer.start(ms_until_next_second(now))
        except Exception:
            if timer is not None and timer.isActive():
                timer.stop()
            self.lblOtpPreview.set_state("密钥格式似乎有误，请确认是 Base32 字符", "warning")
            if btn_copy is not None:
                btn_copy.setEnabled(False)

    def _copy_vpn_otp(self):
        key = self.editVpnKey.text().strip().replace(" ", "")
        if not key:
            return
        try:
            from src.totp_utils import ClipboardGuard, generate_totp, is_expiring_soon

            code, remain, _ = generate_totp(key)
            ClipboardGuard.copy_code(code, clear_after_sec=30)
            if is_expiring_soon(remain, 3):
                InfoBar.warning(
                    title="口令即将刷新",
                    content=f"动态口令 {code} 已复制（仅剩 {remain}s，30s 后自动清理）",
                    duration=2200,
                    parent=self,
                )
            else:
                InfoBar.success(
                    title="已复制",
                    content=f"动态口令 {code} 已复制（剩余 {remain}s，30s 后自动清理）",
                    duration=1500,
                    parent=self,
                )
        except Exception as e:
            InfoBar.error(title="生成失败", content=str(e), duration=2000, parent=self)

    def _open_webvpn_portal(self):
        try:
            webbrowser.open("https://webvpn.stu.edu.cn")
        except Exception as e:
            InfoBar.error(title="打开失败", content=str(e), duration=2000, parent=self)

    def _save_vpn_account_only(self) -> bool:
        """仅保存第 2 步已填写的用户名与密码（不要求数盾密钥），便于服务号等插件共享凭据。"""
        name = self.editVpnName.text().strip()
        pwd = self.editVpnPwd.text()
        if not name or not pwd:
            return False
        main_cfg = self._main_cfg()
        existing_key = str(main_cfg.get("webvpn", "key", "") or "").strip()
        main_cfg.write_many(
            {"webvpn": {"name": name, "password": _b64_encode(pwd)}}
        )
        try:
            from src.touda import webvpn as WebVpnCls

            if existing_key:
                WebVpnCls.update_config(name, pwd, existing_key)
            else:
                WebVpnCls._name = name
                WebVpnCls._password = pwd
        except Exception:
            pass
        pm = self._pm or getattr(self._host, "pm", None)
        if pm is not None and hasattr(pm, "notify_account_changed"):
            try:
                pm.notify_account_changed({"index": -1, "name": name, "source": "webvpn", "reconnecting": False})
            except Exception:
                pass
        self.configChanged.emit()
        return True

    def _has_webvpn_inputs(self) -> bool:
        name = self.editVpnName.text().strip()
        pwd = self.editVpnPwd.text()
        key = self.editVpnKey.text().strip().replace(" ", "")
        return bool(name and pwd and key)

    def _get_guide_stu_credentials(self) -> tuple[str, str, bool]:
        """解析引导页可用的汕大账号凭据，返回 (name, pwd, is_saved)。"""
        cfg_dir = self._get_config_dir()
        main_path = os.path.join(cfg_dir, "main.toml")
        saved_vpn_name, saved_vpn_pwd = "", ""
        try:
            if os.path.exists(main_path):
                mc = CfgParse(main_path)
                saved_vpn_name = str(mc.get("webvpn", "name", "") or "").strip()
                saved_vpn_pwd = _b64_decode(mc.get("webvpn", "password", "") or "")
        except Exception:
            pass

        saved_shared_name, saved_shared_pwd = "", ""
        try:
            from src.network_mode import resolve_shared_stu_credentials

            saved_shared_name, saved_shared_pwd, _src = resolve_shared_stu_credentials(
                cfg_dir,
                main_path,
                wifi_obj=getattr(self._host, "wifi", None),
                webvpn_obj=getattr(self._host, "webvpn", None),
            )
        except Exception:
            pass

        vpn_name = self.editVpnName.text().strip()
        vpn_pwd = self.editVpnPwd.text()
        wifi_name = self.editWifiName.text().strip()
        wifi_pwd = self.editWifiPwd.text()

        if vpn_name and vpn_pwd:
            is_saved = (
                (vpn_name == saved_vpn_name and vpn_pwd == saved_vpn_pwd)
                or (vpn_name == saved_shared_name and vpn_pwd == saved_shared_pwd)
            )
            return vpn_name, vpn_pwd, is_saved

        if vpn_name and not vpn_pwd and wifi_name.lower() == vpn_name.lower() and wifi_pwd:
            is_saved = (wifi_name == saved_shared_name and wifi_pwd == saved_shared_pwd)
            return vpn_name, wifi_pwd, is_saved

        if wifi_name and wifi_pwd:
            is_saved = (wifi_name == saved_shared_name and wifi_pwd == saved_shared_pwd)
            return wifi_name, wifi_pwd, is_saved

        if saved_shared_name and saved_shared_pwd:
            return saved_shared_name, saved_shared_pwd, True

        return "", "", False

    def _on_webvpn_inputs_changed(self, *_):
        if self._syncing:
            return
        for ext in self._step_extensions.get("webvpn", []):
            self._safe_widget_call(ext.get("ext_widget"), "refresh_state")
        self._update_plugin_indicators()

    def _on_import_vpn_key(self):
        from src.totp_utils import run_totp_import_dialog

        items = run_totp_import_dialog(parent=self, webvpn_mode=True)
        if not items:
            return
        first = items[0]
        self.editVpnKey.setText(first.secret)
        if first.account and not self.editVpnName.text().strip():
            self.editVpnName.setText(first.account)
        pm = self._pm or getattr(self._host, "pm", None)
        if pm is not None and hasattr(pm, "notify_webvpn_key_changed"):
            pm.notify_webvpn_key_changed(self.editVpnName.text().strip() or first.account, first.secret)
        InfoBar.success(
            title="已导入数盾密钥",
            content="密钥已填入并同步至 TOTP 验证器",
            duration=1800,
            parent=self,
        )

    def _save_vpn_config(self, show_warning: bool = True, show_success_toast: bool = True) -> bool:
        name = self.editVpnName.text().strip()
        pwd = self.editVpnPwd.text()
        key = self.editVpnKey.text().strip().replace(" ", "")
        if not name or not pwd or not key:
            if show_warning:
                InfoBar.warning(
                    title="缺少信息",
                    content="请填写完整用户名、密码和数盾密钥，或点击「暂时跳过」",
                    duration=2200,
                    parent=self,
                )
            if not name:
                self.editVpnName.setFocus()
            elif not pwd:
                self.editVpnPwd.setFocus()
            else:
                self.editVpnKey.setFocus()
            return False
        main_cfg = self._main_cfg()
        main_cfg.write_many(
            {"webvpn": {"name": name, "password": _b64_encode(pwd), "key": key}}
        )
        try:
            from src.touda import webvpn as WebVpnCls
            WebVpnCls.update_config(name, pwd, key)
        except Exception:
            pass
        pm = self._pm or getattr(self._host, "pm", None)
        if pm is not None and hasattr(pm, "notify_webvpn_key_changed"):
            pm.notify_webvpn_key_changed(name, key)
        if pm is not None and hasattr(pm, "notify_account_changed"):
            try:
                pm.notify_account_changed({"index": -1, "name": name, "source": "webvpn", "reconnecting": False})
            except Exception:
                pass
        if show_success_toast:
            InfoBar.success(title="已保存", content="WebVPN 配置已保存", duration=1500, parent=self)
        self.configChanged.emit()
        self.refresh_network_context()
        return True

    def _on_save_vpn_and_next(self):
        if self._save_vpn_config(show_warning=True, show_success_toast=True):
            self.set_step(2)

    def _on_guide_skin_changed(self, *_):
        if self._syncing:
            return
        skin_id = self.cmbGuideSkin.currentData()
        if not skin_id:
            return
        self._main_cfg().write("ui", "skin", skin_id)
        self.previewBall.set_skin(skin_id)
        if self._host is not None and hasattr(self._host, "set_skin"):
            try:
                self._host.set_skin(skin_id, persist=False)
            except Exception:
                logger.exception("引导页切换皮肤失败")
        self.configChanged.emit()
        self.refresh_network_context()

    def _on_guide_theme_changed(self, idx: int):
        if self._syncing:
            return
        val = "auto" if idx == 0 else ("light" if idx == 1 else "dark")
        sw = self.window()
        loaded = getattr(sw, "_page_instances", None)
        si = loaded.get("skinInterface") if isinstance(loaded, dict) else None
        if si is not None and hasattr(si, "cmbTheme"):
            si.cmbTheme.setCurrentIndex(idx)
            return
        apply_app_theme(theme_mode=val, cfg=self._main_cfg(), save=True)
        self.configChanged.emit()

    def _on_guide_color_scheme_changed(self, *_):
        if self._syncing:
            return
        scheme_id = self.cmbGuideColorScheme.currentData()
        if not scheme_id:
            return
        apply_app_theme(color_scheme=str(scheme_id), cfg=self._main_cfg(), save=True)
        self.configChanged.emit()

    def _on_guide_accent_mode_changed(self, *_):
        if self._syncing:
            return
        mode = self.cmbGuideAccentMode.currentData()
        if not mode:
            return
        apply_app_theme(
            accent_mode=str(mode),
            custom_accent=get_current_custom_accent(),
            cfg=self._main_cfg(),
            save=True,
        )
        eff_acc = resolve_effective_accent()
        self._guideAccentDot.set_colors(eff_acc["swatch_light"], eff_acc["swatch_dark"])
        self.configChanged.emit()

    def _on_guide_pick_accent(self):
        chosen = pick_accent_color(
            get_current_custom_accent(),
            parent=self.window(),
            title="选择自定义强调色",
        )
        if not chosen:
            return
        apply_app_theme(
            accent_mode="custom",
            custom_accent=chosen,
            cfg=self._main_cfg(),
            save=True,
        )
        self.cmbGuideAccentMode.blockSignals(True)
        idx = self.cmbGuideAccentMode.findData("custom")
        if idx >= 0:
            self.cmbGuideAccentMode.setCurrentIndex(idx)
        self.cmbGuideAccentMode.blockSignals(False)
        eff_acc = resolve_effective_accent()
        self._guideAccentDot.set_colors(eff_acc["swatch_light"], eff_acc["swatch_dark"])
        self.configChanged.emit()

    def _on_guide_traffic_mode_changed(self, *_):
        if self._syncing:
            return
        mode = self.cmbGuideTraffic.currentData() or "always"
        self._main_cfg().write("ui", "traffic_display", mode)
        if self._host is not None and hasattr(self._host, "set_traffic_display_mode"):
            try:
                self._host.set_traffic_display_mode(mode, persist=False)
            except Exception:
                logger.exception("引导页切换实时流量显示模式失败")
        self.configChanged.emit()

    def _on_guide_interval_changed(self, value: int):
        if self._syncing:
            return
        ms = max(10000, int(value) * 1000)
        self._main_cfg().write("main", "timer_interval", ms)
        timer = getattr(self._host, "update_timer", None)
        if timer is not None:
            try:
                timer.setInterval(ms)
            except Exception:
                logger.exception("引导页即时更新轮询间隔失败")
        self.configChanged.emit()

    def _on_guide_snap_changed(self, checked: bool):
        if self._syncing:
            return
        self._main_cfg().write("ui", "edge_snap", checked)
        self.swGuideAutoHide.setEnabled(checked)
        if self._host is not None and hasattr(self._host, "set_edge_snap"):
            try:
                self._host.set_edge_snap(checked, persist=False)
            except Exception:
                pass
        self.configChanged.emit()

    def _on_guide_autohide_changed(self, checked: bool):
        if self._syncing:
            return
        self._main_cfg().write("ui", "edge_auto_hide", checked)
        if self._host is not None and hasattr(self._host, "set_edge_auto_hide"):
            try:
                self._host.set_edge_auto_hide(checked, persist=False)
            except Exception:
                pass
        self.configChanged.emit()

    def _on_guide_silent_changed(self, checked: bool):
        if self._syncing:
            return
        self._main_cfg().write("startup", "silent", checked)
        self.configChanged.emit()

    def _on_guide_autostart_changed(self, checked: bool):
        if self._syncing:
            return
        try:
            from ui.windows.settings_window import is_auto_start_enabled, set_auto_start_enabled

            set_auto_start_enabled(checked)
            self.configChanged.emit()
            self.swGuideAutoStart.blockSignals(True)
            self.swGuideAutoStart.setChecked(is_auto_start_enabled())
            self.swGuideAutoStart.blockSignals(False)
        except Exception as e:
            InfoBar.error(title="操作失败", content=str(e), duration=2000, parent=self)
            self.swGuideAutoStart.blockSignals(True)
            self.swGuideAutoStart.setChecked(not checked)
            self.swGuideAutoStart.blockSignals(False)

    def _on_guide_admin_changed(self, checked: bool):
        if self._syncing:
            return
        if checked and is_source():
            InfoBar.warning(
                title="提示",
                content="源码运行无需管理员权限，打包为 exe 后生效",
                duration=3000,
                parent=self,
            )
            self.swGuideAdmin.blockSignals(True)
            self.swGuideAdmin.setChecked(False)
            self.swGuideAdmin.blockSignals(False)
            return
        self._main_cfg().write("startup", "run_as_admin", checked)
        self.configChanged.emit()

    def _on_guide_autoupdate_changed(self, checked: bool):
        if self._syncing:
            return
        self._main_cfg().write("update", "auto_check", checked)
        self.configChanged.emit()

    def mark_completed(self):
        self._main_cfg().write("guide", "completed", True)
        self.refresh_state()
        InfoBar.success(
            title="引导已完成",
            content="后续可在「常规 → 新手引导」随时重新进入",
            duration=2200,
            parent=self,
        )
        self.guideFinished.emit()

    def finish_and_go_general(self):
        self._main_cfg().write("guide", "completed", True)
        self.refresh_state()
        InfoBar.success(
            title="全部设置就绪",
            content="欢迎使用 Touda WiFi！已隐藏引导页，可在「常规」重新进入",
            duration=2200,
            parent=self,
        )
        self.guideFinished.emit()
