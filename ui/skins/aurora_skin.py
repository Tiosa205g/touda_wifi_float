"""星环极光皮肤：深邃哑光核心、霓虹渐变进度圆环与流光粒子"""

import math

from PySide6.QtCore import Qt, QPointF, QRectF
from PySide6.QtGui import (
    QBrush,
    QColor,
    QConicalGradient,
    QFont,
    QPainter,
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
    status_palette,
)


class AuroraSkin(BaseFloatSkin):
    """极简星环极光皮肤"""

    metadata = SkinMetadata(
        id="aurora",
        name="星环极光",
        description="深邃哑光球体配霓虹流光圆环与呼吸光点，极简科技风格",
    )

    def paint(self, painter: QPainter, ctx: SkinRenderContext):
        rect = ctx.ball_rect
        d = rect.width()
        cx, cy = rect.center().x(), rect.center().y()
        r = d / 2.0
        light_c, dark_c, crest_c = status_palette(ctx.progress, ctx.wifi_state)

        # 1. 外投影与极光光晕
        paint_ambient_shadow(painter, rect, light_c, hovered=ctx.hovered, shadow_alpha=95)

        # 2. 深空哑光核心
        painter.save()
        core_grad = QRadialGradient(cx, cy - r * 0.22, r * 1.05)
        core_grad.setColorAt(0.0, QColor(34, 42, 62, 245))
        core_grad.setColorAt(0.7, QColor(17, 24, 39, 250))
        core_grad.setColorAt(1.0, QColor(9, 13, 22, 255))
        painter.setPen(QPen(QColor(255, 255, 255, 36), max(1.0, d * 0.014)))
        painter.setBrush(QBrush(core_grad))
        painter.drawEllipse(rect)

        # 3. 轨道与流光进度圆环
        ring_w = max(3.2, d * 0.062)
        inset = ring_w * 0.95
        ring_rect = rect.adjusted(inset, inset, -inset, -inset)

        track_pen = QPen(QColor(255, 255, 255, 28), ring_w)
        track_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(track_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(ring_rect)

        pct = (
            100.0 if ctx.wifi_state == "无限流"
            else 76.0 if ctx.wifi_state == "代理在线"
            else 28.0 if ctx.wifi_state == "校外"
            else (12.0 if ctx.wifi_state == "未登录" else ctx.progress)
        )
        clamped = max(0.0, min(100.0, pct))
        span_deg = -clamped * 3.6
        if abs(span_deg) > 0.5:
            conic = QConicalGradient(cx, cy, 90.0)
            conic.setColorAt(0.0, crest_c)
            conic.setColorAt(0.35, light_c)
            conic.setColorAt(0.7, dark_c)
            conic.setColorAt(1.0, crest_c)
            arc_pen = QPen(QBrush(conic), ring_w)
            arc_pen.setCapStyle(Qt.RoundCap)
            painter.setPen(arc_pen)
            painter.drawArc(ring_rect, 90 * 16, int(span_deg * 16))

            # 末端呼吸光点
            tip_rad = math.radians(90.0 + span_deg)
            ring_r = ring_rect.width() / 2.0
            tx = cx + math.cos(tip_rad) * ring_r
            ty = cy - math.sin(tip_rad) * ring_r
            pulse = 0.8 + 0.25 * math.sin(ctx.anim_time * 3.5)
            dot_r = ring_w * 0.85 * pulse
            dot_grad = QRadialGradient(tx, ty, dot_r * 1.8)
            dot_grad.setColorAt(0.0, QColor(255, 255, 255, 240))
            c_mid = QColor(crest_c)
            c_mid.setAlpha(180)
            c_end = QColor(crest_c)
            c_end.setAlpha(0)
            dot_grad.setColorAt(0.45, c_mid)
            dot_grad.setColorAt(1.0, c_end)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QBrush(dot_grad))
            painter.drawEllipse(QPointF(tx, ty), dot_r * 1.8, dot_r * 1.8)

        # 4. 中心文字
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
        elif ctx.wifi_state == "已登录":
            sub_label = "ONLINE"
        elif ctx.wifi_state == "代理在线":
            sub_label = "PROXY"

        main_font = QFont(painter.font())
        main_font.setWeight(QFont.Bold)
        main_font.setPointSizeF(
            max(9.0, d * (0.28 if label == "∞" else (0.18 if label in ("离线", "校外") else (0.19 if label == "VPN" else 0.21))))
        )
        painter.setFont(main_font)
        painter.setPen(QColor(248, 250, 252))
        text_rect = rect.adjusted(0, -d * 0.06 if sub_label else 0, 0, -d * 0.06 if sub_label else 0)
        painter.drawText(text_rect, Qt.AlignCenter, label)

        if sub_label:
            sub_font = QFont(main_font)
            sub_font.setWeight(QFont.Medium)
            sub_font.setPointSizeF(max(6.5, d * 0.095))
            painter.setFont(sub_font)
            sub_color = QColor(crest_c)
            sub_color.setAlpha(220)
            painter.setPen(sub_color)
            painter.drawText(QRectF(rect.left(), cy + d * 0.11, d, d * 0.22), Qt.AlignCenter, sub_label)

        painter.restore()
