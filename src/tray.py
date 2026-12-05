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

    def onMenuShow(self):
        self.menu.setFocus()
        self.profile.refresh_theme()
        parent = self.parent()
        if parent is not None:
            hidden = parent.isHidden()
            self.actToggleBall.setText("显示悬浮球" if hidden else "隐藏悬浮球")
            self.actToggleBall.setIcon(FIF.VIEW.icon() if hidden else FIF.HIDE.icon())

    def _toggle_ball_visibility(self):
        parent = self.parent()
        if parent is not None:
            parent.setHidden(not parent.isHidden())

    def _refresh_wifi(self):
        parent = self.parent()
        timer = getattr(parent, "update_timer", None)
        if timer is not None:
            timer.update()
    def toggle(self, reason):
        
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.parent().setHidden(not self.parent().isHidden())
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
            try:
                if hasattr(parent, 'get_save_position'):
                    x, y = parent.get_save_position()
                else:
                    x, y = parent.geometry().x(), parent.geometry().y()
                mainc = config.CfgParse(os.path.join(os.getcwd(), "config", "main.toml"))
                mainc.write('main', 'x', x, reload_first=False)
                mainc.write('main', 'y', y, reload_first=False)
                if hasattr(parent, 'get_skin_id'):
                    mainc.write('ui', 'skin', parent.get_skin_id(), reload_first=False)
                if hasattr(parent, 'is_edge_snap_enabled'):
                    mainc.write('ui', 'edge_snap', parent.is_edge_snap_enabled(), reload_first=False)
                if hasattr(parent, 'is_edge_auto_hide_enabled'):
                    mainc.write('ui', 'edge_auto_hide', parent.is_edge_auto_hide_enabled(), reload_first=False)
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


