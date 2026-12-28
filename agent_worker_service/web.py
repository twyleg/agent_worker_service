"""Authenticated API and packaged management application."""
from __future__ import annotations

import base64
import binascii
import contextlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.concurrency import run_in_threadpool
from starlette.convertors import PathConvertor, register_url_convertor

from agent_worker_service import API_VERSION, __version__
from agent_worker_service.activity import empty_activity, read_activity, read_job_changes
from agent_worker_service.codex_usage import read_account, read_models, read_usage
from agent_worker_service.config import Paths
from agent_worker_service.context import validate_identity, validate_repo
from agent_worker_service.live import ChangeHub
from agent_worker_service.log_stream import read_log
from agent_worker_service.resource_usage import ResourceUsage, read_resource_usage
from agent_worker_service.runtime import Runtime
from agent_worker_service.store import Conflict, Missing
from agent_worker_service.version_info import RUNNING_SOFTWARE, STARTUP_LOG_PREFIX

ASSETS = Path(__file__).parent / "resources"

bearer = HTTPBearer(auto_error=False)
basic = HTTPBasic(auto_error=False)


class FrontendPath(PathConvertor):
    # Exclude reserved prefixes during routing so API 404, 405 and redirect
    # responses never reach browser authentication or the React entry point.
    regex = r"(?!(?:api|static|docs|redoc|openapi\.json|actions)(?:/|$)).*"


register_url_convertor("aws_frontend", FrontendPath())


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
    repository_discovery_interval: int | None = Field(default=None, ge=1, le=86400)
    invitation_poll_interval: int | None = Field(default=None, ge=1, le=86400)
    invitation_manager_enabled: bool | None = None
    auto_accept_enabled: bool | None = None
    notification_overlap: int | None = Field(default=None, ge=1, le=86400)
    agent_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None
    max_concurrent_jobs: int = Field(default=1, ge=1)
    automatic_gc_enabled: bool = True
    gc_interval: int = Field(default=3600, ge=1, le=604800)
    checkout_retention_hours: float = Field(default=24, ge=0, le=87600)
    artifact_retention_hours: float = Field(default=24, ge=0, le=87600)
    low_disk_warning_gib: float = Field(default=5, ge=0, le=1048576)
    minimum_free_space_gib: float = Field(default=2, ge=0, le=1048576)


class CleanupPreview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    bypass_retention: bool = False


class CleanupConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    preview_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    confirmed: bool

    @field_validator("confirmed")
    @classmethod
    def require_confirmation(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Confirm the cleanup preview before starting cleanup")
        return value


class Monitoring(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool


class InvitationDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    accept: bool
    confirmed: bool = False


class TrustedInviter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    login: str
    expected_id: int | None = None


class Pause(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    paused: bool


def same_origin(socket: WebSocket) -> bool:
    """Use the public Host and the scheme established by the trusted proxy."""
    origins = socket.headers.getlist("origin")
    hosts = socket.headers.getlist("host")
    if len(origins) != 1 or len(hosts) != 1:
        return False
    scheme = "https" if socket.url.scheme == "wss" else "http"
    default_port = 443 if scheme == "https" else 80
    try:
        origin = urlsplit(origins[0])
        expected = urlsplit(f"{scheme}://{hosts[0]}")
        for url in (origin, expected):
            if not url.hostname or url.username is not None or url.path or url.query or url.fragment:
                return False
        origin_port = origin.port if origin.port is not None else default_port
        expected_port = expected.port if expected.port is not None else default_port
        return origin.scheme == scheme and origin.hostname == expected.hostname and origin_port == expected_port
    except ValueError:
        return False


def create_app(paths: Paths | None = None, *, runtime: Runtime | None = None) -> FastAPI:
    paths = paths or Paths()
    service = runtime or Runtime(paths)
    csrf = secrets.token_urlsafe(32)
    # The browser may know its management password. Use a service-only key
    # for cursors so clients cannot forge offsets that bypass line redaction.
    cursor_key = hmac.digest(service.machine_token.encode(), b"agent-worker-service/log-cursor", "sha256")
    hub = ChangeHub()
    service.notify = hub.notify

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        hub.start()
        try:
            await run_in_threadpool(service.start)
            print(STARTUP_LOG_PREFIX + json.dumps(RUNNING_SOFTWARE), file=sys.stderr, flush=True)
        except BaseException:
            hub.close()
            raise
        try:
            yield
        finally:
            hub.close()
            await run_in_threadpool(service.close)

    app = FastAPI(title="Agent Worker Service", version=__version__, lifespan=lifespan)
    app.state.runtime = service
    app.state.change_hub = hub
    api = APIRouter(prefix="/api/v1")
    frontend = ASSETS / "frontend"
    app.mount("/static/assets", StaticFiles(directory=frontend / "assets"), name="static")

    @app.get("/static/theme.js", include_in_schema=False)
    def theme_script() -> FileResponse:
        return FileResponse(frontend / "theme.js")

    @app.middleware("http")
    async def response_headers(request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path not in ("/docs", "/redoc"):
            policy = "default-src 'self'; style-src 'self'; form-action 'self'; frame-ancestors 'none'"
            # Explicitly permit the matching WebSocket origin for browsers
            # that interpret 'self' as the HTTP(S) scheme only.
            host = request.headers.get("host", "")
            if re.fullmatch(r"[A-Za-z0-9._:\[\]-]+", host):
                scheme = "wss" if request.url.scheme == "https" else "ws"
                policy += f"; connect-src 'self' {scheme}://{host}"
            response.headers["Content-Security-Policy"] = policy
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

    def credential(request: Request | WebSocket) -> tuple[str, str]:
        authorization = request.headers.get("authorization", "")
        scheme, _, value = authorization.partition(" ")
        return scheme.lower(), value

    def authenticate_management(request: Request | WebSocket) -> str:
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

    @api.websocket("/ws")
    async def websocket(socket: WebSocket) -> None:
        if not same_origin(socket):
            await socket.close(code=1008)
            return
        try:
            authenticate_management(socket)
        except HTTPException:
            await socket.close(code=1008)
            return
        await hub.serve(socket, lambda: service.heartbeat)

    @api.get("/session", dependencies=[Depends(management)])
    def session() -> dict:
        return {"csrf": csrf}

    def mutation(request: Request, mode=Depends(management)):
        if mode == "basic" and not hmac.compare_digest(request.headers.get("X-CSRF-Token", "").encode(), csrf.encode()):
            raise HTTPException(403, "CSRF token missing or invalid")

    def browser(request: Request, _basic=Depends(basic)):
        return authenticate_management(request)

    def registration(request: Request, _bearer=Depends(bearer)):
        scheme, value = credential(request)
        if scheme != "bearer" or not hmac.compare_digest(value.encode(), service.registration_token.encode()):
            raise HTTPException(403, "Separate repository registration credential required")

    def public(value):
        return service.redactor.value(value)

    def repositories():
        pending = service.store.investigations()
        errors = {}
        worker = service.worker
        if worker:
            with worker.snapshot_lock:
                errors = worker.investigation_snapshot
        items = []
        for record in service.store.repositories():
            item = {key: value for key, value in record.items() if key != "generation"}
            item["investigations"] = pending.get(record["name"], [])
            for investigation in item["investigations"]:
                key = (record["name"], investigation["kind"], investigation["number"])
                investigation["error"] = errors.get(key)
            item["name_reused"] = item["name"].startswith("@")
            item["name"] = item["last_name"] or item["name"]
            item["permissions"] = json.loads(item["permissions"]) if item["permissions"] else None
            items.append(item)
        return public(items)

    def configuration():
        status = service.status()
        return public({"identity": service.identity.model_dump(), "desired": status["desired_config"],
                       "effective": status.get("effective_config"), "pending": status["desired_config"] != status.get("effective_config")})

    @api.get("/health")
    def health():
        if not service.healthy():
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok"}

    @api.get("/version")
    def version() -> dict[str, str | None]:
        return {
            "api_version": API_VERSION,
            "version": RUNNING_SOFTWARE["version"],
            "commit": RUNNING_SOFTWARE["commit"],
            "build_time": RUNNING_SOFTWARE["build_time"],
        }

    @api.get("/status", dependencies=[Depends(management)])
    def status():
        return service.status()

    @api.get("/resource-usage", dependencies=[Depends(management)])
    def resource_usage() -> ResourceUsage:
        return read_resource_usage(paths.root)

    @api.get("/storage", dependencies=[Depends(management)])
    def storage() -> dict:
        assert service.garbage is not None
        return service.garbage.view()

    @api.post("/storage/preview", status_code=202, dependencies=[Depends(mutation)])
    def preview_cleanup(body: CleanupPreview) -> dict:
        assert service.garbage is not None
        service.garbage.request_preview(body.bypass_retention)
        return service.garbage.view()

    @api.post("/storage/cleanup", status_code=202, dependencies=[Depends(mutation)])
    def clean_checkouts(body: CleanupConfirmation) -> dict:
        assert service.garbage is not None
        service.garbage.request_cleanup(body.preview_id)
        return service.garbage.view()

    @api.get("/jobs", dependencies=[Depends(management)])
    def jobs(state: str | None = None, repo: str | None = None, kind: Literal["issue", "review"] | None = None,
             offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        return public(service.jobs(state=state, repo=repo, kind=kind, offset=offset, limit=limit))

    @api.get("/jobs/{job_id}", dependencies=[Depends(management)])
    def job(job_id: int):
        return public(service.store.job(job_id, active=service.scheduler.owns(job_id)))

    @api.get("/jobs/{job_id}/logs", dependencies=[Depends(management)])
    def logs(job_id: int, limit: int = Query(65536, ge=1, le=65536)):
        service.store.require_job(job_id)
        return {"log": service.redactor.tail(service.paths.state / "runs" / str(job_id) / "codex.log", limit), "limit": limit}

    @api.get("/jobs/{job_id}/logs/stream", dependencies=[Depends(management)])
    def log_stream(job_id: int, cursor: str = Query("", max_length=512)) -> dict:
        service.store.require_job(job_id)
        return read_log(service.paths.state / "runs" / str(job_id) / "codex.log", service.redactor, cursor_key, cursor)

    @api.get("/jobs/{job_id}/activity", dependencies=[Depends(management)])
    def job_activity(job_id: int, attempt: int | None = Query(None, ge=1, le=2**63 - 1),
                     cursor: str = Query("", max_length=64),
                     before: int | None = Query(None, ge=1, le=2**63 - 1),
                     limit: int = Query(30, ge=0, le=50)):
        state, attempt_states = service.store.job_activity_state(job_id)
        try:
            return public(read_activity(service.paths.state / "runs" / str(job_id),
                                        running=state == "running" or service.scheduler.owns(job_id),
                                        attempt_states=attempt_states, attempt_number=attempt,
                                        cursor=cursor, before=before, limit=limit))
        except (OSError, sqlite3.Error, ValueError):
            return {**empty_activity(), "error": "Structured activity data could not be read."}

    @api.get("/jobs/{job_id}/changes", dependencies=[Depends(management)])
    def job_changes(job_id: int, attempt: int | None = Query(None, ge=1, le=2**63 - 1)):
        service.store.require_job(job_id)
        try:
            return public(read_job_changes(service.paths.state / "runs" / str(job_id), attempt))
        except (OSError, sqlite3.Error, ValueError):
            return {"recorded": False, "files": [], "error": "Captured checkout changes could not be read."}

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

    @api.post("/repositories/refresh", status_code=202, dependencies=[Depends(mutation)])
    def refresh_repositories():
        service.request_repository_refresh()
        return {"status": "queued"}

    @api.patch("/repositories/{owner}/{repo}/monitoring", dependencies=[Depends(mutation)])
    def monitoring(owner: str, repo: str, body: Monitoring):
        service.set_monitoring(f"{owner}/{repo}", body.enabled)
        return {"enabled": body.enabled}

    @api.patch("/repositories/{owner}/{repo}/unrestricted", dependencies=[Depends(mutation)])
    def repository_execution(owner: str, repo: str, body: Monitoring):
        service.set_unrestricted(f"{owner}/{repo}", body.enabled)
        return {"enabled": body.enabled}

    @api.patch("/repository-identities/{identifier}/monitoring", dependencies=[Depends(mutation)])
    def monitoring_by_id(identifier: int, body: Monitoring):
        service.set_monitoring(identifier, body.enabled)
        return {"enabled": body.enabled}

    @api.patch("/repository-identities/{identifier}/unrestricted", dependencies=[Depends(mutation)])
    def execution_by_id(identifier: int, body: Monitoring):
        service.set_unrestricted(identifier, body.enabled)
        return {"enabled": body.enabled}

    @api.get("/invitations", dependencies=[Depends(management)])
    def invitation_list():
        return public({"invitations": service.inventory.invitations(), "trusted": service.inventory.trusted()})

    @api.post("/invitations/refresh", status_code=202, dependencies=[Depends(mutation)])
    def refresh_invitations():
        service.request_invitation_refresh()
        return {"status": "queued"}

    @api.post("/invitations/{identifier}/decision", dependencies=[Depends(mutation)])
    def invitation_decision(identifier: int, body: InvitationDecision):
        service.process_invitation(identifier, body.accept, body.confirmed)
        return {"status": "processed"}

    @api.post("/trusted-inviters", dependencies=[Depends(mutation)])
    def trust_inviter(body: TrustedInviter):
        service.trust_inviter(body.login, body.expected_id)
        return {"status": "saved"}

    @api.delete("/trusted-inviters/{identifier}", status_code=204, dependencies=[Depends(mutation)])
    def untrust_inviter(identifier: int):
        service.untrust_inviter(identifier)

    @api.get("/config", dependencies=[Depends(management)])
    def get_config():
        return configuration()

    @api.patch("/config", dependencies=[Depends(mutation)])
    def patch_config(changes: SettingsPatch):
        service.patch(changes.model_dump(exclude_unset=True))
        return configuration()

    @api.post("/repository-identities/{identifier}/reconciliation", status_code=202, dependencies=[Depends(mutation)])
    def reconcile_repository(identifier: int, reset: bool = False) -> dict:
        service.request_reconciliation(identifier, reset=reset)
        return {"status": "queued"}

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
            data = read_usage(timeout=10, client=service.codex)
            limits = {key: data[key] for key in ("rateLimits", "rateLimitsByLimitId") if data.get(key)}
            if limits:
                return {"available": True, "usage": public(limits)}
        except (RuntimeError, ValueError, OSError, TypeError, KeyError, AttributeError) as error:
            return {"available": False, "error": service.redactor.text(str(error))}
        return {"available": False, "error": "Codex did not report usage limits"}

    @api.get("/account", dependencies=[Depends(management)])
    def codex_account() -> dict:
        try:
            return public(read_account(client=service.codex))
        except (RuntimeError, ValueError, OSError, TypeError, KeyError, AttributeError) as error:
            return {"account": None, "error": service.redactor.text(str(error))}

    @api.get("/models", dependencies=[Depends(management)])
    def settings_models() -> dict:
        try:
            models = [name for name in read_models(timeout=10, client=service.codex) if public(name) == name]
            return {"models": models, "model_error": None if models else "Codex did not report available models"}
        except (RuntimeError, ValueError, OSError, TypeError, KeyError, AttributeError) as error:
            return {"models": [], "model_error": service.redactor.text(str(error))}

    app.include_router(api)

    @app.get("/{path:aws_frontend}", include_in_schema=False, dependencies=[Depends(browser)])
    def frontend_page(path: str) -> FileResponse:
        return FileResponse(frontend / "index.html")

    return app
