"""Structured recommendation events delivered through Uvicorn's application log."""

import hmac
import json
import logging
import re

from app.agent.cancellation import RecommendationScope
from app.core import config

logger = logging.getLogger("uvicorn.error.clomori.recommendation")


def _external_id(value: object, request_id: str) -> str | None:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        return None
    if value in (request_id, f"chatcmpl-{request_id}"):
        return value
    # Opaque headers and completion IDs may contain credentials or user-chosen text.
    if not config.SESSION_SECRET_KEY:
        return None
    digest = hmac.digest(
        config.SESSION_SECRET_KEY.encode(), b"clomori/trace-id/v1\0" + value.encode(), "sha256"
    )
    return f"hmac-sha256:{digest.hex()}"


def trace_recommendation(
    scope: RecommendationScope,
    event: str,
    *,
    status_code: int | None = None,
    edge_id: str | None = None,
    model_header_id: str | None = None,
    completion_id: object = None,
) -> None:
    fields = {
        "event": event,
        "request_id": scope.request_id,
        "commit_admitted": scope.commit_started,
    }
    if event == "model_request_started":
        # This is the X-Request-Id sent by this app, not an engine-assigned ID.
        fields["model_request_id"] = scope.request_id
    if status_code is not None:
        fields["status_code"] = status_code
    for field, value in (
        ("railway_request_id", edge_id),
        ("model_header_id", model_header_id),
        ("model_completion_id", completion_id),
    ):
        identifier = _external_id(value, scope.request_id)
        if identifier is not None:
            fields[field] = identifier
    warning = (status_code is not None and status_code >= 400) or event in {
        "deadline_reached",
        "client_disconnected",
        "asgi_cancelled",
    }
    logger.log(
        logging.WARNING if warning else logging.INFO, json.dumps(fields, separators=(",", ":"))
    )
