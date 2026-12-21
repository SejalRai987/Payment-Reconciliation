# Build log

## Problem and user

Finance needs a month-by-month proof that store orders were paid, gateway/COD money reached the bank, refunds reached customers, and every exception is prioritised.

## ASCII architecture

```text
CSV upload / seed
      |
      v
SourceRecord tables -> normalization -> pure reconciliation engine
                                          |
                      +-------------------+-------------------+
                      |                                       |
                      v                                       v
             ExceptionRecord + CSV                     Summary/tie-out
                      |
                      v
             FastAPI APIs + Jinja dashboard

Webhook POST -> signature verification -> dedupe -> webhook_events
                                      -> next reconcile/GET
```

## Key decisions and alternatives

- SQLAlchemy 2.0 with SQLite fallback and Postgres via `DATABASE_URL`.
- Integer paise for money and half-up conversion from rupees.
- Pure reconciliation functions receive normalized dataclasses.
- Raw source rows are stored by period for idempotent re-upload.
- Webhook verification uses raw request bytes and constant-time HMAC comparison.
- Business-key dedupe catches a new event ID for the same real event.
- A capture is valid from gateway file, or from webhook + settlement evidence.
- Alternative considered: direct DataFrame reconciliation. Rejected because the app needs durable, period-specific records and live webhook state.

## Cases handled

- 11 required exception types plus settlement item mismatch, refund greater than payment, COD collected mismatch, and unmatched bank credit.
- 22 early-Nov captures absent from the UTC-pulled Razorpay file, proven by webhook + settlement.
- 60 ₹0 replacement orders.
- 163 COD orders within SLA.
- 9 next-period payments.
- Refunded duplicates, won chargebacks, malformed webhooks, duplicates, bad signatures, unknown event types, and out-of-order payment/refund events.

## What did not work / where AI was corrected

- The first integration test asserted a zero difference, but reconciliation code added the residual to in-transit and forced the difference to zero. This was removed.
- The reconciliation engine contained a second COD in-transit block that added no-remittance COD orders after the first block already included every COD order within SLA. The duplicate block was removed. The supplied month now reports a larger, explicit residual with its component snapshot.
- The initial seed script had a fixed `2026-11` period and could not be reused for another month. It now accepts `--period` and `--data-dir`.
- The initial dashboard and summary endpoints reran reconciliation on every read and rewrote `output/exceptions.csv`. Read endpoints now use the latest persisted `ReconRun`; only `POST /reconcile` recalculates.
- The initial local seed used a script import path that failed when invoked from the project root. The script now inserts the project root into `sys.path`.
- The initial webhook model did not allow repeated rejected events with the same event ID. Rejected records now use unique internal event IDs.
- The initial test database was reused by webhook tests. Test teardown now drops/recreates tables so tests remain isolated.
- The initial Render configuration left `DATABASE_URL` unset and therefore used temporary SQLite storage. Render Postgres is now linked through `fromDatabase`.

## Missing / fragile / next steps

- Optional LLM explanations are not implemented.
- Postgres-specific migration/versioning is not included.
- The dashboard is intentionally simple and server-rendered.
- Add authenticated upload/reconcile endpoints for production.
- Add database indexes and a background debounce worker for high-volume webhook traffic.

## Running cost

- Local development and test execution cost $0: the project uses the existing Python environment, SQLite, and free package downloads.
- Cloud compute/database cost was not billed during this session. Render Postgres and web-service usage will depend on the selected Render plan and runtime hours.

## Output location

`output/exceptions.csv` has the exact required header and 53 rows for the supplied November 2026 data.

## Assumptions

- Reconciliation period is the IST calendar month.
- `as_of` is the latest bank statement date.
- Settlement lag and grace are 2 days each.
- COD SLA is 10 days.
- Money tolerance is 0 paise.
- Date-only values are interpreted in IST.
- The supplied month currently has a known tie-out residual after the duplicate COD block was removed. The app shows it red and lists the component snapshot rather than hiding it. The remaining prepaid accounting source needs a corrected month/data file or an explicit accounting rule.

## What isn't finished

- The tie-out does not balance yet. On the supplied November data the difference is ₹1,89,038.75. The app shows this openly on the dashboard instead of hiding it. The likely cause is that expected, in-transit and received amounts use different date rules (for example COD orders delivered in December are counted as in transit but not as expected).
- Optional AI-written explanations for each exception are not implemented.
- The free Render server sleeps when idle.

## Where the AI was wrong

- The first version forced the tie-out difference to zero by adding any gap to "in transit". The integration test also asserted zero, so it could never fail. I removed that, and the real gap (₹3,711.40) became visible.
- A later "fix" removed a COD block that looked like a double count. It made the gap much bigger (to ₹1,89,038.75), so the block had been compensating for another inconsistency.
- The first data load checked each row against the database one at a time. It was fine locally but timed out against the remote Postgres, so I changed it to load existing rows in one query and insert in batches.
- The dashboard originally showed only the last saved run, so it would have gone stale after webhooks arrived. It now recomputes when a newer webhook exists.
## AI tools used

I used Claude and Copilot to plan the design, write code and tests, and review the data. I ran the tests, checked the output against the data myself, and deployed the app.