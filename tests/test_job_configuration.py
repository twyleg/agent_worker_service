from pathlib import Path

import pytest

from agent_worker_service import executor, job_configuration


@pytest.mark.parametrize("labels, model, effort", [
    ([], "default", "medium"),
    (["model:new-model"], "new-model", "medium"),
    (["reasoning:high"], "default", "high"),
    (["model:new-model", "reasoning:high", "assigned_agent:one", "other"], "new-model", "high"),
])
def test_resolve(labels, model, effort):
    result = job_configuration.resolve(labels, {"model": "default", "reasoning_effort": "medium"})
    assert result["model"]["value"] == model
    assert result["reasoning_effort"]["value"] == effort
    assert "error" not in result


@pytest.mark.parametrize("labels", [["model:"], ["reasoning:"], ["model:bad value"], ["model:-bad"],
                                    ["reasoning:low", "reasoning:high"]])
def test_invalid_labels(labels):
    with pytest.raises(job_configuration.InvalidJobConfiguration):
        job_configuration.validate(job_configuration.resolve(labels, {}))


@pytest.mark.parametrize("diagnostic", ["The model is not supported with this account", "Unknown model xyz", "Invalid reasoning effort"])
def test_cli_rejects_configuration(tmp_path: Path, monkeypatch, diagnostic):
    from unittest.mock import Mock
    from agent_worker_service.codex_app_server import CodexAppServerClient, RequestRejected

    client = CodexAppServerClient()
    monkeypatch.setattr(client, "request", Mock(
        side_effect=RequestRejected("thread/start", {"code": -32600, "message": diagnostic})
    ))
    monkeypatch.setattr("agent_worker_service.codex_conversation.account_snapshot", lambda client: None)
    with pytest.raises(job_configuration.InvalidJobConfiguration):
        executor.run_codex(tmp_path, {}, tmp_path / "run", "manager", model="model-new",
                           reasoning_effort="high", client=client)
    method, params = client.request.call_args.args
    assert method == "thread/start"
    assert params["model"] == "model-new"
    assert params["config"]["model_reasoning_effort"] == "high"


def test_ordinary_failure_is_not_configuration_error():
    assert job_configuration.startup_error("Connection timed out while contacting model endpoint") is None
    assert job_configuration.startup_error("Rate limit exceeded") is None


def test_catalog_accepts_new_effort_and_model(monkeypatch):
    monkeypatch.setattr(job_configuration, "read_model_catalog", lambda **kwargs: [
        {"model": "new-model", "supportedReasoningEfforts": [{"reasoningEffort": "future-effort"}]}
    ])
    configuration = job_configuration.resolve(["model:new-model", "reasoning:future-effort"], {})
    job_configuration.validate(configuration)
    configuration = job_configuration.resolve(["model:new-model", "reasoning:unsupported"], {})
    with pytest.raises(job_configuration.InvalidJobConfiguration):
        job_configuration.validate(configuration)


def test_reasoning_only_checks_configured_cli_default(tmp_path, monkeypatch):
    monkeypatch.setattr(job_configuration, "read_model_catalog", lambda **kwargs: [
        {"model": "default", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]},
        {"model": "other", "supportedReasoningEfforts": [{"reasoningEffort": "high"}]},
    ])
    monkeypatch.setattr(job_configuration, "read_model_defaults", lambda path: {"model": "default"})
    with pytest.raises(job_configuration.InvalidJobConfiguration):
        job_configuration.validate(job_configuration.resolve(["reasoning:high"], {}), tmp_path)
