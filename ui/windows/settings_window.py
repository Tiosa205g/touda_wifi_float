import ast
import os
import re
import sys
import winreg
import base64
from typing import Dict, List, Optional

import shiboken6

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QCursor, QGuiApplication, QIcon
from PySide6.QtWidgets import (
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from qfluentwidgets import (
    FluentWindow,
    NavigationItemPosition,
    ScrollArea,
    LineEdit,
    SpinBox,
    PasswordLineEdit,
    ComboBox,
    EditableComboBox,
    PushButton,
    StrongBodyLabel,
    CaptionLabel,
    InfoBar,
    FluentIcon as FIF,
    setTheme,
    Theme,
    isDarkTheme,
    SwitchButton,
)

from src.config import CfgParse
from src.logging_config import logger, is_source
from ui.components.frameless_dialog import FramelessDialog
from ui.components.waterball import WaterBall
from ui.skins import list_skins, reload_custom_skins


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
                with open(p, 'a', encoding='utf-8'):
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
    # 按文件真实数字编号排序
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


class _BaseInterface(ScrollArea):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.scrollWidget = QWidget()
        # 使用透明背景以适配浅/深主题，由外层窗口样式负责上色
        self.scrollWidget.setStyleSheet("background: transparent;")
        self.vLayout = QVBoxLayout(self.scrollWidget)
        self.vLayout.setContentsMargins(36, 20, 36, 20)
        self.vLayout.setSpacing(20)
        self.setWidget(self.scrollWidget)
        self.setWidgetResizable(True)
        # 让滚动区域视口也透明，避免在深色主题下显示浅色底
        try:
            self.viewport().setStyleSheet("background: transparent;")
        except Exception:
            pass
        # 关键：避免中间层成为原生窗口，防止下拉框弹出时将其视为父级导致
        # “QWidgetWindow(... ) must be a top level window” 的报错
        try:
            self.setAttribute(Qt.WA_NativeWindow, False)
            self.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
            self.scrollWidget.setAttribute(Qt.WA_NativeWindow, False)
            self.viewport().setAttribute(Qt.WA_NativeWindow, False)
        except Exception:
            pass

    def addGroup(self, title: str):
        """创建一个简单分组容器，返回其 QVBoxLayout，可直接 addWidget(row)"""
        groupWidget = QWidget(self.scrollWidget)
        groupLayout = QVBoxLayout(groupWidget)
        groupLayout.setContentsMargins(12, 4, 12, 4)
        groupLayout.setSpacing(8)
        titleLabel = StrongBodyLabel(title, groupWidget)
        # 不在此处固定颜色，交由外层 QSS 根据主题决定
        titleLabel.setStyleSheet("font-weight: bold;")
        groupLayout.addWidget(titleLabel)
        self.vLayout.addWidget(groupWidget)
        return groupLayout

    def addFooterSpacer(self):
        self.vLayout.addStretch(1)


class GeneralInterface(_BaseInterface):
    """常规设置：打开配置文件夹"""
    def __init__(self, parent=None, version: str = "v1.0.0", host=None):
        super().__init__(parent)
        self._version = version
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())
        self._update_thread = None
        self._update_worker = None

        # 常规：WiFi 状态检查间隔（秒）
        g_account = self.addGroup("常规")

        rowInterval = QWidget(self.scrollWidget)
        h1 = QHBoxLayout(rowInterval)
        h1.setContentsMargins(12, 8, 12, 8)
        h1.setSpacing(12)
        self.spinInterval = SpinBox(rowInterval)
        self.spinInterval.setRange(10, 3600)  # 秒
        self.spinInterval.setSingleStep(10)
        # 读取配置（毫秒），转换为秒
        interval_ms = self.mainCfg.get('main', 'timer_interval', 60000)
        try:
            interval_s = max(10, int(int(interval_ms) / 1000))
        except Exception:
            interval_s = 60
        self.spinInterval.setValue(interval_s)
        self.btnSaveInterval = PushButton("保存")
        self.btnOpenDir = PushButton("打开配置文件夹")
        self.btnOpenDir.clicked.connect(lambda: os.startfile(_get_config_dir()))
        self.btnSaveInterval.clicked.connect(self.saveInterval)
        h1.addWidget(StrongBodyLabel("WiFi 状态检查间隔(秒):"))
        h1.addWidget(self.spinInterval)
        h1.addWidget(self.btnSaveInterval)
        h1.addWidget(self.btnOpenDir)
        h1.addStretch(1)
        g_account.addWidget(rowInterval)

        # 主题选择（自动/浅色/深色）
        rowTheme = QWidget(self.scrollWidget)
        h2 = QHBoxLayout(rowTheme)
        h2.setContentsMargins(12, 8, 12, 8)
        h2.setSpacing(12)
        self.cmbTheme = ComboBox(rowTheme)
        self.cmbTheme.addItems(["自动", "浅色", "深色"])
        # 避免 ComboBox 弹出层找错父级
        try:
            self.cmbTheme.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        # 从配置读取默认主题
        theme_value = str(self.mainCfg.get('ui', 'theme', 'auto') or 'auto').lower()
        idx_map = { 'auto': 0, 'light': 1, 'dark': 2 }
        self.cmbTheme.setCurrentIndex(idx_map.get(theme_value, 0))
        # 选择变化即刻应用并保存
        self.cmbTheme.currentIndexChanged.connect(self.applyTheme)
        h2.addWidget(StrongBodyLabel("主题: "))
        h2.addWidget(self.cmbTheme)
        h2.addStretch(1)
        g_account.addWidget(rowTheme)

        # ── 启动管理 ──
        g_startup = self.addGroup("启动")

        # 开机自启（注册表 HKCU\Run）
        rowAutoStart = QWidget(self.scrollWidget)
        h3 = QHBoxLayout(rowAutoStart)
        h3.setContentsMargins(12, 8, 12, 8)
        h3.setSpacing(12)
        self.switchAutoStart = SwitchButton(rowAutoStart)
        self.switchAutoStart.setOnText("开")
        self.switchAutoStart.setOffText("关")
        self.switchAutoStart.checkedChanged.connect(self.toggleAutoStart)
        h3.addWidget(StrongBodyLabel("开机自启:"))
        h3.addWidget(self.switchAutoStart)
        h3.addStretch(1)
        g_startup.addWidget(rowAutoStart)

        # 管理员启动
        rowAdmin = QWidget(self.scrollWidget)
        h4 = QHBoxLayout(rowAdmin)
        h4.setContentsMargins(12, 8, 12, 8)
        h4.setSpacing(12)
        self.switchAdmin = SwitchButton(rowAdmin)
        self.switchAdmin.setOnText("开")
        self.switchAdmin.setOffText("关")
        self.switchAdmin.checkedChanged.connect(self.toggleAdmin)
        h4.addWidget(StrongBodyLabel("管理员启动:"))
        h4.addWidget(self.switchAdmin)
        h4.addStretch(1)
        g_startup.addWidget(rowAdmin)

        # 静默启动
        rowSilent = QWidget(self.scrollWidget)
        h5 = QHBoxLayout(rowSilent)
        h5.setContentsMargins(12, 8, 12, 8)
        h5.setSpacing(12)
        self.switchSilent = SwitchButton(rowSilent)
        self.switchSilent.setOnText("开")
        self.switchSilent.setOffText("关")
        self.switchSilent.checkedChanged.connect(self.toggleSilent)
        h5.addWidget(StrongBodyLabel("静默启动:"))
        h5.addWidget(self.switchSilent)
        h5.addStretch(1)
        g_startup.addWidget(rowSilent)

        # 加载启动配置状态
        self._load_startup_config()

        # ── 更新管理 ──
        g_update = self.addGroup("更新")

        # 自动检查更新
        rowAutoUpdate = QWidget(self.scrollWidget)
        h6 = QHBoxLayout(rowAutoUpdate)
        h6.setContentsMargins(12, 8, 12, 8)
        h6.setSpacing(12)
        self.switchAutoUpdate = SwitchButton(rowAutoUpdate)
        self.switchAutoUpdate.setOnText("开")
        self.switchAutoUpdate.setOffText("关")
        self.switchAutoUpdate.checkedChanged.connect(self.toggleAutoUpdate)
        h6.addWidget(StrongBodyLabel("自动检查更新:"))
        h6.addWidget(self.switchAutoUpdate)
        h6.addStretch(1)
        g_update.addWidget(rowAutoUpdate)

        # 检查更新按钮
        rowCheckNow = QWidget(self.scrollWidget)
        h7 = QHBoxLayout(rowCheckNow)
        h7.setContentsMargins(12, 8, 12, 8)
        h7.setSpacing(12)
        self.btnCheckNow = PushButton("立即检查更新")
        self.btnCheckNow.setFixedWidth(130)
        self.btnCheckNow.clicked.connect(self.checkUpdateNow)
        h7.addWidget(self.btnCheckNow)
        h7.addStretch(1)
        g_update.addWidget(rowCheckNow)

        # 加载更新配置状态
        self._load_update_config()

        self.addFooterSpacer()

    def _load_startup_config(self):
        """从配置和注册表加载启动相关的开关状态（阻止信号触发通知）"""
        # 阻断信号，避免 setChecked 触发 checkedChanged → InfoBar 弹窗
        self.switchAutoStart.blockSignals(True)
        self.switchAdmin.blockSignals(True)
        self.switchSilent.blockSignals(True)
        try:
            # 开机自启：检查注册表
            self.switchAutoStart.setChecked(self._is_auto_start_enabled())
            # 管理员启动 & 静默启动：从配置读取
            admin = self.mainCfg.get('startup', 'run_as_admin', False)
            self.switchAdmin.setChecked(str(admin).lower() == 'true' or admin is True)
            silent = self.mainCfg.get('startup', 'silent', False)
            self.switchSilent.setChecked(str(silent).lower() == 'true' or silent is True)
        finally:
            self.switchAutoStart.blockSignals(False)
            self.switchAdmin.blockSignals(False)
            self.switchSilent.blockSignals(False)

    @staticmethod
    def _is_auto_start_enabled() -> bool:
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0, winreg.KEY_READ
            )
            val, _ = winreg.QueryValueEx(key, "ToudaWiFi")
            winreg.CloseKey(key)
            # 或带引号："python.exe" "main.py"
            # 需要提取出真正的可执行文件路径
            if val.startswith('"'):
                exe_path = val.split('"')[1]
            else:
                exe_path = val.split(maxsplit=1)[0]
            return os.path.exists(exe_path)
        except FileNotFoundError:
            return False
        except Exception:
            return False

    @staticmethod
    def _is_source() -> bool:
        """检测是否为源码运行（而非打包 exe）"""
        return is_source()

    @staticmethod
    def _get_app_exe_path() -> str:
        """获取可执行文件路径（兼容 exe 和 .py 运行模式）"""
        if GeneralInterface._is_source():
            # 源码运行：python.exe + main.py 全路径
            main_py = os.path.join(os.getcwd(), 'main.py')
            if os.path.exists(main_py):
                return f'"{sys.executable}" "{main_py}"'
            # fallback
            return sys.executable
        # Nuitka 打包的 exe
        return sys.executable

    def toggleAutoStart(self, checked: bool):
        """开关开机自启注册表项"""
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0, winreg.KEY_SET_VALUE
            )
            if checked:
                exe_path = self._get_app_exe_path()
                winreg.SetValueEx(key, "ToudaWiFi", 0, winreg.REG_SZ, exe_path)
                InfoBar.success(title='已开启', content='开机自启已启用', duration=1500, parent=self)
            else:
                try:
                    winreg.DeleteValue(key, "ToudaWiFi")
                except FileNotFoundError:
                    pass
                InfoBar.info(title='已关闭', content='开机自启已禁用', duration=1500, parent=self)
            winreg.CloseKey(key)
        except Exception as e:
            InfoBar.error(title='操作失败', content=str(e), duration=2000, parent=self)
            # 回退开关状态
            self.switchAutoStart.setChecked(not checked)

    def toggleAdmin(self, checked: bool):
        """开关管理员启动（写入配置，启动时自动提权）"""
        if self._is_source() and checked:
            # 源码运行：提示不支持，回退开关
            InfoBar.warning(title='提示', content='源码运行无需管理员权限，打包为 exe 后生效', duration=3000, parent=self)
            self.switchAdmin.blockSignals(True)
            self.switchAdmin.setChecked(False)
            self.switchAdmin.blockSignals(False)
            return
        self.mainCfg.write('startup', 'run_as_admin', checked)
        if checked:
            InfoBar.success(title='已开启', content='下次启动时将自动请求管理员权限', duration=2000, parent=self)
        else:
            InfoBar.info(title='已关闭', content='管理员启动已禁用', duration=1500, parent=self)

    def toggleSilent(self, checked: bool):
        """开关静默启动（写入配置，启动时自动隐藏窗口）"""
        self.mainCfg.write('startup', 'silent', checked)
        if checked:
            InfoBar.success(title='已开启', content='下次启动时窗口将自动隐藏到托盘', duration=2000, parent=self)
        else:
            InfoBar.info(title='已关闭', content='静默启动已禁用', duration=1500, parent=self)

    def saveInterval(self):
        seconds = int(self.spinInterval.value())
        ms = max(10000, seconds * 1000)
        self.mainCfg.write('main', 'timer_interval', ms)
        timer = getattr(self._host, 'update_timer', None)
        if timer is not None:
            try:
                timer.setInterval(ms)
                InfoBar.success(title='已保存', content=f'已设置间隔为 {seconds} 秒，已立即生效', duration=1500, parent=self)
                return
            except Exception:
                logger.exception("即时更新轮询间隔失败")
        InfoBar.success(title='已保存', content=f'已设置间隔为 {seconds} 秒，重启软件后生效', duration=1500, parent=self)

    def applyTheme(self, *_):
        idx = self.cmbTheme.currentIndex()
        val = 'auto' if idx == 0 else ('light' if idx == 1 else 'dark')
        self.mainCfg.write('ui', 'theme', val)
        t = Theme.AUTO if val == 'auto' else (Theme.LIGHT if val == 'light' else Theme.DARK)
        try:
            setTheme(t)
        except Exception:
            pass
        # 通知父窗口更新样式
        try:
            sw = self.window()
            if hasattr(sw, 'applyCustomStyleForTheme'):
                is_dark = t == Theme.DARK or (t == Theme.AUTO and isDarkTheme())
                sw.applyCustomStyleForTheme(Theme.DARK if is_dark else Theme.LIGHT)
        except Exception:
            pass
        InfoBar.success(title='已应用', content=f'主题已切换为 {self.cmbTheme.currentText()}', duration=1200, parent=self)

    def _load_update_config(self):
        """加载更新相关的配置状态"""
        self.switchAutoUpdate.blockSignals(True)
        try:
            auto_check = self.mainCfg.get('update', 'auto_check', True)
            self.switchAutoUpdate.setChecked(str(auto_check).lower() == 'true' or auto_check is True)
        finally:
            self.switchAutoUpdate.blockSignals(False)

    def toggleAutoUpdate(self, checked: bool):
        """开关自动检查更新"""
        self.mainCfg.write('update', 'auto_check', checked)
        if checked:
            InfoBar.success(title='已开启', content='下次启动时将自动检查更新', duration=2000, parent=self)
        else:
            InfoBar.info(title='已关闭', content='启动时将不再自动检查更新', duration=1500, parent=self)

    def checkUpdateNow(self):
        """立即检查更新"""
        # 防止重复点击和线程泄漏
        try:
            thread_busy = (
                self._update_thread is not None
                and self._update_thread.isRunning()
            )
        except RuntimeError:
            thread_busy = False
            self._update_thread = None
            self._update_worker = None
        if thread_busy:
            return

        self.btnCheckNow.setEnabled(False)
        self.btnCheckNow.setText("检查中...")

        from src.update_checker import check_for_update
        from src.touda import run_bg

        current_version = self._version

        def do_check():
            return check_for_update(current_version)

        def on_finished(raw):
            # 设置窗口可能在请求期间已被关闭销毁，先检查对象存活
            if not shiboken6.isValid(self) or not shiboken6.isValid(self.btnCheckNow):
                return
            self.btnCheckNow.setEnabled(True)
            self.btnCheckNow.setText("立即检查更新")
            if self._update_thread is thread and self._update_worker is worker:
                self._update_thread = None
                self._update_worker = None

            if isinstance(raw, Exception):
                InfoBar.error(title='检查失败', content='网络异常，请稍后重试', duration=3000, parent=self)
                return
            if raw is None:
                InfoBar.info(title='已是最新版', content=f'当前 {current_version} 已是最新版本', duration=3000, parent=self)
                return

            # 有新版本
            from ui.components.frameless_dialog import UpdateDialog
            dlg = UpdateDialog(
                current_version=current_version,
                latest_tag=raw.tag_name,
                release_body=raw.body,
                download_url=raw.html_url,
                parent=self.window(),
            )
            dlg.exec()

        thread, worker = run_bg(do_check, "检查更新", on_finished)
        self._update_thread = thread
        self._update_worker = worker


class SkinInterface(_BaseInterface):
    """皮肤与外观设置：悬浮球皮肤选择、实时预览、自定义皮肤目录及屏幕吸边设置"""

    def __init__(self, parent=None, host=None):
        super().__init__(parent)
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())

        # ── 悬浮球皮肤 ──
        g_skin = self.addGroup("悬浮球皮肤")

        rowSelector = QWidget(self.scrollWidget)
        hs = QHBoxLayout(rowSelector)
        hs.setContentsMargins(12, 8, 12, 8)
        hs.setSpacing(12)

        self.cmbSkin = ComboBox(rowSelector)
        self.cmbSkin.setMinimumWidth(180)
        try:
            self.cmbSkin.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.btnRefreshSkins = PushButton("刷新")
        self.btnRefreshSkins.clicked.connect(self.reloadSkins)
        self.btnSkinDir = PushButton("打开皮肤目录")
        self.btnSkinDir.clicked.connect(self._open_skin_dir)

        hs.addWidget(StrongBodyLabel("当前皮肤:"))
        hs.addWidget(self.cmbSkin)
        hs.addWidget(self.btnRefreshSkins)
        hs.addWidget(self.btnSkinDir)
        hs.addStretch(1)
        g_skin.addWidget(rowSelector)

        rowPreview = QWidget(self.scrollWidget)
        hp = QHBoxLayout(rowPreview)
        hp.setContentsMargins(12, 8, 12, 8)
        hp.setSpacing(18)

        self.skinPreview = WaterBall(108, parent=rowPreview)
        self.skinPreview.setFixedSize(108, 108)
        self.skinPreview.set_progress(78)

        infoCol = QWidget(rowPreview)
        iv = QVBoxLayout(infoCol)
        iv.setContentsMargins(0, 4, 0, 4)
        iv.setSpacing(6)
        self.lblSkinDesc = CaptionLabel("", infoCol)
        self.lblSkinDesc.setWordWrap(True)
        tipLabel = CaptionLabel(
            "支持动态实时预览（将鼠标移到左侧预览球上可查看悬停效果）。\n"
            "可将自定义 PNG / JPG / WebP 图片放入 config/skins 目录后点击「刷新」使用。",
            infoCol,
        )
        tipLabel.setWordWrap(True)
        iv.addWidget(self.lblSkinDesc)
        iv.addWidget(tipLabel)
        iv.addStretch(1)

        hp.addWidget(self.skinPreview)
        hp.addWidget(infoCol, 1)
        g_skin.addWidget(rowPreview)

        # ── 贴边与交互 ──
        g_dock = self.addGroup("贴边行为")

        rowSnap = QWidget(self.scrollWidget)
        hsnap = QHBoxLayout(rowSnap)
        hsnap.setContentsMargins(12, 8, 12, 8)
        hsnap.setSpacing(12)
        self.switchEdgeSnap = SwitchButton(rowSnap)
        self.switchEdgeSnap.setOnText("开")
        self.switchEdgeSnap.setOffText("关")
        self.switchEdgeSnap.checkedChanged.connect(self.toggleEdgeSnap)

        self.switchEdgeAutoHide = SwitchButton(rowSnap)
        self.switchEdgeAutoHide.setOnText("开")
        self.switchEdgeAutoHide.setOffText("关")
        self.switchEdgeAutoHide.checkedChanged.connect(self.toggleEdgeAutoHide)

        hsnap.addWidget(StrongBodyLabel("屏幕吸边:"))
        hsnap.addWidget(self.switchEdgeSnap)
        hsnap.addSpacing(16)
        hsnap.addWidget(StrongBodyLabel("贴边自动隐藏:"))
        hsnap.addWidget(self.switchEdgeAutoHide)
        hsnap.addStretch(1)
        g_dock.addWidget(rowSnap)

        dockHint = CaptionLabel(
            "开启后拖拽悬浮球靠近屏幕上/左/右/下边缘会自动吸附；鼠标离开后收缩为垂直或水平状态条，移入即展开。",
            self.scrollWidget,
        )
        dockHint.setWordWrap(True)
        dockHintRow = QWidget(self.scrollWidget)
        hl_hint = QHBoxLayout(dockHintRow)
        hl_hint.setContentsMargins(12, 0, 12, 8)
        hl_hint.addWidget(dockHint)
        g_dock.addWidget(dockHintRow)

        self._load_config()
        self.cmbSkin.currentIndexChanged.connect(self.applySkin)
        self.addFooterSpacer()

    def _load_config(self):
        """加载皮肤与吸边配置（阻止信号触发通知）"""
        reload_custom_skins()
        skins = list_skins()
        cur_skin = str(self.mainCfg.get('ui', 'skin', 'crystal') or 'crystal')

        self.cmbSkin.blockSignals(True)
        self.switchEdgeSnap.blockSignals(True)
        self.switchEdgeAutoHide.blockSignals(True)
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

            snap_raw = self.mainCfg.get('ui', 'edge_snap', True)
            snap_on = str(snap_raw).lower() == 'true' or snap_raw is True
            self.switchEdgeSnap.setChecked(snap_on)

            hide_raw = self.mainCfg.get('ui', 'edge_auto_hide', True)
            hide_on = str(hide_raw).lower() == 'true' or hide_raw is True
            self.switchEdgeAutoHide.setChecked(hide_on)
            self.switchEdgeAutoHide.setEnabled(snap_on)
        finally:
            self.cmbSkin.blockSignals(False)
            self.switchEdgeSnap.blockSignals(False)
            self.switchEdgeAutoHide.blockSignals(False)

    def reloadSkins(self):
        self._load_config()
        InfoBar.success(title='已刷新', content='皮肤列表已更新', duration=1200, parent=self)

    def _open_skin_dir(self):
        skin_dir = os.path.join(_get_config_dir(), "skins")
        os.makedirs(skin_dir, exist_ok=True)
        os.startfile(skin_dir)

    def applySkin(self, *_):
        skin_id = self.cmbSkin.currentData()
        if not skin_id:
            return
        self.mainCfg.write('ui', 'skin', skin_id)
        self.skinPreview.set_skin(skin_id)
        for skin in list_skins():
            if skin.metadata.id == skin_id:
                self.lblSkinDesc.setText(skin.metadata.description)
                break
        if self._host is not None and hasattr(self._host, 'set_skin'):
            try:
                self._host.set_skin(skin_id, persist=False)
            except Exception:
                logger.exception("即时切换悬浮球皮肤失败")
        InfoBar.success(title='已切换', content=f'悬浮球皮肤: {self.cmbSkin.currentText()}', duration=1200, parent=self)

    def toggleEdgeSnap(self, checked: bool):
        self.mainCfg.write('ui', 'edge_snap', checked)
        self.switchEdgeAutoHide.setEnabled(checked)
        if self._host is not None and hasattr(self._host, 'set_edge_snap'):
            try:
                self._host.set_edge_snap(checked, persist=False)
            except Exception:
                logger.exception("即时更新屏幕吸边失败")
        if checked:
            InfoBar.success(title='已开启', content='悬浮球靠近屏幕边缘将自动吸附', duration=1500, parent=self)
        else:
            InfoBar.info(title='已关闭', content='已禁用屏幕吸边', duration=1500, parent=self)

    def toggleEdgeAutoHide(self, checked: bool):
        self.mainCfg.write('ui', 'edge_auto_hide', checked)
        if self._host is not None and hasattr(self._host, 'set_edge_auto_hide'):
            try:
                self._host.set_edge_auto_hide(checked, persist=False)
            except Exception:
                logger.exception("即时更新贴边自动隐藏失败")
        if checked:
            InfoBar.success(title='已开启', content='吸边后鼠标移开将自动收缩为条状，悬停展开', duration=1500, parent=self)
        else:
            InfoBar.info(title='已关闭', content='贴边后将保持完整显示', duration=1500, parent=self)


class WebVpnInterface(_BaseInterface):
    """WebVPN 设置：账号/密码/密钥，TWFID 操作"""
    def __init__(self, parent=None, host=None):
        super().__init__(parent)
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())

        g_webvpn = self.addGroup("WebVPN")

        # name
        row_name = QWidget(self.scrollWidget)
        l = QHBoxLayout(row_name)
        l.setContentsMargins(12, 8, 12, 8)
        self.editName = LineEdit(row_name)
        self.editName.setPlaceholderText("webvpn 用户名")
        self.editName.setClearButtonEnabled(True)
        l.addWidget(StrongBodyLabel("用户名:"))
        l.addWidget(self.editName)
        g_webvpn.addWidget(row_name)

        # password
        row_pwd = QWidget(self.scrollWidget)
        l2 = QHBoxLayout(row_pwd)
        l2.setContentsMargins(12, 8, 12, 8)
        self.editPwd = PasswordLineEdit(row_pwd)
        self.editPwd.setPlaceholderText("webvpn 密码")
        l2.addWidget(StrongBodyLabel("密码:"))
        l2.addWidget(self.editPwd)
        g_webvpn.addWidget(row_pwd)

        # key
        row_key = QWidget(self.scrollWidget)
        l3 = QHBoxLayout(row_key)
        l3.setContentsMargins(12, 8, 12, 8)
        self.editKey = LineEdit(row_key)
        self.editKey.setPlaceholderText("生成动态口令(TOTP)密钥")
        self.editKey.setClearButtonEnabled(True)
        l3.addWidget(StrongBodyLabel("密钥:"))
        l3.addWidget(self.editKey)
        g_webvpn.addWidget(row_key)

        # buttons
        row_btn = QWidget(self.scrollWidget)
        l4 = QHBoxLayout(row_btn)
        l4.setContentsMargins(12, 8, 12, 8)
        self.btnSave = PushButton("保存")
        self.btnCopyTwfid = PushButton("复制 TWFID")
        self.btnClearTwfid = PushButton("清空 TWFID")
        # self.btnSave.setIcon(FIF.SAVE.icon())  # 移除图标，仅保留文字
        # self.btnCopyTwfid.setIcon(FIF.COPY.icon())  # 移除图标，仅保留文字
        # self.btnClearTwfid.setIcon(FIF.DELETE.icon())  # 移除图标，仅保留文字
        self.btnSave.clicked.connect(self.save)
        self.btnCopyTwfid.clicked.connect(self.copyTwfid)
        self.btnClearTwfid.clicked.connect(self.clearTwfid)
        l4.addWidget(self.btnSave)
        l4.addWidget(self.btnCopyTwfid)
        l4.addWidget(self.btnClearTwfid)
        l4.addStretch(1)
        g_webvpn.addWidget(row_btn)

        self.load()
        self.addFooterSpacer()

    def load(self):
        name = self.mainCfg.get('webvpn', 'name', '')
        pwd_b64 = self.mainCfg.get('webvpn', 'password', '')
        key = self.mainCfg.get('webvpn', 'key', '')
        self.editName.setText(name or "")
        self.editPwd.setText(read_b64(pwd_b64) if pwd_b64 else "")
        self.editKey.setText(key or "")

    def save(self):
        name = self.editName.text().strip()
        pwd = self.editPwd.text()
        key = self.editKey.text().strip()
        if not name or not pwd or not key:
            InfoBar.warning(title='缺少信息', content='请填写完整 用户名/密码/密钥', duration=2000, parent=self)
            return
        self.mainCfg.write('webvpn', 'name', name)
        self.mainCfg.write('webvpn', 'password', write_b64(pwd))
        self.mainCfg.write('webvpn', 'key', key)
        # 同步更新运行中的 webvpn 对象（类变量共享），无需重启立即生效
        from src.touda import webvpn as WebVpnCls
        WebVpnCls.update_config(name, pwd, key)
        InfoBar.success(title='已保存', content='WebVPN 设置已保存', duration=1500, parent=self)

    def copyTwfid(self):
        twfid = self.mainCfg.get('webvpn', 'twfid', '')
        if not twfid:
            InfoBar.info(title='空 TWFID', content='当前未保存 TWFID', duration=1500, parent=self)
            return
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(str(twfid))
        InfoBar.success(title='已复制', content='TWFID 已复制到剪贴板', duration=1200, parent=self)

    def clearTwfid(self):
        # 清空配置文件及运行中内存/会话登录态
        self.mainCfg.write('webvpn', 'twfid', '')
        vpn = getattr(self._host, 'webvpn', None)
        if vpn is not None and hasattr(vpn, 'clear_session'):
            try:
                vpn.clear_session()
            except Exception:
                logger.exception("清空内存 WebVPN 会话失败")
        else:
            from src.touda import webvpn as WebVpnCls
            WebVpnCls._twfid = ''
        InfoBar.success(title='已清空', content='已清空 TWFID，下次操作将重新认证', duration=1200, parent=self)


class AccountsInterface(_BaseInterface):
    """账户管理：新增/修改/删除 WiFi 账户"""
    def __init__(self, parent=None, host=None):
        super().__init__(parent)
        self._host = host
        self.mainCfg = CfgParse(_get_main_cfg())

        g = self.addGroup("WiFi账户管理")

        # selector row
        row = QWidget(self.scrollWidget)
        hl = QHBoxLayout(row)
        hl.setContentsMargins(12, 8, 12, 8)
        self.combo = ComboBox(row)
        self.combo.setMinimumWidth(260)
        try:
            self.combo.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.btnRefresh = PushButton("刷新")
        self.btnAdd = PushButton("添加")
        self.btnEdit = PushButton("修改")
        self.btnDel = PushButton("删除")
        self.btnMakeCurrent = PushButton("设为当前")
        # for b in (self.btnRefresh, self.btnAdd, self.btnEdit, self.btnDel, self.btnMakeCurrent):
        #     b.setIcon(FIF.ADD_TO.icon() if b is self.btnAdd else b.icon())  # 移除所有图标，仅保留文字
        self.combo.currentIndexChanged.connect(self.load_current_to_editor)
        self.btnRefresh.clicked.connect(self.reload)
        self.btnAdd.clicked.connect(self.addAccount)
        self.btnEdit.clicked.connect(self.saveEdit)
        self.btnDel.clicked.connect(self.deleteAccount)
        self.btnMakeCurrent.clicked.connect(self.makeCurrent)
        hl.addWidget(StrongBodyLabel("选择账号:"))
        hl.addWidget(self.combo, 1)
        hl.addWidget(self.btnRefresh)
        hl.addWidget(self.btnAdd)
        hl.addWidget(self.btnEdit)
        hl.addWidget(self.btnDel)
        hl.addWidget(self.btnMakeCurrent)
        g.addWidget(row)

        # editor row
        row2 = QWidget(self.scrollWidget)
        hl2 = QHBoxLayout(row2)
        hl2.setContentsMargins(12, 8, 12, 8)
        self.editName = LineEdit(row2)
        self.editName.setPlaceholderText("WiFi 账号")
        self.editPwd = PasswordLineEdit(row2)
        self.editPwd.setPlaceholderText("WiFi 密码")
        #self.btnSave = PushButton("保存修改")
        #self.btnSave.setIcon(FIF.SAVE.icon())
        #self.btnSave.clicked.connect(self.save)
        hl2.addWidget(StrongBodyLabel("名称:"))
        hl2.addWidget(self.editName)
        hl2.addWidget(StrongBodyLabel("密码:"))
        hl2.addWidget(self.editPwd)
        #hl2.addWidget(self.btnSave)
        g.addWidget(row2)

        self.reload()
        self.addFooterSpacer()

    def reload(self):
        self.combo.blockSignals(True)
        try:
            self.combo.clear()
            self.accounts = list_account_files()
            self._account_map: Dict[int, str] = {}
            for p in self.accounts:
                file_idx = _parse_account_index(p)
                if file_idx is None:
                    continue
                self._account_map[file_idx] = p
                cfg = CfgParse(p)
                name = cfg.get('setting', 'name', f"account_{file_idx}")
                self.combo.addItem(f"{file_idx} - {name}", userData=file_idx)
            if self.combo.count() > 0:
                self.combo.setCurrentIndex(0)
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
        name = cfg.get('setting', 'name', '')
        pwd_b64 = cfg.get('setting', 'password', '')
        self.editName.setText(name or "")
        self.editPwd.setText(read_b64(pwd_b64) if pwd_b64 else "")

    def addAccount(self):
        # 创建一个新的连续 index 文件
        files = list_account_files()
        # 找到最小可用索引
        used = {
            file_idx
            for p in files
            if (file_idx := _parse_account_index(p)) is not None
        }
        idx = 0
        while idx in used:
            idx += 1
        new_path = os.path.join(_get_config_dir(), f"account_{idx}.toml")
        open(new_path, 'w', encoding='utf-8').close()
        name = self.editName.text().strip() or "new_user"
        pwd = self.editPwd.text()
        cfg = CfgParse(new_path)
        cfg.write('setting', 'name', name)
        cfg.write('setting', 'password', write_b64(pwd))
        InfoBar.success(title='已添加', content=f'创建 account_{idx}.toml', duration=1500, parent=self)
        self.reload()

    def saveEdit(self):
        if self.combo.count() == 0:
            InfoBar.error(title='无账号', content='请先添加账号', duration=1500, parent=self)
            return
        idx = self.combo.currentData()
        path = self._account_map.get(idx)
        if not path:
            InfoBar.error(title='账号不存在', content='请先刷新账号列表', duration=1500, parent=self)
            return
        cfg = CfgParse(path)
        new_name = self.editName.text().strip()
        new_pwd = self.editPwd.text()
        cfg.write('setting', 'name', new_name)
        cfg.write('setting', 'password', write_b64(new_pwd))
        # 若修改的是当前激活账号，同步更新运行中的 wifi 凭据
        try:
            if int(self.mainCfg.get('main', 'current_account', 0)) == idx:
                from src.touda import wifi as WifiCls
                WifiCls.update_config(new_name, new_pwd)
        except Exception:
            pass
        InfoBar.success(title='已保存', content='账号信息已保存', duration=1200, parent=self)
        self.reload()

    def deleteAccount(self):
        if self.combo.count() == 0:
            return
        idx = self.combo.currentData()
        # 0 号不允许删除（保持和命令行工具一致的约束）
        if idx == 0:
            InfoBar.warning(title='不允许删除', content='0 号账户不能删除，只能修改', duration=2000, parent=self)
            return
        path = self._account_map.get(idx)
        if not path:
            return
        base = os.path.basename(path)
        # 以设置窗口为父级：弹窗居中于设置窗口，且不继承页面的按钮样式
        if FramelessDialog.show_confirm("确认删除", f"确定删除 {base} ?", self.window()):
            try:
                os.remove(path)
                CfgParse.invalidate(path)
                # 若删掉的是当前选中账号，自动回退到 0 号，避免下次启动找不到文件
                try:
                    cur = int(self.mainCfg.get('main', 'current_account', 0))
                    if cur == idx:
                        self.mainCfg.write('main', 'current_account', 0)
                except Exception:
                    pass
                InfoBar.success(title='已删除', content=base, duration=1200, parent=self)
            except Exception as e:
                InfoBar.error(title='删除失败', content=str(e), duration=2000, parent=self)
            self.reload()

    def makeCurrent(self):
        if self.combo.count() == 0:
            return
        idx = self.combo.currentData()
        if idx is None or idx not in self._account_map:
            return
        self.mainCfg.write('main', 'current_account', int(idx))
        InfoBar.success(title='已更新', content=f'当前账号: {idx}', duration=1200, parent=self)


class LinksInterface(_BaseInterface):
    """链接管理：简单的按类别管理、导入/导出"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.linksCfg = CfgParse(_get_links_cfg())

        g = self.addGroup("链接管理")

        row1 = QWidget(self.scrollWidget)
        h1 = QHBoxLayout(row1)
        h1.setContentsMargins(12, 8, 12, 8)
        h1.setSpacing(12)
        self.btnAddOrUpdate = PushButton("新增/更新")
        self.btnDelete = PushButton("删除")
        self.btnExport = PushButton("导出当前类别")
        self.btnImport = PushButton("导入到当前类别")
        self.btnAddOrUpdate.clicked.connect(self.add_or_update)
        self.btnDelete.clicked.connect(self.delete)
        self.btnExport.clicked.connect(self.export_type)
        self.btnImport.clicked.connect(self.import_to_type)
        h1.addWidget(self.btnAddOrUpdate)
        h1.addWidget(self.btnDelete)
        h1.addWidget(self.btnExport)
        h1.addWidget(self.btnImport)
        h1.addStretch(1)
        g.addWidget(row1)

        # 操作区：类别、名称、链接 + 按钮
        row2 = QWidget(self.scrollWidget)
        h2 = QHBoxLayout(row2)
        h2.setContentsMargins(12, 8, 12, 8)
        h2.setSpacing(12)
        self.cmbType = EditableComboBox(row2)
        self.cmbType.setMinimumWidth(180)
        try:
            self.cmbType.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        # 设置占位符文本提示用户可输入
        try:
            self.cmbType.setPlaceholderText("输入或选择类别")
        except Exception:
            pass
        # 启用清除按钮
        try:
            self.cmbType.setClearButtonEnabled(True)
        except Exception:
            pass
        try:
            self.cmbType.currentIndexChanged.connect(self.reload_names)
            self.cmbType.editTextChanged.connect(self.reload_names)
        except Exception:
            pass
        h2.addWidget(StrongBodyLabel("类别:"))
        h2.addWidget(self.cmbType, 1)
        g.addWidget(row2)

        # 名称行
        self.cmbName = EditableComboBox(self.scrollWidget)
        self.cmbName.setMinimumWidth(280)
        try:
            self.cmbName.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        try:
            self.cmbName.setPlaceholderText("输入或选择名称")
            self.cmbName.setClearButtonEnabled(True)
        except Exception:
            pass
        rowName = QWidget(self.scrollWidget)
        hlName = QHBoxLayout(rowName)
        hlName.setContentsMargins(12, 4, 12, 4)
        hlName.setSpacing(12)
        hlName.addWidget(StrongBodyLabel("名称:"))
        hlName.addWidget(self.cmbName, 1)
        g.addWidget(rowName)

        # 链接行（更长、更易点）
        self.editLink = LineEdit(self.scrollWidget)
        self.editLink.setPlaceholderText("输入完整链接，如：https://example.com")
        try:
            self.editLink.setClearButtonEnabled(True)
        except Exception:
            pass
        self.editLink.setMinimumWidth(700)
        rowLink = QWidget(self.scrollWidget)
        hlLink = QHBoxLayout(rowLink)
        hlLink.setContentsMargins(12, 4, 12, 4)
        hlLink.setSpacing(12)
        hlLink.addWidget(StrongBodyLabel("链接:"))
        hlLink.addWidget(self.editLink, 1)
        g.addWidget(rowLink)

        self.reload_types()
        try:
            self.cmbName.currentIndexChanged.connect(self.on_name_selected)
            self.cmbName.editTextChanged.connect(self.on_name_selected)
        except Exception:
            pass
        self.addFooterSpacer()

        self.on_name_selected()

    def _load_all(self) -> Dict:
        try:
            return dict(self.linksCfg.get_all())
        except Exception:
            return {}

    def reload_types(self):
        self.cmbType.clear()
        data = self._load_all()
        for t in data.keys():
            self.cmbType.addItem(str(t))
        # 如果没有类别，先放一个默认
        if self.cmbType.count() == 0:
            self.cmbType.addItem("常用")
        self.reload_names()

    def reload_names(self):
        self.cmbName.clear()
        data = self._load_all()
        t = self.cmbType.currentText()
        names = []
        if t in data and isinstance(data[t], dict):
            names = list(data[t].keys())
        for n in names:
            self.cmbName.addItem(n)

    def on_name_selected(self):
        data = self._load_all()
        t = self.cmbType.currentText()
        n = self.cmbName.currentText()
        if t in data and isinstance(data[t], dict) and n in data[t]:
            self.cmbName.setCurrentText(n)
            self.editLink.setText(str(data[t][n]))

    def add_or_update(self):
        t = self.cmbType.currentText().strip() or "常用"
        n = self.cmbName.currentText().strip()
        link = self.editLink.text().strip()
        if not n or not link:
            InfoBar.warning(title='缺少信息', content='请填写 名称 与 链接', duration=1500, parent=self)
            return
        data = self._load_all()
        data.setdefault(t, {})
        data[t][n] = link
        self.linksCfg.set_all(data)
        InfoBar.success(title='已保存', content=f'[{t}] {n}', duration=1200, parent=self)
        self.reload_types()

    def delete(self):
        t = self.cmbType.currentText().strip()
        n = self.cmbName.currentText().strip()
        data = self._load_all()
        if not t or t not in data or n not in data[t]:
            return
        if FramelessDialog.show_confirm("确认删除", f"删除 [{t}]/{n} ?", self.window()):
            del data[t][n]
            if not data[t]:
                del data[t]
            self.linksCfg.set_all(data)
            InfoBar.success(title='已删除', content=f'[{t}] {n}', duration=1200, parent=self)
            self.reload_types()

    def export_type(self):
        # 将当前类别导出为 base64 以兼容 init.py 的逻辑
        t = self.cmbType.currentText().strip()
        data = self._load_all()
        if t not in data:
            InfoBar.info(title='无数据', content='该类别下没有链接', duration=1200, parent=self)
            return
        from PySide6.QtWidgets import QApplication
        s = str(data[t])
        b64 = base64.b64encode(s.encode('utf-8')).decode('utf-8')
        QApplication.clipboard().setText(b64)
        InfoBar.success(title='已复制', content='导出内容已复制到剪贴板', duration=1500, parent=self)

    def import_to_type(self):
        # 从 base64 文本导入到指定类别（覆盖/合并）
        from PySide6.QtWidgets import QApplication
        b64 = QApplication.clipboard().text().strip()
        try:
            text = base64.b64decode(b64.encode('utf-8')).decode('utf-8')
            # 使用 ast.literal_eval 替代 eval，避免执行任意代码的安全风险
            obj = ast.literal_eval(text)
            if not isinstance(obj, dict):
                raise ValueError('内容不是 dict 类型')
        except Exception as e:
            InfoBar.error(title='导入失败', content=str(e), duration=2000, parent=self)
            return
        t = self.cmbType.currentText().strip() or "常用"
        data = self._load_all()
        data.setdefault(t, {})
        # 合并（覆盖已存在同名）
        data[t].update(obj)
        self.linksCfg.set_all(data)
        InfoBar.success(title='导入成功', content=f'已导入到 [{t}]', duration=1500, parent=self)
        self.reload_types()


class PluginsInterface(QWidget):
    """插件管理：左侧插件列表，右侧详情（简介/启用/设置）"""

    def __init__(self, parent=None, pm=None):
        super().__init__(parent)
        self.pm = pm
        self._entries: Dict[str, dict] = {}
        self._current_id = None
        self._loading_list = False

        root = QHBoxLayout(self)
        root.setContentsMargins(36, 20, 36, 20)
        root.setSpacing(16)

        # ── 左侧：插件列表 ──
        left = QWidget(self)
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(8)
        self.listWidget = QListWidget(left)
        self.listWidget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.listWidget.setSpacing(2)  # 行间距：靠布局实现，不能用 ::item margin（不参与行高计算）
        self.listWidget.currentRowChanged.connect(self._on_select_row)
        lv.addWidget(self.listWidget, 1)
        left.setFixedWidth(240)
        root.addWidget(left)

        # ── 右侧：插件详情 ──
        right = QWidget(self)
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(12)

        header = QWidget(right)
        hh = QHBoxLayout(header)
        hh.setContentsMargins(0, 0, 0, 0)
        hh.setSpacing(12)

        self.nameLabel = StrongBodyLabel('', header)
        hh.addWidget(self.nameLabel)
        self.stateLabel = CaptionLabel('', header)
        hh.addWidget(self.stateLabel)
        hh.addStretch(1)

        self.switch = SwitchButton(header)
        self.switch.setOnText('启用')
        self.switch.setOffText('禁用')
        self.switch.checkedChanged.connect(self._on_toggle)
        hh.addWidget(self.switch)

        self.btnSetting = PushButton('设置', header)
        self.btnSetting.setFixedWidth(80)
        self.btnSetting.clicked.connect(self._on_setting)
        hh.addWidget(self.btnSetting)

        self.btnDir = PushButton('目录', header)
        self.btnDir.setFixedWidth(80)
        self.btnDir.clicked.connect(self._on_dir)
        hh.addWidget(self.btnDir)
        rv.addWidget(header)

        self.errorLabel = CaptionLabel('', right)
        self.errorLabel.setWordWrap(True)
        self.errorLabel.setStyleSheet(
            'color: #ef5350; background: transparent; font-size: 12px;'
        )
        self.errorLabel.hide()
        rv.addWidget(self.errorLabel)

        self.descBrowser = QTextBrowser(right)
        self.descBrowser.setOpenExternalLinks(True)
        self.descBrowser.setMarkdown('从左侧列表选择一个插件查看详情。')
        rv.addWidget(self.descBrowser, 1)

        hint = CaptionLabel(
            '开关即时生效；「设置」打开插件自带设置界面，无自带界面时编辑其 config.toml。'
            '添加新插件文件后需重启软件。',
            right,
        )
        hint.setWordWrap(True)
        rv.addWidget(hint)

        root.addWidget(right, 1)
        self.reload()

    # ── 列表构建 ──

    def reload(self):
        """重建左侧插件列表（启用/禁用后调用以刷新状态），保持当前选中项"""
        keep_id = self._current_id
        self._loading_list = True
        self.listWidget.blockSignals(True)
        self.listWidget.clear()
        self._entries.clear()

        entries = self.pm.get_plugin_entries() if self.pm is not None else []

        if not entries:
            item = QListWidgetItem(
                '插件管理器不可用' if self.pm is None
                else '未发现任何插件（plugins 目录为空）'
            )
            item.setFlags(Qt.NoItemFlags)  # 占位项不可选
            item.setSizeHint(QSize(0, 40))
            self.listWidget.addItem(item)
        else:
            for entry in entries:
                self._entries[entry['id']] = entry
                item = QListWidgetItem(self._item_text(entry))
                item.setData(Qt.UserRole, entry['id'])
                item.setToolTip(self._summary(entry, 120) or entry['name'])
                # 显式行高：QSS 的 padding 不参与行高计算，必须靠 sizeHint 撑开，
                # 否则相邻表项文本会重叠
                item.setSizeHint(QSize(0, 40))
                self.listWidget.addItem(item)

        self.listWidget.blockSignals(False)
        self._loading_list = False

        # 恢复原选中项；失效则选第一项
        target_row = -1
        if keep_id in self._entries:
            for row in range(self.listWidget.count()):
                if self.listWidget.item(row).data(Qt.UserRole) == keep_id:
                    target_row = row
                    break
        if target_row < 0 and self._entries:
            target_row = 0
        if target_row >= 0:
            self.listWidget.setCurrentRow(target_row)  # 触发 _on_select_row
        else:
            self._show_detail(None)

    @staticmethod
    def _item_text(entry: dict) -> str:
        """列表项文字：名称 + 状态后缀"""
        suffix = {
            'enabled': '· 已启用',
            'disabled': '· 已禁用',
        }.get(entry['state'], '· 加载失败')
        return f"{entry['name']}  {suffix}"

    def _on_select_row(self, row: int):
        if self._loading_list:
            return
        item = self.listWidget.item(row)
        pid = item.data(Qt.UserRole) if item is not None else None
        self._current_id = pid
        self._show_detail(self._entries.get(pid))

    def _show_detail(self, entry: dict | None):
        """填充右侧详情面板"""
        has = entry is not None
        for w in (self.switch, self.btnSetting, self.btnDir):
            w.setEnabled(has)

        if not has:
            self.nameLabel.setText('未选择插件')
            self.stateLabel.setText('')
            self.errorLabel.hide()
            self.descBrowser.setMarkdown('从左侧列表选择一个插件查看详情。')
            return

        self.nameLabel.setText(entry['name'])
        self.stateLabel.setText(self._state_text(entry))
        self.stateLabel.setStyleSheet(self._state_style(entry))

        if entry.get('error'):
            self.errorLabel.setText(f"加载失败：{entry['error']}")
            self.errorLabel.show()
        else:
            self.errorLabel.hide()

        # 同步开关（阻断信号，避免误触发启停）
        self.switch.blockSignals(True)
        self.switch.setChecked(entry['state'] == 'enabled')
        self.switch.blockSignals(False)

        desc = (entry.get('description') or '').strip()
        self.descBrowser.setMarkdown(desc if desc else '该插件未提供简介。')

    @staticmethod
    def _state_text(entry: dict) -> str:
        return {'enabled': '已启用', 'disabled': '已禁用'}.get(
            entry['state'], '加载失败'
        )

    @staticmethod
    def _state_style(entry: dict) -> str:
        color = {'enabled': '#4caf50', 'disabled': '#9e9e9e'}.get(
            entry['state'], '#ef5350'
        )
        return f"color: {color}; background: transparent; font-size: 12px;"

    @staticmethod
    def _summary(entry: dict, limit: int = 90) -> str:
        """取描述第一行非空文本（readme 首行）作为单行摘要"""
        for line in (entry.get('description') or '').splitlines():
            t = line.strip().lstrip('#').strip()
            if t:
                return t if len(t) <= limit else t[:limit] + '…'
        return ''

    # ── 交互 ──

    def _find_entry(self, pid: str):
        """按 id 重新查询最新条目（避免持有过期状态）"""
        if self.pm is None or pid is None:
            return None
        for e in self.pm.get_plugin_entries():
            if e['id'] == pid:
                return e
        return None

    def _on_toggle(self, checked: bool):
        pid = self._current_id
        if pid is None or self.pm is None:
            return
        ok, msg = self.pm.set_plugin_enabled(pid, checked)
        if not ok:
            # 回退开关状态（阻断信号避免递归）
            self.switch.blockSignals(True)
            self.switch.setChecked(not checked)
            self.switch.blockSignals(False)
            InfoBar.error(
                title='操作失败',
                content=msg or '未知错误',
                parent=self, duration=4000,
            )
            return
        entry = self._find_entry(pid)
        InfoBar.success(
            title='插件已启用' if checked else '插件已禁用',
            content=entry['name'] if entry else pid,
            parent=self, duration=2000,
        )
        # 重建列表刷新状态后缀，保持选中项
        self.reload()

    def _on_setting(self):
        pid = self._current_id
        entry = self._find_entry(pid)
        if entry is None:
            InfoBar.warning(title='插件不存在', content=str(pid), parent=self, duration=3000)
            return
        # 1) 运行中的插件且自带设置界面 → 打开插件自己的设置
        if entry['state'] == 'enabled' and entry['has_setting']:
            ok, msg = self.pm.open_plg_setting_by_id(pid)
            if not ok:
                InfoBar.error(title='打开设置失败', content=msg, parent=self, duration=4000)
            return
        # 2) 有 config.toml → 通用参数编辑器（禁用状态下也可编辑）
        cfg_path = self.pm.get_config_path(pid)
        if cfg_path:
            from ui.components.plugin_config_dialog import PluginConfigDialog
            dlg = PluginConfigDialog(
                entry['name'], cfg_path,
                on_saved=lambda p=pid: self._apply_plugin_config(p),
                parent=self,
            )
            dlg.exec()
            return
        # 3) 都没有
        InfoBar.info(
            title='没有可配置参数',
            content='该插件未提供设置界面，也没有 config.toml',
            parent=self, duration=3000,
        )

    def _apply_plugin_config(self, pid: str):
        """通用编辑器保存后通知运行中的插件应用新配置"""
        entry = self._find_entry(pid)
        if not entry or entry['state'] != 'enabled':
            return
        obj = entry.get('object')
        fn = getattr(obj, 'apply_settings', None)
        if callable(fn):
            try:
                fn()
            except Exception:
                logger.exception(f'插件 {pid} 应用配置失败')

    def _on_dir(self):
        entry = self._find_entry(self._current_id)
        if entry is None:
            return
        self._open_dir(entry['dir'])

    def _open_dir(self, path: str):
        try:
            os.startfile(path)  # noqa: S606  Windows 本项目专用
        except Exception as e:
            InfoBar.error(title='打开目录失败', content=str(e), parent=self, duration=4000)


class SettingsWindow(FluentWindow):
    def __init__(self, parent=None, version: str = "v1.0.0", pm=None, host=None):
        super().__init__(parent)
        self._version = version
        self._host = host
        ensure_cfg()  # 确保配置目录和文件存在（一次即可）
        self.setWindowTitle('设置 - Touda WiFi')
        self.setFixedSize(1000, 600)  # 固定宽度 1000，高度 600
        self.setResizeEnabled(False)
        self.setAttribute(Qt.WA_QuitOnClose, False)
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        # 注意：不要调用 setWindowFlags(Qt.Window)！parent=None 时窗口本就是独立的，
        # 而改写标志会重建原生窗口/丢弃 qframelesswindow 设置的 NoTitleBarBackgroundHint
        # 等组合，导致 DWM 深色沉浸属性残留，切换主题后窗口渲染成灰色/半透明
        try:
            self.setWindowIcon(QIcon('res/ico/favicon.ico'))
        except Exception:
            pass
        # FluentWindow 自带 FluentTitleBar（构造时已连接 windowTitleChanged 同步标题）。
        # 不要重新 setTitleBar：新标题栏收不到已发出过的信号，会导致标题栏空白无标题
        # 隐藏最小化和最大化按钮
        self.titleBar.minBtn.hide()
        self.titleBar.maxBtn.hide()
        self.titleBar.setDoubleClickEnabled(False) # 禁止双击最大化/还原
        # 导航栏左上角的返回按钮在本应用中没有功能，隐藏以免误导
        self.navigationInterface.setReturnButtonVisible(False)

        # 显式关闭云母效果：qfluentwidgets 在 Win11 默认开启 mica，开启后窗口背景为全透明，
        # 完全依赖 DWM 材质兜底；一旦材质失效（系统关闭"透明效果"等）浅色主题会直接露出黑底。
        # 关闭后由库绘制不透明的主题背景色（浅 #F0F4F9 / 深 #202020），标题栏与内容区同色
        self.setMicaEffectEnabled(False)
        self._resetNativeBackdrop()
        # 主题切换时同步原生窗口的深浅属性（qfluentwidgets 仅在 mica 开启时才更新）
        from qfluentwidgets.common.config import qconfig
        qconfig.themeChangedFinished.connect(self._resetNativeBackdrop)
        # 主题变化时自动重应用页面配色（不依赖调用方记得调 applyCustomStyleForTheme）
        qconfig.themeChanged.connect(self._onThemeChanged)
        # 根据主题应用定制样式（浅/深）
        try:
            current_theme = Theme.DARK if isDarkTheme() else Theme.LIGHT
            self.applyCustomStyleForTheme(current_theme)
        except Exception:
            # 如果无法检测就按浅色样式
            self.applyCustomStyleForTheme(Theme.LIGHT)

        # pages
        self.generalInterface = GeneralInterface(self, version=self._version, host=self._host)
        self.generalInterface.setObjectName('generalInterface')
        self.skinInterface = SkinInterface(self, host=self._host)
        self.skinInterface.setObjectName('skinInterface')
        self.webvpnInterface = WebVpnInterface(self, host=self._host)
        self.webvpnInterface.setObjectName('webvpnInterface')
        self.accountsInterface = AccountsInterface(self, host=self._host)
        self.accountsInterface.setObjectName('accountsInterface')
        self.linksInterface = LinksInterface(self)
        self.linksInterface.setObjectName('linksInterface')
        self.pluginsInterface = PluginsInterface(self, pm=pm)
        self.pluginsInterface.setObjectName('pluginsInterface')

        # 避免子页面成为原生子窗口，破坏弹出层父级判断
        for w in (self.generalInterface, self.skinInterface, self.webvpnInterface,
                  self.accountsInterface, self.linksInterface, self.pluginsInterface):
            try:
                w.setAttribute(Qt.WA_NativeWindow, False)
                w.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
                vp = w.viewport() if hasattr(w, 'viewport') else w
                vp.setAttribute(Qt.WA_NativeWindow, False)
            except Exception:
                pass

        # isTransparent=True：页面背景透明，标题栏/内容区共用云母材质，
        # 消除标题栏与内容区之间的颜色断层和"框中框"嵌套
        self.addSubInterface(self.generalInterface, FIF.SETTING, '常规', NavigationItemPosition.TOP, isTransparent=True)
        self.addSubInterface(self.skinInterface, FIF.PALETTE, '皮肤', NavigationItemPosition.TOP, isTransparent=True)
        self.addSubInterface(self.webvpnInterface, FIF.VPN, 'WebVPN', NavigationItemPosition.TOP, isTransparent=True)
        self.addSubInterface(self.accountsInterface, FIF.PEOPLE, 'WiFi账户', NavigationItemPosition.TOP, isTransparent=True)
        self.addSubInterface(self.linksInterface, FIF.LINK, '链接', NavigationItemPosition.TOP, isTransparent=True)
        self.addSubInterface(self.pluginsInterface, FIF.DEVELOPER_TOOLS, '插件', NavigationItemPosition.TOP, isTransparent=True)

        self.navigationInterface.setExpandWidth(240)
        self.stackedWidget.setCurrentWidget(self.generalInterface)

        # 在鼠标所在屏幕居中（入口来自托盘/悬浮球时跟随用户上下文）。
        # 不能用 geometry()：窗口显示前它无意义，会把窗口丢到屏幕左上角 (0,0)
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is not None:
            sg = screen.availableGeometry()
            self.move(sg.center() - self.rect().center())

        logger.info('设置窗口初始化完毕')

    def showEvent(self, event):
        super().showEvent(event)
        # 窗口真正创建后再次清理 DWM 材质残留，防止原生窗口重建时属性回退
        self._resetNativeBackdrop()

    def closeEvent(self, event):
        # 断开全局 qconfig 单例信号，防止窗口关闭后被强引用泄漏或触发悬空回调
        try:
            from qfluentwidgets.common.config import qconfig
            qconfig.themeChangedFinished.disconnect(self._resetNativeBackdrop)
        except Exception:
            pass
        try:
            from qfluentwidgets.common.config import qconfig
            qconfig.themeChanged.disconnect(self._onThemeChanged)
        except Exception:
            pass
        # 停止预览水球动画定时器
        try:
            if hasattr(self, 'skinInterface') and hasattr(self.skinInterface, 'skinPreview'):
                self.skinInterface.skinPreview.stop_animation()
        except Exception:
            pass
        super().closeEvent(event)

    def _onThemeChanged(self, *_):
        """主题变化时刷新页面配色，保持内容区 QSS 背景与主题一致"""
        try:
            self.applyCustomStyleForTheme(Theme.DARK if isDarkTheme() else Theme.LIGHT)
        except Exception:
            pass

    def _resetNativeBackdrop(self, *_):
        """清理 DWM 云母材质残留

        qfluentwidgets 关闭 mica 时只重置 WCA accent，DWMWA_SYSTEMBACKDROP_TYPE
        仍为 2（mica），材质会透过透明的内容区把页面染灰/染色，需显式置为
        DWMSBT_NONE，并让沉浸式深色属性跟随当前主题。
        """
        if self.isMicaEffectEnabled():
            return
        try:
            import ctypes
            hwnd = int(self.winId())
            backdrop = ctypes.c_int(0)                  # DWMSBT_NONE
            immersive = ctypes.c_int(1 if isDarkTheme() else 0)
            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute(hwnd, 38, ctypes.byref(backdrop), 4)   # SYSTEMBACKDROP_TYPE
            dwm.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(immersive), 4)  # USE_IMMERSIVE_DARK_MODE
        except Exception:
            pass

    def applyCustomStyleForTheme(self, theme: Theme):
        """根据主题切换浅/深控件配色

        只负责控件样式；窗口与页面背景交给 qfluentwidgets 主题/云母材质统一绘制，
        避免标题栏与内容区的颜色断层和"框中框"嵌套。
        选择器限定在四个设置页内，防止样式经父子关系级联到确认弹窗的按钮上。
        """
        pages = ('#generalInterface', '#skinInterface', '#webvpnInterface',
                 '#accountsInterface', '#linksInterface', '#pluginsInterface')

        def scoped(selector: str) -> str:
            return ', '.join(f'{p} {selector}' for p in pages)

        if theme == Theme.DARK:
            accent = '#90CAF9'
            btn_bg, btn_hover = '#2B88D8', '#1f6fb5'
            field_bg = 'rgba(30,30,30,0.95)'
            field_border, field_fg = '#3b3b3b', '#e6e6e6'
            focus_border = '#2B88D8'
            page_bg = '#202020'   # 与 qfluentwidgets 深色窗口底色一致
        else:
            accent = '#0078D4'
            btn_bg, btn_hover = '#0078D4', '#005a9e'
            field_bg = 'rgba(255,255,255,0.95)'
            field_border, field_fg = '#cce4f7', '#1f1f1f'
            focus_border = '#0078D4'
            page_bg = '#f0f4f9'   # 与 qfluentwidgets 浅色窗口底色一致

        # 内容区自己绘制不透明背景，与窗口底色同值：
        # 不再依赖"透明页面透出窗口 paint"（该路径在 Qt6.10+ 无边框 alpha
        # 合成下可能被 DWM 打穿，把窗口后面的内容混进子页面）
        page_bg_rules = ', '.join(pages)

        custom_style = f"""
{page_bg_rules} {{
    background-color: {page_bg};
    border: none;
}}
{scoped('StrongBodyLabel')} {{
    color: {accent};
    font-weight: bold;
    font-size: 17px;
}}
{scoped('PushButton')} {{
    background: {btn_bg};
    color: #fff;
    border-radius: 8px;
    padding: 6px 18px;
    font-weight: 500;
    border: 1px solid transparent;
}}
{scoped('PushButton:hover')} {{
    background: {btn_hover};
    color: #fff;
    border: 1px solid {btn_hover};
}}
{scoped('LineEdit')}, {scoped('PasswordLineEdit')}, {scoped('ComboBox')} {{
    background: {field_bg};
    color: {field_fg};
    border: 2px solid {field_border};
    border-radius: 6px;
    padding: 4px 8px;
}}
{scoped('QAbstractSpinBox')}, {scoped('QSpinBox')} {{
    background: {field_bg};
    color: {field_fg};
    border: 2px solid {field_border};
    border-radius: 6px;
    padding: 4px 8px;
}}
{scoped('LineEdit:focus')}, {scoped('PasswordLineEdit:focus')}, {scoped('ComboBox:focus')} {{
    border: 2px solid {focus_border};
}}
{scoped('QListWidget')} {{
    background: {field_bg};
    border: 2px solid {field_border};
    border-radius: 8px;
    outline: none;
    padding: 4px;
}}
{scoped('QListWidget::item')} {{
    padding: 6px 10px;
    border-radius: 6px;
    color: {field_fg};
}}
{scoped('QListWidget::item:hover')} {{
    background: {btn_hover};
    color: #fff;
}}
{scoped('QListWidget::item:selected')} {{
    background: {btn_bg};
    color: #fff;
}}
{scoped('QTextBrowser')} {{
    background: {field_bg};
    color: {field_fg};
    border: 2px solid {field_border};
    border-radius: 8px;
    padding: 8px;
    selection-background-color: {btn_bg};
}}
"""
        # 直接替换样式，避免多次叠加导致性能与视觉问题
        self.setStyleSheet(custom_style)
