import os
import weakref
from PySide6.QtWidgets import QSystemTrayIcon
from qfluentwidgets import Action, FluentIcon as FIF, SystemTrayMenu
from src import config
from ui.windows.settings_window import SettingsWindow
from src.logging_config import logger
from ui.components import ProfileCard


class Tray(QSystemTrayIcon):
    def __init__(self, parent=None, version: str = "v1.0.0"):
        super().__init__(parent=parent)
        self._version = version
        self.setIcon(parent.windowIcon())
        self.setToolTip('Touda WiFi')

        # 必须先创建 menu，因为 ProfileCard 需要以 menu 为 parent
        self.menu = SystemTrayMenu("touda_wifi", parent=parent)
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

    def _sync_profile_card_size(self):
        """当 ProfileCard 高度变化时同步 SystemTrayMenu 列表项与视图尺寸，避免裁切或出现滚动。"""
        try:
            was_visible = self.menu.isVisible()
            old_h = self.menu.height()
            old_pos = self.menu.pos()

            item = self.menu.view.item(0)
            if item is not None:
                item.setSizeHint(self.profile.size())
            # RoundMenu.adjustSize() 不会重新计算 view 的固定高度，必须先调整 view 尺寸
            self.menu.view.adjustSize()
            self.menu.view.updateGeometries()
            self.menu.adjustSize()
            lay = self.menu.layout()
            if lay is not None:
                lay.activate()
            self.menu.updateGeometry()
            sb = self.menu.view.verticalScrollBar()
            if sb is not None:
                sb.setValue(0)

            if was_visible and self.menu.height() != old_h:
                new_h = self.menu.height()
                scr = self.menu.screen()
                if scr is not None:
                    geo = scr.geometry()
                    # 若菜单已在显示且增高后向下越界，向上平移以保持完整显示
                    if old_pos.y() + new_h > geo.bottom():
                        new_y = max(geo.top() + 4, old_pos.y() + old_h - new_h)
                        self.menu.move(old_pos.x(), new_y)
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
        self.profile.refresh_theme()
        parent = self.parent()
        if parent is not None:
            mode_fn = getattr(parent, "get_traffic_display_mode", None)
            if callable(mode_fn):
                self._traffic_enabled = mode_fn() != "off"
            hidden = parent.isHidden()
            self.actToggleBall.setText("显示悬浮球" if hidden else "隐藏悬浮球")
            self.actToggleBall.setIcon(FIF.VIEW.icon() if hidden else FIF.HIDE.icon())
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
            self._settings_win = SettingsWindow(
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
        except Exception as e:
            logger.exception(f"打开设置窗口失败: {e}")

    def cleanup(self):
        """幂等退出清理：保存位置、停定时器/动画、卸载插件、等待后台线程、释放会话"""
        if self._cleaned_up:
            return
        self._cleaned_up = True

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
                if hasattr(parent, 'get_traffic_show_direct'):
                    ui_updates["traffic_show_direct"] = parent.get_traffic_show_direct()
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
                if hasattr(parent, 'stop_traffic_monitor'):
                    parent.stop_traffic_monitor()
            except Exception:
                logger.exception("停止流量监控异常")

            # 通知所有插件释放资源
            if hasattr(parent, 'pm') and parent.pm is not None:
                parent.pm.shutdown()

        # 等待运行中的后台 QThread 收尾，避免 QThread 析构崩溃
        try:
            from src.touda import wait_bg_tasks
            wait_bg_tasks(timeout_ms=2000)
        except Exception:
            logger.exception("等待后台任务结束异常")

        # 关闭网络会话连接池，释放 socket/内存资源
        try:
            if parent is not None:
                if hasattr(parent, 'wifi') and parent.wifi is not None:
                    parent.wifi.session.close()
                if hasattr(parent, 'webvpn') and parent.webvpn is not None:
                    parent.webvpn.session.close()
        except Exception:
            pass

        # 清理配置文件缓存
        config.CfgParse.clear_cache()
        logger.info('quit')

    def quit(self):
        self.cleanup()
        from PySide6.QtCore import QCoreApplication
        QCoreApplication.instance().quit()


