"""汕大服务号插件 — 全原生 Fluent 界面操作（一卡通、流量包、WebVPN 业务、无线 MAC 绑定）。"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
import datetime
import hashlib
import html as _html
import re
import sys
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import pluggy
import requests
import urllib3
from bs4 import BeautifulSoup

from PySide6.QtCore import QDate, Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CalendarPicker,
    CaptionLabel,
    CardWidget,
    ComboBox,
    FluentIcon as FIF,
    HorizontalSeparator,
    IndeterminateProgressBar,
    LineEdit,
    PasswordLineEdit,
    PrimaryPushButton,
    PushButton,
    RadioButton,
    SegmentedWidget,
    StrongBodyLabel,
    SubtitleLabel,
    SwitchButton,
    TableWidget,
    isDarkTheme,
)

from plugin_sdk import PluginMenu, PluginSDK, install_row_hover
from src.touda import run_bg
from ui.components.frameless_dialog import FramelessDialog, _theme_colors, show_toast
from ui.components.settings_cards import StatusPill, ThemedCardWidget, theme_palette
from ui.theme import set_themed_label_style

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _norm_timeout(timeout, *, connect_cap: float = 5.0) -> tuple[float, float]:
    """将单值 timeout 规范为 (connect_timeout, read_timeout)，避免断网/黑洞下双倍等待。"""
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return (float(timeout[0]), float(timeout[1]))
    val = float(timeout)
    return (min(val, connect_cap), val)

from . import PLUGIN_AUTHOR, PLUGIN_NAME, PLUGIN_PATH, PLUGIN_VERSION
from .table_utils import configure_table_columns

WECHAT_BASE = 'http://wechat.stu.edu.cn'
MAC_BASE = 'http://202.192.149.48'
_WECHAT_UA = (
    'Mozilla/5.0 (Linux; Android 14; ALP-AN00 Build/HONORALP-AN00T; wv) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/138.0.7204.180 '
    'Mobile Safari/537.36 XWEB/1380267 MMWEBID/20250804 MMWEBID/6729 '
    'MicroMessenger/8.0.63.2920(0x28003F3C) WeChat/arm64 Weixin NetType/WIFI '
    'Language/zh_CN ABI/arm64'
)


class WechatServiceError(Exception):
    """汕大服务号服务端或登录态异常"""


# =========================================================================
# 纯解析与工具函数（无网络依赖，便于单元测试）
# =========================================================================


def encode_openid(name: str) -> str:
    """将用户名编码为 URL-safe Base64（去除等号）作为服务号 openid。"""
    raw = str(name or '').strip()
    if not raw:
        return ''
    return base64.urlsafe_b64encode(raw.encode('utf-8')).decode('utf-8').rstrip('=')


def extract_aspnet_fields(html_text: str) -> dict[str, str]:
    """提取 ASP.NET 表单内的全部隐藏域（__VIEWSTATE / __EVENTVALIDATION 等）。"""
    soup = BeautifulSoup(html_text or '', 'lxml')
    form = soup.find('form') or soup
    fields: dict[str, str] = {}
    for inp in form.find_all('input', attrs={'type': 'hidden'}):
        name = inp.get('name')
        if name:
            fields[str(name)] = str(inp.get('value') or '')
    return fields


def parse_html_result_text(html_text: str) -> str:
    """从服务号返回的 HTML 页面中提取干净的可读结果文本。"""
    soup = BeautifulSoup(html_text or '', 'lxml')
    for tag in soup.find_all(['script', 'style', 'input', 'button']):
        tag.decompose()
    container = soup.find(id='page') or soup.body or soup
    lines = [
        re.sub(r'\s+', ' ', ln).strip()
        for ln in container.get_text('\n').splitlines()
    ]
    cleaned = [ln for ln in lines if ln and not set(ln) <= {'=', '-', '_'}]
    return '\n'.join(cleaned).strip()


def parse_smartcard_balance(html_text: str) -> dict:
    """解析一卡通余额页 HTML。"""
    raw = parse_html_result_text(html_text)
    holder_m = re.search(r'尊敬的\s*([^:：\s<]+)', raw)
    bal_m = re.search(r'余额是\s*([+-]?\d+(?:\.\d+)?)\s*元', raw)
    pend_m = re.search(r'过渡金额\s*([+-]?\d+(?:\.\d+)?)\s*元', raw)
    return {
        'holder': holder_m.group(1).strip() if holder_m else '',
        'balance': float(bal_m.group(1)) if bal_m else None,
        'pending': float(pend_m.group(1)) if pend_m else None,
        'raw_text': raw,
    }


def _normalize_cn_datetime(raw: str) -> str:
    s = re.sub(r'\s+', ' ', str(raw or '')).strip()
    m = re.search(
        r'(\d{4})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2})时(\d{1,2})分[:：]?(\d{1,2})秒',
        s,
    )
    if m:
        y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
        return f'{y:04d}-{mo:02d}-{d:02d} {hh:02d}:{mm:02d}:{ss:02d}'
    return s


def parse_smartcard_transactions(html_text: str) -> dict:
    """解析一卡通交易记录结果页 HTML。"""
    raw = parse_html_result_text(html_text)
    flat = re.sub(r'[\r\n\t]+', ' ', raw)
    chunks = re.split(r'(?=时间\s*[:：])', flat)

    records: list[dict] = []
    total_expense = 0.0
    total_income = 0.0

    for chunk in chunks:
        seg = chunk.strip()
        if not seg.startswith(('时间:', '时间：')):
            continue
        t_m = re.search(r'时间\s*[:：]\s*(.*?)(?=\s+金额\s*[:：]|$)', seg)
        a_m = re.search(r'金额\s*[:：]\s*([+-]?\d+(?:\.\d+)?)\s*元?', seg)
        ty_m = re.search(r'类型\s*[:：]\s*(.*?)(?=\s+交易名称\s*[:：]|\s+备注\s*[:：]|$)', seg)
        nm_m = re.search(r'交易名称\s*[:：]\s*(.*?)(?=\s+备注\s*[:：]|$)', seg)
        rm_m = re.search(r'备注\s*[:：]\s*(.*)$', seg)

        amt = float(a_m.group(1)) if a_m else 0.0
        if amt < 0:
            total_expense += abs(amt)
        elif amt > 0:
            total_income += amt

        amt_text = f'+{amt:.2f}' if amt > 0 else f'{amt:.2f}'
        records.append({
            'time': _normalize_cn_datetime(t_m.group(1) if t_m else ''),
            'amount': amt,
            'amount_text': amt_text,
            'tx_type': re.sub(r'\s+', ' ', ty_m.group(1)).strip() if ty_m else '',
            'merchant': re.sub(r'\s+', ' ', nm_m.group(1)).strip() if nm_m else '',
            'remark': re.sub(r'\s+', ' ', rm_m.group(1)).strip() if rm_m else '',
        })

    return {
        'records': records,
        'count': len(records),
        'total_expense': round(total_expense, 2),
        'total_income': round(total_income, 2),
        'raw_text': raw,
    }


def parse_llb_page(html_text: str) -> dict:
    """解析流量包购买页（list_llb）余额与动态套餐选项。"""
    soup = BeautifulSoup(html_text or '', 'lxml')
    bal_info = parse_smartcard_balance(html_text)
    packages: list[dict] = []
    for inp in soup.find_all('input', attrs={'name': 'llb_type'}):
        val = str(inp.get('value') or '').strip()
        if not val:
            continue
        parent_lbl = inp.find_parent('label')
        if parent_lbl is not None:
            label_text = re.sub(r'\s+', ' ', parent_lbl.get_text(' ', strip=True)).strip()
        else:
            label_text = str(inp.next_sibling or val).strip()
        packages.append({'value': val, 'label': label_text or val})
    return {
        'holder': bal_info['holder'],
        'balance': bal_info['balance'],
        'pending': bal_info['pending'],
        'packages': packages,
        'raw_text': bal_info['raw_text'],
    }


def parse_vpn_expiry_date(expiry: str) -> Optional[datetime.date]:
    """将 WebVPN 有效期文本（如 2027年11月01日 / 2027-11-01）解析为 date；无法解析返回 None。"""
    s = str(expiry or '').strip()
    if not s:
        return None
    m = re.search(r'(\d{4})\s*[年\-/\.]\s*(\d{1,2})\s*[月\-/\.]\s*(\d{1,2})', s)
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def classify_vpn_status(
    data: Optional[dict], *, today: Optional[datetime.date] = None
) -> tuple[Optional[bool], bool]:
    """判定 WebVPN 服务激活状态，返回 (activated, expired)。

    activated:
      - True: 已开通/已激活且未过期
      - False: 明确未开通/未激活或已过期
      - None: 无法从文本明确判定
    """
    if not isinstance(data, dict):
        return None, False
    status_text = str(data.get('status_text') or '').strip()
    expiry = str(data.get('expiry') or '').strip()

    unactivated_markers = (
        '未申请', '尚未申请', '未开通', '尚未开通',
        '未激活', '尚未激活', '没有申请', '没有开通',
    )
    if not expiry and any(tok in status_text for tok in unactivated_markers):
        return False, False

    if '已过期' in status_text or '已失效' in status_text:
        return False, True

    if expiry:
        dt = parse_vpn_expiry_date(expiry)
        if dt is not None:
            ref_today = today if isinstance(today, datetime.date) else datetime.date.today()
            if dt < ref_today:
                return False, True
            return True, False
        return True, False

    activated_markers = ('已申请', '已开通', '已激活', '开通成功', '延期成功')
    if any(tok in status_text for tok in activated_markers):
        return True, False

    return None, False


def parse_vpn_status_page(html_text: str) -> dict:
    """解析 apply_vpn.aspx / vpn_unbind.aspx 状态与表单控件。"""
    soup = BeautifulSoup(html_text or '', 'lxml')
    labels: list[str] = []
    for lid in ('Label1', 'Label2', 'Label3'):
        el = soup.find(id=lid)
        if el is not None:
            txt = re.sub(r'\s+', ' ', el.get_text(' ', strip=True)).strip()
            if txt:
                labels.append(txt)

    status_text = labels[0] if labels else parse_html_result_text(html_text)
    hints = labels[1:] if len(labels) > 1 else []

    exp_m = re.search(r'有效期至\s*[：:]\s*([^\s。，,<]+)', status_text)
    expiry = exp_m.group(1).strip() if exp_m else ''
    activated, expired = classify_vpn_status({'status_text': status_text, 'expiry': expiry})

    btn = soup.find('input', attrs={'type': 'submit'})
    btn_name = str(btn.get('name') or '') if btn is not None else ''
    btn_val = str(btn.get('value') or '') if btn is not None else ''

    return {
        'status_text': status_text,
        'expiry': expiry,
        'activated': activated,
        'expired': expired,
        'hints': hints,
        'button_name': btn_name,
        'button_value': btn_val,
        'hidden_fields': extract_aspnet_fields(html_text),
        'raw_text': '\n'.join(labels) if labels else parse_html_result_text(html_text),
    }


def normalize_mac(raw: str) -> Optional[str]:
    """将常见 MAC 格式规范化为小写 aa:bb:cc:dd:ee:ff；非法输入返回 None。"""
    s = str(raw or '').strip()
    if not s:
        return None
    hex_only = re.sub(r'[:\-\.\s]', '', s)
    if not re.fullmatch(r'[0-9a-fA-F]{12}', hex_only):
        return None
    low = hex_only.lower()
    return ':'.join(low[i:i + 2] for i in range(0, 12, 2))


def strip_notice_html(raw: str) -> str:
    """将 MAC 公告栏 HTML 转为干净纯文本。"""
    s = str(raw or '')
    s = re.sub(r'(?i)<br\s*/?>', '\n', s)
    s = re.sub(r'<[^>]+>', '', s)
    s = _html.unescape(s)
    lines = [re.sub(r'[ \t\xa0]+', ' ', ln).strip() for ln in s.splitlines()]
    return '\n'.join(ln for ln in lines if ln).strip()


def format_epoch_ms(val) -> str:
    """将毫秒时间戳格式化为 YYYY-MM-DD HH:MM:SS。"""
    try:
        ms = int(val)
        if ms <= 0:
            return ''
        dt = datetime.datetime.fromtimestamp(ms / 1000.0)
        return dt.strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return ''


def list_local_mac_addresses() -> list[tuple[str, str]]:
    """读取本机 Windows 物理网卡 MAC 地址列表 [(显示名, aa:bb:cc:dd:ee:ff), ...]。"""
    if sys.platform != 'win32':
        return []
    try:
        from src.traffic_monitor import _MIB_IF_ROW2, _TABLE2_ROW_OFFSET, _get_iphlpapi, _is_virtual_name

        dll = _get_iphlpapi()
        p_table = ctypes.c_void_p()
        if dll.GetIfTable2(ctypes.byref(p_table)) != 0 or not p_table.value:
            return []
        try:
            num = ctypes.c_ulong.from_address(p_table.value).value
            if num <= 0:
                return []
            raw_rows = (_MIB_IF_ROW2 * num).from_address(p_table.value + _TABLE2_ROW_OFFSET)
            seen: set[str] = set()
            result: list[tuple[str, str]] = []
            for r in raw_rows:
                flags = int(r.InterfaceAndOperStatusFlags)
                is_hw = bool(flags & 0x01)
                is_filter = bool(flags & 0x02)
                if not is_hw or is_filter:
                    continue
                if int(r.Type) in (24, 131):
                    continue
                if int(r.PhysicalAddressLength) != 6:
                    continue
                alias = str(r.Alias or '').strip()
                desc = str(r.Description or '').strip()
                if _is_virtual_name(alias, desc):
                    continue
                mac_bytes = bytes(r.PhysicalAddress[:6])
                if mac_bytes == b'\x00' * 6:
                    continue
                mac_str = ':'.join(f'{b:02x}' for b in mac_bytes)
                if mac_str in seen:
                    continue
                seen.add(mac_str)
                label = alias or desc or '网卡'
                result.append((f'{label} ({mac_str})', mac_str))
            return result
        finally:
            dll.FreeMibTable(p_table)
    except Exception:
        return []


# =========================================================================
# HTTP 服务客户端（线程安全，适配校内直连与校外 WebVPN 代理）
# =========================================================================


class WechatServiceClient:
    """汕大服务号后端客户端（一卡通 / 流量包 / WebVPN / 无线 MAC & 宿舍 Wi-Fi）。"""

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
        self.session.headers.update({'User-Agent': _WECHAT_UA})
        self._mac_auth: dict = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}

    @contextmanager
    def _request_guard(self):
        with self._lock:
            with self._state_lock:
                pending = self._reset_pending
                start_epoch = self._session_epoch
                self._reset_pending = False
            if pending:
                try:
                    self.session.cookies.clear()
                except Exception:
                    pass
                self._mac_auth = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}
            try:
                yield start_epoch
            finally:
                with self._state_lock:
                    stale = (self._session_epoch != start_epoch)
                    reset_pending = self._reset_pending
                    close_pending = self._close_pending
                    self._reset_pending = False
                    self._close_pending = False
                if stale or reset_pending:
                    try:
                        self.session.cookies.clear()
                    except Exception:
                        pass
                    self._mac_auth = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}
                if close_pending:
                    try:
                        self.session.close()
                    except Exception:
                        pass

    def close(self):
        """非阻塞关闭会话：若后台请求正持有 _lock，则在请求结束时自动收尾。"""
        with self._state_lock:
            self._session_epoch += 1
            self._close_pending = True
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
        """切换账号时非阻塞清空服务号会话 Cookie 与无线 MAC 鉴权缓存。"""
        with self._state_lock:
            self._session_epoch += 1
            self._reset_pending = True
        self._mac_auth = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}
        if self._lock.acquire(blocking=False):
            try:
                try:
                    self.session.cookies.clear()
                except Exception:
                    pass
                self._mac_auth = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}
                with self._state_lock:
                    self._reset_pending = False
            finally:
                self._lock.release()

    @staticmethod
    def _is_webvpn_unauth_proxy_response(resp) -> bool:
        """判断响应是否为本地 WebVPN 代理因未配置/失效 TWFID 返回的 503 提示页。"""
        if getattr(resp, 'status_code', None) != 503:
            return False
        text = str(getattr(resp, 'text', '') or '')
        return any(tok in text for tok in ('TWFID', 'WebVPN', 'STU WebVPN'))

    def _request_proxies(self) -> Optional[dict]:
        """校外代理模式下仅在代理已登录有效 TWFID 且非直连模式时走本地代理；未登录系统代理时显式直连绕过。"""
        api = self.api
        if api is None:
            return None
        try:
            pst = api.get_proxy_status() if callable(getattr(api, 'get_proxy_status', None)) else None
            if (
                pst is not None
                and not pst.tun_running
                and pst.system_proxy_active
                and not pst.twfid_valid
            ):
                return {'http': None, 'https': None}
            env = api.get_network_env() if callable(getattr(api, 'get_network_env', None)) else {}
            if not env.get('in_proxy_mode'):
                return None
            if pst is None or pst.tun_running:
                return None
            if (
                pst.twfid_valid
                and pst.mode in ('campus', 'all')
                and (pst.proxy_running or pst.is_effective)
                and pst.proxy_addr
            ):
                addr = pst.proxy_addr
                if not addr.startswith(('http://', 'https://')):
                    addr = f'http://{addr}'
                return {'http': addr, 'https': addr}
        except Exception:
            pass
        return None

    def _req(self, method: str, url: str, *, timeout: float | tuple[float, float] = 12.0, **kwargs):
        norm_timeout = _norm_timeout(timeout, connect_cap=5.0)
        caller_set_proxies = 'proxies' in kwargs
        px = None
        if not caller_set_proxies:
            px = self._request_proxies()
            if px is not None:
                kwargs['proxies'] = px
        resp = self.session.request(method, url, timeout=norm_timeout, **kwargs)
        if (
            not caller_set_proxies
            and px != {'http': None, 'https': None}
            and self._is_webvpn_unauth_proxy_response(resp)
        ):
            retry_kwargs = dict(kwargs)
            retry_kwargs['proxies'] = {'http': None, 'https': None}
            resp = self.session.request(method, url, timeout=norm_timeout, **retry_kwargs)
        return resp

    @staticmethod
    def _check_bound_response(resp):
        final_url = str(getattr(resp, 'url', '') or '')
        if 'open.weixin.qq.com' in final_url or 'oauth_openid_ldap' in final_url:
            raise WechatServiceError('账号尚未绑定汕大服务号或登录态已失效，请先绑定账号。')
        if WechatServiceClient._is_webvpn_unauth_proxy_response(resp):
            raise WechatServiceError('WebVPN 代理尚未登录，无法访问汕大服务号。请先完成 WebVPN 登录或暂时关闭系统代理/TUN 后重试。')
        if resp.status_code != 200:
            raise WechatServiceError(f'服务号返回异常状态码 HTTP {resp.status_code}')
        text = resp.text or ''
        if 'error.aspx' in final_url.lower() and '账号错误' in text:
            raise WechatServiceError('服务号会话已过期或账号未绑定，请重新绑定或刷新重试。')

    # ── 账号绑定与登录态 ──

    def _check_login_locked(self, openid: str) -> bool:
        r = self._req(
            'GET',
            f'{WECHAT_BASE}/wechat/login/login?source_type=dorm_information&openid={openid}',
            timeout=5,
        )
        if r.status_code != 200:
            if self._is_webvpn_unauth_proxy_response(r):
                raise WechatServiceError('WebVPN 代理尚未登录，无法访问汕大服务号。请先完成 WebVPN 登录或暂时关闭系统代理/TUN 后重试。')
            raise WechatServiceError(f'检测汕大服务号绑定状态失败 (HTTP {r.status_code})')
        return '登录' not in (r.text or '')

    def _bind_account_locked(self, name: str, pwd: str, openid: str) -> tuple[bool, str]:
        r = self._req(
            'POST',
            f'{WECHAT_BASE}/wechat/login/login_verify',
            data={
                'ldap_account': name,
                'ldap_password': pwd,
                'btn_ok': '登录',
                'source_type': 'dorm_information',
                'openid': openid,
            },
            timeout=8,
        )
        if r.status_code != 200:
            if self._is_webvpn_unauth_proxy_response(r):
                return False, 'WebVPN 代理尚未登录，无法访问汕大服务号。请先完成 WebVPN 登录或暂时关闭系统代理/TUN 后重试。'
            return False, f'访问汕大服务号失败 (HTTP {r.status_code})'
        ok = '成功' in (r.text or '')
        if ok:
            self._mac_auth = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}
            return True, '绑定成功'
        return False, '绑定失败，请检查账号或密码'

    def check_login(self, name: str) -> bool:
        openid = encode_openid(name)
        if not openid:
            return False
        with self._request_guard():
            return self._check_login_locked(openid)

    def bind_account(self, name: str, pwd: str) -> tuple[bool, str]:
        clean_name = str(name or '').strip()
        openid = encode_openid(clean_name)
        if not openid or not pwd:
            return False, '请先配置校园网或 WebVPN 账号与密码'
        with self._request_guard():
            return self._bind_account_locked(clean_name, pwd, openid)

    def ensure_bound(self, name: str, pwd: str, *, force_bind: bool = False) -> tuple[bool, str]:
        """自动检测并完成汕大服务号绑定（已绑定时跳过，未绑定时自动提交绑定）。"""
        clean_name = str(name or '').strip()
        openid = encode_openid(clean_name)
        if not openid:
            return False, '请先配置校园网或 WebVPN 账号'
        with self._request_guard():
            if not force_bind and self._check_login_locked(openid):
                return True, '已绑定'
            if not pwd:
                return False, '请先配置校园网或 WebVPN 账号密码以自动绑定汕大服务号'
            ok, msg = self._bind_account_locked(clean_name, pwd, openid)
            return ok, ('已自动绑定汕大服务号' if ok else msg)

    def unbind_account(self, name: str) -> tuple[bool, str]:
        openid = encode_openid(name)
        if not openid:
            return False, '当前账号为空'
        url = f'{WECHAT_BASE}/wechat/ldap_openid_ok.aspx?openid={openid}'
        with self._request_guard():
            r = self._req('GET', url, timeout=8)
            if r.status_code != 200:
                return False, f'获取解绑页面失败 (HTTP {r.status_code})'
            fields = extract_aspnet_fields(r.text)
            if '__VIEWSTATE' not in fields or '__EVENTVALIDATION' not in fields:
                return False, '未找到解绑表单参数（可能尚未绑定）'
            payload = dict(fields)
            payload['Btn_cancel_bind'] = ''
            r2 = self._req('POST', url, data=payload, timeout=8)
            ok = r2.status_code == 200 and ('取消绑定成功' in (r2.text or ''))
            if ok:
                self._mac_auth = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}
                return True, '取消绑定成功'
            return False, '解绑失败'

    # ── 一卡通业务 ──

    def _bootstrap_smartcard_locked(self, openid: str):
        r = self._req('GET', f'{WECHAT_BASE}/wechat/smartcard/index?openid={openid}', timeout=10)
        self._check_bound_response(r)

    def fetch_smartcard_balance(self, openid: str) -> dict:
        with self._request_guard():
            self._bootstrap_smartcard_locked(openid)
            r = self._req('GET', f'{WECHAT_BASE}/wechat/smartcard/Smartcard_cardbalance', timeout=10)
            self._check_bound_response(r)
            return parse_smartcard_balance(r.text)

    def fetch_smartcard_transactions(
        self, openid: str, start_date: datetime.date, end_date: datetime.date
    ) -> dict:
        with self._request_guard():
            self._bootstrap_smartcard_locked(openid)
            r = self._req(
                'GET',
                f'{WECHAT_BASE}/wechat/smartcard/smartcard_trans_detail_result',
                params={
                    'start_year': str(start_date.year),
                    'start_month': str(start_date.month),
                    'start_day': str(start_date.day),
                    'end_year': str(end_date.year),
                    'end_month': str(end_date.month),
                    'end_day': str(end_date.day),
                },
                timeout=15,
            )
            self._check_bound_response(r)
            return parse_smartcard_transactions(r.text)

    def report_smartcard_lost(self, openid: str, card_password: str) -> tuple[bool, str]:
        pwd = str(card_password or '').strip()
        if not pwd:
            return False, '请输入一卡通查询密码'
        with self._request_guard():
            self._bootstrap_smartcard_locked(openid)
            url = f'{WECHAT_BASE}/wechat/smartcard/Smartcard_lost'
            r_get = self._req('GET', url, timeout=10)
            self._check_bound_response(r_get)
            r_post = self._req(
                'POST',
                url,
                data={'smartcard_password': pwd},
                headers={'Referer': url},
                timeout=12,
            )
            self._check_bound_response(r_post)
            msg = parse_html_result_text(r_post.text)
            ok = ('成功' in msg) and ('失败' not in msg) and ('错误' not in msg)
            return ok, msg or ('挂失请求已提交' if ok else '挂失失败，请核对查询密码')

    # ── 流量包购买 ──

    def fetch_llb_packages(self, openid: str) -> dict:
        with self._request_guard():
            r = self._req('GET', f'{WECHAT_BASE}/wechat/llb/list_llb?openid={openid}', timeout=10)
            self._check_bound_response(r)
            return parse_llb_page(r.text)

    def buy_llb_package(self, openid: str, llb_type: str) -> tuple[bool, str]:
        val = str(llb_type or '').strip()
        if not val:
            return False, '请先选择要购买的流量包'
        list_url = f'{WECHAT_BASE}/wechat/llb/list_llb?openid={openid}'
        buy_url = f'{WECHAT_BASE}/wechat/llb/buy_llb'
        with self._request_guard():
            r_init = self._req('GET', list_url, timeout=10)
            self._check_bound_response(r_init)
            r_buy = self._req(
                'POST',
                buy_url,
                data={'llb_type': val},
                headers={'Referer': list_url},
                timeout=15,
            )
            self._check_bound_response(r_buy)
            msg = parse_html_result_text(r_buy.text)
            ok = ('成功' in msg) and ('失败' not in msg) and ('不足' not in msg) and ('错误' not in msg)
            return ok, msg or ('购买请求已提交' if ok else '购买失败')

    # ── WebVPN 业务 ──

    def _post_netms_button_locked(
        self, openid: str, btn_name: str, btn_val: str, *, allow_redirects: bool = True
    ):
        base = f'{WECHAT_BASE}/wechat/stu_netms_service/stu_netms.aspx?openid={openid}'
        r0 = self._req('GET', base, timeout=10)
        self._check_bound_response(r0)
        fields = extract_aspnet_fields(r0.text)
        if '__VIEWSTATE' not in fields:
            raise WechatServiceError('无法解析网络服务入口表单，请检查绑定状态。')
        payload = dict(fields)
        payload[btn_name] = btn_val
        r1 = self._req(
            'POST',
            base,
            data=payload,
            headers={'Referer': base},
            timeout=12,
            allow_redirects=allow_redirects,
        )
        if allow_redirects:
            self._check_bound_response(r1)
        return r1

    def fetch_vpn_status(self, openid: str) -> dict:
        with self._request_guard():
            r = self._post_netms_button_locked(
                openid, 'btn_vpn', '2.VPN业务【申请、延期、解绑手机号】'
            )
            return parse_vpn_status_page(r.text)

    def apply_or_extend_vpn(self, openid: str) -> tuple[bool, str, dict]:
        with self._request_guard():
            r_page = self._post_netms_button_locked(
                openid, 'btn_vpn', '2.VPN业务【申请、延期、解绑手机号】'
            )
            parsed = parse_vpn_status_page(r_page.text)
            fields = parsed['hidden_fields']
            btn_name = parsed['button_name'] or 'Button1'
            btn_val = parsed['button_value'] or '【开通、延长有效期、解绑手机号】'
            if '__VIEWSTATE' not in fields:
                return False, '未获取到有效的 WebVPN 申请表单参数', parsed

            payload = dict(fields)
            payload[btn_name] = btn_val
            post_url = f'{WECHAT_BASE}/wechat/stu_netms_service/apply_vpn.aspx?openid={openid}'
            r_res = self._req(
                'POST',
                post_url,
                data=payload,
                headers={'Referer': post_url},
                timeout=25,
            )
            self._check_bound_response(r_res)
            res_parsed = parse_vpn_status_page(r_res.text)
            msg = res_parsed['raw_text'] or parse_html_result_text(r_res.text)
            ok = ('失败' not in msg) and ('错误' not in msg)
            return ok, msg or '操作已提交', res_parsed

    def unbind_vpn_totp(self, openid: str) -> tuple[bool, str]:
        with self._request_guard():
            r_page = self._post_netms_button_locked(
                openid, 'btn_vpn_unbind', '3.VPN业务【VPN解绑动态口令】'
            )
            parsed = parse_vpn_status_page(r_page.text)
            fields = parsed['hidden_fields']
            btn_name = parsed['button_name'] or 'btn_vpn_unbind'
            btn_val = parsed['button_value'] or 'VPN解除绑定动态口令'
            if '__VIEWSTATE' not in fields:
                # 兜底直接 GET vpn_unbind.aspx
                r_fallback = self._req(
                    'GET',
                    f'{WECHAT_BASE}/wechat/stu_netms_service/vpn_unbind.aspx?openid={openid}',
                    timeout=10,
                )
                self._check_bound_response(r_fallback)
                parsed = parse_vpn_status_page(r_fallback.text)
                fields = parsed['hidden_fields']
                btn_name = parsed['button_name'] or 'btn_vpn_unbind'
                btn_val = parsed['button_value'] or 'VPN解除绑定动态口令'
            if '__VIEWSTATE' not in fields:
                return False, '未获取到解绑动态口令表单参数'

            payload = dict(fields)
            payload[btn_name] = btn_val
            post_url = f'{WECHAT_BASE}/wechat/stu_netms_service/vpn_unbind.aspx?openid={openid}'
            r_res = self._req(
                'POST',
                post_url,
                data=payload,
                headers={'Referer': post_url},
                timeout=35,
            )
            self._check_bound_response(r_res)
            res_parsed = parse_vpn_status_page(r_res.text)
            msg = res_parsed['raw_text'] or parse_html_result_text(r_res.text)
            ok = ('失败' not in msg) and ('错误' not in msg)
            return ok, msg or '已提交动态口令解绑请求'

    # ── 无线 MAC 地址绑定 & 宿舍 Wi-Fi（202.192.149.48） ──

    def _ensure_mac_auth_locked(self, openid: str, force: bool = False) -> dict:
        if (
            not force
            and self._mac_auth.get('openid') == openid
            and self._mac_auth.get('authorization')
            and self._mac_auth.get('username')
        ):
            return self._mac_auth

        r_redir = self._post_netms_button_locked(
            openid, 'btn_high_building_wireless', '4.无线mac地址绑定', allow_redirects=False
        )
        loc = r_redir.headers.get('Location', '')
        if not loc:
            self._check_bound_response(r_redir)
            raise WechatServiceError('未获取到无线 MAC 管理系统跳转地址。')
        m = re.search(r'username=([^&]+)', loc)
        if not m:
            raise WechatServiceError('无线 MAC 管理系统认证参数缺失。')
        username_des = m.group(1)

        r_chk = self._req(
            'GET',
            f'{MAC_BASE}/ldap/ischeckin',
            params={'username': username_des},
            timeout=12,
        )
        if r_chk.status_code != 200:
            raise WechatServiceError(f'无线 MAC 认证失败 (HTTP {r_chk.status_code})')
        data = r_chk.json()
        auth_token = str(data.get('authorization') or '')
        username = str(data.get('username') or '')
        if not auth_token or not username:
            raise WechatServiceError(str(data.get('message') or '无线 MAC 系统鉴权失败'))
        self._mac_auth = {
            'openid': openid,
            'username': username,
            'checkin': bool(data.get('checkin', False)),
            'authorization': auth_token,
        }
        return self._mac_auth

    def _mac_api_get_locked(self, openid: str, path: str, params: Optional[dict] = None) -> dict:
        auth = self._ensure_mac_auth_locked(openid, force=False)
        for attempt in range(2):
            headers = {'authorization': auth['authorization']}
            r = self._req('GET', f'{MAC_BASE}/api/v1{path}', params=params or {}, headers=headers, timeout=12)
            if r.status_code != 200:
                raise WechatServiceError(f'MAC 接口请求失败 (HTTP {r.status_code})')
            data = r.json()
            if str(data.get('code')) == '40001' and attempt == 0:
                auth = self._ensure_mac_auth_locked(openid, force=True)
                continue
            return data
        raise WechatServiceError('无线 MAC 鉴权已过期，请刷新重试')

    def fetch_mac_data(self, openid: str, force_reauth: bool = False) -> dict:
        with self._request_guard():
            auth = self._ensure_mac_auth_locked(openid, force=force_reauth)
            notice_text = ''
            try:
                nr = self._mac_api_get_locked(openid, '/notice')
                notice_text = strip_notice_html(nr.get('result', ''))
            except Exception:
                notice_text = ''
            mr = self._mac_api_get_locked(openid, '/macinfo', {'username': auth['username']})
            items = mr.get('data') if isinstance(mr.get('data'), list) else []
            return {
                'username': auth['username'],
                'checkin': bool(auth.get('checkin', False)),
                'notice': notice_text,
                'items': items,
            }

    def add_mac(self, openid: str, mac: str, remark: str = '') -> tuple[bool, str]:
        norm = normalize_mac(mac)
        if not norm:
            return False, 'MAC 地址格式不正确，请输入如 aa:bb:cc:dd:ee:ff'
        with self._request_guard():
            auth = self._ensure_mac_auth_locked(openid, force=False)
            res = self._mac_api_get_locked(
                openid,
                '/addMac',
                {
                    'username': auth['username'],
                    'mac': norm,
                    'remark': str(remark or '').strip(),
                    'expireTime': 365,
                    'college': 'STU',
                },
            )
            ok = bool(res.get('result'))
            msg = str(res.get('message') or ('新增成功' if ok else '新增失败'))
            return ok, msg

    def delete_mac(self, openid: str, item: dict) -> tuple[bool, str]:
        with self._request_guard():
            auth = self._ensure_mac_auth_locked(openid, force=False)
            params = {
                'mac': str(item.get('mac') or ''),
                'username': str(item.get('username') or auth['username']),
            }
            if item.get('id') is not None:
                params['id'] = item['id']
            res = self._mac_api_get_locked(openid, '/deleteMac', params)
            ok = bool(res.get('result'))
            msg = str(res.get('message') or ('删除成功' if ok else '删除失败'))
            return ok, msg

    def fetch_dorm_wifi(self, openid: str) -> dict:
        with self._request_guard():
            auth = self._ensure_mac_auth_locked(openid, force=False)
            uname = auth['username']
            ap_res = self._mac_api_get_locked(openid, '/apinfo', {'username': uname})
            cli_res = self._mac_api_get_locked(openid, '/clientinfo', {'username': uname})
            ssid_res = self._mac_api_get_locked(openid, '/ssidinfo', {'username': uname})
            ap_list = ap_res.get('data') if isinstance(ap_res.get('data'), list) else []
            return {
                'ap': ap_list[0] if ap_list else {},
                'clients': cli_res.get('data') if isinstance(cli_res.get('data'), list) else [],
                'ssids': ssid_res.get('data') if isinstance(ssid_res.get('data'), list) else [],
            }

    def toggle_dorm_ssid(self, openid: str, ssid_item: dict) -> tuple[bool, str]:
        with self._request_guard():
            auth = self._ensure_mac_auth_locked(openid, force=False)
            params = {
                'id': ssid_item.get('id', 0),
                'ssid': ssid_item.get('ssid', ''),
                'username': ssid_item.get('username') or auth['username'],
            }
            res = self._mac_api_get_locked(openid, '/switchStatus', params)
            ok = bool(res.get('result'))
            return ok, str(res.get('message') or ('状态更新成功' if ok else '状态更新失败'))

    def update_dorm_ssid(self, openid: str, payload: dict) -> tuple[bool, str]:
        pwd = str(payload.get('pwd') or '')
        if len(pwd) < 8 or len(pwd) > 63:
            return False, '请输入 8~63 位的 Wi-Fi 密码'
        with self._request_guard():
            auth = self._ensure_mac_auth_locked(openid, force=False)
            params = {
                'id': payload.get('id', 0),
                'ssid': str(payload.get('ssid') or '').strip(),
                'pwd': pwd,
                'username': payload.get('username') or auth['username'],
                'profile': payload.get('profile', ''),
            }
            res = self._mac_api_get_locked(openid, '/updateSsid', params)
            ok = bool(res.get('result'))
            return ok, str(res.get('message') or ('修改成功' if ok else '修改失败'))


# =========================================================================
# 自动绑定辅助函数（兼容真实客户端与单测 Mock）
# =========================================================================


def is_unbound_service_error(err: Exception) -> bool:
    """判断异常是否为汕大服务号未绑定或会话过期错误。"""
    if not isinstance(err, WechatServiceError):
        return False
    msg = str(err)
    return any(tok in msg for tok in ('尚未绑定', '未绑定', '已失效', '已过期'))


def ensure_service_bound(
    client, name: str, pwd: str, *, force_bind: bool = False
) -> tuple[bool, str]:
    """使用给定客户端自动确保账号已完成汕大服务号绑定。"""
    clean_name = str(name or '').strip()
    if not clean_name:
        return False, '请先配置校园网或 WebVPN 账号'
    if client is None:
        return False, '服务号客户端未初始化'

    if hasattr(type(client), 'ensure_bound') or 'ensure_bound' in getattr(client, '__dict__', {}):
        try:
            res = client.ensure_bound(clean_name, pwd, force_bind=force_bind)
        except TypeError:
            res = client.ensure_bound(clean_name, pwd)
        if isinstance(res, tuple) and len(res) >= 2:
            return bool(res[0]), str(res[1] or '')
        return bool(res), ('已自动绑定汕大服务号' if res else '自动绑定失败')

    if not force_bind and bool(client.check_login(clean_name)):
        return True, '已绑定'
    if not pwd:
        return False, '请先配置校园网或 WebVPN 账号密码以自动绑定汕大服务号'
    res = client.bind_account(clean_name, pwd)
    if isinstance(res, tuple) and len(res) >= 2:
        return bool(res[0]), str(res[1] or '')
    return bool(res), ('已自动绑定汕大服务号' if res else '自动绑定失败')


def call_with_auto_bind(client, name: str, pwd: str, fn, *, ensure_first: bool = False):
    """执行需要服务号绑定态的操作；未绑定或会话过期时自动绑定并重试一次。"""
    clean_name = str(name or '').strip()
    openid = encode_openid(clean_name)
    if not openid:
        raise WechatServiceError('请先配置校园网或 WebVPN 账号')
    if ensure_first:
        ok, msg = ensure_service_bound(client, clean_name, pwd)
        if not ok:
            raise WechatServiceError(msg or '自动绑定汕大服务号失败')
    try:
        return fn(openid)
    except WechatServiceError as e:
        if is_unbound_service_error(e) and pwd:
            ok, msg = ensure_service_bound(client, clean_name, pwd, force_bind=True)
            if ok:
                return fn(openid)
            raise WechatServiceError(msg or str(e)) from e
        raise


# =========================================================================
# SDK（保留既有公共接口与单测兼容）
# =========================================================================


class SDK(PluginSDK):
    """继承公共 PluginSDK，增加插件特有方法"""

    def get_sub(self) -> dict:
        return {'username': self.api.wifi.name, 'pwd': self.api.wifi.password}

    def get_current_account(self) -> dict:
        """返回当前配置的账号（{'name':xxx,'pwd':xxx}），未配置校园网账号时自动回退 WebVPN 账号"""
        from src.network_mode import resolve_shared_stu_credentials

        name, password, _src = resolve_shared_stu_credentials(
            self.api.CFG_DIR,
            self.api.MAIN_CFG,
            wifi_obj=getattr(self.api, 'wifi', None),
            webvpn_obj=getattr(self.api, 'webvpn', None),
        )
        return {'name': name, 'pwd': password}


# =========================================================================
# Fluent 子弹窗：一卡通挂失 / 新增 MAC 绑定 / 宿舍 Wi-Fi 管理
# =========================================================================


class SmartcardLostDialog(FramelessDialog):
    """Fluent 风格一卡通挂失确认弹窗"""

    def __init__(self, client: WechatServiceClient, openid: str, logger=None, parent=None):
        super().__init__(parent, resizable=False)
        self._client = client
        self._openid = openid
        self._logger = logger
        self._busy = False
        self._disposed = False

        self.setWindowTitle('一卡通挂失')
        self._title_label.setText('一卡通挂失')
        _, _text, sec, _border = _theme_colors()

        body = QWidget(self._outer)
        body.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(12)

        warn_card = ThemedCardWidget(body)
        wl = QVBoxLayout(warn_card)
        wl.setContentsMargins(14, 10, 14, 10)
        wl.setSpacing(4)
        self._warn_title = StrongBodyLabel('高风险操作提示', warn_card)
        p = theme_palette()
        self._warn_title.setStyleSheet(f'color: {p["error_fg"]}; background: transparent;')
        self._warn_desc = CaptionLabel(
            '提交挂失后一卡通将立即冻结消费功能，请确认卡片确已遗失后再输入查询密码执行挂失。',
            warn_card,
        )
        self._warn_desc.setWordWrap(True)
        self._warn_desc.setStyleSheet(f'color: {sec}; background: transparent;')
        wl.addWidget(self._warn_title)
        wl.addWidget(self._warn_desc)
        lay.addWidget(warn_card)

        lbl = BodyLabel('一卡通查询密码', body)
        self.editPassword = PasswordLineEdit(body)
        self.editPassword.setPlaceholderText('请输入一卡通查询密码')
        lay.addWidget(lbl)
        lay.addWidget(self.editPassword)

        self.lblFeedback = CaptionLabel('', body)
        self.lblFeedback.setWordWrap(True)
        self.lblFeedback.setStyleSheet(f'color: {sec}; background: transparent;')
        lay.addWidget(self.lblFeedback)

        self.add_content(body, 1)

        self.btnCancel = PushButton(FIF.CANCEL, '取消', self._outer)
        self.btnCancel.clicked.connect(self.reject)
        self.btnSubmit = PrimaryPushButton(FIF.ACCEPT, '确认挂失', self._outer)
        self.btnSubmit.clicked.connect(self._on_submit)
        self.add_buttons(self.btnCancel, self.btnSubmit)
        self.fit_initial_size(440, 290, min_w=400, min_h=260, parent=parent)
        self.disable_auto_default()

    def closeEvent(self, event):
        self._disposed = True
        super().closeEvent(event)

    def _on_theme_changed(self):
        p = theme_palette()
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        if getattr(self, '_warn_title', None) is not None:
            set_themed_label_style(self._warn_title, str(p["error_fg"]))
        if getattr(self, '_warn_desc', None) is not None:
            set_themed_label_style(self._warn_desc, str(p["subtext"]))
        if getattr(self, 'lblFeedback', None) is not None:
            set_themed_label_style(self.lblFeedback, str(p["subtext"]))

    def _on_submit(self):
        if self._busy:
            return
        pwd = self.editPassword.text().strip()
        if not pwd:
            self.lblFeedback.setText('请输入一卡通查询密码')
            show_toast('warning', '提示', '请输入一卡通查询密码', parent=self, logger=self._logger)
            return
        if not FramelessDialog.show_confirm(
            '确认挂失一卡通',
            '挂失后卡片将立即冻结，确定要继续提交挂失申请吗？',
            self,
            ok_text='确认挂失',
            tone='danger',
        ):
            return
        self._busy = True
        self.btnSubmit.setEnabled(False)
        self.btnSubmit.setText('提交中…')

        def _done(res):
            self._busy = False
            if self._disposed:
                return
            try:
                self.btnSubmit.setEnabled(True)
                self.btnSubmit.setText('确认挂失')
                if isinstance(res, Exception):
                    self.lblFeedback.setText(str(res))
                    show_toast('error', '挂失失败', str(res), parent=self, logger=self._logger)
                    return
                ok, msg = res
                self.lblFeedback.setText(msg)
                if ok:
                    show_toast('success', '一卡通挂失', msg, parent=self, logger=self._logger)
                    self.accept()
                else:
                    show_toast('warning', '挂失未成功', msg, parent=self, logger=self._logger)
            except RuntimeError:
                pass

        run_bg(
            lambda: self._client.report_smartcard_lost(self._openid, pwd),
            '一卡通挂失',
            _done,
        )


class AddMacDialog(FramelessDialog):
    """Fluent 风格新增无线 MAC 绑定弹窗"""

    def __init__(self, client: WechatServiceClient, openid: str, logger=None, parent=None):
        super().__init__(parent, resizable=False)
        self._client = client
        self._openid = openid
        self._logger = logger
        self._busy = False
        self._disposed = False

        self.setWindowTitle('新增无线 MAC 绑定')
        self._title_label.setText('新增无线 MAC 绑定')
        _, _text, sec, _border = _theme_colors()

        body = QWidget(self._outer)
        body.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        lay.addWidget(BodyLabel('设备 MAC 地址', body))
        self.editMac = LineEdit(body)
        self.editMac.setPlaceholderText('例如 aa:bb:cc:dd:ee:ff（支持 - 或无分隔符自动转换）')
        self.editMac.textChanged.connect(self._on_mac_changed)
        lay.addWidget(self.editMac)

        self.lblMacHint = CaptionLabel('请输入 12 位十六进制 MAC 地址', body)
        self.lblMacHint.setStyleSheet(f'color: {sec}; background: transparent;')
        lay.addWidget(self.lblMacHint)

        # 本机物理网卡快速填入
        local_macs = list_local_mac_addresses()
        self.localMacRow = QWidget(body)
        self.localMacRow.setStyleSheet('background: transparent;')
        lrow = QHBoxLayout(self.localMacRow)
        lrow.setContentsMargins(0, 0, 0, 0)
        lrow.setSpacing(8)
        self.cmbLocalMac = ComboBox(self.localMacRow)
        for label, mac_val in local_macs:
            self.cmbLocalMac.addItem(label, userData=mac_val)
        self.btnFillLocal = PushButton(FIF.WIFI, '填入本机 MAC', self.localMacRow)
        self.btnFillLocal.clicked.connect(self._fill_local_mac)
        lrow.addWidget(self.cmbLocalMac, 1)
        lrow.addWidget(self.btnFillLocal)
        self.localMacRow.setVisible(bool(local_macs))
        lay.addWidget(self.localMacRow)

        lay.addWidget(BodyLabel('备注（选填）', body))
        self.editRemark = LineEdit(body)
        self.editRemark.setPlaceholderText('如：我的笔记本 / 手机')
        lay.addWidget(self.editRemark)

        self.add_content(body, 1)

        self.btnCancel = PushButton(FIF.CANCEL, '取消', self._outer)
        self.btnCancel.clicked.connect(self.reject)
        self.btnSubmit = PrimaryPushButton(FIF.ADD, '确认绑定', self._outer)
        self.btnSubmit.clicked.connect(self._on_submit)
        self.add_buttons(self.btnCancel, self.btnSubmit)
        self.fit_initial_size(460, 310 if local_macs else 265, min_w=420, min_h=240, parent=parent)
        self.disable_auto_default()

    def closeEvent(self, event):
        self._disposed = True
        super().closeEvent(event)

    def _fill_local_mac(self):
        mac_val = self.cmbLocalMac.currentData()
        if mac_val:
            self.editMac.setText(str(mac_val))

    def _on_theme_changed(self):
        self._on_mac_changed(self.editMac.text())

    def _on_mac_changed(self, txt: str):
        p = theme_palette()
        sec = str(p['subtext'])
        if not txt.strip():
            self.lblMacHint.setText('请输入 12 位十六进制 MAC 地址')
            set_themed_label_style(self.lblMacHint, sec)
            return
        norm = normalize_mac(txt)
        if norm:
            self.lblMacHint.setText(f'格式有效，将提交：{norm}')
            set_themed_label_style(self.lblMacHint, str(p["success_fg"]))
        else:
            self.lblMacHint.setText('格式有误，请输入 12 位十六进制地址（如 aa:bb:cc:dd:ee:ff）')
            set_themed_label_style(self.lblMacHint, str(p["error_fg"]))

    def _on_submit(self):
        if self._busy:
            return
        norm = normalize_mac(self.editMac.text())
        if not norm:
            show_toast('warning', 'MAC 格式无效', '请输入正确的 12 位十六进制 MAC 地址', parent=self, logger=self._logger)
            return
        remark = self.editRemark.text().strip()
        self._busy = True
        self.btnSubmit.setEnabled(False)
        self.btnSubmit.setText('提交中…')

        def _done(res):
            self._busy = False
            if self._disposed:
                return
            try:
                self.btnSubmit.setEnabled(True)
                self.btnSubmit.setText('确认绑定')
                if isinstance(res, Exception):
                    show_toast('error', '新增失败', str(res), parent=self, logger=self._logger)
                    return
                ok, msg = res
                if ok:
                    show_toast('success', 'MAC 绑定成功', msg, parent=self, logger=self._logger)
                    self.accept()
                else:
                    show_toast('warning', '新增失败', msg, parent=self, logger=self._logger)
            except RuntimeError:
                pass

        run_bg(
            lambda: self._client.add_mac(self._openid, norm, remark),
            '新增无线MAC绑定',
            _done,
        )


class DormWifiDialog(FramelessDialog):
    """Fluent 风格宿舍 Wi-Fi / AP 管理弹窗（仅当 checkin=True 时展示入口）"""

    def __init__(self, client: WechatServiceClient, openid: str, logger=None, parent=None):
        super().__init__(None, resizable=True, stay_on_top=False)
        self._client = client
        self._openid = openid
        self._logger = logger
        self._disposed = False
        self._busy = False

        self.setWindowTitle('宿舍 Wi-Fi 与 AP 管理')
        self._title_label.setText('宿舍 Wi-Fi 与 AP 管理')
        _, _text, sec, _border = _theme_colors()

        scroll = QScrollArea(self._outer)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        try:
            scroll.viewport().setStyleSheet('background: transparent;')
        except Exception:
            pass

        body = QWidget(scroll)
        body.setStyleSheet('background: transparent;')
        self._lay = QVBoxLayout(body)
        self._lay.setContentsMargins(0, 0, 4, 0)
        self._lay.setSpacing(10)

        # AP 卡片
        ap_card = ThemedCardWidget(body)
        ap_l = QVBoxLayout(ap_card)
        ap_l.setContentsMargins(14, 12, 14, 12)
        ap_l.setSpacing(4)
        ap_l.addWidget(StrongBodyLabel('宿舍 AP 设备信息', ap_card))
        self.lblApInfo = CaptionLabel('正在加载…', ap_card)
        self.lblApInfo.setWordWrap(True)
        self.lblApInfo.setStyleSheet(f'color: {sec}; background: transparent;')
        ap_l.addWidget(self.lblApInfo)
        self._lay.addWidget(ap_card)

        # SSID 列表容器
        self.ssidContainer = QWidget(body)
        self.ssidContainer.setStyleSheet('background: transparent;')
        self.ssidLayout = QVBoxLayout(self.ssidContainer)
        self.ssidLayout.setContentsMargins(0, 0, 0, 0)
        self.ssidLayout.setSpacing(8)
        self._lay.addWidget(self.ssidContainer)

        # 已连接终端表
        cli_card = ThemedCardWidget(body)
        cli_l = QVBoxLayout(cli_card)
        cli_l.setContentsMargins(14, 12, 14, 12)
        cli_l.setSpacing(6)
        self.lblClientsTitle = StrongBodyLabel('已连接终端', cli_card)
        cli_l.addWidget(self.lblClientsTitle)
        self.tblClients = TableWidget(cli_card)
        self.tblClients.setColumnCount(4)
        self.tblClients.setHorizontalHeaderLabels(['MAC', 'SSID', '设备名称', '终端类型'])
        self.tblClients.verticalHeader().setVisible(False)
        self.tblClients.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tblClients.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tblClients.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.tblClients.setFixedHeight(170)
        install_row_hover(self.tblClients)
        cli_l.addWidget(self.tblClients)
        self._lay.addWidget(cli_card)
        self._lay.addStretch(1)

        scroll.setWidget(body)
        self.add_content(scroll, 1)

        btn_ref = PushButton(FIF.SYNC, '刷新', self._outer)
        btn_ref.clicked.connect(self.load_data)
        btn_close = PrimaryPushButton('关闭', self._outer)
        btn_close.setFixedWidth(92)
        btn_close.clicked.connect(self.accept)
        self.add_buttons(btn_ref, btn_close)
        self.fit_initial_size(680, 560, min_w=540, min_h=420, parent=parent)
        self.disable_auto_default()

        self.load_data()

    def closeEvent(self, event):
        self._disposed = True
        super().closeEvent(event)

    def _on_theme_changed(self):
        p = theme_palette()
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        if getattr(self, 'lblApInfo', None) is not None:
            set_themed_label_style(self.lblApInfo, str(p["subtext"]))

    def load_data(self):
        if self._busy:
            return
        self._busy = True
        self.lblApInfo.setText('正在加载宿舍 AP 与 Wi-Fi 数据…')

        def _done(res):
            self._busy = False
            if self._disposed:
                return
            try:
                if isinstance(res, Exception):
                    self.lblApInfo.setText(f'加载失败: {res}')
                    show_toast('error', '加载失败', str(res), parent=self, logger=self._logger)
                    return
                ap = res.get('ap') or {}
                if ap:
                    st = '在线 (UP)' if ap.get('up') else '离线 (DOWN)'
                    self.lblApInfo.setText(
                        f"名称: {ap.get('apName', '-')} · 房间: {ap.get('roomNumber', '-')} · "
                        f"状态: {st} · IP: {ap.get('ip', '-')} · MAC: {ap.get('mac', '-')} · "
                        f"终端数: {ap.get('clients', 0)}"
                    )
                else:
                    self.lblApInfo.setText('未查询到宿舍 AP 信息')

                clients = res.get('clients') or []
                self.lblClientsTitle.setText(f'已连接终端 ({len(clients)})')
                self.tblClients.setRowCount(len(clients))
                for idx, cli in enumerate(clients):
                    for col, key in enumerate(('mac', 'ssid', 'apName', 'deviceType')):
                        self.tblClients.setItem(idx, col, QTableWidgetItem(str(cli.get(key) or '-')))

                while self.ssidLayout.count():
                    it = self.ssidLayout.takeAt(0)
                    if it.widget():
                        it.widget().deleteLater()
                for item in (res.get('ssids') or []):
                    self._add_ssid_card(item)
            except RuntimeError:
                pass

        run_bg(lambda: self._client.fetch_dorm_wifi(self._openid), '加载宿舍Wi-Fi', _done)

    def _add_ssid_card(self, item: dict):
        card = ThemedCardWidget(self.ssidContainer)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(8)

        top = QHBoxLayout()
        top.addWidget(StrongBodyLabel(f"Wi-Fi: {item.get('ssid', '-')}", card))
        top.addStretch(1)
        sw = SwitchButton(card)
        sw.setOnText('已启用')
        sw.setOffText('已禁用')
        sw.blockSignals(True)
        sw.setChecked(bool(item.get('status')))
        sw.blockSignals(False)
        sw.checkedChanged.connect(lambda _v, it=item, s=sw: self._toggle_ssid(it, s))
        top.addWidget(sw)
        lay.addLayout(top)

        form = QHBoxLayout()
        form.setSpacing(8)
        edit_ssid = LineEdit(card)
        edit_ssid.setText(str(item.get('ssid') or ''))
        edit_ssid.setPlaceholderText('SSID 名称')
        edit_pwd = LineEdit(card)
        edit_pwd.setText(str(item.get('pwd') or ''))
        edit_pwd.setPlaceholderText('8~63 位密码')
        btn_save = PushButton(FIF.SAVE, '保存修改', card)
        btn_save.clicked.connect(
            lambda _c=False, it=item, es=edit_ssid, ep=edit_pwd, bs=btn_save: self._save_ssid(it, es.text(), ep.text(), btn=bs)
        )
        form.addWidget(edit_ssid, 1)
        form.addWidget(edit_pwd, 1)
        form.addWidget(btn_save)
        lay.addLayout(form)
        self.ssidLayout.addWidget(card)

    def _toggle_ssid(self, item: dict, sw: SwitchButton):
        sw.setEnabled(False)

        def _done(res):
            if self._disposed:
                return
            try:
                sw.setEnabled(True)
                if isinstance(res, Exception) or not res[0]:
                    msg = str(res) if isinstance(res, Exception) else res[1]
                    sw.blockSignals(True)
                    sw.setChecked(bool(item.get('status')))
                    sw.blockSignals(False)
                    show_toast('warning', '更新失败', msg, parent=self, logger=self._logger)
                else:
                    item['status'] = not bool(item.get('status'))
                    show_toast('success', 'Wi-Fi 状态已更新', res[1], parent=self, logger=self._logger)
            except RuntimeError:
                pass

        run_bg(lambda: self._client.toggle_dorm_ssid(self._openid, item), '切换宿舍Wi-Fi开关', _done)

    def _save_ssid(self, item: dict, ssid: str, pwd: str, btn=None):
        payload = dict(item)
        payload['ssid'] = ssid.strip()
        payload['pwd'] = pwd
        if btn is not None:
            btn.setEnabled(False)

        def _done(res):
            if self._disposed:
                return
            try:
                if btn is not None:
                    btn.setEnabled(True)
                if isinstance(res, Exception) or not res[0]:
                    msg = str(res) if isinstance(res, Exception) else res[1]
                    show_toast('warning', '保存失败', msg, parent=self, logger=self._logger)
                else:
                    show_toast('success', '保存成功', res[1], parent=self, logger=self._logger)
                    self.load_data()
            except RuntimeError:
                pass

        run_bg(lambda: self._client.update_dorm_ssid(self._openid, payload), '修改宿舍Wi-Fi配置', _done)


# =========================================================================
# 主 Fluent 服务中心窗口
# =========================================================================


class ServicePageWidget(QWidget):
    """汕大服务号全原生 Fluent 页面（一卡通 / 流量包 / WebVPN / 无线 MAC）。"""

    _TAB_KEYS = ('smartcard', 'llb', 'vpn', 'mac')

    def __init__(self, plugin, initial_tab: str = 'smartcard', parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._disposed = False
        self._initialized = False
        self._account_gen = 0
        self._busy_count = 0
        self._req_gens: dict[str, int] = {}
        self._inflight_channels: set[str] = set()
        self._inflight_tx: Optional[tuple[tuple, int]] = None
        self._tx_req_seq = 0
        self._bound = False
        self._loaded_tabs: set[str] = set()
        self._current_tab = initial_tab if initial_tab in self._TAB_KEYS else 'smartcard'
        self._llb_group: Optional[QButtonGroup] = None
        self._llb_radios: list[tuple[RadioButton, dict]] = []
        self._mac_checkin = False
        self._mac_items: list[dict] = []
        self._dorm_wifi_dlg = None

        _, text_c, sec_c, _border = _theme_colors()

        self.setStyleSheet('background: transparent;')
        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(10)

        # ── 顶部账号与绑定状态栏 ──
        acc_card = CardWidget(self)
        acc_lay = QHBoxLayout(acc_card)
        acc_lay.setContentsMargins(14, 10, 14, 10)
        acc_lay.setSpacing(10)

        self.lblAccount = StrongBodyLabel('当前账号: -', acc_card)
        self.pillBind = StatusPill('自动绑定中…', 'muted', acc_card)
        self.btnBindAction = PrimaryPushButton(FIF.SYNC, '重试自动绑定', acc_card)
        self.btnBindAction.clicked.connect(self.refresh_binding_state)
        self.btnBindAction.setVisible(False)
        self.btnCheckBind = PushButton(FIF.SYNC, '刷新状态', acc_card)
        self.btnCheckBind.clicked.connect(self.refresh_binding_state)

        acc_lay.addWidget(self.lblAccount)
        acc_lay.addWidget(self.pillBind)
        acc_lay.addStretch(1)
        acc_lay.addWidget(self.btnBindAction)
        acc_lay.addWidget(self.btnCheckBind)
        root_lay.addWidget(acc_card)

        # 轻量顶部加载进度条
        self.progressBar = IndeterminateProgressBar(self)
        self.progressBar.setFixedHeight(3)
        self.progressBar.setVisible(False)
        root_lay.addWidget(self.progressBar)

        # ── 导航条（SegmentedWidget） ──
        self.pivot = SegmentedWidget(self)
        self.pivot.addItem('smartcard', '一卡通', onClick=lambda: self.switch_to_tab('smartcard'))
        self.pivot.addItem('llb', '流量包', onClick=lambda: self.switch_to_tab('llb'))
        self.pivot.addItem('vpn', 'WebVPN 业务', onClick=lambda: self.switch_to_tab('vpn'))
        self.pivot.addItem('mac', '无线 MAC 绑定', onClick=lambda: self.switch_to_tab('mac'))
        root_lay.addWidget(self.pivot)

        # ── 主内容栈（0: 未绑定引导页；1~4: 四个功能页） ──
        self.stack = QStackedWidget(self)
        self.stack.setStyleSheet('background: transparent;')

        self._unbound_page = self._build_unbound_page(sec_c)
        self._smartcard_page = self._build_smartcard_page(text_c, sec_c)
        self._llb_page = self._build_llb_page(sec_c)
        self._vpn_page = self._build_vpn_page(sec_c)
        self._mac_page = self._build_mac_page(sec_c)

        self._tab_widgets = {
            'smartcard': self._smartcard_page,
            'llb': self._llb_page,
            'vpn': self._vpn_page,
            'mac': self._mac_page,
        }
        self.stack.addWidget(self._unbound_page)
        for key in self._TAB_KEYS:
            self.stack.addWidget(self._tab_widgets[key])
        root_lay.addWidget(self.stack, 1)

        self.pivot.setCurrentItem(self._current_tab)
        self._sync_account_header()

    def _service_client(self):
        return getattr(self.plugin, 'service_client', None) or getattr(self.plugin, 'client', None)

    def _get_login_cache(self) -> dict:
        cache = getattr(self.plugin, '_service_login_cache', None)
        if isinstance(cache, dict):
            return cache
        cache = getattr(self.plugin, '_login_cache', None)
        return cache if isinstance(cache, dict) else {'name': None, 'ok': False, 'ts': 0.0}

    def _set_login_cache(self, name: str, ok: bool):
        val = {'name': name, 'ok': bool(ok), 'ts': time.time()}
        if hasattr(self.plugin, '_service_login_cache'):
            self.plugin._service_login_cache = val
        if hasattr(self.plugin, '_login_cache'):
            self.plugin._login_cache = val

    def _notify_host(self):
        for fn_name in ('_notify_host_changed', '_notify_menu_refresh'):
            fn = getattr(self.plugin, fn_name, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
                return

    def _toast_host(self):
        return self.window() if self.window() is not None else self

    # ── 生命周期 ──

    def on_activated(self):
        if not self._initialized:
            self._initialized = True
            self._init_from_cache_and_refresh()

    def showEvent(self, event):
        super().showEvent(event)
        self.on_activated()

    def refresh_theme(self):
        p = theme_palette()
        text_c = str(p['text'])
        sec_c = str(p['subtext'])
        for lbl in (
            getattr(self, 'lblUnboundDesc', None),
            getattr(self, 'lblBalanceTitle', None),
            getattr(self, 'lblBalanceSub', None),
            getattr(self, 'lblTxSummary', None),
            getattr(self, 'lblLlbResult', None),
        ):
            if lbl is not None:
                lbl.setStyleSheet(f'color: {sec_c}; background: transparent;')
        if getattr(self, 'lblBalanceVal', None) is not None:
            self.lblBalanceVal.setStyleSheet(
                f'color: {text_c}; font-size: 24px; font-weight: 700; background: transparent;'
            )
        for pill in self.findChildren(StatusPill):
            pill.refresh_theme()

    def dispose(self):
        self._disposed = True
        dlg = getattr(self, '_dorm_wifi_dlg', None)
        self._dorm_wifi_dlg = None
        if dlg is not None:
            try:
                dlg.close()
            except RuntimeError:
                pass
        try:
            self.progressBar.stop()
        except Exception:
            pass

    def closeEvent(self, event):
        self.dispose()
        super().closeEvent(event)

    # ── 公共工具 ──

    def _current_acc(self) -> tuple[str, str, str]:
        getter = getattr(self.plugin, 'get_current_account', None)
        if callable(getter):
            acc = getter()
        else:
            acc = self.plugin.sdk.get_current_account()
        name = str(acc.get('name') or '').strip()
        pwd = str(acc.get('pwd') or '')
        return name, pwd, encode_openid(name)

    def _set_busy(self, delta: int):
        self._busy_count = max(0, self._busy_count + delta)
        if self._busy_count > 0:
            self.progressBar.setVisible(True)
            self.progressBar.start()
        else:
            self.progressBar.stop()
            self.progressBar.setVisible(False)

    def _run_task(
        self,
        label: str,
        fn,
        on_ok,
        on_err=None,
        *,
        channel: Optional[str] = None,
        dedup: bool = False,
        disable_widgets: tuple = (),
        on_finally=None,
    ):
        gen = self._account_gen
        inflight = getattr(self, '_inflight_channels', None)
        if inflight is None:
            inflight = set()
            self._inflight_channels = inflight
        if dedup and channel is not None and channel in inflight:
            return
        req_gen = None
        if channel is not None:
            if not hasattr(self, '_req_gens'):
                self._req_gens = {}
            req_gen = self._req_gens.get(channel, 0) + 1
            self._req_gens[channel] = req_gen
            if dedup:
                inflight.add(channel)
        for w in disable_widgets:
            if w is not None:
                try:
                    w.setEnabled(False)
                except RuntimeError:
                    pass
        self._set_busy(1)

        def _release_ui(restore_widgets: bool):
            if dedup and channel is not None and req_gen == getattr(self, '_req_gens', {}).get(channel):
                inflight.discard(channel)
            if restore_widgets:
                for w in disable_widgets:
                    if w is not None:
                        try:
                            w.setEnabled(True)
                        except RuntimeError:
                            pass
            if callable(on_finally):
                try:
                    on_finally()
                except Exception:
                    pass

        def _done(res):
            if self._disposed:
                return
            if gen != self._account_gen:
                _release_ui(restore_widgets=False)
                return
            try:
                self._set_busy(-1)
                _release_ui(restore_widgets=True)
                if channel is not None and req_gen != getattr(self, '_req_gens', {}).get(channel):
                    return
                if isinstance(res, Exception):
                    if is_unbound_service_error(res):
                        name, _pwd, _oid = self._current_acc()
                        if name:
                            self._set_login_cache(name, False)
                        self._set_bound_state(False, status_text='登录态已失效', error_msg=str(res))
                    if callable(on_err):
                        on_err(res)
                    else:
                        show_toast('error', f'{label}失败', str(res), parent=self._toast_host(), logger=self.plugin.api.logger)
                    return
                on_ok(res)
            except RuntimeError:
                pass

        run_bg(fn, label, _done)

    def _run_service_call(
        self,
        label: str,
        fn_with_openid,
        on_ok,
        on_err=None,
        *,
        channel: Optional[str] = None,
        dedup: bool = False,
        disable_widgets: tuple = (),
        on_finally=None,
    ):
        name, pwd, openid = self._current_acc()
        if not openid:
            return
        client = self._service_client()

        def _task():
            return call_with_auto_bind(client, name, pwd, fn_with_openid, ensure_first=False)

        def _wrapped_ok(res):
            cache = self._get_login_cache()
            if not (cache.get('name') == name and cache.get('ok')):
                self._set_login_cache(name, True)
                self._notify_host()
            on_ok(res)

        self._run_task(
            label,
            _task,
            _wrapped_ok,
            on_err,
            channel=channel,
            dedup=dedup,
            disable_widgets=disable_widgets,
            on_finally=on_finally,
        )

    def _reset_view_for_account_switch(self):
        """清空 4 个功能页的旧账号展示数据，避免切换瞬间串显旧账号信息。"""
        self.lblBalanceVal.setText('¥ --.--')
        self.lblBalanceSub.setText('过渡金额: -')
        self.lblTxSummary.setText('点击「查询」加载交易记录')
        self.tblTx.setRowCount(0)

        self.lblLlbBalance.setText('一卡通余额：正在查询…')
        self.lblLlbResult.setText('')
        for rb, _pkg in list(self._llb_radios):
            try:
                rb.setParent(None)
                rb.deleteLater()
            except RuntimeError:
                pass
        self._llb_radios.clear()
        self._llb_group = None

        self.pillVpnExpiry.set_state('查询中…', 'muted')
        self.lblVpnStatus.setText('正在查询 WebVPN 有效期状态…')
        self.lblUnbindTotpRes.setText('')

        self.lblMacNotice.setText('正在加载无线 MAC 绑定须知…')
        self.pillMacCount.set_state('已绑定 0 台', 'info')
        self.btnDormWifi.setVisible(False)
        self._mac_checkin = False
        self._mac_items = []
        self.tblMac.setRowCount(0)

    def on_account_changed(self, is_active: bool = False, defer_load: bool = False):
        """主程序账号切换后重置服务号绑定态与各子页数据。"""
        self._account_gen += 1
        self._busy_count = 0
        if hasattr(self, '_req_gens'):
            self._req_gens.clear()
        if hasattr(self, '_inflight_channels'):
            self._inflight_channels.clear()
        self._inflight_tx = None
        for attr in ('btnCheckBind', 'btnRefreshBalance', 'btnQueryTx', 'btnRefreshLlb', 'btnRefreshVpn', 'btnRefreshMac'):
            btn = getattr(self, attr, None)
            if btn is not None:
                try:
                    btn.setEnabled(True)
                except Exception:
                    pass
        try:
            self.btnBuyLlb.setEnabled(bool(self._llb_radios))
        except Exception:
            pass
        try:
            self.progressBar.stop()
            self.progressBar.setVisible(False)
        except Exception:
            pass
        self._bound = False
        self._loaded_tabs.clear()
        self._reset_view_for_account_switch()
        self._sync_account_header()
        if is_active and not defer_load:
            self._initialized = True
            self._init_from_cache_and_refresh()
        else:
            self._initialized = False
            if defer_load:
                self.pillBind.set_state('切换账号中…', 'muted')
                self.stack.setCurrentWidget(self._unbound_page)

    def _sync_account_header(self):
        name, _pwd, _oid = self._current_acc()
        self.lblAccount.setText(f'当前账号: {name}' if name else '当前账号: 未配置')

    def _set_connecting_state(self, name: str):
        self.pillBind.set_state('自动绑定中…', 'info')
        self.btnBindAction.setVisible(False)
        self.lblUnboundTitle.setText('正在自动绑定汕大服务号')
        self.lblUnboundDesc.setText(
            f'正在为账号 {name} 自动检查并完成汕大服务号绑定，请稍候…'
        )
        self.btnUnboundBind.setVisible(False)
        self.stack.setCurrentWidget(self._unbound_page)

    def _set_bound_state(
        self, bound: bool, status_text: Optional[str] = None, error_msg: str = ''
    ):
        self._bound = bool(bound)
        name, pwd, _oid = self._current_acc()
        if not name:
            self.pillBind.set_state('未配置账号', 'warning')
            self.btnBindAction.setVisible(False)
            self.lblUnboundTitle.setText('尚未配置账号')
            self.lblUnboundDesc.setText('请先在主程序「设置与引导」中配置校园网账号或 WebVPN 账号。')
            self.btnUnboundBind.setVisible(False)
            self.stack.setCurrentWidget(self._unbound_page)
            return

        if self._bound:
            self.pillBind.set_state(status_text or '已绑定', 'success')
            self.btnBindAction.setVisible(False)
            self.stack.setCurrentWidget(self._tab_widgets[self._current_tab])
        else:
            self.pillBind.set_state(status_text or '自动绑定失败', 'warning')
            can_retry = bool(pwd)
            self.btnBindAction.setText('重试自动绑定')
            self.btnBindAction.setEnabled(can_retry)
            self.btnBindAction.setVisible(can_retry)
            self.lblUnboundTitle.setText('自动绑定未完成')
            if error_msg:
                self.lblUnboundDesc.setText(f'账号 {name} 自动绑定汕大服务号未成功：{error_msg}')
            elif not pwd:
                self.lblUnboundDesc.setText(f'账号 {name} 缺少密码配置，请先在设置中补全密码。')
            else:
                self.lblUnboundDesc.setText(
                    f'账号 {name} 自动绑定汕大服务号未完成，请检查网络或账号密码后点击重试。'
                )
            self.btnUnboundBind.setText('重试自动绑定')
            self.btnUnboundBind.setEnabled(can_retry)
            self.btnUnboundBind.setVisible(can_retry)
            self.stack.setCurrentWidget(self._unbound_page)

    def _init_from_cache_and_refresh(self):
        name, _pwd, _oid = self._current_acc()
        if not name:
            self._set_bound_state(False)
            return
        cache = self._get_login_cache()
        cached_ok = bool(
            cache.get('name') == name
            and cache.get('ok')
        )
        if cached_ok:
            self._set_bound_state(True)
            self._ensure_tab_loaded(self._current_tab)
        else:
            self._set_connecting_state(name)
            self.refresh_binding_state()

    def switch_to_tab(self, tab_key: str):
        if tab_key not in self._TAB_KEYS:
            return
        self._current_tab = tab_key
        try:
            self.pivot.setCurrentItem(tab_key)
        except Exception:
            pass
        if self._bound:
            self.stack.setCurrentWidget(self._tab_widgets[tab_key])
            self._ensure_tab_loaded(tab_key)
        else:
            self.stack.setCurrentWidget(self._unbound_page)

    def _ensure_tab_loaded(self, tab_key: str):
        if tab_key in self._loaded_tabs or not self._bound:
            return
        self._loaded_tabs.add(tab_key)
        if tab_key == 'smartcard':
            self.refresh_smartcard_balance()
            self.query_smartcard_transactions()
        elif tab_key == 'llb':
            self.refresh_llb_packages()
        elif tab_key == 'vpn':
            self.refresh_vpn_status()
        elif tab_key == 'mac':
            self.refresh_mac_list()

    def refresh_binding_state(self):
        self._sync_account_header()
        name, pwd, _oid = self._current_acc()
        if not name:
            self._set_bound_state(False)
            return
        if not self._bound:
            self._set_connecting_state(name)

        def _ok(res):
            if isinstance(res, tuple) and len(res) >= 2:
                ok, msg = bool(res[0]), str(res[1] or '')
            else:
                ok, msg = bool(res), ''
            self._set_login_cache(name, ok)
            self._notify_host()
            if ok:
                self._set_bound_state(True)
                self._ensure_tab_loaded(self._current_tab)
            else:
                self._set_bound_state(False, status_text='自动绑定失败', error_msg=msg)
                show_toast(
                    'warning',
                    '自动绑定失败',
                    msg or '请检查账号密码或网络连接',
                    parent=self._toast_host(),
                    logger=self.plugin.api.logger,
                )

        def _err(e):
            self._set_login_cache(name, False)
            self._set_bound_state(False, status_text='连接失败', error_msg=str(e))
            show_toast('error', '连接服务号失败', str(e), parent=self._toast_host(), logger=self.plugin.api.logger)

        self._run_task(
            '自动绑定汕大服务号',
            lambda: ensure_service_bound(self._service_client(), name, pwd),
            _ok,
            _err,
            channel='binding',
            dedup=True,
            disable_widgets=(getattr(self, 'btnCheckBind', None),),
        )

    def _on_bind_action_clicked(self):
        self.refresh_binding_state()

    # ── UI 构建：未绑定 / 自动绑定中过渡页 ──

    def _build_unbound_page(self, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 24, 0, 24)
        lay.addStretch(1)

        card = CardWidget(page)
        card.setMinimumHeight(170)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(24, 24, 24, 24)
        cl.setSpacing(12)
        cl.setAlignment(Qt.AlignCenter)

        self.lblUnboundTitle = SubtitleLabel('正在自动绑定汕大服务号', card)
        self.lblUnboundTitle.setAlignment(Qt.AlignCenter)
        self.lblUnboundDesc = BodyLabel('系统将使用当前配置的校园网 / WebVPN 账号自动完成服务号绑定。', card)
        self.lblUnboundDesc.setWordWrap(True)
        self.lblUnboundDesc.setAlignment(Qt.AlignCenter)
        self.lblUnboundDesc.setStyleSheet(f'color: {sec_c}; background: transparent;')

        self.btnUnboundBind = PrimaryPushButton(FIF.SYNC, '重试自动绑定', card)
        self.btnUnboundBind.setFixedWidth(180)
        self.btnUnboundBind.setMinimumHeight(32)
        self.btnUnboundBind.setVisible(False)
        self.btnUnboundBind.clicked.connect(self.refresh_binding_state)

        cl.addWidget(self.lblUnboundTitle)
        cl.addWidget(self.lblUnboundDesc)
        cl.addWidget(self.btnUnboundBind, 0, Qt.AlignCenter)
        lay.addWidget(card)
        lay.addStretch(2)
        return page

    # ── UI 构建：Tab 1 一卡通 ──

    def _build_smartcard_page(self, text_c: str, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        # 余额卡片
        bal_card = CardWidget(page)
        bl = QHBoxLayout(bal_card)
        bl.setContentsMargins(16, 12, 16, 12)
        bl.setSpacing(14)

        left = QVBoxLayout()
        left.setSpacing(2)
        self.lblBalanceTitle = CaptionLabel('一卡通当前余额', bal_card)
        self.lblBalanceTitle.setStyleSheet(f'color: {sec_c}; background: transparent;')
        self.lblBalanceVal = QLabel('¥ --.--', bal_card)
        self.lblBalanceVal.setStyleSheet(
            f'color: {text_c}; font-size: 24px; font-weight: 700; background: transparent;'
        )
        self.lblBalanceSub = CaptionLabel('过渡金额: -', bal_card)
        self.lblBalanceSub.setStyleSheet(f'color: {sec_c}; background: transparent;')
        left.addWidget(self.lblBalanceTitle)
        left.addWidget(self.lblBalanceVal)
        left.addWidget(self.lblBalanceSub)
        bl.addLayout(left, 1)

        btn_ref_bal = PushButton(FIF.SYNC, '刷新余额', bal_card)
        btn_ref_bal.clicked.connect(self.refresh_smartcard_balance)
        self.btnRefreshBalance = btn_ref_bal
        btn_lost = PushButton(FIF.VPN, '一卡通挂失', bal_card)
        btn_lost.clicked.connect(self._open_smartcard_lost_dialog)
        bl.addWidget(btn_ref_bal)
        bl.addWidget(btn_lost)
        lay.addWidget(bal_card)

        # 交易记录卡片
        tx_card = CardWidget(page)
        tl = QVBoxLayout(tx_card)
        tl.setContentsMargins(14, 12, 14, 12)
        tl.setSpacing(8)

        # 筛选行 1：快捷日期 + 日期选择器 + 查询按钮
        flt_row = QHBoxLayout()
        flt_row.setSpacing(6)
        for label, days in (('近7天', 7), ('近30天', 30), ('近90天', 90), ('本月', 0)):
            b = PushButton(label, tx_card)
            b.setFixedHeight(28)
            b.clicked.connect(lambda _c=False, d=days: self._apply_quick_date_range(d))
            flt_row.addWidget(b)

        flt_row.addStretch(1)
        today = datetime.date.today()
        start_def = today - datetime.timedelta(days=30)

        self.dpStart = CalendarPicker(tx_card)
        self.dpStart.setDate(QDate(start_def.year, start_def.month, start_def.day))
        lbl_to = CaptionLabel('至', tx_card)
        lbl_to.setStyleSheet(f'color: {sec_c}; background: transparent;')
        self.dpEnd = CalendarPicker(tx_card)
        self.dpEnd.setDate(QDate(today.year, today.month, today.day))
        btn_query = PrimaryPushButton(FIF.SEARCH, '查询', tx_card)
        btn_query.clicked.connect(self.query_smartcard_transactions)
        self.btnQueryTx = btn_query

        flt_row.addWidget(self.dpStart)
        flt_row.addWidget(lbl_to)
        flt_row.addWidget(self.dpEnd)
        flt_row.addWidget(btn_query)
        tl.addLayout(flt_row)

        self.lblTxSummary = CaptionLabel('点击「查询」加载交易记录', tx_card)
        self.lblTxSummary.setStyleSheet(f'color: {sec_c}; background: transparent;')
        tl.addWidget(self.lblTxSummary)

        self.tblTx = TableWidget(tx_card)
        self.tblTx.setColumnCount(5)
        self.tblTx.setHorizontalHeaderLabels(['时间', '金额 (元)', '类型', '交易名称', '备注'])
        self.tblTx.verticalHeader().setVisible(False)
        self.tblTx.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tblTx.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tblTx.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tblTx.setBorderVisible(True)
        self.tblTx.setBorderRadius(8)
        configure_table_columns(self.tblTx, 4, {0: 148, 1: 86, 2: 96, 3: 150})
        install_row_hover(self.tblTx)
        tl.addWidget(self.tblTx, 1)

        lay.addWidget(tx_card, 1)
        return page

    def _apply_quick_date_range(self, days: int):
        today = datetime.date.today()
        start = today.replace(day=1) if days == 0 else (today - datetime.timedelta(days=days))
        self.dpStart.setDate(QDate(start.year, start.month, start.day))
        self.dpEnd.setDate(QDate(today.year, today.month, today.day))
        self.query_smartcard_transactions()

    def refresh_smartcard_balance(self):
        _, _, openid = self._current_acc()
        if not openid:
            return

        def _ok(info: dict):
            bal = info.get('balance')
            pend = info.get('pending')
            holder = info.get('holder') or ''
            self.lblBalanceTitle.setText(f'一卡通当前余额 · {holder}' if holder else '一卡通当前余额')
            self.lblBalanceVal.setText(f'¥ {bal:.2f}' if bal is not None else '查询异常')
            if pend is not None:
                self.lblBalanceSub.setText(f'其中上次过渡金额 ¥ {pend:.2f}')
            else:
                self.lblBalanceSub.setText(info.get('raw_text') or '-')

        self._run_service_call(
            '查询一卡通余额',
            lambda oid: self._service_client().fetch_smartcard_balance(oid),
            _ok,
            channel='smartcard_balance',
            dedup=True,
            disable_widgets=(getattr(self, 'btnRefreshBalance', None),),
        )

    def query_smartcard_transactions(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        qd_s = self.dpStart.date
        qd_e = self.dpEnd.date
        start_d = datetime.date(qd_s.year(), qd_s.month(), qd_s.day())
        end_d = datetime.date(qd_e.year(), qd_e.month(), qd_e.day())
        if start_d > end_d:
            show_toast('warning', '日期范围有误', '起始日期不能晚于结束日期', parent=self._toast_host(), logger=self.plugin.api.logger)
            return
        tx_range = (start_d, end_d)
        inflight_tx = getattr(self, '_inflight_tx', None)
        if inflight_tx is not None and inflight_tx[0] == tx_range:
            return
        tx_seq = getattr(self, '_tx_req_seq', 0) + 1
        self._tx_req_seq = tx_seq
        self._inflight_tx = (tx_range, tx_seq)

        def _ok(data: dict):
            recs = data.get('records') or []
            p = theme_palette()
            inc_c = QColor(str(p['success_fg']))
            exp_c = QColor(str(p['error_fg']))
            self.tblTx.setUpdatesEnabled(False)
            try:
                self.tblTx.setRowCount(len(recs))
                for row_i, rec in enumerate(recs):
                    self.tblTx.setItem(row_i, 0, QTableWidgetItem(rec.get('time', '')))
                    amt_item = QTableWidgetItem(rec.get('amount_text', ''))
                    amt_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    amt_val = float(rec.get('amount') or 0.0)
                    if amt_val > 0:
                        amt_item.setForeground(QBrush(inc_c))
                    elif amt_val < 0:
                        amt_item.setForeground(QBrush(exp_c))
                    self.tblTx.setItem(row_i, 1, amt_item)
                    self.tblTx.setItem(row_i, 2, QTableWidgetItem(rec.get('tx_type', '')))
                    self.tblTx.setItem(row_i, 3, QTableWidgetItem(rec.get('merchant', '')))
                    self.tblTx.setItem(row_i, 4, QTableWidgetItem(rec.get('remark', '')))
            finally:
                self.tblTx.setUpdatesEnabled(True)
            if recs:
                self.lblTxSummary.setText(
                    f"共 {data['count']} 笔记录 · 支出 ¥ {data['total_expense']:.2f} · 入账 ¥ {data['total_income']:.2f}"
                )
            else:
                self.lblTxSummary.setText(f'{start_d} 至 {end_d} 期间暂无交易记录')

        def _clear_tx():
            cur = getattr(self, '_inflight_tx', None)
            if cur is not None and cur[1] == tx_seq:
                self._inflight_tx = None

        self._run_service_call(
            '查询一卡通交易记录',
            lambda oid: self._service_client().fetch_smartcard_transactions(oid, start_d, end_d),
            _ok,
            channel='smartcard_tx',
            on_finally=_clear_tx,
        )

    def _open_smartcard_lost_dialog(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        dlg = SmartcardLostDialog(self._service_client(), openid, logger=self.plugin.api.logger, parent=self)
        dlg.exec()

    # ── UI 构建：Tab 2 流量包 ──

    def _build_llb_page(self, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        bal_card = CardWidget(page)
        bl = QHBoxLayout(bal_card)
        bl.setContentsMargins(16, 12, 16, 12)
        self.lblLlbBalance = BodyLabel('一卡通余额：正在查询…', bal_card)
        btn_ref = PushButton(FIF.SYNC, '刷新套餐与余额', bal_card)
        btn_ref.clicked.connect(self.refresh_llb_packages)
        self.btnRefreshLlb = btn_ref
        bl.addWidget(self.lblLlbBalance, 1)
        bl.addWidget(btn_ref)
        lay.addWidget(bal_card)

        pkg_card = CardWidget(page)
        pl = QVBoxLayout(pkg_card)
        pl.setContentsMargins(16, 14, 16, 14)
        pl.setSpacing(10)
        pl.addWidget(StrongBodyLabel('选择要购买的当天校园网流量包', pkg_card))

        self.llbRadioContainer = QWidget(pkg_card)
        self.llbRadioContainer.setStyleSheet('background: transparent;')
        self.llbRadioLayout = QVBoxLayout(self.llbRadioContainer)
        self.llbRadioLayout.setContentsMargins(4, 4, 4, 4)
        self.llbRadioLayout.setSpacing(8)
        pl.addWidget(self.llbRadioContainer)

        warn = CaptionLabel('提示：当天流量包将直接从一卡通余额扣除，购买后无法退回。', pkg_card)
        warn.setWordWrap(True)
        warn.setStyleSheet(f'color: {sec_c}; background: transparent;')
        pl.addWidget(warn)

        act_row = QHBoxLayout()
        self.btnBuyLlb = PrimaryPushButton(FIF.SHOPPING_CART, '购买所选流量包', pkg_card)
        self.btnBuyLlb.clicked.connect(self._on_buy_llb_clicked)
        act_row.addWidget(self.btnBuyLlb)
        act_row.addStretch(1)
        pl.addLayout(act_row)

        self.lblLlbResult = CaptionLabel('', pkg_card)
        self.lblLlbResult.setWordWrap(True)
        self.lblLlbResult.setStyleSheet(f'color: {sec_c}; background: transparent;')
        pl.addWidget(self.lblLlbResult)

        lay.addWidget(pkg_card)
        lay.addStretch(1)
        return page

    def refresh_llb_packages(self):
        _, _, openid = self._current_acc()
        if not openid:
            return

        def _ok(data: dict):
            bal = data.get('balance')
            pend = data.get('pending')
            if bal is not None:
                pend_txt = f'（其中上次过渡金额 ¥ {pend:.2f}）' if pend is not None else ''
                self.lblLlbBalance.setText(f'一卡通当前余额：¥ {bal:.2f}{pend_txt}')
            else:
                self.lblLlbBalance.setText(data.get('raw_text') or '未能获取余额信息')

            while self.llbRadioLayout.count():
                it = self.llbRadioLayout.takeAt(0)
                if it.widget():
                    it.widget().deleteLater()
            self._llb_group = QButtonGroup(self.llbRadioContainer)
            self._llb_radios = []
            pkgs = data.get('packages') or []
            if not pkgs:
                lbl = CaptionLabel('未检测到可用流量包选项', self.llbRadioContainer)
                self.llbRadioLayout.addWidget(lbl)
                self.btnBuyLlb.setEnabled(False)
                return
            self.btnBuyLlb.setEnabled(True)
            for idx, pkg in enumerate(pkgs):
                rb = RadioButton(pkg['label'], self.llbRadioContainer)
                if idx == 0:
                    rb.setChecked(True)
                self._llb_group.addButton(rb)
                self.llbRadioLayout.addWidget(rb)
                self._llb_radios.append((rb, pkg))

        self._run_service_call(
            '加载流量包列表',
            lambda oid: self._service_client().fetch_llb_packages(oid),
            _ok,
            channel='llb_packages',
            dedup=True,
            disable_widgets=(getattr(self, 'btnRefreshLlb', None),),
        )

    def _on_buy_llb_clicked(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        selected = next((pkg for rb, pkg in self._llb_radios if rb.isChecked()), None)
        if not selected:
            show_toast('warning', '提示', '请先选择要购买的流量包', parent=self._toast_host(), logger=self.plugin.api.logger)
            return
        if not FramelessDialog.show_confirm(
            '确认购买流量包',
            f"确认购买「{selected['label']}」吗？\n流量包将从一卡通余额扣除，购买后无法退回。",
            self,
        ):
            return
        self.btnBuyLlb.setEnabled(False)

        def _ok(res):
            self.btnBuyLlb.setEnabled(bool(self._llb_radios))
            ok, msg = res
            self.lblLlbResult.setText(msg)
            if ok:
                show_toast('success', '购买成功', msg, parent=self._toast_host(), logger=self.plugin.api.logger)
                self.refresh_llb_packages()
                if 'smartcard' in self._loaded_tabs:
                    self.refresh_smartcard_balance()
            else:
                show_toast('warning', '购买结果', msg, parent=self._toast_host(), logger=self.plugin.api.logger)

        def _err(e):
            self.btnBuyLlb.setEnabled(bool(self._llb_radios))
            show_toast('error', '购买流量包失败', str(e), parent=self._toast_host(), logger=self.plugin.api.logger)

        self._run_service_call(
            '购买流量包',
            lambda oid: self._service_client().buy_llb_package(oid, selected['value']),
            _ok,
            _err,
        )

    # ── UI 构建：Tab 3 WebVPN 业务 ──

    def _build_vpn_page(self, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        # 卡片 1：开通 / 延期 / 解绑手机号
        c1 = CardWidget(page)
        l1 = QVBoxLayout(c1)
        l1.setContentsMargins(16, 14, 16, 14)
        l1.setSpacing(8)

        h1 = QHBoxLayout()
        h1.addWidget(StrongBodyLabel('WebVPN 开通、延长有效期与解绑手机号', c1))
        h1.addStretch(1)
        self.pillVpnExpiry = StatusPill('查询中…', 'muted', c1)
        h1.addWidget(self.pillVpnExpiry)
        l1.addLayout(h1)

        self.lblVpnStatus = BodyLabel('正在查询 WebVPN 有效期状态…', c1)
        self.lblVpnStatus.setWordWrap(True)
        self.lblVpnHint = CaptionLabel(
            '点击申请按钮可重新开通、激活、延长账号有效期或解绑手机号，提交后请稍等数秒。',
            c1,
        )
        self.lblVpnHint.setWordWrap(True)
        self.lblVpnHint.setStyleSheet(f'color: {sec_c}; background: transparent;')
        l1.addWidget(self.lblVpnStatus)
        l1.addWidget(self.lblVpnHint)

        r1 = QHBoxLayout()
        self.btnRefreshVpn = PushButton(FIF.SYNC, '刷新状态', c1)
        self.btnRefreshVpn.clicked.connect(self.refresh_vpn_status)
        self.btnApplyVpn = PrimaryPushButton(FIF.VPN, '开通 / 延长有效期 / 解绑手机号', c1)
        self.btnApplyVpn.clicked.connect(self._on_apply_vpn_clicked)
        r1.addWidget(self.btnRefreshVpn)
        r1.addWidget(self.btnApplyVpn)
        r1.addStretch(1)
        l1.addLayout(r1)
        lay.addWidget(c1)

        # 卡片 2：解绑动态口令
        c2 = CardWidget(page)
        l2 = QVBoxLayout(c2)
        l2.setContentsMargins(16, 14, 16, 14)
        l2.setSpacing(8)
        l2.addWidget(StrongBodyLabel('WebVPN 解除绑定动态口令（TOTP / 数盾）', c2))
        d2 = CaptionLabel(
            '该操作需要与后台服务器及网络设备通讯，约需 10 秒左右，请耐心等待。\n'
            '解绑后原有动态口令将失效，下次登录 WebVPN 时可重新扫码获取新密钥。',
            c2,
        )
        d2.setWordWrap(True)
        d2.setStyleSheet(f'color: {sec_c}; background: transparent;')
        l2.addWidget(d2)

        r2 = QHBoxLayout()
        self.btnUnbindTotp = PushButton(FIF.DELETE, '解除绑定动态口令', c2)
        self.btnUnbindTotp.clicked.connect(self._on_unbind_totp_clicked)
        r2.addWidget(self.btnUnbindTotp)
        r2.addStretch(1)
        l2.addLayout(r2)

        self.lblUnbindTotpRes = CaptionLabel('', c2)
        self.lblUnbindTotpRes.setWordWrap(True)
        self.lblUnbindTotpRes.setStyleSheet(f'color: {sec_c}; background: transparent;')
        l2.addWidget(self.lblUnbindTotpRes)
        lay.addWidget(c2)

        # 帮助信息
        help_lbl = CaptionLabel(
            'WebVPN 地址：https://webvpn.stu.edu.cn  ·  网络与信息中心值班电邮：stunic@stu.edu.cn  ·  电话：0754-86503400 转 1',
            page,
        )
        help_lbl.setWordWrap(True)
        help_lbl.setStyleSheet(f'color: {sec_c}; background: transparent;')
        lay.addWidget(help_lbl)
        lay.addStretch(1)
        return page

    def _render_vpn_status(self, data: dict):
        self.lblVpnStatus.setText(data.get('status_text') or '未获取到状态信息')
        if data.get('hints'):
            self.lblVpnHint.setText('\n'.join(data['hints']))
        exp = data.get('expiry') or ''
        activated, expired = classify_vpn_status(data)
        if exp and not expired:
            self.pillVpnExpiry.set_state(f'有效期至 {exp}', 'success')
        elif exp and expired:
            self.pillVpnExpiry.set_state(f'已过期 · {exp}', 'warning')
        elif activated is True:
            self.pillVpnExpiry.set_state('已开通', 'success')
        elif activated is False:
            self.pillVpnExpiry.set_state('未激活', 'warning')
        else:
            self.pillVpnExpiry.set_state('待开通 / 未知', 'info')

    def refresh_vpn_status(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        self._run_service_call(
            '查询 WebVPN 状态',
            lambda oid: self._service_client().fetch_vpn_status(oid),
            self._render_vpn_status,
            channel='vpn_status',
            dedup=True,
            disable_widgets=(getattr(self, 'btnRefreshVpn', None),),
        )

    def _on_apply_vpn_clicked(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        if not FramelessDialog.show_confirm(
            '确认办理 WebVPN 业务',
            '确定执行「开通 / 延长有效期 / 解绑手机号」操作吗？提交后请稍等数秒。',
            self,
        ):
            return
        self.btnApplyVpn.setEnabled(False)

        def _ok(res):
            self.btnApplyVpn.setEnabled(True)
            ok, msg, parsed = res
            self._render_vpn_status(parsed)
            if ok:
                show_toast('success', 'WebVPN 业务已办理', msg[:120], duration=4000, parent=self._toast_host(), logger=self.plugin.api.logger)
            else:
                show_toast('warning', 'WebVPN 业务提示', msg[:120], duration=4000, parent=self._toast_host(), logger=self.plugin.api.logger)

        def _err(e):
            self.btnApplyVpn.setEnabled(True)
            show_toast('error', '办理失败', str(e), parent=self._toast_host(), logger=self.plugin.api.logger)

        self._run_service_call('办理 WebVPN 业务', lambda oid: self._service_client().apply_or_extend_vpn(oid), _ok, _err)

    def _on_unbind_totp_clicked(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        if not FramelessDialog.show_confirm(
            '确认解绑动态口令',
            '确定要解除绑定 WebVPN 动态口令吗？\n'
            '该操作耗时约 10 秒，解绑后当前 TOTP 密钥将失效，需重新扫码绑定。',
            self,
            ok_text='确认解绑',
            tone='danger',
        ):
            return
        self.btnUnbindTotp.setEnabled(False)
        self.lblUnbindTotpRes.setText('正在与服务器通讯，预计需要 10 秒左右，请耐心等待…')

        def _ok(res):
            self.btnUnbindTotp.setEnabled(True)
            ok, msg = res
            self.lblUnbindTotpRes.setText(msg)
            if ok:
                show_toast('success', '动态口令解绑', msg[:120], duration=4500, parent=self._toast_host(), logger=self.plugin.api.logger)
            else:
                show_toast('warning', '解绑提示', msg[:120], duration=4500, parent=self._toast_host(), logger=self.plugin.api.logger)

        def _err(e):
            self.btnUnbindTotp.setEnabled(True)
            self.lblUnbindTotpRes.setText(f'解绑失败: {e}')
            show_toast('error', '解绑失败', str(e), parent=self._toast_host(), logger=self.plugin.api.logger)

        self._run_service_call('解绑 VPN 动态口令', lambda oid: self._service_client().unbind_vpn_totp(oid), _ok, _err)

    # ── UI 构建：Tab 4 无线 MAC 绑定 ──

    def _build_mac_page(self, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)

        self.macNoticeCard = CardWidget(page)
        nl = QVBoxLayout(self.macNoticeCard)
        nl.setContentsMargins(14, 10, 14, 10)
        self.lblMacNotice = CaptionLabel('正在加载无线 MAC 绑定须知…', self.macNoticeCard)
        self.lblMacNotice.setWordWrap(True)
        self.lblMacNotice.setStyleSheet(f'color: {sec_c}; background: transparent;')
        nl.addWidget(self.lblMacNotice)
        lay.addWidget(self.macNoticeCard)

        bar = QHBoxLayout()
        bar.setSpacing(8)
        self.pillMacCount = StatusPill('已绑定 0 台', 'info', page)
        self.btnDormWifi = PushButton(FIF.WIFI, '宿舍 Wi-Fi 管理', page)
        self.btnDormWifi.setVisible(False)
        self.btnDormWifi.clicked.connect(self._open_dorm_wifi_dialog)
        btn_ref = PushButton(FIF.SYNC, '刷新列表', page)
        btn_ref.clicked.connect(self.refresh_mac_list)
        self.btnRefreshMac = btn_ref
        btn_add = PrimaryPushButton(FIF.ADD, '新增 MAC 绑定', page)
        btn_add.clicked.connect(self._open_add_mac_dialog)

        bar.addWidget(self.pillMacCount)
        bar.addStretch(1)
        bar.addWidget(self.btnDormWifi)
        bar.addWidget(btn_ref)
        bar.addWidget(btn_add)
        lay.addLayout(bar)

        self.tblMac = TableWidget(page)
        self.tblMac.setColumnCount(5)
        self.tblMac.setHorizontalHeaderLabels(['MAC 地址', '备注', '有效期', '最近登录 / 创建时间', '操作'])
        self.tblMac.verticalHeader().setVisible(False)
        self.tblMac.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tblMac.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tblMac.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tblMac.setBorderVisible(True)
        self.tblMac.setBorderRadius(8)
        configure_table_columns(self.tblMac, 1, {0: 148, 2: 112, 3: 148, 4: 84})
        install_row_hover(self.tblMac)
        lay.addWidget(self.tblMac, 1)
        return page

    def refresh_mac_list(self):
        _, _, openid = self._current_acc()
        if not openid:
            return

        def _ok(data: dict):
            self._mac_checkin = bool(data.get('checkin', False))
            self.btnDormWifi.setVisible(self._mac_checkin)
            notice = data.get('notice') or ''
            self.lblMacNotice.setText(notice or '目前一个校园网账号最多关联 4 个无线 MAC 地址，删除后请断开 Wi-Fi 等待 5 分钟再重连。')
            items = data.get('items') or []
            self._mac_items = list(items)
            self.pillMacCount.set_state(f'已绑定 {len(items)} 台', 'info' if items else 'muted')

            self.tblMac.setUpdatesEnabled(False)
            try:
                self.tblMac.setRowCount(len(items))
                for idx, item in enumerate(items):
                    self.tblMac.setRowHeight(idx, 38)
                    self.tblMac.setItem(idx, 0, QTableWidgetItem(str(item.get('mac') or '')))
                    self.tblMac.setItem(idx, 1, QTableWidgetItem(str(item.get('remark') or '无')))
                    self.tblMac.setItem(idx, 2, QTableWidgetItem(str(item.get('expireTime') or '-')))
                    time_txt = str(item.get('createTime') or '') or format_epoch_ms(item.get('lastLogin')) or '-'
                    self.tblMac.setItem(idx, 3, QTableWidgetItem(time_txt))

                    cell = QWidget(self.tblMac)
                    cell.setStyleSheet('background: transparent;')
                    cl = QHBoxLayout(cell)
                    cl.setContentsMargins(6, 2, 6, 2)
                    cl.setAlignment(Qt.AlignCenter)
                    btn_del = PushButton('删除', cell)
                    btn_del.setFixedHeight(26)
                    btn_del.clicked.connect(lambda _c=False, it=item: self._on_delete_mac(it))
                    cl.addWidget(btn_del)
                    self.tblMac.setCellWidget(idx, 4, cell)
            finally:
                self.tblMac.setUpdatesEnabled(True)

        self._run_service_call(
            '加载无线 MAC 列表',
            lambda oid: self._service_client().fetch_mac_data(oid),
            _ok,
            channel='mac_list',
            dedup=True,
            disable_widgets=(getattr(self, 'btnRefreshMac', None),),
        )

    def _open_add_mac_dialog(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        dlg = AddMacDialog(self._service_client(), openid, logger=self.plugin.api.logger, parent=self)
        if dlg.exec() == QDialog.Accepted:
            self.refresh_mac_list()

    def _on_delete_mac(self, item: dict):
        _, _, openid = self._current_acc()
        if not openid:
            return
        mac_str = str(item.get('mac') or '')
        if not FramelessDialog.show_confirm(
            '确认删除 MAC 绑定',
            f'确定要删除终端 {mac_str} 的 MAC 绑定吗？\n删除后需断开 Wi-Fi 等待约 5 分钟再重新连接。',
            self,
            ok_text='删除',
            tone='danger',
        ):
            return

        def _ok(res):
            ok, msg = res
            if ok:
                show_toast('success', '删除成功', msg, parent=self._toast_host(), logger=self.plugin.api.logger)
                self.refresh_mac_list()
            else:
                show_toast('warning', '删除失败', msg, parent=self._toast_host(), logger=self.plugin.api.logger)

        self._run_service_call(
            '删除 MAC 绑定',
            lambda oid: self._service_client().delete_mac(oid, item),
            _ok,
        )

    def _open_dorm_wifi_dialog(self):
        import weakref

        _, _, openid = self._current_acc()
        if not openid:
            return
        existing = getattr(self, '_dorm_wifi_dlg', None)
        if existing is not None:
            try:
                if existing.isVisible():
                    if existing.isMinimized():
                        existing.showNormal()
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._dorm_wifi_dlg = None
        dlg = DormWifiDialog(self._service_client(), openid, logger=self.plugin.api.logger, parent=self)
        self._dorm_wifi_dlg = dlg
        weak_self = weakref.ref(self)

        def _clear_ref(*_a, d=dlg, ws=weak_self):
            inst = ws()
            if inst is not None and getattr(inst, '_dorm_wifi_dlg', None) is d:
                inst._dorm_wifi_dlg = None

        dlg.finished.connect(_clear_ref)
        dlg.destroyed.connect(_clear_ref)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()


# =========================================================================
# 新手引导第 2 步（WebVPN）内嵌汕大服务号 WebVPN 业务操作区
# =========================================================================


class WebVPNServiceGuideWidget(QWidget):
    """嵌入主程序「新手引导」第 2 步（WebVPN）的汕大服务号 WebVPN 业务控件。"""

    def __init__(self, plugin, context: dict, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._context = context or {}
        self._disposed = False
        self._busy = False
        self._last_vpn_data: Optional[dict] = None
        self._last_queried_sig: Optional[tuple[str, str]] = None
        self._last_error: str = ''

        self.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        self.lblDesc = CaptionLabel(
            '自动绑定汕大服务号，可在此直接检测 WebVPN 是否已激活、一键开通/延期，'
            '或解除过去的 2FA 动态口令绑定（便于重新登录获取数盾密钥）。',
            self,
        )
        self.lblDesc.setWordWrap(True)
        lay.addWidget(self.lblDesc)

        self.statusBox = QWidget(self)
        self.statusBox.setObjectName('serviceVpnGuideStatusBox')
        self.statusBox.setAttribute(Qt.WA_StyledBackground, True)
        sb_lay = QVBoxLayout(self.statusBox)
        sb_lay.setContentsMargins(12, 8, 12, 8)
        sb_lay.setSpacing(8)

        # Row 1: WebVPN 激活状态 + 刷新 + 激活 / 延期按钮
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)
        lbl_vpn = BodyLabel('WebVPN 状态', self.statusBox)
        lbl_vpn.setFixedWidth(92)
        self.pillVpnState = StatusPill('待检测', 'muted', self.statusBox)
        self.btnRefreshVpn = PushButton(FIF.SYNC, '刷新状态', self.statusBox)
        self.btnRefreshVpn.clicked.connect(self.refresh_vpn_status)
        self.btnActivateVpn = PrimaryPushButton(FIF.VPN, '立即激活 WebVPN', self.statusBox)
        self.btnActivateVpn.setMinimumWidth(132)
        self.btnActivateVpn.clicked.connect(self._on_activate_or_extend_clicked)
        self.btnExtendVpn = PushButton(FIF.VPN, '延期 / 解绑手机', self.statusBox)
        self.btnExtendVpn.setMinimumWidth(124)
        self.btnExtendVpn.setVisible(False)
        self.btnExtendVpn.clicked.connect(self._on_activate_or_extend_clicked)
        row1.addWidget(lbl_vpn)
        row1.addWidget(self.pillVpnState)
        row1.addStretch(1)
        row1.addWidget(self.btnRefreshVpn)
        row1.addWidget(self.btnActivateVpn)
        row1.addWidget(self.btnExtendVpn)
        sb_lay.addLayout(row1)

        self.lblVpnDetail = CaptionLabel('', self.statusBox)
        self.lblVpnDetail.setWordWrap(True)
        sb_lay.addWidget(self.lblVpnDetail)

        sb_lay.addWidget(HorizontalSeparator(self.statusBox))

        # Row 2: 解绑 2FA 动态口令（数盾）
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(8)
        lbl_totp = BodyLabel('2FA 动态口令', self.statusBox)
        lbl_totp.setFixedWidth(92)
        self.lblUnbindHint = CaptionLabel(
            '若过去已绑定过数盾导致无法查看二维码，可先解绑再重新登录获取新密钥（约 10 秒）',
            self.statusBox,
        )
        self.lblUnbindHint.setWordWrap(True)
        self.btnUnbindTotp = PushButton(FIF.DELETE, '解绑 2FA 动态口令', self.statusBox)
        self.btnUnbindTotp.setMinimumWidth(136)
        self.btnUnbindTotp.clicked.connect(self._on_unbind_totp_clicked)
        row2.addWidget(lbl_totp)
        row2.addWidget(self.lblUnbindHint, 1)
        row2.addWidget(self.btnUnbindTotp)
        sb_lay.addLayout(row2)

        self.lblUnbindResult = CaptionLabel('', self.statusBox)
        self.lblUnbindResult.setWordWrap(True)
        self.lblUnbindResult.setVisible(False)
        sb_lay.addWidget(self.lblUnbindResult)

        lay.addWidget(self.statusBox)

        self.refresh_theme()
        self.refresh_state()

    def _service_client(self):
        return getattr(self.plugin, 'service_client', None) or getattr(self.plugin, 'client', None)

    def _toast_parent(self):
        return self._context.get('guide') or self.window() or self

    def _logger(self):
        return getattr(getattr(self.plugin, 'api', None), 'logger', None)

    def _notify_state_changed(self):
        cb = self._context.get('on_state_changed')
        if callable(cb) and not self._disposed:
            try:
                cb()
            except Exception:
                pass

    def _resolve_creds(self) -> tuple[str, str, bool]:
        """解析可用汕大账号凭据，返回 (name, pwd, is_saved)。"""
        getter = self._context.get('get_step_credentials')
        if callable(getter):
            try:
                res = getter()
                if isinstance(res, tuple) and len(res) >= 3:
                    return str(res[0] or '').strip(), str(res[1] or ''), bool(res[2])
                if isinstance(res, tuple) and len(res) >= 2:
                    n, p = str(res[0] or '').strip(), str(res[1] or '')
                    return n, p, bool(n and p)
            except Exception:
                pass
        acc_getter = getattr(self.plugin, 'get_current_account', None)
        if callable(acc_getter):
            try:
                acc = acc_getter()
                if isinstance(acc, dict):
                    n = str(acc.get('name') or '').strip()
                    p = str(acc.get('pwd') or '')
                    return n, p, bool(n and p)
            except Exception:
                pass
        return '', '', False

    @staticmethod
    def _cred_sig(name: str, pwd: str) -> tuple[str, str]:
        clean = str(name or '').strip().lower()
        h = hashlib.sha256(pwd.encode('utf-8')).hexdigest() if pwd else ''
        return clean, h

    def _is_cached_bound(self, name: str) -> bool:
        cache = getattr(self.plugin, '_service_login_cache', None)
        if not isinstance(cache, dict):
            cache = getattr(self.plugin, '_login_cache', None)
        return bool(isinstance(cache, dict) and cache.get('name') == name and cache.get('ok'))

    def _mark_bound_cache(self, name: str, ok: bool):
        val = {'name': name, 'ok': bool(ok), 'ts': time.time()}
        if hasattr(self.plugin, '_service_login_cache'):
            self.plugin._service_login_cache = val
        if hasattr(self.plugin, '_login_cache'):
            self.plugin._login_cache = val

    # ── 生命周期 ──

    def on_enter(self):
        if self._disposed:
            return
        self.refresh_state()
        name, pwd, is_saved = self._resolve_creds()
        if name and pwd and is_saved and not self._busy:
            sig = self._cred_sig(name, pwd)
            if sig != self._last_queried_sig or self._last_vpn_data is None:
                self.refresh_vpn_status()

    def on_leave(self):
        return

    def cleanup(self):
        self._disposed = True

    def refresh_theme(self):
        p = theme_palette()
        self.statusBox.setStyleSheet(
            f"#serviceVpnGuideStatusBox {{ background: {p['surface']}; "
            f"border: 1px solid {p['surface_border']}; border-radius: 8px; }}"
        )
        sec_c = str(p['subtext'])
        for lbl in (self.lblDesc, self.lblVpnDetail, self.lblUnbindHint, self.lblUnbindResult):
            lbl.setStyleSheet(f'color: {sec_c}; background: transparent;')
        self.pillVpnState.refresh_theme()

    # ── 状态展示与对外徽章 ──

    def get_header_status(self) -> tuple[str, str]:
        if self._busy:
            return '正在处理…', 'info'
        if isinstance(self._last_vpn_data, dict):
            activated, expired = classify_vpn_status(self._last_vpn_data)
            exp = str(self._last_vpn_data.get('expiry') or '').strip()
            if activated is True:
                return (f'已激活 · 有效期至 {exp}' if exp else '已激活'), 'success'
            if expired:
                return (f'已过期 · {exp}' if exp else '已过期'), 'warning'
            if activated is False:
                return '未激活', 'warning'
            return '待开通 / 未知', 'info'
        if self._last_error:
            return '查询失败', 'error'
        name, pwd, _ = self._resolve_creds()
        if not name or not pwd:
            return '待填写账号密码', 'muted'
        return '待检测', 'muted'

    def _set_buttons_enabled(self, enabled: bool):
        for btn in (self.btnRefreshVpn, self.btnActivateVpn, self.btnExtendVpn, self.btnUnbindTotp):
            btn.setEnabled(bool(enabled))

    def _render_ui(self):
        name, pwd, is_saved = self._resolve_creds()
        has_creds = bool(name and pwd)

        if self._busy:
            self._set_buttons_enabled(False)
            return

        if isinstance(self._last_vpn_data, dict):
            data = self._last_vpn_data
            activated, expired = classify_vpn_status(data)
            exp = str(data.get('expiry') or '').strip()
            status_text = str(data.get('status_text') or '').strip()
            hints = [str(x).strip() for x in (data.get('hints') or []) if str(x).strip()]

            if activated is True:
                self.pillVpnState.set_state(
                    f'已激活 · 有效期至 {exp}' if exp else '已激活', 'success'
                )
                self.btnActivateVpn.setVisible(False)
                self.btnExtendVpn.setVisible(True)
            elif expired:
                self.pillVpnState.set_state(
                    f'已过期 · {exp}' if exp else '已过期', 'warning'
                )
                self.btnActivateVpn.setText('重新激活 WebVPN')
                self.btnActivateVpn.setVisible(True)
                self.btnExtendVpn.setVisible(False)
            elif activated is False:
                self.pillVpnState.set_state('未激活', 'warning')
                self.btnActivateVpn.setText('立即激活 WebVPN')
                self.btnActivateVpn.setVisible(True)
                self.btnExtendVpn.setVisible(False)
            else:
                self.pillVpnState.set_state('待开通 / 未知', 'info')
                self.btnActivateVpn.setText('激活 / 开通 WebVPN')
                self.btnActivateVpn.setVisible(True)
                self.btnExtendVpn.setVisible(False)

            detail_parts = []
            if status_text:
                detail_parts.append(status_text)
            if hints:
                detail_parts.append(' '.join(hints))
            self.lblVpnDetail.setText('\n'.join(detail_parts) or f'当前账号：{name}')
            self._set_buttons_enabled(has_creds)
            return

        if self._last_error:
            self.pillVpnState.set_state('查询失败', 'error')
            self.lblVpnDetail.setText(self._last_error)
            self.btnActivateVpn.setText('立即激活 WebVPN')
            self.btnActivateVpn.setVisible(True)
            self.btnExtendVpn.setVisible(False)
            self._set_buttons_enabled(has_creds)
            return

        if not has_creds:
            self.pillVpnState.set_state('待填写账号密码', 'muted')
            self.lblVpnDetail.setText('请先在第 1 步「校园网账号」或上方「用户名 / 密码」填写完整学号与密码。')
            self.btnActivateVpn.setText('立即激活 WebVPN')
            self.btnActivateVpn.setVisible(True)
            self.btnExtendVpn.setVisible(False)
            self._set_buttons_enabled(True)
            return

        self.pillVpnState.set_state('待检测', 'muted')
        if is_saved:
            detail_txt = f'将使用账号 {name} 自动绑定汕大服务号并检测 WebVPN 激活状态。'
        else:
            detail_txt = (
                f'已识别上方输入的账号 {name}，点击「刷新状态」即可自动绑定并检测 WebVPN 状态。'
            )
        try:
            api = getattr(self.plugin, 'api', None)
            pst = api.get_proxy_status() if api is not None and callable(getattr(api, 'get_proxy_status', None)) else None
            if pst is not None and pst.tun_running and not pst.twfid_valid:
                detail_txt += '（检测到 TUN 代理已开启但 WebVPN 尚未登录，如查询失败请先暂时关闭 TUN）'
        except Exception:
            pass
        self.lblVpnDetail.setText(detail_txt)
        self.btnActivateVpn.setText('立即激活 WebVPN')
        self.btnActivateVpn.setVisible(True)
        self.btnExtendVpn.setVisible(False)
        self._set_buttons_enabled(True)

    def refresh_state(self):
        if self._disposed:
            return
        name, pwd, _is_saved = self._resolve_creds()
        sig = self._cred_sig(name, pwd) if (name and pwd) else None
        if sig != self._last_queried_sig:
            self._last_vpn_data = None
            self._last_error = ''
            self.lblUnbindResult.setText('')
            self.lblUnbindResult.setVisible(False)
        self._render_ui()

    # ── 服务号异步操作（自动绑定） ──

    def _run_service_action(self, label: str, fn_with_openid, on_ok, on_err=None):
        if self._disposed or self._busy:
            return
        name, pwd, _is_saved = self._resolve_creds()
        if not name or not pwd:
            show_toast(
                'warning',
                '缺少账号或密码',
                '请先在第 1 步「校园网账号」或上方填写完整的学号与密码',
                parent=self._toast_parent(),
                logger=self._logger(),
            )
            return
        client = self._service_client()
        if client is None:
            show_toast('error', f'{label}失败', '服务号客户端未初始化', parent=self._toast_parent(), logger=self._logger())
            return

        sig = self._cred_sig(name, pwd)
        ensure_first = not self._is_cached_bound(name)
        self._busy = True
        self._set_buttons_enabled(False)
        self._notify_state_changed()

        def _task():
            return call_with_auto_bind(client, name, pwd, fn_with_openid, ensure_first=ensure_first)

        def _done(res):
            self._busy = False
            if self._disposed:
                return
            try:
                if isinstance(res, Exception):
                    if is_unbound_service_error(res):
                        self._mark_bound_cache(name, False)
                    if callable(on_err):
                        on_err(res)
                    else:
                        show_toast('error', f'{label}失败', str(res), parent=self._toast_parent(), logger=self._logger())
                else:
                    self._mark_bound_cache(name, True)
                    self._last_queried_sig = sig
                    on_ok(res)
                self._render_ui()
                self._notify_state_changed()
            except RuntimeError:
                pass

        run_bg(_task, label, _done)

    def refresh_vpn_status(self):
        name, pwd, _ = self._resolve_creds()
        if name and pwd and not self._busy:
            self.pillVpnState.set_state('查询中…', 'info')
            self.lblVpnDetail.setText(f'正在为账号 {name} 自动绑定汕大服务号并查询 WebVPN 状态…')

        def _ok(data: dict):
            self._last_vpn_data = data
            self._last_error = ''

        def _err(e: Exception):
            self._last_vpn_data = None
            self._last_error = f'查询失败：{e}'
            show_toast('error', '查询 WebVPN 状态失败', str(e), parent=self._toast_parent(), logger=self._logger())

        self._run_service_action(
            '引导页查询 WebVPN 状态',
            lambda oid: self._service_client().fetch_vpn_status(oid),
            _ok,
            _err,
        )

    def _on_activate_or_extend_clicked(self):
        name, pwd, _ = self._resolve_creds()
        if not name or not pwd:
            show_toast(
                'warning',
                '缺少账号或密码',
                '请先在第 1 步「校园网账号」或上方填写完整的学号与密码',
                parent=self._toast_parent(),
                logger=self._logger(),
            )
            return
        activated, expired = classify_vpn_status(self._last_vpn_data)
        if activated is False and not expired:
            dlg_title = '确认激活 WebVPN'
            dlg_body = f'确定通过汕大服务号为账号 {name} 立即开通 / 激活 WebVPN 服务吗？提交后请稍等数秒。'
        else:
            dlg_title = '确认办理 WebVPN 业务'
            dlg_body = f'确定为账号 {name} 执行「开通 / 延长有效期 / 解绑手机号」操作吗？提交后请稍等数秒。'
        if not FramelessDialog.show_confirm(dlg_title, dlg_body, self._toast_parent()):
            return

        def _ok(res):
            ok, msg, parsed = res
            self._last_vpn_data = parsed
            self._last_error = ''
            if ok:
                show_toast('success', 'WebVPN 业务已办理', msg[:120], duration=4000, parent=self._toast_parent(), logger=self._logger())
            else:
                show_toast('warning', 'WebVPN 业务提示', msg[:120], duration=4000, parent=self._toast_parent(), logger=self._logger())

        def _err(e: Exception):
            self._last_error = f'办理失败：{e}'
            show_toast('error', '办理 WebVPN 失败', str(e), parent=self._toast_parent(), logger=self._logger())

        self._run_service_action(
            '引导页办理 WebVPN 业务',
            lambda oid: self._service_client().apply_or_extend_vpn(oid),
            _ok,
            _err,
        )

    def _on_unbind_totp_clicked(self):
        name, pwd, _ = self._resolve_creds()
        if not name or not pwd:
            show_toast(
                'warning',
                '缺少账号或密码',
                '请先在第 1 步「校园网账号」或上方填写完整的学号与密码',
                parent=self._toast_parent(),
                logger=self._logger(),
            )
            return
        if not FramelessDialog.show_confirm(
            '确认解绑 2FA 动态口令',
            f'确定要解除账号 {name} 过去的 WebVPN 动态口令（数盾 2FA）绑定吗？\n'
            '该操作耗时约 10 秒，解绑后原有动态口令将失效，下次登录 WebVPN 可重新扫码获取新密钥。',
            self._toast_parent(),
            ok_text='确认解绑',
            tone='danger',
        ):
            return
        self.lblUnbindResult.setText('正在与服务器通讯，预计需要 10 秒左右，请耐心等待…')
        self.lblUnbindResult.setVisible(True)

        def _ok(res):
            ok, msg = res
            self.lblUnbindResult.setText(msg)
            self.lblUnbindResult.setVisible(True)
            if ok:
                show_toast('success', '2FA 动态口令已解绑', msg[:120], duration=4500, parent=self._toast_parent(), logger=self._logger())
            else:
                show_toast('warning', '解绑提示', msg[:120], duration=4500, parent=self._toast_parent(), logger=self._logger())

        def _err(e: Exception):
            self.lblUnbindResult.setText(f'解绑失败：{e}')
            self.lblUnbindResult.setVisible(True)
            show_toast('error', '解绑动态口令失败', str(e), parent=self._toast_parent(), logger=self._logger())

        self._run_service_action(
            '引导页解绑 WebVPN 动态口令',
            lambda oid: self._service_client().unbind_vpn_totp(oid),
            _ok,
            _err,
        )

    def open_full_service_panel(self):
        name, pwd, is_saved = self._resolve_creds()
        if name and pwd and not is_saved:
            save_creds = self._context.get('save_step_credentials')
            if callable(save_creds):
                try:
                    save_creds()
                except Exception:
                    pass
        fn = getattr(self.plugin, 'show_panel', None)
        if callable(fn):
            fn('service', service_tab='vpn')


# =========================================================================
# 插件主入口（类名固定为 Plugin）
# =========================================================================




WechatServiceDialog = ServicePageWidget
