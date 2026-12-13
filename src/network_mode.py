"""网络工作模式、校园网探测、WebVPN 代理生效判定、智能开链与共享凭据解析。"""

from __future__ import annotations

import base64
import ipaddress
import os
from dataclasses import dataclass, field
from typing import Iterable, Optional
from urllib.parse import urlsplit

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from src.config import CfgParse
from src.logging_config import logger


NETWORK_MODE_AUTO = "auto"
NETWORK_MODE_PROXY_ONLY = "proxy_only"
NETWORK_MODE_CAMPUS_ONLY = "campus_only"

NETWORK_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    (NETWORK_MODE_AUTO, "自动感知（推荐）"),
    (NETWORK_MODE_PROXY_ONLY, "仅校外代理模式（不使用校园网）"),
    (NETWORK_MODE_CAMPUS_ONLY, "仅校园网模式"),
)

_VALID_NETWORK_MODES = frozenset(m for m, _ in NETWORK_MODE_OPTIONS)

_DEFAULT_CAMPUS_DOMAINS = ("stu.edu.cn",)
_DEFAULT_ACADEMIC_DOMAINS = (
    "cnki.net",
    "wanfangdata.com.cn",
    "cqvip.com",
    "ieee.org",
    "sciencedirect.com",
    "springer.com",
    "springernature.com",
    "wiley.com",
    "acm.org",
    "nature.com",
    "science.org",
    "webofscience.com",
    "scopus.com",
    "elsevier.com",
    "tandfonline.com",
    "sagepub.com",
    "aps.org",
    "acs.org",
    "rsc.org",
)
_DEFAULT_BYPASS_DOMAINS = (
    "webvpn.stu.edu.cn",
    "1.1.1.2",
    "a.stu.edu.cn",
    "geetest.com",
    "geevisit.com",
)


def normalize_network_mode(val) -> str:
    v = str(val or NETWORK_MODE_AUTO).strip().lower()
    return v if v in _VALID_NETWORK_MODES else NETWORK_MODE_AUTO


def network_mode_label(mode: str) -> str:
    norm = normalize_network_mode(mode)
    for k, label in NETWORK_MODE_OPTIONS:
        if k == norm:
            return label
    return "自动感知（推荐）"


_STU_PORTAL_BODY_MARKERS = (
    "用户名称",
    "日流量额",
    "当天流量",
    "请求剩余流量时出错",
    "临时",
    "上网认证系统",
    "pcauth.js",
    "logic_new.js",
    "ac_portal",
)


def _is_stu_portal_response(resp) -> bool:
    """校验响应是否来自汕大校园网认证门户（过滤公网 Cloudflare 1.1.1.2 与外网 Captive Portal）。"""
    server = (resp.headers.get("Server") or "").lower()
    if "cloudflare" in server:
        return False

    set_cookie = (resp.headers.get("Set-Cookie") or "").lower()
    if "authsessid=" in set_cookie:
        return True

    if 300 <= resp.status_code < 400:
        loc = (resp.headers.get("Location") or "").lower()
        return ("a.stu.edu.cn" in loc) or ("/ac_portal/" in loc)

    if resp.status_code == 200:
        body = (resp.content or b"").decode("utf-8", errors="replace")
        return any(marker in body for marker in _STU_PORTAL_BODY_MARKERS)

    return False


def probe_campus_network(timeout: float = 2.0) -> bool:
    """静默、短超时探测校园网认证门户 a.stu.edu.cn 是否直连可达（绕过系统代理）。"""
    t = max(0.3, float(timeout or 2.0))
    req_timeout = (min(1.5, t), t)
    sess = requests.Session()
    sess.trust_env = False
    sess.verify = False
    try:
        # 1. 优先 POST /ac_portal/userflux（GET 会返回 403 Forbidden），已登录校园网时单次请求即可命中
        r = sess.post(
            "https://a.stu.edu.cn/ac_portal/userflux",
            timeout=req_timeout,
            allow_redirects=False,
        )
        if _is_stu_portal_response(r):
            return True
        if "cloudflare" in (r.headers.get("Server") or "").lower():
            return False

        # 2. 兜底 GET 认证登录页（复用同一长连接，覆盖校内未认证时 userflux 返回 403/空包的场景）
        r2 = sess.get(
            "https://a.stu.edu.cn/ac_portal/default/pc.html",
            timeout=req_timeout,
            allow_redirects=False,
        )
        return _is_stu_portal_response(r2)
    except requests.exceptions.RequestException as e:
        logger.debug(f"校园网轻探测不可达（可能处于非校园网环境）: {e}")
        return False
    except Exception as e:
        logger.debug(f"校园网轻探测异常: {e}")
        return False
    finally:
        try:
            sess.close()
        except Exception:
            pass


def _domain_matches(host: str, rule: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    d = (rule or "").strip().lower().lstrip("*.").rstrip(".")
    if not h or not d:
        return False
    return h == d or h.endswith("." + d)


def _ip_in_cidrs(ip_obj, cidrs: Iterable[str]) -> bool:
    for raw in cidrs or ():
        try:
            net = ipaddress.ip_network(str(raw).strip(), strict=False)
            if ip_obj in net:
                return True
        except ValueError:
            continue
    return False


@dataclass(frozen=True)
class ProxyEffectiveStatus:
    """WebVPN 全局代理插件状态快照及严格生效判定模型。"""

    plugin_enabled: bool = False
    daemon_running: bool = False
    twfid_valid: bool = False
    mode: str = ""
    mode_label: str = "未运行"
    proxy_running: bool = False
    system_proxy_active: bool = False
    tun_running: bool = False
    clash_bridge_active: bool = False
    clash_override_trusted: bool = False
    include_academic: bool = True
    proxy_domains: tuple[str, ...] = field(default_factory=lambda: _DEFAULT_CAMPUS_DOMAINS)
    academic_domains: tuple[str, ...] = field(default_factory=lambda: _DEFAULT_ACADEMIC_DOMAINS)
    bypass_domains: tuple[str, ...] = field(default_factory=lambda: _DEFAULT_BYPASS_DOMAINS)
    proxy_addr: str = ""
    ca_cert_path: str = ""
    ca_installed: bool = False
    local_lan_subnets: tuple[str, ...] = ()

    @property
    def is_effective(self) -> bool:
        """严格接管判定：内核运行 + TWFID 有效 + 非直连模式 + (系统代理/TUN/Clash 接力/显式信任 Clash 脚本)。"""
        if not (self.plugin_enabled and self.daemon_running and self.twfid_valid):
            return False
        if self.mode not in ("campus", "all"):
            return False
        return bool(
            self.system_proxy_active
            or self.tun_running
            or self.clash_bridge_active
            or (self.clash_override_trusted and self.proxy_running)
        )

    @property
    def takeover_label(self) -> str:
        if self.tun_running:
            return "TUN"
        if self.clash_bridge_active:
            return "Clash 接力"
        if self.system_proxy_active:
            return "系统代理"
        if self.clash_override_trusted and self.proxy_running:
            return "Clash 脚本"
        return "未接管"

    def covers_url(self, url: str) -> bool:
        """判断当前生效的代理是否覆盖目标 URL（覆盖时可直接原址打开，无需 WebVPN 改写）。"""
        if not self.is_effective:
            return False
        raw = str(url or "").strip()
        if not raw:
            return False
        try:
            parsed = urlsplit(raw)
        except ValueError:
            return False
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        if not host:
            return False
        if host in ("localhost", "127.0.0.1", "::1"):
            return False
        if _domain_matches(host, "webvpn.stu.edu.cn"):
            return False
        for b in self.bypass_domains:
            if _domain_matches(host, b):
                return False

        # IP 地址处理：本地局域网直连避让优先
        try:
            ip_obj = ipaddress.ip_address(host)
        except ValueError:
            ip_obj = None

        if ip_obj is not None:
            if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast:
                return False
            if _ip_in_cidrs(ip_obj, self.local_lan_subnets):
                return False
            if self.mode == "all":
                return True
            return bool(ip_obj.is_private)

        if self.mode == "all":
            return True

        # campus 模式
        for d in self.proxy_domains:
            if _domain_matches(host, d):
                return True
        if self.include_academic:
            for d in self.academic_domains:
                if _domain_matches(host, d):
                    return True
        return False

    @classmethod
    def from_dict(cls, raw: Optional[dict]) -> Optional["ProxyEffectiveStatus"]:
        if not isinstance(raw, dict):
            return None
        return cls(
            plugin_enabled=bool(raw.get("plugin_enabled", True)),
            daemon_running=bool(raw.get("daemon_running", False)),
            twfid_valid=bool(raw.get("twfid_valid", False)),
            mode=str(raw.get("mode") or ""),
            mode_label=str(raw.get("mode_label") or "未运行"),
            proxy_running=bool(raw.get("proxy_running", False)),
            system_proxy_active=bool(raw.get("system_proxy_active", False)),
            tun_running=bool(raw.get("tun_running", False)),
            clash_bridge_active=bool(raw.get("clash_bridge_active", False)),
            clash_override_trusted=bool(raw.get("clash_override_trusted", False)),
            include_academic=bool(raw.get("include_academic", True)),
            proxy_domains=tuple(raw.get("proxy_domains") or _DEFAULT_CAMPUS_DOMAINS),
            academic_domains=tuple(raw.get("academic_domains") or _DEFAULT_ACADEMIC_DOMAINS),
            bypass_domains=tuple(raw.get("bypass_domains") or _DEFAULT_BYPASS_DOMAINS),
            proxy_addr=str(raw.get("proxy_addr") or ""),
            ca_cert_path=str(raw.get("ca_cert_path") or ""),
            ca_installed=bool(raw.get("ca_installed", False)),
            local_lan_subnets=tuple(raw.get("local_lan_subnets") or ()),
        )


def _decode_b64_safe(raw) -> str:
    if not raw:
        return ""
    try:
        return base64.b64decode(str(raw).encode("utf-8")).decode("utf-8")
    except Exception:
        return ""


def resolve_shared_stu_credentials(
    cfg_dir: str,
    main_cfg_path: str,
    wifi_obj=None,
    webvpn_obj=None,
) -> tuple[str, str, str]:
    """统一解析汕大账号凭据：优先当前校园网账号，未配置时回退 WebVPN 账号。

    Returns:
        (username, password, source) 其中 source 为 "wifi" | "webvpn" | ""
    """
    main_cfg = None
    try:
        if main_cfg_path and os.path.exists(main_cfg_path):
            main_cfg = CfgParse(main_cfg_path)
    except Exception:
        main_cfg = None

    # 1. 当前激活的校园网账号文件
    if cfg_dir:
        try:
            idx = int(main_cfg.get("main", "current_account", 0) or 0) if main_cfg else 0
        except Exception:
            idx = 0
        acc_path = os.path.join(cfg_dir, f"account_{idx}.toml")
        if os.path.exists(acc_path):
            try:
                acc_cfg = CfgParse(acc_path)
                name = str(acc_cfg.get("setting", "name", "") or "").strip()
                pwd = _decode_b64_safe(acc_cfg.get("setting", "password", ""))
                if name and pwd:
                    return name, pwd, "wifi"
            except Exception:
                pass

    # 2. 内存中的 wifi 对象
    if wifi_obj is not None:
        w_name = str(getattr(wifi_obj, "name", "") or "").strip()
        w_pwd = str(getattr(wifi_obj, "password", "") or "")
        if w_name and w_pwd:
            return w_name, w_pwd, "wifi"

    # 3. 回退到 main.toml [webvpn]
    if main_cfg is not None:
        try:
            v_name = str(main_cfg.get("webvpn", "name", "") or "").strip()
            v_pwd = _decode_b64_safe(main_cfg.get("webvpn", "password", ""))
            if v_name and v_pwd:
                return v_name, v_pwd, "webvpn"
        except Exception:
            pass

    # 4. 内存中的 webvpn 对象
    if webvpn_obj is not None:
        v_name = str(getattr(webvpn_obj, "name", "") or "").strip()
        v_pwd = str(getattr(webvpn_obj, "password", "") or "")
        if v_name and v_pwd:
            return v_name, v_pwd, "webvpn"

    return "", "", ""
