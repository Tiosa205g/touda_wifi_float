"""强智选课上课时间解析、多条件本地匹配与本地课程库字段推导。"""

from __future__ import annotations

import html as html_lib
import re
from typing import Any

from .models import (
    BIG_PERIOD_PRESETS,
    CourseCandidate,
    GrabTarget,
    PUBLIC_CATEGORY_LABELS,
    SelectedCourseRecord,
    WEEKDAY_LABELS,
    split_list_tokens,
)

_WEEKDAY_MAP: dict[str, int] = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "日": 7, "天": 7,
    "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7,
}

_BIG_PERIOD_MAP: dict[str, list[int]] = {
    "一": [1, 2], "1": [1, 2],
    "二": [3, 4, 5], "2": [3, 4, 5],
    "三": [6, 7], "3": [6, 7],
    "四": [8, 9, 10], "4": [8, 9, 10],
    "五": [11, 12, 13], "5": [11, 12, 13],
}

# 匹配 "星期一" / "周二" / "周日" / "星期7"，避免误匹配 "1-16周"、"单周"、"双周"、"周次"
_WEEKDAY_RE = re.compile(r"(?:星期|周)([一二三四五六日天1-7])(?!次)")
_BIG_PERIOD_RE = re.compile(r"第?\s*([一二三四五1-5])\s*大节")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def clean_sksj_html(raw: str) -> str:
    """将强智 sksj 中的 <br/> / HTML 标签 / &nbsp; 清理为规整多行文本。"""
    s = str(raw or "")
    if not s:
        return ""
    s = _BR_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    s = html_lib.unescape(s)
    lines = []
    for line in s.splitlines():
        cleaned = re.sub(r"\s+", " ", line.replace("\xa0", " ")).strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines)


def _expand_section_nums(text: str, *, allow_bare: bool = False) -> list[int]:
    """从单个时段片段解析小节列表（1..13）。"""
    s = str(text or "").replace("～", "-").replace("~", "-").replace("—", "-").replace("至", "-")

    # 1. 优先识别显式大节："第二大节" / "第3大节"
    sections: set[int] = set()
    for m_big in _BIG_PERIOD_RE.finditer(s):
        sections.update(_BIG_PERIOD_MAP.get(m_big.group(1), ()))

    # 2. 剔除周次描述（如 "1-16周"、"3-15,17(单周)"、"第1-16周"）防止把周号当成节次
    s_no_week = re.sub(
        r"第?\s*[\d,\s\-]+(?:[（(][^）)]*周[）)]|单周|双周|周)",
        " ",
        s,
    )
    # 剔除大节文本避免重复计数
    s_no_week = _BIG_PERIOD_RE.sub(" ", s_no_week)

    # 3. 优先方括号内内容（如 "[03-04节]"、"[08-09-10节]"）或明确带 "节"/"小节" 的片段
    candidates: list[str] = []
    for m_brk in re.finditer(r"\[([^\]]+)\]", s_no_week):
        candidates.append(m_brk.group(1))
    if not candidates:
        for m_sec in re.finditer(r"第?\s*(\d{1,2}(?:\s*[-,，、]\s*\d{1,2})*)\s*(?:小?节)", s_no_week):
            candidates.append(m_sec.group(1))
    if not candidates and allow_bare:
        # 已确认位于星期标识之后，允许 "周三 3-4" / "星期二 8-10"
        m_bare = re.search(r"(\d{1,2}(?:\s*[-,，、]\s*\d{1,2})+)", s_no_week)
        if m_bare:
            candidates.append(m_bare.group(1))

    for part in candidates:
        clean_part = part.replace("小", "").replace("节", "").replace("第", "")
        # 逐段按逗号/顿号拆分
        for seg in re.split(r"[,，、]+", clean_part):
            seg = seg.strip()
            if not seg:
                continue
            nums = [int(n) for n in re.findall(r"\d{1,2}", seg) if 1 <= int(n) <= 13]
            if not nums:
                continue
            if "-" in seg and len(nums) == 2:
                a, b = nums[0], nums[1]
                if a > b:
                    a, b = b, a
                sections.update(range(a, b + 1))
            elif "-" in seg and len(nums) > 2:
                # 例如 "08-09-10" -> 8,9,10；若是 "01-03-05" 按显式集合处理
                sections.update(nums)
            else:
                sections.update(nums)

    return sorted(sections)


def _split_weekday_segments(line: str) -> list[tuple[int, str]]:
    """按星期标记拆分单行中的多个时段（如 '星期一 3-4节 星期三 3-4节'）。"""
    matches = list(_WEEKDAY_RE.finditer(line))
    if not matches:
        return []
    result: list[tuple[int, str]] = []
    for idx, m in enumerate(matches):
        w = _WEEKDAY_MAP.get(m.group(1), 0)
        if not w:
            continue
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
        result.append((w, line[start:end].strip()))
    return result


def parse_sksj_slots(raw: str) -> list[dict[str, Any]]:
    """将强智选课 sksj 字符串解析为 [{'weekday': 1..7, 'sections': [...], 'raw': str}]。"""
    cleaned = clean_sksj_html(raw)
    if not cleaned:
        return []

    slots: list[dict[str, Any]] = []
    for line in cleaned.splitlines():
        for chunk in re.split(r"[;；]+", line):
            seg = chunk.strip()
            if not seg:
                continue
            wd_segs = _split_weekday_segments(seg)
            if wd_segs:
                for wd, tail in wd_segs:
                    secs = _expand_section_nums(tail, allow_bare=True)
                    slots.append({
                        "weekday": wd,
                        "sections": secs,
                        "raw": f"星期{'一二三四五六日'[wd - 1]} {tail}".strip(),
                    })
            else:
                secs = _expand_section_nums(seg, allow_bare=False)
                if secs:
                    slots.append({"weekday": 0, "sections": secs, "raw": seg})
    return slots


def _has_time_constraint(target: GrabTarget) -> bool:
    return bool(target.weekdays or int(target.start_section or 0) > 0 or int(target.end_section or 0) > 0)


def _section_range_bounds(target: GrabTarget) -> tuple[int, int]:
    s = int(target.start_section or 0)
    e = int(target.end_section or 0)
    if s > 0 and e > 0:
        return (min(s, e), max(s, e))
    if s > 0:
        return (s, 13)
    if e > 0:
        return (1, e)
    return (0, 0)


def _match_time_slots(target: GrabTarget, course: CourseCandidate) -> tuple[bool, str]:
    slots = parse_sksj_slots(course.raw_time or course.time_text)
    if not slots:
        return False, "课程无排课时间，无法满足时间筛选"

    want_days = set(int(w) for w in (target.weekdays or ()) if 1 <= int(w) <= 7)
    sec_lo, sec_hi = _section_range_bounds(target)
    has_sec = sec_lo > 0 and sec_hi > 0
    want_secs = set(range(sec_lo, sec_hi + 1)) if has_sec else set()

    if target.time_match_mode == "contained":
        # 课程所有排课时段都必须落在期望的星期与节次范围内
        for slot in slots:
            wd = int(slot.get("weekday") or 0)
            secs = set(int(x) for x in (slot.get("sections") or ()))
            if want_days and wd not in want_days:
                return False, "排课星期超出所选范围（包含模式）"
            if has_sec:
                if not secs:
                    return False, "排课节次不明确，无法满足包含模式"
                if not secs.issubset(want_secs):
                    return False, "排课节次超出所选范围（包含模式）"
        return True, ""

    # overlap 模式：至少有一个时段满足星期与节次重叠
    for slot in slots:
        wd = int(slot.get("weekday") or 0)
        secs = set(int(x) for x in (slot.get("sections") or ()))
        if want_days and wd not in want_days:
            continue
        if has_sec:
            if not secs:
                continue
            if not (secs & want_secs):
                continue
        return True, ""

    return False, "上课时间不在期望范围内"


def match_course(
    target: GrabTarget,
    course: CourseCandidate,
    *,
    ignore_filter_full: bool = False,
    ignore_public_category: bool = False,
) -> tuple[bool, str]:
    """按目标规则校验单个候选教学班，返回 (是否命中, 说明/未命中原因)。"""
    # 0. 本轮列表中已选中教学班（强智 xkzt == '9'）直接跳过
    if str(getattr(course, "xkzt", "") or "").strip() == "9":
        return False, "教学班已在当前轮次选中"

    # 1. 精确教学班号
    want_lid = str(target.lesson_id or "").strip()
    if want_lid and str(course.lesson_id or "").strip() != want_lid:
        return False, f"教学班号不匹配（期望 {want_lid}）"

    # 2. 课程编号（忽略大小写，精确或前缀匹配）
    want_code = str(target.course_code or "").strip().upper()
    if want_code:
        cand_code = str(course.code or "").strip().upper()
        if not (cand_code == want_code or cand_code.startswith(want_code)):
            return False, f"课程编号不匹配（期望 {want_code}）"

    # 3. 课程名称（忽略大小写包含匹配）
    want_name = str(target.course_name or "").strip().lower()
    if want_name:
        cand_name = str(course.name or "").strip().lower()
        if want_name not in cand_name:
            return False, f"课程名称不含「{target.course_name.strip()}」"

    # 4. 期望教师（多选 OR）与排除教师
    cand_teachers = split_list_tokens(course.teacher)
    cand_teacher_blob = " ".join(cand_teachers).lower()
    cand_teacher_lowers = [t.lower() for t in cand_teachers]

    want_teachers = [t.lower() for t in split_list_tokens(target.teachers)]
    if want_teachers:
        hit_teacher = any(
            (wt in cand_teacher_blob) or any(wt in ct for ct in cand_teacher_lowers)
            for wt in want_teachers
        )
        if not hit_teacher:
            return False, f"授课教师不匹配（期望 {'/'.join(target.teachers)}）"

    bad_teachers = [t.lower() for t in split_list_tokens(target.exclude_teachers)]
    if bad_teachers:
        hit_bad = any(
            (bt in cand_teacher_blob) or any(bt in ct for ct in cand_teacher_lowers)
            for bt in bad_teachers
        )
        if hit_bad:
            return False, f"授课教师命中排除列表（{course.teacher}）"

    # 5. 开课单位（支持中文名包含、编码精确及多单位 OR；公选课不支持按开课单位筛选）
    want_dept = (
        ""
        if str(getattr(target, "course_type", "") or "").strip().lower() == "public"
        else str(getattr(target, "department", "") or "").strip()
    )
    if want_dept:
        cand_dept = str(getattr(course, "department", "") or "").strip()
        cand_code = str(getattr(course, "department_code", "") or "").strip()
        if not cand_dept and not cand_code:
            return False, f"课程缺少开课单位信息（期望 {want_dept}）"
        want_tokens = [tok.lower() for tok in split_list_tokens(want_dept)]
        cand_dept_l = cand_dept.lower()
        cand_code_l = cand_code.lower()
        hit_dept = any(
            (wt in cand_dept_l) or (cand_code_l and wt == cand_code_l)
            for wt in want_tokens
        )
        if not hit_dept:
            return False, f"开课单位不匹配（期望 {want_dept}，实际 {cand_dept or cand_code}）"

    # 5b. 公选课通选课类别
    want_pcat = int(getattr(target, "public_category", 0) or 0)
    if target.course_type == "public" and want_pcat > 0 and not ignore_public_category:
        cand_pcat = int(getattr(course, "public_category", 0) or 0)
        cand_pcat_name = str(getattr(course, "public_category_name", "") or "").strip()
        if cand_pcat <= 0 and cand_pcat_name:
            cand_pcat = _map_general_category_to_szjylb(cand_pcat_name)
        if cand_pcat > 0 and cand_pcat != want_pcat:
            want_lbl = PUBLIC_CATEGORY_LABELS.get(want_pcat, str(want_pcat))
            cand_lbl = cand_pcat_name or PUBLIC_CATEGORY_LABELS.get(cand_pcat, str(cand_pcat))
            return False, f"通选课类别不匹配（期望 {want_lbl}，实际 {cand_lbl}）"

    # 6. 结构化时间校验
    if _has_time_constraint(target):
        ok_t, reason_t = _match_time_slots(target, course)
        if not ok_t:
            return False, reason_t

    # 7. 时间文本包含/排除关键词
    time_blob = (course.time_text or clean_sksj_html(course.raw_time)).lower()
    t_inc = str(target.time_contains or "").strip().lower()
    if t_inc and t_inc not in time_blob:
        return False, f"时间文本不含「{target.time_contains.strip()}」"
    t_exc = str(target.time_excludes or "").strip().lower()
    if t_exc and t_exc in time_blob:
        return False, f"时间文本命中排除词「{target.time_excludes.strip()}」"

    # 8. 过滤已满（一轮抽签模式无 #sfym 开关时由引擎传 ignore_filter_full=True 放行）
    if target.filter_full and not ignore_filter_full and course.remaining_int is not None and course.remaining_int <= 0:
        return False, "教学班已满（剩余 0）"

    # 9. 过滤冲突
    if target.filter_conflict:
        ct = str(course.conflict_note or "").strip()
        if ct and ct not in ("无", "-", "--", "null", "None", "否"):
            return False, f"存在时间冲突（{ct}）"

    return True, "命中所有条件"


def map_general_category_to_szjylb(general_cat: str) -> int:
    """将通识素质教育类别名称映射为强智 szjylb 编码（1..7，未识别返回 0）。"""
    return _map_general_category_to_szjylb(general_cat)


def _format_overlap_slots(pairs: set[tuple[int, int]]) -> list[str]:
    by_day: dict[int, list[int]] = {}
    for wd, sec in pairs:
        if 1 <= wd <= 7 and 1 <= sec <= 13:
            by_day.setdefault(wd, []).append(sec)
    out: list[str] = []
    for wd in sorted(by_day):
        secs = sorted(set(by_day[wd]))
        if not secs:
            continue
        ranges: list[str] = []
        start = prev = secs[0]
        for s in secs[1:]:
            if s == prev + 1:
                prev = s
            else:
                ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
                start = prev = s
        ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
        day_lbl = WEEKDAY_LABELS.get(wd, f"周{wd}")
        out.append(f"{day_lbl} 第{','.join(ranges)}节")
    return out


def find_timetable_conflicts(
    enrolled_records: list[dict[str, Any] | SelectedCourseRecord],
    candidate_time: str,
) -> list[dict[str, Any]]:
    """检查候选教学班上课时间与已选课程列表是否存在星期+节次重叠。"""
    cand_slots = parse_sksj_slots(candidate_time)
    if not cand_slots:
        return []
    cand_pairs: set[tuple[int, int]] = set()
    for slot in cand_slots:
        wd = int(slot.get("weekday") or 0)
        if 1 <= wd <= 7:
            for sec in slot.get("sections") or ():
                cand_pairs.add((wd, int(sec)))
    if not cand_pairs:
        return []

    conflicts: list[dict[str, Any]] = []
    for rec in enrolled_records or ():
        if isinstance(rec, SelectedCourseRecord):
            r_time = rec.raw_time or rec.time_text
            r_code, r_name, r_teacher, r_lid = rec.code, rec.name, rec.teacher, rec.lesson_id
        elif isinstance(rec, dict):
            r_time = str(rec.get("raw_time") or rec.get("time_text") or "")
            r_code = str(rec.get("code") or "")
            r_name = str(rec.get("name") or "")
            r_teacher = str(rec.get("teacher") or "")
            r_lid = str(rec.get("lesson_id") or "")
        else:
            continue
        rec_slots = parse_sksj_slots(r_time)
        rec_pairs: set[tuple[int, int]] = set()
        for slot in rec_slots:
            wd = int(slot.get("weekday") or 0)
            if 1 <= wd <= 7:
                for sec in slot.get("sections") or ():
                    rec_pairs.add((wd, int(sec)))
        overlap = cand_pairs & rec_pairs
        if overlap:
            conflicts.append({
                "code": r_code,
                "name": r_name,
                "teacher": r_teacher,
                "lesson_id": r_lid,
                "overlap_slots": _format_overlap_slots(overlap),
            })
    return conflicts


def _map_general_category_to_szjylb(general_cat: str) -> int:
    text = str(general_cat or "").strip()
    if not text:
        return 0
    if "体育" in text:
        return 1
    if "艺术" in text:
        return 2
    if "书院实践" in text or "劳动" in text:
        return 3
    if "公民与社会" in text or "公民" in text:
        return 4
    if "文化与价值" in text or "文化" in text:
        return 5
    if "科学与科学方法" in text or "科学" in text:
        return 6
    if "其他通识" in text or "其他" in text:
        return 7
    return 0


def is_course_unfinished(course: dict[str, Any]) -> bool:
    """判断学业进度里的单门课程是否属于待修/未完成状态（排除已完成与正修读）。"""
    st = str((course or {}).get("status") or "").strip()
    if not st:
        return True
    if any(tok in st for tok in ("未完成", "未修", "未通过", "不及格")):
        return True
    if any(tok in st for tok in ("已完成", "已修", "通过", "免修", "正修", "在修")):
        return False
    return True


def _fmt_credit_brief(val: Any) -> str:
    try:
        fv = float(val)
        if fv <= 0:
            return ""
        return f"{fv:g}"
    except (ValueError, TypeError):
        return str(val or "").strip()


def infer_target_from_progress_course(
    course: dict[str, Any],
    *,
    section: str = "category",
    group_name: str = "",
    catalog_item: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """从学业进度（课程体系进度 / 通识学分 / 院外校外学分）单门课程推导抢课目标预填字段。"""
    rec = course if isinstance(course, dict) else {}
    cat_rec = catalog_item if isinstance(catalog_item, dict) else {}
    code = str(rec.get("code") or cat_rec.get("code") or "").strip().upper()
    name = str(rec.get("name") or cat_rec.get("name") or "").strip()
    nature = str(rec.get("nature") or cat_rec.get("nature") or "").strip()
    general_cat = str(cat_rec.get("general_cat") or "").strip()
    grp = str(group_name or "").strip()
    credit_s = _fmt_credit_brief(rec.get("credit") or cat_rec.get("credit"))
    credit_part = f" {credit_s}学分" if credit_s else ""

    if section == "general":
        course_type = "public"
        public_category = _map_general_category_to_szjylb(grp or general_cat)
        note = f"学业进度·通识({grp or '通识课'}){credit_part}"
    elif section == "outside":
        blob = f"{nature} {general_cat}"
        if general_cat or any(tok in blob for tok in ("公共选修", "公选", "通选", "通识", "素质")):
            course_type = "public"
            public_category = _map_general_category_to_szjylb(general_cat)
        else:
            course_type = "faw"
            public_category = 0
        note = f"学业进度·校外/院外学分{credit_part}"
    else:
        blob = f"{grp} {nature} {general_cat}"
        if general_cat or any(tok in blob for tok in ("公共选修", "通选", "公选", "通识", "素质")):
            course_type = "public"
            public_category = _map_general_category_to_szjylb(grp or general_cat)
        else:
            course_type = "inplan"
            public_category = 0
        note = f"学业进度·{grp or '课程体系'}{credit_part}"

    return {
        "course_type": course_type,
        "public_category": public_category,
        "course_code": code,
        "course_name": name,
        "keyword": code or name,
        "note": note.strip(),
    }


def infer_target_from_catalog_item(item: dict[str, Any]) -> dict[str, Any]:
    """从全校课程库 course_catalog.json 单条记录自动推导目标表单预填字段。"""
    rec = item if isinstance(item, dict) else {}
    code = str(rec.get("code") or "").strip().upper()
    name = str(rec.get("name") or rec.get("short_name") or "").strip()
    general_cat = str(rec.get("general_cat") or "").strip()
    nature = str(rec.get("nature") or "").strip()
    category = str(rec.get("category") or "").strip()
    blob = f"{general_cat} {nature} {category}"

    is_public = bool(general_cat) or any(tok in blob for tok in ("公共选修", "通选", "公选", "素质", "通识"))
    course_type = "public" if is_public else "inplan"
    public_category = _map_general_category_to_szjylb(general_cat) if is_public else 0
    return {
        "course_type": course_type,
        "public_category": public_category,
        "course_code": code,
        "course_name": name,
        "keyword": code or name,
        "note": f"来自课程库：{rec.get('dept', '')} {rec.get('credit', '')}学分".strip(),
    }


__all__ = [
    "BIG_PERIOD_PRESETS",
    "clean_sksj_html",
    "parse_sksj_slots",
    "match_course",
    "find_timetable_conflicts",
    "map_general_category_to_szjylb",
    "is_course_unfinished",
    "infer_target_from_progress_course",
    "infer_target_from_catalog_item",
]
