"""Unit tests for unified AISimulate Dynamo joint recommendation."""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType

from llm_d_lens.estimate_tools.aic.joint import recommend_joint
from llm_d_lens.estimate_tools.models import (
    Configuration,
    Constraints,
    Hardware,
    KVOffload,
    KVOffloadTier,
    MetricDefinition,
    Model,
    Objective,
    RecommendationRequest,
    RecommendationSpace,
    Role,
    SearchBudget,
    Workload,
)


def _install_fake_aisim(monkeypatch):
    aisim_mod = ModuleType("aisim")
    cap_mod = ModuleType("aisim.capacity")
    sweeper_mod = ModuleType("aisim.sweeper")
    kv_mod = ModuleType("aisim.sweeper.kv_estimate")

    class NoPerfDatabase(Exception):  # noqa: N818
        pass

    cap_mod.estimate_kv_bytes_per_token = lambda _model, tp_size=1, pp_size=1: 1024 // tp_size
    kv_mod.NoPerfDatabase = NoPerfDatabase
    kv_mod.resolve_backend_version = lambda _hw, _backend: "0.8.5"
    monkeypatch.setitem(sys.modules, "aisim", aisim_mod)
    monkeypatch.setitem(sys.modules, "aisim.capacity", cap_mod)
    monkeypatch.setitem(sys.modules, "aisim.sweeper", sweeper_mod)
    monkeypatch.setitem(sys.modules, "aisim.sweeper.kv_estimate", kv_mod)


def _agg_request() -> RecommendationRequest:
    return RecommendationRequest(
        tools=["aisimulate", "blis"],
        model=Model(name="Qwen/Qwen3-8B"),
        hardware=Hardware(profile_id="intel-xpu", model="b60", nodes=1, devices_per_node=8),
        configuration=Configuration(mode="agg", engine="vllm", roles=[Role(role="colocated", tp=1, replicas=1)]),
        workload=Workload(
            distribution="constant", input_tokens=512, output_tokens=128, concurrency=4, prefix_tokens=128
        ),
        constraints=Constraints(max_devices=8),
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
        budget=SearchBudget(max_evaluations=64, parallelism=4, wall_duration_s=120.0, cross_evaluations=2),
        space=RecommendationSpace(
            mode="find_configuration",
            tensor_parallel=[1, 2],
            replicas=[1, 2],
            offloads=[None, KVOffload(tiers=[KVOffloadTier(tier="cpu_dram", bytes=2 * 1024**3)])],
            prefix_routing=[False, True],
        ),
        aisimulate_target="throughput_per_gpu",
    )


def test_recommend_joint_maps_offload_prefix_routing_and_rank(monkeypatch):
    _install_fake_aisim(monkeypatch)
    seen_configs: list[dict] = []

    async def fake_dynamo_recommend(config: dict) -> dict:
        seen_configs.append(config)
        worker = config["engine"]["workers"]["aggregated"]
        has_offload = "host_offload" in worker["kv_cache"]
        return {
            "candidates": [
                {
                    "status": "feasible",
                    "used_gpus": 2,
                    "score": 12.54 if has_offload else 12.51,
                    "prediction_config": {
                        "engine": {
                            "workers": {
                                "aggregated": {
                                    "parallelism": {
                                        "tensor": worker["parallelism"]["tensor"]["choices"][0],
                                        "replicas": 2,
                                    },
                                    "kv_cache": worker["kv_cache"],
                                }
                            }
                        },
                        "router": {"policy": "kv_router" if has_offload else "round_robin"},
                    },
                    "metrics": {
                        "p95_ttft_ms": 110.0,
                        "p95_tpot_ms": 18.0,
                        "p95_e2e_latency_ms": 2400.0,
                        "request_throughput_rps": 3.5,
                    },
                }
            ]
        }

    monkeypatch.setattr("llm_d_lens.estimate_tools.aic.service.dynamo_recommend", fake_dynamo_recommend)
    res = asyncio.run(recommend_joint(_agg_request(), "b60", profile_id="aisimulate-engine-replay-v1"))

    assert res.status == "succeeded"
    assert len(seen_configs) >= 2
    assert len(res.candidates) == 3
    top = res.candidates[0]
    cfg = top.effective_configuration.configuration
    assert cfg.offload is not None
    assert cfg.engine_settings["enable_prefix_caching"] is True
    metric_names = {m.name for m in top.evaluations[0].metrics}
    assert {"ttft_ms", "tpot_ms", "e2e_ms", "throughput_tokens_per_sec", "optimization_score"} <= metric_names
