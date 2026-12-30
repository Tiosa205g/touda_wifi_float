"""教务自动抢课数据模型与原子 TOML 配置持久化。"""

from __future__ import annotations

import base64
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import threading
import uuid
from typing import Any, Optional

import tomlkit

COURSE_TYPES: tuple[tuple[str, str], ...] = (
    ("auto", "自动识别（依次检索各类型）"),
    ("inplan", "本学期计划选课"),
    ("public", "公选课 / 通识选修"),
    ("knj", "专业内跨年级选课"),
    ("faw", "方案外 / 跨专业选课"),
)
CONCRETE_COURSE_TYPES: tuple[str, ...] = ("inplan", "public", "knj", "faw")
COURSE_TYPE_LABELS: dict[str, str] = dict(COURSE_TYPES)
COURSE_TYPE_SHORT_LABELS: dict[str, str] = {
    "auto": "自动识别",
    "inplan": "本学期计划",
    "public": "公选/通识",
    "knj": "专业跨年级",
    "faw": "方案外/跨专业",
}

PUBLIC_CATEGORIES: tuple[tuple[int, str], ...] = (
    (0, "全部通选类别"),
    (1, "体育课"),
    (2, "艺术教育课"),
    (3, "书院实践（劳动）课程"),
    (4, "公民与社会选修课"),
    (5, "文化与价值选修课"),
    (6, "科学与科学方法选修课"),
    (7, "其他通识课"),
)
PUBLIC_CATEGORY_LABELS: dict[int, str] = dict(PUBLIC_CATEGORIES)

BIG_PERIOD_PRESETS: tuple[tuple[int, int, str], ...] = (
    (1, 2, "第1大节 (1-2)"),
    (3, 5, "第2大节 (3-5)"),
    (6, 7, "第3大节 (6-7)"),
    (8, 10, "第4大节 (8-10)"),
    (11, 13, "第5大节 (11-13)"),
)

CRED_SOURCE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("shared", "跟随当前账号（校园网优先，为空兜底 WebVPN）"),
    ("webvpn_first", "优先 WebVPN 账号（避免切流量号误切）"),
    ("custom", "自定义独立教务账号密码"),
)
CRED_SOURCE_LABELS: dict[str, str] = dict(CRED_SOURCE_OPTIONS)

TIME_MATCH_MODES: tuple[tuple[str, str], ...] = (
    ("overlap", "时间有重叠即命中"),
    ("contained", "完全落在所选时段内"),
)

RATE_LIMIT_MODES: tuple[tuple[str, str], ...] = (
    ("adaptive", "自适应安全限流（按接口路径端到端节流 + 熔断退避，推荐）"),
    ("all_requests", "全部请求统一串行限流（保守固定间隔）"),
    ("enroll_only", "高速检索 / 重点限流选退提交（保留同接口防瞬崩底线）"),
)
RATE_LIMIT_MODE_LABELS: dict[str, str] = dict(RATE_LIMIT_MODES)

WEEKDAY_LABELS: dict[int, str] = {
    1: "周一",
    2: "周二",
    3: "周三",
    4: "周四",
    5: "周五",
    6: "周六",
    7: "周日",
}


def encode_b64(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    return base64.b64encode(raw.encode("utf-8")).decode("ascii")


def decode_b64(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    try:
        return base64.b64decode(raw.encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def norm_username(username: str) -> str:
    u = str(username or "").strip().lower()
    if "@stu.edu.cn" in u:
        u = u.split("@stu.edu.cn", 1)[0]
    return u.strip()


def split_list_tokens(raw: Any) -> list[str]:
    """将字符串（逗号/顿号/分号/斜杠/换行）或列表规范为去重去空的词元列表。"""
    if raw is None:
        return []
    items: list[str] = []
    if isinstance(raw, (list, tuple, set)):
        seq = raw
    else:
        seq = re.split(r"[,，、;；/\n]+", str(raw))
    seen: set[str] = set()
    for part in seq:
        txt = str(part or "").strip()
        if txt and txt not in seen:
            seen.add(txt)
            items.append(txt)
    return items


def _to_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(float(str(val).strip()))
    except (ValueError, TypeError):
        return default


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(str(val).strip())
    except (ValueError, TypeError):
        return default


def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off", ""):
        return False
    return default


def _norm_weekdays(raw: Any) -> list[int]:
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        seq = raw
    else:
        seq = re.findall(r"[1-7]", str(raw))
    out: list[int] = []
    for item in seq:
        w = _to_int(item, 0)
        if 1 <= w <= 7 and w not in out:
            out.append(w)
    out.sort()
    return out


def parse_remaining_int(val: Any) -> int | None:
    """将剩余人数字段（可能是数字、字符串或 '0'/'已满'/空）解析为整数。"""
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    if "已满" in s:
        return 0
    m = re.search(r"-?\d+", s)
    if not m:
        return None
    try:
        return int(m.group(0))
    except ValueError:
        return None


_DATETIME_WITH_TIME_RE = re.compile(
    r"(?P<y>\d{4})\s*[-/年.]\s*(?P<m>\d{1,2})\s*[-/月.]\s*(?P<d>\d{1,2})\s*日?\s*"
    r"[T\s]+\s*(?P<h>\d{1,2})\s*:\s*(?P<mi>\d{1,2})(?:\s*:\s*(?P<s>\d{1,2}))?"
)
_DATE_ONLY_RE = re.compile(
    r"(?P<y>\d{4})\s*[-/年.]\s*(?P<m>\d{1,2})\s*[-/月.]\s*(?P<d>\d{1,2})\s*日?"
)
_RANGE_SEP_RE = re.compile(r"\s*(?:[~～至—–到]|\s-\s)\s*")
_HM_RE = re.compile(r"^\s*(\d{1,2})\s*:\s*(\d{1,2})(?:\s*:\s*(\d{1,2}))?\s*$")


def format_datetime_str(dt: datetime) -> str:
    """统一格式化本地 naive datetime 为 YYYY-MM-DD HH:MM:SS。"""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_datetime_str(text: str, *, allow_date_only: bool = False, end_of_day: bool = False) -> Optional[datetime]:
    """解析常见日期时间文本（返回本地 naive datetime；默认要求包含时分）。"""
    s = str(text or "").strip()
    if not s:
        return None
    m = _DATETIME_WITH_TIME_RE.search(s)
    if m:
        try:
            return datetime(
                int(m.group("y")),
                int(m.group("m")),
                int(m.group("d")),
                int(m.group("h")),
                int(m.group("mi")),
                int(m.group("s") or 0),
            )
        except ValueError:
            return None
    if allow_date_only:
        md = _DATE_ONLY_RE.search(s)
        if md:
            try:
                if end_of_day:
                    return datetime(int(md.group("y")), int(md.group("m")), int(md.group("d")), 23, 59, 59)
                return datetime(int(md.group("y")), int(md.group("m")), int(md.group("d")), 0, 0, 0)
            except ValueError:
                return None
    return None


def parse_time_range(time_range: str) -> tuple[str, str]:
    """解析强智 xklc_list 选课时间列，返回 (start_time, end_time) 字符串。

    注意：单个纯日期（如 "2026-12-28"）无具体时分信息，必须返回 ("", "")，避免误判已结束/未开始。
    """
    raw = re.sub(r"\s+", " ", str(time_range or "").replace("\xa0", " ")).strip()
    if not raw:
        return "", ""

    # 1. 明确出现两个完整日期时间
    dt_matches = list(_DATETIME_WITH_TIME_RE.finditer(raw))
    if len(dt_matches) >= 2:
        start_dt = parse_datetime_str(dt_matches[0].group(0))
        end_dt = parse_datetime_str(dt_matches[1].group(0))
        if start_dt and end_dt:
            return format_datetime_str(start_dt), format_datetime_str(end_dt)

    # 2. 同日简写：2026-12-30 12:30 ~ 17:00 或 2026-12-30 12:30:00-17:00:00
    if len(dt_matches) == 1:
        m0 = dt_matches[0]
        start_dt = parse_datetime_str(m0.group(0))
        tail = raw[m0.end():].strip()
        if start_dt and tail:
            m_tail = re.match(
                r"^(?:[~～至—–到]|-)\s*(\d{1,2})\s*:\s*(\d{1,2})(?:\s*:\s*(\d{1,2}))?",
                tail,
            )
            if m_tail:
                try:
                    end_dt = datetime(
                        start_dt.year,
                        start_dt.month,
                        start_dt.day,
                        int(m_tail.group(1)),
                        int(m_tail.group(2)),
                        int(m_tail.group(3) or 0),
                    )
                    return format_datetime_str(start_dt), format_datetime_str(end_dt)
                except ValueError:
                    pass
        if start_dt:
            return format_datetime_str(start_dt), ""

    # 3. 两个纯日期范围：2026-12-30 ~ 2027-01-05
    date_matches = list(_DATE_ONLY_RE.finditer(raw))
    if len(date_matches) >= 2:
        parts = _RANGE_SEP_RE.split(raw, maxsplit=1)
        if len(parts) == 2:
            start_dt = parse_datetime_str(date_matches[0].group(0), allow_date_only=True, end_of_day=False)
            end_dt = parse_datetime_str(date_matches[1].group(0), allow_date_only=True, end_of_day=True)
            if start_dt and end_dt:
                return format_datetime_str(start_dt), format_datetime_str(end_dt)

    # 4. 单个纯日期 -> 保守返回空
    return "", ""


def parse_hm_str(text: str) -> Optional[tuple[int, int]]:
    """解析 HH:MM（允许可选 :SS），返回 (hour, minute)。"""
    m = _HM_RE.match(str(text or ""))
    if not m:
        return None
    h = int(m.group(1))
    mi = int(m.group(2))
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return (h, mi)


def is_within_daily_window(
    now: datetime,
    start_hm: str,
    end_hm: str,
) -> tuple[bool, Optional[datetime]]:
    """判断 now 是否落在每日开放时段 [start_hm, end_hm) 内；若不在则返回下次开放时刻。

    支持普通时段（如 08:00~23:00）与跨零点时段（如 22:00~06:00）。
    若格式无效或起止相同，视为全天开放返回 (True, None)。
    """
    sp = parse_hm_str(start_hm)
    ep = parse_hm_str(end_hm)
    if sp is None or ep is None or sp == ep:
        return True, None

    s_min = sp[0] * 60 + sp[1]
    e_min = ep[0] * 60 + ep[1]
    cur_min = now.hour * 60 + now.minute

    today_open = now.replace(hour=sp[0], minute=sp[1], second=0, microsecond=0)
    if s_min < e_min:
        if s_min <= cur_min < e_min:
            return True, None
        next_open = today_open if cur_min < s_min else (today_open + timedelta(days=1))
        return False, next_open

    # 跨零点：如 22:00 ~ 06:00
    if cur_min >= s_min or cur_min < e_min:
        return True, None
    return False, today_open


def normalize_term_code(term: str) -> str:
    """将教务轮次中的中文/混合学期名规范为强智 xnxqid（如 '2027年春季学期' -> '2026-2027-2'）。"""
    raw = str(term or "").strip()
    if not raw:
        return ""
    m_code = re.search(r"\b(\d{4}-\d{4}-[123])\b", raw)
    if m_code:
        return m_code.group(1)
    m_spring = re.search(r"(\d{4})\s*年?\s*春季学期", raw)
    if m_spring:
        y = int(m_spring.group(1))
        return f"{y - 1}-{y}-2"
    m_autumn = re.search(r"(\d{4})\s*年?\s*秋季学期", raw)
    if m_autumn:
        y = int(m_autumn.group(1))
        return f"{y}-{y + 1}-1"
    m_summer = re.search(r"(\d{4})\s*年?\s*(?:暑假|夏季学期)", raw)
    if m_summer:
        y = int(m_summer.group(1))
        return f"{y - 1}-{y}-3"
    return raw


@dataclass
class GrabTarget:
    """单条抢课目标配置。"""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:10])
    enabled: bool = True
    priority: int = 1
    course_type: str = "auto"
    public_category: int = 0
    keyword: str = ""
    course_code: str = ""
    course_name: str = ""
    lesson_id: str = ""
    teachers: list[str] = field(default_factory=list)
    exclude_teachers: list[str] = field(default_factory=list)
    weekdays: list[int] = field(default_factory=list)
    start_section: int = 0
    end_section: int = 0
    time_match_mode: str = "overlap"
    time_contains: str = ""
    time_excludes: str = ""
    department: str = ""
    group_tag: str = ""
    filter_full: bool = True
    filter_conflict: bool = True
    filter_restricted: bool = True
    type_locked: bool = False
    note: str = ""

    def effective_keyword(self) -> str:
        for val in (self.keyword, self.course_code, self.course_name):
            s = str(val or "").strip()
            if s:
                return s
        return ""

    def has_query_criteria(self) -> bool:
        return bool(self.effective_keyword() or str(self.department or "").strip())

    def display_course(self) -> str:
        code = str(self.course_code or "").strip()
        name = str(self.course_name or "").strip()
        kw = str(self.keyword or "").strip()
        dept = str(self.department or "").strip()
        if code and name:
            return f"{name} ({code})"
        if name:
            return name
        if code:
            return code
        if kw:
            return f"关键词：{kw}"
        if self.lesson_id:
            return f"教学班：{self.lesson_id}"
        if self.course_type == "public":
            pcat = int(self.public_category or 0)
            cat_label = PUBLIC_CATEGORY_LABELS.get(pcat, "全部通选类别")
            if pcat > 0 and dept:
                return f"公选课（{cat_label} · {dept}）"
            if pcat > 0:
                return f"公选课（{cat_label}）"
            if dept:
                return f"公选课（{dept}）"
            return f"公选课（{cat_label}）"
        if dept:
            return f"开课单位：{dept}"
        return "(未命名目标)"

    def display_time(self) -> str:
        parts: list[str] = []
        if self.weekdays:
            parts.append("/".join(WEEKDAY_LABELS[w] for w in sorted(set(self.weekdays)) if w in WEEKDAY_LABELS))
        s = int(self.start_section or 0)
        e = int(self.end_section or 0)
        if s > 0 and e > 0:
            parts.append(f"{s}-{e}节")
        elif s > 0:
            parts.append(f"{s}节起")
        elif e > 0:
            parts.append(f"至{e}节")
        if self.time_contains.strip():
            parts.append(f"含「{self.time_contains.strip()}」")
        if self.time_excludes.strip():
            parts.append(f"不含「{self.time_excludes.strip()}」")
        if not parts:
            return "不限时间"
        mode_tag = " [包含]" if (self.time_match_mode == "contained" and (self.weekdays or s or e)) else ""
        return " ".join(parts) + mode_tag

    def summary_text(self) -> str:
        t_label = COURSE_TYPE_LABELS.get(self.course_type, self.course_type)
        if self.course_type == "public" and self.public_category:
            t_label += f"·{PUBLIC_CATEGORY_LABELS.get(self.public_category, str(self.public_category))}"
        lock_prefix = "🔒 " if self.type_locked and self.course_type in CONCRETE_COURSE_TYPES else ""
        parts = [f"[{lock_prefix}{t_label}] {self.display_course()}"]
        if self.lesson_id.strip():
            parts.append(f"教学班:{self.lesson_id.strip()}")
        if self.teachers:
            parts.append(f"教师:{'/'.join(self.teachers)}")
        if self.exclude_teachers:
            parts.append(f"排除教师:{'/'.join(self.exclude_teachers)}")
        parts.append(f"时间:{self.display_time()}")
        if self.department.strip():
            parts.append(f"开课单位:{self.department.strip()}")
        if self.group_tag.strip():
            parts.append(f"互斥组:{self.group_tag.strip()}")
        flags = []
        if self.filter_full:
            flags.append("滤满")
        if self.filter_conflict:
            flags.append("滤冲突")
        if self.filter_restricted:
            flags.append("滤限选")
        if flags:
            parts.append("过滤:" + "/".join(flags))
        return " | ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": str(self.id or uuid.uuid4().hex[:10]),
            "enabled": bool(self.enabled),
            "priority": max(1, int(self.priority or 1)),
            "course_type": self.course_type if self.course_type in COURSE_TYPE_LABELS else "auto",
            "public_category": max(0, min(7, int(self.public_category or 0))),
            "keyword": str(self.keyword or "").strip(),
            "course_code": str(self.course_code or "").strip(),
            "course_name": str(self.course_name or "").strip(),
            "lesson_id": str(self.lesson_id or "").strip(),
            "teachers": split_list_tokens(self.teachers),
            "exclude_teachers": split_list_tokens(self.exclude_teachers),
            "weekdays": _norm_weekdays(self.weekdays),
            "start_section": max(0, min(13, int(self.start_section or 0))),
            "end_section": max(0, min(13, int(self.end_section or 0))),
            "time_match_mode": "contained" if self.time_match_mode == "contained" else "overlap",
            "time_contains": str(self.time_contains or "").strip(),
            "time_excludes": str(self.time_excludes or "").strip(),
            "department": str(self.department or "").strip(),
            "group_tag": str(self.group_tag or "").strip(),
            "filter_full": bool(self.filter_full),
            "filter_conflict": bool(self.filter_conflict),
            "filter_restricted": bool(self.filter_restricted),
            "type_locked": bool(self.type_locked) and (self.course_type in CONCRETE_COURSE_TYPES),
            "note": str(self.note or "").strip(),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], default_priority: int = 1) -> "GrabTarget":
        d = raw if isinstance(raw, dict) else {}
        ctype = str(d.get("course_type") or "auto").strip().lower()
        if ctype not in COURSE_TYPE_LABELS:
            ctype = "auto"
        tmode = str(d.get("time_match_mode") or "overlap").strip().lower()
        if tmode not in ("overlap", "contained"):
            tmode = "overlap"
        s_sec = max(0, min(13, _to_int(d.get("start_section"), 0)))
        e_sec = max(0, min(13, _to_int(d.get("end_section"), 0)))
        if s_sec > 0 and e_sec > 0 and s_sec > e_sec:
            s_sec, e_sec = e_sec, s_sec
        return cls(
            id=str(d.get("id") or "").strip() or uuid.uuid4().hex[:10],
            enabled=_to_bool(d.get("enabled"), True),
            priority=max(1, _to_int(d.get("priority"), default_priority)),
            course_type=ctype,
            public_category=max(0, min(7, _to_int(d.get("public_category"), 0))),
            keyword=str(d.get("keyword") or "").strip(),
            course_code=str(d.get("course_code") or "").strip(),
            course_name=str(d.get("course_name") or "").strip(),
            lesson_id=str(d.get("lesson_id") or "").strip(),
            teachers=split_list_tokens(d.get("teachers")),
            exclude_teachers=split_list_tokens(d.get("exclude_teachers")),
            weekdays=_norm_weekdays(d.get("weekdays")),
            start_section=s_sec,
            end_section=e_sec,
            time_match_mode=tmode,
            time_contains=str(d.get("time_contains") or "").strip(),
            time_excludes=str(d.get("time_excludes") or "").strip(),
            department=str(d.get("department") or "").strip(),
            group_tag=str(d.get("group_tag") or "").strip(),
            filter_full=_to_bool(d.get("filter_full"), True),
            filter_conflict=_to_bool(d.get("filter_conflict"), True),
            filter_restricted=_to_bool(d.get("filter_restricted"), True),
            type_locked=_to_bool(d.get("type_locked"), False) and (ctype in CONCRETE_COURSE_TYPES),
            note=str(d.get("note") or "").strip(),
        )


@dataclass
class GrabberSettings:
    """抢课插件全局运行策略与凭据设置。"""

    credential_source: str = "shared"
    custom_username: str = ""
    custom_password_b64: str = ""
    dry_run: bool = True
    rate_limit_mode: str = "adaptive"
    min_request_interval_sec: float = 1.5
    poll_cycle_interval_sec: float = 3.0
    round_wait_interval_sec: float = 15.0
    rate_limit_cooldown_sec: float = 30.0
    keepalive_interval_sec: float = 180.0
    round_keyword: str = ""
    pause_parent_jw_poll: bool = True
    notify_on_success: bool = True
    auto_skip_already_selected: bool = True
    auto_fallback_course_type: bool = True
    schedule_enabled: bool = False
    schedule_start: str = ""
    schedule_end: str = ""
    pre_login_sec: int = 90
    auto_follow_round_time: bool = True
    daily_window_enabled: bool = False
    daily_window_start: str = "08:00"
    daily_window_end: str = "23:00"

    def to_dict(self) -> dict[str, Any]:
        src = self.credential_source if self.credential_source in CRED_SOURCE_LABELS else "shared"
        rl_mode = self.rate_limit_mode if self.rate_limit_mode in RATE_LIMIT_MODE_LABELS else "adaptive"
        return {
            "credential_source": src,
            "custom_username": str(self.custom_username or "").strip(),
            "custom_password_b64": str(self.custom_password_b64 or "").strip(),
            "dry_run": bool(self.dry_run),
            "rate_limit_mode": rl_mode,
            "min_request_interval_sec": max(0.3, round(_to_float(self.min_request_interval_sec, 1.5), 2)),
            "poll_cycle_interval_sec": max(0.5, round(_to_float(self.poll_cycle_interval_sec, 3.0), 2)),
            "round_wait_interval_sec": max(2.0, round(_to_float(self.round_wait_interval_sec, 15.0), 2)),
            "rate_limit_cooldown_sec": max(5.0, round(_to_float(self.rate_limit_cooldown_sec, 30.0), 2)),
            "keepalive_interval_sec": max(0.0, round(_to_float(self.keepalive_interval_sec, 180.0), 1)),
            "round_keyword": str(self.round_keyword or "").strip(),
            "pause_parent_jw_poll": bool(self.pause_parent_jw_poll),
            "notify_on_success": bool(self.notify_on_success),
            "auto_skip_already_selected": bool(self.auto_skip_already_selected),
            "auto_fallback_course_type": bool(self.auto_fallback_course_type),
            "schedule_enabled": bool(self.schedule_enabled),
            "schedule_start": str(self.schedule_start or "").strip(),
            "schedule_end": str(self.schedule_end or "").strip(),
            "pre_login_sec": max(15, min(600, _to_int(self.pre_login_sec, 90))),
            "auto_follow_round_time": bool(self.auto_follow_round_time),
            "daily_window_enabled": bool(self.daily_window_enabled),
            "daily_window_start": str(self.daily_window_start or "08:00").strip() or "08:00",
            "daily_window_end": str(self.daily_window_end or "23:00").strip() or "23:00",
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "GrabberSettings":
        d = raw if isinstance(raw, dict) else {}
        src = str(d.get("credential_source") or "shared").strip().lower()
        if src not in CRED_SOURCE_LABELS:
            src = "shared"
        rl_mode = str(d.get("rate_limit_mode") or "adaptive").strip().lower()
        if rl_mode not in RATE_LIMIT_MODE_LABELS:
            rl_mode = "adaptive"
        return cls(
            credential_source=src,
            custom_username=str(d.get("custom_username") or "").strip(),
            custom_password_b64=str(d.get("custom_password_b64") or "").strip(),
            dry_run=_to_bool(d.get("dry_run"), True),
            rate_limit_mode=rl_mode,
            min_request_interval_sec=max(0.3, _to_float(d.get("min_request_interval_sec"), 1.5)),
            poll_cycle_interval_sec=max(0.5, _to_float(d.get("poll_cycle_interval_sec"), 3.0)),
            round_wait_interval_sec=max(2.0, _to_float(d.get("round_wait_interval_sec"), 15.0)),
            rate_limit_cooldown_sec=max(5.0, _to_float(d.get("rate_limit_cooldown_sec"), 30.0)),
            keepalive_interval_sec=max(0.0, _to_float(d.get("keepalive_interval_sec"), 180.0)),
            round_keyword=str(d.get("round_keyword") or "").strip(),
            pause_parent_jw_poll=_to_bool(d.get("pause_parent_jw_poll"), True),
            notify_on_success=_to_bool(d.get("notify_on_success"), True),
            auto_skip_already_selected=_to_bool(d.get("auto_skip_already_selected"), True),
            auto_fallback_course_type=_to_bool(d.get("auto_fallback_course_type"), True),
            schedule_enabled=_to_bool(d.get("schedule_enabled"), False),
            schedule_start=str(d.get("schedule_start") or "").strip(),
            schedule_end=str(d.get("schedule_end") or "").strip(),
            pre_login_sec=max(15, min(600, _to_int(d.get("pre_login_sec"), 90))),
            auto_follow_round_time=_to_bool(d.get("auto_follow_round_time"), True),
            daily_window_enabled=_to_bool(d.get("daily_window_enabled"), False),
            daily_window_start=str(d.get("daily_window_start") or "08:00").strip() or "08:00",
            daily_window_end=str(d.get("daily_window_end") or "23:00").strip() or "23:00",
        )


@dataclass
class RoundInfo:
    """选课轮次信息。"""

    term: str = ""
    name: str = ""
    time_range: str = ""
    round_type: str = "1"
    xkid: str = ""
    start_time: str = ""
    end_time: str = ""
    op_text: str = ""

    def start_dt(self) -> Optional[datetime]:
        return parse_datetime_str(self.start_time)

    def end_dt(self) -> Optional[datetime]:
        return parse_datetime_str(self.end_time)

    def time_status(self, now: Optional[datetime] = None) -> str:
        cur = now if now is not None else datetime.now()
        edt = self.end_dt()
        sdt = self.start_dt()
        op = str(self.op_text or "")
        if (edt is not None and cur > edt) or ("已结束" in op):
            return "ended"
        if (sdt is not None and cur < sdt) or ("未开始" in op) or ("未开放" in op):
            return "not_started"
        if self.round_type == "0":
            return "preview"
        if self.round_type == "1" and str(self.xkid or "").strip():
            return "open"
        return "unavailable"

    def status_label(self, now: Optional[datetime] = None) -> str:
        return {
            "ended": "已结束",
            "not_started": "未开始",
            "preview": "预选预览",
            "open": "开放中",
            "unavailable": "暂不可进入",
        }.get(self.time_status(now), "暂不可进入")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CourseCandidate:
    """强智选课接口返回的单个教学班候选对象。"""

    lesson_id: str = ""
    enroll_id: str = ""
    code: str = ""
    name: str = ""
    group_name: str = ""
    credit: str = ""
    teacher: str = ""
    time_text: str = ""
    raw_time: str = ""
    location: str = ""
    campus: str = ""
    enrolled: str = ""
    remaining: str = ""
    teach_mode: str = ""
    conflict_note: str = ""
    operation: str = ""
    course_type: str = "inplan"
    remaining_int: int | None = None
    cfbs: str = ""
    xkzt: str = ""
    public_category: int = 0
    public_category_name: str = ""
    department: str = ""
    department_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SelectedCourseRecord:
    """当轮已选课程明细记录（解析自 comeXkjglb）。"""

    code: str = ""
    name: str = ""
    credit: str = ""
    attr: str = ""
    teacher: str = ""
    time_text: str = ""
    raw_time: str = ""
    location: str = ""
    campus: str = ""
    select_type: str = ""
    status: str = ""
    lesson_id: str = ""
    record_id: str = ""  # jx0501id，用于 xstkOper(jx0404id, jx0501id)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class GrabberConfigStore:
    """线程安全的 TOML 原子配置存储（[settings] + [[targets]]）。"""

    def __init__(self, cfg_path: Path):
        self.cfg_path = Path(cfg_path)
        self._lock = threading.RLock()

    def _atomic_write(self, text: str):
        self.cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cfg_path.with_suffix(f"{self.cfg_path.suffix}.tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.cfg_path)
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            raise

    def load(self) -> tuple[GrabberSettings, list[GrabTarget]]:
        with self._lock:
            if not self.cfg_path.exists():
                settings = GrabberSettings()
                targets: list[GrabTarget] = []
                try:
                    self._write_unlocked(settings, targets)
                except Exception:
                    pass
                return settings, targets
            try:
                doc = tomlkit.parse(self.cfg_path.read_text(encoding="utf-8"))
                raw = doc.unwrap() if hasattr(doc, "unwrap") else dict(doc)
            except Exception:
                return GrabberSettings(), []

            settings = GrabberSettings.from_dict(raw.get("settings") or {})
            raw_targets = raw.get("targets") or []
            targets = []
            if isinstance(raw_targets, list):
                for idx, item in enumerate(raw_targets, start=1):
                    if isinstance(item, dict):
                        targets.append(GrabTarget.from_dict(item, default_priority=idx))
            targets.sort(key=lambda t: t.priority)
            for idx, t in enumerate(targets, start=1):
                t.priority = idx
            return settings, targets

    def _write_unlocked(self, settings: GrabberSettings, targets: list[GrabTarget]):
        doc = tomlkit.document()
        s_tbl = tomlkit.table()
        for k, v in settings.to_dict().items():
            s_tbl[k] = v
        doc["settings"] = s_tbl

        aot = tomlkit.aot()
        for idx, t in enumerate(targets, start=1):
            t_dict = t.to_dict()
            t_dict["priority"] = idx
            tbl = tomlkit.table()
            for k, v in t_dict.items():
                tbl[k] = v
            aot.append(tbl)
        doc["targets"] = aot
        self._atomic_write(tomlkit.dumps(doc))

    def save_all(self, settings: GrabberSettings, targets: list[GrabTarget]) -> tuple[bool, str]:
        with self._lock:
            try:
                self._write_unlocked(settings, targets)
                return True, ""
            except Exception as e:
                return False, str(e)

    def save_settings(self, settings: GrabberSettings) -> tuple[bool, str]:
        with self._lock:
            _cur_s, cur_t = self.load()
            return self.save_all(settings, cur_t)

    def save_targets(self, targets: list[GrabTarget]) -> tuple[bool, str]:
        with self._lock:
            cur_s, _cur_t = self.load()
            return self.save_all(cur_s, targets)
