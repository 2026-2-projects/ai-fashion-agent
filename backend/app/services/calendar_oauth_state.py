"""Persist short-lived Google authorization attempts independently of browser storage."""

import base64
import hashlib
from secrets import token_urlsafe

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.google_calendar import (
    CalendarAuthorizationError,
    GoogleOAuthConfig,
    decrypt_token,
    encrypt_token,
    lock_calendar_account,
)

STATE_LIFETIME_SECONDS = 600


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def begin_authorization(
    db: Session, user_id: int, session_key: str, config: GoogleOAuthConfig
) -> tuple[str, str]:
    if not session_key:
        raise CalendarAuthorizationError("로그인 세션을 확인해 주세요.")
    state = token_urlsafe(32)
    verifier = token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(_digest(verifier)).rstrip(b"=").decode("ascii")
    # Expired attempts from inactive accounts need no separate scheduled job.
    db.execute(
        text("""
        DELETE FROM google_calendar_oauth_states WHERE user_id IN (
            SELECT user_id FROM google_calendar_oauth_states
            WHERE expires_at <= statement_timestamp() ORDER BY expires_at
            LIMIT 64 FOR UPDATE SKIP LOCKED
        )
    """)
    )
    db.commit()
    lock_calendar_account(db, user_id)
    db.execute(
        text("""
        INSERT INTO google_calendar_oauth_states
            (user_id, session_digest, state_digest, verifier_encrypted, expires_at)
        VALUES (:uid, :session, :state, :verifier,
                statement_timestamp() + :ttl * interval '1 second')
        ON CONFLICT (user_id) DO UPDATE SET session_digest = EXCLUDED.session_digest,
            state_digest = EXCLUDED.state_digest, verifier_encrypted = EXCLUDED.verifier_encrypted,
            expires_at = EXCLUDED.expires_at, claimed = false
    """),
        {
            "uid": user_id,
            "session": _digest(session_key),
            "state": _digest(state),
            "verifier": encrypt_token(verifier, config),
            "ttl": STATE_LIFETIME_SECONDS,
        },
    )
    db.commit()
    return state, challenge


def cancel_session_authorization(db: Session, user_id: int, session_key: str) -> None:
    db.execute(
        text("""
        DELETE FROM google_calendar_oauth_states WHERE user_id = :uid AND session_digest = :session
    """),
        {"uid": user_id, "session": _digest(session_key)},
    )
    db.commit()


def claim_authorization(
    db: Session, user_id: int, session_key: str, state: str, config: GoogleOAuthConfig
) -> str:
    verifier = db.execute(
        text("""
        UPDATE google_calendar_oauth_states SET claimed = true
        WHERE user_id = :uid AND session_digest = :session AND state_digest = :state
          AND NOT claimed AND expires_at > statement_timestamp()
        RETURNING verifier_encrypted
    """),
        {"uid": user_id, "session": _digest(session_key), "state": _digest(state)},
    ).scalar_one_or_none()
    # Consume the attempt before contacting Google, including denial and upstream failure.
    db.commit()
    if verifier is None:
        raise CalendarAuthorizationError("OAuth 인증 요청이 유효하지 않습니다. 다시 연결해 주세요.")
    return decrypt_token(verifier, config)


def finish_authorization(db: Session, user_id: int, state: str) -> None:
    """Reserve completion in the same transaction that replaces the connection."""
    lock_calendar_account(db, user_id)
    current = db.execute(
        text("""
        DELETE FROM google_calendar_oauth_states
        WHERE user_id = :uid AND state_digest = :state AND claimed
          AND expires_at > statement_timestamp()
        RETURNING user_id
    """),
        {"uid": user_id, "state": _digest(state)},
    ).scalar_one_or_none()
    if current is None:
        raise CalendarAuthorizationError("OAuth 인증 요청이 종료되었습니다. 다시 연결해 주세요.")
