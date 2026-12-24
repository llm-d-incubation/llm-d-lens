"""``_deploy_accelerator`` resolves a run's hardware from its own data, never an env var."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from llm_d_lens.deploy.application import _deploy_accelerator


def _run(*, provenance=None, source_configurations=()):
    return SimpleNamespace(provenance=provenance or {}, source_configurations=list(source_configurations))


def test_returns_none_when_nothing_recorded_an_accelerator():
    assert _deploy_accelerator(None) is None
    assert _deploy_accelerator(_run()) is None


def test_reads_the_run_s_own_provenance_first():
    run = _run(provenance={"accelerator": "gpu"})
    assert _deploy_accelerator(run) == "gpu"


def test_reads_a_source_configuration_s_officialguide_source_accelerator():
    """Design Configuration records the UI's hardware pick nested under
    ``officialGuide.source.accelerator`` -- the actual shape produced by the
    Configuration module, not a flat top-level key."""
    configuration = SimpleNamespace(
        content={"officialGuide": {"source": {"accelerator": "gpu"}}},
        provenance={},
    )
    run = _run(source_configurations=[configuration])
    assert _deploy_accelerator(run) == "gpu"


def test_reads_a_comparison_draft_s_flat_accelerator_key():
    """The Evaluation comparison-draft flow strips officialGuide but preserves
    a flat ``accelerator`` key (see comparisonConfigurationDraft on the frontend)."""
    configuration = SimpleNamespace(content={"accelerator": "gpu"}, provenance={})
    run = _run(source_configurations=[configuration])
    assert _deploy_accelerator(run) == "gpu"


def test_run_level_provenance_wins_over_a_source_configuration_value():
    configuration = SimpleNamespace(content={"accelerator": "xpu"}, provenance={})
    run = _run(provenance={"accelerator": "gpu"}, source_configurations=[configuration])
    assert _deploy_accelerator(run) == "gpu"


_WIDE_EP_MANIFEST = """
apiVersion: leaderworkerset.x-k8s.io/v1
kind: LeaderWorkerSet
metadata: {name: decode, labels: {llm-d.ai/role: decode}}
spec:
  replicas: 1
  leaderWorkerTemplate:
    size: 2
    workerTemplate:
      metadata: {labels: {llm-d.ai/role: decode, llm-d.ai/inference-serving: "true"}}
      spec:
        resourceClaims: [{name: xpu, resourceClaimTemplateName: xpu-claim}]
        containers:
        - name: vllm
          image: ghcr.io/llm-d/llm-d-xpu:v1.1.0
          args: [vllm serve model]
          env: [{name: DP_SIZE_LOCAL, value: "1"}]
---
kind: ResourceClaimTemplate
metadata: {name: xpu-claim}
spec: {spec: {devices: {requests: [{name: intel, exactly: {count: 4, deviceClassName: gpu.intel.com}}]}}}
"""


@pytest.mark.asyncio
async def test_wide_ep_placement_recheck_blocks_pods_that_no_longer_fit(monkeypatch):
    from llm_d_lens.cluster import service
    from llm_d_lens.deploy import application, prepared_plans

    free = {"a": {"intel-xpu": 4}, "b": {"intel-xpu": 3}}
    monkeypatch.setattr(application.cluster_registry, "get_cluster", lambda _id: object())
    monkeypatch.setattr(prepared_plans, "inventory", lambda *_args: _resolved([]))
    monkeypatch.setattr(
        service,
        "node_accelerator_inventory",
        lambda *_args, **_kwargs: {name: {"capacity": {}, "free": counts} for name, counts in free.items()},
    )
    configuration = SimpleNamespace(
        content={"accelerator": "xpu", "officialGuide": {"renderedManifest": _WIDE_EP_MANIFEST}}
    )

    with pytest.raises(ValueError, match="Wide-EP needs 2 pods of 4 accelerators each.*a: 4, b: 3"):
        await application.ensure_wide_ep_placement("cluster", [configuration])

    free["b"] = {"intel-xpu": 4}
    await application.ensure_wide_ep_placement("cluster", [configuration])

    # Unreadable allocations skip the recheck instead of blocking the deploy.
    free["b"] = {"intel-xpu": None}
    await application.ensure_wide_ep_placement("cluster", [configuration])


async def _resolved(value):
    return value
