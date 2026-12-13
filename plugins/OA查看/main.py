# 汕大协同办公系统(OA)通知公告查看插件
# 数据来源: http://oa.stu.edu.cn/csweb/list.jsp （公开通知栏，无需登录）
from collections import OrderedDict
from contextlib import contextmanager
import html
import queue
import re
import threading
import time
from urllib.parse import urlsplit, urlunsplit
import webbrowser

import pluggy
import requests
from pathlib import Path

from plugin_sdk import (
    PluginSDK, PluginMenu, RichHtmlBrowser, get_notifier,
    install_row_hover, install_widget_row_hover, sanitize_filename,
    calc_table_pagesize,
)

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont, QBrush
from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QScrollArea, QFrame,
)
from qfluentwidgets import (
    PushButton, PrimaryPushButton, ToolButton, ComboBox, LineEdit,
    BodyLabel, CaptionLabel, StrongBodyLabel, FluentIcon as FIF,
)

from ui.components.frameless_dialog import (
    FramelessDialog, _position_dialog, _theme_colors,
)
from src.config import CfgParse
from src.touda import run_bg, get_vpn_url

PLUGIN_NAME = 'OA通知查看'
PLUGIN_VERSION = '1.1.0'
PLUGIN_AUTHOR = 'tiosa'
PLUGIN_PATH = Path(__file__).parent
PLUGIN_CFG = PLUGIN_PATH / 'config.toml'

# 使用与主程序一致的标识
hook = pluggy.HookimplMarker("toudawifi")  # 不能变动

OA_HOST = 'oa.stu.edu.cn'
OA_BASE = f'http://{OA_HOST}'
OA_HTTPS_BASE = f'https://{OA_HOST}'
OA_LIST_URL = OA_BASE + '/csweb/list.jsp'
OA_DETAIL_PATH_FMT = (
    '/page/maint/template/news/'
    'newstemplateprotal.jsp?templatetype=1&templateid=3&docid={}'
)
# 详情页路径（docid 可变）
OA_DETAIL_FMT = OA_BASE + OA_DETAIL_PATH_FMT
OA_DETAIL_HTTPS_FMT = OA_HTTPS_BASE + OA_DETAIL_PATH_FMT
# 附件下载地址（泛微 e-cology FileDownload）
OA_FILE_DL_FMT = (OA_BASE + '/weaver/weaver.file.FileDownload'
                  '?fileid={}&download=1&requestid=0')

DEFAULT_PAGESIZE = 20
MIN_PAGESIZE = 5
MAX_PAGESIZE = 100
DEFAULT_POLL_MINUTES = 10
NOTIFY_LOG_MAX = 20
READ_SET_MAX = 500      # 逐条已读记录上限（按 docid 保留最新）
DETAIL_CACHE_MAX = 20   # 通知详情内存缓存上限（含正文 HTML 与附件列表）
ROUTE_CACHE_TTL = 300   # 首选访问通道记忆时长（秒）
IMAGE_MAX_BYTES = 8 * 1024 * 1024

SEARCH_BATCH_SIZE = 1000    # 跨页搜索单批拉取条数（兼顾直连速度与 WebVPN 稳定性）
SEARCH_EXPAND_STEP = 2000   # 「搜更早」每次扩展条数
SEARCH_HEAD_SYNC_SIZE = 100 # 缓存过期时增量同步头部最新通知条数
SEARCH_CACHE_TTL = 300      # 搜索索引缓存头同步冷却时长（秒）
SEARCH_CACHE_MAX_DEPTS = 8  # 按发布单位缓存搜索索引的 LRU 上限
SEARCH_DEBOUNCE_MS = 350    # 输入防抖毫秒数
SEARCH_SCOPES = (
    (2000, '近 2000 条'),
    (5000, '近 5000 条'),
    (10000, '近 10000 条'),
    (0, '全部历史'),
    (-1, '仅当前页'),
)
DEFAULT_SEARCH_SCOPE = 2000
_VALID_SEARCH_SCOPES = {v for v, _ in SEARCH_SCOPES}

# 行解析：标题(完整内容在 title 属性) + 发布单位 + 发布日期
# 兼容 WebVPN 重写后的绝对 URL，只依赖 docid 还原详情链接
_ROW_RE = re.compile(
    r"href\s*=\s*['\"]([^'\"]*newstemplateprotal\.jsp\?[^'\"]*)['\"]"
    r"[^>]*title\s*=\s*['\"](?P<title>[^'\"]*)['\"].*?"
    r'<TD width="20%" align="center">(?P<dept>[^<]*)</TD>\s*'
    r'<TD width="20%" align="center">(?P<date>[^<]*)</TD>',
    re.S,
)
_DOCID_RE = re.compile(r'docid=(\d+)')
_DEPTS_RE = re.compile(r'<select[^>]*name\s*=\s*"fwdw".*?>(.*?)</select>', re.S)
_OPT_RE = re.compile(r'<option\s+value="([^"]*)"[^>]*>([^<]*)</option>')
# 附件行：<img ...>文件名<input type=hidden name=accessoryN value='fileid'>
_ATT_RE = re.compile(
    r"<img[^>]*>\s*(?P<name>[^<>]+?)\s*"
    r"<input[^>]*name\s*=\s*accessory\d+[^>]*value\s*=\s*'(?P<fid>\d+)'",
    re.I | re.S,
)
# WebVPN 重写后的 OA 域名（抓自 WebVPN 时还原为标准地址，便于统一走三级回退）
_WEBVPN_OA_RE = re.compile(
    r'https?://oa-stu-edu-cn(?:-s)?\.webvpn\.stu\.edu\.cn:8118',
    re.I,
)
# 详情正文末尾自带的“相关附件”区块（无论有无附件都会输出，统一剔除）
_ATT_BLOCK_RE = re.compile(
    r'(?is)<p[^>]*>\s*相关附件\s*[：:].*?</table\s*>\s*</p>',
)


# =========================================================================
# 插件配置（统一复用主程序 CfgParse 缓存，避免渲染列表时重复读盘）
# =========================================================================
def _cfg_obj() -> CfgParse:
    if not PLUGIN_CFG.exists():
        PLUGIN_CFG.parent.mkdir(parents=True, exist_ok=True)
        PLUGIN_CFG.touch()
    return CfgParse(str(PLUGIN_CFG))


def _load_cfg() -> dict:
    try:
        return _cfg_obj().get_all()
    except Exception:
        return {}


def _save_cfg(data):
    _cfg_obj().set_all(data)


def _get_cfg(section: str, option: str, default=None):
    try:
        return _cfg_obj().get(section, option, default)
    except Exception:
        return default


def _set_cfg(section: str, option: str, value):
    _cfg_obj().write(section, option, value, reload_first=False)


def _get_watermark() -> int:
    try:
        return int(_get_cfg('notice', 'watermark_docid', 0))
    except Exception:
        return 0


def _set_watermark(v: int):
    _set_cfg('notice', 'watermark_docid', int(v))


def _watermark_initialized() -> bool:
    """水位键是否已写入过（区分「首次运行建基线」与「用户重置为 0」）"""
    try:
        cfg = _load_cfg()
        return 'watermark_docid' in (cfg.get('notice') or {})
    except Exception:
        return False


def _load_read_set() -> set:
    """逐条已读集合：单条查看只记录自身，不推进水位、不波及其他未读"""
    try:
        raw = _get_cfg('notice', 'read_docids', []) or []
        return {int(x) for x in raw}
    except Exception:
        return set()


def _save_read_set(s):
    wm = _get_watermark()
    # 水位已覆盖的记录冗余，裁掉；按 docid 保留最新 READ_SET_MAX 条
    items = sorted({int(x) for x in s if int(x) > wm})[-READ_SET_MAX:]
    _set_cfg('notice', 'read_docids', items)


def _add_read_docid(v: int) -> bool:
    """记录单条已读；若实际发生状态变化返回 True"""
    v = int(v)
    if v <= _get_watermark():
        return False
    s = _load_read_set()
    if v in s:
        return False
    s.add(v)
    _save_read_set(s)
    return True


def _is_read(docid: int) -> bool:
    docid = int(docid)
    return docid <= _get_watermark() or docid in _load_read_set()


def _is_auto_pagesize() -> bool:
    try:
        val = _get_cfg('notice', 'auto_pagesize', True)
        if isinstance(val, str):
            return val.strip().lower() not in ('0', 'false', 'no', 'off')
        return bool(val)
    except Exception:
        return True


def _get_pagesize() -> int:
    try:
        v = int(_get_cfg('notice', 'pagesize', DEFAULT_PAGESIZE))
        return v if v > 0 else DEFAULT_PAGESIZE
    except Exception:
        return DEFAULT_PAGESIZE


def _get_poll_minutes() -> int:
    try:
        v = int(_get_cfg('notice', 'poll_minutes', DEFAULT_POLL_MINUTES))
        return v if v >= 0 else DEFAULT_POLL_MINUTES
    except Exception:
        return DEFAULT_POLL_MINUTES


def _get_search_scope() -> int:
    try:
        v = int(_get_cfg('notice', 'search_scope', DEFAULT_SEARCH_SCOPE))
        return v if v in _VALID_SEARCH_SCOPES else DEFAULT_SEARCH_SCOPE
    except Exception:
        return DEFAULT_SEARCH_SCOPE


def _set_search_scope(v: int):
    try:
        iv = int(v)
        if iv in _VALID_SEARCH_SCOPES:
            _set_cfg('notice', 'search_scope', iv)
    except Exception:
        pass


def _get_win_size(key: str, default_w: int, default_h: int,
                  min_w: int = 400, min_h: int = 320) -> tuple[int, int]:
    try:
        w = int(_get_cfg('window', f'{key}_w', default_w) or default_w)
        h = int(_get_cfg('window', f'{key}_h', default_h) or default_h)
        if w >= min_w and h >= min_h:
            return w, h
    except Exception:
        pass
    return default_w, default_h


def _save_win_size(key: str, w: int, h: int):
    try:
        if w >= 400 and h >= 320:
            _set_cfg('window', f'{key}_w', int(w))
            _set_cfg('window', f'{key}_h', int(h))
    except Exception:
        pass


def _get_notified() -> int:
    """已提醒水位（docid）：仅用于定时提醒去重，与“已读水位”独立"""
    try:
        return int(_get_cfg('notice', 'notified_docid', 0))
    except Exception:
        return 0


def _set_notified(v: int):
    _set_cfg('notice', 'notified_docid', int(v))


def _load_notify_log() -> list:
    import json
    try:
        return json.loads(str(_get_cfg('notify', 'log_json', '[]') or '[]'))
    except Exception:
        return []


def _append_notify_log(entries: list):
    import json
    log = _load_notify_log()
    log = list(log) + list(entries)
    log = log[-NOTIFY_LOG_MAX:]
    _set_cfg('notify', 'log_json', json.dumps(log, ensure_ascii=False))


def _html_to_text(html_str: str) -> str:
    """HTML 转纯文本（兜底展示用）"""
    s = html_str or ''
    s = re.sub(r'(?s)<!--.*?-->', '', s)              # Word 条件注释等
    s = re.sub(r'(?is)<(script|style|xml)[^>]*>.*?</\1>', '', s)
    s = re.sub(r'(?i)<img[^>]*>', ' [图片] ', s)
    s = re.sub(r'(?i)<br\s*/?>', '\n', s)
    s = re.sub(r'(?i)</(p|div|tr|li|h[1-6]|table)>', '\n', s)
    s = re.sub(r'(?i)</t[dh]>', '\t', s)
    s = re.sub(r'<[^>]+>', '', s)
    s = html.unescape(s)
    s = re.sub(r'[ \t]+\n', '\n', s)
    s = re.sub(r'\n{3,}', '\n\n', s)
    return s.strip()


def _to_https_and_http(url: str) -> tuple[str, str]:
    """将 http/https URL 拆为 (https_url, http_url) 一对"""
    parts = urlsplit((url or '').strip())
    if parts.scheme.lower() not in ('http', 'https') or not parts.netloc:
        return url, url
    https_u = urlunsplit(('https', parts.netloc, parts.path, parts.query, parts.fragment))
    http_u = urlunsplit(('http', parts.netloc, parts.path, parts.query, parts.fragment))
    return https_u, http_u


def _normalize_oa_url(url: str) -> str:
    """把 WebVPN 改写过的 OA 地址还原为标准 http://oa.stu.edu.cn/..."""
    return _WEBVPN_OA_RE.sub(OA_BASE, str(url or '').strip())


def _is_oa_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or '').lower()
    except Exception:
        return False
    return host == OA_HOST or host.startswith('oa-stu-edu-cn')


def _match_notice_rows(rows: list[dict], query: str) -> list[dict]:
    """按空格拆分多关键词（AND 匹配），同时检索标题、发布单位、日期与 docid"""
    terms = [t for t in str(query or '').strip().lower().split() if t]
    if not terms:
        return list(rows)
    matched = []
    for r in rows:
        haystack = (
            f"{r.get('title', '')}\n"
            f"{r.get('dept', '')}\n"
            f"{r.get('date', '')}\n"
            f"{r.get('docid', '')}"
        ).lower()
        if all(t in haystack for t in terms):
            matched.append(r)
    return matched


def _rows_date_span(rows: list[dict]) -> str:
    """返回通知列表覆盖的日期范围文本，如 '2026-06-07 ~ 2026-12-09'"""
    dates = [str(r.get('date') or '').strip() for r in rows if r.get('date')]
    if not dates:
        return ''
    lo, hi = min(dates), max(dates)
    return lo if lo == hi else f'{lo} ~ {hi}'


# =========================================================================
# OA 数据层：列表抓取、详情解析、图片加载与 HTTPS→HTTP 探测
# =========================================================================
class OAFetchError(Exception):
    pass


class OAClient:
    """OA 公开通知栏客户端

    访问策略（三级回退 + 首选通道记忆）：
      1. 直连（绕过系统代理，校园网直连最快最稳）
      2. 系统代理（部分代理环境下内网走代理可达）
      3. WebVPN 代理（校外访问兜底，需要 webvpn 已登录）
    成功通道记忆 ROUTE_CACHE_TTL 秒，避免校外每次请求/图片都空等 6 秒超时。
    """

    def __init__(self, webvpn=None, api=None):
        self.webvpn = webvpn
        self.api = api
        self._pools: dict[str, queue.LifoQueue] = {
            'direct': queue.LifoQueue(maxsize=4),
            'proxy': queue.LifoQueue(maxsize=4),
            'webvpn': queue.LifoQueue(maxsize=4),
        }
        self._route_lock = threading.Lock()
        self._preferred_route: str | None = None
        self._preferred_ts: float = 0.0
        self._merged_ca_cache: tuple[str, float, str] | None = None

    # ---- 连接池 ----

    @contextmanager
    def _borrow_session(self, mode: str):
        pool = self._pools[mode]
        try:
            s = pool.get_nowait()
        except queue.Empty:
            s = requests.Session()
            s.trust_env = (mode == 'proxy')
            s.verify = False
        try:
            yield s
        finally:
            try:
                if mode != 'webvpn':
                    s.cookies.clear()
                pool.put_nowait(s)
            except queue.Full:
                try:
                    s.close()
                except Exception:
                    pass

    def close(self):
        """释放连接池中的所有 HTTP 会话"""
        for pool in self._pools.values():
            while True:
                try:
                    s = pool.get_nowait()
                except queue.Empty:
                    break
                try:
                    s.close()
                except Exception:
                    pass

    def _ordered_routes(self) -> list[str]:
        base = ['direct', 'proxy', 'webvpn']
        if self.api is not None:
            try:
                env = self.api.get_network_env() if callable(getattr(self.api, 'get_network_env', None)) else {}
                if env.get('in_proxy_mode'):
                    pst = self.api.get_proxy_status() if callable(getattr(self.api, 'get_proxy_status', None)) else None
                    if pst is not None and (pst.is_effective or pst.proxy_running):
                        base = ['proxy', 'webvpn', 'direct']
                    else:
                        base = ['webvpn', 'proxy', 'direct']
            except Exception:
                pass
        with self._route_lock:
            pref = self._preferred_route
            ts = self._preferred_ts
        if pref in base and (time.monotonic() - ts) < ROUTE_CACHE_TTL:
            return [pref] + [r for r in base if r != pref]
        return base

    def _get_https_verify_target(self):
        """当 WebVPN 全局代理生效且本地根证书存在时，合并 certifi 与代理根证书，避免 MITM 导致误报 SSLError。"""
        if self.api is None or not callable(getattr(self.api, 'get_proxy_status', None)):
            return True
        try:
            pst = self.api.get_proxy_status()
            if pst is None or not pst.is_effective:
                return True
            ca_path = str(getattr(pst, 'ca_cert_path', '') or '').strip()
            if not ca_path:
                return True
            ca_file = Path(ca_path)
            if not ca_file.exists():
                return True
            mtime = ca_file.stat().st_mtime
            if self._merged_ca_cache and self._merged_ca_cache[0] == ca_path and self._merged_ca_cache[1] == mtime:
                if Path(self._merged_ca_cache[2]).exists():
                    return self._merged_ca_cache[2]
            import certifi
            base_pem = Path(certifi.where()).read_text(encoding='utf-8', errors='ignore')
            ca_pem = ca_file.read_text(encoding='utf-8', errors='ignore')
            out_path = str(ca_file.with_name('merged_ca_bundle.pem'))
            Path(out_path).write_text(base_pem.rstrip() + '\n\n' + ca_pem.strip() + '\n', encoding='utf-8')
            self._merged_ca_cache = (ca_path, mtime, out_path)
            return out_path
        except Exception:
            return True

    def _remember_route(self, route: str):
        with self._route_lock:
            self._preferred_route = route
            self._preferred_ts = time.monotonic()

    # ---- 请求 ----

    def _post_direct(self, data, trust_env: bool, timeout) -> str:
        mode = 'proxy' if trust_env else 'direct'
        with self._borrow_session(mode) as s:
            r = s.post(OA_LIST_URL, data=data, timeout=timeout)
        if r.status_code != 200:
            raise OAFetchError(f'HTTP {r.status_code}')
        return r.content.decode('gbk', errors='replace')

    def _post_webvpn(self, data, timeout) -> str:
        if self.webvpn is None:
            raise OAFetchError('未初始化 webvpn')
        self.webvpn.autoLogin()
        if not self.webvpn.twfid:
            raise OAFetchError('WebVPN 未登录')
        with self._borrow_session('webvpn') as s:
            s.cookies.set('TWFID', self.webvpn.twfid)
            r = s.post(get_vpn_url(OA_LIST_URL), data=data, timeout=timeout)
        if r.status_code != 200:
            raise OAFetchError(f'WebVPN HTTP {r.status_code}')
        return r.content.decode('gbk', errors='replace')

    def _post(self, data, read_timeout: int | None = None) -> str:
        rt_direct = int(read_timeout) if read_timeout else 10
        rt_vpn = max(rt_direct + 5, 15) if read_timeout else 15
        route_map = {
            'direct': ('直连', lambda: self._post_direct(data, False, (3, rt_direct))),
            'proxy': ('代理', lambda: self._post_direct(data, True, (3, rt_direct))),
            'webvpn': ('WebVPN', lambda: self._post_webvpn(data, (3, rt_vpn))),
        }
        errors = []
        for route in self._ordered_routes():
            label, fn = route_map[route]
            try:
                res = fn()
                self._remember_route(route)
                return res
            except Exception as e:
                errors.append(f'{label}: {e}')
        raise OAFetchError('; '.join(errors))

    def _get_direct(self, url, trust_env: bool, timeout) -> bytes:
        mode = 'proxy' if trust_env else 'direct'
        with self._borrow_session(mode) as s:
            r = s.get(url, timeout=timeout)
        if r.status_code != 200:
            raise OAFetchError(f'HTTP {r.status_code}')
        return r.content

    def _get_webvpn(self, url, timeout) -> bytes:
        if self.webvpn is None:
            raise OAFetchError('未初始化 webvpn')
        self.webvpn.autoLogin()
        if not self.webvpn.twfid:
            raise OAFetchError('WebVPN 未登录')
        with self._borrow_session('webvpn') as s:
            s.cookies.set('TWFID', self.webvpn.twfid)
            r = s.get(get_vpn_url(url), timeout=timeout)
        if r.status_code != 200:
            raise OAFetchError(f'WebVPN HTTP {r.status_code}')
        return r.content

    def _get(self, url: str) -> bytes:
        url = _normalize_oa_url(url)
        route_map = {
            'direct': ('直连', lambda: self._get_direct(url, False, (3, 15))),
            'proxy': ('代理', lambda: self._get_direct(url, True, (3, 15))),
            'webvpn': ('WebVPN', lambda: self._get_webvpn(url, (3, 20))),
        }
        errors = []
        for route in self._ordered_routes():
            label, fn = route_map[route]
            try:
                res = fn()
                self._remember_route(route)
                return res
            except Exception as e:
                errors.append(f'{label}: {e}')
        raise OAFetchError('; '.join(errors))

    def fetch_image(self, url: str) -> bytes:
        """下载通知正文里的图片（OA 内链走三级回退，外链直连→代理）"""
        url = _normalize_oa_url(url)
        try:
            if _is_oa_url(url):
                data = self._get(url)
                return data if data and len(data) <= IMAGE_MAX_BYTES else b''
            for mode in ('direct', 'proxy'):
                try:
                    with self._borrow_session(mode) as s:
                        r = s.get(url, timeout=(3, 8))
                    if r.status_code == 200 and r.content and len(r.content) <= IMAGE_MAX_BYTES:
                        return r.content
                except Exception:
                    continue
        except Exception:
            pass
        return b''

    # ---- 打开原页面前的 HTTPS 可达性探测 ----

    def probe_https_accessible(self, https_url: str, use_vpn: bool = False) -> bool:
        """探测 HTTPS 地址是否可正常访问（2xx/3xx 且无证书或网关错误）"""
        if not https_url or not https_url.lower().startswith('https://'):
            return False
        if use_vpn:
            if self.webvpn is None or not self.webvpn.twfid:
                return False
            vpn_url = get_vpn_url(https_url)
            if not vpn_url:
                return False
            try:
                with self._borrow_session('webvpn') as s:
                    s.cookies.set('TWFID', self.webvpn.twfid)
                    r = s.head(vpn_url, timeout=(2, 4), allow_redirects=True)
                    if r.status_code in (405, 501):
                        r.close()
                        r = s.get(vpn_url, timeout=(2, 4), allow_redirects=True, stream=True)
                    ok = 200 <= r.status_code < 400
                    r.close()
                    return ok
            except Exception:
                return False

        # 直连/代理模式：开启证书校验（代理生效时兼容合并代理本地根证书，避免 MITM 误报）
        verify_target = self._get_https_verify_target()
        for trust_env in (False, True):
            s = requests.Session()
            s.trust_env = trust_env
            try:
                r = s.head(https_url, timeout=(2, 3), verify=verify_target, allow_redirects=True)
                if r.status_code in (405, 501):
                    r.close()
                    r = s.get(https_url, timeout=(2, 3), verify=verify_target,
                              allow_redirects=True, stream=True)
                ok = (200 <= r.status_code < 400
                      and str(r.url or '').lower().startswith('https://'))
                r.close()
                return ok
            except requests.exceptions.SSLError:
                # 证书错误在直连与代理下均不可用，直接回退 HTTP
                return False
            except requests.exceptions.RequestException:
                continue
            finally:
                try:
                    s.close()
                except Exception:
                    pass
        return False

    def resolve_open_url(self, target, use_vpn: bool = False) -> tuple[str, str]:
        """解析待打开的原页面 URL：优先检测 HTTPS，不可访问则自动切换 HTTP。

        Returns:
            (final_url, scheme) 其中 scheme 为 'https' 或 'http'
        """
        if isinstance(target, int):
            base_url = OA_DETAIL_HTTPS_FMT.format(int(target))
        else:
            base_url = _normalize_oa_url(str(target or ''))
        https_url, http_url = _to_https_and_http(base_url)

        if use_vpn:
            if self.webvpn is None:
                raise OAFetchError('未初始化 WebVPN')
            self.webvpn.autoLogin()
            if not self.webvpn.twfid:
                raise OAFetchError('WebVPN 登录失败')
            if self.probe_https_accessible(https_url, use_vpn=True):
                return self.webvpn.create_url(https_url), 'https'
            return self.webvpn.create_url(http_url), 'http'

        if self.probe_https_accessible(https_url, use_vpn=False):
            return https_url, 'https'
        return http_url, 'http'

    # ---- 解析 ----

    @staticmethod
    def _parse_page(text: str) -> dict:
        rows = []
        for m in _ROW_RE.finditer(text):
            path = m.group(1)
            dm = _DOCID_RE.search(path)
            if not dm:
                continue
            rows.append({
                'docid': int(dm.group(1)),
                'title': html.unescape(m.group('title')).strip(),
                'dept': html.unescape(m.group('dept')).strip(),
                'date': html.unescape(m.group('date')).strip(),
            })

        def _hidden(name):
            m = re.search(rf'name\s*=\s*"{name}"[^>]*value\s*=\s*"([^"]*)"', text)
            return m.group(1) if m else ''

        try:
            total_count = int(_hidden('totalcount') or 0)
        except ValueError:
            total_count = 0
        try:
            total_pages = int(_hidden('totalindex') or 0)
        except ValueError:
            total_pages = 0

        depts = []
        dm = _DEPTS_RE.search(text)
        if dm:
            for om in _OPT_RE.finditer(dm.group(1)):
                depts.append((om.group(1), html.unescape(om.group(2)).strip()))

        return {
            'rows': rows,
            'total_count': total_count,
            'total_pages': max(total_pages, 1),
            'depts': depts,
        }

    # ---- 对外接口 ----

    def fetch_page(self, page: int = 1, fwdw: str = '-1',
                   pagesize: int = DEFAULT_PAGESIZE) -> dict:
        ps = int(pagesize)
        data = {
            'pageindex': max(int(page), 1),
            'pagesize': ps,
            'totalcount': 0,
            'totalindex': 0,
            'keyword': '',
            'fwdw': str(fwdw),
        }
        read_timeout = 25 if ps >= 500 else None
        return self._parse_page(self._post(data, read_timeout=read_timeout))

    @staticmethod
    def _strip_attachment_block(body_html: str) -> str:
        """剔除正文末尾的「相关附件」表（无论附件数为 0 还是多个，附件另行展示）"""
        cleaned = _ATT_BLOCK_RE.sub('', body_html)
        if cleaned == body_html and '相关附件' in body_html:
            # 兜底：若结构略有差异，截掉最后的“相关附件”区块
            idx = body_html.rfind('相关附件')
            tail = body_html[idx:]
            if 'accessory' in tail.lower() or '<table' in tail.lower():
                cleaned = body_html[:idx]
        # 去掉末尾多余 <hr /> 与纯空白占位段落
        cleaned = re.sub(r'(?is)<hr\s*/?>\s*$', '', cleaned).strip()
        return cleaned

    @staticmethod
    def _parse_detail(text: str, docid: int) -> dict:
        """解析详情页：标题 / 正文富文本 HTML / 纯文本兜底 / 附件清单"""
        inner = text
        m = re.search(r'id\s*=\s*"spanContent"[^>]*>(.*)', text, re.S | re.I)
        if m:
            inner = m.group(1)

        title = ''
        tm = re.search(r'<title>(.*?)</title>', inner, re.S | re.I)
        if tm:
            title = html.unescape(re.sub(r'\s+', ' ', tm.group(1))).strip()

        bm = re.search(r'<body[^>]*>(.*)</body>', inner, re.S | re.I)
        body_html = bm.group(1) if bm else inner

        attachments = []
        seen = set()
        for am in _ATT_RE.finditer(text):
            name = html.unescape(am.group('name')).strip()
            fid = am.group('fid')
            if not name or not fid or fid in seen:
                continue
            seen.add(fid)
            attachments.append({
                'fileid': int(fid),
                'filename': name,
                'url': OA_FILE_DL_FMT.format(fid),
            })

        # 正文剔除附件区并还原可能被 WebVPN 改写过的 OA 资源地址
        body_html = OAClient._strip_attachment_block(body_html)
        body_html = _WEBVPN_OA_RE.sub(OA_BASE, body_html)

        return {
            'docid': int(docid),
            'title': title,
            'html': body_html,
            'text': _html_to_text(body_html),
            'attachments': attachments,
        }

    def fetch_detail(self, docid: int) -> dict:
        """抓取并解析通知详情（正文 HTML + 纯文本 + 附件清单）"""
        raw = self._get(OA_DETAIL_FMT.format(int(docid)))
        return self._parse_detail(raw.decode('gbk', errors='replace'), int(docid))

    def download_attachment(self, fileid: int) -> bytes:
        """下载附件原始字节"""
        return self._get(OA_FILE_DL_FMT.format(int(fileid)))


# =========================================================================
# 通知列表对话框
# =========================================================================
class NoticeViewerDialog(FramelessDialog):
    def __init__(self, plugin, parent=None):
        super().__init__(parent, resizable=True)
        self.plugin = plugin
        self._closed = False
        self._initial_loaded = False
        self._loading = False
        self._requested_page = 1
        self._pending_goto = None
        self._page = 1
        self._total_pages = 1
        self._total_count = 0
        self._fwdw = '-1'
        self._browse_fwdw = '-1'
        self._pagesize = _get_pagesize()
        self._browse_pagesize = 0
        self._keep_docid: int | None = None
        self._depts = [('-1', '全部')]
        self._watermark = _get_watermark()
        self._all_rows: list[dict] = []

        # 跨页搜索状态与本地回退缓存（正常运行时优先共享 Plugin._search_cache）
        self._search_scope = _get_search_scope()
        self._search_token = 0
        self._searching = False
        self._search_stopped = False
        self._search_target = 0
        self._search_page = 1
        self._search_matches: list[dict] = []
        self._local_search_cache: OrderedDict[str, dict] = OrderedDict()

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(200)
        self._resize_timer.timeout.connect(self._on_resize_settled)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(SEARCH_DEBOUNCE_MS)
        self._search_timer.timeout.connect(self._on_search_debounce)

        self.setWindowTitle(PLUGIN_NAME)
        self._title_label.setText('汕大OA通知公告')

        bg, text, sec, border = _theme_colors()

        # ── 工具行：发布单位筛选 + 跨页搜索 + 刷新 ──
        bar = QWidget(self._outer)
        bar.setStyleSheet('background: transparent;')
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)

        lbl = BodyLabel('发布单位:', bar)
        lbl.setStyleSheet(f'color: {text}; background: transparent;')
        bl.addWidget(lbl)

        self.combo_dept = ComboBox(bar)
        self.combo_dept.setFixedWidth(168)
        self.combo_dept.currentIndexChanged.connect(self._on_dept_changed)
        bl.addWidget(self.combo_dept)

        self.edit_filter = LineEdit(bar)
        self.edit_filter.setPlaceholderText('搜索标题 / 单位 / 日期（支持空格多词，默认跨页搜近 2000 条）…')
        self.edit_filter.setClearButtonEnabled(True)
        self.edit_filter.returnPressed.connect(self._on_search_trigger)
        self.edit_filter.textChanged.connect(self._on_filter_text_changed)
        bl.addWidget(self.edit_filter, 1)

        self.btn_search = ToolButton(FIF.SEARCH, bar)
        self.btn_search.setToolTip('立即跨页搜索（回车）')
        self.btn_search.clicked.connect(lambda *_: self._on_search_trigger())
        bl.addWidget(self.btn_search)

        self.btn_refresh = ToolButton(FIF.SYNC, bar)
        self.btn_refresh.setToolTip('刷新 (F5)')
        self.btn_refresh.clicked.connect(lambda *_: self.reload())
        bl.addWidget(self.btn_refresh)
        self.add_content(bar, 0)

        # ── 搜索范围与进度控制条（输入关键词时自动展开，不占常规浏览空间） ──
        self.search_bar = QWidget(self._outer)
        self.search_bar.setStyleSheet('background: transparent;')
        sbl = QHBoxLayout(self.search_bar)
        sbl.setContentsMargins(0, 0, 0, 0)
        sbl.setSpacing(8)

        lbl_scope = CaptionLabel('搜索范围:', self.search_bar)
        lbl_scope.setStyleSheet(f'color: {sec}; background: transparent;')
        sbl.addWidget(lbl_scope)

        self.combo_scope = ComboBox(self.search_bar)
        self.combo_scope.setFixedWidth(128)
        scope_idx = 0
        for i, (val, label) in enumerate(SEARCH_SCOPES):
            self.combo_scope.addItem(label)
            if val == self._search_scope:
                scope_idx = i
        self.combo_scope.setCurrentIndex(scope_idx)
        self.combo_scope.currentIndexChanged.connect(self._on_scope_changed)
        sbl.addWidget(self.combo_scope)

        self.btn_expand = PushButton(FIF.HISTORY, f'搜更早 +{SEARCH_EXPAND_STEP}', self.search_bar)
        self.btn_expand.setToolTip('继续向更早的历史通知扩展搜索范围')
        self.btn_expand.clicked.connect(lambda *_: self._on_expand_search())
        self.btn_expand.setVisible(False)
        sbl.addWidget(self.btn_expand)

        self.btn_stop = PushButton(FIF.CANCEL, '停止', self.search_bar)
        self.btn_stop.setToolTip('停止继续拉取，保留当前已命中的搜索结果')
        self.btn_stop.clicked.connect(lambda *_: self._on_stop_search())
        self.btn_stop.setVisible(False)
        sbl.addWidget(self.btn_stop)

        self.lbl_coverage = CaptionLabel('', self.search_bar)
        self.lbl_coverage.setStyleSheet(f'color: {sec}; background: transparent;')
        self.lbl_coverage.setMinimumWidth(0)
        sbl.addWidget(self.lbl_coverage, 1)

        self.search_bar.setVisible(False)
        self.add_content(self.search_bar, 0)

        # ── 表格 ──
        self.table = QTableWidget(0, 3, self._outer)
        self.table.setHorizontalHeaderLabels(['标题', '发布单位', '发布日期'])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setStyleSheet(self._table_style())
        # 整行悬停高亮（替代 QSS 单格 ::item:hover）
        install_row_hover(self.table)
        self.table.itemDoubleClicked.connect(lambda *_: self.open_selected())
        self.add_content(self.table, 1)

        hint = CaptionLabel('💡 双击或按回车查看通知详情（支持二维码与图片显示）；红色为未读新通知', self._outer)
        hint.setStyleSheet(f'color: {sec}; background: transparent;')
        self.add_content(hint, 0)

        # ── 按钮行 ──
        self.btn_prev = PushButton(FIF.UP, '上一页', self._outer)
        self.btn_prev.clicked.connect(lambda *_: self.goto(self._current_page() - 1))
        self.btn_next = PushButton(FIF.DOWN, '下一页', self._outer)
        self.btn_next.clicked.connect(lambda *_: self.goto(self._current_page() + 1))
        self.btn_read = PushButton(FIF.ACCEPT, '全部标为已读', self._outer)
        self.btn_read.clicked.connect(lambda *_: self.mark_read())
        self.btn_open = PrimaryPushButton(FIF.LINK, '打开详情', self._outer)
        self.btn_open.clicked.connect(lambda *_: self.open_selected())
        btn_close = PushButton('关闭', self._outer)
        btn_close.clicked.connect(self.reject)
        self.add_buttons(self.btn_prev, self.btn_next, self.btn_read,
                         self.btn_open, btn_close)

        self.status_label = CaptionLabel('加载中…', self._outer)
        self.status_label.setStyleSheet(f'color: {sec}; background: transparent;')
        self.add_content(self.status_label, 0)

        w, h = _get_win_size('viewer', 820, 620, min_w=640, min_h=460)
        self.fit_initial_size(w, h, min_w=640, min_h=460, parent=parent)
        self.disable_auto_default()

    # ── 主题 ──

    def _table_style(self) -> str:
        bg, text, sec, border = _theme_colors()
        try:
            from qfluentwidgets import isDarkTheme
            dark = isDarkTheme()
        except Exception:
            dark = False
        if dark:
            return f"""
                QTableWidget {{
                    background: #252525; color: {text};
                    alternate-background-color: #2d2d2d;
                    border: 1px solid {border}; border-radius: 6px;
                    gridline-color: #333;
                }}
                QTableWidget::item:selected {{ background: #2B88D8; color: white; }}
                QHeaderView::section {{
                    background: #1e1e1e; color: #90CAF9; border: none;
                    padding: 6px; font-weight: bold;
                }}
            """
        return f"""
            QTableWidget {{
                background: #ffffff; color: {text};
                alternate-background-color: #f5f8fd;
                border: 1px solid {border}; border-radius: 6px;
                gridline-color: #e8f0fe;
            }}
            QTableWidget::item:selected {{ background: #0078D4; color: white; }}
            QHeaderView::section {{
                background: #f0f6ff; color: #0078D4; border: none;
                padding: 6px; font-weight: bold;
            }}
        """

    # ── 快捷键与关闭保护 ──

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_F5:
            self.reload()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            if self.table.hasFocus():
                self.open_selected()
            event.accept()
            return
        super().keyPressEvent(event)

    def _persist_geometry(self):
        if not self._is_maximized:
            _save_win_size('viewer', self.width(), self.height())

    def _mark_closed(self):
        if self._closed:
            return
        self._closed = True
        self._resize_timer.stop()
        self._search_timer.stop()
        self._search_token += 1
        self._searching = False
        self._persist_geometry()

    def reject(self):
        self._mark_closed()
        super().reject()

    def accept(self):
        self._mark_closed()
        super().accept()

    def closeEvent(self, event):
        self._mark_closed()
        super().closeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._initial_loaded:
            self._initial_loaded = True
            self.reload()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._initial_loaded and not self._closed and _is_auto_pagesize():
            self._resize_timer.start(200)

    def mouseReleaseEvent(self, event):
        was_resizing = bool(getattr(self, '_resize_edges', ''))
        super().mouseReleaseEvent(event)
        if was_resizing and self._initial_loaded and not self._closed and _is_auto_pagesize():
            self._resize_timer.start(50)

    def toggle_maximize(self):
        super().toggle_maximize()
        if self._initial_loaded and not self._closed and _is_auto_pagesize():
            self._resize_timer.start(50)

    # ── 数据加载 ──

    def _calc_pagesize(self) -> int:
        if not _is_auto_pagesize():
            return _get_pagesize()
        return calc_table_pagesize(
            self.table,
            min_rows=MIN_PAGESIZE,
            max_rows=MAX_PAGESIZE,
            fallback=_get_pagesize(),
        )

    def _on_resize_settled(self):
        if self._closed or not self._initial_loaded or not _is_auto_pagesize():
            return
        if getattr(self, '_resize_edges', ''):
            return
        new_ps = self._calc_pagesize()
        old_ps = self._pagesize
        if new_ps == old_ps:
            return
        if self._is_cross_page_search():
            first_idx = max(0, (self._search_page - 1) * old_ps)
            self._pagesize = new_ps
            total_pages = self._search_total_pages()
            self._search_page = min(first_idx // new_ps + 1, total_pages)
            self._keep_docid = self._selected_docid()
            self._render_search_results()
            return
        if (
            self._page == 1
            and self._total_count > 0
            and len(self._all_rows) >= self._total_count
            and self._total_count <= min(old_ps, new_ps)
        ):
            self._pagesize = new_ps
            self._total_pages = 1
            return
        first_idx = max(0, (self._page - 1) * old_ps)
        new_page = first_idx // new_ps + 1
        self._pagesize = new_ps
        if self._total_count > 0:
            self._total_pages = max(1, (self._total_count + new_ps - 1) // new_ps)
            new_page = min(new_page, self._total_pages)
        else:
            self._total_pages = max(self._total_pages, new_page)
        self._keep_docid = self._selected_docid()
        self.goto(new_page)

    def reload(self):
        self._resize_timer.stop()
        new_ps = self._calc_pagesize()
        self._pagesize = new_ps
        if self._is_cross_page_search():
            self._start_search(force_sync=True, reset_page=False)
            return
        if self._browse_pagesize and new_ps != self._browse_pagesize and self._total_count > 0:
            self._total_pages = max(1, (self._total_count + new_ps - 1) // new_ps)
        self.goto(self._page)

    def goto(self, page: int):
        if self._is_cross_page_search():
            total_pages = self._search_total_pages()
            self._search_page = max(1, min(int(page), total_pages))
            self._render_search_results()
            return
        page = max(int(page), 1)
        if self._total_pages and page > self._total_pages:
            page = self._total_pages
        if self._loading:
            # 加载中：记录为待办请求，当前请求完成后自动继续
            self._pending_goto = (page, self._fwdw)
            return
        self._page = page
        self._loading = True
        self._requested_page = page
        self._set_status(f'加载第 {page} 页…')
        self._set_paging_enabled(False)

        plugin = self.plugin
        fwdw = self._fwdw
        pagesize = self._pagesize

        def job():
            return plugin.client.fetch_page(page, fwdw, pagesize)

        run_bg(
            job,
            'oa_notice',
            lambda res, _f=fwdw, _ps=pagesize: self._on_loaded(res, _f, _ps),
            log_level=None,
        )

    def _on_loaded(self, result, loaded_fwdw: str | None = None,
                   loaded_pagesize: int | None = None):
        if self._closed:
            return
        self._loading = False

        if isinstance(result, Exception):
            self._keep_docid = None
            if not self._is_cross_page_search():
                self._set_paging_enabled(True)
                self._set_status(f'加载失败: {result}')
            return

        fwdw_key = str(self._fwdw if loaded_fwdw is None else loaded_fwdw)
        rows = result.get('rows', [])
        self._all_rows = list(rows)
        self._browse_fwdw = fwdw_key
        self._browse_pagesize = int(
            self._pagesize if loaded_pagesize is None else loaded_pagesize
        )
        self._total_pages = max(int(result.get('total_pages') or 1), 1)
        self._total_count = int(result.get('total_count') or 0)

        # 若该单位已有搜索缓存且当前拉的是第 1 页，顺手将最新通知并入缓存头部
        if self._requested_page == 1 and rows:
            entry = self._get_cache_entry(fwdw_key, create=False)
            if entry is not None and entry['rows']:
                self._merge_head_rows(entry, rows, self._total_count, allow_reset=False)

        # 发布单位下拉：保留当前选择
        depts = result.get('depts') or []
        if depts:
            self._depts = [('-1', '全部')] + [d for d in depts if d[0] != '-1']
            self._fill_depts()

        # 首次运行建立基线水位，避免全部标红；
        # 用户主动重置（水位=0）后不再重建基线，保持全部为新
        if not _watermark_initialized() and rows:
            self._watermark = max(r['docid'] for r in rows)
            _set_watermark(self._watermark)

        self._page = self._requested_page
        if not self._is_cross_page_search():
            self._apply_filter()
            self._set_paging_enabled(True)

        # 若在第 1 页「全部」视图，同步菜单中的新通知计数
        if self._page == 1 and fwdw_key == '-1':
            self._sync_unread_badge()

        # 处理加载期间积累的翻页/筛选请求
        pending = self._pending_goto
        self._pending_goto = None
        if pending and not self._is_cross_page_search():
            self._fwdw = pending[1]
            self.goto(pending[0])

    # ── 跨页搜索与缓存 ──

    def _is_cross_page_search(self) -> bool:
        return bool(self.edit_filter.text().strip()) and self._search_scope != -1

    def _current_page(self) -> int:
        return self._search_page if self._is_cross_page_search() else self._page

    def _search_total_pages(self) -> int:
        ps = max(int(self._pagesize or DEFAULT_PAGESIZE), 1)
        return max(1, (len(self._search_matches) + ps - 1) // ps)

    def _search_cache(self) -> OrderedDict:
        cache = getattr(self.plugin, '_search_cache', None)
        if isinstance(cache, OrderedDict):
            return cache
        return self._local_search_cache

    def _get_cache_entry(self, fwdw: str, create: bool = False) -> dict | None:
        cache = self._search_cache()
        key = str(fwdw)
        entry = cache.get(key)
        if entry is not None:
            cache.move_to_end(key)
            return entry
        if not create:
            return None
        entry = {
            'rows': [],
            'docids': set(),
            'next_page': 1,
            'total_count': 0,
            'exhausted': False,
            'synced_ts': 0.0,
        }
        cache[key] = entry
        cache.move_to_end(key)
        while len(cache) > SEARCH_CACHE_MAX_DEPTS:
            cache.popitem(last=False)
        return entry

    @staticmethod
    def _merge_head_rows(entry: dict, rows: list[dict], total_count: int,
                         allow_reset: bool = True) -> bool:
        """将头部最新通知合并进缓存；若全部未命中（说明新增超过同步批大小），重置缓存重拉"""
        if not entry['rows']:
            return False
        new_rows = [r for r in rows if int(r['docid']) not in entry['docids']]
        if (
            allow_reset
            and len(rows) >= SEARCH_HEAD_SYNC_SIZE
            and len(new_rows) == len(rows)
        ):
            entry['rows'].clear()
            entry['docids'].clear()
            entry['next_page'] = 1
            entry['exhausted'] = False
            entry['synced_ts'] = 0.0
            entry['total_count'] = max(entry['total_count'], int(total_count or 0))
            return True
        if new_rows:
            entry['rows'] = new_rows + entry['rows']
            for r in new_rows:
                entry['docids'].add(int(r['docid']))
        entry['total_count'] = max(entry['total_count'], int(total_count or 0))
        entry['synced_ts'] = time.monotonic()
        return False

    @staticmethod
    def _append_batch_rows(entry: dict, result: dict, requested_page: int):
        rows = result.get('rows') or []
        total_count = int(result.get('total_count') or 0)
        total_pages = max(int(result.get('total_pages') or 1), 1)
        if requested_page == 1 and not entry['rows']:
            entry['synced_ts'] = time.monotonic()
        for r in rows:
            did = int(r['docid'])
            if did not in entry['docids']:
                entry['docids'].add(did)
                entry['rows'].append(r)
        entry['next_page'] = max(int(entry['next_page']), int(requested_page) + 1)
        entry['total_count'] = max(int(entry['total_count']), total_count)
        if (
            not rows
            or len(rows) < SEARCH_BATCH_SIZE
            or (entry['total_count'] > 0 and len(entry['rows']) >= entry['total_count'])
            or entry['next_page'] > total_pages
        ):
            entry['exhausted'] = True

    def _set_search_bar_visible(self, visible: bool):
        visible = bool(visible)
        if self.search_bar.isVisible() == visible:
            return
        self.search_bar.setVisible(visible)
        for lay in (
            getattr(self, '_content_layout', None),
            getattr(self, '_outerLayout', None),
            self.layout(),
        ):
            if lay is not None:
                lay.activate()

    def _restore_browse_view(self):
        """退出跨页搜索（或切回仅当前页）时同步常规列表条数与当前窗口高度"""
        self._resize_timer.stop()
        cur_ps = self._calc_pagesize()
        need_reload = False

        if self._browse_fwdw != self._fwdw:
            self._page = 1
            self._pagesize = cur_ps
            need_reload = True
        elif self._browse_pagesize == 0:
            self._pagesize = cur_ps
            need_reload = not self._loading
        elif self._browse_pagesize != cur_ps:
            old_ps = self._browse_pagesize
            if (
                self._page == 1
                and self._total_count > 0
                and len(self._all_rows) >= self._total_count
                and self._total_count <= min(old_ps, cur_ps)
            ):
                self._pagesize = cur_ps
                self._browse_pagesize = cur_ps
                self._total_pages = 1
            else:
                first_idx = max(0, (self._page - 1) * old_ps)
                new_page = first_idx // cur_ps + 1
                self._pagesize = cur_ps
                if self._total_count > 0:
                    self._total_pages = max(1, (self._total_count + cur_ps - 1) // cur_ps)
                    new_page = min(new_page, self._total_pages)
                else:
                    self._total_pages = max(self._total_pages, new_page)
                self._page = new_page
                need_reload = True
        else:
            self._pagesize = cur_ps

        if need_reload:
            self.goto(self._page)
        else:
            self._apply_filter()
            self._set_paging_enabled(not self._loading)

    def _on_filter_text_changed(self, text: str):
        kw = text.strip()
        if not kw:
            self._exit_search_mode()
            return
        was_hidden = not self.search_bar.isVisible()
        self._set_search_bar_visible(True)
        if was_hidden and _is_auto_pagesize() and self._search_scope != -1:
            self._pagesize = self._calc_pagesize()
        if self._search_scope == -1:
            self._search_timer.stop()
            self._search_token += 1
            self._searching = False
            self._search_stopped = False
            self._update_search_controls()
            self._apply_filter()
            return

        # 先基于已有缓存（或当前页）即时刷新，避免用户输入时界面空等
        self._search_page = 1
        entry = self._get_cache_entry(self._fwdw, create=False)
        if self._searching:
            # 正在扫描同一单位的批次：直接按新关键词重算当前结果，避免重复派发同一批次请求
            self._search_timer.stop()
            if entry is not None and entry['rows']:
                self._render_search_results()
            return
        if entry is not None and entry['rows']:
            self._render_search_results()
            stale = (time.monotonic() - entry['synced_ts']) > SEARCH_CACHE_TTL
            target = 0 if self._search_scope == 0 else max(self._search_scope, len(entry['rows']))
            need_more = (not entry['exhausted']) and (target == 0 or len(entry['rows']) < target)
            if not stale and not need_more:
                self._search_timer.stop()
                self._searching = False
                self._update_search_controls()
                return
        elif self._browse_fwdw == self._fwdw:
            # 尚无缓存时先展示当前页预览，同时防抖启动跨页拉取
            self._search_matches = _match_notice_rows(self._all_rows, kw)
            self._fill_table(self._search_matches)
            self._set_paging_enabled(False)
            self._update_search_controls()
            self._set_status(
                f'当前页预览命中 {len(self._search_matches)} / {len(self._all_rows)} 条 · 即将自动跨页搜索…')

        self._search_timer.start(SEARCH_DEBOUNCE_MS)

    def _on_search_debounce(self):
        if self._closed or not self.edit_filter.text().strip():
            return
        self._start_search(reset_page=True)

    def _on_search_trigger(self):
        self._search_timer.stop()
        kw = self.edit_filter.text().strip()
        if not kw:
            self._exit_search_mode()
            return
        was_hidden = not self.search_bar.isVisible()
        self._set_search_bar_visible(True)
        if was_hidden and _is_auto_pagesize() and self._search_scope != -1:
            self._pagesize = self._calc_pagesize()
        self._start_search(reset_page=True)

    def _on_scope_changed(self, index: int):
        if 0 <= index < len(SEARCH_SCOPES):
            self._search_scope = SEARCH_SCOPES[index][0]
            _set_search_scope(self._search_scope)
        kw = self.edit_filter.text().strip()
        if not kw:
            return
        if self._search_scope == -1:
            self._search_timer.stop()
            self._search_token += 1
            self._searching = False
            self._search_stopped = False
            self._update_search_controls()
            self._restore_browse_view()
            return
        if _is_auto_pagesize():
            self._pagesize = self._calc_pagesize()
        self._start_search(reset_page=True)

    def _on_expand_search(self):
        if not self._is_cross_page_search():
            return
        entry = self._get_cache_entry(self._fwdw, create=True)
        if entry['exhausted']:
            return
        next_target = len(entry['rows']) + SEARCH_EXPAND_STEP
        self._start_search(target_override=next_target, reset_page=False)

    def _on_stop_search(self):
        if not self._searching:
            return
        self._search_stopped = True
        self._search_token += 1
        self._searching = False
        self._render_search_results()

    def _exit_search_mode(self):
        self._search_timer.stop()
        self._search_token += 1
        self._searching = False
        self._search_stopped = False
        self._search_matches = []
        self._search_page = 1
        self._set_search_bar_visible(False)
        self._restore_browse_view()

    def _start_search(self, target_override: int | None = None,
                      force_sync: bool = False, reset_page: bool = True):
        kw = self.edit_filter.text().strip()
        if not kw:
            self._exit_search_mode()
            return
        if self._search_scope == -1:
            self._search_token += 1
            self._searching = False
            self._search_stopped = False
            self._update_search_controls()
            self._apply_filter()
            self._set_paging_enabled(not self._loading)
            return

        self._search_timer.stop()
        self._search_stopped = False
        if reset_page:
            self._search_page = 1

        fwdw = self._fwdw
        entry = self._get_cache_entry(fwdw, create=True)
        if target_override is not None:
            target = int(target_override)
        elif self._search_scope == 0:
            target = 0
        else:
            target = max(int(self._search_scope), len(entry['rows']))
        self._search_target = target

        stale = bool(entry['rows']) and (
            force_sync or (time.monotonic() - entry['synced_ts']) > SEARCH_CACHE_TTL
        )
        need_more = (not entry['exhausted']) and (target == 0 or len(entry['rows']) < target)

        self._search_token += 1
        token = self._search_token

        if not stale and not need_more:
            self._searching = False
            self._render_search_results()
            return

        self._searching = True
        if entry['rows']:
            self._render_search_results()
        else:
            self._update_search_controls()
            scope_text = '全部历史' if target == 0 else f'近 {target} 条'
            self._set_status(f'正在搜索“{kw}”（{scope_text}）…')

        if stale:
            self._dispatch_search_head_sync(token, fwdw, target)
        else:
            self._dispatch_search_batch(token, fwdw, entry['next_page'], target)

    def _dispatch_search_head_sync(self, token: int, fwdw: str, target: int):
        plugin = self.plugin

        def job():
            return plugin.client.fetch_page(1, fwdw, SEARCH_HEAD_SYNC_SIZE)

        run_bg(
            job,
            'oa_search',
            lambda res, _t=token, _f=fwdw, _tg=target: self._on_search_head_synced(_t, _f, _tg, res),
            log_level=None,
        )

    def _on_search_head_synced(self, token: int, fwdw: str, target: int, result):
        if self._closed:
            return
        if isinstance(result, Exception):
            if token != self._search_token or fwdw != self._fwdw:
                return
            self._searching = False
            self._render_search_results(error=result)
            return

        entry = self._get_cache_entry(fwdw, create=True)
        self._merge_head_rows(
            entry,
            result.get('rows') or [],
            int(result.get('total_count') or 0),
            allow_reset=True,
        )
        depts = result.get('depts') or []
        if depts and len(self._depts) <= 1:
            self._depts = [('-1', '全部')] + [d for d in depts if d[0] != '-1']
            self._fill_depts()

        if token != self._search_token or fwdw != self._fwdw or not self._is_cross_page_search():
            return

        need_more = (
            not entry['exhausted']
            and (target == 0 or len(entry['rows']) < target)
            and not self._search_stopped
        )
        if need_more:
            self._render_search_results()
            self._dispatch_search_batch(token, fwdw, entry['next_page'], target)
        else:
            self._searching = False
            self._render_search_results()

    def _dispatch_search_batch(self, token: int, fwdw: str, req_page: int, target: int):
        plugin = self.plugin

        def job():
            return plugin.client.fetch_page(req_page, fwdw, SEARCH_BATCH_SIZE)

        run_bg(
            job,
            'oa_search',
            lambda res, _t=token, _f=fwdw, _p=req_page, _tg=target: (
                self._on_search_batch_loaded(_t, _f, _p, _tg, res)
            ),
            log_level=None,
        )

    def _on_search_batch_loaded(self, token: int, fwdw: str, req_page: int,
                                target: int, result):
        if self._closed:
            return
        if isinstance(result, Exception):
            if token != self._search_token or fwdw != self._fwdw:
                return
            self._searching = False
            self._render_search_results(error=result)
            return

        entry = self._get_cache_entry(fwdw, create=True)
        self._append_batch_rows(entry, result, req_page)

        depts = result.get('depts') or []
        if depts and len(self._depts) <= 1:
            self._depts = [('-1', '全部')] + [d for d in depts if d[0] != '-1']
            self._fill_depts()

        if token != self._search_token or fwdw != self._fwdw or not self._is_cross_page_search():
            return

        if self._search_matches:
            self._keep_docid = self._selected_docid()

        has_more = (
            not entry['exhausted']
            and (target == 0 or len(entry['rows']) < target)
            and not self._search_stopped
        )
        if has_more:
            self._render_search_results()
            self._dispatch_search_batch(token, fwdw, entry['next_page'], target)
        else:
            self._searching = False
            self._render_search_results()

    def _update_search_controls(self):
        is_cross = self._is_cross_page_search()
        entry = self._get_cache_entry(self._fwdw, create=False) if is_cross else None
        exhausted = bool(entry and entry['exhausted'])
        has_rows = bool(entry and entry['rows'])

        self.btn_stop.setVisible(is_cross and self._searching)
        self.btn_expand.setVisible(is_cross and not self._searching and has_rows and not exhausted)

        if is_cross and has_rows:
            span = _rows_date_span(entry['rows'])
            self.lbl_coverage.setText(f'覆盖 {span}' if span else '')
        else:
            self.lbl_coverage.setText('')

    def _render_search_results(self, error: Exception | None = None):
        kw = self.edit_filter.text().strip()
        entry = self._get_cache_entry(self._fwdw, create=False)
        corpus = entry['rows'] if entry else []
        self._search_matches = _match_notice_rows(corpus, kw)

        ps = max(int(self._pagesize or DEFAULT_PAGESIZE), 1)
        total_pages = self._search_total_pages()
        self._search_page = max(1, min(self._search_page, total_pages))
        start = (self._search_page - 1) * ps
        page_rows = self._search_matches[start:start + ps]

        self._fill_table(page_rows)
        self._set_paging_enabled(True)
        self._update_search_controls()

        scanned = len(corpus)
        total = int(entry['total_count']) if entry else 0
        exhausted = bool(entry and entry['exhausted'])
        span = _rows_date_span(corpus)
        span_part = f'（{span}）' if span else ''
        hits = len(self._search_matches)

        if error is not None:
            if scanned:
                self._set_status(
                    f'扩展搜索出错（已保留已扫描的 {scanned} 条，命中 {hits} 条）: {error}')
            else:
                self._set_status(f'搜索失败: {error}')
            return

        if self._searching:
            total_part = f' / {total}' if total > scanned else ''
            self._set_status(
                f'正在搜索“{kw}”：已扫描 {scanned}{total_part} 条{span_part}，命中 {hits} 条…')
            return

        if self._search_stopped:
            total_part = f' / {total}' if total > scanned else ''
            self._set_status(
                f'已暂停搜索“{kw}”：已扫描 {scanned}{total_part} 条{span_part}，'
                f'命中 {hits} 条 · 第 {self._search_page} / {total_pages} 页')
            return

        if hits == 0:
            if exhausted:
                self._set_status(f'搜索“{kw}”：已搜完全部 {scanned} 条{span_part}，无匹配结果')
            else:
                self._set_status(
                    f'搜索“{kw}”：近 {scanned} 条{span_part}中无匹配，可点「搜更早」扩大范围')
            return

        scope_desc = f'全部 {scanned} 条' if exhausted else f'近 {scanned} 条'
        self._set_status(
            f'搜索“{kw}”：在{scope_desc}{span_part}中命中 {hits} 条 · '
            f'第 {self._search_page} / {total_pages} 页')

    def _filtered_rows(self) -> list[dict]:
        return _match_notice_rows(self._all_rows, self.edit_filter.text())

    def _apply_filter(self, *_):
        rows = self._filtered_rows()
        self._fill_table(rows)
        kw = self.edit_filter.text().strip()
        if kw:
            self._set_status(
                f'第 {self._page} / {self._total_pages} 页 · 当前页筛选命中 {len(rows)} / {len(self._all_rows)} 条')
        elif self._total_count or self._all_rows:
            self._set_status(
                f'第 {self._page} / {self._total_pages} 页 · 共 {self._total_count} 条')

    def _sync_unread_badge(self):
        wm = self._watermark
        read_set = _load_read_set()
        unread = sum(
            1 for r in self._all_rows
            if int(r['docid']) > wm and int(r['docid']) not in read_set
        )
        self.plugin.set_new_count(unread)

    def _fill_depts(self):
        current = self._fwdw
        self.combo_dept.blockSignals(True)
        self.combo_dept.clear()
        idx = 0
        for i, (value, label) in enumerate(self._depts):
            self.combo_dept.addItem(label)
            if value == current:
                idx = i
        self.combo_dept.setCurrentIndex(idx)
        self.combo_dept.blockSignals(False)

    def _fill_table(self, rows):
        self.table.setRowCount(0)
        wm = self._watermark
        read_set = _load_read_set()
        keep_docid = self._keep_docid
        self._keep_docid = None
        selected_row = 0
        try:
            from qfluentwidgets import isDarkTheme
            new_color = QColor('#ff7d7d' if isDarkTheme() else '#e05252')
        except Exception:
            new_color = QColor('#e05252')
        for row in rows:
            r = self.table.rowCount()
            self.table.insertRow(r)
            docid = int(row['docid'])
            if keep_docid is not None and docid == int(keep_docid):
                selected_row = r
            is_new = docid > wm and docid not in read_set

            title_item = QTableWidgetItem(row['title'])
            title_item.setData(Qt.UserRole, row['docid'])
            if is_new:
                title_item.setForeground(new_color)
                f = QFont(self.table.font())
                f.setBold(True)
                title_item.setFont(f)
            self.table.setItem(r, 0, title_item)
            self.table.setItem(r, 1, QTableWidgetItem(row['dept']))
            self.table.setItem(r, 2, QTableWidgetItem(row['date']))

        if rows:
            self.table.selectRow(selected_row)

    def _set_status(self, msg: str):
        try:
            self.status_label.setText(msg)
        except RuntimeError:
            pass

    def _set_paging_enabled(self, enabled: bool):
        try:
            if self._is_cross_page_search():
                cur = self._search_page
                total = self._search_total_pages()
            else:
                cur = self._page
                total = self._total_pages
            self.btn_prev.setEnabled(enabled and cur > 1)
            self.btn_next.setEnabled(enabled and cur < total)
        except RuntimeError:
            pass

    def _on_dept_changed(self, index: int):
        if 0 <= index < len(self._depts):
            self._fwdw = self._depts[index][0]
        self._page = 1
        if self._is_cross_page_search():
            self._start_search(reset_page=True)
        else:
            self.reload()

    # ── 操作 ──

    def _selected_docid(self) -> int | None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows:
            return None
        item = self.table.item(rows[0].row(), 0)
        if item is None:
            return None
        return item.data(Qt.UserRole)

    def _mark_item_read(self, docid: int):
        """标记单条通知已读：仅记录该条，不影响其他未读通知"""
        docid = int(docid or 0)
        if not docid or _is_read(docid):
            return
        _add_read_docid(docid)
        for r in range(self.table.rowCount()):
            item = self.table.item(r, 0)
            if item is None:
                continue
            v = item.data(Qt.UserRole)
            if v and int(v) == docid:
                item.setForeground(QBrush())
                item.setFont(QFont(self.table.font()))
                break
        if self._page == 1 and self._browse_fwdw == '-1':
            self._sync_unread_badge()

    def mark_read(self):
        if self._is_cross_page_search():
            wm = self._watermark
            read_set = _load_read_set()
            changed = 0
            for r in self._search_matches:
                did = int(r.get('docid') or 0)
                if did > wm and did not in read_set:
                    read_set.add(did)
                    changed += 1
            if changed:
                _save_read_set(read_set)
                self._render_search_results()
                if self._browse_fwdw == '-1' and self._page == 1:
                    self._sync_unread_badge()
                self._set_status(f'已将当前搜索命中的 {changed} 条未读通知标为已读')
            else:
                self._set_status('当前搜索命中的通知均已读')
            return

        docids = [int(r['docid']) for r in self._all_rows if r.get('docid')]
        if not docids:
            for r in range(self.table.rowCount()):
                item = self.table.item(r, 0)
                if item is not None:
                    v = item.data(Qt.UserRole)
                    if v:
                        docids.append(int(v))
        if docids:
            self._watermark = max(self._watermark, max(docids))
            _set_watermark(self._watermark)
            # 水位已覆盖全部可见通知，清掉冗余的逐条已读记录
            _save_read_set(_load_read_set())
            self._apply_filter()
            self.plugin.set_new_count(0)
        self._set_status(f'已全部标为已读（水位 docid={self._watermark}）')

    def open_selected(self):
        docid = self._selected_docid()
        if docid is None:
            self.plugin.sdk.show_message('提示', '请先选中一条通知')
            return
        meta = {'docid': int(docid)}
        rows = (self.table.selectionModel().selectedRows()
                if self.table.selectionModel() else [])
        if rows:
            r = rows[0].row()
            for key, col in (('title', 0), ('dept', 1), ('date', 2)):
                it = self.table.item(r, col)
                if it is not None:
                    meta[key] = it.text()
        # 双击打开即自动标记已读
        self._mark_item_read(int(docid))
        self.plugin.open_notice_detail(docid, parent=self, meta=meta)


# =========================================================================
# 通知详情对话框（富文本图文正文 + 二维码显示 + 附件下载 + 智能原页面跳转）
# =========================================================================
class NoticeDetailDialog(FramelessDialog):
    def __init__(self, plugin, item: dict, parent=None):
        super().__init__(parent, resizable=True)
        self.plugin = plugin
        self.item = dict(item or {})
        self.docid = int(self.item.get('docid') or 0)
        self._closed = False
        self._detail = None
        self._dl_state = {}  # fileid -> {'btn': btn, 'path': path}
        self._opening_url = False

        self.setWindowTitle(PLUGIN_NAME)
        self._title_label.setText('通知详情')

        bg, text, sec, border = _theme_colors()

        # ── 标题与元信息 ──
        self.head_label = StrongBodyLabel(
            self.item.get('title') or f'通知 #{self.docid}', self._outer)
        self.head_label.setWordWrap(True)
        self.head_label.setStyleSheet(f'color: {text}; background: transparent;')
        self.add_content(self.head_label, 0)

        meta = '  ·  '.join(
            x for x in (self.item.get('dept'), self.item.get('date')) if x)
        self.meta_label = CaptionLabel(meta or '加载中…', self._outer)
        self.meta_label.setStyleSheet(f'color: {sec}; background: transparent;')
        self.add_content(self.meta_label, 0)

        # ── 正文（富文本：支持二维码 base64 / OA 内链图片 / 原排版 / 右键保存图片） ──
        self.body_view = RichHtmlBrowser(
            self._outer,
            base_url=OA_BASE + '/',
            image_fetcher=plugin.client.fetch_image,
            link_handler=self._open_body_link,
            bg_name='oa_img',
        )
        self.body_view.setStyleSheet(
            f'QTextBrowser {{ background: #ffffff; color: #1f1f1f;'
            f' border: 1px solid {border}; border-radius: 6px; padding: 10px;'
            f' selection-background-color: #2B88D8; }}')
        self.body_view.setMinimumHeight(180)
        self.body_view.show_message('正文加载中…')
        self.add_content(self.body_view, 3)

        # ── 附件区（多附件可滚动，无附件时折叠节省空间） ──
        self.att_label = CaptionLabel('附件加载中…', self._outer)
        self.att_label.setStyleSheet(f'color: {sec}; background: transparent;')
        self.add_content(self.att_label, 0)

        self.att_scroll = QScrollArea(self._outer)
        self.att_scroll.setWidgetResizable(True)
        self.att_scroll.setFrameShape(QFrame.NoFrame)
        self.att_scroll.setMaximumHeight(124)
        self.att_scroll.setStyleSheet('QScrollArea { background: transparent; }')
        self.att_box = QWidget()
        self.att_box.setStyleSheet('background: transparent;')
        self.att_layout = QVBoxLayout(self.att_box)
        self.att_layout.setContentsMargins(0, 0, 0, 0)
        self.att_layout.setSpacing(4)
        self.att_scroll.setWidget(self.att_box)
        self.att_scroll.setVisible(False)
        self.add_content(self.att_scroll, 0)

        self.status_label = CaptionLabel('', self._outer)
        self.status_label.setStyleSheet(f'color: {sec}; background: transparent;')
        self.add_content(self.status_label, 0)

        # ── 按钮 ──
        self.btn_refresh = ToolButton(FIF.SYNC, self._outer)
        self.btn_refresh.setToolTip('重新加载通知详情')
        self.btn_refresh.clicked.connect(lambda *_: self._load(force=True))
        self.btn_open_vpn = PushButton(FIF.VPN, 'WebVPN 打开', self._outer)
        self.btn_open_vpn.setToolTip('通过 WebVPN 在浏览器中打开原页面（优先 HTTPS，不可用自动换 HTTP）')
        self.btn_open_vpn.clicked.connect(lambda *_: self.open_original(use_vpn=True))
        self.btn_open = PrimaryPushButton(FIF.GLOBE, '打开原页面', self._outer)
        self.btn_open.setToolTip('在浏览器中打开原页面（先检测 HTTPS 是否可访问，不可用自动切换 HTTP）')
        self.btn_open.clicked.connect(lambda *_: self.open_original(use_vpn=False))
        btn_close = PushButton('关闭', self._outer)
        btn_close.clicked.connect(self.reject)
        self.add_buttons(self.btn_refresh, btn_close, self.btn_open_vpn, self.btn_open)

        w, h = _get_win_size('detail', 840, 680, min_w=580, min_h=480)
        self.fit_initial_size(w, h, min_w=580, min_h=480, parent=parent)
        self.disable_auto_default()
        self._load(force=False)

    # ── 关闭保护 ──

    def _persist_geometry(self):
        if not self._is_maximized:
            _save_win_size('detail', self.width(), self.height())

    def reject(self):
        self._closed = True
        self._persist_geometry()
        super().reject()

    def accept(self):
        self._closed = True
        self._persist_geometry()
        super().accept()

    # ── 数据加载 ──

    def _load(self, force: bool = False):
        if not force:
            cached = self.plugin.get_cached_detail(self.docid)
            if cached is not None:
                self._on_loaded(cached)
                return

        self.body_view.show_message('正文加载中…')
        self.att_label.setText('附件加载中…')
        self.att_scroll.setVisible(False)
        plugin = self.plugin
        docid = self.docid

        def job():
            return plugin.client.fetch_detail(docid)

        run_bg(job, 'oa_detail', self._on_loaded, log_level=None)

    def _on_loaded(self, result):
        if self._closed:
            return
        if isinstance(result, Exception):
            self.body_view.show_message(f'加载失败：{result}')
            self.meta_label.setText('加载失败')
            self.att_label.setText('附件不可用')
            self.att_scroll.setVisible(False)
            return

        self._detail = result
        self.plugin.put_cached_detail(self.docid, result)
        if result.get('title'):
            self.head_label.setText(result['title'])
        if not self.meta_label.text() or self.meta_label.text() == '加载中…':
            self.meta_label.setText(f'通知 #{self.docid}')

        body_html = result.get('html') or ''
        body_text = result.get('text') or '（正文为空）'
        self.body_view.show_content(body_html, body_text)
        self._fill_attachments(result.get('attachments') or [])

    def _fill_attachments(self, atts: list):
        # 清空旧的行
        while self.att_layout.count():
            item = self.att_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if not atts:
            self.att_label.setText('无附件')
            self.att_scroll.setVisible(False)
            return
        self.att_label.setText(f'附件（{len(atts)}）：')
        self.att_scroll.setVisible(True)

        bg, text, sec, border = _theme_colors()
        for att in atts:
            row = QWidget(self.att_box)
            row.setStyleSheet('background: transparent;')
            hl = QHBoxLayout(row)
            hl.setContentsMargins(8, 2, 8, 2)
            hl.setSpacing(8)

            name = CaptionLabel(f"📎 {att['filename']}", row)
            name.setStyleSheet(f'color: {text}; background: transparent;')
            name.setToolTip(att['filename'])
            hl.addWidget(name, 1)

            btn = PushButton(FIF.SAVE, '下载', row)
            btn.setFixedWidth(90)
            btn.clicked.connect(
                lambda _=False, a=att, b=btn: self.download_att(a, b))
            hl.addWidget(btn)
            self.att_layout.addWidget(row)
            install_widget_row_hover(row)

        # 按条目数量紧贴高度，最多 124px（超过出现滚动条）
        self.att_scroll.setFixedHeight(min(len(atts) * 38 + 4, 124))

    # ── 附件下载 ──

    def download_att(self, att: dict, btn):
        from PySide6.QtWidgets import QFileDialog
        fname = sanitize_filename(
            att.get('filename') or '',
            fallback=f"attachment_{att['fileid']}",
        )
        path, _ = QFileDialog.getSaveFileName(self, '保存附件', fname)
        if not path:
            return

        fid = int(att['fileid'])
        self._dl_state[fid] = {'btn': btn, 'path': path}
        btn.setEnabled(False)
        self._set_status(f"正在下载 {att.get('filename', '')}…")

        plugin = self.plugin

        def job():
            data = plugin.client.download_attachment(fid)
            with open(path, 'wb') as f:
                f.write(data)
            return {'fileid': fid, 'path': path}

        run_bg(job, 'oa_dl', lambda res, _fid=fid: self._on_dl_done(_fid, res), log_level=None)

    def _on_dl_done(self, fid: int, result):
        if self._closed:
            return
        st = self._dl_state.pop(fid, None)
        if st and st.get('btn') is not None:
            try:
                st['btn'].setEnabled(True)
            except RuntimeError:
                pass
        if isinstance(result, Exception):
            self._set_status(f'下载失败: {result}')
        else:
            self._set_status(f"已保存到 {result.get('path', '')}")

    def _set_status(self, msg: str):
        try:
            self.status_label.setText(msg)
        except RuntimeError:
            pass

    # ── 跳转原页面 / 正文内链（先测 HTTPS，不可用换 HTTP） ──

    def _open_body_link(self, url: str):
        if not url.startswith(('http://', 'https://', 'mailto:')):
            return
        if _is_oa_url(url):
            use_vpn = False
            api = getattr(self.plugin, 'api', None)
            if api is not None:
                try:
                    env = api.get_network_env() if callable(getattr(api, 'get_network_env', None)) else {}
                    pst = api.get_proxy_status() if callable(getattr(api, 'get_proxy_status', None)) else None
                    if env.get('in_proxy_mode') and not (pst is not None and pst.covers_url(url)):
                        wv = getattr(api, 'webvpn', None)
                        if wv is not None and (getattr(wv, 'twfid', '') or (getattr(wv, 'name', '') and getattr(wv, 'password', ''))):
                            use_vpn = True
                except Exception:
                    pass
            self._open_resolved_url(url, use_vpn=use_vpn)
        else:
            webbrowser.open(url)

    def open_original(self, use_vpn: bool = False):
        self._open_resolved_url(self.docid, use_vpn=use_vpn)

    def _open_resolved_url(self, target, use_vpn: bool = False):
        if self._opening_url:
            return
        self._opening_url = True
        self._set_open_buttons_enabled(False)
        self._set_status('正在登录 WebVPN 并检测链接…' if use_vpn else '正在检测 HTTPS 可用性…')
        plugin = self.plugin
        fallback_http = (
            OA_DETAIL_FMT.format(int(target))
            if isinstance(target, int)
            else _to_https_and_http(_normalize_oa_url(str(target)))[1]
        )

        def job():
            return plugin.client.resolve_open_url(target, use_vpn=use_vpn)

        def done(result):
            self._opening_url = False
            if self._closed:
                return
            self._set_open_buttons_enabled(True)
            if isinstance(result, Exception):
                plugin.sdk.logger_error(f'解析原页面链接失败，回退 HTTP 直连: {result}')
                self._set_status('连接检测失败，已回退 HTTP 打开')
                webbrowser.open(fallback_http)
                return
            final_url, scheme = result
            if use_vpn:
                self._set_status(f'已通过 WebVPN（{scheme.upper()}）打开原页面')
            elif scheme == 'https':
                self._set_status('HTTPS 可用，已打开原页面')
            else:
                self._set_status('HTTPS 不可访问，已自动切换 HTTP 打开')
            webbrowser.open(final_url)

        run_bg(job, 'oa_open_url', done)

    def _set_open_buttons_enabled(self, enabled: bool):
        for btn in (self.btn_open, self.btn_open_vpn):
            try:
                btn.setEnabled(enabled)
            except RuntimeError:
                pass


# =========================================================================
# 设置对话框
# =========================================================================
class SettingDialog(FramelessDialog):
    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self.setWindowTitle('OA通知查看 设置')
        self._title_label.setText('OA通知查看 设置')

        bg, text, sec, border = _theme_colors()

        body = QWidget(self._outer)
        body.setStyleSheet('background: transparent;')
        vl = QVBoxLayout(body)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(12)

        row = QWidget(body)
        row.setStyleSheet('background: transparent;')
        hl = QHBoxLayout(row)
        hl.setContentsMargins(0, 0, 0, 0)
        lbl = BodyLabel('每页条数:', row)
        lbl.setStyleSheet(f'color: {text}; background: transparent;')
        hl.addWidget(lbl)
        self.combo_pagesize = ComboBox(row)
        self.combo_pagesize.addItem('自动（随窗口）')
        for n in (10, 20, 50):
            self.combo_pagesize.addItem(str(n))
        if _is_auto_pagesize():
            self.combo_pagesize.setCurrentIndex(0)
        else:
            cur = str(_get_pagesize())
            idx = self.combo_pagesize.findText(cur)
            self.combo_pagesize.setCurrentIndex(idx if idx >= 0 else 0)
        hl.addWidget(self.combo_pagesize)
        hl.addStretch(1)
        vl.addWidget(row)

        row2 = QWidget(body)
        row2.setStyleSheet('background: transparent;')
        hl2 = QHBoxLayout(row2)
        hl2.setContentsMargins(0, 0, 0, 0)
        lbl2 = BodyLabel('新通知自动检查间隔:', row2)
        lbl2.setStyleSheet(f'color: {text}; background: transparent;')
        hl2.addWidget(lbl2)
        self.combo_poll = ComboBox(row2)
        for label in ('关闭', '5 分钟', '10 分钟', '30 分钟', '60 分钟'):
            self.combo_poll.addItem(label)
        self.combo_poll.setCurrentIndex(self._poll_index(_get_poll_minutes()))
        hl2.addWidget(self.combo_poll)
        hl2.addStretch(1)
        vl.addWidget(row2)

        self.btn_reset = PushButton(FIF.DELETE, '重置“新通知”标记', body)
        self.btn_reset.clicked.connect(self._reset_watermark)
        vl.addWidget(self.btn_reset)

        tip = CaptionLabel('重置后所有通知将重新标记为新', body)
        tip.setStyleSheet(f'color: {sec}; background: transparent;')
        vl.addWidget(tip)
        vl.addStretch(1)

        self.add_content(body, 1)

        btn_save = PrimaryPushButton(FIF.SAVE, '保存', self._outer)
        btn_save.clicked.connect(self._save)
        btn_cancel = PushButton('取消', self._outer)
        btn_cancel.clicked.connect(self.reject)
        self.add_buttons(btn_cancel, btn_save)
        self.fit_initial_size(460, 360, min_w=400, min_h=340, parent=parent)

    def _reset_watermark(self):
        _set_watermark(0)
        # 同时清掉逐条已读记录，保证重置后所有通知都恢复“新”状态
        _set_cfg('notice', 'read_docids', [])
        self.plugin.sdk.logger_info('新通知水位已重置')
        self.plugin.sdk.show_message('提示', '已重置“新通知”标记，重新打开列表即可生效。')

    @staticmethod
    def _poll_index(minutes: int) -> int:
        mapping = {0: 0, 5: 1, 10: 2, 30: 3, 60: 4}
        return mapping.get(minutes, 2)

    @staticmethod
    def _poll_minutes(index: int) -> int:
        mapping = {0: 0, 1: 5, 2: 10, 3: 30, 4: 60}
        return mapping.get(index, 10)

    def _save(self):
        try:
            if self.combo_pagesize.currentIndex() == 0:
                _set_cfg('notice', 'auto_pagesize', True)
            else:
                _set_cfg('notice', 'auto_pagesize', False)
                _set_cfg('notice', 'pagesize', int(self.combo_pagesize.currentText()))
            _set_cfg('notice', 'poll_minutes',
                     self._poll_minutes(self.combo_poll.currentIndex()))
        except Exception as e:
            self.plugin.sdk.logger_error(f'保存设置失败: {e}')
        self.plugin.apply_settings()
        self.accept()


# =========================================================================
# Plugin
# =========================================================================
class Plugin:  # 类名固定为 Plugin，不能变动，否则无法识别
    @hook
    def start(self, api) -> bool:
        """插件加载时执行,传api包含已实例化的wifi和webvpn类"""
        self.api = api
        self.sdk = PluginSDK(api, PLUGIN_NAME)
        self.client = OAClient(api.webvpn, api=api)
        self._polling = False
        self._new_count = 0
        self._viewer_dlg = None
        self._detail_cache: OrderedDict[int, dict] = OrderedDict()
        self._search_cache: OrderedDict[str, dict] = OrderedDict()

        # Windows 通知中枢（点击通知可追溯到内容）
        self.notifier = get_notifier()
        self.notifier.bind(api)

        # 新通知定时检查
        self._timer = QTimer()
        self._timer.timeout.connect(self._poll_tick)
        self.apply_settings()
        # 软件打开时立即检查一次（自动检查开启时），不等首个轮询周期；
        # 延迟 3 秒让界面与校园网登录先起步
        if _get_poll_minutes() > 0:
            QTimer.singleShot(3000, self._poll_tick)

        self.sdk.logger_info('插件已加载')
        return True  # 返回true才会视为有效插件

    @hook
    def on_disable(self):
        try:
            self._timer.stop()
        except Exception:
            pass
        try:
            self.client.close()
        except Exception:
            pass
        try:
            self._search_cache.clear()
        except Exception:
            pass
        self.sdk.logger_info(f'{PLUGIN_NAME}禁用')

    @hook
    def on_exit(self):
        try:
            self._timer.stop()
        except Exception:
            pass
        try:
            self.client.close()
        except Exception:
            pass

    @hook
    def get_name(self) -> str:
        """获取插件名字"""
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        """获取插件描述,支持markdown"""
        try:
            with open(PLUGIN_PATH / 'readme.md', encoding='utf-8') as f:
                return f.read()
        except Exception as e:
            self.sdk.logger_error(f'出错啦:{e}')

    @hook
    def get_menu(self) -> list[dict]:
        """获取插件的菜单信息"""
        title = '📋 查看OA通知公告'
        if self._new_count > 0:
            title = f'📋 查看OA通知公告（{self._new_count} 新）'
        menu = PluginMenu()
        menu.add_funcs([
            {'function': title, 'object': self.show_viewer},
            {'function': '⚙️ 设置', 'object': self.on_setting},
        ])
        return menu.get_all()

    @hook
    def on_setting(self):
        """当设置按钮被点击"""
        try:
            SettingDialog(self).exec()
        except Exception as e:
            self.sdk.logger_error(f'打开设置失败: {e}')

    # ── 详情缓存 & 未读数同步 ──

    def get_cached_detail(self, docid: int) -> dict | None:
        key = int(docid)
        val = self._detail_cache.get(key)
        if val is not None:
            self._detail_cache.move_to_end(key)
        return val

    def put_cached_detail(self, docid: int, detail: dict):
        key = int(docid)
        self._detail_cache[key] = detail
        self._detail_cache.move_to_end(key)
        while len(self._detail_cache) > DETAIL_CACHE_MAX:
            self._detail_cache.popitem(last=False)

    def set_new_count(self, n: int):
        n = max(int(n), 0)
        if n == self._new_count:
            return
        self._new_count = n
        self._refresh_host_menu()

    def _refresh_host_menu(self):
        parent = getattr(self.api, 'parent', None)
        fn = getattr(parent, '_refresh_dynamic_menus', None)
        if callable(fn):
            try:
                fn(force=True)
            except Exception:
                pass

    # ── 后台任务（统一复用主程序 run_bg 排队回主线程） ──

    def _run_bg(self, fn, name: str, callback):
        run_bg(fn, name, callback, log_level=None)

    # ── 定时检查新通知 ──

    def apply_settings(self):
        """应用配置（重启检查定时器，并同步已打开列表的每页条数）"""
        minutes = _get_poll_minutes()
        self._timer.stop()
        if minutes > 0:
            self._timer.start(minutes * 60 * 1000)
        dlg = getattr(self, '_viewer_dlg', None)
        if dlg is not None:
            try:
                if not dlg._closed and dlg.isVisible():
                    dlg.reload()
            except RuntimeError:
                pass

    def _poll_tick(self):
        if self._polling:
            return
        self._polling = True

        def job():
            return self.client.fetch_page(1, '-1', _get_pagesize())

        def done(result):
            self._polling = False
            if isinstance(result, Exception):
                self.sdk.logger_error(f'自动检查新通知失败: {result}')
                return
            rows = result.get('rows', [])
            if not rows:
                return
            latest = max(int(r['docid']) for r in rows)

            notified = _get_notified()
            if notified <= 0:
                # 首次：建立提醒基线，不打扰用户（已读水位同时兜底）
                _set_notified(latest)
                if not _watermark_initialized():
                    _set_watermark(latest)
                return

            new_rows = [r for r in rows if int(r['docid']) > notified]
            wm = _get_watermark()
            read_set = _load_read_set()
            unread_cnt = sum(
                1 for r in rows
                if int(r['docid']) > wm and int(r['docid']) not in read_set
            )
            self.set_new_count(unread_cnt)
            if not new_rows:
                return
            _set_notified(latest)
            self._show_notify(new_rows)

        self._run_bg(job, 'oa_poll', done)

    def _show_notify(self, new_rows: list):
        """新通知 → 通知弹窗（点击直达 OA 通知列表，不标记已读）"""
        log_entries = []
        for r in new_rows[:8]:
            label = r.get('title') or '(无标题)'
            sub = f"{r.get('dept', '')}  {r.get('date', '')}"
            log_entries.append({
                'time': time.strftime('%Y-%m-%d %H:%M:%S'),
                'title': label,
                'sub': sub,
                'docid': int(r['docid']),
                'dept': r.get('dept', ''),
                'date': r.get('date', ''),
            })
        _append_notify_log(log_entries)

        if len(new_rows) == 1:
            r = new_rows[0]
            title = '新 OA 通知'
            body = f"{(r.get('title') or '')[:60]}\n{r.get('dept', '')} · {r.get('date', '')}"
        else:
            title = f'{len(new_rows)} 条新 OA 通知'
            lines = [f"· {(r.get('title') or '')[:40]}" for r in new_rows[:3]]
            body = '\n'.join(lines)
            if len(new_rows) > 3:
                body += f'\n… 等共 {len(new_rows)} 条'
        # 点击直达 OA 通知列表（不标记已读，新通知保持红色标记）
        self.notifier.notify(title, body, on_click=self.show_viewer)

    def open_notice_detail(self, docid: int, parent=None, meta: dict = None):
        """应用内打开通知详情（图文正文 + 附件下载 + 跳转原页面），自动标记该条已读"""
        try:
            _add_read_docid(int(docid))
            item = dict(meta or {})
            item['docid'] = int(docid)
            NoticeDetailDialog(self, item, parent=parent).exec()
        except Exception as e:
            self.sdk.logger_error(f'打开通知详情失败: {e}')

    # ── 菜单动作 ──

    def show_viewer(self, *args):
        try:
            existing = self._viewer_dlg
            if existing is not None:
                try:
                    if not existing._closed and existing.isVisible():
                        existing.raise_()
                        existing.activateWindow()
                        existing.reload()
                        return
                except RuntimeError:
                    self._viewer_dlg = None
            dlg = NoticeViewerDialog(self)
            self._viewer_dlg = dlg
            dlg.exec()
            if self._viewer_dlg is dlg:
                self._viewer_dlg = None
        except Exception as e:
            self.sdk.logger_error(f'打开通知列表失败: {e}')
