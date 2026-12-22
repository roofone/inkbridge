from fastapi.testclient import TestClient

from inkbridge.api.app import app


def test_health():
    assert TestClient(app).get("/health").json() == {"ok": True}


def test_redo_needs_clean_up_and_a_cleaned_page(monkeypatch, tmp_path):
    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.delenv("INKBRIDGE_CLEAN_UP", raising=False)
    client = TestClient(app)
    assert client.post("/redo", json={"record": "abc", "page": 1}).status_code == 404
    monkeypatch.setenv("INKBRIDGE_CLEAN_UP", "true")
    assert client.post("/redo", json={"record": "abc"}).status_code == 400
    r = client.post("/redo", json={"record": "abc", "page": 1})
    assert r.status_code == 404 and "no such page" in r.text
