"""后台自动抢课状态机引擎（试运行 / 等待开窗 / 会话自愈 / 互斥分组 / 验证码暂停）。"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import threading
import time
from typing import Any, Callable, Optional

from .client import (
    XsxkCaptchaRequiredError,
    XsxkClient,
    XsxkConflictPendingError,
    XsxkError,
    XsxkRateLimitError,
    XsxkRoundNotOpenError,
    XsxkSessionExpiredError,
    pick_round,
    pick_upcoming_round,
)
from .matcher import match_course
from .models import (
    CONCRETE_COURSE_TYPES,
    COURSE_TYPE_LABELS,
    COURSE_TYPE_SHORT_LABELS,
    CourseCandidate,
    GrabTarget,
    GrabberSettings,
    RoundInfo,
    format_datetime_str,
    is_within_daily_window,
    parse_datetime_str,
    parse_hm_str,
)

STATE_LABELS: dict[str, tuple[str, str]] = {
    "idle": ("已就绪", "muted"),
    "waiting_parent": ("等待主插件", "warning"),
    "logging_in": ("正在登录", "info"),
    "scheduled_wait": ("预约等待开窗", "info"),
    "pre_login": ("开窗前预登录", "info"),
    "outside_hours": ("非开放时段", "warning"),
    "waiting_round": ("等待开窗", "info"),
    "entering_round": ("进入轮次中", "info"),
    "running": ("抢课运行中", "success"),
    "dry_run": ("试运行中", "info"),
    "cooldown": ("限流冷却", "warning"),
    "captcha_paused": ("验证码暂停", "error"),
    "window_ended": ("开放时间已结束", "muted"),
    "completed": ("全部完成", "success"),
    "error": ("运行出错", "error"),
}

TARGET_STATUS_LABELS: dict[str, str] = {
    "pending": "待扫描",
    "matched": "已命中(试运行)",
    "enrolled": "已抢到",
    "skipped_group": "已跳过(同组已选)",
    "skipped_already": "已选过",
    "failed": "未成功",
}

_PERMANENT_FAIL_KEYWORDS = ("限选", "先修", "未满足", "不可选", "不能选", "不符合")


class CourseGrabberEngine:
    """线程安全的自动抢课后台调度引擎（绝不在工作线程直接操作 Qt 控件）。"""

    def __init__(
        self,
        client: XsxkClient,
        *,
        on_notify: Optional[Callable[[str, str], None]] = None,
        on_state_changed: Optional[Callable[[], None]] = None,
    ):
        self.client = client
        self._on_notify = on_notify
        self._on_state_changed = on_state_changed

        self._lock = threading.RLock()
        self._op_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._state = "idle"
        self._status_msg = "尚未启动"
        self._active_round: Optional[RoundInfo] = None
        self._next_open_at: Optional[datetime] = None
        self._last_rounds: list[dict[str, Any]] = []
        self._cooldown_until = 0.0
        self._last_keepalive_ts = 0.0
        self._dry_run = True
        self._stats = {
            "cycle_count": 0,
            "matched_count": 0,
            "enrolled_count": 0,
            "rate_limit_count": 0,
            "relogin_count": 0,
        }
        self._target_states: dict[str, dict[str, Any]] = {}
        self._matched_map: dict[tuple[str, str], dict[str, Any]] = {}
        self._notified_dry_hits: set[tuple[str, str]] = set()
        self._enrolled_groups: set[str] = set()
        self._blocked_pairs: set[tuple[str, str]] = set()
        self._resolved_slots: dict[str, tuple[str, int]] = {}
        self._resolved_empty_streaks: dict[str, int] = {}
        self._unavailable_types: set[str] = set()
        self._logs: deque[dict[str, str]] = deque(maxlen=400)

    def _emit_changed(self):
        cb = self._on_state_changed
        if callable(cb):
            try:
                cb()
            except Exception:
                pass

    def _notify(self, title: str, body: str):
        cb = self._on_notify
        if callable(cb):
            try:
                cb(title, body)
            except Exception:
                pass

    def _log(self, level: str, message: str):
        entry = {
            "time": datetime.now().strftime("%H:%M:%S"),
            "level": level,
            "message": str(message or ""),
        }
        with self._lock:
            self._logs.append(entry)

    def _set_state(self, state: str, message: str = "", *, cooldown_until: float = 0.0):
        with self._lock:
            self._state = state
            if message:
                self._status_msg = message
            self._cooldown_until = cooldown_until
        self._emit_changed()

    def _set_target_state(self, target_id: str, status: str, detail: str = ""):
        with self._lock:
            cur = self._target_states.get(target_id) or {"status": "pending", "detail": "", "matched_count": 0}
            cur["status"] = status
            cur["detail"] = detail
            cur["updated_at"] = datetime.now().strftime("%H:%M:%S")
            self._target_states[target_id] = cur

    @staticmethod
    def _cand_matches_target_identity(target: GrabTarget, cand: CourseCandidate) -> bool:
        """判断候选是否匹配目标的教学班号或课程编号（即使教师/时间/余量暂未满足）。"""
        want_lid = str(target.lesson_id or "").strip()
        if want_lid and str(cand.lesson_id or "").strip() == want_lid:
            return True
        want_code = str(target.course_code or "").strip().upper()
        if want_code:
            cand_code = str(cand.code or "").strip().upper()
            if cand_code and (cand_code == want_code or cand_code.startswith(want_code)):
                return True
        return False

    def _build_probe_plan(self, target: GrabTarget, settings: GrabberSettings) -> list[tuple[str, int]]:
        """生成本次目标的选课类型探测计划 [(course_type, public_category), ...]。"""
        ct = target.course_type if target.course_type in COURSE_TYPE_LABELS else "auto"
        if ct == "auto":
            base: list[tuple[str, int]] = [(t, 0) for t in CONCRETE_COURSE_TYPES]
        else:
            first = (ct, int(target.public_category or 0) if ct == "public" else 0)
            base = [first]
            if settings.auto_fallback_course_type and target.effective_keyword():
                if ct == "public" and first[1] != 0:
                    base.append(("public", 0))
                for other in CONCRETE_COURSE_TYPES:
                    if other != ct:
                        base.append((other, 0))

        with self._lock:
            unavail = set(self._unavailable_types)
            pinned = self._resolved_slots.get(target.id)
            streak = self._resolved_empty_streaks.get(target.id, 0)

        plan = [s for s in base if s[0] not in unavail]
        if not plan:
            plan = list(base)
        if pinned is not None and pinned in plan:
            if streak < 5:
                return [pinned]
            return [pinned] + [s for s in plan if s != pinned]
        return plan

    def _pin_resolved_slot(self, target: GrabTarget, slot: tuple[str, int], *, from_match: bool):
        slot_ct, slot_pcat = slot
        orig_pcat = int(target.public_category or 0) if target.course_type == "public" else 0
        orig_slot = (target.course_type, orig_pcat)
        need_log = False
        with self._lock:
            prev_slot = self._resolved_slots.get(target.id)
            self._resolved_slots[target.id] = slot
            self._resolved_empty_streaks[target.id] = 0
            cur = self._target_states.get(target.id) or {"status": "pending", "detail": "", "matched_count": 0}
            cur["resolved_type"] = slot_ct
            self._target_states[target.id] = cur
            if prev_slot != slot and (target.course_type == "auto" or slot != orig_slot):
                need_log = True
        if need_log:
            dst_lbl = COURSE_TYPE_LABELS.get(slot_ct, slot_ct)
            if slot_ct == "public" and slot_pcat == 0 and target.course_type == "public" and orig_pcat != 0:
                dst_lbl = f"{dst_lbl}（全部素质类别）"
            reason = "命中目标" if from_match else "检测到目标课程"
            self._log("INFO", f"[自动识别] 「{target.display_course()}」在「{dst_lbl}」中{reason}，后续将优先检索此类型")

    def _scan_target_candidates(
        self,
        target: GrabTarget,
        settings: GrabberSettings,
        _cycle_no: int,
    ) -> tuple[list[CourseCandidate], int, list[str], Optional[tuple[str, int]]]:
        """按探测计划依次检索选课类型，自动兜底跨类型并缓存命中的类型槽位。"""
        plan = self._build_probe_plan(target, settings)
        with self._lock:
            pinned = self._resolved_slots.get(target.id)

        probed_types: list[str] = []
        not_open_errors: list[tuple[str, XsxkRoundNotOpenError]] = []
        any_success = False
        total_raw_cands = 0
        matched_cands: list[CourseCandidate] = []
        matched_slot: Optional[tuple[str, int]] = None
        identity_slots: list[tuple[str, int]] = []

        for slot_ct, slot_pcat in plan:
            if self._stop_event.is_set():
                break
            if slot_ct not in probed_types:
                probed_types.append(slot_ct)
            try:
                cands, _total = self.client.search_courses(
                    target,
                    self._stop_event,
                    start=0,
                    page_size=20,
                    course_type_override=slot_ct,
                    public_category_override=slot_pcat,
                )
            except XsxkRoundNotOpenError as exc:
                not_open_errors.append((slot_ct, exc))
                continue

            any_success = True
            total_raw_cands += len(cands)
            slot_matched: list[CourseCandidate] = []
            slot_has_identity = False
            for cand in cands:
                ok_m, _reason = match_course(target, cand)
                if ok_m:
                    if not settings.dry_run and (target.id, cand.lesson_id) in self._blocked_pairs:
                        continue
                    slot_matched.append(cand)
                elif self._cand_matches_target_identity(target, cand):
                    slot_has_identity = True

            if slot_matched:
                matched_cands = slot_matched
                matched_slot = (slot_ct, slot_pcat)
                break
            if slot_has_identity and (slot_ct, slot_pcat) not in identity_slots:
                identity_slots.append((slot_ct, slot_pcat))

        if not any_success and not_open_errors:
            raise not_open_errors[0][1]

        if any_success and not_open_errors:
            newly_unavail: list[str] = []
            with self._lock:
                for bad_ct, _exc in not_open_errors:
                    if bad_ct not in self._unavailable_types:
                        self._unavailable_types.add(bad_ct)
                        newly_unavail.append(bad_ct)
            for bad_ct in newly_unavail:
                lbl = COURSE_TYPE_SHORT_LABELS.get(bad_ct, bad_ct)
                self._log("INFO", f"选课类型「{lbl}」在当前轮次暂未开放，本轮后续将自动跳过")

        if matched_slot is not None:
            self._pin_resolved_slot(target, matched_slot, from_match=True)
        elif len(identity_slots) == 1 and (len(plan) > 1 or plan == [identity_slots[0]]):
            self._pin_resolved_slot(target, identity_slots[0], from_match=False)
        elif pinned is not None:
            with self._lock:
                if len(plan) == 1 and plan[0] == pinned:
                    self._resolved_empty_streaks[target.id] = self._resolved_empty_streaks.get(target.id, 0) + 1
                else:
                    self._resolved_empty_streaks[target.id] = 0

        return matched_cands, total_raw_cands, probed_types, matched_slot

    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def set_waiting_parent(self, waiting: bool):
        if waiting:
            self.stop(wait_sec=0.5)
            self.client.reset_session()
            self._set_state("waiting_parent", "等待主插件「汕大助手」启用")
        else:
            with self._lock:
                if self._state == "waiting_parent":
                    self._state = "idle"
                    self._status_msg = "主插件已恢复，可随时启动"
            self._emit_changed()

    def clear_logs(self):
        with self._lock:
            self._logs.clear()

    def reset_target_states(self):
        with self._lock:
            self._target_states.clear()
            self._matched_map.clear()
            self._notified_dry_hits.clear()
            self._enrolled_groups.clear()
            self._blocked_pairs.clear()
            self._resolved_slots.clear()
            self._resolved_empty_streaks.clear()
            self._unavailable_types.clear()
            self._stats["matched_count"] = 0
            self._stats["enrolled_count"] = 0
        self._emit_changed()

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            rem = max(0, int(round(self._cooldown_until - now_mono))) if self._cooldown_until > now_mono else 0
            next_open = self._next_open_at
            open_rem = 0
            if next_open is not None:
                open_rem = max(0, int(round((next_open - self.client.now_dt()).total_seconds())))
            return {
                "state": self._state,
                "status_msg": self._status_msg,
                "running": self._thread is not None and self._thread.is_alive(),
                "dry_run": self._dry_run,
                "active_round": self._active_round.to_dict() if self._active_round else None,
                "cooldown_remaining_sec": rem,
                "next_open_at": format_datetime_str(next_open) if next_open is not None else "",
                "open_countdown_sec": open_rem,
                "last_rounds": [dict(r) for r in self._last_rounds],
                "clock_offset_sec": round(self.client.get_clock_offset_sec(), 2),
                "clock_synced": self.client.is_clock_synced(),
                "stats": {
                    **self._stats,
                    "request_count": self.client.limiter.request_count,
                },
                "target_states": {k: dict(v) for k, v in self._target_states.items()},
                "matched_candidates": [dict(v) for v in self._matched_map.values()],
                "logs": list(self._logs),
            }

    @staticmethod
    def _round_to_dict(r: RoundInfo, now: datetime) -> dict[str, Any]:
        d = r.to_dict()
        d["status"] = r.time_status(now)
        d["status_label"] = r.status_label(now)
        return d

    def _record_rounds(self, rounds: list[RoundInfo], now: datetime):
        enriched = [self._round_to_dict(r, now) for r in rounds]
        with self._lock:
            self._last_rounds = enriched

    def start(
        self,
        username: str,
        password: str,
        settings: GrabberSettings,
        targets: list[GrabTarget],
    ) -> tuple[bool, str]:
        if self.is_running():
            return False, "抢课任务已在运行中"
        if not str(username or "").strip() or not str(password or ""):
            return False, "未配置可用的教务账号或密码"

        if settings.schedule_enabled:
            raw_s = str(settings.schedule_start or "").strip()
            raw_e = str(settings.schedule_end or "").strip()
            sdt = parse_datetime_str(raw_s) if raw_s else None
            edt = parse_datetime_str(raw_e) if raw_e else None
            if raw_s and sdt is None:
                return False, "预约开始时间格式无效，请使用 YYYY-MM-DD HH:MM:SS"
            if raw_e and edt is None:
                return False, "预约结束时间格式无效，请使用 YYYY-MM-DD HH:MM:SS"
            if sdt is not None and edt is not None and edt <= sdt:
                return False, "预约结束时间必须晚于开始时间"
            if edt is not None and edt <= self.client.now_dt():
                return False, f"预约结束时间（{format_datetime_str(edt)}）已过，请重新设置"

        if settings.daily_window_enabled:
            if parse_hm_str(settings.daily_window_start) is None or parse_hm_str(settings.daily_window_end) is None:
                return False, "每日开放时段格式无效，请使用 HH:MM（如 08:00 与 23:00）"

        enabled_targets = sorted(
            [GrabTarget.from_dict(t.to_dict()) for t in (targets or ()) if t.enabled],
            key=lambda x: x.priority,
        )
        if not enabled_targets:
            return False, "请至少添加并启用一条抢课目标课程"

        for t in enabled_targets:
            if t.course_type in ("auto", "inplan") and not t.effective_keyword():
                kind_lbl = "自动识别" if t.course_type == "auto" else "计划选课"
                return False, f"{kind_lbl}目标「{t.display_course()}」必须填写关键词、课程编号或课程名称"

        self.client.set_min_interval(settings.min_request_interval_sec)
        self._stop_event.clear()

        with self._lock:
            self._dry_run = bool(settings.dry_run)
            self._active_round = None
            self._next_open_at = None
            self._stats["cycle_count"] = 0
            self._stats["rate_limit_count"] = 0
            self._stats["relogin_count"] = 0
            self._notified_dry_hits.clear()
            self._resolved_slots.clear()
            self._resolved_empty_streaks.clear()
            self._unavailable_types.clear()
            for t in enabled_targets:
                prev = self._target_states.get(t.id) or {}
                if prev.get("status") not in ("enrolled", "skipped_already", "skipped_group"):
                    self._target_states[t.id] = {
                        "status": "pending",
                        "detail": "等待扫描",
                        "matched_count": 0,
                        "updated_at": datetime.now().strftime("%H:%M:%S"),
                    }

        mode_txt = "试运行（只检索匹配不提交）" if settings.dry_run else "正式抢课（命中即提交）"
        self._log("INFO", f"启动任务：{mode_txt}，共 {len(enabled_targets)} 条启用目标，请求间隔 {settings.min_request_interval_sec:.1f}s")
        self._set_state("logging_in", "正在准备启动任务…")

        th = threading.Thread(
            target=self._run_loop,
            args=(username, password, GrabberSettings.from_dict(settings.to_dict()), enabled_targets),
            name="CourseGrabberWorker",
            daemon=True,
        )
        with self._lock:
            self._thread = th
        th.start()
        return True, f"已启动（{mode_txt}）"

    def stop(self, wait_sec: float = 0.0):
        self._stop_event.set()
        th = self._thread
        if th is not None and th.is_alive() and wait_sec > 0:
            th.join(timeout=wait_sec)
        if th is None or not th.is_alive():
            with self._lock:
                self._next_open_at = None
                if self._state not in ("waiting_parent", "captcha_paused", "completed", "window_ended"):
                    self._state = "idle"
                    self._status_msg = "已停止"
            self._emit_changed()

    def _sleep(self, seconds: float) -> bool:
        if seconds <= 0:
            return not self._stop_event.is_set()
        return not self._stop_event.wait(seconds)

    def _record_matched(self, target: GrabTarget, cand: CourseCandidate, status_text: str):
        key = (target.id, cand.lesson_id or f"{cand.code}:{cand.teacher}:{cand.time_text}")
        with self._lock:
            is_new = key not in self._matched_map
            self._matched_map[key] = {
                **cand.to_dict(),
                "target_id": target.id,
                "target_label": target.display_course(),
                "status": status_text,
                "updated_at": datetime.now().strftime("%H:%M:%S"),
            }
            if is_new:
                self._stats["matched_count"] += 1

    def _handle_cooldown(self, settings: GrabberSettings, reason: str):
        wait_s = max(5.0, float(settings.rate_limit_cooldown_sec or 30.0))
        with self._lock:
            self._stats["rate_limit_count"] += 1
        self._log("WARN", f"{reason}，进入冷却 {wait_s:.0f}s 后自动重登")
        self._set_state("cooldown", f"高频熔断冷却中（{wait_s:.0f}s）", cooldown_until=time.monotonic() + wait_s)
        self.client.reset_session()
        self._sleep(wait_s)

    def _log_clock_offset_if_needed(self):
        if self.client.is_clock_synced():
            off = self.client.get_clock_offset_sec()
            if abs(off) >= 1.0:
                direction = "慢" if off > 0 else "快"
                self._log("INFO", f"已通过教务服务器校准时钟：本机比服务器{direction} {abs(off):.1f}s")

    def _set_next_open_at(self, dt: Optional[datetime]):
        with self._lock:
            self._next_open_at = dt

    def _wait_until_open(
        self,
        target_dt: datetime,
        reason_state: str,
        label: str,
        username: str,
        password: str,
        settings: GrabberSettings,
        need_login: bool,
    ) -> tuple[bool, bool]:
        """休眠等待目标开放时刻，并在临近开窗 pre_login_sec 秒内自动预登录热身与校时。

        返回 (should_continue, need_login)。
        """
        pre_sec = max(15, int(settings.pre_login_sec or 90))
        target_str = format_datetime_str(target_dt)
        self._set_next_open_at(target_dt)
        logged_wait = False

        while not self._stop_event.is_set():
            now = self.client.now_dt()
            rem = (target_dt - now).total_seconds()
            if rem <= 0:
                self._set_next_open_at(None)
                return True, need_login

            if rem > pre_sec:
                if not logged_wait:
                    self._log("INFO", f"{label}：将在 {target_str} 开放（提前 {pre_sec}s 预登录）")
                    logged_wait = True
                self._set_state(reason_state, f"{label}（目标 {target_str}）")
                if not self._sleep(min(rem - pre_sec, 30.0)):
                    return False, need_login
                continue

            # 进入预登录热身窗口
            if need_login:
                self._set_state("pre_login", f"临近开窗（{target_str}），正在提前登录并校准时钟…")
                try:
                    self.client.login(username, password, self._stop_event)
                    self._last_keepalive_ts = time.monotonic()
                    need_login = False
                    self._log("INFO", f"开窗前预登录成功，等待 {target_str} 准点进入")
                    self._log_clock_offset_if_needed()
                except XsxkRoundNotOpenError as exc:
                    self._log("INFO", f"预登录暂未开放（{exc}），等待开窗后再试")
                    self._set_state(reason_state, f"{label}：系统暂未开放登录（目标 {target_str}）")
                    retry_wait = min(max(0.2, rem), max(settings.min_request_interval_sec, 5.0))
                    if not self._sleep(retry_wait):
                        return False, need_login
                    continue
                rem = (target_dt - self.client.now_dt()).total_seconds()
                if rem <= 0:
                    self._set_next_open_at(None)
                    return True, need_login

            self._set_state(reason_state, f"{label}（目标 {target_str}）")
            if not self._sleep(min(rem, 1.0)):
                return False, need_login

        return False, need_login

    def _run_loop(
        self,
        username: str,
        password: str,
        settings: GrabberSettings,
        targets: list[GrabTarget],
    ):
        try:
            with self._op_lock:
                need_login = True
                need_round = True
                selected_codes: set[str] = set()
                sched_start_dt = parse_datetime_str(settings.schedule_start) if settings.schedule_enabled else None
                sched_end_dt = parse_datetime_str(settings.schedule_end) if settings.schedule_enabled else None
                discovered_open_dt: Optional[datetime] = None
                burst_until_mono = 0.0

                while not self._stop_event.is_set():
                    try:
                        now = self.client.now_dt()

                        # 0. 预约结束时间检查
                        if sched_end_dt is not None and now >= sched_end_dt:
                            msg = f"已到达预约结束时间（{format_datetime_str(sched_end_dt)}），任务自动结束"
                            self._set_next_open_at(None)
                            self._log("INFO", msg)
                            self._set_state("window_ended", msg)
                            if settings.notify_on_success:
                                self._notify("抢课任务已到结束时间", msg)
                            return

                        # 0.1 每日开放时段检查
                        if settings.daily_window_enabled:
                            in_win, next_daily = is_within_daily_window(
                                now,
                                settings.daily_window_start,
                                settings.daily_window_end,
                            )
                            if not in_win and next_daily is not None:
                                ok_w, need_login = self._wait_until_open(
                                    next_daily,
                                    "outside_hours",
                                    f"当前不在每日开放时段（{settings.daily_window_start}-{settings.daily_window_end}）",
                                    username,
                                    password,
                                    settings,
                                    need_login,
                                )
                                if not ok_w:
                                    break
                                need_round = True
                                burst_until_mono = time.monotonic() + 120.0
                                continue

                        # 0.2 预约开始时间 / 自动识别的下一轮开放时间
                        target_open_dt: Optional[datetime] = None
                        target_open_label = "预约等待选课开放"
                        if sched_start_dt is not None and sched_start_dt > now:
                            target_open_dt = sched_start_dt
                            target_open_label = "预约等待开抢"
                        elif discovered_open_dt is not None and discovered_open_dt > now:
                            target_open_dt = discovered_open_dt
                            target_open_label = "等待选课轮次开放"

                        if target_open_dt is not None:
                            ok_w, need_login = self._wait_until_open(
                                target_open_dt,
                                "scheduled_wait",
                                target_open_label,
                                username,
                                password,
                                settings,
                                need_login,
                            )
                            if not ok_w:
                                break
                            if discovered_open_dt is not None and target_open_dt == discovered_open_dt:
                                discovered_open_dt = None
                            need_round = True
                            burst_until_mono = time.monotonic() + 120.0
                            continue

                        # 1. SSO 登录
                        if need_login:
                            self._set_state("logging_in", "正在登录教务 SSO…")
                            self.client.login(username, password, self._stop_event)
                            self._last_keepalive_ts = time.monotonic()
                            need_login = False
                            need_round = True
                            self._log("INFO", "教务 SSO 登录成功")
                            self._log_clock_offset_if_needed()

                        # 2. 探测并进入轮次
                        if need_round:
                            self._set_state("waiting_round", "正在检查开放的选课轮次…")
                            rounds = self.client.fetch_rounds(self._stop_event)
                            now = self.client.now_dt()
                            self._record_rounds(rounds, now)
                            chosen = pick_round(rounds, settings.round_keyword, now=now)
                            if chosen is None:
                                upcoming = pick_upcoming_round(rounds, settings.round_keyword, now=now)
                                if (
                                    upcoming is not None
                                    and settings.auto_follow_round_time
                                    and upcoming.start_dt() is not None
                                    and upcoming.start_dt() > now
                                ):
                                    discovered_open_dt = upcoming.start_dt()
                                    self._log(
                                        "INFO",
                                        f"检测到未开始轮次「{upcoming.name or upcoming.term}」，"
                                        f"将于 {format_datetime_str(discovered_open_dt)} 自动唤醒开抢",
                                    )
                                    continue

                                in_burst = time.monotonic() < burst_until_mono
                                wait_s = (
                                    max(settings.min_request_interval_sec, 3.0)
                                    if in_burst
                                    else settings.round_wait_interval_sec
                                )
                                if rounds:
                                    statuses = {r.time_status(now) for r in rounds}
                                    if upcoming is not None and upcoming.start_dt() is not None:
                                        reason_txt = (
                                            f"下一轮「{upcoming.name or upcoming.term}」"
                                            f"将于 {format_datetime_str(upcoming.start_dt())} 开放"
                                        )
                                    elif statuses == {"ended"}:
                                        reason_txt = "当前列表中的选课轮次均已结束"
                                    elif statuses <= {"preview", "ended"}:
                                        reason_txt = "当前仅开放预选预览，尚未开放正式选课"
                                    else:
                                        reason_txt = "当前暂无可进入的正式选课轮次"
                                else:
                                    reason_txt = "当前暂无开放选课轮次"
                                self._log("INFO", f"{reason_txt}，{wait_s:.0f}s 后重试")
                                self._set_state("waiting_round", f"{reason_txt}（{wait_s:.0f}s 后重试）")
                                if not self._sleep(wait_s):
                                    break
                                if settings.keepalive_interval_sec > 0 and (time.monotonic() - self._last_keepalive_ts) >= settings.keepalive_interval_sec:
                                    self._last_keepalive_ts = time.monotonic()
                                    if not self.client.keepalive(self._stop_event):
                                        need_login = True
                                continue

                            with self._lock:
                                self._active_round = chosen
                                self._resolved_slots.clear()
                                self._resolved_empty_streaks.clear()
                                self._unavailable_types.clear()
                            self._set_state("entering_round", f"进入轮次：{chosen.name or chosen.xkid}")
                            if any(t.course_type == "auto" for t in targets) or settings.auto_fallback_course_type:
                                shell_types = ("inplan", "public")
                            else:
                                shell_types = sorted({t.course_type for t in targets if t.course_type in ("inplan", "public")}) or ("inplan",)
                            enter_info = self.client.enter_round(
                                chosen.xkid,
                                self._stop_event,
                                check_shell_types=shell_types,
                            )
                            self._log("INFO", f"已进入选课轮次：{chosen.term} {chosen.name}（{chosen.xkid[:8]}…）")
                            if enter_info.get("captcha_required"):
                                msg = "检测到选课页面已开启验证码，已自动暂停，请前往教务网页端处理"
                                self._log("ERROR", msg)
                                self._set_state("captcha_paused", msg)
                                if settings.notify_on_success:
                                    self._notify("教务抢课已暂停（需验证码）", msg)
                                return

                            if settings.auto_skip_already_selected and chosen.term:
                                try:
                                    selected_codes = self.client.fetch_selected_course_codes(chosen.term, self._stop_event)
                                    if selected_codes:
                                        self._log("INFO", f"已拉取当前已选课程 {len(selected_codes)} 门用于防重")
                                except XsxkRateLimitError:
                                    raise
                                except XsxkSessionExpiredError:
                                    raise
                                except Exception:
                                    selected_codes = set()

                            need_round = False
                            run_state = "dry_run" if settings.dry_run else "running"
                            run_msg = "试运行检索中（不提交选课）" if settings.dry_run else "正在轮询并尝试抢课…"
                            self._set_state(run_state, run_msg)

                        # 3. 定时保活
                        if settings.keepalive_interval_sec > 0 and (time.monotonic() - self._last_keepalive_ts) >= settings.keepalive_interval_sec:
                            self._last_keepalive_ts = time.monotonic()
                            if not self.client.keepalive(self._stop_event):
                                need_login = True
                                continue

                        # 4. 单轮遍历目标
                        with self._lock:
                            self._stats["cycle_count"] += 1
                            cycle_no = self._stats["cycle_count"]

                        pending_count = 0
                        for target in targets:
                            if self._stop_event.is_set():
                                break
                            with self._lock:
                                t_state = (self._target_states.get(target.id) or {}).get("status", "pending")
                            if t_state in ("enrolled", "skipped_already", "skipped_group"):
                                continue

                            # 互斥组检查
                            gtag = target.group_tag.strip()
                            if gtag and gtag in self._enrolled_groups:
                                self._set_target_state(target.id, "skipped_group", f"同组「{gtag}」已抢到")
                                self._log("INFO", f"跳过目标「{target.display_course()}」：互斥组「{gtag}」已有课程成功")
                                continue

                            # 已选防重检查
                            t_code = target.course_code.strip().upper()
                            if settings.auto_skip_already_selected and t_code and t_code in selected_codes:
                                self._set_target_state(target.id, "skipped_already", "课程已在当前已选列表中")
                                if gtag:
                                    self._enrolled_groups.add(gtag)
                                self._log("INFO", f"跳过已选课程：{target.display_course()}")
                                continue

                            pending_count += 1
                            matched_cands, total_raw_cands, probed_types, _matched_slot = self._scan_target_candidates(
                                target,
                                settings,
                                cycle_no,
                            )

                            with self._lock:
                                cur = self._target_states.get(target.id) or {}
                                cur["matched_count"] = len(matched_cands)
                                self._target_states[target.id] = cur

                            if not matched_cands:
                                if len(probed_types) > 1:
                                    probed_lbl = "/".join(COURSE_TYPE_SHORT_LABELS.get(ct, ct) for ct in probed_types)
                                    detail_txt = f"第 {cycle_no} 轮扫描（{probed_lbl}）：暂未命中（返回 {total_raw_cands} 条）"
                                else:
                                    detail_txt = f"第 {cycle_no} 轮扫描：暂未命中（返回 {total_raw_cands} 条）"
                                self._set_target_state(target.id, "pending", detail_txt)
                                continue

                            if settings.dry_run:
                                self._set_target_state(
                                    target.id,
                                    "matched",
                                    f"试运行命中 {len(matched_cands)} 个教学班",
                                )
                                for cand in matched_cands:
                                    self._record_matched(target, cand, "试运行命中")
                                    hit_key = (target.id, cand.lesson_id)
                                    if hit_key not in self._notified_dry_hits:
                                        self._notified_dry_hits.add(hit_key)
                                        type_tag = ""
                                        if target.course_type == "auto" or cand.course_type != target.course_type:
                                            type_tag = f"[{COURSE_TYPE_SHORT_LABELS.get(cand.course_type, cand.course_type)}] "
                                        self._log(
                                            "INFO",
                                            f"[试运行命中] {type_tag}{cand.name} ({cand.code}) | {cand.teacher} | {cand.time_text} | 余:{cand.remaining}",
                                        )
                                        if settings.notify_on_success:
                                            self._notify(
                                                "抢课试运行命中目标",
                                                f"「{cand.name}」({cand.teacher}) 剩余 {cand.remaining or '?'}，当前为试运行未提交",
                                            )
                                continue

                            # 正式提交模式：每轮对每个命中教学班最多尝试一次
                            enrolled_this_target = False
                            last_fail_msg = ""
                            for cand in matched_cands:
                                if self._stop_event.is_set():
                                    break
                                pair = (target.id, cand.lesson_id)
                                if pair in self._blocked_pairs:
                                    continue
                                if not cand.lesson_id or not cand.enroll_id:
                                    last_fail_msg = "候选缺少 jx0404id 或 jx02id"
                                    continue
                                enroll_type = (
                                    cand.course_type
                                    if cand.course_type in CONCRETE_COURSE_TYPES
                                    else target.course_type
                                )
                                self._record_matched(target, cand, "正在提交")
                                try:
                                    ok_e, msg_e = self.client.enroll_course(
                                        enroll_type,
                                        cand.lesson_id,
                                        cand.enroll_id,
                                        self._stop_event,
                                    )
                                except XsxkConflictPendingError as exc:
                                    last_fail_msg = f"冲突待人工确认：{exc}"
                                    self._blocked_pairs.add(pair)
                                    self._record_matched(target, cand, "冲突待确认")
                                    self._log("WARN", f"「{cand.name}」({cand.teacher}) {last_fail_msg}")
                                    if settings.notify_on_success:
                                        self._notify("选课存在冲突待确认", f"「{cand.name}」{last_fail_msg}")
                                    continue

                                if ok_e:
                                    enrolled_this_target = True
                                    with self._lock:
                                        self._stats["enrolled_count"] += 1
                                    if gtag:
                                        self._enrolled_groups.add(gtag)
                                    if cand.code:
                                        selected_codes.add(cand.code.upper())
                                    self._record_matched(target, cand, "已抢到")
                                    self._set_target_state(
                                        target.id,
                                        "enrolled",
                                        f"已抢到：{cand.teacher} · {cand.location or cand.campus}",
                                    )
                                    self._log("SUCCESS", f"抢课成功：{cand.name} ({cand.code}) | {cand.teacher} | {cand.time_text}")
                                    if settings.notify_on_success:
                                        self._notify("抢课成功！", f"已成功选上「{cand.name}」（{cand.teacher}）")
                                    break

                                last_fail_msg = msg_e
                                self._record_matched(target, cand, f"失败：{msg_e[:20]}")
                                self._log("WARN", f"提交未成功：{cand.name} ({cand.teacher}) → {msg_e}")
                                if "已选" in msg_e:
                                    self._set_target_state(target.id, "skipped_already", msg_e)
                                    if gtag:
                                        self._enrolled_groups.add(gtag)
                                    enrolled_this_target = True
                                    break
                                if any(k in msg_e for k in _PERMANENT_FAIL_KEYWORDS):
                                    self._blocked_pairs.add(pair)

                            if not enrolled_this_target:
                                if matched_cands and all(
                                    (target.id, c.lesson_id) in self._blocked_pairs
                                    for c in matched_cands
                                ):
                                    with self._lock:
                                        self._resolved_slots.pop(target.id, None)
                                        self._resolved_empty_streaks.pop(target.id, None)
                                self._set_target_state(
                                    target.id,
                                    "failed" if last_fail_msg else "pending",
                                    last_fail_msg or "候选均已被跳过",
                                )

                        if not settings.dry_run and pending_count == 0:
                            self._log("SUCCESS", "所有启用目标已处理完毕，自动结束任务")
                            self._set_state("completed", "所有目标已完成")
                            return

                        if not self._sleep(settings.poll_cycle_interval_sec):
                            break

                    except InterruptedError:
                        break
                    except XsxkRateLimitError as exc:
                        self._handle_cooldown(settings, str(exc))
                        need_login = True
                        need_round = True
                    except XsxkSessionExpiredError as exc:
                        with self._lock:
                            self._stats["relogin_count"] += 1
                        self._log("WARN", f"{exc}，即将自动重新登录并恢复轮次")
                        need_login = True
                        need_round = True
                        if not self._sleep(2.0):
                            break
                    except XsxkRoundNotOpenError as exc:
                        self._log("INFO", f"{exc}，切回等待开窗")
                        if not getattr(self.client, "_logged_user", ""):
                            need_login = True
                        need_round = True
                        self._set_state("waiting_round", f"等待选课开放：{exc}")
                        if not self._sleep(settings.round_wait_interval_sec):
                            break
                    except XsxkCaptchaRequiredError as exc:
                        msg = f"选课提交触发验证码：{exc}，已自动暂停"
                        self._log("ERROR", msg)
                        self._set_state("captcha_paused", msg)
                        if settings.notify_on_success:
                            self._notify("教务抢课已暂停（需验证码）", msg)
                        return
                    except Exception as exc:
                        self._log("ERROR", f"运行异常：{exc}")
                        self._set_state("error", f"运行异常：{exc}")
                        if not self._sleep(max(3.0, settings.poll_cycle_interval_sec)):
                            break
        finally:
            with self._lock:
                self._thread = None
                self._next_open_at = None
                if self._state not in ("waiting_parent", "captcha_paused", "completed", "window_ended", "error"):
                    self._state = "idle"
                    self._status_msg = "已停止"
            self._emit_changed()

    def test_connection_and_rounds(self, username: str, password: str) -> dict[str, Any]:
        """只读检测 SSO 登录与当前开放轮次列表（不调用任何提交接口）。"""
        if self.is_running():
            snap = self.get_snapshot()
            return {
                "ok": True,
                "message": "任务正在运行中，已返回当前缓存轮次",
                "rounds": [snap["active_round"]] if snap["active_round"] else list(snap.get("last_rounds") or ()),
            }
        with self._op_lock:
            ev = threading.Event()
            try:
                self.client.login(username, password, ev)
                self._log_clock_offset_if_needed()
                rounds = self.client.fetch_rounds(ev)
                now = self.client.now_dt()
                self._record_rounds(rounds, now)
                enriched = [self._round_to_dict(r, now) for r in rounds]
                for r, rd in zip(rounds, enriched):
                    tr_part = f" | 时间: {r.time_range}" if r.time_range else ""
                    self._log(
                        "INFO",
                        f"[轮次明细] {r.term} {r.name or r.xkid[:8]} [{rd['status_label']}]{tr_part}",
                    )
                if not rounds:
                    msg = "登录成功，当前学校暂未开放选课轮次"
                else:
                    open_cnt = sum(1 for rd in enriched if rd["status"] == "open")
                    preview_cnt = sum(1 for rd in enriched if rd["status"] == "preview")
                    ended_cnt = sum(1 for rd in enriched if rd["status"] == "ended")
                    upcoming = pick_upcoming_round(rounds, "", now=now)
                    if open_cnt > 0:
                        msg = f"登录成功，检测到 {len(rounds)} 个轮次（{open_cnt} 个开放中）"
                    elif upcoming is not None and upcoming.start_dt() is not None:
                        msg = (
                            f"登录成功，当前未开放；下一轮「{upcoming.name or upcoming.term}」"
                            f"开放时间：{format_datetime_str(upcoming.start_dt())}"
                        )
                    elif preview_cnt > 0 and ended_cnt + preview_cnt == len(rounds):
                        msg = f"登录成功，检测到 {preview_cnt} 个预选预览轮次（暂未开放正式选课）"
                    elif ended_cnt == len(rounds):
                        msg = f"登录成功，检测到 {len(rounds)} 个轮次（均已结束）"
                    else:
                        msg = f"登录成功，检测到 {len(rounds)} 个选课轮次（暂未开放）"
                self._log("INFO", f"[检测轮次] {msg}")
                return {"ok": True, "message": msg, "rounds": enriched}
            except XsxkRoundNotOpenError as exc:
                msg = f"教务或选课系统当前暂未开放：{exc}"
                self._log("INFO", f"[检测轮次] {msg}")
                return {"ok": True, "message": msg, "rounds": []}
            except Exception as exc:
                msg = f"检测失败：{exc}"
                self._log("ERROR", f"[检测轮次] {msg}")
                return {"ok": False, "message": msg, "rounds": []}

    def manual_enroll_once(
        self,
        username: str,
        password: str,
        candidate: dict[str, Any],
        round_keyword: str = "",
    ) -> tuple[bool, str]:
        """在命中列表中手动单次提交某个教学班（仍经过全局限流器与会话引导）。"""
        if self.is_running():
            return False, "自动抢课任务正在运行，请先停止后再手动单次提交"
        ctype = str(candidate.get("course_type") or "inplan")
        lid = str(candidate.get("lesson_id") or "").strip()
        eid = str(candidate.get("enroll_id") or "").strip()
        if not lid or not eid:
            return False, "该候选缺少必要的教学班 ID 或课程 ID"

        with self._op_lock:
            ev = threading.Event()
            try:
                self.client.login(username, password, ev)
                rounds = self.client.fetch_rounds(ev)
                now = self.client.now_dt()
                self._record_rounds(rounds, now)
                chosen = pick_round(rounds, round_keyword, now=now)
                if chosen is None:
                    upcoming = pick_upcoming_round(rounds, round_keyword, now=now)
                    if upcoming is not None and upcoming.start_dt() is not None:
                        return (
                            False,
                            f"当前未开放正式选课轮次（下一轮「{upcoming.name or upcoming.term}」"
                            f"开放时间：{format_datetime_str(upcoming.start_dt())}）",
                        )
                    return False, "当前未开放正式选课轮次"
                self.client.enter_round(chosen.xkid, ev, check_shell_types=(ctype,))
                ok, msg = self.client.enroll_course(ctype, lid, eid, ev)
                level = "SUCCESS" if ok else "WARN"
                self._log(level, f"[手动单次提交] {candidate.get('name', '')} ({candidate.get('teacher', '')}) → {msg}")
                return ok, msg
            except Exception as exc:
                self._log("ERROR", f"[手动单次提交] 失败：{exc}")
                return False, str(exc)
