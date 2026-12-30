"""教务自动抢课附属插件（配置、时间匹配、限流客户端、状态机、主插件联动与离屏 UI）测试。"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta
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
    assert s_default.min_request_interval_sec == pytest.approx(1.5)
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
            department="计算机系",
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
    assert t_loaded[0].department == "计算机系"
    assert "campus" not in t_loaded[0].to_dict()
    assert t_loaded[1].priority == 2 and t_loaded[1].public_category == 2
    assert "p@ssw0rd!" not in cfg_path.read_text(encoding="utf-8")

    # 兼容旧 config.toml 遗留 campus 字段：静默忽略且不报错
    legacy_path = tmp_path / "legacy_campus.toml"
    legacy_path.write_text(
        '[settings]\ndry_run = true\n\n[[targets]]\n'
        'id = "old1"\nenabled = true\npriority = 1\ncourse_type = "inplan"\n'
        'course_code = "CST1001A"\ncampus = "桑浦山"\n',
        encoding="utf-8",
    )
    _ls, lt = GrabberConfigStore(legacy_path).load()
    assert len(lt) == 1 and lt[0].course_code == "CST1001A" and lt[0].department == ""


def test_sksj_parser_matcher_and_catalog_infer():
    """测试 sksj 多格式解析、overlap/contained、教师/开课单位/通选课类别/余量/冲突及课程库类型推导。"""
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
        department="计算机系",
        department_code="08",
        public_category=2,
        public_category_name="艺术教育课",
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
        department="计算机",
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

    # 排除教师、开课单位、通选课类别、已满、冲突
    assert match_course(GrabTarget(exclude_teachers=["赵六"]), cand)[0] is False
    assert match_course(GrabTarget(department="08"), cand)[0] is True
    assert match_course(GrabTarget(department="商学院, 计算机系"), cand)[0] is True
    assert match_course(GrabTarget(department="商学院"), cand)[0] is False
    cand_nodept = CourseCandidate(**{**cand.to_dict(), "department": "", "department_code": ""})
    assert match_course(GrabTarget(department="商学院"), cand_nodept)[0] is False
    assert match_course(GrabTarget(course_type="public", public_category=2), cand)[0] is True
    assert match_course(GrabTarget(course_type="public", public_category=5), cand)[0] is False
    assert match_course(GrabTarget(course_type="public", public_category=5), cand, ignore_public_category=True)[0] is True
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
            n_cols = tbl.columnCount()
            for c in range(n_cols - 1):
                assert hdr.sectionResizeMode(c) == QHeaderView.Interactive
            assert hdr.sectionResizeMode(n_cols - 1) == QHeaderView.Fixed
            assert tbl.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
            assert sum(tbl.columnWidth(c) for c in range(n_cols)) == tbl.viewport().width()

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
                col0_w = tbl.columnWidth(0)
                assert sum(tbl.columnWidth(c) for c in range(n_cols)) == tbl.viewport().width()
                assert tbl.horizontalScrollBar().maximum() == 0
                assert tbl.cellWidget(0, 0) is None
                for r in range(3):
                    rect = tbl.visualItemRect(tbl.item(r, 0))
                    row_rect = tbl.visualItemRect(tbl.item(r, 1))
                    assert rect.top() == row_rect.top()
                    assert rect.height() == row_rect.height()
                    assert rect.left() == 0
                    assert rect.width() == col0_w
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
            assert "通选课类别" in ed.lblTypeHint.text()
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


def _active_round_time_range() -> str:
    """生成相对当前本地时钟必然处于开放窗内的选课时间区间，避免跨时区（如 CI UTC）或跨日失效。"""
    now = datetime.now()
    start = (now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
    end = (now + timedelta(days=2)).strftime("%Y-%m-%d %H:%M")
    return f"{start}~{end}"


def _make_extended_mock_jw_server(state: dict):
    """支持 comeXkjglb、getKnjxk/getKzyxk、抽签模式壳页、分页与自定义 enroll_handler 的本地 Mock 服务器。"""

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

            if u.path == "/" and not self._is_authed():
                self._send(200, '<form id="fm1" action="/sso/login" method="post"><input name="username"><input name="password"></form>')
                return
            if u.path == "/sso/login":
                self._send(200, '<form id="fm1" action="/sso/login" method="post"><input name="username"><input name="password"></form>')
                return
            if not self._is_authed():
                self._send(200, '<form id="fm1" action="/sso/login"></form>')
                return

            if u.path == "/jsxsd/framework/blankPage.jsp":
                self._send(200, "<html>ok</html>")
                return
            if u.path == "/jsxsd/xsxk/xklc_list":
                term = state.get("round_term", "2027年春季学期")
                time_range = state.get("round_time_range") or _active_round_time_range()
                html = (
                    "<table><tbody>"
                    f"<tr><td>{term}</td><td>初选课</td><td>{time_range}</td>"
                    "<td><span onclick=\"jrxk('1','ABCDEF0123456789ABCDEF0123456789','0')\">进入选课</span></td></tr>"
                    "</tbody></table>"
                )
                self._send(200, html)
                return
            if u.path == "/jsxsd/xsxk/newXsxkzx":
                self._send(200, "<html>workspace ok</html>")
                return
            if u.path == "/jsxsd/xsxk/selectBottom":
                self._send(200, "<html>bottom ok</html>")
                return
            if u.path == "/jsxsd/xsxkjg/comeXkjglb":
                codes = state.get("round_selected_codes", ())
                rows_html = "".join(
                    f"<tr><td>{code}</td><td>已选课程</td><td>2</td><td>必修</td><td>张老师</td><td>周一 1-2</td><td>E101</td><td>桑浦山</td><td>计划</td><td>选中</td><td>退课</td></tr>"
                    for code in codes
                )
                html = (
                    "<table class='display'><thead><tr>"
                    "<th>课程编号</th><th>课程名</th><th>学分</th><th>课程属性</th><th>上课教师</th>"
                    "<th>上课时间</th><th>上课地点</th><th>上课校区</th><th>选修类型</th><th>选课状态</th><th>操作</th>"
                    f"</tr></thead><tbody>{rows_html}</tbody></table>"
                )
                self._send(200, html)
                return

            shell_map = {
                "/jsxsd/xsxkkc/getBxqjxk": "inplan",
                "/jsxsd/xsxkkc/getGgxxk": "public",
                "/jsxsd/xsxkkc/getKnjxk": "knj",
                "/jsxsd/xsxkkc/getKzyxk": "faw",
            }
            if u.path in shell_map:
                ct = shell_map[u.path]
                if "custom_shells" in state and ct in state["custom_shells"]:
                    self._send(200, state["custom_shells"][ct])
                    return
                yzm = "1" if state.get("captcha_types") and ct in state["captcha_types"] else "0"
                qycq = "1" if state.get("lottery_enabled") else "0"
                sfym_html = "" if (state.get("lottery_enabled") and not state.get("lottery_has_sfym")) else '<input type="checkbox" id="sfym" name="sfym"/>'
                self._send(
                    200,
                    f'<html><input id="sfyzmxk" value="{yzm}"/>{sfym_html}'
                    f'<script>var qycqxk = "{qycq}"; var cqxklx = "1";</script></html>',
                )
                return

            if u.path in (
                "/jsxsd/xsxkkc/bxqjhxkOper",
                "/jsxsd/xsxkkc/ggxxkxkOper",
                "/jsxsd/xsxkkc/knjxkOper",
                "/jsxsd/xsxkkc/fawxkOper",
            ):
                flat_q = {k: v[0] for k, v in qs.items()}
                state["enroll_calls"].append((u.path, flat_q))
                handler = state.get("enroll_handler", lambda _p, _q: {"success": [True], "message": "选课成功"})
                self._send(200, json.dumps(handler(u.path, flat_q), ensure_ascii=False), "application/json; charset=utf-8")
                return

            self._send(404, "")

        def do_POST(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query, keep_blank_values=True)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            form = parse_qs(body, keep_blank_values=True)
            state["requests"].append(("POST", u.path, {k: v[0] for k, v in qs.items()}))

            if u.path == "/sso/login":
                self._send(200, "<html>ok</html>", cookies=[f"JSESSIONID={state['session_id']}; Path=/"])
                return
            if not self._is_authed():
                self._send(200, '<form id="fm1" action="/sso/login"></form>')
                return
            if u.path == "/jsxsd/xkgl/loadXsxkjgList":
                xnxqid = form.get("xnxqid", [""])[0]
                state.setdefault("selected_xnxqids", []).append(xnxqid)
                codes = state.get("selected_by_term", {}).get(xnxqid, ())
                rows_html = "".join(
                    f"<tr><td>1</td><td>已选课</td><td>{code}</td><td>教师</td><td>32</td><td>2</td><td>必修</td><td>专业</td><td></td></tr>"
                    for code in codes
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
                ctype = search_ep_map[u.path]
                kw = qs.get("kcxx", [""])[0]
                kkdw = qs.get("kkdw", [""])[0]
                szjylb = qs.get("szjylb", [""])[0]
                kkdw_map = state.get("kkdw_label_map") or {}
                if "catalog_by_type" in state:
                    pool = list(state["catalog_by_type"].get(ctype, ()))
                else:
                    pool = list(state.get("catalog_rows", ()))

                def _row_match_kkdw(row: dict) -> bool:
                    if not kkdw:
                        return True
                    vals = [
                        str(row.get(k) or "").strip()
                        for k in ("kkdw", "dwbm", "kkdwbh", "kkdwdm", "dwdm", "dwmc", "kkdwmc")
                    ]
                    if any(v == kkdw for v in vals if v):
                        return True
                    mapped_lbl = str(kkdw_map.get(kkdw) or "").strip()
                    if mapped_lbl and any(mapped_lbl in v for v in vals if v):
                        return True
                    return False

                def _row_match_szjylb(row: dict) -> bool:
                    if ctype != "public" or not szjylb:
                        return True
                    r_cat = str(row.get("szjylb") or row.get("szkcfl") or "").strip()
                    if not r_cat:
                        return False
                    if r_cat.isdigit() and szjylb.isdigit():
                        return int(r_cat) == int(szjylb)
                    return r_cat == szjylb

                matched = [
                    r for r in pool
                    if ((not kw) or (kw in r["kch"] or kw in r["kcmc"]))
                    and _row_match_kkdw(r)
                    and _row_match_szjylb(r)
                ]
                start = int(form.get("iDisplayStart", ["0"])[0] or 0)
                length_req = int(form.get("iDisplayLength", ["20"])[0] or 20)
                page_rows = matched[start:start + length_req]
                payload = {
                    "aaData": page_rows,
                    "iTotalRecords": len(matched),
                    "iTotalDisplayRecords": len(matched),
                }
                self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
                return

            self._send(404, "")

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_term_normalization_come_xkjglb_and_xkzt_already_selected():
    """验证学期规范化、comeXkjglb + loadXsxkjgList 合并防重及 aaData xkzt='9' 已选跳过。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.matcher import match_course
    from course_grabber_core.models import CourseCandidate, GrabTarget, GrabberSettings, normalize_term_code

    assert normalize_term_code("2027年春季学期") == "2026-2027-2"
    assert normalize_term_code("2026年秋季学期") == "2026-2027-1"
    assert normalize_term_code("2026年暑假") == "2025-2026-3"
    assert normalize_term_code("2026年夏季学期") == "2025-2026-3"
    assert normalize_term_code("2026-2027-2") == "2026-2027-2"
    assert normalize_term_code("") == ""

    assert match_course(GrabTarget(course_code="CS101"), CourseCandidate(code="CS101", xkzt="9"))[0] is False

    state = {
        "session_id": "TERMSID1",
        "requests": [],
        "enroll_calls": [],
        "round_selected_codes": ["CUR201"],
        "selected_by_term": {"2026-2027-2": ["OLD202"]},
        "catalog_rows": [
            {
                "jx0404id": "LX1", "jx02id": "CX1", "kch": "XKZT9", "kcmc": "已选列表课",
                "skls": "陈老师", "sksj": "1-16周 星期一 1-2", "skdd": "E101",
                "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "5", "ctsm": "", "xkzt": "9",
            },
        ],
    }
    srv, base = _make_extended_mock_jw_server(state)
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        cli.login("u", "p")
        cli.enter_round("ABCDEF0123456789ABCDEF0123456789")
        codes = cli.fetch_selected_course_codes("2027年春季学期")
        assert codes == {"CUR201", "OLD202"}
        assert state["selected_xnxqids"] == ["2026-2027-2"]

        eng = CourseGrabberEngine(cli)
        s = GrabberSettings(dry_run=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok, _ = eng.start("u", "p", s, [GrabTarget(id="t_xkzt", course_type="inplan", course_code="XKZT9")])
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=10.0)
        assert eng.get_snapshot()["target_states"]["t_xkzt"]["status"] == "skipped_already"
        assert state["enroll_calls"] == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_enroll_failure_classification_conflict_limit_vs_already_selected():
    """验证失败分类：冲突不误标已选、超学分/门数不误跳互斥组、全阻塞保持 failed。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine, _classify_enroll_failure
    from course_grabber_core.models import GrabTarget, GrabberSettings

    assert _classify_enroll_failure("与已选课程时间冲突") == "conflict"
    assert _classify_enroll_failure("已选学分超过最高总学分") == "limit"
    assert _classify_enroll_failure("公选课已选门数超限") == "limit"
    assert _classify_enroll_failure("您已选过该课程") == "already_selected"
    assert _classify_enroll_failure("限选本专业学生") == "permanent"
    assert _classify_enroll_failure("名额已满") == "transient"

    state: dict = {
        "session_id": "CLSSSID1",
        "requests": [],
        "enroll_calls": [],
        "t_lim1_when_lim2_called": None,
    }

    def enroll_handler(_path, q):
        lid = q.get("jx0404id", "")
        if lid == "L1":
            return {"success": [False], "message": "与已选课程《桥梁工程》时间冲突"}
        if lid == "L2":
            return {"success": [True], "message": "选课成功"}
        if lid == "LLIM1":
            return {"success": [False], "message": "已选学分超过最高总学分"}
        if lid == "LLIM2":
            state["t_lim1_when_lim2_called"] = eng.get_snapshot()["target_states"].get("t_lim1", {}).get("status")
            return {"success": [True], "message": "选课成功"}
        if lid == "LBLK":
            return {"success": [False], "message": "限选本专业学生"}
        return {"success": [False], "message": "未知错误"}

    state["enroll_handler"] = enroll_handler
    state["catalog_rows"] = [
        {"jx0404id": "L1", "jx02id": "C1", "kch": "CS101", "kcmc": "计算机", "skls": "甲", "sksj": "1-16周 星期一 1-2", "skdd": "E101", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": ""},
        {"jx0404id": "L2", "jx02id": "C1", "kch": "CS101", "kcmc": "计算机", "skls": "乙", "sksj": "1-16周 星期二 1-2", "skdd": "E102", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": ""},
        {"jx0404id": "LLIM1", "jx02id": "CL1", "kch": "LIM1", "kcmc": "超学分课一", "skls": "丙", "sksj": "1-16周 星期三 1-2", "skdd": "E103", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": ""},
        {"jx0404id": "LLIM2", "jx02id": "CL2", "kch": "LIM2", "kcmc": "超学分课二", "skls": "丁", "sksj": "1-16周 星期四 1-2", "skdd": "E104", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": ""},
        {"jx0404id": "LBLK", "jx02id": "CB1", "kch": "BLK1", "kcmc": "限选课", "skls": "戊", "sksj": "1-16周 星期五 1-2", "skdd": "E105", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": ""},
    ]
    srv, base = _make_extended_mock_jw_server(state)
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        eng = CourseGrabberEngine(cli)
        s = GrabberSettings(dry_run=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.4)

        # Case A & B：冲突切到第二班成功；超学分不误跳过同组后续目标
        targets = [
            GrabTarget(id="t_conf", course_type="inplan", course_code="CS101", priority=1),
            GrabTarget(id="t_lim1", course_type="inplan", course_code="LIM1", group_tag="g1", priority=2),
            GrabTarget(id="t_lim2", course_type="inplan", course_code="LIM2", group_tag="g1", priority=3),
            GrabTarget(id="t_blk", course_type="inplan", course_code="BLK1", priority=4),
        ]
        ok, _ = eng.start("u", "p", s, targets)
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["stats"]["cycle_count"] >= 2, timeout=12.0)
        eng.stop(wait_sec=2.0)

        snap = eng.get_snapshot()
        assert snap["target_states"]["t_conf"]["status"] == "enrolled"
        assert state["t_lim1_when_lim2_called"] == "failed"
        assert snap["target_states"]["t_lim2"]["status"] == "enrolled"
        # 第 2 轮因同组 t_lim2 已成功，t_lim1 才正常转为 skipped_group
        assert snap["target_states"]["t_lim1"]["status"] == "skipped_group"
        # Case C：全阻塞后下一轮扫描必须保持 failed 与原原因，不能被覆写为 pending
        assert snap["target_states"]["t_blk"]["status"] == "failed"
        assert "限选本专业学生" in snap["target_states"]["t_blk"]["detail"]
        enrolled_lids = [q.get("jx0404id") for _p, q in state["enroll_calls"]]
        assert "L1" in enrolled_lids and "L2" in enrolled_lids
        assert "LLIM1" in enrolled_lids and "LLIM2" in enrolled_lids
    finally:
        srv.shutdown()
        srv.server_close()


def test_lottery_round_mode_bypasses_filter_full_and_cfbs_and_public_columns(tmp_path, monkeypatch):
    """验证抽签模式忽略过滤已满、透传 cfbs、public DataTables 列定义、knj/faw 壳页与空关键词校验。"""
    from course_grabber_core.client import SHELL_ENDPOINTS, XsxkClient, build_datatable_payload
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    assert "knj" in SHELL_ENDPOINTS and "faw" in SHELL_ENDPOINTS
    pub_payload = build_datatable_payload(course_type="public")
    assert pub_payload["iColumns"] == "14"
    assert pub_payload["mDataProp_12"] == "szkcflmc"
    assert pub_payload["mDataProp_13"] == "czOper"

    # 1. 抽签模式（qycqxk=1 且无 #sfym）：filter_full=True 仍发 sfym=false 并成功报名 syrs='0' + 透传 cfbs='CF42'
    state = {
        "session_id": "LOTSID1",
        "lottery_enabled": True,
        "lottery_has_sfym": False,
        "requests": [],
        "enroll_calls": [],
        "catalog_rows": [
            {
                "jx0404id": "LFULL", "jx02id": "CFULL", "cfbs": "CF42", "kch": "PED101", "kcmc": "热门体育",
                "skls": "李老师", "sksj": "1-16周 星期一 3-4", "skdd": "操场",
                "xqmc": "桑浦山校区", "xkrs": 40, "syrs": "0", "ctsm": "",
            },
        ],
    }
    srv, base = _make_extended_mock_jw_server(state)
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        eng = CourseGrabberEngine(cli)
        s = GrabberSettings(dry_run=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok, _ = eng.start("u", "p", s, [GrabTarget(id="t_full", course_type="inplan", course_code="PED101", filter_full=True)])
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=10.0)
        assert eng.get_snapshot()["lottery_mode"] is True
        search_reqs = [q for m, p, q in state["requests"] if m == "POST" and p == "/jsxsd/xsxkkc/xsxkBxqjhxk"]
        assert search_reqs and search_reqs[0].get("sfym") == "false"
        assert len(state["enroll_calls"]) == 1
        assert state["enroll_calls"][0][1]["cfbs"] == "CF42"

        # 2. 非抽签模式：filter_full=True 仍拒绝 syrs='0'
        state["lottery_enabled"] = False
        state["enroll_calls"].clear()
        eng.reset_target_states()
        ok2, _ = eng.start("u", "p", s, [GrabTarget(id="t_full2", course_type="inplan", course_code="PED101", filter_full=True)])
        assert ok2 is True
        assert _wait_until(lambda: eng.get_snapshot()["stats"]["cycle_count"] >= 1, timeout=8.0)
        eng.stop(wait_sec=2.0)
        assert eng.get_snapshot()["lottery_mode"] is False
        assert state["enroll_calls"] == []

        # 3. faw 壳页启用验证码时 enter_round 必须检出 captcha_required=True
        state["captcha_types"] = {"faw"}
        cli2 = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        cli2.login("u", "p")
        info = cli2.enter_round("ABCDEF0123456789ABCDEF0123456789", check_shell_types=("faw",))
        assert info["captcha_required"] is True

        # 4. engine.start() 拒绝 knj / faw 空关键词
        for ct, label in (("knj", "跨年级"), ("faw", "方案外")):
            ok_e, msg_e = eng.start("u", "p", s, [GrabTarget(id=f"e_{ct}", course_type=ct)])
            assert ok_e is False and label in msg_e
    finally:
        srv.shutdown()
        srv.server_close()

    # 5. TargetEditDialog._on_save() 拒绝 knj / faw 空关键词
    _app()
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.ui_dialog import TargetEditDialog
    from src.plugin_manager import Api

    toasts = []
    monkeypatch.setattr(ui_mod, "show_toast", lambda k, t, c, duration=3000, parent=None, logger=None: toasts.append((k, t, c)))
    api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
    for ct, label in (("knj", "跨年级"), ("faw", "方案外")):
        ed = TargetEditDialog(api)
        try:
            ed.cmbType.setCurrentIndex(ed.cmbType.findData(ct))
            ed._on_save()
            assert toasts and toasts[-1][0] == "warning" and label in toasts[-1][2]
        finally:
            ed.close()


def test_pagination_over_100_and_empty_target_fallback_backoff():
    """验证超过 100 条结果自动分页命中，及全空目标在次轮降低跨类型全扫频率。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    many_rows = [
        {
            "jx0404id": f"LO{i:03d}", "jx02id": f"CO{i:03d}", "kch": f"OTHER{i:03d}", "kcmc": f"课程{i}",
            "skls": "老师", "sksj": "1-16周 星期一 1-2", "skdd": "E101",
            "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": "",
        }
        for i in range(119)
    ]
    many_rows.append({
        "jx0404id": "L999", "jx02id": "C999", "kch": "TARGET999", "kcmc": "课程999",
        "skls": "目标老师", "sksj": "1-16周 星期二 3-4", "skdd": "E202",
        "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "3", "ctsm": "",
    })

    state = {
        "session_id": "PAGSID1",
        "requests": [],
        "enroll_calls": [],
        "catalog_by_type": {
            "inplan": [],
            "public": many_rows,
            "knj": [],
            "faw": [],
        },
    }
    srv, base = _make_extended_mock_jw_server(state)
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        eng = CourseGrabberEngine(cli)

        # 1. 分页命中第 120 条目标
        s_pag = GrabberSettings(dry_run=False, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.4)
        ok, _ = eng.start("u", "p", s_pag, [GrabTarget(id="t_pag", course_type="public", keyword="课程", course_code="TARGET999")])
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=12.0)
        assert len(state["enroll_calls"]) == 1
        assert state["enroll_calls"][0][1]["jx0404id"] == "L999"

        # 2. 全空目标（4 个类型全返回 0）：第 1 轮扫 4 次，第 2 轮降频只扫 1 次 (inplan)
        state["catalog_by_type"] = {"inplan": [], "public": [], "knj": [], "faw": []}
        state["requests"].clear()
        eng.reset_target_states()
        s_empty = GrabberSettings(
            dry_run=True,
            auto_fallback_course_type=True,
            min_request_interval_sec=0.3,
            poll_cycle_interval_sec=0.4,
        )
        ok2, _ = eng.start("u", "p", s_empty, [GrabTarget(id="t_emp", course_type="inplan", course_code="NONE404")])
        assert ok2 is True
        assert _wait_until(lambda: eng.get_snapshot()["stats"]["cycle_count"] >= 2, timeout=12.0)
        eng.stop(wait_sec=2.0)

        search_paths = [p for m, p, _q in state["requests"] if m == "POST" and p.startswith("/jsxsd/xsxkkc/")]
        assert search_paths == [
            "/jsxsd/xsxkkc/xsxkBxqjhxk",
            "/jsxsd/xsxkkc/xsxkGgxxkxk",
            "/jsxsd/xsxkkc/xsxkKnjxk",
            "/jsxsd/xsxkkc/xsxkFawxk",
            "/jsxsd/xsxkkc/xsxkBxqjhxk",
        ]
    finally:
        srv.shutdown()
        srv.server_close()


def test_rate_limit_two_modes_enroll_only_vs_all_requests(tmp_path):
    """验证三种限流模式：adaptive 默认端到端节流、enroll_only 同接口保留防瞬崩底线、all_requests 全局串行。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.models import GrabTarget, GrabberConfigStore, GrabberSettings

    store = GrabberConfigStore(tmp_path / "rl_cfg.toml")
    s0, _ = store.load()
    assert s0.rate_limit_mode == "adaptive"
    assert store.save_settings(GrabberSettings(rate_limit_mode="all_requests"))[0] is True
    s1, _ = store.load()
    assert s1.rate_limit_mode == "all_requests"

    state = {
        "session_id": "RLSID1",
        "requests": [],
        "enroll_calls": [],
        "catalog_rows": [
            {
                "jx0404id": "LR1", "jx02id": "CR1", "kch": "CS101", "kcmc": "导论",
                "skls": "张", "sksj": "1-16周 星期一 1-2", "skdd": "E101",
                "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": "",
            },
        ],
    }

    srv, base = _make_extended_mock_jw_server(state)
    try:
        # 1. enroll_only 模式：同 URI 连续 3 次只读检索遵守 0.35s 防瞬崩底线；写操作受写限流保护
        cli = XsxkClient(
            base_url=base,
            sso_login_url=f"{base}/sso/login",
            min_interval_sec=0.4,
            rate_limit_mode="enroll_only",
            read_uri_floor_sec=0.35,
            write_floor_sec=0.4,
            enroll_only_uri_floor_sec=0.35,
        )
        cli.login("u", "p")
        cli.enter_round("ABCDEF0123456789ABCDEF0123456789", check_shell_types=())
        cli.limiter.reset_count()

        t_read = time.monotonic()
        for _ in range(3):
            cli.search_courses(GrabTarget(course_type="inplan", keyword="CS101"), course_type_override="inplan")
        read_elapsed = time.monotonic() - t_read
        assert read_elapsed >= 0.65, f"enroll_only 同 URI 连续搜课必须遵守防瞬崩底线: {read_elapsed:.3f}s"
        assert cli.limiter.request_count == 3

        t_mut = time.monotonic()
        cli.enroll_course("inplan", "LR1", "CR1")
        cli.drop_course("LR1", "REC1")
        mut_elapsed = time.monotonic() - t_mut
        assert mut_elapsed >= 0.35, f"enroll_only 模式下连续选/退课必须受限流保护: {mut_elapsed:.3f}s"
        assert cli.limiter.request_count == 5

        # 2. all_requests 模式：连续 3 次只读搜课必须按间隔排队
        cli.set_rate_limit_mode("all_requests")
        t_all = time.monotonic()
        for _ in range(3):
            cli.search_courses(GrabTarget(course_type="inplan", keyword="CS101"), course_type_override="inplan")
        all_elapsed = time.monotonic() - t_all
        assert all_elapsed >= 0.7, f"all_requests 模式下连续搜课必须按间隔排队: {all_elapsed:.3f}s"
    finally:
        srv.shutdown()
        srv.server_close()


def test_strict_type_lock_persists_to_config_and_unlock_resets(tmp_path):
    """命中/识别后立即锁定选课类型并持久化至 config.toml；重启加载后严格不重探，支持解锁回退 auto。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings
    from src.plugin_manager import Api

    mod, cls, _recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "lock_cfg.toml"

    state = {
        "session_id": "LOCKSID1",
        "requests": [],
        "enroll_calls": [],
        "catalog_by_type": {
            "inplan": [],
            "public": [
                {
                    "jx0404id": "LP5", "jx02id": "CP5", "kch": "GEN501", "kcmc": "哲学",
                    "skls": "周", "sksj": "1-16周 星期三 6-7", "skdd": "A101",
                    "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": "",
                    "szkcfl": "5", "szkcflmc": "文化与价值选修课",
                }
            ],
            "knj": [
                {
                    "jx0404id": "LK1", "jx02id": "CK1", "kch": "MAT201", "kcmc": "高代",
                    "skls": "陈", "sksj": "1-16周 星期二 3-4", "skdd": "E203",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "3", "ctsm": "",
                }
            ],
            "faw": [],
        },
    }
    srv, base = _make_extended_mock_jw_server(state)
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "pwd"
        api.pm = MagicMock()
        api.pm.get_plugin_object.return_value = MagicMock()
        plg = cls()
        assert plg.start(api) is True

        plg.client = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3)
        plg.engine = CourseGrabberEngine(plg.client, on_target_locked=plg._handle_target_locked)

        plg.targets = [
            GrabTarget(id="t_knj", course_type="auto", course_code="MAT201", priority=1),
            GrabTarget(id="t_pub", course_type="public", public_category=0, course_code="GEN501", priority=2),
        ]
        plg.save_targets(plg.targets)
        s = GrabberSettings(dry_run=True, min_request_interval_sec=0.3, poll_cycle_interval_sec=0.3)
        plg.save_settings(s)

        ok, _ = plg.start_grabber()
        assert ok is True
        assert _wait_until(lambda: plg.engine.get_snapshot()["target_states"].get("t_pub", {}).get("status") == "matched", timeout=8.0)
        plg.engine.stop(wait_sec=2.0)

        # 验证已写入 config.toml
        _s_loaded, t_loaded = plg.store.load()
        t_map = {t.id: t for t in t_loaded}
        assert t_map["t_knj"].course_type == "knj" and t_map["t_knj"].type_locked is True
        assert t_map["t_pub"].course_type == "public" and t_map["t_pub"].public_category == 5 and t_map["t_pub"].type_locked is True

        # 模拟后续轮次该课程返回空超过 6 轮：仍严格只查 knj，绝不跨类型回退
        state["catalog_by_type"]["knj"] = []
        state["requests"].clear()
        plg.targets = [t_map["t_knj"]]
        plg.engine.reset_target_states()
        ok2, _ = plg.start_grabber()
        assert ok2 is True
        assert _wait_until(lambda: plg.engine.get_snapshot()["stats"]["cycle_count"] >= 6, timeout=10.0)
        plg.engine.stop(wait_sec=2.0)
        search_paths = [p for m, p, _q in state["requests"] if m == "POST" and p.startswith("/jsxsd/xsxkkc/")]
        assert search_paths and all(p == "/jsxsd/xsxkkc/xsxkKnjxk" for p in search_paths)

        # 解锁重置为 auto + type_locked=False 并落盘
        ok_u, _ = plg.unlock_target("t_knj")
        assert ok_u is True
        _s2, t_after = plg.store.load()
        assert t_after[0].course_type == "auto" and t_after[0].public_category == 0 and t_after[0].type_locked is False

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg
        srv.shutdown()
        srv.server_close()


def test_manual_workspace_parsers_search_enroll_drop_and_parallel_with_engine():
    """验证实测 HTML 解析（comeXkjglb + xsxk_tzsm）、课表冲突检测，及手动选/退课与运行中抢课并行协同。"""
    from course_grabber_core.client import (
        XsxkClient,
        parse_credit_limits_html,
        parse_selected_courses_detail_html,
    )
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.matcher import find_timetable_conflicts
    from course_grabber_core.models import GrabTarget, GrabberSettings

    # 1. 解析真实 comeXkjglb 结构（含 xstkOper 双参数 jx0404id, jx0501id）
    come_html = (
        '<table class="display"><thead><tr>'
        '<th>课程编号</th><th>课程名</th><th>学分</th><th>课程属性</th><th>上课教师</th>'
        '<th>上课时间</th><th>上课地点</th><th>上课校区</th><th>选修类型</th><th>选课状态</th><th>操作</th>'
        '</tr></thead><tbody>'
        '<tr><td>ICE3050A</td><td>结构健康监测与智能运维</td><td>2.00</td><td>必修</td><td>姜涛</td>'
        '<td>1-9,11-13周 星期三 3-4 </td><td>桑浦山-D座306</td><td>桑浦山校区</td><td>主修</td><td>待抽签</td>'
        '<td><div id="div_202620272001352">'
        '<a href="javascript:xstkOper(\'202620272001352\',\'REC501\');">退选</a>'
        '</div></td></tr></tbody></table>'
    )
    recs = parse_selected_courses_detail_html(come_html)
    assert len(recs) == 1
    assert recs[0].code == "ICE3050A"
    assert recs[0].lesson_id == "202620272001352"
    assert recs[0].record_id == "REC501"
    assert recs[0].status == "待抽签"

    # 冲突检测：SOC6120C 蒋洋洋 星期三 3-5 与 ICE3050A 星期三 3-4 冲突
    confs = find_timetable_conflicts([r.to_dict() for r in recs], "1-10,12-16周 星期三 3-5")
    assert len(confs) == 1 and confs[0]["code"] == "ICE3050A" and "周三" in confs[0]["overlap_slots"][0]
    assert find_timetable_conflicts([r.to_dict() for r in recs], "1-16周 星期二 8-10") == []

    # 2. 解析真实 xsxk_tzsm 结构
    tzsm_html = (
        "<table>"
        "<tr><th></th><th>最高总学分</th><th>必修选课(控制)</th><th>选修选课(控制)</th><th>本学期计划选课(控制)</th>"
        "<th>专业内跨年级选课(控制)</th><th>跨专业选课(控制)</th><th>公选课选课(控制)</th><th>辅修选课(控制)</th></tr>"
        "<tr><td>学分</td><td>门数</td></tr>"
        "<tr><td>设置(控制)要求</td><td>25</td><td>不控制</td><td>不控制</td><td>不控制</td><td>不控制</td><td>不控制</td>"
        "<td>不控制</td><td>不控制</td><td>不控制</td><td>不控制</td><td>不控制</td><td>不控制</td><td>不控制</td><td>4</td><td>不控制</td><td>不控制</td></tr>"
        "<tr><td>已选统计</td><td>9.0</td><td>4.0</td><td>0</td><td>0</td><td>0</td><td>0</td><td>7.0</td><td>3</td><td>0</td><td>0</td><td>2.0</td><td>1</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>"
        "</table>"
        "<table>"
        "<tr><th></th><th>体育课(控制)</th><th>艺术教育课(控制)</th></tr>"
        "<tr><td>学分</td><td>门数</td></tr>"
        "<tr><td>设置(控制)要求</td><td>不控制</td><td>1</td><td>不控制</td><td>1</td></tr>"
        "<tr><td>已选统计</td><td>0</td><td>0</td><td>0</td><td>0</td></tr>"
        "</table>"
    )
    lim = parse_credit_limits_html(tzsm_html)
    assert lim["max_credits"] == "25" and lim["selected_credits"] == "9.0"
    assert lim["public_max_count"] == "4" and lim["public_selected_count"] == "0"
    assert len(lim["public_categories"]) == 2 and lim["public_categories"][0]["label"] == "体育课"

    # 3. 并行协同 E2E：后台自动抢课运行中执行 manual_load_workspace / manual_search_courses / manual_enroll_once / manual_drop_once
    drop_calls = []

    class ParallelHandler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: str, ctype: str = "text/html; charset=utf-8", cookies: list[str] | None = None):
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            for c in cookies or ():
                self.send_header("Set-Cookie", c)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query, keep_blank_values=True)
            if u.path in ("/", "/sso/login"):
                self._send(200, '<form id="fm1" action="/sso/login" method="post"><input name="username"><input name="password"></form>')
                return
            if u.path == "/jsxsd/framework/blankPage.jsp":
                self._send(200, "<html>ok</html>")
                return
            if u.path == "/jsxsd/xsxk/xklc_list":
                time_range = _active_round_time_range()
                self._send(200, f"<table><tr><td>2027年春季学期</td><td>初选课</td><td>{time_range}</td><td><span onclick=\"jrxk('1','ABCDEF0123456789ABCDEF0123456789','0')\">进入选课</span></td></tr></table>")
                return
            if u.path in ("/jsxsd/xsxk/newXsxkzx", "/jsxsd/xsxk/selectBottom"):
                self._send(200, "<html>ok</html>")
                return
            if u.path in ("/jsxsd/xsxkkc/getBxqjxk", "/jsxsd/xsxkkc/getGgxxk", "/jsxsd/xsxkkc/getKnjxk", "/jsxsd/xsxkkc/getKzyxk"):
                self._send(200, '<html><input id="sfyzmxk" value="0"/><script>var qycqxk="1";var cqxklx="1";</script></html>')
                return
            if u.path == "/jsxsd/xsxkjg/comeXkjglb":
                self._send(200, come_html)
                return
            if u.path == "/jsxsd/xsxk/xsxk_tzsm":
                self._send(200, tzsm_html)
                return
            if u.path == "/jsxsd/xsxkkc/fawxkOper":
                self._send(200, json.dumps({"success": [True], "message": "选课成功"}, ensure_ascii=False), "application/json")
                return
            if u.path == "/jsxsd/xsxkjg/xstkOper":
                drop_calls.append({k: v[0] for k, v in qs.items()})
                self._send(200, json.dumps({"success": [True], "message": "退课成功"}, ensure_ascii=False), "application/json")
                return
            self._send(404, "")

        def do_POST(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query, keep_blank_values=True)
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            if u.path == "/sso/login":
                self._send(200, "<html>ok</html>", cookies=["JSESSIONID=PAR1; Path=/"])
                return
            if u.path == "/jsxsd/xkgl/loadXsxkjgList":
                self._send(200, "<table></table>")
                return
            if u.path == "/jsxsd/xsxkkc/xsxkFawxk":
                kw = qs.get("kcxx", [""])[0]
                rows = [{
                    "jx0404id": "LFW1", "jx02id": "CFW1", "kch": "ICE5009A", "kcmc": "工程数字孪生与应用",
                    "skls": "姜子涵", "sksj": "1-16周 星期二 3-4", "skdd": "桑浦山-E303",
                    "xqmc": "桑浦山校区", "xkrs": 6, "syrs": "114", "ctsm": "", "xkzt": "0",
                }] if (not kw or kw in "ICE5009A工程数字孪生与应用") else []
                self._send(200, json.dumps({"aaData": rows, "iTotalRecords": len(rows), "iTotalDisplayRecords": len(rows)}, ensure_ascii=False), "application/json")
                return
            if u.path.startswith("/jsxsd/xsxkkc/"):
                self._send(200, json.dumps({"aaData": [], "iTotalRecords": 0, "iTotalDisplayRecords": 0}), "application/json")
                return
            self._send(404, "")

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ParallelHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        cli = XsxkClient(base_url=base, sso_login_url=f"{base}/sso/login", min_interval_sec=0.3, rate_limit_mode="enroll_only")
        eng = CourseGrabberEngine(cli)
        s = GrabberSettings(dry_run=True, rate_limit_mode="enroll_only", min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        assert eng.start("u", "p", s, [GrabTarget(id="t_bg", course_type="inplan", course_code="NOHIT")])[0] is True
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "dry_run", timeout=6.0)

        # 自动抢课仍在运行时直接手动加载、跨类型搜课、选课与退课
        assert eng.is_running() is True
        ws = eng.manual_load_workspace("u", "p")
        assert ws["ok"] is True and len(ws["selected_courses"]) == 1 and ws["credit_limits"]["max_credits"] == "25"

        res_all = eng.manual_search_courses("u", "p", course_type="all", keyword="ICE5009A")
        assert res_all["ok"] is True and len(res_all["candidates"]) == 1 and res_all["candidates"][0]["course_type"] == "faw"

        ok_en, _ = eng.manual_enroll_once("u", "p", res_all["candidates"][0])
        assert ok_en is True
        assert "ICE5009A" in eng._selected_codes

        ok_dr, _ = eng.manual_drop_once("u", "p", "202620272001352", "REC501", course_code="ICE3050A", course_name="结构健康监测与智能运维")
        assert ok_dr is True
        assert drop_calls == [{"jx0404id": "202620272001352", "jx0501id": "REC501"}]
        assert "ICE3050A" not in eng._selected_codes

        eng.stop(wait_sec=2.0)
    finally:
        srv.shutdown()
        srv.server_close()


def test_offscreen_manual_tab_timetable_preview_and_ui_controls(tmp_path, monkeypatch):
    """离屏测试 4 标签主控台、手动选课页本地快筛/紧凑课表冲突高亮、目标锁定解锁及双限流下拉保存。"""
    app = _app()
    from PySide6.QtWidgets import QHeaderView
    from src.plugin_manager import Api, Manager
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.models import GrabTarget
    from course_grabber_core.ui_dialog import CourseGrabberDialog, TargetEditDialog

    monkeypatch.setattr(ui_mod, "show_toast", lambda *a, **kw: None)
    mod, cls, recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "manual_ui.toml"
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
            GrabTarget(id="t_lock", course_type="faw", course_code="ICE5009A", type_locked=True, priority=1),
        ]
        plg.save_targets(plg.targets)

        dlg = CourseGrabberDialog(plg)
        try:
            dlg.show()
            app.processEvents()

            # 1. 目标表显示锁定徽标，解锁按钮可重置回 auto
            assert "🔒" in dlg.tableTargets.item(0, 2).text()
            assert "已锁定" in dlg.tableTargets.item(0, 2).toolTip()
            dlg.tableTargets.selectRow(0)
            dlg._on_unlock_target()
            assert plg.targets[0].course_type == "auto" and plg.targets[0].type_locked is False
            assert "🔒" not in dlg.tableTargets.item(0, 2).text()

            # 2. 三限流模式下拉保存与重载（默认 adaptive）
            assert dlg.cmbRateLimitMode.currentData() == "adaptive"
            dlg.cmbRateLimitMode.setCurrentIndex(dlg.cmbRateLimitMode.findData("all_requests"))
            dlg._on_save_settings()
            s_loaded, _ = plg.store.load()
            assert s_loaded.rate_limit_mode == "all_requests"

            # 3. 手动选课页表格无 ResizeToContents，注入数据测试本地快筛与紧凑课表冲突高亮
            mt = dlg._page_manual
            hdr = mt.tableResults.horizontalHeader()
            for c in range(mt.tableResults.columnCount()):
                assert hdr.sectionResizeMode(c) != QHeaderView.ResizeToContents

            mt._selected_courses = [{
                "code": "ICE3050A", "name": "结构健康监测", "credit": "2", "teacher": "姜涛",
                "raw_time": "1-9周 星期三 3-4", "time_text": "1-9周 星期三 3-4",
                "location": "D306", "campus": "桑浦山校区", "lesson_id": "LSEL1", "record_id": "R1", "status": "待抽签",
            }]
            mt._selected_by_lid = {"LSEL1": mt._selected_courses[0]}
            mt.timetablePreview.set_enrolled_courses(mt._selected_courses)
            mt._raw_results = [
                {
                    "code": "SOC6120C", "name": "思修冲突班", "teacher": "蒋洋洋",
                    "raw_time": "1-16周 星期三 3-5", "time_text": "1-16周 星期三 3-5",
                    "location": "E306", "campus": "桑浦山校区", "enrolled": "35", "remaining": "55",
                    "remaining_int": 55, "conflict_note": "", "xkzt": "0", "lesson_id": "LC1", "enroll_id": "EC1", "course_type": "inplan",
                },
                {
                    "code": "ICE5009A", "name": "数字孪生", "teacher": "姜子涵",
                    "raw_time": "1-16周 星期二 3-4", "time_text": "1-16周 星期二 3-4",
                    "location": "E303", "campus": "东海岸校区", "enrolled": "6", "remaining": "0",
                    "remaining_int": 0, "conflict_note": "", "xkzt": "0", "lesson_id": "LC2", "enroll_id": "EC2", "course_type": "faw",
                },
            ]
            mt._render_table()
            assert mt.tableResults.rowCount() == 2
            # 选中冲突班 -> 预览提示包含冲突
            mt.tableResults.selectRow(0)
            app.processEvents()
            assert "冲突" in mt.timetablePreview.lblPreviewStatus.text()

            # 选中无冲突班 -> 预览提示无冲突
            mt.tableResults.selectRow(1)
            app.processEvents()
            assert "无时间冲突" in mt.timetablePreview.lblPreviewStatus.text()

            # 本地快筛：隐藏冲突只剩第 2 条；再勾选仅看有余量剩 0 条
            mt.chkLocalHideConflict.setChecked(True)
            assert mt.tableResults.rowCount() == 1
            assert mt.tableResults.item(0, 0).text() == "ICE5009A"
            mt.chkLocalOnlyFree.setChecked(True)
            assert mt.tableResults.rowCount() == 0
            mt.chkLocalHideConflict.setChecked(False)
            mt.chkLocalOnlyFree.setChecked(False)
            assert mt.tableResults.rowCount() == 2

            # 明暗主题切换冒烟
            setTheme(Theme.LIGHT)
            dlg._on_theme_changed()
            setTheme(Theme.DARK)
            dlg._on_theme_changed()
            app.processEvents()

            # 4. TargetEditDialog 带 source_candidate 快捷勾选教师/教学班号
            sample_cand = mt._raw_results[1]
            t_pre = mt._build_locked_target(sample_cand, exact_class=False)
            ed = TargetEditDialog(plg, target=t_pre, source_candidate=sample_cand)
            try:
                assert ed.chkTypeLocked.isChecked() is True
                assert ed.chkOnlyTeacher is not None and ed.chkOnlyLesson is not None
                ed.chkOnlyTeacher.setChecked(True)
                ed.chkOnlyLesson.setChecked(True)
                ed._on_save()
                res_t = ed.result_target()
                assert res_t is not None
                assert res_t.type_locked is True
                assert res_t.teachers == ["姜子涵"]
                assert res_t.lesson_id == "LC2"
            finally:
                ed.close()
        finally:
            dlg.close()

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_adaptive_uri_end_to_end_limiter_and_webvpn_normalization():
    """验证按 URI 端到端节流（含 WebVPN 路径归一化）、跨 URI 低延迟与完成时间记账。"""
    from course_grabber_core.client import SerialRateLimiter, _normalize_rate_uri

    assert _normalize_rate_uri("https://jw.stu.edu.cn/jsxsd/xsxkkc/xsxkBxqjhxk?kcxx=ICE") == "/jsxsd/xsxkkc/xsxkBxqjhxk"
    assert _normalize_rate_uri("https://webvpn.stu.edu.cn/https/77726476706e6973/jsxsd/xsxkkc/xsxkBxqjhxk?kcxx=A") == "/jsxsd/xsxkkc/xsxkBxqjhxk"

    lim = SerialRateLimiter(
        min_interval_sec=0.3,
        read_uri_floor_sec=0.25,
        global_read_floor_sec=0.02,
        write_floor_sec=0.4,
    )

    # 1. 同 URI 端到端（模拟 RTT=0.18s > 0）：第 2 次必须等响应结束后 >= 0.25s 才开始
    t0 = time.monotonic()
    with lim.acquire("https://jw.stu.edu.cn/jsxsd/xsxkkc/xsxkBxqjhxk?kcxx=A", mode="adaptive", kind="read"):
        time.sleep(0.18)
    end1 = time.monotonic()
    with lim.acquire("https://jw.stu.edu.cn/jsxsd/xsxkkc/xsxkBxqjhxk?kcxx=B", mode="adaptive", kind="read"):
        start2 = time.monotonic()
    assert (start2 - end1) >= 0.23, f"同 URI 必须按响应完成时间 end-to-start 节流: {start2 - end1:.3f}s"
    assert (start2 - t0) >= 0.41

    # 2. 不同 URI 之间无需等待同 URI 冷却（仅 global_read_floor=0.02s）
    end2 = time.monotonic()
    with lim.acquire("https://jw.stu.edu.cn/jsxsd/xsxkkc/xsxkGgxxkxk?kcxx=", mode="adaptive", kind="read"):
        start_diff = time.monotonic()
    assert (start_diff - end2) < 0.15, f"跨 URI 不应受同 URI 冷却阻塞: {start_diff - end2:.3f}s"


def test_aimd_scaling_staircase_backoff_and_recovery():
    """验证 AIMD 倍率放大/恢复与 adaptive 阶梯指数退避（3s -> 6s -> 12s -> 上限）。"""
    from course_grabber_core.client import SerialRateLimiter, XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabberSettings

    lim = SerialRateLimiter(min_interval_sec=1.0, read_uri_floor_sec=0.45, write_floor_sec=1.2)
    assert lim.get_adaptive_status("adaptive")["scale"] == 1.0
    s1 = lim.on_rate_limited()
    assert s1 == 1.5
    s2 = lim.on_rate_limited()
    assert s2 == 2.25
    # 连续 20 次干净请求后缓慢回调 0.9x
    for _ in range(20):
        lim.on_request_ok()
    assert lim.get_adaptive_status("adaptive")["scale"] == round(2.25 * 0.9, 3)

    # 验证引擎阶梯指数退避等待时长
    recorded_waits: list[float] = []
    cli = XsxkClient(min_interval_sec=1.5, rate_limit_mode="adaptive")
    eng = CourseGrabberEngine(cli)
    eng._sleep = lambda sec: (recorded_waits.append(sec) or True)  # type: ignore[assignment]
    cfg = GrabberSettings(rate_limit_mode="adaptive", rate_limit_cooldown_sec=20.0)
    eng._handle_cooldown(cfg, "rl1")
    eng._handle_cooldown(cfg, "rl2")
    eng._handle_cooldown(cfg, "rl3")
    eng._handle_cooldown(cfg, "rl4")
    assert recorded_waits == [3.0, 6.0, 12.0, 20.0]


def test_cycle_batch_prefetch_public_prefix_and_truncation_fallback():
    """验证同类型批量合并查询（5 个 ICE 目标合并为 1 次、公选合并为 1 次、截断自动回退单查）。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    inplan_rows = [
        {"jx0404id": f"LI{i}", "jx02id": f"CI{i}", "kch": f"ICE600{i}A", "kcmc": f"智能课程{i}",
         "skls": "张", "sksj": "1-16周 星期一 1-2", "skdd": "E101", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": ""}
        for i in range(1, 6)
    ]
    pub_rows = [
        {"jx0404id": "LP1", "jx02id": "CP1", "kch": "GEN101", "kcmc": "艺术A", "skls": "王", "sksj": "1-16周 星期二 3-4",
         "skdd": "A101", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": "", "szkcfl": "2", "szkcflmc": "艺术教育课"},
        {"jx0404id": "LP2", "jx02id": "CP2", "kch": "GEN202", "kcmc": "科学B", "skls": "李", "sksj": "1-16周 星期四 6-7",
         "skdd": "A102", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": "", "szkcfl": "6", "szkcflmc": "科学与科学方法选修课"},
    ]
    state = {
        "session_id": "BATCH1",
        "requests": [],
        "enroll_calls": [],
        "catalog_by_type": {"inplan": inplan_rows, "public": pub_rows, "knj": [], "faw": []},
    }
    srv, base = _make_extended_mock_jw_server(state)
    try:
        cli = XsxkClient(
            base_url=base,
            sso_login_url=f"{base}/sso/login",
            min_interval_sec=0.3,
            rate_limit_mode="adaptive",
            read_uri_floor_sec=0.05,
            global_read_floor_sec=0.01,
            write_floor_sec=0.1,
        )
        eng = CourseGrabberEngine(cli)
        targets = [
            GrabTarget(id=f"ti{i}", course_type="inplan", course_code=f"ICE600{i}A", type_locked=True, priority=i)
            for i in range(1, 6)
        ] + [
            GrabTarget(id="tp1", course_type="public", public_category=2, course_code="GEN101", type_locked=True, priority=6),
            GrabTarget(id="tp2", course_type="public", public_category=6, course_code="GEN202", type_locked=True, priority=7),
        ]
        s = GrabberSettings(dry_run=True, rate_limit_mode="adaptive", min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok, _ = eng.start("u", "p", s, targets)
        assert ok is True
        assert _wait_until(lambda: eng.get_snapshot()["stats"]["cycle_count"] >= 1 and eng.get_snapshot()["stats"]["matched_count"] >= 7, timeout=8.0)
        eng.stop(wait_sec=2.0)

        search_reqs = [(p, q) for m, p, q in state["requests"] if m == "POST" and p.startswith("/jsxsd/xsxkkc/")]
        inplan_reqs = [q for p, q in search_reqs if p == "/jsxsd/xsxkkc/xsxkBxqjhxk"]
        public_reqs = [q for p, q in search_reqs if p == "/jsxsd/xsxkkc/xsxkGgxxkxk"]
        assert any(q.get("kcxx") == "ICE" for q in inplan_reqs), f"5 个 ICE 目标应合并为 kcxx=ICE 批量查: {inplan_reqs}"
        assert len(inplan_reqs) == 1, f"首轮 5 个 ICE 目标只应发 1 次 inplan 请求，实际: {inplan_reqs}"
        assert len(public_reqs) == 1 and public_reqs[0].get("kcxx") == "", f"2 个公选目标应合并为 1 次空词全拉: {public_reqs}"

        # 测试截断回退：超过单页上限 100 时，标记为不可批量并回退单目标精确查
        state_trunc = {
            "session_id": "BATCH2",
            "requests": [],
            "enroll_calls": [],
            "catalog_by_type": {
                "inplan": [
                    {"jx0404id": f"LT{i}", "jx02id": f"CT{i}", "kch": f"MAT{1000 + i}A", "kcmc": f"数学{i}",
                     "skls": "赵", "sksj": "1-16周 星期一 1-2", "skdd": "E101", "xqmc": "桑浦山校区", "xkrs": 10, "syrs": "5", "ctsm": ""}
                    for i in range(1, 106)
                ],
                "public": [], "knj": [], "faw": [],
            },
        }
        srv2, base2 = _make_extended_mock_jw_server(state_trunc)
        try:
            cli2 = XsxkClient(
                base_url=base2,
                sso_login_url=f"{base2}/sso/login",
                min_interval_sec=0.3,
                rate_limit_mode="adaptive",
                read_uri_floor_sec=0.05,
                global_read_floor_sec=0.01,
            )
            eng2 = CourseGrabberEngine(cli2)
            t_trunc = [
                GrabTarget(id="tt1", course_type="inplan", course_code="MAT1001A", type_locked=True, priority=1),
                GrabTarget(id="tt2", course_type="inplan", course_code="MAT1105A", type_locked=True, priority=2),
            ]
            ok2, _ = eng2.start("u", "p", s, t_trunc)
            assert ok2 is True
            assert _wait_until(lambda: eng2.get_snapshot()["stats"]["matched_count"] >= 2, timeout=8.0)
            eng2.stop(wait_sec=2.0)
            assert ("inplan", "MAT") in eng2._non_batchable_prefixes
        finally:
            srv2.shutdown()
            srv2.server_close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_all_dialogs_theme_sync_no_raw_widgets(tmp_path, monkeypatch):
    """离屏断言全部 4 个弹窗无原生 QCheckBox/QScrollArea/非Themd CardWidget，且 8 套配色切换同步。"""
    app = _app()
    from PySide6.QtWidgets import QCheckBox, QScrollArea
    from qfluentwidgets import CardWidget, CheckBox, ScrollArea
    from ui.components.settings_cards import ThemedCardWidget
    from ui.theme import apply_app_theme, get_palette
    from src.plugin_manager import Api
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.models import GrabTarget
    from course_grabber_core.ui_dialog import (
        CatalogPickerDialog,
        CourseGrabberDialog,
        ProgressCoursePickerDialog,
        TargetEditDialog,
    )

    monkeypatch.setattr(ui_mod, "show_toast", lambda *a, **kw: None)
    mod, cls, _recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "theme_ui.toml"
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        plg = cls()
        assert plg.start(api) is True
        plg.targets = [GrabTarget(id="t1", course_type="inplan", course_code="ICE1001A", course_name="测试课", priority=1)]
        plg.save_targets(plg.targets)

        dialogs = [
            ("CourseGrabberDialog", CourseGrabberDialog(plg)),
            ("TargetEditDialog", TargetEditDialog(plg, source_candidate={"teacher": "张", "lesson_id": "L1"})),
            ("ProgressCoursePickerDialog", ProgressCoursePickerDialog(plg)),
            ("CatalogPickerDialog", CatalogPickerDialog(api)),
        ]
        try:
            for dname, dlg in dialogs:
                raw_chks = [w for w in dlg.findChildren(QCheckBox) if not isinstance(w, CheckBox)]
                raw_scrolls = [w for w in dlg.findChildren(QScrollArea) if not isinstance(w, ScrollArea)]
                raw_cards = [w for w in dlg.findChildren(CardWidget) if not isinstance(w, ThemedCardWidget)]
                assert not raw_chks, f"{dname} 存在未替换的原生 QCheckBox: {len(raw_chks)}"
                assert not raw_scrolls, f"{dname} 存在未替换的原生 QScrollArea: {len(raw_scrolls)}"
                assert not raw_cards, f"{dname} 存在未替换的原生 CardWidget: {len(raw_cards)}"

            main_dlg = dialogs[0][1]
            mt = main_dlg._page_manual
            for mode, scheme in (("light", "ocean"), ("dark", "rose"), ("light", "emerald")):
                apply_app_theme(theme_mode=mode, color_scheme=scheme)
                app.processEvents()
                p = get_palette()
                tt_ss = mt.timetablePreview.table.styleSheet()
                assert "QTableCornerButton::section" in tt_ss
                assert str(p["table_bg"]).lower() in tt_ss.lower()
                assert str(p["table_header_bg"]).lower() in tt_ss.lower()
                sp_ss = mt.splitter.styleSheet()
                assert str(p["divider"]).lower() in sp_ss.lower()
                assert str(p["accent"]).lower() in sp_ss.lower()
                # 验证日志页 13px 标题未被误刷成 14px，且文字颜色未被 FluentLabelBase 覆写回默认黑/白
                for hdr, sz in main_dlg._theme_hdrs:
                    if sz == 13:
                        assert hdr.font().pixelSize() == 13
                        assert hdr.lightColor.name().lower() == str(p["text"]).lower()
                        assert hdr.darkColor.name().lower() == str(p["text"]).lower()
                # 验证 CatalogPickerDialog.lblCount 与主弹窗 lblMeta / lblStats 均精确同步 subtext
                sub_hex = str(p["subtext"]).lower()
                cat_dlg = dialogs[3][1]
                for sec_lbl in (cat_dlg.lblCount, main_dlg.lblMeta, main_dlg.lblStats):
                    assert sec_lbl.lightColor.name().lower() == sub_hex
                    assert sec_lbl.darkColor.name().lower() == sub_hex
        finally:
            for _dname, dlg in dialogs:
                dlg.close()
        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_shell_filter_options_parsing_and_kkdw_szjylb_resolution():
    """验证壳页 <select> 开课单位与通选课类别解析、映射优先级及 build_search_query 参数生成。"""
    from course_grabber_core.client import (
        build_search_query,
        parse_round_shell_flags,
        parse_shell_filter_options,
        resolve_kkdw_param,
        resolve_szjylb_param,
    )
    from course_grabber_core.models import GrabTarget

    shell_html = (
        '<html><input id="sfyzmxk" value="0"/>'
        '<select id="kkdw" name="kkdw">'
        '<option value="">--请选择开课单位--</option>'
        '<option value="null">全部</option>'
        '<option value="05">商学院</option>'
        '<option value="05">商学院重复</option>'
        '<option value="12">土木与智慧建设工程系</option>'
        '<option value="13">土木工程学院</option>'
        '</select>'
        '<select id="szjylb" name="szjylb">'
        '<option value="">请选择</option>'
        '<option value="01">体育课</option>'
        '<option value="02">艺术教育课</option>'
        '<option value="05">文化与价值选修课</option>'
        '</select>'
        '</html>'
    )
    opts = parse_shell_filter_options(shell_html)
    assert opts["kkdw_options"] == [
        ("05", "商学院"),
        ("12", "土木与智慧建设工程系"),
        ("13", "土木工程学院"),
    ]
    assert opts["public_cat_options"] == [
        ("01", "体育课"),
        ("02", "艺术教育课"),
        ("05", "文化与价值选修课"),
    ]
    flags = parse_round_shell_flags(shell_html)
    assert flags["kkdw_options"] == opts["kkdw_options"]
    assert flags["public_cat_options"] == opts["public_cat_options"]

    k_opts = opts["kkdw_options"]
    p_opts = opts["public_cat_options"]
    # 精确编码 / 精确名称 / 唯一子串 / 歧义子串 / 多单位 / 无选项透传
    assert resolve_kkdw_param("05", k_opts) == ("05", "商学院", True)
    assert resolve_kkdw_param("商学院", k_opts) == ("05", "商学院", True)
    assert resolve_kkdw_param("智慧建设", k_opts) == ("12", "土木与智慧建设工程系", True)
    assert resolve_kkdw_param("土木", k_opts) == ("", "", False)
    assert resolve_kkdw_param("商学院, 土木与智慧建设工程系", k_opts) == ("", "", False)
    assert resolve_kkdw_param("自定义学院", []) == ("自定义学院", "自定义学院", True)
    assert resolve_kkdw_param("未知学院", k_opts) == ("未知学院", "未知学院", False)

    # szjylb 兼容前导零 '01' / '02'
    assert resolve_szjylb_param(0, p_opts) == ""
    assert resolve_szjylb_param(1, p_opts) == "01"
    assert resolve_szjylb_param(2, p_opts) == "02"
    assert resolve_szjylb_param(6, p_opts) == "6"

    t = GrabTarget(course_type="inplan", department="商学院")
    q = build_search_query(t, kkdw_options=k_opts, public_cat_options=p_opts)
    assert q["kkdw"] == "05"
    assert "szjylb" not in q
    assert q["kcxx"] == ""
    assert t.has_query_criteria() is True
    assert "开课单位:商学院" in t.summary_text()
    assert "校区" not in t.summary_text()

    # 公选课忽略开课单位，仅提交 szjylb，模型序列化/反序列化均规范化为空
    t_pub = GrabTarget(course_type="public", public_category=2, department="商学院")
    q_pub = build_search_query(t_pub, kkdw_options=k_opts, public_cat_options=p_opts)
    assert q_pub["kkdw"] == ""
    assert q_pub["szjylb"] == "02"
    assert t_pub.has_query_criteria() is False
    assert t_pub.display_course() == "公选课（艺术教育课）"
    assert "开课单位" not in t_pub.summary_text()
    assert t_pub.to_dict()["department"] == ""
    assert GrabTarget.from_dict({"course_type": "public", "public_category": 2, "department": "商学院"}).department == ""


def test_department_and_public_category_e2e_grab_and_manual_search():
    """端到端验证仅按开课单位抢课、服务端过滤回传补标，及手动工作台 kkdw/szjylb 联动。"""
    from course_grabber_core.client import XsxkClient
    from course_grabber_core.engine import CourseGrabberEngine
    from course_grabber_core.models import GrabTarget, GrabberSettings

    shell_inplan = (
        '<html><input id="sfyzmxk" value="0"/>'
        '<select id="kkdw"><option value="">全部</option>'
        '<option value="05">商学院</option><option value="12">土木与智慧建设工程系</option></select></html>'
    )
    shell_public = (
        '<html><input id="sfyzmxk" value="0"/>'
        '<select id="kkdw"><option value="">全部</option>'
        '<option value="05">商学院</option><option value="20">艺术教育中心</option></select>'
        '<select id="szjylb"><option value="">全部</option>'
        '<option value="1">体育课</option><option value="2">艺术教育课</option></select></html>'
    )
    state = {
        "session_id": "DEPTSID1",
        "requests": [],
        "enroll_calls": [],
        "kkdw_label_map": {"05": "商学院", "12": "土木与智慧建设工程系", "20": "艺术教育中心"},
        "custom_shells": {
            "inplan": shell_inplan,
            "public": shell_public,
            "knj": shell_inplan,
            "faw": shell_inplan,
        },
        "catalog_by_type": {
            "inplan": [
                # 刻意返回 dwmc="null" 占位串验证不污染字段且服务端精确过滤后正确补标
                {
                    "jx0404id": "LB1", "jx02id": "CB1", "kch": "BUS101", "kcmc": "管理学",
                    "skls": "陈老师", "sksj": "1-16周 星期一 3-4", "skdd": "E101",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "5", "ctsm": "",
                    "dwmc": "null", "kkdw": "05",
                },
                {
                    "jx0404id": "LC1", "jx02id": "CC1", "kch": "CIV101", "kcmc": "土木导论",
                    "skls": "刘老师", "sksj": "1-16周 星期二 1-2", "skdd": "D101",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "5", "ctsm": "",
                    "kkdw": "12",
                },
                # 子系名非空但无 dwbm，验证保留子系名并同步补标 department_code="05"
                {
                    "jx0404id": "LB2", "jx02id": "CB2", "kch": "ACC101", "kcmc": "会计学",
                    "skls": "林老师", "sksj": "1-16周 星期三 1-2", "skdd": "E102",
                    "xqmc": "桑浦山校区", "xkrs": 20, "syrs": "5", "ctsm": "",
                    "dwmc": "会计与财务系", "kkdw": "05",
                },
            ],
            "public": [
                {
                    "jx0404id": "LP_ART", "jx02id": "CP_ART", "kch": "ART201", "kcmc": "音乐鉴赏",
                    "skls": "王老师", "sksj": "1-16周 星期三 6-7", "skdd": "A201",
                    "xqmc": "东海岸校区", "xkrs": 30, "syrs": "10", "ctsm": "",
                    "szkcfl": "2", "szkcflmc": "艺术教育课", "dwmc": "艺术教育中心",
                },
                {
                    "jx0404id": "LP_PE", "jx02id": "CP_PE", "kch": "PED101", "kcmc": "篮球",
                    "skls": "赵老师", "sksj": "1-16周 星期四 8-10", "skdd": "操场",
                    "xqmc": "桑浦山校区", "xkrs": 30, "syrs": "10", "ctsm": "",
                    "szkcfl": "1", "szkcflmc": "体育课", "dwmc": "体育教学研究部",
                },
            ],
            "knj": [],
            "faw": [],
        },
    }
    srv, base = _make_extended_mock_jw_server(state)
    try:
        cli = XsxkClient(
            base_url=base,
            sso_login_url=f"{base}/sso/login",
            min_interval_sec=0.3,
            rate_limit_mode="adaptive",
            read_uri_floor_sec=0.05,
            global_read_floor_sec=0.01,
            write_floor_sec=0.1,
        )
        eng = CourseGrabberEngine(cli)

        # 1. 仅指定 department="商学院"（无关键词）可启动抢课并绕过批量缓存，向服务端发送 kkdw=05
        t_dept = GrabTarget(id="td1", course_type="inplan", department="商学院", priority=1)
        s = GrabberSettings(dry_run=False, rate_limit_mode="adaptive", min_request_interval_sec=0.3, poll_cycle_interval_sec=0.5)
        ok, msg = eng.start("u", "p", s, [t_dept])
        assert ok is True, msg
        assert _wait_until(lambda: eng.get_snapshot()["state"] == "completed", timeout=10.0)
        inplan_qs = [q for m, p, q in state["requests"] if m == "POST" and p == "/jsxsd/xsxkkc/xsxkBxqjhxk"]
        assert inplan_qs and all(q.get("kkdw") == "05" for q in inplan_qs)
        assert [q.get("jx0404id") for _p, q in state["enroll_calls"]] == ["LB1"]

        # 2. 手动工作台加载壳页选项 + 按开课单位和通选课类别检索（公选课不收集/不提交 kkdw）
        ws = eng.manual_load_workspace("u", "p", force_refresh_round=True)
        assert ws["ok"] is True
        assert any(o["value"] == "05" and o["label"] == "商学院" for o in ws["kkdw_options"])
        assert "public" not in ws["kkdw_options_by_type"]
        assert all(o["value"] != "20" for o in ws["kkdw_options"])
        assert any(o["value"] == "2" and o["label"] == "艺术教育课" for o in ws["public_cat_options"])

        res_dept = eng.manual_search_courses("u", "p", course_type="inplan", department="05")
        assert res_dept["ok"] is True
        assert [c["code"] for c in res_dept["candidates"]] == ["BUS101", "ACC101"]
        assert res_dept["candidates"][0]["department"] == "商学院"
        assert res_dept["candidates"][0]["department_code"] == "05"
        assert res_dept["candidates"][1]["department"] == "会计与财务系"
        assert res_dept["candidates"][1]["department_code"] == "05"

        res_pub = eng.manual_search_courses("u", "p", course_type="public", public_category=2, department="05")
        assert res_pub["ok"] is True
        assert [c["code"] for c in res_pub["candidates"]] == ["ART201"]
        pub_qs = [q for m, p, q in state["requests"] if m == "POST" and p == "/jsxsd/xsxkkc/xsxkGgxxkxk"]
        assert pub_qs and pub_qs[-1].get("szjylb") == "2" and pub_qs[-1].get("kkdw") == ""

        # course_type="all" 带开课单位时跳过公选课接口
        state["requests"].clear()
        res_all_dept = eng.manual_search_courses("u", "p", course_type="all", department="05")
        assert res_all_dept["ok"] is True
        all_paths = [p for m, p, _q in state["requests"] if m == "POST" and p.startswith("/jsxsd/xsxkkc/")]
        assert "/jsxsd/xsxkkc/xsxkGgxxkxk" not in all_paths
    finally:
        srv.shutdown()
        srv.server_close()


def test_ui_department_public_cat_filters_and_no_campus_controls(tmp_path, monkeypatch):
    """离屏 UI：验证移除校区筛选控件、新增开课单位与通选课类别筛选及仅填开课单位保存。"""
    app = _app()
    from src.plugin_manager import Api
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.ui_dialog import CatalogPickerDialog, CourseGrabberDialog, TargetEditDialog

    monkeypatch.setattr(ui_mod, "show_toast", lambda *a, **kw: None)
    mod, cls, _recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "dept_ui.toml"

    cat_dir = tmp_path / "stu_assistant_cache" / "jw"
    cat_dir.mkdir(parents=True, exist_ok=True)
    (cat_dir / "course_catalog.json").write_text(
        json.dumps({
            "courses": {
                "BUS101": {"code": "BUS101", "name": "管理学", "credit": "2", "dept": "商学院", "general_cat": "", "leader": "陈"},
                "ART101": {"code": "ART101", "name": "美术鉴赏", "credit": "2", "dept": "艺术教育中心", "general_cat": "艺术教育课", "leader": "王"},
                "SCI101": {"code": "SCI101", "name": "科学导论", "credit": "2", "dept": "物理系", "general_cat": "科学与科学方法选修课", "leader": "李"},
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        plg = cls()
        assert plg.start(api) is True

        # 1. TargetEditDialog：无 editCampus、有 cmbDepartment（初始为空字符串）、公选课隐藏 deptRowWrap 且保存清空 department
        ed = TargetEditDialog(plg)
        try:
            assert not hasattr(ed, "editCampus")
            assert hasattr(ed, "cmbDepartment") and hasattr(ed, "deptRowWrap")
            assert ed.cmbDepartment.text() == ""
            assert ed.cmbDepartment.count() >= 3
            ed.cmbType.setCurrentIndex(ed.cmbType.findData("inplan"))
            assert ed.deptRowWrap.isHidden() is False
            assert ed.catRowWrap.isHidden() is True
            ed.cmbDepartment.setText("商学院")
            # 切到公选课：隐藏开课单位行、显示通选课类别行，保存后 department 为空
            ed.cmbType.setCurrentIndex(ed.cmbType.findData("public"))
            assert ed.deptRowWrap.isHidden() is True
            assert ed.catRowWrap.isHidden() is False
            ed._on_save()
            t_pub_res = ed.result_target()
            assert t_pub_res is not None and t_pub_res.course_type == "public" and t_pub_res.department == ""
            # 切回计划选课：重新显示开课单位行并仅填开课单位可保存
            ed.cmbType.setCurrentIndex(ed.cmbType.findData("inplan"))
            assert ed.deptRowWrap.isHidden() is False
            ed.cmbDepartment.setText("商学院")
            ed._on_save()
            t_res = ed.result_target()
            assert t_res is not None
            assert t_res.department == "商学院"
            assert not hasattr(t_res, "campus")
            plg.targets.append(t_res)
            plg.save_targets(plg.targets)
        finally:
            ed.close()

        # 2. CourseGrabberDialog：表头无校区，第 6 列显示 开课单位/分组；手动页公选课隐藏 cmbDepartment，仅显示 cmbPublicCat
        dlg = CourseGrabberDialog(plg)
        try:
            dlg.show()
            app.processEvents()
            assert dlg.tableTargets.horizontalHeaderItem(6).text() == "开课单位/分组"
            assert "商学院" in dlg.tableTargets.item(0, 6).text()
            assert dlg.tableMatched.horizontalHeaderItem(4).text() == "开课单位/地点"

            mt = dlg._page_manual
            assert not hasattr(mt, "cmbLocalCampus")
            assert hasattr(mt, "cmbDepartment") and hasattr(mt, "cmbPublicCat")
            assert mt.cmbDepartment.isVisibleTo(mt) is True
            assert mt.cmbPublicCat.isVisibleTo(mt) is False

            mt._switch_mode("public")
            app.processEvents()
            assert mt.cmbDepartment.isVisibleTo(mt) is False
            assert mt.cmbPublicCat.isVisibleTo(mt) is True
            assert "开课单位" not in mt.editKeyword.placeholderText()
            mt._last_query_dept = ""
            mt._last_query_pcat = 0
            mt._raw_results = [
                {
                    "code": "ART101", "name": "美术鉴赏", "teacher": "王",
                    "raw_time": "1-16周 星期一 3-4", "time_text": "1-16周 星期一 3-4",
                    "location": "A101", "campus": "东海岸校区", "department": "艺术教育中心",
                    "public_category": 2, "public_category_name": "艺术教育课",
                    "enrolled": "10", "remaining": "5", "remaining_int": 5,
                    "conflict_note": "", "xkzt": "0", "lesson_id": "L1", "enroll_id": "E1", "course_type": "public",
                },
                {
                    "code": "SCI101", "name": "科学导论", "teacher": "李",
                    "raw_time": "1-16周 星期二 3-4", "time_text": "1-16周 星期二 3-4",
                    "location": "E101", "campus": "桑浦山校区", "department": "物理系",
                    "public_category": 6, "public_category_name": "科学与科学方法选修课",
                    "enrolled": "10", "remaining": "5", "remaining_int": 5,
                    "conflict_note": "", "xkzt": "0", "lesson_id": "L2", "enroll_id": "E2", "course_type": "public",
                },
            ]
            mt._render_table()
            assert mt.tableResults.rowCount() == 2
            assert "[艺术教育]" in mt.tableResults.item(0, 1).text()
            assert "艺术教育中心" in mt.tableResults.item(0, 4).text()

            # 公选课本地按通选课类别快筛
            mt.cmbPublicCat.setCurrentIndex(mt.cmbPublicCat.findData(2))
            assert mt.tableResults.rowCount() == 1
            assert mt.tableResults.item(0, 0).text() == "ART101"
            mt.cmbPublicCat.setCurrentIndex(0)
            assert mt.tableResults.rowCount() == 2

            # inplan 模式本地按开课单位快筛（含带前导编号前缀选项 '[05]物理系'）
            mt._switch_mode("inplan")
            mt._update_shell_filter_options({
                "kkdw_options": [{"value": "05", "label": "[05]物理系"}, {"value": "06", "label": "商学院"}],
            })
            mt._last_query_dept = ""
            mt._render_table()
            idx_phy = mt.cmbDepartment.findData("05")
            assert idx_phy > 0
            mt.cmbDepartment.setCurrentIndex(idx_phy)
            assert mt.tableResults.rowCount() == 1
            assert mt.tableResults.item(0, 0).text() == "SCI101"
        finally:
            dlg.close()

        # 3. CatalogPickerDialog：按开课单位与通选课类别筛选准确
        cat_dlg = CatalogPickerDialog(api)
        try:
            assert cat_dlg.table.rowCount() == 3
            cat_dlg.cmbDept.setCurrentIndex(cat_dlg.cmbDept.findData("商学院"))
            assert cat_dlg.table.rowCount() == 1
            assert cat_dlg.table.item(0, 0).text() == "BUS101"
            cat_dlg.cmbDept.setCurrentIndex(0)
            cat_dlg.cmbGeneralCat.setCurrentIndex(cat_dlg.cmbGeneralCat.findData("艺术教育课"))
            assert cat_dlg.table.rowCount() == 1
            assert cat_dlg.table.item(0, 0).text() == "ART101"
        finally:
            cat_dlg.close()

        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_manual_drop_and_conflict_enroll_use_themed_frameless_confirm(tmp_path, monkeypatch):
    """验证手动退选课与冲突选课确认不再使用原生 MessageBox，而是使用统一主题 FramelessDialog.show_confirm。"""
    app = _app()
    from src.plugin_manager import Api
    import course_grabber_core.manual_tab as mt_mod
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.ui_dialog import CourseGrabberDialog

    assert not hasattr(mt_mod, "MessageBox")
    monkeypatch.setattr(ui_mod, "show_toast", lambda *a, **kw: None)
    monkeypatch.setattr(mt_mod, "show_toast", lambda *a, **kw: None)

    bg_calls = []
    monkeypatch.setattr(mt_mod, "run_bg", lambda fn, name, cb, **kw: bg_calls.append(name))

    confirm_calls = []
    confirm_return = [False]

    def fake_confirm(title, content, parent=None, **kwargs):
        confirm_calls.append({"title": title, "content": content, "parent": parent, **kwargs})
        return confirm_return[0]

    monkeypatch.setattr(mt_mod.FramelessDialog, "show_confirm", staticmethod(fake_confirm))

    mod, cls, _recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "manual_confirm_ui.toml"
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        plg = cls()
        assert plg.start(api) is True

        dlg = CourseGrabberDialog(plg)
        try:
            mt = dlg._page_manual
            enrolled_row = {
                "code": "MAT101",
                "name": "高等数学",
                "teacher": "张老师",
                "raw_time": "1-16周 星期一 3-4",
                "time_text": "1-16周 星期一 3-4",
                "lesson_id": "L100",
                "record_id": "R100",
                "course_type": "inplan",
                "xkzt": "9",
            }
            mt._selected_courses = [enrolled_row]
            mt._selected_by_lid = {"L100": enrolled_row}

            # 1. 退选课程确认：取消不发起请求，确认才触发后台任务；使用 tone="danger"
            mt._mode = "selected"
            mt._raw_results = [enrolled_row]
            mt._render_table()
            mt.tableResults.selectRow(0)
            app.processEvents()

            confirm_return[0] = False
            mt._on_drop_clicked()
            assert len(confirm_calls) == 1
            assert confirm_calls[-1]["title"] == "确认退选课程"
            assert confirm_calls[-1]["ok_text"] == "确认退选"
            assert confirm_calls[-1]["cancel_text"] == "取消"
            assert confirm_calls[-1]["tone"] == "danger"
            assert bg_calls == []

            confirm_return[0] = True
            mt._on_drop_clicked()
            assert bg_calls == ["course_grabber_manual_drop_tab"]

            # 2. 冲突选课确认：取消不发起请求，确认才触发后台任务；使用 tone="warning"
            bg_calls.clear()
            conflict_cand = {
                "code": "PHY201",
                "name": "大学物理",
                "teacher": "李老师",
                "raw_time": "1-16周 星期一 3-4",
                "time_text": "1-16周 星期一 3-4",
                "lesson_id": "L200",
                "enroll_id": "E200",
                "course_type": "inplan",
                "xkzt": "0",
                "remaining_int": 3,
                "remaining": "3",
                "enrolled": "10",
            }
            mt._mode = "inplan"
            mt._last_query_dept = ""
            mt._last_query_pcat = 0
            mt._raw_results = [conflict_cand]
            mt._render_table()
            mt.tableResults.selectRow(0)
            app.processEvents()

            confirm_return[0] = False
            mt._on_enroll_clicked()
            assert len(confirm_calls) == 3
            assert confirm_calls[-1]["title"] == "检测到上课时间冲突"
            assert confirm_calls[-1]["ok_text"] == "仍然提交"
            assert confirm_calls[-1]["cancel_text"] == "取消"
            assert confirm_calls[-1]["tone"] == "warning"
            assert bg_calls == []

            confirm_return[0] = True
            mt._on_enroll_clicked()
            assert bg_calls == ["course_grabber_manual_enroll_tab"]
        finally:
            dlg.close()
        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_course_grabber_tables_unified_column_controller_and_ergonomics(tmp_path, monkeypatch):
    """验证抢课附属插件全部 8 张表格统一使用 _InteractiveTableColumnController、成对拖动、防叠加 detach、单行提示与主题着色。"""
    app = _app()
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QHeaderView
    from plugin_sdk import _InteractiveTableColumnController
    from src.plugin_manager import Api
    from ui.theme import apply_app_theme, get_palette
    import course_grabber_core.manual_tab as mt_mod
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.models import GrabTarget
    from course_grabber_core.ui_dialog import (
        CatalogPickerDialog,
        CourseGrabberDialog,
        ProgressCoursePickerDialog,
        _account_hash,
    )

    monkeypatch.setattr(ui_mod, "show_toast", lambda *a, **kw: None)
    monkeypatch.setattr(mt_mod, "show_toast", lambda *a, **kw: None)

    mod, cls, _recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "cg_tables_unified.toml"

    # 准备课程库与学业进度缓存
    jw_dir = tmp_path / "stu_assistant_cache" / "jw"
    acc_dir = jw_dir / _account_hash("24demo")
    acc_dir.mkdir(parents=True, exist_ok=True)
    (jw_dir / "course_catalog.json").write_text(
        json.dumps({
            "courses": {
                "CST2010A": {"code": "CST2010A", "name": "操作系统原理与设计", "credit": "3", "dept": "工学院", "assess": "考试", "leader": "王老师"}
            }
        }, ensure_ascii=False),
        encoding="utf-8",
    )
    (acc_dir / "progress.json").write_text(
        json.dumps({
            "title": "培养方案学业进度",
            "categories": [{
                "name": "专业核心课程",
                "status": "未完成",
                "required": 6.0, "earned": 0.0, "in_progress": 0.0, "remaining": 6.0,
                "courses": [{"code": "CST2010A", "name": "操作系统原理与设计", "nature": "专业必修", "attr": "必修", "credit": 3.0, "term": "3", "status": "未完成"}],
            }],
            "general_edu": [{
                "name": "艺术教育课",
                "status": "未完成",
                "required": 2.0, "earned": 0.0, "in_progress": 0.0, "remaining": 2.0,
                "courses": [{"code": "ART101", "name": "合唱艺术", "nature": "公共选修", "credit": 2.0, "status": "未完成"}],
            }],
        }, ensure_ascii=False),
        encoding="utf-8",
    )

    def _assert_controller_invariants(tbl, label: str):
        ctrl = getattr(tbl, "_col_controller", None)
        assert isinstance(ctrl, _InteractiveTableColumnController), f"{label} 缺少 _InteractiveTableColumnController"
        hh = tbl.horizontalHeader()
        n = tbl.columnCount()
        assert hh.stretchLastSection() is False, label
        assert hh.cascadingSectionResizes() is False, label
        assert tbl.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff, label
        for c in range(n - 1):
            assert hh.sectionResizeMode(c) == QHeaderView.Interactive, f"{label} col {c}"
        assert hh.sectionResizeMode(n - 1) == QHeaderView.Fixed, f"{label} last col"
        widths = [tbl.columnWidth(c) for c in range(n)]
        assert sum(widths) == tbl.viewport().width(), f"{label} widths={widths} vp={tbl.viewport().width()}"
        assert all(cw >= ctrl.MIN_COL_WIDTH for cw in widths), f"{label} widths={widths}"
        assert tbl.horizontalScrollBar().maximum() == 0, label

    def _drag_divider(tbl, left_col: int, dx: int):
        hh = tbl.horizontalHeader()
        x0 = hh.sectionPosition(left_col + 1)
        y0 = hh.height() // 2
        hvp = hh.viewport()
        QTest.mousePress(hvp, Qt.LeftButton, Qt.NoModifier, QPoint(x0, y0))
        app.processEvents()
        QTest.mouseMove(hvp, QPoint(x0 + dx, y0))
        app.processEvents()
        QTest.mouseRelease(hvp, Qt.LeftButton, Qt.NoModifier, QPoint(x0 + dx, y0))
        app.processEvents()

    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        plg = cls()
        assert plg.start(api) is True
        plg.targets = [
            GrabTarget(id="t1", enabled=True, course_type="inplan", course_code="CST2010A", course_name="操作系统", teachers=["王老师"], priority=1),
            GrabTarget(id="t2", enabled=True, course_type="public", keyword="合唱", priority=2),
        ]
        plg.save_targets(plg.targets)

        dlg = CourseGrabberDialog(plg)
        prog_dlg = ProgressCoursePickerDialog(plg, multi_select=True)
        cat_dlg = CatalogPickerDialog(api)
        try:
            dlg.show()
            prog_dlg.show()
            cat_dlg.show()
            app.processEvents()

            # 1. 验证全部 8 张表格的控制器与不变量（宽/窄尺寸）及顶层弹窗禁用 heightForWidth 反弹
            from PySide6.QtCore import QRect
            assert dlg.hasHeightForWidth() is False
            assert dlg.heightForWidth(940) == -1
            for tab_key in ("targets", "manual"):
                if tab_key == "manual":
                    dlg._page_manual._initial_loaded = True
                dlg._switch_tab(tab_key)
                app.processEvents()
                for target_h in (739, 727, 680):
                    req_h = max(target_h, dlg.minimumHeight())
                    dlg.setGeometry(QRect(0, 0, 940, req_h))
                    app.processEvents()
                    assert dlg.width() == 940 and dlg.height() == req_h

            dlg._switch_tab("targets")
            app.processEvents()
            assert dlg.tableTargets.contextMenuPolicy() == Qt.CustomContextMenu
            _assert_controller_invariants(dlg.tableTargets, "tableTargets")

            # 在 tableTargets 上执行真实拖拽（主列 3|4 与末条内部分隔线 6|7）
            for w, h in ((1100, 720), (760, 540), (960, 680)):
                dlg.resize(w, h)
                app.processEvents()
                _assert_controller_invariants(dlg.tableTargets, f"tableTargets@{w}x{h}")

            tbl_t = dlg.tableTargets
            hh_t = tbl_t.horizontalHeader()
            nt = tbl_t.columnCount()
            min_w = tbl_t._col_controller.MIN_COL_WIDTH
            wt_before = [tbl_t.columnWidth(c) for c in range(nt)]
            pt_before = [hh_t.sectionPosition(c) for c in range(nt)]
            vp_t = tbl_t.viewport().width()

            _drag_divider(tbl_t, 3, 28)
            assert tbl_t.columnWidth(3) == wt_before[3] + 28
            assert tbl_t.columnWidth(4) == wt_before[4] - 28
            for c in range(nt):
                if c not in (3, 4):
                    assert tbl_t.columnWidth(c) == wt_before[c]
                    assert hh_t.sectionPosition(c) == pt_before[c]
            assert sum(tbl_t.columnWidth(c) for c in range(nt)) == vp_t

            # 钳制测试
            pair_34 = tbl_t.columnWidth(3) + tbl_t.columnWidth(4)
            _drag_divider(tbl_t, 3, 500)
            assert tbl_t.columnWidth(4) == min_w
            assert tbl_t.columnWidth(3) == pair_34 - min_w

            # 末条内部分隔线
            wt_pre_last = [tbl_t.columnWidth(c) for c in range(nt)]
            pt_pre_last = [hh_t.sectionPosition(c) for c in range(nt)]
            _drag_divider(tbl_t, nt - 2, -20)
            assert tbl_t.columnWidth(nt - 2) == wt_pre_last[nt - 2] - 20
            assert tbl_t.columnWidth(nt - 1) == wt_pre_last[nt - 1] + 20
            for c in range(nt - 2):
                assert tbl_t.columnWidth(c) == wt_pre_last[c]
                assert hh_t.sectionPosition(c) == pt_pre_last[c]

            # 直接调整最后一列右边界应被拒绝
            saved_t = [tbl_t.columnWidth(c) for c in range(nt)]
            hh_t.resizeSection(nt - 1, saved_t[-1] + 40)
            app.processEvents()
            assert [tbl_t.columnWidth(c) for c in range(nt)] == saved_t

            # 放大后缩回无舍入漂移
            dlg.resize(1240, 740)
            app.processEvents()
            _assert_controller_invariants(tbl_t, "tableTargets@1240")
            dlg.resize(960, 680)
            app.processEvents()
            assert [tbl_t.columnWidth(c) for c in range(nt)] == saved_t

            # 日志页 tableMatched
            dlg._switch_tab("logs")
            app.processEvents()
            assert dlg.tableMatched.contextMenuPolicy() == Qt.CustomContextMenu
            matched_row = {
                "code": "CST2010A",
                "name": "操作系统",
                "teacher": "王老师",
                "time_text": "1-16(周) 周一 [03-04节]\n1-16(周) 周三 [06-07节]",
                "department": "工学院",
                "location": "E101",
                "remaining": "3",
                "status": "试运行命中",
                "course_type": "inplan",
            }
            plg.engine._matched_map = {("t1", "L_m1"): dict(matched_row)}
            dlg._refresh_matched_table([matched_row], force=True)
            _assert_controller_invariants(dlg.tableMatched, "tableMatched")
            assert dlg.tableMatched.item(0, 3).text() == "1-16(周) 周一 [03-04节] / 1-16(周) 周三 [06-07节]"
            assert "\n" in dlg.tableMatched.item(0, 3).toolTip()

            # 主题切换同步刷新 tableTargets 与 tableMatched 语义色
            plg.engine._target_states = {"t1": {"status": "enrolled"}, "t2": {"status": "failed"}}
            dlg._refresh_target_table(force=True)
            for mode, scheme in (("light", "ocean"), ("dark", "rose")):
                apply_app_theme(theme_mode=mode, color_scheme=scheme)
                app.processEvents()
                pal = get_palette()
                assert dlg.tableTargets.item(0, 7).foreground().color().name().lower() == str(pal["success_fg"]).lower()
                assert dlg.tableTargets.item(1, 7).foreground().color().name().lower() == str(pal["error_fg"]).lower()
                assert dlg.tableMatched.item(0, 6).foreground().color().name().lower() == str(pal["accent"]).lower()

            # 进度选择器 4 张表 & 课程库选择器表
            prog_dlg._switch_view("categories")
            app.processEvents()
            _assert_controller_invariants(prog_dlg.tableCategories, "tableCategories")
            _assert_controller_invariants(prog_dlg.tableCatCourses, "tableCatCourses")
            prog_dlg._switch_view("general")
            app.processEvents()
            _assert_controller_invariants(prog_dlg.tableGeneral, "tableGeneral")
            _assert_controller_invariants(prog_dlg.tableGenCourses, "tableGenCourses")
            _assert_controller_invariants(cat_dlg.table, "CatalogPickerDialog.table")
            assert cat_dlg.table.item(0, 0).textAlignment() == Qt.AlignCenter
            assert cat_dlg.table.item(0, 2).textAlignment() == Qt.AlignCenter
            assert cat_dlg.table.item(0, 1).toolTip() == "操作系统原理与设计"

            # 2. 手动选课表 tableResults：默认分栏下课程名称 >= 90px、跨搜索模式保宽、切换 selected 后旧控制器正确 detach
            dlg._page_manual._initial_loaded = True
            dlg._switch_tab("manual")
            app.processEvents()
            mt = dlg._page_manual
            tbl_r = mt.tableResults
            _assert_controller_invariants(tbl_r, "tableResults")
            assert tbl_r.columnWidth(1) >= 90, f"课程名称列过窄: {tbl_r.columnWidth(1)}"

            # 填入多行时间候选，验证单行折叠 + ToolTip 保留全文
            mt._last_query_dept = ""
            mt._last_query_pcat = 0
            mt._raw_results = [{
                "code": "CST2010A",
                "name": "操作系统",
                "teacher": "王老师",
                "raw_time": "1-16(周) 周一 [03-04节]<br/>1-16(周) 周三 [06-07节]",
                "time_text": "1-16(周) 周一 [03-04节]\n1-16(周) 周三 [06-07节]",
                "location": "E101",
                "department": "工学院",
                "enrolled": "10",
                "remaining": "5",
                "remaining_int": 5,
                "conflict_note": "",
                "xkzt": "0",
                "lesson_id": "L1",
                "enroll_id": "E1",
                "course_type": "inplan",
            }]
            mt._render_table()
            assert tbl_r.item(0, 3).text() == "1-16(周) 周一 [03-04节] / 1-16(周) 周三 [06-07节]"
            assert "1-16(周) 周一 [03-04节]\n1-16(周) 周三 [06-07节]" in tbl_r.item(0, 3).toolTip()
            assert "开课单位：工学院" in tbl_r.item(0, 3).toolTip()

            # 拖拽 1|2 并确认 inplan <-> public 保留同一控制器和列宽
            ctrl_search_1 = tbl_r._col_controller
            wr_before = [tbl_r.columnWidth(c) for c in range(tbl_r.columnCount())]
            _drag_divider(tbl_r, 1, 20)
            wr_dragged = [tbl_r.columnWidth(c) for c in range(tbl_r.columnCount())]
            assert wr_dragged[1] == wr_before[1] + 20
            assert wr_dragged[2] == wr_before[2] - 20

            mt._switch_mode("public")
            app.processEvents()
            assert tbl_r._col_controller is ctrl_search_1
            assert [tbl_r.columnWidth(c) for c in range(tbl_r.columnCount())] == wr_dragged

            # 切换到 selected 再切回 inplan：旧控制器已 detach，拖拽仍精确等量无二次跳变
            mt._switch_mode("selected")
            app.processEvents()
            ctrl_sel = tbl_r._col_controller
            assert ctrl_sel is not ctrl_search_1
            assert ctrl_search_1._table is None
            _assert_controller_invariants(tbl_r, "tableResults@selected")

            mt._switch_mode("inplan")
            app.processEvents()
            ctrl_search_2 = tbl_r._col_controller
            assert ctrl_search_2 is not ctrl_sel
            assert ctrl_sel._table is None
            _assert_controller_invariants(tbl_r, "tableResults@inplan_reentered")

            wr2_before = [tbl_r.columnWidth(c) for c in range(tbl_r.columnCount())]
            _drag_divider(tbl_r, 1, 18)
            assert tbl_r.columnWidth(1) == wr2_before[1] + 18
            assert tbl_r.columnWidth(2) == wr2_before[2] - 18

            # 隐藏课表 / 显示课表后自动重铺满新视口且无横向滚动条
            mt._toggle_timetable()
            app.processEvents()
            _assert_controller_invariants(tbl_r, "tableResults@hidden_tt")
            mt._toggle_timetable()
            app.processEvents()
            _assert_controller_invariants(tbl_r, "tableResults@shown_tt")
        finally:
            dlg.close()
            prog_dlg.close()
            cat_dlg.close()
        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg


def test_manual_tab_dept_query_shows_results_without_switching_and_public_ignores_dept(tmp_path, monkeypatch):
    """回归：选开课单位/通选类别查询后不切换即显示全部服务端结果；公选课忽略开课单位。"""
    app = _app()
    from src.plugin_manager import Api
    import course_grabber_core.manual_tab as mt_mod
    import course_grabber_core.ui_dialog as ui_mod
    from course_grabber_core.matcher import match_course
    from course_grabber_core.models import CourseCandidate, GrabTarget
    from course_grabber_core.ui_dialog import CourseGrabberDialog

    # 1. match_course 对 public 目标忽略 department
    cand_pub = CourseCandidate(code="ART201", name="艺术赏析", course_type="public", department="艺术教育中心")
    assert match_course(GrabTarget(course_type="public", department="商学院"), cand_pub)[0] is True
    assert match_course(GrabTarget(course_type="inplan", department="商学院"), cand_pub)[0] is False

    monkeypatch.setattr(ui_mod, "show_toast", lambda *a, **kw: None)
    monkeypatch.setattr(mt_mod, "show_toast", lambda *a, **kw: None)
    # 同步执行 run_bg 以便断言 _on_search._done() 完整链路
    search_calls = []

    def sync_run_bg(fn, name, cb, **kw):
        res = fn()
        cb(res)

    monkeypatch.setattr(mt_mod, "run_bg", sync_run_bg)

    mod, cls, _recs = _load_grabber_plugin()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "dept_regression.toml"
    try:
        api = Api(MagicMock(name="u", password="p"), MagicMock(name="u", password="p", key=""), "test", str(tmp_path), "", "")
        api.wifi.name = "24demo"
        api.wifi.password = "secret"
        plg = cls()
        assert plg.start(api) is True

        def fake_manual_search(user, pwd, **kwargs):
            search_calls.append(dict(kwargs))
            ctype = kwargs.get("course_type")
            if ctype == "inplan":
                return {
                    "ok": True,
                    "course_type": "inplan",
                    "paged": True,
                    "start": 0,
                    "total": 2,
                    "kkdw_options": [{"value": "03", "label": "工学院"}, {"value": "05", "label": "商学院"}],
                    "candidates": [
                        {
                            "code": "CIV201", "name": "结构力学", "teacher": "张",
                            "raw_time": "1-16周 星期一 1-2", "time_text": "1-16周 星期一 1-2",
                            "location": "D101", "department": "土木与智慧建设工程系", "department_code": "",
                            "enrolled": "10", "remaining": "5", "remaining_int": 5, "course_type": "inplan",
                            "lesson_id": "L1", "enroll_id": "E1", "xkzt": "0", "conflict_note": "",
                        },
                        {
                            "code": "ENG202", "name": "工程导论", "teacher": "李",
                            "raw_time": "1-16周 星期二 3-4", "time_text": "1-16周 星期二 3-4",
                            "location": "D102", "department": "", "department_code": "",
                            "enrolled": "10", "remaining": "5", "remaining_int": 5, "course_type": "inplan",
                            "lesson_id": "L2", "enroll_id": "E2", "xkzt": "0", "conflict_note": "",
                        },
                    ],
                }
            return {
                "ok": True,
                "course_type": "public",
                "paged": True,
                "start": 0,
                "total": 1,
                "public_cat_options": [{"value": "2", "label": "艺术教育课"}],
                "candidates": [
                    {
                        "code": "ART201", "name": "艺术赏析", "teacher": "王",
                        "raw_time": "1-16周 星期三 3-4", "time_text": "1-16周 星期三 3-4",
                        "location": "A101", "department": "", "department_code": "",
                        "public_category": 0, "public_category_name": "通识选修",
                        "enrolled": "10", "remaining": "5", "remaining_int": 5, "course_type": "public",
                        "lesson_id": "L3", "enroll_id": "E3", "xkzt": "0", "conflict_note": "",
                    },
                ],
            }

        plg.engine.manual_search_courses = fake_manual_search

        dlg = CourseGrabberDialog(plg)
        try:
            mt = dlg._page_manual
            # 先模拟仅含 fallback 选项（value="工学院"）升级为壳页编码选项（value="03", label="工学院"）
            mt._kkdw_options = []
            mt._fallback_depts = ["工学院", "商学院"]
            mt._populate_department_combo()
            mt.cmbDepartment.setCurrentIndex(mt.cmbDepartment.findData("工学院"))
            mt._on_search(reset_page=True)
            app.processEvents()

            # 不切换开课单位即刻显示全部 2 条结果，且 _last_query_dept 已同步为 "03"，无误提示
            assert mt._last_query_dept == "03"
            assert mt.cmbDepartment.currentData() == "03"
            assert mt.tableResults.rowCount() == 2
            assert mt._local_filter_notice == ""
            assert "筛选条件已变更" not in mt.lblLocalCount.text()

            # 切到另一开课单位 "商学院"：仍展示原结果并给出变更提示；切回 "工学院" 恢复无提示
            mt.cmbDepartment.setCurrentIndex(mt.cmbDepartment.findData("05"))
            assert mt.tableResults.rowCount() == 2
            assert mt._local_filter_notice == "筛选条件已变更，点击「查询」更新"
            mt.cmbDepartment.setCurrentIndex(mt.cmbDepartment.findData("03"))
            assert mt.tableResults.rowCount() == 2
            assert mt._local_filter_notice == ""

            # 切到公选课查询：即使刚才 inplan 选着 "工学院"，提交 department="" 且按 szjylb 查询后无需切换即刻显示结果
            mt._switch_mode("public")
            mt.cmbPublicCat.setCurrentIndex(mt.cmbPublicCat.findData(2))
            mt._on_search(reset_page=True)
            app.processEvents()
            assert search_calls[-1]["department"] == ""
            assert search_calls[-1]["public_category"] == 2
            assert mt.tableResults.rowCount() == 1
            assert mt._local_filter_notice == ""
        finally:
            dlg.close()
        plg.on_disable()
    finally:
        mod.PLUGIN_CFG = old_cfg





