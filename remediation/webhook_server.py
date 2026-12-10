"""HTTP entry point: Alertmanager POSTs alert batches to /alerts."""
import logging
import os

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from remediation_bot import Remediator, Settings, load_clients

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("webhook")

app = FastAPI(title="remediation-bot")
_remediator: Remediator | None = None


def get_remediator() -> Remediator:
    """Created on first use, so importing this module needs no cluster."""
    global _remediator
    if _remediator is None:
        settings = Settings.from_env()
        log.info("starting remediator dry_run=%s namespaces=%s cooldown=%ss",
                 settings.dry_run, sorted(settings.allowed_namespaces), settings.cooldown_seconds)
        _remediator = Remediator(load_clients(), settings)
    return _remediator


class Alert(BaseModel):
    status: str = "firing"
    labels: dict[str, str] = {}
    annotations: dict[str, str] = {}
    fingerprint: str = ""


class AlertmanagerPayload(BaseModel):
    """The subset of Alertmanager's webhook payload (version 4) the bot uses."""
    status: str = "firing"
    alerts: list[Alert] = []


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/alerts")
def alerts(payload: AlertmanagerPayload):
    remediator = get_remediator()
    results = [remediator.handle(a.model_dump()).as_dict() for a in payload.alerts]
    return {"received": len(payload.alerts), "results": results}
