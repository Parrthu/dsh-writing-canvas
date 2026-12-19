#!/usr/bin/env python3
"""写作画布的 DOCX 格式引擎：生成 + 回读校验。

用法：
    python3 docx_tool.py <job.json>

job.json：
    {
      "mode": "generate" | "verify" | "inspect",
      "content": "Markdown 正文",
      "spec": { ...格式规格... },
      "specId": "gongwen-gb9704",
      "title": "文档标题（可选，缺省取正文第一个标题）",
      "outPath": "/输出/路径.docx",
      "markdown": true
    }

输出：stdout 上一个 JSON 对象，形如
    { "ok": true, "file": "...", "bytes": 1234,
      "verification": { "passed": true, "checks": [ {name, expected, actual, ok} ] },
      "warnings": [ "..." ] }

设计原则：**绝不谎报成功**。生成之后一定重新打开文件逐项核对，
任何一项对不上就把 ok 置为 false 并在 checks 里写清楚差在哪。
"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

try:
    import docx
    from docx import Document
    from docx.enum.style import WD_STYLE_TYPE
    from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Mm, Pt, RGBColor
except ImportError as exc:  # pragma: no cover - 环境缺库时给出可读原因
    print(
        json.dumps(
            {
                "ok": False,
                "error": "python-docx-missing",
                "message": f"缺少 python-docx：{exc}",
            },
            ensure_ascii=False,
        )
    )
    sys.exit(0)


# --------------------------------------------------------------------------
# Markdown 子集解析
# --------------------------------------------------------------------------

# 支持的 Markdown 子集：标题、引用、无序/有序列表、分隔线、空行分段，
# 以及行内 **加粗**、*斜体*、`代码`。其余语法按普通文本处理（不猜测、不报错）。

BODY_STYLE = "Writing Canvas Body"
TITLE_STYLE = "Writing Canvas Title"
HEADING_LEVELS = {"h1": 0, "h2": 1, "h3": 2}
SEPARATOR_TEXT = "—" * 18
LIST_KINDS = ("ul", "ol")
LIST_STYLES = ("List Bullet", "List Number")

INLINE_PATTERN = re.compile(r"(\*\*.+?\*\*|\*[^*]+?\*|`[^`]+?`)")


def parse_inline(text: str) -> list[tuple[str, dict]]:
    """把一行文本切成 (片段, 样式) 序列。"""
    parts: list[tuple[str, dict]] = []
    for chunk in INLINE_PATTERN.split(text):
        if chunk == "":
            continue
        if chunk.startswith("**") and chunk.endswith("**") and len(chunk) > 4:
            parts.append((chunk[2:-2], {"bold": True}))
        elif chunk.startswith("*") and chunk.endswith("*") and len(chunk) > 2:
            parts.append((chunk[1:-1], {"italic": True}))
        elif chunk.startswith("`") and chunk.endswith("`") and len(chunk) > 2:
            parts.append((chunk[1:-1], {"code": True}))
        else:
            parts.append((chunk, {}))
    return parts or [("", {})]


def hard_break_text(line: str, text: str) -> str | None:
    """返回 Markdown 强制换行前的文字。"""
    if line.endswith("  "):
        return text
    tail = re.search(r"\\+$", text)
    if tail is not None and len(tail.group()) % 2 == 1:
        return text[:-1]
    return None


def parse_blocks(content: str) -> list[dict]:
    """识别文档段落，并记录每组有序列表的首号。"""
    blocks: list[dict] = []
    list_delimiter = None
    list_item = None
    fence = None
    for raw in content.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        stripped = raw.strip()
        marker = re.match(r"^(\x60{3,}|~{3,})", stripped)
        if fence is not None or marker is not None:
            blocks.append({"kind": "body", "text": raw, "literal": True})
            list_delimiter = None
            list_item = None
            if fence is None:
                fence = marker.group()
            elif re.fullmatch(re.escape(fence[0]) + f"{{{len(fence)},}}", stripped):
                fence = None
            continue
        if stripped == "":
            blocks.append({"kind": "blank", "text": ""})
            continue

        expanded = raw.expandtabs(4)
        indent = len(expanded) - len(expanded.lstrip())
        previous = blocks[-1] if blocks else {}
        if list_item is not None and indent >= list_item["indent"]:
            after_blank = previous.get("kind") == "blank"
            append_line(list_item, raw, stripped, after_blank=after_blank)
            while blocks[-1]["kind"] == "blank":
                blocks.pop()
            continue

        heading = re.match(r"^(#{1,3})[ \t]+(.+)$", stripped)
        numbered = re.match(r"^([0-9]{1,9})([.)])[ \t]+(.+)$", stripped)
        bullet = re.match(r"^[-*+][ \t]+(.+)$", stripped)
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", stripped):
            block = {"kind": "hr", "text": ""}
        elif heading:
            text = re.sub(r"[ \t]+#+$", "", heading[2]).strip()
            block = {"kind": f"h{len(heading[1])}", "text": text}
        elif stripped.startswith("> "):
            block = {"kind": "quote", "text": stripped[2:].strip()}
        elif bullet:
            block = {"kind": "ul", "text": bullet[1], "indent": indent + bullet.start(1)}
        elif numbered:
            block = {"kind": "ol", "text": numbered[3], "indent": indent + numbered.start(3)}
            if numbered[2] != list_delimiter:
                block["start"] = int(numbered[1])
        else:
            block = {"kind": "body", "text": stripped}

        list_delimiter = numbered[2] if block["kind"] == "ol" else None
        list_item = block if block["kind"] in LIST_KINDS else None
        if block["kind"] in ("body", "quote") and previous.get("kind") == block["kind"] and previous.get("break") is not None:
            append_line(previous, raw, block["text"])
        else:
            if block["kind"] in ("body", "quote", *LIST_KINDS):
                block["break"] = hard_break_text(raw, block["text"])
            blocks.append(block)
    return blocks


def append_line(block: dict, raw: str, text: str, *, after_blank: bool = False) -> None:
    pending = block.get("break")
    prefix, separator = (block["text"], " ") if pending is None else (pending, "\n")
    if after_blank:
        separator = "\n\n"
    block["text"] = prefix + separator + text
    ending = hard_break_text(raw, text)
    block["break"] = None if ending is None else prefix + separator + ending


def inline_text(text: str) -> str:
    return "".join(fragment for fragment, _ in parse_inline(text))


def document_parts(content: str, title: str | None) -> tuple[str | None, list[dict]]:
    blocks = parse_blocks(content)
    first = next((index for index, block in enumerate(blocks) if block["kind"] != "blank"), None)
    if first is not None and blocks[first]["kind"] == "h1":
        heading = blocks[first]["text"]
        if title is None or inline_text(heading) == inline_text(title).strip():
            title = heading
            del blocks[first]
    return title, blocks


# --------------------------------------------------------------------------
# 字体与段落工具
# --------------------------------------------------------------------------


def apply_run_font(run, spec: dict, *, bold: bool | None = None) -> None:
    """把中西文字体、字号、加粗写到一个 run 上。"""
    font = run.font
    font.name = spec.get("fontAscii") or "Times New Roman"
    size_pt = spec.get("sizePt")
    if size_pt:
        font.size = Pt(float(size_pt))
    if bold is not None:
        font.bold = bool(bold)
    # 关键：中文字体必须写 w:eastAsia，否则 Word 会退回默认宋体。
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    east = spec.get("fontEastAsia")
    if east:
        rfonts.set(qn("w:eastAsia"), east)
    rfonts.set(qn("w:ascii"), spec.get("fontAscii") or "Times New Roman")
    rfonts.set(qn("w:hAnsi"), spec.get("fontAscii") or "Times New Roman")


def apply_paragraph_format(paragraph, spec: dict) -> None:
    """把行距、对齐、首行缩进、段间距写到一个段落上。"""
    fmt = paragraph.paragraph_format

    rule = spec.get("lineRule")
    spacing_pt = spec.get("lineSpacingPt")
    multiple = spec.get("lineSpacingMultiple")
    if rule == "exact" and spacing_pt:
        fmt.line_spacing = Pt(float(spacing_pt))
        fmt.line_spacing_rule = WD_LINE_SPACING.EXACTLY
    elif multiple:
        fmt.line_spacing = float(multiple)
        fmt.line_spacing_rule = WD_LINE_SPACING.MULTIPLE

    align = spec.get("align")
    if align == "center":
        fmt.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif align == "justify":
        fmt.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    elif align == "right":
        fmt.alignment = WD_ALIGN_PARAGRAPH.RIGHT

    if spec.get("spaceBeforePt"):
        fmt.space_before = Pt(float(spec["spaceBeforePt"]))
    if spec.get("spaceAfterPt"):
        fmt.space_after = Pt(float(spec["spaceAfterPt"]))

    # 首行缩进按「字符」写，这样换字号也不会走样（Word 的 firstLineChars）。
    chars = spec.get("firstLineIndentChars")
    if chars:
        ppr = paragraph._p.get_or_add_pPr()
        ind = ppr.find(qn("w:ind"))
        if ind is None:
            ind = OxmlElement("w:ind")
            ppr.append(ind)
        ind.set(qn("w:firstLineChars"), str(int(float(chars) * 100)))
        size_pt = spec.get("sizePt") or 12
        ind.set(qn("w:firstLine"), str(int(float(size_pt) * 20 * float(chars))))


def add_page_number_footer(section, spec: dict) -> None:
    """在页脚居中放页码；公文规格会在数字两侧加一字线。"""
    footer = section.footer
    paragraph = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    paragraph.text = ""
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    fmt = paragraph.paragraph_format
    fmt.line_spacing = Pt(float(spec.get("sizePt") or 14) * 1.2)
    fmt.line_spacing_rule = WD_LINE_SPACING.EXACTLY

    if spec.get("dash"):
        apply_run_font(paragraph.add_run("— "), spec)
    run = paragraph.add_run()
    apply_run_font(run, spec)
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = "PAGE"
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run._element.append(fld_begin)
    run._element.append(instr)
    run._element.append(fld_end)
    if spec.get("dash"):
        apply_run_font(paragraph.add_run(" —"), spec)


# --------------------------------------------------------------------------
# 生成
# --------------------------------------------------------------------------


def set_outline_level(paragraph, level: int) -> None:
    outline = OxmlElement("w:outlineLvl")
    outline.set(qn("w:val"), str(level))
    paragraph._p.get_or_add_pPr().insert_element_before(
        outline, "w:divId", "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange",
    )


def new_numbering(document, start: int) -> int:
    """从默认列表版式创建独立的编号实例。"""
    numbering = document.part.numbering_part.element
    style_num_id = document.styles[LIST_STYLES[1]].element.pPr.numPr.numId.val
    abstract_id = numbering.num_having_numId(style_num_id).abstractNumId.val
    group = numbering.add_num(abstract_id)
    group.add_lvlOverride(ilvl=0).add_startOverride(start)
    return group.numId


def build_document(content: str, spec: dict, title: str | None) -> Document:
    """按规格把 Markdown 内容生成一个 Word 文档。"""
    document = Document()
    compat = document.settings.element.find(qn("w:compat"))
    if compat is not None and compat.find(qn("w:doNotExpandShiftReturn")) is None:
        compat.insert(0, OxmlElement("w:doNotExpandShiftReturn"))

    # 默认样式也设成正文规格，避免未显式设置的文字走回 Word 默认字体。
    normal = document.styles["Normal"]
    body_style = document.styles.add_style(BODY_STYLE, WD_STYLE_TYPE.PARAGRAPH)
    body_style.base_style = normal
    body_style.hidden = True
    title_style = document.styles.add_style(TITLE_STYLE, WD_STYLE_TYPE.PARAGRAPH)
    title_style.base_style = normal
    title_style.hidden = True
    normal.font.name = spec["body"].get("fontAscii") or "Times New Roman"
    normal.font.size = Pt(float(spec["body"].get("sizePt") or 12))
    normal_rpr = normal.element.get_or_add_rPr()
    normal_fonts = normal_rpr.find(qn("w:rFonts"))
    if normal_fonts is None:
        normal_fonts = OxmlElement("w:rFonts")
        normal_rpr.append(normal_fonts)
    normal_fonts.set(qn("w:eastAsia"), spec["body"].get("fontEastAsia") or "宋体")

    section = document.sections[0]
    page = spec.get("page", {})
    if page.get("widthMm"):
        section.page_width = Mm(float(page["widthMm"]))
    if page.get("heightMm"):
        section.page_height = Mm(float(page["heightMm"]))
    for key, attr in (
        ("marginTopMm", "top_margin"),
        ("marginBottomMm", "bottom_margin"),
        ("marginLeftMm", "left_margin"),
        ("marginRightMm", "right_margin"),
    ):
        if page.get(key) is not None:
            setattr(section, attr, Mm(float(page[key])))

    doc_title, blocks = document_parts(content, title)
    if doc_title:
        paragraph = document.add_paragraph(style=title_style)
        apply_paragraph_format(paragraph, {**spec.get("title", {}), "firstLineIndentChars": 0})
        for text, style in parse_inline(doc_title):
            run = paragraph.add_run(text)
            apply_run_font(run, spec.get("title", {}), bold=style.get("bold"))

    style_map = {
        "h1": spec.get("heading1", spec["body"]),
        "h2": spec.get("heading2", spec["body"]),
        "h3": spec.get("heading3", spec["body"]),
        "quote": spec.get("quote", spec["body"]),
    }

    num_id = None
    for block in blocks:
        kind = block["kind"]
        if kind == "blank":
            continue
        if kind == "hr":
            paragraph = document.add_paragraph()
            apply_paragraph_format(paragraph, {**spec["body"], "firstLineIndentChars": 0})
            apply_run_font(paragraph.add_run(SEPARATOR_TEXT), spec["body"])
            continue

        paragraph = document.add_paragraph(style=body_style if kind == "body" else None)
        if kind in LIST_KINDS:
            paragraph.style = document.styles[LIST_STYLES[0] if kind == "ul" else LIST_STYLES[1]]
            if kind == "ol":
                if "start" in block:
                    num_id = new_numbering(document, block["start"])
                num_pr = paragraph._p.get_or_add_pPr().get_or_add_numPr()
                num_pr.get_or_add_ilvl().val = 0
                num_pr.get_or_add_numId().val = num_id
            apply_paragraph_format(paragraph, {**spec["body"], "firstLineIndentChars": 0})
            run_spec = spec["body"]
        else:
            run_spec = style_map.get(kind, spec["body"])
            apply_paragraph_format(paragraph, run_spec)
            if kind in HEADING_LEVELS:
                set_outline_level(paragraph, HEADING_LEVELS[kind])

        fragments = [(block["text"], {})] if block.get("literal") else parse_inline(block["text"])
        for text, style in fragments:
            run = paragraph.add_run(text)
            bold = style.get("bold")
            if style.get("bold") is None and run_spec.get("bold") is not None:
                bold = run_spec.get("bold")
            apply_run_font(run, run_spec, bold=bold)
            if style.get("italic"):
                run.font.italic = True
            if style.get("code"):
                run.font.name = "Consolas"
                rpr = run._element.get_or_add_rPr()
                rfonts = rpr.find(qn("w:rFonts"))
                if rfonts is not None:
                    rfonts.set(qn("w:ascii"), "Consolas")
                    rfonts.set(qn("w:hAnsi"), "Consolas")

    if spec.get("pageNumber"):
        add_page_number_footer(section, spec["pageNumber"])

    return document


# --------------------------------------------------------------------------
# 回读校验
# --------------------------------------------------------------------------


def east_asia_font_of(run) -> str | None:
    """读出一个 run 实际写入的中文字体名。"""
    rpr = run._element.find(qn("w:rPr"))
    if rpr is None:
        return None
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        return None
    return rfonts.get(qn("w:eastAsia"))


def _close(a: Any, b: Any, tolerance: float = 0.6) -> bool:
    try:
        return abs(float(a) - float(b)) <= tolerance
    except (TypeError, ValueError):
        return False


def check_structure(document, parts: tuple, check) -> None:
    """比较正文、标题层级与编号实例，避免仅凭版式判断成功。"""
    title, source_blocks = parts
    blocks = [block for block in source_blocks if block["kind"] != "blank"]
    expected_text = [inline_text(title)] if title else []
    expected_outline = [None] if title else []
    expected_groups: list[list[int]] = []
    for block in blocks:
        kind = block["kind"]
        text = block["text"]
        expected_text.append(SEPARATOR_TEXT if kind == "hr" else text if block.get("literal") else inline_text(text))
        expected_outline.append(HEADING_LEVELS.get(kind))
        if kind == "ol":
            if "start" in block:
                expected_groups.append([block["start"], 0])
            expected_groups[-1][1] += 1

    paragraphs = document.paragraphs
    check("正文·段落文字", len(expected_text), len(paragraphs), [p.text for p in paragraphs] == expected_text)
    outlines = []
    for paragraph in paragraphs:
        level = paragraph._p.xpath("./w:pPr/w:outlineLvl/@w:val")
        outlines.append(int(level[0]) if level else None)
    check("章节·大纲级别", expected_outline, outlines, outlines == expected_outline)

    actual_groups: list[list[int | None]] = []
    seen = set()
    groups_valid = True
    previous_id = None
    numbering = document.part.numbering_part.element
    for paragraph in paragraphs:
        if paragraph.style.name != LIST_STYLES[1]:
            previous_id = None
            continue
        ids = paragraph._p.xpath("./w:pPr/w:numPr/w:numId/@w:val")
        levels = paragraph._p.xpath("./w:pPr/w:numPr/w:ilvl/@w:val")
        if not ids or levels != ["0"]:
            groups_valid = False
            continue
        num_id = int(ids[0])
        if num_id != previous_id:
            if num_id in seen:
                groups_valid = False
            seen.add(num_id)
            starts = numbering.xpath(
                f"./w:num[@w:numId='{num_id}']/w:lvlOverride[@w:ilvl='0']/w:startOverride/@w:val",
            )
            actual_groups.append([int(starts[0]) if len(starts) == 1 else None, 0])
            previous_id = num_id
        actual_groups[-1][1] += 1
    check("列表·各组首号与项数", expected_groups, actual_groups, groups_valid and actual_groups == expected_groups)


def verify_document(path: str, spec: dict, parts: tuple | None = None) -> dict:
    """重新打开生成的文件，逐项核对规格是否真的写进去了。"""
    checks: list[dict] = []

    def check(name: str, expected: Any, actual: Any, ok: bool) -> None:
        checks.append({"name": name, "expected": expected, "actual": actual, "ok": bool(ok)})

    document = Document(path)
    section = document.sections[0]
    page = spec.get("page", {})

    def mm(value) -> float | None:
        return None if value is None else round(value.mm, 1)

    for key, attr, label in (
        ("marginTopMm", "top_margin", "页边距·上"),
        ("marginBottomMm", "bottom_margin", "页边距·下"),
        ("marginLeftMm", "left_margin", "页边距·左"),
        ("marginRightMm", "right_margin", "页边距·右"),
    ):
        if page.get(key) is None:
            continue
        actual = mm(getattr(section, attr))
        check(f"{label}(mm)", page[key], actual, _close(actual, page[key]))

    paragraphs = [p for p in document.paragraphs if p.text.strip() != ""]
    body = spec["body"]

    # 新文件显式标记文档标题。旧文件保留原有的首段判断。
    if TITLE_STYLE in document.styles:
        title_paragraph = next((paragraph for paragraph in paragraphs if paragraph.style.name == TITLE_STYLE), None)
    else:
        title_paragraph = paragraphs[0] if paragraphs else None
    if title_paragraph is not None and spec.get("title"):
        title_spec = spec["title"]
        alignment = title_paragraph.paragraph_format.alignment
        check(
            "标题·居中对齐",
            "CENTER",
            str(alignment),
            alignment is not None and "CENTER" in str(alignment),
        )
        runs = [r for r in title_paragraph.runs if r.text.strip() != ""]
        if runs:
            size = runs[0].font.size
            actual_pt = None if size is None else round(size.pt, 2)
            check("标题·字号(pt)", title_spec.get("sizePt"), actual_pt, _close(actual_pt, title_spec.get("sizePt")))
            check("标题·中文字体", title_spec.get("fontEastAsia"), east_asia_font_of(runs[0]), east_asia_font_of(runs[0]) == title_spec.get("fontEastAsia"))

    # 新文件通过段落样式识别正文，避免把同样使用正文字体的列表或标题当作正文。
    # 旧文件没有此样式，仍可按字体取样。
    body_paragraphs = [paragraph for paragraph in paragraphs if paragraph is not title_paragraph]
    body_font = body.get("fontEastAsia")
    font_histogram: dict[str, int] = {}
    legacy_samples = []
    for paragraph in body_paragraphs:
        run = next((r for r in paragraph.runs if r.text.strip()), None)
        font = east_asia_font_of(run) if run is not None else None
        if font:
            font_histogram[font] = font_histogram.get(font, 0) + 1
        if font == body_font:
            legacy_samples.append(paragraph)

    tracked = BODY_STYLE in document.styles
    if tracked:
        body_samples = [p for p in body_paragraphs if p.style.name == BODY_STYLE]
        list_samples = [p for p in body_paragraphs if p.style.name in LIST_STYLES]
    else:
        body_samples = legacy_samples
        list_samples = []

    samples = body_samples or list_samples
    if not tracked or samples:
        matching = sum(east_asia_font_of(next(r for r in p.runs if r.text.strip())) == body_font for p in samples)
        check("正文段落数(使用正文字体)", ">=1", matching, matching >= 1)
    sample = samples[0] if samples else None
    if sample is not None:
        runs = [r for r in sample.runs if r.text.strip() != ""]
        size = runs[0].font.size
        actual_pt = None if size is None else round(size.pt, 2)
        check("正文·字号(pt)", body.get("sizePt"), actual_pt, _close(actual_pt, body.get("sizePt")))
        check(
            "正文·中文字体",
            body_font,
            east_asia_font_of(runs[0]),
            east_asia_font_of(runs[0]) == body_font,
        )

        fmt = sample.paragraph_format
        spacing = fmt.line_spacing
        if body.get("lineRule") == "exact" and body.get("lineSpacingPt"):
            actual_pt = None if spacing is None else round(spacing.pt, 2)
            check("正文·行距(pt)", body.get("lineSpacingPt"), actual_pt, _close(actual_pt, body.get("lineSpacingPt")))
            rule = str(fmt.line_spacing_rule)
            check("正文·行距规则", "EXACTLY", rule, "EXACTLY" in rule)
        elif body.get("lineSpacingMultiple"):
            actual = None if spacing is None else round(float(spacing), 3)
            check("正文·行距倍数", body.get("lineSpacingMultiple"), actual, _close(actual, body.get("lineSpacingMultiple"), 0.05))

    # 首行缩进（按字符）
    if body_samples and body.get("firstLineIndentChars"):
        ppr = sample._p.find(qn("w:pPr"))
        ind = None if ppr is None else ppr.find(qn("w:ind"))
        chars = None if ind is None else ind.get(qn("w:firstLineChars"))
        expected = str(int(float(body["firstLineIndentChars"]) * 100))
        check("正文·首行缩进(字符×100)", expected, chars, chars == expected)

    if parts is not None:
        check_structure(document, parts, check)
    failed = [item for item in checks if not item["ok"]]
    return {
        "passed": len(failed) == 0,
        "checks": checks,
        "failed": len(failed),
        "total": len(checks),
        "fontHistogram": font_histogram,
    }


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def main() -> None:
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "missing-job-file"}, ensure_ascii=False))
        return

    with open(sys.argv[1], "r", encoding="utf-8") as handle:
        job = json.load(handle)

    mode = job.get("mode", "generate")
    spec = job.get("spec") or {}
    out_path = job.get("outPath") or ""

    if mode == "inspect":
        report = verify_document(job["content"], spec)
        print(json.dumps({"ok": True, "verification": report}, ensure_ascii=False))
        return

    if mode == "verify":
        parts = document_parts(job["content"], job.get("title")) if "content" in job else None
        report = verify_document(out_path, spec, parts)
        print(json.dumps({"ok": report["passed"], "verification": report}, ensure_ascii=False))
        return

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    content = job.get("content", "")
    title = job.get("title")
    document = build_document(content, spec, title)
    document.save(out_path)

    report = verify_document(out_path, spec, document_parts(content, title))
    warnings: list[str] = []
    if not report["passed"]:
        warnings.append("生成后的回读校验未全部通过，详见 checks。")
    warnings.append(
        "校验核对的是写入文件里的字体名称、字号与行距；实际渲染效果取决于查看文档的机器是否安装了这些字体。"
    )

    print(
        json.dumps(
            {
                "ok": report["passed"],
                "file": out_path,
                "bytes": os.path.getsize(out_path),
                "specId": job.get("specId"),
                "verification": report,
                "warnings": warnings,
                "python-docx": getattr(docx, "__version__", "unknown"),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
