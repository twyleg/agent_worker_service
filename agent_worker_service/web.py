"""Authenticated API and server-rendered management pages."""
from __future__ import annotations

import base64
import binascii
import contextlib
from datetime import datetime, timezone
import hmac
import secrets
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBearer
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from . import __version__, API_VERSION
from .codex_usage import read_usage
from .config import Paths
from .context import validate_identity, validate_repo
from .runtime import Runtime
from .store import Conflict, Missing

ASSETS = Path(__file__).parent / "resources"

bearer = HTTPBearer(auto_error=False)
basic = HTTPBasic(auto_error=False)


class Registration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str
    manager: str
    developer: str


class DirectRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repository: str


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    interval: int | None = Field(default=None, ge=1, le=86400)
    reconciliation_interval: int | None = Field(default=None, ge=1, le=604800)
    notification_overlap: int | None = Field(default=None, ge=1, le=86400)
    agent_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None


class Pause(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    paused: bool


def create_app(paths: Paths | None = None, *, runtime: Runtime | None = None) -> FastAPI:
    paths = paths or Paths()
    service = runtime or Runtime(paths)
    csrf = secrets.token_urlsafe(32)

    @contextlib.asynccontextmanager
    async def lifespan(app):
        await run_in_threadpool(service.start)
        try:
            yield
        finally:
            await run_in_threadpool(service.close)

    app = FastAPI(title="Agent Worker Service", version=__version__, lifespan=lifespan)
    app.state.runtime = service
    api = APIRouter(prefix="/api/v1")
    templates = Jinja2Templates(directory=ASSETS / "templates")
    templates.env.filters["timestamp"] = lambda value: (
        datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        if isinstance(value, (int, float)) and value > 0 else "—"
    )
    app.mount("/static", StaticFiles(directory=ASSETS / "static"), name="static")

    @app.middleware("http")
    async def response_headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path not in ("/docs", "/redoc"):
            response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; form-action 'self'; frame-ancestors 'none'"
        return response

    @app.exception_handler(Missing)
    async def missing(request, error):
        return JSONResponse({"detail": service.redactor.text(str(error))}, status_code=404)

    @app.exception_handler(Conflict)
    async def conflict(request, error):
        return JSONResponse({"detail": service.redactor.text(str(error))}, status_code=409)

    @app.exception_handler(ValueError)
    async def invalid(request, error):
        if isinstance(error, ValidationError):
            return JSONResponse({"detail": "Invalid runtime configuration"}, status_code=422)
        return JSONResponse({"detail": service.redactor.text(str(error))}, status_code=422)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        # Pydantic's default error details include arbitrary submitted values.
        return JSONResponse({"detail": "Invalid request data"}, status_code=422)

    def credential(request: Request):
        authorization = request.headers.get("authorization", "")
        scheme, _, value = authorization.partition(" ")
        return scheme.lower(), value

    def authenticate_management(request: Request):
        scheme, value = credential(request)
        if scheme == "bearer" and hmac.compare_digest(value.encode(), service.management_token.encode()):
            return "bearer"
        if scheme == "basic":
            try:
                username, password = base64.b64decode(value, validate=True).decode().split(":", 1)
                if username == "admin" and hmac.compare_digest(password.encode(), service.management_token.encode()):
                    return "basic"
            except (ValueError, UnicodeError, binascii.Error):
                pass
        raise HTTPException(401, "Management authentication required", headers={"WWW-Authenticate": 'Basic realm="Agent Worker Service"'})

    def management(request: Request, _bearer=Depends(bearer)):
        # HTTP Basic is supported for browser access; Bearer is the API credential.
        return authenticate_management(request)

    def mutation(request: Request, mode=Depends(management)):
        if mode == "basic" and not hmac.compare_digest(request.headers.get("X-CSRF-Token", "").encode(), csrf.encode()):
            raise HTTPException(403, "CSRF token missing or invalid")

    def browser(request: Request, _basic=Depends(basic)):
        return authenticate_management(request)

    def browser_mutation(request: Request, token: Annotated[str, Form()], _mode=Depends(browser)):
        if not hmac.compare_digest(token.encode(), csrf.encode()):
            raise HTTPException(403, "CSRF token missing or invalid")

    def registration(request: Request, _bearer=Depends(bearer)):
        scheme, value = credential(request)
        if scheme != "bearer" or not hmac.compare_digest(value.encode(), service.registration_token.encode()):
            raise HTTPException(403, "Separate repository registration credential required")

    def public(value):
        return service.redactor.value(value)

    def repositories():
        return public([{key: value for key, value in item.items() if key != "generation"} for item in service.store.repositories()])

    def configuration():
        status = service.status()
        return public({"identity": service.identity.model_dump(), "desired": status["desired_config"],
                       "effective": status.get("effective_config"), "pending": status["desired_config"] != status.get("effective_config")})

    @api.get("/health")
    def health():
        if not service.thread or not service.thread.is_alive():
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok"}

    @api.get("/version")
    def version():
        return {"version": __version__, "api_version": API_VERSION}

    @api.get("/status", dependencies=[Depends(management)])
    def status():
        return service.status()

    @api.get("/jobs", dependencies=[Depends(management)])
    def jobs(state: str | None = None, repo: str | None = None, kind: Literal["issue", "review"] | None = None,
             offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        return public(service.store.jobs(state=state, repo=repo, kind=kind, offset=offset, limit=limit))

    @api.get("/jobs/{job_id}", dependencies=[Depends(management)])
    def job(job_id: int):
        return public(service.store.job(job_id))

    @api.get("/jobs/{job_id}/logs", dependencies=[Depends(management)])
    def logs(job_id: int, limit: int = Query(65536, ge=1, le=65536)):
        service.store.job(job_id)
        return {"log": service.redactor.tail(service.paths.state / "runs" / str(job_id) / "codex.log", limit), "limit": limit}

    @api.post("/jobs/{job_id}/retries", status_code=202, dependencies=[Depends(mutation)])
    def retry(job_id: int):
        service.retry(job_id)
        return {"status": "queued", "job_id": job_id}

    @api.get("/repositories", dependencies=[Depends(management)])
    def list_repositories():
        return repositories()

    @api.post("/repositories", status_code=202, dependencies=[Depends(registration)])
    def add_repository(body: Registration):
        repo = validate_repo(body.repository)
        if (validate_identity(body.manager).lower() != service.identity.manager.lower()
                or validate_identity(body.developer).lower() != service.identity.developer.lower()):
            raise HTTPException(409, "Verified identities must match the service configuration")
        result = service.register(repo)
        return public({key: value for key, value in result.items() if key != "generation"})

    @api.post("/repositories/direct", status_code=202, dependencies=[Depends(mutation)])
    def add_repository_directly(body: DirectRegistration) -> dict:
        """Register a repository without trusted manager-side verification."""
        result = service.register(body.repository)
        return public({key: value for key, value in result.items() if key != "generation"})

    @api.delete("/repositories/{owner}/{repo}", status_code=204, dependencies=[Depends(mutation)])
    def remove_repository(owner: str, repo: str):
        service.remove(f"{owner}/{repo}")

    @api.get("/config", dependencies=[Depends(management)])
    def get_config():
        return configuration()

    @api.patch("/config", dependencies=[Depends(mutation)])
    def patch_config(changes: SettingsPatch):
        service.patch(changes.model_dump(exclude_unset=True))
        return configuration()

    @api.post("/polls", status_code=202, dependencies=[Depends(mutation)])
    def poll():
        service.request_poll()
        return {"status": "queued"}

    @api.patch("/worker", dependencies=[Depends(mutation)])
    def worker(body: Pause):
        service.pause(body.paused)
        return service.status()

    @api.get("/usage", dependencies=[Depends(management)])
    def usage():
        try:
            data = read_usage(timeout=10)
            limits = {key: data[key] for key in ("rateLimits", "rateLimitsByLimitId") if data.get(key)}
            if limits:
                return {"available": True, "usage": public(limits)}
        except (RuntimeError, ValueError, OSError, TypeError, KeyError) as error:
            return {"available": False, "error": service.redactor.text(str(error))}
        return {"available": False, "error": "Codex did not report usage limits"}

    app.include_router(api)

    def render(request, template, **data):
        response = templates.TemplateResponse(request, template, {
            "version": __version__, "csrf": csrf, **data,
        })
        response.headers["Cache-Control"] = "no-store"
        return response

    def redirect(path):
        return RedirectResponse(path, status_code=303)

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def dashboard(request: Request):
        return render(request, "dashboard.html", status=service.status(), history=jobs(offset=0, limit=8), repos=repositories())

    @app.get("/jobs", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def history(request: Request, state: str | None = None, repo: str | None = None, offset: int = Query(0, ge=0)):
        return render(request, "jobs.html", history=jobs(state=state or None, repo=repo or None, offset=offset, limit=30),
                      filters={"state": state or "", "repo": repo or ""})

    @app.get("/jobs/{job_id}", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def job_details(request: Request, job_id: int):
        return render(request, "job.html", job=job(job_id), log=logs(job_id, 65536)["log"])

    @app.get("/repositories", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def repo_page(request: Request):
        return render(request, "repositories.html", repos=repositories(), config=configuration())

    @app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def settings(request: Request):
        return render(request, "settings.html", config=configuration())

    @app.post("/actions/poll", dependencies=[Depends(browser_mutation)])
    def browser_poll():
        service.request_poll()
        return redirect("/")

    @app.post("/actions/pause", dependencies=[Depends(browser_mutation)])
    def browser_pause(paused: Annotated[bool, Form()]):
        service.pause(paused)
        return redirect("/")

    @app.post("/actions/retry/{job_id}", dependencies=[Depends(browser_mutation)])
    def browser_retry(job_id: int):
        service.retry(job_id)
        return redirect(f"/jobs/{job_id}")

    @app.post("/actions/add-repository", response_class=HTMLResponse, dependencies=[Depends(browser_mutation)])
    def browser_add_repository(request: Request, repository: Annotated[str, Form()] = "") -> Response:
        try:
            service.register(repository)
        except ValueError as error:
            response = render(request, "repositories.html", repos=repositories(), config=configuration(),
                              error=service.redactor.text(str(error)))
            response.status_code = 422
            return response
        return redirect("/repositories")

    @app.post("/actions/remove/{owner}/{repo}", dependencies=[Depends(browser_mutation)])
    def browser_remove(owner: str, repo: str):
        service.remove(f"{owner}/{repo}")
        return redirect("/repositories")

    @app.post("/actions/settings", dependencies=[Depends(browser_mutation)])
    def browser_settings(interval: Annotated[int, Form()], reconciliation_interval: Annotated[int, Form()],
                         notification_overlap: Annotated[int, Form()], agent_id: Annotated[str, Form()] = "",
                         model: Annotated[str, Form()] = "", reasoning_effort: Annotated[str, Form()] = ""):
        service.patch(dict(interval=interval, reconciliation_interval=reconciliation_interval, notification_overlap=notification_overlap,
                           agent_id=agent_id or None, model=model or None, reasoning_effort=reasoning_effort or None))
        return redirect("/settings")

    return app
