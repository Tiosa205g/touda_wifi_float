"""离屏渲染 README 展示截图脚本（2x 高清，完全脱敏，不读写真实 config/）。

用法：
    uv run python scripts/render_readme_screenshots.py
"""

from __future__ import annotations

import math
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import MagicMock, patch

if sys.platform != "win32":
    os.environ["QT_QPA_PLATFORM"] = "offscreen"

REPO_ROOT = Path(__file__).resolve().parent.parent
DISPLAY_DIR = REPO_ROOT / "display"
PLUGINS_DIR = REPO_ROOT / "plugins"
ASSISTANT_DIR = PLUGINS_DIR / "汕大助手"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
for p in (str(PLUGINS_DIR), str(ASSISTANT_DIR)):
    if p not in sys.path:
        sys.path.append(p)

from PySide6.QtCore import QPoint, QRect, QRectF, QSize, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QIcon,
    QImage,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import FluentIcon as FIF

from main import VERSION
from src.config import CfgParse
from src.touda import wifi
from src.traffic_monitor import ProxyTrafficSnapshot, TrafficRate, TrafficSnapshot
from src.tray import Tray
from src.win_float_ball import FloatBall
from ui.components.traffic_widget import TrafficCapsule, TrafficPopover
from ui.components.waterball import WaterBall
from ui.theme import apply_app_theme, install_menu_theme_hook
from ui.windows.settings_window import SettingsWindow


def _render_widget(widget: QWidget, scale: float = 2.0) -> QImage:
    """将控件以指定 DPR 离屏渲染为透明底 ARGB32 QImage。"""
    widget.ensurePolished()
    if widget.layout() is not None:
        widget.layout().activate()
    size = widget.size()
    w = max(1, int(round(size.width() * scale)))
    h = max(1, int(round(size.height() * scale)))
    img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(scale)
    img.fill(Qt.transparent)
    painter = QPainter(img)
    painter.setRenderHints(
        QPainter.Antialiasing
        | QPainter.TextAntialiasing
        | QPainter.SmoothPixmapTransform
    )
    widget.render(painter, QPoint(0, 0))
    painter.end()
    return img


def _make_canvas(width: int, height: int, scale: float = 2.0) -> tuple[QImage, QPainter]:
    """创建深石板渐变展示画布。"""
    img = QImage(int(round(width * scale)), int(round(height * scale)), QImage.Format_ARGB32_Premultiplied)
    img.setDevicePixelRatio(scale)
    painter = QPainter(img)
    painter.setRenderHints(
        QPainter.Antialiasing
        | QPainter.TextAntialiasing
        | QPainter.SmoothPixmapTransform
    )
    grad = QLinearGradient(0, 0, width, height)
    grad.setColorAt(0.0, QColor("#181c24"))
    grad.setColorAt(0.5, QColor("#1d222d"))
    grad.setColorAt(1.0, QColor("#151922"))
    painter.fillRect(QRectF(0, 0, width, height), QBrush(grad))
    return img, painter


def _draw_caption(painter: QPainter, x: float, y: float, w: float, title: str, sub: str = ""):
    f1 = QFont("Microsoft YaHei UI")
    f1.setPixelSize(14)
    f1.setWeight(QFont.DemiBold)
    painter.setFont(f1)
    painter.setPen(QColor("#e2e8f0"))
    painter.drawText(QRectF(x, y, w, 22), Qt.AlignHCenter | Qt.AlignTop, title)
    if sub:
        f2 = QFont("Microsoft YaHei UI")
        f2.setPixelSize(11)
        painter.setFont(f2)
        painter.setPen(QColor("#94a3b8"))
        painter.drawText(QRectF(x, y + 22, w, 18), Qt.AlignHCenter | Qt.AlignTop, sub)


def _sample_histories() -> tuple[list[float], list[float], list[float], list[float]]:
    sys_down, sys_up, px_down, px_up = [], [], [], []
    for i in range(30):
        t = i / 29.0
        sd = (1.6 + 2.4 * (0.5 + 0.5 * math.sin(t * 5.2 - 0.8)) + 0.7 * math.cos(t * 11.0)) * 1024 * 1024
        su = (180 + 260 * (0.5 + 0.5 * math.sin(t * 4.1 + 0.6))) * 1024
        pd = (0.7 + 1.4 * (0.5 + 0.5 * math.sin(t * 4.8 - 1.1)) + 0.35 * math.cos(t * 9.5)) * 1024 * 1024
        pu = (80 + 140 * (0.5 + 0.5 * math.sin(t * 3.7 + 0.2))) * 1024
        sys_down.append(sd)
        sys_up.append(su)
        px_down.append(pd)
        px_up.append(pu)
    return sys_down, sys_up, px_down, px_up


def _make_snapshots() -> tuple[TrafficSnapshot, TrafficSnapshot]:
    sys_down, sys_up, px_down, px_up = _sample_histories()
    sys_rate = TrafficRate(
        down_bps=4.54 * 1024 * 1024,
        up_bps=475 * 1024,
        session_down_bytes=int(1.23 * 1024 ** 3),
        session_up_bytes=int(89.8 * 1024 ** 2),
    )
    snap_single = TrafficSnapshot(
        timestamp=1700000000.0,
        system=sys_rate,
        proxy=None,
        active_adapters=("WLAN",),
        history_down=tuple(sys_down),
        history_up=tuple(sys_up),
    )
    proxy_snap = ProxyTrafficSnapshot(
        enabled=True,
        running=True,
        active=True,
        mode="campus",
        mode_label="校内+学术",
        proxy_down_bps=2.23 * 1024 * 1024,
        proxy_up_bps=200 * 1024,
        proxy_total_down=int(399.1 * 1024 ** 2),
        proxy_total_up=int(27.3 * 1024 ** 2),
        direct_down_bps=1.13 * 1024 * 1024,
        direct_up_bps=123 * 1024,
        direct_total_down=int(251.8 * 1024 ** 2),
        direct_total_up=int(18.3 * 1024 ** 2),
        proxy_running=True,
        system_proxy_active=True,
        tun_enabled=False,
        tun_running=False,
        direct_passthrough=True,
    )
    snap_dual = TrafficSnapshot(
        timestamp=1700000000.0,
        system=sys_rate,
        proxy=proxy_snap,
        active_adapters=("WLAN",),
        history_down=tuple(sys_down),
        history_up=tuple(sys_up),
        proxy_history_down=tuple(px_down),
        proxy_history_up=tuple(px_up),
    )
    return snap_single, snap_dual


def render_float_balls(app: QApplication):
    """1. 悬浮球（内置三款皮肤）"""
    apply_app_theme(theme_mode="dark", color_scheme="ocean", accent_mode="scheme")
    app.processEvents()

    specs = (
        ("crystal", "琉璃水球"),
        ("naiwa", "奶蛙皮肤"),
        ("aurora", "星环极光"),
    )
    w, h = 520, 196
    canvas, painter = _make_canvas(w, h)
    col_w = w / 3.0
    for idx, (sid, label) in enumerate(specs):
        ball = WaterBall()
        ball.setFixedSize(116, 116)
        ball.set_skin(sid)
        ball.set_wifi_state("已登录", 512.0, 2048.0)
        ball.set_progress(78.0)
        ball.stop_animation()
        img = _render_widget(ball)
        cx = col_w * idx + (col_w - 116) / 2.0
        painter.drawImage(QPoint(int(cx), 20), img)
        _draw_caption(painter, col_w * idx, 148, col_w, label)
        ball.close()
    painter.end()
    canvas.save(str(DISPLAY_DIR / "悬浮球.png"))


def render_capsules(app: QApplication):
    """2. 网速胶囊（跟随皮肤材质与主题，单行 / 代理双行）"""
    snap_single, snap_dual = _make_snapshots()
    specs = (
        ("crystal", "dark", snap_single, "琉璃水球 · 本机单行", "深色胶囊"),
        ("naiwa", "light", snap_dual, "奶蛙皮肤 · 本机+代理双行", "浅色糖釉胶囊"),
        ("aurora", "dark", snap_dual, "星环极光 · 本机+代理双行", "深色胶囊"),
    )
    w, h = 760, 290
    canvas, painter = _make_canvas(w, h)
    col_w = w / 3.0
    for idx, (sid, mode, snap, title, sub) in enumerate(specs):
        apply_app_theme(theme_mode=mode, color_scheme="ocean", accent_mode="scheme")
        app.processEvents()

        ball = WaterBall()
        ball.setFixedSize(112, 112)
        ball.set_skin(sid)
        ball.set_wifi_state("已登录", 512.0, 2048.0)
        ball.set_progress(78.0)
        ball.stop_animation()
        b_img = _render_widget(ball)

        cap = TrafficCapsule()
        cap.set_skin_id(sid)
        cap.set_wifi_status(78.0, "已登录")
        cap.update_snapshot(snap)
        cap.refresh_theme()
        c_img = _render_widget(cap)

        bx = col_w * idx + (col_w - 112) / 2.0
        painter.drawImage(QPoint(int(bx), 20), b_img)
        cx = col_w * idx + (col_w - cap.width()) / 2.0
        cy = 144 if not cap.has_proxy_row() else 138
        painter.drawImage(QPoint(int(cx), int(cy)), c_img)
        _draw_caption(painter, col_w * idx, 218, col_w, title, sub)

        ball.close()
        cap.close()
    painter.end()
    canvas.save(str(DISPLAY_DIR / "网速胶囊.png"))


def render_popovers(app: QApplication):
    """3. 实时流量浮卡（单/双栏对称布局 + 1×4 代理开关 + 右下角汕大助手按钮）"""
    snap_single, snap_dual = _make_snapshots()

    def _build_pop(skin_id: str, mode: str, scheme: str, snap: TrafficSnapshot, badge: str, tone: str) -> QImage:
        apply_app_theme(theme_mode=mode, color_scheme=scheme, accent_mode="scheme")
        app.processEvents()
        pop = TrafficPopover()
        pop.set_skin_id(skin_id)
        pop.set_wifi_summary("校园网已登录 · 剩余 1.50 GiB (75%)")
        pop.set_proxy_controllable(True)
        pop.update_snapshot(snap)
        pop.set_shortcuts([
            {
                "id": "stu_assistant",
                "label": "汕大助手",
                "icon": FIF.APPLICATION,
                "badge": badge,
                "tone": tone,
                "tooltip": "打开汕大助手工作台",
                "callback": lambda: None,
            }
        ])
        pop.adjustSize()
        app.processEvents()
        img = _render_widget(pop)
        sz = pop.size()
        pop.close()
        return img, sz

    img_tl, sz_tl = _build_pop("crystal", "light", "ocean", snap_single, "", "default")
    img_tr, sz_tr = _build_pop("aurora", "dark", "indigo", snap_dual, "5·待缴", "warning")
    img_bl, sz_bl = _build_pop("naiwa", "light", "amber", snap_dual, "3", "accent")
    img_br, sz_br = _build_pop("crystal", "dark", "teal", snap_single, "2", "accent")

    pad_x, pad_y, gap_x, gap_y, cap_h = 34, 28, 28, 30, 32
    row1_h = max(sz_tl.height(), sz_tr.height())
    row2_h = max(sz_bl.height(), sz_br.height())
    row1_w = sz_tl.width() + gap_x + sz_tr.width()
    row2_w = sz_bl.width() + gap_x + sz_br.width()
    total_w = max(row1_w, row2_w) + pad_x * 2
    total_h = pad_y + row1_h + cap_h + gap_y + row2_h + cap_h + pad_y

    canvas, painter = _make_canvas(total_w, total_h)

    # Row 1: 左单栏(琉璃浅色) + 右双栏(星环深色)
    y1 = pad_y
    x1_l = pad_x
    x1_r = pad_x + sz_tl.width() + gap_x
    painter.drawImage(QPoint(x1_l, y1 + (row1_h - sz_tl.height()) // 2), img_tl)
    painter.drawImage(QPoint(x1_r, y1 + (row1_h - sz_tr.height()) // 2), img_tr)
    _draw_caption(painter, x1_l, y1 + row1_h + 6, sz_tl.width(), "琉璃水球 · 浅色 · 单栏本机监控")
    _draw_caption(painter, x1_r, y1 + row1_h + 6, sz_tr.width(), "星环极光 · 深色 · 对称双栏 WebVPN 分流与快捷控制")

    # Row 2: 左双栏(奶蛙浅色) + 右单栏(青碧深色)
    y2 = y1 + row1_h + cap_h + gap_y
    x2_l = pad_x
    x2_r = pad_x + sz_bl.width() + gap_x
    painter.drawImage(QPoint(x2_l, y2 + (row2_h - sz_bl.height()) // 2), img_bl)
    painter.drawImage(QPoint(x2_r, y2 + (row2_h - sz_br.height()) // 2), img_br)
    _draw_caption(painter, x2_l, y2 + row2_h + 6, sz_bl.width(), "奶蛙皮肤 · 浅色 · 对称双栏与右下角「汕大助手」入口")
    _draw_caption(painter, x2_r, y2 + row2_h + 6, sz_br.width(), "青碧海韵 · 深色 · 单栏模式")

    painter.end()
    canvas.save(str(DISPLAY_DIR / "流量浮卡.png"))


def render_context_menus(app: QApplication):
    """4. 右键菜单（浅色海湾蓝 + 深色深空靛蓝 + 展开外观与吸边二级菜单）"""
    with tempfile.TemporaryDirectory() as td:
        for fname in ("main.toml", "links.toml", "account_0.toml"):
            (Path(td) / fname).touch()
        CfgParse(os.path.join(td, "main.toml")).write("main", "current_account", 0)
        CfgParse(os.path.join(td, "links.toml")).write("汕大", "汕大官网", "https://www.stu.edu.cn/")
        acc = CfgParse(os.path.join(td, "account_0.toml"))
        acc.write("setting", "name", "24sanzhang")
        acc.write("setting", "password", "MTIzNDU2")

        def _capture_menu(mode: str, scheme: str):
            apply_app_theme(theme_mode=mode, color_scheme=scheme, accent_mode="scheme")
            app.processEvents()
            fb = FloatBall.__new__(FloatBall)
            fb.main_cfg = CfgParse(os.path.join(td, "main.toml"))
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
            fb._edge_auto_hide = True
            fb.get_skin_id = lambda: "crystal"
            fb.get_traffic_display_mode = lambda: "always"
            fb._is_menu_open = lambda: False
            fb.create_links_menu = lambda m: None
            with patch("src.win_float_ball._cfg_dir", return_value=td):
                menu = fb._build_menu()
                menu.adjustSize()
                sub = fb._appearance_menu
                sub.adjustSize()
                app.processEvents()
                m_img = _render_widget(menu)
                m_sz = menu.size()
                s_img = _render_widget(sub)
                s_sz = sub.size()
                menu.close()
                menu.deleteLater()
                return m_img, m_sz, s_img, s_sz

        m_light, sz_ml, _, _ = _capture_menu("light", "ocean")
        m_dark, sz_md, s_dark, sz_sd = _capture_menu("dark", "indigo")

    pad_x, pad_y, gap = 36, 26, 32
    content_h = max(sz_ml.height(), sz_md.height(), sz_sd.height())
    right_group_w = sz_md.width() + sz_sd.width() - 10
    total_w = pad_x * 2 + sz_ml.width() + gap + right_group_w
    total_h = pad_y + content_h + 36 + pad_y

    canvas, painter = _make_canvas(total_w, total_h)
    x_l = pad_x
    x_r = pad_x + sz_ml.width() + gap
    painter.drawImage(QPoint(x_l, pad_y + (content_h - sz_ml.height()) // 2), m_light)
    painter.drawImage(QPoint(x_r, pad_y + (content_h - sz_md.height()) // 2), m_dark)
    painter.drawImage(QPoint(x_r + sz_md.width() - 10, pad_y + (content_h - sz_sd.height()) // 2 + 12), s_dark)

    _draw_caption(painter, x_l, pad_y + content_h + 8, sz_ml.width(), "浅色 · 海湾蓝")
    _draw_caption(painter, x_r, pad_y + content_h + 8, right_group_w, "深色 · 深空靛蓝（展开外观与配色子菜单）")
    painter.end()
    canvas.save(str(DISPLAY_DIR / "右键菜单.png"))


def render_tray_menus(app: QApplication):
    """5. 系统托盘菜单（浅色 + 深色并排，带实时网速条与修复后的切换图标）"""
    _, snap_dual = _make_snapshots()
    st = wifi.state(state="已登录", used=512.0, total=2048.0, name="24sanzhang")

    def _capture_tray(mode: str, scheme: str, ball_hidden: bool):
        apply_app_theme(theme_mode=mode, color_scheme=scheme, accent_mode="scheme")
        app.processEvents()
        host = QWidget()
        host.setWindowIcon(QIcon(str(REPO_ROOT / "res" / "ico" / "favicon.ico")))
        host.setHidden(ball_hidden)
        tray = Tray(parent=host, version=VERSION)
        tray.profile.onUpdateState(st)
        tray._last_traffic = snap_dual
        tray.set_traffic_enabled(True)
        tray.onMenuShow()
        tray.menu.adjustSize()
        app.processEvents()
        img = _render_widget(tray.menu)
        sz = tray.menu.size()
        tray._disconnect_icon_theme_watchers()
        tray.hide()
        host.close()
        return img, sz

    img_l, sz_l = _capture_tray("light", "ocean", ball_hidden=False)
    img_d, sz_d = _capture_tray("dark", "teal", ball_hidden=True)

    pad_x, pad_y, gap = 34, 24, 28
    h_max = max(sz_l.height(), sz_d.height())
    total_w = pad_x * 2 + sz_l.width() + gap + sz_d.width()
    total_h = pad_y + h_max + 36 + pad_y

    canvas, painter = _make_canvas(total_w, total_h)
    x_l = pad_x
    x_r = pad_x + sz_l.width() + gap
    painter.drawImage(QPoint(x_l, pad_y + (h_max - sz_l.height()) // 2), img_l)
    painter.drawImage(QPoint(x_r, pad_y + (h_max - sz_d.height()) // 2), img_d)
    _draw_caption(painter, x_l, pad_y + h_max + 6, sz_l.width(), "浅色 · 海湾蓝（悬浮球可见）")
    _draw_caption(painter, x_r, pad_y + h_max + 6, sz_d.width(), "深色 · 青碧海韵（悬浮球已隐藏）")
    painter.end()
    canvas.save(str(DISPLAY_DIR / "托盘菜单.png"))


def _prepare_temp_cfg(td: str, *, with_account: bool = True):
    for fname in ("main.toml", "links.toml", "account_0.toml"):
        (Path(td) / fname).touch()
    mc = CfgParse(os.path.join(td, "main.toml"))
    mc.write_many(
        {
            "main": {"current_account": 0, "timer_interval": 60000, "network_mode": "auto"},
            "ui": {
                "theme": "light",
                "color_scheme": "ocean",
                "accent_mode": "scheme",
                "skin": "crystal",
                "edge_snap": True,
                "edge_auto_hide": True,
                "traffic_display": "always",
            },
            "guide": {"completed": with_account},
        }
    )
    if with_account:
        ac = CfgParse(os.path.join(td, "account_0.toml"))
        ac.write("setting", "name", "24sanzhang")
        ac.write("setting", "password", "MTIzNDU2")
    lc = CfgParse(os.path.join(td, "links.toml"))
    lc.write("汕大", "汕大官网", "https://www.stu.edu.cn/")
    lc.write("汕大", "教务系统", "https://jw.stu.edu.cn/")


def render_guide_and_settings(app: QApplication):
    """6 & 7. 新版新手引导 + 新版外观与皮肤设置界面"""
    # 6. 新手引导
    with tempfile.TemporaryDirectory() as td:
        _prepare_temp_cfg(td, with_account=False)
        apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
        app.processEvents()
        with patch("ui.windows.settings_window._get_config_dir", return_value=td):
            win = SettingsWindow(version=VERSION, initial_tab="guideInterface")
            win.setAttribute(Qt.WA_DontShowOnScreen, True)
            win.resize(1000, 650)
            win.guideInterface.previewBall.stop_animation()
            win.show()
            app.processEvents()
            img = _render_widget(win)
            img.save(str(DISPLAY_DIR / "新手引导.png"))
            win.close()
            app.processEvents()

    # 7. 设置界面（外观与皮肤：展示自绘标题栏/侧边栏 + 悬浮球预览 + 主题配色选择器 + 强调色）
    with tempfile.TemporaryDirectory() as td:
        _prepare_temp_cfg(td, with_account=True)
        apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
        app.processEvents()
        with patch("ui.windows.settings_window._get_config_dir", return_value=td):
            win = SettingsWindow(version=VERSION, initial_tab="skinInterface")
            win.setAttribute(Qt.WA_DontShowOnScreen, True)
            win.resize(1040, 860)
            win.skinInterface.skinPreview.stop_animation()
            win.show()
            app.processEvents()
            sb = win.skinInterface.verticalScrollBar()
            if sb is not None:
                sb.setValue(0)
            app.processEvents()
            img = _render_widget(win)
            img.save(str(DISPLAY_DIR / "设置界面.png"))
            win.close()
            app.processEvents()


def render_stu_assistant(app: QApplication):
    """8. 汕大助手统一工作台面板（左侧导航角标 + OA 通知列表脱敏示例）"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("stu_assistant_render_mod", str(ASSISTANT_DIR / "main.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    from stu_assistant_core.panel import StuAssistantWindow

    apply_app_theme(theme_mode="light", color_scheme="ocean", accent_mode="scheme")
    app.processEvents()

    plg = mod.Plugin()
    plg.api = MagicMock()
    plg.api.MAIN_CFG = ""
    plg.api.CFG_DIR = ""
    plg.api.parent = None
    plg.sdk = MagicMock()
    plg.oa_client = MagicMock()
    plg.service_client = MagicMock()
    plg.power_client = MagicMock()
    plg._oa_new_count = 2
    plg._mail_unread = 3
    plg._service_login_cache = {"name": "24sanzhang", "ok": True, "ts": 9e18}
    plg._power_cache = {
        "summary": {
            "check_count": 0,
            "unpaid_count": 1,
            "unpaid_total": 18.50,
            "badge_text": "待缴 ¥18.50",
            "badge_tone": "warning",
            "tooltip": "有 1 笔待缴",
        }
    }
    plg._panel_win = None
    plg._compose_dlgs = []
    plg._disabled = False
    plg.get_current_account = lambda: {"name": "24sanzhang", "pwd": ""}
    plg.list_accounts = lambda: [{"idx": 0, "name": "24sanzhang", "email": "24sanzhang@stu.edu.cn"}]

    sample_rows = [
        {"docid": 50120, "title": "关于 2026-2027 学年秋季学期期末考试安排及考风考纪的通知", "dept": "教务处", "date": "2026-12-15", "is_new": True},
        {"docid": 50119, "title": "关于开展 2026 年冬季校园网络安全巡检与系统维护的公告", "dept": "网络与信息中心", "date": "2026-12-14", "is_new": True},
        {"docid": 50118, "title": "关于申报 2027 年春季学期本科生创新创业训练计划项目的通知", "dept": "教务处", "date": "2026-12-13", "is_new": False},
        {"docid": 50117, "title": "图书馆期末复习周延长开放时间及研修间预约调整公告", "dept": "图书馆", "date": "2026-12-12", "is_new": False},
        {"docid": 50116, "title": "关于 2026 年寒假学生宿舍水电抄表与留校住宿申请的通知", "dept": "后勤管理处", "date": "2026-12-11", "is_new": False},
        {"docid": 50115, "title": "汕头大学「海洋与智能计算」前沿学术系列讲座（第 18 期）", "dept": "科研处", "date": "2026-12-10", "is_new": False},
        {"docid": 50114, "title": "关于公布 2026 年下半年全国大学英语四、六级考试成绩查询方式的通知", "dept": "教务处", "date": "2026-12-09", "is_new": False},
        {"docid": 50113, "title": "校园班车东海岸校区至桑浦山校区冬季运行时刻表微调说明", "dept": "党政办公室", "date": "2026-12-08", "is_new": False},
        {"docid": 50112, "title": "关于做好 2026 年度学生医疗保险报销材料集中受理的通知", "dept": "学生处", "date": "2026-12-07", "is_new": False},
        {"docid": 50111, "title": "体育园室内场馆元旦假期开放安排及线上预约指南", "dept": "体育部", "date": "2026-12-06", "is_new": False},
        {"docid": 50110, "title": "关于 2026 年秋季学期本科生转专业考核结果公示的通知", "dept": "教务处", "date": "2026-12-05", "is_new": False},
        {"docid": 50109, "title": "校园一卡通寒假期间圈存机及自助终端服务保障通知", "dept": "网络与信息中心", "date": "2026-12-04", "is_new": False},
    ]

    with patch("stu_assistant_core.oa_module.run_bg", lambda *a, **kw: None), \
         patch("stu_assistant_core.oa_module._get_watermark", return_value=50118), \
         patch("stu_assistant_core.oa_module._load_read_set", return_value=set()):
        win = StuAssistantWindow(plg, initial_module="oa")
        win.setAttribute(Qt.WA_DontShowOnScreen, True)
        win.resize(1040, 600)
        oa_page = win.get_page("oa")
        if oa_page is not None:
            if hasattr(oa_page, "combo_dept"):
                oa_page.combo_dept.blockSignals(True)
                oa_page.combo_dept.clear()
                oa_page.combo_dept.addItems(["全部单位", "教务处", "网络与信息中心", "图书馆", "后勤管理处", "学生处"])
                oa_page.combo_dept.setCurrentIndex(0)
                oa_page.combo_dept.blockSignals(False)
            oa_page._rows = sample_rows
            oa_page._total = 1860
            oa_page._total_pages = 124
            oa_page._page = 1
            oa_page._fill_table(sample_rows)
            oa_page._set_status("第 1 / 124 页 · 共 1860 条公开通知 · 2 条新通知")
            if hasattr(oa_page, "lbl_page"):
                oa_page.lbl_page.setText("第 1 / 124 页")
        win.show()
        app.processEvents()
        img = _render_widget(win)
        img.save(str(DISPLAY_DIR / "汕大助手.png"))
        win.close()
        app.processEvents()


def main():
    DISPLAY_DIR.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    app.setFont(QFont("Microsoft YaHei UI", 9))
    install_menu_theme_hook()

    render_float_balls(app)
    print("✓ display/悬浮球.png")
    render_capsules(app)
    print("✓ display/网速胶囊.png")
    render_popovers(app)
    print("✓ display/流量浮卡.png")
    render_context_menus(app)
    print("✓ display/右键菜单.png")
    render_tray_menus(app)
    print("✓ display/托盘菜单.png")
    render_guide_and_settings(app)
    print("✓ display/新手引导.png")
    print("✓ display/设置界面.png")
    render_stu_assistant(app)
    print("✓ display/汕大助手.png")


if __name__ == "__main__":
    main()
