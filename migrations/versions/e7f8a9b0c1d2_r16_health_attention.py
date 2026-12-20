"""r16: health_daily (Garmin + workload counts) and attention_events (the bus)

Idempotent: safe on prod, on a fresh DB and on a replay after a partial apply.

Revision ID: e7f8a9b0c1d2
Revises: d4e5f6a7b8c9
Create Date: 2026-12-20
"""
import sqlalchemy as sa
from alembic import op

revision = 'e7f8a9b0c1d2'
down_revision = 'd4e5f6a7b8c9'
branch_labels = None
depends_on = None

INT_COLS = ("sleep_sec", "deep_sec", "rem_sec", "awake_sec", "sleep_score", "bed_min",
            "wake_min", "hrv_night", "hrv_week", "hrv_low", "hrv_high", "readiness",
            "rhr", "bb_wake", "bb_high", "bb_low", "bb_charged", "bb_drained",
            "stress_avg", "stress_max", "stress_high_min", "steps", "intensity_min",
            "load_meetings", "load_meeting_min", "load_bookings", "load_msgs",
            "load_late_msgs", "load_alerts")


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())
    if "health_daily" not in tables:
        op.create_table(
            "health_daily",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("domain", sa.String(length=32), nullable=False,
                      server_default=sa.text("'personal'")),
            sa.Column("day", sa.Date(), nullable=False),
            *[sa.Column(c, sa.Integer(), nullable=True) for c in INT_COLS],
            sa.Column("hrv_status", sa.String(length=24), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("readiness_level", sa.String(length=24), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("load_at", sa.DateTime(timezone=True), nullable=True),
            sa.UniqueConstraint("user_id", "day", name="uq_health_daily_user_day"),
            sa.CheckConstraint("domain IN ('personal','travelon','tech')",
                               name="ck_health_daily_domain"),
        )
    if "attention_events" not in tables:
        op.create_table(
            "attention_events",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
            sa.Column("kind", sa.String(length=48), nullable=False),
            sa.Column("level", sa.Integer(), nullable=False),
            sa.Column("base_level", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(length=16), nullable=False),
            sa.Column("dedupe_key", sa.String(length=160), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("title", sa.String(length=200), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("chat_id", sa.BigInteger(), nullable=True),
            sa.Column("message_id", sa.BigInteger(), nullable=True),
            sa.Column("repeats", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("acked_at", sa.DateTime(timezone=True), nullable=True),
        )
    insp = sa.inspect(op.get_bind())
    have = {i["name"] for i in insp.get_indexes("attention_events")}
    if "ix_attention_events_at" not in have:
        op.create_index("ix_attention_events_at", "attention_events", ["at"])
    if "ix_attention_events_key" not in have:
        op.create_index("ix_attention_events_key", "attention_events", ["dedupe_key", "at"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())
    for t in ("attention_events", "health_daily"):
        if t in tables:
            op.drop_table(t)
