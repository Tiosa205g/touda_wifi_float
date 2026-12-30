import ast
import base64
import os
import re
import sys
import time
import weakref
import winreg
from typing import Dict, List, Optional

import pyotp
import shiboken6
from PySide6.QtCore import QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QGuiApplication, QIcon, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)
from qframelesswindow.titlebar import TitleBarBase
from qframelesswindow.utils import toggleMaxState
from qfluentwidgets import (
    CaptionLabel,
    CardWidget,
    ComboBox,
    EditableComboBox,
    FlowLayout,
    FluentIcon as FIF,
    InfoBar,
    LineEdit,
    NavigationItemPosition,
    PasswordLineEdit,
    PillPushButton,
    PrimaryPushButton,
    PushButton,
    ScrollArea,
    SearchLineEdit,
    SettingCardGroup,
    SpinBox,
    StrongBodyLabel,
    SwitchButton,
    Theme,
    ToolButton,
    TransparentPushButton,
    isDarkTheme,
    setFont,
    setTheme,
)
from qfluentwidgets.components.widgets.frameless_window import FramelessWindow

from src.config import CfgParse
from src.fullscreen_monitor import (
    FULLSCREEN_HIDE_MODE_LIST,
    FULLSCREEN_HIDE_MODE_OPTIONS,
    normalize_fullscreen_hide_apps,
    normalize_fullscreen_hide_mode,
)
from src.logging_config import is_source, logger
from src.memory_utils import schedule_memory_reclaim
from ui.components.frameless_dialog import FramelessDialog
from ui.components.window_controls import WindowControlButton
from ui.components.settings_cards import (
    AccentColorCard,
    AccentSwatchDot,
    CollapsibleTipCard,
    ColorSchemePicker,
    FormFieldRow,
    FullscreenHideListCard,
    GuideBanner,
    PageHeader,
    StatusPill,
    ThemedCardWidget,
    ThemedSettingCard,
    make_setting_card,
    theme_palette,
)
from ui.components.waterball import WaterBall
from ui.skins import list_skins, reload_custom_skins
from ui.theme import (
    DEFAULT_ACCENT_MODE,
    DEFAULT_COLOR_SCHEME,
    DEFAULT_CUSTOM_ACCENT,
    apply_app_theme,
    get_color_scheme,
    get_current_accent_mode,
    get_current_color_scheme_id,
    get_current_custom_accent,
    get_current_theme_mode,
    normalize_accent_mode,
    normalize_color_scheme,
    normalize_hex_color,
    parse_css_color,
    resolve_effective_accent,
    tint_icon_pixmap,
)
from ui.windows.guide_interface import GuideInterface, is_first_run_guide_needed


def _get_config_dir() -> str:
    return os.path.join(os.getcwd(), "config")


def _get_main_cfg() -> str:
    return os.path.join(_get_config_dir(), "main.toml")


def _get_links_cfg() -> str:
    return os.path.join(_get_config_dir(), "links.toml")


def ensure_cfg():
    cfg_dir = _get_config_dir()
    if not os.path.isdir(cfg_dir):
        os.makedirs(cfg_dir, exist_ok=True)
    for p in (_get_main_cfg(), _get_links_cfg()):
        if not os.path.exists(p):
            try:
                with open(p, "a", encoding="utf-8"):
                    pass
            except Exception:
                pass


def _parse_account_index(path: str) -> Optional[int]:
    """从 account_<n>.toml 解析真实账号编号，不匹配返回 None"""
    m = re.fullmatch(r"account_(\d+)\.toml", os.path.basename(path))
    return int(m.group(1)) if m else None


def list_account_files() -> List[str]:
    ensure_cfg()
    files = []
    cfg_dir = _get_config_dir()
    for f in os.listdir(cfg_dir):
        if _parse_account_index(f) is not None:
            files.append(os.path.join(cfg_dir, f))
    files.sort(key=lambda p: _parse_account_index(p) or 0)
    return files


def read_b64(s: str) -> str:
    try:
        return base64.b64decode(s.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""


def write_b64(s: str) -> str:
    try:
        return base64.b64encode(s.encode("utf-8")).decode("utf-8")
    except Exception:
        return ""


def is_auto_start_enabled() -> bool:
    """检查当前用户 Windows 开机自启注册表项是否已启用"""
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_READ,
        )
        val, _ = winreg.QueryValueEx(key, "ToudaWiFi")
        winreg.CloseKey(key)
        if val.startswith('"'):
            exe_path = val.split('"')[1]
        else:
            exe_path = val.split(maxsplit=1)[0]
        return os.path.exists(exe_path)
    except FileNotFoundError:
        return False
    except Exception:
        return False


def get_app_exe_path() -> str:
    """获取可执行文件路径（兼容 exe 和 .py 运行模式）"""
    if is_source():
        main_py = os.path.join(os.getcwd(), "main.py")
        if os.path.exists(main_py):
            return f'"{sys.executable}" "{main_py}"'
        return sys.executable
    return sys.executable


def set_auto_start_enabled(checked: bool):
    """写入或删除当前用户 Windows 开机自启注册表项"""
    key = winreg.OpenKey(
        winreg.HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\CurrentVersion\Run",
        0,
        winreg.KEY_SET_VALUE,
    )
    try:
        if checked:
            winreg.SetValueEx(key, "ToudaWiFi", 0, winreg.REG_SZ, get_app_exe_path())
        else:
            try:
                winreg.DeleteValue(key, "ToudaWiFi")
            except FileNotFoundError:
                pass
    finally:
        winreg.CloseKey(key)


class _AdaptiveSettingCardGroup(SettingCardGroup):
    """修复 SettingCardGroup 在 QVBoxLayout 中的真实堆叠高度计算，避免高卡片被裁切或与下组重叠。"""

    def _calc_required_height(self, width: Optional[int] = None) -> int:
        w = width if (width is not None and width > 0) else max(self.width(), 400)
        title_h = max(24, self.titleLabel.sizeHint().height())
        cards_h = self.cardLayout.heightForWidth(w)
        return title_h + 12 + cards_h

    def addSettingCard(self, card: QWidget):
        super().addSettingCard(card)
        self.adjustSize()

    def adjustSize(self):
        h = self._calc_required_height()
        self.setMinimumHeight(h)
        self.resize(self.width(), h)
        self.updateGeometry()

    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        return QSize(base.width(), self._calc_required_height())

    def minimumSizeHint(self) -> QSize:
        base = super().minimumSizeHint()
        return QSize(base.width(), self._calc_required_height())


class _BaseInterface(ScrollArea):
    """设置子页面基类：统一边距、透明视口与主题刷新钩子"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._theme_targets: list = []

        self.scrollWidget = QWidget()
        self.scrollWidget.setObjectName("scrollContent")
        self.scrollWidget.setStyleSheet("#scrollContent { background: transparent; }")
        self.vLayout = QVBoxLayout(self.scrollWidget)
        self.vLayout.setContentsMargins(32, 20, 32, 24)
        self.vLayout.setSpacing(18)
        self.setWidget(self.scrollWidget)
        self.setWidgetResizable(True)
        try:
            self.viewport().setStyleSheet("background: transparent;")
        except Exception:
            pass
        # 避免中间层成为原生窗口，防止下拉框弹出时父级判断出错
        try:
            self.setAttribute(Qt.WA_NativeWindow, False)
            self.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
            self.scrollWidget.setAttribute(Qt.WA_NativeWindow, False)
            self.viewport().setAttribute(Qt.WA_NativeWindow, False)
        except Exception:
            pass

    def addHeader(self, title: str, subtitle: str = "") -> PageHeader:
        header = PageHeader(title, subtitle, self.scrollWidget)
        self.vLayout.addWidget(header)
        self._theme_targets.append(header)
        return header

    def addGroup(self, title: str) -> SettingCardGroup:
        """创建自适应高度的 Fluent SettingCardGroup 分组容器"""
        group = _AdaptiveSettingCardGroup(title, self.scrollWidget)
        setFont(group.titleLabel, 15, QFont.Weight.DemiBold)
        self.vLayout.addWidget(group)
        return group

    def registerThemeTarget(self, widget):
        self._theme_targets.append(widget)
        return widget

    def refresh_theme(self):
        for target in self._theme_targets:
            if hasattr(target, "refresh_theme"):
                target.refresh_theme()

    def addFooterSpacer(self):
        self.vLayout.addStretch(1)


class GeneralInterface(_BaseInterface):
    """常规设置：状态检查、本地配置目录、启动选项与版本更新"""

    def __init__(self, parent=None, version: str = "v1.0.0", host=None):
        super().__init__(parent)
        self._version = version
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())
        self._update_thread = None
        self._update_worker = None

        header = self.addHeader(
            "常规设置",
            "管理校园网状态轮询频率、本地配置目录、系统启动选项与版本更新",
        )
        self.btnOpenGuide = TransparentPushButton(FIF.HELP, "新手引导", header)
        self.btnOpenGuide.clicked.connect(self._open_guide)
        header.add_right_widget(self.btnOpenGuide)

        # ── 网络与数据 ──
        g_general = self.addGroup("网络与数据")

        from src.network_mode import NETWORK_MODE_OPTIONS

        self.cmbNetworkMode = ComboBox(self.scrollWidget)
        for mode_id, mode_label in NETWORK_MODE_OPTIONS:
            self.cmbNetworkMode.addItem(mode_label, userData=mode_id)
        self.cmbNetworkMode.setMinimumWidth(240)
        self.cmbNetworkMode.currentIndexChanged.connect(self.onNetworkModeChanged)
        g_general.addSettingCard(
            make_setting_card(
                FIF.GLOBE,
                "网络工作模式",
                "自动感知校园网与校外宽带/手机流量；长期不使用校园网可选「仅校外代理模式」",
                self.cmbNetworkMode,
                parent=g_general,
            )
        )

        self.spinInterval = SpinBox(self.scrollWidget)
        self.spinInterval.setRange(10, 3600)
        self.spinInterval.setSingleStep(10)
        self.spinInterval.setFixedWidth(135)
        self.btnSaveInterval = PrimaryPushButton("保存", self.scrollWidget)
        self.btnSaveInterval.clicked.connect(self.saveInterval)
        g_general.addSettingCard(
            make_setting_card(
                FIF.SYNC,
                "WiFi 状态检查间隔（秒）",
                "定时检测校园网在线状态与剩余流量的周期，范围 10 – 3600 秒",
                self.spinInterval,
                self.btnSaveInterval,
                parent=g_general,
            )
        )

        self.btnOpenDir = PushButton(FIF.FOLDER, "打开目录", self.scrollWidget)
        self.btnOpenDir.clicked.connect(lambda: os.startfile(_get_config_dir()))
        g_general.addSettingCard(
            make_setting_card(
                FIF.FOLDER,
                "本地配置目录",
                "存放 main.toml、账号文件、自定义链接与自定义皮肤图片",
                self.btnOpenDir,
                parent=g_general,
            )
        )

        # ── 启动管理 ──
        g_startup = self.addGroup("启动选项")

        self.switchAutoStart = SwitchButton(self.scrollWidget)
        self.switchAutoStart.setOnText("开")
        self.switchAutoStart.setOffText("关")
        self.switchAutoStart.checkedChanged.connect(self.toggleAutoStart)
        g_startup.addSettingCard(
            make_setting_card(
                FIF.POWER_BUTTON,
                "开机自动启动",
                "登录 Windows 后自动运行 Touda WiFi（写入当前用户启动项）",
                self.switchAutoStart,
                parent=g_startup,
            )
        )

        self.switchAdmin = SwitchButton(self.scrollWidget)
        self.switchAdmin.setOnText("开")
        self.switchAdmin.setOffText("关")
        self.switchAdmin.checkedChanged.connect(self.toggleAdmin)
        g_startup.addSettingCard(
            make_setting_card(
                FIF.CERTIFICATE,
                "以管理员权限启动",
                "使用「切换 IP」或「WebVPN 全局代理」插件时推荐开启（打包版生效）",
                self.switchAdmin,
                parent=g_startup,
            )
        )

        self.switchSilent = SwitchButton(self.scrollWidget)
        self.switchSilent.setOnText("开")
        self.switchSilent.setOffText("关")
        self.switchSilent.checkedChanged.connect(self.toggleSilent)
        g_startup.addSettingCard(
            make_setting_card(
                FIF.HIDE,
                "静默启动到托盘",
                "启动后自动隐藏悬浮球，仅保留系统托盘图标与后台自动登录",
                self.switchSilent,
                parent=g_startup,
            )
        )

        # ── 更新管理 ──
        g_update = self.addGroup("版本与更新")

        self.switchAutoUpdate = SwitchButton(self.scrollWidget)
        self.switchAutoUpdate.setOnText("开")
        self.switchAutoUpdate.setOffText("关")
        self.switchAutoUpdate.checkedChanged.connect(self.toggleAutoUpdate)
        g_update.addSettingCard(
            make_setting_card(
                FIF.UPDATE,
                "启动时自动检查更新",
                "启动约 3 秒后静默查询 GitHub Releases 是否有新版本",
                self.switchAutoUpdate,
                parent=g_update,
            )
        )

        self.btnCheckNow = PushButton(FIF.SYNC, "立即检查更新", self.scrollWidget)
        self.btnCheckNow.clicked.connect(self.checkUpdateNow)
        g_update.addSettingCard(
            make_setting_card(
                FIF.INFO,
                f"当前版本 {self._version}",
                "手动联网检测最新版本与更新日志",
                self.btnCheckNow,
                parent=g_update,
            )
        )

        self.reload_from_config()
        self.addFooterSpacer()

    def _open_guide(self):
        sw = self.window()
        if hasattr(sw, "navigate_to"):
            sw.navigate_to("guideInterface")

    def reload_from_config(self):
        """从磁盘/缓存刷新本页所有控件状态（不触发保存信号）"""
        interval_ms = self.mainCfg.get("main", "timer_interval", 60000)
        try:
            interval_s = max(10, int(int(interval_ms) / 1000))
        except Exception:
            interval_s = 60
        self.spinInterval.blockSignals(True)
        self.spinInterval.setValue(interval_s)
        self.spinInterval.blockSignals(False)

        from src.network_mode import normalize_network_mode

        net_mode = normalize_network_mode(self.mainCfg.get("network", "mode", "auto"))
        self.cmbNetworkMode.blockSignals(True)
        idx = self.cmbNetworkMode.findData(net_mode)
        self.cmbNetworkMode.setCurrentIndex(idx if idx >= 0 else 0)
        self.cmbNetworkMode.blockSignals(False)

        self._load_startup_config()
        self._load_update_config()

    def onNetworkModeChanged(self, _index: int):
        mode = self.cmbNetworkMode.currentData()
        if not mode:
            return
        self.mainCfg.write("network", "mode", str(mode))
        if self._host is not None and hasattr(self._host, "set_network_mode"):
            try:
                self._host.set_network_mode(str(mode), persist=False)
            except Exception:
                logger.exception("即时应用网络工作模式失败")
        InfoBar.success(
            title="已切换网络模式",
            content=f"当前模式：{self.cmbNetworkMode.currentText()}",
            duration=1500,
            parent=self,
        )

    def _load_startup_config(self):
        """从配置和注册表加载启动相关的开关状态（阻止信号触发通知）"""
        self.switchAutoStart.blockSignals(True)
        self.switchAdmin.blockSignals(True)
        self.switchSilent.blockSignals(True)
        try:
            self.switchAutoStart.setChecked(self._is_auto_start_enabled())
            admin = self.mainCfg.get("startup", "run_as_admin", False)
            self.switchAdmin.setChecked(str(admin).lower() == "true" or admin is True)
            silent = self.mainCfg.get("startup", "silent", False)
            self.switchSilent.setChecked(str(silent).lower() == "true" or silent is True)
        finally:
            self.switchAutoStart.blockSignals(False)
            self.switchAdmin.blockSignals(False)
            self.switchSilent.blockSignals(False)

    @staticmethod
    def _is_auto_start_enabled() -> bool:
        return is_auto_start_enabled()

    @staticmethod
    def _is_source() -> bool:
        """检测是否为源码运行（而非打包 exe）"""
        return is_source()

    @staticmethod
    def _get_app_exe_path() -> str:
        """获取可执行文件路径（兼容 exe 和 .py 运行模式）"""
        return get_app_exe_path()

    def toggleAutoStart(self, checked: bool):
        """开关开机自启注册表项"""
        try:
            set_auto_start_enabled(checked)
            if checked:
                InfoBar.success(title="已开启", content="开机自启已启用", duration=1500, parent=self)
            else:
                InfoBar.info(title="已关闭", content="开机自启已禁用", duration=1500, parent=self)
        except Exception as e:
            InfoBar.error(title="操作失败", content=str(e), duration=2000, parent=self)
            self.switchAutoStart.setChecked(not checked)

    def toggleAdmin(self, checked: bool):
        """开关管理员启动（写入配置，启动时自动提权）"""
        if self._is_source() and checked:
            InfoBar.warning(
                title="提示",
                content="源码运行无需管理员权限，打包为 exe 后生效",
                duration=3000,
                parent=self,
            )
            self.switchAdmin.blockSignals(True)
            self.switchAdmin.setChecked(False)
            self.switchAdmin.blockSignals(False)
            return
        self.mainCfg.write("startup", "run_as_admin", checked)
        if checked:
            InfoBar.success(title="已开启", content="下次启动时将自动请求管理员权限", duration=2000, parent=self)
        else:
            InfoBar.info(title="已关闭", content="管理员启动已禁用", duration=1500, parent=self)

    def toggleSilent(self, checked: bool):
        """开关静默启动（写入配置，启动时自动隐藏窗口）"""
        self.mainCfg.write("startup", "silent", checked)
        if checked:
            InfoBar.success(title="已开启", content="下次启动时窗口将自动隐藏到托盘", duration=2000, parent=self)
        else:
            InfoBar.info(title="已关闭", content="静默启动已禁用", duration=1500, parent=self)

    def saveInterval(self):
        seconds = int(self.spinInterval.value())
        ms = max(10000, seconds * 1000)
        self.mainCfg.write("main", "timer_interval", ms)
        timer = getattr(self._host, "update_timer", None)
        if timer is not None:
            try:
                timer.setInterval(ms)
                InfoBar.success(title="已保存", content=f"已设置间隔为 {seconds} 秒，已立即生效", duration=1500, parent=self)
                return
            except Exception:
                logger.exception("即时更新轮询间隔失败")
        InfoBar.success(title="已保存", content=f"已设置间隔为 {seconds} 秒，重启软件后生效", duration=1500, parent=self)

    def _load_update_config(self):
        """加载更新相关的配置状态"""
        self.switchAutoUpdate.blockSignals(True)
        try:
            auto_check = self.mainCfg.get("update", "auto_check", True)
            self.switchAutoUpdate.setChecked(str(auto_check).lower() == "true" or auto_check is True)
        finally:
            self.switchAutoUpdate.blockSignals(False)

    def toggleAutoUpdate(self, checked: bool):
        """开关自动检查更新"""
        self.mainCfg.write("update", "auto_check", checked)
        if checked:
            InfoBar.success(title="已开启", content="下次启动时将自动检查更新", duration=2000, parent=self)
        else:
            InfoBar.info(title="已关闭", content="启动时将不再自动检查更新", duration=1500, parent=self)

    def checkUpdateNow(self):
        """立即检查更新"""
        try:
            thread_busy = self._update_thread is not None and self._update_thread.isRunning()
        except RuntimeError:
            thread_busy = False
            self._update_thread = None
            self._update_worker = None
        if thread_busy:
            return

        self.btnCheckNow.setEnabled(False)
        self.btnCheckNow.setText("检查中...")

        from src.touda import run_bg
        from src.update_checker import check_for_update

        current_version = self._version

        def do_check():
            return check_for_update(current_version)

        def on_finished(raw):
            if not shiboken6.isValid(self) or not shiboken6.isValid(self.btnCheckNow):
                return
            self.btnCheckNow.setEnabled(True)
            self.btnCheckNow.setText("立即检查更新")
            if self._update_thread is thread and self._update_worker is worker:
                self._update_thread = None
                self._update_worker = None

            if isinstance(raw, Exception):
                InfoBar.error(title="检查失败", content="网络异常，请稍后重试", duration=3000, parent=self)
                return
            if raw is None:
                InfoBar.info(title="已是最新版", content=f"当前 {current_version} 已是最新版本", duration=3000, parent=self)
                return

            existing = getattr(self, "_update_dialog", None)
            if existing is not None:
                try:
                    if existing.isVisible():
                        if existing.isMinimized():
                            existing.showNormal()
                        existing.raise_()
                        existing.activateWindow()
                        return
                except RuntimeError:
                    self._update_dialog = None

            from ui.components.frameless_dialog import UpdateDialog

            dlg = UpdateDialog(
                current_version=current_version,
                latest_tag=raw.tag_name,
                release_body=raw.body,
                download_url=raw.html_url,
                parent=self.window(),
            )
            self._update_dialog = dlg
            weak_self = weakref.ref(self)

            def _clear_ref(*_a, d=dlg, ws=weak_self):
                inst = ws()
                if inst is not None and getattr(inst, "_update_dialog", None) is d:
                    inst._update_dialog = None

            dlg.finished.connect(_clear_ref)
            dlg.destroyed.connect(_clear_ref)
            dlg.setWindowModality(Qt.NonModal)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()

        thread, worker = run_bg(do_check, "检查更新", on_finished)
        self._update_thread = thread
        self._update_worker = worker


class SkinInterface(_BaseInterface):
    """外观与皮肤设置：界面明暗主题、悬浮球皮肤与多状态预览、屏幕吸边及实时流量显示"""

    def __init__(self, parent=None, host=None):
        super().__init__(parent)
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())

        self.addHeader(
            "外观与皮肤",
            "切换界面明暗主题、自定义悬浮球视觉皮肤与状态预览，并配置屏幕吸边、全屏自动隐藏及实时流量显示",
        )

        # ── 皮肤预览主卡片 ──
        heroCard = ThemedCardWidget(self.scrollWidget)
        hp = QHBoxLayout(heroCard)
        hp.setContentsMargins(20, 18, 20, 18)
        hp.setSpacing(20)

        # 左侧预览舞台
        self.previewStage = QWidget(heroCard)
        self.previewStage.setObjectName("previewStage")
        self.previewStage.setFixedSize(164, 164)
        stageLay = QVBoxLayout(self.previewStage)
        stageLay.setContentsMargins(12, 12, 12, 10)
        stageLay.setSpacing(6)
        self.skinPreview = WaterBall(108, parent=self.previewStage)
        self.skinPreview.setFixedSize(108, 108)
        self.skinPreview.set_progress(78)
        stageLay.addWidget(self.skinPreview, 0, Qt.AlignCenter)
        self.lblPreviewHint = CaptionLabel("悬停查看动效", self.previewStage)
        self.lblPreviewHint.setAlignment(Qt.AlignCenter)
        stageLay.addWidget(self.lblPreviewHint)
        hp.addWidget(self.previewStage, 0, Qt.AlignVCenter)

        # 右侧控制与介绍
        infoCol = QVBoxLayout()
        infoCol.setContentsMargins(0, 2, 0, 2)
        infoCol.setSpacing(10)

        topRow = QHBoxLayout()
        topRow.setSpacing(10)
        topRow.addWidget(StrongBodyLabel("当前皮肤", heroCard))
        self.cmbSkin = ComboBox(heroCard)
        self.cmbSkin.setMinimumWidth(180)
        try:
            self.cmbSkin.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.btnRefreshSkins = PushButton(FIF.SYNC, "刷新", heroCard)
        self.btnRefreshSkins.clicked.connect(self.reloadSkins)
        self.btnSkinDir = PushButton(FIF.FOLDER, "打开皮肤目录", heroCard)
        self.btnSkinDir.clicked.connect(self._open_skin_dir)
        topRow.addWidget(self.cmbSkin, 1)
        topRow.addWidget(self.btnRefreshSkins)
        topRow.addWidget(self.btnSkinDir)
        infoCol.addLayout(topRow)

        self.lblSkinDesc = CaptionLabel("", heroCard)
        self.lblSkinDesc.setWordWrap(True)
        infoCol.addWidget(self.lblSkinDesc)

        # 模拟状态切换按钮组
        simRow = QHBoxLayout()
        simRow.setSpacing(6)
        simLabel = CaptionLabel("预览状态:", heroCard)
        simRow.addWidget(simLabel)
        self._simButtons: list[PillPushButton] = []
        sim_states = [
            ("在线 78%", "已登录", 220.0, 1000.0, 78.0),
            ("流量紧张", "已登录", 850.0, 1000.0, 15.0),
            ("无限流", "无限流", 0.0, 0.0, 100.0),
            ("未登录", "未登录", 0.0, 0.0, 0.0),
        ]
        for idx, (label, st, used, total, pct) in enumerate(sim_states):
            btn = PillPushButton(label, heroCard)
            btn.setCheckable(True)
            btn.setChecked(idx == 0)
            btn.clicked.connect(
                lambda _c=False, b=btn, s=st, u=used, t=total, p=pct: self._preview_state(b, s, u, t, p)
            )
            simRow.addWidget(btn)
            self._simButtons.append(btn)
        simRow.addStretch(1)
        infoCol.addLayout(simRow)

        tipLabel = CaptionLabel(
            "小提示：将自定义 PNG / JPG / WebP 图片放入 config/skins 目录后点击「刷新」，即可作为头像皮肤使用。",
            heroCard,
        )
        tipLabel.setWordWrap(True)
        infoCol.addWidget(tipLabel)
        infoCol.addStretch(1)

        hp.addLayout(infoCol, 1)
        self.vLayout.addWidget(heroCard)

        # ── 界面主题 ──
        g_theme = self.addGroup("界面主题")

        self.cmbTheme = ComboBox(self.scrollWidget)
        self.cmbTheme.setMinimumWidth(135)
        self.cmbTheme.addItems(["自动", "浅色", "深色"])
        try:
            self.cmbTheme.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbTheme.currentIndexChanged.connect(self.applyTheme)
        g_theme.addSettingCard(
            make_setting_card(
                FIF.BRUSH,
                "应用主题",
                "切换设置、弹窗与插件界面的明暗模式，默认跟随 Windows 系统设置",
                self.cmbTheme,
                parent=g_theme,
            )
        )

        self.colorSchemePicker = ColorSchemePicker(g_theme)
        self.colorSchemePicker.schemeSelected.connect(self.applyColorScheme)
        g_theme.addSettingCard(self.colorSchemePicker)
        self.registerThemeTarget(self.colorSchemePicker)

        self.accentColorCard = AccentColorCard(g_theme)
        self.accentColorCard.accentChanged.connect(self.applyAccentColor)
        g_theme.addSettingCard(self.accentColorCard)
        self.registerThemeTarget(self.accentColorCard)
        g_theme.adjustSize()

        # ── 贴边与交互 ──
        g_dock = self.addGroup("贴边与隐藏")

        self.switchEdgeSnap = SwitchButton(self.scrollWidget)
        self.switchEdgeSnap.setOnText("开")
        self.switchEdgeSnap.setOffText("关")
        self.switchEdgeSnap.checkedChanged.connect(self.toggleEdgeSnap)
        g_dock.addSettingCard(
            make_setting_card(
                FIF.PIN,
                "屏幕边缘吸附",
                "拖拽悬浮球靠近屏幕上 / 左 / 右 / 下边缘时自动贴合吸附",
                self.switchEdgeSnap,
                parent=g_dock,
            )
        )

        self.switchEdgeAutoHide = SwitchButton(self.scrollWidget)
        self.switchEdgeAutoHide.setOnText("开")
        self.switchEdgeAutoHide.setOffText("关")
        self.switchEdgeAutoHide.checkedChanged.connect(self.toggleEdgeAutoHide)
        g_dock.addSettingCard(
            make_setting_card(
                FIF.HIDE,
                "贴边自动收起",
                "吸附边缘且鼠标移开后自动收缩为轻量状态条，鼠标移入立即展开",
                self.switchEdgeAutoHide,
                parent=g_dock,
            )
        )

        # ── 全屏自动隐藏 ──
        self.fullscreenGroup = self.addGroup("全屏自动隐藏")

        self.cmbFullscreenHideMode = ComboBox(self.scrollWidget)
        self.cmbFullscreenHideMode.setMinimumWidth(190)
        for fs_id, fs_label in FULLSCREEN_HIDE_MODE_OPTIONS:
            self.cmbFullscreenHideMode.addItem(fs_label, userData=fs_id)
        try:
            self.cmbFullscreenHideMode.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbFullscreenHideMode.currentIndexChanged.connect(self.applyFullscreenHideMode)
        self.fullscreenGroup.addSettingCard(
            make_setting_card(
                FIF.FULL_SCREEN,
                "全屏自动隐藏",
                "当悬浮球所在显示器出现全屏窗口时自动隐藏，退出全屏后无感恢复",
                self.cmbFullscreenHideMode,
                parent=self.fullscreenGroup,
            )
        )

        self.fullscreenHideListCard = FullscreenHideListCard(self.fullscreenGroup)
        self.fullscreenHideListCard.appsChanged.connect(self.applyFullscreenHideApps)
        self.fullscreenGroup.addSettingCard(self.fullscreenHideListCard)
        self.registerThemeTarget(self.fullscreenHideListCard)
        self.fullscreenGroup.adjustSize()

        # ── 实时流量显示 ──
        g_traffic = self.addGroup("实时流量显示")

        self.cmbTrafficMode = ComboBox(self.scrollWidget)
        self.cmbTrafficMode.setMinimumWidth(160)
        for m_id, m_label in (
            ("always", "胶囊与悬停浮卡"),
            ("capsule", "仅网速胶囊"),
            ("hover", "仅悬停浮卡"),
            ("off", "关闭"),
        ):
            self.cmbTrafficMode.addItem(m_label, userData=m_id)
        try:
            self.cmbTrafficMode.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbTrafficMode.currentIndexChanged.connect(self.applyTrafficMode)
        g_traffic.addSettingCard(
            make_setting_card(
                FIF.SPEED_HIGH,
                "实时网速显示模式",
                "在悬浮球旁实时显示本机上下行速率；开启 WebVPN 代理插件时自动额外展示代理流量",
                self.cmbTrafficMode,
                parent=g_traffic,
            )
        )

        self._load_config()
        self.cmbSkin.currentIndexChanged.connect(self.applySkin)
        self.addFooterSpacer()

    def _preview_state(self, active_btn: PillPushButton, state: str, used: float, total: float, pct: float):
        for btn in self._simButtons:
            btn.setChecked(btn is active_btn)
        self.skinPreview.set_wifi_state(state, used, total)
        self.skinPreview.set_progress(pct)

    def _load_config(self):
        """加载皮肤与吸边配置（阻止信号触发通知）"""
        reload_custom_skins()
        skins = list_skins()
        cur_skin = str(self.mainCfg.get("ui", "skin", "crystal") or "crystal")

        self.cmbSkin.blockSignals(True)
        self.cmbTheme.blockSignals(True)
        self.switchEdgeSnap.blockSignals(True)
        self.switchEdgeAutoHide.blockSignals(True)
        self.cmbTrafficMode.blockSignals(True)
        try:
            self.cmbSkin.clear()
            selected_idx = 0
            for idx, skin in enumerate(skins):
                self.cmbSkin.addItem(skin.metadata.name, userData=skin.metadata.id)
                if skin.metadata.id == cur_skin:
                    selected_idx = idx
            if self.cmbSkin.count() > 0:
                self.cmbSkin.setCurrentIndex(selected_idx)
                active_skin = skins[selected_idx]
                self.skinPreview.set_skin(active_skin.metadata.id)
                self.lblSkinDesc.setText(active_skin.metadata.description)

            theme_value = str(self.mainCfg.get("ui", "theme", "auto") or "auto").lower()
            self.cmbTheme.setCurrentIndex({"auto": 0, "light": 1, "dark": 2}.get(theme_value, 0))

            scheme_val = normalize_color_scheme(
                self.mainCfg.get("ui", "color_scheme", DEFAULT_COLOR_SCHEME)
            )
            self.colorSchemePicker.set_current_scheme(scheme_val, emit=False)

            accent_mode = normalize_accent_mode(
                self.mainCfg.get("ui", "accent_mode", DEFAULT_ACCENT_MODE)
            )
            custom_accent = normalize_hex_color(
                self.mainCfg.get("ui", "custom_accent", DEFAULT_CUSTOM_ACCENT)
            )
            self.accentColorCard.set_accent_state(accent_mode, custom_accent, emit=False)

            snap_raw = self.mainCfg.get("ui", "edge_snap", True)
            snap_on = str(snap_raw).lower() == "true" or snap_raw is True
            self.switchEdgeSnap.setChecked(snap_on)

            hide_raw = self.mainCfg.get("ui", "edge_auto_hide", True)
            hide_on = str(hide_raw).lower() == "true" or hide_raw is True
            self.switchEdgeAutoHide.setChecked(hide_on)
            self.switchEdgeAutoHide.setEnabled(snap_on)

            tr_mode = str(self.mainCfg.get("ui", "traffic_display", "always") or "always").strip().lower()
            tr_idx = self.cmbTrafficMode.findData(tr_mode)
            self.cmbTrafficMode.setCurrentIndex(tr_idx if tr_idx >= 0 else 0)
        finally:
            self.cmbSkin.blockSignals(False)
            self.cmbTheme.blockSignals(False)
            self.switchEdgeSnap.blockSignals(False)
            self.switchEdgeAutoHide.blockSignals(False)
            self.cmbTrafficMode.blockSignals(False)
        self.reload_fullscreen_config()

    def reload_fullscreen_config(self):
        """从配置同步全屏自动隐藏模式与规则列表（不触发保存信号）。"""
        fs_mode = normalize_fullscreen_hide_mode(
            self.mainCfg.get("ui", "fullscreen_hide_mode", FULLSCREEN_HIDE_MODE_LIST)
        )
        fs_apps = normalize_fullscreen_hide_apps(
            self.mainCfg.get("ui", "fullscreen_hide_apps", [])
        )
        self.cmbFullscreenHideMode.blockSignals(True)
        try:
            idx = self.cmbFullscreenHideMode.findData(fs_mode)
            self.cmbFullscreenHideMode.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self.cmbFullscreenHideMode.blockSignals(False)
        self.fullscreenHideListCard.set_state(fs_mode, fs_apps)
        self.fullscreenGroup.adjustSize()

    def applyFullscreenHideMode(self, *_):
        mode = normalize_fullscreen_hide_mode(self.cmbFullscreenHideMode.currentData())
        self.mainCfg.write("ui", "fullscreen_hide_mode", mode)
        self.fullscreenHideListCard.set_state(mode, self.fullscreenHideListCard.apps())
        if self._host is not None and hasattr(self._host, "set_fullscreen_hide_mode"):
            try:
                self._host.set_fullscreen_hide_mode(mode, persist=False)
            except Exception:
                logger.exception("即时更新全屏自动隐藏模式失败")
        InfoBar.success(
            title="已应用",
            content=f"全屏自动隐藏：{self.cmbFullscreenHideMode.currentText()}",
            duration=1200,
            parent=self,
        )

    def applyFullscreenHideApps(self, apps: list):
        norm_apps = normalize_fullscreen_hide_apps(apps)
        self.mainCfg.write("ui", "fullscreen_hide_apps", norm_apps)
        if self._host is not None and hasattr(self._host, "set_fullscreen_hide_apps"):
            try:
                self._host.set_fullscreen_hide_apps(norm_apps, persist=False)
            except Exception:
                logger.exception("即时更新全屏自动隐藏列表失败")
        InfoBar.success(
            title="已保存",
            content=f"全屏隐藏窗口列表已更新（当前 {len(norm_apps)} 项）",
            duration=1200,
            parent=self,
        )

    def scroll_to_fullscreen_section(self):
        """滚动定位到「全屏自动隐藏」设置分组。"""
        try:
            self.ensureWidgetVisible(self.fullscreenGroup, 0, 24)
        except Exception:
            pass

    def reloadSkins(self):
        self._load_config()
        InfoBar.success(title="已刷新", content="皮肤列表已更新", duration=1200, parent=self)

    def _open_skin_dir(self):
        skin_dir = os.path.join(_get_config_dir(), "skins")
        os.makedirs(skin_dir, exist_ok=True)
        os.startfile(skin_dir)

    def applySkin(self, *_):
        skin_id = self.cmbSkin.currentData()
        if not skin_id:
            return
        self.mainCfg.write("ui", "skin", skin_id)
        self.skinPreview.set_skin(skin_id)
        for skin in list_skins():
            if skin.metadata.id == skin_id:
                self.lblSkinDesc.setText(skin.metadata.description)
                break
        if self._host is not None and hasattr(self._host, "set_skin"):
            try:
                self._host.set_skin(skin_id, persist=False)
            except Exception:
                logger.exception("即时切换悬浮球皮肤失败")
        InfoBar.success(title="已切换", content=f"悬浮球皮肤: {self.cmbSkin.currentText()}", duration=1200, parent=self)

    def toggleEdgeSnap(self, checked: bool):
        self.mainCfg.write("ui", "edge_snap", checked)
        self.switchEdgeAutoHide.setEnabled(checked)
        if self._host is not None and hasattr(self._host, "set_edge_snap"):
            try:
                self._host.set_edge_snap(checked, persist=False)
            except Exception:
                logger.exception("即时更新屏幕吸边失败")
        if checked:
            InfoBar.success(title="已开启", content="悬浮球靠近屏幕边缘将自动吸附", duration=1500, parent=self)
        else:
            InfoBar.info(title="已关闭", content="已禁用屏幕吸边", duration=1500, parent=self)

    def toggleEdgeAutoHide(self, checked: bool):
        self.mainCfg.write("ui", "edge_auto_hide", checked)
        if self._host is not None and hasattr(self._host, "set_edge_auto_hide"):
            try:
                self._host.set_edge_auto_hide(checked, persist=False)
            except Exception:
                logger.exception("即时更新贴边自动隐藏失败")
        if checked:
            InfoBar.success(title="已开启", content="吸边后鼠标移开将自动收缩为条状，悬停展开", duration=1500, parent=self)
        else:
            InfoBar.info(title="已关闭", content="贴边后将保持完整显示", duration=1500, parent=self)

    def applyTrafficMode(self, *_):
        mode = self.cmbTrafficMode.currentData() or "always"
        self.mainCfg.write("ui", "traffic_display", mode)
        if self._host is not None and hasattr(self._host, "set_traffic_display_mode"):
            try:
                self._host.set_traffic_display_mode(mode, persist=False)
            except Exception:
                logger.exception("即时更新实时流量显示模式失败")
        InfoBar.success(title="已应用", content=f"实时流量显示: {self.cmbTrafficMode.currentText()}", duration=1200, parent=self)

    def applyColorScheme(self, scheme_id: str):
        norm = normalize_color_scheme(scheme_id)
        apply_app_theme(color_scheme=norm, cfg=self.mainCfg, save=True)
        try:
            sw = self.window()
            if hasattr(sw, "applyCustomStyleForTheme"):
                sw.applyCustomStyleForTheme(Theme.DARK if isDarkTheme() else Theme.LIGHT)
        except Exception:
            pass
        self.accentColorCard.refresh_theme()
        scheme = get_color_scheme(norm)
        acc_mode = get_current_accent_mode()
        if acc_mode == "system":
            extra = "（强调色仍由系统强调色覆盖）"
        elif acc_mode == "custom":
            extra = f"（强调色仍由自定义 {get_current_custom_accent().upper()} 覆盖）"
        else:
            extra = ""
        InfoBar.success(
            title="已切换配色",
            content=f"主题配色已切换为「{scheme.name}」{extra}",
            duration=1500,
            parent=self,
        )

    def applyAccentColor(self, accent_mode: str, custom_accent: str):
        norm_mode = normalize_accent_mode(accent_mode)
        norm_hex = normalize_hex_color(custom_accent)
        apply_app_theme(
            accent_mode=norm_mode,
            custom_accent=norm_hex,
            cfg=self.mainCfg,
            save=True,
        )
        try:
            sw = self.window()
            if hasattr(sw, "applyCustomStyleForTheme"):
                sw.applyCustomStyleForTheme(Theme.DARK if isDarkTheme() else Theme.LIGHT)
        except Exception:
            pass
        if norm_mode == "system":
            msg = "强调色已切换为跟随 Windows 系统强调色"
        elif norm_mode == "custom":
            msg = f"强调色已设置为自定义 {norm_hex.upper()}"
        else:
            msg = f"强调色已恢复跟随「{get_color_scheme().name}」默认"
        InfoBar.success(title="强调色已更新", content=msg, duration=1200, parent=self)

    def refresh_theme(self):
        cur_mode = get_current_theme_mode()
        self.cmbTheme.blockSignals(True)
        try:
            self.cmbTheme.setCurrentIndex({"auto": 0, "light": 1, "dark": 2}.get(cur_mode, 0))
        finally:
            self.cmbTheme.blockSignals(False)
        self.colorSchemePicker.set_current_scheme(get_current_color_scheme_id(), emit=False)
        self.accentColorCard.set_accent_state(
            get_current_accent_mode(),
            get_current_custom_accent(),
            emit=False,
        )
        super().refresh_theme()

    def applyTheme(self, *_):
        idx = self.cmbTheme.currentIndex()
        val = "auto" if idx == 0 else ("light" if idx == 1 else "dark")
        apply_app_theme(theme_mode=val, cfg=self.mainCfg, save=True, set_theme_fn=setTheme)
        try:
            sw = self.window()
            if hasattr(sw, "applyCustomStyleForTheme"):
                sw.applyCustomStyleForTheme(Theme.DARK if isDarkTheme() else Theme.LIGHT)
        except Exception:
            pass
        InfoBar.success(title="已应用", content=f"主题已切换为 {self.cmbTheme.currentText()}", duration=1200, parent=self)


class WebVpnInterface(_BaseInterface):
    """WebVPN 设置：账号/密码/密钥，实时口令预览与新手获取指引"""

    def __init__(self, parent=None, host=None):
        super().__init__(parent)
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())

        header = self.addHeader(
            "WebVPN 设置",
            "配置汕大 WebVPN 登录凭据与数盾动态口令密钥，实现免密登录与链接自动转换",
        )
        self.twfidStatusPill = StatusPill("未缓存 TWFID", "muted", header)
        header.add_right_widget(self.twfidStatusPill)
        self.registerThemeTarget(self.twfidStatusPill)

        # ── 凭据编辑卡片 ──
        formCard = ThemedCardWidget(self.scrollWidget)
        fl = QVBoxLayout(formCard)
        fl.setContentsMargins(20, 18, 20, 18)
        fl.setSpacing(14)

        formTitle = StrongBodyLabel("账号与动态口令密钥", formCard)
        setFont(formTitle, 15, QFont.Weight.DemiBold)
        fl.addWidget(formTitle)

        self.editName = LineEdit(formCard)
        self.editName.setPlaceholderText("WebVPN 用户名（一般为学号，如 24sanzhang）")
        self.editName.setClearButtonEnabled(True)
        fl.addWidget(FormFieldRow("用户名", self.editName, 96, parent=formCard))

        self.editPwd = PasswordLineEdit(formCard)
        self.editPwd.setPlaceholderText("WebVPN 登录密码")
        fl.addWidget(FormFieldRow("密码", self.editPwd, 96, parent=formCard))

        self.editKey = LineEdit(formCard)
        self.editKey.setPlaceholderText("生成动态口令 (TOTP) 的 Base32 密钥")
        self.editKey.setClearButtonEnabled(True)
        self.editKey.textChanged.connect(self._update_totp_preview)
        self.editName.returnPressed.connect(self.editPwd.setFocus)
        self.editPwd.returnPressed.connect(self.editKey.setFocus)
        self.editKey.returnPressed.connect(self.save)
        fl.addWidget(
            FormFieldRow(
                "TOTP 密钥",
                self.editKey,
                96,
                hint="保存后程序将自动生成 6 位动态口令，无需每次打开数盾 App 扫码",
                parent=formCard,
            )
        )

        # 仅在本页可见且密钥有效时运行的整秒对齐精准倒计时刷新器，保证 6 位口令永不过期
        self._otp_timer = QTimer(self)
        self._otp_timer.setSingleShot(True)
        self._otp_timer.setTimerType(Qt.PreciseTimer)
        self._otp_timer.timeout.connect(self._tick_totp_preview)

        # 实时动态口令预览行
        otpRow = QHBoxLayout()
        otpRow.setContentsMargins(108, 0, 0, 0)
        otpRow.setSpacing(10)
        self.otpPreviewPill = StatusPill("输入密钥后可实时验证 6 位动态口令", "muted", formCard)
        self.registerThemeTarget(self.otpPreviewPill)
        self.btnCopyOtp = TransparentPushButton(FIF.COPY, "复制口令", formCard)
        self.btnCopyOtp.clicked.connect(self._copy_current_otp)
        self.btnCopyOtp.setEnabled(False)
        self.btnImportOtp = TransparentPushButton(FIF.QRCODE, "扫码 / 链接导入", formCard)
        self.btnImportOtp.clicked.connect(self._import_totp_key)
        otpRow.addWidget(self.otpPreviewPill)
        otpRow.addWidget(self.btnCopyOtp)
        otpRow.addWidget(self.btnImportOtp)
        otpRow.addStretch(1)
        fl.addLayout(otpRow)

        # 按钮操作行
        btnRow = QHBoxLayout()
        btnRow.setSpacing(10)
        self.btnCopyTwfid = PushButton(FIF.COPY, "复制 TWFID", formCard)
        self.btnClearTwfid = PushButton(FIF.DELETE, "清空 TWFID", formCard)
        self.btnSave = PrimaryPushButton(FIF.SAVE, "保存设置", formCard)
        self.btnSave.clicked.connect(self.save)
        self.btnCopyTwfid.clicked.connect(self.copyTwfid)
        self.btnClearTwfid.clicked.connect(self.clearTwfid)
        btnRow.addWidget(self.btnCopyTwfid)
        btnRow.addWidget(self.btnClearTwfid)
        btnRow.addStretch(1)
        btnRow.addWidget(self.btnSave)
        fl.addLayout(btnRow)

        self.vLayout.addWidget(formCard)

        # ── 新手指引卡片 ──
        self.guideTipCard = CollapsibleTipCard(
            "新手必看：如何获取数盾动态口令密钥 (Key)？",
            "只需获取一次 Base32 密钥即可自动完成双因素认证",
            [
                "若尚未激活 WebVPN，请先到「汕大服务号」激活；若已绑定数盾 App，需先在 汕大服务号 中解绑动态口令。",
                "使用浏览器打开汕大 WebVPN 并登录，在弹出的数盾扫码绑定界面点击「切换为另一种格式 / 无法扫码」。",
                "复制页面显示的密钥文本并填入上方「TOTP 密钥」，若下方预览显示 6 位数字与数盾一致，点击「保存设置」即可。",
                "最后完成网页上后续的步骤登录，使绑定正式生效。",
            ],
            expanded=True,
            icon=FIF.HELP,
            parent=self.scrollWidget,
        )
        self.registerThemeTarget(self.guideTipCard)
        self.vLayout.addWidget(self.guideTipCard)

        self.load()
        self.addFooterSpacer()

    def load(self):
        name = self.mainCfg.get("webvpn", "name", "")
        pwd_b64 = self.mainCfg.get("webvpn", "password", "")
        key = self.mainCfg.get("webvpn", "key", "")
        self.editName.setText(name or "")
        self.editPwd.setText(read_b64(pwd_b64) if pwd_b64 else "")
        self.editKey.setText(key or "")
        self._update_totp_preview(key or "")
        self._refresh_twfid_badge()

    def _refresh_twfid_badge(self):
        twfid = str(self.mainCfg.get("webvpn", "twfid", "") or "").strip()
        if twfid:
            self.twfidStatusPill.set_state("TWFID 会话已缓存", "success")
        else:
            self.twfidStatusPill.set_state("暂无缓存 TWFID", "muted")

    def showEvent(self, event):
        super().showEvent(event)
        try:
            from src.totp_utils import TotpClockSync

            if TotpClockSync.is_enabled() and not TotpClockSync.is_synced():
                TotpClockSync.sync_async()
        except Exception:
            pass
        self._update_totp_preview(self.editKey.text())

    def hideEvent(self, event):
        if self._otp_timer.isActive():
            self._otp_timer.stop()
        super().hideEvent(event)

    def _tick_totp_preview(self):
        if not self.isVisible():
            self._otp_timer.stop()
            return
        self._update_totp_preview(self.editKey.text())

    def _update_totp_preview(self, key_text: str):
        key = (key_text or "").strip().replace(" ", "")
        if not key:
            if self._otp_timer.isActive():
                self._otp_timer.stop()
            self.otpPreviewPill.set_state("输入密钥后可实时验证 6 位动态口令", "muted")
            self.otpPreviewPill.setToolTip("")
            self.btnCopyOtp.setEnabled(False)
            return
        try:
            from src.totp_utils import (
                TotpClockSync,
                generate_totp,
                get_totp_now,
                ms_until_next_second,
            )

            now = get_totp_now()
            code, remain, _ = generate_totp(key, at_time=now)
            kind = "warning" if remain <= 5 else "success"
            self.otpPreviewPill.set_state(f"实时动态口令: {code} ({remain}s)", kind)
            st = TotpClockSync.get_status()
            if st.get("synced"):
                off = float(st.get("offset_sec", 0.0) or 0.0)
                src = str(st.get("source") or "网络时间")
                if abs(off) >= 1.0:
                    direction = "慢" if off > 0 else "快"
                    self.otpPreviewPill.setToolTip(
                        f"已通过 {src} 自动校时（本机{direction} {abs(off):.1f}s）"
                    )
                else:
                    self.otpPreviewPill.setToolTip(f"已通过 {src} 校时（偏差 {off:+.2f}s）")
            else:
                self.otpPreviewPill.setToolTip("")
            self.btnCopyOtp.setEnabled(True)
            if self.isVisible():
                self._otp_timer.start(ms_until_next_second(now))
        except Exception:
            if self._otp_timer.isActive():
                self._otp_timer.stop()
            self.otpPreviewPill.set_state("密钥格式无效，请检查 Base32 字符", "warning")
            self.otpPreviewPill.setToolTip("")
            self.btnCopyOtp.setEnabled(False)

    def _import_totp_key(self):
        from src.totp_utils import run_totp_import_dialog

        items = run_totp_import_dialog(parent=self, webvpn_mode=True)
        if not items:
            return
        first = items[0]
        self.editKey.setText(first.secret)
        if first.account and not self.editName.text().strip():
            self.editName.setText(first.account)
        pm = getattr(self._host, "pm", None) or getattr(self.window(), "_pm", None)
        if pm is not None and hasattr(pm, "notify_webvpn_key_changed"):
            pm.notify_webvpn_key_changed(self.editName.text().strip() or first.account, first.secret)
        InfoBar.success(
            title="已导入数盾密钥",
            content="密钥已填入并同步至 TOTP 验证器，点击「保存设置」生效",
            duration=2200,
            parent=self,
        )

    def _copy_current_otp(self):
        key = self.editKey.text().strip().replace(" ", "")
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

    def save(self):
        name = self.editName.text().strip()
        pwd = self.editPwd.text()
        key = self.editKey.text().strip().replace(" ", "")
        if not name or not pwd or not key:
            InfoBar.warning(title="缺少信息", content="请填写完整 用户名 / 密码 / 密钥", duration=2000, parent=self)
            return
        self.mainCfg.write_many(
            {"webvpn": {"name": name, "password": write_b64(pwd), "key": key}}
        )
        from src.touda import webvpn as WebVpnCls

        WebVpnCls.update_config(name, pwd, key)
        pm = getattr(self._host, "pm", None) or getattr(self.window(), "_pm", None)
        if pm is not None and hasattr(pm, "notify_webvpn_key_changed"):
            pm.notify_webvpn_key_changed(name, key)
        if pm is not None and hasattr(pm, "notify_account_changed"):
            pm.notify_account_changed({"index": -1, "name": name, "source": "webvpn", "reconnecting": False})
        InfoBar.success(title="已保存", content="WebVPN 设置已保存并立即生效", duration=1500, parent=self)

    def copyTwfid(self):
        twfid = self.mainCfg.get("webvpn", "twfid", "")
        if not twfid:
            InfoBar.info(title="空 TWFID", content="当前未保存 TWFID", duration=1500, parent=self)
            return
        from PySide6.QtWidgets import QApplication

        QApplication.clipboard().setText(str(twfid))
        InfoBar.success(title="已复制", content="TWFID 已复制到剪贴板", duration=1200, parent=self)

    def clearTwfid(self):
        self.mainCfg.write("webvpn", "twfid", "")
        vpn = getattr(self._host, "webvpn", None)
        if vpn is not None and hasattr(vpn, "clear_session"):
            try:
                vpn.clear_session()
            except Exception:
                logger.exception("清空内存 WebVPN 会话失败")
        else:
            from src.touda import webvpn as WebVpnCls

            WebVpnCls._twfid = ""
        self._refresh_twfid_badge()
        InfoBar.success(title="已清空", content="已清空 TWFID，下次操作将重新认证", duration=1200, parent=self)


class AccountsInterface(_BaseInterface):
    """账户管理：新增/修改/删除/切换 WiFi 账户"""

    def __init__(self, parent=None, host=None):
        super().__init__(parent)
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())

        header = self.addHeader(
            "WiFi 账户管理",
            "配置用于校园网自动登录的账号，支持保存多个账号并通过悬浮球右键菜单一键切换",
        )
        self.currentAccountPill = StatusPill("当前默认: 0 号", "info", header)
        header.add_right_widget(self.currentAccountPill)
        self.registerThemeTarget(self.currentAccountPill)

        # 新手引导横幅（当主账号尚未填写时显示）
        self.emptyGuideBanner = GuideBanner(
            "新用户提示：尚未设置主账号 (account_0)",
            "请在下方输入你的汕大校园网账号与密码后点击「保存修改」，启动时将自动登录并显示流量。",
            icon=FIF.INFO,
            kind="warning",
            parent=self.scrollWidget,
        )
        self.registerThemeTarget(self.emptyGuideBanner)
        self.vLayout.addWidget(self.emptyGuideBanner)

        # ── 账号选择卡片 ──
        selCard = ThemedCardWidget(self.scrollWidget)
        sl = QVBoxLayout(selCard)
        sl.setContentsMargins(20, 16, 20, 16)
        sl.setSpacing(12)

        selTitle = StrongBodyLabel("账号列表与切换", selCard)
        setFont(selTitle, 15, QFont.Weight.DemiBold)
        sl.addWidget(selTitle)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.combo = ComboBox(selCard)
        self.combo.setMinimumWidth(240)
        try:
            self.combo.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.btnRefresh = ToolButton(FIF.SYNC, selCard)
        self.btnRefresh.setToolTip("刷新账号列表")
        self.btnMakeCurrent = PrimaryPushButton(FIF.ACCEPT, "设为当前账号", selCard)
        self.btnDel = PushButton(FIF.DELETE, "删除选中", selCard)

        self.combo.currentIndexChanged.connect(self.load_current_to_editor)
        self.btnRefresh.clicked.connect(self.reload)
        self.btnMakeCurrent.clicked.connect(self.makeCurrent)
        self.btnDel.clicked.connect(self.deleteAccount)

        row.addWidget(self.combo, 1)
        row.addWidget(self.btnRefresh)
        row.addWidget(self.btnMakeCurrent)
        row.addWidget(self.btnDel)
        sl.addLayout(row)

        tipSel = CaptionLabel(
            "提示：0 号账户为主账户不可删除但可随时修改；设为当前账号后，下次启动或后台重连将默认使用它。",
            selCard,
        )
        tipSel.setWordWrap(True)
        sl.addWidget(tipSel)
        self.vLayout.addWidget(selCard)

        # ── 凭据编辑卡片 ──
        editCard = ThemedCardWidget(self.scrollWidget)
        el = QVBoxLayout(editCard)
        el.setContentsMargins(20, 18, 20, 18)
        el.setSpacing(14)

        editTitle = StrongBodyLabel("编辑账号凭据", editCard)
        setFont(editTitle, 15, QFont.Weight.DemiBold)
        el.addWidget(editTitle)

        self.editName = LineEdit(editCard)
        self.editName.setPlaceholderText("校园网账号（通常为学号，如 24sanzhang）")
        self.editName.setClearButtonEnabled(True)
        el.addWidget(FormFieldRow("账号名称", self.editName, 88, parent=editCard))

        self.editPwd = PasswordLineEdit(editCard)
        self.editPwd.setPlaceholderText("校园网登录密码")
        self.editName.returnPressed.connect(self.editPwd.setFocus)
        self.editPwd.returnPressed.connect(self.saveEdit)
        el.addWidget(FormFieldRow("登录密码", self.editPwd, 88, parent=editCard))

        btnRow = QHBoxLayout()
        btnRow.setSpacing(10)
        self.btnAdd = PushButton(FIF.ADD, "另存为新账号", editCard)
        self.btnEdit = PrimaryPushButton(FIF.SAVE, "保存修改", editCard)
        self.btnAdd.clicked.connect(self.addAccount)
        self.btnEdit.clicked.connect(self.saveEdit)
        btnRow.addStretch(1)
        btnRow.addWidget(self.btnAdd)
        btnRow.addWidget(self.btnEdit)
        el.addLayout(btnRow)

        self.vLayout.addWidget(editCard)

        self.reload()
        self.addFooterSpacer()

    def reload(self):
        try:
            cur_acc = int(self.mainCfg.get("main", "current_account", 0))
        except Exception:
            cur_acc = 0

        self.currentAccountPill.set_state(f"当前激活: {cur_acc} 号账号", "info")

        prev_idx = self.combo.currentData() if self.combo.count() > 0 else None
        self.combo.blockSignals(True)
        try:
            self.combo.clear()
            self.accounts = list_account_files()
            self._account_map: Dict[int, str] = {}
            restore_row = 0
            acc0_empty = True
            for i, p in enumerate(self.accounts):
                file_idx = _parse_account_index(p)
                if file_idx is None:
                    continue
                self._account_map[file_idx] = p
                cfg = CfgParse(p)
                raw_name = str(cfg.get("setting", "name", "") or "").strip()
                if file_idx == 0:
                    acc0_empty = not bool(raw_name)
                disp_name = raw_name or "未填写"
                cur_tag = " · 当前使用" if file_idx == cur_acc else ""
                self.combo.addItem(f"{file_idx} - {disp_name}{cur_tag}", userData=file_idx)
                if prev_idx is not None and file_idx == prev_idx:
                    restore_row = i
            if self.combo.count() > 0:
                self.combo.setCurrentIndex(restore_row)
            self.emptyGuideBanner.setVisible(acc0_empty)
        finally:
            self.combo.blockSignals(False)
        self.load_current_to_editor()

    def load_current_to_editor(self):
        if self.combo.count() == 0:
            self.editName.setText("")
            self.editPwd.setText("")
            return
        idx = self.combo.currentData()
        path = self._account_map.get(idx)
        if not path:
            self.editName.setText("")
            self.editPwd.setText("")
            return
        cfg = CfgParse(path)
        name = cfg.get("setting", "name", "")
        pwd_b64 = cfg.get("setting", "password", "")
        self.editName.setText(name or "")
        self.editPwd.setText(read_b64(pwd_b64) if pwd_b64 else "")

    def addAccount(self):
        files = list_account_files()
        used = {
            file_idx
            for p in files
            if (file_idx := _parse_account_index(p)) is not None
        }
        idx = 0
        while idx in used:
            idx += 1
        new_path = os.path.join(_get_config_dir(), f"account_{idx}.toml")
        open(new_path, "w", encoding="utf-8").close()
        name = self.editName.text().strip() or "new_user"
        pwd = self.editPwd.text()
        cfg = CfgParse(new_path)
        cfg.write_many({"setting": {"name": name, "password": write_b64(pwd)}})
        InfoBar.success(title="已添加", content=f"已创建 account_{idx}.toml", duration=1500, parent=self)
        self.reload()

    def _notify_account_changed(self, idx: int, name: str, source: str = "wifi"):
        pm = getattr(self._host, "pm", None) or getattr(self.window(), "_pm", None)
        if pm is not None and hasattr(pm, "notify_account_changed"):
            try:
                pm.notify_account_changed({
                    "index": int(idx),
                    "name": str(name or ""),
                    "source": str(source or "wifi"),
                    "reconnecting": False,
                })
            except Exception:
                logger.exception("通知插件账号变更失败")

    def saveEdit(self):
        if self.combo.count() == 0:
            InfoBar.error(title="无账号", content="请先添加账号", duration=1500, parent=self)
            return
        idx = self.combo.currentData()
        path = self._account_map.get(idx)
        if not path:
            InfoBar.error(title="账号不存在", content="请先刷新账号列表", duration=1500, parent=self)
            return
        cfg = CfgParse(path)
        new_name = self.editName.text().strip()
        new_pwd = self.editPwd.text()
        cfg.write_many({"setting": {"name": new_name, "password": write_b64(new_pwd)}})
        try:
            if int(self.mainCfg.get("main", "current_account", 0)) == idx:
                from src.touda import wifi as WifiCls

                WifiCls.update_config(new_name, new_pwd)
                self._notify_account_changed(int(idx), new_name)
        except Exception:
            pass
        InfoBar.success(title="已保存", content="账号信息已保存", duration=1200, parent=self)
        self.reload()

    def deleteAccount(self):
        if self.combo.count() == 0:
            return
        idx = self.combo.currentData()
        if idx == 0:
            InfoBar.warning(title="不允许删除", content="0 号账户不能删除，只能修改", duration=2000, parent=self)
            return
        path = self._account_map.get(idx)
        if not path:
            return
        base = os.path.basename(path)
        if FramelessDialog.show_confirm("确认删除", f"确定删除 {base} ?", self.window(), ok_text="删除", tone="danger"):
            try:
                os.remove(path)
                CfgParse.invalidate(path)
                try:
                    cur = int(self.mainCfg.get("main", "current_account", 0))
                    if cur == idx:
                        self.mainCfg.write("main", "current_account", 0)
                        acc0_path = os.path.join(_get_config_dir(), "account_0.toml")
                        acc0_name, acc0_pwd = "", ""
                        if os.path.exists(acc0_path):
                            acc0_cfg = CfgParse(acc0_path)
                            acc0_name = str(acc0_cfg.get("setting", "name", "") or "").strip()
                            acc0_pwd = read_b64(str(acc0_cfg.get("setting", "password", "") or ""))
                        from src.touda import wifi as WifiCls

                        WifiCls.update_config(acc0_name, acc0_pwd)
                        self._notify_account_changed(0, acc0_name)
                except Exception:
                    pass
                InfoBar.success(title="已删除", content=base, duration=1200, parent=self)
            except Exception as e:
                InfoBar.error(title="删除失败", content=str(e), duration=2000, parent=self)
            self.reload()

    def makeCurrent(self):
        if self.combo.count() == 0:
            return
        idx = self.combo.currentData()
        if idx is None or idx not in self._account_map:
            return
        self.mainCfg.write("main", "current_account", int(idx))
        switched_live = False
        acc_name = ""
        try:
            acc_cfg = CfgParse(self._account_map[idx])
            acc_name = str(acc_cfg.get("setting", "name", "") or "").strip()
            acc_pwd = read_b64(str(acc_cfg.get("setting", "password", "") or ""))
            if acc_name:
                from src.touda import wifi as WifiCls
                WifiCls.update_config(acc_name, acc_pwd)
                if (
                    self._host is not None
                    and acc_pwd
                    and hasattr(self._host, "change_account")
                ):
                    self._host.change_account(acc_name, acc_pwd, int(idx))
                    switched_live = True
        except Exception:
            logger.exception("即时切换校园网账号失败")
        if not switched_live:
            self._notify_account_changed(int(idx), acc_name)
        msg = (
            f"当前账号已切换为 {idx} 号并正在后台重连"
            if switched_live
            else f"当前账号已切换为 {idx} 号"
        )
        InfoBar.success(title="已更新", content=msg, duration=1500, parent=self)
        self.reload()


class LinksInterface(_BaseInterface):
    """链接管理：分类预览、新增/更新、删除与导入/导出"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.linksCfg = CfgParse(_get_links_cfg())

        header = self.addHeader(
            "常用链接管理",
            "添加后可在「右键悬浮球 → 链接」中一键打开，并支持自动选择是否经 WebVPN 访问",
        )
        self.linksCountPill = StatusPill("0 条链接", "info", header)
        header.add_right_widget(self.linksCountPill)
        self.registerThemeTarget(self.linksCountPill)

        # ── 类别选择与导入导出工具栏 ──
        topCard = ThemedCardWidget(self.scrollWidget)
        tl = QHBoxLayout(topCard)
        tl.setContentsMargins(18, 14, 18, 14)
        tl.setSpacing(12)

        tl.addWidget(StrongBodyLabel("当前类别", topCard))
        self.cmbType = EditableComboBox(topCard)
        self.cmbType.setMinimumWidth(180)
        try:
            self.cmbType.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
            self.cmbType.setPlaceholderText("输入或选择类别")
            self.cmbType.setClearButtonEnabled(True)
        except Exception:
            pass
        self.cmbType.currentIndexChanged.connect(self.reload_names)
        self.cmbType.textChanged.connect(self.reload_names)

        self.btnImport = PushButton(FIF.PASTE, "从剪贴板导入", topCard)
        self.btnExport = PushButton(FIF.SHARE, "导出当前类别", topCard)
        self.btnImport.clicked.connect(self.import_to_type)
        self.btnExport.clicked.connect(self.export_type)

        tl.addWidget(self.cmbType, 1)
        tl.addWidget(self.btnImport)
        tl.addWidget(self.btnExport)
        self.vLayout.addWidget(topCard)

        # ── 下半区：左侧列表浏览 + 右侧编辑表单 ──
        split = QWidget(self.scrollWidget)
        split.setStyleSheet("background: transparent;")
        sp = QHBoxLayout(split)
        sp.setContentsMargins(0, 0, 0, 0)
        sp.setSpacing(14)

        listCard = ThemedCardWidget(split)
        listCard.setMinimumWidth(290)
        ll = QVBoxLayout(listCard)
        ll.setContentsMargins(14, 14, 14, 14)
        ll.setSpacing(8)
        ll.addWidget(StrongBodyLabel("当前类别链接列表", listCard))
        self.linksList = QListWidget(listCard)
        self.linksList.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.linksList.setMinimumHeight(230)
        self.linksList.currentRowChanged.connect(self._on_list_row_changed)
        ll.addWidget(self.linksList, 1)
        sp.addWidget(listCard, 4)

        editCard = ThemedCardWidget(split)
        el = QVBoxLayout(editCard)
        el.setContentsMargins(18, 16, 18, 16)
        el.setSpacing(14)

        editTitle = StrongBodyLabel("编辑 / 新增链接", editCard)
        setFont(editTitle, 15, QFont.Weight.DemiBold)
        el.addWidget(editTitle)

        self.cmbName = EditableComboBox(editCard)
        try:
            self.cmbName.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
            self.cmbName.setPlaceholderText("输入新名称，或选择已有链接修改")
            self.cmbName.setClearButtonEnabled(True)
        except Exception:
            pass
        el.addWidget(FormFieldRow("链接名称", self.cmbName, 78, parent=editCard))

        self.editLink = LineEdit(editCard)
        self.editLink.setPlaceholderText("https://example.com")
        self.editLink.returnPressed.connect(self.add_or_update)
        try:
            self.editLink.setClearButtonEnabled(True)
        except Exception:
            pass
        el.addWidget(
            FormFieldRow(
                "网址 URL",
                self.editLink,
                78,
                hint="支持 http:// 或 https:// 完整地址；若需要新建分组，直接修改上方「当前类别」文字后保存即可。",
                parent=editCard,
            )
        )

        el.addStretch(1)

        btnRow = QHBoxLayout()
        btnRow.setSpacing(10)
        self.btnDelete = PushButton(FIF.DELETE, "删除选中", editCard)
        self.btnAddOrUpdate = PrimaryPushButton(FIF.SAVE, "新增 / 更新", editCard)
        self.btnDelete.clicked.connect(self.delete)
        self.btnAddOrUpdate.clicked.connect(self.add_or_update)
        btnRow.addWidget(self.btnDelete)
        btnRow.addStretch(1)
        btnRow.addWidget(self.btnAddOrUpdate)
        el.addLayout(btnRow)

        sp.addWidget(editCard, 6)
        self.vLayout.addWidget(split, 1)

        self.reload_types()
        try:
            self.cmbName.currentIndexChanged.connect(self.on_name_selected)
            self.cmbName.textChanged.connect(self.on_name_selected)
        except Exception:
            pass
        self.on_name_selected()

    def _load_all(self) -> Dict:
        try:
            return dict(self.linksCfg.get_all())
        except Exception:
            return {}

    def reload_types(self):
        prev_type = self.cmbType.currentText()
        self.cmbType.blockSignals(True)
        self.cmbType.clear()
        data = self._load_all()
        total = sum(len(v) for v in data.values() if isinstance(v, dict))
        self.linksCountPill.set_state(f"{len(data)} 个分组 · {total} 条链接", "info")

        for t in data.keys():
            self.cmbType.addItem(str(t))
        if self.cmbType.count() == 0:
            self.cmbType.addItem("常用")
        if prev_type and self.cmbType.findText(prev_type) >= 0:
            self.cmbType.setCurrentText(prev_type)
        self.cmbType.blockSignals(False)
        self.reload_names()

    def reload_names(self):
        self.cmbName.blockSignals(True)
        self.linksList.blockSignals(True)
        self.cmbName.clear()
        self.linksList.clear()
        data = self._load_all()
        t = self.cmbType.currentText()
        if t in data and isinstance(data[t], dict):
            for n, url in data[t].items():
                self.cmbName.addItem(n)
                item = QListWidgetItem(f"{n}\n{url}")
                item.setData(Qt.UserRole, n)
                item.setSizeHint(QSize(0, 46))
                self.linksList.addItem(item)
        else:
            empty_item = QListWidgetItem("该分组暂无链接，在右侧填写后保存")
            empty_item.setFlags(Qt.NoItemFlags)
            empty_item.setSizeHint(QSize(0, 42))
            self.linksList.addItem(empty_item)
        self.cmbName.blockSignals(False)
        self.linksList.blockSignals(False)
        if self.cmbName.count() > 0:
            self.linksList.setCurrentRow(0)
            self.on_name_selected()
        else:
            self.editLink.setText("")

    def _on_list_row_changed(self, row: int):
        item = self.linksList.item(row)
        if item is None:
            return
        name = item.data(Qt.UserRole)
        if name:
            self.cmbName.setCurrentText(name)
            self.on_name_selected()

    def on_name_selected(self):
        data = self._load_all()
        t = self.cmbType.currentText()
        n = self.cmbName.currentText()
        if t in data and isinstance(data[t], dict) and n in data[t]:
            self.editLink.setText(str(data[t][n]))

    def add_or_update(self):
        t = self.cmbType.currentText().strip() or "常用"
        n = self.cmbName.currentText().strip()
        link = self.editLink.text().strip()
        if not n or not link:
            InfoBar.warning(title="缺少信息", content="请填写 名称 与 链接", duration=1500, parent=self)
            return
        data = self._load_all()
        data.setdefault(t, {})
        data[t][n] = link
        self.linksCfg.set_all(data)
        InfoBar.success(title="已保存", content=f"[{t}] {n}", duration=1200, parent=self)
        self.reload_types()

    def delete(self):
        t = self.cmbType.currentText().strip()
        n = self.cmbName.currentText().strip()
        data = self._load_all()
        if not t or t not in data or n not in data[t]:
            return
        if FramelessDialog.show_confirm("确认删除", f"删除 [{t}]/{n} ?", self.window(), ok_text="删除", tone="danger"):
            del data[t][n]
            if not data[t]:
                del data[t]
            self.linksCfg.set_all(data)
            InfoBar.success(title="已删除", content=f"[{t}] {n}", duration=1200, parent=self)
            self.reload_types()

    def export_type(self):
        t = self.cmbType.currentText().strip()
        data = self._load_all()
        if t not in data:
            InfoBar.info(title="无数据", content="该类别下没有链接", duration=1200, parent=self)
            return
        from PySide6.QtWidgets import QApplication

        s = str(data[t])
        b64 = base64.b64encode(s.encode("utf-8")).decode("utf-8")
        QApplication.clipboard().setText(b64)
        InfoBar.success(title="已复制", content="导出内容已复制到剪贴板", duration=1500, parent=self)

    def import_to_type(self):
        from PySide6.QtWidgets import QApplication

        b64 = QApplication.clipboard().text().strip()
        try:
            text = base64.b64decode(b64.encode("utf-8")).decode("utf-8")
            obj = ast.literal_eval(text)
            if not isinstance(obj, dict):
                raise ValueError("内容不是 dict 类型")
        except Exception as e:
            InfoBar.error(title="导入失败", content=str(e), duration=2000, parent=self)
            return
        t = self.cmbType.currentText().strip() or "常用"
        data = self._load_all()
        data.setdefault(t, {})
        data[t].update(obj)
        self.linksCfg.set_all(data)
        InfoBar.success(title="导入成功", content=f"已导入到 [{t}]", duration=1500, parent=self)
        self.reload_types()


class _PluginListItemDelegate(QStyledItemDelegate):
    """插件列表双行自绘委托：名称与状态分离展示，附属插件缩进显示避免长名截断。"""

    def sizeHint(self, option, index) -> QSize:
        entry = index.data(Qt.UserRole + 1)
        return QSize(0, 50 if isinstance(entry, dict) else 40)

    def paint(self, painter: QPainter, option, index):
        p = theme_palette()
        entry = index.data(Qt.UserRole + 1)
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.TextAntialiasing, True)

        if not isinstance(entry, dict):
            text = str(index.data(Qt.DisplayRole) or "")
            font = QFont(option.font)
            font.setPixelSize(12)
            painter.setFont(font)
            painter.setPen(QColor(str(p["subtext"])))
            painter.drawText(
                option.rect.adjusted(10, 0, -10, 0),
                Qt.AlignVCenter | Qt.AlignLeft,
                text,
            )
            painter.restore()
            return

        rect = option.rect.adjusted(2, 1, -2, -1)
        selected = bool(option.state & QStyle.State_Selected)
        hovered = bool(option.state & QStyle.State_MouseOver)
        if selected:
            painter.setPen(Qt.NoPen)
            painter.setBrush(parse_css_color(p["list_sel"]))
            painter.drawRoundedRect(rect, 6, 6)
            painter.setBrush(QColor(str(p["accent"])))
            painter.drawRoundedRect(
                QRectF(rect.left() + 2, rect.top() + (rect.height() - 22) / 2.0, 3.0, 22.0),
                1.5,
                1.5,
            )
        elif hovered:
            painter.setPen(Qt.NoPen)
            painter.setBrush(parse_css_color(p["list_hover"]))
            painter.drawRoundedRect(rect, 6, 6)

        is_sub = bool(entry.get("is_subplugin"))
        base_x = rect.left() + 10
        name_x = rect.left() + (24 if is_sub else 10)
        avail_w = max(20, rect.right() - name_x - 8)

        name_font = QFont(option.font)
        name_font.setPixelSize(13)
        name_font.setWeight(QFont.Weight.DemiBold if selected else QFont.Weight.Normal)
        painter.setFont(name_font)

        if is_sub:
            painter.setPen(QColor(str(p["subtext"])))
            painter.drawText(QRect(base_x, rect.top() + 6, 14, 20), Qt.AlignVCenter | Qt.AlignLeft, "└")

        painter.setPen(QColor(str(p["accent"] if selected else p["text"])))
        fm_name = QFontMetrics(name_font)
        elided_name = fm_name.elidedText(str(entry.get("name") or ""), Qt.ElideRight, avail_w)
        painter.drawText(QRect(name_x, rect.top() + 6, avail_w, 20), Qt.AlignVCenter | Qt.AlignLeft, elided_name)

        waiting_parent = (
            is_sub
            and entry.get("state") == "enabled"
            and entry.get("parent_state") != "enabled"
        )
        if waiting_parent:
            st_text, st_color = "等待主插件", str(p["warning_fg"])
        elif entry.get("state") == "enabled":
            st_text, st_color = "已启用", str(p["success_fg"])
        elif entry.get("state") == "disabled":
            st_text, st_color = "已禁用", str(p["subtext"])
        else:
            st_text, st_color = "加载失败", str(p["error_fg"])

        st_font = QFont(option.font)
        st_font.setPixelSize(11)
        painter.setFont(st_font)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(st_color))
        dot_y = rect.top() + 33
        painter.drawEllipse(QRectF(name_x, dot_y, 6.0, 6.0))
        painter.setPen(QColor(str(p["subtext"])))
        painter.drawText(
            QRect(name_x + 11, rect.top() + 26, max(20, avail_w - 11), 18),
            Qt.AlignVCenter | Qt.AlignLeft,
            st_text,
        )
        painter.restore()


class PluginsInterface(QWidget):
    """插件管理：左侧搜索与列表，右侧卡片式详情（简介 / 启停 / 设置 / 目录）"""

    pluginsChanged = Signal()

    def __init__(self, parent=None, pm=None):
        super().__init__(parent)
        self.pm = pm
        self._entries: Dict[str, dict] = {}
        self._current_id = None
        self._loading_list = False
        self._error_kind = "error"

        outer = QVBoxLayout(self)
        outer.setContentsMargins(32, 20, 32, 24)
        outer.setSpacing(14)

        self.pageHeader = PageHeader(
            "插件管理",
            "管理 plugins/ 目录下的扩展功能，开关即时生效；部分插件支持自定义配置",
            self,
        )
        self.summaryPill = StatusPill("0 个插件", "info", self.pageHeader)
        self.pageHeader.add_right_widget(self.summaryPill)
        outer.addWidget(self.pageHeader)

        root = QHBoxLayout()
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)

        # ── 左侧：搜索 + 插件列表卡片 ──
        leftCard = ThemedCardWidget(self)
        leftCard.setFixedWidth(268)
        lv = QVBoxLayout(leftCard)
        lv.setContentsMargins(12, 12, 12, 12)
        lv.setSpacing(10)

        self.searchEdit = SearchLineEdit(leftCard)
        self.searchEdit.setPlaceholderText("搜索插件...")
        self.searchEdit.textChanged.connect(self._apply_filter)
        lv.addWidget(self.searchEdit)

        self.listWidget = QListWidget(leftCard)
        self.listWidget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.listWidget.setMouseTracking(True)
        self.listWidget.setSpacing(2)
        self.listWidget.setItemDelegate(_PluginListItemDelegate(self.listWidget))
        self.listWidget.currentRowChanged.connect(self._on_select_row)
        lv.addWidget(self.listWidget, 1)
        root.addWidget(leftCard)

        # ── 右侧：插件详情卡片 ──
        rightCard = ThemedCardWidget(self)
        rv = QVBoxLayout(rightCard)
        rv.setContentsMargins(18, 16, 18, 16)
        rv.setSpacing(12)

        header = QWidget(rightCard)
        header.setStyleSheet("background: transparent;")
        hv = QVBoxLayout(header)
        hv.setContentsMargins(0, 0, 0, 0)
        hv.setSpacing(8)

        # 第 1 行：完整插件名称（允许在窄窗口下自然换行）
        self.nameLabel = StrongBodyLabel("", header)
        setFont(self.nameLabel, 16, QFont.Weight.Bold)
        self.nameLabel.setWordWrap(True)
        self.nameLabel.setMinimumWidth(0)
        self.nameLabel.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        hv.addWidget(self.nameLabel)

        # 第 2 行：状态徽标与附属关系徽标（自适应换行，隐藏时不占空间）
        self._badgeWrap = QWidget(header)
        self._badgeWrap.setStyleSheet("background: transparent;")
        self._badgeWrap.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._badgeLayout = FlowLayout(self._badgeWrap, needAni=False, isTight=True)
        self._badgeLayout.setContentsMargins(0, 0, 0, 0)
        self._badgeLayout.setHorizontalSpacing(8)
        self._badgeLayout.setVerticalSpacing(6)
        self.stateLabel = StatusPill("", "muted", self._badgeWrap)
        self.parentPill = StatusPill("", "info", self._badgeWrap)
        self.parentPill.hide()
        self._badgeLayout.addWidget(self.stateLabel)
        self._badgeLayout.addWidget(self.parentPill)
        hv.addWidget(self._badgeWrap)

        # 第 3 行：启停开关与快捷操作按钮
        actionRow = QHBoxLayout()
        actionRow.setContentsMargins(0, 0, 0, 0)
        actionRow.setSpacing(8)

        self.switch = SwitchButton(header)
        self.switch.setOnText("启用")
        self.switch.setOffText("禁用")
        self.switch.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.switch.checkedChanged.connect(self._on_toggle)
        actionRow.addWidget(self.switch)

        self.btnSetting = PushButton(FIF.SETTING, "设置", header)
        self.btnSetting.setMinimumWidth(max(self.btnSetting.sizeHint().width(), self.btnSetting.minimumSizeHint().width()))
        self.btnSetting.clicked.connect(self._on_setting)
        actionRow.addWidget(self.btnSetting)

        self.btnDir = PushButton(FIF.FOLDER, "目录", header)
        self.btnDir.setMinimumWidth(max(self.btnDir.sizeHint().width(), self.btnDir.minimumSizeHint().width()))
        self.btnDir.clicked.connect(self._on_dir)
        actionRow.addWidget(self.btnDir)
        actionRow.addStretch(1)
        hv.addLayout(actionRow)

        rv.addWidget(header)

        self._headerDivider = QFrame(rightCard)
        self._headerDivider.setFrameShape(QFrame.NoFrame)
        self._headerDivider.setFixedHeight(1)
        rv.addWidget(self._headerDivider)

        self.errorLabel = CaptionLabel("", rightCard)
        self.errorLabel.setWordWrap(True)
        self._apply_error_label_style()
        self.errorLabel.hide()
        rv.addWidget(self.errorLabel)

        self.descBrowser = QTextBrowser(rightCard)
        self.descBrowser.setOpenExternalLinks(True)
        self.descBrowser.setMarkdown("从左侧列表选择一个插件查看详情。")
        rv.addWidget(self.descBrowser, 1)

        hint = CaptionLabel(
            "开关即时生效；「设置」打开插件自带设置界面，无自带界面时编辑其 config.toml。添加新插件目录后需重启软件。",
            rightCard,
        )
        hint.setWordWrap(True)
        rv.addWidget(hint)

        root.addWidget(rightCard, 1)
        outer.addLayout(root, 1)
        self.refresh_theme()
        self.reload()

    def refresh_theme(self):
        p = theme_palette()
        self.pageHeader.refresh_theme()
        self.summaryPill.refresh_theme()
        self.parentPill.refresh_theme()
        self.stateLabel.refresh_theme()
        self.nameLabel.setStyleSheet(f"color: {p['text']}; background: transparent;")
        self._headerDivider.setStyleSheet(f"background: {p['divider']}; border: none;")
        self._apply_error_label_style()
        self.listWidget.viewport().update()

    # ── 列表构建 ──

    def reload(self):
        """重建左侧插件列表（启用/禁用后调用以刷新状态），保持当前选中项"""
        keep_id = self._current_id
        self._loading_list = True
        self.listWidget.blockSignals(True)
        self.listWidget.clear()
        self._entries.clear()

        entries = self.pm.get_plugin_entries() if self.pm is not None else []
        enabled_cnt = sum(1 for e in entries if e.get("state") == "enabled")
        self.summaryPill.set_state(f"共 {len(entries)} 个 · 已启用 {enabled_cnt} 个", "info")

        if not entries:
            item = QListWidgetItem(
                "插件管理器不可用" if self.pm is None
                else "未发现任何插件（plugins 目录为空）"
            )
            item.setFlags(Qt.NoItemFlags)
            item.setSizeHint(QSize(0, 40))
            self.listWidget.addItem(item)
        else:
            for entry in entries:
                self._entries[entry["id"]] = entry
                item = QListWidgetItem(self._item_text(entry))
                item.setData(Qt.UserRole, entry["id"])
                item.setData(Qt.UserRole + 1, entry)
                waiting = (
                    entry.get("is_subplugin")
                    and entry.get("state") == "enabled"
                    and entry.get("parent_state") != "enabled"
                )
                status_txt = (
                    "等待主插件" if waiting
                    else {"enabled": "已启用", "disabled": "已禁用"}.get(entry["state"], "加载失败")
                )
                tip_lines = [f"{entry['name']}（{status_txt}）"]
                if entry.get("is_subplugin") and entry.get("parent_name"):
                    tip_lines.append(f"附属主插件：{entry['parent_name']}")
                summary = self._summary(entry, 120)
                if summary:
                    tip_lines.append(summary)
                item.setToolTip("\n".join(tip_lines))
                item.setSizeHint(QSize(0, 50))
                self.listWidget.addItem(item)

        self.listWidget.blockSignals(False)
        self._loading_list = False
        self._apply_filter(self.searchEdit.text(), keep_id=keep_id)

    def _apply_filter(self, keyword: str, keep_id: Optional[str] = None):
        kw = (keyword or "").strip().lower()
        target_id = keep_id if keep_id is not None else self._current_id
        first_visible = -1
        target_row = -1
        for row in range(self.listWidget.count()):
            item = self.listWidget.item(row)
            pid = item.data(Qt.UserRole)
            if pid is None:
                item.setHidden(False)
                continue
            entry = self._entries.get(pid, {})
            haystack = f"{entry.get('name', '')} {entry.get('parent_name', '')} {entry.get('description', '')}".lower()
            visible = (not kw) or (kw in haystack)
            item.setHidden(not visible)
            if visible:
                if first_visible < 0:
                    first_visible = row
                if pid == target_id:
                    target_row = row

        if target_row < 0:
            target_row = first_visible
        if target_row >= 0:
            self.listWidget.setCurrentRow(target_row)
            self._on_select_row(target_row)
        else:
            self._show_detail(None)

    @staticmethod
    def _item_text(entry: dict) -> str:
        waiting = (
            entry.get("is_subplugin")
            and entry.get("state") == "enabled"
            and entry.get("parent_state") != "enabled"
        )
        if waiting:
            suffix = "· 等待主插件"
        else:
            suffix = {
                "enabled": "· 已启用",
                "disabled": "· 已禁用",
            }.get(entry["state"], "· 加载失败")
        prefix = "  └ " if entry.get("is_subplugin") else ""
        return f"{prefix}{entry['name']}  {suffix}"

    def _on_select_row(self, row: int):
        if self._loading_list:
            return
        item = self.listWidget.item(row)
        pid = item.data(Qt.UserRole) if item is not None else None
        self._current_id = pid
        self._show_detail(self._entries.get(pid))

    def _show_detail(self, entry: dict | None):
        has = entry is not None
        for w in (self.switch, self.btnSetting, self.btnDir):
            w.setEnabled(has)

        if not has:
            self.nameLabel.setText("未选择插件")
            self.parentPill.hide()
            self.stateLabel.set_state("未选中", "muted")
            self._badgeLayout.invalidate()
            self._badgeWrap.updateGeometry()
            self.errorLabel.hide()
            self.descBrowser.setMarkdown("从左侧列表选择一个插件查看详情。")
            return

        self.nameLabel.setText(entry["name"])
        if entry.get("is_subplugin") and entry.get("parent_name"):
            self.parentPill.set_state(f"附属 · {entry['parent_name']}", "info")
            self.parentPill.show()
        else:
            self.parentPill.hide()

        waiting_parent = (
            entry.get("is_subplugin")
            and entry.get("state") == "enabled"
            and entry.get("parent_state") != "enabled"
        )
        if waiting_parent:
            st_text, st_kind = "等待主插件", "warning"
        else:
            kind_map = {"enabled": ("已启用", "success"), "disabled": ("已禁用", "muted")}
            st_text, st_kind = kind_map.get(entry["state"], ("加载失败", "warning"))
        self.stateLabel.set_state(st_text, st_kind)
        self._badgeLayout.invalidate()
        self._badgeWrap.updateGeometry()

        if entry.get("error"):
            self._error_kind = "error"
            self._apply_error_label_style()
            self.errorLabel.setText(f"加载失败：{entry['error']}")
            self.errorLabel.show()
        elif waiting_parent:
            self._error_kind = "warning"
            self._apply_error_label_style()
            self.errorLabel.setText(
                f"主插件「{entry.get('parent_name') or entry.get('parent_id')}」当前未启用，该附属插件已自动进入待机；重新启用主插件后将自动恢复同步。"
            )
            self.errorLabel.show()
        else:
            self.errorLabel.hide()

        self.switch.blockSignals(True)
        self.switch.setChecked(entry["state"] == "enabled")
        self.switch.blockSignals(False)

        desc = (entry.get("description") or "").strip()
        self.descBrowser.setMarkdown(desc if desc else "该插件未提供简介。")

    @staticmethod
    def _summary(entry: dict, limit: int = 90) -> str:
        for line in (entry.get("description") or "").splitlines():
            t = line.strip().lstrip("#").strip()
            if t:
                return t if len(t) <= limit else t[:limit] + "…"
        return ""

    # ── 交互 ──

    def _find_entry(self, pid: str):
        if self.pm is None or pid is None:
            return None
        for e in self.pm.get_plugin_entries():
            if e["id"] == pid:
                return e
        return None

    def _on_toggle(self, checked: bool):
        pid = self._current_id
        if pid is None or self.pm is None:
            return
        ok, msg = self.pm.set_plugin_enabled(pid, checked)
        if not ok:
            self.switch.blockSignals(True)
            self.switch.setChecked(not checked)
            self.switch.blockSignals(False)
            InfoBar.error(
                title="操作失败",
                content=msg or "未知错误",
                parent=self,
                duration=4000,
            )
            return
        entry = self._find_entry(pid)
        InfoBar.success(
            title="插件已启用" if checked else "插件已禁用",
            content=entry["name"] if entry else pid,
            parent=self,
            duration=2000,
        )
        self.reload()
        self.pluginsChanged.emit()

    def _on_setting(self):
        pid = self._current_id
        entry = self._find_entry(pid)
        if entry is None:
            InfoBar.warning(title="插件不存在", content=str(pid), parent=self, duration=3000)
            return
        if entry["state"] == "enabled" and entry["has_setting"]:
            ok, msg = self.pm.open_plg_setting_by_id(pid)
            if not ok:
                InfoBar.error(title="打开设置失败", content=msg, parent=self, duration=4000)
            return
        cfg_path = self.pm.get_config_path(pid)
        if cfg_path:
            from ui.components.plugin_config_dialog import PluginConfigDialog

            dlg = PluginConfigDialog(
                entry["name"],
                cfg_path,
                on_saved=lambda p=pid: self._apply_plugin_config(p),
                parent=self,
            )
            dlg.exec()
            return
        InfoBar.info(
            title="没有可配置参数",
            content="该插件未提供设置界面，也没有 config.toml",
            parent=self,
            duration=3000,
        )

    def _apply_plugin_config(self, pid: str):
        entry = self._find_entry(pid)
        if not entry or entry["state"] != "enabled":
            return
        obj = entry.get("object")
        fn = getattr(obj, "apply_settings", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                logger.exception(f"插件 {pid} 应用配置失败")

    def _on_dir(self):
        entry = self._find_entry(self._current_id)
        if entry is None:
            return
        self._open_dir(entry["dir"])

    def _open_dir(self, path: str):
        try:
            os.startfile(path)  # noqa: S606  Windows 本项目专用
        except Exception as e:
            InfoBar.error(title="打开目录失败", content=str(e), parent=self, duration=4000)

    def _apply_error_label_style(self):
        p = theme_palette()
        fg = p["warning_fg"] if getattr(self, "_error_kind", "error") == "warning" else p["error_fg"]
        self.errorLabel.setStyleSheet(
            f"color: {fg}; background: transparent; font-size: 12px;"
        )


class _SettingsTitleBar(TitleBarBase):
    """全宽自定义主题标题栏：完整同步语义色板，兼容 Win11 拖拽/双击最大化与 Snap Layout。"""

    TITLE_BAR_HEIGHT = 44

    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedHeight(self.TITLE_BAR_HEIGHT)

        self.hBoxLayout = QHBoxLayout(self)
        self.hBoxLayout.setContentsMargins(14, 0, 0, 0)
        self.hBoxLayout.setSpacing(8)

        self.accentBar = QWidget(self)
        self.accentBar.setFixedSize(3, 16)
        self.hBoxLayout.addWidget(self.accentBar, 0, Qt.AlignVCenter)

        self._raw_icon = QIcon()

        self.iconLabel = QLabel(self)
        self.iconLabel.setFixedSize(18, 18)
        self.iconLabel.setStyleSheet("background: transparent;")
        self.hBoxLayout.addWidget(self.iconLabel, 0, Qt.AlignVCenter)

        self.titleLabel = QLabel(self)
        title_font = QFont(self.font())
        title_font.setPointSize(10)
        title_font.setWeight(QFont.Weight.DemiBold)
        self.titleLabel.setFont(title_font)
        self.hBoxLayout.addWidget(self.titleLabel, 0, Qt.AlignVCenter)

        self.sectionLabel = QLabel("", self)
        sec_font = QFont(self.font())
        sec_font.setPointSize(9)
        self.sectionLabel.setFont(sec_font)
        self.hBoxLayout.addWidget(self.sectionLabel, 0, Qt.AlignVCenter)

        self.hBoxLayout.addStretch(1)

        for old_btn in (self.minBtn, self.maxBtn, self.closeBtn):
            old_btn.hide()
            old_btn.setParent(None)
            old_btn.deleteLater()

        self.minBtn = WindowControlButton(
            "min",
            parent=self,
            radius=0.0,
            bottom_inset=1,
            icon_size=10.0,
            cursor=Qt.ArrowCursor,
        )
        self.maxBtn = WindowControlButton(
            "max",
            parent=self,
            radius=0.0,
            bottom_inset=1,
            icon_size=10.0,
            cursor=Qt.ArrowCursor,
        )
        self.closeBtn = WindowControlButton(
            "close",
            parent=self,
            radius=0.0,
            bottom_inset=1,
            icon_size=10.0,
            cursor=Qt.ArrowCursor,
        )

        self.minBtn.clicked.connect(self.window().showMinimized)
        self.maxBtn.clicked.connect(self._toggle_max_state)
        self.closeBtn.clicked.connect(self.window().close)
        self.maxBtn.setMaxState(self.window().isMaximized())

        btnLayout = QHBoxLayout()
        btnLayout.setContentsMargins(0, 0, 0, 0)
        btnLayout.setSpacing(0)
        for btn in (self.minBtn, self.maxBtn, self.closeBtn):
            btn.setFixedSize(46, self.TITLE_BAR_HEIGHT)
            btnLayout.addWidget(btn)
        self.hBoxLayout.addLayout(btnLayout)

        win = self.window()
        win.windowTitleChanged.connect(self.setTitle)
        win.windowIconChanged.connect(self.setIcon)
        if win.windowTitle():
            self.setTitle(win.windowTitle())
        if not win.windowIcon().isNull():
            self.setIcon(win.windowIcon())

        self.refresh_theme()

    def setTitle(self, title: str):
        self.titleLabel.setText(title)
        self.titleLabel.adjustSize()

    def setIcon(self, icon):
        self._raw_icon = QIcon(icon)
        self._refresh_title_icon()

    def _refresh_title_icon(self):
        if self._raw_icon.isNull():
            return
        p = theme_palette()
        pm = tint_icon_pixmap(self._raw_icon, str(p["text"]), size=18, scale=2)
        if not pm.isNull():
            self.iconLabel.setPixmap(pm)
        else:
            self.iconLabel.setPixmap(self._raw_icon.pixmap(18, 18))

    def setSectionTitle(self, label: str):
        text = f"·  {label}" if label else ""
        self.sectionLabel.setText(text)
        self.sectionLabel.setVisible(bool(text))

    def _toggle_max_state(self):
        toggleMaxState(self.window())

    def refresh_theme(self):
        p = theme_palette()

        self.accentBar.setStyleSheet(
            f"background: {p['accent']}; border-radius: 1px;"
        )
        self.titleLabel.setStyleSheet(
            f"color: {p['text']}; background: transparent;"
        )
        self.sectionLabel.setStyleSheet(
            f"color: {p['subtext']}; background: transparent; padding-left: 2px;"
        )
        self._refresh_title_icon()

        for btn in (self.minBtn, self.maxBtn, self.closeBtn):
            btn.apply_theme(p, variant="titlebar")
        self.update()

    def paintEvent(self, event):
        p = theme_palette()
        bg = parse_css_color(p["titlebar_solid"], fallback="#edf4fc")
        border = parse_css_color(p["titlebar_border"], fallback="#d4e1f0")
        painter = QPainter(self)
        painter.setPen(Qt.NoPen)
        painter.setBrush(bg)
        painter.drawRect(self.rect())
        pen = QPen(border, 1.0)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)


class _SettingsNavItem(QWidget):
    """全主题自绘侧边栏导航项：支持高亮胶囊、左侧强调色指示条与主题着色图标。"""

    clicked = Signal(str)

    def __init__(self, route_key: str, icon, label: str, parent=None):
        super().__init__(parent)
        self.routeKey = route_key
        self._icon = icon
        self._label = label
        self._selected = False
        self._hovered = False
        self._pressed = False
        self.setFixedHeight(38)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip(label)

    def setSelected(self, selected: bool):
        flag = bool(selected)
        if self._selected != flag:
            self._selected = flag
            self.update()

    def isSelected(self) -> bool:
        return self._selected

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._pressed:
            self._pressed = False
            self.update()
            if self.rect().contains(event.position().toPoint()):
                self.clicked.emit(self.routeKey)
            event.accept()
            return
        self._pressed = False
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        p = theme_palette()
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.Antialiasing
            | QPainter.TextAntialiasing
            | QPainter.SmoothPixmapTransform
        )
        if self._pressed:
            painter.setOpacity(0.82)

        rect = self.rect().adjusted(1, 1, -1, -1)
        if self._selected:
            bg = parse_css_color(p["nav_sel_bg"])
            bd = parse_css_color(p["nav_sel_border"])
            painter.setBrush(bg)
            painter.setPen(QPen(bd, 1.0))
            painter.drawRoundedRect(rect, 8, 8)

            ind = QColor(str(p["nav_indicator"]))
            painter.setPen(Qt.NoPen)
            painter.setBrush(ind)
            painter.drawRoundedRect(QRectF(4.0, (self.height() - 18.0) / 2.0, 3.0, 18.0), 1.5, 1.5)
            fg = QColor(str(p["nav_sel_fg"]))
        elif self._hovered:
            bg = parse_css_color(p["nav_hover_bg"])
            painter.setPen(Qt.NoPen)
            painter.setBrush(bg)
            painter.drawRoundedRect(rect, 8, 8)
            fg = QColor(str(p["text"]))
        else:
            fg = QColor(str(p["nav_fg"]))

        icon_rect = QRect(15, (self.height() - 16) // 2, 16, 16)
        if hasattr(self._icon, "icon"):
            try:
                self._icon.icon(color=fg).paint(painter, icon_rect)
            except Exception:
                QIcon(self._icon.icon()).paint(painter, icon_rect)
        elif isinstance(self._icon, QIcon):
            self._icon.paint(painter, icon_rect)

        font = QFont(self.font())
        font.setPointSize(10)
        font.setWeight(QFont.Weight.DemiBold if self._selected else QFont.Weight.Normal)
        painter.setFont(font)
        painter.setPen(fg)
        text_rect = QRect(42, 0, max(10, self.width() - 52), self.height())
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, self._label)


class _SettingsNavBar(QWidget):
    """全主题左侧导航栏：提供 sidebar_bg 底色、右侧分割线、导航项与底部配色状态条。"""

    schemeBadgeClicked = Signal()

    def __init__(self, parent=None, version: str = ""):
        super().__init__(parent)
        self._version = version
        self._items: dict[str, _SettingsNavItem] = {}
        self._current_key: Optional[str] = None
        self.setFixedWidth(204)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 14, 10, 12)
        root.setSpacing(4)

        self.captionLabel = QLabel("设置导航", self)
        cap_font = QFont(self.font())
        cap_font.setPointSize(8)
        cap_font.setWeight(QFont.Weight.DemiBold)
        self.captionLabel.setFont(cap_font)
        self.captionLabel.setContentsMargins(10, 0, 8, 4)
        root.addWidget(self.captionLabel)

        self._navLayout = QVBoxLayout()
        self._navLayout.setContentsMargins(0, 0, 0, 0)
        self._navLayout.setSpacing(4)
        root.addLayout(self._navLayout)

        root.addStretch(1)

        # 底部轻量配色与版本徽章（点击可直达「外观与皮肤」）
        self.footerBadge = QWidget(self)
        self.footerBadge.setObjectName("navFooterBadge")
        self.footerBadge.setAttribute(Qt.WA_StyledBackground, True)
        self.footerBadge.setCursor(Qt.PointingHandCursor)
        self.footerBadge.setToolTip("点击前往「外观与皮肤」切换主题与配色")
        fl = QHBoxLayout(self.footerBadge)
        fl.setContentsMargins(10, 8, 10, 8)
        fl.setSpacing(8)

        self.footerDot = AccentSwatchDot(size=18, parent=self.footerBadge)
        fl.addWidget(self.footerDot, 0, Qt.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(1)
        self.footerSchemeLabel = QLabel("", self.footerBadge)
        sch_font = QFont(self.font())
        sch_font.setPointSize(9)
        sch_font.setWeight(QFont.Weight.DemiBold)
        self.footerSchemeLabel.setFont(sch_font)
        self.footerVerLabel = QLabel(version or "", self.footerBadge)
        ver_font = QFont(self.font())
        ver_font.setPointSize(8)
        self.footerVerLabel.setFont(ver_font)
        text_col.addWidget(self.footerSchemeLabel)
        text_col.addWidget(self.footerVerLabel)
        fl.addLayout(text_col, 1)

        self.footerBadge.mousePressEvent = self._on_footer_press
        root.addWidget(self.footerBadge)

        self.refresh_theme()

    def _on_footer_press(self, event):
        if event.button() == Qt.LeftButton:
            self.schemeBadgeClicked.emit()
            event.accept()

    def addItem(
        self,
        routeKey: str,
        icon,
        text: str,
        onClick=None,
        position=NavigationItemPosition.TOP,
        tooltip: Optional[str] = None,
    ) -> _SettingsNavItem:
        item = _SettingsNavItem(routeKey, icon, text, self)
        if tooltip:
            item.setToolTip(tooltip)
        if callable(onClick):
            item.clicked.connect(lambda _k, cb=onClick: cb())
        self._items[routeKey] = item
        self._navLayout.addWidget(item)
        return item

    def widget(self, routeKey: str) -> Optional[_SettingsNavItem]:
        return self._items.get(routeKey)

    def setCurrentItem(self, routeKey: str):
        self._current_key = routeKey
        for k, item in self._items.items():
            item.setSelected(k == routeKey)

    def refresh_theme(self):
        p = theme_palette()
        scheme = get_color_scheme()
        eff = resolve_effective_accent(dark=bool(p["dark"]))
        self.captionLabel.setStyleSheet(
            f"color: {p['subtext']}; background: transparent;"
        )
        self.footerDot.set_colors(eff["swatch_light"], eff["swatch_dark"])
        self.footerSchemeLabel.setText(scheme.name)
        self.footerSchemeLabel.setStyleSheet(
            f"color: {p['text']}; background: transparent;"
        )
        self.footerVerLabel.setStyleSheet(
            f"color: {p['subtext']}; background: transparent;"
        )
        self.footerBadge.setStyleSheet(
            f"#navFooterBadge {{ background: {p['surface_alt']}; "
            f"border: 1px solid {p['surface_border']}; border-radius: 10px; }}"
            f"#navFooterBadge:hover {{ background: {p['nav_hover_bg']}; "
            f"border: 1px solid {p['accent_border']}; }}"
        )
        for item in self._items.values():
            item.update()
        self.update()

    def paintEvent(self, event):
        p = theme_palette()
        bg = parse_css_color(p["sidebar_bg"], fallback="#edf4fc")
        border = parse_css_color(p["sidebar_border"], fallback="#d4e1f0")
        painter = QPainter(self)
        painter.setPen(Qt.NoPen)
        painter.setBrush(bg)
        painter.drawRect(self.rect())
        pen = QPen(border, 1.0)
        pen.setCosmetic(True)
        painter.setPen(pen)
        painter.drawLine(self.width() - 1, 0, self.width() - 1, self.height())


class SettingsWindow(FramelessWindow):
    _NAV_SPECS = (
        ("guideInterface", FIF.EDUCATION, "快速上手"),
        ("generalInterface", FIF.SETTING, "常规"),
        ("accountsInterface", FIF.PEOPLE, "WiFi 账户"),
        ("webvpnInterface", FIF.VPN, "WebVPN"),
        ("skinInterface", FIF.PALETTE, "外观与皮肤"),
        ("linksInterface", FIF.LINK, "常用链接"),
        ("pluginsInterface", FIF.DEVELOPER_TOOLS, "插件"),
    )

    def __init__(
        self,
        parent=None,
        version: str = "v1.0.0",
        pm=None,
        host=None,
        initial_tab: Optional[str] = None,
    ):
        super().__init__(parent)
        self._version = version
        self._host = host
        self._pm = pm
        self._page_instances: dict[str, QWidget] = {}
        self._applied_theme_sig = None
        self._nav_labels: dict[str, str] = {k: lbl for k, _, lbl in self._NAV_SPECS}
        ensure_cfg()

        # 立即移除 FramelessWindow 在 Win11 上默认开启的 Mica 材质，由主题色板全权绘制
        try:
            self.windowEffect.removeBackgroundEffect(self.winId())
        except Exception:
            pass
        self._resetNativeBackdrop()

        self.setTitleBar(_SettingsTitleBar(self))
        self.setWindowTitle("设置 - Touda WiFi")
        self.setMinimumSize(900, 560)
        self.setResizeEnabled(True)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        try:
            self.setWindowIcon(QIcon("res/ico/favicon.ico"))
        except Exception:
            pass

        # 顶层垂直布局：上方留出 44px 标题栏高度，下方左侧导航栏 + 右侧页面堆叠容器
        self._rootLayout = QVBoxLayout(self)
        self._rootLayout.setContentsMargins(0, _SettingsTitleBar.TITLE_BAR_HEIGHT, 0, 0)
        self._rootLayout.setSpacing(0)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.navigationInterface = _SettingsNavBar(self, version=self._version)
        self.navigationInterface.schemeBadgeClicked.connect(
            lambda: self.navigate_to("skinInterface")
        )
        body.addWidget(self.navigationInterface)

        self.stackedWidget = QStackedWidget(self)
        self.stackedWidget.setObjectName("settingsStackedWidget")
        body.addWidget(self.stackedWidget, 1)
        self._rootLayout.addLayout(body, 1)

        from qfluentwidgets.common.config import qconfig

        qconfig.themeChangedFinished.connect(self._resetNativeBackdrop)
        qconfig.themeChanged.connect(self._onThemeChanged)
        qconfig.themeColorChanged.connect(self._onThemeChanged)

        # 仅注册左侧导航项，各子页面在首次切入或被外部访问时按需懒加载，显著降低打开峰值内存
        for route_key, icon, label in self._NAV_SPECS:
            self.navigationInterface.addItem(
                routeKey=route_key,
                icon=icon,
                text=label,
                onClick=lambda _c=False, k=route_key: self.navigate_to(k),
                position=NavigationItemPosition.TOP,
                tooltip=label,
            )

        self.stackedWidget.currentChanged.connect(self._on_page_changed)

        # 决定默认打开页面与引导页导航项可见性：
        # 仅新用户（未完成引导且无主账号）或显式指定进入引导时展示左侧「快速上手」
        need_guide = is_first_run_guide_needed(_get_config_dir())
        show_guide_nav = (initial_tab == "guideInterface") or (
            not initial_tab and need_guide
        )
        self.set_guide_nav_visible(show_guide_nav)

        valid_keys = {k for k, _, _ in self._NAV_SPECS}
        if initial_tab and initial_tab in valid_keys:
            target_key = initial_tab
        elif need_guide:
            target_key = "guideInterface"
        else:
            target_key = "generalInterface"

        target_page = self._ensure_page(target_key)
        self.stackedWidget.setCurrentWidget(target_page)
        self.navigationInterface.setCurrentItem(target_key)
        self.titleBar.setSectionTitle(self._nav_labels.get(target_key, ""))
        self.titleBar.raise_()

        try:
            current_theme = Theme.DARK if isDarkTheme() else Theme.LIGHT
            self.applyCustomStyleForTheme(current_theme)
        except Exception:
            self.applyCustomStyleForTheme(Theme.LIGHT)

        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is not None:
            sg = screen.availableGeometry()
            init_w = min(1040, max(900, sg.width() - 48))
            init_h = min(660, max(560, sg.height() - 48))
            self.resize(init_w, init_h)
            self.move(sg.center() - self.rect().center())
        else:
            self.resize(1020, 640)

        logger.info("设置窗口初始化完毕")

    def paintEvent(self, event):
        p = theme_palette()
        painter = QPainter(self)
        painter.setPen(Qt.NoPen)
        painter.setBrush(parse_css_color(p["page_bg"], fallback="#f3f6fb"))
        painter.drawRect(self.rect())

    def switchTo(self, interface: QWidget):
        self.stackedWidget.setCurrentWidget(interface)
        key = interface.objectName()
        self.navigationInterface.setCurrentItem(key)
        self.titleBar.setSectionTitle(self._nav_labels.get(key, ""))

    def _create_page(self, route_key: str) -> QWidget:
        if route_key == "guideInterface":
            page = GuideInterface(
                self,
                version=self._version,
                config_dir_getter=_get_config_dir,
                host=self._host,
                pm=self._pm,
            )
            page.navigateRequested.connect(self.navigate_to)
            page.configChanged.connect(self._sync_pages_from_config)
            page.guideFinished.connect(self._on_guide_finished)
            return page
        if route_key == "generalInterface":
            return GeneralInterface(self, version=self._version, host=self._host)
        if route_key == "accountsInterface":
            return AccountsInterface(self, host=self._host)
        if route_key == "webvpnInterface":
            return WebVpnInterface(self, host=self._host)
        if route_key == "skinInterface":
            return SkinInterface(self, host=self._host)
        if route_key == "linksInterface":
            return LinksInterface(self)
        if route_key == "pluginsInterface":
            page = PluginsInterface(self, pm=self._pm)
            page.pluginsChanged.connect(self._on_plugins_changed)
            return page
        raise KeyError(f"Unknown settings page: {route_key}")

    def _ensure_page(self, route_key: str) -> QWidget:
        existing = self._page_instances.get(route_key)
        if existing is not None:
            return existing
        page = self._create_page(route_key)
        page.setObjectName(route_key)
        try:
            page.setAttribute(Qt.WA_StyledBackground, True)
            page.setAttribute(Qt.WA_NativeWindow, False)
            page.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
            vp = page.viewport() if hasattr(page, "viewport") else page
            vp.setAttribute(Qt.WA_NativeWindow, False)
        except Exception:
            pass
        self._page_instances[route_key] = page
        self.stackedWidget.addWidget(page)
        if hasattr(page, "refresh_theme"):
            try:
                page.refresh_theme()
            except Exception:
                pass
        return page

    @property
    def _pages(self) -> tuple[QWidget, ...]:
        return tuple(self._page_instances.values())

    @property
    def guideInterface(self) -> GuideInterface:
        return self._ensure_page("guideInterface")  # type: ignore[return-value]

    @property
    def generalInterface(self) -> GeneralInterface:
        return self._ensure_page("generalInterface")  # type: ignore[return-value]

    @property
    def accountsInterface(self) -> AccountsInterface:
        return self._ensure_page("accountsInterface")  # type: ignore[return-value]

    @property
    def webvpnInterface(self) -> WebVpnInterface:
        return self._ensure_page("webvpnInterface")  # type: ignore[return-value]

    @property
    def skinInterface(self) -> SkinInterface:
        return self._ensure_page("skinInterface")  # type: ignore[return-value]

    @property
    def linksInterface(self) -> LinksInterface:
        return self._ensure_page("linksInterface")  # type: ignore[return-value]

    @property
    def pluginsInterface(self) -> PluginsInterface:
        return self._ensure_page("pluginsInterface")  # type: ignore[return-value]

    def set_guide_nav_visible(self, visible: bool):
        """控制左侧导航栏中「快速上手」引导页入口的显示/隐藏"""
        try:
            nav_item = self.navigationInterface.widget("guideInterface")
            if nav_item is not None:
                nav_item.setVisible(bool(visible))
        except Exception:
            pass

    def _on_guide_finished(self):
        """完成或跳过引导后切回常规页，并隐藏左侧引导页入口"""
        self.navigate_to("generalInterface")
        self.set_guide_nav_visible(False)

    def navigate_to(self, object_name: str):
        """按 objectName 切换到指定子页面（首次切入自动懒加载）；若目标为引导页则自动恢复其导航项"""
        valid_keys = {k for k, _, _ in self._NAV_SPECS}
        if object_name not in valid_keys:
            return
        if object_name == "guideInterface":
            self.set_guide_nav_visible(True)
        page = self._ensure_page(object_name)
        if object_name == "guideInterface":
            page.sync_plugin_extensions()
            page.refresh_state()
        self.switchTo(page)

    def _sync_pages_from_config(self):
        """当引导向导修改配置后，仅同步刷新已加载的其他设置页显示"""
        try:
            gi = self._page_instances.get("generalInterface")
            if gi is not None:
                gi.reload_from_config()
            ai = self._page_instances.get("accountsInterface")
            if ai is not None:
                ai.reload()
            wi = self._page_instances.get("webvpnInterface")
            if wi is not None:
                wi.load()
            si = self._page_instances.get("skinInterface")
            if si is not None:
                si._load_config()
        except Exception:
            logger.exception("同步设置页状态异常")

    def _on_plugins_changed(self):
        """插件启停后同步刷新已加载的新手引导插件扩展区块"""
        try:
            gi = self._page_instances.get("guideInterface")
            if gi is not None:
                gi.sync_plugin_extensions()
                gi.refresh_state()
        except Exception:
            logger.exception("同步新手引导插件扩展区块异常")

    def _on_page_changed(self, _index: int):
        cur = self.stackedWidget.currentWidget()
        if cur is None:
            return
        name = cur.objectName()
        self.navigationInterface.setCurrentItem(name)
        if hasattr(self.titleBar, "setSectionTitle"):
            self.titleBar.setSectionTitle(self._nav_labels.get(name, ""))
        if name == "guideInterface":
            cur.sync_plugin_extensions()
            cur.refresh_state()
        elif name == "accountsInterface":
            cur.reload()
        elif name == "webvpnInterface":
            cur.load()
        elif name == "generalInterface":
            cur.reload_from_config()
        elif name == "skinInterface":
            cur._load_config()

    def showEvent(self, event):
        super().showEvent(event)
        self._resetNativeBackdrop()

    def closeEvent(self, event):
        try:
            from qfluentwidgets.common.config import qconfig

            for sig, slot in (
                (qconfig.themeChangedFinished, self._resetNativeBackdrop),
                (qconfig.themeChanged, self._onThemeChanged),
                (qconfig.themeColorChanged, self._onThemeChanged),
            ):
                try:
                    sig.disconnect(slot)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            gi = self._page_instances.get("guideInterface")
            if gi is not None and hasattr(gi, "cleanup"):
                gi.cleanup()
        except Exception:
            pass
        for key, attr in (
            ("skinInterface", "skinPreview"),
            ("guideInterface", "previewBall"),
        ):
            try:
                ball = getattr(self._page_instances.get(key), attr, None)
                if ball is not None:
                    ball.stop_animation()
            except Exception:
                pass
        try:
            otp_timer = getattr(self._page_instances.get("webvpnInterface"), "_otp_timer", None)
            if otp_timer is not None and otp_timer.isActive():
                otp_timer.stop()
        except Exception:
            pass
        active_skins = None
        if self._host is not None and callable(getattr(self._host, "get_skin_id", None)):
            try:
                active_skins = (self._host.get_skin_id(),)
            except Exception:
                active_skins = None
        super().closeEvent(event)
        schedule_memory_reclaim(
            300,
            active_skin_ids=active_skins,
            clear_pixmap_cache=True,
            trim_working_set=True,
        )

    def _onThemeChanged(self, *_):
        try:
            self.applyCustomStyleForTheme(Theme.DARK if isDarkTheme() else Theme.LIGHT)
        except Exception:
            pass

    def _resetNativeBackdrop(self, *_):
        try:
            import ctypes

            hwnd = int(self.winId())
            backdrop = ctypes.c_int(0)  # DWMSBT_NONE
            immersive = ctypes.c_int(1 if isDarkTheme() else 0)
            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(backdrop), 4)
            dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(immersive), 4)
        except Exception:
            pass

    def applyCustomStyleForTheme(self, theme: Theme, force: bool = False):
        """统一同步设置窗口标题栏、侧边栏、页面底色、卡片与列表控件配色"""
        sig = (
            theme,
            bool(isDarkTheme()),
            get_current_color_scheme_id(),
            get_current_accent_mode(),
            get_current_custom_accent(),
            len(getattr(self, "_pages", ())),
        )
        if not force and getattr(self, "_applied_theme_sig", None) == sig:
            return
        self._applied_theme_sig = sig

        p = theme_palette()
        self._resetNativeBackdrop()
        if hasattr(self.titleBar, "refresh_theme"):
            self.titleBar.refresh_theme()
        if hasattr(self.navigationInterface, "refresh_theme"):
            self.navigationInterface.refresh_theme()

        pages = (
            "#guideInterface",
            "#generalInterface",
            "#skinInterface",
            "#webvpnInterface",
            "#accountsInterface",
            "#linksInterface",
            "#pluginsInterface",
        )
        page_bg_rules = ", ".join(pages)
        list_scoped = ", ".join(f"{pg} QListWidget" for pg in pages)
        list_item_scoped = ", ".join(f"{pg} QListWidget::item" for pg in pages)
        list_hover_scoped = ", ".join(f"{pg} QListWidget::item:hover" for pg in pages)
        list_sel_scoped = ", ".join(f"{pg} QListWidget::item:selected" for pg in pages)
        browser_scoped = ", ".join(f"{pg} QTextBrowser" for pg in pages)

        custom_style = f"""
SettingsWindow,
#settingsStackedWidget {{
    background-color: {p['page_bg']};
    border: none;
}}
{page_bg_rules} {{
    background-color: {p['page_bg']};
    border: none;
}}
#previewStage {{
    background-color: {p['surface_alt']};
    border: 1px solid {p['surface_border']};
    border-radius: 14px;
}}
SettingCardGroup > QLabel {{
    color: {p['text']};
    background: transparent;
}}
{list_scoped} {{
    background: {p['list_bg']};
    border: 1px solid {p['list_border']};
    border-radius: 8px;
    outline: none;
    padding: 4px;
}}
{list_item_scoped} {{
    padding: 6px 10px;
    border-radius: 6px;
    color: {p['text']};
}}
{list_hover_scoped} {{
    background: {p['list_hover']};
    color: {p['text']};
}}
{list_sel_scoped} {{
    background: {p['list_sel']};
    color: {p['accent']};
    font-weight: 600;
}}
{browser_scoped} {{
    background: {p['surface_alt']};
    color: {p['text']};
    border: 1px solid {p['surface_border']};
    border-radius: 8px;
    padding: 10px 12px;
    selection-background-color: {p['accent']};
}}
"""
        self.setStyleSheet(custom_style)

        for w in getattr(self, "_pages", ()):
            if hasattr(w, "refresh_theme"):
                try:
                    w.refresh_theme()
                except Exception:
                    pass
            try:
                for sc in w.findChildren(ThemedSettingCard):
                    sc.refresh_theme()
                for cw in w.findChildren(ThemedCardWidget):
                    cw.update()
                w.update()
            except Exception:
                pass
        self.update()
