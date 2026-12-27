"""Per-issue Codex configuration and safe configuration failure diagnostics."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from agent_worker_service.codex_app_server import CodexAppServerClient, Incompatible
from agent_worker_service.codex_usage import read_model_catalog, read_model_defaults

LOGGER = logging.getLogger(__name__)


class InvalidJobConfiguration(RuntimeError):
    """An explicit issue configuration cannot be used by Codex."""


def resolve(labels: list[dict[str, Any] | str], defaults: dict[str, Any]) -> dict[str, Any]:
    configuration: dict[str, Any] = {}
    errors = []
    names = [label["name"] if isinstance(label, dict) else label for label in labels]
    for field, prefix in (("model", "model:"), ("reasoning_effort", "reasoning:")):
        values = [name[len(prefix):] for name in names if name.startswith(prefix)]
        configuration[field] = {
            "requested": values if values else [],
            "value": defaults.get(field) if not values else values[0] if len(values) == 1 else None,
            "source": "GitHub label" if values else "Default",
        }
        if len(values) > 1:
            errors.append(f"Multiple {prefix} labels")
        elif values and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}", values[0]):
            errors.append(f"Empty or malformed {prefix} label")
    if errors:
        configuration["error"] = "; ".join(errors)
    return configuration


def validate(configuration: dict[str, Any], workdir: Path | None = None, *, client: CodexAppServerClient | None = None) -> None:
    if configuration.get("error"):
        raise InvalidJobConfiguration(configuration["error"])
    if all(configuration[field]["source"] == "Default" for field in ("model", "reasoning_effort")):
        return
    try:
        catalog = read_model_catalog(include_hidden=True, cwd=workdir, **({"client": client} if client else {}))
    except Incompatible:
        raise
    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
        LOGGER.warning("Codex model catalog unavailable; relying on invocation diagnostics")
        return
    model = configuration["model"]["value"]
    effort = configuration["reasoning_effort"]["value"]
    if model is not None and not any(item["model"] == model for item in catalog):
        raise InvalidJobConfiguration("Requested model is unavailable in the Codex account catalog")
    if workdir is not None and (model is None or effort is None):
        try:
            defaults = read_model_defaults(workdir, **({"client": client} if client else {}))
            model = model or defaults.get("model")
            effort = effort or defaults.get("model_reasoning_effort")
            if model is None:
                default_models = [item["model"] for item in catalog if item.get("isDefault") is True]
                if len(default_models) == 1:
                    model = default_models[0]
        except Incompatible:
            raise
        except (RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError):
            LOGGER.warning("Codex defaults unavailable; relying on invocation diagnostics")
    selected = next((item for item in catalog if item["model"] == model), None)
    if not effort:
        return
    if selected is not None:
        candidates = [selected]
    else:
        # Without a configured model, Codex chooses its own default. Reject an
        # effort only if none of the reported models supports it.
        candidates = catalog
    capabilities = [item.get("supportedReasoningEfforts") for item in candidates]
    if capabilities and all(isinstance(options, list) for options in capabilities):
        if all(isinstance(option, dict) and isinstance(option.get("reasoningEffort"), str)
               for options in capabilities for option in options):
            supported = {option["reasoningEffort"] for options in capabilities for option in options}
            if effort not in supported:
                raise InvalidJobConfiguration("Requested reasoning effort is unsupported for the selected model configuration")


def startup_error(message: str) -> str | None:
    """Recognize configuration diagnostics without publishing raw CLI output."""
    message = message.lower()
    model_rejection = (
        r"model.{0,200}(?:not (?:found|available|supported|exist|accessible|enabled)|does not exist)"
        r"|(?:unknown|unsupported|invalid) model\b|model_not_found"
        r"|(?:no access to|not have access to).{0,80}model"
    )
    effort_rejection = (
        r"(?:reasoning[_ .]effort).{0,200}(?:unsupported|not supported|invalid|not available|must be|"
        r"unknown variant|not one of|expected one of|does not support)"
        r"|(?:unsupported|invalid) (?:reasoning|value.{0,100}reasoning)"
    )
    if re.search(effort_rejection, message):
        return "Codex rejected the requested reasoning effort or model/effort combination"
    if re.search(model_rejection, message):
        return "Codex rejected the requested model or account access"
    return None
