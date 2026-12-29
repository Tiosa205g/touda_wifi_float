"""网络工作模式、校园网探测、WebVPN 代理生效判定、智能开链与共享凭据解析。"""

from __future__ import annotations

import base64
import ipaddress
import json
import os
from dataclasses import dataclass, field
from typing import Iterable, Optional
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from src.config import CfgParse
from src.logging_config import logger


NETWORK_MODE_AUTO = "auto"
NETWORK_MODE_PROXY_ONLY = "proxy_only"
NETWORK_MODE_CAMPUS_ONLY = "campus_only"
SSO_BYPASS_HEADER_NAME = "X-STU-SSO-Bypass"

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
    "临时用户",
    "不能查看流量信息",
    "上网认证系统",
    "pcauth.js",
    "logic_new.js",
    "ac_portal",
)


@dataclass(frozen=True)
class CampusProbeResult:
    """校园网探测结果：区分明确校内、明确校外（Cloudflare/非汕大门户）与瞬态超时。"""

    on_campus: bool
    definite: bool
    reason: str = ""
    userflux_body: Optional[str] = None
    online_hint: Optional[bool] = None
    online_username: str = ""

    @property
    def online_info(self) -> Optional[dict]:
        if self.online_hint is None:
            return None
        return {
            "success": True,
            "online": int(self.online_hint),
            "username": self.online_username,
        }


def _safe_header_str(resp, key: str) -> str:
    try:
        headers = getattr(resp, "headers", None)
        if headers is None:
            return ""
        val = headers.get(key)
        return val if isinstance(val, str) else ""
    except Exception:
        return ""


def _is_cloudflare_response(resp) -> bool:
    """判断响应是否明确来自公网 Cloudflare 1.1.1.2。"""
    server = _safe_header_str(resp, "Server").lower()
    if "cloudflare" in server:
        return True
    status = getattr(resp, "status_code", None)
    if isinstance(status, int) and 300 <= status < 400:
        loc = _safe_header_str(resp, "Location").lower()
        if "one.one.one.one" in loc:
            return True
    return False


def _parse_online_check_json(resp) -> Optional[dict]:
    """解析汕大门户 login.php (opr=online_check) 返回的 JSON。"""
    if _is_cloudflare_response(resp):
        return None
    status = getattr(resp, "status_code", None)
    if not isinstance(status, int) or status != 200:
        return None
    raw = getattr(resp, "content", None)
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        return None
    try:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text.startswith("{"):
            return None
        data = json.loads(text)
    except Exception:
        return None
    if (
        isinstance(data, dict)
        and "success" in data
        and "online" in data
        and isinstance(data.get("online"), (int, bool))
    ):
        return data
    return None


def _is_stu_portal_response(resp) -> bool:
    """校验响应是否来自汕大校园网认证门户（过滤公网 Cloudflare 1.1.1.2 与外网 Captive Portal）。"""
    if _is_cloudflare_response(resp):
        return False

    set_cookie = _safe_header_str(resp, "Set-Cookie").lower()
    if "authsessid=" in set_cookie:
        return True

    status = getattr(resp, "status_code", None)
    if not isinstance(status, int):
        return False

    if 300 <= status < 400:
        loc = _safe_header_str(resp, "Location").lower()
        return (
            ("a.stu.edu.cn" in loc)
            or ("/ac_portal/" in loc)
            or ("1.1.1.2" in loc and "/index.htm" in loc)
        )

    if status == 200:
        if _parse_online_check_json(resp) is not None:
            return True
        raw = getattr(resp, "content", None)
        if not isinstance(raw, (bytes, bytearray)):
            return False
        body = raw.decode("utf-8", errors="replace")
        return any(marker in body for marker in _STU_PORTAL_BODY_MARKERS)

    return False


def probe_campus_network_detail(timeout: float = 2.0) -> CampusProbeResult:
    """静默、短超时探测校园网认证门户 a.stu.edu.cn 是否直连可达（绕过系统代理）。

    分三阶段兼顾速度、准确性与无限流阶段丢包容错：
    1. POST https://a.stu.edu.cn/ac_portal/userflux（单次即可命中并复用正文；命中 Cloudflare 立即判校外）
    2. GET  https://a.stu.edu.cn/ac_portal/default/pc.html（仅在 Stage 1 返回非 STU 的 HTTP 响应如 403 时兜底）
    3. 仅当 Stage 1/2 发生网络/TLS 超时时，降级至无 TLS 握手的明文 HTTP 轻探测
       （online_check -> http://a.stu.edu.cn/ -> http://1.1.1.2/）
    """
    t = max(0.3, float(timeout or 2.0))
    req_timeout = (min(2.0, t), t)
    http_timeout = (min(1.5, t), min(2.0, t))
    sess = requests.Session()
    sess.trust_env = False
    sess.verify = False
    try:
        stage1_http = False
        stage1_err = False

        # Stage 1: POST /ac_portal/userflux
        try:
            r = sess.post(
                "https://a.stu.edu.cn/ac_portal/userflux",
                timeout=req_timeout,
                allow_redirects=False,
            )
            if _is_cloudflare_response(r):
                return CampusProbeResult(False, True, "cloudflare")
            if _is_stu_portal_response(r):
                body = None
                if getattr(r, "status_code", None) == 200 and isinstance(
                    getattr(r, "content", None), (bytes, bytearray)
                ):
                    body = r.content.decode("utf-8", errors="replace")
                return CampusProbeResult(True, True, "userflux", userflux_body=body)
            if isinstance(getattr(r, "status_code", None), int):
                stage1_http = True
        except requests.exceptions.RequestException as e:
            stage1_err = True
            logger.debug(f"校园网 userflux 轻探测异常，准备降级探测: {e}")

        # Stage 2: 仅当 Stage 1 收到真实 HTTP 响应（如 403/非 STU 跳转）时，兜底 GET 认证登录页
        stage2_err = False
        if stage1_http:
            try:
                r2 = sess.get(
                    "https://a.stu.edu.cn/ac_portal/default/pc.html",
                    timeout=req_timeout,
                    allow_redirects=False,
                )
                if _is_cloudflare_response(r2):
                    return CampusProbeResult(False, True, "cloudflare")
                if _is_stu_portal_response(r2):
                    return CampusProbeResult(True, True, "pc_html")
                if isinstance(getattr(r2, "status_code", None), int):
                    return CampusProbeResult(False, True, "non_stu_portal")
            except requests.exceptions.RequestException as e:
                stage2_err = True
                logger.debug(f"校园网 pc.html 兜底探测异常: {e}")

        # Stage 3: 仅当 Stage 1/2 遇到网络/TLS 超时或丢包时，使用无 TLS 开销的明文 HTTP 轻探测
        if stage1_err or stage2_err:
            got_non_stu_http = False

            # 3.1 明文 HTTP online_check（约 20~50ms，无 TLS 握手阻塞）
            try:
                r_chk = sess.post(
                    "http://a.stu.edu.cn/ac_portal/login.php",
                    data={"opr": "online_check"},
                    timeout=http_timeout,
                    allow_redirects=False,
                )
                if _is_cloudflare_response(r_chk):
                    return CampusProbeResult(False, True, "cloudflare")
                parsed = _parse_online_check_json(r_chk)
                if parsed is not None:
                    ok_flag = bool(parsed.get("success"))
                    return CampusProbeResult(
                        True,
                        True,
                        "online_check",
                        online_hint=bool(parsed.get("online")) if ok_flag else None,
                        online_username=str(parsed.get("username") or "").strip() if ok_flag else "",
                    )
                if _is_stu_portal_response(r_chk):
                    return CampusProbeResult(True, True, "online_check_portal")
                if isinstance(getattr(r_chk, "status_code", None), int):
                    got_non_stu_http = True
            except requests.exceptions.RequestException as e:
                logger.debug(f"校园网 HTTP online_check 探测异常: {e}")

            # 3.2 明文 HTTP 根路径跳转
            for reason_tag, url in (
                ("http_root", "http://a.stu.edu.cn/"),
                ("ip_root", "http://1.1.1.2/"),
            ):
                try:
                    r_http = sess.get(
                        url,
                        timeout=http_timeout,
                        allow_redirects=False,
                    )
                    if _is_cloudflare_response(r_http):
                        return CampusProbeResult(False, True, "cloudflare")
                    if _is_stu_portal_response(r_http):
                        return CampusProbeResult(True, True, reason_tag)
                    if isinstance(getattr(r_http, "status_code", None), int):
                        got_non_stu_http = True
                except requests.exceptions.RequestException as e:
                    logger.debug(f"校园网 {reason_tag} 探测异常: {e}")

            if got_non_stu_http:
                return CampusProbeResult(False, True, "non_stu_portal")
            return CampusProbeResult(False, False, "timeout")

        return CampusProbeResult(False, False, "unknown")
    except Exception as e:
        logger.debug(f"校园网轻探测异常: {e}")
        return CampusProbeResult(False, False, "error")
    finally:
        try:
            sess.close()
        except Exception:
            pass


def probe_campus_network(timeout: float = 2.0) -> bool:
    """静默、短超时探测校园网认证门户 a.stu.edu.cn 是否直连可达（绕过系统代理）。"""
    return probe_campus_network_detail(timeout=timeout).on_campus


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


def resolve_sso_bypass_header(api, url: str) -> dict[str, str]:
    """返回目标 SSO 主机所需的本地代理旁路头（非 SSO 主机或未启用时返回空字典）。"""
    if api is None or not url:
        return {}
    try:
        host = (urlsplit(str(url)).hostname or "").strip().lower().rstrip(".")
    except ValueError:
        return {}
    if not host:
        return {}

    try:
        get_svc = getattr(api, "get_sso_service", None)
        svc = get_svc() if callable(get_svc) else None
        get_hdr = getattr(svc, "get_bypass_header", None) if svc is not None else None
        if callable(get_hdr):
            hdr = get_hdr(host)
            if isinstance(hdr, dict):
                cleaned = {str(k): str(v) for k, v in hdr.items() if k and v}
                if cleaned:
                    return cleaned
    except Exception:
        pass

    try:
        proxy_plg = None
        get_plg = getattr(api, "get_plugin", None)
        if callable(get_plg):
            proxy_plg = get_plg("WebVPN代理")
        else:
            pm = getattr(api, "pm", None)
            get_obj = getattr(pm, "get_plugin_object", None) if pm is not None else None
            if callable(get_obj):
                proxy_plg = get_obj("WebVPN代理")
        if proxy_plg is None:
            return {}
        get_st = getattr(proxy_plg, "get_cached_status", None)
        st = get_st() if callable(get_st) else None
        if not isinstance(st, dict):
            return {}
        sso_info = st.get("sso") if isinstance(st.get("sso"), dict) else {}
        if not sso_info.get("enabled"):
            return {}
        sso_host = str(sso_info.get("host") or "sso.stu.edu.cn").strip().lower().rstrip(".")
        if host != sso_host:
            return {}
        token = ""
        get_ctrl = getattr(proxy_plg, "get_control_info", None)
        ctrl = get_ctrl() if callable(get_ctrl) else None
        if isinstance(ctrl, dict):
            token = str(ctrl.get("control_token") or "")
        if not token:
            token = str(getattr(proxy_plg, "_control_token", "") or "")
        if token:
            return {SSO_BYPASS_HEADER_NAME: token}
    except Exception:
        pass
    return {}


class _SSOBypassHTTPAdapter(HTTPAdapter):
    """按跳注入 X-STU-SSO-Bypass，避免 302 跨站点重定向时泄露或遗留旁路头。"""

    def __init__(self, api, *args, **kwargs):
        self._api = api
        super().__init__(*args, **kwargs)

    def add_headers(self, request, **kwargs):
        super().add_headers(request, **kwargs)
        request.headers.pop(SSO_BYPASS_HEADER_NAME, None)
        hdrs = resolve_sso_bypass_header(self._api, getattr(request, "url", "") or "")
        for k, v in hdrs.items():
            request.headers[k] = v


def install_sso_bypass_adapter(session: requests.Session, api) -> None:
    """为 requests.Session 挂载逐跳 SSO 旁路适配器（仅命中 SSO 主机时附加旁路头）。"""
    if session is None or api is None:
        return
    adapter = _SSOBypassHTTPAdapter(api)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
