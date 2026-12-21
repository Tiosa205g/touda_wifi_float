from contextlib import contextmanager
import ipaddress
import json
import logging
import os
import threading
import time
from typing import Optional
from urllib.parse import quote, urljoin, urlsplit
import requests
import re

from PySide6.QtCore import Signal, QObject, QThread, Qt
from PySide6.QtWidgets import QApplication
from lxml import etree

import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from src.logging_config import logger


# 持有运行中的后台线程与中继对象引用，避免调用方未保存返回值导致 QThread/Relay 被提前 GC
_BG_LOCK = threading.Lock()
_ACTIVE_BG_TASKS: set[tuple] = set()
_ACTIVE_RELAYS: set[QObject] = set()
_STUBBORN_BG_TASKS: list[tuple] = []


class _CallbackRelay(QObject):
    """将后台线程结果安全转发回主线程执行普通 Python 回调"""

    def __init__(self, cb):
        super().__init__()
        app = QApplication.instance()
        if app is not None and self.thread() is not app.thread():
            self.moveToThread(app.thread())
        self._cb = cb
        with _BG_LOCK:
            _ACTIVE_RELAYS.add(self)

    def on_done(self, result):
        cb, self._cb = self._cb, None
        try:
            if cb is not None:
                cb(result)
        finally:
            with _BG_LOCK:
                _ACTIVE_RELAYS.discard(self)
            self.deleteLater()


class Worker(QObject):
    finished = Signal(object)  # 任务完成信号，携带返回值或异常对象
    started = Signal()  # 任务开始信号

    def __init__(self, run, run_on_finish=None, run_on_start=None):
        super().__init__()
        self.run = run
        self.run_on_finish = run_on_finish
        self.run_on_start = run_on_start

    def run_task(self):
        self.started.emit()
        if self.run_on_start is not None:
            self.run_on_start()
        try:
            ret = self.run()
        except Exception as e:
            logger.exception(f"Worker task 异常: {e}")
            ret = e

        try:
            if self.run_on_finish is not None:
                self.run_on_finish()
        except Exception:
            logger.exception("Worker run_on_finish 异常")

        self.finished.emit(ret)


def start_worker_in_thread(
    callable_func,
    name_prefix="task",
    on_finished=None,
    log_level=logging.INFO,
    on_finished_conn_type=Qt.AutoConnection,
):
    """创建并启动后台线程执行 callable_func，自动管理线程/Worker 生命周期。

    Args:
        callable_func: 在线程中执行的函数
        name_prefix: 线程命名前缀（用于调试）
        on_finished: 可选回调，接收 callable_func 的返回值，在 cleanup 前执行
        log_level: 任务完成时的日志等级（如 logging.INFO / logging.DEBUG）；传 None 则不输出完成日志
        on_finished_conn_type: on_finished 信号连接类型（默认 AutoConnection）

    Returns:
        (thread, worker): 可供调用方按需连接更多信号
    """
    thread = QThread()
    app = QApplication.instance()
    if app is not None and thread.thread() is not app.thread():
        thread.moveToThread(app.thread())
    thread.setObjectName(name_prefix + "_thread")
    worker = Worker(callable_func)
    worker.moveToThread(thread)
    thread.started.connect(worker.run_task)

    if on_finished:
        worker.finished.connect(on_finished, on_finished_conn_type)

    if log_level is not None:
        worker.finished.connect(lambda x, lvl=log_level: logger.log(lvl, f"{name_prefix}: {x}"))
    worker.finished.connect(worker.deleteLater)
    worker.finished.connect(thread.quit)
    thread.finished.connect(thread.deleteLater)

    ref = (thread, worker)
    with _BG_LOCK:
        _ACTIVE_BG_TASKS.add(ref)

    def _discard_ref(*_a, r=ref):
        with _BG_LOCK:
            _ACTIVE_BG_TASKS.discard(r)

    thread.finished.connect(_discard_ref)

    thread.start()
    return thread, worker


def run_bg(callable_func, name_prefix="task", on_finished=None, log_level=logging.INFO):
    """在后台线程执行任务，并确保普通 Python 回调通过 QueuedConnection 回到主线程执行。"""
    if on_finished is None:
        return start_worker_in_thread(callable_func, name_prefix, log_level=log_level)

    relay = _CallbackRelay(on_finished)
    # 必须在 thread.start() 之前连接 relay.on_done，避免极快返回/抛异常的任务先发出 finished 信号导致回调丢失
    return start_worker_in_thread(
        callable_func,
        name_prefix,
        on_finished=relay.on_done,
        log_level=log_level,
        on_finished_conn_type=Qt.QueuedConnection,
    )


def wait_bg_tasks(timeout_ms: int = 2000):
    """程序退出时在总超时预算内等待后台 QThread 结束，避免 QThread 析构崩溃或串行阻塞过久"""
    deadline = time.monotonic() + max(timeout_ms, 0) / 1000.0
    with _BG_LOCK:
        tasks = list(_ACTIVE_BG_TASKS)
        _ACTIVE_BG_TASKS.clear()
        _ACTIVE_RELAYS.clear()

    stubborn: list[tuple] = []
    for thread, worker in tasks:
        try:
            if thread.isRunning():
                thread.quit()
                remain_ms = int((deadline - time.monotonic()) * 1000)
                if remain_ms > 0:
                    thread.wait(remain_ms)
                if thread.isRunning():
                    # 仍被阻塞 I/O 卡住的 QThread 必须保留 Python 引用，避免销毁运行中 QThread 引发进程 abort
                    stubborn.append((thread, worker))
        except RuntimeError:
            pass

    if stubborn:
        with _BG_LOCK:
            _STUBBORN_BG_TASKS.extend(stubborn)


class encrypt:
    """纯 Python RSA PKCS#1 v1.5 加密（替代原来的 JS MiniRacer 方案）"""

    header = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/92.0.4515.107 Safari/537.36",
    }

    def gettotpkey(self, key) -> str:
        """
        获取totp的6位动态口令（复用网络校时与统一 Base32 规范化）
        Args:
            key: 生成totp的秘钥
        Returns:
            6位动态口令，失败返回000000
        """
        try:
            from src.totp_utils import generate_totp

            code, _remain, _period = generate_totp(key)
            return code
        except Exception:
            logger.exception("gettotpkey 失败")
            return "000000"

    # ------------------------------------------------------------------
    # 纯 Python RSA PKCS#1 v1.5 Type 2 加密
    # 模拟原来 JS 中 getkey 函数的行为：
    #   1. pkcs1pad2: \x00\x02 + 随机非零字节 + \x00 + 数据
    #   2. modPowInt(e, n): 模幂运算 c = m^e mod n
    #   3. FixEncryptLength: hex 结果左补 0 到密钥字节长度
    # ------------------------------------------------------------------

    @staticmethod
    def _pkcs1_pad(data: bytes, key_bytes: int) -> bytes:
        """PKCS#1 v1.5 Type 2 填充"""
        pad_len = key_bytes - len(data) - 3
        random_bytes = os.urandom(pad_len)
        # 确保所有填充字节非零
        random_bytes = bytes(b if b != 0 else 1 for b in random_bytes)
        return b"\x00\x02" + random_bytes + b"\x00" + data

    @staticmethod
    def _fix_hex_length(hex_str: str, key_bytes: int) -> str:
        """将 hex 结果左补零到 2 * key_bytes 长度（FixEncryptLength）"""
        expected = key_bytes * 2
        if len(hex_str) < expected:
            hex_str = hex_str.zfill(expected)
        return hex_str

    def getpwds(self, pwd: str, rand: str, r: str) -> str:
        """
        纯 Python RSA 加密密码，获取登录需要的 svpn_pwd

        Args:
            pwd: 密码明文
            rand: 请求 config 页面返回的随机数
            r: RSA 公钥模数（十六进制字符串）
        Returns:
            加密后的十六进制密文字符串
        """
        id_str = f"{pwd}_{rand}"
        data = id_str.encode("utf-8")

        # 解析 RSA 公钥
        n = int(r, 16)          # 模数
        e = 0x10001              # 固定公钥指数
        key_bytes = (n.bit_length() + 7) // 8

        # PKCS#1 v1.5 Type 2 填充
        padded = self._pkcs1_pad(data, key_bytes)
        m = int.from_bytes(padded, "big")

        # 模幂运算 c = m^e mod n
        c = pow(m, e, n)

        # 转 hex 并修正长度
        result_hex = hex(c)[2:]
        return self._fix_hex_length(result_hex, key_bytes)


class webvpn(QObject):
    twfid_update: Signal = Signal(str)

    # 类级别共享配置——所有实例及引用方共享同一份，设置界面保存后自动生效
    _name = ""
    _password = ""
    _key = ""
    _twfid = ""

    def __init__(self, name: str, password: str, key: str, twfid=""):
        """
        Args:
            name: 用户名
            password: 密码
            key: 动态口令秘钥
            twfid: 如果有twfid则不需要登录，直接使用twfid进行登录
        """
        super().__init__()
        # 可重入锁：串行化后台轮询/登录线程对同一 session 的并发访问
        self._lock = threading.RLock()
        # 轻量状态锁：避免主线程 clear_session() 在后台 HTTP 持锁期间阻塞
        self._state_lock = threading.Lock()
        self._session_epoch = 0
        self._session_reset_pending = False
        self._close_pending = False
        self._active_ops = 0
        self.session = requests.Session()
        self.session.trust_env = True
        self.session.verify = False
        self.session.cookies.update({"TWFID": twfid})

        # 写入类变量，同类所有实例共享同一份配置
        webvpn._name = name
        webvpn._password = password
        webvpn._key = key
        webvpn._twfid = twfid

        self.encrypt = encrypt()
        self.header = {
            "accept": "*/*",
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6",
            "content-type": "application/x-www-form-urlencoded",
            "sec-ch-ua": '"Not)A;Brand";v="99", "Microsoft Edge";v="127", "Chromium";v="127"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36 Edg/127.0.0.0",
            "sec-fetch-site": "same-origin",
        }

    # --- 类变量属性访问器，兼容 self.name / self.key / self.twfid 等写法 ---
    @property
    def name(self) -> str:
        return webvpn._name

    @name.setter
    def name(self, value: str):
        webvpn._name = value

    @property
    def password(self) -> str:
        return webvpn._password

    @password.setter
    def password(self, value: str):
        webvpn._password = value

    @property
    def key(self) -> str:
        return webvpn._key

    @key.setter
    def key(self, value: str):
        webvpn._key = value

    @property
    def twfid(self) -> str:
        return webvpn._twfid

    @twfid.setter
    def twfid(self, value: str):
        webvpn._twfid = value

    @classmethod
    def update_config(cls, name: str, password: str, key: str):
        """供设置界面保存后调用，同步更新运行中的共享配置"""
        cls._name = name
        cls._password = password
        cls._key = key

    @contextmanager
    def _session_op(self):
        with self._lock:
            with self._state_lock:
                self._active_ops += 1
            try:
                yield
            finally:
                should_close = False
                with self._state_lock:
                    self._active_ops -= 1
                    if self._active_ops == 0 and self._close_pending:
                        should_close = True
                        self._close_pending = False
                if should_close:
                    try:
                        self.session.close()
                    except Exception:
                        pass

    def close(self):
        """非阻塞关闭 HTTP session（若后台请求持锁则延后到其释放锁时关闭）"""
        with self._state_lock:
            self._close_pending = True
        if self._lock.acquire(blocking=False):
            try:
                with self._state_lock:
                    should_close = self._close_pending and self._active_ops == 0
                    if should_close:
                        self._close_pending = False
                if should_close:
                    try:
                        self.session.close()
                    except Exception:
                        pass
            finally:
                self._lock.release()

    def autoLogin(self):
        """
        如果twfid能用则直接使用twfid登录，否则使用用户名和密码登录
        """
        with self._session_op():
            if not self.getState():
                self.login()
                return self.getState()
            return True

    def login(self):
        with self._session_op():
            return self._login()

    def _flush_pending_reset_locked(self) -> int:
        with self._state_lock:
            pending = self._session_reset_pending
            epoch = self._session_epoch
            self._session_reset_pending = False
        if pending:
            self.session.cookies.clear()
        return epoch

    def _login(self):
        start_epoch = self._flush_pending_reset_locked()
        if not self.name or not self.password:
            return "WebVPN 用户名或密码未配置"
        if not (self.key or "").strip():
            return "WebVPN 动态口令密钥未配置"

        # 需要使用会话来保持登录状态
        # 第一步：获取 CSRF_RAND_CODE 和 TwfID
        url_auth = "https://webvpn.stu.edu.cn/por/login_auth.csp?apiversion=1"
        try:
            response_auth = self.session.get(url_auth, headers=self.header, timeout=(3, 7))
        except requests.exceptions.RequestException as e:
            logger.warning(f"访问 WebVPN 认证接口失败: {e}")
            return "访问 WebVPN 失败，请检查网络连接"
        if response_auth.status_code != 200:
            return "访问 WebVPN 失败，请检查网络连接"

        try:
            root = etree.fromstring(response_auth.content)
        except etree.XMLSyntaxError as e:
            logger.warning(f"解析 WebVPN 认证响应 XML 失败: {e}")
            return "解析webvpn认证响应失败，请检查网络状态"

        csrf_el = root.find(".//CSRF_RAND_CODE")
        twfid_el = root.find(".//TwfID")
        rsa_el = root.find(".//RSA_ENCRYPT_KEY")
        if (
            csrf_el is None or not csrf_el.text
            or twfid_el is None or not twfid_el.text
            or rsa_el is None or not rsa_el.text
        ):
            logger.warning("WebVPN 认证响应缺少必要字段")
            return "webvpn认证响应异常，请检查网络或手动登录"

        csrf_rand_code = csrf_el.text.strip()
        twfid = twfid_el.text.strip()
        r = rsa_el.text.strip()

        # 第二步：登录
        url_login = "https://webvpn.stu.edu.cn/por/login_psw.csp?anti_replay=1&encrypt=1&apiversion=1"
        try:
            pwd2 = self.encrypt.getpwds(self.password, csrf_rand_code, r)
        except Exception as e:
            logger.exception(f"WebVPN 密码加密失败: {e}")
            return "webvpn密码加密失败"

        data_login = {
            "mitm_result": "",
            "svpn_req_randcode": csrf_rand_code,
            "svpn_name": self.name,
            "svpn_password": pwd2,
            "svpn_rand_code": "",
        }

        try:
            response_login = self.session.post(
                url_login, data=data_login, headers=self.header, timeout=(3, 7)
            )
        except requests.exceptions.RequestException as e:
            logger.warning(f"WebVPN 密码登录请求异常: {e}")
            return "webvpn登录请求失败，请检查网络连接"
        if response_login.status_code != 200:
            return "可能多次输入错密码出现了验证码，请自己手动登录一次webvpn"
        elif "锁定" in response_login.text:
            return "认证错误次数过多，被系统锁定"

        # 第三步：输入动态口令,需要绑定了数盾otp
        try:
            from src.totp_utils import TotpClockSync

            TotpClockSync.ensure_synced(timeout=1.0)
        except Exception:
            pass
        passkey = self.encrypt.gettotpkey(self.key)
        url_token = "https://webvpn.stu.edu.cn/auth/token?apiversion=1"
        data_token = {"twfid": twfid, "svpn_inputtoken": passkey}
        try:
            response_token = self.session.post(
                url_token, data=data_token, headers=self.header, timeout=(3, 7)
            )
        except requests.exceptions.RequestException as e:
            logger.warning(f"WebVPN 动态口令验证请求异常: {e}")
            return "动态口令验证请求失败，请检查网络连接"
        if response_token.status_code != 200:
            return "动态口令错误，请检查key是否正确"

        cookies_v = ""
        for co in self.session.cookies:
            if co.name == "TWFID":
                cookies_v = co.value
        if cookies_v == "":
            return "未成功获取到TWFID，请检查key是否输入正确"
        with self._state_lock:
            stale = (self._session_epoch != start_epoch)
            if not stale:
                self.twfid = cookies_v
        if stale:
            self.session.cookies.clear()
            with self._state_lock:
                self._session_reset_pending = False
            return ""
        self.twfid_update.emit(self.twfid)
        masked = f"{self.twfid[:4]}***{self.twfid[-4:]}" if len(self.twfid) > 8 else "***"
        logger.info(f"登录成功，TWFID: {masked}")
        return cookies_v

    def _clear_twfid(self):
        self.session.cookies.clear_session_cookies()
        self.twfid = ""
        self.twfid_update.emit(self.twfid)

    def clear_session(self):
        """非阻塞清空当前内存与会话中的 TWFID 登录态（绝不在主线程等待后台 HTTP 锁）"""
        with self._state_lock:
            self._session_epoch += 1
            self._session_reset_pending = True
            self.twfid = ""
        if self._lock.acquire(blocking=False):
            try:
                self.session.cookies.clear()
                with self._state_lock:
                    self._session_reset_pending = False
            finally:
                self._lock.release()

    def getState(self):
        with self._session_op():
            start_epoch = self._flush_pending_reset_locked()
            try:
                r = self.session.get(
                    "https://webvpn.stu.edu.cn/por/conf.csp?apiversion=1",
                    headers=self.header,
                    timeout=(3, 7),
                )
            except requests.exceptions.RequestException as e:
                logger.warning(f"检查 WebVPN 状态失败: {e}")
                return False
            with self._state_lock:
                stale = (self._session_epoch != start_epoch)
            if stale:
                self.session.cookies.clear()
                with self._state_lock:
                    self._session_reset_pending = False
                return False
            if r.status_code == 200:
                data = r.content.decode("utf-8", errors="replace")
                if "unexpected user service" in data or len(data) < 50:
                    self._clear_twfid()
                    return False
                return True
            else:
                self._clear_twfid()
                return False

    def create_url(self, url: str) -> str:
        """
        创建webvpn访问链接
        """
        vpn_url = get_vpn_url(url)
        if not vpn_url:
            raise ValueError(f"无效的 WebVPN 目标地址: {url}")
        with self._session_op():
            if not self.getState():
                res = self._login()
                if not self.twfid:
                    raise RuntimeError(f"WebVPN 登录失败: {res}")
            return build_webvpn_shortcut_url(self.twfid, vpn_url)

    def create_redirect_url(self, url: str) -> str:
        """
        用webvpn重定向访问链接
        """
        target = str(url or "").strip()
        if not target:
            raise ValueError("无效的 WebVPN 重定向地址")
        with self._session_op():
            if not self.getState():
                res = self._login()
                if not self.twfid:
                    raise RuntimeError(f"WebVPN 登录失败: {res}")
            return build_webvpn_shortcut_url(self.twfid, target)


def GtoM(b) -> str:
    s = str(b or "").strip().upper()
    s = s.replace("IB", "").replace("B", "")
    try:
        if "G" in s:
            return str(float(s.replace("G", "").strip()) * 1024)
        if "K" in s:
            return str(float(s.replace("K", "").strip()) / 1024)
        return str(float(s.replace("M", "").strip()))
    except ValueError:
        return "0.0"


NETMS_FLUX_URL = "https://netms.stu.edu.cn/wlfw/netpayBuyOrder.aspx"
_QUOTA_TOKEN_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([GMK](?:i?B)?)?\s*$", re.IGNORECASE)
_UNIT_PREFIX_RE = re.compile(r"^\s*([GMK](?:i?B)?)", re.IGNORECASE)


def _quota_text_to_mb(raw_text: str, next_text: str = "") -> float | None:
    """将流量数值与单位文本转为 MiB，未带单位时默认按 M 处理。"""
    m = _QUOTA_TOKEN_RE.match(raw_text or "")
    if not m:
        return None
    num, unit = m.group(1), m.group(2)
    if not unit and next_text:
        um = _UNIT_PREFIX_RE.match(next_text)
        if um:
            unit = um.group(1)
    return float(GtoM(f"{num}{unit or 'M'}"))


def parse_netms_flux(html: str) -> tuple[float, float] | None:
    """解析 netms.stu.edu.cn/wlfw/netpayBuyOrder.aspx 页面中的流量信息。

    注意：该页面展示的总流量实际只有真实总流量的一半，返回前需乘以 2。
    Returns:
        (total_mb, used_mb) 或解析失败时返回 None。
    """
    if not html:
        return None

    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")

    zll_el = soup.find(id="ctl00_Main_Label_zll") or soup.find(id="ctl00_Main_Label_zll_y")
    yll_el = soup.find(id="ctl00_Main_Label_yll") or soup.find(id="ctl00_Main_Label_yll_y")

    total_raw: float | None = None
    used_mb: float | None = None

    if zll_el is not None and yll_el is not None:
        zll_next = zll_el.next_sibling if isinstance(zll_el.next_sibling, str) else ""
        yll_next = yll_el.next_sibling if isinstance(yll_el.next_sibling, str) else ""
        total_raw = _quota_text_to_mb(zll_el.get_text(strip=True), zll_next)
        used_mb = _quota_text_to_mb(yll_el.get_text(strip=True), yll_next)

    if total_raw is None or used_mb is None:
        plain = soup.get_text(" ", strip=True)
        total_match = re.search(
            r"(?:总流量是|whole date of today is)\s*(\d+(?:\.\d+)?)\s*([GMK](?:i?B)?)?",
            plain,
            re.IGNORECASE,
        )
        used_match = re.search(
            r"(?:已用流量是|already used)\s*(\d+(?:\.\d+)?)\s*([GMK](?:i?B)?)?",
            plain,
            re.IGNORECASE,
        )
        if total_match and used_match:
            total_raw = float(GtoM(f"{total_match.group(1)}{total_match.group(2) or 'M'}"))
            used_mb = float(GtoM(f"{used_match.group(1)}{used_match.group(2) or 'M'}"))

    if total_raw is None or used_mb is None or total_raw <= 0 or used_mb < 0:
        return None

    # 页面显示的总流量为实际值的一半
    return total_raw * 2.0, used_mb


def get_data(put) -> tuple[float, float, str]:
    """
    根据流量请求包，分割流量数据
    :param put:
    :return:
    """
    data = re.findall("<tr> <td>([^<]*)</td> <td>([^<]*)", put)
    limit = 0.0
    now = 0.0
    name = "<UNK>"
    for a, b in data:
        if a.find("用户名") != -1:
            name = b.strip() or "<UNK>"
        elif a.find("流量额") != -1:
            limit = float(GtoM(b))
        elif a.find("当天") != -1:
            now = float(GtoM(b))
    return limit, now, name


def get_vpn_url(site) -> str:
    """
    将普通 URL 转换为汕大 WebVPN 访问地址。
    格式：xxx://xxxx(:xxx)(/xxx)
    """
    if not isinstance(site, str):
        return ""
    site = site.strip()
    if not site:
        return ""
    if "webvpn.stu.edu.cn:8118" in site:
        return site

    try:
        parsed = urlsplit(site)
        port = parsed.port
    except ValueError:
        return ""

    scheme = parsed.scheme.lower()
    hostname = parsed.hostname
    if not scheme or not hostname:
        return ""

    web = hostname.replace("-", "--").replace(".", "-")
    if port is not None:
        web = f"{web}-{port}-p"

    path = parsed.path or "/"
    tail = path
    if parsed.query:
        tail += f"?{parsed.query}"
    if parsed.fragment:
        tail += f"#{parsed.fragment}"

    if scheme == "https":
        return f"http://{web}-s.webvpn.stu.edu.cn:8118{tail}"
    return f"{scheme}://{web}.webvpn.stu.edu.cn:8118{tail}"


def build_webvpn_shortcut_url(twfid: str, target_url: str) -> str:
    """
    构造汕大 WebVPN shortcut 跳转链接，并对 twfid 与目标 url 做百分号编码。
    使用 quote(..., safe="") 而非 quote_plus，避免前端 decodeURIComponent 无法还原 '+'。
    """
    target = str(target_url or "").strip()
    if not target:
        raise ValueError("WebVPN 跳转目标地址为空")
    twfid_q = quote(str(twfid or "").strip(), safe="")
    url_q = quote(target, safe="")
    return f"https://webvpn.stu.edu.cn/portal/shortcut.html?twfid={twfid_q}&url={url_q}"


def extract_text(text, start_marker, end_marker):
    pattern = re.compile(
        rf"{re.escape(start_marker)}(.*?){re.escape(end_marker)}", re.DOTALL
    )
    match = pattern.search(text)
    return match.group(1).strip() if match else None


class wifi(QObject):

    class state:
        """
        wifi的状态类
        """

        def __init__(
            self,
            state: str = "未登录",
            total: float = 0,
            used: float = 0,
            name: str = "未登录",
        ):
            """
            Args:
                state: wifi的状态
                total: 总流量/G
                used: 已使用流量/G
            """
            self.state = state
            self.total = total
            self.used = used
            self.name = name

        def __str__(self):
            return {
                "state": self.state,
                "total": self.total,
                "used": self.used,
                "name": self.name,
            }.__str__()

        __repr__ = __str__

    # 类级别共享配置——所有实例及引用方共享同一份
    _name = ""
    _password = ""

    state_update: Signal = Signal(state)
    flux_update: Signal = Signal(float, float)

    def __init__(self, name: str, password: str):
        """
        Args:
            name: 用户名
            password: 密码
        """
        super().__init__()
        # 写入类变量
        wifi._name = name
        wifi._password = password

        # 可重入锁：串行化轮询线程/切换账号线程/启动登录线程对 session 的并发访问
        self._lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._close_pending = False
        self._active_ops = 0
        self._netms_cred: tuple[str, str] | None = None
        self.last_error: str = ""
        self.last_state_ok: bool = False
        self._last_valid_state: Optional["wifi.state"] = None

        self.session = requests.Session()
        # 校园网认证门户 (a.stu.edu.cn / 1.1.1.2) 必须直连物理网卡，严禁走系统代理
        self.session.trust_env = False
        self.session.verify = False
        # self.state = "未登录"

        self.url = "https://a.stu.edu.cn/ac_portal/login.php"
        self.header = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 Edg/128.0.0.0",
        }

    # --- 类变量属性访问器，兼容 self.name / self.password 写法 ---
    @property
    def name(self) -> str:
        return wifi._name

    @name.setter
    def name(self, value: str):
        wifi._name = value

    @property
    def password(self) -> str:
        return wifi._password

    @password.setter
    def password(self, value: str):
        wifi._password = value

    @classmethod
    def update_config(cls, name: str, password: str):
        """供设置界面保存后调用，同步更新运行中的共享配置"""
        cls._name = name
        cls._password = password

    @contextmanager
    def _session_op(self):
        with self._lock:
            with self._state_lock:
                self._active_ops += 1
            try:
                yield
            finally:
                should_close = False
                with self._state_lock:
                    self._active_ops -= 1
                    if self._active_ops == 0 and self._close_pending:
                        should_close = True
                        self._close_pending = False
                if should_close:
                    try:
                        self.session.close()
                    except Exception:
                        pass

    def close(self):
        """非阻塞关闭 HTTP session（若后台请求持锁则延后到其释放锁时关闭）"""
        with self._state_lock:
            self._close_pending = True
        if self._lock.acquire(blocking=False):
            try:
                with self._state_lock:
                    should_close = self._close_pending and self._active_ops == 0
                    if should_close:
                        self._close_pending = False
                if should_close:
                    try:
                        self.session.close()
                    except Exception:
                        pass
            finally:
                self._lock.release()

    def logout(self):
        """
        注销登录
        """
        with self._session_op():
            try:
                r = self.session.post(
                    self.url,
                    headers=self.header,
                    data={"opr": "logout", "ipv4or6": ""},
                    timeout=(2, 3),
                )
            except requests.exceptions.Timeout:
                return "注销请求超时，可能处于临时用户阶段或不在校园网环境"
            except requests.exceptions.RequestException as e:
                return f"注销请求异常: {e}"
            if r.status_code == 200:
                self._last_valid_state = None
                return r.content.decode("utf-8", errors="replace")
            else:
                return "注销失败，请检查网络连接"

    def change_account(self, name, password):
        self.name = name
        self.password = password
        return self.login(logout_first=True)

    def login(self, logout_first: bool = True) -> bool:
        with self._session_op():
            return self._login(logout_first=logout_first)

    def _login(self, logout_first: bool = True) -> bool:
        if self.name == "" or self.password == "":
            self.last_error = "尚未配置校园网账号或密码"
            logger.warning("账号或密码为空")
            return False
        try:
            if logout_first:
                logger.info(f"校园网注销:{self.logout()}")
            login_data = {
                "opr": "pwdLogin",
                "userName": self.name,
                "pwd": self.password,
                "ipv4or6": "",
                "rememberPwd": "1",
            }
            try:
                r = self.session.post(
                    self.url,
                    headers=self.header,
                    data=login_data,
                    timeout=(3, 7),
                )
            except requests.exceptions.Timeout:
                logger.warning("校园网登录请求超时，正在重试一次")
                r = self.session.post(
                    self.url,
                    headers=self.header,
                    data=login_data,
                    timeout=(4, 7),
                )
        except requests.exceptions.RequestException as e:
            self.last_error = "无法连接校园网认证服务器，请确认已连接汕大 WiFi"
            logger.exception(f"校园网登录请求异常: {e}")
            return False

        try:
            self.getState()
        except Exception:
            pass

        if r.status_code == 200:
            try:
                msg = r.content.decode("utf-8", errors="replace")
            except Exception:
                self.last_error = "认证响应解析失败"
                return False
            if "logon success" in msg or "已在线" in msg or "NOAUTH" in msg:
                self.last_error = ""
                return True
            if "冻结" in msg:
                self.last_error = "登录过于频繁，账户已被临时冻结 1 分钟"
                return False
            self.last_error = "认证未通过，请检查账号或密码是否正确"
            return False
        self.last_error = f"认证服务响应异常 (HTTP {r.status_code})"
        return False

    def getState(
        self,
        quiet: bool = False,
        prefetched_html: Optional[str] = None,
        prefetched_online: Optional[dict] = None,
    ) -> state:
        """
        获取当前登录状态；可选传入已预取的 userflux 正文或 online_check 结果避免重复请求。
        """
        with self._session_op():
            return self._get_state(
                quiet=quiet,
                prefetched_html=prefetched_html,
                prefetched_online=prefetched_online,
            )

    @staticmethod
    def _is_ip_text(text: str) -> bool:
        s = str(text or "").strip()
        if not s:
            return False
        try:
            ipaddress.ip_address(s)
            return True
        except ValueError:
            return False

    @classmethod
    def _is_valid_username(cls, text: str) -> bool:
        s = str(text or "").strip()
        if not s or s == "<UNK>":
            return False
        if cls._is_ip_text(s):
            return False
        if s in ("未登录", "临时用户", "匿名", "-", "--"):
            return False
        return True

    @staticmethod
    def _is_valid_online_info(data: Optional[dict]) -> bool:
        return (
            isinstance(data, dict)
            and bool(data.get("success")) is True
            and "online" in data
            and isinstance(data.get("online"), (int, bool))
        )

    def _check_online_status(self, timeout=(2.0, 3.0)) -> Optional[dict]:
        """通过 a.stu.edu.cn login.php (opr=online_check) 权威查询校园网在线状态。

        优先明文 HTTP（避免无限流阶段 TLS 握手超时），失败时降级 HTTPS。
        仅当响应 JSON 明确 success=True 且含 online 字段时才返回结果。
        """
        for url in (
            "http://a.stu.edu.cn/ac_portal/login.php",
            "https://a.stu.edu.cn/ac_portal/login.php",
        ):
            try:
                r = self.session.post(
                    url,
                    headers=self.header,
                    data={"opr": "online_check"},
                    timeout=timeout,
                )
                if getattr(r, "status_code", None) != 200:
                    continue
                raw = getattr(r, "content", None)
                if not isinstance(raw, (bytes, bytearray)) or not raw:
                    continue
                text = raw.decode("utf-8", errors="replace").strip()
                if not text.startswith("{"):
                    continue
                data = json.loads(text)
                if self._is_valid_online_info(data):
                    return data
            except Exception:
                continue
        return None

    def _clear_netms_cookies(self):
        """清理 SSO 与 netms 域名的旧会话 Cookie，保留校园网认证门户 Cookie"""
        for cookie in list(self.session.cookies):
            domain = (cookie.domain or "").lower().lstrip(".")
            if domain in ("sso.stu.edu.cn", "netms.stu.edu.cn", "stu.edu.cn"):
                try:
                    self.session.cookies.clear(
                        domain=cookie.domain, path=cookie.path, name=cookie.name
                    )
                except KeyError:
                    pass

    def _fetch_netms_flux(self) -> tuple[float, float] | None:
        """兜底从 netms.stu.edu.cn/wlfw/netpayBuyOrder.aspx 获取流量数据（必要时自动完成 SSO 登录）"""
        current_cred = (self.name, self.password)
        if self._netms_cred != current_cred:
            self._clear_netms_cookies()
            self._netms_cred = current_cred

        try:
            r = self.session.get(
                NETMS_FLUX_URL,
                headers={"User-Agent": self.header["User-Agent"]},
                timeout=(3, 7),
                allow_redirects=True,
            )
        except requests.exceptions.RequestException as e:
            logger.warning(f"访问 netms 流量页面失败: {e}")
            return None

        if r.status_code == 200:
            parsed = parse_netms_flux(r.text)
            if parsed is not None:
                return parsed

        # 未登录 netms 时会跳转到 sso.stu.edu.cn，尝试提交 CAS 登录表单
        if not self.name or not self.password:
            return None

        from bs4 import BeautifulSoup

        soup = BeautifulSoup(r.text, "lxml")
        form = soup.find("form", id="fm1")
        if form is None:
            logger.warning("netms 流量页面未返回有效数据且未找到 SSO 登录表单")
            return None

        action = form.get("action") or r.url or NETMS_FLUX_URL
        login_url = urljoin(r.url or "https://sso.stu.edu.cn/login", action)
        payload = {
            inp["name"]: inp.get("value", "")
            for inp in form.find_all("input")
            if inp.get("name")
        }
        sso_user = self.name.strip().lower()
        if "@stu.edu.cn" in sso_user:
            sso_user = sso_user.split("@stu.edu.cn", 1)[0]
        payload["username"] = sso_user
        payload["password"] = self.password

        try:
            r2 = self.session.post(
                login_url,
                headers=self.header,
                data=payload,
                timeout=(3, 7),
                allow_redirects=True,
            )
        except requests.exceptions.RequestException as e:
            logger.warning(f"SSO 登录 netms 失败: {e}")
            return None

        if r2.status_code == 200:
            parsed = parse_netms_flux(r2.text)
            if parsed is not None:
                return parsed

        logger.warning("从 netms 获取流量失败，可能 SSO 登录未通过或页面结构变更")
        return None

    def _emit_state(self, st: state) -> state:
        self.state_update.emit(st)
        self.flux_update.emit(st.total, st.used)
        return st

    def _resolve_state_from_online_info(
        self,
        online_info: dict,
        *,
        allow_netms: bool = True,
        prefer_cached_flux: bool = False,
        netms_reason: str = "",
    ) -> state:
        st = self.state()
        self.last_state_ok = True
        if not online_info.get("online"):
            self._last_valid_state = None
            st.state = "未登录"
            st.total = 0
            st.used = 0
            return st

        uname = str(online_info.get("username") or "").strip()
        if not self._is_valid_username(uname):
            st.state = "无限流"
            st.total = 999
            st.used = 0
            st.name = "<UNK>"
            self._last_valid_state = st
            return st

        st.state = "已登录"
        self.name = uname
        st.name = uname
        if (
            prefer_cached_flux
            and self._last_valid_state is not None
            and self._last_valid_state.state == "已登录"
            and self._last_valid_state.name == uname
            and self._last_valid_state.total > 0
        ):
            st.total = self._last_valid_state.total
            st.used = self._last_valid_state.used
        elif allow_netms:
            if netms_reason:
                logger.info(netms_reason)
            fallback = self._fetch_netms_flux()
            if fallback is not None:
                st.total, st.used = fallback
        self._last_valid_state = st
        return st

    def _handle_unverified_state(self, quiet: bool, reason: str) -> state:
        self.last_state_ok = False
        if quiet:
            logger.debug(reason)
        else:
            logger.warning(reason)
        if quiet and self._last_valid_state is not None:
            logger.debug("校园网状态校验瞬态失败，暂保持上次有效状态")
            return self._last_valid_state
        st = self.state()
        st.state = "未登录"
        st.total = 0
        st.used = 0
        return self._emit_state(st)

    def _get_state(
        self,
        quiet: bool = False,
        prefetched_html: Optional[str] = None,
        prefetched_online: Optional[dict] = None,
    ) -> state:
        state = self.state()
        ret: Optional[str] = None
        status_code: Optional[int] = None
        valid_prefetched_online = (
            prefetched_online if self._is_valid_online_info(prefetched_online) else None
        )

        # 若探测阶段已通过 online_check 明确得出未登录或无限流，直接复用结果，避免重复超时且绝不访问 netms
        if prefetched_html is None and valid_prefetched_online is not None:
            if not valid_prefetched_online.get("online") or not self._is_valid_username(
                str(valid_prefetched_online.get("username") or "").strip()
            ):
                return self._emit_state(
                    self._resolve_state_from_online_info(valid_prefetched_online)
                )

        if prefetched_html is not None:
            ret = str(prefetched_html)
            status_code = 200
        else:
            req_timeout = (2.5, 4) if quiet else (3, 7)
            r = None
            last_err: Optional[Exception] = None
            try:
                r = self.session.post(
                    "https://a.stu.edu.cn/ac_portal/userflux",
                    headers=self.header,
                    timeout=req_timeout,
                )
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                last_err = e
                logger.debug(f"HTTPS userflux 请求异常，尝试明文 HTTP 重试: {e}")
                try:
                    r = self.session.post(
                        "http://a.stu.edu.cn/ac_portal/userflux",
                        headers=self.header,
                        timeout=(2.0, 3.0),
                    )
                    last_err = None
                except requests.exceptions.RequestException as e2:
                    last_err = e2
            except requests.exceptions.RequestException as e:
                last_err = e

            if r is None:
                # 两次 userflux 均失败时，降级到轻量 online_check 兜底区分无限流/已登录/未登录
                online_info = valid_prefetched_online or self._check_online_status()
                if online_info is not None:
                    return self._emit_state(
                        self._resolve_state_from_online_info(
                            online_info,
                            allow_netms=True,
                            prefer_cached_flux=True,
                            netms_reason="userflux 请求不可达，已通过 online_check 确认校园网在线，尝试从 netms 获取流量",
                        )
                    )

                msg = (
                    f"获取校园网状态不可达（静默）: {last_err}"
                    if quiet
                    else f"获取校园网状态失败: {last_err}"
                )
                return self._handle_unverified_state(quiet, msg)

            status_code = getattr(r, "status_code", None)
            if status_code == 200:
                ret = r.content.decode("utf-8", errors="replace")

        if status_code == 200 and ret is not None:
            if "临时用户" in ret or "不能查看流量信息" in ret:
                online_info = self._check_online_status()
                if online_info is not None:
                    return self._emit_state(
                        self._resolve_state_from_online_info(
                            online_info,
                            allow_netms=True,
                        )
                    )
                return self._handle_unverified_state(
                    quiet, "登录页返回临时/未登录提示且 online_check 验证失败"
                )
            elif "请求剩余流量时出错" in ret:
                online_info = self._check_online_status()
                if online_info is not None:
                    if not online_info.get("online"):
                        logger.info(
                            "登录页返回“请求剩余流量时出错”，但 online_check 显示当前未登录，跳过 netms 查询"
                        )
                    return self._emit_state(
                        self._resolve_state_from_online_info(
                            online_info,
                            allow_netms=True,
                            netms_reason="登录页返回“请求剩余流量时出错”，已确认校园网在线，尝试从 netms 获取流量",
                        )
                    )
                return self._handle_unverified_state(
                    quiet, "登录页返回“请求剩余流量时出错”且 online_check 验证失败，跳过 netms 兜底"
                )
            else:
                limit, used, parsed_name = get_data(ret)
                if limit > 0:
                    self.last_state_ok = True
                    state.state = "已登录"
                    state.total = limit
                    state.used = used
                    # 只有解析出有效用户名才覆盖 self.name，避免 <UNK> 污染登录凭据
                    if self._is_valid_username(parsed_name):
                        self.name = parsed_name
                        state.name = parsed_name
                    else:
                        state.name = self.name
                    self._last_valid_state = state
                    return self._emit_state(state)

                # 登录页未解析到总流量时，必须先向 a.stu.edu.cn 核验在线状态，严禁未登录直接查 netms 误判已登录
                online_info = self._check_online_status()
                if online_info is not None:
                    if not online_info.get("online"):
                        logger.info(
                            "登录页未能解析到总流量，且 online_check 显示当前未登录，跳过 netms 查询"
                        )
                    resolved = self._resolve_state_from_online_info(
                        online_info,
                        allow_netms=True,
                        netms_reason="登录页未能解析到总流量，已通过 online_check 确认校园网在线，尝试从 netms 获取流量",
                    )
                    if resolved.state == "已登录" and resolved.total <= 0 and used > 0:
                        resolved.used = used
                    return self._emit_state(resolved)

                if self._is_valid_username(parsed_name):
                    self.last_state_ok = True
                    state.state = "已登录"
                    self.name = parsed_name
                    state.name = parsed_name
                    state.total = limit
                    state.used = used
                    logger.info(
                        "登录页仅返回用户名未返回总流量（online_check 暂不可用），尝试从 netms 获取流量"
                    )
                    fallback = self._fetch_netms_flux()
                    if fallback is not None:
                        state.total, state.used = fallback
                    self._last_valid_state = state
                    return self._emit_state(state)

                return self._handle_unverified_state(
                    quiet, "登录页未能解析到有效登录信息且 online_check 验证失败，跳过 netms 兜底"
                )
        else:
            self.last_state_ok = True
            self._last_valid_state = None
            state.state = "未登录"
            state.total = 0
            state.used = 0

        return self._emit_state(state)



