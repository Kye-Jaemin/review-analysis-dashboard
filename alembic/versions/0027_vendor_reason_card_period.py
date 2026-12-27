"""vendor_reason_cards.period: the review-date window a saved analysis covers

/vendors can show a vendor for a period (a dashboard category holding only
period cards). A saved "why?" card made there has to stay apart from the
card for the same category over every review. NULL keeps the original
meaning (every review), so existing cards are untouched.

Idempotent: skips work that's already been done.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "0027_vendor_reason_card_period"
down_revision = "0026_investigation_period"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "vendor_reason_cards" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("vendor_reason_cards")}
    if "period" not in cols:
        op.add_column("vendor_reason_cards", sa.Column("period", sa.String(100), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "vendor_reason_cards" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("vendor_reason_cards")}
    if "period" in cols:
        op.drop_column("vendor_reason_cards", "period")
