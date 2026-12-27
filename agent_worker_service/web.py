"""Authenticated API and server-rendered management pages."""
from __future__ import annotations

import base64
import binascii
import contextlib
import hmac
import json
import math
import re
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Depends, FastAPI, Form, HTTPException, Query, Request, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBearer
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from agent_worker_service import API_VERSION, __version__
from agent_worker_service.codex_usage import read_models, read_usage, usage_buckets
from agent_worker_service.config import Paths
from agent_worker_service.context import validate_identity, validate_repo
from agent_worker_service.live import ChangeHub
from agent_worker_service.log_stream import read_log
from agent_worker_service.managed_update import UpdateError, mutations_blocked
from agent_worker_service.runtime import Runtime
from agent_worker_service.software import RefSource, SoftwareUpdates, available_refs
from agent_worker_service.store import Conflict, Missing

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
    repository_discovery_interval: int | None = Field(default=None, ge=1, le=86400)
    invitation_poll_interval: int | None = Field(default=None, ge=1, le=86400)
    invitation_manager_enabled: bool | None = None
    auto_accept_enabled: bool | None = None
    notification_overlap: int | None = Field(default=None, ge=1, le=86400)
    agent_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None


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


class SoftwareInstall(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: RefSource
    ref: str = Field(min_length=1, max_length=1024)
    sha: str = Field(min_length=40, max_length=40)
    confirmed: bool


class SoftwareRollback(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    selection: str = Field(min_length=1, max_length=64)
    confirmed: bool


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
    software = SoftwareUpdates(paths)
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
    templates = Jinja2Templates(directory=ASSETS / "templates")
    templates.env.filters["timestamp"] = lambda value: (
        datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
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

    @app.exception_handler(UpdateError)
    async def update_error(request, error):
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
        if mutations_blocked(paths.root):
            raise HTTPException(409, "Service changes are paused for software activation")

    def browser(request: Request, _basic=Depends(basic)):
        return authenticate_management(request)

    def browser_mutation(request: Request, token: Annotated[str, Form()], _mode=Depends(browser)):
        if not hmac.compare_digest(token.encode(), csrf.encode()):
            raise HTTPException(403, "CSRF token missing or invalid")
        if mutations_blocked(paths.root):
            raise HTTPException(409, "Service changes are paused for software activation")

    def registration(request: Request, _bearer=Depends(bearer)):
        scheme, value = credential(request)
        if scheme != "bearer" or not hmac.compare_digest(value.encode(), service.registration_token.encode()):
            raise HTTPException(403, "Separate repository registration credential required")
        if mutations_blocked(paths.root):
            raise HTTPException(409, "Service changes are paused for software activation")

    def public(value):
        return service.redactor.value(value)

    def repositories():
        items = []
        for record in service.store.repositories():
            item = {key: value for key, value in record.items() if key != "generation"}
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
        if not service.thread or not service.thread.is_alive() or not service.access_thread or not service.access_thread.is_alive():
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return {"status": "ok"}

    @api.get("/version")
    def version():
        return {"version": __version__, "api_version": API_VERSION}

    @api.get("/software", dependencies=[Depends(management)])
    def software_status():
        return public(software.status())

    @api.get("/software/refs", dependencies=[Depends(management)])
    def software_refs(source: RefSource):
        return public(available_refs(source))

    @api.post("/software/install", status_code=202, dependencies=[Depends(mutation)])
    def software_install(body: SoftwareInstall):
        result = software.install(body.source, body.ref, body.sha, body.confirmed)
        service.notify("software.changed")
        return public(result)

    @api.post("/software/rollback", status_code=202, dependencies=[Depends(mutation)])
    def software_rollback(body: SoftwareRollback):
        result = software.rollback(body.selection, body.confirmed)
        service.notify("software.changed")
        return public(result)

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
        service.store.require_job(job_id)
        return {"log": service.redactor.tail(service.paths.state / "runs" / str(job_id) / "codex.log", limit), "limit": limit}

    @api.get("/jobs/{job_id}/logs/stream", dependencies=[Depends(management)])
    def log_stream(job_id: int, cursor: str = Query("", max_length=512)) -> dict:
        service.store.require_job(job_id)
        return read_log(service.paths.state / "runs" / str(job_id) / "codex.log", service.redactor, cursor_key, cursor)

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

    @api.post("/reconciliations", status_code=202, dependencies=[Depends(mutation)])
    def reconcile() -> dict[str, str]:
        service.request_reconciliation()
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
            data = read_usage(timeout=10)
            limits = {key: data[key] for key in ("rateLimits", "rateLimitsByLimitId") if data.get(key)}
            if limits:
                return {"available": True, "usage": public(limits)}
        except (RuntimeError, ValueError, OSError, TypeError, KeyError, AttributeError) as error:
            return {"available": False, "error": service.redactor.text(str(error))}
        return {"available": False, "error": "Codex did not report usage limits"}

    def dashboard_usage() -> dict:
        result = usage()
        if not result["available"]:
            return {"usage_error": result["error"]}
        try:
            buckets = []
            for bucket_id, snapshot in usage_buckets(result["usage"]).items():
                if not snapshot:
                    continue
                windows = []
                for duration, label in ((300, "5-hour"), (10080, "Weekly")):
                    window = next((w for w in (snapshot.get("primary"), snapshot.get("secondary"))
                                   if w and w.get("windowDurationMins") == duration), {})
                    percent = window.get("usedPercent")
                    if not isinstance(percent, (int, float)) or not math.isfinite(percent):
                        percent = None
                    reset = window.get("resetsAt")
                    reset_time = datetime.fromtimestamp(reset, UTC) if isinstance(reset, (int, float)) else None
                    windows.append({"label": label, "percent": percent, "reset": reset_time})
                buckets.append({"name": snapshot.get("limitName") or bucket_id, "windows": windows})
            return {"buckets": buckets, "usage_error": None if buckets else "Codex did not report usage limits"}
        except (AttributeError, ValueError, TypeError, OverflowError, OSError):
            return {"usage_error": "Codex returned invalid usage limits"}

    def settings_models() -> dict:
        try:
            models = [name for name in read_models(timeout=10) if public(name) == name]
            return {"models": models, "model_error": None if models else "Codex did not report available models"}
        except (RuntimeError, ValueError, OSError, TypeError, KeyError, AttributeError) as error:
            return {"model_error": service.redactor.text(str(error))}

    app.include_router(api)

    fragments = {
        "dashboard.html": {"reconciliation", "worker-summary", "activity", "recent-errors", "recent-jobs", "codex-usage"},
        "jobs.html": {"history-table"},
        "job.html": {"job-state", "job-transitions", "job-context"},
        "repositories.html": {"repository-table"},
        "settings.html": {"settings-desired", "settings-effective", "software-update", "invitation-table"},
    }

    def render(request: Request, template: str, **data) -> Response:
        fragment = request.headers.get("X-Live-Fragment")
        if fragment:
            if fragment not in fragments.get(template, set()):
                raise HTTPException(404, "Unknown page fragment")
            template = f"{fragment}.html"
        response = templates.TemplateResponse(request, template, {
            "version": __version__, "csrf": csrf, **data,
        })
        response.headers["Cache-Control"] = "no-store"
        return response

    def redirect(request: Request, path: str) -> Response:
        if request.headers.get("X-Live-Action") == "1":
            return Response(status_code=204)
        return RedirectResponse(path, status_code=303)

    @app.get("/", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def dashboard(request: Request) -> Response:
        fragment = request.headers.get("X-Live-Fragment")
        if fragment == "codex-usage":
            return render(request, "dashboard.html", **dashboard_usage())
        if fragment == "recent-jobs":
            return render(request, "dashboard.html", history=jobs(offset=0, limit=8))
        if fragment == "reconciliation":
            return render(request, "dashboard.html", status=service.status())
        data = {"status": service.status(), "repos": repositories(), "last_discovery": service.inventory.last_discovery(),
                "allow_unrestricted": service.identity.allow_unrestricted}
        if not request.headers.get("X-Live-Fragment"):
            data["history"] = jobs(offset=0, limit=8)
        return render(request, "dashboard.html", **data)

    @app.get("/jobs", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def history(request: Request, state: str | None = None, repo: str | None = None, offset: int = Query(0, ge=0)):
        return render(request, "jobs.html", history=jobs(state=state or None, repo=repo or None, offset=offset, limit=30),
                      filters={"state": state or "", "repo": repo or ""})

    @app.get("/jobs/{job_id}", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def job_details(request: Request, job_id: int) -> Response:
        data = {"job": job(job_id)}
        if not request.headers.get("X-Live-Fragment"):
            data["log"] = logs(job_id, 65536)["log"]
        return render(request, "job.html", **data)

    @app.get("/repositories", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def repo_page(request: Request, search: str = "", status: str = "all") -> Response:
        repos = [row for row in repositories() if search.lower() in row["name"].lower()]
        if status == "monitored":
            repos = [row for row in repos if row["state"] == "ready" and not row["blacklisted"]]
        elif status == "blacklisted":
            repos = [row for row in repos if row["blacklisted"]]
        elif status in ("insufficient", "inaccessible", "blocked"):
            repos = [row for row in repos if row["state"] == status]
        data = {"repos": repos, "last_discovery": service.inventory.last_discovery(),
                "search": search, "filter_status": status, "allow_unrestricted": service.identity.allow_unrestricted}
        if not request.headers.get("X-Live-Fragment"):
            data["config"] = configuration()
        return render(request, "repositories.html", **data)

    @app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(browser)])
    def settings(request: Request, source: RefSource | None = None, selected: str | None = Query(None, max_length=1065)) -> Response:
        fragment = request.headers.get("X-Live-Fragment")
        if fragment == "software-update":
            return render(request, "settings.html", software=software_status(), source=source)
        catalog = settings_models() if fragment in (None, "settings-desired") else {}
        update_data = {}
        if fragment is None:
            update_data = {"software": software_status(), "source": source, "refs": [], "selected": None}
            if source:
                try:
                    update_data["refs"] = software_refs(source)
                    if selected:
                        sha, _, ref = selected.partition(":")
                        match = {"ref": ref, "sha": sha}
                        if match not in update_data["refs"]:
                            raise ValueError("The selected ref moved. Select its current commit and confirm again.")
                        update_data["selected"] = match
                except (ValueError, UpdateError) as error:
                    update_data["ref_error"] = service.redactor.text(str(error))
        return render(request, "settings.html", config=configuration(),
                      invitations=public(service.inventory.invitations()), trusted=public(service.inventory.trusted()),
                      **catalog, **update_data)

    @app.post("/actions/software/install", dependencies=[Depends(browser_mutation)])
    def browser_software_install(request: Request, source: Annotated[RefSource, Form()],
                                 ref: Annotated[str, Form(max_length=1024)], sha: Annotated[str, Form(max_length=40)],
                                 confirmed: Annotated[bool, Form()] = False) -> Response:
        software_install(SoftwareInstall(source=source, ref=ref, sha=sha, confirmed=confirmed))
        return redirect(request, "/settings")

    @app.post("/actions/software/rollback", dependencies=[Depends(browser_mutation)])
    def browser_software_rollback(request: Request, selection: Annotated[str, Form(max_length=64)],
                                  confirmed: Annotated[bool, Form()] = False) -> Response:
        software_rollback(SoftwareRollback(selection=selection, confirmed=confirmed))
        return redirect(request, "/settings")

    @app.post("/actions/reconcile", dependencies=[Depends(browser_mutation)])
    def browser_reconcile(request: Request) -> Response:
        service.request_reconciliation()
        return redirect(request, "/")

    @app.post("/actions/poll", dependencies=[Depends(browser_mutation)])
    def browser_poll(request: Request) -> Response:
        service.request_poll()
        return redirect(request, "/")

    @app.post("/actions/pause", dependencies=[Depends(browser_mutation)])
    def browser_pause(request: Request, paused: Annotated[bool, Form()]) -> Response:
        service.pause(paused)
        return redirect(request, "/")

    @app.post("/actions/retry/{job_id}", dependencies=[Depends(browser_mutation)])
    def browser_retry(request: Request, job_id: int) -> Response:
        service.retry(job_id)
        return redirect(request, f"/jobs/{job_id}")

    @app.post("/actions/add-repository", response_class=HTMLResponse, dependencies=[Depends(browser_mutation)])
    def browser_add_repository(request: Request, repository: Annotated[str, Form()] = "") -> Response:
        try:
            service.register(repository)
        except ValueError as error:
            if request.headers.get("X-Live-Action") == "1":
                raise
            response = render(request, "repositories.html", repos=repositories(), config=configuration(),
                              error=service.redactor.text(str(error)))
            response.status_code = 422
            return response
        return redirect(request, "/repositories")

    @app.post("/actions/remove/{owner}/{repo}", dependencies=[Depends(browser_mutation)])
    def browser_remove(request: Request, owner: str, repo: str) -> Response:
        service.remove(f"{owner}/{repo}")
        return redirect(request, "/repositories")

    @app.post("/actions/repository-refresh", dependencies=[Depends(browser_mutation)])
    def browser_repository_refresh(request: Request) -> Response:
        service.request_repository_refresh()
        return redirect(request, "/repositories")

    @app.post("/actions/monitoring/{owner}/{repo}", dependencies=[Depends(browser_mutation)])
    def browser_monitoring(request: Request, owner: str, repo: str, enabled: Annotated[bool, Form()]) -> Response:
        service.set_monitoring(f"{owner}/{repo}", enabled)
        return redirect(request, "/repositories")

    @app.post("/actions/repository-execution/{owner}/{repo}", dependencies=[Depends(browser_mutation)])
    def browser_execution(request: Request, owner: str, repo: str, enabled: Annotated[bool, Form()]) -> Response:
        service.set_unrestricted(f"{owner}/{repo}", enabled)
        return redirect(request, "/repositories")

    @app.post("/actions/monitoring-id/{identifier}", dependencies=[Depends(browser_mutation)])
    def browser_monitoring_id(request: Request, identifier: int, enabled: Annotated[bool, Form()]) -> Response:
        service.set_monitoring(identifier, enabled)
        return redirect(request, "/repositories")

    @app.post("/actions/repository-execution-id/{identifier}", dependencies=[Depends(browser_mutation)])
    def browser_execution_id(request: Request, identifier: int, enabled: Annotated[bool, Form()]) -> Response:
        service.set_unrestricted(identifier, enabled)
        return redirect(request, "/repositories")

    @app.post("/actions/invitations/refresh", dependencies=[Depends(browser_mutation)])
    def browser_invitation_refresh(request: Request) -> Response:
        service.request_invitation_refresh()
        return redirect(request, "/settings")

    @app.post("/actions/invitations/{identifier}/decision", dependencies=[Depends(browser_mutation)])
    def browser_invitation_decision(request: Request, identifier: int, accept: Annotated[bool, Form()],
                                    confirmed: Annotated[bool, Form()] = False) -> Response:
        service.process_invitation(identifier, accept, confirmed)
        return redirect(request, "/settings")

    @app.post("/actions/trusted-inviters", dependencies=[Depends(browser_mutation)])
    def browser_trust_inviter(request: Request, login: Annotated[str, Form()], expected_id: Annotated[int | None, Form()] = None) -> Response:
        service.trust_inviter(login, expected_id)
        return redirect(request, "/settings")

    @app.post("/actions/trusted-inviters/{identifier}/remove", dependencies=[Depends(browser_mutation)])
    def browser_untrust_inviter(request: Request, identifier: int) -> Response:
        service.untrust_inviter(identifier)
        return redirect(request, "/settings")

    @app.post("/actions/settings/model", dependencies=[Depends(browser_mutation)])
    def browser_model(request: Request, model: Annotated[str, Form(max_length=200)] = "") -> Response:
        service.patch({"model": model or None})
        return redirect(request, "/settings")

    @app.post("/actions/settings", dependencies=[Depends(browser_mutation)])
    def browser_settings(request: Request, interval: Annotated[int, Form()], reconciliation_interval: Annotated[int, Form()],
                         notification_overlap: Annotated[int, Form()], agent_id: Annotated[str, Form()] = "",
                         model: Annotated[str, Form()] = "", reasoning_effort: Annotated[str, Form()] = "",
                         repository_discovery_interval: Annotated[int | None, Form()] = None,
                         invitation_poll_interval: Annotated[int | None, Form()] = None,
                         invitation_manager_enabled: Annotated[bool, Form()] = False,
                         auto_accept_enabled: Annotated[bool, Form()] = False) -> Response:
        changes = dict(interval=interval, reconciliation_interval=reconciliation_interval, notification_overlap=notification_overlap,
                       agent_id=agent_id or None, model=model or None, reasoning_effort=reasoning_effort or None)
        if repository_discovery_interval is not None:
            changes["repository_discovery_interval"] = repository_discovery_interval
        if invitation_poll_interval is not None:
            changes.update(invitation_poll_interval=invitation_poll_interval,
                           invitation_manager_enabled=invitation_manager_enabled,
                           auto_accept_enabled=auto_accept_enabled)
        service.patch(changes)
        return redirect(request, "/settings")

    return app
