"""悬浮球皮肤基础定义与共用矢量绘制辅助工具"""

import math
from dataclasses import dataclass
from typing import Optional

from PySide6.QtCore import Qt, QRectF
from PySide6.QtGui import (
    QBrush,
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)


@dataclass(frozen=True)
class SkinMetadata:
    """皮肤元信息"""

    id: str
    name: str
    description: str
    author: str = "Touda"
    is_custom: bool = False


@dataclass
class SkinRenderContext:
    """单帧绘制上下文，由 WaterBall 传入各皮肤实现"""

    width: int
    height: int
    margin: float
    progress: float
    wave_offset: float
    anim_time: float
    hovered: bool = False
    pressed: bool = False
    docked_edge: Optional[str] = None
    is_tucked: bool = False
    dock_morph: float = 0.0  # 0.0=完整球体, 1.0=贴边条状
    wifi_state: str = "已登录"
    used_mb: float = 0.0
    total_mb: float = 0.0
    dark_theme: bool = False

    @property
    def ball_rect(self) -> QRectF:
        """主体圆形区域（已扣除阴影留白 margin）"""
        diameter = max(1.0, min(self.width, self.height) - 2.0 * self.margin)
        dx = (self.width - diameter) / 2.0
        dy = (self.height - diameter) / 2.0
        return QRectF(dx, dy, diameter, diameter)


def format_remaining_quota(used_mb: float, total_mb: float) -> str:
    """将剩余流量格式化为简洁短文本，如 '余12.3G' 或 '余512M'"""
    if total_mb <= 0:
        return ""
    rem = max(0.0, total_mb - used_mb)
    if rem >= 1024.0:
        return f"余{rem / 1024.0:.1f}G"
    return f"余{rem:.0f}M"


def format_ball_label(progress: float, wifi_state: str) -> str:
    """根据登录状态与进度返回悬浮球主标签"""
    if wifi_state == "未登录":
        return "离线"
    if wifi_state == "校外":
        return "校外"
    if wifi_state == "代理在线":
        return "VPN"
    if wifi_state == "无限流":
        return "∞"
    return f"{int(round(max(0.0, min(100.0, progress))))}%"


def status_palette(progress: float, wifi_state: str) -> tuple[QColor, QColor, QColor]:
    """返回和谐的三色调色板 (主色浅, 主色深, 亮部高光)"""
    if wifi_state == "未登录":
        return (
            QColor(148, 163, 184),
            QColor(71, 85, 105),
            QColor(203, 213, 225),
        )
    if wifi_state == "校外":
        return (
            QColor(125, 160, 202),
            QColor(71, 95, 130),
            QColor(191, 219, 254),
        )
    if wifi_state == "代理在线":
        return (
            QColor(56, 189, 248),
            QColor(37, 99, 235),
            QColor(186, 230, 253),
        )
    if wifi_state == "无限流":
        return (
            QColor(34, 211, 238),
            QColor(37, 99, 235),
            QColor(165, 243, 252),
        )

    p = max(0.0, min(100.0, progress))
    if p >= 60.0:
        return (
            QColor(52, 211, 153),
            QColor(5, 150, 105),
            QColor(167, 243, 208),
        )
    if p >= 25.0:
        return (
            QColor(251, 191, 36),
            QColor(217, 119, 6),
            QColor(253, 230, 138),
        )
    return (
        QColor(251, 113, 133),
        QColor(225, 29, 72),
        QColor(254, 205, 211),
    )


def paint_ambient_shadow(
    painter: QPainter,
    rect: QRectF,
    glow_color: QColor,
    hovered: bool = False,
    shadow_alpha: int = 85,
):
    """在圆形主体外围绘制柔和投影与悬停环境光"""
    center = rect.center()
    radius = rect.width() / 2.0
    spread = max(4.0, rect.width() * 0.11)
    shadow_r = radius + spread

    shadow = QRadialGradient(center.x(), center.y() + 1.5, shadow_r)
    shadow.setColorAt(0.0, QColor(0, 0, 0, shadow_alpha))
    shadow.setColorAt(0.72, QColor(0, 0, 0, int(shadow_alpha * 0.45)))
    shadow.setColorAt(1.0, QColor(0, 0, 0, 0))

    painter.save()
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(shadow))
    painter.drawEllipse(center, shadow_r, shadow_r)

    if hovered:
        halo_r = radius + spread * 0.95
        halo = QRadialGradient(center.x(), center.y(), halo_r)
        c1 = QColor(glow_color)
        c1.setAlpha(105)
        c2 = QColor(glow_color)
        c2.setAlpha(0)
        halo.setColorAt(0.65, c1)
        halo.setColorAt(1.0, c2)
        painter.setBrush(QBrush(halo))
        painter.drawEllipse(center, halo_r, halo_r)
    painter.restore()


def build_wave_path(
    rect: QRectF,
    water_level: float,
    wave_offset: float,
    wave_amp: float,
    wavelength: float,
    phase_shift: float = 0.0,
    step: int = 3,
) -> tuple[QPainterPath, QPainterPath]:
    """构造填充波浪路径及波峰高光曲线"""
    left = rect.left()
    right = rect.right()
    bottom = rect.bottom()
    freq = (2.0 * math.pi) / max(1.0, wavelength)

    fill_path = QPainterPath()
    crest_path = QPainterPath()

    first_y = water_level + math.sin((0.0 + wave_offset) * freq + phase_shift) * wave_amp
    fill_path.moveTo(left - 2.0, bottom + 2.0)
    fill_path.lineTo(left - 2.0, first_y)
    crest_path.moveTo(left - 2.0, first_y)

    width_span = int(math.ceil(rect.width())) + step + 4
    for dx in range(0, width_span, step):
        x = left - 2.0 + dx
        y = water_level + math.sin((dx + wave_offset) * freq + phase_shift) * wave_amp
        fill_path.lineTo(x, y)
        crest_path.lineTo(x, y)

    fill_path.lineTo(right + 2.0, bottom + 2.0)
    fill_path.closeSubpath()
    return fill_path, crest_path


def paint_dual_waves(
    painter: QPainter,
    rect: QRectF,
    clip_path: QPainterPath,
    progress: float,
    wave_offset: float,
    wave_amp: float,
    light_color: QColor,
    dark_color: QColor,
    crest_color: QColor,
    back_alpha: int = 105,
):
    """绘制双层交错正弦波浪（后层景深波 + 前层渐变波与波峰线）"""
    p = max(0.0, min(100.0, progress)) / 100.0
    diameter = rect.height()
    water_level = rect.bottom() - p * diameter

    # 接近 0% 或 100% 时适当收敛振幅，避免贴边波形失真
    edge_factor = min(1.0, min(p, 1.0 - p) * 6.0)
    effective_amp = wave_amp * (0.25 + 0.75 * edge_factor)

    painter.save()
    painter.setClipPath(clip_path)

    # 后层波浪（反向相位偏移，营造立体感）
    back_fill, _ = build_wave_path(
        rect,
        water_level - effective_amp * 0.25,
        wave_offset * 0.72,
        effective_amp * 0.85,
        diameter * 1.15,
        phase_shift=math.pi * 0.85,
    )
    back_c = QColor(light_color)
    back_c.setAlpha(back_alpha)
    painter.setPen(Qt.NoPen)
    painter.setBrush(QBrush(back_c))
    painter.drawPath(back_fill)

    # 前层主波浪
    front_fill, crest_path = build_wave_path(
        rect,
        water_level,
        wave_offset,
        effective_amp,
        diameter * 0.92,
        phase_shift=0.0,
    )
    grad = QLinearGradient(rect.left(), max(rect.top(), water_level - effective_amp), rect.left(), rect.bottom())
    grad.setColorAt(0.0, light_color)
    grad.setColorAt(1.0, dark_color)
    painter.setBrush(QBrush(grad))
    painter.drawPath(front_fill)

    # 波峰亮线（仅在可见水位区间绘制）
    if 0.02 < p < 0.98:
        crest_pen = QPen(crest_color, max(1.2, diameter * 0.018))
        crest_pen.setCapStyle(Qt.RoundCap)
        painter.setPen(crest_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawPath(crest_path)

    painter.restore()


def compute_docked_bar_rect(width: int, height: int, margin: float, edge: Optional[str]) -> QRectF:
    """计算在当前画布尺寸下贴边条状胶囊的目标矩形"""
    bar_thick = 12.0
    bar_len = 76.0
    if width <= 32 and height >= 60:
        # 已收缩为垂直条状窗口 (18 x 84)
        bx = 0.0 if edge == "left" else max(0.0, width - bar_thick)
        by = (height - min(bar_len, height - 4.0)) / 2.0
        return QRectF(bx, by, bar_thick, min(bar_len, height - 4.0))
    if height <= 32 and width >= 60:
        # 已收缩为水平条状窗口 (84 x 18)
        bx = (width - min(bar_len, width - 4.0)) / 2.0
        by = 0.0 if edge == "top" else max(0.0, height - bar_thick)
        return QRectF(bx, by, min(bar_len, width - 4.0), bar_thick)

    # 展开画布内（形变动画期间）：与收缩后的窗口屏幕位置像素对齐
    d = max(1.0, min(width, height) - 2.0 * margin)
    bx0 = (width - d) / 2.0
    by0 = (height - d) / 2.0
    len_clamped = min(bar_len, d - 8.0)
    if edge == "left":
        return QRectF(bx0, by0 + (d - len_clamped) / 2.0, bar_thick, len_clamped)
    if edge == "right":
        return QRectF(bx0 + d - bar_thick, by0 + (d - len_clamped) / 2.0, bar_thick, len_clamped)
    if edge == "top":
        return QRectF(bx0 + (d - len_clamped) / 2.0, by0, len_clamped, bar_thick)
    if edge == "bottom":
        return QRectF(bx0 + (d - len_clamped) / 2.0, by0 + d - bar_thick, len_clamped, bar_thick)
    return QRectF(bx0, by0 + (d - len_clamped) / 2.0, bar_thick, len_clamped)


def paint_default_docked_bar(
    painter: QPainter,
    bar_rect: QRectF,
    edge: Optional[str],
    ctx: SkinRenderContext,
    bg_color: Optional[QColor] = None,
    border_color: Optional[QColor] = None,
    fill_override: Optional[tuple[QColor, QColor]] = None,
):
    """绘制垂直/水平贴边胶囊条（带柔和阴影、进度填充条与高亮边缘）"""
    light_c, dark_c, crest_c = status_palette(ctx.progress, ctx.wifi_state)
    if fill_override is not None:
        light_c, dark_c = fill_override

    is_horizontal = bar_rect.width() > bar_rect.height()
    radius = min(bar_rect.width(), bar_rect.height()) / 2.0

    # 1. 柔和投影
    painter.save()
    for step, alpha in ((3.0, 26), (1.5, 42)):
        shadow_rect = bar_rect.adjusted(-step * 0.5, -step * 0.5, step * 0.8, step * 0.8)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(0, 0, 0, alpha))
        painter.drawRoundedRect(shadow_rect, radius + step * 0.5, radius + step * 0.5)

    # 2. 胶囊主体底色
    base_bg = bg_color or QColor(20, 29, 46, 238)
    rim_c = border_color or QColor(255, 255, 255, 165 if ctx.hovered else 115)
    clip = QPainterPath()
    clip.addRoundedRect(bar_rect, radius, radius)

    painter.setClipPath(clip)
    painter.setPen(Qt.NoPen)
    painter.setBrush(base_bg)
    painter.drawRoundedRect(bar_rect, radius, radius)

    # 3. 内嵌动态进度填充条
    pct = (
        1.0 if ctx.wifi_state == "无限流"
        else 0.78 if ctx.wifi_state == "代理在线"
        else 0.28 if ctx.wifi_state == "校外"
        else (0.18 if ctx.wifi_state == "未登录" else max(0.08, min(1.0, ctx.progress / 100.0)))
    )
    inset = 2.5
    inner = bar_rect.adjusted(inset, inset, -inset, -inset)
    if is_horizontal:
        fill_w = max(inner.height(), inner.width() * pct)
        fill_rect = QRectF(inner.left(), inner.top(), fill_w, inner.height())
        grad = QLinearGradient(fill_rect.topLeft(), fill_rect.topRight())
    else:
        fill_h = max(inner.width(), inner.height() * pct)
        fill_rect = QRectF(inner.left(), inner.bottom() - fill_h, inner.width(), fill_h)
        grad = QLinearGradient(fill_rect.bottomLeft(), fill_rect.topLeft())

    grad.setColorAt(0.0, dark_c)
    grad.setColorAt(1.0, light_c)
    inner_r = min(fill_rect.width(), fill_rect.height()) / 2.0
    painter.setBrush(QBrush(grad))
    painter.drawRoundedRect(fill_rect, inner_r, inner_r)

    # 顶部/内侧微弱高光
    painter.setBrush(QColor(255, 255, 255, 55))
    if is_horizontal:
        painter.drawRoundedRect(QRectF(inner.left(), inner.top(), inner.width(), inner.height() * 0.35), inner_r * 0.5, inner_r * 0.5)
    else:
        painter.drawRoundedRect(QRectF(inner.left(), inner.top(), inner.width() * 0.35, inner.height()), inner_r * 0.5, inner_r * 0.5)

    painter.restore()

    # 4. 精细外描边
    painter.save()
    painter.setPen(QPen(rim_c, 1.2))
    painter.setBrush(Qt.NoBrush)
    painter.drawRoundedRect(bar_rect, radius, radius)
    painter.restore()


class BaseFloatSkin:
    """悬浮球皮肤基类"""

    has_idle_animation: bool = True

    metadata = SkinMetadata(
        id="base",
        name="基础皮肤",
        description="悬浮球皮肤基类",
    )

    def paint(self, painter: QPainter, ctx: SkinRenderContext):
        raise NotImplementedError

    def paint_docked_bar(
        self,
        painter: QPainter,
        bar_rect: QRectF,
        edge: Optional[str],
        ctx: SkinRenderContext,
    ):
        """绘制贴边隐藏时的垂直/水平条状形态"""
        paint_default_docked_bar(painter, bar_rect, edge, ctx)

    def release_resources(self):
        """释放皮肤内部缓存的位图/帧资源（切换离开该皮肤时调用，后续绘制会自动按需重载）"""
        pass
