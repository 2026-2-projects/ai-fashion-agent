"""Keep Calendar authorization details out of caches, referrers and access-log URLs."""

from starlette.datastructures import MutableHeaders, QueryParams
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class CalendarPrivacyMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith("/api/v1/calendar/"):
            await self.app(scope, receive, send)
            return

        async def private_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "no-store"
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        callback_path = "/api/v1/calendar/oauth/callback"
        if scope["path"] in {callback_path, callback_path + "/"}:
            request_scope = dict(scope, path=callback_path, raw_path=callback_path.encode("ascii"))
            # Dispatch both spellings directly so a redirect cannot repeat the query string.
            # The server retains the original scope for its access log.
            scope["query_string"] = b""
            query = QueryParams(request_scope.get("query_string", b""))
            for name, limit in (("state", 256), ("code", 4096), ("error", 128)):
                values = query.getlist(name)
                if len(values) > 1 or any(len(value) > limit for value in values):
                    response = JSONResponse({"detail": "OAuth 응답 형식이 올바르지 않습니다."}, 400)
                    await response(request_scope, receive, private_send)
                    return
            scope = request_scope
        await self.app(scope, receive, private_send)
