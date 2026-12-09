"""FastAPI 应用工厂 + 生命周期（含 CORS、/healthz、/metrics、常驻验证码预热与连接池管理）。"""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import logs, settings
from .captcha import captcha_manager
from .http_client import http_pool
from .quota import monitor
from .routes import admin_api, gateway, pages
from .store import store
from .telemetry import telemetry

# 修正 Windows 中文控制台可能出现的乱码
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass


def _display_host() -> str:
    host = (settings.HOST or "").strip()
    return "127.0.0.1" if host in ("", "0.0.0.0", "::") else host


@asynccontextmanager
async def lifespan(app: FastAPI):
    monitor.start()
    captcha_manager.start_prewarmer()
    enrich_task = asyncio.create_task(store.enrich_identities_async())

    base = f"http://{_display_host()}:{settings.PORT}"
    logs.banner([
        f"{logs._B}{logs._MAG}zcode2api{logs._R} {logs._DIM}v{settings.APP_VERSION} · Python{logs._R}",
        f"{logs._DIM}后台管理{logs._R}    {logs._C}{base}/admin/login{logs._R}",
        f"{logs._DIM}OpenAI 端点{logs._R}  {logs._C}{base}/v1/chat/completions{logs._R}",
        f"{logs._DIM}Claude 端点{logs._R}  {logs._C}{base}/v1/messages{logs._R}",
        f"{logs._DIM}Responses{logs._R}   {logs._C}{base}/v1/responses{logs._R}",
        f"{logs._DIM}健康/指标{logs._R}   {logs._C}{base}/healthz  ·  {base}/metrics{logs._R}",
    ])
    try:
        yield
    finally:
        if not enrich_task.done():
            enrich_task.cancel()
        await monitor.stop()
        await captcha_manager.close()
        await http_pool.close_all()


def create_app() -> FastAPI:
    app = FastAPI(title="zcode2api", version=settings.APP_VERSION, lifespan=lifespan)

    allow_origins = settings.CORS_ORIGINS or ["*"]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins,
        allow_credentials=False if "*" in allow_origins else True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-ZCode-Request-Id", "X-ZCode-Model", "X-ZCode-Account"],
    )

    @app.get("/healthz", tags=["ops"])
    async def healthz():
        return telemetry.health_snapshot()

    @app.get("/metrics", response_class=PlainTextResponse, tags=["ops"])
    async def metrics():
        return PlainTextResponse(
            telemetry.render_prometheus(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    app.mount("/static", StaticFiles(directory=str(settings.STATIC_DIR)), name="static")

    app.include_router(pages.router)
    app.include_router(admin_api.router)
    app.include_router(gateway.router)
    return app


app = create_app()
