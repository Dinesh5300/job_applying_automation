"""phase 3 portals, scout cursors, and eval cases

Seeds the approved public read-only source portals (Greenhouse, Lever, Ashby,
company careers JSON-LD) with explicit portal_policies entries (all
auto_submit_allowed=false), creates the per-target ``scout_cursors`` table for
ETag/Last-Modified conditional fetches, and seeds deterministic scoring,
jd_parse, and dedup eval cases.

Revision ID: 0003_phase3_portals_eval_seed
Revises: 0002_phase2_seed_metadata
Create Date: 2027-01-02 12:00:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0003_phase3_portals_eval_seed"
down_revision: str | None = "0002_phase2_seed_metadata"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROBOTS_CHECKED_AT = "2027-01-02T00:00:00+00:00"

PORTALS: tuple[dict[str, Any], ...] = (
    {
        "name": "Greenhouse (public job boards)",
        "slug": "greenhouse",
        "category": "friendly_ats",
        "base_url": "https://boards-api.greenhouse.io",
        "adapter_name": "greenhouse",
        "capability": "friendly_ats",
        "allowed_surfaces": [
            "https://boards-api.greenhouse.io/v1/boards/",
            "https://boards.greenhouse.io/",
            "https://job-boards.greenhouse.io/",
        ],
        "rate_limit_per_hour": 60,
        "login_policy": "none",
    },
    {
        "name": "Lever (public job boards)",
        "slug": "lever",
        "category": "friendly_ats",
        "base_url": "https://api.lever.co",
        "adapter_name": "lever",
        "capability": "friendly_ats",
        "allowed_surfaces": [
            "https://api.lever.co/v0/postings/",
            "https://jobs.lever.co/",
        ],
        "rate_limit_per_hour": 60,
        "login_policy": "none",
    },
    {
        "name": "Ashby (public job boards)",
        "slug": "ashby",
        "category": "friendly_ats",
        "base_url": "https://api.ashbyhq.com",
        "adapter_name": "ashby",
        "capability": "friendly_ats",
        "allowed_surfaces": [
            "https://api.ashbyhq.com/posting-api/job-board/",
            "https://jobs.ashbyhq.com/",
        ],
        "rate_limit_per_hour": 60,
        "login_policy": "none",
    },
    {
        "name": "Company Careers JSON-LD (public pages)",
        "slug": "careers",
        "category": "gated",
        "base_url": "https://company.example/careers",
        "adapter_name": "careers",
        "capability": "gated",
        "allowed_surfaces": ["https://"],
        "rate_limit_per_hour": 30,
        "login_policy": "human_only",
    },
)

EVAL_CASES: tuple[dict[str, Any], ...] = (
    {
        "name": "scoring_tier1_robotics_intern_bengaluru",
        "kind": "scoring",
        "input": {
            "title": "Robotics Software Intern",
            "company": "Acme Robotics",
            "location": "Bengaluru, India",
            "remote": False,
            "description": "Work on ROS 2, SLAM and Nav2 for mobile robots.",
            "posted_at": "2027-01-01T12:00:00+00:00",
            "first_seen_at": "2027-01-01T12:00:00+00:00",
            "posted_at_uncertain": False,
            "role_type": "internship",
            "compensation": {"pay_type": "undisclosed", "role_type": "internship"},
            "portal_capability": "friendly_ats",
            "is_company_direct": False,
            "has_captcha": False,
            "now": "2027-01-01T12:00:00+00:00",
        },
        "expected": {
            "total": "87.5",
            "hard_rejected": False,
            "domain_tier": "robotics_autonomy_control",
            "tailor_eligible": True,
            "alert_required": True,
            "auto_submit_eligible": True,
        },
    },
    {
        "name": "scoring_tier2_embedded_fulltime_newgrad",
        "kind": "scoring",
        "input": {
            "title": "Embedded Firmware Engineer (New Grad)",
            "company": "Acme Embedded",
            "location": "Pune, India",
            "remote": False,
            "description": "C/C++ firmware for STM32 microcontrollers and CAN bus.",
            "posted_at": "2027-01-01T12:00:00+00:00",
            "first_seen_at": "2027-01-01T12:00:00+00:00",
            "posted_at_uncertain": False,
            "role_type": "full_time",
            "compensation": {
                "pay_type": "fixed",
                "pay_min": "1200000",
                "pay_max": "1200000",
                "pay_currency": "INR",
                "pay_period": "year",
                "pay_confidence": "1.0",
                "role_type": "full_time",
            },
            "portal_capability": "friendly_ats",
            "is_company_direct": False,
            "has_captcha": False,
            "now": "2027-01-01T12:00:00+00:00",
        },
        "expected": {
            "total": "89.23",
            "hard_rejected": False,
            "domain_tier": "embedded_firmware_linux",
            "tailor_eligible": True,
            "alert_required": True,
            "auto_submit_eligible": True,
        },
    },
    {
        "name": "scoring_tier3_edge_ai_outside_india_gated",
        "kind": "scoring",
        "input": {
            "title": "Computer Vision Intern",
            "company": "Acme Vision",
            "location": "San Francisco, USA",
            "remote": False,
            "description": "OpenCV and TinyML on edge devices.",
            "posted_at": "2027-01-01T12:00:00+00:00",
            "first_seen_at": "2027-01-01T12:00:00+00:00",
            "posted_at_uncertain": False,
            "role_type": "internship",
            "compensation": {"pay_type": "undisclosed", "role_type": "internship"},
            "portal_capability": "gated",
            "is_company_direct": False,
            "has_captcha": False,
            "now": "2027-01-01T12:00:00+00:00",
        },
        "expected": {
            "total": "61.58",
            "hard_rejected": False,
            "domain_tier": "edge_ai_cv_simulation",
            "tailor_eligible": True,
            "alert_required": False,
            "auto_submit_eligible": False,
        },
    },
    {
        "name": "scoring_hard_reject_sales",
        "kind": "scoring",
        "input": {
            "title": "Sales Development Representative",
            "company": "Acme Robotics",
            "location": "Bengaluru, India",
            "remote": False,
            "description": "Sell robotics solutions to enterprise customers.",
            "posted_at": "2027-01-01T12:00:00+00:00",
            "first_seen_at": "2027-01-01T12:00:00+00:00",
            "posted_at_uncertain": False,
            "role_type": "full_time",
            "compensation": {
                "pay_type": "fixed",
                "pay_min": "1500000",
                "pay_max": "1500000",
                "pay_currency": "INR",
                "pay_period": "year",
                "pay_confidence": "1.0",
                "role_type": "full_time",
            },
            "portal_capability": "friendly_ats",
            "is_company_direct": False,
            "has_captcha": False,
            "now": "2027-01-01T12:00:00+00:00",
        },
        "expected": {
            "total": "0",
            "hard_rejected": True,
            "domain_tier": "unrelated",
            "tailor_eligible": False,
            "alert_required": False,
            "auto_submit_eligible": False,
        },
    },
    {
        "name": "scoring_stipend_monthly_not_compared_to_lpa",
        "kind": "scoring",
        "input": {
            "title": "Embedded Firmware Intern",
            "company": "Acme Embedded",
            "location": "Bengaluru, India",
            "remote": False,
            "description": "Firmware intern for ESP32 and STM32 boards.",
            "posted_at": "2027-01-01T12:00:00+00:00",
            "first_seen_at": "2027-01-01T12:00:00+00:00",
            "posted_at_uncertain": False,
            "role_type": "internship",
            "compensation": {
                "pay_type": "fixed",
                "pay_min": "15000",
                "pay_max": "15000",
                "pay_currency": "INR",
                "pay_period": "month",
                "pay_confidence": "1.0",
                "role_type": "internship",
            },
            "portal_capability": "friendly_ats",
            "is_company_direct": False,
            "has_captcha": False,
            "now": "2027-01-01T12:00:00+00:00",
        },
        "expected": {
            "total": "87",
            "hard_rejected": False,
            "domain_tier": "embedded_firmware_linux",
            "tailor_eligible": True,
            "alert_required": True,
            "auto_submit_eligible": True,
        },
    },
    {
        "name": "jd_parse_lpa_range",
        "kind": "jd_parse",
        "input": {"raw_text": "CTC: 8 - 12 LPA (fixed)"},
        "expected": {
            "pay_min": "800000",
            "pay_max": "1200000",
            "pay_currency": "INR",
            "pay_period": "year",
            "pay_type": "fixed",
        },
    },
    {
        "name": "jd_parse_stipend_monthly",
        "kind": "jd_parse",
        "input": {"raw_text": "Stipend: ₹15,000 per month"},
        "expected": {
            "pay_min": "15000",
            "pay_max": "15000",
            "pay_currency": "INR",
            "pay_period": "month",
            "pay_type": "fixed",
        },
    },
    {
        "name": "jd_parse_undisclosed",
        "kind": "jd_parse",
        "input": {"raw_text": "Salary: Competitive"},
        "expected": {
            "pay_min": None,
            "pay_max": None,
            "pay_currency": None,
            "pay_period": None,
            "pay_type": "undisclosed",
        },
    },
    {
        "name": "dedup_exact_url_tracking_params",
        "kind": "dedup",
        "input": {
            "candidate": {
                "canonical_url": "https://boards.greenhouse.io/acme/jobs/1?utm_source=newsletter",
                "company": "Acme Robotics",
                "role_title": "Robotics Software Intern",
                "location": "Bengaluru",
                "posted_at": "2027-01-01",
            },
            "existing": [
                {
                    "canonical_url": "https://boards.greenhouse.io/acme/jobs/1/",
                    "company": "Acme Robotics",
                    "role_title": "Robotics Software Intern",
                    "location": "Bengaluru",
                    "posted_at": "2027-01-01",
                }
            ],
        },
        "expected": {"outcome": "exact_duplicate", "blocking": True},
    },
    {
        "name": "dedup_fuzzy_title_similarity",
        "kind": "dedup",
        "input": {
            "candidate": {
                "canonical_url": "https://boards.greenhouse.io/acme/jobs/2",
                "company": "Acme Robotics",
                "role_title": "Robotics Software Intern 2027",
                "location": "Bengaluru, India",
                "posted_at": "2027-01-01",
            },
            "existing": [
                {
                    "canonical_url": "https://boards.greenhouse.io/acme/jobs/1",
                    "company": "Acme Robotics",
                    "role_title": "Robotics Software Intern",
                    "location": "Bengaluru, India",
                    "posted_at": "2027-01-01",
                }
            ],
        },
        "expected": {"outcome": "fuzzy_review", "blocking": True},
    },
    {
        "name": "dedup_unique_distinct_listing",
        "kind": "dedup",
        "input": {
            "candidate": {
                "canonical_url": "https://jobs.lever.co/other/abc",
                "company": "Other Robotics",
                "role_title": "Embedded Firmware Intern",
                "location": "Bengaluru",
                "posted_at": "2027-01-01",
            },
            "existing": [
                {
                    "canonical_url": "https://boards.greenhouse.io/acme/jobs/1",
                    "company": "Acme Robotics",
                    "role_title": "Robotics Software Intern",
                    "location": "Bengaluru",
                    "posted_at": "2027-01-01",
                }
            ],
        },
        "expected": {"outcome": "unique", "blocking": False},
    },
)


def upgrade() -> None:
    op.create_table(
        "scout_cursors",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("target_key", sa.Text(), nullable=False),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("portal_id", sa.BigInteger(), nullable=True),
        sa.Column("etag", sa.Text(), nullable=True),
        sa.Column("last_modified", sa.Text(), nullable=True),
        sa.Column("last_http_status", sa.Integer(), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_success_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column(
            "consecutive_failures", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "platform IN ('greenhouse', 'lever', 'ashby', 'careers')",
            name=op.f("ck_scout_cursors_platform_valid"),
        ),
        sa.CheckConstraint(
            "consecutive_failures >= 0",
            name=op.f("ck_scout_cursors_consecutive_failures_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["portal_id"],
            ["portals.id"],
            name=op.f("fk_scout_cursors_portal_id_portals"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scout_cursors")),
        sa.UniqueConstraint("target_key", name=op.f("uq_scout_cursors_target_key")),
    )
    op.create_index("ix_scout_cursors_portal_id", "scout_cursors", ["portal_id"], unique=False)
    op.create_index(
        "ix_scout_cursors_last_checked_at", "scout_cursors", ["last_checked_at"], unique=False
    )

    bind = op.get_bind()
    for portal in PORTALS:
        bind.execute(
            sa.text(
                """
                INSERT INTO portals
                    (name, slug, category, base_url, adapter_name, enabled)
                VALUES
                    (:name, :slug, :category, :base_url, :adapter_name, true)
                ON CONFLICT (slug) DO NOTHING
                """
            ),
            {
                "name": portal["name"],
                "slug": portal["slug"],
                "category": portal["category"],
                "base_url": portal["base_url"],
                "adapter_name": portal["adapter_name"],
            },
        )
        bind.execute(
            sa.text(
                """
                INSERT INTO portal_policies
                    (portal_id, capability, allowed_surfaces, robots_txt_checked,
                     robots_txt_checked_at, rate_limit_per_hour, login_policy,
                     auto_submit_allowed, captcha_allowed, canary_enabled)
                SELECT
                    id, :capability, CAST(:allowed_surfaces AS jsonb), true,
                    CAST(:robots_checked_at AS timestamptz), :rate_limit_per_hour,
                    :login_policy, false, false, false
                FROM portals
                WHERE slug = :slug
                ON CONFLICT (portal_id) DO NOTHING
                """
            ),
            {
                "slug": portal["slug"],
                "capability": portal["capability"],
                "allowed_surfaces": json.dumps(portal["allowed_surfaces"]),
                "robots_checked_at": ROBOTS_CHECKED_AT,
                "rate_limit_per_hour": portal["rate_limit_per_hour"],
                "login_policy": portal["login_policy"],
            },
        )

    for case in EVAL_CASES:
        bind.execute(
            sa.text(
                """
                INSERT INTO eval_cases (name, kind, input, expected, active)
                VALUES (:name, :kind, CAST(:input AS jsonb), CAST(:expected AS jsonb), true)
                ON CONFLICT (name) DO NOTHING
                """
            ),
            {
                "name": case["name"],
                "kind": case["kind"],
                "input": json.dumps(case["input"]),
                "expected": json.dumps(case["expected"]),
            },
        )


def downgrade() -> None:
    bind = op.get_bind()
    case_names = [case["name"] for case in EVAL_CASES]
    bind.execute(sa.text("DELETE FROM eval_cases WHERE name = ANY(:names)"), {"names": case_names})
    portal_slugs = [portal["slug"] for portal in PORTALS]
    bind.execute(
        sa.text(
            "DELETE FROM portal_policies WHERE portal_id IN "
            "(SELECT id FROM portals WHERE slug = ANY(:slugs))"
        ),
        {"slugs": portal_slugs},
    )
    bind.execute(sa.text("DELETE FROM portals WHERE slug = ANY(:slugs)"), {"slugs": portal_slugs})

    op.drop_index("ix_scout_cursors_last_checked_at", table_name="scout_cursors")
    op.drop_index("ix_scout_cursors_portal_id", table_name="scout_cursors")
    op.drop_table("scout_cursors")
