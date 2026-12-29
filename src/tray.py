import ctypes
import os
import sys
import weakref
from PySide6.QtCore import QMargins, QPoint, QRect, QSize, Qt
from PySide6.QtGui import QCursor, QGuiApplication, QIcon
from PySide6.QtWidgets import QSystemTrayIcon
from qfluentwidgets import Action, FluentIcon as FIF, SystemTrayMenu
from src import config
from src.logging_config import logger
from ui.components import ProfileCard
from ui.theme import is_windows_taskbar_dark, make_tinted_icon

# 延迟导入 SettingsWindow：未打开设置窗口时不预加载整个设置/引导模块（保留同名属性兼容单测 patch）
SettingsWindow = None


class TrayMenu(SystemTrayMenu):
    """系统托盘菜单：始终置顶并自动避让任务栏与屏幕四边，避免被任务栏遮挡。"""

    def __init__(self, title: str = "", parent=None, tray_rect_provider=None):
        super().__init__(title, parent=parent)
        self._tray_rect_provider = tray_rect_provider
        self.setWindowFlags(self.windowFlags() | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

    def _sync_view_size(self):
        """重置 view 最小尺寸与分隔线缓存宽度，使动态文案变短后托盘菜单能正常收缩。"""
        separators = []
        for i in range(self.view.count()):
            it = self.view.item(i)
            if it is not None and it.data(Qt.DecorationRole) == "seperator":
                separators.append(it)
                it.setSizeHint(QSize(1, it.sizeHint().height() or 9))
        self.view.setMinimumSize(0, 0)
        self.view.adjustSize()
        m = self.view.viewportMargins()
        sep_w = max(1, self.view.width() - m.left() - m.right())
        for it in separators:
            it.setSizeHint(QSize(sep_w, it.sizeHint().height() or 9))
        self.view.updateGeometries()

    def adjustSize(self):
        self._sync_view_size()
        super().adjustSize()
        lay = self.layout()
        if lay is not None:
            lay.activate()

    def _target_screen(self):
        geo = self.geometry()
        scr = QGuiApplication.screenAt(geo.center())
        if scr is None:
            scr = QGuiApplication.screenAt(self.pos())
        if scr is None:
            scr = self.screen()
        if scr is None:
            scr = QGuiApplication.screenAt(QCursor.pos())
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        return scr

    def _safe_screen_rect(self, screen=None) -> QRect:
        """返回排除任务栏后的可用工作区；兼容任务栏自动隐藏场景。"""
        scr = screen or self._target_screen()
        if scr is None:
            return QRect()
        full = scr.geometry()
        avail = QRect(scr.availableGeometry())

        # 当系统任务栏开启“自动隐藏”时 availableGeometry 往往等于完整屏幕，
        # 若托盘图标紧贴某条屏幕边缘，进一步避让该边缘的托盘/任务栏区域。
        if callable(self._tray_rect_provider):
            try:
                tray_rect = self._tray_rect_provider()
            except Exception:
                tray_rect = QRect()
            if (
                isinstance(tray_rect, QRect)
                and tray_rect.isValid()
                and not tray_rect.isEmpty()
                and full.intersects(tray_rect)
            ):
                if (
                    avail.bottom() >= full.bottom() - 2
                    and tray_rect.bottom() >= full.bottom() - 2
                    and tray_rect.height() < full.height() // 3
                ):
                    avail.setBottom(min(avail.bottom(), tray_rect.top() - 1))
                elif (
                    avail.top() <= full.top() + 2
                    and tray_rect.top() <= full.top() + 2
                    and tray_rect.height() < full.height() // 3
                ):
                    avail.setTop(max(avail.top(), tray_rect.bottom() + 1))
                elif (
                    avail.right() >= full.right() - 2
                    and tray_rect.right() >= full.right() - 2
                    and tray_rect.width() < full.width() // 3
                ):
                    avail.setRight(min(avail.right(), tray_rect.left() - 1))
                elif (
                    avail.left() <= full.left() + 2
                    and tray_rect.left() <= full.left() + 2
                    and tray_rect.width() < full.width() // 3
                ):
                    avail.setLeft(max(avail.left(), tray_rect.right() + 1))
        return avail

    def clamp_to_available_screen(self, margin: int = 4, screen=None) -> QPoint:
        """按菜单实际可见主体（扣除阴影外边距）将位置钳制在可用工作区内。"""
        avail = self._safe_screen_rect(screen)
        if not avail.isValid() or avail.isEmpty():
            return self.pos()

        if self.width() <= 0 or self.height() <= 0:
            self.adjustSize()

        lay = self.layout()
        m = lay.contentsMargins() if lay is not None else QMargins(0, 0, 0, 0)
        vis_w = max(1, self.width() - m.left() - m.right())
        vis_h = max(1, self.height() - m.top() - m.bottom())

        min_x = avail.left() + margin - m.left()
        max_x = max(min_x, avail.right() - margin - vis_w - m.left() + 1)
        min_y = avail.top() + margin - m.top()
        max_y = max(min_y, avail.bottom() - margin - vis_h - m.top() + 1)

        pos = self.pos()
        target = QPoint(
            max(min_x, min(pos.x(), max_x)),
            max(min_y, min(pos.y(), max_y)),
        )
        if target != pos:
            self.move(target)
        return target

    def _ensure_topmost(self):
        self.raise_()
        if sys.platform != "win32" or not self.testAttribute(Qt.WA_WState_Created):
            return
        try:
            hwnd = int(self.winId())
            if hwnd:
                HWND_TOPMOST = -1
                SWP_NOSIZE = 0x0001
                SWP_NOMOVE = 0x0002
                SWP_NOACTIVATE = 0x0010
                ctypes.windll.user32.SetWindowPos(
                    hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
                )
        except Exception:
            pass

    def showEvent(self, event):
        super().showEvent(event)
        self.clamp_to_available_screen()
        self._ensure_topmost()


class Tray(QSystemTrayIcon):
    def __init__(self, parent=None, version: str = "v1.0.0"):
        super().__init__(parent=parent)
        self._version = version
        self._icon_path = "res/ico/favicon.ico"
        self._theme_icon_cbs: list[tuple[object, object]] = []
        self.refresh_tray_icon()
        self.setToolTip('Touda WiFi')

        # 必须先创建 menu，因为 ProfileCard 需要以 menu 为 parent
        self.menu = TrayMenu("touda_wifi", parent=parent, tray_rect_provider=self.geometry)
        self.profile = ProfileCard("res/ico/favicon.ico", "未登录校园网", "暂未连接到校园网", version, parent=self.menu)
        self.menu.addWidget(self.profile, selectable=False)
        self.menu.aboutToShow.connect(self.onMenuShow)
        self.menu.addSeparator()

        self.actToggleBall = Action(FIF.HIDE, "隐藏悬浮球", triggered=self._toggle_ball_visibility)
        self.actRefresh = Action(FIF.SYNC, "立即刷新状态", triggered=self._refresh_wifi)
        self.actSettings = Action(FIF.SETTING, "设置与引导", triggered=lambda: self.open_settings())
        self.menu.addActions([self.actToggleBall, self.actRefresh, self.actSettings])

        self.menu.addSeparator()
        self.actQuit = Action(FIF.POWER_BUTTON, "退出程序", triggered=self.quit)
        self.menu.addAction(self.actQuit)
        self.activated.connect(self.toggle)

        self.setContextMenu(self.menu)

        self.show()
        logger.info('托盘创建完毕')
        self._settings_win = None
        self._cleaned_up = False
        self._last_traffic = None
        self._traffic_enabled = True
        self._connect_icon_theme_watchers()

    def _connect_icon_theme_watchers(self):
        """弱引用监听系统色彩方案与全局主题变更，实时刷新任务栏托盘图标深浅反色。"""
        weak_self = weakref.ref(self)

        def _on_changed(*_):
            obj = weak_self()
            if obj is None:
                return
            try:
                obj.refresh_tray_icon()
            except RuntimeError:
                pass

        try:
            hints = QGuiApplication.styleHints()
            sig = getattr(hints, "colorSchemeChanged", None)
            if sig is not None:
                sig.connect(_on_changed)
                self._theme_icon_cbs.append((sig, _on_changed))
        except Exception:
            pass
        try:
            from qfluentwidgets.common.config import qconfig

            qconfig.themeChanged.connect(_on_changed)
            self._theme_icon_cbs.append((qconfig.themeChanged, _on_changed))
        except Exception:
            pass

    def _disconnect_icon_theme_watchers(self):
        for sig, cb in list(getattr(self, "_theme_icon_cbs", ())):
            try:
                sig.disconnect(cb)
            except Exception:
                pass
        if hasattr(self, "_theme_icon_cbs"):
            self._theme_icon_cbs.clear()

    def refresh_tray_icon(self):
        """按 Windows 任务栏深浅色自适应重着色系统托盘图标。"""
        dark_tb = is_windows_taskbar_dark()
        tint_color = "#ffffff" if dark_tb else "#1a1f2c"
        src = None
        if os.path.exists(self._icon_path):
            src = self._icon_path
        else:
            parent = self.parent()
            if parent is not None and not parent.windowIcon().isNull():
                src = parent.windowIcon()
        if src is not None:
            tinted = make_tinted_icon(src, tint_color)
            if not tinted.isNull():
                self.setIcon(tinted)
                return
        parent = self.parent()
        if parent is not None and not parent.windowIcon().isNull():
            self.setIcon(parent.windowIcon())

    def _sync_profile_card_size(self):
        """当 ProfileCard 高度变化时同步 SystemTrayMenu 列表项与视图尺寸，避免裁切或出现滚动。"""
        try:
            was_visible = self.menu.isVisible()
            old_h = self.menu.height()

            item = self.menu.view.item(0)
            if item is not None:
                item.setSizeHint(self.profile.size())
            # RoundMenu.adjustSize() 不会重新计算 view 的固定高度，先通过 TrayMenu.adjustSize() 同步 view 与布局
            self.menu.adjustSize()
            self.menu.updateGeometry()
            sb = self.menu.view.verticalScrollBar()
            if sb is not None:
                sb.setValue(0)

            if was_visible and self.menu.height() != old_h:
                self.menu.clamp_to_available_screen()
        except Exception:
            pass

    def set_traffic_enabled(self, enabled: bool):
        self._traffic_enabled = bool(enabled)
        if self.profile.onUpdateTraffic(self._last_traffic, enabled=self._traffic_enabled):
            self._sync_profile_card_size()

    def on_traffic_update(self, snapshot):
        self._last_traffic = snapshot
        if self.menu.isVisible():
            if self.profile.onUpdateTraffic(snapshot, enabled=self._traffic_enabled):
                self._sync_profile_card_size()
        elif self._traffic_enabled:
            has_proxy = bool(snapshot is not None and snapshot.proxy is not None and snapshot.proxy.enabled)
            if has_proxy != getattr(self.profile, "_has_proxy_traffic", False):
                if self.profile.onUpdateTraffic(snapshot, enabled=True):
                    self._sync_profile_card_size()

    def onMenuShow(self):
        self.menu.setFocus()
        self.refresh_tray_icon()
        self.profile.refresh_theme()
        parent = self.parent()
        if parent is not None:
            mode_fn = getattr(parent, "get_traffic_display_mode", None)
            if callable(mode_fn):
                self._traffic_enabled = mode_fn() != "off"
            hidden = parent.isHidden()
            if hidden:
                fs_hidden_fn = getattr(parent, "is_fullscreen_hidden", None)
                is_fs_hidden = bool(callable(fs_hidden_fn) and fs_hidden_fn())
                self.actToggleBall.setText(
                    "显示悬浮球（全屏已隐藏）" if is_fs_hidden else "显示悬浮球"
                )
                self.actToggleBall.setIcon(FIF.VIEW)
            else:
                self.actToggleBall.setText("隐藏悬浮球")
                self.actToggleBall.setIcon(FIF.HIDE)
        try:
            self.menu.view.viewport().update()
        except Exception:
            pass
        self.profile.onUpdateTraffic(self._last_traffic, enabled=self._traffic_enabled)
        self._sync_profile_card_size()

    def _toggle_ball_visibility(self):
        parent = self.parent()
        if parent is not None:
            if parent.isHidden():
                if hasattr(parent, "reveal_and_raise"):
                    parent.reveal_and_raise()
                else:
                    parent.setHidden(False)
            else:
                parent.setHidden(True)

    def _refresh_wifi(self):
        parent = self.parent()
        timer = getattr(parent, "update_timer", None)
        if timer is not None:
            timer.update(manual=True)

    def toggle(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_ball_visibility()
    def open_settings(self, initial_tab: str | None = None):
        # 安全地打开设置窗口：处理已删除的 Qt 对象引用
        win = self._settings_win
        if win is not None:
            try:
                if win.isVisible():
                    if initial_tab and hasattr(win, 'navigate_to'):
                        win.navigate_to(initial_tab)
                    if win.isMinimized():
                        win.showNormal()
                    win.raise_()
                    win.activateWindow()
                    return
            except RuntimeError:
                # C++ 对象已被删除，清空引用以便重新创建
                self._settings_win = None

        # 创建新的设置窗口，并在销毁时自动清理引用
        try:
            # 传入插件管理器与宿主悬浮球，供「插件」页及设置即时生效使用
            host = self.parent()
            pm = getattr(host, 'pm', None)
            win_cls = SettingsWindow
            if win_cls is None:
                from ui.windows.settings_window import SettingsWindow as win_cls
            self._settings_win = win_cls(
                version=self._version, pm=pm, host=host, initial_tab=initial_tab
            )
            # 窗口关闭并删除后，自动将引用置空，避免悬空对象
            # 使用弱引用避免 lambda 强捕获 self 导致引用循环
            weak_self = weakref.ref(self)
            try:
                self._settings_win.destroyed.connect(
                    lambda _, ws=weak_self: ws() is not None and setattr(ws(), '_settings_win', None)
                )
            except Exception:
                pass
            self._settings_win.show()
            self._settings_win.raise_()
            self._settings_win.activateWindow()
        except Exception as e:
            logger.exception(f"打开设置窗口失败: {e}")

    def cleanup(self):
        """幂等退出清理：保存位置、停定时器/动画、卸载插件、等待后台线程、释放会话"""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._disconnect_icon_theme_watchers()

        parent = self.parent()
        if parent is not None:
            save_timer = getattr(parent, "_save_pos_timer", None)
            if save_timer is not None:
                try:
                    save_timer.stop()
                except Exception:
                    pass
            try:
                if hasattr(parent, 'get_save_position'):
                    x, y = parent.get_save_position()
                else:
                    x, y = parent.geometry().x(), parent.geometry().y()
                mainc = config.CfgParse(os.path.join(os.getcwd(), "config", "main.toml"))
                updates = {"main": {"x": int(x), "y": int(y)}}
                ui_updates = {}
                if hasattr(parent, 'get_skin_id'):
                    ui_updates["skin"] = parent.get_skin_id()
                if hasattr(parent, 'is_edge_snap_enabled'):
                    ui_updates["edge_snap"] = parent.is_edge_snap_enabled()
                if hasattr(parent, 'is_edge_auto_hide_enabled'):
                    ui_updates["edge_auto_hide"] = parent.is_edge_auto_hide_enabled()
                if hasattr(parent, 'get_traffic_display_mode'):
                    ui_updates["traffic_display"] = parent.get_traffic_display_mode()
                if hasattr(parent, 'get_fullscreen_hide_mode'):
                    ui_updates["fullscreen_hide_mode"] = parent.get_fullscreen_hide_mode()
                if hasattr(parent, 'get_fullscreen_hide_apps'):
                    ui_updates["fullscreen_hide_apps"] = parent.get_fullscreen_hide_apps()
                if ui_updates:
                    updates["ui"] = ui_updates
                mainc.write_many(updates, reload_first=False)
            except Exception:
                logger.exception("保存悬浮球位置失败")

            # 先停轮询定时器与波浪动画，避免退出阶段继续派发新任务
            try:
                if hasattr(parent, 'update_timer') and parent.update_timer is not None:
                    parent.update_timer.stop()
            except Exception:
                pass
            try:
                if hasattr(parent, 'ui') and parent.ui.waterBall is not None:
                    parent.ui.waterBall.stop_animation()
            except Exception:
                pass

            # 必须在卸载插件前停止流量监控线程与浮窗，防止采集线程与插件清理竞争
            try:
                if hasattr(parent, 'stop_fullscreen_monitor'):
                    parent.stop_fullscreen_monitor()
            except Exception:
                logger.exception("停止全屏监控异常")

            try:
                if hasattr(parent, 'stop_traffic_monitor'):
                    parent.stop_traffic_monitor()
            except Exception:
                logger.exception("停止流量监控异常")

            # 关闭可能打开的更新弹窗
            upd_dlg = getattr(parent, "_update_dialog", None)
            if upd_dlg is not None:
                try:
                    upd_dlg.close()
                except Exception:
                    pass
                parent._update_dialog = None

            # 通知所有插件释放资源
            if hasattr(parent, 'pm') and parent.pm is not None:
                parent.pm.shutdown()

        # 等待运行中的后台 QThread 收尾，避免 QThread 析构崩溃
        try:
            from src.touda import wait_bg_tasks
            wait_bg_tasks(timeout_ms=2000)
        except Exception:
            logger.exception("等待后台任务结束异常")

        # 关闭网络会话连接池，释放 socket/内存资源（优先非阻塞 close，避免退出时与卡住线程竞争）
        try:
            if parent is not None:
                for attr in ('wifi', 'webvpn'):
                    client = getattr(parent, attr, None)
                    if client is None:
                        continue
                    close_fn = getattr(client, 'close', None)
                    if callable(close_fn):
                        close_fn()
                    else:
                        sess = getattr(client, 'session', None)
                        if sess is not None:
                            sess.close()
        except Exception:
            pass

        # 清理配置文件缓存
        config.CfgParse.clear_cache()
        logger.info('quit')

    def quit(self):
        self.cleanup()
        from PySide6.QtCore import QCoreApplication
        QCoreApplication.instance().quit()


