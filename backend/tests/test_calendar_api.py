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
        scope_from_response=True,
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
                scope_from_response=True,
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
                scope_from_response=True,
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
                scope_from_response=True,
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


def _seed_calendar(connection, user_id):
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        save_connection(
            db,
            user_id,
            OAuthTokens(
                access_token="fixture-access",
                refresh_token="fixture-refresh",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=frozenset({CALENDAR_EVENTS_SCOPE}),
                scope_from_response=True,
            ),
            load_oauth_config(),
        )


def _calendar_row(connection, user_id):
    return connection.execute(
        text(
            "SELECT access_token_encrypted, refresh_token_encrypted, scope, updated_at, "
            "token_expires_at, verified_token_pair_sha256 "
            "FROM google_calendar_connections WHERE user_id = :uid"
        ),
        {"uid": user_id},
    ).one_or_none()


def _start_calendar(client, account):
    response = client.post("/api/v1/calendar/oauth/start", headers=account["headers"])
    assert response.status_code == 200
    return parse_qs(urlsplit(response.json()["authorization_url"]).query)


def _mock_calendar_grant(monkeypatch, payload):
    requests = []
    original = calendar_api.exchange_authorization_code

    def exchange(_http, config, code, *args, **kwargs):
        def respond(req):
            requests.append(parse_qs(req.content.decode()))
            return httpx.Response(200, json=payload)

        with httpx.Client(transport=httpx.MockTransport(respond)) as mock:
            return original(mock, config, code, *args, **kwargs)

    monkeypatch.setattr(calendar_api, "exchange_authorization_code", exchange)
    return requests


def test_authorization_round_trip_uses_s256(calendar_environment, monkeypatch):
    import base64
    import hashlib

    client, _ = calendar_environment
    query = _start_calendar(client, signup_and_login(client))
    assert query.get("code_challenge_method") == ["S256"]
    requests = _mock_calendar_grant(
        monkeypatch,
        {
            "access_token": "fixture-new-access",
            "refresh_token": "fixture-new-refresh",
            "scope": CALENDAR_EVENTS_SCOPE,
            "token_type": "Bearer",
            "expires_in": 3600,
        },
    )
    callback = client.get(
        "/api/v1/calendar/oauth/callback",
        params={"state": query["state"][0], "code": "fixture-code"},
    )
    assert callback.status_code == 200
    assert len(requests) == 1
    verifier = requests[0]["code_verifier"][0]
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    assert 43 <= len(verifier) <= 128
    assert query["code_challenge"] == [expected.rstrip(b"=").decode("ascii")]
    assert "code_verifier" not in query


@pytest.mark.parametrize(
    "grant", ["missing-scope", "extra-scope", "wrong-scope", "missing-refresh"]
)
def test_incomplete_reauthorization_preserves_both_connections(
    calendar_environment, monkeypatch, grant
):
    client, connection = calendar_environment
    other = signup_and_login(client)
    account = signup_and_login(client)
    ids = [other["id"], account["id"]]
    for user_id in ids:
        _seed_calendar(connection, user_id)
    before = [_calendar_row(connection, uid) for uid in ids]
    response = {
        "access_token": "fixture-new-access",
        "refresh_token": "fixture-new-refresh",
        "scope": CALENDAR_EVENTS_SCOPE,
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    if grant == "missing-scope":
        del response["scope"]
    elif grant == "missing-refresh":
        del response["refresh_token"]
    elif grant == "wrong-scope":
        response["scope"] = "https://www.googleapis.com/auth/calendar.events"
    else:
        response["scope"] += " https://www.googleapis.com/auth/calendar.events"
    _mock_calendar_grant(monkeypatch, response)
    query = _start_calendar(client, account)
    callback = client.get(
        "/api/v1/calendar/oauth/callback",
        params={"state": query["state"][0], "code": "fixture-code"},
    )
    assert callback.status_code == 400
    assert [_calendar_row(connection, uid) for uid in ids] == before
    assert client.get("/api/v1/calendar/connection").json()["connected"] is True


def test_consent_denial_has_private_response_headers(calendar_environment):
    client, _ = calendar_environment
    query = _start_calendar(client, signup_and_login(client))
    result = client.get(
        "/api/v1/calendar/oauth/callback",
        params={"state": query["state"][0], "error": "access_denied"},
    )
    assert result.status_code == 400
    assert result.headers.get("cache-control") == "no-store"
    assert result.headers.get("referrer-policy") == "no-referrer"


def test_historical_non_readonly_connection_requires_new_consent(calendar_environment, monkeypatch):
    client, connection = calendar_environment
    user = signup_and_login(client)
    _seed_calendar(connection, user["id"])
    connection.execute(
        text("UPDATE google_calendar_connections SET scope = :scope WHERE user_id = :uid"),
        {"scope": CALENDAR_EVENTS_SCOPE + " legacy-grant", "uid": user["id"]},
    )
    assert client.get("/api/v1/calendar/connection").json()["connected"] is False
    # No provider call is needed to classify a stored grant.
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        from app.services.google_calendar import CalendarAuthorizationError, get_access_token

        with httpx.Client(
            transport=httpx.MockTransport(lambda _: pytest.fail("unexpected network"))
        ) as http:
            with pytest.raises(CalendarAuthorizationError):
                get_access_token(db, user["id"], http)


@pytest.mark.parametrize("outcome", ["denied", "provider-unavailable"])
def test_unsuccessful_consent_leaves_existing_snapshot(calendar_environment, monkeypatch, outcome):
    from app.services.google_calendar import CalendarExternalError

    client, connection = calendar_environment
    other = signup_and_login(client)
    account = signup_and_login(client)
    ids = [other["id"], account["id"]]
    for uid in ids:
        _seed_calendar(connection, uid)
    before = [_calendar_row(connection, uid) for uid in ids]
    query = _start_calendar(client, account)
    params = {"state": query["state"][0]}
    if outcome == "denied":
        params["error"] = "access_denied"

        def exchange(*_):
            pytest.fail("Denial must never contact the provider")
    else:
        params["code"] = "fixture-code"

        def exchange(*_):
            raise CalendarExternalError("fixture provider unavailable")

    monkeypatch.setattr(calendar_api, "exchange_authorization_code", exchange)
    response = client.get("/api/v1/calendar/oauth/callback", params=params)
    assert response.status_code == (400 if outcome == "denied" else 502)
    assert response.headers["cache-control"] == "no-store"
    assert [_calendar_row(connection, uid) for uid in ids] == before


def test_failed_refresh_keeps_existing_token_pair(calendar_environment):
    from app.services.google_calendar import CalendarAuthorizationError, get_access_token

    client, connection = calendar_environment
    account = signup_and_login(client)
    uid = account["id"]
    _seed_calendar(connection, uid)
    connection.execute(
        text("UPDATE google_calendar_connections SET token_expires_at=now() WHERE user_id=:uid"),
        {"uid": uid},
    )
    before = _calendar_row(connection, uid)
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(400))) as http:
            with pytest.raises(CalendarAuthorizationError):
                get_access_token(db, uid, http)
    assert _calendar_row(connection, uid) == before


def test_callback_with_trailing_slash_keeps_consent_out_of_redirects(calendar_environment):
    client, _ = calendar_environment
    query = _start_calendar(client, signup_and_login(client))
    response = client.get(
        "/api/v1/calendar/oauth/callback/",
        params={"state": query["state"][0], "error": "access_denied"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "location" not in response.headers
    assert response.headers["referrer-policy"] == "no-referrer"
    assert query["state"][0] not in response.text


@pytest.mark.parametrize("transition", ["logout", "switch"])
def test_finishing_a_login_session_cancels_its_pending_consent(calendar_environment, transition):
    client, connection = calendar_environment
    account = signup_and_login(client)
    _seed_calendar(connection, account["id"])
    before = _calendar_row(connection, account["id"])
    _start_calendar(client, account)
    if transition == "logout":
        assert client.post("/api/v1/auth/logout", headers=account["headers"]).status_code == 204
    else:
        signup_and_login(client)
    pending = connection.execute(
        text("SELECT count(*) FROM google_calendar_oauth_states WHERE user_id=:uid"),
        {"uid": account["id"]},
    ).scalar_one()
    assert pending == 0
    assert _calendar_row(connection, account["id"]) == before


def test_legacy_connection_without_scope_can_be_replaced_or_removed(
    calendar_environment, monkeypatch
):
    from app.services import google_calendar

    client, connection = calendar_environment
    account = signup_and_login(client)
    _seed_calendar(connection, account["id"])
    connection.execute(
        text("UPDATE google_calendar_connections SET scope=NULL WHERE user_id=:uid"),
        {"uid": account["id"]},
    )
    assert client.get("/api/v1/calendar/connection").json()["connected"] is False
    revoked = []
    monkeypatch.setattr(google_calendar, "revoke_token", lambda _http, _token: revoked.append(True))
    response = client.delete("/api/v1/calendar/connection", headers=account["headers"])
    assert response.status_code == 204
    assert revoked == [True]
    assert _calendar_row(connection, account["id"]) is None


def test_calendar_callback_query_remains_private_to_the_handler():
    import asyncio

    from starlette.responses import Response

    from app.core.calendar_privacy import CalendarPrivacyMiddleware

    received = []
    messages = []
    query = b"state=fixture-state&error=access_denied"

    async def handler(scope, receive, send):
        received.append(scope["query_string"])
        await Response()(scope, receive, send)

    async def capture(message):
        messages.append(message)

    async def empty_receive():
        return {"type": "http.request", "body": b""}

    outside = {"type": "http", "path": "/api/v1/calendar/oauth/callback", "query_string": query}
    asyncio.run(CalendarPrivacyMiddleware(handler)(outside, empty_receive, capture))
    assert received == [query]
    assert outside["query_string"] == b""
    assert dict(messages[0]["headers"])[b"cache-control"] == b"no-store"


def test_logout_clears_local_session_if_pending_store_is_unavailable(
    calendar_environment, monkeypatch
):
    from sqlalchemy.exc import OperationalError

    from app.api.v1 import auth

    client, _ = calendar_environment
    account = signup_and_login(client)

    def unavailable(*_):
        raise OperationalError("fixture store unavailable", None, RuntimeError())

    monkeypatch.setattr(auth, "cancel_session_authorization", unavailable)
    result = client.post("/api/v1/auth/logout", headers=account["headers"])
    assert result.status_code == 503
    assert client.get("/api/v1/auth/me").status_code == 401


@pytest.mark.parametrize("mode", ["cached", "expired", "forced"])
def test_legacy_readonly_text_requires_consent_before_any_provider_call(
    calendar_with_upstream, mode
):
    from app.services.google_calendar import CalendarAuthorizationError, get_access_token

    client, connection, uid, http, requests, _ = calendar_with_upstream
    expiry = datetime.now(UTC) + timedelta(hours=-1 if mode == "expired" else 1)
    connection.execute(
        text(
            "UPDATE google_calendar_connections SET verified_token_pair_sha256=NULL, "
            "token_expires_at=:expiry WHERE user_id=:uid"
        ),
        {"expiry": expiry, "uid": uid},
    )
    before = _calendar_row(connection, uid)
    assert before.scope == CALENDAR_EVENTS_SCOPE
    assert client.get("/api/v1/calendar/connection").json() == {
        "connected": False,
        "scope": None,
        "token_expires_at": None,
        "reauthorization_required": True,
    }
    assert client.get("/api/v1/calendar/events", params={"date": "2026-11-03"}).status_code == 409
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        with pytest.raises(CalendarAuthorizationError):
            get_access_token(db, uid, http, force_refresh=(mode == "forced"))
    assert requests == []
    assert _calendar_row(connection, uid) == before


@pytest.mark.parametrize(
    "outcome", ["consent", "omitted-scope", "missing-refresh", "blank-refresh"]
)
def test_legacy_reconsent_replaces_only_on_complete_grant(
    calendar_environment, monkeypatch, outcome
):
    client, connection = calendar_environment
    other = signup_and_login(client)
    account = signup_and_login(client)
    uid = account["id"]
    for user_id in (other["id"], uid):
        _seed_calendar(connection, user_id)
    connection.execute(
        text(
            "UPDATE google_calendar_connections SET verified_token_pair_sha256=NULL "
            "WHERE user_id=:uid"
        ),
        {"uid": uid},
    )
    previous = _calendar_row(connection, uid)
    other_previous = _calendar_row(connection, other["id"])
    payload = {
        "access_token": "fixture-consented-access",
        "refresh_token": "fixture-consented-refresh",
        "scope": CALENDAR_EVENTS_SCOPE,
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    if outcome == "omitted-scope":
        del payload["scope"]
    elif outcome == "missing-refresh":
        del payload["refresh_token"]
    elif outcome == "blank-refresh":
        payload["refresh_token"] = "  "
    _mock_calendar_grant(monkeypatch, payload)
    state = _start_calendar(client, account)["state"][0]
    callback = client.get(
        "/api/v1/calendar/oauth/callback", params={"state": state, "code": "fixture-code"}
    )
    current = _calendar_row(connection, uid)
    status = client.get("/api/v1/calendar/connection").json()
    assert _calendar_row(connection, other["id"]) == other_previous
    if outcome == "consent":
        from app.services.google_calendar import decrypt_token

        assert callback.status_code == 200 and status["connected"] is True
        assert not status.get("reauthorization_required")
        assert status["scope"] == CALENDAR_EVENTS_SCOPE
        assert len(current.verified_token_pair_sha256) == 32
        config = load_oauth_config()
        assert decrypt_token(current.refresh_token_encrypted, config) == payload["refresh_token"]
        assert decrypt_token(current.access_token_encrypted, config) == payload["access_token"]
    else:
        assert callback.status_code == (502 if outcome == "blank-refresh" else 400)
        assert status["connected"] is False and status["reauthorization_required"] is True
        assert current == previous


@pytest.mark.parametrize("token_column", ["access_token_encrypted", "refresh_token_encrypted"])
def test_connection_evidence_does_not_survive_legacy_token_replacement(
    calendar_with_upstream, token_column
):
    from app.services.google_calendar import encrypt_token

    client, connection, uid, _, requests, _ = calendar_with_upstream
    row = _calendar_row(connection, uid)
    assert row.verified_token_pair_sha256 is not None
    assert client.get("/api/v1/calendar/connection").json()["connected"]
    replacement = encrypt_token("fixture-replacement", load_oauth_config())
    ciphertexts = {
        "access_token_encrypted": row.access_token_encrypted,
        "refresh_token_encrypted": row.refresh_token_encrypted,
    }
    ciphertexts[token_column] = replacement
    connection.execute(
        text(
            "UPDATE google_calendar_connections SET "
            "access_token_encrypted=:access_token_encrypted, "
            "refresh_token_encrypted=:refresh_token_encrypted "
            "WHERE user_id=:uid"
        ),
        {**ciphertexts, "uid": uid},
    )
    changed = _calendar_row(connection, uid)
    assert changed.verified_token_pair_sha256 == row.verified_token_pair_sha256
    assert client.get("/api/v1/calendar/connection").json()["reauthorization_required"]
    assert client.get("/api/v1/calendar/events", params={"date": "2026-11-03"}).status_code == 409
    assert not requests and _calendar_row(connection, uid) == changed


def test_verified_renewal_rotates_pair_and_preserves_permission_evidence(calendar_with_upstream):
    from app.services.google_calendar import get_access_token

    client, connection, uid, http, requests, responses = calendar_with_upstream
    before = _calendar_row(connection, uid)
    responses.append(
        httpx.Response(
            200,
            json={
                "access_token": "fixture-renewed-access",
                "refresh_token": "fixture-rotated-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )
    )
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        assert get_access_token(db, uid, http, force_refresh=True) == "fixture-renewed-access"
        assert get_access_token(db, uid, http) == "fixture-renewed-access"
    after = _calendar_row(connection, uid)
    assert len(requests) == 1 and len(after.verified_token_pair_sha256) == 32
    assert before.verified_token_pair_sha256 != after.verified_token_pair_sha256
    assert client.get("/api/v1/calendar/connection").json()["connected"] is True


def test_inherited_scope_cannot_create_a_new_verified_connection(calendar_environment):
    from app.services.google_calendar import CalendarAuthorizationError, refresh_access_token

    client, connection = calendar_environment
    uid = signup_and_login(client)["id"]
    payload = {"access_token": "fixture-renewed-access", "token_type": "Bearer", "expires_in": 3600}
    config = load_oauth_config()
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    ) as http:
        inherited = refresh_access_token(http, config, "fixture-old-refresh")
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        with pytest.raises(CalendarAuthorizationError):
            save_connection(db, uid, inherited, config)
    assert _calendar_row(connection, uid) is None


@pytest.mark.parametrize("scope", [None, CALENDAR_EVENTS_SCOPE + " another-grant"])
def test_verified_renewal_with_unconfirmed_explicit_scope_preserves_tokens(
    calendar_with_upstream, scope
):
    from app.services.google_calendar import CalendarAuthorizationError, get_access_token

    client, connection, uid, http, requests, responses = calendar_with_upstream
    before = _calendar_row(connection, uid)
    responses.append(
        httpx.Response(
            200,
            json={
                "access_token": "fixture-renewed-access",
                "refresh_token": "fixture-rotated-refresh",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": scope,
            },
        )
    )
    with Session(bind=connection, join_transaction_mode="create_savepoint") as db:
        with pytest.raises(CalendarAuthorizationError):
            get_access_token(db, uid, http, force_refresh=True)
    assert len(requests) == 1 and _calendar_row(connection, uid) == before
    assert client.get("/api/v1/calendar/connection").json()["connected"] is True
