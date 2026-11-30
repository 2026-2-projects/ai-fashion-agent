"""CLOMORI production web entrypoint."""

from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from app.main import app as api_app

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"


class RevalidatingStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


async def homepage(request: Request):
    return FileResponse(
        FRONTEND / "index.html",
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


app = Starlette(
    routes=[
        Route("/", homepage),
        Route("/index.html", homepage),
        Mount("/css", RevalidatingStaticFiles(directory=FRONTEND / "css")),
        Mount("/js", RevalidatingStaticFiles(directory=FRONTEND / "js")),
        Mount("/assets", StaticFiles(directory=FRONTEND / "assets")),
        Mount("/", app=api_app),
    ]
)
