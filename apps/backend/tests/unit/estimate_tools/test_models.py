"""Public estimate contracts reject ambiguity before tool dispatch."""

import hashlib
import json

import pytest
from pydantic import ValidationError

from llm_d_lens.estimate_tools.models import (
    BatchResult,
    EffectiveConfiguration,
    EstimateRequest,
    Evaluation,
    Metric,
    Problem,
    RecommendationRequest,
    Workload,
)


def payload(**changes):
    return {
        "model": {"name": "example/model"},
        "hardware": {"profile_id": "nvidia", "model": "H100", "nodes": 1, "devices_per_node": 8},
        **changes,
    }


@pytest.mark.parametrize("tools", [[], ["blis", "blis"], ["unknown"], None, "blis"])
def test_invalid_tool_selection(tools):
    with pytest.raises(ValidationError):
        EstimateRequest.model_validate(payload(tools=tools))


@pytest.mark.parametrize(
    "workload",
    [
        {"concurrency": 1.5},
        {"concurrency": True},
        {"concurrency": 0},
        {"concurrency": 2, "request_rate": 1},
        {"request_rate": float("inf")},
        {"request_rate": float("nan")},
        {"request_rate": True},
        {"unknown": 1},
        {"distribution": "constant"},
        {"distribution": "trace", "trace_artifact": "trace-id", "request_rate": 1},
    ],
)
def test_invalid_load_or_unknown_fields(workload):
    with pytest.raises(ValidationError):
        EstimateRequest.model_validate(payload(workload=workload))


def test_defaults_and_native_load_modes():
    request = EstimateRequest.model_validate(payload())
    assert request.tools == ["aisimulate"]
    assert request.workload.input_tokens == 4000
    assert request.workload.output_tokens == 1000
    assert request.workload.distribution == "native_mean"
    assert Workload(concurrency=3).concurrency == 3
    assert Workload(request_rate=2).request_rate == 2


@pytest.mark.parametrize("changes", [{"binary": "/bin/sh"}, {"yaml_text": "experiments: {}"}, {"flags": ["--tp", "2"]}])
def test_request_cannot_supply_process_or_legacy_yaml_inputs(changes):
    with pytest.raises(ValidationError):
        EstimateRequest.model_validate(payload(**changes))


def test_placement_and_budget_validation():
    with pytest.raises(ValidationError, match="physical"):
        EstimateRequest.model_validate(payload(configuration={"roles": [{"role": "colocated", "tp": 16}]}))
    with pytest.raises(ValidationError, match="budget"):
        EstimateRequest.model_validate(
            payload(configuration={"roles": [{"role": "colocated", "tp": 2}]}, constraints={"max_devices": 1})
        )


def test_fingerprint_includes_precision_nodes_and_effective_settings():
    base = EffectiveConfiguration.from_request(EstimateRequest.model_validate(payload()))
    for changed in [
        payload(model={"name": "example/model", "precision": "fp8"}),
        payload(hardware={"profile_id": "nvidia", "model": "H100", "nodes": 2, "devices_per_node": 4}),
        payload(configuration={"engine_settings": {"batch_size": 16}}),
        payload(configuration={"router_settings": {"mode": "prefix"}}),
        payload(configuration={"pod_placement": "same-node"}),
        payload(configuration={"pod_placement": "spread"}),
    ]:
        assert (
            EffectiveConfiguration.from_request(EstimateRequest.model_validate(changed)).fingerprint != base.fingerprint
        )
    assert base.fingerprint == EffectiveConfiguration.model_validate(base.model_dump()).fingerprint


def test_nested_nonfinite_settings_are_rejected():
    with pytest.raises(ValidationError, match="finite"):
        EstimateRequest.model_validate(payload(configuration={"engine_settings": {"nested": [float("inf")]}}))


def test_offload_identity_preserves_legacy_fingerprint_when_disabled():
    base = EffectiveConfiguration.from_request(EstimateRequest.model_validate(payload()))
    legacy = base.model_dump(mode="json")
    legacy["configuration"].pop("offload")
    legacy["configuration"].pop("pod_placement")
    assert (
        base.fingerprint
        == hashlib.sha256(
            json.dumps(legacy, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
    )
    enabled = EstimateRequest.model_validate(payload(configuration={"offload": {"tiers": [{"bytes": 1073741824}]}}))
    identity = EffectiveConfiguration.from_request(enabled)
    assert identity.fingerprint != base.fingerprint
    assert identity.configuration.offload.tiers[0].tier == "cpu_dram"
    before = identity.fingerprint
    identity.configuration.offload.tiers[0].bytes *= 2
    assert identity.fingerprint != before


@pytest.mark.parametrize(
    "offload",
    [
        {"tiers": []},
        {"tiers": [{"bytes": True}]},
        {"tiers": [{"bytes": 0}]},
        {"tiers": [{"bytes": 2**63}]},
        {"tiers": [{"tier": "nvme_gen4", "bytes": 1024}]},
        {"tiers": [{"bytes": 1024}], "connector": "LMCacheConnectorV1"},
        {"tiers": [{"bytes": 1024}], "connector_options": {"lazy_offload": True}},
        {"tiers": [{"bytes": 1024}], "eviction_policy": "arc"},
    ],
)
def test_unimplemented_or_invalid_offload_is_rejected(offload):
    with pytest.raises(ValidationError):
        EstimateRequest.model_validate(payload(configuration={"offload": offload}))


def test_metrics_preserve_definitions_and_reject_nonfinite():
    definition = {
        "name": "ttft",
        "unit": "ms",
        "statistic": "native",
        "formula": "native_ttft",
        "population": "prediction",
        "window": "unknown",
    }
    assert Metric(value=1, **definition).statistic == "native"
    with pytest.raises(ValidationError):
        Metric(value=float("inf"), **definition)


def test_execution_success_is_not_constraint_success():
    fingerprint = EffectiveConfiguration.from_request(EstimateRequest.model_validate(payload())).fingerprint
    evaluation = Evaluation(
        tool="blis",
        strategy="exact",
        configuration_fingerprint=fingerprint,
        status="succeeded",
        constraint_assessment="not_satisfied",
    )
    assert (
        BatchResult(outcome="succeeded", evaluations=[evaluation]).evaluations[0].constraint_assessment
        == "not_satisfied"
    )
    failed = evaluation.model_copy(
        update={
            "status": "failed",
            "constraint_assessment": "unknown",
            "error": Problem(code="failed", message="failed"),
        }
    )
    with pytest.raises(ValidationError, match="outcome"):
        BatchResult(outcome="succeeded", evaluations=[failed])


def _recommendation_payload(**overrides):
    data = {
        "model": {"name": "Qwen/Qwen3-32B"},
        "hardware": {"profile_id": "h100", "model": "H100", "nodes": 1, "devices_per_node": 8},
        "configuration": {"mode": "agg", "engine": "vllm", "roles": [{"role": "colocated", "tp": 1, "replicas": 1}]},
        "workload": {"distribution": "constant", "input_tokens": 128, "output_tokens": 64, "request_rate": 2.0},
        "objective": {
            "metric": {
                "name": "e2e_ms",
                "unit": "ms",
                "statistic": "mean",
                "formula": "native",
                "population": "completed_requests",
                "window": "simulated",
            },
            "direction": "minimize",
            "tie_breaks": ["device_count"],
        },
        "budget": {"max_evaluations": 9, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 2},
        "space": {"mode": "find_configuration", "tensor_parallel": [1, 2], "replicas": [1, 2]},
    }
    data.update(overrides)
    return data


def test_cross_evaluation_budget_allocation_and_zero_budget_serialization():
    from llm_d_lens.estimate_tools.models import Candidate, RecommendationRequest, RecommendationResult, SearchOutcome

    odd = RecommendationRequest.model_validate(_recommendation_payload())
    assert odd.evaluation_limit("aisimulate") == 3
    assert odd.evaluation_limit("blis") == 4

    capped = RecommendationRequest.model_validate(
        _recommendation_payload(
            budget={"max_evaluations": 600, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 3}
        )
    )
    assert capped.evaluation_limit("aisimulate") == 298
    assert capped.evaluation_limit("blis") == 299

    max_capped = RecommendationRequest.model_validate(
        _recommendation_payload(
            budget={"max_evaluations": 3000, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 3}
        )
    )
    assert max_capped.evaluation_limit("aisimulate") == 1022
    assert max_capped.evaluation_limit("blis") == 1023

    with pytest.raises(ValidationError, match="remaining search attempts"):
        RecommendationRequest.model_validate(
            _recommendation_payload(
                budget={"max_evaluations": 3, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 2}
            )
        )

    zero = RecommendationRequest.model_validate(
        _recommendation_payload(
            budget={"max_evaluations": 9, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 0}
        )
    )
    assert zero.evaluation_limit("aisimulate") == 4
    assert zero.evaluation_limit("blis") == 5

    cfg = EffectiveConfiguration.from_request(EstimateRequest.model_validate(payload()))
    ev = Evaluation(tool="blis", strategy="exact", configuration_fingerprint=cfg.fingerprint, status="succeeded")
    cand = Candidate(effective_configuration=cfg, generated_by=["blis"], evaluations=[ev])
    res = RecommendationResult(
        outcome="succeeded",
        searches=[SearchOutcome(tool="blis", status="succeeded", search_complete=True)],
        candidates=[cand],
        search_complete=True,
    )
    dumped = res.model_dump()
    assert "cross_evaluation" not in dumped
    assert "preferred" not in dumped
    assert "comparison" not in dumped["candidates"][0]
    assert "slo_annotations" not in dumped["candidates"][0]
    assert "effective_inputs" not in dumped["candidates"][0]["evaluations"][0]


@pytest.mark.parametrize(
    "patch",
    [
        {"space": {"mode": "find_capacity", "request_rates": [1.0, 2.0]}},
        {
            "configuration": {
                "mode": "disagg",
                "engine": "vllm",
                "roles": [{"role": "prefill", "tp": 1, "replicas": 1}, {"role": "decode", "tp": 1, "replicas": 1}],
            }
        },
        {"space": {"mode": "find_configuration", "role_grids": {"colocated": {"tp": [1, 2], "replicas": [1]}}}},
        {
            "space": {
                "mode": "find_configuration",
                "tensor_parallel": [1, 2],
                "replicas": [1],
                "engine_settings": {"max_num_seqs": [16, 32]},
            }
        },
        {"configuration": {"mode": "agg", "engine": "vllm", "roles": [{"role": "colocated", "tp": 1, "pp": 2}]}},
        {
            "workload": {
                "distribution": "native_random",
                "input_tokens": 128,
                "output_tokens": 64,
                "request_rate": 2.0,
                "random_range_ratio": 0.5,
            }
        },
    ],
)
def test_cross_evaluation_allows_all_shapes(patch):
    req = RecommendationRequest.model_validate(_recommendation_payload(**patch))
    assert req.budget.cross_evaluations == 2


def test_recommendation_space_allows_offloads_and_prefix_routing_with_cross_evaluations():
    req = RecommendationRequest.model_validate(
        _recommendation_payload(
            space={
                "mode": "find_configuration",
                "tensor_parallel": [1, 2],
                "replicas": [1, 2],
                "offloads": [None, {"tiers": [{"tier": "cpu_dram", "bytes": 4294967296}]}],
                "prefix_routing": [False, True],
            }
        )
    )
    assert len(req.space.offloads) == 2
    assert req.space.prefix_routing == [False, True]
    assert req.budget.cross_evaluations == 2

    with pytest.raises(ValidationError, match="duplicate"):
        RecommendationRequest.model_validate(
            _recommendation_payload(
                space={
                    "mode": "find_configuration",
                    "tensor_parallel": [1, 2],
                    "replicas": [1, 2],
                    "prefix_routing": [True, True],
                }
            )
        )
