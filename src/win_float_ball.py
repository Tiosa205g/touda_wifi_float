import os
import re
import webbrowser
import base64
from functools import partial
from typing import Optional
from PySide6.QtCore import QEasingCurve, QPoint, QPropertyAnimation, QRect, QSize, QTimer, Slot
from PySide6.QtGui import QCursor, QGuiApplication, Qt
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import RoundMenu, Action
from qfluentwidgets import FluentIcon as FIF
from ui.float_ball import UI_FloatBall
from ui.skins import list_skins, reload_custom_skins
from ui.skins.base import format_remaining_quota
from src import touda, config, update_checker
from src.logging_config import logger
from ui.components.frameless_dialog import FramelessDialog, show_toast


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


def _parse_bool(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("true", "1", "yes", "on")


class MyRoundMenu(RoundMenu):
    # 重写方法：点击有子菜单的项时在右侧展开子菜单
    def _onItemClicked(self, item):
        super()._onItemClicked(item)
        action = item.data(Qt.UserRole)
        if action in self._subMenus and action.isEnabled():
            pos = self.mapToGlobal(QPoint(self.width() - 25, 30))
            action.exec(pos)

    def mousePressEvent(self, e):
        rect = self.geometry()
        rect.setX(rect.x() - self.width())
        w = self.childAt(e.position().toPoint())
        if (
            (w is not self.view)
            and (not self.view.isAncestorOf(w))
            and (not rect.contains(e.globalPosition().toPoint()))
        ):
            self._hideMenu(True)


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

    # ── 皮肤与吸边公共控制接口 ──
    def set_skin(self, skin_id: str, *, persist: bool = True):
        """切换悬浮球皮肤并可选持久化到 main.toml"""
        self.ui.waterBall.set_skin(skin_id)
        if persist:
            try:
                self.main_cfg.write("ui", "skin", self.ui.waterBall.get_skin_id())
            except Exception:
                logger.exception("保存皮肤配置失败")

    def get_skin_id(self) -> str:
        return self.ui.waterBall.get_skin_id()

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

    def get_save_position(self) -> tuple[int, int]:
        """返回用于持久化保存的坐标（若当前贴边隐藏，则返回展开后的逻辑坐标）"""
        if self._docked_edge is not None and self._is_tucked:
            return self._logical_pos.x(), self._logical_pos.y()
        return self.geometry().x(), self.geometry().y()

    def _save_position_now(self):
        try:
            x, y = self.get_save_position()
            self.main_cfg.write("main", "x", int(x), reload_first=False)
            self.main_cfg.write("main", "y", int(y), reload_first=False)
        except Exception:
            logger.exception("保存悬浮球位置失败")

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
        if self._cached_menu is not None and self._cached_menu.isVisible():
            return True
        return QApplication.activePopupWidget() is not None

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
        return self.frameGeometry().adjusted(-4, -4, 4, 4).contains(QCursor.pos())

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
        self._sync_dock_watch()

    # ── 悬停与拖拽支持（支持多显示器及屏幕吸边） ──
    def enterEvent(self, event):
        self._hide_timer.stop()
        self.ui.waterBall.set_hovered(True)
        if self._is_tucked:
            self._reveal_from_edge(animate=True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.ui.waterBall.set_hovered(False)
        self.ui.waterBall.set_pressed(False)
        if (
            not self._is_tucked
            and self._edge_snap_enabled
            and self._edge_auto_hide
            and self._docked_edge
            and not self.__is_dragging
            and not self._is_menu_open()
        ):
            self._hide_timer.start(self._HIDE_DELAY_MS)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._hide_timer.stop()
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
            self.update_timer.update()
            event.accept()

    def hideEvent(self, event):
        """窗口隐藏时暂停波浪动画，减少 GPU/CPU 占用（定时器保持运行，保证网络认证状态）"""
        self._hide_timer.stop()
        self._dock_watch_timer.stop()
        self.ui.waterBall.pause_animation()
        super().hideEvent(event)

    @Slot(str)
    def _on_twfid_update(self, twfid: str):
        """主线程槽：保存最新的 TWFID"""
        try:
            self.main_cfg.write("webvpn", "twfid", twfid)
        except Exception:
            logger.exception("保存 TWFID 失败")

    @Slot(object)
    def on_state_update(self, state):
        """WiFi 状态更新槽：同步皮肤状态与悬停提示"""
        try:
            st = getattr(state, "state", "未登录")
            used = float(getattr(state, "used", 0.0) or 0.0)
            total = float(getattr(state, "total", 0.0) or 0.0)
            name = getattr(state, "name", "") or ""
            self.ui.waterBall.set_wifi_state(st, used, total)

            if st == "未登录":
                tip = "Touda WiFi · 未登录\n左键拖拽 | 双击刷新状态 | 右键菜单"
            elif st == "无限流":
                tip = "Touda WiFi · 无限流模式\n左键拖拽 | 双击刷新状态 | 右键菜单"
            else:
                rem = format_remaining_quota(used, total)
                pct = ((total - used) * 100.0 / total) if total > 0 else 100.0
                user_part = f" ({name})" if name and name != "<UNK>" else ""
                quota_part = f"\n已用 {used:.1f} / {total:.1f} MiB ({rem}, {pct:.0f}%)" if total > 0 else ""
                tip = f"Touda WiFi · 在线{user_part}{quota_part}\n左键拖拽 | 双击刷新状态 | 右键菜单"
            self.ui.waterBall.setToolTip(tip)
        except Exception:
            logger.exception("更新悬浮球状态失败")

    def on_flux_update(self, total: float, used: float):
        """流量更新槽：水球显示剩余百分比。

        以 FloatBall（主线程 QObject）为接收者连接 wifi.flux_update，
        后台线程发射时 Qt 自动走队列连接，保证在主线程操作 UI。
        """
        self.ui.waterBall.set_progress(
            ((total - used) * 100 / total) if total != 0 else 100
        )

    def showEvent(self, event):
        """窗口显示时恢复波浪动画，并弹出缓存的更新提示（静默启动场景）"""
        self.ui.waterBall.resume_animation()
        if self._is_tucked:
            self._reveal_from_edge(animate=False)

        # 如果有待显示的更新信息，此时弹出
        if self._pending_update is not None:
            raw = self._pending_update
            self._pending_update = None
            from ui.components.frameless_dialog import UpdateDialog
            dlg = UpdateDialog(
                current_version=self._version,
                latest_tag=raw.tag_name,
                release_body=raw.body,
                download_url=raw.html_url,
                parent=self,
            )
            dlg.exec()

        super().showEvent(event)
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
        self._reveal_from_edge(animate=False)
        if self._cached_menu is None:
            self._cached_menu = self._build_menu()
            self._cached_menu.closedSignal.connect(self._on_menu_closed)
        else:
            self._refresh_dynamic_menus()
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
                Action(
                    text="一键登录链接",
                    icon=FIF.ACCEPT,
                    triggered=self.copy_login_link,
                ),
                Action(
                    text="转换剪贴板链接",
                    icon=FIF.LABEL,
                    triggered=self.clipboard_convert_webvpn,
                ),
                Action(text="复制6位口令", icon=FIF.VPN, triggered=self.copy_totp),
                Action(text="复制twfid", icon=FIF.CODE, triggered=self.copy_twfid),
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
                text="立即更新状态",
                icon=FIF.SYNC,
                triggered=self.update_timer.update,
            )
        )
        menu.addAction(
            Action(text="隐藏", icon=FIF.HIDE, triggered=lambda: self.setHidden(True))
        )
        return menu

    def _refresh_dynamic_menus(self, force: bool = False):
        """刷新动态菜单区（账号/链接/插件/外观）。

        先计算内容指纹，与上次一致时直接跳过重建——既保证菜单反映最新
        状态，又让"内容未变的日常打开"不产生任何 Qt 对象分配（每次重建
        即使正确释放，也会带来堆内存缓存的持续增长）。
        """
        if self._account_menu is None:
            # 菜单框架尚未构建（首次右键前），无需刷新；构建时会填充最新内容
            return
        reload_custom_skins()
        spec = self._dynamic_menus_spec()
        if not force and spec is not None and spec == self._dynamic_spec:
            return
        self._dynamic_spec = spec
        self._repopulate_account_menu()
        self._repopulate_link_menu()
        self._repopulate_plugin_menu()
        self._repopulate_appearance_menu()

    def _dynamic_menus_spec(self):
        """计算动态菜单区内容指纹（纯 Python 计算，不创建 Qt 对象）。

        任何一项失败返回 None，调用方将强制重建（安全兜底）。
        """
        try:
            # 账号区：索引 + 名称 + 密码哈希（密码变化也需重建菜单闭包）
            accounts = []
            for file in sorted(os.listdir("config")):
                match = re.match(r"account_(\d+)\.toml", file)
                if match:
                    now = config.CfgParse("config/" + file)
                    name = now.get("setting", "name")
                    password = now.get("setting", "password", "")
                    if name and password:
                        accounts.append((int(match.group(1)), name, hash(password)))

            # 链接区：links.toml 全文
            links = str(
                config.CfgParse(
                    os.path.join(os.getcwd(), "config", "links.toml")
                ).get_all()
            )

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

            # 外观与吸边区：当前皮肤 + 可用皮肤列表 + 吸边设置
            appearance = (
                self.get_skin_id(),
                self._edge_snap_enabled,
                self._edge_auto_hide,
                tuple(s.metadata.id for s in list_skins()),
            )

            return (tuple(accounts), links, tuple(plugins), appearance)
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
        menu.clear()
        # RoundMenu.clear() 只移除 action 与 submenu，不会清理 QListWidget 里的分隔线项，
        # 必须显式清空 view，否则每次重建都会在菜单顶部累积空白分割线。
        menu.view.clear()
        menu.adjustSize()
        for sub in old_submenus:
            try:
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

    def _repopulate_account_menu(self):
        """重建账号子菜单（读取全部 account_*.toml）"""
        menu = self._account_menu
        self._clear_menu_for_rebuild(menu)
        try:
            cfg_dir = _cfg_dir()
            for file in sorted(os.listdir(cfg_dir)):
                match = re.match(r"account_(\d+)\.toml$", file)
                if match:
                    now = config.CfgParse(os.path.join(cfg_dir, file))
                    name = now.get("setting", "name")
                    password = _decode_b64(now.get("setting", "password", ""))
                    if name and password:
                        index = int(match.group(1))
                        menu.addAction(
                            Action(
                                text="切换为" + name,
                                icon=FIF.CHAT,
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
                Action(text="剪切板链接", icon=FIF.LINK, triggered=self.open_custom_link)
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
        count = 0
        convert_count = 0

        cb = self.app.clipboard()
        site = cb.text()

        it = re.finditer("(https?://)([^/]*)(/.*)", site, re.I)

        for match in it:
            all_url = match.group()
            count += 1

            if "webvpn.stu.edu.cn:8118" in all_url:
                continue

            vpn_url = touda.get_vpn_url(all_url)
            if vpn_url:
                site = site.replace(all_url, vpn_url, 1)
                convert_count += 1

        cb.setText(site)
        logger.info(f"转换结果: 共识别到{count}个链接,成功修改{convert_count}个链接")

    def open_custom_link(self):
        """
        剪辑板链接
        """
        link = self.app.clipboard().text()
        self.open_link_window(link, link)

    def copy_login_link(self):
        """
        一键登录webvpn：后台获取登录链接，完成后询问是否在浏览器打开或复制
        """
        if getattr(self, "_webvpn_action_busy", False):
            logger.info("WebVPN 操作正在进行中，忽略重复请求")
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
                if FramelessDialog.show_confirm("一键登录链接", "是否在浏览器中打开一键登录链接？", self):
                    webbrowser.open(result)
                else:
                    self.app.clipboard().setText(result)
            except Exception:
                logger.exception("处理登录链接失败")

        touda.run_bg(task, "获取WebVPN登录链接", on_done)

    def copy_totp(self):
        """
        复制6位totp口令
        """
        try:
            key = self.webvpn.key
            totp = self.webvpn.encrypt.gettotpkey(key)
            self.app.clipboard().setText(totp)
        except Exception:
            logger.exception("获取totp失败")

    def copy_twfid(self):
        """
        复制用于登录的twfid（后台完成认证，避免阻塞主线程）
        """
        if getattr(self, "_webvpn_action_busy", False):
            logger.info("WebVPN 操作正在进行中，忽略重复请求")
            return
        self._webvpn_action_busy = True

        def task():
            self.webvpn.autoLogin()
            return self.webvpn.twfid

        def on_done(result):
            self._webvpn_action_busy = False
            if isinstance(result, Exception):
                logger.error(f"自动登录webvpn失败，无法获取twfid: {result}")
                return
            if result:
                self.app.clipboard().setText(str(result))

        touda.run_bg(task, "获取twfid", on_done)

    def open_link_window(self, name: str, link: str, *args):
        if FramelessDialog.show_confirm(
            "选择:",
            f"是否使用webvpn打开{name[:70] + ('...' if len(name) > 70 else '')}",
            self,
        ):
            def task():
                self.webvpn.autoLogin()
                return self.webvpn.twfid, touda.get_vpn_url(link)

            def on_done(result):
                if isinstance(result, Exception):
                    logger.error(f"webvpn打开链接失败: {result}")
                    webbrowser.open(link)
                    return
                twfid, url = result
                # 仅在首次使用该 twfid 时带上 twfid 参数，避免重复传递
                if twfid and twfid != self._used_twfid:
                    url = f"https://webvpn.stu.edu.cn/portal/shortcut.html?twfid={twfid}&url={url}"
                    self._used_twfid = twfid
                webbrowser.open(url)

            touda.run_bg(task, "WebVPN打开链接", on_done)
        else:
            webbrowser.open(link)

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
                        text=name,
                        icon=FIF.LINK,
                        triggered=partial(self.open_link_window, name, link),
                    )
                )
            menu.addMenu(linkType)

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
                main.write("main", "current_account", index)
            except Exception:
                pass

            def do_switch():
                return self.wifi.change_account(name, password)

            def on_finished(result):
                self._switch_thread = None
                self._switch_worker = None
                ok = isinstance(result, bool) and result
                if ok:
                    logger.info("切换账号成功")
                else:
                    logger.info("切换账号失败，但账号配置已保存，重启后将使用新账号")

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
            silent: 如果为 True，没有新版本时静默（不弹提示）；
                     如果为 False，无论有没有新版本都会弹提示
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
                        show_toast("error", "检查更新失败", "网络异常，请稍后重试", 3000, logger=logger)
                    return

                if raw is None:
                    if not silent:
                        show_toast("info", "已是最新版", "当前没有可用更新", 3000, logger=logger)
                    return

                # 有新版本：窗口可见直接弹，隐藏时缓存等 showEvent
                if self.isVisible():
                    from ui.components.frameless_dialog import UpdateDialog
                    dlg = UpdateDialog(
                        current_version=self._version,
                        latest_tag=raw.tag_name,
                        release_body=raw.body,
                        download_url=raw.html_url,
                        parent=self,
                    )
                    dlg.exec()
                else:
                    self._pending_update = raw

            thread, worker = touda.run_bg(do_check, "检查更新", on_finished)
            self._update_thread = thread
            self._update_worker = worker

        except Exception:
            logger.exception("检查更新失败")


class Update_timer(QTimer):
    def __init__(self, wifi, parent=None):
        super().__init__(parent=parent)
        self.wifi = wifi
        self._thread = None  # 当前轮询线程引用（防重入）
        self._worker = None
        try:
            main = config.CfgParse(os.path.join(os.getcwd(), "config", "main.toml"))
            interval = int(main.get("main", "timer_interval", 60000))
        except Exception:
            interval = 60000
        self.setInterval(max(interval, 10000))
        self.timeout.connect(self.update)
        self.start()

    def update(self):
        """轮询入口：网络请求放入后台线程执行，避免阻塞 UI 主线程"""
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
            state = self.wifi.getState()
            if state.state == "未登录":
                self.wifi.login()

        thread, worker = touda.start_worker_in_thread(do_update, "状态轮询")
        self._thread = thread
        self._worker = worker
