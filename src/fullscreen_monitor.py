"""Windows 全屏窗口检测、规则规范化与运行窗口枚举模块。

纯逻辑函数（规则规范化、匹配、几何判定、标签格式化）与 Win32 ctypes 调用分离，
便于跨平台单测与离屏 Qt 测试。
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
from dataclasses import dataclass
from typing import Optional, Sequence

FULLSCREEN_HIDE_MODE_OFF = "off"
FULLSCREEN_HIDE_MODE_LIST = "list"
FULLSCREEN_HIDE_MODE_ALL = "all"
FULLSCREEN_HIDE_MODES = (
    FULLSCREEN_HIDE_MODE_OFF,
    FULLSCREEN_HIDE_MODE_LIST,
    FULLSCREEN_HIDE_MODE_ALL,
)
FULLSCREEN_HIDE_MODE_OPTIONS = (
    (FULLSCREEN_HIDE_MODE_LIST, "仅隐藏指定全屏窗口"),
    (FULLSCREEN_HIDE_MODE_ALL, "隐藏所有全屏窗口"),
    (FULLSCREEN_HIDE_MODE_OFF, "关闭"),
)

# Win32 窗口样式与属性常量
_WS_MAXIMIZE = 0x01000000
_WS_CAPTION = 0x00C00000
_WS_THICKFRAME = 0x00040000
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_TOPMOST = 0x00000008
_GWL_STYLE = -16
_GWL_EXSTYLE = -20
_MONITOR_DEFAULTTONEAREST = 2
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TH32CS_SNAPPROCESS = 0x00000002

_IGNORED_WINDOW_CLASSES = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "dummydwmlistenerwindow",
        "foregroundstaging",
        "applicationmanagershellwindow",
        "xamlexplorerhostislandwindow",
        "multitaskingviewframe",
        "tasklistthumbnailwnd",
        "edgeuiinputtopwndclass",
        "edgeuiinputwndclass",
        "ime",
        "msctfime ui",
        "tooltips_class32",
    }
)

_IGNORED_PROCESS_NAMES = frozenset(
    {
        "searchhost.exe",
        "searchapp.exe",
        "searchui.exe",
        "startmenuexperiencehost.exe",
        "shellexperiencehost.exe",
        "lockapp.exe",
        "textinputhost.exe",
        "widgets.exe",
        "screenclippinghost.exe",
    }
)

_RULE_SPLIT_RE = re.compile(r"[,;\r\n]+")


@dataclass(frozen=True)
class FullscreenWindowInfo:
    hwnd: int
    process_name: str
    rule_key: str
    window_class: str
    title: str
    monitor_rect: tuple[int, int, int, int]

    @property
    def display_name(self) -> str:
        name = (self.process_name or "").strip()
        if name:
            return name
        title = (self.title or "").strip()
        if title:
            return title
        return (self.rule_key or self.window_class or "未知窗口").strip()


@dataclass(frozen=True)
class RunningWindowApp:
    rule_key: str
    process_name: str
    title: str


def normalize_fullscreen_hide_mode(val) -> str:
    v = str(val if val is not None else "").strip().lower()
    return v if v in FULLSCREEN_HIDE_MODES else FULLSCREEN_HIDE_MODE_LIST


def normalize_fullscreen_rule(raw) -> str:
    text = str(raw if raw is not None else "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        text = text[1:-1].strip()
    if not text:
        return ""
    if text.lower().startswith("class:"):
        cls_name = text[6:].strip().lower()
        return f"class:{cls_name}" if cls_name else ""
    if "\\" in text or "/" in text:
        text = re.split(r"[\\/]", text)[-1].strip()
    text = text.lower()
    if not text:
        return ""
    if "." not in text:
        text = f"{text}.exe"
    return text


def normalize_fullscreen_hide_apps(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        items = _RULE_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        try:
            items = list(raw)
        except TypeError:
            items = [raw]

    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        rule = normalize_fullscreen_rule(item)
        if rule and rule not in seen:
            seen.add(rule)
            result.append(rule)
    return result


def format_fullscreen_label(info: FullscreenWindowInfo, max_len: int = 24) -> str:
    label = info.display_name.strip()
    limit = max(4, int(max_len))
    if len(label) <= limit:
        return label
    return label[: limit - 1] + "…"


def matches_fullscreen_rule(info: FullscreenWindowInfo, rule: str) -> bool:
    norm = normalize_fullscreen_rule(rule)
    if not norm:
        return False
    if norm.startswith("class:"):
        target_cls = norm[6:]
        if not target_cls:
            return False
        info_cls = (info.window_class or "").strip().lower()
        info_key = (info.rule_key or "").strip().lower()
        return info_cls == target_cls or info_key == norm

    info_proc = normalize_fullscreen_rule(info.process_name) if info.process_name else ""
    info_key = (info.rule_key or "").strip().lower()
    return info_proc == norm or info_key == norm


def should_hide_for_fullscreen(
    mode: str,
    apps: Sequence[str],
    info: Optional[FullscreenWindowInfo],
) -> bool:
    if info is None:
        return False
    norm_mode = normalize_fullscreen_hide_mode(mode)
    if norm_mode == FULLSCREEN_HIDE_MODE_OFF:
        return False
    if norm_mode == FULLSCREEN_HIDE_MODE_ALL:
        return True
    norm_apps = normalize_fullscreen_hide_apps(apps)
    return any(matches_fullscreen_rule(info, rule) for rule in norm_apps)


def is_rect_covering_monitor(
    win_rect: tuple[int, int, int, int],
    mon_rect: tuple[int, int, int, int],
    tolerance: int = 2,
) -> bool:
    wl, wt, wr, wb = win_rect
    ml, mt, mr, mb = mon_rect
    if wr <= wl or wb <= wt or mr <= ml or mb <= mt:
        return False
    tol = max(0, int(tolerance))
    return (
        wl <= ml + tol
        and wt <= mt + tol
        and wr >= mr - tol
        and wb >= mb - tol
    )


def _rects_intersect(
    a: tuple[int, int, int, int],
    b: tuple[int, int, int, int],
) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def is_fullscreen_window_geometry(
    win_rect: tuple[int, int, int, int],
    mon_rect: tuple[int, int, int, int],
    work_rect: tuple[int, int, int, int],
    *,
    style: int,
    is_zoomed: bool,
    tolerance: int = 2,
) -> bool:
    if not is_rect_covering_monitor(win_rect, mon_rect, tolerance=tolerance):
        return False
    has_taskbar = any(abs(mon_rect[i] - work_rect[i]) >= 8 for i in range(4))
    if has_taskbar:
        return True
    # 无任务栏副屏或自动隐藏任务栏场景：带标题栏且可调大小的最大化普通窗口不视为全屏
    maximized = bool(is_zoomed) or bool(style & _WS_MAXIMIZE)
    has_caption = (style & _WS_CAPTION) == _WS_CAPTION
    has_thickframe = bool(style & _WS_THICKFRAME)
    if maximized and has_caption and has_thickframe:
        return False
    return True


# ── Win32 ctypes 实现 ──

_win32_apis_cache = None


def _get_win32_apis():
    global _win32_apis_cache
    if _win32_apis_cache is not None:
        return _win32_apis_cache

    from ctypes import wintypes

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetDesktopWindow.argtypes = []
    user32.GetDesktopWindow.restype = wintypes.HWND
    user32.GetShellWindow.argtypes = []
    user32.GetShellWindow.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.EnumWindows.argtypes = [enum_proc_type, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.EnumChildWindows.argtypes = [wintypes.HWND, enum_proc_type, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL

    if hasattr(user32, "GetWindowLongPtrW"):
        get_window_long = user32.GetWindowLongPtrW
        get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
        get_window_long.restype = ctypes.c_ssize_t
    else:
        get_window_long = user32.GetWindowLongW
        get_window_long.argtypes = [wintypes.HWND, ctypes.c_int]
        get_window_long.restype = wintypes.LONG

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL

    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    _win32_apis_cache = (
        user32,
        kernel32,
        dwmapi,
        get_window_long,
        enum_proc_type,
        _RECT,
        _MONITORINFO,
        _PROCESSENTRY32W,
    )
    return _win32_apis_cache


def _get_window_class(user32, hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value[:length] if length > 0 else ""


def _get_window_title(user32, hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    copied = user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value[:copied].strip() if copied > 0 else ""


def _get_window_pid(user32, hwnd: int) -> int:
    from ctypes import wintypes

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _is_window_cloaked(dwmapi, hwnd: int) -> bool:
    from ctypes import wintypes

    cloaked = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd,
        _DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return hr == 0 and bool(cloaked.value)


def _get_window_rect_tuple(user32, dwmapi, rect_cls, hwnd: int) -> tuple[int, int, int, int]:
    rect = rect_cls()
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd,
        _DWMWA_EXTENDED_FRAME_BOUNDS,
        ctypes.byref(rect),
        ctypes.sizeof(rect),
    )
    if hr == 0:
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    return (0, 0, 0, 0)


def _query_process_name_by_pid(
    kernel32,
    proc_entry_cls,
    pid: int,
    snapshot_cache: Optional[dict[int, str]] = None,
) -> str:
    from ctypes import wintypes

    if pid <= 0:
        return ""
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if handle:
        try:
            buf_size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
                exe_path = buf.value[: buf_size.value]
                base = os.path.basename(exe_path).strip()
                if base:
                    return base
        finally:
            kernel32.CloseHandle(handle)

    if snapshot_cache is not None and pid in snapshot_cache:
        return snapshot_cache[pid]

    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    invalid_handle = ctypes.c_void_p(-1).value
    if not snap or snap == invalid_handle:
        return ""
    try:
        entry = proc_entry_cls()
        entry.dwSize = ctypes.sizeof(proc_entry_cls)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                cur_pid = int(entry.th32ProcessID)
                exe_name = str(entry.szExeFile).strip()
                if snapshot_cache is not None:
                    snapshot_cache[cur_pid] = exe_name
                if cur_pid == pid:
                    return exe_name
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return ""


def _resolve_effective_pid(user32, enum_proc_type, hwnd: int, window_class: str) -> int:
    pid = _get_window_pid(user32, hwnd)
    if window_class.lower() != "applicationframewindow" or pid <= 0:
        return pid

    found_child_pid = [0]

    def _on_child(child_hwnd, _lparam):
        child_pid = _get_window_pid(user32, int(child_hwnd))
        if child_pid > 0 and child_pid != pid:
            found_child_pid[0] = child_pid
            return False
        return True

    user32.EnumChildWindows(hwnd, enum_proc_type(_on_child), 0)
    return found_child_pid[0] or pid


def _resolve_process_and_rule(
    user32,
    kernel32,
    enum_proc_type,
    proc_entry_cls,
    hwnd: int,
    window_class: str,
    snapshot_cache: Optional[dict[int, str]] = None,
) -> tuple[str, str]:
    eff_pid = _resolve_effective_pid(user32, enum_proc_type, hwnd, window_class)
    proc_name = _query_process_name_by_pid(kernel32, proc_entry_cls, eff_pid, snapshot_cache)
    rule_key = normalize_fullscreen_rule(proc_name) if proc_name else ""
    if not rule_key and window_class:
        rule_key = f"class:{window_class.strip().lower()}"
    return proc_name, rule_key


def _classify_fullscreen_candidate(
    hwnd: int,
    target_hmon: int,
    mon_rect: tuple[int, int, int, int],
    work_rect: tuple[int, int, int, int],
    own_pid: int,
    desktop_hwnd: int,
    shell_hwnd: int,
    apis,
    snapshot_cache: dict[int, str],
) -> tuple[str, Optional[FullscreenWindowInfo]]:
    """对候选窗口分类：'ignore' | 'fullscreen' | 'normal_blocking'。"""
    (
        user32,
        kernel32,
        dwmapi,
        get_window_long,
        enum_proc_type,
        rect_cls,
        _mon_info_cls,
        proc_entry_cls,
    ) = apis

    if not hwnd or hwnd == desktop_hwnd or hwnd == shell_hwnd:
        return ("ignore", None)
    if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
        return ("ignore", None)
    if _is_window_cloaked(dwmapi, hwnd):
        return ("ignore", None)

    pid = _get_window_pid(user32, hwnd)
    if pid <= 0 or pid == own_pid:
        return ("ignore", None)

    window_class = _get_window_class(user32, hwnd)
    if window_class.lower() in _IGNORED_WINDOW_CLASSES:
        return ("ignore", None)

    ex_style = int(get_window_long(hwnd, _GWL_EXSTYLE))
    if ex_style & (_WS_EX_TOOLWINDOW | _WS_EX_TRANSPARENT):
        return ("ignore", None)

    win_rect = _get_window_rect_tuple(user32, dwmapi, rect_cls, hwnd)
    if (win_rect[2] - win_rect[0]) <= 1 or (win_rect[3] - win_rect[1]) <= 1:
        return ("ignore", None)
    if not _rects_intersect(win_rect, mon_rect):
        return ("ignore", None)

    proc_name, rule_key = _resolve_process_and_rule(
        user32,
        kernel32,
        enum_proc_type,
        proc_entry_cls,
        hwnd,
        window_class,
        snapshot_cache,
    )
    if proc_name.lower() in _IGNORED_PROCESS_NAMES:
        return ("ignore", None)

    style = int(get_window_long(hwnd, _GWL_STYLE))
    is_zoomed = bool(user32.IsZoomed(hwnd))
    if is_fullscreen_window_geometry(
        win_rect,
        mon_rect,
        work_rect,
        style=style,
        is_zoomed=is_zoomed,
    ):
        title = _get_window_title(user32, hwnd)
        return (
            "fullscreen",
            FullscreenWindowInfo(
                hwnd=hwnd,
                process_name=proc_name,
                rule_key=rule_key,
                window_class=window_class,
                title=title,
                monitor_rect=mon_rect,
            ),
        )

    is_topmost = bool(ex_style & _WS_EX_TOPMOST)
    win_hmon = int(user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST) or 0)
    if not is_topmost and (win_hmon == target_hmon or _rects_intersect(win_rect, work_rect)):
        return ("normal_blocking", None)
    return ("ignore", None)


def detect_fullscreen_window_for_hwnd(
    host_hwnd: int,
    *,
    own_pid: Optional[int] = None,
) -> Optional[FullscreenWindowInfo]:
    """检测 host_hwnd 所在显示器当前最顶层是否处于全屏窗口状态。"""
    if sys.platform != "win32" or not host_hwnd:
        return None
    try:
        apis = _get_win32_apis()
        user32, _k32, _dwm, _gwl, enum_proc_type, _rect_cls, mon_info_cls, _pe_cls = apis
        hwnd_int = int(host_hwnd)
        if not user32.IsWindow(hwnd_int):
            return None

        target_hmon = int(user32.MonitorFromWindow(hwnd_int, _MONITOR_DEFAULTTONEAREST) or 0)
        if not target_hmon:
            return None

        mi = mon_info_cls()
        mi.cbSize = ctypes.sizeof(mon_info_cls)
        if not user32.GetMonitorInfoW(target_hmon, ctypes.byref(mi)):
            return None

        mon_rect = (
            int(mi.rcMonitor.left),
            int(mi.rcMonitor.top),
            int(mi.rcMonitor.right),
            int(mi.rcMonitor.bottom),
        )
        work_rect = (
            int(mi.rcWork.left),
            int(mi.rcWork.top),
            int(mi.rcWork.right),
            int(mi.rcWork.bottom),
        )

        eff_own_pid = os.getpid() if own_pid is None else int(own_pid)
        desktop_hwnd = int(user32.GetDesktopWindow() or 0)
        shell_hwnd = int(user32.GetShellWindow() or 0)
        snapshot_cache: dict[int, str] = {}

        # 快速路径：优先检查前台窗口，桌面常规办公时零 EnumWindows 开销
        fg_hwnd = int(user32.GetForegroundWindow() or 0)
        if fg_hwnd:
            fg_kind, fg_info = _classify_fullscreen_candidate(
                fg_hwnd,
                target_hmon,
                mon_rect,
                work_rect,
                eff_own_pid,
                desktop_hwnd,
                shell_hwnd,
                apis,
                snapshot_cache,
            )
            if fg_kind == "fullscreen":
                return fg_info
            if fg_kind == "normal_blocking":
                return None

        # Z-order 兜底：自顶向下扫描（兼容多屏非前台全屏与右键菜单临时聚焦悬浮球场景）
        found: list[Optional[FullscreenWindowInfo]] = [None]

        def _enum_cb(hwnd, _lparam):
            kind, info = _classify_fullscreen_candidate(
                int(hwnd),
                target_hmon,
                mon_rect,
                work_rect,
                eff_own_pid,
                desktop_hwnd,
                shell_hwnd,
                apis,
                snapshot_cache,
            )
            if kind == "fullscreen":
                found[0] = info
                return False
            if kind == "normal_blocking":
                return False
            return True

        user32.EnumWindows(enum_proc_type(_enum_cb), 0)
        return found[0]
    except Exception:
        return None


def enumerate_running_window_apps(*, own_pid: Optional[int] = None) -> list[RunningWindowApp]:
    """枚举当前可见的顶层应用窗口，按 rule_key 去重并保留最顶层标题。"""
    if sys.platform != "win32":
        return []
    try:
        apis = _get_win32_apis()
        user32, kernel32, dwmapi, get_window_long, enum_proc_type, rect_cls, _mi_cls, proc_entry_cls = apis
        eff_own_pid = os.getpid() if own_pid is None else int(own_pid)
        desktop_hwnd = int(user32.GetDesktopWindow() or 0)
        shell_hwnd = int(user32.GetShellWindow() or 0)
        snapshot_cache: dict[int, str] = {}
        seen: set[str] = set()
        results: list[RunningWindowApp] = []

        def _enum_cb(hwnd, _lparam):
            h = int(hwnd)
            if not h or h == desktop_hwnd or h == shell_hwnd:
                return True
            if not user32.IsWindow(h) or not user32.IsWindowVisible(h):
                return True
            if _is_window_cloaked(dwmapi, h):
                return True

            pid = _get_window_pid(user32, h)
            if pid <= 0 or pid == eff_own_pid:
                return True

            window_class = _get_window_class(user32, h)
            if window_class.lower() in _IGNORED_WINDOW_CLASSES:
                return True

            ex_style = int(get_window_long(h, _GWL_EXSTYLE))
            if ex_style & (_WS_EX_TOOLWINDOW | _WS_EX_TRANSPARENT):
                return True

            win_rect = _get_window_rect_tuple(user32, dwmapi, rect_cls, h)
            if not user32.IsIconic(h) and ((win_rect[2] - win_rect[0]) <= 1 or (win_rect[3] - win_rect[1]) <= 1):
                return True

            proc_name, rule_key = _resolve_process_and_rule(
                user32,
                kernel32,
                enum_proc_type,
                proc_entry_cls,
                h,
                window_class,
                snapshot_cache,
            )
            if not rule_key or proc_name.lower() in _IGNORED_PROCESS_NAMES:
                return True
            if rule_key in seen:
                return True

            seen.add(rule_key)
            title = _get_window_title(user32, h)
            results.append(
                RunningWindowApp(
                    rule_key=rule_key,
                    process_name=proc_name or rule_key,
                    title=title,
                )
            )
            return True

        user32.EnumWindows(enum_proc_type(_enum_cb), 0)
        return results
    except Exception:
        return []
