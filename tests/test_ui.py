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

            # 第 2 步复制学号并校验实时 TOTP 预览与保存
            gi._copy_wifi_user_to_vpn()
            assert gi.editVpnName.text() == "24sanzhang"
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

