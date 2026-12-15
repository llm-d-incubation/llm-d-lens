"""Verify CPU/GPU cache reuse through the Lens API with real simulator runtimes."""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from llm_d_lens.estimate_tools import router as estimate_router
from llm_d_lens.estimate_tools.aic import adapter
from llm_d_lens.estimate_tools.blis import service as blis
from llm_d_lens.estimate_tools.blis.install import installed_profile
from llm_d_lens.estimate_tools.service import EstimateService


@pytest.mark.parametrize(("gpu_blocks", "expected_cpu_tokens"), [(2, 16), (64, 0)])
def test_cpu_tier_hit_rate_for_revisited_prefix(monkeypatch, gpu_blocks, expected_cpu_tokens):
    runner = pytest.importorskip("aisimulate.runner")

    def materialize_requests(_spec, _trace_block_size):
        requests = [
            {
                "id": request_id,
                "arrival_time_ms": index * 1000.0,
                "input_tokens": 17,
                "input_token_ids": list(range(first_token, first_token + 17)),
                "output_tokens": 1,
                "metadata": None,
            }
            for index, (request_id, first_token) in enumerate([("seed", 1), ("evict", 101), ("restore", 1)])
        ]
        return requests, None

    report_rows = {}
    real_run = runner.EngineReplayRunner.run

    def collect_report(self, *args, **kwargs):
        report = real_run(self, *args, **kwargs)
        report_rows.update({row["request_id"]: row for row in report.metadata["native_report"]["per_request"]})
        return report

    async def estimate_in_process(request, operation):
        assert operation == "estimate"
        return await adapter.estimate(request)

    # Keep the authored traffic and report observer in the same process as the native replay.
    monkeypatch.setattr(EstimateService, "_aisimulate", staticmethod(estimate_in_process))
    monkeypatch.setattr(runner, "_materialize_requests", materialize_requests)
    monkeypatch.setattr(runner.EngineReplayRunner, "run", collect_report)
    app = FastAPI()
    app.include_router(estimate_router.router)
    payload = {
        "tools": ["aisimulate"],
        "model": {"name": "Qwen/Qwen3-8B"},
        "hardware": {"profile_id": "nvidia", "model": "H100 SXM", "nodes": 1, "devices_per_node": 1},
        "configuration": {
            "engine": "vllm",
            "engine_settings": {"block_size": 16, "num_gpu_blocks": gpu_blocks, "max_model_len": 256},
            "offload": {"tiers": [{"bytes": 1024**3}]},
        },
        "workload": {"distribution": "constant", "input_tokens": 17, "output_tokens": 1, "request_rate": 1},
        "run": {"num_requests": 3, "seed": 42, "horizon_s": 60},
    }

    with TestClient(app) as client:
        response = client.post("/api/v1/estimate-tools/estimate", json=payload)

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["outcome"] == "succeeded", result
    assert report_rows.keys() == {"seed", "evict", "restore"}
    assert report_rows["restore"]["first_admission_host_reused_input_tokens"] == expected_cpu_tokens
    assert report_rows["restore"]["first_admission_g1_reused_input_tokens"] == 16 - expected_cpu_tokens
    metrics = {metric["name"]: metric for metric in result["evaluations"][0]["metrics"]}
    assert metrics["cache_hit_rate"]["value"] == pytest.approx(16 / 51)
    assert metrics["cpu_tier_hit_rate"]["unit"] == "ratio"
    assert metrics["cpu_tier_hit_rate"]["value"] == pytest.approx(expected_cpu_tokens / 51)


@pytest.mark.parametrize(("gpu_memory_utilization", "expect_cpu_hit"), [(0.36, True), (0.60, False)])
def test_blis_cpu_tier_hit_rate_for_prefix_spill(monkeypatch, gpu_memory_utilization, expect_cpu_hit):
    profile = installed_profile()
    if profile is None or not profile.cpu_offload_enabled:
        pytest.skip("Requires a managed BLIS runtime with CPU offload")

    compile_workload = blis._compile_workload
    parse_result = blis._parse_result
    native_cluster = {}

    def compile_spill_workload(workload, run):
        compiled = compile_workload(workload, run)
        assert isinstance(compiled, dict), compiled
        client = compiled["clients"][0]
        # A single shared prefix stays hot. The 160 independent prefix groups can spill to CPU.
        compiled["clients"] = [
            {
                **client,
                "id": f"prompt-{index}",
                "rate_fraction": 1 / 160,
                "arrival": {"process": "poisson"},
                "prefix_group": f"prompt-{index}",
                "prefix_length": 2000,
                "input_distribution": {"type": "constant", "params": {"value": 100}},
            }
            for index in range(160)
        ]
        return compiled

    def observe_result(request, runtime, directory, stdout, **kwargs):
        evaluation = parse_result(request, runtime, directory, stdout, **kwargs)
        if evaluation.status == "succeeded":
            report = json.loads(stdout)
            assert report["requests"]["completed"] == 400
            native_cluster.update(report["reports"]["engine"]["cluster"])
        return evaluation

    estimator = EstimateService(blis_profiles=(profile,))
    monkeypatch.setattr(estimate_router, "default_estimator", lambda: estimator)
    monkeypatch.setattr(blis, "_compile_workload", compile_spill_workload)
    monkeypatch.setattr(blis, "_parse_result", observe_result)
    app = FastAPI()
    app.include_router(estimate_router.router)
    payload = {
        "tools": ["blis"],
        "model": {"name": "llama-3.1-70b-instruct"},
        "hardware": {"profile_id": "nvidia", "model": "H200", "nodes": 2, "devices_per_node": 8, "fabric": "ib-400g"},
        "configuration": {
            "engine": "vllm",
            "roles": [{"role": "colocated", "tp": 4}],
            "engine_settings": {
                "block_size": 16,
                "max_num_seqs": 256,
                "max_num_batched_tokens": 8192,
                "max_model_len": 32768,
                "enable_prefix_caching": True,
                "gpu_memory_utilization": gpu_memory_utilization,
            },
            "offload": {"spec": "TieringOffloadingSpec", "tiers": [{"bytes": 512 * 1024**3}]},
        },
        "workload": {"distribution": "constant", "input_tokens": 2100, "output_tokens": 16, "request_rate": 20},
        "run": {"num_requests": 400, "seed": 42, "horizon_s": 25},
    }

    with TestClient(app) as client:
        response = client.post("/api/v1/estimate-tools/estimate", json=payload)

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["outcome"] == "succeeded", result
    cpu_metrics = [metric for metric in result["evaluations"][0]["metrics"] if metric["name"] == "cpu_tier_hit_rate"]
    assert len(cpu_metrics) == 1
    assert cpu_metrics[0]["unit"] == "ratio"
    native_cpu_rate = native_cluster["cpu_tier_hit_rate"]
    assert cpu_metrics[0]["value"] == pytest.approx(native_cpu_rate)
    if expect_cpu_hit:
        assert 0 < native_cpu_rate <= 1
    else:
        assert native_cpu_rate == 0
