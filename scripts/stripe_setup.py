"""Create the Stripe objects the app needs. Safe to re-run (it reuses what exists).

    STRIPE_SECRET_KEY=sk_test_... python -m scripts.stripe_setup \\
        --webhook-url https://<render-host>/api/stripe/webhook \\
        --return-url https://<render-host>/dashboard.html

Creates or reuses:
  - Product named APP_NAME + one recurring monthly Price of $75.00 USD
    (lookup key invoicedrift_monthly_usd_75: an internal id that stays the same after a rename;
    rename the Product in the Stripe dashboard if the name changes later)
  - A webhook endpoint for the four events the app handles
  - A Customer Portal configuration (update card, cancel at period end, invoice history)
Then prints STRIPE_PRICE_ID and STRIPE_WEBHOOK_SECRET to paste into Render.
Run it once with your test key, and again with your live key when you switch to live mode.
"""

import argparse
import os
import sys

import stripe

from app.config import settings

LOOKUP_KEY = "invoicedrift_monthly_usd_75"
PRICE_CENTS = 7500
EVENTS = [
    "checkout.session.completed",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "invoice.payment_failed",
]


def ensure_price(client) -> str:
    existing = client.v1.prices.list(params={"lookup_keys": [LOOKUP_KEY], "limit": 1})
    if existing.data:
        return existing.data[0].id
    product = client.v1.products.create(
        params={"name": settings.APP_NAME, "description": "Invoice drift and ghost billing checks"}
    )
    price = client.v1.prices.create(
        params={
            "product": product.id,
            "currency": "usd",
            "unit_amount": PRICE_CENTS,
            "recurring": {"interval": "month"},
            "lookup_key": LOOKUP_KEY,
            "nickname": f"{settings.APP_NAME} monthly",
        }
    )
    return price.id


def ensure_webhook(client, url: str) -> str | None:
    """Return the signing secret for a new endpoint, or None if one already exists."""
    for ep in client.v1.webhook_endpoints.list(params={"limit": 100}).data:
        if ep.url == url:
            missing = set(EVENTS) - set(ep.enabled_events or [])
            if missing:
                client.v1.webhook_endpoints.update(ep.id, params={"enabled_events": EVENTS})
            return None
    ep = client.v1.webhook_endpoints.create(
        params={"url": url, "enabled_events": EVENTS, "description": settings.APP_NAME}
    )
    return ep.secret


def ensure_portal(client, return_url: str) -> str:
    configs = client.v1.billing_portal.configurations.list(params={"limit": 10}).data
    if configs:
        return configs[0].id
    cfg = client.v1.billing_portal.configurations.create(
        params={
            "business_profile": {"headline": f"Manage your {settings.APP_NAME} subscription"},
            "default_return_url": return_url,
            "features": {
                "payment_method_update": {"enabled": True},
                "invoice_history": {"enabled": True},
                "subscription_cancel": {"enabled": True, "mode": "at_period_end"},
            },
        }
    )
    return cfg.id


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Create the app's Stripe objects.")
    parser.add_argument("--webhook-url", required=True)
    parser.add_argument("--return-url", required=True)
    args = parser.parse_args(argv)
    key = os.environ.get("STRIPE_SECRET_KEY", "")
    if not key.startswith(("sk_test_", "sk_live_", "rk_test_", "rk_live_")):
        sys.exit("Set STRIPE_SECRET_KEY to your Stripe secret key first.")
    client = stripe.StripeClient(key)
    mode = "LIVE" if "_live_" in key else "test"
    price_id = ensure_price(client)
    secret = ensure_webhook(client, args.webhook_url)
    portal_id = ensure_portal(client, args.return_url)
    print(f"Stripe {mode} mode is ready. Paste into Render (invoicedrift-secrets):")
    print("  STRIPE_SECRET_KEY=<the key you just used>")
    print(f"  STRIPE_PRICE_ID={price_id}")
    if secret:
        print(f"  STRIPE_WEBHOOK_SECRET={secret}")
    else:
        print(
            "  STRIPE_WEBHOOK_SECRET=<unchanged: the endpoint already existed; Stripe only shows "
            "the secret once. Reveal or roll it under Developers > Webhooks if you lost it>"
        )
    print(f"(Customer Portal configuration: {portal_id})")


if __name__ == "__main__":
    main()
