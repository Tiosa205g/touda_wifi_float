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
