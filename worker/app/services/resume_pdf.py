"""ATS-friendly single-column resume PDF renderer + checker.

The renderer uses ReportLab with an embedded TrueType font (Bitstream Vera,
shipped with ReportLab) so text extraction and font embedding checks are
deterministic in CI and Docker. The checker verifies exact one page, text
extractability, embedded fonts, single-column layout, and clean headings.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO
from xml.sax.saxutils import escape

import reportlab
from pypdf import PdfReader
from pypdf.generic import ContentStream
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate

RESUME_FONT_REGULAR = "ResumeSans"
RESUME_FONT_BOLD = "ResumeSans-Bold"
_FONT_REGULAR = RESUME_FONT_REGULAR
_FONT_BOLD = RESUME_FONT_BOLD
_FONTS_REGISTERED = False
_WHITESPACE_RE = re.compile(r"\s+")
_TEXT_OPERATORS = (b"Tj", b"TJ", b"'", b'"')


@dataclass(frozen=True)
class ResumeDocument:
    candidate_name: str
    contact_line: str
    bullets: tuple[str, ...]
    education_lines: tuple[str, ...] = ()
    skill_lines: tuple[str, ...] = ()

    def expected_headings(self) -> tuple[str, ...]:
        headings = ["TAILORED HIGHLIGHTS"]
        if self.education_lines:
            headings.append("EDUCATION")
        if self.skill_lines:
            headings.append("VERIFIED SKILLS")
        return tuple(headings)


@dataclass(frozen=True)
class AtsPdfReport:
    page_count: int
    text_extractable: bool
    extracted_char_count: int
    fonts_embedded: bool
    fonts: tuple[dict[str, object], ...]
    single_column: bool
    headings_clean: bool
    missing_headings: tuple[str, ...]
    missing_text_fragments: tuple[str, ...]
    allowed: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "page_count": self.page_count,
            "text_extractable": self.text_extractable,
            "extracted_char_count": self.extracted_char_count,
            "fonts_embedded": self.fonts_embedded,
            "fonts": [dict(font) for font in self.fonts],
            "single_column": self.single_column,
            "headings_clean": self.headings_clean,
            "missing_headings": list(self.missing_headings),
            "missing_text_fragments": list(self.missing_text_fragments),
            "allowed": self.allowed,
        }


def _register_fonts() -> None:
    global _FONTS_REGISTERED
    if _FONTS_REGISTERED:
        return
    fonts_dir = Path(reportlab.__file__).parent / "fonts"
    pdfmetrics.registerFont(TTFont(_FONT_REGULAR, str(fonts_dir / "Vera.ttf")))
    pdfmetrics.registerFont(TTFont(_FONT_BOLD, str(fonts_dir / "VeraBd.ttf")))
    _FONTS_REGISTERED = True


def register_resume_fonts() -> None:
    """Register the embedded Bitstream Vera fonts used by resume PDFs."""
    _register_fonts()


def _normalize(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def render_resume_pdf(document: ResumeDocument, output_path: Path) -> Path:
    """Render a single-column resume PDF; caller validates it with AtsPdfReport."""
    register_resume_fonts()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    title_style = ParagraphStyle(
        "ResumeTitle",
        fontName=_FONT_BOLD,
        fontSize=16,
        leading=19,
        spaceAfter=2,
    )
    contact_style = ParagraphStyle(
        "ResumeContact",
        fontName=_FONT_REGULAR,
        fontSize=8.5,
        leading=11,
        spaceAfter=4,
    )
    heading_style = ParagraphStyle(
        "ResumeHeading",
        fontName=_FONT_BOLD,
        fontSize=10.5,
        leading=13,
        spaceBefore=7,
        spaceAfter=2,
    )
    body_style = ParagraphStyle(
        "ResumeBody",
        fontName=_FONT_REGULAR,
        fontSize=9.5,
        leading=12,
        spaceAfter=2,
    )
    bullet_style = ParagraphStyle(
        "ResumeBullet",
        fontName=_FONT_REGULAR,
        fontSize=9.5,
        leading=12,
        leftIndent=8,
        firstLineIndent=-8,
        spaceAfter=2.5,
    )

    story: list[Paragraph] = [
        Paragraph(escape(document.candidate_name), title_style),
    ]
    if document.contact_line.strip():
        story.append(Paragraph(escape(document.contact_line), contact_style))
    story.append(Paragraph("TAILORED HIGHLIGHTS", heading_style))
    for bullet in document.bullets:
        story.append(Paragraph(f"- {escape(bullet)}", bullet_style))
    if document.education_lines:
        story.append(Paragraph("EDUCATION", heading_style))
        for line in document.education_lines:
            story.append(Paragraph(escape(line), body_style))
    if document.skill_lines:
        story.append(Paragraph("VERIFIED SKILLS", heading_style))
        for line in document.skill_lines:
            story.append(Paragraph(escape(line), body_style))

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
        title=f"{document.candidate_name} - Resume",
        author=document.candidate_name,
        subject="Tailored application resume",
    )
    doc.build(story)
    return output_path


def _used_font_names(page: object, reader: PdfReader) -> set[str]:
    contents = page.get_contents()  # type: ignore[attr-defined]
    if contents is None:
        return set()
    try:
        stream = ContentStream(contents, reader)
    except Exception:
        return set()
    active: str | None = None
    used: set[str] = set()
    for operands, operator in stream.operations:
        if operator == b"Tf" and len(operands) >= 2:
            active = str(operands[0])
        elif operator in _TEXT_OPERATORS and active is not None:
            has_text = False
            for operand in operands:
                if isinstance(operand, (bytes, str)) and str(operand).strip():
                    has_text = True
                elif hasattr(operand, "__iter__") and not isinstance(operand, (bytes, str)):
                    try:
                        if any(str(item).strip() for item in operand):
                            has_text = True
                    except TypeError:
                        pass
            if has_text:
                used.add(active)
    return used


def _font_embedded(font_obj: object) -> bool:
    font = font_obj.get_object() if hasattr(font_obj, "get_object") else font_obj
    if not isinstance(font, dict):
        return False
    descriptor = font.get("/FontDescriptor")
    if descriptor is None and "/DescendantFonts" in font:
        descendants = font["/DescendantFonts"]
        if descendants:
            first = descendants[0]
            descendant = first.get_object() if hasattr(first, "get_object") else first
            if isinstance(descendant, dict):
                descriptor = descendant.get("/FontDescriptor")
    if descriptor is None:
        return False
    resolved = descriptor.get_object() if hasattr(descriptor, "get_object") else descriptor
    if not isinstance(resolved, dict):
        return False
    return any(key in resolved for key in ("/FontFile", "/FontFile2", "/FontFile3"))


def _x_positions(page: object, reader: PdfReader) -> list[float]:
    xs: list[float] = []

    def _visitor(text: str, cm: list[float], tm: list[float], _font: object, _size: object) -> None:
        if not text.strip():
            return
        x = tm[4] * cm[0] + tm[5] * cm[2] + cm[4]
        xs.append(float(x))

    try:
        page.extract_text(visitor_text=_visitor)  # type: ignore[attr-defined]
    except Exception:
        return []
    return xs


def inspect_resume_pdf(
    pdf_path: Path | str | BinaryIO,
    *,
    expected_headings: tuple[str, ...] = (),
    expected_text_fragments: tuple[str, ...] = (),
) -> AtsPdfReport:
    """Run ATS checks: pages, text extraction, embedded fonts, single column, headings."""
    source: Path | str | BinaryIO = str(pdf_path) if isinstance(pdf_path, Path) else pdf_path
    reader = PdfReader(source)
    pages = list(reader.pages)
    page_count = len(pages)
    text_parts: list[str] = []
    fonts_report: list[dict[str, object]] = []
    all_fonts_embedded = True
    single_column = True

    for page in pages:
        extracted = page.extract_text() or ""
        text_parts.append(extracted)
        page_width = float(page.mediabox.width)
        xs = _x_positions(page, reader)
        if xs and max(xs) > page_width * 0.55:
            single_column = False
        resources = page.get("/Resources")
        font_dict = resources.get("/Font") if resources is not None else None
        if font_dict is None:
            continue
        font_dict = font_dict.get_object() if hasattr(font_dict, "get_object") else font_dict
        used = _used_font_names(page, reader)
        for name in sorted(used):
            key = name if name.startswith("/") else f"/{name}"
            font_obj = font_dict.get(key)
            if font_obj is None:
                all_fonts_embedded = False
                fonts_report.append({"resource": key, "embedded": False})
                continue
            embedded = _font_embedded(font_obj)
            resolved = font_obj.get_object() if hasattr(font_obj, "get_object") else font_obj
            base_font = str(resolved.get("/BaseFont", "")) if isinstance(resolved, dict) else ""
            fonts_report.append({"resource": key, "base_font": base_font, "embedded": embedded})
            if not embedded:
                all_fonts_embedded = False

    extracted_text = "\n".join(text_parts)
    normalized_text = _normalize(extracted_text)
    lines = {line.strip() for line in extracted_text.splitlines() if line.strip()}
    missing_headings = tuple(
        heading
        for heading in expected_headings
        if heading not in lines and heading not in normalized_text
    )
    missing_fragments = tuple(
        fragment
        for fragment in expected_text_fragments
        if _normalize(fragment) not in normalized_text
    )
    text_extractable = bool(normalized_text) and bool(fonts_report)
    headings_clean = not missing_headings
    allowed = (
        page_count == 1
        and text_extractable
        and all_fonts_embedded
        and bool(fonts_report)
        and single_column
        and headings_clean
        and not missing_fragments
    )
    return AtsPdfReport(
        page_count=page_count,
        text_extractable=text_extractable,
        extracted_char_count=len(normalized_text),
        fonts_embedded=all_fonts_embedded,
        fonts=tuple(fonts_report),
        single_column=single_column,
        headings_clean=headings_clean,
        missing_headings=missing_headings,
        missing_text_fragments=missing_fragments,
        allowed=allowed,
    )
