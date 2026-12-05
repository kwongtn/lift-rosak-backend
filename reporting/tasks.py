from django.db import OperationalError

from reporting.services import faults
from rosak.celery import app as celery_app


@celery_app.task(
    bind=True,
    name="reporting.tasks.sweep_asset_issues",
    autoretry_for=(OperationalError,),
    max_retries=3,
    retry_backoff=True,
    retry_backoff_max=600,
)
def sweep_asset_issues(self) -> int:
    """Hourly (`rosak/celery.py`): the 72-hour close of quiet one-report issues.
    Idempotent; closes nothing while `ASSET_FAULTS` is off. A dropped database
    connection is retried at most 3 times. Returns how many issues it closed."""
    return faults.sweep()
