import math
from PySide6.QtCore import Qt, QRectF, Property, QSize, QTimer
from PySide6.QtGui import (
    QPainter, QPainterPath, QColor, QBrush, QPen,
    QLinearGradient, QRadialGradient,
)
from PySide6.QtWidgets import QWidget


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
    ):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TranslucentBackground)  # 阻止默认 widget 背景绘制
        scale = x / 200
        self._progress = 0.0
        self._wave_offset = 0.0
        self._wave_height = 10 * scale
        self._wave_speed = float(speed)
        self._border_pen = QPen(border_color)
        self._background_brush = QBrush(background_color)
        self._paused = False

        # 缓存与尺寸/进度绑定的绘制对象，避免每帧重复构造
        self._diameter = 0.0
        self._rect = QRectF()
        self._clip_path = QPainterPath()
        self._highlight_brush = QBrush()
        self._water_brush = QBrush()
        self._text_font = self.font()
        self._wave_period = 1.0
        self._wave_step = 2.0

        self.setFixedSize(x, x)
        self._rebuild_geometry_cache()
        self._rebuild_progress_cache()

        self._wave_timer = QTimer(self)
        self._wave_timer.setInterval(self._FRAME_INTERVAL_MS)
        self._wave_timer.timeout.connect(self._on_wave_tick)
        self._wave_timer.start()

    def _rebuild_geometry_cache(self):
        w, h = self.width(), self.height()
        diameter = max(1.0, min(w, h) - 10)
        self._diameter = diameter
        self._rect = QRectF(5, 5, diameter, diameter)

        clip = QPainterPath()
        clip.addEllipse(self._rect)
        self._clip_path = clip

        highlight = QRadialGradient(
            diameter / 2, diameter / 2, diameter / 2,
            diameter / 4, diameter / 4,
        )
        highlight.setColorAt(0, QColor(255, 255, 255, 80))
        highlight.setColorAt(1, QColor(255, 255, 255, 0))
        self._highlight_brush = QBrush(highlight)

        font = self.font()
        font.setPointSize(max(1, int(w / 10)))
        self._text_font = font

        wave_width = diameter / 2
        self._wave_period = max(1.0, 2.0 * wave_width)
        # 匹配原 QPropertyAnimation 速度量级：约 56 像素/秒 × speed
        self._wave_step = (0.056 * self._FRAME_INTERVAL_MS) * self._wave_speed

    def _rebuild_progress_cache(self):
        water_color = self.get_color_by_progress(self._progress / 100.0)
        gradient = QLinearGradient(0, 0, 0, self.height())
        gradient.setColorAt(0, water_color.lighter(120))
        gradient.setColorAt(0.5, water_color)
        gradient.setColorAt(1, water_color.darker(120))
        self._water_brush = QBrush(gradient)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rebuild_geometry_cache()
        self._rebuild_progress_cache()

    def _on_wave_tick(self):
        if self._paused or not self.isVisible():
            return
        self._wave_offset = (self._wave_offset + self._wave_step) % self._wave_period
        self.update()

    def pause_animation(self):
        self._paused = True
        if self._wave_timer.isActive():
            self._wave_timer.stop()

    def resume_animation(self):
        self._paused = False
        if not self._wave_timer.isActive():
            self._wave_timer.start()

    def stop_animation(self):
        self._paused = True
        self._wave_timer.stop()

    def get_color_by_progress(self, percent):
        start = (76, 175, 80)
        end = (244, 67, 54)
        r = start[0] + (end[0] - start[0]) * (1 - percent)
        g = start[1] + (end[1] - start[1]) * (1 - percent)
        b = start[2] + (end[2] - start[2]) * (1 - percent)
        return QColor(int(r), int(g), int(b))

    def get_progress(self):
        return self._progress

    def set_progress(self, value):
        clamped = max(0.0, min(float(value), 100.0))
        if clamped != self._progress:
            self._progress = clamped
            self._rebuild_progress_cache()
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
        painter.setRenderHint(QPainter.Antialiasing)

        rect = self._rect
        diameter = self._diameter
        w, h = self.width(), self.height()

        painter.setPen(self._border_pen)
        painter.setBrush(self._background_brush)
        painter.drawEllipse(rect)

        water_height = (self._progress / 100.0) * diameter
        water_level = diameter - water_height + 5.0

        wave_path = QPainterPath()
        wave_path.moveTo(0, water_level)

        wave_width = diameter / 2.0
        phase_scale = math.pi / wave_width
        wave_density = 5
        offset = self._wave_offset
        amp = self._wave_height
        for x in range(0, w + wave_density, wave_density):
            y = math.sin((x + offset) * phase_scale) * amp
            wave_path.lineTo(x, water_level + y)

        wave_path.lineTo(w, h)
        wave_path.lineTo(0, h)
        wave_path.closeSubpath()

        painter.setClipPath(self._clip_path)

        painter.setPen(Qt.NoPen)
        painter.setBrush(self._water_brush)
        painter.drawPath(wave_path)

        painter.setBrush(self._highlight_brush)
        painter.drawEllipse(rect)

        painter.setPen(Qt.white)
        painter.setFont(self._text_font)
        painter.drawText(rect, Qt.AlignCenter, f"{int(self._progress)}%")

    def sizeHint(self):
        return QSize(200, 200)
