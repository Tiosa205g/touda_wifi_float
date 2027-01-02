import os
import re
import sys
import ctypes
import weakref
import webbrowser
import base64
from functools import partial
from typing import Optional
from urllib.parse import urlsplit
import pyotp
from PySide6.QtCore import QEasingCurve, QEvent, QPoint, QPropertyAnimation, QRect, QSize, QTimer, Slot
from PySide6.QtGui import QCursor, QGuiApplication, QMouseEvent, Qt
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import RoundMenu, Action, MenuAnimationType
from qfluentwidgets import FluentIcon as FIF
from qfluentwidgets.common.screen import getCurrentScreenGeometry
from ui.float_ball import UI_FloatBall
from ui.skins import list_skins, reload_custom_skins, reload_custom_skins_if_changed
from ui.skins.base import format_remaining_quota
from src import touda, config, update_checker
from src.fullscreen_monitor import (
    FULLSCREEN_HIDE_MODE_ALL,
    FULLSCREEN_HIDE_MODE_LIST,
    FULLSCREEN_HIDE_MODE_OFF,
    FULLSCREEN_HIDE_MODE_OPTIONS,
    FullscreenWindowInfo,
    detect_fullscreen_window_for_hwnd,
    format_fullscreen_label,
    matches_fullscreen_rule,
    normalize_fullscreen_hide_apps,
    normalize_fullscreen_hide_mode,
    normalize_fullscreen_rule,
    should_hide_for_fullscreen,
)
from src.logging_config import logger
from src.memory_utils import schedule_memory_reclaim
from src.network_mode import (
    NETWORK_MODE_AUTO,
    NETWORK_MODE_CAMPUS_ONLY,
    NETWORK_MODE_PROXY_ONLY,
    ProxyEffectiveStatus,
    normalize_network_mode,
    probe_campus_network,
    probe_campus_network_detail,
)
from src.totp_utils import ClipboardGuard, generate_totp, is_expiring_soon
from src.traffic_monitor import TrafficMonitor, TrafficSnapshot
from ui.components.frameless_dialog import FramelessDialog, pick_accent_color
from ui.components.traffic_widget import TrafficCapsule, TrafficPopover
from ui.theme import (
    ACCENT_MODE_OPTIONS,
    THEME_MODE_OPTIONS,
    apply_app_theme,
    get_color_scheme,
    get_current_accent_mode,
    get_current_color_scheme_id,
    get_current_custom_accent,
    get_current_theme_mode,
    get_system_accent_color,
    is_dark_theme,
    list_color_schemes,
    make_color_dot_icon,
)


def _cfg_dir() -> str:
    """获取配置目录路径（延迟求值，避免模块导入时锁定 os.getcwd()）"""
    return os.path.join(os.getcwd(), "config")


def _decode_b64(raw) -> str:
    """容错 Base64 解码，避免配置文件损坏导致崩溃"""
    if not raw:
        return ""
    try:
        return base64.b64decode(str(raw).encode("utf-8")).decode("utf-8")
    except Exception:
        logger.warning("Base64 解码失败，已回退为空字符串")
        return ""


_TRAFFIC_MODES = ("always", "capsule", "hover", "off")
TRAFFIC_DISPLAY_OPTIONS = (
    ("always", "胶囊与悬停浮卡"),
    ("capsule", "仅网速胶囊"),
    ("hover", "仅悬停浮卡"),
    ("off", "关闭"),
)


def _normalize_traffic_mode(val) -> str:
    v = str(val or "always").strip().lower()
    return v if v in _TRAFFIC_MODES else "always"


def _traffic_shows_capsule(mode: str) -> bool:
    return mode in ("always", "capsule")


def _traffic_shows_popover(mode: str) -> bool:
    return mode in ("always", "hover")


def _parse_bool(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes", "on")


_URL_RE = re.compile(r"https?://[^\s<>\"'\u3000-\u303f\uff00-\uffef\u4e00-\u9fff]+", re.I)
_TRAILING_PUNCT = ".,;:!?，。；：！？"
_BARE_HOST_RE = re.compile(
    r"^(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(?::\d+)?(?:/[^\s]*)?$"
)


def _extract_url_from_text(raw: str) -> Optional[str]:
    """从剪贴板文本中提取首个有效网址（支持带前后说明文字及无协议头的裸域名）"""
    text = (raw or "").strip()
    if not text:
        return None
    m = _URL_RE.search(text)
    if m:
        candidate = m.group(0).rstrip(_TRAILING_PUNCT)
        try:
            if urlsplit(candidate).hostname:
                return candidate
        except ValueError:
            pass
    first_token = text.split()[0].rstrip(_TRAILING_PUNCT)
    if _BARE_HOST_RE.match(first_token):
        return f"http://{first_token}"
    return None


def _convert_text_urls_to_webvpn(text: str) -> tuple[str, int, int]:
    """将文本中的全部 http(s) 网址批量转换为 WebVPN 地址，返回 (新文本, 识别总数, 实际转换数)"""
    if not text:
        return "", 0, 0
    total = 0
    converted = 0

    def _repl(match: re.Match) -> str:
        nonlocal total, converted
        raw = match.group(0)
        core = raw.rstrip(_TRAILING_PUNCT)
        suffix = raw[len(core):]
        total += 1
        if "webvpn.stu.edu.cn:8118" in core:
            return raw
        vpn_url = touda.get_vpn_url(core)
        if vpn_url:
            converted += 1
            return vpn_url + suffix
        return raw

    new_text = _URL_RE.sub(_repl, text)
    return new_text, total, converted


class MyRoundMenu(RoundMenu):
    """支持点击展开且多级子菜单自动避开屏幕边缘的圆角菜单。"""

    def __init__(self, title="", parent=None):
        super().__init__(title, parent)
        self._expand_left = False
        self._aim_anchor: Optional[QPoint] = None
        self._leave_timer = QTimer(self)
        self._leave_timer.setSingleShot(True)
        self._leave_timer.timeout.connect(self._on_leave_timeout)
        # 缩短悬停展开延迟（默认 400ms 偏慢），滑动切换子菜单更跟手
        self.timer.setInterval(160)

    def _sync_view_size(self):
        """重置 view 最小尺寸与分隔线缓存宽度，使动态文案变短或重建后菜单能正常收缩。"""
        separators = []
        for i in range(self.view.count()):
            it = self.view.item(i)
            if it is not None and it.data(Qt.DecorationRole) == "seperator":
                separators.append(it)
                it.setSizeHint(QSize(1, it.sizeHint().height() or 9))
        self.view.setMinimumSize(0, 0)
        self.view.adjustSize()
        m = self.view.viewportMargins()
        sep_w = max(1, self.view.width() - m.left() - m.right())
        for it in separators:
            it.setSizeHint(QSize(sep_w, it.sizeHint().height() or 9))
        self.view.updateGeometries()

    def adjustSize(self):
        self._sync_view_size()
        super().adjustSize()
        lay = self.layout()
        if lay is not None:
            lay.activate()

    def sizeHint(self) -> QSize:
        # QMenu.sizeHint() 仅统计原生 QAction，对于仅含子菜单的菜单（如“插件”）会返回 (-1, -1)
        self.adjustSize()
        return self.size()

    def _stop_ani(self):
        if self.aniManager is None:
            return
        grp = getattr(self.aniManager, "aniGroup", None)
        if grp is not None:
            grp.stop()
        ani_obj = getattr(self.aniManager, "ani", None)
        if ani_obj is not None:
            ani_obj.stop()

    def exec(self, pos, ani=True, aniType=MenuAnimationType.FADE_IN_DROP_DOWN):
        # PySide6 中 QMenu 子类的子类若不显式声明 exec，会回退调用阻塞式的 C++ QMenu.exec
        self._stop_ani()
        self.adjustSize()
        if not ani:
            aniType = MenuAnimationType.NONE
        if aniType == MenuAnimationType.NONE:
            self.clearMask()
            self.setWindowOpacity(1.0)
        screen_rect = self._screen_rect_for_point(pos)
        clamped_pos = self._clamp_menu_pos(pos, screen_rect=screen_rect)
        if not self.isSubMenu:
            self._expand_left = False
        result = super().exec(clamped_pos, ani, aniType)
        # 若跨屏调用导致库内 MenuAnimationManager 按光标所在屏错误钳制，矫正到目标屏位置
        m = self.layout().contentsMargins()
        target_pos = QPoint(clamped_pos.x() - m.left(), clamped_pos.y() - 4)
        if aniType == MenuAnimationType.NONE:
            if self.pos() != target_pos:
                self.move(target_pos)
        elif (
            aniType in (MenuAnimationType.DROP_DOWN, MenuAnimationType.FADE_IN_DROP_DOWN)
            and self.aniManager is not None
        ):
            ani_obj = getattr(self.aniManager, "ani", None)
            if ani_obj is not None and ani_obj.endValue() != target_pos:
                grp = getattr(self.aniManager, "aniGroup", None)
                offset_y = 8 if aniType == MenuAnimationType.FADE_IN_DROP_DOWN else int((self.height() + 5) / 2)
                if grp is not None:
                    grp.stop()
                    ani_obj.setStartValue(target_pos - QPoint(0, offset_y))
                    ani_obj.setEndValue(target_pos)
                    grp.start()
                else:
                    ani_obj.stop()
                    ani_obj.setStartValue(target_pos - QPoint(0, offset_y))
                    ani_obj.setEndValue(target_pos)
                    ani_obj.start()
        return result

    def _screen_rect_for_point(self, pos: QPoint) -> QRect:
        screen = QGuiApplication.screenAt(pos)
        if screen is not None:
            return screen.availableGeometry()
        if self.parentMenu is not None and self.parentMenu.isVisible():
            center = self.parentMenu.view.mapToGlobal(self.parentMenu.view.rect().center())
            screen = QGuiApplication.screenAt(center)
            if screen is not None:
                return screen.availableGeometry()
        return getCurrentScreenGeometry()

    def _clamp_menu_pos(self, pos: QPoint, screen_rect: Optional[QRect] = None) -> QPoint:
        """将传入 exec 的坐标钳制在可用屏幕内，确保四周边缘均不越界。"""
        if screen_rect is None:
            screen_rect = self._screen_rect_for_point(pos)
        m = self.layout().contentsMargins()
        min_x = screen_rect.left()
        max_x = max(min_x, screen_rect.right() - self.width() - 5 + m.left())
        min_y = screen_rect.top() + 4 - m.top()
        max_y = max(min_y, screen_rect.bottom() - self.height() + 14)
        return QPoint(
            max(min_x, min(pos.x(), max_x)),
            max(min_y, min(pos.y(), max_y)),
        )

    def _final_pos(self) -> QPoint:
        """返回菜单弹出动画结束后的全局坐标（动画未运行时即当前 pos）。"""
        if self.aniManager is not None:
            ani = getattr(self.aniManager, "ani", None)
            if ani is not None and ani.state() == QPropertyAnimation.Running:
                end_val = ani.endValue()
                if isinstance(end_val, QPoint):
                    return end_val
        return self.pos()

    def _compute_submenu_pos(self, item) -> tuple[QPoint, bool]:
        """计算子菜单弹出位置及展开方向，多级菜单在屏幕边缘时自动向有空间一侧避让。"""
        sub_menu = item.data(Qt.UserRole)
        sub_menu.adjustSize()

        delta = self._final_pos() - self.pos()
        parent_view_top_left = self.view.mapToGlobal(QPoint(0, 0)) + delta
        parent_view_rect = QRect(parent_view_top_left, self.view.size())
        screen_rect = self._screen_rect_for_point(parent_view_rect.center())

        w = self.view.itemWidget(item)
        if w is not None:
            item_top_y = w.mapToGlobal(QPoint(0, 0)).y() + delta.y()
        else:
            item_top_y = (
                self.view.viewport().mapToGlobal(self.view.visualItemRect(item).topLeft()).y()
                + delta.y()
            )

        gap = 5
        sub_margins = sub_menu.layout().contentsMargins()
        sub_view_w = sub_menu.view.width()
        sub_w = sub_menu.width()

        right_x = parent_view_rect.right() + 1 + gap
        max_right_x = screen_rect.right() - sub_w - 5 + sub_margins.left()
        right_fits = (right_x >= screen_rect.left()) and (right_x <= max_right_x)

        left_x = parent_view_rect.left() - gap - sub_view_w
        left_fits = (left_x >= screen_rect.left()) and (left_x <= max_right_x)

        prefer_left = bool(getattr(self, "_expand_left", False))
        candidates = (
            ((left_x, True, left_fits), (right_x, False, right_fits))
            if prefer_left
            else ((right_x, False, right_fits), (left_x, True, left_fits))
        )
        chosen = next(((cx, is_left) for cx, is_left, fits in candidates if fits), None)
        if chosen is not None:
            x, expand_left = chosen
        else:
            avail_left = parent_view_rect.left() - screen_rect.left()
            avail_right = screen_rect.right() - parent_view_rect.right()
            if avail_left > avail_right or (prefer_left and avail_left == avail_right):
                x, expand_left = screen_rect.left(), True
            else:
                x, expand_left = max(screen_rect.left(), max_right_x), False

        view_pad_top = sub_menu.view.viewportMargins().top()
        ideal_y = item_top_y - view_pad_top + 4 - sub_margins.top()
        pos = sub_menu._clamp_menu_pos(QPoint(x, ideal_y), screen_rect=screen_rect)
        return pos, expand_left

    def _popup_submenu(self, item, *, ani: Optional[bool] = None):
        sub_menu = item.data(Qt.UserRole)
        if not isinstance(sub_menu, RoundMenu) or not sub_menu.isEnabled():
            return
        if ani is None:
            ani = (
                self.aniManager is None
                or type(self.aniManager).__name__ != "DummyMenuAnimationManager"
            )
        for other in self._subMenus:
            if other is not sub_menu and other.isVisible():
                other._hideMenu(False)
        pos, expand_left = self._compute_submenu_pos(item)
        if isinstance(sub_menu, MyRoundMenu):
            sub_menu._expand_left = expand_left
            sub_menu._leave_timer.stop()
            cursor = QCursor.pos()
            pview_rect = QRect(self.view.mapToGlobal(QPoint(0, 0)), self.view.size())
            sub_menu._aim_anchor = (
                cursor if pview_rect.contains(cursor) else pview_rect.center()
            )
        sub_menu.exec(pos, ani=ani)

    def _onItemClicked(self, item):
        try:
            action = item.data(Qt.UserRole)
        except RuntimeError:
            return
        if action in self._subMenus:
            super()._onItemClicked(item)
            try:
                if action in self._subMenus and action.isEnabled():
                    self.timer.stop()
                    self.lastHoverItem = item
                    self.lastHoverSubMenuItem = item
                    if not action.isVisible():
                        self._popup_submenu(item)
            except RuntimeError:
                return
            return

        # 普通 Action：先关闭菜单，再通过单次 0ms 定时器异步触发 action.trigger()，
        # 让 C++ QAbstractItemView::mouseReleaseEvent 先完整退出调用栈。
        # 否则若回调内打开弹窗并在弹窗存活期间重建菜单（deleteLater 销毁当前子菜单/view），
        # 弹窗关闭返回 C++ mouseReleaseEvent 时会因对象已释放触发 Access Violation 闪退。
        if action not in self._actions or not action.isEnabled():
            return
        if self.view.itemWidget(item) and not action.property("selectable"):
            return

        self._hideMenu(False)
        if self.isSubMenu:
            self._closeParentMenu()

        def _fire(act=action):
            try:
                act.trigger()
            except RuntimeError:
                pass

        QTimer.singleShot(0, _fire)

    def _onShowMenuTimeOut(self):
        if (
            self.lastHoverSubMenuItem is None
            or self.lastHoverItem is not self.lastHoverSubMenuItem
        ):
            return
        item = self.lastHoverSubMenuItem
        try:
            w = self.view.itemWidget(item)
            if w is None or w.menu.parentMenu is None or w.menu.parentMenu.isHidden():
                return
            if not w.menu.isVisible():
                self._popup_submenu(item)
        except RuntimeError:
            self.lastHoverItem = None
            self.lastHoverSubMenuItem = None

    def _contains_in_ancestors(self, global_pos: QPoint) -> bool:
        menu = self.parentMenu
        while menu is not None:
            if menu.isVisible() and menu.geometry().contains(global_pos):
                return True
            menu = getattr(menu, "parentMenu", None)
        return False

    def _trigger_item_rect(self) -> QRect:
        """返回触发当前子菜单的父菜单项矩形（横向拉满父菜单可视区域，消除内边距缝隙）。"""
        pview = self.parentMenu.view
        vp_origin = pview.viewport().mapToGlobal(QPoint(0, 0))
        rect = pview.visualItemRect(self.menuItem).translated(vp_origin)
        parent_view_rect = QRect(pview.mapToGlobal(QPoint(0, 0)), pview.size())
        rect.setLeft(parent_view_rect.left())
        rect.setRight(parent_view_rect.right())
        return rect

    @staticmethod
    def _point_in_triangle(pt: QPoint, a: QPoint, b: QPoint, c: QPoint) -> bool:
        def _cross(p1: QPoint, p2: QPoint, p3: QPoint) -> int:
            return (p1.x() - p3.x()) * (p2.y() - p3.y()) - (p2.x() - p3.x()) * (p1.y() - p3.y())

        d1 = _cross(pt, a, b)
        d2 = _cross(pt, b, c)
        d3 = _cross(pt, c, a)
        return not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0))

    def _onItemEntered(self, item):
        super()._onItemEntered(item)
        try:
            if not isinstance(item.data(Qt.UserRole), RoundMenu):
                self.timer.stop()
        except RuntimeError:
            self.timer.stop()

    def _is_in_safe_triangle(
        self, pos: QPoint, self_view_rect: QRect, parent_view_rect: QRect
    ) -> bool:
        if self._aim_anchor is None:
            return False
        m = self.layout().contentsMargins()
        final_view_rect = QRect(self._final_pos() + QPoint(m.left(), m.top()), self.view.size())
        target_rect = self_view_rect.united(final_view_rect)
        is_left = target_rect.center().x() < parent_view_rect.center().x()
        edge_x = target_rect.right() if is_left else target_rect.left()
        # 锚点略向反方向回退 4px，避免对角线像素阶梯抖动误退出三角区
        anchor = QPoint(self._aim_anchor.x() + (4 if is_left else -4), self._aim_anchor.y())
        pad = 12
        return self._point_in_triangle(
            pos,
            anchor,
            QPoint(edge_x, target_rect.top() - pad),
            QPoint(edge_x, target_rect.bottom() + pad),
        )

    def _on_leave_timeout(self):
        if not self.isVisible() or not self.isSubMenu or self.parentMenu is None:
            return
        cursor = QCursor.pos()
        self_view_rect = QRect(self.view.mapToGlobal(QPoint(0, 0)), self.view.size())
        if self_view_rect.contains(cursor):
            return
        try:
            if self.menuItem is not None and self._trigger_item_rect().contains(cursor):
                return
        except RuntimeError:
            pass
        try:
            self.parentMenu.view.clearSelection()
        except RuntimeError:
            pass
        self._hideMenu(False)

    def enterEvent(self, e):
        self._leave_timer.stop()
        super().enterEvent(e)

    def leaveEvent(self, e):
        self.timer.stop()
        self.lastHoverItem = None
        super().leaveEvent(e)

    def hideEvent(self, e):
        self._leave_timer.stop()
        self.timer.stop()
        self._stop_ani()
        super().hideEvent(e)

    def mousePressEvent(self, e):
        w = self.childAt(e.position().toPoint())
        if (w is self.view) or self.view.isAncestorOf(w):
            return
        global_pos = e.globalPosition().toPoint()
        if self._contains_in_ancestors(global_pos):
            if self.isSubMenu and self.parentMenu is not None and self.menuItem is not None:
                if not self._trigger_item_rect().contains(global_pos):
                    self._hideMenu(False)
            return
        self._hideMenu(True)

    def mouseMoveEvent(self, e):
        if not self.isSubMenu or self.parentMenu is None or self.menuItem is None:
            return
        pos = e.globalPosition().toPoint()
        view = self.parentMenu.view
        parent_view_rect = QRect(view.mapToGlobal(QPoint(0, 0)), view.size())
        self_view_rect = QRect(self.view.mapToGlobal(QPoint(0, 0)), self.view.size())
        item_rect = self._trigger_item_rect()

        if self_view_rect.contains(pos) or item_rect.contains(pos):
            self._leave_timer.stop()
            self._aim_anchor = pos
            return

        if parent_view_rect.contains(pos):
            # 沿对角线向子菜单移动时保留安全三角缓冲；垂直滑动到其他父菜单项时立即切换
            if self._is_in_safe_triangle(pos, self_view_rect, parent_view_rect):
                if not self._leave_timer.isActive():
                    self._leave_timer.start(220)
                return

            self._leave_timer.stop()
            parent = self.parentMenu
            view.clearSelection()
            self._hideMenu(False)
            vp_pos = view.viewport().mapFromGlobal(pos)
            QApplication.sendEvent(
                view.viewport(),
                QMouseEvent(
                    QEvent.Type.MouseMove,
                    vp_pos,
                    pos,
                    Qt.NoButton,
                    Qt.NoButton,
                    Qt.NoModifier,
                ),
            )
            next_item = view.itemAt(vp_pos)
            if next_item is not None and parent.lastHoverItem is not next_item:
                parent._onItemEntered(next_item)
            return

        self._leave_timer.stop()


class FloatBall(QWidget):
    __is_dragging: bool = False
    __start_drag_position: QPoint = QPoint()
    __leftScreen = True
    __screen_size = QSize()

    _SNAP_THRESHOLD = 56
    _HIDE_DELAY_MS = 300
    _SNAP_ANIM_MS = 160
    _BAR_WIN_THICK = 18
    _BAR_WIN_LEN = 84

    def __init__(self, screen_size, app: QApplication, version: str = "v0.0.0"):
        super().__init__()
        self.setObjectName("FloatBall")
        self.app = app
        self._version = version
        self._pending_update = None  # 待显示的更新信息（需在 setupUI → showEvent 前初始化）
        self._update_dialog = None

        # 窗口标志和透明背景必须在 show() 之前设置
        self.setWindowFlags(Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        # 设置为纯透明 widget，避免任何 DWM 框架残留
        self.setStyleSheet("#FloatBall { background: transparent; }")

        self.ui = UI_FloatBall()
        self.ui.setupUI(self)
        self._ball_size = self.ui.waterBall.width()
        self.setFixedSize(self.ui.waterBall.size())
        self.__screen_size = screen_size
        self.__leftScreen = False

        self.ui.waterBall.setContextMenuPolicy(Qt.CustomContextMenu)
        self.ui.waterBall.customContextMenuRequested.connect(self.waterBall_menu)
        self.ui.waterBall.setToolTip("Touda WiFi · 正在初始化\n左键拖拽 | 双击刷新状态 | 右键菜单")

        # 初始化配置和核心对象
        cfg_dir = _cfg_dir()
        self.main_cfg = config.CfgParse(os.path.join(cfg_dir, "main.toml"))
        cur_idx = self.main_cfg.get("main", "current_account", 0)
        account_path = os.path.join(cfg_dir, f"account_{cur_idx}.toml")
        if not os.path.exists(account_path):
            logger.warning(f"当前账号配置不存在({account_path})，回退到 account_0.toml")
            account_path = os.path.join(cfg_dir, "account_0.toml")
            if not os.path.exists(account_path):
                open(account_path, "a", encoding="utf-8").close()
            self.main_cfg.write("main", "current_account", 0)
        current_cfg = config.CfgParse(account_path)

        # 应用悬浮球皮肤与吸边配置
        skin_id = str(self.main_cfg.get("ui", "skin", "crystal") or "crystal")
        self.ui.waterBall.set_skin(skin_id)
        self._edge_snap_enabled = _parse_bool(self.main_cfg.get("ui", "edge_snap", True), True)
        self._edge_auto_hide = _parse_bool(self.main_cfg.get("ui", "edge_auto_hide", True), True)
        self._traffic_display_mode = _normalize_traffic_mode(
            self.main_cfg.get("ui", "traffic_display", "always")
        )
        self._fullscreen_hide_mode = normalize_fullscreen_hide_mode(
            self.main_cfg.get("ui", "fullscreen_hide_mode", FULLSCREEN_HIDE_MODE_LIST)
        )
        self._fullscreen_hide_apps = normalize_fullscreen_hide_apps(
            self.main_cfg.get("ui", "fullscreen_hide_apps", [])
        )
        self._manually_hidden: bool = False
        self._fullscreen_hidden: bool = False
        self._fullscreen_hidden_app: Optional[str] = None
        self._fullscreen_temp_reveal_key: Optional[str] = None
        self._menu_fullscreen_target: Optional[FullscreenWindowInfo] = None
        self._act_fullscreen_hide: Optional[Action] = None
        self._last_wifi_tip = "Touda WiFi · 正在初始化\n左键拖拽 | 双击刷新状态 | 右键菜单"
        self._network_mode: str = normalize_network_mode(
            self.main_cfg.get("network", "mode", NETWORK_MODE_AUTO)
        )
        self._on_campus: Optional[bool] = (
            False if self._network_mode == NETWORK_MODE_PROXY_ONLY else None
        )
        self._last_adapters: tuple[str, ...] = ()
        self._last_wifi_state = None
        self._adapter_probe_timer = QTimer(self)
        self._adapter_probe_timer.setSingleShot(True)
        self._adapter_probe_timer.setInterval(1800)
        self._adapter_probe_timer.timeout.connect(self._on_adapter_reprobe_timeout)
        self._adapter_reprobe_inflight: bool = False
        self._adapter_reprobe_pending: bool = False
        self._off_campus_refresh_inflight: bool = False
        self.traffic_monitor: Optional[TrafficMonitor] = None
        self._traffic_ready: bool = False
        self._last_traffic_snapshot: Optional[TrafficSnapshot] = None

        self._traffic_capsule = TrafficCapsule(parent=None)
        self._traffic_capsule.set_skin_id(self.ui.waterBall.get_skin_id())
        self._traffic_capsule.setCursor(
            Qt.PointingHandCursor if _traffic_shows_popover(self._traffic_display_mode) else Qt.ArrowCursor
        )
        self._traffic_capsule.hoveredChanged.connect(self._on_traffic_widget_hover)
        self._traffic_capsule.clicked.connect(self._toggle_traffic_popover)
        self._traffic_capsule.contextMenuRequested.connect(self._open_menu_at_global)

        # 详细流量浮卡改为首次悬停/点击时按需懒创建，减少启动常驻控件与样式内存
        self._traffic_popover: Optional[TrafficPopover] = None
        self._last_wifi_summary: str = ""

        self._popover_show_timer = QTimer(self)
        self._popover_show_timer.setSingleShot(True)
        self._popover_show_timer.setInterval(220)
        self._popover_show_timer.timeout.connect(self._show_traffic_popover)

        self._popover_hide_timer = QTimer(self)
        self._popover_hide_timer.setSingleShot(True)
        self._popover_hide_timer.setInterval(280)
        self._popover_hide_timer.timeout.connect(self._maybe_hide_traffic_popover)

        self._sync_waterball_tooltip()

        # 屏幕吸边与自动隐藏状态
        self._docked_edge: Optional[str] = None
        self._is_tucked: bool = False
        self._drag_moved: bool = False
        self._press_global_pos: QPoint = QPoint()

        self._snap_anim = QPropertyAnimation(self, b"pos", self)
        self._snap_anim.setDuration(self._SNAP_ANIM_MS)
        self._snap_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._snap_anim.finished.connect(self._on_snap_finished)

        self._morph_anim = QPropertyAnimation(self.ui.waterBall, b"dock_morph", self)
        self._morph_anim.setDuration(self._SNAP_ANIM_MS)
        self._morph_anim.setEasingCurve(QEasingCurve.OutCubic)
        self._morph_anim.finished.connect(self._on_morph_finished)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(self._HIDE_DELAY_MS)
        self._hide_timer.timeout.connect(self._tuck_to_edge)

        # 仅在贴边展开态激活的轻量光标离开监测器，兜底 Windows 透明窗偶发漏发 leaveEvent
        self._dock_watch_timer = QTimer(self)
        self._dock_watch_timer.setInterval(150)
        self._dock_watch_timer.timeout.connect(self._check_dock_cursor_leave)

        # 拖拽松手后防抖批量保存坐标，避免回弹动画首帧被磁盘 fsync 卡顿
        self._save_pos_timer = QTimer(self)
        self._save_pos_timer.setSingleShot(True)
        self._save_pos_timer.setInterval(400)
        self._save_pos_timer.timeout.connect(self._flush_save_position)

        # 多显示器热插拔/分辨率变更自愈定时器
        self._screen_fix_timer = QTimer(self)
        self._screen_fix_timer.setSingleShot(True)
        self._screen_fix_timer.setInterval(200)
        self._screen_fix_timer.timeout.connect(self._ensure_on_valid_screen)

        # 全屏自动隐藏检测定时器（仅在规则生效或全屏已隐藏时启用，平时 0% CPU）
        self._fullscreen_timer = QTimer(self)
        self._fullscreen_timer.setTimerType(Qt.CoarseTimer)
        self._fullscreen_timer.setInterval(500)
        self._fullscreen_timer.timeout.connect(self._check_fullscreen_state)
        for sig_name in ("screenAdded", "screenRemoved", "primaryScreenChanged"):
            sig = getattr(self.app, sig_name, None)
            if sig is not None:
                try:
                    sig.connect(self._schedule_screen_check)
                except Exception:
                    pass

        webvpn_name = self.main_cfg.get("webvpn", "name", "")
        webvpn_password = _decode_b64(self.main_cfg.get("webvpn", "password", ""))
        webvpn_key = self.main_cfg.get("webvpn", "key", "")
        webvpn_twfid = self.main_cfg.get("webvpn", "twfid", "")
        name = current_cfg.get("setting", "name", "")
        password = _decode_b64(current_cfg.get("setting", "password", ""))

        self.wifi = touda.wifi(name, password)
        self.webvpn = touda.webvpn(
            webvpn_name, webvpn_password, webvpn_key, webvpn_twfid
        )
        self.webvpn.twfid_update.connect(self._on_twfid_update)
        self._used_twfid = None  # 记录已使用过的 twfid，用于判断是否首次使用

        self.update_timer = Update_timer(self.wifi, parent=self)
        self._cached_menu = None  # 右键菜单缓存（框架构建一次复用，动态区每次打开刷新）
        self._link_menu = None
        self._webvpn_menu = None
        self._account_menu = None
        self._plugin_menu = None
        self._appearance_menu = None
        self._dynamic_spec = None  # 动态菜单区内容指纹（未变化时跳过重建，避免无谓的内存churn）
        self._switch_thread = None  # 账号切换后台线程引用
        self._switch_worker = None  # 账号切换 Worker 引用
        self._update_thread = None  # 检查更新后台线程引用
        self._update_worker = None  # 检查更新 Worker 引用

        x = int(self.main_cfg.get("main", "x", 0) or 0)
        y = int(self.main_cfg.get("main", "y", 0) or 0)

        # 验证坐标在任意可用屏幕范围内，防止副屏移除后窗口显示到不可见区域
        win_rect = QRect(x, y, self.width(), self.height())
        if not any(screen.geometry().intersects(win_rect) for screen in QGuiApplication.screens()):
            primary_geo = QGuiApplication.primaryScreen().availableGeometry()
            x = primary_geo.x() + (primary_geo.width() - self.width()) // 2
            y = primary_geo.y() + (primary_geo.height() - self.height()) // 2
            logger.info(
                "上次关闭位置(%d, %d)不在当前屏幕范围内，已自动居中到主屏(%d, %d)",
                win_rect.x(), win_rect.y(), x, y
            )

        init_pos = QPoint(x, y)
        if self._edge_snap_enabled:
            edge, snapped = self._evaluate_edge_snap(init_pos)
            if edge is not None:
                init_pos = snapped
                self._docked_edge = edge
                self.ui.waterBall.set_dock_state(edge, False)
        self._logical_pos = QPoint(init_pos)
        self.move(init_pos)

        # 所有初始化完成后再显示窗口（确保窗口标志和透明背景已设置）
        self.show()

        if self._docked_edge and self._edge_auto_hide:
            self._hide_timer.start(1200)
        self._sync_fullscreen_monitor_timer()

    # ── 网络工作模式（自动感知 / 仅校外代理 / 仅校园网）与状态联动 ──
    def get_network_mode(self) -> str:
        return normalize_network_mode(getattr(self, "_network_mode", NETWORK_MODE_AUTO))

    def is_in_proxy_mode(self) -> bool:
        mode = self.get_network_mode()
        if mode == NETWORK_MODE_PROXY_ONLY:
            return True
        if mode == NETWORK_MODE_CAMPUS_ONLY:
            return False
        return getattr(self, "_on_campus", None) is False

    def get_network_env(self) -> dict:
        mode = self.get_network_mode()
        in_proxy = self.is_in_proxy_mode()
        if mode == NETWORK_MODE_PROXY_ONLY:
            on_campus = False
        elif mode == NETWORK_MODE_CAMPUS_ONLY:
            on_campus = True
        else:
            on_campus = getattr(self, "_on_campus", None) is not False
        return {
            "mode": mode,
            "on_campus": bool(on_campus),
            "on_campus_known": bool(mode != NETWORK_MODE_AUTO or getattr(self, "_on_campus", None) is not None),
            "in_proxy_mode": bool(in_proxy),
        }

    def get_proxy_effective_status(self) -> Optional[ProxyEffectiveStatus]:
        pm = getattr(self, "pm", None)
        if pm is None or not hasattr(pm, "get_proxy_status"):
            return None
        try:
            return pm.get_proxy_status()
        except Exception:
            return None

    def set_network_mode(self, mode: str, *, persist: bool = True):
        norm = normalize_network_mode(mode)
        prev = self.get_network_mode()
        self._network_mode = norm
        if persist:
            try:
                self.main_cfg.write("network", "mode", norm)
            except Exception:
                logger.exception("保存网络工作模式失败")
        if norm == NETWORK_MODE_PROXY_ONLY:
            self._on_campus = False
        elif norm == NETWORK_MODE_CAMPUS_ONLY:
            self._on_campus = True
        else:
            self._on_campus = None

        self._dynamic_spec = None
        self.refresh_network_display()

        pm = getattr(self, "pm", None)
        if pm is not None and hasattr(pm, "notify_network_env_changed"):
            pm.notify_network_env_changed(self.get_network_env())

        if norm != prev:
            if norm == NETWORK_MODE_PROXY_ONLY:
                self.refresh_off_campus_status(probe_campus=False)
            else:
                timer = getattr(self, "update_timer", None)
                if timer is not None:
                    timer.update(manual=True)

    def set_on_campus_detected(self, on_campus: bool):
        """由探测/轮询结果更新自动模式下的校园网可达状态，并在变化时广播插件。"""
        if self.get_network_mode() != NETWORK_MODE_AUTO:
            return
        flag = bool(on_campus)
        prev = getattr(self, "_on_campus", None)
        self._on_campus = flag
        self.refresh_network_display()
        tray = getattr(self, "tray", None)
        sw = getattr(tray, "_settings_win", None) if tray is not None else None
        pages = getattr(sw, "_page_instances", None) if sw is not None else None
        gi = pages.get("guideInterface") if isinstance(pages, dict) else None
        if gi is not None and callable(getattr(gi, "refresh_network_context", None)):
            try:
                gi.refresh_network_context()
            except RuntimeError:
                pass
        if prev is not flag:
            pm = getattr(self, "pm", None)
            if pm is not None and hasattr(pm, "notify_network_env_changed"):
                pm.notify_network_env_changed(self.get_network_env())

    def _on_adapter_reprobe_timeout(self):
        if self.get_network_mode() != NETWORK_MODE_AUTO:
            return
        if getattr(self, "_adapter_reprobe_inflight", False):
            self._adapter_reprobe_pending = True
            return
        self._adapter_reprobe_inflight = True
        self._adapter_reprobe_pending = False

        def _probe():
            res = probe_campus_network_detail(timeout=2.5)
            if res.on_campus:
                st = self.wifi.getState(
                    quiet=True,
                    prefetched_html=res.userflux_body,
                    prefetched_online=res.online_info,
                )
                if st.state == "未登录" and getattr(self.wifi, "last_state_ok", True):
                    if (
                        self.wifi.login(logout_first=False)
                        and self.wifi._last_valid_state is not None
                    ):
                        st = self.wifi._last_valid_state
                return ("campus", st)
            return ("off_campus", res.definite)

        def _done(res):
            self._adapter_reprobe_inflight = False
            pending = bool(getattr(self, "_adapter_reprobe_pending", False))
            self._adapter_reprobe_pending = False
            if not isinstance(res, Exception) and isinstance(res, tuple):
                kind, _payload = res
                timer = getattr(self, "update_timer", None)
                if timer is not None:
                    timer._consecutive_probe_timeouts = 0
                    timer._off_campus_ticks = 0
                self.set_on_campus_detected(kind == "campus")
            if pending:
                QTimer.singleShot(0, self._on_adapter_reprobe_timeout)

        touda.run_bg(_probe, "网卡变更校园网复检", _done)

    def refresh_network_display(self):
        """根据当前网络模式与代理状态统一刷新悬浮球、胶囊、浮卡与托盘卡片。"""
        try:
            pop = getattr(self, "_traffic_popover", None)
            if pop is not None:
                try:
                    if pop.isVisible():
                        self._sync_popover_proxy_state_from_plugins()
                except RuntimeError:
                    pass
            in_proxy = self.is_in_proxy_mode()
            if not in_proxy:
                if getattr(self, "_last_wifi_state", None) is not None:
                    self.on_state_update(self._last_wifi_state)
                return

            proxy_st = self.get_proxy_effective_status()
            effective = bool(proxy_st is not None and proxy_st.is_effective)
            ball_state = "代理在线" if effective else "校外"
            pct_val = 76.0 if effective else 28.0

            wb = getattr(getattr(self, "ui", None), "waterBall", None)
            if wb is not None:
                wb.set_wifi_state(ball_state, 0.0, 0.0)
                wb.set_progress(pct_val)
            cap = getattr(self, "_traffic_capsule", None)
            if cap is not None and hasattr(cap, "set_wifi_status"):
                cap.set_wifi_status(pct_val, ball_state)

            if effective:
                mode_lbl = proxy_st.mode_label or "校内+学术"
                takeover = proxy_st.takeover_label or "已接管"
                tip = f"Touda WiFi · 校外代理在线 ({mode_lbl} · {takeover})\n左键拖拽 | 双击刷新代理 | 右键菜单"
                summary = f"校外代理 · {mode_lbl} ({takeover}) 已生效（双击刷新）"
            else:
                tip = "Touda WiFi · 校外网络（代理未就绪）\n左键拖拽 | 双击刷新 WebVPN | 右键菜单"
                summary = "校外网络 · 代理未生效（双击刷新）"

            self._last_wifi_tip = tip
            self._last_wifi_summary = summary
            self._sync_waterball_tooltip()
            pop = getattr(self, "_traffic_popover", None)
            if pop is not None:
                pop.set_wifi_summary(summary)
            tray = getattr(self, "tray", None)
            if tray is not None and hasattr(tray, "profile") and hasattr(tray.profile, "onUpdateProxyMode"):
                tray.profile.onUpdateProxyMode(
                    proxy_st, network_mode=self.get_network_mode(), off_campus=True
                )
        except Exception:
            logger.exception("刷新校外代理显示状态失败")

    def refresh_off_campus_status(self, *, probe_campus: bool = False):
        """校外态双击刷新：后台刷新 WebVPN 登录与代理状态，自动模式下顺带轻探测一次校园网。"""
        if getattr(self, "_off_campus_refresh_inflight", False):
            return
        self._off_campus_refresh_inflight = True

        def _task():
            if probe_campus and self.get_network_mode() == NETWORK_MODE_AUTO:
                probe = probe_campus_network_detail(timeout=2.5)
                if probe.on_campus:
                    st = self.wifi.getState(
                        quiet=True,
                        prefetched_html=probe.userflux_body,
                        prefetched_online=probe.online_info,
                    )
                    if st.state == "未登录" and getattr(self.wifi, "last_state_ok", True):
                        if (
                            self.wifi.login(logout_first=False)
                            and self.wifi._last_valid_state is not None
                        ):
                            st = self.wifi._last_valid_state
                    return ("campus", st)
            if self.webvpn.name and self.webvpn.password and self.webvpn.key:
                self.webvpn.autoLogin()
            return ("off_campus", bool(self.webvpn.twfid))

        def _done(res):
            self._off_campus_refresh_inflight = False
            if isinstance(res, Exception):
                return
            if isinstance(res, tuple) and res[0] == "campus":
                timer = getattr(self, "update_timer", None)
                if timer is not None:
                    timer._consecutive_probe_timeouts = 0
                    timer._off_campus_ticks = 0
                self.set_on_campus_detected(True)
            else:
                self.refresh_network_display()

        touda.run_bg(_task, "刷新校外WebVPN状态", _done)

    # ── 皮肤与吸边公共控制接口 ──
    def set_skin(self, skin_id: str, *, persist: bool = True):
        """切换悬浮球皮肤并可选持久化到 main.toml，同时释放非激活皮肤缓存"""
        self.ui.waterBall.set_skin(skin_id)
        actual_skin = self.ui.waterBall.get_skin_id()
        cap = getattr(self, "_traffic_capsule", None)
        if cap is not None and hasattr(cap, "set_skin_id"):
            cap.set_skin_id(actual_skin)
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None and hasattr(pop, "set_skin_id"):
            pop.set_skin_id(actual_skin)
        if cap is not None and cap.isVisible():
            self._sync_traffic_capsule_geometry()
        if persist:
            try:
                self.main_cfg.write("ui", "skin", actual_skin)
            except Exception:
                logger.exception("保存皮肤配置失败")
        try:
            from ui.skins import release_unused_skin_resources

            release_unused_skin_resources((actual_skin,))
        except Exception:
            pass

    def get_skin_id(self) -> str:
        return self.ui.waterBall.get_skin_id()

    def set_color_scheme(self, scheme_id: str, *, persist: bool = True):
        """切换全局主题配色方案并可选持久化到 main.toml"""
        cfg = getattr(self, "main_cfg", None) if persist else None
        apply_app_theme(color_scheme=scheme_id, cfg=cfg, save=persist)

    def get_color_scheme_id(self) -> str:
        return get_current_color_scheme_id()

    def set_theme_mode(self, mode: str, *, persist: bool = True):
        """切换全局明暗模式（auto/light/dark）并可选持久化到 main.toml"""
        cfg = getattr(self, "main_cfg", None) if persist else None
        apply_app_theme(theme_mode=mode, cfg=cfg, save=persist)

    def get_theme_mode(self) -> str:
        return get_current_theme_mode()

    def set_accent_color(
        self,
        accent_mode: str,
        custom_accent: Optional[str] = None,
        *,
        persist: bool = True,
    ):
        """切换全局强调色覆盖模式（scheme/system/custom）与自定义色值，并可选持久化到 main.toml"""
        cfg = getattr(self, "main_cfg", None) if persist else None
        apply_app_theme(
            accent_mode=accent_mode,
            custom_accent=custom_accent,
            cfg=cfg,
            save=persist,
        )

    def get_accent_mode(self) -> str:
        return get_current_accent_mode()

    def get_custom_accent(self) -> str:
        return get_current_custom_accent()

    def _pick_custom_accent_color(self):
        chosen = pick_accent_color(
            get_current_custom_accent(),
            parent=None,
            title="选择自定义强调色",
        )
        if chosen:
            self.set_accent_color("custom", chosen, persist=True)

    def set_edge_snap(self, enabled: bool, *, persist: bool = True):
        """开启/关闭屏幕吸边"""
        self._edge_snap_enabled = bool(enabled)
        if persist:
            try:
                self.main_cfg.write("ui", "edge_snap", self._edge_snap_enabled)
            except Exception:
                logger.exception("保存屏幕吸边配置失败")

        if not self._edge_snap_enabled:
            self._hide_timer.stop()
            self._reveal_from_edge(animate=True)
            self._docked_edge = None
            self._is_tucked = False
            self.ui.waterBall.set_dock_state(None, False)
        else:
            self._snap_current_position(animate=True)

    def is_edge_snap_enabled(self) -> bool:
        return self._edge_snap_enabled

    def set_edge_auto_hide(self, enabled: bool, *, persist: bool = True):
        """开启/关闭贴边自动隐藏"""
        self._edge_auto_hide = bool(enabled)
        if persist:
            try:
                self.main_cfg.write("ui", "edge_auto_hide", self._edge_auto_hide)
            except Exception:
                logger.exception("保存贴边自动隐藏配置失败")

        if not self._edge_auto_hide:
            self._hide_timer.stop()
            self._dock_watch_timer.stop()
            self._reveal_from_edge(animate=True)
        else:
            if not self._docked_edge:
                self._snap_current_position(animate=True)
            elif not self._is_tucked:
                self._sync_dock_watch()
                if not self._is_cursor_inside():
                    self._hide_timer.start(self._HIDE_DELAY_MS)

    def is_edge_auto_hide_enabled(self) -> bool:
        return self._edge_auto_hide

    # ── 全屏自动隐藏控制接口 ──
    def get_fullscreen_hide_mode(self) -> str:
        return normalize_fullscreen_hide_mode(
            getattr(self, "_fullscreen_hide_mode", FULLSCREEN_HIDE_MODE_LIST)
        )

    def get_fullscreen_hide_apps(self) -> list[str]:
        return list(
            normalize_fullscreen_hide_apps(getattr(self, "_fullscreen_hide_apps", ()))
        )

    def is_fullscreen_hidden(self) -> bool:
        return bool(getattr(self, "_fullscreen_hidden", False))

    def _sync_settings_fullscreen_ui(self):
        tray = getattr(self, "tray", None)
        sw = getattr(tray, "_settings_win", None) if tray is not None else None
        pages = getattr(sw, "_page_instances", None) if sw is not None else None
        si = pages.get("skinInterface") if isinstance(pages, dict) else None
        if si is not None and callable(getattr(si, "reload_fullscreen_config", None)):
            try:
                si.reload_fullscreen_config()
            except RuntimeError:
                pass

    def _sync_fullscreen_monitor_timer(self):
        timer = getattr(self, "_fullscreen_timer", None)
        if timer is None:
            return
        manual_hidden = bool(getattr(self, "_manually_hidden", False))
        fs_hidden = bool(getattr(self, "_fullscreen_hidden", False))
        mode = self.get_fullscreen_hide_mode()
        apps = self.get_fullscreen_hide_apps()
        should_run = (not manual_hidden) and (
            fs_hidden
            or mode == FULLSCREEN_HIDE_MODE_ALL
            or (mode == FULLSCREEN_HIDE_MODE_LIST and len(apps) > 0)
        )
        if should_run:
            if not timer.isActive():
                timer.start()
        elif timer.isActive():
            timer.stop()

    def stop_fullscreen_monitor(self):
        timer = getattr(self, "_fullscreen_timer", None)
        if timer is not None:
            try:
                timer.stop()
            except Exception:
                pass

    def set_fullscreen_hide_mode(self, mode: str, *, persist: bool = True):
        norm = normalize_fullscreen_hide_mode(mode)
        self._fullscreen_hide_mode = norm
        self._fullscreen_temp_reveal_key = None
        if persist and getattr(self, "main_cfg", None) is not None:
            try:
                self.main_cfg.write("ui", "fullscreen_hide_mode", norm)
            except Exception:
                logger.exception("保存全屏自动隐藏模式失败")
        self._dynamic_spec = None
        self._sync_settings_fullscreen_ui()
        self._sync_fullscreen_monitor_timer()
        self._check_fullscreen_state()

    def set_fullscreen_hide_apps(self, apps, *, persist: bool = True):
        norm_apps = normalize_fullscreen_hide_apps(apps)
        self._fullscreen_hide_apps = norm_apps
        temp_key = getattr(self, "_fullscreen_temp_reveal_key", None)
        if temp_key and self.get_fullscreen_hide_mode() == FULLSCREEN_HIDE_MODE_LIST:
            if temp_key not in norm_apps:
                self._fullscreen_temp_reveal_key = None
        if persist and getattr(self, "main_cfg", None) is not None:
            try:
                self.main_cfg.write("ui", "fullscreen_hide_apps", norm_apps)
            except Exception:
                logger.exception("保存全屏自动隐藏列表失败")
        self._dynamic_spec = None
        self._sync_settings_fullscreen_ui()
        self._sync_fullscreen_monitor_timer()
        self._check_fullscreen_state()

    def add_fullscreen_hide_app(
        self,
        rule: str,
        *,
        persist: bool = True,
        auto_enable_list_mode: bool = True,
    ) -> bool:
        norm_rule = normalize_fullscreen_rule(rule)
        if not norm_rule:
            return False
        apps = self.get_fullscreen_hide_apps()
        changed_apps = norm_rule not in apps
        if changed_apps:
            apps.append(norm_rule)
            self._fullscreen_hide_apps = apps
        cur_mode = self.get_fullscreen_hide_mode()
        switched_mode = bool(
            auto_enable_list_mode and cur_mode == FULLSCREEN_HIDE_MODE_OFF
        )
        if switched_mode:
            self._fullscreen_hide_mode = FULLSCREEN_HIDE_MODE_LIST
        if persist and getattr(self, "main_cfg", None) is not None:
            try:
                if switched_mode:
                    self.main_cfg.write_many(
                        {
                            "ui": {
                                "fullscreen_hide_mode": FULLSCREEN_HIDE_MODE_LIST,
                                "fullscreen_hide_apps": apps,
                            }
                        }
                    )
                elif changed_apps:
                    self.main_cfg.write("ui", "fullscreen_hide_apps", apps)
            except Exception:
                logger.exception("添加全屏自动隐藏规则失败")
        if changed_apps or switched_mode:
            self._dynamic_spec = None
            self._sync_settings_fullscreen_ui()
        self._sync_fullscreen_monitor_timer()
        self._check_fullscreen_state()
        return changed_apps or switched_mode

    def remove_fullscreen_hide_app(self, rule: str, *, persist: bool = True) -> bool:
        norm_rule = normalize_fullscreen_rule(rule)
        if not norm_rule:
            return False
        apps = self.get_fullscreen_hide_apps()
        new_apps = [item for item in apps if item != norm_rule]
        if len(new_apps) == len(apps):
            return False
        self._fullscreen_hide_apps = new_apps
        if getattr(self, "_fullscreen_temp_reveal_key", None) == norm_rule:
            self._fullscreen_temp_reveal_key = None
        if persist and getattr(self, "main_cfg", None) is not None:
            try:
                self.main_cfg.write("ui", "fullscreen_hide_apps", new_apps)
            except Exception:
                logger.exception("移除全屏自动隐藏规则失败")
        self._dynamic_spec = None
        self._sync_settings_fullscreen_ui()
        self._sync_fullscreen_monitor_timer()
        self._check_fullscreen_state()
        return True

    def _detect_fullscreen_window(self) -> Optional[FullscreenWindowInfo]:
        try:
            if not self.testAttribute(Qt.WA_WState_Created):
                return None
            return detect_fullscreen_window_for_hwnd(int(self.winId()))
        except Exception:
            return None

    def _raise_topmost_no_activate(self):
        if sys.platform != "win32":
            return
        try:
            if not self.testAttribute(Qt.WA_WState_Created):
                return
            hwnd = int(self.winId())
            if not hwnd:
                return
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32")
            user32.SetWindowPos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                wintypes.UINT,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL
            HWND_TOPMOST = -1
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_NOACTIVATE = 0x0010
            user32.SetWindowPos(
                hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )
        except Exception:
            pass

    def _apply_fullscreen_hide(self, info: FullscreenWindowInfo):
        was_hidden = bool(getattr(self, "_fullscreen_hidden", False))
        self._fullscreen_hidden = True
        self._fullscreen_hidden_app = info.rule_key
        if not was_hidden:
            logger.info(f"检测到全屏窗口 {info.display_name}，已自动隐藏悬浮球")
        super().setHidden(True)

    def _restore_from_fullscreen_hide(self):
        prev_app = getattr(self, "_fullscreen_hidden_app", None)
        self._fullscreen_hidden = False
        self._fullscreen_hidden_app = None
        if prev_app:
            logger.info(f"已退出全屏窗口 {prev_app}，自动恢复悬浮球")
        prev_no_act = self.testAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        try:
            super().setHidden(False)
        finally:
            self.setAttribute(Qt.WA_ShowWithoutActivating, prev_no_act)
        self._raise_topmost_no_activate()

    def _check_fullscreen_state(self):
        if getattr(self, "_manually_hidden", False):
            self._sync_fullscreen_monitor_timer()
            return
        if getattr(self, "_FloatBall__is_dragging", False) or self._is_menu_open():
            return
        mode = self.get_fullscreen_hide_mode()
        apps = self.get_fullscreen_hide_apps()
        fs_info = self._detect_fullscreen_window()
        matched = should_hide_for_fullscreen(mode, apps, fs_info)

        temp_key = getattr(self, "_fullscreen_temp_reveal_key", None)
        if temp_key and (
            not matched or fs_info is None or fs_info.rule_key != temp_key
        ):
            self._fullscreen_temp_reveal_key = None
            temp_key = None

        if temp_key and matched and fs_info is not None and fs_info.rule_key == temp_key:
            self._sync_fullscreen_monitor_timer()
            return

        if matched and fs_info is not None:
            if not getattr(self, "_fullscreen_hidden", False):
                self._apply_fullscreen_hide(fs_info)
            elif getattr(self, "_fullscreen_hidden_app", None) != fs_info.rule_key:
                self._fullscreen_hidden_app = fs_info.rule_key
        elif getattr(self, "_fullscreen_hidden", False):
            self._restore_from_fullscreen_hide()

        self._sync_fullscreen_monitor_timer()

    def setHidden(self, hidden: bool):
        if hidden:
            self._manually_hidden = True
            self._fullscreen_hidden = False
            self._fullscreen_hidden_app = None
            self._fullscreen_temp_reveal_key = None
            timer = getattr(self, "_fullscreen_timer", None)
            if timer is not None:
                timer.stop()
            super().setHidden(True)
            return

        self._manually_hidden = False
        if getattr(self, "_fullscreen_hidden", False):
            fs_key = getattr(self, "_fullscreen_hidden_app", None)
            if not fs_key:
                cur_fs = self._detect_fullscreen_window()
                fs_key = cur_fs.rule_key if cur_fs is not None else None
            self._fullscreen_temp_reveal_key = fs_key
            self._fullscreen_hidden = False
            self._fullscreen_hidden_app = None
        else:
            cur_fs = self._detect_fullscreen_window()
            if should_hide_for_fullscreen(
                self.get_fullscreen_hide_mode(),
                self.get_fullscreen_hide_apps(),
                cur_fs,
            ):
                self._fullscreen_temp_reveal_key = cur_fs.rule_key
        super().setHidden(False)
        self._sync_fullscreen_monitor_timer()

    # ── 实时流量监控与浮窗联动 ──
    def _sync_capsule_proxy_layout(self, pm=None):
        """根据当前已启用插件同步预设胶囊单/双行高度，避免启动或切换插件时尺寸跳变。"""
        cap = getattr(self, "_traffic_capsule", None)
        if cap is None or not hasattr(cap, "set_has_proxy"):
            return
        mgr = pm if pm is not None else getattr(self, "pm", None)
        has_proxy = False
        if mgr is not None:
            getter = getattr(mgr, "get_traffic_providers", None)
            if callable(getter):
                try:
                    has_proxy = bool(getter())
                except Exception:
                    has_proxy = False
        resized = cap.set_has_proxy(has_proxy)
        if resized and cap.isVisible():
            self._sync_traffic_capsule_geometry()

    def _sync_popover_proxy_controls(self, pm=None):
        """根据当前已启用插件是否支持 control_proxy 同步浮卡代理快捷控件显隐。"""
        pop = getattr(self, "_traffic_popover", None)
        if pop is None or not hasattr(pop, "set_proxy_controllable"):
            return
        mgr = pm if pm is not None else getattr(self, "pm", None)
        controllable = False
        if mgr is not None:
            checker = getattr(mgr, "has_proxy_controller", None)
            if callable(checker):
                try:
                    controllable = bool(checker())
                except Exception:
                    controllable = False
        pop.set_proxy_controllable(controllable)

    def refresh_popover_shortcuts(self, pm=None):
        """从已启用插件聚合悬浮卡片底部快捷入口并同步至 TrafficPopover。"""
        pop = getattr(self, "_traffic_popover", None)
        if pop is None or not hasattr(pop, "set_shortcuts"):
            return
        mgr = pm if pm is not None else getattr(self, "pm", None)
        items = []
        if mgr is not None:
            getter = getattr(mgr, "get_popover_shortcuts", None)
            if callable(getter):
                try:
                    items = list(getter() or [])
                except Exception:
                    items = []
        pop.set_shortcuts(items)
        if pop.isVisible():
            self._position_traffic_popover()

    def _on_popover_shortcut_triggered(self, callback):
        """点击浮卡快捷入口：立即收起浮卡并异步派发回调，避免阻塞事件栈或被浮卡遮挡。"""
        self._hide_traffic_popover()
        if callable(callback):
            QTimer.singleShot(0, callback)

    def attach_plugin_manager(self, pm):
        """绑定插件管理器并启动后台实时流量采集。"""
        self._sync_capsule_proxy_layout(pm)
        self._sync_popover_proxy_controls(pm)
        self.refresh_popover_shortcuts(pm)
        self._traffic_ready = True
        if self.traffic_monitor is None:
            self.traffic_monitor = TrafficMonitor(pm, interval_sec=1.0, parent=self)
            self.traffic_monitor.traffic_updated.connect(
                self.on_traffic_update, Qt.QueuedConnection
            )
            self.traffic_monitor.set_enabled(self._traffic_display_mode != "off")
            self.traffic_monitor.start()
        else:
            self.traffic_monitor.set_plugin_manager(pm)
        self._sync_traffic_capsule_visibility()
        self.refresh_network_display()
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(tray, "set_traffic_enabled"):
            tray.set_traffic_enabled(self._traffic_display_mode != "off")

    def stop_traffic_monitor(self):
        """退出时停止流量采集线程并关闭胶囊与详细浮卡。"""
        for attr in ("_popover_show_timer", "_popover_hide_timer"):
            t = getattr(self, attr, None)
            if t is not None:
                try:
                    t.stop()
                except Exception:
                    pass
        mon = getattr(self, "traffic_monitor", None)
        if mon is not None:
            try:
                mon.stop()
            except Exception:
                pass
        for attr in ("_traffic_popover", "_traffic_capsule"):
            w = getattr(self, attr, None)
            if w is not None:
                try:
                    w.hide()
                    w.close()
                except Exception:
                    pass

    def on_plugins_changed(self):
        """插件启用/禁用后立刻刷新流量监控快照，实时显隐代理流量区。"""
        self._sync_capsule_proxy_layout()
        self._sync_popover_proxy_controls()
        self.refresh_popover_shortcuts()
        self.refresh_network_display()
        mon = getattr(self, "traffic_monitor", None)
        if mon is not None:
            mon.refresh_now()

    def get_traffic_display_mode(self) -> str:
        return getattr(self, "_traffic_display_mode", "always")

    def set_traffic_display_mode(self, mode: str, *, persist: bool = True):
        """切换实时流量显示模式：always / capsule / hover / off。"""
        norm = _normalize_traffic_mode(mode)
        self._traffic_display_mode = norm
        if persist:
            try:
                self.main_cfg.write("ui", "traffic_display", norm)
            except Exception:
                logger.exception("保存实时流量显示模式失败")
        mon = getattr(self, "traffic_monitor", None)
        if mon is not None:
            mon.set_enabled(norm != "off")
            if norm != "off":
                mon.refresh_now()
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(tray, "set_traffic_enabled"):
            tray.set_traffic_enabled(norm != "off")
        if not _traffic_shows_popover(norm):
            self._hide_traffic_popover()
            if norm == "off" and isinstance(getattr(self, "_traffic_popover", None), TrafficPopover):
                pop = self._traffic_popover
                self._traffic_popover = None
                try:
                    pop.close()
                    pop.deleteLater()
                except Exception:
                    pass
                self._last_traffic_snapshot = None
        cap = getattr(self, "_traffic_capsule", None)
        if cap is not None:
            cap.setCursor(Qt.PointingHandCursor if _traffic_shows_popover(norm) else Qt.ArrowCursor)
        self._sync_waterball_tooltip()
        self._sync_traffic_capsule_visibility()
        self._sync_traffic_capsule_geometry()

    def _sync_waterball_tooltip(self):
        wb = getattr(getattr(self, "ui", None), "waterBall", None)
        if wb is None:
            return
        if not _traffic_shows_popover(self.get_traffic_display_mode()):
            wb.setToolTip(getattr(self, "_last_wifi_tip", ""))
        else:
            wb.setToolTip("")

    @Slot(object)
    def on_traffic_update(self, snapshot: TrafficSnapshot):
        """主线程槽：分发实时流量快照至胶囊、详细浮卡与托盘卡片。"""
        self._last_traffic_snapshot = snapshot
        adapters = tuple(getattr(snapshot, "active_adapters", ()) or ())
        if adapters and adapters != self._last_adapters:
            had_prev = bool(self._last_adapters)
            self._last_adapters = adapters
            if had_prev and self.get_network_mode() == NETWORK_MODE_AUTO:
                self._adapter_probe_timer.start()
        cap = getattr(self, "_traffic_capsule", None)
        if cap is not None:
            resized = cap.update_snapshot(snapshot)
            if resized and cap.isVisible():
                self._sync_traffic_capsule_geometry()
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None and pop.isVisible():
            if pop.update_snapshot(snapshot):
                self._position_traffic_popover()
        tray = getattr(self, "tray", None)
        if tray is not None and hasattr(tray, "on_traffic_update"):
            tray.on_traffic_update(snapshot)

    def _on_traffic_reset_requested(self):
        mon = getattr(self, "traffic_monitor", None)
        if mon is not None:
            mon.reset_session()

    def _sync_popover_proxy_state_from_plugins(self):
        """从插件非阻塞缓存读取最新代理控制态并立即同步至 TrafficPopover。"""
        pop = getattr(self, "_traffic_popover", None)
        if pop is None or not callable(getattr(pop, "apply_proxy_control_state", None)):
            return
        pm = getattr(self, "pm", None)
        getter = getattr(pm, "get_proxy_panel_state", None) if pm is not None else None
        if not callable(getter):
            return
        try:
            state = getter()
        except Exception:
            state = None
        if isinstance(state, dict):
            try:
                pop.apply_proxy_control_state(state)
            except RuntimeError:
                pass

    def _dispatch_popover_proxy_action(
        self, action: str, value, busy_text: str, *, timeout_ms: int = 20000
    ):
        pm = getattr(self, "pm", None)
        pop = getattr(self, "_traffic_popover", None)
        if pm is None or not callable(getattr(pm, "control_proxy", None)):
            return

        done_called = [False]

        def _on_done(ok: bool, msg: str):
            done_called[0] = True
            self._on_popover_proxy_action_done(ok, msg)

        accepted = pm.control_proxy(action, value=value, on_done=_on_done)
        if pop is not None:
            try:
                if accepted and not done_called[0]:
                    try:
                        pop.begin_proxy_action(busy_text, timeout_ms=timeout_ms)
                    except TypeError:
                        pop.begin_proxy_action(busy_text)
                elif not accepted:
                    pop.finish_proxy_action(True, "")
            except RuntimeError:
                pass

    def _on_popover_proxy_mode_requested(self, mode: str):
        self._dispatch_popover_proxy_action("set_mode", mode, "切换中…")

    def _on_popover_proxy_switch_requested(self, kind: str, enabled: bool):
        mapping = {
            "local": ("set_proxy_enabled", "切换中…", 20000),
            "system_proxy": ("set_system_proxy", "切换中…", 20000),
            "direct_passthrough": ("set_direct_passthrough", "切换中…", 20000),
        }
        if str(kind or "") == "tun":
            if enabled:
                daemon_admin = False
                pm = getattr(self, "pm", None)
                get_obj = getattr(pm, "get_plugin_object", None) if pm is not None else None
                if callable(get_obj):
                    try:
                        plg_obj = get_obj("WebVPN代理")
                        chk = getattr(plg_obj, "is_daemon_admin", None)
                        if callable(chk):
                            daemon_admin = bool(chk())
                    except Exception:
                        daemon_admin = False
                busy_text = "开启中…" if daemon_admin else "提权中…"
                timeout_ms = 20000 if daemon_admin else 35000
                self._dispatch_popover_proxy_action(
                    "set_tun_enabled", True, busy_text, timeout_ms=timeout_ms
                )
            else:
                self._dispatch_popover_proxy_action(
                    "set_tun_enabled", False, "关闭中…", timeout_ms=20000
                )
            return
        entry = mapping.get(str(kind or ""))
        if entry is None:
            return
        action, busy_text, timeout_ms = entry
        self._dispatch_popover_proxy_action(
            action, bool(enabled), busy_text, timeout_ms=timeout_ms
        )

    def _on_popover_proxy_daemon_requested(self, start: bool):
        if start:
            self._dispatch_popover_proxy_action("start_daemon", True, "启动中…")
        else:
            self._dispatch_popover_proxy_action("stop_daemon", False, "停止中…")

    def _on_popover_proxy_action_done(self, ok: bool, msg: str):
        self._sync_popover_proxy_state_from_plugins()
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None:
            try:
                pop.finish_proxy_action(ok, msg)
            except RuntimeError:
                pass
        mon = getattr(self, "traffic_monitor", None)
        if mon is not None:
            mon.refresh_now()
        if hasattr(self, "refresh_network_display"):
            self.refresh_network_display()

    def _on_traffic_widget_hover(self, hovered: bool):
        if hovered:
            self._hide_timer.stop()
            t_hide = getattr(self, "_popover_hide_timer", None)
            if t_hide is not None:
                t_hide.stop()
            if (
                _traffic_shows_popover(self.get_traffic_display_mode())
                and not self.__is_dragging
                and not self._is_menu_open()
                and not self._is_tucked
            ):
                pop = getattr(self, "_traffic_popover", None)
                t_show = getattr(self, "_popover_show_timer", None)
                if (pop is None or not pop.isVisible()) and t_show is not None:
                    t_show.start()
        else:
            t_show = getattr(self, "_popover_show_timer", None)
            if t_show is not None:
                t_show.stop()
            t_hide = getattr(self, "_popover_hide_timer", None)
            if t_hide is not None:
                t_hide.start()

    def _compute_capsule_pos(self, ball_pos: QPoint, capsule_size: QSize, screen_geo: QRect) -> QPoint:
        """按视觉边缘计算网速胶囊坐标（紧贴球体下沿 1px，贴底时自动翻转至球体上方）。"""
        bsize = self._ball_size
        margin = self._visual_margin()
        cap = getattr(self, "_traffic_capsule", None)
        pad = cap.shadow_pad() if (cap is not None and hasattr(cap, "shadow_pad")) else 6

        cx = ball_pos.x() + bsize // 2
        x = cx - capsule_size.width() // 2
        min_x = screen_geo.left() + 2 - pad
        max_x = screen_geo.right() - capsule_size.width() + pad - 1
        x = max(min_x, min(x, max_x))

        # 视觉上沿 = y + pad，紧贴球体视觉下沿 + 1px（奶蛙精灵图下沿较深，收窄留白避免遮挡脚底与悬停余量胶囊）
        wb = getattr(getattr(self, "ui", None), "waterBall", None)
        skin_id = wb.get_skin_id() if (wb is not None and hasattr(wb, "get_skin_id")) else "crystal"
        top_inset = 3 if skin_id == "naiwa" else margin
        bottom_inset = 2 if skin_id == "naiwa" else margin

        y_below = ball_pos.y() + bsize - bottom_inset + 1 - pad
        # 翻转至上方时：视觉下沿 = y + h - pad，紧贴球体视觉上沿 - 1px
        y_above = ball_pos.y() + top_inset - capsule_size.height() + pad - 1
        vis_bottom_limit = screen_geo.bottom() - 2
        vis_top_limit = screen_geo.top() + 2

        if y_below + capsule_size.height() - pad <= vis_bottom_limit:
            y = y_below
        elif y_above + pad >= vis_top_limit:
            y = y_above
        else:
            y = max(vis_top_limit - pad, min(y_below, vis_bottom_limit - capsule_size.height() + pad))
        return QPoint(x, y)

    def _compute_popover_pos(self, ball_pos: QPoint, popover_size: QSize, screen_geo: QRect) -> QPoint:
        """计算详细流量浮卡位置（根据球体在当前屏幕左右半区自动选择弹出侧并四边钳制）。"""
        bsize = self._ball_size
        margin = self._visual_margin()
        gap = 8
        ball_cx = ball_pos.x() + bsize // 2
        screen_cx = screen_geo.left() + screen_geo.width() // 2
        if ball_cx <= screen_cx:
            x = ball_pos.x() + bsize - margin + gap
            if x + popover_size.width() > screen_geo.right() - 4:
                x = ball_pos.x() + margin - popover_size.width() - gap
        else:
            x = ball_pos.x() + margin - popover_size.width() - gap
            if x < screen_geo.left() + 4:
                x = ball_pos.x() + bsize - margin + gap
        x = max(screen_geo.left() + 4, min(x, screen_geo.right() - popover_size.width() - 3))

        y = ball_pos.y() + (bsize - popover_size.height()) // 2
        y = max(screen_geo.top() + 4, min(y, screen_geo.bottom() - popover_size.height() - 3))
        return QPoint(x, y)

    def _sync_traffic_capsule_geometry(self):
        cap = getattr(self, "_traffic_capsule", None)
        if cap is None:
            return
        scr = self._screen_for_pos(self.pos())
        if scr is None:
            return
        size = cap.expected_size() if hasattr(cap, "expected_size") else cap.size()
        target = self._compute_capsule_pos(self.pos(), size, scr.availableGeometry())
        if hasattr(cap, "sync_geometry"):
            cap.sync_geometry(target, scr)
        else:
            if cap.pos() != target:
                cap.move(target)

    def _sync_traffic_capsule_visibility(self):
        cap = getattr(self, "_traffic_capsule", None)
        if cap is None:
            return
        should_show = (
            getattr(self, "_traffic_ready", True)
            and _traffic_shows_capsule(self.get_traffic_display_mode())
            and self.isVisible()
            and not self._is_tucked
            and self.ui.waterBall.get_dock_morph() < 0.05
        )
        if should_show:
            self._sync_traffic_capsule_geometry()
            if not cap.isVisible():
                cap.show()
                self._sync_traffic_capsule_geometry()
        elif cap.isVisible():
            cap.hide()

    def _position_traffic_popover(self):
        pop = getattr(self, "_traffic_popover", None)
        if pop is None:
            return
        scr = self._screen_for_pos(self.pos())
        if scr is None:
            return
        wh = pop.windowHandle()
        if not pop.isVisible() and wh is not None and wh.screen() is not scr:
            try:
                wh.setScreen(scr)
            except Exception:
                pass
        pop.adjustSize()
        target = self._compute_popover_pos(self.pos(), pop.size(), scr.availableGeometry())
        if pop.pos() != target:
            pop.move(target)

    def _ensure_traffic_popover(self) -> Optional[TrafficPopover]:
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None:
            return pop
        if not _traffic_shows_popover(self.get_traffic_display_mode()):
            return None
        pop = TrafficPopover(parent=None)
        wb = getattr(getattr(self, "ui", None), "waterBall", None)
        if wb is not None and hasattr(wb, "get_skin_id"):
            pop.set_skin_id(wb.get_skin_id())
        pop.hoveredChanged.connect(self._on_traffic_widget_hover)
        pop.resetRequested.connect(self._on_traffic_reset_requested)
        pop.proxyModeRequested.connect(self._on_popover_proxy_mode_requested, Qt.QueuedConnection)
        pop.proxySwitchRequested.connect(self._on_popover_proxy_switch_requested, Qt.QueuedConnection)
        pop.proxyDaemonRequested.connect(self._on_popover_proxy_daemon_requested, Qt.QueuedConnection)
        pop.shortcutTriggered.connect(self._on_popover_shortcut_triggered)
        self._traffic_popover = pop
        self._sync_popover_proxy_controls()
        summary = getattr(self, "_last_wifi_summary", "")
        if summary:
            pop.set_wifi_summary(summary)
        return pop

    def _show_traffic_popover(self):
        if (
            not _traffic_shows_popover(self.get_traffic_display_mode())
            or not self.isVisible()
            or self._is_tucked
            or self.__is_dragging
            or self._is_menu_open()
        ):
            return
        pop = self._ensure_traffic_popover()
        if pop is None:
            return
        snap = getattr(self, "_last_traffic_snapshot", None)
        if snap is not None:
            pop.update_snapshot(snap)
        else:
            mon = getattr(self, "traffic_monitor", None)
            if mon is not None and callable(getattr(mon, "refresh_now", None)):
                mon.refresh_now()
        self._sync_popover_proxy_state_from_plugins()
        self.refresh_popover_shortcuts()
        self._position_traffic_popover()
        if not pop.isVisible():
            pop.show()
        pop.raise_()

    def _hide_traffic_popover(self):
        for attr in ("_popover_show_timer", "_popover_hide_timer"):
            t = getattr(self, attr, None)
            if t is not None:
                t.stop()
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None and pop.isVisible():
            pop.hide()

    def _maybe_hide_traffic_popover(self):
        if self._is_cursor_inside():
            return
        self._hide_traffic_popover()
        self._on_menu_closed()

    def _toggle_traffic_popover(self):
        if not _traffic_shows_popover(self.get_traffic_display_mode()):
            return
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None and pop.isVisible():
            self._hide_traffic_popover()
        else:
            self._show_traffic_popover()

    def _open_menu_at_global(self, global_pos: QPoint):
        self.waterBall_menu(self.mapFromGlobal(global_pos))

    def get_save_position(self) -> tuple[int, int]:
        """返回用于持久化保存的坐标（若当前贴边隐藏，则返回展开后的逻辑坐标）"""
        if self._docked_edge is not None and self._is_tucked:
            return self._logical_pos.x(), self._logical_pos.y()
        return self.geometry().x(), self.geometry().y()

    def _save_position_now(self):
        timer = getattr(self, "_save_pos_timer", None)
        if timer is not None:
            timer.start()
        else:
            self._flush_save_position()

    def _flush_save_position(self):
        try:
            x, y = self.get_save_position()
            self.main_cfg.write_many(
                {"main": {"x": int(x), "y": int(y)}},
                reload_first=False,
                fsync=False,
            )
        except Exception:
            logger.exception("保存悬浮球位置失败")

    def reveal_and_raise(self):
        """从托盘或重复启动唤醒悬浮球：取消隐藏、展开贴边状态并置顶显示"""
        if self.isHidden():
            self.setHidden(False)
        else:
            self._manually_hidden = False
            self._sync_fullscreen_monitor_timer()
        if self.isMinimized():
            self.showNormal()
        self._reveal_from_edge(animate=True)
        if hasattr(self, "_ensure_on_valid_screen"):
            self._ensure_on_valid_screen()
        self.raise_()
        if hasattr(self, "_sync_traffic_capsule_visibility"):
            self._sync_traffic_capsule_visibility()
        if (
            getattr(self, "_edge_snap_enabled", False)
            and getattr(self, "_edge_auto_hide", False)
            and getattr(self, "_docked_edge", None)
            and not getattr(self, "_is_tucked", False)
            and hasattr(self, "_is_cursor_inside")
            and not self._is_cursor_inside()
        ):
            timer = getattr(self, "_hide_timer", None)
            if timer is not None:
                timer.start(1500)

    def _schedule_screen_check(self, *_):
        timer = getattr(self, "_screen_fix_timer", None)
        if timer is not None:
            timer.start()

    def _ensure_on_valid_screen(self):
        """多屏拔出或分辨率变化后，确保悬浮球坐标仍处于可见屏幕范围内"""
        try:
            screens = QGuiApplication.screens()
            if not screens:
                return
            pos = self._logical_pos if self._docked_edge is not None else self.pos()
            win_rect = QRect(pos.x(), pos.y(), self._ball_size, self._ball_size)
            if any(s.availableGeometry().intersects(win_rect) for s in screens):
                if self._edge_snap_enabled and self._docked_edge is not None and not self._is_tucked:
                    self._snap_current_position(animate=False)
                return
            primary = QGuiApplication.primaryScreen() or screens[0]
            pg = primary.availableGeometry()
            nx = pg.x() + (pg.width() - self._ball_size) // 2
            ny = pg.y() + (pg.height() - self._ball_size) // 2
            self._hide_timer.stop()
            self._morph_anim.stop()
            self._is_tucked = False
            self._docked_edge = None
            self.ui.waterBall.set_dock_morph(0.0)
            self.ui.waterBall.set_dock_state(None, False)
            self._logical_pos = QPoint(nx, ny)
            self._set_expanded_geometry(self._logical_pos)
            if self._edge_snap_enabled:
                self._snap_current_position(animate=False)
            self._save_position_now()
            logger.info(f"检测到屏幕布局变化，悬浮球已自动归位至主屏 ({nx}, {ny})")
        except Exception:
            logger.exception("检查悬浮球屏幕位置异常")

    # ── 屏幕吸边与贴边隐藏计算 ──
    def _visual_margin(self) -> int:
        return int(round(self.ui.waterBall.visual_margin()))

    def _set_expanded_geometry(self, pos: QPoint):
        size = QSize(self._ball_size, self._ball_size)
        if self.ui.waterBall.size() != size:
            self.ui.waterBall.setFixedSize(size)
        if self.size() != size:
            self.setFixedSize(size)
        if self.pos() != pos:
            self.move(pos)

    def _compute_tucked_geometry(self, edge: str, base_pos: QPoint) -> QRect:
        """计算贴边收缩后的垂直/水平条状窗口精确几何位置"""
        margin = self._visual_margin()
        bsize = self._ball_size
        offset = (bsize - self._BAR_WIN_LEN) // 2
        if edge == "left":
            return QRect(base_pos.x() + margin, base_pos.y() + offset, self._BAR_WIN_THICK, self._BAR_WIN_LEN)
        if edge == "right":
            return QRect(base_pos.x() + bsize - margin - self._BAR_WIN_THICK, base_pos.y() + offset, self._BAR_WIN_THICK, self._BAR_WIN_LEN)
        if edge == "top":
            return QRect(base_pos.x() + offset, base_pos.y() + margin, self._BAR_WIN_LEN, self._BAR_WIN_THICK)
        if edge == "bottom":
            return QRect(base_pos.x() + offset, base_pos.y() + bsize - margin - self._BAR_WIN_THICK, self._BAR_WIN_LEN, self._BAR_WIN_THICK)
        return QRect(base_pos.x(), base_pos.y(), bsize, bsize)

    def _screen_for_pos(self, pos: QPoint, cursor_pt: Optional[QPoint] = None):
        bsize = self._ball_size
        center = QPoint(pos.x() + bsize // 2, pos.y() + bsize // 2)
        return (
            QGuiApplication.screenAt(center)
            or (QGuiApplication.screenAt(cursor_pt) if cursor_pt is not None else None)
            or QGuiApplication.primaryScreen()
        )

    def _is_outer_edge(self, scr, edge: str, pos: QPoint) -> bool:
        """判断指定方向是否为外边界（两侧无相邻显示器时才吸附/变为条状）"""
        sg = scr.geometry()
        bsize = self._ball_size
        cx, cy = pos.x() + bsize // 2, pos.y() + bsize // 2
        if edge == "left":
            return QGuiApplication.screenAt(QPoint(sg.left() - 12, cy)) is None
        if edge == "right":
            return QGuiApplication.screenAt(QPoint(sg.right() + 12, cy)) is None
        if edge == "top":
            return QGuiApplication.screenAt(QPoint(cx, sg.top() - 12)) is None
        if edge == "bottom":
            return QGuiApplication.screenAt(QPoint(cx, sg.bottom() + 12)) is None
        return False

    def _clamp_to_screens(self, pos: QPoint, cursor_pt: Optional[QPoint] = None) -> QPoint:
        """多屏边界钳制：允许跨屏顺滑移动，仅在超出所有显示器外边界时吸附"""
        w = h = self._ball_size
        margin = self._visual_margin()
        cx, cy = pos.x() + w // 2, pos.y() + h // 2
        scr = self._screen_for_pos(pos, cursor_pt)
        if scr is None:
            return pos
        sg = scr.geometry()
        x, y = pos.x(), pos.y()
        if QGuiApplication.screenAt(QPoint(x + margin, cy)) is None and x + margin < sg.left():
            x = sg.left() - margin
        if QGuiApplication.screenAt(QPoint(x + w - margin - 1, cy)) is None and x + w - margin - 1 > sg.right():
            x = sg.right() - w + margin + 1
        if QGuiApplication.screenAt(QPoint(cx, y + margin)) is None and y + margin < sg.top():
            y = sg.top() - margin
        if QGuiApplication.screenAt(QPoint(cx, y + h - margin - 1)) is None and y + h - margin - 1 > sg.bottom():
            y = sg.bottom() - h + margin + 1
        return QPoint(x, y)

    def _evaluate_edge_snap(self, pos: QPoint) -> tuple[Optional[str], QPoint]:
        """检测 pos 是否靠近屏幕外边缘，返回 (edge_or_None, target_pos)"""
        scr = self._screen_for_pos(pos)
        if scr is None:
            return None, pos

        ag = scr.availableGeometry()
        w = h = self._ball_size
        margin = self._visual_margin()

        min_x = ag.left() - margin
        max_x = max(min_x, ag.right() + 1 - w + margin)
        min_y = ag.top() - margin
        max_y = max(min_y, ag.bottom() + 1 - h + margin)

        clamped_x = max(min_x, min(pos.x(), max_x))
        clamped_y = max(min_y, min(pos.y(), max_y))

        vis_left = pos.x() + margin
        vis_right = pos.x() + w - margin - 1
        vis_top = pos.y() + margin
        vis_bottom = pos.y() + h - margin - 1

        candidates: list[tuple[int, str, QPoint]] = []
        if self._is_outer_edge(scr, "left", pos) and vis_left <= ag.left() + self._SNAP_THRESHOLD:
            candidates.append((abs(vis_left - ag.left()), "left", QPoint(min_x, clamped_y)))
        if self._is_outer_edge(scr, "right", pos) and vis_right >= ag.right() - self._SNAP_THRESHOLD:
            candidates.append((abs(ag.right() - vis_right), "right", QPoint(max_x, clamped_y)))
        if self._is_outer_edge(scr, "top", pos) and vis_top <= ag.top() + self._SNAP_THRESHOLD:
            candidates.append((abs(vis_top - ag.top()), "top", QPoint(clamped_x, min_y)))
        if self._is_outer_edge(scr, "bottom", pos) and vis_bottom >= ag.bottom() - self._SNAP_THRESHOLD:
            candidates.append((abs(ag.bottom() - vis_bottom), "bottom", QPoint(clamped_x, max_y)))

        if not candidates:
            safe_pos = QPoint(pos.x(), min(pos.y(), max_y)) if self._is_outer_edge(scr, "bottom", pos) else pos
            return None, safe_pos

        _, best_edge, target = min(candidates, key=lambda item: item[0])
        return best_edge, target

    def _animate_to(self, target: QPoint):
        if self.pos() == target:
            return
        self._snap_anim.stop()
        self._snap_anim.setStartValue(self.pos())
        self._snap_anim.setEndValue(target)
        self._snap_anim.start()

    def _is_menu_open(self) -> bool:
        cached = getattr(self, "_cached_menu", None)
        if cached is not None:
            try:
                if cached.isVisible():
                    return True
            except RuntimeError:
                pass
        return (
            QApplication.activePopupWidget() is not None
            or QApplication.activeModalWidget() is not None
        )

    def _on_menu_closed(self):
        self._sync_dock_watch()
        if (
            self._edge_snap_enabled
            and self._edge_auto_hide
            and self._docked_edge
            and not self._is_tucked
            and not self._is_cursor_inside()
        ):
            self._hide_timer.start(self._HIDE_DELAY_MS)

    def _sync_dock_watch(self):
        if (
            self._edge_snap_enabled
            and self._edge_auto_hide
            and self._docked_edge
            and not self._is_tucked
            and self.isVisible()
        ):
            if not self._dock_watch_timer.isActive():
                self._dock_watch_timer.start()
        elif self._dock_watch_timer.isActive():
            self._dock_watch_timer.stop()

    def _check_dock_cursor_leave(self):
        if (
            not self._edge_snap_enabled
            or not self._edge_auto_hide
            or not self._docked_edge
            or self._is_tucked
            or self.__is_dragging
            or self._is_menu_open()
            or not self.isVisible()
        ):
            if self._is_tucked or not self._docked_edge or not self.isVisible():
                self._dock_watch_timer.stop()
            return
        if self._is_cursor_inside():
            if self._hide_timer.isActive():
                self._hide_timer.stop()
        elif not self._hide_timer.isActive() and self._snap_anim.state() != QPropertyAnimation.Running:
            self._hide_timer.start(self._HIDE_DELAY_MS)

    def _on_snap_finished(self):
        self._sync_dock_watch()
        if (
            self._edge_snap_enabled
            and self._edge_auto_hide
            and self._docked_edge
            and not self._is_tucked
            and not self.__is_dragging
            and not self._is_menu_open()
            and not self._is_cursor_inside()
        ):
            self._hide_timer.start(self._HIDE_DELAY_MS)

    def _snap_current_position(self, animate: bool = True):
        if not self._edge_snap_enabled:
            self._docked_edge = None
            self._is_tucked = False
            self._dock_watch_timer.stop()
            self.ui.waterBall.set_dock_state(None, False)
            return

        edge, target = self._evaluate_edge_snap(self.pos())
        self._docked_edge = edge
        self._is_tucked = False
        self._logical_pos = QPoint(target)
        self.ui.waterBall.set_dock_state(edge, False)
        if edge is not None:
            logger.info(f"悬浮球吸附边缘: edge={edge}, pos=({target.x()}, {target.y()})")
        if animate and self.pos() != target:
            self._animate_to(target)
        else:
            if self.pos() != target:
                self.move(target)
            self._on_snap_finished()

    def _is_cursor_inside(self) -> bool:
        pt = QCursor.pos()
        if self.frameGeometry().adjusted(-4, -4, 4, 4).contains(pt):
            return True
        cap = getattr(self, "_traffic_capsule", None)
        if cap is not None and cap.isVisible():
            if cap.frameGeometry().adjusted(-4, -6, 4, 4).contains(pt):
                return True
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None and pop.isVisible():
            if pop.frameGeometry().adjusted(-8, -6, 8, 6).contains(pt):
                return True
        return False

    def _tuck_to_edge(self):
        if (
            self._is_tucked
            or not self._edge_snap_enabled
            or not self._edge_auto_hide
            or not self._docked_edge
            or self.__is_dragging
            or self._is_menu_open()
            or not self.isVisible()
            or self._is_cursor_inside()
        ):
            return
        self._hide_timer.stop()
        self._dock_watch_timer.stop()
        self._snap_anim.stop()
        self._hide_traffic_popover()
        cap = getattr(self, "_traffic_capsule", None)
        if cap is not None and cap.isVisible():
            cap.hide()
        self._set_expanded_geometry(self._logical_pos)
        self._is_tucked = True
        self.ui.waterBall.set_dock_state(self._docked_edge, True)
        self._morph_anim.stop()
        self._morph_anim.setStartValue(self.ui.waterBall.get_dock_morph())
        self._morph_anim.setEndValue(1.0)
        self._morph_anim.start()

    def _on_morph_finished(self):
        if (
            self._is_tucked
            and self.ui.waterBall.get_dock_morph() >= 0.99
            and self._docked_edge
            and not self.__is_dragging
        ):
            compact = self._compute_tucked_geometry(self._docked_edge, self._logical_pos)
            self.ui.waterBall.setFixedSize(compact.size())
            self.setFixedSize(compact.size())
            self.move(compact.topLeft())
            logger.info(f"悬浮球已贴边隐藏为条状: edge={self._docked_edge}, rect=({compact.x()}, {compact.y()}, {compact.width()}, {compact.height()})")
        elif not self._is_tucked and self.ui.waterBall.get_dock_morph() <= 0.01:
            self._sync_traffic_capsule_visibility()

    def _reveal_from_edge(self, animate: bool = True):
        self._hide_timer.stop()
        self._morph_anim.stop()
        needs_restore = (
            self._is_tucked
            or self.size() != QSize(self._ball_size, self._ball_size)
            or self.ui.waterBall.get_dock_morph() > 0.0
        )
        if not needs_restore:
            self._sync_dock_watch()
            return
        self._set_expanded_geometry(self._logical_pos)
        self._is_tucked = False
        self.ui.waterBall.set_dock_state(self._docked_edge, False)
        if animate:
            self._morph_anim.setStartValue(self.ui.waterBall.get_dock_morph())
            self._morph_anim.setEndValue(0.0)
            self._morph_anim.start()
        else:
            self.ui.waterBall.set_dock_morph(0.0)
            self._sync_traffic_capsule_visibility()
        self._sync_dock_watch()

    # ── 悬停与拖拽支持（支持多显示器及屏幕吸边） ──
    def moveEvent(self, event):
        super().moveEvent(event)
        self._sync_traffic_capsule_geometry()
        pop = getattr(self, "_traffic_popover", None)
        if pop is not None and pop.isVisible():
            self._position_traffic_popover()

    def enterEvent(self, event):
        self._hide_timer.stop()
        t_hide = getattr(self, "_popover_hide_timer", None)
        if t_hide is not None:
            t_hide.stop()
        self.ui.waterBall.set_hovered(True)
        if self._is_tucked:
            self._reveal_from_edge(animate=True)
        if (
            _traffic_shows_popover(self.get_traffic_display_mode())
            and not self.__is_dragging
            and not self._is_menu_open()
        ):
            t_show = getattr(self, "_popover_show_timer", None)
            if t_show is not None:
                t_show.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.ui.waterBall.set_hovered(False)
        self.ui.waterBall.set_pressed(False)
        t_show = getattr(self, "_popover_show_timer", None)
        if t_show is not None:
            t_show.stop()
        t_hide = getattr(self, "_popover_hide_timer", None)
        if t_hide is not None:
            t_hide.start()
        if (
            not self._is_tucked
            and self._edge_snap_enabled
            and self._edge_auto_hide
            and self._docked_edge
            and not self.__is_dragging
            and not self._is_menu_open()
            and not self._is_cursor_inside()
        ):
            self._hide_timer.start(self._HIDE_DELAY_MS)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._hide_timer.stop()
            self._hide_traffic_popover()
            self._snap_anim.stop()
            self._reveal_from_edge(animate=False)
            self.__is_dragging = True
            self._drag_moved = False
            self._press_global_pos = event.globalPosition().toPoint()
            self.__start_drag_position = self._press_global_pos - self.pos()
            self.ui.waterBall.set_pressed(True)
            event.accept()

    def mouseMoveEvent(self, event):
        if self.__is_dragging:
            global_pt = event.globalPosition().toPoint()
            if not self._drag_moved and (global_pt - self._press_global_pos).manhattanLength() >= 4:
                self._drag_moved = True
                # 开始实际拖拽时解除贴边锁定状态
                if self._docked_edge is not None or self._is_tucked:
                    self._docked_edge = None
                    self._is_tucked = False
                    self.ui.waterBall.set_dock_state(None, False)
            pos = global_pt - self.__start_drag_position
            if not self.__leftScreen:
                pos = self._clamp_to_screens(pos, global_pt)
            self.move(pos)
            event.accept()

    def mouseReleaseEvent(self, event):
        if self.__is_dragging:
            self.__is_dragging = False
            self.ui.waterBall.set_pressed(False)
            if self._drag_moved:
                self._snap_current_position(animate=True)
                self._save_position_now()
            event.accept()

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            if self.is_in_proxy_mode():
                self.refresh_off_campus_status(
                    probe_campus=(self.get_network_mode() == NETWORK_MODE_AUTO)
                )
            else:
                self.update_timer.update(manual=True)
            event.accept()

    def hideEvent(self, event):
        """窗口隐藏时暂停波浪动画，减少 GPU/CPU 占用（定时器保持运行，保证网络认证状态）"""
        self._hide_timer.stop()
        self._dock_watch_timer.stop()
        self._hide_traffic_popover()
        cap = getattr(self, "_traffic_capsule", None)
        if cap is not None and cap.isVisible():
            cap.hide()
        self.ui.waterBall.pause_animation()
        super().hideEvent(event)
        schedule_memory_reclaim(
            500,
            active_skin_ids=(self.get_skin_id(),),
            clear_pixmap_cache=True,
            trim_working_set=True,
        )

    @Slot(str)
    def _on_twfid_update(self, twfid: str):
        """主线程槽：保存最新的 TWFID"""
        try:
            try:
                self.main_cfg.write("webvpn", "twfid", twfid, fsync=False)
            except TypeError:
                self.main_cfg.write("webvpn", "twfid", twfid)
        except Exception:
            logger.exception("保存 TWFID 失败")

    @Slot(object)
    def on_state_update(self, state):
        """WiFi 状态更新槽：同步皮肤状态与悬停提示"""
        try:
            self._last_wifi_state = state
            st = getattr(state, "state", "未登录")
            if self.is_in_proxy_mode() and st == "未登录":
                self.refresh_network_display()
                return
            if st in ("已登录", "无限流") and self.get_network_mode() == NETWORK_MODE_AUTO and self._on_campus is not True:
                self._on_campus = True
                pm = getattr(self, "pm", None)
                if pm is not None and hasattr(pm, "notify_network_env_changed"):
                    pm.notify_network_env_changed(self.get_network_env())
            used = float(getattr(state, "used", 0.0) or 0.0)
            total = float(getattr(state, "total", 0.0) or 0.0)
            name = getattr(state, "name", "") or ""
            self.ui.waterBall.set_wifi_state(st, used, total)
            cap = getattr(self, "_traffic_capsule", None)
            if cap is not None and hasattr(cap, "set_wifi_status"):
                pct_val = ((total - used) * 100.0 / total) if total > 0 else 100.0
                cap.set_wifi_status(pct_val, st)

            if st == "未登录":
                tip = "Touda WiFi · 未登录\n左键拖拽 | 双击刷新状态 | 右键菜单"
                summary = "校园网 · 未登录（双击悬浮球刷新）"
            elif st == "无限流":
                tip = "Touda WiFi · 无限流模式\n左键拖拽 | 双击刷新状态 | 右键菜单"
                summary = "校园网 · 无限流模式"
            else:
                rem = format_remaining_quota(used, total)
                pct = ((total - used) * 100.0 / total) if total > 0 else 100.0
                user_part = f" ({name})" if name and name != "<UNK>" else ""
                quota_part = f"\n已用 {used:.1f} / {total:.1f} MiB ({rem}, {pct:.0f}%)" if total > 0 else ""
                tip = f"Touda WiFi · 在线{user_part}{quota_part}\n左键拖拽 | 双击刷新状态 | 右键菜单"
                summary = (
                    f"校园网{user_part} · {rem} ({pct:.0f}%)"
                    if total > 0 else f"校园网 · 在线{user_part}"
                )
            self._last_wifi_tip = tip
            self._last_wifi_summary = summary
            self._sync_waterball_tooltip()
            pop = getattr(self, "_traffic_popover", None)
            if pop is not None:
                pop.set_wifi_summary(summary)
        except Exception:
            logger.exception("更新悬浮球状态失败")

    def on_flux_update(self, total: float, used: float):
        """流量更新槽：水球显示剩余百分比。

        以 FloatBall（主线程 QObject）为接收者连接 wifi.flux_update，
        后台线程发射时 Qt 自动走队列连接，保证在主线程操作 UI。
        """
        if self.is_in_proxy_mode() and total == 0 and used == 0:
            return
        pct_val = ((total - used) * 100 / total) if total != 0 else 100
        self.ui.waterBall.set_progress(pct_val)
        cap = getattr(self, "_traffic_capsule", None)
        if cap is not None and hasattr(cap, "set_wifi_status"):
            cap.set_wifi_status(pct_val, getattr(self.ui.waterBall, "_wifi_state", "已登录"))

    def _show_update_dialog(self, raw):
        """非模态单实例弹出更新说明窗口，避免模态 exec() 锁死其它窗口或在 showEvent 内重入事件循环。"""
        if raw is None:
            return
        existing = getattr(self, "_update_dialog", None)
        if existing is not None:
            try:
                if existing.isVisible():
                    if existing.isMinimized():
                        existing.showNormal()
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._update_dialog = None

        from ui.components.frameless_dialog import UpdateDialog

        dlg = UpdateDialog(
            current_version=self._version,
            latest_tag=raw.tag_name,
            release_body=raw.body,
            download_url=raw.html_url,
            parent=None,
        )
        self._update_dialog = dlg
        weak_self = weakref.ref(self)

        def _clear_ref(*_a, d=dlg, ws=weak_self):
            inst = ws()
            if inst is not None and getattr(inst, "_update_dialog", None) is d:
                inst._update_dialog = None

        dlg.finished.connect(_clear_ref)
        dlg.destroyed.connect(_clear_ref)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def showEvent(self, event):
        """窗口显示时恢复波浪动画，并异步非模态弹出缓存的更新提示（严禁在 showEvent 中调用 exec()）"""
        self.ui.waterBall.resume_animation()
        if self._is_tucked:
            self._reveal_from_edge(animate=False)

        # 如果有待显示的更新信息，延迟到当前 showEvent 返回后再非模态弹出
        if self._pending_update is not None:
            raw = self._pending_update
            self._pending_update = None
            QTimer.singleShot(0, lambda r=raw: self._show_update_dialog(r))

        super().showEvent(event)
        self._sync_traffic_capsule_visibility()
        self._sync_dock_watch()
        if (
            self._edge_snap_enabled
            and self._edge_auto_hide
            and self._docked_edge
            and not self._is_cursor_inside()
        ):
            self._hide_timer.start(800)

    def waterBall_menu(self, pos):
        """右键菜单：菜单框架缓存复用（防内存增长），账号/链接/插件/外观区每次打开时刷新"""
        global_pos = self.mapToGlobal(pos)
        self._hide_timer.stop()
        self._hide_traffic_popover()
        self._reveal_from_edge(animate=False)
        self._menu_fullscreen_target = self._detect_fullscreen_window()
        if self._cached_menu is None:
            self._cached_menu = self._build_menu()
            self._cached_menu.closedSignal.connect(self._on_menu_closed)
        else:
            self._refresh_dynamic_menus()
            self._update_fullscreen_menu_action()
        for m in (self._cached_menu, getattr(self, "_webvpn_menu", None)):
            if m is not None:
                try:
                    m.view.viewport().update()
                except Exception:
                    pass
        self._cached_menu.exec(global_pos)

    def _build_menu(self):
        """一次性构建右键菜单框架（静态部分 + 动态区容器，内容刷新见 _refresh_dynamic_menus）"""
        menu = MyRoundMenu()
        self._link_menu = MyRoundMenu("链接", parent=menu)
        self._webvpn_menu = MyRoundMenu("webvpn相关", parent=menu)
        self._account_menu = MyRoundMenu("账号", parent=menu)
        self._plugin_menu = MyRoundMenu("插件", parent=menu)
        self._appearance_menu = MyRoundMenu("外观与吸边", parent=menu)

        self._webvpn_menu.addActions(
            [
                Action(FIF.ACCEPT, "一键登录链接", triggered=self.copy_login_link),
                Action(FIF.LABEL, "转换剪贴板链接", triggered=self.clipboard_convert_webvpn),
                Action(FIF.VPN, "复制6位口令", triggered=self.copy_totp),
                Action(FIF.CODE, "复制twfid", triggered=self.copy_twfid),
            ]
        )

        # 动态区内容先填充再挂载（addMenu 后 adjustSize 已就绪）
        self._refresh_dynamic_menus()

        menu.addMenu(self._link_menu)
        menu.addMenu(self._webvpn_menu)
        menu.addMenu(self._account_menu)
        # 插件子菜单常驻（空时显示占位项），运行时启用/禁用插件后结构保持正确
        menu.addMenu(self._plugin_menu)
        menu.addMenu(self._appearance_menu)

        menu.addSeparator()
        menu.addAction(
            Action(
                FIF.SYNC,
                "立即更新状态",
                triggered=lambda: self.update_timer.update(manual=True),
            )
        )
        menu.addAction(
            Action(
                FIF.SETTING,
                "设置与引导",
                triggered=lambda: getattr(self, "tray", None) and self.tray.open_settings(),
            )
        )
        self._act_fullscreen_hide = Action(
            FIF.FULL_SCREEN,
            "对该全屏窗口隐藏",
            triggered=self._on_fullscreen_menu_action_triggered,
        )
        menu.addAction(self._act_fullscreen_hide)
        self._update_fullscreen_menu_action()
        menu.addAction(
            Action(FIF.HIDE, "隐藏", triggered=lambda: self.setHidden(True))
        )
        return menu

    def _update_fullscreen_menu_action(self):
        act = getattr(self, "_act_fullscreen_hide", None)
        if act is None:
            return
        target = getattr(self, "_menu_fullscreen_target", None)
        mode = self.get_fullscreen_hide_mode()
        apps = self.get_fullscreen_hide_apps()

        if target is None:
            desired_enabled = False
            desired_text = "对该全屏窗口隐藏"
            desired_icon = FIF.FULL_SCREEN
            desired_tip = "当前屏幕未检测到全屏窗口（可在「设置 → 外观与皮肤」中调整）"
        else:
            label = format_fullscreen_label(target)
            in_list = any(matches_fullscreen_rule(target, r) for r in apps)
            desired_enabled = True
            if mode == FULLSCREEN_HIDE_MODE_LIST and in_list:
                desired_text = f"取消对该全屏窗口隐藏 ({label})"
                desired_icon = FIF.VIEW
                desired_tip = f"将 {target.display_name} 从全屏自动隐藏列表中移除"
            elif mode == FULLSCREEN_HIDE_MODE_ALL:
                desired_text = f"恢复对该全屏窗口隐藏 ({label})"
                desired_icon = FIF.FULL_SCREEN
                desired_tip = "当前为「隐藏所有全屏窗口」模式，点击后立即重新隐藏"
            else:
                desired_text = f"对该全屏窗口隐藏 ({label})"
                desired_icon = FIF.FULL_SCREEN
                desired_tip = f"将该全屏窗口 ({target.display_name}) 加入自动隐藏列表并立即隐藏"

        if act.text() != desired_text:
            act.setText(desired_text)
        if act.isEnabled() != desired_enabled:
            act.setEnabled(desired_enabled)
        if getattr(act, "fluentIcon", None) is not desired_icon:
            act.setIcon(desired_icon)
        if act.toolTip() != desired_tip:
            act.setToolTip(desired_tip)

    def _on_fullscreen_menu_action_triggered(self):
        target = getattr(self, "_menu_fullscreen_target", None)
        if target is None:
            return
        mode = self.get_fullscreen_hide_mode()
        apps = self.get_fullscreen_hide_apps()
        in_list = any(matches_fullscreen_rule(target, r) for r in apps)

        if mode == FULLSCREEN_HIDE_MODE_LIST and in_list:
            self.remove_fullscreen_hide_app(target.rule_key, persist=True)
            return

        if mode == FULLSCREEN_HIDE_MODE_ALL:
            self._fullscreen_temp_reveal_key = None
            self._apply_fullscreen_hide(target)
            self._sync_fullscreen_monitor_timer()
            return

        self._fullscreen_temp_reveal_key = None
        self.add_fullscreen_hide_app(
            target.rule_key,
            persist=True,
            auto_enable_list_mode=True,
        )
        if not self.is_fullscreen_hidden():
            self._apply_fullscreen_hide(target)
            self._sync_fullscreen_monitor_timer()

    def _open_fullscreen_settings(self):
        tray = getattr(self, "tray", None)
        if tray is None or not callable(getattr(tray, "open_settings", None)):
            return
        tray.open_settings("skinInterface")

        def _scroll():
            sw = getattr(tray, "_settings_win", None)
            pages = getattr(sw, "_page_instances", None) if sw is not None else None
            si = pages.get("skinInterface") if isinstance(pages, dict) else None
            if si is not None and callable(getattr(si, "scroll_to_fullscreen_section", None)):
                try:
                    si.scroll_to_fullscreen_section()
                except RuntimeError:
                    pass

        QTimer.singleShot(0, _scroll)

    def _refresh_dynamic_menus(self, force: bool = False):
        """刷新动态菜单区（账号/链接/插件/外观）。

        先计算内容指纹，与上次一致时直接跳过重建——既保证菜单反映最新
        状态，又让"内容未变的日常打开"不产生任何 Qt 对象分配（每次重建
        即使正确释放，也会带来堆内存缓存的持续增长）。
        """
        if self._account_menu is None:
            # 菜单框架尚未构建（首次右键前），无需刷新；构建时会填充最新内容
            return
        if self._is_menu_open():
            # 菜单正处于展开状态时禁止销毁重建，仅失效指纹待下次打开时刷新
            self._dynamic_spec = None
            return
        reload_custom_skins_if_changed()
        spec = self._dynamic_menus_spec()
        if not force and spec is not None and spec == self._dynamic_spec:
            return
        self._dynamic_spec = spec
        self._repopulate_account_menu()
        self._repopulate_link_menu()
        self._repopulate_plugin_menu()
        self._repopulate_appearance_menu()

    def _dynamic_menus_spec(self):
        """计算动态菜单区内容指纹（纯 Python O(1) 计算，避免每次右键重建或重解析 TOML）。

        任何一项失败返回 None，调用方将强制重建（安全兜底）。
        """
        try:
            cfg_dir = _cfg_dir()
            try:
                cur_acc = int(self.main_cfg.get("main", "current_account", 0) or 0)
            except Exception:
                cur_acc = 0

            # 账号区：索引 + 名称 + 密码哈希（密码变化也需重建菜单闭包）
            accounts = []
            for file in sorted(os.listdir(cfg_dir)):
                match = re.match(r"account_(\d+)\.toml$", file)
                if match:
                    now = config.CfgParse(os.path.join(cfg_dir, file))
                    name = now.get("setting", "name")
                    password = now.get("setting", "password", "")
                    if name and password:
                        accounts.append((int(match.group(1)), name, hash(password)))

            # 链接区：直接取 CfgParse 内存修订号，避免 tomlkit.dumps/parse 开销
            links_rev = config.CfgParse(os.path.join(cfg_dir, "links.toml")).get_revision()

            # 插件区：各插件菜单项的功能名列表（内容变化即重建；
            # 调用 get_menu() 产生的临时对象由引用计数立即回收）
            plugins = []
            for plg in self.pm.plugins:
                p = plg["object"]
                try:
                    if self.pm.is_valid_func(p, "get_menu"):
                        names = tuple(
                            a.get("function") for a in (p.get_menu() or [])
                            if isinstance(a, dict)
                        )
                    else:
                        names = None
                    plugins.append((plg["name"], names))
                except Exception:
                    plugins.append((plg.get("name", "?"), "ERROR"))

            # 外观与吸边区：当前皮肤 + 主题配色 + 强调色 + 明暗模式/生效明暗 + 可用皮肤列表 + 吸边设置 + 全屏隐藏设置 + 实时流量显示模式
            appearance = (
                self.get_skin_id(),
                get_current_color_scheme_id(),
                get_current_accent_mode(),
                get_current_custom_accent(),
                get_current_theme_mode(),
                is_dark_theme(),
                self._edge_snap_enabled,
                self._edge_auto_hide,
                self.get_fullscreen_hide_mode(),
                tuple(self.get_fullscreen_hide_apps()),
                self.get_traffic_display_mode(),
                tuple(s.metadata.id for s in list_skins()),
            )

            return (cur_acc, tuple(accounts), links_rev, tuple(plugins), appearance)
        except Exception:
            return None

    def _clear_menu_for_rebuild(self, menu):
        """清空菜单并显式销毁旧子菜单。

        qfluentwidgets 的 RoundMenu.clear()/removeMenu() 只把子菜单移出
        _subMenus 列表并移除列表项，QObject 父子关系（parent=menu）仍然
        保留，旧子菜单永远不会被释放——每次刷新会按子菜单数量线性泄漏。
        因此先收集旧子菜单引用，clear 后逐个 deleteLater 显式释放。
        """
        old_submenus = list(menu._subMenus)
        # 重建前停止悬停计时并清空悬停项引用，防止定时器触发时访问已销毁的 QListWidgetItem
        try:
            menu.timer.stop()
            menu.lastHoverItem = None
            menu.lastHoverSubMenuItem = None
        except Exception:
            pass
        menu.clear()
        # RoundMenu.clear() 只移除 action 与 submenu，不会清理 QListWidget 里的分隔线项，
        # 必须显式清空 view，否则每次重建都会在菜单顶部累积空白分割线。
        menu.view.clear()
        menu.view.setMinimumSize(0, 0)
        menu.adjustSize()
        for sub in old_submenus:
            try:
                if hasattr(sub, "timer"):
                    sub.timer.stop()
                if hasattr(sub, "_leave_timer"):
                    sub._leave_timer.stop()
                sub.lastHoverItem = None
                sub.lastHoverSubMenuItem = None
                sub.hide()
            except RuntimeError:
                pass  # C++ 对象已销毁，无需处理
            sub.deleteLater()

    def _repopulate_appearance_menu(self):
        """重建外观与吸边子菜单"""
        if self._appearance_menu is None:
            return
        menu = self._appearance_menu
        self._clear_menu_for_rebuild(menu)

        skin_sub = MyRoundMenu("切换皮肤", parent=menu)
        cur_skin = self.get_skin_id()
        for skin in list_skins():
            meta = skin.metadata
            prefix = "✓ " if meta.id == cur_skin else "   "
            skin_sub.addAction(
                Action(
                    text=f"{prefix}{meta.name}",
                    triggered=lambda _checked=False, sid=meta.id: self.set_skin(sid, persist=True),
                )
            )
        menu.addMenu(skin_sub)

        scheme_sub = MyRoundMenu("主题配色", parent=menu)
        cur_scheme = get_current_color_scheme_id()
        for sch in list_color_schemes():
            prefix = "✓ " if sch.id == cur_scheme else "   "
            scheme_sub.addAction(
                Action(
                    make_color_dot_icon(sch.swatch_light, sch.swatch_dark),
                    f"{prefix}{sch.name}",
                    triggered=lambda _checked=False, sid=sch.id: self.set_color_scheme(sid, persist=True),
                )
            )
        menu.addMenu(scheme_sub)

        accent_sub = MyRoundMenu("强调色", parent=menu)
        cur_accent_mode = get_current_accent_mode()
        cur_custom_hex = get_current_custom_accent()
        cur_sch_obj = get_color_scheme(cur_scheme)
        sys_hex = get_system_accent_color(fallback=cur_sch_obj.fluent_color)
        accent_entries = (
            (
                "scheme",
                "跟随配色默认",
                make_color_dot_icon(cur_sch_obj.swatch_light, cur_sch_obj.swatch_dark),
                lambda _checked=False: self.set_accent_color("scheme", persist=True),
            ),
            (
                "system",
                "跟随系统强调色",
                make_color_dot_icon(sys_hex),
                lambda _checked=False: self.set_accent_color("system", persist=True),
            ),
            (
                "custom",
                f"自定义 ({cur_custom_hex.upper()})",
                make_color_dot_icon(cur_custom_hex),
                lambda _checked=False, ch=cur_custom_hex: self.set_accent_color("custom", ch, persist=True),
            ),
        )
        for m_id, label, dot_ic, cb in accent_entries:
            prefix = "✓ " if m_id == cur_accent_mode else "   "
            accent_sub.addAction(Action(dot_ic, f"{prefix}{label}", triggered=cb))
        accent_sub.addSeparator()
        accent_sub.addAction(
            Action(
                FIF.PALETTE,
                "自定义取色…",
                triggered=lambda _checked=False: self._pick_custom_accent_color(),
            )
        )
        menu.addMenu(accent_sub)

        mode_sub = MyRoundMenu("明暗模式", parent=menu)
        cur_mode_val = get_current_theme_mode()
        for m_id, m_label in THEME_MODE_OPTIONS:
            prefix = "✓ " if m_id == cur_mode_val else "   "
            mode_sub.addAction(
                Action(
                    text=f"{prefix}{m_label}",
                    triggered=lambda _checked=False, mv=m_id: self.set_theme_mode(mv, persist=True),
                )
            )
        menu.addMenu(mode_sub)
        menu.addSeparator()

        snap_prefix = "✓ " if self._edge_snap_enabled else "   "
        menu.addAction(
            Action(
                text=f"{snap_prefix}屏幕吸边",
                triggered=lambda: self.set_edge_snap(not self._edge_snap_enabled),
            )
        )
        hide_prefix = "✓ " if self._edge_auto_hide else "   "
        auto_hide_act = Action(
            text=f"{hide_prefix}贴边自动隐藏",
            triggered=lambda: self.set_edge_auto_hide(not self._edge_auto_hide),
        )
        auto_hide_act.setEnabled(self._edge_snap_enabled)
        menu.addAction(auto_hide_act)

        fs_sub = MyRoundMenu("全屏自动隐藏", parent=menu)
        cur_fs_mode = self.get_fullscreen_hide_mode()
        fs_count = len(self.get_fullscreen_hide_apps())
        for fs_mode_id, fs_mode_label in FULLSCREEN_HIDE_MODE_OPTIONS:
            fs_prefix = "✓ " if fs_mode_id == cur_fs_mode else "   "
            label_text = (
                f"{fs_prefix}{fs_mode_label} ({fs_count})"
                if fs_mode_id == FULLSCREEN_HIDE_MODE_LIST and fs_count > 0
                else f"{fs_prefix}{fs_mode_label}"
            )
            fs_sub.addAction(
                Action(
                    text=label_text,
                    triggered=lambda _checked=False, m=fs_mode_id: self.set_fullscreen_hide_mode(
                        m, persist=True
                    ),
                )
            )
        fs_sub.addSeparator()
        fs_sub.addAction(
            Action(
                FIF.SETTING,
                "管理全屏隐藏设置…",
                triggered=self._open_fullscreen_settings,
            )
        )
        menu.addMenu(fs_sub)
        menu.addSeparator()

        traffic_sub = MyRoundMenu("实时流量显示", parent=menu)
        cur_mode = self.get_traffic_display_mode()
        for mode_id, mode_label in TRAFFIC_DISPLAY_OPTIONS:
            t_prefix = "✓ " if mode_id == cur_mode else "   "
            traffic_sub.addAction(
                Action(
                    text=f"{t_prefix}{mode_label}",
                    triggered=lambda _checked=False, m=mode_id: self.set_traffic_display_mode(m, persist=True),
                )
            )
        menu.addMenu(traffic_sub)

    def _repopulate_account_menu(self):
        """重建账号子菜单（读取全部 account_*.toml 并标注当前激活账号）"""
        menu = self._account_menu
        self._clear_menu_for_rebuild(menu)
        try:
            cfg_dir = _cfg_dir()
            try:
                cur_acc = int(self.main_cfg.get("main", "current_account", 0) or 0)
            except Exception:
                cur_acc = 0
            for file in sorted(os.listdir(cfg_dir)):
                match = re.match(r"account_(\d+)\.toml$", file)
                if match:
                    now = config.CfgParse(os.path.join(cfg_dir, file))
                    name = now.get("setting", "name")
                    password = _decode_b64(now.get("setting", "password", ""))
                    if name and password:
                        index = int(match.group(1))
                        label = f"✓ {name} (当前)" if index == cur_acc else f"   切换为 {name}"
                        menu.addAction(
                            Action(
                                FIF.CHAT,
                                label,
                                triggered=partial(self.change_account, name, password, index),
                            )
                        )
            logger.info("账号菜单加载完成")
        except Exception:
            logger.exception("加载账号菜单失败")

    def _repopulate_link_menu(self):
        """重建链接子菜单（剪切板链接 + links.toml 全部类别）"""
        menu = self._link_menu
        self._clear_menu_for_rebuild(menu)
        try:
            menu.addAction(
                Action(FIF.LINK, "剪切板链接", triggered=self.open_custom_link)
            )
            self.create_links_menu(menu)
        except Exception:
            logger.exception("加载链接菜单失败")

    def _repopulate_plugin_menu(self):
        """重建插件子菜单：逐个调用插件 get_menu()，单项失败不影响其他插件"""
        menu = self._plugin_menu
        self._clear_menu_for_rebuild(menu)
        for plg in self.pm.plugins:
            try:
                p = plg["object"]
                if not self.pm.is_valid_func(p, "get_menu"):
                    continue
                plg_actions = []
                plg_menu_items = p.get_menu() or []
                for a in plg_menu_items:
                    try:
                        if not callable(a.get("object")):
                            # 非可调用对象视为分隔线或暂不可用项，跳过
                            continue
                        plg_actions.append(
                            Action(text=a["function"], triggered=a["object"])
                        )
                    except Exception:
                        logger.exception(
                            f"插件 [{plg.get('name', '?')}] 菜单项 [{a.get('function', '?')}] 创建失败"
                        )
                if not plg_actions:
                    logger.warning(
                        f"插件 [{plg.get('name', '?')}] 没有可用的菜单项"
                    )
                else:
                    sub_menu = MyRoundMenu(plg["name"], parent=menu)
                    sub_menu.addActions(plg_actions)
                    menu.addMenu(sub_menu)
            except Exception:
                logger.exception(
                    f"加载插件 [{plg.get('name', '?')}] 菜单失败"
                )
        # 无可用插件时放一个禁用占位项，保持子菜单结构稳定
        if not menu._subMenus:
            placeholder = Action(text="（无可用插件）")
            placeholder.setEnabled(False)
            menu.addAction(placeholder)

    def clipboard_convert_webvpn(self):
        cb = self.app.clipboard()
        site = cb.text()
        new_site, count, convert_count = _convert_text_urls_to_webvpn(site)

        if count == 0:
            logger.info("剪贴板未识别到有效链接")
            return

        if convert_count == 0:
            logger.info(f"剪贴板中的 {count} 个链接已是 WebVPN 格式，无需转换")
            return

        cb.setText(new_site)
        logger.info(f"转换结果: 共识别到{count}个链接,成功修改{convert_count}个链接")

    def open_custom_link(self):
        """打开剪贴板中的链接（自动提取文本中的有效 URL）"""
        raw = self.app.clipboard().text()
        link = _extract_url_from_text(raw)
        if not link:
            logger.info("剪贴板无有效网址")
            return
        self.open_link_window(link, link)

    def copy_login_link(self):
        """
        一键登录webvpn：后台获取登录链接，完成后询问是否在浏览器打开或复制
        """
        if getattr(self, "_webvpn_action_busy", False):
            logger.info("WebVPN 操作正在进行中，忽略重复请求")
            return
        if not self.webvpn.twfid and not (self.webvpn.name and self.webvpn.password):
            logger.warning("未配置 WebVPN 账号信息，无法获取一键登录链接")
            return
        self._webvpn_action_busy = True

        def task():
            return self.webvpn.create_redirect_url("https://webvpn.stu.edu.cn/")

        def on_done(result):
            self._webvpn_action_busy = False
            if isinstance(result, Exception):
                logger.error(f"获取登录链接失败: {result}")
                return
            try:
                if FramelessDialog.show_confirm("一键登录链接", "是否在浏览器中打开一键登录链接？\n（点击「取消」将链接复制到剪贴板）", self):
                    webbrowser.open(result)
                else:
                    self.app.clipboard().setText(result)
                    logger.info("WebVPN 一键登录链接已复制到剪贴板")
            except Exception:
                logger.exception("处理登录链接失败")

        touda.run_bg(task, "获取WebVPN登录链接", on_done)

    def copy_totp(self):
        """复制 6 位 TOTP 动态口令到剪贴板（复用剪贴板定时自动清理与临近过期保护）"""
        key = str(getattr(self.webvpn, "key", "") or "").strip().replace(" ", "")
        if not key:
            logger.warning("未配置动态口令密钥")
            return
        clear_sec = 30
        warn_sec = 3
        pm = getattr(self, "pm", None)
        if pm is not None:
            for plg in getattr(pm, "plugins", []):
                obj = plg.get("object")
                if obj is not None and hasattr(obj, "auto_clear_clipboard_sec"):
                    clear_sec = int(getattr(obj, "auto_clear_clipboard_sec", 30) or 0)
                    warn_sec = int(getattr(obj, "expiring_threshold_sec", 3) or 3)
                    break
        try:
            code, remain, _period = generate_totp(key)
            ClipboardGuard.copy_code(code, clear_after_sec=clear_sec, app=self.app)
            if is_expiring_soon(remain, warn_sec):
                logger.warning(f"已复制 TOTP 动态口令（仅剩 {remain}s 即将刷新，{clear_sec}s 后自动清理剪贴板）")
            else:
                logger.info(f"已复制 TOTP 动态口令到剪贴板（剩余 {remain}s，{clear_sec}s 后自动清理）")
        except Exception:
            logger.exception("获取totp失败")

    def copy_twfid(self):
        """
        复制用于登录的twfid（后台完成认证，避免阻塞主线程）
        """
        if getattr(self, "_webvpn_action_busy", False):
            logger.info("WebVPN 操作正在进行中，忽略重复请求")
            return
        if not self.webvpn.twfid and not (self.webvpn.name and self.webvpn.password):
            logger.warning("未配置 WebVPN 账号信息，无法获取 TWFID")
            return
        self._webvpn_action_busy = True

        def task():
            ok = self.webvpn.autoLogin()
            return ok, self.webvpn.twfid

        def on_done(result):
            self._webvpn_action_busy = False
            if isinstance(result, Exception):
                logger.error(f"自动登录webvpn失败，无法获取twfid: {result}")
                return
            _ok, twfid = result
            if twfid:
                self.app.clipboard().setText(str(twfid))
                logger.info("已复制 TWFID 到剪贴板")
            else:
                logger.warning("获取 TWFID 失败：WebVPN 登录未成功")

        touda.run_bg(task, "获取twfid", on_done)

    def open_link_window(self, name: str, link: str, *args):
        # 智能开链：若 WebVPN 全局代理已生效且分流规则覆盖目标链接，直接打开原网址，不再多余弹窗
        proxy_st = self.get_proxy_effective_status()
        if proxy_st is not None and proxy_st.covers_url(link):
            logger.info(f"WebVPN 全局代理已生效 ({proxy_st.mode_label}·{proxy_st.takeover_label})，直接打开原链接: {link}")
            webbrowser.open(link)
            return

        preview = name[:70] + ("..." if len(name) > 70 else "")
        hint = "（当前处于校外网络，推荐通过 WebVPN 打开校内资源）" if self.is_in_proxy_mode() else ""
        choice = FramelessDialog.show_link_choice(
            "打开链接",
            f"请选择打开方式：{hint}\n{preview}",
            self,
        )
        if choice == "cancel":
            return
        if choice == "direct":
            webbrowser.open(link)
            return

        def task():
            self.webvpn.autoLogin()
            return self.webvpn.twfid, touda.get_vpn_url(link)

        def on_done(result):
            if isinstance(result, Exception):
                logger.error(f"webvpn打开链接失败: {result}")
                webbrowser.open(link)
                return
            twfid, url = result
            if not twfid or not url:
                logger.warning("WebVPN 未就绪，已改用直连打开链接")
                webbrowser.open(link)
                return
            # 仅在首次使用该 twfid 时带上 twfid 参数，避免重复传递
            if twfid != self._used_twfid:
                url = touda.build_webvpn_shortcut_url(twfid, url)
                self._used_twfid = twfid
            webbrowser.open(url)

        touda.run_bg(task, "WebVPN打开链接", on_done)

    def create_links_menu(self, menu: MyRoundMenu):
        """
        添加链接菜单到菜单上
        """
        link_all = config.CfgParse(os.path.join(os.getcwd(), "config", "links.toml")).get_all()

        for link_type in link_all:
            linkType = MyRoundMenu(link_type, parent=menu)
            for name in link_all[link_type]:
                link = link_all[link_type][name]
                linkType.addAction(
                    Action(
                        FIF.LINK,
                        name,
                        triggered=partial(self.open_link_window, name, link),
                    )
                )
            menu.addMenu(linkType)

    def _notify_account_changed(
        self,
        index: int,
        name: str,
        *,
        source: str = "wifi",
        reconnecting: bool = False,
        wifi_ok: bool | None = None,
    ):
        pm = getattr(self, "pm", None)
        if pm is None or not hasattr(pm, "notify_account_changed"):
            return
        payload = {
            "index": int(index),
            "name": str(name or ""),
            "source": str(source or "wifi"),
            "reconnecting": bool(reconnecting),
        }
        if wifi_ok is not None:
            payload["wifi_ok"] = bool(wifi_ok)
        try:
            pm.notify_account_changed(payload)
        except Exception:
            logger.exception("广播账号切换通知失败")

    def change_account(self, name, password, index, *args):
        """
        切换账号：放入后台线程执行，避免阻塞 UI
        """
        try:
            thread_busy = (
                self._switch_thread is not None
                and self._switch_thread.isRunning()
            )
        except RuntimeError:
            thread_busy = False
            self._switch_thread = None
            self._switch_worker = None

        if thread_busy:
            logger.warning("账号切换正在进行中，忽略重复请求")
            return

        try:
            main = config.CfgParse(os.path.join(_cfg_dir(), "main.toml"))

            # 先保存当前账号索引，确保重启后使用新账号（无论登录是否成功）
            try:
                main.write("main", "current_account", int(index))
            except Exception:
                pass

            # 立即同步内存中的校园网凭据，供插件即时读取新账号
            try:
                touda.wifi.update_config(name, password)
            except Exception:
                pass

            self._dynamic_spec = None

            env = self.get_network_env() if hasattr(self, "get_network_env") else {}
            reconnecting = bool(env.get("on_campus", True) and not env.get("in_proxy_mode", False))
            self._notify_account_changed(
                int(index),
                str(name or ""),
                source="wifi",
                reconnecting=reconnecting,
            )

            def do_switch():
                return self.wifi.change_account(name, password)

            def on_finished(result):
                self._switch_thread = None
                self._switch_worker = None
                ok = isinstance(result, bool) and result
                if ok:
                    logger.info("切换账号成功")
                else:
                    reason = getattr(self.wifi, "last_error", "") or f"已设为默认账号 {name}"
                    logger.warning(f"切换账号失败，但账号配置已保存，重启后将使用新账号：{reason}")
                if reconnecting:
                    self._notify_account_changed(
                        int(index),
                        str(name or ""),
                        source="wifi",
                        reconnecting=False,
                        wifi_ok=ok,
                    )
                if getattr(self, "_cached_menu", None) is not None and hasattr(self, "_refresh_dynamic_menus"):
                    try:
                        self._refresh_dynamic_menus(force=True)
                    except Exception:
                        pass

            # 使用 run_bg 通过主线程 _CallbackRelay 队列化回调，确保主线程安全
            thread, worker = touda.run_bg(do_switch, "切换账号", on_finished)

            self._switch_thread = thread
            self._switch_worker = worker
        except Exception as e:
            self._switch_thread = None
            self._switch_worker = None
            logger.exception(f"切换账号出错: {e}")

    def check_update(self, silent: bool = True):
        """检查版本更新

        Args:
            silent: 如果为 True，没有新版本或失败时静默；
                     如果为 False，没有新版本或失败时记录日志（有新版本均弹出更新对话框）
        """
        try:
            # 如果已有检查线程在运行，跳过（捕获 RuntimeError 防止 C++ 对象已删除）
            try:
                thread_busy = (
                    self._update_thread is not None
                    and self._update_thread.isRunning()
                )
            except RuntimeError:
                thread_busy = False
                self._update_thread = None
                self._update_worker = None
            if thread_busy:
                return

            def do_check():
                return update_checker.check_for_update(self._version)

            def on_finished(raw):
                # 清理线程引用
                if self._update_thread is thread and self._update_worker is worker:
                    self._update_thread = None
                    self._update_worker = None

                if isinstance(raw, Exception):
                    if not silent:
                        logger.warning(f"检查更新失败: {raw}")
                    return

                if raw is None:
                    if not silent:
                        logger.info("检查更新完成：当前已是最新版")
                    return

                # 有新版本：窗口可见直接非模态弹，隐藏时缓存等 showEvent
                if self.isVisible():
                    self._show_update_dialog(raw)
                else:
                    self._pending_update = raw

            thread, worker = touda.run_bg(do_check, "检查更新", on_finished)
            self._update_thread = thread
            self._update_worker = worker

        except Exception:
            logger.exception("检查更新失败")


class Update_timer(QTimer):
    _OFF_CAMPUS_TIMEOUT_THRESHOLD = 2

    def __init__(self, wifi, parent=None):
        super().__init__(parent=parent)
        self.wifi = wifi
        self._thread = None  # 当前轮询线程引用（防重入）
        self._worker = None
        self._off_campus_ticks = 0
        self._consecutive_probe_timeouts = 0
        try:
            main = config.CfgParse(os.path.join(os.getcwd(), "config", "main.toml"))
            interval = int(main.get("main", "timer_interval", 60000))
        except Exception:
            interval = 60000
        self.setInterval(max(interval, 10000))
        self.timeout.connect(self.update)
        self.start()

    def _apply_probe_result(self, kind: str, *, manual: bool = False):
        """将探测结果应用到宿主状态：明确校外立即切换，已校内遇瞬态超时则滞回防抖。"""
        host = self.parent()
        mode = host.get_network_mode() if hasattr(host, "get_network_mode") else NETWORK_MODE_AUTO
        if mode != NETWORK_MODE_AUTO or not hasattr(host, "set_on_campus_detected"):
            return

        if kind == "campus":
            self._consecutive_probe_timeouts = 0
            self._off_campus_ticks = 0
            host.set_on_campus_detected(True)
            return

        if kind == "off_campus_definite":
            self._consecutive_probe_timeouts = 0
            self._off_campus_ticks = 0
            host.set_on_campus_detected(False)
            return

        if kind == "off_campus_timeout":
            was_on_campus = getattr(host, "_on_campus", None) is True
            if was_on_campus and not manual:
                self._consecutive_probe_timeouts += 1
                if self._consecutive_probe_timeouts < self._OFF_CAMPUS_TIMEOUT_THRESHOLD:
                    logger.info(
                        "校园网探测瞬态超时（%d/%d），暂保持校内状态等待下次复检",
                        self._consecutive_probe_timeouts,
                        self._OFF_CAMPUS_TIMEOUT_THRESHOLD,
                    )
                    return
            self._consecutive_probe_timeouts = 0
            self._off_campus_ticks = 0
            host.set_on_campus_detected(False)
            return

        # 兼容旧返回值 "off_campus"
        self._consecutive_probe_timeouts = 0
        self._off_campus_ticks = 0
        host.set_on_campus_detected(False)

    def update(self, manual: bool = False):
        """轮询入口：根据网络工作模式执行校园网轮询或校外静默退避。"""
        host = self.parent()
        mode = host.get_network_mode() if hasattr(host, "get_network_mode") else NETWORK_MODE_AUTO

        if mode == NETWORK_MODE_PROXY_ONLY:
            # 仅校外代理模式：彻底停止访问 a.stu.edu.cn，手动刷新时同步 WebVPN/代理状态
            if manual and hasattr(host, "refresh_off_campus_status"):
                host.refresh_off_campus_status(probe_campus=False)
            return

        if mode == NETWORK_MODE_AUTO and hasattr(host, "is_in_proxy_mode") and host.is_in_proxy_mode():
            if manual:
                host.refresh_off_campus_status(probe_campus=True)
                return
            self._off_campus_ticks += 1
            # 校外退避：每 5 个周期轻探测一次是否回到校园网，期间零刷屏
            if self._off_campus_ticks < 5:
                return
            self._off_campus_ticks = 0

        try:
            busy = self._thread is not None and self._thread.isRunning()
        except RuntimeError:
            # C++ 对象已销毁，视为空闲
            busy = False
            self._thread = None
            self._worker = None
        if busy:
            logger.info("上一轮状态检查尚未完成，跳过本次轮询")
            return

        def do_update():
            if mode == NETWORK_MODE_AUTO:
                probe = probe_campus_network_detail(timeout=2.5)
                if not probe.on_campus:
                    kind = "off_campus_definite" if probe.definite else "off_campus_timeout"
                    return (kind, None)
                state = self.wifi.getState(
                    quiet=not manual,
                    prefetched_html=probe.userflux_body,
                    prefetched_online=probe.online_info,
                )
                if state.state == "未登录" and getattr(self.wifi, "last_state_ok", True):
                    if (
                        self.wifi.login(logout_first=False)
                        and self.wifi._last_valid_state is not None
                    ):
                        state = self.wifi._last_valid_state
                return ("campus", state)

            state = self.wifi.getState()
            if state.state == "未登录" and getattr(self.wifi, "last_state_ok", True):
                if (
                    self.wifi.login(logout_first=False)
                    and self.wifi._last_valid_state is not None
                ):
                    state = self.wifi._last_valid_state
            return ("campus", state)

        def on_done(res):
            if isinstance(res, Exception) or not isinstance(res, tuple):
                return
            kind, _st = res
            self._apply_probe_result(kind, manual=manual)

        thread, worker = touda.run_bg(do_update, "状态轮询", on_done)
        self._thread = thread
        self._worker = worker
