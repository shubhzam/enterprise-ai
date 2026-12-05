"""Bounded process-local HTTP metrics for the optional Prometheus scrape."""

from time import monotonic

from fastapi import FastAPI, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Histogram, generate_latest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


class RequestMetricsMiddleware:
    def __init__(self, app: ASGIApp, duration: Histogram):
        self.app = app
        self.duration = duration

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/metrics":
            await self.app(scope, receive, send)
            return

        started = monotonic()
        status = 500

        async def capture(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        finally:
            route = getattr(scope.get("route"), "path_format", None) or "unmatched"
            method = scope["method"] if scope["method"] in _HTTP_METHODS else "OTHER"
            self.duration.labels(method, route, f"{status // 100}xx").observe(monotonic() - started)


def configure_metrics(application: FastAPI) -> None:
    registry = CollectorRegistry()
    duration = Histogram(
        "enterprise_ai_http_request_duration_seconds",
        "Duration of API requests including response streaming.",
        ("method", "route", "status_class"),
        buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
        registry=registry,
    )
    application.add_middleware(RequestMetricsMiddleware, duration=duration)

    @application.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(content=generate_latest(registry), headers={
            "Content-Type": CONTENT_TYPE_LATEST,
            "Cache-Control": "no-store",
        })
