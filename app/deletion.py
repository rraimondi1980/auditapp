"""Delete a customer's account and everything it owns. The privacy policy promises this.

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

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.models import AuditLead, Customer, RateLimitHit, ReviewItem, Upload
from app.storage import delete_key

log = logging.getLogger(__name__)


def delete_account(
    db: Session, customer: Customer, cancel_billing: Callable[[str], None] | None = None
) -> dict:
    if customer.stripe_customer_id and cancel_billing is not None:
        cancel_billing(customer.stripe_customer_id)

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
    audit_customers = [c for c in found if c is not None and c.kind == "audit"]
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

    failed = []
    for key in keys:
        try:
            delete_key(key)
        except Exception:
            log.exception("account deletion: could not delete stored file %s", key)
            failed.append(key)
    return {
        "files_deleted": len(keys) - len(failed),
        "files_failed": failed,
        "audits_deleted": len(audit_customers),
    }
