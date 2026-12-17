"""Local dashboard boundaries and evidence."""
import pytest
from fastapi.testclient import TestClient

from demo.dashboard import server


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(server, "ROOT", tmp_path)
    monkeypatch.setattr(server, "run", server.Run())
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    return TestClient(server.app)


HEADERS = {"origin": "http://testserver", "x-driftpilot": "shipdesk"}


def test_recording_is_available_without_credentials(client):
    assert client.get("/state").json() == {"live": None, "configured": False}
    data = client.get("/recording.json").json()
    assert data["complete"] and data["checks"] == 28
    versions = data["versions"]
    for v in ("v2", "v3"):
        assert versions[v]["board"] == versions["v1"]["board"]
        assert versions[v]["summaries"][-1][0] == 0
        assert versions[v]["error"] and versions[v]["patch"]
    assert client.post("/run", headers=HEADERS).status_code == 400


def test_foreign_requests_rejected(client):
    assert client.post("/run").status_code == 403
    headers = {**HEADERS, "origin": "https://outside.invalid"}
    assert client.post("/run", headers=headers).status_code == 403
    assert client.get("/state", headers={"host": "outside.invalid"}).status_code == 400
    assert client.get("/.env").status_code == 404


def test_run_is_exclusive_and_key_stays_private(client, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "fixture-secret")
    monkeypatch.setattr(server.Run, "execute", lambda self, key: None)
    assert client.post("/run", headers=HEADERS).status_code == 200
    assert client.post("/run", headers=HEADERS).status_code == 409
    state = client.get("/state")
    assert state.json()["live"]["running"]
    assert "fixture-secret" not in state.text


def test_failed_repair_is_visible_without_raw_logs():
    data = server.parse(["v2: fields", "    Summary: 3 breaking, 0 risky, 3 safe",
                         "internal details: cannot reach Groq (ConnectError)",
                         "    [FAIL] fix failed"])
    assert data["reason"] == "Groq connection failed"
    assert data["failure"] == "fix failed"
    assert not data.get("complete")
    assert "internal details" not in str(data)



def test_unverified_patch_and_reason_are_distinct_from_success():
    data = server.parse([
        "v2: fields",
        "    remains shipment: verify command failed",
        "Unverified proposal:",
        "--- before",
        "+++ after",
        "-old",
        "+new",
        "End of proposal",
        "    [FAIL] model repair verified",
    ])
    assert data["reason"] == "ShipDesk tests rejected the patch"
    assert data["versions"]["v2"]["unverified"]
    assert data["versions"]["v2"]["patch"][-1] == "+new"
    assert not data.get("complete")
