"""billing interval overrides: quarter/custom intervals and customer overrides

Revision ID: b7e41f0a9c2d
Revises: c229266ee5de
Create Date: 2026-12-09 18:00:00

Adds:
- line_items.interval_months, line_items.interval_overridden
- baselines.interval_months
- expectations.billing_interval, expectations.interval_months (kind may now be
  'billing_interval': a customer override that sticks to the item on future invoices)
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b7e41f0a9c2d"
down_revision: str | Sequence[str] | None = "c229266ee5de"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("line_items", schema=None) as batch_op:
        batch_op.add_column(sa.Column("interval_months", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "interval_overridden", sa.Boolean(), server_default=sa.false(), nullable=False
            )
        )
    with op.batch_alter_table("baselines", schema=None) as batch_op:
        batch_op.add_column(sa.Column("interval_months", sa.Integer(), nullable=True))
    with op.batch_alter_table("expectations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("billing_interval", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("interval_months", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("expectations", schema=None) as batch_op:
        batch_op.drop_column("interval_months")
        batch_op.drop_column("billing_interval")
    with op.batch_alter_table("baselines", schema=None) as batch_op:
        batch_op.drop_column("interval_months")
    with op.batch_alter_table("line_items", schema=None) as batch_op:
        batch_op.drop_column("interval_overridden")
        batch_op.drop_column("interval_months")
