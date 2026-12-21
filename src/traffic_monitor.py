"""主程序实时流量采集引擎：基于 Windows 原生 iphlpapi GetIfTable2 与插件流量钩子。

设计要点：
- 零新增第三方依赖，直接使用 iphlpapi.dll 的 64 位 MIB_IF_ROW2 字节计数（无 4GB 回绕）；
- 精确过滤 NDIS FilterInterface、回环、隧道及常见虚拟/TUN 网卡，避免与代理流量双重计数；
- 按 InterfaceLuid 逐网卡差分，避免网卡热插拔、Wi-Fi 切换或休眠唤醒产生假尖峰；
- 单常驻后台 daemon 线程按 1s 周期采集，支持关闭时完全停采与插件启停即时唤醒。
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from PySide6.QtCore import QObject, Signal

from src.logging_config import logger

# ── 格式化工具 ──


def format_speed(bps: float, compact: bool = False) -> str:
    """将字节/秒格式化为易读速率文本。

    compact=True 时采用紧凑单位（B/s, K/s, M/s, G/s）并收敛小数位数，减少胶囊宽度抖动。
    """
    val = max(0.0, float(bps or 0.0))
    if val < 1024.0:
        return f"{int(round(val))} B/s"
    kb = val / 1024.0
    if kb < 1024.0:
        unit = "K/s" if compact else "KB/s"
        if kb >= 100.0:
            return f"{kb:.0f} {unit}"
        return f"{kb:.1f} {unit}"
    mb = kb / 1024.0
    if mb < 1024.0:
        unit = "M/s" if compact else "MB/s"
        if mb >= 100.0:
            return f"{mb:.0f} {unit}"
        if mb >= 10.0:
            return f"{mb:.1f} {unit}"
        return f"{mb:.2f} {unit}"
    gb = mb / 1024.0
    unit = "G/s" if compact else "GB/s"
    if gb >= 10.0:
        return f"{gb:.1f} {unit}"
    return f"{gb:.2f} {unit}"


def format_speed_pill(bps: float) -> str:
    """面向悬浮球胶囊的超紧凑速率文本（如 0B / 4.2K / 512K / 2.5M / 24M / 1.2G）。

    始终控制在 2~4 字符内，既保证瞬时可读性又避免胶囊宽度超出悬浮球轮廓。
    """
    val = max(0.0, float(bps or 0.0))
    if val < 1024.0:
        return f"{int(round(val))}B"
    kb = val / 1024.0
    if kb < 1024.0:
        if kb >= 10.0:
            return f"{kb:.0f}K"
        return f"{kb:.1f}K"
    mb = kb / 1024.0
    if mb < 1024.0:
        if mb >= 10.0:
            return f"{mb:.0f}M"
        return f"{mb:.1f}M"
    gb = mb / 1024.0
    if gb >= 10.0:
        return f"{gb:.0f}G"
    return f"{gb:.1f}G"


def format_bytes(n: int | float, compact: bool = False) -> str:
    """将累计字节数格式化为 B / KB / MB / GB / TB。

    compact=True 时省略空格与 B 后缀（如 0B / 12.3K / 256M / 1.25G），用于单行紧凑明细展示。
    """
    val = max(0.0, float(n or 0.0))
    if val < 1024.0:
        return f"{int(round(val))}B" if compact else f"{int(round(val))} B"
    kb = val / 1024.0
    if kb < 1024.0:
        if compact:
            return f"{kb:.0f}K" if kb >= 100.0 else f"{kb:.1f}K"
        return f"{kb:.1f} KB"
    mb = kb / 1024.0
    if mb < 1024.0:
        if compact:
            return f"{mb:.0f}M" if mb >= 100.0 else f"{mb:.1f}M"
        return f"{mb:.1f} MB"
    gb = mb / 1024.0
    if gb < 1024.0:
        if compact:
            if gb >= 100.0:
                return f"{gb:.0f}G"
            if gb >= 10.0:
                return f"{gb:.1f}G"
            return f"{gb:.2f}G"
        return f"{gb:.2f} GB"
    tb = gb / 1024.0
    if compact:
        return f"{tb:.1f}T" if tb >= 10.0 else f"{tb:.2f}T"
    return f"{tb:.2f} TB"


# ── 数据模型 ──


@dataclass(frozen=True)
class NicRow:
    """单条网卡统计快照（便于纯 Python 过滤逻辑测试）"""

    luid: int
    alias: str
    description: str
    if_type: int
    oper_status: int
    is_hardware: bool
    is_filter: bool
    in_octets: int
    out_octets: int


@dataclass(frozen=True)
class TrafficRate:
    """本机物理网卡实时速率与本次会话累计"""

    up_bps: float = 0.0
    down_bps: float = 0.0
    session_up_bytes: int = 0
    session_down_bytes: int = 0


@dataclass(frozen=True)
class ProxyTrafficSnapshot:
    """WebVPN 代理插件实时速率与累计流量（区分 WebVPN 转发与直连透传）"""

    enabled: bool = True
    running: bool = False
    active: bool = False
    name: str = "WebVPN全局代理"
    mode: str = ""
    mode_label: str = "未运行"
    proxy_up_bps: float = 0.0
    proxy_down_bps: float = 0.0
    proxy_total_up: int = 0
    proxy_total_down: int = 0
    direct_up_bps: float = 0.0
    direct_down_bps: float = 0.0
    direct_total_up: int = 0
    direct_total_down: int = 0
    proxy_running: bool = False
    system_proxy_active: bool = False
    system_proxy_occupied: bool = False
    system_proxy_external: str = ""
    tun_enabled: bool = False
    tun_running: bool = False
    clash_bridge_active: bool = False
    tun_standby_for_clash: bool = False
    direct_passthrough: bool = True


@dataclass(frozen=True)
class TrafficSnapshot:
    """单次采样广播给 UI 的完整流量快照"""

    timestamp: float
    system: TrafficRate
    active_adapters: tuple[str, ...] = ()
    proxy: Optional[ProxyTrafficSnapshot] = None
    history_down: tuple[float, ...] = ()
    history_up: tuple[float, ...] = ()
    proxy_history_down: tuple[float, ...] = ()
    proxy_history_up: tuple[float, ...] = ()


# ── Windows GetIfTable2 网卡采集 ──

_IF_OPER_STATUS_UP = 1
_IF_TYPE_LOOPBACK = 24
_IF_TYPE_TUNNEL = 131
_PHYSICAL_FALLBACK_TYPES = frozenset({6, 71, 23, 243, 244})  # Ethernet, Wi-Fi, PPP, WWAN

_VIRTUAL_KEYWORDS = (
    "wintun",
    "wireguard",
    "tailscale",
    "meta tunnel",
    "mihomo",
    "clash",
    "sing-box",
    "zerotier",
    "tap-windows",
    "openvpn",
    "loopback",
    "vmware",
    "virtualbox",
    "hyper-v",
    "vethernet",
    "teredo",
    "isatap",
    "6to4",
    "stu-webvpn",
    "npcap",
)


def _is_virtual_name(alias: str, desc: str) -> bool:
    hay = f"{alias} {desc}".lower()
    return any(kw in hay for kw in _VIRTUAL_KEYWORDS)


def _select_nic_rows(rows: Iterable[NicRow]) -> list[NicRow]:
    """从全量 MIB_IF_ROW2 中筛选用于统计本机网速的活动物理网卡。

    - 始终剔除：未连通（OperStatus != 1）、NDIS 过滤层（is_filter=True）、回环与隧道类型、
      以及常见虚拟/TUN 适配器（防止与底层物理网卡重复计数）。
    - Tier 1：优先返回 HardwareInterface=True 的物理网卡；
    - Tier 2：若无硬件网卡在线（如特殊虚拟机/USB 共享场景），回退到非虚拟以太网/Wi-Fi/PPP/WWAN。
    """
    tier1: list[NicRow] = []
    tier2: list[NicRow] = []
    for row in rows:
        if row.oper_status != _IF_OPER_STATUS_UP:
            continue
        if row.is_filter:
            continue
        if row.if_type in (_IF_TYPE_LOOPBACK, _IF_TYPE_TUNNEL):
            continue
        if _is_virtual_name(row.alias, row.description):
            continue
        if row.is_hardware:
            tier1.append(row)
        elif row.if_type in _PHYSICAL_FALLBACK_TYPES:
            tier2.append(row)
    return tier1 if tier1 else tier2


if sys.platform == "win32":
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.ULONG),
            ("Data2", wintypes.USHORT),
            ("Data3", wintypes.USHORT),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _MIB_IF_ROW2(ctypes.Structure):
        _fields_ = [
            ("InterfaceLuid", ctypes.c_uint64),
            ("InterfaceIndex", wintypes.ULONG),
            ("InterfaceGuid", _GUID),
            ("Alias", wintypes.WCHAR * 257),
            ("Description", wintypes.WCHAR * 257),
            ("PhysicalAddressLength", wintypes.ULONG),
            ("PhysicalAddress", ctypes.c_ubyte * 32),
            ("PermanentPhysicalAddress", ctypes.c_ubyte * 32),
            ("Mtu", wintypes.ULONG),
            ("Type", wintypes.ULONG),
            ("TunnelType", wintypes.ULONG),
            ("MediaType", wintypes.ULONG),
            ("PhysicalMediumType", wintypes.ULONG),
            ("AccessType", wintypes.ULONG),
            ("DirectionType", wintypes.ULONG),
            ("InterfaceAndOperStatusFlags", ctypes.c_ubyte),
            ("OperStatus", wintypes.ULONG),
            ("AdminStatus", wintypes.ULONG),
            ("MediaConnectState", wintypes.ULONG),
            ("NetworkGuid", _GUID),
            ("ConnectionType", wintypes.ULONG),
            ("TransmitLinkSpeed", ctypes.c_uint64),
            ("ReceiveLinkSpeed", ctypes.c_uint64),
            ("InOctets", ctypes.c_uint64),
            ("InUcastPkts", ctypes.c_uint64),
            ("InNUcastPkts", ctypes.c_uint64),
            ("InDiscards", ctypes.c_uint64),
            ("InErrors", ctypes.c_uint64),
            ("InUnknownProtos", ctypes.c_uint64),
            ("InUcastOctets", ctypes.c_uint64),
            ("InMulticastOctets", ctypes.c_uint64),
            ("InBroadcastOctets", ctypes.c_uint64),
            ("OutOctets", ctypes.c_uint64),
            ("OutUcastPkts", ctypes.c_uint64),
            ("OutNUcastPkts", ctypes.c_uint64),
            ("OutDiscards", ctypes.c_uint64),
            ("OutErrors", ctypes.c_uint64),
            ("OutUcastOctets", ctypes.c_uint64),
            ("OutMulticastOctets", ctypes.c_uint64),
            ("OutBroadcastOctets", ctypes.c_uint64),
            ("OutQLen", ctypes.c_uint64),
        ]

    class _MIB_IF_TABLE2_HEADER(ctypes.Structure):
        _fields_ = [
            ("NumEntries", wintypes.ULONG),
            ("Table", _MIB_IF_ROW2 * 1),
        ]

    _TABLE2_ROW_OFFSET = _MIB_IF_TABLE2_HEADER.Table.offset

    _iphlpapi_dll = None

    def _get_iphlpapi():
        global _iphlpapi_dll
        if _iphlpapi_dll is None:
            dll = ctypes.WinDLL("iphlpapi")
            dll.GetIfTable2.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
            dll.GetIfTable2.restype = wintypes.ULONG
            dll.FreeMibTable.argtypes = [ctypes.c_void_p]
            dll.FreeMibTable.restype = None
            _iphlpapi_dll = dll
        return _iphlpapi_dll

    def read_windows_nic_counters() -> list[NicRow]:
        """调用 Windows iphlpapi.GetIfTable2 读取所有活动物理网卡的 64 位字节计数。"""
        dll = _get_iphlpapi()
        p_table = ctypes.c_void_p()
        res = dll.GetIfTable2(ctypes.byref(p_table))
        if res != 0 or not p_table.value:
            return []
        try:
            num = ctypes.c_ulong.from_address(p_table.value).value
            if num <= 0:
                return []
            raw_rows = (_MIB_IF_ROW2 * num).from_address(p_table.value + _TABLE2_ROW_OFFSET)
            parsed: list[NicRow] = []
            for r in raw_rows:
                flags = int(r.InterfaceAndOperStatusFlags)
                parsed.append(
                    NicRow(
                        luid=int(r.InterfaceLuid),
                        alias=str(r.Alias or ""),
                        description=str(r.Description or ""),
                        if_type=int(r.Type),
                        oper_status=int(r.OperStatus),
                        is_hardware=bool(flags & 0x01),
                        is_filter=bool(flags & 0x02),
                        in_octets=int(r.InOctets),
                        out_octets=int(r.OutOctets),
                    )
                )
            return _select_nic_rows(parsed)
        finally:
            dll.FreeMibTable(p_table)
else:
    def read_windows_nic_counters() -> list[NicRow]:
        return []


# ── 增量采样器 ──


class SystemTrafficSampler:
    """按 LUID 逐网卡差分的本机实时速率与会话累计采样器。"""

    def __init__(
        self,
        reader: Callable[[], list[NicRow]] = read_windows_nic_counters,
        history_len: int = 30,
        max_dt_sec: float = 10.0,
    ):
        self._reader = reader
        self._history_len = max(5, int(history_len))
        self._max_dt_sec = float(max_dt_sec)
        self._prev: dict[int, tuple[int, int]] = {}
        self._prev_ts: Optional[float] = None
        self._session_up: int = 0
        self._session_down: int = 0
        self._hist_down: deque[float] = deque([0.0] * self._history_len, maxlen=self._history_len)
        self._hist_up: deque[float] = deque([0.0] * self._history_len, maxlen=self._history_len)
        self._adapters: tuple[str, ...] = ()

    def reset_session(self):
        self._session_up = 0
        self._session_down = 0
        self._hist_down = deque([0.0] * self._history_len, maxlen=self._history_len)
        self._hist_up = deque([0.0] * self._history_len, maxlen=self._history_len)

    def reset_baseline(self):
        self._prev.clear()
        self._prev_ts = None

    def read_rows(self) -> list[NicRow]:
        try:
            return self._reader()
        except Exception:
            logger.exception("读取网卡流量计数失败")
            return []

    def sample(
        self,
        now: Optional[float] = None,
        rows: Optional[list[NicRow]] = None,
    ) -> tuple[TrafficRate, tuple[str, ...], tuple[float, ...], tuple[float, ...]]:
        ts = time.monotonic() if now is None else float(now)
        if rows is None:
            rows = self.read_rows()

        cur: dict[int, tuple[int, int]] = {}
        names: list[str] = []
        for r in rows:
            cur[r.luid] = (int(r.in_octets), int(r.out_octets))
            label = (r.alias or r.description or "").strip()
            if label and label not in names:
                names.append(label)
        self._adapters = tuple(names)

        up_bps = 0.0
        down_bps = 0.0
        if self._prev_ts is not None:
            dt = ts - self._prev_ts
            if 0.0 < dt <= self._max_dt_sec:
                eff_dt = max(0.2, dt)
                d_in_total = 0
                d_out_total = 0
                for luid, (c_in, c_out) in cur.items():
                    prev_pair = self._prev.get(luid)
                    if prev_pair is None:
                        continue
                    p_in, p_out = prev_pair
                    if c_in >= p_in:
                        d_in_total += c_in - p_in
                    if c_out >= p_out:
                        d_out_total += c_out - p_out
                down_bps = d_in_total / eff_dt
                up_bps = d_out_total / eff_dt
                self._session_down += d_in_total
                self._session_up += d_out_total

        self._prev = cur
        self._prev_ts = ts
        self._hist_down.append(down_bps)
        self._hist_up.append(up_bps)

        rate = TrafficRate(
            up_bps=up_bps,
            down_bps=down_bps,
            session_up_bytes=self._session_up,
            session_down_bytes=self._session_down,
        )
        return rate, self._adapters, tuple(self._hist_down), tuple(self._hist_up)


class ProxyTrafficSampler:
    """代理插件实时速率与累计流量采样器（区分 WebVPN 转发与直连透传）。"""

    def __init__(self, history_len: int = 30, max_dt_sec: float = 10.0):
        self._history_len = max(5, int(history_len))
        self._max_dt_sec = float(max_dt_sec)
        self._prev_ts: Optional[float] = None
        self._prev_proxy_up: Optional[int] = None
        self._prev_proxy_down: Optional[int] = None
        self._prev_direct_up: Optional[int] = None
        self._prev_direct_down: Optional[int] = None
        self._hist_down: deque[float] = deque([0.0] * self._history_len, maxlen=self._history_len)
        self._hist_up: deque[float] = deque([0.0] * self._history_len, maxlen=self._history_len)

    def reset_baseline(self):
        self._prev_ts = None
        self._prev_proxy_up = None
        self._prev_proxy_down = None
        self._prev_direct_up = None
        self._prev_direct_down = None

    def reset_history(self):
        self._hist_down = deque([0.0] * self._history_len, maxlen=self._history_len)
        self._hist_up = deque([0.0] * self._history_len, maxlen=self._history_len)

    def sample(
        self,
        raw: Optional[dict],
        now: Optional[float] = None,
    ) -> tuple[Optional[ProxyTrafficSnapshot], tuple[float, ...], tuple[float, ...]]:
        """传入插件 get_traffic_stats() 的返回字典；若未启用代理插件则传 None。"""
        if raw is None:
            self.reset_baseline()
            self.reset_history()
            return None, (), ()

        ts = time.monotonic() if now is None else float(now)
        running = bool(raw.get("running", False))
        active = bool(raw.get("active", False))
        name = str(raw.get("name") or "WebVPN全局代理")
        mode = str(raw.get("mode") or "")
        mode_label = str(raw.get("mode_label") or ("未运行" if not running else mode))

        if not running:
            self.reset_baseline()
            self._hist_down.append(0.0)
            self._hist_up.append(0.0)
            return (
                ProxyTrafficSnapshot(
                    enabled=True,
                    running=False,
                    active=False,
                    name=name,
                    mode=mode,
                    mode_label=mode_label or "未运行",
                    direct_passthrough=False,
                ),
                tuple(self._hist_down),
                tuple(self._hist_up),
            )

        p_up = max(0, int(raw.get("proxy_up_bytes") or 0))
        p_down = max(0, int(raw.get("proxy_down_bytes") or 0))
        d_up = max(0, int(raw.get("direct_up_bytes") or 0))
        d_down = max(0, int(raw.get("direct_down_bytes") or 0))

        p_up_bps = 0.0
        p_down_bps = 0.0
        d_up_bps = 0.0
        d_down_bps = 0.0

        if self._prev_ts is not None and self._prev_proxy_up is not None:
            dt = ts - self._prev_ts
            if 0.0 < dt <= self._max_dt_sec:
                eff_dt = max(0.2, dt)
                # 若内核重启导致计数回落，跳过本帧差分并刷新基线
                if p_up >= self._prev_proxy_up and p_down >= (self._prev_proxy_down or 0):
                    p_up_bps = (p_up - self._prev_proxy_up) / eff_dt
                    p_down_bps = (p_down - (self._prev_proxy_down or 0)) / eff_dt
                if d_up >= (self._prev_direct_up or 0) and d_down >= (self._prev_direct_down or 0):
                    d_up_bps = (d_up - (self._prev_direct_up or 0)) / eff_dt
                    d_down_bps = (d_down - (self._prev_direct_down or 0)) / eff_dt

        self._prev_ts = ts
        self._prev_proxy_up = p_up
        self._prev_proxy_down = p_down
        self._prev_direct_up = d_up
        self._prev_direct_down = d_down

        self._hist_down.append(p_down_bps)
        self._hist_up.append(p_up_bps)

        proxy_running = bool(raw.get("proxy_running", active))
        system_proxy_active = bool(raw.get("system_proxy_active", False))
        system_proxy_occupied = bool(raw.get("system_proxy_occupied", False))
        system_proxy_external = str(raw.get("system_proxy_external") or "")
        tun_running = bool(raw.get("tun_running", False))
        tun_enabled = bool(raw.get("tun_enabled", tun_running))
        clash_bridge_active = bool(raw.get("clash_bridge_active", False))
        tun_standby_for_clash = bool(raw.get("tun_standby_for_clash", False))
        direct_passthrough = bool(raw.get("direct_passthrough", True))

        snap = ProxyTrafficSnapshot(
            enabled=True,
            running=True,
            active=active,
            name=name,
            mode=mode,
            mode_label=mode_label,
            proxy_up_bps=p_up_bps,
            proxy_down_bps=p_down_bps,
            proxy_total_up=p_up,
            proxy_total_down=p_down,
            direct_up_bps=d_up_bps,
            direct_down_bps=d_down_bps,
            direct_total_up=d_up,
            direct_total_down=d_down,
            proxy_running=proxy_running,
            system_proxy_active=system_proxy_active,
            system_proxy_occupied=system_proxy_occupied,
            system_proxy_external=system_proxy_external,
            tun_enabled=tun_enabled,
            tun_running=tun_running,
            clash_bridge_active=clash_bridge_active,
            tun_standby_for_clash=tun_standby_for_clash,
            direct_passthrough=direct_passthrough,
        )
        return snap, tuple(self._hist_down), tuple(self._hist_up)


# ── 常驻后台流量监控器 ──


class TrafficMonitor(QObject):
    """单常驻后台线程实时流量采集器，每秒向主线程发射 TrafficSnapshot。"""

    traffic_updated = Signal(object)

    def __init__(
        self,
        plugin_manager=None,
        interval_sec: float = 1.0,
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self._pm = plugin_manager
        self._interval = max(0.5, float(interval_sec))
        self._sys_sampler = SystemTrafficSampler()
        self._proxy_sampler = ProxyTrafficSampler()
        self._lock = threading.Lock()
        self._enabled = True
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_snapshot: Optional[TrafficSnapshot] = None

    def set_plugin_manager(self, plugin_manager):
        with self._lock:
            self._pm = plugin_manager
        self.refresh_now()

    def get_last_snapshot(self) -> Optional[TrafficSnapshot]:
        with self._lock:
            return self._last_snapshot

    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="ToudaTrafficMonitor",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 0.6):
        self._stop_event.set()
        self._wake_event.set()
        t = self._thread
        self._thread = None
        if t is not None and t.is_alive():
            try:
                t.join(timeout=timeout)
            except Exception:
                pass

    def set_enabled(self, enabled: bool):
        flag = bool(enabled)
        with self._lock:
            changed = self._enabled != flag
            self._enabled = flag
            if flag and changed:
                self._sys_sampler.reset_baseline()
                self._proxy_sampler.reset_baseline()
        if changed:
            self._wake_event.set()

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def refresh_now(self):
        """立即唤醒后台采集线程采样一次（用于插件启停后立刻刷新 UI）。"""
        self._wake_event.set()

    def reset_session(self):
        """重置本次会话本机累计流量与波形历史并立即刷新一次。"""
        with self._lock:
            self._sys_sampler.reset_session()
            self._proxy_sampler.reset_history()
        self._wake_event.set()

    def _collect_proxy_raw(self) -> Optional[dict]:
        with self._lock:
            pm = self._pm
        if pm is None:
            return None
        getter = getattr(pm, "get_traffic_providers", None)
        if not callable(getter):
            return None
        try:
            providers = getter()
        except Exception:
            return None
        if not providers:
            return None
        # 目前仅有一个代理流量提供者（WebVPN代理）；多提供者时取首个有效快照
        # 若插件已启用但单次采集出现瞬态异常，仍保留 enabled 状态避免胶囊单/双行闪烁跳变
        first_name = "WebVPN全局代理"
        for name, obj in providers:
            first_name = str(name or first_name)
            try:
                res = obj.get_traffic_stats()
                if isinstance(res, dict):
                    return res
            except Exception:
                logger.debug("采集插件流量失败", exc_info=True)
        return {
            "name": first_name,
            "running": False,
            "active": False,
            "mode": "",
            "mode_label": "未运行",
        }

    def sample_once(self) -> TrafficSnapshot:
        now = time.monotonic()
        proxy_raw = self._collect_proxy_raw()
        sys_rows = self._sys_sampler.read_rows()
        with self._lock:
            sys_rate, adapters, hist_d, hist_u = self._sys_sampler.sample(now=now, rows=sys_rows)
            proxy_snap, p_hist_d, p_hist_u = self._proxy_sampler.sample(proxy_raw, now=now)
            snap = TrafficSnapshot(
                timestamp=now,
                system=sys_rate,
                active_adapters=adapters,
                proxy=proxy_snap,
                history_down=hist_d,
                history_up=hist_u,
                proxy_history_down=p_hist_d,
                proxy_history_up=p_hist_u,
            )
            self._last_snapshot = snap
        return snap

    def _loop(self):
        while not self._stop_event.is_set():
            if not self.is_enabled():
                self._wake_event.wait(timeout=2.0)
                self._wake_event.clear()
                continue

            try:
                snap = self.sample_once()
                if not self._stop_event.is_set():
                    self.traffic_updated.emit(snap)
            except RuntimeError:
                # QObject 已销毁，安全退出线程
                break
            except Exception:
                logger.debug("实时流量采样周期异常", exc_info=True)

            self._wake_event.wait(timeout=self._interval)
            self._wake_event.clear()
