"""Parse markdown reference resumes and render ATS-safe one-page PDFs.

The 10 base resume variants are authored as plain markdown (header lines, then
UPPERCASE section headings with body/bullet lines). This module parses that
format strictly, rejects unresolved confirmation placeholders, renders a
single-column PDF with embedded TrueType fonts, and auto-fits the typography
until the resume is exactly one page. The existing ATS inspector then verifies
page count, extractable text, embedded fonts, single-column layout, and clean
headings.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate

from app.services.resume_pdf import (
    RESUME_FONT_BOLD,
    RESUME_FONT_REGULAR,
    AtsPdfReport,
    inspect_resume_pdf,
    register_resume_fonts,
)

HEADINGS: tuple[str, ...] = (
    "PROFILE SUMMARY",
    "TECHNICAL SKILLS",
    "EXPERIENCE",
    "SELECTED PROJECTS",
    "EDUCATION",
    "CERTIFICATIONS & TRAINING",
    "ACHIEVEMENTS & LEADERSHIP",
)
_REQUIRED_HEADINGS = frozenset(HEADINGS)
_BOLD_ITEM_SECTIONS = frozenset({"EXPERIENCE", "SELECTED PROJECTS"})
_FORBIDDEN_SUBSTRINGS = (
    "confirm depth",
    "confirm upstream",
    "confirm_before_enable",
)
_AUTO_FIT_SCALES: tuple[float, ...] = tuple(
    round(1.0 - 0.025 * step, 3) for step in range(0, 17)
)  # 1.0 down to 0.6
_WHITESPACE_RE = re.compile(r"\s+")


class ReferenceResumeError(ValueError):
    """Raised when markdown resume content is malformed or fails ATS checks."""


@dataclass(frozen=True)
class ReferenceResume:
    candidate_name: str
    tagline: str
    location: str
    contact: str
    sections: tuple[tuple[str, tuple[str, ...]], ...]

    @property
    def headings(self) -> tuple[str, ...]:
        return tuple(heading for heading, _ in self.sections)

    def expected_text_fragments(self) -> tuple[str, ...]:
        fragments = [self.candidate_name, self.location, self.contact]
        fragments.extend(self.headings)
        return tuple(fragment for fragment in fragments if fragment.strip())


@dataclass(frozen=True)
class RenderedReferenceResume:
    resume: ReferenceResume
    pdf_bytes: bytes
    report: AtsPdfReport
    scale: float


def _clean(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def parse_reference_resume(markdown: str) -> ReferenceResume:
    """Parse the strict reference-resume markdown layout into sections."""
    if not isinstance(markdown, str) or not markdown.strip():
        raise ReferenceResumeError("resume markdown is empty")
    lowered = markdown.lower()
    for placeholder in _FORBIDDEN_SUBSTRINGS:
        if placeholder in lowered:
            raise ReferenceResumeError(
                f"resume markdown contains unresolved placeholder: {placeholder!r}"
            )

    lines = [line.rstrip() for line in markdown.replace("\r\n", "\n").split("\n")]
    # Split into blank-line separated blocks; the header block is first.
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.strip():
            current.append(line.strip())
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    if not blocks:
        raise ReferenceResumeError("resume markdown is empty")

    header = blocks[0]
    if len(header) != 4:
        raise ReferenceResumeError(
            "resume header must contain exactly 4 lines: name, tagline, location, contact"
        )
    name, tagline, location, contact = (_clean(item) for item in header)
    for label, value in (
        ("candidate name", name),
        ("tagline", tagline),
        ("location", location),
        ("contact", contact),
    ):
        if not value:
            raise ReferenceResumeError(f"{label} line is blank")

    sections: list[tuple[str, tuple[str, ...]]] = []
    seen: set[str] = set()
    for block in blocks[1:]:
        heading = block[0].strip()
        if heading not in _REQUIRED_HEADINGS:
            raise ReferenceResumeError(f"unknown or non-standard section heading: {heading!r}")
        if heading in seen:
            raise ReferenceResumeError(f"duplicate section heading: {heading!r}")
        seen.add(heading)
        body = tuple(_clean(line) for line in block[1:] if line.strip())
        if not body:
            raise ReferenceResumeError(f"section {heading!r} has no content")
        sections.append((heading, body))

    missing = [heading for heading in HEADINGS if heading not in seen]
    if missing:
        raise ReferenceResumeError(f"missing required section headings: {', '.join(missing)}")
    # Preserve the canonical heading order regardless of source order.
    order = {heading: index for index, heading in enumerate(HEADINGS)}
    sections.sort(key=lambda item: order[item[0]])
    return ReferenceResume(
        candidate_name=name,
        tagline=tagline,
        location=location,
        contact=contact,
        sections=tuple(sections),
    )


def _styles(scale: float) -> dict[str, ParagraphStyle]:
    name_size = 15.6 * scale
    tagline_size = 9.5 * scale
    contact_size = 7.55 * scale
    heading_size = 9.3 * scale
    body_size = 8.3 * scale
    body_leading = max(8.6, 9.75 * scale)
    space_after = 0.55 * scale
    return {
        "name": ParagraphStyle(
            "ReferenceName",
            fontName=RESUME_FONT_BOLD,
            fontSize=name_size,
            leading=name_size * 1.16,
            spaceAfter=1.2 * scale,
        ),
        "tagline": ParagraphStyle(
            "ReferenceTagline",
            fontName=RESUME_FONT_BOLD,
            fontSize=tagline_size,
            leading=tagline_size * 1.2,
            spaceAfter=0.8 * scale,
        ),
        "contact": ParagraphStyle(
            "ReferenceContact",
            fontName=RESUME_FONT_REGULAR,
            fontSize=contact_size,
            leading=contact_size * 1.24,
            spaceAfter=1.0 * scale,
        ),
        "heading": ParagraphStyle(
            "ReferenceHeading",
            fontName=RESUME_FONT_BOLD,
            fontSize=heading_size,
            leading=heading_size * 1.2,
            spaceBefore=3.6 * scale,
            spaceAfter=1.0 * scale,
        ),
        "body": ParagraphStyle(
            "ReferenceBody",
            fontName=RESUME_FONT_REGULAR,
            fontSize=body_size,
            leading=body_leading,
            spaceAfter=space_after,
        ),
        "item": ParagraphStyle(
            "ReferenceItem",
            fontName=RESUME_FONT_BOLD,
            fontSize=body_size,
            leading=body_leading,
            spaceAfter=space_after,
        ),
        "bullet": ParagraphStyle(
            "ReferenceBullet",
            fontName=RESUME_FONT_REGULAR,
            fontSize=body_size,
            leading=body_leading,
            leftIndent=7.5 * scale,
            firstLineIndent=-7.5 * scale,
            spaceAfter=space_after,
        ),
    }


def _build_story(resume: ReferenceResume, styles: dict[str, ParagraphStyle]) -> list[Paragraph]:
    story: list[Paragraph] = [
        Paragraph(escape(resume.candidate_name), styles["name"]),
        Paragraph(escape(resume.tagline), styles["tagline"]),
        Paragraph(escape(resume.location), styles["contact"]),
        Paragraph(escape(resume.contact), styles["contact"]),
    ]
    for heading, body_lines in resume.sections:
        story.append(Paragraph(escape(heading), styles["heading"]))
        for line in body_lines:
            if line.startswith("- "):
                story.append(Paragraph(f"- {escape(line[2:].strip())}", styles["bullet"]))
            elif heading in _BOLD_ITEM_SECTIONS:
                story.append(Paragraph(escape(line), styles["item"]))
            else:
                story.append(Paragraph(escape(line), styles["body"]))
    return story


def _render_attempt(resume: ReferenceResume, scale: float) -> tuple[bytes, int]:
    """Render one attempt; return PDF bytes and the page count."""
    styles = _styles(scale)
    margin_x = (9.0 + 2.0 * scale) * mm
    margin_y = (7.5 + 1.5 * scale) * mm
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=margin_x,
        rightMargin=margin_x,
        topMargin=margin_y,
        bottomMargin=margin_y,
        title=f"{resume.candidate_name} - Resume",
        author=resume.candidate_name,
        subject="Candidate base resume",
        creator="Job_applying_auto",
    )
    # ReportLab's invariant mode pins timestamps and document IDs so re-rendering
    # the same markdown yields byte-identical PDFs (stable SHA-256 for storage).
    doc.invariant = 1
    doc.build(_build_story(resume, styles))
    return buffer.getvalue(), int(doc.page)


def render_reference_resume(
    resume: ReferenceResume,
    *,
    verify_ats: bool = True,
) -> RenderedReferenceResume:
    """Auto-fit and render a one-page PDF, verifying it with the ATS inspector."""
    register_resume_fonts()
    last_pages = 0
    for scale in _AUTO_FIT_SCALES:
        pdf_bytes, pages = _render_attempt(resume, scale)
        last_pages = pages
        if pages != 1:
            continue
        report = inspect_resume_pdf(
            io.BytesIO(pdf_bytes),
            expected_headings=resume.headings,
            expected_text_fragments=resume.expected_text_fragments(),
        )
        if verify_ats and not report.allowed:
            details = {
                "page_count": report.page_count,
                "text_extractable": report.text_extractable,
                "fonts_embedded": report.fonts_embedded,
                "single_column": report.single_column,
                "missing_headings": list(report.missing_headings),
                "missing_text_fragments": list(report.missing_text_fragments),
            }
            raise ReferenceResumeError(f"rendered resume failed ATS checks: {details}")
        return RenderedReferenceResume(
            resume=resume,
            pdf_bytes=pdf_bytes,
            report=report,
            scale=scale,
        )
    raise ReferenceResumeError(
        f"resume '{resume.candidate_name}' could not be fitted onto one page "
        f"(smallest attempt produced {last_pages} pages)"
    )


def render_reference_resume_pdf(markdown: str, output_path: Path) -> RenderedReferenceResume:
    """Parse markdown, render a verified one-page PDF, and write it to ``output_path``."""
    resume = parse_reference_resume(markdown)
    rendered = render_reference_resume(resume)
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(rendered.pdf_bytes)
    return rendered
