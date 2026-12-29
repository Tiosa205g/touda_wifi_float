"""汕大助手插件（水电系统解析/客户端/UI、统一侧边栏面板、旧配置迁移与 Nuitka 依赖扫描）单元测试。"""

from __future__ import annotations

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
from qfluentwidgets import Theme, setTheme
from qfluentwidgets.common.config import qconfig

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
ASSISTANT_DIR = PLUGINS_DIR / "汕大助手"
for p in (PLUGINS_DIR, ASSISTANT_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from stu_assistant_core import config_store, power_module
from stu_assistant_core.panel import StuAssistantWindow


def _load_assistant_mod():
    spec = importlib.util.spec_from_file_location(
        "test_stu_assistant_plugin_mod",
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
    html_text: str = "",
    url: str = "http://power.stu.edu.cn/index.htm",
    encoding: str = "gb18030",
):
    r = MagicMock()
    r.status_code = status_code
    r.url = url
    r.content = html_text.encode(encoding, errors="replace")
    r.text = html_text
    r.headers = {"Content-Type": f"text/html; charset={encoding}"}
    return r


# ── 水电系统解析器（全部使用虚构样本） ──

def test_power_js_array_parser_handles_empty_holes_and_escapes():
    sample_html = (
        "<script>"
        "Ext.grid.dummyData = ["
        "['示例宿舍A栋_101',48.50,,,,'学生','已缴费','2026-12-01','测试同学','自动缴费','测试同学','2026-11-01至2026-11-30'],"
        "['示例宿舍A栋_101',32.10,0.0,32.10,0.0,'学生','未缴费','','测试同学','自助\\'缴费','测试同学','2026-12-01至2026-12-15']"
        "];"
        "Ext.grid.flowdummyData = [    ];"
        "</script>"
    )
    rows = power_module.parse_js_ext_array(sample_html, "dummyData")
    assert len(rows) == 2
    assert rows[0][0] == "示例宿舍A栋_101"
    assert rows[0][1] == pytest.approx(48.50)
    assert rows[0][2] is None and rows[0][3] is None and rows[0][4] is None
    assert rows[0][6] == "已缴费"
    assert rows[1][9] == "自助'缴费"
    assert power_module.parse_js_ext_array(sample_html, "flowdummyData") == []


def test_power_head_selfpay_history_and_summary():
    head_html = """
    <html><body><script>
    Ext.grid.dummyData = [
      ['示例宿舍A栋_101','电表',210.5,150.5,1,0,60.0,10.0,0.65,32.50,'2026-12-01至2026-12-15',''],
      ['示例宿舍A栋_101','水表',35.0,30.0,1,0,5.0,0.0,2.40,12.00,'2026-12-01至2026-12-15','']
    ];
    Ext.grid.flowdummyData = [
      ['示例宿舍A栋_101','电表',150.5,100.5,1,0,50.0,0.0,0.65,32.50,'2026-11-01至2026-11-30','',4],
      ['示例宿舍A栋_101','热水表',20.0,18.0,1,0,2.0,0.0,15.0,30.00,'2026-11-01至2026-11-30','',4]
    ];
    </script></body></html>
    """
    head = power_module.parse_head_page(head_html)
    assert len(head["check_groups"]) == 1
    chk = head["check_groups"][0]
    assert chk["power_used"] == pytest.approx(50.0)
    assert chk["water_used"] == pytest.approx(5.0)
    assert chk["total_price"] == pytest.approx(44.50)

    assert len(head["pay_groups"]) == 1
    pay = head["pay_groups"][0]
    assert pay["total_price"] == pytest.approx(62.50)
    assert pay["actual_person"] == pytest.approx(4.0)
    assert pay["per_person"] == pytest.approx(15.62)

    self_pay_html = """
    <table id="dg">
      <tr class="fixHeaderStyle"><td>缴费人</td><td>缴费账号（卡号）</td><td>计量期间</td><td>水电费(元)</td><td>操作</td></tr>
      <tr><td>测试同学</td><td>100001</td><td>2026-11-01至2026-11-30</td><td>15.62</td><td><a href="#">缴费</a></td></tr>
    </table>
    """
    sp_items = power_module.parse_self_pay_page(self_pay_html)
    assert len(sp_items) == 1
    assert sp_items[0]["amount"] == pytest.approx(15.62)
    assert sp_items[0]["has_action"] is True

    hist_html = (
        "<script>Ext.grid.dummyData = ["
        "['示例宿舍A栋_101',40.00,,,,'学生','已缴费','2026-11-05','测试同学','自助缴费','测试同学','2026-10-01至2026-10-31']"
        "];</script>"
    )
    hist = power_module.parse_charge_search_page(hist_html)
    assert len(hist) == 1
    assert hist[0]["pay_amount"] == pytest.approx(40.00)

    # 有待缴时浮卡显示「待缴 ¥15.62」
    s1 = power_module.build_power_summary(head, sp_items, hist)
    assert s1["badge_text"] == "待缴 ¥15.62"
    assert s1["badge_tone"] == "warning"

    # 无待缴但有待核对时显示「1 待核对」
    s2 = power_module.build_power_summary({"check_groups": head["check_groups"], "pay_groups": []}, [], hist)
    assert s2["badge_text"] == "1 待核对"
    assert s2["badge_tone"] == "warning"

    # 均为空时显示「已结清」
    s3 = power_module.build_power_summary({"check_groups": [], "pay_groups": []}, [], hist)
    assert s3["badge_text"] == "已结清"
    assert s3["badge_tone"] == "success"


def test_power_client_cas_login_and_session_relogin():
    cli = power_module.PowerClient(api=None)
    calls = []
    sso_html = (
        '<form id="fm1" action="/login?service=http://power.stu.edu.cn/default.aspx" method="post">'
        '<input type="hidden" name="lt" value="LT-123"/>'
        '<input type="hidden" name="execution" value="e1s1"/>'
        '<input type="hidden" name="_eventId" value="submit"/>'
        '</form>'
    )
    head_ok = "<script>Ext.grid.dummyData = [];Ext.grid.flowdummyData = [];</script>"
    self_pay_ok = '<table id="dg"><tr class="fixHeaderStyle"><td>缴费人</td><td>缴费账号（卡号）</td><td>计量期间</td><td>水电费(元)</td><td>操作</td></tr></table>'
    hist_ok = (
        "<script>Ext.grid.dummyData = ["
        "['示例宿舍B栋_202',28.80,,,,'学生','已缴费','2026-12-02','测试同学','自动缴费','测试同学','2026-11-01至2026-11-30']"
        "];</script>"
    )

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        if method == "GET" and url == power_module.POWER_HOME_URL:
            return _make_resp(200, sso_html, url="https://sso.stu.edu.cn/login?service=http://power.stu.edu.cn/default.aspx", encoding="utf-8")
        if method == "POST" and "sso.stu.edu.cn" in url:
            assert kwargs["data"]["username"] == "24demo"
            assert kwargs["data"]["password"] == "demo-pwd"
            return _make_resp(200, "<html><title>汕头大学水电费管理</title></html>", url="http://power.stu.edu.cn/index.htm")
        if url == power_module.POWER_HEAD_URL:
            return _make_resp(200, head_ok, url=url)
        if url == power_module.POWER_SELFPAY_URL:
            return _make_resp(200, self_pay_ok, url=url)
        if url == power_module.POWER_HISTORY_URL:
            return _make_resp(200, hist_ok, url=url)
        raise AssertionError(f"unexpected request: {method} {url}")

    cli.session.request = fake_request
    data = cli.fetch_overview("24demo@stu.edu.cn", "demo-pwd")
    assert data["summary"]["badge_text"] == "已结清"
    assert len(data["history"]) == 1
    assert any(m == "POST" and "sso.stu.edu.cn" in u for m, u in calls)
    cli.close()


def test_power_page_ui_rendering_and_filtering(qapp):
    fake_plugin = MagicMock()
    fake_plugin.api = MagicMock()
    fake_plugin.api.logger = MagicMock()
    fake_plugin._power_cache = None

    prev_theme = qconfig.themeMode.value
    page = power_module.PowerPageWidget(fake_plugin)
    page.resize(900, 620)
    try:
        sample = {
            "head": {"check_rows": [], "check_groups": [], "pay_rows": [], "pay_groups": []},
            "self_pay": [],
            "history": [
                {
                    "address": "示例宿舍A栋_101",
                    "pay_amount": 36.50,
                    "status": "已缴费",
                    "pay_time": "2026-12-03",
                    "operator": "自助缴费",
                    "meter_prop": "学生",
                    "count_date": "2026-11-01至2026-11-30",
                },
                {
                    "address": "示例宿舍B栋_202",
                    "pay_amount": 22.00,
                    "status": "未缴费",
                    "pay_time": "",
                    "operator": "",
                    "meter_prop": "学生",
                    "count_date": "2026-12-01至2026-12-15",
                },
            ],
        }
        sample["summary"] = power_module.build_power_summary(sample["head"], sample["self_pay"], sample["history"])
        page._apply_data(sample)
        assert page.tableHistory.rowCount() == 2
        assert "待缴 ¥22.00" in page.pillStatus.text()

        # 按关键词筛选
        page.editKeyword.setText("B栋_202")
        assert page.tableHistory.rowCount() == 1
        page.editKeyword.setText("")
        assert page.tableHistory.rowCount() == 2

        for th in (Theme.DARK, Theme.LIGHT):
            setTheme(th)
            qapp.processEvents()
            img = QImage(page.size(), QImage.Format_ARGB32)
            page.render(img)
            assert not img.isNull()
    finally:
        page.dispose()
        page.close()
        setTheme(prev_theme)
        qapp.processEvents()


# ── 统一面板、菜单、浮卡快捷入口与旧配置迁移 ──

def test_stu_assistant_panel_menu_shortcuts_and_migration(qapp):
    # 1. 旧配置迁移（OA查看 + 邮箱 -> 汕大助手）
    with tempfile.TemporaryDirectory() as td:
        p_root = Path(td)
        (p_root / "OA查看").mkdir()
        (p_root / "邮箱").mkdir()
        (p_root / "OA查看" / "config.toml").write_text(
            '[notice]\nwatermark_docid = 48000\npoll_minutes = 15\nsearch_scope = 5000\n',
            encoding="utf-8",
        )
        (p_root / "邮箱" / "config.toml").write_text(
            '[mail]\npoll_minutes = 5\nlast_account = "24demo@stu.edu.cn"\n',
            encoding="utf-8",
        )
        target = p_root / "汕大助手" / "config.toml"
        assert config_store.migrate_legacy_configs(p_root, target) is True
        assert config_store.get_cfg("oa", "watermark_docid", 0, cfg_path=target) == 48000
        assert config_store.get_cfg("oa", "poll_minutes", 0, cfg_path=target) == 15
        assert config_store.get_cfg("mail", "poll_minutes", 0, cfg_path=target) == 5
        assert config_store.get_cfg("mail", "last_account", "", cfg_path=target) == "24demo@stu.edu.cn"
        # 第二次调用幂等
        assert config_store.migrate_legacy_configs(p_root, target) is False

    # 2. 插件菜单（8 项）与浮卡快捷入口（1 项聚合）
    plg = assistant_mod.Plugin()
    plg.api = MagicMock()
    plg.api.parent = MagicMock()
    plg.api.pm = MagicMock()
    plg.sdk = MagicMock()
    plg.oa_client = MagicMock()
    plg.service_client = MagicMock()
    plg.power_client = MagicMock()
    plg.jw_client = MagicMock()
    plg.jw_store = None
    plg.mystu_client = MagicMock()
    plg.mystu_store = None
    plg._oa_new_count = 2
    plg._mail_unread = 3
    plg._service_login_cache = {"name": "24demo", "ok": True, "ts": 9e18}
    plg._power_cache = {
        "summary": {
            "check_count": 0,
            "unpaid_count": 1,
            "unpaid_total": 18.5,
            "badge_text": "待缴 ¥18.50",
            "badge_tone": "warning",
            "tooltip": "有 1 笔待缴",
        }
    }
    plg._jw_cache = {
        "summary": {
            "current_week": 16,
            "days_to_exam": 2,
            "tooltip_lines": ["· 教务系统：第16周 · 今日已无后续课程", "· 近期考试：示例力学（2天后）"],
            "menu_hint": "第16周·2天后考",
        }
    }
    plg._mystu_cache = {
        "summary": {
            "active_unsubmitted_count": 1,
            "due_soon_count": 1,
            "badge_text": "今截",
            "badge_tone": "warning",
            "menu_hint": "1项24h内截止",
            "tooltip_lines": ["· MYSTU：1 项有效待交 · 最近「实验报告」（剩 10 小时）"],
        }
    }
    plg._panel_win = None
    plg._compose_dlgs = []
    plg._disabled = False

    menu_items = plg.get_menu()
    assert len(menu_items) == 9
    assert "5 未读" in menu_items[0]["function"]
    assert "2 新" in menu_items[1]["function"]
    assert "3 未读" in menu_items[2]["function"]
    assert "待缴 ¥18.50" in menu_items[5]["function"]
    assert "第16周·2天后考" in menu_items[6]["function"]
    assert "1项24h内截止" in menu_items[7]["function"]

    shortcuts = plg.get_popover_shortcuts()
    assert len(shortcuts) == 1
    assert shortcuts[0]["id"] == "stu_assistant"
    assert shortcuts[0]["label"] == "汕大助手"
    assert shortcuts[0]["badge"] == "5·待缴"
    assert shortcuts[0]["tone"] == "warning"
    assert "OA 通知：2 条新通知" in shortcuts[0]["tooltip"]
    assert "校园邮箱：3 封未读" in shortcuts[0]["tooltip"]
    assert "待缴 ¥18.50" in shortcuts[0]["tooltip"]
    assert "第16周" in shortcuts[0]["tooltip"]
    assert "MYSTU" in shortcuts[0]["tooltip"]

    # 仅有未读无待缴时切换为 accent 与纯数字角标；全部清空后若有临近作业显示今截，清零后无角标
    plg._power_cache = None
    sc_unread = plg.get_popover_shortcuts()
    assert sc_unread[0]["badge"] == "5"
    assert sc_unread[0]["tone"] == "accent"

    plg._oa_new_count = 0
    plg._mail_unread = 0
    sc_mystu = plg.get_popover_shortcuts()
    assert sc_mystu[0]["badge"] == "今截"
    assert sc_mystu[0]["tone"] == "warning"

    plg._mystu_cache = None
    sc_clean = plg.get_popover_shortcuts()
    assert sc_clean[0]["badge"] == ""
    assert sc_clean[0]["tone"] == "default"

    # 恢复测试数据验证侧边栏与明暗切换图标着色
    plg._oa_new_count = 2
    plg._mail_unread = 3
    plg._power_cache = {
        "summary": {
            "check_count": 0,
            "unpaid_count": 1,
            "unpaid_total": 18.5,
            "badge_text": "待缴 ¥18.50",
            "badge_tone": "warning",
            "tooltip": "有 1 笔待缴",
        }
    }

    def _icon_avg_luma(qicon) -> float:
        img = qicon.pixmap(16, 16).toImage()
        tot = cnt = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = img.pixelColor(x, y)
                if c.alpha() > 20:
                    tot += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
                    cnt += 1
        return tot / cnt if cnt else -1.0

    # 3. 统一侧边栏窗口：非模态单实例 + 切换模块 + 角标同步 + 明暗切换图标刷新
    from qfluentwidgets import Theme, setTheme
    from qfluentwidgets.common.config import qconfig

    prev_theme = qconfig.themeMode.value
    with patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.mail_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.service_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.power_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.mystu_module.run_bg", lambda *a, **kw: None):
        try:
            setTheme(Theme.LIGHT)
            qapp.processEvents()
            plg.show_panel("oa")
            win = plg._panel_win
            assert isinstance(win, StuAssistantWindow)
            assert win.isModal() is False
            assert win.current_module() == "oa"
            assert "2新" in win._nav_buttons["oa"].text()
            assert "3" in win._nav_buttons["mail"].text()
            assert "1待缴" in win._nav_buttons["power"].text()

            light_mail_luma = _icon_avg_luma(win._nav_buttons["mail"].icon())
            light_acc_luma = _icon_avg_luma(win._btn_account.icon())
            assert light_mail_luma < 120.0
            assert light_acc_luma < 140.0

            setTheme(Theme.DARK)
            qapp.processEvents()
            dark_mail_luma = _icon_avg_luma(win._nav_buttons["mail"].icon())
            dark_acc_luma = _icon_avg_luma(win._btn_account.icon())
            assert dark_mail_luma > 180.0
            assert dark_acc_luma > 150.0

            plg.show_panel("power")
            assert plg._panel_win is win
            assert win.current_module() == "power"

            plg.show_panel("settings")
            assert win.current_module() == "settings"

            win.close()
            qapp.processEvents()
            assert plg._panel_win is None
        finally:
            setTheme(prev_theme)
            qapp.processEvents()


def test_gen_nuitka_plugin_deps_excludes_local_subpackage():
    spec = importlib.util.spec_from_file_location(
        "gen_nuitka_plugin_deps_mod",
        str(REPO_ROOT / "scripts" / "gen_nuitka_plugin_deps.py"),
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    local_mods = mod._collect_local_plugin_modules(PLUGINS_DIR)
    assert "stu_assistant_core" in local_mods
    imports = mod.scan_plugin_imports(PLUGINS_DIR)
    assert "bs4" in imports
    assert "concurrent.futures" in imports


def test_stu_assistant_nav_badges_never_clip_closing_paren(qapp):
    """存在大量未读/待核对消息时，左侧导航栏自动扩宽，括号及角标在选中粗体态下完整显示不截断。"""
    from PySide6.QtGui import QFont, QFontMetrics

    plg = assistant_mod.Plugin()
    plg.api = MagicMock()
    plg.api.parent = MagicMock()
    plg.api.pm = MagicMock()
    plg.sdk = MagicMock()
    plg.oa_client = MagicMock()
    plg.service_client = MagicMock()
    plg.power_client = MagicMock()
    plg._oa_new_count = 18
    plg._mail_unread = 128
    plg._service_login_cache = {"name": "24very_long_username_demo", "ok": True, "ts": 9e18}
    plg._power_cache = {
        "summary": {
            "check_count": 1,
            "check_total": 45.0,
            "unpaid_count": 0,
            "unpaid_total": 0.0,
            "badge_text": "1 待核对",
            "badge_tone": "warning",
            "tooltip": "有 1 期待核对",
        }
    }
    plg._panel_win = None
    plg._compose_dlgs = []
    plg._disabled = False
    plg.get_current_account = lambda: {"name": "24very_long_username_demo", "pwd": "pwd"}

    bold_font = QFont()
    bold_font.setPixelSize(13)
    bold_font.setWeight(QFont.Weight.Bold)
    fm_bold = QFontMetrics(bold_font)

    with patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.mail_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.service_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.power_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.mystu_module.run_bg", lambda *a, **kw: None):
        win = StuAssistantWindow(plg, initial_module="oa")
        win.show()
        qapp.processEvents()
        try:
            for key in ("oa", "mail", "service", "power", "jw", "mystu", "settings"):
                win.switch_to_module(key)
                qapp.processEvents()
                for bkey, btn in win._nav_buttons.items():
                    assert btn.width() >= btn.minimumSizeHint().width()
                    assert btn.width() >= fm_bold.horizontalAdvance(btn.text()) + 36, (
                        f"nav button {bkey!r} text {btn.text()!r} too narrow: {btn.width()}"
                    )
            assert win._nav_buttons["oa"].text().endswith("(18新)")
            assert win._nav_buttons["mail"].text().endswith("(128)")
            assert win._nav_buttons["power"].text().endswith("(1待核对)")

            # 切换为待缴状态后同样完整显示
            plg._power_cache["summary"]["unpaid_count"] = 2
            win.refresh_badges()
            qapp.processEvents()
            pbtn = win._nav_buttons["power"]
            assert pbtn.text().endswith("(2待缴)")
            assert pbtn.width() >= fm_bold.horizontalAdvance(pbtn.text()) + 36
        finally:
            win.close()
            qapp.processEvents()


def test_account_switch_linkage_with_stu_assistant(qapp):
    """主程序账号切换广播、汕大助手会话/缓存/UI联动、过期回调丢弃、两阶段重连与侧栏反向切换。"""
    import base64
    from src.config import CfgParse
    from src.plugin_manager import Manager

    # 1. Manager.notify_account_changed 异常隔离
    mgr = Manager.__new__(Manager)
    seen = []
    bad_plg = MagicMock()
    bad_plg.on_account_changed.side_effect = RuntimeError("boom")
    good_plg = MagicMock()
    good_plg.on_account_changed.side_effect = lambda acc: seen.append(acc)
    mgr.plugins = [
        {"id": "bad", "name": "Bad", "object": bad_plg},
        {"id": "good", "name": "Good", "object": good_plg},
    ]
    mgr.notify_account_changed({"index": 1, "name": "24acc1", "source": "wifi", "reconnecting": False})
    assert len(seen) == 1 and seen[0]["name"] == "24acc1"

    # 2. 汕大助手响应 on_account_changed：清理旧会话/缓存、丢弃过期回调、同步打开的面板
    with tempfile.TemporaryDirectory() as td:
        cfg_dir = Path(td)
        (cfg_dir / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        p0 = base64.b64encode(b"pwd0").decode("ascii")
        p1 = base64.b64encode(b"pwd1").decode("ascii")
        (cfg_dir / "account_0.toml").write_text(f'[setting]\nname = "24acc0"\npassword = "{p0}"\n', encoding="utf-8")
        (cfg_dir / "account_1.toml").write_text(f'[setting]\nname = "24acc1"\npassword = "{p1}"\n', encoding="utf-8")

        CfgParse.clear_cache()
        fake_api = MagicMock()
        fake_api.CFG_DIR = str(cfg_dir)
        fake_api.MAIN_CFG = str(cfg_dir / "main.toml")
        fake_api.cfg = CfgParse
        fake_api.wifi = MagicMock(name="wifi")
        fake_api.wifi.name = "24acc0"
        fake_api.wifi.password = "pwd0"
        fake_api.webvpn = MagicMock(name="webvpn")
        fake_api.webvpn.name = ""
        fake_api.webvpn.password = ""
        fake_api.parent = MagicMock()
        fake_api.pm = MagicMock()

        plg = assistant_mod.Plugin()
        plg.api = fake_api
        plg.sdk = MagicMock()
        plg.oa_client = MagicMock()
        plg.service_client = MagicMock()
        plg.power_client = MagicMock()
        plg.jw_client = MagicMock()
        plg.jw_store = None
        plg.mystu_client = MagicMock()
        plg.mystu_store = None
        plg._oa_new_count = 1
        plg._mail_unread = 7
        plg._mail_polling = False
        plg._service_checking = False
        plg._power_warming = False
        plg._service_login_cache = {"name": "24acc0", "ok": True, "ts": 9e18}
        plg._power_cache = {
            "summary": {
                "unpaid_count": 1,
                "unpaid_total": 9.0,
                "check_count": 0,
                "check_total": 0.0,
                "badge_text": "待缴 ¥9.00",
                "badge_tone": "warning",
                "tooltip": "",
            }
        }
        plg._panel_win = None
        plg._compose_dlgs = []
        plg._disabled = False
        plg._account_sig = plg._compute_account_sig()
        plg._account_reload_timer = MagicMock()

        captured_bg = []

        def _capture_bg(fn, name, callback=None, log_level=None):
            captured_bg.append((name, fn, callback))

        with patch.object(assistant_mod, "run_bg", _capture_bg), \
             patch("stu_assistant_core.oa_module.run_bg", _capture_bg), \
             patch("stu_assistant_core.mail_module.run_bg", _capture_bg), \
             patch("stu_assistant_core.service_module.run_bg", _capture_bg), \
             patch("stu_assistant_core.power_module.run_bg", _capture_bg), \
             patch("stu_assistant_core.jw_module.run_bg", _capture_bg), \
             patch("stu_assistant_core.mystu_module.run_bg", _capture_bg):
            # 启动一个旧账号的邮箱轮询（挂起中）
            plg._mail_poll_tick()
            assert len(captured_bg) == 1
            old_mail_cb = captured_bg[0][2]

            # 打开面板并加载服务号 & 水电页
            plg.show_panel("service")
            win = plg._panel_win
            assert win is not None
            try:
                assert "24acc0" in win._btn_account.toolTip()
                svc_page = win.get_page("service")
                svc_page.lblBalanceVal.setText("¥ 99.99")
                win.switch_to_module("power")
                pwr_page = win.get_page("power")
                assert "24acc0" in pwr_page.lblAccount.text()
                captured_bg.clear()

                # 模拟主程序切换到 account_1（阶段 1：校园网重连中 reconnecting=True）
                CfgParse(str(cfg_dir / "main.toml")).write("main", "current_account", 1)
                plg.on_account_changed({"index": 1, "name": "24acc1", "source": "wifi", "reconnecting": True})

                assert plg._account_gen == 1
                assert plg._mail_unread == 0
                assert plg._power_cache is None
                assert plg._service_login_cache["ok"] is False
                plg.service_client.reset_session.assert_called_once()
                plg.power_client.reset_session.assert_called_once()
                plg.jw_client.reset_session.assert_called_once()
                plg.mystu_client.reset_session.assert_called_once()
                assert "24acc1" in win._btn_account.toolTip()
                assert "24acc1" in pwr_page.lblAccount.text()
                assert svc_page.lblBalanceVal.text() == "¥ --.--"
                assert plg._pending_account_reload is True
                plg._account_reload_timer.start.assert_called_once()

                # 旧账号的挂起回调迟到，必须被丢弃，不能覆盖新账号的 _mail_unread
                old_mail_cb({"unseen": 99, "new": [], "baseline": ""})
                assert plg._mail_unread == 0

                # 阶段 2：重连完成 reconnecting=False -> 立即触发新账号加载
                plg.on_account_changed({"index": 1, "name": "24acc1", "source": "wifi", "reconnecting": False})
                assert plg._pending_account_reload is False
                assert len(captured_bg) >= 1

                # 3. 从侧栏反向发起切换回 0 号账号 -> 调用宿主 change_account
                ok = plg.switch_host_account(0)
                assert ok is True
                fake_api.parent.change_account.assert_called_once_with("24acc0", "pwd0", 0)
            finally:
                win.close()
                qapp.processEvents()


def test_plugin_menus_contain_no_excessive_emojis():
    """汕大助手与切换静态IP菜单项不再包含多余彩色 emoji。"""
    ip_spec = importlib.util.spec_from_file_location(
        "test_switch_ip_mod",
        str(PLUGINS_DIR / "切换ip" / "main.py"),
    )
    assert ip_spec and ip_spec.loader
    ip_mod = importlib.util.module_from_spec(ip_spec)
    ip_spec.loader.exec_module(ip_mod)

    ip_plg = ip_mod.Plugin()
    for item in ip_plg.get_menu():
        txt = item["function"]
        assert not any(ord(ch) >= 0x1F300 or ch in "⚡✉⚙⚠" for ch in txt), f"unexpected emoji in {txt!r}"


def test_stu_assistant_window_does_not_force_stay_on_top(qapp):
    """汕大助手大工作台不强制置顶，避免遮挡设置界面与浏览器；通用 FramelessDialog 默认仍置顶。"""
    from PySide6.QtCore import Qt
    from ui.components.frameless_dialog import FramelessDialog

    small_dlg = FramelessDialog()
    try:
        assert bool(small_dlg.windowFlags() & Qt.WindowStaysOnTopHint) is True
    finally:
        small_dlg.close()

    plg = assistant_mod.Plugin()
    plg.api = MagicMock()
    plg.api.parent = MagicMock()
    plg.api.pm = MagicMock()
    plg.sdk = MagicMock()
    plg.oa_client = MagicMock()
    plg.service_client = MagicMock()
    plg.power_client = MagicMock()
    plg._oa_new_count = 0
    plg._mail_unread = 0
    plg._service_login_cache = {"name": "", "ok": False, "ts": 0.0}
    plg._power_cache = None
    plg._panel_win = None
    plg._compose_dlgs = []
    plg._disabled = False

    with patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None):
        win = StuAssistantWindow(plg, initial_module="oa")
        try:
            assert bool(win.windowFlags() & Qt.WindowStaysOnTopHint) is False
        finally:
            win.close()
            qapp.processEvents()


def test_stu_assistant_settings_page_layout_dirty_state_logs_and_theme(qapp):
    """汕大助手设置页支持双栏渲染、未保存状态提示、通知日志清空与保存后同步 OA 搜索范围。"""
    from stu_assistant_core import mail_module, oa_module
    from stu_assistant_core.settings_module import AssistantSettingsPage

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text(
            '[oa]\npoll_minutes = 10\nauto_pagesize = true\nsearch_scope = 2000\n'
            '[mail]\npoll_minutes = 3\nauto_pagesize = true\n',
            encoding="utf-8",
        )

        plg = assistant_mod.Plugin()
        plg.api = MagicMock()
        plg.api.parent = MagicMock()
        plg.api.pm = MagicMock()
        plg.api.logger = MagicMock()
        plg.sdk = MagicMock()
        plg.oa_client = MagicMock()
        plg.service_client = MagicMock()
        plg.power_client = MagicMock()
        plg.jw_client = MagicMock()
        plg.jw_store = None
        plg.mystu_client = MagicMock()
        plg.mystu_store = None
        plg._oa_timer = MagicMock()
        plg._mail_timer = MagicMock()
        plg._jw_timer = MagicMock()
        plg._mystu_timer = MagicMock()
        plg.mystu_client = MagicMock()
        plg.mystu_store = None
        plg._oa_new_count = 0
        plg._mail_unread = 0
        plg._service_login_cache = {"name": "", "ok": False, "ts": 0.0}
        plg._power_cache = None
        plg._panel_win = None
        plg._compose_dlgs = []
        plg._disabled = False

        prev_theme = qconfig.themeMode.value
        with patch.object(oa_module, "PLUGIN_CFG", cfg_path), \
             patch.object(mail_module, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None):
            oa_module._append_notify_log([
                {"time": "2026-12-24 10:00:00", "title": "测试 OA 通知"}
            ])
            mail_module._append_notify_log([
                {"time": "2026-12-24 10:05:00", "title": "测试邮件通知"}
            ])

            win = StuAssistantWindow(plg, initial_module="oa")
            plg._panel_win = win
            win.show()
            try:
                oa_page = win.get_page("oa")
                assert oa_page._search_scope == 2000

                win.switch_to_module("settings")
                spage = win.get_page("settings")
                assert isinstance(spage, AssistantSettingsPage)
                qapp.processEvents()

                # 初始无未保存更改，日志统计 2 条
                assert spage.pillDirty.isVisible() is False
                assert spage.pillLogCount.text() == "2 条"
                assert spage.btnClearLog.isEnabled() is True

                # 修改默认页、OA 搜索范围与教务出分检查间隔后显示未保存提示
                idx_jw_mod = next(
                    i for i in range(spage.cmbDefaultModule.count())
                    if spage.cmbDefaultModule.itemData(i) == "jw"
                )
                spage.cmbDefaultModule.setCurrentIndex(idx_jw_mod)
                idx_5000 = next(
                    i for i in range(spage.cmbOaScope.count())
                    if spage.cmbOaScope.itemData(i) == 5000
                )
                spage.cmbOaScope.setCurrentIndex(idx_5000)
                idx_jw30 = next(
                    i for i in range(spage.cmbJwPoll.count())
                    if spage.cmbJwPoll.itemData(i) == 30
                )
                spage.cmbJwPoll.setCurrentIndex(idx_jw30)
                idx_ms60 = next(
                    i for i in range(spage.cmbMystuPoll.count())
                    if spage.cmbMystuPoll.itemData(i) == 60
                )
                spage.cmbMystuPoll.setCurrentIndex(idx_ms60)
                qapp.processEvents()
                assert spage.pillDirty.isVisible() is True

                # 保存后隐藏未保存提示并同步到已打开的 OA 页面与教务/MYSTU 配置
                spage._on_save()
                qapp.processEvents()
                assert spage.pillDirty.isVisible() is False
                assert config_store.get_default_module_pref(cfg_path=cfg_path) == "jw"
                assert oa_module._get_search_scope() == 5000
                assert oa_page._search_scope == 5000
                assert oa_module.SEARCH_SCOPES[oa_page.combo_scope.currentIndex()][0] == 5000
                from stu_assistant_core import jw_client, mystu_client
                assert jw_client._get_poll_minutes(cfg_path=cfg_path) == 30
                assert mystu_client._get_poll_minutes(cfg_path=cfg_path) == 60

                # 在最小尺寸 980x600 下深色与浅色主题均可正常渲染
                win.resize(980, 600)
                qapp.processEvents()
                for th in (Theme.DARK, Theme.LIGHT):
                    setTheme(th)
                    qapp.processEvents()
                    img = QImage(spage.size(), QImage.Format_ARGB32)
                    spage.render(img)
                    assert not img.isNull()
                assert spage.cmbDefaultModule.isVisible() is True
                assert spage.cmbMystuPoll.isVisible() is True
                assert spage.btnMystuDir.isVisible() is True
                assert spage.btnMystuClearCache.isVisible() is True
                assert spage.width() >= spage.minimumSizeHint().width()
                assert spage.height() >= spage.minimumSizeHint().height()

                # 清空通知日志（包含 MYSTU）
                mystu_client._append_notify_log(
                    [{"time": "2026-12-26 10:00:00", "title": "测试 MYSTU 提醒"}],
                    cfg_path=cfg_path,
                )
                spage._refresh_logs()
                assert spage.pillLogCount.text() == "3 条"
                spage._clear_logs()
                qapp.processEvents()
                assert spage.pillLogCount.text() == "0 条"
                assert spage.btnClearLog.isEnabled() is False
                assert oa_module._load_notify_log() == []
                assert mail_module._load_notify_log() == []
                assert mystu_client._load_notify_log(cfg_path=cfg_path) == []
            finally:
                win.close()
                setTheme(prev_theme)
                qapp.processEvents()


def test_default_module_config_and_startup_behavior(qapp):
    """汕大助手支持配置打开默认页与「记住上次页面」，且显式模块参数始终优先。"""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "panel.toml"
        assert config_store.get_default_module_pref(cfg_path=cfg_path) == "oa"
        assert config_store.resolve_startup_module(cfg_path=cfg_path) == "oa"

        # 非法值回退到 oa
        config_store.set_default_module_pref("unknown_mod", cfg_path=cfg_path)
        assert config_store.get_default_module_pref(cfg_path=cfg_path) == "oa"
        assert config_store.resolve_startup_module(cfg_path=cfg_path) == "oa"

        # 显式指定模块
        config_store.set_default_module_pref("jw", cfg_path=cfg_path)
        assert config_store.resolve_startup_module(cfg_path=cfg_path) == "jw"

        # 「记住上次页面」模式
        config_store.save_last_module("mystu", cfg_path=cfg_path)
        config_store.save_last_module("settings", cfg_path=cfg_path)
        assert config_store.get_last_module(cfg_path=cfg_path) == "mystu"
        config_store.set_default_module_pref("last", cfg_path=cfg_path)
        assert config_store.resolve_startup_module(cfg_path=cfg_path) == "mystu"

        plg = assistant_mod.Plugin()
        plg.api = MagicMock()
        plg.api.parent = MagicMock()
        plg.api.pm = MagicMock()
        plg.sdk = MagicMock()
        plg.oa_client = MagicMock()
        plg.service_client = MagicMock()
        plg.power_client = MagicMock()
        plg.jw_client = MagicMock()
        plg.jw_store = None
        plg.mystu_client = MagicMock()
        plg.mystu_store = None
        plg._oa_new_count = 0
        plg._mail_unread = 0
        plg._service_login_cache = {"name": "", "ok": False, "ts": 0.0}
        plg._power_cache = None
        plg._jw_cache = None
        plg._mystu_cache = None
        plg._panel_win = None
        plg._compose_dlgs = []
        plg._disabled = False

        with patch.object(config_store, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None), \
             patch("stu_assistant_core.mail_module.run_bg", lambda *a, **kw: None), \
             patch("stu_assistant_core.service_module.run_bg", lambda *a, **kw: None), \
             patch("stu_assistant_core.power_module.run_bg", lambda *a, **kw: None), \
             patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None), \
             patch("stu_assistant_core.mystu_module.run_bg", lambda *a, **kw: None):
            # 配置为 mystu 时无参打开直接进入 mystu
            config_store.set_default_module_pref("mystu", cfg_path=cfg_path)
            plg.show_panel()
            assert plg._panel_win.current_module() == "mystu"
            plg._panel_win.close()
            qapp.processEvents()

            # 显式传入 mail 时优先打开 mail
            plg.show_panel("mail")
            assert plg._panel_win.current_module() == "mail"
            # 切到 jw 再切到 settings 后关闭，last_module 应记住 jw 而非 settings
            plg._panel_win.switch_to_module("jw")
            plg._panel_win.switch_to_module("settings")
            plg._panel_win.close()
            qapp.processEvents()
            assert config_store.get_last_module(cfg_path=cfg_path) == "jw"

            # 切为「记住上次页面」模式后无参打开恢复 jw
            config_store.set_default_module_pref("last", cfg_path=cfg_path)
            plg.show_panel()
            assert plg._panel_win.current_module() == "jw"
            plg._panel_win.close()
            qapp.processEvents()


def test_settings_clear_jw_cache_resets_client_and_open_page(qapp):
    """设置页清理教务缓存时同步重置 jw_client 会话、已打开的 jw 页面与宿主角标。"""
    from stu_assistant_core import settings_module

    fake_jw_page = MagicMock()
    fake_win = MagicMock()
    fake_win._closed = False
    fake_win.get_page.side_effect = lambda k: fake_jw_page if k == "jw" else None

    fake_plugin = MagicMock()
    fake_plugin.api = MagicMock()
    fake_plugin.api.logger = MagicMock()
    fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}
    fake_plugin.jw_store = MagicMock()
    fake_plugin.jw_store.clear_account.return_value = 3
    fake_plugin.jw_client = MagicMock()
    fake_plugin._jw_cache = {"term": "2026-2027-1"}
    fake_plugin._panel_win = fake_win

    page = settings_module.AssistantSettingsPage(fake_plugin)
    try:
        with patch("stu_assistant_core.settings_module.show_toast"):
            page._clear_jw_cache()
        fake_plugin.jw_store.clear_account.assert_called_once_with("24demo")
        assert fake_plugin._jw_cache is None
        fake_plugin.jw_client.reset_session.assert_called_once()
        fake_jw_page.on_account_changed.assert_called_once_with(is_active=False, defer_load=False)
        fake_plugin._notify_host_changed.assert_called_once()
    finally:
        page.close()
        qapp.processEvents()


def test_show_panel_deep_link_single_activate_and_power_settings_dedup(qapp):
    """验证带深链首次打开不双重激活子页、水电预热缓存不双渲染、设置页无冗余重建。"""
    from PySide6.QtWidgets import QHeaderView
    from stu_assistant_core import mail_module, oa_module, settings_module

    # 1. show_panel("jw", jw_tab="grades") 仅激活 grades，不加载 timetable
    plg = assistant_mod.Plugin()
    plg.api = MagicMock()
    plg.api.parent = MagicMock()
    plg.api.pm = MagicMock()
    plg.sdk = MagicMock()
    plg.oa_client = MagicMock()
    plg.service_client = MagicMock()
    plg.power_client = MagicMock()
    plg.jw_client = MagicMock()
    plg.jw_store = None
    plg.mystu_client = MagicMock()
    plg.mystu_store = None
    plg._oa_new_count = 0
    plg._mail_unread = 0
    plg._service_login_cache = {"name": "24demo", "ok": True, "ts": 9e18}
    plg._power_cache = None
    plg._jw_cache = None
    plg._mystu_cache = None
    plg._panel_win = None
    plg._compose_dlgs = []
    plg._disabled = False
    plg._account_gen = 0
    plg._power_cache_gen = 0
    plg.get_current_account = lambda: {"name": "24demo", "pwd": "pwd"}

    captured_jw = []
    captured_svc = []

    with patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.mail_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.service_module.run_bg", lambda fn, name, *a, **kw: captured_svc.append(name)), \
         patch("stu_assistant_core.power_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.jw_module.run_bg", lambda fn, name, *a, **kw: captured_jw.append(name)), \
         patch("stu_assistant_core.mystu_module.run_bg", lambda *a, **kw: None):
        plg.show_panel("jw", jw_tab="grades")
        win = plg._panel_win
        try:
            qapp.processEvents()
            qapp.processEvents()
            assert win.current_module() == "jw"
            jw_page = win.get_page("jw")
            assert jw_page._current_sub == "grades"
            assert captured_jw == ["jw_grades"]
        finally:
            win.close()
            qapp.processEvents()

        # 服务号带 service_tab="vpn" 打开不重复触发 smartcard 请求
        plg.show_panel("service", service_tab="vpn")
        win_svc = plg._panel_win
        try:
            qapp.processEvents()
            qapp.processEvents()
            svc_page = win_svc.get_page("service")
            assert svc_page._current_tab == "vpn"
            assert "查询一卡通余额" not in captured_svc
            assert "查询 WebVPN 状态" in captured_svc
            assert captured_svc.count("查询 WebVPN 状态") == 1
        finally:
            win_svc.close()
            qapp.processEvents()

    # 2. PowerPageWidget 命中预热缓存时 __init__ + on_activated 只调用一次 _apply_data，且无 ResizeToContents
    sample = {
        "head": {"check_rows": [], "check_groups": [], "pay_rows": [], "pay_groups": []},
        "self_pay": [],
        "history": [],
    }
    sample["summary"] = power_module.build_power_summary(sample["head"], sample["self_pay"], sample["history"])
    plg._power_cache = sample
    plg._power_cache_gen = 0
    with patch.object(power_module.PowerPageWidget, "_apply_data", autospec=True) as m_apply:
        pw = power_module.PowerPageWidget(plg)
        try:
            pw.on_activated()
            assert m_apply.call_count == 1
            for tbl in (pw.tableMeters, pw.tableSelfPay, pw.tableHistory):
                hh = tbl.horizontalHeader()
                for col in range(tbl.columnCount()):
                    assert hh.sectionResizeMode(col) != QHeaderView.ResizeToContents
        finally:
            pw.dispose()
            pw.close()

    # 3. AssistantSettingsPage 配置修订号未变更时 on_activated 不重复执行 load_from_config / 重建日志
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("", encoding="utf-8")
        with patch.object(config_store, "PLUGIN_CFG", cfg_path), \
             patch.object(oa_module, "PLUGIN_CFG", cfg_path), \
             patch.object(mail_module, "PLUGIN_CFG", cfg_path), \
             patch.object(settings_module.jw_module.jw_client, "PLUGIN_CFG", cfg_path), \
             patch.object(settings_module.mystu_module.mystu_client, "PLUGIN_CFG", cfg_path):
            sp = settings_module.AssistantSettingsPage(plg)
            try:
                with patch.object(sp, "load_from_config", wraps=sp.load_from_config) as m_load, \
                     patch.object(sp, "_populate_log_column", wraps=sp._populate_log_column) as m_pop:
                    sp.on_activated()
                    assert m_load.call_count == 0
                    assert m_pop.call_count == 0
                    # 新增一条日志后仍能正常增量刷新
                    oa_module._append_notify_log([{"time": "2026-12-29 18:00:00", "title": "新通知"}])
                    sp.on_activated()
                    assert m_pop.call_count == 4
            finally:
                sp.close()
                qapp.processEvents()

