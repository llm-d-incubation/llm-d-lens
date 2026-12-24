"""Tests for the AISimulate estimate adapter."""

from types import SimpleNamespace

import pytest

from llm_d_lens.estimate_tools.aic import service


def test_fixed_estimate_uses_engine_replay(monkeypatch):
    from aisim.runner import EngineReplayRunner

    captured = []

    def replay(runner, spec, **kwargs):
        captured.append(spec)
        return SimpleNamespace(
            metrics={
                "mean_ttft_ms": 100.0,
                "mean_tpot_ms": 10.0,
                "output_throughput_tok_s": 200.0,
                "completed_requests": 32,
                "num_requests": 32,
                "duration_ms": 5000.0,
                "num_ttft_samples": 32,
                "num_tpot_samples": 32,
            },
            metadata={},
        )

    monkeypatch.setattr(EngineReplayRunner, "run", replay)
    result = service.estimate_sync(
        estimate_request(
            model_name="example/model",
            scenario="inference_scheduling",
            gpu_count=16,
            tp=2,
            pp=2,
            dp=2,
            replicas=2,
            ttft_target_ms=2000,
            engine_version="0.27.1",
            cached_prefix_tokens=32,
            random_range_ratio=0.5,
            seed=42,
            engine_settings={
                "max_num_seqs": 8,
                "gpu_memory_utilization": 0.85,
                "gemm_dtype": "fp8",
                "moe_tp_size": 1,
                "moe_ep_size": 4,
                "dcp_size": 2,
                "kv_cache_bytes_per_token": 163840,
                "host_offload": {"num_host_blocks": 1024},
            },
        )
    )
    assert len(captured) == 1
    assert captured[0].workload["cached_prefix_tokens"] == 32
    assert captured[0].workload["random_range_ratio"] == 0.5
    assert captured[0].workload["random_seed"] == captured[0].workload["arrival_seed"] == 42
    assert captured[0].backend_deployment.num_workers == 2
    assert captured[0].backend_deployment.backend_version == "0.27.1"
    assert captured[0].backend_deployment.agg_engine_args["tensor_parallel_size"] == 2
    assert captured[0].backend_deployment.agg_engine_args["aic_tp_size"] == 2
    assert captured[0].backend_deployment.agg_engine_args["max_num_seqs"] == 8
    assert captured[0].backend_deployment.agg_engine_args["gpu_memory_utilization"] == 0.85
    assert captured[0].backend_deployment.agg_engine_args["aic_pp_size"] == 2
    assert captured[0].backend_deployment.agg_engine_args["aic_attention_dp_size"] == 2
    assert captured[0].backend_deployment.agg_engine_args["aic_gemm_dtype"] == "fp8"
    assert captured[0].backend_deployment.agg_engine_args["aic_moe_ep_size"] == 4
    assert captured[0].backend_deployment.agg_engine_args["aic_dcp_size"] == 2
    assert captured[0].backend_deployment.agg_engine_args["native_host_offload"]["num_host_blocks"] == 1024
    assert result["num_total_gpus"] == 16
    assert result["ttft_ms"] == 100.0
    assert result["throughput_tokens_per_sec"] == 200.0
    assert result["execution_mode"] == "engine_replay"


def estimate_request(**kwargs):
    return service.AICEstimateRequest(aic_system_name="test-system", **kwargs)


@pytest.mark.parametrize(
    ("records", "ratio"),
    [
        (
            [
                {"first_admit_ms": 0.0, "input_length": 64, "first_admission_host_reused_input_tokens": 32},
                {"first_admit_ms": 5.0, "input_length": 192, "first_admission_host_reused_input_tokens": 0},
                {"first_admit_ms": None, "input_length": 256},
            ],
            0.125,
        ),
        ([{"first_admit_ms": 0.0, "input_length": 64, "first_admission_host_reused_input_tokens": 0}], 0.0),
        ([{"first_admit_ms": 0.0, "input_length": 0, "first_admission_host_reused_input_tokens": 0}], None),
        ([{"first_admit_ms": 0.0, "input_length": 64}], None),
        ([], None),
    ],
)
def test_estimate_derives_host_offload_blocks_from_offload_bytes(monkeypatch, records, ratio):
    from types import SimpleNamespace

    from aisim import capacity

    captured = []

    class FakeRunner:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            pass

        def run(self, spec, *, output_requirements):
            assert output_requirements.capture_per_request
            captured.append(spec)
            return SimpleNamespace(
                metrics={
                    "num_requests": 32,
                    "completed_requests": 32,
                    "num_ttft_samples": 32,
                    "num_tpot_samples": 32,
                    "num_itl_samples": 32,
                    "duration_ms": 1000.0,
                    "mean_ttft_ms": 50.0,
                    "mean_tpot_ms": 15.0,
                    "output_throughput_tok_s": 120.0,
                },
                metadata={"native_report": {"per_request": records}},
            )

    monkeypatch.setattr("aisim.runner.EngineReplayRunner", FakeRunner)
    monkeypatch.setattr(capacity, "estimate_kv_bytes_per_token", lambda *_args, **_kwargs: 163840)

    result = service.estimate_sync(
        estimate_request(
            model_name="test/model",
            scenario="inference_scheduling",
            tp=2,
            gpu_count=2,
            offload_bytes=163840 * 16 * 512,
            engine_settings={"block_size": 16},
        )
    )
    assert len(captured) == 1
    agg_args = captured[0].backend_deployment.agg_engine_args
    assert agg_args["kv_cache_bytes_per_token"] == 163840
    assert agg_args["native_host_offload"]["num_host_blocks"] == 512
    assert result["replay_metrics"].get("first_admission_host_reuse_ratio") == ratio
    assert "per_request" not in result["replay_metrics"]


def test_estimate_offload_defaults_omitted_vllm_block_size_to_64(monkeypatch):
    from types import SimpleNamespace

    from aisim import capacity

    captured = []

    class FakeRunner:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            pass

        def run(self, spec, *, output_requirements):
            assert output_requirements.capture_per_request
            captured.append(spec)
            return SimpleNamespace(
                metrics={
                    "num_requests": 32,
                    "completed_requests": 32,
                    "num_ttft_samples": 32,
                    "num_tpot_samples": 32,
                    "num_itl_samples": 32,
                    "duration_ms": 1000.0,
                    "mean_ttft_ms": 50.0,
                    "mean_tpot_ms": 15.0,
                    "output_throughput_tok_s": 120.0,
                },
                metadata={"native_report": {"per_request": []}},
            )

    monkeypatch.setattr("aisim.runner.EngineReplayRunner", FakeRunner)
    monkeypatch.setattr(capacity, "estimate_kv_bytes_per_token", lambda *_args, **_kwargs: 163840)

    service.estimate_sync(
        estimate_request(
            model_name="test/model",
            scenario="inference_scheduling",
            tp=2,
            gpu_count=2,
            offload_bytes=163840 * 64 * 128,
            engine_settings={},
        )
    )
    assert len(captured) == 1
    agg_args = captured[0].backend_deployment.agg_engine_args
    assert agg_args["native_host_offload"]["num_host_blocks"] == 128


def test_estimate_rejects_non_positive_derived_kv_bytes_per_token(monkeypatch):
    from aisim import capacity

    class FakeRunner:
        def __init__(self, **_kwargs):
            pass

        def close(self):
            pass

    monkeypatch.setattr("aisim.runner.EngineReplayRunner", FakeRunner)
    monkeypatch.setattr(capacity, "estimate_kv_bytes_per_token", lambda *_args, **_kwargs: 0)
    with pytest.raises(service.AICError, match="bytes per token must be a positive integer"):
        service.estimate_sync(
            estimate_request(
                model_name="test/model",
                scenario="inference_scheduling",
                tp=2,
                gpu_count=2,
                offload_bytes=163840 * 16 * 512,
                engine_settings={"block_size": 16},
            )
        )


def test_recommend_uses_engine_sweeper_without_replica_scaling(monkeypatch):
    from aisim.sweeper import Sweeper

    captured = []

    def sweep(sweeper, config, **kwargs):
        captured.append(config)
        return SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    candidate_id="candidate-000001",
                    status="feasible",
                    used_gpus=4,
                    config={"deployment_mode": "agg", "tp": 2, "replicas": 2},
                    metrics={
                        "mean_ttft_ms": 100,
                        "mean_tpot_ms": 10,
                        "output_throughput_tok_s": 200,
                        "num_requests": 32,
                        "completed_requests": 32,
                        "duration_ms": 5000,
                        "num_ttft_samples": 32,
                        "num_tpot_samples": 32,
                    },
                )
            ],
            views=SimpleNamespace(top_n=["candidate-000001"]),
        )

    monkeypatch.setattr(Sweeper, "run", sweep)
    result = service.search_sync(
        service.AICRequest(
            model_name="Qwen/Qwen3-8B",
            aic_system_name="h100_sxm",
            gpu_count=8,
            target_concurrency=8,
        )
    )
    assert len(captured) == 1
    assert captured[0].search_space.gpu_budget == 8
    assert captured[0].workload.concurrency == 8
    assert result.configs[0]["replicas"] == 2
    assert result.configs[0]["num_total_gpus"] == 4
    assert result.configs[0]["throughput_tokens_per_sec"] == 200
    assert result.configs[0]["execution_mode"] == "engine_replay"


@pytest.mark.parametrize("target", ["target_concurrency", "target_request_rate"])
def test_search_routes_explicit_load_to_engine_sweeper(monkeypatch, target):
    captured = sweep_stub(monkeypatch)
    result = service.search_sync(
        service.AICRequest(model_name="Qwen/Qwen3-8B", aic_system_name="test-system", gpu_count=8, **{target: 10})
    )
    config = captured[0]
    assert getattr(config.workload, "concurrency" if target == "target_concurrency" else "request_rate") == 10
    assert config.workload.isl == 4096
    assert config.workload.osl == 256
    assert config.goal.target == "min_gpus"
    assert config.sweep.algorithm == "random"
    assert config.sweep.seed == 42
    assert config.sweep.parallel_evals == 1
    assert config.sweep.max_trials == 32
    assert result.configs[0]["replicas"] == 2
    assert result.configs[0]["num_total_gpus"] == 4
    assert result.configs[0]["throughput_tokens_per_sec"] == 200


def test_search_rejects_joint_load_targets():
    with pytest.raises(ValueError, match="choose one and clear the other"):
        service.AICRequest(
            model_name="Qwen/Qwen3-8B",
            aic_system_name="test-system",
            target_concurrency=10,
            target_request_rate=2,
        )


def test_search_replay_defaults_are_explicit():
    request = service.AICRequest(model_name="Qwen/Qwen3-8B", aic_system_name="test-system")
    assert request.mean_input_tokens == 4096
    assert request.mean_output_tokens == 256
    assert request.num_requests == 32
    assert request.max_evaluations == 32


def test_estimate_request_defaults_match_search_workload():
    request = estimate_request(model_name="Qwen/Qwen3-8B", scenario="inference_scheduling", gpu_count=1)

    assert request.mean_input_tokens == 4096
    assert request.mean_output_tokens == 256


def test_search_without_load_target_uses_replay_throughput_objective(monkeypatch):
    captured = sweep_stub(monkeypatch)
    service.search_sync(service.AICRequest(model_name="model", aic_system_name="system", gpu_count=4))
    assert captured[0].search_space.gpu_budget == 4
    assert captured[0].sweep.algorithm == "random"
    assert captured[0].goal.target == "throughput"
    assert captured[0].workload.concurrency == 1
    assert captured[0].workload.request_rate is None


@pytest.mark.asyncio
async def test_planning_policy_reaches_native_sweeper_only_for_planning(monkeypatch):
    captured = sweep_stub(monkeypatch)
    monkeypatch.setenv(
        service.PLANNING_SEARCH_ENV,
        '{"search_space":{"agg_block_size":[16,64],"database_mode":"HYBRID","estimation_mode":"op_level"},'
        '"goal":{"target":"pareto","pareto_objectives":["throughput","ttft"]},'
        '"sweep":{"algorithm":"bayesian","seed":99,"max_rounds":4}}',
    )
    request = service.AICRequest(model_name="model", aic_system_name="system", gpu_count=4, max_candidates=1)
    default = await service.search(request)
    configured = await service.search(request, for_planning=True)
    monkeypatch.delenv(service.PLANNING_SEARCH_ENV)
    unconfigured = await service.search(request, for_planning=True)

    assert default == unconfigured
    config = captured[1]
    assert config.search_space.agg_block_size == [16, 64]
    assert config.search_space.database_mode == "HYBRID"
    assert config.search_space.estimation_mode == "op_level"
    assert config.search_space.gpu_budget == 4
    assert config.goal.target == "pareto"
    assert config.goal.pareto_objectives == ["throughput", "ttft"]
    assert config.sweep.algorithm == "bayesian"
    assert config.sweep.seed == 99
    assert config.sweep.max_rounds == 4
    assert config.sweep.max_trials == request.max_evaluations
    assert len(configured.configs) == 1
    assert configured.model_dump()["planning_search_options"] == {
        "search_space": {
            "agg_block_size": [16, 64],
            "database_mode": "HYBRID",
            "estimation_mode": "op_level",
        },
        "goal": {"target": "pareto", "pareto_objectives": ["throughput", "ttft"]},
        "sweep": {"algorithm": "bayesian", "seed": 99, "max_rounds": 4},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("options", ['{"search_space":{"gpu_budget":128}}', '{"sweep":{"algorithm":"unknown"}}'])
async def test_planning_policy_rejects_invalid_options_without_searching(monkeypatch, options):
    captured = sweep_stub(monkeypatch)
    monkeypatch.setenv(service.PLANNING_SEARCH_ENV, options)
    with pytest.raises(service.AICPlanningPolicyError, match=service.PLANNING_SEARCH_ENV):
        await service.search(service.AICRequest(model_name="model", aic_system_name="system"), for_planning=True)
    assert not captured


@pytest.mark.parametrize("elapsed", [60.0, 61.0])
@pytest.mark.parametrize("feasible", [True, False])
def test_search_stops_at_wall_budget_and_keeps_completed_predictions(monkeypatch, elapsed, feasible):
    from aisim.sweeper import Sweeper

    sweep_stub(monkeypatch)
    run = Sweeper.run
    clock = [100.0]
    monkeypatch.setattr(service, "monotonic", lambda: clock[0])

    def bounded_run(sweeper, config, *, on_candidate, **kwargs):
        record = run(sweeper, config, **kwargs).candidates[0]
        if not feasible:
            record.status = "infeasible"
        clock[0] += elapsed
        on_candidate(record)
        pytest.fail("Search must stop after the wall budget rather than starting another candidate")

    monkeypatch.setattr(Sweeper, "run", bounded_run)
    if not feasible:
        with pytest.raises(service.AICError, match="wall-clock budget was exhausted"):
            service.search_sync(service.AICRequest(model_name="model", aic_system_name="system"))
        return
    result = service.search_sync(service.AICRequest(model_name="model", aic_system_name="system"))

    assert result.evaluated_candidates == 1
    assert result.configs[0]["num_total_gpus"] == 4
    assert not result.search_complete
    assert any("wall-clock budget" in warning for warning in result.warnings)


def test_search_rejects_closest_recommendation_that_exceeds_slo(monkeypatch):
    sweep_stub(monkeypatch, mean_tpot_ms=50)
    with pytest.raises(service.AICError, match="no complete configuration meeting the TTFT/TPOT"):
        service.search_sync(
            service.AICRequest(
                model_name="model",
                aic_system_name="system",
                gpu_count=4,
                target_concurrency=10,
            )
        )


def test_search_rejects_recommendation_above_capacity(monkeypatch):
    sweep_stub(monkeypatch, used_gpus=6)
    with pytest.raises(service.AICError, match="4-GPU budget"):
        service.search_sync(
            service.AICRequest(
                model_name="Qwen/Qwen3-8B",
                aic_system_name="test-system",
                gpu_count=4,
                target_request_rate=10,
            )
        )


def sweep_stub(monkeypatch, *, used_gpus=4, topology=None, status="feasible", **metrics):
    from aisim.sweeper import Sweeper

    captured = []

    def sweep(sweeper, config, **kwargs):
        captured.append(config)
        return SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    status=status,
                    used_gpus=used_gpus,
                    config=topology or {"deployment_mode": "agg", "tp": 2, "replicas": 2},
                    metrics={
                        "mean_ttft_ms": 100,
                        "mean_tpot_ms": 10,
                        "output_throughput_tok_s": 200,
                        "num_requests": config.workload.request_count,
                        "completed_requests": config.workload.request_count,
                        "duration_ms": 5000,
                        "num_ttft_samples": 32,
                        "num_tpot_samples": 32,
                        **metrics,
                    },
                )
            ]
        )

    monkeypatch.setattr(Sweeper, "run", sweep)
    return captured


def test_replay_applies_virtual_time_cutoff_to_partial_report(monkeypatch):
    captured = replay_stub(
        monkeypatch,
        num_requests=1,
        completed_requests=0,
        duration_ms=0,
        num_ttft_samples=0,
        num_tpot_samples=0,
        output_throughput_tok_s=0,
    )
    result = service.estimate_sync(
        estimate_request(
            model_name="example/model",
            scenario="inference_scheduling",
            gpu_count=1,
            num_requests=4,
            max_virtual_time_s=0.001,
        )
    )
    assert captured[0].workload["max_sim_time_ms"] == 1.0
    assert result["replay_metrics"]["num_requests"] == 1
    assert result["replay_metrics"]["completed_requests"] == 0
    assert result["ttft_ms"] is None
    assert result["tpot_ms"] is None
    assert result["throughput_tokens_per_sec"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"mean_ttft_ms": float("inf")},
        {"completed_requests": 31},
        {"num_ttft_samples": 0},
        {"duration_ms": 0},
        {"status": "failed"},
        {"topology": {"deployment_mode": "agg", "tp": 1, "replicas": 1, "attention_dp": 4}},
    ],
)
def test_recommend_rejects_unverifiable_candidates(monkeypatch, changes):
    sweep_stub(monkeypatch, **changes)
    with pytest.raises(service.AICError, match="bounded search"):
        service.search_sync(service.AICRequest(model_name="model", aic_system_name="system"))


def test_dual_tool_search_pins_aggregated_grid(monkeypatch):
    captured = sweep_stub(monkeypatch, topology={"deployment_mode": "agg", "tp": 4, "replicas": 1})
    request = service.AICRequest(model_name="model", aic_system_name="system", gpu_count=4)
    response = service.search_sync(request, topology_grid=([2, 1], [2, 1]))
    assert response.configs == []
    assert response.search_complete
    assert captured[0].search_space.deployment_mode == ["agg"]
    assert captured[0].goal.sla.itl_ms == 30
    assert [(shape["tp"], shape["replicas"]) for shape in captured[0].search_space.parallel_configs] == [
        (1, 1),
        (1, 2),
        (2, 1),
        (2, 2),
    ]


def test_recommend_capacity_uses_native_e2e_and_discrete_load_domain(monkeypatch):
    captured = sweep_stub(
        monkeypatch,
        used_gpus=2,
        topology={"deployment_mode": "agg", "tp": 2, "replicas": 1, "traffic_load": 64},
        mean_e2e_latency_ms=200,
        num_e2e_latency_samples=128,
    )
    request = service.AICRequest(model_name="model", aic_system_name="system")
    response = service.search_sync(
        request,
        search_space={"deployment_mode": ["agg"], "parallel_configs": [{"tp": 2}]},
        load_domain=("concurrency", [32, 64]),
        e2e_target_ms=250,
    )
    (config,) = captured
    assert config.goal.sla.e2e_ms == 250
    assert config.goal.sla.ttft_ms is config.goal.sla.itl_ms is None
    assert config.workload.load_search_field == "concurrency"
    assert config.workload.load_choices == [32, 64]
    assert config.workload.request_count == 128
    assert response.configs[0]["load"] == 64
    assert response.configs[0]["e2e_ms"] == 200


def test_recommend_preserves_pd_worker_allocation(monkeypatch):
    sweep_stub(
        monkeypatch,
        used_gpus=5,
        topology={
            "deployment_mode": "disagg",
            "prefill_tp": 1,
            "prefill_replicas": 2,
            "decode_tp": 1,
            "decode_replicas": 3,
        },
    )
    result = service.search_sync(service.AICRequest(model_name="model", aic_system_name="system"))
    assert result.configs[0]["prefill_replicas"] == 2
    assert result.configs[0]["decode_replicas"] == 3
    assert result.configs[0]["throughput_tokens_per_sec"] == 200


def test_recommend_rejects_fractional_concurrency(monkeypatch):
    sweep_stub(monkeypatch)
    with pytest.raises(service.AICError, match="integer concurrency"):
        service.search_sync(
            service.AICRequest(
                model_name="model",
                aic_system_name="system",
                target_concurrency=1.5,
            )
        )


def test_estimate_rejects_a_different_aggregated_topology(monkeypatch):
    from aisim.runner import EngineReplayRunner

    def fail(*args, **kwargs):
        raise RuntimeError("replay unavailable")

    monkeypatch.setattr(EngineReplayRunner, "run", fail)
    with pytest.raises(service.AICError, match="replay unavailable"):
        service.estimate_sync(
            estimate_request(
                scenario="inference_scheduling",
                model_name="Qwen/Qwen3-8B",
                gpu_count=4,
                tp=2,
                replicas=2,
                ttft_target_ms=200,
            )
        )


def test_estimate_passes_exact_aggregated_topology_and_workload(monkeypatch):
    captured = replay_stub(monkeypatch)
    result = service.estimate_sync(
        estimate_request(
            scenario="inference_scheduling",
            model_name="Qwen/Qwen3-8B",
            gpu_count=4,
            tp=2,
            replicas=2,
            mean_input_tokens=4096,
            mean_output_tokens=256,
            ttft_target_ms=200,
        )
    )

    assert result["ttft_ms"] == 100
    assert result["num_total_gpus"] == 4
    assert captured[0].backend_deployment.num_workers == 2
    assert captured[0].backend_deployment.agg_engine_args["tensor_parallel_size"] == 2
    assert captured[0].workload["isl"] == 4096


def test_estimate_rejects_inconsistent_gpu_count(monkeypatch):
    with pytest.raises(service.AICError, match="requires 4 GPUs"):
        service.estimate_sync(
            estimate_request(
                scenario="inference_scheduling",
                model_name="Qwen/Qwen3-8B",
                gpu_count=8,
                tp=2,
                replicas=2,
            )
        )


def test_estimate_rejects_pipeline_parallelism_for_non_vllm():
    with pytest.raises(service.AICError, match="require vLLM replay"):
        service.estimate_sync(
            estimate_request(
                scenario="inference_scheduling",
                model_name="Qwen/Qwen3-8B",
                aic_backend_name="sglang",
                gpu_count=4,
                tp=2,
                pp=2,
            )
        )


def test_estimate_rejects_a_different_disaggregated_worker_allocation(monkeypatch):
    replay_stub(monkeypatch, completed_requests=31)
    with pytest.raises(service.AICError, match="complete every"):
        service.estimate_sync(
            estimate_request(
                scenario="pd_disaggregation",
                model_name="Qwen/Qwen3-8B",
                gpu_count=3,
                prefill_tp=2,
                prefill_replicas=1,
                decode_tp=1,
                decode_replicas=1,
                ttft_target_ms=200,
            )
        )


def test_estimate_accepts_matching_disaggregated_topology(monkeypatch):
    captured = replay_stub(monkeypatch)
    result = service.estimate_sync(
        estimate_request(
            scenario="pd_disaggregation",
            model_name="Qwen/Qwen3-8B",
            gpu_count=4,
            prefill_tp=2,
            prefill_replicas=1,
            decode_tp=1,
            decode_replicas=2,
            ttft_target_ms=200,
        )
    )

    assert result["tpot_ms"] == 10
    deployment = captured[0].backend_deployment
    assert deployment.prefill_engine_args["tensor_parallel_size"] == 2
    assert deployment.decode_engine_args["tensor_parallel_size"] == 1
    assert deployment.num_prefill_workers == 1
    assert deployment.num_decode_workers == 2
    assert result["num_total_gpus"] == 4


def test_estimate_without_targets_uses_replay_with_fixed_lengths(monkeypatch):
    captured = replay_stub(monkeypatch)
    result = service.estimate_sync(
        estimate_request(
            scenario="inference_scheduling",
            model_name="Qwen/Qwen3-0.6B",
            gpu_count=1,
            tp=1,
            replicas=1,
            mean_input_tokens=1024,
            mean_output_tokens=256,
        )
    )

    assert result["ttft_ms"] == 100
    assert result["throughput_tokens_per_sec"] == 200
    assert captured[0].workload["isl"] == 1024
    assert captured[0].workload["osl"] == 256
    assert captured[0].workload["random_range_ratio"] == 1.0


def test_estimate_rejects_zero_latency_samples(monkeypatch):
    replay_stub(monkeypatch, num_ttft_samples=0)
    with pytest.raises(service.AICError, match="num_ttft_samples"):
        service.estimate_sync(
            estimate_request(
                scenario="pd_disaggregation",
                model_name="Qwen/Qwen3-0.6B",
                gpu_count=2,
                prefill_tp=1,
                prefill_replicas=1,
                decode_tp=1,
                decode_replicas=1,
            )
        )


def test_estimate_without_targets_replays_disaggregation(monkeypatch):
    captured = replay_stub(monkeypatch)
    result = service.estimate_sync(
        estimate_request(
            scenario="pd_disaggregation",
            model_name="Qwen/Qwen3-0.6B",
            gpu_count=7,
            prefill_tp=1,
            prefill_replicas=2,
            decode_tp=1,
            decode_replicas=3,
            mean_input_tokens=1024,
            mean_output_tokens=256,
            engine_settings={"max_num_seqs": 8, "enable_chunked_prefill": True, "cp_size": 2},
            role_engine_settings={"decode": {"max_num_seqs": 16, "cp_size": 1}},
        )
    )

    assert result["throughput_tokens_per_sec"] == 200
    assert result["prefill_replicas"] == 2
    assert result["decode_replicas"] == 3
    assert captured[0].backend_deployment.num_prefill_workers == 2
    assert captured[0].backend_deployment.num_decode_workers == 3
    assert captured[0].backend_deployment.prefill_engine_args["max_num_seqs"] == 8
    assert captured[0].backend_deployment.prefill_engine_args["aic_cp_size"] == 2
    assert captured[0].backend_deployment.decode_engine_args["max_num_seqs"] == 16
    assert "enable_chunked_prefill" not in captured[0].backend_deployment.decode_engine_args
    assert captured[0].workload["isl"] == 1024 and captured[0].workload["osl"] == 256


def test_estimate_reports_measured_multi_replica_throughput(monkeypatch):
    replay_stub(monkeypatch)
    result = service.estimate_sync(
        estimate_request(
            scenario="inference_scheduling",
            model_name="Qwen/Qwen3-0.6B",
            gpu_count=2,
            tp=1,
            replicas=2,
        )
    )

    assert result["replicas"] == 2
    assert result["throughput_tokens_per_sec"] == 200


def replay_stub(monkeypatch, **changes):
    from aisim.runner import EngineReplayRunner

    captured = []

    def replay(runner, spec, **kwargs):
        captured.append(spec)
        return SimpleNamespace(
            metrics={
                "mean_ttft_ms": 100,
                "mean_tpot_ms": 10,
                "output_throughput_tok_s": 200,
                "num_requests": 32,
                "completed_requests": 32,
                "duration_ms": 5000,
                "num_ttft_samples": 32,
                "num_tpot_samples": 32,
                **changes,
            }
        )

    monkeypatch.setattr(EngineReplayRunner, "run", replay)
    return captured


@pytest.mark.parametrize("load", [{"target_concurrency": 4}, {"target_request_rate": 2.0}, {}])
def test_replay_honors_explicit_load_and_request_count(monkeypatch, load):
    from aisim.runner import _materialize_requests

    captured = replay_stub(monkeypatch, num_requests=8, completed_requests=8)
    service.estimate_sync(
        estimate_request(
            model_name="example/model",
            scenario="inference_scheduling",
            gpu_count=1,
            num_requests=8,
            **load,
        )
    )
    spec = captured[0]
    requests, concurrency = _materialize_requests(spec, 512)
    assert len(requests) == 8
    assert "source_type" not in spec.workload
    if "target_concurrency" in load:
        assert concurrency == 4
    elif "target_request_rate" in load:
        assert concurrency is None
        assert spec.workload["request_rate"] == 2.0
    else:
        assert concurrency == 10


@pytest.mark.parametrize(
    "changes",
    [
        {"mean_ttft_ms": float("nan")},
        {"mean_tpot_ms": -1},
        {"duration_ms": 0},
        {"num_requests": 31},
        {"num_tpot_samples": 0},
    ],
)
def test_replay_rejects_invalid_report(monkeypatch, changes):
    replay_stub(monkeypatch, **changes)
    with pytest.raises(service.AICError):
        service.estimate_sync(
            estimate_request(
                model_name="example/model",
                scenario="inference_scheduling",
                gpu_count=1,
            )
        )


def test_check_support_uses_sdk_without_legacy_cli(monkeypatch):
    captured = []

    def fake_check_support(model, system, backend, *, architecture=None):
        captured.append((model, system, backend, architecture))
        return SimpleNamespace(agg_supported=True, disagg_supported=False)

    monkeypatch.setattr(
        service,
        "_support_sdk",
        lambda: (fake_check_support, lambda _model: {"architecture": "Qwen3ForCausalLM"}),
    )
    response = service.check_support_sync(
        service.AICRequest(
            model_name="Qwen/Qwen3-32B",
            aic_system_name="h200_sxm",
            aic_backend_name="vLLM",
            gpu_count=8,
        )
    )
    assert captured == [("Qwen/Qwen3-32B", "h200_sxm", "vllm", "Qwen3ForCausalLM")]
    assert response.supported is True
    assert response.agg_supported is True
    assert response.disagg_supported is False
