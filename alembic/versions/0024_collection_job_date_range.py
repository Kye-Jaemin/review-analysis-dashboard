"""collection_jobs.from_date / to_date: optional date-range scope for a run

Lets a collection run be scoped to a specific posted_at window (e.g.
"only reviews from 2024-Q1") instead of always pulling just the newest
max_count items. Each collector best-effort filters/paginates by this
range (see app/services/collectors) — NULL/NULL means the original,
unfiltered "newest N" behaviour.

Idempotent: skips work that's already been done.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "0024_collection_job_date_range"
down_revision = "0023_vendor_category_alias"
branch_labels = None
depends_on = None

_COLUMNS = ("from_date", "to_date")


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "collection_jobs" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("collection_jobs")}
    for name in _COLUMNS:
        if name in cols:
            continue
        op.add_column(
            "collection_jobs",
            sa.Column(name, sa.Date(), nullable=True),
        )


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "collection_jobs" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("collection_jobs")}
    for name in _COLUMNS:
        if name in cols:
            op.drop_column("collection_jobs", name)
