# WebVPN 全局代理插件 - 集成 STU-WebVPN4All 透明代理与 TUN 引擎
# 本插件来自于 GitHub 用户 easyhard007 (https://github.com/easyhard007) 的贡献
# 剔除重复的校园网登录/流量查询、浏览器弹窗登录与独立托盘，复用 Touda WiFi 自动登录与设置体系

import errno
import json
import logging
import os
import secrets
import subprocess
import tempfile
import threading
import time
import weakref
import webbrowser
from http.client import RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import pluggy
import requests
import tomlkit
from urllib3.exceptions import ProtocolError as Urllib3ProtocolError

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel, CaptionLabel, CardWidget, ComboBox,
    FluentIcon as FIF, FlowLayout, LineEdit, PrimaryPushButton,
    PushButton, StrongBodyLabel, SwitchButton, TransparentPushButton,
)

from plugin_sdk import PluginMenu, PluginSDK
from src.touda import run_bg
from ui.components.frameless_dialog import (
    FramelessDialog, _position_dialog, _theme_colors, show_toast,
)
from ui.components.settings_cards import FormFieldRow, StatusPill, theme_palette

PLUGIN_NAME = 'WebVPN全局代理'
PLUGIN_VERSION = '1.0.0'
PLUGIN_AUTHOR = 'easyhard007 (https://github.com/easyhard007)'
PLUGIN_PATH = Path(__file__).parent
PLUGIN_CFG = PLUGIN_PATH / 'config.toml'
PROXY_EXE = PLUGIN_PATH / 'bin' / 'webvpn_proxy.exe'

hook = pluggy.HookimplMarker("toudawifi")

_DEFAULT_CFG = {
    'proxy': {
        'auto_start': True,
        'proxy_port': 18118,
        'control_port': 18119,
        'auto_sync_twfid': True,
        'sync_interval_sec': 5,
        'enable_poll_log': True,
        'auto_switch_off_campus': False,
        'trust_clash_override': False,
    }
}

_MODE_OPTIONS = [
    ('campus', '仅校内 + 学术（推荐）'),
    ('all', '全局模式（除绕过名单外全部走 WebVPN）'),
    ('direct', '直连模式（暂不走 WebVPN）'),
]

_MODE_LABELS = {
    'campus': '校内+学术',
    'all': '全局模式',
    'direct': '直连模式',
}

_TRACKED_MANUAL_SETTING_KEYS = frozenset({
    'proxy_enabled',
    'system_proxy',
    'tun_enabled',
    'direct_passthrough',
})


_CFG_LOCK = threading.Lock()


def _atomic_dump_cfg(data: dict):
    PLUGIN_CFG.parent.mkdir(parents=True, exist_ok=True)
    content = tomlkit.dumps(data)
    fd, tmp_path = tempfile.mkstemp(prefix='.cfg_', suffix='.tmp', dir=str(PLUGIN_CFG.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
            f.flush()
        for attempt in range(4):
            try:
                os.replace(tmp_path, PLUGIN_CFG)
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.015 * (attempt + 1))
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _ensure_config_locked() -> dict:
    data = {}
    if PLUGIN_CFG.exists():
        try:
            with open(PLUGIN_CFG, 'r', encoding='utf-8') as f:
                data = tomlkit.load(f)
        except Exception:
            data = {}

    changed = False
    for sec, kvs in _DEFAULT_CFG.items():
        if sec not in data or not isinstance(data[sec], dict):
            data[sec] = {}
            changed = True
        for k, v in kvs.items():
            if k not in data[sec]:
                data[sec][k] = v
                changed = True

    if changed or not PLUGIN_CFG.exists():
        try:
            _atomic_dump_cfg(data)
        except Exception:
            pass
    return data


def _ensure_config() -> dict:
    """读取或初始化插件 config.toml（线程安全 + 原子写）"""
    with _CFG_LOCK:
        return _ensure_config_locked()


def _update_proxy_cfg_field(key: str, value) -> tuple[bool, str]:
    """线程安全地原子更新 config.toml 中 [proxy] 节的单个字段"""
    with _CFG_LOCK:
        data = _ensure_config_locked()
        if 'proxy' not in data or not isinstance(data['proxy'], dict):
            data['proxy'] = {}
        data['proxy'][key] = value
        try:
            _atomic_dump_cfg(data)
        except Exception as e:
            return False, f'保存配置失败: {e}'
    return True, ''


def _toast(kind: str, title: str, content: str, duration: int = 3000, parent=None, logger=None):
    show_toast(kind, title, content, duration=duration, parent=parent, logger=logger)


def _run_bg(fn, name: str, callback=None, log_level=logging.INFO):
    run_bg(fn, name, callback, log_level=log_level)


def _iter_exception_chain(exc: BaseException):
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        cid = id(cur)
        if cid in seen:
            continue
        seen.add(cid)
        yield cur
        cause = getattr(cur, '__cause__', None)
        if isinstance(cause, BaseException):
            stack.append(cause)
        ctx = getattr(cur, '__context__', None)
        if isinstance(ctx, BaseException):
            stack.append(ctx)
        for arg in getattr(cur, 'args', ()) or ():
            if isinstance(arg, BaseException):
                stack.append(arg)


def _is_conn_refused_error(exc: BaseException) -> bool:
    for cur in _iter_exception_chain(exc):
        if isinstance(cur, ConnectionRefusedError):
            return True
        if getattr(cur, 'winerror', None) == 10061:
            return True
        if getattr(cur, 'errno', None) in (errno.ECONNREFUSED, 10061):
            return True
        msg = str(cur).lower()
        if 'winerror 10061' in msg or 'connection refused' in msg:
            return True
    return False


def _is_stale_keepalive_error(exc: BaseException) -> bool:
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return False
    if _is_conn_refused_error(exc):
        return False
    for cur in _iter_exception_chain(exc):
        if isinstance(
            cur,
            (RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, Urllib3ProtocolError),
        ):
            return True
    return False


class _TwfidReceiver(QObject):
    """主线程 QObject 接收器，用于安全接收 api.webvpn.twfid_update 信号"""

    def __init__(self, cb):
        super().__init__()
        self._cb = cb

    def on_twfid(self, twfid: str):
        if callable(self._cb):
            self._cb(twfid)


class _HostNotifyRelay(QObject):
    """将后台线程对宿主 UI 刷新的请求通过 QueuedConnection 安全投递至 Qt 主线程"""

    _display_sig = Signal()
    _proxy_changed_sig = Signal()
    _resync_poll_sig = Signal(int)

    def __init__(self, on_display, on_proxy_changed, on_resync_poll=None):
        super().__init__()
        app = QApplication.instance()
        if app is not None and self.thread() is not app.thread():
            self.moveToThread(app.thread())
        self._on_display = on_display
        self._on_proxy_changed = on_proxy_changed
        self._on_resync_poll = on_resync_poll
        self._display_sig.connect(self._handle_display, Qt.QueuedConnection)
        self._proxy_changed_sig.connect(self._handle_proxy_changed, Qt.QueuedConnection)
        self._resync_poll_sig.connect(self._handle_resync_poll, Qt.QueuedConnection)

    def _handle_display(self):
        if callable(self._on_display):
            self._on_display()

    def _handle_proxy_changed(self):
        if callable(self._on_proxy_changed):
            self._on_proxy_changed()

    def _handle_resync_poll(self, delay_ms: int):
        cb = self._on_resync_poll
        if not callable(cb):
            return
        delay = max(0, int(delay_ms or 0))
        if delay <= 0:
            cb()
        else:
            QTimer.singleShot(delay, cb)


class _ReloginCallbackServer:
    """本地轻量回调服务：供 Go 引擎在 TWFID 失效时触发主程序自动重登"""

    def __init__(self, token: str, on_relogin):
        self.token = token
        self.on_relogin = on_relogin
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.url = ''

    def start(self):
        token = self.token
        on_relogin = self.on_relogin

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path != '/relogin':
                    self.send_response(404)
                    self.end_headers()
                    return
                if token and self.headers.get('X-Control-Token', '') != token:
                    self.send_response(403)
                    self.end_headers()
                    return
                try:
                    length = int(self.headers.get('Content-Length') or '0')
                except ValueError:
                    length = 0
                raw = self.rfile.read(min(length, 4096)) if length > 0 else b'{}'
                try:
                    req = json.loads(raw.decode('utf-8') or '{}')
                except Exception:
                    req = {}
                manual = bool(req.get('manual', False))
                ok, twfid, err = on_relogin(manual)
                body = json.dumps({'ok': ok, 'twfid': twfid, 'error': err}).encode('utf-8')
                self.send_response(200 if ok else 500)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                return

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self._server.daemon_threads = True
        port = self._server.server_address[1]
        self.url = f'http://127.0.0.1:{port}/relogin'
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name='WebVPNProxyReloginCallback',
            daemon=True,
        )
        self._thread.start()

    def stop(self):
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        self._thread = None


class WebVPNProxyDialog(FramelessDialog):
    """原生 Fluent 风格 WebVPN 全局代理控制面板"""

    def __init__(self, plugin: 'Plugin', parent=None):
        super().__init__(parent, resizable=True, stay_on_top=False)
        self.plugin = plugin
        self._syncing_ui = False
        self._busy = False
        self._disposed = False
        self._refreshing = False

        self.setWindowTitle(f'{PLUGIN_NAME} - 控制台')
        self._title_label.setText(f'{PLUGIN_NAME} 控制台')

        _, text, sec, border = _theme_colors()

        scroll = QScrollArea(self._outer)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        try:
            scroll.viewport().setStyleSheet('background: transparent;')
        except Exception:
            pass

        body = QWidget(scroll)
        body.setStyleSheet('background: transparent;')
        self._scroll = scroll
        self._body = body
        self._vbox = QVBoxLayout(body)
        self._vbox.setContentsMargins(2, 2, 6, 2)
        self._vbox.setSpacing(12)

        self._build_status_card(text, sec)
        self._build_routing_card(text, sec)
        self._build_clash_card(text, sec)
        self._vbox.addStretch(1)

        scroll.setWidget(body)
        self.add_content(scroll, 1)

        btn_web = PushButton(FIF.GLOBE, '打开网页控制台', self._outer)
        btn_web.clicked.connect(self._open_web_panel)
        btn_cfg = PushButton(FIF.SETTING, '启动参数配置', self._outer)
        btn_cfg.clicked.connect(self._open_toml_config)
        btn_close = PrimaryPushButton(FIF.CLOSE, '关闭', self._outer)
        btn_close.setFixedWidth(96)
        btn_close.clicked.connect(self.accept)
        self.add_buttons(btn_web, btn_cfg, btn_close)
        self.fit_initial_size(740, 680, min_w=600, min_h=480, parent=parent)
        self.disable_auto_default()

        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._refresh_async)
        self._timer.start()

        self._render_from_status(self.plugin.get_cached_status())
        self._refresh_async()

    def closeEvent(self, event):
        self._disposed = True
        self._timer.stop()
        super().closeEvent(event)

    def reject(self):
        self._disposed = True
        self._timer.stop()
        super().reject()

    def accept(self):
        self._disposed = True
        self._timer.stop()
        super().accept()

    # ── UI 构建 ──

    @staticmethod
    def _configure_wrap_label(label: QLabel) -> QLabel:
        """启用自动换行并忽略单行最小宽约束，防止长文本撑破滚动视口。"""
        label.setWordWrap(True)
        sp = label.sizePolicy()
        sp.setHorizontalPolicy(QSizePolicy.Ignored)
        sp.setVerticalPolicy(QSizePolicy.Preferred)
        sp.setHeightForWidth(True)
        label.setSizePolicy(sp)
        return label

    @staticmethod
    def _make_flow_button_row(parent: QWidget, *buttons: QWidget) -> QWidget:
        """可自动换行的按钮行容器，避免窄窗口或高 DPI 下撑宽卡片。"""
        wrap = QWidget(parent)
        wrap.setStyleSheet('background: transparent;')
        fl = FlowLayout(wrap, needAni=False)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setHorizontalSpacing(8)
        fl.setVerticalSpacing(8)
        for btn in buttons:
            btn.setParent(wrap)
            fl.addWidget(btn)
        return wrap

    def _make_card(self, title: str, text_color: str) -> tuple[CardWidget, QVBoxLayout]:
        card = CardWidget(self._body)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)
        hdr = self._configure_wrap_label(StrongBodyLabel(title, card))
        hdr.setStyleSheet(f'color: {text_color}; font-size: 14px; background: transparent;')
        if not hasattr(self, '_theme_hdrs'):
            self._theme_hdrs = []
        self._theme_hdrs.append(hdr)
        lay.addWidget(hdr)
        self._vbox.addWidget(card)
        return card, lay

    def _on_theme_changed(self):
        _, text_color, sec_color, _ = _theme_colors()
        for hdr in getattr(self, '_theme_hdrs', ()):
            try:
                hdr.setStyleSheet(f'color: {text_color}; font-size: 14px; background: transparent;')
            except RuntimeError:
                pass
        for lbl in (
            getattr(self, 'lblTrafficState', None),
            getattr(self, 'lblAuthState', None),
            getattr(self, 'lblSsoState', None),
            getattr(self, 'lblPhysicsState', None),
            getattr(self, 'lblCaState', None),
        ):
            if lbl is not None:
                try:
                    lbl.setStyleSheet(f'color: {sec_color}; background: transparent;')
                except RuntimeError:
                    pass

    def _make_switch_row(self, parent_lay: QVBoxLayout, card: QWidget,
                         title: str, desc: str, sec_color: str,
                         on_toggle) -> SwitchButton:
        row = QWidget(card)
        row.setStyleSheet('background: transparent;')
        hl = QHBoxLayout(row)
        hl.setContentsMargins(0, 2, 0, 2)
        hl.setSpacing(12)

        left = QVBoxLayout()
        left.setSpacing(2)
        lbl = self._configure_wrap_label(BodyLabel(title, row))
        sub = self._configure_wrap_label(CaptionLabel(desc, row))
        sub.setStyleSheet(f'color: {sec_color}; background: transparent;')
        left.addWidget(lbl)
        left.addWidget(sub)
        hl.addLayout(left, 1)

        sw = SwitchButton(row)
        sw.setOnText('开')
        sw.setOffText('关')
        sw.checkedChanged.connect(on_toggle)
        hl.addWidget(sw)
        parent_lay.addWidget(row)
        return sw

    def _build_status_card(self, text_color: str, sec_color: str):
        card, lay = self._make_card('运行状态与认证联动', text_color)

        self.lblServiceState = self._configure_wrap_label(BodyLabel('正在查询代理引擎状态…', card))
        self.lblTrafficState = self._configure_wrap_label(CaptionLabel('代理流量: -', card))
        self.lblTrafficState.setStyleSheet(f'color: {sec_color}; background: transparent;')
        self.lblAuthState = self._configure_wrap_label(CaptionLabel('WebVPN TWFID: -', card))
        self.lblAuthState.setStyleSheet(f'color: {sec_color}; background: transparent;')
        self.lblSsoState = self._configure_wrap_label(CaptionLabel('SSO 登录态同步: -', card))
        self.lblSsoState.setStyleSheet(f'color: {sec_color}; background: transparent;')
        self.lblPhysicsState = self._configure_wrap_label(CaptionLabel('大物实验助手: -', card))
        self.lblPhysicsState.setStyleSheet(f'color: {sec_color}; background: transparent;')
        self.lblCaState = self._configure_wrap_label(CaptionLabel('本地 HTTPS 根证书: -', card))
        self.lblCaState.setStyleSheet(f'color: {sec_color}; background: transparent;')

        lay.addWidget(self.lblServiceState)
        lay.addWidget(self.lblTrafficState)
        lay.addWidget(self.lblAuthState)
        lay.addWidget(self.lblSsoState)
        lay.addWidget(self.lblPhysicsState)
        lay.addWidget(self.lblCaState)

        self.btnDaemon = PushButton(FIF.POWER_BUTTON, '启动内核', card)
        self.btnDaemon.clicked.connect(self._toggle_daemon)
        self.btnRelogin = PrimaryPushButton(FIF.SYNC, '刷新 WebVPN 登录', card)
        self.btnRelogin.clicked.connect(self._trigger_relogin)
        self.btnSsoSetting = PushButton(FIF.SETTING, 'SSO 同步设置', card)
        self.btnSsoSetting.clicked.connect(self._open_sso_settings)
        self.btnPhysicsLab = PushButton(FIF.DOCUMENT, '大物实验助手', card)
        self.btnPhysicsLab.clicked.connect(self._open_physics_lab)
        self.btnInstallCA = PushButton(FIF.CERTIFICATE, '安装根证书', card)
        self.btnInstallCA.clicked.connect(lambda: self._cert_action('install'))
        self.btnUninstallCA = PushButton(FIF.DELETE, '卸载证书', card)
        self.btnUninstallCA.clicked.connect(lambda: self._cert_action('uninstall'))
        lay.addWidget(self._make_flow_button_row(
            card, self.btnDaemon, self.btnRelogin, self.btnSsoSetting,
            self.btnPhysicsLab, self.btnInstallCA, self.btnUninstallCA,
        ))

        self.swPollLog = self._make_switch_row(
            lay, card, '输出状态轮询日志 (DEBUG)',
            '轮询日志已降为 DEBUG 级别；关闭后将完全禁止插件轮询状态写入日志',
            sec_color, self._on_toggle_poll_log,
        )

    def _build_routing_card(self, text_color: str, sec_color: str):
        card, lay = self._make_card('分流规则与工作模式', text_color)

        mode_row = QHBoxLayout()
        mode_row.setSpacing(12)
        mode_lbl = BodyLabel('分流规则', card)
        self.cmbMode = ComboBox(card)
        for key, label in _MODE_OPTIONS:
            self.cmbMode.addItem(label, userData=key)
        self.cmbMode.setMinimumWidth(0)
        cmb_sp = self.cmbMode.sizePolicy()
        cmb_sp.setHorizontalPolicy(QSizePolicy.Ignored)
        self.cmbMode.setSizePolicy(cmb_sp)
        self.cmbMode.currentIndexChanged.connect(self._on_mode_changed)
        mode_row.addWidget(mode_lbl)
        mode_row.addWidget(self.cmbMode, 1)
        lay.addLayout(mode_row)

        self.swProxy = self._make_switch_row(
            lay, card, '本地 HTTP / SOCKS5 混合代理',
            '开启后在同一端口监听 HTTP/HTTPS 与 SOCKS5 (TCP+UDP)，供系统代理、局域网共享及 Clash 节点使用',
            sec_color, lambda v: self._post_setting({'proxy_enabled': v}),
        )
        self.swSysProxy = self._make_switch_row(
            lay, card, '设为 Windows 系统代理',
            '自动设置系统代理并在退出/禁用时还原（与 Clash 互斥，被外部占用会自动退让）',
            sec_color, lambda v: self._post_setting({'system_proxy': v}),
        )
        self.swTun = self._make_switch_row(
            lay, card, 'TUN 虚拟网卡全系统接管',
            '使用 Wintun 接管系统 TCP/UDP/DNS；检测到 Clash TUN 时自动避让并开启混合端口接力',
            sec_color, lambda v: self._post_setting({'tun_enabled': v}),
        )
        self.swDirectPass = self._make_switch_row(
            lay, card, '直连规则允许直连透传',
            '开启时游戏 UDP、非 Web 协议、非校内网关超时及 TLS 不兼容客户端自动经物理网卡直连透传；关闭时统一阻断防消耗流量',
            sec_color, lambda v: self._post_setting({'direct_passthrough': v}),
        )
        self.swAcademic = self._make_switch_row(
            lay, card, '校内模式包含学术资源',
            '在「仅校内 + 学术」模式下自动通过 WebVPN 访问知网、IEEE、Springer 等学术库',
            sec_color, lambda v: self._post_setting({'include_academic': v}),
        )
        self.swBypassLan = self._make_switch_row(
            lay, card, '本机局域网 IP 直连避让',
            '自动放行当前物理网卡所在局域网网段（避免家用路由器、手机热点网关与本地 NAS 误走 WebVPN）',
            sec_color, lambda v: self._post_setting({'bypass_local_lan': v}),
        )
        self.swAutoOffCampus = self._make_switch_row(
            lay, card, '校外自动切换校内代理 / 回校恢复原模式',
            '离开校园网时自动切为「校内+学术」并开启系统代理（避让 Clash/TUN）；回到校园网后若期间无手动修改，自动恢复原校内代理模式与开关状态',
            sec_color, self._on_toggle_auto_off_campus,
        )
        self.swLan = self._make_switch_row(
            lay, card, '允许局域网共享连接',
            '监听 0.0.0.0，同一 Wi-Fi 下的手机/平板可配置代理并从网页控制台下载根证书',
            sec_color, lambda v: self._post_setting({'allow_lan': v}),
        )

    def _build_clash_card(self, text_color: str, sec_color: str):
        card, lay = self._make_card('Clash 联动与扩展工具', text_color)

        self.swUpstream = self._make_switch_row(
            lay, card, '通过上游 Clash 代理访问 WebVPN 网关',
            '开启后连接 webvpn.stu.edu.cn 将经下方 HTTP 代理中转；关闭则直接物理网卡直连',
            sec_color, lambda v: self._post_setting({'use_upstream_proxy': v}),
        )
        self.swTrustClash = self._make_switch_row(
            lay, card, '已接入 Clash 扩展脚本（视为代理生效）',
            '仅使用 Clash 系统代理（未开 Clash TUN）转发 STU-WebVPN 节点时开启，使悬浮球显示 VPN 活跃态并启用智能直开原网址',
            sec_color, self._on_toggle_trust_clash,
        )

        up_row = QHBoxLayout()
        up_row.setSpacing(8)
        self.txtUpstream = LineEdit(card)
        self.txtUpstream.setMinimumWidth(0)
        self.txtUpstream.setPlaceholderText('上游代理地址，如 http://127.0.0.1:7890')
        btn_save_up = PushButton(FIF.SAVE, '保存地址', card)
        btn_save_up.clicked.connect(self._save_upstream)
        up_row.addWidget(self.txtUpstream, 1)
        up_row.addWidget(btn_save_up)
        lay.addLayout(up_row)

        btn_clash = PushButton(FIF.DOWNLOAD, '导出 Clash 扩展脚本', card)
        btn_clash.clicked.connect(self._export_clash_script)
        btn_pac = PushButton(FIF.COPY, '复制 PAC 地址', card)
        btn_pac.clicked.connect(self._copy_pac_url)
        lay.addWidget(self._make_flow_button_row(card, btn_clash, btn_pac))

    # ── 状态刷新 ──

    def _refresh_async(self):
        if self._disposed or self._busy or self._refreshing:
            return
        self._refreshing = True

        def done(st):
            self._refreshing = False
            if self._disposed or isinstance(st, Exception):
                return
            try:
                if self.isVisible():
                    self._render_from_status(st)
            except RuntimeError:
                pass

        lvl = logging.DEBUG if self.plugin.enable_poll_log else None
        _run_bg(self.plugin.fetch_status, 'WebVPN代理状态刷新', done, log_level=lvl)

    def _set_switch(self, sw: SwitchButton, val: bool):
        sw.blockSignals(True)
        sw.setChecked(bool(val))
        sw.blockSignals(False)

    def _render_from_status(self, st: Optional[dict]):
        self._syncing_ui = True
        try:
            self._set_switch(self.swPollLog, self.plugin.enable_poll_log)
            self._set_switch(self.swAutoOffCampus, self.plugin.auto_switch_off_campus)
            self._set_switch(self.swTrustClash, self.plugin.trust_clash_override)
            pm = getattr(getattr(self.plugin, 'api', None), 'pm', None)
            sso_enabled = (
                pm is not None
                and callable(getattr(pm, 'get_plugin_object', None))
                and pm.get_plugin_object('WebVPN代理/sso_sync') is not None
            )
            physics_enabled = (
                pm is not None
                and callable(getattr(pm, 'get_plugin_object', None))
                and pm.get_plugin_object('WebVPN代理/physics_lab') is not None
            )
            self.btnSsoSetting.setEnabled(sso_enabled)
            self.btnPhysicsLab.setEnabled(physics_enabled)
            if not st:
                exe_ok = PROXY_EXE.exists()
                self.lblServiceState.setText(
                    '代理内核未运行（点击「启动内核」开启服务）'
                    if exe_ok else f'未找到内核程序：{PROXY_EXE}'
                )
                self.btnDaemon.setText('启动内核')
                self.btnDaemon.setEnabled(exe_ok)
                self.lblTrafficState.setText('代理流量: -')
                self.lblAuthState.setText(
                    f'主程序 WebVPN TWFID: {"已就绪" if self.plugin.api.webvpn.twfid else "未登录"}'
                )
                self.lblSsoState.setText(
                    'SSO 登录态同步: 等待代理内核启动'
                    if sso_enabled
                    else 'SSO 登录态同步: 未启用（可在「设置 → 插件管理」启用）'
                )
                self.lblPhysicsState.setText(
                    '大物实验助手: 等待代理内核启动'
                    if physics_enabled
                    else '大物实验助手: 未启用（可在「设置 → 插件管理」启用）'
                )
                self.lblCaState.setText('本地 HTTPS 根证书: 内核未运行')
                for w in (self.cmbMode, self.swProxy, self.swSysProxy, self.swTun,
                          self.swDirectPass, self.swAcademic, self.swBypassLan, self.swLan, self.swUpstream,
                          self.btnInstallCA, self.btnUninstallCA):
                    w.setEnabled(False)
                return

            for w in (self.cmbMode, self.swProxy, self.swSysProxy, self.swTun,
                      self.swDirectPass, self.swAcademic, self.swBypassLan, self.swLan, self.swUpstream,
                      self.btnInstallCA, self.btnUninstallCA):
                w.setEnabled(True)

            self.btnDaemon.setText('停止内核')
            self.btnDaemon.setEnabled(True)

            cfg = st.get('config') or {}
            auth = st.get('auth') or {}
            ca = st.get('ca') or {}
            stats = st.get('stats') or {}
            traffic = st.get('traffic') or {}
            tun = st.get('tun_status') or {}

            proxy_addr = st.get('proxy_addr') or (
                f"127.0.0.1:{cfg.get('proxy_port', 18118)}" if st.get('proxy_running') else '未监听'
            )
            tun_txt = 'TUN 运行中' if tun.get('running') else (
                'Clash TUN 避让(SOCKS5/HTTP混合接力)' if tun.get('standby_for_clash') else 'TUN 未开启'
            )
            sys_txt = '系统代理已接管' if st.get('system_proxy_active') else (
                f"被外部占用({st.get('system_proxy_external')})" if st.get('system_proxy_occupied') else '系统代理关'
            )
            self.lblServiceState.setText(f'运行中 · 代理 {proxy_addr} · {tun_txt} · {sys_txt}')

            p_up_txt = traffic.get('proxy_up_text') or traffic.get('up_text', '0 B')
            p_down_txt = traffic.get('proxy_down_text') or traffic.get('down_text', '0 B')
            d_up = int(traffic.get('direct_up_bytes') or 0)
            d_down = int(traffic.get('direct_down_bytes') or 0)
            direct_part = (
                f" · 直连 ↑ {traffic.get('direct_up_text', '0 B')} / ↓ {traffic.get('direct_down_text', '0 B')}"
                if (d_up > 0 or d_down > 0) else ''
            )
            self.lblTrafficState.setText(
                f"WebVPN ↑ {p_up_txt} / ↓ {p_down_txt}{direct_part} · "
                f"WebVPN {stats.get('proxied', 0)} · 直连 {stats.get('direct', 0)} · "
                f"阻断 {stats.get('blocked', 0)} · WS {stats.get('websocket', 0)}"
            )

            auth_state = '登录刷新中' if auth.get('login_in_progress') else (
                '已过期' if (not auth.get('has_twfid') or auth.get('session_expired')) else '有效'
            )
            self.lblAuthState.setText(
                f"TWFID: {auth.get('masked_twfid', '-')} ({auth_state}) · "
                f"保活: {auth.get('last_time', '-')} {auth.get('last_result', '')}"
            )
            sso_info = st.get('sso') if isinstance(st.get('sso'), dict) else {}
            if not sso_enabled:
                self.lblSsoState.setText('SSO 登录态同步: 未启用（可在「设置 → 插件管理」启用）')
            elif sso_info.get('paused'):
                self.lblSsoState.setText(
                    f"SSO 登录态同步: 登出保护暂停（剩余 {int(sso_info.get('paused_remaining_sec') or 0)}s）"
                )
            elif sso_info.get('login_in_progress'):
                self.lblSsoState.setText('SSO 登录态同步: 正在登录同步…')
            elif sso_info.get('has_session'):
                user = sso_info.get('username') or sso_info.get('host') or 'sso.stu.edu.cn'
                cnt = int(sso_info.get('inject_count') or 0)
                self.lblSsoState.setText(f'SSO 登录态同步: 已同步（{user} · 已注入 {cnt} 次）')
            elif sso_info.get('enabled'):
                self.lblSsoState.setText(
                    f"SSO 登录态同步: {sso_info.get('last_result') or '等待同步'}"
                )
            else:
                self.lblSsoState.setText('SSO 登录态同步: 等待向内核推送')

            tap_obj = st.get('tap') if isinstance(st.get('tap'), dict) else {}
            tap_subs = tap_obj.get('subscribers') if isinstance(tap_obj.get('subscribers'), list) else []
            phys_sub = next(
                (item for item in tap_subs if isinstance(item, dict) and item.get('id') == 'physics_lab'),
                None,
            )
            if not physics_enabled:
                self.lblPhysicsState.setText('大物实验助手: 未启用（可在「设置 → 插件管理」启用）')
            elif isinstance(phys_sub, dict) and phys_sub.get('enabled'):
                ev_cnt = int(phys_sub.get('event_count') or 0)
                self.lblPhysicsState.setText(f'大物实验助手: 监听中（已捕获 {ev_cnt} 次）')
            else:
                self.lblPhysicsState.setText('大物实验助手: 等待注册监听')

            ca_installed = bool(ca.get('installed'))
            self.lblCaState.setText(
                f"本地根证书: {'系统已信任' if ca_installed else '未安装（HTTPS 需安装后无警告）'} · "
                f"指纹 {ca.get('thumbprint', '-')[:16]}…"
            )

            mode = cfg.get('mode', 'campus')
            for i in range(self.cmbMode.count()):
                if self.cmbMode.itemData(i) == mode:
                    self.cmbMode.blockSignals(True)
                    self.cmbMode.setCurrentIndex(i)
                    self.cmbMode.blockSignals(False)
                    break

            self._set_switch(self.swProxy, bool(st.get('proxy_running')))
            self._set_switch(self.swSysProxy, bool(st.get('system_proxy_active')))
            self._set_switch(self.swTun, bool(cfg.get('tun_enabled') or tun.get('running') or tun.get('desired_enabled')))
            self._set_switch(self.swDirectPass, bool(cfg.get('direct_passthrough', True)))
            self._set_switch(self.swAcademic, bool(cfg.get('include_academic', True)))
            self._set_switch(self.swBypassLan, bool(cfg.get('bypass_local_lan', True)))
            self._set_switch(self.swLan, bool(cfg.get('allow_lan')))
            self._set_switch(self.swUpstream, bool(cfg.get('use_upstream_proxy')))
            if not self.txtUpstream.hasFocus():
                self.txtUpstream.setText(str(cfg.get('upstream_proxy') or ''))
        finally:
            self._syncing_ui = False

    # ── 交互操作 ──

    def _run_action(self, label: str, fn, refresh_after: bool = True):
        if self._busy:
            self._render_from_status(self.plugin.get_cached_status())
            return
        self._busy = True

        def done(res):
            self._busy = False
            if self._disposed:
                return
            if isinstance(res, Exception):
                _toast('error', f'{label}失败', str(res), parent=self, logger=self.plugin.api.logger)
            elif isinstance(res, tuple) and len(res) >= 2 and not res[0]:
                _toast('warning', f'{label}未成功', str(res[1]), parent=self, logger=self.plugin.api.logger)
            else:
                msg = res[1] if isinstance(res, tuple) and len(res) >= 2 and res[1] else f'{label}完成'
                _toast('success', label, msg, duration=2000, parent=self, logger=self.plugin.api.logger)
            if refresh_after:
                try:
                    if self.isVisible():
                        self._refresh_async()
                except RuntimeError:
                    pass

        _run_bg(fn, label, done)

    def _toggle_daemon(self):
        running = self.plugin.get_cached_status() is not None
        if running:
            self._run_action('停止代理内核', self.plugin.stop_daemon)
        else:
            self._run_action('启动代理内核', self.plugin.start_daemon)

    def _trigger_relogin(self):
        self._run_action('刷新 WebVPN 登录', lambda: self.plugin.sync_webvpn_login(force=True))

    def _open_sso_settings(self):
        pm = getattr(getattr(self.plugin, 'api', None), 'pm', None)
        if pm is not None and callable(getattr(pm, 'open_plg_setting_by_id', None)):
            ok, msg = pm.open_plg_setting_by_id('WebVPN代理/sso_sync')
            if not ok:
                _toast('warning', '无法打开 SSO 同步设置', msg or '附属插件未启用', parent=self, logger=self.plugin.api.logger)
        else:
            _toast('warning', '无法打开 SSO 同步设置', '插件管理器不可用', parent=self, logger=self.plugin.api.logger)

    def _open_physics_lab(self):
        pm = getattr(getattr(self.plugin, 'api', None), 'pm', None)
        if pm is not None and callable(getattr(pm, 'open_plg_setting_by_id', None)):
            ok, msg = pm.open_plg_setting_by_id('WebVPN代理/physics_lab')
            if not ok:
                _toast('warning', '无法打开大物实验助手', msg or '附属插件未启用', parent=self, logger=self.plugin.api.logger)
        else:
            _toast('warning', '无法打开大物实验助手', '插件管理器不可用', parent=self, logger=self.plugin.api.logger)

    def _cert_action(self, act: str):
        label = '安装根证书' if act == 'install' else '卸载根证书'
        self._run_action(label, lambda: self.plugin.cert_action(act))

    def _on_mode_changed(self, idx: int):
        if self._syncing_ui:
            return
        mode = self.cmbMode.itemData(idx)
        if mode:
            self._run_action('切换分流规则', lambda m=mode: self.plugin.set_mode(m))

    def _post_setting(self, payload: dict):
        if self._syncing_ui:
            return
        if payload.get('tun_enabled'):
            if not self.plugin.is_daemon_admin() and not FramelessDialog.show_confirm(
                '开启 TUN 虚拟网卡模式',
                '开启 TUN 虚拟网卡需要管理员权限，系统将弹出 UAC 授权框提权后台代理内核。\n是否继续？',
                self,
            ):
                self._set_switch(self.swTun, False)
                return
        self._run_action('更新设置', lambda p=payload: self.plugin.update_settings(p))

    def _on_toggle_poll_log(self, enabled: bool):
        if self._syncing_ui:
            return
        self._run_action(
            '更新轮询日志设置',
            lambda v=enabled: self.plugin.set_poll_log_enabled(v),
            refresh_after=False,
        )

    def _on_toggle_auto_off_campus(self, enabled: bool):
        if self._syncing_ui:
            return
        self._run_action(
            '更新校外自动切换设置',
            lambda v=enabled: self.plugin.set_auto_switch_off_campus(v),
            refresh_after=False,
        )

    def _on_toggle_trust_clash(self, enabled: bool):
        if self._syncing_ui:
            return
        self._run_action(
            '更新 Clash 接力生效判定',
            lambda v=enabled: self.plugin.set_trust_clash_override(v),
            refresh_after=False,
        )

    def _save_upstream(self):
        addr = self.txtUpstream.text().strip()
        self._run_action('保存上游代理', lambda: self.plugin.update_settings({'upstream_proxy': addr}))

    def _open_web_panel(self):
        self.plugin.open_web_panel(parent=self)

    def _export_clash_script(self):
        if self._busy:
            return
        self._busy = True

        def done(res):
            self._busy = False
            if self._disposed:
                return
            if isinstance(res, Exception):
                _toast('error', '获取失败', str(res), parent=self, logger=self.plugin.api.logger)
                return
            ok, content, err = res
            if not ok:
                _toast('error', '获取失败', err, parent=self, logger=self.plugin.api.logger)
                return
            try:
                if not self.isVisible():
                    return
            except RuntimeError:
                return
            save_path, _ = QFileDialog.getSaveFileName(
                self, '保存 Clash Verge 全局扩展脚本',
                'clash_verge_override.js', 'JavaScript (*.js)',
            )
            if not save_path:
                return
            try:
                Path(save_path).write_text(content, encoding='utf-8')
                _toast('success', '导出成功', f'已保存到 {save_path}', parent=self, logger=self.plugin.api.logger)
            except Exception as e:
                _toast('error', '写入失败', str(e), parent=self, logger=self.plugin.api.logger)

        _run_bg(self.plugin.download_clash_script, '获取Clash扩展脚本', done)

    def _copy_pac_url(self):
        url = f'http://127.0.0.1:{self.plugin.control_port}/proxy.pac'
        if self.plugin.api.app:
            self.plugin.api.app.clipboard().setText(url)
        _toast('success', '已复制 PAC 地址', url, parent=self, logger=self.plugin.api.logger)

    def _open_toml_config(self):
        from ui.components.plugin_config_dialog import PluginConfigDialog
        dlg = PluginConfigDialog(
            PLUGIN_NAME, str(PLUGIN_CFG),
            on_saved=self.plugin.apply_settings,
            parent=self,
        )
        dlg.exec()


class WebVPNProxyGuideWidget(QWidget):
    """嵌入主程序「新手引导」第 2 步（WebVPN）的全局代理额外配置控件"""

    def __init__(self, plugin: 'Plugin', context: dict, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._context = context or {}
        self._syncing = False
        self._busy = False
        self._disposed = False
        self._refreshing = False

        self.setStyleSheet('background: transparent;')
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        desc = CaptionLabel(
            '支持校内系统与学术资源免改网址直访。'
            '建议先安装本地 HTTPS 根证书并同步上方 WebVPN 登录态，再选择分流规则与接入方式。',
            self,
        )
        desc.setWordWrap(True)
        lay.addWidget(desc)

        # ── 快捷就绪检查区（内核 / 认证 / 根证书） ──
        self.statusBox = QWidget(self)
        self.statusBox.setObjectName('proxyGuideStatusBox')
        self.statusBox.setAttribute(Qt.WA_StyledBackground, True)
        sb_lay = QVBoxLayout(self.statusBox)
        sb_lay.setContentsMargins(12, 8, 12, 8)
        sb_lay.setSpacing(6)

        self.pillDaemon = StatusPill('检测中…', 'muted', self.statusBox)
        self.btnDaemon = PushButton(FIF.POWER_BUTTON, '启动内核', self.statusBox)
        self.btnDaemon.setMinimumWidth(118)
        self.btnDaemon.clicked.connect(self._on_toggle_daemon)
        self._add_status_row(sb_lay, '代理内核', self.pillDaemon, self.btnDaemon)

        self.pillAuth = StatusPill('未配置 WebVPN 账号', 'muted', self.statusBox)
        self.btnSyncAuth = PushButton(FIF.SYNC, '同步登录', self.statusBox)
        self.btnSyncAuth.setMinimumWidth(118)
        self.btnSyncAuth.clicked.connect(self._on_sync_auth_clicked)
        self._add_status_row(sb_lay, 'WebVPN 认证', self.pillAuth, self.btnSyncAuth)

        self.pillCa = StatusPill('未安装', 'muted', self.statusBox)
        self.btnInstallCa = PushButton(FIF.CERTIFICATE, '安装根证书', self.statusBox)
        self.btnInstallCa.setMinimumWidth(118)
        self.btnInstallCa.clicked.connect(self._on_toggle_ca)
        self._add_status_row(sb_lay, 'HTTPS 根证书', self.pillCa, self.btnInstallCa)

        lay.addWidget(self.statusBox)

        # ── 分流规则 ──
        self.cmbMode = ComboBox(self)
        for key, label in _MODE_OPTIONS:
            self.cmbMode.addItem(label, userData=key)
        try:
            self.cmbMode.setAttribute(Qt.WA_DontCreateNativeAncestors, True)
        except Exception:
            pass
        self.cmbMode.currentIndexChanged.connect(self._on_mode_changed)
        lay.addWidget(FormFieldRow('分流规则', self.cmbMode, 96, parent=self))

        # ── 核心开关 2×3 网格 ──
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(6)

        self.swAutoStart = self._make_switch()
        self.swAutoStart.checkedChanged.connect(self._on_toggle_auto_start)
        self.swSysProxy = self._make_switch()
        self.swSysProxy.checkedChanged.connect(self._on_toggle_sys_proxy)
        self.swTun = self._make_switch()
        self.swTun.checkedChanged.connect(self._on_toggle_tun)
        self.swAcademic = self._make_switch()
        self.swAcademic.checkedChanged.connect(
            lambda v: self._post_setting({'include_academic': bool(v)})
        )
        self.swDirectPass = self._make_switch()
        self.swDirectPass.checkedChanged.connect(
            lambda v: self._post_setting({'direct_passthrough': bool(v)})
        )
        self.swLan = self._make_switch()
        self.swLan.checkedChanged.connect(
            lambda v: self._post_setting({'allow_lan': bool(v)})
        )

        self._add_switch_cell(
            grid, 0, 0, '随主程序自启', '打开软件时自动启动代理内核', self.swAutoStart
        )
        self._lblSysProxyHint = self._add_switch_cell(
            grid, 0, 1, 'Windows 系统代理',
            '自动接管浏览器流量，退出时还原（避让 Clash）', self.swSysProxy,
        )
        self._add_switch_cell(
            grid, 1, 0, 'TUN 虚拟网卡接管',
            '接管全系统流量（需管理员权限，避让 Clash）', self.swTun,
        )
        self._add_switch_cell(
            grid, 1, 1, '包含学术资源',
            '校内模式下自动代理知网、IEEE、Springer 等', self.swAcademic,
        )
        self._add_switch_cell(
            grid, 2, 0, '直连规则透传',
            '非校内与游戏 UDP 直连；关闭则阻断省流量', self.swDirectPass,
        )
        self._add_switch_cell(
            grid, 2, 1, '局域网共享代理',
            '同一 Wi-Fi 下手机/平板可配置代理访问校内', self.swLan,
        )
        lay.addLayout(grid)

        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self.refresh_async)

        self.refresh_theme()
        self.refresh_state()

    @staticmethod
    def _make_switch() -> SwitchButton:
        sw = SwitchButton()
        sw.setOnText('开')
        sw.setOffText('关')
        return sw

    def _add_status_row(self, parent_lay: QVBoxLayout, label: str, pill: StatusPill, btn: QWidget):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(10)
        lbl = BodyLabel(label, self.statusBox)
        lbl.setFixedWidth(92)
        row.addWidget(lbl)
        row.addWidget(pill)
        row.addStretch(1)
        row.addWidget(btn)
        parent_lay.addLayout(row)

    @staticmethod
    def _add_switch_cell(
        grid: QGridLayout, row: int, col: int, title: str, hint: str, sw: SwitchButton
    ) -> CaptionLabel:
        cell = QWidget()
        cell.setStyleSheet('background: transparent;')
        cl = QHBoxLayout(cell)
        cl.setContentsMargins(0, 3, 0, 3)
        cl.setSpacing(10)
        tc = QVBoxLayout()
        tc.setSpacing(1)
        tc.addWidget(BodyLabel(title, cell))
        cap = CaptionLabel(hint, cell)
        cap.setWordWrap(True)
        tc.addWidget(cap)
        cl.addLayout(tc, 1)
        sw.setParent(cell)
        cl.addWidget(sw)
        grid.addWidget(cell, row, col)
        return cap

    def _toast_parent(self):
        return self._context.get('guide') or self.window() or self

    def _notify_state_changed(self):
        cb = self._context.get('on_state_changed')
        if callable(cb) and not self._disposed:
            try:
                cb()
            except Exception:
                pass

    def _has_webvpn_creds(self) -> bool:
        has_input = self._context.get('has_step_input')
        if callable(has_input):
            try:
                if has_input():
                    return True
            except Exception:
                pass
        if self.plugin.has_webvpn_credentials():
            return True
        cfg_dir = self._context.get('config_dir')
        if cfg_dir:
            try:
                from src.config import CfgParse
                mc = CfgParse(os.path.join(cfg_dir, 'main.toml'))
                name = str(mc.get('webvpn', 'name', '') or '').strip()
                pwd = str(mc.get('webvpn', 'password', '') or '').strip()
                key = str(mc.get('webvpn', 'key', '') or '').strip()
                return bool(name and pwd and key)
            except Exception:
                pass
        return False

    @staticmethod
    def _set_switch(sw: SwitchButton, val: bool):
        sw.blockSignals(True)
        sw.setChecked(bool(val))
        sw.blockSignals(False)

    # ── 生命周期 ──

    def on_enter(self):
        if self._disposed:
            return
        self.refresh_state()
        if self.isVisible():
            self.refresh_async()
            if not self._timer.isActive():
                self._timer.start()

    def on_leave(self):
        if self._timer.isActive():
            self._timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._disposed:
            self.refresh_async()
            if not self._timer.isActive():
                self._timer.start()

    def hideEvent(self, event):
        if self._timer.isActive():
            self._timer.stop()
        super().hideEvent(event)

    def cleanup(self):
        self._disposed = True
        if self._timer.isActive():
            self._timer.stop()

    def refresh_theme(self):
        p = theme_palette()
        self.statusBox.setStyleSheet(
            f"#proxyGuideStatusBox {{ background: {p['surface']}; "
            f"border: 1px solid {p['surface_border']}; border-radius: 8px; }}"
        )
        for pill in (self.pillDaemon, self.pillAuth, self.pillCa):
            pill.refresh_theme()

    # ── 状态同步与对外徽章 ──

    def refresh_state(self):
        if self._disposed:
            return
        self._render_from_status(self.plugin.get_cached_status())

    def refresh_async(self):
        if self._disposed or self._busy or self._refreshing:
            return
        self._refreshing = True

        def done(st):
            self._refreshing = False
            if self._disposed or isinstance(st, Exception):
                return
            try:
                self._render_from_status(st)
                self._notify_state_changed()
            except RuntimeError:
                pass

        lvl = logging.DEBUG if getattr(self.plugin, 'enable_poll_log', False) else None
        _run_bg(self.plugin.fetch_status, '引导页WebVPN代理状态刷新', done, log_level=lvl)

    def _render_from_status(self, st: Optional[dict]):
        self._syncing = True
        try:
            self._set_switch(self.swAutoStart, getattr(self.plugin, 'auto_start', True))
            has_creds = self._has_webvpn_creds()
            runtime_widgets = (
                self.cmbMode, self.swSysProxy, self.swTun,
                self.swAcademic, self.swDirectPass, self.swLan,
            )

            if not st:
                exe_ok = PROXY_EXE.exists()
                self.pillDaemon.set_state(
                    '未运行（可点击右侧启动）' if exe_ok else '缺少代理内核程序',
                    'warning',
                )
                self.btnDaemon.setText('启动内核')
                self.btnDaemon.setEnabled(exe_ok)

                if has_creds:
                    wv_twfid = getattr(getattr(self.plugin, 'api', None), 'webvpn', None)
                    has_main_twfid = bool(getattr(wv_twfid, 'twfid', ''))
                    self.pillAuth.set_state(
                        '主程序已登录（启动内核后自动同步）' if has_main_twfid else '凭据已填，待同步',
                        'info' if has_main_twfid else 'warning',
                    )
                    self.btnSyncAuth.setText('同步登录')
                    self.btnSyncAuth.setEnabled(True)
                else:
                    self.pillAuth.set_state('请先在上方填写 WebVPN 凭据', 'muted')
                    self.btnSyncAuth.setText('同步登录')
                    self.btnSyncAuth.setEnabled(True)

                self.pillCa.set_state('启动内核后可一键安装', 'muted')
                self.btnInstallCa.setText('安装根证书')
                self.btnInstallCa.setEnabled(False)

                self._lblSysProxyHint.setText('自动接管浏览器流量，退出时还原（避让 Clash）')
                for w in runtime_widgets:
                    w.setEnabled(False)
                return

            for w in runtime_widgets:
                w.setEnabled(True)

            cfg = st.get('config') or {}
            auth = st.get('auth') or {}
            ca = st.get('ca') or {}
            tun = st.get('tun_status') or {}

            proxy_addr = st.get('proxy_addr') or f"127.0.0.1:{cfg.get('proxy_port', self.plugin.proxy_port)}"
            self.pillDaemon.set_state(f'运行中 · {proxy_addr}', 'success')
            self.btnDaemon.setText('停止内核')
            self.btnDaemon.setEnabled(True)

            if auth.get('login_in_progress'):
                self.pillAuth.set_state('正在登录同步…', 'info')
                self.btnSyncAuth.setText('同步中…')
                self.btnSyncAuth.setEnabled(False)
            elif auth.get('has_twfid') and not auth.get('session_expired'):
                self.pillAuth.set_state('已同步登录态', 'success')
                self.btnSyncAuth.setText('重新同步')
                self.btnSyncAuth.setEnabled(True)
            elif has_creds:
                self.pillAuth.set_state('凭据已填，待同步', 'warning')
                self.btnSyncAuth.setText('同步登录')
                self.btnSyncAuth.setEnabled(True)
            else:
                self.pillAuth.set_state('请先在上方填写 WebVPN 凭据', 'muted')
                self.btnSyncAuth.setText('同步登录')
                self.btnSyncAuth.setEnabled(True)

            ca_installed = bool(ca.get('installed'))
            if ca_installed:
                self.pillCa.set_state('系统已信任', 'success')
                self.btnInstallCa.setText('卸载证书')
            else:
                self.pillCa.set_state('未安装（建议安装以免 HTTPS 警告）', 'warning')
                self.btnInstallCa.setText('安装根证书')
            self.btnInstallCa.setEnabled(True)

            mode = cfg.get('mode', 'campus')
            for i in range(self.cmbMode.count()):
                if self.cmbMode.itemData(i) == mode:
                    self.cmbMode.blockSignals(True)
                    self.cmbMode.setCurrentIndex(i)
                    self.cmbMode.blockSignals(False)
                    break

            sys_active = bool(st.get('system_proxy_active'))
            auth_ok = bool(auth.get('has_twfid') and not auth.get('session_expired'))
            if st.get('system_proxy_occupied') and not sys_active:
                ext_desc = st.get('system_proxy_external') or '外部代理'
                self._lblSysProxyHint.setText(f'当前被外部占用 ({ext_desc})，已自动避让')
            elif sys_active and not auth_ok:
                self._lblSysProxyHint.setText('已开启系统代理，但 WebVPN 尚未登录；完成上方同步后校内访问才会生效')
            else:
                self._lblSysProxyHint.setText('自动接管浏览器流量，退出时还原（避让 Clash）')

            self._set_switch(self.swSysProxy, sys_active)
            self._set_switch(
                self.swTun,
                bool(cfg.get('tun_enabled') or tun.get('running') or tun.get('desired_enabled')),
            )
            self._set_switch(self.swAcademic, bool(cfg.get('include_academic', True)))
            self._set_switch(self.swDirectPass, bool(cfg.get('direct_passthrough', True)))
            self._set_switch(self.swLan, bool(cfg.get('allow_lan')))
        finally:
            self._syncing = False

    def get_header_status(self) -> tuple[str, str]:
        st = self.plugin.get_cached_status()
        if st is None:
            return ('内核未运行', 'warning') if PROXY_EXE.exists() else ('缺少代理内核', 'warning')
        cfg = st.get('config') or {}
        addr = st.get('proxy_addr') or f"127.0.0.1:{cfg.get('proxy_port', self.plugin.proxy_port)}"
        return f'内核运行中 · {addr}', 'success'

    def get_status_chip(self) -> tuple[str, str]:
        st = self.plugin.get_cached_status()
        if st is None:
            return '代理: 未运行', 'muted'
        cfg = st.get('config') or {}
        auth = st.get('auth') or {}
        auth_ok = bool(auth.get('has_twfid') and not auth.get('session_expired'))
        ca_ok = bool((st.get('ca') or {}).get('installed'))
        tun_on = bool(cfg.get('tun_enabled') or (st.get('tun_status') or {}).get('running'))
        sys_on = bool(st.get('system_proxy_active') or cfg.get('system_proxy'))
        mode = cfg.get('mode', 'campus')
        mode_label = _MODE_LABELS.get(mode, mode)
        if ca_ok and (sys_on or tun_on):
            if not auth_ok:
                return '代理: 待同步登录', 'warning'
            way = 'TUN' if tun_on else '系统代理'
            return f'代理: {mode_label}·{way}', 'success'
        if ca_ok:
            return f'代理: {mode_label}', 'info'
        return '代理: 待装证书', 'warning'

    def is_completed(self) -> bool:
        st = self.plugin.get_cached_status()
        if st is None:
            return False
        ca_ok = bool((st.get('ca') or {}).get('installed'))
        if not ca_ok:
            return False
        auth = st.get('auth') or {}
        auth_ok = bool(auth.get('has_twfid') and not auth.get('session_expired'))
        cfg = st.get('config') or {}
        takeover = bool(
            st.get('system_proxy_active')
            or cfg.get('system_proxy')
            or cfg.get('tun_enabled')
            or (st.get('tun_status') or {}).get('running')
        )
        return auth_ok or takeover

    # ── 交互操作 ──

    def _run_action(self, label: str, fn, refresh_after: bool = True):
        if self._disposed:
            return
        if self._busy:
            self.refresh_state()
            return
        self._busy = True

        def done(res):
            self._busy = False
            if self._disposed:
                return
            log_obj = getattr(getattr(self.plugin, 'api', None), 'logger', None)
            parent = self._toast_parent()
            if isinstance(res, Exception):
                _toast('error', f'{label}失败', str(res), parent=parent, logger=log_obj)
            elif isinstance(res, tuple) and len(res) >= 2 and not res[0]:
                _toast('warning', f'{label}未成功', str(res[1]), parent=parent, logger=log_obj)
            else:
                msg = res[1] if isinstance(res, tuple) and len(res) >= 2 and res[1] else f'{label}完成'
                _toast('success', label, msg, duration=2000, parent=parent, logger=log_obj)
            try:
                self.refresh_state()
                self._notify_state_changed()
                if refresh_after and self.isVisible():
                    self.refresh_async()
            except RuntimeError:
                pass

        _run_bg(fn, label, done)

    def _on_toggle_daemon(self):
        if self.plugin.get_cached_status() is not None:
            self._run_action('停止代理内核', self.plugin.stop_daemon)
        else:
            self._run_action('启动代理内核', self.plugin.start_daemon)

    def _on_sync_auth_clicked(self):
        has_input = self._context.get('has_step_input')
        save_fn = self._context.get('save_step_config')
        if callable(has_input) and has_input():
            if callable(save_fn) and not save_fn():
                return
        elif not self.plugin.has_webvpn_credentials():
            if callable(save_fn):
                save_fn()
            return
        self._run_action('同步 WebVPN 登录', lambda: self.plugin.sync_webvpn_login(force=True))

    def _on_toggle_ca(self):
        st = self.plugin.get_cached_status()
        installed = bool(((st or {}).get('ca') or {}).get('installed'))
        act = 'uninstall' if installed else 'install'
        label = '卸载根证书' if installed else '安装根证书'
        self._run_action(label, lambda a=act: self.plugin.cert_action(a))

    def _on_mode_changed(self, idx: int):
        if self._syncing:
            return
        mode = self.cmbMode.itemData(idx)
        if mode:
            self._run_action('切换分流规则', lambda m=mode: self.plugin.set_mode(m))

    def _on_toggle_auto_start(self, checked: bool):
        if self._syncing:
            return
        ok, msg = self.plugin.set_auto_start(bool(checked))
        log_obj = getattr(getattr(self.plugin, 'api', None), 'logger', None)
        if ok:
            _toast('success', '已更新自启设置', msg, duration=1800, parent=self._toast_parent(), logger=log_obj)
        else:
            self._set_switch(self.swAutoStart, getattr(self.plugin, 'auto_start', True))
            _toast('error', '保存失败', msg, parent=self._toast_parent(), logger=log_obj)
        self._notify_state_changed()

    def _on_toggle_sys_proxy(self, checked: bool):
        if self._syncing:
            return
        payload = {'proxy_enabled': True, 'system_proxy': True} if checked else {'system_proxy': False}
        self._post_setting(payload)

    def _on_toggle_tun(self, checked: bool):
        if self._syncing:
            return
        if checked and not self.plugin.is_daemon_admin():
            if not FramelessDialog.show_confirm(
                '开启 TUN 虚拟网卡模式',
                '开启 TUN 虚拟网卡需要管理员权限，系统将弹出 UAC 授权框提权后台代理内核。\n是否继续？',
                self._toast_parent(),
            ):
                self._set_switch(self.swTun, False)
                return
        self._post_setting({'tun_enabled': bool(checked)})

    def _post_setting(self, payload: dict):
        if self._syncing:
            return
        self._run_action('更新代理设置', lambda p=payload: self.plugin.update_settings(p))

    def open_full_panel(self):
        self.plugin.on_setting()
        if not self._disposed:
            self.refresh_state()
            self._notify_state_changed()
            if self.isVisible():
                self.refresh_async()


class Plugin:
    @hook
    def start(self, api) -> bool:
        self.api = api
        self.sdk = PluginSDK(api, PLUGIN_NAME)
        self._proc: Optional[subprocess.Popen] = None
        self._daemon_lock = threading.Lock()
        self._control_token = secrets.token_hex(16)
        self._relogin_lock = threading.Lock()
        self._http = requests.Session()
        self._http.trust_env = False  # 防止系统代理拦截对 127.0.0.1 控制接口的请求
        self._http_lock = threading.RLock()
        self._http_close_pending = False
        self._ctrl_http = requests.Session()
        self._ctrl_http.trust_env = False  # 独立控制请求会话，避免与后台 /status 轮询争抢锁
        self._ctrl_http_lock = threading.RLock()
        self._ctrl_http_close_pending = False
        self._traffic_http = requests.Session()
        self._traffic_http.trust_env = False
        self._traffic_lock = threading.Lock()
        self._traffic_close_pending = False

        self._status_lock = threading.Lock()
        self._cached_status: Optional[dict] = None
        self._dialog: Optional[WebVPNProxyDialog] = None
        self._poll_timer: Optional[QTimer] = None
        self._twfid_connected = False
        self._poll_busy = False
        self._quick_action_busy = False
        self._quick_action_gen = 0
        self._quick_action_deadline = 0.0
        self._stop_requested = False
        self._last_status_sig = None
        self._env_switch_lock = threading.Lock()
        self._env_state_lock = threading.Lock()
        self._env_gen = 0
        self._last_env_in_proxy: Optional[bool] = None
        self._auto_switched_on = False
        self._campus_snapshot: Optional[dict] = None
        self._off_campus_applied_state: Optional[dict] = None
        self._manual_changed_while_off_campus = False
        self._in_auto_switch_mutation = False
        self._status_fail_count = 0
        self._traffic_fail_count = 0
        self._starting_daemon = False
        self._elevating_tun = False
        self._last_resync_ts = 0.0
        self._host_notify_relay_lock = threading.Lock()
        self._host_notify_relay = _HostNotifyRelay(
            self._notify_host_network_display_main,
            self._notify_host_proxy_changed_main,
            self._trigger_background_poll_main,
        )

        self._reload_cfg()
        self._data_dir = os.path.join(api.CFG_DIR, 'webvpn_proxy')
        os.makedirs(self._data_dir, exist_ok=True)
        self._auto_state_file = os.path.join(self._data_dir, 'auto_switch_state.json')
        self._load_auto_switch_state()

        self._callback_srv = _ReloginCallbackServer(
            self._control_token,
            self._handle_go_relogin_callback,
        )
        self._callback_srv.start()

        self._twfid_receiver = _TwfidReceiver(self._on_twfid_updated)
        try:
            self.api.webvpn.twfid_update.connect(
                self._twfid_receiver.on_twfid, Qt.QueuedConnection
            )
            self._twfid_connected = True
        except Exception as e:
            self.sdk.logger_error(f'连接 twfid_update 信号失败: {e}')

        self._poll_timer = QTimer()
        self._poll_timer.setInterval(max(self.sync_interval_sec, 2) * 1000)
        self._poll_timer.timeout.connect(self._background_poll)
        self._poll_timer.start()

        if self.auto_start:
            _run_bg(
                lambda: self.start_daemon(_from_auto=True),
                '启动WebVPN代理内核',
                callback=lambda _res: self._notify_host_proxy_changed(),
            )
        else:
            QTimer.singleShot(200, self._background_poll)

        self.sdk.logger_info('插件已加载')
        return True

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        try:
            return (PLUGIN_PATH / 'readme.md').read_text(encoding='utf-8')
        except Exception:
            return 'STU WebVPN 本地透明代理与 TUN 虚拟网卡插件（由 https://github.com/easyhard007 贡献）'

    @hook
    def get_menu(self) -> list[dict]:
        """构建右键快捷菜单（仅读取缓存状态，不阻塞 UI 线程）"""
        menu = PluginMenu()
        st = self.get_cached_status()

        menu.add_func('打开代理控制面板', self.on_setting)
        menu.add_func('打开网页控制台 (实时日志)', self.open_web_panel)

        if st is None:
            menu.add_func('启动代理内核', self._menu_start_daemon)
        else:
            cfg = st.get('config') or {}
            proxy_on = bool(st.get('proxy_running'))
            sys_on = bool(st.get('system_proxy_active'))
            tun_info = st.get('tun_status') or {}
            tun_on = bool(cfg.get('tun_enabled') or tun_info.get('running') or tun_info.get('desired_enabled'))
            mode = cfg.get('mode', 'campus')
            mode_label = _MODE_LABELS.get(mode, mode)

            menu.add_func(
                f"本地代理：{'已开启（点击关闭）' if proxy_on else '已关闭（点击开启）'}",
                lambda *_, v=not proxy_on: self._menu_setting({'proxy_enabled': v}, '本地代理'),
            )
            menu.add_func(
                f"系统代理：{'已开启（点击关闭）' if sys_on else '已关闭（点击开启）'}",
                lambda *_, v=not sys_on: self._menu_setting({'system_proxy': v}, 'Windows 系统代理'),
            )
            menu.add_func(
                f"TUN 网卡：{'已开启（点击关闭）' if tun_on else '已关闭（点击开启）'}",
                lambda *_, v=not tun_on: self._menu_toggle_tun(v),
            )
            next_mode = {'campus': 'all', 'all': 'direct', 'direct': 'campus'}.get(mode, 'campus')
            menu.add_func(
                f'分流规则：{mode_label}（点击切换）',
                lambda *_, m=next_mode: self._menu_set_mode(m),
            )

        menu.add_func('同步 WebVPN 登录态', self._menu_sync_login)
        return menu.get_all()

    def _get_http_lock(self) -> threading.RLock:
        lock = getattr(self, '_http_lock', None)
        if lock is None:
            lock = threading.RLock()
            self._http_lock = lock
        return lock

    def _finish_pending_http_close_locked(self):
        if getattr(self, '_http_close_pending', False):
            self._http_close_pending = False
            try:
                self._http.close()
            except Exception:
                pass

    def _close_http_nonblocking(self):
        lock = self._get_http_lock()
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

    def _get_ctrl_http(self):
        sess = getattr(self, '_ctrl_http', None)
        return sess if sess is not None else self._http

    def _get_ctrl_http_lock(self) -> threading.RLock:
        lock = getattr(self, '_ctrl_http_lock', None)
        if lock is not None:
            return lock
        return self._get_http_lock()

    def _finish_pending_ctrl_http_close_locked(self):
        if getattr(self, '_ctrl_http', None) is None:
            self._finish_pending_http_close_locked()
            return
        if getattr(self, '_ctrl_http_close_pending', False):
            self._ctrl_http_close_pending = False
            try:
                self._ctrl_http.close()
            except Exception:
                pass

    def _close_ctrl_http_nonblocking(self):
        sess = getattr(self, '_ctrl_http', None)
        lock = getattr(self, '_ctrl_http_lock', None)
        if sess is None or lock is None:
            return
        if lock.acquire(blocking=False):
            try:
                self._ctrl_http_close_pending = False
                sess.close()
            except Exception:
                pass
            finally:
                lock.release()
        else:
            self._ctrl_http_close_pending = True

    def _close_traffic_http_nonblocking(self):
        lock = getattr(self, '_traffic_lock', None)
        if lock is None:
            return
        if lock.acquire(blocking=False):
            try:
                self._traffic_close_pending = False
                self._traffic_http.close()
            except Exception:
                pass
            finally:
                lock.release()
        else:
            self._traffic_close_pending = True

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

        dlg = WebVPNProxyDialog(self, parent=None)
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
    def on_disable(self):
        self._cleanup(fast=False)
        self.sdk.logger_info('插件已禁用并清理代理服务')

    @hook
    def on_exit(self):
        self._cleanup(fast=True)

    def _stopped_traffic_stats(self) -> dict:
        return {
            'id': 'webvpn_proxy',
            'name': PLUGIN_NAME,
            'running': False,
            'active': False,
            'mode': '',
            'mode_label': '未运行',
            'proxy_up_bytes': 0,
            'proxy_down_bytes': 0,
            'direct_up_bytes': 0,
            'direct_down_bytes': 0,
            'total_up_bytes': 0,
            'total_down_bytes': 0,
            'proxy_running': False,
            'system_proxy_active': False,
            'system_proxy_occupied': False,
            'system_proxy_external': '',
            'tun_enabled': False,
            'tun_running': False,
            'clash_bridge_active': False,
            'tun_standby_for_clash': False,
            'direct_passthrough': False,
        }

    def get_cached_proxy_panel_state(self) -> dict:
        """仅读取缓存状态，向悬浮面板返回非阻塞的完整控制态快照。"""
        st = self.get_cached_status()
        if not isinstance(st, dict):
            return {
                'enabled': True,
                'running': False,
                'active': False,
                'mode': '',
                'mode_label': '未运行',
                'proxy_running': False,
                'system_proxy_active': False,
                'system_proxy_occupied': False,
                'system_proxy_external': '',
                'tun_enabled': False,
                'tun_running': False,
                'clash_bridge_active': False,
                'tun_standby_for_clash': False,
                'direct_passthrough': False,
            }
        cfg = st.get('config') or {}
        tun = st.get('tun_status') or {}
        mode = str(cfg.get('mode') or 'campus')
        proxy_running = bool(st.get('proxy_running'))
        tun_running = bool(tun.get('running'))
        clash_bridge_active = bool(st.get('clash_bridge_active') or tun.get('standby_for_clash'))
        tun_standby_for_clash = (not tun_running) and bool(tun.get('standby_for_clash'))
        tun_enabled = bool(
            cfg.get('tun_enabled')
            or tun_running
            or tun.get('desired_enabled')
            or tun_standby_for_clash
        )
        return {
            'enabled': True,
            'running': True,
            'active': bool(proxy_running or clash_bridge_active or tun_running),
            'mode': mode,
            'mode_label': _MODE_LABELS.get(mode, mode),
            'proxy_running': proxy_running,
            'system_proxy_active': bool(st.get('system_proxy_active')) and proxy_running,
            'system_proxy_occupied': bool(st.get('system_proxy_occupied')),
            'system_proxy_external': str(st.get('system_proxy_external') or ''),
            'tun_enabled': tun_enabled,
            'tun_running': tun_running,
            'clash_bridge_active': clash_bridge_active,
            'tun_standby_for_clash': tun_standby_for_clash,
            'direct_passthrough': bool(cfg.get('direct_passthrough', True)),
        }

    def _is_managed_proc_alive(self) -> tuple[bool, bool]:
        """返回 (是否有受管进程对象, 该进程是否仍在运行)。"""
        proc = getattr(self, '_proc', None)
        if proc is None:
            return False, False
        try:
            return True, proc.poll() is None
        except Exception:
            return True, False

    @hook
    def get_traffic_stats(self) -> dict:
        """供主程序后台流量采集线程调用，返回 WebVPN 代理与直连透传累计字节快照。

        为避免 Windows loopback 连接关闭端口触发 1~2s SYN 重试，先以缓存状态与受管
        进程存活性判定内核是否在运行；未运行时直接返回零值未运行快照。
        """
        cached = self.get_cached_status()
        has_proc, proc_alive = self._is_managed_proc_alive()
        probing_without_cache = False
        if cached is None:
            if not proc_alive or getattr(self, '_starting_daemon', False):
                return self._stopped_traffic_stats()
            probing_without_cache = True

        data = None
        req_exc = None
        req_status = None
        req_timeout = (0.3, 0.8) if probing_without_cache else (0.4, 0.8)
        with self._traffic_lock:
            try:
                if not self._stop_requested:
                    url = self._ctrl_url('/traffic')
                    for attempt in range(2):
                        try:
                            kwargs = {'timeout': req_timeout}
                            if attempt > 0:
                                kwargs['headers'] = {'Connection': 'close'}
                            r = self._traffic_http.get(url, **kwargs)
                            req_status = r.status_code
                            if r.status_code == 200:
                                data = r.json()
                                req_exc = None
                            elif r.status_code == 404:
                                data = None
                                req_exc = None
                            else:
                                data = None
                                req_exc = None
                            break
                        except Exception as exc:
                            req_exc = exc
                            if attempt == 0 and _is_stale_keepalive_error(exc):
                                continue
                            data = None
                            break
            finally:
                if getattr(self, '_traffic_close_pending', False):
                    self._traffic_close_pending = False
                    try:
                        self._traffic_http.close()
                    except Exception:
                        pass

        if probing_without_cache:
            if isinstance(data, dict) and isinstance(data.get('traffic'), dict):
                self._traffic_fail_count = 0
                self._trigger_status_resync(0)
                cached = {}
            else:
                return self._stopped_traffic_stats()
        elif req_status in (200, 404):
            self._traffic_fail_count = 0
        elif req_exc is not None or (req_status is not None and req_status not in (200, 404)):
            fails = int(getattr(self, '_traffic_fail_count', 0)) + 1
            self._traffic_fail_count = fails
            if not getattr(self, '_elevating_tun', False):
                dead = (
                    (req_exc is not None and _is_conn_refused_error(req_exc))
                    or (has_proc and not proc_alive)
                    or fails >= 2
                )
                if dead:
                    self._traffic_fail_count = 0
                    self._set_cached_status(None)
                    self._notify_host_proxy_changed()
                    return self._stopped_traffic_stats()

        cfg = (cached.get('config') or {}) if isinstance(cached, dict) else {}
        tun = (cached.get('tun_status') or {}) if isinstance(cached, dict) else {}

        if isinstance(data, dict) and isinstance(data.get('traffic'), dict):
            tr = data['traffic']
            mode = str(data.get('mode') or cfg.get('mode') or 'campus')
            proxy_running = (
                bool(data['proxy_running'])
                if 'proxy_running' in data
                else bool(cached.get('proxy_running'))
            )
            clash_bridge_active = (
                bool(data['clash_bridge_active'])
                if 'clash_bridge_active' in data
                else bool(cached.get('clash_bridge_active') or tun.get('standby_for_clash'))
            )
            tun_running = (
                bool(data['tun_running'])
                if 'tun_running' in data
                else bool(tun.get('running'))
            )
            active = bool(
                data.get('active')
                or proxy_running
                or clash_bridge_active
                or tun_running
            )
        else:
            tr = (cached.get('traffic') or {}) if isinstance(cached, dict) else {}
            mode = str(cfg.get('mode') or 'campus')
            proxy_running = bool(cached.get('proxy_running')) if isinstance(cached, dict) else False
            clash_bridge_active = bool(
                (cached.get('clash_bridge_active') if isinstance(cached, dict) else False)
                or tun.get('standby_for_clash')
            )
            tun_running = bool(tun.get('running'))
            active = bool(proxy_running or clash_bridge_active or tun_running)

        if isinstance(data, dict) and 'tun_standby_for_clash' in data:
            tun_standby_for_clash = (not tun_running) and bool(data['tun_standby_for_clash'])
        else:
            tun_standby_for_clash = (not tun_running) and bool(tun.get('standby_for_clash'))

        if isinstance(data, dict) and 'tun_enabled' in data:
            tun_enabled = bool(data['tun_enabled'])
        else:
            tun_enabled = bool(
                cfg.get('tun_enabled')
                or tun_running
                or tun.get('desired_enabled')
                or tun_standby_for_clash
            )

        if isinstance(data, dict) and 'system_proxy_active' in data:
            system_proxy_active = bool(data['system_proxy_active']) and proxy_running
        else:
            system_proxy_active = bool(cached.get('system_proxy_active')) and proxy_running

        system_proxy_occupied = bool(cached.get('system_proxy_occupied'))
        system_proxy_external = str(cached.get('system_proxy_external') or '')
        if isinstance(data, dict) and 'direct_passthrough' in data:
            direct_passthrough = bool(data['direct_passthrough'])
        else:
            direct_passthrough = bool(cfg.get('direct_passthrough', True))

        if isinstance(data, dict) and req_status == 200 and not probing_without_cache:
            drifted = (
                (bool(data.get('mode')) and str(data.get('mode')) != str(cfg.get('mode') or ''))
                or ('proxy_running' in data and bool(data['proxy_running']) != bool(cached.get('proxy_running')))
                or ('tun_running' in data and bool(data['tun_running']) != bool(tun.get('running')))
                or ('clash_bridge_active' in data and bool(data['clash_bridge_active']) != bool(cached.get('clash_bridge_active')))
                or ('direct_passthrough' in data and bool(data['direct_passthrough']) != bool(cfg.get('direct_passthrough', True)))
            )
            if drifted:
                self._trigger_status_resync(0)

        total_up = int(tr.get('up_bytes') or 0)
        total_down = int(tr.get('down_bytes') or 0)
        has_split = ('proxy_up_bytes' in tr) or ('proxy_down_bytes' in tr)
        proxy_up = int(tr.get('proxy_up_bytes') or 0) if has_split else total_up
        proxy_down = int(tr.get('proxy_down_bytes') or 0) if has_split else total_down
        direct_up = int(tr.get('direct_up_bytes') or 0) if has_split else 0
        direct_down = int(tr.get('direct_down_bytes') or 0) if has_split else 0

        return {
            'id': 'webvpn_proxy',
            'name': PLUGIN_NAME,
            'running': True,
            'active': active,
            'mode': mode,
            'mode_label': _MODE_LABELS.get(mode, mode),
            'proxy_up_bytes': max(0, proxy_up),
            'proxy_down_bytes': max(0, proxy_down),
            'direct_up_bytes': max(0, direct_up),
            'direct_down_bytes': max(0, direct_down),
            'total_up_bytes': max(0, total_up),
            'total_down_bytes': max(0, total_down),
            'proxy_running': proxy_running,
            'system_proxy_active': system_proxy_active,
            'system_proxy_occupied': system_proxy_occupied,
            'system_proxy_external': system_proxy_external,
            'tun_enabled': tun_enabled,
            'tun_running': tun_running,
            'clash_bridge_active': clash_bridge_active,
            'tun_standby_for_clash': tun_standby_for_clash,
            'direct_passthrough': direct_passthrough,
        }

    @hook
    def get_proxy_status(self) -> dict:
        """向主程序与其他插件提供非阻塞的代理运行与接管状态快照。"""
        st = self.get_cached_status()
        if not isinstance(st, dict):
            return {
                'plugin_enabled': True,
                'daemon_running': False,
                'twfid_valid': bool(getattr(self.api.webvpn, 'twfid', '')),
                'mode': '',
                'mode_label': '未运行',
                'proxy_running': False,
                'system_proxy_active': False,
                'tun_running': False,
                'clash_bridge_active': False,
                'clash_override_trusted': bool(getattr(self, 'trust_clash_override', False)),
                'include_academic': True,
                'proxy_addr': f'127.0.0.1:{self.proxy_port}',
                'ca_cert_path': os.path.join(self._data_dir, 'ca', 'stu-webvpn-ca.crt'),
                'ca_installed': False,
                'local_lan_subnets': [],
            }
        cfg = st.get('config') or {}
        auth = st.get('auth') or {}
        tun = st.get('tun_status') or {}
        ca = st.get('ca') or {}
        mode = str(cfg.get('mode') or 'campus')
        return {
            'plugin_enabled': True,
            'daemon_running': True,
            'twfid_valid': bool(auth.get('has_twfid') and not auth.get('session_expired')),
            'mode': mode,
            'mode_label': _MODE_LABELS.get(mode, mode),
            'proxy_running': bool(st.get('proxy_running')),
            'system_proxy_active': bool(st.get('system_proxy_active')),
            'tun_running': bool(tun.get('running')),
            'clash_bridge_active': bool(st.get('clash_bridge_active') or tun.get('standby_for_clash')),
            'clash_override_trusted': bool(getattr(self, 'trust_clash_override', False)),
            'include_academic': bool(cfg.get('include_academic', True)),
            'proxy_domains': cfg.get('proxy_domains') or ['stu.edu.cn'],
            'academic_domains': cfg.get('academic_domains') or [],
            'bypass_domains': cfg.get('bypass_domains') or [],
            'proxy_addr': str(st.get('proxy_addr') or f"127.0.0.1:{cfg.get('proxy_port', self.proxy_port)}"),
            'ca_cert_path': str(ca.get('path') or os.path.join(self._data_dir, 'ca', 'stu-webvpn-ca.crt')),
            'ca_installed': bool(ca.get('installed')),
            'local_lan_subnets': st.get('local_lan_subnets') or [],
        }

    def _ensure_env_switch_attrs(self):
        """兼容单测中未调用 start() 直接构造 Plugin() 的场景，按需补齐状态字段。"""
        if not hasattr(self, '_env_switch_lock'):
            self._env_switch_lock = threading.Lock()
        if not hasattr(self, '_env_state_lock'):
            self._env_state_lock = threading.Lock()
        if not hasattr(self, '_host_notify_relay_lock'):
            self._host_notify_relay_lock = threading.Lock()
        if not hasattr(self, '_env_gen'):
            self._env_gen = 0
        if not hasattr(self, '_last_env_in_proxy'):
            self._last_env_in_proxy = None
        if not hasattr(self, '_auto_switched_on'):
            self._auto_switched_on = False
        if not hasattr(self, '_campus_snapshot'):
            self._campus_snapshot = None
        if not hasattr(self, '_off_campus_applied_state'):
            self._off_campus_applied_state = None
        if not hasattr(self, '_manual_changed_while_off_campus'):
            self._manual_changed_while_off_campus = False
        if not hasattr(self, '_in_auto_switch_mutation'):
            self._in_auto_switch_mutation = False
        if not hasattr(self, '_auto_state_file'):
            self._auto_state_file = ''
        if not hasattr(self, '_status_fail_count'):
            self._status_fail_count = 0
        if not hasattr(self, '_traffic_fail_count'):
            self._traffic_fail_count = 0
        if not hasattr(self, '_starting_daemon'):
            self._starting_daemon = False
        if not hasattr(self, '_elevating_tun'):
            self._elevating_tun = False
        if not hasattr(self, '_last_resync_ts'):
            self._last_resync_ts = 0.0
        if not hasattr(self, '_quick_action_gen'):
            self._quick_action_gen = 0
        if not hasattr(self, '_quick_action_deadline'):
            self._quick_action_deadline = 0.0

    @staticmethod
    def _extract_switch_state(st: Optional[dict]) -> Optional[dict]:
        """从内核 /status 响应中提取用于快照与变更比对的核心代理模式状态。"""
        if not isinstance(st, dict):
            return None
        cfg = st.get('config') or {}
        tun = st.get('tun_status') or {}
        mode = str(cfg.get('mode') or 'campus').strip().lower()
        if mode not in ('campus', 'all', 'direct'):
            mode = 'campus'
        proxy_enabled = bool(cfg.get('proxy_enabled', st.get('proxy_running', False)))
        if 'system_proxy_active' in st:
            system_proxy = bool(st.get('system_proxy_active'))
        else:
            system_proxy = bool(cfg.get('system_proxy', False))
        tun_enabled = bool(cfg.get('tun_enabled') or tun.get('running') or tun.get('desired_enabled'))
        direct_passthrough = bool(cfg.get('direct_passthrough', True))
        return {
            'mode': mode,
            'direct_passthrough': direct_passthrough,
            'proxy_enabled': proxy_enabled,
            'system_proxy': system_proxy,
            'tun_enabled': tun_enabled,
        }

    def _save_auto_switch_state(self):
        self._ensure_env_switch_attrs()
        path = self._auto_state_file
        if not path or not self._campus_snapshot or not self._off_campus_applied_state:
            return
        try:
            payload = {
                'campus_snapshot': self._campus_snapshot,
                'applied_state': self._off_campus_applied_state,
            }
            parent_dir = os.path.dirname(path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            tmp_path = path + '.tmp'
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            pass

    def _load_auto_switch_state(self):
        self._ensure_env_switch_attrs()
        path = self._auto_state_file
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            snap = data.get('campus_snapshot') if isinstance(data, dict) else None
            applied = data.get('applied_state') if isinstance(data, dict) else None
            if isinstance(snap, dict) and isinstance(applied, dict) and snap.get('mode') in ('campus', 'all', 'direct'):
                self._campus_snapshot = dict(snap)
                self._off_campus_applied_state = dict(applied)
                self._auto_switched_on = True
                self._manual_changed_while_off_campus = False
        except Exception:
            pass

    def _remove_auto_switch_state_file(self):
        path = getattr(self, '_auto_state_file', '')
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass

    def _clear_auto_switch_state(self):
        self._ensure_env_switch_attrs()
        with self._env_state_lock:
            self._auto_switched_on = False
            self._campus_snapshot = None
            self._off_campus_applied_state = None
            self._manual_changed_while_off_campus = False
        self._remove_auto_switch_state_file()

    def _mark_manual_proxy_change(self, reason: str = ''):
        """记录校外期间用户的手动代理变动，取消后续回校自动覆盖。"""
        self._ensure_env_switch_attrs()
        with self._env_state_lock:
            if not self._auto_switched_on or self._in_auto_switch_mutation:
                return
            self._manual_changed_while_off_campus = True
            self._auto_switched_on = False
            self._campus_snapshot = None
            self._off_campus_applied_state = None
        self._remove_auto_switch_state_file()
        sdk = getattr(self, 'sdk', None)
        if sdk is not None:
            try:
                suffix = f' ({reason})' if reason else ''
                sdk.logger_info(f'检测到校外期间手动调整代理设置{suffix}，回校将保持当前设置不自动覆盖')
            except Exception:
                pass

    def _on_env_switch_done(self, *_):
        self._notify_host_proxy_changed()
        dlg = getattr(self, '_dialog', None)
        if dlg is not None:
            try:
                if dlg.isVisible():
                    dlg._refresh_async()
            except RuntimeError:
                pass

    @hook
    def on_network_env_changed(self, env: dict):
        """响应主程序校内/校外网络环境变化：校外按需切换代理并记录校内快照，回校后若无手动变动则完整恢复原校内代理模式。"""
        if self._stop_requested:
            return
        in_proxy_mode = bool(env.get('in_proxy_mode'))
        on_campus = bool(env.get('on_campus'))

        self._ensure_env_switch_attrs()
        self._env_gen += 1
        gen = self._env_gen

        if in_proxy_mode:
            def _ensure_off_campus():
                with self._env_switch_lock:
                    if self._stop_requested or gen != self._env_gen:
                        return False
                    already_off_campus = (self._last_env_in_proxy is True)
                    self._last_env_in_proxy = True

                    st = self.fetch_status()
                    started_by_auto = False
                    if st is None and (self.auto_start or self.auto_switch_off_campus):
                        ok, _ = self.start_daemon(_from_auto=True)
                        if ok:
                            st = self.fetch_status()
                            started_by_auto = True

                    if self.has_webvpn_credentials():
                        auth = (st or {}).get('auth') or {}
                        if not (auth.get('has_twfid') and not auth.get('session_expired')):
                            self.sync_webvpn_login(force=False)
                            st = self.fetch_status() or st

                    auth_now = (st or {}).get('auth') or {}
                    has_valid_auth = bool(auth_now.get('has_twfid') and not auth_now.get('session_expired'))
                    if (
                        self.auto_switch_off_campus
                        and st is not None
                        and has_valid_auth
                        and not already_off_campus
                        and not self._auto_switched_on
                        and not self._manual_changed_while_off_campus
                    ):
                        tun = st.get('tun_status') or {}
                        cfg = st.get('config') or {}
                        occupied = bool(st.get('system_proxy_occupied'))
                        tun_on = bool(
                            tun.get('running')
                            or tun.get('standby_for_clash')
                            or cfg.get('tun_enabled')
                        )
                        if not tun_on and not occupied:
                            before_state = self._extract_switch_state(st)
                            if before_state is not None:
                                target_mode = 'campus'
                                target_settings = {
                                    'direct_passthrough': True,
                                    'proxy_enabled': True,
                                    'system_proxy': True,
                                }
                                need_mode = (before_state['mode'] != target_mode)
                                need_settings = {
                                    k: v for k, v in target_settings.items()
                                    if before_state.get(k) != v
                                }
                                if need_mode or need_settings or started_by_auto:
                                    with self._env_state_lock:
                                        self._in_auto_switch_mutation = True
                                    try:
                                        ok_mode = True
                                        ok_set = True
                                        if need_mode:
                                            ok_mode, _ = self.set_mode(target_mode, _from_auto=True)
                                        if need_settings:
                                            req_settings = dict(need_settings)
                                            if req_settings.get('system_proxy'):
                                                req_settings['proxy_enabled'] = True
                                            ok_set, _ = self.update_settings(req_settings, _from_auto=True)
                                        after_st = self.fetch_status()
                                    finally:
                                        with self._env_state_lock:
                                            self._in_auto_switch_mutation = False

                                    applied_state = self._extract_switch_state(after_st)
                                    if (ok_mode or ok_set or started_by_auto) and applied_state is not None:
                                        campus_snapshot = dict(before_state)
                                        campus_snapshot['daemon_started_by_auto'] = started_by_auto
                                        with self._env_state_lock:
                                            self._campus_snapshot = campus_snapshot
                                            self._off_campus_applied_state = applied_state
                                            self._manual_changed_while_off_campus = False
                                            self._auto_switched_on = True
                                        self._save_auto_switch_state()
                                        sdk = getattr(self, 'sdk', None)
                                        if sdk is not None:
                                            sdk.logger_info(
                                                f"已切换至校外代理模式（已记录原校内状态：{_MODE_LABELS.get(before_state['mode'], before_state['mode'])}，"
                                                f"本地代理={'开' if before_state['proxy_enabled'] else '关'}，"
                                                f"系统代理={'开' if before_state['system_proxy'] else '关'}，"
                                                f"直连透传={'开' if before_state['direct_passthrough'] else '关'}）"
                                            )
                    return True

            _run_bg(_ensure_off_campus, '校外代理环境同步', self._on_env_switch_done)
        elif on_campus and env.get('on_campus_known', True):
            def _revert_on_campus():
                with self._env_switch_lock:
                    if self._stop_requested or gen != self._env_gen:
                        return False
                    self._last_env_in_proxy = False

                    with self._env_state_lock:
                        manual_changed = self._manual_changed_while_off_campus
                        auto_on = self._auto_switched_on
                        snap_ref = self._campus_snapshot
                        applied_ref = self._off_campus_applied_state
                    if manual_changed:
                        self._clear_auto_switch_state()
                        sdk = getattr(self, 'sdk', None)
                        if sdk is not None:
                            sdk.logger_info('校外期间存在手动代理调整，回校保持当前代理设置不变')
                        return True

                    if not (self.auto_switch_off_campus and auto_on and snap_ref):
                        return True

                    snapshot = dict(snap_ref)
                    expected_applied = dict(applied_ref) if applied_ref is not None else None

                    cur_st = self.fetch_status()
                    if cur_st is None and self.auto_start:
                        # 兼容开机刚启动内核与首次回校探测并发：等待 start_daemon 释放锁后再查一次
                        daemon_lock = getattr(self, '_daemon_lock', None)
                        if daemon_lock is not None:
                            with daemon_lock:
                                pass
                        cur_st = self.fetch_status()

                    if cur_st is None:
                        self._clear_auto_switch_state()
                        sdk = getattr(self, 'sdk', None)
                        if sdk is not None:
                            sdk.logger_info('代理内核已停止，跳过回校自动恢复')
                        return True

                    cur_state = self._extract_switch_state(cur_st)
                    if (
                        expected_applied is not None
                        and (cur_state != expected_applied or bool(cur_st.get('system_proxy_occupied')))
                    ):
                        self._clear_auto_switch_state()
                        sdk = getattr(self, 'sdk', None)
                        if sdk is not None:
                            sdk.logger_info('检测到代理状态在校外期间已被手动变更，回校保持当前代理设置不变')
                        return True

                    self._in_auto_switch_mutation = True
                    try:
                        if cur_state is None or cur_state['mode'] != snapshot['mode']:
                            self.set_mode(snapshot['mode'], _from_auto=True)

                        restore_payload = {}
                        for k in ('direct_passthrough', 'proxy_enabled', 'system_proxy'):
                            if cur_state is None or cur_state.get(k) != snapshot.get(k):
                                restore_payload[k] = bool(snapshot.get(k))
                        if restore_payload.get('system_proxy'):
                            restore_payload['proxy_enabled'] = True
                        if restore_payload:
                            self.update_settings(restore_payload, _from_auto=True)

                        if snapshot.get('daemon_started_by_auto') and not self.auto_start:
                            self.stop_daemon(_from_auto=True)
                    finally:
                        self._in_auto_switch_mutation = False

                    self._clear_auto_switch_state()
                    sdk = getattr(self, 'sdk', None)
                    if sdk is not None:
                        sdk.logger_info(
                            f"回校已自动恢复原校内代理模式（{_MODE_LABELS.get(snapshot['mode'], snapshot['mode'])}，"
                            f"本地代理={'开' if snapshot['proxy_enabled'] else '关'}，"
                            f"系统代理={'开' if snapshot['system_proxy'] else '关'}，"
                            f"直连透传={'开' if snapshot['direct_passthrough'] else '关'}）"
                        )
                    return True

            _run_bg(_revert_on_campus, '回校恢复代理设置', self._on_env_switch_done)

    def _get_host_notify_relay(self) -> Optional[_HostNotifyRelay]:
        if getattr(self, '_stop_requested', False):
            return None
        self._ensure_env_switch_attrs()
        with self._host_notify_relay_lock:
            if getattr(self, '_stop_requested', False):
                return None
            relay = getattr(self, '_host_notify_relay', None)
            app = QApplication.instance()
            if relay is None or (app is not None and relay.thread() is not app.thread()):
                relay = _HostNotifyRelay(
                    self._notify_host_network_display_main,
                    self._notify_host_proxy_changed_main,
                    self._trigger_background_poll_main,
                )
                self._host_notify_relay = relay
            return relay

    def _trigger_background_poll_main(self):
        if getattr(self, '_stop_requested', False):
            return
        fn = getattr(self, '_background_poll', None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _trigger_status_resync(self, delay_ms: int = 0, *, force: bool = False):
        if getattr(self, '_stop_requested', False):
            return
        now = time.monotonic()
        last = float(getattr(self, '_last_resync_ts', 0.0) or 0.0)
        if not force and (now - last) < 1.0:
            return
        self._last_resync_ts = now
        app = QApplication.instance()
        if app is None:
            return
        delay = max(0, int(delay_ms or 0))
        if QThread.currentThread() is not app.thread():
            try:
                relay = self._get_host_notify_relay()
                if relay is not None:
                    relay._resync_poll_sig.emit(delay)
            except RuntimeError:
                pass
            return
        if delay <= 0:
            self._trigger_background_poll_main()
        else:
            QTimer.singleShot(delay, self._trigger_background_poll_main)

    def _notify_host_network_display_main(self):
        parent = getattr(getattr(self, 'api', None), 'parent', None)
        fn = getattr(parent, 'refresh_network_display', None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _notify_host_network_display(self):
        app = QApplication.instance()
        if app is not None and QThread.currentThread() is not app.thread():
            try:
                relay = self._get_host_notify_relay()
                if relay is not None:
                    relay._display_sig.emit()
            except RuntimeError:
                pass
            return
        self._notify_host_network_display_main()

    def _notify_host_popover_shortcuts(self):
        pm = getattr(getattr(self, 'api', None), 'pm', None)
        if pm is not None and callable(getattr(pm, 'notify_popover_shortcuts_changed', None)):
            try:
                pm.notify_popover_shortcuts_changed()
            except Exception:
                pass

    def _notify_host_proxy_changed_main(self):
        self._notify_host_network_display_main()
        self._notify_host_popover_shortcuts()
        parent = getattr(getattr(self, 'api', None), 'parent', None)
        if parent is not None:
            try:
                parent._dynamic_spec = None
            except Exception:
                pass
            mon = getattr(parent, 'traffic_monitor', None)
            if mon is not None and callable(getattr(mon, 'refresh_now', None)):
                try:
                    mon.refresh_now()
                except Exception:
                    pass

    def _notify_host_proxy_changed(self):
        """同步刷新悬浮球显示、菜单指纹、浮卡快捷入口与实时流量快照（非主线程自动排队回主线程）。"""
        app = QApplication.instance()
        if app is not None and QThread.currentThread() is not app.thread():
            try:
                relay = self._get_host_notify_relay()
                if relay is not None:
                    relay._proxy_changed_sig.emit()
            except RuntimeError:
                pass
            return
        self._notify_host_proxy_changed_main()

    @hook
    def get_popover_shortcuts(self) -> list[dict]:
        """向主程序悬浮卡片底部右下角注册 WebVPN 代理控制面板入口。"""
        st = self.get_cached_status() if hasattr(self, '_status_lock') else None
        tip_lines = ['打开 WebVPN 全局代理控制面板']
        if isinstance(st, dict):
            cfg = st.get('config') or {}
            ca = st.get('ca') or {}
            tun = st.get('tun_status') or {}
            mode = str(cfg.get('mode') or 'campus')
            mode_label = _MODE_LABELS.get(mode, mode)
            tip_lines.append(f'· 状态：运行中（{mode_label}）')
            if tun.get('running'):
                tip_lines.append('· 接入：TUN 虚拟网卡接管')
            elif st.get('clash_bridge_active') or tun.get('standby_for_clash'):
                tip_lines.append('· 接入：Clash 混合端口接力')
            elif st.get('system_proxy_active'):
                tip_lines.append('· 接入：Windows 系统代理')
            elif st.get('proxy_running'):
                tip_lines.append('· 接入：仅本地代理端口')
            tip_lines.append(f"· 根证书：{'系统已信任' if ca.get('installed') else '未安装'}")
        else:
            tip_lines.append('· 状态：代理内核未运行')
            tip_lines.append('· 点击可管理内核启停、分流规则、根证书与 Clash 联动')
        return [
            {
                'id': 'webvpn_proxy_panel',
                'label': 'WebVPN 控制面板',
                'icon': FIF.VPN,
                'badge': '',
                'tone': 'default',
                'tooltip': '\n'.join(tip_lines),
                'callback': lambda: self.on_setting(),
            }
        ]

    @hook
    def control_proxy(self, action: str, value=None, on_done=None) -> bool:
        """供悬浮卡片等主程序快捷入口在主线程发起代理模式切换或开关控制。"""
        if getattr(self, '_stop_requested', False):
            return False

        act = str(action or '').strip().lower()
        if act == 'open_panel':
            self.on_setting()
            if callable(on_done):
                try:
                    on_done(True, '')
                except Exception:
                    pass
            return True

        if getattr(self, '_quick_action_busy', False):
            deadline = float(getattr(self, '_quick_action_deadline', 0.0) or 0.0)
            if deadline > 0.0 and time.monotonic() >= deadline:
                self._quick_action_busy = False
            else:
                return False
        if act == 'toggle_daemon':
            want_start = bool(value) if isinstance(value, bool) else (self.get_cached_status() is None)
            act = 'start_daemon' if want_start else 'stop_daemon'

        if act == 'set_mode':
            mode = str(value or '').strip().lower()
            if mode not in ('campus', 'all', 'direct'):
                return False
            label = '切换代理模式'
            task = lambda m=mode: self.set_mode(m)
        elif act == 'set_proxy_enabled':
            enable = bool(value)
            label = '本地代理'
            task = lambda v=enable: self.update_settings({'proxy_enabled': v})
        elif act == 'set_system_proxy':
            enable = bool(value)
            payload = {'proxy_enabled': True, 'system_proxy': True} if enable else {'system_proxy': False}
            label = 'Windows 系统代理'
            task = lambda p=payload: self.update_settings(p)
        elif act == 'set_tun_enabled':
            enable = bool(value)
            if enable and not self.is_daemon_admin():
                parent = getattr(getattr(self, 'api', None), 'parent', None)
                hide_pop = getattr(parent, '_hide_traffic_popover', None)
                if callable(hide_pop):
                    try:
                        hide_pop()
                    except Exception:
                        pass
                if not FramelessDialog.show_confirm(
                    '开启 TUN 虚拟网卡模式',
                    '开启 TUN 虚拟网卡需要管理员权限，系统将弹出 UAC 授权框提权后台代理内核。\n是否继续？',
                ):
                    return False
            label = 'TUN 模式'
            task = lambda v=enable: self.update_settings({'tun_enabled': v})
        elif act == 'set_direct_passthrough':
            enable = bool(value)
            label = '允许直连透传'
            task = lambda v=enable: self.update_settings({'direct_passthrough': v})
        elif act == 'start_daemon':
            label = '启动代理内核'
            task = self.start_daemon
        elif act == 'stop_daemon':
            label = '停止代理内核'
            task = self.stop_daemon
        else:
            return False

        self._ensure_env_switch_attrs()
        my_gen = int(getattr(self, '_quick_action_gen', 0)) + 1
        self._quick_action_gen = my_gen
        self._quick_action_busy = True
        self._quick_action_deadline = time.monotonic() + (
            35.0 if (act == 'set_tun_enabled' and bool(value)) else 20.0
        )

        def _finish(res):
            if getattr(self, '_quick_action_gen', my_gen) == my_gen:
                self._quick_action_busy = False
                self._quick_action_deadline = 0.0
            if isinstance(res, Exception):
                ok, msg = False, str(res)
            elif isinstance(res, tuple) and len(res) >= 2:
                ok, msg = bool(res[0]), str(res[1] or '')
            else:
                ok, msg = bool(res), ''

            log_obj = getattr(getattr(self, 'api', None), 'logger', None)
            if log_obj is not None:
                try:
                    if ok:
                        log_obj.info(f'[{PLUGIN_NAME}] {label}: {msg or "完成"}')
                    else:
                        log_obj.warning(f'[{PLUGIN_NAME}] {label}失败: {msg}')
                except Exception:
                    pass

            self._notify_host_proxy_changed()
            if callable(on_done):
                try:
                    on_done(ok, msg)
                except Exception:
                    pass

        _run_bg(task, label, _finish)
        return True

    @hook
    def get_guide_section(self, context: dict) -> dict:
        """向主程序「新手引导」第 2 步（WebVPN）提供额外代理配置区块"""
        widget = WebVPNProxyGuideWidget(self, context, parent=context.get('parent'))
        btn_panel = TransparentPushButton(FIF.SETTING, '完整控制台')
        btn_panel.clicked.connect(widget.open_full_panel)
        return {
            'id': 'webvpn_proxy',
            'step': 'webvpn',
            'order': 20,
            'title': '额外配置 · WebVPN 全局代理',
            'subtitle': '已检测到 WebVPN 全局代理插件，展开可一键安装根证书、同步登录并配置分流规则与接入方式。',
            'icon': FIF.GLOBE,
            'widget': widget,
            'collapsible': True,
            'expanded': True,
            'header_actions': [btn_panel],
        }

    def get_control_info(self) -> dict:
        """供附属插件获取当前本地控制接口地址、鉴权密钥与运行态。"""
        st = self.get_cached_status() if hasattr(self, '_status_lock') else None
        running = isinstance(st, dict)
        tun = (st.get('tun_status') or {}) if running else {}
        return {
            'control_port': int(getattr(self, 'control_port', 18119) or 18119),
            'proxy_port': int(getattr(self, 'proxy_port', 18118) or 18118),
            'control_token': str(getattr(self, '_control_token', '') or ''),
            'daemon_running': running,
            'proxy_running': bool(st.get('proxy_running')) if running else False,
            'tun_running': bool(tun.get('running')) if running else False,
            'stop_requested': bool(getattr(self, '_stop_requested', False)),
        }

    def has_webvpn_credentials(self) -> bool:
        wv = getattr(getattr(self, 'api', None), 'webvpn', None)
        return bool(
            wv is not None
            and getattr(wv, 'name', '')
            and getattr(wv, 'password', '')
            and getattr(wv, 'key', '')
        )

    def set_auto_start(self, enabled: bool) -> tuple[bool, str]:
        ok, err = _update_proxy_cfg_field('auto_start', bool(enabled))
        if not ok:
            return False, err
        self.auto_start = bool(enabled)
        return True, '已开启随主程序自动启动代理内核' if enabled else '已关闭随主程序自动启动代理内核'

    def apply_settings(self):
        """通用 config.toml 编辑器保存后的热应用回调"""
        old_ports = (self.proxy_port, self.control_port)
        self._reload_cfg()
        if self._poll_timer is not None:
            self._poll_timer.setInterval(max(self.sync_interval_sec, 2) * 1000)
        if (self.proxy_port, self.control_port) != old_ports and self.get_cached_status() is not None:
            def restart():
                self.stop_daemon(_from_auto=True)
                return self.start_daemon(_from_auto=True)
            _run_bg(restart, '重启WebVPN代理内核')

    # ── 内部配置与清理 ──

    def _reload_cfg(self):
        data = _ensure_config()
        sec = data.get('proxy') or {}
        self.auto_start = bool(sec.get('auto_start', True))
        self.proxy_port = int(sec.get('proxy_port', 18118) or 18118)
        self.control_port = int(sec.get('control_port', 18119) or 18119)
        self.auto_sync_twfid = bool(sec.get('auto_sync_twfid', True))
        self.sync_interval_sec = int(sec.get('sync_interval_sec', 5) or 5)
        self.enable_poll_log = bool(sec.get('enable_poll_log', True))
        self.auto_switch_off_campus = bool(sec.get('auto_switch_off_campus', False))
        self.trust_clash_override = bool(sec.get('trust_clash_override', False))

    def set_auto_switch_off_campus(self, enabled: bool) -> tuple[bool, str]:
        ok, err = _update_proxy_cfg_field('auto_switch_off_campus', bool(enabled))
        if not ok:
            return False, err
        self.auto_switch_off_campus = bool(enabled)
        if not self.auto_switch_off_campus:
            self._clear_auto_switch_state()
        return True, '已开启校外自动切换 / 回校自动恢复原代理模式' if enabled else '已关闭校外自动切换'

    def set_trust_clash_override(self, enabled: bool) -> tuple[bool, str]:
        ok, err = _update_proxy_cfg_field('trust_clash_override', bool(enabled))
        if not ok:
            return False, err
        self.trust_clash_override = bool(enabled)
        self._notify_host_network_display()
        return True, '已将 Clash 扩展脚本接力纳入代理生效判定' if enabled else '已恢复严格系统代理/TUN 接管判定'

    def set_poll_log_enabled(self, enabled: bool) -> tuple[bool, str]:
        ok, err = _update_proxy_cfg_field('enable_poll_log', bool(enabled))
        if not ok:
            return False, err
        self.enable_poll_log = bool(enabled)
        return True, '已开启轮询调试日志 (DEBUG)' if enabled else '已禁用状态轮询日志'

    def _cleanup(self, fast: bool = False):
        self._stop_requested = True
        if self._poll_timer is not None:
            try:
                self._poll_timer.stop()
            except Exception:
                pass
            self._poll_timer = None

        if self._twfid_connected:
            try:
                self.api.webvpn.twfid_update.disconnect(self._twfid_receiver.on_twfid)
            except Exception:
                pass
            self._twfid_connected = False
        if self._twfid_receiver is not None:
            try:
                self._twfid_receiver.deleteLater()
            except Exception:
                pass
            self._twfid_receiver = None

        relay = getattr(self, '_host_notify_relay', None)
        if relay is not None:
            try:
                relay.deleteLater()
            except Exception:
                pass
            self._host_notify_relay = None

        if self._dialog is not None:
            try:
                self._dialog.close()
            except Exception:
                pass
            self._dialog = None

        callback_srv = self._callback_srv
        self._callback_srv = None

        if fast:
            # 程序退出路径：短超时非阻塞清理，绝不等待后台 HTTP 锁或轮询锁，防止界面卡死
            self._stop_daemon_fast()
            if callback_srv is not None:
                threading.Thread(
                    target=callback_srv.stop,
                    name='WebVPNProxyCallbackStop',
                    daemon=True,
                ).start()
            self._close_http_nonblocking()
            self._close_ctrl_http_nonblocking()
            self._close_traffic_http_nonblocking()
        else:
            # 禁用插件路径：将停止守护进程与回调服务放到后台线程，避免阻塞设置界面
            def bg_cleanup():
                try:
                    self.stop_daemon()
                except Exception:
                    pass
                if callback_srv is not None:
                    try:
                        callback_srv.stop()
                    except Exception:
                        pass
                self._close_http_nonblocking()
                self._close_ctrl_http_nonblocking()
                self._close_traffic_http_nonblocking()

            threading.Thread(
                target=bg_cleanup,
                name='WebVPNProxyDisableCleanup',
                daemon=True,
            ).start()

    @staticmethod
    def is_admin() -> bool:
        try:
            import ctypes
            return ctypes.windll.shell32.IsUserAnAdmin() != 0
        except Exception:
            return False

    def is_daemon_admin(self) -> bool:
        if self.is_admin():
            return True
        st = self.get_cached_status() if hasattr(self, '_status_lock') else None
        return bool(isinstance(st, dict) and st.get('is_admin'))

    def _ctrl_url(self, path: str) -> str:
        return f'http://127.0.0.1:{self.control_port}{path}'

    def get_cached_status(self) -> Optional[dict]:
        with self._status_lock:
            return self._cached_status

    def _set_cached_status(self, st: Optional[dict]):
        with self._status_lock:
            self._cached_status = st
        self._ensure_env_switch_attrs()
        should_mark = False
        if isinstance(st, dict):
            with self._env_state_lock:
                if (
                    self._auto_switched_on
                    and not self._in_auto_switch_mutation
                    and self._off_campus_applied_state is not None
                ):
                    cur_state = self._extract_switch_state(st)
                    if cur_state != self._off_campus_applied_state or bool(st.get('system_proxy_occupied')):
                        should_mark = True
        if should_mark:
            self._mark_manual_proxy_change('external_status_diff')

    # ── 守护进程启停 ──

    def start_daemon(self, *, _from_auto: bool = False) -> tuple[bool, str]:
        with self._daemon_lock:
            if self._stop_requested:
                return False, '插件已停止'
            self._starting_daemon = True
            try:
                if self.fetch_status(strict=True) is not None:
                    self._notify_host_proxy_changed()
                    return True, '代理内核已在运行'
                if not PROXY_EXE.exists():
                    return False, f'缺少内核程序 {PROXY_EXE}'

                cb_url = self._callback_srv.url if self._callback_srv is not None else ''
                cmd = [
                    str(PROXY_EXE),
                    '--data-dir', self._data_dir,
                    '--port', str(self.proxy_port),
                    '--control-port', str(self.control_port),
                    '--parent-pid', str(os.getpid()),
                    '--control-token', self._control_token,
                    '--auth-callback-url', cb_url,
                ]
                twfid = getattr(self.api.webvpn, 'twfid', '') or ''
                if twfid:
                    cmd.extend(['--twfid', twfid])

                try:
                    self._proc = subprocess.Popen(
                        cmd,
                        cwd=str(PLUGIN_PATH),
                        creationflags=subprocess.CREATE_NO_WINDOW,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception as e:
                    self.sdk.logger_error(f'启动 webvpn_proxy.exe 失败: {e}')
                    return False, f'启动失败: {e}'

                for _ in range(25):
                    if self._stop_requested:
                        return False, '启动已取消'
                    time.sleep(0.15)
                    if self._stop_requested:
                        return False, '启动已取消'
                    st = self.fetch_status(strict=True)
                    if st is not None:
                        if not _from_auto:
                            self._mark_manual_proxy_change('start_daemon')
                        self._notify_host_proxy_changed()
                        self._trigger_status_resync(700, force=True)
                        self.sdk.logger_info(f'代理内核已启动 (控制面板 http://127.0.0.1:{self.control_port}/)')
                        return True, f'已启动 (控制面板端口 {self.control_port})'
                    if self._proc.poll() is not None:
                        break

                return False, '代理内核启动超时或端口被占用，请检查 config/webvpn_proxy/proxy.log'
            finally:
                self._starting_daemon = False

    def _stop_daemon_fast(self):
        """退出时使用的快速停止：不无限等待后台启动锁或 HTTP 锁"""
        if self._proc is None and self.get_cached_status() is None:
            return
        shutdown_headers = {
            'X-Control-Token': self._control_token,
            'Connection': 'close',
        }
        ctrl_lock = self._get_ctrl_http_lock()
        if ctrl_lock.acquire(blocking=False):
            try:
                self._get_ctrl_http().post(
                    self._ctrl_url('/shutdown'),
                    headers=shutdown_headers,
                    timeout=0.4,
                )
            except Exception:
                pass
            finally:
                self._finish_pending_ctrl_http_close_locked()
                ctrl_lock.release()
        else:
            try:
                with requests.Session() as tmp_sess:
                    tmp_sess.trust_env = False
                    tmp_sess.post(
                        self._ctrl_url('/shutdown'),
                        headers=shutdown_headers,
                        timeout=0.4,
                    )
            except Exception:
                pass

        acquired = self._daemon_lock.acquire(timeout=0.15)
        try:
            proc = self._proc
            if proc is not None:
                try:
                    proc.wait(timeout=0.6)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.3)
                    except Exception:
                        pass
                except Exception:
                    pass
                self._proc = None
        finally:
            if acquired:
                self._daemon_lock.release()
        self._set_cached_status(None)

    def stop_daemon(self, *, _from_auto: bool = False) -> tuple[bool, str]:
        with self._daemon_lock:
            with self._get_ctrl_http_lock():
                try:
                    self._get_ctrl_http().post(
                        self._ctrl_url('/shutdown'),
                        headers={
                            'X-Control-Token': self._control_token,
                            'Connection': 'close',
                        },
                        timeout=1.5,
                    )
                except Exception:
                    pass
                finally:
                    self._finish_pending_ctrl_http_close_locked()

            if self._proc is not None:
                try:
                    self._proc.wait(timeout=2.5)
                except subprocess.TimeoutExpired:
                    try:
                        self._proc.terminate()
                        self._proc.wait(timeout=2)
                    except Exception:
                        pass
                except Exception:
                    pass
                self._proc = None
            else:
                for _ in range(20):
                    if self.fetch_status(strict=True) is None:
                        break
                    time.sleep(0.15)

            self._status_fail_count = 0
            self._traffic_fail_count = 0
            self._set_cached_status(None)
            if not _from_auto:
                self._mark_manual_proxy_change('stop_daemon')
            return True, '代理内核已停止'

    # ── HTTP 控制与状态轮询 ──

    def fetch_status(self, *, strict: bool = False, timeout: Optional[tuple[float, float]] = None) -> Optional[dict]:
        with self._get_http_lock():
            cached = self.get_cached_status()
            eff_timeout = timeout if timeout is not None else ((0.8, 2.5) if cached is not None else (0.6, 1.8))
            last_exc: Optional[Exception] = None
            url = self._ctrl_url('/status')
            try:
                for attempt in range(2):
                    try:
                        kwargs = {'timeout': eff_timeout}
                        if attempt > 0:
                            kwargs['headers'] = {'Connection': 'close'}
                        r = self._http.get(url, **kwargs)
                        if r.status_code == 200:
                            st = r.json()
                            self._status_fail_count = 0
                            self._traffic_fail_count = 0
                            self._set_cached_status(st)
                            return st
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        if attempt == 0 and _is_stale_keepalive_error(exc):
                            continue
                        break

                if (
                    not strict
                    and isinstance(last_exc, requests.exceptions.ReadTimeout)
                    and cached is not None
                ):
                    fails = int(getattr(self, '_status_fail_count', 0)) + 1
                    self._status_fail_count = fails
                    if fails < 2:
                        return cached

                self._status_fail_count = 0
                self._set_cached_status(None)
                return None
            finally:
                self._finish_pending_http_close_locked()

    def _background_poll(self):
        if self._poll_busy:
            return
        self._poll_busy = True

        def task():
            st = self.fetch_status()
            if st is not None and self.auto_sync_twfid:
                auth = st.get('auth') or {}
                cur_twfid = getattr(self.api.webvpn, 'twfid', '') or ''
                if cur_twfid and not auth.get('has_twfid'):
                    self.push_twfid(cur_twfid)
            return st

        def done(st):
            self._poll_busy = False
            if isinstance(st, Exception):
                return
            sig = None
            if isinstance(st, dict):
                cfg = st.get('config') or {}
                auth = st.get('auth') or {}
                tun = st.get('tun_status') or {}
                ca = st.get('ca') or {}
                sig = (
                    True,
                    bool(auth.get('has_twfid') and not auth.get('session_expired')),
                    cfg.get('mode'),
                    bool(st.get('proxy_running')),
                    bool(st.get('system_proxy_active')),
                    bool(st.get('system_proxy_occupied')),
                    bool(cfg.get('tun_enabled')),
                    bool(tun.get('desired_enabled')),
                    bool(tun.get('running')),
                    bool(tun.get('standby_for_clash')),
                    bool(st.get('clash_bridge_active') or tun.get('standby_for_clash')),
                    bool(cfg.get('direct_passthrough', True)),
                    bool(ca.get('installed')),
                )
            if sig != self._last_status_sig:
                self._last_status_sig = sig
                self._notify_host_proxy_changed()

        lvl = logging.DEBUG if self.enable_poll_log else None
        _run_bg(task, 'WebVPN代理轮询', done, log_level=lvl)

    def push_twfid(self, twfid: str) -> tuple[bool, str]:
        val = (twfid or '').strip()
        if not val:
            return False, 'TWFID 为空'
        with self._get_ctrl_http_lock():
            try:
                r = self._get_ctrl_http().post(
                    self._ctrl_url('/twfid'),
                    json={'twfid': val},
                    timeout=(0.8, 2.0),
                )
                if r.status_code == 200:
                    return True, '已同步 TWFID 到代理内核'
                return False, r.text
            except Exception as e:
                return False, f'同步 TWFID 失败: {e}'
            finally:
                self._finish_pending_ctrl_http_close_locked()

    def _on_twfid_updated(self, twfid: str):
        if not self.auto_sync_twfid or not twfid:
            return
        _run_bg(lambda t=twfid: self.push_twfid(t), '同步TWFID到代理')

    def _handle_go_relogin_callback(self, manual: bool) -> tuple[bool, str, str]:
        """响应 Go 内核的重登回调：调用主程序 api.webvpn.login()"""
        with self._relogin_lock:
            wv = self.api.webvpn
            if not (getattr(wv, 'name', '') and getattr(wv, 'password', '') and getattr(wv, 'key', '')):
                return False, '', '主程序未配置 WebVPN 账号、密码或 TOTP 密钥'
            try:
                if not manual and wv.getState() and wv.twfid:
                    return True, wv.twfid, ''
                res = wv.login()
                if wv.twfid:
                    return True, wv.twfid, ''
                return False, '', str(res or '登录未返回 TWFID')
            except Exception as e:
                return False, '', str(e)

    def sync_webvpn_login(self, force: bool = False) -> tuple[bool, str]:
        wv = self.api.webvpn
        if not (getattr(wv, 'name', '') and getattr(wv, 'password', '') and getattr(wv, 'key', '')):
            return False, '请先在主程序「设置 → WebVPN」配置账号、密码和动态口令密钥'
        try:
            if force:
                res = wv.login()
            else:
                wv.autoLogin()
                res = wv.twfid
            twfid = getattr(wv, 'twfid', '') or ''
            if not twfid:
                return False, str(res or '登录失败，未获取 TWFID')
            if self.fetch_status() is not None:
                ok, msg = self.push_twfid(twfid)
                if not ok:
                    return False, msg
                return True, 'WebVPN 登录态已同步到代理内核'
            return True, 'WebVPN 登录成功（启动代理内核后将自动同步）'
        except Exception as e:
            return False, str(e)

    def _ctrl_post_json(self, path: str, payload: dict, timeout: tuple[float, float]):
        url = self._ctrl_url(path)
        with self._get_ctrl_http_lock():
            try:
                for attempt in range(2):
                    try:
                        kwargs = {'json': payload, 'timeout': timeout}
                        if attempt > 0:
                            kwargs['headers'] = {'Connection': 'close'}
                        r = self._get_ctrl_http().post(url, **kwargs)
                        return r, r.json()
                    except Exception as exc:
                        if attempt == 0 and _is_stale_keepalive_error(exc):
                            continue
                        raise
            finally:
                self._finish_pending_ctrl_http_close_locked()

    def set_mode(self, mode: str, *, _from_auto: bool = False) -> tuple[bool, str]:
        try:
            r, data = self._ctrl_post_json('/mode', {'mode': mode}, timeout=(0.8, 3.0))
            if r.status_code == 200 and data.get('ok'):
                if not _from_auto:
                    self._mark_manual_proxy_change('set_mode')
                self.fetch_status()
                return True, f"已切换为 {_MODE_LABELS.get(mode, mode)}"
            return False, data.get('error', r.text)
        except Exception as e:
            return False, str(e)

    def update_settings(self, payload: dict, *, _from_auto: bool = False) -> tuple[bool, str]:
        try:
            timeout = (0.8, 12.0) if ('tun_enabled' in payload or 'winhttp_proxy' in payload) else (0.8, 4.0)
            r, data = self._ctrl_post_json('/settings', payload, timeout=timeout)
            if r.status_code != 200 or not data.get('ok'):
                return False, data.get('error', r.text)
            if not _from_auto and isinstance(payload, dict) and (_TRACKED_MANUAL_SETTING_KEYS & set(payload.keys())):
                self._mark_manual_proxy_change('update_settings')
            if data.get('elevating'):
                # 等待提权后的新实例重新上线（严格单调时钟预算，区分取消 UAC 回滚与真正提权成功）
                self._elevating_tun = True
                self._proc = None
                start_ts = time.monotonic()
                deadline = start_ts + 22.0
                saw_offline = False
                try:
                    time.sleep(0.25)
                    while time.monotonic() < deadline:
                        if self._stop_requested:
                            return False, '已停止'
                        st = self.fetch_status(strict=True, timeout=(0.35, 0.9))
                        if st is None:
                            saw_offline = True
                            time.sleep(0.25)
                            continue
                        if bool(st.get('is_admin')):
                            if payload.get('tun_enabled'):
                                tun_deadline = min(deadline, time.monotonic() + 3.0)
                                while time.monotonic() < tun_deadline:
                                    tun_st = st.get('tun_status') or {}
                                    if tun_st.get('running') or tun_st.get('standby_for_clash') or tun_st.get('error'):
                                        break
                                    if self._stop_requested:
                                        return False, '已停止'
                                    time.sleep(0.25)
                                    st = self.fetch_status(strict=True, timeout=(0.35, 0.9)) or st
                                tun_st = st.get('tun_status') or {}
                                tun_err = str(tun_st.get('error') or '').strip()
                                self._notify_host_proxy_changed()
                                if tun_err and not (tun_st.get('running') or tun_st.get('standby_for_clash')):
                                    return False, f'TUN 启动失败: {tun_err}'
                            else:
                                self._notify_host_proxy_changed()
                            return True, 'TUN 内核已提权并上线'
                        cfg = st.get('config') or {}
                        if saw_offline or (time.monotonic() - start_ts >= 1.0 and not cfg.get('tun_enabled')):
                            self._notify_host_proxy_changed()
                            return False, '已取消管理员授权，TUN 未开启'
                        time.sleep(0.25)
                    self._notify_host_proxy_changed()
                    return False, '等待提权内核启动超时（可能取消了 UAC 授权）'
                finally:
                    self._elevating_tun = False
            self.fetch_status()
            return True, '设置已更新'
        except Exception as e:
            return False, str(e)

    def cert_action(self, act: str) -> tuple[bool, str]:
        try:
            r, data = self._ctrl_post_json(f'/cert/{act}', {}, timeout=(0.8, 15.0))
            if r.status_code == 200 and data.get('ok'):
                self.fetch_status()
                return True, '根证书已安装到系统' if act == 'install' else '根证书已卸载'
            return False, data.get('error', r.text)
        except Exception as e:
            return False, str(e)

    def download_clash_script(self) -> tuple[bool, str, str]:
        with self._get_http_lock():
            try:
                r = self._http.get(self._ctrl_url('/clash-script.js'), timeout=3.0)
                if r.status_code == 200:
                    return True, r.text, ''
                return False, '', f'HTTP {r.status_code}'
            except Exception as e:
                return False, '', str(e)
            finally:
                self._finish_pending_http_close_locked()

    # ── 托盘/悬浮球右键菜单动作 ──

    def open_web_panel(self, *_, parent=None):
        def ensure_and_open():
            if self.fetch_status() is None:
                ok, err = self.start_daemon()
                if not ok:
                    return False, err
            return True, f'http://127.0.0.1:{self.control_port}/'

        def done(res):
            if isinstance(res, tuple) and res[0]:
                webbrowser.open(res[1])
            else:
                msg = res[1] if isinstance(res, tuple) else str(res)
                if parent is not None:
                    _toast('error', '打开网页控制台失败', msg, parent=parent, logger=self.api.logger)
                else:
                    self.api.logger.error(f'[{PLUGIN_NAME}] 打开网页控制台失败: {msg}')

        _run_bg(ensure_and_open, '打开WebVPN网页控制台', done)

    def _menu_start_daemon(self, *_):
        def done(res):
            if isinstance(res, tuple) and res[0]:
                self.api.logger.info(f'[{PLUGIN_NAME}] {res[1]}')
            else:
                msg = res[1] if isinstance(res, tuple) else str(res)
                self.api.logger.error(f'[{PLUGIN_NAME}] 启动失败: {msg}')
            self._notify_host_proxy_changed()

        _run_bg(self.start_daemon, '启动代理内核', done)

    def _menu_setting(self, payload: dict, label: str):
        def done(res):
            if isinstance(res, tuple) and res[0]:
                self.api.logger.info(f'[{PLUGIN_NAME}] {label}: {res[1]}')
            else:
                msg = res[1] if isinstance(res, tuple) else str(res)
                self.api.logger.error(f'[{PLUGIN_NAME}] {label}失败: {msg}')
            self._notify_host_proxy_changed()

        _run_bg(lambda: self.update_settings(payload), label, done)

    def _menu_toggle_tun(self, enable: bool):
        if enable and not self.is_daemon_admin():
            if not FramelessDialog.show_confirm(
                '开启 TUN 虚拟网卡模式',
                '开启 TUN 虚拟网卡需要管理员权限，系统将弹出 UAC 授权框提权后台代理内核。\n是否继续？',
            ):
                return
        self._menu_setting({'tun_enabled': enable}, 'TUN 模式')

    def _menu_set_mode(self, mode: str):
        def done(res):
            if isinstance(res, tuple) and res[0]:
                self.api.logger.info(f'[{PLUGIN_NAME}] 分流规则: {res[1]}')
            else:
                msg = res[1] if isinstance(res, tuple) else str(res)
                self.api.logger.error(f'[{PLUGIN_NAME}] 切换规则失败: {msg}')
            self._notify_host_proxy_changed()

        _run_bg(lambda: self.set_mode(mode), '切换分流规则', done)

    def _menu_sync_login(self, *_):
        def done(res):
            if isinstance(res, tuple) and res[0]:
                self.api.logger.info(f'[{PLUGIN_NAME}] WebVPN 同步: {res[1]}')
            else:
                msg = res[1] if isinstance(res, tuple) else str(res)
                self.api.logger.warning(f'[{PLUGIN_NAME}] WebVPN 同步: {msg}')

        _run_bg(lambda: self.sync_webvpn_login(force=False), '同步WebVPN登录', done)
