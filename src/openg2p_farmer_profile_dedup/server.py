"""HTTP server plumbing: FastAPI app factory, error responses, headers and CLI.

This replaces the parts of openg2p-fastapi-common the service used, with the
same externally visible behaviour, so the service no longer depends on that
library:

- same env names: COMMON_APP_HOST, COMMON_APP_PORT (default 8000),
  COMMON_WORKER_TYPE, COMMON_OPENAPI_ROOT_PATH, COMMON_SECURITY_HEADERS_ENABLED,
  COMMON_ERROR_RESPONSE_DEBUG
- same commands: `python -m openg2p_farmer_profile_dedup.main run|migrate`
- same GET /ping -> "pong"
- same error body {"errors": [{"code": ..., "message": ...}]} and codes
- same security headers on every response
"""

import argparse
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import uvicorn
from fastapi import APIRouter, FastAPI, Request
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

_logger = logging.getLogger(__name__)


class ServerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="common_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    app_host: str = "0.0.0.0"
    app_port: int = 8000
    worker_type: str = "local"
    openapi_root_path: str = ""
    security_headers_enabled: bool = True
    error_response_debug: bool = False


# HTTP status -> (code, default message), as openg2p-fastapi-common returned them.
HTTP_ERRORS = {
    400: ("G2P-REQ-400", "Bad Request"),
    401: ("G2P-AUT-401", "Unauthorized"),
    403: ("G2P-AUT-403", "Forbidden"),
    404: ("G2P-REQ-404", "Not Found"),
    405: ("G2P-REQ-405", "Method Not Allowed"),
    500: ("G2P-REQ-500", "Internal Server Error"),
}
UNKNOWN_HTTP_ERROR = ("G2P-REQ-100", "Unknown HTTP Exception")
INVALID_INPUT_CODE = "G2P-REQ-102"
INVALID_RESPONSE_CODE = "G2P-RES-100"
UNKNOWN_ERROR_CODE = "G2P-REQ-100"

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
}


def error_response(errors: list[tuple[str, str]], status_code: int, headers=None) -> JSONResponse:
    body = {"errors": [{"code": code, "message": message} for code, message in errors]}
    return JSONResponse(content=body, status_code=status_code, headers=headers)


class SecurityHeadersMiddleware:
    """Add static security headers to every HTTP response."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


def add_error_handlers(app: FastAPI, settings: ServerSettings) -> None:
    async def http_error(request: Request, exc: StarletteHTTPException):
        code, message = HTTP_ERRORS.get(exc.status_code, UNKNOWN_HTTP_ERROR)
        if exc.detail:
            message = str(exc.detail)
        return error_response([(code, message)], exc.status_code, getattr(exc, "headers", None))

    async def invalid_request(request: Request, exc: RequestValidationError):
        _logger.error("Received exception: %r", exc)
        errors = [(INVALID_INPUT_CODE, f"Invalid Input. {err.get('msg')}") for err in exc.errors()]
        return error_response(errors, 400)

    async def invalid_response(request: Request, exc: ResponseValidationError):
        _logger.exception("Received exception: %r", exc)
        errors = [
            (INVALID_RESPONSE_CODE, f"Internal Server Error. Invalid Response. {err}")
            for err in exc.errors()
        ]
        return error_response(errors, 500)

    async def unknown_error(request: Request, exc: Exception):
        _logger.exception("Received Unknown Exception: %r", exc)
        message = "Unknown Error."
        if settings.error_response_debug:
            message += f" {exc}."
        return error_response([(UNKNOWN_ERROR_CODE, message)], 500)

    app.add_exception_handler(StarletteHTTPException, http_error)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(ResponseValidationError, invalid_response)
    app.add_exception_handler(Exception, unknown_error)


def ping_router() -> APIRouter:
    router = APIRouter(tags=["ping"])

    @router.get("/ping")
    async def get_ping():
        """Returns "pong" always, if the service is up."""
        return "pong"

    return router


def build_app(
    *,
    title: str,
    description: str,
    version: str,
    routers: list[APIRouter],
    on_startup: Callable[[FastAPI], Awaitable[None]],
    on_shutdown: Callable[[FastAPI], Awaitable[None]],
    settings: ServerSettings | None = None,
) -> FastAPI:
    settings = settings or ServerSettings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await on_startup(app)
        try:
            yield
        finally:
            await on_shutdown(app)

    app = FastAPI(
        title=title,
        description=description,
        version=version,
        lifespan=lifespan,
        root_path=settings.openapi_root_path or "",
    )
    if settings.security_headers_enabled:
        app.add_middleware(SecurityHeadersMiddleware)
    add_error_handlers(app, settings)
    app.include_router(ping_router())
    for router in routers:
        app.include_router(router)
    return app


def run_cli(
    app: FastAPI,
    migrate: Callable[[], None],
    argv: list[str] | None = None,
    settings: ServerSettings | None = None,
) -> None:
    settings = settings or ServerSettings()
    parser = argparse.ArgumentParser(description="Farmer profile dedup service")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="Run the API server and background workers.")
    commands.add_parser("migrate", help="Create/migrate the service database tables.")
    args = parser.parse_args(argv)

    if args.command == "migrate":
        migrate()
        return

    if settings.worker_type != "local":
        # Several server processes would each start the background workers.
        _logger.warning(
            "COMMON_WORKER_TYPE=%s is not supported; running a single local server.",
            settings.worker_type,
        )
    uvicorn.run(app, host=settings.app_host, port=settings.app_port, access_log=False)
