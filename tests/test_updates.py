"""The check for a newer version: compares with the running one, stays quiet on failure, can be turned off."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlmodel import Session, create_engine
from sqlmodel.pool import StaticPool

from app import db, demo, main, release_notes, scheduler
from app.services import updates

ZIP = "https://github.com/gkhairallah/coldbook/releases/download/v1.10.0/Coldbook_1.10.0.build99.zip"


def release(tag="v1.10.0", url=ZIP):
    return {"tag_name": tag, "published_at": "2026-12-30T10:00:00Z", "assets": [{"browser_download_url": url}]}


@pytest.fixture
def client(monkeypatch):
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    db.set_engine(eng)
    db.init_db()
    monkeypatch.setattr(scheduler, "start", lambda: None)
    monkeypatch.setattr(release_notes, "version", lambda: "1.9.0")
    with TestClient(main.app, base_url="http://127.0.0.1:8787", headers={"X-Requested-With": "coldbook"}) as c:
        yield c


@respx.mock
def test_a_newer_release_shows_up(client):
    route = respx.get(updates.API_URL).mock(return_value=httpx.Response(200, json=release()))
    assert client.get("/api/about").json()["update"]["available"] is False and not route.called  # pages never ask
    scheduler.run_update_check()
    up = client.get("/api/about").json()["update"]
    assert up["available"] and up["latest"] == "1.10.0" and up["current"] == "1.9.0"  # 1.10 > 1.9: numbers, not text
    assert up["download_url"] == ZIP and up["notes_url"].endswith("/releases/tag/v1.10.0")
    sent = route.calls[0].request
    assert "1.9.0" not in str(sent.headers) + str(sent.url) and not sent.content
    scheduler.run_update_check()
    assert route.call_count == 1  # once a day


@respx.mock
@pytest.mark.parametrize("tag", ["v1.9.0", "v1.8.12"])
def test_same_or_older_release_is_not_an_update(client, tag):
    respx.get(updates.API_URL).mock(return_value=httpx.Response(200, json=release(tag)))
    assert client.post("/api/updates/check").json()["available"] is False


@respx.mock
def test_links_stay_on_the_project(client):
    respx.get(updates.API_URL).mock(return_value=httpx.Response(200, json=release(url="https://example.com/x.zip")))
    assert client.post("/api/updates/check").json()["download_url"] == updates.SITE + "/latest"


@respx.mock
@pytest.mark.parametrize("answer", [
    httpx.Response(403), httpx.Response(500), httpx.Response(200, text="<html>"), httpx.Response(200, json=[]),
    httpx.Response(200, json=release("nightly")), httpx.ConnectError("offline")])
def test_failure_keeps_the_last_answer(client, answer):
    route = respx.get(updates.API_URL).mock(return_value=httpx.Response(200, json=release()))
    client.post("/api/updates/check")
    route.mock(**({"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}))
    r = client.post("/api/updates/check")
    assert r.status_code == 502 and r.json()["detail"]
    assert client.get("/api/about").json()["update"]["latest"] == "1.10.0"


@respx.mock
def test_switch_off(client):
    route = respx.get(updates.API_URL).mock(return_value=httpx.Response(200, json=release()))
    client.post("/api/updates/check")
    up = client.put("/api/updates", json={"on": False}).json()
    assert up["on"] is False and up["available"] is False
    with Session(db.get_engine()) as s:
        assert not updates.due(s, datetime.now(timezone.utc) + timedelta(days=9))
    assert client.post("/api/updates/check").status_code == 409
    assert route.call_count == 1
    assert client.put("/api/updates", json={"on": True}).json()["available"] is True
    assert route.call_count == 2


def test_due_once_a_day_and_never_in_demo(client, monkeypatch):
    with Session(db.get_engine()) as s:
        now = datetime.now(timezone.utc)
        updates._put(s, updates.CACHE, '{"version": "1.10.0", "checked": "%s"}' % now.isoformat())
        assert not updates.due(s, now + timedelta(hours=6)) and updates.due(s, now + timedelta(hours=24))
        monkeypatch.setattr(demo, "ACTIVE", True)
        assert not updates.due(s, now + timedelta(hours=24)) and not updates.status(s)["available"]
        assert demo.blocked_reason("POST", "/api/updates/check") and demo.blocked_reason("PUT", "/api/updates")
