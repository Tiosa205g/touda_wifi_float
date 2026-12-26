"""OA 与 邮箱插件单元测试：富文本二维码渲染、HTTPS→HTTP 回退、令牌按账号隔离、401 重试与批量操作"""

import base64
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
import requests
from PySide6.QtCore import QUrl
from PySide6.QtGui import QColor, QImage, QTextDocument
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))

from plugin_sdk import (
    RichHtmlBrowser,
    prepare_rich_html,
    sanitize_filename,
    unique_path,
)


ASSISTANT_DIR = PLUGINS_DIR / "汕大助手"
if str(ASSISTANT_DIR) not in sys.path:
    sys.path.insert(0, str(ASSISTANT_DIR))

from stu_assistant_core import mail_module as mail_mod, oa_module as oa_mod


def _load_assistant_plugin_mod():
    spec = importlib.util.spec_from_file_location(
        "test_stu_assistant_main",
        str(ASSISTANT_DIR / "main.py"),
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


assistant_mod = _load_assistant_plugin_mod()


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_png_bytes(w: int = 130, h: int = 130) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice

    img = QImage(w, h, QImage.Format_ARGB32)
    img.fill(QColor(20, 20, 20))
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    assert img.save(buf, "PNG")
    return bytes(buf.data())


# ── plugin_sdk: 文件名清理 & 富文本 HTML / 二维码 ──

def test_sanitize_filename_and_unique_path():
    assert sanitize_filename('a/b\\c:d*e?f"g<h>i|j.pdf') == "c_d_e_f_g_h_i_j.pdf"
    assert sanitize_filename("   ...  ", fallback="att.bin") == "att.bin"

    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        p1 = unique_path(base, "image001.png")
        assert p1.name == "image001.png"
        p1.write_bytes(b"1")
        p2 = unique_path(base, "image001.png")
        assert p2.name == "image001 (1).png"
        p2.write_bytes(b"2")
        p3 = unique_path(base, "image001.png")
        assert p3.name == "image001 (2).png"


def test_prepare_rich_html_extracts_qr_base64_and_clamps_wide_elements(qapp):
    png_bytes = _make_png_bytes(130, 130)
    b64 = base64.b64encode(png_bytes).decode()
    # 模拟 OA docid=48643 的真实结构：980px 外层表格 + 130x130 base64 二维码 + 800px 超宽图片
    raw_html = (
        '<table align="center" width="980"><tr><td width="950">'
        f'<p><img height="130" src="data:image/png;base64,{b64[:40]}\n{b64[40:]}" width="130" /></p>'
        '<p><img src="/weaver/weaver.homepage.HomepageCreateImage?fileid=54793" '
        'style="height: 533px; width: 800px" /></p>'
        "</td></tr></table>"
    )
    res_map = {}
    prepared = prepare_rich_html(raw_html, base_url="http://oa.stu.edu.cn/", inline_res=res_map)

    # 1) base64 二维码被提取到 res_map 且保留 130px 原尺寸
    assert "inline-data://img-0" in prepared
    assert res_map["inline-data://img-0"] == png_bytes
    assert 'width="130"' in prepared

    # 2) 相对路径已补全为完整 OA URL，且 800px 超宽样式被剥离
    assert "http://oa.stu.edu.cn/weaver/weaver.homepage.HomepageCreateImage?fileid=54793" in prepared
    assert "800px" not in prepared

    # 3) 980px 外层表格转为 100%，950px td 固定宽度被清理
    assert 'width="980"' not in prepared
    assert 'width="950"' not in prepared
    assert 'width="100%"' in prepared


def test_rich_html_browser_renders_qr_and_keeps_query_keys_distinct(qapp):
    qr_bytes = _make_png_bytes(130, 130)
    b64 = base64.b64encode(qr_bytes).decode()
    browser = RichHtmlBrowser(base_url="http://oa.stu.edu.cn/")
    browser.resize(620, 420)
    browser.show_content(
        f'<p>扫码报名</p><p><img width="130" height="130" src="data:image/png;base64,{b64}" /></p>'
    )

    loaded = browser.loadResource(QTextDocument.ImageResource, QUrl("inline-data://img-0"))
    assert isinstance(loaded, QImage)
    assert not loaded.isNull()
    assert loaded.width() == 130 and loaded.height() == 130

    # 不同 query 的 OA 图片链接不能在缓存键中互相覆盖
    k1 = browser._norm_key("http://oa.stu.edu.cn/weaver/img?fileid=1")
    k2 = browser._norm_key("http://oa.stu.edu.cn/weaver/img?fileid=2")
    assert k1 != k2
    browser.close()


# ── OA 插件：详情解析、HTTPS→HTTP 探测与下载失败恢复 ──

def test_oa_parse_detail_preserves_qr_and_strips_empty_attachments():
    raw_doc = """
    <html><body><span id="spanContent">
    <html><head><title>测试通知标题</title></head><body>
    <table width="980"><tr><td>
    <p>活动通知正文</p>
    <p><img width="130" height="130" src="data:image/png;base64,iVBORw0KGgo=" /></p>
    <p><img src="http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/weaver/weaver.homepage.HomepageCreateImage?fileid=99" /></p>
    <p>相关附件：<Table width='100%' class='viewform'>
    <input type=hidden name=accessorynum value='0'>
    </Table></p>
    </td></tr></table><hr />
    </body></html></span></body></html>
    """
    detail = oa_mod.OAClient._parse_detail(raw_doc, 48643)
    assert detail["docid"] == 48643
    assert detail["title"] == "测试通知标题"
    assert detail["attachments"] == []
    assert "data:image/png;base64,iVBORw0KGgo=" in detail["html"]
    # WebVPN 改写过的图片域名必须还原为标准 OA 地址
    assert "http://oa.stu.edu.cn/weaver/weaver.homepage.HomepageCreateImage?fileid=99" in detail["html"]
    assert "webvpn.stu.edu.cn" not in detail["html"]
    # 无附件时也要把空“相关附件”块剔除干净
    assert "相关附件" not in detail["html"]
    assert "相关附件" not in detail["text"]


def test_oa_resolve_open_url_https_fallback_to_http():
    client = oa_mod.OAClient(webvpn=None)

    # 1) HTTPS 返回 502 → 回退 HTTP
    fake_502 = MagicMock(status_code=502, url="https://oa.stu.edu.cn/page")
    with patch("requests.Session.head", return_value=fake_502):
        url, scheme = client.resolve_open_url(48643, use_vpn=False)
    assert scheme == "http"
    assert url == oa_mod.OA_DETAIL_FMT.format(48643)

    # 2) HTTPS 抛出 SSLError → 回退 HTTP
    with patch("requests.Session.head", side_effect=requests.exceptions.SSLError("bad cert")):
        url, scheme = client.resolve_open_url(48643, use_vpn=False)
    assert scheme == "http"
    assert url.startswith("http://oa.stu.edu.cn/")

    # 3) HTTPS 返回 200 → 使用 HTTPS
    https_target = oa_mod.OA_DETAIL_HTTPS_FMT.format(48643)
    fake_200 = MagicMock(status_code=200, url=https_target)
    with patch("requests.Session.head", return_value=fake_200):
        url, scheme = client.resolve_open_url(48643, use_vpn=False)
    assert scheme == "https"
    assert url == https_target

    # 4) WebVPN 模式：HTTPS -s 返回 502 → 回退 HTTP 的 WebVPN 地址
    fake_vpn = MagicMock()
    fake_vpn.twfid = "fake_twfid"
    fake_vpn.create_url.side_effect = lambda u: f"https://webvpn.stu.edu.cn/go?u={u}"
    vpn_client = oa_mod.OAClient(webvpn=fake_vpn)
    with patch.object(vpn_client, "probe_https_accessible", return_value=False):
        url, scheme = vpn_client.resolve_open_url(48643, use_vpn=True)
    assert scheme == "http"
    assert oa_mod.OA_DETAIL_FMT.format(48643) in url
    vpn_client.close()
    client.close()


def _parse_sfcommon_url_params(url: str) -> dict[str, str]:
    from urllib.parse import unquote, urlsplit

    query = urlsplit(url).query
    params: dict[str, str] = {}
    if not query:
        return params
    for token in query.split("&"):
        parts = token.split("=")
        key = unquote(parts[0])
        val = "" if len(parts) < 2 else unquote(parts[1])
        params[key] = val
    return params


def test_oa_resolve_open_url_webvpn_preserves_detail_query_params():
    from src.touda import webvpn as WebVPN

    saved = (WebVPN._name, WebVPN._password, WebVPN._key, WebVPN._twfid)
    vpn_client = None
    try:
        wv = WebVPN("u", "p", "k", twfid="demo_twfid")
        vpn_client = oa_mod.OAClient(webvpn=wv)
        with patch.object(wv, "autoLogin", return_value=True), patch.object(
            wv, "getState", return_value=True
        ):
            # HTTP 回退
            with patch.object(vpn_client, "probe_https_accessible", return_value=False):
                url, scheme = vpn_client.resolve_open_url(48868, use_vpn=True)
            assert scheme == "http"
            assert url.startswith("https://webvpn.stu.edu.cn/portal/shortcut.html?")
            raw_query = url.split("?", 1)[1]
            assert len(raw_query.split("&")) == 2
            params = _parse_sfcommon_url_params(url)
            assert set(params.keys()) == {"twfid", "url"}
            assert params["twfid"] == "demo_twfid"
            assert (
                params["url"]
                == "http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/page/maint/template/news/"
                "newstemplateprotal.jsp?templatetype=1&templateid=3&docid=48868"
            )

            # HTTPS (-s) 可达
            with patch.object(vpn_client, "probe_https_accessible", return_value=True):
                url_s, scheme_s = vpn_client.resolve_open_url(48868, use_vpn=True)
            assert scheme_s == "https"
            params_s = _parse_sfcommon_url_params(url_s)
            assert set(params_s.keys()) == {"twfid", "url"}
            assert (
                params_s["url"]
                == "http://oa-stu-edu-cn-s.webvpn.stu.edu.cn:8118/page/maint/template/news/"
                "newstemplateprotal.jsp?templatetype=1&templateid=3&docid=48868"
            )

            # 正文内链（含多个 query 参数与 fragment）
            body_link = (
                "http://oa.stu.edu.cn/weaver/weaver.file.FileDownload"
                "?fileid=77&download=1&requestid=0#top"
            )
            with patch.object(vpn_client, "probe_https_accessible", return_value=False):
                body_vpn_url, body_scheme = vpn_client.resolve_open_url(body_link, use_vpn=True)
            assert body_scheme == "http"
            b_params = _parse_sfcommon_url_params(body_vpn_url)
            assert set(b_params.keys()) == {"twfid", "url"}
            assert (
                b_params["url"]
                == "http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/weaver/weaver.file.FileDownload"
                "?fileid=77&download=1&requestid=0#top"
            )
    finally:
        if vpn_client is not None:
            vpn_client.close()
        WebVPN._name, WebVPN._password, WebVPN._key, WebVPN._twfid = saved


def test_oa_detail_dialog_reenables_download_button_on_error(qapp):
    fake_plugin = MagicMock()
    fake_plugin.get_cached_detail.return_value = {
        "docid": 48643,
        "title": "测试标题",
        "html": "<p>正文</p>",
        "text": "正文",
        "attachments": [{"fileid": 77, "filename": "a.pdf", "url": "http://oa.stu.edu.cn/f"}],
    }
    fake_plugin.client = oa_mod.OAClient()
    dlg = oa_mod.NoticeDetailDialog(fake_plugin, {"docid": 48643})
    btn = MagicMock()
    dlg._dl_state[77] = {"btn": btn, "path": "C:/tmp/a.pdf"}
    dlg._on_dl_done(77, RuntimeError("network down"))
    btn.setEnabled.assert_called_once_with(True)
    assert 77 not in dlg._dl_state
    dlg.close()
    fake_plugin.client.close()


# ── 邮箱插件：按账号隔离令牌、401 重试、$batch 全部已读与 UI 状态 ──

def test_mail_token_cache_isolated_by_account():
    mail_mod._TOKEN_CACHE.clear()
    exp_future = 4102444800.0  # 2100-01-01
    with mail_mod._TOKEN_LOCK:
        mail_mod._TOKEN_CACHE[("graph", "a@stu.edu.cn")] = ("tok_a", exp_future)
        mail_mod._TOKEN_CACHE[("graph", "b@stu.edu.cn")] = ("tok_b", exp_future)

    tok_a = mail_mod._acquire_token("graph", mail_mod.SCOPE_GRAPH, "A@stu.edu.cn", "p1")
    tok_b = mail_mod._acquire_token("graph", mail_mod.SCOPE_GRAPH, "b@stu.edu.cn", "p2")
    assert tok_a == "tok_a"
    assert tok_b == "tok_b"
    assert mail_mod._refresh_cfg_key("rest", "a@stu.edu.cn") != mail_mod._refresh_cfg_key("rest", "b@stu.edu.cn")
    mail_mod._TOKEN_CACHE.clear()


def test_mail_graph_401_invalidates_and_retries_once():
    mail_mod._TOKEN_CACHE.clear()
    client = mail_mod.MailClient("24sanzhang@stu.edu.cn", "secret")
    tokens = iter(["expired_tok", "fresh_tok"])
    calls = []

    def fake_request(self_sess, method, url, **kwargs):
        auth = kwargs["headers"]["Authorization"]
        calls.append(auth)
        if auth == "Bearer expired_tok":
            return MagicMock(status_code=401, text="Unauthorized")
        return MagicMock(status_code=200, json=lambda: {"unreadItemCount": 5})

    with patch.object(client, "_graph_token", side_effect=lambda: next(tokens)), patch(
        "requests.Session.request", new=fake_request
    ):
        assert client.count_unseen() == 5

    assert calls == ["Bearer expired_tok", "Bearer fresh_tok"]
    mail_mod._close_http_sessions()


def test_mail_mark_all_read_uses_batch_and_falls_back():
    client = mail_mod.MailClient("24sanzhang@stu.edu.cn", "secret")
    patched_fallback = []

    with patch.object(
        client,
        "_graph_get",
        return_value={"value": [{"id": "m1"}, {"id": "m2"}, {"id": "m3"}]},
    ), patch.object(
        client,
        "_batch_mark_read",
        return_value=(2, ["m3"]),
    ), patch.object(
        client,
        "_graph_patch",
        side_effect=lambda path, payload: patched_fallback.append((path, payload)),
    ):
        count = client.mark_all_read(folder="inbox")

    assert count == 3
    assert patched_fallback == [("/me/messages/m3", {"isRead": True})]


def test_mail_compose_attachments_clear_and_reply_quote(qapp):
    fake_plugin = MagicMock()
    fake_plugin.list_accounts.return_value = [
        {"idx": 0, "name": "24sanzhang", "email": "24sanzhang@stu.edu.cn"}
    ]
    fake_plugin.get_email_address.return_value = "24sanzhang@stu.edu.cn"

    dlg = mail_mod.ComposeDialog(
        fake_plugin,
        to="23sili@stu.edu.cn",
        cc="22wangwu@stu.edu.cn",
        subject="Re: 测试主题",
        body="正文",
    )
    assert dlg.edit_to.text() == "23sili@stu.edu.cn"
    assert dlg.edit_cc.text() == "22wangwu@stu.edu.cn"
    assert dlg.btn_clear_att.isEnabled() is False

    dlg.attachments.append("C:/tmp/a.txt")
    dlg._refresh_att_ui()
    assert dlg.btn_clear_att.isEnabled() is True
    dlg._clear_attachments()
    assert dlg.attachments == []
    assert dlg.btn_clear_att.isEnabled() is False
    dlg.close()

    quoted = mail_mod.InboxDialog._quote_body({
        "from": "Alice <alice@stu.edu.cn>",
        "date": "2026-12-07 10:00",
        "subject": "会议通知",
        "text": "请准时参会",
    })
    assert "Alice <alice@stu.edu.cn>" in quoted
    assert "请准时参会" in quoted


def test_prepare_rich_html_promotes_css_img_size_and_drops_tracking_pixel(qapp):
    raw_html = (
        '<p><img src="https://example.com/logo.png" style="width:143px; height:40px; display:block"></p>'
        '<p><img src="https://example.com/icon.png" style="width:24px; height:24px">'
        '<img src="https://example.com/maxw.png" style="width:100%; max-width:32px"></p>'
        '<img src="https://example.com/track.gif" style="width:1px; height:1px; display:none">'
    )
    prepared = prepare_rich_html(raw_html)
    assert 'width="143" height="40"' in prepared
    assert 'width="24" height="24"' in prepared
    assert 'width="32"' in prepared
    assert "track.gif" not in prepared

    # 验证异步图片到达后 _do_relayout 不会抛 AttributeError 且正确更新文档布局
    b = RichHtmlBrowser()
    b.resize(500, 300)
    b.show()
    b.show_content('<p>A</p><p><img src="https://example.com/icon.png" style="width:24px; height:24px"></p><p>B</p>')
    b._put_res("https://example.com/icon.png", _make_png_bytes(140, 140))
    b._do_relayout()
    qapp.processEvents()
    # 按 24px 渲染而非 140px 原图，总文档高度应远小于 140px + 文字高度
    assert b.document().size().height() < 120
    b.close()


def test_frameless_dialog_resizable_maximize_and_edge_hit(qapp):
    from PySide6.QtCore import QPoint
    from ui.components.frameless_dialog import FramelessDialog

    dlg = FramelessDialog(resizable=True)
    dlg.fit_initial_size(700, 500, min_w=480, min_h=360)
    dlg.show()
    qapp.processEvents()

    assert dlg._max_btn is not None
    assert dlg._is_maximized is False

    # 命中右下角边缘应识别为 se 缩放方向
    outer_br = dlg._outer.geometry().bottomRight()
    assert dlg._hit_resize_edges(QPoint(outer_br.x() - 2, outer_br.y() - 2)) == "se"

    # 切换最大化与还原
    dlg.toggle_maximize()
    assert dlg._is_maximized is True
    assert dlg._max_btn.is_maximized is True
    assert dlg._max_btn.toolTip() == "还原"
    dlg.toggle_maximize()
    assert dlg._is_maximized is False
    assert dlg._max_btn.is_maximized is False
    assert dlg._max_btn.toolTip() == "最大化"
    dlg.close()


def test_inbox_search_enter_does_not_trigger_compose(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeyEvent

    fake_plugin = MagicMock()
    with patch.object(mail_mod, "run_bg", lambda *a, **kw: None):
        dlg = mail_mod.InboxDialog(fake_plugin)
        dlg.show()
        qapp.processEvents()

        # 所有工具栏按钮不应是 default / autoDefault
        assert dlg.btn_compose.isDefault() is False
        assert dlg.btn_compose.autoDefault() is False

        dlg.edit_search.setFocus()
        dlg.edit_search.setText("期末")
        ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key_Return, Qt.NoModifier)
        qapp.sendEvent(dlg.edit_search, ev)
        qapp.processEvents()

        assert dlg._search_query == "期末"
        fake_plugin.show_compose.assert_not_called()
        dlg.close()


def test_oa_and_mail_dialogs_never_clip_or_squish_at_init_or_min_size(qapp):
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QLineEdit, QWidget
    from qfluentwidgets import ComboBox

    with tempfile.TemporaryDirectory() as td:
        oa_cfg = Path(td) / "oa.toml"
        mail_cfg = Path(td) / "mail.toml"
        fake_oa = MagicMock()
        fake_oa.client = oa_mod.OAClient()
        fake_oa.get_cached_detail.return_value = {
            "docid": 48643,
            "title": "测试通知标题",
            "html": "<p>正文内容</p>",
            "text": "正文内容",
            "attachments": [{"fileid": 1, "filename": "附件.pdf", "url": "http://oa.stu.edu.cn/1"}],
        }
        fake_mail = MagicMock()
        fake_mail.list_accounts.return_value = [
            {"idx": 0, "name": "24sanzhang", "email": "24sanzhang@stu.edu.cn"}
        ]
        fake_mail.get_email_address.return_value = "24sanzhang@stu.edu.cn"

        def _assert_no_clip_or_squish(dlg):
            dlg.show()
            qapp.processEvents()
            outer_r = dlg._outer.rect()
            for w in dlg._outer.findChildren(QWidget):
                if not w.isVisible() or w is dlg._outer:
                    continue
                if isinstance(w, (QAbstractButton, QComboBox, QLineEdit)):
                    pos = w.mapTo(dlg._outer, w.rect().topLeft())
                    br = w.mapTo(dlg._outer, w.rect().bottomRight())
                    assert pos.x() >= -1 and pos.y() >= -1
                    assert br.x() <= outer_r.right() + 1 and br.y() <= outer_r.bottom() + 1
                    mh = w.minimumSizeHint()
                    assert w.height() >= mh.height() - 2
                    if isinstance(w, QAbstractButton) and not isinstance(w, ComboBox):
                        assert w.width() >= mh.width() - 2
                    else:
                        assert w.width() >= max(w.minimumWidth(), 60)

        with patch.object(oa_mod, "PLUGIN_CFG", oa_cfg), patch.object(
            mail_mod, "PLUGIN_CFG", mail_cfg
        ), patch.object(oa_mod, "run_bg", lambda *a, **kw: None), patch.object(
            mail_mod, "run_bg", lambda *a, **kw: None
        ), patch("stu_assistant_core.service_module.run_bg", lambda *a, **kw: None), patch(
            "stu_assistant_core.power_module.run_bg", lambda *a, **kw: None
        ), patch(
            "stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None
        ), patch(
            "stu_assistant_core.mystu_module.run_bg", lambda *a, **kw: None
        ):
            from stu_assistant_core.panel import StuAssistantWindow

            fake_assistant = assistant_mod.Plugin()
            fake_assistant.api = MagicMock()
            fake_assistant.api.parent = MagicMock()
            fake_assistant.api.pm = MagicMock()
            fake_assistant.sdk = MagicMock()
            fake_assistant.oa_client = fake_oa.client
            fake_assistant.service_client = MagicMock()
            fake_assistant.power_client = MagicMock()
            fake_assistant._oa_new_count = 0
            fake_assistant._mail_unread = 0
            fake_assistant._service_login_cache = {"name": "24sanzhang", "ok": True, "ts": 9e18}
            fake_assistant._power_cache = None
            fake_assistant._panel_win = None
            fake_assistant._compose_dlgs = []
            fake_assistant._disabled = False
            fake_assistant.list_accounts = fake_mail.list_accounts
            fake_assistant.get_email_address = fake_mail.get_email_address

            win = StuAssistantWindow(fake_assistant, initial_module="oa")
            try:
                for mod_key in ("oa", "mail", "service", "power", "settings"):
                    win.switch_to_module(mod_key)
                    _assert_no_clip_or_squish(win)
                    win.resize(win.minimumWidth(), win.minimumHeight())
                    _assert_no_clip_or_squish(win)
            finally:
                win.close()

            for dlg in (
                oa_mod.NoticeDetailDialog(fake_oa, {"docid": 48643, "title": "标题"}),
                mail_mod.ComposeDialog(fake_mail),
            ):
                _assert_no_clip_or_squish(dlg)
                if getattr(dlg, "_resizable", False):
                    dlg.resize(dlg.minimumWidth(), dlg.minimumHeight())
                    _assert_no_clip_or_squish(dlg)
                dlg.close()

        fake_oa.client.close()


def test_rich_html_browser_blocks_unc_sync_io_and_rewrites_protocol_relative(qapp):
    import time

    raw_html = (
        '<link rel="stylesheet" href="//10.255.255.1/share/style.css">'
        '<p>通知内容</p>'
        '<img src="//10.255.255.1/share/logo.png">'
        '<img src="\\\\10.255.255.1\\share\\unc.png">'
    )
    prepared = prepare_rich_html(raw_html)
    assert "https://10.255.255.1/share/logo.png" in prepared
    assert "<link" not in prepared.lower()

    # 绝不能因 UNC / 协议相对路径在 Windows 上同步阻塞主线程
    b = RichHtmlBrowser()
    b.resize(500, 300)
    b.show()
    t0 = time.perf_counter()
    b.show_content(raw_html)
    qapp.processEvents()
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0, f"RichHtmlBrowser blocked UI thread for {elapsed:.2f}s"
    placeholder = b.loadResource(QTextDocument.ImageResource, QUrl("//10.255.255.1/share/unc.png"))
    assert isinstance(placeholder, QImage) and placeholder.width() == 1 and placeholder.height() == 1
    b.close()


def test_mail_mark_read_and_close_non_modal_inbox_clears_ref_without_crash(qapp):
    from src.win_float_ball import FloatBall, MyRoundMenu

    fb = FloatBall.__new__(FloatBall)
    fb._cached_menu = None
    parent_menu = MyRoundMenu("插件")
    sub = MyRoundMenu("汕大邮箱助手", parent=parent_menu)
    parent_menu.addMenu(sub)

    plugin = assistant_mod.Plugin()
    plugin.api = MagicMock()
    plugin.api.parent = MagicMock()
    plugin.api.parent._refresh_dynamic_menus.side_effect = (
        lambda force=False: fb._clear_menu_for_rebuild(parent_menu)
    )
    plugin.api.pm = MagicMock()
    plugin.sdk = MagicMock()
    plugin._oa_new_count = 0
    plugin._mail_unread = 1
    plugin._power_cache = None
    plugin._service_login_cache = {"name": None, "ok": False, "ts": 0.0}
    plugin._panel_win = None
    plugin._compose_dlgs = []

    with patch.object(mail_mod, "run_bg", lambda *a, **kw: None):
        plugin.show_panel("mail")
        win = plugin._panel_win
        assert win is not None
        assert win.isModal() is False
        dlg = win.get_page("mail")
        assert dlg is not None

        dlg._on_loaded({
            "items": [{
                "uid": "m1",
                "subject": "未读测试邮件",
                "from": "Alice <alice@stu.edu.cn>",
                "to": "me@stu.edu.cn",
                "date": "2026-12-08 10:00",
                "seen": False,
                "has_attachments": False,
            }],
            "page": 1,
            "total_pages": 1,
            "total": 1,
            "unseen": 1,
            "folder": "inbox",
            "search": "",
        })
        qapp.processEvents()
        dlg.mark_read()
        assert plugin._mail_unread == 0
        plugin.api.parent._refresh_dynamic_menus.assert_called()

        win.reject()
        qapp.processEvents()
        assert dlg._closed is True
        assert plugin._panel_win is None
    parent_menu.close()


def test_run_bg_never_drops_fast_callbacks(qapp):
    import time
    from src.touda import run_bg

    results = []
    total = 25

    for i in range(total):
        if i % 2 == 0:
            run_bg(lambda v=i: v, "fast_ok", lambda r: results.append(r), log_level=None)
        else:
            def _boom(v=i):
                raise RuntimeError(f"err-{v}")
            run_bg(_boom, "fast_err", lambda r: results.append(r), log_level=None)

    deadline = time.monotonic() + 5.0
    while len(results) < total and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.01)

    assert len(results) == total
    assert sum(1 for r in results if isinstance(r, int)) == (total + 1) // 2
    assert sum(1 for r in results if isinstance(r, RuntimeError)) == total // 2


def test_oa_viewer_auto_pagesize_follows_window_resize_and_keeps_anchor(qapp):
    with tempfile.TemporaryDirectory() as td:
        oa_cfg = Path(td) / "oa.toml"
        # 模拟旧版配置：已存 pagesize = 20 但无 auto_pagesize 键，仍应默认启用随窗口自适应
        oa_cfg.write_text("[oa]\npagesize = 20\n", encoding="utf-8")

        fetch_calls = []

        def fake_run_bg(job, name, callback, **kwargs):
            res = job()
            callback(res)

        def fake_fetch_page(page, fwdw, pagesize):
            fetch_calls.append((page, fwdw, pagesize))
            total = 200
            start = (page - 1) * pagesize
            rows = [
                {
                    "docid": 50000 - (start + i),
                    "title": f"通知 {start + i}",
                    "dept": "教务处",
                    "date": "2026-12-09",
                }
                for i in range(min(pagesize, max(0, total - start)))
            ]
            return {
                "rows": rows,
                "total_count": total,
                "total_pages": max(1, (total + pagesize - 1) // pagesize),
                "depts": [],
            }

        fake_oa = MagicMock()
        fake_oa.client = MagicMock()
        fake_oa.client.fetch_page.side_effect = fake_fetch_page

        with patch.object(oa_mod, "PLUGIN_CFG", oa_cfg), patch.object(
            oa_mod, "run_bg", fake_run_bg
        ):
            dlg = oa_mod.NoticeViewerDialog(fake_oa)
            # show 前尚未发起请求，避免按未布局高度重复拉取
            assert fetch_calls == []

            dlg.resize(820, 620)
            dlg.show()
            qapp.processEvents()
            assert len(fetch_calls) == 1
            ps_small = fetch_calls[0][2]
            assert ps_small == oa_mod.calc_table_pagesize(dlg.table)
            assert dlg.table.rowCount() == ps_small

            # 选中第 3 条通知并拉高窗口：应自动按新高度重拉且保持当前选中项
            dlg.table.selectRow(2)
            kept_docid = dlg._selected_docid()
            dlg.resize(820, 980)
            qapp.processEvents()
            dlg._resize_timer.stop()
            dlg._on_resize_settled()
            qapp.processEvents()

            assert len(fetch_calls) == 2
            ps_large = fetch_calls[1][2]
            assert ps_large > ps_small
            assert dlg.table.rowCount() == ps_large
            assert dlg._selected_docid() == kept_docid

            # 仅调整宽度（高度不变）不应触发额外请求
            dlg.resize(1020, 980)
            qapp.processEvents()
            dlg._resize_timer.stop()
            dlg._on_resize_settled()
            assert len(fetch_calls) == 2

            # 翻到第 2 页后缩小窗口：页码应按首条索引平滑重算，不跳回第 1 页也不越界
            dlg.goto(2)
            qapp.processEvents()
            assert len(fetch_calls) == 3
            expected_first = ps_large
            dlg.resize(820, 560)
            qapp.processEvents()
            dlg._resize_timer.stop()
            dlg._on_resize_settled()
            qapp.processEvents()

            assert len(fetch_calls) == 4
            page_after, _, ps_shrunk = fetch_calls[3]
            assert ps_shrunk < ps_large
            assert page_after == expected_first // ps_shrunk + 1

            # 设置页默认选中「自动（随窗口）」，切为固定条数后不再随缩放重载
            from stu_assistant_core.settings_module import AssistantSettingsPage

            sdlg = AssistantSettingsPage(fake_oa)
            assert sdlg.cmbOaPagesize.currentIndex() == 0
            idx_50 = next(i for i in range(sdlg.cmbOaPagesize.count()) if sdlg.cmbOaPagesize.itemData(i) == 50)
            sdlg.cmbOaPagesize.setCurrentIndex(idx_50)
            sdlg._on_save()
            sdlg.close()
            assert oa_mod._is_auto_pagesize() is False
            assert oa_mod._get_pagesize() == 50

            count_before = len(fetch_calls)
            dlg.resize(820, 920)
            qapp.processEvents()
            dlg._on_resize_settled()
            assert len(fetch_calls) == count_before

            dlg.close()


def test_mail_inbox_auto_pagesize_follows_window_resize_and_preserves_reading_item(qapp):
    with tempfile.TemporaryDirectory() as td:
        mail_cfg = Path(td) / "mail.toml"
        mail_cfg.write_text("[mail]\npagesize = 20\n", encoding="utf-8")

        list_calls = []

        def fake_run_bg(job, name, callback, **kwargs):
            if name == "mail_list":
                callback(job())

        def fake_list_messages(page, pagesize, folder="inbox", search=""):
            list_calls.append((page, pagesize, folder, search))
            total = 120
            start = (page - 1) * pagesize
            items = [
                {
                    "uid": f"m{start + i}",
                    "subject": f"邮件主题 {start + i}",
                    "from": f"user{i}@stu.edu.cn",
                    "to": "me@stu.edu.cn",
                    "date": "2026-12-09 10:00",
                    "seen": True,
                    "has_attachments": False,
                }
                for i in range(min(pagesize, max(0, total - start)))
            ]
            return {
                "items": items,
                "page": page,
                "total_pages": max(1, (total + pagesize - 1) // pagesize),
                "total": total,
                "unseen": 0,
                "folder": folder,
                "search": search,
            }

        fake_client = MagicMock()
        fake_client.list_messages.side_effect = fake_list_messages
        fake_mail = MagicMock()
        fake_mail.make_client.return_value = fake_client

        with patch.object(mail_mod, "PLUGIN_CFG", mail_cfg), patch.object(
            mail_mod, "run_bg", fake_run_bg
        ):
            dlg = mail_mod.InboxDialog(fake_mail)
            assert list_calls == []

            dlg.resize(1100, 620)
            dlg.show()
            qapp.processEvents()
            assert len(list_calls) == 1
            ps_small = list_calls[0][1]
            assert ps_small == mail_mod.calc_table_pagesize(dlg.table)
            assert dlg.table.rowCount() == ps_small

            # 选中第 4 封邮件后放大窗口：重载后应继续高亮该邮件，不重新拉正文也不跳回第 1 行
            dlg.table.selectRow(3)
            assert dlg._selected_uid() == "m3"
            with patch.object(dlg, "_open_uid") as mock_open:
                dlg.resize(1100, 960)
                qapp.processEvents()
                dlg._resize_timer.stop()
                dlg._on_resize_settled()
                qapp.processEvents()

            assert len(list_calls) == 2
            ps_large = list_calls[1][1]
            assert ps_large > ps_small
            assert dlg.table.rowCount() == ps_large
            assert dlg._selected_uid() == "m3"
            mock_open.assert_not_called()

            # 仅改宽度不触发重载
            dlg.resize(1280, 960)
            qapp.processEvents()
            dlg._resize_timer.stop()
            dlg._on_resize_settled()
            assert len(list_calls) == 2

            # 设置页默认「自动（随窗口）」，可切换固定封数
            from stu_assistant_core.settings_module import AssistantSettingsPage

            sdlg = AssistantSettingsPage(fake_mail)
            assert sdlg.cmbMailPagesize.currentIndex() == 0
            idx_15 = next(i for i in range(sdlg.cmbMailPagesize.count()) if sdlg.cmbMailPagesize.itemData(i) == 15)
            sdlg.cmbMailPagesize.setCurrentIndex(idx_15)
            sdlg._on_save()
            sdlg.close()
            assert mail_mod._is_auto_pagesize() is False
            assert mail_mod._get_pagesize() == 15

            dlg.close()


def test_oa_match_notice_rows_multi_keyword_and_date_span():
    rows = [
        {"docid": 50001, "title": "关于2026年寒假放假安排的通知", "dept": "党政办公室", "date": "2026-12-09"},
        {"docid": 49500, "title": "2026年秋季奖学金评审公示", "dept": "学生处", "date": "2026-10-15"},
        {"docid": 48200, "title": "关于CET四六级考试报名的通知", "dept": "教务处", "date": "2026-06-08"},
    ]
    # 跨字段空格多关键词 AND 匹配 + 大小写不敏感 + docid 匹配
    assert [r["docid"] for r in oa_mod._match_notice_rows(rows, "学生处 奖学金")] == [49500]
    assert [r["docid"] for r in oa_mod._match_notice_rows(rows, "cet 教务处")] == [48200]
    assert [r["docid"] for r in oa_mod._match_notice_rows(rows, "48200")] == [48200]
    assert oa_mod._match_notice_rows(rows, "教务处 奖学金") == []
    assert oa_mod._rows_date_span(rows) == "2026-06-08 ~ 2026-12-09"
    assert oa_mod._rows_date_span([rows[0]]) == "2026-12-09"


def test_oa_cross_page_search_cache_expand_pagination_and_mark_read(qapp):
    from collections import OrderedDict
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QLineEdit, QWidget
    from qfluentwidgets import ComboBox

    with tempfile.TemporaryDirectory() as td:
        oa_cfg = Path(td) / "oa.toml"
        # 构造 4500 条历史通知，跨页搜索目标分布在第 1800 条、第 2600 条等远超第 1 页的位置
        all_rows = []
        for i in range(4500):
            docid = 60000 - i
            dept = "教务处" if i % 3 == 0 else "学生处"
            if i in (5, 1800, 1805, 1810, 1815, 1820, 1825, 1830, 1835, 1840, 1845, 1850, 1855, 1860, 1865, 1870, 1875, 1880, 1885, 1890, 1895):
                title = f"奖学金专项通知 #{i}"
            elif i == 2600:
                title = "更早年度奖学金补充通知"
            else:
                title = f"日常公告 #{i}"
            day = f"2026-{12 - min(i // 400, 11):02d}-{(28 - (i % 28)):02d}"
            all_rows.append({"docid": docid, "title": title, "dept": dept, "date": day})

        dept_rows = [r for r in all_rows if r["dept"] == "教务处"]
        fetch_calls = []

        def fake_run_bg(job, name, callback, **kwargs):
            callback(job())

        def fake_fetch_page(page, fwdw, pagesize):
            fetch_calls.append((page, fwdw, pagesize))
            src = dept_rows if fwdw == "10" else all_rows
            start = (page - 1) * pagesize
            chunk = src[start:start + pagesize]
            return {
                "rows": chunk,
                "total_count": len(src),
                "total_pages": max(1, (len(src) + pagesize - 1) // pagesize),
                "depts": [("-1", "全部"), ("10", "教务处")],
            }

        fake_oa = MagicMock()
        fake_oa.client = MagicMock()
        fake_oa.client.fetch_page.side_effect = fake_fetch_page
        fake_oa._search_cache = OrderedDict()

        with patch.object(oa_mod, "PLUGIN_CFG", oa_cfg), patch.object(
            oa_mod, "run_bg", fake_run_bg
        ):
            dlg = oa_mod.NoticeViewerDialog(fake_oa)
            dlg.resize(820, 620)
            dlg.show()
            qapp.processEvents()
            assert len(fetch_calls) == 1  # 初始加载第 1 页

            # 1) 输入「奖学金」触发跨页搜索（默认近 2000 条 = 2 批 × 1000）
            dlg.edit_filter.setText("奖学金")
            dlg._on_search_trigger()
            qapp.processEvents()

            assert dlg.search_bar.isVisible() is True
            assert dlg.btn_expand.isVisible() is True
            assert dlg.btn_stop.isVisible() is False
            # 命中 21 条（含第 1800..1895 条），不含第 2600 条
            assert len(dlg._search_matches) == 21
            assert any(r["docid"] == 60000 - 1800 for r in dlg._search_matches)
            assert not any(r["docid"] == 60000 - 2600 for r in dlg._search_matches)
            search_calls_after_first = len(fetch_calls)
            assert search_calls_after_first == 3  # 1 初始页 + 2 批搜索

            # 2) 搜索结果内本地翻页（第 2 页）与改查同一缓存内其他词均不应触发网络请求
            assert dlg.btn_next.isEnabled() is True
            dlg.goto(2)
            qapp.processEvents()
            assert dlg._search_page == 2
            assert len(fetch_calls) == search_calls_after_first

            dlg.edit_filter.setText("教务处 奖学金")
            qapp.processEvents()
            assert len(fetch_calls) == search_calls_after_first
            assert all(r["dept"] == "教务处" for r in dlg._search_matches)

            # 3) 点「搜更早 +2000」扩展到 4000 条，命中第 2600 条
            dlg.edit_filter.setText("奖学金")
            qapp.processEvents()
            dlg._on_expand_search()
            qapp.processEvents()
            assert len(dlg._search_matches) == 22
            assert any(r["docid"] == 60000 - 2600 for r in dlg._search_matches)
            assert len(fetch_calls) == search_calls_after_first + 2  # 第 3、4 批

            # 4) 最小内容区尺寸（640x460）下展开搜索控制条不得裁剪或挤压控件
            dlg.resize(640, 460)
            qapp.processEvents()
            outer_r = dlg.rect()
            for w in dlg.findChildren(QWidget):
                if not w.isVisible() or w is dlg:
                    continue
                if isinstance(w, (QAbstractButton, QComboBox, QLineEdit)):
                    pos = w.mapTo(dlg, w.rect().topLeft())
                    br = w.mapTo(dlg, w.rect().bottomRight())
                    assert pos.x() >= -1 and pos.y() >= -1
                    assert br.x() <= outer_r.right() + 1 and br.y() <= outer_r.bottom() + 1
                    if isinstance(w, QAbstractButton) and not isinstance(w, ComboBox):
                        assert w.width() >= w.minimumSizeHint().width() - 2

            # 5) 搜索模式下「当前页已读」只标中当前页命中的未读，不推进水位误标其他未读通知
            oa_mod._set_watermark(60000 - 10)  # docid 59991..60000 为未读，其中仅 i=5 (59995) 命中「奖学金」
            dlg._watermark = 60000 - 10
            dlg.mark_page_read()
            assert oa_mod._get_watermark() == 60000 - 10  # 水位未推进
            assert oa_mod._is_read(60000 - 5) is True     # 命中的未读已标已读
            assert oa_mod._is_read(60000 - 1) is False    # 未命中的其他新通知仍为未读

            # 5b) 搜索模式下「全部已读」将全部通知（含未命中的）标为已读且不展示水位/docid 提示
            dlg.mark_all_read()
            assert oa_mod._get_watermark() == 60000
            assert oa_mod._is_read(60000 - 1) is True
            assert oa_mod._load_read_set() == set()
            assert "已全部标为已读" in dlg.status_label.text()
            assert "水位" not in dlg.status_label.text()
            assert "docid=" not in dlg.status_label.text()

            # 6) 切换发布单位「教务处」：搜索该单位历史（1500 条 < 2000，2 批即搜完 exhausted=True）
            dlg.combo_dept.setCurrentIndex(1)
            qapp.processEvents()
            assert dlg._fwdw == "10"
            assert dlg.btn_expand.isVisible() is False  # 已搜完全部，自动隐藏「搜更早」
            assert all(r["dept"] == "教务处" for r in dlg._search_matches)

            # 7) 清空搜索词后自动退出搜索模式，并重载当前单位第 1 页
            calls_before_clear = len(fetch_calls)
            dlg.edit_filter.clear()
            qapp.processEvents()
            assert dlg.search_bar.isVisible() is False
            assert len(fetch_calls) == calls_before_clear + 1
            assert fetch_calls[-1][1] == "10"

            dlg.close()

            # 8) 重新打开对话框复用 Plugin._search_cache：搜「全部」近 2000 条 0 次额外搜索请求
            dlg2 = oa_mod.NoticeViewerDialog(fake_oa)
            dlg2.show()
            qapp.processEvents()
            calls_before_reopen_search = len(fetch_calls)
            dlg2.edit_filter.setText("更早年度奖学金")
            dlg2._on_search_trigger()
            qapp.processEvents()
            assert len(fetch_calls) == calls_before_reopen_search  # 完全命中共享缓存
            assert [r["docid"] for r in dlg2._search_matches] == [60000 - 2600]

            # 9) 切换为「仅当前页」后持久化设置且仅过滤当前页
            cur_page_idx = [v for v, _ in oa_mod.SEARCH_SCOPES].index(-1)
            dlg2.combo_scope.setCurrentIndex(cur_page_idx)
            qapp.processEvents()
            assert oa_mod._get_search_scope() == -1
            assert dlg2.table.rowCount() == 0  # 第 2600 条不在第 1 页内
            dlg2.close()


def test_oa_cross_page_search_stop_mid_scan_keeps_partial_results(qapp):
    with tempfile.TemporaryDirectory() as td:
        oa_cfg = Path(td) / "oa.toml"
        pending_jobs = []

        def queued_run_bg(job, name, callback, **kwargs):
            if name == "oa_notice":
                callback(job())
            else:
                pending_jobs.append((job, callback))

        def fake_fetch_page(page, fwdw, pagesize):
            start = (page - 1) * pagesize
            rows = [
                {
                    "docid": 80000 - (start + i),
                    "title": f"目标通知 {start + i}" if (start + i) in (500, 1500) else f"普通 {start + i}",
                    "dept": "教务处",
                    "date": "2026-11-01",
                }
                for i in range(pagesize)
            ]
            return {
                "rows": rows,
                "total_count": 10000,
                "total_pages": max(1, 10000 // pagesize),
                "depts": [],
            }

        fake_oa = MagicMock()
        fake_oa.client = MagicMock()
        fake_oa.client.fetch_page.side_effect = fake_fetch_page

        with patch.object(oa_mod, "PLUGIN_CFG", oa_cfg), patch.object(
            oa_mod, "run_bg", queued_run_bg
        ):
            dlg = oa_mod.NoticeViewerDialog(fake_oa)
            dlg.show()
            qapp.processEvents()

            dlg.edit_filter.setText("目标通知")
            dlg._on_search_trigger()
            qapp.processEvents()
            assert dlg._searching is True
            assert dlg.btn_stop.isVisible() is True
            assert len(pending_jobs) == 1

            # 第 1 批返回（1000 条），命中第 500 条，同时排队第 2 批
            job1, cb1 = pending_jobs.pop(0)
            cb1(job1())
            qapp.processEvents()
            assert dlg._searching is True
            assert [r["docid"] for r in dlg._search_matches] == [80000 - 500]
            assert len(pending_jobs) == 1

            # 用户点击「停止」：保留已命中结果，后续滞后回调不再推进搜索
            dlg._on_stop_search()
            qapp.processEvents()
            assert dlg._searching is False
            assert dlg.btn_stop.isVisible() is False
            assert dlg.btn_expand.isVisible() is True
            assert [r["docid"] for r in dlg._search_matches] == [80000 - 500]
            assert "已暂停搜索" in dlg.status_label.text()

            # 第 2 批晚到回调不应重新启动搜索或打断暂停态
            job2, cb2 = pending_jobs.pop(0)
            cb2(job2())
            qapp.processEvents()
            assert dlg._searching is False
            assert len(pending_jobs) == 0
            dlg.close()


def test_oa_resize_during_search_then_clear_syncs_browse_row_count(qapp):
    with tempfile.TemporaryDirectory() as td:
        oa_cfg = Path(td) / "oa.toml"
        fetch_calls = []

        def fake_run_bg(job, name, callback, **kwargs):
            callback(job())

        def fake_fetch_page(page, fwdw, pagesize):
            fetch_calls.append((page, fwdw, pagesize))
            total = 2500
            start = (page - 1) * pagesize
            rows = [
                {
                    "docid": 90000 - (start + i),
                    "title": f"奖学金通知 {start + i}" if (start + i) % 5 == 0 else f"公告 {start + i}",
                    "dept": "教务处",
                    "date": "2026-12-09",
                }
                for i in range(min(pagesize, max(0, total - start)))
            ]
            return {
                "rows": rows,
                "total_count": total,
                "total_pages": max(1, (total + pagesize - 1) // pagesize),
                "depts": [],
            }

        fake_oa = MagicMock()
        fake_oa.client = MagicMock()
        fake_oa.client.fetch_page.side_effect = fake_fetch_page

        with patch.object(oa_mod, "PLUGIN_CFG", oa_cfg), patch.object(
            oa_mod, "run_bg", fake_run_bg
        ):
            dlg = oa_mod.NoticeViewerDialog(fake_oa)
            dlg.resize(820, 620)
            dlg.show()
            qapp.processEvents()

            ps_small = dlg.table.rowCount()
            assert ps_small == oa_mod.calc_table_pagesize(dlg.table)

            # 1) 未改变窗口大小：搜索后清空关键词，条数保持原样且不触发额外常规分页请求
            dlg.edit_filter.setText("奖学金")
            dlg._on_search_trigger()
            qapp.processEvents()
            calls_before_clear = len(fetch_calls)
            dlg.edit_filter.clear()
            qapp.processEvents()
            assert len(fetch_calls) == calls_before_clear
            assert dlg.table.rowCount() == ps_small

            # 2) 搜索期间拉高窗口，再清空关键词：常规列表条数必须同步为大窗口条数
            dlg.edit_filter.setText("奖学金")
            dlg._on_search_trigger()
            qapp.processEvents()
            dlg.resize(820, 980)
            qapp.processEvents()
            dlg._resize_timer.stop()
            dlg._on_resize_settled()
            qapp.processEvents()

            dlg.edit_filter.clear()
            qapp.processEvents()
            ps_large = oa_mod.calc_table_pagesize(dlg.table)
            assert ps_large > ps_small
            assert dlg.table.rowCount() == ps_large
            assert dlg._pagesize == ps_large
            assert dlg._browse_pagesize == ps_large

            # 3) 搜索期间缩小窗口（甚至在防抖定时器未触发时立即清空关键词）：同样必须同步为小窗口条数
            dlg.edit_filter.setText("奖学金")
            dlg._on_search_trigger()
            qapp.processEvents()
            dlg.resize(820, 520)
            qapp.processEvents()
            dlg.edit_filter.clear()
            qapp.processEvents()
            ps_shrunk = oa_mod.calc_table_pagesize(dlg.table)
            assert ps_shrunk < ps_large
            assert dlg.table.rowCount() == ps_shrunk
            assert dlg._pagesize == ps_shrunk
            assert dlg._browse_pagesize == ps_shrunk

            dlg.close()


def test_oa_mark_page_read_and_mark_all_read_across_pages_and_depts(qapp):
    with tempfile.TemporaryDirectory() as td:
        oa_cfg = Path(td) / "oa.toml"
        all_rows = [
            {
                "docid": 70060 - i,
                "title": f"测试通知 #{i}",
                "dept": "教务处" if i % 2 == 0 else "学生处",
                "date": "2026-12-20",
            }
            for i in range(60)
        ]
        dept_rows = [r for r in all_rows if r["dept"] == "教务处"]
        fetch_calls = []
        fail_global = {"enabled": False}

        def fake_run_bg(job, name, callback, **kwargs):
            try:
                callback(job())
            except Exception as e:
                callback(e)

        def fake_fetch_page(page, fwdw, pagesize):
            fetch_calls.append((page, fwdw, pagesize))
            if fail_global["enabled"] and page == 1 and fwdw == "-1":
                raise RuntimeError("network offline")
            src = dept_rows if fwdw == "10" else all_rows
            start = (page - 1) * pagesize
            chunk = src[start:start + pagesize]
            return {
                "rows": chunk,
                "total_count": len(src),
                "total_pages": max(1, (len(src) + pagesize - 1) // pagesize),
                "depts": [("-1", "全部"), ("10", "教务处")],
            }

        fake_oa = MagicMock()
        fake_oa.client = MagicMock()
        fake_oa.client.fetch_page.side_effect = fake_fetch_page

        with patch.object(oa_mod, "PLUGIN_CFG", oa_cfg), patch.object(
            oa_mod, "run_bg", fake_run_bg
        ):
            oa_mod._cfg_obj().write_many(
                {"oa": {"auto_pagesize": False, "pagesize": 20, "watermark_docid": 70000}},
                reload_first=False,
            )
            dlg = oa_mod.OAPageWidget(fake_oa)
            dlg.resize(900, 620)
            dlg.show()
            qapp.processEvents()

            # 第 1 页（70060..70041）点击「当前页已读」：只标第 1 页，水位不变，第 2 页仍未读
            dlg.mark_page_read()
            assert oa_mod._get_watermark() == 70000
            assert all(oa_mod._is_read(70060 - i) for i in range(20))
            assert all(not oa_mod._is_read(70060 - i) for i in range(20, 60))
            assert "当前页 20 条" in dlg.status_label.text()
            assert "水位" not in dlg.status_label.text()
            assert "docid=" not in dlg.status_label.text()

            # 翻到第 2 页（70040..70021）点击「当前页已读」：第 3 页仍未读
            dlg.goto(2)
            qapp.processEvents()
            dlg.mark_page_read()
            assert oa_mod._get_watermark() == 70000
            assert all(oa_mod._is_read(70060 - i) for i in range(40))
            assert all(not oa_mod._is_read(70060 - i) for i in range(40, 60))

            # 在第 2 页点击「全部已读」：触发全局第 1 页拉取并全部标为已读
            calls_before = len(fetch_calls)
            fake_oa.set_new_count.reset_mock()
            dlg.mark_all_read()
            assert len(fetch_calls) == calls_before + 1
            assert fetch_calls[-1][:2] == (1, "-1")
            assert oa_mod._get_watermark() == 70060
            assert oa_mod._get_notified() == 70060
            assert oa_mod._load_read_set() == set()
            assert all(oa_mod._is_read(70060 - i) for i in range(60))
            fake_oa.set_new_count.assert_called_with(0)
            assert dlg.status_label.text() == "已全部标为已读"
            assert "水位" not in dlg.status_label.text()
            assert "docid=" not in dlg.status_label.text()

            # 在按发布单位筛选（fwdw='10'）下点击「全部已读」：仍拉取全局第 1 页覆盖所有单位新通知
            oa_mod._set_watermark(70000)
            dlg._watermark = 70000
            all_rows.insert(0, {"docid": 70099, "title": "新发布全局通知", "dept": "党政办公室", "date": "2026-12-24"})
            dlg.combo_dept.setCurrentIndex(1)
            qapp.processEvents()
            calls_before = len(fetch_calls)
            fake_oa.set_new_count.reset_mock()
            dlg.mark_all_read()
            assert fetch_calls[-1][:2] == (1, "-1")
            assert len(fetch_calls) == calls_before + 1
            assert oa_mod._get_watermark() == 70099
            assert oa_mod._get_notified() == 70099
            assert oa_mod._load_read_set() == set()
            fake_oa.set_new_count.assert_called_with(0)
            assert "水位" not in dlg.status_label.text()
            assert "docid=" not in dlg.status_label.text()

            # 网络异常时优雅回退到本地已知最大 docid 并恢复按钮启用态
            oa_mod._set_watermark(70000)
            dlg._watermark = 70000
            fail_global["enabled"] = True
            dlg.mark_all_read()
            assert dlg.btn_read.isEnabled() is True
            assert dlg.btn_read_page.isEnabled() is True
            assert oa_mod._get_watermark() == 70099
            assert "网络异常" in dlg.status_label.text()
            assert "水位" not in dlg.status_label.text()
            assert "docid=" not in dlg.status_label.text()

            dlg.close()





