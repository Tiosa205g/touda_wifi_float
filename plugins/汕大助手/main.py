"""汕大助手插件 — 统一整合 OA 通知、校园邮箱、汕大服务号、水电费管理与教务系统。"""

from __future__ import annotations

import base64
from collections import OrderedDict
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import sys
import time
import weakref
import webbrowser

import pluggy
from PySide6.QtCore import QTimer
from qfluentwidgets import FluentIcon as FIF, TransparentPushButton

PLUGIN_PATH = Path(__file__).resolve().parent
if str(PLUGIN_PATH) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PATH))

from plugin_sdk import PluginMenu, PluginSDK, get_notifier
from src.touda import run_bg

from stu_assistant_core import PLUGIN_AUTHOR, PLUGIN_CFG, PLUGIN_NAME, PLUGIN_VERSION
from stu_assistant_core import config_store, jw_module, mail_module, mystu_module, oa_module, power_module, service_module
from stu_assistant_core.panel import StuAssistantWindow

hook = pluggy.HookimplMarker("toudawifi")  # 不能变动


class Plugin:  # 类名固定为 Plugin，不能变动，否则无法识别
    SERVICE_LOGIN_TTL = 180

    def __init__(self):
        self._account_gen = 0
        self._account_sig: tuple[str, str] | None = None
        self._account_reload_timer: QTimer | None = None
        self._pending_account_reload = False
        self._power_cache_gen = 0
        self._jw_cache_gen = 0
        self._mystu_cache_gen = 0

    @hook
    def start(self, api) -> bool:
        self.api = api
        self.sdk = PluginSDK(api, PLUGIN_NAME)
        self._disabled = False
        self._account_gen = 0
        self._power_cache_gen = 0
        self._jw_cache_gen = 0
        self._mystu_cache_gen = 0
        self._pending_account_reload = False

        # 自动兼容迁移旧版 OA查看 / 邮箱 config.toml
        try:
            config_store.migrate_legacy_configs()
        except Exception as e:
            self.sdk.logger_error(f"迁移旧插件配置失败: {e}")

        # 六个核心后端客户端
        self.oa_client = oa_module.OAClient(api.webvpn, api=api)
        self.service_client = service_module.WechatServiceClient(api)
        self.power_client = power_module.PowerClient(api)
        self.jw_client = jw_module.JwClient(api)
        self.jw_store = jw_module.JwSnapshotStore(api)
        self.mystu_client = mystu_module.MystuClient(api)
        self.mystu_store = mystu_module.MystuSnapshotStore(api)

        # 共享状态与缓存
        self._oa_polling = False
        self._oa_new_count = 0
        self._detail_cache: OrderedDict[int, dict] = OrderedDict()
        self._detail_dlgs: dict[int, object] = {}
        self._search_cache: OrderedDict[str, dict] = OrderedDict()

        self._mail_polling = False
        self._mail_unread = 0
        self._compose_dlgs: list = []

        self._service_login_cache = {"name": None, "ok": False, "ts": 0.0}
        self._service_checking = False

        self._power_cache: dict | None = None
        self._power_warming = False

        self._jw_polling = False
        self._jw_warming = False
        self._jw_cache: dict | None = None

        self._mystu_polling = False
        self._mystu_warming = False
        self._mystu_cache: dict | None = None

        self._panel_win: StuAssistantWindow | None = None

        # Windows 置顶通知中枢
        self.notifier = get_notifier()
        self.notifier.bind(api)

        # OA / 邮箱 / 教务出分（默认关闭） / MYSTU（默认 30m）后台轮询定时器
        self._oa_timer = QTimer()
        self._oa_timer.timeout.connect(self._oa_poll_tick)

        self._mail_timer = QTimer()
        self._mail_timer.timeout.connect(self._mail_poll_tick)

        self._jw_timer = QTimer()
        self._jw_timer.timeout.connect(self._jw_grade_poll_tick)

        self._mystu_timer = QTimer()
        self._mystu_timer.timeout.connect(self._mystu_poll_tick)

        self._account_sig = self._compute_account_sig()
        self._account_reload_timer = QTimer()
        self._account_reload_timer.setSingleShot(True)
        self._account_reload_timer.timeout.connect(self._run_account_reload)

        self.apply_settings()
        QTimer.singleShot(200, self._warmup_local_stores_async)

        if oa_module._get_poll_minutes() > 0:
            QTimer.singleShot(3000, self._oa_poll_tick)
        if mail_module._get_poll_minutes() > 0:
            QTimer.singleShot(3200, self._mail_poll_tick)
        QTimer.singleShot(2500, self._warmup_service_login)
        QTimer.singleShot(3600, self._warmup_power_summary)
        QTimer.singleShot(4200, self._warmup_jw_summary)
        QTimer.singleShot(4600, self._warmup_mystu_summary)
        if jw_module._get_poll_minutes() > 0:
            QTimer.singleShot(4800, self._jw_grade_poll_tick)

        self.sdk.logger_info("汕大助手插件已加载")
        return True

    def _close_open_windows(self):
        win = getattr(self, "_panel_win", None)
        self._panel_win = None
        if win is not None:
            try:
                win.close()
            except RuntimeError:
                pass
        for dlg in list(getattr(self, "_compose_dlgs", ())):
            try:
                dlg.close()
            except RuntimeError:
                pass
        if hasattr(self, "_compose_dlgs"):
            self._compose_dlgs.clear()
        for dlg in list(getattr(self, "_detail_dlgs", {}).values()):
            try:
                dlg.close()
            except RuntimeError:
                pass
        if hasattr(self, "_detail_dlgs"):
            self._detail_dlgs.clear()

    def _shutdown_resources(self):
        self._disabled = True
        for attr in ("_oa_timer", "_mail_timer", "_jw_timer", "_mystu_timer", "_account_reload_timer"):
            t = getattr(self, attr, None)
            if t is not None:
                try:
                    t.stop()
                except Exception:
                    pass
        self._close_open_windows()
        for store_attr in ("jw_store", "mystu_store"):
            st = getattr(self, store_attr, None)
            flush_fn = getattr(st, "flush", None) if st is not None else None
            if callable(flush_fn):
                try:
                    flush_fn(timeout=1.5)
                except Exception:
                    pass
        for attr in ("oa_client", "service_client", "power_client", "jw_client", "mystu_client"):
            cli = getattr(self, attr, None)
            if cli is not None:
                try:
                    cli.close()
                except Exception:
                    pass
        try:
            mail_module._close_http_sessions()
        except Exception:
            pass
        try:
            self._search_cache.clear()
            self._detail_cache.clear()
            self._power_cache = None
            self._jw_cache = None
            self._mystu_cache = None
        except Exception:
            pass

    @hook
    def on_disable(self):
        self._shutdown_resources()
        self.sdk.logger_info(f"{PLUGIN_NAME}已禁用")

    @hook
    def on_exit(self):
        self._shutdown_resources()

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        try:
            with open(PLUGIN_PATH / "readme.md", encoding="utf-8") as f:
                return f.read()
        except Exception:
            return "汕大助手：统一整合 OA 通知、校园邮箱、汕大服务号与水电费管理系统。"

    @hook
    def on_setting(self, *_):
        self.show_panel("settings")

    @hook
    def get_menu(self) -> list[dict]:
        total_unread = self._oa_new_count + self._mail_unread
        main_title = f"打开汕大助手（{total_unread} 未读）" if total_unread > 0 else "打开汕大助手"
        oa_title = f"OA 通知（{self._oa_new_count} 新）" if self._oa_new_count > 0 else "OA 通知"
        mail_title = f"校园邮箱（{self._mail_unread} 未读）" if self._mail_unread > 0 else "校园邮箱"

        power_title = "水电系统"
        p_sum = (self._power_cache or {}).get("summary") or {}
        if p_sum.get("unpaid_count", 0) > 0:
            power_title = f"水电系统（{p_sum.get('badge_text', '待缴')}）"
        elif p_sum.get("check_count", 0) > 0:
            power_title = f"水电系统（{p_sum.get('badge_text', '待核对')}）"

        jw_title = "教务系统"
        jw_hint = str(((getattr(self, "_jw_cache", None) or {}).get("summary") or {}).get("menu_hint") or "").strip()
        if jw_hint:
            jw_title = f"教务系统（{jw_hint}）"

        mystu_title = "MYSTU"
        ms_hint = str(((getattr(self, "_mystu_cache", None) or {}).get("summary") or {}).get("menu_hint") or "").strip()
        if ms_hint:
            mystu_title = f"MYSTU（{ms_hint}）"

        menu = PluginMenu()
        menu.add_funcs([
            {"function": main_title, "object": lambda *_: self.show_panel()},
            {"function": oa_title, "object": lambda *_: self.show_panel("oa")},
            {"function": mail_title, "object": lambda *_: self.show_panel("mail")},
            {"function": "写邮件", "object": lambda *_: self.show_compose()},
            {"function": "服务号", "object": lambda *_: self.show_panel("service")},
            {"function": power_title, "object": lambda *_: self.show_panel("power")},
            {"function": jw_title, "object": lambda *_: self.show_panel("jw")},
            {"function": mystu_title, "object": lambda *_: self.show_panel("mystu")},
            {"function": "设置", "object": lambda *_: self.show_panel("settings")},
        ])
        return menu.get_all()

    @hook
    def get_popover_shortcuts(self) -> list[dict]:
        oa_new = int(getattr(self, "_oa_new_count", 0) or 0)
        mail_unread = int(getattr(self, "_mail_unread", 0) or 0)
        total_unread = oa_new + mail_unread

        p_sum = (self._power_cache or {}).get("summary") or {}
        unpaid = int(p_sum.get("unpaid_count") or 0)
        checks = int(p_sum.get("check_count") or 0)

        ms_sum = (getattr(self, "_mystu_cache", None) or {}).get("summary") or {}
        ms_due_soon = int(ms_sum.get("due_soon_count") or 0)
        ms_active = int(ms_sum.get("active_unsubmitted_count") or 0)

        if unpaid > 0:
            tone = "warning"
            badge = f"{total_unread}·待缴" if total_unread > 0 else "待缴"
        elif total_unread > 0:
            tone = "accent"
            badge = str(total_unread)
        elif checks > 0:
            tone = "warning"
            badge = f"{checks}待核对"
        elif ms_due_soon > 0:
            tone = "warning"
            badge = str(ms_sum.get("badge_text") or f"{ms_active}待交")
        else:
            tone = "default"
            badge = ""

        tip_lines = ["打开汕大助手工作台"]
        if oa_new > 0:
            tip_lines.append(f"· OA 通知：{oa_new} 条新通知")
        if mail_unread > 0:
            tip_lines.append(f"· 校园邮箱：{mail_unread} 封未读")
        if unpaid > 0:
            p_text = str(p_sum.get("badge_text") or f"{unpaid} 笔待缴")
            tip_lines.append(f"· 水电系统：{p_text}")
        elif checks > 0:
            p_text = str(p_sum.get("badge_text") or f"{checks} 条待核对")
            tip_lines.append(f"· 水电系统：{p_text}")
        jw_lines = ((getattr(self, "_jw_cache", None) or {}).get("summary") or {}).get("tooltip_lines") or []
        for ln in jw_lines:
            if ln:
                tip_lines.append(str(ln))
        ms_lines = ms_sum.get("tooltip_lines") or []
        for ln in ms_lines:
            if ln:
                tip_lines.append(str(ln))
        if len(tip_lines) == 1:
            tip_lines.append("· OA 通知 / 校园邮箱 / 服务号 / 水电 / 教务 / MYSTU")

        return [
            {
                "id": "stu_assistant",
                "label": "汕大助手",
                "icon": FIF.APPLICATION,
                "badge": badge,
                "tone": tone,
                "tooltip": "\n".join(tip_lines),
                "callback": lambda: self.show_panel(),
            }
        ]

    @hook
    def get_guide_section(self, context: dict) -> dict:
        """向主程序「新手引导」第 2 步（WebVPN）提供汕大服务号 WebVPN 激活与 2FA 解绑操作区。"""
        widget = service_module.WebVPNServiceGuideWidget(
            self, context, parent=context.get("parent")
        )
        btn_open = TransparentPushButton(FIF.APPLICATION, "打开服务号")
        btn_open.clicked.connect(widget.open_full_service_panel)
        return {
            "id": "stu_assistant_webvpn_service",
            "step": "webvpn",
            "order": 10,
            "title": "WebVPN 服务办理 · 汕大服务号",
            "subtitle": "自动绑定汕大服务号，支持检测激活状态、一键开通/延期及解除旧版 2FA 动态口令绑定。",
            "icon": FIF.VPN,
            "widget": widget,
            "collapsible": True,
            "expanded": True,
            "header_actions": [btn_open],
        }

    # ── 宿主同步（菜单 + 浮卡快捷条 + 面板侧边栏角标） ──

    def _notify_host_changed(self):
        parent = getattr(self.api, "parent", None)
        fn_menu = getattr(parent, "_refresh_dynamic_menus", None)
        if callable(fn_menu):
            try:
                fn_menu(force=True)
            except Exception:
                pass
        pm = getattr(self.api, "pm", None)
        if pm is not None and callable(getattr(pm, "notify_popover_shortcuts_changed", None)):
            try:
                pm.notify_popover_shortcuts_changed()
            except Exception:
                pass
        win = getattr(self, "_panel_win", None)
        if win is not None:
            try:
                if not win._closed:
                    win.refresh_badges()
            except RuntimeError:
                pass

    # ── 统一窗口入口（非模态单实例） ──

    def show_panel(
        self,
        module_key: str | None = None,
        *,
        open_uid: str | None = None,
        service_tab: str | None = None,
        jw_tab: str | None = None,
        mystu_tab: str | None = None,
        mystu_course: str | None = None,
    ):
        try:
            existing = self._panel_win
            if existing is not None:
                try:
                    if not existing._closed and existing.isVisible():
                        if module_key:
                            existing.switch_to_module(
                                module_key,
                                open_uid=open_uid,
                                service_tab=service_tab,
                                jw_tab=jw_tab,
                                mystu_tab=mystu_tab,
                                mystu_course=mystu_course,
                            )
                        existing.raise_()
                        existing.activateWindow()
                        return
                except RuntimeError:
                    self._panel_win = None

            target = module_key or config_store.resolve_startup_module()
            win = StuAssistantWindow(
                self,
                initial_module=target,
                open_uid=open_uid,
                service_tab=service_tab,
                jw_tab=jw_tab,
                mystu_tab=mystu_tab,
                mystu_course=mystu_course,
                defer_initial_activate=True,
            )
            self._panel_win = win
            weak_self = weakref.ref(self)

            def _clear_ref(*_a, w=win, ws=weak_self):
                inst = ws()
                if inst is not None and inst._panel_win is w:
                    inst._panel_win = None

            win.finished.connect(_clear_ref)
            win.destroyed.connect(_clear_ref)
            win.show()
            win.raise_()
            win.activateWindow()
        except Exception as e:
            self.sdk.logger_error(f"打开汕大助手面板失败: {e}")

    # ── 共享账号凭据 ──

    def get_current_account(self) -> dict:
        try:
            from src.network_mode import resolve_shared_stu_credentials

            name, password, _src = resolve_shared_stu_credentials(
                self.api.CFG_DIR,
                self.api.MAIN_CFG,
                wifi_obj=getattr(self.api, "wifi", None),
                webvpn_obj=getattr(self.api, "webvpn", None),
            )
            return {"name": name, "pwd": password}
        except Exception as e:
            self.sdk.logger_error(f"读取当前账号失败: {e}")
            return {"name": "", "pwd": ""}

    def list_accounts(self) -> list:
        accounts = []
        try:
            for fname in sorted(os.listdir(self.api.CFG_DIR)):
                m = re.match(r"account_(\d+)\.toml$", fname)
                if not m:
                    continue
                idx = int(m.group(1))
                try:
                    cfg = self.api.cfg(os.path.join(self.api.CFG_DIR, fname))
                    name = str(cfg.get("setting", "name", "") or "").strip()
                    if not name:
                        continue
                    email = name if "@" in name else f"{name}@{mail_module.DEFAULT_SUFFIX}"
                    accounts.append({"idx": idx, "name": name, "email": email})
                except Exception:
                    continue
            if not accounts:
                acc = self.get_current_account()
                name = str(acc.get("name") or "").strip()
                if name:
                    email = name if "@" in name else f"{name}@{mail_module.DEFAULT_SUFFIX}"
                    accounts.append({"idx": -1, "name": name, "email": email})
        except Exception as e:
            self.sdk.logger_error(f"列出账号失败: {e}")
        return accounts

    def get_account_creds(self, idx: int) -> tuple:
        if int(idx) == -1:
            return self.get_mail_creds()
        try:
            cfg = self.api.cfg(os.path.join(self.api.CFG_DIR, f"account_{idx}.toml"))
            name = str(cfg.get("setting", "name", "") or "").strip()
            password = base64.b64decode(
                str(cfg.get("setting", "password", "") or "").encode("utf-8")
            ).decode("utf-8")
            email = name if "@" in name else f"{name}@{mail_module.DEFAULT_SUFFIX}"
            return email, password
        except Exception as e:
            self.sdk.logger_error(f"读取账号 {idx} 凭据失败: {e}")
            return "", ""

    def get_mail_creds(self) -> tuple:
        acc = self.get_current_account()
        name = (acc.get("name") or getattr(self.api.wifi, "name", "") or "").strip()
        password = acc.get("pwd") or ""
        if "@" in name:
            account = name
        elif name:
            account = f"{name}@{mail_module.DEFAULT_SUFFIX}"
        else:
            account = ""
        return account, password

    def get_email_address(self) -> str:
        return self.get_mail_creds()[0]

    def make_client(self) -> mail_module.MailClient:
        account, password = self.get_mail_creds()
        return mail_module.MailClient(account, password)

    def make_client_with(self, account: str, password: str) -> mail_module.MailClient:
        return mail_module.MailClient(account, password)

    # ── 账号切换双向联动 ──

    def _compute_account_sig(self) -> tuple[str, str]:
        acc = self.get_current_account()
        if not isinstance(acc, dict):
            return ("", "")
        name = str(acc.get("name") or "").strip().lower()
        pwd = str(acc.get("pwd") or "")
        pwd_hash = hashlib.sha256(pwd.encode("utf-8")).hexdigest() if pwd else ""
        return (name, pwd_hash)

    @hook
    def on_account_changed(self, account: dict | None = None):
        """主程序切换当前激活账号或修改当前账号凭据时同步重置并刷新汕大助手。"""
        if getattr(self, "_disabled", False):
            return
        info = account if isinstance(account, dict) else {}
        reconnecting = bool(info.get("reconnecting", False))
        new_sig = self._compute_account_sig()
        old_sig = getattr(self, "_account_sig", None)
        sig_changed = (new_sig != old_sig)

        if not sig_changed:
            if not reconnecting and getattr(self, "_pending_account_reload", False):
                self._pending_account_reload = False
                timer = getattr(self, "_account_reload_timer", None)
                if timer is not None:
                    timer.stop()
                self._run_account_reload()
            return

        old_name = old_sig[0] if isinstance(old_sig, tuple) and len(old_sig) >= 1 else ""
        self._account_sig = new_sig
        self._account_gen = int(getattr(self, "_account_gen", 0)) + 1

        for attr in ("service_client", "power_client", "jw_client", "mystu_client"):
            cli = getattr(self, attr, None)
            reset_fn = getattr(cli, "reset_session", None)
            if callable(reset_fn):
                try:
                    reset_fn()
                except Exception:
                    pass

        new_email, _ = self.get_mail_creds()
        try:
            if new_email:
                if old_name and new_sig[0] == old_name:
                    mail_module._invalidate_token("graph", new_email, clear_refresh=True)
                    mail_module._invalidate_token("rest", new_email, clear_refresh=True)
                if mail_module._get_last_account() != new_email.lower():
                    mail_module._reset_poll_state(new_email)
        except Exception:
            pass

        self._mail_polling = False
        self._service_checking = False
        self._power_warming = False
        self._jw_polling = False
        self._jw_warming = False
        self._mystu_polling = False
        self._mystu_warming = False

        self._mail_unread = 0
        self._service_login_cache = {"name": None, "ok": False, "ts": 0.0}
        self._power_cache = None
        self._jw_cache = None
        self._mystu_cache = None
        self._warmup_local_stores_async()

        self._notify_host_changed()
        win = getattr(self, "_panel_win", None)
        if win is not None:
            try:
                if not win._closed:
                    win.on_account_changed(defer_load=reconnecting)
            except RuntimeError:
                pass

        timer = getattr(self, "_account_reload_timer", None)
        if reconnecting and timer is not None:
            self._pending_account_reload = True
            timer.start(2500)
        else:
            self._pending_account_reload = False
            if timer is not None:
                timer.stop()
            self._run_account_reload()

    def _run_account_reload(self):
        if getattr(self, "_disabled", False):
            return
        self._pending_account_reload = False
        win = getattr(self, "_panel_win", None)
        active_key = None
        if win is not None:
            try:
                if not win._closed and win.isVisible():
                    active_key = win.current_module()
                    win.reload_active_account_page()
            except RuntimeError:
                active_key = None

        if mail_module._get_poll_minutes() > 0 and active_key != "mail":
            self._mail_poll_tick()
        if active_key != "service":
            self._warmup_service_login()
        if active_key != "power":
            self._warmup_power_summary()
        if active_key != "jw":
            self._warmup_jw_summary()
        if active_key != "mystu":
            self._warmup_mystu_summary()
        if jw_module._get_poll_minutes() > 0:
            self._jw_grade_poll_tick()

    def switch_host_account(self, idx: int) -> bool:
        """从汕大助手侧栏发起主程序账号切换（双向联动校园网与汕大助手）。"""
        try:
            idx = int(idx)
            acc_path = os.path.join(self.api.CFG_DIR, f"account_{idx}.toml")
            if not os.path.exists(acc_path):
                return False
            cfg = self.api.cfg(acc_path)
            name = str(cfg.get("setting", "name", "") or "").strip()
            pwd_raw = str(cfg.get("setting", "password", "") or "")
            password = base64.b64decode(pwd_raw.encode("utf-8")).decode("utf-8") if pwd_raw else ""
            if not name:
                return False

            parent = getattr(self.api, "parent", None)
            change_fn = getattr(parent, "change_account", None)
            if callable(change_fn) and password:
                change_fn(name, password, idx)
                return True

            if getattr(self.api, "MAIN_CFG", ""):
                self.api.cfg(self.api.MAIN_CFG).write("main", "current_account", idx)
            try:
                from src.touda import wifi as WifiCls
                WifiCls.update_config(name, password)
            except Exception:
                pass
            pm = getattr(self.api, "pm", None)
            if pm is not None and callable(getattr(pm, "notify_account_changed", None)):
                pm.notify_account_changed({
                    "index": idx,
                    "name": name,
                    "source": "wifi",
                    "reconnecting": False,
                })
            else:
                self.on_account_changed({
                    "index": idx,
                    "name": name,
                    "source": "wifi",
                    "reconnecting": False,
                })
            return True
        except Exception as e:
            self.sdk.logger_error(f"切换主程序账号 {idx} 失败: {e}")
            return False

    # ── OA 支持方法与轮询 ──

    def get_cached_detail(self, docid: int) -> dict | None:
        key = int(docid)
        val = self._detail_cache.get(key)
        if val is not None:
            self._detail_cache.move_to_end(key)
        return val

    def put_cached_detail(self, docid: int, detail: dict):
        key = int(docid)
        self._detail_cache[key] = detail
        self._detail_cache.move_to_end(key)
        while len(self._detail_cache) > oa_module.DETAIL_CACHE_MAX:
            self._detail_cache.popitem(last=False)

    def set_new_count(self, n: int):
        n = max(int(n), 0)
        if n == self._oa_new_count:
            return
        self._oa_new_count = n
        self._notify_host_changed()

    def open_notice_detail(self, docid: int, parent=None, meta: dict = None):
        try:
            docid_int = int(docid)
            if not hasattr(self, "_detail_dlgs"):
                self._detail_dlgs = {}
            existing = self._detail_dlgs.get(docid_int)
            if existing is not None:
                try:
                    if not getattr(existing, "_closed", False) and existing.isVisible():
                        if existing.isMinimized():
                            existing.showNormal()
                        existing.raise_()
                        existing.activateWindow()
                        return
                except RuntimeError:
                    self._detail_dlgs.pop(docid_int, None)

            oa_module._add_read_docid(docid_int)
            item = dict(meta or {})
            item["docid"] = docid_int
            dlg = oa_module.NoticeDetailDialog(self, item, parent=parent)
            self._detail_dlgs[docid_int] = dlg
            weak_self = weakref.ref(self)

            def _clear_ref(*_a, key=docid_int, d=dlg, ws=weak_self):
                inst = ws()
                if inst is not None and getattr(inst, "_detail_dlgs", {}).get(key) is d:
                    inst._detail_dlgs.pop(key, None)

            dlg.finished.connect(_clear_ref)
            dlg.destroyed.connect(_clear_ref)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as e:
            self.sdk.logger_error(f"打开通知详情失败: {e}")

    def _oa_poll_tick(self):
        if self._oa_polling or self._disabled:
            return
        self._oa_polling = True

        def job():
            return self.oa_client.fetch_page(1, "-1", oa_module._get_pagesize())

        def done(result):
            self._oa_polling = False
            if self._disabled:
                return
            if isinstance(result, Exception):
                self.sdk.logger_error(f"自动检查新 OA 通知失败: {result}")
                return
            rows = result.get("rows", [])
            if not rows:
                return
            latest = max(int(r["docid"]) for r in rows)

            notified = oa_module._get_notified()
            if notified <= 0:
                oa_module._set_notified(latest)
                if not oa_module._watermark_initialized():
                    oa_module._set_watermark(latest)
                return

            new_rows = [r for r in rows if int(r["docid"]) > notified]
            wm = oa_module._get_watermark()
            read_set = oa_module._load_read_set()
            unread_cnt = sum(
                1 for r in rows
                if int(r["docid"]) > wm and int(r["docid"]) not in read_set
            )
            self.set_new_count(unread_cnt)
            if not new_rows:
                return
            oa_module._set_notified(latest)
            self._show_oa_notify(new_rows)

        run_bg(job, "stu_assistant_oa_poll", done, log_level=None)

    def _show_oa_notify(self, new_rows: list):
        log_entries = []
        for r in new_rows[:8]:
            label = r.get("title") or "(无标题)"
            sub = f"{r.get('dept', '')}  {r.get('date', '')}"
            log_entries.append({
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "title": label,
                "sub": sub,
                "docid": int(r["docid"]),
                "dept": r.get("dept", ""),
                "date": r.get("date", ""),
            })
        oa_module._append_notify_log(log_entries)

        if len(new_rows) == 1:
            r = new_rows[0]
            title = "新 OA 通知"
            body = f"{(r.get('title') or '')[:60]}\n{r.get('dept', '')} · {r.get('date', '')}"
        else:
            title = f"{len(new_rows)} 条新 OA 通知"
            lines = [f"· {(r.get('title') or '')[:40]}" for r in new_rows[:3]]
            body = "\n".join(lines)
            if len(new_rows) > 3:
                body += f"\n… 等共 {len(new_rows)} 条"
        self.notifier.notify(title, body, on_click=lambda: self.show_panel("oa"))

    # ── 邮箱支持方法与轮询 ──

    def set_unread(self, n: int):
        n = max(int(n), 0)
        if n == self._mail_unread:
            return
        self._mail_unread = n
        self._notify_host_changed()

    def show_compose(self, *args, to: str = "", subject: str = "", body: str = "", cc: str = "", parent=None):
        try:
            dlg = mail_module.ComposeDialog(self, to=to, subject=subject, body=body, cc=cc, parent=parent)
            self._compose_dlgs.append(dlg)
            weak_self = weakref.ref(self)

            def _remove_ref(*_a, d=dlg, ws=weak_self):
                inst = ws()
                if inst is not None and d in inst._compose_dlgs:
                    inst._compose_dlgs.remove(d)

            dlg.finished.connect(_remove_ref)
            dlg.destroyed.connect(_remove_ref)
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        except Exception as e:
            self.sdk.logger_error(f"打开写邮件失败: {e}")

    def open_webmail(self, *args):
        try:
            webbrowser.open(mail_module.WEBMAIL_URL)
        except Exception as e:
            self.sdk.logger_error(f"打开网页版邮箱失败: {e}")

    @staticmethod
    def _newest_iso(baseline_iso, result) -> str:
        items = (result or {}).get("new") or []
        if items:
            return mail_module._iso_utc(items[0].get("iso") or "")
        return mail_module._iso_utc(baseline_iso or datetime.now(timezone.utc).isoformat())

    def _mail_poll_tick(self):
        if self._mail_polling or self._disabled:
            return
        account, password = self.get_mail_creds()
        if not account:
            return
        gen = getattr(self, "_account_gen", 0)
        self._mail_polling = True

        if mail_module._get_last_account() != account.lower():
            mail_module._reset_poll_state(account)
        wm = mail_module._get_last_dt()

        def job():
            client = mail_module.MailClient(account, password)
            unseen = client.count_unseen()
            if wm:
                new_items = client.fetch_new_headers(wm, limit=8)
                return {"unseen": unseen, "new": new_items, "baseline": None}
            latest = client.fetch_new_headers("1970-01-01T00:00:00Z", limit=8)
            return {
                "unseen": unseen,
                "new": [],
                "baseline": (latest[0]["iso"] if latest else ""),
                "baseline_items": latest,
            }

        def done(result):
            if gen != getattr(self, "_account_gen", 0):
                return
            self._mail_polling = False
            if self._disabled:
                return
            if isinstance(result, Exception):
                self.sdk.logger_error(f"自动检查新邮件失败: {result}")
                return
            self.set_unread(result.get("unseen") or 0)
            baseline = result.get("baseline")
            if baseline is not None:
                all_keys = []
                for it in (result.get("baseline_items") or []):
                    all_keys.extend(mail_module._item_keys(it))
                last_dt = self._newest_iso(baseline, result) if baseline else None
                mail_module._register_notified_and_dt(all_keys, last_dt=last_dt)
                return
            new_items = result.get("new") or []
            if not new_items:
                return
            fresh = mail_module._filter_fresh(new_items)
            all_keys = []
            for it in new_items:
                all_keys.extend(mail_module._item_keys(it))
            mail_module._register_notified_and_dt(
                all_keys,
                last_dt=self._newest_iso(None, {"new": new_items}),
            )
            if fresh:
                self._show_mail_notify(fresh)

        run_bg(job, "stu_assistant_mail_poll", done, log_level=None)

    def _show_mail_notify(self, new_items: list):
        log_entries = []
        for it in new_items[:8]:
            uid = str(it.get("uid") or "")
            label = it.get("subject") or "(无主题)"
            sub = f"{it.get('from', '')}  {it.get('date', '')}"
            log_entries.append({
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "title": label,
                "sub": sub,
                "uid": uid,
            })
        mail_module._append_notify_log(log_entries)

        if len(new_items) == 1:
            it = new_items[0]
            uid = str(it.get("uid") or "")
            title = "新邮件"
            body = f"{(it.get('subject') or '')[:60]}\n来自 {it.get('from', '')}"
            on_click = lambda u=uid: self.show_panel("mail", open_uid=u)
        else:
            title = f"{len(new_items)} 封新邮件"
            lines = [f"· {(i.get('subject') or '')[:40]}" for i in new_items[:3]]
            body = "\n".join(lines)
            if len(new_items) > 3:
                body += f"\n… 等共 {len(new_items)} 封"
            on_click = lambda: self.show_panel("mail")
        try:
            self.notifier.notify(title, body, on_click=on_click)
        except Exception as e:
            self.sdk.logger_error(f"新邮件通知失败: {e}")

    # ── 服务号登录态预热（自动绑定） ──

    def _warmup_service_login(self):
        if self._disabled or self._service_checking:
            return
        acc = self.get_current_account()
        name = str(acc.get("name") or "").strip()
        pwd = str(acc.get("pwd") or "")
        if not name:
            return
        gen = getattr(self, "_account_gen", 0)
        self._service_checking = True

        def job():
            return service_module.ensure_service_bound(self.service_client, name, pwd)

        def done(res):
            if gen != getattr(self, "_account_gen", 0):
                return
            self._service_checking = False
            if self._disabled:
                return
            if isinstance(res, Exception):
                ok = False
            elif isinstance(res, tuple) and len(res) >= 1:
                ok = bool(res[0])
            else:
                ok = bool(res)
            self._service_login_cache = {"name": name, "ok": ok, "ts": time.time()}
            self._notify_host_changed()

        run_bg(job, "stu_assistant_service_login", done, log_level=None)

    # ── 水电系统启动一次性预热（不做定时轮询、不弹桌面通知） ──

    def update_power_cache(self, data: dict):
        self._power_cache = data
        self._power_cache_gen = getattr(self, "_account_gen", 0)
        self._notify_host_changed()

    def _warmup_power_summary(self):
        if self._disabled or self._power_warming:
            return
        acc = self.get_current_account()
        name = str(acc.get("name") or "").strip()
        pwd = str(acc.get("pwd") or "")
        if not name or not pwd:
            return
        gen = getattr(self, "_account_gen", 0)
        self._power_warming = True

        def job():
            return self.power_client.fetch_overview(name, pwd)

        def done(res):
            if gen != getattr(self, "_account_gen", 0):
                return
            self._power_warming = False
            if self._disabled or isinstance(res, Exception):
                return
            self.update_power_cache(res)

        run_bg(job, "stu_assistant_power_warmup", done, log_level=None)

    # ── 教务系统离线缓存水合、轻量预热与隐私安全出分轮询 ──

    def update_jw_cache(self, data: dict):
        payload = dict(data) if isinstance(data, dict) else {}
        if not payload.get("account"):
            acc = self.get_current_account()
            name = str((acc or {}).get("name") or "").strip()
            if name:
                payload["account"] = jw_module.jw_client._norm_user(name)
        self._jw_cache = payload
        self._jw_cache_gen = getattr(self, "_account_gen", 0)
        self._notify_host_changed()

    def _warmup_local_stores_async(self):
        """在后台线程预热教务课程库索引与当前账号本地快照至内存缓存，避免主线程初加载读盘卡顿。"""
        if getattr(self, "_disabled", False):
            return
        jw_store = getattr(self, "jw_store", None)
        mystu_store = getattr(self, "mystu_store", None)
        if jw_store is None and mystu_store is None:
            return
        acc = self.get_current_account()
        name = str((acc or {}).get("name") or "").strip()
        gen = getattr(self, "_account_gen", 0)

        def job():
            jw_cache_val = None
            ms_cache_val = None
            if jw_store is not None:
                try:
                    jw_store.load_course_catalog()
                    idx_fn = getattr(jw_store, "get_catalog_indices", None)
                    if callable(idx_fn):
                        idx_fn()
                except Exception:
                    pass
                if name:
                    try:
                        tt = jw_store.load(name, "timetable_current")
                        exams = jw_store.load(name, "exams_current")
                        jw_store.load(name, "grades")
                        jw_store.load(name, "progress")
                        if isinstance(tt, dict) or isinstance(exams, dict):
                            summary = jw_module.build_jw_summary(
                                tt,
                                (tt or {}).get("calendar") if isinstance(tt, dict) else {},
                                exams,
                            )
                            jw_cache_val = {
                                "account": jw_module.jw_client._norm_user(name),
                                "term": (tt or {}).get("term") or (exams or {}).get("term") or "",
                                "timetable": tt,
                                "exams": exams,
                                "summary": summary,
                            }
                    except Exception:
                        pass
            if mystu_store is not None and name:
                try:
                    assign_data = mystu_store.load(name, "assignments_current")
                    mystu_store.load(name, "files_current")
                    posts_data = mystu_store.load(name, "posts_latest")
                    if isinstance(assign_data, dict) or isinstance(posts_data, dict):
                        assignments = list((assign_data or {}).get("assignments") or [])
                        posts = list((posts_data or {}).get("posts") or [])
                        ms_cache_val = {
                            "term_key": (assign_data or {}).get("term_key") or "",
                            "assignments": assignments,
                            "grades": list((assign_data or {}).get("grades") or []),
                            "courses": list((assign_data or {}).get("courses") or []),
                            "posts": posts,
                            "summary": mystu_module.build_mystu_summary(assignments, posts),
                        }
                except Exception:
                    pass
            return (jw_cache_val, ms_cache_val)

        def done(res):
            if getattr(self, "_disabled", False) or gen != getattr(self, "_account_gen", 0):
                return
            if isinstance(res, Exception) or not isinstance(res, tuple):
                return
            jw_cache_val, ms_cache_val = res
            changed = False
            if jw_cache_val is not None and self._jw_cache is None:
                self._jw_cache = jw_cache_val
                self._jw_cache_gen = gen
                changed = True
            if ms_cache_val is not None and self._mystu_cache is None:
                self._mystu_cache = ms_cache_val
                self._mystu_cache_gen = gen
                changed = True
            if changed:
                self._notify_host_changed()

        run_bg(job, "stu_assistant_local_cache_warmup", done, log_level=None)

    def _hydrate_jw_cache_from_store(self):
        store = getattr(self, "jw_store", None)
        if store is None:
            self._jw_cache = None
            return
        try:
            acc = self.get_current_account()
            name = str((acc or {}).get("name") or "").strip()
            if not name:
                self._jw_cache = None
                return
            tt = store.load(name, "timetable_current")
            exams = store.load(name, "exams_current")
            if isinstance(tt, dict) or isinstance(exams, dict):
                summary = jw_module.build_jw_summary(
                    tt,
                    (tt or {}).get("calendar") if isinstance(tt, dict) else {},
                    exams,
                )
                self._jw_cache = {
                    "account": jw_module.jw_client._norm_user(name),
                    "term": (tt or {}).get("term") or (exams or {}).get("term") or "",
                    "timetable": tt,
                    "exams": exams,
                    "summary": summary,
                }
                self._jw_cache_gen = getattr(self, "_account_gen", 0)
            else:
                self._jw_cache = None
        except Exception:
            self._jw_cache = None

    def get_course_grabber_plugin(self):
        api = getattr(self, "api", None)
        if api is None:
            return None
        getter = getattr(api, "get_plugin", None)
        if callable(getter):
            try:
                return getter("汕大助手/course_grabber")
            except Exception:
                return None
        pm = getattr(api, "pm", None)
        if pm is not None and callable(getattr(pm, "get_plugin_object", None)):
            try:
                return pm.get_plugin_object("汕大助手/course_grabber")
            except Exception:
                return None
        return None

    def is_course_grabber_pausing_jw(self) -> bool:
        grabber = self.get_course_grabber_plugin()
        if grabber is None:
            return False
        fn = getattr(grabber, "should_pause_parent_jw_poll", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return False

    def refresh_course_grabber_entry(self):
        win = getattr(self, "_panel_win", None)
        if win is None:
            return
        try:
            if not win._closed:
                jw_page = win.get_page("jw")
                if jw_page is not None and hasattr(jw_page, "refresh_grabber_entry"):
                    jw_page.refresh_grabber_entry()
        except RuntimeError:
            pass

    def _warmup_jw_summary(self):
        if getattr(self, "_disabled", False) or getattr(self, "_jw_warming", False):
            return
        if self.is_course_grabber_pausing_jw():
            return
        cli = getattr(self, "jw_client", None)
        if cli is None:
            return
        acc = self.get_current_account()
        name = str((acc or {}).get("name") or "").strip()
        pwd = str((acc or {}).get("pwd") or "")
        if not name or not pwd:
            return
        gen = getattr(self, "_account_gen", 0)
        self._jw_warming = True

        def job():
            return cli.fetch_warmup_summary(name, pwd)

        def done(res):
            if gen != getattr(self, "_account_gen", 0):
                return
            self._jw_warming = False
            cur_user = jw_module.jw_client._norm_user((self.get_current_account() or {}).get("name", ""))
            if cur_user != jw_module.jw_client._norm_user(name):
                return
            if getattr(self, "_disabled", False) or isinstance(res, Exception) or not isinstance(res, dict):
                return
            store = getattr(self, "jw_store", None)
            if store is not None:
                tt = res.get("timetable")
                ex = res.get("exams")
                if isinstance(tt, dict) and (tt.get("term") or tt.get("courses")):
                    res_term = str(tt.get("term") or "")
                    if res_term:
                        tt = jw_module.merge_timetable_snapshot(
                            store.load(name, f"timetable_{res_term}"), tt
                        )
                    tt = jw_module.merge_timetable_snapshot(
                        store.load(name, "timetable_current"), tt
                    )
                    res["timetable"] = tt
                    res["summary"] = jw_module.build_jw_summary(
                        tt,
                        tt.get("calendar") or {},
                        ex if isinstance(ex, dict) else None,
                    )
                    store.save(name, "timetable_current", tt)
                    if res_term:
                        store.save(name, f"timetable_{res_term}", tt)
                if isinstance(ex, dict) and (ex.get("term") or ex.get("exams") or ex.get("in_class_exams")):
                    store.save(name, "exams_current", ex)
                    if ex.get("term"):
                        store.save(name, f"exams_{ex['term']}", ex)
            self.update_jw_cache(res)

        run_bg(job, "stu_assistant_jw_warmup", done, log_level=None)

    def _jw_grade_poll_tick(self):
        if getattr(self, "_jw_polling", False) or getattr(self, "_disabled", False):
            return
        if self.is_course_grabber_pausing_jw():
            return
        cli = getattr(self, "jw_client", None)
        if cli is None:
            return
        acc = self.get_current_account()
        name = str((acc or {}).get("name") or "").strip()
        pwd = str((acc or {}).get("pwd") or "")
        if not name or not pwd:
            return
        gen = getattr(self, "_account_gen", 0)
        self._jw_polling = True

        def job():
            return cli.fetch_grades_bundle(name, pwd)

        def done(res):
            if gen != getattr(self, "_account_gen", 0):
                return
            self._jw_polling = False
            cur_user = jw_module.jw_client._norm_user((self.get_current_account() or {}).get("name", ""))
            if cur_user != jw_module.jw_client._norm_user(name):
                return
            if getattr(self, "_disabled", False):
                return
            if isinstance(res, Exception):
                self.sdk.logger_error(f"自动检查新出成绩失败: {res}")
                return
            store = getattr(self, "jw_store", None)
            if store is not None and isinstance(res, dict) and (res.get("grades") or res.get("level_exams")):
                store.save(name, "grades", res)
            rows = list((res or {}).get("grades") or [])
            if not rows:
                return
            _inited, new_rows = jw_module.diff_new_grades(name, rows)
            if new_rows:
                self._show_jw_grade_notify(new_rows)

        run_bg(job, "stu_assistant_jw_grade_poll", done, log_level=None)

    def _show_jw_grade_notify(self, new_rows: list):
        # 严格隐私保护：桌面通知与通知历史严禁包含具体分数或绩点
        names = [str(r.get("course_name") or r.get("course_code") or "课程").strip() for r in new_rows]
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if len(names) == 1:
            title = "新出课程成绩"
            body = f"「{names[0][:36]}」已出成绩，点击查看详情"
            log_title = f"{names[0][:36]} 已出成绩"
        else:
            title = f"{len(names)} 门课程已出成绩"
            preview = "、".join(n[:16] for n in names[:3])
            if len(names) > 3:
                preview += f" 等 {len(names)} 门"
            body = f"{preview} 已出成绩，点击查看详情"
            log_title = f"{len(names)} 门课程已出成绩：{preview}"
        jw_module._append_notify_log([{
            "time": ts,
            "title": log_title,
            "sub": "已隐藏具体分数",
            "count": len(names),
        }])
        try:
            self.notifier.notify(title, body, on_click=lambda: self.show_panel("jw", jw_tab="grades"))
        except Exception as e:
            self.sdk.logger_error(f"新出成绩通知失败: {e}")

    # ── MYSTU 离线缓存水合、后台预热、定时轮询与隐私安全提醒 ──

    def update_mystu_cache(self, data: dict):
        self._mystu_cache = data
        self._mystu_cache_gen = getattr(self, "_account_gen", 0)
        self._notify_host_changed()

    def _hydrate_mystu_cache_from_store(self):
        store = getattr(self, "mystu_store", None)
        if store is None:
            return
        try:
            acc = self.get_current_account()
            name = str((acc or {}).get("name") or "").strip()
            if not name:
                return
            assign_data = store.load(name, "assignments_current")
            posts_data = store.load(name, "posts_latest")
            if isinstance(assign_data, dict) or isinstance(posts_data, dict):
                assignments = list((assign_data or {}).get("assignments") or [])
                posts = list((posts_data or {}).get("posts") or [])
                self._mystu_cache = {
                    "term_key": (assign_data or {}).get("term_key") or "",
                    "assignments": assignments,
                    "grades": list((assign_data or {}).get("grades") or []),
                    "courses": list((assign_data or {}).get("courses") or []),
                    "posts": posts,
                    "summary": mystu_module.build_mystu_summary(assignments, posts),
                }
                self._mystu_cache_gen = getattr(self, "_account_gen", 0)
        except Exception:
            pass

    def _process_mystu_bundle(self, name: str, res: dict, *, notify_enabled: bool):
        store = getattr(self, "mystu_store", None)
        if store is not None:
            tk = str(res.get("term_key") or "")
            assign_payload = {
                "term_key": tk,
                "term_label": res.get("term_label") or "",
                "terms": res.get("terms") or [],
                "courses": res.get("courses") or [],
                "all_courses": res.get("all_courses") or [],
                "assignments": res.get("assignments") or [],
                "grades": res.get("grades") or [],
                "warnings": res.get("warnings") or [],
                "summary": res.get("summary") or {},
                "fetched_at": res.get("fetched_at") or "",
            }
            if tk:
                store.save(name, f"assignments_{tk}", assign_payload)
            store.save(name, "assignments_current", assign_payload)
            if isinstance(res.get("posts"), list):
                store.save(name, "posts_latest", {
                    "posts": res["posts"],
                    "page_no": 1,
                    "total_page": 1,
                    "total_num": len(res["posts"]),
                    "fetched_at": res.get("fetched_at") or "",
                })

        self.update_mystu_cache(res)

        if not notify_enabled:
            return
        assignments = list(res.get("assignments") or [])
        posts = list(res.get("posts") or [])
        if assignments:
            _inited_a, new_assigns = mystu_module.diff_new_assignments(name, assignments)
            if new_assigns:
                self._show_mystu_notify("new_assign", new_assigns)
            due_triggers = mystu_module.diff_due_soon_assignments(name, assignments)
            if due_triggers:
                self._show_mystu_notify("due_soon", due_triggers)
        if posts:
            _inited_p, new_posts = mystu_module.diff_new_posts(name, posts)
            if new_posts:
                self._show_mystu_notify("new_post", new_posts)

    def _warmup_mystu_summary(self):
        if getattr(self, "_disabled", False) or getattr(self, "_mystu_warming", False):
            return
        cli = getattr(self, "mystu_client", None)
        if cli is None:
            return
        acc = self.get_current_account()
        name = str((acc or {}).get("name") or "").strip()
        pwd = str((acc or {}).get("pwd") or "")
        if not name or not pwd:
            return
        gen = getattr(self, "_account_gen", 0)
        self._mystu_warming = True

        def job():
            return cli.fetch_warmup_and_poll_bundle(name, pwd)

        def done(res):
            if gen != getattr(self, "_account_gen", 0):
                return
            self._mystu_warming = False
            if getattr(self, "_disabled", False) or isinstance(res, Exception) or not isinstance(res, dict):
                return
            self._process_mystu_bundle(name, res, notify_enabled=(mystu_module._get_poll_minutes() > 0))

        run_bg(job, "stu_assistant_mystu_warmup", done, log_level=None)

    def _mystu_poll_tick(self):
        if (
            getattr(self, "_mystu_polling", False)
            or getattr(self, "_mystu_warming", False)
            or getattr(self, "_disabled", False)
        ):
            return
        cli = getattr(self, "mystu_client", None)
        if cli is None:
            return
        acc = self.get_current_account()
        name = str((acc or {}).get("name") or "").strip()
        pwd = str((acc or {}).get("pwd") or "")
        if not name or not pwd:
            return
        gen = getattr(self, "_account_gen", 0)
        self._mystu_polling = True

        def job():
            return cli.fetch_warmup_and_poll_bundle(name, pwd)

        def done(res):
            if gen != getattr(self, "_account_gen", 0):
                return
            self._mystu_polling = False
            if getattr(self, "_disabled", False):
                return
            if isinstance(res, Exception) or not isinstance(res, dict):
                if isinstance(res, Exception):
                    self.sdk.logger_error(f"自动检查 MYSTU 更新失败: {res}")
                return
            self._process_mystu_bundle(name, res, notify_enabled=True)

        run_bg(job, "stu_assistant_mystu_poll", done, log_level=None)

    def _show_mystu_notify(self, kind: str, items: list):
        # 严格隐私保护：提醒与日志绝不包含任何分数/百分比
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        tab = "posts" if kind == "new_post" else "assignments"
        if kind == "new_assign":
            if len(items) == 1:
                a = items[0]
                title = "MYSTU 新作业"
                body = f"「{str(a.get('course_name') or '')[:16]}」{str(a.get('title') or '')[:32]}"
                log_title = f"新作业：{str(a.get('title') or '')[:32]}"
            else:
                title = f"MYSTU 新增 {len(items)} 项作业"
                body = "、".join(str(x.get("title") or "")[:16] for x in items[:3])
                log_title = f"新增 {len(items)} 项作业"
        elif kind == "due_soon":
            if len(items) == 1:
                stage, a = items[0]
                tag = "24h内" if stage == "24h" else "48h内"
                title = f"作业临近截止（{tag}）"
                body = f"「{str(a.get('course_name') or '')[:16]}」{str(a.get('title') or '')[:28]} · {a.get('countdown_text') or ''}"
                log_title = f"临近截止({tag})：{str(a.get('title') or '')[:28]}"
            else:
                title = f"{len(items)} 项作业临近截止"
                body = "、".join(str(a.get("title") or "")[:16] for _st, a in items[:3])
                log_title = f"{len(items)} 项作业临近截止"
        else:
            if len(items) == 1:
                p = items[0]
                title = "MYSTU 新课程动态"
                snippet = str(p.get("content_text") or "").replace("\n", " ").strip()
                if not snippet and p.get("files"):
                    snippet = f"[附件] {p['files'][0].get('filename', '')}"
                body = f"「{str(p.get('course_name') or '')[:16]}」{snippet[:40]}"
                log_title = f"新动态：{str(p.get('course_name') or '')[:20]}"
            else:
                title = f"MYSTU 新增 {len(items)} 条课程动态"
                body = "、".join(str(p.get("course_name") or "")[:14] for p in items[:3])
                log_title = f"新增 {len(items)} 条课程动态"

        mystu_module._append_notify_log([{
            "time": ts,
            "title": log_title,
            "sub": kind,
            "kind": kind,
            "count": len(items),
        }])
        try:
            self.notifier.notify(title, body, on_click=lambda t=tab: self.show_panel("mystu", mystu_tab=t))
        except Exception as e:
            self.sdk.logger_error(f"MYSTU 提醒发送失败: {e}")

    # ── 应用设置 ──

    def apply_settings(self):
        oa_mins = oa_module._get_poll_minutes()
        self._oa_timer.stop()
        if oa_mins > 0:
            self._oa_timer.start(oa_mins * 60 * 1000)

        mail_mins = mail_module._get_poll_minutes()
        self._mail_timer.stop()
        if mail_mins > 0:
            self._mail_timer.start(mail_mins * 60 * 1000)

        jw_timer = getattr(self, "_jw_timer", None)
        if jw_timer is not None:
            jw_mins = jw_module._get_poll_minutes()
            jw_timer.stop()
            if jw_mins > 0:
                jw_timer.start(jw_mins * 60 * 1000)

        mystu_timer = getattr(self, "_mystu_timer", None)
        if mystu_timer is not None:
            ms_mins = mystu_module._get_poll_minutes()
            mystu_timer.stop()
            if ms_mins > 0:
                mystu_timer.start(ms_mins * 60 * 1000)

        win = getattr(self, "_panel_win", None)
        if win is not None:
            try:
                if not win._closed and win.isVisible():
                    oa_page = win.get_page("oa")
                    if oa_page is not None:
                        if hasattr(oa_page, "sync_settings"):
                            oa_page.sync_settings()
                        else:
                            oa_page.reload()
                    mail_page = win.get_page("mail")
                    if mail_page is not None:
                        mail_page.reload()
            except RuntimeError:
                pass
