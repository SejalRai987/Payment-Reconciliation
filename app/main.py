from datetime import datetime, timezone
from hmac import compare_digest
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import delete, func, select

from app.config import Settings, validate_period
from app.db import Base, engine, get_db
from app.ingest import ingest_files, load_source_rows, load_webhook_events, normalize
from app.models import ExceptionRecord, ReconRun, SourceRecord, WebhookEvent
from app.reconcile import reconcile
from app.report import rupees, summary_payload, write_exceptions
from app.webhooks import handle_webhook


PROJECT_ROOT = Path(__file__).resolve().parents[1]
OUTPUT_PATH = PROJECT_ROOT / "output" / "exceptions.csv"
settings = Settings()
app = FastAPI(title="Payment reconciliation")
templates = Jinja2Templates(directory=str(PROJECT_ROOT / "app" / "templates"))


@app.on_event("startup")
def startup() -> None:
    Base.metadata.create_all(bind=engine)


def reconcile_period(db, period: str):
    rows = load_source_rows(db, period)
    events = load_webhook_events(db)
    data = normalize(rows, events)
    result = reconcile(data, period, settings)
    db.execute(delete(ExceptionRecord).where(ExceptionRecord.period == period))
    for item in result.exceptions:
        db.add(ExceptionRecord(
            period=period,
            issue_type=item.issue_type,
            order_id=item.order_id,
            payment_id=item.payment_id,
            amount=item.amount,
            explanation=item.explanation,
            priority=item.priority,
            linked=item.linked,
        ))
    db.add(ReconRun(
        period=period,
        created_at=datetime.now(timezone.utc),
        summary=summary_payload(result),
        exception_count=len(result.exceptions),
    ))
    db.commit()
    write_exceptions(result, output_path(period))
    return result


def output_path(period: str) -> Path:
    if period == "2026-11":
        return OUTPUT_PATH
    return PROJECT_ROOT / "output" / f"exceptions-{period}.csv"


def latest_run(db, period: str) -> ReconRun:
    try:
        validate_period(period)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    run = newest_run(db, period)
    has_data = db.execute(
        select(SourceRecord.id).where(SourceRecord.period == period).limit(1)
    ).first() is not None
    # Webhooks only store events (so they answer the gateway quickly). Reconcile
    # lazily here: when data is loaded but never reconciled, or when a webhook
    # arrived after the saved run, so the page never shows stale numbers.
    if has_data and (run is None or webhook_arrived_after(db, run.created_at)):
        reconcile_period(db, period)
        run = newest_run(db, period)
    if run is None:
        raise HTTPException(status_code=404, detail="No reconciliation run for this period")
    return run


def newest_run(db, period: str) -> ReconRun | None:
    return db.execute(
        select(ReconRun)
        .where(ReconRun.period == period)
        .order_by(ReconRun.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def as_utc(moment: datetime) -> datetime:
    # SQLite hands back naive datetimes; Postgres hands back aware ones.
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def webhook_arrived_after(db, run_time: datetime) -> bool:
    newest = db.execute(
        select(func.max(WebhookEvent.received_at)).where(WebhookEvent.status == "accepted")
    ).scalar()
    return newest is not None and as_utc(newest) > as_utc(run_time)


def require_admin(request: Request, api_key: str | None = None) -> None:
    provided = api_key or request.headers.get("X-API-Key", "")
    if not settings.admin_api_key:
        raise HTTPException(status_code=503, detail="ADMIN_API_KEY is not configured")
    if not compare_digest(provided, settings.admin_api_key):
        raise HTTPException(status_code=403, detail="Invalid admin API key")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/periods/{period}/upload")
async def upload(period: str, request: Request, db=Depends(get_db)):
    try:
        validate_period(period)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    form = await request.form()
    require_admin(request, str(form.get("admin_api_key", "")))
    files = {}
    for name, value in form.multi_items():
        if name == "admin_api_key":
            continue
        if hasattr(value, "read"):
            files[name] = await value.read()
    count = ingest_files(db, period, files)
    return {"period": period, "records": count}


@app.post("/reconcile")
def reconcile_endpoint(
    request: Request,
    period: str = Query("2026-11"),
    x_api_key: str | None = Header(None),
    db=Depends(get_db),
):
    try:
        validate_period(period)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    require_admin(request, x_api_key)
    result = reconcile_period(db, period)
    return summary_payload(result)


@app.get("/api/summary")
def api_summary(period: str = Query("2026-11"), db=Depends(get_db)):
    return latest_run(db, period).summary


@app.get("/api/exceptions")
def api_exceptions(
    period: str = Query("2026-11"),
    issue_type: str | None = Query(None),
    priority: int | None = Query(None),
    db=Depends(get_db),
):
    query = select(ExceptionRecord).where(ExceptionRecord.period == period)
    if issue_type:
        query = query.where(ExceptionRecord.issue_type == issue_type)
    if priority is not None:
        query = query.where(ExceptionRecord.priority == priority)
    rows = db.execute(query.order_by(
        ExceptionRecord.priority,
        ExceptionRecord.issue_type,
        ExceptionRecord.order_id,
        ExceptionRecord.payment_id,
    )).scalars().all()
    return [
        {
            "issue_type": row.issue_type,
            "order_id": row.order_id,
            "payment_id": row.payment_id,
            "amount": row.amount,
            "explanation": row.explanation,
            "priority": row.priority,
            "linked": row.linked,
        }
        for row in rows
    ]


@app.get("/exceptions.csv")
def exceptions_csv(period: str = Query("2026-11"), db=Depends(get_db)):
    latest_run(db, period)
    path = output_path(period)
    if not path.exists():
        raise HTTPException(status_code=404, detail="No persisted exception CSV for this period")
    return FileResponse(path, media_type="text/csv", filename="exceptions.csv")


@app.post("/webhooks/payments")
async def webhook(request: Request, db=Depends(get_db)):
    return await handle_webhook(request, db, settings)


@app.get("/")
def dashboard(
    request: Request,
    period: str = Query("2026-11"),
    issue_type: str | None = Query(None),
    priority: int | None = Query(None),
    db=Depends(get_db),
):
    run = latest_run(db, period)
    summary = run.summary
    exception_rows = db.execute(
        select(ExceptionRecord)
        .where(ExceptionRecord.period == period)
        .order_by(
            ExceptionRecord.priority,
            ExceptionRecord.issue_type,
            ExceptionRecord.order_id,
            ExceptionRecord.payment_id,
        )
    ).scalars().all()
    exceptions = exception_rows
    if issue_type:
        exceptions = [item for item in exceptions if item.issue_type == issue_type]
    if priority is not None:
        exceptions = [item for item in exceptions if item.priority == priority]
    grouped = {}
    for item in exceptions:
        group = grouped.setdefault(item.issue_type, {
            "count": 0, "amount": 0, "priority": item.priority, "rows": []
        })
        group["count"] += 1
        group["amount"] += item.amount
        group["rows"].append(item)
    webhook_rows = db.execute(
        select(WebhookEvent).order_by(WebhookEvent.received_at.desc()).limit(50)
    ).scalars().all()
    counts = {
        status: db.execute(select(WebhookEvent).where(WebhookEvent.status == status)).all()
        for status in ("accepted", "duplicate", "rejected")
    }
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "period": period,
            "summary": summary,
            "grouped": grouped,
            "issue_types": sorted({item.issue_type for item in exception_rows}),
            "issue_type": issue_type,
            "priority": priority,
            "out_of_period": summary.get("out_of_period", []),
            "webhook_counts": {key: len(value) for key, value in counts.items()},
            "webhook_rows": webhook_rows,
            "format_rupees": rupees,
        },
    )
