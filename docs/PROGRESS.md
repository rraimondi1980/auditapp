# Progress

- Day 1 (2026-12-09): skeleton. pyproject, config, db session, /healthz, all models, initial Alembic migration (reviewed), CI, render.yaml; normalize + match with tests green. Render deploy pending (needs the user's Render account).
- Day 2 (2026-12-09): ingest. Magic-link auth + JWT, /api/me, forwarding addresses, portal upload, S3/local storage, parse_jobs worker, Textract + spreadsheet parsers, Postmark inbound webhook. Committed together with Day 3 because the worker runs the diff engine.
- Day 3 (2026-12-09): diff engine. Vendor resolution, fingerprints, matching, six rules, confidence + publish gate, baselines, review items; both spec changes (non-unique invoice numbers, ghost/seat dedupe). 54 tests green.
- Day 4 (2026-12-09): digest builder + HTML/text templates, Postmark sender, weekly digest and monthly nudge jobs, /api/digests (+ preview), /api/diffs (+ dismiss), unsubscribe link. 65 tests green.
- Day 5 (2026-12-09): Stripe Checkout, Customer Portal, webhook with signature check + idempotency (4 events), payment-failed email, 402 paywall, audit-lead conversion on checkout. 70 tests green.
- Day 6 (2026-12-09): free audit funnel (+ recurring monthly spend), audit result email, cleanup, admin review API, all frontend pages incl. for/msp.html and admin review. Smoke-tested every page on a live uvicorn. 83 tests green.
- Day 7 (2026-12-09): hardening (production secret checks, safe sign-in redirect), README with local setup, external checklist and every env var. 86 tests green. Not done here (needs the owner's accounts): Render deploy, real-invoice end-to-end run, DNS/Postmark inbound check, Stripe live switch, migration run against real Postgres.
- 2026-12-09 (owner update): decisions locked in DECISIONS.md; billing interval overrides (one_time/monthly/quarterly/yearly/custom N months) on line items, expectations and admin edits; quarterly inference. 94 tests green.
- 2026-12-09: local SQLite preview + demo seed, admin 'open original file', worker retry and Textract async tests, Stripe setup and secrets scripts. 104 tests green.
- 2026-12-09: new "Ledger" site design applied to every page (owner's styles.css and index.html; app pages restyled, JS hooks kept). 104 tests green.
- 2026-12-09 (owner decision): MSP landing page removed; the site is vertical-neutral throughout.
- 2026-12-09: name/domain in settings (APP_NAME, APP_DOMAIN), account deletion (DELETE /api/me + dashboard), privacy policy and terms pages, 'your data' section, AWS setup script for CloudShell. 136 tests green.
- 2026-12-11: AWS (S3 + Textract) verified; privacy policy controller and subprocessor sections.
- 2026-12-11 (owner request): Agreed prices. Quotes, POs and contracts uploaded or typed in, confirmed by the customer, matched to invoices by PO/quote number or the one open agreement; four new checks with one-time amounts; digest, dashboard and admin review support; migration d4a91c7e3b25. Tested end to end with Textract on a generated quote and invoice. 170 tests green.
- 2026-12-11 (owner request): visible Sign up button and a Create account / Sign in form; Stripe test mode set up (product, price, webhook, portal) and keys added to Render.
- 2026-12-11 (owner request): Delete Data button (invoice data only) replaces self-serve account deletion; scripts/delete_account.py for requests. 173 tests green.
- 2026-12-11 (owner request): sharper look: Geist fonts, 3D buttons, raised cards, sticky frosted header.
