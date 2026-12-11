"""agreed prices: quotes, purchase orders and contracts that invoices are checked against

Revision ID: d4a91c7e3b25
Revises: b7e41f0a9c2d
Create Date: 2026-12-11 12:00:00

Adds:
- agreements, agreement_lines
- invoices.po_number, invoices.agreement_id
- diffs.agreement_id, diffs.one_time_impact_cents
- review_items.agreement_id (reason 'low_agreement_confidence')
- digests.total_one_time_cents
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "d4a91c7e3b25"
down_revision: str | Sequence[str] | None = "b7e41f0a9c2d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agreements",
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("vendor_id", sa.Uuid(), nullable=True),
        sa.Column("vendor_name_raw", sa.Text(), nullable=True),
        sa.Column("upload_id", sa.Uuid(), nullable=True),
        sa.Column("reference", sa.Text(), nullable=True),
        sa.Column("billing_interval", sa.Text(), nullable=True),
        sa.Column("valid_from", sa.Date(), nullable=True),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("currency", sa.Text(), server_default="USD", nullable=False),
        sa.Column("total_cents", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.Text(), server_default="draft", nullable=False),
        sa.Column("parser_confidence", sa.Numeric(precision=4, scale=3), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_agreements_customer_id_customers"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["upload_id"],
            ["uploads.id"],
            name=op.f("fk_agreements_upload_id_uploads"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["vendor_id"],
            ["vendors.id"],
            name=op.f("fk_agreements_vendor_id_vendors"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agreements")),
    )
    with op.batch_alter_table("agreements", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_agreements_customer_id"), ["customer_id"])
        batch_op.create_index(batch_op.f("ix_agreements_upload_id"), ["upload_id"])
        batch_op.create_index(batch_op.f("ix_agreements_vendor_id"), ["vendor_id"])

    op.create_table(
        "agreement_lines",
        sa.Column("agreement_id", sa.Uuid(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("sku", sa.Text(), nullable=True),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("description_norm", sa.Text(), nullable=False),
        sa.Column("fingerprint", sa.Text(), nullable=False),
        sa.Column("quantity", sa.Numeric(precision=12, scale=3), nullable=True),
        sa.Column("unit_price_cents", sa.BigInteger(), nullable=False),
        sa.Column("total_cents", sa.BigInteger(), nullable=True),
        sa.Column("parser_confidence", sa.Numeric(precision=4, scale=3), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["agreement_id"],
            ["agreements.id"],
            name=op.f("fk_agreement_lines_agreement_id_agreements"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agreement_lines")),
    )
    with op.batch_alter_table("agreement_lines", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_agreement_lines_agreement_id"), ["agreement_id"])

    with op.batch_alter_table("invoices", schema=None) as batch_op:
        batch_op.add_column(sa.Column("po_number", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("agreement_id", sa.Uuid(), nullable=True))
        batch_op.create_index(batch_op.f("ix_invoices_agreement_id"), ["agreement_id"])
        batch_op.create_foreign_key(
            batch_op.f("fk_invoices_agreement_id_agreements"),
            "agreements",
            ["agreement_id"],
            ["id"],
            ondelete="SET NULL",
        )

    with op.batch_alter_table("diffs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("agreement_id", sa.Uuid(), nullable=True))
        batch_op.add_column(sa.Column("one_time_impact_cents", sa.BigInteger(), nullable=True))
        batch_op.create_index(batch_op.f("ix_diffs_agreement_id"), ["agreement_id"])
        batch_op.create_foreign_key(
            batch_op.f("fk_diffs_agreement_id_agreements"),
            "agreements",
            ["agreement_id"],
            ["id"],
            ondelete="CASCADE",
        )

    with op.batch_alter_table("review_items", schema=None) as batch_op:
        batch_op.add_column(sa.Column("agreement_id", sa.Uuid(), nullable=True))
        batch_op.create_foreign_key(
            batch_op.f("fk_review_items_agreement_id_agreements"),
            "agreements",
            ["agreement_id"],
            ["id"],
            ondelete="CASCADE",
        )

    with op.batch_alter_table("digests", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("total_one_time_cents", sa.BigInteger(), server_default="0", nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("digests", schema=None) as batch_op:
        batch_op.drop_column("total_one_time_cents")
    with op.batch_alter_table("review_items", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_review_items_agreement_id_agreements"), type_="foreignkey"
        )
        batch_op.drop_column("agreement_id")
    with op.batch_alter_table("diffs", schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f("fk_diffs_agreement_id_agreements"), type_="foreignkey")
        batch_op.drop_index(batch_op.f("ix_diffs_agreement_id"))
        batch_op.drop_column("one_time_impact_cents")
        batch_op.drop_column("agreement_id")
    with op.batch_alter_table("invoices", schema=None) as batch_op:
        batch_op.drop_constraint(
            batch_op.f("fk_invoices_agreement_id_agreements"), type_="foreignkey"
        )
        batch_op.drop_index(batch_op.f("ix_invoices_agreement_id"))
        batch_op.drop_column("agreement_id")
        batch_op.drop_column("po_number")
    with op.batch_alter_table("agreement_lines", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_agreement_lines_agreement_id"))
    op.drop_table("agreement_lines")
    with op.batch_alter_table("agreements", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_agreements_vendor_id"))
        batch_op.drop_index(batch_op.f("ix_agreements_upload_id"))
        batch_op.drop_index(batch_op.f("ix_agreements_customer_id"))
    op.drop_table("agreements")
