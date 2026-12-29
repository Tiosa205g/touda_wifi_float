"""汕头大学强智教务系统（https://jw.stu.edu.cn/jsxsd/）纯 Python 客户端、解析器、缓存、GPA 与日历导出。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Iterable, Optional
from urllib.parse import urljoin

from bs4 import BeautifulSoup
import requests
import urllib3

from src.network_mode import install_sso_bypass_adapter
from src.touda import get_vpn_url
from . import PLUGIN_CFG as _DEFAULT_PLUGIN_CFG, PLUGIN_PATH, config_store

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _norm_timeout(timeout, *, connect_cap: float = 5.0) -> tuple[float, float]:
    """将单值 timeout 规范为 (connect_timeout, read_timeout)，避免断网/黑洞下双倍等待。"""
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return (float(timeout[0]), float(timeout[1]))
    val = float(timeout)
    return (min(val, connect_cap), val)

# 允许测试通过 patch jw_client.PLUGIN_CFG 隔离配置
PLUGIN_CFG: Path = _DEFAULT_PLUGIN_CFG

JW_BASE_URL = "https://jw.stu.edu.cn"
JW_CAS_LOGIN_URL = "https://sso.stu.edu.cn/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F"
JW_HOME_URL = f"{JW_BASE_URL}/jsxsd/framework/xsMainV.htmlx"
JW_DASHBOARD_URL = f"{JW_BASE_URL}/jsxsd/framework/xsMainV_new.htmlx?t1=1"
JW_DASHBOARD_KB_URL = f"{JW_BASE_URL}/jsxsd/framework/mainV_index_loadkb.htmlx"
JW_TIMETABLE_URL = f"{JW_BASE_URL}/jsxsd/xskb/xskb_list.do"
JW_LAB_TIMETABLE_URL = f"{JW_BASE_URL}/jsxsd/syjx/toXskb.do"
JW_CHANGES_PAGE_URL = f"{JW_BASE_URL}/jsxsd/xskb/xskb_ttkmx.do"
JW_CHANGES_LIST_URL = f"{JW_BASE_URL}/jsxsd/xskb/loadTtkMxList"
JW_CALENDAR_URL = f"{JW_BASE_URL}/jsxsd/jxzl/jxzl_query"
JW_GRADES_QUERY_URL = f"{JW_BASE_URL}/jsxsd/kscj/cjcx_query"
JW_GRADES_LIST_URL = f"{JW_BASE_URL}/jsxsd/kscj/cjcx_list_v2"
JW_LEVEL_EXAMS_URL = f"{JW_BASE_URL}/jsxsd/kscj/djkscj_list"
JW_EXAMS_QUERY_URL = f"{JW_BASE_URL}/jsxsd/xsks/xsksap_query"
JW_EXAMS_LIST_URL = f"{JW_BASE_URL}/jsxsd/xsks/xsksap_list"
JW_INCLASS_EXAMS_QUERY_URL = f"{JW_BASE_URL}/jsxsd/xsks/xsstk_query"
JW_INCLASS_EXAMS_LIST_URL = f"{JW_BASE_URL}/jsxsd/xsks/xsstk_list"
JW_PROGRESS_URL = f"{JW_BASE_URL}/jsxsd/pyfa/topyfajd"
JW_AUDIT_INDEX_URL = f"{JW_BASE_URL}/jsxsd/xxwcqk/xxwcqk_idxOntx.do"
JW_AUDIT_LIST_URL = f"{JW_BASE_URL}/jsxsd/xxwcqk/xxwcqkOnkctx.do"
JW_PLAN_URL = f"{JW_BASE_URL}/jsxsd/pyfa/pyfa_query"
JW_SELECTED_COURSES_QUERY_URL = f"{JW_BASE_URL}/jsxsd/xkgl/xsxkjgcx"
JW_SELECTED_COURSES_LIST_URL = f"{JW_BASE_URL}/jsxsd/xkgl/loadXsxkjgList"
JW_COURSE_CATALOG_URL = f"{JW_BASE_URL}/jsxsd/view/project/stdx/kcml/kcxx_list.jsp"
JW_COURSE_DETAIL_URL = f"{JW_BASE_URL}/jsxsd/jsxx/stdxkcxx_view"
JW_COURSE_SYLLABUS_LIST_URL = f"{JW_BASE_URL}/jsxsd/view/project/stdx/kcml/kcxx_jxdgList.htmlx"
JW_COURSE_SYLLABUS_DOWNLOAD_URL = f"{JW_BASE_URL}/jsxsd/jsxx/jxdgFjxz"

JW_WEB_SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("教务系统首页", JW_HOME_URL),
    ("课程信息查询", JW_COURSE_CATALOG_URL),
    ("学生选课中心", f"{JW_BASE_URL}/jsxsd/xsxk/xklc_list"),
    ("学生教学评价", f"{JW_BASE_URL}/jsxsd/xspj/xspj_find.do"),
    ("补考报名", f"{JW_BASE_URL}/jsxsd/kscj/bkbm_query"),
    ("重修报名选课", f"{JW_BASE_URL}/jsxsd/kscj/cxbmxk_query"),
)

# 汕头大学官方课堂作息时间表（强智系统 01-13 小节）
STU_PERIOD_TIMES: dict[int, tuple[str, str]] = {
    1: ("08:00", "08:45"),
    2: ("08:55", "09:40"),
    3: ("10:00", "10:45"),
    4: ("10:55", "11:40"),
    5: ("11:50", "12:35"),
    6: ("14:00", "14:45"),
    7: ("14:55", "15:40"),
    8: ("16:00", "16:45"),
    9: ("16:55", "17:40"),
    10: ("17:50", "18:35"),
    11: ("19:20", "20:05"),
    12: ("20:15", "21:00"),
    13: ("21:10", "21:55"),
}

BIG_PERIOD_META: tuple[dict[str, Any], ...] = (
    {"index": 0, "name": "第一大节", "sections": (1, 2), "label": "08:00-09:40"},
    {"index": 1, "name": "第二大节", "sections": (3, 4, 5), "label": "10:00-12:35"},
    {"index": 2, "name": "第三大节", "sections": (6, 7), "label": "14:00-15:40"},
    {"index": 3, "name": "第四大节", "sections": (8, 9, 10), "label": "16:00-18:35"},
    {"index": 4, "name": "第五大节", "sections": (11, 12, 13), "label": "19:20-21:55"},
)

WEEKDAY_NAMES: tuple[str, ...] = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")

VALID_POLL_MINUTES: tuple[int, ...] = (0, 15, 30, 60)
DEFAULT_TIME_MODE_ID = "C3481BBB0FE2475787AF8AD9244760C7"
_LOG_MAX_LEN = 40

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class JwSystemError(Exception):
    """教务系统登录、网络或解析异常。"""


# =========================================================================
# 通用工具、配置与隐私安全通知日志
# =========================================================================

def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()


def _safe_float(val: Any, default: float | None = 0.0) -> float | None:
    if val is None:
        return default
    s = _clean_text(val)
    if not s or s in ("--", "-", "?", "？"):
        return default
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return default
    try:
        return float(m.group(0))
    except ValueError:
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    fv = _safe_float(val, None)
    if fv is None:
        return default
    return int(round(fv))


def _norm_user(account: str) -> str:
    raw = str(account or "").strip().lower()
    if "@stu.edu.cn" in raw:
        raw = raw.split("@stu.edu.cn", 1)[0]
    return raw


def _account_hash(account: str) -> str:
    norm = _norm_user(account) or "anonymous"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]


def _resolve_cfg_path(cfg_path: Path | None = None) -> Path:
    return Path(cfg_path) if cfg_path is not None else PLUGIN_CFG


def _get_poll_minutes(cfg_path: Path | None = None) -> int:
    try:
        val = int(config_store.get_cfg("jw", "poll_minutes", 0, cfg_path=_resolve_cfg_path(cfg_path)) or 0)
        return val if val in VALID_POLL_MINUTES else 0
    except Exception:
        return 0


def _set_poll_minutes(minutes: int, cfg_path: Path | None = None):
    val = int(minutes) if int(minutes) in VALID_POLL_MINUTES else 0
    config_store.set_cfg("jw", "poll_minutes", val, cfg_path=_resolve_cfg_path(cfg_path))


def _get_privacy_hidden(cfg_path: Path | None = None) -> bool:
    try:
        return bool(config_store.get_cfg("jw", "privacy_hidden", False, cfg_path=_resolve_cfg_path(cfg_path)))
    except Exception:
        return False


def _set_privacy_hidden(hidden: bool, cfg_path: Path | None = None):
    config_store.set_cfg("jw", "privacy_hidden", bool(hidden), cfg_path=_resolve_cfg_path(cfg_path), fsync=False)


def _get_grade_baseline(account: str, cfg_path: Path | None = None) -> tuple[bool, set[str]]:
    path = _resolve_cfg_path(cfg_path)
    h = _account_hash(account)
    inited = bool(config_store.get_cfg("jw", f"grade_init_{h}", False, cfg_path=path))
    keys = config_store.load_json_list("jw", f"grade_keys_{h}", cfg_path=path)
    return inited, {str(k) for k in keys if str(k).strip()}


def _save_grade_baseline(account: str, keys: Iterable[str], cfg_path: Path | None = None):
    path = _resolve_cfg_path(cfg_path)
    h = _account_hash(account)
    clean_keys = sorted({str(k) for k in keys if str(k).strip()})
    config_store.set_cfg_many(
        {
            "jw": {
                f"grade_init_{h}": True,
                f"grade_keys_{h}": json.dumps(clean_keys, ensure_ascii=False),
            }
        },
        cfg_path=path,
        fsync=False,
    )


def diff_new_grades(
    account: str,
    rows: list[dict[str, Any]],
    cfg_path: Path | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """比对当前成绩表与已持久化基线；首次调用仅静默建基线，不触发提醒。

    Returns:
        (initialized_before, new_rows)
    """
    valid_rows = [r for r in (rows or []) if str(r.get("key") or "").strip()]
    cur_keys = {str(r["key"]) for r in valid_rows}
    inited, known_keys = _get_grade_baseline(account, cfg_path=cfg_path)
    if not inited:
        _save_grade_baseline(account, cur_keys, cfg_path=cfg_path)
        return False, []
    new_rows = [r for r in valid_rows if str(r["key"]) not in known_keys]
    if new_rows:
        _save_grade_baseline(account, known_keys | cur_keys, cfg_path=cfg_path)
    return True, new_rows


def _load_notify_log(cfg_path: Path | None = None) -> list[dict]:
    items = config_store.load_json_list("notify", "jw_log_json", cfg_path=_resolve_cfg_path(cfg_path))
    return [it for it in items if isinstance(it, dict)]


def _append_notify_log(entries: list[dict], cfg_path: Path | None = None):
    if not entries:
        return
    path = _resolve_cfg_path(cfg_path)
    cur = _load_notify_log(cfg_path=path)
    # 严禁将具体分数/绩点字段写入通知日志
    sanitized = []
    for it in entries:
        sanitized.append({
            "time": str(it.get("time") or time.strftime("%Y-%m-%d %H:%M:%S")),
            "title": str(it.get("title") or "新出课程成绩"),
            "sub": str(it.get("sub") or ""),
            "count": int(it.get("count") or 0),
        })
    cur.extend(sanitized)
    config_store.save_json_list("notify", "jw_log_json", cur, max_len=_LOG_MAX_LEN, cfg_path=path, fsync=False)


# =========================================================================
# 按账号哈希隔离的离线 JSON 快照存储
# =========================================================================

def _file_stat_sig(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


class JwSnapshotStore:
    """将教务系统只读快照原子持久化到 config/stu_assistant_cache/jw/<hash>/。

    采用内存缓存 + 分离 I/O 锁 + 合并式后台写入线程，避免主线程与后台课程库同步互锁阻塞。
    """

    def __init__(self, api=None, base_dir: Path | None = None):
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        else:
            cfg_dir = getattr(api, "CFG_DIR", "") if api is not None else ""
            if isinstance(cfg_dir, (str, Path)) and str(cfg_dir).strip():
                self.base_dir = Path(cfg_dir) / "stu_assistant_cache" / "jw"
            else:
                self.base_dir = PLUGIN_PATH / ".cache" / "jw"
        self._mem_lock = threading.RLock()
        self._snap_io_lock = threading.Lock()
        self._catalog_io_lock = threading.Lock()
        self._catalog_merge_lock = threading.Lock()
        self._lock = self._snap_io_lock  # 兼容旧引用

        self._snap_cache: dict[tuple[str, str], tuple[Optional[tuple[int, int]], dict[str, Any]]] = {}
        self._snap_tokens: dict[tuple[str, str], int] = {}
        self._catalog_cache: Optional[tuple[Optional[tuple[int, int]], dict[str, Any]]] = None
        self._catalog_ver: int = 0
        self._catalog_indices_cache: Optional[tuple[int, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]] = None

        self._write_seq = 0
        self._writer_cond = threading.Condition(self._mem_lock)
        self._pending_snaps: dict[tuple[str, str], tuple[Path, dict[str, Any], int]] = {}
        self._pending_catalog: Optional[tuple[dict[str, Any], int]] = None
        self._writer_thread: Optional[threading.Thread] = None
        self._writer_busy = False

    def _ensure_writer_started(self):
        with self._writer_cond:
            t = self._writer_thread
            if t is not None and t.is_alive():
                return
            t = threading.Thread(target=self._writer_loop, name="jw_snapshot_writer", daemon=True)
            self._writer_thread = t
            t.start()

    def _writer_loop(self):
        while True:
            with self._writer_cond:
                while not self._pending_snaps and self._pending_catalog is None:
                    self._writer_busy = False
                    self._writer_cond.notify_all()
                    if not self._writer_cond.wait(timeout=5.0):
                        if not self._pending_snaps and self._pending_catalog is None:
                            self._writer_thread = None
                            return
                self._writer_busy = True
                snaps_batch = list(self._pending_snaps.items())
                self._pending_snaps.clear()
                cat_job = self._pending_catalog
                self._pending_catalog = None

            for ck, (target, data, tok) in snaps_batch:
                sig = self._write_json_atomic(target, data, self._snap_io_lock)
                if sig is not None:
                    with self._mem_lock:
                        if self._snap_tokens.get(ck) == tok:
                            cur = self._snap_cache.get(ck)
                            if cur is not None:
                                self._snap_cache[ck] = (sig, cur[1])

            if cat_job is not None:
                payload, ver = cat_job
                sig = self._write_json_atomic(self._catalog_path(), payload, self._catalog_io_lock)
                if sig is not None:
                    with self._mem_lock:
                        if self._catalog_ver == ver and self._catalog_cache is not None:
                            self._catalog_cache = (sig, self._catalog_cache[1])

    @staticmethod
    def _write_json_atomic(target: Path, data: dict[str, Any], io_lock: threading.Lock) -> Optional[tuple[int, int]]:
        tmp = target.with_suffix(".json.tmp")
        with io_lock:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, target)
                return _file_stat_sig(target)
            except Exception:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:
                    pass
                return None

    def flush(self, timeout: float = 2.0) -> bool:
        """等待当前待落盘的异步快照写入全部完成（用于关闭/测试清理）。"""
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._writer_cond:
            while self._pending_snaps or self._pending_catalog is not None or self._writer_busy:
                if (self._pending_snaps or self._pending_catalog is not None) and (
                    self._writer_thread is None or not self._writer_thread.is_alive()
                ):
                    self._ensure_writer_started()
                remain = deadline - time.monotonic()
                if remain <= 0:
                    return False
                self._writer_cond.wait(timeout=remain)
            return True

    @staticmethod
    def _sanitize_key(key: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", str(key or "").strip()).strip("_")
        return cleaned or "snapshot"

    def _account_dir(self, account: str) -> Path:
        return self.base_dir / _account_hash(account)

    def _file_path(self, account: str, key: str) -> Path:
        return self._account_dir(account) / f"{self._sanitize_key(key)}.json"

    def _cache_key(self, account: str, key: str) -> tuple[str, str]:
        return (_account_hash(account), self._sanitize_key(key))

    def save(self, account: str, key: str, payload: dict[str, Any], *, async_write: bool = False) -> bool:
        if not account or not isinstance(payload, dict):
            return False
        data = dict(payload)
        data["account"] = _norm_user(account)
        data.setdefault("cached_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        target = self._file_path(account, key)
        ck = self._cache_key(account, key)

        if async_write:
            with self._writer_cond:
                self._write_seq += 1
                tok = self._write_seq
                self._snap_tokens[ck] = tok
                self._snap_cache[ck] = (None, data)
                self._pending_snaps[ck] = (target, data, tok)
                self._ensure_writer_started()
                self._writer_cond.notify_all()
            return True

        with self._mem_lock:
            self._write_seq += 1
            tok = self._write_seq
            self._snap_tokens[ck] = tok
            self._pending_snaps.pop(ck, None)
        sig = self._write_json_atomic(target, data, self._snap_io_lock)
        if sig is None:
            return False
        with self._mem_lock:
            if self._snap_tokens.get(ck) == tok:
                self._snap_cache[ck] = (sig, data)
        return True

    def load(self, account: str, key: str) -> Optional[dict[str, Any]]:
        if not account:
            return None
        target = self._file_path(account, key)
        ck = self._cache_key(account, key)
        norm_acc = _norm_user(account)

        with self._mem_lock:
            entry = self._snap_cache.get(ck)
            cur_tok = self._snap_tokens.get(ck, 0)
        if entry is not None:
            sig, cached_data = entry
            if sig is None or _file_stat_sig(target) == sig:
                acct_tag = str(cached_data.get("account") or "").strip()
                if acct_tag and _norm_user(acct_tag) != norm_acc:
                    return None
                return dict(cached_data)

        with self._snap_io_lock:
            if not target.is_file():
                with self._mem_lock:
                    if self._snap_tokens.get(ck, 0) == cur_tok and ck in self._snap_cache:
                        if self._snap_cache[ck][0] is not None:
                            self._snap_cache.pop(ck, None)
                return None
            sig_disk = _file_stat_sig(target)
            try:
                raw = json.loads(target.read_text(encoding="utf-8"))
            except Exception:
                return None
        if not isinstance(raw, dict):
            return None
        acct_tag = str(raw.get("account") or "").strip()
        if acct_tag and _norm_user(acct_tag) != norm_acc:
            return None
        with self._mem_lock:
            if self._snap_tokens.get(ck, 0) == cur_tok:
                self._snap_cache[ck] = (sig_disk, raw)
        return dict(raw)

    def list_keys(self, account: str) -> list[str]:
        if not account:
            return []
        acc_dir = self._account_dir(account)
        with self._snap_io_lock:
            disk_keys = (
                {p.stem for p in acc_dir.glob("*.json") if p.is_file()}
                if acc_dir.is_dir()
                else set()
            )
        acct_h = _account_hash(account)
        with self._mem_lock:
            mem_keys = {k for (h, k) in self._pending_snaps.keys() if h == acct_h}
        return sorted(disk_keys | mem_keys)

    def clear_account(self, account: str) -> int:
        if not account:
            return 0
        acct_h = _account_hash(account)
        with self._mem_lock:
            for ck in [k for k in self._snap_cache if k[0] == acct_h]:
                self._snap_cache.pop(ck, None)
                self._write_seq += 1
                self._snap_tokens[ck] = self._write_seq
            for ck in [k for k in self._pending_snaps if k[0] == acct_h]:
                self._pending_snaps.pop(ck, None)
        acc_dir = self._account_dir(account)
        removed = 0
        with self._snap_io_lock:
            if not acc_dir.is_dir():
                return 0
            for p in list(acc_dir.glob("*.json*")):
                try:
                    p.unlink()
                    if p.suffix == ".json":
                        removed += 1
                except Exception:
                    pass
            try:
                acc_dir.rmdir()
            except Exception:
                pass
        return removed

    @staticmethod
    def _empty_course_catalog() -> dict[str, Any]:
        return {
            "courses": {},
            "sync_state": {
                "next_page": 1,
                "total_pages": 0,
                "total_count": 0,
                "complete": False,
                "updated_at": "",
            },
            "updated_at": "",
        }

    def _catalog_path(self) -> Path:
        return self.base_dir / "course_catalog.json"

    def has_cached_catalog(self) -> bool:
        with self._mem_lock:
            return self._catalog_cache is not None

    def catalog_file_size(self) -> int:
        try:
            target = self._catalog_path()
            return int(target.stat().st_size) if target.is_file() else 0
        except OSError:
            return 0

    @staticmethod
    def _catalog_view(data: dict[str, Any]) -> dict[str, Any]:
        return {
            "courses": data["courses"],
            "sync_state": dict(data["sync_state"]),
            "updated_at": data["updated_at"],
        }

    @staticmethod
    def _normalize_catalog_raw(raw: Any) -> dict[str, Any]:
        default = JwSnapshotStore._empty_course_catalog()
        if not isinstance(raw, dict):
            return default
        courses_raw = raw.get("courses")
        courses: dict[str, dict[str, Any]] = {}
        if isinstance(courses_raw, dict):
            for k, v in courses_raw.items():
                ck = str(k or "").strip().upper()
                if ck and isinstance(v, dict):
                    courses[ck] = dict(v)
        ss_raw = raw.get("sync_state") if isinstance(raw.get("sync_state"), dict) else {}
        sync_state = {
            "next_page": max(1, _safe_int(ss_raw.get("next_page"), 1)),
            "total_pages": max(0, _safe_int(ss_raw.get("total_pages"), 0)),
            "total_count": max(0, _safe_int(ss_raw.get("total_count"), 0)),
            "complete": bool(ss_raw.get("complete", False)),
            "updated_at": str(ss_raw.get("updated_at") or ""),
        }
        return {
            "courses": courses,
            "sync_state": sync_state,
            "updated_at": str(raw.get("updated_at") or ""),
        }

    def _load_course_catalog_unlocked(self) -> tuple[Optional[tuple[int, int]], dict[str, Any]]:
        default = self._empty_course_catalog()
        target = self._catalog_path()
        if not target.is_file():
            return None, default
        sig = _file_stat_sig(target)
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return None, default
        return sig, self._normalize_catalog_raw(raw)

    def _ensure_catalog_loaded(self) -> tuple[dict[str, Any], int]:
        target = self._catalog_path()
        with self._mem_lock:
            entry = self._catalog_cache
            ver = self._catalog_ver
        if entry is not None:
            sig, cached = entry
            if sig is None or _file_stat_sig(target) == sig:
                return cached, ver

        with self._catalog_io_lock:
            with self._mem_lock:
                entry = self._catalog_cache
                ver = self._catalog_ver
            if entry is not None:
                sig, cached = entry
                if sig is None or _file_stat_sig(target) == sig:
                    return cached, ver
            sig_disk, loaded = self._load_course_catalog_unlocked()
            with self._mem_lock:
                if self._catalog_ver == ver:
                    self._catalog_ver += 1
                    new_ver = self._catalog_ver
                    self._catalog_cache = (sig_disk, loaded)
                    self._catalog_indices_cache = None
                    return loaded, new_ver
                cur_entry = self._catalog_cache
                if cur_entry is not None:
                    return cur_entry[1], self._catalog_ver
                self._catalog_ver += 1
                self._catalog_cache = (sig_disk, loaded)
                self._catalog_indices_cache = None
                return loaded, self._catalog_ver

    def _commit_catalog(
        self,
        data: dict[str, Any],
        *,
        new_indices: Optional[tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]] = None,
        async_write: bool = False,
    ) -> bool:
        if async_write:
            with self._writer_cond:
                self._catalog_ver += 1
                ver = self._catalog_ver
                self._catalog_cache = (None, data)
                self._catalog_indices_cache = (ver, new_indices[0], new_indices[1]) if new_indices is not None else None
                self._pending_catalog = (data, ver)
                self._ensure_writer_started()
                self._writer_cond.notify_all()
            return True

        with self._mem_lock:
            self._catalog_ver += 1
            ver = self._catalog_ver
            self._catalog_cache = (None, data)
            self._catalog_indices_cache = (ver, new_indices[0], new_indices[1]) if new_indices is not None else None
            self._pending_catalog = None
        sig = self._write_json_atomic(self._catalog_path(), data, self._catalog_io_lock)
        if sig is None:
            return False
        with self._mem_lock:
            if self._catalog_ver == ver and self._catalog_cache is not None:
                self._catalog_cache = (sig, self._catalog_cache[1])
        return True

    def load_course_catalog(self) -> dict[str, Any]:
        """读取跨账号共享的全校课程信息库（不受 clear_account 影响，命中内存零读盘）。"""
        data, _ver = self._ensure_catalog_loaded()
        return self._catalog_view(data)

    def get_catalog_indices(self) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """返回缓存的全校课程库索引 (cat_by_code, cat_by_name)，避免重复规范化 5,900+ 门课。"""
        data, ver = self._ensure_catalog_loaded()
        with self._mem_lock:
            cached = self._catalog_indices_cache
            if cached is not None and cached[0] == ver:
                return cached[1], cached[2]
        cat_by_code: dict[str, dict[str, Any]] = {}
        cat_by_name: dict[str, dict[str, Any]] = {}
        for k, row in (data.get("courses") or {}).items():
            if not isinstance(row, dict):
                continue
            code = str(row.get("code") or k or "").strip().upper()
            if code:
                cat_by_code[code] = row
            nname = normalize_course_name(str(row.get("name") or ""))
            if nname and nname not in cat_by_name:
                cat_by_name[nname] = row
        with self._mem_lock:
            if self._catalog_ver == ver:
                self._catalog_indices_cache = (ver, cat_by_code, cat_by_name)
        return cat_by_code, cat_by_name

    def save_course_catalog(self, payload: dict[str, Any], *, async_write: bool = False) -> bool:
        """原子保存跨账号共享的全校课程信息库。"""
        if not isinstance(payload, dict):
            return False
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        normalized = self._normalize_catalog_raw(payload)
        normalized["updated_at"] = str(payload.get("updated_at") or now_ts)
        return self._commit_catalog(normalized, new_indices=None, async_write=async_write)

    def merge_course_catalog_items(
        self,
        items: Iterable[dict[str, Any]],
        *,
        sync_state: Optional[dict[str, Any]] = None,
        async_write: bool = False,
    ) -> dict[str, Any]:
        """按课程编号（大写）增量合并课程目录记录，并保留已有 detail/syllabi。"""
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._catalog_merge_lock:
            base, base_ver = self._ensure_catalog_loaded()
            with self._mem_lock:
                prev_idx = self._catalog_indices_cache if (
                    self._catalog_indices_cache is not None and self._catalog_indices_cache[0] == base_ver
                ) else None
            courses = dict(base["courses"])
            ss = dict(base["sync_state"])
            new_by_code = dict(prev_idx[1]) if prev_idx is not None else None
            new_by_name = dict(prev_idx[2]) if prev_idx is not None else None

            for raw in items or ():
                if not isinstance(raw, dict):
                    continue
                code = str(raw.get("code") or "").strip().upper()
                if not code:
                    continue
                existing = dict(courses.get(code) or {})
                merged = dict(existing)
                for fk, fv in raw.items():
                    if fk in ("detail", "syllabi"):
                        continue
                    if fk == "code":
                        merged["code"] = code
                    elif fv is not None and (fv != "" or fk not in merged):
                        merged[fk] = fv
                # 保留已缓存的二级详情与教学大纲
                if existing.get("detail") and not raw.get("detail"):
                    merged["detail"] = existing["detail"]
                elif isinstance(raw.get("detail"), dict) and raw["detail"]:
                    merged["detail"] = dict(raw["detail"])
                if "syllabi" in existing and existing["syllabi"] is not None and raw.get("syllabi") is None:
                    merged["syllabi"] = existing["syllabi"]
                elif isinstance(raw.get("syllabi"), list):
                    merged["syllabi"] = list(raw["syllabi"])
                courses[code] = merged
                if new_by_code is not None and new_by_name is not None:
                    new_by_code[code] = merged
                    nname = normalize_course_name(str(merged.get("name") or ""))
                    if nname:
                        old_n = new_by_name.get(nname)
                        if old_n is None or str(old_n.get("code") or "").strip().upper() == code:
                            new_by_name[nname] = merged

            if isinstance(sync_state, dict):
                if "next_page" in sync_state:
                    ss["next_page"] = max(1, _safe_int(sync_state.get("next_page"), 1))
                if "total_pages" in sync_state:
                    ss["total_pages"] = max(0, _safe_int(sync_state.get("total_pages"), 0))
                if "total_count" in sync_state:
                    ss["total_count"] = max(0, _safe_int(sync_state.get("total_count"), 0))
                if "complete" in sync_state:
                    ss["complete"] = bool(sync_state.get("complete"))
                ss["updated_at"] = str(sync_state.get("updated_at") or now_ts)
            data = {
                "courses": courses,
                "sync_state": ss,
                "updated_at": now_ts,
            }
            new_indices = (new_by_code, new_by_name) if (new_by_code is not None and new_by_name is not None) else None
            self._commit_catalog(data, new_indices=new_indices, async_write=async_write)
            return self._catalog_view(data)

    def update_course_catalog_extra(
        self,
        code: str,
        *,
        detail: Optional[dict[str, Any]] = None,
        syllabi: Optional[list[dict[str, str]]] = None,
        async_write: bool = False,
    ) -> dict[str, Any]:
        """将单门课的查看详情（detail）或教学大纲（syllabi）合并写入共享课程库。"""
        ck = str(code or "").strip().upper()
        now_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._catalog_merge_lock:
            base, base_ver = self._ensure_catalog_loaded()
            if not ck:
                return self._catalog_view(base)
            with self._mem_lock:
                prev_idx = self._catalog_indices_cache if (
                    self._catalog_indices_cache is not None and self._catalog_indices_cache[0] == base_ver
                ) else None
            courses = dict(base["courses"])
            rec = dict(courses.get(ck) or {"code": ck})
            if isinstance(detail, dict):
                rec["detail"] = dict(detail)
            if syllabi is not None:
                rec["syllabi"] = [dict(s) for s in syllabi if isinstance(s, dict)]
            courses[ck] = rec
            data = {
                "courses": courses,
                "sync_state": dict(base["sync_state"]),
                "updated_at": now_ts,
            }
            new_indices = None
            if prev_idx is not None:
                new_by_code = dict(prev_idx[1])
                new_by_name = dict(prev_idx[2])
                new_by_code[ck] = rec
                nname = normalize_course_name(str(rec.get("name") or ""))
                if nname:
                    old_n = new_by_name.get(nname)
                    if old_n is None or str(old_n.get("code") or "").strip().upper() == ck:
                        new_by_name[nname] = rec
                new_indices = (new_by_code, new_by_name)
            self._commit_catalog(data, new_indices=new_indices, async_write=async_write)
            return self._catalog_view(data)


# =========================================================================
# 周次 / 节次解析工具
# =========================================================================

def parse_week_expr(expr: str) -> list[int]:
    """解析强智周次字符串（如 '3-18(周)'、'3-15,17-18(周)'、'1-16(单周)'、'2-16(双周)'、'16(周)'）。"""
    s = _clean_text(expr)
    if not s:
        return []
    # 去掉后面的 [03-04节] 等节次部分
    s = re.sub(r"\[[^\]]*节[^\]]*\]", "", s)
    s = s.replace("，", ",").replace("～", "-").replace("~", "-").replace("—", "-")
    global_odd = "单周" in s or "(单)" in s or "（单）" in s
    global_even = "双周" in s or "(双)" in s or "（双）" in s

    weeks: set[int] = set()
    for seg in s.split(","):
        seg_clean = seg.strip()
        if not seg_clean:
            continue
        odd = global_odd or ("单" in seg_clean)
        even = global_even or ("双" in seg_clean)
        m_range = re.search(r"(\d{1,2})\s*-\s*(\d{1,2})", seg_clean)
        if m_range:
            start_w, end_w = int(m_range.group(1)), int(m_range.group(2))
            if start_w > end_w:
                start_w, end_w = end_w, start_w
            for w in range(max(1, start_w), min(30, end_w) + 1):
                if odd and w % 2 == 0:
                    continue
                if even and w % 2 == 1:
                    continue
                weeks.add(w)
            continue
        for m_num in re.finditer(r"\d{1,2}", seg_clean):
            w = int(m_num.group(0))
            if 1 <= w <= 30:
                if odd and w % 2 == 0:
                    continue
                if even and w % 2 == 1:
                    continue
                weeks.add(w)
    return sorted(weeks)


def parse_section_expr(expr: str) -> list[int]:
    """解析节次字符串（如 '[03-04节]'、'[08-09-10节]'、'[01-02]节'、'3-4节'）。

    若仅含周次不含方括号或 '节'（如 '3-18(周)'），返回 [] 交由外层按所在大节回退。
    """
    s = _clean_text(expr)
    if not s:
        return []
    m_brk = re.search(r"\[([^\]]+)\]", s)
    if m_brk:
        part = m_brk.group(1)
    else:
        has_week = "周" in s
        # 剔除周次片段（如 '3-18(周)'、'3-15,17-18(单周)'、'3-10周'）
        stripped = re.sub(
            r"[\d,\s\-~～—]+(?:[（(][^）)]*周[）)]|单周|双周|周)",
            "",
            s,
        )
        if has_week and "节" not in stripped:
            return []
        part = stripped if stripped.strip() else s

    part = part.replace("节", "").replace("小", "").replace("～", "-").replace("~", "-")

    # 显式列表形式：08-09-10
    nums = [int(n) for n in re.findall(r"\d{1,2}", part) if 1 <= int(n) <= 15]
    if not nums:
        return []
    if len(nums) == 2 and "-" in part and nums[1] - nums[0] > 1:
        return list(range(nums[0], nums[1] + 1))
    if len(nums) >= 2 and "-" in part and len(re.findall(r"-", part)) == 1 and nums[0] < nums[1]:
        return list(range(nums[0], nums[1] + 1))
    return sorted(set(nums))


def sections_to_time_range(sections: Iterable[int]) -> tuple[str, str]:
    """将小节编号序列映射为 (start_hhmm, end_hhmm)。"""
    secs = sorted({int(x) for x in sections if int(x) in STU_PERIOD_TIMES})
    if not secs:
        return ("", "")
    return (STU_PERIOD_TIMES[secs[0]][0], STU_PERIOD_TIMES[secs[-1]][1])


def sections_to_big_period(sections: Iterable[int], fallback: int = 0) -> int:
    """将小节编号映射到五大节索引 0..4。"""
    secs = sorted({int(x) for x in sections if int(x) >= 1})
    if not secs:
        return max(0, min(4, int(fallback)))
    first = secs[0]
    for meta in BIG_PERIOD_META:
        if first in meta["sections"]:
            return int(meta["index"])
    return max(0, min(4, int(fallback)))


def _parse_select_options(soup: BeautifulSoup, select_id_or_name: str) -> tuple[list[tuple[str, str]], str]:
    sel = soup.find("select", id=select_id_or_name) or soup.find("select", attrs={"name": select_id_or_name})
    if sel is None:
        return [], ""
    opts: list[tuple[str, str]] = []
    selected_val = ""
    for opt in sel.find_all("option"):
        val = str(opt.get("value") if opt.get("value") is not None else "").strip()
        txt = _clean_text(opt.get_text(" ", strip=True))
        opts.append((val, txt))
        if opt.has_attr("selected"):
            selected_val = val
    if not selected_val and opts:
        for val, _txt in opts:
            if val:
                selected_val = val
                break
    return opts, selected_val


# =========================================================================
# HTML 解析器（严格对齐汕大强智 /jsxsd DOM）
# =========================================================================

def _split_course_fragments(div_tag) -> list[list[Any]]:
    """按强智 5 个以上连字符（常规 21 个 '-'）切分同一单元格内的多门课节点。"""
    chunks: list[list[Any]] = [[]]
    for child in div_tag.children:
        if isinstance(child, str):
            parts = re.split(r"-{5,}", child)
            for idx, part in enumerate(parts):
                if idx > 0:
                    chunks.append([])
                if part.strip():
                    chunks[-1].append(part)
        else:
            # 某些强智版本将分隔符放在 br/text 中
            chunks[-1].append(child)
    return [c for c in chunks if any(
        (not isinstance(n, str)) or n.strip() for n in c
    )]


def _parse_course_chunk(nodes: list[Any], *, weekday: int, big_period: int, kind: str = "theory") -> Optional[dict[str, Any]]:
    course_name = ""
    teacher = ""
    week_sec_raw = ""
    room = ""
    online_info = ""
    qr_url = ""
    class_group = ""
    extra_lines: list[str] = []

    for node in nodes:
        if isinstance(node, str):
            t = _clean_text(node)
            if t and t != "-" * len(t):
                extra_lines.append(t)
            continue
        name_tag = getattr(node, "name", "")
        if name_tag == "a":
            href = str(node.get("href") or "")
            if "ewmck" in href:
                qr_url = href
            continue
        if name_tag == "img":
            src = str(node.get("src") or "")
            if "ewmck" in src:
                qr_url = src
            continue
        if name_tag == "font":
            f_name = str(node.get("name") or "").strip().lower()
            title = _clean_text(node.get("title") or "")
            txt = _clean_text(node.get_text(" ", strip=True))
            if f_name == "wkxx":
                if txt:
                    online_info = (online_info + " " + txt).strip() if online_info else txt
                continue
            if f_name in ("jxlmc", "tzdbh"):
                continue
            if f_name == "ktmcstr":
                grp = re.sub(r"^班级\s*[:：]\s*", "", txt).strip()
                if grp:
                    class_group = grp
                continue
            if f_name == "bzstr":
                bz = re.sub(r"^备注\s*[:：]\s*", "", txt).strip()
                if bz:
                    extra_lines.append(bz)
                continue
            if f_name == "xsks":
                if txt:
                    extra_lines.append(txt)
                continue
            if not txt:
                continue
            if not title:
                if not course_name:
                    course_name = txt
                else:
                    extra_lines.append(txt)
            elif "教师" in title or "老师" in title:
                teacher = txt if not teacher else f"{teacher} / {txt}"
            elif "周次" in title or "节次" in title:
                week_sec_raw = txt
            elif "教室" in title or "地点" in title:
                room = txt
            elif "班级" in title:
                class_group = txt
            elif "网课" in title or "群" in title:
                online_info = (online_info + " " + txt).strip() if online_info else txt
            else:
                extra_lines.append(f"{title}: {txt}")
        elif hasattr(node, "find_all"):
            for sub in node.find_all(["a", "img"]):
                ref = str(sub.get("href") or sub.get("src") or "")
                if "ewmck" in ref and not qr_url:
                    qr_url = ref

    if not course_name:
        return None

    weeks = parse_week_expr(week_sec_raw)
    sections = parse_section_expr(week_sec_raw)
    start_t, end_t = sections_to_time_range(sections)
    if not sections and 0 <= big_period < len(BIG_PERIOD_META):
        sections = list(BIG_PERIOD_META[big_period]["sections"])
        start_t, end_t = sections_to_time_range(sections)
    bp = sections_to_big_period(sections, fallback=big_period)

    sec_label = ""
    if sections:
        sec_label = f"{'-'.join(f'{s:02d}' for s in sections)}节"

    return {
        "kind": kind,
        "course_name": course_name,
        "teacher": teacher,
        "week_sec_raw": week_sec_raw,
        "weeks": weeks,
        "sections": sections,
        "section_label": sec_label,
        "start_time": start_t,
        "end_time": end_t,
        "time_range": f"{start_t}-{end_t}" if (start_t and end_t) else "",
        "room": room,
        "online_info": online_info,
        "qr_url": qr_url,
        "class_group": class_group,
        "extra": " ".join(extra_lines).strip(),
        "weekday": int(weekday),
        "big_period": bp,
    }


def parse_timetable_page(html: str) -> dict[str, Any]:
    """解析 /jsxsd/xskb/xskb_list.do 学期理论课表页面。"""
    soup = BeautifulSoup(html or "", "lxml")
    terms, selected_term = _parse_select_options(soup, "xnxq01id")
    time_modes, selected_mode = _parse_select_options(soup, "kbjcmsid")
    week_opts, selected_week = _parse_select_options(soup, "zc")

    courses: list[dict[str, Any]] = []
    remarks: list[str] = []

    table = soup.find("table", id="timetable")
    if table is not None:
        rows = table.find_all("tr")
        data_row_idx = 0
        for tr in rows:
            th = tr.find("th")
            th_text = _clean_text(th.get_text(" ", strip=True)) if th else ""
            if "星期一" in _clean_text(tr.get_text(" ", strip=True)) and not tr.find("td"):
                continue
            if "备注" in th_text:
                td = tr.find("td")
                if td is not None:
                    raw_rem = _clean_text(td.get_text(" ", strip=True))
                    if raw_rem:
                        remarks.extend([seg.strip() for seg in re.split(r"[;；\n]+", raw_rem) if seg.strip()])
                continue

            tds = tr.find_all("td", recursive=False)
            if not tds:
                continue
            big_period = min(data_row_idx, 4)
            data_row_idx += 1

            for col_idx, td in enumerate(tds[:7]):
                weekday = col_idx + 1
                div = None
                kb_divs = td.find_all("div", class_="kbcontent", recursive=False) or td.find_all("div", class_="kbcontent")
                for cand in kb_divs:
                    if _clean_text(cand.get_text(" ", strip=True)):
                        div = cand
                        break
                if div is None:
                    fb = td.find("div", class_="kbcontent1")
                    if fb is not None and _clean_text(fb.get_text(" ", strip=True)):
                        div = fb
                if div is None:
                    continue
                for chunk in _split_course_fragments(div):
                    item = _parse_course_chunk(chunk, weekday=weekday, big_period=big_period, kind="theory")
                    if item is not None:
                        courses.append(item)

    no_schedule_courses: list[dict[str, str]] = []
    dt = soup.find("table", id="dataTables")
    if dt is not None:
        for tr in dt.find_all("tr"):
            cells = [_clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
            if len(cells) < 5:
                continue
            if "序号" in cells[0] or "无课表课程" in cells[0]:
                continue
            if "未查询到" in "".join(cells):
                continue
            no_schedule_courses.append({
                "index": cells[0],
                "class_name": cells[1] if len(cells) > 1 else "",
                "course_code": cells[2] if len(cells) > 2 else "",
                "course_name": cells[3] if len(cells) > 3 else "",
                "teacher": cells[4] if len(cells) > 4 else "",
                "scheduled_count": cells[5] if len(cells) > 5 else "",
                "selected_count": cells[6] if len(cells) > 6 else "",
                "course_nature": cells[7] if len(cells) > 7 else "",
                "course_attr": cells[8] if len(cells) > 8 else "",
            })

    return {
        "term": selected_term,
        "terms": terms,
        "time_mode": selected_mode or DEFAULT_TIME_MODE_ID,
        "time_modes": time_modes,
        "week_selected": selected_week,
        "week_options": week_opts,
        "courses": courses,
        "remarks": remarks,
        "no_schedule_courses": no_schedule_courses,
    }


def parse_dashboard_meta(html: str) -> dict[str, Any]:
    """从 xsMainV_new.htmlx 提取当前教学周、本周一日期与当前学期。"""
    soup = BeautifulSoup(html or "", "lxml")
    text = _clean_text(soup.get_text(" ", strip=True))
    current_week = 0
    m_wk = re.search(r"教学第\s*(\d{1,2})\s*周", text)
    if m_wk:
        current_week = int(m_wk.group(1))
    week_inp = soup.find("input", id="week") or soup.find("input", attrs={"name": "week"})
    week_monday = str(week_inp.get("value") or "").strip() if week_inp else ""
    current_term = ""
    for sel in soup.find_all("select"):
        for opt in sel.find_all("option"):
            val = str(opt.get("value") or "").strip()
            if opt.has_attr("selected") and re.match(r"^\d{4}-\d{4}-\d$", val):
                current_term = val
                break
        if current_term:
            break
    return {
        "current_week": current_week,
        "week_monday": week_monday,
        "current_term": current_term,
    }


def parse_dashboard_kb_extras(html: str) -> dict[str, dict[str, str]]:
    """从 mainV_index_loadkb.htmlx 提取按课程名映射的二维码与教室详情链接。"""
    soup = BeautifulSoup(html or "", "lxml")
    extras: dict[str, dict[str, str]] = {}
    for el in soup.find_all(["div", "td"]):
        qr_el = el.find(["img", "a"], attrs={"src": re.compile(r"ewmck")}) or el.find(
            "a", attrs={"href": re.compile(r"ewmck")}
        )
        if qr_el is None:
            continue
        ref = str(qr_el.get("src") or qr_el.get("href") or "").strip()
        if not ref:
            continue
        # 优先在自身 font/b/a 中查找课程名
        cname = ""
        for f in el.find_all("font"):
            if not f.get("title") and str(f.get("name") or "") != "wkxx":
                cand = _clean_text(f.get_text(" ", strip=True))
                if cand:
                    cname = cand
                    break
        if cname and cname not in extras:
            extras[cname] = {"qr_url": ref}
    return extras


def parse_lab_timetable_page(html: str) -> list[dict[str, Any]]:
    """解析 /jsxsd/syjx/toXskb.do 实验课表页面（兼容空态、网格表与列表表）。"""
    soup = BeautifulSoup(html or "", "lxml")
    table = soup.find("table", id="mainTable")
    if table is None:
        return []
    full_text = _clean_text(table.get_text(" ", strip=True))
    if not full_text or "未查询到数据" in full_text:
        return []

    rows = table.find_all("tr")
    if not rows:
        return []

    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    # 情况 A：7 天网格课表（表头含星期一..星期日）
    if any("星期一" in h for h in headers):
        courses: list[dict[str, Any]] = []
        data_row_idx = 0
        for tr in rows[1:]:
            tds = tr.find_all("td", recursive=False)
            if not tds:
                continue
            # 若首列为大节标题则跳过
            start_col = 1 if (len(tds) >= 8 and not tr.find("th")) else 0
            big_period = min(data_row_idx, 4)
            data_row_idx += 1
            for day_i, td in enumerate(tds[start_col:start_col + 7]):
                weekday = day_i + 1
                div = td.find("div", class_=re.compile(r"\bkbcontent1?\b")) or td
                txt = _clean_text(div.get_text(" ", strip=True))
                if not txt or txt == "未查询到数据":
                    continue
                if div.find("font"):
                    for chunk in _split_course_fragments(div):
                        it = _parse_course_chunk(chunk, weekday=weekday, big_period=big_period, kind="lab")
                        if it is not None:
                            courses.append(it)
                else:
                    lines = [_clean_text(line) for line in div.get_text("\n").splitlines() if _clean_text(line)]
                    if lines:
                        cname = lines[0]
                        room = lines[1] if len(lines) > 1 else ""
                        teacher = lines[2] if len(lines) > 2 else ""
                        secs = list(BIG_PERIOD_META[big_period]["sections"])
                        st, et = sections_to_time_range(secs)
                        courses.append({
                            "kind": "lab",
                            "course_name": cname,
                            "teacher": teacher,
                            "week_sec_raw": "",
                            "weeks": list(range(1, 21)),
                            "sections": secs,
                            "section_label": f"{'-'.join(f'{s:02d}' for s in secs)}节",
                            "start_time": st,
                            "end_time": et,
                            "time_range": f"{st}-{et}",
                            "room": room,
                            "online_info": "",
                            "qr_url": "",
                            "class_group": "",
                            "extra": " ".join(lines[3:]),
                            "weekday": weekday,
                            "big_period": big_period,
                        })
        return courses

    # 情况 B：列表式实验课表
    col_map = {h: idx for idx, h in enumerate(headers)}
    results: list[dict[str, Any]] = []
    for tr in rows[1:]:
        cells = [_clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
        if len(cells) < 3 or "未查询到" in "".join(cells):
            continue

        def _get(*keys: str) -> str:
            for k in keys:
                for h_txt, idx in col_map.items():
                    if k in h_txt and idx < len(cells):
                        return cells[idx]
            return ""

        cname = _get("课程名称", "实验项目", "项目名称", "实验课程") or cells[1]
        if not cname:
            continue
        wk_raw = _get("周次", "上课时间")
        sec_raw = _get("节次", "上课节次", "上课时间")
        wd_raw = _get("星期")
        weekday = 1
        for i, wname in enumerate(WEEKDAY_NAMES):
            if wname in wd_raw or wname[-1] in wd_raw:
                weekday = i + 1
                break
        else:
            m_wd = re.search(r"[1-7]", wd_raw)
            if m_wd:
                weekday = int(m_wd.group(0))
        weeks = parse_week_expr(wk_raw)
        sections = parse_section_expr(sec_raw) or [6, 7]
        st, et = sections_to_time_range(sections)
        bp = sections_to_big_period(sections, fallback=2)
        results.append({
            "kind": "lab",
            "course_name": cname,
            "teacher": _get("教师", "指导教师"),
            "week_sec_raw": f"{wk_raw} {sec_raw}".strip(),
            "weeks": weeks,
            "sections": sections,
            "section_label": f"{'-'.join(f'{s:02d}' for s in sections)}节",
            "start_time": st,
            "end_time": et,
            "time_range": f"{st}-{et}" if st and et else "",
            "room": _get("实验室", "教室", "地点"),
            "online_info": "",
            "qr_url": "",
            "class_group": _get("批次", "分组"),
            "extra": _get("备注"),
            "weekday": weekday,
            "big_period": bp,
        })
    return results


def parse_schedule_changes_page(html: str) -> list[dict[str, str]]:
    """解析 POST /jsxsd/xskb/loadTtkMxList 调停课明细（16 列 layui-table）。"""
    soup = BeautifulSoup(html or "", "lxml")
    table = soup.find("table", class_=re.compile(r"layui-table")) or soup.find("table")
    if table is None:
        return []
    rows = table.find_all("tr")
    if len(rows) < 2:
        return []
    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    items: list[dict[str, str]] = []
    for tr in rows[1:]:
        tds = tr.find_all("td", recursive=False)
        if not tds:
            continue
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
        if not any(cells) or "未查询到" in "".join(cells):
            continue
        if len(cells) < 5:
            continue

        def _val(idx: int, name: str) -> str:
            for hi, h in enumerate(headers):
                if name in h and hi < len(cells):
                    return cells[hi]
            return cells[idx] if idx < len(cells) else ""

        items.append({
            "index": _val(0, "序号"),
            "course_code": _val(1, "课程编号"),
            "course_name": _val(2, "课程名称"),
            "teacher": _val(3, "上课教师"),
            "class_name": _val(4, "上课班级"),
            "dept": _val(5, "开课院系"),
            "change_type": _val(6, "调课类型"),
            "orig_weeks": _val(7, "上课周次"),
            "orig_time": _val(8, "调前时间"),
            "orig_room": _val(9, "调前地点"),
            "adj_weeks": _val(10, "调整周次"),
            "new_weeks": _val(11, "调后周次"),
            "new_time": _val(12, "调后时间"),
            "new_room": _val(13, "调后地点"),
            "method": _val(14, "调课方式"),
            "status": _val(15, "状态"),
        })
    return items


def parse_calendar_page(html: str) -> dict[str, Any]:
    """解析 /jsxsd/jxzl/jxzl_query 教学周历（兼容 td title='2026年09月07' 无 '日' 字）。"""
    soup = BeautifulSoup(html or "", "lxml")
    terms, selected_term = _parse_select_options(soup, "xnxq01id")
    weeks: list[dict[str, Any]] = []
    date_to_week: dict[str, dict[str, Any]] = {}

    table = soup.find("table", id="kbtable")
    if table is not None:
        for tr in table.find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if len(tds) < 8:
                continue
            w_txt = _clean_text(tds[0].get_text(" ", strip=True))
            if not re.fullmatch(r"\d{1,2}", w_txt):
                continue
            week_no = int(w_txt)
            dates: list[str] = []
            for day_idx, td in enumerate(tds[1:8]):
                title = str(td.get("title") or "").strip()
                m_dt = re.search(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})", title)
                iso = ""
                if m_dt:
                    y, mo, d = int(m_dt.group(1)), int(m_dt.group(2)), int(m_dt.group(3))
                    iso = f"{y:04d}-{mo:02d}-{d:02d}"
                    date_to_week[iso] = {"week": week_no, "weekday": day_idx + 1}
                dates.append(iso)
            note = ""
            if len(tds) > 8:
                ta = tds[8].find("textarea")
                note = _clean_text(ta.get_text() if ta else tds[8].get_text(" ", strip=True))
            weeks.append({"week": week_no, "dates": dates, "note": note})

    return {
        "term": selected_term,
        "terms": terms,
        "weeks": weeks,
        "date_to_week": date_to_week,
    }


def parse_grades_query_options(html: str) -> dict[str, Any]:
    soup = BeautifulSoup(html or "", "lxml")
    terms, sel_term = _parse_select_options(soup, "kksj")
    natures, _ = _parse_select_options(soup, "kcxz")
    attrs, _ = _parse_select_options(soup, "kcsx")
    return {"terms": terms, "selected_term": sel_term, "natures": natures, "attrs": attrs}


def _parse_numeric_score(score_text: str) -> Optional[float]:
    s = _clean_text(score_text)
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return float(s)
    return None


def parse_grades_list(html: str) -> list[dict[str, Any]]:
    """解析 /jsxsd/kscj/cjcx_list_v2 课程成绩表 #dataList（16 列）。"""
    soup = BeautifulSoup(html or "", "lxml")
    table = soup.find("table", id="dataList")
    if table is None:
        return []
    rows = table.find_all("tr")
    if not rows:
        return []

    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    items: list[dict[str, Any]] = []
    for tr in rows[1:]:
        if tr.find("th") and not tr.find("td"):
            continue
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 8:
            continue
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
        if "未查询到" in "".join(cells):
            continue

        def _val(idx: int, name: str) -> str:
            for hi, h in enumerate(headers):
                if h == name and hi < len(cells):
                    return cells[hi]
            for hi, h in enumerate(headers):
                if name in h and hi < len(cells):
                    return cells[hi]
            return cells[idx] if idx < len(cells) else ""

        term = _val(1, "开课学期")
        course_code = _val(2, "课程编号")
        course_name = _val(3, "课程名称")
        score = _val(4, "成绩")
        score_flag = _val(5, "成绩标识")
        credit_str = _val(6, "学分")
        hours_str = _val(7, "总学时")
        gpa_str = _val(8, "绩点")
        retake_term = _val(9, "补重学期")
        assess_method = _val(10, "考核方式")
        exam_nature = _val(11, "考试性质")
        course_attr = _val(12, "课程属性")
        course_nature = _val(13, "课程性质")
        general_cat = _val(14, "通选课类别")
        group_name = _val(15, "分组名称")

        credit_val = _safe_float(credit_str, 0.0) or 0.0
        gpa_val = _safe_float(gpa_str, None)
        score_num = _parse_numeric_score(score)
        key = f"{term}|{course_code}|{course_name}|{exam_nature}|{retake_term}"

        items.append({
            "key": key,
            "term": term,
            "course_code": course_code,
            "course_name": course_name,
            "score": score,
            "score_num": score_num,
            "score_flag": score_flag,
            "credit": credit_str,
            "credit_val": credit_val,
            "hours": hours_str,
            "gpa": gpa_str,
            "gpa_val": gpa_val,
            "retake_term": retake_term,
            "assess_method": assess_method,
            "exam_nature": exam_nature,
            "course_attr": course_attr,
            "course_nature": course_nature,
            "general_cat": general_cat,
            "group_name": group_name,
        })
    return items


def parse_level_exams_list(html: str) -> list[dict[str, str]]:
    """解析 /jsxsd/kscj/djkscj_list 等级考试成绩（跳过含 <th> 的双行表头）。"""
    soup = BeautifulSoup(html or "", "lxml")
    table = soup.find("table", id="dataList")
    if table is None:
        return []
    items: list[dict[str, str]] = []
    for tr in table.find_all("tr"):
        if tr.find("th"):
            continue
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 6:
            continue
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
        if "未查询到" in "".join(cells):
            continue
        items.append({
            "index": cells[0],
            "name": cells[1] if len(cells) > 1 else "",
            "score_written": cells[2] if len(cells) > 2 else "",
            "score_lab": cells[3] if len(cells) > 3 else "",
            "score_total": cells[4] if len(cells) > 4 else "",
            "score_non_pct": cells[5] if len(cells) > 5 else "",
            "grade_written": cells[6] if len(cells) > 6 else "",
            "grade_lab": cells[7] if len(cells) > 7 else "",
            "grade_total": cells[8] if len(cells) > 8 else "",
            "start_date": cells[9] if len(cells) > 9 else "",
            "end_date": cells[10] if len(cells) > 10 else "",
        })
    return items


def _is_passed_grade(row: dict[str, Any]) -> bool:
    score_num = row.get("score_num")
    if isinstance(score_num, (int, float)):
        return score_num >= 60.0
    score_txt = _clean_text(row.get("score"))
    if any(k in score_txt for k in ("不及格", "不通过", "未通过", "缺考", "作弊", "取消")):
        return False
    if any(k in score_txt for k in ("优", "良", "中", "及格", "合格", "通过", "免修")):
        return True
    gpa_val = row.get("gpa_val")
    if isinstance(gpa_val, (int, float)):
        return gpa_val > 0.0
    return False


def calculate_gpa_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """根据当前筛选后的成绩记录实时计算加权 GPA、已获学分与加权均分。"""
    gpa_num_sum = 0.0
    gpa_credit_sum = 0.0
    score_num_sum = 0.0
    score_credit_sum = 0.0
    earned_credits = 0.0
    total_credits = 0.0
    skipped_gpa = 0

    for row in rows or []:
        cr = float(row.get("credit_val") if row.get("credit_val") is not None else (_safe_float(row.get("credit"), 0.0) or 0.0))
        if cr > 0:
            total_credits += cr
            if _is_passed_grade(row):
                earned_credits += cr
        gpa_v = row.get("gpa_val")
        if gpa_v is None and row.get("gpa") is not None:
            gpa_v = _safe_float(row.get("gpa"), None)
        if cr > 0 and isinstance(gpa_v, (int, float)):
            gpa_num_sum += cr * float(gpa_v)
            gpa_credit_sum += cr
        else:
            skipped_gpa += 1

        sc_v = row.get("score_num")
        if sc_v is None and row.get("score") is not None:
            sc_v = _parse_numeric_score(str(row.get("score")))
        if cr > 0 and isinstance(sc_v, (int, float)):
            score_num_sum += cr * float(sc_v)
            score_credit_sum += cr

    return {
        "course_count": len(rows or []),
        "weighted_gpa": (gpa_num_sum / gpa_credit_sum) if gpa_credit_sum > 0 else 0.0,
        "gpa_credits": gpa_credit_sum,
        "earned_credits": earned_credits,
        "total_credits": total_credits,
        "weighted_score": (score_num_sum / score_credit_sum) if score_credit_sum > 0 else None,
        "score_credits": score_credit_sum,
        "skipped_gpa_count": skipped_gpa,
    }


def _parse_exam_time_span(raw: str) -> tuple[str, str]:
    """解析 '2027-01-13 19:00~21:30' 或 '2027-01-13 19:00-21:30' 为 ISO 起止时间。"""
    s = _clean_text(raw)
    m = re.search(
        r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})\s*[~\-—至]\s*(\d{1,2}:\d{2})",
        s,
    )
    if m:
        dt_part, t1, t2 = m.group(1), m.group(2), m.group(3)
        h1, m1 = t1.split(":")
        h2, m2 = t2.split(":")
        return (
            f"{dt_part}T{int(h1):02d}:{m1}:00",
            f"{dt_part}T{int(h2):02d}:{m2}:00",
        )
    m_full = re.search(
        r"(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})\s*[~\-—至]\s*(\d{4}-\d{2}-\d{2})\s+(\d{1,2}:\d{2})",
        s,
    )
    if m_full:
        d1, t1, d2, t2 = m_full.groups()
        h1, m1 = t1.split(":")
        h2, m2 = t2.split(":")
        return (
            f"{d1}T{int(h1):02d}:{m1}:00",
            f"{d2}T{int(h2):02d}:{m2}:00",
        )
    return ("", "")


def parse_exams_list(html: str, *, in_class: bool = False) -> list[dict[str, Any]]:
    """解析统一考试 /jsxsd/xsks/xsksap_list（13 列）或随堂考试 xsstk_list（11 列）。"""
    soup = BeautifulSoup(html or "", "lxml")
    table = soup.find("table", id="dataList") or soup.find("table", class_=re.compile(r"layui-table"))
    if table is None:
        return []
    rows = table.find_all("tr")
    if len(rows) < 2:
        return []
    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    items: list[dict[str, Any]] = []
    for tr in rows[1:]:
        if tr.find("th") and not tr.find("td"):
            continue
        tds = tr.find_all("td", recursive=False)
        if not tds:
            continue
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
        if not any(cells) or "未查询到" in "".join(cells):
            continue

        def _val(idx: int, name: str) -> str:
            for hi, h in enumerate(headers):
                if h == name and hi < len(cells):
                    return cells[hi]
            for hi, h in enumerate(headers):
                if name in h and hi < len(cells):
                    return cells[hi]
            return cells[idx] if idx < len(cells) else ""

        if in_class:
            exam_time = _val(8, "考试时间")
            start_iso, end_iso = _parse_exam_time_span(exam_time)
            items.append({
                "in_class": True,
                "term": _val(0, "学年学期"),
                "course_code": _val(1, "课程编号"),
                "course_name": _val(2, "课程名称"),
                "week": _val(3, "考试周次"),
                "weekday": _val(4, "考试星期"),
                "section": _val(5, "考试节次"),
                "teacher": _val(6, "监考教师"),
                "room": _val(7, "考试教室"),
                "exam_time": exam_time,
                "start_iso": start_iso,
                "end_iso": end_iso,
                "exam_type": _val(9, "考试类型"),
                "note": _val(10, "备注"),
                "campus": "",
                "exam_campus": "",
                "session": "",
                "seat": "",
                "ticket": "",
            })
        else:
            if len(cells) < 8:
                continue
            exam_time = _val(7, "考试时间")
            start_iso, end_iso = _parse_exam_time_span(exam_time)
            items.append({
                "in_class": False,
                "index": _val(0, "序号"),
                "campus": _val(1, "校区"),
                "exam_campus": _val(2, "考试校区"),
                "session": _val(3, "考试场次"),
                "course_code": _val(4, "课程编号"),
                "course_name": _val(5, "课程名称"),
                "teacher": _val(6, "授课教师"),
                "exam_time": exam_time,
                "start_iso": start_iso,
                "end_iso": end_iso,
                "room": _val(8, "考场"),
                "seat": _val(9, "座位号"),
                "ticket": _val(10, "准考证号"),
                "note": _val(11, "备注"),
                "exam_type": "统一考试",
            })
    return items


def _parse_leaf_courses_table(table) -> list[dict[str, Any]]:
    courses: list[dict[str, Any]] = []
    if table is None:
        return courses
    rows = table.find_all("tr")
    if not rows:
        return courses
    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    for tr in rows[1:]:
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 4:
            continue
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
        if "未查询到" in "".join(cells) or "合计" in cells[0]:
            continue

        def _val(idx: int, *names: str) -> str:
            for nm in names:
                for hi, h in enumerate(headers):
                    if nm in h and hi < len(cells):
                        return cells[hi]
            return cells[idx] if idx < len(cells) else ""

        courses.append({
            "code": _val(0, "课程号", "课程编号"),
            "name": _val(1, "课程名称"),
            "nature": _val(2, "课程性质"),
            "attr": _val(3, "课程属性"),
            "credit": _safe_float(_val(4, "学分"), 0.0) or 0.0,
            "term": _val(5, "开课学期", "修读学期"),
            "status": _val(6, "完成情况", "修读情况"),
            "score": _val(99, "课程成绩"),
            "note": _val(99, "备注"),
            "degree": _val(99, "是否学位课"),
        })
    return courses


def parse_progress_topyfajd(html: str) -> dict[str, Any]:
    """解析 /jsxsd/pyfa/topyfajd 培养方案学业进度嵌套表格。"""
    soup = BeautifulSoup(html or "", "lxml")
    full_text = _clean_text(soup.get_text(" ", strip=True))
    req_total = 0.0
    earned_total = 0.0
    m_req = re.search(r"方案要求总学分\s*[:：]\s*([0-9.]+)", full_text)
    if m_req:
        req_total = float(m_req.group(1))
    m_earn = re.search(r"已获得成绩总学分\s*[:：]\s*([0-9.]+)", full_text)
    if m_earn:
        earned_total = float(m_earn.group(1))

    categories: list[dict[str, Any]] = []
    in_prog_total = 0.0
    rem_total = 0.0

    main_tbl = soup.find("table", id="mxh")
    if main_tbl is not None:
        for tr in main_tbl.find_all("tr", recursive=False) or main_tbl.find_all("tr"):
            # 跳过嵌套子表里的 tr
            if tr.find_parent("table") is not main_tbl:
                continue
            tds = tr.find_all("td", recursive=False)
            if not tds:
                continue
            first_txt = _clean_text(tds[0].get_text(" ", strip=True))
            if "合计" in first_txt:
                td_req = tr.find("td", id="hjyqxf") or (tds[1] if len(tds) > 1 else None)
                td_earn = tr.find("td", id="hjyxxf") or (tds[2] if len(tds) > 2 else None)
                td_ip = tr.find("td", id="hjzxxf") or (tds[3] if len(tds) > 3 else None)
                td_rem = tr.find("td", id="hjwxxf") or (tds[4] if len(tds) > 4 else None)
                if req_total <= 0 and td_req:
                    req_total = _safe_float(td_req.get_text(), 0.0) or 0.0
                if earned_total <= 0 and td_earn:
                    earned_total = _safe_float(td_earn.get_text(), 0.0) or 0.0
                if td_ip:
                    in_prog_total = _safe_float(td_ip.get_text(), 0.0) or 0.0
                if td_rem:
                    rem_total = _safe_float(td_rem.get_text(), 0.0) or 0.0
                continue
            if len(tds) < 5:
                continue
            img = tds[0].find("img", onclick=re.compile(r"changeDisplay"))
            target_id = ""
            if img is not None:
                m_tid = re.search(r"changeDisplay\([^,]+,\s*'([^']+)'\)", str(img.get("onclick") or ""))
                if m_tid:
                    target_id = m_tid.group(1)

            status = ""
            cat_name = first_txt
            for st_tok in ("该类型已完成", "该类型未完成", "已完成", "未完成", "正修读"):
                if st_tok in cat_name:
                    status = st_tok.replace("该类型", "")
                    cat_name = cat_name.replace(st_tok, "").strip()
                    break

            groups: list[dict[str, Any]] = []
            flat_courses: list[dict[str, Any]] = []
            if target_id:
                container = soup.find(id=target_id)
                if container is not None:
                    grp_tbl = container.find("table", id="mxh1") or container.find("table")
                    if grp_tbl is not None:
                        grp_rows = [
                            r for r in grp_tbl.find_all("tr")
                            if r.find_parent("table") is grp_tbl
                        ]
                        # 检测是否含课程组层级（含“课程组名”表头）或直接为叶子课程
                        hdr_txt = _clean_text(grp_rows[0].get_text(" ", strip=True)) if grp_rows else ""
                        if "课程组" in hdr_txt:
                            for gtr in grp_rows[1:]:
                                gtds = gtr.find_all("td", recursive=False)
                                if len(gtds) < 5:
                                    continue
                                g_img = gtds[0].find("img", onclick=re.compile(r"changeDisplay"))
                                g_tid = ""
                                if g_img is not None:
                                    m_g = re.search(r"changeDisplay\([^,]+,\s*'([^']+)'\)", str(g_img.get("onclick") or ""))
                                    if m_g:
                                        g_tid = m_g.group(1)
                                leaf_courses: list[dict[str, Any]] = []
                                if g_tid:
                                    g_box = soup.find(id=g_tid)
                                    if g_box is not None:
                                        leaf_courses = _parse_leaf_courses_table(g_box.find("table"))
                                g_name = _clean_text(gtds[0].get_text(" ", strip=True))
                                groups.append({
                                    "name": g_name,
                                    "required": _safe_float(gtds[1].get_text(), 0.0) or 0.0,
                                    "earned": _safe_float(gtds[2].get_text(), 0.0) or 0.0,
                                    "required_count": _safe_int(gtds[3].get_text(), 0),
                                    "earned_count": _safe_int(gtds[4].get_text(), 0),
                                    "courses": leaf_courses,
                                })
                                flat_courses.extend(leaf_courses)
                        else:
                            flat_courses = _parse_leaf_courses_table(grp_tbl)
                            groups.append({
                                "name": cat_name,
                                "required": _safe_float(tds[1].get_text(), 0.0) or 0.0,
                                "earned": _safe_float(tds[2].get_text(), 0.0) or 0.0,
                                "required_count": 0,
                                "earned_count": 0,
                                "courses": flat_courses,
                            })

            categories.append({
                "name": cat_name,
                "status": status,
                "required": _safe_float(tds[1].get_text(), 0.0) or 0.0,
                "earned": _safe_float(tds[2].get_text(), 0.0) or 0.0,
                "in_progress": _safe_float(tds[3].get_text(), 0.0) or 0.0,
                "remaining": _safe_float(tds[4].get_text(), 0.0) or 0.0,
                "groups": groups,
                "courses": flat_courses,
            })

    # 解析两个 #mxh2 表：通识课 & 院外课程
    general_edu: list[dict[str, Any]] = []
    general_totals = {"required": 0.0, "earned": 0.0, "in_progress": 0.0, "remaining": 0.0}
    outside_college = {"required": 0.0, "earned": 0.0, "in_progress": 0.0, "remaining": 0.0, "courses": []}

    mxh2_tables = soup.find_all("table", id="mxh2")
    for idx, tbl in enumerate(mxh2_tables):
        hdr = _clean_text((tbl.find("tr") or tbl).get_text(" ", strip=True))
        is_outside = ("院外" in hdr) or (idx == 1 and "通识" not in hdr)
        if is_outside:
            for tr in tbl.find_all("tr"):
                if tr.find_parent("table") is not tbl:
                    continue
                tds = tr.find_all("td", recursive=False)
                if len(tds) >= 5 and "合计" not in _clean_text(tds[0].get_text()):
                    outside_college["required"] = _safe_float(tds[1].get_text(), 0.0) or 0.0
                    outside_college["earned"] = _safe_float(tds[2].get_text(), 0.0) or 0.0
                    outside_college["in_progress"] = _safe_float(tds[3].get_text(), 0.0) or 0.0
                    outside_college["remaining"] = _safe_float(tds[4].get_text(), 0.0) or 0.0
            yw_box = soup.find(id="ywkc")
            if yw_box is not None:
                outside_college["courses"] = _parse_leaf_courses_table(yw_box.find("table"))
        else:
            for tr in tbl.find_all("tr"):
                if tr.find_parent("table") is not tbl:
                    continue
                tds = tr.find_all("td", recursive=False)
                if not tds:
                    continue
                first_txt = _clean_text(tds[0].get_text(" ", strip=True))
                if "合计" in first_txt:
                    td_r = tr.find("td", id="hjyyxfts") or (tds[1] if len(tds) > 1 else None)
                    td_e = tr.find("td", id="hjyyxf1ts") or (tds[2] if len(tds) > 2 else None)
                    td_i = tr.find("td", id="hjzxdxfts") or (tds[3] if len(tds) > 3 else None)
                    td_w = tr.find("td", id="hjwxxfts") or (tds[4] if len(tds) > 4 else None)
                    general_totals = {
                        "required": _safe_float(td_r.get_text(), 0.0) if td_r else 0.0,
                        "earned": _safe_float(td_e.get_text(), 0.0) if td_e else 0.0,
                        "in_progress": _safe_float(td_i.get_text(), 0.0) if td_i else 0.0,
                        "remaining": _safe_float(td_w.get_text(), 0.0) if td_w else 0.0,
                    }
                    continue
                if len(tds) < 5:
                    continue
                img = tds[0].find("img", onclick=re.compile(r"changeDisplay"))
                c_tid = ""
                if img is not None:
                    m_c = re.search(r"changeDisplay\([^,]+,\s*'([^']+)'\)", str(img.get("onclick") or ""))
                    if m_c:
                        c_tid = m_c.group(1)
                c_list: list[dict[str, Any]] = []
                if c_tid:
                    c_box = soup.find(id=c_tid)
                    if c_box is not None:
                        c_list = _parse_leaf_courses_table(c_box.find("table", id="mxh3") or c_box.find("table"))
                gen_name = first_txt
                gen_status = ""
                for st_tok in ("该类型已完成", "该类型未完成", "已完成", "未完成", "正修读"):
                    if st_tok in gen_name:
                        gen_status = st_tok.replace("该类型", "")
                        gen_name = gen_name.replace(st_tok, "").strip()
                        break
                general_edu.append({
                    "name": gen_name,
                    "status": gen_status,
                    "required": _safe_float(tds[1].get_text(), 0.0) or 0.0,
                    "earned": _safe_float(tds[2].get_text(), 0.0) or 0.0,
                    "in_progress": _safe_float(tds[3].get_text(), 0.0) or 0.0,
                    "remaining": _safe_float(tds[4].get_text(), 0.0) or 0.0,
                    "courses": c_list,
                })

    if in_prog_total <= 0:
        in_prog_total = sum(c["in_progress"] for c in categories)
    if rem_total <= 0:
        rem_total = max(0.0, req_total - earned_total) if req_total > 0 else sum(c["remaining"] for c in categories)

    return {
        "source": "topyfajd",
        "title": "培养方案学业进度",
        "required_total": req_total,
        "earned_total": earned_total,
        "in_progress_total": in_prog_total,
        "remaining_total": rem_total,
        "categories": categories,
        "general_edu": general_edu,
        "general_totals": general_totals,
        "outside_college": outside_college,
        "plan": [],
    }


def parse_progress_audit(html: str) -> dict[str, Any]:
    """解析 /jsxsd/xxwcqk/xxwcqkOnkctx.do 修读情况审核报告作为快速兜底结构。"""
    soup = BeautifulSoup(html or "", "lxml")
    tables = soup.find_all("table")
    title = _clean_text(tables[0].get_text(" ", strip=True)) if tables else "修读情况审核报告"

    categories: list[dict[str, Any]] = []
    req_total = 0.0
    earned_total = 0.0
    in_prog_total = 0.0
    rem_total = 0.0

    # table[1]: 汇总表（课程体系(属性) | 要求学分 | 已修学分 | 正修读学分 | 还需学分）
    if len(tables) >= 2:
        for tr in tables[1].find_all("tr")[1:]:
            cells = [_clean_text(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"], recursive=False)]
            if len(cells) < 5:
                continue
            name = cells[0]
            rq = _safe_float(cells[1], 0.0) or 0.0
            ea = _safe_float(cells[2], 0.0) or 0.0
            ip = _safe_float(cells[3], 0.0) or 0.0
            rm = _safe_float(cells[4], 0.0) or 0.0
            if "合计" in name or "总计" in name:
                req_total, earned_total, in_prog_total, rem_total = rq, ea, ip, rm
                continue
            categories.append({
                "name": name,
                "status": "已完成" if (rq > 0 and rm <= 0) else "未完成",
                "required": rq,
                "earned": ea,
                "in_progress": ip,
                "remaining": rm,
                "groups": [],
                "courses": [],
            })

    # table[2]: 分组课程清单
    if len(tables) >= 3:
        cur_cat: Optional[dict[str, Any]] = None
        for tr in tables[2].find_all("tr"):
            tds = tr.find_all("td", recursive=False)
            if not tds:
                continue
            if len(tds) == 1 and int(tds[0].get("colspan") or 0) >= 6:
                banner = _clean_text(tds[0].get_text(" ", strip=True))
                matched = next((c for c in categories if c["name"] and c["name"] in banner), None)
                if matched is None:
                    matched = {
                        "name": banner,
                        "status": "",
                        "required": 0.0,
                        "earned": 0.0,
                        "in_progress": 0.0,
                        "remaining": 0.0,
                        "groups": [],
                        "courses": [],
                    }
                    categories.append(matched)
                cur_cat = matched
                continue
            cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
            if len(cells) < 7 or "课程名称" in cells[2]:
                continue
            course = {
                "term": cells[0],
                "code": cells[1],
                "name": cells[2],
                "credit": _safe_float(cells[3], 0.0) or 0.0,
                "attr": cells[4],
                "nature": cells[5],
                "status": cells[6],
                "score": cells[7] if len(cells) > 7 else "",
                "note": cells[8] if len(cells) > 8 else "",
                "degree": cells[9] if len(cells) > 9 else "",
            }
            if cur_cat is not None:
                cur_cat["courses"].append(course)
            elif categories:
                categories[0]["courses"].append(course)

    if req_total <= 0 and categories:
        req_total = sum(c["required"] for c in categories)
        earned_total = sum(c["earned"] for c in categories)
        in_prog_total = sum(c["in_progress"] for c in categories)
        rem_total = sum(c["remaining"] for c in categories)

    return {
        "source": "audit",
        "title": title,
        "required_total": req_total,
        "earned_total": earned_total,
        "in_progress_total": in_prog_total,
        "remaining_total": rem_total,
        "categories": categories,
        "general_edu": [],
        "general_totals": {"required": 0.0, "earned": 0.0, "in_progress": 0.0, "remaining": 0.0},
        "outside_college": {"required": 0.0, "earned": 0.0, "in_progress": 0.0, "remaining": 0.0, "courses": []},
        "plan": [],
    }


def parse_training_plan(html: str) -> list[dict[str, str]]:
    """解析 /jsxsd/pyfa/pyfa_query 执行计划（#dataList 11 列）。"""
    soup = BeautifulSoup(html or "", "lxml")
    table = soup.find("table", id="dataList") or soup.find("table", class_=re.compile(r"layui-table"))
    if table is None:
        return []
    rows = table.find_all("tr")
    if len(rows) < 2:
        return []
    headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
    items: list[dict[str, str]] = []
    for tr in rows[1:]:
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 6:
            continue
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
        if "未查询到" in "".join(cells):
            continue

        def _val(idx: int, name: str) -> str:
            for hi, h in enumerate(headers):
                if name in h and hi < len(cells):
                    return cells[hi]
            return cells[idx] if idx < len(cells) else ""

        items.append({
            "index": _val(0, "序号"),
            "term": _val(1, "开课学期"),
            "code": _val(2, "课程编号"),
            "name": _val(3, "课程名称"),
            "dept": _val(4, "开课单位"),
            "credit": _val(5, "学分"),
            "hours": _val(6, "总学时"),
            "assess": _val(7, "考核方式"),
            "nature": _val(8, "课程性质"),
            "attr": _val(9, "课程属性"),
            "is_exam": _val(10, "是否考试"),
        })
    return items


def parse_selected_courses_list(html: str) -> list[dict[str, Any]]:
    """解析 POST /jsxsd/xkgl/loadXsxkjgList 本学期选课结果列表（9 列）。"""
    soup = BeautifulSoup(html or "", "lxml")
    table = soup.find("table", class_=re.compile(r"layui-table")) or soup.find("table", id="dataList")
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
    items: list[dict[str, Any]] = []
    for tr in rows[1:]:
        if tr.find("th") and not tr.find("td"):
            continue
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 6:
            continue
        cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
        if not any(cells) or "未查询到" in "".join(cells):
            continue

        def _val(idx: int, name: str) -> str:
            for hi, h in enumerate(headers):
                if h == name and hi < len(cells):
                    return cells[hi]
            for hi, h in enumerate(headers):
                if name in h and hi < len(cells):
                    return cells[hi]
            return cells[idx] if idx < len(cells) else ""

        credit = _val(5, "学分")
        items.append({
            "index": _val(0, "序号"),
            "course_name": _val(1, "课程名称"),
            "course_code": _val(2, "课程编号"),
            "teacher": _val(3, "上课教师"),
            "hours": _val(4, "总学时"),
            "credit": credit,
            "credit_val": _safe_float(credit, 0.0) or 0.0,
            "course_attr": _val(6, "课程属性"),
            "course_nature": _val(7, "课程性质"),
            "group_name": _val(8, "分组名称"),
        })
    return items


def parse_course_catalog_page(html: str) -> dict[str, Any]:
    """解析 /jsxsd/view/project/stdx/kcml/kcxx_list.jsp 全校课程信息查询页面（25 列）。"""
    text_html = str(html or "")
    soup = BeautifulSoup(text_html, "lxml")

    page_index = 1
    total_pages = 0
    total_count = 0
    page_size = 0

    inp_pg = soup.find("input", id="pageIndex") or soup.find("input", attrs={"name": "pageIndex"})
    if inp_pg is not None:
        page_index = max(1, _safe_int(inp_pg.get("value"), 1))

    m_pnum = re.search(r"pageNum\s*:\s*(\d+)", text_html)
    if m_pnum:
        total_pages = int(m_pnum.group(1))
    m_cur = re.search(r"current\s*:\s*(\d+)", text_html)
    if m_cur:
        page_index = max(1, int(m_cur.group(1)))
    m_tot = re.search(r"total\s*:\s*(\d+)", text_html)
    if m_tot:
        total_count = int(m_tot.group(1))
    m_each = re.search(r"each\s*:\s*(\d+)", text_html)
    if m_each:
        page_size = int(m_each.group(1))

    table = soup.find("table", class_=re.compile(r"layui-table"))
    if table is None:
        for cand in soup.find_all("table"):
            first_tr = cand.find("tr")
            if first_tr is not None and len(first_tr.find_all(["th", "td"], recursive=False)) >= 15:
                table = cand
                break

    items: list[dict[str, Any]] = []
    if table is not None:
        rows = table.find_all("tr")
        if len(rows) >= 2:
            headers = [_clean_text(c.get_text(" ", strip=True)) for c in rows[0].find_all(["th", "td"], recursive=False)]
            for tr in rows[1:]:
                if tr.find("th") and not tr.find("td"):
                    continue
                tds = tr.find_all("td", recursive=False)
                if len(tds) < 10:
                    continue
                cells = [_clean_text(td.get_text(" ", strip=True)) for td in tds]
                if not any(cells) or "未查询到" in "".join(cells):
                    continue

                def _val(idx: int, name: str) -> str:
                    for hi, h in enumerate(headers):
                        if h == name and hi < len(cells):
                            return cells[hi]
                    for hi, h in enumerate(headers):
                        if name in h and hi < len(cells):
                            return cells[hi]
                    return cells[idx] if idx < len(cells) else ""

                code = _val(1, "课程编号")
                if not code:
                    continue

                jx02id = ""
                op_html = str(tds[-1]) if tds else str(tr)
                m_id = re.search(r"(?:kcview|ckjxdg)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", op_html)
                if not m_id:
                    m_id = re.search(r"(?:kcview|ckjxdg)\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", str(tr))
                if m_id:
                    jx02id = m_id.group(1).strip()

                items.append({
                    "code": code,
                    "short_name": _val(2, "课程简称"),
                    "en_name": _val(3, "课程英文名称"),
                    "leader": _val(4, "课程负责人"),
                    "attr": _val(5, "课程属性"),
                    "level": _val(6, "课程层次"),
                    "classification": _val(7, "课程分类"),
                    "name": _val(8, "课程名称"),
                    "dept": _val(9, "开课单位"),
                    "category": _val(10, "课程类别"),
                    "general_cat": _val(11, "通选课类别"),
                    "nature": _val(12, "课程性质"),
                    "assess": _val(13, "考核方式"),
                    "is_online": _val(14, "是否为网络课"),
                    "credit": _val(15, "学分"),
                    "hours_unit": _val(16, "学时单位"),
                    "total_hours": _val(17, "总学时"),
                    "lecture_hours": _val(18, "讲课学时"),
                    "practice_hours": _val(19, "实践学时"),
                    "seminar_hours": _val(20, "讲座学时"),
                    "lab_hours": _val(21, "实验学时"),
                    "version": _val(22, "版本号"),
                    "status": _val(23, "状态"),
                    "jx02id": jx02id,
                })

    return {
        "items": items,
        "page_index": page_index,
        "total_pages": total_pages,
        "total_count": total_count,
        "page_size": page_size,
    }


def _extract_form_control_value(container) -> str:
    if container is None:
        return ""
    sel = container.find("select")
    if sel is not None:
        opt = sel.find("option", selected=True)
        if opt is not None:
            txt = _clean_text(opt.get_text(" ", strip=True))
            if txt and not re.fullmatch(r"-*\s*请选择\s*-*", txt):
                return txt
        return ""
    ta = container.find("textarea")
    if ta is not None:
        return _clean_text(ta.get_text(" ", strip=True))
    inputs = [
        inp for inp in container.find_all("input")
        if str(inp.get("type") or "text").lower() not in ("button", "submit", "hidden", "reset", "image")
    ]
    for inp in inputs:
        itype = str(inp.get("type") or "text").lower()
        if itype in ("radio", "checkbox"):
            if inp.has_attr("checked"):
                # 尝试读取相邻标签文本
                val = _clean_text(inp.get("value") or "")
                nxt = inp.find_next_sibling(string=True)
                if nxt and _clean_text(nxt):
                    return _clean_text(nxt)
                return val
            continue
        val = _clean_text(inp.get("value") or "")
        if val:
            return val
    raw = _clean_text(container.get_text(" ", strip=True))
    return raw


def _control_value_by_name(soup: BeautifulSoup, name_or_id: str) -> str:
    ctrl = (
        soup.find(["input", "select", "textarea"], attrs={"name": name_or_id})
        or soup.find(["input", "select", "textarea"], id=name_or_id)
    )
    if ctrl is None:
        return ""
    if ctrl.name == "select":
        opt = ctrl.find("option", selected=True)
        if opt is not None:
            txt = _clean_text(opt.get_text(" ", strip=True))
            if txt and not re.fullmatch(r"-*\s*请选择\s*-*", txt):
                return txt
        return ""
    if ctrl.name == "textarea":
        return _clean_text(ctrl.get_text(" ", strip=True))
    return _clean_text(ctrl.get("value") or "")


def parse_course_detail_page(html: str) -> dict[str, Any]:
    """解析 /jsxsd/jsxx/stdxkcxx_view?id=<jx02id> 课程查看详情页。"""
    soup = BeautifulSoup(html or "", "lxml")
    label_values: dict[str, str] = {}

    def _clean_label(raw: str) -> str:
        t = _clean_text(raw)
        t = re.sub(r"\[\s*最多\s*\d+\s*字\s*\]", "", t)
        t = re.sub(r"[\*＊:：]+", "", t)
        return t.strip()

    for tr in soup.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if len(cells) < 2:
            continue
        # 情况 A：单单元格同时含字段标签与控件（如强智 '课程名称 * [input]'）
        for td in cells:
            if td.find(["input", "select", "textarea"]):
                # 提取标签（去除控件内部文本）
                clone_parts: list[str] = []
                for child in td.children:
                    if getattr(child, "name", None) in ("input", "select", "textarea"):
                        break
                    if isinstance(child, str):
                        clone_parts.append(child)
                    elif hasattr(child, "get_text") and not child.find(["input", "select", "textarea"]):
                        clone_parts.append(child.get_text(" ", strip=True))
                lbl = _clean_label(" ".join(clone_parts))
                if lbl and lbl not in label_values:
                    val = _extract_form_control_value(td)
                    if val:
                        label_values[lbl] = val
        # 情况 B：偶数列 [label, value, label, value]
        if len(cells) % 2 == 0:
            for i in range(0, len(cells), 2):
                lbl_td, val_td = cells[i], cells[i + 1]
                if lbl_td.find(["input", "select", "textarea"]):
                    continue
                lbl = _clean_label(lbl_td.get_text(" ", strip=True))
                if lbl and len(lbl) <= 20:
                    val = _extract_form_control_value(val_td)
                    if val and lbl not in label_values:
                        label_values[lbl] = val

    def _pick(field_name: str, *labels: str) -> str:
        val = _control_value_by_name(soup, field_name) if field_name else ""
        if val:
            return val
        for lb in labels:
            if lb in label_values and label_values[lb]:
                return label_values[lb]
        for lb in labels:
            for k, v in label_values.items():
                if lb in k and v:
                    return v
        return ""

    return {
        "code": _pick("jx02.kch", "课程编号"),
        "name": _pick("jx02.kcmc", "课程名称"),
        "en_name": _pick("jx02.kcywmc", "课程英文名称"),
        "short_name": _pick("jx02.kcjc", "课程简称"),
        "credit": _pick("jx02.xf", "课程学分", "学分"),
        "total_hours": _pick("jx02.zxs", "总学时"),
        "weekly_hours": _pick("jx02.zhouxs", "周学时"),
        "category": _pick("jx02.kclb", "课程类别"),
        "nature": _pick("jx02.kcxz", "课程性质"),
        "attr": _pick("jx02.kcsx", "课程属性"),
        "course_group": _pick("jx02.kcdldm", "课程大类"),
        "is_english": _pick("jx02.isqykc", "全英课程"),
        "difficulty": _pick("jx02.kcnycd", "课程难易程度", "难易程度"),
        "assess": _pick("jx02.khfs", "考核方式"),
        "applicant": _pick("jx02.sqrid", "申请人姓名"),
        "applicant_dept": _pick("jx02.sqrdw", "申请人单位"),
        "is_guideline": _pick("jx02.iszdxyjkc", "指导性意见课程"),
        "is_degree": _pick("jx02.isxwkc", "学位课程"),
        "enabled": _pick("jx02.qyzt", "是否启用"),
        "version": _pick("jx02.kcbb", "课程版本", "版本号"),
        "is_online": _pick("jx02.isnetworkcourse", "是否为网络课", "网络课"),
        "leader": _pick("jx02.kcfzr", "课程负责人"),
        "general_cat": _pick("jx02.txklb", "通选课类别"),
        "level": _pick("jx02.kccc", "课程层次"),
        "classification": _pick("jx02.kcfl", "课程分类"),
        "dept": _pick("kkdwmc", "开课单位"),
        "prerequisites": _pick("jx02.xxkc", "先修课程"),
        "intro": _pick("jx02.kcjj", "课程简介"),
        "create_reason": _pick("jx02.xzkcyy", "新增课程原因"),
    }


def parse_course_syllabus_list(html: str) -> list[dict[str, str]]:
    """解析 /jsxsd/view/project/stdx/kcml/kcxx_jxdgList.htmlx?jx02id=<id> 教学大纲列表。"""
    soup = BeautifulSoup(html or "", "lxml")
    results: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    for tr in soup.find_all("tr"):
        dl_link = None
        fjid = ""
        jx02id = ""
        for a in tr.find_all("a"):
            href = str(a.get("href") or "")
            onclick = str(a.get("onclick") or "")
            m_dl = re.search(
                r"jxdgXz\s*\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)",
                href + " " + onclick,
            )
            if m_dl:
                fjid, jx02id = m_dl.group(1).strip(), m_dl.group(2).strip()
                dl_link = a
                break
        if not fjid or not jx02id or (jx02id, fjid) in seen:
            continue
        seen.add((jx02id, fjid))

        preview_rel = ""
        for a in tr.find_all("a"):
            href = str(a.get("href") or "")
            onclick = str(a.get("onclick") or "")
            m_pv = re.search(r"openWindow\s*\(\s*['\"](/jsxsd/[^'\"]+)['\"]", href + " " + onclick)
            if m_pv:
                preview_rel = m_pv.group(1).strip()
                break

        fname = _clean_text(dl_link.get_text(" ", strip=True)) if dl_link is not None else ""
        if not fname:
            fname = f"syllabus_{fjid}.pdf"
        results.append({
            "name": fname,
            "fjid": fjid,
            "jx02id": jx02id,
            "download_url": f"{JW_COURSE_SYLLABUS_DOWNLOAD_URL}?id={jx02id}&fjid={fjid}",
            "preview_url": urljoin(JW_BASE_URL, preview_rel) if preview_rel else "",
        })
    return results


# =========================================================================
# 课程信息匹配与多源合并引擎（成绩记录 > 执行计划 > 课程信息库）
# =========================================================================

def normalize_course_name(name: str) -> str:
    """规范化课程名称（去多余空白、统一全角/半角括号）。"""
    s = _clean_text(name)
    if not s:
        return ""
    return s.replace("（", "(").replace("）", ")").strip()


def _base_course_name(name: str) -> str:
    """剥离课程名尾部专题副标题，如 '思想政治理论课综合实践(下)(新时代...)' -> '思想政治理论课综合实践(下)'。"""
    norm = normalize_course_name(name)
    if not norm:
        return ""
    m = re.match(r"^(.*?)\([^()]*\)$", norm)
    if m and len(m.group(1).strip()) >= 4:
        return m.group(1).strip()
    return norm


def _teacher_tokens(teacher: str) -> set[str]:
    return {tok.strip() for tok in re.split(r"[,，/、;\s]+", _clean_text(teacher)) if tok.strip()}


def build_course_lookup_indices(
    *,
    grades_rows: Optional[Iterable[dict[str, Any]]] = None,
    plan_rows: Optional[Iterable[dict[str, Any]]] = None,
    catalog_courses: Optional[dict[str, dict[str, Any]]] = None,
    prebuilt_cat_indices: Optional[tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]] = None,
) -> dict[str, Any]:
    """构建 O(1) 多源课程查询索引（成绩 / 执行计划 / 全校课程库）。"""
    grades_by_code: dict[str, dict[str, Any]] = {}
    grades_by_name: dict[str, dict[str, Any]] = {}
    for row in grades_rows or ():
        if not isinstance(row, dict):
            continue
        code = str(row.get("course_code") or "").strip().upper()
        nname = normalize_course_name(str(row.get("course_name") or ""))
        assess = _clean_text(row.get("assess_method"))
        if code:
            prev = grades_by_code.get(code)
            if prev is None or (assess and not _clean_text(prev.get("assess_method"))):
                grades_by_code[code] = row
        if nname:
            prev = grades_by_name.get(nname)
            if prev is None or (assess and not _clean_text(prev.get("assess_method"))):
                grades_by_name[nname] = row

    plan_by_code: dict[str, dict[str, Any]] = {}
    plan_by_name: dict[str, dict[str, Any]] = {}
    for row in plan_rows or ():
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or "").strip().upper()
        nname = normalize_course_name(str(row.get("name") or ""))
        assess = _clean_text(row.get("assess"))
        if code:
            prev = plan_by_code.get(code)
            if prev is None or (assess and not _clean_text(prev.get("assess"))):
                plan_by_code[code] = row
        if nname:
            prev = plan_by_name.get(nname)
            if prev is None or (assess and not _clean_text(prev.get("assess"))):
                plan_by_name[nname] = row

    if prebuilt_cat_indices is not None and len(prebuilt_cat_indices) == 2:
        cat_by_code, cat_by_name = prebuilt_cat_indices
    else:
        cat_by_code = {}
        cat_by_name = {}
        if isinstance(catalog_courses, dict):
            for k, row in catalog_courses.items():
                if not isinstance(row, dict):
                    continue
                code = str(row.get("code") or k or "").strip().upper()
                if code:
                    cat_by_code[code] = row
                nname = normalize_course_name(str(row.get("name") or ""))
                if nname and nname not in cat_by_name:
                    cat_by_name[nname] = row

    return {
        "grades_by_code": grades_by_code,
        "grades_by_name": grades_by_name,
        "plan_by_code": plan_by_code,
        "plan_by_name": plan_by_name,
        "cat_by_code": cat_by_code,
        "cat_by_name": cat_by_name,
    }


def match_timetable_course_code(
    course: dict[str, Any],
    selected_courses: Optional[list[dict[str, Any]]],
    *,
    indices: Optional[dict[str, Any]] = None,
) -> tuple[str, Optional[dict[str, Any]]]:
    """将课表条目（通常无课程编号）匹配到已选课程或本地索引中的课程编号。"""
    c_dict = course if isinstance(course, dict) else {}
    existing_code = str(c_dict.get("course_code") or "").strip().upper()
    sel_list = [s for s in (selected_courses or []) if isinstance(s, dict)]

    if existing_code:
        matched_sel = next(
            (s for s in sel_list if str(s.get("course_code") or "").strip().upper() == existing_code),
            None,
        )
        return existing_code, matched_sel

    target_norm = normalize_course_name(str(c_dict.get("course_name") or ""))
    target_base = _base_course_name(target_norm)
    target_teachers = _teacher_tokens(str(c_dict.get("teacher") or ""))

    def _pick_best(candidates: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if not candidates:
            return None
        if len(candidates) == 1 or not target_teachers:
            return candidates[0]
        scored = [
            (len(target_teachers & _teacher_tokens(str(s.get("teacher") or ""))), idx, s)
            for idx, s in enumerate(candidates)
        ]
        scored.sort(key=lambda t: (-t[0], t[1]))
        return scored[0][2]

    if target_norm and sel_list:
        exact = [
            s for s in sel_list
            if normalize_course_name(str(s.get("course_name") or "")) == target_norm
        ]
        hit = _pick_best(exact)
        if hit is not None:
            return str(hit.get("course_code") or "").strip().upper(), hit

        base_hits = [
            s for s in sel_list
            if (
                _base_course_name(str(s.get("course_name") or "")) == target_norm
                or _base_course_name(str(s.get("course_name") or "")) == target_base
                or (
                    len(target_norm) >= 4
                    and normalize_course_name(str(s.get("course_name") or "")).startswith(target_norm)
                )
                or (
                    len(normalize_course_name(str(s.get("course_name") or ""))) >= 4
                    and target_norm.startswith(normalize_course_name(str(s.get("course_name") or "")))
                )
            )
        ]
        hit = _pick_best(base_hits)
        if hit is not None:
            return str(hit.get("course_code") or "").strip().upper(), hit

    if target_norm and isinstance(indices, dict):
        for bucket, key_field in (
            ("plan_by_name", "code"),
            ("grades_by_name", "course_code"),
            ("cat_by_name", "code"),
        ):
            rec = (indices.get(bucket) or {}).get(target_norm)
            if isinstance(rec, dict) and str(rec.get(key_field) or "").strip():
                return str(rec.get(key_field)).strip().upper(), None

    return "", None


def resolve_course_info(
    code: str = "",
    name: str = "",
    *,
    indices: Optional[dict[str, Any]] = None,
    grades_rows: Optional[Iterable[dict[str, Any]]] = None,
    plan_rows: Optional[Iterable[dict[str, Any]]] = None,
    catalog_courses: Optional[dict[str, dict[str, Any]]] = None,
) -> dict[str, Any]:
    """合并多源课程信息。考核方式优先级严格为：成绩记录 > 执行计划 > 课程信息库。"""
    idx = indices if isinstance(indices, dict) else build_course_lookup_indices(
        grades_rows=grades_rows,
        plan_rows=plan_rows,
        catalog_courses=catalog_courses,
    )
    ck = str(code or "").strip().upper()
    nk = normalize_course_name(name)

    def _lookup(by_code: dict[str, Any], by_name: dict[str, Any]) -> dict[str, Any]:
        if ck and ck in by_code:
            return by_code[ck]
        if nk and nk in by_name:
            return by_name[nk]
        return {}

    grade_rec = _lookup(idx.get("grades_by_code") or {}, idx.get("grades_by_name") or {})
    plan_rec = _lookup(idx.get("plan_by_code") or {}, idx.get("plan_by_name") or {})
    cat_rec = _lookup(idx.get("cat_by_code") or {}, idx.get("cat_by_name") or {})

    grade_assess = _clean_text(grade_rec.get("assess_method"))
    plan_assess = _clean_text(plan_rec.get("assess"))
    catalog_assess = _clean_text(cat_rec.get("assess"))

    if grade_assess:
        assess, assess_source = grade_assess, "成绩记录"
    elif plan_assess:
        assess, assess_source = plan_assess, "执行计划"
    elif catalog_assess:
        assess, assess_source = catalog_assess, "课程信息库"
    else:
        assess, assess_source = "", ""

    is_exam_assess: Optional[bool]
    if assess == "考试":
        is_exam_assess = True
    elif assess:
        is_exam_assess = False
    else:
        is_exam_assess = None

    def _first(*vals: Any) -> str:
        for v in vals:
            s = _clean_text(v)
            if s:
                return s
        return ""

    return {
        "code": _first(ck, cat_rec.get("code"), plan_rec.get("code"), grade_rec.get("course_code")).upper(),
        "name": _first(name, cat_rec.get("name"), plan_rec.get("name"), grade_rec.get("course_name")),
        "short_name": _clean_text(cat_rec.get("short_name")),
        "en_name": _clean_text(cat_rec.get("en_name")),
        "leader": _clean_text(cat_rec.get("leader")),
        "dept": _first(cat_rec.get("dept"), plan_rec.get("dept")),
        "category": _clean_text(cat_rec.get("category")),
        "general_cat": _first(cat_rec.get("general_cat"), grade_rec.get("general_cat")),
        "nature": _first(cat_rec.get("nature"), plan_rec.get("nature"), grade_rec.get("course_nature")),
        "attr": _first(cat_rec.get("attr"), plan_rec.get("attr"), grade_rec.get("course_attr")),
        "is_online": _clean_text(cat_rec.get("is_online")),
        "assess": assess,
        "assess_source": assess_source,
        "catalog_assess": catalog_assess,
        "is_exam_assess": is_exam_assess,
        "credit": _first(cat_rec.get("credit"), plan_rec.get("credit"), grade_rec.get("credit")),
        "hours_unit": _clean_text(cat_rec.get("hours_unit")),
        "total_hours": _first(cat_rec.get("total_hours"), plan_rec.get("hours"), grade_rec.get("hours")),
        "lecture_hours": _clean_text(cat_rec.get("lecture_hours")),
        "practice_hours": _clean_text(cat_rec.get("practice_hours")),
        "seminar_hours": _clean_text(cat_rec.get("seminar_hours")),
        "lab_hours": _clean_text(cat_rec.get("lab_hours")),
        "level": _clean_text(cat_rec.get("level")),
        "classification": _clean_text(cat_rec.get("classification")),
        "version": _clean_text(cat_rec.get("version")),
        "status": _clean_text(cat_rec.get("status")),
        "jx02id": _clean_text(cat_rec.get("jx02id")),
        "detail": dict(cat_rec["detail"]) if isinstance(cat_rec.get("detail"), dict) else None,
        "syllabi": [dict(s) for s in cat_rec["syllabi"] if isinstance(s, dict)] if isinstance(cat_rec.get("syllabi"), list) else None,
        "catalog_hit": bool(cat_rec),
    }


def matches_assess_filter(assess: str, filter_key: str) -> bool:
    """考核方式筛选匹配：all/''、exam（仅考试）、non_exam（考查/其他）、unknown（未知）。"""
    key = str(filter_key or "all").strip().lower()
    val = _clean_text(assess)
    if key in ("", "all"):
        return True
    if key == "exam":
        return val == "考试"
    if key == "non_exam":
        return bool(val) and val != "考试"
    if key == "unknown":
        return not val
    return True


# =========================================================================
# .ics 日历导出（RFC 5545 / Asia/Shanghai / CRLF）
# =========================================================================

def _ics_escape(val: str) -> str:
    return (
        str(val or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def _ics_header(cal_name: str) -> list[str]:
    return [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ToudaWifiFloat//STU Assistant JW//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(cal_name)}",
        "X-WR-TIMEZONE:Asia/Shanghai",
        "BEGIN:VTIMEZONE",
        "TZID:Asia/Shanghai",
        "BEGIN:STANDARD",
        "DTSTART:19700101T000000",
        "TZOFFSETFROM:+0800",
        "TZOFFSETTO:+0800",
        "TZNAME:CST",
        "END:STANDARD",
        "END:VTIMEZONE",
    ]


def _resolve_week_day_iso(calendar: dict[str, Any], week_no: int, weekday: int) -> str:
    if not isinstance(calendar, dict):
        return ""
    for w in calendar.get("weeks") or []:
        if int(w.get("week") or 0) == int(week_no):
            dates = w.get("dates") or []
            idx = int(weekday) - 1
            if 0 <= idx < len(dates):
                return str(dates[idx] or "")
    return ""


def _fmt_ics_dt(iso_date: str, hhmm: str) -> str:
    return iso_date.replace("-", "") + "T" + hhmm.replace(":", "") + "00"


def export_timetable_ics(
    timetable_bundle: dict[str, Any],
    calendar: dict[str, Any],
    *,
    term_label: str = "",
) -> str:
    """结合教学周历真实日期导出课表（理论+实验）标准 .ics。"""
    label = term_label or str((timetable_bundle or {}).get("term") or "汕大课表")
    lines = _ics_header(f"汕大课表 · {label}")
    dtstamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    courses = list((timetable_bundle or {}).get("courses") or []) + list((timetable_bundle or {}).get("lab_courses") or [])

    for c in courses:
        cname = str(c.get("course_name") or "").strip()
        if not cname:
            continue
        start_t = str(c.get("start_time") or "")
        end_t = str(c.get("end_time") or "")
        if not start_t or not end_t:
            start_t, end_t = sections_to_time_range(c.get("sections") or [])
        if not start_t or not end_t:
            continue
        weekday = int(c.get("weekday") or 0)
        if not (1 <= weekday <= 7):
            continue
        kind_prefix = "[实验] " if c.get("kind") == "lab" else ""
        room = str(c.get("room") or "")
        teacher = str(c.get("teacher") or "")
        desc_parts = []
        if teacher:
            desc_parts.append(f"教师：{teacher}")
        if c.get("section_label"):
            desc_parts.append(f"节次：{c['section_label']}")
        if c.get("week_sec_raw"):
            desc_parts.append(f"原始排课：{c['week_sec_raw']}")
        if c.get("online_info"):
            desc_parts.append(f"网课信息：{c['online_info']}")
        desc = "\n".join(desc_parts)

        for wno in c.get("weeks") or []:
            iso_date = _resolve_week_day_iso(calendar, int(wno), weekday)
            if not iso_date:
                continue
            uid_seed = f"{label}|{c.get('kind')}|{cname}|{wno}|{weekday}|{start_t}|{room}"
            uid = hashlib.sha1(uid_seed.encode("utf-8")).hexdigest()[:20] + "@jw.stu.edu.cn"
            lines.extend([
                "BEGIN:VEVENT",
                f"UID:{uid}",
                f"DTSTAMP:{dtstamp}",
                f"DTSTART;TZID=Asia/Shanghai:{_fmt_ics_dt(iso_date, start_t)}",
                f"DTEND;TZID=Asia/Shanghai:{_fmt_ics_dt(iso_date, end_t)}",
                f"SUMMARY:{_ics_escape(kind_prefix + cname)}",
                f"LOCATION:{_ics_escape(room)}",
                f"DESCRIPTION:{_ics_escape(desc)}",
                "END:VEVENT",
            ])

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def export_exams_ics(exams: list[dict[str, Any]], *, term_label: str = "") -> str:
    """导出考试日程标准 .ics（附 60 分钟提前提醒 VALARM）。"""
    label = term_label or "汕大考试"
    lines = _ics_header(f"汕大考试 · {label}")
    dtstamp = datetime.now().strftime("%Y%m%dT%H%M%S")

    for ex in exams or []:
        s_iso = str(ex.get("start_iso") or "")
        e_iso = str(ex.get("end_iso") or "")
        if not s_iso or not e_iso:
            s_iso, e_iso = _parse_exam_time_span(str(ex.get("exam_time") or ""))
        if not s_iso or not e_iso:
            continue
        cname = str(ex.get("course_name") or "考试").strip()
        room = str(ex.get("room") or "")
        seat = str(ex.get("seat") or "")
        desc_parts = []
        if ex.get("session"):
            desc_parts.append(f"场次：{ex['session']}")
        if seat:
            desc_parts.append(f"座位号：{seat}")
        if ex.get("ticket"):
            desc_parts.append(f"准考证号：{ex['ticket']}")
        if ex.get("teacher"):
            desc_parts.append(f"授课教师：{ex['teacher']}")
        if ex.get("campus"):
            desc_parts.append(f"校区：{ex['campus']}")
        if ex.get("note"):
            desc_parts.append(f"备注：{ex['note']}")
        loc = f"{room}（座位 {seat}）" if (room and seat) else room
        uid_seed = f"exam|{label}|{ex.get('course_code')}|{cname}|{s_iso}|{room}"
        uid = hashlib.sha1(uid_seed.encode("utf-8")).hexdigest()[:20] + "@jw.stu.edu.cn"
        s_ics = s_iso.replace("-", "").replace(":", "")
        e_ics = e_iso.replace("-", "").replace(":", "")
        lines.extend([
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{dtstamp}",
            f"DTSTART;TZID=Asia/Shanghai:{s_ics}",
            f"DTEND;TZID=Asia/Shanghai:{e_ics}",
            f"SUMMARY:{_ics_escape('[考试] ' + cname)}",
            f"LOCATION:{_ics_escape(loc)}",
            f"DESCRIPTION:{_ics_escape(chr(10).join(desc_parts))}",
            "BEGIN:VALARM",
            "TRIGGER:-PT60M",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_ics_escape(f'60分钟后考试：{cname} {loc}')}",
            "END:VALARM",
            "END:VEVENT",
        ])

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


# =========================================================================
# 浮卡与托盘摘要计算（绝不包含分数/GPA）
# =========================================================================

def build_jw_summary(
    timetable_bundle: Optional[dict[str, Any]],
    calendar: Optional[dict[str, Any]],
    exams_bundle: Optional[dict[str, Any]],
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """计算当前教学周、今日下一节课与近期考试倒计时，供悬浮卡片与托盘菜单展示。"""
    cur_dt = now or datetime.now()
    today_iso = cur_dt.strftime("%Y-%m-%d")
    now_hhmm = cur_dt.strftime("%H:%M")

    current_week = 0
    weekday = cur_dt.isoweekday()
    if isinstance(calendar, dict):
        hit = (calendar.get("date_to_week") or {}).get(today_iso)
        if isinstance(hit, dict):
            current_week = int(hit.get("week") or 0)
            weekday = int(hit.get("weekday") or weekday)
    if current_week <= 0 and isinstance(timetable_bundle, dict):
        current_week = int(timetable_bundle.get("current_week") or 0)

    next_class: Optional[dict[str, Any]] = None
    if current_week > 0 and isinstance(timetable_bundle, dict):
        all_courses = list(timetable_bundle.get("courses") or []) + list(timetable_bundle.get("lab_courses") or [])
        todays = [
            c for c in all_courses
            if int(c.get("weekday") or 0) == weekday and current_week in (c.get("weeks") or [])
        ]
        todays.sort(key=lambda c: str(c.get("start_time") or "99:99"))
        for c in todays:
            end_t = str(c.get("end_time") or "")
            if end_t and end_t >= now_hhmm:
                next_class = c
                break

    next_exam: Optional[dict[str, Any]] = None
    days_to_exam: Optional[int] = None
    if isinstance(exams_bundle, dict):
        all_exams = list(exams_bundle.get("exams") or []) + list(exams_bundle.get("in_class_exams") or [])
        upcoming: list[tuple[datetime, dict[str, Any]]] = []
        for ex in all_exams:
            s_iso = str(ex.get("start_iso") or "")
            if not s_iso:
                s_iso, _ = _parse_exam_time_span(str(ex.get("exam_time") or ""))
            if not s_iso:
                continue
            try:
                ex_dt = datetime.fromisoformat(s_iso)
            except ValueError:
                continue
            if ex_dt >= cur_dt - timedelta(hours=2):
                upcoming.append((ex_dt, ex))
        if upcoming:
            upcoming.sort(key=lambda p: p[0])
            ex_dt, next_exam = upcoming[0]
            days_to_exam = (ex_dt.date() - cur_dt.date()).days

    tooltip_lines: list[str] = []
    if current_week > 0:
        if next_class:
            cname = str(next_class.get("course_name") or "")[:18]
            st = str(next_class.get("start_time") or "")
            rm = str(next_class.get("room") or "")
            suffix = f" @ {rm}" if rm else ""
            tooltip_lines.append(f"· 教务系统：第{current_week}周 · 下节 {st} {cname}{suffix}")
        else:
            tooltip_lines.append(f"· 教务系统：第{current_week}周 · 今日已无后续课程")
    elif next_class:
        tooltip_lines.append(
            f"· 教务系统：下节 {next_class.get('start_time', '')} {str(next_class.get('course_name') or '')[:18]}"
        )

    if next_exam is not None and days_to_exam is not None:
        ename = str(next_exam.get("course_name") or "")[:18]
        if days_to_exam <= 0:
            day_txt = "今天"
        elif days_to_exam == 1:
            day_txt = "明天"
        else:
            day_txt = f"{days_to_exam}天后"
        tooltip_lines.append(f"· 近期考试：{ename}（{day_txt}）")

    menu_hint = ""
    if current_week > 0 and next_exam is not None and days_to_exam is not None and 0 <= days_to_exam <= 7:
        menu_hint = f"第{current_week}周·{days_to_exam}天后考" if days_to_exam > 0 else f"第{current_week}周·今日考试"
    elif current_week > 0:
        menu_hint = f"第{current_week}周"
    elif next_exam is not None and days_to_exam is not None and 0 <= days_to_exam <= 7:
        menu_hint = f"{days_to_exam}天后考" if days_to_exam > 0 else "今日考试"

    return {
        "current_week": current_week,
        "next_class": next_class,
        "next_exam": next_exam,
        "days_to_exam": days_to_exam,
        "tooltip_lines": tooltip_lines,
        "menu_hint": menu_hint,
    }


def timetable_needs_selected_backfill(data: Any) -> bool:
    """判断课表快照是否缺少本学期已选课程数据、需要补拉。"""
    if not isinstance(data, dict) or not str(data.get("term") or "").strip():
        return False
    selected = data.get("selected_courses")
    if isinstance(selected, list) and len(selected) > 0:
        return False
    if "selected_courses_loaded" in data:
        return not bool(data.get("selected_courses_loaded"))
    if "selected_courses" not in data:
        return True
    # 兼容旧版预热写坏的快照：含 "selected_courses": [] 但无 loaded 标记
    return bool(data.get("courses") or data.get("lab_courses") or data.get("no_schedule_courses"))


def merge_timetable_snapshot(
    existing: Optional[dict[str, Any]],
    incoming: dict[str, Any],
) -> dict[str, Any]:
    """合并同学期课表快照，防止轻量预热或单接口失败清空已缓存字段。"""
    if not isinstance(incoming, dict):
        return incoming
    merged = dict(incoming)
    if not isinstance(existing, dict):
        return merged
    inc_term = str(merged.get("term") or "").strip()
    ex_term = str(existing.get("term") or "").strip()
    if not inc_term or not ex_term or inc_term != ex_term:
        return merged

    inc_sel_loaded = merged.get("selected_courses_loaded")
    if inc_sel_loaded is None:
        inc_sel = merged.get("selected_courses")
        inc_sel_loaded = isinstance(inc_sel, list) and len(inc_sel) > 0
    if not inc_sel_loaded:
        ex_sel = existing.get("selected_courses")
        if isinstance(ex_sel, list) and len(ex_sel) > 0:
            merged["selected_courses"] = list(ex_sel)
            merged["selected_courses_loaded"] = True
        elif existing.get("selected_courses_loaded") is True:
            merged["selected_courses"] = list(ex_sel) if isinstance(ex_sel, list) else []
            merged["selected_courses_loaded"] = True

    if merged.get("lab_courses_loaded") is False:
        ex_lab = existing.get("lab_courses")
        if isinstance(ex_lab, list) and len(ex_lab) > 0:
            merged["lab_courses"] = list(ex_lab)
            merged["lab_courses_loaded"] = True
        elif existing.get("lab_courses_loaded") is True:
            merged["lab_courses"] = list(ex_lab) if isinstance(ex_lab, list) else []
            merged["lab_courses_loaded"] = True

    if merged.get("changes_loaded") is False:
        ex_chg = existing.get("changes")
        if isinstance(ex_chg, list) and len(ex_chg) > 0:
            merged["changes"] = list(ex_chg)
            merged["changes_loaded"] = True
        elif existing.get("changes_loaded") is True:
            merged["changes"] = list(ex_chg) if isinstance(ex_chg, list) else []
            merged["changes_loaded"] = True

    if merged.get("dashboard_extras_loaded") is False:
        qr_by_key: dict[tuple[str, str], str] = {}
        qr_by_name: dict[str, str] = {}
        for ec in existing.get("courses") or []:
            if not isinstance(ec, dict):
                continue
            qr = str(ec.get("qr_url") or "").strip()
            if not qr:
                continue
            cn = str(ec.get("course_name") or "").strip()
            cg = str(ec.get("class_group") or "").strip()
            if cn:
                qr_by_key[(cn, cg)] = qr
                qr_by_name.setdefault(cn, qr)
        if qr_by_name and isinstance(merged.get("courses"), list):
            new_courses: list[Any] = []
            filled = False
            for mc in merged["courses"]:
                if isinstance(mc, dict) and not str(mc.get("qr_url") or "").strip():
                    cn = str(mc.get("course_name") or "").strip()
                    cg = str(mc.get("class_group") or "").strip()
                    qr = qr_by_key.get((cn, cg)) or qr_by_name.get(cn) or ""
                    if qr:
                        mc_copy = dict(mc)
                        mc_copy["qr_url"] = qr
                        new_courses.append(mc_copy)
                        filled = True
                        continue
                new_courses.append(mc)
            if filled:
                merged["courses"] = new_courses
                merged["dashboard_extras_loaded"] = True

    return merged


# =========================================================================
# HTTP 客户端（CAS SSO 自动认证 + 校外代理/WebVPN 适配）
# =========================================================================

class JwClient:
    """汕头大学强智教务系统只读 HTTP 客户端。"""

    def __init__(self, api=None):
        self.api = api
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._session_epoch = 0
        self._reset_pending = False
        self._close_pending = False
        self.session = requests.Session()
        self.session.trust_env = True
        self.session.verify = False
        self.session.headers.update({"User-Agent": _BROWSER_UA})
        install_sso_bypass_adapter(self.session, api)
        self._logged_user = ""
        self._use_webvpn = False

    def _flush_pending_reset_locked(self) -> int:
        with self._state_lock:
            pending = self._reset_pending
            epoch = self._session_epoch
            self._reset_pending = False
        if pending:
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            self._logged_user = ""
        return epoch

    def _finish_pending_state_locked(self, start_epoch: int):
        with self._state_lock:
            stale = self._session_epoch != start_epoch
            reset_pending = self._reset_pending
            close_pending = self._close_pending
            self._reset_pending = False
            self._close_pending = False
        if stale or reset_pending:
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            self._logged_user = ""
        if close_pending:
            try:
                self.session.close()
            except Exception:
                pass

    def close(self):
        with self._state_lock:
            self._session_epoch += 1
            self._close_pending = True
        self._logged_user = ""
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

    def reset_session(self):
        with self._state_lock:
            self._session_epoch += 1
            self._reset_pending = True
        self._logged_user = ""
        if self._lock.acquire(blocking=False):
            try:
                try:
                    self.session.cookies.clear()
                except Exception:
                    pass
                self._logged_user = ""
                with self._state_lock:
                    self._reset_pending = False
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
            if pst is None or pst.tun_running:
                return None
            if (
                pst.twfid_valid
                and pst.mode in ("campus", "all")
                and (pst.proxy_running or pst.is_effective)
                and pst.proxy_addr
            ):
                addr = pst.proxy_addr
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

    def _req(self, method: str, url: str, *, timeout: float | tuple[float, float] = 15.0, **kwargs) -> requests.Response:
        norm_timeout = _norm_timeout(timeout, connect_cap=5.0)
        if "proxies" not in kwargs:
            px = self._request_proxies()
            if px is not None:
                kwargs["proxies"] = px
        target = url
        if self._use_webvpn:
            vpn_u = self._to_webvpn_url(url)
            if vpn_u:
                target = vpn_u
        try:
            return self.session.request(method, target, timeout=norm_timeout, **kwargs)
        except requests.RequestException:
            if not self._use_webvpn:
                vpn_u = self._to_webvpn_url(url)
                if vpn_u:
                    self._use_webvpn = True
                    return self.session.request(method, vpn_u, timeout=norm_timeout, **kwargs)
            raise

    @staticmethod
    def _decode_resp(resp: requests.Response) -> str:
        raw = getattr(resp, "content", None)
        if isinstance(raw, (bytes, bytearray)) and raw:
            ct = ""
            try:
                ct = str((resp.headers or {}).get("Content-Type") or "").lower()
            except Exception:
                ct = ""
            if "gbk" in ct or "gb2312" in ct or "gb18030" in ct:
                try:
                    return raw.decode("gb18030", errors="replace")
                except Exception:
                    pass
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
        lower = text.lower()
        if "<script" in lower and "<table" not in lower:
            m = re.search(
                r"""href\s*=\s*['"]([^'"]+(?:sso\.stu\.edu\.cn|sso-stu-edu-cn)[^'"]*)['"]""",
                text,
                re.IGNORECASE,
            )
            if m:
                return m.group(1).strip()
        return ""

    @classmethod
    def _is_sso_page(cls, resp: requests.Response, html_text: str) -> bool:
        url = str(getattr(resp, "url", "") or "").lower()
        if "sso.stu.edu.cn" in url or "sso-stu-edu-cn" in url:
            return True
        if "logintoxk" in url or "login.jsp" in url:
            return True
        if 'id="fm1"' in html_text or "id='fm1'" in html_text:
            return True
        if cls._extract_js_sso_redirect(html_text):
            return True
        lower_html = str(html_text or "").lower()
        if len(lower_html) < 4096 and "<table" not in lower_html and ".href" in lower_html and any(
            tok in lower_html for tok in ("sso.stu.edu.cn", "sso-stu-edu-cn", "logintoxk")
        ):
            return True
        if "请先登录" in html_text and "jsxsd" in url:
            return True
        if "登录已超时" in html_text or ("用户登录" in html_text and "LoginToXk" in html_text):
            return True
        return False

    def _login_locked(self, username: str, password: str):
        sso_user = _norm_user(username)
        if not sso_user or not password:
            raise JwSystemError("请先在主程序设置中配置校园网或 WebVPN 账号密码。")
        self.session.cookies.clear()
        self._logged_user = ""

        r = self._req("GET", f"{JW_BASE_URL}/", timeout=15.0, allow_redirects=True)
        text = self._decode_resp(r)
        form = None
        if self._is_sso_page(r, text):
            js_sso_url = self._extract_js_sso_redirect(text)
            if js_sso_url:
                r = self._req("GET", js_sso_url, timeout=15.0, allow_redirects=True)
                text = self._decode_resp(r)

            if self._is_sso_page(r, text):
                soup = BeautifulSoup(text, "lxml")
                form = soup.find("form", id="fm1")
            if form is None:
                r = self._req("GET", JW_CAS_LOGIN_URL, timeout=15.0, allow_redirects=True)
                text = self._decode_resp(r)
                if self._is_sso_page(r, text):
                    soup = BeautifulSoup(text, "lxml")
                    form = soup.find("form", id="fm1")

        if form is None:
            # 空 Cookie 仍意外进入已登录页或未取到表单时，强制带 renew=true 重新认证，绝不盲信外部会话
            self.session.cookies.clear()
            renew_url = f"{JW_CAS_LOGIN_URL}{'&' if '?' in JW_CAS_LOGIN_URL else '?'}renew=true"
            r = self._req("GET", renew_url, timeout=15.0, allow_redirects=True)
            text = self._decode_resp(r)
            if self._is_sso_page(r, text):
                soup = BeautifulSoup(text, "lxml")
                form = soup.find("form", id="fm1")

        if form is None:
            if not self._is_sso_page(r, text):
                raise JwSystemError(
                    "检测到代理或统一认证会话自动接管了登录态，无法以当前所选账号登录教务系统，请检查 WebVPN 代理 SSO 同步设置后重试。"
                )
            raise JwSystemError("未找到 STU 统一认证登录表单，可能网络不可达或认证页变更。")

        action = form.get("action") or r.url
        login_url = urljoin(r.url or "https://sso.stu.edu.cn/login", action)
        payload = {
            inp["name"]: inp.get("value", "")
            for inp in form.find_all("input")
            if inp.get("name")
        }
        payload["username"] = sso_user
        payload["password"] = password

        r2 = self._req("POST", login_url, data=payload, timeout=15.0, allow_redirects=True)
        text2 = self._decode_resp(r2)
        if self._is_sso_page(r2, text2):
            raise JwSystemError("教务系统 SSO 登录未通过，请检查账号密码是否正确。")
        if r2.status_code != 200:
            raise JwSystemError(f"教务系统返回异常状态码 HTTP {r2.status_code}")
        self._logged_user = sso_user

    def _request_authed_html_locked(
        self,
        method: str,
        url: str,
        username: str,
        password: str,
        *,
        timeout: float = 15.0,
        params: Optional[dict] = None,
        data: Optional[dict] = None,
    ) -> str:
        sso_user = _norm_user(username)
        if self._logged_user != sso_user:
            self._login_locked(username, password)

        r = self._req(method, url, timeout=timeout, allow_redirects=True, params=params, data=data)
        html = self._decode_resp(r)
        if self._is_sso_page(r, html):
            self._logged_user = ""
            self._login_locked(username, password)
            r = self._req(method, url, timeout=timeout, allow_redirects=True, params=params, data=data)
            html = self._decode_resp(r)
            if self._is_sso_page(r, html):
                raise JwSystemError("教务系统会话已失效，重新登录后仍无法访问页面。")
        if r.status_code != 200:
            raise JwSystemError(f"请求教务系统失败（HTTP {r.status_code}）")
        return html

    def fetch_timetable_bundle(
        self,
        username: str,
        password: str,
        term: str = "",
        *,
        include_lab: bool = True,
        include_changes: bool = True,
        include_dashboard_extras: bool = True,
        include_selected: bool = True,
    ) -> dict[str, Any]:
        """拉取学期理论课表、教学周历，并按需附加实验课表、调停课、已选课程与二维码信息。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                if term:
                    kb_html = self._request_authed_html_locked(
                        "POST",
                        JW_TIMETABLE_URL,
                        username,
                        password,
                        data={"xnxq01id": term, "zc": "", "kbjcmsid": DEFAULT_TIME_MODE_ID},
                    )
                else:
                    kb_html = self._request_authed_html_locked("GET", JW_TIMETABLE_URL, username, password)
                tt = parse_timetable_page(kb_html)
                active_term = term or tt.get("term") or ""

                if active_term:
                    cal_html = self._request_authed_html_locked(
                        "GET", JW_CALENDAR_URL, username, password, params={"xnxq01id": active_term}
                    )
                else:
                    cal_html = self._request_authed_html_locked("GET", JW_CALENDAR_URL, username, password)
                calendar = parse_calendar_page(cal_html)
                if not active_term:
                    active_term = calendar.get("term") or ""

                current_week = 0
                week_monday = ""
                dashboard_extras_loaded = False
                if include_dashboard_extras:
                    try:
                        dash_html = self._request_authed_html_locked(
                            "GET", JW_DASHBOARD_URL, username, password, timeout=10.0
                        )
                        dmeta = parse_dashboard_meta(dash_html)
                        current_week = int(dmeta.get("current_week") or 0)
                        week_monday = str(dmeta.get("week_monday") or "")
                        if current_week > 0 and week_monday:
                            load_html = self._request_authed_html_locked(
                                "GET",
                                JW_DASHBOARD_KB_URL,
                                username,
                                password,
                                timeout=10.0,
                                params={
                                    "rq": week_monday,
                                    "sjmsValue": tt.get("time_mode") or DEFAULT_TIME_MODE_ID,
                                    "xnxqid": active_term,
                                    "xswk": "false",
                                },
                            )
                            extras = parse_dashboard_kb_extras(load_html)
                            for c in tt.get("courses") or []:
                                ex = extras.get(str(c.get("course_name") or ""))
                                if ex and not c.get("qr_url"):
                                    c["qr_url"] = ex.get("qr_url") or ""
                        dashboard_extras_loaded = True
                    except Exception:
                        dashboard_extras_loaded = False

                # 若教学周历匹配今天日期则优先采用精确周次
                today_iso = date.today().isoformat()
                cal_hit = (calendar.get("date_to_week") or {}).get(today_iso)
                if isinstance(cal_hit, dict) and cal_hit.get("week"):
                    current_week = int(cal_hit["week"])

                lab_courses: list[dict[str, Any]] = []
                lab_courses_loaded = False
                if include_lab and active_term:
                    try:
                        lab_html = self._request_authed_html_locked(
                            "GET",
                            JW_LAB_TIMETABLE_URL,
                            username,
                            password,
                            params={"a": "1", "qsskz": "1", "zzskz": "20", "xnxq01id": active_term, "zc": ""},
                        )
                        lab_courses = parse_lab_timetable_page(lab_html)
                        lab_courses_loaded = True
                    except Exception:
                        lab_courses = []
                        lab_courses_loaded = False

                changes: list[dict[str, str]] = []
                changes_loaded = False
                if include_changes and active_term:
                    try:
                        chg_html = self._request_authed_html_locked(
                            "POST",
                            JW_CHANGES_LIST_URL,
                            username,
                            password,
                            data={"xnxqid": active_term},
                        )
                        changes = parse_schedule_changes_page(chg_html)
                        changes_loaded = True
                    except Exception:
                        changes = []
                        changes_loaded = False

                selected_courses: list[dict[str, Any]] = []
                selected_courses_loaded = False
                if include_selected and active_term:
                    try:
                        sel_html = self._request_authed_html_locked(
                            "POST",
                            JW_SELECTED_COURSES_LIST_URL,
                            username,
                            password,
                            data={"xnxqid": active_term},
                        )
                        selected_courses = parse_selected_courses_list(sel_html)
                        selected_courses_loaded = bool(selected_courses) or ("<table" in str(sel_html or "").lower())
                    except Exception:
                        selected_courses = []
                        selected_courses_loaded = False

                return {
                    "term": active_term,
                    "terms": tt.get("terms") or calendar.get("terms") or [],
                    "time_mode": tt.get("time_mode") or DEFAULT_TIME_MODE_ID,
                    "week_options": tt.get("week_options") or [],
                    "current_week": current_week,
                    "courses": tt.get("courses") or [],
                    "lab_courses": lab_courses,
                    "lab_courses_loaded": lab_courses_loaded,
                    "remarks": tt.get("remarks") or [],
                    "no_schedule_courses": tt.get("no_schedule_courses") or [],
                    "changes": changes,
                    "changes_loaded": changes_loaded,
                    "selected_courses": selected_courses,
                    "selected_courses_loaded": selected_courses_loaded,
                    "dashboard_extras_loaded": dashboard_extras_loaded,
                    "calendar": calendar,
                    "cached_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_selected_courses(self, username: str, password: str, term: str) -> list[dict[str, Any]]:
        """拉取指定学期的选课结果清单（POST /jsxsd/xkgl/loadXsxkjgList）。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                html = self._request_authed_html_locked(
                    "POST",
                    JW_SELECTED_COURSES_LIST_URL,
                    username,
                    password,
                    data={"xnxqid": term},
                    timeout=20.0,
                )
                items = parse_selected_courses_list(html)
                if not items and "<table" not in str(html or "").lower():
                    raise JwSystemError("未获取到有效选课结果表格")
                return items
            finally:
                self._finish_pending_state_locked(start_epoch)

    def query_course_catalog(
        self,
        username: str,
        password: str,
        query: str = "",
        *,
        kkdw: str = "",
        page_index: int = 1,
    ) -> dict[str, Any]:
        """串行查询单页全校课程信息（kcxx_list.jsp 不支持同会话并发查询，必须逐请求加锁）。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                html = self._request_authed_html_locked(
                    "POST",
                    JW_COURSE_CATALOG_URL,
                    username,
                    password,
                    data={
                        "kkdw": str(kkdw or ""),
                        "kcxx": str(query or ""),
                        "kcfzrmc": "",
                        "pageIndex": str(max(1, int(page_index))),
                    },
                    timeout=25.0,
                )
                return parse_course_catalog_page(html)
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_course_catalog_for_codes(
        self,
        username: str,
        password: str,
        codes: Iterable[str],
        *,
        on_item=None,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[str, dict[str, Any]]:
        """按课程编号串行逐门补齐课程信息（每门单独获取锁，便于交互请求穿插）。"""
        seen: set[str] = set()
        unique_codes: list[str] = []
        for raw in codes or ():
            ck = str(raw or "").strip().upper()
            if ck and ck not in seen:
                seen.add(ck)
                unique_codes.append(ck)

        found: dict[str, dict[str, Any]] = {}
        for ck in unique_codes:
            if cancel_event is not None and cancel_event.is_set():
                break
            parsed = self.query_course_catalog(username, password, ck, page_index=1)
            page_items = list(parsed.get("items") or [])
            matched = next(
                (it for it in page_items if str(it.get("code") or "").strip().upper() == ck),
                None,
            )
            if matched is not None:
                found[ck] = matched
            if callable(on_item):
                on_item(ck, matched, page_items)
        return found

    def sync_course_catalog_pages(
        self,
        username: str,
        password: str,
        *,
        start_page: int = 1,
        max_pages: Optional[int] = None,
        on_page=None,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[str, Any]:
        """串行分页同步全校课程目录（每页单独获取锁，支持断点续传与取消）。"""
        page = max(1, int(start_page))
        total_pages = 0
        total_count = 0
        fetched_items = 0
        pages_done = 0
        cancelled = False

        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            if max_pages is not None and pages_done >= int(max_pages):
                break
            if total_pages > 0 and page > total_pages:
                break

            parsed = self.query_course_catalog(username, password, "", kkdw="", page_index=page)
            items = list(parsed.get("items") or [])
            if parsed.get("total_pages", 0) > 0:
                total_pages = int(parsed["total_pages"])
            if parsed.get("total_count", 0) > 0:
                total_count = int(parsed["total_count"])
            if not items:
                break

            fetched_items += len(items)
            pages_done += 1
            if callable(on_page):
                on_page(page, total_pages, total_count, items)

            page += 1
            if total_pages > 0 and page > total_pages:
                break

        complete = (not cancelled) and (total_pages > 0) and (page > total_pages)
        return {
            "cancelled": cancelled,
            "complete": complete,
            "last_page": page - 1,
            "next_page": 1 if complete else max(1, page),
            "total_pages": total_pages,
            "total_count": total_count,
            "pages_done": pages_done,
            "fetched_items": fetched_items,
        }

    def fetch_course_detail(self, username: str, password: str, jx02id: str) -> dict[str, Any]:
        """按 jx02id 拉取课程「查看」详情页（含全英、难易度、先修课与简介）。"""
        cid = str(jx02id or "").strip()
        if not cid:
            raise JwSystemError("缺少课程内部编号（jx02id）。")
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                html = self._request_authed_html_locked(
                    "GET",
                    JW_COURSE_DETAIL_URL,
                    username,
                    password,
                    params={"id": cid},
                    timeout=20.0,
                )
                return parse_course_detail_page(html)
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_course_syllabi(self, username: str, password: str, jx02id: str) -> list[dict[str, str]]:
        """按 jx02id 拉取课程教学大纲列表。"""
        cid = str(jx02id or "").strip()
        if not cid:
            raise JwSystemError("缺少课程内部编号（jx02id）。")
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                html = self._request_authed_html_locked(
                    "GET",
                    JW_COURSE_SYLLABUS_LIST_URL,
                    username,
                    password,
                    params={"jx02id": cid},
                    timeout=20.0,
                )
                return parse_course_syllabus_list(html)
            finally:
                self._finish_pending_state_locked(start_epoch)

    def download_course_syllabus(self, username: str, password: str, jx02id: str, fjid: str) -> bytes:
        """下载官方教学大纲 PDF 字节（如会话过期返回登录 HTML 则自动重登一次）。"""
        cid = str(jx02id or "").strip()
        fid = str(fjid or "").strip()
        if not cid or not fid:
            raise JwSystemError("缺少教学大纲下载参数。")
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                sso_user = _norm_user(username)
                if self._logged_user != sso_user:
                    self._login_locked(username, password)
                params = {"id": cid, "fjid": fid}
                r = self._req("GET", JW_COURSE_SYLLABUS_DOWNLOAD_URL, params=params, timeout=30.0, allow_redirects=True)
                ct = str((r.headers or {}).get("Content-Type") or "").lower()
                if "text/html" in ct and self._is_sso_page(r, self._decode_resp(r)):
                    self._logged_user = ""
                    self._login_locked(username, password)
                    r = self._req("GET", JW_COURSE_SYLLABUS_DOWNLOAD_URL, params=params, timeout=30.0, allow_redirects=True)
                    ct = str((r.headers or {}).get("Content-Type") or "").lower()
                if r.status_code != 200 or not r.content:
                    raise JwSystemError(f"下载教学大纲失败（HTTP {r.status_code}）")
                if "text/html" in ct and self._is_sso_page(r, self._decode_resp(r)):
                    raise JwSystemError("教务系统会话已失效，无法下载教学大纲。")
                return bytes(r.content)
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_qr_image_bytes(self, username: str, password: str, qr_path: str) -> bytes:
        """拉取课程二维码图片字节（仅限 jw.stu.edu.cn 同源相对路径或完整 URL）。"""
        raw = str(qr_path or "").strip()
        if not raw:
            raise JwSystemError("无效的二维码地址。")
        target = urljoin(JW_BASE_URL, raw)
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                sso_user = _norm_user(username)
                if self._logged_user != sso_user:
                    self._login_locked(username, password)
                r = self._req("GET", target, timeout=12.0, allow_redirects=True)
                if r.status_code != 200 or not r.content:
                    raise JwSystemError(f"拉取课程二维码失败（HTTP {r.status_code}）")
                return bytes(r.content)
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_grades_bundle(self, username: str, password: str) -> dict[str, Any]:
        """拉取全部课程成绩、筛选下拉选项与等级考试成绩。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                q_html = self._request_authed_html_locked("GET", JW_GRADES_QUERY_URL, username, password)
                options = parse_grades_query_options(q_html)
                list_html = self._request_authed_html_locked(
                    "GET",
                    JW_GRADES_LIST_URL,
                    username,
                    password,
                    params={
                        "kksj": "",
                        "kcxz": "",
                        "kcsx": "",
                        "kcmc": "",
                        "xsfs": "all",
                        "zylx": "0",
                    },
                )
                grades = parse_grades_list(list_html)
                level_html = self._request_authed_html_locked("GET", JW_LEVEL_EXAMS_URL, username, password)
                level_exams = parse_level_exams_list(level_html)
                return {
                    "options": options,
                    "grades": grades,
                    "level_exams": level_exams,
                    "cached_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_exams_bundle(self, username: str, password: str, term: str = "") -> dict[str, Any]:
        """拉取指定或默认学期的统一考试与随堂考试安排。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                q_html = self._request_authed_html_locked("GET", JW_EXAMS_QUERY_URL, username, password)
                soup = BeautifulSoup(q_html, "lxml")
                terms, sel_term = _parse_select_options(soup, "xnxqid")
                active_term = term or sel_term
                list_html = self._request_authed_html_locked(
                    "POST",
                    JW_EXAMS_LIST_URL,
                    username,
                    password,
                    data={"xqlbmc": "", "xnxqid": active_term, "xqlb": ""},
                )
                exams = parse_exams_list(list_html, in_class=False)

                in_class_exams: list[dict[str, Any]] = []
                try:
                    stk_html = self._request_authed_html_locked(
                        "POST",
                        JW_INCLASS_EXAMS_LIST_URL,
                        username,
                        password,
                        data={"xqlbmc": "", "xnxqid": active_term, "xqlb": ""},
                    )
                    in_class_exams = parse_exams_list(stk_html, in_class=True)
                except Exception:
                    in_class_exams = []

                return {
                    "term": active_term,
                    "terms": terms,
                    "exams": exams,
                    "in_class_exams": in_class_exams,
                    "cached_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_progress_bundle(self, username: str, password: str) -> dict[str, Any]:
        """按需拉取培养方案学业进度（topyfajd 超时或空则自动回退审核报告），并附加执行计划。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                progress: Optional[dict[str, Any]] = None
                try:
                    pg_html = self._request_authed_html_locked(
                        "GET", JW_PROGRESS_URL, username, password, timeout=25.0
                    )
                    parsed = parse_progress_topyfajd(pg_html)
                    if parsed.get("categories") or parsed.get("required_total", 0) > 0:
                        progress = parsed
                except Exception:
                    progress = None

                if progress is None:
                    idx_html = self._request_authed_html_locked(
                        "GET", JW_AUDIT_INDEX_URL, username, password, timeout=15.0
                    )
                    soup = BeautifulSoup(idx_html, "lxml")
                    form = soup.find("form", id="Form1") or soup.find("form")
                    payload: dict[str, str] = {}
                    if form is not None:
                        for inp in form.find_all("input"):
                            nm = inp.get("name")
                            if nm:
                                payload[nm] = str(inp.get("value") or "")
                    aud_html = self._request_authed_html_locked(
                        "POST", JW_AUDIT_LIST_URL, username, password, data=payload, timeout=20.0
                    )
                    progress = parse_progress_audit(aud_html)

                plan: list[dict[str, str]] = []
                try:
                    plan_html = self._request_authed_html_locked(
                        "GET", JW_PLAN_URL, username, password, timeout=20.0
                    )
                    plan = parse_training_plan(plan_html)
                except Exception:
                    plan = []

                progress["plan"] = plan
                progress["cached_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                return progress
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_warmup_summary(self, username: str, password: str) -> dict[str, Any]:
        """启动轻量预热：拉取当前课表 + 教学周历 + 已选课程 + 考试安排（绝不请求耗时 10s 的培养方案）。"""
        tt = self.fetch_timetable_bundle(
            username,
            password,
            term="",
            include_lab=False,
            include_changes=False,
            include_dashboard_extras=False,
            include_selected=True,
        )
        exams = self.fetch_exams_bundle(username, password, term=tt.get("term") or "")
        summary = build_jw_summary(tt, tt.get("calendar") or {}, exams)
        return {
            "term": tt.get("term") or "",
            "timetable": tt,
            "exams": exams,
            "summary": summary,
        }

    def resolve_web_url(self, target_url: str = JW_HOME_URL) -> str:
        """根据当前网络环境决定直接打开原网址还是走 WebVPN 跳转链接。"""
        api = self.api
        if api is not None:
            try:
                env = api.get_network_env() if callable(getattr(api, "get_network_env", None)) else {}
                if env.get("in_proxy_mode"):
                    pst = api.get_proxy_status() if callable(getattr(api, "get_proxy_status", None)) else None
                    if pst is not None and pst.is_effective:
                        return target_url
                if not env.get("on_campus", True):
                    return get_vpn_url(target_url)
            except Exception:
                pass
        return target_url
