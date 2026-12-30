"""汕头大学强智新版选课系统（newXsxkzx / xsxkkc）HTTP 客户端与全局串行限流器。"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import json
import re
import threading
import time
from typing import Any, Iterable, Optional
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
import requests
import urllib3

from src.network_mode import install_sso_bypass_adapter
from src.touda import get_vpn_url

from .matcher import clean_sksj_html, map_general_category_to_szjylb
from .models import (
    CourseCandidate,
    GrabTarget,
    PUBLIC_CATEGORY_LABELS,
    RATE_LIMIT_MODE_LABELS,
    RoundInfo,
    SelectedCourseRecord,
    norm_username,
    normalize_term_code,
    parse_remaining_int,
    parse_time_range,
    split_list_tokens,
)

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DEFAULT_JW_BASE_URL = "https://jw.stu.edu.cn"
DEFAULT_SSO_LOGIN_URL = "https://sso.stu.edu.cn/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F"

EP_KEEPALIVE = "/jsxsd/framework/blankPage.jsp"
EP_ROUND_LIST = "/jsxsd/xsxk/xklc_list?Ves632DSdyV=NEW_XSD_PYGL"
EP_ENTER_WORKSPACE = "/jsxsd/xsxk/newXsxkzx"
EP_SELECT_BOTTOM = "/jsxsd/xsxk/selectBottom"
EP_SELECTED_LIST = "/jsxsd/xkgl/loadXsxkjgList"
EP_ROUND_SELECTED_LIST = "/jsxsd/xsxkjg/comeXkjglb"
EP_CREDIT_LIMITS = "/jsxsd/xsxk/xsxk_tzsm"
EP_DROP_COURSE = "/jsxsd/xsxkjg/xstkOper"

SEARCH_ENDPOINTS: dict[str, str] = {
    "inplan": "/jsxsd/xsxkkc/xsxkBxqjhxk",
    "public": "/jsxsd/xsxkkc/xsxkGgxxkxk",
    "knj": "/jsxsd/xsxkkc/xsxkKnjxk",
    "faw": "/jsxsd/xsxkkc/xsxkFawxk",
}

ENROLL_ENDPOINTS: dict[str, str] = {
    "inplan": "/jsxsd/xsxkkc/bxqjhxkOper",
    "public": "/jsxsd/xsxkkc/ggxxkxkOper",
    "knj": "/jsxsd/xsxkkc/knjxkOper",
    "faw": "/jsxsd/xsxkkc/fawxkOper",
}

SHELL_ENDPOINTS: dict[str, str] = {
    "inplan": "/jsxsd/xsxkkc/getBxqjxk",
    "public": "/jsxsd/xsxkkc/getGgxxk",
    "knj": "/jsxsd/xsxkkc/getKnjxk",
    "faw": "/jsxsd/xsxkkc/getKzyxk",
}

DT_COLUMNS: tuple[str, ...] = (
    "jx0404id",
    "kch",
    "kcmc",
    "fzmc",
    "xf",
    "skls",
    "sksj",
    "skdd",
    "xqmc",
    "xkrs",
    "syrs",
    "skfsmc",
    "ctsm",
    "czOper",
)

DT_COLUMNS_PUBLIC: tuple[str, ...] = (
    "jx0404id",
    "kch",
    "kcmc",
    "xf",
    "skls",
    "sksj",
    "skdd",
    "xqmc",
    "xkrs",
    "syrs",
    "skfsmc",
    "ctsm",
    "szkcflmc",
    "czOper",
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class XsxkError(Exception):
    """选课请求通用异常。"""


class XsxkRateLimitError(XsxkError):
    """触发服务端高频访问强制注销熔断。"""


class XsxkSessionExpiredError(XsxkError):
    """SSO 或教务会话失效。"""


class XsxkRoundNotOpenError(XsxkError):
    """当前未开放选课或会话未进入有效选课轮次。"""


class XsxkCaptchaRequiredError(XsxkError):
    """检测到选课验证码已开启，需暂停等待人工处理。"""


class XsxkConflictPendingError(XsxkError):
    """服务端提示存在冲突待确认，禁止自动替用户确认覆盖。"""


_WEBVPN_JS_PATH_RE = re.compile(r"(/jsxsd(?:/.*)?)$", re.IGNORECASE)


def _normalize_rate_uri(url: str) -> str:
    """规范化限流路径（剥离域名、query 与 WebVPN 代理前缀，统一提取 /jsxsd/... 逻辑路径）。"""
    raw = str(url or "").strip()
    if not raw:
        return "/"
    try:
        path = urlsplit(raw).path or "/"
    except Exception:
        path = raw.split("?", 1)[0]
    m = _WEBVPN_JS_PATH_RE.search(path)
    if m:
        return m.group(1)
    return path or "/"


class SerialRateLimiter:
    """进程级自适应串行限流器：按接口路径记录响应完成时间（end-to-start），支持 AIMD 退避与手动优先。"""

    def __init__(
        self,
        min_interval_sec: float = 1.5,
        *,
        read_uri_floor_sec: float = 0.45,
        global_read_floor_sec: float = 0.08,
        write_floor_sec: float = 1.2,
        enroll_only_uri_floor_sec: float = 0.35,
    ):
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._min_interval = max(0.3, float(min_interval_sec or 1.5))
        self._read_uri_floor = max(0.0, float(read_uri_floor_sec))
        self._global_read_floor = max(0.0, float(global_read_floor_sec))
        self._write_floor = max(0.0, float(write_floor_sec))
        self._enroll_only_uri_floor = max(0.0, float(enroll_only_uri_floor_sec))

        self._next_ts = 0.0
        self._global_last_start = 0.0
        self._global_last_end = 0.0
        self._global_last_write_end = 0.0
        self._global_in_flight = 0
        self._write_in_flight = 0
        self._uri_last_end: dict[str, float] = {}
        self._uri_in_flight: dict[str, int] = {}
        self._priority_waiters = 0

        self._adaptive_scale = 1.0
        self._clean_streak = 0
        self._rate_limit_hits = 0
        self.request_count = 0

    def set_interval(self, min_interval_sec: float):
        with self._cond:
            self._min_interval = max(0.3, float(min_interval_sec or 1.5))

    def get_interval(self) -> float:
        with self._cond:
            return self._min_interval

    def reset_count(self):
        with self._cond:
            self.request_count = 0

    def record_request(self):
        """在非限流模式下仅计数，不等待。"""
        with self._cond:
            self.request_count += 1

    def on_rate_limited(self) -> float:
        """触发高频熔断时按 AIMD 乘法上调退避倍率并清零稳定连击。"""
        with self._cond:
            cur = self._adaptive_scale
            self._adaptive_scale = min(4.0, round(max(cur * 1.5, cur + 0.35), 3))
            self._clean_streak = 0
            self._rate_limit_hits += 1
            return self._adaptive_scale

    def on_request_ok(self) -> float:
        """单次请求未触发熔断；连续稳定 20 次后按 0.9× 缓慢回调退避倍率。"""
        with self._cond:
            self._clean_streak += 1
            if self._adaptive_scale > 1.0 and self._clean_streak >= 20:
                self._adaptive_scale = max(1.0, round(self._adaptive_scale * 0.9, 3))
                self._clean_streak = 0
            return self._adaptive_scale

    def reset_adaptive(self):
        with self._cond:
            self._adaptive_scale = 1.0
            self._clean_streak = 0

    def _effective_gaps_locked(self, mode: str) -> tuple[float, float, float]:
        scale = self._adaptive_scale
        if mode == "all_requests":
            eff = self._min_interval * scale
            return eff, eff, eff
        if mode == "enroll_only":
            eo_uri = min(self._enroll_only_uri_floor, self._read_uri_floor) * scale
            write_gap = max(self._min_interval, self._write_floor) * scale
            return eo_uri, 0.0, write_gap
        # adaptive
        read_uri = max(self._read_uri_floor, min(self._min_interval, 1.0)) * scale
        global_read = self._global_read_floor * scale
        write_gap = max(self._write_floor, self._min_interval) * scale
        return read_uri, global_read, write_gap

    def get_adaptive_status(self, mode: str = "adaptive") -> dict[str, Any]:
        with self._cond:
            read_uri, global_read, write_gap = self._effective_gaps_locked(mode)
            return {
                "scale": float(self._adaptive_scale),
                "clean_streak": int(self._clean_streak),
                "rate_limit_hits": int(self._rate_limit_hits),
                "effective_read_uri_gap": round(read_uri, 3),
                "effective_global_read_gap": round(global_read, 3),
                "effective_write_gap": round(write_gap, 3),
            }

    @contextmanager
    def acquire(
        self,
        uri: str,
        *,
        mode: str = "adaptive",
        kind: str = "read",
        priority: bool = False,
        stop_event: Optional[threading.Event] = None,
    ):
        """按模式与接口路径获取发包许可；退出时记录真实响应完成时间（end-to-start）。"""
        norm_uri = _normalize_rate_uri(uri)
        eff_mode = mode if mode in RATE_LIMIT_MODE_LABELS else "adaptive"
        is_write = kind in ("enroll", "drop")
        acquired = False
        registered_priority = False

        with self._cond:
            if priority:
                self._priority_waiters += 1
                registered_priority = True
            try:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("任务已停止")

                    now = time.monotonic()
                    read_uri_gap, global_read_gap, write_gap = self._effective_gaps_locked(eff_mode)

                    # 手动优先请求在等待时，后台普通请求短暂让步
                    if not priority and self._priority_waiters > 0:
                        self._cond.wait(timeout=0.05)
                        continue

                    wait_s = 0.0
                    blocked = False

                    if eff_mode == "all_requests":
                        if self._global_in_flight > 0:
                            blocked = True
                        else:
                            if self._global_last_end > 0:
                                wait_s = max(wait_s, (self._global_last_end + global_read_gap) - now)
                            if self._global_last_start > 0:
                                wait_s = max(wait_s, (self._global_last_start + global_read_gap) - now)
                    elif is_write:
                        if self._write_in_flight > 0:
                            blocked = True
                        else:
                            if self._global_last_write_end > 0:
                                wait_s = max(wait_s, (self._global_last_write_end + write_gap) - now)
                            u_end = self._uri_last_end.get(norm_uri, 0.0)
                            if u_end > 0:
                                wait_s = max(wait_s, (u_end + write_gap) - now)
                            if global_read_gap > 0 and self._global_last_end > 0:
                                wait_s = max(wait_s, (self._global_last_end + global_read_gap) - now)
                    else:
                        if self._uri_in_flight.get(norm_uri, 0) > 0:
                            blocked = True
                        else:
                            u_end = self._uri_last_end.get(norm_uri, 0.0)
                            if u_end > 0 and read_uri_gap > 0:
                                wait_s = max(wait_s, (u_end + read_uri_gap) - now)
                            if global_read_gap > 0 and self._global_last_end > 0:
                                wait_s = max(wait_s, (self._global_last_end + global_read_gap) - now)

                    if blocked:
                        self._cond.wait(timeout=0.05)
                        continue
                    if wait_s > 0.0:
                        self._cond.wait(timeout=min(wait_s, 0.05))
                        continue

                    # 允许发包：记账开始时间与在飞计数
                    self._global_last_start = now
                    self._global_in_flight += 1
                    self._uri_in_flight[norm_uri] = self._uri_in_flight.get(norm_uri, 0) + 1
                    if is_write:
                        self._write_in_flight += 1
                    self.request_count += 1
                    acquired = True
                    break
            finally:
                if registered_priority:
                    self._priority_waiters = max(0, self._priority_waiters - 1)
                    if not acquired:
                        self._cond.notify_all()

        try:
            yield
        finally:
            if acquired:
                with self._cond:
                    end_ts = time.monotonic()
                    self._global_last_end = end_ts
                    self._uri_last_end[norm_uri] = end_ts
                    self._global_in_flight = max(0, self._global_in_flight - 1)
                    rem_u = self._uri_in_flight.get(norm_uri, 1) - 1
                    if rem_u <= 0:
                        self._uri_in_flight.pop(norm_uri, None)
                    else:
                        self._uri_in_flight[norm_uri] = rem_u
                    if is_write:
                        self._global_last_write_end = end_ts
                        self._write_in_flight = max(0, self._write_in_flight - 1)
                    self._cond.notify_all()

    def wait(self, stop_event: Optional[threading.Event] = None) -> bool:
        """向后兼容的槽位预约接口；若等待期间收到 stop_event 则返回 False。"""
        with self._cond:
            now = time.monotonic()
            if self._next_ts < now:
                self._next_ts = now
            delay = self._next_ts - now
            self._next_ts += self._min_interval
            self.request_count += 1
        if delay > 0:
            if stop_event is not None:
                return not stop_event.wait(delay)
            time.sleep(delay)
        if stop_event is not None and stop_event.is_set():
            return False
        return True


def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()


def _raw_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _clean_nullable_str(val: Any) -> str:
    s = _raw_str(val).strip()
    return "" if s.lower() in ("null", "none") else s


def _norm_timeout(timeout: float | tuple[float, float]) -> tuple[float, float]:
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return (float(timeout[0]), float(timeout[1]))
    v = float(timeout)
    return (min(v, 5.0), v)


_NOT_OPEN_TOKENS: tuple[str, ...] = (
    "当前未开放选课",
    "不在选课时间范围",
    "不在选课时间内",
    "非选课时间",
    "选课尚未开始",
    "选课已结束",
    "未到选课时间",
    "不在开放时间",
    "My JSP 'test.htmlx'",
    "系统功能暂未开放",
    "暂未开放",
    "未在规定时间",
    "系统维护",
    "当前时间不允许",
)


def _match_not_open_reason(text: str) -> str:
    s = str(text or "")
    for tok in _NOT_OPEN_TOKENS:
        if tok in s:
            return tok
    return ""


def _is_webvpn_error_resp(resp: requests.Response, text: str) -> bool:
    hdrs = getattr(resp, "headers", None) or {}
    if hdrs.get("X-STU-WebVPN-Error"):
        return True
    s = str(text or "")
    if "TWFID" in s and "WebVPN" in s:
        return True
    return False


def parse_rounds_html(html_text: str) -> list[RoundInfo]:
    """解析 /jsxsd/xsxk/xklc_list HTML 页面中的可选轮次、时间窗与 jx0502zbid（含尚无 ID 的预告行）。"""
    soup = BeautifulSoup(html_text or "", "lxml")
    rounds: list[RoundInfo] = []
    seen_ids: set[str] = set()
    seen_upcoming: set[tuple[str, str, str]] = set()

    for tr in soup.find_all("tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 3:
            continue
        term = _clean_text(tds[0].get_text(" ", strip=True))
        name = _clean_text(tds[1].get_text(" ", strip=True))
        time_range = _clean_text(tds[2].get_text(" ", strip=True))
        op_txt = _clean_text(" ".join(td.get_text(" ", strip=True) for td in tds[3:]))
        start_time, end_time = parse_time_range(time_range)

        tr_html = str(tr)
        round_type = "1"
        xkid = ""

        # 优先匹配汕大 xklc_list 内置的 jrxk(type, id, sfxkxm)
        m_jrxk = re.search(r"jrxk\s*\(\s*['\"]?([01])['\"]?\s*,\s*['\"]([A-Za-z0-9]{16,64})['\"]", tr_html)
        if m_jrxk:
            round_type = m_jrxk.group(1)
            xkid = m_jrxk.group(2).strip()
        else:
            m_href = re.search(r"(newXsxkzx|yxxsxk_index)\?jx0502zbid=([A-Za-z0-9]{16,64})", tr_html)
            if m_href:
                round_type = "1" if m_href.group(1) == "newXsxkzx" else "0"
                xkid = m_href.group(2).strip()
            else:
                m_xk = re.search(r"\bxk\s*\(\s*['\"]([A-Za-z0-9]{16,64})['\"]", tr_html)
                if m_xk:
                    round_type = "0"
                    xkid = m_xk.group(1).strip()
                else:
                    m_hex = re.search(r"\b([A-F0-9]{32})\b", tr_html)
                    if m_hex:
                        xkid = m_hex.group(1)

        if not xkid:
            # 尚无 jx0502zbid 的预告轮次行：保留供倒计时与检测轮次展示
            row_blob = f"{term} {name} {time_range} {op_txt}"
            if (
                not name
                or "未查询到" in row_blob
                or "暂无数据" in row_blob
                or not (start_time or end_time)
            ):
                continue
            key = (term, name, time_range)
            if key in seen_upcoming:
                continue
            seen_upcoming.add(key)
            rounds.append(RoundInfo(
                term=term,
                name=name,
                time_range=time_range,
                round_type="0",
                xkid="",
                start_time=start_time,
                end_time=end_time,
                op_text=op_txt,
            ))
            continue

        if xkid in seen_ids:
            continue
        seen_ids.add(xkid)

        # 若操作列明确写有「进入选课」则确保为正式选课轮次
        if "进入选课" in op_txt and "预览" not in op_txt:
            round_type = "1"
        elif "预览" in op_txt and "进入选课" not in op_txt:
            round_type = "0"

        rounds.append(RoundInfo(
            term=term,
            name=name,
            time_range=time_range,
            round_type=round_type,
            xkid=xkid,
            start_time=start_time,
            end_time=end_time,
            op_text=op_txt,
        ))

    # 兜底：页面结构异常但存在裸 32 位十六进制轮次 ID
    if not rounds:
        for m in re.finditer(r"jrxk\s*\(\s*['\"]?([01])['\"]?\s*,\s*['\"]([A-Za-z0-9]{16,64})['\"]", html_text or ""):
            if m.group(2) not in seen_ids:
                seen_ids.add(m.group(2))
                rounds.append(RoundInfo(round_type=m.group(1), xkid=m.group(2)))
        if not rounds:
            m_bare = re.search(r"\b([A-F0-9]{32})\b", html_text or "")
            if m_bare:
                rounds.append(RoundInfo(round_type="1", xkid=m_bare.group(1)))

    return rounds


def pick_round(
    rounds: list[RoundInfo],
    round_keyword: str = "",
    *,
    now: Optional[datetime] = None,
    allow_preview: bool = False,
) -> Optional[RoundInfo]:
    """按优先级选择当前可进入的选课轮次：匹配关键词的正式轮次 > 任意正式轮次 >（可选）匹配关键词的预览轮次。"""
    if not rounds:
        return None
    kw = str(round_keyword or "").strip().lower()
    eligible: list[RoundInfo] = []
    for r in rounds:
        if not str(r.xkid or "").strip():
            continue
        if now is not None:
            edt = r.end_dt()
            if edt is not None and now > (edt + timedelta(seconds=60)):
                continue
            sdt = r.start_dt()
            if sdt is not None and now < (sdt - timedelta(seconds=5)):
                continue
            if "已结束" in str(r.op_text or ""):
                continue
        eligible.append(r)

    if not eligible:
        return None
    open_rounds = [r for r in eligible if r.round_type == "1"]
    if kw:
        for r in open_rounds:
            blob = f"{r.term} {r.name} {r.time_range}".lower()
            if kw in blob:
                return r
    if open_rounds:
        return open_rounds[0]
    if allow_preview and kw:
        for r in eligible:
            blob = f"{r.term} {r.name} {r.time_range}".lower()
            if kw in blob:
                return r
    return None


def pick_upcoming_round(
    rounds: list[RoundInfo],
    round_keyword: str = "",
    *,
    now: Optional[datetime] = None,
) -> Optional[RoundInfo]:
    """从轮次列表中筛选尚未开始且未结束的下一轮次（优先匹配关键词，否则取最早开放时间）。"""
    if not rounds:
        return None
    cur = now if now is not None else datetime.now()
    kw = str(round_keyword or "").strip().lower()
    candidates: list[RoundInfo] = []
    for r in rounds:
        sdt = r.start_dt()
        if sdt is None or sdt <= cur:
            continue
        edt = r.end_dt()
        if edt is not None and cur > edt:
            continue
        if "已结束" in str(r.op_text or ""):
            continue
        candidates.append(r)

    if not candidates:
        return None
    if kw:
        matched = [r for r in candidates if kw in f"{r.term} {r.name} {r.time_range}".lower()]
        if matched:
            matched.sort(key=lambda x: x.start_dt() or cur)
            return matched[0]
    candidates.sort(key=lambda x: x.start_dt() or cur)
    return candidates[0]


def parse_captcha_enabled(shell_html: str) -> bool:
    """检查选课列表壳页（getBxqjxk / getGgxxk / getKnjxk / getKzyxk）是否启用了验证码开关 input#sfyzmxk。"""
    if not shell_html:
        return False
    soup = BeautifulSoup(shell_html, "lxml")
    inp = soup.find("input", id="sfyzmxk") or soup.find("input", attrs={"name": "sfyzmxk"})
    if inp is None:
        return False
    val = str(inp.get("value") or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _parse_shell_select_options(
    soup: BeautifulSoup,
    id_or_names: tuple[str, ...],
    label_keywords: tuple[str, ...] = (),
) -> list[tuple[str, str]]:
    """从选课壳页 <select> 提取有效选项 (value, label)，跳过空/null 选项并保序去重。"""
    wanted = {str(k).strip().lower() for k in id_or_names if str(k).strip()}
    sel = None
    for cand in soup.find_all("select"):
        cid = str(cand.get("id") or "").strip().lower()
        cname = str(cand.get("name") or "").strip().lower()
        if cid in wanted or cname in wanted:
            sel = cand
            break

    if sel is None and label_keywords:
        for cand in soup.find_all("select"):
            hints: list[str] = []
            prev = cand.find_previous_sibling()
            if prev is not None:
                hints.append(_clean_text(prev.get_text(" ", strip=True)))
            parent = cand.parent
            if parent is not None:
                hints.append(_clean_text(parent.get_text(" ", strip=True))[:40])
                p_prev = parent.find_previous_sibling()
                if p_prev is not None:
                    hints.append(_clean_text(p_prev.get_text(" ", strip=True))[:40])
            blob = " ".join(hints)
            if any(kw in blob for kw in label_keywords):
                sel = cand
                break

    if sel is None:
        return []

    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for opt in sel.find_all("option"):
        val = str(opt.get("value") if opt.get("value") is not None else "").strip()
        label = _clean_text(opt.get_text(" ", strip=True))
        if not val or val.lower() in ("null", "none") or not label:
            continue
        if val in seen:
            continue
        seen.add(val)
        out.append((val, label))
    return out


def parse_shell_filter_options(shell_html: str) -> dict[str, list[tuple[str, str]]]:
    """解析选课壳页中的开课单位（kkdw）与公选课通选课类别（szjylb）下拉选项。"""
    if not shell_html:
        return {"kkdw_options": [], "public_cat_options": []}
    soup = BeautifulSoup(shell_html, "lxml")
    kkdw_options = _parse_shell_select_options(
        soup,
        ("kkdw", "kkyx", "dw", "yx", "kkdwbm"),
        ("开课单位", "开课院系", "开课学院"),
    )
    public_cat_options = _parse_shell_select_options(
        soup,
        ("szjylb", "txklb", "szkcfl", "kclb"),
        ("通选课类别", "通选类别", "素质教育类别", "素质类别"),
    )
    return {
        "kkdw_options": kkdw_options,
        "public_cat_options": public_cat_options,
    }


def parse_round_shell_flags(shell_html: str) -> dict[str, Any]:
    """解析选课壳页中的验证码开关、抽签模式标记（qycqxk / cqxklx）、过滤已满开关与下拉筛选项。"""
    if not shell_html:
        return {
            "captcha_required": False,
            "lottery_enabled": False,
            "lottery_type": "",
            "has_sfym": True,
            "kkdw_options": [],
            "public_cat_options": [],
        }
    soup = BeautifulSoup(shell_html, "lxml")
    inp_yzm = soup.find("input", id="sfyzmxk") or soup.find("input", attrs={"name": "sfyzmxk"})
    captcha_required = (
        str(inp_yzm.get("value") or "").strip().lower() in ("1", "true", "yes", "on")
        if inp_yzm is not None
        else False
    )

    m_qy = re.search(r'\bvar\s+qycqxk\s*=\s*["\']([^"\']*)["\']', shell_html)
    lottery_enabled = bool(m_qy and m_qy.group(1).strip() == "1")

    m_lx = re.search(r'\bvar\s+cqxklx\s*=\s*["\']([^"\']*)["\']', shell_html)
    lottery_type = m_lx.group(1).strip() if m_lx else ""

    inp_sfym = soup.find("input", id="sfym") or soup.find("input", attrs={"name": "sfym"})
    # 仅在明确识别到抽签模式时判定页面是否渲染 #sfym，避免极简壳页或非抽签页误放开满员过滤
    has_sfym = True if not lottery_enabled else (inp_sfym is not None)
    filter_opts = parse_shell_filter_options(shell_html)

    return {
        "captcha_required": captcha_required,
        "lottery_enabled": lottery_enabled,
        "lottery_type": lottery_type,
        "has_sfym": has_sfym,
        "kkdw_options": filter_opts["kkdw_options"],
        "public_cat_options": filter_opts["public_cat_options"],
    }


def parse_selected_codes_html(html_text: str) -> set[str]:
    """解析已选课程页面（comeXkjglb / loadXsxkjgList）中的已选课程编号集合（大写）。"""
    soup = BeautifulSoup(html_text or "", "lxml")
    table = soup.find("table", class_=re.compile(r"layui-table")) or soup.find("table", id="dataList")
    if table is None:
        for cand in soup.find_all("table"):
            first_tr = cand.find("tr")
            if first_tr is not None and len(first_tr.find_all(["th", "td"], recursive=False)) >= 5:
                table = cand
                break
    if table is None:
        return set()
    rows = table.find_all("tr")
    if len(rows) < 2:
        return set()
    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    code_idx = 2
    for hi, h in enumerate(headers):
        if "课程编号" in h or h == "课程号":
            code_idx = hi
            break
    codes: set[str] = set()
    for tr in rows[1:]:
        if tr.find("th") and not tr.find("td"):
            continue
        tds = tr.find_all("td", recursive=False)
        if code_idx >= len(tds):
            continue
        txt = _clean_text(tds[code_idx].get_text(" ", strip=True)).upper()
        if txt and "未查询到" not in txt and "暂无数据" not in txt:
            codes.add(txt)
    return codes


def parse_selected_courses_detail_html(html_text: str) -> list[SelectedCourseRecord]:
    """解析 GET /jsxsd/xsxkjg/comeXkjglb?isktx=true 中的当轮已选课程明细及退课 ID。"""
    soup = BeautifulSoup(html_text or "", "lxml")
    table = soup.find("table", class_=re.compile(r"\bdisplay\b")) or soup.find("table", class_=re.compile(r"layui-table"))
    if table is None:
        for cand in soup.find_all("table"):
            first_tr = cand.find("tr")
            if first_tr is not None and len(first_tr.find_all(["th", "td"], recursive=False)) >= 6:
                table = cand
                break
    if table is None:
        return []

    rows = table.find_all("tr")
    if len(rows) < 2:
        return []

    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    col_map: dict[str, int] = {
        "code": 0,
        "name": 1,
        "credit": 2,
        "attr": 3,
        "teacher": 4,
        "time": 5,
        "location": 6,
        "campus": 7,
        "select_type": 8,
        "status": 9,
        "op": 10,
    }
    for hi, h in enumerate(headers):
        if "课程编号" in h or h == "课程号":
            col_map["code"] = hi
        elif "课程名" in h:
            col_map["name"] = hi
        elif "学分" in h:
            col_map["credit"] = hi
        elif "属性" in h:
            col_map["attr"] = hi
        elif "教师" in h:
            col_map["teacher"] = hi
        elif "时间" in h:
            col_map["time"] = hi
        elif "地点" in h:
            col_map["location"] = hi
        elif "校区" in h:
            col_map["campus"] = hi
        elif "选修类型" in h:
            col_map["select_type"] = hi
        elif "状态" in h:
            col_map["status"] = hi
        elif "操作" in h:
            col_map["op"] = hi

    def _cell_text(tds, key: str) -> str:
        idx = col_map.get(key, -1)
        if 0 <= idx < len(tds):
            return _clean_text(tds[idx].get_text(" ", strip=True))
        return ""

    records: list[SelectedCourseRecord] = []
    for tr in rows[1:]:
        if tr.find("th") and not tr.find("td"):
            continue
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 6:
            continue
        code = _cell_text(tds, "code").upper()
        name = _cell_text(tds, "name")
        if not code or "暂无数据" in code or "未查询到" in code:
            continue

        raw_time = ""
        t_idx = col_map.get("time", -1)
        if 0 <= t_idx < len(tds):
            raw_time = tds[t_idx].decode_contents()
        time_text = clean_sksj_html(raw_time)

        raw_loc = ""
        l_idx = col_map.get("location", -1)
        if 0 <= l_idx < len(tds):
            raw_loc = tds[l_idx].decode_contents()
        location = clean_sksj_html(raw_loc)

        lesson_id = ""
        record_id = ""
        op_idx = col_map.get("op", -1)
        op_html = str(tds[op_idx]) if 0 <= op_idx < len(tds) else str(tr)
        m_drop = re.search(
            r"""xstkOper\s*\(\s*['"]([^'"]+)['"](?:\s*,\s*['"]([^'"]*)['"])?\s*\)""",
            op_html,
        )
        if m_drop:
            lesson_id = m_drop.group(1).strip()
            record_id = (m_drop.group(2) or "").strip()
        else:
            m_div = re.search(r"""id\s*=\s*['"]div_([^'"]+)['"]""", op_html)
            if m_div:
                lesson_id = m_div.group(1).strip()

        records.append(SelectedCourseRecord(
            code=code,
            name=name,
            credit=_cell_text(tds, "credit"),
            attr=_cell_text(tds, "attr"),
            teacher=_cell_text(tds, "teacher"),
            time_text=time_text,
            raw_time=raw_time,
            location=location,
            campus=_cell_text(tds, "campus"),
            select_type=_cell_text(tds, "select_type"),
            status=_cell_text(tds, "status"),
            lesson_id=lesson_id,
            record_id=record_id,
        ))
    return records


def _parse_credit_limit_table(table) -> list[dict[str, str]]:
    """解析 xsxk_tzsm 单张学分/门数限额表（每组含学分/门数两列）。"""
    rows = table.find_all("tr")
    if len(rows) < 4:
        return []
    header_cells = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    req_cells = [_clean_text(c.get_text(" ", strip=True)) for c in rows[2].find_all(["th", "td"], recursive=False)]
    sel_cells = [_clean_text(c.get_text(" ", strip=True)) for c in rows[3].find_all(["th", "td"], recursive=False)]

    items: list[dict[str, str]] = []
    groups = header_cells[1:]
    for i, raw_label in enumerate(groups):
        label = re.sub(r"\(控制\)|（控制）", "", raw_label).strip()
        if not label:
            continue
        cr_idx = 1 + 2 * i
        cnt_idx = 2 + 2 * i
        items.append({
            "label": label,
            "credit_limit": req_cells[cr_idx] if cr_idx < len(req_cells) else "",
            "count_limit": req_cells[cnt_idx] if cnt_idx < len(req_cells) else "",
            "credit_selected": sel_cells[cr_idx] if cr_idx < len(sel_cells) else "",
            "count_selected": sel_cells[cnt_idx] if cnt_idx < len(sel_cells) else "",
        })
    return items


def parse_credit_limits_html(html_text: str) -> dict[str, Any]:
    """解析 GET /jsxsd/xsxk/xsxk_tzsm 中的学分/门数控制要求与已选统计。"""
    soup = BeautifulSoup(html_text or "", "lxml")
    tables = soup.find_all("table")
    summary_items = _parse_credit_limit_table(tables[0]) if len(tables) >= 1 else []
    public_categories = _parse_credit_limit_table(tables[1]) if len(tables) >= 2 else []

    total_item = summary_items[0] if summary_items else {}
    pub_item = next((it for it in summary_items if "公选" in it.get("label", "")), {})

    return {
        "max_credits": total_item.get("credit_limit", ""),
        "selected_credits": total_item.get("credit_selected", ""),
        "max_courses": total_item.get("count_limit", ""),
        "selected_courses": total_item.get("count_selected", ""),
        "public_max_credits": pub_item.get("credit_limit", ""),
        "public_selected_credits": pub_item.get("credit_selected", ""),
        "public_max_count": pub_item.get("count_limit", ""),
        "public_selected_count": pub_item.get("count_selected", ""),
        "summary_items": summary_items,
        "public_categories": public_categories,
    }


def resolve_kkdw_param(
    department: str,
    kkdw_options: Iterable[tuple[str, str]] = (),
) -> tuple[str, str, bool]:
    """将用户指定的开课单位名称或编码映射为强智 kkdw 参数，返回 (kkdw_val, matched_label, server_exact)。"""
    dept = str(department or "").strip()
    if not dept:
        return "", "", False
    if len(split_list_tokens(dept)) > 1:
        return "", "", False

    opts = [(str(v).strip(), str(lbl).strip()) for v, lbl in (kkdw_options or ()) if str(v).strip()]
    if not opts:
        return dept, dept, True

    dept_l = dept.lower()
    # 1. 精确匹配编码
    for val, label in opts:
        if val.lower() == dept_l:
            return val, label, True
    # 2. 精确匹配名称
    for val, label in opts:
        if label.lower() == dept_l:
            return val, label, True
    # 3. 唯一子串匹配名称
    sub_hits = [(val, label) for val, label in opts if dept_l in label.lower()]
    if len(sub_hits) == 1:
        return sub_hits[0][0], sub_hits[0][1], True
    if len(sub_hits) > 1:
        return "", "", False
    # 4. 未命中选项：原样透传但不标记为服务端精确命中
    return dept, dept, False


def resolve_szjylb_param(
    public_category: int,
    public_cat_options: Iterable[tuple[str, str]] = (),
) -> str:
    """将通选课类别序号（1..7）映射为壳页 <select id='szjylb'> 的原始 option value。"""
    cat = int(public_category or 0)
    if cat <= 0:
        return ""
    opts = [(str(v).strip(), str(lbl).strip()) for v, lbl in (public_cat_options or ()) if str(v).strip()]
    if opts:
        for val, _label in opts:
            if val.isdigit() and int(val) == cat:
                return val
        for val, label in opts:
            if map_general_category_to_szjylb(label) == cat:
                return val
    return str(cat)


def build_search_query(
    target: GrabTarget,
    *,
    course_type_override: Optional[str] = None,
    public_category_override: Optional[int] = None,
    department_override: Optional[str] = None,
    kkdw_options: Iterable[tuple[str, str]] = (),
    public_cat_options: Iterable[tuple[str, str]] = (),
    ignore_filter_full: bool = False,
) -> dict[str, str]:
    """构造强智选课列表查询 URL 参数（支持 kkdw 开课单位与公选课 szjylb 通选课类别筛选；星期/节次交由本地匹配）。"""
    effective_type = str(course_type_override or target.course_type or "").strip().lower()
    teachers = [t for t in (target.teachers or ()) if str(t).strip()]
    skls = str(teachers[0]).strip() if len(teachers) == 1 else ""
    filter_full_flag = False if ignore_filter_full else bool(target.filter_full)
    raw_dept = "" if effective_type == "public" else (target.department if department_override is None else department_override)
    kkdw_val, _kkdw_lbl, _kkdw_exact = resolve_kkdw_param(str(raw_dept or ""), kkdw_options)
    params: dict[str, str] = {
        "kcxx": target.effective_keyword(),
        "skls": skls,
        "skxq": "",
        "skjc": "",
        "endJc": "",
        "sfym": "true" if filter_full_flag else "false",
        "sfct": "true" if target.filter_conflict else "false",
        "sfxx": "true" if target.filter_restricted else "false",
        "skfs": "",
        "kkdw": kkdw_val,
        "kcxz": "",
    }
    if effective_type == "public":
        cat = (
            int(target.public_category or 0)
            if public_category_override is None
            else int(public_category_override or 0)
        )
        params["szjylb"] = resolve_szjylb_param(cat, public_cat_options)
    return params


def build_datatable_payload(
    start: int = 0,
    page_size: int = 20,
    *,
    course_type: str = "",
) -> dict[str, str]:
    """构造完整 14 列 DataTables 1.9 表单参数（按选课类型对齐列定义，缺少键会导致强智回 404）。"""
    cols = DT_COLUMNS_PUBLIC if str(course_type or "").strip().lower() == "public" else DT_COLUMNS
    payload: dict[str, str] = {
        "sEcho": "1",
        "iColumns": str(len(cols)),
        "sColumns": "",
        "iDisplayStart": str(max(0, int(start))),
        "iDisplayLength": str(max(1, int(page_size))),
    }
    for idx, prop in enumerate(cols):
        payload[f"mDataProp_{idx}"] = prop
    return payload


def parse_enroll_response(body_text: str) -> tuple[bool, str]:
    """解析选课操作响应（兼容 success 数组 [true] 与标量 true），拦截验证码/冲突待确认。"""
    raw = str(body_text or "").strip()
    if not raw:
        return False, "服务端返回空响应"

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        if "验证码" in raw:
            raise XsxkCaptchaRequiredError(raw[:160])
        if "成功" in raw:
            return True, raw[:160]
        return False, raw[:160]

    if not isinstance(data, dict):
        return False, raw[:160]

    msg = _clean_text(data.get("message") or data.get("msg") or "")
    if "验证码" in msg:
        raise XsxkCaptchaRequiredError(msg or "选课需要输入验证码")

    raw_succ = data.get("success")
    ok = False
    if isinstance(raw_succ, list):
        ok = any(bool(x) for x in raw_succ)
    elif isinstance(raw_succ, bool):
        ok = raw_succ
    elif isinstance(raw_succ, str):
        ok = raw_succ.strip().lower() in ("true", "1", "yes")
    elif "成功" in msg:
        ok = True

    if ok and "还有" in msg:
        # 页面会弹出冲突处置确认框，严禁自动覆盖确认
        raise XsxkConflictPendingError(msg or "存在时间冲突待人工确认")

    return ok, (msg or ("选课成功" if ok else "选课未成功"))


class XsxkClient:
    """线程安全、带全局串行限流与代理/WebVPN 自动路由的强智选课客户端。"""

    def __init__(
        self,
        api=None,
        *,
        base_url: str = DEFAULT_JW_BASE_URL,
        sso_login_url: str = DEFAULT_SSO_LOGIN_URL,
        min_interval_sec: float = 1.5,
        rate_limit_mode: str = "adaptive",
        read_uri_floor_sec: float = 0.45,
        global_read_floor_sec: float = 0.08,
        write_floor_sec: float = 1.2,
        enroll_only_uri_floor_sec: float = 0.35,
    ):
        self.api = api
        self.base_url = base_url.rstrip("/")
        self.sso_login_url = sso_login_url
        self.limiter = SerialRateLimiter(
            min_interval_sec=min_interval_sec,
            read_uri_floor_sec=read_uri_floor_sec,
            global_read_floor_sec=global_read_floor_sec,
            write_floor_sec=write_floor_sec,
            enroll_only_uri_floor_sec=enroll_only_uri_floor_sec,
        )
        self._rate_limit_mode = rate_limit_mode if rate_limit_mode in RATE_LIMIT_MODE_LABELS else "adaptive"
        self._lock = threading.RLock()
        self._clock_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._reset_pending = False
        self._close_pending = False
        self.session = requests.Session()
        self.session.trust_env = True
        self.session.verify = False
        self.session.headers.update({"User-Agent": _BROWSER_UA})
        install_sso_bypass_adapter(self.session, api)
        self._logged_user = ""
        self._use_webvpn = False
        self._on_campus = True
        self._in_proxy_mode = False
        self._active_xkid = ""
        self._active_round_flags: dict[str, Any] = {}
        self._kkdw_options_by_type: dict[str, list[tuple[str, str]]] = {}
        self._kkdw_options: list[tuple[str, str]] = []
        self._public_cat_options: list[tuple[str, str]] = []
        self._fetched_shell_types: set[str] = set()
        self._server_time_offset_sec = 0.0
        self._server_time_synced = False

    def set_rate_limit_mode(self, mode: str):
        norm = str(mode or "").strip().lower()
        self._rate_limit_mode = norm if norm in RATE_LIMIT_MODE_LABELS else "adaptive"

    def get_rate_limit_mode(self) -> str:
        return self._rate_limit_mode

    def get_adaptive_status(self) -> dict[str, Any]:
        return self.limiter.get_adaptive_status(self._rate_limit_mode)

    def is_round_active(self, username: str) -> bool:
        return bool(
            self._logged_user
            and self._logged_user == norm_username(username)
            and self._active_xkid
        )

    def get_clock_offset_sec(self) -> float:
        with self._clock_lock:
            return float(self._server_time_offset_sec)

    def is_clock_synced(self) -> bool:
        with self._clock_lock:
            return bool(self._server_time_synced)

    def now_dt(self) -> datetime:
        with self._clock_lock:
            offset = float(self._server_time_offset_sec)
        return datetime.fromtimestamp(time.time() + offset)

    def _update_server_clock(self, resp: requests.Response):
        hdrs = getattr(resp, "headers", None)
        if not hdrs:
            return
        date_hdr = hdrs.get("Date") or hdrs.get("date")
        if not date_hdr:
            return
        try:
            dt = parsedate_to_datetime(str(date_hdr).strip())
            if dt is None:
                return
            server_ts = dt.timestamp()
            local_ts = time.time()
            offset = server_ts - local_ts
            # 忽略异常大偏移（> 1 天）以防伪造或错乱响应头污染时钟
            if abs(offset) > 86400.0:
                return
            with self._clock_lock:
                self._server_time_offset_sec = offset
                self._server_time_synced = True
        except Exception:
            pass

    def _clear_round_state_locked(self):
        self._logged_user = ""
        self._active_xkid = ""
        self._active_round_flags = {}
        self._kkdw_options_by_type = {}
        self._kkdw_options = []
        self._public_cat_options = []
        self._fetched_shell_types = set()

    def _merge_shell_options_locked(self, ct: str, flags: dict[str, Any]):
        if ct != "public":
            k_opts = [(str(v), str(l)) for v, l in (flags.get("kkdw_options") or ()) if str(v).strip() and str(l).strip()]
            if k_opts:
                self._kkdw_options_by_type[ct] = list(k_opts)
                seen = {v for v, _l in self._kkdw_options}
                for v, l in k_opts:
                    if v not in seen:
                        seen.add(v)
                        self._kkdw_options.append((v, l))
        if ct == "public":
            p_opts = [(str(v), str(l)) for v, l in (flags.get("public_cat_options") or ()) if str(v).strip() and str(l).strip()]
            if p_opts:
                self._public_cat_options = list(p_opts)

    def get_shell_filter_options(self) -> dict[str, Any]:
        with self._lock:
            return {
                "kkdw_options": list(self._kkdw_options),
                "kkdw_options_by_type": {k: list(v) for k, v in self._kkdw_options_by_type.items()},
                "public_cat_options": list(self._public_cat_options),
            }

    def ensure_shell_filter_options(
        self,
        shell_types: Iterable[str] = tuple(SHELL_ENDPOINTS.keys()),
        stop_event: Optional[threading.Event] = None,
        *,
        priority: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._flush_pending_reset_locked()
            try:
                if not self._active_xkid:
                    return self.get_shell_filter_options()
                to_fetch = [
                    ct for ct in (shell_types or ())
                    if ct in SHELL_ENDPOINTS and ct not in self._fetched_shell_types
                ]
                for ct in to_fetch:
                    rs = self._raw_req(
                        "GET",
                        f"{self.base_url}{SHELL_ENDPOINTS[ct]}",
                        stop_event=stop_event,
                        allow_redirects=True,
                        priority=priority,
                    )
                    ts = self._decode_resp(rs)
                    if rs.status_code == 200:
                        try:
                            self._inspect_response(rs, ts, expect_json=False)
                        except XsxkRoundNotOpenError:
                            self._fetched_shell_types.add(ct)
                            continue
                        flags = parse_round_shell_flags(ts)
                        self._fetched_shell_types.add(ct)
                        self._merge_shell_options_locked(ct, flags)
                    elif rs.status_code == 404:
                        self._fetched_shell_types.add(ct)
                return self.get_shell_filter_options()
            finally:
                self._finish_pending_state_locked()

    def _flush_pending_reset_locked(self):
        with self._state_lock:
            pending = self._reset_pending
            self._reset_pending = False
        if pending:
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            self._clear_round_state_locked()

    def _finish_pending_state_locked(self):
        with self._state_lock:
            reset_pending = self._reset_pending
            close_pending = self._close_pending
            self._reset_pending = False
            self._close_pending = False
        if reset_pending:
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            self._clear_round_state_locked()
        if close_pending:
            try:
                self.session.close()
            except Exception:
                pass

    def set_network_env(self, env: dict):
        if isinstance(env, dict):
            self._on_campus = bool(env.get("on_campus", True))
            self._in_proxy_mode = bool(env.get("in_proxy_mode", False))

    def set_min_interval(self, seconds: float):
        self.limiter.set_interval(seconds)

    def reset_session(self):
        with self._state_lock:
            self._reset_pending = True
        self._logged_user = ""
        self._active_xkid = ""
        self._active_round_flags = {}
        if self._lock.acquire(blocking=False):
            try:
                try:
                    self.session.cookies.clear()
                except Exception:
                    pass
                self._clear_round_state_locked()
                with self._state_lock:
                    self._reset_pending = False
            finally:
                self._lock.release()

    def close(self):
        with self._state_lock:
            self._close_pending = True
        self._logged_user = ""
        self._active_xkid = ""
        if self._lock.acquire(blocking=False):
            try:
                try:
                    self.session.close()
                except Exception:
                    pass
                with self._state_lock:
                    self._close_pending = False
            finally:
                self._lock.release()

    def _request_proxies(self) -> Optional[dict]:
        api = self.api
        if api is None:
            return None
        try:
            env = api.get_network_env() if callable(getattr(api, "get_network_env", None)) else {}
            if not env.get("in_proxy_mode"):
                return None
            pst = api.get_proxy_status() if callable(getattr(api, "get_proxy_status", None)) else None
            if pst is None or getattr(pst, "tun_running", False):
                return None
            if (
                getattr(pst, "twfid_valid", False)
                and getattr(pst, "mode", "") in ("campus", "all")
                and (getattr(pst, "proxy_running", False) or getattr(pst, "is_effective", False))
                and getattr(pst, "proxy_addr", "")
            ):
                addr = str(pst.proxy_addr)
                if not addr.startswith(("http://", "https://")):
                    addr = f"http://{addr}"
                return {"http": addr, "https": addr}
        except Exception:
            pass
        return None

    def _to_webvpn_url(self, url: str) -> Optional[str]:
        webvpn = getattr(self.api, "webvpn", None) if self.api is not None else None
        if webvpn is None:
            return None
        # 本地回环测试地址绝不走 WebVPN 转换
        if "127.0.0.1" in url or "localhost" in url:
            return None
        try:
            if not getattr(webvpn, "twfid", ""):
                if getattr(webvpn, "name", "") and getattr(webvpn, "password", "") and getattr(webvpn, "key", ""):
                    webvpn.login()
            twfid = getattr(webvpn, "twfid", "")
            if not twfid:
                return None
            self.session.cookies.set("TWFID", twfid, domain=".webvpn.stu.edu.cn")
            return get_vpn_url(url)
        except Exception:
            return None

    def _raw_req(
        self,
        method: str,
        url: str,
        stop_event: Optional[threading.Event] = None,
        *,
        timeout: float | tuple[float, float] = 15.0,
        pace: Optional[bool] = None,
        kind: str = "read",
        priority: bool = False,
        **kwargs,
    ) -> requests.Response:
        if pace is True:
            eff_mode = "all_requests"
        elif pace is False:
            eff_mode = ""
        else:
            eff_mode = self._rate_limit_mode

        norm_t = _norm_timeout(timeout)
        if "proxies" not in kwargs:
            px = self._request_proxies()
            if px is not None:
                kwargs["proxies"] = px
        target = url
        if self._use_webvpn:
            vpn_u = self._to_webvpn_url(url)
            if vpn_u:
                target = vpn_u

        if not eff_mode:
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("任务已停止")
            self.limiter.record_request()
            try:
                resp = self.session.request(method, target, timeout=norm_t, **kwargs)
                self._update_server_clock(resp)
                return resp
            except requests.RequestException:
                if not self._use_webvpn:
                    vpn_u = self._to_webvpn_url(url)
                    if vpn_u:
                        self._use_webvpn = True
                        resp = self.session.request(method, vpn_u, timeout=norm_t, **kwargs)
                        self._update_server_clock(resp)
                        return resp
                raise

        with self.limiter.acquire(
            url,
            mode=eff_mode,
            kind=kind,
            priority=priority,
            stop_event=stop_event,
        ):
            try:
                resp = self.session.request(method, target, timeout=norm_t, **kwargs)
                self._update_server_clock(resp)
                return resp
            except requests.RequestException:
                if not self._use_webvpn:
                    vpn_u = self._to_webvpn_url(url)
                    if vpn_u:
                        self._use_webvpn = True
                        resp = self.session.request(method, vpn_u, timeout=norm_t, **kwargs)
                        self._update_server_clock(resp)
                        return resp
                raise

    @staticmethod
    def _decode_resp(resp: requests.Response) -> str:
        raw = getattr(resp, "content", None)
        if isinstance(raw, (bytes, bytearray)) and raw:
            ct = str((resp.headers or {}).get("Content-Type") or "").lower()
            if "gbk" in ct or "gb2312" in ct or "gb18030" in ct:
                return raw.decode("gb18030", errors="replace")
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw.decode("gb18030", errors="replace")
        return str(getattr(resp, "text", "") or "")

    @staticmethod
    def _extract_js_sso_redirect(html_text: str) -> str:
        text = str(html_text or "")
        if not text:
            return ""
        patterns = (
            r"""(?:window\.)?location(?:\.href)?\s*=\s*['"]([^'"]+(?:sso\.stu\.edu\.cn|sso-stu-edu-cn)[^'"]*)['"]""",
            r"""proxyLoc(?:ation)?\([^)]*\)\.href\s*=\s*['"]([^'"]+(?:sso\.stu\.edu\.cn|sso-stu-edu-cn)[^'"]*)['"]""",
        )
        for pat in patterns:
            m = re.search(pat, text, re.IGNORECASE)
            if m:
                return m.group(1).strip()
        return ""

    def _is_sso_page(self, resp: requests.Response, text: str) -> bool:
        url = str(getattr(resp, "url", "") or "").lower()
        if "sso.stu.edu.cn" in url or "sso-stu-edu-cn" in url:
            return True
        if "logintoxk" in url or "login.jsp" in url:
            return True
        if 'id="fm1"' in text or "id='fm1'" in text:
            return True
        if self._extract_js_sso_redirect(text):
            return True
        lower_html = str(text or "").lower()
        if len(lower_html) < 4096 and "<table" not in lower_html and ".href" in lower_html and any(
            tok in lower_html for tok in ("sso.stu.edu.cn", "sso-stu-edu-cn", "logintoxk")
        ):
            return True
        if "请先登录" in text or "登录已超时" in text or "用户没有登录" in text:
            return True
        return False

    def _check_rate_limit_text(self, text: str, message: str):
        """检测响应文本是否触发强智高频强制注销；若触发则上调自适应退避并清空会话。"""
        if any(tok in text for tok in ("过于频繁", "已被注销登录", "sso.stu.edu.cn/logout")):
            self.limiter.on_rate_limited()
            self.reset_session()
            raise XsxkRateLimitError(message)

    def _inspect_response(self, resp: requests.Response, text: str, *, expect_json: bool = False):
        """统一检测频率注销、会话失效与未开窗页面。"""
        # 1. 高频熔断优先识别
        self._check_rate_limit_text(text, "触发教务系统高频熔断，会话已被注销")

        # 2. 会话失效识别
        trimmed = text.strip().lower()
        if trimmed == "undefined":
            self.reset_session()
            raise XsxkSessionExpiredError("教务选课会话已失效（undefined）")
        if self._is_sso_page(resp, text):
            self.reset_session()
            raise XsxkSessionExpiredError("教务会话已过期，跳转至登录页")
        if expect_json and "注销" in text and not trimmed.startswith("{"):
            self.reset_session()
            raise XsxkSessionExpiredError("接口返回了门户 HTML 页面，会话已过期")

        # 3. 轮次未开 / 暂未开放
        reason = _match_not_open_reason(text)
        if reason:
            raise XsxkRoundNotOpenError(f"当前未开放选课或会话未进入有效轮次（{reason}）")
        self.limiter.on_request_ok()

    def login(
        self,
        username: str,
        password: str,
        stop_event: Optional[threading.Event] = None,
        *,
        priority: bool = False,
    ):
        """执行 CAS SSO 登录并建立 jw.stu.edu.cn 会话（同账号先探活复用，否则清空残余 Cookie 全新认证）。"""
        sso_user = norm_username(username)
        if not sso_user or not password:
            raise XsxkError("未配置可用的教务账号或密码")

        with self._lock:
            self._flush_pending_reset_locked()
            try:
                # 1. 同账号快速复用探活：直接请求 blankPage.jsp，避免复用时因本会话已有 TGC 误判为代理接管
                if self._logged_user == sso_user:
                    r_ka = self._raw_req(
                        "GET",
                        f"{self.base_url}{EP_KEEPALIVE}",
                        stop_event=stop_event,
                        allow_redirects=True,
                        priority=priority,
                    )
                    t_ka = self._decode_resp(r_ka)
                    self._check_rate_limit_text(t_ka, "登录前检测触发高频注销")
                    if (
                        r_ka.status_code == 200
                        and not self._is_sso_page(r_ka, t_ka)
                        and not _match_not_open_reason(t_ka)
                        and not _is_webvpn_error_resp(r_ka, t_ka)
                    ):
                        self.limiter.on_request_ok()
                        return

                # 2. 全新干净 CAS 登录：无条件清空残余 TGC / JSESSIONID / _logged_user / _active_xkid
                self.reset_session()

                r = self._raw_req("GET", f"{self.base_url}/", stop_event=stop_event, allow_redirects=True, priority=priority)
                text = self._decode_resp(r)
                self._check_rate_limit_text(text, "登录前检测触发高频注销")

                form = None
                if self._is_sso_page(r, text):
                    js_sso = self._extract_js_sso_redirect(text)
                    if js_sso:
                        r = self._raw_req("GET", js_sso, stop_event=stop_event, allow_redirects=True, priority=priority)
                        text = self._decode_resp(r)
                        self._check_rate_limit_text(text, "登录前检测触发高频注销")

                    if self._is_sso_page(r, text):
                        soup = BeautifulSoup(text, "lxml")
                        form = soup.find("form", id="fm1")
                    if form is None:
                        r = self._raw_req("GET", self.sso_login_url, stop_event=stop_event, allow_redirects=True, priority=priority)
                        text = self._decode_resp(r)
                        self._check_rate_limit_text(text, "登录前检测触发高频注销")
                        if self._is_sso_page(r, text):
                            soup = BeautifulSoup(text, "lxml")
                            form = soup.find("form", id="fm1")

                if form is None:
                    self.reset_session()
                    renew_url = f"{self.sso_login_url}{'&' if '?' in self.sso_login_url else '?'}renew=true"
                    r = self._raw_req("GET", renew_url, stop_event=stop_event, allow_redirects=True, priority=priority)
                    text = self._decode_resp(r)
                    self._check_rate_limit_text(text, "登录前检测触发高频注销")
                    if self._is_sso_page(r, text):
                        soup = BeautifulSoup(text, "lxml")
                        form = soup.find("form", id="fm1")

                if form is None:
                    if _is_webvpn_error_resp(r, text):
                        raise XsxkError("WebVPN 代理会话（TWFID）已过期或未就绪，请先刷新 WebVPN 登录态后重试")
                    if r.status_code != 200:
                        raise XsxkError(f"教务/统一认证页面返回异常状态码 HTTP {r.status_code}")
                    not_open = _match_not_open_reason(text)
                    if not_open:
                        raise XsxkRoundNotOpenError(f"教务/选课系统当前未开放：{not_open}")
                    if not self._is_sso_page(r, text):
                        raise XsxkError(
                            "检测到代理或统一认证会话自动接管了登录态，无法以当前所选账号登录选课系统，请检查 WebVPN 代理 SSO 同步设置后重试。"
                        )
                    raise XsxkError("未找到 STU 统一认证登录表单，可能网络不可达")

                action = form.get("action") or r.url
                login_url = urljoin(r.url or self.sso_login_url, action)
                payload = {
                    inp["name"]: inp.get("value", "")
                    for inp in form.find_all("input")
                    if inp.get("name")
                }
                payload["username"] = sso_user
                payload["password"] = password

                r2 = self._raw_req("POST", login_url, stop_event=stop_event, data=payload, allow_redirects=True, priority=priority)
                text2 = self._decode_resp(r2)
                self._check_rate_limit_text(text2, "登录提交时触发高频注销")
                if self._is_sso_page(r2, text2):
                    raise XsxkError("教务 SSO 登录未通过，请检查账号和密码是否正确")
                if r2.status_code != 200:
                    raise XsxkError(f"教务 SSO 登录返回 HTTP {r2.status_code}")
                self._logged_user = sso_user
                self.limiter.on_request_ok()
            finally:
                self._finish_pending_state_locked()

    def keepalive(self, stop_event: Optional[threading.Event] = None, *, priority: bool = False) -> bool:
        with self._lock:
            self._flush_pending_reset_locked()
            try:
                r = self._raw_req("GET", f"{self.base_url}{EP_KEEPALIVE}", stop_event=stop_event, allow_redirects=True, priority=priority)
                text = self._decode_resp(r)
                self._check_rate_limit_text(text, "保活请求触发高频注销")
                if self._is_sso_page(r, text):
                    self.reset_session()
                    return False
                if r.status_code == 200:
                    self.limiter.on_request_ok()
                    return True
                return False
            finally:
                self._finish_pending_state_locked()

    def fetch_rounds(self, stop_event: Optional[threading.Event] = None, *, priority: bool = False) -> list[RoundInfo]:
        with self._lock:
            self._flush_pending_reset_locked()
            try:
                r = self._raw_req("GET", f"{self.base_url}{EP_ROUND_LIST}", stop_event=stop_event, allow_redirects=True, priority=priority)
                text = self._decode_resp(r)
                self._inspect_response(r, text, expect_json=False)
                if r.status_code != 200:
                    raise XsxkError(f"查询选课轮次失败（HTTP {r.status_code}）")
                return parse_rounds_html(text)
            finally:
                self._finish_pending_state_locked()

    def enter_round(
        self,
        xkid: str,
        stop_event: Optional[threading.Event] = None,
        *,
        check_shell_types: Iterable[str] = ("inplan",),
        priority: bool = False,
    ) -> dict[str, Any]:
        rid = str(xkid or "").strip()
        if not rid:
            raise XsxkRoundNotOpenError("选课轮次 ID 为空")
        with self._lock:
            self._flush_pending_reset_locked()
            try:
                r1 = self._raw_req(
                    "GET",
                    f"{self.base_url}{EP_ENTER_WORKSPACE}",
                    stop_event=stop_event,
                    params={"jx0502zbid": rid},
                    allow_redirects=True,
                    priority=priority,
                )
                t1 = self._decode_resp(r1)
                self._inspect_response(r1, t1, expect_json=False)
                if r1.status_code != 200:
                    raise XsxkError(f"进入选课工作区失败（HTTP {r1.status_code}）")

                r2 = self._raw_req(
                    "GET",
                    f"{self.base_url}{EP_SELECT_BOTTOM}",
                    stop_event=stop_event,
                    params={"jx0502zbid": rid, "sfylxkstr": ""},
                    allow_redirects=True,
                    priority=priority,
                )
                t2 = self._decode_resp(r2)
                if r2.status_code != 404:
                    self._inspect_response(r2, t2, expect_json=False)

                captcha_required = False
                lottery_enabled = False
                lottery_type = ""
                has_sfym = True
                self._kkdw_options_by_type = {}
                self._kkdw_options = []
                self._public_cat_options = []
                self._fetched_shell_types = set()
                shell_list = []
                for ct in check_shell_types or ():
                    if ct in SHELL_ENDPOINTS and ct not in shell_list:
                        shell_list.append(ct)
                for ct in shell_list:
                    rs = self._raw_req(
                        "GET",
                        f"{self.base_url}{SHELL_ENDPOINTS[ct]}",
                        stop_event=stop_event,
                        allow_redirects=True,
                        priority=priority,
                    )
                    ts = self._decode_resp(rs)
                    if rs.status_code == 200:
                        try:
                            self._inspect_response(rs, ts, expect_json=False)
                        except XsxkRoundNotOpenError:
                            if len(shell_list) > 1:
                                continue
                            raise
                        flags = parse_round_shell_flags(ts)
                        self._fetched_shell_types.add(ct)
                        self._merge_shell_options_locked(ct, flags)
                        if flags["captcha_required"]:
                            captcha_required = True
                        if flags["lottery_enabled"]:
                            lottery_enabled = True
                            if flags["lottery_type"] and not lottery_type:
                                lottery_type = flags["lottery_type"]
                            if not flags["has_sfym"]:
                                has_sfym = False
                    elif rs.status_code == 404:
                        self._fetched_shell_types.add(ct)

                self._active_xkid = rid
                result_flags = {
                    "xkid": rid,
                    "captcha_required": captcha_required,
                    "lottery_enabled": lottery_enabled,
                    "lottery_type": lottery_type,
                    "has_sfym": has_sfym,
                    "kkdw_options": list(self._kkdw_options),
                    "kkdw_options_by_type": {k: list(v) for k, v in self._kkdw_options_by_type.items()},
                    "public_cat_options": list(self._public_cat_options),
                }
                self._active_round_flags = dict(result_flags)
                return result_flags
            finally:
                self._finish_pending_state_locked()

    def fetch_selected_course_codes(
        self,
        term: str,
        stop_event: Optional[threading.Event] = None,
        *,
        priority: bool = False,
    ) -> set[str]:
        norm_term = normalize_term_code(term)
        codes: set[str] = set()
        with self._lock:
            self._flush_pending_reset_locked()
            try:
                # 1. 优先拉取当前选课工作区实时选课结果页（不依赖 xnxqid 格式）
                if self._active_xkid:
                    r_cur = self._raw_req(
                        "GET",
                        f"{self.base_url}{EP_ROUND_SELECTED_LIST}",
                        stop_event=stop_event,
                        params={"isktx": "true"},
                        allow_redirects=True,
                        priority=priority,
                    )
                    t_cur = self._decode_resp(r_cur)
                    self._check_rate_limit_text(t_cur, "查询当轮已选课程触发高频注销")
                    if self._is_sso_page(r_cur, t_cur):
                        self.reset_session()
                        raise XsxkSessionExpiredError("查询当轮已选课程时会话失效")
                    if r_cur.status_code == 200:
                        self.limiter.on_request_ok()
                        codes.update(parse_selected_codes_html(t_cur))

                # 2. 补充拉取教务选课结果总表（规范化中文学期名 -> 2026-2027-2）
                if norm_term:
                    r = self._raw_req(
                        "POST",
                        f"{self.base_url}{EP_SELECTED_LIST}",
                        stop_event=stop_event,
                        data={"xnxqid": norm_term},
                        allow_redirects=True,
                        priority=priority,
                    )
                    text = self._decode_resp(r)
                    self._check_rate_limit_text(text, "查询已选课程触发高频注销")
                    if self._is_sso_page(r, text):
                        self.reset_session()
                        raise XsxkSessionExpiredError("查询已选课程时会话失效")
                    if r.status_code == 200:
                        self.limiter.on_request_ok()
                        codes.update(parse_selected_codes_html(text))
                return codes
            finally:
                self._finish_pending_state_locked()

    def search_courses(
        self,
        target: GrabTarget,
        stop_event: Optional[threading.Event] = None,
        *,
        start: int = 0,
        page_size: int = 20,
        course_type_override: Optional[str] = None,
        public_category_override: Optional[int] = None,
        ignore_filter_full: bool = False,
        priority: bool = False,
    ) -> tuple[list[CourseCandidate], int]:
        effective_type = str(course_type_override or target.course_type or "").strip().lower()
        ep = SEARCH_ENDPOINTS.get(effective_type)
        if not ep:
            raise XsxkError(f"不支持的选课类型：{effective_type}")

        with self._lock:
            self._flush_pending_reset_locked()
            try:
                if effective_type == "public":
                    kkdw_opts = []
                    kkdw_val, kkdw_lbl, kkdw_exact = ("", "", False)
                else:
                    kkdw_opts = list(self._kkdw_options_by_type.get(effective_type) or self._kkdw_options)
                    kkdw_val, kkdw_lbl, kkdw_exact = resolve_kkdw_param(target.department, kkdw_opts)
                pub_opts = list(self._public_cat_options)
                eff_pcat = (
                    int(target.public_category or 0)
                    if public_category_override is None
                    else int(public_category_override or 0)
                )
                params = build_search_query(
                    target,
                    course_type_override=effective_type,
                    public_category_override=public_category_override,
                    kkdw_options=kkdw_opts,
                    public_cat_options=pub_opts,
                    ignore_filter_full=ignore_filter_full,
                )
                payload = build_datatable_payload(start=start, page_size=page_size, course_type=effective_type)
                headers = {
                    "Origin": self.base_url,
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                    "X-Requested-With": "XMLHttpRequest",
                }
                if self._active_xkid:
                    headers["Referer"] = f"{self.base_url}{EP_ENTER_WORKSPACE}?jx0502zbid={self._active_xkid}"

                r = self._raw_req(
                    "POST",
                    f"{self.base_url}{ep}",
                    stop_event=stop_event,
                    params=params,
                    data=payload,
                    headers=headers,
                    allow_redirects=True,
                    priority=priority,
                )
                text = self._decode_resp(r)
                self._inspect_response(r, text, expect_json=True)
                if r.status_code == 404:
                    raise XsxkRoundNotOpenError("选课列表接口返回 404，需重新进入轮次")
                if r.status_code != 200:
                    raise XsxkError(f"检索课程失败（HTTP {r.status_code}）")

                try:
                    data = json.loads(text)
                except json.JSONDecodeError as e:
                    raise XsxkError(f"课程列表响应不是有效 JSON：{e}") from e

                rows = data.get("aaData") or []
                total_raw = data.get("iTotalDisplayRecords") or data.get("iTotalRecords") or len(rows)
                try:
                    total = int(float(str(total_raw)))
                except (ValueError, TypeError):
                    total = len(rows)

                kkdw_label_by_code = {str(v).strip(): str(l).strip() for v, l in kkdw_opts if str(v).strip() and str(l).strip()}
                cands: list[CourseCandidate] = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    raw_time = _raw_str(row.get("sksj"))
                    rem_str = _raw_str(row.get("syrs"))
                    raw_cfbs = row.get("cfbs")
                    cfbs_str = "" if raw_cfbs is None else str(raw_cfbs).strip()
                    if cfbs_str.lower() == "null":
                        cfbs_str = ""
                    szkcfl_raw = _raw_str(row.get("szkcfl") or row.get("szjylb")).strip()
                    szkcflmc = _raw_str(row.get("szkcflmc") or row.get("tsTskflMc")).strip()
                    pcat = 0
                    if szkcfl_raw.isdigit() and 1 <= int(szkcfl_raw) <= 7:
                        pcat = int(szkcfl_raw)
                    elif szkcflmc:
                        pcat = map_general_category_to_szjylb(szkcflmc)
                    if effective_type == "public" and pcat == 0 and eff_pcat > 0:
                        pcat = eff_pcat
                        if not szkcflmc:
                            szkcflmc = PUBLIC_CATEGORY_LABELS.get(eff_pcat, "")

                    dept_name = next(
                        (v for k in ("dwmc", "kkdwmc", "kkyxmc", "yxmc", "kkdw", "kkyx") if (v := _clean_nullable_str(row.get(k)))),
                        "",
                    )
                    dept_code = next(
                        (v for k in ("dwbm", "kkdwbh", "kkdwdm", "dwdm") if (v := _clean_nullable_str(row.get(k)))),
                        "",
                    )
                    if dept_name and dept_name in kkdw_label_by_code:
                        if not dept_code:
                            dept_code = dept_name
                        dept_name = kkdw_label_by_code[dept_name]
                    if not dept_name and kkdw_val and kkdw_exact:
                        dept_name = kkdw_lbl or kkdw_val
                    if not dept_code and kkdw_val and kkdw_exact:
                        dept_code = kkdw_val

                    cands.append(CourseCandidate(
                        lesson_id=_raw_str(row.get("jx0404id")).strip(),
                        enroll_id=_raw_str(row.get("jx02id")).strip(),
                        code=_raw_str(row.get("kch")).strip(),
                        name=_raw_str(row.get("kcmc")).strip(),
                        group_name=_raw_str(row.get("fzmc")).strip(),
                        credit=_raw_str(row.get("xf")).strip(),
                        teacher=_raw_str(row.get("skls")).strip(),
                        time_text=clean_sksj_html(raw_time),
                        raw_time=raw_time,
                        location=clean_sksj_html(_raw_str(row.get("skdd"))),
                        campus=_raw_str(row.get("xqmc")).strip(),
                        enrolled=_raw_str(row.get("xkrs")).strip(),
                        remaining=rem_str.strip(),
                        teach_mode=_raw_str(row.get("skfsmc")).strip(),
                        conflict_note=_raw_str(row.get("ctsm")).strip(),
                        operation=_raw_str(row.get("czOper")).strip(),
                        course_type=effective_type,
                        remaining_int=parse_remaining_int(rem_str),
                        cfbs=cfbs_str,
                        xkzt=_raw_str(row.get("xkzt")).strip(),
                        public_category=pcat,
                        public_category_name=szkcflmc,
                        department=dept_name,
                        department_code=dept_code,
                    ))
                return cands, total
            finally:
                self._finish_pending_state_locked()

    def fetch_selected_courses_detail(
        self,
        stop_event: Optional[threading.Event] = None,
        *,
        priority: bool = False,
    ) -> list[SelectedCourseRecord]:
        with self._lock:
            self._flush_pending_reset_locked()
            try:
                r = self._raw_req(
                    "GET",
                    f"{self.base_url}{EP_ROUND_SELECTED_LIST}",
                    stop_event=stop_event,
                    params={"isktx": "true"},
                    allow_redirects=True,
                    priority=priority,
                )
                text = self._decode_resp(r)
                self._inspect_response(r, text, expect_json=False)
                if r.status_code == 404:
                    return []
                if r.status_code != 200:
                    raise XsxkError(f"查询当轮已选课程失败（HTTP {r.status_code}）")
                return parse_selected_courses_detail_html(text)
            finally:
                self._finish_pending_state_locked()

    def fetch_credit_limits(
        self,
        stop_event: Optional[threading.Event] = None,
        *,
        priority: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._flush_pending_reset_locked()
            try:
                r = self._raw_req(
                    "GET",
                    f"{self.base_url}{EP_CREDIT_LIMITS}",
                    stop_event=stop_event,
                    allow_redirects=True,
                    priority=priority,
                )
                text = self._decode_resp(r)
                self._inspect_response(r, text, expect_json=False)
                if r.status_code != 200:
                    return {}
                return parse_credit_limits_html(text)
            finally:
                self._finish_pending_state_locked()

    def drop_course(
        self,
        lesson_id: str,
        record_id: str = "",
        stop_event: Optional[threading.Event] = None,
        *,
        priority: bool = False,
    ) -> tuple[bool, str]:
        lid = str(lesson_id or "").strip()
        rid = str(record_id or "").strip()
        if not lid:
            raise XsxkError("缺少教学班 ID（jx0404id），无法退课")

        params: dict[str, str] = {"jx0404id": lid}
        if rid:
            params["jx0501id"] = rid
        headers = {"X-Requested-With": "XMLHttpRequest"}
        if self._active_xkid:
            headers["Referer"] = f"{self.base_url}{EP_ROUND_SELECTED_LIST}?isktx=true"

        with self._lock:
            self._flush_pending_reset_locked()
            try:
                r = self._raw_req(
                    "GET",
                    f"{self.base_url}{EP_DROP_COURSE}",
                    stop_event=stop_event,
                    params=params,
                    headers=headers,
                    allow_redirects=True,
                    kind="drop",
                    priority=priority,
                )
                text = self._decode_resp(r)
                self._inspect_response(r, text, expect_json=True)
                if r.status_code != 200:
                    return False, f"HTTP {r.status_code}"
                raw = str(text or "").strip()
                if not raw:
                    return False, "服务端返回空响应"
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    if "成功" in raw:
                        return True, raw[:160]
                    return False, raw[:160]
                if not isinstance(data, dict):
                    return False, raw[:160]
                msg = _clean_text(data.get("message") or data.get("msg") or "")
                raw_succ = data.get("success")
                ok = False
                if isinstance(raw_succ, list):
                    ok = any(bool(x) for x in raw_succ)
                elif isinstance(raw_succ, bool):
                    ok = raw_succ
                elif isinstance(raw_succ, str):
                    ok = raw_succ.strip().lower() in ("true", "1", "yes")
                elif "成功" in msg:
                    ok = True
                return ok, (msg or ("退课成功" if ok else "退课未成功"))
            finally:
                self._finish_pending_state_locked()

    def enroll_course(
        self,
        course_type: str,
        lesson_id: str,
        enroll_id: str,
        stop_event: Optional[threading.Event] = None,
        *,
        cfbs: str = "",
        priority: bool = False,
    ) -> tuple[bool, str]:
        ep = ENROLL_ENDPOINTS.get(course_type)
        if not ep:
            raise XsxkError(f"不支持的选课类型：{course_type}")
        lid = str(lesson_id or "").strip()
        eid = str(enroll_id or "").strip()
        if not lid or not eid:
            raise XsxkError("缺少教学班 ID（jx0404id）或课程 ID（jx02id）")

        cfbs_val = str(cfbs or "").strip()
        if not cfbs_val or cfbs_val.lower() == "null":
            cfbs_val = "null"

        params = {
            "kcid": eid,
            "cfbs": cfbs_val,
            "jx0404id": lid,
            "xkzy": "",
            "trjf": "",
        }
        headers = {"X-Requested-With": "XMLHttpRequest"}
        if self._active_xkid:
            headers["Referer"] = f"{self.base_url}{EP_ENTER_WORKSPACE}?jx0502zbid={self._active_xkid}"

        with self._lock:
            self._flush_pending_reset_locked()
            try:
                r = self._raw_req(
                    "GET",
                    f"{self.base_url}{ep}",
                    stop_event=stop_event,
                    params=params,
                    headers=headers,
                    allow_redirects=True,
                    kind="enroll",
                    priority=priority,
                )
                text = self._decode_resp(r)
                self._inspect_response(r, text, expect_json=True)
                if r.status_code != 200:
                    return False, f"HTTP {r.status_code}"
                return parse_enroll_response(text)
            finally:
                self._finish_pending_state_locked()
