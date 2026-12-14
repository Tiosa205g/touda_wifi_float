"""进程内存回收与工作集修剪辅助工具。

设计要点：
- 仅在低频静默节点调用（关闭设置窗/汕大助手、隐藏到托盘、启动完成 15 秒后）；
- 先释放应用层真实占用的资源（非激活皮肤帧缓存、QPixmapCache、Python GC），再按节流策略通知 Windows 回收空闲物理页；
- 跨平台与异常全防御，绝不阻塞或抛错影响主线程。
"""

from __future__ import annotations

import ctypes
import gc
import sys
import threading
import time
from typing import Iterable, Optional

_TRIM_LOCK = threading.Lock()
_LAST_TRIM_TS: float = 0.0
_KERNEL32 = None


def _get_kernel32():
    global _KERNEL32
    if _KERNEL32 is None and sys.platform == "win32":
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetProcessWorkingSetSizeEx.argtypes = [
            wintypes.HANDLE,
            ctypes.c_size_t,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        k32.SetProcessWorkingSetSizeEx.restype = wintypes.BOOL
        _KERNEL32 = k32
    return _KERNEL32


def trim_process_working_set(*, min_interval_sec: float = 3.0, force: bool = False) -> bool:
    """通知 Windows 回收当前进程可换出的闲置工作集页（带节流防抖）。"""
    global _LAST_TRIM_TS
    if sys.platform != "win32":
        return False
    now = time.monotonic()
    with _TRIM_LOCK:
        if not force and (now - _LAST_TRIM_TS) < max(0.0, float(min_interval_sec)):
            return False
        _LAST_TRIM_TS = now
    try:
        k32 = _get_kernel32()
        if k32 is None:
            return False
        hproc = k32.GetCurrentProcess()
        neg_one = ctypes.c_size_t(-1).value
        return bool(k32.SetProcessWorkingSetSizeEx(hproc, neg_one, neg_one, 0))
    except Exception:
        return False


def reclaim_memory(
    *,
    active_skin_ids: Optional[Iterable[str]] = None,
    clear_pixmap_cache: bool = False,
    trim_working_set: bool = False,
    force_trim: bool = False,
) -> dict[str, object]:
    """执行分层内存回收：释放非激活皮肤资源 → 清理 QPixmapCache → GC → 可选工作集修剪。"""
    released_skins = 0
    if active_skin_ids is not None:
        try:
            from ui.skins import release_unused_skin_resources

            released_skins = int(release_unused_skin_resources(active_skin_ids) or 0)
        except Exception:
            released_skins = 0

    pixmap_cleared = False
    if clear_pixmap_cache:
        try:
            from PySide6.QtGui import QPixmapCache

            QPixmapCache.clear()
            pixmap_cleared = True
        except Exception:
            pixmap_cleared = False

    collected = gc.collect()
    trimmed = False
    if trim_working_set:
        trimmed = trim_process_working_set(force=force_trim)

    return {
        "released_skins": released_skins,
        "pixmap_cleared": pixmap_cleared,
        "gc_collected": collected,
        "trimmed": trimmed,
    }


def schedule_memory_reclaim(
    delay_ms: int = 300,
    *,
    active_skin_ids: Optional[Iterable[str]] = None,
    clear_pixmap_cache: bool = False,
    trim_working_set: bool = False,
    force_trim: bool = False,
):
    """延迟到 DeferredDelete 完成后在主线程执行内存回收。"""
    skin_tuple = tuple(active_skin_ids) if active_skin_ids is not None else None
    try:
        from PySide6.QtCore import QTimer

        QTimer.singleShot(
            max(0, int(delay_ms)),
            lambda: reclaim_memory(
                active_skin_ids=skin_tuple,
                clear_pixmap_cache=clear_pixmap_cache,
                trim_working_set=trim_working_set,
                force_trim=force_trim,
            ),
        )
    except Exception:
        reclaim_memory(
            active_skin_ids=skin_tuple,
            clear_pixmap_cache=clear_pixmap_cache,
            trim_working_set=trim_working_set,
            force_trim=force_trim,
        )
