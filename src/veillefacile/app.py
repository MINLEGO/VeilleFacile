from pathlib import Path
from contextlib import asynccontextmanager

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .auth import valid_key
from .clients import GitHubClient, HuggingFaceClient, OpenRouterClient
from fastapi.responses import FileResponse, JSONResponse

from .db import migrate
from .errors import CaptureRequired, NothingToTranslate, QuotaError, SummaryChanged, UpstreamError
from .ingestion import IngestionService
from .mcp_server import build_mcp, mount_mcp
from .reembed import check_models, fetch_models
from .repository import SourceRepository
from .routes import sources
from .settings import Settings

_bearer = HTTPBearer(auto_error=False)


_READ_METHODS = {"GET", "HEAD"}


def require_key(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> None:
    """API_KEY grants everything; READ_API_KEY (if set) grants read-only (GET/HEAD) routes only."""
    s = request.app.state.settings
    token = creds and creds.credentials
    if valid_key(token, s.api_key):
        return
    if s.read_api_key and valid_key(token, s.read_api_key):
        if request.method in _READ_METHODS:
            return
        raise HTTPException(403, "Read-only API key")
    raise HTTPException(401, "Invalid or missing API key", headers={"WWW-Authenticate": "Bearer"})


def create_app(settings: Settings | None = None, *, llm=None, github=None, hf=None, models=None) -> FastAPI:
    """models: async callable returning OpenRouter's public model list (injectable; startup check)."""
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not settings.skip_migrations:
            migrate(settings.database_url, settings.migrations_dir)
        fetch = models or (None if settings.skip_model_check else fetch_models)
        app.state.warnings = await check_models(fetch, [settings.embedding_model, *settings.summary_models]) if fetch else []
        async with mcp.session_manager.run():
            yield

    app = FastAPI(lifespan=lifespan)
    app.state.settings = settings
    if origins := [o.strip() for o in settings.cors_origins.split(",") if o.strip()]:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET"],
                           allow_headers=["Authorization"])
    app.state.llm = llm or OpenRouterClient(settings.openrouter_api_key, settings.summary_model, settings.embedding_model)
    app.state.github = github or GitHubClient(settings.github_token)
    app.state.hf = hf or HuggingFaceClient(settings.hf_token)

    app.state.repo = SourceRepository(settings.database_url)
    app.state.ingestion = IngestionService(
        app.state.repo, app.state.llm, {"github.com": app.state.github, "huggingface.co": app.state.hf},
        settings.embedding_model, settings.auto_translate)

    mcp = build_mcp(app)  # read by `lifespan` at startup

    @app.exception_handler(UpstreamError)
    async def _upstream(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.exception_handler(QuotaError)
    async def _quota(request, exc):
        return JSONResponse({"detail": "Quota exhausted"}, status_code=503,
                            headers={"Retry-After": str(exc.retry_after)})

    @app.exception_handler(CaptureRequired)
    async def _capture(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(NothingToTranslate)
    async def _nothing(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(SummaryChanged)
    async def _changed(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    api = APIRouter(prefix="/api")

    @api.get("/health")
    def health(response: Response):
        try:
            with psycopg.connect(settings.database_url, connect_timeout=3) as conn:
                stale = conn.execute("SELECT count(*) FROM sources WHERE embedding_model IS DISTINCT FROM %s",
                                     (settings.embedding_model,)).fetchone()[0]
        except psycopg.Error:
            response.status_code = 503
            return {"status": "unavailable"}
        return {"status": "ok", "stale_sources": stale, "warnings": app.state.warnings}

    # Every other /api route goes on this router (add routes before include_router): it enforces the Bearer key.
    protected = APIRouter(prefix="/api", dependencies=[Depends(require_key)])

    protected.include_router(sources.router)  # one line per route module

    app.include_router(api)
    app.include_router(protected)
    mount_mcp(app, mcp)

    @app.get("/", include_in_schema=False)
    def ui():
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    return app
