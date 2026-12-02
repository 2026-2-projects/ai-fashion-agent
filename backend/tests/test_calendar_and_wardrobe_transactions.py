"""Transaction boundaries exercised using independent sessions on a designated test database."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.agent.contracts import FashionLook
from app.core import config as settings
from app.services.calendar_oauth_state import (
    begin_authorization,
    claim_authorization,
    finish_authorization,
)
from app.services.google_calendar import (
    REQUIRED_SCOPES,
    CalendarAuthorizationError,
    OAuthTokens,
    disconnect_calendar,
    get_access_token,
    load_connection,
    load_oauth_config,
    save_connection,
)
from app.services.wardrobe_ownership import lock_owned_wardrobe_items


@pytest.fixture
def accounts(monkeypatch):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Provide a separate PostgreSQL test database for committed fixtures")
    engine = create_engine(url, hide_parameters=True)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr(settings, "GOOGLE_REDIRECT_URI", "http://localhost/callback")
    monkeypatch.setattr(settings, "GOOGLE_TOKEN_ENCRYPTION_KEY", Fernet.generate_key().decode())
    emails = [f"step2c-{uuid4().hex}@example.invalid" for _ in range(2)]
    try:
        with engine.begin() as conn:
            ids = [
                conn.execute(
                    text(
                        "INSERT INTO users(email,password_hash) "
                        "VALUES (:email,'fixture') RETURNING id"
                    ),
                    {"email": email},
                ).scalar_one()
                for email in emails
            ]
        yield engine, ids, load_oauth_config()
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE email = ANY(:emails)"), {"emails": emails})
        engine.dispose()


def test_concurrent_state_claim_has_one_winner(accounts):
    engine, (uid, _), config = accounts
    with Session(engine) as db:
        state, _ = begin_authorization(db, uid, "session-a", config)
    start = Barrier(2, timeout=10)

    def claim():
        with Session(engine) as db:
            start.wait()
            try:
                verifier = claim_authorization(db, uid, "session-a", state, config)
            except CalendarAuthorizationError:
                return False
            return bool(verifier)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        assert sorted(f.result(timeout=15) for f in futures) == [False, True]


@pytest.mark.parametrize("condition", ["expiry", "new-session", "other-account"])
def test_pending_authorization_belongs_to_one_live_session(accounts, condition):
    engine, (uid, other), config = accounts
    with Session(engine) as db:
        state, _ = begin_authorization(db, uid, "session-a", config)
        if condition == "expiry":
            db.execute(
                text(
                    "UPDATE google_calendar_oauth_states SET expires_at = now() WHERE user_id=:uid"
                ),
                {"uid": uid},
            )
            db.commit()
        with pytest.raises(CalendarAuthorizationError):
            claim_authorization(
                db,
                other if condition == "other-account" else uid,
                "session-b" if condition == "new-session" else "session-a",
                state,
                config,
            )
        if condition != "expiry":
            assert claim_authorization(db, uid, "session-a", state, config)


@pytest.mark.parametrize("change", ["restart", "disconnect", "expire"])
def test_earlier_claim_cannot_complete_after_lifecycle_change(accounts, change):
    engine, (uid, _), config = accounts
    with (
        Session(engine) as db,
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: pytest.fail("An unconnected account has no provider token to revoke")
            )
        ) as http,
    ):
        state, _ = begin_authorization(db, uid, "session", config)
        assert claim_authorization(db, uid, "session", state, config)
        if change == "restart":
            newer, _ = begin_authorization(db, uid, "session", config)
        elif change == "disconnect":
            assert disconnect_calendar(db, uid, http) is False
        else:
            db.execute(
                text("UPDATE google_calendar_oauth_states SET expires_at=now() WHERE user_id=:uid"),
                {"uid": uid},
            )
            db.commit()
        with pytest.raises(CalendarAuthorizationError):
            finish_authorization(db, uid, state)
        db.rollback()
        assert load_connection(db, uid) is None
        if change == "restart":
            assert claim_authorization(db, uid, "session", newer, config)


@pytest.mark.parametrize("force", [False, True])
def test_concurrent_readers_share_one_rotated_grant(accounts, force):
    engine, (uid, _), config = accounts
    expiry = datetime.now(UTC) + timedelta(hours=1 if force else -1)
    with Session(engine) as db:
        save_connection(
            db,
            uid,
            OAuthTokens(
                "fixture-original", "fixture-refresh", expiry, REQUIRED_SCOPES,
                scope_from_response=True,
            ),
            config,
        )
    start = Barrier(3, timeout=10)
    requests = []

    def provider(request):
        requests.append(request.method)
        return httpx.Response(
            200,
            json={
                "access_token": "fixture-fresh",
                "refresh_token": "fixture-rotated",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

    def read():
        with Session(engine) as db, httpx.Client(transport=httpx.MockTransport(provider)) as http:
            start.wait()
            return get_access_token(
                db,
                uid,
                http,
                force_refresh=force,
                rejected_token="fixture-original" if force else None,
            )

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(read) for _ in range(3)]
        assert [f.result(timeout=15) for f in futures] == ["fixture-fresh"] * 3
    assert requests == ["POST"]


@pytest.mark.parametrize("operation", ["delete", "transfer"])
def test_wardrobe_row_is_stable_until_snapshot_transaction_ends(accounts, operation):
    engine, (uid, other), _ = accounts
    slots = ("top", "bottom", "shoes")
    with engine.begin() as conn:
        ids = [
            conn.execute(
                text("""
            INSERT INTO wardrobe_items(user_id,category,item_type,color,fit)
            VALUES (:uid,:slot,'fixture','black','regular') RETURNING id
        """),
                {"uid": uid, "slot": slot},
            ).scalar_one()
            for slot in slots
        ]
    look = FashionLook(
        look_id=4,
        role="wardrobe_best",
        status="available",
        style="fixture",
        reason="fixture",
        items=[{"slot": s, "item_id": n, "name": s} for s, n in zip(slots, ids, strict=True)],
    )
    sql = text(
        "DELETE FROM wardrobe_items WHERE id=:id AND user_id=:owner"
        if operation == "delete"
        else "UPDATE wardrobe_items SET user_id=:other WHERE id=:id AND user_id=:owner"
    )
    params = {"id": ids[0], "owner": uid, "other": other}
    with Session(engine) as writer, Session(engine) as editor:
        lock_owned_wardrobe_items(writer, uid, [look])
        editor.execute(text("SET LOCAL lock_timeout = '150ms'"))
        with pytest.raises(OperationalError) as exc:
            editor.execute(sql, params)
        assert exc.value.orig.sqlstate == "55P03"
        editor.rollback()
        writer.commit()
        assert editor.execute(sql, params).rowcount == 1
        editor.commit()


def test_server_keeps_only_digests_and_encrypted_proof(accounts):
    import base64
    import hashlib
    import secrets

    from app.services.google_calendar import decrypt_token

    engine, (uid, _), config = accounts
    session_key = secrets.token_urlsafe(32)
    with Session(engine) as db:
        state, challenge = begin_authorization(db, uid, session_key, config)
        session_hash, state_hash, encrypted = db.execute(
            text("""
            SELECT session_digest, state_digest, verifier_encrypted
            FROM google_calendar_oauth_states WHERE user_id=:uid
        """),
            {"uid": uid},
        ).one()
    assert bytes(session_hash) == hashlib.sha256(session_key.encode()).digest()
    assert bytes(state_hash) == hashlib.sha256(state.encode()).digest()
    verifier = decrypt_token(encrypted, config)
    assert verifier != encrypted
    assert (
        challenge
        == base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )


def test_ending_one_session_preserves_another_sessions_consent(accounts):
    from app.services.calendar_oauth_state import cancel_session_authorization

    engine, (uid, _), config = accounts
    with Session(engine) as db:
        begin_authorization(db, uid, "earlier-session", config)
        state, _ = begin_authorization(db, uid, "current-session", config)
        cancel_session_authorization(db, uid, "earlier-session")
        assert claim_authorization(db, uid, "current-session", state, config)
