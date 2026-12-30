# 切换静态IP插件 - 支持同网段IP扫描、手动设置、阿里云DDNS（内网IP）
import pluggy
import subprocess
import re
import ipaddress
import socket
import threading
import concurrent.futures
import ctypes
import sys
import tomlkit
import json
import time
import weakref
import urllib.parse
import hmac
import hashlib
import base64
from pathlib import Path
from datetime import datetime

from src.config import CfgParse
from src.logging_config import logger, is_source
from src.touda import run_bg

from plugin_sdk import PluginSDK, PluginMenu

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel,
    QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QWidget, QFrame, QSizePolicy,
    QScrollArea, QApplication,
)
from PySide6.QtCore import Qt, QThread, Signal, QObject, QTimer, QPoint, QRectF
from PySide6.QtGui import QFont, QColor, QMouseEvent, QPainter

from qfluentwidgets import (
    PushButton, PrimaryPushButton, ComboBox, LineEdit,
    PasswordLineEdit, StrongBodyLabel, BodyLabel, IconWidget, FluentIcon as FIF,
    InfoBar, CardWidget, InfoBarPosition, SpinBox, SwitchButton,
    CaptionLabel, ToolButton, ProgressBar, isDarkTheme,
)
from ui.components.settings_cards import ThemedCardWidget
from ui.theme import set_themed_label_style

PLUGIN_NAME = '切换静态IP'
PLUGIN_VERSION = '1.1.0'
PLUGIN_AUTHOR = 'tiosa'
PLUGIN_PATH = Path(__file__).parent
PLUGIN_CFG = PLUGIN_PATH / 'config.toml'

ALIYUN_DNS_ENDPOINT = 'https://dns.aliyuncs.com/'

hook = pluggy.HookimplMarker("toudawifi")


# =========================================================================
# 网络工具函数
# =========================================================================
def _run_cmd(cmd: list[str], timeout: float = 8.0) -> str:
    try:
        r = subprocess.run(cmd, capture_output=True, text=False,
                           timeout=timeout,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        raw = (r.stdout or b'') + (r.stderr or b'')
        for enc in ('utf-8', 'gbk', 'cp936'):
            try:
                return raw.decode(enc).strip()
            except (UnicodeDecodeError, LookupError):
                continue
        return raw.decode('utf-8', errors='replace').strip()
    except subprocess.TimeoutExpired:
        logger.warning(f'[{PLUGIN_NAME}] 命令执行超时: {cmd}')
        return ''
    except FileNotFoundError:
        return ''


def is_admin() -> bool:
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def _request_admin_restart() -> bool:
    """以管理员身份重启程序（弹 UAC），成功发起则退出当前进程"""
    try:
        if is_source():
            exe = sys.executable
            params = ' '.join([f'"{Path(sys.argv[0]).resolve()}"'] +
                              [f'"{a}"' for a in sys.argv[1:]])
        else:
            exe = sys.executable
            params = ' '.join(f'"{a}"' for a in sys.argv[1:])
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, 'runas', exe, params, None, 1)
        if ret <= 32:  # 用户取消 UAC 或启动失败
            return False
        from PySide6.QtCore import QCoreApplication
        QCoreApplication.quit()
        return True
    except Exception:
        return False


def mask_to_cidr(mask: str) -> int:
    return sum(bin(int(x)).count('1') for x in mask.split('.'))


def get_adapters() -> list[dict]:
    out = _run_cmd(['netsh', 'interface', 'ip', 'show', 'config'])
    if not out or '没有启用' in out or '命令失败' in out:
        return []

    adapters = []
    blocks = re.split(r'\n(?=接口 \")', out)
    for block in blocks:
        block = block.strip()
        if not block:
            continue

        m = re.search(r'接口 \"(.+?)\"', block)
        name = m.group(1) if m else ''

        dhcp_m = re.search(r'DHCP 已启用[:\s]+(\S)', block)
        dhcp = bool(dhcp_m and dhcp_m.group(1) == '是')

        ip_m = re.search(r'IP 地址[:\s]+([\d.]+)', block)
        ip_addr = ip_m.group(1) if ip_m else ''

        mask_m = re.search(r'子网前缀[:\s]+[\d.]+/(\d+)', block)
        if not mask_m:
            mask_m = re.search(r'子网掩码[:\s]+([\d.]+)', block)
        if mask_m and mask_m.lastindex == 1:
            if '/' in block and mask_m.group(0).startswith('子网前缀'):
                cidr = int(mask_m.group(1))
                mask_str = str(ipaddress.IPv4Network(f'0.0.0.0/{cidr}').netmask)
            else:
                mask_str = mask_m.group(1)
        else:
            mask_str = ''

        gw_m = re.search(r'默认网关[:\s]+([\d.]+)', block)
        gateway = gw_m.group(1) if gw_m else ''

        adapters.append({
            'name': name,
            'ip': ip_addr,
            'mask': mask_str,
            'gateway': gateway,
            'dhcp': dhcp,
        })

    return adapters


def _ping_ip(ip: str, timeout: int = 200) -> tuple[str, bool]:
    try:
        r = subprocess.run(
            ['ping', '-n', '1', '-w', str(timeout), ip],
            capture_output=True, text=True, encoding='gbk',
            timeout=max(1.0, timeout / 1000.0 + 1.5),
            creationflags=subprocess.CREATE_NO_WINDOW
        )
        return ip, r.returncode == 0
    except Exception:
        return ip, False


def set_static_ip(adapter_name: str, ip: str, subnet_mask: str, gateway: str = '') -> tuple[bool, str]:
    if not is_admin():
        return False, '需要管理员权限才能修改IP设置，请以管理员身份运行程序。'
    try:
        socket.inet_aton(ip)
        socket.inet_aton(subnet_mask)
        if gateway:
            socket.inet_aton(gateway)
    except OSError:
        return False, 'IP 地址格式不合法'
    if gateway:
        cmd = ['netsh', 'interface', 'ip', 'set', 'address',
               f'name={adapter_name}', 'source=static', ip, subnet_mask, gateway, '1']
    else:
        cmd = ['netsh', 'interface', 'ip', 'set', 'address',
               f'name={adapter_name}', 'source=static', ip, subnet_mask]
    out = _run_cmd(cmd)
    if '确定' in out or 'OK' in out or not out:
        return True, f'静态 IP 已设置为 {ip}'
    if '需要提升' in out or 'elevation' in out.lower():
        return False, '需要管理员权限才能修改IP设置。'
    return False, f'设置失败:\n{out[:200]}'


def _get_static_dns(adapter_name: str) -> list[str]:
    out = _run_cmd(['netsh', 'interface', 'ip', 'show', 'dnsserver', f'name={adapter_name}'])
    lines = out.split('\n')
    servers = []
    in_static = False
    for line in lines:
        if '静态配置的 DNS 服务器' in line:
            in_static = True
            m = re.search(r'[\d.]+', line)
            if m:
                servers.append(m.group())
        elif in_static:
            m = re.search(r'^\s+([\d.]+)', line)
            if m:
                servers.append(m.group(1))
            else:
                break
    return servers


def _set_static_dns(adapter_name: str, servers: list[str]):
    _run_cmd(['netsh', 'interface', 'ip', 'set', 'dnsserver', f'name={adapter_name}', 'source=dhcp'])
    for i, srv in enumerate(servers):
        if i == 0:
            _run_cmd(['netsh', 'interface', 'ip', 'set', 'dnsserver',
                      f'name={adapter_name}', 'source=static', f'addr={srv}', 'register=primary'])
        else:
            _run_cmd(['netsh', 'interface', 'ip', 'add', 'dnsserver',
                      f'name={adapter_name}', f'addr={srv}', f'index={i+1}'])


def set_dhcp(adapter_name: str) -> tuple[bool, str]:
    if not is_admin():
        return False, '需要管理员权限才能修改IP设置，请以管理员身份运行程序。'
    saved_dns = _get_static_dns(adapter_name)
    out = _run_cmd(['netsh', 'interface', 'ip', 'set', 'address', f'name={adapter_name}', 'source=dhcp'])
    if '确定' in out or 'OK' in out or not out:
        if saved_dns:
            _set_static_dns(adapter_name, saved_dns)
        return True, f'{adapter_name} 已切换为 DHCP 自动获取 IP（DNS 已保留）'
    if '需要提升' in out or 'elevation' in out.lower():
        return False, '需要管理员权限才能修改IP设置。'
    return False, f'设置失败:\n{out[:200]}'


def calc_network(ip_str: str, mask_str: str) -> ipaddress.IPv4Network | None:
    try:
        cidr = mask_to_cidr(mask_str)
        return ipaddress.IPv4Network(f'{ip_str}/{cidr}', strict=False)
    except Exception:
        return None


def select_subnet_scan_ips(
    net: ipaddress.IPv4Network,
    current_ip: str = '',
    max_scan: int = 254,
) -> list[str]:
    """O(1) 计算子网内待扫描主机 IP 列表（避免对 /8、/16 等大网段执行 list(net.hosts()) 卡死主线程/OOM）。"""
    limit = max(int(max_scan), 0)
    if limit <= 0:
        return []
    first_int = int(net.network_address) + 1
    last_int = int(net.broadcast_address) - 1
    if last_int < first_int:
        return []
    total = last_int - first_int + 1
    if total <= limit:
        return [str(ipaddress.IPv4Address(addr)) for addr in range(first_int, last_int + 1)]
    start = first_int
    if current_ip:
        try:
            cur_int = int(ipaddress.IPv4Address(current_ip))
            if first_int <= cur_int <= last_int:
                start = max(first_int, min(cur_int - limit // 2, last_int - limit + 1))
        except ValueError:
            pass
    end = start + limit - 1
    return [str(ipaddress.IPv4Address(addr)) for addr in range(start, end + 1)]


def get_current_ip(adapter_name: str = '') -> str | None:
    """获取指定适配器的当前内网 IP，未指定时取第一个有 IP 的适配器"""
    adapters = get_adapters()
    if adapter_name:
        for a in adapters:
            if a['name'] == adapter_name and a['ip']:
                return a['ip']
    for a in adapters:
        if a['ip']:
            return a['ip']
    return None


# =========================================================================
# 阿里云 DDNS
# =========================================================================
def _aliyun_sign(access_key_secret: str, params: dict) -> str:
    sorted_params = sorted(params.items())
    canonicalized = '&'.join(
        f'{urllib.parse.quote(k, safe="")}={urllib.parse.quote(str(v), safe="")}'
        for k, v in sorted_params
    )
    string_to_sign = f'GET&{urllib.parse.quote("/", safe="")}&{urllib.parse.quote(canonicalized, safe="")}'
    key = (access_key_secret + '&').encode('utf-8')
    h = hmac.new(key, string_to_sign.encode('utf-8'), hashlib.sha1)
    return base64.b64encode(h.digest()).decode('utf-8')


def _aliyun_request(access_key_id: str, access_key_secret: str, action: str, params: dict) -> dict:
    public_params = {
        'Format': 'JSON',
        'Version': '2015-01-09',
        'AccessKeyId': access_key_id,
        'SignatureMethod': 'HMAC-SHA1',
        'Timestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'SignatureVersion': '1.0',
        'SignatureNonce': str(int(time.time() * 1000)),
        'Action': action,
    }
    public_params.update(params)
    public_params['Signature'] = _aliyun_sign(access_key_secret, public_params)

    import requests
    try:
        r = requests.get(ALIYUN_DNS_ENDPOINT, params=public_params, timeout=10)
        return r.json()
    except Exception as e:
        return {'Error': {'Code': 'RequestError', 'Message': str(e)}}


def _is_aliyun_error(result: dict) -> bool:
    """检查阿里云 API 响应是否包含错误（API 在 HTTP 200 中返回 error JSON）"""
    if 'Code' in result and 'Message' in result and result['Code'] != '200':
        return True
    if 'Error' in result and 'Code' in result.get('Error', {}):
        return True
    return False


def ddns_get_records(ak_id: str, ak_secret: str, domain: str, rr: str = '', type_: str = 'A') -> list[dict]:
    params = {'DomainName': domain, 'Type': type_, 'PageSize': 500}
    if rr:
        params['RRKeyWord'] = rr
    result = _aliyun_request(ak_id, ak_secret, 'DescribeDomainRecords', params)
    if _is_aliyun_error(result):
        err_msg = (result.get('Error', {}) or {}).get('Message', result.get('Message', '未知错误'))
        raise ValueError(f'阿里云 API 错误: {err_msg}')
    if 'DomainRecords' in result and 'Record' in result['DomainRecords']:
        return result['DomainRecords']['Record']
    return []


def ddns_update_record(ak_id: str, ak_secret: str,
                       record_id: str, rr: str, type_: str, value: str, ttl: int = 600) -> tuple[bool, str]:
    params = {'RecordId': record_id, 'RR': rr, 'Type': type_, 'Value': value, 'TTL': ttl}
    result = _aliyun_request(ak_id, ak_secret, 'UpdateDomainRecord', params)
    if 'RecordId' in result:
        return True, f'DNS 记录已更新: {rr} → {value}'
    err_msg = result.get('Error', {}).get('Message', '未知错误')
    return False, f'更新失败: {err_msg}'


def ddns_add_record(ak_id: str, ak_secret: str,
                    domain: str, rr: str, type_: str, value: str, ttl: int = 600) -> tuple[bool, str]:
    params = {'DomainName': domain, 'RR': rr, 'Type': type_, 'Value': value, 'TTL': ttl}
    result = _aliyun_request(ak_id, ak_secret, 'AddDomainRecord', params)
    if 'RecordId' in result:
        return True, f'DNS 记录已添加: {rr}.{domain} → {value}'
    err_msg = result.get('Error', {}).get('Message', '未知错误')
    return False, f'添加失败: {err_msg}'


# =========================================================================
# 插件配置（统一复用主程序 CfgParse 缓存，与设置页编辑器实时同步）
# =========================================================================
def _ensure_cfg_file() -> str:
    if not PLUGIN_CFG.exists():
        PLUGIN_CFG.parent.mkdir(parents=True, exist_ok=True)
        PLUGIN_CFG.touch()
    return str(PLUGIN_CFG)


def _load_cfg() -> dict:
    try:
        return CfgParse(_ensure_cfg_file()).get_all()
    except Exception:
        return {}


def _reload_cfg() -> dict:
    try:
        cfg = CfgParse(_ensure_cfg_file())
        cfg.reload()
        return cfg.get_all()
    except Exception:
        return {}


def _save_cfg(data: dict):
    CfgParse(_ensure_cfg_file()).set_all(data)


def _get_preferred_adapter_name() -> str:
    return _load_cfg().get('preferred_adapter', '')


def _set_preferred_adapter_name(name: str):
    cfg = _load_cfg()
    cfg['preferred_adapter'] = name
    _save_cfg(cfg)


def _get_ddns_config() -> dict:
    cfg = _load_cfg()
    return cfg.get('ddns', {})


def _set_ddns_config(ddns: dict):
    cfg = _load_cfg()
    cfg['ddns'] = ddns
    _save_cfg(cfg)


# =========================================================================
# 主题工具
# =========================================================================
def _is_dark() -> bool:
    try:
        return isDarkTheme()
    except Exception:
        return False


def _get_theme_colors():
    """返回 (bg, text, sec, border)"""
    from ui.theme import get_dialog_colors

    return get_dialog_colors()


def _bg_card() -> str:
    from ui.theme import get_palette

    return str(get_palette()['dialog_bg'])


def _border_color() -> str:
    from ui.theme import get_palette

    return str(get_palette()['dialog_border'])


def _text_primary() -> str:
    from ui.theme import get_palette

    return str(get_palette()['text'])


def _text_secondary() -> str:
    from ui.theme import get_palette

    return str(get_palette()['subtext'])


def _accent_color() -> str:
    from ui.theme import get_palette

    return str(get_palette()['accent'])


def _table_style() -> str:
    from ui.theme import build_table_stylesheet

    return build_table_stylesheet(hide_indicator=True)


def _card_style() -> str:
    return f'background: {_bg_card()}; border: 1px solid {_border_color()}; border-radius: 8px;'


# =========================================================================
# 无边框对话框基类
# =========================================================================
class _FramelessDialog(QDialog):
    """插件内无边框对话框基类 — 圆角背景、投影、标题栏、拖拽、智能定位"""

    def __init__(self, parent=None, title='', stay_on_top: bool = False):
        super().__init__(parent)
        self._is_dragging = False
        self._drag_start = QPoint()
        self._placed = False
        self._closed = False
        self._stay_on_top = bool(stay_on_top)

        if self._stay_on_top:
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.Dialog | Qt.WindowStaysOnTopHint)
            if isinstance(parent, QWidget):
                top = parent.window()
                if (
                    top is not None
                    and top is not self
                    and top.objectName() not in ("FloatBall", "TrafficCapsule", "TrafficPopover")
                    and top.windowType() in (Qt.Window, Qt.Dialog)
                ):
                    self.setWindowModality(Qt.WindowModal)
        else:
            self.setWindowFlags(Qt.FramelessWindowHint | Qt.Window)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_DeleteOnClose, True)

        # ── 根布局：四周留出阴影绘制空间 ──
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 10, 16, 16)
        root.setSpacing(0)

        # ── 外层容器（圆角 + 背景；投影改由轻量 paintEvent 绘制，避免 CPU 高斯模糊卡顿） ──
        self._outer = QWidget(self)
        self._outer.setObjectName("plgFdOuter")
        self._outerLayout = QVBoxLayout(self._outer)
        self._outerLayout.setContentsMargins(0, 0, 0, 0)
        self._outerLayout.setSpacing(0)
        root.addWidget(self._outer, 1)

        # ── 标题栏 ──
        self._build_title_bar(title)

        # ── 内容区 ──
        self._content_area = QWidget(self._outer)
        self._content_area.setObjectName("plgFdContent")
        self._content_area.setStyleSheet("background: transparent;")
        self._content_layout = QVBoxLayout(self._content_area)
        self._content_layout.setContentsMargins(20, 8, 20, 20)
        self._content_layout.setSpacing(12)
        self._outerLayout.addWidget(self._content_area, 1)

        # ── 主题 ──
        self._refresh_theme()
        from ui.theme import connect_theme_watcher

        connect_theme_watcher(self, "_refresh_theme")

    def _build_title_bar(self, title):
        from ui.components.window_controls import WindowControlButton
        from ui.theme import get_palette

        p = get_palette()
        text = str(p["text"])

        bar = QWidget(self._outer)
        bar.setObjectName("plgFdBar")
        bar.setFixedHeight(44)
        bar.setStyleSheet(
            f"#plgFdBar {{ background: {p['titlebar_bg']}; "
            f"border-bottom: 1px solid {p['titlebar_border']}; "
            f"border-top-left-radius: 12px; border-top-right-radius: 12px; }}"
        )

        tb = QHBoxLayout(bar)
        tb.setContentsMargins(16, 0, 8, 0)
        tb.setSpacing(8)

        accent_bar = QLabel(bar)
        accent_bar.setFixedSize(3, 14)
        accent_bar.setStyleSheet(f"background: {p['accent']}; border-radius: 2px;")
        tb.addWidget(accent_bar, 0, Qt.AlignVCenter)
        self._title_accent = accent_bar

        self._title_label = QLabel(title, bar)
        self._title_label.setStyleSheet(
            f"color: {text}; font-size: 14px; font-weight: bold; background: transparent;"
        )
        tb.addWidget(self._title_label, 0, Qt.AlignVCenter)
        tb.addStretch()

        close_btn = WindowControlButton(
            "close",
            parent=bar,
            radius=6.0,
            icon_size=10.0,
            cursor=Qt.PointingHandCursor,
        )
        close_btn.setFixedSize(34, 28)
        close_btn.apply_theme(p, variant="dialog")
        close_btn.clicked.connect(self.reject)
        tb.addWidget(close_btn, 0, Qt.AlignVCenter)
        self._close_btn = close_btn

        self._outerLayout.addWidget(bar)
        self._title_bar = bar

    def _refresh_theme(self):
        from ui.theme import get_palette

        p = get_palette()
        bg, text, border = (
            str(p["dialog_bg"]),
            str(p["text"]),
            str(p["dialog_border"]),
        )
        self._outer.setStyleSheet(f"""
            #plgFdOuter {{
                background: {bg};
                border: 1px solid {border};
                border-radius: 12px;
            }}
        """)
        try:
            if getattr(self, "_title_bar", None) is not None:
                self._title_bar.setStyleSheet(
                    f"#plgFdBar {{ background: {p['titlebar_bg']}; "
                    f"border-bottom: 1px solid {p['titlebar_border']}; "
                    f"border-top-left-radius: 12px; border-top-right-radius: 12px; }}"
                )
            if getattr(self, "_title_accent", None) is not None:
                self._title_accent.setStyleSheet(
                    f"background: {p['accent']}; border-radius: 2px;"
                )
            self._title_label.setStyleSheet(
                f"color: {text}; font-size: 14px; font-weight: bold; background: transparent;"
            )
            if getattr(self, "_close_btn", None) is not None:
                self._close_btn.apply_theme(p, variant="dialog")
            self._on_theme_changed()
        except Exception:
            pass

    def _on_theme_changed(self):
        """供子类覆写的主题变更刷新钩子"""
        pass

    def setCentralWidget(self, widget, stretch=1):
        """设置（或替换）内容区唯一控件"""
        # 清除现有内容
        while self._content_layout.count():
            item = self._content_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()
        self._content_layout.addWidget(widget, stretch)

    def paintEvent(self, event):
        if getattr(self, "_outer", None) is not None:
            outer_r = QRectF(self._outer.geometry())
            if outer_r.width() > 2.0 and outer_r.height() > 2.0:
                painter = QPainter(self)
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.setPen(Qt.NoPen)
                for spread, dy, alpha in ((8.0, 4.0, 16), (5.0, 2.5, 26), (2.5, 1.2, 38)):
                    sr = outer_r.adjusted(
                        -spread * 0.85,
                        -spread * 0.55 + dy,
                        spread * 0.85,
                        spread * 0.90 + dy,
                    )
                    painter.setBrush(QColor(0, 0, 0, alpha))
                    painter.drawRoundedRect(sr, 12.0 + spread * 0.45, 12.0 + spread * 0.45)
                painter.end()
        super().paintEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        # 移除 Win11 默认系统边框 + 首次显示时智能定位（父窗口中央 / 鼠标位置）
        try:
            from ui.components.frameless_dialog import (
                _remove_native_border, _position_dialog,
            )
            _remove_native_border(self)
            if not self._placed:
                self._placed = True
                _position_dialog(self, self.parent())
        except Exception:
            pass

    # ── 拖拽支持 ──
    def mousePressEvent(self, event: QMouseEvent):
        # 按下点落在标题栏内才开始拖拽（换算到 _outer 坐标，根布局有阴影留白）
        if event.button() == Qt.LeftButton and getattr(self, '_title_bar', None) is not None:
            pos_in_outer = self._outer.mapFrom(self, event.position().toPoint())
            if self._title_bar.geometry().contains(pos_in_outer):
                self._is_dragging = True
                self._drag_start = event.globalPosition().toPoint() - self.pos()
                event.accept()

    def mouseMoveEvent(self, event: QMouseEvent):
        if self._is_dragging:
            self.move(event.globalPosition().toPoint() - self._drag_start)
            event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent):
        self._is_dragging = False
        event.accept()

    def reject(self):
        self._closed = True
        super().reject()

    def accept(self):
        self._closed = True
        super().accept()

    def closeEvent(self, event):
        self._closed = True
        super().closeEvent(event)


# =========================================================================
# 适配器信息卡片
# =========================================================================
class _AdapterCard(ThemedCardWidget):
    def __init__(self, info: dict, parent=None):
        super().__init__(parent, radius=8)
        self._is_dhcp = bool(info['dhcp'])
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(4)

        header = QHBoxLayout()
        self._title_lbl = StrongBodyLabel(info['name'])
        header.addWidget(self._title_lbl)
        header.addStretch()

        self._dhcp_badge = QLabel('DHCP' if self._is_dhcp else '静态')
        header.addWidget(self._dhcp_badge)
        layout.addLayout(header)

        self._row_lbls: list[BodyLabel] = []
        self._row_vals: list[BodyLabel] = []
        rows_data = [
            ('IP', info['ip'] or '—'),
            ('子网掩码', info['mask'] or '—'),
            ('网关', info['gateway'] or '—'),
        ]
        for label, value in rows_data:
            row = QHBoxLayout()
            lbl = BodyLabel(f'{label}:')
            val = BodyLabel(value)
            self._row_lbls.append(lbl)
            self._row_vals.append(val)
            row.addWidget(lbl)
            row.addWidget(val)
            row.addStretch()
            layout.addLayout(row)
        self.refresh_theme()

    def refresh_theme(self):
        from ui.theme import get_palette

        p = get_palette()
        text_c = str(p['text'])
        sec_c = str(p['subtext'])
        set_themed_label_style(self._title_lbl, text_c, extra_qss='font-size: 14px;')
        if self._is_dhcp:
            badge_bg, badge_fg = p['muted_bg'], p['muted_fg']
        else:
            badge_bg, badge_fg = p['accent_bg'], p['accent']
        self._dhcp_badge.setStyleSheet(
            f'QLabel {{ background-color: {badge_bg};'
            f' border-radius: 4px; padding: 1px 8px; font-size: 11px;'
            f' color: {badge_fg}; font-weight: 600; }}'
        )
        for lbl in self._row_lbls:
            set_themed_label_style(lbl, sec_c, extra_qss='font-size: 12px; min-width: 50px;')
        for val in self._row_vals:
            set_themed_label_style(val, text_c, extra_qss='font-size: 12px;')
        self.update()


# =========================================================================
# 网络信息对话框
# =========================================================================
class NetworkInfoDialog(_FramelessDialog):
    def __init__(self, parent=None):
        super().__init__(parent=parent, title='所有网络适配器')
        self.resize(572, 446)

        # 副标题
        self._subtitle = BodyLabel('正在查询网络适配器…')
        self._subtitle.setStyleSheet(f'color: {_text_secondary()}; margin-bottom: 4px;')
        self._content_layout.addWidget(self._subtitle)

        # 卡片列表
        scroll_widget = QWidget()
        scroll_widget.setStyleSheet('background: transparent;')
        self._scroll_layout = QVBoxLayout(scroll_widget)
        self._scroll_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll_layout.setSpacing(8)

        self._status_lbls: list[BodyLabel] = []
        loading_lbl = BodyLabel('正在获取网络适配器信息…')
        loading_lbl.setStyleSheet(f'color: {_text_secondary()}; padding: 20px;')
        loading_lbl.setAlignment(Qt.AlignCenter)
        self._status_lbls.append(loading_lbl)
        self._scroll_layout.addWidget(loading_lbl)
        self._scroll_layout.addStretch()

        scroll = QScrollArea()
        scroll.setWidget(scroll_widget)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet('background: transparent; border: none;')
        try:
            scroll.viewport().setStyleSheet('background: transparent;')
        except Exception:
            pass
        self._content_layout.addWidget(scroll, stretch=1)

        # 按钮
        btn_ok = PrimaryPushButton(FIF.ACCEPT, '确定')
        btn_ok.clicked.connect(self.accept)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        btn_row.addWidget(btn_ok)
        self._content_layout.addLayout(btn_row)

        run_bg(get_adapters, '获取网络适配器', self._on_adapters_loaded)

    def _on_adapters_loaded(self, result):
        if self._closed:
            return
        adapters = [] if isinstance(result, Exception) else (result or [])
        try:
            self._subtitle.setText(f'共 {len(adapters)} 个适配器')
            while self._scroll_layout.count():
                item = self._scroll_layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.deleteLater()

            self._status_lbls.clear()
            if not adapters:
                empty = BodyLabel('未检测到网络适配器')
                empty.setStyleSheet(f'color: {_text_secondary()}; padding: 20px;')
                empty.setAlignment(Qt.AlignCenter)
                self._status_lbls.append(empty)
                self._scroll_layout.addWidget(empty)
            else:
                for a in adapters:
                    self._scroll_layout.addWidget(_AdapterCard(a))
            self._scroll_layout.addStretch()
        except RuntimeError:
            pass

    def _on_theme_changed(self):
        sec = _text_secondary()
        if getattr(self, '_subtitle', None) is not None:
            set_themed_label_style(self._subtitle, sec, extra_qss='margin-bottom: 4px;')
        for lbl in getattr(self, '_status_lbls', ()):
            try:
                set_themed_label_style(lbl, sec, extra_qss='padding: 20px;')
            except RuntimeError:
                pass
        for card in self.findChildren(_AdapterCard):
            try:
                card.refresh_theme()
            except RuntimeError:
                pass


# =========================================================================
# 适配器选择对话框
# =========================================================================
class AdapterSelectDialog(_FramelessDialog):
    def __init__(self, title: str = '选择适配器', tip: str = '将扫描该适配器所在网段的可用 IP',
                 ok_text: str = '开始扫描', ok_icon=None, parent=None, stay_on_top: bool = False):
        super().__init__(parent=parent, title=title, stay_on_top=stay_on_top)
        self.resize(452, 226)
        self._adapters: list[dict] = []

        self.combo = ComboBox()
        self.combo.addItem('正在加载网络适配器…')
        self.combo.setEnabled(False)
        self._content_layout.addWidget(self.combo)

        self._tip_label = BodyLabel(tip)
        self._tip_label.setStyleSheet(f'color: {_text_secondary()};')
        self._content_layout.addWidget(self._tip_label)

        self._content_layout.addStretch()

        btn_layout = QHBoxLayout()
        btn_cancel = PushButton('取消')
        btn_cancel.clicked.connect(self.reject)
        self._btn_ok = PrimaryPushButton(ok_icon or FIF.SEARCH, ok_text)
        self._btn_ok.setEnabled(False)
        self._btn_ok.clicked.connect(self.accept)
        btn_layout.addStretch()
        btn_layout.addWidget(btn_cancel)
        btn_layout.addWidget(self._btn_ok)
        self._content_layout.addLayout(btn_layout)

        run_bg(get_adapters, '加载适配器列表', self._on_adapters_loaded)

    def _on_adapters_loaded(self, result):
        if self._closed:
            return
        raw = [] if isinstance(result, Exception) else (result or [])
        adapters = [a for a in raw if a['ip']] or raw
        self._adapters = adapters
        try:
            self.combo.clear()
            if not adapters:
                self.combo.addItem('未检测到网络适配器')
                self.combo.setEnabled(False)
                self._btn_ok.setEnabled(False)
                return

            for a in adapters:
                text = a['name']
                if a['ip']:
                    text += f'  ({a["ip"]})'
                self.combo.addItem(text)

            preferred = _get_preferred_adapter_name()
            if preferred:
                for i, a in enumerate(adapters):
                    if a['name'] == preferred:
                        self.combo.setCurrentIndex(i)
                        break

            self.combo.setEnabled(True)
            self._btn_ok.setEnabled(True)
        except RuntimeError:
            pass

    def selected_adapter(self) -> dict | None:
        idx = self.combo.currentIndex()
        if 0 <= idx < len(self._adapters):
            return self._adapters[idx]
        return None

    def _on_theme_changed(self):
        if getattr(self, '_tip_label', None) is not None:
            set_themed_label_style(self._tip_label, _text_secondary())


# =========================================================================
# 管理员权限提示对话框
# =========================================================================
class AdminRequiredDialog(_FramelessDialog):
    """需要管理员权限 — 说明原因并提供一键提权重启"""

    def __init__(self, reason: str = '修改 IP / DHCP 设置', parent=None):
        super().__init__(parent=parent, title='需要管理员权限', stay_on_top=True)
        self.resize(432, 296)

        card = ThemedCardWidget(radius=8)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(10)

        icon = IconWidget(FIF.CERTIFICATE, card)
        icon.setFixedSize(32, 32)
        lay.addWidget(icon, 0, Qt.AlignHCenter)

        self._msg_lbl = BodyLabel(f'{reason}需要管理员权限，\n当前程序未以管理员身份运行。')
        self._msg_lbl.setWordWrap(True)
        self._msg_lbl.setAlignment(Qt.AlignCenter)
        self._msg_lbl.setStyleSheet(f'color: {_text_primary()}; font-size: 13px; background: transparent;')
        lay.addWidget(self._msg_lbl)

        self._note_lbl = CaptionLabel('可点击下方按钮一键重启并授权，也可手动以管理员身份运行程序')
        self._note_lbl.setWordWrap(True)
        self._note_lbl.setAlignment(Qt.AlignCenter)
        self._note_lbl.setStyleSheet(f'color: {_text_secondary()}; background: transparent;')
        lay.addWidget(self._note_lbl)

        self._content_layout.addWidget(card)
        self._content_layout.addStretch()

        btn_layout = QHBoxLayout()
        btn_cancel = PushButton('取消')
        btn_cancel.clicked.connect(self.reject)
        btn_restart = PrimaryPushButton(FIF.SYNC, '以管理员身份重启')
        btn_restart.clicked.connect(self._on_restart)
        btn_layout.addStretch()
        btn_layout.addWidget(btn_cancel)
        btn_layout.addWidget(btn_restart)
        self._content_layout.addLayout(btn_layout)

    def _on_theme_changed(self):
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        if getattr(self, '_msg_lbl', None) is not None:
            set_themed_label_style(self._msg_lbl, _text_primary(), extra_qss='font-size: 13px;')
        if getattr(self, '_note_lbl', None) is not None:
            set_themed_label_style(self._note_lbl, _text_secondary())

    def _on_restart(self):
        if _request_admin_restart():
            self.accept()
        else:
            InfoBar.warning(title='未能重启', content='未获得管理员授权，可稍后重试',
                            parent=self, duration=3000)


def _ensure_admin(reason: str = '修改 IP / DHCP 设置', parent=None) -> bool:
    """管理员权限检查：无权限时弹出说明对话框，有权限返回 True"""
    if is_admin():
        return True
    AdminRequiredDialog(reason=reason, parent=parent).exec()
    return False


# =========================================================================
# 扫描 Worker（无 QThread，用 QTimer 轮询 ThreadPoolExecutor 避免跨线程信号）
# =========================================================================
class _ScanPoller(QObject):
    finished = Signal(dict)
    progress = Signal(int, int)

    def __init__(self, ips: list[str], parent=None):
        super().__init__(parent)
        self.ips = ips
        self._cancel = False
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._fut_map: dict[concurrent.futures.Future, str] = {}
        self._results: dict[str, bool] = {}
        self._done_count = 0
        self._total = len(ips)
        self._timer: QTimer | None = None

    def start(self):
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=30)
        self._fut_map = {}
        for ip in self.ips:
            if self._cancel:
                break
            fut = self._pool.submit(_ping_ip, ip, 150)
            self._fut_map[fut] = ip

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._poll)
        self._timer.start(50)

    def cancel(self):
        self._cancel = True

    def _poll(self):
        if self._cancel:
            self._cleanup()
            return

        done = {f for f in self._fut_map if f.done()}
        for fut in done:
            fallback_ip = self._fut_map[fut]
            try:
                ip, alive = fut.result()
            except Exception:
                ip, alive = fallback_ip, False
            self._results[ip] = alive
            self._done_count += 1
            del self._fut_map[fut]

        self.progress.emit(self._done_count, self._total)

        if not self._fut_map:
            self._cleanup()
            self.finished.emit(self._results)

    def _cleanup(self):
        if self._timer:
            self._timer.stop()
            self._timer = None
        if self._pool:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None
        self._fut_map.clear()


# =========================================================================
# 扫描结果对话框
# =========================================================================
class ScanResultDialog(_FramelessDialog):
    def __init__(self, adapter: dict, ips: list[str], direction_label: str,
                 parent=None, on_ip_set=None):
        super().__init__(parent=parent, title=f'扫描结果 - {direction_label}')
        self.resize(612, 566)
        self.adapter = adapter
        self.available_ips: list[str] = []
        self.selected_ip: str | None = None
        self._on_ip_set = on_ip_set  # IP 设置成功后的回调

        # 适配器信息卡片
        info_card = ThemedCardWidget(radius=8)
        info_layout = QHBoxLayout(info_card)
        info_layout.setContentsMargins(12, 8, 12, 8)
        info_layout.setSpacing(8)

        icon_label = IconWidget(FIF.WIFI, info_card)
        icon_label.setFixedSize(20, 20)
        info_layout.addWidget(icon_label)

        info_text = StrongBodyLabel(
            f'{adapter["name"]}  |  {adapter["ip"]} / {adapter["mask"]}'
        )
        info_layout.addWidget(info_text)
        info_layout.addStretch()
        self._content_layout.addWidget(info_card)

        # 进度条
        self.progress_bar = ProgressBar()
        self.progress_bar.setRange(0, len(ips))
        self.progress_bar.setFixedHeight(6)
        self.progress_label = CaptionLabel('准备扫描…')
        self.progress_label.setStyleSheet(f'color: {_text_secondary()};')

        progress_row = QHBoxLayout()
        progress_row.addWidget(self.progress_bar, stretch=1)
        progress_row.addWidget(self.progress_label)
        self._content_layout.addLayout(progress_row)

        # 表格
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels(['IP 地址', '状态'])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.verticalHeader().hide()
        self.table.setStyleSheet(_table_style())
        self.table.itemDoubleClicked.connect(self._on_row_double_click)
        self._content_layout.addWidget(self.table, stretch=1)

        self._hint_lbl = CaptionLabel('双击空闲 IP 可直接填入并应用')
        self._hint_lbl.setStyleSheet(f'color: {_text_secondary()};')
        self._content_layout.addWidget(self._hint_lbl)

        btn_layout = QHBoxLayout()
        self.btn_apply = PushButton(FIF.CHECKBOX, '应用选中')
        self.btn_apply.setEnabled(False)
        self.btn_apply.clicked.connect(self._apply_selected)
        self.btn_manual = PushButton(FIF.SETTING, '手动设置')
        self.btn_manual.clicked.connect(self._open_manual)
        btn_layout.addWidget(self.btn_apply)
        btn_layout.addWidget(self.btn_manual)
        btn_layout.addStretch()
        self.btn_close = PushButton('关闭')
        self.btn_close.clicked.connect(self.reject)
        btn_layout.addWidget(self.btn_close)
        self._content_layout.addLayout(btn_layout)

        # 启动扫描（QTimer 轮询 ThreadPoolExecutor，绑定 parent 确保随窗口释放）
        self._scan_finished = False
        self._poller = _ScanPoller(ips, parent=self)
        self._poller.progress.connect(self._on_progress)
        self._poller.finished.connect(self._on_finished)
        self._poller.start()

    def _cancel_scan(self):
        poller = getattr(self, '_poller', None)
        if poller is not None:
            poller.cancel()
            try:
                poller._cleanup()
            except Exception:
                pass
            self._poller = None

    def closeEvent(self, event):
        self._cancel_scan()
        super().closeEvent(event)

    def accept(self):
        self._cancel_scan()
        super().accept()

    def reject(self):
        """关闭对话框时确保扫描停止"""
        self._cancel_scan()
        super().reject()

    def _on_theme_changed(self):
        from ui.theme import get_palette

        p = get_palette()
        sec_c = str(p['subtext'])
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        if getattr(self, 'progress_label', None) is not None:
            set_themed_label_style(self.progress_label, sec_c)
        if getattr(self, '_hint_lbl', None) is not None:
            set_themed_label_style(self._hint_lbl, sec_c)
        if getattr(self, 'table', None) is not None:
            self.table.setStyleSheet(_table_style())
            muted_c = QColor(str(p['muted_fg']))
            ok_c = QColor(str(p['success_fg']))
            for row in range(self.table.rowCount()):
                item_s = self.table.item(row, 1)
                if item_s is not None:
                    item_s.setForeground(muted_c if '在线' in item_s.text() else ok_c)

    def _on_progress(self, current: int, total: int):
        self.progress_bar.setValue(current)
        self.progress_label.setText(f'{current}/{total}')

    def _on_finished(self, results: dict[str, bool]):
        if self._scan_finished:
            return
        self._scan_finished = True
        self.progress_bar.setValue(self.progress_bar.maximum())
        online_count = sum(1 for v in results.values() if v)
        self.progress_label.setText(f'完成  ({online_count} 个在线)')

        available = []

        # 按 IP 升序排序
        try:
            sorted_ips = sorted(results.keys(), key=lambda ip: tuple(int(x) for x in ip.split('.')))
        except Exception:
            sorted_ips = list(results.keys())

        from ui.theme import get_palette
        p_scan = get_palette()
        muted_c = QColor(str(p_scan['muted_fg']))
        ok_c = QColor(str(p_scan['success_fg']))

        self.table.setUpdatesEnabled(False)
        try:
            self.table.setRowCount(len(sorted_ips))
            for row, ip in enumerate(sorted_ips):
                alive = results[ip]

                item_ip = QTableWidgetItem(ip)
                item_ip.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(row, 0, item_ip)

                status_text = '● 在线' if alive else '○ 空闲'
                item_status = QTableWidgetItem(status_text)
                item_status.setTextAlignment(Qt.AlignCenter)
                if alive:
                    item_status.setForeground(muted_c)
                else:
                    item_status.setForeground(ok_c)
                    available.append(ip)
                self.table.setItem(row, 1, item_status)
        finally:
            self.table.setUpdatesEnabled(True)

        self.available_ips = available
        if available:
            self.btn_apply.setEnabled(True)
        self._scan_finished = True
        self._poller = None

    def _on_row_double_click(self, item: QTableWidgetItem):
        row = item.row()
        ip = self.table.item(row, 0).text()
        status = self.table.item(row, 1).text()
        if '空闲' in status:
            self.selected_ip = ip
            self._open_manual_with_ip(ip)

    def _apply_selected(self):
        rows = self.table.selectedItems()
        if not rows:
            InfoBar.info(title='提示', content='请先选中一个可用 IP', parent=self)
            return
        row = rows[0].row()
        ip = self.table.item(row, 0).text()
        status = self.table.item(row, 1).text()
        if '在线' in status:
            InfoBar.warning(title='警告', content=f'{ip} 当前在线，请选择空闲 IP', parent=self)
            return
        self.selected_ip = ip
        self._open_manual_with_ip(ip)

    def _open_manual_with_ip(self, ip: str):
        if not _ensure_admin('设置静态 IP', parent=self):
            return
        dlg = ManualIpDialog(self.adapter, preset_ip=ip, parent=self, stay_on_top=True)
        if dlg.exec() == QDialog.Accepted:
            InfoBar.success(title='IP 设置成功',
                            content=f'{self.adapter["name"]} 已设置为 {ip}',
                            parent=self, duration=3000)
            if self._on_ip_set:
                self._on_ip_set()

    def _open_manual(self):
        if not _ensure_admin('设置静态 IP', parent=self):
            return
        dlg = ManualIpDialog(self.adapter, parent=self, stay_on_top=True)
        if dlg.exec() == QDialog.Accepted:
            InfoBar.success(title='IP 设置成功',
                            content=f'{self.adapter["name"]} 已设置',
                            parent=self, duration=3000)
            if self._on_ip_set:
                self._on_ip_set()


# =========================================================================
# 手动设置 IP 对话框
# =========================================================================
class ManualIpDialog(_FramelessDialog):
    def __init__(self, adapter: dict, preset_ip: str = '', parent=None, stay_on_top: bool = False):
        super().__init__(parent=parent, title=f'手动设置 IP - {adapter["name"]}', stay_on_top=stay_on_top)
        self.resize(472, 366)
        self.adapter = adapter

        card = ThemedCardWidget(radius=8)
        form_layout = QVBoxLayout(card)
        form_layout.setContentsMargins(16, 16, 16, 16)
        form_layout.setSpacing(12)

        # 适配器选择
        row1 = QHBoxLayout()
        lbl1 = BodyLabel('网络适配器:')
        lbl1.setFixedWidth(80)
        self.combo_adapter = ComboBox()
        self._all_adapters = [adapter]
        self.combo_adapter.addItem(adapter['name'])
        self.combo_adapter.currentIndexChanged.connect(self._on_adapter_changed)
        row1.addWidget(lbl1)
        row1.addWidget(self.combo_adapter, stretch=1)
        form_layout.addLayout(row1)

        # IP 地址
        row2 = QHBoxLayout()
        lbl2 = BodyLabel('IP 地址:')
        lbl2.setFixedWidth(80)
        self.edit_ip = LineEdit()
        self.edit_ip.setText(preset_ip or adapter['ip'])
        self.edit_ip.setPlaceholderText('例如: 192.168.1.100')
        row2.addWidget(lbl2)
        row2.addWidget(self.edit_ip, stretch=1)
        form_layout.addLayout(row2)

        # 子网掩码
        row3 = QHBoxLayout()
        lbl3 = BodyLabel('子网掩码:')
        lbl3.setFixedWidth(80)
        self.edit_mask = LineEdit()
        self.edit_mask.setText(adapter['mask'] or '255.255.255.0')
        self.edit_mask.setPlaceholderText('例如: 255.255.255.0')
        row3.addWidget(lbl3)
        row3.addWidget(self.edit_mask, stretch=1)
        form_layout.addLayout(row3)

        # 默认网关
        row4 = QHBoxLayout()
        lbl4 = BodyLabel('默认网关:')
        lbl4.setFixedWidth(80)
        self.edit_gateway = LineEdit()
        self.edit_gateway.setText(adapter['gateway'] or '')
        self.edit_gateway.setPlaceholderText('留空则不设置网关')
        row4.addWidget(lbl4)
        row4.addWidget(self.edit_gateway, stretch=1)
        form_layout.addLayout(row4)

        self._content_layout.addWidget(card)

        self._content_layout.addStretch()

        btn_layout = QHBoxLayout()
        self.btn_apply = PrimaryPushButton(FIF.ACCEPT, '应用')
        self.btn_apply.clicked.connect(self._apply)
        self.btn_cancel = PushButton('取消')
        self.btn_cancel.clicked.connect(self.reject)
        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_apply)
        self._content_layout.addLayout(btn_layout)

        self._applying = False
        run_bg(get_adapters, '刷新适配器列表', self._on_adapters_loaded)

    def _on_theme_changed(self):
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass

    def _on_adapters_loaded(self, result):
        if self._closed or isinstance(result, Exception) or not result:
            return
        try:
            cur_name = self.combo_adapter.currentText()
            self._all_adapters = result
            self.combo_adapter.blockSignals(True)
            self.combo_adapter.clear()
            for a in self._all_adapters:
                self.combo_adapter.addItem(a['name'])
            idx = self.combo_adapter.findText(cur_name)
            if idx >= 0:
                self.combo_adapter.setCurrentIndex(idx)
            self.combo_adapter.blockSignals(False)
        except RuntimeError:
            pass

    def _on_adapter_changed(self, index: int):
        if 0 <= index < len(self._all_adapters):
            a = self._all_adapters[index]
            self.edit_ip.setText(a['ip'] or '')
            self.edit_mask.setText(a['mask'] or '')
            self.edit_gateway.setText(a['gateway'] or '')

    def _apply(self):
        if self._applying:
            return
        adapter_name = self.combo_adapter.currentText()
        ip = self.edit_ip.text().strip()
        mask = self.edit_mask.text().strip()
        gateway = self.edit_gateway.text().strip()

        if not ip or not mask:
            InfoBar.warning(title='输入错误', content='IP 地址和子网掩码不能为空', parent=self)
            return

        self._applying = True
        self.btn_apply.setEnabled(False)
        self.btn_apply.setText('应用中…')
        self.btn_cancel.setEnabled(False)

        def job():
            return set_static_ip(adapter_name, ip, mask, gateway)

        def on_done(result):
            self._applying = False
            if self._closed:
                return
            try:
                self.btn_apply.setEnabled(True)
                self.btn_apply.setText('应用')
                self.btn_cancel.setEnabled(True)
            except RuntimeError:
                return
            if isinstance(result, Exception):
                InfoBar.error(title='设置失败', content=str(result), parent=self, duration=4000)
                return
            ok, msg = result
            if ok:
                _set_preferred_adapter_name(adapter_name)
                self.accept()
            else:
                InfoBar.error(title='设置失败', content=msg, parent=self, duration=4000)

        run_bg(job, '设置静态IP', on_done)


# =========================================================================
# DDNS 配置对话框
# =========================================================================
class DdnsConfigDialog(_FramelessDialog):
    def __init__(self, parent=None):
        super().__init__(parent=parent, title='阿里云 DDNS 配置')
        self.resize(552, 506)

        self._sub_lbl = CaptionLabel('将当前适配器的内网 IP 自动同步到阿里云 DNS 解析记录')
        self._sub_lbl.setStyleSheet(f'color: {_text_secondary()}; margin-bottom: 4px;')
        self._content_layout.addWidget(self._sub_lbl)

        # 配置卡片
        card = ThemedCardWidget(radius=8)
        form = QVBoxLayout(card)
        form.setContentsMargins(16, 16, 16, 16)
        form.setSpacing(12)

        r1 = QHBoxLayout()
        r1_lbl = BodyLabel('AccessKey ID:')
        r1_lbl.setFixedWidth(110)
        self.edit_ak_id = LineEdit()
        self.edit_ak_id.setPlaceholderText('阿里云 RAM 用户的 AccessKey ID')
        r1.addWidget(r1_lbl)
        r1.addWidget(self.edit_ak_id, stretch=1)
        form.addLayout(r1)

        r2 = QHBoxLayout()
        r2_lbl = BodyLabel('AccessKey Secret:')
        r2_lbl.setFixedWidth(110)
        self.edit_ak_secret = PasswordLineEdit()
        self.edit_ak_secret.setPlaceholderText('阿里云 RAM 用户的 AccessKey Secret')
        r2.addWidget(r2_lbl)
        r2.addWidget(self.edit_ak_secret, stretch=1)
        form.addLayout(r2)

        form.addWidget(CaptionLabel(''))

        r3 = QHBoxLayout()
        r3_lbl = BodyLabel('域名:')
        r3_lbl.setFixedWidth(110)
        self.edit_domain = LineEdit()
        self.edit_domain.setPlaceholderText('例如: example.com')
        r3.addWidget(r3_lbl)
        r3.addWidget(self.edit_domain, stretch=1)
        form.addLayout(r3)

        r4 = QHBoxLayout()
        r4_lbl = BodyLabel('主机记录:')
        r4_lbl.setFixedWidth(110)
        self.edit_rr = LineEdit()
        self.edit_rr.setPlaceholderText('例如: www, @, *')
        r4.addWidget(r4_lbl)
        r4.addWidget(self.edit_rr, stretch=1)
        form.addLayout(r4)

        r5 = QHBoxLayout()
        r5_lbl = BodyLabel('记录类型:')
        r5_lbl.setFixedWidth(110)
        self.combo_type = ComboBox()
        self.combo_type.addItems(['A', 'AAAA'])
        r5.addWidget(r5_lbl)
        r5.addWidget(self.combo_type, stretch=1)
        form.addLayout(r5)

        r6 = QHBoxLayout()
        r6_lbl = BodyLabel('关联适配器:')
        r6_lbl.setFixedWidth(110)
        self.combo_adapter = ComboBox()
        self._ddns_adapters = []
        ddns_init = _get_ddns_config()
        saved_adapter = ddns_init.get('adapter_name', '') or _get_preferred_adapter_name()
        if saved_adapter:
            self.combo_adapter.addItem(saved_adapter)
        else:
            self.combo_adapter.addItem('正在加载适配器…')
        r6.addWidget(r6_lbl)
        r6.addWidget(self.combo_adapter, stretch=1)
        form.addLayout(r6)

        self._content_layout.addWidget(card)

        # 状态显示
        self.status_card = ThemedCardWidget(radius=8)
        status_layout = QVBoxLayout(self.status_card)
        status_layout.setContentsMargins(12, 8, 12, 8)

        status_header = QHBoxLayout()
        self.status_label = StrongBodyLabel('状态: 未配置')
        status_header.addWidget(self.status_label)
        status_header.addStretch()

        self.btn_test = PushButton(FIF.SEARCH, '测试连接')
        self.btn_test.clicked.connect(self._test_connection)
        status_header.addWidget(self.btn_test)
        status_layout.addLayout(status_header)

        self.status_detail = CaptionLabel('')
        self.status_detail.setStyleSheet(f'color: {_text_secondary()};')
        self.status_detail.setWordWrap(True)
        status_layout.addWidget(self.status_detail)

        self._content_layout.addWidget(self.status_card)

        self._testing = False
        self._load_config()
        run_bg(get_adapters, 'DDNS加载适配器', self._on_adapters_loaded)

        self._content_layout.addStretch()

        btn_layout = QHBoxLayout()
        self.btn_save = PrimaryPushButton(FIF.SAVE, '保存配置')
        self.btn_save.clicked.connect(self._save)
        self.btn_cancel = PushButton('取消')
        self.btn_cancel.clicked.connect(self.reject)
        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_save)
        self._content_layout.addLayout(btn_layout)

    def _on_theme_changed(self):
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        if getattr(self, '_sub_lbl', None) is not None:
            set_themed_label_style(self._sub_lbl, _text_secondary(), extra_qss='margin-bottom: 4px;')

    def _load_config(self):
        ddns = _get_ddns_config()
        self.edit_ak_id.setText(ddns.get('access_key_id', ''))
        self.edit_ak_secret.setText(ddns.get('access_key_secret', ''))
        self.edit_domain.setText(ddns.get('domain', ''))
        self.edit_rr.setText(ddns.get('rr', ''))
        type_idx = 0 if ddns.get('type', 'A') == 'A' else 1
        self.combo_type.setCurrentIndex(type_idx)

        adapter_name = ddns.get('adapter_name', '')
        if adapter_name:
            for i in range(self.combo_adapter.count()):
                if self.combo_adapter.itemText(i) == adapter_name:
                    self.combo_adapter.setCurrentIndex(i)
                    break

        if ddns.get('access_key_id') and ddns.get('domain'):
            self.status_label.setText('状态: 已配置')
            self.status_detail.setText(
                f"域名: {ddns.get('rr', '@')}.{ddns.get('domain', '')}  |  类型: {ddns.get('type', 'A')}"
            )

    def _on_adapters_loaded(self, result):
        if self._closed or isinstance(result, Exception):
            return
        adapters = result or []
        self._ddns_adapters = [a for a in adapters if a['ip']] or adapters
        ddns = _get_ddns_config()
        target = ddns.get('adapter_name', '') or _get_preferred_adapter_name()
        try:
            self.combo_adapter.clear()
            for a in self._ddns_adapters:
                self.combo_adapter.addItem(a['name'])
            if target:
                for i in range(self.combo_adapter.count()):
                    if self.combo_adapter.itemText(i) == target:
                        self.combo_adapter.setCurrentIndex(i)
                        break
        except RuntimeError:
            pass

    def _test_connection(self):
        if getattr(self, '_testing', False):
            return
        ak_id = self.edit_ak_id.text().strip()
        ak_secret = self.edit_ak_secret.text().strip()
        domain = self.edit_domain.text().strip()
        if not ak_id or not ak_secret or not domain:
            InfoBar.warning(title='信息不完整',
                            content='请填写 AccessKey ID/Secret 和域名', parent=self)
            return
        self._testing = True
        self.btn_test.setEnabled(False)
        self.btn_test.setText('测试中…')
        self.status_label.setText('状态: 正在测试…')
        self.status_detail.setText('正在连接阿里云 DNS API…')

        def job():
            return ddns_get_records(ak_id, ak_secret, domain)

        def on_done(result):
            self._testing = False
            if self._closed:
                return
            try:
                if isinstance(result, Exception):
                    self.status_label.setText('连接失败')
                    self.status_label.setStyleSheet('color: #e05252; background: transparent;')
                    self.status_detail.setText(str(result)[:100])
                elif result:
                    ok_c = '#4ade80' if isDarkTheme() else '#2e7d32'
                    self.status_label.setText('连接成功')
                    self.status_label.setStyleSheet(f'color: {ok_c}; background: transparent;')
                    self.status_detail.setText(f'找到 {len(result)} 条 DNS 记录')
                else:
                    ok_c = '#4ade80' if isDarkTheme() else '#2e7d32'
                    self.status_label.setText('连接成功（无记录）')
                    self.status_label.setStyleSheet(f'color: {ok_c}; background: transparent;')
                    self.status_detail.setText('域名验证通过，但没有找到当前类型的记录')
            finally:
                try:
                    self.btn_test.setEnabled(True)
                    self.btn_test.setText('测试连接')
                except RuntimeError:
                    pass

        run_bg(job, 'DDNS测试连接', on_done)

    def _save(self):
        ak_id = self.edit_ak_id.text().strip()
        ak_secret = self.edit_ak_secret.text().strip()
        domain = self.edit_domain.text().strip()
        rr = self.edit_rr.text().strip()
        type_ = self.combo_type.currentText()
        adapter_name = self.combo_adapter.currentText()
        if not ak_id or not ak_secret or not domain:
            InfoBar.warning(title='信息不完整',
                            content='AccessKey ID/Secret 和域名不能为空', parent=self)
            return
        ddns = {
            'access_key_id': ak_id, 'access_key_secret': ak_secret,
            'domain': domain, 'rr': rr, 'type': type_, 'ttl': 600,
            'adapter_name': adapter_name,
            'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        }
        _set_ddns_config(ddns)
        InfoBar.success(title='已保存', content='DDNS 配置已保存', parent=self, duration=1500)
        self.accept()


# =========================================================================
# DDNS 状态与更新对话框
# =========================================================================
class DdnsStatusDialog(_FramelessDialog):
    def __init__(self, parent=None):
        super().__init__(parent=parent, title='DDNS 状态')
        self.resize(532, 446)
        self._ip_req_gen = 0
        self._dns_req_gen = 0
        self._updating = False

        # 配置信息卡片
        self.cfg_card = ThemedCardWidget(radius=8)
        cfg_layout = QVBoxLayout(self.cfg_card)
        cfg_layout.setContentsMargins(16, 12, 16, 12)
        self.cfg_text = BodyLabel('')
        self.cfg_text.setWordWrap(True)
        cfg_layout.addWidget(self.cfg_text)
        self._content_layout.addWidget(self.cfg_card)

        # 内网 IP 卡片
        ip_card = ThemedCardWidget(radius=8)
        ip_layout = QVBoxLayout(ip_card)
        ip_layout.setContentsMargins(16, 12, 16, 12)

        ip_header = QHBoxLayout()
        self.ip_label = StrongBodyLabel('内网 IP: 查询中…')
        ip_header.addWidget(self.ip_label)
        ip_header.addStretch()
        self.btn_refresh_ip = ToolButton(FIF.SYNC)
        self.btn_refresh_ip.clicked.connect(self._refresh_ip)
        ip_header.addWidget(self.btn_refresh_ip)
        ip_layout.addLayout(ip_header)

        self.ip_detail = CaptionLabel('')
        self.ip_detail.setStyleSheet(f'color: {_text_secondary()};')
        ip_layout.addWidget(self.ip_detail)
        self._content_layout.addWidget(ip_card)

        # DNS 记录卡片
        self.status_card = ThemedCardWidget(radius=8)
        status_layout = QVBoxLayout(self.status_card)
        status_layout.setContentsMargins(16, 12, 16, 12)
        status_layout.addWidget(StrongBodyLabel('DNS 记录'))
        self.record_text = BodyLabel('未检查')
        self.record_text.setWordWrap(True)
        status_layout.addWidget(self.record_text)
        self._content_layout.addWidget(self.status_card)

        self._content_layout.addStretch()

        btn_layout = QHBoxLayout()
        self.btn_update = PrimaryPushButton(FIF.SYNC, '立即同步')
        self.btn_update.clicked.connect(self._do_update)
        btn_layout.addWidget(self.btn_update)
        btn_layout.addStretch()
        self.btn_close = PushButton('关闭')
        self.btn_close.clicked.connect(self.accept)
        btn_layout.addWidget(self.btn_close)
        self._content_layout.addLayout(btn_layout)

        self._refresh_status()

    def _on_theme_changed(self):
        for cw in self.findChildren(ThemedCardWidget):
            try:
                cw.update()
            except RuntimeError:
                pass
        if getattr(self, 'ip_detail', None) is not None:
            set_themed_label_style(self.ip_detail, _text_secondary())
        if getattr(self, 'record_text', None) is not None:
            col = _text_primary() if getattr(self, '_records', None) else _text_secondary()
            set_themed_label_style(self.record_text, col)

    def _refresh_status(self):
        ddns = _get_ddns_config()
        if not ddns.get('access_key_id') or not ddns.get('domain'):
            self.cfg_text.setText('DDNS 未配置，请先在配置中设置阿里云信息')
            self.btn_update.setEnabled(False)
            return

        rr = ddns.get('rr', '@')
        domain = ddns.get('domain', '')
        type_ = ddns.get('type', 'A')
        updated = ddns.get('updated_at', '从未更新')
        adapter_name = ddns.get('adapter_name', '')

        self.cfg_text.setText(
            f'域名: {rr}.{domain}\n记录类型: {type_}\n适配器: {adapter_name or "自动"}\n最后更新: {updated}'
        )
        self.btn_update.setEnabled(True)
        self._refresh_ip()
        self._refresh_dns_records()

    def _refresh_ip(self):
        ddns = _get_ddns_config()
        adapter_name = ddns.get('adapter_name', '')
        gen = getattr(self, '_ip_req_gen', 0) + 1
        self._ip_req_gen = gen
        self.ip_label.setText('内网 IP: 查询中…')

        def on_done(result):
            if self._closed or gen != getattr(self, '_ip_req_gen', 0):
                return
            ip = None if isinstance(result, Exception) else result
            try:
                if ip:
                    self.ip_label.setText(f'内网 IP: {ip}')
                    self._current_ip = ip
                    self.ip_detail.setText(
                        f'适配器: {adapter_name or "自动选择"}  |  {datetime.now().strftime("%H:%M:%S")}'
                    )
                else:
                    self.ip_label.setText('内网 IP: 获取失败')
                    self._current_ip = None
                    self.ip_detail.setText('无法获取适配器 IP，请检查网络连接')
            except RuntimeError:
                pass

        run_bg(lambda: get_current_ip(adapter_name), 'DDNS获取内网IP', on_done)

    def _refresh_dns_records(self):
        ddns = _get_ddns_config()
        if not ddns.get('access_key_id'):
            self.record_text.setText('未配置认证信息')
            return
        gen = getattr(self, '_dns_req_gen', 0) + 1
        self._dns_req_gen = gen
        self.record_text.setText('正在查询 DNS 记录…')

        def job():
            return ddns_get_records(
                ddns['access_key_id'], ddns['access_key_secret'],
                ddns['domain'], ddns.get('rr', ''), ddns.get('type', 'A'),
            )

        def on_done(result):
            if self._closed or gen != getattr(self, '_dns_req_gen', 0):
                return
            try:
                if isinstance(result, Exception):
                    self.record_text.setText(f'查询失败: {str(result)[:100]}')
                    self._records = []
                    return
                records = result or []
                if records:
                    lines = []
                    for r in records[:5]:
                        val = r.get('Value', '?')
                        rr = r.get('RR', '?')
                        lines.append(f'  {rr}.{ddns["domain"]}  →  {val}')
                    text = f'找到 {len(records)} 条记录:\n' + '\n'.join(lines)
                    if len(records) > 5:
                        text += '\n  …更多'
                    self.record_text.setText(text)
                    self._records = records
                else:
                    self.record_text.setText('没有找到匹配的记录')
                    self.record_text.setStyleSheet(f'color: {_text_secondary()};')
                    self._records = []
            except RuntimeError:
                pass

        run_bg(job, 'DDNS查询DNS记录', on_done)

    def _do_update(self):
        if getattr(self, '_updating', False):
            return
        ddns = _get_ddns_config()
        if not getattr(self, '_current_ip', None):
            InfoBar.warning(title='无内网 IP', content='无法获取适配器 IP，请稍后再试', parent=self)
            return

        ip = self._current_ip
        ak_id = ddns.get('access_key_id', '')
        ak_secret = ddns.get('access_key_secret', '')
        domain = ddns.get('domain', '')
        rr = ddns.get('rr', '@')
        type_ = ddns.get('type', 'A')
        ttl = int(ddns.get('ttl', 600))

        self._updating = True
        self.btn_update.setEnabled(False)
        self.btn_update.setText('同步中…')
        self.record_text.setText('正在同步…')

        cached_records = getattr(self, '_records', None)
        existing = list(cached_records) if isinstance(cached_records, list) and cached_records else None

        def job():
            records = existing or ddns_get_records(ak_id, ak_secret, domain, rr, type_)
            target_rr = rr or '@'
            matched = [r for r in records if r.get('RR', '') == target_rr]

            if matched:
                record = matched[0]
                current_value = record.get('Value', '')
                if current_value == ip:
                    return ('no_change', f'IP 未变更 ({ip})')
                ok, msg = ddns_update_record(ak_id, ak_secret, record['RecordId'],
                                             target_rr, type_, ip, ttl)
                return ('updated' if ok else 'error', msg)
            ok, msg = ddns_add_record(ak_id, ak_secret, domain, target_rr, type_, ip, ttl)
            return ('created' if ok else 'error', msg)

        def on_done(result):
            self._updating = False
            if self._closed:
                return
            try:
                self.btn_update.setEnabled(True)
                self.btn_update.setText('立即同步')
            except RuntimeError:
                return

            if isinstance(result, Exception):
                status, msg = ('error', str(result))
            else:
                status, msg = result

            if status == 'no_change':
                InfoBar.info(title='无需更新', content=msg, parent=self, duration=3000)
            elif status in ('updated', 'created'):
                ddns['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                _set_ddns_config(ddns)
                InfoBar.success(title='同步成功', content=msg, parent=self, duration=3000)
                self._refresh_status()
            else:
                InfoBar.error(title='同步失败', content=msg, parent=self, duration=4000)

        run_bg(job, 'DDNS同步记录', on_done)


# =========================================================================
# Plugin
# =========================================================================

class Plugin:
    @hook
    def start(self, api) -> bool:
        self.api = api
        self.sdk = PluginSDK(api, PLUGIN_NAME)
        self._single_dialogs: dict[str, QDialog] = {}
        self._open_dialogs: list[QDialog] = []
        self._stop_event = threading.Event()
        self.sdk.logger_info('插件已加载')
        return True

    def _close_open_dialogs(self):
        for dlg in list(getattr(self, '_single_dialogs', {}).values()):
            try:
                dlg.close()
            except RuntimeError:
                pass
        if hasattr(self, '_single_dialogs'):
            self._single_dialogs.clear()
        for dlg in list(getattr(self, '_open_dialogs', ())):
            try:
                dlg.close()
            except RuntimeError:
                pass
        if hasattr(self, '_open_dialogs'):
            self._open_dialogs.clear()

    def _track_dialog(self, dlg: QDialog):
        if not hasattr(self, '_open_dialogs'):
            self._open_dialogs = []
        self._open_dialogs.append(dlg)
        weak_self = weakref.ref(self)

        def _remove_ref(*_a, d=dlg, ws=weak_self):
            inst = ws()
            if inst is not None and d in getattr(inst, '_open_dialogs', ()):
                inst._open_dialogs.remove(d)

        dlg.finished.connect(_remove_ref)
        dlg.destroyed.connect(_remove_ref)

    def _show_single_dialog(self, key: str, factory):
        if not hasattr(self, '_single_dialogs'):
            self._single_dialogs = {}
        existing = self._single_dialogs.get(key)
        if existing is not None:
            try:
                if not getattr(existing, '_closed', False) and existing.isVisible():
                    if existing.isMinimized():
                        existing.showNormal()
                    existing.raise_()
                    existing.activateWindow()
                    return existing
            except RuntimeError:
                self._single_dialogs.pop(key, None)

        dlg = factory()
        self._single_dialogs[key] = dlg
        weak_self = weakref.ref(self)

        def _clear_ref(*_a, k=key, d=dlg, ws=weak_self):
            inst = ws()
            if inst is not None and getattr(inst, '_single_dialogs', {}).get(k) is d:
                inst._single_dialogs.pop(k, None)

        dlg.finished.connect(_clear_ref)
        dlg.destroyed.connect(_clear_ref)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    @hook
    def on_disable(self):
        if hasattr(self, '_stop_event'):
            self._stop_event.set()
        self._close_open_dialogs()
        self.sdk.logger_info(f'{PLUGIN_NAME} 禁用')

    @hook
    def on_exit(self):
        if hasattr(self, '_stop_event'):
            self._stop_event.set()
        self._close_open_dialogs()

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        try:
            with open(PLUGIN_PATH / 'readme.md', encoding='utf-8') as f:
                return f.read()
        except Exception as e:
            self.sdk.logger_error(f'读取描述出错: {e}')
            return '切换静态IP插件 - 支持同网段IP扫描、手动配置、阿里云DDNS（内网IP）'

    @hook
    def get_menu(self) -> list[dict]:
        menu = PluginMenu()
        menu.add_funcs([
            {'function': '查看网络信息', 'object': self.show_network_info},
            {'function': '扫描当前网段', 'object': self.scan_subnet},
            {'function': '手动设置IP', 'object': self.manual_set_ip},
            {'function': '恢复DHCP', 'object': self.revert_dhcp},
            {'function': 'DDNS 配置', 'object': self.ddns_config},
            {'function': 'DDNS 状态与同步', 'object': self.ddns_status},
        ])
        return menu.get_all()

    @staticmethod
    def _is_virtual_adapter(name: str) -> bool:
        keywords = ['tailscale', 'loopback', 'virtual', 'bluetooth',
                    'pseudo', 'tunnel', 'vmware', 'vbox', 'hyper-v', 'localhost']
        lower = name.lower()
        return any(k in lower for k in keywords)

    def _get_usable_adapter(self) -> dict | None:
        preferred = _get_preferred_adapter_name()
        all_adapters = get_adapters()

        def has_ip(a):
            return bool(a['ip'])

        if preferred:
            for a in all_adapters:
                if a['name'] == preferred and has_ip(a):
                    return a
        for a in all_adapters:
            if a['ip'] and a['gateway'] and not self._is_virtual_adapter(a['name']):
                return a
        for a in all_adapters:
            if a['ip'] and a['gateway']:
                return a
        for a in all_adapters:
            if has_ip(a):
                return a
        return all_adapters[0] if all_adapters else None

    def show_network_info(self):
        return self._show_single_dialog('network_info', lambda: NetworkInfoDialog())

    def _open_adapter_picker(self, title: str, on_selected, **kwargs):
        sel = AdapterSelectDialog(title, **kwargs)
        self._track_dialog(sel)

        def _on_accepted():
            try:
                adapter = sel.selected_adapter()
            except RuntimeError:
                return
            if adapter:
                on_selected(adapter)

        sel.accepted.connect(_on_accepted)
        sel.show()
        sel.raise_()
        sel.activateWindow()
        return sel

    def _open_scan_result_for_adapter(self, adapter: dict):
        if not adapter or not adapter.get('ip') or not adapter.get('mask'):
            return
        net = calc_network(adapter['ip'], adapter['mask'])
        if not net:
            logger.warning(f'[{PLUGIN_NAME}] 无法计算子网范围: {adapter.get("ip")}/{adapter.get("mask")}')
            return
        # 获取子网内所有可用 IP
        from plugin_sdk import PluginSDK
        PluginSDK(self.api, PLUGIN_NAME).logger_info(f'扫描网段: {net}')
        ips = select_subnet_scan_ips(net, adapter['ip'], max_scan=254)

        if not ips:
            logger.info(f'[{PLUGIN_NAME}] 子网内没有可用 IP: {net}')
            return

        dlg = ScanResultDialog(adapter, ips, f'全子网扫描 (共 {len(ips)} 个)',
                               on_ip_set=lambda: self._do_after_ip_set(adapter['name']))
        self._track_dialog(dlg)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def scan_subnet(self):
        """扫描当前网段所有 IP（非模态）"""
        return self._open_adapter_picker('选择适配器', self._open_scan_result_for_adapter)

    def _do_after_ip_set(self, adapter_name: str):
        """IP 设置完成后后台重试 DDNS 同步（网络变更后需等待连通）"""
        _set_preferred_adapter_name(adapter_name)
        self.sdk.logger_info(f'IP 已变更到 {adapter_name}，DDNS 将在后台重试同步')

        ddns_cfg = _get_ddns_config()
        if not ddns_cfg.get('access_key_id') or not ddns_cfg.get('domain'):
            return

        stop_event = getattr(self, '_stop_event', None)
        if stop_event is None:
            stop_event = threading.Event()
            self._stop_event = stop_event

        def do_ddns_with_retry():
            for attempt in range(3):
                if stop_event.is_set():
                    return
                try:
                    cur_ip = get_current_ip(adapter_name)
                    if not cur_ip:
                        if stop_event.wait(5):
                            return
                        continue

                    cfg = dict(ddns_cfg)
                    ak_id = cfg['access_key_id']
                    ak_secret = cfg['access_key_secret']
                    domain = cfg['domain']
                    rr = cfg.get('rr', '@')
                    type_ = cfg.get('type', 'A')
                    ttl = int(cfg.get('ttl', 600))
                    records = ddns_get_records(ak_id, ak_secret, domain, rr, type_)
                    matched = [r for r in records if r.get('RR', '') == rr]
                    if matched:
                        record = matched[0]
                        if record.get('Value') != cur_ip:
                            ok, msg = ddns_update_record(ak_id, ak_secret, record['RecordId'],
                                                         rr, type_, cur_ip, ttl)
                            if ok:
                                d = _get_ddns_config()
                                d['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                                _set_ddns_config(d)
                                logger.info(f'[{PLUGIN_NAME}] DDNS 同步成功: {rr}.{domain} → {cur_ip}')
                                return
                    else:
                        ok, msg = ddns_add_record(ak_id, ak_secret, domain, rr, type_, cur_ip, ttl)
                        if ok:
                            d = _get_ddns_config()
                            d['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                            _set_ddns_config(d)
                            logger.info(f'[{PLUGIN_NAME}] DDNS 记录已添加: {rr}.{domain} → {cur_ip}')
                            return
                except Exception as e:
                    logger.error(f'[{PLUGIN_NAME}] DDNS 尝试 {attempt+1}/3 失败: {e}')
                    if stop_event.wait(10):
                        return
                else:
                    return
            logger.error(f'[{PLUGIN_NAME}] DDNS 同步失败（3 次重试后放弃）')

        threading.Thread(target=do_ddns_with_retry, name='switch_ip_ddns_retry', daemon=True).start()

    def manual_set_ip(self):
        if not _ensure_admin('手动设置 IP'):
            return
        if getattr(self, '_ip_action_busy', False):
            return
        self._ip_action_busy = True

        def on_adapter(result):
            self._ip_action_busy = False
            adapter = None if isinstance(result, Exception) else result
            if not adapter:
                logger.warning(f'[{PLUGIN_NAME}] 未检测到任何网络适配器')
                return
            dlg = ManualIpDialog(adapter)
            self._track_dialog(dlg)

            def _on_accepted():
                try:
                    preferred = dlg.combo_adapter.currentText()
                    ip_val = dlg.edit_ip.text()
                except RuntimeError:
                    return
                self.sdk.logger_info(f'静态IP设置成功: {preferred} -> {ip_val}')
                self._do_after_ip_set(preferred)

            dlg.accepted.connect(_on_accepted)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()

        run_bg(self._get_usable_adapter, '获取可用适配器', on_adapter)

    def revert_dhcp(self):
        if not _ensure_admin('恢复 DHCP'):
            return
        if getattr(self, '_ip_action_busy', False):
            return

        def _on_selected(adapter: dict):
            if not self.sdk.show_confirm(
                '恢复 DHCP',
                f'确定要将「{adapter["name"]}」恢复为 DHCP 自动获取 IP 吗？\n当前 IP: {adapter["ip"] or "未设置"}'
            ):
                return

            self._ip_action_busy = True

            def on_done(result):
                self._ip_action_busy = False
                if isinstance(result, Exception):
                    self.sdk.logger_error(f'恢复 DHCP 失败: {result}')
                    return
                ok, msg = result
                if ok:
                    self.sdk.logger_info(f'DHCP 恢复成功: {adapter["name"]}')
                    self._do_after_ip_set(adapter['name'])
                else:
                    self.sdk.logger_error(f'恢复 DHCP 失败: {msg}')

            run_bg(lambda: set_dhcp(adapter['name']), '恢复DHCP', on_done)

        return self._open_adapter_picker(
            '恢复 DHCP',
            _on_selected,
            tip='将把该适配器恢复为 DHCP 自动获取 IP',
            ok_text='下一步', ok_icon=FIF.ACCEPT,
        )

    # ── DDNS ──

    def ddns_config(self):
        return self._show_single_dialog('ddns_config', lambda: DdnsConfigDialog())

    def ddns_status(self):
        return self._show_single_dialog('ddns_status', lambda: DdnsStatusDialog())
