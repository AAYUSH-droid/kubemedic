from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import webhook_server
from remediation_bot import Clients, Remediator, Settings


@pytest.fixture
def client(monkeypatch):
    fake = Clients(core=MagicMock(), apps=MagicMock(), autoscaling=MagicMock())
    monkeypatch.setattr(webhook_server, "_remediator", Remediator(fake, Settings(dry_run=True)))
    return TestClient(webhook_server.app)


# Trimmed copy of a real Alertmanager webhook payload.
PAYLOAD = {
    "version": "4",
    "status": "firing",
    "receiver": "remediation-bot",
    "groupLabels": {"alertname": "HighErrorRate"},
    "alerts": [
        {
            "status": "firing",
            "labels": {"alertname": "HighErrorRate", "namespace": "app", "severity": "warning"},
            "annotations": {"summary": "5xx rate above 5%"},
            "startsAt": "2026-12-10T10:00:00Z",
            "fingerprint": "abc123",
        },
        {
            "status": "resolved",
            "labels": {"alertname": "KubePodCrashLooping", "namespace": "app", "pod": "p"},
            "fingerprint": "def456",
        },
    ],
}


def test_alerts_endpoint_handles_each_alert(client):
    resp = client.post("/alerts", json=PAYLOAD)
    assert resp.status_code == 200
    body = resp.json()
    assert body["received"] == 2
    assert [r["result"] for r in body["results"]] == ["alert_only", "skipped"]


def test_empty_payload(client):
    assert client.post("/alerts", json={}).json() == {"received": 0, "results": []}


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_metrics_exposes_action_counter(client):
    client.post("/alerts", json=PAYLOAD)
    assert "remediation_actions_total" in client.get("/metrics").text
