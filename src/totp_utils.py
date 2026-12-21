"""TOTP 共享工具库：密钥校验、URI/Google 迁移码解析、二维码编解码、DPAPI 与加密备份、剪贴板自动清理。

设计要点：
- 零 PIL / 零 numpy 依赖：直接通过 PySide6 QImage + zxingcpp 解码二维码，segno 生成二维码；
- 纯 Python 解析 Google Authenticator `otpauth-migration://` protobuf 载荷；
- Windows DPAPI 透明用户级加密，兼容旧格式并优雅降级；
- 标准库 PBKDF2-HMAC-SHA256 + SHA256-CTR + Encrypt-then-MAC HMAC-SHA256 加密备份。
"""

from __future__ import annotations

import base64
import email.utils
import hashlib
import hmac
import io
import json
import math
import os
import secrets
import socket
import struct
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Callable, Iterable, Optional
from urllib.parse import parse_qs, quote, unquote, urlparse

import pyotp
import shiboken6
from PySide6.QtCore import QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    FluentIcon as FIF,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
)

from src.logging_config import logger


_DIGEST_MAP = {
    "SHA1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA512": hashlib.sha512,
}


@dataclass
class TotpEntryData:
    """解析后的 TOTP 条目中间结构（明文密钥仅存在于内存中）。"""

    name: str
    secret: str
    issuer: str = ""
    account: str = ""
    digits: int = 6
    period: int = 30
    algorithm: str = "SHA1"


# ── Base32 & TOTP 生成 ──


def normalize_secret(raw: str) -> str:
    """清洗并校验 Base32 密钥（移除空格与连字符，转大写，验证合法性）。"""
    cleaned = "".join(ch for ch in str(raw or "").strip().upper() if ch not in (" ", "-", "\t", "\r", "\n"))
    if not cleaned:
        raise ValueError("密钥不能为空")
    padded = cleaned + "=" * ((8 - len(cleaned) % 8) % 8)
    try:
        decoded = base64.b32decode(padded, casefold=True)
    except Exception as e:
        raise ValueError(f"无效的 Base32 密钥: {e}") from e
    if not decoded:
        raise ValueError("无效的 Base32 密钥")
    return cleaned.rstrip("=")


def normalize_algorithm(alg: str) -> str:
    v = str(alg or "SHA1").strip().upper().replace("-", "")
    return v if v in _DIGEST_MAP else "SHA1"


_NTP_SERVERS = (
    "ntp.aliyun.com",
    "ntp.tencent.com",
    "cn.pool.ntp.org",
    "time.windows.com",
)
_HTTP_TIME_URLS = (
    "https://www.baidu.com",
    "https://www.qq.com",
    "https://connectivitycheck.gstatic.com/generate_204",
)
_NTP_DELTA = 2208988800
_MIN_VALID_EPOCH = 1_577_836_800.0  # 2020-01-01 00:00:00 UTC


def _query_ntp_offset(host: str, timeout: float = 1.2) -> Optional[tuple[float, float]]:
    """向单个 SNTP 服务器查询 (server_utc - local_wall, rtt_sec)。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(timeout)
            packet = b"\x1b" + 47 * b"\x00"
            t1 = time.time()
            m1 = time.monotonic()
            sock.sendto(packet, (host, 123))
            data, _ = sock.recvfrom(1024)
            m4 = time.monotonic()
            w4 = time.time()
    except Exception:
        return None

    if len(data) < 48:
        return None
    # 校时瞬间若发生本机时钟大幅跳变，丢弃本次样本
    if abs((w4 - t1) - (m4 - m1)) > 0.5:
        return None
    li = (data[0] >> 6) & 0x3
    mode = data[0] & 0x7
    stratum = data[1]
    if li == 3 or mode != 4 or stratum < 1 or stratum > 15:
        return None

    t2_sec, t2_frac = struct.unpack("!II", data[32:40])
    t3_sec, t3_frac = struct.unpack("!II", data[40:48])
    t2 = (t2_sec - _NTP_DELTA) + (t2_frac / 4294967296.0)
    t3 = (t3_sec - _NTP_DELTA) + (t3_frac / 4294967296.0)
    if t2 < _MIN_VALID_EPOCH or t3 < _MIN_VALID_EPOCH:
        return None

    t4 = t1 + (m4 - m1)
    offset = ((t2 - t1) + (t3 - t4)) / 2.0
    delay = (t4 - t1) - (t3 - t2)
    if delay < -0.1 or delay > 2.0:
        return None
    return offset, max(0.0, delay)


def _query_http_offset(url: str, timeout: float = 2.5) -> Optional[tuple[float, float]]:
    """从 HTTP HEAD Date 响应头估算 (server_utc - local_wall, rtt_sec)。"""
    try:
        req = urllib.request.Request(
            url,
            method="HEAD",
            headers={"User-Agent": "ToudaWiFi/1.0"},
        )
        t1 = time.time()
        m1 = time.monotonic()
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            date_hdr = resp.headers.get("Date")
        m2 = time.monotonic()
    except Exception:
        return None

    if not date_hdr:
        return None
    try:
        srv_ts = email.utils.parsedate_to_datetime(date_hdr).timestamp()
    except Exception:
        return None
    rtt = m2 - m1
    if srv_ts < _MIN_VALID_EPOCH or rtt < 0.0 or rtt > 3.0:
        return None
    # HTTP Date 向下取整到整秒，加 0.5s 做无偏中点补偿
    offset = (srv_ts + 0.5) - (t1 + rtt / 2.0)
    return offset, rtt


class TotpClockSync:
    """线程安全的轻量级网络校时器（SNTP 优先，HTTP Date 降级，支持时钟跳变/休眠自愈）。"""

    _lock = threading.RLock()
    _enabled: bool = True
    _offset_sec: float = 0.0
    _synced: bool = False
    _syncing: bool = False
    _source: str = ""
    _last_error: str = ""
    _last_sync_mono: float = 0.0
    _last_sync_wall: float = 0.0
    _last_attempt_mono: float = 0.0
    _resync_interval_sec: float = 1800.0
    _fail_cooldown_sec: float = 10.0
    _listeners: list[Callable[[dict], None]] = []
    _sync_event = threading.Event()
    _sync_event.set()

    @classmethod
    def set_enabled(cls, enabled: bool):
        with cls._lock:
            cls._enabled = bool(enabled)
        cls._notify_listeners()

    @classmethod
    def is_enabled(cls) -> bool:
        with cls._lock:
            return cls._enabled

    @classmethod
    def is_synced(cls) -> bool:
        with cls._lock:
            return cls._synced

    @classmethod
    def is_syncing(cls) -> bool:
        with cls._lock:
            return cls._syncing

    @classmethod
    def get_status(cls) -> dict:
        with cls._lock:
            return {
                "enabled": cls._enabled,
                "synced": cls._synced,
                "syncing": cls._syncing,
                "offset_sec": cls._offset_sec,
                "source": cls._source,
                "error": cls._last_error,
            }

    @classmethod
    def add_listener(cls, cb: Callable[[dict], None]):
        if not callable(cb):
            return
        with cls._lock:
            if cb not in cls._listeners:
                cls._listeners.append(cb)

    @classmethod
    def remove_listener(cls, cb: Callable[[dict], None]):
        with cls._lock:
            cls._listeners = [fn for fn in cls._listeners if fn != cb]

    @classmethod
    def _notify_listeners(cls):
        status = cls.get_status()
        with cls._lock:
            callbacks = list(cls._listeners)
        for cb in callbacks:
            try:
                cb(dict(status))
            except Exception:
                pass

    @classmethod
    def reset(cls, *, clear_listeners: bool = False):
        """重置内部状态（主要用于单元测试隔离）。"""
        with cls._lock:
            cls._enabled = True
            cls._offset_sec = 0.0
            cls._synced = False
            cls._syncing = False
            cls._source = ""
            cls._last_error = ""
            cls._last_sync_mono = 0.0
            cls._last_sync_wall = 0.0
            cls._last_attempt_mono = 0.0
            if clear_listeners:
                cls._listeners.clear()
            cls._sync_event.set()

    @classmethod
    def apply_offset(cls, offset_sec: float, source: str = "manual"):
        """显式应用时钟偏移（offset = server_utc - local_wall）。"""
        with cls._lock:
            cls._offset_sec = float(offset_sec)
            cls._source = str(source or "manual")
            cls._synced = True
            cls._last_error = ""
            cls._last_sync_wall = time.time()
            cls._last_sync_mono = time.monotonic()
            cls._last_attempt_mono = cls._last_sync_mono
        cls._notify_listeners()

    @classmethod
    def _probe_ntp_parallel(cls, timeout: float = 1.5) -> Optional[tuple[float, str]]:
        samples: list[tuple[float, float, str]] = []
        samples_lock = threading.Lock()
        done = threading.Event()
        remaining = [len(_NTP_SERVERS)]

        def _worker(host: str):
            res = _query_ntp_offset(host, timeout=1.2)
            with samples_lock:
                if res is not None:
                    off, rtt = res
                    samples.append((off, rtt, host))
                    if len(samples) >= 2:
                        ordered = sorted(samples, key=lambda x: x[1])
                        if abs(ordered[0][0] - ordered[1][0]) <= 1.5:
                            done.set()
                remaining[0] -= 1
                if remaining[0] <= 0:
                    done.set()

        for host in _NTP_SERVERS:
            t = threading.Thread(target=_worker, args=(host,), daemon=True, name=f"totp-ntp-{host}")
            t.start()

        done.wait(timeout=timeout)
        with samples_lock:
            snap = list(samples)
        if not snap:
            return None
        ordered = sorted(snap, key=lambda x: x[1])
        if len(ordered) >= 2 and abs(ordered[0][0] - ordered[1][0]) <= 1.5:
            avg_offset = (ordered[0][0] + ordered[1][0]) / 2.0
            return avg_offset, f"NTP ({ordered[0][2]})"
        if len(ordered) >= 3:
            by_off = sorted(ordered, key=lambda x: x[0])
            mid = by_off[len(by_off) // 2]
            return mid[0], f"NTP ({mid[2]})"
        best = ordered[0]
        return best[0], f"NTP ({best[2]})"

    @classmethod
    def sync_now(cls, force: bool = False) -> bool:
        """同步执行一次网络校时（SNTP 优先，HTTP Date 降级）。"""
        wait_inflight = False
        with cls._lock:
            if not cls._enabled:
                return False
            if cls._syncing:
                wait_inflight = True
            else:
                now_mono = time.monotonic()
                if not force:
                    if cls._synced and (now_mono - cls._last_sync_mono) < cls._resync_interval_sec:
                        return True
                    if cls._last_attempt_mono > 0.0 and (now_mono - cls._last_attempt_mono) < cls._fail_cooldown_sec:
                        return cls._synced
                cls._syncing = True
                cls._last_attempt_mono = now_mono
                cls._sync_event.clear()

        if wait_inflight:
            cls._sync_event.wait(timeout=3.0)
            return cls.is_synced()

        result: Optional[tuple[float, str]] = None
        try:
            result = cls._probe_ntp_parallel(timeout=1.5)
            if result is None:
                for url in _HTTP_TIME_URLS:
                    http_res = _query_http_offset(url, timeout=2.5)
                    if http_res is not None:
                        host = urlparse(url).netloc or url
                        result = (http_res[0], f"HTTP ({host})")
                        break

            with cls._lock:
                if result is not None:
                    offset, source = result
                    cls._offset_sec = float(offset)
                    cls._source = source
                    cls._synced = True
                    cls._last_error = ""
                    cls._last_sync_wall = time.time()
                    cls._last_sync_mono = time.monotonic()
                    if abs(offset) >= 2.0:
                        direction = "慢" if offset > 0 else "快"
                        logger.warning(
                            f"检测到本机系统时钟偏差（{direction} {abs(offset):.2f}s，来源 {source}），TOTP 已自动校准"
                        )
                    else:
                        logger.info(f"TOTP 网络校时完成（偏移 {offset:+.2f}s，来源 {source}）")
                    ok = True
                else:
                    cls._last_error = "NTP 与 HTTP 校时均不可用"
                    logger.info("TOTP 网络校时暂不可用，继续使用当前时钟")
                    ok = False
        except Exception as e:
            with cls._lock:
                cls._last_error = str(e)
            ok = False
        finally:
            with cls._lock:
                cls._syncing = False
                cls._sync_event.set()
            cls._notify_listeners()
        return ok

    @classmethod
    def sync_async(cls, force: bool = False):
        """在后台守护线程中异步触发网络校时（自动去重与冷却）。"""
        with cls._lock:
            if not cls._enabled or cls._syncing:
                return
            now_mono = time.monotonic()
            if not force:
                if cls._synced and (now_mono - cls._last_sync_mono) < cls._resync_interval_sec:
                    return
                if cls._last_attempt_mono > 0.0 and (now_mono - cls._last_attempt_mono) < cls._fail_cooldown_sec:
                    return
        t = threading.Thread(
            target=cls.sync_now,
            kwargs={"force": force},
            daemon=True,
            name="totp-clock-sync",
        )
        t.start()

    @classmethod
    def ensure_synced(cls, timeout: float = 1.0) -> bool:
        """确保已完成校时（若尚未同步则触发并限时等待）。"""
        with cls._lock:
            if not cls._enabled:
                return False
            if cls._synced:
                return True
        cls.sync_async(force=False)
        cls._sync_event.wait(timeout=max(0.05, float(timeout)))
        return cls.is_synced()

    @classmethod
    def now(cls) -> float:
        """返回经网络校时补偿后的 UTC 时间戳（检测系统时钟修正与休眠唤醒）。"""
        w = time.time()
        trigger_resync: Optional[bool] = None  # None=不触发, True=force, False=normal
        with cls._lock:
            if not cls._enabled or not cls._synced:
                return w
            m = time.monotonic()
            wall_delta = (w - cls._last_sync_wall) - (m - cls._last_sync_mono)
            if abs(wall_delta) > 2.0:
                if abs(cls._offset_sec) >= 1.5 and abs(wall_delta - cls._offset_sec) <= 2.0:
                    # 用户/系统刚刚把本机时钟修正到了真实时间：立即归零旧偏移，防双倍叠加
                    cls._offset_sec = 0.0
                    cls._synced = False
                    cls._last_sync_wall = w
                    cls._last_sync_mono = m
                    result_ts = w
                else:
                    # 休眠唤醒或其他系统时间跳变：更新锚点，保留当前偏移并后台重校准
                    cls._last_sync_wall = w
                    cls._last_sync_mono = m
                    result_ts = w + cls._offset_sec
                trigger_resync = True
            else:
                if (m - cls._last_sync_mono) >= cls._resync_interval_sec:
                    trigger_resync = False
                result_ts = w + cls._offset_sec

        if trigger_resync is not None:
            cls.sync_async(force=trigger_resync)
        return result_ts


def get_totp_now() -> float:
    """获取用于 TOTP 计算的校准 UTC 时间戳。"""
    return TotpClockSync.now()


def ms_until_next_second(now: Optional[float] = None, *, min_ms: int = 20) -> int:
    """计算距离下一个校准整秒边界（+15ms 缓冲）的毫秒数，避免定时器跨秒提前触发。"""
    t = get_totp_now() if now is None else float(now)
    frac = t - math.floor(t)
    delay_ms = int(math.ceil((1.0 - frac) * 1000.0)) + 15
    return max(min_ms, min(1050, delay_ms))


def generate_totp(
    secret: str,
    *,
    digits: int = 6,
    period: int = 30,
    algorithm: str = "SHA1",
    at_time: Optional[float] = None,
    use_clock_sync: bool = True,
) -> tuple[str, int, int]:
    """生成 TOTP 动态口令，返回 (code, remaining_sec, period)。"""
    norm_secret = normalize_secret(secret)
    d = 8 if int(digits or 6) == 8 else 6
    p = max(10, int(period or 30))
    alg = normalize_algorithm(algorithm)
    digest = _DIGEST_MAP[alg]
    totp = pyotp.TOTP(norm_secret, digits=d, interval=p, digest=digest)
    if at_time is None:
        now = get_totp_now() if use_clock_sync else time.time()
    else:
        now = float(at_time)
    now_sec = math.floor(now)
    counter = max(0, now_sec // p)
    code = totp.generate_otp(counter)
    remain = p - (now_sec % p)
    return str(code).zfill(d), int(remain), p


def is_expiring_soon(remaining: int, threshold: int = 3) -> bool:
    return int(remaining) <= max(1, int(threshold))


# ── otpauth:// 与 Google Authenticator 迁移码解析 ──


def parse_otpauth_uri(uri: str) -> Optional[TotpEntryData]:
    """解析标准 otpauth://totp/... URI。"""
    text = str(uri or "").strip()
    if not text.lower().startswith("otpauth://"):
        return None
    parsed = urlparse(text)
    if parsed.scheme.lower() != "otpauth":
        return None
    if parsed.netloc.lower() != "totp":
        return None

    qs = parse_qs(parsed.query)
    raw_secret = (qs.get("secret") or [""])[0]
    if not raw_secret:
        return None
    try:
        secret = normalize_secret(raw_secret)
    except ValueError:
        return None

    label = unquote(parsed.path.lstrip("/")).strip()
    issuer = unquote((qs.get("issuer") or [""])[0]).strip()
    account = ""
    if ":" in label:
        lbl_issuer, lbl_account = label.split(":", 1)
        if not issuer:
            issuer = lbl_issuer.strip()
        account = lbl_account.strip()
    else:
        account = label

    try:
        digits = int((qs.get("digits") or ["6"])[0])
    except ValueError:
        digits = 6
    if digits not in (6, 8):
        digits = 6

    try:
        period = int((qs.get("period") or ["30"])[0])
    except ValueError:
        period = 30
    if period < 10 or period > 300:
        period = 30

    alg = normalize_algorithm((qs.get("algorithm") or ["SHA1"])[0])
    name = issuer or account or "未命名令牌"
    if issuer and account and issuer.lower() != account.lower():
        name = f"{issuer} ({account})"
    return TotpEntryData(
        name=name,
        secret=secret,
        issuer=issuer,
        account=account,
        digits=digits,
        period=period,
        algorithm=alg,
    )


def build_otpauth_uri(
    *,
    name: str,
    secret: str,
    issuer: str = "",
    account: str = "",
    digits: int = 6,
    period: int = 30,
    algorithm: str = "SHA1",
) -> str:
    """构造标准 otpauth://totp/... URI（用于二维码导出供手机扫码）。"""
    norm_secret = normalize_secret(secret)
    iss = (issuer or "").strip()
    acc = (account or "").strip() or (name or "account").strip()
    label = f"{iss}:{acc}" if iss else acc
    params = [f"secret={quote(norm_secret, safe='')}"]
    if iss:
        params.append(f"issuer={quote(iss, safe='')}")
    alg = normalize_algorithm(algorithm)
    if alg != "SHA1":
        params.append(f"algorithm={alg}")
    d = 8 if int(digits or 6) == 8 else 6
    if d != 6:
        params.append(f"digits={d}")
    p = max(10, int(period or 30))
    if p != 30:
        params.append(f"period={p}")
    return f"otpauth://totp/{quote(label, safe=':@')}?{'&'.join(params)}"


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 64:
            raise ValueError("protobuf varint 溢出")
    raise ValueError("protobuf varint 意外截断")


def _iter_pb_fields(buf: bytes):
    pos = 0
    n = len(buf)
    while pos < n:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:  # varint
            val, pos = _read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 2:  # length-delimited
            length, pos = _read_varint(buf, pos)
            end = pos + length
            if end > n:
                raise ValueError("protobuf 字段长度越界")
            yield field_num, wire_type, buf[pos:end]
            pos = end
        elif wire_type == 1:  # 64-bit
            if pos + 8 > n:
                raise ValueError("protobuf fixed64 越界")
            yield field_num, wire_type, buf[pos : pos + 8]
            pos += 8
        elif wire_type == 5:  # 32-bit
            if pos + 4 > n:
                raise ValueError("protobuf fixed32 越界")
            yield field_num, wire_type, buf[pos : pos + 4]
            pos += 4
        else:
            raise ValueError(f"不支持的 protobuf wire type: {wire_type}")


def parse_google_migration_uri(uri: str) -> list[TotpEntryData]:
    """纯 Python 解析 Google Authenticator `otpauth-migration://offline?data=...` 批量迁移码。"""
    text = str(uri or "").strip()
    if not text.lower().startswith("otpauth-migration://"):
        return []
    parsed = urlparse(text)
    qs = parse_qs(parsed.query)
    raw_data = (qs.get("data") or [""])[0]
    if not raw_data:
        return []
    b64 = raw_data.replace(" ", "+")
    b64 += "=" * ((4 - len(b64) % 4) % 4)
    try:
        payload = base64.b64decode(b64)
    except Exception:
        return []

    alg_map = {1: "SHA1", 2: "SHA256", 3: "SHA512"}
    digit_map = {1: 6, 2: 8}
    entries: list[TotpEntryData] = []

    try:
        for field_num, wire_type, value in _iter_pb_fields(payload):
            if field_num != 1 or wire_type != 2:
                continue
            secret_bytes = b""
            raw_name = ""
            issuer = ""
            alg = "SHA1"
            digits = 6
            otp_type = 2  # 默认 TOTP
            for fn, wt, v in _iter_pb_fields(value):
                if fn == 1 and wt == 2:
                    secret_bytes = v
                elif fn == 2 and wt == 2:
                    raw_name = v.decode("utf-8", errors="replace").strip()
                elif fn == 3 and wt == 2:
                    issuer = v.decode("utf-8", errors="replace").strip()
                elif fn == 4 and wt == 0:
                    alg = alg_map.get(int(v), "SHA1")
                elif fn == 5 and wt == 0:
                    digits = digit_map.get(int(v), 6)
                elif fn == 6 and wt == 0:
                    otp_type = int(v)
            # 跳过 HOTP (1)，仅保留 TOTP (2 或未指定 0)
            if otp_type == 1 or not secret_bytes:
                continue
            secret_b32 = base64.b32encode(secret_bytes).decode("ascii").rstrip("=")
            account = raw_name
            if ":" in raw_name:
                p_iss, p_acc = raw_name.split(":", 1)
                if not issuer:
                    issuer = p_iss.strip()
                account = p_acc.strip()
            display_name = issuer or account or "导入令牌"
            if issuer and account and issuer.lower() != account.lower():
                display_name = f"{issuer} ({account})"
            entries.append(
                TotpEntryData(
                    name=display_name,
                    secret=secret_b32,
                    issuer=issuer,
                    account=account,
                    digits=digits,
                    period=30,
                    algorithm=alg,
                )
            )
    except Exception as e:
        logger.warning(f"解析 Google 迁移码失败: {e}")
        return []
    return entries


def parse_import_text(raw: str) -> list[TotpEntryData]:
    """解析用户输入/扫码文本，支持多行 otpauth://、otpauth-migration:// 或纯 Base32 密钥。"""
    text = str(raw or "").strip()
    if not text:
        return []
    results: list[TotpEntryData] = []
    for line in text.splitlines():
        token = line.strip()
        if not token:
            continue
        low = token.lower()
        if low.startswith("otpauth-migration://"):
            results.extend(parse_google_migration_uri(token))
        elif low.startswith("otpauth://"):
            item = parse_otpauth_uri(token)
            if item is not None:
                results.append(item)
        else:
            try:
                sec = normalize_secret(token)
                results.append(TotpEntryData(name="未命名令牌", secret=sec))
            except ValueError:
                continue
    return results


# ── 二维码识别与生成（零 PIL / 零 numpy） ──


def decode_qr_from_qimage(img: QImage) -> list[str]:
    """从 PySide6 QImage 解码所有二维码文本。"""
    if img is None or img.isNull():
        return []
    gray = img.convertToFormat(QImage.Format.Format_Grayscale8)
    w, h = gray.width(), gray.height()
    if w <= 0 or h <= 0:
        return []
    bpl = gray.bytesPerLine()
    raw = bytes(gray.constBits())
    if bpl == w:
        packed = raw[: w * h]
    else:
        packed = b"".join(raw[y * bpl : y * bpl + w] for y in range(h))
    view = memoryview(packed).cast("B", (h, w))
    import zxingcpp

    barcodes = zxingcpp.read_barcodes(
        view,
        formats=zxingcpp.BarcodeFormat.QRCode,
        try_rotate=True,
        try_downscale=True,
        try_invert=True,
    )
    texts: list[str] = []
    for bc in barcodes:
        t = (bc.text or "").strip()
        if t and t not in texts:
            texts.append(t)
    return texts


def decode_qr_from_file(path: str) -> list[str]:
    """从本地图片文件解码二维码文本。"""
    if not path or not os.path.exists(path):
        return []
    img = QImage(path)
    return decode_qr_from_qimage(img)


def decode_qr_from_clipboard() -> list[str]:
    """从系统剪贴板读取图片二维码或 otpauth 文本。"""
    cb = QApplication.clipboard()
    if cb is None:
        return []
    img = cb.image()
    if img is not None and not img.isNull():
        res = decode_qr_from_qimage(img)
        if res:
            return res
    text = (cb.text() or "").strip()
    if text:
        return [text]
    return []


def render_qr_qpixmap(text: str, scale: int = 6, border: int = 4) -> QPixmap:
    """使用 segno 纯 Python 生成二维码 QPixmap。"""
    import segno

    qr = segno.make(text, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="png", scale=max(2, int(scale)), border=max(1, int(border)))
    pm = QPixmap()
    pm.loadFromData(buf.getvalue(), "PNG")
    return pm


# ── Windows DPAPI 透明加密 ──


def dpapi_encrypt(plaintext: str) -> str:
    """使用 Windows DPAPI（当前登录用户）加密字符串；非 Windows 回退 b64。"""
    data = str(plaintext or "").encode("utf-8")
    if sys.platform == "win32":
        try:
            import win32crypt

            blob = win32crypt.CryptProtectData(data, "ToudaTOTP", None, None, None, 0)
            return "dpapi:" + base64.b64encode(blob).decode("ascii")
        except Exception as e:
            logger.warning(f"DPAPI 加密失败，回退 Base64: {e}")
    return "b64:" + base64.b64encode(data).decode("ascii")


def dpapi_decrypt(encoded: str) -> str:
    """解密 dpapi:/b64: 格式的密钥；损坏或非当前用户加密的密文抛出 ValueError。"""
    text = str(encoded or "").strip()
    if not text:
        return ""
    if text.startswith("dpapi:"):
        if sys.platform != "win32":
            raise ValueError("非 Windows 平台无法解密 DPAPI 密文")
        try:
            import win32crypt

            raw = base64.b64decode(text[6:].encode("ascii"))
            _desc, plain = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
            return plain.decode("utf-8")
        except Exception as e:
            raise ValueError(f"DPAPI 解密失败: {e}") from e
    if text.startswith("b64:"):
        try:
            return base64.b64decode(text[4:].encode("ascii")).decode("utf-8")
        except Exception as e:
            raise ValueError(f"Base64 解密失败: {e}") from e
    return text


# ── 口令加密备份（纯标准库 PBKDF2-HMAC-SHA256 + SHA256-CTR + Encrypt-then-MAC） ──


_BACKUP_FORMAT = "touda-totp-backup"
_BACKUP_VERSION = 1
_BACKUP_ITERATIONS = 200_000


def _sha256_ctr_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    block_size = 32
    counter = 0
    for offset in range(0, len(data), block_size):
        ks = hashlib.sha256(key + nonce + counter.to_bytes(8, "big")).digest()
        chunk = data[offset : offset + block_size]
        for i, b in enumerate(chunk):
            out[offset + i] = b ^ ks[i]
        counter += 1
    return bytes(out)


def encrypt_backup_payload(entries: list[dict], passphrase: str) -> dict:
    """将 TOTP 条目列表加密为可跨机迁移的 JSON 字典。"""
    pwd = str(passphrase or "")
    if len(pwd) < 4:
        raise ValueError("备份口令长度不能少于 4 位")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pwd.encode("utf-8"), salt, _BACKUP_ITERATIONS, dklen=64)
    enc_key, mac_key = dk[:32], dk[32:]
    plaintext = json.dumps({"entries": entries}, ensure_ascii=False).encode("utf-8")
    ciphertext = _sha256_ctr_xor(enc_key, nonce, plaintext)
    mac_input = _BACKUP_VERSION.to_bytes(4, "big") + salt + nonce + ciphertext
    mac = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    return {
        "format": _BACKUP_FORMAT,
        "version": _BACKUP_VERSION,
        "kdf": "pbkdf2-sha256",
        "iterations": _BACKUP_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        "mac": base64.b64encode(mac).decode("ascii"),
    }


def decrypt_backup_payload(payload: dict, passphrase: str) -> list[dict]:
    """校验 MAC 并解密加密备份，返回条目列表。"""
    if not isinstance(payload, dict) or payload.get("format") != _BACKUP_FORMAT:
        raise ValueError("不是有效的 Touda TOTP 加密备份文件")
    version = int(payload.get("version") or 0)
    if version != _BACKUP_VERSION:
        raise ValueError(f"不支持的备份版本: {version}")
    iterations = int(payload.get("iterations") or _BACKUP_ITERATIONS)
    if iterations < 10_000 or iterations > 2_000_000:
        raise ValueError("备份文件参数异常")
    try:
        salt = base64.b64decode(str(payload["salt"]))
        nonce = base64.b64decode(str(payload["nonce"]))
        ciphertext = base64.b64decode(str(payload["ciphertext"]))
        expected_mac = base64.b64decode(str(payload["mac"]))
    except Exception as e:
        raise ValueError("备份文件格式已损坏") from e

    dk = hashlib.pbkdf2_hmac("sha256", str(passphrase or "").encode("utf-8"), salt, iterations, dklen=64)
    enc_key, mac_key = dk[:32], dk[32:]
    mac_input = version.to_bytes(4, "big") + salt + nonce + ciphertext
    actual_mac = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    if not hmac.compare_digest(actual_mac, expected_mac):
        raise ValueError("密码错误或备份文件已被篡改")

    plaintext = _sha256_ctr_xor(enc_key, nonce, ciphertext)
    try:
        obj = json.loads(plaintext.decode("utf-8"))
        entries = obj.get("entries")
        if not isinstance(entries, list):
            raise ValueError("缺少 entries 字段")
        return entries
    except Exception as e:
        raise ValueError(f"解密后数据解析失败: {e}") from e


# ── 剪贴板定时自动清理守护 ──


class ClipboardGuard:
    """主线程剪贴板定时自动清理：仅当剪贴板内容仍为该口令时才清空，防误删新复制内容。"""

    _timer: Optional[QTimer] = None
    _expected_code: str = ""

    @classmethod
    def copy_code(cls, code: str, *, clear_after_sec: int = 30, app=None) -> bool:
        target_app = app or QApplication.instance()
        if target_app is None:
            return False
        cb = target_app.clipboard()
        if cb is None:
            return False
        text = str(code or "")
        cb.setText(text)
        cls._expected_code = text

        if cls._timer is not None:
            try:
                cls._timer.stop()
            except RuntimeError:
                cls._timer = None

        sec = int(clear_after_sec or 0)
        if sec > 0 and text:
            timer = cls._timer
            if timer is None:
                timer = QTimer(target_app)
                timer.setSingleShot(True)
                timer.timeout.connect(cls._on_timeout)
                cls._timer = timer
            timer.start(sec * 1000)
        return True

    @classmethod
    def _on_timeout(cls):
        expected = cls._expected_code
        cls._expected_code = ""
        if not expected:
            return
        app = QApplication.instance()
        if app is None:
            return
        cb = app.clipboard()
        if cb is None:
            return
        try:
            if cb.text() == expected:
                cb.clear()
                logger.info("已自动清理剪贴板中的 TOTP 动态口令")
        except Exception:
            pass

    @classmethod
    def cancel(cls):
        cls._expected_code = ""
        if cls._timer is not None:
            try:
                cls._timer.stop()
            except RuntimeError:
                cls._timer = None


# ── 屏幕框选截屏识别二维码控件与通用导入对话框 ──


class ScreenCaptureOverlay(QDialog):
    """全屏半透明框选截屏模态蒙层：支持多屏与高 DPI，拖拽框选区域后记录 captured_image 并发射 captured(QImage)。"""

    captured = Signal(QImage)
    cancelled = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Dialog
        )
        self.setWindowModality(Qt.ApplicationModal)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setCursor(Qt.CrossCursor)
        self.setMouseTracking(True)
        self._origin: Optional[QPoint] = None
        self._current: Optional[QPoint] = None
        self.captured_image: Optional[QImage] = None

        screens = QGuiApplication.screens()
        if screens:
            virtual_rect = screens[0].geometry()
            for scr in screens[1:]:
                virtual_rect = virtual_rect.united(scr.geometry())
            dpr = max((float(scr.devicePixelRatio() or 1.0) for scr in screens), default=1.0)
        else:
            virtual_rect = QRect(0, 0, 1920, 1080)
            dpr = 1.0

        self._virtual_rect = virtual_rect
        self._dpr = dpr
        self._full_pixmap = self._grab_virtual_desktop(screens, virtual_rect, dpr)
        self.setGeometry(virtual_rect)

    @staticmethod
    def _grab_virtual_desktop(screens, virtual_rect: QRect, dpr: float = 1.0) -> QPixmap:
        scale = max(1.0, float(dpr or 1.0))
        phys_w = max(1, int(round(virtual_rect.width() * scale)))
        phys_h = max(1, int(round(virtual_rect.height() * scale)))
        canvas = QPixmap(phys_w, phys_h)
        canvas.setDevicePixelRatio(scale)
        canvas.fill(Qt.black)
        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        for scr in screens:
            geo = scr.geometry()
            pm = scr.grabWindow(0)
            target = QRect(geo.topLeft() - virtual_rect.topLeft(), geo.size())
            painter.drawPixmap(target, pm)
        painter.end()
        return canvas

    def _selection_rect(self) -> QRect:
        if self._origin is None or self._current is None:
            return QRect()
        return QRect(self._origin, self._current).normalized()

    def _to_pixmap_rect(self, sel: QRect) -> QRect:
        dpr = float(self._full_pixmap.devicePixelRatio() or 1.0)
        pm_rect = self._full_pixmap.rect()
        r = QRect(
            int(round(sel.x() * dpr)),
            int(round(sel.y() * dpr)),
            int(round(sel.width() * dpr)),
            int(round(sel.height() * dpr)),
        )
        return r.intersected(pm_rect)

    def showEvent(self, event):
        super().showEvent(event)
        self.setGeometry(self._virtual_rect)
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.drawPixmap(self.rect(), self._full_pixmap)
        painter.fillRect(self.rect(), QColor(0, 0, 0, 110))
        sel = self._selection_rect()
        if sel.width() > 4 and sel.height() > 4:
            from ui.theme import get_palette

            painter.drawPixmap(sel, self._full_pixmap, self._to_pixmap_rect(sel))
            painter.setPen(QPen(QColor(str(get_palette()["accent"])), 2))
            painter.drawRect(sel)
        else:
            primary = QGuiApplication.primaryScreen()
            if primary is not None:
                hint_rect = primary.geometry().translated(-self._virtual_rect.topLeft())
            else:
                hint_rect = self.rect()
            painter.setPen(QColor(255, 255, 255))
            painter.drawText(
                hint_rect.adjusted(0, 28, 0, 0),
                Qt.AlignHCenter | Qt.AlignTop,
                "拖动鼠标框选二维码区域（按 Esc 或右键取消）",
            )
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton:
            self.captured_image = None
            self.cancelled.emit()
            self.reject()
            return
        if event.button() == Qt.LeftButton:
            self._origin = event.position().toPoint()
            self._current = self._origin
            self.update()

    def mouseMoveEvent(self, event):
        if self._origin is not None:
            self._current = event.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._origin is not None:
            self._current = event.position().toPoint()
            sel = self._selection_rect()
            self._origin = None
            if sel.width() >= 12 and sel.height() >= 12:
                cropped = self._full_pixmap.copy(self._to_pixmap_rect(sel)).toImage()
                self.captured_image = cropped
                self.captured.emit(cropped)
                self.accept()
            else:
                self.captured_image = None
                self.cancelled.emit()
                self.reject()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.captured_image = None
            self.cancelled.emit()
            self.reject()
            return
        super().keyPressEvent(event)


def run_totp_import_dialog(
    parent=None, *, webvpn_mode: bool = False
) -> list[TotpEntryData]:
    """弹出统一的 TOTP 导入对话框（截屏扫码 / 剪贴板 / 本地图片 / 粘贴 URI 或密钥）。"""
    from ui.components.frameless_dialog import FramelessDialog, show_toast

    result_entries: list[TotpEntryData] = []
    dlg = FramelessDialog(parent)
    title = "导入 WebVPN 数盾密钥" if webvpn_mode else "导入 TOTP 令牌"
    dlg.setWindowTitle(title)
    dlg._title_label.setText(title)

    body = QWidget(dlg._outer)
    body.setStyleSheet("background: transparent;")
    lay = QVBoxLayout(body)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(10)

    tip_text = (
        "支持从网页二维码截屏、剪贴板图片、本地图片识别，或直接粘贴 otpauth:// 链接 / Base32 密钥。"
        if webvpn_mode
        else "支持截屏框选二维码、剪贴板图片/链接、本地二维码图片，以及 otpauth:// 与 Google Authenticator 迁移码批量导入。"
    )
    tip = CaptionLabel(tip_text, body)
    tip.setWordWrap(True)
    lay.addWidget(tip)

    btn_row = QHBoxLayout()
    btn_row.setSpacing(8)
    btn_screen = PushButton(FIF.PHOTO, "屏幕框选扫码", body)
    btn_clip = PushButton(FIF.PASTE, "识别剪贴板", body)
    btn_file = PushButton(FIF.FOLDER, "选择二维码图片", body)
    btn_row.addWidget(btn_screen)
    btn_row.addWidget(btn_clip)
    btn_row.addWidget(btn_file)
    lay.addLayout(btn_row)

    lbl_input = BodyLabel("或粘贴 otpauth:// 链接、Google 迁移码、Base32 密钥（每行一条）：", body)
    lay.addWidget(lbl_input)

    txt = PlainTextEdit(body)
    txt.setPlaceholderText("otpauth://totp/... 或 otpauth-migration://offline?data=... 或 JBSWY3DPEHPK3PXP")
    txt.setMinimumHeight(96)
    lay.addWidget(txt)

    status_lbl = CaptionLabel("", body)
    status_lbl.setWordWrap(True)
    lay.addWidget(status_lbl)

    def _accept_texts(texts: list[str], source_name: str):
        nonlocal result_entries
        if not shiboken6.isValid(dlg):
            return
        parsed: list[TotpEntryData] = []
        for t in texts:
            parsed.extend(parse_import_text(t))
        if not parsed:
            status_lbl.setText(f"{source_name}：未识别到有效的 TOTP 二维码或密钥")
            show_toast("warning", "未识别到令牌", f"{source_name}中未找到有效 TOTP 内容", parent=dlg)
            return
        result_entries = parsed
        dlg.accept()

    capturing = [False]

    def _collect_conceal_targets() -> list[tuple[QWidget, str, float]]:
        targets: list[tuple[QWidget, str, float]] = []
        seen: set[int] = set()
        candidates: list[Optional[QWidget]] = [dlg]
        if isinstance(parent, QWidget):
            candidates.append(parent.window())
        for top in QApplication.topLevelWidgets():
            if top.objectName() in ("FloatBall", "TrafficCapsule", "TrafficPopover"):
                candidates.append(top)
        for w in candidates:
            if not isinstance(w, QWidget) or id(w) in seen:
                continue
            seen.add(id(w))
            try:
                if not shiboken6.isValid(w) or not w.isVisible() or w.isMinimized():
                    continue
                # QDialog（可能处于 exec() 模态循环）与透明浮窗绝不调用 hide()，避免提前退出 exec() 或触发 WA_DeleteOnClose
                if isinstance(w, QDialog) or w.testAttribute(Qt.WA_TranslucentBackground):
                    orig_opacity = float(w.windowOpacity())
                    fade_anim = getattr(w, "_fade_anim", None)
                    if fade_anim is not None:
                        try:
                            fade_anim.stop()
                            end_val = fade_anim.endValue()
                            if end_val is not None:
                                orig_opacity = float(end_val)
                        except Exception:
                            pass
                    if orig_opacity <= 0.0:
                        orig_opacity = 1.0
                    targets.append((w, "opacity", orig_opacity))
                else:
                    targets.append((w, "hide", 1.0))
            except RuntimeError:
                continue
        return targets

    def _conceal_windows(targets: list[tuple[QWidget, str, float]]):
        for w, mode, _orig in targets:
            try:
                if not shiboken6.isValid(w):
                    continue
                if mode == "opacity":
                    w.setWindowOpacity(0.0)
                else:
                    w.hide()
            except RuntimeError:
                pass

    def _restore_windows(targets: list[tuple[QWidget, str, float]]):
        for w, mode, _orig in reversed(targets):
            if mode != "hide":
                continue
            try:
                if shiboken6.isValid(w):
                    w.show()
            except RuntimeError:
                pass
        for w, mode, orig in reversed(targets):
            if mode != "opacity":
                continue
            try:
                if shiboken6.isValid(w):
                    w.setWindowOpacity(orig)
            except RuntimeError:
                pass
        try:
            if shiboken6.isValid(dlg):
                dlg.raise_()
                dlg.activateWindow()
        except RuntimeError:
            pass

    decoding = [False]

    def _set_scan_enabled(enabled: bool):
        for b in (btn_screen, btn_clip, btn_file):
            try:
                if shiboken6.isValid(b):
                    b.setEnabled(enabled)
            except RuntimeError:
                pass

    def _decode_async(job_fn, source_name: str, fallback_texts: Optional[list[str]] = None):
        if decoding[0]:
            return
        from src.touda import run_bg

        decoding[0] = True
        _set_scan_enabled(False)
        status_lbl.setText(f"{source_name}：正在识别二维码…")

        def _done(res):
            decoding[0] = False
            if not shiboken6.isValid(dlg):
                return
            _set_scan_enabled(True)
            if isinstance(res, Exception):
                if fallback_texts:
                    _accept_texts(fallback_texts, source_name)
                    return
                status_lbl.setText(f"{source_name}：识别失败（{res}）")
                show_toast("warning", "识别失败", str(res), parent=dlg)
                return
            texts = list(res) if res else []
            if not texts and fallback_texts:
                texts = list(fallback_texts)
            _accept_texts(texts, source_name)

        run_bg(job_fn, "totp_qr_decode", _done, log_level=None)

    def _on_screen():
        if capturing[0] or decoding[0]:
            return
        capturing[0] = True
        targets = _collect_conceal_targets()
        _conceal_windows(targets)
        QApplication.processEvents()

        def _launch():
            img: Optional[QImage] = None
            try:
                if not shiboken6.isValid(dlg):
                    return
                ov = ScreenCaptureOverlay(parent=None)
                if ov.exec() == QDialog.Accepted and ov.captured_image is not None:
                    img = ov.captured_image
            finally:
                _restore_windows(targets)
                capturing[0] = False

            if img is not None and shiboken6.isValid(dlg):
                _decode_async(lambda im=img: decode_qr_from_qimage(im), "屏幕截屏")

        QTimer.singleShot(180, _launch)

    def _on_clip():
        if decoding[0]:
            return
        # QClipboard 必须在 UI 主线程读取；图片解码卸载至后台线程（QImage 线程安全）
        cb = QApplication.clipboard()
        if cb is None:
            _accept_texts([], "剪贴板")
            return
        img = cb.image()
        clip_text = (cb.text() or "").strip()
        fallback = [clip_text] if clip_text else None
        if img is not None and not img.isNull():
            _decode_async(
                lambda im=img: decode_qr_from_qimage(im),
                "剪贴板",
                fallback_texts=fallback,
            )
            return
        _accept_texts(fallback or [], "剪贴板")

    def _on_file():
        if decoding[0]:
            return
        path, _ = QFileDialog.getOpenFileName(
            dlg, "选择包含二维码的图片", "", "图片文件 (*.png *.jpg *.jpeg *.bmp *.webp);;所有文件 (*.*)"
        )
        if not path:
            return
        _decode_async(lambda p=path: decode_qr_from_file(p), "本地图片")

    def _on_parse_text():
        raw = txt.toPlainText().strip()
        if not raw:
            show_toast("warning", "内容为空", "请先粘贴链接/密钥，或使用上方扫码按钮", parent=dlg)
            return
        _accept_texts([raw], "文本输入")

    btn_screen.clicked.connect(_on_screen)
    btn_clip.clicked.connect(_on_clip)
    btn_file.clicked.connect(_on_file)

    dlg.add_content(body, 1)
    btn_cancel = PushButton("取消", dlg._outer)
    btn_cancel.clicked.connect(dlg.reject)
    btn_ok = PrimaryPushButton(FIF.ACCEPT, "解析并导入", dlg._outer)
    btn_ok.clicked.connect(_on_parse_text)
    dlg.add_buttons(btn_cancel, btn_ok)
    dlg.fit_initial_size(520, 340, min_w=460, min_h=300, parent=parent)
    dlg.disable_auto_default()

    if dlg.exec():
        return result_entries
    return []
