"""First-run disclaimer: nothing opens until it is accepted, and a new version asks again."""
import pytest
from fastapi.testclient import TestClient

from app import legal
from app.services import terms

H = {"X-Requested-With": "coldbook"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    from app import main, scheduler

    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(terms, "_cache", None)  # undo the conftest default: not accepted yet
    with TestClient(main.app, base_url="http://localhost:8787") as c:
        yield c


def test_gate_until_accepted(client):
    assert not terms.accepted()
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/welcome"
    r = client.get("/api/portfolio")
    assert r.status_code == 403 and r.headers["X-Terms"] == "required"
    page = client.get("/welcome")
    assert page.status_code == 200 and "Limitation of liability" in page.text and "not liable" in page.text
    assert client.get("/api/terms").json()["accepted"] is False
    assert client.post("/api/terms/accept", json={"version": legal.TERMS_VERSION, "agree": False},
                       headers=H).status_code == 400
    assert client.post("/api/terms/accept", json={"version": "0", "agree": True}, headers=H).status_code == 409
    r = client.post("/api/terms/accept", json={"version": legal.TERMS_VERSION, "agree": True}, headers=H)
    assert r.status_code == 200 and r.json()["accepted"] is True
    assert terms.terms_path().exists()
    assert client.get("/api/portfolio").status_code == 200


def test_new_version_asks_again(client, monkeypatch):
    terms.accept()
    assert terms.accepted()
    monkeypatch.setattr(terms, "TERMS_VERSION", "999")
    assert not terms.accepted()
    assert client.get("/api/portfolio").status_code == 403


def test_disclaimer_file_matches_app():
    from app.config import ROOT

    md = (ROOT / "DISCLAIMER.md").read_text(encoding="utf-8")
    for title, paras in legal.TERMS:
        assert title in md
        for p in paras:
            assert p.replace('\\"', '"') in md, p[:60]
