import json
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

import app.main as main_module
from app.database import init_db
from app.models import Adjustment, AuditEvent, Explanation


def make_api(tmp_path, monkeypatch, name="explanations.db"):
    db_path = tmp_path / name

    def test_init_db(database_url=None):
        return init_db(f"sqlite:///{db_path}")

    monkeypatch.setattr(main_module, "init_db", test_init_db)
    return TestClient(main_module.app), db_path


def ingest_and_run(client):
    content = (
        "student_id,marker_id,subject,raw_score\n"
        + "".join(f"H{i:02d},HIGH,Math,100\n" for i in range(20))
        + "".join(f"L{i:02d},LOW,Math,50\n" for i in range(20))
    )
    response = client.post("/batches", files={"file": ("scores.csv", content.encode(), "text/csv")})
    assert response.status_code == 201
    batch_id = response.json()["id"]
    assert client.post(f"/batches/{batch_id}/run").status_code == 200
    return batch_id


def test_template_explanation_passes_and_audit_is_recorded(tmp_path, monkeypatch):
    client, db_path = make_api(tmp_path, monkeypatch)
    monkeypatch.setenv("EXPLANATION_PROVIDER", "template")
    batch_id = ingest_and_run(client)

    response = client.post(f"/batches/{batch_id}/explanations")
    assert response.status_code == 200
    rows = response.json()
    assert rows
    assert all(row["status"] == "PROPOSED" for row in rows)

    explanation_rows = client.get(f"/batches/{batch_id}/explanations")
    assert explanation_rows.status_code == 200
    assert len(explanation_rows.json()) == len(rows)

    _, factory = init_db(f"sqlite:///{db_path}")
    session = factory()
    assert session.query(Explanation).filter_by(batch_id=batch_id).count() == len(rows)
    assert session.query(AuditEvent).filter_by(batch_id=batch_id, event_type="EXPLANATION_PROPOSED").count() == len(rows)
    session.close()


def test_api_output_with_invented_number_is_rejected(tmp_path, monkeypatch):
    client, db_path = make_api(tmp_path, monkeypatch)
    batch_id = ingest_and_run(client)
    monkeypatch.setenv("EXPLANATION_PROVIDER", "api")
    monkeypatch.setenv("EXPLANATION_API_KEY", "test-secret")

    def fake_post(*args, **kwargs):
        return httpx.Response(200, json={"text": "The marker adjusted 9999 scripts from facts supplied earlier."})

    monkeypatch.setattr(httpx, "post", fake_post)
    response = client.post(f"/batches/{batch_id}/explanations")
    assert response.status_code == 200
    assert all(row["status"] == "REJECTED_BY_CHECK" for row in response.json())


def test_api_failure_changes_nothing(tmp_path, monkeypatch):
    client, db_path = make_api(tmp_path, monkeypatch)
    batch_id = ingest_and_run(client)
    monkeypatch.setenv("EXPLANATION_PROVIDER", "api")
    monkeypatch.setenv("EXPLANATION_API_KEY", "test-secret")

    def fake_post(*args, **kwargs):
        return httpx.Response(500, json={"error": "mock failure"})

    monkeypatch.setattr(httpx, "post", fake_post)
    response = client.post(f"/batches/{batch_id}/explanations")
    assert response.status_code == 502

    _, factory = init_db(f"sqlite:///{db_path}")
    session = factory()
    assert session.query(Explanation).filter_by(batch_id=batch_id).count() == 0
    assert session.query(AuditEvent).filter_by(batch_id=batch_id, event_type="EXPLANATION_PROPOSED").count() == 0
    assert session.query(Adjustment).filter_by(batch_id=batch_id).filter(Adjustment.status == "PROPOSED").count() > 0
    session.close()


def test_explanations_do_not_change_export_bytes(tmp_path, monkeypatch):
    client, db_path = make_api(tmp_path, monkeypatch, "export-explanations.db")
    batch_id = ingest_and_run(client)

    pairs = {(row["marker_id"], row["subject"] ) for row in client.get(f"/batches/{batch_id}/adjustments").json()}
    for marker_id, subject in sorted(pairs):
        assert client.post(f"/batches/{batch_id}/review", json={
            "marker_id": marker_id, "subject": subject, "decision": "APPROVED", "reviewer": "Reviewer"
        }).status_code == 200

    assert client.post(f"/batches/{batch_id}/export").status_code == 200
    before = client.get(f"/batches/{batch_id}/export/download").text
    assert client.post(f"/batches/{batch_id}/explanations").status_code == 200
    after = client.get(f"/batches/{batch_id}/export/download").text
    assert after == before
