"""汕头大学水电费管理系统（http://power.stu.edu.cn/）客户端、解析器与原生 Fluent 页面。"""

from __future__ import annotations

import re
import threading
import time
import webbrowser
from typing import Any, Optional
from urllib.parse import urljoin

import requests
import urllib3
from bs4 import BeautifulSoup
from src.network_mode import install_sso_bypass_adapter

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CardWidget,
    ComboBox,
    FluentIcon as FIF,
    IndeterminateProgressBar,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    SegmentedWidget,
    StrongBodyLabel,
    SubtitleLabel,
    TableWidget,
    isDarkTheme,
)

from plugin_sdk import install_row_hover
from src.touda import get_vpn_url, run_bg
from .table_utils import configure_table_columns
from ui.components.frameless_dialog import _theme_colors, show_toast
from ui.components.settings_cards import StatusPill, theme_palette

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _norm_timeout(timeout, *, connect_cap: float = 5.0) -> tuple[float, float]:
    """将单值 timeout 规范为 (connect_timeout, read_timeout)，避免断网/黑洞下双倍等待。"""
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        return (float(timeout[0]), float(timeout[1]))
    val = float(timeout)
    return (min(val, connect_cap), val)

POWER_BASE = "http://power.stu.edu.cn"
POWER_HOME_URL = f"{POWER_BASE}/"
POWER_HEAD_URL = f"{POWER_BASE}/Page/ExtHeadPage.aspx"
POWER_SELFPAY_URL = f"{POWER_BASE}/Page/SelfPay.aspx"
POWER_HISTORY_URL = f"{POWER_BASE}/Page/ExtChargeSearch.aspx"

BILL_STATUS_OPTIONS: tuple[tuple[str, str], ...] = (
    ("-1", "全部状态"),
    ("0", "未缴费"),
    ("1", "已缴费"),
    ("2", "已退款"),
    ("3", "查无缴费人"),
    ("4", "未退款"),
)

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class PowerSystemError(Exception):
    """水电系统登录、网络或解析异常。"""


# =========================================================================
# 纯函数解析器（完整兼容 ExtJS 2.2 空洞数组与 GB2312/GB18030 页面）
# =========================================================================

def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    return str(val).strip()


def _decode_power_response(resp: requests.Response) -> str:
    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)) and raw:
        ct = str((getattr(resp, "headers", None) or {}).get("Content-Type", "")).lower()
        if "utf-8" in ct or "utf8" in ct:
            try:
                return raw.decode("utf-8")
            except UnicodeDecodeError:
                pass
        for enc in ("gb18030", "utf-8"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("gb18030", errors="replace")
    return str(getattr(resp, "text", "") or "")


def _extract_balanced_bracket(text: str, open_pos: int) -> Optional[str]:
    """从 open_pos 处的 '[' 起提取括号配平的完整 JS 数组源码（忽略字符串内部引号/括号）。"""
    n = len(text)
    if open_pos < 0 or open_pos >= n or text[open_pos] != "[":
        return None
    depth = 0
    in_str: Optional[str] = None
    escaped = False
    for idx in range(open_pos, n):
        ch = text[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ("'", '"'):
            in_str = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[open_pos : idx + 1]
    return None


def _parse_js_array_literal(src: str) -> list:
    """递归词法解析 JS 数组字面量，支持单/双引号字符串、数字、布尔/null 与空洞 (,, -> None)。"""
    n = len(src)
    pos = 0

    def skip_ws():
        nonlocal pos
        while pos < n and src[pos] in " \t\r\n":
            pos += 1

    def parse_string(quote: str) -> str:
        nonlocal pos
        pos += 1  # skip opening quote
        out: list[str] = []
        while pos < n:
            ch = src[pos]
            if ch == "\\":
                pos += 1
                if pos >= n:
                    break
                esc = src[pos]
                if esc == "n":
                    out.append("\n")
                elif esc == "r":
                    out.append("\r")
                elif esc == "t":
                    out.append("\t")
                elif esc == "u" and pos + 4 < n:
                    hex_str = src[pos + 1 : pos + 5]
                    try:
                        out.append(chr(int(hex_str, 16)))
                        pos += 4
                    except ValueError:
                        out.append("u")
                else:
                    out.append(esc)
                pos += 1
            elif ch == quote:
                pos += 1
                break
            else:
                out.append(ch)
                pos += 1
        return "".join(out)

    def parse_atom() -> Any:
        nonlocal pos
        start = pos
        while pos < n and src[pos] not in ",]":
            pos += 1
        raw = src[start:pos].strip()
        if not raw or raw in ("null", "undefined"):
            return None
        if raw == "true":
            return True
        if raw == "false":
            return False
        try:
            if "." in raw or "e" in raw.lower():
                return float(raw)
            return int(raw)
        except ValueError:
            return raw

    def parse_array() -> list:
        nonlocal pos
        if pos >= n or src[pos] != "[":
            return []
        pos += 1  # skip '['
        items: list = []
        expect_value = True
        while pos < n:
            skip_ws()
            if pos >= n:
                break
            ch = src[pos]
            if ch == "]":
                pos += 1
                break
            if ch == ",":
                if expect_value:
                    items.append(None)
                pos += 1
                expect_value = True
                continue
            if ch == "[":
                items.append(parse_array())
                expect_value = False
            elif ch in ("'", '"'):
                items.append(parse_string(ch))
                expect_value = False
            else:
                items.append(parse_atom())
                expect_value = False
            skip_ws()
            if pos < n and src[pos] == ",":
                pos += 1
                expect_value = True
        return items

    skip_ws()
    return parse_array()


def parse_js_ext_array(html_text: str, var_name: str) -> list[list]:
    """提取 HTML 中 `Ext.grid.<var_name> = [[...], ...]` 并解析为二维列表。"""
    if not html_text:
        return []
    m = re.search(rf"Ext\.grid\.{re.escape(var_name)}\s*=\s*\[", html_text)
    if not m:
        return []
    bracket_pos = m.end() - 1
    literal = _extract_balanced_bracket(html_text, bracket_pos)
    if not literal:
        return []
    parsed = _parse_js_array_literal(literal)
    return [row for row in parsed if isinstance(row, list)]


def _group_meter_rows(rows: list[dict], include_per_person: bool = False) -> list[dict]:
    """按 headpagegrouping.js 规则按 (address, count_date) 汇总电/水/热水/清洁水用量与费用。"""
    groups: dict[tuple[str, str], dict] = {}
    order: list[tuple[str, str]] = []
    for r in rows:
        key = (r["address"], r["count_date"])
        if key not in groups:
            groups[key] = {
                "address": r["address"],
                "count_date": r["count_date"],
                "power_used": 0.0,
                "water_used": 0.0,
                "hot_water_used": 0.0,
                "clean_water_used": 0.0,
                "power_price": 0.0,
                "water_price": 0.0,
                "hot_water_price": 0.0,
                "clean_water_price": 0.0,
                "total_price": 0.0,
                "actual_person": 1.0,
                "per_person": 0.0,
                "items": [],
            }
            order.append(key)
        g = groups[key]
        g["items"].append(r)
        net_used = max(0.0, r["used"] - r["derate"])
        mname = r["meter_name"]
        fee = r["receivable"]
        if mname == "电表":
            g["power_used"] += net_used
            g["power_price"] += fee
        elif mname == "水表":
            g["water_used"] += net_used
            g["water_price"] += fee
        elif mname == "热水表":
            g["hot_water_used"] += net_used
            g["hot_water_price"] += fee
        elif mname == "清洁水表":
            g["clean_water_used"] += net_used
            g["clean_water_price"] += fee
        else:
            g["total_price"] += fee
        if include_per_person and r.get("actual_person", 0) > 0:
            g["actual_person"] = float(r["actual_person"])

    result = []
    for key in order:
        g = groups[key]
        g["total_price"] = round(
            g["power_price"]
            + g["water_price"]
            + g["hot_water_price"]
            + g["clean_water_price"]
            + g["total_price"],
            2,
        )
        if include_per_person:
            persons = g["actual_person"] if g["actual_person"] > 0 else 1.0
            g["per_person"] = round(g["total_price"] / persons, 2)
        result.append(g)
    return result


def parse_head_page(html_text: str) -> dict:
    """解析 Page/ExtHeadPage.aspx 中的待核对信息 (dummyData) 与待缴费信息 (flowdummyData)。"""
    def _map_row(raw: list, with_person: bool = False) -> dict:
        def _col(idx: int):
            return raw[idx] if idx < len(raw) else None

        item = {
            "address": _safe_str(_col(0)),
            "meter_name": _safe_str(_col(1)),
            "current_code": _safe_float(_col(2)),
            "previous_code": _safe_float(_col(3)),
            "quotiety": _safe_float(_col(4), 1.0),
            "verify": _safe_float(_col(5)),
            "used": _safe_float(_col(6)),
            "derate": _safe_float(_col(7)),
            "unit_price": _safe_float(_col(8)),
            "receivable": _safe_float(_col(9)),
            "count_date": _safe_str(_col(10)),
            "remark": _safe_str(_col(11)),
        }
        if with_person:
            ap = _safe_float(_col(12), 1.0)
            item["actual_person"] = ap if ap > 0 else 1.0
        return item

    check_rows = [_map_row(r, False) for r in parse_js_ext_array(html_text, "dummyData")]
    pay_rows = [_map_row(r, True) for r in parse_js_ext_array(html_text, "flowdummyData")]
    check_groups = _group_meter_rows(check_rows, include_per_person=False)
    pay_groups = _group_meter_rows(pay_rows, include_per_person=True)
    return {
        "check_rows": check_rows,
        "check_groups": check_groups,
        "pay_rows": pay_rows,
        "pay_groups": pay_groups,
    }


def parse_self_pay_page(html_text: str) -> list[dict]:
    """解析 Page/SelfPay.aspx 中的一卡通自助缴费待缴表格 (table#dg)。"""
    if not html_text:
        return []
    soup = BeautifulSoup(html_text, "lxml")
    table = soup.find("table", id="dg")
    if table is None:
        return []
    items: list[dict] = []
    for tr in table.find_all("tr"):
        cls = " ".join(tr.get("class") or [])
        if "fixHeaderStyle" in cls:
            continue
        cells = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(cells) < 4:
            continue
        if cells[0] == "缴费人" and "计量期间" in cells[2]:
            continue
        items.append({
            "payer": cells[0],
            "card_no": cells[1],
            "period": cells[2],
            "amount": _safe_float(cells[3]),
            "has_action": bool(tr.find(["a", "input", "button"])),
        })
    return items


def parse_charge_search_page(html_text: str) -> list[dict]:
    """解析 Page/ExtChargeSearch.aspx 中的历史账单记录 (Ext.grid.dummyData)。"""
    rows = parse_js_ext_array(html_text, "dummyData")
    records: list[dict] = []
    for raw in rows:
        def _col(idx: int):
            return raw[idx] if idx < len(raw) else None

        records.append({
            "address": _safe_str(_col(0)),
            "pay_amount": _safe_float(_col(1)),
            "last_surplus": _safe_float(_col(2)) if _col(2) is not None else None,
            "actual_pay": _safe_float(_col(3)) if _col(3) is not None else None,
            "this_surplus": _safe_float(_col(4)) if _col(4) is not None else None,
            "meter_prop": _safe_str(_col(5)),
            "status": _safe_str(_col(6)),
            "pay_time": _safe_str(_col(7)),
            "payer": _safe_str(_col(8)),
            "operator": _safe_str(_col(9)),
            "resident": _safe_str(_col(10)),
            "count_date": _safe_str(_col(11)),
        })
    return records


def build_power_summary(
    head_data: Optional[dict],
    self_pay_items: Optional[list[dict]],
    history_items: Optional[list[dict]],
) -> dict:
    """汇总水电待核对、待缴费与最近一期账单，生成浮卡摘要角标与提示文本。"""
    head = head_data or {}
    check_groups = list(head.get("check_groups") or [])
    pay_groups = list(head.get("pay_groups") or [])
    self_pay = list(self_pay_items or [])
    history = list(history_items or [])

    check_count = len(check_groups)
    check_total = round(sum(_safe_float(g.get("total_price")) for g in check_groups), 2)

    unpaid_history = [h for h in history if h.get("status") == "未缴费"]
    if self_pay:
        unpaid_count = len(self_pay)
        unpaid_total = round(sum(_safe_float(x.get("amount")) for x in self_pay), 2)
    elif pay_groups:
        unpaid_count = len(pay_groups)
        unpaid_total = round(sum(_safe_float(g.get("per_person") or g.get("total_price")) for g in pay_groups), 2)
    elif unpaid_history:
        unpaid_count = len(unpaid_history)
        unpaid_total = round(sum(_safe_float(x.get("pay_amount")) for x in unpaid_history), 2)
    else:
        unpaid_count = 0
        unpaid_total = 0.0

    latest_bill = history[0] if history else None

    if unpaid_count > 0:
        badge_text = f"待缴 ¥{unpaid_total:.2f}" if unpaid_total > 0 else f"{unpaid_count} 待缴"
        badge_tone = "warning"
        tip = f"水电系统：有 {unpaid_count} 笔待缴费（合计 ¥{unpaid_total:.2f}）"
        if check_count > 0:
            tip += f"，另有 {check_count} 期信息待核对"
    elif check_count > 0:
        badge_text = f"{check_count} 待核对"
        badge_tone = "warning"
        tip = f"水电系统：有 {check_count} 期水电抄表待核对（小计 ¥{check_total:.2f}）"
    else:
        badge_text = "已结清"
        badge_tone = "success"
        if latest_bill:
            tip = (
                f"水电系统：当前已结清\n"
                f"最近一期：{latest_bill.get('count_date', '-')} · ¥{latest_bill.get('pay_amount', 0.0):.2f}（{latest_bill.get('status', '')}）"
            )
        else:
            tip = "水电系统：当前无待核对与待缴费账单"

    return {
        "check_count": check_count,
        "check_total": check_total,
        "unpaid_count": unpaid_count,
        "unpaid_total": unpaid_total,
        "latest_bill": latest_bill,
        "history_count": len(history),
        "badge_text": badge_text,
        "badge_tone": badge_tone,
        "tooltip": tip,
        "updated_at": time.time(),
    }


# =========================================================================
# HTTP 客户端（CAS SSO 自动认证 + 校外代理/WebVPN 适配）
# =========================================================================

class PowerClient:
    """汕大水电费管理系统 HTTP 客户端。"""

    def __init__(self, api=None):
        self.api = api
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._session_epoch = 0
        self._reset_pending = False
        self._close_pending = False
        self.session = requests.Session()
        self.session.trust_env = True
        self.session.verify = False
        self.session.headers.update({"User-Agent": _BROWSER_UA})
        install_sso_bypass_adapter(self.session, api)
        self._logged_user = ""
        self._use_webvpn = False

    def _flush_pending_reset_locked(self) -> int:
        with self._state_lock:
            pending = self._reset_pending
            epoch = self._session_epoch
            self._reset_pending = False
        if pending:
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            self._logged_user = ""
        return epoch

    def _finish_pending_state_locked(self, start_epoch: int):
        with self._state_lock:
            stale = (self._session_epoch != start_epoch)
            reset_pending = self._reset_pending
            close_pending = self._close_pending
            self._reset_pending = False
            self._close_pending = False
        if stale or reset_pending:
            try:
                self.session.cookies.clear()
            except Exception:
                pass
            self._logged_user = ""
        if close_pending:
            try:
                self.session.close()
            except Exception:
                pass

    def close(self):
        """非阻塞关闭会话：若后台请求正持有 _lock，则在请求退出时自动收尾。"""
        with self._state_lock:
            self._session_epoch += 1
            self._close_pending = True
        self._logged_user = ""
        if self._lock.acquire(blocking=False):
            try:
                try:
                    self.session.close()
                except Exception:
                    pass
                with self._state_lock:
                    self._close_pending = False
            finally:
                self._lock.release()

    def reset_session(self):
        """切换账号或改密时非阻塞清空水电系统 SSO 会话与登录用户标记。"""
        with self._state_lock:
            self._session_epoch += 1
            self._reset_pending = True
        self._logged_user = ""
        if self._lock.acquire(blocking=False):
            try:
                try:
                    self.session.cookies.clear()
                except Exception:
                    pass
                self._logged_user = ""
                with self._state_lock:
                    self._reset_pending = False
            finally:
                self._lock.release()

    def _request_proxies(self) -> Optional[dict]:
        api = self.api
        if api is None:
            return None
        try:
            env = api.get_network_env() if callable(getattr(api, "get_network_env", None)) else {}
            if not env.get("in_proxy_mode"):
                return None
            pst = api.get_proxy_status() if callable(getattr(api, "get_proxy_status", None)) else None
            if pst is None or pst.tun_running:
                return None
            if (
                pst.twfid_valid
                and pst.mode in ("campus", "all")
                and (pst.proxy_running or pst.is_effective)
                and pst.proxy_addr
            ):
                addr = pst.proxy_addr
                if not addr.startswith(("http://", "https://")):
                    addr = f"http://{addr}"
                return {"http": addr, "https": addr}
        except Exception:
            pass
        return None

    def _to_webvpn_url(self, url: str) -> Optional[str]:
        webvpn = getattr(self.api, "webvpn", None) if self.api is not None else None
        if webvpn is None:
            return None
        try:
            if not getattr(webvpn, "twfid", ""):
                if getattr(webvpn, "name", "") and getattr(webvpn, "password", "") and getattr(webvpn, "key", ""):
                    webvpn.login()
            twfid = getattr(webvpn, "twfid", "")
            if not twfid:
                return None
            self.session.cookies.set("TWFID", twfid, domain=".webvpn.stu.edu.cn")
            return get_vpn_url(url)
        except Exception:
            return None

    def _req(self, method: str, url: str, *, timeout: float | tuple[float, float] = 12.0, **kwargs) -> requests.Response:
        norm_timeout = _norm_timeout(timeout, connect_cap=5.0)
        if "proxies" not in kwargs:
            px = self._request_proxies()
            if px is not None:
                kwargs["proxies"] = px
        target = url
        if self._use_webvpn:
            vpn_u = self._to_webvpn_url(url)
            if vpn_u:
                target = vpn_u
        try:
            return self.session.request(method, target, timeout=norm_timeout, **kwargs)
        except requests.RequestException:
            if not self._use_webvpn:
                vpn_u = self._to_webvpn_url(url)
                if vpn_u:
                    self._use_webvpn = True
                    return self.session.request(method, vpn_u, timeout=norm_timeout, **kwargs)
            raise

    @staticmethod
    def _is_sso_page(resp: requests.Response, html_text: str) -> bool:
        url = str(getattr(resp, "url", "") or "").lower()
        if "sso.stu.edu.cn" in url or "sso-stu-edu-cn" in url:
            return True
        if 'id="fm1"' in html_text or "id='fm1'" in html_text:
            return True
        return False

    def _login_locked(self, username: str, password: str):
        sso_user = (username or "").strip().lower()
        if "@stu.edu.cn" in sso_user:
            sso_user = sso_user.split("@stu.edu.cn", 1)[0]
        if not sso_user or not password:
            raise PowerSystemError("请先在主程序设置中配置校园网或 WebVPN 账号密码。")

        self.session.cookies.clear()
        self._logged_user = ""

        r = self._req("GET", POWER_HOME_URL, timeout=12.0, allow_redirects=True)
        text = _decode_power_response(r)
        form = None
        if self._is_sso_page(r, text):
            soup = BeautifulSoup(text, "lxml")
            form = soup.find("form", id="fm1")

        if form is None:
            self.session.cookies.clear()
            renew_url = "https://sso.stu.edu.cn/login?service=http%3A%2F%2Fpower.stu.edu.cn%2Fdefault.aspx&renew=true"
            r = self._req("GET", renew_url, timeout=12.0, allow_redirects=True)
            text = _decode_power_response(r)
            if self._is_sso_page(r, text):
                soup = BeautifulSoup(text, "lxml")
                form = soup.find("form", id="fm1")

        if form is None:
            if not self._is_sso_page(r, text):
                raise PowerSystemError(
                    "检测到代理或统一认证会话自动接管了登录态，无法以当前所选账号登录水电系统，请检查 WebVPN 代理 SSO 同步设置后重试。"
                )
            raise PowerSystemError("未找到 STU 统一认证登录表单，可能网络不可达或认证页变更。")

        action = form.get("action") or r.url
        login_url = urljoin(r.url or "https://sso.stu.edu.cn/login", action)
        payload = {
            inp["name"]: inp.get("value", "")
            for inp in form.find_all("input")
            if inp.get("name")
        }
        payload["username"] = sso_user
        payload["password"] = password

        r2 = self._req("POST", login_url, data=payload, timeout=12.0, allow_redirects=True)
        text2 = _decode_power_response(r2)
        if self._is_sso_page(r2, text2):
            raise PowerSystemError("水电系统 SSO 登录未通过，请检查校园网账号密码是否正确。")
        if r2.status_code != 200:
            raise PowerSystemError(f"水电系统返回异常状态码 HTTP {r2.status_code}")
        self._logged_user = sso_user

    def _get_authed_html_locked(self, url: str, username: str, password: str) -> str:
        sso_user = (username or "").strip().lower().split("@stu.edu.cn", 1)[0]
        if self._logged_user != sso_user:
            self._login_locked(username, password)

        r = self._req("GET", url, timeout=12.0, allow_redirects=True)
        html = _decode_power_response(r)
        if self._is_sso_page(r, html):
            self._logged_user = ""
            self._login_locked(username, password)
            r = self._req("GET", url, timeout=12.0, allow_redirects=True)
            html = _decode_power_response(r)
            if self._is_sso_page(r, html):
                raise PowerSystemError("水电系统会话已失效，重新登录后仍无法进入页面。")
        if r.status_code != 200:
            raise PowerSystemError(f"请求水电系统失败（HTTP {r.status_code}）")
        return html

    def fetch_overview(self, username: str, password: str) -> dict:
        """一次拉取待核对/待缴费首页、一卡通自助缴费页与历史账单，并返回汇总结构。"""
        with self._lock:
            start_epoch = self._flush_pending_reset_locked()
            try:
                head_html = self._get_authed_html_locked(POWER_HEAD_URL, username, password)
                self_pay_html = self._get_authed_html_locked(POWER_SELFPAY_URL, username, password)
                history_html = self._get_authed_html_locked(POWER_HISTORY_URL, username, password)
            finally:
                self._finish_pending_state_locked(start_epoch)

        head_data = parse_head_page(head_html)
        self_pay_items = parse_self_pay_page(self_pay_html)
        history_items = parse_charge_search_page(history_html)
        summary = build_power_summary(head_data, self_pay_items, history_items)
        return {
            "head": head_data,
            "self_pay": self_pay_items,
            "history": history_items,
            "summary": summary,
        }

    def resolve_web_url(self, target_url: str = POWER_HOME_URL) -> str:
        """根据当前网络环境决定直接打开原网址还是走 WebVPN 跳转链接。"""
        api = self.api
        if api is not None:
            try:
                env = api.get_network_env() if callable(getattr(api, "get_network_env", None)) else {}
                if env.get("in_proxy_mode"):
                    pst = api.get_proxy_status() if callable(getattr(api, "get_proxy_status", None)) else None
                    if pst is not None and pst.is_effective:
                        return target_url
                if not env.get("on_campus", True):
                    return get_vpn_url(target_url)
            except Exception:
                pass
        return target_url


# =========================================================================
# 原生 Fluent 水电页面（嵌入「汕大助手」主窗口）
# =========================================================================

class PowerPageWidget(QWidget):
    """汕大水电费管理系统原生 Fluent 查询页面。"""

    def __init__(self, plugin, parent=None):
        super().__init__(parent)
        self.plugin = plugin
        self._disposed = False
        self._busy = False
        self._loaded = False
        self._account_gen = 0
        self._data: Optional[dict] = None
        self._history_all: list[dict] = []

        _, _text_c, sec_c, _border = _theme_colors()

        self.setStyleSheet("background: transparent;")
        root_lay = QVBoxLayout(self)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(10)

        # ── 顶部账号状态与操作条 ──
        top_card = CardWidget(self)
        top_lay = QHBoxLayout(top_card)
        top_lay.setContentsMargins(14, 10, 14, 10)
        top_lay.setSpacing(8)

        self.lblTitle = StrongBodyLabel("水电费管理", top_card)
        self.lblAccount = CaptionLabel("", top_card)
        self.lblAccount.setStyleSheet(f"color: {sec_c}; background: transparent;")
        self.pillStatus = StatusPill("未加载", "muted", top_card)
        self.btnRefresh = PrimaryPushButton(FIF.SYNC, "刷新", top_card)
        self.btnRefresh.clicked.connect(lambda *_: self.refresh_data(force=True))
        self.btnSelfPayWeb = PushButton(FIF.SHOPPING_CART, "自助缴费", top_card)
        self.btnSelfPayWeb.setToolTip("在浏览器中打开水电系统一卡通自助缴费页面")
        self.btnSelfPayWeb.clicked.connect(lambda *_: self._open_web(POWER_SELFPAY_URL))
        self.btnOpenWeb = PushButton(FIF.GLOBE, "水电网页", top_card)
        self.btnOpenWeb.setToolTip("在浏览器中打开 http://power.stu.edu.cn/")
        self.btnOpenWeb.clicked.connect(lambda *_: self._open_web(POWER_HOME_URL))
        for _b in (self.btnRefresh, self.btnSelfPayWeb, self.btnOpenWeb):
            _b.setMinimumWidth(max(_b.sizeHint().width(), _b.minimumSizeHint().width()))

        top_lay.addWidget(self.lblTitle)
        top_lay.addWidget(self.lblAccount)
        top_lay.addWidget(self.pillStatus)
        top_lay.addStretch(1)
        top_lay.addWidget(self.btnSelfPayWeb)
        top_lay.addWidget(self.btnOpenWeb)
        top_lay.addWidget(self.btnRefresh)
        root_lay.addWidget(top_card)

        self.progressBar = IndeterminateProgressBar(self)
        self.progressBar.setFixedHeight(3)
        self.progressBar.setVisible(False)
        root_lay.addWidget(self.progressBar)

        # ── 顶部 3 张概览指标卡 ──
        metrics_row = QHBoxLayout()
        metrics_row.setContentsMargins(0, 0, 0, 0)
        metrics_row.setSpacing(10)

        self.cardCheck, self.lblCheckVal, self.lblCheckSub = self._make_metric_card("待核对信息")
        self.cardUnpaid, self.lblUnpaidVal, self.lblUnpaidSub = self._make_metric_card("待缴费账单")
        self.cardLatest, self.lblLatestVal, self.lblLatestSub = self._make_metric_card("最近一期账单")

        metrics_row.addWidget(self.cardCheck, 1)
        metrics_row.addWidget(self.cardUnpaid, 1)
        metrics_row.addWidget(self.cardLatest, 1)
        root_lay.addLayout(metrics_row)

        # ── 子视图切换：待核对与待缴费 / 历史账单 ──
        self.pivot = SegmentedWidget(self)
        self.pivot.addItem("pending", "待核对与待缴费", onClick=lambda: self._switch_sub("pending"))
        self.pivot.addItem("history", "历史账单", onClick=lambda: self._switch_sub("history"))
        root_lay.addWidget(self.pivot)

        self.stack = QStackedWidget(self)
        self.stack.setStyleSheet("background: transparent;")
        self._pending_page = self._build_pending_page()
        self._history_page = self._build_history_page()
        self.stack.addWidget(self._pending_page)
        self.stack.addWidget(self._history_page)
        root_lay.addWidget(self.stack, 1)

        self.pivot.setCurrentItem("history")
        self.stack.setCurrentWidget(self._history_page)

        self._sync_account_header()

        # 若插件启动预热已有当前账号缓存，先秒展示并标记已加载避免 on_activated 重复渲染
        cached = getattr(self.plugin, "_power_cache", None)
        cache_gen = getattr(self.plugin, "_power_cache_gen", None)
        cur_gen = getattr(self.plugin, "_account_gen", 0)
        if isinstance(cached, dict) and cached.get("summary") and (cache_gen is None or cache_gen == cur_gen):
            self._loaded = True
            self._apply_data(cached)

    def _make_metric_card(self, title: str) -> tuple[CardWidget, SubtitleLabel, CaptionLabel]:
        _, _text_c, sec_c, _border = _theme_colors()
        card = CardWidget(self)
        lay = QVBoxLayout(card)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(3)
        lbl_t = CaptionLabel(title, card)
        lbl_t.setStyleSheet(f"color: {sec_c}; background: transparent;")
        lbl_v = SubtitleLabel("—", card)
        lbl_s = CaptionLabel("点击刷新获取最新水电信息", card)
        lbl_s.setStyleSheet(f"color: {sec_c}; background: transparent;")
        lbl_s.setWordWrap(True)
        lay.addWidget(lbl_t)
        lay.addWidget(lbl_v)
        lay.addWidget(lbl_s)
        return card, lbl_v, lbl_s

    def _build_pending_page(self) -> QWidget:
        _, _text_c, sec_c, _border = _theme_colors()
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        self.lblPendingEmpty = CardWidget(page)
        el = QVBoxLayout(self.lblPendingEmpty)
        el.setContentsMargins(20, 24, 20, 24)
        el.setSpacing(6)
        t = StrongBodyLabel("当前无待核对与待缴费账单", self.lblPendingEmpty)
        t.setAlignment(Qt.AlignCenter)
        sub = CaptionLabel("每月水电抄表公示或出账后，这里将展示各表计明细、分项用量与个人应付金额。", self.lblPendingEmpty)
        sub.setAlignment(Qt.AlignCenter)
        sub.setWordWrap(True)
        sub.setStyleSheet(f"color: {sec_c}; background: transparent;")
        el.addWidget(t)
        el.addWidget(sub)
        lay.addWidget(self.lblPendingEmpty)

        self.pendingContent = QWidget(page)
        self.pendingContent.setStyleSheet("background: transparent;")
        pl = QVBoxLayout(self.pendingContent)
        pl.setContentsMargins(0, 0, 0, 0)
        pl.setSpacing(8)

        self.lblGroupSummary = BodyLabel("", self.pendingContent)
        self.lblGroupSummary.setWordWrap(True)
        pl.addWidget(self.lblGroupSummary)

        self.tableMeters = TableWidget(self.pendingContent)
        self.tableMeters.setColumnCount(9)
        self.tableMeters.setHorizontalHeaderLabels(
            ["类型", "宿舍地址", "表类", "上次行码", "本次行码", "使用量", "减免", "费用(元)", "计量区间"]
        )
        self.tableMeters.verticalHeader().hide()
        self.tableMeters.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableMeters.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableMeters.setSelectionMode(QAbstractItemView.SingleSelection)
        configure_table_columns(
            self.tableMeters,
            1,
            {0: 66, 2: 66, 3: 76, 4: 76, 5: 68, 6: 58, 7: 78, 8: 136},
        )
        install_row_hover(self.tableMeters)
        pl.addWidget(self.tableMeters, 1)

        self.selfPayBox = CardWidget(self.pendingContent)
        spl = QVBoxLayout(self.selfPayBox)
        spl.setContentsMargins(12, 10, 12, 10)
        spl.setSpacing(6)
        sp_hdr = QHBoxLayout()
        sp_hdr.addWidget(StrongBodyLabel("一卡通自助缴费待缴列表", self.selfPayBox))
        sp_hdr.addStretch(1)
        btn_go_pay = PrimaryPushButton(FIF.SHOPPING_CART, "前往网页缴费", self.selfPayBox)
        btn_go_pay.clicked.connect(lambda *_: self._open_web(POWER_SELFPAY_URL))
        sp_hdr.addWidget(btn_go_pay)
        spl.addLayout(sp_hdr)

        self.tableSelfPay = TableWidget(self.selfPayBox)
        self.tableSelfPay.setColumnCount(4)
        self.tableSelfPay.setHorizontalHeaderLabels(["缴费人", "缴费账号（卡号）", "计量期间", "水电费(元)"])
        self.tableSelfPay.verticalHeader().hide()
        self.tableSelfPay.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableSelfPay.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableSelfPay.setFixedHeight(130)
        configure_table_columns(
            self.tableSelfPay,
            2,
            {0: 92, 1: 140, 3: 92},
        )
        install_row_hover(self.tableSelfPay)
        spl.addWidget(self.tableSelfPay)
        pl.addWidget(self.selfPayBox)

        self.pendingContent.setVisible(False)
        lay.addWidget(self.pendingContent, 1)
        return page

    def _build_history_page(self) -> QWidget:
        _, _text_c, sec_c, _border = _theme_colors()
        page = QWidget(self.stack)
        page.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        bar = QHBoxLayout()
        bar.setContentsMargins(0, 0, 0, 0)
        bar.setSpacing(8)

        lbl_st = BodyLabel("缴费状态:", page)
        bar.addWidget(lbl_st)

        self.comboStatus = ComboBox(page)
        self.comboStatus.setFixedWidth(132)
        for code, text in BILL_STATUS_OPTIONS:
            self.comboStatus.addItem(text, userData=code)
        self.comboStatus.currentIndexChanged.connect(self._render_history_table)
        bar.addWidget(self.comboStatus)

        self.editKeyword = LineEdit(page)
        self.editKeyword.setPlaceholderText("筛选宿舍地址 / 计量期间 / 缴费方式…")
        self.editKeyword.setClearButtonEnabled(True)
        self.editKeyword.textChanged.connect(self._render_history_table)
        bar.addWidget(self.editKeyword, 1)

        self.lblHistCount = CaptionLabel("", page)
        self.lblHistCount.setStyleSheet(f"color: {sec_c}; background: transparent;")
        bar.addWidget(self.lblHistCount)
        lay.addLayout(bar)

        self.tableHistory = TableWidget(page)
        self.tableHistory.setColumnCount(7)
        self.tableHistory.setHorizontalHeaderLabels(
            ["计量期间", "宿舍地址", "本期应付(元)", "缴费状态", "缴费时间", "缴费方式", "类型"]
        )
        self.tableHistory.verticalHeader().hide()
        self.tableHistory.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tableHistory.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tableHistory.setSelectionMode(QAbstractItemView.SingleSelection)
        configure_table_columns(
            self.tableHistory,
            1,
            {0: 148, 2: 90, 3: 74, 4: 136, 5: 92, 6: 76},
        )
        install_row_hover(self.tableHistory)
        lay.addWidget(self.tableHistory, 1)
        return page

    def _switch_sub(self, key: str):
        if key == "pending":
            self.stack.setCurrentWidget(self._pending_page)
        else:
            self.stack.setCurrentWidget(self._history_page)
        try:
            self.pivot.setCurrentItem(key)
        except Exception:
            pass

    def _open_web(self, url: str):
        try:
            final_url = self.plugin.power_client.resolve_web_url(url)
            webbrowser.open(final_url)
        except Exception as e:
            self.plugin.sdk.logger_error(f"打开水电网页失败: {e}")

    def _sync_account_header(self):
        name = ""
        getter = getattr(self.plugin, "get_current_account", None)
        if callable(getter):
            try:
                acc = getter()
                if isinstance(acc, dict):
                    name = str(acc.get("name") or "").strip()
            except Exception:
                name = ""
        self.lblAccount.setText(f"· {name}" if name else "")

    def on_activated(self):
        """切入水电标签时按需拉取（有当前账号预热缓存则秒展示，否则请求最新数据）。"""
        self._sync_account_header()
        if not self._loaded:
            cached = getattr(self.plugin, "_power_cache", None)
            cache_gen = getattr(self.plugin, "_power_cache_gen", None)
            cur_gen = getattr(self.plugin, "_account_gen", 0)
            if isinstance(cached, dict) and cached.get("summary") and (cache_gen is None or cache_gen == cur_gen):
                self._loaded = True
                self._apply_data(cached)
            else:
                self.refresh_data(force=False)

    def on_account_changed(self, is_active: bool = False, defer_load: bool = False):
        """主程序账号切换后清空旧账号水电缓存与表格，按需重新查询。"""
        self._account_gen += 1
        self._set_busy(False)
        self._loaded = False
        self._data = None
        self._history_all = []
        self._sync_account_header()

        self.lblCheckVal.setText("—")
        self.lblCheckSub.setText("切换账号后刷新中…" if (is_active or defer_load) else "点击刷新获取最新水电信息")
        self.lblUnpaidVal.setText("—")
        self.lblUnpaidSub.setText("切换账号后刷新中…" if (is_active or defer_load) else "点击刷新获取最新水电信息")
        self.lblLatestVal.setText("—")
        self.lblLatestSub.setText("切换账号后刷新中…" if (is_active or defer_load) else "点击刷新获取最新水电信息")
        self.tableMeters.setRowCount(0)
        self.tableSelfPay.setRowCount(0)
        self.tableHistory.setRowCount(0)
        self.lblHistCount.setText("")
        self.lblPendingEmpty.setVisible(True)
        self.pendingContent.setVisible(False)

        if is_active and not defer_load:
            self.refresh_data(force=True)
        elif defer_load:
            self.pillStatus.set_state("切换账号中…", "muted")
        else:
            self.pillStatus.set_state("未加载", "muted")

    def _set_busy(self, busy: bool):
        self._busy = bool(busy)
        self.btnRefresh.setEnabled(not busy)
        if busy:
            self.progressBar.setVisible(True)
            self.progressBar.start()
        else:
            self.progressBar.stop()
            self.progressBar.setVisible(False)

    def refresh_data(self, force: bool = False):
        if self._busy:
            return
        if not force and self._loaded and self._data is not None:
            return
        self._sync_account_header()
        acc = self.plugin.get_current_account()
        name = str(acc.get("name") or "").strip() if isinstance(acc, dict) else ""
        pwd = str(acc.get("pwd") or "") if isinstance(acc, dict) else ""
        if not name or not pwd:
            self.pillStatus.set_state("未配置账号", "warning")
            self.lblCheckVal.setText("未配置")
            self.lblUnpaidVal.setText("未配置")
            self.lblLatestVal.setText("未配置")
            self.lblCheckSub.setText("请先在主程序「设置与引导」配置校园网或 WebVPN 账号")
            return

        gen = self._account_gen
        self._set_busy(True)
        self.pillStatus.set_state("查询中…", "muted")

        def _job():
            return self.plugin.power_client.fetch_overview(name, pwd)

        def _done(res):
            if self._disposed or gen != self._account_gen:
                return
            try:
                self._set_busy(False)
                if isinstance(res, Exception):
                    self.pillStatus.set_state("查询失败", "error")
                    show_toast("error", "水电查询失败", str(res), parent=self.window(), logger=self.plugin.api.logger)
                    return
                self._loaded = True
                self.plugin.update_power_cache(res)
                self._apply_data(res)
            except RuntimeError:
                pass

        run_bg(_job, "水电系统查询", _done)

    def _apply_data(self, data: dict):
        self._data = data
        head = data.get("head") or {}
        self_pay = list(data.get("self_pay") or [])
        history = list(data.get("history") or [])
        summary = data.get("summary") or build_power_summary(head, self_pay, history)

        self._history_all = history
        self.pillStatus.set_state(summary["badge_text"], summary["badge_tone"])

        # 概览卡片
        chk_cnt = summary["check_count"]
        chk_tot = summary["check_total"]
        if chk_cnt > 0:
            self.lblCheckVal.setText(f"{chk_cnt} 期 · ¥{chk_tot:.2f}")
            self.lblCheckSub.setText("请核对各表计行码与用量明细")
        else:
            self.lblCheckVal.setText("无待核对")
            self.lblCheckSub.setText("当前无公示待核对抄表数据")

        unp_cnt = summary["unpaid_count"]
        unp_tot = summary["unpaid_total"]
        if unp_cnt > 0:
            self.lblUnpaidVal.setText(f"¥{unp_tot:.2f}")
            self.lblUnpaidSub.setText(f"共 {unp_cnt} 笔待缴，可点击右上角「一卡通自助缴费」")
        else:
            self.lblUnpaidVal.setText("已结清")
            self.lblUnpaidSub.setText("当前无未缴费水电账单")

        latest = summary.get("latest_bill")
        if latest:
            self.lblLatestVal.setText(f"¥{latest.get('pay_amount', 0.0):.2f}")
            self.lblLatestSub.setText(
                f"{latest.get('count_date', '-')} · {latest.get('status', '')} ({latest.get('operator', '')})"
            )
        else:
            self.lblLatestVal.setText("暂无记录")
            self.lblLatestSub.setText("未查询到历史水电账单")

        # 填充待核对/待缴费视图
        check_rows = list(head.get("check_rows") or [])
        pay_rows = list(head.get("pay_rows") or [])
        check_groups = list(head.get("check_groups") or [])
        pay_groups = list(head.get("pay_groups") or [])
        has_pending = bool(check_rows or pay_rows or self_pay)

        self.lblPendingEmpty.setVisible(not has_pending)
        self.pendingContent.setVisible(has_pending)

        if has_pending:
            summary_lines = []
            for g in check_groups:
                summary_lines.append(
                    f"【待核对】{g['address']}（{g['count_date']}）：用电 {g['power_used']:.1f} / "
                    f"水 {g['water_used']:.1f} / 热水 {g['hot_water_used']:.1f} · 小计 ¥{g['total_price']:.2f}"
                )
            for g in pay_groups:
                summary_lines.append(
                    f"【待缴费】{g['address']}（{int(g['actual_person'])}人，{g['count_date']}）："
                    f"小计 ¥{g['total_price']:.2f} · 个人应付 ¥{g['per_person']:.2f}"
                )
            self.lblGroupSummary.setText("\n".join(summary_lines) if summary_lines else "检测到待缴账单：")

            merged_rows = [("待核对", r) for r in check_rows] + [("待缴费", r) for r in pay_rows]
            self.tableMeters.setUpdatesEnabled(False)
            try:
                self.tableMeters.setRowCount(len(merged_rows))
                self.tableMeters.setVisible(bool(merged_rows))
                for r_idx, (kind, row) in enumerate(merged_rows):
                    vals = [
                        kind,
                        row["address"],
                        row["meter_name"],
                        f"{row['previous_code']:.2f}",
                        f"{row['current_code']:.2f}",
                        f"{row['used']:.2f}",
                        f"{row['derate']:.2f}",
                        f"{row['receivable']:.2f}",
                        row["count_date"],
                    ]
                    for c_idx, txt in enumerate(vals):
                        item = QTableWidgetItem(txt)
                        if c_idx in (0, 2, 3, 4, 5, 6, 7):
                            item.setTextAlignment(Qt.AlignCenter)
                        self.tableMeters.setItem(r_idx, c_idx, item)
            finally:
                self.tableMeters.setUpdatesEnabled(True)

            self.selfPayBox.setVisible(bool(self_pay))
            self.tableSelfPay.setUpdatesEnabled(False)
            try:
                self.tableSelfPay.setRowCount(len(self_pay))
                for r_idx, sp in enumerate(self_pay):
                    vals = [sp["payer"], sp["card_no"], sp["period"], f"{sp['amount']:.2f}"]
                    for c_idx, txt in enumerate(vals):
                        item = QTableWidgetItem(txt)
                        if c_idx in (0, 3):
                            item.setTextAlignment(Qt.AlignCenter)
                        self.tableSelfPay.setItem(r_idx, c_idx, item)
            finally:
                self.tableSelfPay.setUpdatesEnabled(True)

            # 若存在待核对/待缴，自动切换到待办视图提示用户
            self._switch_sub("pending")

        self._render_history_table()

    def _render_history_table(self):
        status_code = self.comboStatus.currentData()
        status_text = self.comboStatus.currentText()
        kw = (self.editKeyword.text() or "").strip().lower()

        filtered = []
        for rec in self._history_all:
            if status_code not in (None, "-1") and rec.get("status") != status_text:
                continue
            if kw:
                hay = f"{rec.get('address', '')} {rec.get('count_date', '')} {rec.get('operator', '')} {rec.get('status', '')}".lower()
                if kw not in hay:
                    continue
            filtered.append(rec)

        total_amt = sum(_safe_float(r.get("pay_amount")) for r in filtered)
        self.lblHistCount.setText(f"共 {len(filtered)} 条 · 合计 ¥{total_amt:.2f}")

        p = theme_palette()
        unpaid_color = QColor(str(p["error_fg"]))
        paid_color = QColor(str(p["success_fg"]))

        self.tableHistory.setUpdatesEnabled(False)
        try:
            self.tableHistory.setRowCount(len(filtered))
            for r_idx, rec in enumerate(filtered):
                vals = [
                    rec.get("count_date", ""),
                    rec.get("address", ""),
                    f"{_safe_float(rec.get('pay_amount')):.2f}",
                    rec.get("status", ""),
                    rec.get("pay_time", ""),
                    rec.get("operator", ""),
                    rec.get("meter_prop", ""),
                ]
                for c_idx, txt in enumerate(vals):
                    item = QTableWidgetItem(txt)
                    if c_idx in (2, 3, 4, 5, 6):
                        item.setTextAlignment(Qt.AlignCenter)
                    if c_idx == 3:
                        if txt == "未缴费":
                            item.setForeground(QBrush(unpaid_color))
                        elif txt == "已缴费":
                            item.setForeground(QBrush(paid_color))
                    self.tableHistory.setItem(r_idx, c_idx, item)
        finally:
            self.tableHistory.setUpdatesEnabled(True)

    def refresh_theme(self):
        p = theme_palette()
        sec_c = str(p["subtext"])
        for lbl in (
            getattr(self, "lblAccount", None),
            getattr(self, "lblHistCount", None),
            getattr(self, "lblCheckSub", None),
            getattr(self, "lblUnpaidSub", None),
            getattr(self, "lblLatestSub", None),
        ):
            if lbl is not None:
                lbl.setStyleSheet(f"color: {sec_c}; background: transparent;")
        if getattr(self, "pillStatus", None) is not None:
            self.pillStatus.refresh_theme()
        if getattr(self, "_data", None) is not None:
            self._render_history_table()

    def dispose(self):
        self._disposed = True
        try:
            self.progressBar.stop()
        except Exception:
            pass
