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
