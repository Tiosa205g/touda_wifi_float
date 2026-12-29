"""MYSTU 模块单元测试（解析器、状态归一化、提醒去重、快照、ICS、同步路径、客户端 Mock、UI 与联动）。"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
import sys
import tempfile
import threading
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

from stu_assistant_core import jw_module, mystu_client, mystu_module


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_resp(
    status_code: int = 200,
    text: str = "",
    *,
    url: str = "https://my.stu.edu.cn/",
    json_data=None,
    headers: dict | None = None,
    raw_bytes: bytes | None = None,
):
    r = MagicMock()
    r.status_code = status_code
    r.url = url
    r.headers = dict(headers or {"Content-Type": "text/html; charset=utf-8"})
    if json_data is not None:
        import json
        payload = json.dumps(json_data, ensure_ascii=False)
        r.text = payload
        r.content = payload.encode("utf-8")
        r.json = lambda: json_data
        r.headers.setdefault("Content-Type", "application/json; charset=utf-8")
    elif raw_bytes is not None:
        r.content = raw_bytes
        r.text = raw_bytes.decode("utf-8", errors="replace")
        r.iter_content = lambda chunk_size=65536: iter([raw_bytes])
    else:
        r.text = text
        r.content = text.encode("utf-8")
    r.close = MagicMock()
    return r


# ── 解析器测试（全虚构样本，不含任何真实用户信息） ──

def test_parse_mystu_courses_and_posts():
    courses_payload = {
        "fields": "id,name,role,attendanceYear,attendanceSemester,courseCode,groupId,groupName,url,startTime",
        "items": [
            [
                "c1", "示例结构力学I", "student", 2026, 1, "CIV1001", "g1", "2026202710001",
                "https://my.stu.edu.cn/courses/campus/course/view.php?id=9001", 1788220800000,
            ],
            [
                "c2", "示例英语写作", "student", 2025, 2, "ENG1002", "g2", "2025202620001",
                "https://my.stu.edu.cn/courses/campus/course/view.php?id=9002", 1772323200000,
            ],
        ],
    }
    courses = mystu_client.parse_mystu_courses(courses_payload, moodle_titles={"9001": "[2026秋] 示例结构力学I 张老师"})
    assert len(courses) == 2
    assert courses[0]["term_key"] == "2026-1"
    assert courses[0]["term_label"] == "2026秋"
    assert courses[0]["moodle_id"] == "9001"
    assert courses[1]["term_label"] == "2026春"

    posts_payload = {
        "fields": (
            "id,creator,createTime,content,entityId,entityName,entityCode,courseGroupId,"
            "groupAttendanceYear,groupAttendanceSemester,sticky,files,pollOptions,comments,likeds"
        ),
        "totalNum": 1,
        "totalPage": 2,
        "pageNo": 1,
        "items": [[
            "p1",
            {"displayName": "张老师", "fullName": "张某"},
            1795000000000,
            "<p>第一周作业要求<br>请查阅附件</p>",
            "c1",
            "示例结构力学I",
            "CIV1001",
            "g1",
            2026,
            1,
            True,
            [["fid123", "第1章讲义.pdf", "pdf"]],
            [{"content": "选项A"}, {"content": "选项B"}],
            {
                "fields": "id,creator,createTime,content",
                "totalNum": 1,
                "items": [["cm1", {"displayName": "测试同学"}, 1795003600000, "<p>收到！</p>"]],
            },
            5,
        ]],
    }
    parsed = mystu_client.parse_mystu_posts(posts_payload)
    assert parsed["total_page"] == 2
    assert len(parsed["posts"]) == 1
    p0 = parsed["posts"][0]
    assert p0["sticky"] is True
    assert "第一周作业要求" in p0["content_text"]
    assert len(p0["files"]) == 1
    assert p0["files"][0]["filename"] == "第1章讲义.pdf"
    assert "fid123" in p0["files"][0]["url"]
    assert p0["polls"] == ["选项A", "选项B"]
    assert p0["comments_count"] == 1
    assert p0["comments"][0]["content"] == "收到！"


def test_parse_moodle_dashboard_course_folder_and_gradebook():
    dash_html = """
    <div class="block_course_overview">
      <div class="coursebox">
        <div class="course_title"><a href="https://my.stu.edu.cn/courses/campus/course/view.php?id=9001">[2026秋] 示例结构力学I 张老师</a></div>
        <div class="activity_overview">您有需要留意的作业</div>
      </div>
    </div>
    <div class="block_navigation">
      <a href="https://my.stu.edu.cn/courses/campus/course/view.php?id=9002">[2026春] 示例英语写作 李老师</a>
    </div>
    """
    dash = mystu_client.parse_moodle_dashboard(dash_html)
    assert dash["moodle_titles"]["9001"] == "[2026秋] 示例结构力学I 张老师"
    assert dash["moodle_titles"]["9002"] == "[2026春] 示例英语写作 李老师"
    assert dash["course_alerts"]["9001"] == ["您有需要留意的作业"]

    course_html = """
    <ul>
      <li class="section main">
        <span class="sectionname">第1周</span>
        <ul>
          <li class="activity modtype_resource">
            <a href="https://my.stu.edu.cn/courses/campus/mod/resource/view.php?id=101">
              <span class="instancename">0 绪论<span class="accesshide"> 文件</span></span>
            </a>
          </li>
          <li class="activity modtype_folder">
            <a href="https://my.stu.edu.cn/courses/campus/mod/folder/view.php?id=102">
              <span class="instancename">课件合集<span class="accesshide"> 文件夹</span></span>
            </a>
          </li>
          <li class="activity modtype_assign">
            <a href="https://my.stu.edu.cn/courses/campus/mod/assign/view.php?id=103">
              <span class="instancename">课程论文<span class="accesshide"> 作业</span></span>
            </a>
          </li>
          <li class="activity modtype_assignment">
            <a href="https://my.stu.edu.cn/courses/campus/mod/assignment/view.php?id=104">
              <span class="instancename">习题1<span class="accesshide"> 作业 (2.2)</span></span>
            </a>
          </li>
        </ul>
      </li>
    </ul>
    """
    meta = {"course_id": "c1", "name": "示例结构力学I", "moodle_id": "9001", "term_key": "2026-1", "term_label": "2026秋"}
    cp = mystu_client.parse_moodle_course_page(course_html, meta)
    assert cp["has_moodle_content"] is True
    assert cp["resources"][0]["title"] == "0 绪论"
    assert cp["folders"][0]["title"] == "课件合集"
    assert len(cp["assignments"]) == 2
    assert cp["assignments"][0]["kind"] == "assign"
    assert cp["assignments"][1]["kind"] == "assignment22"

    folder_html = """
    <div class="foldertree"><div class="filemanager"><ul>
      <li>
        <div class="fp-filename-icon"><span class="fp-filename"></span></div>
        <ul>
          <li>
            <span class="fp-filename-icon">
              <a href="https://my.stu.edu.cn/courses/campus/pluginfile.php/1/mod_folder/content/0/ch1.pdf">
                <span class="fp-filename">ch1.pdf</span>
              </a>
            </span>
          </li>
          <li>
            <div class="fp-filename-icon"><span class="fp-filename">子目录A</span></div>
            <ul>
              <li>
                <span class="fp-filename-icon">
                  <a href="https://my.stu.edu.cn/courses/campus/pluginfile.php/1/mod_folder/content/0/sub/ch2.pdf">
                    <span class="fp-filename">ch2.pdf</span>
                  </a>
                </span>
              </li>
            </ul>
          </li>
        </ul>
      </li>
    </ul></div></div>
    """
    ff = mystu_client.parse_moodle_folder_page(folder_html, meta, folder_name="课件合集")
    assert len(ff) == 2
    assert ff[0]["subpath"] == "课件合集"
    assert ff[1]["subpath"] == "课件合集/子目录A"

    gradebook_html = """
    <table class="user-grade"><tbody>
      <tr><th class="column-itemname">[2026秋] 示例结构力学I</th></tr>
      <tr>
        <th class="column-itemname">习题1</th>
        <td class="column-weight">50.00 %</td>
        <td class="column-grade">92.00</td>
        <td class="column-range">0–100</td>
        <td class="column-percentage">92.00 %</td>
        <td class="column-feedback">很好</td>
        <td class="column-contributiontocoursetotal">46.00 %</td>
      </tr>
      <tr>
        <th class="column-itemname baggt">课程总分 简单加权平均分.</th>
        <td class="column-weight">-</td>
        <td class="column-grade">92.00</td>
        <td class="column-range">0–100</td>
        <td class="column-percentage">92.00 %</td>
        <td class="column-feedback"></td>
        <td class="column-contributiontocoursetotal">-</td>
      </tr>
    </tbody></table>
    """
    gb = mystu_client.parse_moodle_gradebook(gradebook_html, meta)
    assert len(gb) == 2
    assert gb[0]["grade"] == "92.00"
    assert gb[1]["is_total"] is True


def test_parse_assign_and_assignment22_and_summary_badge_policy():
    now = datetime(2026, 12, 26, 12, 0)

    # 新版 assign：已逾期未交的补交作业 -> 不计入活跃角标
    overdue_html = """
    <div id="region-main">
      <h2>补交作业</h2>
      <div id="intro"><div class="no-overflow"><p>用于补交</p></div></div>
      <div class="submissionstatustable"><table class="generaltable">
        <tr><td class="c0">提交状态</td><td class="c1">没有尝试</td></tr>
        <tr><td class="c0">评分状态</td><td class="c1">未评分</td></tr>
        <tr><td class="c0">到期日期</td><td class="c1">2026年11月26日 星期四 00:00</td></tr>
      </table></div>
    </div>
    """
    a_overdue = mystu_client.parse_moodle_assign_detail(
        overdue_html, {"key": "moodle_assign:1", "title": "补交作业", "course_name": "测试课A"}
    )
    a_overdue = mystu_client.normalize_assignment_status(a_overdue, now=now)
    assert a_overdue["status_code"] == "overdue"
    assert a_overdue["is_active_pending"] is False

    # 旧版 assignment 2.2：已提交且已评分
    a22_html = """
    <div id="region-main">
      <div id="intro"><div class="no-overflow"><p>课后习题1.1</p></div></div>
      <div id="dates"><table>
        <tr><td class="c0">开放时间:</td><td class="c1">2026年11月20日 星期五 14:20</td></tr>
        <tr><td class="c0">截止时间:</td><td class="c1">2026年11月28日 星期六 00:00</td></tr>
      </table></div>
      <div id="userfiles">
        <a href="https://my.stu.edu.cn/courses/campus/pluginfile.php/9/mod_assignment/submission/1/hw.pdf">hw.pdf</a>
        最终版本，可以评分
      </div>
      <table class="feedback">
        <tr><td class="topic">
          <div class="fullname">助教甲</div>
          <div class="time">2026年12月2日 星期三 13:07</div>
          <div class="grade">成绩: 95.00 / 100.00</div>
          <div class="comment">过程清晰</div>
        </td></tr>
      </table>
    </div>
    """
    a22 = mystu_client.parse_moodle_assignment22_detail(
        a22_html, {"key": "moodle_assignment22:2", "title": "习题1", "course_name": "测试课B"}
    )
    a22 = mystu_client.normalize_assignment_status(a22, now=now)
    assert a22["status_code"] == "graded"
    assert a22["grade"] == "95.00 / 100.00"
    assert a22["feedback_text"] == "过程清晰"
    assert len(a22["submitted_files"]) == 1

    # 仅有已逾期和已评分时，活跃角标必须为空
    s_clean = mystu_client.build_mystu_summary([a_overdue, a22], now=now)
    assert s_clean["active_unsubmitted_count"] == 0
    assert s_clean["badge_text"] == ""
    assert "95.00" not in " ".join(s_clean["tooltip_lines"])

    # 存在 36h 后截止的有效作业 -> 显示 "1待交"
    a_soon = mystu_client.normalize_assignment_status(
        {
            "key": "moodle_assign:3",
            "title": "课程报告",
            "course_name": "测试课C",
            "submission_status": "还未提交",
            "due_iso": (now + timedelta(hours=36)).isoformat(timespec="minutes"),
        },
        now=now,
    )
    s_soon = mystu_client.build_mystu_summary([a_overdue, a_soon], now=now)
    assert s_soon["active_unsubmitted_count"] == 1
    assert s_soon["due_soon_count"] == 1
    assert s_soon["badge_text"] == "1待交"

    # 存在 10h 后截止 -> 显示 "今截"
    a_urgent = mystu_client.normalize_assignment_status(
        {
            "key": "moodle_assign:4",
            "title": "随堂测",
            "course_name": "测试课C",
            "submission_status": "还未提交",
            "due_iso": (now + timedelta(hours=10)).isoformat(timespec="minutes"),
        },
        now=now,
    )
    s_urgent = mystu_client.build_mystu_summary([a_urgent], now=now)
    assert s_urgent["badge_text"] == "今截"
    assert s_urgent["badge_tone"] == "warning"


def test_diffs_privacy_snapshot_ics_match_and_sync_path():
    now = datetime(2026, 12, 26, 12, 0)
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("", encoding="utf-8")

        # 1. 新作业基线与增量差分
        a1 = {"key": "k1", "title": "作业1", "due_iso": (now + timedelta(hours=40)).isoformat(timespec="minutes"), "submission_status": "还未提交"}
        a2 = {"key": "k2", "title": "作业2", "due_iso": (now + timedelta(hours=12)).isoformat(timespec="minutes"), "submission_status": "还未提交"}
        inited, fresh = mystu_client.diff_new_assignments("demo", [a1], cfg_path=cfg_path)
        assert inited is False and fresh == []
        inited2, fresh2 = mystu_client.diff_new_assignments("demo", [a1, a2], cfg_path=cfg_path)
        assert inited2 is True and [x["key"] for x in fresh2] == ["k2"]

        # 2. 截止前 48h / 24h 分阶段去重提醒
        t1 = mystu_client.diff_due_soon_assignments("demo", [a1, a2], now=now, cfg_path=cfg_path)
        assert {(st, a["key"]) for st, a in t1} == {("48h", "k1"), ("24h", "k2")}
        t2 = mystu_client.diff_due_soon_assignments("demo", [a1, a2], now=now, cfg_path=cfg_path)
        assert t2 == []

        # 3. 通知日志严格剔除分数字段
        mystu_client._append_notify_log([{"time": "2026-12-26 12:00:00", "title": "新作业", "grade": "99", "score": "99"}], cfg_path=cfg_path)
        logs = mystu_client._load_notify_log(cfg_path=cfg_path)
        assert len(logs) == 1
        assert "grade" not in logs[0] and "score" not in logs[0]

        # 4. 新讨论帖差分
        p_inited, p_fresh = mystu_client.diff_new_posts("demo", [{"id": "p1"}], cfg_path=cfg_path)
        assert p_inited is False and p_fresh == []
        p_inited2, p_fresh2 = mystu_client.diff_new_posts("demo", [{"id": "p1"}, {"id": "p2"}], cfg_path=cfg_path)
        assert p_inited2 is True and [p["id"] for p in p_fresh2] == ["p2"]

        # 5. 快照按账号哈希隔离与清理
        store = mystu_client.MystuSnapshotStore(base_dir=Path(td) / "cache")
        assert store.save("accA", "assignments_current", {"term_key": "2026-1"}) is True
        assert store.load("accA", "assignments_current")["term_key"] == "2026-1"
        assert store.load("accB", "assignments_current") is None
        assert store.clear_account("accA") == 1
        assert store.load("accA", "assignments_current") is None

        # 6. .ics 导出
        ics = mystu_client.export_assignments_ics([a1, a2], term_label="2026秋")
        assert "BEGIN:VCALENDAR" in ics
        assert "TZID=Asia/Shanghai" in ics
        assert "TRIGGER:-P1D" in ics
        assert "TRIGGER:-PT2H" in ics

        # 7. 课程模糊匹配与安全路径
        courses = [{"name": "结构力学I", "course_code": "CIV2014A"}]
        assert mystu_client.match_mystu_course(courses, "结构力学Ⅰ（理论）") is courses[0]
        root = Path(td) / "dl"
        safe = mystu_client.resolve_sync_path(root, "2026秋", "结构力学:A/B", "../../etc", "test?.pdf")
        assert root.resolve() in safe.parents
        assert ":" not in safe.name and "?" not in safe.name


def test_mystu_client_login_validate_init_and_download():
    cli = mystu_client.MystuClient(api=None)
    calls = []
    sso_html = '<form id="fm1" action="/login" method="post"><input type="hidden" name="lt" value="L1"/></form>'

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        if url == f"{mystu_client.MYSTU_BASE_URL}/":
            return _make_resp(200, sso_html, url="https://sso.stu.edu.cn/login")
        if method == "POST" and "sso.stu.edu.cn" in url:
            assert kwargs["data"]["username"] == "demo"
            assert kwargs["data"]["password"] == "pwd"
            return _make_resp(200, "ok", url=f"{mystu_client.MYSTU_V3_URL}/")
        if url == mystu_client.MYSTU_VALIDATE_URL:
            return _make_resp(200, json_data={"fullName": "测试"})
        if url == mystu_client.MYSTU_INIT_URL:
            return _make_resp(200, json_data={"id": "u1"})
        if url == mystu_client.MYSTU_COURSES_URL:
            return _make_resp(
                200,
                json_data={
                    "fields": "id,name,role,attendanceYear,attendanceSemester,courseCode,groupId,groupName,url,startTime",
                    "items": [["c1", "测试课", "student", 2026, 1, "T101", "g1", "gn1", "https://my.stu.edu.cn/courses/campus/course/view.php?id=9001", 0]],
                },
            )
        if url == mystu_client.MOODLE_MY_URL:
            return _make_resp(200, '<div class="block_course_overview"></div>')
        if "mod/resource/view.php?id=55" in url:
            return _make_resp(
                200,
                url="https://my.stu.edu.cn/courses/campus/pluginfile.php/10/mod_resource/content/1/lecture1.pdf",
                raw_bytes=b"%PDF-1.4 demo",
                headers={"Content-Type": "application/pdf", "Content-Length": "13"},
            )
        raise AssertionError(f"unexpected request: {method} {url}")

    cli.session.request = fake_request
    cat = cli.fetch_courses_catalog("demo@stu.edu.cn", "pwd")
    assert len(cat["courses"]) == 1
    assert any(u == mystu_client.MYSTU_VALIDATE_URL for _m, u in calls)
    assert any(u == mystu_client.MYSTU_INIT_URL for _m, u in calls)

    with tempfile.TemporaryDirectory() as td:
        dest = Path(td) / "0 绪论"
        res1 = cli.download_file(
            "demo@stu.edu.cn",
            "pwd",
            "https://my.stu.edu.cn/courses/campus/mod/resource/view.php?id=55",
            dest,
            overwrite=False,
        )
        assert res1["status"] == "downloaded"
        assert res1["path"].endswith(".pdf")
        assert Path(res1["path"]).read_bytes() == b"%PDF-1.4 demo"

        # 再次下载跳过已存在文件
        res2 = cli.download_file(
            "demo@stu.edu.cn",
            "pwd",
            "https://my.stu.edu.cn/courses/campus/mod/resource/view.php?id=55",
            dest,
            overwrite=False,
        )
        assert res2["status"] == "skipped"

        # 已取消事件直接返回 cancelled
        ev = threading.Event()
        ev.set()
        res3 = cli.download_file(
            "demo@stu.edu.cn",
            "pwd",
            "https://my.stu.edu.cn/courses/campus/mod/resource/view.php?id=55",
            Path(td) / "another.pdf",
            cancel_event=ev,
        )
        assert res3["status"] == "cancelled"
    cli.close()


def test_mystu_ui_tabs_privacy_dialogs_and_jw_cross_jump(qapp):
    fake_plugin = MagicMock()
    fake_plugin.api = MagicMock()
    fake_plugin.api.logger = MagicMock()
    fake_plugin.get_current_account = lambda: {"name": "demo@stu.edu.cn", "pwd": "pwd"}
    fake_plugin.mystu_store = None
    fake_plugin.mystu_client = MagicMock()
    fake_plugin.mystu_client.resolve_web_url = lambda u: u

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("", encoding="utf-8")
        prev_theme = qconfig.themeMode.value
        with patch.object(mystu_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.mystu_module.run_bg", lambda *a, **kw: None):
            page = mystu_module.MystuPageWidget(fake_plugin)
            page.resize(980, 660)
            try:
                now = datetime.now()
                assign_payload = {
                    "term_key": "2026-1",
                    "term_label": "2026秋",
                    "terms": [{"key": "2026-1", "label": "2026秋"}],
                    "courses": [{"course_id": "c1", "name": "示例结构力学I", "course_code": "CIV2014A", "term_key": "2026-1", "term_label": "2026秋"}],
                    "assignments": [
                        mystu_client.normalize_assignment_status({
                            "key": "a1",
                            "title": "作业1",
                            "course_name": "示例结构力学I",
                            "term_label": "2026秋",
                            "submission_status": "还未提交",
                            "due_iso": (now + timedelta(hours=20)).isoformat(timespec="minutes"),
                            "due_text": "明天",
                            "grade": "",
                            "url": "https://my.stu.edu.cn/courses/campus/mod/assign/view.php?id=1",
                        }, now=now),
                        mystu_client.normalize_assignment_status({
                            "key": "a2",
                            "title": "作业2",
                            "course_name": "示例结构力学I",
                            "term_label": "2026秋",
                            "submission_status": "已提交",
                            "grading_status": "已评分",
                            "grade": "96.00 / 100.00",
                            "feedback_text": "优秀",
                            "url": "https://my.stu.edu.cn/courses/campus/mod/assignment/view.php?id=2",
                        }, now=now),
                    ],
                    "grades": [
                        {
                            "course_name": "示例结构力学I",
                            "item_name": "作业2",
                            "weight": "100 %",
                            "grade": "96.00",
                            "range": "0–100",
                            "percentage": "96.00 %",
                            "feedback": "优秀",
                            "is_total": False,
                        }
                    ],
                    "fetched_at": "2026-12-26 12:00:00",
                }
                page._apply_assignments_data(assign_payload, from_cache=False)
                assert page.tblAssignments.rowCount() == 2
                assert page.tblAssignments.item(1, 4).text() == "96.00 / 100.00"

                # 切换隐私打码
                page._toggle_privacy()
                assert page.tblAssignments.item(1, 4).text() == "***"

                # 切换到平时成绩子视图
                page._switch_assign_mode("grades")
                assert page.tblGrades.rowCount() == 1
                assert page.tblGrades.item(0, 3).text() == "***"

                # 切换课件标签页
                page.switch_to_tab("files")
                page._apply_files_data({
                    "term_key": "2026-1",
                    "term_label": "2026秋",
                    "terms": [{"key": "2026-1", "label": "2026秋"}],
                    "courses": assign_payload["courses"],
                    "files": [
                        {
                            "title": "第1章.pdf",
                            "filename": "第1章.pdf",
                            "source": "moodle_resource",
                            "source_label": "Moodle 资源",
                            "section": "第1周",
                            "subpath": "第1周",
                            "course_name": "示例结构力学I",
                            "term_label": "2026秋",
                            "url": "https://my.stu.edu.cn/courses/campus/mod/resource/view.php?id=10",
                        }
                    ],
                })
                assert page.tblFiles.rowCount() == 1

                # 跨课程联动定位
                page.focus_course("结构力学Ⅰ（理论）", preferred_tab="files")
                assert page._selected_file_course == "示例结构力学I"

                # 切换讨论动态标签页
                page.switch_to_tab("posts")
                page._apply_posts_data({
                    "posts": [{
                        "id": "p1",
                        "course_name": "示例结构力学I",
                        "author": "张老师",
                        "create_time": "2026-12-20 10:00",
                        "content_text": "下周交纸质作业",
                        "files": [{"filename": "模板.doc", "url": "https://my.stu.edu.cn/v3/services/openapi/v1/file/show/f1/t.doc"}],
                        "comments": [],
                        "comments_count": 0,
                        "web_url": "https://my.stu.edu.cn/v3/discussion/index.jsp#/discussion/post/p1",
                    }],
                    "page_no": 1,
                    "total_page": 1,
                })
                assert page.tblPosts.rowCount() == 1

                # 验证两个详情弹窗
                adlg = mystu_module.AssignmentDetailDialog(fake_plugin, assign_payload["assignments"][1], privacy_hidden=True)
                pdlg = mystu_module.PostDetailDialog(fake_plugin, page._posts_filtered[0])
                adlg.close()
                pdlg.close()

                # 验证教务课表课程详情弹窗「MYSTU 课件/作业」按钮跳转
                jw_dlg = jw_module.CourseDetailDialog(fake_plugin, {"course_name": "结构力学I", "weekday": 1})
                jw_dlg._open_in_mystu()
                fake_plugin.show_panel.assert_called_with("mystu", mystu_course="结构力学I")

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


def test_mystu_large_tables_no_cell_widget_async_scan_and_actions(qapp):
    """回归测试：4 张表禁用 ResizeToContents 与逐行 setCellWidget，课件本地状态改为后台批量扫描。"""
    import time
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QHeaderView

    fake_plugin = MagicMock()
    fake_plugin.api = MagicMock()
    fake_plugin.api.logger = MagicMock()
    fake_plugin.get_current_account = lambda: {"name": "demo@stu.edu.cn", "pwd": "pwd"}
    fake_plugin.mystu_store = mystu_client.MystuSnapshotStore(base_dir=Path(tempfile.mkdtemp()) / "ms")
    fake_plugin.mystu_client = MagicMock()
    fake_plugin.mystu_client.resolve_web_url = lambda u: u

    captured_bg = []

    def _capture_bg(fn, name, cb=None, log_level=None):
        captured_bg.append((name, fn, cb))

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        dl_dir = Path(td) / "downloads"
        dl_dir.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(f'[mystu]\ndownload_dir = "{dl_dir.as_posix()}"\n', encoding="utf-8")

        # 预置一个已下载文件
        existing_file = dl_dir / "2026秋" / "课程1" / "第1周" / "第0章_课件资料_0.pdf"
        existing_file.parent.mkdir(parents=True, exist_ok=True)
        existing_file.write_bytes(b"pdf-content")

        with patch.object(mystu_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.mystu_module.run_bg", _capture_bg), \
             patch("stu_assistant_core.mystu_module.check_local_file_exists", side_effect=AssertionError("render must not call sync disk check")):
            page = mystu_module.MystuPageWidget(fake_plugin)
            page.resize(1120, 720)
            page.show()
            try:
                for tbl in (page.tblAssignments, page.tblGrades, page.tblFiles, page.tblPosts):
                    hh = tbl.horizontalHeader()
                    for col in range(tbl.columnCount()):
                        assert hh.sectionResizeMode(col) != QHeaderView.ResizeToContents

                # 1. 150 条作业渲染
                assigns = [
                    {
                        "key": f"a{i}",
                        "course_name": f"课程{(i % 6) + 1}",
                        "title": f"第{i}次作业",
                        "due_text": "2026年12月31日 23:59",
                        "due_iso": "2026-12-31T23:59",
                        "submission_status": "还未提交",
                        "grading_status": "未评分",
                        "grade": "",
                        "url": f"https://my.stu.edu.cn/a/{i}",
                    }
                    for i in range(150)
                ]
                t0 = time.perf_counter()
                page._apply_assignments_data({"term_key": "2026-1", "term_label": "2026秋", "assignments": assigns, "grades": [], "courses": []})
                qapp.processEvents()
                assert page.tblAssignments.rowCount() == 150
                assert page.tblAssignments.cellWidget(0, 5) is None

                # 2. 300 条课件渲染（不触发同步磁盘扫描，且后台扫描后原地刷新状态与操作）
                files = [
                    {
                        "filename": f"第{i}章_课件资料_{i}.pdf",
                        "course_name": f"课程{(i % 6) + 1}",
                        "source_label": "Moodle 资源",
                        "section": f"第{(i % 10) + 1}周",
                        "subpath": f"第{(i % 10) + 1}周",
                        "term_label": "2026秋",
                        "url": f"https://my.stu.edu.cn/f/{i}",
                    }
                    for i in range(300)
                ]
                page.switch_to_tab("files")
                page._apply_files_data({"term_key": "2026-1", "term_label": "2026秋", "files": files, "courses": []})
                qapp.processEvents()
                assert page.tblFiles.rowCount() == 300
                assert page.tblFiles.cellWidget(0, 5) is None
                # 触发后台本地文件扫描任务
                scan_jobs = [j for j in captured_bg if j[0] == "mystu_scan_local_files"]
                assert len(scan_jobs) == 1
                _nm, scan_fn, scan_cb = scan_jobs[0]
                page.tblFiles.item(1, 0).setCheckState(Qt.Checked)
                scan_cb(scan_fn())
                assert page.tblFiles.item(0, 4).text() == "已下载"
                assert page.tblFiles.item(0, 5).text() == "打开"
                assert page.tblFiles.item(1, 4).text() == "未下载"
                assert page.tblFiles.item(1, 5).text() == "下载"
                assert page.tblFiles.item(1, 0).checkState() == Qt.Checked  # 原地刷新保留勾选

                # 3. 200 条动态渲染
                posts = [
                    {
                        "id": str(i),
                        "create_time": "2026-10-01 12:00",
                        "course_name": f"课程{(i % 6) + 1}",
                        "author": "张老师",
                        "content_text": f"课程动态内容 {i}",
                        "files": [],
                        "comments_count": 0,
                        "web_url": f"https://my.stu.edu.cn/p/{i}",
                    }
                    for i in range(200)
                ]
                page.switch_to_tab("posts")
                page._apply_posts_data({"posts": posts, "page_no": 1, "total_page": 2})
                qapp.processEvents()
                assert page.tblPosts.rowCount() == 200
                assert page.tblPosts.cellWidget(0, 5) is None

                elapsed = time.perf_counter() - t0
                assert elapsed < 0.8, f"MYSTU 大表渲染耗时过长: {elapsed:.3f}s"

                # 验证第 5 列点击动作（作业详情、动态详情、打开/下载文件）
                with patch.object(page, "_open_assignment_detail") as m_adet, \
                     patch.object(page, "_open_post_detail") as m_pdet, \
                     patch("stu_assistant_core.mystu_module._open_local_path") as m_open, \
                     patch.object(page, "_download_single_file") as m_dl:
                    page._on_assignment_cell_clicked(0, 5)
                    m_adet.assert_called_once()
                    page._on_post_cell_clicked(0, 5)
                    m_pdet.assert_called_once()
                    page._on_file_cell_clicked(0, 5)
                    m_open.assert_called_once()
                    page._on_file_cell_clicked(1, 5)
                    m_dl.assert_called_once()
            finally:
                page.dispose()
                page.close()
                fake_plugin.mystu_store.flush(timeout=1.5)
                import shutil
                shutil.rmtree(fake_plugin.mystu_store.base_dir.parent, ignore_errors=True)

