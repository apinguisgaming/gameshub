"""Integration tests for GCP Starter Tier glue in flask_app.py and base.html."""
import pytest

from apps.auth.decorators import invalidate_auth_cache
from engine.sse import get_sse_broker
from flask_app import app
import storage


@pytest.fixture
def signed_in_client(tmp_path, monkeypatch):
    db = storage.SQLiteStorage(tmp_path / "gcp_glue.db")
    monkeypatch.setattr(storage, "_storage_instance", db)
    invalidate_auth_cache()
    user_id = db.create_user("SseTester", "unused")
    token = db.create_session_token(user_id)
    client = app.test_client()
    yield client, token
    invalidate_auth_cache()


def test_sse_events_endpoint_requires_auth(signed_in_client):
    client, _ = signed_in_client
    resp = client.get("/api/events/connect_four/ABCD")
    assert resp.status_code == 401


def test_sse_events_endpoint_streams_headers_and_initial_events(signed_in_client):
    client, token = signed_in_client
    channel = "connect_four-GLUE1"
    broker = get_sse_broker()

    resp = client.get(
        f"/api/events/connect_four/glue1?token={token}",
        buffered=False,
    )
    try:
        assert resp.status_code == 200
        assert resp.mimetype == "text/event-stream"
        assert "no-cache" in resp.headers.get("Cache-Control", "")
        assert resp.headers.get("X-Accel-Buffering") == "no"

        iterator = iter(resp.response)
        first = next(iterator).decode("utf-8")
        second = next(iterator).decode("utf-8")
        assert "event: connected" in first
        assert "event: presence" in second
        assert '"SseTester"' in second

        broker.publish(channel, "state-update", {"_room_version": 7})
        third = next(iterator).decode("utf-8")
        assert "event: state-update" in third
        assert '"_room_version":7' in third
    finally:
        resp.close()


def test_gamehub_config_exposes_sse_and_asset_base_url(signed_in_client, monkeypatch):
    client, token = signed_in_client
    monkeypatch.setenv("REALTIME_BACKEND", "sse")
    monkeypatch.setattr("flask_app.ASSET_BASE_URL", "https://cdn.example.pages.dev")

    resp = client.get(f"/connect-four/?token={token}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert 'realtimeTransport: "sse"' in html
    assert "sseAvailable: true" in html
    assert 'assetBaseUrl: "https://cdn.example.pages.dev"' in html
    assert "js.pusher.com/7.0/pusher.min.js" not in html
