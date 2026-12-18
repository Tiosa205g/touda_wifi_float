"""非校园网（手机流量/宽带）+ WebVPN 代理模式、智能开链、皮肤/托盘/引导与插件兼容单元测试。"""

import base64
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from src.config import CfgParse
from src.network_mode import (
    NETWORK_MODE_AUTO,
    NETWORK_MODE_CAMPUS_ONLY,
    NETWORK_MODE_PROXY_ONLY,
    ProxyEffectiveStatus,
    _is_stu_portal_response,
    normalize_network_mode,
    probe_campus_network,
    resolve_shared_stu_credentials,
)
from src.win_float_ball import FloatBall
from ui.components.profile import ProfileCard
from ui.components.waterball import WaterBall
from ui.skins.base import format_ball_label, status_palette
from ui.windows.guide_interface import GuideInterface, is_first_run_guide_needed

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))


def _load_plugin(mod_name: str, rel: str):
    spec = importlib.util.spec_from_file_location(mod_name, str(PLUGINS_DIR / rel))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ASSISTANT_DIR = PLUGINS_DIR / "汕大助手"
if str(ASSISTANT_DIR) not in sys.path:
    sys.path.insert(0, str(ASSISTANT_DIR))

from stu_assistant_core import (
    mail_module as mail_mod,
    oa_module as oa_mod,
    service_module as wechat_mod,
)

assistant_mod = _load_plugin("test_nm_assistant", "汕大助手/main.py")


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_network_mode_normalization():
    assert normalize_network_mode("auto") == NETWORK_MODE_AUTO
    assert normalize_network_mode("proxy_only") == NETWORK_MODE_PROXY_ONLY
    assert normalize_network_mode("campus_only") == NETWORK_MODE_CAMPUS_ONLY
    assert normalize_network_mode("invalid") == NETWORK_MODE_AUTO
    assert normalize_network_mode(None) == NETWORK_MODE_AUTO


def test_proxy_effective_status_strict_and_clash_override():
    # 内核运行 + TWFID 有效，但未开启系统代理/TUN/Clash 接力 -> 不视为生效
    base = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=True,
        mode="campus",
        mode_label="校内+学术",
        proxy_running=True,
        system_proxy_active=False,
        tun_running=False,
        clash_bridge_active=False,
        clash_override_trusted=False,
        local_lan_subnets=("192.168.1.0/24",),
    )
    assert base.is_effective is False
    assert base.covers_url("https://jw.stu.edu.cn/") is False

    # 开启系统代理 -> 生效，覆盖校内与学术，不覆盖外网/本地路由器/WebVPN 门户
    sys_on = ProxyEffectiveStatus(**{**base.__dict__, "system_proxy_active": True})
    assert sys_on.is_effective is True
    assert sys_on.covers_url("https://jw.stu.edu.cn/") is True
    assert sys_on.covers_url("https://ieeexplore.ieee.org/document/1") is True
    assert sys_on.covers_url("http://10.54.26.14/") is True
    assert sys_on.covers_url("http://192.168.1.1/") is False  # 本地家用路由器避让
    assert sys_on.covers_url("https://www.baidu.com/") is False
    assert sys_on.covers_url("https://webvpn.stu.edu.cn/") is False

    # 仅系统代理 Clash 用户显式勾选 clash_override_trusted -> 视为生效
    clash_trusted = ProxyEffectiveStatus(**{**base.__dict__, "clash_override_trusted": True})
    assert clash_trusted.is_effective is True
    assert clash_trusted.takeover_label == "Clash 脚本"

    # direct 模式或 TWFID 无效 -> 不视为生效
    direct_mode = ProxyEffectiveStatus(**{**sys_on.__dict__, "mode": "direct"})
    assert direct_mode.is_effective is False
    no_twfid = ProxyEffectiveStatus(**{**sys_on.__dict__, "twfid_valid": False})
    assert no_twfid.is_effective is False


def test_resolve_shared_stu_credentials_falls_back_to_webvpn():
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "account_0.toml").write_text("", encoding="utf-8")
        pwd_b64 = base64.b64encode(b"vpn_secret").decode("utf-8")
        main_toml = tmp / "main.toml"
        main_toml.write_text(
            f'[main]\ncurrent_account = 0\n[webvpn]\nname = "24vpnuser"\npassword = "{pwd_b64}"\n',
            encoding="utf-8",
        )

        name, pwd, src = resolve_shared_stu_credentials(str(tmp), str(main_toml))
        assert (name, pwd, src) == ("24vpnuser", "vpn_secret", "webvpn")

        # 邮箱与汕大服务号插件在未填 account_0 时均能回退拿到 WebVPN 凭据
        class FakeAPI:
            wifi = MagicMock(name="", password="")
            webvpn = MagicMock(name="24vpnuser", password="vpn_secret")
            cfg = CfgParse
            CFG_DIR = str(tmp)
            MAIN_CFG = str(main_toml)
            logger = MagicMock()

        FakeAPI.wifi.name = ""
        FakeAPI.wifi.password = ""
        FakeAPI.webvpn.name = "24vpnuser"
        FakeAPI.webvpn.password = "vpn_secret"

        mail_plg = assistant_mod.Plugin()
        mail_plg.api = FakeAPI()
        mail_plg.sdk = MagicMock()
        assert mail_plg.get_mail_creds() == ("24vpnuser@stu.edu.cn", "vpn_secret")
        accts = mail_plg.list_accounts()
        assert len(accts) == 1 and accts[0]["idx"] == -1
        assert mail_plg.get_account_creds(-1) == ("24vpnuser@stu.edu.cn", "vpn_secret")

        wechat_sdk = wechat_mod.SDK(FakeAPI())
        assert wechat_sdk.get_current_account() == {"name": "24vpnuser", "pwd": "vpn_secret"}


def test_off_campus_skins_and_profile_card_render(qapp):
    assert format_ball_label(76.0, "代理在线") == "VPN"
    assert format_ball_label(28.0, "校外") == "校外"
    assert status_palette(76.0, "代理在线") != status_palette(0.0, "未登录")

    wb = WaterBall(108)
    wb.pause_animation()
    for skin_id in ("crystal", "aurora", "naiwa"):
        wb.set_skin(skin_id)
        for st, pct in (("代理在线", 76.0), ("校外", 28.0)):
            wb.set_wifi_state(st, 0.0, 0.0)
            wb.set_progress(pct)
            wb.set_hovered(True)
            img = QImage(108, 108, QImage.Format_ARGB32)
            wb.render(img)
            assert not img.isNull()
    wb.stop_animation()

    card = ProfileCard("res/ico/favicon.ico", "", "", "v1.4.8.4")
    active_proxy = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=True,
        mode="campus",
        mode_label="校内+学术",
        system_proxy_active=True,
    )
    card.onUpdateProxyMode(active_proxy, network_mode=NETWORK_MODE_PROXY_ONLY, off_campus=True)
    assert card.statusPill.text() == "代理在线"
    assert "校内+学术" in card.emailLabel.text()

    card.onUpdateProxyMode(None, network_mode=NETWORK_MODE_AUTO, off_campus=True)
    assert card.statusPill.text() == "校外"
    card.close()


def test_guide_first_run_and_no_campus_wifi_toggle(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp / "account_0.toml").write_text("", encoding="utf-8")
        assert is_first_run_guide_needed(str(tmp)) is True

        # 仅校外代理模式视为无需再强制弹校园网引导
        CfgParse(str(tmp / "main.toml")).write("network", "mode", "proxy_only")
        assert is_first_run_guide_needed(str(tmp)) is False

        # 重置回 auto 但已填 WebVPN 凭据同样视为已初始化
        CfgParse(str(tmp / "main.toml")).write_many(
            {"network": {"mode": "auto"}, "webvpn": {"name": "24test", "key": "JBSWY3DPEHPK3PXP"}}
        )
        assert is_first_run_guide_needed(str(tmp)) is False

        # 引导页不再展示「不使用校园网」开关，但仍尊重主配置中的 proxy_only 模式
        CfgParse(str(tmp / "main.toml")).write("network", "mode", "proxy_only")
        gi = GuideInterface(config_dir_getter=lambda: str(tmp), version="v1.4.8.4", host=MagicMock())
        assert not hasattr(gi, "swNoCampusWifi")
        assert gi.editWifiName.isEnabled() is False
        assert gi.editWifiPwd.isEnabled() is False
        assert gi.chipWifi.text() == "校外代理模式"
        assert "仅校外代理模式" in gi.lblOffCampusBanner.text()
        gi.cleanup()
        gi.close()


def test_smart_link_opening_skips_popup_when_proxy_covers_url():
    fb = FloatBall.__new__(FloatBall)
    active_proxy = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=True,
        mode="campus",
        mode_label="校内+学术",
        system_proxy_active=True,
    )
    fb.get_proxy_effective_status = lambda: active_proxy
    fb.is_in_proxy_mode = lambda: True

    with patch("src.win_float_ball.webbrowser.open") as mock_open, patch(
        "src.win_float_ball.FramelessDialog.show_link_choice"
    ) as mock_dlg:
        fb.open_link_window("教务系统", "https://jw.stu.edu.cn/")
        mock_open.assert_called_once_with("https://jw.stu.edu.cn/")
        mock_dlg.assert_not_called()

    # 外网链接不在 campus 覆盖范围内，应继续弹出选择窗
    with patch("src.win_float_ball.webbrowser.open") as mock_open, patch(
        "src.win_float_ball.FramelessDialog.show_link_choice", return_value="cancel"
    ) as mock_dlg:
        fb.open_link_window("百度", "https://www.baidu.com/")
        mock_dlg.assert_called_once()
        mock_open.assert_not_called()


def test_oa_client_off_campus_route_order_and_ca_bundle():
    with tempfile.TemporaryDirectory() as td:
        ca_file = Path(td) / "stu-webvpn-ca.crt"
        ca_file.write_text("-----BEGIN CERTIFICATE-----\nFAKECA\n-----END CERTIFICATE-----\n", encoding="utf-8")

        active_proxy = ProxyEffectiveStatus(
            plugin_enabled=True,
            daemon_running=True,
            twfid_valid=True,
            mode="campus",
            proxy_running=True,
            system_proxy_active=True,
            ca_cert_path=str(ca_file),
            ca_installed=True,
        )
        fake_api = MagicMock()
        fake_api.get_network_env.return_value = {"mode": "proxy_only", "on_campus": False, "in_proxy_mode": True}
        fake_api.get_proxy_status.return_value = active_proxy

        client = oa_mod.OAClient(webvpn=None, api=fake_api)
        assert client._ordered_routes() == ["proxy", "webvpn", "direct"]

        verify_target = client._get_https_verify_target()
        assert isinstance(verify_target, str) and os.path.exists(verify_target)
        assert "FAKECA" in Path(verify_target).read_text(encoding="utf-8")
        client.close()


def _make_resp(status_code: int, headers: dict | None = None, content: bytes = b""):
    r = MagicMock()
    r.status_code = status_code
    r.headers = headers or {}
    r.content = content
    return r


def test_probe_campus_network_post_userflux_and_pc_html_fallback():
    import requests as _req

    # 1. 校内已登录：POST /ac_portal/userflux 返回 200 + AUTHSESSID + 中文 UTF-8 字节（单次请求即命中）
    sess_logged_in = MagicMock()
    sess_logged_in.post.return_value = _make_resp(
        200,
        headers={"Server": "openresty/1.13.6.1", "Set-Cookie": "AUTHSESSID=abc123; HttpOnly;Secure;"},
        content="<table><tr><td>用户名称：</td><td>24test</td></tr></table>".encode("utf-8"),
    )
    with patch("src.network_mode.requests.Session", return_value=sess_logged_in):
        assert probe_campus_network(timeout=1.5) is True
    sess_logged_in.post.assert_called_once()
    sess_logged_in.get.assert_not_called()

    # 2. 校内未登录：POST userflux 返回 403，兜底 GET pc.html 返回认证页 -> True
    sess_unauth = MagicMock()
    sess_unauth.post.return_value = _make_resp(403, headers={"Server": "openresty/1.13.6.1"}, content=b"403 Forbidden")
    sess_unauth.get.return_value = _make_resp(
        200,
        headers={"Server": "openresty/1.13.6.1"},
        content="<title>上网认证系统</title><script src='pcauth.js'></script>".encode("utf-8"),
    )
    with patch("src.network_mode.requests.Session", return_value=sess_unauth):
        assert probe_campus_network(timeout=1.5) is True
    sess_unauth.post.assert_called_once()
    sess_unauth.get.assert_called_once()

    # 3. 校外命中 Cloudflare 公网 1.1.1.2（即使返回 200/301）-> 立即 False 且不发二次请求
    for status in (200, 301, 404):
        sess_cf = MagicMock()
        sess_cf.post.return_value = _make_resp(
            status,
            headers={"Server": "cloudflare", "Location": "https://one.one.one.one/"},
            content=b"<html>cloudflare</html>",
        )
        with patch("src.network_mode.requests.Session", return_value=sess_cf):
            assert probe_campus_network(timeout=1.5) is False
        sess_cf.get.assert_not_called()

    # 4. 校外酒店 Captive Portal 跳转或返回普通 HTML -> False
    sess_hotel = MagicMock()
    sess_hotel.post.return_value = _make_resp(302, headers={"Location": "http://hotel.local/login"})
    sess_hotel.get.return_value = _make_resp(200, headers={"Server": "nginx"}, content=b"<html>Hotel WiFi</html>")
    with patch("src.network_mode.requests.Session", return_value=sess_hotel):
        assert probe_campus_network(timeout=1.5) is False

    # 5. 网络不可达异常 -> False
    sess_err = MagicMock()
    sess_err.post.side_effect = _req.exceptions.ConnectTimeout("timeout")
    with patch("src.network_mode.requests.Session", return_value=sess_err):
        assert probe_campus_network(timeout=1.5) is False

    # 直接验证 _is_stu_portal_response 支持 302 跳转至 a.stu.edu.cn
    assert _is_stu_portal_response(_make_resp(302, headers={"Location": "http://a.stu.edu.cn:80/index.htm"})) is True


class _FakeProxyDaemon:
    """模拟 Go WebVPN 代理内核的 /status、/mode、/settings 与启停状态机。"""

    def __init__(
        self,
        *,
        running: bool = True,
        mode: str = "campus",
        direct_passthrough: bool = True,
        proxy_enabled: bool = True,
        system_proxy: bool = False,
        tun_enabled: bool = False,
        system_proxy_occupied: bool = False,
    ):
        self.running = running
        self.mode = mode
        self.direct_passthrough = direct_passthrough
        self.proxy_enabled = proxy_enabled
        self.system_proxy = system_proxy
        self.tun_enabled = tun_enabled
        self.system_proxy_occupied = system_proxy_occupied

    def status(self) -> dict | None:
        if not self.running:
            return None
        return {
            "config": {
                "mode": self.mode,
                "direct_passthrough": self.direct_passthrough,
                "proxy_enabled": self.proxy_enabled,
                "system_proxy": self.system_proxy,
                "tun_enabled": self.tun_enabled,
            },
            "auth": {"has_twfid": True, "session_expired": False},
            "proxy_running": self.proxy_enabled,
            "system_proxy_active": bool(self.system_proxy and self.proxy_enabled and not self.system_proxy_occupied),
            "system_proxy_occupied": self.system_proxy_occupied,
            "tun_status": {
                "running": self.tun_enabled,
                "desired_enabled": self.tun_enabled,
                "standby_for_clash": False,
            },
        }

    def post(self, url: str, json: dict | None = None, **_kwargs):
        resp = MagicMock()
        if not self.running:
            raise ConnectionError("daemon stopped")
        payload = json or {}
        if url.endswith("/mode"):
            self.mode = str(payload.get("mode") or self.mode)
            resp.status_code = 200
            resp.json.return_value = {"ok": True, "mode": self.mode}
            return resp
        if url.endswith("/settings"):
            if "proxy_enabled" in payload:
                self.proxy_enabled = bool(payload["proxy_enabled"])
                if not self.proxy_enabled:
                    self.system_proxy = False
            if "system_proxy" in payload:
                if self.proxy_enabled or not bool(payload["system_proxy"]):
                    self.system_proxy = bool(payload["system_proxy"])
            if "direct_passthrough" in payload:
                self.direct_passthrough = bool(payload["direct_passthrough"])
            if "tun_enabled" in payload:
                self.tun_enabled = bool(payload["tun_enabled"])
            resp.status_code = 200
            resp.json.return_value = {"ok": True}
            return resp
        resp.status_code = 200
        resp.json.return_value = {"ok": True}
        return resp

    def get(self, url: str, **_kwargs):
        resp = MagicMock()
        if not self.running:
            raise ConnectionError("daemon stopped")
        resp.status_code = 200
        resp.json.return_value = self.status()
        return resp


def _make_webvpn_plugin_for_env_test(monkeypatch, daemon: _FakeProxyDaemon, data_dir: Path, *, auto_start: bool = True):
    mod = _load_plugin("test_nm_webvpn_proxy", "WebVPN代理/main.py")

    def _sync_run_bg(fn, name, callback=None, log_level=None):
        res = fn()
        if callable(callback):
            callback(res)

    monkeypatch.setattr(mod, "_run_bg", _sync_run_bg)

    plg = mod.Plugin()
    plg.api = MagicMock()
    plg.api.webvpn.name = ""
    plg.api.webvpn.password = ""
    plg.api.webvpn.key = ""
    plg.api.parent = None
    plg.sdk = MagicMock()
    plg._status_lock = __import__("threading").Lock()
    plg._daemon_lock = __import__("threading").Lock()
    plg._stop_requested = False
    plg._cached_status = None
    plg._dialog = None
    plg.control_port = 18119
    plg.proxy_port = 18118
    plg.auto_start = auto_start
    plg.auto_switch_off_campus = True
    plg._data_dir = str(data_dir)
    plg._http = MagicMock()
    plg._http.get.side_effect = daemon.get
    plg._http.post.side_effect = daemon.post
    plg._ensure_env_switch_attrs()
    plg._auto_state_file = str(data_dir / "auto_switch_state.json")
    plg._load_auto_switch_state()

    def _fake_start_daemon(*, _from_auto: bool = False):
        daemon.running = True
        plg.fetch_status()
        if not _from_auto:
            plg._mark_manual_proxy_change("start_daemon")
        return True, "已启动"

    def _fake_stop_daemon(*, _from_auto: bool = False):
        daemon.running = False
        plg._set_cached_status(None)
        if not _from_auto:
            plg._mark_manual_proxy_change("stop_daemon")
        return True, "已停止"

    plg.start_daemon = _fake_start_daemon
    plg.stop_daemon = _fake_stop_daemon
    return plg


def test_webvpn_auto_switch_restores_original_campus_mode_and_switches(monkeypatch):
    # 1. 校内为「全局模式 + 阻断透传 + 系统代理开」-> 校外自动切校内+学术 -> 回校无手动变动，应完整恢复原状
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(
            mode="all",
            direct_passthrough=False,
            proxy_enabled=True,
            system_proxy=True,
        )
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert daemon.mode == "campus"
        assert daemon.direct_passthrough is True
        assert daemon.proxy_enabled is True
        assert daemon.system_proxy is True
        assert plg._auto_switched_on is True

        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "all"
        assert daemon.direct_passthrough is False
        assert daemon.proxy_enabled is True
        assert daemon.system_proxy is True
        assert plg._auto_switched_on is False

    # 2. 校内为「直连模式 + 本地代理关 + 系统代理关」-> 校外 -> 回校应完整恢复
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(
            mode="direct",
            direct_passthrough=True,
            proxy_enabled=False,
            system_proxy=False,
        )
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert daemon.mode == "campus"
        assert daemon.proxy_enabled is True
        assert daemon.system_proxy is True

        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "direct"
        assert daemon.proxy_enabled is False
        assert daemon.system_proxy is False

    # 3. 校内原本就与校外目标一致（campus + direct_passthrough=True + proxy_enabled=True + system_proxy=True）：
    #    校外不产生多余改动，回校也不会误关原系统代理
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(
            mode="campus",
            direct_passthrough=True,
            proxy_enabled=True,
            system_proxy=True,
        )
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert plg._auto_switched_on is False
        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "campus"
        assert daemon.system_proxy is True


def test_webvpn_auto_switch_respects_manual_change_in_python_and_web_console(monkeypatch):
    # 1. 校外期间通过 Python UI/菜单手动切换分流模式 -> 回校保持用户手动选择不覆盖
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(mode="all", direct_passthrough=False, proxy_enabled=True, system_proxy=False)
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert daemon.mode == "campus"
        assert daemon.system_proxy is True

        ok, _ = plg.set_mode("direct")
        assert ok is True
        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "direct"
        assert daemon.system_proxy is True

    # 2. 校外期间通过 Python 手动关闭系统代理 -> 回校保持不覆盖
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(mode="all", direct_passthrough=False, proxy_enabled=True, system_proxy=True)
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        ok, _ = plg.update_settings({"system_proxy": False})
        assert ok is True

        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "campus"
        assert daemon.system_proxy is False

    # 3. 校外期间通过 Go 网页控制台直接修改（未走 Python 方法）-> 回校检测到外部变更不覆盖
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(mode="all", direct_passthrough=False, proxy_enabled=True, system_proxy=False)
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert daemon.mode == "campus"

        # 模拟用户在网页控制台把 mode 改成 direct，随后甚至又改回 campus（经一次轮询捕获）
        daemon.mode = "direct"
        plg.fetch_status()
        daemon.mode = "campus"
        plg.fetch_status()

        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "campus"
        assert daemon.system_proxy is True


def test_webvpn_auto_switch_duplicate_offcampus_and_restart_and_autostart_daemon(monkeypatch):
    # 1. 校外重复收到 in_proxy_mode=True 不覆盖原校内快照
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(mode="all", direct_passthrough=False, proxy_enabled=True, system_proxy=False)
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        plg.on_network_env_changed({"mode": "proxy_only", "on_campus": False, "in_proxy_mode": True})
        assert plg._campus_snapshot is not None
        assert plg._campus_snapshot["mode"] == "all"

        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "all"
        assert daemon.direct_passthrough is False
        assert daemon.system_proxy is False

    # 2. 跨重启恢复：校外持久化 auto_switch_state.json，重启插件后直接回到校内仍能恢复原校内模式
    with tempfile.TemporaryDirectory() as td:
        data_dir = Path(td)
        daemon = _FakeProxyDaemon(mode="all", direct_passthrough=False, proxy_enabled=True, system_proxy=False)
        plg1 = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, data_dir)
        plg1.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert (data_dir / "auto_switch_state.json").exists()

        plg2 = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, data_dir)
        assert plg2._auto_switched_on is True
        plg2.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "all"
        assert daemon.direct_passthrough is False
        assert daemon.system_proxy is False
        assert not (data_dir / "auto_switch_state.json").exists()

    # 3. 校内原本内核停止且 auto_start=False：校外自动启动并切换，回校无手动变动时先恢复配置再停止内核
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(
            running=False,
            mode="all",
            direct_passthrough=False,
            proxy_enabled=True,
            system_proxy=False,
        )
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td), auto_start=False)

        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert daemon.running is True
        assert daemon.mode == "campus"
        assert daemon.system_proxy is True

        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "in_proxy_mode": False})
        assert daemon.mode == "all"
        assert daemon.direct_passthrough is False
        assert daemon.system_proxy is False
        assert daemon.running is False


def test_probe_campus_network_detail_unlimited_flow_fallback_and_markers():
    import requests as _req
    from src.network_mode import probe_campus_network_detail

    # 1. 仅含两字「临时」的校外维护页不得误判为汕大门户；含「临时用户」/「不能查看流量信息」才命中
    assert _is_stu_portal_response(
        _make_resp(200, headers={"Server": "nginx"}, content="<html>系统临时维护中</html>".encode("utf-8"))
    ) is False
    assert _is_stu_portal_response(
        _make_resp(
            200,
            headers={"Server": "openresty/1.13.6.1"},
            content="<td>错误信息：临时用户和未登录用户不能查看流量信息！</td>".encode("utf-8"),
        )
    ) is True

    # 2. HTTPS userflux TLS 超时 -> 自动降级明文 HTTP online_check -> 明确识别校内在线（无限流）
    def _post_https_timeout_http_ok(url, **_kwargs):
        if url.startswith("https://"):
            raise _req.exceptions.ReadTimeout("TLS handshake timed out")
        return _make_resp(
            200,
            headers={"Server": "openresty/1.13.6.1"},
            content=b'{"success":true, "online":1, "username":"10.67.44.22"}',
        )

    sess_fallback = MagicMock()
    sess_fallback.post.side_effect = _post_https_timeout_http_ok
    with patch("src.network_mode.requests.Session", return_value=sess_fallback):
        res = probe_campus_network_detail(timeout=2.0)
    assert res.on_campus is True
    assert res.definite is True
    assert res.reason == "online_check"
    assert res.online_hint is True
    assert res.online_username == "10.67.44.22"
    assert res.online_info == {"success": True, "online": 1, "username": "10.67.44.22"}

    # 2b. HTTP online_check 返回 success=false -> 仍识别为校内门户，但不得输出 online_hint / online_info
    def _post_https_timeout_http_false(url, **_kwargs):
        if url.startswith("https://"):
            raise _req.exceptions.ReadTimeout("TLS handshake timed out")
        return _make_resp(
            200,
            headers={"Server": "openresty/1.13.6.1"},
            content=b'{"success":false, "online":0, "username":""}',
        )

    sess_false = MagicMock()
    sess_false.post.side_effect = _post_https_timeout_http_false
    with patch("src.network_mode.requests.Session", return_value=sess_false):
        res_false = probe_campus_network_detail(timeout=2.0)
    assert res_false.on_campus is True
    assert res_false.reason == "online_check"
    assert res_false.online_hint is None
    assert res_false.online_info is None

    # 3. HTTPS userflux 与 HTTP online_check 均超时 -> 降级 GET http://a.stu.edu.cn/ 302 命中校内
    sess_root = MagicMock()
    sess_root.post.side_effect = _req.exceptions.ConnectTimeout("timeout")
    sess_root.get.return_value = _make_resp(
        302,
        headers={
            "Server": "openresty/1.13.6.1",
            "Location": "http://a.stu.edu.cn:80/index.htm",
            "Set-Cookie": "AUTHSESSID=xyz; HttpOnly;Secure;",
        },
    )
    with patch("src.network_mode.requests.Session", return_value=sess_root):
        res = probe_campus_network_detail(timeout=2.0)
    assert res.on_campus is True
    assert res.definite is True
    assert res.reason == "http_root"

    # 4. Cloudflare 响应 -> definite=True 明确校外
    sess_cf = MagicMock()
    sess_cf.post.return_value = _make_resp(
        301, headers={"Server": "cloudflare", "Location": "https://one.one.one.one/"}
    )
    with patch("src.network_mode.requests.Session", return_value=sess_cf):
        res = probe_campus_network_detail(timeout=2.0)
    assert res.on_campus is False
    assert res.definite is True
    assert res.reason == "cloudflare"

    # 5. 全部探测均超时 -> on_campus=False, definite=False（触发滞回防抖，而非立即误判校外）
    sess_all_timeout = MagicMock()
    sess_all_timeout.post.side_effect = _req.exceptions.ReadTimeout("timeout")
    sess_all_timeout.get.side_effect = _req.exceptions.ReadTimeout("timeout")
    with patch("src.network_mode.requests.Session", return_value=sess_all_timeout):
        res = probe_campus_network_detail(timeout=2.0)
    assert res.on_campus is False
    assert res.definite is False
    assert res.reason == "timeout"


def test_wifi_unlimited_flow_online_check_prefetch_and_timeout_resilience():
    import requests as _req
    from src.touda import wifi

    w = wifi("24user", "pwd")
    # 认证门户必须绕过系统代理
    assert w.session.trust_env is False

    # 1. prefetched_html 复用正文，不重复 POST userflux；临时用户 + online_check(online=1) -> 无限流
    calls = []

    def _post_online_1(url, headers=None, data=None, timeout=None):
        calls.append((url, data))
        if "login.php" in url and (data or {}).get("opr") == "online_check":
            return _make_resp(200, content=b'{"success":true, "online":1, "username":"10.67.44.22"}')
        raise AssertionError(f"unexpected POST {url}")

    with patch.object(w.session, "post", side_effect=_post_online_1):
        st = w.getState(
            quiet=True,
            prefetched_html="<td>错误信息：临时用户和未登录用户不能查看流量信息！</td>",
        )
    assert st.state == "无限流"
    assert st.total == 999
    assert w.last_state_ok is True
    assert len(calls) == 1 and "login.php" in calls[0][0]

    # 2. quiet=True 下全超时不误发「未登录」，保持上次有效状态（无限流）
    emitted = []
    w.state_update.connect(emitted.append)
    with patch.object(w.session, "post", side_effect=_req.exceptions.ReadTimeout("drop")):
        st_keep = w.getState(quiet=True)
    assert st_keep.state == "无限流"
    assert w.last_state_ok is False
    assert len(emitted) == 0

    # 3. 临时用户提示 + online_check(online=0) -> 精确识别为「未登录」
    def _post_online_0(url, headers=None, data=None, timeout=None):
        if "login.php" in url and (data or {}).get("opr") == "online_check":
            return _make_resp(200, content=b'{"success":true, "online":0, "username":""}')
        raise AssertionError(f"unexpected POST {url}")

    with patch.object(w.session, "post", side_effect=_post_online_0):
        st_unauth = w.getState(
            quiet=True,
            prefetched_html="<td>错误信息：临时用户和未登录用户不能查看流量信息！</td>",
        )
    assert st_unauth.state == "未登录"
    assert w.last_state_ok is True

    # 4. HTTPS userflux 超时 -> 重试 HTTP userflux 成功
    seen_urls = []

    def _post_https_fail_http_ok(url, headers=None, data=None, timeout=None):
        seen_urls.append(url)
        if url.startswith("https://"):
            raise _req.exceptions.ReadTimeout("tls stall")
        if "userflux" in url:
            return _make_resp(200, content="<td>错误信息：临时用户和未登录用户不能查看流量信息！</td>".encode("utf-8"))
        return _make_resp(200, content=b'{"success":true, "online":1, "username":"10.67.44.22"}')

    with patch.object(w.session, "post", side_effect=_post_https_fail_http_ok):
        st_retry = w.getState(quiet=True)
    assert st_retry.state == "无限流"
    assert any(u.startswith("http://a.stu.edu.cn/ac_portal/userflux") for u in seen_urls)


def test_update_timer_hysteresis_prevents_transient_off_campus_flap(qapp):
    from src.win_float_ball import Update_timer

    class _FakeHost:
        def __init__(self):
            self._on_campus = True
            self.calls = []

        def get_network_mode(self):
            return NETWORK_MODE_AUTO

        def set_on_campus_detected(self, flag: bool):
            self._on_campus = flag
            self.calls.append(flag)

    host = _FakeHost()
    timer = Update_timer.__new__(Update_timer)
    timer._off_campus_ticks = 0
    timer._consecutive_probe_timeouts = 0
    timer.parent = lambda: host

    # 已校内时单次瞬态超时：不切校外
    timer._apply_probe_result("off_campus_timeout", manual=False)
    assert host._on_campus is True
    assert host.calls == []
    assert timer._consecutive_probe_timeouts == 1

    # 中途恢复一次校内：计数清零
    timer._apply_probe_result("campus", manual=False)
    assert timer._consecutive_probe_timeouts == 0
    assert host._on_campus is True

    # 连续两次超时：切校外
    timer._apply_probe_result("off_campus_timeout", manual=False)
    assert host._on_campus is True
    timer._apply_probe_result("off_campus_timeout", manual=False)
    assert host._on_campus is False
    assert host.calls[-1] is False

    # 回到校内后，收到明确校外（Cloudflare）应立即切换，无需等待第二次
    timer._apply_probe_result("campus", manual=False)
    assert host._on_campus is True
    timer._apply_probe_result("off_campus_definite", manual=False)
    assert host._on_campus is False


def test_off_campus_unauthenticated_proxy_guards_and_guide_flow(qapp):
    """覆盖校外且未绑定/未登录 WebVPN 时：OA/水电/自动切代理/引导 UI 与空 key 保护。"""
    from src.touda import webvpn as WebVpnCls

    # 1. OA & 水电在 proxy_running=True 但 twfid_valid=False 时不走本地代理
    unauth_proxy = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=False,
        mode="campus",
        proxy_running=True,
        system_proxy_active=False,
        proxy_addr="127.0.0.1:18118",
    )
    fake_api = MagicMock()
    fake_api.get_network_env.return_value = {"mode": "proxy_only", "on_campus": False, "in_proxy_mode": True}
    fake_api.get_proxy_status.return_value = unauth_proxy

    oa_cli = oa_mod.OAClient(webvpn=None, api=fake_api)
    try:
        assert oa_cli._ordered_routes() == ["webvpn", "proxy", "direct"]
    finally:
        oa_cli.close()

    from stu_assistant_core import power_module as power_mod

    pwr_cli = power_mod.PowerClient(api=fake_api)
    try:
        assert pwr_cli._request_proxies() is None
    finally:
        pwr_cli.close()

    # 2. webvpn._login() 在 key 为空时直接返回提示，不发送密码请求
    wv = WebVpnCls("22test", "pwd123", "")
    with patch.object(wv.session, "get") as m_get, patch.object(wv.session, "post") as m_post:
        msg = wv.login()
        assert "密钥" in str(msg)
        m_get.assert_not_called()
        m_post.assert_not_called()

    # 3. GuideInterface 校外感知、不清空未保存输入、打开 WebVPN、复制口令与仅保存账号密码
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        (tmp / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp / "account_0.toml").write_text("", encoding="utf-8")

        env_state = {"mode": "auto", "on_campus": True, "on_campus_known": True, "in_proxy_mode": False}
        fake_host = MagicMock()
        fake_host.get_network_env.side_effect = lambda: dict(env_state)

        gi = GuideInterface(config_dir_getter=lambda: str(tmp), version="v1.4.9.2", host=fake_host)
        try:
            assert gi.offCampusBanner.isHidden() is True
            assert gi.stepPills[1].textLabel.text() == "WebVPN (可选)"

            # 在第 2 步先输入未保存的用户名与密码，再模拟后台探测为校外
            gi.editVpnName.setText("22lwlu")
            gi.editVpnPwd.setText("xp7155")
            env_state.update({"on_campus": False, "in_proxy_mode": True})
            gi.refresh_network_context()

            assert gi.offCampusBanner.isHidden() is False
            assert gi.stepPills[1].textLabel.text() == "WebVPN (推荐)"
            assert "推荐" in gi._titleWebvpn.text()
            assert "校外推荐" in gi.chipVpn.text()
            # 必须保留未保存的输入
            assert gi.editVpnName.text() == "22lwlu"
            assert gi.editVpnPwd.text() == "xp7155"

            # 外部切换为 proxy_only 后刷新上下文同样不得清空第 2 步未保存输入
            CfgParse(str(tmp / "main.toml")).write("network", "mode", "proxy_only")
            gi.refresh_network_context()
            assert gi.editVpnName.text() == "22lwlu"
            assert gi.editVpnPwd.text() == "xp7155"
            assert "校外代理模式" in gi.lblProgressDesc.text()

            # 第 2 步快捷打开 WebVPN 与实时口令复制按钮状态
            with patch("ui.windows.guide_interface.webbrowser.open") as m_open:
                gi.btnOpenWebVpn.click()
                m_open.assert_called_once_with("https://webvpn.stu.edu.cn")

            assert gi.btnCopyVpnOtp.isEnabled() is False
            gi.editVpnKey.setText("JBSWY3DPEHPK3PXP")
            assert gi.btnCopyVpnOtp.isEnabled() is True

            # 仅保存账号密码（无 key）供服务号共享凭据
            gi.editVpnKey.setText("")
            assert gi._save_vpn_account_only() is True
            CfgParse.clear_cache()
            mc = CfgParse(str(tmp / "main.toml"))
            assert mc.get("webvpn", "name") == "22lwlu"
            assert bool(mc.get("webvpn", "password")) is True
            assert not mc.get("webvpn", "key", "")
        finally:
            gi.cleanup()
            gi.close()


def test_webvpn_proxy_auto_switch_skips_when_unauthenticated_or_campus_unknown(monkeypatch):
    with tempfile.TemporaryDirectory() as td:
        daemon = _FakeProxyDaemon(mode="campus", proxy_enabled=True, system_proxy=False)
        orig_status = daemon.status

        def _unauth_status():
            st = orig_status()
            if st is not None:
                st["auth"] = {"has_twfid": False, "session_expired": False}
            return st

        daemon.status = _unauth_status
        plg = _make_webvpn_plugin_for_env_test(monkeypatch, daemon, Path(td))

        # 无有效 TWFID 时即使开启 auto_switch_off_campus 也不自动启用系统代理
        plg.on_network_env_changed({"mode": "auto", "on_campus": False, "in_proxy_mode": True})
        assert daemon.system_proxy is False
        assert plg._auto_switched_on is False

        # on_campus_known=False 时不误触发回校恢复
        plg._auto_switched_on = True
        plg._campus_snapshot = {"mode": "direct", "direct_passthrough": True, "proxy_enabled": False, "system_proxy": False}
        plg.on_network_env_changed({"mode": "auto", "on_campus": True, "on_campus_known": False, "in_proxy_mode": False})
        assert daemon.mode == "campus"
        assert plg._auto_switched_on is True

        # WebVPNProxyGuideWidget.get_status_chip 在未同步登录时提示待同步登录
        mod = _load_plugin("test_nm_webvpn_proxy_chip", "WebVPN代理/main.py")
        plg._set_cached_status({
            "proxy_running": True,
            "system_proxy_active": True,
            "config": {"mode": "campus", "system_proxy": True},
            "auth": {"has_twfid": False, "session_expired": False},
            "ca": {"installed": True},
            "tun_status": {"running": False},
        })
        w = mod.WebVPNProxyGuideWidget(plg, {})
        try:
            text, kind = w.get_status_chip()
            assert "待同步登录" in text and kind == "warning"
        finally:
            w.cleanup()
            w.close()

