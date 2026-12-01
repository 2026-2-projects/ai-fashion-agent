from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.agent.tools.calendar import get_calendar_events
from app.api.v1 import calendar as calendar_api
from app.core import config as settings
from app.core.database import engine, get_db
from app.main import app
from app.services.google_calendar import (
    CALENDAR_EVENTS_SCOPE,
    CalendarNotConnectedError,
    CalendarRevocationIncompleteError,
    OAuthTokens,
    disconnect_calendar,
    load_oauth_config,
    save_connection,
)


@pytest.fixture
def calendar_environment(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr(
        settings,
        "GOOGLE_REDIRECT_URI",
        "http://localhost:8000/api/v1/calendar/oauth/callback",
    )
    monkeypatch.setattr(settings, "GOOGLE_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())

    with engine.connect() as connection:
        transaction = connection.begin()

        def override_db():
            with Session(
                bind=connection,
                join_transaction_mode="create_savepoint",
            ) as session:
                yield session

        app.dependency_overrides[get_db] = override_db
        try:
            with TestClient(app) as client:
                yield client, connection
        finally:
            app.dependency_overrides.pop(get_db, None)
            transaction.rollback()


def signup_and_login(client: TestClient) -> dict:
    email = f"calendar-{uuid4().hex}@example.com"
    password = "TestPassword123!"
    assert (
        client.post(
            "/api/v1/auth/signup",
            json={"email": email, "password": password},
        ).status_code
        == 201
    )
    response = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert response.status_code == 200
    return {
        "id": response.json()["id"],
        "email": email,
        "password": password,
        "headers": {"X-CSRF-Token": response.json()["csrf_token"]},
    }


def test_oauth_state_encrypted_storage_and_user_isolation(
    calendar_environment,
    monkeypatch,
) -> None:
    client, connection = calendar_environment
    assert client.get("/api/v1/calendar/connection").status_code == 401

    first = signup_and_login(client)
    assert client.post("/api/v1/calendar/oauth/start").status_code == 403

    start = client.post("/api/v1/calendar/oauth/start", headers=first["headers"])
    assert start.status_code == 200
    state_value = parse_qs(urlsplit(start.json()["authorization_url"]).query)["state"][0]

    wrong_state = client.get(
        "/api/v1/calendar/oauth/callback",
        params={"state": "wrong", "code": "one-time-code"},
    )
    assert wrong_state.status_code == 400

    start = client.post("/api/v1/calendar/oauth/start", headers=first["headers"])
    state_value = parse_qs(urlsplit(start.json()["authorization_url"]).query)["state"][0]
    tokens = OAuthTokens(
        access_token="access-secret",
        refresh_token="refresh-secret",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        scopes=frozenset({CALENDAR_EVENTS_SCOPE}),
    )
    monkeypatch.setattr(calendar_api, "exchange_authorization_code", lambda *args: tokens)

    callback = client.get(
        "/api/v1/calendar/oauth/callback",
        params={"state": state_value, "code": "one-time-code"},
    )
    assert callback.status_code == 200
    assert callback.json() == {"connected": True, "scope": CALENDAR_EVENTS_SCOPE}

    stored = (
        connection.execute(
            text("""
            SELECT access_token_encrypted, refresh_token_encrypted
            FROM google_calendar_connections WHERE user_id = :user_id
        """),
            {"user_id": first["id"]},
        )
        .mappings()
        .one()
    )
    assert stored["access_token_encrypted"] != "access-secret"
    assert stored["refresh_token_encrypted"] != "refresh-secret"
    assert "access-secret" not in stored["access_token_encrypted"]
    assert client.get("/api/v1/calendar/connection").json()["connected"] is True

    second = signup_and_login(client)
    assert second["id"] != first["id"]
    assert client.get("/api/v1/calendar/connection").json() == {
        "connected": False,
        "scope": None,
        "token_expires_at": None,
    }
    unconnected = client.get("/api/v1/calendar/events", params={"date": "2026-11-03"})
    assert unconnected.status_code == 409


def test_oauth_denial_consumes_state(calendar_environment) -> None:
    client, _ = calendar_environment
    account = signup_and_login(client)
    start = client.post("/api/v1/calendar/oauth/start", headers=account["headers"])
    state_value = parse_qs(urlsplit(start.json()["authorization_url"]).query)["state"][0]

    denied = client.get(
        "/api/v1/calendar/oauth/callback",
        params={"state": state_value, "error": "access_denied"},
    )
    assert denied.status_code == 400
    assert denied.json()["detail"] == "Google Calendar 연결이 취소되었습니다."

    replayed = client.get(
        "/api/v1/calendar/oauth/callback",
        params={"state": state_value, "code": "one-time-code"},
    )
    assert replayed.status_code == 400


def test_expired_token_refreshes_before_event_read_and_disconnects(
    calendar_environment,
) -> None:
    client, connection = calendar_environment
    account = signup_and_login(client)
    config = load_oauth_config()

    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        save_connection(
            db,
            account["id"],
            OAuthTokens(
                access_token="expired-access",
                refresh_token="refresh-secret",
                expires_at=datetime.now(UTC) - timedelta(minutes=5),
                scopes=frozenset({CALENDAR_EVENTS_SCOPE}),
            ),
            config,
        )
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            if request.url.path == "/token":
                form = parse_qs(request.content.decode())
                assert form["refresh_token"] == ["refresh-secret"]
                return httpx.Response(
                    200,
                    json={
                        "access_token": "fresh-access",
                        "expires_in": 3600,
                        "token_type": "Bearer",
                    },
                )
            assert request.headers["Authorization"] == "Bearer fresh-access"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "event-1",
                            "summary": "발표",
                            "start": {"dateTime": "2026-11-03T14:00:00+09:00"},
                            "end": {"dateTime": "2026-11-03T15:00:00+09:00"},
                        }
                    ]
                },
            )

        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            events = get_calendar_events(db, account["id"], "2026-11-03", http=http)

        assert [request.url.path for request in calls] == [
            "/token",
            "/calendar/v3/calendars/primary/events",
        ]
        assert events[0]["title"] == "발표"

        other = signup_and_login(client)
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(CalendarNotConnectedError):
                get_calendar_events(db, other["id"], "2026-11-03", http=http)

        def revoke(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/revoke"
            assert parse_qs(request.content.decode())["token"] == ["refresh-secret"]
            return httpx.Response(200)

        with httpx.Client(transport=httpx.MockTransport(revoke)) as http:
            assert disconnect_calendar(db, account["id"], http) is True
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM google_calendar_connections WHERE user_id = :user_id"),
                {"user_id": account["id"]},
            ).scalar_one()
            == 0
        )


def test_disconnect_deletes_local_tokens_when_google_is_unreachable(calendar_environment) -> None:
    client, connection = calendar_environment
    account = signup_and_login(client)
    config = load_oauth_config()

    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        save_connection(
            db,
            account["id"],
            OAuthTokens(
                access_token="access-secret",
                refresh_token="refresh-secret",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=frozenset({CALENDAR_EVENTS_SCOPE}),
            ),
            config,
        )

        def unreachable(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("sensitive upstream detail", request=request)

        with httpx.Client(transport=httpx.MockTransport(unreachable)) as http:
            with pytest.raises(CalendarRevocationIncompleteError) as error:
                disconnect_calendar(db, account["id"], http)

        assert "sensitive" not in str(error.value)
        assert (
            connection.execute(
                text("SELECT COUNT(*) FROM google_calendar_connections WHERE user_id = :user_id"),
                {"user_id": account["id"]},
            ).scalar_one()
            == 0
        )


@pytest.fixture
def calendar_with_upstream(calendar_environment, monkeypatch):
    client, connection = calendar_environment
    user_id = signup_and_login(client)["id"]
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        save_connection(
            db,
            user_id,
            OAuthTokens(
                access_token="test-access",
                refresh_token="test-initial-refresh",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=frozenset({CALENDAR_EVENTS_SCOPE}),
            ),
            load_oauth_config(),
        )
    requests = []
    responses = []

    def handler(request):
        requests.append(request)
        return responses.pop(0)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:

        def read_events(db, user_id, day):
            return get_calendar_events(db, user_id, day, http=http)

        monkeypatch.setattr(calendar_api, "get_calendar_events", read_events)
        yield client, connection, user_id, http, requests, responses


# Calendar web Tool: k-dev178, daf100150799, test_refresh_rotation_and_event_details.
def test_rotated_refresh_token_is_reused_by_the_tool(calendar_with_upstream):
    client, connection, user_id, http, requests, responses = calendar_with_upstream
    day = "2026-11-03"

    def expire_token():
        connection.execute(
            text(
                "UPDATE google_calendar_connections SET token_expires_at = :expiry "
                "WHERE user_id = :uid"
            ),
            {"expiry": datetime.now(UTC) - timedelta(minutes=5), "uid": user_id},
        )

    renewed = {"access_token": "test-renewed", "token_type": "Bearer", "expires_in": 3600}
    start, end = day + "T19:00:00+09:00", day + "T20:00:00+09:00"
    event = {
        "id": "dinner",
        "summary": "저녁 약속",
        "location": "전주 한옥마을",
        "start": {"dateTime": start},
        "end": {"dateTime": end},
        "description": "private test description",
        "attendees": [{"email": "test@example.com"}],
    }
    responses.extend(
        [
            httpx.Response(200, json={**renewed, "refresh_token": "test-rotated"}),
            httpx.Response(200, json={"items": [event]}),
            httpx.Response(200, json={**renewed, "access_token": "test-later"}),
            httpx.Response(200, json={"items": []}),
        ]
    )
    expire_token()
    result = client.get("/api/v1/calendar/events", params={"date": day})
    assert result.status_code == 200
    assert result.json() == [
        {
            "id": "dinner",
            "title": "저녁 약속",
            "location": "전주 한옥마을",
            "start": start,
            "end": end,
            "all_day": False,
        }
    ]
    assert "test-renewed" not in result.text and "test-rotated" not in result.text

    expire_token()
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        assert get_calendar_events(db, user_id, day, http=http) == []

    events_path = "/calendar/v3/calendars/primary/events"
    assert [(req.method, req.url.path) for req in requests] == [
        ("POST", "/token"),
        ("GET", events_path),
        ("POST", "/token"),
        ("GET", events_path),
    ]
    assert parse_qs(requests[0].content.decode())["refresh_token"] == ["test-initial-refresh"]
    assert parse_qs(requests[2].content.decode())["refresh_token"] == ["test-rotated"]
    assert requests[1].headers["Authorization"] == "Bearer test-renewed"
    assert requests[3].headers["Authorization"] == "Bearer test-later"


# Calendar web Tool (daf100150799) and CLI (86c5288f5a37) both reject a repeated page.
def test_repeated_calendar_page_stops_after_two_reads(calendar_with_upstream):
    client, _, _, _, requests, responses = calendar_with_upstream
    responses.extend(
        httpx.Response(200, json={"items": [], "nextPageToken": "same-page"}) for _ in range(2)
    )
    result = client.get("/api/v1/calendar/events", params={"date": "2026-11-03"})
    assert result.status_code == 502
    assert [req.url.params.get("pageToken") for req in requests] == [None, "same-page"]
    assert "same-page" not in result.text


# Web Tool quotaExceeded and CLI userRateLimitExceeded have the same public outcome.
@pytest.mark.parametrize("reason", ["quotaExceeded", "userRateLimitExceeded"])
def test_calendar_quota_403_returns_429(calendar_with_upstream, reason):
    client, _, _, _, requests, responses = calendar_with_upstream
    responses.append(
        httpx.Response(
            403,
            json={
                "error": {"message": "private-provider-detail", "errors": [{"reason": reason}]},
            },
        )
    )
    result = client.get("/api/v1/calendar/events", params={"date": "2026-11-03"})
    assert result.status_code == 429
    assert "한도" in result.json()["detail"]
    assert "private-provider-detail" not in result.text
    assert len(requests) == 1


# Calendar web Tool, daf100150799: date and method contracts also hold without provider access.
def test_calendar_rejects_invalid_date_missing_config_and_event_writes(
    calendar_environment, monkeypatch
):
    client, _ = calendar_environment
    account = signup_and_login(client)
    invalid_date = client.get("/api/v1/calendar/events", params={"date": "2026-02-30"})
    assert invalid_date.status_code == 422
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    assert (
        client.post("/api/v1/calendar/oauth/start", headers=account["headers"]).status_code == 503
    )
    for method in ("POST", "PATCH", "DELETE"):
        assert (
            client.request(
                method, "/api/v1/calendar/events", headers=account["headers"]
            ).status_code
            == 405
        )
