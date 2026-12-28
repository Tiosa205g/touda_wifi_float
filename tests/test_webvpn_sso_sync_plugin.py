"""WebVPN SSO 登录态同步附属插件与插件管理器附属支持单元测试。"""

import base64
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _app():
    return QApplication.instance() or QApplication([])


def _load_sso_module():
    from src.plugin_manager import discover_plugins

    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    rec = next((r for r in recs if r["id"] == "WebVPN代理/sso_sync"), None)
    assert rec is not None and rec["cls"] is not None, f"未发现附属插件: {rec}"
    return rec["module"], rec["cls"]


class _FakeWebVPN:
    def __init__(self, name="", password="", twfid=""):
        self.name = name
        self.password = password
        self.key = ""
        self.twfid = twfid


class _FakeWiFi:
    def __init__(self, name="", password=""):
        self.name = name
        self.password = password


def test_subplugin_discovery_ordering_and_hidden_menu():
    """附属插件紧跟主插件排序，带正确元数据，且不实现 get_menu()。"""
    from src.plugin_manager import Manager, _peek_plugin_parent_id_static, discover_plugins

    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    sso_rec = next(r for r in recs if r["id"] == "WebVPN代理/sso_sync")
    assert _peek_plugin_parent_id_static(sso_rec) == "WebVPN代理"
    assert not hasattr(sso_rec["cls"], "get_menu"), "附属插件不应实现 get_menu()"

    mgr = object.__new__(Manager)
    parent_rec = next(r for r in recs if r["id"] == "WebVPN代理")
    mgr._registry = {
        "WebVPN代理/sso_sync": sso_rec,  # 故意反序
        "WebVPN代理": parent_rec,
    }
    mgr._parent_ids = {
        "WebVPN代理/sso_sync": "WebVPN代理",
        "WebVPN代理": "",
    }
    p_obj = MagicMock()
    s_obj = MagicMock()
    s_obj.get_parent_id.return_value = "WebVPN代理"
    s_obj.on_setting = MagicMock()
    mgr.plugins = [
        {"id": "WebVPN代理", "name": "WebVPN全局代理", "description": "parent", "object": p_obj},
        {"id": "WebVPN代理/sso_sync", "name": "WebVPN SSO 登录态同步", "description": "child", "object": s_obj},
    ]
    mgr._disabled_meta = {}
    mgr._errors = {}

    entries = mgr.get_plugin_entries()
    assert [e["id"] for e in entries] == ["WebVPN代理", "WebVPN代理/sso_sync"]
    child = entries[1]
    assert child["is_subplugin"] is True
    assert child["parent_id"] == "WebVPN代理"
    assert child["parent_name"] == "WebVPN全局代理"
    assert child["parent_state"] == "enabled"

    # 主插件禁用态反映在 parent_state 中
    mgr.plugins = [mgr.plugins[1]]
    mgr._disabled_meta = {"WebVPN代理": {"name": "WebVPN全局代理", "description": "parent"}}
    entries2 = mgr.get_plugin_entries()
    child2 = next(e for e in entries2 if e["id"] == "WebVPN代理/sso_sync")
    assert child2["parent_state"] == "disabled"


def test_parent_toggle_notifies_running_subplugin():
    """禁用/启用主插件时，Manager 必须通知运行中的附属插件。"""
    from src.plugin_manager import Manager

    mgr = object.__new__(Manager)
    child_obj = MagicMock()
    child_obj.on_parent_state_changed = MagicMock()
    parent_obj = MagicMock()
    mgr.plugins = [
        {"id": "WebVPN代理", "name": "WebVPN全局代理", "description": "", "object": parent_obj},
        {"id": "WebVPN代理/sso_sync", "name": "WebVPN SSO 登录态同步", "description": "", "object": child_obj},
    ]
    mgr._parent_ids = {"WebVPN代理": "", "WebVPN代理/sso_sync": "WebVPN代理"}
    mgr._registry = {"WebVPN代理": {"dir": str(REPO_ROOT), "cls": MagicMock()}, "WebVPN代理/sso_sync": {"dir": str(REPO_ROOT), "cls": MagicMock()}}
    mgr._disabled_meta = {}
    mgr._errors = {}
    mgr.pm = MagicMock()
    mgr.api = MagicMock()
    mgr._persist_disabled_ids = MagicMock()
    mgr._notify_menus_changed = MagicMock()
    mgr._notify_plugins_changed = MagicMock()

    ok, _ = mgr.set_plugin_enabled("WebVPN代理", False)
    assert ok is True
    child_obj.on_parent_state_changed.assert_called_with("WebVPN代理", False)


def test_sso_credential_sources_and_b64_config(tmp_path):
    """验证 webvpn_first / wifi / custom 三种凭据来源及 Base64 自定义密码读写。"""
    mod, cls = _load_sso_module()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "sso_config.toml"
    try:
        plg = cls()
        plg.api = MagicMock()
        plg.api.webvpn = _FakeWebVPN("24wv@stu.edu.cn", "wv_pwd")
        plg.api.wifi = _FakeWiFi("24wifi@stu.edu.cn", "wifi_pwd")
        plg._reload_cfg()
        assert plg._resolve_credentials() == ("24wv", "wv_pwd")

        # WebVPN 为空时兜底校园网账号
        plg.api.webvpn = _FakeWebVPN("", "")
        assert plg._resolve_credentials() == ("24wifi", "wifi_pwd")

        # 切换为 wifi 来源
        mod._save_config_fields({"credential_source": "wifi"})
        plg._reload_cfg()
        plg.api.webvpn = _FakeWebVPN("24wv", "wv_pwd")
        assert plg._resolve_credentials() == ("24wifi", "wifi_pwd")

        # 切换为 custom 来源（密码 Base64 存储）
        enc = base64.b64encode(b"my_secret_pwd!").decode("ascii")
        mod._save_config_fields({
            "credential_source": "custom",
            "custom_username": "24custom@stu.edu.cn",
            "custom_password": enc,
        })
        plg._reload_cfg()
        assert plg._resolve_credentials() == ("24custom", "my_secret_pwd!")
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_sso_cas_client_login_keepalive_and_backoff():
    """本地模拟 CAS 表单登录、保留隐藏字段、TGC 提取、探活与失败退避。"""
    mod, _ = _load_sso_module()
    state = {"valid_tgc": "TGT-test1234567890", "fail_mode": False}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            cookie_hdr = self.headers.get("Cookie", "")
            if state["valid_tgc"] in cookie_hdr:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"<html><body>Logged In</body></html>")
                return
            html = (
                '<html><form id="fm1" action="/login" method="post">'
                '<input type="hidden" name="execution" value="e1s1">'
                '<input type="hidden" name="_eventId" value="submit">'
                '<input name="username"><input name="password"></form></html>'
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8")
            if state["fail_mode"] or "execution=e1s1" not in body or "username=alice" not in body:
                html = '<div id="msg">账号或密码错误</div><form id="fm1"></form>'.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html)
                return
            self.send_response(200)
            self.send_header("Set-Cookie", f"TGC={state['valid_tgc']}; Path=/")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body>OK</body></html>")

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        client = mod.SSOCasClient(host=f"127.0.0.1:{port}")
        # Override _build_attempts to hit local plain HTTP mock
        client._build_attempts = lambda **_kw: [{
            "kind": "direct",
            "url": f"http://127.0.0.1:{port}/login",
            "proxies": None,
            "headers": {},
            "twfid": "",
        }]

        ok, cookies, err = client.login("alice@stu.edu.cn", "secret")
        assert ok is True, err
        assert cookies.get("TGC") == state["valid_tgc"]
        assert client.get_username() == "alice"
        assert client.get_masked_tgc() == "TGT-****7890"
        assert client.check_session() is True

        # 失败进入退避且保留可读错误信息
        state["fail_mode"] = True
        ok2, _c2, err2 = client.login("alice", "wrong")
        assert ok2 is False
        assert "账号或密码错误" in err2
        assert client.in_backoff() is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_plugins_interface_and_sso_dialog_smoke(tmp_path):
    """PluginsInterface 缩进渲染/等待主插件徽标与 SSOSyncSettingsDialog 基础渲染冒烟测试。"""
    _app()
    from src.plugin_manager import Api, Manager
    from ui.windows.settings_window import PluginsInterface

    mod, cls = _load_sso_module()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "sso_ui.toml"
    try:
        plg = cls()
        mgr = object.__new__(Manager)
        api = Api(_FakeWiFi("u1", "p1"), _FakeWebVPN("u1", "p1"), "test", str(tmp_path), "", "")
        api.pm = mgr
        mgr.api = api
        plg.api = api
        plg._stop_requested = False
        plg._state_lock = threading.Lock()
        plg._last_kernel_sso = {}
        plg._last_sync_time = ""
        plg._last_result = "等待主插件"
        plg._reload_cfg()
        plg.client = mod.SSOCasClient()
        plg.service = mod.SSOSyncService(plg)

        mgr.plugins = [
            {"id": "WebVPN代理/sso_sync", "name": "WebVPN SSO 登录态同步", "description": "desc", "object": plg}
        ]
        mgr._parent_ids = {"WebVPN代理": "", "WebVPN代理/sso_sync": "WebVPN代理"}
        mgr._registry = {
            "WebVPN代理": {"dir": str(tmp_path), "cls": MagicMock()},
            "WebVPN代理/sso_sync": {"dir": str(tmp_path), "cls": cls},
        }
        mgr._disabled_meta = {"WebVPN代理": {"name": "WebVPN全局代理", "description": "parent"}}
        mgr._errors = {}

        assert api.get_sso_service() is plg.service
        assert isinstance(api.get_sso_status(), dict)

        page = PluginsInterface(pm=mgr)
        try:
            texts = [page.listWidget.item(i).text() for i in range(page.listWidget.count())]
            assert any("└ WebVPN SSO 登录态同步" in t and "等待主插件" in t for t in texts), texts
            page.listWidget.setCurrentRow(1)
            page._on_select_row(1)
            assert page.parentPill.isVisibleTo(page)
            assert "附属 · WebVPN全局代理" in page.parentPill.text()
        finally:
            page.deleteLater()

        dlg = mod.SSOSyncSettingsDialog(plg)
        try:
            assert dlg.cmbCredSource.count() == 3
            assert dlg.swAllowLan.isChecked() is False
            assert dlg.swDirectIntercept.isChecked() is True
        finally:
            dlg._cleanup()
            dlg.deleteLater()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_plugins_interface_subplugin_layout_and_theme_refresh(tmp_path):
    """验证 PluginsInterface 附属插件页面在标准及最小窗口下无裁切/挤压，且明暗主题刷新正常。"""
    from PySide6.QtGui import QImage
    from qfluentwidgets import Theme, setTheme
    from qfluentwidgets.common.config import qconfig
    from src.plugin_manager import Manager, discover_plugins
    from ui.components.settings_cards import StatusPill, theme_palette
    import ui.windows.settings_window as sw_mod

    _app()
    app = QApplication.instance()
    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    parent_rec = next(r for r in recs if r["id"] == "WebVPN代理")
    sso_rec = next(r for r in recs if r["id"] == "WebVPN代理/sso_sync")
    sso_desc = (REPO_ROOT / "plugins" / "WebVPN代理" / "sso_sync" / "readme.md").read_text(encoding="utf-8")

    # StatusPill error 语义色必须使用 error_fg 而非回退到 info accent
    prev_theme = qconfig.themeMode.value
    try:
        err_pill = StatusPill("同步失败", "error")
        assert theme_palette()["error_fg"] in err_pill.styleSheet()
        err_pill.deleteLater()

        for parent_enabled in (True, False):
            mgr = object.__new__(Manager)
            mgr._registry = {"WebVPN代理": parent_rec, "WebVPN代理/sso_sync": sso_rec}
            mgr._parent_ids = {"WebVPN代理": "", "WebVPN代理/sso_sync": "WebVPN代理"}
            if parent_enabled:
                mgr.plugins = [
                    {"id": "WebVPN代理", "name": "WebVPN全局代理", "description": "parent", "object": MagicMock()},
                    {"id": "WebVPN代理/sso_sync", "name": "WebVPN SSO 登录态同步", "description": sso_desc, "object": MagicMock()},
                ]
                mgr._disabled_meta = {}
            else:
                mgr.plugins = [
                    {"id": "WebVPN代理/sso_sync", "name": "WebVPN SSO 登录态同步", "description": sso_desc, "object": MagicMock()},
                ]
                mgr._disabled_meta = {"WebVPN代理": {"name": "WebVPN全局代理", "description": "parent"}}
            mgr._errors = {}

            win = sw_mod.SettingsWindow(version="v1", pm=mgr, initial_tab="pluginsInterface")
            try:
                assert win.minimumSizeHint().width() <= 900
                pi = win.pluginsInterface
                pi.listWidget.setCurrentRow(1)
                pi._on_select_row(1)

                for w, h in ((1040, 660), (900, 560)):
                    win.resize(w, h)
                    win.show()
                    app.processEvents()

                    assert pi.nameLabel.geometry().x() + pi.nameLabel.geometry().width() <= pi.nameLabel.parentWidget().width()
                    for ctrl in (pi.parentPill, pi.stateLabel, pi.switch, pi.btnSetting, pi.btnDir):
                        assert ctrl.isVisibleTo(pi)
                        g = ctrl.geometry()
                        assert g.width() >= ctrl.sizeHint().width(), f"{ctrl!r} width {g.width()} < hint {ctrl.sizeHint().width()}"
                        assert g.x() + g.width() <= ctrl.parentWidget().width(), f"{ctrl!r} clipped: right={g.x() + g.width()} > {ctrl.parentWidget().width()}"

                    for th in (Theme.LIGHT, Theme.DARK):
                        setTheme(th)
                        pi.refresh_theme()
                        app.processEvents()
                        img = QImage(pi.size(), QImage.Format_ARGB32)
                        pi.render(img)
                        assert not img.isNull()
            finally:
                win.close()
                app.processEvents()
    finally:
        setTheme(prev_theme)
        app.processEvents()


def test_sso_service_get_bypass_header():
    """SSOSyncService.get_bypass_header 仅在守护运行且命中 SSO 主机时返回 callback token。"""
    mod, cls = _load_sso_module()
    plg = cls()
    plg.client = mod.SSOCasClient("sso.stu.edu.cn")
    plg._callback_token = "cb-token-123"
    plg._parent_enabled = True
    plg._stop_requested = False
    ctrl = {"daemon_running": True, "control_token": "ctrl-token-456"}
    plg._get_parent_control_info = lambda: ctrl
    svc = mod.SSOSyncService(plg)

    assert svc.get_bypass_header("sso.stu.edu.cn") == {mod.BYPASS_HEADER_NAME: "cb-token-123"}
    assert svc.get_bypass_header("SSO.STU.EDU.CN.") == {mod.BYPASS_HEADER_NAME: "cb-token-123"}
    assert svc.get_bypass_header("jw.stu.edu.cn") == {}
    assert svc.get_bypass_header("") == {}

    ctrl["daemon_running"] = False
    assert svc.get_bypass_header("sso.stu.edu.cn") == {}
    ctrl["daemon_running"] = True

    plg._parent_enabled = False
    assert svc.get_bypass_header("sso.stu.edu.cn") == {}
    plg._parent_enabled = True

    plg._stop_requested = True
    assert svc.get_bypass_header("sso.stu.edu.cn") == {}
    plg._stop_requested = False

    # 无 callback_token 时回退 control_token
    plg._callback_token = ""
    assert svc.get_bypass_header("sso.stu.edu.cn") == {mod.BYPASS_HEADER_NAME: "ctrl-token-456"}
