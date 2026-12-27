"""Service paths, immutable identity settings and validated runtime settings."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .context import validate_agent_id, validate_identity


class RuntimeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    interval: int = Field(default=10, ge=1, le=86400)
    reconciliation_interval: int = Field(default=600, ge=1, le=604800)
    repository_discovery_interval: int = Field(default=60, ge=1, le=86400)
    invitation_poll_interval: int = Field(default=60, ge=1, le=86400)
    invitation_manager_enabled: bool = False
    auto_accept_enabled: bool = False
    notification_overlap: int = Field(default=60, ge=1, le=86400)
    agent_id: str | None = Field(default=None, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    reasoning_effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = None

    @field_validator("agent_id")
    @classmethod
    def agent(cls, value):
        return validate_agent_id(value)

    @field_validator("model")
    @classmethod
    def model_name(cls, value):
        if value is not None and (not value.strip() or not value.isprintable() or value.startswith("-")):
            raise ValueError("Model must be a nonempty printable model name")
        return value


class Identity(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    developer: str
    manager: str
    allow_unrestricted: bool = False

    @model_validator(mode="after")
    def separate_accounts(self):
        validate_identity(self.developer)
        validate_identity(self.manager)
        if self.developer.lower() == self.manager.lower():
            raise ValueError("Developer and manager must be separate GitHub accounts")
        return self


class Paths:
    def __init__(self, root: Path | None = None):
        default = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "agent-worker-service"
        self.root = (root or default).expanduser().resolve()
        self.config = self.root / "config"
        self.state = self.root / "state"
        self.checkouts = self.root / "checkouts"
        self.logs = self.root / "logs"
        self.database = self.state / "queue.sqlite3"
        self.identity = self.config / "identity.json"
        self.machine_token = self.config / "github-token"
        self.management_token = self.config / "management-token"
        self.registration_token = self.config / "registration-token"

    def prepare(self):
        for path in (self.root, self.config, self.state, self.checkouts, self.logs):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.chmod(0o700)
