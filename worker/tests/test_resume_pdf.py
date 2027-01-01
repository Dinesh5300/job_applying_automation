"""Unit tests for ATS resume PDF rendering + inspection (no DB, no network)."""

from __future__ import annotations

from pathlib import Path

import reportlab
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

from app.services.resume_pdf import (
    ResumeDocument,
    inspect_resume_pdf,
    render_resume_pdf,
)


def _sample_document() -> ResumeDocument:
    return ResumeDocument(
        candidate_name="Dinesh Athiyannan",
        contact_line="dinesh143code@gmail.com | https://github.com/Dinesh5300",
        bullets=(
            "Built ROS 2 Nav2 navigation stack for an autonomous robot.",
            "Wrote embedded C firmware for an STM32 robot controller using CAN and I2C.",
        ),
        education_lines=(
            "B.E. Electrical and Electronics Engineering, Excel Engineering College, 2027",
        ),
        skill_lines=("ROS 2, Embedded C",),
    )


def test_rendered_resume_is_one_page_extractable_and_embedded_fonts(tmp_path: Path) -> None:
    document = _sample_document()
    output = tmp_path / "resume.pdf"
    render_resume_pdf(document, output)
    assert output.is_file()
    assert output.read_bytes().startswith(b"%PDF")
    assert len(PdfReader(str(output)).pages) == 1

    report = inspect_resume_pdf(
        output,
        expected_headings=document.expected_headings(),
        expected_text_fragments=document.bullets,
    )
    assert report.allowed is True
    assert report.page_count == 1
    assert report.text_extractable is True
    assert report.fonts_embedded is True
    assert report.single_column is True
    assert report.headings_clean is True
    assert report.missing_headings == ()
    assert report.missing_text_fragments == ()
    assert report.fonts
    assert all(font["embedded"] is True for font in report.fonts)
    data = report.as_dict()
    assert data["allowed"] is True


def test_inspection_flags_multi_page_and_missing_fragment(tmp_path: Path) -> None:
    document = ResumeDocument(
        candidate_name="Dinesh Athiyannan",
        contact_line="dinesh143code@gmail.com",
        bullets=tuple(
            "Built autonomous robot navigation stack using embedded firmware." for _ in range(90)
        ),
        skill_lines=("ROS 2",),
    )
    output = tmp_path / "long.pdf"
    render_resume_pdf(document, output)
    report = inspect_resume_pdf(
        output,
        expected_headings=document.expected_headings(),
        expected_text_fragments=("This fragment is not in the resume",),
    )
    assert report.page_count > 1
    assert report.allowed is False
    assert report.missing_text_fragments == ("This fragment is not in the resume",)


def test_inspection_flags_missing_expected_heading(tmp_path: Path) -> None:
    document = _sample_document()
    output = tmp_path / "resume.pdf"
    render_resume_pdf(document, output)
    report = inspect_resume_pdf(
        output,
        expected_headings=("TAILORED HIGHLIGHTS", "MISSING HEADING"),
    )
    assert report.headings_clean is False
    assert report.missing_headings == ("MISSING HEADING",)
    assert report.allowed is False


def test_inspection_flags_non_embedded_font_and_right_column(tmp_path: Path) -> None:
    output = tmp_path / "standard_font.pdf"
    pdf = canvas.Canvas(str(output), pagesize=A4)
    pdf.setFont("Helvetica", 10)
    pdf.drawString(50, 780, "Single column ATS resume text")
    pdf.save()
    report = inspect_resume_pdf(output)
    assert report.fonts_embedded is False
    assert report.allowed is False

    fonts_dir = Path(reportlab.__file__).parent / "fonts"
    pdfmetrics.registerFont(TTFont("ProbeSans", str(fonts_dir / "Vera.ttf")))
    two_col = tmp_path / "two_column.pdf"
    pdf2 = canvas.Canvas(str(two_col), pagesize=A4)
    pdf2.setFont("ProbeSans", 10)
    pdf2.drawString(50, 780, "Left column resume text")
    pdf2.drawString(400, 780, "Right column resume text")
    pdf2.save()
    report2 = inspect_resume_pdf(two_col)
    assert report2.fonts_embedded is True
    assert report2.single_column is False
    assert report2.allowed is False
