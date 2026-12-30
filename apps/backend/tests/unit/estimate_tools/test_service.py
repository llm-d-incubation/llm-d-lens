"""Selection must be validated before any native tool is called."""

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from llm_d_lens.estimate_tools import service
from llm_d_lens.estimate_tools.aic import adapter
from llm_d_lens.estimate_tools.models import (
    Candidate,
    EffectiveConfiguration,
    EstimateRequest,
    Evaluation,
    Problem,
    RecommendationRequest,
    ToolRecommendations,
)


def payload(**changes):
    return {
        "model": {"name": "example/model"},
        "hardware": {"profile_id": "nvidia", "model": "H100", "nodes": 1, "devices_per_node": 8},
        **changes,
    }


def recommendation_payload():
    return payload(
        workload={"distribution": "constant", "request_rate": 2},
        budget={"max_evaluations": 5, "parallelism": 2, "wall_duration_s": 5},
        space={"mode": "find_configuration", "tensor_parallel": [1, 2, 4], "replicas": [1]},
        objective={
            "metric": {
                "name": "ttft_mean_ms",
                "unit": "ms",
                "statistic": "mean",
                "formula": "ttft",
                "population": "completed_requests",
                "window": "simulated",
            },
            "direction": "minimize",
            "tie_breaks": ["device_count"],
        },
    )


def tool_candidates(request, tool, tps):
    candidates = []
    for tp in tps:
        effective = EffectiveConfiguration.from_request(request).model_copy(deep=True)
        effective.configuration.roles[0].tp = tp
        evidence = Evaluation(
            tool=tool, status="succeeded", strategy=tool, configuration_fingerprint=effective.fingerprint
        )
        candidates.append(Candidate(effective_configuration=effective, generated_by=[tool], evaluations=[evidence]))
    return ToolRecommendations(tool=tool, status="succeeded", search_complete=True, candidates=candidates)


@pytest.mark.asyncio
async def test_recommend_runs_concurrently_and_returns_attributed_union(monkeypatch):
    estimator = service.EstimateService()
    aisimulate_started, blis_started = asyncio.Event(), asyncio.Event()

    async def aisimulate(request, operation):
        assert operation == "recommend"
        assert request.evaluation_limit("aisimulate") == 2
        aisimulate_started.set()
        await blis_started.wait()
        return tool_candidates(request, "aisimulate", [1, 2])

    async def blis(request, deadline):
        assert request.evaluation_limit("blis") == 3
        blis_started.set()
        await aisimulate_started.wait()
        return tool_candidates(request, "blis", [2, 4])

    monkeypatch.setattr(estimator, "_aisimulate", aisimulate)
    monkeypatch.setattr(estimator, "_recommend_blis", blis)
    result = await estimator.recommend(recommendation_payload())
    assert result.search_complete and result.outcome == "succeeded"
    assert [candidate.effective_configuration.configuration.roles[0].tp for candidate in result.candidates] == [1, 2, 4]
    assert [candidate.generated_by for candidate in result.candidates] == [
        ["aisimulate"],
        ["aisimulate", "blis"],
        ["blis"],
    ]
    assert [evaluation.tool for evaluation in result.candidates[1].evaluations] == ["aisimulate", "blis"]


@pytest.mark.asyncio
async def test_aisimulate_recommendation_keeps_native_identity_and_integer_counts(monkeypatch):
    request = RecommendationRequest.model_validate(recommendation_payload())
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")
    native = adapter.service.AICSearchResponse(
        configs=[
            {
                "tp": 2,
                "replicas": 1,
                "num_total_gpus": 2,
                "engine_configuration": {"backend_version": "0.24.0", "agg_block_size": 64},
                "ttft_ms": 10.0,
                "tpot_ms": 2.0,
                "throughput_tokens_per_sec": 30.0,
                "replay_metrics": {"num_requests": 32.0, "completed_requests": 32.0, "duration_ms": 1000.0},
            }
        ]
    )
    monkeypatch.setattr(adapter.service, "search_sync", lambda *_args, **_kwargs: native)
    result = await adapter.recommend(request)
    (candidate,) = result.candidates
    assert candidate.generated_by == ["aisimulate"]
    configuration = candidate.effective_configuration.configuration
    assert configuration.engine_version == "0.24.0"
    assert configuration.engine_settings == {"block_size": 64}
    assert candidate.evaluations[0].request_accounting == {"submitted": 32, "completed": 32}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["cp_size", "dcp_size", "unknown_setting"])
async def test_aisimulate_recommendation_rejects_unmappable_engine_settings(monkeypatch, name):
    data = recommendation_payload()
    data["configuration"] = {"engine_settings": {"max_num_seqs": 16, name: 2}}
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")
    monkeypatch.setattr(adapter.service, "search_sync", lambda *args, **kwargs: pytest.fail("Unexpected native search"))

    result = await adapter.recommend(request)

    assert result.status == "unsupported"
    assert result.reason.code == "settings_not_representable"
    assert name in result.reason.message
    assert not result.candidates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config_patch",
    [
        {"router_settings": {"policy": "kv_cache_aware"}},
        {"engine": "sglang", "engine_version": "0.4.0"},
    ],
)
async def test_aisimulate_recommendation_rejects_unverified_router_or_non_vllm_version(monkeypatch, config_patch):
    data = recommendation_payload()
    data["configuration"] = config_patch
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")
    monkeypatch.setattr(adapter.service, "search_sync", lambda *args, **kwargs: pytest.fail("Unexpected native search"))

    result = await adapter.recommend(request)

    assert result.status == "unsupported"
    assert result.reason.code == "settings_not_representable"
    assert not result.candidates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "engine_settings", "message"),
    [
        ("agg", {"host_offload": None, "block_size": 64}, "Invalid AISimulate host_offload configuration"),
        ("disagg", {"decode": {"host_offload": None}}, "Invalid AISimulate host_offload configuration"),
        (
            "disagg",
            {"decode": {"host_offload": {"num_host_blocks": 1024}}, "prefill": {"kv_cache_bytes_per_token": 4096}},
            "host_offload requires vLLM and kv_cache_bytes_per_token for the same role",
        ),
    ],
)
async def test_aisimulate_recommendation_rejects_invalid_host_offload(monkeypatch, mode, engine_settings, message):
    data = recommendation_payload()
    data["configuration"] = {"mode": mode, "engine_settings": engine_settings}
    if mode == "disagg":
        data["configuration"]["roles"] = [{"role": "prefill", "tp": 1}, {"role": "decode", "tp": 1}]
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")
    monkeypatch.setattr(adapter.service, "search_sync", lambda *args, **kwargs: pytest.fail("Unexpected native search"))

    result = await adapter.recommend(request)

    assert result.status == "unsupported"
    assert result.reason.code == "settings_not_representable"
    assert result.reason.message == message
    assert not result.candidates


def test_aisimulate_recommendation_parses_inherited_and_overridden_host_offload_once(monkeypatch):
    data = recommendation_payload()
    data["configuration"] = {
        "mode": "disagg",
        "roles": [{"role": "prefill", "tp": 1}, {"role": "decode", "tp": 1}],
        "engine_settings": {
            "kv_cache_bytes_per_token": 4096,
            "host_offload": {"num_host_blocks": 1024},
            "decode": {"host_offload": {"num_host_blocks": 2048}},
        },
    }
    original_parse = adapter.service.parse_host_offload
    parsed_blocks = []

    def parse(value):
        config = original_parse(value)
        parsed_blocks.append(config.num_host_blocks)
        return config

    monkeypatch.setattr(adapter.service, "parse_host_offload", parse)
    options, _ = adapter.recommendation_settings(RecommendationRequest.model_validate(data))

    assert sorted(parsed_blocks) == [1024, 2048]
    assert options["prefill_native_host_offload"]["num_host_blocks"] == 1024
    assert options["decode_native_host_offload"]["num_host_blocks"] == 2048


def test_search_sync_ignores_none_request_count_override(monkeypatch):
    from aisim.sweeper import Sweeper

    request = adapter.legacy_request(RecommendationRequest.model_validate(recommendation_payload()))
    monkeypatch.setattr(Sweeper, "run", lambda _sweeper, config, **_options: SimpleNamespace(candidates=[]))

    response = adapter.service.search_sync(
        request,
        topology_grid=([1], [1]),
        workload_options={"request_count": None},
    )

    assert response.configs == []


@pytest.mark.asyncio
async def test_aisimulate_recommendation_maps_pd_topology_and_fixed_settings(monkeypatch):
    data = recommendation_payload()
    data.update(
        model={"name": "example/model", "precision": "bf16", "quantization": "fp8"},
        configuration={
            "mode": "disagg",
            "engine_version": "0.24.0",
            "roles": [{"role": "prefill", "tp": 2}, {"role": "decode", "tp": 2}],
            "engine_settings": {
                "max_num_seqs": 16,
                "moe_dtype": "fp8",
                "decode": {
                    "max_num_seqs": 32,
                    "host_offload": {"num_host_blocks": 1024},
                    "kv_cache_bytes_per_token": 4096,
                },
            },
        },
        space={
            "mode": "find_configuration",
            "role_grids": {"prefill": {"pp": [1, 2], "expert_parallel": [True]}, "decode": {"dp": [2]}},
        },
    )
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")

    def search(native, *, search_space, load_domain, e2e_target_ms, workload_options):
        assert native.tpot_target_ms == 30
        assert load_domain is e2e_target_ms is None
        assert workload_options == {"cached_prefix_tokens": 0, "random_range_ratio": 1.0}
        assert search_space["backend_version"] == "0.24.0"
        assert search_space["gemm_quant_mode"] == search_space["moe_quant_mode"] == "fp8"
        assert search_space["prefill_max_num_seqs"] == [16]
        assert search_space["decode_max_num_seqs"] == [32]
        assert search_space["decode_kv_bytes_per_token"] == 4096
        offload = search_space["decode_native_host_offload"]
        assert offload["num_host_blocks"] == 1024
        domains = search_space["parallel_custom_configs_by_mode"]["disagg"]
        assert [shape["pp"] for shape in domains["prefill"]] == [1, 2]
        assert domains["prefill"][1]["moe_ep"] == 2
        assert domains["decode"][0]["attention_dp"] == 2
        return adapter.service.AICSearchResponse(
            configs=[
                {
                    "prefill_tp": 2,
                    "prefill_replicas": 1,
                    "prefill_pp": 2,
                    "prefill_moe_ep": 2,
                    "decode_tp": 2,
                    "decode_replicas": 1,
                    "decode_attention_dp": 2,
                    "num_total_gpus": 8,
                    "engine_configuration": {
                        "backend_version": "0.24.0",
                        "prefill_max_num_seqs": 16,
                        "decode_max_num_seqs": 32,
                        "decode_kv_bytes_per_token": 4096,
                        "decode_native_host_offload": offload,
                    },
                    "ttft_ms": 10.0,
                    "tpot_ms": 2.0,
                    "throughput_tokens_per_sec": 30.0,
                    "replay_metrics": {"num_requests": 32, "completed_requests": 32, "duration_ms": 1000.0},
                }
            ]
        )

    monkeypatch.setattr(adapter.service, "search_sync", search)
    (candidate,) = (await adapter.recommend(request)).candidates
    configuration = candidate.effective_configuration.configuration
    decode, prefill = configuration.roles
    assert (configuration.mode, decode.dp, prefill.pp, prefill.expert_parallel) == ("disagg", 2, 2, True)
    assert configuration.engine_settings == {
        "gemm_dtype": "fp8",
        "moe_dtype": "fp8",
        "prefill": {"max_num_seqs": 16},
        "decode": {
            "max_num_seqs": 32,
            "kv_cache_bytes_per_token": 4096,
            "host_offload": {"num_host_blocks": 1024, "d2h_bandwidth_gbps": 32.0, "h2d_bandwidth_gbps": 32.0},
        },
    }
    assert (await service.EstimateService()._recommend_blis(request, 0)).status == "unavailable"


@pytest.mark.asyncio
async def test_blis_recommendation_projects_shared_search_space(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    profile = blis.baseline_profile(binary=tmp_path / "blis", inputs=tmp_path / "inputs")
    monkeypatch.setattr(blis, "resolve", lambda _request, _profiles: profile)
    monkeypatch.setattr(blis, "availability", lambda _profile: SimpleNamespace(available=True))
    monkeypatch.setattr(service, "storage_path", lambda *_parts: tmp_path)
    request = RecommendationRequest.model_validate(recommendation_payload())

    async def search(sweep, _profile, _scratch, _cancelled, **_kwargs):
        assert sweep.space.model_dump() == {
            "mode": "find_configuration",
            "tensor_parallel": [1, 2, 4],
            "replicas": [1],
            "request_rates": [],
            "concurrencies": [],
        }
        candidate = tool_candidates(request, "blis", [1]).candidates[0]
        return SimpleNamespace(
            candidates=[candidate],
            ranked_fingerprints=[candidate.effective_configuration.fingerprint],
            search_complete=True,
            termination_reason=None,
        )

    monkeypatch.setattr(blis, "_search_topologies", search)
    result = await service.EstimateService(blis_profiles=(profile,))._recommend_blis(
        request, asyncio.get_running_loop().time() + 5
    )
    assert result.status == "succeeded"
    assert len(result.candidates) == 1


@pytest.mark.asyncio
async def test_blis_recommendation_uses_joint_sweep_when_offload_or_prefix_routing_set(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    profile = blis.baseline_profile(binary=tmp_path / "blis", inputs=tmp_path / "inputs")
    monkeypatch.setattr(blis, "resolve", lambda _request, _profiles: profile)
    monkeypatch.setattr(blis, "availability", lambda _profile: SimpleNamespace(available=True))
    monkeypatch.setattr(service, "storage_path", lambda *_parts: tmp_path)
    data = recommendation_payload()
    data["space"] = {
        "mode": "find_configuration",
        "tensor_parallel": [2],
        "replicas": [1],
        "offloads": [None, {"tiers": [{"tier": "cpu_dram", "bytes": 1024 * 1024 * 1024}]}],
        "prefix_routing": [False, True],
    }
    request = RecommendationRequest.model_validate(data)
    captured = {}

    async def search_joint(joint_request, *_args, **_kwargs):
        captured["request"] = joint_request
        candidate = tool_candidates(request, "blis", [2]).candidates[0]
        evaluation = candidate.evaluations[0]
        point = blis._SweepPoint(
            effective_configuration=candidate.effective_configuration,
            workload=joint_request.workload,
            run=joint_request.run,
            evaluation=evaluation,
        )
        recommendation = blis._JointRecommendation(
            effective_configuration=candidate.effective_configuration,
            point_fingerprint=point.fingerprint,
            workload=joint_request.workload,
            measured_throughput=10.0,
            throughput_per_device=5.0,
            device_count=2,
            metrics=evaluation.metrics,
        )
        return blis._JointSweepResult(
            points=[point],
            search_complete=True,
            recommendations=[recommendation],
            mode=joint_request.mode,
        )

    monkeypatch.setattr(blis, "_search_joint", search_joint)
    result = await service.EstimateService(blis_profiles=(profile,))._recommend_blis(
        request, asyncio.get_running_loop().time() + 5
    )
    assert result.status == "succeeded"
    assert len(result.candidates) == 1
    assert captured["request"].budget.cross_evaluations == 0
    assert captured["request"].space.engine_settings == [
        {"enable_prefix_caching": False},
        {"enable_prefix_caching": True},
    ]
    assert len(captured["request"].space.offloads) == 2


@pytest.mark.asyncio
async def test_blis_recommendation_dispatches_disagg_with_offload_and_prefix_routing(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    profile = blis.baseline_profile(binary=tmp_path / "blis", inputs=tmp_path / "inputs")
    monkeypatch.setattr(blis, "resolve", lambda _request, _profiles: profile)
    monkeypatch.setattr(blis, "availability", lambda _profile: SimpleNamespace(available=True))
    monkeypatch.setattr(service, "storage_path", lambda *_parts: tmp_path)
    data = recommendation_payload()
    data["configuration"] = {
        "mode": "disagg",
        "engine": "vllm",
        "roles": [{"role": "prefill", "tp": 1, "replicas": 1}, {"role": "decode", "tp": 1, "replicas": 1}],
    }
    data["budget"] = {"max_evaluations": 16, "parallelism": 4, "wall_duration_s": 60.0, "cross_evaluations": 0}
    data["space"] = {
        "mode": "find_configuration",
        "role_grids": {"prefill": {"tp": [1, 2], "replicas": [1]}, "decode": {"tp": [1], "replicas": [1]}},
        "offloads": [None, {"tiers": [{"tier": "cpu_dram", "bytes": 1024 * 1024 * 1024}]}],
        "prefix_routing": [False, True],
    }
    request = RecommendationRequest.model_validate(data)
    disagg_calls = []

    async def search_disagg(disagg_request, *_args, **_kwargs):
        disagg_calls.append(disagg_request)
        candidate = tool_candidates(request, "blis", [1]).candidates[0]
        return blis._TopologySearchResult(
            candidates=[candidate],
            ranked_fingerprints=[candidate.effective_configuration.fingerprint],
            search_complete=True,
        )

    monkeypatch.setattr(blis, "_search_disaggregated", search_disagg)
    result = await service.EstimateService(blis_profiles=(profile,))._recommend_blis(
        request, asyncio.get_running_loop().time() + 5
    )
    assert result.status == "succeeded"
    assert len(disagg_calls) == 4
    assert disagg_calls[0].space.prefill_tensor_parallel == [1, 2]


@pytest.mark.asyncio
async def test_blis_recommendation_disagg_returns_underlying_unsupported_problem(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    profile = blis.baseline_profile(binary=tmp_path / "blis", inputs=tmp_path / "inputs")
    monkeypatch.setattr(blis, "resolve", lambda _request, _profiles: profile)
    monkeypatch.setattr(blis, "availability", lambda _profile: SimpleNamespace(available=True))
    monkeypatch.setattr(service, "storage_path", lambda *_parts: tmp_path)
    data = recommendation_payload()
    data["configuration"] = {
        "mode": "disagg",
        "engine": "vllm",
        "roles": [{"role": "prefill", "tp": 1, "replicas": 1}, {"role": "decode", "tp": 1, "replicas": 1}],
    }
    data["budget"] = {"max_evaluations": 16, "parallelism": 4, "wall_duration_s": 60.0, "cross_evaluations": 0}
    data["space"] = {"mode": "find_configuration", "tensor_parallel": [1], "replicas": [1]}
    request = RecommendationRequest.model_validate(data)

    async def search_disagg(*_args, **_kwargs):
        return Problem(code="mode_not_supported", message="P/D search is not enabled by this managed profile")

    monkeypatch.setattr(blis, "_search_disaggregated", search_disagg)
    result = await service.EstimateService(blis_profiles=(profile,))._recommend_blis(
        request, asyncio.get_running_loop().time() + 5
    )
    assert result.status == "unsupported"
    assert result.reason is not None
    assert result.reason.code == "mode_not_supported"


@pytest.mark.asyncio
async def test_blis_recommendation_dispatches_find_capacity(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    profile = blis.baseline_profile(binary=tmp_path / "blis", inputs=tmp_path / "inputs")
    monkeypatch.setattr(blis, "resolve", lambda _request, _profiles: profile)
    monkeypatch.setattr(blis, "availability", lambda _profile: SimpleNamespace(available=True))
    monkeypatch.setattr(service, "storage_path", lambda *_parts: tmp_path)
    data = recommendation_payload()
    data["budget"] = {"max_evaluations": 16, "parallelism": 4, "wall_duration_s": 60.0, "cross_evaluations": 0}
    data["space"] = {"mode": "find_capacity", "concurrencies": [4, 8]}
    request = RecommendationRequest.model_validate(data)

    async def sweep_capacity(sweep_request, *_args):
        candidate = tool_candidates(request, "blis", [1]).candidates[0]
        point = blis._SweepPoint(
            effective_configuration=candidate.effective_configuration,
            workload=sweep_request.workload,
            run=sweep_request.run,
            evaluation=candidate.evaluations[0],
        )
        return blis._CapacitySweepResult(
            points=[point],
            search_complete=True,
            load_kind="concurrency",
            feasible_loads=[4],
            highest_feasible_load=4,
        )

    monkeypatch.setattr(blis, "_sweep_capacity", sweep_capacity)
    result = await service.EstimateService(blis_profiles=(profile,))._recommend_blis(
        request, asyncio.get_running_loop().time() + 5
    )
    assert result.status == "succeeded"
    assert len(result.candidates) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("num_requests", "expected_count"), [(10, 128), (200, 200)])
async def test_capacity_recommendation_passes_synthetic_replay_controls(monkeypatch, num_requests, expected_count):
    from aisim.sweeper import Sweeper

    data = recommendation_payload()
    data.update(
        workload={
            "distribution": "native_random",
            "input_tokens": 200,
            "output_tokens": 80,
            "prefix_tokens": 40,
            "input_includes_prefix": False,
            "random_range_ratio": 0.5,
        },
        space={"mode": "find_capacity", "concurrencies": [4, 64]},
        run={"num_requests": num_requests, "seed": 0, "horizon_s": 2.5},
    )
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")

    def sweep(_sweeper, config, **_options):
        workload = config.workload
        assert workload.isl == 240
        assert workload.osl == 80
        assert workload.cached_prefix_tokens == 40
        assert workload.random_range_ratio == 0.5
        assert workload.load_choices == [4, 64]
        assert workload.request_count == expected_count
        assert workload.random_seed == workload.arrival_seed == 0
        assert workload.max_sim_time_ms == 2500
        return SimpleNamespace(candidates=[])

    monkeypatch.setattr(Sweeper, "run", sweep)
    assert (await adapter.recommend(request)).status == "succeeded"
    blis = await service.EstimateService()._recommend_blis(request, 0)
    assert blis.status == "unsupported"
    assert blis.reason.code == "workload_not_representable"


def test_capacity_request_does_not_require_a_separate_workload_target():
    data = recommendation_payload()
    data.update(
        workload={"distribution": "constant"},
        space={"mode": "find_capacity", "concurrencies": [4, 8]},
        aisimulate_e2e_target_ms=500,
    )
    request = RecommendationRequest.model_validate(data)
    worker_payload = request.model_dump_json(exclude_unset=True)
    assert RecommendationRequest.model_validate_json(worker_payload).workload.concurrency == 4
    with pytest.raises(ValidationError, match="cannot be combined"):
        RecommendationRequest.model_validate({**data, "aisimulate_tpot_target_ms": 30})


@pytest.mark.parametrize(
    ("goal", "mode", "message"),
    [
        (
            {"aisimulate_target": "pareto", "aisimulate_pareto_objectives": ["ttft"]},
            "find_configuration",
            "at least two",
        ),
        ({"aisimulate_pareto_objectives": ["ttft", "throughput"]}, "find_configuration", "require target='pareto'"),
        (
            {"aisimulate_target": "pareto", "aisimulate_pareto_objectives": ["ttft", "min_gpus"]},
            "find_configuration",
            "not a Pareto objective",
        ),
        ({"aisimulate_target": "min_gpus"}, "find_capacity", "requires a fixed load"),
        ({"aisimulate_target": "min_gpus", "aisimulate_min_goodput_rps": 2}, "find_capacity", "requires a fixed load"),
        ({"aisimulate_min_goodput_rps": 2}, "find_capacity", "requires a fixed load"),
    ],
)
def test_invalid_aisimulate_recommendation_goals(goal, mode, message):
    data = recommendation_payload()
    if mode == "find_capacity":
        data["space"] = {"mode": mode, "concurrencies": [4, 64]}
    with pytest.raises(ValidationError, match=message):
        RecommendationRequest.model_validate({**data, **goal})


@pytest.mark.asyncio
async def test_non_vllm_speculation_is_unsupported(monkeypatch):
    data = recommendation_payload()
    data["configuration"] = {
        "engine": "sglang",
        "engine_settings": {
            "speculation": {"kind": "ngram", "num_speculative_tokens": 1, "acceptance_rates": [0.8]},
        },
    }
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")

    def unexpected_search(*_args, **_kwargs):
        pytest.fail("Unsupported engine settings must not reach native search")

    monkeypatch.setattr(adapter.service, "search_sync", unexpected_search)
    result = await adapter.recommend(request)
    assert result.status == "unsupported"
    assert result.reason.code == "settings_not_representable"


@pytest.mark.asyncio
async def test_recommend_timeout_preserves_other_result_and_cleans_up(monkeypatch):
    estimator = service.EstimateService(wall_timeout_s=0.05)
    cleaned = asyncio.Event()

    async def aisimulate(request, operation):
        try:
            await asyncio.Future()
        finally:
            cleaned.set()

    async def blis(request, deadline):
        return tool_candidates(request, "blis", [2])

    monkeypatch.setattr(estimator, "_aisimulate", aisimulate)
    monkeypatch.setattr(estimator, "_recommend_blis", blis)
    result = await estimator.recommend(RecommendationRequest.model_validate(recommendation_payload()))
    assert result.outcome == "partial" and not result.search_complete
    assert [search.status for search in result.searches] == ["timed_out", "succeeded"]
    assert result.candidates[0].generated_by == ["blis"]
    assert cleaned.is_set() and estimator._active == 0


@pytest.fixture(autouse=True)
def direct_adapter(monkeypatch):
    async def dispatch(request, operation):
        return await getattr(adapter, operation)(request)

    monkeypatch.setattr(service.EstimateService, "_aisimulate", staticmethod(dispatch))
    monkeypatch.setattr(service, "_default", service.EstimateService())


@pytest.mark.asyncio
async def test_default_invokes_only_aisimulate_once(monkeypatch):
    request = EstimateRequest.model_validate(payload())
    result = Evaluation(
        tool="aisimulate",
        strategy="native_exact",
        status="succeeded",
        configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
    )
    native = AsyncMock(return_value=result)
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(payload())
    native.assert_awaited_once_with(request)
    assert batch.outcome == "succeeded"
    assert [evaluation.tool for evaluation in batch.evaluations] == ["aisimulate"]


@pytest.mark.asyncio
async def test_blis_only_never_invokes_aisimulate(monkeypatch):
    native = AsyncMock()
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(payload(tools=["blis"]))
    native.assert_not_awaited()
    assert batch.outcome == "failed"
    assert batch.evaluations[0].status == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("native_status,outcome", [("succeeded", "partial"), ("failed", "failed")])
async def test_both_tools_retain_independent_outcomes(monkeypatch, native_status, outcome):
    request = EstimateRequest.model_validate(payload(tools=["blis", "aisimulate"]))
    result = Evaluation(
        tool="aisimulate",
        strategy="native_exact",
        status=native_status,
        error=Problem(code="native_estimate_failed", message="Fixture failure") if native_status == "failed" else None,
        configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
    )
    native = AsyncMock(return_value=result)
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(request)
    native.assert_awaited_once_with(request)
    assert batch.outcome == outcome
    assert [evaluation.tool for evaluation in batch.evaluations] == ["blis", "aisimulate"]
    assert batch.evaluations[0].status == "unavailable"
    assert batch.evaluations[0].error.code == "runtime_not_configured"
    assert batch.evaluations[1] == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"tools": []},
        {"tools": ["blis", "blis"]},
        {"tools": ["unknown"]},
        {"workload": {"concurrency": 2, "request_rate": 2}},
    ],
)
async def test_invalid_requests_fail_before_dispatch(monkeypatch, changes):
    native = AsyncMock()
    monkeypatch.setattr(adapter, "estimate", native)
    with pytest.raises(ValidationError):
        await service.estimate(payload(**changes))
    native.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_exception_preserves_other_outcome(monkeypatch):
    native = AsyncMock(side_effect=RuntimeError("Private upstream details"))
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(payload(tools=["aisimulate", "blis"]))
    assert batch.outcome == "failed"
    assert [evaluation.status for evaluation in batch.evaluations] == ["failed", "unavailable"]
    assert batch.evaluations[0].error.code == "tool_estimate_failed"
    assert "Private" not in batch.model_dump_json()


@pytest.mark.asyncio
async def test_deadline_preserves_completed_tool_result(monkeypatch):
    estimator = service.EstimateService(wall_timeout_s=0.02)
    request = EstimateRequest.model_validate(payload(tools=["blis", "aisimulate"]))
    successful = Evaluation(
        tool="aisimulate",
        strategy="native_exact",
        status="succeeded",
        configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
    )

    async def blocked(_request, _profile=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(estimator, "_blis", blocked)
    monkeypatch.setattr(adapter, "estimate", AsyncMock(return_value=successful))
    batch = await estimator.estimate(request)
    assert batch.outcome == "partial"
    assert batch.evaluations[0].status == "timed_out"
    assert batch.evaluations[1] == successful
    assert estimator._active == 0


@pytest.mark.asyncio
async def test_admission_and_cancellation_release_capacity(monkeypatch):
    estimator = service.EstimateService(max_active=1)
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def blocked(_request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(adapter, "estimate", blocked)
    task = asyncio.create_task(estimator.estimate(payload()))
    await asyncio.wait_for(started.wait(), 1)
    rejected = await estimator.estimate(payload())
    assert rejected.evaluations[0].error.code == "estimate_busy"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()
    assert estimator._active == 0


@pytest.mark.asyncio
async def test_locked_runtime_through_shared_service(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis.service import baseline_profile

    binary, inputs = os.environ.get("LENS_TEST_BLIS_BINARY"), os.environ.get("LENS_TEST_BLIS_INPUTS")
    if not binary or not inputs:
        pytest.skip("Set locked BLIS test inputs for integrated execution")
    profile = baseline_profile(binary=Path(binary), inputs=Path(inputs))
    monkeypatch.setenv("LENS_SCRATCH_DIR", str(tmp_path))
    native = AsyncMock(side_effect=AssertionError("BLIS-only must not call AISimulate"))
    monkeypatch.setattr(adapter, "estimate", native)
    estimator = service.EstimateService(blis_profiles=(profile,))
    batch = await estimator.estimate(profile.verified_request)
    native.assert_not_awaited()
    assert batch.outcome == "succeeded", batch
    assert batch.evaluations[0].constraint_assessment == "satisfied"
    assert batch.evaluations[0].request_accounting["completed"] == 8
    assert not list((tmp_path / "estimate-tools").iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,device,tp,replicas,load,prefix,complete_catalog",
    [
        ("Qwen/Qwen3-14B", "h100", 1, 1, {"request_rate": 2.0}, 0, False),
        ("Qwen/Qwen3-14B", "h100 sxm", 1, 1, {"request_rate": 2.0}, 0, True),
        ("meta-llama/Llama-3.1-8B-Instruct", "h200", 2, 2, {"concurrency": 2}, 0, False),
        ("Qwen/Qwen3-30B-A3B", "a100_sxm", 2, 1, {"request_rate": 1.0}, 32, False),
        ("deepseek-ai/DeepSeek-V3", "h200", 8, 1, {"request_rate": 1.0}, 0, False),
        ("qwen3-14b", "b200", 2, 1, {"request_rate": 1.0}, 0, False),
        ("qwen3-14b", "l40s", 2, 1, {"request_rate": 1.0}, 0, False),
        ("codellama-34b-instruct-hf", "h200", 2, 1, {"request_rate": 1.0}, 0, True),
        ("meta-llama/Llama-2-70b-hf", "h200", 2, 1, {"request_rate": 1.0}, 0, True),
        ("deepseek-ai/DeepSeek-R1-0528", "h200", 8, 1, {"request_rate": 1.0}, 0, True),
    ],
)
async def test_catalog_runtime_through_shared_service(
    monkeypatch, tmp_path, model, device, tp, replicas, load, prefix, complete_catalog
):
    from llm_d_lens.estimate_tools.blis.service import provisioned_profile

    inputs_variable = "LENS_TEST_BLIS_COMPLETE_INPUTS" if complete_catalog else "LENS_TEST_BLIS_INPUTS"
    binary, inputs = os.environ.get("LENS_TEST_BLIS_BINARY"), os.environ.get(inputs_variable)
    if not binary or not inputs:
        pytest.skip("Set locked BLIS test inputs for catalog execution")
    profile = provisioned_profile(binary=Path(binary), inputs=Path(inputs))
    request = profile.verified_request.model_dump(mode="json")
    request["model"] = {"name": model}
    request["hardware"].update(model=device, nodes=1, devices_per_node=tp * replicas, fabric=None)
    request["configuration"]["roles"] = [{"role": "colocated", "tp": tp, "replicas": replicas}]
    request["configuration"]["engine_settings"] = {
        "block_size": 16,
        "max_num_seqs": 16,
        "max_num_batched_tokens": 1024,
        "max_model_len": 4096,
        "enable_prefix_caching": True,
        "gpu_memory_utilization": 0.9,
    }
    request["workload"] = {
        "distribution": "constant",
        "input_tokens": 128,
        "output_tokens": 16,
        "prefix_tokens": prefix,
        **load,
    }
    request["run"].update(seed=7, num_requests=4)
    monkeypatch.setenv("LENS_SCRATCH_DIR", str(tmp_path))
    native = AsyncMock(side_effect=AssertionError("BLIS-only must not call AISimulate"))
    monkeypatch.setattr(adapter, "estimate", native)
    estimator = service.EstimateService(blis_profiles=(profile,))
    (supported,) = await estimator.support(request)
    assert supported.status == "supported", supported.reason
    assert not supported.execution_confirmed
    batch = await estimator.estimate(request)
    native.assert_not_awaited()
    assert batch.outcome == "succeeded", batch
    (evaluation,) = batch.evaluations
    assert evaluation.constraint_assessment == "satisfied", evaluation.warnings
    assert evaluation.request_accounting["completed"] == 4
    assert (
        evaluation.configuration_fingerprint
        == EffectiveConfiguration.from_request(EstimateRequest.model_validate(request)).fingerprint
    )
    assert evaluation.coefficient_provenance["kernel"]
    expected_device = "h100" if device == "h100 sxm" else device.replace("_", "-")
    assert evaluation.coefficient_provenance["catalog_hardware"] == expected_device
    assert evaluation.coefficient_provenance["catalog_model"] in {
        "qwen3-14b",
        "llama-3.1-8b-instruct",
        "qwen3-30b-a3b",
        "deepseek-v3",
        "codellama-34b-instruct-hf",
        "llama-2-70b-hf",
        "deepseek-r1-0528",
    }
    assert not list((tmp_path / "estimate-tools").iterdir())


@pytest.mark.asyncio
async def test_real_aisimulate_worker_preserves_unsupported_semantics():
    request = EstimateRequest.model_validate(payload(model={"name": "example/model", "precision": "fp8"}))
    async with asyncio.timeout(20):
        result = await service._isolated_aisimulate(request, "estimate")
    assert result.status == "unsupported"
    assert result.error.code == "precision_mapping_missing"


@pytest.mark.asyncio
async def test_real_worker_logs_bounded_stderr(monkeypatch, caplog):
    import sys

    from llm_d_lens.infrastructure.process import spawn

    async def launch(*args, **kwargs):
        return await spawn(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdin.read(); sys.stderr.write('discard-me' + 'x' * 262144 + 'native detail'); sys.exit(1)",
            ],
            **kwargs,
        )

    monkeypatch.setattr(service, "spawn", launch)
    async with asyncio.timeout(5):
        with pytest.raises(ValueError, match="AISimulate worker failed"):
            await service._isolated_aisimulate(EstimateRequest.model_validate(payload()), "estimate")
    assert "native detail" in caplog.text
    assert "discard-me" not in caplog.text
    assert len(caplog.records[-1].message) < 8300


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_real_worker_cancellation_reaps_process_group(monkeypatch, timeout):
    import signal
    import sys

    from llm_d_lens.estimate_tools.aic.models import AICEstimateRequest
    from llm_d_lens.infrastructure.process import spawn

    launched = asyncio.Event()
    child = None

    async def launch(*args, **kwargs):
        nonlocal child
        child = await spawn(
            [
                sys.executable,
                "-c",
                "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(120)",
            ],
            **kwargs,
        )
        assert await child.stdout.readline() == b"ready\n"
        launched.set()
        return child

    monkeypatch.setattr(service, "spawn", launch)
    if timeout:
        task = asyncio.create_task(
            service.estimate_aic_topology(
                AICEstimateRequest(
                    model_name="example/model",
                    scenario="inference_scheduling",
                    gpu_count=1,
                    aic_system_name="h100_sxm",
                )
            )
        )
    else:
        task = asyncio.create_task(service._isolated_aisimulate(EstimateRequest.model_validate(payload()), "estimate"))
    await asyncio.wait_for(launched.wait(), 2)
    async with asyncio.timeout(4):
        if timeout:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 0.01)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert child.returncode == -signal.SIGKILL


@pytest.mark.asyncio
async def test_support_uses_same_admission_as_estimate(monkeypatch):
    estimator = service.EstimateService(max_active=1)
    estimator._active = 1
    result = await estimator.support(payload(tools=["blis", "aisimulate"]))
    assert [item.reason.code for item in result] == ["estimate_busy", "estimate_busy"]


@pytest.mark.asyncio
async def test_blis_defaults_missing_engine_version_from_unique_profile(tmp_path, monkeypatch):
    from llm_d_lens.estimate_tools.blis import service as blis
    from llm_d_lens.estimate_tools.models import ToolSupport

    binary = tmp_path / "blis"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    profile = blis.baseline_profile(binary=binary, inputs=inputs)
    profile.catalog_execution = False
    monkeypatch.setattr(
        blis,
        "availability",
        lambda _p: ToolSupport(tool="blis", available=True, status="supported", runtime_profile=profile.id),
    )

    request = profile.verified_request.model_dump(mode="json")
    request["configuration"]["engine_version"] = None
    estimator = service.EstimateService(blis_profiles=(profile,))

    (supported,) = await estimator.support(request)
    assert supported.status == "supported", supported.reason

    mismatched = profile.verified_request.model_dump(mode="json")
    mismatched["configuration"]["engine_version"] = "0.99.0"
    (rejected,) = await estimator.support(mismatched)
    assert rejected.status == "unsupported"
    assert rejected.reason.code == "configuration_not_verified"


@pytest.mark.asyncio
async def test_aisimulate_recommendation_supports_engine_setting_search_axes(monkeypatch):
    data = recommendation_payload()
    data.update(
        configuration={
            "mode": "disagg",
            "roles": [{"role": "prefill", "tp": 2}, {"role": "decode", "tp": 2}],
            "engine_settings": {"max_num_seqs": 8},
        },
        space={
            "mode": "find_configuration",
            "engine_settings": {"block_size": [16, 64]},
            "role_grids": {
                "prefill": {"tp": [2]},
                "decode": {
                    "tp": [2],
                    "engine_settings": {"max_num_seqs": [16, 32], "gpu_memory_utilization": [0.85, 0.9]},
                },
            },
        },
    )
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")

    def search(native, *, search_space, load_domain, e2e_target_ms, workload_options):
        assert search_space["prefill_max_num_seqs"] == [8]
        assert search_space["prefill_block_size"] == [16, 64]
        assert search_space["decode_block_size"] == [16, 64]
        assert search_space["decode_max_num_seqs"] == [16, 32]
        assert search_space["decode_gpu_memory_utilization"] == [0.85, 0.9]
        return adapter.service.AICSearchResponse(
            configs=[
                {
                    "prefill_tp": 2,
                    "prefill_replicas": 1,
                    "decode_tp": 2,
                    "decode_replicas": 1,
                    "num_total_gpus": 4,
                    "engine_configuration": {
                        "prefill_max_num_seqs": 8,
                        "prefill_block_size": 16,
                        "decode_max_num_seqs": 32,
                        "decode_block_size": 64,
                        "decode_gpu_memory_utilization": 0.9,
                    },
                    "ttft_ms": 10.0,
                    "tpot_ms": 2.0,
                    "throughput_tokens_per_sec": 30.0,
                    "replay_metrics": {"num_requests": 32, "completed_requests": 32, "duration_ms": 1000.0},
                }
            ]
        )

    monkeypatch.setattr(adapter.service, "search_sync", search)
    (candidate,) = (await adapter.recommend(request)).candidates
    assert candidate.effective_configuration.configuration.engine_settings == {
        "prefill": {"max_num_seqs": 8, "block_size": 16},
        "decode": {"max_num_seqs": 32, "block_size": 64, "gpu_memory_utilization": 0.9},
    }
    assert (await service.EstimateService()._recommend_blis(request, 0)).status == "unavailable"


@pytest.mark.asyncio
async def test_aisimulate_recommendation_forwards_goal_and_sweep_options(monkeypatch):
    from aisim.sweeper import Sweeper

    data = recommendation_payload()
    data.update(
        aisimulate_target="pareto",
        aisimulate_pareto_objectives=["throughput", "ttft"],
        aisimulate_strict_sla=False,
        aisimulate_sweep_algorithm="bayesian",
        aisimulate_candidates_per_round=4,
        aisimulate_max_rounds=6,
        aisimulate_sweep_seed=99,
    )
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "system_name", lambda _request: "h100_sxm")

    def sweep(_sweeper, config, **_options):
        assert config.goal.target.value == "pareto"
        assert [item.value for item in config.goal.pareto_objectives] == ["throughput", "ttft"]
        assert config.goal.strict_sla is False
        assert config.goal.min_goodput_rps is None
        assert config.sweep.algorithm == "bayesian"
        assert config.sweep.candidates_per_round == 4
        assert config.sweep.max_rounds == 6
        assert config.sweep.seed == 99
        record = SimpleNamespace(
            status="feasible",
            used_gpus=1,
            config={"deployment_mode": "agg", "tp": 1, "replicas": 1},
            metrics={
                "mean_ttft_ms": 5000.0,
                "mean_tpot_ms": 50.0,
                "output_throughput_tok_s": 100.0,
                "duration_ms": 1000.0,
                "completed_requests": 32,
                "num_requests": 32,
                "num_ttft_samples": 32,
                "num_tpot_samples": 32,
            },
        )
        return SimpleNamespace(candidates=[record])

    monkeypatch.setattr(Sweeper, "run", sweep)
    result = await adapter.recommend(request)
    assert result.status == "succeeded"
    assert len(result.candidates) == 1

    with pytest.raises(ValidationError, match="Pareto"):
        RecommendationRequest.model_validate({**recommendation_payload(), "aisimulate_target": "pareto"})


@pytest.mark.asyncio
async def test_aisimulate_recommendation_supports_backend_modes_and_heterogeneous_hardware(monkeypatch):
    data = recommendation_payload()
    data.update(
        configuration={
            "mode": "disagg",
            "roles": [{"role": "prefill", "tp": 2}, {"role": "decode", "tp": 2}],
            "engine_settings": {
                "moe_backend": "triton",
                "attention_backend": "flashinfer",
                "moe_kernel_source": "aiter",
                "enable_eplb": True,
                "wideep_num_slots": 64,
                "speculation": {"kind": "ngram", "num_speculative_tokens": 3, "acceptance_rates": [0.8, 0.5, 0.3]},
                "kv_transfer_bytes_per_token": 1024,
                "kv_transfer_bandwidth": 400.0,
                "kv_transfer_timing_mode": "overlap",
            },
        },
        space={"mode": "find_configuration", "role_grids": {"prefill": {"tp": [2]}, "decode": {"tp": [2]}}},
        aisimulate_database_mode="HYBRID",
        aisimulate_estimation_mode="op_level",
        aisimulate_prefill_hardware_profile_id="prefill-hw",
        aisimulate_decode_hardware_profile_id="decode-hw",
    )
    request = RecommendationRequest.model_validate(data)
    monkeypatch.setattr(adapter, "_hardware_sku", lambda profile_id, _model: f"sku_{profile_id}")

    def search(native, *, search_space, load_domain, e2e_target_ms, workload_options):
        assert search_space["database_mode"] == "HYBRID"
        assert search_space["estimation_mode"] == "op_level"
        assert search_space["prefill_hardware_sku"] == "sku_prefill-hw"
        assert search_space["decode_hardware_sku"] == "sku_decode-hw"
        assert search_space["moe_backend"] == "triton"
        assert search_space["attention_backend"] == "flashinfer"
        assert search_space["moe_kernel_source"] == "aiter"
        assert search_space["enable_eplb"] is True
        assert search_space["wideep_num_slots"] == 64
        assert search_space["speculation"]["num_speculative_tokens"] == 3
        assert search_space["kv_transfer_bytes_per_token"] == 1024
        assert search_space["kv_transfer_bandwidth"] == 400.0
        assert search_space["kv_transfer_timing_mode"] == "overlap"
        return adapter.service.AICSearchResponse(
            configs=[
                {
                    "prefill_tp": 2,
                    "prefill_replicas": 1,
                    "decode_tp": 2,
                    "decode_replicas": 1,
                    "num_total_gpus": 4,
                    "engine_configuration": {
                        "moe_backend": "triton",
                        "attention_backend": "flashinfer",
                        "enable_eplb": True,
                        "kv_transfer_bandwidth": 400.0,
                    },
                    "ttft_ms": 10.0,
                    "tpot_ms": 2.0,
                    "throughput_tokens_per_sec": 30.0,
                    "replay_metrics": {"num_requests": 32, "completed_requests": 32, "duration_ms": 1000.0},
                }
            ]
        )

    monkeypatch.setattr(adapter.service, "search_sync", search)
    (candidate,) = (await adapter.recommend(request)).candidates
    assert candidate.effective_configuration.configuration.engine_settings["moe_backend"] == "triton"
    assert candidate.effective_configuration.configuration.engine_settings["kv_transfer_bandwidth"] == 400.0

    agg_data = recommendation_payload()
    agg_data["aisimulate_prefill_hardware_profile_id"] = "prefill-hw"
    agg_result = await adapter.recommend(RecommendationRequest.model_validate(agg_data))
    assert agg_result.status == "unsupported"
    assert agg_result.reason.code == "settings_not_representable"


def test_recommendation_topologies_uses_moe_tp_1_for_dense_models_with_aisim_014():
    from aisim.sweeper.config import SmartSearchConfig
    from aisim.sweeper.search_space import enumerate_branches

    dense_request = RecommendationRequest.model_validate(
        recommendation_payload() | {"model": {"name": "Qwen/Qwen3-32B"}}
    )
    dense_topologies = adapter.recommendation_topologies(dense_request, 8)
    assert [
        (s["tp"], s["moe_tp"], s["moe_ep"]) for s in dense_topologies["parallel_custom_configs_by_mode"]["agg"]["agg"]
    ] == [
        (1, 1, 1),
        (2, 1, 1),
        (4, 1, 1),
    ]

    branches = enumerate_branches(
        SmartSearchConfig(
            search_space={
                "model_name": "Qwen/Qwen3-32B",
                "hardware_sku": "h100_sxm",
                "deployment_mode": ["agg"],
                "gpu_budget": 8,
                **dense_topologies,
            },
            workload={"isl": 128, "osl": 128, "request_rate": 2.0, "request_count": 8},
        )
    )
    assert sorted({c.shape.tp for b in branches for c in b.parallel_configs}) == [2, 4]

    moe_request = RecommendationRequest.model_validate(
        recommendation_payload() | {"model": {"name": "Qwen/Qwen3-30B-A3B"}}
    )
    moe_topologies = adapter.recommendation_topologies(moe_request, 8)
    assert [
        (s["tp"], s["moe_tp"], s["moe_ep"]) for s in moe_topologies["parallel_custom_configs_by_mode"]["agg"]["agg"]
    ] == [
        (1, 1, 1),
        (2, 2, 1),
        (4, 4, 1),
    ]


def _step12_request(**overrides):
    data = recommendation_payload()
    data["configuration"] = {
        "mode": "agg",
        "engine": "vllm",
        "engine_version": "0.8.0",
        "roles": [{"role": "colocated", "tp": 1, "replicas": 1}],
    }
    data["hardware"] = {"profile_id": "h100", "model": "H100", "nodes": 1, "devices_per_node": 8}
    data["run"] = {"seed": 7, "num_requests": 8, "horizon_s": 10.0}
    data["budget"] = {"max_evaluations": 9, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 2}
    data["space"] = {"mode": "find_configuration", "tensor_parallel": [1, 2, 4], "replicas": [1]}
    data.update(overrides)
    return RecommendationRequest.model_validate(data)


def _step12_candidate(
    request: RecommendationRequest,
    tp: int,
    tool: str,
    *,
    metric_value: float = 12.0,
    window: str = "simulated",
    seed: int | None = 7,
):
    from llm_d_lens.estimate_tools.models import EffectiveInputs, Metric

    cfg = EffectiveConfiguration(
        model=request.model,
        hardware=request.hardware,
        configuration=request.configuration.model_copy(
            update={"roles": [request.configuration.roles[0].model_copy(update={"tp": tp, "replicas": 1})]}
        ),
    )
    ev = Evaluation(
        tool=tool,
        strategy="native_recommendation" if tool == "aisimulate" else "exact",
        configuration_fingerprint=cfg.fingerprint,
        status="succeeded",
        metrics=[
            Metric(
                name="e2e_ms",
                value=metric_value,
                unit="ms",
                statistic="mean",
                formula="shared_e2e_formula",
                population="completed_requests",
                window=window,
            )
        ],
        effective_inputs=EffectiveInputs(
            prompt_tokens=request.workload.input_tokens,
            prefix_tokens=0,
            output_tokens=request.workload.output_tokens,
            length_distribution="constant",
            random_range_ratio=1.0,
            load_kind="request_rate",
            load_value=float(request.workload.request_rate),
            arrival_policy="constant",
            num_requests=request.run.num_requests or 8,
            seed=seed,
            termination_policy="horizon_and_requests",
            horizon_s=request.run.horizon_s,
            request_deadline_policy="none",
        ),
    )
    return Candidate(effective_configuration=cfg, generated_by=[tool], evaluations=[ev])


@pytest.mark.asyncio
async def test_cross_evaluation_overlap_order_and_one_way_blis(monkeypatch):
    request = _step12_request(tools=["blis", "aisimulate"])
    a1 = _step12_candidate(request, 1, "aisimulate", metric_value=10.0)
    a2 = _step12_candidate(request, 2, "aisimulate", metric_value=20.0)
    x_aisim = _step12_candidate(request, 4, "aisimulate", metric_value=30.0)
    x_blis = _step12_candidate(request, 4, "blis", metric_value=25.0)
    b_only = _step12_candidate(request, 8, "blis", metric_value=40.0)

    dispatched: list[int] = []

    async def fake_recommend_one(self, req, tool, deadline):
        if tool == "aisimulate":
            return ToolRecommendations(
                tool="aisimulate", status="succeeded", search_complete=True, candidates=[a1, a2, x_aisim]
            )
        return ToolRecommendations(tool="blis", status="succeeded", search_complete=True, candidates=[b_only, x_blis])

    async def fake_one(self, child_req, tool, deadline):
        assert tool == "blis"
        assert child_req.run.wall_timeout_s is None
        tp = child_req.configuration.roles[0].tp
        dispatched.append(tp)
        return _step12_candidate(request, tp, "blis", metric_value=15.0).evaluations[0]

    monkeypatch.setattr(service.EstimateService, "_recommend_one", fake_recommend_one)
    monkeypatch.setattr(service.EstimateService, "_one", fake_one)

    result = await service.EstimateService().recommend(request)
    # Visited in AISimulate's native order [A1(tp=1), A2(tp=2), X(tp=4)]; X skipped, B(tp=8) not sent to AISimulate.
    assert dispatched == [1, 2]
    assert result.cross_evaluation is not None
    assert result.cross_evaluation.attempted == 2
    assert result.cross_evaluation.skipped == 1
    assert result.cross_evaluation.stop_reason == "exhausted"
    assert result.preferred is not None
    assert result.preferred.configuration_fingerprint == a1.effective_configuration.fingerprint
    assert result.preferred.generating_tool == "aisimulate"

    by_tp = {c.effective_configuration.configuration.roles[0].tp: c for c in result.candidates}
    assert by_tp[1].generated_by == ["aisimulate"]
    assert [ev.tool for ev in by_tp[1].evaluations] == ["aisimulate", "blis"]
    assert by_tp[1].comparison is not None and by_tp[1].comparison.status == "comparable"
    assert by_tp[4].comparison is not None and by_tp[4].comparison.status == "comparable"
    assert by_tp[8].comparison is None


@pytest.mark.asyncio
async def test_cross_evaluation_skips_overlap_and_falls_back_without_cross_eval(monkeypatch):
    request = _step12_request(
        budget={"max_evaluations": 10, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 3}
    )
    x_aisim = _step12_candidate(request, 4, "aisimulate")
    a1 = _step12_candidate(request, 1, "aisimulate")
    x_blis = _step12_candidate(request, 4, "blis")

    dispatched: list[int] = []

    async def fake_recommend_one(self, req, tool, deadline):
        if tool == "aisimulate":
            return ToolRecommendations(
                tool="aisimulate", status="succeeded", search_complete=True, candidates=[x_aisim, a1]
            )
        return ToolRecommendations(tool="blis", status="succeeded", search_complete=True, candidates=[x_blis])

    async def fake_one(self, child_req, tool, deadline):
        tp = child_req.configuration.roles[0].tp
        dispatched.append(tp)
        return _step12_candidate(request, tp, "blis").evaluations[0]

    monkeypatch.setattr(service.EstimateService, "_recommend_one", fake_recommend_one)
    monkeypatch.setattr(service.EstimateService, "_one", fake_one)

    result = await service.EstimateService().recommend(request)
    assert dispatched == [1]
    assert result.cross_evaluation.attempted == 1
    assert result.cross_evaluation.skipped == 1
    assert result.cross_evaluation.stop_reason == "exhausted"

    # BLIS-only fallback: AISimulate returns no candidates -> no cross-evaluation, preferred is BLIS.
    dispatched.clear()

    async def fake_recommend_fallback(self, req, tool, deadline):
        if tool == "aisimulate":
            return ToolRecommendations(tool="aisimulate", status="succeeded", search_complete=True, candidates=[])
        return ToolRecommendations(tool="blis", status="succeeded", search_complete=True, candidates=[x_blis])

    monkeypatch.setattr(service.EstimateService, "_recommend_one", fake_recommend_fallback)
    fallback_result = await service.EstimateService().recommend(request)
    assert dispatched == []
    assert fallback_result.cross_evaluation.attempted == 0
    assert fallback_result.cross_evaluation.skipped == 0
    assert fallback_result.cross_evaluation.stop_reason == "exhausted"
    assert fallback_result.preferred.generating_tool == "blis"
    assert fallback_result.preferred.configuration_fingerprint == x_blis.effective_configuration.fingerprint


@pytest.mark.asyncio
async def test_cross_evaluation_identity_drift_and_slo_annotations(monkeypatch):
    from llm_d_lens.estimate_tools.models import MetricConstraint, MetricDefinition

    slo_le = MetricConstraint(
        metric=MetricDefinition(
            name="e2e_ms",
            unit="ms",
            statistic="mean",
            formula="shared_e2e_formula",
            population="completed_requests",
            window="simulated",
        ),
        comparison="le",
        threshold=15.0,
    )
    request = _step12_request(
        constraints={"metrics": [slo_le.model_dump()]},
        budget={"max_evaluations": 10, "parallelism": 2, "wall_duration_s": 30.0, "cross_evaluations": 4},
    )
    c_both_pass = _step12_candidate(request, 1, "aisimulate", metric_value=10.0)
    c_split = _step12_candidate(request, 2, "aisimulate", metric_value=10.0)
    c_both_fail = _step12_candidate(request, 4, "aisimulate", metric_value=20.0)
    c_mismatch = _step12_candidate(request, 8, "aisimulate", metric_value=10.0)

    async def fake_recommend_one(self, req, tool, deadline):
        if tool == "aisimulate":
            return ToolRecommendations(
                tool="aisimulate",
                status="succeeded",
                search_complete=True,
                candidates=[c_both_pass, c_split, c_both_fail, c_mismatch],
            )
        return ToolRecommendations(tool="blis", status="succeeded", search_complete=True, candidates=[])

    async def fake_one(self, child_req, tool, deadline):
        tp = child_req.configuration.roles[0].tp
        if tp == 8:
            # Return a mismatched fingerprint!
            return _step12_candidate(request, 1, "blis", metric_value=5.0).evaluations[0]
        val = {1: 12.0, 2: 20.0, 4: 25.0}[tp]
        return _step12_candidate(request, tp, "blis", metric_value=val).evaluations[0]

    monkeypatch.setattr(service.EstimateService, "_recommend_one", fake_recommend_one)
    monkeypatch.setattr(service.EstimateService, "_one", fake_one)

    result = await service.EstimateService().recommend(request)
    by_tp = {c.effective_configuration.configuration.roles[0].tp: c for c in result.candidates}
    assert by_tp[1].slo_annotations[0].verdict == "both_pass"
    assert by_tp[1].slo_annotations[0].passing_tools == ["aisimulate", "blis"]
    assert by_tp[2].slo_annotations[0].verdict == "split"
    assert by_tp[2].slo_annotations[0].passing_tools == ["aisimulate"]
    assert [v.value for v in by_tp[2].slo_annotations[0].tool_verdicts] == [10.0, 20.0]
    assert by_tp[4].slo_annotations[0].verdict == "both_fail"
    assert by_tp[4].slo_annotations[0].passing_tools == []
    # Post-execution fingerprint mismatch -> failed evaluation, no metrics, no comparison, no slo_annotations
    blis_ev_8 = next(ev for ev in by_tp[8].evaluations if ev.tool == "blis")
    assert blis_ev_8.status == "failed"
    assert blis_ev_8.error.code == "configuration_identity_mismatch"
    assert blis_ev_8.metrics == []
    assert by_tp[8].comparison is None
    assert by_tp[8].slo_annotations is None
    # Preferred remains AISimulate's first candidate regardless of annotations
    assert result.preferred.configuration_fingerprint == c_both_pass.effective_configuration.fingerprint


@pytest.mark.asyncio
async def test_cross_evaluation_comparison_reasons_and_deadline_cancellation(monkeypatch):
    request = _step12_request()
    c_unknown = _step12_candidate(request, 1, "aisimulate", seed=None)
    c_window_mismatch = _step12_candidate(request, 2, "aisimulate", window="replay_duration_ms=100")

    async def fake_recommend_one(self, req, tool, deadline):
        if tool == "aisimulate":
            return ToolRecommendations(
                tool="aisimulate", status="succeeded", search_complete=True, candidates=[c_unknown, c_window_mismatch]
            )
        return ToolRecommendations(tool="blis", status="succeeded", search_complete=True, candidates=[])

    async def fake_one(self, child_req, tool, deadline):
        tp = child_req.configuration.roles[0].tp
        return _step12_candidate(request, tp, "blis", window="simulated").evaluations[0]

    monkeypatch.setattr(service.EstimateService, "_recommend_one", fake_recommend_one)
    monkeypatch.setattr(service.EstimateService, "_one", fake_one)

    svc = service.EstimateService()
    result = await svc.recommend(request)
    assert svc._active == 0
    by_tp = {c.effective_configuration.configuration.roles[0].tp: c for c in result.candidates}
    assert by_tp[1].comparison.status == "not_comparable"
    assert by_tp[1].comparison.reason == "effective_inputs_unknown"
    assert by_tp[2].comparison.status == "not_comparable"
    assert by_tp[2].comparison.reason == "no_matching_metric"

    # Cancellation during cross-evaluation propagates and cleans up admission slot
    async def cancel_one(self, child_req, tool, deadline):
        raise asyncio.CancelledError

    monkeypatch.setattr(service.EstimateService, "_one", cancel_one)
    with pytest.raises(asyncio.CancelledError):
        await svc.recommend(request)
    assert svc._active == 0


@pytest.mark.asyncio
async def test_run_blis_disagg_search_early_stops_on_global_unsupported(tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis_mod
    from llm_d_lens.estimate_tools.models import (
        Candidate,
        Configuration,
        EffectiveConfiguration,
        Evaluation,
        Hardware,
        MetricDefinition,
        Model,
        Objective,
        Problem,
        RecommendationRequest,
        RecommendationSpace,
        Role,
        RoleSearchGrid,
        RunControls,
        SearchBudget,
        Workload,
    )

    request = RecommendationRequest(
        tools=["aisimulate", "blis"],
        model=Model(name="Qwen/Qwen3-8B"),
        hardware=Hardware(profile_id="intel-xpu", model="b60", nodes=1, devices_per_node=8),
        configuration=Configuration(
            mode="disagg",
            engine="vllm",
            roles=[Role(role="prefill", tp=1, replicas=1), Role(role="decode", tp=1, replicas=1)],
        ),
        workload=Workload(distribution="constant", input_tokens=512, output_tokens=128, concurrency=4),
        objective=Objective(
            metric=MetricDefinition(
                name="output_tokens_per_sec",
                unit="tokens/s",
                statistic="mean",
                formula="output_tokens_per_sec",
                population="completed_requests",
                window="simulated",
            ),
            direction="maximize",
            tie_breaks=["device_count", "configuration_fingerprint"],
        ),
        budget=SearchBudget(max_evaluations=32, parallelism=2, wall_duration_s=30.0),
        space=RecommendationSpace(
            mode="find_configuration",
            role_grids={
                "prefill": RoleSearchGrid(tp=[1, 2], replicas=[1]),
                "decode": RoleSearchGrid(tp=[1, 2], replicas=[1]),
            },
            prefix_routing=[False, True],
        ),
    )
    calls = 0

    class FakeBlis:
        _DisaggSearchSpace = blis_mod._DisaggSearchSpace
        _DisaggSearchRequest = blis_mod._DisaggSearchRequest
        _TopologySearchResult = blis_mod._TopologySearchResult

        async def _search_disaggregated(
            self, disagg_req, profile, temp_dir, cancel_event, *, prune_to_device_budget=False
        ):
            nonlocal calls
            calls += 1
            eff = EffectiveConfiguration.from_request(disagg_req)
            ev = Evaluation(
                tool="blis",
                strategy="exact",
                configuration_fingerprint=eff.fingerprint,
                status="unsupported",
                error=Problem(code="model_mapping_missing", message="Missing BLIS model mapping"),
            )
            return blis_mod._TopologySearchResult(
                candidates=[Candidate(effective_configuration=eff, generated_by=["blis"], evaluations=[ev])],
                ranked_fingerprints=[],
                search_complete=True,
            )

    result = await service._run_blis_disagg_search(
        FakeBlis(),
        request,
        profile=None,
        temp_dir=tmp_path,
        run_controls=RunControls(),
        deadline=asyncio.get_running_loop().time() + 10.0,
        max_evaluations=16,
        parallelism=2,
    )
    assert calls == 1
    assert isinstance(result, Problem)
    assert result.code == "model_mapping_missing"


@pytest.mark.asyncio
async def test_prepare_blis_search_or_eval_request_fills_engine_and_router_defaults(tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis_mod

    profile = blis_mod.baseline_profile(binary=tmp_path / "blis", inputs=tmp_path / "inputs")
    profile.verified_request.configuration.engine_version = "0.34.0+0fda86a35419"
    profile.verified_request.configuration.engine_settings = {
        "block_size": 16,
        "max_num_seqs": 64,
        "max_num_batched_tokens": 8192,
        "max_model_len": 262144,
        "gpu_memory_utilization": 0.9,
    }
    agg_req = RecommendationRequest.model_validate(
        {
            **_step12_request().model_dump(),
            "model": {"name": "Qwen/Qwen3-30B-A3B"},
            "hardware": {"profile_id": "nvidia", "model": "NVIDIA A100 80GB SXM4", "nodes": 1, "devices_per_node": 3},
            "aisimulate_context_length": 40960,
            "configuration": {"mode": "agg", "engine": "vllm", "engine_settings": {"enable_prefix_caching": True}},
        }
    )
    prepared_agg = service._prepare_blis_search_or_eval_request(agg_req, profile)
    assert prepared_agg.configuration.engine_version == "0.34.0+0fda86a35419"
    assert prepared_agg.configuration.engine_settings["block_size"] == 16
    assert prepared_agg.configuration.engine_settings["max_num_seqs"] == 64
    assert prepared_agg.configuration.engine_settings["max_num_batched_tokens"] == 8192
    assert prepared_agg.configuration.engine_settings["max_model_len"] == 40960
    assert prepared_agg.configuration.engine_settings["gpu_memory_utilization"] == 0.9
    assert prepared_agg.configuration.engine_settings["enable_prefix_caching"] is True
    assert prepared_agg.configuration.router_settings == {}

    disagg_req = agg_req.model_copy(deep=True)
    disagg_req.configuration.mode = "disagg"
    disagg_req.configuration.roles = [
        {"role": "prefill", "tp": 2, "replicas": 1},
        {"role": "decode", "tp": 1, "replicas": 1},
    ]
    prepared_disagg = service._prepare_blis_search_or_eval_request(disagg_req, profile)
    assert prepared_disagg.configuration.router_settings["epp_flags"]
    assert any("disagg-profile-handler" in str(f) for f in prepared_disagg.configuration.router_settings["epp_flags"])


@pytest.mark.asyncio
async def test_cross_evaluate_one_adapts_aisimulate_engine_version_and_disagg_router(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis_mod

    profile = blis_mod.baseline_profile(binary=tmp_path / "blis", inputs=tmp_path / "inputs")
    profile.verified_request.configuration.engine_version = "0.34.0+0fda86a35419"
    profile.verified_request.configuration.engine_settings = {
        "block_size": 16,
        "max_num_seqs": 64,
        "max_num_batched_tokens": 8192,
        "max_model_len": 262144,
        "gpu_memory_utilization": 0.9,
    }
    base_req = _step12_request()
    request = RecommendationRequest.model_validate(
        {
            **base_req.model_dump(),
            "model": {"name": "Qwen/Qwen3-30B-A3B"},
            "hardware": {"profile_id": "nvidia", "model": "NVIDIA A100 80GB SXM4", "nodes": 1, "devices_per_node": 3},
            "aisimulate_context_length": 40960,
            "configuration": {
                "mode": "disagg",
                "engine": "vllm",
                "roles": [{"role": "prefill", "tp": 2, "replicas": 1}, {"role": "decode", "tp": 1, "replicas": 1}],
            },
        }
    )
    aisim_eff = EffectiveConfiguration.model_validate(
        {
            "model": request.model.model_dump(),
            "hardware": request.hardware.model_dump(),
            "configuration": {
                "mode": "disagg",
                "engine": "vllm",
                "engine_version": "0.15.1",
                "roles": [{"role": "prefill", "tp": 2, "replicas": 1}, {"role": "decode", "tp": 1, "replicas": 1}],
            },
        }
    )
    cand = Candidate(
        effective_configuration=aisim_eff,
        generated_by=["aisimulate"],
        evaluations=[
            Evaluation(
                tool="aisimulate",
                strategy="engine_replay",
                configuration_fingerprint=aisim_eff.fingerprint,
                status="succeeded",
            )
        ],
    )
    seen: dict[str, object] = {}

    async def fake_one(self, child_req, tool, deadline):
        seen["req"] = child_req
        return Evaluation(
            tool="blis",
            strategy="exact",
            configuration_fingerprint=EffectiveConfiguration.from_request(child_req).fingerprint,
            status="succeeded",
        )

    monkeypatch.setattr(service.EstimateService, "_one", fake_one)
    svc = service.EstimateService(blis_profiles=(profile,))
    ev = await svc._cross_evaluate_blis(request, cand, asyncio.get_running_loop().time() + 10.0)
    assert ev.status == "succeeded"
    assert ev.configuration_fingerprint == EffectiveConfiguration.from_request(seen["req"]).fingerprint
    assert ev.configuration_fingerprint != aisim_eff.fingerprint
    assert ev.candidate_configuration_fingerprint == aisim_eff.fingerprint
    cand.evaluations.append(ev)
    round_tripped = Candidate.model_validate_json(cand.model_dump_json())
    comparison = service._compare_candidate(round_tripped)
    assert comparison is not None
    assert comparison.status == "not_comparable"
    assert comparison.reason == "configuration_identity_differ"
    assert seen["req"].configuration.engine_version == "0.34.0+0fda86a35419"
    assert seen["req"].configuration.engine_settings["block_size"] == 16
    assert seen["req"].configuration.engine_settings["max_model_len"] == 40960
    assert seen["req"].configuration.router_settings["epp_flags"]
    assert seen["req"].run.seed == 7
    assert seen["req"].run.request_deadline_s == profile.verified_request.run.request_deadline_s
