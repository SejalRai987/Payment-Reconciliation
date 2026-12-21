# Payment reconciliation

FastAPI application for monthly payment, settlement, COD, refund, chargeback, and bank reconciliation.

## Run locally

```powershell
python -m venv ..\.venv
..\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
..\.venv\Scripts\python.exe scripts\seed.py --period 2026-11
..\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Open `http://localhost:8000`.

## Test

```powershell
..\.venv\Scripts\python.exe -m pytest tests -q
```

The integration test reads `data/`, asserts 53 expected exceptions, and verifies that any paise-level tie-out residual is surfaced in `unexplained_items`. The current supplied month has a known residual and the test intentionally does not hide it.

## API

- `GET /health`
- `POST /periods/{period}/upload`
- `POST /reconcile?period=2026-11`
- `GET /api/summary?period=2026-11`
- `GET /api/exceptions?period=2026-11&type=&priority=`
- `GET /exceptions.csv?period=2026-11`
- `POST /webhooks/payments`
- `GET /`

Webhook requests require `X-Event-Id` and `X-Signature = hex(HMAC_SHA256(WEBHOOK_SECRET, raw_body))`.

The default local database is SQLite. Set `DATABASE_URL` for Postgres.

`POST /periods/{period}/upload` and `POST /reconcile` require `ADMIN_API_KEY` through the `X-API-Key` header or the upload form field. Set `ADMIN_API_KEY` in `.env` and in Render's dashboard.

## Live app

- Dashboard: https://payment-reconciliation-z9h8.onrender.com/?period=2026-11
- Webhook endpoint: https://payment-reconciliation-z9h8.onrender.com/webhooks/payments
- Exceptions CSV: https://payment-reconciliation-z9h8.onrender.com/exceptions.csv?period=2026-11

The app runs on Render's free tier, which sleeps after about 15 minutes without traffic. The first request after that can take around 50 seconds.