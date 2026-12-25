from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from llm_d_lens.agentic.estimate_bridge import (
    build_blis_estimate_request,
    recommend_via_estimate_service,
    resolve_estimate_hardware,
)
from llm_d_lens.agentic.facts import PlanningEvidence, ResolvedPlanningFacts
from llm_d_lens.agentic.models import AgenticDeploymentCreateRequest
from llm_d_lens.agentic.planner import PlannedCandidate, PlanningFacts, WorkloadProfile
from llm_d_lens.agentic.public_benchmark_record.case_retrieval import CaseEvidenceBundle
from llm_d_lens.agentic.service import AgenticDeploymentService
from llm_d_lens.configuration.plan_models import DeploymentRequirements
from llm_d_lens.estimate_tools.models import (
    BatchResult,
    Candidate,
    Configuration,
    EffectiveConfiguration,
    Evaluation,
    Hardware,
    Metric,
    Model,
    RecommendationResult,
    Role,
    SearchOutcome,
)


def _metric(name: str, value: float, unit: str = "ms", statistic: str = "mean") -> Metric:
    return Metric(
        name=name,
        value=value,
        unit=unit,
        statistic=statistic,
        formula=name,
        population="completed_requests",
        window="simulated",
    )


def _resolved(free_gpus: int = 4) -> ResolvedPlanningFacts:
    facts = PlanningFacts(
        model_weight_gib=16.0,
        vram_per_gpu_gib=80.0,
        free_gpu_count=free_gpus,
        context_length=8192,
        ttft_slo_ms=1500.0,
        tpot_slo_ms=25.0,
        workload_profile=WorkloadProfile(
            mean_input_tokens=1024,
            mean_output_tokens=256,
            concurrency=8,
            shared_prefix_ratio=0.25,
        ),
    )
    return ResolvedPlanningFacts(
        facts=facts,
        cluster_snapshot={
            "hardware": {
                "accelerators": [
                    {
                        "id": "nvidia",
                        "gpuCount": free_gpus,
                        "models": ["NVIDIA-H100-80GB-HBM3"],
                    }
                ]
            }
        },
        evidence=[],
        trace=[],
    )


def _request(*, forbidden_features: list[str] | None = None) -> AgenticDeploymentCreateRequest:
    return AgenticDeploymentCreateRequest(
        deployment_name="test-qwen3-8b",
        cluster_session_id="12345678-1234-5678-1234-567812345678",
        replicas=1,
        tensor_parallel_size=1,
        storage_volume_id="vol-1",
        model="Qwen/Qwen3-8B",
        planning_mode="manual",
        planning_facts=PlanningFacts(model_weight_gib=16.0, vram_per_gpu_gib=80.0, free_gpu_count=4),
        requirements=DeploymentRequirements(
            model="Qwen/Qwen3-8B",
            cluster_id="cluster-a",
            objective="balanced",
            forbidden_features=forbidden_features or ["external_kv_cache", "prefix_routing"],
            workload={"inputTokens": 1024, "outputTokens": 256, "concurrency": 8},
        ),
    )


def test_recommend_via_estimate_service_runs_agg_with_cross_eval_and_disagg(monkeypatch):
    seen_requests = []
    hw = Hardware(profile_id="nvidia", model="NVIDIA-H100-80GB-HBM3", nodes=1, devices_per_node=4)
    model = Model(name="Qwen/Qwen3-8B")

    async def fake_recommend(req):
        seen_requests.append(req)
        if req.configuration.mode == "agg":
            cfg = EffectiveConfiguration(
                model=model,
                hardware=hw,
                configuration=Configuration(mode="agg", engine="vllm", roles=[Role(role="colocated", tp=2, replicas=2)]),
            )
            aisim_ev = Evaluation(
                tool="aisimulate",
                strategy="native_recommendation",
                configuration_fingerprint=cfg.fingerprint,
                status="succeeded",
                metrics=[
                    _metric("ttft_ms", 120.0),
                    _metric("tpot_ms", 12.0),
                    _metric("throughput_tokens_per_sec", 450.0, unit="token/s", statistic="rate"),
                ],
            )
            blis_ev = Evaluation(
                tool="blis",
                strategy="exact",
                configuration_fingerprint=cfg.fingerprint,
                status="succeeded",
                metrics=[_metric("ttft_ms", 130.0)],
            )
            return RecommendationResult(
                outcome="succeeded",
                searches=[SearchOutcome(tool="aisimulate", status="succeeded", search_complete=True)],
                candidates=[Candidate(effective_configuration=cfg, generated_by=["aisimulate"], evaluations=[aisim_ev, blis_ev])],
                search_complete=True,
            )
        cfg = EffectiveConfiguration(
            model=model,
            hardware=hw,
            configuration=Configuration(
                mode="disagg",
                engine="vllm",
                roles=[Role(role="prefill", tp=1, replicas=2), Role(role="decode", tp=1, replicas=2)],
            ),
        )
        aisim_ev = Evaluation(
            tool="aisimulate",
            strategy="native_recommendation",
            configuration_fingerprint=cfg.fingerprint,
            status="succeeded",
            metrics=[
                _metric("ttft_ms", 90.0),
                _metric("tpot_ms", 15.0),
                _metric("throughput_tokens_per_sec", 400.0, unit="token/s", statistic="rate"),
            ],
        )
        return RecommendationResult(
            outcome="partial",
            searches=[SearchOutcome(tool="aisimulate", status="succeeded", search_complete=True)],
            candidates=[Candidate(effective_configuration=cfg, generated_by=["aisimulate"], evaluations=[aisim_ev])],
            search_complete=False,
        )

    monkeypatch.setattr(
        "llm_d_lens.agentic.estimate_bridge.default_estimator",
        lambda: SimpleNamespace(recommend=fake_recommend),
    )

    specs, predictions, evidence = asyncio.run(recommend_via_estimate_service(_request(), _resolved()))

    assert [req.configuration.mode for req in seen_requests] == ["agg", "disagg"]
    assert seen_requests[0].budget.cross_evaluations == 3
    assert seen_requests[1].budget.cross_evaluations == 3
    assert len(specs) == 2
    assert specs[0]["provider_ref"] == "optimized-baseline"
    assert specs[0]["has_blis"] is True
    assert specs[1]["provider_ref"] == "pd-disaggregation"
    assert len(predictions) == 2
    assert any(ev.id == "estimate-recommend:agg" and ev.status == "available" for ev in evidence)
    assert any(ev.id.startswith("estimate:blis:") and ev.status == "succeeded" for ev in evidence)


def test_build_blis_estimate_request_maps_pd_and_cpu_offload():
    candidate = PlannedCandidate(
        id="pd-offload",
        provider_ref="pd-disaggregation",
        replicas=2,
        tensor_parallel_size=1,
        prefill_replicas=1,
        prefill_tensor_parallel_size=2,
        native_cpu_cache_gib=4.0,
        max_model_len=8192,
        gpu_memory_utilization=0.9,
        required_gpus=4,
        deployable=True,
    )
    req = build_blis_estimate_request("Qwen/Qwen3-8B", candidate, _resolved(free_gpus=4))
    assert req is not None
    assert req.tools == ["blis"]
    assert req.configuration.mode == "disagg"
    assert [(r.role, r.tp, r.replicas) for r in req.configuration.roles] == [
        ("decode", 1, 2),
        ("prefill", 2, 1),
    ]
    assert req.configuration.offload is not None
    assert req.configuration.offload.tiers[0].bytes == 4 * (1024**3)


def test_agentic_create_runs_estimate_recommend_and_single_point_blis_verification(monkeypatch):
    resolved = _resolved(free_gpus=4)
    hw = Hardware(profile_id="nvidia", model="NVIDIA-H100-80GB-HBM3", nodes=1, devices_per_node=4)
    model = Model(name="Qwen/Qwen3-8B")

    async def fake_resolve(*_args, **_kwargs):
        return resolved

    async def fake_recommend(req):
        cfg = EffectiveConfiguration(
            model=model,
            hardware=hw,
            configuration=Configuration(mode="agg", engine="vllm", roles=[Role(role="colocated", tp=2, replicas=2)]),
        )
        aisim_ev = Evaluation(
            tool="aisimulate",
            strategy="native_recommendation",
            configuration_fingerprint=cfg.fingerprint,
            status="succeeded",
            metrics=[
                _metric("ttft_ms", 120.0),
                _metric("tpot_ms", 12.0),
                _metric("throughput_tokens_per_sec", 450.0, unit="token/s", statistic="rate"),
            ],
        )
        return RecommendationResult(
            outcome="partial",
            searches=[SearchOutcome(tool="aisimulate", status="succeeded", search_complete=True)],
            candidates=[Candidate(effective_configuration=cfg, generated_by=["aisimulate"], evaluations=[aisim_ev])],
            search_complete=False,
        )

    estimate_calls = []

    async def fake_estimate(req):
        estimate_calls.append(req)
        cfg = EffectiveConfiguration(model=req.model, hardware=req.hardware, configuration=req.configuration)
        ev = Evaluation(
            tool="blis",
            strategy="exact",
            configuration_fingerprint=cfg.fingerprint,
            status="succeeded",
            metrics=[_metric("ttft_ms", 135.0)],
        )
        return BatchResult(
            outcome="succeeded",
            evaluations=[ev],
        )

    monkeypatch.setattr(
        "llm_d_lens.agentic.service.require_active_session",
        lambda session_id: SimpleNamespace(id=session_id, server_id="cluster-a"),
    )
    monkeypatch.setattr("llm_d_lens.agentic.service.resolve_planning_facts", fake_resolve)
    monkeypatch.setattr("llm_d_lens.agentic.service.OpenAICompatiblePlanner.from_provider_id", lambda _id: None)
    monkeypatch.setattr(
        "llm_d_lens.agentic.estimate_bridge.default_estimator",
        lambda: SimpleNamespace(recommend=fake_recommend, estimate=fake_estimate),
    )

    service = AgenticDeploymentService()
    monkeypatch.setattr(service, "_validate_model_cache", lambda *_args, **_kwargs: asyncio.sleep(0))

    async def fake_retrieval(_server_id, _model, facts, _principal, _on_progress, **_kwargs):
        return (
            facts,
            PlanningEvidence(id="public-rag", source="public-rag", status="unavailable", details={"message": "none"}),
            SimpleNamespace(records=[]),
            CaseEvidenceBundle(),
        )

    monkeypatch.setattr(service, "_retrieval_context", fake_retrieval)

    req = _request(forbidden_features=["pd_disaggregation", "external_kv_cache", "prefix_routing"])
    run = asyncio.run(service.create(req))

    assert run.recommendation_source == "non_joint_search"
    # Since recommend didn't return a BLIS evaluation, single-point BLIS verification ran via EstimateService.estimate.
    assert len(estimate_calls) == 1
    assert estimate_calls[0].tools == ["blis"]
    assert any(ev.id.startswith("estimate:blis:") and ev.status == "succeeded" for ev in run.planning_evidence)
    assert any(ev_id.startswith("estimate:blis:") for ev_id in run.decision_evidence_ids)


def test_resolve_estimate_hardware_falls_back_to_aic_system_for_multi_entry_or_alias_models():
    base = _resolved(free_gpus=4)
    multi_entry = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [
                        {"id": "intel-xpu", "gpuCount": 2, "models": ["Intel Arc Pro B60"]},
                        {"id": "intel-xpu", "gpuCount": 2, "models": ["b60"]},
                    ]
                }
            }
        }
    )
    hw_multi = resolve_estimate_hardware(multi_entry)
    assert hw_multi is not None
    assert hw_multi.profile_id == "intel-xpu"
    assert hw_multi.model == "b60"
    assert hw_multi.devices_per_node == 4

    single_alias = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [
                        {"id": "intel-xpu", "gpuCount": 4, "models": ["Intel Arc Pro B60", "b60"]},
                    ]
                }
            }
        }
    )
    hw_alias = resolve_estimate_hardware(single_alias)
    assert hw_alias is not None
    assert hw_alias.profile_id == "intel-xpu"
    assert hw_alias.model == "b60"


def test_resolve_estimate_hardware_returns_none_when_system_ambiguous_or_missing():
    base = _resolved(free_gpus=4)
    empty_models = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [{"id": "intel-xpu", "gpuCount": 4, "models": []}],
                }
            }
        }
    )
    assert resolve_estimate_hardware(empty_models) is None

    mixed_systems = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [
                        {"id": "nvidia", "gpuCount": 2, "models": ["NVIDIA-H100-80GB-HBM3"]},
                        {"id": "intel-xpu", "gpuCount": 2, "models": ["b60"]},
                    ]
                }
            }
        }
    )
    assert resolve_estimate_hardware(mixed_systems) is None


def test_recommend_via_estimate_service_passes_joint_offload_and_prefix_routing(monkeypatch):
    seen_requests = []
    hw = Hardware(profile_id="nvidia", model="NVIDIA-H100-80GB-HBM3", nodes=1, devices_per_node=4)
    model = Model(name="Qwen/Qwen3-8B")

    async def fake_recommend(req):
        seen_requests.append(req)
        cfg = EffectiveConfiguration(
            model=model,
            hardware=hw,
            configuration=Configuration(
                mode="agg",
                engine="vllm",
                roles=[Role(role="colocated", tp=2, replicas=2)],
                offload=req.space.offloads[-1] if req.space.offloads else None,
                engine_settings={"enable_prefix_caching": True} if True in req.space.prefix_routing else {},
            ),
        )
        blis_ev = Evaluation(
            tool="blis",
            strategy="managed_sweep",
            configuration_fingerprint=cfg.fingerprint,
            status="succeeded",
            metrics=[_metric("ttft_ms", 110.0)],
        )
        return RecommendationResult(
            outcome="succeeded",
            searches=[SearchOutcome(tool="blis", status="succeeded", search_complete=True)],
            candidates=[Candidate(effective_configuration=cfg, generated_by=["blis"], evaluations=[blis_ev])],
            search_complete=True,
        )

    monkeypatch.setattr(
        "llm_d_lens.agentic.estimate_bridge.default_estimator",
        lambda: SimpleNamespace(recommend=fake_recommend),
    )
    resolved = _resolved(free_gpus=4)
    resolved = resolved.model_copy(update={"facts": replace(resolved.facts, cpu_buffer_gib=64.0)})
    specs, _, evidence = asyncio.run(
        recommend_via_estimate_service(
            _request(forbidden_features=["pd_disaggregation"]),
            resolved,
            allow_cpu_offload=True,
            allow_prefix_routing=True,
        )
    )
    assert len(seen_requests) == 1
    assert seen_requests[0].space.prefix_routing == [False, True]
    assert len(seen_requests[0].space.offloads) >= 2
    assert seen_requests[0].budget.cross_evaluations == 3
    assert specs[0]["native_cpu_cache_gib"] == 8.0
    assert specs[0]["prefix_routing"] is True
    assert any(item.id.startswith("estimate:blis:") and item.status == "succeeded" for item in evidence)


def test_agentic_create_skips_redundant_blis_estimate_when_recommend_cross_evaluated(monkeypatch):
    resolved = _resolved(free_gpus=4)
    hw = Hardware(profile_id="nvidia", model="NVIDIA-H100-80GB-HBM3", nodes=1, devices_per_node=4)
    model = Model(name="Qwen/Qwen3-8B")

    async def fake_resolve(*_args, **_kwargs):
        return resolved

    async def fake_recommend(req):
        cfg = EffectiveConfiguration(
            model=model,
            hardware=hw,
            configuration=Configuration(mode="agg", engine="vllm", roles=[Role(role="colocated", tp=2, replicas=2)]),
        )
        aisim_ev = Evaluation(
            tool="aisimulate",
            strategy="native_recommendation",
            configuration_fingerprint=cfg.fingerprint,
            status="succeeded",
            metrics=[
                _metric("ttft_ms", 120.0),
                _metric("tpot_ms", 12.0),
                _metric("throughput_tokens_per_sec", 450.0, unit="token/s", statistic="rate"),
            ],
        )
        blis_ev = Evaluation(
            tool="blis",
            strategy="exact",
            configuration_fingerprint=cfg.fingerprint,
            status="succeeded",
            metrics=[_metric("ttft_ms", 128.0)],
        )
        return RecommendationResult(
            outcome="succeeded",
            searches=[SearchOutcome(tool="aisimulate", status="succeeded", search_complete=True)],
            candidates=[
                Candidate(effective_configuration=cfg, generated_by=["aisimulate"], evaluations=[aisim_ev, blis_ev])
            ],
            search_complete=True,
        )

    estimate_calls = []

    async def fake_estimate(req):
        estimate_calls.append(req)
        raise AssertionError("Should not re-run BLIS estimate when recommend already cross-evaluated")

    monkeypatch.setattr(
        "llm_d_lens.agentic.service.require_active_session",
        lambda session_id: SimpleNamespace(id=session_id, server_id="cluster-a"),
    )
    monkeypatch.setattr("llm_d_lens.agentic.service.resolve_planning_facts", fake_resolve)
    monkeypatch.setattr("llm_d_lens.agentic.service.OpenAICompatiblePlanner.from_provider_id", lambda _id: None)
    monkeypatch.setattr(
        "llm_d_lens.agentic.estimate_bridge.default_estimator",
        lambda: SimpleNamespace(recommend=fake_recommend, estimate=fake_estimate),
    )

    service = AgenticDeploymentService()
    monkeypatch.setattr(service, "_validate_model_cache", lambda *_args, **_kwargs: asyncio.sleep(0))

    async def fake_retrieval(_server_id, _model, facts, _principal, _on_progress, **_kwargs):
        return (
            facts,
            PlanningEvidence(id="public-rag", source="public-rag", status="unavailable", details={"message": "none"}),
            SimpleNamespace(records=[]),
            CaseEvidenceBundle(),
        )

    monkeypatch.setattr(service, "_retrieval_context", fake_retrieval)

    req = _request(forbidden_features=["pd_disaggregation", "external_kv_cache", "prefix_routing"])
    run = asyncio.run(service.create(req))

    assert run.recommendation_source == "non_joint_search"
    assert estimate_calls == []
    assert any(ev.id.startswith("estimate:blis:") and ev.status == "succeeded" for ev in run.planning_evidence)
    assert any(ev_id.startswith("estimate:blis:") for ev_id in run.decision_evidence_ids)


def test_resolve_estimate_hardware_falls_back_to_aic_system_for_multi_entry_or_alias_models():
    base = _resolved(free_gpus=4)
    multi_entry = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [
                        {"id": "intel-xpu", "gpuCount": 2, "models": ["Intel Arc Pro B60"]},
                        {"id": "intel-xpu", "gpuCount": 2, "models": ["b60"]},
                    ]
                }
            }
        }
    )
    hw_multi = resolve_estimate_hardware(multi_entry)
    assert hw_multi is not None
    assert hw_multi.profile_id == "intel-xpu"
    assert hw_multi.model == "b60"
    assert hw_multi.devices_per_node == 4

    single_alias = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [
                        {"id": "intel-xpu", "gpuCount": 4, "models": ["Intel Arc Pro B60", "b60"]},
                    ]
                }
            }
        }
    )
    hw_alias = resolve_estimate_hardware(single_alias)
    assert hw_alias is not None
    assert hw_alias.profile_id == "intel-xpu"
    assert hw_alias.model == "b60"


def test_resolve_estimate_hardware_returns_none_when_system_ambiguous_or_missing():
    base = _resolved(free_gpus=4)
    empty_models = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [{"id": "intel-xpu", "gpuCount": 4, "models": []}],
                }
            }
        }
    )
    assert resolve_estimate_hardware(empty_models) is None

    mixed_systems = base.model_copy(
        update={
            "cluster_snapshot": {
                "hardware": {
                    "accelerators": [
                        {"id": "nvidia", "gpuCount": 2, "models": ["NVIDIA-H100-80GB-HBM3"]},
                        {"id": "intel-xpu", "gpuCount": 2, "models": ["b60"]},
                    ]
                }
            }
        }
    )
    assert resolve_estimate_hardware(mixed_systems) is None


def test_recommend_via_estimate_service_passes_joint_offload_and_prefix_routing(monkeypatch):
    seen_requests = []
    hw = Hardware(profile_id="nvidia", model="NVIDIA-H100-80GB-HBM3", nodes=1, devices_per_node=4)
    model = Model(name="Qwen/Qwen3-8B")

    async def fake_recommend(req):
        seen_requests.append(req)
        cfg = EffectiveConfiguration(
            model=model,
            hardware=hw,
            configuration=Configuration(
                mode="agg",
                engine="vllm",
                roles=[Role(role="colocated", tp=2, replicas=2)],
                offload=req.space.offloads[-1] if req.space.offloads else None,
                engine_settings={"enable_prefix_caching": True} if True in req.space.prefix_routing else {},
            ),
        )
        blis_ev = Evaluation(
            tool="blis",
            strategy="managed_sweep",
            configuration_fingerprint=cfg.fingerprint,
            status="succeeded",
            metrics=[_metric("ttft_ms", 110.0)],
        )
        return RecommendationResult(
            outcome="succeeded",
            searches=[SearchOutcome(tool="blis", status="succeeded", search_complete=True)],
            candidates=[Candidate(effective_configuration=cfg, generated_by=["blis"], evaluations=[blis_ev])],
            search_complete=True,
        )

    monkeypatch.setattr(
        "llm_d_lens.agentic.estimate_bridge.default_estimator",
        lambda: SimpleNamespace(recommend=fake_recommend),
    )
    resolved = _resolved(free_gpus=4)
    resolved = resolved.model_copy(update={"facts": replace(resolved.facts, cpu_buffer_gib=64.0)})
    specs, _, evidence = asyncio.run(
        recommend_via_estimate_service(
            _request(forbidden_features=["pd_disaggregation"]),
            resolved,
            allow_cpu_offload=True,
            allow_prefix_routing=True,
        )
    )
    assert len(seen_requests) == 1
    assert seen_requests[0].space.prefix_routing == [False, True]
    assert len(seen_requests[0].space.offloads) >= 2
    assert seen_requests[0].budget.cross_evaluations == 3
    assert specs[0]["native_cpu_cache_gib"] == 8.0
    assert specs[0]["prefix_routing"] is True
    assert any(item.id.startswith("estimate:blis:") and item.status == "succeeded" for item in evidence)


def test_build_recommendation_request_scales_budget_with_valid_grid():
    from llm_d_lens.agentic.estimate_bridge import build_recommendation_request
    from llm_d_lens.estimate_tools.models import KVOffload, KVOffloadTier

    resolved = _resolved(free_gpus=26)
    hw = resolve_estimate_hardware(resolved)
    assert hw is not None
    offloads = [
        None,
        KVOffload(tiers=[KVOffloadTier(tier="cpu_dram", bytes=2 * 1024**3)]),
        KVOffload(tiers=[KVOffloadTier(tier="cpu_dram", bytes=4 * 1024**3)]),
        KVOffload(tiers=[KVOffloadTier(tier="cpu_dram", bytes=8 * 1024**3)]),
    ]
    agg_req = build_recommendation_request(
        "Qwen/Qwen3-8B",
        resolved.facts,
        hw,
        mode="agg",
        cross_evaluations=4,
        offloads=offloads,
        prefix_routing=[False, True],
    )
    assert agg_req.budget.max_evaluations == 212
    assert agg_req.budget.wall_duration_s == 120.0
    assert agg_req.evaluation_limit("blis") == 104

    disagg_req = build_recommendation_request(
        "Qwen/Qwen3-8B",
        resolved.facts,
        hw,
        mode="disagg",
        cross_evaluations=3,
        offloads=offloads,
        prefix_routing=[False, True],
    )
    assert disagg_req.tools == ["aisimulate", "blis"]
    assert disagg_req.skip_blis_search is True
    assert disagg_req.budget.cross_evaluations == 6
    assert disagg_req.budget.max_evaluations == 2048
    assert disagg_req.budget.wall_duration_s == 120.0
    assert disagg_req.evaluation_limit("blis") == 1021
