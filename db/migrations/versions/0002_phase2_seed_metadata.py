"""phase 2 seed metadata: fact codes + base resume mapping/storage

Adds a stable ``code`` (F001...) to verified_facts and manifest/storage metadata
to base_resumes so the seeded facts and 10 reference resumes can be linked and
stored in object storage.

Revision ID: 0002_phase2_seed_metadata
Revises: 0001_initial_schema
Create Date: 2027-01-02 00:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002_phase2_seed_metadata"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("verified_facts", sa.Column("code", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_verified_facts_code_not_blank"),
        "verified_facts",
        "code IS NULL OR length(btrim(code)) > 0",
    )
    op.create_unique_constraint("uq_verified_facts_code", "verified_facts", ["code"])

    op.add_column("base_resumes", sa.Column("domain_tier", sa.Text(), nullable=True))
    op.add_column("base_resumes", sa.Column("job_type", sa.Text(), nullable=True))
    op.add_column(
        "base_resumes",
        sa.Column(
            "target_roles",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "base_resumes",
        sa.Column(
            "fact_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "base_resumes",
        sa.Column(
            "roadmap_fact_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.add_column(
        "base_resumes",
        sa.Column(
            "storage_backend",
            sa.Text(),
            server_default=sa.text("'local'"),
            nullable=False,
        ),
    )
    op.add_column("base_resumes", sa.Column("storage_key", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_base_resumes_storage_backend_valid"),
        "base_resumes",
        "storage_backend IN ('local', 's3')",
    )
    op.create_check_constraint(
        op.f("ck_base_resumes_job_type_valid"),
        "base_resumes",
        "job_type IS NULL OR job_type IN ('internship', 'new_grad', 'both')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_base_resumes_job_type_valid"), "base_resumes", type_="check")
    op.drop_constraint(op.f("ck_base_resumes_storage_backend_valid"), "base_resumes", type_="check")
    op.drop_column("base_resumes", "storage_key")
    op.drop_column("base_resumes", "storage_backend")
    op.drop_column("base_resumes", "roadmap_fact_codes")
    op.drop_column("base_resumes", "fact_codes")
    op.drop_column("base_resumes", "target_roles")
    op.drop_column("base_resumes", "job_type")
    op.drop_column("base_resumes", "domain_tier")

    op.drop_constraint("uq_verified_facts_code", "verified_facts", type_="unique")
    op.drop_constraint(op.f("ck_verified_facts_code_not_blank"), "verified_facts", type_="check")
    op.drop_column("verified_facts", "code")
