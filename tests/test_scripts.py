from types import SimpleNamespace as NS

from scripts import stripe_setup
from scripts.seed_demo import month_csv


class FakeStripe:
    def __init__(self, prices=(), endpoints=(), configs=()):
        self.created = []
        self.v1 = NS(
            prices=NS(list=lambda params: NS(data=list(prices)), create=self._mk("price")),
            products=NS(create=self._mk("product")),
            webhook_endpoints=NS(
                list=lambda params: NS(data=list(endpoints)),
                create=self._mk("webhook", secret="whsec_new"),
                update=lambda id, params: self.created.append(("webhook_update", params)),
            ),
            billing_portal=NS(
                configurations=NS(
                    list=lambda params: NS(data=list(configs)), create=self._mk("portal")
                )
            ),
        )

    def _mk(self, kind, **extra):
        def create(params):
            self.created.append((kind, params))
            return NS(id=f"{kind}_1", **extra)

        return create


def test_stripe_setup_creates_75_usd_monthly_price_and_webhook():
    fake = FakeStripe()
    assert stripe_setup.ensure_price(fake) == "price_1"
    price = dict(fake.created)["price"]
    assert price["unit_amount"] == 7500 and price["currency"] == "usd"
    assert price["recurring"] == {"interval": "month"}
    assert stripe_setup.ensure_webhook(fake, "https://x/api/stripe/webhook") == "whsec_new"
    assert dict(fake.created)["webhook"]["enabled_events"] == stripe_setup.EVENTS
    assert stripe_setup.ensure_portal(fake, "https://x/dashboard.html") == "portal_1"


def test_stripe_setup_reuses_existing_objects():
    fake = FakeStripe(
        prices=[NS(id="price_old")],
        endpoints=[NS(id="we_1", url="https://x/api/stripe/webhook", enabled_events=["a"])],
        configs=[NS(id="bpc_old")],
    )
    assert stripe_setup.ensure_price(fake) == "price_old"
    assert stripe_setup.ensure_webhook(fake, "https://x/api/stripe/webhook") is None
    assert fake.created == [("webhook_update", {"enabled_events": stripe_setup.EVENTS})]
    assert stripe_setup.ensure_portal(fake, "https://x") == "bpc_old"


def test_demo_seed_csv_is_valid_for_every_month(db, make_customer):
    from datetime import date

    from app.models import Diff
    from tests.helpers import ingest

    today = date(2027, 1, 3)  # crosses a year boundary
    c = make_customer()
    for k in range(3):
        ingest(db, c, month_csv(k, today), f"m{k}.csv")
    flags = {d.flag for d in db.query(Diff)}
    assert {
        "seat_jump",
        "price_increase",
        "duplicate_charge",
        "new_item",
    } <= flags  # renewal_upcoming depends on the real date, so it is not asserted here
