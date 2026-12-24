"""Tests for the structured wide expert-parallelism (wide-ep) deployment adapter."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from llm_d_lens.deploy.providers.guide_adapter import GuideDefinition, GuideDeploymentArtifact
from llm_d_lens.deploy.providers.wide_ep import WideEpAdapter


def _adapter(tmp_path: Path, *, accelerator: str = "gpu", sources: dict | None = None) -> WideEpAdapter:
    adapter = WideEpAdapter.__new__(WideEpAdapter)
    adapter._definition = GuideDefinition("wide-ep", "source", "content", "supported-core")
    adapter._sources = sources if sources is not None else {"base": tmp_path}
    adapter._root = tmp_path
    adapter._environment = None
    adapter._accelerator = accelerator
    adapter._guide_root = tmp_path
    return adapter


def test_discover_reports_the_validated_accelerator_for_this_run(tmp_path):
    import llm_d_lens.deploy.providers.wide_ep as wide_ep

    monkeypatch_sources = {"base": tmp_path}
    adapter = WideEpAdapter.__new__(WideEpAdapter)
    adapter._accelerator = "xpu"
    adapter._sources = monkeypatch_sources
    adapter._definition = GuideDefinition(
        "wide-ep",
        "local-wide-ep",
        "hash",
        "supported-core",
        {
            "variants": sorted(monkeypatch_sources),
            "default_variant": "base",
            "accelerators": [key for key in wide_ep._VALIDATED_ACCELERATORS if key == adapter._accelerator],
            "structured_custom_parameters": True,
        },
    )
    definition = adapter.discover()
    assert definition.capabilities["accelerators"] == ["xpu"]
    assert definition.capabilities["default_variant"] == "base"


def test_validate_inputs_rejects_amd_naturally_when_no_overlay_is_discovered(tmp_path):
    # amd is upstream-validated but Lens has no registered hardware profile for it yet, so
    # guide_overlays() finds no Kustomize entry points; this must fail the same generic way
    # as any other guide missing its accelerator overlay, not via a hardcoded amd rejection.
    adapter = _adapter(tmp_path, accelerator="amd", sources={})
    result = adapter.validate_inputs(adapter._definition, {}, {"model": {"name": "m"}, "runtime": {"image": "r:v1"}})
    assert result.accepted is False
    assert "registered hardware profile" not in result.reasons[0]


def test_validate_inputs_requires_model_name():
    adapter = WideEpAdapter.__new__(WideEpAdapter)
    adapter._accelerator = "gpu"
    adapter._sources = {"base": Path(".")}
    result = adapter.validate_inputs(None, {}, {"runtime": {"image": "r:v1"}})
    assert result.accepted is False
    assert "model.name" in result.reasons[0]


@pytest.mark.asyncio
async def test_render_patches_model_image_and_env_for_every_rendered_role(tmp_path):
    import llm_d_lens.deploy.providers.wide_ep as wide_ep

    documents = [
        {
            "kind": "Deployment",
            "metadata": {"name": f"wide-ep-vllm-{role}"},
            "spec": {
                "template": {
                    "spec": {
                        "containers": [
                            {"name": "modelserver", "args": ["old-model", "--max-model-len=32000"], "env": []}
                        ]
                    }
                }
            },
        }
        for role in ("prefill", "decode")
    ]
    process = Mock(returncode=0)
    process.communicate = AsyncMock(return_value=(yaml.safe_dump_all(documents).encode(), b""))
    monkeypatch_exec = AsyncMock(return_value=process)
    import asyncio as real_asyncio

    original_exec = real_asyncio.create_subprocess_exec
    real_asyncio.create_subprocess_exec = monkeypatch_exec
    wide_ep.resolve_mount = AsyncMock(return_value=None)
    try:
        adapter = _adapter(tmp_path)
        overrides = {
            "model": {"name": "deepseek-ai/DeepSeek-V2-Lite-Chat"},
            "runtime": {"image": "example/vllm:latest"},
        }
        artifact = await adapter.render(adapter._definition, overrides)
    finally:
        real_asyncio.create_subprocess_exec = original_exec

    rendered = list(yaml.safe_load_all(Path(artifact.manifest_ref).read_text(encoding="utf-8")))
    for document in rendered:
        container = document["spec"]["template"]["spec"]["containers"][0]
        assert container["args"][0] == "deepseek-ai/DeepSeek-V2-Lite-Chat"
        assert container["image"] == "example/vllm:latest"
    assert sorted(artifact.deployment_contract["readinessDeployments"]) == [
        "wide-ep-vllm-decode",
        "wide-ep-vllm-prefill",
    ]


class _ReadinessRunner:
    roles = ("prefill", "decode")
    conditions = {"ready": True}

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    async def __call__(self, command: list[str]) -> tuple[int, str, str]:
        self.commands.append(command)
        if command[1:3] == ["get", "pods"]:
            pods = [
                {
                    "metadata": {"name": f"wide-ep-{role}-0"},
                    "status": {"conditions": [{"type": "Ready", "status": "True"}]},
                }
                for role in self.roles
            ]
            return 0, json.dumps({"items": pods}), ""
        if command[1:3] == ["get", "endpointslices"]:
            item = {
                "metadata": {"labels": {"kubernetes.io/service-name": "wide-ep-epp"}},
                "endpoints": [{"addresses": ["10.0.0.1"], "conditions": self.conditions}],
            }
            return 0, json.dumps({"items": [item]}), ""
        if command[1:3] == ["get", "service"]:
            return (
                0,
                json.dumps(
                    {
                        "items": [
                            {"metadata": {"name": "wide-ep-epp"}, "spec": {"ports": [{"name": "http", "port": 80}]}}
                        ]
                    }
                ),
                "",
            )
        return 0, "deployment successfully rolled out", ""


@pytest.mark.asyncio
async def test_readiness_discovers_the_epp_endpoint():
    adapter = _adapter(Path("."), accelerator="gpu")
    adapter._runner = _ReadinessRunner()
    adapter._timeout = 30
    execution = {
        "namespace": "llmd-test",
        "_artifact": GuideDeploymentArtifact(
            "wide-ep", "hash", deployment_contract={"readinessDeployments": ["wide-ep-prefill", "wide-ep-decode"]}
        ),
    }
    result = await adapter.readiness(execution)
    assert result.accepted is True
    assert execution["endpoint_url"] == "http://wide-ep-epp.llmd-test.svc:80"
    for conditions in ({"ready": False}, {"ready": True, "terminating": True}):
        adapter._runner.conditions = conditions
        result = await adapter.readiness(execution)
        assert not result.accepted and "routing endpoints" in result.reasons[0]
        assert "endpoint_url" not in execution
    adapter._runner.conditions = {"ready": True}
    for roles in ((), ("decode",)):
        adapter._runner.roles = roles
        result = await adapter.readiness(execution)
        assert not result.accepted and "0/1 ready" in result.reasons[0]


@pytest.mark.asyncio
async def test_failed_scale_is_reported_and_remaining_workloads_are_stopped():
    adapter = _adapter(Path("."))
    adapter._runner = AsyncMock(side_effect=[(1, "", "Forbidden"), (0, "scaled", "")])
    artifact = GuideDeploymentArtifact(
        "wide-ep", "hash", deployment_contract={"readinessDeployments": ["prefill", "decode"]}
    )
    result = await adapter.stop({"namespace": "llmd-test"}, artifact)
    assert not result["stopped"]
    assert "Deployment/prefill: Forbidden" in result["error"]
    assert adapter._runner.await_count == 2


@pytest.mark.asyncio
async def test_stop_patches_disaggregatedset_role_replicas(tmp_path):
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "kind": "DisaggregatedSet",
                "metadata": {"name": "wide-ep"},
                "spec": {
                    "roles": [
                        {"name": "prefill", "spec": {"replicas": 16}},
                        {"name": "decode", "spec": {"replicas": 16}},
                    ]
                },
            }
        )
    )
    adapter = _adapter(tmp_path, accelerator="gpu")
    runner = _ReadinessRunner()
    adapter._runner = runner
    artifact = GuideDeploymentArtifact(
        "wide-ep", "hash", manifest_ref=str(manifest), deployment_contract={"readinessDeployments": []}
    )

    def monkeypatch_resources(_artifact):
        return [("DisaggregatedSet", "wide-ep")]

    adapter._workload_resources = staticmethod(monkeypatch_resources)
    result = await adapter.stop({"namespace": "llmd-test"}, artifact)
    assert result["stopped"] is True
    patch_command = next(command for command in runner.commands if command[1] == "patch")
    patch = json.loads(patch_command[-1])
    assert patch == [
        {"op": "add", "path": "/spec/roles/0/spec/replicas", "value": 0},
        {"op": "add", "path": "/spec/roles/1/spec/replicas", "value": 0},
    ]
