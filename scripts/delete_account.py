"""Delete a customer's whole account when they ask (customers can't do it themselves).

Run on Render (web service, Shell):
    python -m scripts.delete_account someone@example.com          # shows what would go
    python -m scripts.delete_account someone@example.com --yes    # deletes it

Cancels the Stripe subscription first (if that fails, nothing is deleted), then deletes the
account and everything in it, including its stored files and free audits with that email.
"""

import argparse
import sys

from sqlalchemy import func, select

import app.db
from app.deletion import delete_account
from app.models import Agreement, Customer, Upload
from app.routers.billing import cancel_stripe_customer


def run(db, email: str, yes: bool) -> int:
    email = email.strip().lower()
    customer = db.scalar(
        select(Customer).where(func.lower(Customer.email) == email, Customer.kind == "customer")
    )
    if customer is None:
        print(f"No account with the email {email}.")
        return 1
    files = db.scalar(
        select(func.count()).select_from(Upload).where(Upload.customer_id == customer.id)
    )
    agreements = db.scalar(
        select(func.count()).select_from(Agreement).where(Agreement.customer_id == customer.id)
    )
    print(
        f"Account {email}: subscription {customer.subscription_status}, "
        f"{files} uploaded files, {agreements} agreements."
    )
    if not yes:
        print("Nothing deleted. Run again with --yes to delete this account and all its data.")
        return 0
    result = delete_account(db, customer, cancel_billing=cancel_stripe_customer)
    print(f"Deleted. Files removed: {result['files_deleted']}.")
    if result["files_failed"]:
        print(
            "These stored files could not be removed, delete them by hand:",
            ", ".join(result["files_failed"]),
        )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Delete a customer's account on request.")
    parser.add_argument("email")
    parser.add_argument("--yes", action="store_true", help="really delete")
    args = parser.parse_args()
    with app.db.SessionLocal() as db:
        sys.exit(run(db, args.email, args.yes))


if __name__ == "__main__":
    main()
