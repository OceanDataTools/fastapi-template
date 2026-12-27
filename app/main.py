import importlib.metadata
import sys
import tomllib
from contextlib import asynccontextmanager
from os.path import dirname, realpath
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute, APIWebSocketRoute

from app.api import (
    apikeys,
    auth,
    configs,
    configuration,
    connection,
    cruise,
    data_server,
    loggers,
    modes,
    profile,
    test_connection,
    updates,
    users,
)
from app.auth import WEBSOCKET_METHOD
from app.config import settings
from app.deps import get_current_user
from async_fastapi_server_api import AsyncFastAPIServerAPI

# Load pyproject.toml
pyproject_path = Path(__file__).parent.parent / "pyproject.toml"
with open(pyproject_path, "rb") as f:
    pyproject = tomllib.load(f)

project_name = pyproject["tool"]["poetry"]["name"]

# The displayed version tracks the parent OpenRVDAS project's release, not
# this submodule's own (poetry) version. 3 levels up from this file
# (app/main.py -> app -> web_backend -> OpenRVDAS root) is where an
# OpenRVDAS installation's own `logger` package lives.
sys.path.append(dirname(dirname(dirname(realpath(__file__)))))

try:
    # Available only when running inside an OpenRVDAS installation. Reads
    # the version live from the current git tree where possible, rather
    # than trusting only what was frozen into this venv's dist-info
    # metadata at install time - see that function's docstring in the
    # parent OpenRVDAS repo (logger/utils/read_version.py).
    from logger.utils.read_version import get_version as get_openrvdas_version
except ImportError:

    def get_openrvdas_version() -> str:
        try:
            return importlib.metadata.version("openrvdas")
        except importlib.metadata.PackageNotFoundError:
            return "unknown"


project_version = get_openrvdas_version()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.async_server_api = AsyncFastAPIServerAPI()
    yield


# With EXPOSE_API_DOCS off (the default outside Development), /docs, /redoc
# and /openapi.json are not served (404).
_docs = settings.api_docs_exposed

app = FastAPI(
    title=project_name,
    version=project_version,
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers registered on the app. list_routes() walks these rather than
# app.routes: from FastAPI 0.137 on, include_router() adds a single
# _IncludedRouter object to app.routes instead of the individual
# APIRoute/APIWebSocketRoute objects. Each router sets its full prefix in
# APIRouter(prefix=...) (or uses absolute paths) and includes no sub-routers,
# so router.routes already carries the complete paths.
INCLUDED_ROUTERS = [
    apikeys.router,
    # Login/refresh/logout always; registration and password reset only when
    # enabled (ALLOW_SELF_REGISTER, ALLOW_PASSWORD_RESET + an email transport).
    *auth.enabled_routers(),
    profile.router,
    users.router,
    # OpenRVDAS routes
    data_server.router,
    configuration.router,
    connection.router,
    cruise.router,
    modes.router,
    loggers.router,
    configs.router,
    updates.router,
    test_connection.router,
    test_connection.readers_router,
]

# The template's auth-pattern examples (app/api/examples.py) are never served
# on the openrvdas branches, not even in Development.

for _router in INCLUDED_ROUTERS:
    app.include_router(_router)


@app.get("/api/v1/version", tags=["Version"])
async def get_version():
    return {"version": project_version}


@app.get("/api/v1/apikeys/routes", tags=["API Keys"])
async def list_routes(current_user=Depends(get_current_user)):

    EXCLUDED_TAGS = ["API Keys", "Users", "Auth", "Profile"]

    def has_apikey_dependency(route: APIRoute) -> bool:
        for dep in route.dependant.dependencies:
            call_obj = dep.call
            if callable(call_obj) and call_obj.__name__ in (
                "apikey_checker",
                "apikey_or_jwt_checker",
            ):
                return True
        return False

    routes = []
    for route in (r for router in INCLUDED_ROUTERS for r in router.routes):
        # WebSocket endpoints authenticate inside the handler rather than via
        # a dependency, so they opt in with the @accepts_apikey marker.
        if isinstance(route, APIWebSocketRoute):
            if getattr(route.endpoint, "accepts_apikey", False):
                routes.append(
                    {
                        "route": route.path,
                        "methods": [WEBSOCKET_METHOD],
                        "name": route.name,
                        "summary": None,
                    }
                )
            continue

        if not isinstance(route, APIRoute):
            continue

        # Skip routes with excluded tags
        route_tags = set(getattr(route, "tags", []) or [])
        if route_tags.intersection(EXCLUDED_TAGS):
            continue

        # Skip routes that don't require API key auth
        if not has_apikey_dependency(route):
            continue

        routes.append(
            {
                "route": route.path,
                "methods": list(route.methods),
                "name": route.name,
                "summary": route.summary,
            }
        )

    return routes
