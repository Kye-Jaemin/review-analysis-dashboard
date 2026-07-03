"""vendor_category_aliases: display-only override for strength/weakness cards

Lets a strength or weakness card's name/description be relabelled for
display without touching the underlying AutoCategory row (which is
shared by both bands and gets overwritten on re-analysis). Keyed by
(vendor_key, category_name, band) so the same category's strength and
weakness cards can carry independent aliases.

Idempotent: skips work that's already been done.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy import inspect


revision = "0023_vendor_category_alias"
down_revision = "0022_vendor_categories"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "vendor_category_aliases" in insp.get_table_names():
        return
    op.create_table(
        "vendor_category_aliases",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("vendor_key", sa.String(length=200), nullable=False),
        sa.Column("category_name", sa.String(length=200), nullable=False),
        sa.Column("band", sa.String(length=20), nullable=False),
        sa.Column("display_name", sa.String(length=200), nullable=True),
        sa.Column("display_description", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint(
            "vendor_key", "category_name", "band", name="uq_vendor_category_alias"
        ),
    )
    op.create_index(
        "ix_vendor_category_aliases_vendor_key",
        "vendor_category_aliases",
        ["vendor_key"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    insp = inspect(bind)
    if "vendor_category_aliases" not in insp.get_table_names():
        return
    op.drop_table("vendor_category_aliases")
