"""自定义图片皮肤：支持从 config/skins 或 res/skins 加载用户自定义头像皮肤"""

import os
from typing import Optional

from PySide6.QtCore import QSize, Qt, QRectF
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

from .base import (
    BaseFloatSkin,
    SkinMetadata,
    SkinRenderContext,
    format_ball_label,
    paint_ambient_shadow,
    status_palette,
)


class CustomImageSkin(BaseFloatSkin):
    """基于本地图片文件的圆形自定义皮肤"""

    has_idle_animation: bool = False
    _MAX_SOURCE_EDGE = 384

    def __init__(self, skin_id: str, name: str, image_path: str, description: str = ""):
        self.metadata = SkinMetadata(
            id=skin_id,
            name=name,
            description=description or f"自定义图片皮肤 ({name})",
            author="Custom",
            is_custom=True,
        )
        self._image_path = image_path
        try:
            self._image_mtime = os.stat(image_path).st_mtime_ns
        except OSError:
            self._image_mtime = 0
        self._src_pixmap: Optional[QPixmap] = None
        self._scaled_cache: dict[tuple[int, float], QPixmap] = {}

    def release_resources(self):
        """释放未使用的自定义皮肤源图与缩放缓存"""
        self._src_pixmap = None
        self._scaled_cache.clear()

    def _load_bounded_source(self) -> QPixmap:
        """读取源图并按最长边 <= 384px 缩放解码，避免 4K 原图常驻几十 MB 内存"""
        reader = QImageReader(self._image_path)
        reader.setAutoTransform(True)
        sz = reader.size()
        if sz.isValid() and (sz.width() > self._MAX_SOURCE_EDGE or sz.height() > self._MAX_SOURCE_EDGE):
            scaled_sz = sz.scaled(
                QSize(self._MAX_SOURCE_EDGE, self._MAX_SOURCE_EDGE),
                Qt.KeepAspectRatio,
            )
            reader.setScaledSize(scaled_sz)
        img = reader.read()
        if img.isNull():
            return QPixmap()
        return QPixmap.fromImage(img)

    def _get_scaled_pixmap(self, target_px: int, dpr: float) -> Optional[QPixmap]:
        if self._src_pixmap is None:
            self._src_pixmap = self._load_bounded_source()
        if self._src_pixmap.isNull():
            return None

        key = (target_px, round(dpr, 2))
        cached = self._scaled_cache.get(key)
        if cached is not None:
            return cached

        pixel_size = max(1, int(round(target_px * dpr)))
        scaled = self._src_pixmap.scaled(
            pixel_size,
            pixel_size,
            Qt.KeepAspectRatioByExpanding,
            Qt.SmoothTransformation,
        )
        scaled.setDevicePixelRatio(dpr)
        if len(self._scaled_cache) >= 4:
            self._scaled_cache.clear()
        self._scaled_cache[key] = scaled
        return scaled

    def paint(self, painter: QPainter, ctx: SkinRenderContext):
        rect = ctx.ball_rect
        d = rect.width()
        light_c, dark_c, crest_c = status_palette(ctx.progress, ctx.wifi_state)

        paint_ambient_shadow(painter, rect, light_c, hovered=ctx.hovered)

        inner_rect = rect.adjusted(2.0, 2.0, -2.0, -2.0)
        clip = QPainterPath()
        clip.addEllipse(inner_rect)

        painter.save()
        painter.setClipPath(clip)
        dpr = painter.device().devicePixelRatioF() if painter.device() else 1.0
        pm = self._get_scaled_pixmap(max(1, int(round(inner_rect.width()))), dpr)
        if pm is not None:
            # 居中裁剪绘制
            pm_w = pm.width() / dpr
            pm_h = pm.height() / dpr
            ox = inner_rect.center().x() - pm_w / 2.0
            oy = inner_rect.center().y() - pm_h / 2.0
            painter.drawPixmap(QRectF(ox, oy, pm_w, pm_h), pm, QRectF(pm.rect()))
        else:
            painter.fillRect(inner_rect, QColor(45, 55, 72))
        painter.restore()

        # 外圈进度环
        painter.save()
        ring_w = max(2.4, d * 0.044)
        ring_rect = rect.adjusted(ring_w * 0.5, ring_w * 0.5, -ring_w * 0.5, -ring_w * 0.5)
        painter.setPen(QPen(QColor(255, 255, 255, 110), ring_w))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(ring_rect)

        pct = (
            100.0 if ctx.wifi_state == "无限流"
            else 76.0 if ctx.wifi_state == "代理在线"
            else 28.0 if ctx.wifi_state == "校外"
            else (12.0 if ctx.wifi_state == "未登录" else ctx.progress)
        )
        grad = QLinearGradient(ring_rect.topLeft(), ring_rect.bottomRight())
        grad.setColorAt(0.0, light_c)
        grad.setColorAt(1.0, dark_c)
        arc_pen = QPen(QBrush(grad), ring_w)
        arc_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(arc_pen)
        painter.drawArc(ring_rect, 90 * 16, int(-max(0.0, min(100.0, pct)) * 3.6 * 16))
        painter.restore()

        # 底部胶囊标签
        label = format_ball_label(ctx.progress, ctx.wifi_state)
        pill_w = max(d * 0.46, 34.0)
        pill_h = max(d * 0.21, 16.0)
        pill_rect = QRectF(
            rect.center().x() - pill_w / 2.0,
            rect.bottom() - pill_h - d * 0.01,
            pill_w,
            pill_h,
        )
        painter.save()
        painter.setPen(QPen(QColor(255, 255, 255, 180), 1.0))
        painter.setBrush(QBrush(QColor(15, 23, 42, 195)))
        painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)

        font = QFont(painter.font())
        font.setWeight(QFont.Bold)
        font.setPointSizeF(max(7.5, pill_h * 0.52))
        painter.setFont(font)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(pill_rect, Qt.AlignCenter, label)
        painter.restore()
