"""大物实验助手核心解析与界面模块。"""

from .parser import (
    ChoiceAnswer,
    ParsedPaper,
    ParsedQuestion,
    ParsedReportScore,
    RichBlock,
    RichSegment,
    decode_response_bytes,
    detect_image_mime,
    parse_paper_xml,
    parse_report_score_json,
    render_paper_html,
    render_paper_rich,
)

__all__ = [
    "ChoiceAnswer",
    "ParsedPaper",
    "ParsedQuestion",
    "ParsedReportScore",
    "RichBlock",
    "RichSegment",
    "decode_response_bytes",
    "detect_image_mime",
    "parse_paper_xml",
    "parse_report_score_json",
    "render_paper_html",
    "render_paper_rich",
]
