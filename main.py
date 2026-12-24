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
_SINGLE_INSTANCE_WAKE_EVENT = "Local\\ToudaWiFiFloat_WakeEvent"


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


def _create_wake_security_descriptor(sddl_candidates: tuple[str, ...]):
    """构建跨权限同会话内核对象安全描述符，调用方需使用 LocalFree 释放返回的指针。"""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    for sddl in sddl_candidates:
        sd = wintypes.LPVOID()
        if advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(sd), None
        ) and sd.value:
            return sd
    return None


def _win32_setup_wake_apis():
    """配置单实例唤醒所需的 Win32 kernel32 API 签名（确保 64 位句柄安全）。"""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenEventW.restype = wintypes.HANDLE
    k32.SetEvent.argtypes = [wintypes.HANDLE]
    k32.SetEvent.restype = wintypes.BOOL
    k32.ResetEvent.argtypes = [wintypes.HANDLE]
    k32.ResetEvent.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    k32.WaitForMultipleObjects.restype = wintypes.DWORD
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.LocalFree.argtypes = [wintypes.HLOCAL]
    k32.LocalFree.restype = wintypes.HLOCAL
    k32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
    ]
    k32.CreateNamedPipeW.restype = wintypes.HANDLE
    k32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    k32.ConnectNamedPipe.restype = wintypes.BOOL
    k32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    k32.DisconnectNamedPipe.restype = wintypes.BOOL
    k32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.PeekNamedPipe.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    k32.ReadFile.restype = wintypes.BOOL
    k32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    k32.WriteFile.restype = wintypes.BOOL
    k32.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
    k32.WaitNamedPipeW.restype = wintypes.BOOL
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.GetOverlappedResult.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    k32.GetOverlappedResult.restype = wintypes.BOOL
    if hasattr(k32, "CancelIoEx"):
        k32.CancelIoEx.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        k32.CancelIoEx.restype = wintypes.BOOL
    return k32


class _SingleInstanceWakeServer:
    """后台守护线程监听 Win32 命名事件与重叠命名管道（完全脱离 Qt 主线程 I/O）。"""

    _EVENT_SDDLS = (
        "D:(A;;0x001F0003;;;BA)(A;;0x001F0003;;;SY)(A;;0x001F0003;;;OW)(A;;0x0002;;;AU)S:(ML;;NW;;;LW)",
        "D:(A;;0x001F0003;;;BA)(A;;0x001F0003;;;SY)(A;;0x001F0003;;;OW)(A;;0x0002;;;AU)",
    )
    _PIPE_SDDLS = (
        "D:(A;;GA;;;BA)(A;;GA;;;SY)(A;;GA;;;OW)(A;;GW;;;AU)S:(ML;;NW;;;LW)",
        "D:(A;;GA;;;BA)(A;;GA;;;SY)(A;;GA;;;OW)(A;;GW;;;AU)",
    )

    def __init__(
        self,
        on_wake,
        event_name: str = _SINGLE_INSTANCE_WAKE_EVENT,
        pipe_name: str | None = _SINGLE_INSTANCE_IPC,
    ):
        self._on_wake = on_wake
        self._event_name = event_name
        self._pipe_name = pipe_name
        self._k32 = None
        self._wake_event = None
        self._stop_event = None
        self._pipe_handle = None
        self._pipe_event = None
        self._read_event = None
        self._thread = None
        self._stopping = False

    def start(self) -> bool:
        if sys.platform != "win32" or self._thread is not None:
            return False
        try:
            import ctypes
            import threading
            from ctypes import wintypes

            class _SECURITY_ATTRIBUTES(ctypes.Structure):
                _fields_ = [
                    ("nLength", wintypes.DWORD),
                    ("lpSecurityDescriptor", wintypes.LPVOID),
                    ("bInheritHandle", wintypes.BOOL),
                ]

            k32 = _win32_setup_wake_apis()
            self._k32 = k32
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
            PIPE_ACCESS_INBOUND = 0x00000001
            FILE_FLAG_OVERLAPPED = 0x40000000
            PIPE_TYPE_BYTE = 0x00000000
            PIPE_READMODE_BYTE = 0x00000000
            PIPE_WAIT = 0x00000000

            stop_ev = k32.CreateEventW(None, True, False, None)
            if not stop_ev:
                logger.warning("创建单实例唤醒停止事件失败")
                return False
            self._stop_event = stop_ev

            ev_sd = _create_wake_security_descriptor(self._EVENT_SDDLS)
            try:
                ev_sa = (
                    _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), ev_sd, False)
                    if ev_sd is not None
                    else None
                )
                wake_ev = k32.CreateEventW(
                    ctypes.byref(ev_sa) if ev_sa is not None else None,
                    False,
                    False,
                    self._event_name,
                )
            finally:
                if ev_sd is not None and ev_sd.value:
                    k32.LocalFree(ev_sd)

            if not wake_ev:
                logger.warning(
                    f"创建单实例唤醒命名事件失败 (err={ctypes.get_last_error()})"
                )
                k32.CloseHandle(stop_ev)
                self._stop_event = None
                return False
            self._wake_event = wake_ev

            # 可选兼容旧版客户端通过命名管道发送 "show"
            if self._pipe_name:
                pipe_sd = _create_wake_security_descriptor(self._PIPE_SDDLS)
                try:
                    pipe_sa = (
                        _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), pipe_sd, False)
                        if pipe_sd is not None
                        else None
                    )
                    pipe_path = f"\\\\.\\pipe\\{self._pipe_name}"
                    h_pipe = k32.CreateNamedPipeW(
                        pipe_path,
                        PIPE_ACCESS_INBOUND | FILE_FLAG_OVERLAPPED,
                        PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT,
                        1,
                        0,
                        512,
                        0,
                        ctypes.byref(pipe_sa) if pipe_sa is not None else None,
                    )
                finally:
                    if pipe_sd is not None and pipe_sd.value:
                        k32.LocalFree(pipe_sd)

                if h_pipe and h_pipe != INVALID_HANDLE_VALUE:
                    pipe_ev = k32.CreateEventW(None, True, False, None)
                    read_ev = k32.CreateEventW(None, True, False, None)
                    if pipe_ev and read_ev:
                        self._pipe_handle = h_pipe
                        self._pipe_event = pipe_ev
                        self._read_event = read_ev
                    else:
                        if pipe_ev:
                            k32.CloseHandle(pipe_ev)
                        if read_ev:
                            k32.CloseHandle(read_ev)
                        k32.CloseHandle(h_pipe)
                else:
                    logger.debug(
                        f"创建兼容唤醒命名管道失败 (err={ctypes.get_last_error()})，仅使用命名事件"
                    )

            self._stopping = False
            self._thread = threading.Thread(
                target=self._run,
                name="ToudaSingleInstanceWake",
                daemon=True,
            )
            self._thread.start()
            return True
        except Exception as e:
            logger.warning(f"启动单实例唤醒监听异常: {e}")
            self.stop(timeout=0.1)
            return False

    def _emit_wake(self):
        cb = self._on_wake
        if self._stopping or not callable(cb):
            return
        try:
            cb()
        except Exception:
            logger.debug("处理单实例唤醒回调异常", exc_info=True)

    def _run(self):
        import ctypes
        from ctypes import wintypes

        class _OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_size_t),
                ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        k32 = self._k32
        WAIT_OBJECT_0 = 0x00000000
        WAIT_FAILED = 0xFFFFFFFF
        INFINITE = 0xFFFFFFFF
        ERROR_IO_PENDING = 997
        ERROR_PIPE_CONNECTED = 535

        conn_ov = _OVERLAPPED()
        read_ov = _OVERLAPPED()
        read_buf = ctypes.create_string_buffer(256)
        pipe_armed = False

        def _reset_ov(ov_obj, ev_handle):
            ov_obj.Internal = 0
            ov_obj.InternalHigh = 0
            ov_obj.Offset = 0
            ov_obj.OffsetHigh = 0
            ov_obj.hEvent = ev_handle

        def _drain_and_disconnect():
            h_pipe = self._pipe_handle
            if not h_pipe:
                return
            try:
                avail = wintypes.DWORD(0)
                if k32.PeekNamedPipe(h_pipe, None, 0, None, ctypes.byref(avail), None) and avail.value > 0:
                    to_read = min(int(avail.value), 256)
                    bytes_read = wintypes.DWORD(0)
                    k32.ResetEvent(self._read_event)
                    _reset_ov(read_ov, self._read_event)
                    ok = k32.ReadFile(
                        h_pipe,
                        read_buf,
                        to_read,
                        ctypes.byref(bytes_read),
                        ctypes.byref(read_ov),
                    )
                    if not ok and ctypes.get_last_error() == ERROR_IO_PENDING:
                        wr = k32.WaitForSingleObject(self._read_event, 50)
                        if wr != WAIT_OBJECT_0 and hasattr(k32, "CancelIoEx"):
                            k32.CancelIoEx(h_pipe, ctypes.byref(read_ov))
                            k32.WaitForSingleObject(self._read_event, 50)
            except Exception:
                pass
            try:
                k32.DisconnectNamedPipe(h_pipe)
            except Exception:
                pass

        def _arm_pipe() -> bool:
            nonlocal pipe_armed
            h_pipe = self._pipe_handle
            if not h_pipe or self._stopping:
                pipe_armed = False
                return False
            for _ in range(8):
                if self._stopping or k32.WaitForSingleObject(self._stop_event, 0) == WAIT_OBJECT_0:
                    pipe_armed = False
                    return False
                k32.ResetEvent(self._pipe_event)
                _reset_ov(conn_ov, self._pipe_event)
                connected = k32.ConnectNamedPipe(h_pipe, ctypes.byref(conn_ov))
                if connected:
                    _drain_and_disconnect()
                    self._emit_wake()
                    continue
                err = ctypes.get_last_error()
                if err == ERROR_IO_PENDING:
                    pipe_armed = True
                    return True
                if err == ERROR_PIPE_CONNECTED:
                    _drain_and_disconnect()
                    self._emit_wake()
                    continue
                # 异常错误时停用兼容管道，保留命名事件继续工作
                pipe_armed = False
                return False
            pipe_armed = False
            return False

        if self._pipe_handle:
            _arm_pipe()

        while not self._stopping:
            handles_list = [self._stop_event, self._wake_event]
            if pipe_armed and self._pipe_event:
                handles_list.append(self._pipe_event)
            count = len(handles_list)
            arr = (wintypes.HANDLE * count)(*handles_list)
            res = k32.WaitForMultipleObjects(count, arr, False, INFINITE)
            if res == WAIT_FAILED or self._stopping:
                break
            idx = res - WAIT_OBJECT_0
            if idx == 0:
                break
            if idx == 1:
                self._emit_wake()
            elif idx == 2 and pipe_armed and self._pipe_handle:
                transferred = wintypes.DWORD(0)
                pipe_armed = False
                ok = k32.GetOverlappedResult(
                    self._pipe_handle,
                    ctypes.byref(conn_ov),
                    ctypes.byref(transferred),
                    False,
                )
                if ok:
                    _drain_and_disconnect()
                    self._emit_wake()
                else:
                    try:
                        k32.DisconnectNamedPipe(self._pipe_handle)
                    except Exception:
                        pass
                _arm_pipe()

        if pipe_armed and self._pipe_handle and hasattr(k32, "CancelIoEx"):
            try:
                k32.CancelIoEx(self._pipe_handle, ctypes.byref(conn_ov))
                k32.WaitForSingleObject(self._pipe_event, 50)
            except Exception:
                pass

    def stop(self, timeout: float = 0.3):
        self._stopping = True
        k32 = self._k32
        if k32 is not None:
            if self._stop_event:
                try:
                    k32.SetEvent(self._stop_event)
                except Exception:
                    pass
            if self._pipe_handle and hasattr(k32, "CancelIoEx"):
                try:
                    k32.CancelIoEx(self._pipe_handle, None)
                except Exception:
                    pass

        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            import threading

            if thread is not threading.current_thread():
                try:
                    thread.join(timeout=max(0.05, float(timeout)))
                except Exception:
                    pass

        if thread is not None and thread.is_alive():
            return

        if k32 is not None:
            for attr in ("_pipe_handle", "_read_event", "_pipe_event", "_wake_event", "_stop_event"):
                h = getattr(self, attr, None)
                setattr(self, attr, None)
                if h:
                    try:
                        k32.CloseHandle(h)
                    except Exception:
                        pass


def _notify_existing_instance(
    server_name: str = _SINGLE_INSTANCE_IPC,
    event_name: str = _SINGLE_INSTANCE_WAKE_EVENT,
) -> bool:
    """尝试通知已运行实例显示主窗口（首选纯 Win32 命名事件，回退非阻塞重叠管道）。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        k32 = _win32_setup_wake_apis()
        EVENT_MODIFY_STATE = 0x0002

        # 1. 首选路径：纯 Win32 命名事件，微秒级返回、零阻塞风险
        h_ev = k32.OpenEventW(EVENT_MODIFY_STATE, False, event_name)
        if h_ev:
            try:
                return bool(k32.SetEvent(h_ev))
            finally:
                k32.CloseHandle(h_ev)

        # 2. 兼容回退：已运行实例为旧版 exe（仅监听命名管道）
        if not server_name:
            return False
        pipe_path = f"\\\\.\\pipe\\{server_name}"
        if not k32.WaitNamedPipeW(pipe_path, 150):
            return False

        GENERIC_WRITE = 0x40000000
        OPEN_EXISTING = 3
        FILE_FLAG_OVERLAPPED = 0x40000000
        ERROR_IO_PENDING = 997
        WAIT_OBJECT_0 = 0x00000000
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        h_pipe = k32.CreateFileW(
            pipe_path,
            GENERIC_WRITE,
            0,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED,
            None,
        )
        if not h_pipe or h_pipe == INVALID_HANDLE_VALUE:
            return False

        class _OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_size_t),
                ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        ov_ev = k32.CreateEventW(None, True, False, None)
        if not ov_ev:
            k32.CloseHandle(h_pipe)
            return False
        try:
            payload = ctypes.create_string_buffer(b"show", 4)
            ov = _OVERLAPPED()
            ov.hEvent = ov_ev
            written = wintypes.DWORD(0)
            ok = k32.WriteFile(
                h_pipe,
                payload,
                4,
                ctypes.byref(written),
                ctypes.byref(ov),
            )
            if ok:
                return True
            err = ctypes.get_last_error()
            # 服务端在 ConnectNamedPipe 完成后可能已触发唤醒并立即断开管道
            if err in (109, 232, 233):  # ERROR_BROKEN_PIPE / ERROR_NO_DATA / ERROR_PIPE_NOT_CONNECTED
                return True
            if err == ERROR_IO_PENDING:
                wr = k32.WaitForSingleObject(ov_ev, 150)
                if wr == WAIT_OBJECT_0:
                    if k32.GetOverlappedResult(
                        h_pipe, ctypes.byref(ov), ctypes.byref(written), False
                    ):
                        return True
                    return ctypes.get_last_error() in (109, 232, 233)
                if hasattr(k32, "CancelIoEx"):
                    k32.CancelIoEx(h_pipe, ctypes.byref(ov))
                    k32.WaitForSingleObject(ov_ev, 50)
            return False
        finally:
            k32.CloseHandle(ov_ev)
            k32.CloseHandle(h_pipe)
    except Exception:
        return False


def _ensure_topmost_no_activate(win):
    """在 Windows 上以 SWP_NOACTIVATE 置顶窗口，避免强制抢占焦点引发锁死。"""
    if sys.platform != "win32":
        return
    try:
        from PySide6.QtCore import Qt

        if not win.testAttribute(Qt.WA_WState_Created):
            return
        hwnd = int(win.winId())
        if hwnd:
            import ctypes

            HWND_TOPMOST = -1
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOACTIVATE = 0x0010
            ctypes.windll.user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
    except Exception:
        pass


def _wake_existing_window(win, app=None):
    """安全唤醒已运行主窗口：模态/弹出菜单期间绝不对 FloatBall 调用 activateWindow()。"""
    if win is None:
        return
    try:
        import shiboken6

        if not shiboken6.isValid(win):
            return
    except Exception:
        pass

    try:
        if app is None:
            from PySide6.QtWidgets import QApplication

            app = QApplication.instance()

        active_modal = app.activeModalWidget() if app is not None else None
        if active_modal is not None:
            try:
                if win.isHidden():
                    win.setHidden(False)
            except RuntimeError:
                pass
            try:
                if active_modal.isMinimized():
                    active_modal.showNormal()
                active_modal.raise_()
                active_modal.activateWindow()
            except RuntimeError:
                pass
            return

        active_popup = app.activePopupWidget() if app is not None else None
        if active_popup is not None:
            win.reveal_and_raise()
            _ensure_topmost_no_activate(win)
            return

        win.reveal_and_raise()
        _ensure_topmost_no_activate(win)
    except RuntimeError:
        pass


def _create_wake_relay(win, app):
    """创建归属于 GUI 主线程的单实例唤醒合并中继器。"""
    from PySide6.QtCore import QObject, QTimer, Qt, Signal

    class _WakeRelay(QObject):
        wake_requested = Signal()

        def __init__(self, target_win, target_app):
            super().__init__(target_app)
            if target_app is not None and self.thread() is not target_app.thread():
                self.moveToThread(target_app.thread())
            self._win = target_win
            self._app = target_app
            self._pending = False
            self._stopped = False
            self.wake_requested.connect(self._schedule_flush, Qt.QueuedConnection)

        def _schedule_flush(self):
            if self._stopped or self._pending:
                return
            self._pending = True
            QTimer.singleShot(0, self._flush)

        def _flush(self):
            self._pending = False
            if self._stopped:
                return
            _wake_existing_window(self._win, self._app)

        def shutdown(self):
            self._stopped = True
            self._pending = False

    return _WakeRelay(win, app)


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

    # ── 跨进程唤醒监听：纯 Win32 后台线程命名事件 + 重叠兼容管道（零 Qt 主线程管道 I/O） ──
    wake_relay = _create_wake_relay(win, app)
    wake_server = _SingleInstanceWakeServer(
        on_wake=wake_relay.wake_requested.emit,
        event_name=_SINGLE_INSTANCE_WAKE_EVENT,
        pipe_name=_SINGLE_INSTANCE_IPC,
    )
    wake_server.start()

    def _on_app_about_to_quit():
        try:
            wake_relay.shutdown()
        except Exception:
            pass
        try:
            wake_server.stop()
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
        wake_relay.shutdown()
        wake_server.stop()
        instance_lock.release()
