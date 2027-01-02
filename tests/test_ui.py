"""Qt UI 离屏单元测试：水球、更新弹窗 HTML 转义、设置页账号真实索引与信号清理"""

import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, setTheme

import ui.windows.settings_window as sw_mod
from src.config import CfgParse
from src.win_float_ball import FloatBall
from ui.components.frameless_dialog import UpdateDialog
from ui.components.waterball import WaterBall
from ui.skins import SkinRegistry, get_skin, list_skins


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_update_dialog_escapes_html_in_release_body(qapp):
    dlg = UpdateDialog("v1.0.0", "v1.1.0", "", "https://example.com")
    rendered = dlg._format_release_body(
        "## 更新 <tag>\n- 修复 **A & B** 与 `<UNK>`\n```py\nx = a < b\n```",
        "#1f1f1f",
    )
    assert "&lt;tag&gt;" in rendered
    assert "<b>A &amp; B</b>" in rendered
    assert "<code>&lt;UNK&gt;</code>" in rendered
    assert "x = a &lt; b" in rendered
    dlg.close()


def test_update_dialog_formats_crlf_lists_links_and_empty_fallback(qapp):
    crlf_body = (
        "## [v1.4.9.1] - 2026-12-16\r\n\r\n"
        "### 修复\r\n"
        "- **主条目**：详见 [发布页](https://example.com/r?a=1&b=2)\r\n"
        "  - 缩进子条目\r\n"
        "1. 第一步\r\n"
        "2. 第二步\r\n"
        "> 提示引用\r\n"
        "```bash\r\n"
        "uv run pytest\r\n"
        "```\r\n"
    )
    dlg = UpdateDialog("v1.4.9.0", "v1.4.9.1", crlf_body, "https://example.com")
    rendered = dlg._format_release_body(crlf_body, "#1f1f1f")
    assert "\r" not in rendered
    assert '<a href="https://example.com/r?a=1&amp;b=2">发布页</a>' in rendered
    assert "<li>缩进子条目</li>" in rendered
    assert "<ol>" in rendered and "<li>第一步</li>" in rendered
    assert "<blockquote>提示引用</blockquote>" in rendered
    assert "<pre><code>uv run pytest\n</code></pre>" in rendered
    assert "主条目" in dlg._body_area.toPlainText()

    empty_rendered = dlg._format_release_body("   \r\n  ", "#1f1f1f")
    assert "暂无更新说明" in empty_rendered
    dlg.close()


def test_waterball_animation_cache_and_render(qapp):
    wb = WaterBall(100)
    wb.set_progress(150)
    assert wb.progress == 100.0
    wb.set_progress(-10)
    assert wb.progress == 0.0
    wb.set_progress(60)
    assert wb.progress == 60.0

    wb.pause_animation()
    assert not wb._wave_timer.isActive()
    wb.resume_animation()
    assert wb._wave_timer.isActive()

    # 离屏渲染一帧，验证 paintEvent 无异常
    img = QImage(100, 100, QImage.Format_ARGB32)
    wb.render(img)
    wb.stop_animation()
    assert not wb._wave_timer.isActive()


def test_accounts_interface_uses_true_file_indices_and_settings_live_apply(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text(
            '[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8"
        )
        # 故意跳过 account_1.toml，模拟删除中间账号后的空洞
        (tmp_path / "account_2.toml").write_text(
            '[setting]\nname = "u2"\npassword = "ZGVm"\n', encoding="utf-8"
        )

        fake_host = MagicMock()
        fake_host.update_timer = MagicMock()
        fake_host.webvpn = MagicMock()

        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.0.0", pm=None, host=fake_host)

            # 账号列表项 userData 必须映射真实文件编号 0 和 2，而非列表下标 0 和 1
            ai = win.accountsInterface
            assert ai.combo.count() == 2
            assert ai.combo.itemData(0) == 0
            assert ai.combo.itemData(1) == 2
            ai.combo.setCurrentIndex(1)
            ai.makeCurrent()
            assert CfgParse(str(tmp_path / "main.toml")).get("main", "current_account") == 2

            # 轮询间隔保存应即时应用到宿主 update_timer
            win.generalInterface.spinInterval.setValue(45)
            win.generalInterface.saveInterval()
            fake_host.update_timer.setInterval.assert_called_with(45000)

            # 清空 TWFID 应即时同步清理运行中的 webvpn 会话
            win.webvpnInterface.clearTwfid()
            fake_host.webvpn.clear_session.assert_called_once()

            # 关闭设置窗口后切换全局主题，不应触发已销毁窗口回调报错
            win.close()
            qapp.processEvents()
            setTheme(Theme.DARK)
            setTheme(Theme.LIGHT)
            qapp.processEvents()


def test_skin_registry_builtins_custom_and_render(qapp):
    ids = [s.metadata.id for s in list_skins()]
    assert "crystal" in ids
    assert "naiwa" in ids
    assert "aurora" in ids
    assert get_skin("nonexistent_skin_id").metadata.id == "crystal"

    wb = WaterBall(108)
    for skin_id in ("crystal", "naiwa", "aurora"):
        wb.set_skin(skin_id)
        assert wb.get_skin_id() == skin_id
        for state, pct in (("已登录", 82.0), ("已登录", 40.0), ("已登录", 12.0), ("未登录", 0.0), ("无限流", 100.0)):
            wb.set_wifi_state(state, 512.0, 2048.0)
            wb.set_progress(pct)
            wb.set_hovered(True)
            wb.set_dock_state("left", True)
            img = QImage(108, 108, QImage.Format_ARGB32)
            wb.render(img)
            assert not img.isNull()

    # 测试自定义图片皮肤发现与渲染
    with tempfile.TemporaryDirectory() as td:
        skin_dir = Path(td)
        img_path = skin_dir / "my_avatar.png"
        sample = QImage(64, 64, QImage.Format_ARGB32)
        sample.fill(QColor(120, 180, 240))
        assert sample.save(str(img_path))

        reg = SkinRegistry()
        reg.reload_custom_skins([skin_dir])
        custom_ids = [s.metadata.id for s in reg.list_skins()]
        assert "custom:my_avatar" in custom_ids

    wb.stop_animation()


def test_float_ball_edge_snap_and_tuck_math(qapp):
    fake_screen = MagicMock()
    fake_screen.geometry.return_value = QRect(0, 0, 1920, 1080)
    fake_screen.availableGeometry.return_value = QRect(0, 0, 1920, 1040)

    class _DummyBall:
        def visual_margin(self):
            return 8.0

    class _DummyUI:
        waterBall = _DummyBall()

    fb = FloatBall.__new__(FloatBall)
    QApplication.instance()
    # 使用极简模拟对象验证核心吸边几何逻辑（不依赖完整窗口构造）
    fb.ui = _DummyUI()
    fb._ball_size = 108
    fb._edge_snap_enabled = True
    fb._edge_auto_hide = True
    fb._docked_edge = None
    fb._is_tucked = False
    fb._logical_pos = QPoint(500, 300)
    fb.width = lambda: 108
    fb.height = lambda: 108
    fb.geometry = lambda: QRect(fb._logical_pos.x(), fb._logical_pos.y(), 108, 108)
    fb._screen_for_pos = lambda pos, cursor_pt=None: fake_screen
    fb._is_outer_edge = lambda scr, edge, pos: True

    # 靠近左边缘触发吸附
    edge, snapped = fb._evaluate_edge_snap(QPoint(10, 300))
    assert edge == "left"
    assert snapped == QPoint(-8, 300)

    # 靠近右边缘触发吸附
    edge, snapped = fb._evaluate_edge_snap(QPoint(1810, 300))
    assert edge == "right"
    assert snapped == QPoint(1820, 300)

    # 靠近上边缘触发吸附
    edge, snapped = fb._evaluate_edge_snap(QPoint(600, 10))
    assert edge == "top"
    assert snapped == QPoint(600, -8)

    # 靠近下边缘（任务栏上方）触发吸附
    edge, snapped = fb._evaluate_edge_snap(QPoint(600, 930))
    assert edge == "bottom"
    assert snapped == QPoint(600, 940)

    # 屏幕中央不吸附
    edge, snapped = fb._evaluate_edge_snap(QPoint(600, 400))
    assert edge is None
    assert snapped == QPoint(600, 400)

    # 贴边隐藏收缩为垂直/水平条状窗口，与屏边像素贴合
    bar_left = fb._compute_tucked_geometry("left", QPoint(-8, 300))
    assert bar_left == QRect(0, 312, 18, 84)
    bar_right = fb._compute_tucked_geometry("right", QPoint(1820, 300))
    assert bar_right == QRect(1902, 312, 18, 84)
    bar_top = fb._compute_tucked_geometry("top", QPoint(600, -8))
    assert bar_top == QRect(612, 0, 84, 18)
    bar_bottom = fb._compute_tucked_geometry("bottom", QPoint(600, 940))
    assert bar_bottom == QRect(612, 1022, 84, 18)

    # 贴边隐藏期间保存坐标仍返回展开逻辑坐标
    fb._docked_edge = "left"
    fb._is_tucked = True
    fb._logical_pos = QPoint(-8, 300)
    assert fb.get_save_position() == (-8, 300)


def test_menu_rebuild_clears_separators_and_dock_bar_renders(qapp):
    from qfluentwidgets import Action, RoundMenu

    menu = RoundMenu()
    fb = FloatBall.__new__(FloatBall)
    for _ in range(5):
        fb._clear_menu_for_rebuild(menu)
        menu.addAction(Action("项1"))
        menu.addSeparator()
        menu.addAction(Action("项2"))
    # view 内只能有 3 个项（项1、分隔线、项2），不得随重建次数递增
    assert menu.view.count() == 3

    wb = WaterBall(108)
    wb.pause_animation()
    wb.set_skin("naiwa")
    wb.set_progress(75)
    for edge, size in (("left", (18, 84)), ("right", (18, 84)), ("top", (84, 18)), ("bottom", (84, 18))):
        wb.set_dock_state(edge, True)
        wb.set_dock_morph(1.0)
        wb.setFixedSize(*size)
        img = QImage(size[0], size[1], QImage.Format_ARGB32)
        wb.render(img)
        assert not img.isNull()
    wb.stop_animation()


def test_naiwa_skin_plays_only_on_hover(qapp):
    from ui.skins.base import SkinRenderContext

    skin = get_skin("naiwa")
    f_idle_1 = skin._pick_frame(SkinRenderContext(108, 108, 8.0, 80.0, 0.0, 0.0, hovered=False))
    f_idle_2 = skin._pick_frame(SkinRenderContext(108, 108, 8.0, 80.0, 0.0, 1.5, hovered=False))
    assert f_idle_1 is not None and f_idle_1 is f_idle_2

    f_hov_start = skin._pick_frame(SkinRenderContext(108, 108, 8.0, 80.0, 0.0, 2.0, hovered=True))
    f_hov_later = skin._pick_frame(SkinRenderContext(108, 108, 8.0, 80.0, 0.0, 2.5, hovered=True))
    assert f_hov_start is f_idle_1
    assert f_hov_later is not f_hov_start

    # 鼠标移开后应立即回到第 0 帧“认真倾听”姿态
    f_after = skin._pick_frame(SkinRenderContext(108, 108, 8.0, 80.0, 0.0, 3.0, hovered=False))
    assert f_after is f_idle_1


def test_round_menu_closed_does_not_block_auto_hide(qapp):
    from qfluentwidgets import RoundMenu

    fb = FloatBall.__new__(FloatBall)
    menu = RoundMenu()
    fb._cached_menu = menu
    assert fb._is_menu_open() is False
    menu.show()
    qapp.processEvents()
    assert fb._is_menu_open() is True
    menu.close()
    qapp.processEvents()
    assert fb._is_menu_open() is False


def test_menu_skin_action_persists_skin_to_config(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "main.toml"
        cfg_path.write_text('[main]\ncurrent_account = 0\n[ui]\nskin = "crystal"\n', encoding="utf-8")

        from qfluentwidgets import RoundMenu

        fb = FloatBall.__new__(FloatBall)
        fb.main_cfg = CfgParse(str(cfg_path))
        fb.ui = MagicMock()
        fb.ui.waterBall = WaterBall(108)
        fb.ui.waterBall.pause_animation()
        fb._edge_snap_enabled = True
        fb._edge_auto_hide = True
        fb._appearance_menu = RoundMenu()

        fb._repopulate_appearance_menu()
        skin_submenu = fb._appearance_menu._subMenus[0]
        naiwa_action = next(a for a in skin_submenu.actions() if "奶蛙" in a.text())
        # 触发菜单项点击，确保皮肤设置持久化写入 main.toml
        naiwa_action.trigger()

        assert fb.get_skin_id() == "naiwa"
        CfgParse.clear_cache()
        assert CfgParse(str(cfg_path)).get("ui", "skin") == "naiwa"
        fb.ui.waterBall.stop_animation()


def test_settings_window_skin_and_edge_snap_live_apply(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text('[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8")

        fake_host = MagicMock()
        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.0.0", pm=None, host=fake_host)
            si = win.skinInterface

            # 切换为奶娃皮肤
            naiwa_idx = si.cmbSkin.findData("naiwa")
            assert naiwa_idx >= 0
            si.cmbSkin.setCurrentIndex(naiwa_idx)
            fake_host.set_skin.assert_called_with("naiwa", persist=False)
            assert CfgParse(str(tmp_path / "main.toml")).get("ui", "skin") == "naiwa"

            # 关闭/开启屏幕吸边与自动隐藏
            si.switchEdgeSnap.setChecked(False)
            fake_host.set_edge_snap.assert_called_with(False, persist=False)
            assert not si.switchEdgeAutoHide.isEnabled()

            si.switchEdgeSnap.setChecked(True)
            fake_host.set_edge_snap.assert_called_with(True, persist=False)
            assert si.switchEdgeAutoHide.isEnabled()

            si.switchEdgeAutoHide.setChecked(False)
            fake_host.set_edge_auto_hide.assert_called_with(False, persist=False)

            win.close()
            qapp.processEvents()


def _menu_view_rect(menu) -> QRect:
    m = menu.layout().contentsMargins()
    return QRect(menu._final_pos() + QPoint(m.left(), m.top()), menu.view.size())


def test_my_round_menu_multilevel_avoids_all_screen_edges(qapp):
    from qfluentwidgets import Action
    from qfluentwidgets.common.screen import getCurrentScreenGeometry
    from src.win_float_ball import MyRoundMenu

    screen = getCurrentScreenGeometry()

    root = MyRoundMenu()
    plugin_menu = MyRoundMenu("插件", parent=root)
    oa_menu = MyRoundMenu("OA查看", parent=plugin_menu)
    for i in range(5):
        oa_menu.addAction(Action(f"OA 较长功能项 {i}"))
    bili_menu = MyRoundMenu("bilibili", parent=plugin_menu)
    for i in range(4):
        bili_menu.addAction(Action(f"B站 功能 {i}"))
    plugin_menu.addMenu(oa_menu)
    plugin_menu.addMenu(bili_menu)

    root.addMenu(plugin_menu)
    root.addAction(Action("立即更新状态"))
    root.addAction(Action("隐藏"))

    # 纯子菜单容器（如“插件”）sizeHint 必须为有效真实尺寸而非 (-1, -1)
    assert plugin_menu.sizeHint() == plugin_menu.size()
    assert plugin_menu.sizeHint().width() > 50
    assert plugin_menu.sizeHint().height() > 50

    # 1. 右下角：点击打开多级菜单（根 -> 插件 -> OA查看）均须避开右/下边缘且互不遮挡
    root.exec(QPoint(screen.right() - 10, screen.bottom() - 10), ani=False)
    root_rect = _menu_view_rect(root)
    assert screen.contains(root_rect)

    plugin_item = root.view.item(0)
    root._onItemClicked(plugin_item)
    plugin_rect = _menu_view_rect(plugin_menu)
    assert screen.contains(plugin_rect)
    assert not plugin_rect.intersects(root_rect)
    assert plugin_menu._expand_left is True

    # 3级子菜单通过悬停超时展开，应延续向左级联，不回弹覆盖 root
    oa_item = plugin_menu.view.item(0)
    plugin_menu.lastHoverItem = oa_item
    plugin_menu.lastHoverSubMenuItem = oa_item
    plugin_menu._onShowMenuTimeOut()
    oa_rect = _menu_view_rect(oa_menu)
    assert screen.contains(oa_rect)
    assert not oa_rect.intersects(plugin_rect)
    assert not oa_rect.intersects(root_rect)
    assert oa_menu._expand_left is True
    root.close()

    # 2. 右上角 & 左下角 & 左上角均不越界
    for corner in (
        QPoint(screen.right() - 5, screen.top() + 2),
        QPoint(screen.left() + 2, screen.bottom() - 5),
        QPoint(screen.left() - 10, screen.top() - 10),
    ):
        root.exec(corner, ani=False)
        r_rect = _menu_view_rect(root)
        assert screen.contains(r_rect)
        root._onItemClicked(plugin_item)
        p_rect = _menu_view_rect(plugin_menu)
        assert screen.contains(p_rect)
        assert not p_rect.intersects(r_rect)
        plugin_menu._onItemClicked(oa_item)
        o_rect = _menu_view_rect(oa_menu)
        assert screen.contains(o_rect)
        assert not o_rect.intersects(p_rect)
        root.close()


def test_my_round_menu_mouse_press_respects_left_expanded_parent(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QMouseEvent
    from qfluentwidgets import Action
    from qfluentwidgets.common.screen import getCurrentScreenGeometry
    from src.win_float_ball import MyRoundMenu

    screen = getCurrentScreenGeometry()
    root = MyRoundMenu()
    plugin_menu = MyRoundMenu("插件", parent=root)
    sub = MyRoundMenu("测试插件", parent=plugin_menu)
    sub.addAction(Action("功能1"))
    plugin_menu.addMenu(sub)
    root.addMenu(plugin_menu)
    root.addAction(Action("隐藏"))

    # 右侧打开，使 plugin_menu 向左展开（此时 root 在 plugin_menu 右侧）
    root.exec(QPoint(screen.right() - 10, screen.top() + 100), ani=False)
    plugin_item = root.view.item(0)
    root._onItemClicked(plugin_item)
    assert plugin_menu.isVisible()
    assert plugin_menu._expand_left is True

    # 点击 root 上的触发项，不应错误关闭整个菜单
    pview = root.view
    item_center_global = pview.viewport().mapToGlobal(pview.visualItemRect(plugin_item).center())
    local_pos = plugin_menu.mapFromGlobal(item_center_global)
    ev_inside_parent = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        local_pos,
        item_center_global,
        Qt.LeftButton,
        Qt.LeftButton,
        Qt.NoModifier,
    )
    plugin_menu.mousePressEvent(ev_inside_parent)
    assert root.isVisible()
    assert plugin_menu.isVisible()

    # 点击所有菜单外部区域时，子菜单与父菜单均应关闭
    outside_global = QPoint(screen.left() + 5, screen.top() + 5)
    ev_outside = QMouseEvent(
        QMouseEvent.Type.MouseButtonPress,
        plugin_menu.mapFromGlobal(outside_global),
        outside_global,
        Qt.LeftButton,
        Qt.LeftButton,
        Qt.NoModifier,
    )
    plugin_menu.mousePressEvent(ev_outside)
    qapp.processEvents()
    assert not plugin_menu.isVisible()
    assert not root.isVisible()


def test_my_round_menu_mouse_move_allows_crossing_to_submenu(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QMouseEvent
    from qfluentwidgets import Action
    from src.win_float_ball import MyRoundMenu

    root = MyRoundMenu()
    plugin_menu = MyRoundMenu("插件", parent=root)
    for i in range(5):
        plugin_menu.addAction(Action(f"功能 {i}"))
    webvpn_menu = MyRoundMenu("webvpn相关", parent=root)
    webvpn_menu.addAction(Action("一键登录"))
    root.addMenu(plugin_menu)
    root.addMenu(webvpn_menu)
    root.addAction(Action("隐藏"))

    root.exec(QPoint(100, 100), ani=False)
    plugin_item = root.view.item(0)
    webvpn_item = root.view.item(1)
    root._onItemClicked(plugin_item)
    assert plugin_menu.isVisible()

    pview = root.view
    parent_view_rect = QRect(pview.mapToGlobal(QPoint(0, 0)), pview.size())
    sub_view_rect = _menu_view_rect(plugin_menu)
    trigger_rect = plugin_menu._trigger_item_rect()

    def _send_move(global_pt: QPoint):
        ev = QMouseEvent(
            QMouseEvent.Type.MouseMove,
            plugin_menu.mapFromGlobal(global_pt),
            global_pt,
            Qt.NoButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        plugin_menu.mouseMoveEvent(ev)

    # 1. 横向穿过父菜单右侧内边距边缘及菜单间隙，子菜单不得消失
    for gx in range(trigger_rect.center().x(), sub_view_rect.center().x() + 1, 2):
        _send_move(QPoint(gx, trigger_rect.center().y()))
        assert plugin_menu.isVisible()
        assert not plugin_menu._leave_timer.isActive()

    # 2. 沿对角线经过父菜单下一行（安全三角内）移向子菜单，在抵达子菜单后即使触发超时也不得关闭
    plugin_menu._aim_anchor = trigger_rect.center()
    diag_pt = QPoint(parent_view_rect.right() - 4, trigger_rect.bottom() + 6)
    _send_move(diag_pt)
    assert plugin_menu.isVisible()
    assert plugin_menu._leave_timer.interval() == 220
    with patch("src.win_float_ball.QCursor.pos", return_value=sub_view_rect.center()):
        plugin_menu._on_leave_timeout()
    assert plugin_menu.isVisible()

    # 3. 鼠标垂直滑动到父菜单另一子菜单项（三角外），应立即收起旧子菜单并立即响应新项悬停
    other_item_pt = QPoint(
        parent_view_rect.left() + 12,
        pview.viewport().mapToGlobal(pview.visualItemRect(webvpn_item).center()).y(),
    )
    _send_move(other_item_pt)
    assert not plugin_menu.isVisible()
    assert root.isVisible()
    assert root.lastHoverItem is webvpn_item
    assert root.timer.isActive()

    # 4. 离开根菜单后应停止悬停定时，避免幽灵弹出
    from PySide6.QtCore import QEvent

    root.leaveEvent(QEvent(QEvent.Type.Leave))
    assert not root.timer.isActive()
    root.close()


def test_first_run_guide_detection_and_wizard_flow(qapp):
    import pyotp

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text('["常用"]\n', encoding="utf-8")
        (tmp_path / "account_0.toml").write_text("", encoding="utf-8")

        # 1. 新用户（account_0 为空且未完成引导）默认停留在快速上手页
        assert sw_mod.is_first_run_guide_needed(str(tmp_path)) is True
        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.4.8.0", pm=None, host=None)
            assert win.stackedWidget.currentWidget() is win.guideInterface

            gi = win.guideInterface
            assert gi.stack.currentIndex() == 0

            # 第 1 步保存校园网账号后自动进入第 2 步并同步账户页
            gi.editWifiName.setText("24sanzhang")
            gi.editWifiPwd.setText("secret_wifi")
            gi._on_save_wifi_and_next()
            assert gi.stack.currentIndex() == 1
            assert CfgParse(str(tmp_path / "account_0.toml")).get("setting", "name") == "24sanzhang"
            assert win.accountsInterface.editName.text() == "24sanzhang"

            # 第 2 步复制相同学号和密码并校验实时 TOTP 预览与保存
            assert gi.btnFillSameUser.text() == "填入相同学号和密码"
            gi._copy_wifi_user_to_vpn()
            assert gi.editVpnName.text() == "24sanzhang"
            assert gi.editVpnPwd.text() == "secret_wifi"
            secret = pyotp.random_base32()
            gi.editVpnPwd.setText("vpn_pwd")
            gi.editVpnKey.setText(secret)
            assert "格式有效" in gi.lblOtpPreview.text()
            gi.editVpnKey.setText("INVALID!KEY")
            assert "有误" in gi.lblOtpPreview.text()
            gi.editVpnKey.setText(secret)
            gi._on_save_vpn_and_next()
            assert gi.stack.currentIndex() == 2
            assert CfgParse(str(tmp_path / "main.toml")).get("webvpn", "name") == "24sanzhang"

            # 完成新手引导后写入 completed=true，跳转常规设置页，并隐藏左侧引导页入口
            gi.finish_and_go_general()
            assert CfgParse(str(tmp_path / "main.toml")).get("guide", "completed") is True
            assert sw_mod.is_first_run_guide_needed(str(tmp_path)) is False
            assert win.stackedWidget.currentWidget() is win.generalInterface
            nav_guide = win.navigationInterface.widget("guideInterface")
            assert nav_guide is not None and nav_guide.isHidden() is True

            # 从常规页再次进入新手引导时，左侧引导入口重新显示并切换过去
            win.generalInterface._open_guide()
            assert nav_guide.isHidden() is False
            assert win.stackedWidget.currentWidget() is win.guideInterface
            win.close()
            qapp.processEvents()

            # 2. 已完成引导后再打开窗口，默认打开常规设置页且左侧隐藏引导页入口
            win2 = sw_mod.SettingsWindow(version="v1.4.8.0", pm=None, host=None)
            assert win2.stackedWidget.currentWidget() is win2.generalInterface
            nav_guide2 = win2.navigationInterface.widget("guideInterface")
            assert nav_guide2 is not None and nav_guide2.isHidden() is True
            win2.close()
            qapp.processEvents()


def test_tray_profile_card_states(qapp):
    from src.touda import wifi
    from ui.components.profile import ProfileCard

    card = ProfileCard("res/ico/favicon.ico", "<UNK>", "<UNK>@stu.edu.cn", "v1.4.8.0")
    assert card.nameLabel.text() == "未登录校园网"

    card.onUpdateState(wifi.state("已登录", 2048.0, 512.0, "23sili"))
    assert card.nameLabel.text() == "23sili"
    assert card.emailLabel.text() == "23sili@stu.edu.cn"
    assert card.fluxBar.value() == 75
    assert card.statusPill.text() == "在线"

    card.onUpdateState(wifi.state("无限流", 0.0, 0.0, ""))
    assert card.nameLabel.text() == "无限流账号"
    assert card.fluxBar.value() == 100
    assert card.statusPill.text() == "无限流"

    card.onUpdateState(wifi.state("未登录", 0.0, 0.0, ""))
    assert card.fluxBar.value() == 0
    assert card.statusPill.text() == "离线"


def test_links_list_selection_and_webvpn_otp_preview(qapp):
    import pyotp

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text(
            '["汕大"]\n"教务系统" = "https://jw.stu.edu.cn/"\nmystu = "https://my.stu.edu.cn/"\n',
            encoding="utf-8",
        )
        (tmp_path / "account_0.toml").write_text('[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8")

        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.4.8.0", pm=None, host=None)
            li = win.linksInterface
            assert li.linksList.count() == 2
            li.linksList.setCurrentRow(1)
            assert li.cmbName.currentText() == "mystu"
            assert li.editLink.text() == "https://my.stu.edu.cn/"

            wi = win.webvpnInterface
            secret = pyotp.random_base32()
            wi.editKey.setText(secret)
            assert wi.btnCopyOtp.isEnabled() is True
            assert "实时动态口令:" in wi.otpPreviewPill.text()
            win.close()
            qapp.processEvents()


def test_my_round_menu_click_action_rebuilding_menu_does_not_crash(qapp):
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QDialog
    from qfluentwidgets import Action
    from src.win_float_ball import MyRoundMenu

    fb = FloatBall.__new__(FloatBall)
    parent_menu = MyRoundMenu("插件")
    sub = MyRoundMenu("邮箱", parent=parent_menu)
    fired = []

    def _on_trigger():
        fired.append(True)
        # 模拟打开模态弹窗期间触发菜单重建（deleteLater 销毁当前子菜单与 view），
        # 弹窗关闭后返回不得因 C++ QAbstractItemView::mouseReleaseEvent 悬垂指针触发闪退
        dlg = QDialog()
        dlg.setAttribute(Qt.WA_DeleteOnClose, True)
        QTimer.singleShot(10, lambda: fb._clear_menu_for_rebuild(parent_menu))
        QTimer.singleShot(30, dlg.reject)
        dlg.exec()

    sub.addAction(Action("收件箱", triggered=_on_trigger))
    parent_menu.addMenu(sub)

    sub.show()
    qapp.processEvents()
    item = sub.view.item(0)
    assert item is not None
    center = sub.view.visualItemRect(item).center()
    vp = sub.view.viewport()
    g = vp.mapToGlobal(center)
    QApplication.sendEvent(
        vp,
        QMouseEvent(QMouseEvent.Type.MouseButtonPress, center, g, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
    )
    QApplication.sendEvent(
        vp,
        QMouseEvent(QMouseEvent.Type.MouseButtonRelease, center, g, Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
    )
    # 异步触发的 0ms 定时器与弹窗关闭循环
    for _ in range(20):
        qapp.processEvents()
        if fired:
            break
    assert fired == [True]
    parent_menu.close()


def test_frameless_dialog_resize_cursor_does_not_stick(qapp):
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton, QSplitter
    from ui.components.frameless_dialog import FramelessDialog

    dlg = FramelessDialog(resizable=True)
    spl = QSplitter(Qt.Horizontal, dlg._outer)
    lbl = QLabel("正文提示", spl)
    edit = QLineEdit(spl)
    spl.addWidget(lbl)
    spl.addWidget(edit)
    btn = QPushButton("确定", dlg._outer)
    dlg.add_content(spl, 1)
    dlg.add_buttons(btn)
    dlg.fit_initial_size(520, 420)
    dlg.show()
    qapp.processEvents()

    r = dlg._outer.geometry()
    checks = [
        ("left_outer", QPoint(r.left() - 2, r.center().y()), Qt.SizeHorCursor),
        ("left_inner", QPoint(r.left() + 2, r.center().y()), Qt.SizeHorCursor),
        ("title_bar", dlg._outer.mapTo(dlg, dlg._title_bar.geometry().center()), Qt.ArrowCursor),
        ("top_inner", QPoint(r.center().x(), r.top() + 2), Qt.SizeVerCursor),
        ("label_interior", lbl.mapTo(dlg, lbl.rect().center()), Qt.ArrowCursor),
        ("top_left", QPoint(r.left() + 2, r.top() + 2), Qt.SizeFDiagCursor),
        ("button_interior", btn.mapTo(dlg, btn.rect().center()), Qt.ArrowCursor),
        ("top_right", QPoint(r.right() - 2, r.top() + 2), Qt.SizeBDiagCursor),
        ("close_btn_edge", dlg._close_btn.mapTo(dlg, QPoint(dlg._close_btn.width() - 1, 0)), Qt.PointingHandCursor),
        ("max_btn_center", dlg._max_btn.mapTo(dlg, dlg._max_btn.rect().center()), Qt.PointingHandCursor),
        ("line_edit", edit.mapTo(dlg, edit.rect().center()), Qt.IBeamCursor),
        ("bottom_right_out", QPoint(r.right() + 2, r.bottom() + 2), Qt.SizeFDiagCursor),
    ]

    for name, pos, expected in checks:
        QTest.mouseMove(dlg, pos)
        qapp.processEvents()
        child = dlg.childAt(pos)
        eff = child if child is not None else dlg
        assert eff.cursor().shape() == expected, f"{name}: got {eff.cursor().shape()} != {expected}"
        if expected in (Qt.ArrowCursor, Qt.PointingHandCursor, Qt.IBeamCursor):
            assert dlg.cursor().shape() == Qt.ArrowCursor, f"{name}: dialog cursor leaked {dlg.cursor().shape()}"

    dlg.close()
    qapp.processEvents()


def test_frameless_dialog_maximize_and_leave_reset_cursor(qapp):
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QHoverEvent
    from PySide6.QtTest import QTest
    from ui.components.frameless_dialog import FramelessDialog

    dlg = FramelessDialog(resizable=True)
    dlg.fit_initial_size(520, 420)
    dlg.show()
    qapp.processEvents()

    r = dlg._outer.geometry()
    edge_pos = QPoint(r.left() - 2, r.center().y())

    # 离开窗口边界或失焦时必须复位光标
    QTest.mouseMove(dlg, edge_pos)
    qapp.processEvents()
    assert dlg.cursor().shape() == Qt.SizeHorCursor
    QApplication.sendEvent(dlg, QHoverEvent(QEvent.HoverLeave, QPointF(-5, -5), QPointF(-5, -5), QPointF(edge_pos)))
    assert dlg.cursor().shape() == Qt.ArrowCursor

    # 失焦也复位光标
    QTest.mouseMove(dlg, QPoint(r.center().x(), r.center().y()))
    qapp.processEvents()
    QTest.mouseMove(dlg, edge_pos)
    qapp.processEvents()
    assert dlg.cursor().shape() == Qt.SizeHorCursor
    QApplication.sendEvent(dlg, QEvent(QEvent.WindowDeactivate))
    assert dlg.cursor().shape() == Qt.ArrowCursor

    # 最大化清除缩放状态与光标；双击最大化按钮只切换一次状态
    QTest.mouseMove(dlg, edge_pos)
    qapp.processEvents()
    dlg.toggle_maximize()
    assert dlg._is_maximized is True
    assert dlg.cursor().shape() == Qt.ArrowCursor

    dlg.toggle_maximize()
    assert dlg._is_maximized is False
    QTest.mouseClick(dlg._max_btn, Qt.LeftButton)
    QTest.mouseDClick(dlg._max_btn, Qt.LeftButton)
    qapp.processEvents()
    assert dlg._is_maximized is True

    dlg.close()
    qapp.processEvents()


def test_waterball_stops_timer_when_tucked_or_static_skin_and_wakes_on_activity(qapp):
    from ui.skins.custom_skin import CustomImageSkin

    wb = WaterBall(108)
    wb.set_progress(60)
    wb._display_progress = 60.0
    assert wb._wave_timer.isActive() is True

    # 1. 完全贴边收起后（dock_morph=1.0），水位稳定时自动停表
    wb.set_dock_state("right", True)
    wb.set_dock_morph(1.0)
    assert wb._wave_timer.isActive() is False

    # 展开后恢复动画
    wb.set_dock_state("right", False)
    wb.set_dock_morph(0.0)
    assert wb._wave_timer.isActive() is True

    # 2. 静态自定义皮肤水位收敛后自动停表，进度变化时唤醒
    with tempfile.TemporaryDirectory() as td:
        img_path = Path(td) / "avatar.png"
        sample = QImage(32, 32, QImage.Format_ARGB32)
        sample.fill(QColor(80, 140, 220))
        assert sample.save(str(img_path))
        wb._skin = CustomImageSkin("custom:avatar", "avatar", str(img_path))
        wb._skin_id = "custom:avatar"
        wb._sync_timer_state()
        assert wb._wave_timer.isActive() is False

        wb.set_progress(80)
        wb._display_progress = 60.0
        wb._sync_timer_state()
        assert wb._wave_timer.isActive() is True

    # 3. hideEvent 停止定时器，showEvent 恢复
    wb.set_skin("crystal")
    wb.show()
    qapp.processEvents()
    assert wb._wave_timer.isActive() is True
    wb.hide()
    qapp.processEvents()
    assert wb._wave_timer.isActive() is False
    wb.show()
    qapp.processEvents()
    assert wb._wave_timer.isActive() is True
    wb.stop_animation()


def test_skin_registry_if_changed_preserves_custom_skin_instances(qapp):
    with tempfile.TemporaryDirectory() as td:
        skin_dir = Path(td)
        img_path = skin_dir / "keep_me.png"
        sample = QImage(32, 32, QImage.Format_ARGB32)
        sample.fill(QColor(100, 200, 150))
        assert sample.save(str(img_path))

        reg = SkinRegistry()
        reg.reload_custom_skins([skin_dir])
        first_inst = reg.get("custom:keep_me")
        assert first_inst.metadata.id == "custom:keep_me"

        # 目录未变化时直接跳过，复用原皮肤实例（保留内部 pixmap 缓存）
        changed = reg.reload_custom_skins_if_changed([skin_dir])
        assert changed is False
        assert reg.get("custom:keep_me") is first_inst


def test_show_link_choice_cancel_does_not_open_browser(qapp):
    from ui.components.frameless_dialog import FramelessDialog

    fb = FloatBall.__new__(FloatBall)
    fb._used_twfid = None
    fb.webvpn = MagicMock()

    with patch.object(FramelessDialog, "show_link_choice", return_value="cancel"), patch(
        "src.win_float_ball.webbrowser.open"
    ) as mock_open:
        fb.open_link_window("教务系统", "https://jw.stu.edu.cn/")
        mock_open.assert_not_called()

    with patch.object(FramelessDialog, "show_link_choice", return_value="direct"), patch(
        "src.win_float_ball.webbrowser.open"
    ) as mock_open:
        fb.open_link_window("教务系统", "https://jw.stu.edu.cn/")
        mock_open.assert_called_once_with("https://jw.stu.edu.cn/")


def test_open_link_window_webvpn_encodes_query_params(qapp):
    from urllib.parse import unquote, urlsplit
    from ui.components.frameless_dialog import FramelessDialog

    fb = FloatBall.__new__(FloatBall)
    fb._used_twfid = None
    fb.get_proxy_effective_status = lambda: None
    fb.is_in_proxy_mode = lambda: False
    fb.webvpn = MagicMock()
    fb.webvpn.autoLogin.return_value = True
    fb.webvpn.twfid = "demo_twfid"

    target = (
        "http://oa.stu.edu.cn/page/maint/template/news/"
        "newstemplateprotal.jsp?templatetype=1&templateid=3&docid=48868"
    )
    with patch.object(FramelessDialog, "show_link_choice", return_value="vpn"), patch(
        "src.win_float_ball.touda.run_bg",
        side_effect=lambda fn, _name, cb, **_kw: cb(fn()),
    ), patch("src.win_float_ball.webbrowser.open") as mock_open:
        fb.open_link_window("OA 通知", target)

    mock_open.assert_called_once()
    opened_url = mock_open.call_args.args[0]
    assert opened_url.startswith("https://webvpn.stu.edu.cn/portal/shortcut.html?")
    query = urlsplit(opened_url).query
    parts = query.split("&")
    assert len(parts) == 2
    params = {unquote(p.split("=")[0]): unquote(p.split("=")[1]) for p in parts}
    assert params == {
        "twfid": "demo_twfid",
        "url": (
            "http://oa-stu-edu-cn.webvpn.stu.edu.cn:8118/page/maint/template/news/"
            "newstemplateprotal.jsp?templatetype=1&templateid=3&docid=48868"
        ),
    }


def test_accounts_make_current_syncs_host(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text(
            '[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8"
        )
        (tmp_path / "account_1.toml").write_text(
            '[setting]\nname = "u1"\npassword = "ZGVm"\n', encoding="utf-8"
        )

        fake_host = MagicMock()
        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.4.8.1", pm=None, host=fake_host)
            ai = win.accountsInterface
            ai.combo.setCurrentIndex(1)
            ai.makeCurrent()
            fake_host.change_account.assert_called_once_with("u1", "def", 1)
            win.close()
            qapp.processEvents()


def test_traffic_capsule_popover_and_sparkline_render(qapp):
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficCapsule, TrafficPopover, TrafficSparkline

    # Sparkline 离屏渲染
    sp = TrafficSparkline()
    sp.resize(240, 42)
    sp.set_series([0, 1024, 20480, 51200, 10240], [0, 512, 4096, 8192, 2048])
    img_sp = QImage(240, 42, QImage.Format_ARGB32)
    sp.render(img_sp)
    assert not img_sp.isNull()

    snap_no_proxy = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=12_800, down_bps=2_500_000, session_up_bytes=40960, session_down_bytes=5_000_000),
        active_adapters=("以太网",),
        proxy=None,
        history_down=(0.0, 1_000_000.0, 2_500_000.0),
        history_up=(0.0, 6_000.0, 12_800.0),
    )
    snap_with_proxy = TrafficSnapshot(
        timestamp=2.0,
        system=snap_no_proxy.system,
        active_adapters=("以太网",),
        proxy=ProxyTrafficSnapshot(
            enabled=True,
            running=True,
            active=True,
            mode="campus",
            mode_label="校内+学术",
            proxy_up_bps=4096.0,
            proxy_down_bps=512_000.0,
            proxy_total_up=8192,
            proxy_total_down=1_048_576,
            direct_up_bps=1024.0,
            direct_down_bps=20_480.0,
            direct_total_up=2048,
            direct_total_down=65_536,
        ),
        history_down=(0.0, 1_000_000.0, 2_500_000.0),
        history_up=(0.0, 6_000.0, 12_800.0),
        proxy_history_down=(0.0, 200_000.0, 512_000.0),
        proxy_history_up=(0.0, 2000.0, 4096.0),
    )

    cap = TrafficCapsule()
    cap.update_snapshot(snap_no_proxy)
    assert cap.has_proxy_row() is False
    h_single = cap.height()
    for skin_id in ("crystal", "aurora", "naiwa", "custom:demo"):
        cap.set_skin_id(skin_id)
        cap.set_wifi_status(72.0, "已登录")
        img_c1 = QImage(cap.size(), QImage.Format_ARGB32)
        cap.render(img_c1)
        assert not img_c1.isNull()

    # 静默低速态渲染无异常
    snap_idle = TrafficSnapshot(timestamp=1.5, system=TrafficRate(0.0, 0.0), proxy=None)
    cap.update_snapshot(snap_idle)
    assert cap._is_active is False
    img_idle = QImage(cap.size(), QImage.Format_ARGB32)
    cap.render(img_idle)
    assert not img_idle.isNull()

    resized = cap.update_snapshot(snap_with_proxy)
    assert resized is True and cap.has_proxy_row() is True
    assert cap.height() > h_single
    assert cap._is_active is True
    img_c2 = QImage(cap.size(), QImage.Format_ARGB32)
    cap.render(img_c2)
    assert not img_c2.isNull()
    cap.close()

    pop = TrafficPopover()
    pop.update_snapshot(snap_no_proxy)
    assert pop.proxyContainer.isHidden() is True
    pop.update_snapshot(snap_with_proxy)
    assert pop.proxyContainer.isHidden() is False
    assert pop.lblDirectDetail.isHidden() is False
    assert not hasattr(pop, "btnDirectToggle")
    assert "直连透传" in pop.lblDirectDetail.text()

    resets = []
    pop.resetRequested.connect(lambda: resets.append(True))
    pop.btnReset.click()
    assert resets == [True]

    pop.adjustSize()
    img_p = QImage(pop.size(), QImage.Format_ARGB32)
    pop.render(img_p)
    assert not img_p.isNull()
    pop.close()


def test_tray_profile_card_traffic_rows_and_height(qapp):
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.profile import ProfileCard

    card = ProfileCard("res/ico/favicon.ico", "24sanzhang", "24sanzhang@stu.edu.cn", "v1.4.8.2")
    assert card.height() == 118

    snap_sys = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=1024.0, down_bps=2048.0),
        proxy=None,
    )
    assert card.onUpdateTraffic(snap_sys, enabled=True) is True
    assert card.height() == 148
    assert card.proxyTrafficLabel.isHidden() is True

    snap_proxy = TrafficSnapshot(
        timestamp=2.0,
        system=TrafficRate(up_bps=1024.0, down_bps=2048.0),
        proxy=ProxyTrafficSnapshot(enabled=True, running=True, active=True, proxy_down_bps=4096.0, proxy_up_bps=512.0),
    )
    assert card.onUpdateTraffic(snap_proxy, enabled=True) is True
    assert card.height() == 166
    assert card.proxyTrafficLabel.isHidden() is False
    assert "4.0 K/s" in card.proxyTrafficLabel.text()

    assert card.onUpdateTraffic(snap_proxy, enabled=False) is True
    assert card.height() == 118


def test_float_ball_capsule_position_and_menu_traffic_persistence(qapp):
    from PySide6.QtCore import QSize
    from qfluentwidgets import RoundMenu

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "main.toml"
        cfg_path.write_text('[main]\ncurrent_account = 0\n[ui]\ntraffic_display = "always"\n', encoding="utf-8")

        fb = FloatBall.__new__(FloatBall)
        fb.main_cfg = CfgParse(str(cfg_path))
        fb._ball_size = 108
        fb.ui = MagicMock()
        fb.ui.waterBall = WaterBall(108)
        fb.ui.waterBall.pause_animation()
        fb._edge_snap_enabled = True
        fb._edge_auto_hide = True
        fb._traffic_display_mode = "always"
        fb._appearance_menu = RoundMenu()

        # 常规位置：胶囊视觉上沿紧贴球体视觉下沿（含 6px 投影留白）
        scr_geo = QRect(0, 0, 1920, 1040)
        pos_normal = fb._compute_capsule_pos(QPoint(500, 300), QSize(116, 34), scr_geo)
        assert pos_normal.y() + 6 == 300 + 108 - 8 + 1

        # 靠近屏幕底边：胶囊自动翻转至球体上方且视觉不越界
        pos_bottom = fb._compute_capsule_pos(QPoint(500, 950), QSize(124, 52), scr_geo)
        assert pos_bottom.y() + 52 - 6 == 950 + 8 - 1
        assert pos_bottom.y() + 6 >= scr_geo.top()

        # 右键外观菜单切换实时流量模式并持久化
        fb._repopulate_appearance_menu()
        traffic_sub = next(m for m in fb._appearance_menu._subMenus if "实时流量" in m.title())
        hover_act = next(a for a in traffic_sub.actions() if "仅悬停" in a.text())
        hover_act.trigger()
        assert fb.get_traffic_display_mode() == "hover"
        CfgParse.clear_cache()
        assert CfgParse(str(cfg_path)).get("ui", "traffic_display") == "hover"
        fb.ui.waterBall.stop_animation()


def test_settings_window_traffic_display_live_apply(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text('[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8")

        fake_host = MagicMock()
        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.4.8.2", pm=None, host=fake_host)
            si = win.skinInterface

            idx_hover = si.cmbTrafficMode.findData("hover")
            assert idx_hover >= 0
            si.cmbTrafficMode.setCurrentIndex(idx_hover)
            fake_host.set_traffic_display_mode.assert_called_with("hover", persist=False)
            assert CfgParse(str(tmp_path / "main.toml")).get("ui", "traffic_display") == "hover"

            idx_off = si.cmbTrafficMode.findData("off")
            si.cmbTrafficMode.setCurrentIndex(idx_off)
            fake_host.set_traffic_display_mode.assert_called_with("off", persist=False)
            assert CfgParse(str(tmp_path / "main.toml")).get("ui", "traffic_display") == "off"

            win.close()
            qapp.processEvents()


def test_traffic_widgets_skin_materials_and_float_ball_sync(qapp):
    from PySide6.QtCore import QSize, Qt
    from src.traffic_monitor import TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficCapsule, TrafficPopover

    snap = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=64_000.0, down_bps=512_000.0, session_up_bytes=64_000, session_down_bytes=512_000),
        active_adapters=("以太网",),
        proxy=None,
        history_down=(0.0, 256_000.0, 512_000.0),
        history_up=(0.0, 32_000.0, 64_000.0),
    )

    # 1. TrafficCapsule 在浅色与深色模式下均随主题与皮肤切换材质
    for dark_flag in (False, True):
        with patch("ui.components.traffic_widget._is_dark", return_value=dark_flag):
            cap = TrafficCapsule()
            cap.update_snapshot(snap)
            cap_samples = {}
            for sid in ("crystal", "aurora", "naiwa"):
                cap.set_skin_id(sid)
                assert cap.get_skin_id() == sid
                img = QImage(cap.size(), QImage.Format_ARGB32)
                img.fill(Qt.transparent)
                cap.render(img)
                # 左侧圆角内侧留白区 (x=10, y=mid)，避开箭头与速率数字
                c = img.pixelColor(10, cap.height() // 2)
                cap_samples[sid] = (c.red(), c.green(), c.blue(), c.alpha())
            cap.close()

            nr, ng, nb, na = cap_samples["naiwa"]
            cr, cg, cb, ca = cap_samples["crystal"]
            ar, ag, ab, aa = cap_samples["aurora"]
            assert cap_samples["naiwa"] != cap_samples["crystal"]
            if dark_flag:
                assert na > 180 and nr < 80 and nr > nb
                assert ca > 180 and cr < 90 and cb >= cr
                assert aa > 180 and ar < 90 and ab > ar
            else:
                assert na > 200 and nr > 230 and ng > 215 and nr > nb + 15
                assert ca > 200 and cr > 220 and cg > 225 and cb >= cr
                assert aa > 200 and ar > 205 and ab >= ar

    # 2. TrafficPopover 在浅色与深色模式下均具备显著皮肤材质差异（含星环极光浅/深适配）
    for dark_flag in (False, True):
        with patch("ui.components.traffic_widget._is_dark", return_value=dark_flag):
            pop = TrafficPopover()
            pop.update_snapshot(snap)
            pop_body = {}
            pop_top = {}
            title_ss = {}
            for sid in ("crystal", "aurora", "naiwa"):
                pop.set_skin_id(sid)
                assert pop.get_skin_id() == sid
                pop.adjustSize()
                img = QImage(pop.size(), QImage.Format_ARGB32)
                img.fill(Qt.transparent)
                pop.render(img)
                # 卡片左侧内边距纯背景区与顶部饰条中心点
                cb_px = img.pixelColor(12, pop.height() // 2)
                ct_px = img.pixelColor(pop.width() // 2, 8)
                pop_body[sid] = (cb_px.red(), cb_px.green(), cb_px.blue(), cb_px.alpha())
                pop_top[sid] = (ct_px.red(), ct_px.green(), ct_px.blue(), ct_px.alpha())
                title_ss[sid] = pop.lblTitle.styleSheet()
            pop.close()

            assert pop_body["naiwa"] != pop_body["crystal"]
            assert title_ss["naiwa"] != title_ss["crystal"]
            # 奶蛙顶部蜂蜜金饰条（浅色与深色模式均鲜明暖黄）
            tr, tg, tb, ta = pop_top["naiwa"]
            assert ta > 200 and tr > 200 and tg > 130 and tr > tb + 80
            br, bg, bb, ba = pop_body["naiwa"]
            ar, ag, ab, aa = pop_body["aurora"]
            if not dark_flag:
                assert ba > 220 and br > 240 and bg > 215 and br > bb + 20
                assert pop_body["crystal"][2] >= pop_body["crystal"][0]
                assert aa > 220 and ar > 215 and ag > 220 and ab >= ar
                assert "#0f172a" in title_ss["aurora"]
            else:
                assert ba > 220 and br < 90 and br > bb + 12
                assert pop_body["crystal"][2] > pop_body["crystal"][0] + 8
                assert aa > 220 and ar < 60 and ab >= ar
                assert "#f1f5f9" in title_ss["aurora"]

    # 3. FloatBall.set_skin 同步胶囊与浮卡皮肤，且奶蛙胶囊留出脚底防遮挡间距
    fb = FloatBall.__new__(FloatBall)
    fb._ball_size = 108
    fb.ui = MagicMock()
    fb.ui.waterBall = WaterBall(108)
    fb.ui.waterBall.pause_animation()
    fb._traffic_capsule = TrafficCapsule()
    fb._traffic_popover = TrafficPopover()

    scr_geo = QRect(0, 0, 1920, 1040)
    pos_crystal = fb._compute_capsule_pos(QPoint(500, 300), QSize(116, 34), scr_geo)
    assert pos_crystal.y() + 6 == 300 + 108 - 8 + 1

    fb.set_skin("naiwa", persist=False)
    assert fb._traffic_capsule.get_skin_id() == "naiwa"
    assert fb._traffic_popover.get_skin_id() == "naiwa"

    pos_naiwa = fb._compute_capsule_pos(QPoint(500, 300), QSize(116, 34), scr_geo)
    assert pos_naiwa.y() + 6 == 300 + 108 - 2 + 1

    fb._traffic_capsule.close()
    fb._traffic_popover.close()
    fb.ui.waterBall.stop_animation()


def test_traffic_widgets_and_profile_follow_live_theme_switch(qapp):
    """全局 setTheme(LIGHT/DARK) 实时驱动流量胶囊、全部皮肤浮卡、波形图与托盘卡片切换配色"""
    from PySide6.QtCore import Qt
    from qfluentwidgets import FluentIcon as FIF, Theme, setTheme
    from qfluentwidgets.common.config import qconfig
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.profile import ProfileCard
    from ui.components.traffic_widget import TrafficCapsule, TrafficPopover, TrafficSparkline

    snap = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=32_000.0, down_bps=256_000.0),
        active_adapters=("以太网",),
        proxy=ProxyTrafficSnapshot(
            enabled=True,
            running=True,
            active=True,
            mode="campus",
            mode_label="校内+学术",
            proxy_up_bps=4096.0,
            proxy_down_bps=65_536.0,
        ),
        history_down=(0.0, 128_000.0, 256_000.0),
        history_up=(0.0, 16_000.0, 32_000.0),
    )

    prev_mode = qconfig.themeMode.value
    cap = TrafficCapsule()
    pop = TrafficPopover()
    spark = TrafficSparkline()
    card = ProfileCard("res/ico/favicon.ico", "24sanzhang", "24sanzhang@stu.edu.cn", "v1.4.8.3")

    try:
        cap.update_snapshot(snap)
        pop.update_snapshot(snap)
        card.onUpdateTraffic(snap, enabled=True)

        def _luma(widget, x: int, y: int) -> float:
            img = QImage(widget.size(), QImage.Format_ARGB32)
            img.fill(Qt.transparent)
            widget.render(img)
            c = img.pixelColor(x, y)
            return 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()

        for sid in ("crystal", "aurora", "naiwa"):
            cap.set_skin_id(sid)
            pop.set_skin_id(sid)
            pop.adjustSize()

            setTheme(Theme.DARK)
            qapp.processEvents()
            assert cap._dark is True
            assert pop._dark is True
            assert spark._dark is True
            dark_cap_luma = _luma(cap, 10, cap.height() // 2)
            dark_pop_luma = _luma(pop, 12, pop.height() // 2)
            dark_card_ss = card.trafficBox.styleSheet()

            setTheme(Theme.LIGHT)
            qapp.processEvents()
            assert cap._dark is False
            assert pop._dark is False
            assert spark._dark is False
            light_cap_luma = _luma(cap, 10, cap.height() // 2)
            light_pop_luma = _luma(pop, 12, pop.height() // 2)
            light_card_ss = card.trafficBox.styleSheet()

            assert light_cap_luma - dark_cap_luma > 120.0, f"{sid} capsule did not switch theme"
            assert light_pop_luma - dark_pop_luma > 120.0, f"{sid} popover did not switch theme"
            assert dark_card_ss != light_card_ss
    finally:
        cap.close()
        pop.close()
        spark.close()
        card.close()
        setTheme(prev_mode)
        qapp.processEvents()


def test_show_toast_requires_visible_standard_window_host(qapp, monkeypatch):
    """show_toast 仅在显式提供可见标准窗口 parent 时弹出，绝不回退桌面或非标准浮窗"""
    from unittest.mock import MagicMock
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QWidget
    from qfluentwidgets import InfoBar
    from src.win_float_ball import MyRoundMenu
    from ui.components.frameless_dialog import (
        FramelessDialog,
        find_toast_parent,
        is_standard_toast_host,
        show_toast,
    )
    from ui.components.traffic_widget import TrafficCapsule, TrafficPopover

    calls = []

    def fake_success(**kwargs):
        calls.append(kwargs)

    def fail_desktop_view():
        raise AssertionError("show_toast 不应再调用 InfoBar.desktopView()")

    monkeypatch.setattr(InfoBar, "success", staticmethod(fake_success))
    monkeypatch.setattr(InfoBar, "desktopView", staticmethod(fail_desktop_view))

    fake_logger = MagicMock()

    std_dlg = FramelessDialog()
    std_dlg.show()
    hidden_dlg = FramelessDialog()

    capsule = TrafficCapsule()
    capsule.show()
    popover = TrafficPopover()
    popover.show()
    fake_ball = QWidget()
    fake_ball.setObjectName("FloatBall")
    fake_ball.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
    fake_ball.show()
    menu = MyRoundMenu()
    menu.show()
    qapp.processEvents()

    try:
        # 1. parent=None 时即使已有可见标准窗口，也不自动借用宿主或弹出桌面 Toast
        show_toast("success", "无窗口", "不应显示", parent=None, logger=fake_logger)
        assert calls == []
        fake_logger.info.assert_called_with("[Toast/success] 无窗口: 不应显示")

        # 2. 非标准窗口（悬浮球/流量胶囊/流量浮卡/右键菜单）与未显示对话框均拒绝
        for bad_host in (fake_ball, capsule, popover, menu, hidden_dlg):
            assert not is_standard_toast_host(bad_host)
            show_toast("success", "非标准", "不应显示", parent=bad_host, logger=fake_logger)
        assert calls == []

        # 3. 可见标准窗口允许显示 Toast
        assert is_standard_toast_host(std_dlg)
        show_toast("success", "标准窗口", "正常显示", duration=1500, parent=std_dlg, logger=fake_logger)
        assert len(calls) == 1
        assert calls[0]["parent"] is std_dlg
        assert calls[0]["title"] == "标准窗口"

        # 4. find_toast_parent 只返回标准窗口，关闭后不再选中非标准浮窗
        non_std = [fake_ball, capsule, popover, menu, hidden_dlg]
        monkeypatch.setattr(QApplication, "activeWindow", staticmethod(lambda: None))
        monkeypatch.setattr(QApplication, "topLevelWidgets", staticmethod(lambda: [*non_std, std_dlg]))
        assert find_toast_parent() is std_dlg
        std_dlg.close()
        qapp.processEvents()

        # 关闭后的标准窗口不再接受异步回调 Toast
        show_toast("success", "已关闭", "不应显示", parent=std_dlg, logger=fake_logger)
        assert len(calls) == 1
        assert find_toast_parent() is None
    finally:
        for w in (hidden_dlg, capsule, popover, fake_ball, menu):
            w.close()
        qapp.processEvents()


def test_traffic_capsule_uniform_width_pre_sizing_and_dpi_size_guard(qapp):
    """网速胶囊单/双行保持统一宽度，启动预设代理高度无跳变，外部/DPI 尺寸漂移后自动纠正"""
    from PySide6.QtCore import QPoint, QSize
    from ui.components.traffic_widget import TrafficCapsule

    cap = TrafficCapsule()
    try:
        # 1. 单行与双行宽度严格一致
        assert cap._SINGLE_SIZE.width() == cap._DUAL_SIZE.width() == 124
        assert cap.size() == cap._SINGLE_SIZE
        assert cap.expected_size() == cap._SINGLE_SIZE

        # 2. set_has_proxy 立即切换为双行标准尺寸
        assert cap.set_has_proxy(True) is True
        assert cap.size() == cap._DUAL_SIZE
        assert cap.expected_size() == cap._DUAL_SIZE

        # 3. 模拟跨屏 DPI 导致控件尺寸漂移，sync_geometry / _enforce_logical_size 强制恢复标准尺寸
        cap.setFixedSize(QSize(186, 78))
        assert cap.size() == QSize(186, 78)
        cap.sync_geometry(QPoint(120, 140), qapp.primaryScreen())
        assert cap.size() == cap._DUAL_SIZE
        assert cap.minimumSize() == cap._DUAL_SIZE
        assert cap.maximumSize() == cap._DUAL_SIZE

        # 4. FloatBall 在插件未挂载前不提前闪烁显示胶囊；同步代理布局后立即锁定双行尺寸
        fb = FloatBall.__new__(FloatBall)
        fb._ball_size = 108
        fb.ui = MagicMock()
        fb.ui.waterBall = WaterBall(108)
        fb.ui.waterBall.pause_animation()
        fb._is_tucked = False
        fb._traffic_display_mode = "always"
        fb._traffic_ready = False
        fb._traffic_capsule = TrafficCapsule()
        fb.isVisible = lambda: True

        fb._sync_traffic_capsule_visibility()
        assert fb._traffic_capsule.isVisible() is False

        fake_pm = MagicMock()
        fake_pm.get_traffic_providers.return_value = [("WebVPN全局代理", MagicMock())]
        fb._sync_capsule_proxy_layout(fake_pm)
        assert fb._traffic_capsule.has_proxy_row() is True
        assert fb._traffic_capsule.size() == TrafficCapsule._DUAL_SIZE

        fb._traffic_capsule.close()
        fb.ui.waterBall.stop_animation()
    finally:
        cap.close()
        qapp.processEvents()


def test_guide_interface_extends_with_webvpn_proxy_plugin(qapp, monkeypatch):
    import threading
    import pyotp
    import tomlkit
    from src.plugin_manager import discover_plugins

    CfgParse.clear_cache()
    repo_root = Path(__file__).resolve().parent.parent
    recs = discover_plugins(str(repo_root / "plugins"))
    rec = next(r for r in recs if r["id"] == "WebVPN代理")
    mod = rec["module"]

    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text('["常用"]\n', encoding="utf-8")
        (tmp_path / "account_0.toml").write_text("", encoding="utf-8")

        temp_plugin_cfg = tmp_path / "webvpn_proxy_config.toml"
        monkeypatch.setattr(mod, "PLUGIN_CFG", temp_plugin_cfg)

        # 同步执行后台任务，保证测试确定性且不残留线程
        def _sync_run_bg(fn, name, callback=None, log_level=None):
            try:
                res = fn()
            except Exception as exc:
                res = exc
            if callable(callback):
                callback(res)

        monkeypatch.setattr(mod, "_run_bg", _sync_run_bg)

        # 构造不启动真实子进程与 HTTP 请求的插件实例
        plg = rec["cls"]()
        plg._status_lock = threading.Lock()
        plg._cached_status = None
        plg.auto_start = True
        plg.proxy_port = 18118
        plg.control_port = 18119
        plg.enable_poll_log = False
        fake_webvpn = MagicMock(name="", password="", key="", twfid="")
        fake_webvpn.name = ""
        fake_webvpn.password = ""
        fake_webvpn.key = ""
        fake_webvpn.twfid = ""
        plg.api = MagicMock(webvpn=fake_webvpn, logger=MagicMock())

        plg.fetch_status = MagicMock(side_effect=lambda: plg.get_cached_status())
        plg.set_mode = MagicMock(return_value=(True, "已切换为 全局模式"))
        plg.update_settings = MagicMock(return_value=(True, "设置已更新"))
        plg.cert_action = MagicMock(return_value=(True, "根证书已安装到系统"))
        plg.sync_webvpn_login = MagicMock(return_value=(True, "WebVPN 登录态已同步到代理内核"))
        plg.start_daemon = MagicMock(return_value=(True, "已启动"))
        plg.stop_daemon = MagicMock(return_value=(True, "已停止"))

        fake_pm = MagicMock()
        fake_pm.get_plugin_entries.return_value = []
        fake_pm.get_guide_providers.return_value = [
            {"id": "WebVPN代理", "name": "WebVPN全局代理", "object": plg}
        ]

        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.4.8.3", pm=fake_pm, host=None)
            try:
                gi = win.guideInterface
                # 1. 带代理插件时保持 4 步向导，代理作为第 2 步（WebVPN）内嵌额外配置区块，并在顶部出现代理状态徽章
                assert len(gi.stepPills) == 4
                assert gi.stack.count() == 4
                webvpn_exts = gi.get_step_extensions("webvpn")
                assert len(webvpn_exts) == 1
                assert webvpn_exts[0]["id"] == "webvpn_proxy"
                assert gi._ext_containers["webvpn"].isHidden() is False
                assert "webvpn_proxy" in gi._plugin_chips
                assert "代理:" in gi._plugin_chips["webvpn_proxy"].text()

                sec = webvpn_exts[0]["section"]
                pw = webvpn_exts[0]["ext_widget"]

                # 2. 第 1 步保存后进入第 2 步（WebVPN），同时承载基础表单与内嵌代理额外配置
                gi.editWifiName.setText("24sanzhang")
                gi.editWifiPwd.setText("secret_wifi")
                gi._on_save_wifi_and_next()
                assert gi.stack.currentIndex() == 1
                qapp.processEvents()

                # 3. 折叠 / 展开切换：默认展开，折叠后隐藏内容区、停表并收紧高度，再展开恢复
                assert sec.is_expanded() is True
                assert sec._body.isHidden() is False
                expanded_h = gi.stack.height()
                sec.set_expanded(False)
                qapp.processEvents()
                assert sec.is_expanded() is False
                assert sec._body.isHidden() is True
                assert pw._timer.isActive() is False
                collapsed_h = gi.stack.height()
                assert collapsed_h < expanded_h
                sec.set_expanded(True)
                qapp.processEvents()
                assert sec.is_expanded() is True
                assert sec._body.isHidden() is False
                assert gi.stack.height() > collapsed_h + 100

                # 4. 未填上方 WebVPN 凭据时提示在上方填写，点同步登录不会调用 sync_webvpn_login
                assert "上方" in pw.pillAuth.text()
                pw._on_sync_auth_clicked()
                plg.sync_webvpn_login.assert_not_called()

                # 填写上方 WebVPN 凭据（暂不点“保存并下一步”）：实时更新为“待同步”，点同步登录自动先保存并停留在第 2 步
                gi._copy_wifi_user_to_vpn()
                secret = pyotp.random_base32()
                gi.editVpnPwd.setText("vpn_pwd")
                gi.editVpnKey.setText(secret)
                assert "待同步" in pw.pillAuth.text() or "已登录" in pw.pillAuth.text()

                pw._on_sync_auth_clicked()
                assert CfgParse(str(tmp_path / "main.toml")).get("webvpn", "name") == "24sanzhang"
                assert gi.stack.currentIndex() == 1
                plg.sync_webvpn_login.assert_called_once_with(force=True)

                # 5. 内核未运行态：运行时开关禁用，但自启开关可用且落盘到临时 config.toml
                assert pw.cmbMode.isEnabled() is False
                assert pw.swSysProxy.isEnabled() is False
                assert pw.swAutoStart.isEnabled() is True
                pw.swAutoStart.setChecked(False)
                assert plg.auto_start is False
                assert tomlkit.loads(temp_plugin_cfg.read_text(encoding="utf-8"))["proxy"]["auto_start"] is False

                # 6. 内核运行态（未安装证书）：运行时控件启用、模式切换与系统代理联动 proxy_enabled
                plg._set_cached_status({
                    "proxy_addr": "127.0.0.1:18118",
                    "proxy_running": True,
                    "system_proxy_active": False,
                    "config": {
                        "mode": "campus",
                        "proxy_port": 18118,
                        "tun_enabled": False,
                        "include_academic": True,
                        "direct_passthrough": True,
                        "allow_lan": False,
                    },
                    "auth": {"has_twfid": False, "session_expired": False},
                    "ca": {"installed": False},
                    "tun_status": {"running": False},
                })
                pw.refresh_state()
                gi._on_plugin_ext_state_changed()
                assert pw.cmbMode.isEnabled() is True
                assert pw.swSysProxy.isEnabled() is True
                assert pw.is_completed() is False
                assert "待装证书" in gi._plugin_chips["webvpn_proxy"].text()
                assert sec.headerPill is not None and "运行中" in sec.headerPill.text()

                # 切换模式 -> set_mode("all")
                all_idx = next(i for i in range(pw.cmbMode.count()) if pw.cmbMode.itemData(i) == "all")
                pw.cmbMode.setCurrentIndex(all_idx)
                plg.set_mode.assert_called_with("all")

                # 开启系统代理 -> 联动 proxy_enabled=True
                pw.swSysProxy.setChecked(True)
                plg.update_settings.assert_called_with({"proxy_enabled": True, "system_proxy": True})

                # 7. 安装根证书并同步登录后，欢迎徽章与状态切为就绪态
                plg._set_cached_status({
                    "proxy_addr": "127.0.0.1:18118",
                    "proxy_running": True,
                    "system_proxy_active": True,
                    "config": {
                        "mode": "campus",
                        "proxy_port": 18118,
                        "tun_enabled": False,
                        "include_academic": True,
                        "direct_passthrough": True,
                        "allow_lan": False,
                    },
                    "auth": {"has_twfid": True, "session_expired": False},
                    "ca": {"installed": True},
                    "tun_status": {"running": False},
                })
                pw.refresh_state()
                gi._on_plugin_ext_state_changed()
                assert pw.is_completed() is True
                assert "系统代理" in gi._plugin_chips["webvpn_proxy"].text()

                # 8. 第 2 步保存并下一步进入第 3 步（外观与习惯），且主题刷新正常
                gi._on_save_vpn_and_next()
                assert gi.stack.currentIndex() == 2
                assert pw._timer.isActive() is False
                gi.refresh_theme()

                # 9. 动态禁用代理插件后移除第 2 步内嵌额外配置区块与欢迎徽章，保持 4 步结构不变
                fake_pm.get_guide_providers.return_value = []
                gi.sync_plugin_extensions()
                assert gi.get_step_extensions("webvpn") == []
                assert gi._ext_containers["webvpn"].isHidden() is True
                assert len(gi.stepPills) == 4
                assert gi.stack.count() == 4
                assert not gi._plugin_chips
            finally:
                win.close()
                qapp.processEvents()


def test_theme_moved_to_skin_interface_and_guide_full_preferences(qapp):
    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text("", encoding="utf-8")

        fake_host = MagicMock()
        with (
            patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)),
            patch.object(sw_mod, "setTheme") as mock_set_theme,
        ):
            win = sw_mod.SettingsWindow(version="v1.4.8.3", pm=None, host=fake_host)
            try:
                assert not hasattr(win.generalInterface, "cmbTheme")
                assert hasattr(win.skinInterface, "cmbTheme")

                gi = win.guideInterface

                # 主题切换联动外观与皮肤页
                gi.cmbGuideTheme.setCurrentIndex(2)
                assert win.skinInterface.cmbTheme.currentIndex() == 2
                assert CfgParse(str(tmp_path / "main.toml")).get("ui", "theme") == "dark"
                assert mock_set_theme.called

                # 实时网速显示模式联动
                off_idx = gi.cmbGuideTraffic.findData("off")
                assert off_idx >= 0
                gi.cmbGuideTraffic.setCurrentIndex(off_idx)
                fake_host.set_traffic_display_mode.assert_called_with("off", persist=False)
                assert CfgParse(str(tmp_path / "main.toml")).get("ui", "traffic_display") == "off"
                assert win.skinInterface.cmbTrafficMode.currentData() == "off"

                # 状态检查间隔联动
                gi.spinGuideInterval.setValue(120)
                assert CfgParse(str(tmp_path / "main.toml")).get("main", "timer_interval") == 120000
                fake_host.update_timer.setInterval.assert_called_with(120000)
                assert win.generalInterface.spinInterval.value() == 120

                # 自动检查更新联动
                gi.swGuideAutoUpdate.setChecked(False)
                assert CfgParse(str(tmp_path / "main.toml")).get("update", "auto_check") is False
                assert win.generalInterface.switchAutoUpdate.isChecked() is False

                # 管理员启动：源码运行拦截回弹；打包运行正常落盘并同步常规页
                with patch("ui.windows.guide_interface.is_source", return_value=True):
                    gi.swGuideAdmin.setChecked(True)
                    assert gi.swGuideAdmin.isChecked() is False
                    assert CfgParse(str(tmp_path / "main.toml")).get("startup", "run_as_admin") is not True

                with patch("ui.windows.guide_interface.is_source", return_value=False):
                    gi.swGuideAdmin.setChecked(True)
                    assert CfgParse(str(tmp_path / "main.toml")).get("startup", "run_as_admin") is True
                    assert win.generalInterface.switchAdmin.isChecked() is True

                # 仅网速胶囊模式联动
                cap_idx = gi.cmbGuideTraffic.findData("capsule")
                assert cap_idx >= 0
                gi.cmbGuideTraffic.setCurrentIndex(cap_idx)
                fake_host.set_traffic_display_mode.assert_called_with("capsule", persist=False)
                assert CfgParse(str(tmp_path / "main.toml")).get("ui", "traffic_display") == "capsule"
                assert win.skinInterface.cmbTrafficMode.currentData() == "capsule"

                # 第 3 步表单左对齐（状态检查间隔输入框不再居中漂浮）
                win.resize(920, 960)
                win.show()
                gi.set_step(2)
                gi.refresh_theme()
                qapp.processEvents()
                skin_x = gi.cmbGuideSkin.mapTo(gi.wizardCard, QPoint(0, 0)).x()
                spin_x = gi.spinGuideInterval.mapTo(gi.wizardCard, QPoint(0, 0)).x()
                assert abs(skin_x - spin_x) <= 2
            finally:
                win.close()
                qapp.processEvents()


def test_tray_menu_never_clips_or_scrolls_when_profile_card_grows(qapp):
    """托盘 ProfileCard 随实时网速/代理行增高时，托盘菜单视图同步增高且不出现底部裁切滚动。"""
    from PySide6.QtWidgets import QWidget
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from src.tray import Tray

    host = QWidget()
    tray = Tray(parent=host, version="v1.4.8.3")
    try:
        tray.menu.show()
        qapp.processEvents()
        base_menu_h = tray.menu.height()
        assert tray.menu.view.verticalScrollBar().maximum() == 0

        snap_sys = TrafficSnapshot(
            timestamp=1.0,
            system=TrafficRate(up_bps=12_000.0, down_bps=96_000.0, session_up_bytes=0, session_down_bytes=0),
            active_adapters=("以太网",),
            proxy=None,
        )
        tray.set_traffic_enabled(True)
        tray.on_traffic_update(snap_sys)
        tray.onMenuShow()
        qapp.processEvents()
        sys_menu_h = tray.menu.height()
        assert sys_menu_h > base_menu_h
        assert tray.menu.view.verticalScrollBar().maximum() == 0

        snap_proxy = TrafficSnapshot(
            timestamp=2.0,
            system=TrafficRate(up_bps=12_000.0, down_bps=96_000.0, session_up_bytes=0, session_down_bytes=0),
            active_adapters=("以太网",),
            proxy=ProxyTrafficSnapshot(enabled=True, running=True, proxy_up_bps=4096.0, proxy_down_bps=8192.0),
        )
        tray.on_traffic_update(snap_proxy)
        tray.onMenuShow()
        qapp.processEvents()
        proxy_menu_h = tray.menu.height()
        assert proxy_menu_h > sys_menu_h
        assert tray.menu.view.verticalScrollBar().maximum() == 0

        # 隐藏状态下切回关闭，再弹出时高度应回缩且仍无滚动条
        tray.menu.hide()
        tray.set_traffic_enabled(False)
        tray.onMenuShow()
        tray.menu.show()
        qapp.processEvents()
        assert tray.menu.height() == base_menu_h
        assert tray.menu.view.verticalScrollBar().maximum() == 0
    finally:
        tray.menu.close()
        tray.hide()
        host.close()
        qapp.processEvents()


def test_float_ball_capsule_only_traffic_mode(qapp):
    """实时网速「仅网速胶囊」模式：常驻胶囊可见、监控与托盘保持开启、悬停/点击不弹详细浮卡且恢复原生 tooltip。"""
    from PySide6.QtCore import Qt
    from qfluentwidgets import RoundMenu
    from src.win_float_ball import _normalize_traffic_mode

    assert _normalize_traffic_mode("capsule") == "capsule"

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "main.toml"
        cfg_path.write_text('[main]\ncurrent_account = 0\n[ui]\ntraffic_display = "always"\n', encoding="utf-8")

        fb = FloatBall.__new__(FloatBall)
        fb.main_cfg = CfgParse(str(cfg_path))
        fb._ball_size = 108
        fb.ui = MagicMock()
        fb.ui.waterBall = WaterBall(108)
        fb.ui.waterBall.pause_animation()
        fb._edge_snap_enabled = True
        fb._edge_auto_hide = True
        fb._traffic_display_mode = "always"
        fb._traffic_ready = True
        fb._is_tucked = False
        fb._FloatBall__is_dragging = False
        fb._last_wifi_tip = "Touda WiFi · 剩余 50 GiB"
        fb._appearance_menu = RoundMenu()
        fb.traffic_monitor = MagicMock()
        fb.tray = MagicMock()
        fb._traffic_capsule = MagicMock()
        fb._traffic_capsule.isVisible.return_value = False
        fb._traffic_popover = MagicMock()
        fb._traffic_popover.isVisible.return_value = True
        fb._popover_show_timer = MagicMock()
        fb._popover_hide_timer = MagicMock()
        fb._hide_timer = MagicMock()
        fb.isVisible = lambda: True
        fb._is_menu_open = lambda: False
        fb._sync_traffic_capsule_geometry = MagicMock()

        try:
            # 通过右键菜单切换为「仅网速胶囊」
            fb._repopulate_appearance_menu()
            traffic_sub = next(m for m in fb._appearance_menu._subMenus if "实时流量" in m.title())
            cap_act = next(a for a in traffic_sub.actions() if "仅网速胶囊" in a.text())
            cap_act.trigger()

            assert fb.get_traffic_display_mode() == "capsule"
            CfgParse.clear_cache()
            assert CfgParse(str(cfg_path)).get("ui", "traffic_display") == "capsule"

            # 监控与托盘实时流量保持开启；胶囊显示且指针为普通箭头；已打开浮卡被隐藏；原生 tooltip 恢复
            fb.traffic_monitor.set_enabled.assert_called_with(True)
            fb.tray.set_traffic_enabled.assert_called_with(True)
            fb._traffic_popover.hide.assert_called()
            fb._traffic_capsule.show.assert_called()
            fb._traffic_capsule.setCursor.assert_called_with(Qt.ArrowCursor)
            assert fb.ui.waterBall.toolTip() == "Touda WiFi · 剩余 50 GiB"

            # 悬停与点击胶囊均不弹出详细浮卡
            fb._traffic_popover.isVisible.return_value = False
            fb._traffic_popover.show.reset_mock()
            fb._popover_show_timer.start.reset_mock()
            fb._on_traffic_widget_hover(True)
            fb._popover_show_timer.start.assert_not_called()
            fb._show_traffic_popover()
            fb._toggle_traffic_popover()
            fb._traffic_popover.show.assert_not_called()
        finally:
            fb.ui.waterBall.stop_animation()


def test_tray_menu_avoids_taskbar_and_stays_on_top(qapp):
    """托盘右键菜单始终置顶并严格避让四边任务栏、自动隐藏任务栏及动态增高场景。"""
    from PySide6.QtCore import QPoint, QRect, Qt
    from PySide6.QtWidgets import QWidget
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from src.tray import Tray

    class _FakeScreen:
        def __init__(self, geo: QRect, avail: QRect):
            self._geo = geo
            self._avail = avail

        def geometry(self) -> QRect:
            return QRect(self._geo)

        def availableGeometry(self) -> QRect:
            return QRect(self._avail)

    def _visible_rect(menu) -> QRect:
        m = menu.layout().contentsMargins()
        return QRect(
            menu.pos().x() + m.left(),
            menu.pos().y() + m.top(),
            menu.width() - m.left() - m.right(),
            menu.height() - m.top() - m.bottom(),
        )

    host = QWidget()
    tray = Tray(parent=host, version="v1.4.8.3")
    try:
        # 1. 必须启用 WindowStaysOnTopHint，防止 Z 序落到任务栏或悬浮球下方
        assert bool(tray.menu.windowFlags() & Qt.WindowStaysOnTopHint)

        # 2. 底部任务栏场景（1920x1080，底部任务栏 48px）：菜单落在任务栏区域时应上移至工作区上方
        bottom_bar_scr = _FakeScreen(QRect(0, 0, 1920, 1080), QRect(0, 0, 1920, 1032))
        tray.menu._target_screen = lambda: bottom_bar_scr
        tray.menu.move(1800, 900)
        tray.menu.show()
        qapp.processEvents()
        vis = _visible_rect(tray.menu)
        assert vis.bottom() <= 1031 - 4
        assert vis.right() <= 1919 - 4

        # 3. 菜单显示期间 ProfileCard 因代理开启而增高，仍应保持在任务栏上方
        snap_proxy = TrafficSnapshot(
            timestamp=2.0,
            system=TrafficRate(up_bps=12_000.0, down_bps=96_000.0, session_up_bytes=0, session_down_bytes=0),
            active_adapters=("以太网",),
            proxy=ProxyTrafficSnapshot(enabled=True, running=True, proxy_up_bps=4096.0, proxy_down_bps=8192.0),
        )
        tray.set_traffic_enabled(True)
        tray.on_traffic_update(snap_proxy)
        qapp.processEvents()
        vis_grown = _visible_rect(tray.menu)
        assert vis_grown.bottom() <= 1031 - 4
        assert tray.menu.view.verticalScrollBar().maximum() == 0

        # 4. 顶部与左侧任务栏场景
        top_bar_scr = _FakeScreen(QRect(0, 0, 1920, 1080), QRect(0, 48, 1920, 1032))
        tray.menu._target_screen = lambda: top_bar_scr
        tray.menu.move(100, 0)
        tray.menu.clamp_to_available_screen()
        assert _visible_rect(tray.menu).top() >= 48 + 4

        left_bar_scr = _FakeScreen(QRect(0, 0, 1920, 1080), QRect(64, 0, 1856, 1080))
        tray.menu._target_screen = lambda: left_bar_scr
        tray.menu.move(0, 200)
        tray.menu.clamp_to_available_screen()
        assert _visible_rect(tray.menu).left() >= 64 + 4

        # 5. 自动隐藏任务栏场景：availableGeometry == geometry，但托盘图标紧贴屏幕底边
        autohide_scr = _FakeScreen(QRect(0, 0, 1920, 1080), QRect(0, 0, 1920, 1080))
        tray.menu._target_screen = lambda: autohide_scr
        tray.menu._tray_rect_provider = lambda: QRect(1600, 1032, 32, 48)
        tray.menu.move(1600, 950)
        tray.menu.clamp_to_available_screen()
        assert _visible_rect(tray.menu).bottom() <= 1031 - 4
    finally:
        tray.menu.close()
        tray.hide()
        host.close()
        qapp.processEvents()


def test_traffic_popover_proxy_controls_and_single_line_direct_speed(qapp):
    """悬浮卡片支持切换代理模式、开关代理/内核，且直连透传网速在任意大流量下始终单行不换行"""
    from PySide6.QtCore import Qt
    from qfluentwidgets import FluentIcon as FIF, Theme, setTheme
    from qfluentwidgets.common.config import qconfig
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficPopover

    def _make_snap(
        *,
        running: bool = True,
        mode: str = "campus",
        proxy_running: bool = True,
        system_proxy_active: bool = False,
        tun_enabled: bool = False,
        tun_running: bool = False,
        direct_passthrough: bool = True,
        direct_down_bps: float = 0.0,
        direct_up_bps: float = 0.0,
        direct_total_down: int = 0,
        direct_total_up: int = 0,
    ) -> TrafficSnapshot:
        return TrafficSnapshot(
            timestamp=1.0,
            system=TrafficRate(up_bps=32_000.0, down_bps=256_000.0, session_up_bytes=1024, session_down_bytes=2048),
            active_adapters=("以太网",),
            proxy=ProxyTrafficSnapshot(
                enabled=True,
                running=running,
                active=proxy_running or tun_running,
                mode=mode,
                mode_label={"campus": "校内+学术", "all": "全局模式", "direct": "直连模式"}.get(mode, "未运行"),
                proxy_up_bps=4096.0,
                proxy_down_bps=65_536.0,
                proxy_total_up=8192,
                proxy_total_down=131_072,
                direct_down_bps=direct_down_bps,
                direct_up_bps=direct_up_bps,
                direct_total_down=direct_total_down,
                direct_total_up=direct_total_up,
                proxy_running=proxy_running,
                system_proxy_active=system_proxy_active,
                tun_enabled=tun_enabled,
                tun_running=tun_running,
                direct_passthrough=direct_passthrough,
            ),
            history_down=(0.0, 128_000.0, 256_000.0),
            history_up=(0.0, 16_000.0, 32_000.0),
            proxy_history_down=(0.0, 32_768.0, 65_536.0),
            proxy_history_up=(0.0, 2048.0, 4096.0),
        )

    prev_mode = qconfig.themeMode.value
    pop = TrafficPopover()
    try:
        # 1. 直连透传位于实时网络流量下方，在零速与极大速率/累计下始终保持单行且浮卡总高不抖动
        assert pop.lblDirectDetail.wordWrap() is False
        assert pop.lblDirectDetail.parentWidget() is pop.sysContainer
        pop.update_snapshot(_make_snap(direct_down_bps=0.0, direct_up_bps=0.0))
        assert pop.lblDirectDetail.isHidden() is False
        pop.adjustSize()
        h_zero = pop.height()
        assert pop.lblDirectDetail.height() <= 24
        assert "直连透传" in pop.lblDirectDetail.text()

        for d_bps, u_bps, d_tot, u_tot in (
            (12.3 * 1024 * 1024, 856 * 1024, int(123.4 * 1024 * 1024), int(56.7 * 1024 * 1024)),
            (99.9 * 1024 * 1024, 99.9 * 1024 * 1024, int(999.9 * 1024 * 1024), int(999.9 * 1024 * 1024)),
            (9.99 * 1024**3, 9.99 * 1024**3, int(12.34 * 1024**4), int(12.34 * 1024**4)),
        ):
            pop.update_snapshot(
                _make_snap(
                    direct_down_bps=d_bps,
                    direct_up_bps=u_bps,
                    direct_total_down=d_tot,
                    direct_total_up=u_tot,
                )
            )
            pop.adjustSize()
            assert pop.lblDirectDetail.height() <= 24
            assert pop.height() == h_zero
            assert "直连透传" in pop.lblDirectDetail.text()
            assert "直连透传" in pop.lblDirectDetail.toolTip()

        # 2. 内核未运行：模式与开关禁用，电源按钮为「启动内核」，点击触发 proxyDaemonRequested(True)
        daemon_reqs = []
        mode_reqs = []
        switch_reqs = []
        pop.proxyDaemonRequested.connect(daemon_reqs.append)
        pop.proxyModeRequested.connect(mode_reqs.append)
        pop.proxySwitchRequested.connect(lambda k, v: switch_reqs.append((k, v)))

        pop.update_snapshot(_make_snap(running=False, mode="", proxy_running=False))
        assert pop.btnProxyPower.isEnabled() is True
        assert pop.btnProxyPower.text() == "启动内核"
        assert pop.btnModeCampus.isEnabled() is False
        assert pop.btnProxyLocal.isEnabled() is False
        assert pop.btnProxySystem.isEnabled() is False
        assert pop.btnProxyTun.isEnabled() is False
        assert pop.btnProxyDirect.isEnabled() is False
        assert pop.btnProxyDirect.isChecked() is False
        assert pop.lblDirectDetail.isHidden() is False
        pop.btnProxyPower.click()
        assert daemon_reqs == [True]

        # 3. 内核运行中：切换模式与开关代理（含允许直连透传）
        pop.update_snapshot(
            _make_snap(
                running=True,
                mode="campus",
                proxy_running=True,
                system_proxy_active=False,
                tun_enabled=False,
                direct_passthrough=True,
            )
        )
        assert pop.btnProxyPower.text() == "停止"
        assert pop.btnModeCampus.isChecked() is True
        assert pop.btnModeAll.isChecked() is False
        assert pop.btnProxyLocal.isChecked() is True
        assert pop.btnProxySystem.isChecked() is False
        assert pop.btnProxyTun.isChecked() is False
        assert pop.btnProxyDirect.isChecked() is True
        assert "允许直连透传" in pop.btnProxyDirect.text()
        assert "已开启" in pop.lblDirectDetail.toolTip()

        # 点击已激活模式不重复发射，点击其他模式发射 proxyModeRequested
        pop.btnModeCampus.click()
        assert mode_reqs == []
        pop.btnModeAll.click()
        assert mode_reqs == ["all"]

        # 点击开关发射 (kind, target)，且未获后端确认前不误锁视觉态
        pop.btnProxyLocal.click()
        pop.btnProxySystem.click()
        pop.btnProxyTun.click()
        pop.btnProxyDirect.click()
        assert switch_reqs == [
            ("local", False),
            ("system_proxy", True),
            ("tun", True),
            ("direct_passthrough", False),
        ]
        assert pop.btnProxySystem.isChecked() is False
        assert pop.btnProxyTun.isChecked() is False
        assert pop.btnProxyDirect.isChecked() is True

        # 后端确认关闭直连透传后，开关取消勾选且 tooltip 显示已阻断
        pop.update_snapshot(
            _make_snap(
                running=True,
                mode="campus",
                proxy_running=True,
                direct_passthrough=False,
            )
        )
        assert pop.btnProxyDirect.isChecked() is False
        assert "已阻断" in pop.lblDirectDetail.toolTip()
        pop.btnProxyDirect.click()
        assert switch_reqs[-1] == ("direct_passthrough", True)

        pop.btnProxyPower.click()
        assert daemon_reqs == [True, False]

        # 4. 异步 busy 保护：中间快照到达时仍保持 busy 提示与禁用态；失败后显示错误并在恢复后可用
        pop.begin_proxy_action("切换中…")
        assert pop.lblProxyMode.text() == "切换中…"
        assert pop.btnModeAll.isEnabled() is False
        pop.update_snapshot(_make_snap(running=True, mode="campus"))
        assert pop.lblProxyMode.text() == "切换中…"
        assert pop.btnModeAll.isEnabled() is False

        pop.finish_proxy_action(False, "端口被占用")
        assert pop.lblProxyMode.text() == "操作失败"
        assert "端口被占用" in pop.lblProxyMode.toolTip()
        assert pop.btnModeAll.isEnabled() is True

        pop.finish_proxy_action(True, "")
        assert pop.lblProxyMode.text() == "本地代理"

        # 5. FloatBall 分发：覆盖异步回调、同步立即回调（不得卡死 busy）与取消回调
        fb = FloatBall.__new__(FloatBall)
        fb._traffic_popover = pop
        fb.traffic_monitor = MagicMock()
        fb.refresh_network_display = MagicMock()
        fb.pm = MagicMock()

        # 5a. 同步立即完成回调 -> 结束后不处于 busy
        def _sync_ctrl(action, value=None, on_done=None):
            if callable(on_done):
                on_done(True, "ok")
            return True

        fb.pm.control_proxy.side_effect = _sync_ctrl
        fb._on_popover_proxy_mode_requested("all")
        assert pop._proxy_action_busy is False
        fb.traffic_monitor.refresh_now.assert_called()

        # 5b. 异步挂起回调 -> 进入 busy，回调后解除
        held_cb = []

        def _async_ctrl(action, value=None, on_done=None):
            held_cb.append(on_done)
            return True

        fb.pm.control_proxy.side_effect = _async_ctrl
        fb._on_popover_proxy_switch_requested("system_proxy", True)
        assert pop._proxy_action_busy is True
        held_cb[0](True, "ok")
        assert pop._proxy_action_busy is False

        # 5c. 用户取消（如 UAC 拒绝）返回 False -> 不进入 busy
        fb.pm.control_proxy.side_effect = lambda action, value=None, on_done=None: False
        fb._on_popover_proxy_switch_requested("tun", True)
        assert pop._proxy_action_busy is False

        # 5d. 允许直连透传开关正确分发 set_direct_passthrough
        fb.pm.control_proxy.reset_mock()
        fb.pm.control_proxy.side_effect = _sync_ctrl
        fb._on_popover_proxy_switch_requested("direct_passthrough", False)
        assert fb.pm.control_proxy.call_args.args == ("set_direct_passthrough",)
        assert fb.pm.control_proxy.call_args.kwargs["value"] is False
        assert pop._proxy_action_busy is False

        # 6. 全皮肤 × 深浅色离屏渲染验证 & 2×2 按钮无文本截断
        pop.update_snapshot(
            _make_snap(
                running=True,
                mode="all",
                proxy_running=True,
                system_proxy_active=True,
                tun_enabled=False,
                direct_passthrough=True,
            )
        )
        for theme in (Theme.DARK, Theme.LIGHT):
            setTheme(theme)
            qapp.processEvents()
            for sid in ("crystal", "aurora", "naiwa"):
                pop.set_skin_id(sid)
                pop.adjustSize()
                assert (
                    pop.btnProxyDirect.fontMetrics().horizontalAdvance(pop.btnProxyDirect.text())
                    <= pop.btnProxyDirect.width() - 8
                )
                img = QImage(pop.size(), QImage.Format_ARGB32)
                img.fill(Qt.transparent)
                pop.render(img)
                assert not img.isNull()
    finally:
        pop.close()
        setTheme(prev_mode)
        qapp.processEvents()


def test_traffic_popover_dual_column_layout_and_shortcuts(qapp):
    """悬浮卡片在启用代理时自动展开为横向双栏，并在底部支持 1×4 / 2×2 插件快捷入口条。"""
    from PySide6.QtCore import Qt
    from qfluentwidgets import FluentIcon as FIF, Theme, setTheme
    from qfluentwidgets.common.config import qconfig
    from src.plugin_manager import Manager
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficPopover

    snap_single = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=32_000.0, down_bps=256_000.0, session_up_bytes=1024, session_down_bytes=2048),
        active_adapters=("WLAN",),
        proxy=None,
        history_down=(0.0, 128_000.0, 256_000.0),
        history_up=(0.0, 16_000.0, 32_000.0),
    )
    snap_dual = TrafficSnapshot(
        timestamp=2.0,
        system=TrafficRate(up_bps=32_000.0, down_bps=256_000.0, session_up_bytes=1024, session_down_bytes=2048),
        active_adapters=("WLAN",),
        proxy=ProxyTrafficSnapshot(
            enabled=True,
            running=True,
            active=True,
            mode="campus",
            mode_label="校内+学术",
            proxy_up_bps=4096.0,
            proxy_down_bps=65_536.0,
            proxy_running=True,
            direct_passthrough=True,
        ),
        history_down=(0.0, 128_000.0, 256_000.0),
        history_up=(0.0, 16_000.0, 32_000.0),
        proxy_history_down=(0.0, 32_768.0, 65_536.0),
        proxy_history_up=(0.0, 2048.0, 4096.0),
    )

    prev_mode = qconfig.themeMode.value
    pop = TrafficPopover()
    try:
        # 1. 无代理：单栏 308px，竖向分隔线、直连透传条与代理开关条隐藏
        pop.update_snapshot(snap_single)
        pop.adjustSize()
        assert pop.is_dual_mode() is False
        assert pop.width() == TrafficPopover._CARD_WIDTH_SINGLE
        assert pop.columnDivider.isHidden() is True
        assert pop.lblDirectDetail.isHidden() is True
        assert pop.proxyControlsBox.isHidden() is True
        assert pop.shortcutContainer.isHidden() is True

        # 2. 有代理：展开 50/50 对称双栏 600px，左右波形与底部条严格等高，1×4 代理开关同排无截断
        pop.update_snapshot(snap_dual)
        pop.show()
        pop.adjustSize()
        qapp.processEvents()
        assert pop.is_dual_mode() is True
        assert pop.width() == TrafficPopover._CARD_WIDTH_DUAL
        assert pop.columnDivider.isHidden() is False
        assert pop.lblDirectDetail.isHidden() is False
        assert pop.proxyControlsBox.isHidden() is False
        assert pop.lblDirectDetail.parentWidget() is pop.sysContainer
        assert pop.lblDirectDetail.y() > pop.sysSparkline.y() > pop.lblTitle.y()
        assert pop.sysSparkline.height() == pop.proxySparkline.height()
        assert pop.lblDirectDetail.height() == pop._modeSegFrame.height()
        sw_btns = (pop.btnProxyLocal, pop.btnProxySystem, pop.btnProxyTun, pop.btnProxyDirect)
        assert len({b.y() for b in sw_btns}) == 1
        for b in sw_btns:
            assert b.fontMetrics().horizontalAdvance(b.text()) <= b.width() - 8
        assert pop.height() < 360

        # 3. 注入右下角面板入口：位于 lblFooter 右侧同行（双栏/单栏均在右下角），不再有旧 4 按钮网格
        from qfluentwidgets import FluentIcon as FIF

        clicked = []
        shortcuts = [
            {
                "id": "stu_assistant",
                "label": "汕大助手",
                "icon": FIF.APPLICATION,
                "badge": "5·待缴",
                "tone": "warning",
                "tooltip": "打开汕大助手工作台",
                "callback": lambda: clicked.append("stu_assistant"),
            },
        ]
        pop.set_shortcuts(shortcuts)
        pop.adjustSize()
        qapp.processEvents()
        assert pop.shortcutContainer.isHidden() is False
        assert not hasattr(pop, "shortcutDivider")
        assert len(pop._shortcut_buttons) == 1
        panel_btn = pop._shortcut_buttons[0][0]
        assert panel_btn.text() == "汕大助手 · 5·待缴"
        assert not panel_btn.icon().isNull()
        assert pop.shortcutContainer.x() > pop.lblFooter.x()
        assert abs(pop.shortcutContainer.y() - pop.lblFooter.y()) <= 16

        # 三皮肤 × 深浅色离屏渲染验证 + 按钮图标明暗同步
        def _btn_icon_luma(btn) -> float:
            img = btn.icon().pixmap(16, 16).toImage()
            tot = cnt = 0
            for y in range(img.height()):
                for x in range(img.width()):
                    c = img.pixelColor(x, y)
                    if c.alpha() > 20:
                        tot += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
                        cnt += 1
            return tot / cnt if cnt else -1.0

        setTheme(Theme.LIGHT)
        qapp.processEvents()
        pop.set_skin_id("crystal")
        light_btn_luma = _btn_icon_luma(panel_btn)
        setTheme(Theme.DARK)
        qapp.processEvents()
        dark_btn_luma = _btn_icon_luma(panel_btn)
        assert dark_btn_luma > light_btn_luma + 60.0

        for theme in (Theme.DARK, Theme.LIGHT):
            setTheme(theme)
            qapp.processEvents()
            for sid in ("crystal", "aurora", "naiwa"):
                pop.set_skin_id(sid)
                pop.adjustSize()
                img = QImage(pop.size(), QImage.Format_ARGB32)
                img.fill(Qt.transparent)
                pop.render(img)
                assert not img.isNull()

        # 切回单栏：按钮仍紧贴卡片右下角且位于 lblFooter 右侧
        pop.update_snapshot(snap_single)
        pop.adjustSize()
        qapp.processEvents()
        assert pop.is_dual_mode() is False
        assert pop.shortcutContainer.x() > pop.lblFooter.x()

        # 4. FloatBall 点击快捷入口：收起浮卡并异步派发回调
        fb = FloatBall.__new__(FloatBall)
        fb._traffic_popover = pop
        fb._hide_traffic_popover = MagicMock()
        pop.shortcutTriggered.connect(fb._on_popover_shortcut_triggered)
        panel_btn.click()
        qapp.processEvents()
        fb._hide_traffic_popover.assert_called_once()
        assert clicked == ["stu_assistant"]

        # 5. 清空快捷入口自动隐藏右下角按钮容器
        pop.set_shortcuts([])
        assert pop.shortcutContainer.isHidden() is True

        # 6. Manager.get_popover_shortcuts 异常隔离与 icon 字段透传
        mgr = Manager.__new__(Manager)
        bad_plg = MagicMock()
        bad_plg.get_popover_shortcuts.side_effect = RuntimeError("boom")
        good_plg = MagicMock()
        good_plg.get_popover_shortcuts.return_value = shortcuts
        mgr.plugins = [
            {"id": "bad", "name": "Bad", "object": bad_plg},
            {"id": "good", "name": "Good", "object": good_plg},
        ]
        res = mgr.get_popover_shortcuts()
        assert [x["id"] for x in res] == ["stu_assistant"]
        assert res[0]["icon"] is FIF.APPLICATION
    finally:
        pop.close()
        setTheme(prev_mode)
        qapp.processEvents()


def test_tray_open_settings_raises_and_activates_window(qapp):
    """托盘 open_settings 新建与复用设置窗口时均须置前并激活（最小化时先还原）。"""
    from PySide6.QtWidgets import QWidget
    from src.tray import Tray

    host = QWidget()
    tray = Tray(parent=host, version="v1.4.8.5")
    try:
        fake_win = MagicMock()
        fake_win.isVisible.return_value = True
        fake_win.isMinimized.return_value = False
        with patch("src.tray.SettingsWindow", return_value=fake_win):
            tray.open_settings("accountsInterface")
            fake_win.show.assert_called_once()
            fake_win.raise_.assert_called_once()
            fake_win.activateWindow.assert_called_once()

            # 复用已最小化的设置窗：先 showNormal，再切页并置前激活
            fake_win.isMinimized.return_value = True
            tray.open_settings("webvpnInterface")
            fake_win.navigate_to.assert_called_once_with("webvpnInterface")
            fake_win.showNormal.assert_called_once()
            assert fake_win.raise_.call_count == 2
            assert fake_win.activateWindow.call_count == 2
    finally:
        tray.menu.close()
        tray.hide()
        host.close()
        qapp.processEvents()


def test_color_schemes_palette_consistency_and_live_sync(qapp):
    """验证 8 套主题配色方案完整定义、全局 Fluent 主色联动与各组件实时同步刷新。"""
    from qfluentwidgets import RoundMenu, Theme, themeColor
    from qfluentwidgets.common.config import qconfig
    from ui.components.frameless_dialog import FramelessDialog
    from ui.components.plugin_config_dialog import PluginConfigDialog
    from ui.components.profile import ProfileCard
    from ui.components.traffic_widget import TrafficCapsule, TrafficPopover
    from ui.theme import (
        DEFAULT_COLOR_SCHEME,
        apply_app_theme,
        build_table_stylesheet,
        get_color_scheme,
        get_current_color_scheme_id,
        get_palette,
        list_color_schemes,
        normalize_color_scheme,
    )

    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()

    schemes = list_color_schemes()
    scheme_ids = [s.id for s in schemes]
    assert len(schemes) >= 8
    for expected in ("ocean", "teal", "emerald", "indigo", "violet", "rose", "amber", "slate"):
        assert expected in scheme_ids
    assert normalize_color_scheme("unknown_scheme_xyz") == DEFAULT_COLOR_SCHEME

    required_keys = (
        "dark", "scheme_id", "scheme_name", "page_bg", "dialog_bg", "dialog_border",
        "surface", "surface_border", "surface_alt", "text", "subtext",
        "accent", "accent_bg", "accent_border", "success_fg", "warning_fg", "error_fg",
        "list_bg", "list_hover", "list_sel", "table_bg", "table_header_bg", "hover_bg",
    )
    for sch in schemes:
        for dark in (False, True):
            pal = get_palette(dark=dark, scheme_id=sch.id)
            for k in required_keys:
                assert k in pal and pal[k] != ""
            tbl_ss = build_table_stylesheet(dark=dark, scheme_id=sch.id)
            assert str(pal["table_header_fg"]) in tbl_ss

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        main_toml = tmp_path / "main.toml"
        main_toml.write_text("[main]\ncurrent_account = 0\n[guide]\ncompleted = true\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text('[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8")
        plg_toml = tmp_path / "plg.toml"
        plg_toml.write_text('[general]\ninterval = 10\n', encoding="utf-8")

        card = ProfileCard("res/ico/favicon.ico", "24sanzhang", "24sanzhang@stu.edu.cn", "v1.4.8.5")
        cap = TrafficCapsule()
        pop = TrafficPopover()
        dlg = FramelessDialog()
        plg_dlg = PluginConfigDialog("测试插件", str(plg_toml))
        try:
            apply_app_theme(theme_mode="light", color_scheme="emerald", cfg=CfgParse(str(main_toml)), save=True)
            qapp.processEvents()
            assert get_current_color_scheme_id() == "emerald"
            assert themeColor().name().lower() == get_color_scheme("emerald").fluent_color.lower()
            assert CfgParse(str(main_toml)).get("ui", "color_scheme") == "emerald"
            assert CfgParse(str(main_toml)).get("ui", "theme") == "light"
            emerald_card_ss = card.cardBox.styleSheet()
            emerald_dlg_ss = dlg._outer.styleSheet()

            apply_app_theme(theme_mode="dark", color_scheme="rose", cfg=CfgParse(str(main_toml)), save=True)
            qapp.processEvents()
            assert get_current_color_scheme_id() == "rose"
            assert qconfig.themeColor.value.name().lower() == get_color_scheme("rose").fluent_color.lower()
            assert card.cardBox.styleSheet() != emerald_card_ss
            assert dlg._outer.styleSheet() != emerald_dlg_ss
            assert get_palette(dark=True, scheme_id="rose")["dialog_bg"] in dlg._outer.styleSheet()

            # FloatBall 右键菜单「外观与吸边」保持 skin_sub 在 _subMenus[0]，并包含「主题配色」「明暗模式」
            fb = FloatBall.__new__(FloatBall)
            fb.main_cfg = CfgParse(str(main_toml))
            fb.ui = MagicMock()
            fb.ui.waterBall = WaterBall(108)
            fb.ui.waterBall.pause_animation()
            fb._edge_snap_enabled = True
            fb._edge_auto_hide = True
            fb._appearance_menu = RoundMenu()
            fb._repopulate_appearance_menu()
            assert "切换皮肤" in fb._appearance_menu._subMenus[0].title()
            scheme_menu = next(m for m in fb._appearance_menu._subMenus if "主题配色" in m.title())
            mode_menu = next(m for m in fb._appearance_menu._subMenus if "明暗模式" in m.title())
            assert len(scheme_menu.actions()) >= 8
            assert len(mode_menu.actions()) == 3
            amber_act = next(a for a in scheme_menu.actions() if "暖阳琥珀" in a.text())
            amber_act.trigger()
            assert get_current_color_scheme_id() == "amber"
            assert CfgParse(str(main_toml)).get("ui", "color_scheme") == "amber"
            fb.ui.waterBall.stop_animation()

            # SettingsWindow 皮肤页与引导页配色选择器双向同步
            with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
                win = sw_mod.SettingsWindow(version="v1.4.8.5", pm=None, host=None)
                try:
                    # 默认已完成引导，初始仅懒加载 1 个页面（generalInterface）
                    assert list(win._page_instances.keys()) == ["generalInterface"]
                    si = win.skinInterface
                    assert si.colorSchemePicker.current_scheme() == "amber"
                    si.colorSchemePicker.set_current_scheme("indigo", emit=True)
                    assert get_current_color_scheme_id() == "indigo"
                    assert CfgParse(str(main_toml)).get("ui", "color_scheme") == "indigo"

                    gi = win.guideInterface
                    gi.refresh_state()
                    assert gi.cmbGuideColorScheme.count() == len(schemes)
                    for idx, sch in enumerate(schemes):
                        assert gi.cmbGuideColorScheme.itemText(idx) == sch.name
                        assert "·" not in gi.cmbGuideColorScheme.itemText(idx)
                        assert gi.cmbGuideColorScheme.itemData(idx) == sch.id
                    assert gi.cmbGuideColorScheme.currentData() == "indigo"
                    violet_idx = gi.cmbGuideColorScheme.findData("violet")
                    assert violet_idx >= 0
                    gi.cmbGuideColorScheme.setCurrentIndex(violet_idx)
                    assert get_current_color_scheme_id() == "violet"
                    assert si.colorSchemePicker.current_scheme() == "violet"
                finally:
                    win.close()
                    qapp.processEvents()
        finally:
            card.close()
            cap.close()
            pop.close()
            dlg.close()
            plg_dlg.close()
            apply_app_theme(
                theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
                color_scheme=prev_scheme,
            )
            qapp.processEvents()


def test_memory_optimizations_skins_plugins_browser_and_reclaim(qapp):
    """验证皮肤帧裁剪/释放、自定义大图缩放、禁用插件跳过导入、RichHtmlBrowser 清理与内存回收。"""
    import sys
    from src.memory_utils import reclaim_memory, trim_process_working_set
    from src.plugin_manager import Manager, discover_plugins
    from ui.skins import get_skin, release_unused_skin_resources
    from ui.skins.custom_skin import CustomImageSkin

    # 1. 奶蛙皮肤帧裁剪至 96x152 且不再保留全尺寸 belly_mask，支持 release_resources + 懒重载
    naiwa = get_skin("naiwa")
    naiwa._ensure_loaded()
    assert len(naiwa._frames) > 0
    f0 = naiwa._frames[0]
    assert f0.image.width() == 96 and f0.image.height() == 152
    assert not hasattr(f0, "belly_mask")
    release_unused_skin_resources(["crystal"])
    assert len(naiwa._frames) == 0 and naiwa._loaded is False
    naiwa._ensure_loaded()
    assert len(naiwa._frames) > 0
    release_unused_skin_resources(["crystal"])

    # 2. 自定义图片皮肤对超大图片自动等比缩放 <= 384px，且可释放缓存
    with tempfile.TemporaryDirectory() as td:
        big_path = Path(td) / "big_4k.png"
        big_img = QImage(1600, 1200, QImage.Format_ARGB32)
        big_img.fill(QColor(80, 140, 220))
        assert big_img.save(str(big_path))

        cskin = CustomImageSkin("custom:big_4k", "big_4k", str(big_path))
        pm = cskin._get_scaled_pixmap(100, 1.0)
        assert pm is not None and not pm.isNull()
        assert cskin._src_pixmap is not None
        assert max(cskin._src_pixmap.width(), cskin._src_pixmap.height()) <= 384
        cskin.release_resources()
        assert cskin._src_pixmap is None and len(cskin._scaled_cache) == 0

    # 3. discover_plugins 跳过已禁用插件的模块执行，启用时按需导入
    with tempfile.TemporaryDirectory() as td:
        pdir = Path(td) / "lazy_demo"
        pdir.mkdir()
        marker = Path(td) / "executed.flag"
        (pdir / "readme.md").write_text("演示简介", encoding="utf-8")
        (pdir / "main.py").write_text(
            f'from pathlib import Path\n'
            f'Path({str(marker)!r}).write_text("ran", encoding="utf-8")\n'
            f'PLUGIN_NAME = "延迟插件"\n'
            f'class Plugin:\n'
            f'    def start(self, api): return True\n'
            f'    def get_name(self): return PLUGIN_NAME\n'
            f'    def get_description(self): return "desc"\n',
            encoding="utf-8",
        )
        recs = discover_plugins(td, skip_import_ids={"lazy_demo"})
        assert len(recs) == 1
        assert recs[0]["deferred"] is True and recs[0]["cls"] is None
        assert not marker.exists()

        mgr = Manager.__new__(Manager)
        mgr.api = MagicMock()
        mgr.pm = MagicMock()
        mgr._main_cfg = str(Path(td) / "main.toml")
        Path(mgr._main_cfg).write_text("", encoding="utf-8")
        mgr._registry = {"lazy_demo": recs[0]}
        mgr.plugins = []
        name, desc = mgr._probe_meta(recs[0])
        assert name == "延迟插件" and desc == "演示简介"
        assert not marker.exists()
        mgr._disabled_meta = {"lazy_demo": {"name": name, "description": desc}}
        mgr._errors = {}
        ok, err = mgr.set_plugin_enabled("lazy_demo", True)
        assert ok is True and err == ""
        assert marker.exists()

    # 4. RichHtmlBrowser.release_resources 清空原始图片缓存
    plugins_dir = str(Path(__file__).resolve().parents[1] / "plugins")
    if plugins_dir not in sys.path:
        sys.path.insert(0, plugins_dir)
    from plugin_sdk import RichHtmlBrowser

    browser = RichHtmlBrowser()
    browser._put_res("cid:demo", b"fake-img-bytes")
    assert len(browser._res) == 1
    browser.release_resources()
    assert len(browser._res) == 0 and len(browser._res_urls) == 0
    browser.close()

    # 5. memory_utils 安全回收与节流
    res = reclaim_memory(active_skin_ids=["crystal"], clear_pixmap_cache=True, trim_working_set=True, force_trim=True)
    assert res["pixmap_cleared"] is True
    # 立即再次非强制修剪应被节流跳过
    assert trim_process_working_set(min_interval_sec=60.0, force=False) is False


def test_accent_override_menu_theming_and_settings_layout(qapp):
    """验证三层主题模型（强调色覆盖与明暗对比度）、全菜单主题化、设置页无遮挡排版与独立取色弹窗。"""
    from PySide6.QtGui import QColor
    from qfluentwidgets import RoundMenu, Theme
    from qfluentwidgets.common.config import qconfig
    from qfluentwidgets.components.widgets.combo_box import ComboBoxMenu
    from src.tray import TrayMenu
    from src.win_float_ball import FloatBall, MyRoundMenu
    from ui.components.frameless_dialog import AccentColorDialog, FramelessDialog
    from ui.theme import (
        adapt_accent_for_mode,
        apply_app_theme,
        get_current_accent_mode,
        get_current_color_scheme_id,
        get_current_custom_accent,
        get_palette,
        normalize_hex_color,
    )

    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()
    prev_accent_mode = get_current_accent_mode()
    prev_custom_accent = get_current_custom_accent()

    # 1. 明暗对比度自适应：极端亮黄 / 极深黑 / 纯白在明暗模式下保持合理亮度区间
    for extreme in ("#ffff00", "#111111", "#ffffff", "#ff4081"):
        l_acc, _, _ = adapt_accent_for_mode(extreme, dark=False)
        d_acc, _, d_sel = adapt_accent_for_mode(extreme, dark=True)
        assert 0.20 <= QColor(l_acc).lightnessF() <= 0.50
        assert 0.58 <= QColor(d_acc).lightnessF() <= 0.80
        assert 0.30 <= QColor(d_sel).lightnessF() <= 0.52
    assert normalize_hex_color("FF4081") == "#ff4081"
    assert normalize_hex_color("not-a-color", fallback="#123456") == "#123456"

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        main_toml = tmp_path / "main.toml"
        main_toml.write_text("[main]\ncurrent_account = 0\n[guide]\ncompleted = true\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text('[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8")

        cfg = CfgParse(str(main_toml))
        r_menu = RoundMenu()
        my_menu = MyRoundMenu("右键")
        tray_menu = TrayMenu("托盘")
        combo_menu = ComboBoxMenu()
        dlg = FramelessDialog()
        picker_dlg = AccentColorDialog("#e11d48", parent=None)
        try:
            # 2. 自定义强调色覆盖 + 切换预置配色时保持覆盖且依然触发主题刷新
            apply_app_theme(
                theme_mode="light",
                color_scheme="ocean",
                accent_mode="custom",
                custom_accent="#e11d48",
                cfg=cfg,
                save=True,
            )
            qapp.processEvents()
            assert get_current_accent_mode() == "custom"
            assert get_current_custom_accent() == "#e11d48"
            assert cfg.get("ui", "accent_mode") == "custom"
            assert cfg.get("ui", "custom_accent") == "#e11d48"

            ocean_pal = get_palette(dark=False)
            assert ocean_pal["accent_mode"] == "custom"
            assert ocean_pal["dialog_bg"] == "#fafcff"

            # 全部菜单均获得带主题色微染的样式表（不再是中性 rgb(249, 249, 249)）
            for m in (r_menu, my_menu, tray_menu, combo_menu):
                ss = m.styleSheet()
                assert str(ocean_pal["menu_bg"]) in ss
                assert str(ocean_pal["menu_border"]) in ss
                assert str(ocean_pal["menu_sel_fg"]) in ss

            # 弹窗标题栏具备主题微染与强调色竖条
            assert str(ocean_pal["titlebar_bg"]) in dlg._title_bar.styleSheet()
            assert str(ocean_pal["accent"]) in dlg._title_accent.styleSheet()

            # 仅切换预置配色（保持自定义强调色不变），watcher 和菜单仍必须立即刷新
            prev_dlg_outer = dlg._outer.styleSheet()
            apply_app_theme(color_scheme="amber", cfg=cfg, save=True)
            qapp.processEvents()
            assert get_current_color_scheme_id() == "amber"
            assert get_current_accent_mode() == "custom"
            assert get_current_custom_accent() == "#e11d48"
            amber_pal = get_palette(dark=False)
            assert amber_pal["dialog_bg"] == "#fffdf8"
            assert dlg._outer.styleSheet() != prev_dlg_outer
            assert "#fffdf8" in my_menu.styleSheet()

            # 3. 独立取色弹窗无父窗体可正常实例化与响应 HEX 变更
            picker_dlg.hexEdit.setText("22c55e")
            qapp.processEvents()
            assert picker_dlg.selected_hex() == "#22c55e"

            # 4. FloatBall 右键「外观与吸边」菜单：切换皮肤仍在 _subMenus[0]、配色带色点图标、含强调色子菜单
            fb = FloatBall.__new__(FloatBall)
            fb.main_cfg = cfg
            fb.ui = MagicMock()
            fb.ui.waterBall = WaterBall(108)
            fb.ui.waterBall.pause_animation()
            fb._edge_snap_enabled = True
            fb._edge_auto_hide = True
            fb._appearance_menu = MyRoundMenu("外观与吸边")
            fb._repopulate_appearance_menu()
            assert "切换皮肤" in fb._appearance_menu._subMenus[0].title()
            scheme_sub = next(m for m in fb._appearance_menu._subMenus if "主题配色" in m.title())
            accent_sub = next(m for m in fb._appearance_menu._subMenus if "强调色" in m.title())
            assert all(not a.icon().isNull() for a in scheme_sub.actions())
            assert len(accent_sub.actions()) >= 4
            sys_act = next(a for a in accent_sub.actions() if "跟随系统" in a.text())
            sys_act.trigger()
            qapp.processEvents()
            assert get_current_accent_mode() == "system"
            assert cfg.get("ui", "accent_mode") == "system"
            fb.ui.waterBall.stop_animation()

            # 5. 设置页「界面主题」无遮挡几何验证 + 引导页双向同步
            with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
                win = sw_mod.SettingsWindow(version="v1.4.8.5", pm=None, host=None)
                try:
                    win.resize(960, 680)
                    si = win.skinInterface
                    win.navigate_to("skinInterface")
                    win.show()
                    qapp.processEvents()

                    g_theme = si.colorSchemePicker.parentWidget()
                    g_dock = si.switchEdgeSnap.parentWidget().parentWidget()
                    assert si.colorSchemePicker.height() >= 140
                    assert si.accentColorCard.height() >= 90
                    assert si.colorSchemePicker.geometry().bottom() <= g_theme.height()
                    assert si.accentColorCard.geometry().bottom() <= g_theme.height()
                    assert g_theme.geometry().bottom() < g_dock.geometry().top()

                    si.accentColorCard.set_accent_state("custom", "#0ea5e9", emit=True)
                    qapp.processEvents()
                    assert get_current_accent_mode() == "custom"
                    assert get_current_custom_accent() == "#0ea5e9"

                    gi = win.guideInterface
                    gi.refresh_state()
                    assert gi.cmbGuideAccentMode.currentData() == "custom"
                    sch_idx = gi.cmbGuideAccentMode.findData("scheme")
                    assert sch_idx >= 0
                    gi.cmbGuideAccentMode.setCurrentIndex(sch_idx)
                    qapp.processEvents()
                    assert get_current_accent_mode() == "scheme"
                    assert si.accentColorCard.current_accent_mode() == "scheme"
                finally:
                    win.close()
                    qapp.processEvents()
        finally:
            for w in (r_menu, my_menu, tray_menu, combo_menu, dlg, picker_dlg):
                try:
                    w.close()
                except Exception:
                    pass
            apply_app_theme(
                theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
                color_scheme=prev_scheme,
                accent_mode=prev_accent_mode,
                custom_accent=prev_custom_accent,
            )
            qapp.processEvents()


def test_settings_window_titlebar_sidebar_page_and_banner_rendered_colors(qapp):
    """离屏渲染校验设置页标题栏、侧边栏、页面底色与引导横幅像素严格跟随配色方案与强调色。"""
    import sys
    from qfluentwidgets import Theme
    from qfluentwidgets.common.config import qconfig
    from ui.components.settings_cards import GuideBanner
    from ui.theme import (
        apply_app_theme,
        get_current_accent_mode,
        get_current_color_scheme_id,
        get_current_custom_accent,
        get_palette,
        parse_css_color,
    )

    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()
    prev_accent_mode = get_current_accent_mode()
    prev_custom_accent = get_current_custom_accent()

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text(
            "[main]\ncurrent_account = 0\n[guide]\ncompleted = true\n",
            encoding="utf-8",
        )
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text(
            '[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8"
        )

        try:
            with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
                apply_app_theme(theme_mode="light", color_scheme="amber", accent_mode="scheme")
                qapp.processEvents()
                win = sw_mod.SettingsWindow(version="v1.4.8.5", pm=None, host=None)
                try:
                    win.resize(1000, 640)
                    win.show()
                    qapp.processEvents()

                    for mode, scheme, acc_mode, custom_hex in (
                        ("light", "amber", "scheme", "#0067c0"),
                        ("dark", "teal", "scheme", "#0067c0"),
                        ("dark", "rose", "custom", "#e11d48"),
                    ):
                        apply_app_theme(
                            theme_mode=mode,
                            color_scheme=scheme,
                            accent_mode=acc_mode,
                            custom_accent=custom_hex,
                        )
                        qapp.processEvents()
                        pal = get_palette()

                        img = QImage(win.size(), QImage.Format_ARGB32)
                        win.render(img)

                        c_title = img.pixelColor(450, 20).name().lower()
                        c_side = img.pixelColor(24, 420).name().lower()
                        c_page = img.pixelColor(220, 600).name().lower()

                        assert c_title == str(pal["titlebar_solid"]).lower()
                        assert c_side == str(pal["sidebar_bg"]).lower()
                        assert c_page == str(pal["page_bg"]).lower()
                        assert c_title not in ("#f0f4f9", "#202020")
                        assert c_side not in ("#f0f4f9", "#202020")
                finally:
                    win.close()
                    qapp.processEvents()

            # 验证 GuideBanner 直接按语义色自绘（不被原生 CardWidget 覆盖为灰白）
            apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
            qapp.processEvents()
            banner = GuideBanner("提示", "内容", kind="warning")
            banner.resize(320, 64)
            b_img = QImage(banner.size(), QImage.Format_ARGB32)
            b_img.fill(QColor("#ffffff"))
            banner.render(b_img)
            px = b_img.pixelColor(160, 8)
            # warning_bg 为暖黄半透明叠在白底上，R 通道显著高于 B 通道
            assert px.red() > px.blue() + 15
            banner.close()

            # 验证 parse_css_color 支持 rgba 浮点与整数 alpha
            c_float = parse_css_color("rgba(10, 20, 30, 0.5)")
            assert (c_float.red(), c_float.green(), c_float.blue()) == (10, 20, 30)
            assert 125 <= c_float.alpha() <= 130

            # 验证水电页 PowerPageWidget.refresh_theme() 在已有数据时不抛 AttributeError
            assistant_dir = str(Path(__file__).resolve().parents[1] / "plugins" / "汕大助手")
            if assistant_dir not in sys.path:
                sys.path.insert(0, assistant_dir)
            from stu_assistant_core import power_module

            pp = power_module.PowerPageWidget.__new__(power_module.PowerPageWidget)
            pp._data = {"history": []}
            called = []
            pp._render_history_table = lambda: called.append(True)
            pp.refresh_theme()
            assert called == [True]
        finally:
            apply_app_theme(
                theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
                color_scheme=prev_scheme,
                accent_mode=prev_accent_mode,
                custom_accent=prev_custom_accent,
            )
            qapp.processEvents()


def test_theme_switch_icons_consistency_across_menus_tray_and_titlebar(qapp):
    """明暗切换与状态切换时，右键菜单、托盘菜单/任务栏图标及设置窗标题栏图标须保持正确反色。"""
    import tempfile
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QWidget
    from qfluentwidgets import FluentIcon as FIF, Theme
    from qfluentwidgets.common.config import qconfig
    from src.config import CfgParse
    from src.tray import Tray
    from src.win_float_ball import FloatBall
    from ui.theme import (
        apply_app_theme,
        get_current_accent_mode,
        get_current_color_scheme_id,
        get_current_custom_accent,
    )
    from ui.windows.settings_window import SettingsWindow

    def _pixmap_avg_luma(pm) -> float:
        img = pm.toImage()
        tot = cnt = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = img.pixelColor(x, y)
                if c.alpha() > 20:
                    tot += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
                    cnt += 1
        return tot / cnt if cnt else -1.0

    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()
    prev_accent_mode = get_current_accent_mode()
    prev_custom_accent = get_current_custom_accent()

    try:
        # 1. FloatBall 右键菜单（静态项 + WebVPN 子菜单 + 动态子菜单）：浅 -> 深 -> 浅图标亮度同步翻转
        apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
        qapp.processEvents()

        with tempfile.TemporaryDirectory() as td:
            main_cfg_path = os.path.join(td, "main.toml")
            links_cfg_path = os.path.join(td, "links.toml")
            acc_cfg_path = os.path.join(td, "account_0.toml")
            for p_file in (main_cfg_path, links_cfg_path, acc_cfg_path):
                Path(p_file).touch()
            CfgParse(main_cfg_path).write("main", "current_account", 0)
            CfgParse(links_cfg_path).write("汕大", "官网", "https://www.stu.edu.cn/")
            acc_cfg = CfgParse(acc_cfg_path)
            acc_cfg.write("setting", "name", "24sanzhang")
            acc_cfg.write("setting", "password", "MTIzNDU2")

            fb = FloatBall.__new__(FloatBall)
            fb.main_cfg = CfgParse(main_cfg_path)
            fb.pm = MagicMock()
            fb.pm.plugins = []
            fb._cached_menu = None
            fb._link_menu = None
            fb._webvpn_menu = None
            fb._account_menu = None
            fb._plugin_menu = None
            fb._appearance_menu = None
            fb._dynamic_spec = None
            fb._edge_snap_enabled = True
            fb._edge_auto_hide = False
            fb.get_skin_id = lambda: "crystal"
            fb.get_traffic_display_mode = lambda: "always"
            fb._is_menu_open = lambda: False

            with patch("src.win_float_ball._cfg_dir", return_value=td), \
                 patch("src.win_float_ball.os.getcwd", return_value=os.path.dirname(td)):
                fb.create_links_menu = lambda m: None
                menu = fb._build_menu()
                try:
                    static_actions = [a for a in menu._actions if getattr(a, "fluentIcon", None) is not None]
                    vpn_actions = [a for a in fb._webvpn_menu._actions if getattr(a, "fluentIcon", None) is not None]
                    assert len(static_actions) >= 3
                    assert len(vpn_actions) == 4

                    for idx in range(menu.view.count()):
                        it = menu.view.item(idx)
                        act = it.data(Qt.UserRole)
                        if getattr(act, "fluentIcon", None) is not None:
                            assert _pixmap_avg_luma(it.icon().pixmap(16, 16)) < 80.0

                    apply_app_theme(theme_mode="dark")
                    qapp.processEvents()
                    for idx in range(menu.view.count()):
                        it = menu.view.item(idx)
                        act = it.data(Qt.UserRole)
                        if getattr(act, "fluentIcon", None) is not None:
                            assert _pixmap_avg_luma(it.icon().pixmap(16, 16)) > 180.0
                    for idx in range(fb._webvpn_menu.view.count()):
                        it = fb._webvpn_menu.view.item(idx)
                        assert _pixmap_avg_luma(it.icon().pixmap(16, 16)) > 180.0

                    apply_app_theme(theme_mode="light")
                    qapp.processEvents()
                    for idx in range(menu.view.count()):
                        it = menu.view.item(idx)
                        act = it.data(Qt.UserRole)
                        if getattr(act, "fluentIcon", None) is not None:
                            assert _pixmap_avg_luma(it.icon().pixmap(16, 16)) < 80.0
                finally:
                    menu.close()
                    menu.deleteLater()

        # 2. Tray：显示/隐藏悬浮球图标随状态切换 + 任务栏图标随系统任务栏深浅反色
        host = QWidget()
        host.setWindowIcon(QIcon("res/ico/favicon.ico"))
        with patch("src.tray.is_windows_taskbar_dark", return_value=False):
            tray = Tray(parent=host, version="v1.4.8.5")
            try:
                light_tb_luma = _pixmap_avg_luma(tray.icon().pixmap(16, 16))
                assert light_tb_luma < 80.0

                with patch("src.tray.is_windows_taskbar_dark", return_value=True):
                    tray.refresh_tray_icon()
                    dark_tb_luma = _pixmap_avg_luma(tray.icon().pixmap(16, 16))
                    assert dark_tb_luma > 200.0

                host.setHidden(True)
                tray.onMenuShow()
                assert tray.actToggleBall.fluentIcon == FIF.VIEW
                assert tray.actToggleBall.text() == "显示悬浮球"

                host.setHidden(False)
                tray.onMenuShow()
                assert tray.actToggleBall.fluentIcon == FIF.HIDE
                assert tray.actToggleBall.text() == "隐藏悬浮球"
            finally:
                tray._disconnect_icon_theme_watchers()
                tray.hide()
                host.close()

        # 3. SettingsWindow._SettingsTitleBar：左上角图标随明暗模式反色（深色下不再纯黑）
        with tempfile.TemporaryDirectory() as td:
            with patch("ui.windows.settings_window._get_config_dir", return_value=td):
                apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
                qapp.processEvents()
                win = SettingsWindow(version="v1.4.8.5")
                try:
                    light_title_luma = _pixmap_avg_luma(win.titleBar.iconLabel.pixmap())
                    assert light_title_luma < 100.0

                    apply_app_theme(theme_mode="dark", color_scheme="ocean", accent_mode="scheme")
                    qapp.processEvents()
                    dark_title_luma = _pixmap_avg_luma(win.titleBar.iconLabel.pixmap())
                    assert dark_title_luma > 200.0
                finally:
                    win.close()
                    qapp.processEvents()
    finally:
        apply_app_theme(
            theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
            color_scheme=prev_scheme,
            accent_mode=prev_accent_mode,
            custom_accent=prev_custom_accent,
        )
        qapp.processEvents()


def test_guide_step2_embeds_stu_assistant_webvpn_service_and_orders_before_proxy(qapp, monkeypatch):
    """新手引导第 2 步内嵌汕大助手服务号 WebVPN 办理区（排在全局代理前），支持自动绑定、激活与 2FA 解绑。"""
    import threading
    from qfluentwidgets import FluentIcon as FIF, Theme, setTheme
    from qfluentwidgets.common.config import qconfig
    from src.plugin_manager import discover_plugins

    CfgParse.clear_cache()
    repo_root = Path(__file__).resolve().parent.parent
    recs = discover_plugins(str(repo_root / "plugins"))
    rec_proxy = next(r for r in recs if r["id"] == "WebVPN代理")
    rec_stu = next(r for r in recs if r["id"] == "汕大助手")
    mod_proxy = rec_proxy["module"]
    mod_stu = rec_stu["module"]
    svc_mod = mod_stu.service_module

    def _sync_run_bg(fn, name, callback=None, log_level=None):
        try:
            res = fn()
        except Exception as exc:
            res = exc
        if callable(callback):
            callback(res)

    monkeypatch.setattr(mod_proxy, "_run_bg", _sync_run_bg)
    monkeypatch.setattr(svc_mod, "run_bg", _sync_run_bg)
    monkeypatch.setattr(svc_mod.FramelessDialog, "show_confirm", staticmethod(lambda *a, **k: True))

    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text('["常用"]\n', encoding="utf-8")
        (tmp_path / "account_0.toml").write_text("", encoding="utf-8")

        # 构造 WebVPN 代理插件实例
        plg_proxy = rec_proxy["cls"]()
        plg_proxy._status_lock = threading.Lock()
        plg_proxy._cached_status = None
        plg_proxy.auto_start = True
        plg_proxy.proxy_port = 18118
        plg_proxy.control_port = 18119
        plg_proxy.enable_poll_log = False
        plg_proxy.api = MagicMock(webvpn=MagicMock(name="", password="", key="", twfid=""), logger=MagicMock())
        plg_proxy.fetch_status = MagicMock(return_value=None)

        # 构造汕大助手插件实例
        plg_stu = rec_stu["cls"]()
        plg_stu.api = MagicMock(CFG_DIR=str(tmp_path), MAIN_CFG=str(tmp_path / "main.toml"), logger=MagicMock())
        plg_stu.service_client = MagicMock()
        plg_stu._service_login_cache = {"name": None, "ok": False, "ts": 0.0}
        plg_stu.service_client.check_login.return_value = False
        plg_stu.service_client.bind_account.return_value = (True, "绑定成功")
        plg_stu.service_client.fetch_vpn_status.return_value = {
            "status_text": "您尚未申请WEBVPN，请点击下方按钮开通。",
            "expiry": "",
            "activated": False,
            "expired": False,
            "hints": ["点击激活即可开通校外访问权限"],
            "button_name": "Button1",
            "button_value": "【开通、延长有效期、解绑手机号】",
            "hidden_fields": {},
            "raw_text": "您尚未申请WEBVPN",
        }
        plg_stu.service_client.apply_or_extend_vpn.return_value = (
            True,
            "开通成功，有效期至：2027年11月01日。",
            {
                "status_text": "您已申请过WEBVPN，有效期至：2027年11月01日。",
                "expiry": "2027年11月01日",
                "activated": True,
                "expired": False,
                "hints": [],
                "button_name": "Button1",
                "button_value": "【开通、延长有效期、解绑手机号】",
                "hidden_fields": {},
                "raw_text": "开通成功，有效期至：2027年11月01日。",
            },
        )
        plg_stu.service_client.unbind_vpn_totp.return_value = (True, "解绑动态口令成功")

        fake_pm = MagicMock()
        fake_pm.get_plugin_entries.return_value = []
        # 故意把 WebVPN代理 放前面，验证按 order 排序后汕大助手服务区始终排在前面
        fake_pm.get_guide_providers.return_value = [
            {"id": "WebVPN代理", "name": "WebVPN全局代理", "object": plg_proxy},
            {"id": "汕大助手", "name": "汕大助手", "object": plg_stu},
        ]

        prev_theme = qconfig.themeMode.value
        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)):
            win = sw_mod.SettingsWindow(version="v1.4.9.0", pm=fake_pm, host=None)
            try:
                gi = win.guideInterface
                exts = gi.get_step_extensions("webvpn")
                assert [e["id"] for e in exts] == ["stu_assistant_webvpn_service", "webvpn_proxy"]

                svc_sec = exts[0]["section"]
                svc_w = exts[0]["ext_widget"]

                # 1. 保存第 1 步校园网账号并进入第 2 步 -> 自动绑定服务号并查询 WebVPN 状态
                gi.editWifiName.setText("24newbie")
                gi.editWifiPwd.setText("pass123")
                gi._on_save_wifi_and_next()
                qapp.processEvents()

                assert gi.stack.currentIndex() == 1
                plg_stu.service_client.bind_account.assert_called_once_with("24newbie", "pass123")
                plg_stu.service_client.fetch_vpn_status.assert_called_once()
                assert svc_w.pillVpnState.text() == "未激活"
                assert svc_w.btnActivateVpn.isHidden() is False
                assert svc_w.btnExtendVpn.isHidden() is True
                assert svc_sec.headerPill is not None and svc_sec.headerPill.text() == "未激活"

                # 2. 点击「立即激活 WebVPN」-> 调用 apply_or_extend_vpn 并切换为已激活态
                svc_w.btnActivateVpn.click()
                qapp.processEvents()
                plg_stu.service_client.apply_or_extend_vpn.assert_called_once()
                assert "2027年11月01日" in svc_w.pillVpnState.text()
                assert svc_w.btnActivateVpn.isHidden() is True
                assert svc_w.btnExtendVpn.isHidden() is False
                assert "已激活" in svc_sec.headerPill.text()

                # 3. 点击「解绑 2FA 动态口令」-> 调用 unbind_vpn_totp 并显示结果
                svc_w.btnUnbindTotp.click()
                qapp.processEvents()
                plg_stu.service_client.unbind_vpn_totp.assert_called_once()
                assert svc_w.lblUnbindResult.isHidden() is False
                assert "解绑动态口令成功" in svc_w.lblUnbindResult.text()

                # 4. 在第 2 步键入未保存的新账号密码：不随按键触发网络请求，点击刷新才发起
                plg_stu.service_client.bind_account.reset_mock()
                plg_stu.service_client.fetch_vpn_status.reset_mock()
                gi.editVpnName.setText("24other")
                gi.editVpnPwd.setText("otherpwd")
                qapp.processEvents()
                plg_stu.service_client.bind_account.assert_not_called()
                plg_stu.service_client.fetch_vpn_status.assert_not_called()

                svc_w.btnRefreshVpn.click()
                qapp.processEvents()
                plg_stu.service_client.bind_account.assert_called_once_with("24other", "otherpwd")
                plg_stu.service_client.fetch_vpn_status.assert_called_once()

                # 5. 深浅主题渲染与动态禁用移除
                for th in (Theme.DARK, Theme.LIGHT):
                    setTheme(th)
                    qapp.processEvents()
                    gi.refresh_theme()
                    img = QImage(gi.size(), QImage.Format_ARGB32)
                    gi.render(img)
                    assert not img.isNull()

                fake_pm.get_guide_providers.return_value = []
                gi.sync_plugin_extensions()
                assert gi.get_step_extensions("webvpn") == []
            finally:
                win.close()
                setTheme(prev_theme)
                qapp.processEvents()


def test_traffic_popover_with_webvpn_control_panel_and_stu_assistant_shortcuts(qapp):
    """悬浮卡片同时展示「WebVPN 控制面板」与「汕大助手」入口，排版无重叠、图标随明暗变色、点击打开控制面板。"""
    import threading
    from PySide6.QtCore import Qt
    from qfluentwidgets import FluentIcon as FIF, Theme, setTheme
    from qfluentwidgets.common.config import qconfig
    from src.plugin_manager import Manager, discover_plugins
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficPopover

    repo_root = Path(__file__).resolve().parent.parent
    recs = discover_plugins(str(repo_root / "plugins"))
    rec_proxy = next(r for r in recs if r["id"] == "WebVPN代理")
    plg_proxy = rec_proxy["cls"]()
    plg_proxy._status_lock = threading.Lock()
    plg_proxy._cached_status = {
        "proxy_running": True,
        "system_proxy_active": True,
        "config": {"mode": "campus"},
        "ca": {"installed": True},
        "tun_status": {"running": False},
    }
    plg_proxy.on_setting = MagicMock()

    fake_stu = MagicMock()
    fake_stu.get_popover_shortcuts.return_value = [
        {
            "id": "stu_assistant",
            "label": "汕大助手",
            "icon": FIF.APPLICATION,
            "badge": "5·待缴",
            "tone": "warning",
            "tooltip": "打开汕大助手工作台",
            "callback": lambda: None,
        }
    ]

    mgr = Manager.__new__(Manager)
    mgr.plugins = [
        {"id": "WebVPN代理", "name": "WebVPN全局代理", "object": plg_proxy},
        {"id": "汕大助手", "name": "汕大助手", "object": fake_stu},
    ]

    shortcuts = mgr.get_popover_shortcuts()
    assert [s["id"] for s in shortcuts] == ["webvpn_proxy_panel", "stu_assistant"]
    assert shortcuts[0]["label"] == "WebVPN 控制面板"
    assert "系统已信任" in shortcuts[0]["tooltip"]

    snap_dual = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=32_000.0, down_bps=256_000.0, session_up_bytes=1024, session_down_bytes=2048),
        active_adapters=("WLAN",),
        proxy=ProxyTrafficSnapshot(
            enabled=True,
            running=True,
            active=True,
            mode="campus",
            mode_label="校内+学术",
            proxy_up_bps=4096.0,
            proxy_down_bps=65_536.0,
            proxy_running=True,
            system_proxy_active=True,
            direct_passthrough=True,
        ),
        history_down=(0.0, 128_000.0, 256_000.0),
        history_up=(0.0, 16_000.0, 32_000.0),
        proxy_history_down=(0.0, 32_768.0, 65_536.0),
        proxy_history_up=(0.0, 2048.0, 4096.0),
    )

    prev_mode = qconfig.themeMode.value
    pop = TrafficPopover()
    try:
        pop.update_snapshot(snap_dual)
        pop.set_wifi_summary("校园网已登录 · 剩余 1.50 GiB (75%)")
        pop.set_shortcuts(shortcuts)
        pop.show()
        pop.adjustSize()
        qapp.processEvents()

        assert len(pop._shortcut_buttons) == 2
        btn_vpn, btn_stu = pop._shortcut_buttons[0][0], pop._shortcut_buttons[1][0]
        assert btn_vpn.text() == "WebVPN 控制面板"
        assert not btn_vpn.icon().isNull()
        assert btn_vpn.y() == btn_stu.y()
        assert btn_vpn.geometry().right() < btn_stu.geometry().left()
        assert pop.shortcutContainer.x() > pop.lblFooter.x()

        # 点击「WebVPN 控制面板」经 FloatBall 隐藏浮卡并打开代理控制面板
        fb = FloatBall.__new__(FloatBall)
        fb._traffic_popover = pop
        fb._hide_traffic_popover = MagicMock()
        pop.shortcutTriggered.connect(fb._on_popover_shortcut_triggered)
        btn_vpn.click()
        qapp.processEvents()
        fb._hide_traffic_popover.assert_called_once()
        plg_proxy.on_setting.assert_called_once()

        # 明暗主题切换图标亮度同步
        def _luma(qicon) -> float:
            img = qicon.pixmap(16, 16).toImage()
            tot = cnt = 0
            for y in range(img.height()):
                for x in range(img.width()):
                    c = img.pixelColor(x, y)
                    if c.alpha() > 20:
                        tot += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
                        cnt += 1
            return tot / cnt if cnt else -1.0

        setTheme(Theme.LIGHT)
        qapp.processEvents()
        light_luma = _luma(btn_vpn.icon())
        setTheme(Theme.DARK)
        qapp.processEvents()
        dark_luma = _luma(btn_vpn.icon())
        assert dark_luma > light_luma + 60.0
    finally:
        pop.close()
        setTheme(prev_mode)
        qapp.processEvents()


def test_webvpn_proxy_dialog_no_horizontal_overflow_and_wraps_content(qapp, monkeypatch):
    """WebVPN 代理控制面板在超长状态文本与窄窗口下不出现横向滚动条，且换行内容与右侧开关均完整可见。"""
    import importlib.util
    import sys
    from PySide6.QtCore import Qt
    from qfluentwidgets import CaptionLabel, CardWidget, SwitchButton

    repo_root = Path(__file__).resolve().parent.parent
    plugins_dir = str(repo_root / "plugins")
    if plugins_dir not in sys.path:
        sys.path.insert(0, plugins_dir)

    spec = importlib.util.spec_from_file_location(
        "test_webvpn_proxy_dialog_mod",
        repo_root / "plugins" / "WebVPN代理" / "main.py",
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_run_bg", lambda *a, **kw: None)

    plg = MagicMock()
    plg.enable_poll_log = True
    plg.auto_switch_off_campus = False
    plg.trust_clash_override = False
    plg.api.webvpn.twfid = "abcdef123456"
    plg.get_cached_status.return_value = None

    dlg = mod.WebVPNProxyDialog(plg, parent=None)
    dlg._timer.stop()
    try:
        dlg.show()
        for _ in range(3):
            qapp.processEvents()

        long_status = {
            "proxy_addr": "127.0.0.1:18118",
            "proxy_running": True,
            "system_proxy_active": False,
            "system_proxy_occupied": True,
            "system_proxy_external": "127.0.0.1:7897 (Clash Verge)",
            "config": {
                "mode": "all",
                "proxy_port": 18118,
                "tun_enabled": True,
                "direct_passthrough": True,
                "include_academic": True,
                "bypass_local_lan": True,
                "allow_lan": False,
                "use_upstream_proxy": False,
                "upstream_proxy": None,
            },
            "tun_status": {
                "running": False,
                "standby_for_clash": True,
                "desired_enabled": True,
            },
            "auth": {
                "has_twfid": True,
                "session_expired": True,
                "masked_twfid": "abc1****ef89",
                "last_time": "2026-12-16 15:40:12",
                "last_result": (
                    '网络异常 (Get "https://webvpn.stu.edu.cn/por/login_psw.csp": '
                    "dial tcp: lookup webvpn.stu.edu.cn: no such host)"
                ),
            },
            "ca": {
                "installed": False,
                "thumbprint": "0123456789abcdef0123456789abcdef",
            },
            "stats": {
                "proxied": 1234,
                "direct": 5678,
                "blocked": 90,
                "websocket": 12,
            },
            "traffic": {
                "proxy_up_text": "12.34 MB",
                "proxy_down_text": "456.78 MB",
                "direct_up_bytes": 1024000,
                "direct_down_bytes": 20480000,
                "direct_up_text": "1.00 MB",
                "direct_down_text": "20.00 MB",
            },
        }
        dlg._render_from_status(long_status)
        assert dlg.txtUpstream.text() == ""

        def _assert_no_overflow():
            for _ in range(4):
                qapp.processEvents()
            sa = dlg._scroll
            body = dlg._body
            vp_w = sa.viewport().width()
            assert sa.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
            assert sa.horizontalScrollBar().maximum() == 0
            assert body.minimumSizeHint().width() <= vp_w
            assert body.width() == vp_w

            for lbl in (
                dlg.lblServiceState,
                dlg.lblTrafficState,
                dlg.lblAuthState,
                dlg.lblCaState,
            ):
                assert lbl.wordWrap() is True
                assert lbl.hasHeightForWidth() is True
                assert lbl.height() >= lbl.heightForWidth(lbl.width())

            for cap in body.findChildren(CaptionLabel):
                assert cap.wordWrap() is True
                assert cap.hasHeightForWidth() is True
                assert cap.height() >= cap.heightForWidth(cap.width())

            cards = [
                dlg._vbox.itemAt(i).widget()
                for i in range(dlg._vbox.count())
                if isinstance(dlg._vbox.itemAt(i).widget(), CardWidget)
            ]
            assert len(cards) == 3
            for card in cards:
                assert card.width() <= body.width()
            assert cards[-1].geometry().bottom() <= body.height()

            for sw in body.findChildren(SwitchButton):
                right_in_body = sw.mapTo(body, QPoint(sw.width() - 1, 0)).x()
                assert right_in_body < vp_w

        _assert_no_overflow()

        dlg.resize(600, 520)
        _assert_no_overflow()
    finally:
        dlg.close()
        qapp.processEvents()


def test_traffic_popover_clash_standby_and_immediate_state_sync(qapp):
    """验证 Clash 避让胶囊文案、操作完成后不闪回旧状态、打开浮卡即时同步与 reveal_and_raise 唤醒行为。"""
    from PySide6.QtCore import QPoint, QTimer
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficPopover

    pop = TrafficPopover()
    try:
        # 1. Clash 避让态（未开回环接力）状态胶囊应显示「Clash 避让」而非「已关闭」
        pop.apply_proxy_control_state({
            "enabled": True,
            "running": True,
            "mode": "campus",
            "mode_label": "校内+学术",
            "proxy_running": False,
            "system_proxy_active": False,
            "tun_enabled": True,
            "tun_running": False,
            "clash_bridge_active": False,
            "tun_standby_for_clash": True,
            "direct_passthrough": True,
        })
        assert pop.is_dual_mode() is True
        assert pop.lblProxyMode.text() == "Clash 避让"
        assert pop.btnProxyTun.isChecked() is True

        # 2. begin_proxy_action 支持自定义 timeout_ms
        pop.begin_proxy_action("提权中…", timeout_ms=45000)
        assert pop._busy_guard_timer.interval() == 45000
        assert pop.lblProxyMode.text() == "提权中…"

        # 3. _on_popover_proxy_action_done 必须在 finish_proxy_action 前先同步最新缓存态（避免闪回「未运行」）
        pop.update_snapshot(
            TrafficSnapshot(
                timestamp=1.0,
                system=TrafficRate(up_bps=0.0, down_bps=0.0),
                active_adapters=("WLAN",),
                proxy=ProxyTrafficSnapshot(enabled=True, running=False, mode="", mode_label="未运行"),
            )
        )
        assert pop._proxy_daemon_running is False

        fb = FloatBall.__new__(FloatBall)
        fb._traffic_popover = pop
        fb.traffic_monitor = MagicMock()
        fb.refresh_network_display = MagicMock()
        fb.pm = MagicMock()
        fb.pm.get_proxy_panel_state.return_value = {
            "enabled": True,
            "running": True,
            "mode": "all",
            "mode_label": "全局模式",
            "proxy_running": True,
            "system_proxy_active": True,
            "tun_enabled": False,
            "tun_running": False,
            "clash_bridge_active": False,
            "tun_standby_for_clash": False,
            "direct_passthrough": True,
        }
        fb._on_popover_proxy_action_done(True, "已启动")
        assert pop._proxy_daemon_running is True
        assert pop._proxy_mode == "all"
        assert pop.lblProxyMode.text() == "系统代理"
        assert pop.btnProxyPower.text() == "停止"

        # 4. _show_traffic_popover 在无 _last_traffic_snapshot 时仍立即同步插件缓存态并触发 refresh_now
        fb._last_traffic_snapshot = None
        fb.get_traffic_display_mode = lambda: "always"
        fb.isVisible = lambda: True
        fb._is_tucked = False
        fb._FloatBall__is_dragging = False
        fb._is_menu_open = lambda: False
        fb._ensure_traffic_popover = lambda: pop
        fb.refresh_popover_shortcuts = lambda: None
        fb._position_traffic_popover = lambda: None
        fb.traffic_monitor.reset_mock()
        fb.pm.get_proxy_panel_state.return_value = {
            "enabled": True,
            "running": False,
            "mode": "",
            "mode_label": "未运行",
            "proxy_running": False,
            "system_proxy_active": False,
            "tun_enabled": False,
            "tun_running": False,
            "clash_bridge_active": False,
            "tun_standby_for_clash": False,
            "direct_passthrough": False,
        }
        fb._show_traffic_popover()
        assert pop._proxy_daemon_running is False
        assert pop.lblProxyMode.text() == "未运行"
        fb.traffic_monitor.refresh_now.assert_called_once()
    finally:
        pop.close()
        qapp.processEvents()

    # 5. reveal_and_raise 在非最小化可见态下不重复调用 showNormal()，贴边态正常展开并延长隐藏倒计时
    fb2 = FloatBall.__new__(FloatBall)
    fb2._edge_snap_enabled = True
    fb2._edge_auto_hide = True
    fb2._docked_edge = "right"
    fb2._is_tucked = False
    fb2._hide_timer = MagicMock()
    fb2.isHidden = MagicMock(return_value=False)
    fb2.isMinimized = MagicMock(return_value=False)
    fb2.setHidden = MagicMock()
    fb2.showNormal = MagicMock()
    fb2._reveal_from_edge = MagicMock()
    fb2._ensure_on_valid_screen = MagicMock()
    fb2.raise_ = MagicMock()
    fb2._sync_traffic_capsule_visibility = MagicMock()
    fb2._is_cursor_inside = MagicMock(return_value=False)

    fb2.reveal_and_raise()
    fb2.setHidden.assert_not_called()
    fb2.showNormal.assert_not_called()
    fb2._reveal_from_edge.assert_called_once_with(animate=True)
    fb2._ensure_on_valid_screen.assert_called_once()
    fb2.raise_.assert_called_once()
    fb2._sync_traffic_capsule_visibility.assert_called_once()
    fb2._hide_timer.start.assert_called_once_with(1500)

    fb2.isHidden.return_value = True
    fb2.isMinimized.return_value = True
    fb2.reveal_and_raise()
    fb2.setHidden.assert_called_once_with(False)
    fb2.showNormal.assert_called_once()


def _icon_alpha_bbox(widget, size):
    """在透明画布上渲染按钮并计算可见图标像素外接框 (min_x, min_y, max_x, max_y)。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage

    img = QImage(size[0], size[1], QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    widget.setAttribute(Qt.WA_TranslucentBackground, True)
    widget.setFixedSize(size[0], size[1])
    widget.render(img)

    xs, ys = [], []
    for y in range(img.height()):
        for x in range(img.width()):
            if img.pixelColor(x, y).alpha() > 64:
                xs.append(x)
                ys.append(y)
    assert xs and ys, f"按钮 {widget} 在尺寸 {size} 下未绘制任何可见像素"
    return min(xs), min(ys), max(xs), max(ys)


def test_window_control_buttons_geometry_and_alignment(qapp):
    """设置主窗标题栏三键：零缝隙右对齐、统一矢量比例居中、亮暗主题红底悬浮关闭态。"""
    from PySide6.QtCore import QPoint
    from PySide6.QtGui import QColor
    from qframelesswindow.titlebar.title_bar_buttons import (
        TitleBarButton,
        TitleBarButtonState,
    )
    from ui.components.window_controls import WindowControlButton
    from ui.theme import apply_app_theme, get_current_accent_mode, get_current_color_scheme_id, get_current_custom_accent
    from ui.windows.settings_window import SettingsWindow
    from qfluentwidgets import Theme
    from qfluentwidgets.common.config import qconfig

    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()
    prev_accent_mode = get_current_accent_mode()
    prev_custom_accent = get_current_custom_accent()

    try:
        with tempfile.TemporaryDirectory() as td:
            with patch("ui.windows.settings_window._get_config_dir", return_value=td):
                apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
                qapp.processEvents()
                win = SettingsWindow(version="v1.4.9.3")
                win.resize(900, 560)
                win.show()
                qapp.processEvents()
                try:
                    tb = win.titleBar
                    btns = (tb.minBtn, tb.maxBtn, tb.closeBtn)
                    for b in btns:
                        assert isinstance(b, WindowControlButton)
                        assert isinstance(b, TitleBarButton)
                        assert b.size().width() == 46
                        assert b.size().height() == 44
                        assert b.parentWidget() is tb

                    # 无缝紧贴且右对齐
                    assert len(tb.findChildren(TitleBarButton)) == 3
                    assert tb.minBtn.geometry().right() + 1 == tb.maxBtn.geometry().left()
                    assert tb.maxBtn.geometry().right() + 1 == tb.closeBtn.geometry().left()
                    assert tb.closeBtn.geometry().right() + 1 == tb.width()

                    # _isDragRegion 精确排除 3 * 46 = 138px
                    assert tb._isDragRegion(QPoint(tb.width() - 139, 22)) is True
                    assert tb._isDragRegion(QPoint(tb.width() - 138, 22)) is False

                    # 亮/暗主题关闭按钮悬浮红底白叉
                    for mode in ("light", "dark"):
                        apply_app_theme(theme_mode=mode, color_scheme="ocean", accent_mode="scheme")
                        qapp.processEvents()
                        assert tb.closeBtn.getHoverBackgroundColor().name().lower() == "#c42b1c"
                        assert tb.closeBtn.getHoverColor() == QColor("#ffffff")
                finally:
                    win.close()
                    qapp.processEvents()

        # 矢量图标在 46×44 / 34×28 / 24×24 三种尺寸下均严格居中且关闭 X 接近 1:1
        for size, bottom_inset, icon_size in (
            ((46, 44), 1, 10.0),
            ((34, 28), 0, 10.0),
            ((24, 24), 0, 8.5),
        ):
            eff_cy = (size[1] - bottom_inset) / 2.0
            eff_cx = size[0] / 2.0
            for kind in ("min", "max", "close"):
                btn = WindowControlButton(kind, bottom_inset=bottom_inset, icon_size=icon_size)
                btn.setState(TitleBarButtonState.NORMAL)
                x0, y0, x1, y1 = _icon_alpha_bbox(btn, size)
                cx = (x0 + x1 + 1) / 2.0
                cy = (y0 + y1 + 1) / 2.0
                assert abs(cx - eff_cx) <= 1.2, f"{kind}@{size} cx={cx} vs {eff_cx}"
                assert abs(cy - eff_cy) <= 1.2, f"{kind}@{size} cy={cy} vs {eff_cy}"
                if kind == "close":
                    bw = x1 - x0 + 1
                    bh = y1 - y0 + 1
                    assert 0.85 <= (bw / bh) <= 1.18, f"close@{size} ratio={bw}/{bh}"
    finally:
        apply_app_theme(
            theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
            color_scheme=prev_scheme,
            accent_mode=prev_accent_mode,
            custom_accent=prev_custom_accent,
        )
        qapp.processEvents()


def test_frameless_dialog_window_control_buttons_and_minimize(qapp):
    """FramelessDialog 按钮组合、34×28 垂直居中留白、拖出释放不误关闭。"""
    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from qframelesswindow.titlebar.title_bar_buttons import TitleBarButtonState
    from ui.components.frameless_dialog import FramelessDialog
    from ui.components.window_controls import WindowControlButton

    # 1. 非置顶可缩放独立窗口：最小化 / 最大化 / 关闭三键齐备
    dlg_full = FramelessDialog(resizable=True, stay_on_top=False)
    dlg_full.resize(620, 400)
    dlg_full.show()
    qapp.processEvents()
    try:
        assert isinstance(dlg_full._min_btn, WindowControlButton)
        assert isinstance(dlg_full._max_btn, WindowControlButton)
        assert isinstance(dlg_full._close_btn, WindowControlButton)
        bar = dlg_full._title_bar
        for b in (dlg_full._min_btn, dlg_full._max_btn, dlg_full._close_btn):
            assert b.size().width() == 34
            assert b.size().height() == 28
            assert abs(b.geometry().center().y() - bar.rect().center().y()) <= 1
        # 右上角留白 >= 6px，不遮挡 _RESIZE_MARGIN 缩放热区
        assert bar.width() - (dlg_full._close_btn.geometry().right() + 1) >= 6
        assert dlg_full._close_btn.geometry().top() >= 6

        # 按下关闭按钮后拖出按钮区域再释放：不应关闭且状态复位为 NORMAL
        closed_flag = {"called": False}
        dlg_full._close_btn.clicked.connect(lambda: closed_flag.__setitem__("called", True))
        inside = QPointF(dlg_full._close_btn.rect().center())
        inside_g = QPointF(dlg_full._close_btn.mapToGlobal(inside.toPoint()))
        outside = QPointF(-20.0, -20.0)
        outside_g = QPointF(dlg_full._close_btn.mapToGlobal(outside.toPoint()))
        QApplication.sendEvent(
            dlg_full._close_btn,
            QMouseEvent(QEvent.MouseButtonPress, inside, inside_g, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
        )
        assert dlg_full._close_btn._state == TitleBarButtonState.PRESSED
        QApplication.sendEvent(
            dlg_full._close_btn,
            QMouseEvent(QEvent.MouseButtonRelease, outside, outside_g, Qt.LeftButton, Qt.NoButton, Qt.NoModifier),
        )
        qapp.processEvents()
        assert closed_flag["called"] is False
        assert dlg_full._close_btn._state == TitleBarButtonState.NORMAL
        assert dlg_full.isVisible() is True
    finally:
        dlg_full.close()
        qapp.processEvents()

    # 2. 固定小弹窗：仅保留关闭按钮
    dlg_small = FramelessDialog(resizable=False)
    try:
        assert dlg_small._min_btn is None
        assert dlg_small._max_btn is None
        assert isinstance(dlg_small._close_btn, WindowControlButton)
    finally:
        dlg_small.close()
        qapp.processEvents()

    # 3. 置顶可缩放弹窗：仅保留最大化与关闭按钮
    dlg_top = FramelessDialog(resizable=True, stay_on_top=True)
    try:
        assert dlg_top._min_btn is None
        assert isinstance(dlg_top._max_btn, WindowControlButton)
        assert isinstance(dlg_top._close_btn, WindowControlButton)
    finally:
        dlg_top.close()
        qapp.processEvents()


def test_traffic_popover_with_totp_webvpn_and_stu_shortcuts(qapp):
    """悬浮卡片同时展示 TOTP 验证器、WebVPN 控制面板与汕大助手入口：双栏同行、单栏换行、无重叠且点击正常联动。"""
    import threading
    from qfluentwidgets import FluentIcon as FIF, Theme, setTheme
    from qfluentwidgets.common.config import qconfig
    from src.plugin_manager import Manager, discover_plugins
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficPopover

    repo_root = Path(__file__).resolve().parent.parent
    recs = discover_plugins(str(repo_root / "plugins"))

    rec_totp = next(r for r in recs if r["id"] == "TOTP验证器")
    plg_totp = rec_totp["cls"]()
    plg_totp.vault = None
    plg_totp.on_setting = MagicMock()

    rec_proxy = next(r for r in recs if r["id"] == "WebVPN代理")
    plg_proxy = rec_proxy["cls"]()
    plg_proxy._status_lock = threading.Lock()
    plg_proxy._cached_status = {
        "proxy_running": True,
        "system_proxy_active": True,
        "config": {"mode": "campus"},
        "ca": {"installed": True},
        "tun_status": {"running": False},
    }
    plg_proxy.on_setting = MagicMock()

    fake_stu = MagicMock()
    fake_stu.get_popover_shortcuts.return_value = [
        {
            "id": "stu_assistant",
            "label": "汕大助手",
            "icon": FIF.APPLICATION,
            "badge": "5·待缴",
            "tone": "warning",
            "tooltip": "打开汕大助手工作台",
            "callback": lambda: None,
        }
    ]

    mgr = Manager.__new__(Manager)
    mgr.plugins = [
        {"id": "TOTP验证器", "name": "TOTP验证器", "object": plg_totp},
        {"id": "WebVPN代理", "name": "WebVPN全局代理", "object": plg_proxy},
        {"id": "汕大助手", "name": "汕大助手", "object": fake_stu},
    ]

    shortcuts = mgr.get_popover_shortcuts()
    assert [s["id"] for s in shortcuts] == ["totp_authenticator", "webvpn_proxy_panel", "stu_assistant"]

    snap_single = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=1024.0, down_bps=4096.0, session_up_bytes=1024, session_down_bytes=2048),
        active_adapters=("WLAN",),
        proxy=None,
        history_down=(0.0, 2048.0, 4096.0),
        history_up=(0.0, 512.0, 1024.0),
    )
    snap_dual = TrafficSnapshot(
        timestamp=1.0,
        system=TrafficRate(up_bps=32_000.0, down_bps=256_000.0, session_up_bytes=1024, session_down_bytes=2048),
        active_adapters=("WLAN",),
        proxy=ProxyTrafficSnapshot(
            enabled=True,
            running=True,
            active=True,
            mode="campus",
            mode_label="校内+学术",
            proxy_up_bps=4096.0,
            proxy_down_bps=65_536.0,
            proxy_running=True,
            system_proxy_active=True,
            direct_passthrough=True,
        ),
        history_down=(0.0, 128_000.0, 256_000.0),
        history_up=(0.0, 16_000.0, 32_000.0),
        proxy_history_down=(0.0, 32_768.0, 65_536.0),
        proxy_history_up=(0.0, 2048.0, 4096.0),
    )

    def _assert_buttons_clean(pop_obj):
        rects = []
        right_limit = pop_obj._card.width() - 14
        for btn, _meta in pop_obj._shortcut_buttons:
            assert btn.width() >= btn.sizeHint().width()
            r = btn.geometry().translated(pop_obj.shortcutContainer.pos())
            assert r.right() <= right_limit
            for prev_r in rects:
                assert not r.intersects(prev_r)
            rects.append(r)

    def _luma(qicon) -> float:
        img = qicon.pixmap(16, 16).toImage()
        tot = cnt = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = img.pixelColor(x, y)
                if c.alpha() > 20:
                    tot += 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
                    cnt += 1
        return tot / cnt if cnt else -1.0

    prev_mode = qconfig.themeMode.value
    pop = TrafficPopover()
    try:
        # 1. 双栏模式（600px）：3 入口同行右对齐、无重叠、页脚留足宽度
        pop.update_snapshot(snap_dual)
        pop.set_wifi_summary("校园网已登录 · 剩余 1.50 GiB (75%)")
        pop.set_shortcuts(shortcuts)
        pop.show()
        pop.adjustSize()
        qapp.processEvents()

        assert pop.is_dual_mode() is True
        assert pop._shortcut_stacked is False
        assert len(pop._shortcut_buttons) == 3
        btn_totp, btn_vpn, btn_stu = (b for b, _ in pop._shortcut_buttons)
        assert btn_totp.y() == btn_vpn.y() == btn_stu.y()
        assert pop.shortcutContainer.x() > pop.lblFooter.x()
        assert pop.lblFooter.width() >= 110
        _assert_buttons_clean(pop)

        # 明暗主题切换时 TOTP 按钮图标非空且亮度变化明显
        setTheme(Theme.LIGHT)
        qapp.processEvents()
        assert not btn_totp.icon().isNull()
        light_luma = _luma(btn_totp.icon())
        setTheme(Theme.DARK)
        qapp.processEvents()
        assert not btn_totp.icon().isNull()
        dark_luma = _luma(btn_totp.icon())
        assert dark_luma > light_luma + 60.0

        # 2. 单栏模式（308px）：2 入口与 3 入口均自动换到 lblFooter 下方，页脚不挤压、按钮不截断不重叠
        pop.update_snapshot(snap_single)
        pop.set_shortcuts([shortcuts[0], shortcuts[2]])
        pop.adjustSize()
        qapp.processEvents()
        assert pop.is_dual_mode() is False
        assert pop._shortcut_stacked is True
        assert pop.shortcutContainer.y() > pop.lblFooter.y()
        assert pop.lblFooter.width() >= 240
        _assert_buttons_clean(pop)

        pop.set_shortcuts(shortcuts)
        pop.adjustSize()
        qapp.processEvents()
        assert pop._shortcut_stacked is True
        assert pop.shortcutContainer.y() > pop.lblFooter.y()
        assert pop.lblFooter.width() >= 240
        _assert_buttons_clean(pop)

        # 3. 切回双栏模式平滑恢复同行布局
        pop.update_snapshot(snap_dual)
        pop.adjustSize()
        qapp.processEvents()
        assert pop.is_dual_mode() is True
        assert pop._shortcut_stacked is False
        assert pop.shortcutContainer.x() > pop.lblFooter.x()
        _assert_buttons_clean(pop)

        # 4. 点击「TOTP 验证器」按钮经 FloatBall 隐藏浮卡并打开验证器窗口
        btn_totp = pop._shortcut_buttons[0][0]
        fb = FloatBall.__new__(FloatBall)
        fb._traffic_popover = pop
        fb._hide_traffic_popover = MagicMock()
        pop.shortcutTriggered.connect(fb._on_popover_shortcut_triggered)
        btn_totp.click()
        qapp.processEvents()
        fb._hide_traffic_popover.assert_called_once()
        plg_totp.on_setting.assert_called_once()

        # 5. 清空快捷入口后容器隐藏且恢复非堆叠状态
        pop.set_shortcuts([])
        qapp.processEvents()
        assert pop.shortcutContainer.isHidden() is True
        assert pop._shortcut_stacked is False
    finally:
        pop.close()
        setTheme(prev_mode)
        qapp.processEvents()


def test_float_ball_fullscreen_hide_menu_and_state_machine(qapp):
    from PySide6.QtCore import QTimer
    from qfluentwidgets import FluentIcon as FIF
    from src.fullscreen_monitor import (
        FULLSCREEN_HIDE_MODE_ALL,
        FULLSCREEN_HIDE_MODE_LIST,
        FULLSCREEN_HIDE_MODE_OFF,
        FullscreenWindowInfo,
    )
    from src.tray import Tray
    from src.win_float_ball import MyRoundMenu
    from PySide6.QtGui import QIcon

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        cfg_path = tmp_path / "main.toml"
        cfg_path.write_text(
            '[main]\ncurrent_account = 0\n[ui]\nfullscreen_hide_mode = "off"\nfullscreen_hide_apps = []\n',
            encoding="utf-8",
        )
        (tmp_path / "links.toml").write_text("", encoding="utf-8")

        fake_fs = FullscreenWindowInfo(
            hwnd=999,
            process_name="PotPlayerMini64.exe",
            rule_key="potplayermini64.exe",
            window_class="PotPlayer64",
            title="Movie.mp4",
            monitor_rect=(0, 0, 1920, 1080),
        )
        active_fs = [None]

        # 使用最小真实 FloatBall（复用 QWidget 可见性语义，避免初始化网络/后台线程）
        fb = FloatBall.__new__(FloatBall)
        from PySide6.QtWidgets import QWidget

        QWidget.__init__(fb)
        fb.main_cfg = CfgParse(str(cfg_path))
        fb.pm = MagicMock()
        fb.pm.plugins = []
        fb.ui = MagicMock()
        fb.ui.waterBall = WaterBall(108)
        fb.ui.waterBall.pause_animation()
        fb._edge_snap_enabled = True
        fb._edge_auto_hide = False
        fb._docked_edge = None
        fb._is_tucked = False
        fb._pending_update = None
        fb._traffic_display_mode = "off"
        fb._fullscreen_hide_mode = FULLSCREEN_HIDE_MODE_OFF
        fb._fullscreen_hide_apps = []
        fb._manually_hidden = False
        fb._fullscreen_hidden = False
        fb._fullscreen_hidden_app = None
        fb._fullscreen_temp_reveal_key = None
        fb._menu_fullscreen_target = None
        fb._act_fullscreen_hide = None
        fb._cached_menu = None
        fb._link_menu = None
        fb._webvpn_menu = None
        fb._account_menu = None
        fb._plugin_menu = None
        fb._appearance_menu = None
        fb._dynamic_spec = None
        fb._hide_timer = QTimer(fb)
        fb._dock_watch_timer = QTimer(fb)
        fb._fullscreen_timer = QTimer(fb)
        fb._fullscreen_timer.setInterval(500)
        fb._fullscreen_timer.timeout.connect(fb._check_fullscreen_state)
        fb._hide_traffic_popover = MagicMock()
        fb._reveal_from_edge = MagicMock()
        fb._sync_traffic_capsule_visibility = MagicMock()
        fb._sync_dock_watch = MagicMock()
        fb._ensure_on_valid_screen = MagicMock()
        fb._is_menu_open = lambda: False
        fb.create_links_menu = lambda _m: None
        fb._detect_fullscreen_window = lambda: active_fs[0]
        fb._raise_topmost_no_activate = MagicMock()
        fb.setWindowIcon(QIcon("res/ico/favicon.ico"))
        fb.show()
        qapp.processEvents()

        tray = Tray(parent=fb, version="v1.4.9.4")
        fb.tray = tray
        try:
            with patch("src.win_float_ball._cfg_dir", return_value=str(tmp_path)):
                # 1. 无全屏窗口时：右键项禁用
                fb._menu_fullscreen_target = None
                menu = fb._build_menu()
                fb._cached_menu = menu
                assert fb._act_fullscreen_hide is not None
                assert fb._act_fullscreen_hide.isEnabled() is False
                assert fb._act_fullscreen_hide.text() == "对该全屏窗口隐藏"

                # 2. 外观与吸边子菜单：切换皮肤仍在 _subMenus[0]，包含「全屏自动隐藏」子菜单
                assert "切换皮肤" in fb._appearance_menu._subMenus[0].title()
                fs_sub = next(m for m in fb._appearance_menu._subMenus if "全屏自动隐藏" in m.title())
                all_act = next(a for a in fs_sub.actions() if "隐藏所有全屏窗口" in a.text())
                all_act.trigger()
                assert fb.get_fullscreen_hide_mode() == FULLSCREEN_HIDE_MODE_ALL
                CfgParse.clear_cache()
                assert CfgParse(str(cfg_path)).get("ui", "fullscreen_hide_mode") == "all"

                # 切回 off，模拟在全屏窗口上右键悬浮球并点击「对该全屏窗口隐藏」
                fb.set_fullscreen_hide_mode(FULLSCREEN_HIDE_MODE_OFF, persist=True)
                active_fs[0] = fake_fs
                fb._menu_fullscreen_target = fake_fs
                fb._update_fullscreen_menu_action()
                assert fb._act_fullscreen_hide.isEnabled() is True
                assert "PotPlayerMini64.exe" in fb._act_fullscreen_hide.text()
                assert fb._act_fullscreen_hide.fluentIcon == FIF.FULL_SCREEN

                fb._on_fullscreen_menu_action_triggered()
                assert fb.get_fullscreen_hide_mode() == FULLSCREEN_HIDE_MODE_LIST
                assert fb.get_fullscreen_hide_apps() == ["potplayermini64.exe"]
                assert fb.is_fullscreen_hidden() is True
                assert fb._manually_hidden is False
                assert fb.isHidden() is True
                CfgParse.clear_cache()
                c = CfgParse(str(cfg_path))
                assert c.get("ui", "fullscreen_hide_mode") == "list"
                assert list(c.get("ui", "fullscreen_hide_apps")) == ["potplayermini64.exe"]

                # 托盘菜单应区分全屏隐藏文案
                tray.onMenuShow()
                assert tray.actToggleBall.text() == "显示悬浮球（全屏已隐藏）"

                # 3. 全屏期间通过托盘临时显示：保持可见且右键项变为「取消对该全屏窗口隐藏」
                fb.reveal_and_raise()
                assert fb.isHidden() is False
                assert fb.is_fullscreen_hidden() is False
                assert fb._fullscreen_temp_reveal_key == "potplayermini64.exe"
                fb._check_fullscreen_state()
                assert fb.isHidden() is False

                fb._menu_fullscreen_target = fake_fs
                fb._update_fullscreen_menu_action()
                assert "取消对该全屏窗口隐藏" in fb._act_fullscreen_hide.text()
                assert fb._act_fullscreen_hide.fluentIcon == FIF.VIEW

                # 4. 退出并重新进入同一全屏窗口后应再次自动隐藏
                active_fs[0] = None
                fb._check_fullscreen_state()
                assert fb._fullscreen_temp_reveal_key is None
                active_fs[0] = fake_fs
                fb._check_fullscreen_state()
                assert fb.isHidden() is True
                assert fb.is_fullscreen_hidden() is True

                # 5. 退出全屏自动无感恢复
                active_fs[0] = None
                fb._check_fullscreen_state()
                assert fb.isHidden() is False
                assert fb.is_fullscreen_hidden() is False
                fb._raise_topmost_no_activate.assert_called()

                # 6. 手动隐藏后即使退出全屏也不得自动恢复；托盘显示普通文案
                active_fs[0] = fake_fs
                fb._check_fullscreen_state()
                assert fb.isHidden() is True
                fb.setHidden(True)
                assert fb._manually_hidden is True
                assert fb.is_fullscreen_hidden() is False
                tray.onMenuShow()
                assert tray.actToggleBall.text() == "显示悬浮球"
                active_fs[0] = None
                fb._check_fullscreen_state()
                assert fb.isHidden() is True

                # 7. 点击「取消对该全屏窗口隐藏」移除规则；all 模式显示「恢复对该全屏窗口隐藏」
                fb.setHidden(False)
                active_fs[0] = fake_fs
                fb._menu_fullscreen_target = fake_fs
                fb._update_fullscreen_menu_action()
                fb._on_fullscreen_menu_action_triggered()
                assert fb.get_fullscreen_hide_apps() == []
                assert fb.isHidden() is False

                fb.set_fullscreen_hide_mode(FULLSCREEN_HIDE_MODE_ALL, persist=True)
                assert fb.is_fullscreen_hidden() is True
                fb.reveal_and_raise()
                fb._menu_fullscreen_target = fake_fs
                fb._update_fullscreen_menu_action()
                assert "恢复对该全屏窗口隐藏" in fb._act_fullscreen_hide.text()
                fb._on_fullscreen_menu_action_triggered()
                assert fb.is_fullscreen_hidden() is True
        finally:
            fb.stop_fullscreen_monitor()
            tray._disconnect_icon_theme_watchers()
            tray.hide()
            if fb._cached_menu is not None:
                fb._cached_menu.close()
                fb._cached_menu.deleteLater()
            fb.ui.waterBall.stop_animation()
            fb.close()


def test_settings_window_fullscreen_hide_controls_and_layout(qapp):
    from src.fullscreen_monitor import RunningWindowApp

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        (tmp_path / "main.toml").write_text("[main]\ncurrent_account = 0\n", encoding="utf-8")
        (tmp_path / "links.toml").write_text("", encoding="utf-8")
        (tmp_path / "account_0.toml").write_text(
            '[setting]\nname = "u0"\npassword = "YWJj"\n', encoding="utf-8"
        )

        fake_host = MagicMock()
        sample_windows = [
            RunningWindowApp("chrome.exe", "chrome.exe", "YouTube"),
            RunningWindowApp("vlc.exe", "vlc.exe", "Concert.mkv"),
        ]
        with patch.object(sw_mod, "_get_config_dir", return_value=str(tmp_path)), patch(
            "ui.components.settings_cards.enumerate_running_window_apps",
            return_value=sample_windows,
        ):
            win = sw_mod.SettingsWindow(version="v1.4.9.4", pm=None, host=fake_host)
            try:
                win.resize(960, 680)
                si = win.skinInterface
                win.navigate_to("skinInterface")
                win.show()
                qapp.processEvents()

                # 布局几何校验：分组与卡片无裁切、无重叠
                g_dock = si.switchEdgeSnap.parentWidget().parentWidget()
                g_fs = si.fullscreenGroup
                g_traffic = si.cmbTrafficMode.parentWidget().parentWidget()
                card = si.fullscreenHideListCard
                assert card.height() >= 220
                assert card.geometry().bottom() <= g_fs.height()
                assert g_dock.geometry().bottom() < g_fs.geometry().top()
                assert g_fs.geometry().bottom() < g_traffic.geometry().top()

                # 切换模式并验证持久化与宿主即时生效
                idx_all = si.cmbFullscreenHideMode.findData("all")
                assert idx_all >= 0
                si.cmbFullscreenHideMode.setCurrentIndex(idx_all)
                fake_host.set_fullscreen_hide_mode.assert_called_with("all", persist=False)
                assert CfgParse(str(tmp_path / "main.toml")).get("ui", "fullscreen_hide_mode") == "all"
                assert card.statusPill.text() == "全局生效"

                idx_list = si.cmbFullscreenHideMode.findData("list")
                si.cmbFullscreenHideMode.setCurrentIndex(idx_list)
                fake_host.set_fullscreen_hide_mode.assert_called_with("list", persist=False)

                # 添加、去重、选择窗口、移除与清空
                ok, res = card.add_rule("Chrome")
                assert ok is True and res == "chrome.exe"
                fake_host.set_fullscreen_hide_apps.assert_called_with(["chrome.exe"], persist=False)
                assert list(CfgParse(str(tmp_path / "main.toml")).get("ui", "fullscreen_hide_apps")) == [
                    "chrome.exe"
                ]

                ok_dup, _msg = card.add_rule("C:\\Program Files\\chrome.exe")
                assert ok_dup is False
                assert card.appList.count() == 1

                # 「选择窗口」菜单应标记已添加项并允许新增其他窗口
                captured_menus = []
                from qfluentwidgets import RoundMenu as _OrigRoundMenu

                def _spy_exec(self_menu, _pos, *args, **kwargs):
                    captured_menus.append(self_menu)
                    return None

                with patch.object(_OrigRoundMenu, "exec", _spy_exec):
                    card._open_window_picker()
                assert len(captured_menus) == 1
                picker_acts = captured_menus[0].actions()
                assert len(picker_acts) == 2
                assert "✓ chrome.exe" in picker_acts[0].text()
                assert picker_acts[0].isEnabled() is False
                assert "vlc.exe" in picker_acts[1].text()
                assert picker_acts[1].isEnabled() is True
                picker_acts[1].trigger()
                captured_menus[0].deleteLater()
                assert card.apps() == ["chrome.exe", "vlc.exe"]
                assert card.statusPill.text() == "已配置 2 项"

                card.appList.setCurrentRow(0)
                removed = card.remove_selected()
                assert removed == "chrome.exe"
                assert card.apps() == ["vlc.exe"]
                assert list(CfgParse(str(tmp_path / "main.toml")).get("ui", "fullscreen_hide_apps")) == [
                    "vlc.exe"
                ]

                cleared = card.clear_all()
                assert cleared == 1
                assert card.apps() == []
                assert list(CfgParse(str(tmp_path / "main.toml")).get("ui", "fullscreen_hide_apps")) == []
                assert card.btnClear.isEnabled() is False
            finally:
                win.close()
                qapp.processEvents()


def test_context_menu_shrinks_after_fullscreen_wide_label(qapp):
    from PySide6.QtCore import Qt, QTimer
    from src.fullscreen_monitor import FULLSCREEN_HIDE_MODE_LIST, FullscreenWindowInfo
    from src.tray import TrayMenu
    from src.win_float_ball import MyRoundMenu
    from qfluentwidgets import Action, FluentIcon as FIF

    CfgParse.clear_cache()
    with tempfile.TemporaryDirectory() as td:
        tmp_path = Path(td)
        cfg_path = tmp_path / "main.toml"
        cfg_path.write_text(
            '[main]\ncurrent_account = 0\n[ui]\nfullscreen_hide_mode = "list"\nfullscreen_hide_apps = []\n',
            encoding="utf-8",
        )
        (tmp_path / "links.toml").write_text("", encoding="utf-8")

        long_fs = FullscreenWindowInfo(
            hwnd=1234,
            process_name="VeryLongFullscreenGameClientApplicationName.exe",
            rule_key="verylongfullscreengameclientapplicationname.exe",
            window_class="GameWindow",
            title="VeryLongTitle",
            monitor_rect=(0, 0, 1920, 1080),
        )
        short_fs = FullscreenWindowInfo(
            hwnd=5678,
            process_name="mpv.exe",
            rule_key="mpv.exe",
            window_class="mpv",
            title="Video",
            monitor_rect=(0, 0, 1920, 1080),
        )

        fb = FloatBall.__new__(FloatBall)
        from PySide6.QtWidgets import QWidget

        QWidget.__init__(fb)
        fb.main_cfg = CfgParse(str(cfg_path))
        fb.pm = MagicMock()
        fb.pm.plugins = []
        fb.ui = MagicMock()
        fb.ui.waterBall = WaterBall(108)
        fb.ui.waterBall.pause_animation()
        fb._edge_snap_enabled = True
        fb._edge_auto_hide = False
        fb._docked_edge = None
        fb._is_tucked = False
        fb._pending_update = None
        fb._traffic_display_mode = "off"
        fb._fullscreen_hide_mode = FULLSCREEN_HIDE_MODE_LIST
        fb._fullscreen_hide_apps = []
        fb._manually_hidden = False
        fb._fullscreen_hidden = False
        fb._fullscreen_hidden_app = None
        fb._fullscreen_temp_reveal_key = None
        fb._menu_fullscreen_target = None
        fb._act_fullscreen_hide = None
        fb._cached_menu = None
        fb._link_menu = None
        fb._webvpn_menu = None
        fb._account_menu = None
        fb._plugin_menu = None
        fb._appearance_menu = None
        fb._dynamic_spec = None
        fb._hide_timer = QTimer(fb)
        fb._dock_watch_timer = QTimer(fb)
        fb._fullscreen_timer = QTimer(fb)
        fb._is_menu_open = lambda: False
        fb.create_links_menu = lambda _m: None

        try:
            with patch("src.win_float_ball._cfg_dir", return_value=str(tmp_path)):
                # 1. 普通窗口首次构建并 show（QSS 14px 字体生效后重算基线宽度，避免与初始 9pt 字体误差混淆）
                menu = fb._build_menu()
                fb._cached_menu = menu
                assert isinstance(menu, MyRoundMenu)
                menu.show()
                qapp.processEvents()
                menu._adjustItemText(fb._act_fullscreen_hide.property("item"), fb._act_fullscreen_hide)
                menu.adjustSize()
                qapp.processEvents()
                normal_w = menu.width()
                normal_vw = menu.view.width()
                menu.close()
                qapp.processEvents()

                # 2. 在长进程名全屏窗口下更新文案 -> 菜单变宽
                fb._menu_fullscreen_target = long_fs
                fb._update_fullscreen_menu_action()
                menu.exec(QPoint(100, 100), ani=False)
                qapp.processEvents()
                wide_w = menu.width()
                wide_vw = menu.view.width()
                assert wide_w > normal_w + 80
                assert wide_vw > normal_vw + 80
                menu.close()
                qapp.processEvents()

                # 3. 切回无全屏窗口 -> 菜单宽度、view、子菜单箭头控件与分隔线必须缩回基线
                fb._menu_fullscreen_target = None
                fb._update_fullscreen_menu_action()
                menu.exec(QPoint(100, 100), ani=False)
                qapp.processEvents()
                assert menu.width() == normal_w
                assert menu.view.width() == normal_vw
                sub_w = menu.view.itemWidget(menu.view.item(0))
                assert sub_w is not None and sub_w.width() <= normal_vw
                for i in range(menu.view.count()):
                    it = menu.view.item(i)
                    if it is not None and it.data(Qt.DecorationRole) == "seperator":
                        assert it.sizeHint().width() <= normal_vw
                menu.close()
                qapp.processEvents()

                # 4. 短进程名全屏窗口下也明显窄于长进程名全屏窗口
                fb._menu_fullscreen_target = short_fs
                fb._update_fullscreen_menu_action()
                menu.exec(QPoint(100, 100), ani=False)
                qapp.processEvents()
                assert menu.width() < wide_w - 60
                menu.close()
                qapp.processEvents()

                # 5. 若菜单首次就是在长进程名全屏窗口下构建，切回非全屏后仍须收缩至 normal_w
                menu_fs_first = fb._build_menu()
                fb._menu_fullscreen_target = long_fs
                fb._update_fullscreen_menu_action()
                menu_fs_first.show()
                qapp.processEvents()
                assert menu_fs_first.width() > normal_w + 80
                menu_fs_first.close()
                qapp.processEvents()
                fb._menu_fullscreen_target = None
                fb._update_fullscreen_menu_action()
                menu_fs_first.exec(QPoint(100, 100), ani=False)
                qapp.processEvents()
                assert menu_fs_first.width() == normal_w
                menu_fs_first.close()
                qapp.processEvents()

            # 6. TrayMenu 动态文案从长变短后同样正常收缩
            tray_menu = TrayMenu("touda_wifi")
            act_toggle = Action(FIF.VIEW, "隐藏悬浮球")
            tray_menu.addAction(act_toggle)
            tray_menu.addSeparator()
            tray_menu.addAction(Action(FIF.POWER_BUTTON, "退出程序"))
            tray_menu.show()
            qapp.processEvents()
            tray_normal_w = tray_menu.width()
            act_toggle.setText("显示悬浮球（全屏已隐藏）")
            qapp.processEvents()
            tray_wide_w = tray_menu.width()
            assert tray_wide_w > tray_normal_w + 40
            act_toggle.setText("隐藏悬浮球")
            qapp.processEvents()
            assert tray_menu.width() == tray_normal_w
            tray_menu.close()
            qapp.processEvents()
        finally:
            fb.ui.waterBall.stop_animation()
            fb.close()


def test_infobar_toast_theme_icon_and_safe_position(qapp):
    """验证 InfoBar (Toast) 全配色样式、深色 Info 图标对比度、标题栏避让与 MessageBox 遮罩裁切。"""
    from PySide6.QtCore import Qt
    from qfluentwidgets import InfoBar, InfoBarIcon, MessageBox, Theme
    from qfluentwidgets.common.config import qconfig
    from qfluentwidgets.common.style_sheet import FluentStyleSheet
    from ui.components.frameless_dialog import FramelessDialog
    from ui.theme import (
        _blend_hex,
        apply_app_theme,
        build_dialog_stylesheet,
        build_infobar_stylesheet,
        build_message_dialog_stylesheet,
        build_teaching_tip_stylesheet,
        build_tooltip_stylesheet,
        get_current_accent_mode,
        get_current_color_scheme_id,
        get_current_custom_accent,
        get_palette,
        install_fluent_theme_hooks,
    )

    install_fluent_theme_hooks()
    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()
    prev_accent_mode = get_current_accent_mode()
    prev_custom_accent = get_current_custom_accent()

    old_hardcoded = ("rgb(57, 61, 27)", "rgb(67, 53, 25)", "rgb(68, 39, 38)", "rgb(39, 39, 39)")
    try:
        for mode, scheme, acc_mode, custom_hex in (
            ("light", "ocean", "scheme", "#0067c0"),
            ("light", "amber", "scheme", "#0067c0"),
            ("dark", "emerald", "scheme", "#0067c0"),
            ("dark", "rose", "custom", "#e11d48"),
        ):
            apply_app_theme(
                theme_mode=mode,
                color_scheme=scheme,
                accent_mode=acc_mode,
                custom_accent=custom_hex,
            )
            qapp.processEvents()
            pal = get_palette()
            is_dark = bool(pal["dark"])
            ib_qss = FluentStyleSheet.INFO_BAR.content(Theme.AUTO)
            assert ib_qss == build_infobar_stylesheet(dark=is_dark)
            for bad in old_hardcoded:
                assert bad not in ib_qss
            exp_info_bg = _blend_hex(str(pal["dialog_bg"]), str(pal["accent"]), 0.14 if is_dark else 0.08)
            assert exp_info_bg in ib_qss

            dlg_qss = FluentStyleSheet.DIALOG.content(Theme.AUTO)
            assert dlg_qss == build_dialog_stylesheet(dark=is_dark)
            assert str(pal["dialog_bg"]) in dlg_qss
            assert str(pal["dialog_border"]) in dlg_qss
            assert FluentStyleSheet.MESSAGE_DIALOG.content(Theme.AUTO) == build_message_dialog_stylesheet(dark=is_dark)
            assert FluentStyleSheet.TOOL_TIP.content(Theme.AUTO) == build_tooltip_stylesheet(dark=is_dark)
            assert FluentStyleSheet.TEACHING_TIP.content(Theme.AUTO) == build_teaching_tip_stylesheet(dark=is_dark)

        # 实测挂载到 FramelessDialog 上的 InfoBar 位置、深色 Info 图标渲染、实时换肤与 MessageBox 遮罩贴合
        apply_app_theme(theme_mode="dark", color_scheme="ocean", accent_mode="scheme")
        qapp.processEvents()
        dlg = FramelessDialog()
        dlg.resize(640, 420)
        dlg.show()
        qapp.processEvents()

        bars = []
        mbox = None
        try:
            for kind in ("info", "success", "warning", "error"):
                bar = getattr(InfoBar, kind)(
                    title=f"{kind}-标题",
                    content=f"{kind}-正文内容",
                    duration=-1,
                    parent=dlg,
                )
                bars.append(bar)
            qapp.processEvents()

            outer_geo = dlg._outer.geometry()
            tbar_bottom = outer_geo.top() + dlg._title_bar.height()
            for bar in bars:
                assert bar.y() >= tbar_bottom, f"InfoBar 遮挡标题栏: bar.y={bar.y()} < {tbar_bottom}"
                assert bar.x() >= outer_geo.left(), f"InfoBar 越出左边界: bar.x={bar.x()} < {outer_geo.left()}"
                img = QImage(bar.size(), QImage.Format_ARGB32)
                img.fill(Qt.transparent)
                bar.render(img)

            # 深色 Info 图标必须同时包含圆底强调色与高对比度前景像素
            info_bar = bars[0]
            assert info_bar.iconWidget.icon == InfoBarIcon.INFORMATION
            icon_img = QImage(info_bar.iconWidget.size(), QImage.Format_ARGB32)
            icon_img.fill(Qt.transparent)
            info_bar.iconWidget.render(icon_img)
            pal_dark_ocean = get_palette()
            bg_c = QColor(str(pal_dark_ocean["accent"]))
            fg_c = QColor(str(pal_dark_ocean["accent_fg_on"]))
            # 采样圆底环点与 'i' 竖线中心点，确认并非黑字叠暗底
            has_bg = False
            has_fg = False
            for px in range(10, 26):
                for py in range(10, 26):
                    c = icon_img.pixelColor(px, py)
                    if c.alpha() < 200:
                        continue
                    if abs(c.red() - bg_c.red()) < 24 and abs(c.green() - bg_c.green()) < 24 and abs(c.blue() - bg_c.blue()) < 24:
                        has_bg = True
                    if abs(c.red() - fg_c.red()) < 45 and abs(c.green() - fg_c.green()) < 45 and abs(c.blue() - fg_c.blue()) < 45:
                        has_fg = True
            assert has_bg and has_fg

            # 实时切换主题与配色后，存活的 InfoBar 样式同步更新
            apply_app_theme(theme_mode="light", color_scheme="rose", accent_mode="scheme")
            qapp.processEvents()
            rose_pal = get_palette()
            rose_info_bg = _blend_hex(str(rose_pal["dialog_bg"]), str(rose_pal["accent"]), 0.08)
            assert rose_info_bg in info_bar.styleSheet()

            # MessageBox 遮罩必须贴合宿主 FramelessDialog._outer 而非覆盖四周透明阴影区
            mbox = MessageBox("确认", "测试遮罩几何", dlg)
            mbox.show()
            qapp.processEvents()
            assert mbox.windowMask.geometry() == dlg._outer.geometry()
            assert "border-radius: 12px" in mbox.windowMask.styleSheet()
        finally:
            if mbox is not None:
                mbox.reject()
                mbox.close()
            for bar in bars:
                bar.close()
            dlg.close()
            qapp.processEvents()
    finally:
        apply_app_theme(
            theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
            color_scheme=prev_scheme,
            accent_mode=prev_accent_mode,
            custom_accent=prev_custom_accent,
        )
        qapp.processEvents()


def test_prompt_dialog_tone_adaptive_height_and_live_theme(qapp):
    """验证快捷弹窗 _PromptDialog 自适应高度/滚动、危险按钮颜色与打开期间实时换肤。"""
    from qfluentwidgets import PrimaryPushButton, Theme
    from qfluentwidgets.common.config import qconfig
    from ui.components.frameless_dialog import _PromptDialog
    from ui.theme import (
        apply_app_theme,
        get_current_accent_mode,
        get_current_color_scheme_id,
        get_current_custom_accent,
        get_palette,
    )

    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()
    prev_accent_mode = get_current_accent_mode()
    prev_custom_accent = get_current_custom_accent()
    short_dlg = None
    long_dlg = None
    try:
        apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
        qapp.processEvents()
        short_dlg = _PromptDialog("确认退选课程", "确定退选《高等数学》吗？", tone="danger", min_width=452, max_width=520)
        ok_btn = PrimaryPushButton("确认退选", short_dlg._outer)
        short_dlg.mark_danger_button(ok_btn)
        short_dlg.add_buttons(ok_btn)
        short_dlg.finalize_size(None, button_widths=(104,))
        assert short_dlg._scroll is None
        assert "#c42b1c" in ok_btn.styleSheet()
        assert str(get_palette()["error_fg"]) in short_dlg._title_accent.styleSheet()

        long_lines = "\n".join(f"• 第 {i} 门冲突课程：软件工程导论（周一 3-4 节）" for i in range(1, 28))
        long_dlg = _PromptDialog("检测到上课时间冲突", long_lines, tone="warning", min_width=452, max_width=520)
        long_dlg.finalize_size(None, button_widths=(100, 110))
        assert long_dlg._scroll is not None
        assert long_dlg.height() <= 520

        # 实时切换至深色 rose 主题
        apply_app_theme(theme_mode="dark", color_scheme="rose", accent_mode="scheme")
        qapp.processEvents()
        dark_pal = get_palette()
        assert "#d13438" in ok_btn.styleSheet()
        assert str(dark_pal["error_fg"]) in short_dlg._title_accent.styleSheet()
        assert str(dark_pal["text"]) in short_dlg._content_label.styleSheet()
        assert str(dark_pal["warning_fg"]) in long_dlg._title_accent.styleSheet()
        assert str(dark_pal["text"]) in long_dlg._content_label.styleSheet()
    finally:
        for d in (short_dlg, long_dlg):
            if d is not None:
                d.close()
        apply_app_theme(
            theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
            color_scheme=prev_scheme,
            accent_mode=prev_accent_mode,
            custom_accent=prev_custom_accent,
        )
        qapp.processEvents()


def test_notify_popup_and_plugin_dialogs_live_theme_refresh(qapp):
    """验证通知浮窗与切换IP/汕大助手子弹窗打开期间实时响应主题与配色切换。"""
    import importlib.util
    import sys
    from qfluentwidgets import Theme
    from qfluentwidgets.common.config import qconfig
    from ui.theme import (
        apply_app_theme,
        get_current_accent_mode,
        get_current_color_scheme_id,
        get_current_custom_accent,
        get_palette,
    )

    plugins_dir = Path(__file__).resolve().parents[1] / "plugins"
    if str(plugins_dir) not in sys.path:
        sys.path.insert(0, str(plugins_dir))
    from plugin_sdk import _NotifyPopup

    prev_mode = qconfig.themeMode.value
    prev_scheme = get_current_color_scheme_id()
    prev_accent_mode = get_current_accent_mode()
    prev_custom_accent = get_current_custom_accent()

    popup = None
    ip_dlg = None
    svc_dlg = None
    try:
        apply_app_theme(theme_mode="light", color_scheme="amber", accent_mode="scheme")
        qapp.processEvents()

        popup = _NotifyPopup("主题通知", "测试实时换肤正文", on_click=lambda: None, msecs=30000)
        amber_pal = get_palette()
        assert str(amber_pal["dialog_bg"]) in popup._card.styleSheet()
        assert str(amber_pal["accent"]) in popup._accent_bar.styleSheet()

        ip_path = plugins_dir / "切换ip" / "main.py"
        spec = importlib.util.spec_from_file_location("test_switch_ip_theme_mod", str(ip_path))
        ip_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ip_mod)
        ip_dlg = ip_mod.AdminRequiredDialog("测试修改 IP")

        stu_dir = plugins_dir / "汕大助手"
        if str(stu_dir) not in sys.path:
            sys.path.insert(0, str(stu_dir))
        from stu_assistant_core.service_module import SmartcardLostDialog
        svc_dlg = SmartcardLostDialog(MagicMock(), "oid_test")

        # 切换到深色 emerald
        apply_app_theme(theme_mode="dark", color_scheme="emerald", accent_mode="scheme")
        qapp.processEvents()
        em_pal = get_palette()
        assert str(em_pal["dialog_bg"]) in popup._card.styleSheet()
        assert str(em_pal["accent"]) in popup._accent_bar.styleSheet()
        assert str(em_pal["text"]) in popup._title_lbl.styleSheet()
        assert str(em_pal["accent"]) in popup._hint_lbl.styleSheet()
        assert str(em_pal["text"]).lstrip("#").lower() in ip_dlg._msg_lbl.styleSheet().lower()
        assert str(em_pal["subtext"]).lstrip("#").lower() in ip_dlg._note_lbl.styleSheet().lower()
        assert str(em_pal["error_fg"]).lstrip("#").lower() in svc_dlg._warn_title.styleSheet().lower()
        assert str(em_pal["subtext"]).lstrip("#").lower() in svc_dlg._warn_desc.styleSheet().lower()
    finally:
        if popup is not None:
            popup._dismiss()
        for d in (ip_dlg, svc_dlg):
            if d is not None:
                d.close()
        apply_app_theme(
            theme_mode="dark" if prev_mode == Theme.DARK else ("light" if prev_mode == Theme.LIGHT else "auto"),
            color_scheme=prev_scheme,
            accent_mode=prev_accent_mode,
            custom_accent=prev_custom_accent,
        )
        qapp.processEvents()













def test_frameless_dialog_resizable_disables_top_level_hfw(qapp):
    """可缩放 FramelessDialog 禁用顶层 heightForWidth 反弹，同时保留内部 FlowLayout 换行与固定弹窗原有语义。"""
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QLabel, QStackedWidget, QVBoxLayout, QWidget
    from qfluentwidgets import FlowLayout, PushButton, TableWidget
    from ui.components.frameless_dialog import FramelessDialog

    def _populate_hfw_content(dlg: FramelessDialog):
        wrap = QWidget(dlg._outer)
        vl = QVBoxLayout(wrap)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(8)

        lbl = QLabel("这是一段支持自动换行的说明文字，用于触发布局 heightForWidth 计算链路。", wrap)
        lbl.setWordWrap(True)
        vl.addWidget(lbl)

        bar = QWidget(wrap)
        fl = FlowLayout(bar, needAni=False)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setHorizontalSpacing(8)
        fl.setVerticalSpacing(6)
        btns = []
        for i in range(6):
            b = PushButton(f"操作按钮{i + 1}", bar)
            b.setMinimumWidth(110)
            fl.addWidget(b)
            btns.append(b)
        vl.addWidget(bar)

        stack = QStackedWidget(wrap)
        tbl = TableWidget(stack)
        tbl.setColumnCount(3)
        tbl.setRowCount(2)
        stack.addWidget(tbl)
        vl.addWidget(stack, 1)

        dlg.add_content(wrap, 1)
        return bar, btns

    dlg_res = FramelessDialog(resizable=True, stay_on_top=False)
    dlg_fix = FramelessDialog(resizable=False)
    try:
        bar, btns = _populate_hfw_content(dlg_res)
        _populate_hfw_content(dlg_fix)
        dlg_res.fit_initial_size(860, 560, min_w=500, min_h=340)
        dlg_fix.fit_initial_size(860, 560, min_w=500, min_h=340)
        dlg_res.show()
        dlg_fix.show()
        qapp.processEvents()

        # 1. 可缩放弹窗顶层禁用 heightForWidth，非可缩放弹窗保持父类语义
        assert dlg_res.hasHeightForWidth() is False
        assert dlg_res.heightForWidth(940) == -1
        assert dlg_fix.hasHeightForWidth() == super(FramelessDialog, dlg_fix).hasHeightForWidth()

        # 2. 内部 FlowLayout 在窄/宽窗口间正常自动换行，按钮不重叠
        dlg_res.setGeometry(QRect(0, 0, 500, 420))
        qapp.processEvents()
        narrow_h = bar.height()
        dlg_res.setGeometry(QRect(0, 0, 960, 420))
        qapp.processEvents()
        wide_h = bar.height()
        assert narrow_h > wide_h

        dlg_res.setGeometry(QRect(0, 0, 500, 420))
        qapp.processEvents()
        for i in range(len(btns)):
            for j in range(i + 1, len(btns)):
                assert not btns[i].geometry().intersects(btns[j].geometry())

        # 3. 可在 minimumHeight() 与首选高度之间自由缩小 setGeometry/resize，不被反弹
        target_min_h = max(dlg_res.minimumHeight(), 360)
        layout_pref_h = dlg_res.layout().minimumHeightForWidth(860)
        candidate_h = min(layout_pref_h - 10, 400) if layout_pref_h > target_min_h + 20 else target_min_h
        candidate_h = max(target_min_h, candidate_h)
        dlg_res.setGeometry(QRect(0, 0, 860, candidate_h))
        qapp.processEvents()
        assert dlg_res.width() == 860
        assert dlg_res.height() == candidate_h
    finally:
        dlg_res.close()
        dlg_fix.close()
        qapp.processEvents()


def test_traffic_popover_shortcuts_reuse_buttons_and_update_snapshot_diff(qapp):
    """验证结构指纹未变时复用快捷按钮并原地更新 tooltip/callback，且 update_snapshot 无布局变化返回 False。"""
    from qfluentwidgets import FluentIcon as FIF
    from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
    from ui.components.traffic_widget import TrafficPopover

    pop = TrafficPopover()
    try:
        calls = []
        sc1 = [
            {
                "id": "panel",
                "label": "控制面板",
                "icon": FIF.VPN,
                "badge": "",
                "tone": "default",
                "tooltip": "旧提示",
                "callback": lambda: calls.append("old"),
            }
        ]
        pop.set_shortcuts(sc1)
        assert len(pop._shortcut_buttons) == 1
        btn1 = pop._shortcut_buttons[0][0]
        assert btn1.toolTip() == "旧提示"

        sc2 = [
            {
                "id": "panel",
                "label": "控制面板",
                "icon": FIF.VPN,
                "badge": "",
                "tone": "default",
                "tooltip": "新提示",
                "callback": lambda: calls.append("new"),
            }
        ]
        pop.set_shortcuts(sc2)
        assert pop._shortcut_buttons[0][0] is btn1
        assert btn1.toolTip() == "新提示"

        triggered = []
        pop.shortcutTriggered.connect(lambda fn: (triggered.append(fn), fn()))
        btn1.click()
        assert calls == ["new"]
        assert len(triggered) == 1

        # 变更 badge 应重建按钮
        sc3 = [dict(sc2[0], badge="2")]
        pop.set_shortcuts(sc3)
        assert pop._shortcut_buttons[0][0] is not btn1

        # update_snapshot 首次切双栏返回 True，后续相同布局帧返回 False
        snap = TrafficSnapshot(
            timestamp=1.0,
            system=TrafficRate(up_bps=10.0, down_bps=20.0),
            active_adapters=("WLAN",),
            proxy=ProxyTrafficSnapshot(enabled=True, running=True, mode="campus", mode_label="校内+学术"),
        )
        assert pop.update_snapshot(snap) is True
        assert pop.update_snapshot(snap) is False
    finally:
        pop.close()
        pop.deleteLater()
        qapp.processEvents()
