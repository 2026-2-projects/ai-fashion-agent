"""WBS 4.4: per-user Google Calendar OAuth and read-only events API."""

from datetime import date, datetime
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.agent.tools.calendar import get_calendar_events
from app.api.v1.auth import get_current_user, require_csrf
from app.core.database import get_db
from app.services.calendar_oauth_state import (
    STATE_LIFETIME_SECONDS,
    begin_authorization,
    claim_authorization,
    finish_authorization,
)
from app.services.google_calendar import (
    CALENDAR_EVENTS_SCOPE,
    CalendarAuthorizationError,
    CalendarConfigurationError,
    CalendarExternalError,
    CalendarInputError,
    CalendarNotConnectedError,
    CalendarRateLimitError,
    CalendarResponseError,
    CalendarRevocationIncompleteError,
    build_authorization_url,
    disconnect_calendar,
    exchange_authorization_code,
    load_connection,
    load_oauth_config,
    save_connection,
)

router = APIRouter(prefix="/calendar", tags=["Calendar"])
CurrentUser = Annotated[dict, Depends(get_current_user)]
Database = Annotated[Session, Depends(get_db)]
CsrfCheck = Annotated[None, Depends(require_csrf)]


class OAuthStartResponse(BaseModel):
    authorization_url: str
    expires_in_seconds: int


class OAuthCallbackResponse(BaseModel):
    connected: bool
    scope: str


class CalendarConnectionResponse(BaseModel):
    connected: bool
    scope: str | None
    token_expires_at: datetime | None
    reauthorization_required: bool = False


class CalendarEventResponse(BaseModel):
    id: str
    title: str
    start: str
    end: str
    all_day: bool
    location: str


def _configuration_error(exc: CalendarConfigurationError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))


@router.post("/oauth/start", response_model=OAuthStartResponse)
def start_google_oauth(
    request: Request,
    user: CurrentUser,
    _: CsrfCheck,
    db: Database,
) -> OAuthStartResponse:
    try:
        config = load_oauth_config()
    except CalendarConfigurationError as exc:
        raise _configuration_error(exc) from exc

    state_value, challenge = begin_authorization(
        db, user["id"], request.session["csrf_token"], config
    )
    return OAuthStartResponse(
        authorization_url=build_authorization_url(config, state_value, challenge),
        expires_in_seconds=STATE_LIFETIME_SECONDS,
    )


@router.get("/oauth/callback", response_model=OAuthCallbackResponse)
def google_oauth_callback(
    request: Request,
    user: CurrentUser,
    db: Database,
    state_value: Annotated[str | None, Query(alias="state", max_length=256)] = None,
    code: Annotated[str | None, Query(max_length=4096)] = None,
    error: Annotated[str | None, Query(max_length=128)] = None,
) -> OAuthCallbackResponse:
    try:
        config = load_oauth_config()
        if not state_value:
            raise CalendarAuthorizationError("OAuth 인증 요청이 없습니다. 다시 연결해 주세요.")
        verifier = claim_authorization(
            db, user["id"], request.session.get("csrf_token", ""), state_value, config
        )
        if error is not None:
            raise CalendarAuthorizationError("Google Calendar 연결이 취소되었습니다.")
        if not code:
            raise CalendarAuthorizationError("Google 인증 코드가 없습니다.")
        with httpx.Client() as http:
            tokens = exchange_authorization_code(http, config, code, verifier)
        finish_authorization(db, user["id"], state_value)
        save_connection(db, user["id"], tokens, config)
    except CalendarConfigurationError as exc:
        raise _configuration_error(exc) from exc
    except CalendarAuthorizationError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (CalendarExternalError, CalendarResponseError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return OAuthCallbackResponse(connected=True, scope=CALENDAR_EVENTS_SCOPE)


@router.get(
    "/connection", response_model=CalendarConnectionResponse, response_model_exclude_unset=True
)
def calendar_connection(user: CurrentUser, db: Database) -> CalendarConnectionResponse:
    try:
        connection = load_connection(db, user["id"])
    except CalendarAuthorizationError:
        return CalendarConnectionResponse(
            connected=False, scope=None, token_expires_at=None, reauthorization_required=True
        )
    if connection is None:
        return CalendarConnectionResponse(connected=False, scope=None, token_expires_at=None)
    if not connection.has_verified_readonly_grant:
        return CalendarConnectionResponse(
            connected=False, scope=None, token_expires_at=None, reauthorization_required=True
        )
    return CalendarConnectionResponse(
        connected=True,
        scope=CALENDAR_EVENTS_SCOPE,
        token_expires_at=connection.token_expires_at,
    )


@router.delete("/connection", status_code=status.HTTP_204_NO_CONTENT)
def delete_calendar_connection(
    user: CurrentUser,
    db: Database,
    _: CsrfCheck,
) -> Response:
    try:
        with httpx.Client() as http:
            disconnect_calendar(db, user["id"], http)
    except CalendarRevocationIncompleteError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/events", response_model=list[CalendarEventResponse])
def read_calendar_events(
    day: Annotated[date, Query(alias="date")],
    user: CurrentUser,
    db: Database,
) -> list[dict[str, str | bool]]:
    try:
        return get_calendar_events(db, user["id"], day.isoformat())
    except CalendarInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (CalendarNotConnectedError, CalendarAuthorizationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CalendarConfigurationError as exc:
        raise _configuration_error(exc) from exc
    except CalendarRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except (CalendarExternalError, CalendarResponseError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
