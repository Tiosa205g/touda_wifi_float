"""奶蛙皮肤：基于原版奶蛙认真倾听动图，静置认真倾听、悬停播放动画，圆肚实时叠加流量波浪"""

from pathlib import Path
from typing import Optional

from PySide6.QtCore import Qt, QPointF, QRect, QRectF
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QImageReader,
    QPainter,
    QPainterPath,
    QRadialGradient,
)

from .base import (
    BaseFloatSkin,
    SkinMetadata,
    SkinRenderContext,
    format_ball_label,
    format_remaining_quota,
    paint_default_docked_bar,
    paint_dual_waves,
    status_palette,
)

# 180x180 动图全帧内容并集裁剪区域（union bbox: 49,26 -> 137,170）
_SPRITE_CROP = QRectF(45.0, 22.0, 96.0, 152.0)
_SPRITE_CROP_INT = QRect(45, 22, 96, 152)


def _resolve_gif_path() -> Optional[Path]:
    candidates = [
        Path.cwd() / "res" / "assets" / "naiwa_listen.gif",
        Path(__file__).resolve().parents[2] / "res" / "assets" / "naiwa_listen.gif",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


class _FrameEntry:
    __slots__ = (
        "image",
        "belly_rect",
        "belly_aligned",
        "cropped_mask",
        "belly_cx",
        "belly_cy",
        "delay_sec",
    )

    def __init__(
        self,
        image: QImage,
        cropped_mask: QImage,
        belly_aligned: QRect,
        belly_rect: QRectF,
        belly_cx: float,
        belly_cy: float,
        delay_sec: float,
    ):
        self.image = image
        self.cropped_mask = cropped_mask
        self.belly_aligned = belly_aligned
        self.belly_rect = belly_rect
        self.belly_cx = belly_cx
        self.belly_cy = belly_cy
        self.delay_sec = delay_sec


def _build_belly_mask(img: QImage, frame_idx: int) -> tuple[QImage, QRect, QRectF, float, float]:
    """提取下腹浅米色圆肚区域的紧致透明遮罩（仅按扫描 ROI 分配临时缓冲并紧致裁剪，消除全图遮罩内存占用）"""
    w, h = img.width(), img.height()
    if frame_idx == 0:
        # 第0帧侧身认真倾听：腹区偏左且带暖色调，收窄扫描范围防止溢出到黄色侧腰
        x0, x1 = int(w * 0.30), int(w * 0.50)
        y0, y1 = int(h * 0.37), int(h * 0.64)
        max_sat, min_val = 172, 145
    else:
        x0, x1 = int(w * 0.24), int(w * 0.72)
        y0, y1 = int(h * 0.38), int(h * 0.78)
        max_sat, min_val = 130, 115

    roi_w = max(1, x1 - x0)
    roi_h = max(1, y1 - y0)
    roi_mask = QImage(roi_w, roi_h, QImage.Format_ARGB32)
    roi_mask.fill(Qt.transparent)

    sum_x = 0.0
    sum_y = 0.0
    count = 0
    min_bx, min_by = w, h
    max_bx, max_by = 0, 0

    src_stride = img.bytesPerLine()
    dst_stride = roi_mask.bytesPerLine()
    src_mv = memoryview(img.constBits())
    dst_mv = memoryview(roi_mask.bits())

    for y in range(y0, y1):
        row_src = y * src_stride
        row_dst = (y - y0) * dst_stride
        for x in range(x0, x1):
            off = row_src + (x << 2)
            a = src_mv[off + 3]
            if a < 40:
                continue
            b = src_mv[off]
            g = src_mv[off + 1]
            r = src_mv[off + 2]
            max_c = r if r >= g else g
            if b > max_c:
                max_c = b
            if max_c < min_val:
                continue
            min_c = r if r <= g else g
            if b < min_c:
                min_c = b
            if (max_c - min_c) * 255 <= max_sat * max_c:
                doff = row_dst + ((x - x0) << 2)
                dst_mv[doff] = 255
                dst_mv[doff + 1] = 255
                dst_mv[doff + 2] = 255
                dst_mv[doff + 3] = a
                sum_x += x
                sum_y += y
                count += 1
                if x < min_bx:
                    min_bx = x
                if x > max_bx:
                    max_bx = x
                if y < min_by:
                    min_by = y
                if y > max_by:
                    max_by = y

    if count == 0:
        fallback = QRectF(w * 0.34, h * 0.42, w * 0.28, h * 0.28)
        aligned = fallback.toAlignedRect().intersected(img.rect())
        if aligned.isEmpty():
            aligned = QRect(0, 0, min(16, w), min(16, h))
        empty_mask = QImage(aligned.size(), QImage.Format_ARGB32)
        empty_mask.fill(Qt.transparent)
        return empty_mask, aligned, fallback, fallback.center().x(), fallback.center().y()

    cx = sum_x / count
    cy = sum_y / count
    rect = QRectF(
        float(min_bx),
        float(min_by),
        max(12.0, float(max_bx - min_bx + 1)),
        max(12.0, float(max_by - min_by + 1)),
    )
    aligned = rect.toAlignedRect().intersected(img.rect())
    if aligned.isEmpty():
        aligned = QRect(0, 0, min(16, w), min(16, h))
    # 将局部 ROI 遮罩精确复制到 aligned 坐标尺寸
    cropped = QImage(aligned.size(), QImage.Format_ARGB32)
    cropped.fill(Qt.transparent)
    src_in_roi = QRect(
        max(0, aligned.left() - x0),
        max(0, aligned.top() - y0),
        min(roi_w, aligned.right() - x0 + 1) - max(0, aligned.left() - x0),
        min(roi_h, aligned.bottom() - y0 + 1) - max(0, aligned.top() - y0),
    )
    if not src_in_roi.isEmpty():
        dst_x = max(0, x0 - aligned.left())
        dst_y = max(0, y0 - aligned.top())
        p = QPainter(cropped)
        p.drawImage(dst_x, dst_y, roi_mask, src_in_roi.x(), src_in_roi.y(), src_in_roi.width(), src_in_roi.height())
        p.end()
    return cropped, aligned, rect, cx, cy


class NaiwaSkin(BaseFloatSkin):
    """原版奶蛙认真倾听动图皮肤（默认静置倾听，鼠标移入播放动图）"""

    metadata = SkinMetadata(
        id="naiwa",
        name="奶蛙",
        description="奶蛙认真倾听动图，鼠标悬停播放动画，圆肚显示流量波浪，贴边变为条状",
    )

    def __init__(self):
        self._frames: list[_FrameEntry] = []
        self._total_duration: float = 0.0
        self._loaded = False
        self._hover_active = False
        self._hover_start_time = 0.0
        self._scratch_wave: Optional[QImage] = None

    def release_resources(self):
        """切换离开奶蛙皮肤时释放已解码的 GIF 帧与离屏波浪缓冲"""
        self._frames.clear()
        self._total_duration = 0.0
        self._loaded = False
        self._hover_active = False
        self._scratch_wave = None

    def _ensure_loaded(self):
        if self._loaded:
            return
        self._loaded = True
        gif_path = _resolve_gif_path()
        if gif_path is None:
            return

        reader = QImageReader(str(gif_path))
        if not reader.canRead():
            return

        total = 0.0
        count = reader.imageCount()
        for idx in range(max(1, count)):
            delay_ms = reader.nextImageDelay()
            img = reader.read()
            if img.isNull():
                break
            argb = img.convertToFormat(QImage.Format_ARGB32)
            cropped_mask, aligned, rect, cx, cy = _build_belly_mask(argb, idx)
            # 裁剪至有效内容区 (96x152)，剔除四周透明留白以降低 ~55% 像素内存占用
            cropped_img = argb.copy(_SPRITE_CROP_INT)
            delay_sec = max(0.04, (delay_ms if delay_ms > 0 else 90) / 1000.0)
            self._frames.append(_FrameEntry(cropped_img, cropped_mask, aligned, rect, cx, cy, delay_sec))
            total += delay_sec
        self._total_duration = total

    def _pick_frame(self, ctx: SkinRenderContext) -> Optional[_FrameEntry]:
        self._ensure_loaded()
        if not self._frames:
            return None

        # 仅当鼠标悬停在悬浮球上时播放动图；未悬停时停留在第 0 帧“认真倾听”姿态
        if not ctx.hovered:
            self._hover_active = False
            return self._frames[0]

        if not self._hover_active:
            self._hover_active = True
            self._hover_start_time = ctx.anim_time

        if self._total_duration <= 0.0:
            return self._frames[0]

        elapsed = max(0.0, ctx.anim_time - self._hover_start_time)
        t = elapsed % self._total_duration
        acc = 0.0
        for f in self._frames:
            acc += f.delay_sec
            if t <= acc:
                return f
        return self._frames[-1]

    def paint(self, painter: QPainter, ctx: SkinRenderContext):
        frame = self._pick_frame(ctx)
        light_c, dark_c, crest_c = status_palette(ctx.progress, ctx.wifi_state)

        w, h = float(ctx.width), float(ctx.height)
        cx = w / 2.0
        bottom_y = h - 4.0

        # 1. 脚底柔和接地阴影 + 悬停暖黄氛围光
        painter.save()
        shadow = QRadialGradient(cx, bottom_y - 2.0, w * 0.28)
        shadow.setColorAt(0.0, QColor(0, 0, 0, 75))
        shadow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(shadow)
        painter.drawEllipse(QPointF(cx, bottom_y - 2.0), w * 0.26, max(4.0, h * 0.055))

        if ctx.hovered:
            halo_r = min(w, h) * 0.48
            halo = QRadialGradient(cx, h * 0.5, halo_r)
            halo.setColorAt(0.2, QColor(250, 204, 21, 95))
            halo.setColorAt(1.0, QColor(250, 204, 21, 0))
            painter.setBrush(halo)
            painter.drawEllipse(QPointF(cx, h * 0.5), halo_r, halo_r)
        painter.restore()

        if frame is None:
            return

        # 2. 仅在圆肚局部区域（约 36x48 px）离屏绘制波浪并裁切遮罩，免去全图 180x180 双缓冲拷贝
        src = frame.image
        ba = frame.belly_aligned
        if self._scratch_wave is None or self._scratch_wave.size() != ba.size():
            self._scratch_wave = QImage(ba.size(), QImage.Format_ARGB32)

        wave_buf = self._scratch_wave
        wave_buf.fill(Qt.transparent)
        wp = QPainter(wave_buf)
        wp.setRenderHint(QPainter.Antialiasing, True)
        local_belly = QRectF(
            frame.belly_rect.left() - ba.left(),
            frame.belly_rect.top() - ba.top(),
            frame.belly_rect.width(),
            frame.belly_rect.height(),
        )
        bclip = QPainterPath()
        bclip.addRect(local_belly)
        wl = QColor(light_c)
        wl.setAlpha(155)
        wd = QColor(dark_c)
        wd.setAlpha(185)
        wc = QColor(crest_c)
        wc.setAlpha(210)
        wave_pct = (
            14.0 if ctx.wifi_state == "未登录"
            else 28.0 if ctx.wifi_state == "校外"
            else 76.0 if ctx.wifi_state == "代理在线"
            else (100.0 if ctx.wifi_state == "无限流" else ctx.progress)
        )
        paint_dual_waves(
            painter=wp,
            rect=local_belly,
            clip_path=bclip,
            progress=wave_pct,
            wave_offset=ctx.wave_offset * 1.1,
            wave_amp=2.6,
            light_color=wl,
            dark_color=wd,
            crest_color=wc,
            back_alpha=85,
        )
        wp.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        wp.drawImage(0, 0, frame.cropped_mask)
        wp.end()

        # 3. 按原图比例居中绘制动图帧，再将圆肚波浪精准叠加到对应位置
        target_h = max(24.0, h - 8.0)
        target_w = target_h * (_SPRITE_CROP.width() / _SPRITE_CROP.height())
        dst = QRectF(cx - target_w / 2.0, 3.0, target_w, target_h)
        base_opacity = 0.86 if ctx.wifi_state == "未登录" else 1.0
        painter.save()
        if base_opacity < 1.0:
            painter.setOpacity(base_opacity)
        painter.drawImage(dst, src)

        sx = target_w / _SPRITE_CROP.width()
        sy = target_h / _SPRITE_CROP.height()
        belly_dst = QRectF(
            dst.left() + (ba.left() - _SPRITE_CROP.left()) * sx,
            dst.top() + (ba.top() - _SPRITE_CROP.top()) * sy,
            ba.width() * sx,
            ba.height() * sy,
        )
        painter.setOpacity(0.76 * base_opacity)
        painter.drawImage(belly_dst, wave_buf)
        painter.restore()

        # 4. 在圆肚皮中心绘制清晰读数
        label = format_ball_label(ctx.progress, ctx.wifi_state)
        rel_cx = (frame.belly_cx - _SPRITE_CROP.left()) / _SPRITE_CROP.width()
        rel_cy = (frame.belly_cy + 2.0 - _SPRITE_CROP.top()) / _SPRITE_CROP.height()
        text_w = target_w * 0.42
        text_h = target_h * 0.22
        text_rect = QRectF(
            dst.left() + dst.width() * rel_cx - text_w / 2.0,
            dst.top() + dst.height() * rel_cy - text_h / 2.0,
            text_w,
            text_h,
        )

        painter.save()
        font = QFont(painter.font())
        font.setWeight(QFont.Bold)
        font.setPointSizeF(
            max(7.5, h * (0.105 if label == "∞" else (0.080 if label in ("离线", "校外") else (0.082 if label == "VPN" else 0.088))))
        )
        painter.setFont(font)
        for dx, dy in ((-0.8, 0.0), (0.8, 0.0), (0.0, -0.8), (0.0, 0.8)):
            painter.setPen(QColor(255, 250, 235, 225))
            painter.drawText(text_rect.translated(dx, dy), Qt.AlignCenter, label)
        painter.setPen(QColor(46, 34, 18))
        painter.drawText(text_rect, Qt.AlignCenter, label)

        # 悬停时在脚底上方显示精简剩余流量提示胶囊
        if ctx.hovered and not ctx.is_tucked:
            sub = ""
            if ctx.wifi_state == "已登录":
                sub = format_remaining_quota(ctx.used_mb, ctx.total_mb) or "在线"
            elif ctx.wifi_state == "无限流":
                sub = "无限流"
            elif ctx.wifi_state == "代理在线":
                sub = "代理在线"
            else:
                sub = "点击刷新"
            if sub:
                pill_w = max(w * 0.50, 44.0)
                pill_h = max(h * 0.16, 15.0)
                pill_rect = QRectF(cx - pill_w / 2.0, h - pill_h - 1.5, pill_w, pill_h)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(24, 24, 27, 200))
                painter.drawRoundedRect(pill_rect, pill_h / 2.0, pill_h / 2.0)
                sub_font = QFont(font)
                sub_font.setWeight(QFont.DemiBold)
                sub_font.setPointSizeF(max(6.5, pill_h * 0.52))
                painter.setFont(sub_font)
                painter.setPen(QColor(255, 250, 235))
                painter.drawText(pill_rect, Qt.AlignCenter, sub)
        painter.restore()

    def paint_docked_bar(
        self,
        painter: QPainter,
        bar_rect: QRectF,
        edge: Optional[str],
        ctx: SkinRenderContext,
    ):
        """奶蛙专属贴边条状胶囊"""
        light_c, dark_c, _ = status_palette(ctx.progress, ctx.wifi_state)
        paint_default_docked_bar(
            painter,
            bar_rect,
            edge,
            ctx,
            bg_color=QColor(242, 198, 56, 245),
            border_color=QColor(186, 134, 22, 220),
            fill_override=(
                QColor(light_c.red(), light_c.green(), light_c.blue(), 235),
                QColor(dark_c.red(), dark_c.green(), dark_c.blue(), 245),
            ),
        )
