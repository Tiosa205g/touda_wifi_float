import weakref

from PySide6.QtCore import Qt, Slot
from PySide6.QtGui import QColor, QFont, QIcon
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, CaptionLabel, ProgressBar, isDarkTheme, setFont

from src.touda import wifi
from src.traffic_monitor import TrafficSnapshot, format_speed


def _disconnect_profile_theme(cb):
    try:
        from qfluentwidgets.common.config import qconfig

        qconfig.themeChanged.disconnect(cb)
    except Exception:
        pass


def _connect_profile_theme(widget: QWidget):
    """弱引用监听 qconfig.themeChanged，使托盘卡片在主题切换时立即同步刷新。"""
    try:
        from qfluentwidgets.common.config import qconfig

        weak_w = weakref.ref(widget)

        def _cb(*_):
            obj = weak_w()
            if obj is None:
                _disconnect_profile_theme(_cb)
                return
            obj.refresh_theme()

        widget._theme_watch_cb = _cb
        qconfig.themeChanged.connect(_cb)
        widget.destroyed.connect(lambda *_: _disconnect_profile_theme(_cb))
    except Exception:
        pass


def _fmt_mib(mib: float) -> str:
    if mib >= 1024:
        return f"{mib / 1024.0:.2f} GiB"
    return f"{mib:.1f} MiB"


class ProfileCard(QWidget):
    """系统托盘菜单顶部账号与流量状态卡片"""

    def __init__(self, avatarPath: str, name: str, email: str, version: str, parent=None):
        super().__init__(parent=parent)
        self._state_kind = "muted"  # muted / success / info
        self._traffic_enabled = False
        self._has_proxy_traffic = False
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

        # ── 底部实时流量条（按需显示，开启代理插件时多展示一行代理速率） ──
        self.trafficBox = QWidget(self.cardBox)
        self.trafficBox.setObjectName("trayTrafficBox")
        self.trafficBox.setAttribute(Qt.WA_StyledBackground, True)
        trLay = QVBoxLayout(self.trafficBox)
        trLay.setContentsMargins(8, 5, 8, 5)
        trLay.setSpacing(2)

        self.sysTrafficLabel = CaptionLabel(text="实时  ↓ 0 B/s  ↑ 0 B/s", parent=self.trafficBox)
        setFont(self.sysTrafficLabel, 10)
        trLay.addWidget(self.sysTrafficLabel)

        self.proxyTrafficLabel = CaptionLabel(text="代理  ↓ 0 B/s  ↑ 0 B/s", parent=self.trafficBox)
        setFont(self.proxyTrafficLabel, 10)
        self.proxyTrafficLabel.setVisible(False)
        trLay.addWidget(self.proxyTrafficLabel)

        self.trafficBox.setVisible(False)
        cardLay.addWidget(self.trafficBox)

        outer.addWidget(self.cardBox)
        self.refresh_theme()
        _connect_profile_theme(self)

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

        tr_bg = "rgba(255, 255, 255, 0.06)" if dark else "rgba(0, 103, 192, 0.055)"
        tr_bd = "rgba(255, 255, 255, 0.08)" if dark else "rgba(0, 103, 192, 0.10)"
        self.trafficBox.setStyleSheet(
            f"#trayTrafficBox {{ background: {tr_bg}; border: 1px solid {tr_bd}; border-radius: 6px; }}"
        )
        sys_tc = QColor(203, 213, 225) if dark else QColor(30, 41, 59)
        proxy_tc = QColor(103, 232, 249) if dark else QColor(8, 145, 178)
        self.sysTrafficLabel.setTextColor(sys_tc, sys_tc)
        self.proxyTrafficLabel.setTextColor(proxy_tc, proxy_tc)

    def _sync_card_height(self) -> bool:
        if not self._traffic_enabled:
            target_h = 118
        elif self._has_proxy_traffic:
            target_h = 166
        else:
            target_h = 148
        if self.height() != target_h:
            self.setFixedSize(324, target_h)
            return True
        return False

    def onUpdateTraffic(self, snapshot: TrafficSnapshot | None, enabled: bool = True) -> bool:
        """更新托盘卡片实时流量行；返回卡片高度是否变化。"""
        self._traffic_enabled = bool(enabled)
        if not self._traffic_enabled:
            self._has_proxy_traffic = False
            self.trafficBox.setVisible(False)
            self.proxyTrafficLabel.setVisible(False)
            return self._sync_card_height()

        self.trafficBox.setVisible(True)
        if snapshot is None:
            self.sysTrafficLabel.setText("实时  ↓ 0 B/s  ↑ 0 B/s")
            self._has_proxy_traffic = False
            self.proxyTrafficLabel.setVisible(False)
            return self._sync_card_height()

        self.sysTrafficLabel.setText(
            f"实时  ↓ {format_speed(snapshot.system.down_bps, compact=True)}  "
            f"↑ {format_speed(snapshot.system.up_bps, compact=True)}"
        )
        proxy = snapshot.proxy
        if proxy is not None and proxy.enabled:
            self._has_proxy_traffic = True
            self.proxyTrafficLabel.setVisible(True)
            if proxy.running:
                self.proxyTrafficLabel.setText(
                    f"代理  ↓ {format_speed(proxy.proxy_down_bps, compact=True)}  "
                    f"↑ {format_speed(proxy.proxy_up_bps, compact=True)}"
                )
            else:
                self.proxyTrafficLabel.setText("代理  内核未运行")
        else:
            self._has_proxy_traffic = False
            self.proxyTrafficLabel.setVisible(False)
        return self._sync_card_height()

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
        elif st == "代理在线":
            self._state_kind = "info"
            self.nameLabel.setText("校外代理模式")
            self.statusPill.setText("代理在线")
            self.emailLabel.setText(state.name if state.name and state.name != "<UNK>" else "WebVPN 全局代理已生效")
            self.fluxBar.setValue(100)
            self.fluxLabel.setText("通过 WebVPN 代理访问校内资源")
        elif st == "校外":
            self._state_kind = "muted"
            self.nameLabel.setText("校外网络模式")
            self.statusPill.setText("校外")
            self.emailLabel.setText(state.name if state.name and state.name != "<UNK>" else "代理未接管或 TWFID 未就绪")
            self.fluxBar.setValue(0)
            self.fluxLabel.setText("开启 WebVPN 代理或使用快捷链接访问校内")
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

    def onUpdateProxyMode(self, proxy_status, *, network_mode: str = "auto", off_campus: bool = True):
        """非校园网态更新托盘卡片为校外代理摘要。"""
        if not off_campus:
            return
        if proxy_status is not None and getattr(proxy_status, "is_effective", False):
            self._state_kind = "info"
            self.nameLabel.setText("校外代理模式")
            self.statusPill.setText("代理在线")
            mode_lbl = getattr(proxy_status, "mode_label", "") or "校内+学术"
            takeover = getattr(proxy_status, "takeover_label", "") or "已接管"
            self.emailLabel.setText(f"{mode_lbl} · {takeover} · TWFID 有效")
            self.fluxBar.setValue(100)
            self.fluxLabel.setText("通过 WebVPN 代理访问校内与学术资源")
        else:
            self._state_kind = "muted"
            self.nameLabel.setText("校外代理模式" if network_mode == "proxy_only" else "校外网络环境")
            self.statusPill.setText("校外")
            if proxy_status is not None and getattr(proxy_status, "daemon_running", False):
                if not getattr(proxy_status, "twfid_valid", False):
                    self.emailLabel.setText("代理内核运行中 · WebVPN 尚未登录")
                else:
                    self.emailLabel.setText("代理内核运行中 · 未开启系统代理/TUN")
            else:
                self.emailLabel.setText("未检测到校园网 · 代理未就绪")
            self.fluxBar.setValue(0)
            self.fluxLabel.setText("双击悬浮球刷新 WebVPN 或开启代理插件")
        self.refresh_theme()
