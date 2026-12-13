"""琉璃水球皮肤：通透玻璃质感、双层动态波浪与悬停余量显示"""

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)

from .base import (
    BaseFloatSkin,
    SkinMetadata,
    SkinRenderContext,
    format_ball_label,
    format_remaining_quota,
    paint_ambient_shadow,
    paint_dual_waves,
    status_palette,
)


class CrystalSkin(BaseFloatSkin):
    """默认升级版琉璃水球皮肤"""

    metadata = SkinMetadata(
        id="crystal",
        name="琉璃水球",
        description="通透玻璃质感外框搭配双层动态水波，随剩余流量柔和渐变",
    )

    def paint(self, painter: QPainter, ctx: SkinRenderContext):
        rect = ctx.ball_rect
        d = rect.width()
        cx, cy = rect.center().x(), rect.center().y()
        light_c, dark_c, crest_c = status_palette(ctx.progress, ctx.wifi_state)

        # 1. 柔和外投影与悬停光晕
        paint_ambient_shadow(painter, rect, light_c, hovered=ctx.hovered)

        # 2. 深邃玻璃内腔底色（保证浅色/深色壁纸上文字均高对比可读）
        inner_rect = rect.adjusted(1.2, 1.2, -1.2, -1.2)
        bg_grad = QRadialGradient(cx, cy - d * 0.14, d * 0.62)
        if ctx.dark_theme:
            bg_grad.setColorAt(0.0, QColor(36, 48, 68, 238))
            bg_grad.setColorAt(0.75, QColor(20, 28, 44, 245))
            bg_grad.setColorAt(1.0, QColor(12, 18, 30, 252))
        else:
            bg_grad.setColorAt(0.0, QColor(42, 58, 82, 232))
            bg_grad.setColorAt(0.75, QColor(24, 36, 56, 242))
            bg_grad.setColorAt(1.0, QColor(15, 23, 42, 248))

        clip_path = QPainterPath()
        clip_path.addEllipse(inner_rect)

        painter.save()
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(bg_grad))
        painter.drawEllipse(inner_rect)
        painter.restore()

        # 3. 双层动态水波
        wave_amp = max(2.2, d * 0.052)
        wave_pct = (
            18.0 if ctx.wifi_state == "未登录"
            else 28.0 if ctx.wifi_state == "校外"
            else 76.0 if ctx.wifi_state == "代理在线"
            else ctx.progress
        )
        paint_dual_waves(
            painter=painter,
            rect=inner_rect,
            clip_path=clip_path,
            progress=wave_pct,
            wave_offset=ctx.wave_offset,
            wave_amp=wave_amp,
            light_color=light_c,
            dark_color=dark_c,
            crest_color=crest_c,
        )

        # 4. 球体内壁暗角 + 顶部月牙玻璃高光 + 底部反光
        painter.save()
        painter.setClipPath(clip_path)

        vignette = QRadialGradient(cx, cy, d * 0.52)
        vignette.setColorAt(0.68, QColor(0, 0, 0, 0))
        vignette.setColorAt(1.0, QColor(0, 0, 0, 72))
        painter.setPen(Qt.NoPen)
        painter.setBrush(QBrush(vignette))
        painter.drawEllipse(inner_rect)

        # 顶部偏左椭圆形琉璃高光
        spec_rect = QRectF(
            rect.left() + d * 0.16,
            rect.top() + d * 0.08,
            d * 0.56,
            d * 0.28,
        )
        spec_grad = QLinearGradient(spec_rect.topLeft(), spec_rect.bottomLeft())
        spec_grad.setColorAt(0.0, QColor(255, 255, 255, 118 if ctx.hovered else 92))
        spec_grad.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(QBrush(spec_grad))
        painter.drawEllipse(spec_rect)

        # 底部柔和回弹高光
        bounce_rect = QRectF(
            rect.left() + d * 0.24,
            rect.bottom() - d * 0.18,
            d * 0.52,
            d * 0.12,
        )
        bounce_grad = QLinearGradient(bounce_rect.topLeft(), bounce_rect.bottomLeft())
        bounce_grad.setColorAt(0.0, QColor(255, 255, 255, 0))
        bounce_grad.setColorAt(1.0, QColor(255, 255, 255, 48))
        painter.setBrush(QBrush(bounce_grad))
        painter.drawEllipse(bounce_rect)
        painter.restore()

        # 5. 金属玻璃外环描边
        painter.save()
        rim_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        if ctx.hovered:
            rim_grad.setColorAt(0.0, QColor(255, 255, 255, 235))
            rim_grad.setColorAt(0.5, crest_c)
            rim_grad.setColorAt(1.0, QColor(255, 255, 255, 140))
        else:
            rim_grad.setColorAt(0.0, QColor(255, 255, 255, 185))
            rim_grad.setColorAt(0.5, QColor(203, 213, 225, 95))
            rim_grad.setColorAt(1.0, QColor(255, 255, 255, 120))

        rim_pen = QPen(QBrush(rim_grad), max(1.4, d * 0.024))
        painter.setPen(rim_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(rect)
        painter.restore()

        # 6. 中心数值与悬停余量副标签
        label = format_ball_label(ctx.progress, ctx.wifi_state)
        sub_label = ""
        if ctx.hovered and not ctx.is_tucked:
            if ctx.wifi_state == "已登录":
                sub_label = format_remaining_quota(ctx.used_mb, ctx.total_mb) or "在线"
            elif ctx.wifi_state == "无限流":
                sub_label = "无限流"
            elif ctx.wifi_state == "代理在线":
                sub_label = "代理在线"
            else:
                sub_label = "点击刷新"

        painter.save()
        main_font = QFont(painter.font())
        main_font.setWeight(QFont.Bold)
        if label in ("离线", "校外"):
            main_font.setPointSizeF(max(9.0, d * 0.19))
        elif label == "VPN":
            main_font.setPointSizeF(max(9.0, d * 0.20))
        elif label == "∞":
            main_font.setPointSizeF(max(12.0, d * 0.30))
        else:
            main_font.setPointSizeF(max(10.0, d * 0.22))

        text_rect = rect.adjusted(0, -d * 0.07 if sub_label else 0, 0, -d * 0.07 if sub_label else 0)
        painter.setFont(main_font)
        # 阴影层保证极高辨识度
        painter.setPen(QColor(0, 0, 0, 125))
        painter.drawText(text_rect.translated(0, 1.2), Qt.AlignCenter, label)
        painter.setPen(QColor(255, 255, 255, 248))
        painter.drawText(text_rect, Qt.AlignCenter, label)

        if sub_label:
            sub_font = QFont(main_font)
            sub_font.setWeight(QFont.DemiBold)
            sub_font.setPointSizeF(max(7.0, d * 0.11))
            painter.setFont(sub_font)
            sub_rect = QRectF(rect.left(), cy + d * 0.11, d, d * 0.24)
            painter.setPen(QColor(0, 0, 0, 120))
            painter.drawText(sub_rect.translated(0, 1.0), Qt.AlignCenter, sub_label)
            painter.setPen(QColor(241, 245, 249, 235))
            painter.drawText(sub_rect, Qt.AlignCenter, sub_label)
        painter.restore()
