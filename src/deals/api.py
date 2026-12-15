"""The deal service over HTTP (`deals serve`): one Starlette app on one port.

- GET /api/find?q=&when=&stores=&limit=  offers for a product, with the German speech text
- GET /api/watchlist?when=               what the last watchlist run matched
- GET /api/status                        the last run, the search budget and Marktguru's health
- POST /api/shopping-list {"offer_key"}  puts an offer on the shopping list, for the push action
- POST /api/watchlist/remove {"item"}    takes an item off the watchlist, for the push action
- GET /healthz                           store reachability and the age of the last watchlist run

Every path except /healthz needs `Authorization: Bearer <DEAL_SERVICE_TOKEN>`.
The service is plain HTTP on the LAN; the token is the access control.
"""
from __future__ import annotations

import hmac
import logging
import sys

import uvicorn
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from deals import query
from deals.service import ConfigError, DealService, InvalidRequest, ServiceError, Settings

log = logging.getLogger(__name__)

OPEN_PATHS = {"/healthz"}


class BearerAuth:
    """Answers 401 to every request without the service token, except OPEN_PATHS."""

    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS or self._authorized(scope):
            await self.app(scope, receive, send)
            return
        response = JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        await response(scope, receive, send)

    def _authorized(self, scope: Scope) -> bool:
        scheme, _, credentials = Headers(scope=scope).get("authorization", "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(credentials.strip().encode(), self.token)


def _answer(call, *args) -> JSONResponse:
    try:
        return JSONResponse(call(*args))
    except ServiceError as exc:
        return JSONResponse({"error": str(exc)}, status_code=exc.status)


def _limit(request: Request) -> int:
    raw = request.query_params.get("limit")
    if raw is None:
        return query.DEFAULT_LIMIT
    try:
        return int(raw)
    except ValueError:
        raise InvalidRequest("limit must be a number") from None


async def _body_field(request: Request, field: str) -> str:
    """The non-empty string `field` of a JSON body {field: "..."}."""
    try:
        body = await request.json()
    except ValueError:
        raise InvalidRequest("the body must be JSON") from None
    value = body.get(field) if isinstance(body, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise InvalidRequest(f'the body must be {{"{field}": "..."}}')
    return value


def create_app(service: DealService) -> Starlette:
    # Sync endpoints run in Starlette's thread pool: Marktguru and SQLite calls block.
    def find(request: Request) -> JSONResponse:
        params = request.query_params
        stores = [s.strip() for value in params.getlist("stores") for s in value.split(",") if s.strip()]
        return _answer(lambda: service.find_offers(params.get("q", ""), params.get("when", "now"), stores, _limit(request)))

    def watchlist(request: Request) -> JSONResponse:
        return _answer(service.watchlist_deals, request.query_params.get("when", "now"))

    def status(request: Request) -> JSONResponse:
        return _answer(service.status)

    def push_action(call, field):
        # Reading the body is async; the store and Home Assistant calls block.
        async def endpoint(request: Request) -> JSONResponse:
            try:
                value = await _body_field(request, field)
            except InvalidRequest as exc:
                return JSONResponse({"error": str(exc)}, status_code=exc.status)
            return await run_in_threadpool(_answer, call, value)

        return endpoint

    def healthz(request: Request) -> JSONResponse:
        ok, body = service.health()
        return JSONResponse(body, status_code=200 if ok else 503)

    return Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/api/find", find),
            Route("/api/watchlist", watchlist),
            Route("/api/status", status),
            Route("/api/shopping-list", push_action(service.add_to_shopping_list, "offer_key"), methods=["POST"]),
            Route("/api/watchlist/remove", push_action(service.watchlist_remove, "item"), methods=["POST"]),
        ],
        middleware=[Middleware(BearerAuth, token=service.settings.token)],
    )


def serve(host: str, port: int) -> int:
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        print(f"deals serve: {exc}", file=sys.stderr)
        return 2
    service = DealService(settings)
    service.migrate()
    log.info("Serving on %s:%d, store %s", host, port, settings.db_path)
    uvicorn.run(create_app(service), host=host, port=port, log_level="info")
    return 0
