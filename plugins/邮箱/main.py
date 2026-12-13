# 汕大邮箱插件：应用内收发邮件 + 新邮件通知
# 邮箱托管于世纪互联 Office 365（partner.outlook.cn）。
# 认证与通路（实测）：
#   · IMAP 密码认证已被服务端禁用（AUTHENTICATE failed / mechanism not supported）
#   · 读信：Microsoft Graph 中国云（microsoftgraph.chinacloudapi.cn），ROPC 密码换令牌
#   · 发信：Outlook REST v2.0（partner.outlook.cn/api/v2.0）sendmail，
#     失败时回退 SMTP 密码登录（587 STARTTLS，实测可用）
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from email.message import EmailMessage
import base64
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import queue
import re
import smtplib
import ssl
import threading
import time
import weakref
import webbrowser

import pluggy
import requests

from plugin_sdk import (
    PluginSDK, PluginMenu, RichHtmlBrowser, get_notifier,
    install_row_hover, unique_path, calc_table_pagesize,
)

from PySide6.QtCore import Qt, QTimer, QEvent
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QWidget, QLabel, QHBoxLayout, QVBoxLayout, QSplitter,
    QTableWidget, QTableWidgetItem, QSizePolicy,
    QHeaderView, QAbstractItemView, QPlainTextEdit, QFileDialog,
)
from qfluentwidgets import (
    PushButton, PrimaryPushButton, ToolButton, ComboBox, LineEdit,
    BodyLabel, CaptionLabel, FluentIcon as FIF,
)

from ui.components.frameless_dialog import (
    FramelessDialog, _position_dialog, _theme_colors,
)
from src.config import CfgParse
from src.touda import run_bg

PLUGIN_NAME = '汕大邮箱助手'
PLUGIN_VERSION = '2.4.0'
PLUGIN_AUTHOR = 'tiosa'
PLUGIN_PATH = Path(__file__).parent
PLUGIN_CFG = PLUGIN_PATH / 'config.toml'

# 使用与主程序一致的标识
hook = pluggy.HookimplMarker("toudawifi")  # 不能变动

DEFAULT_SUFFIX = 'stu.edu.cn'
WEBMAIL_URL = 'https://m.stu.edu.cn'

# 发信 SMTP（Outlook REST 不可用时的兜底通道）
SMTP_HOST = 'partner.outlook.cn'
SMTP_PORT = 587

# ── OAuth / API 常量（世纪互联云） ──
TENANT = '13f1a05d-6567-489d-99f2-6e4da6095667'          # stu.edu.cn 租户
TOKEN_URL = f'https://login.partner.microsoftonline.cn/{TENANT}/oauth2/v2.0/token'
GRAPH_BASE = 'https://microsoftgraph.chinacloudapi.cn/v1.0'
REST_BASE = 'https://partner.outlook.cn/api/v2.0'
# 微软一方公共客户端（Microsoft Office），无需注册应用即可密码换令牌
CLIENT_ID = 'd3590ed6-52b3-4102-aeff-aad2292ab01c'
SCOPE_GRAPH = 'https://microsoftgraph.chinacloudapi.cn/.default offline_access'
SCOPE_REST = 'https://partner.outlook.cn/.default offline_access'

DEFAULT_PAGESIZE = 20
MIN_PAGESIZE = 5
MAX_PAGESIZE = 100
DEFAULT_POLL_MINUTES = 3
NOTIFY_LOG_MAX = 20

# 支持切换的邮件文件夹
MAIL_FOLDERS = [
    ('inbox', '收件箱'),
    ('sentitems', '已发送'),
    ('drafts', '草稿箱'),
    ('deleteditems', '已删除'),
]

# 令牌缓存：(cache_key, account_lower) -> (access_token, expiry_epoch)
# 必须按账号隔离，避免切换账号或在写邮件里更换发件账号时串用旧账号令牌
_TOKEN_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_TOKEN_LOCK = threading.Lock()


# =========================================================================
# 插件配置（统一复用主程序 CfgParse 缓存，避免高频读盘并与设置页同步）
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


def _get_poll_minutes() -> int:
    try:
        v = int(_get_cfg('mail', 'poll_minutes', DEFAULT_POLL_MINUTES))
        return v if v >= 0 else DEFAULT_POLL_MINUTES
    except Exception:
        return DEFAULT_POLL_MINUTES


def _is_auto_pagesize() -> bool:
    try:
        val = _get_cfg('mail', 'auto_pagesize', True)
        if isinstance(val, str):
            return val.strip().lower() not in ('0', 'false', 'no', 'off')
        return bool(val)
    except Exception:
        return True


def _get_pagesize() -> int:
    try:
        v = int(_get_cfg('mail', 'pagesize', DEFAULT_PAGESIZE))
        return v if v > 0 else DEFAULT_PAGESIZE
    except Exception:
        return DEFAULT_PAGESIZE


def _get_win_size(key: str, default_w: int, default_h: int,
                  min_w: int = 460, min_h: int = 360) -> tuple[int, int]:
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
        if w >= 460 and h >= 360:
            _set_cfg('window', f'{key}_w', int(w))
            _set_cfg('window', f'{key}_h', int(h))
    except Exception:
        pass


def _get_splitter_left(default_w: int = 400) -> int:
    try:
        v = int(_get_cfg('window', 'inbox_split_left', default_w) or default_w)
        return max(300, min(v, 700))
    except Exception:
        return default_w


def _save_splitter_left(w: int):
    try:
        if w >= 280:
            _set_cfg('window', 'inbox_split_left', int(w))
    except Exception:
        pass


def _get_last_dt() -> str:
    """已提醒过的最新邮件时间（ISO UTC），作为新邮件水位"""
    return str(_get_cfg('mail', 'last_dt', '') or '')


def _set_last_dt(v: str):
    _set_cfg('mail', 'last_dt', v)


def _get_last_account() -> str:
    return str(_get_cfg('mail', 'last_account', '') or '').strip().lower()


def _set_last_account(account: str):
    _set_cfg('mail', 'last_account', (account or '').strip().lower())


# 已提醒（含首次基线）的邮件标识：ge 秒级过滤会重复取到水位同秒的旧邮件，
# 靠这个集合去重；集合里同时存 uid 与 InternetMessageId（见 _item_keys），
# 拦住同一封信跨文件夹/跨轮次的副本（实测曾每分钟重复提醒、一封信弹两封）。
NOTIFIED_UIDS_MAX = 100

# 全部已读单次处理上限：Graph 无「全部已读」接口，需批量 PATCH，
# 封顶防误触时长时间跑飞（超出部分提示用户可再点一次）
MARK_ALL_READ_MAX = 500
BATCH_CHUNK_SIZE = 20

# 收件箱预览缓存的邮件数上限（含内嵌图字节，来回切换秒开）
MSG_CACHE_MAX = 12

# 懒加载下仍取字节的附件阈值：
# - 图片 ≤ IMAGE_FETCH_MAX：内嵌图渲染必需；cid 图常被客户端误标 isInline=False
#   （实测 Outlook 会给普通附件也发 contentId），只能按类型兜底取字节。
#   超过阈值的大图当普通附件对待（预览不取，保存时按需下载）。
# - 小附件 ≤ SMALL_FETCH_MAX：顺手取字节（覆盖 contentType 误标的小图）。
IMAGE_FETCH_MAX = 4 * 1024 * 1024
SMALL_FETCH_MAX = 256 * 1024


def _get_notified_uids() -> list:
    try:
        return [str(x) for x in
                json.loads(str(_get_cfg('mail', 'notified_uids', '[]') or '[]'))]
    except Exception:
        return []


def _reset_poll_state(account: str):
    """切换账号时重置轮询水位与去重集合，避免跨账号串状态"""
    _set_last_account(account)
    _set_last_dt('')
    _set_cfg('mail', 'notified_uids', '[]')


def _register_notified(uids) -> None:
    """登记已提醒/基线 uid，超出上限丢弃最旧的"""
    cur = _get_notified_uids()
    changed = False
    for u in uids:
        u = str(u or '')
        if u and u not in cur:
            cur.append(u)
            changed = True
    if changed:
        _set_cfg('mail', 'notified_uids',
                 json.dumps(cur[-NOTIFIED_UIDS_MAX:], ensure_ascii=False))


def _item_keys(it: dict) -> list:
    """一条消息的去重键：Graph uid + internetMessageId"""
    keys = [str(it.get('uid') or ''), str(it.get('msgid') or '')]
    return [k for k in keys if k]


def _filter_fresh(items: list) -> list:
    """滤掉已提醒过的邮件，只留真正的新件（同批次内同信副本也去重）"""
    seen = set(_get_notified_uids())
    out = []
    for it in items:
        keys = _item_keys(it)
        if any(k in seen for k in keys):
            continue
        seen.update(keys)
        out.append(it)
    return out


def _load_notify_log() -> list:
    try:
        return json.loads(str(_get_cfg('notify', 'log_json', '[]') or '[]'))
    except Exception:
        return []


def _append_notify_log(entries: list):
    log = _load_notify_log()
    log = list(log) + list(entries)
    log = log[-NOTIFY_LOG_MAX:]
    _set_cfg('notify', 'log_json', json.dumps(log, ensure_ascii=False))


# =========================================================================
# OAuth 令牌获取（按账号隔离的 ROPC 密码流 + 刷新令牌缓存 + 401 自动失效）
# =========================================================================
class MailError(Exception):
    pass


def _friendly_aad_err(desc: str) -> str:
    if 'AADSTS50126' in desc:
        return '登录失败：账号或密码不正确。\n密码与校园网账号一致；新账号需先修改一次校园网密码激活邮箱。'
    if 'AADSTS50076' in desc or 'AADSTS50079' in desc:
        return '该账号启用了双重验证，无法使用密码直连登录。\n请改用「网页版邮箱」。'
    if 'AADSTS50034' in desc:
        return '账号不存在，请检查邮箱地址。'
    if 'AADSTS50053' in desc:
        return '账号因多次登录失败被暂时锁定，请稍后再试。'
    line = (desc or '').splitlines()
    return f'登录失败：{line[0][:120] if line else "未知错误"}'


# 线程安全 HTTP Session 复用池（避免每次请求重建连接池与 TLS 握手）
_SESSION_POOL: queue.LifoQueue = queue.LifoQueue(maxsize=6)
_PROXY_SESSION_POOL: queue.LifoQueue = queue.LifoQueue(maxsize=4)


def _new_http_session(trust_env: bool = False) -> requests.Session:
    s = requests.Session()
    s.trust_env = trust_env   # 校园网/代理环境下直连身份服务器最稳
    s.verify = False
    return s


@contextmanager
def _borrow_http_session(trust_env: bool = False):
    pool = _PROXY_SESSION_POOL if trust_env else _SESSION_POOL
    try:
        s = pool.get_nowait()
    except queue.Empty:
        s = _new_http_session(trust_env=trust_env)
    try:
        yield s
    finally:
        try:
            s.cookies.clear()
            pool.put_nowait(s)
        except queue.Full:
            try:
                s.close()
            except Exception:
                pass


def _close_http_sessions():
    for pool in (_SESSION_POOL, _PROXY_SESSION_POOL):
        while True:
            try:
                s = pool.get_nowait()
            except queue.Empty:
                break
            try:
                s.close()
            except Exception:
                pass


def _jwt_exp(token: str) -> float:
    try:
        p = token.split('.')[1]
        p += '=' * (-len(p) % 4)
        return float(json.loads(base64.urlsafe_b64decode(p)).get('exp', 0))
    except Exception:
        return 0.0


def _acct_hash(account: str) -> str:
    norm = (account or '').strip().lower()
    return hashlib.sha1(norm.encode('utf-8')).hexdigest()[:12]


def _refresh_cfg_key(cache_key: str, account: str) -> str:
    return f'{cache_key}_refresh_{_acct_hash(account)}'


def _invalidate_token(cache_key: str, account: str, clear_refresh: bool = False):
    acct_low = (account or '').strip().lower()
    with _TOKEN_LOCK:
        _TOKEN_CACHE.pop((cache_key, acct_low), None)
    if clear_refresh and acct_low:
        try:
            _set_cfg('mail', _refresh_cfg_key(cache_key, acct_low), '')
        except Exception:
            pass


def _cache_token(cache_key: str, account: str, token_resp: dict):
    acct_low = (account or '').strip().lower()
    tok = token_resp['access_token']
    exp = _jwt_exp(tok) or (time.time() + 3000)
    with _TOKEN_LOCK:
        _TOKEN_CACHE[(cache_key, acct_low)] = (tok, exp)
    rt = token_resp.get('refresh_token')
    if rt and acct_low:
        try:
            _set_cfg('mail', _refresh_cfg_key(cache_key, acct_low), rt)
        except Exception:
            pass


def _acquire_token(cache_key: str, scope: str, account: str, password: str) -> str:
    """获取访问令牌：按账号隔离的内存缓存 → 按账号隔离的刷新令牌 → ROPC 密码流"""
    acct_low = (account or '').strip().lower()
    now = time.time()
    with _TOKEN_LOCK:
        cached = _TOKEN_CACHE.get((cache_key, acct_low))
    if cached and cached[1] > now + 60:
        return cached[0]

    with _borrow_http_session() as s:
        refresh = ''
        if acct_low:
            refresh = str(_get_cfg('mail', _refresh_cfg_key(cache_key, acct_low), '') or '')
        if refresh:
            try:
                r = s.post(TOKEN_URL, data={
                    'grant_type': 'refresh_token', 'client_id': CLIENT_ID,
                    'refresh_token': refresh, 'scope': scope,
                }, timeout=(8, 15))
                j = r.json()
                if 'access_token' in j:
                    _cache_token(cache_key, acct_low, j)
                    return j['access_token']
                # refresh_token 失效时清理，避免每次都多一次无用请求
                _invalidate_token(cache_key, acct_low, clear_refresh=True)
            except Exception:
                pass

        if not account or not password:
            raise MailError('未配置邮箱账号或密码，请先在「设置」中填写')

        try:
            r = s.post(TOKEN_URL, data={
                'grant_type': 'password', 'client_id': CLIENT_ID,
                'username': account, 'password': password, 'scope': scope,
            }, timeout=(8, 15))
        except requests.RequestException as e:
            raise MailError(f'无法连接身份服务器：{e}') from e

        try:
            j = r.json()
        except Exception as e:
            raise MailError(f'身份服务器返回异常 HTTP {r.status_code}') from e
        if 'access_token' not in j:
            desc = j.get('error_description') or j.get('error') or str(r.status_code)
            raise MailError(_friendly_aad_err(desc))
        _cache_token(cache_key, acct_low, j)
        return j['access_token']


def _fmt_dt(iso: str) -> str:
    """Graph ISO 时间 → 本地可读"""
    try:
        v = (iso or '').replace('Z', '+00:00')
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime('%Y-%m-%d %H:%M')
    except Exception:
        return str(iso or '')[:16]


def _iso_utc(iso: str) -> str:
    """归一化为 UTC ISO 8601（保留亚秒精度，水位比较用）"""
    try:
        v = (iso or '').replace('Z', '+00:00')
        dt = datetime.fromisoformat(v)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(timezone.utc)
        return f'{dt:%Y-%m-%dT%H:%M:%S}.{dt.microsecond:06d}Z'
    except Exception:
        return str(iso or '')


def _iso_sec(iso: str) -> str:
    """截断到秒（OData 过滤字面量用，配 ge + uid 去重，宁多取不漏掉）"""
    s = _iso_utc(iso)
    return s[:19] + 'Z' if len(s) > 20 else s


# =========================================================================
# 邮件数据层：Graph 读信 / REST+SMTP 发信
# =========================================================================
class MailClient:
    def __init__(self, account: str, password: str):
        self.account = (account or '').strip()
        self.password = password or ''

    # ---- 令牌 ----

    def _graph_token(self) -> str:
        return _acquire_token('graph', SCOPE_GRAPH, self.account, self.password)

    def _rest_token(self) -> str:
        return _acquire_token('rest', SCOPE_REST, self.account, self.password)

    def _graph_request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        json_body: dict | None = None,
        extra_headers: dict | None = None,
        timeout: int | tuple[int, int] = (8, 15),
    ) -> requests.Response:
        """Graph 统一请求：遇到 401 自动失效旧令牌并重试一次"""
        for attempt in range(2):
            hdr = {
                'Authorization': f'Bearer {self._graph_token()}',
                'Accept': 'application/json',
            }
            if extra_headers:
                hdr.update(extra_headers)
            with _borrow_http_session() as s:
                r = s.request(
                    method,
                    f'{GRAPH_BASE}{path}',
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    headers=hdr,
                )
            if r.status_code == 401 and attempt == 0:
                _invalidate_token('graph', self.account, clear_refresh=False)
                continue
            if r.status_code == 401:
                _invalidate_token('graph', self.account, clear_refresh=True)
                raise MailError('登录已过期，请重新打开收件箱')
            return r
        raise MailError('登录已过期，请重新打开收件箱')

    def _graph_get(self, path: str, params: dict | None = None,
                   extra_headers: dict | None = None) -> dict:
        r = self._graph_request('GET', path, params=params or {}, extra_headers=extra_headers)
        if r.status_code >= 400:
            raise MailError(f'接口错误 HTTP {r.status_code}: {r.text[:160]}')
        return r.json()

    def _graph_patch(self, path: str, payload: dict):
        r = self._graph_request('PATCH', path, json_body=payload)
        if r.status_code >= 400:
            raise MailError(f'操作失败 HTTP {r.status_code}: {r.text[:160]}')

    # ---- 查询 ----

    def count_unseen(self) -> int:
        j = self._graph_get('/me/mailFolders/inbox',
                            {'$select': 'unreadItemCount'})
        return int(j.get('unreadItemCount') or 0)

    def list_messages(
        self,
        page: int = 1,
        pagesize: int = DEFAULT_PAGESIZE,
        folder: str = 'inbox',
        search: str = '',
    ) -> dict:
        folder = folder or 'inbox'
        kw = (search or '').strip()
        select_fields = (
            'id,subject,from,toRecipients,receivedDateTime,'
            'sentDateTime,isRead,hasAttachments,bodyPreview'
        )
        if kw:
            # Graph $search 不能与 $orderby/$skip 同时使用，单页返回最新匹配结果
            safe_kw = kw.replace('"', ' ').strip()
            j = self._graph_get(
                f'/me/mailFolders/{folder}/messages',
                {
                    '$search': f'"{safe_kw}"',
                    '$top': str(max(pagesize, 30)),
                    '$select': select_fields,
                },
                extra_headers={'ConsistencyLevel': 'eventual'},
            )
            items = [self._to_item(m, folder=folder) for m in j.get('value', [])]
            return {
                'items': items,
                'page': 1,
                'total_pages': 1,
                'total': len(items),
                'unseen': sum(1 for it in items if not it.get('seen')),
                'folder': folder,
                'search': kw,
            }

        folder_info = self._graph_get(
            f'/me/mailFolders/{folder}',
            {'$select': 'totalItemCount,unreadItemCount'},
        )
        total = int(folder_info.get('totalItemCount') or 0)
        unseen = int(folder_info.get('unreadItemCount') or 0)
        total_pages = max(1, (total + pagesize - 1) // pagesize)
        page_ = min(max(1, int(page)), total_pages)

        items = []
        if total:
            j = self._graph_get(f'/me/mailFolders/{folder}/messages', {
                '$top': str(pagesize),
                '$skip': str((page_ - 1) * pagesize),
                '$select': select_fields,
                '$orderby': 'receivedDateTime desc',
            })
            for m in j.get('value', []):
                items.append(self._to_item(m, folder=folder))
        return {
            'items': items, 'page': page_,
            'total_pages': total_pages, 'total': total, 'unseen': unseen,
            'folder': folder, 'search': '',
        }

    def fetch_new_headers(self, since_iso: str, limit: int = 8) -> list:
        """取指定时间之后的新邮件（仅查收件箱，用 ge + uid/msgid 去重）"""
        wm = _iso_sec(since_iso)
        j = self._graph_get('/me/mailFolders/inbox/messages', {
            '$filter': f'receivedDateTime ge {wm}',
            '$orderby': 'receivedDateTime desc',
            '$top': str(limit),
            '$select': 'id,subject,from,receivedDateTime,isRead,internetMessageId',
        })
        return [self._to_item(m) for m in j.get('value', [])]

    def fetch_message(self, msg_id: str, lazy_atts: bool = True) -> dict:
        """读取整封邮件（正文 + 附件），只读不改已读状态"""
        j = self._graph_get(f'/me/messages/{msg_id}', {
            '$select': ('id,subject,from,toRecipients,ccRecipients,'
                        'receivedDateTime,body,hasAttachments'),
        })

        body = j.get('body') or {}
        content = str(body.get('content') or '')
        is_html = (body.get('contentType') or '').lower() == 'html'
        text = _html_to_text(content) if is_html else content

        atts, atts_ok = self._fetch_attachments(msg_id, inline_only=lazy_atts)

        return {
            'uid': str(j.get('id') or msg_id),
            'from': self._addr_str(j.get('from')),
            'to': ', '.join(self._addr_str(x) for x in (j.get('toRecipients') or [])),
            'cc': ', '.join(self._addr_str(x) for x in (j.get('ccRecipients') or [])),
            'subject': str(j.get('subject') or '(无主题)'),
            'date': _fmt_dt(j.get('receivedDateTime')),
            'text': text,
            'html': content if is_html else '',
            'attachments': atts,
            'has_attachments': bool(j.get('hasAttachments')) or bool(atts),
            'atts_ok': atts_ok,
        }

    def _fetch_single_attachment(self, msg_id: str, a: dict, inline_only: bool) -> dict:
        name = str(a.get('name') or 'attachment')
        typ = str(a.get('@odata.type') or '')
        ct = str(a.get('contentType') or '').lower()
        try:
            asize = int(a.get('size') or 0)
        except Exception:
            asize = 0
        data = b''
        content_id = ''
        jj = {}
        is_ref = 'referenceAttachment' in typ
        want_data = not is_ref and (
            (not inline_only)
            or bool(a.get('isInline'))
            or (ct.startswith('image/') and asize <= IMAGE_FETCH_MAX)
            or (0 < asize <= SMALL_FETCH_MAX)
        )
        if want_data and a.get('id'):
            with _borrow_http_session() as s:
                try:
                    r = s.get(
                        f'{GRAPH_BASE}/me/messages/{msg_id}/attachments/{a["id"]}',
                        timeout=(8, 20),
                        headers={'Authorization': f'Bearer {self._graph_token()}',
                                 'Accept': 'application/json'},
                    )
                    if r.status_code == 200:
                        try:
                            jj = r.json() or {}
                        except Exception:
                            jj = {}
                    typ = str(jj.get('@odata.type') or typ)
                    content_id = str(jj.get('contentId') or '').strip().strip('<>')
                    b64 = str(jj.get('contentBytes') or '')
                    if b64:
                        try:
                            data = base64.b64decode(b64 + '=' * (-len(b64) % 4))
                        except Exception:
                            data = b''
                except Exception:
                    data = b''
                if not data:
                    try:
                        r2 = s.get(
                            f'{GRAPH_BASE}/me/messages/{msg_id}/attachments/{a["id"]}/$value',
                            timeout=(8, 20),
                            headers={'Authorization': f'Bearer {self._graph_token()}'},
                        )
                        if r2.status_code == 200 and r2.content:
                            data = r2.content
                    except Exception:
                        pass
        if 'itemAttachment' in typ and not name.lower().endswith('.eml'):
            name += '.eml'
        return {
            'id': str(a.get('id') or ''),
            'filename': name,
            'data': data,
            'inline': bool(a.get('isInline')),
            'link': 'referenceAttachment' in typ,
            'size': int(a.get('size') or len(data) or 0),
            'content_id': content_id,
        }

    def _fetch_attachments(self, msg_id: str,
                           inline_only: bool = False) -> tuple:
        """收集附件（多附件并发拉取，提速 3-4 倍），返回 (附件列表, 列表请求是否成功)"""
        try:
            ja = self._graph_get(f'/me/messages/{msg_id}/attachments', {
                '$select': 'id,name,contentType,size,isInline',
            })
            raw = [a for a in (ja.get('value') or []) if isinstance(a, dict)]
        except Exception:
            return [], False

        if not raw:
            return [], True

        if len(raw) == 1:
            return [self._fetch_single_attachment(msg_id, raw[0], inline_only)], True

        # 预热一次令牌，避免并发线程同时触发令牌刷新
        self._graph_token()
        workers = min(4, len(raw))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            atts = list(ex.map(
                lambda item: self._fetch_single_attachment(msg_id, item, inline_only),
                raw,
            ))
        return atts, True

    def download_attachment(self, msg_id: str, att_id: str) -> bytes:
        """按需下载单个附件字节（含 401 重试）"""
        for attempt in range(2):
            hdr = {'Authorization': f'Bearer {self._graph_token()}'}
            data = b''
            got_401 = False
            with _borrow_http_session() as s:
                try:
                    r = s.get(
                        f'{GRAPH_BASE}/me/messages/{msg_id}/attachments/{att_id}',
                        timeout=(8, 45),
                        headers={**hdr, 'Accept': 'application/json'},
                    )
                    if r.status_code == 401:
                        got_401 = True
                    elif r.status_code == 200:
                        try:
                            jj = r.json() or {}
                        except Exception:
                            jj = {}
                        b64 = str(jj.get('contentBytes') or '')
                        if b64:
                            try:
                                data = base64.b64decode(b64 + '=' * (-len(b64) % 4))
                            except Exception:
                                data = b''
                except Exception:
                    data = b''
                if got_401 and attempt == 0:
                    _invalidate_token('graph', self.account, clear_refresh=False)
                    continue
                if not data:
                    try:
                        r2 = s.get(
                            f'{GRAPH_BASE}/me/messages/{msg_id}/attachments/{att_id}/$value',
                            timeout=(8, 45),
                            headers=hdr,
                        )
                        if r2.status_code == 200 and r2.content:
                            data = r2.content
                    except Exception:
                        pass
            return data
        return b''

    def set_seen(self, msg_id: str, seen: bool = True):
        self._graph_patch(f'/me/messages/{msg_id}', {'isRead': bool(seen)})

    def mark_unseen(self, msg_id: str):
        self._graph_patch(f'/me/messages/{msg_id}', {'isRead': False})

    def _batch_mark_read(self, chunk: list[str]) -> tuple[int, list[str]]:
        """通过 Graph /$batch 一次最多标记 20 封已读，返回 (成功数, 失败 id 列表)"""
        payload = {
            'requests': [
                {
                    'id': str(i),
                    'method': 'PATCH',
                    'url': f'/me/messages/{mid}',
                    'headers': {'Content-Type': 'application/json'},
                    'body': {'isRead': True},
                }
                for i, mid in enumerate(chunk)
            ]
        }
        r = self._graph_request('POST', '/$batch', json_body=payload, timeout=(8, 25))
        if r.status_code >= 400:
            return 0, list(chunk)
        try:
            resps = r.json().get('responses') or []
        except Exception:
            return 0, list(chunk)

        ok_ids = set()
        for item in resps:
            try:
                st = int(item.get('status') or 0)
                idx = int(item.get('id'))
                if 200 <= st < 300 and 0 <= idx < len(chunk):
                    ok_ids.add(idx)
            except Exception:
                continue
        failed = [mid for i, mid in enumerate(chunk) if i not in ok_ids]
        return len(ok_ids), failed

    def mark_all_read(self, folder: str = 'inbox') -> int:
        """把指定文件夹未读邮件全部标为已读（优先 Graph $batch，失败回退并发 PATCH）"""
        folder = folder or 'inbox'
        ids: list[str] = []
        skip = 0
        while len(ids) < MARK_ALL_READ_MAX:
            j = self._graph_get(f'/me/mailFolders/{folder}/messages', {
                '$filter': 'isRead eq false',
                '$select': 'id',
                '$top': '50',
                '$skip': str(skip),
                '$orderby': 'receivedDateTime desc',
            })
            vals = j.get('value') or []
            ids.extend(str(m.get('id')) for m in vals if m.get('id'))
            if len(vals) < 50:
                break
            skip += len(vals)

        ids = ids[:MARK_ALL_READ_MAX]
        if not ids:
            return 0

        total_ok = 0
        fallback_ids: list[str] = []
        for i in range(0, len(ids), BATCH_CHUNK_SIZE):
            chunk = ids[i:i + BATCH_CHUNK_SIZE]
            try:
                ok_cnt, failed = self._batch_mark_read(chunk)
                total_ok += ok_cnt
                fallback_ids.extend(failed)
            except Exception:
                fallback_ids.extend(chunk)

        if fallback_ids:
            def _patch_one(mid: str) -> int:
                try:
                    self._graph_patch(f'/me/messages/{mid}', {'isRead': True})
                    return 1
                except Exception:
                    return 0

            with ThreadPoolExecutor(max_workers=min(4, len(fallback_ids))) as ex:
                total_ok += sum(ex.map(_patch_one, fallback_ids))

        return total_ok

    def delete(self, msg_id: str):
        r = self._graph_request('DELETE', f'/me/messages/{msg_id}')
        if r.status_code >= 400:
            raise MailError(f'删除失败 HTTP {r.status_code}: {r.text[:160]}')

    def test_connection(self) -> str:
        j = self._graph_get('/me/mailFolders/inbox',
                            {'$select': 'displayName,totalItemCount,unreadItemCount'})
        return (f"{j.get('displayName', '收件箱')} 共 {j.get('totalItemCount', 0)} 封，"
                f"未读 {j.get('unreadItemCount', 0)} 封")

    # ---- 发送 ----

    def send(self, to: str, subject: str, body: str,
             cc: str = '', attachments: list | None = None):
        to = (to or '').strip()
        if not to:
            raise MailError('请填写收件人')

        def _recipients(s):
            out = []
            for addr in re.split(r'[,;，；\s]+', s or ''):
                addr = addr.strip()
                if addr:
                    out.append({'EmailAddress': {'Address': addr}})
            return out

        att_json = []
        for path in attachments or []:
            p = Path(path)
            if not p.is_file():
                continue
            if p.stat().st_size > 8 * 1024 * 1024:
                raise MailError(f'附件过大（>8MB）：{p.name}')
            ctype, _ = mimetypes.guess_type(str(p))
            att_json.append({
                '@odata.type': '#Microsoft.OutlookServices.FileAttachment',
                'Name': p.name,
                'ContentType': ctype or 'application/octet-stream',
                'ContentBytes': base64.b64encode(p.read_bytes()).decode(),
            })

        payload = {
            'Message': {
                'Subject': subject or '(无主题)',
                'Body': {'ContentType': 'Text', 'Content': body or ''},
                'ToRecipients': _recipients(to),
                'Attachments': att_json,
            },
            'SaveToSentItems': True,
        }
        if (cc or '').strip():
            payload['Message']['CcRecipients'] = _recipients(cc)

        # 优先 Outlook REST v2.0 sendmail（401 自动刷新令牌重试一次），失败回退 SMTP
        rest_err = None
        try:
            for attempt in range(2):
                with _borrow_http_session() as s:
                    r = s.post(
                        f'{REST_BASE}/me/sendmail',
                        json=payload,
                        timeout=(8, 25),
                        headers={
                            'Authorization': f'Bearer {self._rest_token()}',
                            'Accept': 'application/json',
                            'X-AnchorMailbox': self.account,
                        },
                    )
                if r.status_code in (200, 201, 202):
                    return
                if r.status_code == 401 and attempt == 0:
                    _invalidate_token('rest', self.account, clear_refresh=False)
                    continue
                if r.status_code == 401:
                    _invalidate_token('rest', self.account, clear_refresh=True)
                rest_err = MailError(f'HTTP {r.status_code}: {r.text[:160]}')
                break
        except Exception as e:
            rest_err = e
        try:
            self._send_smtp(to, subject, body, cc, attachments)
        except Exception as smtp_err:
            raise MailError(f'发送失败。\n接口：{rest_err}\nSMTP：{smtp_err}') from smtp_err

    def _send_smtp(self, to, subject, body, cc, attachments):
        if not self.account or not self.password:
            raise MailError('未配置邮箱账号或密码，无法发送')
        msg = EmailMessage()
        msg['From'] = self.account
        msg['To'] = to
        if (cc or '').strip():
            msg['Cc'] = cc.strip()
        msg['Subject'] = subject or '(无主题)'
        msg.set_content(body or '')
        for path in attachments or []:
            p = Path(path)
            if not p.is_file():
                continue
            ctype, _ = mimetypes.guess_type(str(p))
            maintype, subtype = (ctype or 'application/octet-stream').split('/', 1)
            msg.add_attachment(p.read_bytes(), maintype, subtype, filename=p.name)
        try:
            s = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=25)
            try:
                s.starttls(context=ssl.create_default_context())
                s.login(self.account, self.password)
                s.send_message(msg)
            finally:
                try:
                    s.quit()
                except Exception:
                    pass
        except smtplib.SMTPAuthenticationError as e:
            raise MailError(_friendly_aad_err(str(e))) from e
        except smtplib.SMTPException as e:
            raise MailError(f'发送失败：{e}') from e
        except OSError as e:
            raise MailError(f'无法连接发件服务器：{e}') from e

    # ---- 解析辅助 ----

    @staticmethod
    def _addr_str(entry) -> str:
        if not entry:
            return ''
        ea = entry.get('emailAddress') or entry.get('EmailAddress')
        if not ea or not isinstance(ea, dict):
            return ''
        addr = ea.get('address') or ea.get('Address') or ''
        name = ea.get('name') or ea.get('Name') or ''
        return f'{name} <{addr}>' if name and name != addr else addr

    @classmethod
    def _to_item(cls, m: dict, folder: str = 'inbox') -> dict:
        dt_raw = m.get('receivedDateTime') or m.get('sentDateTime') or ''
        to_list = [cls._addr_str(x) for x in (m.get('toRecipients') or [])]
        to_str = ', '.join(x for x in to_list if x)
        return {
            'uid': str(m.get('id') or ''),
            'msgid': str(m.get('internetMessageId') or ''),
            'subject': str(m.get('subject') or '(无主题)'),
            'from': cls._addr_str(m.get('from')),
            'to': to_str,
            'date': _fmt_dt(dt_raw),
            'iso': _iso_utc(str(dt_raw)),
            'seen': bool(m.get('isRead')),
            'has_attachments': bool(m.get('hasAttachments')),
            'folder': folder,
        }


def _html_to_text(html_str: str) -> str:
    """HTML 简易转文本（阅读兜底与回复/转发引用）"""
    import html as _html
    s = re.sub(r'(?is)<(script|style)[^>]*>.*?</\1>', '', html_str or '')
    s = re.sub(r'(?i)<img[^>]*>', ' [图片] ', s)
    s = re.sub(r'(?i)<br\s*/?>', '\n', s)
    s = re.sub(r'(?i)</(p|div|tr|li|h[1-6])>', '\n', s)
    s = re.sub(r'<[^>]+>', '', s)
    s = _html.unescape(s)
    s = re.sub(r'\n{3,}', '\n\n', s)
    return s.strip()


def _fmt_size(n) -> str:
    """字节数 → 人类可读"""
    try:
        n = int(n)
    except Exception:
        return ''
    if n <= 0:
        return ''
    if n < 1024:
        return f'{n} B'
    if n < 1024 * 1024:
        return f'{n / 1024:.0f} KB'
    return f'{n / 1024 / 1024:.1f} MB'


def _extract_email_addr(raw: str) -> str:
    m = re.search(r'<([^>]+)>', raw or '')
    return (m.group(1) if m else (raw or '')).strip()


def _fetch_remote_mail_image(url: str) -> bytes:
    """下载邮件外链图（直连优先，失败自动回退系统代理）"""
    for trust_env in (False, True):
        try:
            with _borrow_http_session(trust_env=trust_env) as s:
                r = s.get(url, timeout=(3, 6))
            if r.status_code == 200 and r.content and len(r.content) <= 5 * 1024 * 1024:
                return r.content
        except Exception:
            continue
    return b''


class _ElidedLabel(QLabel):
    """单行省略标签：超长文本尾部显示 … ，全文放 tooltip（悬停可见）。"""

    def __init__(self, text='', parent=None):
        super().__init__(parent)
        self._full_text = ''
        self.setWordWrap(False)
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(0)
        self.setFullText(text)

    def setFullText(self, text: str):
        self._full_text = text or ''
        self._apply_elide()

    def fullText(self) -> str:
        return self._full_text

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self._apply_elide()

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.FontChange:
            self._apply_elide()

    def _apply_elide(self):
        if not self._full_text:
            if self.text():
                super().setText('')
            if self.toolTip():
                self.setToolTip('')
            return
        w = max(self.width() - 2, 12)
        elided = self.fontMetrics().elidedText(self._full_text, Qt.ElideRight, w)
        if elided != self.text():
            super().setText(elided)
        tip = self._full_text if elided != self._full_text else ''
        if tip != self.toolTip():
            self.setToolTip(tip)


class _MailBodyView(RichHtmlBrowser):
    """邮件正文渲染区（基于共享 RichHtmlBrowser，支持 cid / data:base64 / 外链图 / 右键保存图片）"""

    def __init__(self, parent=None):
        super().__init__(
            parent,
            image_fetcher=_fetch_remote_mail_image,
            bg_name='mail_img',
        )


# =========================================================================
# 收件箱对话框（多文件夹 + 搜索 + 列表 + 正文 + 回复/转发 + 附件）
# =========================================================================
class InboxDialog(FramelessDialog):
    def __init__(self, plugin, open_uid=None, parent=None):
        super().__init__(parent, resizable=True)
        self.plugin = plugin
        self._closed = False
        self._initial_loaded = False
        self._loading = False
        self._pending_goto = None
        self._inflight_uids: set[str] = set()
        # 已看过的邮件缓存（uid → 消息 dict，LRU）：来回切换秒开
        self._msg_cache: OrderedDict[str, dict] = OrderedDict()
        self._page = 1
        self._total_pages = 1
        self._total = 0
        self._unseen = 0
        self._pagesize = _get_pagesize()
        self._preserve_uid: str | None = None
        self._folder = 'inbox'
        self._search_query = ''
        self._items: list[dict] = []
        self._current_msg = None
        self._open_uid_target = str(open_uid) if open_uid else None

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(200)
        self._resize_timer.timeout.connect(self._on_resize_settled)

        self.setWindowTitle(PLUGIN_NAME)
        self._title_label.setText('汕大邮箱')

        bg, text, sec, border = _theme_colors()

        # ── 顶部主工具行（精简为 5 项，宽/窄屏均不拥挤） ──
        bar = QWidget(self._outer)
        bar.setStyleSheet('background: transparent;')
        bl = QHBoxLayout(bar)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(8)

        self.btn_compose = PrimaryPushButton(FIF.SEND, '写邮件', bar)
        self.btn_compose.clicked.connect(lambda *_: self.plugin.show_compose(parent=self))
        bl.addWidget(self.btn_compose)

        self.combo_folder = ComboBox(bar)
        self.combo_folder.setFixedWidth(108)
        for _fid, flabel in MAIL_FOLDERS:
            self.combo_folder.addItem(flabel)
        self.combo_folder.currentIndexChanged.connect(self._on_folder_changed)
        bl.addWidget(self.combo_folder)

        self.edit_search = LineEdit(bar)
        self.edit_search.setPlaceholderText('搜索主题或发件人（回车搜索）…')
        self.edit_search.setClearButtonEnabled(True)
        self.edit_search.setMinimumWidth(180)
        self.edit_search.returnPressed.connect(self._on_search)
        self.edit_search.textChanged.connect(self._on_search_text_changed)
        bl.addWidget(self.edit_search, 1)

        self.btn_refresh = ToolButton(FIF.SYNC, bar)
        self.btn_refresh.setToolTip('刷新 (F5)')
        self.btn_refresh.clicked.connect(lambda *_: self.reload())
        bl.addWidget(self.btn_refresh)

        self.btn_web = ToolButton(FIF.GLOBE, bar)
        self.btn_web.setToolTip('打开网页版邮箱 (m.stu.edu.cn)')
        self.btn_web.clicked.connect(lambda *_: webbrowser.open(WEBMAIL_URL))
        bl.addWidget(self.btn_web)

        self.add_content(bar, 0)

        # ── 左右分栏：左侧邮件列表，右侧正文阅读区（可拖动分隔条调整比例） ──
        self.splitter = QSplitter(Qt.Horizontal, self._outer)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(4)
        self.splitter.setStyleSheet(
            f'QSplitter::handle {{ background: {border}; margin: 8px 1px; }}')

        # 左：列表操作条 + 邮件列表
        left_pane = QWidget(self.splitter)
        left_pane.setStyleSheet('background: transparent;')
        left_pane.setMinimumWidth(372)
        left_l = QVBoxLayout(left_pane)
        left_l.setContentsMargins(0, 0, 4, 0)
        left_l.setSpacing(6)

        list_ops = QWidget(left_pane)
        list_ops.setStyleSheet('background: transparent;')
        lol = QHBoxLayout(list_ops)
        lol.setContentsMargins(0, 0, 0, 0)
        lol.setSpacing(6)

        self.btn_read = PushButton(FIF.ACCEPT, '已读', list_ops)
        self.btn_read.setToolTip('将选中邮件标为已读')
        self.btn_read.clicked.connect(lambda *_: self.mark_read())
        lol.addWidget(self.btn_read)

        self.btn_unread = PushButton(FIF.CANCEL, '未读', list_ops)
        self.btn_unread.setToolTip('将选中邮件标为未读')
        self.btn_unread.clicked.connect(lambda *_: self.mark_unread())
        lol.addWidget(self.btn_unread)

        self.btn_read_all = PushButton(FIF.COMPLETED, '全部已读', list_ops)
        self.btn_read_all.setToolTip('把当前文件夹所有未读邮件标为已读')
        self.btn_read_all.clicked.connect(lambda *_: self.mark_all_read())
        lol.addWidget(self.btn_read_all)

        self.btn_del = PushButton(FIF.DELETE, '删除', list_ops)
        self.btn_del.clicked.connect(lambda *_: self.delete_selected())
        lol.addWidget(self.btn_del)
        lol.addStretch(1)
        left_l.addWidget(list_ops, 0)

        self.table = QTableWidget(0, 3, left_pane)
        self.table.setHorizontalHeaderLabels(['发件人', '主题', '时间'])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.setStyleSheet(self._table_style())
        install_row_hover(self.table)
        self.table.itemSelectionChanged.connect(self._on_select)
        left_l.addWidget(self.table, 1)

        # 右：主题 + 回复/转发 / 信头 / 正文 / 附件
        right_pane = QWidget(self.splitter)
        right_pane.setStyleSheet('background: transparent;')
        right_pane.setMinimumWidth(380)
        right_l = QVBoxLayout(right_pane)
        right_l.setContentsMargins(6, 0, 0, 0)
        right_l.setSpacing(8)

        subj_row = QWidget(right_pane)
        subj_row.setStyleSheet('background: transparent;')
        srl = QHBoxLayout(subj_row)
        srl.setContentsMargins(0, 0, 0, 0)
        srl.setSpacing(6)
        self.subject_label = _ElidedLabel('（选择一封邮件查看正文）', subj_row)
        self.subject_label.setStyleSheet(
            f'color: {text}; background: transparent;'
            f' font-size: 15px; font-weight: bold;')
        srl.addWidget(self.subject_label, 1)

        self.btn_reply = PushButton(FIF.RETURN, '回复', subj_row)
        self.btn_reply.setToolTip('回复当前邮件')
        self.btn_reply.setEnabled(False)
        self.btn_reply.clicked.connect(lambda *_: self.reply_selected())
        srl.addWidget(self.btn_reply, 0)

        self.btn_forward = PushButton(FIF.SHARE, '转发', subj_row)
        self.btn_forward.setToolTip('转发当前邮件')
        self.btn_forward.setEnabled(False)
        self.btn_forward.clicked.connect(lambda *_: self.forward_selected())
        srl.addWidget(self.btn_forward, 0)
        right_l.addWidget(subj_row, 0)

        head_row = QWidget(right_pane)
        head_row.setStyleSheet('background: transparent;')
        hl = QHBoxLayout(head_row)
        hl.setContentsMargins(0, 0, 0, 0)
        hl.setSpacing(8)
        self.from_label = _ElidedLabel('', head_row)
        self.from_label.setStyleSheet(
            f'color: {sec}; background: transparent; font-size: 12px;')
        hl.addWidget(self.from_label, 1)
        self.date_label = CaptionLabel('', head_row)
        self.date_label.setStyleSheet(f'color: {sec}; background: transparent;')
        hl.addWidget(self.date_label, 0)
        right_l.addWidget(head_row, 0)

        self.to_label = _ElidedLabel('', right_pane)
        self.to_label.setStyleSheet(
            f'color: {sec}; background: transparent; font-size: 12px;')
        right_l.addWidget(self.to_label, 0)

        self.cc_label = _ElidedLabel('', right_pane)
        self.cc_label.setStyleSheet(
            f'color: {sec}; background: transparent; font-size: 12px;')
        right_l.addWidget(self.cc_label, 0)

        self.body_view = _MailBodyView(right_pane)
        self.body_view.setStyleSheet(
            f'QTextBrowser {{ background: #ffffff; color: #1f1f1f;'
            f' border: 1px solid {border}; border-radius: 6px; padding: 8px;'
            f' selection-background-color: #2B88D8; }}')
        right_l.addWidget(self.body_view, 1)
        self.body_view.show_message('邮件正文显示在这里')

        # ── 附件行 ──
        att_bar = QWidget(right_pane)
        att_bar.setStyleSheet('background: transparent;')
        al = QHBoxLayout(att_bar)
        al.setContentsMargins(0, 0, 0, 0)
        al.setSpacing(8)
        self.att_label = _ElidedLabel('无附件', att_bar)
        self.att_label.setStyleSheet(
            f'color: {sec}; background: transparent; font-size: 12px;')
        al.addWidget(self.att_label, 1)
        self.btn_save_att = PushButton(FIF.SAVE, '保存附件', att_bar)
        self.btn_save_att.clicked.connect(lambda *_: self.save_attachments())
        self.btn_save_att.setEnabled(False)
        al.addWidget(self.btn_save_att)
        right_l.addWidget(att_bar, 0)

        self.splitter.addWidget(left_pane)
        self.splitter.addWidget(right_pane)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.add_content(self.splitter, 1)

        # ── 翻页 + 状态 ──
        page_bar = QWidget(self._outer)
        page_bar.setStyleSheet('background: transparent;')
        pl = QHBoxLayout(page_bar)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(8)
        self.btn_prev = PushButton(FIF.UP, '上一页', page_bar)
        self.btn_prev.clicked.connect(lambda *_: self.goto(self._page - 1))
        self.btn_next = PushButton(FIF.DOWN, '下一页', page_bar)
        self.btn_next.clicked.connect(lambda *_: self.goto(self._page + 1))
        pl.addWidget(self.btn_prev)
        pl.addWidget(self.btn_next)
        self.status_label = CaptionLabel('加载中…', page_bar)
        self.status_label.setStyleSheet(f'color: {sec}; background: transparent;')
        pl.addWidget(self.status_label, 1)
        btn_close = PushButton('关闭', page_bar)
        btn_close.clicked.connect(self.reject)
        pl.addWidget(btn_close)
        self.add_content(page_bar, 0)

        w, h = _get_win_size('inbox', 1160, 720, min_w=860, min_h=540)
        self.fit_initial_size(w, h, min_w=860, min_h=540, parent=parent)
        left_w = max(372, _get_splitter_left(410))
        self.splitter.setSizes([left_w, max(380, self.width() - left_w - 80)])

        # 禁止 QDialog 默认按钮抢占回车键（避免搜索框回车误触「写邮件」）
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

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_F5:
            self.reload()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            # 拦截回车避免 QDialog 触发默认按钮（如「写邮件」）；搜索框由 returnPressed 单独处理
            event.accept()
            return
        super().keyPressEvent(event)

    def _persist_geometry(self):
        if not self._is_maximized:
            _save_win_size('inbox', self.width(), self.height())
            try:
                sizes = self.splitter.sizes()
                if sizes and sizes[0] >= 280:
                    _save_splitter_left(sizes[0])
            except Exception:
                pass

    def _mark_closed(self):
        if self._closed:
            return
        self._closed = True
        self._resize_timer.stop()
        self._persist_geometry()
        try:
            self.body_view.cancel_pending()
        except Exception:
            pass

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

    # ── 文件夹与搜索 ──

    def _folder_label(self) -> str:
        for fid, label in MAIL_FOLDERS:
            if fid == self._folder:
                return label
        return '收件箱'

    def _on_folder_changed(self, index: int):
        if 0 <= index < len(MAIL_FOLDERS):
            self._folder = MAIL_FOLDERS[index][0]
        is_outbound = self._folder in ('sentitems', 'drafts')
        self.table.setHorizontalHeaderLabels(
            ['收件人' if is_outbound else '发件人', '主题', '时间'])
        self._page = 1
        self.goto(1)

    def _on_search(self):
        self._search_query = self.edit_search.text().strip()
        self._page = 1
        self.goto(1)

    def _on_search_text_changed(self, text: str):
        if not text.strip() and self._search_query:
            self._search_query = ''
            self._page = 1
            self.goto(1)

    def focus_and_open(self, open_uid: str | None = None):
        """已有收件箱窗口存活时激活并跳转到目标邮件"""
        if open_uid:
            self._open_uid_target = str(open_uid)
            if self._folder != 'inbox':
                self.combo_folder.setCurrentIndex(0)
        self.raise_()
        self.activateWindow()
        self.reload()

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
        if self._search_query:
            self._pagesize = new_ps
            if max(new_ps, 30) == max(old_ps, 30):
                return
            uid = self._selected_uid()
            self._preserve_uid = str(uid) if uid else None
            self.goto(1)
            return
        if (
            self._page == 1
            and self._total > 0
            and len(self._items) >= self._total
            and self._total <= min(old_ps, new_ps)
        ):
            self._pagesize = new_ps
            self._total_pages = 1
            return
        first_idx = max(0, (self._page - 1) * old_ps)
        new_page = first_idx // new_ps + 1
        self._pagesize = new_ps
        if self._total > 0:
            self._total_pages = max(1, (self._total + new_ps - 1) // new_ps)
            new_page = min(new_page, self._total_pages)
        uid = self._selected_uid()
        self._preserve_uid = str(uid) if uid else None
        self.goto(new_page)

    def reload(self):
        self._resize_timer.stop()
        self._pagesize = self._calc_pagesize()
        self.goto(self._page)

    def goto(self, page: int):
        page_ = max(int(page), 1)
        if self._loading:
            self._pending_goto = (page_, self._folder, self._search_query)
            return
        self._loading = True
        self._requested_page = page_
        folder = self._folder
        search = self._search_query
        if search:
            self._set_status(f'正在搜索“{search}”…')
        else:
            self._set_status(f'正在加载{self._folder_label()}第 {page_} 页…')
        self._set_paging_enabled(False)

        plugin = self.plugin
        pagesize = self._pagesize

        def job():
            return plugin.make_client().list_messages(
                page_, pagesize, folder=folder, search=search)

        run_bg(job, 'mail_list', self._on_loaded, log_level=None)

    def _on_loaded(self, result):
        if self._closed:
            return
        self._loading = False

        if isinstance(result, Exception):
            self._preserve_uid = None
            self._set_paging_enabled(True)
            self._set_status(f'加载失败: {result}')
            self._drain_pending_goto()
            return

        self._items = result.get('items', [])
        self._page = int(result.get('page') or 1)
        self._total_pages = max(int(result.get('total_pages') or 1), 1)
        self._total = int(result.get('total') or 0)
        self._unseen = int(result.get('unseen') or 0)
        if result.get('folder') == 'inbox' and not result.get('search'):
            self.plugin.set_unread(self._unseen)
        self._set_paging_enabled(True)

        self._fill_table(self._items)
        self._refresh_status_text()

        if self._open_uid_target:
            uid = self._open_uid_target
            self._open_uid_target = None
            self._select_uid_row(uid)
            self._open_uid(uid)

        self._drain_pending_goto()

    def _drain_pending_goto(self):
        pending = self._pending_goto
        self._pending_goto = None
        if pending:
            page_, folder, search = pending
            self._folder = folder
            self._search_query = search
            self.goto(page_)

    def _refresh_status_text(self):
        if self._search_query:
            self._set_status(
                f'{self._folder_label()}搜索“{self._search_query}” · 找到 {self._total} 封')
        else:
            self._set_status(
                f'{self._folder_label()} · 第 {self._page} / {self._total_pages} 页'
                f' · 共 {self._total} 封 · 未读 {self._unseen}')

    # 行内未读标记：● 前缀 + 加粗 + 主题红字（三保险，防 QSS/选中态吞色）
    _RAW_SUBJ_ROLE = Qt.UserRole + 1

    @staticmethod
    def _unread_color() -> str:
        try:
            from qfluentwidgets import isDarkTheme
            return '#ff7d7d' if isDarkTheme() else '#e05252'
        except Exception:
            return '#e05252'

    def _set_row_seen_style(self, row: int, seen: bool):
        """应用某行的已读/未读视觉（幂等，可反复调用）"""
        from_it = self.table.item(row, 0)
        subj_it = self.table.item(row, 1)
        date_it = self.table.item(row, 2)
        if not all((from_it, subj_it, date_it)):
            return
        raw = str(subj_it.data(self._RAW_SUBJ_ROLE) or '')
        _, text_color, _, _ = _theme_colors()
        if seen:
            plain = QFont(self.table.font())
            for it in (from_it, subj_it, date_it):
                it.setFont(plain)
                it.setForeground(QColor(text_color))
            subj_it.setText(raw)
        else:
            bold = QFont(self.table.font())
            bold.setBold(True)
            for it in (from_it, subj_it, date_it):
                it.setFont(bold)
            subj_it.setText(f'\u25cf {raw}')
            subj_it.setForeground(QColor(self._unread_color()))

    def _fill_table(self, items):
        preserve_uid = self._preserve_uid
        self._preserve_uid = None
        self.table.setRowCount(0)
        is_outbound = self._folder in ('sentitems', 'drafts')
        for it in items:
            r = self.table.rowCount()
            self.table.insertRow(r)

            peer_raw = it.get('to', '') if is_outbound else it.get('from', '')
            from_item = QTableWidgetItem(self._short_addr(peer_raw))
            subject_raw = str(it.get('subject', ''))
            if it.get('has_attachments'):
                subject_display = f'📎 {subject_raw}'
            else:
                subject_display = subject_raw
            subj_item = QTableWidgetItem(subject_display)
            date_str = str(it.get('date') or '')
            date_item = QTableWidgetItem(date_str[5:] if len(date_str) >= 16 else date_str)
            for item in (from_item, subj_item, date_item):
                item.setData(Qt.UserRole, it.get('uid'))
            subj_item.setData(self._RAW_SUBJ_ROLE, subject_display)
            self.table.setItem(r, 0, from_item)
            self.table.setItem(r, 1, subj_item)
            self.table.setItem(r, 2, date_item)
            self._set_row_seen_style(r, bool(it.get('seen', True)))

        if items and not self._open_uid_target:
            if preserve_uid and any(str(it.get('uid')) == preserve_uid for it in items):
                self._select_uid_row(preserve_uid)
            else:
                self.table.selectRow(0)
        elif not items:
            self._current_msg = None
            self.btn_reply.setEnabled(False)
            self.btn_forward.setEnabled(False)
            empty_msg = (f'（未找到匹配“{self._search_query}”的邮件）'
                         if self._search_query else f'（{self._folder_label()}为空）')
            self._set_header(empty_msg)
            self.body_view.show_message(empty_msg)
            self.att_label.setFullText('无附件')
            self.btn_save_att.setEnabled(False)

    def _select_uid_row(self, uid: str):
        """高亮目标邮件所在行（不触发加载信号）"""
        try:
            self.table.blockSignals(True)
            for r in range(self.table.rowCount()):
                item = self.table.item(r, 0)
                if item and str(item.data(Qt.UserRole)) == str(uid):
                    self.table.selectRow(r)
                    break
        finally:
            self.table.blockSignals(False)

    @staticmethod
    def _short_addr(addr: str) -> str:
        first = (addr or '').split(',')[0].strip()
        m = re.search(r'<([^>]+)>', first)
        if m:
            return m.group(1)
        return first

    def _set_header(self, subject: str, from_: str = '', date: str = '',
                    to: str = '', cc: str = ''):
        self.subject_label.setFullText(subject or '')
        self.from_label.setFullText(f'发件人：{from_}' if from_ else '')
        self.date_label.setText(date or '')
        self.to_label.setFullText(f'收件人：{to}' if to else '')
        self.to_label.setVisible(bool(to))
        self.cc_label.setFullText(f'抄送：{cc}' if cc else '')
        self.cc_label.setVisible(bool(cc))

    def _set_status(self, msg: str):
        try:
            self.status_label.setText(msg)
        except RuntimeError:
            pass

    def _set_paging_enabled(self, enabled: bool):
        try:
            self.btn_prev.setEnabled(enabled and self._page > 1)
            self.btn_next.setEnabled(enabled and self._page < self._total_pages)
        except RuntimeError:
            pass

    # ── 打开邮件 ──

    def _selected_row(self) -> int:
        rows = (self.table.selectionModel().selectedRows()
                if self.table.selectionModel() else [])
        return rows[0].row() if rows else -1

    def _selected_uid(self):
        r = self._selected_row()
        if r < 0:
            return None
        item = self.table.item(r, 0)
        return item.data(Qt.UserRole) if item else None

    def _on_select(self):
        uid = self._selected_uid()
        if uid is None:
            return
        self._open_uid(str(uid))

    def _open_uid(self, uid: str):
        uid = str(uid)
        cached = self._msg_cache.get(uid)
        if cached is not None:
            self._msg_cache.move_to_end(uid)
            self._on_fetched(uid, cached)
            return
        if uid in self._inflight_uids:
            return
        self._inflight_uids.add(uid)
        self._current_msg = None
        self.btn_reply.setEnabled(False)
        self.btn_forward.setEnabled(False)
        self._set_header('加载中…')
        self.body_view.show_message('加载中…')
        self.att_label.setFullText('无附件')
        self.btn_save_att.setEnabled(False)

        plugin = self.plugin

        def job():
            return plugin.make_client().fetch_message(uid)

        def done(result):
            self._on_fetched(uid, result)

        run_bg(job, 'mail_read', done, log_level=None)

    def _on_fetched(self, uid: str, result):
        self._inflight_uids.discard(uid)
        if self._closed:
            return
        if not isinstance(result, Exception):
            self._msg_cache[uid] = result
            self._msg_cache.move_to_end(uid)
            while len(self._msg_cache) > MSG_CACHE_MAX:
                self._msg_cache.popitem(last=False)
        sel = self._selected_uid()
        if sel is not None and str(sel) != str(uid):
            return
        if isinstance(result, Exception):
            self._set_header('加载失败')
            self.body_view.show_message(f'读取邮件失败：{result}')
            self._set_status(f'读取邮件失败: {result}')
            return

        self._current_msg = result
        self.btn_reply.setEnabled(True)
        self.btn_forward.setEnabled(True)
        self._set_header(
            result.get('subject', ''),
            result.get('from', ''), result.get('date', ''),
            result.get('to', ''), result.get('cc', ''))

        text = result.get('text') or ''
        html = result.get('html') or ''
        if not text and html:
            text = _html_to_text(html)
        self.body_view.show_content(html, text or '（正文为空）',
                                    result.get('attachments') or [])

        atts = result.get('attachments') or []
        if atts:
            parts = []
            for a in atts:
                label = str(a.get('filename') or 'attachment')
                if a.get('inline'):
                    label += '（内嵌）'
                elif a.get('link'):
                    label += '（云链接）'
                sz = _fmt_size(a.get('size') or len(a.get('data') or b''))
                if sz:
                    label += f' {sz}'
                parts.append(label)
            self.att_label.setFullText(f'附件（{len(atts)}）：' + '、'.join(parts))
            self.btn_save_att.setEnabled(True)
        elif not result.get('atts_ok', True) or result.get('has_attachments'):
            self.att_label.setFullText('附件内容获取失败（可到网页版查看）')
            self.btn_save_att.setEnabled(False)
        else:
            self.att_label.setFullText('无附件')
            self.btn_save_att.setEnabled(False)

    # ── 回复 / 转发 ──

    @staticmethod
    def _quote_body(msg: dict) -> str:
        sep = '\n' + '-' * 36 + '\n'
        meta_lines = [
            f"发件人: {msg.get('from', '')}",
            f"时间: {msg.get('date', '')}",
            f"主题: {msg.get('subject', '')}",
        ]
        if msg.get('to'):
            meta_lines.append(f"收件人: {msg.get('to', '')}")
        orig = (msg.get('text') or '').strip()
        return f"\n\n{sep}" + '\n'.join(meta_lines) + f"\n\n{orig}"

    def reply_selected(self):
        msg = self._current_msg
        if not msg:
            self.plugin.sdk.show_message('提示', '请先选择并等待邮件正文加载完成', parent=self)
            return
        to = _extract_email_addr(msg.get('from', ''))
        subj = str(msg.get('subject') or '')
        if not subj.lower().startswith('re:'):
            subj = f'Re: {subj}'
        self.plugin.show_compose(
            to=to, subject=subj, body=self._quote_body(msg), parent=self)

    def forward_selected(self):
        msg = self._current_msg
        if not msg:
            self.plugin.sdk.show_message('提示', '请先选择并等待邮件正文加载完成', parent=self)
            return
        subj = str(msg.get('subject') or '')
        if not subj.lower().startswith('fwd:'):
            subj = f'Fwd: {subj}'
        self.plugin.show_compose(
            to='', subject=subj, body=self._quote_body(msg), parent=self)

    # ── 已读 / 未读 / 删除（乐观原地更新） ──

    def _find_row_by_uid(self, uid: str) -> int:
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            if it is not None and str(it.data(Qt.UserRole)) == str(uid):
                return r
        return -1

    def _apply_seen_local(self, uid: str, seen: bool) -> bool | None:
        """原地切换单行已读/未读状态并返回旧状态（无变化返回 None）"""
        r = self._find_row_by_uid(uid)
        if r < 0 or r >= len(self._items):
            return None
        old_seen = bool(self._items[r].get('seen', True))
        if old_seen == seen:
            return None
        self._items[r]['seen'] = seen
        self._set_row_seen_style(r, seen)
        delta = -1 if seen else 1
        self._unseen = max(0, self._unseen + delta)
        if self._folder == 'inbox' and not self._search_query:
            self.plugin.set_unread(self._unseen)
        self._refresh_status_text()
        return old_seen

    def mark_read(self):
        uid = self._selected_uid()
        if uid is None:
            self.plugin.sdk.show_message('提示', '请先选中一封邮件', parent=self)
            return
        self._toggle_seen(str(uid), True)

    def mark_unread(self):
        uid = self._selected_uid()
        if uid is None:
            self.plugin.sdk.show_message('提示', '请先选中一封邮件', parent=self)
            return
        self._toggle_seen(str(uid), False)

    def _toggle_seen(self, uid: str, seen: bool):
        old_seen = self._apply_seen_local(uid, seen)
        if old_seen is None:
            self._set_status('已是已读状态' if seen else '已是未读状态')
            return
        plugin = self.plugin

        def job():
            plugin.make_client().set_seen(uid, seen)
            return True

        def done(result):
            if self._closed:
                return
            if isinstance(result, Exception):
                # 失败回滚原地状态
                self._apply_seen_local(uid, old_seen)
                self._set_status(f'操作失败: {result}')
                return
            self._set_status('已标为已读' if seen else '已标为未读')

        run_bg(job, 'mail_flag', done)

    def mark_all_read(self):
        if not self.btn_read_all.isEnabled():
            return
        self.btn_read_all.setEnabled(False)
        self._set_status('正在批量标为已读…')
        plugin = self.plugin
        folder = self._folder

        def job():
            return plugin.make_client().mark_all_read(folder=folder)

        def done(result):
            if self._closed:
                if not isinstance(result, Exception) and folder == 'inbox':
                    try:
                        n_done = int(result or 0)
                        if n_done > 0:
                            plugin.set_unread(max(0, plugin._unread - n_done))
                    except Exception:
                        pass
                return
            try:
                self.btn_read_all.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(result, Exception):
                self._set_status(f'操作失败: {result}')
                return
            n = int(result or 0)
            self.reload()
            self._set_status(f'已全部标为已读（{n} 封）')

        run_bg(job, 'mail_flag', done)

    def delete_selected(self):
        uid = self._selected_uid()
        if uid is None:
            self.plugin.sdk.show_message('提示', '请先选中一封邮件', parent=self)
            return
        ok = FramelessDialog.show_confirm(
            '删除邮件', '确定删除这封邮件吗？\n删除后可在「已删除」文件夹或网页版中找回。', self)
        if not ok:
            return
        self._msg_cache.pop(str(uid), None)
        self._run_flag_job(lambda c: c.delete(str(uid)), '已删除')

    def _run_flag_job(self, op, done_msg: str):
        plugin = self.plugin

        def job():
            op(plugin.make_client())
            return True

        def done(result):
            if self._closed:
                return
            if isinstance(result, Exception):
                self._set_status(f'操作失败: {result}')
                return
            self._set_status(done_msg)
            self.reload()

        run_bg(job, 'mail_flag', done)

    def save_attachments(self):
        msg = self._current_msg
        if not msg or not msg.get('attachments'):
            return
        dir_ = QFileDialog.getExistingDirectory(self, '选择附件保存目录')
        if not dir_:
            return
        plugin = self.plugin
        mid = str(msg.get('uid') or '')
        atts = [dict(a) for a in msg['attachments']]
        base = Path(dir_)

        def job():
            client = plugin.make_client()
            saved, skipped = [], []
            for a in atts:
                raw_name = str(a.get('filename') or 'attachment')
                if a.get('link'):
                    skipped.append(raw_name)
                    continue
                data = a.get('data') or b''
                if not data and a.get('id'):
                    try:
                        data = client.download_attachment(mid, str(a.get('id')))
                    except Exception:
                        data = b''
                if not data:
                    skipped.append(raw_name)
                    continue
                try:
                    target = unique_path(base, raw_name)
                    target.write_bytes(data)
                    saved.append(target.name)
                except Exception as e:
                    plugin.sdk.logger_error(f'保存附件失败: {e}')
                    skipped.append(raw_name)
            return saved, skipped

        def done(result):
            if self._closed:
                return
            try:
                self.btn_save_att.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(result, Exception):
                self._set_status(f'保存附件失败: {result}')
                return
            saved, skipped = result
            tip = f'已保存 {len(saved)} 个附件到 {dir_}'
            if skipped:
                tip += f'（{len(skipped)} 个无内容跳过：{"、".join(skipped[:3])}）'
            self._set_status(tip)

        self.btn_save_att.setEnabled(False)
        self._set_status('正在保存附件…')
        run_bg(job, 'mail_save_att', done, log_level=None)


# =========================================================================
# 写邮件对话框
# =========================================================================
class ComposeDialog(FramelessDialog):
    def __init__(self, plugin, to: str = '', subject: str = '',
                 body: str = '', cc: str = '', parent=None):
        super().__init__(parent, resizable=True)
        self.plugin = plugin
        self.attachments: list[str] = []
        self._closed = False
        self.setWindowTitle('写邮件')
        self._title_label.setText('写邮件')

        bg, text, sec, border = _theme_colors()

        # ── 紧凑单行信头表单（标签与输入框同行，节省纵向空间且最小尺寸不挤压） ──
        header_box = QWidget(self._outer)
        header_box.setStyleSheet('background: transparent;')
        hl_box = QVBoxLayout(header_box)
        hl_box.setContentsMargins(0, 0, 0, 0)
        hl_box.setSpacing(8)

        def _make_field_row(label: str, widget: QWidget):
            row = QWidget(header_box)
            row.setStyleSheet('background: transparent;')
            rl = QHBoxLayout(row)
            rl.setContentsMargins(0, 0, 0, 0)
            rl.setSpacing(8)
            lbl = BodyLabel(label, row)
            lbl.setFixedWidth(68)
            lbl.setStyleSheet(f'color: {text}; background: transparent;')
            rl.addWidget(lbl, 0)
            rl.addWidget(widget, 1)
            hl_box.addWidget(row)

        self._accounts = plugin.list_accounts()
        self.combo_account = ComboBox(header_box)
        self.combo_account.setMinimumWidth(220)

        cur_email = plugin.get_email_address()
        cur_idx_in_list = -1
        for i, a in enumerate(self._accounts):
            self.combo_account.addItem(f"{a['email']}（{a['name']}）")
            if a['email'] == cur_email:
                cur_idx_in_list = i
        if cur_idx_in_list < 0 and cur_email:
            self.combo_account.addItem(f'{cur_email}（当前）')
            self._accounts.append({'idx': None, 'name': cur_email,
                                   'email': cur_email})
            cur_idx_in_list = len(self._accounts) - 1
        if cur_idx_in_list >= 0:
            self.combo_account.setCurrentIndex(cur_idx_in_list)
        _make_field_row('发件账号:', self.combo_account)

        self.edit_to = LineEdit(header_box)
        self.edit_to.setPlaceholderText('如 24sanzhang@stu.edu.cn，多个地址用逗号分隔')
        self.edit_to.setText(to)
        _make_field_row('收件人:', self.edit_to)

        self.edit_cc = LineEdit(header_box)
        self.edit_cc.setPlaceholderText('可留空')
        self.edit_cc.setText(cc)
        _make_field_row('抄送:', self.edit_cc)

        self.edit_subject = LineEdit(header_box)
        self.edit_subject.setPlaceholderText('邮件主题')
        self.edit_subject.setText(subject)
        _make_field_row('主题:', self.edit_subject)

        self.add_content(header_box, 0)

        self.edit_body = QPlainTextEdit(self._outer)
        self.edit_body.setPlaceholderText('在此输入邮件正文…')
        self.edit_body.setPlainText(body)
        self.edit_body.setMinimumHeight(140)
        self.edit_body.setStyleSheet(
            f'QPlainTextEdit {{ background: {bg}; color: {text};'
            f' border: 1px solid {border}; border-radius: 6px; padding: 8px;'
            f' font-size: 13px; }}')
        self.add_content(self.edit_body, 1)

        att_bar = QWidget(self._outer)
        att_bar.setStyleSheet('background: transparent;')
        al = QHBoxLayout(att_bar)
        al.setContentsMargins(0, 0, 0, 0)
        al.setSpacing(6)
        btn_att = PushButton(FIF.ADD, '添加附件', att_bar)
        btn_att.clicked.connect(self._add_attachments)
        al.addWidget(btn_att)
        self.btn_clear_att = PushButton(FIF.DELETE, '清空', att_bar)
        self.btn_clear_att.setEnabled(False)
        self.btn_clear_att.clicked.connect(self._clear_attachments)
        al.addWidget(self.btn_clear_att)
        self.att_label = CaptionLabel('未选择附件', att_bar)
        self.att_label.setStyleSheet(f'color: {sec}; background: transparent;')
        al.addWidget(self.att_label, 1)
        self.add_content(att_bar, 0)

        self._sending = False
        self.btn_send = PrimaryPushButton(FIF.SEND, '发送', self._outer)
        self.btn_send.clicked.connect(self._send)
        btn_cancel = PushButton('取消', self._outer)
        btn_cancel.clicked.connect(self.reject)
        self.add_buttons(btn_cancel, self.btn_send)

        w, h = _get_win_size('compose', 680, 580, min_w=540, min_h=460)
        self.fit_initial_size(w, h, min_w=540, min_h=460, parent=parent)
        self.disable_auto_default()

    def _persist_geometry(self):
        if not self._is_maximized:
            _save_win_size('compose', self.width(), self.height())

    def _mark_closed(self):
        if self._closed:
            return
        self._closed = True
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

    def _refresh_att_ui(self):
        if self.attachments:
            names = '、'.join(Path(p).name for p in self.attachments)
            self.att_label.setText(f'已选 {len(self.attachments)} 个：{names}')
            self.att_label.setToolTip(names)
            self.btn_clear_att.setEnabled(True)
        else:
            self.att_label.setText('未选择附件')
            self.att_label.setToolTip('')
            self.btn_clear_att.setEnabled(False)

    def _add_attachments(self):
        paths, _ = QFileDialog.getOpenFileNames(self, '选择附件')
        if not paths:
            return
        for p in paths:
            if p not in self.attachments:
                self.attachments.append(p)
        self._refresh_att_ui()

    def _clear_attachments(self):
        self.attachments.clear()
        self._refresh_att_ui()

    def _send(self):
        if self._sending:
            return
        to = self.edit_to.text().strip()
        if not to:
            self.plugin.sdk.show_message('提示', '请填写收件人', parent=self)
            return
        plugin = self.plugin
        cc = self.edit_cc.text().strip()
        subject = self.edit_subject.text().strip()
        body = self.edit_body.toPlainText()
        atts = list(self.attachments)

        sel_idx = self.combo_account.currentIndex()
        if 0 <= sel_idx < len(self._accounts):
            acc_idx = self._accounts[sel_idx]['idx']
        else:
            acc_idx = None

        self._sending = True
        self.btn_send.setEnabled(False)
        self.btn_send.setText('发送中…')

        def _restore_btn():
            self._sending = False
            try:
                self.btn_send.setEnabled(True)
                self.btn_send.setText('发送')
            except RuntimeError:
                pass

        def job():
            if acc_idx is not None:
                email, password = plugin.get_account_creds(acc_idx)
                if not email:
                    raise MailError('无法读取所选账号的凭据')
                client = plugin.make_client_with(email, password)
            else:
                client = plugin.make_client()
            client.send(to, subject, body, cc=cc, attachments=atts)
            return True

        def done(result):
            if self._closed:
                return
            if isinstance(result, Exception):
                _restore_btn()
                self.plugin.sdk.show_message('发送失败', str(result), parent=self)
                return
            self.plugin.sdk.show_message('已发送', '邮件发送成功。', parent=self)
            self.accept()

        try:
            run_bg(job, 'mail_send', done)
        except Exception:
            _restore_btn()
            raise


# =========================================================================
# 设置对话框
# =========================================================================
class MailSettingDialog(FramelessDialog):
    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._closed = False
        self._testing = False
        self.setWindowTitle(f'{PLUGIN_NAME} 设置')
        self._title_label.setText(f'{PLUGIN_NAME} 设置')

        bg, text, sec, border = _theme_colors()

        row1 = QWidget(self._outer)
        row1.setStyleSheet('background: transparent;')
        hl1 = QHBoxLayout(row1)
        hl1.setContentsMargins(0, 0, 0, 0)
        lbl_poll = BodyLabel('新邮件自动检查间隔:', row1)
        lbl_poll.setStyleSheet(f'color: {text}; background: transparent;')
        hl1.addWidget(lbl_poll)
        self.combo_poll = ComboBox(row1)
        for label in ('关闭', '1 分钟', '3 分钟', '5 分钟', '10 分钟'):
            self.combo_poll.addItem(label)
        self.combo_poll.setCurrentIndex(self._poll_index(_get_poll_minutes()))
        hl1.addWidget(self.combo_poll)
        hl1.addStretch(1)
        self.add_content(row1, 0)

        row2 = QWidget(self._outer)
        row2.setStyleSheet('background: transparent;')
        hl2 = QHBoxLayout(row2)
        hl2.setContentsMargins(0, 0, 0, 0)
        lbl_ps = BodyLabel('每页显示封数:', row2)
        lbl_ps.setStyleSheet(f'color: {text}; background: transparent;')
        hl2.addWidget(lbl_ps)
        self.combo_pagesize = ComboBox(row2)
        self.combo_pagesize.addItem('自动（随窗口）')
        for n in (10, 20, 50):
            self.combo_pagesize.addItem(str(n))
        if _is_auto_pagesize():
            self.combo_pagesize.setCurrentIndex(0)
        else:
            idx = self.combo_pagesize.findText(str(_get_pagesize()))
            self.combo_pagesize.setCurrentIndex(idx if idx >= 0 else 0)
        hl2.addWidget(self.combo_pagesize)
        hl2.addStretch(1)
        self.add_content(row2, 0)

        tip = CaptionLabel(
            '· 邮箱账号即「校园网账号@stu.edu.cn」，与当前校园网账号一致\n'
            '· 发件可在「写邮件」里选择账号列表中的任意账号（令牌按账号隔离）\n'
            '· 密码与令牌仅保存在本机 config 目录中，请勿共享配置目录',
            self._outer)
        tip.setWordWrap(True)
        tip.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        tip.setMinimumHeight(72)
        tip.setStyleSheet(f'color: {sec}; background: transparent;')
        self.add_content(tip, 1)

        self.btn_test = PushButton(FIF.LINK, '测试连接', self._outer)
        self.btn_test.clicked.connect(self._test)
        btn_save = PrimaryPushButton(FIF.SAVE, '保存', self._outer)
        btn_save.clicked.connect(self._save)
        btn_cancel = PushButton('取消', self._outer)
        btn_cancel.clicked.connect(self.reject)
        self.add_buttons(self.btn_test, btn_cancel, btn_save)
        self.fit_initial_size(480, 360, min_w=440, min_h=340, parent=parent)
        self.disable_auto_default()

    def reject(self):
        self._closed = True
        super().reject()

    def accept(self):
        self._closed = True
        super().accept()

    def closeEvent(self, event):
        self._closed = True
        super().closeEvent(event)

    @staticmethod
    def _poll_index(minutes: int) -> int:
        mapping = {0: 0, 1: 1, 3: 2, 5: 3, 10: 4}
        return mapping.get(minutes, 2)

    @staticmethod
    def _poll_minutes(index: int) -> int:
        mapping = {0: 0, 1: 1, 2: 3, 3: 5, 4: 10}
        return mapping.get(index, 3)

    def _save(self):
        try:
            _set_cfg('mail', 'poll_minutes', self._poll_minutes(
                self.combo_poll.currentIndex()))
            if self.combo_pagesize.currentIndex() == 0:
                _set_cfg('mail', 'auto_pagesize', True)
            else:
                _set_cfg('mail', 'auto_pagesize', False)
                _set_cfg('mail', 'pagesize', int(self.combo_pagesize.currentText()))
        except Exception as e:
            self.plugin.sdk.logger_error(f'保存邮箱设置失败: {e}')
        self.plugin.apply_settings()
        self.accept()

    def _test(self):
        if self._testing:
            return
        self._testing = True
        self.btn_test.setEnabled(False)
        self.btn_test.setText('测试中…')
        plugin = self.plugin

        def job():
            return plugin.make_client().test_connection()

        def done(result):
            self._testing = False
            if self._closed:
                return
            try:
                self.btn_test.setEnabled(True)
                self.btn_test.setText('测试连接')
            except RuntimeError:
                return
            if isinstance(result, Exception):
                self.plugin.sdk.show_message('测试连接', f'连接失败：\n{result}', parent=self)
            else:
                self.plugin.sdk.show_message(
                    '测试连接', f'连接成功！\n{result}', parent=self)

        run_bg(job, 'mail_test', done)


# =========================================================================
# Plugin
# =========================================================================
class Plugin:  # 类名固定为 Plugin，不能变动，否则无法识别
    @hook
    def start(self, api) -> bool:
        """插件加载时执行,传api包含已实例化的wifi和webvpn类"""
        self.api = api
        self.sdk = PluginSDK(api, PLUGIN_NAME)
        self._unread = 0
        self._inbox_dlg = None
        self._compose_dlgs: list = []
        self._polling = False

        self.notifier = get_notifier()
        self.notifier.bind(api)

        self._timer = QTimer()
        self._timer.timeout.connect(self._poll_tick)
        self.apply_settings()
        if _get_poll_minutes() > 0:
            QTimer.singleShot(3000, self._poll_tick)

        self.sdk.logger_info('插件已加载')
        return True

    def _close_open_dialogs(self):
        inbox = getattr(self, '_inbox_dlg', None)
        self._inbox_dlg = None
        if inbox is not None:
            try:
                inbox.close()
            except RuntimeError:
                pass
        for dlg in list(getattr(self, '_compose_dlgs', ())):
            try:
                dlg.close()
            except RuntimeError:
                pass
        if hasattr(self, '_compose_dlgs'):
            self._compose_dlgs.clear()

    @hook
    def on_disable(self):
        try:
            self._timer.stop()
        except Exception:
            pass
        self._close_open_dialogs()
        _close_http_sessions()
        self.sdk.logger_info(f'{PLUGIN_NAME}禁用')

    @hook
    def on_exit(self):
        try:
            self._timer.stop()
        except Exception:
            pass
        self._close_open_dialogs()
        _close_http_sessions()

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
        title = '📬 收件箱'
        if self._unread > 0:
            title = f'📬 收件箱（{self._unread} 未读）'
        menu = PluginMenu()
        menu.add_funcs([
            {'function': title, 'object': self.show_inbox},
            {'function': '✉️ 写邮件', 'object': self.show_compose},
            {'function': '🌐 网页版邮箱', 'object': self.open_webmail},
            {'function': '⚙️ 设置', 'object': self.on_setting},
        ])
        return menu.get_all()

    @hook
    def on_setting(self):
        """当设置按钮被点击"""
        try:
            MailSettingDialog(self).exec()
        except Exception as e:
            self.sdk.logger_error(f'打开设置失败: {e}')

    # ── 账号与客户端 ──

    def apply_settings(self):
        """应用配置（重启检查定时器，并同步已打开收件箱的每页封数）"""
        minutes = _get_poll_minutes()
        self._timer.stop()
        if minutes > 0:
            self._timer.start(minutes * 60 * 1000)
        dlg = getattr(self, '_inbox_dlg', None)
        if dlg is not None:
            try:
                if not dlg._closed and dlg.isVisible():
                    dlg.reload()
            except RuntimeError:
                pass

    def get_current_account(self) -> dict:
        """读取主程序当前校园网账号，未配置时自动回退 WebVPN 账号（{'name':xxx,'pwd':xxx}）"""
        try:
            from src.network_mode import resolve_shared_stu_credentials

            name, password, _src = resolve_shared_stu_credentials(
                self.api.CFG_DIR,
                self.api.MAIN_CFG,
                wifi_obj=getattr(self.api, 'wifi', None),
                webvpn_obj=getattr(self.api, 'webvpn', None),
            )
            return {'name': name, 'pwd': password}
        except Exception as e:
            self.sdk.logger_error(f'读取当前账号失败: {e}')
            return {'name': '', 'pwd': ''}

    def list_accounts(self) -> list:
        """列出所有校园网账号（无校园网账号时回退列出 WebVPN 账号）：[{'idx', 'name', 'email'}]"""
        accounts = []
        try:
            for fname in sorted(os.listdir(self.api.CFG_DIR)):
                m = re.match(r'account_(\d+)\.toml$', fname)
                if not m:
                    continue
                idx = int(m.group(1))
                try:
                    cfg = self.api.cfg(os.path.join(self.api.CFG_DIR, fname))
                    name = str(cfg.get('setting', 'name', '') or '').strip()
                    if not name:
                        continue
                    email = name if '@' in name else f'{name}@{DEFAULT_SUFFIX}'
                    accounts.append({'idx': idx, 'name': name, 'email': email})
                except Exception:
                    continue
            if not accounts:
                acc = self.get_current_account()
                name = str(acc.get('name') or '').strip()
                if name:
                    email = name if '@' in name else f'{name}@{DEFAULT_SUFFIX}'
                    accounts.append({'idx': -1, 'name': name, 'email': email})
        except Exception as e:
            self.sdk.logger_error(f'列出账号失败: {e}')
        return accounts

    def get_account_creds(self, idx: int) -> tuple:
        """读取指定账号凭据：(email, password)，idx=-1 表示回退 WebVPN 账号"""
        if int(idx) == -1:
            return self.get_mail_creds()
        try:
            cfg = self.api.cfg(
                os.path.join(self.api.CFG_DIR, f'account_{idx}.toml'))
            name = str(cfg.get('setting', 'name', '') or '').strip()
            password = base64.b64decode(
                str(cfg.get('setting', 'password', '') or '').encode('utf-8')
            ).decode('utf-8')
            email = name if '@' in name else f'{name}@{DEFAULT_SUFFIX}'
            return email, password
        except Exception as e:
            self.sdk.logger_error(f'读取账号 {idx} 凭据失败: {e}')
            return '', ''

    def get_mail_creds(self) -> tuple:
        """返回 (account, password)：校园网账号即邮箱账号，密码相同"""
        acc = self.get_current_account()
        name = (acc.get('name') or self.api.wifi.name or '').strip()
        password = acc.get('pwd') or ''
        if '@' in name:
            account = name
        elif name:
            account = f'{name}@{DEFAULT_SUFFIX}'
        else:
            account = ''
        return account, password

    def get_email_address(self) -> str:
        return self.get_mail_creds()[0]

    def make_client(self) -> MailClient:
        account, password = self.get_mail_creds()
        return MailClient(account, password)

    def make_client_with(self, account: str, password: str) -> MailClient:
        """用指定凭据创建邮件客户端（发信选账号用）"""
        return MailClient(account, password)

    def set_unread(self, n: int):
        n = max(int(n), 0)
        if n == self._unread:
            return
        self._unread = n
        parent = getattr(self.api, 'parent', None)
        fn = getattr(parent, '_refresh_dynamic_menus', None)
        if callable(fn):
            try:
                fn(force=True)
            except Exception:
                pass

    # ── 后台任务 ──

    def _run_bg(self, fn, name: str, callback):
        run_bg(fn, name, callback, log_level=None)

    # ── 定时检查新邮件 ──

    def _poll_tick(self):
        if self._polling:
            return
        account, password = self.get_mail_creds()
        if not account:
            return
        self._polling = True

        # 账号切换时重置轮询水位与去重集合，防止跨账号误报或漏报
        if _get_last_account() != account.lower():
            _reset_poll_state(account)
        wm = _get_last_dt()

        def job():
            client = MailClient(account, password)
            unseen = client.count_unseen()
            if wm:
                new_items = client.fetch_new_headers(wm, limit=8)
                return {'unseen': unseen, 'new': new_items, 'baseline': None}
            latest = client.fetch_new_headers('1970-01-01T00:00:00Z', limit=8)
            return {'unseen': unseen, 'new': [],
                    'baseline': (latest[0]['iso'] if latest else ''),
                    'baseline_items': latest}

        def done(result):
            self._polling = False
            if isinstance(result, Exception):
                self.sdk.logger_error(f'自动检查新邮件失败: {result}')
                return
            self.set_unread(result.get('unseen') or 0)
            baseline = result.get('baseline')
            if baseline is not None:
                for it in (result.get('baseline_items') or []):
                    _register_notified(_item_keys(it))
                if baseline:
                    _set_last_dt(self._newest_iso(baseline, result))
                return
            new_items = result.get('new') or []
            if not new_items:
                return
            fresh = _filter_fresh(new_items)
            _set_last_dt(self._newest_iso(None, {'new': new_items}))
            for it in new_items:
                _register_notified(_item_keys(it))
            if fresh:
                self._show_notify(fresh)

        self._run_bg(job, 'mail_poll', done)

    @staticmethod
    def _newest_iso(baseline_iso, result) -> str:
        items = (result or {}).get('new') or []
        if items:
            return _iso_utc(items[0].get('iso') or '')
        return _iso_utc(baseline_iso or datetime.now(timezone.utc).isoformat())

    def _show_notify(self, new_items: list):
        """新邮件 → 自绘置顶通知（点击直达收件箱）"""
        log_entries = []
        for it in new_items[:8]:
            uid = str(it.get('uid') or '')
            label = it.get('subject') or '(无主题)'
            sub = f"{it.get('from', '')}  {it.get('date', '')}"
            log_entries.append({
                'time': time.strftime('%Y-%m-%d %H:%M:%S'),
                'title': label,
                'sub': sub,
                'uid': uid,
            })
        _append_notify_log(log_entries)

        if len(new_items) == 1:
            it = new_items[0]
            uid = str(it.get('uid') or '')
            title = '新邮件'
            body = (f"{(it.get('subject') or '')[:60]}\n"
                    f"来自 {it.get('from', '')}")
            on_click = lambda u=uid: self.show_inbox(open_uid=u)
        else:
            title = f'{len(new_items)} 封新邮件'
            lines = [f"· {(i.get('subject') or '')[:40]}" for i in new_items[:3]]
            body = '\n'.join(lines)
            if len(new_items) > 3:
                body += f'\n… 等共 {len(new_items)} 封'
            on_click = lambda: self.show_inbox()
        try:
            self.notifier.notify(title, body, on_click=on_click)
        except Exception as e:
            self.sdk.logger_error(f'新邮件通知失败: {e}')

    # ── 菜单动作 ──

    def show_inbox(self, *args, open_uid=None):
        try:
            existing = self._inbox_dlg
            if existing is not None:
                try:
                    if not existing._closed and existing.isVisible():
                        existing.focus_and_open(open_uid=open_uid)
                        return
                except RuntimeError:
                    self._inbox_dlg = None
            dlg = InboxDialog(self, open_uid=open_uid)
            self._inbox_dlg = dlg
            weak_self = weakref.ref(self)

            def _clear_ref(*_a, d=dlg, ws=weak_self):
                inst = ws()
                if inst is not None and inst._inbox_dlg is d:
                    inst._inbox_dlg = None

            dlg.finished.connect(_clear_ref)
            dlg.destroyed.connect(_clear_ref)
            # 使用非模态 show()，避免嵌套 exec() 事件循环阻塞悬浮球/托盘/通知，
            # 也彻底避免菜单项或通知弹窗回调仍在 C++ 栈帧时因菜单重建触发悬垂对象闪退
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as e:
            self.sdk.logger_error(f'打开收件箱失败: {e}')

    def show_compose(self, *args, to: str = '', subject: str = '',
                     body: str = '', cc: str = '', parent=None):
        try:
            dlg = ComposeDialog(self, to=to, subject=subject, body=body,
                                cc=cc, parent=parent)
            if not hasattr(self, '_compose_dlgs'):
                self._compose_dlgs = []
            self._compose_dlgs.append(dlg)
            weak_self = weakref.ref(self)

            def _remove_ref(*_a, d=dlg, ws=weak_self):
                inst = ws()
                if inst is not None and d in inst._compose_dlgs:
                    inst._compose_dlgs.remove(d)

            dlg.finished.connect(_remove_ref)
            dlg.destroyed.connect(_remove_ref)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as e:
            self.sdk.logger_error(f'打开写邮件失败: {e}')

    def open_webmail(self, *args):
        try:
            webbrowser.open(WEBMAIL_URL)
        except Exception as e:
            self.sdk.logger_error(f'打开网页版邮箱失败: {e}')
