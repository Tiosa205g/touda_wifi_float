"""汕头大学物理实验预习 XML 与实验报告成绩 JSON 解析及 HTML 渲染。"""

from __future__ import annotations

import base64
import html
import json
import re
from dataclasses import dataclass, field
from typing import Literal, Optional

from lxml import etree

_TYPE_ORDER = ("SS", "MS", "BL", "TF", "OTHER")
_TYPE_LABELS = {
    "SS": "单选题",
    "MS": "多选题",
    "BL": "选择填空题",
    "TF": "判断题",
    "OTHER": "其他题型",
}
_SPACE_RUN_RE = re.compile(r"[ \t]{4,}")
_CHARSET_RE = re.compile(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", re.IGNORECASE)
_CHOICE_LETTER_RE = re.compile(r"[A-G]")
_IMAGE_SRC_KEY_RE = re.compile(r"(?i)^ImageData:(.+)$")


@dataclass
class RichSegment:
    kind: Literal["text", "image"]
    text: str = ""
    image_b64: str = ""
    image_mime: str = ""
    image_bytes: bytes = b""
    width: int = 0
    height: int = 0


@dataclass
class RichBlock:
    paragraphs: list[list[RichSegment]] = field(default_factory=list)
    plain_text: str = ""
    image_count: int = 0


@dataclass
class ChoiceAnswer:
    letter: str
    content: RichBlock


@dataclass
class ParsedQuestion:
    q_type: str
    type_label: str
    question_id: str
    score: str
    stem: RichBlock
    std_answer_raw: str
    choice_answers: list[ChoiceAnswer] = field(default_factory=list)
    answer_rich: Optional[RichBlock] = None


@dataclass
class ParsedPaper:
    paper_name: str
    paper_id: str
    creater: str
    create_time: str
    full_score: str
    questions: list[ParsedQuestion] = field(default_factory=list)
    captured_at: str = ""
    source_url: str = ""
    total_images: int = 0


@dataclass
class ParsedReportScore:
    score_text: str
    raw_data: dict = field(default_factory=dict)
    captured_at: str = ""
    source_url: str = ""


def detect_image_mime(data: bytes) -> str:
    """根据图片魔数识别 MIME 类型。"""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"BM"):
        return "image/bmp"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def decode_response_bytes(raw: bytes, content_type: str = "") -> str:
    """按 Content-Type charset、UTF-8(BOM) 与 GB18030 顺序健壮解码字节流。"""
    if not raw:
        return ""
    candidates: list[str] = []
    if content_type:
        m = _CHARSET_RE.search(content_type)
        if m:
            candidates.append(m.group(1).strip())
    for enc in ("utf-8-sig", "gb18030"):
        if enc.lower() not in [c.lower() for c in candidates]:
            candidates.append(enc)
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _clean_text_run(text: str) -> str:
    if not text:
        return ""
    # 仅折叠连续 >=4 个空白符（如样本里 95 个空格的占位 Run），保留全部有意义文本
    return _SPACE_RUN_RE.sub(" ", text)


def _safe_int(val: str) -> int:
    try:
        n = int(float(str(val or "").strip()))
        return n if n > 0 else 0
    except Exception:
        return 0


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _find_child(elem, name: str):
    target = name.lower()
    for ch in elem:
        if _local_name(ch.tag).lower() == target:
            return ch
    return None


def _iter_children(elem, name: str):
    target = name.lower()
    for ch in elem:
        if _local_name(ch.tag).lower() == target:
            yield ch


def _extract_image_map(doc_elem) -> dict[str, tuple[str, str, bytes]]:
    img_map: dict[str, tuple[str, str, bytes]] = {}
    for col in _iter_children(doc_elem, "ImageCollection"):
        for item in _iter_children(col, "ImageData"):
            key = str(item.get("Key") or item.get("key") or "").strip()
            raw_b64 = "".join((item.text or "").split())
            if not key or not raw_b64:
                continue
            try:
                decoded = base64.b64decode(raw_b64, validate=False)
                if not decoded:
                    continue
                mime = detect_image_mime(decoded)
                clean_b64 = base64.b64encode(decoded).decode("ascii")
                img_map[key] = (mime, clean_b64, decoded)
            except Exception:
                continue
    return img_map


def _parse_doc(elem) -> RichBlock:
    """解析 <Describe> / <XChoice> / <StdAnswer> 中的 <DOC> 富文本节点（含图片）。"""
    if elem is None:
        return RichBlock()
    doc_elem = elem if _local_name(elem.tag).lower() == "doc" else _find_child(elem, "DOC")
    if doc_elem is None:
        raw_txt = _clean_text_run("".join(elem.itertext())).strip()
        if not raw_txt:
            return RichBlock()
        return RichBlock(
            paragraphs=[[RichSegment(kind="text", text=raw_txt)]],
            plain_text=raw_txt,
            image_count=0,
        )

    img_map = _extract_image_map(doc_elem)
    paragraphs: list[list[RichSegment]] = []
    plain_lines: list[str] = []
    img_count = 0

    for p_elem in _iter_children(doc_elem, "Paragraph"):
        inlines = list(_iter_children(p_elem, "Inline"))
        has_image = any(str(inl.get("Type") or "").lower() == "image" for inl in inlines)
        segs: list[RichSegment] = []
        line_parts: list[str] = []

        for inl in inlines:
            inl_type = str(inl.get("Type") or "").strip().lower()
            if inl_type == "image":
                src = str(inl.get("ImageSource") or "").strip()
                m = _IMAGE_SRC_KEY_RE.match(src)
                key = m.group(1).strip() if m else src
                img_info = img_map.get(key)
                if img_info is not None:
                    mime, b64, img_bytes = img_info
                    segs.append(
                        RichSegment(
                            kind="image",
                            image_b64=b64,
                            image_mime=mime,
                            image_bytes=img_bytes,
                            width=_safe_int(inl.get("ImageWidth") or ""),
                            height=_safe_int(inl.get("ImageHeight") or ""),
                        )
                    )
                    img_count += 1
                elif key:
                    segs.append(RichSegment(kind="text", text=f"[图片:{key}]"))
                    line_parts.append(f"[图片:{key}]")
            else:
                txt = inl.get("Text")
                if txt is None:
                    txt = inl.text or ""
                cleaned = _clean_text_run(txt)
                # 邻近图片的纯空白占位 Run 直接丢弃，避免在图片前出现一大段空格
                if has_image and not cleaned.strip():
                    continue
                if cleaned:
                    segs.append(RichSegment(kind="text", text=cleaned))
                    line_parts.append(cleaned)

        # 合并首尾纯空白文本并跳过空段落
        if segs and segs[0].kind == "text":
            segs[0].text = segs[0].text.lstrip()
            if not segs[0].text:
                segs.pop(0)
        if segs and segs[-1].kind == "text":
            segs[-1].text = segs[-1].text.rstrip()
            if not segs[-1].text:
                segs.pop()
        if not segs:
            continue
        paragraphs.append(segs)
        line_txt = " ".join("".join(line_parts).split())
        if line_txt:
            plain_lines.append(line_txt)

    # 若 <ImageCollection> 里有未被 Inline 引用的孤立图片，追加展示防止漏图
    referenced_keys = set()
    for p_elem in _iter_children(doc_elem, "Paragraph"):
        for inl in _iter_children(p_elem, "Inline"):
            if str(inl.get("Type") or "").strip().lower() == "image":
                src = str(inl.get("ImageSource") or "").strip()
                m = _IMAGE_SRC_KEY_RE.match(src)
                referenced_keys.add(m.group(1).strip() if m else src)
    orphan_segs: list[RichSegment] = []
    for k, (mime, b64, img_bytes) in img_map.items():
        if k not in referenced_keys:
            orphan_segs.append(
                RichSegment(
                    kind="image",
                    image_b64=b64,
                    image_mime=mime,
                    image_bytes=img_bytes,
                )
            )
            img_count += 1
    if orphan_segs:
        paragraphs.append(orphan_segs)

    return RichBlock(
        paragraphs=paragraphs,
        plain_text="\n".join(plain_lines).strip(),
        image_count=img_count,
    )


def _child_text(elem, name: str) -> str:
    ch = _find_child(elem, name)
    if ch is None:
        return ""
    return _clean_text_run(ch.text or "").strip()


def _parse_std_answer_text(std_elem) -> str:
    if std_elem is None:
        return ""
    doc_child = _find_child(std_elem, "DOC")
    if doc_child is not None:
        blk = _parse_doc(doc_child)
        return blk.plain_text
    return _clean_text_run("".join(std_elem.itertext())).strip()


def parse_paper_xml(xml_text: str, *, captured_at: str = "", source_url: str = "") -> ParsedPaper:
    """解析大物实验预习试卷 XML（含题干与选项内的 base64 图片）。"""
    cleaned = (xml_text or "").lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError("试卷 XML 内容为空")

    parser = etree.XMLParser(recover=True, resolve_entities=False, no_network=True, huge_tree=True)
    root = etree.fromstring(cleaned.encode("utf-8"), parser=parser)
    if root is None:
        raise ValueError("无法解析试卷 XML")

    paper_elem = root
    if _local_name(root.tag).lower() != "paper":
        found = next((el for el in root.iter() if _local_name(el.tag).lower() == "paper"), None)
        if found is None:
            raise ValueError("XML 中未找到 <Paper> 根节点")
        paper_elem = found

    title_elem = _find_child(paper_elem, "Title")
    paper_name = _child_text(title_elem, "PaperName") if title_elem is not None else ""
    paper_id = _child_text(title_elem, "PaperID") if title_elem is not None else ""
    creater = _child_text(title_elem, "Creater") if title_elem is not None else ""
    create_time = _child_text(title_elem, "CreateTime") if title_elem is not None else ""
    full_score = _child_text(title_elem, "FullScore") if title_elem is not None else ""

    content_elem = _find_child(paper_elem, "Content")
    q_elems = list(_iter_children(content_elem, "Question")) if content_elem is not None else list(_iter_children(paper_elem, "Question"))

    questions: list[ParsedQuestion] = []
    total_images = 0

    for q_elem in q_elems:
        raw_type = str(q_elem.get("Type") or "").strip().upper()
        q_type = raw_type if raw_type in ("SS", "MS", "BL", "TF") else "OTHER"
        type_label = _TYPE_LABELS.get(q_type, f"其他({raw_type})" if raw_type else _TYPE_LABELS["OTHER"])
        q_id = _child_text(q_elem, "QuestionID")
        score = _child_text(q_elem, "TotalScore")

        stem = _parse_doc(_find_child(q_elem, "Describe"))
        total_images += stem.image_count

        std_elem = _find_child(q_elem, "StdAnswer")
        std_raw = _parse_std_answer_text(std_elem)
        answer_rich: Optional[RichBlock] = None
        if std_elem is not None and _find_child(std_elem, "DOC") is not None:
            answer_rich = _parse_doc(std_elem)
            total_images += answer_rich.image_count

        choice_answers: list[ChoiceAnswer] = []
        if q_type == "SS":
            m = _CHOICE_LETTER_RE.search(std_raw.upper())
            if m:
                letter = m.group(0)
                c_blk = _parse_doc(_find_child(q_elem, f"{letter}Choice"))
                total_images += c_blk.image_count
                choice_answers.append(ChoiceAnswer(letter=letter, content=c_blk))
        elif q_type == "MS":
            seen: set[str] = set()
            for letter in _CHOICE_LETTER_RE.findall(std_raw.upper()):
                if letter in seen:
                    continue
                seen.add(letter)
                c_blk = _parse_doc(_find_child(q_elem, f"{letter}Choice"))
                total_images += c_blk.image_count
                choice_answers.append(ChoiceAnswer(letter=letter, content=c_blk))

        questions.append(
            ParsedQuestion(
                q_type=q_type,
                type_label=type_label,
                question_id=q_id,
                score=score,
                stem=stem,
                std_answer_raw=std_raw,
                choice_answers=choice_answers,
                answer_rich=answer_rich,
            )
        )

    return ParsedPaper(
        paper_name=paper_name or "未命名预习试卷",
        paper_id=paper_id,
        creater=creater,
        create_time=create_time,
        full_score=full_score,
        questions=questions,
        captured_at=captured_at,
        source_url=source_url,
        total_images=total_images,
    )


def parse_report_score_json(text: str, *, captured_at: str = "", source_url: str = "") -> Optional[ParsedReportScore]:
    """解析实验报告机改分数 JSON（兼容 UTF-8 BOM 与前导空白）。"""
    cleaned = (text or "").lstrip("\ufeff").strip()
    if not cleaned or not cleaned.startswith("{"):
        return None
    try:
        data = json.loads(cleaned)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    score_val = None
    for k, v in data.items():
        if str(k).lower() == "score":
            score_val = v
            break
    if score_val is None:
        return None
    return ParsedReportScore(
        score_text=str(score_val).strip(),
        raw_data=data,
        captured_at=captured_at,
        source_url=source_url,
    )


# ── HTML 渲染（适配 RichHtmlBrowser 白底深字画布） ──


def _highlight_escaped(text: str, terms: list[str]) -> str:
    escaped = html.escape(text)
    if not terms:
        return escaped
    pattern = re.compile(
        "(" + "|".join(re.escape(html.escape(t)) for t in sorted(terms, key=len, reverse=True)) + ")",
        re.IGNORECASE,
    )
    return pattern.sub(
        r'<span style="background:#fff3b0;color:#1f1f1f;padding:0 2px;">\1</span>',
        escaped,
    )


def _render_rich_block(
    blk: RichBlock,
    terms: list[str],
    *,
    inline_single: bool = False,
    attachments: Optional[list[dict]] = None,
) -> str:
    if not blk.paragraphs:
        return ""
    rendered_paras: list[str] = []
    for segs in blk.paragraphs:
        parts: list[str] = []
        for seg in segs:
            if seg.kind == "image":
                dim_attrs = ""
                if seg.width > 0:
                    dim_attrs += f' width="{min(seg.width, 520)}"'
                if attachments is not None:
                    img_data = seg.image_bytes
                    if not img_data and seg.image_b64:
                        try:
                            img_data = base64.b64decode(seg.image_b64, validate=False)
                        except Exception:
                            img_data = b""
                    if img_data:
                        cid = f"phys-img-{len(attachments)}"
                        attachments.append({
                            "content_id": cid,
                            "data": img_data,
                            "inline": True,
                        })
                        src = f"cid:{cid}"
                    else:
                        src = f"data:{seg.image_mime};base64,{seg.image_b64}"
                else:
                    src = f"data:{seg.image_mime};base64,{seg.image_b64}"
                parts.append(
                    f'<img src="{html.escape(src, quote=True)}"'
                    f'{dim_attrs} style="vertical-align:middle;margin:4px 2px;border:1px solid #e2e8f0;border-radius:4px;" />'
                )
            else:
                parts.append(_highlight_escaped(seg.text, terms))
        joined = "".join(parts)
        if inline_single and len(blk.paragraphs) == 1:
            return joined
        rendered_paras.append(f'<div style="margin:2px 0;">{joined}</div>')
    return "".join(rendered_paras)


def _matches_keyword(q: ParsedQuestion, terms: list[str]) -> bool:
    if not terms:
        return True
    hay_parts = [q.question_id, q.std_answer_raw, q.stem.plain_text]
    for ca in q.choice_answers:
        hay_parts.append(ca.letter)
        hay_parts.append(ca.content.plain_text)
    if q.answer_rich is not None:
        hay_parts.append(q.answer_rich.plain_text)
    hay = "\n".join(hay_parts).lower()
    return all(t in hay for t in terms)


def _render_answer_html(
    q: ParsedQuestion,
    terms: list[str],
    *,
    compact: bool,
    attachments: Optional[list[dict]] = None,
) -> str:
    if q.q_type in ("SS", "MS"):
        if not q.choice_answers:
            raw = q.std_answer_raw or "（无标准答案）"
            return f'<span style="color:#0f5132;font-weight:600;">{_highlight_escaped(raw, terms)}</span>'
        rows: list[str] = []
        for ca in q.choice_answers:
            badge = (
                f'<span style="display:inline-block;background:#1677ff;color:#ffffff;'
                f'font-weight:700;padding:1px 6px;border-radius:4px;margin-right:6px;">'
                f'{html.escape(ca.letter)}</span>'
            )
            body = _render_rich_block(ca.content, terms, inline_single=True, attachments=attachments)
            if not body:
                body = '<span style="color:#8c8c8c;">（无选项内容）</span>'
            if compact and len(q.choice_answers) == 1:
                return f'{badge}<span style="color:#1f1f1f;">{body}</span>'
            rows.append(f'<div style="margin:3px 0;">{badge}<span style="color:#1f1f1f;">{body}</span></div>')
        return "".join(rows)

    if q.q_type == "BL":
        if q.answer_rich is not None and q.answer_rich.image_count > 0:
            return _render_rich_block(q.answer_rich, terms, attachments=attachments)
        raw = q.std_answer_raw or "（无标准答案）"
        slots = [s.strip() for s in re.split(r"[;；]", raw) if s.strip()]
        if len(slots) > 1:
            items = []
            for idx, val in enumerate(slots, start=1):
                items.append(
                    f'<span style="background:#e6f4ff;color:#0958d9;padding:1px 6px;'
                    f'border-radius:4px;margin-right:6px;">'
                    f'【{idx}】<b>{_highlight_escaped(val, terms)}</b></span>'
                )
            return " ".join(items)
        return (
            f'<span style="background:#e6f4ff;color:#0958d9;padding:1px 8px;border-radius:4px;font-weight:600;">'
            f'{_highlight_escaped(raw, terms)}</span>'
        )

    if q.q_type == "TF":
        raw = q.std_answer_raw or "（无标准答案）"
        low = raw.lower()
        if raw in ("正确", "对", "√") or low in ("true", "t", "yes"):
            bg, fg = "#f6ffed", "#237804"
        elif raw in ("错误", "错", "×") or low in ("false", "f", "no"):
            bg, fg = "#fff2f0", "#cf1322"
        else:
            bg, fg = "#f5f5f5", "#434343"
        return (
            f'<span style="background:{bg};color:{fg};padding:1px 8px;'
            f'border-radius:4px;font-weight:700;">{_highlight_escaped(raw, terms)}</span>'
        )

    if q.answer_rich is not None and (q.answer_rich.paragraphs or q.answer_rich.plain_text):
        return _render_rich_block(q.answer_rich, terms, attachments=attachments)
    raw = q.std_answer_raw or "（无标准答案）"
    return f'<span style="color:#1f1f1f;font-weight:600;">{_highlight_escaped(raw, terms)}</span>'


def _render_paper_internal(
    paper: ParsedPaper,
    *,
    compact: bool = False,
    keyword: str = "",
    use_cid: bool = False,
) -> tuple[str, list[dict], int, int]:
    """内部共享渲染函数，支持 data: URI 与预解码 cid: 附件两种模式。"""
    terms = [t.strip().lower() for t in (keyword or "").split() if t.strip()]
    total_count = len(paper.questions)
    grouped: dict[str, list[ParsedQuestion]] = {t: [] for t in _TYPE_ORDER}
    for q in paper.questions:
        if _matches_keyword(q, terms):
            grouped.setdefault(q.q_type, []).append(q)

    shown_count = sum(len(v) for v in grouped.values())
    if shown_count == 0:
        msg = "未找到匹配关键词的题目。" if terms else "该试卷暂未解析出题目。"
        return (
            f'<div style="color:#8c8c8c;padding:24px 8px;text-align:center;">{html.escape(msg)}</div>',
            [],
            0,
            total_count,
        )

    attachments: Optional[list[dict]] = [] if use_cid else None
    sections: list[str] = [
        '<div style="font-family:Microsoft YaHei,Segoe UI,sans-serif;font-size:13px;color:#1f1f1f;line-height:1.55;">'
    ]
    for q_type in _TYPE_ORDER:
        items = grouped.get(q_type) or []
        if not items:
            continue
        title = _TYPE_LABELS.get(q_type, "其他题型")
        sections.append(
            f'<div style="background:#f0f5ff;border-left:4px solid #1677ff;'
            f'padding:5px 10px;margin:10px 0 6px 0;font-weight:700;color:#1d39c4;">'
            f'{html.escape(title)}（{len(items)} 题）</div>'
        )
        for idx, q in enumerate(items, start=1):
            ans_html = _render_answer_html(q, terms, compact=compact, attachments=attachments)
            if compact:
                sections.append(
                    f'<div style="padding:6px 10px;margin:4px 0;border-bottom:1px dashed #e5e7eb;">'
                    f'<b style="color:#262626;">第 {idx} 题：</b>{ans_html}</div>'
                )
            else:
                meta_bits = []
                if q.score:
                    meta_bits.append(f"{html.escape(q.score)} 分")
                if q.question_id:
                    meta_bits.append(f"ID {html.escape(q.question_id)}")
                meta_str = f' <span style="color:#8c8c8c;font-size:11px;">({" · ".join(meta_bits)})</span>' if meta_bits else ""
                stem_html = _render_rich_block(q.stem, terms, attachments=attachments)
                if not stem_html:
                    stem_html = '<span style="color:#8c8c8c;">（无题干文本）</span>'
                sections.append(
                    f'<div style="border:1px solid #e5e7eb;border-radius:6px;padding:8px 12px;margin:6px 0;background:#ffffff;">'
                    f'<div style="margin-bottom:4px;"><b style="color:#262626;">第 {idx} 题</b>{meta_str}</div>'
                    f'<div style="color:#262626;margin-bottom:6px;">{stem_html}</div>'
                    f'<div style="background:#f6ffed;border:1px solid #d9f7be;border-radius:4px;padding:5px 8px;">'
                    f'<b style="color:#389e0d;">答案：</b>{ans_html}</div>'
                    f'</div>'
                )

    sections.append("</div>")
    return "".join(sections), (attachments or []), shown_count, total_count


def render_paper_html(
    paper: ParsedPaper,
    *,
    compact: bool = False,
    keyword: str = "",
) -> tuple[str, int, int]:
    """将 ParsedPaper 渲染为富文本 HTML（data: URI），返回 (html_str, shown_count, total_count)。"""
    html_str, _atts, shown_count, total_count = _render_paper_internal(
        paper, compact=compact, keyword=keyword, use_cid=False,
    )
    return html_str, shown_count, total_count


def render_paper_rich(
    paper: ParsedPaper,
    *,
    compact: bool = False,
    keyword: str = "",
) -> tuple[str, list[dict], int, int]:
    """将 ParsedPaper 渲染为 cid: 图片引用 + 预解码 bytes 附件，避免 UI 线程重复解码 Base64。"""
    return _render_paper_internal(
        paper, compact=compact, keyword=keyword, use_cid=True,
    )
