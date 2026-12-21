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

The integration test reads `data/`, asserts 53 expected exceptions, and asserts a paise-level tie-out difference of zero. The current supplied month still has a known ₹3,711.40 residual, so this test currently fails and must not be treated as passing.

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
