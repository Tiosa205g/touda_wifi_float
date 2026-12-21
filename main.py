import sys
import os
from pathlib import Path


def _is_source():
    """检测是否为源码运行（而非打包 exe）"""
    return sys.argv[0].endswith('.py')


def _fix_working_dir():
    """将工作目录切换到程序所在目录，确保 os.getcwd() 始终指向正确位置"""
    if _is_source():
        # 源码运行：main.py 所在目录
        exe_dir = os.path.dirname(os.path.abspath(__file__))
    else:
        # Nuitka 打包的 exe
        exe_dir = os.path.dirname(sys.executable)
    os.chdir(exe_dir)


# 在导入业务模块前切换工作目录，否则所有 os.getcwd() 都会跑偏
_fix_working_dir()

# import init
from src.logging_config import logger
from src.config import CfgParse

VERSION = "v1.4.9.3"
CONFIG_DIR = os.path.join(os.getcwd(), "config")
MAIN_CFG = os.path.join(CONFIG_DIR, "main.toml")
LINKS_CFG = os.path.join(CONFIG_DIR, "links.toml")


def init_config():
    new_files = ["main", "account_0", "links"]
    logger.info("检查配置目录...")
    if not os.path.exists("config"):
        logger.info("正在初始化配置...")
        os.mkdir("config")

        for file in new_files:
            Path(f"config/{file}.toml").touch()

        cfg = [CfgParse(f"config/{file}.toml") for file in new_files]
        cfg[0].write("main", "current_account", "0")

        # 写入默认链接
        cfg[2].write("汕大", "汕大官网", "https://www.stu.edu.cn/")
        cfg[2].write("汕大", "教务系统", "https://jw.stu.edu.cn/")
        cfg[2].write("汕大", "mystu", "https://my.stu.edu.cn/")
    else:
        for file in new_files:
            if not os.path.exists(f"config/{file}.toml"):
                Path(f"config/{file}.toml").touch()


def _parse_theme(theme_value: str):
    """将主题字符串(auto/light/dark)转为 Theme 枚举"""
    from ui.theme import parse_theme_mode

    return parse_theme_mode(theme_value)


def _is_admin() -> bool:
    """检查当前进程是否以管理员权限运行"""
    try:
        import ctypes
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def _request_admin_restart():
    """以管理员权限重新启动当前程序（不阻塞等待）"""
    import ctypes
    args = ' '.join(f'"{a}"' for a in sys.argv[1:])
    ctypes.windll.shell32.ShellExecuteW(
        None, "runas", sys.executable, args, None, 1  # SW_SHOWNORMAL
    )
    sys.exit(0)


_SINGLE_INSTANCE_MUTEX = "Local\\ToudaWiFiFloat_SingleInstance"
_SINGLE_INSTANCE_IPC = "ToudaWiFiFloat_IPC"


class _SingleInstanceLock:
    """Windows 命名互斥量单实例锁（支持同会话跨权限检测与重启短暂交接）"""

    def __init__(self, name: str = _SINGLE_INSTANCE_MUTEX):
        self._name = name
        self._handle = None
        self._owned = False
        self._k32 = None

    def acquire(self, wait_ms: int = 500) -> bool:
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            k32.WaitForSingleObject.restype = wintypes.DWORD
            k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
            k32.ReleaseMutex.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            self._k32 = k32

            ERROR_ACCESS_DENIED = 5
            ERROR_ALREADY_EXISTS = 183
            WAIT_OBJECT_0 = 0x00000000
            WAIT_ABANDONED = 0x00000080

            handle = k32.CreateMutexW(None, True, self._name)
            err = ctypes.get_last_error()
            if not handle:
                if err == ERROR_ACCESS_DENIED:
                    # 已有提权实例持有该互斥量
                    return False
                logger.warning(f"创建单实例互斥量失败 (err={err})，跳过单实例限制")
                return True

            if err == ERROR_ALREADY_EXISTS:
                # 兼容提权重启交接：短暂等待旧进程退出释放互斥量
                wait_res = k32.WaitForSingleObject(handle, wait_ms)
                if wait_res not in (WAIT_OBJECT_0, WAIT_ABANDONED):
                    k32.CloseHandle(handle)
                    return False

            self._handle = handle
            self._owned = True
            return True
        except Exception as e:
            logger.warning(f"单实例检测异常，继续启动: {e}")
            return True

    def release(self):
        if self._handle and self._k32:
            try:
                if self._owned:
                    self._k32.ReleaseMutex(self._handle)
                    self._owned = False
                self._k32.CloseHandle(self._handle)
            except Exception:
                pass
            finally:
                self._handle = None


def _notify_existing_instance(server_name: str = _SINGLE_INSTANCE_IPC):
    """尝试通知已运行实例显示主窗口"""
    try:
        from PySide6.QtNetwork import QLocalSocket
        sock = QLocalSocket()
        sock.connectToServer(server_name)
        if sock.waitForConnected(300):
            sock.write(b"show")
            sock.flush()
            sock.waitForBytesWritten(300)
            sock.disconnectFromServer()
    except Exception:
        pass


if __name__ == "__main__":
    argv = sys.argv
    logger.info(f"argv: {argv}")

    init_config()

    # ── 管理员启动检查（开机自启也会弹出 UAC，确保真正以管理员权限运行） ──
    cfg = CfgParse(MAIN_CFG)
    need_admin = str(cfg.get('startup', 'run_as_admin', False)).lower() == 'true'
    if need_admin and not _is_admin() and not _is_source():
        logger.info("检测到管理员启动配置，正在请求提权…")
        _request_admin_restart()

    # ── 单实例检查（放在提权重启之后，避免与自身提权进程互斥） ──
    instance_lock = _SingleInstanceLock()
    if not instance_lock.acquire(wait_ms=500):
        logger.info("检测到已有 Touda WiFi 实例正在运行，尝试唤醒已有窗口并退出")
        _notify_existing_instance()
        sys.exit(0)

    # ── 静默启动标志 ──
    silent_start = str(cfg.get('startup', 'silent', False)).lower() == 'true'
    if silent_start:
        logger.info("静默启动模式：窗口启动后自动隐藏到托盘")

    from PySide6.QtGui import QIcon, QPixmapCache
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import QApplication
    from src.touda import run_bg, start_worker_in_thread
    from src import win_float_ball
    from src.plugin_manager import Manager
    from src.tray import Tray
    from ui.theme import (
        DEFAULT_ACCENT_MODE,
        DEFAULT_COLOR_SCHEME,
        DEFAULT_CUSTOM_ACCENT,
        apply_app_theme,
        get_current_accent_mode,
        get_current_custom_accent,
    )

    app = QApplication()
    app.setQuitOnLastWindowClosed(False)
    # 根据配置一次性应用主题模式（自动/浅色/深色）、主题配色方案与强调色覆盖
    try:
        cfg = CfgParse(MAIN_CFG)
        theme_value = cfg.get("ui", "theme", "auto")
        color_scheme = cfg.get("ui", "color_scheme", DEFAULT_COLOR_SCHEME)
        accent_mode = cfg.get("ui", "accent_mode", DEFAULT_ACCENT_MODE)
        custom_accent = cfg.get("ui", "custom_accent", DEFAULT_CUSTOM_ACCENT)
        applied_mode, applied_scheme = apply_app_theme(
            theme_value,
            color_scheme,
            accent_mode=accent_mode,
            custom_accent=custom_accent,
        )
        logger.info(
            f"应用主题设置: mode={applied_mode}, scheme={applied_scheme}, "
            f"accent_mode={get_current_accent_mode()}, custom_accent={get_current_custom_accent()}"
        )
    except Exception:
        pass
    win = win_float_ball.FloatBall(app.primaryScreen().size(), app, VERSION)
    win.setWindowIcon(QIcon("res/ico/favicon.ico"))
    # 限制 QPixmapCache 大小（默认 10MB → 2MB），减少常驻 bitmap 缓存占用
    QPixmapCache.setCacheLimit(2048)

    win.tray = Tray(win, VERSION)
    win.pm = Manager(
        win.wifi, win.webvpn, VERSION, CONFIG_DIR, MAIN_CFG, LINKS_CFG,
        app=app, parent=win
    )
    win.attach_plugin_manager(win.pm)

    # 后台触发一次轻量网络校时（若 TOTP 插件已禁用但主程序仍使用 WebVPN TOTP 也可受益）
    try:
        from src.totp_utils import TotpClockSync

        if TotpClockSync.is_enabled() and not TotpClockSync.is_synced():
            TotpClockSync.sync_async()
    except Exception:
        pass

    win.wifi.state_update.connect(win.tray.profile.onUpdateState)
    win.wifi.state_update.connect(win.on_state_update)
    win.wifi.state_update.connect(
        lambda state: logger.info(f"校园网状态更新：{state}")
    )
    # 连接到 FloatBall 的槽（主线程接收者）：后台线程发射信号时自动队列化，
    # 避免直连 lambda 在工作线程里操作 UI
    win.wifi.flux_update.connect(win.on_flux_update)

    # 后台执行校园网登录和 WebVPN 登录，不阻塞 UI（根据网络模式决定是否跳过校园网登录）
    from src.network_mode import (
        NETWORK_MODE_AUTO,
        NETWORK_MODE_PROXY_ONLY,
        probe_campus_network_detail,
    )

    net_mode = win.get_network_mode()
    if net_mode == NETWORK_MODE_PROXY_ONLY:
        logger.info("当前为「仅校外代理模式」，启动时跳过校园网登录")
        win.refresh_network_display()
        win.pm.notify_network_env_changed(win.get_network_env())
    elif net_mode == NETWORK_MODE_AUTO:
        def _auto_startup_login():
            probe = probe_campus_network_detail(timeout=2.5)
            if probe.on_campus:
                st = win.wifi.getState(
                    quiet=True,
                    prefetched_html=probe.userflux_body,
                    prefetched_online=probe.online_info,
                )
                if (
                    st.state == "未登录"
                    and getattr(win.wifi, "last_state_ok", True)
                    and win.wifi.name
                    and win.wifi.password
                ):
                    return ("campus", win.wifi.login(logout_first=False))
                return ("campus", True)
            return ("off_campus", False)

        def _on_auto_startup_done(res):
            if isinstance(res, tuple) and res[0] == "off_campus":
                win.set_on_campus_detected(False)
            elif isinstance(res, tuple) and res[0] == "campus":
                win.set_on_campus_detected(True)

        wifi_thread, wifi_worker = run_bg(
            _auto_startup_login, "自动网络探测与校园网登录", _on_auto_startup_done
        )
    else:
        wifi_thread, wifi_worker = start_worker_in_thread(
            lambda: win.wifi.login(logout_first=False), "校园网登录"
        )
    webvpn_thread, webvpn_worker = start_worker_in_thread(
        win.webvpn.autoLogin, "webvpn登录"
    )

    # ── 启动时自动检查更新（根据配置） ──
    try:
        auto_check = str(cfg.get('update', 'auto_check', True)).lower() == 'true'
        if auto_check:
            from PySide6.QtCore import QTimer
            # 延迟3秒再检查，让 UI 先完全加载
            # 检查到新版本后：窗口可见立即弹窗，静默启动待窗口显示后再弹
            QTimer.singleShot(3000, lambda: win.check_update(silent=True))
    except Exception:
        pass

    # ── 本地 IPC：供重复启动时唤醒已隐藏的悬浮球 ──
    ipc_server = QLocalServer(app)
    QLocalServer.removeServer(_SINGLE_INSTANCE_IPC)
    if ipc_server.listen(_SINGLE_INSTANCE_IPC):
        def _on_ipc_connection():
            from PySide6.QtCore import QTimer

            conn = ipc_server.nextPendingConnection()
            if conn is None:
                return
            win.reveal_and_raise()
            win.activateWindow()

            cleaned = [False]

            def _cleanup_conn():
                if cleaned[0]:
                    return
                cleaned[0] = True
                try:
                    if conn.bytesAvailable() > 0:
                        conn.readAll()
                except Exception:
                    pass
                try:
                    conn.disconnectFromServer()
                except Exception:
                    pass
                try:
                    conn.deleteLater()
                except Exception:
                    pass

            def _drain_conn():
                try:
                    if conn.bytesAvailable() > 0:
                        conn.readAll()
                except Exception:
                    pass

            _drain_conn()
            conn.readyRead.connect(_drain_conn)
            conn.disconnected.connect(_cleanup_conn)
            QTimer.singleShot(300, _cleanup_conn)

        ipc_server.newConnection.connect(_on_ipc_connection)

    def _on_app_about_to_quit():
        try:
            ipc_server.close()
        except Exception:
            pass
        instance_lock.release()
        try:
            win.tray.cleanup()
        except Exception:
            logger.exception("退出清理异常")

    app.aboutToQuit.connect(_on_app_about_to_quit)

    win.show()

    if silent_start:
        # 静默启动：窗口显示后立即隐藏到系统托盘
        win.setHidden(True)

    # 首次使用且尚未配置校园网账号时，直接打开设置引导界面
    try:
        from PySide6.QtCore import QTimer
        from ui.windows.settings_window import is_first_run_guide_needed

        if is_first_run_guide_needed(CONFIG_DIR) and not silent_start:
            QTimer.singleShot(0, lambda: win.tray.open_settings("guideInterface"))
    except Exception:
        logger.exception("检查首次引导状态异常")

    # 启动 15 秒后执行一次轻量级内存回收，释放启动预热期的瞬时页
    try:
        from PySide6.QtCore import QTimer
        from src.memory_utils import reclaim_memory

        QTimer.singleShot(
            15000,
            lambda: reclaim_memory(
                active_skin_ids=(win.get_skin_id(),),
                clear_pixmap_cache=False,
                trim_working_set=True,
            ),
        )
    except Exception:
        pass

    try:
        app.exec()
    finally:
        instance_lock.release()
