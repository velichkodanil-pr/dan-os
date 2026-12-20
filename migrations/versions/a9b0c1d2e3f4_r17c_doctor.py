"""r17c: lab_results + night SpO2 on health_daily

Idempotent: safe on prod, on a fresh DB and on a replay after a partial apply.

Revision ID: a9b0c1d2e3f4
Revises: f8a9b0c1d2e3
Create Date: 2026-12-20
"""
import sqlalchemy as sa
from alembic import op

revision = 'a9b0c1d2e3f4'
down_revision = 'f8a9b0c1d2e3'
branch_labels = None
depends_on = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("health_daily")}
    for name in ("spo2_avg", "spo2_low"):
        if name not in have:
            op.add_column("health_daily", sa.Column(name, sa.Integer(), nullable=True))
    if "lab_results" not in set(insp.get_table_names()):
        op.create_table(
            "lab_results",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("domain", sa.String(length=32), nullable=False,
                      server_default=sa.text("'personal'")),
            sa.Column("taken_on", sa.Date(), nullable=False),
            sa.Column("name", sa.String(length=80), nullable=False),
            sa.Column("value", sa.Float(), nullable=True),
            sa.Column("value_text", sa.String(length=80), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("unit", sa.String(length=32), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("ref_low", sa.Float(), nullable=True),
            sa.Column("ref_high", sa.Float(), nullable=True),
            sa.Column("flag", sa.String(length=4), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
            sa.UniqueConstraint("user_id", "taken_on", "name",
                                name="uq_lab_results_user_day_name"),
            sa.CheckConstraint("domain IN ('personal','travelon','tech')",
                               name="ck_lab_results_domain"),
        )
    insp = sa.inspect(op.get_bind())
    idx = {i["name"] for i in insp.get_indexes("lab_results")}
    if "ix_lab_results_user_name" not in idx:
        op.create_index("ix_lab_results_user_name", "lab_results", ["user_id", "name"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "lab_results" in set(insp.get_table_names()):
        op.drop_table("lab_results")
    have = {c["name"] for c in insp.get_columns("health_daily")}
    for name in ("spo2_avg", "spo2_low"):
        if name in have:
            op.drop_column("health_daily", name)
