"""汕大服务号插件（全 Fluent 界面）解析器、HTTP 客户端与离屏 UI 单元测试。"""

import datetime
import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, setTheme
from qfluentwidgets.common.config import qconfig

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
if str(PLUGINS_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGINS_DIR))


ASSISTANT_DIR = PLUGINS_DIR / "汕大助手"
if str(ASSISTANT_DIR) not in sys.path:
    sys.path.insert(0, str(ASSISTANT_DIR))

from stu_assistant_core import service_module as wechat_mod


def _load_assistant_mod():
    spec = importlib.util.spec_from_file_location(
        "test_wechat_via_assistant_mod",
        str(ASSISTANT_DIR / "main.py"),
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


assistant_mod = _load_assistant_mod()


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_resp(
    status_code: int = 200,
    text: str = "",
    url: str = "http://wechat.stu.edu.cn/ok",
    headers: dict | None = None,
    json_data=None,
):
    r = MagicMock()
    r.status_code = status_code
    r.text = text
    r.url = url
    r.headers = headers or {}
    if json_data is not None:
        r.json.return_value = json_data
    return r


def test_parsers_smartcard_llb_vpn_and_mac():
    # 1. 一卡通余额
    bal_html = """
    <html><body>
      <div><input type="button" value="查询余额"/></div>
      <div id="page">尊敬的张三:您好您的一卡通余额是12.34元，其中上次过渡金额5.60元</div>
    </body></html>
    """
    bal = wechat_mod.parse_smartcard_balance(bal_html)
    assert bal["holder"] == "张三"
    assert bal["balance"] == pytest.approx(12.34)
    assert bal["pending"] == pytest.approx(5.60)

    # 2. 一卡通交易记录（匹配真实服务端扁平拼接文本）
    tx_html = """
    <html><body><div id="page">
    尊敬的张三:您好，以下是您的一卡通交易记录时间:2026年12月13日 07时49分:49秒   金额:-49.18元  类型:扣款   交易名称:业务前置机   备注:水电费缴款时间:2026年12月05日 14时57分:44秒   金额:50元  类型:支付宝转账   交易名称:转帐前置机
    </div></body></html>
    """
    tx = wechat_mod.parse_smartcard_transactions(tx_html)
    assert tx["count"] == 2
    assert tx["total_expense"] == pytest.approx(49.18)
    assert tx["total_income"] == pytest.approx(50.0)
    assert tx["records"][0]["time"] == "2026-12-13 07:49:49"
    assert tx["records"][0]["amount"] == pytest.approx(-49.18)
    assert tx["records"][0]["tx_type"] == "扣款"
    assert tx["records"][0]["merchant"] == "业务前置机"
    assert tx["records"][0]["remark"] == "水电费缴款"
    assert tx["records"][1]["amount_text"] == "+50.00"
    assert tx["records"][1]["remark"] == ""

    # 3. 流量包列表
    llb_html = """
    <html><body><div>
      尊敬的张三<br/>您的一卡通余额是8.50元，其中上次过渡金额0.00元<br/>
      <form id="form1" action="buy_llb" method="post">
        <label><input name="llb_type" type="radio" value="1000" /> 1000 MB, 1.00 块钱</label>
        <label><input name="llb_type" type="radio" value="4000" /> 4000 MB, 4.00 块钱</label>
      </form>
    </div></body></html>
    """
    llb = wechat_mod.parse_llb_page(llb_html)
    assert llb["balance"] == pytest.approx(8.5)
    assert len(llb["packages"]) == 2
    assert llb["packages"][0]["value"] == "1000"
    assert "4000 MB" in llb["packages"][1]["label"]

    # 4. WebVPN 状态页
    vpn_html = """
    <html><body><form method="post" action="apply_vpn.aspx?openid=abc">
      <input type="hidden" name="__VIEWSTATE" value="VS123" />
      <input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN1" />
      <input type="hidden" name="__EVENTVALIDATION" value="EV999" />
      <span id="Label1">您已申请过WEBVPN，有效期至：2027年11月01日。</span>
      <span id="Label2">您可以点击下方申请按钮重新开通、延长帐号有效期或解绑手机号。</span>
      <input type="submit" name="Button1" value="【开通、延长有效期、解绑手机号】" />
    </form></body></html>
    """
    vpn = wechat_mod.parse_vpn_status_page(vpn_html)
    assert vpn["expiry"] == "2027年11月01日"
    assert vpn["button_name"] == "Button1"
    assert vpn["hidden_fields"]["__VIEWSTATE"] == "VS123"
    assert vpn["hidden_fields"]["__EVENTVALIDATION"] == "EV999"

    # 5. MAC 规范化与公告清理
    assert wechat_mod.normalize_mac("AA-BB-CC-DD-EE-FF") == "aa:bb:cc:dd:ee:ff"
    assert wechat_mod.normalize_mac("aabbccddeeff") == "aa:bb:cc:dd:ee:ff"
    assert wechat_mod.normalize_mac("aa:bb:cc:dd:ee:ff") == "aa:bb:cc:dd:ee:ff"
    assert wechat_mod.normalize_mac("aabb.ccdd.eeff") == "aa:bb:cc:dd:ee:ff"
    assert wechat_mod.normalize_mac("zz:bb:cc:dd:ee:ff") is None
    assert wechat_mod.normalize_mac("aa:bb") is None

    notice = wechat_mod.strip_notice_html("最多4个。<br>点击：<a href='https://x'>https://x</a>")
    assert "最多4个。" in notice
    assert "<br>" not in notice and "<a" not in notice


def test_wechat_service_client_http_flows():
    client = wechat_mod.WechatServiceClient(api=None)
    calls = []

    netms_html = """
    <form method="post" action="./stu_netms.aspx?openid=oid">
      <input type="hidden" name="__VIEWSTATE" value="VS_NET" />
      <input type="hidden" name="__VIEWSTATEGENERATOR" value="GEN_NET" />
      <input type="hidden" name="__EVENTVALIDATION" value="EV_NET" />
    </form>
    """
    apply_vpn_html = """
    <form method="post" action="apply_vpn.aspx?openid=oid">
      <input type="hidden" name="__VIEWSTATE" value="VS_VPN" />
      <input type="hidden" name="__EVENTVALIDATION" value="EV_VPN" />
      <span id="Label1">您已申请过WEBVPN，有效期至：2027年11月01日。</span>
      <input type="submit" name="Button1" value="【开通、延长有效期、解绑手机号】" />
    </form>
    """
    vpn_unbind_html = """
    <form method="post" action="./vpn_unbind.aspx?openid=oid">
      <input type="hidden" name="__VIEWSTATE" value="VS_UB" />
      <input type="hidden" name="__EVENTVALIDATION" value="EV_UB" />
      <span id="Label1">请点击下方按钮进行解绑VPN动态口令</span>
      <input type="submit" name="btn_vpn_unbind" value="VPN解除绑定动态口令" />
    </form>
    """

    mac_auth_calls = [0]
    macinfo_calls = [0]

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if "smartcard/index" in url:
            return _make_resp(200, "<html>ok</html>", url=url)
        if "Smartcard_cardbalance" in url:
            return _make_resp(200, '<div id="page">尊敬的李四:您好您的一卡通余额是25.50元，其中上次过渡金额1.00元</div>', url=url)
        if "smartcard_trans_detail_result" in url:
            return _make_resp(
                200,
                '<div id="page">时间:2026年12月10日 12时00分:00秒   金额:-10元  类型:扣款   交易名称:食堂</div>',
                url=url,
            )
        if "Smartcard_lost" in url:
            if method == "GET":
                return _make_resp(200, '<form method="post"><input name="smartcard_password"/></form>', url=url)
            return _make_resp(200, '<div id="page">挂失成功</div>', url=url)
        if "llb/list_llb" in url:
            return _make_resp(
                200,
                '<div id="page">您的一卡通余额是25.50元<label><input name="llb_type" value="1000"/>1000 MB, 1.00 块钱</label></div>',
                url=url,
            )
        if "llb/buy_llb" in url:
            return _make_resp(200, '<div id="page">购买成功</div>', url=url)
        if "stu_netms.aspx" in url:
            if method == "GET":
                return _make_resp(200, netms_html, url=url)
            data = kwargs.get("data") or {}
            if "btn_vpn" in data:
                return _make_resp(200, apply_vpn_html, url=url)
            if "btn_vpn_unbind" in data:
                return _make_resp(200, vpn_unbind_html, url="http://wechat.stu.edu.cn/wechat/stu_netms_service/vpn_unbind.aspx?openid=oid")
            if "btn_high_building_wireless" in data:
                return _make_resp(302, "", url=url, headers={"Location": "http://202.192.149.48?username=ENC123=="})
        if "apply_vpn.aspx" in url:
            return _make_resp(200, '<span id="Label1">延期成功，有效期至：2028年11月01日。</span>', url=url)
        if "vpn_unbind.aspx" in url:
            return _make_resp(200, '<span id="Label1">解绑动态口令成功</span>', url=url)
        if "/ldap/ischeckin" in url:
            mac_auth_calls[0] += 1
            return _make_resp(
                200,
                url=url,
                json_data={
                    "code": 20000,
                    "username": "24test",
                    "checkin": False,
                    "authorization": f"tok_{mac_auth_calls[0]}",
                },
            )
        if "/api/v1/notice" in url:
            return _make_resp(200, url=url, json_data={"code": "20000", "result": "最多4个<br>注意"})
        if "/api/v1/macinfo" in url:
            macinfo_calls[0] += 1
            if macinfo_calls[0] == 1:
                # 首次模拟 40001 过期，验证自动重登重试
                return _make_resp(200, url=url, json_data={"code": 40001, "message": "expired"})
            return _make_resp(
                200,
                url=url,
                json_data={"code": 20000, "data": [{"mac": "aa:bb:cc:dd:ee:ff", "remark": "笔记本", "expireTime": "2027-12-01"}]},
            )
        if "/api/v1/addMac" in url:
            return _make_resp(200, url=url, json_data={"result": True, "message": "新增成功"})
        if "/api/v1/deleteMac" in url:
            return _make_resp(200, url=url, json_data={"result": True, "message": "删除成功"})
        raise AssertionError(f"Unexpected request: {method} {url}")

    client.session.request = fake_request

    # 一卡通
    bal = client.fetch_smartcard_balance("oid")
    assert bal["balance"] == pytest.approx(25.5)
    tx = client.fetch_smartcard_transactions("oid", datetime.date(2026, 12, 1), datetime.date(2026, 12, 13))
    assert tx["count"] == 1
    ok_lost, msg_lost = client.report_smartcard_lost("oid", "123456")
    assert ok_lost is True and "成功" in msg_lost

    # 流量包
    llb = client.fetch_llb_packages("oid")
    assert len(llb["packages"]) == 1
    ok_buy, msg_buy = client.buy_llb_package("oid", "1000")
    assert ok_buy is True and "成功" in msg_buy

    # WebVPN
    vst = client.fetch_vpn_status("oid")
    assert vst["expiry"] == "2027年11月01日"
    ok_v, msg_v, parsed_v = client.apply_or_extend_vpn("oid")
    assert ok_v is True and parsed_v["expiry"] == "2028年11月01日"
    ok_ub, msg_ub = client.unbind_vpn_totp("oid")
    assert ok_ub is True and "成功" in msg_ub

    # MAC 绑定（含 40001 自动续权）
    mac_data = client.fetch_mac_data("oid")
    assert mac_auth_calls[0] == 2
    assert len(mac_data["items"]) == 1
    assert "最多4个" in mac_data["notice"]
    ok_add, _ = client.add_mac("oid", "11-22-33-44-55-66", "手机")
    assert ok_add is True
    ok_del, _ = client.delete_mac("oid", {"mac": "aa:bb:cc:dd:ee:ff", "username": "24test"})
    assert ok_del is True

    # 未绑定跳转至 open.weixin.qq.com 时抛出 WechatServiceError
    client.session.request = lambda *a, **k: _make_resp(
        200, "", url="https://open.weixin.qq.com/connect/oauth2/authorize"
    )
    with pytest.raises(wechat_mod.WechatServiceError):
        client.fetch_smartcard_balance("oid")


def test_wechat_service_fluent_dialog_and_menu(qapp, monkeypatch):
    def _sync_run_bg(fn, name, callback=None, log_level=None):
        try:
            res = fn()
        except Exception as e:
            res = e
        if callable(callback):
            callback(res)

    monkeypatch.setattr(wechat_mod, "run_bg", _sync_run_bg)

    fake_api = MagicMock()
    fake_api.CFG_DIR = ""
    fake_api.MAIN_CFG = ""
    fake_api.wifi.name = "24test"
    fake_api.wifi.password = "secret"
    fake_api.webvpn.name = ""
    fake_api.webvpn.password = ""
    fake_api.logger = MagicMock()
    fake_api.parent = MagicMock()

    plg = assistant_mod.Plugin()
    plg.api = fake_api
    plg.api.pm = MagicMock()
    plg.sdk = wechat_mod.SDK(fake_api, wechat_mod.PLUGIN_NAME)
    plg.service_client = MagicMock()
    plg.client = plg.service_client
    plg.session = MagicMock()
    plg._service_login_cache = {"name": "24test", "ok": True, "ts": 9e18}
    plg._login_cache = plg._service_login_cache
    plg._oa_new_count = 0
    plg._mail_unread = 0
    plg._power_cache = None
    plg._disabled = False
    plg._panel_win = None

    plg.client.check_login.return_value = True
    plg.client.fetch_smartcard_balance.return_value = {
        "holder": "测试同学",
        "balance": 18.88,
        "pending": 2.00,
        "raw_text": "",
    }
    plg.client.fetch_smartcard_transactions.return_value = {
        "records": [
            {
                "time": "2026-12-12 12:00:00",
                "amount": -12.5,
                "amount_text": "-12.50",
                "tx_type": "扣款",
                "merchant": "食堂",
                "remark": "午餐",
            }
        ],
        "count": 1,
        "total_expense": 12.5,
        "total_income": 0.0,
        "raw_text": "",
    }
    plg.client.fetch_llb_packages.return_value = {
        "holder": "测试同学",
        "balance": 18.88,
        "pending": 2.00,
        "packages": [
            {"value": "1000", "label": "1000 MB, 1.00 块钱"},
            {"value": "2000", "label": "2000 MB, 2.00 块钱"},
        ],
        "raw_text": "",
    }
    plg.client.fetch_vpn_status.return_value = {
        "status_text": "您已申请过WEBVPN，有效期至：2027年11月01日。",
        "expiry": "2027年11月01日",
        "hints": ["点击申请按钮可延长有效期"],
        "button_name": "Button1",
        "button_value": "【开通、延长有效期、解绑手机号】",
        "hidden_fields": {},
        "raw_text": "",
    }
    plg.client.fetch_mac_data.return_value = {
        "username": "24test",
        "checkin": True,
        "notice": "最多绑定 4 个设备",
        "items": [
            {"mac": "aa:bb:cc:dd:ee:ff", "remark": "笔记本", "expireTime": "2027-12-01", "lastLogin": 1797153442000}
        ],
    }

    # 1. 菜单项全部为统一面板原生入口，不含旧网页入口与多余 emoji
    menu_names = [m["function"] for m in plg.get_menu()]
    assert "进入一卡通页面" not in menu_names
    assert "进入网络服务页面" not in menu_names
    assert "打开汕大助手" in menu_names
    assert "服务号" in menu_names
    assert "水电系统" in menu_names
    assert all(
        not any(ord(ch) >= 0x1F300 or ch in "⚡✉⚙" for ch in name)
        for name in menu_names
    )

    # 2. 打开服务号页面并依次切换 4 个 Fluent 标签页
    prev_theme = qconfig.themeMode.value
    dlg = wechat_mod.ServicePageWidget(plg, initial_tab="smartcard")
    dlg.resize(840, 650)
    dlg.on_activated()
    try:
        assert dlg.lblBalanceVal.text() == "¥ 18.88"
        assert dlg.tblTx.rowCount() == 1

        dlg.switch_to_tab("llb")
        assert len(dlg._llb_radios) == 2
        assert dlg.btnBuyLlb.isEnabled() is True

        dlg.switch_to_tab("vpn")
        assert "2027年11月01日" in dlg.pillVpnExpiry.text()

        dlg.switch_to_tab("mac")
        assert dlg.tblMac.rowCount() == 1
        assert dlg.btnDormWifi.isHidden() is False

        # 回归验证：Fluent TableWidget 经 install_row_hover 后触发悬停/离开/选中不会报 setHoverRow AttributeError
        from PySide6.QtCore import QEvent
        for tbl in (dlg.tblTx, dlg.tblMac):
            assert hasattr(tbl.delegate, "setHoverRow")
            tbl._setHoverRow(0)
            tbl.selectRow(0)
            tbl.leaveEvent(QEvent(QEvent.Leave))
            assert tbl.delegate.hoverRow == -1

        # 深浅主题离屏渲染验证
        for th in (Theme.DARK, Theme.LIGHT):
            setTheme(th)
            qapp.processEvents()
            img = QImage(dlg.size(), QImage.Format_ARGB32)
            dlg.render(img)
            assert not img.isNull()
    finally:
        dlg.close()
        setTheme(prev_theme)
        qapp.processEvents()

    # 3. 子弹窗校验（AddMacDialog / SmartcardLostDialog）
    add_dlg = wechat_mod.AddMacDialog(plg.client, "oid", logger=fake_api.logger)
    try:
        add_dlg.editMac.setText("bad-mac")
        assert "格式有误" in add_dlg.lblMacHint.text()
        add_dlg.editMac.setText("AA-BB-CC-DD-EE-FF")
        assert "aa:bb:cc:dd:ee:ff" in add_dlg.lblMacHint.text()
    finally:
        add_dlg.close()
        qapp.processEvents()


def test_vpn_status_classification_and_client_auto_bind():
    # 1. WebVPN 激活/未激活/过期/未知 状态分类
    act_ok, exp_ok = wechat_mod.classify_vpn_status(
        {"status_text": "您已申请过WEBVPN，有效期至：2027年11月01日。", "expiry": "2027年11月01日"},
        today=datetime.date(2026, 12, 16),
    )
    assert act_ok is True and exp_ok is False

    act_expired, exp_expired = wechat_mod.classify_vpn_status(
        {"status_text": "您已申请过WEBVPN，有效期至：2025年01月01日。", "expiry": "2025年01月01日"},
        today=datetime.date(2026, 12, 16),
    )
    assert act_expired is False and exp_expired is True

    unact_html = '<form><span id="Label1">您尚未申请WEBVPN，请点击下方按钮开通。</span></form>'
    parsed_unact = wechat_mod.parse_vpn_status_page(unact_html)
    assert parsed_unact["activated"] is False
    assert parsed_unact["expired"] is False

    act_unk, exp_unk = wechat_mod.classify_vpn_status({"status_text": "网络服务说明", "expiry": ""})
    assert act_unk is None and exp_unk is False

    # 2. WechatServiceClient.ensure_bound：已绑定时不触发 login_verify，未绑定时自动 POST login_verify
    client = wechat_mod.WechatServiceClient(api=None)
    reqs = []
    bound_state = [False]

    def fake_request(method, url, **kwargs):
        reqs.append((method, url, kwargs))
        if "/wechat/login/login?" in url:
            return _make_resp(200, "宿舍信息欢迎页" if bound_state[0] else "请先登录", url=url)
        if "/wechat/login/login_verify" in url:
            bound_state[0] = True
            return _make_resp(200, "绑定成功", url=url)
        raise AssertionError(f"Unexpected request: {method} {url}")

    client.session.request = fake_request

    # 缺少密码时返回失败
    ok_nopwd, msg_nopwd = client.ensure_bound("24auto", "")
    assert ok_nopwd is False and "密码" in msg_nopwd

    # 未绑定且有密码 -> 自动绑定成功
    ok1, msg1 = client.ensure_bound("24auto", "pw123")
    assert ok1 is True and "自动绑定" in msg1
    assert sum(1 for _m, u, _k in reqs if "login_verify" in u) == 1

    # 已绑定状态再次调用 -> 跳过 login_verify
    ok2, _msg2 = client.ensure_bound("24auto", "pw123")
    assert ok2 is True
    assert sum(1 for _m, u, _k in reqs if "login_verify" in u) == 1

    # 3. call_with_auto_bind：会话失效抛出 WechatServiceError 时自动重绑并重试一次
    attempts = [0]

    def flaky_api(openid):
        attempts[0] += 1
        if attempts[0] == 1:
            raise wechat_mod.WechatServiceError("账号尚未绑定汕大服务号或登录态已失效，请先绑定账号。")
        return {"ok": True, "openid": openid}

    res = wechat_mod.call_with_auto_bind(client, "24auto", "pw123", flaky_api, ensure_first=False)
    assert res["ok"] is True
    assert attempts[0] == 2
    assert sum(1 for _m, u, _k in reqs if "login_verify" in u) == 2


def test_service_page_and_warmup_auto_bind_without_manual_action(qapp, monkeypatch):
    def _sync_run_bg(fn, name, callback=None, log_level=None):
        try:
            res = fn()
        except Exception as e:
            res = e
        if callable(callback):
            callback(res)

    monkeypatch.setattr(wechat_mod, "run_bg", _sync_run_bg)
    monkeypatch.setattr(assistant_mod, "run_bg", _sync_run_bg)

    fake_api = MagicMock()
    fake_api.CFG_DIR = ""
    fake_api.MAIN_CFG = ""
    fake_api.wifi.name = "24auto"
    fake_api.wifi.password = "secret"
    fake_api.webvpn.name = ""
    fake_api.webvpn.password = ""
    fake_api.logger = MagicMock()
    fake_api.parent = MagicMock()
    fake_api.pm = MagicMock()

    plg = assistant_mod.Plugin()
    plg.api = fake_api
    plg.sdk = wechat_mod.SDK(fake_api, wechat_mod.PLUGIN_NAME)
    plg.service_client = MagicMock()
    plg.client = plg.service_client
    plg._service_login_cache = {"name": None, "ok": False, "ts": 0.0}
    plg._service_checking = False
    plg._disabled = False
    plg._panel_win = None
    plg._account_gen = 0

    plg.service_client.check_login.return_value = False
    plg.service_client.bind_account.return_value = (True, "绑定成功")
    plg.service_client.fetch_smartcard_balance.return_value = {
        "holder": "自动同学",
        "balance": 66.60,
        "pending": 0.0,
        "raw_text": "",
    }
    plg.service_client.fetch_smartcard_transactions.return_value = {
        "records": [],
        "count": 0,
        "total_expense": 0.0,
        "total_income": 0.0,
        "raw_text": "",
    }

    # 1. 启动预热自动完成绑定并写入登录态缓存
    plg._warmup_service_login()
    plg.service_client.bind_account.assert_called_once_with("24auto", "secret")
    assert plg._service_login_cache["ok"] is True

    # 2. 缓存为空时打开 ServicePageWidget 也会自动完成绑定并直接进入功能页，隐藏手动绑定按钮
    plg._service_login_cache = {"name": None, "ok": False, "ts": 0.0}
    plg.service_client.bind_account.reset_mock()
    dlg = wechat_mod.ServicePageWidget(plg, initial_tab="smartcard")
    try:
        dlg.on_activated()
        plg.service_client.bind_account.assert_called_once_with("24auto", "secret")
        assert dlg._bound is True
        assert dlg.btnBindAction.isHidden() is True
        assert dlg.stack.currentWidget() is dlg._smartcard_page
        assert dlg.lblBalanceVal.text() == "¥ 66.60"

        # 3. 自动绑定失败时展示失败原因与重试按钮
        plg._service_login_cache = {"name": None, "ok": False, "ts": 0.0}
        plg.service_client.check_login.return_value = False
        plg.service_client.bind_account.return_value = (False, "绑定失败，请检查账号或密码")
        dlg._bound = False
        dlg.refresh_binding_state()
        assert dlg._bound is False
        assert dlg.stack.currentWidget() is dlg._unbound_page
        assert dlg.btnBindAction.isHidden() is False
        assert "重试" in dlg.btnBindAction.text()
        assert dlg.btnUnboundBind.isHidden() is False
    finally:
        dlg.close()
        qapp.processEvents()


def test_wechat_service_client_bypasses_unauth_proxy_and_reports_http_errors():
    from src.network_mode import ProxyEffectiveStatus

    # 1. _request_proxies：未登录的本地代理不得被选用；若开启了系统代理则显式传 None 绕过
    fake_api = MagicMock()
    fake_api.get_network_env.return_value = {"mode": "proxy_only", "on_campus": False, "in_proxy_mode": True}
    fake_api.get_proxy_status.return_value = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=False,
        mode="campus",
        proxy_running=True,
        system_proxy_active=False,
        proxy_addr="127.0.0.1:18118",
    )
    cli = wechat_mod.WechatServiceClient(api=fake_api)
    assert cli._request_proxies() is None

    # 即使 in_proxy_mode=False，只要本机未登录系统代理处于激活状态，也必须显式绕过
    fake_api.get_network_env.return_value = {"mode": "auto", "on_campus": True, "in_proxy_mode": False}
    fake_api.get_proxy_status.return_value = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=False,
        mode="campus",
        proxy_running=True,
        system_proxy_active=True,
        proxy_addr="127.0.0.1:18118",
    )
    assert cli._request_proxies() == {"http": None, "https": None}

    # 已登录有效 TWFID 且为 campus 模式 -> 正常走本地代理；direct 模式 -> 不走代理
    fake_api.get_network_env.return_value = {"mode": "proxy_only", "on_campus": False, "in_proxy_mode": True}
    fake_api.get_proxy_status.return_value = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=True,
        mode="campus",
        proxy_running=True,
        system_proxy_active=False,
        proxy_addr="127.0.0.1:18118",
    )
    assert cli._request_proxies() == {
        "http": "http://127.0.0.1:18118",
        "https": "http://127.0.0.1:18118",
    }

    fake_api.get_proxy_status.return_value = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=True,
        mode="direct",
        proxy_running=True,
        system_proxy_active=False,
        proxy_addr="127.0.0.1:18118",
    )
    assert cli._request_proxies() is None

    # 2. _req：代理返回 503（未配置 STU WebVPN TWFID）时自动直连重试一次
    fake_api.get_proxy_status.return_value = ProxyEffectiveStatus(
        plugin_enabled=True,
        daemon_running=True,
        twfid_valid=True,
        mode="campus",
        proxy_running=True,
        proxy_addr="127.0.0.1:18118",
    )
    seen_proxies = []

    def _flaky_503(method, url, **kwargs):
        seen_proxies.append(kwargs.get("proxies"))
        if len(seen_proxies) == 1:
            return _make_resp(503, "<html>未配置 STU WebVPN TWFID</html>", url=url)
        return _make_resp(200, "<html>已绑定欢迎页</html>", url=url)

    cli.session.request = _flaky_503
    assert cli.check_login("22test") is True
    assert seen_proxies == [
        {"http": "http://127.0.0.1:18118", "https": "http://127.0.0.1:18118"},
        {"http": None, "https": None},
    ]

    # 3. 持续 503/500 时抛出/返回明确错误，不再误报「请检查账号或密码」
    cli_err = wechat_mod.WechatServiceClient(api=None)
    cli_err.session.request = lambda *a, **k: _make_resp(503, "<html>未配置 STU WebVPN TWFID</html>")
    with pytest.raises(wechat_mod.WechatServiceError, match="WebVPN 代理尚未登录"):
        cli_err.check_login("22test")
    ok_b, msg_b = cli_err.bind_account("22test", "pwd")
    assert ok_b is False and "WebVPN 代理尚未登录" in msg_b and "检查账号或密码" not in msg_b

    cli_err.session.request = lambda *a, **k: _make_resp(500, "Internal Server Error")
    with pytest.raises(wechat_mod.WechatServiceError, match="HTTP 500"):
        cli_err.check_login("22test")
    ok_b2, msg_b2 = cli_err.bind_account("22test", "pwd")
    assert ok_b2 is False and "HTTP 500" in msg_b2 and "检查账号或密码" not in msg_b2


def test_service_tables_no_resize_to_contents_and_fast_tx_fill(qapp, monkeypatch):
    """验证服务号 tblTx / tblMac 均不使用 ResizeToContents 且 500 笔交易填充快速。"""
    import time
    from PySide6.QtWidgets import QHeaderView, QTableWidgetItem

    monkeypatch.setattr(wechat_mod, "run_bg", lambda *a, **kw: None)
    plg = MagicMock()
    plg.api = MagicMock()
    plg.api.logger = MagicMock()
    plg.service_client = MagicMock()
    plg._service_login_cache = {"name": "24demo", "ok": True, "ts": 9e18}
    plg.get_current_account = lambda: {"name": "24demo", "pwd": "pwd"}

    page = wechat_mod.ServicePageWidget(plg, initial_tab="smartcard")
    page.resize(980, 680)
    page.show()
    try:
        for tbl in (page.tblTx, page.tblMac):
            hh = tbl.horizontalHeader()
            for col in range(tbl.columnCount()):
                assert hh.sectionResizeMode(col) != QHeaderView.ResizeToContents
        t0 = time.perf_counter()
        page.tblTx.setUpdatesEnabled(False)
        try:
            page.tblTx.setRowCount(500)
            for r in range(500):
                page.tblTx.setItem(r, 0, QTableWidgetItem(f"2026-10-{(r % 28) + 1:02d} 12:00"))
                page.tblTx.setItem(r, 1, QTableWidgetItem("-12.50"))
                page.tblTx.setItem(r, 2, QTableWidgetItem("消费"))
                page.tblTx.setItem(r, 3, QTableWidgetItem(f"窗口{r % 10}"))
                page.tblTx.setItem(r, 4, QTableWidgetItem("刷卡"))
        finally:
            page.tblTx.setUpdatesEnabled(True)
        qapp.processEvents()
        assert page.tblTx.rowCount() == 500
        assert (time.perf_counter() - t0) < 0.8
    finally:
        page.dispose()
        page.close()
        qapp.processEvents()


