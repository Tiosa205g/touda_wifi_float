"""卡死 / 未响应（含多窗口同时开启、模态隔离、锁竞争、定时器防重入、高频重绘与后台突发任务）压力测试。"""

from __future__ import annotations

import importlib.util
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import shiboken6
from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsDropShadowEffect, QPushButton
from qfluentwidgets import Theme

from src.config import CfgParse
from src.touda import _ACTIVE_BG_TASKS, _BG_LOCK, run_bg, wait_bg_tasks, webvpn
from ui.components.frameless_dialog import FramelessDialog, UpdateDialog
from ui.theme import apply_app_theme, get_current_color_scheme_id, get_current_theme_mode
from ui.windows import settings_window as sw_mod

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
ASSISTANT_DIR = PLUGINS_DIR / "汕大助手"
for _p in (PLUGINS_DIR, ASSISTANT_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from stu_assistant_core import mail_module, oa_module, power_module, service_module
from stu_assistant_core.panel import StuAssistantWindow


def _load_plugin_mod(mod_name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(mod_name, str(PLUGINS_DIR / rel_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


proxy_mod = _load_plugin_mod("stress_webvpn_proxy_mod", "WebVPN代理/main.py")
totp_mod = _load_plugin_mod("stress_totp_mod", "TOTP验证器/main.py")
ip_mod = _load_plugin_mod("stress_ip_switch_mod", "切换ip/main.py")
assistant_mod = _load_plugin_mod("stress_stu_assistant_mod", "汕大助手/main.py")


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _pump(qapp, ms: int = 40):
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()


def _make_fake_host():
    host = MagicMock()
    host.get_skin_id.return_value = "crystal"
    host.is_edge_snap_enabled.return_value = True
    host.is_edge_auto_hide_enabled.return_value = True
    host.get_traffic_display_mode.return_value = "always"
    host.get_network_mode.return_value = "auto"
    host.get_network_env.return_value = {"on_campus": True, "in_proxy_mode": False}
    host.pm = MagicMock()
    host.pm.get_guide_sections.return_value = []
    host.pm.list_all.return_value = []
    host.webvpn = MagicMock()
    host.webvpn.twfid = "mock_twfid"
    return host


def _make_fake_assistant():
    plg = assistant_mod.Plugin()
    plg.api = MagicMock()
    plg.api.parent = MagicMock()
    plg.api.pm = MagicMock()
    plg.api.logger = MagicMock()
    plg.api.webvpn.twfid = "mock_twfid"
    plg.sdk = MagicMock()
    plg.oa_client = MagicMock()
    plg.oa_client.fetch_page.return_value = {"rows": [], "total": 0}
    plg.oa_client.fetch_detail.return_value = {"title": "测试通知", "html": "<p>内容</p>", "attachments": []}
    plg.oa_client.fetch_image.return_value = None
    plg.service_client = service_module.WechatServiceClient(plg.api)
    plg.power_client = power_module.PowerClient(plg.api)
    plg._oa_new_count = 1
    plg._mail_unread = 2
    plg._detail_cache = {}
    plg._detail_dlgs = {}
    plg._search_cache = {}
    plg._service_login_cache = {"name": "24sanzhang", "ok": True, "ts": 9e18}
    plg._power_cache = None
    plg._panel_win = None
    plg._compose_dlgs = []
    plg._disabled = False
    plg.list_accounts = lambda: [{"idx": 0, "name": "24sanzhang", "email": "24sanzhang@stu.edu.cn"}]
    plg.get_email_address = lambda: "24sanzhang@stu.edu.cn"
    plg.get_current_account = lambda: {"name": "24sanzhang", "pwd": "pwd"}
    return plg


def _make_fake_totp_plugin(tmp_path: Path):
    plg = totp_mod.Plugin()
    plg.api = MagicMock()
    plg.api.logger = MagicMock()
    plg.sdk = MagicMock()
    plg._dialog = None
    plg.expiring_threshold_sec = 5
    plg.copy_clear_seconds = 30
    plg.show_pinned_in_menu = True
    plg.max_menu_entries = 10
    vault_path = tmp_path / "totp_vault.toml"
    plg.vault = totp_mod.TotpVault(str(vault_path))
    for i in range(6):
        plg.vault.add_entry(
            name=f"账号 {i}",
            issuer="STU",
            account=f"user{i}",
            group="默认",
            secret="JBSWY3DPEHPK3PXP",
            digits=6,
            period=30,
            algorithm="SHA1",
        )
    return plg


def _make_fake_proxy_plugin():
    plg = proxy_mod.Plugin()
    plg.api = MagicMock()
    plg.api.logger = MagicMock()
    plg.api.webvpn.twfid = "abc123456"
    plg.sdk = MagicMock()
    plg._dialog = None
    plg.enable_poll_log = False
    plg.auto_switch_off_campus = False
    plg.trust_clash_override = False
    plg.auto_start = False
    plg.control_port = 18119
    plg.proxy_port = 18118
    plg._cached_status = None
    plg._status_lock = threading.Lock()
    plg._http = MagicMock()
    plg._http_lock = threading.RLock()
    plg._http_close_pending = False
    plg._traffic_http = MagicMock()
    plg._traffic_lock = threading.Lock()
    plg._traffic_close_pending = False
    plg._daemon_lock = threading.Lock()
    plg._stop_requested = False
    plg._proc = None
    plg._control_token = "tok"
    plg._callback_srv = None
    plg._poll_timer = None
    plg._twfid_connected = False
    plg._twfid_receiver = None
    plg.fetch_status = lambda: None
    return plg


def test_multi_window_simultaneous_open_and_cross_interaction(qapp, tmp_path, monkeypatch):
    """同时开启全部功能窗口，验证无模态锁死、单实例复用、跨窗口点击交互与 WindowModal 隔离。"""
    fake_adapters = [
        {"name": "Ethernet", "ip": "10.0.0.10", "mask": "255.255.255.0", "gateway": "10.0.0.1", "dhcp": True}
    ]
    monkeypatch.setattr(proxy_mod, "_run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(oa_module, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(mail_module, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(service_module, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(power_module, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(ip_mod, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(ip_mod, "get_adapters", lambda: fake_adapters)
    monkeypatch.setattr(ip_mod, "_ping_ip", lambda ip, timeout=150: (ip, False))
    monkeypatch.setattr(oa_module, "_add_read_docid", lambda *a, **kw: False)

    fake_host = _make_fake_host()
    settings_win = sw_mod.SettingsWindow(version="v1.4.9", pm=fake_host.pm, host=fake_host)
    settings_win.show()

    assistant = _make_fake_assistant()
    assistant.show_panel("oa")
    assistant_win = assistant._panel_win
    assert isinstance(assistant_win, StuAssistantWindow)

    # 非模态打开通知详情、写邮件、宿舍 Wi-Fi 管理
    assistant.open_notice_detail(10001, parent=assistant_win, meta={"title": "通知A"})
    assistant.open_notice_detail(10001, parent=assistant_win, meta={"title": "通知A"})  # 单实例复用
    assert len(assistant._detail_dlgs) == 1
    notice_dlg = assistant._detail_dlgs[10001]

    assistant.show_compose(to="a@stu.edu.cn", subject="主题", body="内容", parent=assistant_win)
    compose_dlg = assistant._compose_dlgs[0]

    assistant_win.switch_to_module("service")
    service_page = assistant_win.get_page("service")
    service_page._open_dorm_wifi_dialog()
    service_page._open_dorm_wifi_dialog()  # 单实例复用
    dorm_dlg = service_page._dorm_wifi_dlg
    assert dorm_dlg is not None

    # 非模态打开 WebVPN 代理控制台、TOTP 验证器
    proxy_plg = _make_fake_proxy_plugin()
    proxy_plg.on_setting()
    proxy_dlg = proxy_plg._dialog
    proxy_plg.on_setting()
    assert proxy_plg._dialog is proxy_dlg

    totp_plg = _make_fake_totp_plugin(tmp_path)
    totp_plg.on_setting()
    totp_dlg = totp_plg._dialog
    totp_plg.on_setting()
    assert totp_plg._dialog is totp_dlg

    # 非模态打开 切换ip 工具窗
    ip_plg = ip_mod.Plugin()
    ip_plg.api = MagicMock()
    ip_plg.sdk = MagicMock()
    ip_plg._single_dialogs = {}
    ip_plg._open_dialogs = []
    net_dlg = ip_plg.show_network_info()
    assert ip_plg.show_network_info() is net_dlg
    ddns_cfg_dlg = ip_plg.ddns_config()
    ddns_st_dlg = ip_plg.ddns_status()

    # 打开一个扫描窗用于验证 closeEvent 立即取消 _ScanPoller
    scan_dlg = ip_mod.ScanResultDialog(
        fake_adapters[0], ["10.0.0.1", "10.0.0.2"], "测试扫描", parent=None
    )
    scan_dlg.show()
    assert scan_dlg._poller is not None

    # 没有任何顶层功能窗触发应用级模态阻塞
    _pump(qapp, 30)
    assert QApplication.activeModalWidget() is None

    # 验证所有大窗口均未挂载 CPU 高斯模糊 QGraphicsDropShadowEffect
    for w in (assistant_win, notice_dlg, compose_dlg, dorm_dlg, proxy_dlg, totp_dlg, net_dlg, ddns_cfg_dlg, ddns_st_dlg, scan_dlg):
        assert not isinstance(w._outer.graphicsEffect(), QGraphicsDropShadowEffect), f"{type(w).__name__} still uses QGraphicsDropShadowEffect"
        assert w.isVisible()

    # 验证 WindowModal 隔离：settings_win 弹出模态子窗时，其它独立窗口仍可响应点击
    sibling_clicks = []
    sibling_btn = QPushButton("sibling", proxy_dlg._outer)
    sibling_btn.clicked.connect(lambda: sibling_clicks.append(True))
    sibling_btn.setGeometry(10, 10, 80, 28)
    sibling_btn.show()

    modal_child = FramelessDialog(parent=settings_win)
    assert modal_child.windowModality() == Qt.WindowModal

    def _click_sibling_and_close_modal():
        try:
            QTest.mouseClick(sibling_btn, Qt.LeftButton)
        finally:
            if shiboken6.isValid(modal_child):
                modal_child.accept()

    QTimer.singleShot(30, _click_sibling_and_close_modal)
    modal_child.exec()
    assert sibling_clicks == [True], "WindowModal child on SettingsWindow blocked sibling WebVPNProxyDialog!"

    # 逐个切换汕大助手子页面与编辑写邮件文本框，确认无异常与卡死
    for mk in ("oa", "mail", "service", "power", "settings"):
        assistant_win.switch_to_module(mk)
    compose_dlg.edit_subject.setText("多窗口并发编辑验证")
    assert compose_dlg.edit_subject.text() == "多窗口并发编辑验证"

    # 关闭仍在进行中的扫描窗时必须立即停掉 _ScanPoller（模拟慢 ping 确保未提前完成）
    slow_ping_ev = threading.Event()
    monkeypatch.setattr(ip_mod, "_ping_ip", lambda ip, timeout=150: (slow_ping_ev.wait(timeout=1.0) and (ip, False) or (ip, False)))
    scan_dlg2 = ip_mod.ScanResultDialog(
        fake_adapters[0], ["10.0.0.1", "10.0.0.2", "10.0.0.3"], "取消扫描验证", parent=None
    )
    scan_dlg2.show()
    poller = scan_dlg2._poller
    assert poller is not None
    scan_dlg2.close()
    _pump(qapp, 20)
    assert poller._cancel is True
    assert poller._timer is None
    assert scan_dlg2._poller is None
    slow_ping_ev.set()

    # 全部清理
    scan_dlg.close()
    assistant._close_open_windows()
    proxy_plg._cleanup(fast=True)
    totp_plg.on_disable()
    ip_plg._close_open_dialogs()
    settings_win.close()
    _pump(qapp, 40)


def test_float_ball_show_event_defers_update_dialog_non_modal(qapp, monkeypatch):
    """FloatBall.showEvent() 严禁同步调用 UpdateDialog.exec()；应延迟为非模态单实例弹窗。"""
    from src import win_float_ball

    fb = win_float_ball.FloatBall.__new__(win_float_ball.FloatBall)
    super(win_float_ball.FloatBall, fb).__init__()
    fb._version = "v1.4.9"
    fb._update_dialog = None
    fb._pending_update = SimpleNamespace(
        tag_name="v1.5.0",
        body="更新说明",
        html_url="https://example.com",
    )
    fb._edge_snap_enabled = False
    fb._edge_auto_hide = False
    fb._docked_edge = None
    fb._is_tucked = False
    fb._hide_timer = QTimer(fb)
    fb._dock_watch_timer = QTimer(fb)
    fb._traffic_capsule = None
    fb._traffic_popover = None
    fb._popover_show_timer = QTimer(fb)
    fb._popover_hide_timer = QTimer(fb)
    fb.ui = SimpleNamespace(waterBall=MagicMock())
    fb.get_skin_id = lambda: "crystal"
    fb._sync_traffic_capsule_visibility = lambda: None
    fb._sync_dock_watch = lambda: None

    t0 = time.perf_counter()
    fb.show()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 250, f"showEvent blocked for {elapsed_ms:.1f}ms"
    assert fb._pending_update is None

    _pump(qapp, 60)
    assert isinstance(fb._update_dialog, UpdateDialog)
    assert fb._update_dialog.isVisible()
    assert QApplication.activeModalWidget() is None

    # 再次触发复用同一个实例
    first = fb._update_dialog
    fb._show_update_dialog(SimpleNamespace(tag_name="v1.5.0", body="更新说明", html_url="https://example.com"))
    assert fb._update_dialog is first

    first.close()
    fb.close()
    _pump(qapp, 30)


def test_main_thread_lock_contention_immunity(tmp_path, monkeypatch):
    """后台持有 I/O 锁期间，主线程清理/重置/读配置/退出必须在毫秒级返回且不复活旧会话。"""
    # 1. webvpn.clear_session() 不被后台慢 login() 阻塞，且旧 login() 返回后不得复活 twfid
    wv = webvpn("u", "p", "JBSWY3DPEHPK3PXP", twfid="old_twfid")
    entered = threading.Event()
    release = threading.Event()

    def _slow_login():
        with wv._lock:
            epoch = wv._flush_pending_reset_locked()
            entered.set()
            release.wait(timeout=1.5)
            with wv._state_lock:
                if wv._session_epoch != epoch:
                    wv.session.cookies.clear()
                    wv._session_reset_pending = False
                    return ""
                wv.twfid = "resurrected_twfid"
                return "resurrected_twfid"

    t = threading.Thread(target=_slow_login, daemon=True)
    t.start()
    assert entered.wait(timeout=1.0)
    t0 = time.perf_counter()
    wv.clear_session()
    dt_ms = (time.perf_counter() - t0) * 1000
    assert dt_ms < 100, f"webvpn.clear_session blocked {dt_ms:.1f}ms"
    assert wv.twfid == ""
    release.set()
    t.join(timeout=1.5)
    assert wv.twfid == ""

    # 2. PowerClient.reset_session() / close() 不被后台 fetch_overview() 阻塞
    pc = power_module.PowerClient()
    pc.session.cookies.set("SID", "secret")
    pc_entered = threading.Event()
    pc_release = threading.Event()

    def _slow_power():
        with pc._lock:
            ep = pc._flush_pending_reset_locked()
            try:
                pc_entered.set()
                pc_release.wait(timeout=1.5)
            finally:
                pc._finish_pending_state_locked(ep)

    tp = threading.Thread(target=_slow_power, daemon=True)
    tp.start()
    assert pc_entered.wait(timeout=1.0)
    t0 = time.perf_counter()
    pc.reset_session()
    pc.close()
    assert (time.perf_counter() - t0) * 1000 < 100
    pc_release.set()
    tp.join(timeout=1.5)
    assert len(pc.session.cookies) == 0

    # 3. WechatServiceClient.reset_session() / close() 不被后台请求阻塞
    sc = service_module.WechatServiceClient()
    sc.session.cookies.set("ASP", "secret")
    sc_entered = threading.Event()
    sc_release = threading.Event()

    def _slow_service():
        with sc._request_guard():
            sc_entered.set()
            sc_release.wait(timeout=1.5)

    ts = threading.Thread(target=_slow_service, daemon=True)
    ts.start()
    assert sc_entered.wait(timeout=1.0)
    t0 = time.perf_counter()
    sc.reset_session()
    sc.close()
    assert (time.perf_counter() - t0) * 1000 < 100
    sc_release.set()
    ts.join(timeout=1.5)
    assert len(sc.session.cookies) == 0

    # 4. CfgParse：后台某文件慢 fsync 期间，主线程读其它文件及已缓存读取毫秒级完成
    CfgParse.clear_cache()
    f_main = tmp_path / "main.toml"
    f_other = tmp_path / "other.toml"
    f_main.write_text("[ui]\ntheme = 'light'\n", encoding="utf-8")
    f_other.write_text("[state]\ncount = 1\n", encoding="utf-8")
    c_main = CfgParse(str(f_main))
    c_other = CfgParse(str(f_other))

    fsync_entered = threading.Event()
    orig_fsync = os.fsync

    def _slow_fsync(fd):
        fsync_entered.set()
        time.sleep(0.35)
        return orig_fsync(fd)

    monkeypatch.setattr(os, "fsync", _slow_fsync)
    tw = threading.Thread(target=lambda: c_other.write("state", "count", 2, reload_first=False, fsync=True), daemon=True)
    tw.start()
    assert fsync_entered.wait(timeout=1.0)

    t0 = time.perf_counter()
    for _ in range(100):
        assert c_main.get("ui", "theme") == "light"
        assert c_other.get("state", "count") in (1, 2)
    assert (time.perf_counter() - t0) * 1000 < 100
    tw.join(timeout=2.0)
    assert c_other.get("state", "count") == 2

    # 5. WebVPN代理 _cleanup(fast=True) 不被后台持有的 _http_lock / _traffic_lock 阻塞
    plg = _make_fake_proxy_plugin()
    http_entered = threading.Event()
    http_release = threading.Event()

    def _hold_http():
        with plg._get_http_lock():
            http_entered.set()
            http_release.wait(timeout=1.5)

    def _hold_traffic():
        with plg._traffic_lock:
            http_release.wait(timeout=1.5)

    th1 = threading.Thread(target=_hold_http, daemon=True)
    th2 = threading.Thread(target=_hold_traffic, daemon=True)
    th1.start()
    th2.start()
    try:
        assert http_entered.wait(timeout=1.0)
        t0 = time.perf_counter()
        plg._cleanup(fast=True)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 200, f"_cleanup(fast=True) blocked {elapsed_ms:.1f}ms"
    finally:
        http_release.set()
        th1.join(timeout=1.5)
        th2.join(timeout=1.5)


def test_multi_window_stress_theme_resize_polling_and_bg_burst(qapp, tmp_path, monkeypatch):
    """高频切换主题（验证 TOTP 卡片不报 update_code 错 + 设置窗去重）、缩放重绘、刷新防重入与 run_bg 突发压测。"""
    monkeypatch.setattr(oa_module, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(mail_module, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(service_module, "run_bg", lambda *a, **kw: None)
    monkeypatch.setattr(power_module, "run_bg", lambda *a, **kw: None)

    orig_theme_mode = get_current_theme_mode()
    orig_scheme_id = get_current_color_scheme_id()

    fake_host = _make_fake_host()
    settings_win = sw_mod.SettingsWindow(version="v1.4.9", pm=fake_host.pm, host=fake_host)
    settings_win.show()

    assistant = _make_fake_assistant()
    assistant.show_panel("oa")
    assistant_win = assistant._panel_win
    assistant.open_notice_detail(20001, parent=assistant_win, meta={"title": "压测通知"})
    assistant.show_compose(to="b@stu.edu.cn", subject="压测", body="压测正文", parent=assistant_win)

    totp_plg = _make_fake_totp_plugin(tmp_path)
    totp_plg.on_setting()
    totp_dlg = totp_plg._dialog
    assert len(totp_dlg._cards) == 6

    try:
        # 1. 高频主题与配色切换 10 次（无 AttributeError / RuntimeError，且心跳定时器持续响应）
        ticks = []
        hb = QTimer()
        hb.setInterval(20)
        hb.timeout.connect(lambda: ticks.append(time.monotonic()))
        hb.start()

        for i in range(10):
            mode = "dark" if i % 2 == 0 else "light"
            scheme = "ocean" if i % 2 == 0 else "rose"
            apply_app_theme(theme_mode=mode, color_scheme=scheme)
            _pump(qapp, 25)

        # SettingsWindow 对相同主题签名应直接去重跳过
        sig_before = settings_win._applied_theme_sig
        assert sig_before is not None
        with patch.object(settings_win, "setStyleSheet", wraps=settings_win.setStyleSheet) as ss_spy:
            cur_t = Theme.DARK if sig_before[1] else Theme.LIGHT
            settings_win.applyCustomStyleForTheme(cur_t)
            assert ss_spy.call_count == 0

        # 2. 高频缩放/最大化/还原/重绘压测（多个大窗同时开启）
        for i in range(10):
            dw = 980 + (i % 4) * 80
            dh = 600 + (i % 4) * 40
            assistant_win.resize(dw, dh)
            totp_dlg.resize(620 + (i % 3) * 60, 460 + (i % 3) * 50)
            assistant_win.repaint()
            totp_dlg.repaint()
            _pump(qapp, 25)

        assistant_win.toggle_maximize()
        _pump(qapp, 25)
        assistant_win.toggle_maximize()
        _pump(qapp, 25)

        hb.stop()
        assert len(ticks) >= 5, f"Event-loop heartbeat starved: only {len(ticks)} ticks"
        max_gap_ms = max((b - a) * 1000.0 for a, b in zip(ticks, ticks[1:]))
        assert max_gap_ms < 1500.0, f"Detected UI event-loop stall: max gap {max_gap_ms:.1f}ms"

        # 3. WebVPNProxyDialog 与 WebVPNProxyGuideWidget 2s 轮询并发防重入
        proxy_plg = _make_fake_proxy_plugin()
        in_flight_calls = []

        def _fake_run_bg(fn, name, cb=None, log_level=None):
            in_flight_calls.append((name, cb))

        monkeypatch.setattr(proxy_mod, "_run_bg", _fake_run_bg)
        proxy_dlg = proxy_mod.WebVPNProxyDialog(proxy_plg, parent=None)
        proxy_dlg._timer.stop()
        proxy_dlg.show()
        guide_w = proxy_mod.WebVPNProxyGuideWidget(proxy_plg, {})
        guide_w._timer.stop()

        # __init__ 已触发 1 次刷新且仍在飞行中，再连发 25 次不得新增并发线程
        for _ in range(25):
            proxy_dlg._refresh_async()
            guide_w.refresh_async()

        dlg_calls = [c for c in in_flight_calls if c[0] == "WebVPN代理状态刷新"]
        guide_calls = [c for c in in_flight_calls if c[0] == "引导页WebVPN代理状态刷新"]
        assert len(dlg_calls) == 1, f"WebVPNProxyDialog spawned {len(dlg_calls)} concurrent refreshes!"
        assert len(guide_calls) == 1, f"WebVPNProxyGuideWidget spawned {len(guide_calls)} concurrent refreshes!"

        # 回调完成后允许再次刷新
        dlg_calls[0][1](None)
        guide_calls[0][1](None)
        proxy_dlg._refresh_async()
        guide_w.refresh_async()
        assert len([c for c in in_flight_calls if c[0] == "WebVPN代理状态刷新"]) == 2
        assert len([c for c in in_flight_calls if c[0] == "引导页WebVPN代理状态刷新"]) == 2

        proxy_dlg.close()
        guide_w.cleanup()
        assistant._close_open_windows()
        totp_plg.on_disable()
        _pump(qapp, 30)

        # 4. 多窗口高频打开/关闭/重开 3 轮，验证无 RuntimeError 且引用干净释放
        for cycle in range(3):
            assistant.show_panel("oa")
            p_win = assistant._panel_win
            assistant.open_notice_detail(20100 + cycle, parent=p_win, meta={"title": f"循环{cycle}"})
            assistant.show_compose(to="c@stu.edu.cn", subject=f"循环{cycle}", body="ok", parent=p_win)
            proxy_plg.on_setting()
            totp_plg.on_setting()
            _pump(qapp, 30)

            assert assistant._panel_win is not None
            assert proxy_plg._dialog is not None
            assert totp_plg._dialog is not None
            assert len(assistant._detail_dlgs) == 1
            assert len(assistant._compose_dlgs) == 1

            assistant._close_open_windows()
            proxy_plg._dialog.close()
            totp_plg.on_disable()
            _pump(qapp, 30)

            assert assistant._panel_win is None
            assert proxy_plg._dialog is None
            assert totp_plg._dialog is None
            assert assistant._detail_dlgs == {}
            assert assistant._compose_dlgs == []
    finally:
        settings_win.close()
        _pump(qapp, 40)
        apply_app_theme(theme_mode=orig_theme_mode, color_scheme=orig_scheme_id)

    # 4. 50 并发 run_bg 突发任务 + wait_bg_tasks 在慢任务仍运行时不崩溃不丢引用
    main_tid = threading.get_ident()
    results = []
    callback_tids = set()
    slow_release = threading.Event()

    def _fast(i):
        return ("ok", i)

    def _fail():
        raise ValueError("boom")

    def _on_res(r):
        callback_tids.add(threading.get_ident())
        results.append(r)

    for i in range(40):
        run_bg(lambda idx=i: _fast(idx), "burst_ok", _on_res, log_level=None)
    for _ in range(9):
        run_bg(_fail, "burst_err", _on_res, log_level=None)

    _pump(qapp, 600)
    deadline = time.monotonic() + 3.0
    while len(results) < 49 and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)

    assert len(results) == 49
    assert callback_tids == {main_tid}

    # 慢任务未退出时调用 wait_bg_tasks(100) 应及时返回且保留引用不崩进程
    run_bg(lambda: slow_release.wait(timeout=1.5), "slow_hold", log_level=None)
    _pump(qapp, 20)
    t0 = time.perf_counter()
    wait_bg_tasks(timeout_ms=100)
    assert (time.perf_counter() - t0) * 1000 < 500
    with _BG_LOCK:
        assert len(_ACTIVE_BG_TASKS) == 0
    slow_release.set()
    _pump(qapp, 100)


def test_webvpn_trust_clash_override_dispatches_host_ui_to_main_thread(qapp, tmp_path, monkeypatch):
    """非主线程调用 set_trust_clash_override 时，宿主 refresh_network_display 必须在 Qt 主线程执行，且并发写不损坏配置。"""
    import tomlkit
    from PySide6.QtCore import QThread

    temp_cfg = tmp_path / "proxy_config.toml"
    monkeypatch.setattr(proxy_mod, "PLUGIN_CFG", temp_cfg)

    refresh_threads = []

    class _FakeParent:
        def refresh_network_display(self):
            refresh_threads.append(QThread.currentThread())

    plg = proxy_mod.Plugin()
    plg.api = SimpleNamespace(parent=_FakeParent(), pm=None, logger=MagicMock())
    plg._ensure_env_switch_attrs()

    errors = []

    def _worker(idx: int):
        try:
            plg.set_trust_clash_override(idx % 2 == 0)
            plg.set_poll_log_enabled(idx % 2 == 1)
        except Exception as e:
            errors.append(e)

    try:
        threads = [threading.Thread(target=_worker, args=(i,), daemon=True) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        assert not errors

        deadline = time.monotonic() + 2.0
        while len(refresh_threads) < 6 and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)

        assert len(refresh_threads) == 6
        assert all(th is qapp.thread() for th in refresh_threads)
        parsed = tomlkit.loads(temp_cfg.read_text(encoding="utf-8"))
        assert "trust_clash_override" in parsed["proxy"]
        assert "enable_poll_log" in parsed["proxy"]
    finally:
        relay = getattr(plg, "_host_notify_relay", None)
        if relay is not None:
            relay.deleteLater()
            plg._host_notify_relay = None
        _pump(qapp, 20)


def test_traffic_monitor_slow_nic_reader_does_not_block_main_thread_controls():
    """后台 sample_once() 阻塞在慢 NIC 读取上时，主线程控制方法仍应毫秒级返回。"""
    from src.traffic_monitor import NicRow, SystemTrafficSampler, TrafficMonitor

    entered = threading.Event()
    release = threading.Event()

    def _slow_reader():
        entered.set()
        release.wait(timeout=2.0)
        return [NicRow(luid=1, alias="WLAN", description="Wi-Fi", in_octets=100, out_octets=200)]

    sampler = SystemTrafficSampler(reader=_slow_reader)
    mon = TrafficMonitor(interval_sec=1.0)
    mon._sys_sampler = sampler
    mon.set_enabled(True)

    t = threading.Thread(target=mon.sample_once, daemon=True)
    t.start()
    assert entered.wait(timeout=1.0)

    t0 = time.perf_counter()
    mon.set_enabled(False)
    mon.reset_session()
    _ = mon.get_last_snapshot()
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 100, f"TrafficMonitor controls blocked {elapsed_ms:.1f}ms"

    release.set()
    t.join(timeout=2.0)


def test_wifi_and_webvpn_close_nonblocking_under_held_lock():
    """后台持有 _lock 期间，主线程 wifi.close() / webvpn.close() 必须非阻塞返回并在解锁后延迟关闭 session。"""
    from src.touda import wifi as WifiClient

    for client in (
        WifiClient("u", "p"),
        webvpn("u", "p", "JBSWY3DPEHPK3PXP", twfid="t"),
    ):
        closed = []
        orig_close = client.session.close

        def _spy_close(oc=orig_close, arr=closed):
            arr.append(True)
            oc()

        client.session.close = _spy_close
        entered = threading.Event()
        release = threading.Event()

        def _hold(c=client, en=entered, rel=release):
            with c._session_op():
                en.set()
                rel.wait(timeout=1.5)

        t = threading.Thread(target=_hold, daemon=True)
        t.start()
        assert entered.wait(timeout=1.0)

        t0 = time.perf_counter()
        client.close()
        dt_ms = (time.perf_counter() - t0) * 1000
        assert dt_ms < 50, f"{type(client).__name__}.close blocked {dt_ms:.1f}ms"
        assert closed == []

        release.set()
        t.join(timeout=1.5)
        assert closed == [True]


def test_switch_ip_large_subnet_o1_slicing():
    """对 /8 超大网段执行 select_subnet_scan_ips 应在毫秒级 O(1) 返回包含当前 IP 的 254 个地址。"""
    import ipaddress

    net8 = ipaddress.IPv4Network("10.0.0.0/8", strict=False)
    t0 = time.perf_counter()
    ips = ip_mod.select_subnet_scan_ips(net8, "10.20.30.40", max_scan=254)
    dt_ms = (time.perf_counter() - t0) * 1000
    assert dt_ms < 100, f"select_subnet_scan_ips took {dt_ms:.1f}ms"
    assert len(ips) == 254
    assert "10.20.30.40" in ips
    assert ip_mod.select_subnet_scan_ips(ipaddress.IPv4Network("10.0.0.1/32")) == []


def test_totp_vault_batch_import_saves_once(tmp_path):
    """批量导入 20 条 TOTP 时应只执行 1 次 vault.save() 原子落盘。"""
    import pyotp

    vault = totp_mod.TotpVault(tmp_path / "vault.json")
    save_calls = []
    orig_save = vault.save

    def _spy_save():
        save_calls.append(True)
        orig_save()

    vault.save = _spy_save
    items = [{"name": f"Acct {i}", "secret": pyotp.random_base32()} for i in range(20)]
    added = vault.import_plain_entries(items)
    assert added == 20
    assert len(save_calls) == 1


def test_rich_html_browser_caches_scaled_images_across_relayouts(qapp):
    """同一视口宽度下连续触发 _do_relayout()，已应用的图片不得重复解码/缩放。"""
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QColor, QImage
    from plugin_sdk import RichHtmlBrowser

    img = QImage(32, 32, QImage.Format_ARGB32)
    img.fill(QColor("#336699"))
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    png_bytes = bytes(buf.data())

    browser = RichHtmlBrowser()
    browser.resize(420, 300)
    browser.show()
    qapp.processEvents()
    calls = []
    orig_scale = browser._to_scaled_image

    def _spy_scale(data, key=""):
        calls.append(key)
        return orig_scale(data, key=key)

    browser._to_scaled_image = _spy_scale
    browser._put_res("https://example.com/a.png", png_bytes)
    browser._do_relayout()
    assert len(calls) == 1
    assert "https://example.com/a.png" in browser._decoded_res
    browser._do_relayout()
    assert len(calls) == 1
    browser.release_resources()
    browser.close()
    qapp.processEvents()


def test_notify_hub_off_thread_dispatches_to_main_thread(qapp, monkeypatch):
    """工作线程调用 NotifyHub.notify() 时必须排队回 Qt 主线程执行弹窗创建。"""
    from PySide6.QtCore import QThread
    from plugin_sdk import get_notifier

    hub = get_notifier()
    seen_threads = []
    monkeypatch.setattr(
        hub,
        "_notify_on_main",
        lambda title, body, on_click=None, msecs=10000: seen_threads.append(
            (QThread.currentThread(), title, body)
        ),
    )

    t = threading.Thread(target=lambda: hub.notify("hi", "body"), daemon=True)
    t.start()
    t.join(timeout=2.0)

    deadline = time.monotonic() + 2.0
    while not seen_threads and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)

    assert len(seen_threads) == 1
    assert seen_threads[0][0] is qapp.thread()
    assert seen_threads[0][1:] == ("hi", "body")


def test_service_page_channel_generation_drops_stale_response_and_clears_busy(qapp, monkeypatch):
    """同一 channel 并发发起两次请求时，旧请求后返回必须被丢弃且 _busy_count 正确归零。"""
    import stu_assistant_core.service_module as svc_mod

    page = svc_mod.ServicePageWidget.__new__(svc_mod.ServicePageWidget)
    page._disposed = False
    page._account_gen = 0
    page._busy_count = 0
    page._req_gens = {}
    busy_events = []
    page._set_busy = lambda delta: (
        setattr(page, "_busy_count", max(0, page._busy_count + delta)),
        busy_events.append(delta),
    )

    callbacks = []
    monkeypatch.setattr(
        svc_mod,
        "run_bg",
        lambda fn, label, cb, **kw: callbacks.append(cb),
    )

    results = []
    page._run_task("first", lambda: "old", lambda r: results.append(r), channel="smartcard_tx")
    page._run_task("second", lambda: "new", lambda r: results.append(r), channel="smartcard_tx")
    assert page._busy_count == 2
    assert len(callbacks) == 2

    # 新请求先完成，旧请求后完成
    callbacks[1]("new")
    callbacks[0]("old")
    assert results == ["new"]
    assert page._busy_count == 0
    assert busy_events == [1, 1, -1, -1]


def test_update_checker_race_uses_daemon_threads(monkeypatch):
    """update_checker 的竞速源与 CHANGELOG 拉取必须使用 daemon 线程，避免退出时挂起。"""
    import src.update_checker as uc

    observed_daemon = []

    def _source_ok(ver):
        observed_daemon.append(threading.current_thread().daemon)
        return ("v9.9.9", "https://example.com", "notes", "2026-01-01")

    def _source_slow(ver):
        observed_daemon.append(threading.current_thread().daemon)
        time.sleep(0.05)
        raise RuntimeError("slow fail")

    name, res = uc._race_sources(
        [("github_atom", _source_ok), ("gh_mirror", _source_slow)],
        "v1.0.0",
    )
    assert name == "github_atom"
    assert res[0] == "v9.9.9"
    assert observed_daemon and all(observed_daemon)

    ch_daemon = []

    class _FakeResp:
        status_code = 200
        text = "## v9.9.9\n- ok\n"
        encoding = "utf-8"

        @property
        def content(self):
            return self.text.encode("utf-8")

    def _fake_get(url, timeout=4.0, **kw):
        ch_daemon.append(threading.current_thread().daemon)
        return _FakeResp()

    monkeypatch.setattr(uc, "_http_get", _fake_get)
    sec = uc._fetch_changelog_for_ref("v9.9.9", "v9.9.9", timeout=1.0)
    assert "ok" in sec
    assert ch_daemon and all(ch_daemon)


def test_single_instance_wake_burst_and_modal_safety(qapp):
    """连续 20 次跨线程/跨事件唤醒冲击主窗口（含隐藏态与模态弹窗态），验证无卡死、合并投递且不抢模态焦点。"""
    old_cwd = os.getcwd()
    try:
        spec = importlib.util.spec_from_file_location("touda_app_main", str(REPO_ROOT / "main.py"))
        assert spec and spec.loader
        app_main = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app_main)
    finally:
        os.chdir(old_cwd)

    pid = os.getpid()
    ev_name = f"Local\\ToudaWiFiFloat_StressWake_{pid}"
    pipe_name = f"ToudaWiFiFloat_StressPipe_{pid}"

    win = MagicMock()
    win.isHidden.return_value = False
    win.testAttribute.return_value = False
    win.reveal_calls = 0

    def _reveal():
        win.reveal_calls += 1

    win.reveal_and_raise.side_effect = _reveal
    win.activateWindow = MagicMock()

    relay = app_main._create_wake_relay(win, qapp)
    srv = app_main._SingleInstanceWakeServer(
        on_wake=relay.wake_requested.emit,
        event_name=ev_name,
        pipe_name=pipe_name,
    )
    assert srv.start() is True

    last_tick = [time.perf_counter()]
    max_gap_ms = [0.0]

    def _hb():
        now = time.perf_counter()
        gap = (now - last_tick[0]) * 1000.0
        if gap > max_gap_ms[0]:
            max_gap_ms[0] = gap
        last_tick[0] = now

    hb = QTimer()
    hb.setInterval(15)
    hb.timeout.connect(_hb)
    hb.start()

    try:
        # 1. 正常/突发 20 次唤醒信号：必须保持心跳流畅、合并执行且绝不对 FloatBall 调用 activateWindow
        def _burst():
            for _ in range(20):
                app_main._notify_existing_instance(server_name=pipe_name, event_name=ev_name)
                time.sleep(0.002)

        t = threading.Thread(target=_burst, daemon=True)
        t.start()
        t.join(timeout=3.0)
        _pump(qapp, 120)

        assert win.reveal_calls >= 1
        assert win.reveal_calls < 20, f"expected wake coalescing, got {win.reveal_calls}"
        win.activateWindow.assert_not_called()
        assert max_gap_ms[0] < 200.0, f"event loop stalled: max_gap={max_gap_ms[0]:.1f}ms"

        # 2. 活动模态弹窗期间收到唤醒：仅唤醒模态窗口，不得对宿主悬浮球调用 reveal_and_raise/activateWindow
        win.reveal_calls = 0
        win.isHidden.return_value = True
        win.setHidden.reset_mock()
        modal = FramelessDialog(parent=None)
        modal.setWindowTitle("模态焦点保护")

        def _wake_during_modal():
            time.sleep(0.03)
            app_main._notify_existing_instance(server_name=pipe_name, event_name=ev_name)

        t_m = threading.Thread(target=_wake_during_modal, daemon=True)
        t_m.start()
        QTimer.singleShot(200, modal.accept)
        modal.exec()
        t_m.join(timeout=2.0)
        _pump(qapp, 40)

        assert win.reveal_calls == 0
        win.setHidden.assert_called_with(False)
        win.activateWindow.assert_not_called()
        if shiboken6.isValid(modal):
            modal.close()
    finally:
        hb.stop()
        relay.shutdown()
        t0 = time.perf_counter()
        srv.stop(timeout=0.3)
        stop_ms = (time.perf_counter() - t0) * 1000.0
        relay.deleteLater()
        _pump(qapp, 20)
        assert stop_ms < 250.0, f"wake server stop too slow: {stop_ms:.1f}ms"


# =========================================================================
# 弱网 / 无网防卡顿回归测试（P0 ~ P2）
# =========================================================================

def test_mystu_resolve_web_url_never_calls_webvpn_login_or_mutates_cookies():
    """MystuClient.resolve_web_url 必须纯本地计算，绝不调用 webvpn.login() 或写 session.cookies。"""
    from src.touda import get_vpn_url
    from stu_assistant_core import mystu_client

    fake_webvpn = MagicMock()
    fake_webvpn.twfid = ""
    fake_webvpn.name = "u"
    fake_webvpn.password = "p"
    fake_webvpn.key = "k"

    fake_api = SimpleNamespace(
        webvpn=fake_webvpn,
        get_network_env=lambda: {"in_proxy_mode": False, "on_campus": True},
        get_proxy_status=lambda: None,
    )
    cli = mystu_client.MystuClient(api=fake_api)
    try:
        cli._use_webvpn = True
        cookie_spy = MagicMock()
        cli.session.cookies.set = cookie_spy
        target = "https://my.stu.edu.cn/courses/campus/mod/assign/view.php?id=123"

        t0 = time.perf_counter()
        resolved = cli.resolve_web_url(target)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert dt_ms < 50.0, f"resolve_web_url took {dt_ms:.1f}ms"
        assert resolved == get_vpn_url(target)
        fake_webvpn.login.assert_not_called()
        cookie_spy.assert_not_called()

        # 代理模式且代理已生效时返回原 URL
        fake_api.get_network_env = lambda: {"in_proxy_mode": True, "on_campus": False}
        fake_api.get_proxy_status = lambda: SimpleNamespace(is_effective=True)
        assert cli.resolve_web_url(target) == target

        # 校外无有效代理时直接走纯字符串 WebVPN URL
        cli._use_webvpn = False
        fake_api.get_network_env = lambda: {"in_proxy_mode": False, "on_campus": False}
        fake_api.get_proxy_status = lambda: None
        assert cli.resolve_web_url(target) == get_vpn_url(target)
        fake_webvpn.login.assert_not_called()
    finally:
        cli.close()


def test_mystu_batch_fetch_circuit_breaks_on_consecutive_network_errors(monkeypatch):
    """连续 2 次网络异常时，MYSTU 作业与课件批量拉取必须立即熔断早停并附带提示。"""
    import requests
    from stu_assistant_core import mystu_client

    courses = [
        {"course_id": str(i), "moodle_id": str(i), "name": f"课程{i}", "term_key": "2026-1"}
        for i in range(1, 7)
    ]
    fake_cat = {
        "terms": [{"key": "2026-1", "label": "2026秋"}],
        "current_term": "2026-1",
        "courses": courses,
        "warnings": [],
    }
    cli = mystu_client.MystuClient()
    try:
        monkeypatch.setattr(cli, "_fetch_catalog_locked", lambda u, p: fake_cat)
        moodle_calls = []

        def _fail_moodle(url, u, p, **kw):
            moodle_calls.append(url)
            raise requests.ConnectionError("network unreachable")

        monkeypatch.setattr(cli, "_get_moodle_html_locked", _fail_moodle)
        res_a = cli._fetch_term_assignments_and_grades_locked("u", "p", "2026-1")
        assert len(moodle_calls) == 2
        assert any("提前中止" in w for w in res_a["warnings"])

        moodle_calls.clear()
        v3_spy = MagicMock()
        monkeypatch.setattr(cli, "_get_v3_json_locked", v3_spy)
        res_f = cli.fetch_term_files("u", "p", "2026-1", include_posts=True)
        assert len(moodle_calls) == 2
        v3_spy.assert_not_called()
        assert any("提前中止" in w for w in res_f["warnings"])
    finally:
        cli.close()


def test_mystu_download_cancel_skips_webvpn_fallback_and_aborts_socket(tmp_path, monkeypatch):
    """取消下载时 _req 不得回退 WebVPN，abort_active_download 能立即打断阻塞流并清理 .part 文件。"""
    import requests
    from stu_assistant_core import mystu_client

    cli = mystu_client.MystuClient()
    try:
        # 1. 请求失败时若 cancel_event 已置位，不得回退 _to_webvpn_url
        ev1 = threading.Event()
        vpn_spy = MagicMock(return_value="http://vpn")
        monkeypatch.setattr(cli, "_to_webvpn_url", vpn_spy)

        def _fail_and_cancel(method, url, **kw):
            ev1.set()
            raise requests.ConnectionError("dropped")

        monkeypatch.setattr(cli.session, "request", _fail_and_cancel)
        with pytest.raises(mystu_client._MystuDownloadCancelled):
            cli._req("GET", "https://my.stu.edu.cn/test", cancel_event=ev1)
        vpn_spy.assert_not_called()

        # 2. 流式读取阻塞时调用 abort_active_download 立即返回 cancelled 并清理 .part
        ev2 = threading.Event()
        entered = threading.Event()
        unblock = threading.Event()

        class _FakeSock:
            def shutdown(self, _how):
                unblock.set()

            def close(self):
                unblock.set()

        class _BlockingResp:
            status_code = 200
            url = "https://my.stu.edu.cn/file.pdf"
            headers = {"Content-Type": "application/pdf", "Content-Length": "100"}
            raw = SimpleNamespace(_connection=SimpleNamespace(sock=_FakeSock()))

            def iter_content(self, chunk_size=65536):
                yield b"abc"
                entered.set()
                unblock.wait(timeout=2.0)
                raise OSError("socket aborted")

            def close(self):
                unblock.set()

        cli._logged_user = "u"
        cli._moodle_inited = True
        monkeypatch.setattr(cli.session, "request", lambda *a, **kw: _BlockingResp())
        dest = tmp_path / "lec.pdf"
        out = {}

        def _run_dl():
            out["res"] = cli.download_file("u", "p", "https://my.stu.edu.cn/file.pdf", dest, cancel_event=ev2)

        t = threading.Thread(target=_run_dl, daemon=True)
        t.start()
        assert entered.wait(timeout=1.5)
        t0 = time.perf_counter()
        ev2.set()
        cli.abort_active_download()
        t.join(timeout=1.5)
        assert not t.is_alive()
        assert (time.perf_counter() - t0) < 1.0
        assert out["res"]["status"] == "cancelled"
        assert not dest.exists()
        assert not Path(str(dest) + ".part").exists()
    finally:
        cli.close()


def test_clients_normalize_single_timeout_to_connect_read_tuple(monkeypatch):
    """核心客户端与更新检查器应将单值 timeout 规范化为 (connect_timeout, read_timeout) 元组。"""
    import src.update_checker as uc
    from stu_assistant_core import jw_client, mystu_client

    for cls, single_val in (
        (mystu_client.MystuClient, 20.0),
        (jw_client.JwClient, 15.0),
        (power_module.PowerClient, 12.0),
        (service_module.WechatServiceClient, 12.0),
    ):
        cli = cls()
        try:
            seen = []

            def _fake_req(method, url, **kw):
                seen.append(kw.get("timeout"))
                return MagicMock(status_code=200, text="ok")

            monkeypatch.setattr(cli.session, "request", _fake_req)
            cli._req("GET", "https://example.com", timeout=single_val)
            cli._req("GET", "https://example.com", timeout=(2.0, 9.0))
            assert seen == [(5.0, single_val), (2.0, 9.0)], f"{cls.__name__}: {seen}"
        finally:
            cli.close()

    uc_seen = []

    def _fake_uc_get(url, **kw):
        uc_seen.append(kw.get("timeout"))
        return MagicMock(status_code=200)

    monkeypatch.setattr(uc.requests, "get", _fake_uc_get)
    uc._http_get("https://example.com", timeout=6.0)
    uc._http_get("https://example.com", timeout=(1.5, 4.0))
    assert uc_seen == [(3.5, 6.0), (1.5, 4.0)]


def test_oa_fetch_image_cooldown_and_recovery(monkeypatch):
    """OA 图片拉取应在全路由失败后短时冷却、成功后立即恢复，且外链 404 不触发冷却。"""
    import requests

    cli = oa_module.OAClient()
    try:
        # 1. OA 内链失败 -> 触发冷却 -> 冷却内直接返回 b"" -> _remember_route 恢复
        oa_calls = []
        should_fail = [True]

        def _fake_direct(url, trust_env, timeout):
            oa_calls.append(("direct", url, timeout))
            if should_fail[0]:
                raise requests.ConnectionError("down")
            return b"PNGDATA"

        def _fake_webvpn(url, timeout):
            oa_calls.append(("webvpn", url, timeout))
            raise requests.ConnectionError("vpn down")

        monkeypatch.setattr(cli, "_get_direct", _fake_direct)
        monkeypatch.setattr(cli, "_get_webvpn", _fake_webvpn)
        img_url = oa_module.OA_DETAIL_FMT.format(1)
        assert cli.fetch_image(img_url) == b""
        assert len(oa_calls) >= 2
        prev_cnt = len(oa_calls)
        assert cli.fetch_image(img_url) == b""
        assert len(oa_calls) == prev_cnt

        should_fail[0] = False
        cli._remember_route("direct")
        assert cli.fetch_image(img_url) == b"PNGDATA"
        assert len(oa_calls) > prev_cnt

        # 2. 外链 404 不触发冷却；连续 2 次 RequestException 触发冷却
        ext_calls = []
        mode_resp = ["404"]

        class _FakeExtSess:
            def get(self, url, timeout=None):
                ext_calls.append(timeout)
                if mode_resp[0] == "404":
                    return MagicMock(status_code=404, content=b"")
                raise requests.ConnectionError("ext down")

            def close(self):
                pass

        from contextlib import contextmanager

        @contextmanager
        def _borrow(_mode):
            yield _FakeExtSess()

        monkeypatch.setattr(cli, "_borrow_session", _borrow)
        assert cli.fetch_image("https://cdn.example.com/miss.png") == b""
        assert cli._ext_img_consec_fails == 0
        assert cli._ext_img_fail_until == 0.0

        mode_resp[0] = "err"
        assert cli.fetch_image("https://cdn.example.com/a.png") == b""
        assert cli.fetch_image("https://cdn.example.com/b.png") == b""
        assert cli._ext_img_fail_until > time.monotonic()
        err_cnt = len(ext_calls)
        assert cli.fetch_image("https://cdn.example.com/c.png") == b""
        assert len(ext_calls) == err_cnt
    finally:
        cli.close()


def test_mail_acquire_token_fails_fast_on_refresh_network_error(monkeypatch):
    """refresh_token 网络异常时必须直接抛 MailError、仅请求 1 次且不清空本地 refresh_token。"""
    import requests
    from contextlib import contextmanager

    mail_module._TOKEN_CACHE.clear()
    posts = []

    class _FakeMailSess:
        def post(self, url, data=None, timeout=None):
            posts.append((data.get("grant_type"), timeout))
            raise requests.ConnectionError("offline")

    @contextmanager
    def _borrow():
        yield _FakeMailSess()

    monkeypatch.setattr(mail_module, "_borrow_http_session", _borrow)
    monkeypatch.setattr(mail_module, "_get_cfg", lambda sec, key, default="": "saved_rt")
    inv_spy = MagicMock()
    monkeypatch.setattr(mail_module, "_invalidate_token", inv_spy)

    with pytest.raises(mail_module.MailError, match="无法连接身份服务器"):
        mail_module._acquire_token("graph", mail_module.SCOPE_GRAPH, "u@stu.edu.cn", "pwd")

    assert posts == [("refresh_token", (5, 15))]
    inv_spy.assert_not_called()


def test_service_page_dedup_prevents_duplicate_refresh_threads(qapp, monkeypatch):
    """ServicePageWidget 开启 dedup 的刷新按钮在途时不得重复派发 run_bg，完成后恢复可用。"""
    page = service_module.ServicePageWidget.__new__(service_module.ServicePageWidget)
    page._disposed = False
    page._account_gen = 0
    page._busy_count = 0
    page._req_gens = {}
    page._inflight_channels = set()
    page._current_acc = lambda: ("u", "p", "oid")
    page._service_client = lambda: MagicMock(fetch_smartcard_balance=lambda oid: {"balance": 10.0})
    page._get_login_cache = lambda: {"name": "u", "ok": True}
    page._set_login_cache = lambda n, ok: None
    page._notify_host = lambda: None
    page._set_busy = lambda delta: setattr(page, "_busy_count", max(0, page._busy_count + delta))
    page.lblBalanceTitle = MagicMock()
    page.lblBalanceVal = MagicMock()
    page.lblBalanceSub = MagicMock()
    page.btnRefreshBalance = QPushButton("刷新余额")

    callbacks = []
    monkeypatch.setattr(service_module, "run_bg", lambda fn, label, cb, **kw: callbacks.append(cb))

    page.refresh_smartcard_balance()
    page.refresh_smartcard_balance()
    assert len(callbacks) == 1
    assert not page.btnRefreshBalance.isEnabled()

    callbacks[0]({"balance": 12.5, "pending": 0.0, "holder": "test"})
    assert page.btnRefreshBalance.isEnabled()
    assert page._busy_count == 0

    page.refresh_smartcard_balance()
    assert len(callbacks) == 2


# =========================================================================
# TUN / 代理模式切换防卡死与防假死回归测试
# =========================================================================

def test_webvpn_control_proxy_not_blocked_by_slow_status_poll():
    """后台线程长时间持有 _http_lock（慢 /status 轮询）时，set_mode 与 update_settings 必须走独立 _ctrl_http_lock 立即完成。"""
    plg = _make_fake_proxy_plugin()
    plg._ctrl_http = MagicMock()
    plg._ctrl_http_lock = threading.RLock()
    plg._ctrl_http_close_pending = False
    plg._ctrl_http.post.return_value = MagicMock(status_code=200, json=lambda: {"ok": True})
    plg.fetch_status = lambda **kw: None

    locked = threading.Event()
    release = threading.Event()

    def _hold_poll_lock():
        with plg._http_lock:
            locked.set()
            release.wait(timeout=2.0)

    t = threading.Thread(target=_hold_poll_lock, daemon=True)
    t.start()
    assert locked.wait(timeout=1.0)
    try:
        t0 = time.perf_counter()
        ok_m, _ = plg.set_mode("all")
        ok_s, _ = plg.update_settings({"proxy_enabled": True})
        dt_ms = (time.perf_counter() - t0) * 1000.0
        assert ok_m is True
        assert ok_s is True
        assert dt_ms < 200.0, f"control request blocked by _http_lock: {dt_ms:.1f}ms"
    finally:
        release.set()
        t.join(timeout=1.0)


def test_webvpn_tun_elevation_cancel_and_busy_recovery(monkeypatch):
    """验证 UAC 取消回滚不误报成功、管理员上线正常返回，且 _quick_action_busy 到期自愈并忽略过期回调。"""
    plg = _make_fake_proxy_plugin()
    plg._ctrl_http = MagicMock()
    plg._ctrl_http_lock = threading.RLock()
    plg._ctrl_http_close_pending = False
    plg._quick_action_busy = False
    plg._quick_action_gen = 0
    plg._quick_action_deadline = 0.0
    plg._ctrl_http.post.return_value = MagicMock(
        status_code=200,
        json=lambda: {"ok": True, "elevating": True},
    )

    monkeypatch.setattr(proxy_mod.time, "sleep", lambda _s: None)

    # 1. UAC 取消：先短暂离线，再以 is_admin=False 恢复 -> 必须返回 (False, ...)
    seq_cancel = iter([
        None,
        {"is_admin": False, "config": {"tun_enabled": False}, "tun_status": {"running": False}},
    ])
    plg.fetch_status = lambda **kw: next(seq_cancel, None)
    ok_c, msg_c = plg.update_settings({"tun_enabled": True})
    assert ok_c is False
    assert "取消" in msg_c or "授权" in msg_c
    assert plg._elevating_tun is False

    # 2. 提权成功：is_admin=True 且 tun_status.running=True -> 返回 (True, ...)
    seq_ok = iter([
        None,
        {"is_admin": True, "config": {"tun_enabled": True}, "tun_status": {"running": False}},
        {"is_admin": True, "config": {"tun_enabled": True}, "tun_status": {"running": True}},
    ])
    plg.fetch_status = lambda **kw: next(seq_ok, None)
    ok_u, msg_u = plg.update_settings({"tun_enabled": True})
    assert ok_u is True
    assert "上线" in msg_u
    assert plg._elevating_tun is False

    # 3. _quick_action_busy 超过 deadline 后应自动放行新操作，且旧回调不得清除新操作 busy
    callbacks = []
    monkeypatch.setattr(proxy_mod, "_run_bg", lambda fn, label, cb, **kw: callbacks.append(cb))
    plg.set_mode = MagicMock(return_value=(True, "ok"))

    plg._quick_action_busy = True
    plg._quick_action_gen = 1
    plg._quick_action_deadline = time.monotonic() - 1.0

    assert plg.control_proxy("set_mode", "campus") is True
    assert plg._quick_action_busy is True
    assert plg._quick_action_gen == 2
    assert len(callbacks) == 1

    # 模拟一个过期回调不介入新状态（新回调完成时正确释放 busy）
    callbacks[0]((True, "ok"))
    assert plg._quick_action_busy is False
    assert plg._quick_action_deadline == 0.0


def test_webvpn_tun_confirm_skips_when_daemon_admin_and_hides_popover(qapp, monkeypatch):
    """内核已提权时跳过 show_confirm；未提权时先隐藏 TrafficPopover；模态框打开时 FloatBall._is_menu_open 为 True。"""
    from src.win_float_ball import FloatBall

    plg = _make_fake_proxy_plugin()
    plg._quick_action_busy = False
    plg._quick_action_gen = 0
    plg._quick_action_deadline = 0.0
    plg.is_admin = MagicMock(return_value=False)
    plg.update_settings = MagicMock(return_value=(True, "ok"))
    monkeypatch.setattr(proxy_mod, "_run_bg", lambda fn, label, cb, **kw: None)

    events = []
    plg.api.parent = SimpleNamespace(_hide_traffic_popover=lambda: events.append("hide"))
    monkeypatch.setattr(
        proxy_mod.FramelessDialog,
        "show_confirm",
        staticmethod(lambda *a, **k: (events.append("confirm") or False)),
    )

    # 内核已提权：不应隐藏浮卡也不应弹确认框
    plg._cached_status = {"is_admin": True}
    assert plg.is_daemon_admin() is True
    assert plg.control_proxy("set_tun_enabled", True) is True
    assert events == []

    # 内核未提权：必须先 hide_traffic_popover 再 show_confirm
    plg._quick_action_busy = False
    plg._cached_status = {"is_admin": False}
    assert plg.is_daemon_admin() is False
    assert plg.control_proxy("set_tun_enabled", True) is False
    assert events == ["hide", "confirm"]

    # 模态弹窗活动期间 FloatBall._is_menu_open() 必须返回 True
    fb = FloatBall.__new__(FloatBall)
    fb._cached_menu = None
    assert fb._is_menu_open() is False
    modal = FramelessDialog(parent=None)
    results = []
    QTimer.singleShot(30, lambda: (results.append(fb._is_menu_open()), modal.accept()))
    modal.exec()
    assert results == [True]


def test_sso_cas_client_main_thread_never_blocks_during_slow_login(monkeypatch):
    """SSOCasClient.login() 慢请求在途时，主线程读取状态/clear/set_host/close 均须毫秒级返回且过期登录不得覆盖已清空状态。"""
    sso_mod = _load_plugin_mod("stress_webvpn_sso_sync_mod", "WebVPN代理/sso_sync/main.py")
    cli = sso_mod.SSOCasClient("sso.stu.edu.cn")
    entered = threading.Event()
    unblock = threading.Event()

    def _slow_get(url, **kw):
        entered.set()
        unblock.wait(timeout=2.0)
        return MagicMock(
            status_code=200,
            url=url,
            content=b'<html><body><form id="fm1" action="/login"><input name="lt" value="1"/></form></body></html>',
            text='<html><body><form id="fm1" action="/login"><input name="lt" value="1"/></form></body></html>',
        )

    def _slow_post(url, **kw):
        resp = MagicMock(
            status_code=200,
            url=url,
            content=b"<html><body>ok</body></html>",
            text="<html><body>ok</body></html>",
            history=[],
        )
        cli.session.cookies.set("TGC", "TGT-stale-token", domain="sso.stu.edu.cn", path="/")
        return resp

    monkeypatch.setattr(cli.session, "get", _slow_get)
    monkeypatch.setattr(cli.session, "post", _slow_post)
    login_out = {}

    def _do_login():
        login_out["res"] = cli.login("user", "pwd", on_campus=True)

    t = threading.Thread(target=_do_login, daemon=True)
    t.start()
    assert entered.wait(timeout=1.5)

    t0 = time.perf_counter()
    assert cli.has_session() is False
    assert cli.get_username() == ""
    assert cli.get_masked_tgc() == ""
    assert cli.get_last_error() == ""
    cli.clear()
    cli.set_host("sso2.stu.edu.cn")
    cli.close()
    dt_ms = (time.perf_counter() - t0) * 1000.0
    assert dt_ms < 100.0, f"SSOCasClient main-thread call blocked: {dt_ms:.1f}ms"

    unblock.set()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert login_out["res"][0] is False
    assert cli.has_session() is False
    assert cli.get_cookies_copy() == {}



