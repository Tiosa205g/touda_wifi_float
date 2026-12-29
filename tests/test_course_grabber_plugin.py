"""教务自动抢课附属插件（配置、时间匹配、限流客户端、状态机、主插件联动与离屏 UI）测试。"""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, setTheme

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGINS_DIR = REPO_ROOT / "plugins"
ASSISTANT_DIR = PLUGINS_DIR / "汕大助手"
GRABBER_DIR = ASSISTANT_DIR / "course_grabber"
for p in (REPO_ROOT, PLUGINS_DIR, ASSISTANT_DIR, GRABBER_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))


def _app():
    return QApplication.instance() or QApplication([])


def _load_grabber_plugin():
    from src.plugin_manager import discover_plugins

    recs = discover_plugins(str(PLUGINS_DIR))
    rec = next((r for r in recs if r["id"] == "汕大助手/course_grabber"), None)
    assert rec is not None and rec["cls"] is not None, f"未发现抢课附属插件: {rec}"
    return rec["module"], rec["cls"], recs


def _wait_until(pred, timeout: float = 6.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


def test_subplugin_discovery_ordering_hidden_menu_and_nuitka():
    """附属插件紧跟汕大助手排序、不实现 get_menu、且 Nuitka 扫描排除本地子包。"""
    from src.plugin_manager import Manager, _peek_plugin_meta_static, _peek_plugin_parent_id_static

    _mod, cls, recs = _load_grabber_plugin()
    g_rec = next(r for r in recs if r["id"] == "汕大助手/course_grabber")
    p_rec = next(r for r in recs if r["id"] == "汕大助手")

    assert _peek_plugin_parent_id_static(g_rec) == "汕大助手"
    static_name, static_desc = _peek_plugin_meta_static(g_rec)
    assert static_name == "教务自动抢课" and "汕大助手" in static_desc
    assert not hasattr(cls, "get_menu"), "附属插件不应实现 get_menu()"

    mgr = object.__new__(Manager)
    mgr._registry = {
        "汕大助手/course_grabber": g_rec,  # 故意反序
        "汕大助手": p_rec,
    }
    mgr._parent_ids = {
        "汕大助手/course_grabber": "汕大助手",
        "汕大助手": "",
    }
    p_obj = MagicMock()
    g_obj = MagicMock()
    g_obj.get_parent_id.return_value = "汕大助手"
    mgr.plugins = [
        {"id": "汕大助手", "name": "汕大助手", "description": "parent", "object": p_obj},
        {"id": "汕大助手/course_grabber", "name": "教务自动抢课", "description": "child", "object": g_obj},
    ]
    mgr._disabled_meta = {}
    mgr._errors = {}

    entries = mgr.get_plugin_entries()
    assert [e["id"] for e in entries] == ["汕大助手", "汕大助手/course_grabber"]
    child = entries[1]
    assert child["is_subplugin"] is True
    assert child["parent_id"] == "汕大助手"
    assert child["parent_name"] == "汕大助手"
    assert child["parent_state"] == "enabled"

    # Nuitka 依赖扫描必须排除 course_grabber_core 和 stu_assistant_core
    spec = importlib.util.spec_from_file_location(
        "gen_nuitka_plugin_deps_cg_test",
        str(REPO_ROOT / "scripts" / "gen_nuitka_plugin_deps.py"),
    )
    assert spec and spec.loader
    n_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(n_mod)
    local_mods = n_mod._collect_local_plugin_modules(PLUGINS_DIR)
    assert "stu_assistant_core" in local_mods
    assert "course_grabber_core" in local_mods


def test_config_store_roundtrip_and_b64_password(tmp_path):
    """GrabberConfigStore 原子持久化 settings 与 targets，自定义密码 Base64 编解码。"""
    from course_grabber_core.models import (
        GrabTarget,
        GrabberConfigStore,
        GrabberSettings,
        decode_b64,
        encode_b64,
    )

    cfg_path = tmp_path / "grabber.toml"
    store = GrabberConfigStore(cfg_path)

    s_default, t_default = store.load()
    assert s_default.dry_run is True
    assert s_default.min_request_interval_sec == pytest.approx(2.5)
    assert t_default == []
    assert cfg_path.is_file()

    settings = GrabberSettings(
        credential_source="custom",
        custom_username="24demo",
        custom_password_b64=encode_b64("p@ssw0rd!"),
        dry_run=False,
        min_request_interval_sec=3.0,
        round_keyword="正选",
    )
    targets = [
        GrabTarget(
            course_type="inplan",
            course_code="CST2010A",
            course_name="操作系统",
            teachers=["张三", "李四"],
            exclude_teachers=["王五"],
            weekdays=[1, 3],
            start_section=3,
            end_section=5,
            time_match_mode="contained",
            campus="桑浦山",
            group_tag="核心课",
            priority=2,
        ),
        GrabTarget(
            course_type="public",
            public_category=2,
            keyword="音乐",
            priority=1,
        ),
    ]
    ok, err = store.save_all(settings, targets)
    assert ok is True, err

    s_loaded, t_loaded = store.load()
    assert s_loaded.credential_source == "custom"
    assert s_loaded.custom_username == "24demo"
    assert decode_b64(s_loaded.custom_password_b64) == "p@ssw0rd!"
    assert s_loaded.dry_run is False
    assert s_loaded.min_request_interval_sec == pytest.approx(3.0)
    assert s_loaded.round_keyword == "正选"
    assert len(t_loaded) == 2
    assert t_loaded[0].priority == 1 and t_loaded[0].course_code == "CST2010A"
    assert t_loaded[1].priority == 2 and t_loaded[1].public_category == 2
    assert "p@ssw0rd!" not in cfg_path.read_text(encoding="utf-8")


def test_sksj_parser_matcher_and_catalog_infer():
    """测试 sksj 多格式解析、overlap/contained、教师/校区/余量/冲突及课程库类型推导。"""
    from course_grabber_core.matcher import (
        infer_target_from_catalog_item,
        match_course,
        parse_sksj_slots,
    )
    from course_grabber_core.models import CourseCandidate, GrabTarget

    slots = parse_sksj_slots("1-16(周) 星期一 [03-04节]<br/>1-16(单周) 周三 第2大节<br/>2-16(双周) 周五 8-10")
    assert len(slots) == 3
    assert slots[0]["weekday"] == 1 and slots[0]["sections"] == [3, 4]
    assert slots[1]["weekday"] == 3 and slots[1]["sections"] == [3, 4, 5]
    assert slots[2]["weekday"] == 5 and slots[2]["sections"] == [8, 9, 10]
    assert parse_sksj_slots("线上自习 1-16周") == []

    cand = CourseCandidate(
        lesson_id="L001",
        enroll_id="C001",
        code="CST2010A",
        name="操作系统",
        teacher="张三, 赵六",
        raw_time="1-16(周) 星期一 [03-04节]<br/>1-16(周) 星期三 [06-07节]",
        time_text="1-16(周) 星期一 [03-04节]\n1-16(周) 星期三 [06-07节]",
        campus="桑浦山校区",
        remaining="5",
        remaining_int=5,
        conflict_note="",
    )

    # overlap 命中周一 3-4 节
    t_overlap = GrabTarget(
        course_code="CST2010",
        teachers=["张三"],
        weekdays=[1],
        start_section=3,
        end_section=5,
        time_match_mode="overlap",
        campus="桑浦山",
    )
    assert match_course(t_overlap, cand)[0] is True

    # contained 拒绝，因为周三 6-7 节不在周一 3-5 节内
    t_contained = GrabTarget(
        course_code="CST2010",
        weekdays=[1],
        start_section=3,
        end_section=5,
        time_match_mode="contained",
    )
    ok_c, reason_c = match_course(t_contained, cand)
    assert ok_c is False and "包含模式" in reason_c

    # contained 允许周一和周三 3-7 节
    t_contained_ok = GrabTarget(
        course_code="CST2010",
        weekdays=[1, 3],
        start_section=3,
        end_section=7,
        time_match_mode="contained",
    )
    assert match_course(t_contained_ok, cand)[0] is True

    # 排除教师、校区、已满、冲突
    assert match_course(GrabTarget(exclude_teachers=["赵六"]), cand)[0] is False
    assert match_course(GrabTarget(campus="东海岸"), cand)[0] is False
    cand_full = CourseCandidate(**{**cand.to_dict(), "remaining": "0", "remaining_int": 0})
    assert match_course(GrabTarget(filter_full=True), cand_full)[0] is False
    assert match_course(GrabTarget(filter_full=False), cand_full)[0] is True
    cand_conf = CourseCandidate(**{**cand.to_dict(), "conflict_note": "与高数冲突"})
    assert match_course(GrabTarget(filter_conflict=True), cand_conf)[0] is False

    # 无排课时间且设置了时间约束 -> 拒配
    cand_notime = CourseCandidate(**{**cand.to_dict(), "raw_time": "", "time_text": ""})
    assert match_course(GrabTarget(weekdays=[1]), cand_notime)[0] is False

    # 课程库推导
    pub_info = infer_target_from_catalog_item({
        "code": "ART1001",
        "name": "钢琴欣赏",
        "general_cat": "艺术教育课",
        "dept": "艺术学院",
        "credit": "2",
    })
    assert pub_info["course_type"] == "public" and pub_info["public_category"] == 2
    in_info = infer_target_from_catalog_item({
        "code": "CST2010A",
        "name": "操作系统",
        "nature": "专业必修",
    })
    assert in_info["course_type"] == "inplan" and in_info["public_category"] == 0


def _make_mock_jw_server(state: dict):
    """创建本地 Mock STU SSO + Qiangzhi XSXK HTTP 服务器。"""

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8", cookies: list[str] | None = None):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            for c in cookies or ():
                self.send_header("Set-Cookie", c)
            self.end_headers()
            self.wfile.write(raw)

        def _is_authed(self) -> bool:
            return f"JSESSIONID={state['session_id']}" in self.headers.get("Cookie", "")

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query, keep_blank_values=True)
            state["requests"].append(("GET", u.path, dict(qs)))

            if u.path == "/":
                if self._is_authed():
                    self._send(200, "<html><title>首页</title></html>")
                else:
                    self._send(200, '<form id="fm1" action="/sso/login" method="post"><input name="lt" value="LT1"><input name="username"><input name="password"></form>')
                return

            if u.path == "/sso/login":
                self._send(200, '<form id="fm1" action="/sso/login" method="post"><input name="lt" value="LT1"><input name="username"><input name="password"></form>')
                return

            if state.get("rate_limit_next", 0) > 0:
                state["rate_limit_next"] -= 1
                self._send(200, "<script>alert('温馨提示：您操作系统过于频繁，已被注销登录');top.location.href='https://sso.stu.edu.cn/logout'</script>")
                return

            if not self._is_authed():
                self._send(200, '<form id="fm1" action="/sso/login"></form>')
                return

            if u.path == "/jsxsd/framework/blankPage.jsp":
                self._send(200, "<html>ok</html>")
                return

            if u.path == "/jsxsd/xsxk/xklc_list":
                if not state["round_open"]:
                    self._send(200, "<table><tbody></tbody></table>")
                    return
                html = (
                    "<table><tbody>"
                    "<tr><td>2026-2027-2</td><td>预选预览</td><td>2026-12-20</td>"
                    "<td><a onclick=\"jrxk('0','11111111111111111111111111111111','')\">预览</a></td></tr>"
                    "<tr><td>2026-2027-2</td><td>第一轮正选</td><td>2026-12-28</td>"
                    "<td><a onclick=\"jrxk('1','ABCDEF0123456789ABCDEF0123456789','')\">进入选课</a></td></tr>"
                    "</tbody></table>"
                )
                self._send(200, html)
                return

            if u.path == "/jsxsd/xsxk/newXsxkzx":
                state["entered_xkid"] = qs.get("jx0502zbid", [""])[0]
                self._send(200, "<html>workspace ok</html>")
                return

            if u.path == "/jsxsd/xsxk/selectBottom":
                state["bottom_called"] = True
                self._send(200, "<html>bottom ok</html>")
                return

            if u.path in ("/jsxsd/xsxkkc/getBxqjxk", "/jsxsd/xsxkkc/getGgxxk"):
                val = "1" if state.get("captcha_enabled") else "0"
                self._send(200, f'<html><input id="sfyzmxk" value="{val}"/></html>')
                return

            if u.path in ("/jsxsd/xsxkkc/bxqjhxkOper", "/jsxsd/xsxkkc/ggxxkxkOper", "/jsxsd/xsxkkc/knjxkOper", "/jsxsd/xsxkkc/fawxkOper"):
                state["enroll_calls"].append((u.path, {k: v[0] for k, v in qs.items()}))
                resp = state.get("enroll_handler", lambda _p, _q: {"success": [True], "message": "选课成功"})(u.path, qs)
                self._send(200, json.dumps(resp, ensure_ascii=False), "application/json; charset=utf-8")
                return

            self._send(404, "")

        def do_POST(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query, keep_blank_values=True)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            state["requests"].append(("POST", u.path, dict(qs)))

            if u.path == "/sso/login":
                state["login_count"] += 1
                self._send(200, "<html>ok</html>", cookies=[f"JSESSIONID={state['session_id']}; Path=/"])
                return

            if state.get("rate_limit_next", 0) > 0:
                state["rate_limit_next"] -= 1
                self._send(200, "<script>alert('温馨提示：您操作系统过于频繁，已被注销登录');top.location.href='https://sso.stu.edu.cn/logout'</script>")
                return

            if not self._is_authed():
                self._send(200, '<form id="fm1" action="/sso/login"></form>')
                return

            if u.path == "/jsxsd/xkgl/loadXsxkjgList":
                rows_html = "".join(
                    f"<tr><td>1</td><td>已选课</td><td>{code}</td><td>教师</td><td>32</td><td>2</td><td>必修</td><td>专业</td><td></td></tr>"
                    for code in state.get("selected_codes", ())
                )
                html = f"<table class='layui-table'><tr><th>序号</th><th>课程名称</th><th>课程编号</th><th>上课教师</th><th>总学时</th><th>学分</th><th>属性</th><th>性质</th><th>分组</th></tr>{rows_html}</table>"
                self._send(200, html)
                return

            search_ep_map = {
                "/jsxsd/xsxkkc/xsxkBxqjhxk": "inplan",
                "/jsxsd/xsxkkc/xsxkGgxxkxk": "public",
                "/jsxsd/xsxkkc/xsxkKnjxk": "knj",
                "/jsxsd/xsxkkc/xsxkFawxk": "faw",
            }
            if u.path in search_ep_map:
                # 校验完整 DataTables 键是否携带
                assert "mDataProp_13=czOper" in body and "iColumns=14" in body
                ctype = search_ep_map[u.path]
                if ctype in state.get("unavailable_types", ()):
                    self._send(404, "")
                    return
                kw = qs.get("kcxx", [""])[0]
                szjylb = qs.get("szjylb", [""])[0]
                if "catalog_by_type" in state:
                    pool = state["catalog_by_type"].get(ctype, ())
                else:
                    pool = state.get("catalog_rows", ())
                rows = [
                    r for r in pool
                    if ((not kw) or (kw in r["kch"] or kw in r["kcmc"]))
                    and (ctype != "public" or not szjylb or str(r.get("szjylb", "")) == str(szjylb))
                ]
                payload = {"aaData": rows, "iTotalRecords": len(rows), "iTotalDisplayRecords": len(rows)}
                self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
                return

            self._send(404, "")

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_engine_wait_round_dry_run_live_enroll_and_group_exclusion():
    """端到端：等待开窗 -> 选中正式轮次 -> Dry-Run 不提交 -> 正式模式提交 + 互斥组跳过 + 已选防重。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    state = {
        "session_id": "MOCKSID1",
        "login_count": 0,
        "round_open": False,
        "entered_xkid": "",
        "bottom_called": False,
        "selected_codes": ["ALREADY101"],
        "enroll_calls": [],
        "requests": [],
        "catalog_rows": [
            {
                "jx0404id": "L1", "jx02id": "C1", "kch": "CS101", "kcmc": "计算机导论",
                "skls": "张三", "sksj": "1-16(周) 星期一 [03-04节]", "skdd": "E101",
                "xqmc": "桑浦山校区", "xkrs": 30, "syrs": "5", "ctsm": "",
            },
            {
                "jx0404id": "L2", "jx02id": "C2", "kch": "CS102", "kcmc": "数据结构",
                "skls": "李四", "sksj": "1-16(周) 星期二 [03-04节]", "skdd": "E102",
                "xqmc": "桑浦山校区", "xkrs": 30, "syrs": 2, "ctsm": "",
            },
        ],
    }
    srv, base = _make_mock_jw_server(state)
    try:
        client = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        engine = CourseGrabberEngine(client)

        targets = [
            GrabTarget(id="t_already", course_type="inplan", course_code="ALREADY101", priority=1),
            GrabTarget(id="t_g1", course_type="inplan", course_code="CS101", group_tag="g_core", priority=2),
            GrabTarget(id="t_g2", course_type="public", keyword="数据结构", course_code="CS102", group_tag="g_core", priority=3),
        ]
        # 1. Dry-Run 模式等待开窗 -> 开窗后命中但不调用 *Oper
        s_dry = GrabberSettings(dry_run=True, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5, round_wait_interval_sec=0.5)
        ok, _ = engine.start("24test", "pwd", s_dry, targets)
        assert ok is True
        assert _wait_until(lambda: engine.get_snapshot()["state"] == "waiting_round", timeout=5.0)
        state["round_open"] = True
        assert _wait_until(lambda: engine.get_snapshot()["target_states"].get("t_g1", {}).get("status") == "matched", timeout=8.0)
        engine.stop(wait_sec=2.0)

        assert state["entered_xkid"] == "ABCDEF0123456789ABCDEF0123456789"
        assert state["bottom_called"] is True
        assert state["enroll_calls"] == [], "Dry-Run 绝不能调用选课提交接口"
        assert engine.get_snapshot()["target_states"]["t_already"]["status"] == "skipped_already"

        # 2. 正式模式：CS101 抢到后同组 CS102 自动 skipped_group，任务自动 completed
        engine.reset_target_states()
        s_live = GrabberSettings(dry_run=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5, round_wait_interval_sec=0.5)
        ok2, _ = engine.start("24test", "pwd", s_live, targets)
        assert ok2 is True
        assert _wait_until(lambda: engine.get_snapshot()["state"] == "completed", timeout=10.0)
        snap = engine.get_snapshot()
        assert snap["target_states"]["t_already"]["status"] == "skipped_already"
        assert snap["target_states"]["t_g1"]["status"] == "enrolled"
        assert snap["target_states"]["t_g2"]["status"] == "skipped_group"
        assert len(state["enroll_calls"]) == 1
        ep, q = state["enroll_calls"][0]
        assert ep == "/jsxsd/xsxkkc/bxqjhxkOper"
        assert q == {"kcid": "C1", "cfbs": "null", "jx0404id": "L1", "xkzy": "", "trjf": ""}
    finally:
        srv.shutdown()
        srv.server_close()


def test_engine_rate_limit_captcha_and_conflict_handling():
    """测试高频注销冷却重登、验证码开关暂停、标量 success:true 与冲突待确认保护。"""
    from course_grabber_core.client import XsxkClient, XsxkConflictPendingError, parse_enroll_response
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    # parse_enroll_response 兼容标量 true 和冲突待确认
    assert parse_enroll_response('{"success": true, "message": "选课成功"}') == (True, "选课成功")
    assert parse_enroll_response('{"success": [true], "message": "ok"}') == (True, "ok")
    with pytest.raises(XsxkConflictPendingError):
        parse_enroll_response('{"success": [true], "message": "还有冲突课程需要确认"}')

    # 1. 高频熔断冷却后自动重登恢复并抢课成功
    state = {
        "session_id": "MOCKSID2",
        "login_count": 0,
        "round_open": True,
        "rate_limit_next": 1,
        "enroll_calls": [],
        "requests": [],
        "catalog_rows": [
            {
                "jx0404id": "LP1", "jx02id": "CP1", "kch": "ART101", "kcmc": "赏析",
                "skls": "王老师", "sksj": "1-16(周) 星期四 [06-07节]", "skdd": "A201",
                "xqmc": "东海岸校区", "xkrs": 10, "syrs": "3", "ctsm": "",
            },
        ],
    }
    srv, base = _make_mock_jw_server(state)
    try:
        client = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        engine = CourseGrabberEngine(client)
        s = GrabberSettings(
            dry_run=False,
            min_request_interval_sec=0.3,
            poll_cycle_interval_sec=0.5,
            rate_limit_cooldown_sec=5.0,
        )
        t = [GrabTarget(id="t_pub", course_type="public", keyword="赏析", priority=1)]
        ok, _ = engine.start("u", "p", s, t)
        assert ok is True
        assert _wait_until(lambda: engine.get_snapshot()["state"] == "completed", timeout=15.0)
        assert engine.get_snapshot()["stats"]["rate_limit_count"] >= 1
        assert state["login_count"] >= 2
        assert state["enroll_calls"][0][0] == "/jsxsd/xsxkkc/ggxxkxkOper"

        # 2. 验证码开关开启 -> 立即 captcha_paused
        state["captcha_enabled"] = True
        state["enroll_calls"].clear()
        engine.reset_target_states()
        ok2, _ = engine.start("u", "p", s, t)
        assert ok2 is True
        assert _wait_until(lambda: engine.get_snapshot()["state"] == "captcha_paused", timeout=8.0)
        assert state["enroll_calls"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_parent_assistant_integration_pause_and_ui_button(tmp_path):
    """汕大助手联动：抢课运行中暂停教务后台轮询；JwPageWidget 按钮按附属插件启停显隐。"""
    _app()
    from stu_assistant_core import jw_module

    spec = importlib.util.spec_from_file_location("stu_assistant_cg_int", str(ASSISTANT_DIR / "main.py"))
    assert spec and spec.loader
    a_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(a_mod)

    plg = a_mod.Plugin()
    plg._disabled = False
    plg._jw_polling = False
    plg._jw_warming = False
    plg.jw_client = MagicMock()
    plg.api = MagicMock()

    grabber_mock = MagicMock()
    grabber_mock.should_pause_parent_jw_poll.return_value = True
    plg.api.get_plugin.return_value = grabber_mock

    assert plg.is_course_grabber_pausing_jw() is True
    plg._jw_grade_poll_tick()
    plg._warmup_jw_summary()
    plg.jw_client.fetch_grades_bundle.assert_not_called()
    plg.jw_client.fetch_warmup_summary.assert_not_called()

    # 测试 JwPageWidget 快捷按钮动态显隐
    plg.jw_store = MagicMock()
    plg.jw_store.load_course_catalog.return_value = {"courses": {}, "sync_state": {}}
    plg.jw_store.load.return_value = None
    plg.get_current_account = lambda: {"name": "24demo", "pwd": "x"}
    page = jw_module.JwPageWidget(plg)
    try:
        assert not page.btnCourseGrabber.isHidden()
        plg.api.get_plugin.return_value = None
        page.refresh_grabber_entry()
        assert page.btnCourseGrabber.isHidden()
    finally:
        page.close()


def test_offscreen_ui_dialogs_and_plugins_interface(tmp_path):
    """离屏 UI 冒烟：主控台、目标编辑器、课程库选择器、主题切换与 PluginsInterface 渲染。"""
    app = _app()
    from src.plugin_manager import Api, Manager
    from ui.windows.settings_window import PluginsInterface

    mod, cls, recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "cg_ui.toml"

    # 准备模拟 course_catalog.json
    cat_dir = tmp_path / "stu_assistant_cache" / "jw"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / "course_catalog.json").write_text(
        json.dumps({
            "courses": {
                "ART1001": {"code": "ART1001", "name": "美术鉴赏", "credit": "2", "dept": "艺术学院", "general_cat": "艺术教育课", "leader": "陈老师"}
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        mgr = object.__new__(Manager)
        api.pm = mgr
        mgr.api = api
        mgr._registry = {
            "汕大助手": next(r for r in recs if r["id"] == "汕大助手"),
            "汕大助手/course_grabber": next(r for r in recs if r["id"] == "汕大助手/course_grabber"),
        }
        mgr._parent_ids = {"汕大助手": "", "汕大助手/course_grabber": "汕大助手"}
        plg = cls()
        assert plg.start(api) is True

        # 课程库选择器
        from course_grabber_core.ui_dialog import CatalogPickerDialog, CourseGrabberDialog, TargetEditDialog
        picker = CatalogPickerDialog(api)
        assert picker.table.rowCount() == 1
        picker.table.selectRow(0)
        picker._on_confirm()
        prefill = picker.selected_prefill()
        assert prefill and prefill["course_code"] == "ART1001" and prefill["public_category"] == 2
        picker.close()

        # 目标编辑器
        editor = TargetEditDialog(api)
        editor.editCode.setText("CST2010A")
        editor.editName.setText("操作系统")
        editor.chkWeekdays[1].setChecked(True)
        editor._set_section_preset(3, 5)
        editor._on_save()
        t_res = editor.result_target()
        assert t_res is not None and t_res.weekdays == [1] and t_res.start_section == 3 and t_res.end_section == 5
        editor.close()

        # 主控制台 + 明暗主题切换
        dlg = CourseGrabberDialog(plg)
        dlg.show()
        app.processEvents()
        setTheme(Theme.LIGHT)
        dlg._on_theme_changed()
        setTheme(Theme.DARK)
        dlg._on_theme_changed()
        dlg.close()

        # PluginsInterface 渲染附属插件缩进
        mgr.plugins = [
            {"id": "汕大助手", "name": "汕大助手", "description": "主插件", "object": MagicMock()},
            {"id": "汕大助手/course_grabber", "name": "教务自动抢课", "description": "附属插件", "object": plg},
        ]
        mgr._disabled_meta = {}
        mgr._errors = {}
        iface = PluginsInterface(pm=mgr)
        try:
            assert iface.listWidget.count() == 2
            assert "└ 教务自动抢课" in iface.listWidget.item(1).text()
            iface.listWidget.setCurrentRow(1)
            iface._on_select_row(1)
            assert iface.parentPill.isVisibleTo(iface)
            assert "附属 · 汕大助手" in iface.parentPill.text()
        finally:
            iface.deleteLater()

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_progress_course_unfinished_and_infer():
    """测试学业进度未完成判定与课程体系/通识7类/校外学分的选课类型推导。"""
    from course_grabber_core.matcher import (
        infer_target_from_progress_course,
        is_course_unfinished,
    )

    assert is_course_unfinished({"status": "未完成"}) is True
    assert is_course_unfinished({"status": "未修"}) is True
    assert is_course_unfinished({"status": "未通过"}) is True
    assert is_course_unfinished({"status": ""}) is True
    assert is_course_unfinished({"status": "已完成"}) is False
    assert is_course_unfinished({"status": "正修读"}) is False
    assert is_course_unfinished({"status": "在修"}) is False
    assert is_course_unfinished({"status": "免修"}) is False

    # 课程体系进度 -> inplan
    c_in = infer_target_from_progress_course(
        {"code": "civ3010a", "name": "混凝土结构", "nature": "专业选修课", "credit": 3.0},
        section="category",
        group_name="专业选修课程",
    )
    assert c_in["course_type"] == "inplan"
    assert c_in["public_category"] == 0
    assert c_in["course_code"] == "CIV3010A"
    assert c_in["keyword"] == "CIV3010A"
    assert "专业选修课程" in c_in["note"]

    # 通识 7 大类别 -> public + 精确 szjylb 1..7
    expected_cats = [
        ("体育课", 1),
        ("艺术教育课", 2),
        ("书院实践（劳动）课程", 3),
        ("公民与社会选修课", 4),
        ("文化与价值选修课", 5),
        ("科学与科学方法选修课", 6),
        ("其他通识课", 7),
    ]
    for gname, expected_id in expected_cats:
        res = infer_target_from_progress_course(
            {"code": "GEN1001", "name": f"测试{gname}", "credit": 2.0},
            section="general",
            group_name=gname,
        )
        assert res["course_type"] == "public", gname
        assert res["public_category"] == expected_id, gname
        assert gname in res["note"]

    # 院外/校外学分：普通课 -> faw，公选/通识性质 -> public
    out_faw = infer_target_from_progress_course(
        {"code": "LAW2001", "name": "民法总论", "nature": "专业选修课", "credit": 2.0},
        section="outside",
        group_name="院外/校外课程",
    )
    assert out_faw["course_type"] == "faw" and out_faw["public_category"] == 0

    out_pub = infer_target_from_progress_course(
        {"code": "ART2002", "name": "西方音乐史", "nature": "公共选修课", "credit": 2.0},
        section="outside",
        group_name="院外/校外课程",
        catalog_item={"general_cat": "艺术教育课"},
    )
    assert out_pub["course_type"] == "public" and out_pub["public_category"] == 2


def test_progress_picker_dialog_and_priority_entries(tmp_path):
    """离屏测试 ProgressCoursePickerDialog 双视图、默认仅未完成、搜索、单/批量选取与优先入口。"""
    app = _app()
    from PySide6.QtCore import QItemSelectionModel
    from src.plugin_manager import Api, Manager

    mod, cls, recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "cg_prog.toml"

    from course_grabber_core.ui_dialog import (
        CourseGrabberDialog,
        ProgressCoursePickerDialog,
        TargetEditDialog,
        _account_hash,
    )

    acc_hash = _account_hash("24demo")
    jw_dir = tmp_path / "stu_assistant_cache" / "jw"
    acc_dir = jw_dir / acc_hash
    acc_dir.mkdir(parents=True, exist_ok=True)

    # 准备课程库元信息（补充考核方式与网络课）
    (jw_dir / "course_catalog.json").write_text(
        json.dumps({
            "courses": {
                "CIV3010A": {"code": "CIV3010A", "name": "混凝土结构", "assess": "考试", "is_online": "否", "dept": "工学院"},
                "PED1099A": {"code": "PED1099A", "name": "网球提高", "assess": "考查", "is_online": "否", "dept": "体育部"},
                "HOS1002": {"code": "HOS1002", "name": "心理健康", "assess": "考查", "is_online": "是", "dept": "通识部"},
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    # 故意把已完成体系放前面，验证弹窗按未完成优先排序
    progress_payload = {
        "source": "topyfajd",
        "title": "培养方案学业进度",
        "required_total": 100.0,
        "earned_total": 60.0,
        "in_progress_total": 10.0,
        "remaining_total": 30.0,
        "cached_at": "2026-12-28 12:00:00",
        "categories": [
            {
                "name": "专业基础课程",
                "status": "已完成",
                "required": 20.0, "earned": 20.0, "in_progress": 0.0, "remaining": 0.0,
                "courses": [
                    {"code": "MAT1001", "name": "微积分", "nature": "专业基础课", "attr": "必修", "credit": 4.0, "term": "1", "status": "已完成"},
                ],
            },
            {
                "name": "专业选修课程",
                "status": "未完成",
                "required": 12.0, "earned": 3.0, "in_progress": 2.0, "remaining": 7.0,
                "courses": [
                    {"code": "CIV1001", "name": "制图基础", "nature": "专业选修课", "attr": "选修", "credit": 3.0, "term": "1", "status": "已完成"},
                    {"code": "CIV2001", "name": "钢结构设计", "nature": "专业选修课", "attr": "选修", "credit": 2.0, "term": "4", "status": "正修读"},
                    {"code": "CIV3010A", "name": "混凝土结构", "nature": "专业选修课", "attr": "选修", "credit": 3.0, "term": "5", "status": "未完成"},
                    {"code": "CIV3020A", "name": "桥梁工程", "nature": "专业选修课", "attr": "选修", "credit": 2.0, "term": "6", "status": "未完成"},
                ],
            },
        ],
        "general_edu": [
            {
                "name": "艺术教育课",
                "status": "已完成",
                "required": 2.0, "earned": 2.0, "in_progress": 0.0, "remaining": 0.0,
                "courses": [
                    {"code": "AED1001", "name": "合唱", "nature": "公共选修课", "credit": 2.0, "status": "已完成"},
                ],
            },
            {
                "name": "体育课",
                "status": "未完成",
                "required": 4.0, "earned": 2.0, "in_progress": 1.0, "remaining": 1.0,
                "courses": [
                    {"code": "PED1010A", "name": "排球", "nature": "公共选修课", "credit": 1.0, "status": "已完成"},
                    {"code": "PED1099A", "name": "网球提高", "nature": "公共选修课", "credit": 1.0, "status": "未完成"},
                ],
            },
        ],
        "outside_college": {
            "required": 2.0, "earned": 0.0, "in_progress": 0.0, "remaining": 2.0,
            "courses": [
                {"code": "EXT1001", "name": "跨校创新实践", "nature": "院外选修", "credit": 2.0, "status": "未完成"},
                {"code": "HOS1002", "name": "心理健康", "nature": "公共选修课", "credit": 2.0, "status": "未完成"},
            ],
        },
    }
    (acc_dir / "progress.json").write_text(json.dumps(progress_payload, ensure_ascii=False), encoding="utf-8")

    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        mgr = object.__new__(Manager)
        api.pm = mgr
        mgr.api = api
        mgr._registry = {
            "汕大助手": next(r for r in recs if r["id"] == "汕大助手"),
            "汕大助手/course_grabber": next(r for r in recs if r["id"] == "汕大助手/course_grabber"),
        }
        mgr._parent_ids = {"汕大助手": "", "汕大助手/course_grabber": "汕大助手"}
        mgr.plugins = []
        plg = cls()
        assert plg.start(api) is True

        # 1. 多选模式：未完成体系排前 + 默认仅未完成课程 + 搜索 + 批量加入
        picker = ProgressCoursePickerDialog(plg, multi_select=True)
        try:
            assert picker.tableCategories.rowCount() == 2
            assert picker.tableCategories.item(0, 0).text() == "专业选修课程"
            assert picker.tableCategories.item(1, 0).text() == "专业基础课程"

            # 默认勾选「仅显示未完成课程」，应排除 已完成 与 正修读，仅剩 2 门
            assert picker.chkOnlyUnfinished.isChecked() is True
            assert picker.tableCatCourses.rowCount() == 2
            assert picker.tableCatCourses.item(0, 0).text() == "CIV3010A"
            assert picker.tableCatCourses.item(0, 4).text() == "考试"  # 来自 course_catalog.json 补齐

            # 取消勾选后显示全部 4 门
            picker.chkOnlyUnfinished.setChecked(False)
            assert picker.tableCatCourses.rowCount() == 4
            picker.chkOnlyUnfinished.setChecked(True)
            assert picker.tableCatCourses.rowCount() == 2

            # 搜索过滤
            picker.editSearch.setText("桥梁")
            assert picker.tableCatCourses.rowCount() == 1
            assert picker.tableCatCourses.item(0, 0).text() == "CIV3020A"
            picker.editSearch.clear()
            assert picker.tableCatCourses.rowCount() == 2

            # 批量多选并确认
            sm = picker.tableCatCourses.selectionModel()
            sm.select(picker.tableCatCourses.model().index(0, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
            sm.select(picker.tableCatCourses.model().index(1, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
            picker._update_action_buttons()
            assert "批量直接加入 (2)" in picker.btnBatchAdd.text()
            picker._on_batch_add()
            assert picker.selected_action() == "batch"
            prefills = picker.selected_prefills()
            assert [p["course_code"] for p in prefills] == ["CIV3010A", "CIV3020A"]
            assert all(p["course_type"] == "inplan" for p in prefills)

            # 切换到「通识与校外学分」标签：体育课与院外/校外课程排前
            picker._switch_view("general")
            assert picker.tableGeneral.rowCount() == 3
            gen_names = [picker.tableGeneral.item(r, 0).text() for r in range(3)]
            assert gen_names[:2] == ["体育课", "院外/校外课程"]
            assert gen_names[2] == "艺术教育课"

            # 选中体育课 -> 未完成网球提高 -> szjylb == 1
            picker.tableGeneral.selectRow(0)
            assert picker.tableGenCourses.rowCount() == 1
            assert picker.tableGenCourses.item(0, 0).text() == "PED1099A"
            picker.tableGenCourses.selectRow(0)
            picker._on_edit_single()
            assert picker.selected_action() == "edit_single"
            sp = picker.selected_prefill()
            assert sp and sp["course_type"] == "public" and sp["public_category"] == 1

            # 选中院外/校外课程 -> 验证 EXT1001 为 faw，HOS1002 为 public
            picker.tableGeneral.selectRow(1)
            assert picker.tableGenCourses.rowCount() == 2
            sm_g = picker.tableGenCourses.selectionModel()
            sm_g.clearSelection()
            sm_g.select(picker.tableGenCourses.model().index(0, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
            sm_g.select(picker.tableGenCourses.model().index(1, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
            picker._on_batch_add()
            out_map = {p["course_code"]: p for p in picker.selected_prefills()}
            assert out_map["EXT1001"]["course_type"] == "faw"
            assert out_map["HOS1002"]["course_type"] == "public"

            # 主题切换冒烟
            setTheme(Theme.LIGHT)
            picker._on_theme_changed()
            setTheme(Theme.DARK)
            picker._on_theme_changed()
            app.processEvents()
        finally:
            picker.close()

        # 2. 单选模式（从 TargetEditDialog 打开）
        single_picker = ProgressCoursePickerDialog(plg, multi_select=False)
        try:
            assert single_picker.btnBatchAdd is None
            assert single_picker.btnEditSingle.text() == "导入所选课程"
        finally:
            single_picker.close()

        # 3. 确认主控台与目标编辑弹窗均将「从学业进度选取」作为首要按钮
        dlg = CourseGrabberDialog(plg)
        try:
            assert dlg.btnAddFromProgress.text() == "从学业进度选取"
            assert dlg.btnAddTarget.text() == "手动添加"
        finally:
            dlg.close()

        editor = TargetEditDialog(plg)
        try:
            assert editor.btnImportProgress.text() == "从学业进度选取填充"
            assert editor.btnImportCatalog.text() == "从全校课程库导入"
        finally:
            editor.close()

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_catalog_picker_large_search_performance_and_no_resize_to_contents(tmp_path):
    """5,000 条课程库下无 ResizeToContents 且连续搜索耗时极低、计数准确。"""
    app = _app()
    from PySide6.QtWidgets import QHeaderView
    from src.plugin_manager import Api
    from course_grabber_core.ui_dialog import CatalogPickerDialog

    _mod, _cls, _recs = _load_grabber_plugin()
    cat_dir = tmp_path / "stu_assistant_cache" / "jw"
    cat_dir.mkdir(parents=True, exist_ok=True)
    courses = {}
    for i in range(5000):
        code = f"CRS{i:04d}"
        courses[code] = {
            "code": code,
            "name": f"测试课程{i}" + (" 人工智能导论" if i == 4321 else " 系统原理"),
            "credit": "2",
            "dept": "工学院" if i % 2 == 0 else "文学院",
            "general_cat": "科学与科学方法选修课" if i % 5 == 0 else "",
            "nature": "专业选修课",
            "leader": f"教师{i % 30}",
        }
    (cat_dir / "course_catalog.json").write_text(
        json.dumps({"courses": courses}, ensure_ascii=False),
        encoding="utf-8",
    )

    api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
    picker = CatalogPickerDialog(api)
    try:
        hdr = picker.table.horizontalHeader()
        for c in range(picker.table.columnCount()):
            assert hdr.sectionResizeMode(c) != QHeaderView.ResizeToContents
        picker.show()
        app.processEvents()

        t0 = time.perf_counter()
        # 宽泛筛选（命中数 > 200，验证截断与计数文案）
        picker.editSearch.setText("系统原理")
        picker._apply_filter()
        app.processEvents()
        assert picker.table.rowCount() == 200
        assert "显示前 200 / 4999 门" in picker.lblCount.text()

        # 精确筛选
        picker.editSearch.setText("人工智能导论")
        picker._apply_filter()
        app.processEvents()
        assert picker.table.rowCount() == 1
        assert picker.table.item(0, 0).text() == "CRS4321"
        assert "命中 1 门" in picker.lblCount.text()

        # 再次回到宽泛筛选（验证 setRowCount(0) + setUpdatesEnabled(False) 不卡死）
        picker.editSearch.setText("")
        picker._apply_filter()
        app.processEvents()
        elapsed = time.perf_counter() - t0
        assert picker.table.rowCount() == 200
        assert elapsed < 1.0, f"全校课程库连续筛选耗时过高: {elapsed:.3f}s"
    finally:
        picker.close()


def test_target_table_native_checkbox_and_resize_stability(tmp_path):
    """目标表使用原生 CheckStateRole 复选框（无 cellWidget）、缩放窗口不漂移且轮询不无谓重建。"""
    app = _app()
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QHeaderView
    from src.plugin_manager import Api, Manager
    from course_grabber_core.models import GrabTarget
    from course_grabber_core.ui_dialog import CourseGrabberDialog

    mod, cls, recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "cg_resize.toml"
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        mgr = object.__new__(Manager)
        api.pm = mgr
        mgr.api = api
        mgr._registry = {
            "汕大助手": next(r for r in recs if r["id"] == "汕大助手"),
            "汕大助手/course_grabber": next(r for r in recs if r["id"] == "汕大助手/course_grabber"),
        }
        mgr._parent_ids = {"汕大助手": "", "汕大助手/course_grabber": "汕大助手"}
        mgr.plugins = []
        plg = cls()
        assert plg.start(api) is True

        plg.targets = [
            GrabTarget(id="t1", enabled=True, course_type="inplan", course_code="CS101", course_name="课程一", priority=1),
            GrabTarget(id="t2", enabled=False, course_type="public", keyword="音乐", priority=2),
            GrabTarget(id="t3", enabled=True, course_type="inplan", course_code="CS103", course_name="课程三", priority=3),
        ]
        plg.save_targets(plg.targets)

        dlg = CourseGrabberDialog(plg)
        try:
            dlg.show()
            app.processEvents()

            tbl = dlg.tableTargets
            hdr = tbl.horizontalHeader()
            for c in range(tbl.columnCount()):
                assert hdr.sectionResizeMode(c) != QHeaderView.ResizeToContents
            assert hdr.sectionResizeMode(0) == QHeaderView.Fixed
            assert tbl.columnWidth(0) == 50

            # 无 cellWidget，使用原生可勾选 item
            assert tbl.rowCount() == 3
            for r in range(3):
                assert tbl.cellWidget(r, 0) is None
                item = tbl.item(r, 0)
                assert item is not None
                assert bool(item.flags() & Qt.ItemIsUserCheckable)
            assert tbl.item(0, 0).checkState() == Qt.Checked
            assert tbl.item(1, 0).checkState() == Qt.Unchecked

            # 勾选切换回写并持久化
            tbl.item(1, 0).setCheckState(Qt.Checked)
            app.processEvents()
            assert plg.targets[1].enabled is True
            _s, reloaded = plg.store.load()
            assert reloaded[1].enabled is True

            # 记录当前 item 对象引用，确认无变更刷新时不重建表格
            item_ref_0 = tbl.item(0, 0)
            for w, h in ((760, 540), (1280, 820), (800, 600)):
                dlg.resize(w, h)
                app.processEvents()
                dlg._refresh_from_snapshot()
                app.processEvents()
                assert tbl.columnWidth(0) == 50
                assert tbl.cellWidget(0, 0) is None
                for r in range(3):
                    rect = tbl.visualItemRect(tbl.item(r, 0))
                    row_rect = tbl.visualItemRect(tbl.item(r, 1))
                    assert rect.top() == row_rect.top()
                    assert rect.height() == row_rect.height()
                    assert rect.left() == 0
                    assert rect.width() == 50
            assert tbl.item(0, 0) is item_ref_0

            # tableMatched 也不使用 cellWidget 或 ResizeToContents
            m_hdr = dlg.tableMatched.horizontalHeader()
            for c in range(dlg.tableMatched.columnCount()):
                assert m_hdr.sectionResizeMode(c) != QHeaderView.ResizeToContents
            dlg._refresh_matched_table([{
                "code": "CS101", "name": "课程一", "teacher": "张", "time_text": "周一 1-2",
                "campus": "桑浦山", "location": "E101", "remaining": "3", "status": "试运行命中",
                "course_type": "inplan", "lesson_id": "L1", "enroll_id": "C1",
            }])
            assert dlg.tableMatched.cellWidget(0, 6) is None
        finally:
            dlg.close()

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_xsxk_client_relogin_same_user_no_false_hijack_and_error_classification():
    """同账号复用不误报代理接管；会话失效先清 Cookie 再登录；区分 WebVPN/HTTP/未开放/真接管错误。"""
    from course_grabber_core.client import (
        XsxkClient,
        XsxkError,
        XsxkRoundNotOpenError,
    )

    js_redirect = (
        "<script>(function(g){})(globalThis);</script>"
        "<script>proxyLoc(window.location).href='https://sso.stu.edu.cn/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F'</script>"
    )
    sso_form = (
        '<form id="fm1" action="/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F" method="post">'
        '<input type="hidden" name="execution" value="e1s1">'
        '<input name="username"><input name="password"></form>'
    )

    def _resp(status=200, text="", url="https://jw.stu.edu.cn/", headers=None):
        r = MagicMock()
        r.status_code = status
        r.url = url
        r.content = text.encode("utf-8")
        r.text = text
        r.headers = dict(headers or {})
        return r

    cli = XsxkClient(min_interval_sec=0.3)
    try:
        server = {
            "sid": "SID1",
            "tgc_alive": True,
            "mode": "normal",
            "login_posts": 0,
            "keepalive_hits": 0,
            "cookies_at_root": [],
            "renew_seen": False,
        }

        def fake_request(method, url, **kwargs):
            if server["mode"] == "webvpn_expired":
                return _resp(503, "WebVPN 会话 TWFID 已过期", url=url, headers={"X-STU-WebVPN-Error": "TWFID-Expired"})
            if server["mode"] == "http_503":
                return _resp(503, "<html>Service Unavailable</html>", url=url)
            if server["mode"] == "not_open":
                return _resp(200, "<html>当前未开放选课，请稍后再试</html>", url=url)
            if server["mode"] == "true_hijack":
                return _resp(200, "<html><title>已被代理接管</title></html>", url="https://jw.stu.edu.cn/jsxsd/main")

            if method == "GET" and url.endswith("/jsxsd/framework/blankPage.jsp"):
                server["keepalive_hits"] += 1
                if server["tgc_alive"] and cli.session.cookies.get("JSESSIONID") == server["sid"]:
                    return _resp(200, "<html>ok</html>", url=url)
                return _resp(200, sso_form, url="https://sso.stu.edu.cn/login")

            if method == "GET" and url.rstrip("/") == "https://jw.stu.edu.cn":
                server["cookies_at_root"].append(cli.session.cookies.get("TGC"))
                return _resp(200, js_redirect, url="https://jw.stu.edu.cn/")

            if method == "GET" and "sso.stu.edu.cn/login" in url:
                if "renew=true" in url:
                    server["renew_seen"] = True
                    return _resp(200, sso_form, url=url)
                # 模拟残余 TGC 触发自动跳转回 jw（无 fm1）
                if cli.session.cookies.get("TGC"):
                    return _resp(200, "<html><title>已登录首页</title></html>", url="https://jw.stu.edu.cn/jsxsd/framework/xsMain.jsp")
                return _resp(200, sso_form, url=url)

            if method == "POST" and "sso.stu.edu.cn/login" in url:
                server["login_posts"] += 1
                cli.session.cookies.set("TGC", "TGT-OWN", domain="sso.stu.edu.cn")
                cli.session.cookies.set("JSESSIONID", server["sid"], domain="jw.stu.edu.cn")
                return _resp(200, "<html><title>教务首页</title></html>", url="https://jw.stu.edu.cn/jsxsd/framework/xsMain.jsp")

            raise AssertionError(f"unexpected {method} {url}")

        cli.session.request = fake_request

        # 1. 首次登录成功
        cli.login("24demo", "pwd")
        assert server["login_posts"] == 1
        assert cli._logged_user == "24demo"

        # 2. 同账号再次 login() 且服务端会话有效 -> blankPage.jsp 快速复用，不误报代理接管
        cli.login("24demo", "pwd")
        assert server["keepalive_hits"] == 1
        assert server["login_posts"] == 1

        # 3. 服务端会话失效但本地仍残余 TGC -> 先清空 Cookie 再干净登录，不误报代理接管
        server["tgc_alive"] = False
        cli.session.cookies.set("TGC", "TGT-STALE", domain="sso.stu.edu.cn")
        cli.login("24demo", "pwd")
        assert server["login_posts"] == 2
        assert server["cookies_at_root"][-1] is None

        # 4. WebVPN TWFID 过期 -> 明确报错
        server["mode"] = "webvpn_expired"
        with pytest.raises(XsxkError, match="TWFID"):
            cli.login("24demo", "pwd")
        assert cli._logged_user == ""

        # 5. 非 200 HTTP 状态 -> 明确报 HTTP 503
        server["mode"] = "http_503"
        with pytest.raises(XsxkError, match="HTTP 503"):
            cli.login("24demo", "pwd")

        # 6. 系统维护/未开放 -> 抛出 XsxkRoundNotOpenError
        server["mode"] = "not_open"
        with pytest.raises(XsxkRoundNotOpenError, match="未开放"):
            cli.login("24demo", "pwd")

        # 7. renew=true 后仍被外部代理静默接管 -> 正确报错且 _logged_user 清空
        server["mode"] = "true_hijack"
        with pytest.raises(XsxkError, match="自动接管"):
            cli.login("24demo", "pwd")
        assert cli._logged_user == ""
    finally:
        cli.close()


def test_round_time_range_parsing_daily_window_and_pick_round():
    """测试选课时间窗解析（含单日期兼容、预告行）、pick_round/pick_upcoming_round 与每日开放时段。"""
    from datetime import datetime
    from course_grabber_core.client import parse_rounds_html, pick_round, pick_upcoming_round
    from course_grabber_core.models import is_within_daily_window, parse_time_range

    assert parse_time_range("2026-12-30 12:30 ~ 2027-01-05 17:00") == (
        "2026-12-30 12:30:00",
        "2027-01-05 17:00:00",
    )
    assert parse_time_range("2026-12-30 12:30~17:00") == (
        "2026-12-30 12:30:00",
        "2026-12-30 17:00:00",
    )
    assert parse_time_range("2026-12-30 至 2027-01-05") == (
        "2026-12-30 00:00:00",
        "2027-01-05 23:59:59",
    )
    assert parse_time_range("2026-12-30 09:00") == ("2026-12-30 09:00:00", "")
    # 单个纯日期必须返回空，保证现有单测与简略页面兼容
    assert parse_time_range("2026-12-28") == ("", "")

    html = (
        "<table><tbody>"
        "<tr><td>2026-2027-2</td><td>已结束补选</td><td>2026-12-20 09:00~2026-12-21 17:00</td>"
        "<td><a onclick=\"jrxk('1','AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA','')\">进入选课</a></td></tr>"
        "<tr><td>2026-2027-2</td><td>第一轮正选</td><td>2026-12-30 12:30~2027-01-05 17:00</td>"
        "<td>未开始</td></tr>"
        "<tr><td>2026-2027-2</td><td>预选预览</td><td>2026-12-28 08:00~2027-01-05 17:00</td>"
        "<td><a onclick=\"jrxk('0','BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB','')\">预览</a></td></tr>"
        "<tr><td>2026-2027-2</td><td>即时选课</td><td>2026-12-29 08:00~2026-12-29 20:00</td>"
        "<td><a onclick=\"jrxk('1','CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC','')\">进入选课</a></td></tr>"
        "</tbody></table>"
    )
    rounds = parse_rounds_html(html)
    assert len(rounds) == 4
    r_ended, r_upcoming, r_preview, r_open = rounds
    assert r_upcoming.xkid == "" and r_upcoming.op_text == "未开始"
    now = datetime(2026, 12, 29, 13, 0, 0)
    assert r_ended.time_status(now) == "ended"
    assert r_upcoming.time_status(now) == "not_started"
    assert r_preview.time_status(now) == "preview"
    assert r_open.time_status(now) == "open"

    # 跳过已结束、未开始、预览，精确选中开放中
    assert pick_round(rounds, "", now=now).xkid == "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"
    # 存在其他开放轮次时按优先级回退至开放轮次；仅含已结束/未开始/预览时返回 None 并由 pick_upcoming_round 命中预告行
    assert pick_round(rounds, "第一轮正选", now=now).xkid == "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC"
    assert pick_round([r_ended, r_upcoming, r_preview], "第一轮正选", now=now) is None
    assert pick_upcoming_round(rounds, "第一轮正选", now=now).name == "第一轮正选"

    # 每日开放时段（普通 + 跨零点）
    ok_d, nxt_d = is_within_daily_window(datetime(2026, 12, 29, 7, 30), "08:00", "23:00")
    assert ok_d is False and nxt_d == datetime(2026, 12, 29, 8, 0, 0)
    ok_d2, nxt_d2 = is_within_daily_window(datetime(2026, 12, 29, 23, 30), "08:00", "23:00")
    assert ok_d2 is False and nxt_d2 == datetime(2026, 12, 30, 8, 0, 0)
    assert is_within_daily_window(datetime(2026, 12, 29, 12, 0), "08:00", "23:00") == (True, None)
    assert is_within_daily_window(datetime(2026, 12, 29, 23, 30), "22:00", "06:00") == (True, None)
    assert is_within_daily_window(datetime(2026, 12, 29, 12, 0), "22:00", "06:00") == (
        False,
        datetime(2026, 12, 29, 22, 0, 0),
    )


def test_engine_scheduled_wait_pre_login_clock_sync_and_window_end():
    """测试服务器 Date 校时、auto_follow_round_time 自动倒计时+预登录、schedule_end 与每日时段休眠。"""
    from datetime import datetime, timedelta
    from email.utils import format_datetime
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import (
        GrabTarget,
        GrabberSettings,
        RoundInfo,
        format_datetime_str,
    )

    # 1. 服务器 Date 校时（模拟本机慢 10s）
    cli = XsxkClient(min_interval_sec=0.3)
    try:
        fake_r = MagicMock()
        fake_r.headers = {"Date": format_datetime(datetime.now().astimezone() + timedelta(seconds=10))}
        cli._update_server_clock(fake_r)
        assert cli.is_clock_synced() is True
        assert 8.0 <= cli.get_clock_offset_sec() <= 12.0
    finally:
        cli.close()

    # 2. auto_follow_round_time 发现未开始轮次 -> scheduled_wait -> pre_login -> 到点进入
    mock_cli = MagicMock()
    mock_cli.limiter = MagicMock(request_count=0)
    mock_cli.get_clock_offset_sec.return_value = 0.0
    mock_cli.is_clock_synced.return_value = False
    mock_cli.now_dt.side_effect = lambda: datetime.now()
    mock_cli._logged_user = "u"
    login_calls = []
    mock_cli.login.side_effect = lambda u, p, ev=None: login_calls.append(time.monotonic())

    open_at = datetime.now() + timedelta(seconds=1.6)
    end_at = open_at + timedelta(seconds=60)
    round_state = {"calls": 0}

    def fake_fetch_rounds(ev=None):
        round_state["calls"] += 1
        if datetime.now() < open_at:
            return [RoundInfo(
                term="2026-2027-2",
                name="第一轮正选",
                time_range=f"{format_datetime_str(open_at)}~{format_datetime_str(end_at)}",
                round_type="0",
                xkid="",
                start_time=format_datetime_str(open_at),
                end_time=format_datetime_str(end_at),
                op_text="未开始",
            )]
        return [RoundInfo(
            term="2026-2027-2",
            name="第一轮正选",
            time_range=f"{format_datetime_str(open_at)}~{format_datetime_str(end_at)}",
            round_type="1",
            xkid="ABCDEF0123456789ABCDEF0123456789",
            start_time=format_datetime_str(open_at),
            end_time=format_datetime_str(end_at),
            op_text="进入选课",
        )]

    mock_cli.fetch_rounds.side_effect = fake_fetch_rounds
    mock_cli.enter_round.return_value = {"xkid": "ABCDEF0123456789ABCDEF0123456789", "captcha_required": False}
    mock_cli.fetch_selected_course_codes.return_value = set()
    mock_cli.search_courses.return_value = ([], 0)

    eng = CourseGrabberEngine(mock_cli)
    s_auto = GrabberSettings(
        dry_run=True,
        auto_follow_round_time=True,
        pre_login_sec=15,
        min_request_interval_sec=0.3,
        poll_cycle_interval_sec=0.5,
        round_wait_interval_sec=10.0,
    )
    ok, _ = eng.start("u", "p", s_auto, [GrabTarget(id="t1", course_code="CS101")])
    assert ok is True
    assert _wait_until(lambda: eng.get_snapshot()["state"] == "scheduled_wait", timeout=2.0)
    assert eng.get_snapshot()["next_open_at"] != ""
    assert _wait_until(lambda: mock_cli.enter_round.called, timeout=5.0)
    eng.stop(wait_sec=2.0)

    # 3. schedule_end 到达 -> window_ended 终态（留出整秒裕量，避免 strftime 截断毫秒导致已过期）
    soon_end = datetime.now() + timedelta(seconds=2.5)
    s_end = GrabberSettings(
        dry_run=True,
        schedule_enabled=True,
        schedule_end=format_datetime_str(soon_end),
        min_request_interval_sec=0.3,
        poll_cycle_interval_sec=0.5,
        round_wait_interval_sec=2.0,
    )
    mock_cli.fetch_rounds.side_effect = lambda ev=None: []
    s_end.auto_follow_round_time = False
    ok2, msg2 = eng.start("u", "p", s_end, [GrabTarget(id="t1", course_code="CS101")])
    assert ok2 is True, msg2
    assert _wait_until(lambda: eng.get_snapshot()["state"] == "window_ended", timeout=6.0)

    # 4. daily_window_enabled 不在时段 -> outside_hours
    far_start = (datetime.now() + timedelta(hours=2)).strftime("%H:%M")
    far_end = (datetime.now() + timedelta(hours=3)).strftime("%H:%M")
    s_daily = GrabberSettings(
        dry_run=True,
        daily_window_enabled=True,
        daily_window_start=far_start,
        daily_window_end=far_end,
        pre_login_sec=15,
    )
    ok3, _ = eng.start("u", "p", s_daily, [GrabTarget(id="t1", course_code="CS101")])
    assert ok3 is True
    assert _wait_until(lambda: eng.get_snapshot()["state"] == "outside_hours", timeout=2.0)
    eng.stop(wait_sec=2.0)

    # 5. 已过期的 schedule_end 启动时直接拒绝
    past_end = format_datetime_str(datetime.now() - timedelta(minutes=5))
    ok4, msg4 = eng.start(
        "u", "p",
        GrabberSettings(schedule_enabled=True, schedule_end=past_end),
        [GrabTarget(id="t1", course_code="CS101")],
    )
    assert ok4 is False and "已过" in msg4


def test_ui_dialog_toast_calls_and_open_time_settings_smoke(tmp_path, monkeypatch):
    """验证 ui_dialog 所有 show_toast 参数顺序正确（零 TypeError）及开放时间设置 UI 保存/重载/主题切换。"""
    app = _app()
    from src.plugin_manager import Api, Manager
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.ui_dialog import CourseGrabberDialog, TargetEditDialog

    toast_calls = []

    def spy_show_toast(kind, title, content, duration=3000, parent=None, logger=None):
        assert kind in ("info", "success", "warning", "error"), kind
        assert isinstance(title, str) and title
        assert isinstance(content, str)
        toast_calls.append((kind, title, content, parent))

    monkeypatch.setattr(ui_mod, "show_toast", spy_show_toast)

    mod, cls, recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "cg_toast.toml"
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        mgr = object.__new__(Manager)
        api.pm = mgr
        mgr.api = api
        mgr._registry = {
            "汕大助手": next(r for r in recs if r["id"] == "汕大助手"),
            "汕大助手/course_grabber": next(r for r in recs if r["id"] == "汕大助手/course_grabber"),
        }
        mgr._parent_ids = {"汕大助手": "", "汕大助手/course_grabber": "汕大助手"}
        mgr.plugins = []
        plg = cls()
        assert plg.start(api) is True

        dlg = CourseGrabberDialog(plg)
        try:
            dlg.show()
            app.processEvents()

            # 依次触发所有高频 toast 路径
            dlg._on_reset_states()
            dlg._on_dry_run_toggled(False)
            dlg._on_dry_run_toggled(True)
            dlg._on_start_stop_clicked()  # 空目标 warning
            dlg._on_fill_detected_round()  # 无检测轮次 warning

            # 注入检测轮次并测试自动填入
            dlg.plugin.engine._last_rounds = [{
                "term": "2026-2027-2",
                "name": "第一轮正选",
                "time_range": "2026-12-30 12:30~2027-01-05 17:00",
                "start_time": "2026-12-30 12:30:00",
                "end_time": "2027-01-05 17:00:00",
                "status": "not_started",
                "status_label": "未开始",
            }]
            dlg._on_fill_detected_round()
            assert dlg.swScheduleEnabled.isChecked() is True
            assert dlg.editScheduleStart.text() == "2026-12-30 12:30:00"
            assert dlg.editScheduleEnd.text() == "2027-01-05 17:00:00"

            # 非法日期拦截
            dlg.editScheduleStart.setText("not-a-date")
            dlg._on_save_settings()
            assert toast_calls[-1][0] == "warning"

            # 合法保存并重载验证
            dlg.editScheduleStart.setText("2026-12-30 12:30:00")
            dlg.spnPreLoginSec.setValue(120)
            dlg.swDailyWindow.setChecked(True)
            dlg.editDailyStart.setText("07:30")
            dlg.editDailyEnd.setText("23:30")
            dlg._on_save_settings()
            assert toast_calls[-1][0] == "success"

            s_loaded, _ = plg.store.load()
            assert s_loaded.schedule_enabled is True
            assert s_loaded.schedule_start == "2026-12-30 12:30:00"
            assert s_loaded.pre_login_sec == 120
            assert s_loaded.daily_window_enabled is True
            assert s_loaded.daily_window_start == "07:30"

            # 模拟无凭据点击检测轮次
            api.wifi.name = ""
            api.wifi.password = ""
            api.webvpn.name = ""
            api.webvpn.password = ""
            dlg._on_check_rounds()

            # 目标编辑器校验失败 toast
            ed = TargetEditDialog(plg)
            try:
                ed.spnStartSec.setValue(5)
                ed.spnEndSec.setValue(2)
                ed._on_save()
                ed.spnStartSec.setValue(0)
                ed.spnEndSec.setValue(0)
                ed._on_save()
            finally:
                ed.close()

            # 明暗主题切换冒烟
            setTheme(Theme.LIGHT)
            dlg._on_theme_changed()
            setTheme(Theme.DARK)
            dlg._on_theme_changed()
            assert len(toast_calls) >= 10
        finally:
            dlg.close()

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_xsxk_client_clock_snapshot_and_reset_never_block_during_inflight_io():
    """后台线程占用 client._lock 执行 I/O 时，时钟查询、get_snapshot、engine.start、reset_session 与 close 均须非阻塞返回。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    cli = XsxkClient(min_interval_sec=0.3)
    entered = threading.Event()
    release = threading.Event()
    close_called = threading.Event()
    cli.session.cookies.set("TGC", "TGT-INITIAL", domain="sso.stu.edu.cn")
    orig_close = cli.session.close

    def tracked_close():
        close_called.set()
        return orig_close()

    def slow_req(method, url, **kwargs):
        entered.set()
        release.wait(timeout=5.0)
        r = MagicMock()
        r.status_code = 200
        r.url = "https://jw.stu.edu.cn/jsxsd/framework/xsMain.jsp"
        r.content = b"<html>ok</html>"
        r.text = "<html>ok</html>"
        r.headers = {}
        return r

    cli.session.request = slow_req
    cli.session.close = tracked_close

    # 1. 后台线程进入耗时 login() 占用 client._lock
    def bg_login():
        try:
            cli.login("24demo", "pwd")
        except Exception:
            pass

    th = threading.Thread(target=bg_login, daemon=True)
    th.start()
    assert entered.wait(timeout=2.0)

    try:
        eng = CourseGrabberEngine(cli)

        t0 = time.monotonic()
        _ = cli.now_dt()
        _ = cli.get_clock_offset_sec()
        _ = cli.is_clock_synced()
        snap = eng.get_snapshot()
        assert isinstance(snap, dict)
        elapsed_snap = time.monotonic() - t0
        assert elapsed_snap < 0.2, f"快照/时钟查询被 client._lock 阻塞: {elapsed_snap:.3f}s"

        # reset_session 在 I/O 期间必须立即返回且置 _reset_pending
        t1 = time.monotonic()
        cli.reset_session()
        elapsed_reset = time.monotonic() - t1
        assert elapsed_reset < 0.2, f"reset_session 被阻塞: {elapsed_reset:.3f}s"
        assert cli._reset_pending is True
        assert cli._logged_user == ""

        # engine.start() 同样必须立即返回（含内部状态刷新）
        t2 = time.monotonic()
        ok, _ = eng.start(
            "24demo",
            "pwd",
            GrabberSettings(dry_run=True, min_request_interval_sec=0.3),
            [GrabTarget(id="t1", course_code="CS101")],
        )
        elapsed_start = time.monotonic() - t2
        assert ok is True
        assert elapsed_start < 0.2, f"engine.start 被阻塞: {elapsed_start:.3f}s"
        eng.stop(wait_sec=0.0)

        # 放行第一个 login() 后，延迟 reset 必须被落盘清理
        release.set()
        th.join(timeout=3.0)
        eng.stop(wait_sec=1.0)
        assert cli._reset_pending is False
        assert cli.session.cookies.get("TGC") is None
        assert cli._logged_user == ""

        # 2. 验证 close() 在锁被占用时亦非阻塞，放行后自动关闭会话
        entered.clear()
        release.clear()
        th2 = threading.Thread(target=bg_login, daemon=True)
        th2.start()
        assert entered.wait(timeout=3.0)

        t3 = time.monotonic()
        cli.close()
        elapsed_close = time.monotonic() - t3
        assert elapsed_close < 0.2, f"close 被阻塞: {elapsed_close:.3f}s"
        assert cli._close_pending is True

        release.set()
        th2.join(timeout=3.0)
        assert close_called.is_set() is True
        assert cli._close_pending is False
    finally:
        release.set()
        th.join(timeout=2.0)
        eng.stop(wait_sec=1.0)
        orig_close()


def test_auto_course_type_models_and_validation(tmp_path):
    """GrabTarget 默认 auto、TOML 往返持久化及 auto 空关键词校验。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberConfigStore, GrabberSettings

    t_default = GrabTarget()
    assert t_default.course_type == "auto"
    s_default = GrabberSettings()
    assert s_default.auto_fallback_course_type is True

    store = GrabberConfigStore(tmp_path / "auto_cfg.toml")
    ok, err = store.save_all(
        GrabberSettings(auto_fallback_course_type=False),
        [GrabTarget(id="ta", keyword="线性代数"), GrabTarget(id="tb", course_type="unknown_type", course_code="CS200")],
    )
    assert ok is True, err
    s_loaded, t_loaded = store.load()
    assert s_loaded.auto_fallback_course_type is False
    assert t_loaded[0].course_type == "auto"
    assert t_loaded[1].course_type == "auto"

    cli = XsxkClient(min_interval_sec=0.3)
    try:
        eng = CourseGrabberEngine(cli)
        ok_s, msg_s = eng.start("u", "p", GrabberSettings(), [GrabTarget(id="empty", course_type="auto")])
        assert ok_s is False and "自动识别" in msg_s
    finally:
        cli.close()


def test_auto_course_type_probe_pin_and_live_enroll():
    """auto 模式按序探测 inplan -> public -> knj，命中后锁定类型并在正式模式调用 knjxkOper。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    state = {
        "session_id": "AUTOSID1",
        "login_count": 0,
        "round_open": True,
        "enroll_calls": [],
        "requests": [],
        "catalog_by_type": {
            "inplan": [],
            "public": [],
            "knj": [
                {
                    "jx0404id": "LK1", "jx02id": "CK1", "kch": "MAT201", "kcmc": "高等代数",
                    "skls": "陈老师", "sksj": "1-16(周) 星期二 [03-04节]", "skdd": "E203",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "3", "ctsm": "",
                }
            ],
            "faw": [],
        },
    }
    srv, base = _make_mock_jw_server(state)
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        eng = CourseGrabberEngine(cli)
        target = [GrabTarget(id="t_auto", course_type="auto", course_code="MAT201", priority=1)]

        # 1. Dry-run：首次探测 inplan -> public -> knj；后续轮次应已锁定只查 knj（单次请求）
        s_dry = GrabberSettings(dry_run=True, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok, _ = eng.start("u", "p", s_dry, target)
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["target_states"].get("t_auto", {}).get("status") == "matched", timeout=8.0)
        assert _wait_until(lambda: eng.get_snapshot()["stats"]["cycle_count"] >= 2, timeout=8.0)
        eng.stop(wait_sec=2.0)

        snap = eng.get_snapshot()
        assert snap["target_states"]["t_auto"]["resolved_type"] == "knj"
        assert any("自动识别" in log["message"] and "专业内跨年级选课" in log["message"] for log in snap["logs"])
        search_paths = [p for m, p, _q in state["requests"] if m == "POST" and p.startswith("/jsxsd/xsxkkc/")]
        assert search_paths[:3] == [
            "/jsxsd/xsxkkc/xsxkBxqjhxk",
            "/jsxsd/xsxkkc/xsxkGgxxkxk",
            "/jsxsd/xsxkkc/xsxkKnjxk",
        ]
        # 锁定后的第 2 轮仅请求 knj
        assert search_paths[3] == "/jsxsd/xsxkkc/xsxkKnjxk"
        assert state["enroll_calls"] == []

        # 2. 正式模式：应调用 /jsxsd/xsxkkc/knjxkOper
        eng.reset_target_states()
        state["enroll_calls"].clear()
        s_live = GrabberSettings(dry_run=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok2, _ = eng.start("u", "p", s_live, target)
        assert ok2 is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=10.0)
        assert len(state["enroll_calls"]) == 1
        assert state["enroll_calls"][0][0] == "/jsxsd/xsxkkc/knjxkOper"
    finally:
        srv.shutdown()
        srv.server_close()


def test_cross_type_fallback_public_relax_and_disabled():
    """测试具体类型跨标签兜底、公选指定类别放宽及关闭兜底时的严格限制。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    state = {
        "session_id": "FBSID1",
        "login_count": 0,
        "round_open": True,
        "enroll_calls": [],
        "requests": [],
        "catalog_by_type": {
            "inplan": [],
            "public": [
                {
                    "jx0404id": "LP9", "jx02id": "CP9", "kch": "GEN501", "kcmc": "哲学导论",
                    "skls": "周老师", "sksj": "1-16(周) 星期三 [06-07节]", "skdd": "A101",
                    "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "4", "ctsm": "", "szjylb": "5",
                }
            ],
            "knj": [],
            "faw": [
                {
                    "jx0404id": "LF1", "jx02id": "CF1", "kch": "LAW101", "kcmc": "法学概论",
                    "skls": "赵老师", "sksj": "1-16(周) 星期五 [03-04节]", "skdd": "D101",
                    "xqmc": "东海岸校区", "xkrs": 10, "syrs": "2", "ctsm": "",
                }
            ],
        },
    }
    srv, base = _make_mock_jw_server(state)
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        eng = CourseGrabberEngine(cli)

        # 1. inplan 目标实际在 faw，且 public_category=2 实际在 szjylb=5 -> 默认兜底全部命中并提交正确接口
        targets = [
            GrabTarget(id="t_faw", course_type="inplan", course_code="LAW101", priority=1),
            GrabTarget(id="t_pub", course_type="public", public_category=2, course_code="GEN501", priority=2),
        ]
        s_on = GrabberSettings(dry_run=False, auto_fallback_course_type=True, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok, _ = eng.start("u", "p", s_on, targets)
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=12.0)
        eps = [ep for ep, _q in state["enroll_calls"]]
        assert "/jsxsd/xsxkkc/fawxkOper" in eps
        assert "/jsxsd/xsxkkc/ggxxkxkOper" in eps
        assert eng.get_snapshot()["target_states"]["t_faw"]["resolved_type"] == "faw"
        assert eng.get_snapshot()["target_states"]["t_pub"]["resolved_type"] == "public"

        # 2. 关闭 auto_fallback_course_type 后，严格停留在 inplan，不再探测 faw
        eng.reset_target_states()
        state["requests"].clear()
        state["enroll_calls"].clear()
        s_off = GrabberSettings(dry_run=True, auto_fallback_course_type=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok2, _ = eng.start("u", "p", s_off, [GrabTarget(id="t_strict", course_type="inplan", course_code="LAW101")])
        assert ok2 is True
        assert _wait_until(
            lambda: "第 1 轮扫描" in str(eng.get_snapshot()["target_states"].get("t_strict", {}).get("detail") or ""),
            timeout=6.0,
        )
        eng.stop(wait_sec=2.0)
        search_paths = [p for m, p, _q in state["requests"] if m == "POST" and p.startswith("/jsxsd/xsxkkc/")]
        assert search_paths and all(p == "/jsxsd/xsxkkc/xsxkBxqjhxk" for p in search_paths)
        assert eng.get_snapshot()["target_states"]["t_strict"]["status"] == "pending"
    finally:
        srv.shutdown()
        srv.server_close()


def test_partial_unavailable_tabs_and_multi_tab_same_code():
    """部分选课标签页返回 404 时跳过不可用页；同课程号分处不同页不同教师时精准命中目标教师。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    # 1. inplan 返回 404，public 正常 -> auto 跳过 inplan 命中 public 并标记 unavailable
    state = {
        "session_id": "PARTSID1",
        "login_count": 0,
        "round_open": True,
        "unavailable_types": ["inplan"],
        "enroll_calls": [],
        "requests": [],
        "catalog_by_type": {
            "public": [
                {
                    "jx0404id": "LP2", "jx02id": "CP2", "kch": "MUS101", "kcmc": "合唱",
                    "skls": "林老师", "sksj": "1-16(周) 星期四 [08-09节]", "skdd": "M101",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "6", "ctsm": "",
                }
            ],
            "knj": [],
            "faw": [],
        },
    }
    srv, base = _make_mock_jw_server(state)
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        eng = CourseGrabberEngine(cli)
        s = GrabberSettings(dry_run=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok, _ = eng.start("u", "p", s, [GrabTarget(id="t_p", course_type="auto", course_code="MUS101")])
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=10.0)
        assert state["enroll_calls"][0][0] == "/jsxsd/xsxkkc/ggxxkxkOper"
        assert "inplan" in eng._unavailable_types

        # 2. 全部标签页均 404 -> 回退 waiting_round，不崩
        state["unavailable_types"] = ["inplan", "public", "knj", "faw"]
        eng.reset_target_states()
        s_wait = GrabberSettings(dry_run=True, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5, round_wait_interval_sec=2.0)
        ok2, _ = eng.start("u", "p", s_wait, [GrabTarget(id="t_all404", course_type="auto", course_code="MUS101")])
        assert ok2 is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "waiting_round", timeout=8.0)
        eng.stop(wait_sec=2.0)

        # 3. 同一课程编号在 inplan（张老师）与 knj（王老师）同时存在，期望王老师 -> 不止步于 inplan
        state["unavailable_types"] = []
        state["enroll_calls"].clear()
        state["catalog_by_type"] = {
            "inplan": [
                {
                    "jx0404id": "LI1", "jx02id": "CI1", "kch": "CS301", "kcmc": "编译原理",
                    "skls": "张老师", "sksj": "1-16(周) 星期一 [03-04节]", "skdd": "E101",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "3", "ctsm": "",
                }
            ],
            "public": [],
            "knj": [
                {
                    "jx0404id": "LK2", "jx02id": "CK2", "kch": "CS301", "kcmc": "编译原理",
                    "skls": "王老师", "sksj": "1-16(周) 星期三 [03-04节]", "skdd": "E202",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "5", "ctsm": "",
                }
            ],
            "faw": [],
        }
        eng.reset_target_states()
        ok3, _ = eng.start(
            "u", "p", s,
            [GrabTarget(id="t_mt", course_type="auto", course_code="CS301", teachers=["王老师"])],
        )
        assert ok3 is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=10.0)
        assert len(state["enroll_calls"]) == 1
        assert state["enroll_calls"][0][0] == "/jsxsd/xsxkkc/knjxkOper"
        assert state["enroll_calls"][0][1]["jx0404id"] == "LK2"
    finally:
        srv.shutdown()
        srv.server_close()


def test_ui_auto_course_type_and_fallback_setting(tmp_path, monkeypatch):
    """离屏 UI：TargetEditDialog 默认 auto 与说明文案，CourseGrabberDialog 展示箭头与保存开关。"""
    app = _app()
    from src.plugin_manager import Api, Manager
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.models import GrabTarget
    from course_grabber_core.ui_dialog import CourseGrabberDialog, TargetEditDialog

    toasts = []
    monkeypatch.setattr(ui_mod, "show_toast", lambda k, t, c, duration=3000, parent=None, logger=None: toasts.append((k, t, c)))

    mod, cls, recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "cg_auto_ui.toml"
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        mgr = object.__new__(Manager)
        api.pm = mgr
        mgr.api = api
        mgr._registry = {
            "汕大助手": next(r for r in recs if r["id"] == "汕大助手"),
            "汕大助手/course_grabber": next(r for r in recs if r["id"] == "汕大助手/course_grabber"),
        }
        mgr._parent_ids = {"汕大助手": "", "汕大助手/course_grabber": "汕大助手"}
        mgr.plugins = []
        plg = cls()
        assert plg.start(api) is True

        # 1. TargetEditDialog 默认 auto、提示文案更新、空关键词拒绝保存
        ed = TargetEditDialog(plg)
        try:
            assert ed.cmbType.currentData() == "auto"
            assert "依次检索" in ed.lblTypeHint.text()
            assert ed.catRowWrap.isHidden() is True
            ed._on_save()
            assert toasts and toasts[-1][0] == "warning" and "自动识别" in toasts[-1][2]
            idx_pub = ed.cmbType.findData("public")
            ed.cmbType.setCurrentIndex(idx_pub)
            assert "素质类别" in ed.lblTypeHint.text()
        finally:
            ed.close()

        # 2. CourseGrabberDialog 目标表显示 自动→专业跨年级 / 本学期计划→方案外/跨专业，并持久化开关
        plg.targets = [
            GrabTarget(id="t1", course_type="auto", course_code="MAT201", priority=1),
            GrabTarget(id="t2", course_type="inplan", course_code="LAW101", priority=2),
        ]
        plg.save_targets(plg.targets)

        dlg = CourseGrabberDialog(plg)
        try:
            dlg.show()
            app.processEvents()
            dlg._refresh_target_table(
                {
                    "t1": {"status": "matched", "resolved_type": "knj"},
                    "t2": {"status": "matched", "resolved_type": "faw"},
                },
                force=True,
            )
            assert dlg.tableTargets.item(0, 2).text() == "自动→专业跨年级"
            assert "专业内跨年级选课" in dlg.tableTargets.item(0, 2).toolTip()
            assert dlg.tableTargets.item(1, 2).text() == "本学期计划→方案外/跨专业"
            assert "原设定" in dlg.tableTargets.item(1, 2).toolTip()

            assert dlg.swAutoFallbackType.isChecked() is True
            dlg.swAutoFallbackType.setChecked(False)
            dlg._on_save_settings()
            s_loaded, _ = plg.store.load()
            assert s_loaded.auto_fallback_course_type is False
        finally:
            dlg.close()

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


