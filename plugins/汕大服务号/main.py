"""汕大服务号插件 — 全原生 Fluent 界面操作（一卡通、流量包、WebVPN 业务、无线 MAC 绑定）。"""

from __future__ import annotations

import base64
import ctypes
import datetime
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
from ui.components.settings_cards import StatusPill, theme_palette

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

PLUGIN_NAME = '汕大服务号插件'
PLUGIN_VERSION = '2.0.0'
PLUGIN_AUTHOR = 'tiosa'
PLUGIN_PATH = Path(__file__).parent

# 使用与主程序一致的标识
hook = pluggy.HookimplMarker("toudawifi")  # 不能变动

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

    btn = soup.find('input', attrs={'type': 'submit'})
    btn_name = str(btn.get('name') or '') if btn is not None else ''
    btn_val = str(btn.get('value') or '') if btn is not None else ''

    return {
        'status_text': status_text,
        'expiry': expiry,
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
        self.session = requests.Session()
        self.session.trust_env = True
        self.session.verify = False
        self.session.headers.update({'User-Agent': _WECHAT_UA})
        self._mac_auth: dict = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}

    def close(self):
        with self._lock:
            try:
                self.session.close()
            except Exception:
                pass

    def _request_proxies(self) -> Optional[dict]:
        """校外代理模式下若本地代理已监听且未开启 TUN，显式走本地代理端口。"""
        api = self.api
        if api is None:
            return None
        try:
            env = api.get_network_env() if callable(getattr(api, 'get_network_env', None)) else {}
            if not env.get('in_proxy_mode'):
                return None
            pst = api.get_proxy_status() if callable(getattr(api, 'get_proxy_status', None)) else None
            if pst is None or pst.tun_running:
                return None
            if (pst.proxy_running or pst.is_effective) and pst.proxy_addr:
                addr = pst.proxy_addr
                if not addr.startswith(('http://', 'https://')):
                    addr = f'http://{addr}'
                return {'http': addr, 'https': addr}
        except Exception:
            pass
        return None

    def _req(self, method: str, url: str, *, timeout: float = 12.0, **kwargs):
        if 'proxies' not in kwargs:
            px = self._request_proxies()
            if px is not None:
                kwargs['proxies'] = px
        return self.session.request(method, url, timeout=timeout, **kwargs)

    @staticmethod
    def _check_bound_response(resp):
        final_url = str(getattr(resp, 'url', '') or '')
        if 'open.weixin.qq.com' in final_url or 'oauth_openid_ldap' in final_url:
            raise WechatServiceError('账号尚未绑定汕大服务号或登录态已失效，请先绑定账号。')
        if resp.status_code != 200:
            raise WechatServiceError(f'服务号返回异常状态码 HTTP {resp.status_code}')
        text = resp.text or ''
        if 'error.aspx' in final_url.lower() and '账号错误' in text:
            raise WechatServiceError('服务号会话已过期或账号未绑定，请重新绑定或刷新重试。')

    # ── 账号绑定与登录态 ──

    def check_login(self, name: str) -> bool:
        openid = encode_openid(name)
        if not openid:
            return False
        with self._lock:
            r = self._req(
                'GET',
                f'{WECHAT_BASE}/wechat/login/login?source_type=dorm_information&openid={openid}',
                timeout=5,
            )
            return r.status_code == 200 and ('登录' not in (r.text or ''))

    def bind_account(self, name: str, pwd: str) -> tuple[bool, str]:
        openid = encode_openid(name)
        if not openid or not pwd:
            return False, '请先配置校园网或 WebVPN 账号与密码'
        with self._lock:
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
            ok = r.status_code == 200 and ('成功' in (r.text or ''))
            if ok:
                self._mac_auth = {'openid': '', 'username': '', 'checkin': False, 'authorization': ''}
                return True, '绑定成功'
            return False, '绑定失败，请检查账号或密码'

    def unbind_account(self, name: str) -> tuple[bool, str]:
        openid = encode_openid(name)
        if not openid:
            return False, '当前账号为空'
        url = f'{WECHAT_BASE}/wechat/ldap_openid_ok.aspx?openid={openid}'
        with self._lock:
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
        with self._lock:
            self._bootstrap_smartcard_locked(openid)
            r = self._req('GET', f'{WECHAT_BASE}/wechat/smartcard/Smartcard_cardbalance', timeout=10)
            self._check_bound_response(r)
            return parse_smartcard_balance(r.text)

    def fetch_smartcard_transactions(
        self, openid: str, start_date: datetime.date, end_date: datetime.date
    ) -> dict:
        with self._lock:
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
        with self._lock:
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
        with self._lock:
            r = self._req('GET', f'{WECHAT_BASE}/wechat/llb/list_llb?openid={openid}', timeout=10)
            self._check_bound_response(r)
            return parse_llb_page(r.text)

    def buy_llb_package(self, openid: str, llb_type: str) -> tuple[bool, str]:
        val = str(llb_type or '').strip()
        if not val:
            return False, '请先选择要购买的流量包'
        list_url = f'{WECHAT_BASE}/wechat/llb/list_llb?openid={openid}'
        buy_url = f'{WECHAT_BASE}/wechat/llb/buy_llb'
        with self._lock:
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
        with self._lock:
            r = self._post_netms_button_locked(
                openid, 'btn_vpn', '2.VPN业务【申请、延期、解绑手机号】'
            )
            return parse_vpn_status_page(r.text)

    def apply_or_extend_vpn(self, openid: str) -> tuple[bool, str, dict]:
        with self._lock:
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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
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
        with self._lock:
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

        warn_card = CardWidget(body)
        wl = QVBoxLayout(warn_card)
        wl.setContentsMargins(14, 10, 14, 10)
        wl.setSpacing(4)
        w_title = StrongBodyLabel('高风险操作提示', warn_card)
        w_title.setStyleSheet('color: #e11d48; background: transparent;')
        w_desc = CaptionLabel(
            '提交挂失后一卡通将立即冻结消费功能，请确认卡片确已遗失后再输入查询密码执行挂失。',
            warn_card,
        )
        w_desc.setWordWrap(True)
        w_desc.setStyleSheet(f'color: {sec}; background: transparent;')
        wl.addWidget(w_title)
        wl.addWidget(w_desc)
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

    def _on_mac_changed(self, txt: str):
        _, _text, sec, _border = _theme_colors()
        if not txt.strip():
            self.lblMacHint.setText('请输入 12 位十六进制 MAC 地址')
            self.lblMacHint.setStyleSheet(f'color: {sec}; background: transparent;')
            return
        norm = normalize_mac(txt)
        if norm:
            self.lblMacHint.setText(f'格式有效，将提交：{norm}')
            self.lblMacHint.setStyleSheet('color: #10b981; background: transparent;')
        else:
            self.lblMacHint.setText('格式有误，请输入 12 位十六进制地址（如 aa:bb:cc:dd:ee:ff）')
            self.lblMacHint.setStyleSheet('color: #e11d48; background: transparent;')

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
        super().__init__(parent, resizable=True)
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
        ap_card = CardWidget(body)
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
        cli_card = CardWidget(body)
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
        card = CardWidget(self.ssidContainer)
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
            lambda _c=False, it=item, es=edit_ssid, ep=edit_pwd: self._save_ssid(it, es.text(), ep.text())
        )
        form.addWidget(edit_ssid, 1)
        form.addWidget(edit_pwd, 1)
        form.addWidget(btn_save)
        lay.addLayout(form)
        self.ssidLayout.addWidget(card)

    def _toggle_ssid(self, item: dict, sw: SwitchButton):
        def _done(res):
            if self._disposed:
                return
            try:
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

    def _save_ssid(self, item: dict, ssid: str, pwd: str):
        payload = dict(item)
        payload['ssid'] = ssid.strip()
        payload['pwd'] = pwd

        def _done(res):
            if self._disposed:
                return
            try:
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


class WechatServiceDialog(FramelessDialog):
    """汕大服务号全原生 Fluent 操作窗口（一卡通 / 流量包 / WebVPN / 无线 MAC）。"""

    _TAB_KEYS = ('smartcard', 'llb', 'vpn', 'mac')

    def __init__(self, plugin: 'Plugin', initial_tab: str = 'smartcard', parent=None):
        super().__init__(parent, resizable=True)
        self.plugin = plugin
        self._disposed = False
        self._busy_count = 0
        self._bound = False
        self._loaded_tabs: set[str] = set()
        self._current_tab = initial_tab if initial_tab in self._TAB_KEYS else 'smartcard'
        self._llb_group: Optional[QButtonGroup] = None
        self._llb_radios: list[tuple[RadioButton, dict]] = []
        self._mac_checkin = False
        self._mac_items: list[dict] = []

        self.setWindowTitle('汕大服务号')
        self._title_label.setText('汕大服务号 · 校园服务中心')

        _, text_c, sec_c, _border = _theme_colors()

        root = QWidget(self._outer)
        root.setStyleSheet('background: transparent;')
        root_lay = QVBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(10)

        # ── 顶部账号与绑定状态栏 ──
        acc_card = CardWidget(root)
        acc_lay = QHBoxLayout(acc_card)
        acc_lay.setContentsMargins(14, 10, 14, 10)
        acc_lay.setSpacing(10)

        self.lblAccount = StrongBodyLabel('当前账号: -', acc_card)
        self.pillBind = StatusPill('检测中…', 'muted', acc_card)
        self.btnBindAction = PrimaryPushButton(FIF.LINK, '绑定账号', acc_card)
        self.btnBindAction.clicked.connect(self._on_bind_action_clicked)
        self.btnCheckBind = PushButton(FIF.SYNC, '刷新状态', acc_card)
        self.btnCheckBind.clicked.connect(self.refresh_binding_state)

        acc_lay.addWidget(self.lblAccount)
        acc_lay.addWidget(self.pillBind)
        acc_lay.addStretch(1)
        acc_lay.addWidget(self.btnBindAction)
        acc_lay.addWidget(self.btnCheckBind)
        root_lay.addWidget(acc_card)

        # 轻量顶部加载进度条
        self.progressBar = IndeterminateProgressBar(root)
        self.progressBar.setFixedHeight(3)
        self.progressBar.setVisible(False)
        root_lay.addWidget(self.progressBar)

        # ── 导航条（SegmentedWidget） ──
        self.pivot = SegmentedWidget(root)
        self.pivot.addItem('smartcard', '一卡通', onClick=lambda: self.switch_to_tab('smartcard'))
        self.pivot.addItem('llb', '流量包', onClick=lambda: self.switch_to_tab('llb'))
        self.pivot.addItem('vpn', 'WebVPN 业务', onClick=lambda: self.switch_to_tab('vpn'))
        self.pivot.addItem('mac', '无线 MAC 绑定', onClick=lambda: self.switch_to_tab('mac'))
        root_lay.addWidget(self.pivot)

        # ── 主内容栈（0: 未绑定引导页；1~4: 四个功能页） ──
        self.stack = QStackedWidget(root)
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

        self.add_content(root, 1)

        btn_close = PrimaryPushButton(FIF.CLOSE, '关闭', self._outer)
        btn_close.setFixedWidth(96)
        btn_close.clicked.connect(self.accept)
        self.add_buttons(btn_close)

        self.fit_initial_size(840, 650, min_w=680, min_h=520, parent=parent)
        self.disable_auto_default()

        self.pivot.setCurrentItem(self._current_tab)
        self._sync_account_header()
        self._init_from_cache_and_refresh()

    # ── 生命周期 ──

    def closeEvent(self, event):
        self._disposed = True
        self.progressBar.stop()
        super().closeEvent(event)

    def accept(self):
        self._disposed = True
        self.progressBar.stop()
        super().accept()

    def reject(self):
        self._disposed = True
        self.progressBar.stop()
        super().reject()

    # ── 公共工具 ──

    def _current_acc(self) -> tuple[str, str, str]:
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

    def _run_task(self, label: str, fn, on_ok, on_err=None):
        self._set_busy(1)

        def _done(res):
            if self._disposed:
                return
            try:
                self._set_busy(-1)
                if isinstance(res, Exception):
                    if isinstance(res, WechatServiceError) and '尚未绑定' in str(res):
                        self._set_bound_state(False)
                    if callable(on_err):
                        on_err(res)
                    else:
                        show_toast('error', f'{label}失败', str(res), parent=self, logger=self.plugin.api.logger)
                    return
                on_ok(res)
            except RuntimeError:
                pass

        run_bg(fn, label, _done)

    def _sync_account_header(self):
        name, _pwd, _oid = self._current_acc()
        self.lblAccount.setText(f'当前账号: {name}' if name else '当前账号: 未配置')

    def _set_bound_state(self, bound: bool, status_text: Optional[str] = None):
        self._bound = bool(bound)
        name, _pwd, _oid = self._current_acc()
        if not name:
            self.pillBind.set_state('未配置账号', 'warning')
            self.btnBindAction.setText('去绑定')
            self.btnBindAction.setEnabled(False)
            self.lblUnboundDesc.setText('请先在主程序「设置与引导」中配置校园网账号或 WebVPN 账号。')
            self.btnUnboundBind.setEnabled(False)
            self.stack.setCurrentWidget(self._unbound_page)
            return

        if self._bound:
            self.pillBind.set_state(status_text or '已绑定', 'success')
            self.btnBindAction.setText('解绑账号')
            self.btnBindAction.setEnabled(True)
            self.stack.setCurrentWidget(self._tab_widgets[self._current_tab])
        else:
            self.pillBind.set_state(status_text or '未绑定', 'warning')
            self.btnBindAction.setText('绑定账号')
            self.btnBindAction.setEnabled(True)
            self.lblUnboundDesc.setText(
                f'账号 {name} 尚未绑定汕大服务号。点击下方按钮即可一键自动绑定并开启全部校园服务。'
            )
            self.btnUnboundBind.setEnabled(True)
            self.stack.setCurrentWidget(self._unbound_page)

    def _init_from_cache_and_refresh(self):
        name, _pwd, _oid = self._current_acc()
        if not name:
            self._set_bound_state(False)
            return
        cached_ok = bool(
            self.plugin._login_cache.get('name') == name
            and self.plugin._login_cache.get('ok')
        )
        if cached_ok:
            self._set_bound_state(True)
            self._ensure_tab_loaded(self._current_tab)
        else:
            self.pillBind.set_state('检测中…', 'muted')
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
        name, _pwd, _oid = self._current_acc()
        if not name:
            self._set_bound_state(False)
            return

        def _ok(is_bound: bool):
            self.plugin._login_cache = {'name': name, 'ok': bool(is_bound), 'ts': time.time()}
            self.plugin._notify_menu_refresh()
            self._set_bound_state(bool(is_bound))
            if is_bound:
                self._ensure_tab_loaded(self._current_tab)

        def _err(e):
            self.pillBind.set_state('检测失败', 'error')
            show_toast('error', '检测登录态失败', str(e), parent=self, logger=self.plugin.api.logger)

        self._run_task('检测服务号绑定状态', lambda: self.plugin.client.check_login(name), _ok, _err)

    def _on_bind_action_clicked(self):
        name, pwd, _oid = self._current_acc()
        if not name:
            return
        if self._bound:
            if not FramelessDialog.show_confirm('解绑汕大服务号', f'确定要解除账号 {name} 的汕大服务号绑定吗？', self):
                return

            def _ok_unbind(res):
                ok, msg = res
                if ok:
                    self.plugin._login_cache = {'name': name, 'ok': False, 'ts': time.time()}
                    self.plugin._notify_menu_refresh()
                    self._loaded_tabs.clear()
                    self._set_bound_state(False)
                    show_toast('success', '解绑成功', msg, parent=self, logger=self.plugin.api.logger)
                else:
                    show_toast('warning', '解绑失败', msg, parent=self, logger=self.plugin.api.logger)

            self._run_task('解绑汕大服务号', lambda: self.plugin.client.unbind_account(name), _ok_unbind)
        else:
            if not pwd:
                show_toast('warning', '缺少密码', '请先在设置中配置校园网或 WebVPN 账号密码', parent=self, logger=self.plugin.api.logger)
                return

            def _ok_bind(res):
                ok, msg = res
                if ok:
                    self.plugin._login_cache = {'name': name, 'ok': True, 'ts': time.time()}
                    self.plugin._notify_menu_refresh()
                    self._loaded_tabs.clear()
                    self._set_bound_state(True)
                    show_toast('success', '绑定成功', msg, parent=self, logger=self.plugin.api.logger)
                    self._ensure_tab_loaded(self._current_tab)
                else:
                    show_toast('warning', '绑定失败', msg, parent=self, logger=self.plugin.api.logger)

            self._run_task('绑定汕大服务号', lambda: self.plugin.client.bind_account(name, pwd), _ok_bind)

    # ── UI 构建：未绑定引导页 ──

    def _build_unbound_page(self, sec_c: str) -> QWidget:
        page = QWidget(self.stack)
        page.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 24, 0, 24)
        lay.addStretch(1)

        card = CardWidget(page)
        cl = QVBoxLayout(card)
        cl.setContentsMargins(24, 24, 24, 24)
        cl.setSpacing(12)
        cl.setAlignment(Qt.AlignCenter)

        title = SubtitleLabel('尚未绑定汕大服务号', card)
        title.setAlignment(Qt.AlignCenter)
        self.lblUnboundDesc = BodyLabel('点击下方按钮即可自动绑定当前校园网/WebVPN 账号。', card)
        self.lblUnboundDesc.setWordWrap(True)
        self.lblUnboundDesc.setAlignment(Qt.AlignCenter)
        self.lblUnboundDesc.setStyleSheet(f'color: {sec_c}; background: transparent;')

        self.btnUnboundBind = PrimaryPushButton(FIF.LINK, '立即绑定当前账号', card)
        self.btnUnboundBind.setFixedWidth(180)
        self.btnUnboundBind.clicked.connect(self._on_bind_action_clicked)

        cl.addWidget(title)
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
        hdr = self.tblTx.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.Stretch)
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

        self._run_task('查询一卡通余额', lambda: self.plugin.client.fetch_smartcard_balance(openid), _ok)

    def query_smartcard_transactions(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        qd_s = self.dpStart.date
        qd_e = self.dpEnd.date
        start_d = datetime.date(qd_s.year(), qd_s.month(), qd_s.day())
        end_d = datetime.date(qd_e.year(), qd_e.month(), qd_e.day())
        if start_d > end_d:
            show_toast('warning', '日期范围有误', '起始日期不能晚于结束日期', parent=self, logger=self.plugin.api.logger)
            return

        def _ok(data: dict):
            recs = data.get('records') or []
            self.tblTx.setRowCount(len(recs))
            dark = isDarkTheme()
            inc_c = QColor('#34d399' if dark else '#059669')
            exp_c = QColor('#f87171' if dark else '#dc2626')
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
            if recs:
                self.lblTxSummary.setText(
                    f"共 {data['count']} 笔记录 · 支出 ¥ {data['total_expense']:.2f} · 入账 ¥ {data['total_income']:.2f}"
                )
            else:
                self.lblTxSummary.setText(f'{start_d} 至 {end_d} 期间暂无交易记录')

        self._run_task(
            '查询一卡通交易记录',
            lambda: self.plugin.client.fetch_smartcard_transactions(openid, start_d, end_d),
            _ok,
        )

    def _open_smartcard_lost_dialog(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        dlg = SmartcardLostDialog(self.plugin.client, openid, logger=self.plugin.api.logger, parent=self)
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

        self._run_task('加载流量包列表', lambda: self.plugin.client.fetch_llb_packages(openid), _ok)

    def _on_buy_llb_clicked(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        selected = next((pkg for rb, pkg in self._llb_radios if rb.isChecked()), None)
        if not selected:
            show_toast('warning', '提示', '请先选择要购买的流量包', parent=self, logger=self.plugin.api.logger)
            return
        if not FramelessDialog.show_confirm(
            '确认购买流量包',
            f"确认购买「{selected['label']}」吗？\n流量包将从一卡通余额扣除，购买后无法退回。",
            self,
        ):
            return

        def _ok(res):
            ok, msg = res
            self.lblLlbResult.setText(msg)
            if ok:
                show_toast('success', '购买成功', msg, parent=self, logger=self.plugin.api.logger)
                self.refresh_llb_packages()
                if 'smartcard' in self._loaded_tabs:
                    self.refresh_smartcard_balance()
            else:
                show_toast('warning', '购买结果', msg, parent=self, logger=self.plugin.api.logger)

        self._run_task(
            '购买流量包',
            lambda: self.plugin.client.buy_llb_package(openid, selected['value']),
            _ok,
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
        if exp:
            self.pillVpnExpiry.set_state(f'有效期至 {exp}', 'success')
        elif '已申请' in (data.get('status_text') or ''):
            self.pillVpnExpiry.set_state('已开通', 'success')
        else:
            self.pillVpnExpiry.set_state('待开通 / 未知', 'info')

    def refresh_vpn_status(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        self._run_task(
            '查询 WebVPN 状态',
            lambda: self.plugin.client.fetch_vpn_status(openid),
            self._render_vpn_status,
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
                show_toast('success', 'WebVPN 业务已办理', msg[:120], duration=4000, parent=self, logger=self.plugin.api.logger)
            else:
                show_toast('warning', 'WebVPN 业务提示', msg[:120], duration=4000, parent=self, logger=self.plugin.api.logger)

        def _err(e):
            self.btnApplyVpn.setEnabled(True)
            show_toast('error', '办理失败', str(e), parent=self, logger=self.plugin.api.logger)

        self._run_task('办理 WebVPN 业务', lambda: self.plugin.client.apply_or_extend_vpn(openid), _ok, _err)

    def _on_unbind_totp_clicked(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        if not FramelessDialog.show_confirm(
            '确认解绑动态口令',
            '确定要解除绑定 WebVPN 动态口令吗？\n'
            '该操作耗时约 10 秒，解绑后当前 TOTP 密钥将失效，需重新扫码绑定。',
            self,
        ):
            return
        self.btnUnbindTotp.setEnabled(False)
        self.lblUnbindTotpRes.setText('正在与服务器通讯，预计需要 10 秒左右，请耐心等待…')

        def _ok(res):
            self.btnUnbindTotp.setEnabled(True)
            ok, msg = res
            self.lblUnbindTotpRes.setText(msg)
            if ok:
                show_toast('success', '动态口令解绑', msg[:120], duration=4500, parent=self, logger=self.plugin.api.logger)
            else:
                show_toast('warning', '解绑提示', msg[:120], duration=4500, parent=self, logger=self.plugin.api.logger)

        def _err(e):
            self.btnUnbindTotp.setEnabled(True)
            self.lblUnbindTotpRes.setText(f'解绑失败: {e}')
            show_toast('error', '解绑失败', str(e), parent=self, logger=self.plugin.api.logger)

        self._run_task('解绑 VPN 动态口令', lambda: self.plugin.client.unbind_vpn_totp(openid), _ok, _err)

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
        hdr = self.tblMac.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.Fixed)
        self.tblMac.setColumnWidth(4, 84)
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

        self._run_task('加载无线 MAC 列表', lambda: self.plugin.client.fetch_mac_data(openid), _ok)

    def _open_add_mac_dialog(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        dlg = AddMacDialog(self.plugin.client, openid, logger=self.plugin.api.logger, parent=self)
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
        ):
            return

        def _ok(res):
            ok, msg = res
            if ok:
                show_toast('success', '删除成功', msg, parent=self, logger=self.plugin.api.logger)
                self.refresh_mac_list()
            else:
                show_toast('warning', '删除失败', msg, parent=self, logger=self.plugin.api.logger)

        self._run_task('删除 MAC 绑定', lambda: self.plugin.client.delete_mac(openid, item), _ok)

    def _open_dorm_wifi_dialog(self):
        _, _, openid = self._current_acc()
        if not openid:
            return
        dlg = DormWifiDialog(self.plugin.client, openid, logger=self.plugin.api.logger, parent=self)
        dlg.exec()


# =========================================================================
# 插件主入口（类名固定为 Plugin）
# =========================================================================


class Plugin:  # 类名固定为 Plugin，不能变动，否则无法识别
    # 登录态缓存有效期（秒）：主程序每次打开右键菜单都会重建插件菜单，
    # 缓存避免每次都同步请求网络
    LOGIN_STATE_TTL = 180

    @hook
    def start(self, api) -> bool:
        """插件加载时执行，传 api 包含已实例化的 wifi 和 webvpn 类"""
        self.api = api
        self.sdk = SDK(self.api, PLUGIN_NAME)
        self.client = WechatServiceClient(api)
        self.session = self.client.session
        self._login_cache = {'name': None, 'ok': False, 'ts': 0.0}
        self._checking_login = False
        self._action_busy = False
        self._disabled = False
        self._dialog: Optional[WechatServiceDialog] = None
        QTimer.singleShot(2500, self._warmup_login_cache)
        return True

    @hook
    def on_disable(self):
        self._disabled = True
        self._close_dialog()
        self.client.close()
        self.sdk.logger_info(f'{PLUGIN_NAME}禁用')

    @hook
    def on_exit(self):
        self._disabled = True
        self._close_dialog()
        self.client.close()

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        try:
            with open(PLUGIN_PATH / 'readme.md', encoding='utf-8') as f:
                return f.read()
        except Exception as e:
            self.sdk.logger_error(f'出错啦:{e}')
            return '汕大服务号 Fluent 操作插件'

    @hook
    def on_setting(self, *_):
        self.open_dialog('smartcard')

    @hook
    def get_menu(self) -> list[dict]:
        """获取插件的菜单信息（全部以原生 Fluent 界面打开，绝不阻塞右键菜单）"""
        menu = PluginMenu()
        acc = self.sdk.get_current_account()
        name = acc['name']
        pwd = acc['pwd']
        if self._is_login_cached(name):
            menu.add_funcs([
                {'function': '打开服务号面板', 'object': lambda *_: self.open_dialog('smartcard')},
                {'function': '一卡通查询与挂失', 'object': lambda *_: self.open_dialog('smartcard')},
                {'function': '购买流量包', 'object': lambda *_: self.open_dialog('llb')},
                {'function': 'WebVPN 业务办理', 'object': lambda *_: self.open_dialog('vpn')},
                {'function': '无线 MAC 地址绑定', 'object': lambda *_: self.open_dialog('mac')},
                {'function': '解绑账号', 'object': lambda *_, n=name: self._menu_unbind(n)},
            ])
        else:
            menu.add_funcs([
                {'function': '打开服务号面板', 'object': lambda *_: self.open_dialog('smartcard')},
                {'function': '绑定账号', 'object': lambda *_, n=name, p=pwd: self.auth_wechat(n, p)},
            ])
        return menu.get_all()

    def open_dialog(self, initial_tab: str = 'smartcard'):
        if self._dialog is not None:
            try:
                if self._dialog.isVisible():
                    self._dialog.switch_to_tab(initial_tab)
                    self._dialog.raise_()
                    self._dialog.activateWindow()
                    return
            except RuntimeError:
                self._dialog = None

        dlg = WechatServiceDialog(self, initial_tab=initial_tab, parent=None)
        self._dialog = dlg
        dlg.exec()
        self._dialog = None

    def _close_dialog(self):
        if self._dialog is not None:
            try:
                self._dialog.close()
            except Exception:
                pass
            self._dialog = None

    def get_encode_openid(self, name: str) -> str:
        """获取 base64 编码后的用户名，并去除等号，用于生成服务号 openid。"""
        if not name:
            self.sdk.logger_error('非法用户名')
            return ''
        return encode_openid(name)

    def _warmup_login_cache(self):
        if self._disabled:
            return
        name = self.sdk.get_current_account().get('name', '')
        if name:
            self._refresh_login_async(name)

    def _notify_menu_refresh(self):
        parent = getattr(self.api, 'parent', None)
        fn = getattr(parent, '_refresh_dynamic_menus', None)
        if callable(fn):
            try:
                fn(force=True)
            except Exception:
                pass

    def _is_login_cached(self, name: str) -> bool:
        """仅读内存缓存；缓存缺失或过期时异步触发刷新，避免阻塞菜单弹出"""
        now = time.time()
        same_user = (self._login_cache['name'] == name)
        if same_user and now - self._login_cache['ts'] < self.LOGIN_STATE_TTL:
            return self._login_cache['ok']
        if name:
            self._refresh_login_async(name)
        return self._login_cache['ok'] if same_user else False

    def _fetch_login_state(self, name: str) -> bool:
        return self.client.check_login(name)

    def _refresh_login_async(self, name: str):
        if self._checking_login or not name or self._disabled:
            return
        self._checking_login = True

        def job():
            return self._fetch_login_state(name)

        def on_done(result):
            self._checking_login = False
            if self._disabled:
                return
            ok = False if isinstance(result, Exception) else bool(result)
            if isinstance(result, Exception):
                self.sdk.logger_error(f'查询登录态失败: {result}')
            prev_name = self._login_cache['name']
            prev_ok = self._login_cache['ok']
            self._login_cache = {'name': name, 'ok': ok, 'ts': time.time()}
            if prev_name != name or prev_ok != ok:
                self._notify_menu_refresh()

        run_bg(job, '汕大服务号登录态查询', on_done)

    def is_login(self, name: str) -> bool:
        """同步查询登录态（保留供外部调用）"""
        now = time.time()
        if (
            self._login_cache['name'] == name
            and now - self._login_cache['ts'] < self.LOGIN_STATE_TTL
        ):
            return self._login_cache['ok']
        ok = False
        try:
            ok = self._fetch_login_state(name)
        except Exception as e:
            self.sdk.logger_error(f'查询登录态失败: {e}')
        self._login_cache = {'name': name, 'ok': ok, 'ts': time.time()}
        return ok

    def _invalidate_login_cache(self):
        self._login_cache = {'name': None, 'ok': False, 'ts': 0.0}

    def _menu_unbind(self, name: str):
        if not FramelessDialog.show_confirm('解绑汕大服务号', f'确定要解除账号 {name} 的汕大服务号绑定吗？'):
            return
        self.unbind_wechat(name)

    def auth_wechat(self, name: str, pwd: str):
        """使用 openid 进行登录并绑定（后台执行）"""
        if self._action_busy:
            return
        self._action_busy = True

        def job():
            return self.client.bind_account(name, pwd)

        def on_done(result):
            self._action_busy = False
            if self._disabled:
                return
            if isinstance(result, Exception):
                self.sdk.logger_error(f'绑定请求失败: {result}')
                self.sdk.show_message(PLUGIN_NAME, f'绑定失败: {result}')
                return
            ok, msg = result
            if ok:
                self._login_cache = {'name': name, 'ok': True, 'ts': time.time()}
                self._notify_menu_refresh()
                self.sdk.show_message(PLUGIN_NAME, msg)
            else:
                self._invalidate_login_cache()
                self.sdk.show_message(PLUGIN_NAME, msg)

        run_bg(job, '汕大服务号绑定', on_done)

    def unbind_wechat(self, name: str):
        """取消绑定汕大服务号（后台执行）"""
        if self._action_busy:
            return
        self._action_busy = True

        def job():
            return self.client.unbind_account(name)

        def on_done(result):
            self._action_busy = False
            if self._disabled:
                return
            if isinstance(result, Exception):
                self.sdk.logger_error(f'解绑请求失败: {result}')
                self.sdk.show_message(PLUGIN_NAME, f'解绑失败: {result}')
                return
            ok, msg = result
            if ok:
                self._login_cache = {'name': name, 'ok': False, 'ts': time.time()}
                self._notify_menu_refresh()
                self.sdk.show_message(PLUGIN_NAME, msg)
            else:
                self._invalidate_login_cache()
                self.sdk.show_message(PLUGIN_NAME, msg)

        run_bg(job, '汕大服务号解绑', on_done)
