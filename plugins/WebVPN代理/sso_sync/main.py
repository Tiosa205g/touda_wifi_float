# WebVPN SSO 登录态同步附属插件
# 纯内存维护 STU CAS (sso.stu.edu.cn) 会话 Cookie 并同步至 WebVPN 代理 Go 内核

import base64
import json
import os
import secrets
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import pluggy
import requests
import tomlkit
from bs4 import BeautifulSoup
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel, CaptionLabel, CardWidget, ComboBox, FluentIcon as FIF,
    FlowLayout, LineEdit, PasswordLineEdit, PrimaryPushButton, PushButton,
    SpinBox, StrongBodyLabel, SwitchButton,
)

from src.touda import get_vpn_url, run_bg
from ui.components.frameless_dialog import (
    FramelessDialog, _position_dialog, _theme_colors, show_toast,
)
from ui.components.settings_cards import StatusPill

PLUGIN_NAME = 'WebVPN SSO 登录态同步'
PARENT_PLUGIN_ID = 'WebVPN代理'
PLUGIN_VERSION = '1.0.0'
PLUGIN_PATH = Path(__file__).parent
PLUGIN_CFG = PLUGIN_PATH / 'config.toml'
BYPASS_HEADER_NAME = 'X-STU-SSO-Bypass'

hook = pluggy.HookimplMarker('toudawifi')

_CRED_SOURCE_OPTIONS = [
    ('webvpn_first', '优先 WebVPN 账号（为空兜底校园网）'),
    ('wifi', '跟随当前校园网账号'),
    ('custom', '自定义独立 SSO 账号密码'),
]

_DEFAULT_CFG = {
    'sso': {
        'credential_source': 'webvpn_first',
        'custom_username': '',
        'custom_password': '',
        'auto_login_on_start': True,
        'keepalive_interval_sec': 300,
        'logout_cooldown_sec': 120,
        'direct_mode_intercept': True,
        'allow_lan_sync': False,
        'sso_host': 'sso.stu.edu.cn',
    }
}

_BACKOFF_STEPS = (30, 60, 180, 300)
_CFG_LOCK = threading.Lock()
_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0'
)


def _encode_b64(text: str) -> str:
    if not text:
        return ''
    return base64.b64encode(text.encode('utf-8')).decode('ascii')


def _decode_b64(text: str) -> str:
    raw = str(text or '').strip()
    if not raw:
        return ''
    try:
        return base64.b64decode(raw.encode('ascii')).decode('utf-8')
    except Exception:
        return ''


def _norm_sso_user(username: str) -> str:
    u = str(username or '').strip().lower()
    if '@stu.edu.cn' in u:
        u = u.split('@stu.edu.cn', 1)[0]
    return u.strip()


def _norm_sso_host(host: str) -> str:
    h = str(host or '').strip().lower().strip('[]').rstrip('.')
    return h or 'sso.stu.edu.cn'


def _mask_tgc(val: str) -> str:
    v = str(val or '').strip()
    if not v:
        return ''
    if v.startswith('TGT-') and len(v) > 8:
        return f'TGT-****{v[-4:]}'
    if len(v) >= 8:
        return f'{v[:4]}****{v[-2:]}'
    return '(已配置)'


def _atomic_dump_cfg(data: dict):
    PLUGIN_CFG.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = PLUGIN_CFG.with_suffix('.toml.tmp')
    tmp_path.write_text(tomlkit.dumps(data), encoding='utf-8')
    os.replace(tmp_path, PLUGIN_CFG)


def _ensure_config() -> dict:
    with _CFG_LOCK:
        doc = tomlkit.document()
        if PLUGIN_CFG.exists():
            try:
                doc = tomlkit.parse(PLUGIN_CFG.read_text(encoding='utf-8'))
            except Exception:
                doc = tomlkit.document()
        changed = False
        if 'sso' not in doc or not isinstance(doc['sso'], dict):
            doc['sso'] = tomlkit.table()
            changed = True
        sec = doc['sso']
        for k, v in _DEFAULT_CFG['sso'].items():
            if k not in sec:
                sec[k] = v
                changed = True
        if changed or not PLUGIN_CFG.exists():
            try:
                _atomic_dump_cfg(doc)
            except Exception:
                pass
        return doc.unwrap() if hasattr(doc, 'unwrap') else dict(doc)


def _save_config_fields(updates: dict) -> tuple[bool, str]:
    with _CFG_LOCK:
        try:
            doc = tomlkit.document()
            if PLUGIN_CFG.exists():
                try:
                    doc = tomlkit.parse(PLUGIN_CFG.read_text(encoding='utf-8'))
                except Exception:
                    doc = tomlkit.document()
            if 'sso' not in doc or not isinstance(doc['sso'], dict):
                doc['sso'] = tomlkit.table()
            sec = doc['sso']
            for k, v in _DEFAULT_CFG['sso'].items():
                if k not in sec:
                    sec[k] = v
            for k, v in updates.items():
                sec[k] = v
            _atomic_dump_cfg(doc)
            return True, ''
        except Exception as e:
            return False, str(e)


class _SSOReloginCallbackServer:
    """监听 127.0.0.1 随机端口，响应 Go 内核 SSO 失效静默重登回调。"""

    def __init__(self, token: str, handler_cb):
        self._token = token
        self._handler_cb = handler_cb
        self._srv: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.url = ''

    def start(self):
        token = self._token
        cb = self._handler_cb

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path != '/relogin':
                    self._send(404, {'ok': False, 'error': 'not found'})
                    return
                if token and self.headers.get('X-Control-Token') != token:
                    self._send(403, {'ok': False, 'error': 'forbidden'})
                    return
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                    if length > 0:
                        self.rfile.read(min(length, 16384))
                except Exception:
                    pass
                try:
                    ok, username, cookies, err = cb()
                    self._send(200 if ok else 500, {
                        'ok': bool(ok),
                        'username': str(username or ''),
                        'cookies': dict(cookies or {}),
                        'error': str(err or ''),
                    })
                except Exception as e:
                    self._send(500, {'ok': False, 'error': str(e)})

            def _send(self, code: int, obj: dict):
                raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *_args):
                pass

        self._srv = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self._srv.daemon_threads = True
        port = self._srv.server_address[1]
        self.url = f'http://127.0.0.1:{port}/relogin'
        self._thread = threading.Thread(
            target=self._srv.serve_forever,
            name='WebVPNSSOReloginCallback',
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        srv = self._srv
        self._srv = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass


class SSOCasClient:
    """线程安全的纯内存 STU CAS (sso.stu.edu.cn) 自动登录与保活客户端。"""

    def __init__(self, host: str = 'sso.stu.edu.cn'):
        self._state_lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._session_epoch = 0
        self._close_pending = False
        self.host = _norm_sso_host(host)
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.verify = False
        self._cookies: dict[str, str] = {}
        self._username = ''
        self._last_error = ''
        self._last_login_ts = 0.0
        self._last_keepalive_ts = 0.0
        self._fail_count = 0
        self._next_retry_at = 0.0

    def _finish_pending_close_locked(self):
        with self._state_lock:
            pending = self._close_pending
            self._close_pending = False
        if pending:
            try:
                self.session.close()
            except Exception:
                pass

    def set_host(self, host: str):
        norm = _norm_sso_host(host)
        with self._state_lock:
            if norm != self.host:
                self.host = norm
                self.clear()

    def has_session(self) -> bool:
        with self._state_lock:
            return bool(self._cookies)

    def get_cookies_copy(self) -> dict[str, str]:
        with self._state_lock:
            return dict(self._cookies)

    def get_username(self) -> str:
        with self._state_lock:
            return self._username

    def get_last_error(self) -> str:
        with self._state_lock:
            return self._last_error

    def get_masked_tgc(self) -> str:
        with self._state_lock:
            for key in ('TGC', 'CASTGC'):
                for k, v in self._cookies.items():
                    if k.lower() == key.lower():
                        return _mask_tgc(v)
            return '(已配置)' if self._cookies else ''

    def get_cookie_header(self) -> str:
        with self._state_lock:
            return '; '.join(f'{k}={v}' for k, v in self._cookies.items() if k and v)

    def in_backoff(self) -> bool:
        with self._state_lock:
            return time.monotonic() < self._next_retry_at

    def backoff_remaining_sec(self) -> int:
        with self._state_lock:
            rem = self._next_retry_at - time.monotonic()
            return max(0, int(rem)) if rem > 0 else 0

    def reset_backoff(self):
        with self._state_lock:
            self._fail_count = 0
            self._next_retry_at = 0.0

    def clear(self):
        with self._state_lock:
            self._session_epoch += 1
            self._cookies.clear()
            self._username = ''
            self._last_error = ''
            self._last_keepalive_ts = 0.0
            self._fail_count = 0
            self._next_retry_at = 0.0
        if self._io_lock.acquire(blocking=False):
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            finally:
                self._finish_pending_close_locked()
                self._io_lock.release()

    def close(self):
        if self._io_lock.acquire(blocking=False):
            try:
                with self._state_lock:
                    self._close_pending = False
                self.session.close()
            except Exception:
                pass
            finally:
                self._io_lock.release()
        else:
            with self._state_lock:
                self._close_pending = True

    @staticmethod
    def _is_cas_login_page(html_text: str) -> bool:
        if not html_text:
            return False
        return ('id="fm1"' in html_text) or ("id='fm1'" in html_text)

    @staticmethod
    def _extract_error_message(html_text: str) -> str:
        try:
            soup = BeautifulSoup(html_text, 'lxml')
            for selector in ('#msg', '.errors', '.alert-danger', '.error-msg', '.alert'):
                el = soup.select_one(selector)
                if el is not None:
                    txt = ' '.join(el.get_text(' ', strip=True).split())
                    if txt:
                        return txt[:120]
        except Exception:
            pass
        return 'SSO 登录未通过，请检查账号或密码是否正确'

    def _extract_host_cookies_locked(self, jar, host: Optional[str] = None) -> dict[str, str]:
        out: dict[str, str] = {}
        eff_host = host if host is not None else self.host
        target = eff_host.split(':', 1)[0].lower().strip('[]').rstrip('.')
        now = time.time()
        for cookie in jar:
            name = str(getattr(cookie, 'name', '') or '').strip()
            val = str(getattr(cookie, 'value', '') or '').strip()
            if not name or not val:
                continue
            expires = getattr(cookie, 'expires', None)
            if isinstance(expires, (int, float)) and expires > 0 and expires <= now:
                continue
            domain = str(getattr(cookie, 'domain', '') or '').lower().lstrip('.').rstrip('.')
            dom_norm = domain[:-6] if domain.endswith('.local') else domain
            if '_-_' in name:
                orig_name, orig_dom = name.split('_-_', 1)
                if orig_dom.lower().lstrip('.') in (target, 'stu.edu.cn') and orig_name:
                    out[orig_name] = val
                continue
            if name.upper() == 'TWFID':
                continue
            if (
                (not dom_norm)
                or dom_norm == target
                or target.endswith('.' + dom_norm)
            ):
                if name.upper() in ('TGC', 'CASTGC') or not dom_norm or dom_norm == target:
                    out[name] = val
        return out

    def _build_attempts(
        self,
        *,
        host: Optional[str] = None,
        on_campus: bool = True,
        proxy_port: int = 0,
        bypass_token: str = '',
        webvpn_twfid: str = '',
    ) -> list[dict]:
        eff_host = host if host is not None else self.host
        base_url = f'https://{eff_host}/login'
        direct = {
            'kind': 'direct',
            'url': base_url,
            'proxies': None,
            'headers': {'User-Agent': _UA},
            'twfid': '',
        }
        proxy_opt = None
        if proxy_port and int(proxy_port) > 0:
            addr = f'http://127.0.0.1:{int(proxy_port)}'
            hdrs = {'User-Agent': _UA}
            if bypass_token:
                hdrs[BYPASS_HEADER_NAME] = bypass_token
            proxy_opt = {
                'kind': 'proxy',
                'url': base_url,
                'proxies': {'http': addr, 'https': addr},
                'headers': hdrs,
                'twfid': '',
            }
        vpn_opt = None
        if webvpn_twfid:
            vpn_url = get_vpn_url(base_url)
            if vpn_url:
                vpn_opt = {
                    'kind': 'webvpn',
                    'url': vpn_url,
                    'proxies': None,
                    'headers': {'User-Agent': _UA},
                    'twfid': webvpn_twfid,
                }

        attempts: list[dict] = []
        if on_campus:
            attempts.append(direct)
            if proxy_opt is not None:
                attempts.append(proxy_opt)
            if vpn_opt is not None:
                attempts.append(vpn_opt)
        else:
            if proxy_opt is not None:
                attempts.append(proxy_opt)
            attempts.append(direct)
            if vpn_opt is not None:
                attempts.append(vpn_opt)
        return attempts

    def _seed_request_cookies(self, extra_cookies: dict[str, str], twfid: str = '', host: Optional[str] = None):
        eff_host = host if host is not None else self.host
        jar = requests.cookies.RequestsCookieJar()
        for k, v in extra_cookies.items():
            if k and v:
                jar.set(k, v, domain=eff_host, path='/')
        if twfid:
            jar.set('TWFID', twfid, domain='.webvpn.stu.edu.cn', path='/')
        return jar

    def _record_failure_locked(self, msg: str):
        self._last_error = str(msg or 'SSO 登录失败')
        idx = min(self._fail_count, len(_BACKOFF_STEPS) - 1)
        self._fail_count += 1
        self._next_retry_at = time.monotonic() + _BACKOFF_STEPS[idx]

    def login(
        self,
        username: str,
        password: str,
        *,
        on_campus: bool = True,
        proxy_port: int = 0,
        bypass_token: str = '',
        webvpn_twfid: str = '',
    ) -> tuple[bool, dict[str, str], str]:
        sso_user = _norm_sso_user(username)
        if not sso_user or not password:
            return False, {}, '未配置可用的 SSO 账号或密码'

        with self._io_lock:
            try:
                with self._state_lock:
                    host = self.host
                    epoch = self._session_epoch
                attempts = self._build_attempts(
                    host=host,
                    on_campus=on_campus,
                    proxy_port=proxy_port,
                    bypass_token=bypass_token,
                    webvpn_twfid=webvpn_twfid,
                )
                last_net_err = ''
                for opt in attempts:
                    try:
                        self.session.cookies.clear()
                    except Exception:
                        pass
                    jar = self._seed_request_cookies({}, twfid=opt['twfid'], host=host)
                    try:
                        r = self.session.get(
                            opt['url'],
                            headers=opt['headers'],
                            proxies=opt['proxies'],
                            cookies=jar,
                            timeout=(3.0, 8.0),
                            allow_redirects=True,
                        )
                    except requests.RequestException as e:
                        last_net_err = f'连接 {host} 失败: {e}'
                        continue

                    if r.status_code != 200:
                        last_net_err = f'{host} 返回异常状态 HTTP {r.status_code}'
                        continue

                    text = r.content.decode('utf-8', errors='replace') if isinstance(r.content, (bytes, bytearray)) else str(r.text or '')
                    soup = BeautifulSoup(text, 'lxml')
                    form = soup.find('form', id='fm1')
                    if form is None:
                        last_net_err = f'未在 {host} 找到 CAS 登录表单'
                        continue

                    action = form.get('action') or r.url or opt['url']
                    login_url = urljoin(r.url or opt['url'], action)
                    payload = {
                        inp['name']: inp.get('value', '')
                        for inp in form.find_all('input')
                        if inp.get('name')
                    }
                    payload['username'] = sso_user
                    payload['password'] = password

                    # Merge cookies collected during the initial GET before POSTing
                    merged_jar = self._seed_request_cookies(
                        self._extract_host_cookies_locked(self.session.cookies, host=host),
                        twfid=opt['twfid'],
                        host=host,
                    )
                    try:
                        r2 = self.session.post(
                            login_url,
                            data=payload,
                            headers=opt['headers'],
                            proxies=opt['proxies'],
                            cookies=merged_jar,
                            timeout=(3.0, 10.0),
                            allow_redirects=True,
                        )
                    except requests.RequestException as e:
                        last_net_err = f'提交 SSO 登录请求失败: {e}'
                        continue

                    text2 = r2.content.decode('utf-8', errors='replace') if isinstance(r2.content, (bytes, bytearray)) else str(r2.text or '')
                    if self._is_cas_login_page(text2):
                        err = self._extract_error_message(text2)
                        with self._state_lock:
                            if self._session_epoch == epoch:
                                self._cookies.clear()
                                self._record_failure_locked(err)
                        return False, {}, err

                    if r2.status_code != 200:
                        last_net_err = f'SSO 登录返回异常状态 HTTP {r2.status_code}'
                        continue

                    cookies = self._extract_host_cookies_locked(self.session.cookies, host=host)
                    # Ensure TGC/CASTGC from response history is captured as well
                    for hist in list(getattr(r2, 'history', ()) or ()) + [r2]:
                        for k, v in self._extract_host_cookies_locked(getattr(hist, 'cookies', ()), host=host).items():
                            cookies[k] = v

                    if not cookies:
                        err = 'SSO 登录成功响应中未找到有效会话 Cookie（TGC）'
                        with self._state_lock:
                            if self._session_epoch == epoch:
                                self._cookies.clear()
                                self._record_failure_locked(err)
                        return False, {}, err

                    with self._state_lock:
                        if self._session_epoch != epoch:
                            try:
                                self.session.cookies.clear()
                            except Exception:
                                pass
                            return False, {}, 'SSO 会话已被重置'
                        self._cookies = cookies
                        self._username = sso_user
                        self._last_error = ''
                        self._last_login_ts = time.time()
                        self._last_keepalive_ts = time.monotonic()
                        self._fail_count = 0
                        self._next_retry_at = 0.0
                    return True, dict(cookies), ''

                err = last_net_err or f'无法连接 {host}'
                with self._state_lock:
                    if self._session_epoch == epoch:
                        self._record_failure_locked(err)
                return False, {}, err
            finally:
                self._finish_pending_close_locked()

    def check_session(
        self,
        *,
        on_campus: bool = True,
        proxy_port: int = 0,
        bypass_token: str = '',
        webvpn_twfid: str = '',
    ) -> Optional[bool]:
        """探活当前内存 SSO 会话：True=有效，False=已过期，None=网络不可达（暂不误判过期）。"""
        with self._io_lock:
            try:
                with self._state_lock:
                    if not self._cookies:
                        return False
                    host = self.host
                    cookies_snap = dict(self._cookies)
                    epoch = self._session_epoch
                    self._last_keepalive_ts = time.monotonic()
                attempts = self._build_attempts(
                    host=host,
                    on_campus=on_campus,
                    proxy_port=proxy_port,
                    bypass_token=bypass_token,
                    webvpn_twfid=webvpn_twfid,
                )
                for opt in attempts:
                    jar = self._seed_request_cookies(cookies_snap, twfid=opt['twfid'], host=host)
                    try:
                        r = self.session.get(
                            opt['url'],
                            headers=opt['headers'],
                            proxies=opt['proxies'],
                            cookies=jar,
                            timeout=(3.0, 7.0),
                            allow_redirects=True,
                        )
                    except requests.RequestException:
                        continue
                    if r.status_code != 200:
                        continue
                    text = r.content.decode('utf-8', errors='replace') if isinstance(r.content, (bytes, bytearray)) else str(r.text or '')
                    if self._is_cas_login_page(text):
                        with self._state_lock:
                            if self._session_epoch == epoch:
                                self._cookies.clear()
                                self._last_error = 'SSO 会话已过期'
                                return False
                        return None
                    # Refresh any rotated session cookie returned during keepalive
                    refreshed = self._extract_host_cookies_locked(getattr(r, 'cookies', ()), host=host)
                    with self._state_lock:
                        if self._session_epoch == epoch:
                            if refreshed:
                                self._cookies.update(refreshed)
                            self._last_error = ''
                    return True
                return None
            finally:
                self._finish_pending_close_locked()


class SSOSyncService:
    """暴露给主程序及其他可信插件的只读/安全 SSO 同步服务对象。"""

    def __init__(self, plugin: 'Plugin'):
        self._plugin = plugin

    def get_status(self) -> dict:
        return self._plugin.get_status_snapshot()

    def is_authenticated(self) -> bool:
        return self._plugin.client.has_session()

    def get_username(self) -> str:
        return self._plugin.client.get_username()

    def ensure_logged_in(self, force: bool = False) -> tuple[bool, str]:
        if not force and self._plugin.client.has_session():
            return True, 'SSO 会话已就绪'
        return self._plugin.sync_now(force=force, resume=False)

    def get_cookie_header(self, host: str = 'sso.stu.edu.cn') -> str:
        if _norm_sso_host(host) != self._plugin.client.host:
            return ''
        return self._plugin.client.get_cookie_header()

    def get_bypass_header(self, host: str = 'sso.stu.edu.cn') -> dict[str, str]:
        if not str(host or '').strip():
            return {}
        target = _norm_sso_host(host)
        if not target or target != self._plugin.client.host:
            return {}
        if getattr(self._plugin, '_stop_requested', False) or not getattr(self._plugin, '_parent_enabled', True):
            return {}
        info = self._plugin._get_parent_control_info()
        if not info or not info.get('daemon_running'):
            return {}
        token = str(getattr(self._plugin, '_callback_token', '') or '') or str(info.get('control_token') or '')
        if not token:
            return {}
        return {BYPASS_HEADER_NAME: token}


class SSOSyncSettingsDialog(FramelessDialog):
    """WebVPN SSO 登录态同步专属设置弹窗。"""

    def __init__(self, plugin: 'Plugin', parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self._disposed = False
        self._busy = False
        self._refreshing = False
        self._theme_hdrs: list[QLabel] = []
        self._theme_secs: list[QLabel] = []

        self.setWindowTitle(f'{PLUGIN_NAME} - 设置')
        self._title_label.setText(PLUGIN_NAME)

        self._build_ui(parent)
        self._load_cfg_into_ui()
        self._render_status(self.plugin.get_status_snapshot())

        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._refresh_async)
        self._timer.start()

        QTimer.singleShot(50, self._refresh_async)

    def _on_theme_changed(self):
        _, text_color, sec_color, _ = _theme_colors()
        try:
            self.pillState.refresh_theme()
        except RuntimeError:
            pass
        for hdr in getattr(self, '_theme_hdrs', ()):
            try:
                hdr.setStyleSheet(f'color: {text_color}; font-size: 14px; background: transparent;')
            except RuntimeError:
                pass
        for lbl in getattr(self, '_theme_secs', ()):
            try:
                lbl.setStyleSheet(f'color: {sec_color}; background: transparent;')
            except RuntimeError:
                pass

    def _build_ui(self, parent=None):
        _, text_color, sec_color, _ = _theme_colors()

        scroll = QScrollArea(self._outer)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        try:
            scroll.viewport().setStyleSheet('background: transparent;')
        except Exception:
            pass
        container = QWidget(scroll)
        container.setStyleSheet('background: transparent;')
        self._vbox = QVBoxLayout(container)
        self._vbox.setContentsMargins(2, 2, 6, 4)
        self._vbox.setSpacing(12)
        scroll.setWidget(container)
        self.add_content(scroll, 1)

        # ── 1. 状态卡片 ──
        card, lay = self._make_card('同步状态', text_color)
        hdr_row = QHBoxLayout()
        hdr_row.setSpacing(8)
        self.pillState = StatusPill('初始化中', 'info', card)
        self.lblSummary = BodyLabel('正在读取同步状态…', card)
        self.lblSummary.setWordWrap(True)
        hdr_row.addWidget(self.pillState)
        hdr_row.addWidget(self.lblSummary, 1)
        lay.addLayout(hdr_row)

        self.lblDetail = CaptionLabel('-', card)
        self.lblDetail.setWordWrap(True)
        self.lblDetail.setStyleSheet(f'color: {sec_color}; background: transparent;')
        self._theme_secs.append(self.lblDetail)
        lay.addWidget(self.lblDetail)

        btn_wrap = QWidget(card)
        btn_wrap.setStyleSheet('background: transparent;')
        flow = FlowLayout(btn_wrap, needAni=False)
        flow.setContentsMargins(0, 2, 0, 0)
        flow.setHorizontalSpacing(8)
        flow.setVerticalSpacing(8)

        self.btnSync = PrimaryPushButton(FIF.SYNC, '立即同步 / 重登', btn_wrap)
        self.btnSync.clicked.connect(self._on_sync_clicked)
        self.btnResume = PushButton(FIF.PLAY, '恢复注入', btn_wrap)
        self.btnResume.clicked.connect(self._on_resume_clicked)
        self.btnClear = PushButton(FIF.DELETE, '清除登录态', btn_wrap)
        self.btnClear.clicked.connect(self._on_clear_clicked)
        flow.addWidget(self.btnSync)
        flow.addWidget(self.btnResume)
        flow.addWidget(self.btnClear)
        lay.addWidget(btn_wrap)

        # ── 2. 凭据来源卡片 ──
        card_c, lay_c = self._make_card('SSO 登录凭据来源', text_color)
        src_row = QHBoxLayout()
        src_row.setSpacing(10)
        src_row.addWidget(BodyLabel('凭据来源', card_c))
        self.cmbCredSource = ComboBox(card_c)
        for key, label in _CRED_SOURCE_OPTIONS:
            self.cmbCredSource.addItem(label, userData=key)
        self.cmbCredSource.setMinimumWidth(0)
        sp = self.cmbCredSource.sizePolicy()
        sp.setHorizontalPolicy(QSizePolicy.Ignored)
        self.cmbCredSource.setSizePolicy(sp)
        self.cmbCredSource.currentIndexChanged.connect(self._update_custom_visibility)
        src_row.addWidget(self.cmbCredSource, 1)
        lay_c.addLayout(src_row)

        self.customWrap = QWidget(card_c)
        self.customWrap.setStyleSheet('background: transparent;')
        cw_lay = QVBoxLayout(self.customWrap)
        cw_lay.setContentsMargins(0, 4, 0, 0)
        cw_lay.setSpacing(8)

        u_row = QHBoxLayout()
        u_row.setSpacing(10)
        u_row.addWidget(CaptionLabel('独立账号', self.customWrap))
        self.editCustomUser = LineEdit(self.customWrap)
        self.editCustomUser.setPlaceholderText('学号或邮箱前缀（不含 @stu.edu.cn）')
        u_row.addWidget(self.editCustomUser, 1)
        cw_lay.addLayout(u_row)

        p_row = QHBoxLayout()
        p_row.setSpacing(10)
        p_row.addWidget(CaptionLabel('独立密码', self.customWrap))
        self.editCustomPwd = PasswordLineEdit(self.customWrap)
        self.editCustomPwd.setPlaceholderText('以 Base64 保存在插件 config.toml 中')
        p_row.addWidget(self.editCustomPwd, 1)
        cw_lay.addLayout(p_row)
        lay_c.addWidget(self.customWrap)

        # ── 3. 同步与安全策略卡片 ──
        card_s, lay_s = self._make_card('同步与安全策略', text_color)
        self.swAutoLogin = self._make_switch_row(
            lay_s, card_s, '代理上线后自动预登录 SSO',
            '开启后主插件代理就绪时立即后台静默登录并推送至内核，浏览器首次访问 0 延迟',
            sec_color,
        )
        self.swDirectIntercept = self._make_switch_row(
            lay_s, card_s, '校内直连模式定向同步 SSO',
            '直连模式下仅对 sso.stu.edu.cn 做轻量定向 MITM 并直连转发，其余流量保持纯 TCP 透传',
            sec_color,
        )
        self.swAllowLan = self._make_switch_row(
            lay_s, card_s, '允许局域网设备同步 SSO（默认关闭）',
            '安全提示：开启后同一局域网下使用此代理的其他设备也会共享您的 SSO 登录态，仅限个人设备共享时开启',
            sec_color,
        )

        ka_row = QHBoxLayout()
        ka_row.setSpacing(10)
        ka_row.addWidget(BodyLabel('定时保活间隔（秒，0 为关闭）', card_s))
        self.spnKeepalive = SpinBox(card_s)
        self.spnKeepalive.setRange(0, 3600)
        self.spnKeepalive.setSingleStep(30)
        ka_row.addWidget(self.spnKeepalive)
        lay_s.addLayout(ka_row)

        cd_row = QHBoxLayout()
        cd_row.setSpacing(10)
        cd_row.addWidget(BodyLabel('浏览器登出保护冷却（秒）', card_s))
        self.spnLogoutCooldown = SpinBox(card_s)
        self.spnLogoutCooldown.setRange(0, 1800)
        self.spnLogoutCooldown.setSingleStep(30)
        cd_row.addWidget(self.spnLogoutCooldown)
        lay_s.addLayout(cd_row)

        host_row = QHBoxLayout()
        host_row.setSpacing(10)
        host_row.addWidget(BodyLabel('SSO 认证域名', card_s))
        self.editHost = LineEdit(card_s)
        self.editHost.setPlaceholderText('sso.stu.edu.cn')
        host_row.addWidget(self.editHost, 1)
        lay_s.addLayout(host_row)
        self._vbox.addStretch(1)

        # ── 底部操作 ──
        self.btnSave = PrimaryPushButton(FIF.SAVE, '保存并应用', self._outer)
        self.btnSave.clicked.connect(self._on_save_clicked)
        self.btnClose = PushButton('关闭', self._outer)
        self.btnClose.clicked.connect(self.accept)
        self.add_buttons(self.btnClose, self.btnSave)
        self.fit_initial_size(580, 660, min_w=480, min_h=460, parent=parent)
        self.disable_auto_default()

    def _make_card(self, title: str, text_color: str):
        card = CardWidget(self._outer)
        card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)
        hdr = StrongBodyLabel(title, card)
        hdr.setStyleSheet(f'color: {text_color}; font-size: 14px; background: transparent;')
        self._theme_hdrs.append(hdr)
        lay.addWidget(hdr)
        self._vbox.addWidget(card)
        return card, lay

    def _make_switch_row(self, parent_lay: QVBoxLayout, card: QWidget, title: str, desc: str, sec_color: str) -> SwitchButton:
        row = QHBoxLayout()
        row.setSpacing(12)
        left = QVBoxLayout()
        left.setSpacing(2)
        t_lbl = BodyLabel(title, card)
        t_lbl.setWordWrap(True)
        d_lbl = CaptionLabel(desc, card)
        d_lbl.setWordWrap(True)
        d_lbl.setStyleSheet(f'color: {sec_color}; background: transparent;')
        self._theme_secs.append(d_lbl)
        left.addWidget(t_lbl)
        left.addWidget(d_lbl)
        sw = SwitchButton(card)
        sw.setOnText('开')
        sw.setOffText('关')
        row.addLayout(left, 1)
        row.addWidget(sw)
        parent_lay.addLayout(row)
        return sw

    def _load_cfg_into_ui(self):
        p = self.plugin
        for i in range(self.cmbCredSource.count()):
            if self.cmbCredSource.itemData(i) == p.credential_source:
                self.cmbCredSource.setCurrentIndex(i)
                break
        self.editCustomUser.setText(p.custom_username)
        self.editCustomPwd.setText(p.custom_password)
        self.swAutoLogin.setChecked(p.auto_login_on_start)
        self.swDirectIntercept.setChecked(p.direct_mode_intercept)
        self.swAllowLan.setChecked(p.allow_lan_sync)
        self.spnKeepalive.setValue(p.keepalive_interval_sec)
        self.spnLogoutCooldown.setValue(p.logout_cooldown_sec)
        self.editHost.setText(p.sso_host)
        self._update_custom_visibility()

    def _update_custom_visibility(self):
        is_custom = self.cmbCredSource.currentData() == 'custom'
        self.customWrap.setVisible(is_custom)

    def _render_status(self, st: dict):
        state = st.get('state') or 'idle'
        if state == 'waiting_parent':
            self.pillState.set_state('等待主插件', 'warning')
            self.lblSummary.setText('WebVPN全局代理主插件当前未启用，已进入待机')
        elif state == 'daemon_offline':
            self.pillState.set_state('内核未运行', 'muted')
            self.lblSummary.setText('等待 WebVPN 代理内核启动后自动同步')
        elif st.get('paused'):
            rem = int(st.get('paused_remaining_sec') or 0)
            self.pillState.set_state('登出暂停中', 'warning')
            self.lblSummary.setText(f'浏览器已主动登出，自动注入暂停（剩余 {rem}s）')
        elif st.get('authenticated'):
            user = st.get('username') or st.get('host') or 'sso.stu.edu.cn'
            self.pillState.set_state('已同步', 'success')
            self.lblSummary.setText(f'已登录并同步账号 {user}')
        elif st.get('last_error'):
            self.pillState.set_state('同步失败', 'error')
            self.lblSummary.setText(st['last_error'])
        else:
            self.pillState.set_state('等待同步', 'info')
            self.lblSummary.setText(st.get('last_result') or '等待凭据或代理上线')

        parts = [
            f"域名: {st.get('host', 'sso.stu.edu.cn')}",
            f"TGC: {st.get('masked_tgc') or '(无)'}",
            f"内核已注入: {int(st.get('inject_count') or 0)} 次",
        ]
        if st.get('last_sync_time'):
            parts.append(f"最近同步: {st['last_sync_time']}")
        if st.get('relogin_ok') or st.get('relogin_fail'):
            parts.append(f"自动重登: 成功 {st.get('relogin_ok', 0)} / 失败 {st.get('relogin_fail', 0)}")
        self.lblDetail.setText(' · '.join(parts))

        parent_ok = state != 'waiting_parent'
        self.btnSync.setEnabled((not self._busy) and parent_ok)
        self.btnResume.setEnabled((not self._busy) and bool(st.get('paused')))
        self.btnClear.setEnabled((not self._busy) and (bool(st.get('authenticated')) or bool(st.get('kernel_has_session'))))

    def _refresh_async(self):
        if self._disposed or self._busy or self._refreshing:
            return
        self._refreshing = True

        def done(st):
            self._refreshing = False
            if self._disposed or not isinstance(st, dict):
                return
            try:
                if self.isVisible():
                    self._render_status(st)
            except RuntimeError:
                pass

        run_bg(self.plugin.fetch_status_snapshot, 'SSO同步状态刷新', done, log_level=None)

    def _run_action(self, label: str, fn):
        if self._busy:
            return
        self._busy = True
        self.btnSync.setEnabled(False)
        self.btnResume.setEnabled(False)
        self.btnClear.setEnabled(False)

        def done(res):
            self._busy = False
            if self._disposed:
                return
            if isinstance(res, tuple) and len(res) >= 2:
                ok, msg = bool(res[0]), str(res[1] or '')
            else:
                ok, msg = False, str(res)
            show_toast(
                'success' if ok else 'warning',
                label,
                msg or ('完成' if ok else '操作未完成'),
                parent=self,
                logger=self.plugin.api.logger,
            )
            self._render_status(self.plugin.get_status_snapshot())
            self._refresh_async()

        run_bg(fn, label, done)

    def _on_sync_clicked(self):
        self._run_action('SSO 立即同步', lambda: self.plugin.sync_now(force=True, resume=True))

    def _on_resume_clicked(self):
        self._run_action('恢复 SSO 注入', self.plugin.resume_injection)

    def _on_clear_clicked(self):
        self._run_action('清除 SSO 登录态', self.plugin.clear_session)

    def _on_save_clicked(self):
        updates = {
            'credential_source': self.cmbCredSource.currentData() or 'webvpn_first',
            'custom_username': self.editCustomUser.text().strip(),
            'custom_password': _encode_b64(self.editCustomPwd.text()),
            'auto_login_on_start': bool(self.swAutoLogin.isChecked()),
            'direct_mode_intercept': bool(self.swDirectIntercept.isChecked()),
            'allow_lan_sync': bool(self.swAllowLan.isChecked()),
            'keepalive_interval_sec': int(self.spnKeepalive.value()),
            'logout_cooldown_sec': int(self.spnLogoutCooldown.value()),
            'sso_host': _norm_sso_host(self.editHost.text()),
        }
        ok, msg = self.plugin.save_and_apply_settings(updates)
        show_toast(
            'success' if ok else 'error',
            '保存 SSO 同步设置',
            msg,
            parent=self,
            logger=self.plugin.api.logger,
        )
        if ok:
            self._refresh_async()

    def _cleanup(self):
        self._disposed = True
        if self._timer is not None:
            try:
                self._timer.stop()
            except Exception:
                pass
            self._timer = None

    def closeEvent(self, event):
        self._cleanup()
        super().closeEvent(event)

    def reject(self):
        self._cleanup()
        super().reject()

    def accept(self):
        self._cleanup()
        super().accept()


class Plugin:
    """WebVPN SSO 登录态同步附属插件（刻意不实现 get_menu，完全不显示在右键菜单）。"""

    @hook
    def start(self, api) -> bool:
        self.api = api
        self._stop_requested = False
        self._http = requests.Session()
        self._http.trust_env = False
        self._http_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._dialog: Optional[SSOSyncSettingsDialog] = None
        self._tick_busy = False
        self._on_campus = True
        self._in_proxy_mode = False
        self._last_kernel_sso: dict = {}
        self._last_sync_time = ''
        self._last_result = '初始化中'
        self._last_keepalive_ts = 0.0
        self._last_cred_sig: tuple[str, str, str] = ('', '', '')

        self._reload_cfg()
        self.client = SSOCasClient(host=self.sso_host)
        self.service = SSOSyncService(self)

        self._callback_token = secrets.token_hex(16)
        self._callback_srv = _SSOReloginCallbackServer(
            self._callback_token,
            self._handle_go_relogin_callback,
        )
        self._callback_srv.start()

        try:
            env = api.get_network_env()
            if isinstance(env, dict):
                self._on_campus = bool(env.get('on_campus', True))
                self._in_proxy_mode = bool(env.get('in_proxy_mode', False))
        except Exception:
            pass

        self._last_cred_sig = self._resolve_credential_signature()
        self._parent_enabled = self._get_parent_plugin() is not None

        self._tick_timer = QTimer()
        self._tick_timer.setInterval(5000)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start()

        if self._parent_enabled:
            QTimer.singleShot(600, self._on_tick)
        else:
            self._set_result('等待主插件「WebVPN全局代理」启用')

        api.logger.info(f'[{PLUGIN_NAME}] 附属插件已加载（所属主插件：{PARENT_PLUGIN_ID}）')
        return True

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        try:
            return (PLUGIN_PATH / 'readme.md').read_text(encoding='utf-8')
        except Exception:
            return '隶属于 WebVPN全局代理 的 SSO 登录态自动同步附属插件。'

    @hook
    def get_parent_id(self) -> str:
        return PARENT_PLUGIN_ID

    @hook
    def get_sso_service(self) -> object:
        return self.service

    @hook
    def on_setting(self, *_):
        existing = getattr(self, '_dialog', None)
        if existing is not None:
            try:
                if existing.isVisible():
                    if existing.isMinimized():
                        existing.showNormal()
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._dialog = None

        dlg = SSOSyncSettingsDialog(self, parent=None)
        self._dialog = dlg
        weak_self = weakref.ref(self)

        def _clear_ref(*_a, d=dlg, ws=weak_self):
            inst = ws()
            if inst is not None and getattr(inst, '_dialog', None) is d:
                inst._dialog = None

        dlg.finished.connect(_clear_ref)
        dlg.destroyed.connect(_clear_ref)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    @hook
    def on_parent_state_changed(self, parent_id: str, enabled: bool):
        if str(parent_id or '') != PARENT_PLUGIN_ID:
            return
        self._parent_enabled = bool(enabled)
        if not enabled:
            self._set_result('等待主插件「WebVPN全局代理」启用')
            self.client.clear()
            with self._state_lock:
                self._last_kernel_sso = {}
            run_bg(lambda: self._post_kernel_clear(disable=True), '禁用时清空SSO内核态', log_level=None)
        else:
            self.client.reset_backoff()
            self._set_result('主插件已恢复，准备同步')
            QTimer.singleShot(400, self._on_tick)

    @hook
    def on_network_env_changed(self, env: dict):
        if isinstance(env, dict):
            self._on_campus = bool(env.get('on_campus', True))
            self._in_proxy_mode = bool(env.get('in_proxy_mode', False))

    @hook
    def on_account_changed(self, account: dict):
        new_sig = self._resolve_credential_signature()
        if new_sig == self._last_cred_sig:
            return
        self._last_cred_sig = new_sig
        self.client.clear()
        self.client.reset_backoff()
        self._set_result('检测到凭据变更，正在重新同步 SSO')
        run_bg(self._handle_cred_changed_bg, '账号变更重同步SSO')

    @hook
    def on_disable(self):
        self._cleanup(fast=False)
        self.api.logger.info(f'[{PLUGIN_NAME}] 附属插件已禁用并清空内存 SSO 会话')

    @hook
    def on_exit(self):
        self._cleanup(fast=True)

    # ── 配置与凭据 ──

    def _reload_cfg(self):
        data = _ensure_config()
        sec = data.get('sso') or {}
        src = str(sec.get('credential_source') or 'webvpn_first').strip().lower()
        if src not in ('webvpn_first', 'wifi', 'custom'):
            src = 'webvpn_first'
        self.credential_source = src
        self.custom_username = str(sec.get('custom_username') or '').strip()
        self.custom_password = _decode_b64(sec.get('custom_password') or '')
        self.auto_login_on_start = bool(sec.get('auto_login_on_start', True))
        self.keepalive_interval_sec = max(0, int(sec.get('keepalive_interval_sec', 300) or 0))
        self.logout_cooldown_sec = max(0, int(sec.get('logout_cooldown_sec', 120) or 0))
        self.direct_mode_intercept = bool(sec.get('direct_mode_intercept', True))
        self.allow_lan_sync = bool(sec.get('allow_lan_sync', False))
        self.sso_host = _norm_sso_host(sec.get('sso_host') or 'sso.stu.edu.cn')

    def save_and_apply_settings(self, updates: dict) -> tuple[bool, str]:
        ok, err = _save_config_fields(updates)
        if not ok:
            return False, f'保存失败: {err}'
        old_sig = self._last_cred_sig
        self._reload_cfg()
        self.client.set_host(self.sso_host)
        new_sig = self._resolve_credential_signature()
        self._last_cred_sig = new_sig
        if new_sig != old_sig:
            self.client.clear()
            self.client.reset_backoff()
        run_bg(lambda: self._apply_policy_or_resync(cred_changed=(new_sig != old_sig)), '应用SSO同步配置')
        return True, '设置已保存并正在应用'

    def apply_settings(self):
        """兼容通用 config.toml 编辑器保存后的热重载回调。"""
        old_sig = self._last_cred_sig
        self._reload_cfg()
        self.client.set_host(self.sso_host)
        new_sig = self._resolve_credential_signature()
        self._last_cred_sig = new_sig
        if new_sig != old_sig:
            self.client.clear()
            self.client.reset_backoff()
        run_bg(lambda: self._apply_policy_or_resync(cred_changed=(new_sig != old_sig)), '重载SSO同步配置')

    def _resolve_credentials(self) -> tuple[str, str]:
        wv = getattr(self.api, 'webvpn', None)
        wf = getattr(self.api, 'wifi', None)
        wv_name = str(getattr(wv, 'name', '') or '').strip() if wv is not None else ''
        wv_pwd = str(getattr(wv, 'password', '') or '') if wv is not None else ''
        wf_name = str(getattr(wf, 'name', '') or '').strip() if wf is not None else ''
        wf_pwd = str(getattr(wf, 'password', '') or '') if wf is not None else ''

        if self.credential_source == 'custom':
            return _norm_sso_user(self.custom_username), self.custom_password
        if self.credential_source == 'wifi':
            return _norm_sso_user(wf_name), wf_pwd
        # webvpn_first
        if wv_name and wv_pwd:
            return _norm_sso_user(wv_name), wv_pwd
        return _norm_sso_user(wf_name), wf_pwd

    def _resolve_credential_signature(self) -> tuple[str, str, str]:
        user, pwd = self._resolve_credentials()
        return (self.credential_source, user, pwd)

    # ── 主插件 & Go 内核交互 ──

    def _get_parent_plugin(self):
        api = getattr(self, 'api', None)
        if api is None:
            return None
        getter = getattr(api, 'get_plugin', None)
        if callable(getter):
            try:
                return getter(PARENT_PLUGIN_ID)
            except Exception:
                return None
        pm = getattr(api, 'pm', None)
        if pm is not None and callable(getattr(pm, 'get_plugin_object', None)):
            try:
                return pm.get_plugin_object(PARENT_PLUGIN_ID)
            except Exception:
                return None
        return None

    def _get_parent_control_info(self) -> Optional[dict]:
        parent = self._get_parent_plugin()
        if parent is None:
            return None
        fn = getattr(parent, 'get_control_info', None)
        if callable(fn):
            try:
                info = fn()
                if isinstance(info, dict):
                    return info
            except Exception:
                return None
        return {
            'control_port': int(getattr(parent, 'control_port', 18119) or 18119),
            'proxy_port': int(getattr(parent, 'proxy_port', 18118) or 18118),
            'control_token': str(getattr(parent, '_control_token', '') or ''),
            'daemon_running': bool(
                callable(getattr(parent, 'get_cached_status', None))
                and parent.get_cached_status() is not None
            ),
            'stop_requested': bool(getattr(parent, '_stop_requested', False)),
        }

    def _fetch_kernel_status(self, info: dict) -> Optional[dict]:
        port = int(info.get('control_port') or 18119)
        url = f'http://127.0.0.1:{port}/status'
        with self._http_lock:
            try:
                r = self._http.get(url, timeout=(0.5, 1.5))
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict):
                        with self._state_lock:
                            self._last_kernel_sso = dict(data.get('sso') or {})
                        return data
            except Exception:
                pass
        return None

    def _post_kernel_sync(
        self,
        info: dict,
        *,
        cookies: Optional[dict[str, str]] = None,
        replace_cookies: bool = False,
        username: Optional[str] = None,
        resume: bool = False,
        enabled: bool = True,
    ) -> tuple[bool, str]:
        port = int(info.get('control_port') or 18119)
        token = str(info.get('control_token') or '')
        payload: dict = {
            'enabled': bool(enabled),
            'host': self.sso_host,
            'allow_lan': bool(self.allow_lan_sync),
            'direct_intercept': bool(self.direct_mode_intercept),
            'logout_cooldown_sec': int(self.logout_cooldown_sec),
            'relogin_url': self._callback_srv.url if self._callback_srv else '',
            'relogin_token': self._callback_token,
            'resume': bool(resume),
            'replace_cookies': bool(replace_cookies),
        }
        if username is not None:
            payload['username'] = username
        if cookies is not None:
            payload['cookies'] = dict(cookies)
        headers = {'Connection': 'close'}
        if token:
            headers['X-Control-Token'] = token
        with self._http_lock:
            try:
                r = self._http.post(
                    f'http://127.0.0.1:{port}/sso/sync',
                    json=payload,
                    headers=headers,
                    timeout=2.5,
                )
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict) and isinstance(data.get('sso'), dict):
                        with self._state_lock:
                            self._last_kernel_sso = dict(data['sso'])
                    return True, ''
                return False, r.text
            except Exception as e:
                return False, str(e)

    def _post_kernel_clear(self, *, disable: bool = False, info: Optional[dict] = None) -> tuple[bool, str]:
        ctrl = info or self._get_parent_control_info()
        if not ctrl:
            return False, '主插件未启用'
        port = int(ctrl.get('control_port') or 18119)
        token = str(ctrl.get('control_token') or '')
        headers = {'Connection': 'close'}
        if token:
            headers['X-Control-Token'] = token
        try:
            with requests.Session() as tmp:
                tmp.trust_env = False
                r = tmp.post(
                    f'http://127.0.0.1:{port}/sso/clear',
                    json={'disable': bool(disable)},
                    headers=headers,
                    timeout=0.5,
                )
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict) and isinstance(data.get('sso'), dict):
                        with self._state_lock:
                            self._last_kernel_sso = dict(data['sso'])
                    return True, ''
                return False, r.text
        except Exception as e:
            return False, str(e)

    def _set_result(self, text: str, *, synced: bool = False):
        with self._state_lock:
            self._last_result = str(text or '')
            if synced:
                self._last_sync_time = time.strftime('%H:%M:%S')

    def _login_kwargs(self, info: Optional[dict]) -> dict:
        wv = getattr(self.api, 'webvpn', None)
        twfid = str(getattr(wv, 'twfid', '') or '') if wv is not None else ''
        proxy_port = int(info.get('proxy_port') or 0) if info else 0
        bypass_tok = str(info.get('control_token') or '') if info else ''
        return {
            'on_campus': bool(self._on_campus and not self._in_proxy_mode),
            'proxy_port': proxy_port if info and info.get('daemon_running') else 0,
            'bypass_token': bypass_tok,
            'webvpn_twfid': twfid,
        }

    # ── 核心同步动作 ──

    def _on_tick(self):
        if self._stop_requested or self._tick_busy:
            return
        self._tick_busy = True

        def done(_res):
            self._tick_busy = False

        run_bg(self._sync_tick_bg, 'SSO后台同步检查', done, log_level=None)

    def _sync_tick_bg(self):
        if self._stop_requested:
            return
        with self._sync_lock:
            info = self._get_parent_control_info()
            if info is None or info.get('stop_requested'):
                self._parent_enabled = False
                self._set_result('等待主插件「WebVPN全局代理」启用')
                return
            self._parent_enabled = True

            st = self._fetch_kernel_status(info)
            if st is None:
                self._set_result('等待 WebVPN 代理内核启动')
                return

            info = dict(info)
            info['daemon_running'] = True
            sso_st = st.get('sso') if isinstance(st.get('sso'), dict) else {}
            policy_drift = (
                not bool(sso_st.get('enabled'))
                or str(sso_st.get('host') or '') != self.sso_host
                or bool(sso_st.get('allow_lan')) != self.allow_lan_sync
                or bool(sso_st.get('direct_intercept', True)) != self.direct_mode_intercept
                or int(sso_st.get('logout_cooldown_sec', 120)) != self.logout_cooldown_sec
            )
            missing_cookie_in_kernel = (
                self.client.has_session()
                and not bool(sso_st.get('has_session'))
                and not bool(sso_st.get('paused'))
            )

            if policy_drift or missing_cookie_in_kernel:
                cookies = self.client.get_cookies_copy() if self.client.has_session() else None
                self._post_kernel_sync(
                    info,
                    cookies=cookies,
                    replace_cookies=bool(cookies),
                    username=self.client.get_username() if cookies else None,
                    enabled=True,
                )

            if sso_st.get('paused'):
                self._set_result(f"登出保护暂停中（剩余 {int(sso_st.get('paused_remaining_sec') or 0)}s）")
                return

            if not self.client.has_session():
                if self.auto_login_on_start and not self.client.in_backoff():
                    user, pwd = self._resolve_credentials()
                    if user and pwd:
                        ok, msg = self._do_login_and_push_locked(info, user, pwd, resume=False)
                        if not ok:
                            self._set_result(msg)
                    else:
                        self._set_result('未配置可用的 SSO 账号或密码')
                return

            if (
                self.keepalive_interval_sec > 0
                and (time.monotonic() - self._last_keepalive_ts) >= self.keepalive_interval_sec
            ):
                self._last_keepalive_ts = time.monotonic()
                alive = self.client.check_session(**self._login_kwargs(info))
                if alive is False:
                    user, pwd = self._resolve_credentials()
                    if user and pwd and not self.client.in_backoff():
                        self._do_login_and_push_locked(info, user, pwd, resume=False)
                elif alive is True:
                    self._set_result('SSO 会话有效', synced=True)

    def _do_login_and_push_locked(self, info: Optional[dict], user: str, pwd: str, *, resume: bool) -> tuple[bool, str]:
        ok, cookies, err = self.client.login(user, pwd, **self._login_kwargs(info))
        self._last_keepalive_ts = time.monotonic()
        if not ok:
            self._set_result(err or 'SSO 登录失败')
            return False, err or 'SSO 登录失败'
        if info is not None and info.get('daemon_running'):
            ok_p, msg_p = self._post_kernel_sync(
                info,
                cookies=cookies,
                replace_cookies=True,
                username=user,
                resume=resume,
                enabled=True,
            )
            if not ok_p:
                self._set_result(f'已登录但推送内核失败: {msg_p}', synced=True)
                return False, f'已登录但推送内核失败: {msg_p}'
        self._set_result(f'已同步账号 {user}', synced=True)
        return True, f'已成功登录并同步账号 {user}'

    def _handle_cred_changed_bg(self):
        info = self._get_parent_control_info()
        if info is not None:
            self._post_kernel_clear(disable=False, info=info)
            st = self._fetch_kernel_status(info)
            if st is not None:
                info = dict(info)
                info['daemon_running'] = True
                self.sync_now(force=True, resume=False, _info=info)

    def _apply_policy_or_resync(self, *, cred_changed: bool):
        info = self._get_parent_control_info()
        if info is None or info.get('stop_requested'):
            return
        st = self._fetch_kernel_status(info)
        if st is None:
            return
        info = dict(info)
        info['daemon_running'] = True
        if cred_changed:
            self._post_kernel_clear(disable=False, info=info)
            self.sync_now(force=True, resume=False, _info=info)
        else:
            cookies = self.client.get_cookies_copy() if self.client.has_session() else None
            self._post_kernel_sync(
                info,
                cookies=cookies,
                replace_cookies=bool(cookies),
                username=self.client.get_username() if cookies else None,
                enabled=True,
            )

    def _handle_go_relogin_callback(self) -> tuple[bool, str, dict[str, str], str]:
        if self._stop_requested:
            return False, '', {}, '附属插件已停止'
        with self._sync_lock:
            info = self._get_parent_control_info()
            if info is None or info.get('stop_requested'):
                return False, '', {}, '主插件未启用'
            user, pwd = self._resolve_credentials()
            if not user or not pwd:
                return False, '', {}, '未配置 SSO 账号或密码'
            kw = self._login_kwargs(dict(info, daemon_running=True))
            ok, cookies, err = self.client.login(user, pwd, **kw)
            self._last_keepalive_ts = time.monotonic()
            if ok:
                self._set_result(f'已自动重登并同步 {user}', synced=True)
                return True, user, cookies, ''
            self._set_result(err or 'SSO 自动重登失败')
            return False, '', {}, err

    def sync_now(self, force: bool = True, resume: bool = True, *, _info: Optional[dict] = None) -> tuple[bool, str]:
        if force:
            self.client.reset_backoff()
        with self._sync_lock:
            info = _info or self._get_parent_control_info()
            if info is None or info.get('stop_requested'):
                return False, 'WebVPN全局代理主插件未启用'
            user, pwd = self._resolve_credentials()
            if not user or not pwd:
                return False, '未配置可用的 SSO 账号或密码'
            st = self._fetch_kernel_status(info)
            info = dict(info)
            info['daemon_running'] = st is not None
            return self._do_login_and_push_locked(info, user, pwd, resume=resume)

    def resume_injection(self) -> tuple[bool, str]:
        info = self._get_parent_control_info()
        if info is None or info.get('stop_requested'):
            return False, '主插件未启用'
        cookies = self.client.get_cookies_copy() if self.client.has_session() else None
        ok, msg = self._post_kernel_sync(
            info,
            cookies=cookies,
            replace_cookies=bool(cookies),
            username=self.client.get_username() if cookies else None,
            resume=True,
            enabled=True,
        )
        if not ok:
            return False, f'恢复注入失败: {msg}'
        if not cookies:
            return self.sync_now(force=True, resume=True)
        self._set_result('已恢复 SSO 注入', synced=True)
        return True, '已提前结束登出暂停并恢复注入'

    def clear_session(self) -> tuple[bool, str]:
        self.client.clear()
        ok, _ = self._post_kernel_clear(disable=False)
        self._set_result('已清除内存 SSO 会话')
        return True, '已清除本地与代理内核内存中的 SSO 会话' if ok else '已清除本地 SSO 会话'

    def get_status_snapshot(self) -> dict:
        info = self._get_parent_control_info()
        parent_ok = info is not None and not info.get('stop_requested')
        daemon_running = bool(info and info.get('daemon_running'))
        with self._state_lock:
            k = dict(self._last_kernel_sso)
            last_res = self._last_result
            last_sync = self._last_sync_time or str(k.get('last_sync_time') or '')

        if not parent_ok:
            state = 'waiting_parent'
        elif not daemon_running:
            state = 'daemon_offline'
        elif k.get('paused'):
            state = 'paused'
        elif self.client.has_session():
            state = 'synced'
        else:
            state = 'idle'

        return {
            'state': state,
            'host': self.sso_host,
            'username': self.client.get_username() or str(k.get('username') or ''),
            'authenticated': self.client.has_session(),
            'kernel_has_session': bool(k.get('has_session')),
            'masked_tgc': self.client.get_masked_tgc() or str(k.get('masked_tgc') or ''),
            'paused': bool(k.get('paused')),
            'paused_remaining_sec': int(k.get('paused_remaining_sec') or 0),
            'inject_count': int(k.get('inject_count') or 0),
            'relogin_ok': int(k.get('relogin_ok') or 0),
            'relogin_fail': int(k.get('relogin_fail') or 0),
            'last_sync_time': last_sync,
            'last_result': last_res,
            'last_error': self.client.get_last_error(),
            'credential_source': self.credential_source,
            'allow_lan_sync': self.allow_lan_sync,
            'direct_mode_intercept': self.direct_mode_intercept,
        }

    def fetch_status_snapshot(self) -> dict:
        info = self._get_parent_control_info()
        if info is not None and not info.get('stop_requested'):
            self._fetch_kernel_status(info)
        return self.get_status_snapshot()

    def _cleanup(self, fast: bool = False):
        self._stop_requested = True
        timer = getattr(self, '_tick_timer', None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass
            self._tick_timer = None

        dlg = getattr(self, '_dialog', None)
        if dlg is not None:
            try:
                dlg.close()
            except Exception:
                pass
            self._dialog = None

        self.client.clear()

        info = self._get_parent_control_info()
        cb_srv = getattr(self, '_callback_srv', None)
        self._callback_srv = None

        def _bg_stop():
            if info is not None:
                try:
                    self._post_kernel_clear(disable=True, info=info)
                except Exception:
                    pass
            if cb_srv is not None:
                try:
                    cb_srv.stop()
                except Exception:
                    pass
            try:
                self.client.close()
            except Exception:
                pass
            try:
                if self._http_lock.acquire(blocking=not fast):
                    try:
                        self._http.close()
                    finally:
                        self._http_lock.release()
            except Exception:
                pass

        threading.Thread(target=_bg_stop, name='WebVPNSSOCleanup', daemon=True).start()
