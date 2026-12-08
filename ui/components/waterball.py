import time
import weakref
from typing import Optional

from PySide6.QtCore import Property, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import QWidget

from ui.skins import DEFAULT_SKIN_ID, SkinRenderContext, get_skin
from ui.skins.base import compute_docked_bar_rect


def _is_dark_theme() -> bool:
    try:
        from qfluentwidgets import isDarkTheme
        return bool(isDarkTheme())
    except Exception:
        return False


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _lerp_rect(r1: QRectF, r2: QRectF, t: float) -> QRectF:
    return QRectF(
        _lerp(r1.x(), r2.x(), t),
        _lerp(r1.y(), r2.y(), t),
        _lerp(r1.width(), r2.width(), t),
        _lerp(r1.height(), r2.height(), t),
    )


class WaterBall(QWidget):
    # ~28fps 足够流畅，较 60fps QPropertyAnimation 显著降低常驻重绘功耗
    _FRAME_INTERVAL_MS = 36

    def __init__(
        self,
        x=200,
        speed=1,
        border_color=QColor(100, 100, 100),
        background_color=QColor(128, 128, 128),
        parent=None,
        skin_id: Optional[str] = None,
    ):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TranslucentBackground)  # 阻止默认 widget 背景绘制
        self._base_size = int(x)
        self._progress = 0.0
        self._display_progress = 0.0
        self._wave_offset = 0.0
        self._wave_speed = float(speed)
        self._paused = False
        self._hidden_by_event = False
        self._hovered = False
        self._pressed = False
        self._docked_edge: Optional[str] = None
        self._is_tucked = False
        self._dock_morph = 0.0
        self._wifi_state = "已登录"
        self._used_mb = 0.0
        self._total_mb = 0.0
        self._start_ts = time.monotonic()
        self._dark_theme = _is_dark_theme()

        # 保留兼容属性（供外部或皮肤参考）
        self._legacy_border_color = border_color
        self._legacy_bg_color = background_color

        self._skin_id = skin_id or DEFAULT_SKIN_ID
        self._skin = get_skin(self._skin_id)

        self._wave_period = 200.0
        self._wave_step = 2.0

        self.setFixedSize(x, x)
        self._rebuild_geometry_cache()

        self._wave_timer = QTimer(self)
        self._wave_timer.setInterval(self._FRAME_INTERVAL_MS)
        self._wave_timer.timeout.connect(self._on_wave_tick)
        self._sync_timer_state()

        self._connect_theme_watcher()

    def _connect_theme_watcher(self):
        try:
            from qfluentwidgets.common.config import qconfig

            weak_self = weakref.ref(self)

            def _on_theme_change(*_):
                obj = weak_self()
                if obj is None:
                    try:
                        qconfig.themeChanged.disconnect(_on_theme_change)
                    except Exception:
                        pass
                    return
                obj._dark_theme = _is_dark_theme()
                obj.update()

            self._theme_cb = _on_theme_change
            qconfig.themeChanged.connect(_on_theme_change)
            self.destroyed.connect(lambda *_: self._disconnect_theme_watcher(_on_theme_change))
        except Exception:
            self._theme_cb = None

    @staticmethod
    def _disconnect_theme_watcher(cb):
        try:
            from qfluentwidgets.common.config import qconfig
            qconfig.themeChanged.disconnect(cb)
        except Exception:
            pass

    def visual_margin(self) -> float:
        """球体主体与展开控件外框之间的留白（用于投影及贴边吸边计算）"""
        return max(6.0, round(self._base_size * 0.075, 1))

    def _rebuild_geometry_cache(self):
        diameter = max(1.0, self._base_size - 2.0 * self.visual_margin())
        wave_width = diameter / 2.0
        self._wave_period = max(1.0, 2.0 * wave_width)
        self._wave_step = (0.056 * self._FRAME_INTERVAL_MS) * self._wave_speed

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rebuild_geometry_cache()

    def enterEvent(self, event):
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def _needs_tick(self) -> bool:
        """判断当前是否需要持续帧刷新：贴边静态条/静态皮肤水位收敛后自动停表休眠"""
        if self._paused or self._hidden_by_event:
            return False
        if abs(self._progress - self._display_progress) > 0.15:
            return True
        if self._dock_morph >= 0.99:
            return False
        if not getattr(self._skin, "has_idle_animation", True):
            return False
        return True

    def _sync_timer_state(self):
        if self._needs_tick():
            if not self._wave_timer.isActive():
                self._wave_timer.start()
        elif self._wave_timer.isActive():
            self._wave_timer.stop()

    def showEvent(self, event):
        self._hidden_by_event = False
        self._sync_timer_state()
        super().showEvent(event)

    def hideEvent(self, event):
        self._hidden_by_event = True
        self._sync_timer_state()
        super().hideEvent(event)

    def _on_wave_tick(self):
        if self._paused or not self.isVisible():
            return
        self._wave_offset = (self._wave_offset + self._wave_step) % self._wave_period
        diff = self._progress - self._display_progress
        if abs(diff) <= 0.15:
            self._display_progress = self._progress
        else:
            self._display_progress += diff * 0.22
        self.update()
        if not self._needs_tick() and self._wave_timer.isActive():
            self._wave_timer.stop()

    def pause_animation(self):
        self._paused = True
        if self._wave_timer.isActive():
            self._wave_timer.stop()

    def resume_animation(self):
        self._paused = False
        self._sync_timer_state()

    def stop_animation(self):
        self._paused = True
        self._wave_timer.stop()

    def set_skin(self, skin_id: Optional[str]):
        """切换悬浮球皮肤"""
        skin = get_skin(skin_id)
        self._skin = skin
        self._skin_id = skin.metadata.id
        self._sync_timer_state()
        self.update()

    def get_skin_id(self) -> str:
        return self._skin_id

    def set_hovered(self, hovered: bool):
        if self._hovered != hovered:
            self._hovered = hovered
            self.update()

    def set_pressed(self, pressed: bool):
        if self._pressed != pressed:
            self._pressed = pressed
            self.update()

    def set_dock_state(self, edge: Optional[str], is_tucked: bool):
        if self._docked_edge != edge or self._is_tucked != is_tucked:
            self._docked_edge = edge
            self._is_tucked = is_tucked
            self._sync_timer_state()
            self.update()

    def get_dock_morph(self) -> float:
        return self._dock_morph

    def set_dock_morph(self, value: float):
        clamped = max(0.0, min(1.0, float(value)))
        if clamped != self._dock_morph:
            self._dock_morph = clamped
            self._sync_timer_state()
            self.update()

    dock_morph = Property(float, get_dock_morph, set_dock_morph)

    def set_wifi_state(self, wifi_state: str, used_mb: float = 0.0, total_mb: float = 0.0):
        self._wifi_state = wifi_state or "已登录"
        self._used_mb = float(used_mb or 0.0)
        self._total_mb = float(total_mb or 0.0)
        self.update()

    def get_progress(self):
        return self._progress

    def set_progress(self, value):
        clamped = max(0.0, min(float(value), 100.0))
        self._progress = clamped
        if self._paused or not self.isVisible():
            self._display_progress = clamped
        self._sync_timer_state()
        self.update()

    progress = Property(float, get_progress, set_progress)

    def get_wave_offset(self):
        return self._wave_offset

    def set_wave_offset(self, value):
        self._wave_offset = float(value) % self._wave_period
        if self.isVisible():
            self.update()

    wave_offset = Property(float, get_wave_offset, set_wave_offset)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)

        ctx = SkinRenderContext(
            width=self.width(),
            height=self.height(),
            margin=self.visual_margin(),
            progress=self._display_progress,
            wave_offset=self._wave_offset,
            anim_time=time.monotonic() - self._start_ts,
            hovered=self._hovered,
            pressed=self._pressed,
            docked_edge=self._docked_edge,
            is_tucked=self._is_tucked,
            dock_morph=self._dock_morph,
            wifi_state=self._wifi_state,
            used_mb=self._used_mb,
            total_mb=self._total_mb,
            dark_theme=self._dark_theme,
        )

        t = self._dock_morph
        if t <= 0.01:
            self._skin.paint(painter, ctx)
            return

        bar_rect = compute_docked_bar_rect(self.width(), self.height(), ctx.margin, self._docked_edge)
        if t >= 0.99:
            self._skin.paint_docked_bar(painter, bar_rect, self._docked_edge, ctx)
            return

        # 形变过渡帧：球体平滑收缩并交叉淡化为垂直/水平条状
        ball_rect = ctx.ball_rect
        cur_rect = _lerp_rect(ball_rect, bar_rect, t)
        cur_r = _lerp(ball_rect.width() / 2.0, min(bar_rect.width(), bar_rect.height()) / 2.0, t)
        clip = QPainterPath()
        clip.addRoundedRect(cur_rect, cur_r, cur_r)

        painter.save()
        painter.setClipPath(clip)
        painter.setOpacity(max(0.0, 1.0 - t))
        self._skin.paint(painter, ctx)
        painter.restore()

        painter.save()
        painter.setOpacity(t)
        self._skin.paint_docked_bar(painter, cur_rect, self._docked_edge, ctx)
        painter.restore()

    def sizeHint(self):
        return QSize(self._base_size, self._base_size)
