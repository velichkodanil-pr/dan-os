"""r17a: fitness_activities + fitness columns on health_daily

Idempotent: safe on prod, on a fresh DB and on a replay after a partial apply.

Revision ID: f8a9b0c1d2e3
Revises: e7f8a9b0c1d2
Create Date: 2026-12-20
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = 'f8a9b0c1d2e3'
down_revision = 'e7f8a9b0c1d2'
branch_labels = None
depends_on = None

DAILY_COLS = (
    ("weight_kg", sa.Float(), None),
    ("vo2max", sa.Float(), None),
    ("load_acute", sa.Integer(), None),
    ("load_chronic", sa.Integer(), None),
    ("train_status", sa.String(length=32), sa.text("''")),
)
INT_COLS = ("duration_sec", "distance_m", "avg_hr", "max_hr", "calories",
            "train_load", "elev_gain_m")


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("health_daily")}
    for name, typ, default in DAILY_COLS:
        if name not in have:
            if default is None:
                op.add_column("health_daily", sa.Column(name, typ, nullable=True))
            else:
                op.add_column("health_daily", sa.Column(name, typ, nullable=False,
                                                        server_default=default))
    if "fitness_activities" not in set(insp.get_table_names()):
        op.create_table(
            "fitness_activities",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("domain", sa.String(length=32), nullable=False,
                      server_default=sa.text("'personal'")),
            sa.Column("garmin_id", sa.BigInteger(), nullable=False),
            sa.Column("day", sa.Date(), nullable=False),
            sa.Column("start_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("sport", sa.String(length=48), nullable=False,
                      server_default=sa.text("''")),
            *[sa.Column(c, sa.Integer(), nullable=True) for c in INT_COLS],
            sa.Column("aerobic_te", sa.Float(), nullable=True),
            sa.Column("anaerobic_te", sa.Float(), nullable=True),
            sa.Column("zone_sec", JSONB(), nullable=True),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("user_id", "garmin_id",
                                name="uq_fitness_activities_user_gid"),
            sa.CheckConstraint("domain IN ('personal','travelon','tech')",
                               name="ck_fitness_activities_domain"),
        )
    insp = sa.inspect(op.get_bind())
    idx = {i["name"] for i in insp.get_indexes("fitness_activities")}
    if "ix_fitness_activities_user_day" not in idx:
        op.create_index("ix_fitness_activities_user_day", "fitness_activities",
                        ["user_id", "day"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "fitness_activities" in set(insp.get_table_names()):
        op.drop_table("fitness_activities")
    have = {c["name"] for c in insp.get_columns("health_daily")}
    for name, _, _ in DAILY_COLS:
        if name in have:
            op.drop_column("health_daily", name)
