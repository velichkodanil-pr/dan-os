"""r19: mono_transactions (monobank operations, personal domain)

Idempotent: safe on prod, on a fresh DB and on a replay after a partial apply.

Revision ID: b0c1d2e3f4a5
Revises: a9b0c1d2e3f4
Create Date: 2026-12-21
"""
import sqlalchemy as sa
from alembic import op

revision = 'b0c1d2e3f4a5'
down_revision = 'a9b0c1d2e3f4'
branch_labels = None
depends_on = None

T = "mono_transactions"


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if T not in set(insp.get_table_names()):
        op.create_table(
            T,
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.BigInteger(), nullable=False),
            sa.Column("domain", sa.String(length=32), nullable=False,
                      server_default=sa.text("'personal'")),
            sa.Column("tx_id", sa.String(length=64), nullable=False),
            sa.Column("account_id", sa.String(length=64), nullable=False),
            sa.Column("at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("day", sa.Date(), nullable=False),
            sa.Column("amount", sa.BigInteger(), nullable=False),
            sa.Column("currency", sa.Integer(), nullable=False,
                      server_default=sa.text("980")),
            sa.Column("op_amount", sa.BigInteger(), nullable=True),
            sa.Column("op_currency", sa.Integer(), nullable=True),
            sa.Column("amount_uah", sa.BigInteger(), nullable=True),
            sa.Column("mcc", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("category", sa.String(length=24), nullable=False,
                      server_default=sa.text("'other'")),
            sa.Column("description", sa.String(length=300), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("counter_name", sa.String(length=200), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("comment", sa.String(length=200), nullable=False,
                      server_default=sa.text("''")),
            sa.Column("hold", sa.Boolean(), nullable=False,
                      server_default=sa.text("false")),
            sa.Column("cashback", sa.BigInteger(), nullable=False,
                      server_default=sa.text("0")),
            sa.Column("commission", sa.BigInteger(), nullable=False,
                      server_default=sa.text("0")),
            sa.Column("balance", sa.BigInteger(), nullable=True),
            sa.Column("source", sa.String(length=12), nullable=False,
                      server_default=sa.text("'statement'")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.text("now()")),
            sa.UniqueConstraint("user_id", "tx_id", name="uq_mono_transactions_user_tx"),
            sa.CheckConstraint("domain IN ('personal','travelon','tech')",
                               name="ck_mono_transactions_domain"),
        )
    insp = sa.inspect(op.get_bind())
    idx = {i["name"] for i in insp.get_indexes(T)}
    if "ix_mono_transactions_user_day" not in idx:
        op.create_index("ix_mono_transactions_user_day", T, ["user_id", "day"])
    if "ix_mono_transactions_user_at" not in idx:
        op.create_index("ix_mono_transactions_user_at", T, ["user_id", "at"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if T in set(insp.get_table_names()):
        op.drop_table(T)
