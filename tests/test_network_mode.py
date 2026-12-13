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


oa_mod = _load_plugin("test_nm_oa", "OA查看/main.py")
mail_mod = _load_plugin("test_nm_mail", "邮箱/main.py")
wechat_mod = _load_plugin("test_nm_wechat", "汕大服务号/main.py")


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

        mail_plg = mail_mod.Plugin()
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

        # 引导页勾选「不使用校园网」应写入 proxy_only 并通知宿主
        fake_host = MagicMock()
        gi = GuideInterface(config_dir_getter=lambda: str(tmp), version="v1.4.8.4", host=fake_host)
        gi.swNoCampusWifi.setChecked(True)
        assert CfgParse(str(tmp / "main.toml")).get("network", "mode") == "proxy_only"
        fake_host.set_network_mode.assert_called_with("proxy_only", persist=False)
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
