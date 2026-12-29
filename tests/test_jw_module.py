"""教务系统模块（jw_client / jw_module）解析器、GPA、离线快照、.ics 导出、隐私轮询与离屏 UI 单元测试。"""

from __future__ import annotations

from datetime import datetime
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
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

from stu_assistant_core import jw_client, jw_module


def _load_assistant_mod():
    spec = importlib.util.spec_from_file_location(
        "test_jw_stu_assistant_mod",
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


def _make_resp(status_code: int = 200, html_text: str = "", url: str = "https://jw.stu.edu.cn/jsxsd/"):
    r = MagicMock()
    r.status_code = status_code
    r.url = url
    r.content = html_text.encode("utf-8")
    r.text = html_text
    r.headers = {"Content-Type": "text/html; charset=utf-8"}
    return r


# ── 周次 / 节次解析 ──

def test_week_and_section_expression_parsing():
    assert jw_client.parse_week_expr("3-6(周)[03-04节]") == [3, 4, 5, 6]
    assert jw_client.parse_week_expr("1-3,5,7-8(周)") == [1, 2, 3, 5, 7, 8]
    assert jw_client.parse_week_expr("16(周)[08-09-10节]") == [16]
    assert jw_client.parse_week_expr("1-6(单周)") == [1, 3, 5]
    assert jw_client.parse_week_expr("1-6(双周)") == [2, 4, 6]
    assert jw_client.parse_week_expr("3-5周") == [3, 4, 5]

    assert jw_client.parse_section_expr("[03-04节]") == [3, 4]
    assert jw_client.parse_section_expr("[08-09-10节]") == [8, 9, 10]
    assert jw_client.parse_section_expr("[01-05]节") == [1, 2, 3, 4, 5]
    assert jw_client.sections_to_time_range([3, 4]) == ("10:00", "11:40")
    assert jw_client.sections_to_time_range([11, 12, 13]) == ("19:20", "21:55")
    assert jw_client.sections_to_big_period([1, 2]) == 0
    assert jw_client.sections_to_big_period([8, 9, 10]) == 3
    # 纯周次不得误解析为节次
    assert jw_client.parse_section_expr("3-18(周)") == []
    assert jw_client.parse_section_expr("3-15,17-18(周)") == []
    assert jw_client.parse_section_expr("10(周)") == []


def test_parse_timetable_prefers_kbcontent_over_kbcontent1_and_strips_hidden_fonts():
    html = """
    <table id="timetable">
      <tr><th></th><th>星期一</th><th>星期二</th><th>星期三</th><th>星期四</th><th>星期五</th><th>星期六</th><th>星期日</th></tr>
      <tr><th>第一大节 (01,02小节)</th><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
      <tr><th>第二大节 (03,04,05小节)</th><td></td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
      <tr>
        <th>第三大节 (06,07小节)</th>
        <td>
          <div class="kbcontent1" style="display:none;">
            <font>装配式结构</font><font title="周次(节次)">3-18(周)</font><font title="教室">桑浦山-D座304</font>
          </div>
          <div class="kbcontent" style="display:none;">
            <font>装配式结构</font>
            <font title="教师">安示例</font>
            <font title="周次(节次)">3-18(周)[06-07节]</font>
            <font title="教学楼" name="jxlmc" style="display:none;">【D座】</font>
            <font title="教室">桑浦山-D座304</font>
            <font name="tzdbh" style="display:none;" title="通知单编号">通知单编号：20260001</font>
            <font name="wkxx" style="display:none;"></font>
            <font name="ktmcstr" style="display:none;" title="班级">班级：2026001</font>
            <font name="bzstr" style="display:none;" title="备注">备注：</font>
            <font name="xsks" style="display:none;">(讲课:32)</font>
          </div>
          <div class="kbcontent" style="display:none;"></div>
        </td>
        <td></td><td></td><td></td><td></td><td></td><td></td>
      </tr>
    </table>
    """
    parsed = jw_client.parse_timetable_page(html)
    assert len(parsed["courses"]) == 1
    c = parsed["courses"][0]
    assert c["course_name"] == "装配式结构"
    assert c["teacher"] == "安示例"
    assert c["big_period"] == 2
    assert c["sections"] == [6, 7]
    assert c["time_range"] == "14:00-15:40"
    assert c["class_group"] == "2026001"
    assert "通知单编号" not in c["extra"]
    assert "【D座】" not in c["extra"]


def test_webvpn_shim_js_sso_redirect_detected():
    shim_html = (
        '<script>(function(g){if(g.__stuWebvpnShim)return;g.__stuWebvpnShim=1;'
        'g.proxyLoc=function(x){return x;};})(typeof globalThis!=="undefined"?globalThis:self);</script>'
        "<script languge='javascript'>"
        "proxyLoc(window.location).href='https://sso.stu.edu.cn/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F'"
        "</script>"
    )
    resp = _make_resp(200, shim_html, url="https://jw.stu.edu.cn/")
    assert jw_client.JwClient._is_sso_page(resp, shim_html) is True
    assert jw_client.JwClient._extract_js_sso_redirect(shim_html) == (
        "https://sso.stu.edu.cn/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F"
    )


# ── 课表 / 实验课表 / 调停课 / 教学周历解析（全虚构样本） ──

def test_parse_timetable_lab_changes_and_calendar():
    tt_html = """
    <html><body>
      <form id="Form1">
        <select id="xnxq01id" name="xnxq01id">
          <option value="2026-2027-2">2027年春季学期</option>
          <option value="2026-2027-1" selected>2026年秋季学期</option>
        </select>
        <select id="kbjcmsid" name="kbjcmsid">
          <option value="C3481BBB0FE2475787AF8AD9244760C7" selected>默认节次模式</option>
        </select>
        <select id="zc" name="zc">
          <option value="">(全部)</option>
          <option value="1">第1周</option>
        </select>
      </form>
      <table id="timetable">
        <tr><th></th><th>星期一</th><th>星期二</th><th>星期三</th><th>星期四</th><th>星期五</th><th>星期六</th><th>星期日</th></tr>
        <tr>
          <th>第一大节 (01,02小节)</th>
          <td><div class="kbcontent">
            <font>高等数学A</font>
            <font title="教师">张示例</font>
            <font title="周次(节次)">1-16(周)[01-02节]</font>
            <font title="教室">示例楼-A101</font>
            <font name="wkxx">QQ群：100000 https://example.test/math</font>
          </div></td>
          <td></td><td></td><td></td><td></td><td></td><td></td>
        </tr>
        <tr>
          <th>第二大节 (03,04,05小节)</th>
          <td></td>
          <td><div class="kbcontent">
            <font>示例专业课</font><font title="教师">李示例</font><font title="周次(节次)">1-2(周)[03-04-05节]</font><font title="教室">示例楼-B202</font>---------------------<font>示例专业课</font><font title="教师">李示例</font><font title="周次(节次)">3(周)[03-04-05节]</font><font title="教室">示例实验室-C303</font>
          </div></td>
          <td></td><td></td><td></td><td></td><td></td>
        </tr>
        <tr><th>备注:</th><td colspan="7">综合实践课程 王示例 3-10周;</td></tr>
      </table>
      <table id="dataTables">
        <tr><th colspan="9"><b>无课表课程</b></th></tr>
        <tr><th>序号</th><th>上课班级</th><th>课程编号</th><th>课程名称</th><th>授课教师</th><th>排课人数</th><th>选课人数</th><th>课程性质</th><th>课程属性</th></tr>
        <tr><th>1</th><td>2026001</td><td>DEMO101</td><td>综合实践课程</td><td>王示例</td><td>50</td><td>50</td><td>公共必修课</td><td>必修</td></tr>
      </table>
    </body></html>
    """
    parsed = jw_client.parse_timetable_page(tt_html)
    assert parsed["term"] == "2026-2027-1"
    assert len(parsed["courses"]) == 3
    c0 = parsed["courses"][0]
    assert c0["course_name"] == "高等数学A"
    assert c0["teacher"] == "张示例"
    assert c0["weekday"] == 1
    assert c0["big_period"] == 0
    assert c0["time_range"] == "08:00-09:40"
    assert "QQ群" in c0["online_info"]
    assert parsed["courses"][1]["weeks"] == [1, 2]
    assert parsed["courses"][2]["weeks"] == [3]
    assert parsed["courses"][2]["room"] == "示例实验室-C303"
    assert parsed["remarks"] == ["综合实践课程 王示例 3-10周"]
    assert len(parsed["no_schedule_courses"]) == 1
    assert parsed["no_schedule_courses"][0]["course_code"] == "DEMO101"

    # 实验课表：空态
    assert jw_client.parse_lab_timetable_page('<table id="mainTable"><tbody><tr><td colspan="8">未查询到数据</td></tr></tbody></table>') == []

    # 实验课表：列表形态
    lab_html = """
    <table id="mainTable" class="layui-table">
      <tr><th>序号</th><th>课程名称</th><th>指导教师</th><th>星期</th><th>周次</th><th>节次</th><th>实验室</th></tr>
      <tr><td>1</td><td>电路实验</td><td>赵示例</td><td>星期三</td><td>2-4(周)</td><td>[06-07节]</td><td>实验楼-205</td></tr>
    </table>
    """
    labs = jw_client.parse_lab_timetable_page(lab_html)
    assert len(labs) == 1
    assert labs[0]["kind"] == "lab"
    assert labs[0]["weekday"] == 3
    assert labs[0]["weeks"] == [2, 3, 4]
    assert labs[0]["time_range"] == "14:00-15:40"

    # 调停课明细
    chg_html = """
    <table class="layui-table">
      <tr><th>序号</th><th>课程编号</th><th>课程名称</th><th>上课教师</th><th>上课班级</th><th>课程开课院系</th><th>调课类型</th><th>上课周次</th><th>调前时间</th><th>调前地点</th><th>调整周次</th><th>调后周次</th><th>调后时间</th><th>调后地点</th><th>调课方式</th><th>状态</th></tr>
      <tr><td>1</td><td>DEMO201</td><td>示例力学</td><td>周示例</td><td>班1</td><td>工学院</td><td>调课</td><td>5</td><td>周一 3-4节</td><td>A101</td><td>5</td><td>6</td><td>周二 6-7节</td><td>B202</td><td>补课</td><td>已通过</td></tr>
    </table>
    """
    changes = jw_client.parse_schedule_changes_page(chg_html)
    assert len(changes) == 1
    assert changes[0]["course_name"] == "示例力学"
    assert changes[0]["new_room"] == "B202"

    # 教学周历（td title 无“日”字）
    cal_html = """
    <select id="xnxq01id"><option value="2026-2027-1" selected>2026年秋季学期</option></select>
    <table id="kbtable">
      <tr><th></th><th>星期一</th><th>星期二</th><th>星期三</th><th>星期四</th><th>星期五</th><th>星期六</th><th>星期日</th><th>备注</th></tr>
      <tr>
        <td>1</td>
        <td title="2026年09月07"><b>07</b></td>
        <td title="2026年09月08"><b>08</b></td>
        <td title="2026年09月09"><b>09</b></td>
        <td title="2026年09月10"><b>10</b></td>
        <td title="2026年09月11"><b>11</b></td>
        <td title="2026年09月12"><b>09月12日</b></td>
        <td title="2026年09月13"><b>09月13日</b></td>
        <td><textarea disabled>开学第一周</textarea></td>
      </tr>
    </table>
    """
    cal = jw_client.parse_calendar_page(cal_html)
    assert cal["term"] == "2026-2027-1"
    assert cal["weeks"][0]["dates"][0] == "2026-09-07"
    assert cal["weeks"][0]["dates"][6] == "2026-09-13"
    assert cal["date_to_week"]["2026-09-09"] == {"week": 1, "weekday": 3}
    assert cal["weeks"][0]["note"] == "开学第一周"


# ── 成绩、等级考试与动态加权 GPA ──

def test_parse_grades_level_exams_and_gpa():
    grades_html = """
    <table id="dataList">
      <tr>
        <th>序号</th><th>开课学期</th><th>课程编号</th><th>课程名称</th><th> 成绩</th><th>成绩标识</th>
        <th>学分</th><th>总学时</th><th>绩点</th><th>补重学期</th><th>考核方式</th><th>考试性质</th>
        <th>课程属性</th><th>课程性质</th><th>通选课类别</th><th>分组名称</th>
      </tr>
      <tr><td>1</td><td>2026年秋季学期</td><td>DEMO101</td><td>示例课程甲</td><td> 90 </td><td></td><td>4</td><td>64</td><td>4.0</td><td></td><td>考试</td><td>正常考试</td><td>必修</td><td>专业必修课</td><td></td><td></td></tr>
      <tr><td>2</td><td>2026年秋季学期</td><td>DEMO102</td><td>示例课程乙</td><td> 80 </td><td></td><td>2</td><td>32</td><td>3.0</td><td></td><td>考试</td><td>正常考试</td><td>选修</td><td>专业选修课</td><td></td><td></td></tr>
      <tr><td>3</td><td>2026年秋季学期</td><td>DEMO103</td><td>示例通过制</td><td> 合格 </td><td></td><td>1</td><td>16</td><td></td><td></td><td>考查</td><td>正常考试</td><td>必修</td><td>公共必修课</td><td></td><td></td></tr>
      <tr><td>4</td><td>2026年秋季学期</td><td>DEMO104</td><td>示例未过课</td><td> 50 </td><td></td><td>2</td><td>32</td><td>0</td><td></td><td>考试</td><td>正常考试</td><td>必修</td><td>专业必修课</td><td></td><td></td></tr>
    </table>
    """
    rows = jw_client.parse_grades_list(grades_html)
    assert len(rows) == 4
    stats = jw_client.calculate_gpa_stats(rows)
    assert stats["course_count"] == 4
    assert stats["gpa_credits"] == pytest.approx(8.0)
    # (4*4.0 + 2*3.0 + 2*0.0) / 8.0 = 22/8 = 2.75
    assert stats["weighted_gpa"] == pytest.approx(2.75)
    assert stats["skipped_gpa_count"] == 1
    assert stats["earned_credits"] == pytest.approx(7.0)
    assert stats["total_credits"] == pytest.approx(9.0)
    # (4*90 + 2*80 + 2*50) / 8.0 = 620/8 = 77.5
    assert stats["weighted_score"] == pytest.approx(77.5)

    # 仅筛选选修课动态重算
    sel_stats = jw_client.calculate_gpa_stats([r for r in rows if r["course_attr"] == "选修"])
    assert sel_stats["weighted_gpa"] == pytest.approx(3.0)
    assert sel_stats["weighted_score"] == pytest.approx(80.0)

    level_html = """
    <table id="dataList">
      <tr><th rowspan="2">序号</th><th rowspan="2">考级课程(等级)</th><th colspan="4">分数类成绩</th><th colspan="3">等级类成绩</th><th rowspan="2">考级开始时间</th><th rowspan="2">考级结束时间</th></tr>
      <tr><th>笔试</th><th>机试</th><th>总成绩</th><th>非百分制成绩</th><th>笔试</th><th>机试</th><th>总成绩</th></tr>
      <tr><td>1</td><td>英语四级（示例）</td><td>0</td><td>0</td><td>520</td><td></td><td></td><td></td><td></td><td>2025-12-13</td><td>2025-12-13</td></tr>
    </table>
    """
    levels = jw_client.parse_level_exams_list(level_html)
    assert len(levels) == 1
    assert levels[0]["score_total"] == "520"
    assert levels[0]["start_date"] == "2025-12-13"


# ── 考试安排、培养方案进度（topyfajd + audit 兜底）与执行计划 ──

def test_parse_exams_progress_and_plan():
    exam_html = """
    <table id="dataList">
      <tr><th>序号</th><th>校区</th><th>考试校区</th><th>考试场次</th><th>课程编号</th><th>课程名称</th><th>授课教师</th><th>考试时间</th><th>考场</th><th>座位号</th><th>准考证号</th><th>备注</th><th>操作</th></tr>
      <tr><td>1</td><td>示例校区</td><td>示例校区</td><td>场次01</td><td>DEMO201</td><td>示例力学</td><td>周示例</td><td>2027-01-13 19:00~21:30</td><td><a href="javascript:openWindow('/x',800,750)">示例楼-E203</a></td><td>12</td><td>T0001</td><td>闭卷</td><td><a>备注</a></td></tr>
    </table>
    """
    exams = jw_client.parse_exams_list(exam_html, in_class=False)
    assert len(exams) == 1
    assert exams[0]["room"] == "示例楼-E203"
    assert exams[0]["start_iso"] == "2027-01-13T19:00:00"
    assert exams[0]["end_iso"] == "2027-01-13T21:30:00"

    stk_html = """
    <table id="dataList">
      <tr><th>学年学期</th><th>课程编号</th><th>课程名称</th><th>考试周次</th><th>考试星期</th><th>考试节次</th><th>监考教师</th><th>考试教室</th><th>考试时间</th><th>考试类型</th><th>备注</th></tr>
      <tr><td>2026-2027-1</td><td>DEMO202</td><td>示例随堂课</td><td>15</td><td>星期五</td><td>06-07</td><td>吴示例</td><td>A102</td><td>2026-12-26 14:00~15:40</td><td>提前期末考试</td><td></td></tr>
    </table>
    """
    stk = jw_client.parse_exams_list(stk_html, in_class=True)
    assert len(stk) == 1
    assert stk[0]["in_class"] is True
    assert stk[0]["exam_type"] == "提前期末考试"

    topyfajd_html = """
    <html><body>
      <p><span>方案要求总学分:160    已获得成绩总学分:80</span></p>
      <table id="mxh">
        <tr><th>课程体系</th><th>要求学分</th><th>已修课程学分</th><th>正在修读课程学分</th><th>未修读课程学分</th></tr>
        <tr>
          <td><img onclick="changeDisplay(this,'tdidxkz_0')"/> 专业基础课程 该类型已完成</td>
          <td>40</td><td>40</td><td>0</td><td>0</td>
        </tr>
        <tr><td colspan="5" id="tdidxkz_0">
          <table id="mxh1">
            <tr><th>课程组名</th><th>要求学分</th><th>已修课程学分</th><th>要求门数</th><th>已修课程门数</th></tr>
            <tr><td><img onclick="changeDisplay(this,'tdid_00')"/> 核心课组</td><td>40</td><td>40</td><td>10</td><td>10</td></tr>
          </table>
          <div id="tdid_00">
            <table id="mxh1">
              <tr><th>课程号</th><th>课程名称</th><th>课程性质</th><th>课程属性</th><th>学分</th><th>开课学期</th><th>完成情况</th></tr>
              <tr><td>DEMO101</td><td>示例核心课</td><td>专业基础课</td><td>必修</td><td>4</td><td>1</td><td>已完成</td></tr>
            </table>
          </div>
        </td></tr>
        <tr><td>合计</td><td id="hjyqxf">160</td><td id="hjyxxf">80</td><td id="hjzxxf">18</td><td id="hjwxxf">62</td></tr>
      </table>
      <table id="mxh2">
        <tr><th>通识课类别</th><th>要求学分</th><th>已修课程学分</th><th>正在修读课程学分</th><th>未修读课程学分</th></tr>
        <tr><td><img onclick="changeDisplay(this,'tdid1_0')"/> 人文社科</td><td>6</td><td>2</td><td>0</td><td>4</td></tr>
        <tr><td>合计</td><td id="hjyyxfts">6</td><td id="hjyyxf1ts">2</td><td id="hjzxdxfts">0</td><td id="hjwxxfts">4</td></tr>
      </table>
      <div id="tdid1_0"><table id="mxh3">
        <tr><th>课程号</th><th>课程名称</th><th>课程性质</th><th>学分</th><th>完成情况</th></tr>
        <tr><td>GEN101</td><td>示例通识课</td><td>公选</td><td>2</td><td>已完成</td></tr>
      </table></div>
      <table id="mxh2">
        <tr><th>院外课程</th><th>要求学分</th><th>已修课程学分</th><th>正在修读课程学分</th><th>未修读课程学分</th></tr>
        <tr><td>院外</td><td>4</td><td>2</td><td>0</td><td>2</td></tr>
      </table>
      <div id="ywkc"><table>
        <tr><th>课程号</th><th>课程名称</th><th>课程性质</th><th>学分</th><th>完成情况</th></tr>
        <tr><td>OUT101</td><td>示例院外课</td><td>任选</td><td>2</td><td>已完成</td></tr>
      </table></div>
    </body></html>
    """
    pg = jw_client.parse_progress_topyfajd(topyfajd_html)
    assert pg["source"] == "topyfajd"
    assert pg["required_total"] == pytest.approx(160.0)
    assert pg["earned_total"] == pytest.approx(80.0)
    assert pg["in_progress_total"] == pytest.approx(18.0)
    assert len(pg["categories"]) == 1
    assert pg["categories"][0]["name"] == "专业基础课程"
    assert pg["categories"][0]["status"] == "已完成"
    assert pg["categories"][0]["courses"][0]["code"] == "DEMO101"
    assert pg["general_edu"][0]["courses"][0]["code"] == "GEN101"
    assert pg["outside_college"]["courses"][0]["code"] == "OUT101"

    audit_html = """
    <table><tr><td><h2>2024 示例专业 修读情况审核报告</h2></td></tr></table>
    <table class="layui-table">
      <tr><th>课程体系(属性)</th><th>要求学分</th><th>已修学分</th><th>正修读学分</th><th>还需学分</th></tr>
      <tr><td>专业必修</td><td>50</td><td>30</td><td>10</td><td>10</td></tr>
    </table>
    <table class="layui-table">
      <tr><td colspan="10"><b>专业必修</b></td></tr>
      <tr><td>1</td><td>DEMO101</td><td>示例审核课</td><td>3</td><td>必修</td><td>专业必修课</td><td>未修读</td><td></td><td></td><td>是</td></tr>
    </table>
    """
    aud = jw_client.parse_progress_audit(audit_html)
    assert aud["source"] == "audit"
    assert aud["required_total"] == pytest.approx(50.0)
    assert aud["categories"][0]["courses"][0]["status"] == "未修读"

    plan_html = """
    <table id="dataList">
      <tr><th>序号</th><th>开课学期</th><th>课程编号</th><th>课程名称</th><th>开课单位</th><th>学分</th><th>总学时</th><th>考核方式</th><th>课程性质</th><th>课程属性</th><th>是否考试</th></tr>
      <tr><td>1</td><td>2026-2027-1</td><td>DEMO101</td><td>示例计划课</td><td>工学院</td><td>3</td><td>48</td><td>考试</td><td>专业必修课</td><td>必修</td><td>是</td></tr>
    </table>
    """
    plan = jw_client.parse_training_plan(plan_html)
    assert len(plan) == 1
    assert plan[0]["dept"] == "工学院"


# ── 离线快照存储、.ics 导出、摘要引擎与隐私轮询 ──

def test_snapshot_store_ics_export_and_summary():
    with tempfile.TemporaryDirectory() as td:
        store = jw_client.JwSnapshotStore(base_dir=Path(td))
        assert store.save("24accA", "timetable_current", {"term": "2026-2027-1", "courses": []}) is True
        assert store.save("24accB", "timetable_current", {"term": "2025-2026-2", "courses": []}) is True
        assert store.load("24accA", "timetable_current")["term"] == "2026-2027-1"
        assert store.load("24accB", "timetable_current")["term"] == "2025-2026-2"

        # 损坏 JSON 容错
        bad_file = store._file_path("24accA", "grades")
        bad_file.write_text("{broken", encoding="utf-8")
        assert store.load("24accA", "grades") is None

        removed = store.clear_account("24accA")
        assert removed >= 1
        assert store.load("24accA", "timetable_current") is None
        assert store.load("24accB", "timetable_current") is not None

    cal = {
        "term": "2026-2027-1",
        "weeks": [{"week": 1, "dates": ["2026-09-07", "2026-09-08", "2026-09-09", "2026-09-10", "2026-09-11", "2026-09-12", "2026-09-13"], "note": ""}],
        "date_to_week": {"2026-09-07": {"week": 1, "weekday": 1}},
    }
    tt = {
        "term": "2026-2027-1",
        "courses": [{
            "kind": "theory",
            "course_name": "示例课程,一",
            "teacher": "张示例",
            "room": "A101",
            "weekday": 1,
            "big_period": 2,
            "weeks": [1],
            "sections": [6, 7],
            "section_label": "06-07节",
            "start_time": "14:00",
            "end_time": "15:40",
        }],
        "lab_courses": [],
    }
    exams = [{
        "course_code": "DEMO201",
        "course_name": "示例力学",
        "start_iso": "2026-09-10T19:00:00",
        "end_iso": "2026-09-10T21:30:00",
        "exam_time": "2026-09-10 19:00~21:30",
        "room": "E203",
        "seat": "12",
    }]

    tt_ics = jw_client.export_timetable_ics(tt, cal, term_label="2026-2027-1")
    assert "\r\n" in tt_ics
    assert "DTSTART;TZID=Asia/Shanghai:20260907T140000" in tt_ics
    assert "DTEND;TZID=Asia/Shanghai:20260907T154000" in tt_ics
    assert "SUMMARY:示例课程\\,一" in tt_ics

    ex_ics = jw_client.export_exams_ics(exams, term_label="2026-2027-1")
    assert "TRIGGER:-PT60M" in ex_ics
    assert "DTSTART;TZID=Asia/Shanghai:20260910T190000" in ex_ics

    summary = jw_client.build_jw_summary(tt, cal, {"exams": exams}, now=datetime(2026, 9, 7, 10, 0, 0))
    assert summary["current_week"] == 1
    assert summary["next_class"]["course_name"] == "示例课程,一"
    assert summary["days_to_exam"] == 3
    assert "第1周" in summary["tooltip_lines"][0]
    assert "3天后" in summary["tooltip_lines"][1]
    assert "3天后考" in summary["menu_hint"]


def test_privacy_safe_grade_poll_and_account_isolation():
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 30\n", encoding="utf-8")

        rows_v1 = [
            {"key": "2026-1|DEMO101|示例甲|正常考试|", "course_name": "示例甲", "score": "95", "gpa": "4.5"},
        ]
        rows_v2 = rows_v1 + [
            {"key": "2026-1|DEMO102|秘密高分课程|正常考试|", "course_name": "秘密高分课程", "score": "98", "gpa": "4.8"},
        ]

        # 首次建立基线，不触发通知
        inited, fresh = jw_client.diff_new_grades("24acc1", rows_v1, cfg_path=cfg_path)
        assert inited is False and fresh == []

        # 第二次新增课程，仅检出新课程
        inited2, fresh2 = jw_client.diff_new_grades("24acc1", rows_v2, cfg_path=cfg_path)
        assert inited2 is True and len(fresh2) == 1
        assert fresh2[0]["course_name"] == "秘密高分课程"

        # 切换到另一账号时必须重新静默建立基线
        inited_other, fresh_other = jw_client.diff_new_grades("24acc2", rows_v2, cfg_path=cfg_path)
        assert inited_other is False and fresh_other == []

        # 通过 Plugin._show_jw_grade_notify 验证桌面通知与日志绝不包含具体分数或绩点
        plg = assistant_mod.Plugin()
        plg.api = MagicMock()
        plg.sdk = MagicMock()
        plg.notifier = MagicMock()
        with patch.object(jw_client, "PLUGIN_CFG", cfg_path):
            plg._show_jw_grade_notify(fresh2)
            assert plg.notifier.notify.call_count == 1
            title, body = plg.notifier.notify.call_args.args[:2]
            assert "秘密高分课程" in body
            assert "98" not in title and "98" not in body
            assert "4.8" not in title and "4.8" not in body
            logs = jw_client._load_notify_log(cfg_path=cfg_path)
            assert len(logs) == 1
            assert "98" not in logs[0]["title"] and "98" not in logs[0]["sub"]


# ── JwClient CAS 登录、重登与进度兜底 ──

def test_jw_client_cas_login_and_progress_fallback():
    cli = jw_client.JwClient(api=None)
    sso_html = (
        '<form id="fm1" action="/login?service=http://jw.stu.edu.cn/" method="post">'
        '<input type="hidden" name="lt" value="LT-1"/>'
        '<input type="hidden" name="execution" value="e1s1"/>'
        '<input type="hidden" name="_eventId" value="submit"/>'
        '</form>'
    )
    audit_index_html = '<form id="Form1"><input name="zyfx" value=""/><input name="ndzydm" value="2024"/></form>'
    audit_list_html = (
        '<table><tr><td><h2>审核报告</h2></td></tr></table>'
        '<table class="layui-table"><tr><th>课程体系</th><th>要求</th><th>已修</th><th>正修</th><th>还需</th></tr>'
        '<tr><td>通识</td><td>10</td><td>6</td><td>2</td><td>2</td></tr></table>'
        '<table class="layui-table"><tr><td colspan="10"><b>通识</b></td></tr>'
        '<tr><td>1</td><td>G1</td><td>示例课</td><td>2</td><td>公选</td><td>公选</td><td>已完成</td><td>88</td><td></td><td>否</td></tr></table>'
    )
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url))
        if url == f"{jw_client.JW_BASE_URL}/":
            return _make_resp(200, sso_html, url="https://sso.stu.edu.cn/login?service=http://jw.stu.edu.cn/")
        if method == "POST" and "sso.stu.edu.cn" in url:
            assert kwargs["data"]["username"] == "24demo"
            return _make_resp(200, "<html><title>教务系统</title></html>", url=jw_client.JW_HOME_URL)
        if url == jw_client.JW_PROGRESS_URL:
            # 模拟 topyfajd 超时/空页，触发 audit 自动兜底
            return _make_resp(500, "timeout", url=url)
        if url == jw_client.JW_AUDIT_INDEX_URL:
            return _make_resp(200, audit_index_html, url=url)
        if url == jw_client.JW_AUDIT_LIST_URL:
            return _make_resp(200, audit_list_html, url=url)
        if url == jw_client.JW_PLAN_URL:
            return _make_resp(200, '<table id="dataList"><tr><th>序号</th></tr></table>', url=url)
        raise AssertionError(f"unexpected {method} {url}")

    cli.session.request = fake_request
    pg = cli.fetch_progress_bundle("24demo@stu.edu.cn", "pwd")
    assert pg["source"] == "audit"
    assert pg["required_total"] == pytest.approx(10.0)
    assert any(u == jw_client.JW_AUDIT_LIST_URL for _m, u in calls)
    cli.close()


# ── JwPageWidget & CourseDetailDialog 离屏 Qt 测试 ──

def test_jw_page_widget_tabs_privacy_cache_and_theme(qapp):
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")

        # 预置本地离线快照，验证打开秒显且无需网络
        store.save("24demo", "timetable_current", {
            "term": "2026-2027-1",
            "terms": [("2026-2027-1", "2026年秋季学期")],
            "current_week": 1,
            "courses": [{
                "kind": "theory",
                "course_name": "示例高等数学",
                "teacher": "张示例",
                "room": "A101",
                "weekday": 1,
                "big_period": 0,
                "weeks": [1, 2],
                "sections": [1, 2],
                "section_label": "01-02节",
                "start_time": "08:00",
                "end_time": "09:40",
                "time_range": "08:00-09:40",
                "week_sec_raw": "1-2(周)[01-02节]",
                "online_info": "QQ群 123456 https://example.test/q",
                "qr_url": "",
            }, {
                "kind": "theory",
                "course_name": "示例重叠课",
                "teacher": "赵示例",
                "room": "A102",
                "weekday": 1,
                "big_period": 0,
                "weeks": [3],
                "sections": [1, 2],
                "section_label": "01-02节",
                "start_time": "08:00",
                "end_time": "09:40",
                "time_range": "08:00-09:40",
                "week_sec_raw": "3(周)[01-02节]",
                "online_info": "",
                "qr_url": "",
            }, {
                "kind": "theory",
                "course_name": "示例三节大课",
                "teacher": "孙示例",
                "room": "E208",
                "weekday": 3,
                "big_period": 3,
                "weeks": [1],
                "sections": [8, 9, 10],
                "section_label": "08-09-10节",
                "start_time": "16:00",
                "end_time": "18:35",
                "time_range": "16:00-18:35",
                "week_sec_raw": "1(周)[08-09-10节]",
                "online_info": "",
                "qr_url": "",
            }],
            "lab_courses": [{
                "kind": "lab",
                "course_name": "示例实验课",
                "teacher": "李示例",
                "room": "实验楼201",
                "weekday": 2,
                "big_period": 2,
                "weeks": [1],
                "sections": [6, 7],
                "section_label": "06-07节",
                "start_time": "14:00",
                "end_time": "15:40",
                "time_range": "14:00-15:40",
                "week_sec_raw": "1(周)[06-07节]",
                "online_info": "",
                "qr_url": "",
            }],
            "remarks": ["备注示例"],
            "no_schedule_courses": [],
            "changes": [],
            "calendar": {
                "term": "2026-2027-1",
                "weeks": [{"week": 1, "dates": ["2026-09-07", "2026-09-08", "2026-09-09", "2026-09-10", "2026-09-11", "2026-09-12", "2026-09-13"], "note": ""}],
                "date_to_week": {"2026-09-07": {"week": 1, "weekday": 1}},
            },
        })
        store.save("24demo", "grades", {
            "grades": [
                {"key": "1", "term": "2026年秋季学期", "course_code": "D1", "course_name": "课程甲", "score": "92", "score_num": 92.0, "credit": "4", "credit_val": 4.0, "gpa": "4.2", "gpa_val": 4.2, "exam_nature": "正常考试", "course_attr": "必修", "course_nature": "专业必修课"},
                {"key": "2", "term": "2026年秋季学期", "course_code": "D2", "course_name": "课程乙", "score": "55", "score_num": 55.0, "credit": "2", "credit_val": 2.0, "gpa": "0", "gpa_val": 0.0, "exam_nature": "正常考试", "course_attr": "选修", "course_nature": "专业选修课"},
            ],
            "level_exams": [
                {"name": "英语四级", "score_written": "0", "score_lab": "0", "score_total": "515", "grade_total": "", "start_date": "2025-12-13"}
            ],
        })
        store.save("24demo", "exams_current", {
            "term": "2026-2027-1",
            "terms": [("2026-2027-1", "2026年秋季学期")],
            "exams": [{
                "course_name": "示例期末考",
                "exam_time": "2027-01-13 19:00~21:30",
                "start_iso": "2027-01-13T19:00:00",
                "end_iso": "2027-01-13T21:30:00",
                "room": "E203",
                "seat": "18",
                "campus": "示例校区",
                "session": "场次01",
                "teacher": "周示例",
                "ticket": "T123",
                "note": "",
            }],
            "in_class_exams": [],
        })
        store.save("24demo", "progress", {
            "source": "topyfajd",
            "title": "培养方案学业进度",
            "required_total": 160.0,
            "earned_total": 80.0,
            "in_progress_total": 16.0,
            "remaining_total": 64.0,
            "categories": [{
                "name": "专业基础课",
                "status": "已完成",
                "required": 40.0,
                "earned": 40.0,
                "in_progress": 0.0,
                "remaining": 0.0,
                "groups": [],
                "courses": [{"code": "D1", "name": "课程甲", "credit": 4.0, "nature": "专业基础课", "attr": "必修", "term": "1", "status": "已完成"}],
            }],
            "general_edu": [],
            "general_totals": {},
            "outside_college": {"required": 0, "earned": 0, "in_progress": 0, "remaining": 0, "courses": []},
            "plan": [{"term": "2026-2027-1", "code": "D1", "name": "课程甲", "dept": "工学院", "credit": "4", "hours": "64", "assess": "考试", "nature": "专业基础课", "attr": "必修"}],
        })

        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}

        prev_theme = qconfig.themeMode.value
        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None):
            page = jw_module.JwPageWidget(fake_plugin)
            page.resize(1020, 680)
            try:
                page.on_activated()
                assert page._tt_loaded is True
                assert len(page._course_cards) == 3

                # 验证 13 个小节时间轴表头（含 08:00 与 21:55）
                left_headers = [
                    page._tt_grid.itemAtPosition(r, 0).widget().text()
                    for r in range(1, 14)
                ]
                assert len(left_headers) == 13
                assert "08:00" in left_headers[0]
                assert "21:55" in left_headers[12]

                # 验证各课程精准跨行位置
                pos_by_name = {}
                for card in page._course_cards:
                    idx = page._tt_grid.indexOf(card)
                    pos_by_name[card.course["course_name"]] = page._tt_grid.getItemPosition(idx)
                assert pos_by_name["示例高等数学"] == (1, 1, 2, 1)
                assert pos_by_name["示例实验课"] == (6, 2, 2, 1)
                assert pos_by_name["示例三节大课"] == (8, 3, 3, 1)

                # 切换「全部周次」时，周一 01-02 节两门重叠课合并为单个跨行容器且全部卡片仍注册
                idx_all = next(i for i in range(page.cmbTtWeek.count()) if page.cmbTtWeek.itemData(i) == 0)
                page.cmbTtWeek.setCurrentIndex(idx_all)
                qapp.processEvents()
                assert len(page._course_cards) == 4
                box_item = page._tt_grid.itemAtPosition(1, 1)
                assert box_item is not None
                assert page._tt_grid.getItemPosition(page._tt_grid.indexOf(box_item.widget())) == (1, 1, 2, 1)
                assert len(box_item.widget().findChildren(jw_module._CourseCard)) == 2

                # 切回第 1 周
                idx_w1 = next(i for i in range(page.cmbTtWeek.count()) if page.cmbTtWeek.itemData(i) == 1)
                page.cmbTtWeek.setCurrentIndex(idx_w1)
                qapp.processEvents()
                assert len(page._course_cards) == 3

                # 课程详情弹窗
                dlg = jw_module.CourseDetailDialog(fake_plugin, page._tt_data["courses"][0], parent=page)
                assert dlg.windowTitle() == "示例高等数学"
                dlg.close()

                # 成绩页 + 动态 GPA + 隐私隐藏开关
                page.switch_to_tab("grades")
                assert page.tableGrades.rowCount() == 2
                assert page.lblGpaVal.text() == "2.800"  # (4*4.2 + 2*0)/6 = 2.8
                page.btnPrivacy.setChecked(True)
                page._toggle_privacy()
                assert page.lblGpaVal.text() == "••••"
                assert page.tableGrades.item(0, 3).text() == "••••"
                page.btnPrivacy.setChecked(False)
                page._toggle_privacy()
                assert page.lblGpaVal.text() == "2.800"

                # 考试页
                page.switch_to_tab("exams")
                assert page.tableExams.rowCount() == 1

                # 学业进度页
                page.switch_to_tab("progress")
                assert page.tableProgCats.rowCount() == 1
                assert page.progTotalBar.value() == 50
                page._set_progress_mode("plan")
                assert page.tablePlan.rowCount() == 1

                # 明暗主题渲染
                for th in (Theme.DARK, Theme.LIGHT):
                    setTheme(th)
                    qapp.processEvents()
                    page.refresh_theme()
                    img = QImage(page.size(), QImage.Format_ARGB32)
                    page.render(img)
                    assert not img.isNull()

                # 切换账号清空 UI 状态
                page.on_account_changed(is_active=False, defer_load=False)
                assert page._tt_loaded is False
                assert page.tableGrades.rowCount() == 0
                assert page.tableExams.rowCount() == 0
                assert page.tableProgCats.rowCount() == 0
            finally:
                page.dispose()
                page.close()
                setTheme(prev_theme)
                qapp.processEvents()


def test_jw_client_js_sso_redirect_and_relogin():
    """精确复现强智返回的 127 字节 JS 跳转页（含 languge 拼写），验证首次登录与会话过期重登。"""
    js_redirect_html = (
        "<script languge='javascript'>"
        "window.location.href='https://sso.stu.edu.cn/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F'"
        "</script>"
    )
    assert len(js_redirect_html) == 127
    sso_form_html = (
        '<form id="fm1" action="/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F" method="post">'
        '<input type="hidden" name="lt" value="LT-JS"/>'
        '<input type="hidden" name="execution" value="e1s1"/>'
        '<input type="hidden" name="_eventId" value="submit"/>'
        '</form>'
    )
    grades_ok_html = (
        '<table id="dataList">'
        '<tr><th>序号</th><th>开课学期</th><th>课程编号</th><th>课程名称</th><th>成绩</th>'
        '<th>成绩标识</th><th>学分</th><th>总学时</th><th>绩点</th><th>补重学期</th>'
        '<th>考核方式</th><th>考试性质</th><th>课程属性</th><th>课程性质</th><th>通选课类别</th><th>分组名称</th></tr>'
        '<tr><td>1</td><td>2026年秋季学期</td><td>DEMO1</td><td>示例课程</td><td>90</td><td></td>'
        '<td>3</td><td>48</td><td>4.0</td><td></td><td>考试</td><td>正常考试</td><td>必修</td><td>专业必修课</td><td></td><td></td></tr>'
        '</table>'
    )

    cli = jw_client.JwClient(api=None)
    state = {"authed": False, "expire_once": True, "cas_posts": 0}

    def fake_request(method, url, **kwargs):
        if url == f"{jw_client.JW_BASE_URL}/":
            return _make_resp(200, js_redirect_html, url=url)
        if method == "GET" and url.startswith("https://sso.stu.edu.cn/login"):
            return _make_resp(200, sso_form_html, url=url)
        if method == "POST" and url.startswith("https://sso.stu.edu.cn/login"):
            state["cas_posts"] += 1
            state["authed"] = True
            return _make_resp(200, "<html><title>教务管理系统</title></html>", url=jw_client.JW_HOME_URL)
        if not state["authed"]:
            return _make_resp(200, js_redirect_html, url=url)
        if url == jw_client.JW_GRADES_QUERY_URL:
            if state["expire_once"]:
                state["expire_once"] = False
                state["authed"] = False
                return _make_resp(200, js_redirect_html, url=url)
            return _make_resp(200, '<form><select id="kksj"></select></form>', url=url)
        if url == jw_client.JW_GRADES_LIST_URL:
            return _make_resp(200, grades_ok_html, url=url)
        if url == jw_client.JW_LEVEL_EXAMS_URL:
            return _make_resp(200, '<table id="dataList"></table>', url=url)
        raise AssertionError(f"unexpected {method} {url}")

    cli.session.request = fake_request
    try:
        res = cli.fetch_grades_bundle("24demo@stu.edu.cn", "pwd")
        assert len(res["grades"]) == 1
        assert state["cas_posts"] == 2
    finally:
        cli.close()


def test_jw_page_widget_ignores_empty_snapshot_cache(qapp):
    """损坏或空快照（term='' 且 courses=[]）不应被当作有效离线缓存跳过请求。"""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        store.save("24demo", "timetable_current", {"term": "", "courses": []})
        store.save("24demo", "grades", {"grades": [], "level_exams": []})
        store.save("24demo", "exams_current", {"term": "", "exams": [], "in_class_exams": []})
        store.save("24demo", "progress", {"categories": [], "plan": []})

        bg_names = []
        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", lambda _fn, name, _cb=None, **kw: bg_names.append(name)):
            page = jw_module.JwPageWidget(fake_plugin)
            try:
                page.on_activated()
                page.switch_to_tab("grades")
                page.switch_to_tab("exams")
                page.switch_to_tab("progress")
                assert bg_names == ["jw_timetable", "jw_grades", "jw_exams", "jw_progress"]
            finally:
                page.dispose()
                page.close()


def test_group_day_section_clusters_merges_overlaps_and_fallbacks():
    courses = [
        {"course_name": "A", "sections": [3, 4], "big_period": 1},
        {"course_name": "B", "sections": [4, 5], "big_period": 1},
        {"course_name": "C", "sections": [], "big_period": 2},  # fallback -> 6, 7
        {"course_name": "D", "sections": [11, 14], "big_period": 4},  # clamp 14 -> 13
    ]
    clusters = jw_module._group_day_section_clusters(courses)
    assert len(clusters) == 3
    assert clusters[0][0] == 3 and clusters[0][1] == 5 and [c["course_name"] for c in clusters[0][2]] == ["A", "B"]
    assert clusters[1][0] == 6 and clusters[1][1] == 7 and [c["course_name"] for c in clusters[1][2]] == ["C"]
    assert clusters[2][0] == 11 and clusters[2][1] == 13 and [c["course_name"] for c in clusters[2][2]] == ["D"]


# ── 课程信息库（kcxx_list.jsp）、已选课程、多源合并与详情/大纲 ──

def test_parse_selected_courses_and_catalog_and_detail_and_syllabi():
    sel_html = """
    <table class="layui-table">
      <tr><th>序号</th><th>课程名称</th><th>课程编号</th><th>上课教师</th><th>总学时</th><th>学分</th><th>课程属性</th><th>课程性质</th><th>分组名称</th></tr>
      <tr><td>1</td><td>思想政治理论课综合实践（下）(新时代专题)</td><td>SOC1163B</td><td>孟示例</td><td>40</td><td>1</td><td>必修</td><td>公共必修课</td><td></td></tr>
      <tr><td>2</td><td>结构力学I</td><td>CIV2014A</td><td>刘示例</td><td>64</td><td>4</td><td>必修</td><td>专业必修课</td><td></td></tr>
    </table>
    """
    selected = jw_client.parse_selected_courses_list(sel_html)
    assert len(selected) == 2
    assert selected[0]["course_code"] == "SOC1163B"
    assert selected[1]["credit_val"] == pytest.approx(4.0)

    cat_html = """
    <html><body>
      <form id="Form1">
        <table class="layui-table" width="100%">
          <tr>
            <th>序号</th><th>课程编号</th><th>课程简称</th><th>课程英文名称</th><th>课程负责人</th>
            <th>课程属性</th><th>课程层次</th><th>课程分类</th><th>课程名称</th><th>开课单位</th>
            <th>课程类别</th><th>通选课类别</th><th>课程性质</th><th>考核方式</th><th>是否为网络课</th>
            <th>学分</th><th>学时单位</th><th>总学时</th><th>讲课学时</th><th>实践学时</th>
            <th>讲座学时</th><th>实验学时</th><th>版本号</th><th>状态</th><th>操作</th>
          </tr>
          <tr>
            <td>1</td><td>CIV2014A</td><td>结力I</td><td>Structural Mechanics I</td><td>刘示例</td>
            <td>必修</td><td>本科</td><td>理论课</td><td>结构力学I</td><td>土木系</td>
            <td>理论课（含实践）</td><td></td><td>专业必修课</td><td>考试</td><td>否</td>
            <td>4</td><td>学时</td><td>64</td><td>60(0)</td><td>4(0)</td>
            <td></td><td></td><td>V1</td><td>启用</td>
            <td><a onclick="kcview('ID-3291')">查看</a> <a onclick="ckjxdg('ID-3291')">教学大纲</a></td>
          </tr>
          <tr>
            <td>2</td><td>OLC0001A</td><td></td><td>Online Course</td><td></td>
            <td>选修</td><td></td><td></td><td>通识网络示例</td><td>教务处</td>
            <td>理论课（不含实践）</td><td>文化与价值选修课</td><td>公共选修课</td><td></td><td>是</td>
            <td>2</td><td>学时</td><td>32</td><td>32(0)</td><td></td>
            <td></td><td></td><td></td><td>启用</td>
            <td><a onclick="kcview('ID-9001')">查看</a></td>
          </tr>
        </table>
        <input type="hidden" name="pageIndex" id="pageIndex" value="2"/>
        <script type="text/javascript">
          $(".paginationDom").createPage({ pageNum: 538, current: 2, total:5912, each:11 });
        </script>
      </form>
    </body></html>
    """
    parsed = jw_client.parse_course_catalog_page(cat_html)
    assert parsed["page_index"] == 2
    assert parsed["total_pages"] == 538
    assert parsed["total_count"] == 5912
    assert parsed["page_size"] == 11
    assert len(parsed["items"]) == 2
    it0 = parsed["items"][0]
    assert it0["code"] == "CIV2014A"
    assert it0["jx02id"] == "ID-3291"
    assert it0["assess"] == "考试"
    assert it0["is_online"] == "否"
    assert it0["lecture_hours"] == "60(0)"
    assert parsed["items"][1]["is_online"] == "是"
    assert parsed["items"][1]["general_cat"] == "文化与价值选修课"

    detail_html = """
    <table>
      <tr>
        <td>课程编号 * <input type="text" name="jx02.kch" value="CIV2014A"/></td>
        <td>课程名称 * <input type="text" name="jx02.kcmc" value="结构力学I"/></td>
        <td>课程英文名称 <input type="text" name="jx02.kcywmc" value="Structural Mechanics I"/></td>
      </tr>
      <tr>
        <td>全英课程 <select name="jx02.isqykc"><option value="0" selected>否</option><option value="1">是</option></select></td>
        <td>课程难易程度 <select name="jx02.kcnycd"><option value="">---请选择---</option><option value="3" selected>困难</option></select></td>
        <td>考核方式 <select name="jx02.khfs"><option value="1" selected>考试</option></select></td>
      </tr>
      <tr>
        <td>开课单位 * <textarea name="kkdwmc">土木系</textarea></td>
        <td>先修课程 <textarea name="jx02.xxkc">材料力学</textarea></td>
        <td>课程简介[最多200字] <textarea name="jx02.kcjj">静定与超静定结构内力分析。</textarea></td>
      </tr>
    </table>
    """
    det = jw_client.parse_course_detail_page(detail_html)
    assert det["code"] == "CIV2014A"
    assert det["is_english"] == "否"
    assert det["difficulty"] == "困难"
    assert det["prerequisites"] == "材料力学"
    assert "内力分析" in det["intro"]

    syl_html = """
    <table>
      <tr>
        <td>大纲名称</td>
        <td><a href="javascript:jxdgXz('FJID-ABC','ID-3291')">CIV2014A结构力学I.pdf</a></td>
        <td><a href="javascript:openWindow('/jsxsd/view/project/stdx/kcml/kcxx_dgyl.htmlx?jx02id=ID-3291&fjid=FJID-ABC',1000,800)">预览</a></td>
      </tr>
    </table>
    """
    syls = jw_client.parse_course_syllabus_list(syl_html)
    assert len(syls) == 1
    assert syls[0]["fjid"] == "FJID-ABC"
    assert syls[0]["name"] == "CIV2014A结构力学I.pdf"
    assert "jxdgFjxz?id=ID-3291&fjid=FJID-ABC" in syls[0]["download_url"]
    assert syls[0]["preview_url"].startswith("https://jw.stu.edu.cn/jsxsd/")


def test_resolve_course_info_priority_and_matching():
    grades = [
        {"course_code": "C1", "course_name": "课一", "assess_method": "考查", "credit": "2", "hours": "32"},
        {"course_code": "C4", "course_name": "课四", "assess_method": "", "credit": "2", "hours": "32"},
    ]
    plan = [
        {"code": "C1", "name": "课一", "assess": "考试", "is_exam": "是", "dept": "工学院", "credit": "2", "hours": "32"},
        {"code": "C2", "name": "课二", "assess": "考查", "is_exam": "是", "dept": "理学院", "credit": "3", "hours": "48"},
    ]
    catalog = {
        "C1": {"code": "C1", "name": "课一", "assess": "考试", "category": "理论课（不含实践）", "is_online": "否", "jx02id": "1"},
        "C2": {"code": "C2", "name": "课二", "assess": "考试", "category": "理论课（含实践）", "is_online": "是", "jx02id": "2"},
        "C3": {"code": "C3", "name": "课三", "assess": "考试", "category": "实验课", "is_online": "否", "jx02id": "3"},
        "C4": {"code": "C4", "name": "课四", "assess": "口试", "category": "理论课（不含实践）", "is_online": "否", "jx02id": "4"},
    }
    idx = jw_client.build_course_lookup_indices(grades_rows=grades, plan_rows=plan, catalog_courses=catalog)

    # 成绩记录 > 执行计划 > 课程信息库
    r1 = jw_client.resolve_course_info("C1", "课一", indices=idx)
    assert r1["assess"] == "考查"
    assert r1["assess_source"] == "成绩记录"
    assert r1["catalog_assess"] == "考试"
    assert r1["is_exam_assess"] is False
    assert r1["category"] == "理论课（不含实践）"

    # 执行计划 > 课程信息库（且忽略 plan["is_exam"] == "是" 的误导值）
    r2 = jw_client.resolve_course_info("C2", "课二", indices=idx)
    assert r2["assess"] == "考查"
    assert r2["assess_source"] == "执行计划"
    assert r2["is_exam_assess"] is False
    assert r2["is_online"] == "是"

    # 仅课程信息库有值
    r3 = jw_client.resolve_course_info("C3", "课三", indices=idx)
    assert r3["assess"] == "考试"
    assert r3["assess_source"] == "课程信息库"
    assert r3["is_exam_assess"] is True

    # 成绩记录 assess_method 为空时自动回退到课程信息库
    r4 = jw_client.resolve_course_info("C4", "课四", indices=idx)
    assert r4["assess"] == "口试"
    assert r4["assess_source"] == "课程信息库"

    # 课表名称匹配（含尾部专题副标题 + 教师消歧）
    selected = [
        {"course_code": "SOC1163B", "course_name": "思想政治理论课综合实践（下）(新时代推进共同富裕)", "teacher": "孟示例"},
        {"course_code": "CIV2014A", "course_name": "结构力学I", "teacher": "刘示例"},
        {"course_code": "CIV2014B", "course_name": "结构力学I", "teacher": "王示例"},
    ]
    c_code, _ = jw_client.match_timetable_course_code(
        {"course_name": "思想政治理论课综合实践（下）", "teacher": "孟示例"}, selected
    )
    assert c_code == "SOC1163B"
    c_code2, _ = jw_client.match_timetable_course_code(
        {"course_name": "结构力学I", "teacher": "王示例"}, selected
    )
    assert c_code2 == "CIV2014B"


def test_snapshot_store_shared_course_catalog_persists_across_clear_account():
    with tempfile.TemporaryDirectory() as td:
        store = jw_client.JwSnapshotStore(base_dir=Path(td))
        store.save("acc1", "timetable_current", {"term": "2026-2027-1", "courses": []})
        store.merge_course_catalog_items(
            [{"code": "civ2014a", "name": "结构力学I", "assess": "考试", "jx02id": "3291"}],
            sync_state={"next_page": 2, "total_pages": 538, "total_count": 5912, "complete": False},
        )
        store.update_course_catalog_extra(
            "CIV2014A",
            detail={"difficulty": "困难", "intro": "示例简介"},
            syllabi=[{"name": "demo.pdf", "fjid": "F1", "jx02id": "3291", "download_url": "", "preview_url": ""}],
        )
        # 刷新列表字段时不应覆盖已缓存的 detail 与 syllabi
        store.merge_course_catalog_items([{"code": "CIV2014A", "name": "结构力学I", "category": "理论课（含实践）", "assess": ""}])
        # 清空账号快照不应删除共享课程库
        store.clear_account("acc1")

        cat = store.load_course_catalog()
        assert cat["sync_state"]["next_page"] == 2
        rec = cat["courses"]["CIV2014A"]
        assert rec["assess"] == "考试"
        assert rec["category"] == "理论课（含实践）"
        assert rec["detail"]["difficulty"] == "困难"
        assert rec["syllabi"][0]["fjid"] == "F1"

        # 损坏 JSON 容错
        store._catalog_path().write_text("{invalid", encoding="utf-8")
        empty_cat = store.load_course_catalog()
        assert empty_cat["courses"] == {}
        assert empty_cat["sync_state"]["next_page"] == 1


def test_jw_client_catalog_sync_cancel_and_syllabus_download():
    import threading

    page1_html = """
    <table class="layui-table">
      <tr><th>序号</th><th>课程编号</th><th>课程简称</th><th>课程英文名称</th><th>课程负责人</th>
      <th>课程属性</th><th>课程层次</th><th>课程分类</th><th>课程名称</th><th>开课单位</th>
      <th>课程类别</th><th>通选课类别</th><th>课程性质</th><th>考核方式</th><th>是否为网络课</th>
      <th>学分</th><th>学时单位</th><th>总学时</th><th>讲课学时</th><th>实践学时</th>
      <th>讲座学时</th><th>实验学时</th><th>版本号</th><th>状态</th><th>操作</th></tr>
      <tr><td>1</td><td>D001</td><td></td><td>Demo 1</td><td></td><td>必修</td><td></td><td></td><td>示例一</td><td>工学院</td>
      <td>理论课</td><td></td><td>专业必修课</td><td>考试</td><td>否</td><td>3</td><td>学时</td><td>48</td><td>48(0)</td><td></td><td></td><td></td><td></td><td>启用</td>
      <td><a onclick="kcview('J1')">查看</a></td></tr>
    </table>
    <script>$(".p").createPage({ pageNum: 3, current: 1, total: 3, each: 1 });</script>
    """
    page2_html = page1_html.replace("D001", "D002").replace("current: 1", "current: 2").replace("J1", "J2")

    cli = jw_client.JwClient(api=None)
    cli._logged_user = "24demo"
    cancel_ev = threading.Event()
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("data"), kwargs.get("params")))
        if url == jw_client.JW_COURSE_CATALOG_URL:
            pg = (kwargs.get("data") or {}).get("pageIndex")
            return _make_resp(200, page1_html if pg == "1" else page2_html, url=url)
        if url == jw_client.JW_COURSE_SYLLABUS_DOWNLOAD_URL:
            r = MagicMock()
            r.status_code = 200
            r.content = b"%PDF-1.7 demo"
            r.headers = {"Content-Type": "application/octet-stream"}
            r.url = url
            return r
        raise AssertionError(f"unexpected {method} {url}")

    cli.session.request = fake_request
    try:
        seen_pages = []

        def on_page(pg, total_pg, _total_cnt, items):
            seen_pages.append((pg, total_pg, items[0]["code"]))
            if pg == 1:
                cancel_ev.set()

        summary = cli.sync_course_catalog_pages("24demo", "pwd", start_page=1, on_page=on_page, cancel_event=cancel_ev)
        assert summary["cancelled"] is True
        assert summary["complete"] is False
        assert summary["next_page"] == 2
        assert seen_pages == [(1, 3, "D001")]

        pdf_bytes = cli.download_course_syllabus("24demo", "pwd", "J1", "F1")
        assert pdf_bytes.startswith(b"%PDF-1.7")
    finally:
        cli.close()


def test_jw_page_widget_selected_courses_progress_enrichment_and_dialog(qapp):
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")

        store.merge_course_catalog_items([
            {
                "code": "CIV2014A",
                "name": "结构力学I",
                "en_name": "Structural Mechanics I",
                "dept": "土木系",
                "category": "理论课（含实践）",
                "nature": "专业必修课",
                "attr": "必修",
                "assess": "考试",
                "is_online": "否",
                "credit": "4",
                "hours_unit": "学时",
                "total_hours": "64",
                "lecture_hours": "60(0)",
                "practice_hours": "4(0)",
                "jx02id": "ID-3291",
            },
            {
                "code": "GEN001",
                "name": "通识网络课",
                "dept": "教务处",
                "category": "理论课（不含实践）",
                "nature": "公共选修课",
                "attr": "选修",
                "assess": "考查",
                "is_online": "是",
                "credit": "2",
                "total_hours": "32",
                "jx02id": "ID-9001",
            },
        ])
        store.update_course_catalog_extra(
            "CIV2014A",
            detail={"difficulty": "困难", "prerequisites": "材料力学", "intro": "力学简介"},
            syllabi=[{"name": "CIV2014A.pdf", "fjid": "F1", "jx02id": "ID-3291", "download_url": "", "preview_url": "https://jw.stu.edu.cn/pv"}],
        )

        store.save("24demo", "timetable_current", {
            "term": "2026-2027-1",
            "terms": [("2026-2027-1", "2026年秋季学期")],
            "current_week": 1,
            "courses": [{
                "kind": "theory",
                "course_name": "结构力学I",
                "teacher": "刘示例",
                "room": "G303",
                "weekday": 1,
                "big_period": 1,
                "weeks": [1],
                "sections": [3, 4],
                "section_label": "03-04节",
                "start_time": "10:00",
                "end_time": "11:40",
                "time_range": "10:00-11:40",
                "week_sec_raw": "1(周)[03-04节]",
            }],
            "lab_courses": [],
            "selected_courses": [
                {"course_code": "CIV2014A", "course_name": "结构力学I", "teacher": "刘示例", "hours": "64", "credit": "4", "course_attr": "必修", "course_nature": "专业必修课"},
                {"course_code": "GEN001", "course_name": "通识网络课", "teacher": "李示例", "hours": "32", "credit": "2", "course_attr": "选修", "course_nature": "公共选修课"},
            ],
            "remarks": [],
            "no_schedule_courses": [],
            "changes": [],
            "calendar": {
                "term": "2026-2027-1",
                "weeks": [{"week": 1, "dates": ["2026-09-07"] * 7, "note": ""}],
                "date_to_week": {"2026-09-07": {"week": 1, "weekday": 1}},
            },
        })
        store.save("24demo", "progress", {
            "source": "topyfajd",
            "title": "培养方案学业进度",
            "required_total": 160.0,
            "earned_total": 80.0,
            "in_progress_total": 16.0,
            "remaining_total": 64.0,
            "categories": [{
                "name": "专业必修课程",
                "status": "未完成",
                "required": 40.0,
                "earned": 20.0,
                "in_progress": 4.0,
                "remaining": 16.0,
                "groups": [],
                "courses": [
                    {"code": "CIV2014A", "name": "结构力学I", "credit": 4.0, "nature": "专业必修课", "attr": "必修", "term": "3", "status": "正修读"},
                    {"code": "GEN001", "name": "通识网络课", "credit": 2.0, "nature": "公共选修课", "attr": "选修", "term": "4", "status": "未修读"},
                ],
            }],
            "general_edu": [{
                "name": "文化与价值选修课",
                "required": 2.0,
                "earned": 0.0,
                "in_progress": 0.0,
                "remaining": 2.0,
                "courses": [{"code": "GEN001", "name": "通识网络课", "nature": "公共选修课", "credit": 2.0, "status": "未修读"}],
            }],
            "general_totals": {},
            "outside_college": {"required": 0, "earned": 0, "in_progress": 0, "remaining": 0, "courses": []},
            "plan": [
                {"term": "2026年秋季学期", "code": "CIV2014A", "name": "结构力学I", "dept": "土木系", "credit": "4", "hours": "64", "assess": "考试", "nature": "专业必修课", "attr": "必修", "is_exam": "是"},
                {"term": "2026年秋季学期", "code": "GEN001", "name": "通识网络课", "dept": "教务处", "credit": "2", "hours": "32", "assess": "考查", "nature": "公共选修课", "attr": "选修", "is_exam": "是"},
            ],
        })

        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}

        prev_theme = qconfig.themeMode.value
        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None):
            page = jw_module.JwPageWidget(fake_plugin)
            page.resize(1120, 720)
            try:
                page.on_activated()
                # 顶部课程库按钮显示共享缓存门数
                assert "2" in page.btnCatalogSync.text()
                # 课表卡片直接显示考核方式紧凑标签
                assert len(page._course_cards) == 1
                assert page._course_cards[0]._lbl_assess is not None
                assert page._course_cards[0]._lbl_assess.text() == "考试"

                # 切换到「已选课程」视图并验证 10 列及考核筛选
                page._set_tt_view_mode("selected")
                assert page.tableSelected.columnCount() == 10
                assert page.tableSelected.rowCount() == 2
                assert page.tableSelected.item(0, 5).text() == "考试"
                assert page.tableSelected.item(1, 7).text() == "是"

                idx_exam = next(i for i in range(page.cmbSelectedAssess.count()) if page.cmbSelectedAssess.itemData(i) == "exam")
                page.cmbSelectedAssess.setCurrentIndex(idx_exam)
                qapp.processEvents()
                assert page.tableSelected.rowCount() == 1
                assert page.tableSelected.item(0, 0).text() == "CIV2014A"

                # 学业进度 3 个子视图全部同步显示并支持考核筛选
                page.switch_to_tab("progress")
                assert page.tableProgCourses.columnCount() == 8
                assert page.tableProgCourses.rowCount() == 2
                assert page.tableProgCourses.item(0, 3).text() == "考试"
                assert page.tableProgCourses.item(0, 4).text() == "理论课（含实践）"

                page._set_progress_mode("general")
                assert page.tableProgGenCourses.columnCount() == 8
                assert page.tableProgGenCourses.rowCount() == 1
                assert page.tableProgGenCourses.item(0, 2).text() == "考查"
                assert page.tableProgGenCourses.item(0, 4).text() == "是"

                page._set_progress_mode("plan")
                assert page.tablePlan.columnCount() == 10
                assert page.tablePlan.rowCount() == 2
                assert page.tablePlan.item(1, 6).text() == "考查"
                assert page.tablePlan.item(1, 8).text() == "是"

                idx_non_exam = next(i for i in range(page.cmbProgAssess.count()) if page.cmbProgAssess.itemData(i) == "non_exam")
                page.cmbProgAssess.setCurrentIndex(idx_non_exam)
                qapp.processEvents()
                assert page.tablePlan.rowCount() == 1
                assert page.tablePlan.item(0, 1).text() == "GEN001"

                # 详情弹窗（含扩展详情 + 教学大纲）在明暗主题下正常渲染
                info = jw_client.resolve_course_info("CIV2014A", "结构力学I", indices=page._course_indices)
                dlg = jw_module.CourseCatalogDetailDialog(fake_plugin, {"course_code": "CIV2014A"}, info, parent=page)
                for th in (Theme.DARK, Theme.LIGHT):
                    setTheme(th)
                    qapp.processEvents()
                    dlg._render_all()
                    img = QImage(dlg.size(), QImage.Format_ARGB32)
                    dlg.render(img)
                    assert not img.isNull()
                dlg.close()

                # 课表详情弹窗携带考核标签
                cdlg = jw_module.CourseDetailDialog(
                    fake_plugin,
                    page._tt_data["courses"][0],
                    parent=page,
                    resolved_info=info,
                )
                assert cdlg.windowTitle() == "结构力学I"
                cdlg.close()
            finally:
                page.dispose()
                page.close()
                setTheme(prev_theme)
                qapp.processEvents()


def test_jw_progress_large_tables_switch_without_freeze(qapp):
    """回归测试：560 行执行计划与 280 行通识课切换及筛选不得触发 ResizeToContents O(R²×C) 卡死。"""
    import time
    from PySide6.QtWidgets import QHeaderView

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")

        gen_courses_a = [
            {
                "code": f"GEN{i:04d}",
                "name": f"通识示例课程 {i}",
                "nature": "公共选修课",
                "credit": 2.0,
                "status": "已完成" if i < 5 else "未修读",
            }
            for i in range(144)
        ]
        gen_courses_b = [
            {
                "code": f"LAB{i:04d}",
                "name": f"书院实践课程 {i}",
                "nature": "公共选修课",
                "credit": 1.0,
                "status": "未修读",
            }
            for i in range(280)
        ]
        plan_rows = [
            {
                "term": f"202{(i % 4) + 3}年秋季学期",
                "code": f"PLN{i:04d}",
                "name": f"执行计划课程 {i}",
                "dept": "工学院",
                "credit": "3",
                "hours": "48",
                "assess": "考试" if i % 2 == 0 else "考查",
                "nature": "专业必修课",
                "attr": "必修",
                "is_exam": "是",
            }
            for i in range(560)
        ]
        store.save("24demo", "progress", {
            "source": "topyfajd",
            "title": "培养方案学业进度",
            "required_total": 160.0,
            "earned_total": 80.0,
            "in_progress_total": 20.0,
            "remaining_total": 60.0,
            "categories": [{
                "name": "专业必修课程",
                "status": "未完成",
                "required": 40.0,
                "earned": 20.0,
                "in_progress": 4.0,
                "remaining": 16.0,
                "groups": [],
                "courses": plan_rows[:24],
            }],
            "general_edu": [
                {"name": "体育课", "required": 4.0, "earned": 2.0, "in_progress": 0.0, "remaining": 2.0, "courses": gen_courses_a},
                {"name": "书院实践课程", "required": 2.0, "earned": 0.0, "in_progress": 0.0, "remaining": 2.0, "courses": gen_courses_b},
            ],
            "general_totals": {},
            "outside_college": {"required": 0, "earned": 0, "in_progress": 0, "remaining": 0, "courses": []},
            "plan": plan_rows,
        })

        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None):
            page = jw_module.JwPageWidget(fake_plugin)
            page.resize(1120, 720)
            page.show()
            try:
                for tbl in (
                    page.tableSelected, page.tableNoSched, page.tableChanges,
                    page.tableGrades, page.tableLevelExams, page.tableExams,
                    page.tableProgCats, page.tableProgCourses, page.tableProgGen,
                    page.tableProgGenCourses, page.tablePlan,
                ):
                    hh = tbl.horizontalHeader()
                    for col in range(tbl.columnCount()):
                        assert hh.sectionResizeMode(col) != QHeaderView.ResizeToContents

                page.switch_to_tab("progress")
                qapp.processEvents()

                t0 = time.perf_counter()
                page._set_progress_mode("general")
                qapp.processEvents()
                assert page.tableProgGenCourses.rowCount() == 144

                page.tableProgGen.selectRow(1)
                qapp.processEvents()
                assert page.tableProgGenCourses.rowCount() == 280

                page._set_progress_mode("plan")
                qapp.processEvents()
                assert page.tablePlan.rowCount() == 560

                page._set_progress_mode("general")
                qapp.processEvents()
                elapsed = time.perf_counter() - t0
                assert elapsed < 1.5, f"学业进度大表切换耗时过长: {elapsed:.3f}s"

                # 可见状态下切换考核筛选仍快速且结果准确
                page._set_progress_mode("plan")
                qapp.processEvents()
                t1 = time.perf_counter()
                idx_exam = next(i for i in range(page.cmbProgAssess.count()) if page.cmbProgAssess.itemData(i) == "exam")
                page.cmbProgAssess.setCurrentIndex(idx_exam)
                qapp.processEvents()
                assert page.tablePlan.rowCount() == 280
                page.editPlanKw.setText("课程 10")
                qapp.processEvents()
                assert page.tablePlan.rowCount() > 0
                assert time.perf_counter() - t1 < 1.5
            finally:
                page.dispose()
                page.close()


def test_jw_table_headers_interactive_drag_behavior(qapp):
    """验证教务全部 11 张表锁定视口总宽，拖动分隔线仅成对调整左右相邻两列。"""
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QHeaderView

    fake_plugin = MagicMock()
    fake_plugin.api = MagicMock()
    fake_plugin.api.logger = MagicMock()
    fake_plugin.sdk = MagicMock()
    fake_plugin.jw_store = None
    fake_plugin.jw_client = MagicMock()
    fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}

    with patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None):
        page = jw_module.JwPageWidget(fake_plugin)
        page.resize(1200, 740)
        page.show()
        try:
            tables = (
                page.tableSelected,
                page.tableNoSched,
                page.tableChanges,
                page.tableGrades,
                page.tableLevelExams,
                page.tableExams,
                page.tableProgCats,
                page.tableProgCourses,
                page.tableProgGen,
                page.tableProgGenCourses,
                page.tablePlan,
            )
            for tbl in tables:
                hh = tbl.horizontalHeader()
                n = tbl.columnCount()
                assert hh.stretchLastSection() is False
                assert hh.cascadingSectionResizes() is False
                assert tbl.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
                for col in range(n - 1):
                    assert hh.sectionResizeMode(col) == QHeaderView.Interactive
                assert hh.sectionResizeMode(n - 1) == QHeaderView.Fixed

            # 切到课表 -> 已选课程，验证宽/窄视口下总宽始终等于视口且无横向滚动条
            page.switch_to_tab("timetable")
            page._set_tt_view_mode("selected")
            qapp.processEvents()
            tbl = page.tableSelected
            hh = tbl.horizontalHeader()
            n = tbl.columnCount()
            min_w = tbl._col_controller.MIN_COL_WIDTH

            for w, h in ((1200, 740), (600, 500), (1100, 600)):
                page.resize(w, h)
                qapp.processEvents()
                widths = [tbl.columnWidth(c) for c in range(n)]
                assert sum(widths) == tbl.viewport().width()
                assert all(cw >= min_w for cw in widths)
                assert tbl.horizontalScrollBar().maximum() == 0

            # 模拟真实鼠标拖拽分隔线 1|2（课程名称 | 教师）
            def _drag_divider(left_col: int, dx: int):
                x0 = hh.sectionPosition(left_col + 1)
                y0 = hh.height() // 2
                hvp = hh.viewport()
                QTest.mousePress(hvp, Qt.LeftButton, Qt.NoModifier, QPoint(x0, y0))
                qapp.processEvents()
                QTest.mouseMove(hvp, QPoint(x0 + dx, y0))
                qapp.processEvents()
                QTest.mouseRelease(hvp, Qt.LeftButton, Qt.NoModifier, QPoint(x0 + dx, y0))
                qapp.processEvents()

            w_before = [tbl.columnWidth(c) for c in range(n)]
            p_before = [hh.sectionPosition(c) for c in range(n)]
            vp_w = tbl.viewport().width()

            # 右拖 +30px：仅列 1 加宽 30、列 2 减窄 30，其余列宽与位置完全不变
            _drag_divider(1, 30)
            assert tbl.columnWidth(1) == w_before[1] + 30
            assert tbl.columnWidth(2) == w_before[2] - 30
            for c in range(n):
                if c not in (1, 2):
                    assert tbl.columnWidth(c) == w_before[c]
                    assert hh.sectionPosition(c) == p_before[c]
            assert sum(tbl.columnWidth(c) for c in range(n)) == vp_w

            # 大幅右拖超过第 2 列最小宽度：第 2 列钳制在 36px，总宽不变且其他列不动
            pair_12 = tbl.columnWidth(1) + tbl.columnWidth(2)
            _drag_divider(1, 500)
            assert tbl.columnWidth(2) == min_w
            assert tbl.columnWidth(1) == pair_12 - min_w
            for c in range(n):
                if c not in (1, 2):
                    assert tbl.columnWidth(c) == w_before[c]
                    assert hh.sectionPosition(c) == p_before[c]
            assert sum(tbl.columnWidth(c) for c in range(n)) == vp_w

            # 左拖 -40px：列 1 变窄、列 2 变宽，其余列宽与位置不变
            w_mid = [tbl.columnWidth(c) for c in range(n)]
            _drag_divider(1, -40)
            assert tbl.columnWidth(1) == w_mid[1] - 40
            assert tbl.columnWidth(2) == w_mid[2] + 40
            for c in range(n):
                if c not in (1, 2):
                    assert tbl.columnWidth(c) == w_mid[c]
                    assert hh.sectionPosition(c) == p_before[c]
            assert sum(tbl.columnWidth(c) for c in range(n)) == vp_w

            # 拖拽最后一条内部分隔线 (n-2)|(n-1)：仅调整最后两列，其余列不动
            w_pre_last = [tbl.columnWidth(c) for c in range(n)]
            p_pre_last = [hh.sectionPosition(c) for c in range(n)]
            _drag_divider(n - 2, -25)
            assert tbl.columnWidth(n - 2) == w_pre_last[n - 2] - 25
            assert tbl.columnWidth(n - 1) == w_pre_last[n - 1] + 25
            for c in range(n - 2):
                assert tbl.columnWidth(c) == w_pre_last[c]
                assert hh.sectionPosition(c) == p_pre_last[c]
            assert sum(tbl.columnWidth(c) for c in range(n)) == vp_w

            # 直接调整最后一列右边界应被拒绝并恢复原状
            saved_widths = [tbl.columnWidth(c) for c in range(n)]
            hh.resizeSection(n - 1, saved_widths[-1] + 50)
            qapp.processEvents()
            assert [tbl.columnWidth(c) for c in range(n)] == saved_widths

            # 放大窗口时按比例铺满新视口，缩回原窗口时精确还原手动列宽（无舍入漂移）
            page.resize(1300, 620)
            qapp.processEvents()
            wider_widths = [tbl.columnWidth(c) for c in range(n)]
            assert sum(wider_widths) == tbl.viewport().width()
            assert all(cw >= min_w for cw in wider_widths)

            page.resize(1100, 600)
            qapp.processEvents()
            assert [tbl.columnWidth(c) for c in range(n)] == saved_widths
        finally:
            page.dispose()
            page.close()


def test_snapshot_store_account_tag_validation():
    """JwSnapshotStore 写入归属账号标记，拒绝跨账号错放的快照，同时兼容历史无标记文件。"""
    import json

    with tempfile.TemporaryDirectory() as td:
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        assert store.save("24accA@stu.edu.cn", "timetable_current", {"term": "2026-2027-1", "courses": []}) is True

        src_file = store._file_path("24accA", "timetable_current")
        raw = json.loads(src_file.read_text(encoding="utf-8"))
        assert raw["account"] == "24acca"

        # 模拟错账快照写入 24accB 目录
        dst_file = store._file_path("24accB", "timetable_current")
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        dst_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        assert store.load("24accB", "timetable_current") is None
        assert store.load("24accA", "timetable_current")["term"] == "2026-2027-1"

        # 无 account 字段的历史快照仍保持兼容读取
        dst_file.write_text(json.dumps({"term": "2025-2026-2", "courses": []}, ensure_ascii=False), encoding="utf-8")
        assert store.load("24accB", "timetable_current")["term"] == "2025-2026-2"


def test_sso_bypass_adapter_per_hop_isolation():
    """_SSOBypassHTTPAdapter 仅向 SSO 主机注入 X-STU-SSO-Bypass，跨站跳转自动剥离。"""
    import requests
    from src.network_mode import SSO_BYPASS_HEADER_NAME, install_sso_bypass_adapter, resolve_sso_bypass_header

    svc = MagicMock()
    svc.get_bypass_header.side_effect = lambda h: {SSO_BYPASS_HEADER_NAME: "tok123"} if h == "sso.stu.edu.cn" else {}
    api = MagicMock()
    api.get_sso_service.return_value = svc

    sess = requests.Session()
    install_sso_bypass_adapter(sess, api)
    adapter = sess.get_adapter("https://sso.stu.edu.cn/login")

    req_sso = requests.Request("GET", "https://sso.stu.edu.cn/login").prepare()
    adapter.add_headers(req_sso)
    assert req_sso.headers.get(SSO_BYPASS_HEADER_NAME) == "tok123"

    req_jw = requests.Request(
        "GET",
        "https://jw.stu.edu.cn/jsxsd/",
        headers={SSO_BYPASS_HEADER_NAME: "stale"},
    ).prepare()
    adapter.add_headers(req_jw)
    assert SSO_BYPASS_HEADER_NAME not in req_jw.headers
    sess.close()

    # get_sso_service 不可用时，兜底读取 WebVPN代理 插件状态与 control_token
    proxy_plg = MagicMock()
    proxy_plg.get_cached_status.return_value = {"sso": {"enabled": True, "host": "sso.stu.edu.cn"}}
    proxy_plg.get_control_info.return_value = {"control_token": "fallback-tok"}
    api2 = MagicMock()
    api2.get_sso_service.return_value = None
    api2.get_plugin.return_value = proxy_plg
    assert resolve_sso_bypass_header(api2, "https://sso.stu.edu.cn/login") == {SSO_BYPASS_HEADER_NAME: "fallback-tok"}
    assert resolve_sso_bypass_header(api2, "https://jw.stu.edu.cn/") == {}


def test_sso_bypass_empty_dict_falls_back_to_proxy_plugin():
    """get_sso_service().get_bypass_header() 返回空字典时，应继续回退读取 WebVPN代理 control_token。"""
    from src.network_mode import SSO_BYPASS_HEADER_NAME, resolve_sso_bypass_header

    svc = MagicMock()
    svc.get_bypass_header.return_value = {}
    proxy_plg = MagicMock()
    proxy_plg.get_cached_status.return_value = {"sso": {"enabled": True, "host": "sso.stu.edu.cn"}}
    proxy_plg.get_control_info.return_value = {"control_token": "proxy-fallback-tok"}
    api = MagicMock()
    api.get_sso_service.return_value = svc
    api.get_plugin.return_value = proxy_plg

    assert resolve_sso_bypass_header(api, "https://sso.stu.edu.cn/login") == {
        SSO_BYPASS_HEADER_NAME: "proxy-fallback-tok"
    }
    assert resolve_sso_bypass_header(api, "https://jw.stu.edu.cn/") == {}


def test_jw_client_clears_cookies_and_forces_renew_on_proxy_hijack():
    """JwClient._login_locked 始终清空残余 Cookie；遇外部代理静默登录时强制带 renew=true 重认证。"""
    sso_form_html = (
        '<form id="fm1" action="/login?service=http%3A%2F%2Fjw.stu.edu.cn%2F" method="post">'
        '<input type="hidden" name="lt" value="LT-RN"/>'
        '<input type="hidden" name="execution" value="e1s1"/>'
        '<input type="hidden" name="_eventId" value="submit"/>'
        '</form>'
    )

    # 场景 A：空 Cookie 首次请求 JW_BASE_URL/ 被代理接管返回首页，改走 renew=true 成功以新账号提交
    cli = jw_client.JwClient(api=None)
    cli.session.cookies.set("JSESSIONID", "stale-cookie", domain="jw.stu.edu.cn")
    seen_urls = []
    submitted = {}

    def fake_req_renew(method, url, **kwargs):
        seen_urls.append((method, url))
        if url == f"{jw_client.JW_BASE_URL}/":
            assert len(cli.session.cookies) == 0
            return _make_resp(200, "<html><title>教务系统首页</title></html>", url=jw_client.JW_HOME_URL)
        if method == "GET" and "renew=true" in url:
            return _make_resp(200, sso_form_html, url=url)
        if method == "POST" and "sso.stu.edu.cn" in url:
            submitted.update(kwargs.get("data") or {})
            return _make_resp(200, "<html><title>教务系统首页</title></html>", url=jw_client.JW_HOME_URL)
        if url == jw_client.JW_GRADES_QUERY_URL:
            return _make_resp(200, '<form><select id="kksj"></select></form>', url=url)
        if url == jw_client.JW_GRADES_LIST_URL:
            return _make_resp(200, '<table id="dataList"></table>', url=url)
        if url == jw_client.JW_LEVEL_EXAMS_URL:
            return _make_resp(200, '<table id="dataList"></table>', url=url)
        raise AssertionError(f"unexpected {method} {url}")

    cli.session.request = fake_req_renew
    try:
        cli.fetch_grades_bundle("24new@stu.edu.cn", "newpwd")
        assert any("renew=true" in u for m, u in seen_urls if m == "GET")
        assert submitted.get("username") == "24new"
        assert submitted.get("password") == "newpwd"
        assert cli._logged_user == "24new"
    finally:
        cli.close()

    # 场景 B：renew=true 仍被代理接管返回无表单非 SSO 页面 -> 必须报错，不能盲信
    cli2 = jw_client.JwClient(api=None)

    def fake_req_hijacked(method, url, **kwargs):
        return _make_resp(200, "<html><title>已被接管</title></html>", url=jw_client.JW_HOME_URL)

    cli2.session.request = fake_req_hijacked
    try:
        with pytest.raises(jw_client.JwSystemError):
            cli2.fetch_grades_bundle("24new@stu.edu.cn", "newpwd")
        assert cli2._logged_user == ""
    finally:
        cli2.close()


def test_jw_page_refresh_updates_current_and_guards_account_drift(qapp):
    """刷新重置会话并同步更新 current 快照（历史学期不覆盖），切号清空筛选，漂移与迟到回调被拦截。"""
    def _tt_payload(term: str, course_name: str, cached_at: str) -> dict:
        return {
            "term": term,
            "terms": [("2026-2027-1", "2026年秋季学期"), ("2025-2026-2", "2026年春季学期")],
            "current_week": 1,
            "courses": [{
                "kind": "theory",
                "course_name": course_name,
                "teacher": "张老师",
                "room": "A101",
                "weekday": 1,
                "big_period": 0,
                "weeks": [1],
                "sections": [1, 2],
                "section_label": "01-02节",
                "start_time": "08:00",
                "end_time": "09:40",
                "time_range": "08:00-09:40",
                "week_sec_raw": "1(周)[01-02节]",
                "online_info": "",
                "qr_url": "",
            }],
            "lab_courses": [],
            "remarks": [],
            "no_schedule_courses": [],
            "changes": [],
            "calendar": {"term": term, "weeks": [], "date_to_week": {}},
            "cached_at": cached_at,
        }

    def _ex_payload(term: str, course_name: str, cached_at: str) -> dict:
        return {
            "term": term,
            "terms": [("2026-2027-1", "2026年秋季学期"), ("2025-2026-2", "2026年春季学期")],
            "exams": [{
                "course_name": course_name,
                "exam_time": "2027-01-10 09:00~11:00",
                "start_iso": "2027-01-10T09:00:00",
                "end_iso": "2027-01-10T11:00:00",
                "room": "E101",
                "seat": "1",
                "campus": "主校区",
                "session": "01",
                "teacher": "李老师",
                "ticket": "",
                "note": "",
            }],
            "in_class_exams": [],
            "cached_at": cached_at,
        }

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        store.save("24accA", "timetable_current", _tt_payload("2026-2027-1", "旧课A", "2026-12-25 10:00:00"))
        store.save("24accA", "exams_current", _ex_payload("2026-2027-1", "旧考A", "2026-12-25 10:00:00"))

        cur_acc = {"name": "24accA", "pwd": "pwdA"}
        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.side_effect = lambda: dict(cur_acc)

        pending_jobs = []

        def _capture_bg(fn, name, cb=None, log_level=None):
            pending_jobs.append((name, fn, cb))

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", _capture_bg):
            page = jw_module.JwPageWidget(fake_plugin)
            try:
                page.on_activated()
                assert page._tt_loaded is True
                assert page._tt_default_term == "2026-2027-1"

                # 1. 手动刷新当前学期课表：必须调用 reset_session 且同时更新 timetable_current 与 timetable_2026-2027-1
                page.refresh_current(force=True)
                fake_plugin.jw_client.reset_session.assert_called_once()
                _nm, _fn, cb_tt = pending_jobs.pop()
                cb_tt(_tt_payload("2026-2027-1", "新课A", "2026-12-28 12:00:00"))
                assert store.load("24accA", "timetable_current")["courses"][0]["course_name"] == "新课A"
                assert store.load("24accA", "timetable_2026-2027-1")["courses"][0]["course_name"] == "新课A"

                # 2. 刷新历史学期课表：保存 timetable_2025-2026-2，但不覆盖 timetable_current
                page._load_timetable(term="2025-2026-2", force=True)
                _nm, _fn, cb_hist = pending_jobs.pop()
                cb_hist(_tt_payload("2025-2026-2", "历史课A", "2026-12-28 12:01:00"))
                assert store.load("24accA", "timetable_2025-2026-2")["courses"][0]["course_name"] == "历史课A"
                assert store.load("24accA", "timetable_current")["courses"][0]["course_name"] == "新课A"

                # 3. 考试页手动刷新：同步更新 exams_current 与 exams_2026-2027-1
                page.switch_to_tab("exams")
                page.refresh_current(force=True)
                _nm, _fn, cb_ex = pending_jobs.pop()
                cb_ex(_ex_payload("2026-2027-1", "新考A", "2026-12-28 12:02:00"))
                assert store.load("24accA", "exams_current")["exams"][0]["course_name"] == "新考A"
                assert store.load("24accA", "exams_2026-2027-1")["exams"][0]["course_name"] == "新考A"

                # 刷新历史学期考试：不覆盖 exams_current
                page._load_exams(term="2025-2026-2", force=True)
                _nm, _fn, cb_ex_hist = pending_jobs.pop()
                cb_ex_hist(_ex_payload("2025-2026-2", "历史考A", "2026-12-28 12:03:00"))
                assert store.load("24accA", "exams_2025-2026-2")["exams"][0]["course_name"] == "历史考A"
                assert store.load("24accA", "exams_current")["exams"][0]["course_name"] == "新考A"

                # 4. 发起请求后账号悄悄漂移且未 bumping _account_gen，回调必须被丢弃
                page.refresh_current(force=True)
                _nm, _fn, cb_stale = pending_jobs.pop()
                cur_acc["name"] = "24accB"
                cb_stale(_ex_payload("2026-2027-1", "串号考", "2026-12-28 12:04:00"))
                assert store.load("24accA", "exams_current")["exams"][0]["course_name"] == "新考A"
                assert store.load("24accB", "exams_current") is None

                # 5. 激活时检测账号漂移 -> 自动重置会话、清空筛选下拉并切换到 24accB
                fake_plugin.jw_client.reset_session.reset_mock()
                page.on_activated()
                fake_plugin.jw_client.reset_session.assert_called_once()
                assert page._active_account == "24accb"
                assert page.cmbTtTerm.count() == 0
                assert page.cmbTtWeek.count() == 0
                assert page.cmbExamTerm.count() == 0
                assert page.cmbGradeTerm.count() == 1
                assert page.cmbGradeTerm.itemText(0) == "全部学期"
            finally:
                page.dispose()
                page.close()


def test_timetable_bundle_selected_loaded_flags_warmup_and_merge():
    """验证课表 bundle 的 *_loaded 标记、预热拉取已选课程、异常保护与快照合并语义。"""
    kb_html = """
    <html><body>
      <select id="xnxq01id"><option value="2026-2027-1" selected>2026年秋季学期</option></select>
      <table id="kbtable">
        <tr><th>节次</th><th>一</th><th>二</th><th>三</th><th>四</th><th>五</th><th>六</th><th>日</th></tr>
        <tr>
          <td>第一大节</td>
          <td><div class="kbcontent">结构力学I<br/><font title="老师">刘示例</font><br/><font title="周次(节次)">1-4(周)[01-02节]</font><br/><font title="教室">A101</font></div></td>
          <td></td><td></td><td></td><td></td><td></td><td></td>
        </tr>
      </table>
    </body></html>
    """
    cal_html = """
    <html><body>
      <select id="xnxq01id"><option value="2026-2027-1" selected>2026年秋季学期</option></select>
      <table id="kbtable"><tr><th>周</th><th>一</th></tr><tr><td>1</td><td>2026-09-07</td></tr></table>
    </body></html>
    """
    sel_html = """
    <table class="layui-table">
      <tr><th>序号</th><th>课程名称</th><th>课程编号</th><th>上课教师</th><th>总学时</th><th>学分</th><th>课程属性</th><th>课程性质</th><th>分组名称</th></tr>
      <tr><td>1</td><td>结构力学I</td><td>CIV2014A</td><td>刘示例</td><td>64</td><td>4</td><td>必修</td><td>专业必修课</td><td></td></tr>
    </table>
    """
    empty_sel_table_html = """
    <table class="layui-table">
      <tr><th>序号</th><th>课程名称</th><th>课程编号</th><th>上课教师</th><th>总学时</th><th>学分</th><th>课程属性</th><th>课程性质</th><th>分组名称</th></tr>
      <tr><td colspan="9">未查询到数据</td></tr>
    </table>
    """

    cli = jw_client.JwClient()
    try:
        # 1. fetch_warmup_summary 传 include_selected=True 并返回 selected_courses 与 loaded=True
        seen_calls = []
        orig_bundle = cli.fetch_timetable_bundle

        def _spy_bundle(*args, **kwargs):
            seen_calls.append(dict(kwargs))
            return orig_bundle(*args, **kwargs)

        def _fake_authed_ok(method, url, user, pwd, **kw):
            if url == jw_client.JW_TIMETABLE_URL:
                return kb_html
            if url == jw_client.JW_CALENDAR_URL:
                return cal_html
            if url == jw_client.JW_SELECTED_COURSES_LIST_URL:
                return sel_html
            raise AssertionError(f"unexpected url: {url}")

        with patch.object(cli, "fetch_timetable_bundle", side_effect=_spy_bundle), \
             patch.object(cli, "_request_authed_html_locked", side_effect=_fake_authed_ok), \
             patch.object(cli, "fetch_exams_bundle", return_value={"term": "2026-2027-1", "exams": [], "in_class_exams": []}):
            warmup = cli.fetch_warmup_summary("24demo", "pwd")
        assert len(seen_calls) == 1
        assert seen_calls[0]["include_selected"] is True
        assert warmup["timetable"]["selected_courses_loaded"] is True
        assert warmup["timetable"]["lab_courses_loaded"] is False
        assert warmup["timetable"]["changes_loaded"] is False
        assert warmup["timetable"]["dashboard_extras_loaded"] is False
        assert len(warmup["timetable"]["selected_courses"]) == 1
        assert warmup["timetable"]["selected_courses"][0]["course_code"] == "CIV2014A"

        # 2. include_selected=False 时标记 selected_courses_loaded=False
        with patch.object(cli, "_request_authed_html_locked", side_effect=_fake_authed_ok):
            b_no_sel = cli.fetch_timetable_bundle(
                "24demo", "pwd", include_lab=False, include_changes=False,
                include_dashboard_extras=False, include_selected=False,
            )
        assert b_no_sel["selected_courses"] == []
        assert b_no_sel["selected_courses_loaded"] is False

        # 3. loadXsxkjgList 抛异常 / 返回非表格 HTML -> loaded=False
        def _fake_sel_err(method, url, user, pwd, **kw):
            if url == jw_client.JW_SELECTED_COURSES_LIST_URL:
                raise RuntimeError("boom")
            return _fake_authed_ok(method, url, user, pwd, **kw)

        with patch.object(cli, "_request_authed_html_locked", side_effect=_fake_sel_err):
            b_err = cli.fetch_timetable_bundle(
                "24demo", "pwd", include_lab=False, include_changes=False,
                include_dashboard_extras=False, include_selected=True,
            )
        assert b_err["selected_courses"] == []
        assert b_err["selected_courses_loaded"] is False

        def _fake_sel_non_table(method, url, user, pwd, **kw):
            if url == jw_client.JW_SELECTED_COURSES_LIST_URL:
                return "<html><body>error page</body></html>"
            return _fake_authed_ok(method, url, user, pwd, **kw)

        with patch.object(cli, "_request_authed_html_locked", side_effect=_fake_sel_non_table):
            b_nontbl = cli.fetch_timetable_bundle(
                "24demo", "pwd", include_lab=False, include_changes=False,
                include_dashboard_extras=False, include_selected=True,
            )
        assert b_nontbl["selected_courses"] == []
        assert b_nontbl["selected_courses_loaded"] is False

        # 4. 有效空表格 -> loaded=True
        def _fake_sel_empty_tbl(method, url, user, pwd, **kw):
            if url == jw_client.JW_SELECTED_COURSES_LIST_URL:
                return empty_sel_table_html
            return _fake_authed_ok(method, url, user, pwd, **kw)

        with patch.object(cli, "_request_authed_html_locked", side_effect=_fake_sel_empty_tbl):
            b_empty = cli.fetch_timetable_bundle(
                "24demo", "pwd", include_lab=False, include_changes=False,
                include_dashboard_extras=False, include_selected=True,
            )
        assert b_empty["selected_courses"] == []
        assert b_empty["selected_courses_loaded"] is True

        # 5. fetch_selected_courses 收到非表格 HTML 抛 JwSystemError
        with patch.object(cli, "_request_authed_html_locked", return_value="<html><body>bad</body></html>"):
            with pytest.raises(jw_client.JwSystemError):
                cli.fetch_selected_courses("24demo", "pwd", "2026-2027-1")
    finally:
        cli.close()

    # 6. timetable_needs_selected_backfill 边界语义
    assert jw_client.timetable_needs_selected_backfill(None) is False
    assert jw_client.timetable_needs_selected_backfill({"term": "", "courses": []}) is False
    assert jw_client.timetable_needs_selected_backfill({"term": "2026-2027-1", "courses": [{"course_name": "A"}]}) is True
    assert jw_client.timetable_needs_selected_backfill({"term": "2026-2027-1", "courses": [{"course_name": "A"}], "selected_courses": []}) is True
    assert jw_client.timetable_needs_selected_backfill({"term": "2026-2027-1", "courses": [], "selected_courses": []}) is False
    assert jw_client.timetable_needs_selected_backfill({"term": "2026-2027-1", "courses": [{"course_name": "A"}], "selected_courses": [], "selected_courses_loaded": True}) is False
    assert jw_client.timetable_needs_selected_backfill({"term": "2026-2027-1", "courses": [], "selected_courses": [], "selected_courses_loaded": False}) is True
    assert jw_client.timetable_needs_selected_backfill({"term": "2026-2027-1", "selected_courses": [{"course_code": "C1"}], "selected_courses_loaded": False}) is False

    # 7. merge_timetable_snapshot 同学期合并、跨学期隔离、权威空列表不被旧缓存覆盖
    existing = {
        "term": "2026-2027-1",
        "courses": [{"course_name": "结构力学I", "class_group": "G1", "qr_url": "/jsxsd/jsxx/ewmck?id=1"}],
        "lab_courses": [{"course_name": "力学实验"}],
        "lab_courses_loaded": True,
        "changes": [{"course_name": "结构力学I", "change_type": "调课"}],
        "changes_loaded": True,
        "selected_courses": [{"course_code": "CIV2014A", "course_name": "结构力学I"}],
        "selected_courses_loaded": True,
    }
    incoming_partial = {
        "term": "2026-2027-1",
        "courses": [{"course_name": "结构力学I", "class_group": "G1", "qr_url": ""}],
        "lab_courses": [],
        "lab_courses_loaded": False,
        "changes": [],
        "changes_loaded": False,
        "selected_courses": [],
        "selected_courses_loaded": False,
        "dashboard_extras_loaded": False,
    }
    merged = jw_client.merge_timetable_snapshot(existing, incoming_partial)
    assert len(merged["selected_courses"]) == 1
    assert merged["selected_courses_loaded"] is True
    assert len(merged["lab_courses"]) == 1
    assert merged["lab_courses_loaded"] is True
    assert len(merged["changes"]) == 1
    assert merged["changes_loaded"] is True
    assert merged["courses"][0]["qr_url"] == "/jsxsd/jsxx/ewmck?id=1"
    assert merged["dashboard_extras_loaded"] is True
    assert incoming_partial["courses"][0]["qr_url"] == ""

    # 跨学期严禁串用
    other_term = jw_client.merge_timetable_snapshot(
        existing,
        {
            "term": "2025-2026-2",
            "courses": [{"course_name": "结构力学I", "class_group": "G1", "qr_url": ""}],
            "lab_courses": [],
            "lab_courses_loaded": False,
            "changes": [],
            "changes_loaded": False,
            "selected_courses": [],
            "selected_courses_loaded": False,
            "dashboard_extras_loaded": False,
        },
    )
    assert other_term["selected_courses"] == []
    assert other_term["lab_courses"] == []
    assert other_term["changes"] == []
    assert other_term["courses"][0]["qr_url"] == ""

    # 权威空结果（selected_courses_loaded=True, selected_courses=[]）不被旧缓存覆盖
    auth_empty = jw_client.merge_timetable_snapshot(
        existing,
        {
            "term": "2026-2027-1",
            "courses": [],
            "selected_courses": [],
            "selected_courses_loaded": True,
        },
    )
    assert auth_empty["selected_courses"] == []
    assert auth_empty["selected_courses_loaded"] is True


def test_plugin_warmup_jw_summary_preserves_cached_selected_courses():
    """后台预热在部分字段未拉取时不得清空已有快照，有新已选课程时正常更新且保留实验/调停课/二维码。"""
    with tempfile.TemporaryDirectory() as td:
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        base_tt = {
            "term": "2026-2027-1",
            "terms": [("2026-2027-1", "2026年秋季学期")],
            "current_week": 1,
            "courses": [{"course_name": "结构力学I", "class_group": "G1", "qr_url": "/qr?id=1"}],
            "lab_courses": [{"course_name": "力学实验"}],
            "lab_courses_loaded": True,
            "changes": [{"course_name": "结构力学I", "change_type": "调课"}],
            "changes_loaded": True,
            "selected_courses": [
                {"course_code": "CIV2014A", "course_name": "结构力学I"},
                {"course_code": "GEN001", "course_name": "通识课"},
            ],
            "selected_courses_loaded": True,
            "calendar": {"term": "2026-2027-1", "weeks": [], "date_to_week": {}},
        }
        store.save("24demo", "timetable_current", base_tt)
        store.save("24demo", "timetable_2026-2027-1", base_tt)

        plg = assistant_mod.Plugin()
        plg.api = MagicMock()
        plg.sdk = MagicMock()
        plg.jw_store = store
        plg.jw_client = MagicMock()
        plg.get_current_account = lambda: {"name": "24demo", "pwd": "pwd"}
        plg.get_course_grabber_plugin = lambda: None
        plg._notify_host_changed = MagicMock()
        plg._disabled = False
        plg._jw_warming = False
        plg._account_gen = 0

        captured = []

        def _capture_bg(fn, name, cb=None, log_level=None):
            captured.append((name, fn, cb))

        with patch.object(assistant_mod, "run_bg", _capture_bg):
            # 1. 预热返回 selected_courses_loaded=False 的部分快照 -> 保留全部已有缓存字段
            plg._warmup_jw_summary()
            _nm, _fn, cb1 = captured.pop()
            cb1({
                "term": "2026-2027-1",
                "timetable": {
                    "term": "2026-2027-1",
                    "terms": [("2026-2027-1", "2026年秋季学期")],
                    "current_week": 1,
                    "courses": [{"course_name": "结构力学I", "class_group": "G1", "qr_url": ""}],
                    "lab_courses": [],
                    "lab_courses_loaded": False,
                    "changes": [],
                    "changes_loaded": False,
                    "selected_courses": [],
                    "selected_courses_loaded": False,
                    "dashboard_extras_loaded": False,
                    "calendar": {"term": "2026-2027-1", "weeks": [], "date_to_week": {}},
                },
                "exams": {"term": "2026-2027-1", "exams": [], "in_class_exams": []},
                "summary": {},
            })
            for key in ("timetable_current", "timetable_2026-2027-1"):
                snap = store.load("24demo", key)
                assert len(snap["selected_courses"]) == 2
                assert snap["selected_courses_loaded"] is True
                assert len(snap["lab_courses"]) == 1
                assert len(snap["changes"]) == 1
                assert snap["courses"][0]["qr_url"] == "/qr?id=1"
            assert len(plg._jw_cache["timetable"]["selected_courses"]) == 2
            assert plg._jw_cache["timetable"]["courses"][0]["qr_url"] == "/qr?id=1"

            # 2. 预热返回最新 3 门已选课程 -> 覆盖为 3 门，同时仍保留实验课/调停课/二维码
            plg._warmup_jw_summary()
            _nm, _fn, cb2 = captured.pop()
            cb2({
                "term": "2026-2027-1",
                "timetable": {
                    "term": "2026-2027-1",
                    "terms": [("2026-2027-1", "2026年秋季学期")],
                    "current_week": 1,
                    "courses": [{"course_name": "结构力学I", "class_group": "G1", "qr_url": ""}],
                    "lab_courses": [],
                    "lab_courses_loaded": False,
                    "changes": [],
                    "changes_loaded": False,
                    "selected_courses": [
                        {"course_code": "CIV2014A", "course_name": "结构力学I"},
                        {"course_code": "GEN001", "course_name": "通识课"},
                        {"course_code": "NEW001", "course_name": "新选课"},
                    ],
                    "selected_courses_loaded": True,
                    "dashboard_extras_loaded": False,
                    "calendar": {"term": "2026-2027-1", "weeks": [], "date_to_week": {}},
                },
                "exams": {"term": "2026-2027-1", "exams": [], "in_class_exams": []},
                "summary": {},
            })
            for key in ("timetable_current", "timetable_2026-2027-1"):
                snap = store.load("24demo", key)
                assert len(snap["selected_courses"]) == 3
                assert snap["selected_courses_loaded"] is True
                assert len(snap["lab_courses"]) == 1
                assert len(snap["changes"]) == 1
                assert snap["courses"][0]["qr_url"] == "/qr?id=1"
            assert len(plg._jw_cache["timetable"]["selected_courses"]) == 3


def test_jw_page_widget_heals_poisoned_selected_cache_and_term_switch_isolation(qapp):
    """旧版写坏的空 selected_courses 缓存自动补拉修复；权威空学期不重复补拉；切学期在途补拉不串 UI。"""
    def _course(name: str) -> dict:
        return {
            "kind": "theory",
            "course_name": name,
            "teacher": "刘示例",
            "room": "A101",
            "weekday": 1,
            "big_period": 0,
            "weeks": [1],
            "sections": [1, 2],
            "section_label": "01-02节",
            "start_time": "08:00",
            "end_time": "09:40",
            "time_range": "08:00-09:40",
            "week_sec_raw": "1(周)[01-02节]",
            "online_info": "",
            "qr_url": "",
        }

    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")

        poisoned = {
            "term": "2026-2027-1",
            "terms": [("2026-2027-1", "2026年秋季学期"), ("2025-2026-2", "2026年春季学期")],
            "current_week": 1,
            "courses": [_course("结构力学I")],
            "lab_courses": [],
            "selected_courses": [],  # 模拟旧版预热写入的空列表（无 selected_courses_loaded）
            "remarks": [],
            "no_schedule_courses": [],
            "changes": [],
            "calendar": {"term": "2026-2027-1", "weeks": [], "date_to_week": {}},
        }
        store.save("24demo", "timetable_current", poisoned)
        store.save("24demo", "timetable_2026-2027-1", poisoned)

        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}

        captured = []

        def _capture_bg(fn, name, cb=None, log_level=None):
            captured.append((name, fn, cb))

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", _capture_bg):
            # 1. 打开被写坏缓存 -> 自动识别并静默触发 jw_selected_backfill，按钮不显示误导性的 (0)
            page = jw_module.JwPageWidget(fake_plugin)
            try:
                page.on_activated()
                assert page._selected_needs_backfill is True
                assert "(0)" not in page.btnTtSelected.text()
                assert "加载中" in page.btnTtSelected.text()
                assert [c[0] for c in captured] == ["jw_selected_backfill"]

                _nm, _fn, cb = captured.pop()
                cb([
                    {"course_code": "CIV2014A", "course_name": "结构力学I", "teacher": "刘示例", "hours": "64", "credit": "4"},
                    {"course_code": "GEN001", "course_name": "通识课", "teacher": "李示例", "hours": "32", "credit": "2"},
                ])
                assert page._selected_needs_backfill is False
                assert page.btnTtSelected.text() == "已选课程 (2)"
                assert page.tableSelected.rowCount() == 2
                for key in ("timetable_current", "timetable_2026-2027-1"):
                    snap = store.load("24demo", key)
                    assert snap["selected_courses_loaded"] is True
                    assert len(snap["selected_courses"]) == 2
            finally:
                page.dispose()
                page.close()

            # 2. 新建 JwPageWidget 打开已修复缓存 -> 零 jw_selected_backfill 补拉直接显示 2 门
            captured.clear()
            page2 = jw_module.JwPageWidget(fake_plugin)
            try:
                page2.on_activated()
                assert "jw_selected_backfill" not in [c[0] for c in captured]
                assert page2.btnTtSelected.text() == "已选课程 (2)"
                assert page2.tableSelected.rowCount() == 2
            finally:
                page2.dispose()
                page2.close()

            # 3. 权威空学期（selected_courses_loaded=True, selected_courses=[]）不重复触发补拉
            store.save("24demo", "timetable_current", {
                **poisoned,
                "selected_courses": [],
                "selected_courses_loaded": True,
            })
            store.save("24demo", "timetable_2026-2027-1", {
                **poisoned,
                "selected_courses": [],
                "selected_courses_loaded": True,
            })
            captured.clear()
            page3 = jw_module.JwPageWidget(fake_plugin)
            try:
                page3.on_activated()
                assert page3._selected_needs_backfill is False
                assert [c[0] for c in captured] == []
                assert page3.btnTtSelected.text() == "已选课程 (0)"
            finally:
                page3.dispose()
                page3.close()

            # 4. 补拉在途切换学期 -> 旧学期回调不污染新学期 UI，同时正确落盘到旧学期缓存
            store.save("24demo", "timetable_current", poisoned)
            store.save("24demo", "timetable_2026-2027-1", poisoned)
            store.save("24demo", "timetable_2025-2026-2", {
                "term": "2025-2026-2",
                "terms": [("2026-2027-1", "2026年秋季学期"), ("2025-2026-2", "2026年春季学期")],
                "current_week": 1,
                "courses": [_course("旧学期课程")],
                "lab_courses": [],
                "selected_courses": [{"course_code": "OLD101", "course_name": "旧学期课程", "teacher": "王示例", "hours": "32", "credit": "2"}],
                "selected_courses_loaded": True,
                "remarks": [],
                "no_schedule_courses": [],
                "changes": [],
                "calendar": {"term": "2025-2026-2", "weeks": [], "date_to_week": {}},
            })
            captured.clear()
            page4 = jw_module.JwPageWidget(fake_plugin)
            try:
                page4.on_activated()
                assert len(captured) == 1 and captured[0][0] == "jw_selected_backfill"
                _nm, _fn, cb_old = captured.pop()

                # 切换到已有 1 门已选课程的 2025-2026-2
                page4._load_timetable(term="2025-2026-2", force=False)
                assert page4._tt_data["term"] == "2025-2026-2"
                assert page4.btnTtSelected.text() == "已选课程 (1)"
                assert page4.tableSelected.rowCount() == 1
                assert page4.tableSelected.item(0, 0).text() == "OLD101"

                # 2026-2027-1 补拉迟到完成：不污染当前 UI，但落盘到 2026-2027-1 与 timetable_current
                cb_old([
                    {"course_code": "CIV2014A", "course_name": "结构力学I", "teacher": "刘示例", "hours": "64", "credit": "4"},
                    {"course_code": "GEN001", "course_name": "通识课", "teacher": "李示例", "hours": "32", "credit": "2"},
                ])
                assert page4._tt_data["term"] == "2025-2026-2"
                assert page4.btnTtSelected.text() == "已选课程 (1)"
                assert page4.tableSelected.rowCount() == 1
                assert page4.tableSelected.item(0, 0).text() == "OLD101"
                for key in ("timetable_current", "timetable_2026-2027-1"):
                    snap = store.load("24demo", key)
                    assert snap["term"] == "2026-2027-1"
                    assert snap["selected_courses_loaded"] is True
                    assert len(snap["selected_courses"]) == 2
                assert store.load("24demo", "timetable_2025-2026-2")["selected_courses"][0]["course_code"] == "OLD101"
            finally:
                page4.dispose()
                page4.close()


def test_catalog_sync_refresh_breakpoint_and_early_cancel(qapp):
    def _make_page(store):
        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}
        page = jw_module.JwPageWidget(fake_plugin)
        page._toast = MagicMock()
        return page, fake_plugin

    def _run_bg_sync(fn, _name, done_cb):
        try:
            res = fn()
        except Exception as exc:
            res = exc
        if callable(done_cb):
            done_cb(res)

    # 1. 全量缓存后再次点击刷新：不重复累加 pending_items，区分刷新进度与已缓存门数
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        seed = [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(1, 26)]
        store.merge_course_catalog_items(
            seed,
            sync_state={"next_page": 1, "total_pages": 5, "total_count": 25, "complete": True},
        )
        labels: list[str] = []

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", _run_bg_sync):
            page, fake_plugin = _make_page(store)
            try:
                page.on_activated()

                def fake_refresh(_user, _pwd, *, start_page=1, on_page=None, cancel_event=None):
                    assert start_page == 1
                    assert "刷新" in page.lblCatalogSync.text()
                    pages = [
                        [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(1, 6)],
                        [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(6, 11)],
                        [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(11, 16)],
                        [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(16, 21)],
                        [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(21, 25)] + [{"code": "C026", "name": "新课26"}],
                    ]
                    for idx, batch in enumerate(pages, start=1):
                        on_page(idx, 5, 25, batch)
                        qapp.processEvents()
                        labels.append(page.lblCatalogSync.text())
                    return {
                        "cancelled": False,
                        "complete": True,
                        "last_page": 5,
                        "next_page": 1,
                        "total_pages": 5,
                        "total_count": 25,
                        "pages_done": 5,
                        "fetched_items": 25,
                    }

                fake_plugin.jw_client.sync_course_catalog_pages.side_effect = fake_refresh
                page._start_full_catalog_sync()

                for idx, expected_synced in enumerate((5, 10, 15, 20), start=1):
                    lbl = labels[idx - 1]
                    assert "刷新" in lbl
                    assert f"第 {idx} / 5 页" in lbl
                    assert f"约 {expected_synced} / 25 门" in lbl
                    assert "已缓存 25 门" in lbl
                assert "刷新" in labels[4]
                assert "第 5 / 5 页" in labels[4]
                assert "约 25 / 25 门" in labels[4]
                assert "已缓存 26 门" in labels[4]

                final_cat = store.load_course_catalog()
                assert len(final_cat["courses"]) == 26
                assert final_cat["sync_state"]["complete"] is True
                assert "26" in page.btnCatalogSync.text()
            finally:
                page.dispose()
                page.close()

    # 2. 断点续传：初始进度条保持断点比例，续传页数与课程数不重复累加
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        store.merge_course_catalog_items(
            [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(1, 11)],
            sync_state={"next_page": 3, "total_pages": 5, "total_count": 25, "complete": False},
        )
        seen_label = []

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", _run_bg_sync):
            page, fake_plugin = _make_page(store)
            try:
                page.on_activated()

                def fake_resume(_user, _pwd, *, start_page=1, on_page=None, cancel_event=None):
                    assert start_page == 3
                    assert page.progCatalogSync.value() == 40
                    assert "继续" in page.lblCatalogSync.text()
                    on_page(3, 5, 25, [{"code": f"C{i:03d}", "name": f"课程{i}"} for i in range(11, 16)])
                    qapp.processEvents()
                    seen_label.append(page.lblCatalogSync.text())
                    return {
                        "cancelled": True,
                        "complete": False,
                        "last_page": 3,
                        "next_page": 4,
                        "total_pages": 5,
                        "total_count": 25,
                        "pages_done": 1,
                        "fetched_items": 5,
                    }

                fake_plugin.jw_client.sync_course_catalog_pages.side_effect = fake_resume
                page._start_full_catalog_sync()

                assert len(seen_label) == 1
                assert "同步" in seen_label[0]
                assert "第 3 / 5 页" in seen_label[0]
                assert "约 15 / 25 门" in seen_label[0]
                ss = store.load_course_catalog()["sync_state"]
                assert ss["next_page"] == 4
                assert ss["total_pages"] == 5
                assert ss["total_count"] == 25
                assert ss["complete"] is False
            finally:
                page.dispose()
                page.close()

    # 3. 首页完成前取消：保留原有 sync_state，且取消后迟到的进度信号不覆盖停止提示
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        store.merge_course_catalog_items(
            [{"code": "C001", "name": "课程1"}, {"code": "C002", "name": "课程2"}],
            sync_state={"next_page": 1, "total_pages": 538, "total_count": 5912, "complete": True},
        )

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", _run_bg_sync):
            page, fake_plugin = _make_page(store)
            try:
                page.on_activated()

                def fake_cancel(_user, _pwd, *, start_page=1, on_page=None, cancel_event=None):
                    page._cancel_catalog_sync()
                    stop_text = page.lblCatalogSync.text()
                    page._catalog_sync_progress.emit(1, 538, 5912, 11, 2)
                    qapp.processEvents()
                    assert page.lblCatalogSync.text() == stop_text
                    return {
                        "cancelled": True,
                        "complete": False,
                        "last_page": 0,
                        "next_page": 1,
                        "total_pages": 0,
                        "total_count": 0,
                        "pages_done": 0,
                        "fetched_items": 0,
                    }

                fake_plugin.jw_client.sync_course_catalog_pages.side_effect = fake_cancel
                page._start_full_catalog_sync()

                ss = store.load_course_catalog()["sync_state"]
                assert ss["complete"] is True
                assert ss["total_pages"] == 538
                assert ss["total_count"] == 5912
            finally:
                page.dispose()
                page.close()


def test_snapshot_store_split_locks_async_write_and_index_cache():
    """验证分锁隔离（目录 I/O 持锁不阻塞已缓存读取）、异步落盘 + flush 以及课程库索引缓存。"""
    import threading
    import time

    with tempfile.TemporaryDirectory() as td:
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        assert store.save("24demo", "timetable_current", {"term": "2026-2027-1", "courses": []}, async_write=True) is True
        # 未等待落盘前立即可从内存读取
        assert store.load("24demo", "timetable_current")["term"] == "2026-2027-1"
        assert store.flush(timeout=2.0) is True
        assert store._file_path("24demo", "timetable_current").is_file()

        store.merge_course_catalog_items([
            {"code": "CIV2014A", "name": "结构力学I", "assess": "考试"},
            {"code": "GEN001", "name": "通识课", "assess": "考查"},
        ], async_write=True)
        by_code, by_name = store.get_catalog_indices()
        assert "CIV2014A" in by_code and "结构力学I" in by_name
        assert store.flush(timeout=2.0) is True

        # 模拟后台线程长期持有 _catalog_io_lock，主线程已缓存读必须立即返回
        acquired = threading.Event()
        release = threading.Event()

        def _hold_lock():
            with store._catalog_io_lock:
                acquired.set()
                release.wait(timeout=3.0)

        t = threading.Thread(target=_hold_lock, daemon=True)
        t.start()
        assert acquired.wait(timeout=1.0)
        try:
            t0 = time.perf_counter()
            assert store.load("24demo", "timetable_current")["term"] == "2026-2027-1"
            cat = store.load_course_catalog()
            assert len(cat["courses"]) == 2
            idx2 = store.get_catalog_indices()
            assert idx2[0] is by_code
            assert (time.perf_counter() - t0) < 0.2
        finally:
            release.set()
            t.join(timeout=2.0)


def test_jw_page_lazy_subpages_and_deferred_progress_tables(qapp):
    """验证教务页子页按需懒构建、_apply_progress_data 不渲染隐藏 tablePlan 及补齐节流。"""
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "assistant.toml"
        cfg_path.write_text("[jw]\npoll_minutes = 0\nprivacy_hidden = false\n", encoding="utf-8")
        store = jw_client.JwSnapshotStore(base_dir=Path(td) / "cache")
        store.save("24demo", "progress", {
            "source": "topyfajd",
            "title": "培养方案学业进度",
            "required_total": 100.0,
            "earned_total": 50.0,
            "in_progress_total": 10.0,
            "remaining_total": 40.0,
            "categories": [{
                "name": "专业必修",
                "status": "未完成",
                "required": 10.0,
                "earned": 4.0,
                "in_progress": 0.0,
                "remaining": 6.0,
                "courses": [{"code": "C1", "name": "课程1", "credit": 2.0, "status": "未修读"}],
            }],
            "general_edu": [{"name": "通识", "required": 2.0, "earned": 0.0, "in_progress": 0.0, "remaining": 2.0, "courses": [{"code": "G1", "name": "通识1", "credit": 2.0, "status": "未修读"}]}],
            "outside_college": {"required": 0, "earned": 0, "in_progress": 0, "remaining": 0, "courses": []},
            "plan": [{"term": "2026秋", "code": "P1", "name": "计划1", "dept": "工学院", "credit": "2", "hours": "32"}],
        })

        fake_plugin = MagicMock()
        fake_plugin.api = MagicMock()
        fake_plugin.api.logger = MagicMock()
        fake_plugin.sdk = MagicMock()
        fake_plugin.jw_store = store
        fake_plugin.jw_client = MagicMock()
        fake_plugin.get_current_account.return_value = {"name": "24demo", "pwd": "pwd"}

        with patch.object(jw_client, "PLUGIN_CFG", cfg_path), \
             patch("stu_assistant_core.jw_module.run_bg", lambda *a, **kw: None):
            page = jw_module.JwPageWidget(fake_plugin)
            try:
                assert page._built_subs == {"timetable"}
                assert "grades" not in page._built_subs
                assert "exams" not in page._built_subs
                assert "progress" not in page._built_subs

                # 切入学业进度后仅构建 progress，且仅渲染当前可见的课程体系子表（不提前渲染隐藏 plan/general）
                page.switch_to_tab("progress")
                assert "progress" in page._built_subs
                assert "grades" not in page._built_subs
                assert "exams" not in page._built_subs
                assert page.tableProgCourses.rowCount() == 1
                assert page.tableProgGenCourses.rowCount() == 0
                assert page.tablePlan.rowCount() == 0

                # 切到通识与执行计划时按需渲染
                page._set_progress_mode("general")
                assert page.tableProgGenCourses.rowCount() == 1
                assert page.tablePlan.rowCount() == 0
                page._set_progress_mode("plan")
                assert page.tablePlan.rowCount() == 1

                # 验证 _on_catalog_enrich_tick 节流合并：多次 emit 仅触发 1 次 _flush_catalog_enrich_ui
                with patch.object(page, "_flush_catalog_enrich_ui") as m_flush:
                    page._enrich_refresh_timer.setInterval(20)
                    for _ in range(5):
                        page._on_catalog_enrich_tick()
                    assert m_flush.call_count == 0
                    import time
                    deadline = time.monotonic() + 0.5
                    while time.monotonic() < deadline and m_flush.call_count == 0:
                        qapp.processEvents()
                        time.sleep(0.01)
                    assert m_flush.call_count == 1
            finally:
                page.dispose()
                page.close()

