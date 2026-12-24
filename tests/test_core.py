"""核心逻辑单元测试：CfgParse、WebVPN/WiFi 工具、RSA 加密、更新检查、单实例锁与版本一致性"""

import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.config import CfgParse
from src.touda import (
    GtoM,
    build_webvpn_shortcut_url,
    encrypt,
    get_data,
    get_vpn_url,
    parse_netms_flux,
    webvpn,
    wifi,
)
from src.update_checker import (
    UpdateCheckError,
    UpdateInfo,
    _extract_changelog_section,
    _html_to_markdown,
    check_for_update,
    compare_versions,
    parse_version,
)
from src.win_float_ball import _decode_b64

REPO_ROOT = Path(__file__).resolve().parent.parent


# ── CfgParse ──

def test_cfg_parse_path_normalization_isolation_and_invalidate():
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        cfg_file = Path(td) / "sample.toml"
        cfg_file.write_text("[main]\nval = 1\n", encoding="utf-8")

        c1 = CfgParse(str(cfg_file))
        # 混用正斜杠和大小写应命中同一缓存键
        alt_path = str(cfg_file).replace(os.sep, "/").upper()
        c2 = CfgParse(alt_path)
        assert len(CfgParse._cache) == 1

        c1.write("main", "val", 2)
        assert c2.get("main", "val") == 2

        # get_all 返回独立副本，外部原地修改不得污染缓存
        snap = c1.get_all()
        snap["main"]["val"] = 999
        assert c1.get("main", "val") == 2

        c1.set_all({"main": {"val": 3}})
        assert c2.get("main", "val") == 3

        CfgParse.invalidate(str(cfg_file))
        assert len(CfgParse._cache) == 0


# ── get_vpn_url ──

@pytest.mark.parametrize(
    "raw,expected",
    [
        (
            "http://oa.stu.edu.cn/csweb/list.jsp",
            "http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/csweb/list.jsp",
        ),
        (
            "https://www.stu.edu.cn/",
            "http://www-stu-edu-cn-s.webvpn.stu.edu.cn:8118/",
        ),
        (
            "https://www.stu.edu.cn",
            "http://www-stu-edu-cn-s.webvpn.stu.edu.cn:8118/",
        ),
        (
            "https://my-host.stu.edu.cn:8443/path?a=1#frag",
            "http://my--host-stu-edu-cn-8443-p-s.webvpn.stu.edu.cn:8118/path?a=1#frag",
        ),
        (
            "http://myhttps.example.com/a",
            "http://myhttps-example-com.webvpn.stu.edu.cn:8118/a",
        ),
        (
            "http://already.webvpn.stu.edu.cn:8118/x",
            "http://already.webvpn.stu.edu.cn:8118/x",
        ),
        ("not-a-url", ""),
        ("", ""),
    ],
)
def test_get_vpn_url(raw, expected):
    assert get_vpn_url(raw) == expected


def _parse_sfcommon_url_params(url: str) -> dict[str, str]:
    """模拟 WebVPN 前端 SFCommon.getUrlParams(query) 的解析逻辑。"""
    from urllib.parse import unquote, urlsplit

    query = urlsplit(url).query
    if query.startswith("?"):
        query = query[1:]
    params: dict[str, str] = {}
    if not query:
        return params
    for token in query.split("&"):
        parts = token.split("=")
        key = unquote(parts[0])
        val = "" if len(parts) < 2 else unquote(parts[1])
        params[key] = val
    return params


def test_build_webvpn_shortcut_url_and_webvpn_create_url_encode_params():
    target = (
        "http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/"
        "page/maint/template/news/newstemplateprotal.jsp"
        "?templatetype=1&templateid=3&docid=48868&q=a+b%20c&name=%E6%B5%8B%E8%AF%95#section"
    )
    shortcut = build_webvpn_shortcut_url("twf+id=1&2", target)
    assert shortcut.startswith("https://webvpn.stu.edu.cn/portal/shortcut.html?")
    parsed = _parse_sfcommon_url_params(shortcut)
    assert list(parsed.keys()) == ["twfid", "url"]
    assert parsed["twfid"] == "twf+id=1&2"
    assert parsed["url"] == target

    # 空格必须编码为 %20 而非 '+'（decodeURIComponent 不会把 '+' 还原为空格）
    space_shortcut = build_webvpn_shortcut_url("abc", "http://oa.stu.edu.cn/a?x=hello world")
    assert "%20" in space_shortcut
    assert "+" not in space_shortcut.split("?", 1)[1]
    assert _parse_sfcommon_url_params(space_shortcut)["url"] == "http://oa.stu.edu.cn/a?x=hello world"

    with pytest.raises(ValueError):
        build_webvpn_shortcut_url("abc", "   ")

    saved = (webvpn._name, webvpn._password, webvpn._key, webvpn._twfid)
    try:
        wv = webvpn("u", "p", "k", twfid="demo_twfid")
        with patch.object(wv, "getState", return_value=True):
            raw_oa = (
                "http://oa.stu.edu.cn/page/maint/template/news/"
                "newstemplateprotal.jsp?templatetype=1&templateid=3&docid=48868"
            )
            created = wv.create_url(raw_oa)
            params = _parse_sfcommon_url_params(created)
            assert set(params.keys()) == {"twfid", "url"}
            assert params["twfid"] == "demo_twfid"
            assert params["url"] == get_vpn_url(raw_oa)

            redirected = wv.create_redirect_url("https://webvpn.stu.edu.cn/?a=1&b=2#top")
            r_params = _parse_sfcommon_url_params(redirected)
            assert set(r_params.keys()) == {"twfid", "url"}
            assert r_params["url"] == "https://webvpn.stu.edu.cn/?a=1&b=2#top"

            with pytest.raises(ValueError):
                wv.create_url("not-a-url")
            with pytest.raises(ValueError):
                wv.create_redirect_url("   ")
    finally:
        webvpn._name, webvpn._password, webvpn._key, webvpn._twfid = saved


# ── GtoM / get_data / _decode_b64 ──

def test_gtom_and_get_data():
    assert float(GtoM("1.5G")) == 1536.0
    assert float(GtoM("512M")) == 512.0
    assert float(GtoM("2048KB")) == 2.0
    assert float(GtoM("invalid")) == 0.0
    assert float(GtoM("")) == 0.0

    html_sample = (
        "<tr> <td>用户名</td> <td>24sanzhang</td>"
        "<tr> <td>流量额</td> <td>10G</td>"
        "<tr> <td>当天使用</td> <td>512M</td>"
    )
    limit, now, name = get_data(html_sample)
    assert (limit, now, name) == (10240.0, 512.0, "24sanzhang")


def test_decode_b64_resilience():
    assert _decode_b64("YWJjMTIz") == "abc123"
    assert _decode_b64("!!!broken!!!") == ""
    assert _decode_b64("") == ""
    assert _decode_b64(None) == ""


# ── RSA PKCS#1 v1.5 ──

def test_rsa_encrypt_padding_and_hex_length():
    enc = encrypt()
    # 使用合法 256-bit 测试模数（仅用于验证填充与定长 hex 逻辑）
    modulus_hex = "c" * 64
    key_bytes = (int(modulus_hex, 16).bit_length() + 7) // 8
    padded = enc._pkcs1_pad(b"pwd_rand", key_bytes)
    assert len(padded) == key_bytes
    assert padded[:2] == b"\x00\x02"
    assert b"\x00" not in padded[2 : padded.index(b"\x00", 2)]

    cipher_hex = enc.getpwds("secret", "1234", modulus_hex)
    assert len(cipher_hex) == key_bytes * 2
    int(cipher_hex, 16)  # 必为合法十六进制


# ── wifi / webvpn 网络容错 ──

def test_wifi_login_uses_dict_for_special_chars():
    w = wifi("user&1=2", "p&w=d+1%2#3")
    captured = []

    def fake_post(url, headers=None, data=None, timeout=None):
        captured.append(data)
        return MagicMock(status_code=200, content=b"logon success")

    with patch.object(w.session, "post", side_effect=fake_post), patch.object(w, "getState"):
        assert w.login() is True

    assert isinstance(captured[-1], dict)
    assert captured[-1]["userName"] == "user&1=2"
    assert captured[-1]["pwd"] == "p&w=d+1%2#3"


def test_parse_netms_flux_doubles_total_and_handles_variants():
    netms_html = """
    <div class="col-md-6">
        <p>
            你当天可以用总流量是
            <span id="ctl00_Main_Label_zll">2000</span>
            M，
            已用流量是
            <span id="ctl00_Main_Label_yll">468</span>
            M
        </p>
    </div>
    """
    assert parse_netms_flux(netms_html) == (4000.0, 468.0)

    gb_html = (
        '<p>你当天可以用总流量是 <span id="ctl00_Main_Label_zll">2</span> G，'
        '已用流量是 <span id="ctl00_Main_Label_yll">512</span> M</p>'
    )
    assert parse_netms_flux(gb_html) == (4096.0, 512.0)

    text_only_html = "<p>The whole date of today is 1500 M, and you have already used 250 M</p>"
    assert parse_netms_flux(text_only_html) == (3000.0, 250.0)

    assert parse_netms_flux("<html>no quota</html>") is None
    assert parse_netms_flux("") is None


def test_wifi_get_state_falls_back_to_netms_on_userflux_error():
    w = wifi("24TestUser@stu.edu.cn", "secret_pwd")
    sso_html = """
    <form id="fm1" action="/login;jsessionid=ABC?service=https://netms.stu.edu.cn/wlfw/netpayBuyOrder.aspx" method="post">
        <input id="username" name="username" type="text" value="" />
        <input id="password" name="password" type="password" value="" />
        <input type="hidden" name="lt" value="LT-123" />
        <input type="hidden" name="execution" value="e1s1" />
        <input type="hidden" name="_eventId" value="submit" />
    </form>
    """
    netms_html = (
        '<p>你当天可以用总流量是 <span id="ctl00_Main_Label_zll">2000</span> M，'
        '已用流量是 <span id="ctl00_Main_Label_yll">468</span> M</p>'
    )
    post_calls = []

    def fake_post(url, headers=None, data=None, timeout=None, allow_redirects=True):
        post_calls.append((url, data))
        if "userflux" in url:
            return MagicMock(status_code=200, content="请求剩余流量时出错".encode("utf-8"))
        if "login.php" in url and (data or {}).get("opr") == "online_check":
            return MagicMock(
                status_code=200,
                content=b'{"success":true, "online":1, "username":"24TestUser@stu.edu.cn"}',
            )
        if "sso.stu.edu.cn" in url:
            return MagicMock(status_code=200, text=netms_html)
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, headers=None, timeout=None, allow_redirects=True):
        return MagicMock(
            status_code=200,
            url="https://sso.stu.edu.cn/login?service=https://netms.stu.edu.cn/wlfw/netpayBuyOrder.aspx",
            text=sso_html,
        )

    with patch.object(w.session, "post", side_effect=fake_post), patch.object(
        w.session, "get", side_effect=fake_get
    ):
        st = w.getState()

    assert st.state == "已登录"
    assert st.total == 4000.0
    assert st.used == 468.0
    urls = [u for u, _ in post_calls]
    online_idx = next(i for i, u in enumerate(urls) if "login.php" in u)
    sso_idx = next(i for i, u in enumerate(urls) if "sso.stu.edu.cn" in u)
    assert online_idx < sso_idx
    sso_posts = [d for u, d in post_calls if "sso.stu.edu.cn" in u]
    assert len(sso_posts) == 1
    assert sso_posts[0]["username"] == "24testuser"
    assert sso_posts[0]["password"] == "secret_pwd"
    assert sso_posts[0]["lt"] == "LT-123"


def test_wifi_get_state_falls_back_when_total_zero_and_clears_sso_cookies_on_switch():
    w = wifi("user_a", "pwd_a")
    w.session.cookies.set("PORTAL", "1", domain="a.stu.edu.cn")
    w.session.cookies.set("CASTGC", "tgt", domain=".stu.edu.cn")
    w.session.cookies.set("ASP.NET_SessionId", "sid", domain="netms.stu.edu.cn")

    netms_html = (
        '<p>你当天可以用总流量是 <span id="ctl00_Main_Label_zll">2000</span> M，'
        '已用流量是 <span id="ctl00_Main_Label_yll">100</span> M</p>'
    )
    online_checks = []

    def fake_post(url, headers=None, data=None, timeout=None, allow_redirects=True):
        if "userflux" in url:
            return MagicMock(
                status_code=200,
                content=f"<tr> <td>用户名</td> <td>{w.name}</td>".encode("utf-8"),
            )
        if "login.php" in url and (data or {}).get("opr") == "online_check":
            online_checks.append(w.name)
            return MagicMock(
                status_code=200,
                content=f'{{"success":true, "online":1, "username":"{w.name}"}}'.encode("utf-8"),
            )
        raise AssertionError(f"unexpected POST {url}")

    def fake_get(url, headers=None, timeout=None, allow_redirects=True):
        return MagicMock(status_code=200, url=url, text=netms_html)

    with patch.object(w.session, "post", side_effect=fake_post), patch.object(
        w.session, "get", side_effect=fake_get
    ):
        st = w.getState()
        assert (st.state, st.total, st.used) == ("已登录", 4000.0, 100.0)

        # 切换账号后应清理旧 SSO/netms Cookie，但保留 a.stu.edu.cn Cookie
        w.name = "user_b"
        w.password = "pwd_b"
        w.getState()

    assert online_checks == ["user_a", "user_b"]
    domains = {c.domain for c in w.session.cookies}
    assert "a.stu.edu.cn" in domains
    assert ".stu.edu.cn" not in domains
    assert "netms.stu.edu.cn" not in domains


def test_wifi_get_state_does_not_fallback_to_netms_when_offline_or_unverified():
    import requests as req_mod

    netms_html = (
        '<p>你当天可以用总流量是 <span id="ctl00_Main_Label_zll">2000</span> M，'
        '已用流量是 <span id="ctl00_Main_Label_yll">13</span> M</p>'
    )

    # 1. 未登录时 userflux 返回空串、错误页或未登录提示 -> online_check 返回 online=0 -> 必须判未登录且绝不访问 netms
    for body in ("", "请求剩余流量时出错", "<html><body>当前用户不在线，请先认证</body></html>"):
        w = wifi("24yyxie3", "secret_pwd")
        get_mock = MagicMock(return_value=MagicMock(status_code=200, url="https://netms.stu.edu.cn/", text=netms_html))

        def fake_post_offline(url, headers=None, data=None, timeout=None, allow_redirects=True, _body=body):
            if "userflux" in url:
                return MagicMock(status_code=200, content=_body.encode("utf-8"))
            if "login.php" in url and (data or {}).get("opr") == "online_check":
                return MagicMock(status_code=200, content=b'{"success":true, "online":0, "username":""}')
            raise AssertionError(f"unexpected POST {url}")

        with patch.object(w.session, "post", side_effect=fake_post_offline), patch.object(
            w.session, "get", get_mock
        ):
            st = w.getState()
            assert (st.state, st.total, st.used) == ("未登录", 0, 0)
            assert w.last_state_ok is True
            get_mock.assert_not_called()

            # prefetched_html="" 同样必须先核验 online_check，不得直接查 netms
            st_pre = w.getState(quiet=True, prefetched_html=_body if (_body := body) is not None else "")
            assert (st_pre.state, st_pre.total, st_pre.used) == ("未登录", 0, 0)
            assert w.last_state_ok is True
            get_mock.assert_not_called()

    # 2. userflux 返回空串或出错，但 online_check 超时或 success=false -> 不得误判已登录，不得查 netms
    for bad_online in (
        req_mod.exceptions.ReadTimeout("timeout"),
        MagicMock(status_code=200, content=b'{"success":false, "online":0}'),
    ):
        w = wifi("24yyxie3", "secret_pwd")
        get_mock = MagicMock(return_value=MagicMock(status_code=200, text=netms_html))

        def fake_post_unverified(url, headers=None, data=None, timeout=None, allow_redirects=True, _bad=bad_online):
            if "userflux" in url:
                return MagicMock(status_code=200, content=b"")
            if "login.php" in url and (data or {}).get("opr") == "online_check":
                if isinstance(_bad, Exception):
                    raise _bad
                return _bad
            raise AssertionError(f"unexpected POST {url}")

        with patch.object(w.session, "post", side_effect=fake_post_unverified), patch.object(
            w.session, "get", get_mock
        ):
            st = w.getState(quiet=False)
            assert st.state == "未登录"
            assert w.last_state_ok is False
            get_mock.assert_not_called()

    # 3. 无限流临时用户（online=1 但 username 为 IP）：即使 userflux 返回空串或出错，也应判无限流且绝不查 netms
    for body in ("", "请求剩余流量时出错"):
        w = wifi("24yyxie3", "secret_pwd")
        get_mock = MagicMock(return_value=MagicMock(status_code=200, text=netms_html))

        def fake_post_temp(url, headers=None, data=None, timeout=None, allow_redirects=True, _body=body):
            if "userflux" in url:
                return MagicMock(status_code=200, content=_body.encode("utf-8"))
            if "login.php" in url and (data or {}).get("opr") == "online_check":
                return MagicMock(
                    status_code=200,
                    content=b'{"success":true, "online":1, "username":"10.67.44.22"}',
                )
            raise AssertionError(f"unexpected POST {url}")

        with patch.object(w.session, "post", side_effect=fake_post_temp), patch.object(
            w.session, "get", get_mock
        ):
            st = w.getState()
            assert st.state == "无限流"
            assert st.total == 999
            assert w.last_state_ok is True
            get_mock.assert_not_called()

    # 4. 真实在线但 userflux 返回空串，且 HTTP online_check 失败 -> 自动降级 HTTPS online_check 确认在线后再查 netms
    w = wifi("24yyxie3", "secret_pwd")
    seen_online_urls = []

    def fake_post_https_online(url, headers=None, data=None, timeout=None, allow_redirects=True):
        if "userflux" in url:
            return MagicMock(status_code=200, content=b"")
        if "login.php" in url and (data or {}).get("opr") == "online_check":
            seen_online_urls.append(url)
            if url.startswith("http://"):
                raise req_mod.exceptions.ConnectionError("http blocked")
            return MagicMock(
                status_code=200,
                content=b'{"success":true, "online":1, "username":"24yyxie3"}',
            )
        raise AssertionError(f"unexpected POST {url}")

    with patch.object(w.session, "post", side_effect=fake_post_https_online), patch.object(
        w.session,
        "get",
        return_value=MagicMock(status_code=200, url="https://netms.stu.edu.cn/", text=netms_html),
    ) as get_mock:
        st = w.getState()
        assert (st.state, st.total, st.used, st.name) == ("已登录", 4000.0, 13.0, "24yyxie3")
        assert w.last_state_ok is True
        assert seen_online_urls == [
            "http://a.stu.edu.cn/ac_portal/login.php",
            "https://a.stu.edu.cn/ac_portal/login.php",
        ]
        get_mock.assert_called_once()

    # 5. prefetched_online 明确未登录 -> 直接返回未登录，零额外请求，绝不查 netms
    w = wifi("24yyxie3", "secret_pwd")
    with patch.object(w.session, "post") as post_mock, patch.object(w.session, "get") as get_mock:
        st = w.getState(
            quiet=True,
            prefetched_html=None,
            prefetched_online={"success": True, "online": 0, "username": ""},
        )
        assert (st.state, st.total, st.used) == ("未登录", 0, 0)
        assert w.last_state_ok is True
        post_mock.assert_not_called()
        get_mock.assert_not_called()


def test_webvpn_login_handles_malformed_and_incomplete_xml():
    v = webvpn("u", "p", "JBSWY3DPEHPK3PXP")
    with patch.object(v.session, "get", return_value=MagicMock(status_code=200, content=b"<html>no-fields</html>")):
        msg = v.login()
        assert isinstance(msg, str) and "异常" in msg

    with patch.object(v.session, "get", return_value=MagicMock(status_code=200, content=b"<<<bad-xml")):
        msg = v.login()
        assert isinstance(msg, str) and "失败" in msg


# ── update_checker ──

def test_version_parsing_and_comparison():
    assert parse_version("v1.4.7.6") == (1, 4, 7, 6)
    assert parse_version("2.0") == (2, 0)
    assert compare_versions("v1.4.7.5", "v1.4.7.6") == -1
    assert compare_versions("v1.4.7.6", "1.4.7.6") == 0
    assert compare_versions("v1.5", "v1.4.9.9") == 1

    info = UpdateInfo("v1.5.0.0", "https://example.com", "\n## 更新内容\n- 修复 bug", "2026-01-01")
    assert info.version == "1.5.0.0"
    assert info.summary() == "更新内容"


def test_update_checker_falls_back_when_github_api_rate_limited():
    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>tag:github.com,2008:Repository/1/v1.9.0.0</id>
        <updated>2026-12-06T00:00:00Z</updated>
        <link rel="alternate" type="text/html" href="https://github.com/Tiosa205g/touda_wifi_float/releases/tag/v1.9.0.0"/>
        <title>v1.9.0.0</title>
        <content type="html">&lt;h3&gt;新功能&lt;/h3&gt;&lt;ul&gt;&lt;li&gt;&lt;strong&gt;多源更新&lt;/strong&gt;&lt;/li&gt;&lt;/ul&gt;</content>
      </entry>
    </feed>"""

    def fake_get(url, timeout=None, headers=None, proxies=None):
        if "releases.atom" in url:
            return MagicMock(status_code=200, text=atom_xml)
        if "api.github.com" in url:
            return MagicMock(status_code=403, text='{"message":"API rate limit exceeded"}')
        raise ConnectionError("blocked")

    with patch("src.update_checker.requests.get", side_effect=fake_get):
        info = check_for_update("v1.4.8.0")
        assert info is not None
        assert info.tag_name == "v1.9.0.0"
        assert "多源更新" in info.body
        assert check_for_update("v1.9.0.0") is None


def test_update_checker_jsdelivr_and_proxy_direct_fallback():
    import requests as req_mod

    changelog = "# 更新日志\n\n## [v1.9.1.0] - 2026-12-06\n- 修复大陆直连检查更新\n\n## [v1.4.8.0] - 2026-12-05\n- 旧版\n"

    def fake_get(url, timeout=None, headers=None, proxies=None):
        # 模拟系统配了 SOCKS 代理但未装 PySocks，直连重试（proxies 非 None）可命中 jsDelivr
        if proxies is None:
            raise req_mod.exceptions.InvalidSchema("Missing dependencies for SOCKS support.")
        if "data.jsdelivr.com" in url:
            return MagicMock(
                status_code=200,
                json=lambda: {"versions": [{"version": "1.9.1.0"}, {"version": "1.4.8.0"}]},
            )
        if "cdn.jsdelivr.net" in url:
            return MagicMock(status_code=200, text=changelog)
        raise ConnectionError("unreachable")

    with patch("src.update_checker.requests.get", side_effect=fake_get):
        info = check_for_update("v1.4.8.0")
        assert info is not None
        assert info.tag_name == "v1.9.1.0"
        assert "修复大陆直连检查更新" in info.body

    # 全部源失败时应抛出 UpdateCheckError
    with patch("src.update_checker.requests.get", side_effect=req_mod.exceptions.ConnectionError("offline")):
        with pytest.raises(UpdateCheckError):
            check_for_update("v1.4.8.0")


def test_update_html_and_changelog_helpers():
    md = _html_to_markdown("<h2>[v1.5]</h2><ul><li><strong>A</strong> &amp; B</li></ul>")
    assert "## [v1.5]" in md
    assert "- **A** & B" in md
    assert _html_to_markdown("No content.") == ""
    sec = _extract_changelog_section("## [v1.5.0] - 2026\n- item1\n## [v1.4.0]\n- old", "v1.5.0")
    assert sec == "- item1"
    # 兼容 UTF-8 BOM、CRLF 及尾零版本号差异
    sec_crlf = _extract_changelog_section(
        "\ufeff# 更新日志\r\n\r\n## [v1.5.0.0] - 2026-12-16\r\n- 修复内容\r\n\r\n## [v1.4.0]\r\n- 旧版\r\n",
        "v1.5.0",
    )
    assert sec_crlf == "- 修复内容"


def test_update_checker_backfills_empty_body_and_no_content_from_changelog():
    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>tag:github.com,2008:Repository/1/v1.9.2.0</id>
        <updated>2026-12-16T00:00:00Z</updated>
        <link rel="alternate" type="text/html" href="https://github.com/Tiosa205g/touda_wifi_float/releases/tag/v1.9.2.0"/>
        <title>v1.9.2.0</title>
        <content>No content.</content>
      </entry>
    </feed>"""
    changelog_bytes = (
        "# 更新日志\r\n\r\n"
        "## [v1.9.2.0] - 2026-12-16\r\n"
        "### 新功能\r\n"
        "- **补全更新说明**：即使 Atom 无正文也能从镜像 CHANGELOG 补齐\r\n"
    ).encode("utf-8")

    def fake_get(url, timeout=None, headers=None, proxies=None):
        if "releases.atom" in url:
            return MagicMock(status_code=200, text=atom_xml, content=atom_xml.encode("utf-8"), encoding="utf-8")
        # 模拟 cdn.jsdelivr.net / fastly.jsdelivr.net 与 tag 路径失败，仅 gh-proxy raw main 可达，
        # 且故意不带 charset（encoding=ISO-8859-1）验证 UTF-8 解码无乱码
        if "gh-proxy.com/https://raw.githubusercontent.com" in url and "/main/CHANGELOG.md" in url:
            return MagicMock(
                status_code=200,
                content=changelog_bytes,
                encoding="ISO-8859-1",
                text=changelog_bytes.decode("latin-1"),
            )
        raise ConnectionError("unreachable")

    with patch("src.update_checker.requests.get", side_effect=fake_get):
        info = check_for_update("v1.9.1.0")
        assert info is not None
        assert info.tag_name == "v1.9.2.0"
        assert "补全更新说明" in info.body
        assert "No content" not in info.body


def test_update_checker_beats_stale_mirror_and_picks_highest_atom_entry():
    import time

    # Atom 首条为刚编辑过的旧版本，第二条才是最新版本，验证按语义版本挑选而非盲取首条
    atom_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry>
        <id>tag:github.com,2008:Repository/1/v1.4.9.0</id>
        <updated>2026-12-16T08:00:00Z</updated>
        <link rel="alternate" type="text/html" href="https://github.com/Tiosa205g/touda_wifi_float/releases/tag/v1.4.9.0"/>
        <title>v1.4.9.0</title>
        <content type="html">&lt;p&gt;旧版本说明&lt;/p&gt;</content>
      </entry>
      <entry>
        <id>tag:github.com,2008:Repository/1/v1.4.9.1</id>
        <updated>2026-12-16T07:00:00Z</updated>
        <link rel="alternate" type="text/html" href="https://github.com/Tiosa205g/touda_wifi_float/releases/tag/v1.4.9.1"/>
        <title>v1.4.9.1</title>
        <content type="html">&lt;h3&gt;修复&lt;/h3&gt;&lt;ul&gt;&lt;li&gt;新版更新内容&lt;/li&gt;&lt;/ul&gt;</content>
      </entry>
    </feed>"""

    def fake_get(url, timeout=None, headers=None, proxies=None):
        if "gh-proxy.com" in url and "releases/latest" in url:
            # 镜像先返回滞后的旧版本缓存
            return MagicMock(
                status_code=200,
                json=lambda: {
                    "tag_name": "v1.4.9.0",
                    "html_url": "https://github.com/Tiosa205g/touda_wifi_float/releases/tag/v1.4.9.0",
                    "body": "旧版本说明",
                    "published_at": "2026-12-15T00:00:00Z",
                },
            )
        if "releases.atom" in url:
            time.sleep(0.08)
            return MagicMock(status_code=200, text=atom_xml, content=atom_xml.encode("utf-8"), encoding="utf-8")
        raise ConnectionError("blocked")

    with patch("src.update_checker.requests.get", side_effect=fake_get):
        info = check_for_update("v1.4.9.0")
        assert info is not None
        assert info.tag_name == "v1.4.9.1"
        assert "新版更新内容" in info.body


# ── 版本号单一来源一致性 ──

def test_version_consistent_between_main_and_pyproject():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    py_ver = pyproject["project"]["version"]

    main_src = (REPO_ROOT / "main.py").read_text(encoding="utf-8")
    m = re.search(r'^VERSION\s*=\s*"([^"]+)"', main_src, re.MULTILINE)
    assert m is not None, "main.py 中未找到 VERSION 定义"
    assert m.group(1).lstrip("v") == py_ver


# ── 单实例互斥量跨进程验证 ──

def test_single_instance_lock_cross_process():
    # 注意：测试内避免在主进程 import main 触发 _fix_working_dir 影响其他测试，
    # 直接通过两个子进程验证跨进程互斥行为
    lock_name = f"Local\\ToudaWiFiFloat_PytestLock_{os.getpid()}"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import sys, time; sys.path.insert(0, {str(REPO_ROOT)!r}); "
                f"from main import _SingleInstanceLock; "
                f"l = _SingleInstanceLock({lock_name!r}); "
                f"assert l.acquire(wait_ms=100); print('READY', flush=True); "
                f"sys.stdin.readline(); l.release()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(REPO_ROOT),
    )
    try:
        assert holder.stdout.readline().strip() == "READY"
        contender = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); "
                    f"from main import _SingleInstanceLock; "
                    f"l = _SingleInstanceLock({lock_name!r}); "
                    f"assert l.acquire(wait_ms=150) is False"
                ),
            ],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
        )
        assert contender.returncode == 0, contender.stderr
    finally:
        holder.stdin.write("\n")
        holder.stdin.flush()
        holder.wait(timeout=5)


# ── CfgParse.write_many & 修订号 ──

def test_cfg_parse_write_many_and_revision():
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        cfg_file = Path(td) / "batch.toml"
        cfg_file.write_text("[main]\nx = 1\n", encoding="utf-8")

        c = CfgParse(str(cfg_file))
        r0 = c.get_revision()
        c.write_many(
            {"main": {"x": 10, "y": 20}, "ui": {"skin": "aurora"}},
            reload_first=False,
            fsync=False,
        )
        r1 = c.get_revision()
        assert r1 > r0
        assert (c.get("main", "x"), c.get("main", "y"), c.get("ui", "skin")) == (10, 20, "aurora")

        CfgParse.clear_cache()
        c2 = CfgParse(str(cfg_file))
        assert (c2.get("main", "x"), c2.get("main", "y"), c2.get("ui", "skin")) == (10, 20, "aurora")


# ── 剪贴板 URL 提取与批量 WebVPN 转换 ──

def test_url_extract_and_clipboard_webvpn_conversion():
    from src.win_float_ball import _convert_text_urls_to_webvpn, _extract_url_from_text

    assert _extract_url_from_text("教务通知：https://jw.stu.edu.cn/index.html。") == "https://jw.stu.edu.cn/index.html"
    assert _extract_url_from_text("jw.stu.edu.cn/login") == "http://jw.stu.edu.cn/login"
    assert _extract_url_from_text("今天中午吃什么") is None
    assert _extract_url_from_text("") is None

    # 覆盖无末尾斜杠、同行多链接、标点保留及已转换链接跳过
    sample = (
        "官网 https://www.stu.edu.cn，教务 https://jw.stu.edu.cn/a，"
        "已转换 http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/x"
    )
    new_text, total, converted = _convert_text_urls_to_webvpn(sample)
    assert total == 3
    assert converted == 2
    assert "http://www-stu-edu-cn-s.webvpn.stu.edu.cn:8118/，" in new_text
    assert "http://jw-stu-edu-cn-s.webvpn.stu.edu.cn:8118/a，" in new_text
    assert "http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/x" in new_text


# ── wifi.last_error 登录诊断 ──

def test_wifi_login_last_error_diagnostics():
    import requests as req_mod

    w = wifi("", "")
    assert w.login() is False
    assert "未配置" in w.last_error

    w = wifi("24user", "pwd")
    with patch.object(
        w.session, "post", return_value=MagicMock(status_code=200, content="账户被冻结".encode("utf-8"))
    ), patch.object(w, "getState"):
        assert w.login(logout_first=False) is False
        assert "冻结" in w.last_error

    with patch.object(
        w.session, "post", return_value=MagicMock(status_code=200, content="invalid password".encode("utf-8"))
    ), patch.object(w, "getState"):
        assert w.login(logout_first=False) is False
        assert "账号或密码" in w.last_error

    with patch.object(
        w.session, "post", side_effect=req_mod.exceptions.ConnectionError("net down")
    ):
        assert w.login(logout_first=False) is False
        assert "无法连接" in w.last_error

    with patch.object(
        w.session, "post", return_value=MagicMock(status_code=200, content=b"logon success")
    ), patch.object(w, "getState"):
        assert w.login(logout_first=False) is True
        assert w.last_error == ""


# ── 实时流量采集引擎与插件流量钩子 ──

def test_traffic_formatters():
    from src.traffic_monitor import format_bytes, format_speed, format_speed_pill

    assert format_speed(0) == "0 B/s"
    assert format_speed(512) == "512 B/s"
    assert format_speed(1536) == "1.5 KB/s"
    assert format_speed(1536, compact=True) == "1.5 K/s"
    assert format_speed(200 * 1024, compact=True) == "200 K/s"
    assert format_speed(2.5 * 1024 * 1024) == "2.50 MB/s"
    assert format_speed(2.5 * 1024 * 1024, compact=True) == "2.50 M/s"
    assert format_speed(15.3 * 1024 * 1024, compact=True) == "15.3 M/s"
    assert format_speed(2.0 * 1024 ** 3, compact=True) == "2.00 G/s"

    assert format_speed_pill(0) == "0B"
    assert format_speed_pill(512) == "512B"
    assert format_speed_pill(4.2 * 1024) == "4.2K"
    assert format_speed_pill(512 * 1024) == "512K"
    assert format_speed_pill(2.5 * 1024 * 1024) == "2.5M"
    assert format_speed_pill(24 * 1024 * 1024) == "24M"
    assert format_speed_pill(1.2 * 1024 ** 3) == "1.2G"

    assert format_bytes(0) == "0 B"
    assert format_bytes(1024) == "1.0 KB"
    assert format_bytes(5 * 1024 * 1024) == "5.0 MB"
    assert format_bytes(3 * 1024 ** 3) == "3.00 GB"


def test_select_nic_rows_filters_ndis_loopback_and_virtual_adapters():
    from src.traffic_monitor import NicRow, _select_nic_rows

    rows = [
        # 真实物理网卡
        NicRow(1, "以太网", "Realtek PCIe GbE Family Controller", 6, 1, True, False, 1000, 500),
        # 附着在物理网卡上的 NDIS 过滤驱动（同流量，必须过滤）
        NicRow(2, "以太网-WFP Filter", "Realtek PCIe GbE-WFP LightWeight Filter", 6, 1, False, True, 1000, 500),
        # Mihomo / Wintun 虚拟网卡（必须过滤防止双重计数）
        NicRow(3, "Mihomo", "Meta Tunnel #2", 53, 1, False, False, 9999, 9999),
        NicRow(4, "STU-WebVPN", "Wintun Userspace Tunnel", 53, 1, True, False, 8888, 8888),
        # Loopback 与 Tunnel
        NicRow(5, "Loopback", "Software Loopback Interface", 24, 1, False, False, 500, 500),
        NicRow(6, "Teredo", "Teredo Tunneling", 131, 1, False, False, 500, 500),
        # 未连通物理网卡
        NicRow(7, "WLAN", "Intel Wi-Fi 6", 71, 2, True, False, 0, 0),
    ]
    selected = _select_nic_rows(rows)
    assert [r.luid for r in selected] == [1]

    # Tier 2 回退：当无 HardwareInterface=True 时，回退至非虚拟以太网/Wi-Fi
    fallback_rows = [
        NicRow(10, "Mihomo", "Meta Tunnel", 53, 1, False, False, 9999, 9999),
        NicRow(11, "Ethernet0", "VirtIO Network Adapter", 6, 1, False, False, 4000, 2000),
    ]
    selected_fb = _select_nic_rows(fallback_rows)
    assert [r.luid for r in selected_fb] == [11]


def test_system_traffic_sampler_per_luid_hotplug_sleep_and_reset():
    from src.traffic_monitor import NicRow, SystemTrafficSampler

    seq = [
        [NicRow(1, "以太网", "Realtek", 6, 1, True, False, 1000, 500)],
        # 1 秒后：+2048 down, +1024 up；同时热插拔新网卡 luid=2（已有 9GB 历史值，不得产生假尖峰）
        [
            NicRow(1, "以太网", "Realtek", 6, 1, True, False, 3048, 1524),
            NicRow(2, "WLAN", "Intel Wi-Fi", 71, 1, True, False, 9_000_000_000, 1_000_000_000),
        ],
        # 再过 1 秒：luid=1 +1000 down，luid=2 +500 down / +200 up
        [
            NicRow(1, "以太网", "Realtek", 6, 1, True, False, 4048, 1524),
            NicRow(2, "WLAN", "Intel Wi-Fi", 71, 1, True, False, 9_000_000_500, 1_000_000_200),
        ],
        # 休眠唤醒（dt = 30s > max_dt_sec）：安全归零不产生尖峰
        [
            NicRow(1, "以太网", "Realtek", 6, 1, True, False, 999999, 999999),
        ],
    ]
    idx = {"i": 0}

    def reader():
        r = seq[idx["i"]]
        idx["i"] += 1
        return r

    sampler = SystemTrafficSampler(reader=reader, history_len=10, max_dt_sec=10.0)

    r0, adapters0, _, _ = sampler.sample(now=100.0)
    assert r0.down_bps == 0.0 and r0.up_bps == 0.0
    assert adapters0 == ("以太网",)

    r1, adapters1, _, _ = sampler.sample(now=101.0)
    assert r1.down_bps == pytest.approx(2048.0)
    assert r1.up_bps == pytest.approx(1024.0)
    assert r1.session_down_bytes == 2048
    assert r1.session_up_bytes == 1024
    assert adapters1 == ("以太网", "WLAN")

    r2, _, _, _ = sampler.sample(now=102.0)
    assert r2.down_bps == pytest.approx(1500.0)
    assert r2.up_bps == pytest.approx(200.0)
    assert r2.session_down_bytes == 3548
    assert r2.session_up_bytes == 1224

    r3, _, _, _ = sampler.sample(now=132.0)
    assert r3.down_bps == 0.0 and r3.up_bps == 0.0

    sampler.reset_session()
    assert sampler._session_down == 0 and sampler._session_up == 0


def test_proxy_traffic_sampler_split_restart_and_disabled():
    from src.traffic_monitor import ProxyTrafficSampler

    sampler = ProxyTrafficSampler(history_len=10)

    # 未启用插件 -> None
    snap, hd, hu = sampler.sample(None, now=10.0)
    assert snap is None and hd == () and hu == ()

    # 已启用但内核未运行
    snap, _, _ = sampler.sample({"running": False, "active": False, "name": "WebVPN全局代理"}, now=11.0)
    assert snap is not None and snap.enabled is True and snap.running is False

    # 首次运行基线
    snap1, _, _ = sampler.sample(
        {
            "running": True, "active": True, "mode": "campus", "mode_label": "校内+学术",
            "proxy_up_bytes": 100, "proxy_down_bytes": 1000,
            "direct_up_bytes": 50, "direct_down_bytes": 200,
        },
        now=12.0,
    )
    assert snap1.running is True and snap1.proxy_down_bps == 0.0

    # 1 秒后增量
    snap2, _, _ = sampler.sample(
        {
            "running": True, "active": True, "mode": "campus", "mode_label": "校内+学术",
            "proxy_up_bytes": 600, "proxy_down_bytes": 5000,
            "direct_up_bytes": 150, "direct_down_bytes": 1200,
        },
        now=13.0,
    )
    assert snap2.proxy_up_bps == pytest.approx(500.0)
    assert snap2.proxy_down_bps == pytest.approx(4000.0)
    assert snap2.direct_up_bps == pytest.approx(100.0)
    assert snap2.direct_down_bps == pytest.approx(1000.0)

    # 模拟内核重启计数器归零，不应产生负速率
    snap3, _, _ = sampler.sample(
        {
            "running": True, "active": True, "mode": "campus", "mode_label": "校内+学术",
            "proxy_up_bytes": 10, "proxy_down_bytes": 20,
            "direct_up_bytes": 0, "direct_down_bytes": 0,
        },
        now=14.0,
    )
    assert snap3.proxy_up_bps == 0.0 and snap3.proxy_down_bps == 0.0


def test_plugin_manager_traffic_providers_and_webvpn_fast_path():
    from src.plugin_manager import Manager, discover_plugins

    # 验证 Manager.get_traffic_providers 仅返回实现了 get_traffic_stats 的已启用插件
    mgr = Manager.__new__(Manager)
    p_with = MagicMock()
    p_with.get_traffic_stats = lambda: {"running": False}
    p_without = object()
    mgr.plugins = [
        {"id": "WebVPN代理", "name": "WebVPN全局代理", "object": p_with},
        {"id": "OA查看", "name": "OA查看", "object": p_without},
    ]
    providers = mgr.get_traffic_providers()
    assert len(providers) == 1 and providers[0][0] == "WebVPN全局代理"

    # 验证 WebVPN代理 插件：内核未运行时绝不发起 HTTP 请求；运行且 /traffic 返回 404 时平滑回退缓存 /status
    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    rec = next(r for r in recs if r["id"] == "WebVPN代理")
    plg = rec["cls"]()
    plg._status_lock = __import__("threading").Lock()
    plg._traffic_lock = __import__("threading").Lock()
    plg._stop_requested = False
    plg.control_port = 18119
    plg._cached_status = None
    plg._traffic_http = MagicMock()

    res_stopped = plg.get_traffic_stats()
    assert res_stopped["running"] is False
    plg._traffic_http.get.assert_not_called()

    plg._cached_status = {
        "proxy_running": True,
        "config": {"mode": "campus"},
        "traffic": {"up_bytes": 321, "down_bytes": 654},
    }
    plg._traffic_http.get.return_value = MagicMock(status_code=404)
    res_fallback = plg.get_traffic_stats()
    assert res_fallback["running"] is True
    assert res_fallback["active"] is True
    assert res_fallback["proxy_up_bytes"] == 321
    assert res_fallback["proxy_down_bytes"] == 654

    plg._traffic_http.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "active": True,
            "mode": "all",
            "traffic": {
                "proxy_up_bytes": 111,
                "proxy_down_bytes": 222,
                "direct_up_bytes": 33,
                "direct_down_bytes": 44,
                "up_bytes": 144,
                "down_bytes": 266,
            },
        },
    )
    res_live = plg.get_traffic_stats()
    assert res_live["mode"] == "all"
    assert res_live["proxy_up_bytes"] == 111
    assert res_live["proxy_down_bytes"] == 222
    assert res_live["direct_up_bytes"] == 33
    assert res_live["direct_down_bytes"] == 44


def test_traffic_monitor_keeps_proxy_enabled_on_transient_provider_error():
    from unittest.mock import MagicMock
    from src.traffic_monitor import TrafficMonitor

    bad_provider = MagicMock()
    bad_provider.get_traffic_stats.side_effect = RuntimeError("transient error")
    fake_pm = MagicMock()
    fake_pm.get_traffic_providers.return_value = [("WebVPN全局代理", bad_provider)]

    mon = TrafficMonitor(plugin_manager=fake_pm)
    raw = mon._collect_proxy_raw()
    assert isinstance(raw, dict)
    assert raw["running"] is False
    assert raw["name"] == "WebVPN全局代理"


def test_plugin_manager_guide_providers_and_webvpn_auto_start(monkeypatch):
    import tempfile
    import tomlkit
    from src.plugin_manager import Manager, discover_plugins

    # 1. Manager.get_guide_providers 仅返回实现 get_guide_section 的已启用插件
    mgr = Manager.__new__(Manager)
    p_with = MagicMock()
    p_with.get_guide_section = lambda ctx: None
    p_without = object()
    mgr.plugins = [
        {"id": "WebVPN代理", "name": "WebVPN全局代理", "object": p_with},
        {"id": "OA查看", "name": "OA查看", "object": p_without},
    ]
    providers = mgr.get_guide_providers()
    assert len(providers) == 1
    assert providers[0]["id"] == "WebVPN代理"
    assert providers[0]["object"] is p_with

    # 2. WebVPN代理 插件实现 get_guide_section，且 set_auto_start 正确写入临时 config.toml
    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    rec = next(r for r in recs if r["id"] == "WebVPN代理")
    mod = rec["module"]
    plg = rec["cls"]()
    assert callable(getattr(plg, "get_guide_section", None))

    with tempfile.TemporaryDirectory() as td:
        temp_cfg = Path(td) / "config.toml"
        monkeypatch.setattr(mod, "PLUGIN_CFG", temp_cfg)

        ok, msg = plg.set_auto_start(False)
        assert ok is True and "关闭" in msg
        assert plg.auto_start is False
        data = tomlkit.loads(temp_cfg.read_text(encoding="utf-8"))
        assert data["proxy"]["auto_start"] is False

        ok2, msg2 = plg.set_auto_start(True)
        assert ok2 is True and "开启" in msg2
        assert plg.auto_start is True
        data2 = tomlkit.loads(temp_cfg.read_text(encoding="utf-8"))
        assert data2["proxy"]["auto_start"] is True


def test_format_bytes_compact_and_proxy_switch_states():
    from src.traffic_monitor import ProxyTrafficSampler, format_bytes

    assert format_bytes(0, compact=True) == "0B"
    assert format_bytes(512, compact=True) == "512B"
    assert format_bytes(4 * 1024 + 205, compact=True) == "4.2K"
    assert format_bytes(256 * 1024, compact=True) == "256K"
    assert format_bytes(12.3 * 1024 * 1024, compact=True) == "12.3M"
    assert format_bytes(256 * 1024 * 1024, compact=True) == "256M"
    assert format_bytes(1.25 * 1024**3, compact=True) == "1.25G"
    assert format_bytes(12.3 * 1024**3, compact=True) == "12.3G"
    assert format_bytes(256 * 1024**3, compact=True) == "256G"
    assert format_bytes(1.5 * 1024**4, compact=True) == "1.50T"
    # 默认 compact=False 保持兼容
    assert format_bytes(1024) == "1.0 KB"

    sampler = ProxyTrafficSampler(history_len=6)
    snap, _, _ = sampler.sample(
        {
            "running": True,
            "active": True,
            "mode": "all",
            "mode_label": "全局模式",
            "proxy_up_bytes": 100,
            "proxy_down_bytes": 200,
            "proxy_running": True,
            "system_proxy_active": True,
            "system_proxy_occupied": False,
            "system_proxy_external": "",
            "tun_enabled": True,
            "tun_running": False,
            "clash_bridge_active": True,
            "tun_standby_for_clash": True,
            "direct_passthrough": False,
        },
        now=10.0,
    )
    assert snap is not None
    assert snap.proxy_running is True
    assert snap.system_proxy_active is True
    assert snap.tun_enabled is True
    assert snap.tun_running is False
    assert snap.clash_bridge_active is True
    assert snap.tun_standby_for_clash is True
    assert snap.direct_passthrough is False

    # 兼容旧快照未携带新字段时的回退逻辑
    snap_legacy, _, _ = sampler.sample(
        {"running": True, "active": True, "mode": "campus", "proxy_up_bytes": 100, "proxy_down_bytes": 200},
        now=11.0,
    )
    assert snap_legacy is not None
    assert snap_legacy.proxy_running is True
    assert snap_legacy.system_proxy_active is False
    assert snap_legacy.tun_enabled is False
    assert snap_legacy.direct_passthrough is True


def test_webvpn_plugin_control_proxy_and_traffic_switch_fields(monkeypatch):
    from src.plugin_manager import Manager, discover_plugins

    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    rec = next(r for r in recs if r["id"] == "WebVPN代理")
    mod = rec["module"]
    plg = rec["cls"]()
    plg._status_lock = __import__("threading").Lock()
    plg._traffic_lock = __import__("threading").Lock()
    plg._stop_requested = False
    plg._quick_action_busy = False
    plg.control_port = 18119
    plg.api = MagicMock()
    plg._traffic_http = MagicMock()

    # 1. get_traffic_stats：即使 cached 尚记录 system_proxy_active=True，当实时 /traffic 返回 proxy_running=False 时应同步收敛为 False
    plg._cached_status = {
        "proxy_running": True,
        "system_proxy_active": True,
        "system_proxy_occupied": False,
        "config": {"mode": "campus", "tun_enabled": True, "direct_passthrough": True},
        "tun_status": {"running": False, "standby_for_clash": True},
        "traffic": {"up_bytes": 10, "down_bytes": 20},
    }
    plg._traffic_http.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "active": True,
            "mode": "all",
            "proxy_running": False,
            "clash_bridge_active": True,
            "tun_running": False,
            "direct_passthrough": False,
            "traffic": {"proxy_up_bytes": 1, "proxy_down_bytes": 2},
        },
    )
    stats = plg.get_traffic_stats()
    assert stats["proxy_running"] is False
    assert stats["system_proxy_active"] is False
    assert stats["clash_bridge_active"] is True
    assert stats["tun_enabled"] is True
    assert stats["tun_standby_for_clash"] is True
    assert stats["direct_passthrough"] is False

    # 当 /traffic 未返回 direct_passthrough（兼容旧版内核）时，回退读取 cached config
    plg._traffic_http.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "active": True,
            "mode": "campus",
            "proxy_running": True,
            "traffic": {"proxy_up_bytes": 1, "proxy_down_bytes": 2},
        },
    )
    stats_fallback = plg.get_traffic_stats()
    assert stats_fallback["direct_passthrough"] is True

    # 2. control_proxy 与 Manager.control_proxy / has_proxy_controller
    def _sync_run_bg(fn, name, callback=None, log_level=None):
        try:
            res = fn()
        except Exception as e:
            res = e
        if callable(callback):
            callback(res)

    monkeypatch.setattr(mod, "_run_bg", _sync_run_bg)

    plg.set_mode = MagicMock(return_value=(True, "已切换为 全局模式"))
    plg.update_settings = MagicMock(return_value=(True, "设置已更新"))
    plg.start_daemon = MagicMock(return_value=(True, "已启动"))
    plg.stop_daemon = MagicMock(return_value=(True, "代理内核已停止"))
    plg.is_admin = MagicMock(return_value=False)

    mgr = Manager.__new__(Manager)
    mgr.plugins = [{"id": "WebVPN代理", "name": "WebVPN全局代理", "object": plg}]
    assert mgr.has_proxy_controller() is True

    results = []
    assert mgr.control_proxy("set_mode", "invalid", on_done=lambda ok, m: results.append((ok, m))) is False
    assert mgr.control_proxy("set_mode", "all", on_done=lambda ok, m: results.append((ok, m))) is True
    plg.set_mode.assert_called_with("all")
    assert results[-1][0] is True

    assert mgr.control_proxy("set_proxy_enabled", False) is True
    plg.update_settings.assert_called_with({"proxy_enabled": False})

    # 开启系统代理应自动附带 proxy_enabled=True，避免本地代理未开时报错
    assert mgr.control_proxy("set_system_proxy", True) is True
    plg.update_settings.assert_called_with({"proxy_enabled": True, "system_proxy": True})
    assert mgr.control_proxy("set_system_proxy", False) is True
    plg.update_settings.assert_called_with({"system_proxy": False})

    # 非管理员开启 TUN：取消确认弹窗应返回 False 且不调用 update_settings
    plg.update_settings.reset_mock()
    monkeypatch.setattr(mod.FramelessDialog, "show_confirm", staticmethod(lambda *a, **k: False))
    assert mgr.control_proxy("set_tun_enabled", True) is False
    plg.update_settings.assert_not_called()

    # 确认弹窗后调用 update_settings({'tun_enabled': True})
    monkeypatch.setattr(mod.FramelessDialog, "show_confirm", staticmethod(lambda *a, **k: True))
    assert mgr.control_proxy("set_tun_enabled", True) is True
    plg.update_settings.assert_called_with({"tun_enabled": True})

    # 允许直连透传开关
    assert mgr.control_proxy("set_direct_passthrough", False) is True
    plg.update_settings.assert_called_with({"direct_passthrough": False})
    assert mgr.control_proxy("set_direct_passthrough", True) is True
    plg.update_settings.assert_called_with({"direct_passthrough": True})

    # 启动/停止内核
    assert mgr.control_proxy("start_daemon", True) is True
    plg.start_daemon.assert_called_once()
    assert mgr.control_proxy("stop_daemon", False) is True
    plg.stop_daemon.assert_called_once()

    # 打开 WebVPN 控制面板（control_proxy('open_panel') 与浮卡快捷入口 get_popover_shortcuts）
    plg.on_setting = MagicMock()
    open_res = []
    assert mgr.control_proxy("open_panel", on_done=lambda ok, m: open_res.append((ok, m))) is True
    plg.on_setting.assert_called_once()
    assert open_res == [(True, "")]

    shortcuts = mgr.get_popover_shortcuts()
    assert len(shortcuts) == 1
    assert shortcuts[0]["id"] == "webvpn_proxy_panel"
    assert shortcuts[0]["label"] == "WebVPN 控制面板"
    assert "运行中" in shortcuts[0]["tooltip"]
    shortcuts[0]["callback"]()
    assert plg.on_setting.call_count == 2


def test_webvpn_status_resilience_concurrency_and_traffic_recovery(monkeypatch):
    """验证 fetch_status 并发锁保护、瞬态超时/连接重置容错与 get_traffic_stats 状态收敛恢复。"""
    import threading
    import time
    from http.client import RemoteDisconnected
    import requests
    from src.plugin_manager import Manager, discover_plugins

    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    rec = next(r for r in recs if r["id"] == "WebVPN代理")
    plg = rec["cls"]()
    plg.api = MagicMock()
    plg.control_port = 18119
    plg._status_lock = threading.Lock()
    plg._traffic_lock = threading.Lock()
    plg._http_lock = threading.RLock()
    plg._http_close_pending = False
    plg._traffic_close_pending = False
    plg._stop_requested = False
    plg._cached_status = None
    plg._proc = None
    plg._http = MagicMock()
    plg._traffic_http = MagicMock()
    plg._ensure_env_switch_attrs()

    # 1. fetch_status：首次 ReadTimeout 保留缓存，连续两次 ReadTimeout 才清空
    ok_status = {
        "proxy_running": True,
        "system_proxy_active": True,
        "system_proxy_occupied": False,
        "system_proxy_external": "",
        "config": {"mode": "campus", "tun_enabled": False, "direct_passthrough": True},
        "tun_status": {"running": False, "standby_for_clash": False, "desired_enabled": False},
        "traffic": {"proxy_up_bytes": 10, "proxy_down_bytes": 20},
    }
    plg._http.get.return_value = MagicMock(status_code=200, json=lambda: ok_status)
    assert plg.fetch_status() == ok_status

    plg._http.get.side_effect = requests.exceptions.ReadTimeout("slow netsh")
    assert plg.fetch_status() == ok_status
    assert plg.get_cached_status() == ok_status
    assert plg.fetch_status() is None
    assert plg.get_cached_status() is None

    # 2. RemoteDisconnected 自动携带 Connection: close 重试一次成功
    call_kwargs = []

    def _flaky_get(url, **kwargs):
        call_kwargs.append(dict(kwargs))
        if len(call_kwargs) == 1:
            raise requests.exceptions.ConnectionError(RemoteDisconnected("closed"))
        return MagicMock(status_code=200, json=lambda: ok_status)

    plg._http.get.side_effect = _flaky_get
    assert plg.fetch_status() == ok_status
    assert len(call_kwargs) == 2
    assert call_kwargs[1].get("headers", {}).get("Connection") == "close"

    # 3. ConnectionRefusedError 立即判定离线并清缓存
    plg._http.get.side_effect = requests.exceptions.ConnectionError(
        ConnectionRefusedError(10061, "connection refused")
    )
    assert plg.fetch_status() is None
    assert plg.get_cached_status() is None

    # 4. 并发锁保护：先发起的慢失败请求不得在释放锁后覆盖后完成的成功缓存
    slow_entered = threading.Event()
    slow_release = threading.Event()

    def _slow_then_fast(url, **kwargs):
        if not slow_entered.is_set():
            slow_entered.set()
            slow_release.wait(timeout=1.5)
            raise requests.exceptions.ConnectionError("old fail")
        return MagicMock(status_code=200, json=lambda: ok_status)

    plg._http.get.side_effect = _slow_then_fast
    t_slow = threading.Thread(target=plg.fetch_status, daemon=True)
    t_slow.start()
    assert slow_entered.wait(timeout=1.0)
    t_fast = threading.Thread(target=plg.fetch_status, daemon=True)
    t_fast.start()
    time.sleep(0.05)
    slow_release.set()
    t_slow.join(timeout=2.0)
    t_fast.join(timeout=2.0)
    assert plg.get_cached_status() == ok_status

    # 5. get_traffic_stats：受管进程存活但缓存为空时可从 /traffic 恢复，并触发去抖复同步
    resync_calls = []
    plg._trigger_status_resync = lambda delay_ms=0, **kw: resync_calls.append(delay_ms)
    notify_calls = []
    plg._notify_host_proxy_changed = lambda: notify_calls.append(True)

    plg._set_cached_status(None)
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None
    plg._proc = fake_proc
    plg._starting_daemon = False
    plg._traffic_http.get.side_effect = None
    plg._traffic_http.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "active": True,
            "mode": "all",
            "proxy_running": True,
            "tun_running": True,
            "tun_standby_for_clash": False,
            "traffic": {"proxy_up_bytes": 50, "proxy_down_bytes": 100},
        },
    )
    recovered = plg.get_traffic_stats()
    assert recovered["running"] is True
    assert recovered["tun_running"] is True
    assert recovered["tun_standby_for_clash"] is False
    assert resync_calls == [0]

    # 6. tun_running=True 时清除过期的 standby_for_clash，且字段漂移触发复同步
    resync_calls.clear()
    plg._set_cached_status({
        "proxy_running": False,
        "system_proxy_active": False,
        "config": {"mode": "campus", "tun_enabled": True, "direct_passthrough": True},
        "tun_status": {"running": False, "standby_for_clash": True, "desired_enabled": True},
    })
    stats_drift = plg.get_traffic_stats()
    assert stats_drift["tun_running"] is True
    assert stats_drift["tun_standby_for_clash"] is False
    assert stats_drift["mode"] == "all"
    assert resync_calls == [0]

    # 7. get_traffic_stats：遇 ConnectionRefusedError 立即收敛为未运行并清缓存
    plg._traffic_http.get.side_effect = requests.exceptions.ConnectionError(
        ConnectionRefusedError(10061, "refused")
    )
    stats_dead = plg.get_traffic_stats()
    assert stats_dead["running"] is False
    assert plg.get_cached_status() is None
    assert len(notify_calls) == 1

    # 8. get_traffic_stats：连续两次 ReadTimeout 才判定离线
    plg._set_cached_status(ok_status)
    plg._traffic_fail_count = 0
    notify_calls.clear()
    plg._traffic_http.get.side_effect = requests.exceptions.ReadTimeout("timeout")
    assert plg.get_traffic_stats()["running"] is True
    assert plg.get_cached_status() == ok_status
    assert plg.get_traffic_stats()["running"] is False
    assert plg.get_cached_status() is None
    assert len(notify_calls) == 1

    # 9. get_cached_proxy_panel_state 与 Manager.get_proxy_panel_state
    plg._set_cached_status({
        "proxy_running": False,
        "system_proxy_active": False,
        "config": {"mode": "all", "tun_enabled": True, "direct_passthrough": False},
        "tun_status": {"running": False, "standby_for_clash": True, "desired_enabled": True},
        "clash_bridge_active": False,
    })
    mgr = Manager.__new__(Manager)
    mgr.plugins = [{"id": "WebVPN代理", "name": "WebVPN全局代理", "object": plg}]
    panel_st = mgr.get_proxy_panel_state()
    assert panel_st is not None
    assert panel_st["running"] is True
    assert panel_st["tun_standby_for_clash"] is True
    assert panel_st["tun_running"] is False
    assert panel_st["direct_passthrough"] is False

    plg._set_cached_status(None)
    stopped_st = mgr.get_proxy_panel_state()
    assert stopped_st is not None and stopped_st["running"] is False


def test_single_instance_wake_event_and_legacy_pipe_cross_process():
    """验证 Win32 命名事件与重叠兼容管道跨进程唤醒毫秒级返回且退出无阻塞。"""
    import time

    pid = os.getpid()
    ev_name = f"Local\\ToudaWiFiFloat_PytestWake_{pid}"
    pipe_name = f"ToudaWiFiFloat_PytestPipe_{pid}"

    server = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                f"import sys, time; sys.path.insert(0, {str(REPO_ROOT)!r}); "
                f"from main import _SingleInstanceWakeServer; "
                f"hits = []; "
                f"srv = _SingleInstanceWakeServer(lambda: (hits.append(time.monotonic()), print('WAKE:' + str(len(hits)), flush=True)), event_name={ev_name!r}, pipe_name={pipe_name!r}); "
                f"assert srv.start(); "
                f"print('READY', flush=True); "
                f"sys.stdin.readline(); "
                f"t0 = time.perf_counter(); srv.stop(timeout=0.3); "
                f"print(f'STOPPED:{{(time.perf_counter()-t0)*1000:.1f}}', flush=True)"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(REPO_ROOT),
    )
    try:
        assert server.stdout.readline().strip() == "READY"

        # 1. 首选命名事件路径连续唤醒 3 次
        for i in range(1, 4):
            t0 = time.perf_counter()
            res = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); "
                        f"from main import _notify_existing_instance; "
                        f"assert _notify_existing_instance(server_name={pipe_name!r}, event_name={ev_name!r}) is True"
                    ),
                ],
                capture_output=True,
                text=True,
                cwd=str(REPO_ROOT),
                timeout=5,
            )
            assert res.returncode == 0, res.stderr
            assert server.stdout.readline().strip() == f"WAKE:{i}"
            assert (time.perf_counter() - t0) < 3.0

        # 2. 旧版命名管道兼容回退路径（指定不存在事件名强制走管道）
        res_pipe = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    f"import sys; sys.path.insert(0, {str(REPO_ROOT)!r}); "
                    f"from main import _notify_existing_instance; "
                    f"assert _notify_existing_instance(server_name={pipe_name!r}, event_name='Local\\\\ToudaMissing_{pid}') is True"
                ),
            ],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            timeout=5,
        )
        assert res_pipe.returncode == 0, res_pipe.stderr
        assert server.stdout.readline().strip() == "WAKE:4"

        # 3. stop() 必须快速干净退出
        server.stdin.write("\n")
        server.stdin.flush()
        stopped_line = server.stdout.readline().strip()
        assert stopped_line.startswith("STOPPED:"), stopped_line
        stop_ms = float(stopped_line.split(":")[1])
        assert stop_ms < 250.0, f"wake server stop too slow: {stop_ms:.1f}ms"
        server.wait(timeout=5)
        assert server.returncode == 0
    finally:
        if server.poll() is None:
            server.kill()
            server.wait(timeout=5)



