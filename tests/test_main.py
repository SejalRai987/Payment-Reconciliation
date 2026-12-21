from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Base, SessionLocal, engine
from app.models import ReconRun
from app.reconcile import ReconcileResult
import app.main as main_module


def setup_function() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    main_module.settings = Settings(
        webhook_secret="test-secret",
        admin_api_key="admin-key",
    )


def teardown_function() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def stored_summary() -> dict:
    return {
        "totals": {
            "expected": 100,
            "deductions": 10,
            "received": 20,
            "in_transit": 30,
            "exceptions": 40,
            "difference": 0,
        },
        "formatted": {
            "expected": "₹1.00",
            "deductions": "₹0.10",
            "received": "₹0.20",
            "in_transit": "₹0.30",
            "exceptions": "₹0.40",
            "difference": "₹0.00",
        },
        "exception_count": 0,
        "out_of_period_count": 0,
        "out_of_period": [],
        "unexplained_items": [],
    }


def add_run() -> None:
    db = SessionLocal()
    db.add(ReconRun(
        period="2026-11",
        created_at=datetime.now(timezone.utc),
        summary=stored_summary(),
        exception_count=0,
    ))
    db.commit()
    db.close()


def test_read_endpoints_use_persisted_run(monkeypatch) -> None:
    add_run()

    def fail_reconcile(*args, **kwargs):
        raise AssertionError("read endpoint should not reconcile")

    monkeypatch.setattr(main_module, "reconcile_period", fail_reconcile)
    with TestClient(main_module.app) as client:
        assert client.get("/api/summary?period=2026-11").json() == stored_summary()
        assert client.get("/").status_code == 200


def test_csv_endpoint_uses_persisted_file(monkeypatch, tmp_path) -> None:
    add_run()
    csv_path = tmp_path / "exceptions.csv"
    csv_path.write_text(
        "issue_type,order_id,payment_id,amount,explanation\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(main_module, "output_path", lambda period: csv_path)

    def fail_reconcile(*args, **kwargs):
        raise AssertionError("CSV endpoint should not reconcile")

    monkeypatch.setattr(main_module, "reconcile_period", fail_reconcile)
    with TestClient(main_module.app) as client:
        response = client.get("/exceptions.csv?period=2026-11")
        assert response.status_code == 200
        assert response.text.startswith("issue_type,order_id,payment_id")


def test_reconcile_requires_admin_key(monkeypatch) -> None:
    monkeypatch.setattr(
        main_module,
        "reconcile_period",
        lambda db, period: ReconcileResult([], {}, [], []),
    )
    with TestClient(main_module.app) as client:
        assert client.post("/reconcile?period=2026-11").status_code == 403
        response = client.post(
            "/reconcile?period=2026-11",
            headers={"X-API-Key": "admin-key"},
        )
        assert response.status_code == 200


def test_invalid_period_returns_clear_400() -> None:
    add_run()
    with TestClient(main_module.app) as client:
        response = client.get("/api/summary?period=garbage")
        assert response.status_code == 400
        assert "YYYY-MM" in response.json()["detail"]
