"""Free audit funnel helpers."""

import logging

from sqlalchemy import exists, select, update
from sqlalchemy.orm import Session

from app.models import (
    AuditLead,
    Baseline,
    Customer,
    Diff,
    Expectation,
    Invoice,
    LineItem,
    ReviewItem,
    Upload,
    Vendor,
)

log = logging.getLogger(__name__)

# Every table that hangs off customer_id and must move with a converted audit.
_OWNED = (Vendor, Upload, Invoice, LineItem, Baseline, Expectation, Diff, ReviewItem)


def convert_leads_for(db: Session, customer: Customer) -> int:
    """Link audit leads with this customer's email to the paying account and move the audit data
    over so nothing needs to be re-uploaded. Returns the number of leads converted.

    Data is moved only when the account has no uploads of its own yet (the normal case: someone
    runs the audit, then subscribes). Otherwise the lead is linked but its data stays on the audit
    customer, to avoid merging two sets of vendors and baselines.
    """
    leads = db.scalars(
        select(AuditLead).where(
            AuditLead.email == customer.email, AuditLead.converted_customer_id.is_(None)
        )
    ).all()
    converted = 0
    for lead in leads:
        has_own = db.scalar(select(exists().where(Upload.customer_id == customer.id)))
        if not has_own:
            for model in _OWNED:
                db.execute(
                    update(model)
                    .where(model.customer_id == lead.customer_id)
                    .values(customer_id=customer.id)
                )
            if not customer.industry and lead.industry:
                customer.industry = lead.industry
        lead.converted_customer_id = customer.id
        converted += 1
    db.flush()
    return converted
