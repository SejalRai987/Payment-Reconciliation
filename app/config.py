from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import os


IST = timezone(timedelta(hours=5, minutes=30))


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "sqlite:///./reconciliation.db")
    webhook_secret: str = os.getenv("WEBHOOK_SECRET", "dev-secret")
    admin_api_key: str = os.getenv("ADMIN_API_KEY", "")
    settlement_lag_days: int = 2
    settlement_grace_days: int = 2
    cod_sla_days: int = 10
    money_tolerance_paise: int = 0


def period_bounds(period: str) -> tuple[datetime, datetime]:
    year, month = (int(part) for part in period.split("-"))
    start = datetime(year, month, 1, tzinfo=IST)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=IST)
    else:
        end = datetime(year, month + 1, 1, tzinfo=IST)
    return start, end
