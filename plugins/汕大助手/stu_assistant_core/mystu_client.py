"""汕头大学 MYSTU（my.stu.edu.cn v3 + Moodle 校园课程平台）纯 Python 只读客户端、解析器、缓存、通知、下载与日历导出。"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import threading
import time
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
import requests
import urllib3

from src.network_mode import install_sso_bypass_adapter
from src.touda import get_vpn_url
from . import PLUGIN_CFG as _DEFAULT_PLUGIN_CFG, PLUGIN_PATH, config_store

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# 允许测试通过 patch mystu_client.PLUGIN_CFG 隔离配置
PLUGIN_CFG: Path = _DEFAULT_PLUGIN_CFG

MYSTU_BASE_URL = "https://my.stu.edu.cn"
MYSTU_V3_URL = f"{MYSTU_BASE_URL}/v3"
MYSTU_CAS_LOGIN_URL = "https://sso.stu.edu.cn/login?service=https%3A%2F%2Fmy.stu.edu.cn%2Fv3%2F"
MYSTU_VALIDATE_URL = f"{MYSTU_V3_URL}/services/api/user/validate?ver=1.1"
MYSTU_INIT_URL = f"{MYSTU_V3_URL}/services/api/user/init"
MYSTU_COURSES_URL = f"{MYSTU_V3_URL}/services/api/course/query?lang=zh-CN"
MYSTU_POSTS_ALL_URL = f"{MYSTU_V3_URL}/services/api/post/byCourse"
MYSTU_POSTS_GROUP_URL = f"{MYSTU_V3_URL}/services/api/post/byCourseGroupId"
MYSTU_FILE_SHOW_URL = f"{MYSTU_V3_URL}/services/openapi/v1/file/show"
MYSTU_POST_WEB_URL = f"{MYSTU_V3_URL}/discussion/index.jsp#/discussion/post"

MOODLE_BASE_URL = f"{MYSTU_BASE_URL}/courses/campus"
MOODLE_MY_URL = f"{MOODLE_BASE_URL}/my/"
MOODLE_COURSE_URL = f"{MOODLE_BASE_URL}/course/view.php"
MOODLE_GRADE_USER_URL = f"{MOODLE_BASE_URL}/grade/report/user/index.php"

MYSTU_WEB_SHORTCUTS: tuple[tuple[str, str], ...] = (
    ("MYSTU 首页", f"{MYSTU_V3_URL}/discussion/index.jsp#/my-courses"),
    ("Moodle 校园课程", MOODLE_MY_URL),
    ("校园活动广场", f"{MYSTU_V3_URL}/event/"),
    ("SLC 互助学习中心", f"{MYSTU_BASE_URL}/slc/front/index.jsp"),
    ("MYSTU 个人档案", f"{MYSTU_V3_URL}/profile"),
)

VALID_POLL_MINUTES: tuple[int, ...] = (0, 15, 30, 60)
DEFAULT_POLL_MINUTES = 30
_LOG_MAX_LEN = 40
_ALERTED_DUE_MAX_LEN = 200

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_V3_AJAX_HEADERS = {
    "X-Requested-With": "XMLHttpRequest",
    "Accept": "application/json, text/plain, */*",
}


class MystuSystemError(Exception):
    """MYSTU / Moodle 登录、网络或解析异常。"""


# =========================================================================
# 通用工具、配置、基线差分与隐私安全通知日志
# =========================================================================

def _clean_text(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"\s+", " ", str(val).replace("\xa0", " ")).strip()


def _html_to_text(html_fragment: Any) -> str:
    raw = str(html_fragment or "").strip()
    if not raw:
        return ""
    if "<" not in raw and "&" not in raw:
        return re.sub(r"\r\n?", "\n", raw).strip()
    soup = BeautifulSoup(raw, "lxml")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for p in soup.find_all(["p", "div", "li"]):
        p.append("\n")
    text = soup.get_text()
    lines = [re.sub(r"[ \t\xa0]+", " ", ln).strip() for ln in text.splitlines()]
    compact: list[str] = []
    for ln in lines:
        if ln or (compact and compact[-1]):
            compact.append(ln)
    return "\n".join(compact).strip()


def _safe_float(val: Any, default: float | None = None) -> float | None:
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


def _default_download_dir() -> str:
    return str(Path.home() / "Documents" / "MYSTU课件")


def _get_poll_minutes(cfg_path: Path | None = None) -> int:
    try:
        raw = config_store.get_cfg(
            "mystu", "poll_minutes", DEFAULT_POLL_MINUTES, cfg_path=_resolve_cfg_path(cfg_path)
        )
        val = int(raw if raw is not None else DEFAULT_POLL_MINUTES)
        return val if val in VALID_POLL_MINUTES else DEFAULT_POLL_MINUTES
    except Exception:
        return DEFAULT_POLL_MINUTES


def _set_poll_minutes(minutes: int, cfg_path: Path | None = None):
    val = int(minutes) if int(minutes) in VALID_POLL_MINUTES else DEFAULT_POLL_MINUTES
    config_store.set_cfg("mystu", "poll_minutes", val, cfg_path=_resolve_cfg_path(cfg_path))


def _get_download_dir(cfg_path: Path | None = None) -> str:
    try:
        raw = str(config_store.get_cfg("mystu", "download_dir", "", cfg_path=_resolve_cfg_path(cfg_path)) or "").strip()
        return raw if raw else _default_download_dir()
    except Exception:
        return _default_download_dir()


def _set_download_dir(path_str: str, cfg_path: Path | None = None):
    cleaned = str(path_str or "").strip()
    config_store.set_cfg("mystu", "download_dir", cleaned, cfg_path=_resolve_cfg_path(cfg_path))


def _get_privacy_hidden(cfg_path: Path | None = None) -> bool:
    path = _resolve_cfg_path(cfg_path)
    try:
        val = config_store.get_cfg("mystu", "privacy_hidden", None, cfg_path=path)
        if val is None:
            val = config_store.get_cfg("jw", "privacy_hidden", False, cfg_path=path)
        return bool(val)
    except Exception:
        return False


def _set_privacy_hidden(hidden: bool, cfg_path: Path | None = None):
    config_store.set_cfg("mystu", "privacy_hidden", bool(hidden), cfg_path=_resolve_cfg_path(cfg_path), fsync=False)


def _get_key_baseline(account: str, prefix: str, cfg_path: Path | None = None) -> tuple[bool, set[str]]:
    path = _resolve_cfg_path(cfg_path)
    h = _account_hash(account)
    inited = bool(config_store.get_cfg("mystu", f"{prefix}_init_{h}", False, cfg_path=path))
    keys = config_store.load_json_list("mystu", f"{prefix}_keys_{h}", cfg_path=path)
    return inited, {str(k) for k in keys if str(k).strip()}


def _save_key_baseline(account: str, prefix: str, keys: Iterable[str], cfg_path: Path | None = None):
    path = _resolve_cfg_path(cfg_path)
    h = _account_hash(account)
    clean_keys = sorted({str(k) for k in keys if str(k).strip()})
    config_store.set_cfg_many(
        {
            "mystu": {
                f"{prefix}_init_{h}": True,
                f"{prefix}_keys_{h}": json.dumps(clean_keys, ensure_ascii=False),
            }
        },
        cfg_path=path,
        fsync=False,
    )


def diff_new_assignments(
    account: str,
    assignments: list[dict[str, Any]],
    cfg_path: Path | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """比对新发布作业；首次调用仅静默建基线，不触发提醒。"""
    valid = [a for a in (assignments or []) if str(a.get("key") or "").strip()]
    cur_keys = {str(a["key"]) for a in valid}
    inited, known = _get_key_baseline(account, "assign", cfg_path=cfg_path)
    if not inited:
        _save_key_baseline(account, "assign", cur_keys, cfg_path=cfg_path)
        return False, []
    fresh = [a for a in valid if str(a["key"]) not in known]
    if fresh:
        _save_key_baseline(account, "assign", known | cur_keys, cfg_path=cfg_path)
    return True, fresh


def diff_due_soon_assignments(
    account: str,
    assignments: list[dict[str, Any]],
    now: Optional[datetime] = None,
    cfg_path: Path | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """筛出未提交且未逾期的临近截止作业（48h / 24h 分阶段去重提醒）。"""
    cur_dt = now or datetime.now()
    path = _resolve_cfg_path(cfg_path)
    h = _account_hash(account)
    alerted_list = config_store.load_json_list("mystu", f"due_alerted_{h}", cfg_path=path)
    alerted = {str(k) for k in alerted_list if str(k).strip()}

    triggers: list[tuple[str, dict[str, Any]]] = []
    new_alert_keys: list[str] = []

    for raw in assignments or []:
        item = normalize_assignment_status(raw, now=cur_dt)
        if not item.get("is_active_pending"):
            continue
        hours = item.get("hours_left")
        if hours is None or hours < 0 or hours > 48.0:
            continue
        key = str(item.get("key") or "").strip()
        if not key:
            continue
        stage = "24h" if hours <= 24.0 else "48h"
        token = f"{key}|{stage}"
        if token in alerted:
            continue
        alerted.add(token)
        new_alert_keys.append(token)
        triggers.append((stage, item))

    if new_alert_keys:
        merged = list(alerted_list) + new_alert_keys
        config_store.save_json_list(
            "mystu",
            f"due_alerted_{h}",
            merged,
            max_len=_ALERTED_DUE_MAX_LEN,
            cfg_path=path,
            fsync=False,
        )
    return triggers


def diff_new_posts(
    account: str,
    posts: list[dict[str, Any]],
    cfg_path: Path | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """比对新课程讨论动态；首次调用仅静默建基线。"""
    valid = [p for p in (posts or []) if str(p.get("id") or "").strip()]
    cur_keys = {str(p["id"]) for p in valid}
    inited, known = _get_key_baseline(account, "post", cfg_path=cfg_path)
    if not inited:
        _save_key_baseline(account, "post", cur_keys, cfg_path=cfg_path)
        return False, []
    fresh = [p for p in valid if str(p["id"]) not in known]
    if fresh:
        _save_key_baseline(account, "post", known | cur_keys, cfg_path=cfg_path)
    return True, fresh


def _load_notify_log(cfg_path: Path | None = None) -> list[dict]:
    items = config_store.load_json_list("notify", "mystu_log_json", cfg_path=_resolve_cfg_path(cfg_path))
    return [it for it in items if isinstance(it, dict)]


def _append_notify_log(entries: list[dict], cfg_path: Path | None = None):
    if not entries:
        return
    path = _resolve_cfg_path(cfg_path)
    cur = _load_notify_log(cfg_path=path)
    # 严禁写入任何成绩/分数/百分比字段
    sanitized = []
    for it in entries:
        sanitized.append({
            "time": str(it.get("time") or time.strftime("%Y-%m-%d %H:%M:%S")),
            "title": str(it.get("title") or "MYSTU 提醒"),
            "sub": str(it.get("sub") or ""),
            "kind": str(it.get("kind") or "info"),
            "count": int(it.get("count") or 0),
        })
    cur.extend(sanitized)
    config_store.save_json_list("notify", "mystu_log_json", cur, max_len=_LOG_MAX_LEN, cfg_path=path, fsync=False)


# =========================================================================
# 按账号哈希隔离的离线 JSON 快照存储
# =========================================================================

def _file_stat_sig(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


class MystuSnapshotStore:
    """将 MYSTU 只读快照原子持久化到 config/stu_assistant_cache/mystu/<hash>/。

    采用内存缓存 + 分离锁 + 合并式后台写入线程，消除 UI 线程同步落盘与锁竞争。
    """

    def __init__(self, api=None, base_dir: Path | None = None):
        if base_dir is not None:
            self.base_dir = Path(base_dir)
        else:
            cfg_dir = getattr(api, "CFG_DIR", "") if api is not None else ""
            if isinstance(cfg_dir, (str, Path)) and str(cfg_dir).strip():
                self.base_dir = Path(cfg_dir) / "stu_assistant_cache" / "mystu"
            else:
                self.base_dir = PLUGIN_PATH / ".cache" / "mystu"
        self._mem_lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._lock = self._io_lock  # 兼容旧引用
        self._snap_cache: dict[tuple[str, str], tuple[Optional[tuple[int, int]], dict[str, Any]]] = {}
        self._snap_tokens: dict[tuple[str, str], int] = {}
        self._write_seq = 0
        self._writer_cond = threading.Condition(self._mem_lock)
        self._pending_snaps: dict[tuple[str, str], tuple[Path, dict[str, Any], int]] = {}
        self._writer_thread: Optional[threading.Thread] = None
        self._writer_busy = False

    def _ensure_writer_started(self):
        with self._writer_cond:
            t = self._writer_thread
            if t is not None and t.is_alive():
                return
            t = threading.Thread(target=self._writer_loop, name="mystu_snapshot_writer", daemon=True)
            self._writer_thread = t
            t.start()

    def _writer_loop(self):
        while True:
            with self._writer_cond:
                while not self._pending_snaps:
                    self._writer_busy = False
                    self._writer_cond.notify_all()
                    if not self._writer_cond.wait(timeout=5.0):
                        if not self._pending_snaps:
                            self._writer_thread = None
                            return
                self._writer_busy = True
                snaps_batch = list(self._pending_snaps.items())
                self._pending_snaps.clear()

            for ck, (target, data, tok) in snaps_batch:
                sig = self._write_json_atomic(target, data)
                if sig is not None:
                    with self._mem_lock:
                        if self._snap_tokens.get(ck) == tok:
                            cur = self._snap_cache.get(ck)
                            if cur is not None:
                                self._snap_cache[ck] = (sig, cur[1])

    def _write_json_atomic(self, target: Path, data: dict[str, Any]) -> Optional[tuple[int, int]]:
        tmp = target.with_suffix(".json.tmp")
        with self._io_lock:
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
            while self._pending_snaps or self._writer_busy:
                if self._pending_snaps and (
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
        sig = self._write_json_atomic(target, data)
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
        with self._mem_lock:
            entry = self._snap_cache.get(ck)
            cur_tok = self._snap_tokens.get(ck, 0)
        if entry is not None:
            sig, cached_data = entry
            if sig is None or _file_stat_sig(target) == sig:
                return dict(cached_data)

        with self._io_lock:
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
        with self._mem_lock:
            if self._snap_tokens.get(ck, 0) == cur_tok:
                self._snap_cache[ck] = (sig_disk, raw)
        return dict(raw)

    def list_keys(self, account: str) -> list[str]:
        if not account:
            return []
        acc_dir = self._account_dir(account)
        with self._io_lock:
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
        with self._io_lock:
            if not acc_dir.is_dir():
                return 0
            for p in acc_dir.glob("*.json"):
                try:
                    p.unlink()
                    removed += 1
                except Exception:
                    pass
        return removed


# =========================================================================
# 时间、文件名、路径与课程匹配工具
# =========================================================================

def term_label_from_key(term_key: str, moodle_title: str = "") -> str:
    """将 2026-1 转为 2026秋（若 Moodle 标题含 [2026秋] 前缀则优先使用）。"""
    m_title = re.match(r"^\s*\[([^\]]+)\]", str(moodle_title or ""))
    if m_title:
        return _clean_text(m_title.group(1))
    m = re.match(r"^(\d{4})-(\d+)$", str(term_key or "").strip())
    if not m:
        return str(term_key or "未知学期")
    year = int(m.group(1))
    sem = int(m.group(2))
    if sem == 1:
        return f"{year}秋"
    if sem == 2:
        return f"{year + 1}春"
    if sem == 3:
        return f"{year + 1}夏"
    return f"{year}-{sem}"


def parse_cn_datetime(text: str) -> Optional[datetime]:
    """解析 Moodle 中文或 ISO 日期时间（如 '2026年11月28日 星期六 00:00'）。"""
    s = _clean_text(text)
    if not s or s in ("-", "--"):
        return None
    m = re.search(
        r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日(?:\s*星期[一二三四五六日天])?\s*(\d{1,2}):(\d{2})",
        s,
    )
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)), int(m.group(5)))
        except ValueError:
            return None
    m2 = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s]+(\d{1,2}):(\d{2}))?", s)
    if m2:
        try:
            return datetime(
                int(m2.group(1)),
                int(m2.group(2)),
                int(m2.group(3)),
                int(m2.group(4) or 0),
                int(m2.group(5) or 0),
            )
        except ValueError:
            return None
    return None


def _epoch_ms_to_dt_str(ms: Any) -> tuple[str, int]:
    try:
        v = int(ms)
    except (TypeError, ValueError):
        return "", 0
    if v <= 0:
        return "", 0
    if v > 10**12:
        ts_s = v / 1000.0
        ts_ms = v
    else:
        ts_s = float(v)
        ts_ms = v * 1000
    try:
        return datetime.fromtimestamp(ts_s).strftime("%Y-%m-%d %H:%M"), ts_ms
    except (OSError, ValueError, OverflowError):
        return "", 0


_WIN_INVALID_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_WIN_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def sanitize_filename(name: str, fallback: str = "file") -> str:
    """清理 Windows 非法字符、保留设备名与首尾空白/点，防止目录穿越。"""
    raw = str(name or "").strip()
    raw = raw.replace("..", "_").strip("/\\")
    cleaned = _WIN_INVALID_RE.sub("_", raw).strip(" .")
    if not cleaned:
        cleaned = fallback
    stem = cleaned.split(".", 1)[0].upper()
    if stem in _WIN_RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > 140:
        p = Path(cleaned)
        suf = p.suffix[:16]
        cleaned = p.stem[: max(1, 140 - len(suf))] + suf
    return cleaned


def resolve_sync_path(
    root_dir: str | Path,
    term_label: str,
    course_name: str,
    subpath: str,
    filename: str,
) -> Path:
    """生成 `<root>/<term>/<course>/<subpath>/<filename>` 安全路径（防止穿越出根目录）。"""
    root = Path(root_dir).expanduser().resolve()
    parts = [
        sanitize_filename(term_label or "默认学期", "默认学期"),
        sanitize_filename(course_name or "未分类课程", "未分类课程"),
    ]
    if subpath:
        for seg in re.split(r"[\\/]+", str(subpath)):
            seg_c = seg.strip()
            if seg_c and seg_c not in (".", ".."):
                parts.append(sanitize_filename(seg_c, "folder"))
    fname = sanitize_filename(filename or "download", "download")
    candidate = (root.joinpath(*parts) / fname).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        candidate = (root / fname).resolve()
    return candidate


def check_local_file_exists(
    root_dir: str | Path,
    term_label: str,
    course_name: str,
    subpath: str,
    filename: str,
) -> Optional[Path]:
    """若目标文件已下载且非空则返回路径，同时兼容无扩展名 resource 条目按 stem 匹配。"""
    target = resolve_sync_path(root_dir, term_label, course_name, subpath, filename)
    if target.is_file() and target.stat().st_size > 0:
        return target
    if not target.suffix and target.parent.is_dir():
        stem_safe = target.name
        for p in target.parent.glob(f"{stem_safe}.*"):
            if p.is_file() and p.stat().st_size > 0 and p.suffix != ".part":
                return p
    return None


def _norm_course_name(name: str) -> str:
    s = str(name or "").lower()
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = s.replace("ⅰ", "i").replace("ⅱ", "ii").replace("ⅲ", "iii").replace("ⅳ", "iv")
    s = re.sub(r"（[^）]*）|\([^)]*\)", "", s)
    s = re.sub(r"[\s_\-—:：/·]+", "", s)
    return s


def match_mystu_course(
    courses: list[dict[str, Any]],
    course_name: str,
    course_code: str = "",
) -> Optional[dict[str, Any]]:
    """根据课程代码或名称模糊匹配 MYSTU 课程（供教务课表弹窗一键跳转）。"""
    if not courses:
        return None
    code_target = str(course_code or "").strip().lower()
    if code_target:
        for c in courses:
            cc = str(c.get("course_code") or "").strip().lower()
            if cc and cc == code_target:
                return c

    raw_name = str(course_name or "").strip().lower()
    norm_target = _norm_course_name(course_name)
    if not raw_name and not norm_target:
        return None

    # 1. 精确名匹配
    for c in courses:
        if str(c.get("name") or "").strip().lower() == raw_name:
            return c
    # 2. 规范化完全匹配
    if norm_target:
        for c in courses:
            if _norm_course_name(c.get("name") or "") == norm_target:
                return c
    # 3. 规范化包含匹配（优先较短/最新的课程）
    if norm_target:
        for c in courses:
            nc = _norm_course_name(c.get("name") or "")
            if nc and (norm_target in nc or nc in norm_target):
                return c
    return None


def _extract_filename_from_resp(resp: requests.Response, fallback: str) -> str:
    cd = ""
    try:
        cd = str((resp.headers or {}).get("Content-Disposition") or "")
    except Exception:
        cd = ""
    if cd:
        m_utf8 = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", cd)
        if m_utf8:
            return sanitize_filename(unquote(m_utf8.group(1).strip().strip('"')), fallback)
        m_plain = re.search(r'filename\s*=\s*"?([^";]+)"?', cd)
        if m_plain:
            val = m_plain.group(1).strip()
            try:
                val = val.encode("latin-1").decode("utf-8")
            except Exception:
                pass
            return sanitize_filename(unquote(val), fallback)

    try:
        url_path = unquote(urlsplit(str(resp.url or "")).path)
        base = os.path.basename(url_path)
        if base and base not in ("view.php", "pluginfile.php") and "." in base:
            return sanitize_filename(base, fallback)
    except Exception:
        pass
    return sanitize_filename(fallback, "download")


# =========================================================================
# 纯函数解析器（MYSTU v3 JSON + Moodle 3.0 HTML）
# =========================================================================

def parse_mystu_tabular_json(payload: Any) -> list[dict[str, Any]]:
    """解析 MYSTU v3 的 `{fields: 'a,b,c', items: [[...], ...]}` 表格式响应。"""
    if not isinstance(payload, dict):
        return []
    fields_raw = payload.get("fields")
    items = payload.get("items")
    if not isinstance(fields_raw, str) or not isinstance(items, list):
        return []
    fields = [f.strip() for f in fields_raw.split(",") if f.strip()]
    rows: list[dict[str, Any]] = []
    for row in items:
        if isinstance(row, list):
            rows.append(dict(zip(fields, row)))
        elif isinstance(row, dict):
            rows.append(dict(row))
    return rows


def parse_mystu_courses(
    payload: Any,
    moodle_titles: Optional[dict[str, str]] = None,
) -> list[dict[str, Any]]:
    """解析 MYSTU v3 课程列表并与 Moodle 标题/课程 ID 合并。"""
    raw_rows = parse_mystu_tabular_json(payload)
    titles_map = moodle_titles or {}
    out: list[dict[str, Any]] = []
    for row in raw_rows:
        cid = _clean_text(row.get("id"))
        name = _clean_text(row.get("name"))
        if not cid and not name:
            continue
        year = row.get("attendanceYear")
        sem = row.get("attendanceSemester")
        term_key = f"{year}-{sem}" if (year is not None and sem is not None) else ""
        url = _clean_text(row.get("url"))
        m_mid = re.search(r"course/view\.php\?id=(\d+)", url)
        moodle_id = m_mid.group(1) if m_mid else ""
        moodle_title = titles_map.get(moodle_id, "") if moodle_id else ""
        term_label = term_label_from_key(term_key, moodle_title)
        start_str, start_ms = _epoch_ms_to_dt_str(row.get("startTime"))
        out.append({
            "course_id": cid,
            "name": name,
            "role": _clean_text(row.get("role")) or "student",
            "year": int(year) if str(year or "").isdigit() else 0,
            "semester": int(sem) if str(sem or "").isdigit() else 0,
            "term_key": term_key,
            "term_label": term_label,
            "course_code": _clean_text(row.get("courseCode")),
            "group_id": _clean_text(row.get("groupId")),
            "group_name": _clean_text(row.get("groupName")),
            "url": url,
            "moodle_id": moodle_id,
            "moodle_title": moodle_title,
            "start_time": start_str,
            "start_ms": start_ms,
        })
    out.sort(key=lambda c: (c["term_key"], c["course_code"], c["name"]), reverse=True)
    return out


def parse_mystu_posts(payload: Any) -> dict[str, Any]:
    """解析 MYSTU v3 课程讨论帖响应（含附件、投票选项、嵌套评论列表）。"""
    rows = parse_mystu_tabular_json(payload)
    posts: list[dict[str, Any]] = []
    for row in rows:
        pid = _clean_text(row.get("id"))
        if not pid:
            continue
        creator = row.get("creator") if isinstance(row.get("creator"), dict) else {}
        author = _clean_text(creator.get("displayName") or creator.get("fullName") or creator.get("userName"))
        create_str, create_ms = _epoch_ms_to_dt_str(row.get("createTime"))
        year = row.get("groupAttendanceYear")
        sem = row.get("groupAttendanceSemester")
        term_key = f"{year}-{sem}" if (year is not None and sem is not None) else ""
        content_html = str(row.get("content") or "")
        content_text = _html_to_text(content_html)

        files: list[dict[str, Any]] = []
        raw_files = row.get("files")
        if isinstance(raw_files, list):
            for f in raw_files:
                if isinstance(f, list) and len(f) >= 2:
                    fid = _clean_text(f[0])
                    fname = _clean_text(f[1])
                    fext = _clean_text(f[2]) if len(f) >= 3 else ""
                    if not fid:
                        continue
                    if not fname:
                        fname = f"{fid}.{fext}" if fext else fid
                    dl_url = f"{MYSTU_FILE_SHOW_URL}/{quote(fid)}/{quote(fname)}"
                    files.append({
                        "file_id": fid,
                        "filename": fname,
                        "ext": fext.lower().lstrip(".") or Path(fname).suffix.lower().lstrip("."),
                        "url": dl_url,
                    })
                elif isinstance(f, dict) and f.get("id"):
                    fid = _clean_text(f.get("id"))
                    fname = _clean_text(f.get("name") or fid)
                    dl_url = f"{MYSTU_FILE_SHOW_URL}/{quote(fid)}/{quote(fname)}"
                    files.append({
                        "file_id": fid,
                        "filename": fname,
                        "ext": Path(fname).suffix.lower().lstrip("."),
                        "url": dl_url,
                    })

        comments: list[dict[str, Any]] = []
        raw_comments = row.get("comments")
        if isinstance(raw_comments, dict):
            for cm in parse_mystu_tabular_json(raw_comments):
                cm_creator = cm.get("creator") if isinstance(cm.get("creator"), dict) else {}
                cm_author = _clean_text(
                    cm_creator.get("displayName") or cm_creator.get("fullName") or cm_creator.get("userName")
                )
                cm_time, cm_ms = _epoch_ms_to_dt_str(cm.get("createTime"))
                comments.append({
                    "id": _clean_text(cm.get("id")),
                    "author": cm_author,
                    "create_time": cm_time,
                    "create_ms": cm_ms,
                    "content": _html_to_text(cm.get("content")),
                })
        comments_total = int((raw_comments or {}).get("totalNum") or len(comments)) if isinstance(raw_comments, dict) else len(comments)

        polls: list[str] = []
        raw_polls = row.get("pollOptions")
        if isinstance(raw_polls, list):
            for po in raw_polls:
                if isinstance(po, dict):
                    label = _clean_text(po.get("content") or po.get("title") or po.get("name"))
                    if label:
                        polls.append(label)
                elif isinstance(po, str) and _clean_text(po):
                    polls.append(_clean_text(po))

        posts.append({
            "id": pid,
            "course_id": _clean_text(row.get("entityId")),
            "course_name": _clean_text(row.get("entityName")),
            "course_code": _clean_text(row.get("entityCode")),
            "course_group_id": _clean_text(row.get("courseGroupId")),
            "term_key": term_key,
            "term_label": term_label_from_key(term_key) if term_key else "",
            "author": author or "未知用户",
            "create_time": create_str,
            "create_ms": create_ms,
            "content_html": content_html,
            "content_text": content_text,
            "sticky": bool(row.get("sticky")),
            "files": files,
            "polls": polls,
            "comments": comments,
            "comments_count": comments_total,
            "likes_count": int(row.get("likeds") or 0) if isinstance(row.get("likeds"), (int, float)) else 0,
            "web_url": f"{MYSTU_POST_WEB_URL}/{quote(pid)}",
        })

    total_num = int(payload.get("totalNum") or len(posts)) if isinstance(payload, dict) else len(posts)
    total_page = int(payload.get("totalPage") or 1) if isinstance(payload, dict) else 1
    page_no = int(payload.get("pageNo") or 1) if isinstance(payload, dict) else 1
    return {
        "posts": posts,
        "total_num": total_num,
        "total_page": total_page,
        "page_no": page_no,
    }


def parse_moodle_dashboard(html: str) -> dict[str, Any]:
    """解析 Moodle `/courses/campus/my/` 首页，提取课程标题映射与概览提醒。"""
    soup = BeautifulSoup(str(html or ""), "lxml")
    titles: dict[str, str] = {}
    alerts: dict[str, list[str]] = {}

    for box in soup.select(".block_course_overview .coursebox"):
        a = box.select_one(".course_title a[href]")
        if a is None:
            continue
        m = re.search(r"course/view\.php\?id=(\d+)", str(a.get("href") or ""))
        if not m:
            continue
        mid = m.group(1)
        titles[mid] = _clean_text(a.get_text(" "))
        ov_texts: list[str] = []
        for ov in box.select(".activity_overview, .overview"):
            txt = _clean_text(ov.get_text(" "))
            if txt and txt not in ov_texts:
                ov_texts.append(txt)
        if ov_texts:
            alerts[mid] = ov_texts

    for a in soup.select(".block_navigation a[href*='course/view.php?id=']"):
        m = re.search(r"course/view\.php\?id=(\d+)", str(a.get("href") or ""))
        if not m:
            continue
        mid = m.group(1)
        if mid not in titles:
            t = _clean_text(a.get_text(" "))
            if t:
                titles[mid] = t

    return {"moodle_titles": titles, "course_alerts": alerts}


def _strip_accesshide(el) -> str:
    if el is None:
        return ""
    frag = BeautifulSoup(str(el), "lxml")
    for hidden in frag.select(".accesshide"):
        hidden.decompose()
    return _clean_text(frag.get_text(" "))


def parse_moodle_course_page(html: str, course_meta: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """解析 Moodle 课程主页，按章节提取资源、文件夹、作业（新版/2.2旧版）、测验与讨论区。"""
    meta = dict(course_meta or {})
    soup = BeautifulSoup(str(html or ""), "lxml")
    resources: list[dict[str, Any]] = []
    folders: list[dict[str, Any]] = []
    assignments: list[dict[str, Any]] = []
    other_activities: list[dict[str, Any]] = []

    sections = soup.select("li.section.main")
    if not sections:
        sections = soup.select(".course-content li.section")

    for sec in sections:
        sec_el = sec.select_one(".sectionname") or sec.select_one("h3.sectionname")
        sec_name = _clean_text(sec_el.get_text(" ")) if sec_el else ""
        for li in sec.select("li.activity"):
            classes = list(li.get("class") or [])
            modtype = next((c for c in classes if c.startswith("modtype_")), "")
            if modtype == "modtype_label":
                continue
            a = li.find("a", href=True)
            if a is None:
                continue
            href = urljoin(f"{MOODLE_BASE_URL}/", str(a["href"]))
            inst = li.select_one(".instancename")
            title = _strip_accesshide(inst) if inst is not None else _clean_text(a.get_text(" "))
            if not title:
                title = _clean_text(a.get_text(" "))
            m_cmid = re.search(r"[?&]id=(\d+)", href)
            cmid = m_cmid.group(1) if m_cmid else ""

            base = {
                "cmid": cmid,
                "title": title,
                "url": href,
                "section": sec_name,
                "course_id": str(meta.get("course_id") or ""),
                "course_code": str(meta.get("course_code") or ""),
                "course_name": str(meta.get("name") or ""),
                "moodle_id": str(meta.get("moodle_id") or ""),
                "term_key": str(meta.get("term_key") or ""),
                "term_label": str(meta.get("term_label") or ""),
            }
            if modtype == "modtype_resource":
                resources.append({
                    **base,
                    "source": "moodle_resource",
                    "source_label": "Moodle 资源",
                    "subpath": sec_name,
                    "filename": title,
                    "ext": Path(title).suffix.lower().lstrip("."),
                })
            elif modtype == "modtype_folder":
                folders.append(base)
            elif modtype == "modtype_assign":
                assignments.append({
                    **base,
                    "kind": "assign",
                    "key": f"moodle_assign:{cmid or href}",
                })
            elif modtype == "modtype_assignment":
                assignments.append({
                    **base,
                    "kind": "assignment22",
                    "key": f"moodle_assignment22:{cmid or href}",
                })
            else:
                other_activities.append({
                    **base,
                    "modtype": modtype.removeprefix("modtype_"),
                })

    return {
        "resources": resources,
        "folders": folders,
        "assignments": assignments,
        "other_activities": other_activities,
        "has_moodle_content": bool(resources or folders or assignments or other_activities),
    }


def parse_moodle_folder_page(
    html: str,
    course_meta: Optional[dict[str, Any]] = None,
    folder_name: str = "",
) -> list[dict[str, Any]]:
    """递归解析 Moodle `mod/folder/view.php` 文件夹树，提取所有子目录与直链文件。"""
    meta = dict(course_meta or {})
    soup = BeautifulSoup(str(html or ""), "lxml")
    root_ul = soup.select_one(".foldertree .filemanager ul") or soup.select_one(".foldertree ul")
    if root_ul is None:
        return []

    files: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _walk_ul(ul_node, prefix_parts: list[str]):
        for li in ul_node.find_all("li", recursive=False):
            child_ul = li.find("ul", recursive=False)
            if child_ul is not None:
                lbl_el = li.find("div", class_="fp-filename-icon", recursive=False) or li.find("span", class_="fp-filename-icon", recursive=False)
                dir_name = ""
                if lbl_el is not None:
                    fn_span = lbl_el.select_one(".fp-filename")
                    dir_name = _clean_text(fn_span.get_text(" ")) if fn_span else ""
                next_parts = prefix_parts + ([dir_name] if dir_name else [])
                _walk_ul(child_ul, next_parts)
            else:
                a = li.find("a", href=True)
                if a is None:
                    continue
                href = urljoin(f"{MOODLE_BASE_URL}/", str(a["href"]))
                if "pluginfile.php" not in href or href in seen_urls:
                    continue
                seen_urls.add(href)
                fn_span = a.select_one(".fp-filename")
                fname = _clean_text(fn_span.get_text(" ")) if fn_span else _clean_text(a.get_text(" "))
                if not fname:
                    fname = unquote(os.path.basename(urlsplit(href).path))
                sub_parts = ([folder_name] if folder_name else []) + prefix_parts
                files.append({
                    "title": fname,
                    "filename": fname,
                    "url": href,
                    "source": "moodle_folder",
                    "source_label": "Moodle 文件夹",
                    "section": folder_name,
                    "subpath": "/".join(p for p in sub_parts if p),
                    "ext": Path(fname).suffix.lower().lstrip("."),
                    "course_id": str(meta.get("course_id") or ""),
                    "course_code": str(meta.get("course_code") or ""),
                    "course_name": str(meta.get("name") or ""),
                    "moodle_id": str(meta.get("moodle_id") or ""),
                    "term_key": str(meta.get("term_key") or ""),
                    "term_label": str(meta.get("term_label") or ""),
                })

    _walk_ul(root_ul, [])
    return files


def _extract_plugin_links(container) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    if container is None:
        return links
    seen: set[str] = set()
    for a in container.find_all("a", href=True):
        href = urljoin(f"{MOODLE_BASE_URL}/", str(a["href"]))
        if "pluginfile.php" not in href or href in seen:
            continue
        seen.add(href)
        fname = _clean_text(a.get_text(" "))
        if not fname:
            fname = unquote(os.path.basename(urlsplit(href).path))
        links.append({"filename": fname, "url": href})
    return links


def normalize_assignment_status(item: dict[str, Any], now: Optional[datetime] = None) -> dict[str, Any]:
    """统一归一化新版 `mod_assign` 与旧版 `mod_assignment 2.2` 的提交/评分/逾期状态与倒计时。"""
    cur_dt = now or datetime.now()
    out = dict(item or {})

    sub_raw = _clean_text(out.get("submission_status"))
    grd_raw = _clean_text(out.get("grading_status"))
    grade_val = _clean_text(out.get("grade"))

    submitted_files = list(out.get("submitted_files") or [])
    is_graded = bool(
        (grade_val and grade_val not in ("-", "--"))
        or ("已评分" in grd_raw)
        or ("graded" in grd_raw.lower() and "not graded" not in grd_raw.lower())
    )
    is_draft = (
        "草稿" in sub_raw
        and "最终版本" not in sub_raw
        and "已提交" not in sub_raw
    )
    is_submitted = bool(
        is_graded
        or (
            not is_draft
            and (
                "已提交" in sub_raw
                or "最终版本" in sub_raw
                or "submitted" in sub_raw.lower()
                or (submitted_files and "没有尝试" not in sub_raw and "还未提交" not in sub_raw)
            )
        )
    )

    due_iso = str(out.get("due_iso") or "").strip()
    due_dt: Optional[datetime] = None
    if due_iso:
        try:
            due_dt = datetime.fromisoformat(due_iso)
        except ValueError:
            due_dt = None
    if due_dt is None and out.get("due_text"):
        due_dt = parse_cn_datetime(str(out.get("due_text") or ""))
        if due_dt is not None:
            due_iso = due_dt.isoformat(timespec="minutes")
            out["due_iso"] = due_iso

    hours_left: Optional[float] = None
    is_overdue = False
    countdown_text = ""
    if due_dt is not None:
        delta_s = (due_dt - cur_dt).total_seconds()
        hours_left = delta_s / 3600.0
        if delta_s < 0:
            is_overdue = True
            over_h = abs(delta_s) / 3600.0
            if over_h >= 48:
                countdown_text = f"已逾期 {int(over_h // 24)} 天"
            elif over_h >= 1:
                countdown_text = f"已逾期 {int(over_h)} 小时"
            else:
                countdown_text = "刚刚逾期"
        else:
            if hours_left >= 48:
                countdown_text = f"剩 {int(hours_left // 24)} 天 {int(hours_left % 24)} 小时"
            elif hours_left >= 1:
                countdown_text = f"剩 {int(hours_left)} 小时"
            else:
                countdown_text = f"剩 {max(1, int(delta_s // 60))} 分钟"
    elif "过期" in _clean_text(out.get("remaining_text")) or "overdue" in _clean_text(out.get("remaining_text")).lower():
        is_overdue = True
        countdown_text = _clean_text(out.get("remaining_text"))

    if is_graded:
        status_code = "graded"
        status_label = "已评分"
    elif is_submitted:
        status_code = "submitted"
        status_label = "已提交"
    elif is_overdue:
        status_code = "overdue"
        status_label = "已逾期"
    elif is_draft:
        status_code = "draft"
        status_label = "草稿未交"
    else:
        status_code = "unsubmitted"
        status_label = "待提交"

    out["status_code"] = status_code
    out["status_label"] = status_label
    out["is_submitted"] = is_submitted
    out["is_graded"] = is_graded
    out["is_draft"] = is_draft
    out["is_overdue"] = is_overdue
    # 关键策略：仅未提交且未逾期的有效作业计入角标与截止提醒，避免已过期的补交链接常驻红点
    out["is_active_pending"] = bool(not is_submitted and not is_overdue)
    out["hours_left"] = round(hours_left, 2) if hours_left is not None else None
    out["countdown_text"] = countdown_text
    return out


def parse_moodle_assign_detail(html: str, base_item: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """解析 Moodle 新版 `mod/assign/view.php` 作业详情页。"""
    item = dict(base_item or {})
    item.setdefault("kind", "assign")
    soup = BeautifulSoup(str(html or ""), "lxml")
    main = soup.find(id="region-main") or soup

    h2 = main.find("h2")
    if h2 is not None and _clean_text(h2.get_text(" ")):
        item["title"] = _clean_text(h2.get_text(" "))

    intro = main.select_one("#intro .no-overflow") or main.select_one("#intro")
    if intro is not None:
        item["description"] = _html_to_text(str(intro))
        item["intro_files"] = _extract_plugin_links(intro)

    status_table = main.select_one(".submissionstatustable table.generaltable")
    if status_table is not None:
        for tr in status_table.select("tr"):
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label = _clean_text(cells[0].get_text(" "))
            val_td = cells[1]
            val_txt = _clean_text(val_td.get_text(" "))
            if "提交状态" in label:
                item["submission_status"] = val_txt
            elif "评分状态" in label:
                item["grading_status"] = val_txt
            elif "到期日期" in label or "截止时间" in label:
                item["due_text"] = val_txt
                dt = parse_cn_datetime(val_txt)
                if dt is not None:
                    item["due_iso"] = dt.isoformat(timespec="minutes")
            elif "剩余时间" in label:
                item["remaining_text"] = val_txt
            elif "最后修改" in label:
                item["last_modified"] = val_txt
            elif "文件提交" in label:
                item["submitted_files"] = _extract_plugin_links(val_td)

    fb_table = main.select_one(".feedback table.generaltable")
    if fb_table is not None:
        fb_parts: list[str] = []
        fb_files: list[dict[str, str]] = []
        for tr in fb_table.select("tr"):
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label = _clean_text(cells[0].get_text(" "))
            val_td = cells[1]
            val_txt = _clean_text(val_td.get_text(" "))
            if label == "成绩" or ("成绩" in label and not item.get("grade")):
                item["grade"] = val_txt
            elif "评语" in label or "反馈" in label:
                if val_txt:
                    fb_parts.append(val_txt)
                fb_files.extend(_extract_plugin_links(val_td))
            elif "评分人" in label or "批改" in label:
                item["grader"] = val_txt
            elif "评分时间" in label:
                item["graded_at"] = val_txt
        if fb_parts:
            item["feedback_text"] = "\n".join(fb_parts)
        if fb_files:
            item["feedback_files"] = fb_files

    return normalize_assignment_status(item)


def parse_moodle_assignment22_detail(html: str, base_item: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """解析 Moodle 旧版 2.2 `mod/assignment/view.php` 作业详情页。"""
    item = dict(base_item or {})
    item.setdefault("kind", "assignment22")
    soup = BeautifulSoup(str(html or ""), "lxml")
    main = soup.find(id="region-main") or soup

    intro = main.select_one("#intro .no-overflow") or main.select_one("#intro")
    if intro is not None:
        item["description"] = _html_to_text(str(intro))
        item["intro_files"] = _extract_plugin_links(intro)

    dates_box = main.select_one("#dates")
    if dates_box is not None:
        for tr in dates_box.select("tr"):
            cells = tr.find_all(["th", "td"])
            if len(cells) < 2:
                continue
            label = _clean_text(cells[0].get_text(" "))
            val_txt = _clean_text(cells[1].get_text(" "))
            if "开放时间" in label:
                item["open_text"] = val_txt
                dt = parse_cn_datetime(val_txt)
                if dt is not None:
                    item["open_iso"] = dt.isoformat(timespec="minutes")
            elif "截止时间" in label or "到期日期" in label:
                item["due_text"] = val_txt
                dt = parse_cn_datetime(val_txt)
                if dt is not None:
                    item["due_iso"] = dt.isoformat(timespec="minutes")

    userfiles = main.select_one("#userfiles")
    if userfiles is not None:
        ufiles = _extract_plugin_links(userfiles)
        item["submitted_files"] = ufiles
        utxt = _clean_text(userfiles.get_text(" "))
        if "最终版本" in utxt:
            item["submission_status"] = "最终版本，可以评分"
        elif "草稿" in utxt:
            item["submission_status"] = "提交草稿"
        elif ufiles:
            item["submission_status"] = "已提交"
    else:
        item.setdefault("submission_status", "还未提交")

    fb_table = main.select_one("table.feedback")
    if fb_table is not None:
        grader_el = fb_table.select_one(".fullname")
        time_el = fb_table.select_one(".time")
        grade_el = fb_table.select_one(".grade")
        comment_el = fb_table.select_one(".comment")
        if grader_el is not None:
            item["grader"] = _clean_text(grader_el.get_text(" "))
        if time_el is not None:
            item["graded_at"] = _clean_text(time_el.get_text(" "))
        if grade_el is not None:
            gtxt = _clean_text(grade_el.get_text(" "))
            gtxt = re.sub(r"^成绩\s*[:：]\s*", "", gtxt)
            item["grade"] = gtxt
            item["grading_status"] = "已评分" if gtxt and gtxt not in ("-", "--") else "未评分"
        if comment_el is not None:
            item["feedback_text"] = _html_to_text(str(comment_el))
            item["feedback_files"] = _extract_plugin_links(comment_el)

    return normalize_assignment_status(item)


def parse_moodle_gradebook(html: str, course_meta: Optional[dict[str, Any]] = None) -> list[dict[str, Any]]:
    """解析 Moodle 课程成绩册 `grade/report/user/index.php?id=...`。"""
    meta = dict(course_meta or {})
    soup = BeautifulSoup(str(html or ""), "lxml")
    tbl = soup.select_one("table.user-grade")
    if tbl is None:
        return []

    rows: list[dict[str, Any]] = []
    for tr in tbl.select("tbody tr"):
        item_td = tr.select_one(".column-itemname")
        if item_td is None:
            continue
        item_name = _clean_text(item_td.get_text(" "))
        if not item_name:
            continue
        weight_td = tr.select_one(".column-weight")
        grade_td = tr.select_one(".column-grade")
        range_td = tr.select_one(".column-range")
        pct_td = tr.select_one(".column-percentage")
        fb_td = tr.select_one(".column-feedback")
        contrib_td = tr.select_one(".column-contributiontocoursetotal")

        # 跳过纯课程标题分组行（没有成绩/范围/权重列）
        if weight_td is None and grade_td is None and range_td is None:
            continue

        td_classes = " ".join(item_td.get("class") or [])
        is_total = ("课程总分" in item_name) or ("baggt" in td_classes) or ("baggb" in td_classes)
        if is_total:
            item_name = re.sub(r"\s*简单加权平均分\.?\s*", "（简单加权平均）", item_name).strip()

        rows.append({
            "course_id": str(meta.get("course_id") or ""),
            "course_code": str(meta.get("course_code") or ""),
            "course_name": str(meta.get("name") or ""),
            "moodle_id": str(meta.get("moodle_id") or ""),
            "term_key": str(meta.get("term_key") or ""),
            "term_label": str(meta.get("term_label") or ""),
            "item_name": item_name,
            "weight": _clean_text(weight_td.get_text(" ")) if weight_td else "",
            "grade": _clean_text(grade_td.get_text(" ")) if grade_td else "",
            "range": _clean_text(range_td.get_text(" ")) if range_td else "",
            "percentage": _clean_text(pct_td.get_text(" ")) if pct_td else "",
            "feedback": _clean_text(fb_td.get_text(" ")) if fb_td else "",
            "contribution": _clean_text(contrib_td.get_text(" ")) if contrib_td else "",
            "is_total": is_total,
        })
    return rows


# =========================================================================
# 摘要计算与 .ics 导出
# =========================================================================

def build_mystu_summary(
    assignments: list[dict[str, Any]],
    posts: Optional[list[dict[str, Any]]] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """计算侧栏/托盘/浮卡摘要（仅统计未提交且未逾期的有效作业；绝不包含分数）。"""
    cur_dt = now or datetime.now()
    active_pending: list[dict[str, Any]] = []
    due_soon_48: list[dict[str, Any]] = []
    due_soon_24: list[dict[str, Any]] = []
    overdue_count = 0
    submitted_count = 0
    graded_count = 0

    for raw in assignments or []:
        a = normalize_assignment_status(raw, now=cur_dt)
        if a.get("is_graded"):
            graded_count += 1
        if a.get("is_submitted"):
            submitted_count += 1
        elif a.get("is_overdue"):
            overdue_count += 1
        elif a.get("is_active_pending"):
            active_pending.append(a)
            hrs = a.get("hours_left")
            if hrs is not None:
                if hrs <= 24.0:
                    due_soon_24.append(a)
                if hrs <= 48.0:
                    due_soon_48.append(a)

    active_pending.sort(key=lambda x: (str(x.get("due_iso") or "9999"), str(x.get("title") or "")))
    next_due = active_pending[0] if active_pending else None

    if due_soon_24:
        badge_text = "今截"
        badge_tone = "warning"
    elif active_pending:
        badge_text = f"{len(active_pending)}待交"
        badge_tone = "warning" if due_soon_48 else "accent"
    else:
        badge_text = ""
        badge_tone = "default"

    menu_hint = ""
    if due_soon_24:
        menu_hint = f"{len(due_soon_24)}项24h内截止"
    elif active_pending:
        menu_hint = f"{len(active_pending)}项待交"

    tooltip_lines: list[str] = []
    if next_due is not None:
        due_cn = str(next_due.get("countdown_text") or next_due.get("due_text") or "即将截止")
        tooltip_lines.append(
            f"· MYSTU：{len(active_pending)} 项有效待交 · 最近「{str(next_due.get('title') or '')[:18]}」（{due_cn}）"
        )
    elif assignments:
        tooltip_lines.append("· MYSTU：暂无待交作业")

    return {
        "active_unsubmitted_count": len(active_pending),
        "due_soon_count": len(due_soon_48),
        "due_24h_count": len(due_soon_24),
        "overdue_count": overdue_count,
        "submitted_count": submitted_count,
        "graded_count": graded_count,
        "posts_count": len(posts or []),
        "next_due": next_due,
        "badge_text": badge_text,
        "badge_tone": badge_tone,
        "menu_hint": menu_hint,
        "tooltip_lines": tooltip_lines,
    }


def _ics_escape(text: str) -> str:
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def export_assignments_ics(
    assignments: list[dict[str, Any]],
    *,
    term_label: str = "",
) -> str:
    """导出带截止日期的作业标准 RFC 5545 .ics（含提前 24h 与 2h 双提醒）。"""
    label = term_label or "MYSTU作业"
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ToudaWifiFloat//STUAssistant MYSTU//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"X-WR-CALNAME:{_ics_escape(f'MYSTU 作业 · {label}')}",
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
    dtstamp = datetime.now().strftime("%Y%m%dT%H%M%S")

    for raw in assignments or []:
        a = normalize_assignment_status(raw)
        due_iso = str(a.get("due_iso") or "").strip()
        if not due_iso:
            continue
        try:
            due_dt = datetime.fromisoformat(due_iso)
        except ValueError:
            continue
        start_dt = due_dt - timedelta(minutes=30)
        cname = str(a.get("course_name") or "课程").strip()
        title = str(a.get("title") or "作业").strip()
        summary = f"[作业DDL] {cname} · {title}"
        desc_parts = [f"状态：{a.get('status_label') or ''}"]
        if a.get("description"):
            desc_parts.append(str(a["description"])[:300])
        if a.get("url"):
            desc_parts.append(f"网页：{a['url']}")
        uid_seed = f"mystu_assign|{a.get('key')}|{due_iso}"
        uid = hashlib.sha1(uid_seed.encode("utf-8")).hexdigest()[:20] + "@my.stu.edu.cn"
        s_ics = start_dt.strftime("%Y%m%dT%H%M%S")
        e_ics = due_dt.strftime("%Y%m%dT%H%M%S")

        lines.extend([
            "BEGIN:VEVENT",
            f"UID:{uid}",
            f"DTSTAMP:{dtstamp}",
            f"DTSTART;TZID=Asia/Shanghai:{s_ics}",
            f"DTEND;TZID=Asia/Shanghai:{e_ics}",
            f"SUMMARY:{_ics_escape(summary)}",
            f"DESCRIPTION:{_ics_escape(chr(10).join(desc_parts))}",
            "BEGIN:VALARM",
            "TRIGGER:-P1D",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_ics_escape(f'明天截止：{cname} · {title}')}",
            "END:VALARM",
            "BEGIN:VALARM",
            "TRIGGER:-PT2H",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_ics_escape(f'2小时后截止：{cname} · {title}')}",
            "END:VALARM",
            "END:VEVENT",
        ])

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


_MAX_CONSECUTIVE_NET_ERRORS = 2


class _MystuDownloadCancelled(Exception):
    """内部异常：用于立即中止下载前/重试前的网络请求。"""


def _is_network_error(exc: BaseException) -> bool:
    """判定异常是否源于 requests 网络层失败（连接/超时/代理/SSL 等）。"""
    if isinstance(exc, requests.RequestException):
        return True
    cause = getattr(exc, "__cause__", None)
    return isinstance(cause, requests.RequestException)


def _norm_timeout(timeout, *, connect_cap: float = 5.0) -> tuple[float, float]:
    """将单值 timeout 规范为 (connect_timeout, read_timeout)，避免断网/黑洞下双倍等待。"""
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return (float(timeout[0]), float(timeout[1]))
    val = float(timeout)
    return (min(val, connect_cap), val)


# =========================================================================
# MYSTU / Moodle HTTP 客户端
# =========================================================================

class MystuClient:
    """汕头大学 MYSTU（v3 讨论区 + Moodle 校园课程平台）只读 HTTP 客户端。"""

    def __init__(self, api=None):
        self.api = api
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._session_epoch = 0
        self._reset_pending = False
        self._close_pending = False
        self._active_dl_resp: Optional[requests.Response] = None
        self.session = requests.Session()
        self.session.trust_env = True
        self.session.verify = False
        self.session.headers.update({"User-Agent": _BROWSER_UA})
        install_sso_bypass_adapter(self.session, api)
        self._logged_user = ""
        self._v3_inited = False
        self._moodle_inited = False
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
            self._v3_inited = False
            self._moodle_inited = False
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
            self._v3_inited = False
            self._moodle_inited = False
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
        self._v3_inited = False
        self._moodle_inited = False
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
        self._v3_inited = False
        self._moodle_inited = False
        if self._lock.acquire(blocking=False):
            try:
                try:
                    self.session.cookies.clear()
                except Exception:
                    pass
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

    def _req(
        self,
        method: str,
        url: str,
        *,
        timeout: float | tuple[float, float] = 20.0,
        cancel_event: Optional[threading.Event] = None,
        **kwargs,
    ) -> requests.Response:
        if cancel_event is not None and cancel_event.is_set():
            raise _MystuDownloadCancelled()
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
            if cancel_event is not None and cancel_event.is_set():
                raise _MystuDownloadCancelled()
            if not self._use_webvpn:
                vpn_u = self._to_webvpn_url(url)
                if vpn_u:
                    if cancel_event is not None and cancel_event.is_set():
                        raise _MystuDownloadCancelled()
                    self._use_webvpn = True
                    return self.session.request(method, vpn_u, timeout=norm_timeout, **kwargs)
            raise

    @staticmethod
    def _decode_resp(resp: requests.Response) -> str:
        raw = getattr(resp, "content", None)
        if isinstance(raw, (bytes, bytearray)) and raw:
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                return raw.decode("utf-8", errors="replace")
        return str(getattr(resp, "text", "") or "")

    @staticmethod
    def _is_sso_page(resp: requests.Response, text: str) -> bool:
        url = str(getattr(resp, "url", "") or "").lower()
        if "sso.stu.edu.cn" in url or "sso-stu-edu-cn" in url:
            return True
        if 'id="fm1"' in text or "id='fm1'" in text:
            return True
        if "courses/campus/login/index.php" in url:
            return True
        return False

    def _init_v3_session_locked(self):
        rv = self._req("GET", MYSTU_VALIDATE_URL, timeout=15.0, headers=_V3_AJAX_HEADERS, allow_redirects=True)
        if rv.status_code != 200:
            raise MystuSystemError(f"MYSTU 会话初始化失败（validate HTTP {rv.status_code}）")
        ri = self._req("GET", MYSTU_INIT_URL, timeout=15.0, headers=_V3_AJAX_HEADERS, allow_redirects=True)
        if ri.status_code != 200:
            raise MystuSystemError(f"MYSTU 会话初始化失败（init HTTP {ri.status_code}）")
        self._v3_inited = True

    def _login_locked(self, username: str, password: str):
        sso_user = _norm_user(username)
        if not sso_user or not password:
            raise MystuSystemError("请先在主程序设置中配置校园网或 WebVPN 账号密码。")
        self.session.cookies.clear()
        self._logged_user = ""
        self._v3_inited = False
        self._moodle_inited = False

        r = self._req("GET", f"{MYSTU_BASE_URL}/", timeout=20.0, allow_redirects=True)
        text = self._decode_resp(r)
        form = None
        if self._is_sso_page(r, text):
            soup = BeautifulSoup(text, "lxml")
            form = soup.find("form", id="fm1")
            if form is None:
                r = self._req("GET", MYSTU_CAS_LOGIN_URL, timeout=20.0, allow_redirects=True)
                text = self._decode_resp(r)
                if self._is_sso_page(r, text):
                    soup = BeautifulSoup(text, "lxml")
                    form = soup.find("form", id="fm1")

        if form is None:
            self.session.cookies.clear()
            renew_url = f"{MYSTU_CAS_LOGIN_URL}{'&' if '?' in MYSTU_CAS_LOGIN_URL else '?'}renew=true"
            r = self._req("GET", renew_url, timeout=20.0, allow_redirects=True)
            text = self._decode_resp(r)
            if self._is_sso_page(r, text):
                soup = BeautifulSoup(text, "lxml")
                form = soup.find("form", id="fm1")

        if form is None:
            if not self._is_sso_page(r, text):
                raise MystuSystemError(
                    "检测到代理或统一认证会话自动接管了登录态，无法以当前所选账号登录 MYSTU，请检查 WebVPN 代理 SSO 同步设置后重试。"
                )
            raise MystuSystemError("未找到 STU 统一认证登录表单，可能网络不可达或认证页变更。")

        action = form.get("action") or r.url
        login_url = urljoin(r.url or "https://sso.stu.edu.cn/login", action)
        payload = {
            inp["name"]: inp.get("value", "")
            for inp in form.find_all("input")
            if inp.get("name")
        }
        payload["username"] = sso_user
        payload["password"] = password
        r2 = self._req("POST", login_url, data=payload, timeout=20.0, allow_redirects=True)
        text2 = self._decode_resp(r2)
        if self._is_sso_page(r2, text2):
            raise MystuSystemError("MYSTU SSO 登录未通过，请检查账号密码是否正确。")
        if r2.status_code != 200:
            raise MystuSystemError(f"MYSTU 登录返回异常状态码 HTTP {r2.status_code}")

        self._logged_user = sso_user
        self._moodle_inited = False
        self._init_v3_session_locked()

    def _get_v3_json_locked(self, url: str, username: str, password: str, *, timeout: float = 20.0) -> Any:
        sso_user = _norm_user(username)
        if self._logged_user != sso_user or not self._v3_inited:
            self._login_locked(username, password)

        r = self._req("GET", url, timeout=timeout, headers=_V3_AJAX_HEADERS, allow_redirects=True)
        txt = self._decode_resp(r)
        if r.status_code in (401, 500) or self._is_sso_page(r, txt):
            self._v3_inited = False
            self._logged_user = ""
            self._login_locked(username, password)
            r = self._req("GET", url, timeout=timeout, headers=_V3_AJAX_HEADERS, allow_redirects=True)
            txt = self._decode_resp(r)
        if r.status_code != 200:
            raise MystuSystemError(f"MYSTU 接口请求失败（HTTP {r.status_code}）")
        try:
            return r.json()
        except ValueError as e:
            raise MystuSystemError(f"MYSTU 接口返回非 JSON 内容：{e}") from e

    def _get_moodle_html_locked(self, url: str, username: str, password: str, *, timeout: float = 22.0) -> str:
        sso_user = _norm_user(username)
        if self._logged_user != sso_user:
            self._login_locked(username, password)
        if not self._moodle_inited and url != MOODLE_MY_URL:
            rm = self._req("GET", MOODLE_MY_URL, timeout=timeout, allow_redirects=True)
            tm = self._decode_resp(rm)
            if self._is_sso_page(rm, tm):
                self._logged_user = ""
                self._login_locked(username, password)
                rm = self._req("GET", MOODLE_MY_URL, timeout=timeout, allow_redirects=True)
            if rm.status_code == 200:
                self._moodle_inited = True

        r = self._req("GET", url, timeout=timeout, allow_redirects=True)
        html = self._decode_resp(r)
        if self._is_sso_page(r, html):
            self._logged_user = ""
            self._moodle_inited = False
            self._login_locked(username, password)
            r = self._req("GET", url, timeout=timeout, allow_redirects=True)
            html = self._decode_resp(r)
            if self._is_sso_page(r, html):
                raise MystuSystemError("Moodle 会话已失效，重新登录后仍无法访问页面。")
        if r.status_code != 200:
            raise MystuSystemError(f"请求 Moodle 失败（HTTP {r.status_code}）")
        if url == MOODLE_MY_URL:
            self._moodle_inited = True
        return html

    def _fetch_catalog_locked(self, username: str, password: str) -> dict[str, Any]:
        c_json = self._get_v3_json_locked(MYSTU_COURSES_URL, username, password)
        moodle_titles: dict[str, str] = {}
        course_alerts: dict[str, list[str]] = {}
        warnings: list[str] = []
        try:
            dash_html = self._get_moodle_html_locked(MOODLE_MY_URL, username, password)
            dash = parse_moodle_dashboard(dash_html)
            moodle_titles = dash["moodle_titles"]
            course_alerts = dash["course_alerts"]
        except Exception as e:
            warnings.append(f"Moodle 首页拉取失败：{e}")

        courses = parse_mystu_courses(c_json, moodle_titles=moodle_titles)
        terms_map: dict[str, str] = {}
        for c in courses:
            tk = c.get("term_key") or ""
            if tk and tk not in terms_map:
                terms_map[tk] = c.get("term_label") or term_label_from_key(tk)
        terms = [
            {"key": tk, "label": terms_map[tk]}
            for tk in sorted(terms_map.keys(), reverse=True)
        ]
        current_term = terms[0]["key"] if terms else ""
        return {
            "courses": courses,
            "terms": terms,
            "current_term": current_term,
            "course_alerts": course_alerts,
            "warnings": warnings,
        }

    def fetch_courses_catalog(self, username: str, password: str) -> dict[str, Any]:
        """拉取 MYSTU 全学期课程列表并与 Moodle 标题/提醒合并。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                return self._fetch_catalog_locked(username, password)
            finally:
                self._finish_pending_state_locked(start_epoch)

    def _fetch_term_assignments_and_grades_locked(
        self,
        username: str,
        password: str,
        term_key: str = "",
        *,
        catalog: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        cat = catalog if catalog is not None else self._fetch_catalog_locked(username, password)
        target_term = term_key or cat.get("current_term") or ""
        term_courses = [c for c in cat["courses"] if not target_term or c.get("term_key") == target_term]
        term_label = next(
            (t["label"] for t in cat["terms"] if t["key"] == target_term),
            term_label_from_key(target_term),
        )

        assignments: list[dict[str, Any]] = []
        grades: list[dict[str, Any]] = []
        warnings: list[str] = list(cat.get("warnings") or [])
        consec_net_errors = 0
        aborted_by_network = False

        for c in term_courses:
            if aborted_by_network:
                break
            mid = str(c.get("moodle_id") or "").strip()
            if not mid:
                continue
            try:
                c_html = self._get_moodle_html_locked(f"{MOODLE_COURSE_URL}?id={mid}", username, password)
                consec_net_errors = 0
                parsed = parse_moodle_course_page(c_html, c)
            except Exception as e:
                warnings.append(f"课程「{c.get('name')}」读取失败：{e}")
                if _is_network_error(e):
                    consec_net_errors += 1
                    if consec_net_errors >= _MAX_CONSECUTIVE_NET_ERRORS:
                        aborted_by_network = True
                        break
                continue

            for stub in parsed["assignments"]:
                try:
                    d_html = self._get_moodle_html_locked(stub["url"], username, password)
                    consec_net_errors = 0
                    if stub.get("kind") == "assignment22":
                        detail = parse_moodle_assignment22_detail(d_html, stub)
                    else:
                        detail = parse_moodle_assign_detail(d_html, stub)
                    assignments.append(detail)
                except Exception as e:
                    warnings.append(f"作业「{stub.get('title')}」详情读取失败：{e}")
                    assignments.append(normalize_assignment_status(stub))
                    if _is_network_error(e):
                        consec_net_errors += 1
                        if consec_net_errors >= _MAX_CONSECUTIVE_NET_ERRORS:
                            aborted_by_network = True
                            break

            if aborted_by_network:
                break

            if parsed["has_moodle_content"] or parsed["assignments"]:
                try:
                    g_html = self._get_moodle_html_locked(f"{MOODLE_GRADE_USER_URL}?id={mid}", username, password)
                    consec_net_errors = 0
                    g_rows = parse_moodle_gradebook(g_html, c)
                    grades.extend(g_rows)
                except Exception as e:
                    warnings.append(f"课程「{c.get('name')}」平时分读取失败：{e}")
                    if _is_network_error(e):
                        consec_net_errors += 1
                        if consec_net_errors >= _MAX_CONSECUTIVE_NET_ERRORS:
                            aborted_by_network = True
                            break

        if aborted_by_network:
            warnings.append("网络不稳定或已断开，已提前中止剩余课程拉取，可稍后点击刷新重试")

        # 排序：有效待交（截止早的在前）→ 已逾期 → 已提交/已评分
        def _sort_key(a: dict[str, Any]):
            if a.get("is_active_pending"):
                grp = 0
            elif a.get("is_overdue"):
                grp = 1
            elif a.get("is_draft"):
                grp = 2
            else:
                grp = 3
            return (grp, str(a.get("due_iso") or "9999"), str(a.get("course_name") or ""), str(a.get("title") or ""))

        assignments.sort(key=_sort_key)
        return {
            "term_key": target_term,
            "term_label": term_label,
            "terms": cat["terms"],
            "courses": term_courses,
            "all_courses": cat["courses"],
            "assignments": assignments,
            "grades": grades,
            "warnings": warnings,
            "summary": build_mystu_summary(assignments),
            "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def fetch_term_assignments_and_grades(
        self,
        username: str,
        password: str,
        term_key: str = "",
    ) -> dict[str, Any]:
        """拉取指定学期的全部 Moodle 作业（含新版/2.2旧版详情）与平时成绩册。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                return self._fetch_term_assignments_and_grades_locked(username, password, term_key)
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_term_files(
        self,
        username: str,
        password: str,
        term_key: str = "",
        *,
        include_posts: bool = True,
    ) -> dict[str, Any]:
        """聚合指定学期的双源课件（Moodle 资源 + 递归文件夹 + MYSTU v3 帖子附件）。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                cat = self._fetch_catalog_locked(username, password)
                target_term = term_key or cat.get("current_term") or ""
                term_courses = [c for c in cat["courses"] if not target_term or c.get("term_key") == target_term]
                term_label = next(
                    (t["label"] for t in cat["terms"] if t["key"] == target_term),
                    term_label_from_key(target_term),
                )

                files: list[dict[str, Any]] = []
                warnings: list[str] = list(cat.get("warnings") or [])
                seen: set[tuple[str, str]] = set()
                consec_net_errors = 0
                aborted_by_network = False

                def _push(entry: dict[str, Any]):
                    key = (str(entry.get("source") or ""), str(entry.get("url") or ""))
                    if not key[1] or key in seen:
                        return
                    seen.add(key)
                    files.append(entry)

                for c in term_courses:
                    if aborted_by_network:
                        break
                    mid = str(c.get("moodle_id") or "").strip()
                    if not mid:
                        continue
                    try:
                        c_html = self._get_moodle_html_locked(f"{MOODLE_COURSE_URL}?id={mid}", username, password)
                        consec_net_errors = 0
                        parsed = parse_moodle_course_page(c_html, c)
                    except Exception as e:
                        warnings.append(f"课程「{c.get('name')}」课件读取失败：{e}")
                        if _is_network_error(e):
                            consec_net_errors += 1
                            if consec_net_errors >= _MAX_CONSECUTIVE_NET_ERRORS:
                                aborted_by_network = True
                                break
                        continue
                    for res in parsed["resources"]:
                        _push(res)
                    for fld in parsed["folders"]:
                        try:
                            f_html = self._get_moodle_html_locked(fld["url"], username, password)
                            consec_net_errors = 0
                            for f_item in parse_moodle_folder_page(f_html, c, folder_name=fld["title"]):
                                _push(f_item)
                        except Exception as e:
                            warnings.append(f"文件夹「{fld.get('title')}」展开失败：{e}")
                            if _is_network_error(e):
                                consec_net_errors += 1
                                if consec_net_errors >= _MAX_CONSECUTIVE_NET_ERRORS:
                                    aborted_by_network = True
                                    break

                if aborted_by_network:
                    warnings.append("网络不稳定或已断开，已提前中止剩余课件目录扫描，可稍后重试")

                if include_posts and not aborted_by_network:
                    try:
                        raw_posts = self._get_v3_json_locked(
                            f"{MYSTU_POSTS_ALL_URL}?pageSize=50&pageNo=1",
                            username,
                            password,
                        )
                        p_res = parse_mystu_posts(raw_posts)
                        term_cids = {str(c.get("course_id") or "") for c in term_courses if c.get("course_id")}
                        for post in p_res["posts"]:
                            if not post["files"]:
                                continue
                            if target_term and post.get("term_key") and post["term_key"] != target_term:
                                continue
                            if target_term and not post.get("term_key") and post.get("course_id") not in term_cids:
                                continue
                            for att in post["files"]:
                                _push({
                                    "title": att["filename"],
                                    "filename": att["filename"],
                                    "url": att["url"],
                                    "source": "mystu_post",
                                    "source_label": "课程讨论帖",
                                    "section": f"讨论帖 · {post.get('create_time', '')[:10]}",
                                    "subpath": "讨论帖附件",
                                    "ext": att.get("ext") or "",
                                    "course_id": post.get("course_id") or "",
                                    "course_code": post.get("course_code") or "",
                                    "course_name": post.get("course_name") or "",
                                    "term_key": post.get("term_key") or target_term,
                                    "term_label": term_label,
                                    "post_id": post.get("id") or "",
                                })
                    except Exception as e:
                        warnings.append(f"MYSTU 讨论帖附件读取失败：{e}")

                return {
                    "term_key": target_term,
                    "term_label": term_label,
                    "terms": cat["terms"],
                    "courses": term_courses,
                    "files": files,
                    "warnings": warnings,
                    "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_course_posts(
        self,
        username: str,
        password: str,
        *,
        term_key: str = "",
        course_id: str = "",
        course_group_id: str = "",
        page_no: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        """拉取 MYSTU v3 课程讨论动态（全课程或指定课程组）。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                if course_id and course_group_id:
                    url = (
                        f"{MYSTU_POSTS_GROUP_URL}/{quote(course_id)}/{quote(course_group_id)}"
                        f"?pageSize={int(page_size)}&pageNo={int(page_no)}"
                    )
                else:
                    url = f"{MYSTU_POSTS_ALL_URL}?pageSize={int(page_size)}&pageNo={int(page_no)}"
                raw = self._get_v3_json_locked(url, username, password)
                parsed = parse_mystu_posts(raw)
                if term_key and not (course_id and course_group_id):
                    parsed["posts"] = [
                        p for p in parsed["posts"]
                        if not p.get("term_key") or p["term_key"] == term_key
                    ]
                parsed["fetched_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                return parsed
            finally:
                self._finish_pending_state_locked(start_epoch)

    def fetch_warmup_and_poll_bundle(self, username: str, password: str) -> dict[str, Any]:
        """后台预热与定时轮询专用：拉取当前学期作业/平时分 + 最新课程动态 + 摘要。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                cat = self._fetch_catalog_locked(username, password)
                bundle = self._fetch_term_assignments_and_grades_locked(
                    username, password, cat.get("current_term") or "", catalog=cat
                )
                posts: list[dict[str, Any]] = []
                try:
                    raw_posts = self._get_v3_json_locked(
                        f"{MYSTU_POSTS_ALL_URL}?pageSize=30&pageNo=1",
                        username,
                        password,
                    )
                    posts = parse_mystu_posts(raw_posts)["posts"]
                except Exception as e:
                    bundle.setdefault("warnings", []).append(f"课程动态拉取失败：{e}")
                bundle["posts"] = posts
                bundle["summary"] = build_mystu_summary(bundle.get("assignments") or [], posts)
                return bundle
            finally:
                self._finish_pending_state_locked(start_epoch)

    def abort_active_download(self):
        """非阻塞中断当前正在流式读取的下载响应（供 UI 取消按钮调用）。"""
        with self._state_lock:
            resp = self._active_dl_resp
        if resp is None:
            return
        try:
            raw = getattr(resp, "raw", None)
            conn = getattr(raw, "_connection", None)
            sock = getattr(conn, "sock", None)
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            resp.close()
        except Exception:
            pass

    def download_file(
        self,
        username: str,
        password: str,
        url: str,
        dest_path: str | Path,
        *,
        overwrite: bool = False,
        progress_cb: Optional[Callable[[int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict[str, Any]:
        """通过已认证会话流式下载课件/附件到本地（支持增量跳过、303 文件名解析与取消）。"""
        if cancel_event is not None and cancel_event.is_set():
            return {"status": "cancelled", "path": "", "bytes": 0}

        target = Path(dest_path)
        if not overwrite:
            if target.is_file() and target.stat().st_size > 0:
                return {"status": "skipped", "path": str(target), "bytes": target.stat().st_size}
            if not target.suffix and target.parent.is_dir():
                for cand in target.parent.glob(f"{target.name}.*"):
                    if cand.is_file() and cand.stat().st_size > 0 and cand.suffix != ".part":
                        return {"status": "skipped", "path": str(cand), "bytes": cand.stat().st_size}

        def _set_active_resp(r):
            with self._state_lock:
                self._active_dl_resp = r

        def _clear_active_resp(r):
            with self._state_lock:
                if self._active_dl_resp is r:
                    self._active_dl_resp = None

        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                if cancel_event is not None and cancel_event.is_set():
                    return {"status": "cancelled", "path": "", "bytes": 0}
                sso_user = _norm_user(username)
                try:
                    if self._logged_user != sso_user:
                        self._login_locked(username, password)
                    if cancel_event is not None and cancel_event.is_set():
                        return {"status": "cancelled", "path": "", "bytes": 0}
                    if "courses/campus" in url and not self._moodle_inited:
                        self._get_moodle_html_locked(MOODLE_MY_URL, username, password)
                    if cancel_event is not None and cancel_event.is_set():
                        return {"status": "cancelled", "path": "", "bytes": 0}

                    resp = self._req(
                        "GET",
                        url,
                        timeout=(5.0, 20.0),
                        allow_redirects=True,
                        stream=True,
                        cancel_event=cancel_event,
                    )
                except _MystuDownloadCancelled:
                    return {"status": "cancelled", "path": "", "bytes": 0}

                _set_active_resp(resp)
                try:
                    if cancel_event is not None and cancel_event.is_set():
                        return {"status": "cancelled", "path": "", "bytes": 0}
                    ct = str((resp.headers or {}).get("Content-Type") or "").lower()
                    if "text/html" in ct and ("sso.stu.edu.cn" in str(resp.url or "").lower() or "login/index.php" in str(resp.url or "").lower()):
                        _clear_active_resp(resp)
                        resp.close()
                        if cancel_event is not None and cancel_event.is_set():
                            return {"status": "cancelled", "path": "", "bytes": 0}
                        self._logged_user = ""
                        self._moodle_inited = False
                        try:
                            self._login_locked(username, password)
                            if cancel_event is not None and cancel_event.is_set():
                                return {"status": "cancelled", "path": "", "bytes": 0}
                            resp = self._req(
                                "GET",
                                url,
                                timeout=(5.0, 20.0),
                                allow_redirects=True,
                                stream=True,
                                cancel_event=cancel_event,
                            )
                        except _MystuDownloadCancelled:
                            return {"status": "cancelled", "path": "", "bytes": 0}
                        _set_active_resp(resp)

                    if cancel_event is not None and cancel_event.is_set():
                        return {"status": "cancelled", "path": "", "bytes": 0}

                    if resp.status_code != 200:
                        raise MystuSystemError(f"下载失败（HTTP {resp.status_code}）")

                    if not target.suffix:
                        real_name = _extract_filename_from_resp(resp, target.name)
                        ext = Path(real_name).suffix
                        if ext:
                            target = target.with_name(f"{sanitize_filename(target.name)}{ext}")
                        if not overwrite and target.is_file() and target.stat().st_size > 0:
                            return {"status": "skipped", "path": str(target), "bytes": target.stat().st_size}

                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.with_name(target.name + ".part")
                    total = 0
                    try:
                        total = int((resp.headers or {}).get("Content-Length") or 0)
                    except (TypeError, ValueError):
                        total = 0
                    written = 0
                    try:
                        with open(tmp, "wb") as fp:
                            for chunk in resp.iter_content(chunk_size=65536):
                                if cancel_event is not None and cancel_event.is_set():
                                    fp.close()
                                    if tmp.exists():
                                        tmp.unlink()
                                    return {"status": "cancelled", "path": "", "bytes": written}
                                if not chunk:
                                    continue
                                fp.write(chunk)
                                written += len(chunk)
                                if progress_cb is not None:
                                    progress_cb(written, total)
                        if cancel_event is not None and cancel_event.is_set():
                            if tmp.exists():
                                tmp.unlink()
                            return {"status": "cancelled", "path": "", "bytes": written}
                        os.replace(tmp, target)
                    except Exception:
                        try:
                            if tmp.exists():
                                tmp.unlink()
                        except Exception:
                            pass
                        if cancel_event is not None and cancel_event.is_set():
                            return {"status": "cancelled", "path": "", "bytes": written}
                        raise
                    return {"status": "downloaded", "path": str(target), "bytes": written}
                finally:
                    _clear_active_resp(resp)
                    try:
                        resp.close()
                    except Exception:
                        pass
            finally:
                self._finish_pending_state_locked(start_epoch)

    def resolve_web_url(self, url: str = MYSTU_BASE_URL) -> str:
        """根据当前网络环境决定直接打开原网址还是走 WebVPN 跳转链接（纯本地计算，严禁发起网络登录或写会话）。"""
        target = str(url or MYSTU_BASE_URL)
        api = self.api
        if api is not None:
            resolver = getattr(api, "resolve_smart_url", None)
            if callable(resolver):
                try:
                    return str(resolver(target))
                except Exception:
                    pass
            try:
                env = api.get_network_env() if callable(getattr(api, "get_network_env", None)) else {}
                if env.get("in_proxy_mode"):
                    pst = api.get_proxy_status() if callable(getattr(api, "get_proxy_status", None)) else None
                    if pst is not None and pst.is_effective:
                        return target
                if not env.get("on_campus", True):
                    return get_vpn_url(target) or target
            except Exception:
                pass
        if self._use_webvpn:
            return get_vpn_url(target) or target
        return target
