"""investigations.date_from / date_to: optional review-date window per card

Lets a card be saved as "these sources, but only reviews posted between
two dates", so the same collected reviews can be looked at period by
period. NULL/NULL keeps the original behaviour (every review).

Idempotent: skips work that's already been done.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "0026_investigation_period"
down_revision = "0025_category_reason_cards"
branch_labels = None
depends_on = None

_COLUMNS = ("date_from", "date_to")


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "investigations" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("investigations")}
    for name in _COLUMNS:
        if name in cols:
            continue
        op.add_column("investigations", sa.Column(name, sa.Date(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "investigations" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("investigations")}
    for name in _COLUMNS:
        if name in cols:
            op.drop_column("investigations", name)
