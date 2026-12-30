"""汕大助手附属插件：教务自动抢课（支持预先配置科目/开课单位/通选课类别/教师/上课时间与安全限流）。"""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import threading
import weakref

import pluggy

PLUGIN_PATH = Path(__file__).resolve().parent
if str(PLUGIN_PATH) not in sys.path:
    sys.path.insert(0, str(PLUGIN_PATH))

from course_grabber_core import (
    CONCRETE_COURSE_TYPES,
    GrabTarget,
    GrabberConfigStore,
    GrabberSettings,
    decode_b64,
    norm_username,
)
from course_grabber_core.client import XsxkClient
from course_grabber_core.engine import CourseGrabberEngine
from course_grabber_core.ui_dialog import CourseGrabberDialog
from plugin_sdk import PluginSDK, get_notifier
from src.network_mode import resolve_shared_stu_credentials

# 模块级字面量常量，供插件管理器在延迟导入态下静态 AST 识别主/附属关系与展示名
PLUGIN_NAME = "教务自动抢课"
PARENT_PLUGIN_ID = "汕大助手"
PLUGIN_VERSION = "1.0.0"
PLUGIN_CFG = PLUGIN_PATH / "config.toml"
hook = pluggy.HookimplMarker("toudawifi")


class Plugin:
    """隶属于「汕大助手」的教务自动抢课附属插件（刻意不实现 get_menu）。"""

    def __init__(self):
        self.api = None
        self.sdk = None
        self.store: GrabberConfigStore | None = None
        self.settings = GrabberSettings()
        self.targets: list[GrabTarget] = []
        self._targets_lock = threading.RLock()
        self.client: XsxkClient | None = None
        self.engine: CourseGrabberEngine | None = None
        self._dialog: CourseGrabberDialog | None = None
        self._parent_enabled = True
        self._last_cred_sig: tuple[str, str, str] = ("", "", "")
        self.notifier = None

    @hook
    def start(self, api) -> bool:
        self.api = api
        self.sdk = PluginSDK(api, PLUGIN_NAME)
        self.notifier = get_notifier()
        try:
            self.notifier.bind(api)
        except Exception:
            pass

        self.store = GrabberConfigStore(PLUGIN_CFG)
        self.settings, self.targets = self.store.load()

        self.client = XsxkClient(
            api=api,
            min_interval_sec=self.settings.min_request_interval_sec,
            rate_limit_mode=self.settings.rate_limit_mode,
        )
        self.engine = CourseGrabberEngine(
            self.client,
            on_notify=self._handle_notify,
            on_target_locked=self._handle_target_locked,
        )

        self._last_cred_sig = self._compute_cred_sig()
        parent_obj = self._get_parent_plugin()
        self._parent_enabled = parent_obj is not None
        if not self._parent_enabled:
            self.engine.set_waiting_parent(True)
        else:
            self._notify_parent_entry_changed()

        self.sdk.logger_info(f"附属插件已加载（所属主插件：{PARENT_PLUGIN_ID}，版本 {PLUGIN_VERSION}）")
        return True

    @hook
    def get_name(self) -> str:
        return PLUGIN_NAME

    @hook
    def get_description(self) -> str:
        try:
            return (PLUGIN_PATH / "readme.md").read_text(encoding="utf-8")
        except Exception:
            return "隶属于「汕大助手」的教务自动抢课附属插件，支持预先配置目标课程、教师与上课时间。"

    @hook
    def get_parent_id(self) -> str:
        return PARENT_PLUGIN_ID

    @hook
    def on_setting(self, *_):
        existing = getattr(self, "_dialog", None)
        if existing is not None:
            try:
                if existing.isVisible():
                    if existing.isMinimized():
                        existing.showNormal()
                    existing.raise_()
                    existing.activateWindow()
                    return
            except RuntimeError:
                self._dialog = None

        dlg = CourseGrabberDialog(self, parent=None)
        self._dialog = dlg
        weak_self = weakref.ref(self)

        def _clear_ref(*_a, d=dlg, ws=weak_self):
            inst = ws()
            if inst is not None and getattr(inst, "_dialog", None) is d:
                inst._dialog = None

        dlg.finished.connect(_clear_ref)
        dlg.destroyed.connect(_clear_ref)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    @hook
    def on_parent_state_changed(self, parent_id: str, enabled: bool):
        if str(parent_id or "") != PARENT_PLUGIN_ID:
            return
        self._parent_enabled = bool(enabled)
        if self.engine is not None:
            self.engine.set_waiting_parent(not self._parent_enabled)
        if self._parent_enabled:
            self._notify_parent_entry_changed()

    @hook
    def on_network_env_changed(self, env: dict):
        if self.client is not None:
            self.client.set_network_env(env)

    @hook
    def on_account_changed(self, account: dict | None = None):
        if self.settings.credential_source == "custom":
            return
        new_sig = self._compute_cred_sig()
        if new_sig == self._last_cred_sig:
            return
        self._last_cred_sig = new_sig
        if self.engine is not None and self.engine.is_running():
            self.engine.stop(wait_sec=0.5)
        if self.client is not None:
            self.client.reset_session()

    @hook
    def on_disable(self):
        self._cleanup()
        if self.sdk is not None:
            self.sdk.logger_info("附属插件已禁用并停止抢课任务")

    @hook
    def on_exit(self):
        self._cleanup()

    # ── 供主插件「汕大助手」调用的跨插件接口 ──

    def is_running(self) -> bool:
        return bool(self.engine is not None and self.engine.is_running())

    def should_pause_parent_jw_poll(self) -> bool:
        return bool(self.settings.pause_parent_jw_poll and self.is_running())

    # ── 配置与凭据 ──

    def resolve_credentials(self) -> tuple[str, str]:
        src = self.settings.credential_source
        if src == "custom":
            return norm_username(self.settings.custom_username), decode_b64(self.settings.custom_password_b64)

        api = self.api
        wf = getattr(api, "wifi", None) if api is not None else None
        wv = getattr(api, "webvpn", None) if api is not None else None

        if src == "webvpn_first":
            wv_name = str(getattr(wv, "name", "") or "").strip() if wv is not None else ""
            wv_pwd = str(getattr(wv, "password", "") or "") if wv is not None else ""
            if wv_name and wv_pwd:
                return norm_username(wv_name), wv_pwd
            wf_name = str(getattr(wf, "name", "") or "").strip() if wf is not None else ""
            wf_pwd = str(getattr(wf, "password", "") or "") if wf is not None else ""
            return norm_username(wf_name), wf_pwd

        # shared: 优先当前校园网账号，为空回退 WebVPN
        cfg_dir = str(getattr(api, "CFG_DIR", "") or "") if api is not None else ""
        main_cfg = str(getattr(api, "MAIN_CFG", "") or "") if api is not None else ""
        name, pwd, _src = resolve_shared_stu_credentials(cfg_dir, main_cfg, wifi_obj=wf, webvpn_obj=wv)
        return norm_username(name), pwd

    def _compute_cred_sig(self) -> tuple[str, str, str]:
        user, pwd = self.resolve_credentials()
        ph = hashlib.sha256(pwd.encode("utf-8")).hexdigest() if pwd else ""
        return (self.settings.credential_source, user, ph)

    def save_settings(self, settings: GrabberSettings) -> tuple[bool, str]:
        self.settings = GrabberSettings.from_dict(settings.to_dict())
        if self.client is not None:
            self.client.set_min_interval(self.settings.min_request_interval_sec)
            self.client.set_rate_limit_mode(self.settings.rate_limit_mode)
        self._last_cred_sig = self._compute_cred_sig()
        if self.store is None:
            return False, "配置存储未初始化"
        ok, err = self.store.save_settings(self.settings)
        return (True, "策略与凭据已保存") if ok else (False, err)

    def save_targets(self, targets: list[GrabTarget]) -> tuple[bool, str]:
        with self._targets_lock:
            normalized = [GrabTarget.from_dict(t.to_dict(), default_priority=i) for i, t in enumerate(targets, start=1)]
            for idx, t in enumerate(normalized, start=1):
                t.priority = idx
            self.targets = normalized
            if self.store is None:
                return False, "配置存储未初始化"
            ok, err = self.store.save_targets(self.targets)
            return (True, "目标列表已保存") if ok else (False, err)

    def _handle_target_locked(self, target_id: str, course_type: str, public_category: int):
        ct = str(course_type or "").strip().lower()
        if ct not in CONCRETE_COURSE_TYPES:
            return
        pcat = int(public_category or 0) if ct == "public" else 0
        with self._targets_lock:
            target = next((t for t in self.targets if t.id == target_id), None)
            if target is None:
                return
            changed = (
                target.course_type != ct
                or int(target.public_category or 0) != pcat
                or (ct == "public" and bool(str(target.department or "").strip()))
                or not bool(target.type_locked)
            )
            if not changed:
                return
            target.course_type = ct
            target.public_category = pcat
            if ct == "public":
                target.department = ""
            target.type_locked = True
            if self.store is not None:
                self.store.save_targets(self.targets)

    def unlock_target(self, target_id: str) -> tuple[bool, str]:
        tid = str(target_id or "").strip()
        if not tid:
            return False, "未指定目标"
        with self._targets_lock:
            target = next((t for t in self.targets if t.id == tid), None)
            if target is None:
                return False, "未找到对应目标"
            target.course_type = "auto"
            target.public_category = 0
            target.type_locked = False
            ok, err = self.save_targets(self.targets)
        if self.engine is not None:
            self.engine.unlock_target(tid)
        return (True, f"已解锁「{target.display_course()}」并重置为自动识别") if ok else (False, err)

    def add_target_from_manual(self, target: GrabTarget) -> tuple[bool, str]:
        with self._targets_lock:
            nt = GrabTarget.from_dict(target.to_dict(), default_priority=len(self.targets) + 1)
            nt.priority = len(self.targets) + 1
            if nt.course_type in CONCRETE_COURSE_TYPES:
                nt.type_locked = True
            self.targets.append(nt)
            ok, err = self.save_targets(self.targets)
        return (True, f"已加入抢课目标：{nt.display_course()}") if ok else (False, err)

    def apply_settings(self):
        """兼容通用 config.toml 编辑器保存后的热重载回调。"""
        if self.store is None:
            return
        self.store.cfg_path = PLUGIN_CFG
        with self._targets_lock:
            self.settings, self.targets = self.store.load()
        if self.client is not None:
            self.client.set_min_interval(self.settings.min_request_interval_sec)
            self.client.set_rate_limit_mode(self.settings.rate_limit_mode)
        self._last_cred_sig = self._compute_cred_sig()

    def start_grabber(self) -> tuple[bool, str]:
        if not self._parent_enabled:
            return False, f"请先启用主插件「{PARENT_PLUGIN_ID}」"
        if self.engine is None:
            return False, "抢课引擎未初始化"
        user, pwd = self.resolve_credentials()
        return self.engine.start(user, pwd, self.settings, self.targets)

    def stop_grabber(self):
        if self.engine is not None:
            self.engine.stop(wait_sec=0.0)

    # ── 内部工具 ──

    def _get_parent_plugin(self):
        api = self.api
        if api is None:
            return None
        getter = getattr(api, "get_plugin", None)
        if callable(getter):
            try:
                return getter(PARENT_PLUGIN_ID)
            except Exception:
                return None
        pm = getattr(api, "pm", None)
        if pm is not None and callable(getattr(pm, "get_plugin_object", None)):
            try:
                return pm.get_plugin_object(PARENT_PLUGIN_ID)
            except Exception:
                return None
        return None

    def _notify_parent_entry_changed(self):
        parent = self._get_parent_plugin()
        fn = getattr(parent, "refresh_course_grabber_entry", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _handle_notify(self, title: str, body: str):
        if self.notifier is None:
            return
        try:
            self.notifier.notify(title, body, on_click=self.on_setting)
        except Exception:
            pass

    def _cleanup(self):
        dlg = getattr(self, "_dialog", None)
        self._dialog = None
        if dlg is not None:
            try:
                dlg.close()
            except RuntimeError:
                pass
        if self.engine is not None:
            self.engine.stop(wait_sec=0.5)
        if self.client is not None:
            self.client.close()
        self._notify_parent_entry_changed()
