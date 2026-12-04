"""Qt UI 离屏单元测试：水球、更新弹窗 HTML 转义、设置页账号真实索引与信号清理"""

import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication
from qfluentwidgets import Theme, setTheme

import ui.windows.settings_window as sw_mod
from src.config import CfgParse
from ui.components.frameless_dialog import UpdateDialog
from ui.components.waterball import WaterBall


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
