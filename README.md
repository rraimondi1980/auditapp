# InvoiceDrift

InvoiceDrift catches ghost billing and invoice drift for anyone billed per seat, per device or per
license. That includes small businesses, practices, firms, agencies, property managers, IT
providers and households.

Customers forward vendor invoices (or upload PDFs, images, CSV and XLSX). Every invoice is parsed
into line items and compared with last month. A weekly digest then reports what changed and what
it costs:

- **Ghost charges**: billed after cancelling, or more seats than you use.
- **Seat-count jumps.**
- **Price increases.**
- **Duplicate charges.**
- **New items.**
- **Upcoming renewals.**

One plan: **$75 USD/month**, flat.

- Stack: Python 3.12, FastAPI, SQLAlchemy 2, Alembic, PostgreSQL, AWS Textract, Stripe, Postmark,
  and a plain HTML/JS frontend served by FastAPI. It deploys to Render from `render.yaml`.
- Choices the build prompt left open are recorded in [docs/DECISIONS.md](docs/DECISIONS.md).
- Daily progress is in [docs/PROGRESS.md](docs/PROGRESS.md).

## Local setup

You need Python 3.12 and PostgreSQL 14+ (16 in CI).

```bash
git clone <repo> invoicedrift && cd invoicedrift
python3.12 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

createdb invoicedrift                # or: psql -c "create database invoicedrift"
cp .env.example .env                 # then edit DATABASE_URL (add user:password if needed)
alembic upgrade head

uvicorn app.main:app --reload        # web + API on http://localhost:8000 (API docs at /api/docs)
python -m app.jobs.worker            # second terminal: parses uploads, runs the diff engine
```

### Local preview without Postgres (demo data)

To click through the product right away, use a SQLite dev database and the demo seed. Put this
in `.env`:

```
DATABASE_URL=sqlite:///./var/dev.db
ADMIN_EMAILS=demo@example.com
```

Then run:

```bash
python -m scripts.seed_demo --reset   # creates var/dev.db, loads 3 months of demo invoices
uvicorn app.main:app --reload         # then open the sign-in link the seed printed
python -m scripts.seed_demo --login   # a fresh sign-in link later (links last 15 minutes)
```

The demo account (`demo@example.com`, paid, admin) has invoices from Microsoft 365, Adobe, Zoom,
Dentrix, Acronis and QuickBooks. It shows every finding type, a sent digest, and one item in the
review queue. SQLite is for this preview only: production and CI use Postgres via Alembic, and
`alembic upgrade head` does not run on SQLite.

Local development works without AWS, Stripe or Postmark keys:

- **No AWS keys**: files are stored under `./var/storage`. Spreadsheets (CSV/XLSX) parse fully
  offline. PDFs and images need Textract, so set the AWS variables to test those.
- **No `POSTMARK_SERVER_TOKEN`**: emails (including sign-in links) are printed to the web
  process log instead of being sent. Copy the magic link from there to sign in.
- **No Stripe keys**: everything works except Checkout and Portal. To mark yourself as paid
  locally:
  `psql invoicedrift -c "update customers set subscription_status='active' where email='you@example.com'"`

Jobs you can run by hand:

```bash
python -m app.jobs.digest    # weekly digest (Render cron: Mondays 14:00 UTC)
python -m app.jobs.nudge     # monthly "did you forward your invoices?" (Render cron: 3rd, 16:00 UTC)
python -m app.jobs.cleanup   # delete unconverted free-audit data after 30 days (worker runs it hourly)
```

### Tests and lint

```bash
ruff check .
pytest -q
```

- The tests use Postgres when `DATABASE_URL` (or `TEST_DATABASE_URL`) points at a reachable
  Postgres database. That is how CI runs them.
- Otherwise the tests fall back to an in-memory SQLite database, so they run anywhere.
- Every test starts with empty tables. **Do not point the tests at a database whose data you
  want to keep.**

### Migrations

- Create: `alembic revision --autogenerate -m "message"`, then **read the generated file** before
  committing.
- Apply: `alembic upgrade head`. Render runs this as the `preDeployCommand`.
- Roll back one step: `alembic downgrade -1`.
- Never edit a migration that has been applied anywhere. Add a new one instead.

## External setup checklist

1. **Stripe**
   1. Create a Product named `APP_NAME` with one recurring **monthly Price of $75.00 USD**.
      Put its id in `STRIPE_PRICE_ID`. `python -m scripts.stripe_setup` does steps 1–3 for you.
   2. Add a webhook endpoint at `https://<your-host>/api/stripe/webhook` with these four events:
      `checkout.session.completed`, `customer.subscription.updated`,
      `customer.subscription.deleted`, `invoice.payment_failed`. Put its signing secret in
      `STRIPE_WEBHOOK_SECRET`.
   3. Turn on the Customer Portal (Settings → Billing → Customer portal). Allow card updates and
      cancellation.
   4. Start in test mode. When you go live, swap `STRIPE_SECRET_KEY`, `STRIPE_PRICE_ID` and
      `STRIPE_WEBHOOK_SECRET` for their live-mode values.
2. **Postmark**
   1. Verify the sender domain (`APP_DOMAIN`: DKIM + Return-Path). The sender defaults to
      `digest@<APP_DOMAIN>`; set `POSTMARK_FROM_EMAIL` only to use another address.
   2. Create an **inbound stream**. Set the MX record for `inbound.<APP_DOMAIN>` to
      `inbound.postmarkapp.com` (priority 10).
   3. Set the inbound webhook URL to
      `https://postmark:<POSTMARK_INBOUND_PASSWORD>@<render-host>/api/inbound/postmark`.
   4. Put the outbound server token in `POSTMARK_SERVER_TOKEN`.
   5. Test it: forward an invoice PDF to the address shown on your dashboard. It should appear on
      the Invoices page within a few minutes.
3. **AWS** (`scripts/aws_setup.py` does all of this; about 2 minutes)
   1. Sign in to the AWS console, set the region (top right) to **US East (N. Virginia)**, and
      open **CloudShell** (the terminal icon in the top bar).
   2. **Actions → Upload file**, choose `scripts/aws_setup.py`, then run
      `python3 aws_setup.py --budget-email you@example.com`.
   3. It creates or reuses:
      - a private S3 bucket (public access blocked, encrypted, HTTPS only; raw files go under
        `raw/`, and Textract's async API reads multi-page PDFs from it, so it stays in
        `AWS_REGION`);
      - an IAM user `invoice-app` limited to that bucket (put/get/delete objects) plus the three
        Textract expense APIs, with an access key;
      - a $5/month cost budget that emails you;
      - an **AI services opt-out** policy (via AWS Organizations) so AWS doesn't use invoice
        content to improve its services. The privacy policy says this, so don't skip it.
   4. Paste the printed `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION` and
      `S3_BUCKET` into `invoicedrift-secrets` (and your local `.env` to test PDFs locally).
4. **Render**
   1. Push this repo to GitHub, then in Render choose **New → Blueprint** and pick the repo. That
      creates `invoicedrift-db`, `invoicedrift-web`, `invoicedrift-worker` and both cron jobs from
      `render.yaml`.
   2. In the **`invoicedrift-secrets`** environment group, add every variable from the table
      below. `DATABASE_URL` comes from the database, and `JWT_SECRET` and `ENV=production` are
      already set by the blueprint.
   3. Turn on **Auto-Deploy: After CI Checks Pass** for the web and worker services.
   4. If Render rejects the YAML anchor (`&envs`), repeat the `envVars` list on each service.
   5. Add the custom domain to `invoicedrift-web`, then set `APP_BASE_URL` to it.

## Helper scripts

| Command | What it does |
| --- | --- |
| `python -m scripts.seed_demo [--reset] [--login]` | Demo account with 3 months of invoices (see "Local preview"). |
| `python3 aws_setup.py --budget-email you@example.com` (in AWS CloudShell) | Creates or reuses the S3 bucket, the app's IAM user and key, a cost budget and the AI services opt-out, then prints the AWS variables. See "External setup checklist". |
| `python -m scripts.gen_secrets` | Prints fresh `JWT_SECRET` and `POSTMARK_INBOUND_PASSWORD` values (hex, safe inside the webhook URL). |
| `STRIPE_SECRET_KEY=sk_test_... python -m scripts.stripe_setup --webhook-url https://<host>/api/stripe/webhook --return-url https://<host>/dashboard.html` | Creates or reuses the Stripe Product, the $75/month Price, the webhook (4 events) and a Customer Portal configuration, then prints `STRIPE_PRICE_ID` / `STRIPE_WEBHOOK_SECRET`. Run once in test mode and once in live mode. |
| `python -m scripts.delete_account someone@example.com [--yes]` | Deletes a customer's whole account on request (customers can only delete their invoice data themselves). Without `--yes` it only shows what would go. Cancels Stripe first; run it in the Render Shell. |

## Environment variables

| Variable | Required | Example / default | What it does |
| --- | --- | --- | --- |
| `ENV` | yes | `development` / `production` | `production` hides `/api/docs`, requires real secrets, forces S3 + Postmark. |
| `APP_NAME` | no | `InvoiceDrift` | The product name on every page, email and the Stripe product. See "Renaming the product". |
| `APP_DOMAIN` | no | `invoicedrift.com` | The product's domain. Sender, forwarding and support addresses follow it unless set. |
| `SUPPORT_EMAIL` | no | `support@<APP_DOMAIN>` | Contact address shown in the privacy policy and terms. The mailbox must exist. |
| `APP_BASE_URL` | yes | `http://localhost:8000` | Public URL used in emails (sign-in links, digest links, Stripe return URLs). |
| `DATABASE_URL` | yes | `postgresql+psycopg://localhost/invoicedrift` | Postgres connection. `postgres://` URLs from Render are rewritten to psycopg 3 automatically. |
| `JWT_SECRET` | yes | `change-me` | Signs session JWTs (HS256, 30 days), unsubscribe links and IP hashes. Must not be `change-me` in production. |
| `AWS_ACCESS_KEY_ID` | prod | | IAM user for S3 + Textract. Without it (and outside production), files are stored locally. |
| `AWS_SECRET_ACCESS_KEY` | prod | | Secret for the IAM user above. |
| `AWS_REGION` | prod | `us-east-1` | Region of the bucket and Textract. |
| `S3_BUCKET` | prod | from `aws_setup.py` | Bucket for raw files (`raw/` prefix), also read by Textract. |
| `PARSER_BACKEND` | no | `textract` | `textract` (default), `mindee` (stub) or `veryfi` (not implemented). |
| `MINDEE_API_KEY` | no | | Only for the Mindee parser, once implemented. |
| `STRIPE_SECRET_KEY` | prod | `sk_test_...` | Stripe API key for Checkout and the Customer Portal. |
| `STRIPE_PRICE_ID` | prod | `price_...` | The single $75.00 USD monthly price. |
| `STRIPE_WEBHOOK_SECRET` | prod | `whsec_...` | Verifies `/api/stripe/webhook` signatures. |
| `POSTMARK_SERVER_TOKEN` | prod | | Outbound email. Without it (outside production), emails are logged instead. |
| `POSTMARK_FROM_EMAIL` | no | `<APP_NAME> <digest@<APP_DOMAIN>>` | Sender (must be on a verified Postmark domain). |
| `POSTMARK_INBOUND_USER` | yes | `postmark` | HTTP Basic user that Postmark sends to the inbound webhook. |
| `POSTMARK_INBOUND_PASSWORD` | yes | `change-me` | HTTP Basic password for the inbound webhook. Must not be `change-me` in production. |
| `INBOUND_DOMAIN` | no | `inbound.<APP_DOMAIN>` | Domain of forwarding addresses: `invoices+<token>@<INBOUND_DOMAIN>`. |
| `ADMIN_EMAILS` | no | `you@example.com` | Comma-separated. These accounts get `is_admin` (review queue) when they sign in. |
| `SENTRY_DSN` | no | | Error reporting, used if `sentry-sdk` is installed. Errors always go to the logs. |

## Renaming the product

The name and domain customers see come from two settings, `APP_NAME` and `APP_DOMAIN`. Pages use
`{{APP_NAME}}`, `{{APP_DOMAIN}}`, `{{INBOUND_DOMAIN}}` and `{{SUPPORT_EMAIL}}` tokens that the
server fills in (`app/branding.py`); emails and the Stripe script read the settings. A test fails
if the old name is typed into a page, template or module again.

To rename:
1. In Render's `invoicedrift-secrets`, set `APP_NAME` and `APP_DOMAIN`, then redeploy the web and
   worker services.
2. Set up Postmark for the new domain (sender DKIM/Return-Path, MX for `inbound.<APP_DOMAIN>`) and
   create the `SUPPORT_EMAIL` mailbox.
3. Rename the Product in the Stripe dashboard (the price and its lookup key stay the same).
4. Customers' forwarding addresses switch to the new domain at once. Keep the old inbound domain's
   MX record pointing at Postmark for a while, or tell customers to update their forwarding rules.
5. Point the custom domain at `invoicedrift-web` and update `APP_BASE_URL`.

Internal names (Render service names, the database name, browser storage keys such as
`invoicedrift.token`, the Stripe lookup key) don't need to change; customers never see them.

## How it fits together

```
email (Postmark inbound) ─┐
portal upload ────────────┼─> uploads + parse_jobs ─> worker: Textract / spreadsheet parser
free audit upload ────────┘                               │
                                                          v
              invoices + line_items ─> vendor resolution ─> confidence gate
                                                          │ (low confidence -> review queue)
                                                          v
              diff engine (6 rules vs baselines) ─> diffs ─> weekly digest / dashboard
```

- `app/diff/` holds the engine: pure rules in `rules.py`, with thresholds in `config.py`.
- `app/parsing/` holds the swappable parsers. To add Mindee or Veryfi, add one `InvoiceParser`
  subclass and register it in `get_parser()`.
- `app/routers/` holds the JSON API.
- `frontend/` holds the static pages.
- There are no segment landing pages; the site speaks to anyone billed per seat, device or
  license. `?seg=<segment>` on any page (for example from a campaign link) is stored as the
  customer's `industry`, which is used for marketing only.

## Launch checklist (Day 7)

- [ ] Deploy the blueprint and confirm `/healthz` is green and CI passes on `main`.
- [ ] Run an end-to-end test with 3 months of real invoices: forward PDFs, check the line items,
      approve anything in the review queue, then run `python -m app.jobs.digest` once by hand.
- [ ] Check DNS and Postmark inbound: the MX record resolves, and a forwarded email arrives.
- [ ] Run the free audit from the landing page in a private window. Confirm the result email
      arrives.
- [ ] Do a Stripe test-mode run (checkout, portal card change, cancel), then switch Stripe to
      live mode.
- [ ] Have the privacy policy (`/privacy.html`) and terms (`/terms.html`) reviewed, ideally by a
      lawyer: the operator name, governing law (Saskatchewan, Canada), refund rule and backup
      retention are owner decisions. Update "Last updated" when they change.
- [ ] Create the `SUPPORT_EMAIL` mailbox (default `support@<APP_DOMAIN>`); the legal pages show it.
- [ ] Confirm `aws_setup.py` reported the AI services opt-out as **on** (the privacy policy relies
      on it).
- [ ] Delete a test account from the dashboard and confirm its files are gone from S3.
- [ ] Start outreach with the landing page and the free audit link.
