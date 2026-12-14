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

    # 2. 插件菜单（7 项）与浮卡快捷入口（4 项）
    plg = assistant_mod.Plugin()
    plg.api = MagicMock()
    plg.api.parent = MagicMock()
    plg.api.pm = MagicMock()
    plg.sdk = MagicMock()
    plg.oa_client = MagicMock()
    plg.service_client = MagicMock()
    plg.power_client = MagicMock()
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
    plg._panel_win = None
    plg._compose_dlgs = []
    plg._disabled = False

    menu_items = plg.get_menu()
    assert len(menu_items) == 7
    assert "5 未读" in menu_items[0]["function"]
    assert "2 新" in menu_items[1]["function"]
    assert "3 未读" in menu_items[2]["function"]
    assert "待缴 ¥18.50" in menu_items[5]["function"]

    shortcuts = plg.get_popover_shortcuts()
    assert [s["id"] for s in shortcuts] == ["oa", "mail", "service", "power"]
    assert shortcuts[0]["badge"] == "2新"
    assert shortcuts[1]["badge"] == "3未读"
    assert shortcuts[3]["badge"] == "待缴 ¥18.50"

    # 3. 统一侧边栏窗口：非模态单实例 + 切换模块 + 角标同步
    with patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.mail_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.service_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.power_module.run_bg", lambda *a, **kw: None):
        plg.show_panel("oa")
        win = plg._panel_win
        assert isinstance(win, StuAssistantWindow)
        assert win.isModal() is False
        assert win.current_module() == "oa"
        assert "2新" in win._nav_buttons["oa"].text()
        assert "3" in win._nav_buttons["mail"].text()
        assert "1待缴" in win._nav_buttons["power"].text()

        plg.show_panel("power")
        assert plg._panel_win is win
        assert win.current_module() == "power"

        plg.show_panel("settings")
        assert win.current_module() == "settings"

        win.close()
        qapp.processEvents()
        assert plg._panel_win is None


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
