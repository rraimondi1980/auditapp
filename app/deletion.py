"""Deleting customer data.

`delete_invoice_data` is the customer's "Delete Data" button: every invoice and everything worked
out from invoices goes, the account stays. `delete_account` removes the whole account; customers
can't do that themselves, the owner runs it on request (`scripts/delete_account.py`).

delete_account:

Order matters:
1. Billing is cancelled first (the caller passes `cancel_billing`). If that fails, nothing is
   deleted, so nobody ends up deleted but still charged.
2. Database rows go in one transaction. Deleting the customer row cascades in the database to
   uploads, invoices, line items, vendors, baselines, expectations, findings, review items,
   digests, email events, sign-in links and forwarding addresses.
3. Stored files go last. A file that fails to delete is logged with its key for manual removal.

Free-audit data belonging to the same person goes too: audits that were converted into this
account, and audits started with this email address.
"""

import logging
from collections.abc import Callable

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from app.models import (
    Agreement,
    AuditLead,
    Baseline,
    Customer,
    Diff,
    Digest,
    Expectation,
    RateLimitHit,
    ReviewItem,
    Upload,
    Vendor,
)
from app.storage import delete_key

log = logging.getLogger(__name__)


def _audit_customers(db: Session, customer: Customer) -> list[Customer]:
    """Free audits converted into this account or started with its email address."""
    email = customer.email.lower()
    audit_ids = set(
        db.scalars(
            select(AuditLead.customer_id).where(
                or_(
                    AuditLead.converted_customer_id == customer.id,
                    func.lower(AuditLead.email) == email,
                )
            )
        )
    )
    # Only ever remove synthetic audit customers here, never another real account.
    found = (db.get(Customer, cid) for cid in audit_ids)
    return [c for c in found if c is not None and c.kind == "audit"]


def _delete_files(keys: list[str], what: str) -> list[str]:
    failed = []
    for key in keys:
        try:
            delete_key(key)
        except Exception:
            log.exception("%s: could not delete stored file %s", what, key)
            failed.append(key)
    return failed


def delete_invoice_data(db: Session, customer: Customer) -> dict:
    """Delete every invoice and everything worked out from invoices. The account stays.

    Goes: uploaded/forwarded invoice files, invoices, line items, findings, baselines, what the
    customer told us about items ("I cancelled this", expected quantities), review items, digests,
    vendors that no agreement uses, and free audits run with this email address.
    Stays: the account, subscription, forwarding address, settings and Agreed prices (quotes and
    purchase orders, with their files). Agreements simply have no billed invoices any more.
    """
    audit_customers = _audit_customers(db, customer)
    audit_ids = [c.id for c in audit_customers]
    keys = list(
        db.scalars(
            select(Upload.storage_key).where(
                or_(
                    (Upload.customer_id == customer.id) & (Upload.source != "agreement"),
                    Upload.customer_id.in_(audit_ids),
                )
            )
        )
    )
    cid = customer.id
    invoices = db.scalar(
        select(func.count())
        .select_from(Upload)
        .where(Upload.customer_id == cid, Upload.source != "agreement")
    )
    # Findings and review items first, then uploads (which cascade to parse jobs, invoices and
    # line items), then what was learned from them. Agreement review items stay.
    db.execute(delete(Diff).where(Diff.customer_id == cid))
    agreement_upload = exists().where(
        Upload.id == ReviewItem.upload_id, Upload.source == "agreement"
    )
    db.execute(
        delete(ReviewItem).where(
            ReviewItem.customer_id == cid,
            ReviewItem.agreement_id.is_(None),
            ~agreement_upload,
        )
    )
    db.execute(delete(Upload).where(Upload.customer_id == cid, Upload.source != "agreement"))
    db.execute(delete(Baseline).where(Baseline.customer_id == cid))
    db.execute(delete(Expectation).where(Expectation.customer_id == cid))
    db.execute(delete(Digest).where(Digest.customer_id == cid))
    db.execute(
        delete(Vendor).where(
            Vendor.customer_id == cid,
            ~exists().where(Agreement.vendor_id == Vendor.id),
        )
    )
    for c in audit_customers:
        db.delete(c)
    customer.last_invoice_received_at = None
    db.commit()
    failed = _delete_files(keys, "delete data")
    return {
        "uploads_deleted": invoices,
        "files_deleted": len(keys) - len(failed),
        "files_failed": failed,
        "audits_deleted": len(audit_customers),
    }


def delete_account(
    db: Session, customer: Customer, cancel_billing: Callable[[str], None] | None = None
) -> dict:
    if customer.stripe_customer_id and cancel_billing is not None:
        cancel_billing(customer.stripe_customer_id)

    audit_customers = _audit_customers(db, customer)
    owner_ids = [customer.id, *(c.id for c in audit_customers)]
    keys = list(db.scalars(select(Upload.storage_key).where(Upload.customer_id.in_(owner_ids))))

    # An admin's name on review items they resolved for other customers would block the delete.
    db.execute(
        update(ReviewItem).where(ReviewItem.resolved_by == customer.id).values(resolved_by=None)
    )
    db.execute(delete(RateLimitHit).where(RateLimitHit.key == f"magic:email:{customer.email}"))
    for c in audit_customers:
        db.delete(c)
    db.delete(customer)
    db.commit()

    failed = _delete_files(keys, "account deletion")
    return {
        "files_deleted": len(keys) - len(failed),
        "files_failed": failed,
        "audits_deleted": len(audit_customers),
    }
