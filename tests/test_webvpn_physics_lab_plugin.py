"""大物实验助手附属插件与解析器单元测试。"""

import base64
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import requests
from PySide6.QtWidgets import QApplication

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _app():
    return QApplication.instance() or QApplication([])


def _load_physics_module():
    from src.plugin_manager import discover_plugins

    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    rec = next((r for r in recs if r["id"] == "WebVPN代理/physics_lab"), None)
    assert rec is not None and rec["cls"] is not None, f"未发现附属插件: {rec}"
    return rec["module"], rec["cls"]


# 最小合法 1x1 JPEG 与 1x1 PNG Base64
_TINY_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////"
    "////////////wgALCAABAAEBAREA/8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPxA="
)
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

_SAMPLE_PAPER_XML = f"""<Paper>
  <Title>
    <PaperID />
    <PaperName>示波器实验-3</PaperName>
    <CreaterID>xhcai</CreaterID>
    <Creater>蔡旭红</Creater>
    <CreateTime>2020-09-18 08:49:21</CreateTime>
    <FullScore>100</FullScore>
  </Title>
  <Content>
    <Question Type="BL">
      <QuestionID>944</QuestionID>
      <Describe>
        <DOC>
          <Paragraph>
            <Inline Type="Run" Text="填写示波器测信号时的操作顺序" />
            <Inline Type="Run" Text="【1】" />
            <Inline Type="Run" Text="【2】" />
          </Paragraph>
        </DOC>
      </Describe>
      <StdAnswer>D;C;A;B</StdAnswer>
      <TotalScore>10</TotalScore>
    </Question>
    <Question Type="TF">
      <QuestionID>1289</QuestionID>
      <Describe>
        <DOC>
          <Paragraph>
            <Inline Type="Run" Text="在李萨如图形的测量中，接入Y1输入端的信号被认为是Y信号。" />
          </Paragraph>
        </DOC>
      </Describe>
      <StdAnswer>错误</StdAnswer>
      <TotalScore>10</TotalScore>
    </Question>
    <Question Type="SS">
      <QuestionID>1287</QuestionID>
      <Describe>
        <DOC>
          <Paragraph>
            <Inline Type="Run" Text="李萨如图形如图所示，若fx=1200 Hz，则fy= (  )" />
          </Paragraph>
          <Paragraph>
            <Inline Type="Run" Text="{' ' * 95}" />
            <Inline Type="Image" ImageWidth="112" ImageHeight="123" ImageSource="ImageData:0" />
          </Paragraph>
          <ImageCollection>
            <ImageData Key="0"><![CDATA[{_TINY_JPEG_B64}]]></ImageData>
          </ImageCollection>
        </DOC>
      </Describe>
      <AChoice>
        <DOC>
          <Paragraph><Inline Type="Run" Text="1200 Hz" /></Paragraph>
        </DOC>
      </AChoice>
      <CChoice>
        <DOC>
          <Paragraph>
            <Inline Type="Run" Text="400 Hz" />
            <Inline Type="Image" ImageWidth="40" ImageHeight="40" ImageSource="ImageData:0" />
          </Paragraph>
          <ImageCollection>
            <ImageData Key="0"><![CDATA[{_TINY_PNG_B64}]]></ImageData>
          </ImageCollection>
        </DOC>
      </CChoice>
      <StdAnswer>C</StdAnswer>
      <TotalScore>10</TotalScore>
    </Question>
  </Content>
</Paper>"""


def test_subplugin_discovery_ordering_and_no_menu():
    """附属插件紧跟主插件排序，带正确元数据，且不实现 get_menu()。"""
    from src.plugin_manager import Manager, _peek_plugin_parent_id_static, discover_plugins

    recs = discover_plugins(str(REPO_ROOT / "plugins"))
    phys_rec = next(r for r in recs if r["id"] == "WebVPN代理/physics_lab")
    assert _peek_plugin_parent_id_static(phys_rec) == "WebVPN代理"
    assert not hasattr(phys_rec["cls"], "get_menu"), "附属插件不应实现 get_menu()"

    mgr = object.__new__(Manager)
    parent_rec = next(r for r in recs if r["id"] == "WebVPN代理")
    mgr._registry = {
        "WebVPN代理/physics_lab": phys_rec,
        "WebVPN代理": parent_rec,
    }
    mgr._parent_ids = {
        "WebVPN代理/physics_lab": "WebVPN代理",
        "WebVPN代理": "",
    }
    p_obj = MagicMock()
    c_obj = MagicMock()
    c_obj.get_parent_id.return_value = "WebVPN代理"
    mgr.plugins = [
        {"id": "WebVPN代理", "name": "WebVPN全局代理", "description": "parent", "object": p_obj},
        {"id": "WebVPN代理/physics_lab", "name": "大物实验助手", "description": "child", "object": c_obj},
    ]
    mgr._disabled_meta = {}
    mgr._errors = {}

    entries = mgr.get_plugin_entries()
    assert [e["id"] for e in entries] == ["WebVPN代理", "WebVPN代理/physics_lab"]
    child = entries[1]
    assert child["is_subplugin"] is True
    assert child["parent_id"] == "WebVPN代理"
    assert child["parent_state"] == "enabled"


def test_parser_sample_and_edge_cases():
    """验证样本 XML、选项图片、多种多选格式、长文本保留、异常类型与 GB18030 解码。"""
    _load_physics_module()
    from physics_lab_core.parser import (
        decode_response_bytes,
        parse_paper_xml,
        render_paper_html,
    )

    paper = parse_paper_xml(_SAMPLE_PAPER_XML, captured_at="16:25:00")
    assert paper.paper_name == "示波器实验-3"
    assert len(paper.questions) == 3
    assert paper.total_images == 2  # 题干 JPEG + 选项 C PNG

    ss_q = next(q for q in paper.questions if q.q_type == "SS")
    assert "李萨如图形" in ss_q.stem.plain_text
    assert " " * 10 not in ss_q.stem.plain_text
    assert ss_q.stem.image_count == 1
    assert len(ss_q.choice_answers) == 1
    assert ss_q.choice_answers[0].letter == "C"
    assert "400 Hz" in ss_q.choice_answers[0].content.plain_text
    assert ss_q.choice_answers[0].content.image_count == 1

    # 渲染：完整模式 / 仅看答案模式 / 关键词过滤
    full_html, shown_f, total_f = render_paper_html(paper, compact=False)
    assert shown_f == 3 and total_f == 3
    assert "data:image/jpeg;base64," in full_html
    assert "data:image/png;base64," in full_html
    assert "李萨如图形如图所示" in full_html

    compact_html, shown_c, _ = render_paper_html(paper, compact=True)
    assert shown_c == 3
    assert "李萨如图形如图所示" not in compact_html
    assert "400 Hz" in compact_html
    assert "data:image/png;base64," in compact_html

    filtered_html, shown_k, total_k = render_paper_html(paper, compact=False, keyword="400")
    assert shown_k == 1 and total_k == 3
    assert "1287" in filtered_html

    # 多选题兼容 "AC" 与 "A; C"，长文本 (>100 字符) 不丢弃，<StdAnswer><DOC>，未知题型 OTHER
    long_text = "这是一段超过一百个字符的有意义实验步骤说明文本，" * 6
    assert len(long_text) > 100
    synth_xml = f"""<Paper><Title><PaperName>综合测试</PaperName></Title><Content>
      <Question Type="MS">
        <QuestionID>201</QuestionID>
        <Describe><DOC><Paragraph><Inline Type="Run" Text="{long_text}" /></Paragraph></DOC></Describe>
        <AChoice><DOC><Paragraph><Inline Type="Image" ImageSource="ImageData:0" /></Paragraph>
          <ImageCollection><ImageData Key="0">{_TINY_PNG_B64}</ImageData></ImageCollection></DOC></AChoice>
        <CChoice><DOC><Paragraph><Inline Type="Run" Text="选项C文本" /></Paragraph></DOC></CChoice>
        <StdAnswer>A; C</StdAnswer>
      </Question>
      <Question Type="MS">
        <QuestionID>202</QuestionID>
        <Describe><DOC><Paragraph><Inline Type="Run" Text="紧凑多选" /></Paragraph></DOC></Describe>
        <AChoice><DOC><Paragraph><Inline Type="Run" Text="A内容" /></Paragraph></DOC></AChoice>
        <BChoice><DOC><Paragraph><Inline Type="Run" Text="B内容" /></Paragraph></DOC></BChoice>
        <StdAnswer>AB</StdAnswer>
      </Question>
      <Question Type="SA">
        <QuestionID>301</QuestionID>
        <Describe><DOC><Paragraph><Inline Type="Run" Text="简答题" /></Paragraph></DOC></Describe>
        <StdAnswer><DOC><Paragraph><Inline Type="Run" Text="富文本标准答案" /></Paragraph></DOC></StdAnswer>
      </Question>
    </Content></Paper>"""
    p2 = parse_paper_xml(synth_xml)
    ms1 = next(q for q in p2.questions if q.question_id == "201")
    assert long_text.strip() in ms1.stem.plain_text
    assert [c.letter for c in ms1.choice_answers] == ["A", "C"]
    assert ms1.choice_answers[0].content.image_count == 1

    ms2 = next(q for q in p2.questions if q.question_id == "202")
    assert [c.letter for c in ms2.choice_answers] == ["A", "B"]

    sa = next(q for q in p2.questions if q.question_id == "301")
    assert sa.q_type == "OTHER"
    assert sa.answer_rich is not None and "富文本标准答案" in sa.answer_rich.plain_text

    # 损坏 XML 恢复 + GB18030 解码回退
    gb_bytes = "<Paper><Title><PaperName>示波器</PaperName></Title><Content>".encode("gb18030")
    decoded = decode_response_bytes(gb_bytes, "text/xml")
    assert "示波器" in decoded
    recovered = parse_paper_xml(decoded)
    assert recovered.paper_name == "示波器"


def test_parse_report_score_json():
    """验证实验报告分数 JSON 解析（含 BOM、前导空白与非分数忽略）。"""
    _load_physics_module()
    from physics_lab_core.parser import parse_report_score_json

    s1 = parse_report_score_json('{"Score":95}', captured_at="16:30:00")
    assert s1 is not None and s1.score_text == "95"

    s2 = parse_report_score_json('\ufeff  \r\n{"Score": 88.5, "Msg": "ok"}')
    assert s2 is not None and s2.score_text == "88.5"
    assert s2.raw_data.get("Msg") == "ok"

    assert parse_report_score_json('{"ExamID": 123, "UsePapers": "1"}') is None
    assert parse_report_score_json("not json") is None


def test_plugin_tap_lifecycle_memory_only_and_dialog(tmp_path):
    """验证 Tap 注册/回调/仅内存保留/禁用注销及窗口交互。"""
    app = _app()
    mod, cls = _load_physics_module()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "physics_lab.toml"

    ctrl_state = {
        "registered": None,
        "unregistered": [],
        "tokens": [],
    }

    class CtrlHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/status":
                subs = []
                reg = ctrl_state["registered"]
                if reg:
                    hosts = sorted({h for r in reg.get("rules", []) for h in r.get("hosts", [])})
                    subs.append({
                        "id": reg["id"],
                        "enabled": reg["enabled"],
                        "direct_intercept": reg["direct_intercept"],
                        "allow_lan": reg["allow_lan"],
                        "hosts": hosts,
                        "event_count": 1,
                        "last_error": "",
                    })
                raw = json.dumps({"tap": {"enabled": bool(subs), "count": len(subs), "subscribers": subs}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            ctrl_state["tokens"].append(self.headers.get("X-Control-Token"))
            if self.path == "/tap/register":
                ctrl_state["registered"] = body
                raw = json.dumps({"ok": True, "tap": {"enabled": True, "count": 1, "subscribers": [{
                    "id": body["id"],
                    "enabled": True,
                    "direct_intercept": body["direct_intercept"],
                    "allow_lan": body["allow_lan"],
                    "hosts": sorted({h for r in body["rules"] for h in r["hosts"]}),
                    "event_count": 0,
                    "last_error": "",
                }]}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(raw)
                return
            if self.path == "/tap/unregister":
                ctrl_state["unregistered"].append(body.get("id"))
                ctrl_state["registered"] = None
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), CtrlHandler)
    ctrl_port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    try:
        parent_plg = MagicMock()
        parent_plg.get_control_info.return_value = {
            "control_port": ctrl_port,
            "proxy_port": 18118,
            "control_token": "parent-secret-tok",
            "daemon_running": True,
            "stop_requested": False,
        }

        api = MagicMock()
        api.get_plugin.side_effect = lambda pid: parent_plg if pid == "WebVPN代理" else None
        api.logger = MagicMock()

        plg = cls()
        assert plg.start(api) is True
        plg.auto_popup = False  # 测试中关闭自动弹窗，随后显式测试弹窗
        plg._sync_tick_bg()

        reg = ctrl_state["registered"]
        assert reg is not None
        assert reg["id"] == "physics_lab"
        assert reg["callback_url"].startswith("http://127.0.0.1:")
        assert {r["id"] for r in reg["rules"]} == {"paper_xml", "report_score"}
        assert "parent-secret-tok" in ctrl_state["tokens"]

        # 通过真实本地回调端口推送 XML 与 Score
        cb_url = reg["callback_url"]
        cb_tok = reg["callback_token"]
        xml_b64 = base64.b64encode(_SAMPLE_PAPER_XML.encode("utf-8")).decode("ascii")
        score_b64 = base64.b64encode(b'{"Score":92}').decode("ascii")
        score_b64_2 = base64.b64encode(b'{"Score":98}').decode("ascii")

        r1 = requests.post(
            cb_url,
            json={"rule_id": "paper_xml", "content_type": "text/xml", "url": "http://192.168.70.28:7102/ExamYuXIAPI/FindPaperContentByPaperID", "body_b64": xml_b64},
            headers={"X-Control-Token": cb_tok},
            timeout=3,
        )
        assert r1.status_code == 200
        r2 = requests.post(
            cb_url,
            json={"rule_id": "report_score", "content_type": "application/json", "body_b64": score_b64},
            headers={"X-Control-Token": cb_tok},
            timeout=3,
        )
        assert r2.status_code == 200
        r3 = requests.post(
            cb_url,
            json={"rule_id": "report_score", "content_type": "application/json", "body_b64": score_b64_2},
            headers={"X-Control-Token": cb_tok},
            timeout=3,
        )
        assert r3.status_code == 200

        for _ in range(20):
            app.processEvents()
            if plg.get_latest_paper() is not None and plg.get_latest_score() is not None and plg.get_latest_score().score_text == "98":
                break
            time.sleep(0.05)

        assert plg.get_latest_paper() is not None
        assert plg.get_latest_paper().paper_name == "示波器实验-3"
        assert plg.get_latest_score() is not None
        assert plg.get_latest_score().score_text == "98"  # 仅保留最新一条

        # 未落盘检查：目录中不应生成除 config.toml 外的历史数据文件
        files = [p.name for p in tmp_path.iterdir()]
        assert files == ["physics_lab.toml"]

        # 窗口冒烟测试：渲染、仅看答案切换、搜索、置顶、清空、关闭
        plg.open_window()
        app.processEvents()
        dlg = plg._dialog
        assert dlg is not None
        assert "98 分" in dlg.lblScoreBadge.text()
        assert "示波器实验-3" in dlg.lblPaperMeta.text()

        dlg.swCompact.setChecked(True)
        app.processEvents()
        assert "400 Hz" in dlg.answerView.toPlainText()

        dlg.editSearch.setText("Y1")
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            app.processEvents()
            if "显示 1/3 题" in dlg.lblPaperMeta.text():
                break
            time.sleep(0.02)
        assert "显示 1/3 题" in dlg.lblPaperMeta.text()

        dlg.btnPin.setChecked(True)
        app.processEvents()
        assert dlg._pinned is True
        dlg.btnPin.setChecked(False)
        app.processEvents()
        assert dlg._pinned is False

        dlg._on_clear_clicked()
        app.processEvents()
        assert plg.get_latest_paper() is None
        assert plg.get_latest_score() is None
        dlg.close()
        app.processEvents()

        # 父插件禁用通知注销并清空内存
        plg.on_parent_state_changed("WebVPN代理", False)
        time.sleep(0.2)
        assert "physics_lab" in ctrl_state["unregistered"]

        plg.on_disable()
        time.sleep(0.2)
    finally:
        srv.shutdown()
        srv.server_close()
        mod.PLUGIN_CFG = old_cfg


def test_render_paper_rich_cid_attachments():
    """验证 render_paper_rich 输出 cid: 图片引用及预解码 bytes 附件并可被 RichHtmlBrowser 加载。"""
    app = _app()
    _load_physics_module()
    from physics_lab_core.parser import parse_paper_xml, render_paper_rich
    from plugin_sdk import RichHtmlBrowser

    paper = parse_paper_xml(_SAMPLE_PAPER_XML, captured_at="16:40:00")
    html_str, attachments, shown, total = render_paper_rich(paper, compact=False)
    assert shown == 3 and total == 3
    assert "cid:phys-img-0" in html_str
    assert "cid:phys-img-1" in html_str
    assert "data:image/" not in html_str
    assert len(attachments) == 2
    # _render_paper_internal 先渲染选项答案（PNG）再渲染题干（JPEG）
    assert attachments[0]["data"].startswith(b"\x89PNG\r\n\x1a\n")
    assert attachments[1]["data"].startswith(b"\xff\xd8\xff")

    browser = RichHtmlBrowser(bg_name="test_phys")
    browser.show_content(html_str, attachments=attachments)
    app.processEvents()
    assert browser._lookup_res("phys-img-0") == attachments[0]["data"]
    assert browser._lookup_res("phys-img-1") == attachments[1]["data"]
    assert "李萨如图形" in browser.toPlainText()
    assert "400 Hz" in browser.toPlainText()
    browser.release_resources()
    browser.deleteLater()


def test_dialog_layout_no_clipping_or_overflow(tmp_path):
    """在默认与窄窗口尺寸下切换双标签页，确保无控件越界裁切且换行文本高度充足。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtWidgets import QLabel, QScrollArea, QWidget

    app = _app()
    mod, cls = _load_physics_module()
    from physics_lab_core.parser import parse_paper_xml, parse_report_score_json
    from physics_lab_core.ui_dialog import PhysicsLabDialog

    plg = cls()
    plg.api = MagicMock()
    plg.api.logger = MagicMock()
    plg.target_hosts = ["192.168.70.28", "lab.stu.edu.cn"]
    plg.direct_mode_intercept = True
    plg.auto_popup = True
    plg.allow_lan = False
    paper = parse_paper_xml(_SAMPLE_PAPER_XML, captured_at="16:45:00")
    score = parse_report_score_json('{"Score": 96, "Msg": "自动评分完成，实验数据完整"}', captured_at="16:46:00")
    plg.get_status_snapshot = lambda: {
        "state": "listening",
        "target_hosts": list(plg.target_hosts),
        "direct_mode_intercept": True,
        "auto_popup": True,
        "allow_lan": False,
        "event_count": 12,
        "last_result": "",
        "last_error": "",
    }
    plg.fetch_status_snapshot = plg.get_status_snapshot
    plg.is_daemon_known_running = lambda: False
    plg.get_latest_paper = lambda: paper
    plg.get_latest_score = lambda: score

    def _assert_layout_clean(size, case_label=""):
        prefix = f"{case_label} " if case_label else ""
        dlg.resize(*size)
        for tab in ("viewer", "settings"):
            dlg._switch_tab(tab)
            dlg.layout().activate()
            app.processEvents()
            app.processEvents()

            for w in dlg.findChildren(QWidget):
                if not w.isVisible():
                    continue
                cls_name = type(w).__name__
                if cls_name == "Indicator":
                    continue
                p = w.parentWidget()
                if p is None:
                    continue
                # 滚动区内容部件允许高度大于视口，但不允许横向溢出
                if isinstance(p.parentWidget(), QScrollArea) and p.objectName() == "qt_scrollarea_viewport":
                    g = w.geometry()
                    assert g.right() <= p.width() + 2, f"{prefix}{tab} {size} scroll child horizontal overflow: {cls_name} {g} vs {p.size()}"
                    continue
                g = w.geometry()
                assert g.right() <= p.width() + 2, f"{prefix}{tab} {size} horizontal overflow: {cls_name} {g} vs parent {p.size()}"
                assert g.bottom() <= p.height() + 2, f"{prefix}{tab} {size} vertical overflow: {cls_name} {g} vs parent {p.size()}"

                if isinstance(w, QLabel) and w.wordWrap() and w.text() and w is not dlg._title_accent:
                    need_h = w.heightForWidth(max(w.width(), 1))
                    if need_h > 0:
                        assert w.height() >= need_h - 1, (
                            f"{prefix}{tab} {size} wrapped label clipped: {w.text()!r} h={w.height()} need={need_h} w={w.width()}"
                        )

            if tab == "viewer":
                av_bottom = dlg.answerView.mapTo(dlg, QPoint(0, dlg.answerView.height())).y()
                close_top = dlg.btnClose.mapTo(dlg, QPoint(0, 0)).y()
                assert av_bottom <= close_top + 1, f"{prefix}{size} answerView overlaps btnClose: {av_bottom} > {close_top}"

    dlg = PhysicsLabDialog(plg)
    dlg.show()
    try:
        for size in ((760, 680), (540, 480)):
            _assert_layout_clean(size)

        # 极端多行换行回归：4 个较长主机名 + 长元信息在窄窗下不得裁切或溢出
        plg.target_hosts = [
            "192.168.70.28",
            "lab.stu.edu.cn",
            "physics-lab-internal.stu.edu.cn",
            "10.0.0.100",
        ]
        dlg._render_status(plg.get_status_snapshot())
        dlg.lblScoreMeta.setText(
            "捕获时间 16:46:00 · Msg=自动评分完成，实验数据完整，包含多项波形分析误差校验与原始记录核对详情说明"
        )
        dlg.lblPaperMeta.setText(
            "大学物理实验示波器与李萨如图形综合测量预习测验试卷-第3套 · 显示 12/12 题 · 含 8 张图 · 16:45:00"
        )
        _assert_layout_clean((540, 480), case_label="extreme")
        dlg._switch_tab("viewer")
        dlg.layout().activate()
        app.processEvents()
        assert dlg.answerView.height() >= 40, (
            f"extreme (540, 480) answerView too short: {dlg.answerView.height()}"
        )
    finally:
        dlg.close()
        app.processEvents()


def test_main_thread_nonblocking_cleanup_and_lock_immunity(tmp_path):
    """后台线程长时间持有 _http_lock 时，主线程状态读取/清空/禁用/退出必须毫秒级返回。"""
    app = _app()
    mod, cls = _load_physics_module()
    old_cfg = mod.PLUGIN_CFG
    mod.PLUGIN_CFG = tmp_path / "physics_lab_lock.toml"
    try:
        parent_plg = MagicMock()
        parent_plg.get_control_info.return_value = {
            "control_port": 18119,
            "proxy_port": 18118,
            "control_token": "tok",
            "daemon_running": False,
            "stop_requested": False,
        }
        api = MagicMock()
        api.get_plugin.side_effect = lambda pid: parent_plg if pid == "WebVPN代理" else None
        api.logger = MagicMock()

        plg = cls()
        assert plg.start(api) is True

        entered = threading.Event()
        release = threading.Event()

        def _hold_http_lock():
            with plg._http_lock:
                entered.set()
                release.wait(timeout=1.5)
                plg._finish_pending_http_close_locked()

        holder = threading.Thread(target=_hold_http_lock, daemon=True)
        holder.start()
        assert entered.wait(timeout=1.0)

        t0 = time.perf_counter()
        snap = plg.get_status_snapshot()
        assert snap["state"] == "daemon_offline"
        plg.clear_latest()
        plg.on_disable()
        plg.on_exit()
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert elapsed_ms < 120, f"Main-thread cleanup blocked for {elapsed_ms:.1f}ms"
        assert plg._stop_requested is True

        release.set()
        holder.join(timeout=1.5)
        app.processEvents()
    finally:
        mod.PLUGIN_CFG = old_cfg
