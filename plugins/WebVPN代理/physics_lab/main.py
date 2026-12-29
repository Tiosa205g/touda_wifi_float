"""WebVPN 代理附属插件：汕头大学大物实验助手（被动捕获预习答案与报告机改分数）。"""

from __future__ import annotations

import base64
import json
import os
import secrets
import sys
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import pluggy
import requests
import tomlkit
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication

PLUGIN_PATH = Path(__file__).resolve().parent
if str(PLUGIN_PATH) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PATH))

from physics_lab_core.parser import (
    ParsedPaper,
    ParsedReportScore,
    decode_response_bytes,
    parse_paper_xml,
    parse_report_score_json,
)
from physics_lab_core.ui_dialog import PhysicsLabDialog
from plugin_sdk import get_notifier
from src.touda import run_bg

# 模块级字面量常量，供插件管理器在延迟导入态下静态 AST 识别主/附属关系与展示名
PLUGIN_NAME = '大物实验助手'
PARENT_PLUGIN_ID = 'WebVPN代理'
PLUGIN_VERSION = '1.0.0'
PLUGIN_CFG = PLUGIN_PATH / 'config.toml'
TAP_ID = 'physics_lab'

hook = pluggy.HookimplMarker('toudawifi')

_CFG_LOCK = threading.Lock()
_DEFAULT_HOSTS = ['192.168.70.28']
_DEFAULT_CFG = {
    'physics_lab': {
        'target_hosts': list(_DEFAULT_HOSTS),
        'direct_mode_intercept': True,
        'auto_popup': True,
        'allow_lan': False,
    }
}
_MAX_CALLBACK_BYTES = 48 * 1024 * 1024


def _norm_hosts(raw) -> list[str]:
    items = raw if isinstance(raw, (list, tuple)) else str(raw or '').replace('，', ',').split(',')
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        h = str(x or '').strip().lower().strip('[]').rstrip('.')
        if h and h not in seen:
            seen.add(h)
            out.append(h)
    return out or list(_DEFAULT_HOSTS)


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
        if 'physics_lab' not in doc or not isinstance(doc['physics_lab'], dict):
            doc['physics_lab'] = tomlkit.table()
            changed = True
        sec = doc['physics_lab']
        for k, v in _DEFAULT_CFG['physics_lab'].items():
            if k not in sec:
                sec[k] = list(v) if isinstance(v, list) else v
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
            if 'physics_lab' not in doc or not isinstance(doc['physics_lab'], dict):
                doc['physics_lab'] = tomlkit.table()
            sec = doc['physics_lab']
            for k, v in _DEFAULT_CFG['physics_lab'].items():
                if k not in sec:
                    sec[k] = list(v) if isinstance(v, list) else v
            for k, v in updates.items():
                sec[k] = list(v) if isinstance(v, list) else v
            _atomic_dump_cfg(doc)
            return True, ''
        except Exception as e:
            return False, str(e)


class _EventRelay(QObject):
    """跨线程将后台回调服务器事件投递至 Qt 主线程。"""

    paper_ready = Signal(object)
    score_ready = Signal(object)

    def __init__(self):
        super().__init__()
        app = QApplication.instance()
        if app is not None and self.thread() is not app.thread():
            self.moveToThread(app.thread())


class _TapCallbackServer:
    """监听 127.0.0.1 随机端口，接收 Go 内核推送的被动 HTTP Tap 事件。"""

    def __init__(self, token: str, event_cb):
        self._token = token
        self._event_cb = event_cb
        self._srv: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.url = ''

    def start(self):
        token = self._token
        cb = self._event_cb

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                try:
                    self.request.settimeout(5.0)
                except Exception:
                    pass

            def do_POST(self):
                if self.path != '/tap/event':
                    self._send(404, {'ok': False, 'error': 'not found'})
                    return
                if token and self.headers.get('X-Control-Token') != token:
                    self._send(403, {'ok': False, 'error': 'forbidden'})
                    return
                try:
                    length = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    self._send(400, {'ok': False, 'error': 'invalid content-length'})
                    return
                if length <= 0 or length > _MAX_CALLBACK_BYTES:
                    self._send(400, {'ok': False, 'error': 'invalid body length'})
                    return
                try:
                    raw = self.rfile.read(length)
                    evt = json.loads(raw.decode('utf-8'))
                    if not isinstance(evt, dict):
                        raise ValueError('event must be JSON object')
                    cb(evt)
                    self._send(200, {'ok': True})
                except Exception as e:
                    self._send(400, {'ok': False, 'error': str(e)})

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
        self.url = f'http://127.0.0.1:{port}/tap/event'
        self._thread = threading.Thread(
            target=lambda: self._srv.serve_forever(poll_interval=0.1) if self._srv is not None else None,
            name='PhysicsLabTapCallback',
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


class Plugin:
    """大物实验助手附属插件（刻意不实现 get_menu，不出现在任何右键菜单）。"""

    @hook
    def start(self, api) -> bool:
        self.api = api
        self._stop_requested = False
        self._http = requests.Session()
        self._http.trust_env = False
        self._http_lock = threading.Lock()
        self._http_close_pending = False
        self._sync_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._tick_busy = False
        self._last_offline_probe_ts = 0.0
        self._dialog: Optional[PhysicsLabDialog] = None

        self._latest_paper: Optional[ParsedPaper] = None
        self._latest_score: Optional[ParsedReportScore] = None
        self._last_tap_info: dict = {}
        self._last_result = '初始化中'
        self._last_error = ''

        self._reload_cfg()
        self.notifier = get_notifier()
        try:
            self.notifier.bind(api)
        except Exception:
            pass

        self._relay = _EventRelay()
        self._relay.paper_ready.connect(self._on_paper_ready_main, Qt.QueuedConnection)
        self._relay.score_ready.connect(self._on_score_ready_main, Qt.QueuedConnection)

        self._callback_token = secrets.token_hex(16)
        self._callback_srv = _TapCallbackServer(self._callback_token, self._handle_tap_event)
        self._callback_srv.start()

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
            return '隶属于 WebVPN全局代理 的大物实验助手附属插件（被动捕获预习答案与报告分数）。'

    @hook
    def get_parent_id(self) -> str:
        return PARENT_PLUGIN_ID

    @hook
    def on_setting(self, *_):
        self.open_window()

    def open_window(self):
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

        dlg = PhysicsLabDialog(self, parent=None)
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
            self.clear_latest()
            with self._state_lock:
                self._last_tap_info = {}
            info = self._get_parent_control_info()
            if info is not None and info.get('daemon_running'):
                threading.Thread(
                    target=lambda i=info: self._post_tap_unregister(info=i, timeout=(0.3, 0.5)),
                    name='PhysicsLabUnregister',
                    daemon=True,
                ).start()
        else:
            self._set_result('主插件已恢复，准备注册监听')
            QTimer.singleShot(400, self._on_tick)

    @hook
    def on_disable(self):
        self._cleanup(fast=False)
        self.api.logger.info(f'[{PLUGIN_NAME}] 附属插件已禁用并注销 Tap 监听')

    @hook
    def on_exit(self):
        self._cleanup(fast=True)

    # ── 配置与状态 ──

    def _reload_cfg(self):
        data = _ensure_config()
        sec = data.get('physics_lab') or {}
        self.target_hosts = _norm_hosts(sec.get('target_hosts'))
        self.direct_mode_intercept = bool(sec.get('direct_mode_intercept', True))
        self.auto_popup = bool(sec.get('auto_popup', True))
        self.allow_lan = bool(sec.get('allow_lan', False))

    def save_and_apply_settings(self, updates: dict) -> tuple[bool, str]:
        norm_updates = dict(updates or {})
        if 'target_hosts' in norm_updates:
            norm_updates['target_hosts'] = _norm_hosts(norm_updates['target_hosts'])
        ok, err = _save_config_fields(norm_updates)
        if not ok:
            return False, f'保存失败: {err}'
        self._reload_cfg()
        run_bg(self._sync_register_bg, '应用大物实验监听配置')
        return True, '设置已保存并正在同步监听规则'

    def save_and_apply_settings_bg(self, updates: dict) -> tuple[bool, str]:
        """在后台线程中完成配置落盘、热重载与内核同步（避免 UI 线程写盘或锁竞争）。"""
        norm_updates = dict(updates or {})
        if 'target_hosts' in norm_updates:
            norm_updates['target_hosts'] = _norm_hosts(norm_updates['target_hosts'])
        ok, err = _save_config_fields(norm_updates)
        if not ok:
            return False, f'保存失败: {err}'
        self._reload_cfg()
        if self._stop_requested:
            return True, '设置已保存'
        with self._sync_lock:
            info = self._get_parent_control_info()
            if info is None or info.get('stop_requested'):
                self._parent_enabled = False
                self._set_result('等待主插件「WebVPN全局代理」启用')
                return True, '设置已保存（等待主插件启用后生效）'
            if not info.get('daemon_running'):
                self._set_result('等待 WebVPN 代理内核启动')
                return True, '设置已保存（等待代理内核启动后同步）'
            st = self._fetch_kernel_status(info, timeout=(0.25, 0.8))
            if st is None:
                self._set_result('等待 WebVPN 代理内核启动')
                return True, '设置已保存（暂未连上代理内核）'
            ok_reg, err_reg = self._post_tap_register(info)
            if ok_reg:
                return True, '设置已保存并已同步监听规则'
            return False, f'设置已保存，但注册监听失败: {err_reg}'

    def is_daemon_known_running(self) -> bool:
        info = self._get_parent_control_info()
        return bool(info is not None and not info.get('stop_requested') and info.get('daemon_running'))

    def _finish_pending_http_close_locked(self):
        if getattr(self, '_http_close_pending', False):
            self._http_close_pending = False
            try:
                self._http.close()
            except Exception:
                pass

    def _close_http_nonblocking(self):
        lock = getattr(self, '_http_lock', None)
        if lock is None:
            return
        if lock.acquire(blocking=False):
            try:
                self._http_close_pending = False
                self._http.close()
            except Exception:
                pass
            finally:
                lock.release()
        else:
            self._http_close_pending = True

    def apply_settings(self):
        """兼容通用 config.toml 编辑器保存后的热重载回调。"""
        self._reload_cfg()
        run_bg(self._sync_register_bg, '重载大物实验监听配置')

    def get_latest_paper(self) -> Optional[ParsedPaper]:
        with self._state_lock:
            return self._latest_paper

    def get_latest_score(self) -> Optional[ParsedReportScore]:
        with self._state_lock:
            return self._latest_score

    def clear_latest(self):
        with self._state_lock:
            self._latest_paper = None
            self._latest_score = None

    def _set_result(self, text: str, *, error: str = ''):
        with self._state_lock:
            self._last_result = str(text or '')
            self._last_error = str(error or '')

    # ── 主插件 & Go 内核 Tap 注册 ──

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

    def _build_tap_registration(self) -> dict:
        return {
            'id': TAP_ID,
            'enabled': True,
            'direct_intercept': bool(self.direct_mode_intercept),
            'allow_lan': bool(self.allow_lan),
            'callback_url': self._callback_srv.url if self._callback_srv else '',
            'callback_token': self._callback_token,
            'rules': [
                {
                    'id': 'paper_xml',
                    'hosts': list(self.target_hosts),
                    'path_contains': ['FindPaperContentByPaperID'],
                    'max_body_bytes': 24 * 1024 * 1024,
                },
                {
                    'id': 'report_score',
                    'hosts': list(self.target_hosts),
                    'body_prefixes': ['{"Score":'],
                    'max_body_bytes': 1 * 1024 * 1024,
                },
            ],
        }

    @staticmethod
    def _extract_my_tap(status_data: Optional[dict]) -> Optional[dict]:
        if not isinstance(status_data, dict):
            return None
        tap_obj = status_data.get('tap')
        if not isinstance(tap_obj, dict):
            return None
        subs = tap_obj.get('subscribers')
        if not isinstance(subs, list):
            return None
        for item in subs:
            if isinstance(item, dict) and item.get('id') == TAP_ID:
                return dict(item)
        return None

    def _fetch_kernel_status(self, info: dict, timeout=(0.5, 1.5)) -> Optional[dict]:
        port = int(info.get('control_port') or 18119)
        url = f'http://127.0.0.1:{port}/status'
        with self._http_lock:
            try:
                r = self._http.get(url, timeout=timeout)
                if r.status_code == 200:
                    data = r.json()
                    if isinstance(data, dict):
                        sub = self._extract_my_tap(data)
                        with self._state_lock:
                            self._last_tap_info = sub or {}
                        return data
            except Exception:
                pass
            finally:
                self._finish_pending_http_close_locked()
        return None

    def _post_tap_register(self, info: dict) -> tuple[bool, str]:
        port = int(info.get('control_port') or 18119)
        token = str(info.get('control_token') or '')
        headers = {'Connection': 'close'}
        if token:
            headers['X-Control-Token'] = token
        with self._http_lock:
            try:
                r = self._http.post(
                    f'http://127.0.0.1:{port}/tap/register',
                    json=self._build_tap_registration(),
                    headers=headers,
                    timeout=(0.5, 2.5),
                )
                if r.status_code == 200:
                    data = r.json()
                    sub = self._extract_my_tap(data)
                    with self._state_lock:
                        self._last_tap_info = sub or {}
                    self._set_result('监听规则已注册')
                    return True, ''
                err = r.text.strip() or f'HTTP {r.status_code}'
                self._set_result('注册失败', error=f'内核拒绝注册监听: {err}')
                return False, err
            except Exception as e:
                self._set_result('注册失败', error=str(e))
                return False, str(e)
            finally:
                self._finish_pending_http_close_locked()

    def _post_tap_unregister(self, info: Optional[dict] = None, timeout=(0.3, 0.5)) -> tuple[bool, str]:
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
                    f'http://127.0.0.1:{port}/tap/unregister',
                    json={'id': TAP_ID},
                    headers=headers,
                    timeout=timeout,
                )
                if r.status_code == 200:
                    with self._state_lock:
                        self._last_tap_info = {}
                    return True, ''
                return False, r.text
        except Exception as e:
            return False, str(e)

    def _on_tick(self):
        if self._stop_requested or self._tick_busy:
            return
        self._tick_busy = True

        def done(_res):
            self._tick_busy = False

        run_bg(self._sync_tick_bg, '大物实验Tap后台同步', done, log_level=None)

    def _sync_register_bg(self):
        if self._stop_requested:
            return
        with self._sync_lock:
            info = self._get_parent_control_info()
            if info is None or info.get('stop_requested'):
                self._parent_enabled = False
                self._set_result('等待主插件「WebVPN全局代理」启用')
                return
            if not info.get('daemon_running'):
                now = time.monotonic()
                if (now - self._last_offline_probe_ts) < 15.0:
                    self._set_result('等待 WebVPN 代理内核启动')
                    return
                self._last_offline_probe_ts = now
                st = self._fetch_kernel_status(info, timeout=(0.25, 0.8))
            else:
                self._last_offline_probe_ts = 0.0
                st = self._fetch_kernel_status(info)
            if st is None:
                self._set_result('等待 WebVPN 代理内核启动')
                return
            self._post_tap_register(info)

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

            if not info.get('daemon_running'):
                now = time.monotonic()
                if (now - self._last_offline_probe_ts) < 15.0:
                    self._set_result('等待 WebVPN 代理内核启动')
                    return
                self._last_offline_probe_ts = now
                st = self._fetch_kernel_status(info, timeout=(0.25, 0.8))
            else:
                self._last_offline_probe_ts = 0.0
                st = self._fetch_kernel_status(info)
            if st is None:
                self._set_result('等待 WebVPN 代理内核启动')
                return

            if 'tap' not in st:
                self._set_result('代理内核版本不支持 HTTP Tap', error='请重启或重新编译 webvpn_proxy.exe')
                return

            sub = self._extract_my_tap(st)
            want_hosts = sorted(self.target_hosts)
            drift = (
                sub is None
                or not bool(sub.get('enabled'))
                or bool(sub.get('direct_intercept')) != self.direct_mode_intercept
                or bool(sub.get('allow_lan')) != self.allow_lan
                or sorted(str(h).lower() for h in (sub.get('hosts') or [])) != want_hosts
            )
            if drift:
                self._post_tap_register(info)

    # ── Tap 事件接收与主线程更新 ──

    def _handle_tap_event(self, evt: dict):
        if self._stop_requested:
            return
        rule_id = str(evt.get('rule_id') or '')
        body_b64 = str(evt.get('body_b64') or '')
        if not body_b64:
            return
        try:
            raw_bytes = base64.b64decode(body_b64)
            content_type = str(evt.get('content_type') or '')
            source_url = str(evt.get('url') or '')
            captured_at = time.strftime('%H:%M:%S')
            text = decode_response_bytes(raw_bytes, content_type)

            if rule_id == 'paper_xml':
                paper = parse_paper_xml(text, captured_at=captured_at, source_url=source_url)
                if not self._stop_requested:
                    self._relay.paper_ready.emit(paper)
            elif rule_id == 'report_score':
                score = parse_report_score_json(text, captured_at=captured_at, source_url=source_url)
                if score is not None and not self._stop_requested:
                    self._relay.score_ready.emit(score)
        except Exception as e:
            logger = getattr(getattr(self, 'api', None), 'logger', None)
            if logger is not None:
                try:
                    logger.warning(f'[{PLUGIN_NAME}] 解析 Tap 事件({rule_id})失败: {e}')
                except Exception:
                    pass

    def _notify_and_present(self, title: str, body: str):
        try:
            self.notifier.notify(title, body, on_click=self.open_window)
        except Exception:
            pass
        dlg = getattr(self, '_dialog', None)
        if dlg is not None:
            try:
                if dlg.isVisible():
                    return
            except RuntimeError:
                self._dialog = None
        if self.auto_popup:
            self.open_window()

    def _on_paper_ready_main(self, paper: ParsedPaper):
        if self._stop_requested or not isinstance(paper, ParsedPaper):
            return
        with self._state_lock:
            self._latest_paper = paper
        dlg = getattr(self, '_dialog', None)
        if dlg is not None:
            try:
                if dlg.isVisible():
                    dlg.update_paper(paper)
            except RuntimeError:
                self._dialog = None
        img_hint = f'（含 {paper.total_images} 张图）' if paper.total_images else ''
        self._notify_and_present(
            '已捕获大物实验预习答案',
            f'{paper.paper_name} · 共 {len(paper.questions)} 题{img_hint}',
        )

    def _on_score_ready_main(self, score: ParsedReportScore):
        if self._stop_requested or not isinstance(score, ParsedReportScore):
            return
        with self._state_lock:
            self._latest_score = score
        dlg = getattr(self, '_dialog', None)
        if dlg is not None:
            try:
                if dlg.isVisible():
                    dlg.update_score(score)
            except RuntimeError:
                self._dialog = None
        self._notify_and_present(
            '已捕获实验报告机改成绩',
            f'你的实验报告成绩为：{score.score_text} 分',
        )

    def get_status_snapshot(self) -> dict:
        with self._state_lock:
            tap_info = dict(self._last_tap_info)
            last_result = self._last_result
            last_error = self._last_error
        info = self._get_parent_control_info()
        if info is None or info.get('stop_requested'):
            state = 'waiting_parent'
        elif not info.get('daemon_running'):
            state = 'daemon_offline'
        elif tap_info.get('enabled'):
            state = 'listening'
        elif last_error:
            state = 'error'
        else:
            state = 'idle'
        return {
            'state': state,
            'target_hosts': list(self.target_hosts),
            'direct_mode_intercept': bool(self.direct_mode_intercept),
            'auto_popup': bool(self.auto_popup),
            'allow_lan': bool(self.allow_lan),
            'event_count': int(tap_info.get('event_count') or 0),
            'last_result': last_result,
            'last_error': last_error or str(tap_info.get('last_error') or ''),
        }

    def fetch_status_snapshot(self) -> dict:
        info = self._get_parent_control_info()
        if info is not None and not info.get('stop_requested') and info.get('daemon_running'):
            self._fetch_kernel_status(info)
        return self.get_status_snapshot()

    def _cleanup(self, *, fast: bool):
        if getattr(self, '_stop_requested', False):
            return
        self._stop_requested = True
        if getattr(self, '_tick_timer', None) is not None:
            try:
                self._tick_timer.stop()
            except Exception:
                pass
            self._tick_timer = None
        dlg = getattr(self, '_dialog', None)
        self._dialog = None
        if dlg is not None:
            try:
                dlg.close()
            except Exception:
                pass
        self.clear_latest()

        info = self._get_parent_control_info()
        cb_srv = getattr(self, '_callback_srv', None)
        self._callback_srv = None
        unreg_timeout = (0.15, 0.25) if fast else (0.3, 0.5)

        def _bg_cleanup():
            if info is not None and info.get('daemon_running'):
                try:
                    self._post_tap_unregister(info=info, timeout=unreg_timeout)
                except Exception:
                    pass
            if cb_srv is not None:
                try:
                    cb_srv.stop()
                except Exception:
                    pass
            self._close_http_nonblocking()

        threading.Thread(
            target=_bg_cleanup,
            name='PhysicsLabCleanup',
            daemon=True,
        ).start()
