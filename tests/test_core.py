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
from src.touda import GtoM, encrypt, get_data, get_vpn_url, parse_netms_flux, webvpn, wifi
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

    def fake_post(url, headers=None, data=None, timeout=None, allow_redirects=True):
        if "userflux" in url:
            return MagicMock(status_code=200, content=b"<tr> <td>\xe7\x94\xa8\xe6\x88\xb7\xe5\x90\x8d</td> <td>user_a</td>")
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

    domains = {c.domain for c in w.session.cookies}
    assert "a.stu.edu.cn" in domains
    assert ".stu.edu.cn" not in domains
    assert "netms.stu.edu.cn" not in domains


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
    sec = _extract_changelog_section("## [v1.5.0] - 2026\n- item1\n## [v1.4.0]\n- old", "v1.5.0")
    assert sec == "- item1"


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
