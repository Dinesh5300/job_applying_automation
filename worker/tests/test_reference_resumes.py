"""Unit tests for markdown reference resume parsing and ATS PDF rendering."""

from __future__ import annotations

from pathlib import Path

import pytest
from pypdf import PdfReader

from app.services.reference_resumes import (
    HEADINGS,
    ReferenceResumeError,
    parse_reference_resume,
    render_reference_resume,
    render_reference_resume_pdf,
)
from app.services.resume_pdf import inspect_resume_pdf


def _resume_markdown(
    *,
    name: str = "DINESH A (Dinesh Athiyannan)",
    tagline: str = "Robotics Software & Autonomy | Embedded Systems | Edge AI",
    location: str = (
        "Komarapalayam, Salem, Tamil Nadu, India "
        "(Open to Relocation Anywhere in India - Bengaluru Preferred)"
    ),
    contact: str = (
        "+91 8825828926 | dinesh143code@gmail.com | linkedin.com/in/dinesh-a-dev | "
        "github.com/Dinesh5300 | dineshathiyannan.dev"
    ),
    extra_bullets: int = 0,
) -> str:
    project_bullets = "\n".join(
        f"- Built embedded prototype number {index} with ESP32, I2C sensors, and "
        f"bench-verified firmware measurements across 3 test scenarios, then documented "
        f"pin mappings, calibration steps, and failure recovery for the hardware bring-up "
        f"checklist used by the 8-member team."
        for index in range(extra_bullets)
    )
    if project_bullets:
        project_bullets = "\n" + project_bullets
    return f"""{name}
{tagline}
{location}
{contact}

PROFILE SUMMARY
Final-year B.E. Electrical & Electronics Engineering student (Expected 2027) targeting
Robotics Software, Autonomy, and Embedded Systems internships in Bengaluru.

TECHNICAL SKILLS
Languages & Core CS: C, C++ (OOP, Pointers, STL Fundamentals), Python (simulation, CV & CLI)
Active Upskilling / Roadmap (In Progress - Not Yet Project-Proven): ROS 2, Gazebo, Nav2

EXPERIENCE
Director, Technology & Product Development - NXRA INSIGHTS Pvt Ltd | Mar 2025 - May 2026
- Owned the complete hardware function for embedded, IoT, and automation builds.

SELECTED PROJECTS
Web-Controlled 4-DOF Robotic Arm | ESP32, C/C++, 4x SG90 Servos
- Built a wireless 4-axis manipulator served from an ESP32 Wi-Fi access point.{project_bullets}

EDUCATION
B.E. Electrical and Electronics Engineering - Excel Engineering College (Autonomous) | Expected 2027

CERTIFICATIONS & TRAINING
- Workshops: Arduino Robotics, IoT & Raspberry Pi, AI & ML.

ACHIEVEMENTS & LEADERSHIP
- Smart Helmet MVP shortlisted at a national-level hardware innovation competition.
"""


def test_parse_reference_resume_requires_standard_layout() -> None:
    resume = parse_reference_resume(_resume_markdown())
    assert resume.candidate_name == "DINESH A (Dinesh Athiyannan)"
    assert resume.headings == HEADINGS
    assert "CERTIFICATIONS & TRAINING" in resume.headings

    with pytest.raises(ReferenceResumeError, match="empty"):
        parse_reference_resume("   \n")
    with pytest.raises(ReferenceResumeError, match="4 lines"):
        parse_reference_resume("Name\nTagline\n\nPROFILE SUMMARY\nBody")
    with pytest.raises(ReferenceResumeError, match="placeholder"):
        parse_reference_resume(
            _resume_markdown().replace("Python (simulation, CV & CLI)", "Python (confirm depth)")
        )
    with pytest.raises(ReferenceResumeError, match="placeholder"):
        parse_reference_resume(
            _resume_markdown().replace(
                "Owned the complete", "Owned (confirm upstream attribution) the complete"
            )
        )
    bad_heading = _resume_markdown().replace("SELECTED PROJECTS", "PROJECTS")
    with pytest.raises(ReferenceResumeError, match="non-standard section heading"):
        parse_reference_resume(bad_heading)
    achievement_line = (
        "- Smart Helmet MVP shortlisted at a national-level hardware innovation competition."
    )
    missing = _resume_markdown().replace(
        f"ACHIEVEMENTS & LEADERSHIP\n{achievement_line}\n",
        "",
    )
    with pytest.raises(ReferenceResumeError, match="missing required section"):
        parse_reference_resume(missing)
    duplicate = _resume_markdown().replace(
        "EDUCATION\n", "EDUCATION\nB.E. duplicate line\n\nEDUCATION\n"
    )
    with pytest.raises(ReferenceResumeError, match="duplicate section"):
        parse_reference_resume(duplicate)


def test_render_reference_resume_is_one_page_ats_safe_and_deterministic(tmp_path: Path) -> None:
    output = tmp_path / "variant.pdf"
    rendered = render_reference_resume_pdf(_resume_markdown(), output)
    assert output.read_bytes() == rendered.pdf_bytes
    assert rendered.report.allowed is True
    assert rendered.report.page_count == 1
    assert rendered.report.fonts_embedded is True
    assert rendered.report.single_column is True
    assert rendered.report.headings_clean is True

    reader = PdfReader(str(output))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Dinesh Athiyannan" in text
    assert "dinesh143code@gmail.com" in text
    assert "+91 8825828926" in text
    assert "CERTIFICATIONS & TRAINING" in text

    rendered_again = render_reference_resume(parse_reference_resume(_resume_markdown()))
    assert rendered_again.pdf_bytes == rendered.pdf_bytes
    assert rendered_again.scale == rendered.scale

    report = inspect_resume_pdf(
        output,
        expected_headings=HEADINGS,
        expected_text_fragments=("dinesh143code@gmail.com", "+91 8825828926"),
    )
    assert report.allowed is True


def test_render_reference_resume_autofits_dense_content_to_one_page() -> None:
    dense = parse_reference_resume(_resume_markdown(extra_bullets=28))
    rendered = render_reference_resume(dense)
    assert rendered.report.allowed is True
    assert rendered.report.page_count == 1
    assert rendered.scale < 1.0
