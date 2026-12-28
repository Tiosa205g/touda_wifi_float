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
)
from .matcher import match_course
from .models import CourseCandidate, GrabTarget, GrabberSettings, RoundInfo

STATE_LABELS: dict[str, tuple[str, str]] = {
    "idle": ("已就绪", "muted"),
    "waiting_parent": ("等待主插件", "warning"),
    "logging_in": ("正在登录", "info"),
    "waiting_round": ("等待开窗", "info"),
    "entering_round": ("进入轮次中", "info"),
    "running": ("抢课运行中", "success"),
    "dry_run": ("试运行中", "info"),
    "cooldown": ("限流冷却", "warning"),
    "captcha_paused": ("验证码暂停", "error"),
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
            self._stats["matched_count"] = 0
            self._stats["enrolled_count"] = 0
        self._emit_changed()

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            now_mono = time.monotonic()
            rem = max(0, int(round(self._cooldown_until - now_mono))) if self._cooldown_until > now_mono else 0
            return {
                "state": self._state,
                "status_msg": self._status_msg,
                "running": self._thread is not None and self._thread.is_alive(),
                "dry_run": self._dry_run,
                "active_round": self._active_round.to_dict() if self._active_round else None,
                "cooldown_remaining_sec": rem,
                "stats": {
                    **self._stats,
                    "request_count": self.client.limiter.request_count,
                },
                "target_states": {k: dict(v) for k, v in self._target_states.items()},
                "matched_candidates": [dict(v) for v in self._matched_map.values()],
                "logs": list(self._logs),
            }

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

        enabled_targets = sorted(
            [GrabTarget.from_dict(t.to_dict()) for t in (targets or ()) if t.enabled],
            key=lambda x: x.priority,
        )
        if not enabled_targets:
            return False, "请至少添加并启用一条抢课目标课程"

        for t in enabled_targets:
            if t.course_type == "inplan" and not t.effective_keyword():
                return False, f"计划选课目标「{t.display_course()}」必须填写关键词、课程编号或课程名称"

        self.client.set_min_interval(settings.min_request_interval_sec)
        self._stop_event.clear()

        with self._lock:
            self._dry_run = bool(settings.dry_run)
            self._active_round = None
            self._stats["cycle_count"] = 0
            self._stats["rate_limit_count"] = 0
            self._stats["relogin_count"] = 0
            self._notified_dry_hits.clear()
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
        self._set_state("logging_in", "正在登录统一身份认证…")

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
                if self._state not in ("waiting_parent", "captcha_paused", "completed"):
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

                while not self._stop_event.is_set():
                    try:
                        # 1. SSO 登录
                        if need_login:
                            self._set_state("logging_in", "正在登录教务 SSO…")
                            self.client.login(username, password, self._stop_event)
                            self._last_keepalive_ts = time.monotonic()
                            need_login = False
                            need_round = True
                            self._log("INFO", "教务 SSO 登录成功")

                        # 2. 探测并进入轮次
                        if need_round:
                            self._set_state("waiting_round", "正在检查开放的选课轮次…")
                            rounds = self.client.fetch_rounds(self._stop_event)
                            chosen = pick_round(rounds, settings.round_keyword)
                            if chosen is None:
                                self._log("INFO", f"当前暂无开放选课轮次，{settings.round_wait_interval_sec:.0f}s 后重试")
                                self._set_state("waiting_round", f"未开放选课，等待中（{settings.round_wait_interval_sec:.0f}s 后重试）")
                                if not self._sleep(settings.round_wait_interval_sec):
                                    break
                                if settings.keepalive_interval_sec > 0 and (time.monotonic() - self._last_keepalive_ts) >= settings.keepalive_interval_sec:
                                    self._last_keepalive_ts = time.monotonic()
                                    if not self.client.keepalive(self._stop_event):
                                        need_login = True
                                continue

                            with self._lock:
                                self._active_round = chosen
                            self._set_state("entering_round", f"进入轮次：{chosen.name or chosen.xkid}")
                            shell_types = sorted({t.course_type for t in targets if t.course_type in ("inplan", "public")})
                            enter_info = self.client.enter_round(
                                chosen.xkid,
                                self._stop_event,
                                check_shell_types=shell_types or ("inplan",),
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
                            cands, _total = self.client.search_courses(target, self._stop_event, start=0, page_size=20)
                            matched_cands: list[CourseCandidate] = []
                            for cand in cands:
                                ok_m, _reason = match_course(target, cand)
                                if ok_m:
                                    matched_cands.append(cand)

                            with self._lock:
                                cur = self._target_states.get(target.id) or {}
                                cur["matched_count"] = len(matched_cands)
                                self._target_states[target.id] = cur

                            if not matched_cands:
                                self._set_target_state(target.id, "pending", f"第 {cycle_no} 轮扫描：暂未命中（返回 {len(cands)} 条）")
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
                                        self._log(
                                            "INFO",
                                            f"[试运行命中] {cand.name} ({cand.code}) | {cand.teacher} | {cand.time_text} | 余:{cand.remaining}",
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
                                self._record_matched(target, cand, "正在提交")
                                try:
                                    ok_e, msg_e = self.client.enroll_course(
                                        target.course_type,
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
                        need_round = True
                        self._set_state("waiting_round", "等待选课轮次开放…")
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
                if self._state not in ("waiting_parent", "captcha_paused", "completed", "error"):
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
                "rounds": [snap["active_round"]] if snap["active_round"] else [],
            }
        with self._op_lock:
            ev = threading.Event()
            try:
                self.client.login(username, password, ev)
                rounds = self.client.fetch_rounds(ev)
                if rounds:
                    msg = f"登录成功，检测到 {len(rounds)} 个选课轮次"
                else:
                    msg = "登录成功，当前学校暂未开放选课轮次"
                self._log("INFO", f"[检测轮次] {msg}")
                return {"ok": True, "message": msg, "rounds": [r.to_dict() for r in rounds]}
            except XsxkRoundNotOpenError:
                msg = "登录成功，当前学校暂未开放选课轮次"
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
                chosen = pick_round(rounds, round_keyword)
                if chosen is None:
                    return False, "当前未开放正式选课轮次"
                self.client.enter_round(chosen.xkid, ev, check_shell_types=(ctype,))
                ok, msg = self.client.enroll_course(ctype, lid, eid, ev)
                level = "SUCCESS" if ok else "WARN"
                self._log(level, f"[手动单次提交] {candidate.get('name', '')} ({candidate.get('teacher', '')}) → {msg}")
                return ok, msg
            except Exception as exc:
                self._log("ERROR", f"[手动单次提交] 失败：{exc}")
                return False, str(exc)
