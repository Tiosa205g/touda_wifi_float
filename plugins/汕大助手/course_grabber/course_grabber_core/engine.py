"""后台自动抢课状态机引擎（试运行 / 等待开窗 / 会话自愈 / 互斥分组 / 验证码暂停）。"""

from __future__ import annotations

from collections import deque
from datetime import datetime
import re
import threading
import time
from typing import Any, Callable, Optional

from .client import (
    SHELL_ENDPOINTS,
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
    RATE_LIMIT_MODE_LABELS,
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
_LIMIT_FAIL_KEYWORDS = ("学分", "上限", "超过", "超限", "门数", "最多", "不能超过")
_ALREADY_SELECTED_KEYWORDS = (
    "已选该",
    "已选此",
    "已经选",
    "重复选",
    "已选过",
    "不可重复",
    "不能重复",
    "已选中",
    "已存在选课",
)


def _classify_enroll_failure(msg: str) -> str:
    """将选课提交失败消息分类：conflict / limit / already_selected / permanent / transient。"""
    s = str(msg or "").strip()
    if "冲突" in s:
        # 必须在 already_selected 之前判断，避免「与已选课程时间冲突」被误判为已选过
        return "conflict"
    if any(k in s for k in _LIMIT_FAIL_KEYWORDS):
        return "limit"
    if any(k in s for k in _ALREADY_SELECTED_KEYWORDS) or "已选" in s:
        return "already_selected"
    if any(k in s for k in _PERMANENT_FAIL_KEYWORDS):
        return "permanent"
    return "transient"


_BATCH_PREFIX_RE = re.compile(r"^([A-Za-z]{3})")


def _extract_batch_prefix(target: GrabTarget) -> str:
    kw = str(target.effective_keyword() or "").strip()
    if not kw:
        return ""
    m = _BATCH_PREFIX_RE.match(kw)
    if not m:
        return ""
    return m.group(1).upper()


def _target_matches_batch_keyword(target: GrabTarget, cand: CourseCandidate) -> bool:
    """复用批量查询缓存时，若目标仅填写了 keyword（未填编号/名称/班号），则在本地补充关键词过滤。"""
    if str(target.lesson_id or "").strip() or str(target.course_code or "").strip() or str(target.course_name or "").strip():
        return True
    kw = str(target.effective_keyword() or "").strip().lower()
    if not kw:
        return True
    hay = f"{cand.code} {cand.name}".lower()
    return kw in hay


def _interleave_targets_by_type(targets: list[GrabTarget], type_of: Callable[[GrabTarget], str]) -> list[GrabTarget]:
    """在保持同一选课类型内优先级不变的前提下，交错不同选课类型以充分利用跨接口零间隔特性。"""
    if len(targets) <= 2:
        return list(targets)
    # 若存在跨选课类型的互斥分组，保持严格原始优先级顺序以免破坏互斥组先后语义
    group_types: dict[str, set[str]] = {}
    for t in targets:
        gt = str(t.group_tag or "").strip()
        if gt:
            group_types.setdefault(gt, set()).add(type_of(t))
    if any(len(s) > 1 for s in group_types.values()):
        return list(targets)

    buckets: dict[str, deque[GrabTarget]] = {}
    order: list[str] = []
    for t in targets:
        ct = type_of(t)
        if ct not in buckets:
            buckets[ct] = deque()
            order.append(ct)
        buckets[ct].append(t)
    if len(order) <= 1:
        return list(targets)

    out: list[GrabTarget] = []
    while True:
        added = False
        for ct in order:
            q = buckets[ct]
            if q:
                out.append(q.popleft())
                added = True
        if not added:
            break
    return out


class CourseGrabberEngine:
    """线程安全的自动抢课后台调度引擎（绝不在工作线程直接操作 Qt 控件）。"""

    def __init__(
        self,
        client: XsxkClient,
        *,
        on_notify: Optional[Callable[[str, str], None]] = None,
        on_state_changed: Optional[Callable[[], None]] = None,
        on_target_locked: Optional[Callable[[str, str, int], None]] = None,
    ):
        self.client = client
        self._on_notify = on_notify
        self._on_state_changed = on_state_changed
        self._on_target_locked = on_target_locked

        self._lock = threading.RLock()
        self._round_init_lock = threading.Lock()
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
        self._selected_codes: set[str] = set()
        self._blocked_pairs: set[tuple[str, str]] = set()
        self._blocked_reasons: dict[str, str] = {}
        self._resolved_slots: dict[str, tuple[str, int]] = {}
        self._resolved_empty_streaks: dict[str, int] = {}
        self._empty_fallback_until: dict[str, int] = {}
        self._logged_empty_targets: set[str] = set()
        self._unavailable_types: set[str] = set()
        self._non_batchable_prefixes: set[tuple[str, str]] = set()
        self._rl_streak = 0
        self._round_lottery_mode = False
        self._round_lottery_type = ""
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

    @staticmethod
    def _cand_matches_target_selected(target: GrabTarget, cand: CourseCandidate) -> bool:
        """判断已选中教学班（xkzt == '9'）是否对应当前目标。"""
        if CourseGrabberEngine._cand_matches_target_identity(target, cand):
            return True
        if str(target.lesson_id or "").strip() or str(target.course_code or "").strip():
            return False
        want_name = str(target.course_name or target.effective_keyword() or "").strip().lower()
        return bool(want_name and want_name in str(cand.name or "").strip().lower())

    def _build_probe_plan(
        self,
        target: GrabTarget,
        settings: GrabberSettings,
        cycle_no: int = 1,
    ) -> tuple[list[tuple[str, int]], bool]:
        """生成本次目标的选课类型探测计划 [(course_type, public_category), ...] 及是否为全量探测。"""
        # 已持久锁定的目标严格只检索锁定类型，绝不跨类型重探
        if target.type_locked and target.course_type in CONCRETE_COURSE_TYPES:
            pcat = int(target.public_category or 0) if target.course_type == "public" else 0
            return [(target.course_type, pcat)], False

        ct = target.course_type if target.course_type in COURSE_TYPE_LABELS else "auto"
        if ct == "auto":
            base: list[tuple[str, int]] = [(t, 0) for t in CONCRETE_COURSE_TYPES]
            if str(target.department or "").strip() and not target.effective_keyword():
                base = [s for s in base if s[0] != "public"]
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
            defer_until = self._empty_fallback_until.get(target.id, 0)

        plan = [s for s in base if s[0] not in unavail]
        if not plan:
            plan = list(base)
        if pinned is not None and pinned in plan:
            # 命中/识别后严格锁定此类型，不再连续空结果回退重扫
            return [pinned], False
        if pinned is None and len(plan) > 1 and cycle_no <= defer_until:
            if ct == "auto":
                return [plan[(cycle_no - 1) % len(plan)]], False
            return [plan[0]], False
        return plan, (len(plan) > 1 and pinned is None)

    def _pin_resolved_slot(
        self,
        target: GrabTarget,
        slot: tuple[str, int],
        *,
        from_match: bool,
        detected_pcat: int = 0,
    ):
        slot_ct, slot_pcat = slot
        final_pcat = (
            int(detected_pcat)
            if (slot_ct == "public" and int(detected_pcat or 0) > 0)
            else (int(slot_pcat or 0) if slot_ct == "public" else 0)
        )
        final_slot = (slot_ct, final_pcat)
        orig_pcat = int(target.public_category or 0) if target.course_type == "public" else 0
        orig_slot = (target.course_type, orig_pcat)
        prev_locked = bool(target.type_locked)
        need_log = False
        need_persist = False
        with self._lock:
            prev_slot = self._resolved_slots.get(target.id)
            self._resolved_slots[target.id] = final_slot
            self._resolved_empty_streaks[target.id] = 0
            cur = self._target_states.get(target.id) or {"status": "pending", "detail": "", "matched_count": 0}
            cur["resolved_type"] = slot_ct
            cur["type_locked"] = True
            self._target_states[target.id] = cur
            if prev_slot != final_slot and (target.course_type == "auto" or final_slot != orig_slot or not prev_locked):
                need_log = True
            if (not prev_locked) or orig_slot != final_slot:
                need_persist = True

        target.course_type = slot_ct
        target.public_category = final_pcat
        if slot_ct == "public":
            target.department = ""
        target.type_locked = True

        if need_log:
            dst_lbl = COURSE_TYPE_LABELS.get(slot_ct, slot_ct)
            if slot_ct == "public" and final_pcat == 0 and orig_slot[0] == "public" and orig_pcat != 0:
                dst_lbl = f"{dst_lbl}（全部素质类别）"
            reason = "命中目标" if from_match else "检测到目标课程"
            self._log("INFO", f"[自动识别] 「{target.display_course()}」在「{dst_lbl}」中{reason}，已锁定此选课类型并保存")

        if need_persist and callable(self._on_target_locked):
            try:
                self._on_target_locked(target.id, slot_ct, final_pcat)
            except Exception:
                pass
            self._emit_changed()

    def unlock_target(self, target_id: str):
        tid = str(target_id or "").strip()
        if not tid:
            return
        with self._lock:
            self._resolved_slots.pop(tid, None)
            self._resolved_empty_streaks.pop(tid, None)
            self._empty_fallback_until.pop(tid, None)
            self._logged_empty_targets.discard(tid)
            cur = self._target_states.get(tid)
            if cur is not None:
                cur.pop("resolved_type", None)
                cur["type_locked"] = False
        self._emit_changed()

    def _prepare_cycle_batch_cache(
        self,
        pending_targets: list[GrabTarget],
        settings: GrabberSettings,
        cycle_no: int,
    ) -> dict[tuple[Any, ...], tuple[list[CourseCandidate], int]]:
        """为本轮待扫目标预取批量缓存（public 空词全拉；inplan/knj/faw 同 3 字母前缀合并查询）。"""
        cache: dict[tuple[Any, ...], tuple[list[CourseCandidate], int]] = {}
        if len(pending_targets) < 2:
            return cache

        with self._lock:
            ignore_full = bool(self._round_lottery_mode)
            unavail = set(self._unavailable_types)
            non_batchable = set(self._non_batchable_prefixes)

        pub_groups: dict[tuple[bool, bool, bool], list[GrabTarget]] = {}
        prefix_groups: dict[tuple[str, str, bool, bool, bool], list[GrabTarget]] = {}

        for t in pending_targets:
            # 仅合并单一教师筛选或无开课单位筛选以外的目标（skls / kkdw 参数会改变服务端返回集）
            has_dept = (t.course_type != "public") and bool(str(t.department or "").strip())
            if len([x for x in (t.teachers or ()) if str(x).strip()]) == 1 or has_dept:
                continue
            plan, _is_full = self._build_probe_plan(t, settings, cycle_no)
            if not plan:
                continue
            first_ct, _first_pcat = plan[0]
            if first_ct in unavail:
                continue
            eff_full = False if ignore_full else bool(t.filter_full)
            flags = (eff_full, bool(t.filter_conflict), bool(t.filter_restricted))
            if first_ct == "public":
                pub_groups.setdefault(flags, []).append(t)
            elif first_ct in ("inplan", "knj", "faw"):
                pref = _extract_batch_prefix(t)
                if pref and (first_ct, pref) not in non_batchable:
                    prefix_groups.setdefault((first_ct, pref, *flags), []).append(t)

        # 1. 公选课空词全量合并（<= 400 条才启用缓存）
        for (eff_full, f_conf, f_rest), grp in pub_groups.items():
            if len(grp) < 2 or self._stop_event.is_set():
                continue
            probe_t = GrabTarget(
                course_type="public",
                public_category=0,
                keyword="",
                filter_full=eff_full,
                filter_conflict=f_conf,
                filter_restricted=f_rest,
            )
            try:
                rows, total = self.client.search_courses(
                    probe_t,
                    self._stop_event,
                    start=0,
                    page_size=200,
                    course_type_override="public",
                    public_category_override=0,
                    ignore_filter_full=ignore_full,
                )
            except XsxkRoundNotOpenError:
                with self._lock:
                    self._unavailable_types.add("public")
                continue
            merged = list(rows)
            if total > len(merged) and total <= 400 and not self._stop_event.is_set():
                rows2, total2 = self.client.search_courses(
                    probe_t,
                    self._stop_event,
                    start=len(merged),
                    page_size=200,
                    course_type_override="public",
                    public_category_override=0,
                    ignore_filter_full=ignore_full,
                )
                merged.extend(rows2)
                total = max(total, total2)
            if total <= len(merged):
                cache[("public", "", eff_full, f_conf, f_rest)] = (merged, total)

        # 2. inplan / knj / faw 同前缀批量合并（total > len(rows) 即截断时回退单查，绝不漏课）
        for (ct, pref, eff_full, f_conf, f_rest), grp in prefix_groups.items():
            if len(grp) < 2 or self._stop_event.is_set():
                continue
            probe_t = GrabTarget(
                course_type=ct,
                keyword=pref,
                filter_full=eff_full,
                filter_conflict=f_conf,
                filter_restricted=f_rest,
            )
            try:
                rows, total = self.client.search_courses(
                    probe_t,
                    self._stop_event,
                    start=0,
                    page_size=100,
                    course_type_override=ct,
                    public_category_override=0,
                    ignore_filter_full=ignore_full,
                )
            except XsxkRoundNotOpenError:
                with self._lock:
                    self._unavailable_types.add(ct)
                continue
            if total > len(rows):
                with self._lock:
                    self._non_batchable_prefixes.add((ct, pref))
                self._log(
                    "INFO",
                    f"[批量合并] {COURSE_TYPE_SHORT_LABELS.get(ct, ct)} 前缀「{pref}」命中 {total} 条超出单页上限，已自动回退单目标查询",
                )
                continue
            cache[(ct, pref, eff_full, f_conf, f_rest)] = (list(rows), total)

        return cache

    def _scan_target_candidates(
        self,
        target: GrabTarget,
        settings: GrabberSettings,
        cycle_no: int,
        *,
        batch_cache: Optional[dict[tuple[Any, ...], tuple[list[CourseCandidate], int]]] = None,
    ) -> tuple[list[CourseCandidate], int, list[str], Optional[tuple[str, int]], dict[str, Any]]:
        """按探测计划依次分页检索选课类型，自动兜底跨类型、复用批量缓存、缓存命中槽位并对全空目标降频。"""
        plan, is_full_plan = self._build_probe_plan(target, settings, cycle_no)
        with self._lock:
            pinned = self._resolved_slots.get(target.id)
            ignore_full = bool(self._round_lottery_mode)

        probed_types: list[str] = []
        not_open_errors: list[tuple[str, XsxkRoundNotOpenError]] = []
        any_success = False
        total_raw_cands = 0
        matched_cands: list[CourseCandidate] = []
        matched_slot: Optional[tuple[str, int]] = None
        matched_detected_pcat = 0
        identity_slots: list[tuple[str, int]] = []
        identity_pcats: dict[tuple[str, int], int] = {}
        blocked_hit_count = 0
        already_selected_cand: Optional[CourseCandidate] = None
        page_size = 100
        max_pages = 3
        can_use_batch = (
            bool(batch_cache)
            and len([x for x in (target.teachers or ()) if str(x).strip()]) != 1
            and not ((target.course_type != "public") and bool(str(target.department or "").strip()))
        )
        eff_full = False if ignore_full else bool(target.filter_full)
        target_pref = _extract_batch_prefix(target)

        for slot_ct, slot_pcat in plan:
            if self._stop_event.is_set():
                break
            if slot_ct not in probed_types:
                probed_types.append(slot_ct)

            slot_matched: list[CourseCandidate] = []
            slot_has_identity = False
            slot_identity_pcat = 0
            slot_ok = False
            offset = 0

            cached_entry = None
            if can_use_batch and batch_cache is not None:
                if slot_ct == "public":
                    cached_entry = batch_cache.get(("public", "", eff_full, bool(target.filter_conflict), bool(target.filter_restricted)))
                elif slot_ct in ("inplan", "knj", "faw") and target_pref:
                    cached_entry = batch_cache.get((slot_ct, target_pref, eff_full, bool(target.filter_conflict), bool(target.filter_restricted)))

            if cached_entry is not None:
                raw_batch, _batch_tot = cached_entry
                slot_ok = True
                any_success = True
                if slot_ct == "public" and int(slot_pcat or 0) > 0:
                    has_cat_meta = any(int(getattr(c, "public_category", 0) or 0) > 0 for c in raw_batch)
                    if has_cat_meta:
                        filtered_batch = [c for c in raw_batch if int(getattr(c, "public_category", 0) or 0) == int(slot_pcat)]
                    else:
                        filtered_batch = list(raw_batch)
                else:
                    filtered_batch = list(raw_batch)
                filtered_batch = [c for c in filtered_batch if _target_matches_batch_keyword(target, c)]
                total_raw_cands += len(filtered_batch)
                for cand in filtered_batch:
                    if (
                        str(getattr(cand, "xkzt", "") or "").strip() == "9"
                        and self._cand_matches_target_selected(target, cand)
                    ):
                        already_selected_cand = cand
                        break
                    ok_m, _reason = match_course(
                        target,
                        cand,
                        ignore_filter_full=ignore_full,
                        ignore_public_category=(slot_pcat == 0),
                    )
                    if ok_m:
                        if not settings.dry_run and (target.id, cand.lesson_id) in self._blocked_pairs:
                            blocked_hit_count += 1
                            continue
                        slot_matched.append(cand)
                    elif self._cand_matches_target_identity(target, cand):
                        slot_has_identity = True
                        if not slot_identity_pcat and int(getattr(cand, "public_category", 0) or 0) > 0:
                            slot_identity_pcat = int(cand.public_category)
            else:
                for _page_idx in range(max_pages):
                    if self._stop_event.is_set():
                        break
                    try:
                        page_cands, total = self.client.search_courses(
                            target,
                            self._stop_event,
                            start=offset,
                            page_size=page_size,
                            course_type_override=slot_ct,
                            public_category_override=slot_pcat,
                            ignore_filter_full=ignore_full,
                        )
                    except XsxkRoundNotOpenError as exc:
                        if not slot_ok:
                            not_open_errors.append((slot_ct, exc))
                        break

                    slot_ok = True
                    any_success = True
                    total_raw_cands += len(page_cands)

                    for cand in page_cands:
                        if (
                            str(getattr(cand, "xkzt", "") or "").strip() == "9"
                            and self._cand_matches_target_selected(target, cand)
                        ):
                            already_selected_cand = cand
                            break
                        ok_m, _reason = match_course(
                            target,
                            cand,
                            ignore_filter_full=ignore_full,
                            ignore_public_category=(slot_pcat == 0),
                        )
                        if ok_m:
                            if not settings.dry_run and (target.id, cand.lesson_id) in self._blocked_pairs:
                                blocked_hit_count += 1
                                continue
                            slot_matched.append(cand)
                        elif self._cand_matches_target_identity(target, cand):
                            slot_has_identity = True
                            if not slot_identity_pcat and int(getattr(cand, "public_category", 0) or 0) > 0:
                                slot_identity_pcat = int(cand.public_category)

                    if already_selected_cand is not None or slot_matched:
                        break
                    if not page_cands or offset + len(page_cands) >= total:
                        break
                    offset += len(page_cands)

            if already_selected_cand is not None:
                matched_slot = (slot_ct, slot_pcat)
                matched_detected_pcat = int(getattr(already_selected_cand, "public_category", 0) or 0)
                break
            if slot_matched:
                matched_cands = slot_matched
                matched_slot = (slot_ct, slot_pcat)
                matched_detected_pcat = next(
                    (int(getattr(c, "public_category", 0) or 0) for c in slot_matched if int(getattr(c, "public_category", 0) or 0) > 0),
                    0,
                )
                break
            if slot_has_identity and (slot_ct, slot_pcat) not in identity_slots:
                identity_slots.append((slot_ct, slot_pcat))
                identity_pcats[(slot_ct, slot_pcat)] = slot_identity_pcat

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

        if total_raw_cands > 0:
            with self._lock:
                self._empty_fallback_until.pop(target.id, None)
        elif (
            is_full_plan
            and any_success
            and not not_open_errors
            and matched_slot is None
            and not identity_slots
            and already_selected_cand is None
        ):
            need_empty_log = False
            with self._lock:
                self._empty_fallback_until[target.id] = cycle_no + 4
                if target.id not in self._logged_empty_targets:
                    self._logged_empty_targets.add(target.id)
                    need_empty_log = True
            if need_empty_log:
                self._log(
                    "INFO",
                    f"目标「{target.display_course()}」在全部已开放选课类型中均未查到（0 条），后续将降低跨类型全扫频率以免拖慢其他目标",
                )

        if matched_slot is not None:
            self._pin_resolved_slot(target, matched_slot, from_match=True, detected_pcat=matched_detected_pcat)
        elif len(identity_slots) == 1 and (len(plan) > 1 or plan == [identity_slots[0]]):
            only_slot = identity_slots[0]
            self._pin_resolved_slot(target, only_slot, from_match=False, detected_pcat=identity_pcats.get(only_slot, 0))
        elif pinned is not None:
            with self._lock:
                if len(plan) == 1 and plan[0] == pinned:
                    self._resolved_empty_streaks[target.id] = self._resolved_empty_streaks.get(target.id, 0) + 1
                else:
                    self._resolved_empty_streaks[target.id] = 0

        scan_meta: dict[str, Any] = {
            "blocked_hit_count": blocked_hit_count,
            "already_selected_cand": already_selected_cand,
        }
        return matched_cands, total_raw_cands, probed_types, matched_slot, scan_meta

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
            self._selected_codes.clear()
            self._blocked_pairs.clear()
            self._blocked_reasons.clear()
            self._resolved_slots.clear()
            self._resolved_empty_streaks.clear()
            self._empty_fallback_until.clear()
            self._logged_empty_targets.clear()
            self._unavailable_types.clear()
            self._non_batchable_prefixes.clear()
            self._rl_streak = 0
            self._round_lottery_mode = False
            self._round_lottery_type = ""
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
            adap_fn = getattr(self.client, "get_adaptive_status", None)
            adap = adap_fn() if callable(adap_fn) else {}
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
                "lottery_mode": self._round_lottery_mode,
                "lottery_type": self._round_lottery_type,
                "adaptive_scale": float(adap.get("scale", 1.0)),
                "effective_read_gap": float(adap.get("effective_read_uri_gap", 0.0)),
                "effective_write_gap": float(adap.get("effective_write_gap", 0.0)),
                "rl_streak": int(self._rl_streak),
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

        _empty_kw_labels = {
            "auto": "自动识别",
            "inplan": "计划选课",
            "knj": "专业跨年级选课",
            "faw": "方案外/跨专业选课",
        }
        for t in enabled_targets:
            if t.course_type in _empty_kw_labels and not t.has_query_criteria():
                kind_lbl = _empty_kw_labels[t.course_type]
                return False, f"{kind_lbl}目标「{t.display_course()}」必须填写关键词、课程编号、课程名称或开课单位"

        self.client.set_min_interval(settings.min_request_interval_sec)
        if callable(getattr(self.client, "set_rate_limit_mode", None)):
            self.client.set_rate_limit_mode(settings.rate_limit_mode)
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
            self._empty_fallback_until.clear()
            self._logged_empty_targets.clear()
            self._unavailable_types.clear()
            self._non_batchable_prefixes.clear()
            self._rl_streak = 0
            self._round_lottery_mode = False
            self._round_lottery_type = ""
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
        rl_short = {
            "adaptive": "自适应安全限流",
            "all_requests": "全请求限流",
            "enroll_only": "重点限流提交",
        }.get(settings.rate_limit_mode, settings.rate_limit_mode)
        self._log(
            "INFO",
            f"启动任务：{mode_txt}，共 {len(enabled_targets)} 条启用目标，限流策略：{rl_short}（间隔 {settings.min_request_interval_sec:.1f}s）",
        )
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
        max_cd = max(5.0, float(settings.rate_limit_cooldown_sec or 30.0))
        with self._lock:
            self._stats["rate_limit_count"] += 1
            self._rl_streak += 1
            streak = self._rl_streak
        if settings.rate_limit_mode == "adaptive":
            wait_s = min(max_cd, 3.0 * (2 ** (streak - 1)))
        else:
            wait_s = max_cd
        adap_fn = getattr(self.client, "get_adaptive_status", None)
        adap = adap_fn() if callable(adap_fn) else {}
        scale = float(adap.get("scale", 1.0))
        scale_txt = f"自适应限流间隔已上调至 {scale:.2g}×，" if scale > 1.0 else ""
        if settings.rate_limit_mode == "adaptive":
            hint = f"（第 {streak} 次连撞，{scale_txt}{wait_s:.0f}s 后换新会话快速重登）"
        elif settings.rate_limit_mode == "enroll_only":
            hint = f"（当前为「高速检索/重点限流提交」模式，建议切回「自适应安全限流」；{scale_txt}冷却 {wait_s:.0f}s 后重登）"
        else:
            hint = f"（{scale_txt}冷却 {wait_s:.0f}s 后自动重登）"
        self._log("WARN", f"{reason}{hint}")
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
            need_login = True
            need_round = True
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
                        with self._round_init_lock:
                            self.client.login(username, password, self._stop_event)
                        self._last_keepalive_ts = time.monotonic()
                        need_login = False
                        need_round = True
                        self._log("INFO", "教务 SSO 登录成功")
                        self._log_clock_offset_if_needed()

                    # 2. 探测并进入轮次
                    if need_round:
                        self._set_state("waiting_round", "正在检查开放的选课轮次…")
                        with self._round_init_lock:
                            rounds = self.client.fetch_rounds(self._stop_event)
                            now = self.client.now_dt()
                            self._record_rounds(rounds, now)
                            chosen = pick_round(rounds, settings.round_keyword, now=now)
                            if chosen is not None:
                                with self._lock:
                                    self._active_round = chosen
                                    self._resolved_slots.clear()
                                    self._resolved_empty_streaks.clear()
                                    self._empty_fallback_until.clear()
                                    self._logged_empty_targets.clear()
                                    self._unavailable_types.clear()
                                    self._round_lottery_mode = False
                                    self._round_lottery_type = ""
                                self._set_state("entering_round", f"进入轮次：{chosen.name or chosen.xkid}")
                                if any(t.course_type == "auto" for t in targets) or settings.auto_fallback_course_type:
                                    shell_types = tuple(SHELL_ENDPOINTS.keys())
                                else:
                                    shell_types = tuple(
                                        sorted({t.course_type for t in targets if t.course_type in SHELL_ENDPOINTS})
                                        or ("inplan",)
                                    )
                                enter_info = self.client.enter_round(
                                    chosen.xkid,
                                    self._stop_event,
                                    check_shell_types=shell_types,
                                )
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

                        lottery_mode = bool(
                            enter_info.get("lottery_enabled", False)
                            and not enter_info.get("has_sfym", True)
                        )
                        lottery_type = str(enter_info.get("lottery_type") or "")
                        with self._lock:
                            self._round_lottery_mode = lottery_mode
                            self._round_lottery_type = lottery_type
                        self._log("INFO", f"已进入选课轮次：{chosen.term} {chosen.name}（{chosen.xkid[:8]}…）")
                        if lottery_mode:
                            self._log("INFO", "检测到当前轮次为抽签选课模式（无过滤已满开关），已自动忽略「过滤已满」以便报名满员教学班")
                        if enter_info.get("captcha_required"):
                            msg = "检测到选课页面已开启验证码，已自动暂停，请前往教务网页端处理"
                            self._log("ERROR", msg)
                            self._set_state("captcha_paused", msg)
                            if settings.notify_on_success:
                                self._notify("教务抢课已暂停（需验证码）", msg)
                            return

                        if settings.auto_skip_already_selected:
                            try:
                                fetched_codes = self.client.fetch_selected_course_codes(chosen.term, self._stop_event)
                                with self._lock:
                                    self._selected_codes = {str(c).upper() for c in (fetched_codes or ()) if c}
                                if fetched_codes:
                                    self._log("INFO", f"已拉取当前已选课程 {len(fetched_codes)} 门用于防重")
                            except XsxkRateLimitError:
                                raise
                            except XsxkSessionExpiredError:
                                raise
                            except Exception:
                                with self._lock:
                                    self._selected_codes.clear()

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

                    # 4. 单轮遍历目标（预筛选待扫目标 -> 批量合并预取 -> 跨类型交错扫描）
                    with self._lock:
                        self._stats["cycle_count"] += 1
                        cycle_no = self._stats["cycle_count"]

                    active_targets: list[GrabTarget] = []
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

                        # 已选防重检查（与手动选/退课共享实时集合）
                        t_code = target.course_code.strip().upper()
                        with self._lock:
                            is_already = bool(settings.auto_skip_already_selected and t_code and t_code in self._selected_codes)
                        if is_already:
                            self._set_target_state(target.id, "skipped_already", "课程已在当前已选列表中")
                            if gtag:
                                self._enrolled_groups.add(gtag)
                            self._log("INFO", f"跳过已选课程：{target.display_course()}")
                            continue

                        active_targets.append(target)

                    batch_cache = self._prepare_cycle_batch_cache(active_targets, settings, cycle_no)
                    def _first_type(t_obj: GrabTarget) -> str:
                        pl, _isf = self._build_probe_plan(t_obj, settings, cycle_no)
                        return pl[0][0] if pl else str(t_obj.course_type or "auto")
                    ordered_targets = _interleave_targets_by_type(active_targets, _first_type)

                    pending_count = 0
                    for target in ordered_targets:
                        if self._stop_event.is_set():
                            break
                        # 交错/循环内再次确认互斥组与已选状态（防止本轮前序目标刚抢到）
                        gtag = target.group_tag.strip()
                        if gtag and gtag in self._enrolled_groups:
                            self._set_target_state(target.id, "skipped_group", f"同组「{gtag}」已抢到")
                            self._log("INFO", f"跳过目标「{target.display_course()}」：互斥组「{gtag}」已有课程成功")
                            continue
                        t_code = target.course_code.strip().upper()
                        with self._lock:
                            is_already = bool(settings.auto_skip_already_selected and t_code and t_code in self._selected_codes)
                        if is_already:
                            self._set_target_state(target.id, "skipped_already", "课程已在当前已选列表中")
                            if gtag:
                                self._enrolled_groups.add(gtag)
                            self._log("INFO", f"跳过已选课程：{target.display_course()}")
                            continue

                        pending_count += 1
                        matched_cands, total_raw_cands, probed_types, _matched_slot, scan_meta = self._scan_target_candidates(
                            target,
                            settings,
                            cycle_no,
                            batch_cache=batch_cache,
                        )

                        already_cand = scan_meta.get("already_selected_cand")
                        if settings.auto_skip_already_selected and already_cand is not None:
                            self._set_target_state(target.id, "skipped_already", "课程在当前选课列表中已标记为选中")
                            if already_cand.code:
                                with self._lock:
                                    self._selected_codes.add(already_cand.code.upper())
                            if gtag:
                                self._enrolled_groups.add(gtag)
                            self._log("INFO", f"跳过已选课程：{target.display_course()}（列表状态 xkzt=9）")
                            pending_count -= 1
                            continue

                        with self._lock:
                            cur = self._target_states.get(target.id) or {}
                            cur["matched_count"] = len(matched_cands)
                            self._target_states[target.id] = cur

                        if not matched_cands:
                            if scan_meta.get("blocked_hit_count", 0) > 0:
                                with self._lock:
                                    keep_reason = self._blocked_reasons.get(target.id) or "所有匹配候选均已跳过（限选或冲突）"
                                self._set_target_state(target.id, "failed", keep_reason)
                                continue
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
                                    cfbs=cand.cfbs,
                                )
                            except XsxkConflictPendingError as exc:
                                last_fail_msg = f"冲突待人工确认：{exc}"
                                self._blocked_pairs.add(pair)
                                with self._lock:
                                    self._blocked_reasons[target.id] = last_fail_msg
                                self._record_matched(target, cand, "冲突待确认")
                                self._log("WARN", f"「{cand.name}」({cand.teacher}) {last_fail_msg}")
                                if settings.notify_on_success:
                                    self._notify("选课存在冲突待确认", f"「{cand.name}」{last_fail_msg}")
                                continue

                            if ok_e:
                                enrolled_this_target = True
                                with self._lock:
                                    self._stats["enrolled_count"] += 1
                                    self._blocked_reasons.pop(target.id, None)
                                    if cand.code:
                                        self._selected_codes.add(cand.code.upper())
                                if gtag:
                                    self._enrolled_groups.add(gtag)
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
                            fail_kind = _classify_enroll_failure(msg_e)
                            if fail_kind == "already_selected":
                                self._set_target_state(target.id, "skipped_already", msg_e)
                                if cand.code:
                                    with self._lock:
                                        self._selected_codes.add(cand.code.upper())
                                if gtag:
                                    self._enrolled_groups.add(gtag)
                                enrolled_this_target = True
                                break
                            if fail_kind in ("conflict", "permanent"):
                                self._blocked_pairs.add(pair)
                                with self._lock:
                                    self._blocked_reasons[target.id] = msg_e
                                continue
                            if fail_kind == "limit":
                                break

                        if not enrolled_this_target:
                            if matched_cands and all(
                                (target.id, c.lesson_id) in self._blocked_pairs
                                for c in matched_cands
                            ) and not target.type_locked:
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

                    # 完整跑完一轮且无熔断：清零阶梯连撞计数
                    with self._lock:
                        self._rl_streak = 0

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

    def ensure_manual_round(
        self,
        username: str,
        password: str,
        round_keyword: str = "",
        *,
        force_refresh: bool = False,
        check_shell_types: Optional[tuple[str, ...]] = None,
    ) -> dict[str, Any]:
        """复用或建立当前开放轮次会话（供手动选课页与自动抢课并行协同使用）。"""
        with self._round_init_lock:
            is_active_fn = getattr(self.client, "is_round_active", None)
            already_active = bool(is_active_fn(username)) if callable(is_active_fn) else False
            if not force_refresh and already_active:
                with self._lock:
                    rd = self._active_round
                    lm = self._round_lottery_mode
                    lt = self._round_lottery_type
                if rd is not None:
                    return {
                        "ok": True,
                        "round": rd.to_dict(),
                        "lottery_mode": lm,
                        "lottery_type": lt,
                        "reused": True,
                    }
                active_xkid = str(getattr(self.client, "_active_xkid", "") or "")
                flags = dict(getattr(self.client, "_active_round_flags", None) or {})
                lm = bool(flags.get("lottery_enabled", False) and not flags.get("has_sfym", True))
                lt = str(flags.get("lottery_type") or "")
                return {
                    "ok": True,
                    "round": {"xkid": active_xkid, "name": "", "term": "", "time_range": ""},
                    "lottery_mode": lm,
                    "lottery_type": lt,
                    "reused": True,
                }

            ev = threading.Event()
            self.client.login(username, password, ev, priority=True)
            self._log_clock_offset_if_needed()
            rounds = self.client.fetch_rounds(ev, priority=True)
            now = self.client.now_dt()
            self._record_rounds(rounds, now)
            chosen = pick_round(rounds, round_keyword, now=now)
            if chosen is None:
                upcoming = pick_upcoming_round(rounds, round_keyword, now=now)
                if upcoming is not None and upcoming.start_dt() is not None:
                    return {
                        "ok": False,
                        "message": (
                            f"当前未开放正式选课轮次（下一轮「{upcoming.name or upcoming.term}」"
                            f"开放时间：{format_datetime_str(upcoming.start_dt())}）"
                        ),
                        "rounds": [self._round_to_dict(r, now) for r in rounds],
                    }
                return {
                    "ok": False,
                    "message": "当前暂无可进入的正式选课轮次",
                    "rounds": [self._round_to_dict(r, now) for r in rounds],
                }
            shells = check_shell_types if check_shell_types is not None else tuple(SHELL_ENDPOINTS.keys())
            enter_info = self.client.enter_round(chosen.xkid, ev, check_shell_types=shells, priority=True)
            lottery_mode = bool(enter_info.get("lottery_enabled", False) and not enter_info.get("has_sfym", True))
            lottery_type = str(enter_info.get("lottery_type") or "")
            with self._lock:
                self._active_round = chosen
                self._round_lottery_mode = lottery_mode
                self._round_lottery_type = lottery_type
            return {
                "ok": True,
                "round": chosen.to_dict(),
                "lottery_mode": lottery_mode,
                "lottery_type": lottery_type,
                "captcha_required": bool(enter_info.get("captcha_required", False)),
                "reused": False,
            }

    @staticmethod
    def _serialize_shell_filter_options(shell_opts: dict[str, Any]) -> dict[str, Any]:
        return {
            "kkdw_options": [
                {"value": str(v), "label": str(l)}
                for v, l in (shell_opts.get("kkdw_options") or ())
            ],
            "kkdw_options_by_type": {
                str(k): [{"value": str(v), "label": str(l)} for v, l in (vl or ())]
                for k, vl in (shell_opts.get("kkdw_options_by_type") or {}).items()
            },
            "public_cat_options": [
                {"value": str(v), "label": str(l)}
                for v, l in (shell_opts.get("public_cat_options") or ())
            ],
        }

    def manual_load_workspace(
        self,
        username: str,
        password: str,
        round_keyword: str = "",
        *,
        force_refresh_round: bool = False,
    ) -> dict[str, Any]:
        """加载手动选课工作台数据：轮次状态、当轮已选课程明细、学分限额与壳页筛选项。"""
        for attempt in range(2):
            try:
                ensured = self.ensure_manual_round(
                    username,
                    password,
                    round_keyword,
                    force_refresh=force_refresh_round or (attempt > 0),
                )
                if not ensured.get("ok"):
                    return ensured
                ev = threading.Event()
                selected_recs = self.client.fetch_selected_courses_detail(ev, priority=True)
                credit_limits = self.client.fetch_credit_limits(ev, priority=True)
                ensure_opts_fn = getattr(self.client, "ensure_shell_filter_options", None)
                shell_opts = ensure_opts_fn(tuple(SHELL_ENDPOINTS.keys()), ev, priority=True) if callable(ensure_opts_fn) else {}
                with self._lock:
                    self._selected_codes = {
                        str(r.code or "").strip().upper()
                        for r in selected_recs
                        if str(r.code or "").strip()
                    }
                return {
                    "ok": True,
                    "round": ensured.get("round"),
                    "lottery_mode": bool(ensured.get("lottery_mode", False)),
                    "lottery_type": str(ensured.get("lottery_type") or ""),
                    "captcha_required": bool(ensured.get("captcha_required", False)),
                    "selected_courses": [r.to_dict() for r in selected_recs],
                    "credit_limits": credit_limits,
                    **self._serialize_shell_filter_options(shell_opts),
                    "message": f"已同步 {len(selected_recs)} 门当轮已选课程",
                }
            except (XsxkSessionExpiredError, XsxkRoundNotOpenError):
                if attempt == 0:
                    continue
                return {"ok": False, "message": "教务会话已过期或选课轮次未开放，请稍后重试"}
            except Exception as exc:
                self._log("ERROR", f"[手动选课] 加载工作台失败：{exc}")
                return {"ok": False, "message": f"加载失败：{exc}"}
        return {"ok": False, "message": "加载失败"}

    def manual_search_courses(
        self,
        username: str,
        password: str,
        *,
        course_type: str = "inplan",
        public_category: int = 0,
        department: str = "",
        keyword: str = "",
        teacher: str = "",
        filter_full: bool = False,
        filter_conflict: bool = False,
        filter_restricted: bool = False,
        start: int = 0,
        page_size: int = 50,
        round_keyword: str = "",
    ) -> dict[str, Any]:
        """手动检索课程（支持 4 大单类型分页及 course_type='all' 跨类型全查，复用会话与限流器）。"""
        ctype = str(course_type or "inplan").strip().lower()
        if ctype not in (*CONCRETE_COURSE_TYPES, "all"):
            return {"ok": False, "message": f"不支持的选课类型：{ctype}", "candidates": [], "total": 0}

        kw = str(keyword or "").strip()
        skls = str(teacher or "").strip()
        dept = "" if ctype == "public" else str(department or "").strip()
        t_obj = GrabTarget(
            course_type="public" if ctype == "public" else ("inplan" if ctype == "all" else ctype),
            public_category=int(public_category or 0),
            department=dept,
            keyword=kw,
            teachers=[skls] if skls else [],
            filter_full=bool(filter_full),
            filter_conflict=bool(filter_conflict),
            filter_restricted=bool(filter_restricted),
        )

        for attempt in range(2):
            try:
                ensured = self.ensure_manual_round(
                    username,
                    password,
                    round_keyword,
                    force_refresh=(attempt > 0),
                )
                if not ensured.get("ok"):
                    return {**ensured, "candidates": [], "total": 0}
                lottery_mode = bool(ensured.get("lottery_mode", False))
                ev = threading.Event()
                get_opts_fn = getattr(self.client, "get_shell_filter_options", None)
                ensure_opts_fn = getattr(self.client, "ensure_shell_filter_options", None)
                if dept and callable(ensure_opts_fn):
                    want_shells = tuple(t for t in CONCRETE_COURSE_TYPES if t != "public") if ctype == "all" else (ctype,)
                    ensure_opts_fn(want_shells, ev, priority=True)

                if ctype == "all":
                    with self._lock:
                        unavail = set(self._unavailable_types)
                    types_to_query = [t for t in CONCRETE_COURSE_TYPES if t not in unavail] or list(CONCRETE_COURSE_TYPES)
                    if dept:
                        non_pub = [t for t in types_to_query if t != "public"]
                        if non_pub:
                            types_to_query = non_pub
                    merged: list[dict[str, Any]] = []
                    seen: set[tuple[str, str]] = set()
                    not_open_cnt = 0
                    any_ok = False
                    for ct in types_to_query:
                        try:
                            cands, _tot = self.client.search_courses(
                                t_obj,
                                ev,
                                start=0,
                                page_size=100,
                                course_type_override=ct,
                                public_category_override=0,
                                ignore_filter_full=lottery_mode,
                                priority=True,
                            )
                            any_ok = True
                            for c in cands:
                                key = (c.course_type, c.lesson_id)
                                if key not in seen:
                                    seen.add(key)
                                    merged.append(c.to_dict())
                        except XsxkRoundNotOpenError:
                            not_open_cnt += 1
                            continue
                    if not any_ok and not_open_cnt > 0:
                        if attempt == 0:
                            continue
                        return {"ok": False, "message": "当前轮次暂未开放课程检索", "candidates": [], "total": 0}
                    shell_opts = get_opts_fn() if callable(get_opts_fn) else {}
                    return {
                        "ok": True,
                        "candidates": merged,
                        "total": len(merged),
                        "start": 0,
                        "page_size": len(merged),
                        "paged": False,
                        "course_type": "all",
                        "lottery_mode": lottery_mode,
                        **self._serialize_shell_filter_options(shell_opts),
                    }

                cands, total = self.client.search_courses(
                    t_obj,
                    ev,
                    start=max(0, int(start)),
                    page_size=max(1, int(page_size)),
                    course_type_override=ctype,
                    public_category_override=int(public_category or 0),
                    ignore_filter_full=lottery_mode,
                    priority=True,
                )
                shell_opts = get_opts_fn() if callable(get_opts_fn) else {}
                return {
                    "ok": True,
                    "candidates": [c.to_dict() for c in cands],
                    "total": int(total),
                    "start": max(0, int(start)),
                    "page_size": max(1, int(page_size)),
                    "paged": True,
                    "course_type": ctype,
                    "lottery_mode": lottery_mode,
                    **self._serialize_shell_filter_options(shell_opts),
                }
            except (XsxkSessionExpiredError, XsxkRoundNotOpenError):
                if attempt == 0:
                    continue
                return {"ok": False, "message": "教务会话已过期或轮次未开放", "candidates": [], "total": 0}
            except Exception as exc:
                self._log("ERROR", f"[手动选课] 检索课程失败：{exc}")
                return {"ok": False, "message": f"检索失败：{exc}", "candidates": [], "total": 0}
        return {"ok": False, "message": "检索失败", "candidates": [], "total": 0}

    def test_connection_and_rounds(self, username: str, password: str) -> dict[str, Any]:
        """只读检测 SSO 登录与当前开放轮次列表（不调用任何提交接口）。"""
        if self.is_running():
            snap = self.get_snapshot()
            return {
                "ok": True,
                "message": "任务正在运行中，已返回当前缓存轮次",
                "rounds": [snap["active_round"]] if snap["active_round"] else list(snap.get("last_rounds") or ()),
            }
        with self._round_init_lock:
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
        """手动单次提交选课（共享会话与全局限流器，可与自动抢课并行协同运行）。"""
        ctype = str(candidate.get("course_type") or "inplan").strip().lower()
        lid = str(candidate.get("lesson_id") or "").strip()
        eid = str(candidate.get("enroll_id") or "").strip()
        code = str(candidate.get("code") or "").strip().upper()
        if not lid or not eid:
            return False, "该候选缺少必要的教学班 ID 或课程 ID"

        for attempt in range(2):
            ev = threading.Event()
            try:
                ensured = self.ensure_manual_round(
                    username,
                    password,
                    round_keyword,
                    force_refresh=(attempt > 0),
                    check_shell_types=(ctype,) if ctype in SHELL_ENDPOINTS else None,
                )
                if not ensured.get("ok"):
                    return False, str(ensured.get("message") or "当前未开放正式选课轮次")
                ok, msg = self.client.enroll_course(
                    ctype,
                    lid,
                    eid,
                    ev,
                    cfbs=str(candidate.get("cfbs") or ""),
                    priority=True,
                )
                if ok:
                    with self._lock:
                        if code:
                            self._selected_codes.add(code)
                        self._stats["enrolled_count"] += 1
                    tid = str(candidate.get("target_id") or "").strip()
                    if tid and ctype in CONCRETE_COURSE_TYPES and callable(self._on_target_locked):
                        pcat = int(candidate.get("public_category") or 0) if ctype == "public" else 0
                        try:
                            self._on_target_locked(tid, ctype, pcat)
                        except Exception:
                            pass
                level = "SUCCESS" if ok else "WARN"
                self._log(level, f"[手动选课] {candidate.get('name', '')} ({candidate.get('teacher', '')}) → {msg}")
                self._emit_changed()
                return ok, msg
            except (XsxkSessionExpiredError, XsxkRoundNotOpenError):
                if attempt == 0:
                    continue
                self._log("ERROR", "[手动选课] 失败：会话已过期或轮次未开放")
                return False, "会话已过期或轮次未开放"
            except Exception as exc:
                self._log("ERROR", f"[手动选课] 失败：{exc}")
                return False, str(exc)
        return False, "提交失败"

    def manual_drop_once(
        self,
        username: str,
        password: str,
        lesson_id: str,
        record_id: str = "",
        *,
        course_code: str = "",
        course_name: str = "",
        round_keyword: str = "",
    ) -> tuple[bool, str]:
        """手动退选当轮已选课程（共享会话与全局限流器，成功后同步移除防重集合）。"""
        lid = str(lesson_id or "").strip()
        rid = str(record_id or "").strip()
        code = str(course_code or "").strip().upper()
        if not lid:
            return False, "缺少教学班 ID（jx0404id），无法退课"

        for attempt in range(2):
            ev = threading.Event()
            try:
                ensured = self.ensure_manual_round(
                    username,
                    password,
                    round_keyword,
                    force_refresh=(attempt > 0),
                )
                if not ensured.get("ok"):
                    return False, str(ensured.get("message") or "当前未开放正式选课轮次")
                ok, msg = self.client.drop_course(lid, rid, ev, priority=True)
                if ok and code:
                    with self._lock:
                        self._selected_codes.discard(code)
                level = "SUCCESS" if ok else "WARN"
                self._log(level, f"[手动退课] {course_name or code or lid} → {msg}")
                self._emit_changed()
                return ok, msg
            except (XsxkSessionExpiredError, XsxkRoundNotOpenError):
                if attempt == 0:
                    continue
                self._log("ERROR", "[手动退课] 失败：会话已过期或轮次未开放")
                return False, "会话已过期或轮次未开放"
            except Exception as exc:
                self._log("ERROR", f"[手动退课] 失败：{exc}")
                return False, str(exc)
        return False, "退课失败"
