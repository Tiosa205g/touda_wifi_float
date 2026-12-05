from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QColor, QFont, QIcon
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CaptionLabel, ProgressBar, isDarkTheme, setFont

from src.touda import wifi


def _fmt_mib(mib: float) -> str:
    if mib >= 1024:
        return f"{mib / 1024.0:.2f} GiB"
    return f"{mib:.1f} MiB"


class ProfileCard(QWidget):
    """系统托盘菜单顶部账号与流量状态卡片"""

    def __init__(self, avatarPath: str, name: str, email: str, version: str, parent=None):
        super().__init__(parent=parent)
        self._state_kind = "muted"  # muted / success / info
        self.setFixedSize(324, 118)
        self.setStyleSheet("background: transparent;")

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 4, 28, 4)
        outer.setSpacing(0)

        self.cardBox = QWidget(self)
        self.cardBox.setObjectName("trayProfileCardBox")
        self.cardBox.setAttribute(Qt.WA_StyledBackground, True)
        cardLay = QVBoxLayout(self.cardBox)
        cardLay.setContentsMargins(12, 10, 12, 10)
        cardLay.setSpacing(8)

        # ── 上半区：图标 + 账号与状态 ──
        topRow = QHBoxLayout()
        topRow.setContentsMargins(0, 0, 0, 0)
        topRow.setSpacing(10)

        self.avatarBadge = QLabel(self.cardBox)
        self.avatarBadge.setObjectName("trayAvatarBadge")
        self.avatarBadge.setFixedSize(40, 40)
        self.avatarBadge.setAlignment(Qt.AlignCenter)
        pix = QIcon(avatarPath).pixmap(26, 26)
        if not pix.isNull():
            self.avatarBadge.setPixmap(pix)
        else:
            self.avatarBadge.setText("WiFi")
        topRow.addWidget(self.avatarBadge, 0, Qt.AlignVCenter)

        infoCol = QVBoxLayout()
        infoCol.setContentsMargins(0, 0, 0, 0)
        infoCol.setSpacing(2)

        nameRow = QHBoxLayout()
        nameRow.setContentsMargins(0, 0, 0, 0)
        nameRow.setSpacing(6)

        init_name = "未登录校园网" if name in ("", "<UNK>") else name
        self.nameLabel = BodyLabel(text=init_name, parent=self.cardBox)
        setFont(self.nameLabel, 13, QFont.Weight.Bold)
        self.statusPill = QLabel("未登录", self.cardBox)
        self.statusPill.setAlignment(Qt.AlignCenter)
        self.statusPill.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.statusPill.setFixedHeight(18)

        self.versionLabel = CaptionLabel(text=version, parent=self.cardBox)
        setFont(self.versionLabel, 11)

        nameRow.addWidget(self.nameLabel)
        nameRow.addWidget(self.statusPill)
        nameRow.addStretch(1)
        nameRow.addWidget(self.versionLabel)
        infoCol.addLayout(nameRow)

        init_email = "暂未连接到校园网" if "<UNK>" in email else email
        self.emailLabel = CaptionLabel(text=init_email, parent=self.cardBox)
        setFont(self.emailLabel, 11)
        infoCol.addWidget(self.emailLabel)

        topRow.addLayout(infoCol, 1)
        cardLay.addLayout(topRow)

        # ── 下半区：剩余流量进度条 + 流量文本 ──
        self.fluxBar = ProgressBar(self.cardBox)
        self.fluxBar.setUseAni(False)
        self.fluxBar.setRange(0, 100)
        self.fluxBar.setValue(0)
        self.fluxBar.setFixedHeight(4)
        cardLay.addWidget(self.fluxBar)

        self.fluxLabel = CaptionLabel(text="已用 0.0 MiB / 0.0 MiB", parent=self.cardBox)
        setFont(self.fluxLabel, 11)
        cardLay.addWidget(self.fluxLabel)

        outer.addWidget(self.cardBox)
        self.refresh_theme()

    def refresh_theme(self):
        dark = isDarkTheme()
        if dark:
            card_bg = "rgba(255, 255, 255, 0.06)"
            card_bd = "rgba(255, 255, 255, 0.10)"
            avatar_bg = "rgba(255, 255, 255, 0.90)"
            sub_color = QColor(176, 182, 190)
            pill_map = {
                "success": ("#6ccb5f", "rgba(108, 203, 95, 0.16)"),
                "info": ("#60cdff", "rgba(96, 205, 255, 0.16)"),
                "muted": ("#b0b0b0", "rgba(255, 255, 255, 0.10)"),
            }
        else:
            card_bg = "rgba(0, 103, 192, 0.045)"
            card_bd = "rgba(0, 103, 192, 0.12)"
            avatar_bg = "rgba(255, 255, 255, 0.95)"
            sub_color = QColor(96, 104, 114)
            pill_map = {
                "success": ("#0f7b0f", "rgba(15, 123, 15, 0.12)"),
                "info": ("#0067c0", "rgba(0, 103, 192, 0.12)"),
                "muted": ("#6b7280", "rgba(0, 0, 0, 0.07)"),
            }

        self.cardBox.setStyleSheet(
            f"#trayProfileCardBox {{ background: {card_bg}; border: 1px solid {card_bd}; border-radius: 10px; }}"
        )
        self.avatarBadge.setStyleSheet(
            f"#trayAvatarBadge {{ background: {avatar_bg}; border-radius: 20px; "
            f"border: 1px solid rgba(0, 0, 0, 0.08); }}"
        )
        fg, bg = pill_map.get(self._state_kind, pill_map["muted"])
        self.statusPill.setStyleSheet(
            f"QLabel {{ color: {fg}; background: {bg}; border-radius: 9px; "
            f"padding: 1px 7px; font-size: 10px; font-weight: 600; }}"
        )
        primary_color = QColor(243, 243, 243) if dark else QColor(26, 26, 26)
        self.nameLabel.setTextColor(primary_color, primary_color)
        self.emailLabel.setTextColor(sub_color, sub_color)
        self.versionLabel.setTextColor(sub_color, sub_color)
        self.fluxLabel.setTextColor(sub_color, sub_color)

    @Slot(wifi.state)
    def onUpdateState(self, state: wifi.state):
        """更新托盘卡片上的校园网账号、状态徽章与流量进度"""
        st = getattr(state, "state", "未登录")
        if st == "无限流":
            self._state_kind = "info"
            self.nameLabel.setText("无限流账号")
            self.statusPill.setText("无限流")
            self.emailLabel.setText("校园网不限流量模式")
            self.fluxBar.setValue(100)
            self.fluxLabel.setText("流量无上限 · 畅享校园网")
        elif st == "未登录":
            self._state_kind = "muted"
            self.nameLabel.setText("未登录校园网")
            self.statusPill.setText("离线")
            self.emailLabel.setText("点击「立即刷新」或检查账号设置")
            self.fluxBar.setValue(0)
            self.fluxLabel.setText("未获取到流量信息")
        else:
            self._state_kind = "success"
            uname = state.name if state.name and state.name != "<UNK>" else "校园网用户"
            self.nameLabel.setText(uname)
            self.statusPill.setText("在线")
            self.emailLabel.setText(f"{uname}@stu.edu.cn")
            total = float(state.total or 0.0)
            used = float(state.used or 0.0)
            pct = max(0, min(100, int(round((total - used) * 100.0 / total)))) if total > 0 else 100
            self.fluxBar.setValue(pct)
            if total > 0:
                rem = max(0.0, total - used)
                self.fluxLabel.setText(
                    f"剩余 {_fmt_mib(rem)} ({pct}%) · 已用 {_fmt_mib(used)} / {_fmt_mib(total)}"
                )
            else:
                self.fluxLabel.setText(f"已用 {_fmt_mib(used)}")
        self.refresh_theme()
