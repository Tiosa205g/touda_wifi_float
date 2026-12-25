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
