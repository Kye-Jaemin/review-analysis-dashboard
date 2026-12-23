"""category_reason_cards: saved like/dislike analyses for manual categories

Persists the dashboard's per-category "why?" extraction so reopening a
category doesn't cost another LLM call. One row per
(investigation, category, band); rows go away with their card or
category.

Idempotent: skips work that's already been done.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "0025_category_reason_cards"
down_revision = "0024_collection_job_date_range"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "category_reason_cards" in insp.get_table_names():
        return
    op.create_table(
        "category_reason_cards",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "investigation_id",
            sa.Integer(),
            sa.ForeignKey("investigations.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "category_id",
            sa.Integer(),
            sa.ForeignKey("categories.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("category_name", sa.String(length=800), nullable=False, server_default=""),
        sa.Column("band", sa.String(length=20), nullable=False),
        sa.Column("model_used", sa.String(length=100), nullable=True),
        sa.Column("sample_size", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("reasons", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index(
        "ix_category_reason_cards_investigation_id", "category_reason_cards", ["investigation_id"]
    )
    op.create_index(
        "ix_category_reason_cards_category_id", "category_reason_cards", ["category_id"]
    )


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "category_reason_cards" not in insp.get_table_names():
        return
    op.drop_table("category_reason_cards")
