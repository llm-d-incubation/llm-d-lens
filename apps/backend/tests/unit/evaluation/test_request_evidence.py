import json
import sys
from copy import deepcopy

import pytest
import yaml

from llm_d_lens.evaluation.request_evidence import (
    apply_request_evidence,
    enable_request_reports,
    kv_working_set,
    request_goodput,
)


@pytest.mark.parametrize("stage_fields", [{}, {"stages": []}])
def test_shared_prefix_empty_stages_require_rate_auto_tuning(stage_fields):
    from pydantic import ValidationError

    from llm_d_lens.evaluation.models import BenchmarkSpec

    workload = {
        "num_groups": 1,
        "num_prompts_per_group": 1,
        "system_prompt_len": 1,
        "question_len": 1,
        "output_len": 1,
        **stage_fields,
    }
    spec = BenchmarkSpec(shared_prefix=workload, auto_tune={"axis": "rate"})
    assert spec.shared_prefix.stages == []
    for auto_tune in (None, {"axis": "concurrency"}, {"axis": "rate", "enabled": False}):
        with pytest.raises(ValidationError, match="requires non-empty stages"):
            BenchmarkSpec(shared_prefix=workload, auto_tune=auto_tune)


def request(start=0, first=0.1, end=0.2, tokens=3, error=None, stage=0):
    return {
        "start_time": start,
        "end_time": end,
        "error": error,
        "stage_id": stage,
        "info": {"response_metrics": {"output_tokens": tokens, "output_token_times": [first]}},
    }


def metrics(count=4, success=3, duration=10):
    return {
        "benchmark_time_seconds": duration,
        "request_count": count,
        "success_count": success,
        "failure_count": count - success,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("in_cluster", [False, True])
async def test_aiperf_evaluation_invocation(tmp_path, monkeypatch, in_cluster):
    from llm_d_lens.evaluation.router import _execute_aiperf_invocation
    from llm_d_lens.simulation import incluster
    from llm_d_lens.simulation.backends.aiperf import AIPerfBackend
    from llm_d_lens.simulation.process import execute_command

    async def prepare(_backend, context):
        context.progress(0, "Preparing executable")
        return sys.executable

    async def pod(*, namespace, cluster_id, task_dir, executable, args, artifact_dir, timeout_seconds, context):
        assert (namespace, cluster_id, task_dir, executable) == ("bench", "test-cluster", tmp_path, "aiperf")
        context.progress(25, "Pod ready")
        return await execute_command(sys.executable, args, artifact_dir, timeout_seconds, context)

    monkeypatch.setitem(_execute_aiperf_invocation.__globals__, "_has_k8s_cluster_target", lambda _: in_cluster)
    monkeypatch.setattr(AIPerfBackend, "prepare_executable", prepare)
    monkeypatch.setattr(incluster, "execute_command_in_pod", pod)
    run = {}
    result = await _execute_aiperf_invocation(
        run=run,
        workspace=tmp_path,
        args=["-c", "print('measurement complete')"],
        namespace="bench",
        cluster_id="test-cluster",
        environment={},
    )
    assert result == (0, "measurement complete\n", "")
    assert ("Pod ready" if in_cluster else "Preparing executable") in run["harness_logs"]


def test_goodput_requires_joint_attainment_and_counts_failure_window():
    rows = [request(), request(first=0.3, end=0.4), request(end=1), request(end=10, error={"timeout": True})]
    result = request_goodput(rows, metrics(), {"ttft_ms": 200, "tpot_ms": 100}, 0)
    assert result["value"] == 0.1
    assert result["good_requests"] == 1
    assert result["duration_seconds"] == 10
    assert "info" not in result


def test_no_targets_zero_attainment_and_missing_values_are_distinct():
    row = request()
    assert request_goodput([row], metrics(1, 1), {})["status"] == "unavailable"
    assert request_goodput([row], metrics(1, 1), {"ttft_ms": 1})["value"] == 0
    row["info"]["response_metrics"]["output_tokens"] = 1
    assert request_goodput([row], metrics(1, 1), {"tpot_ms": 100})["status"] == "unavailable"
    assert request_goodput([row], metrics(1, 1), {"ttft_ms": 1000})["value"] == 0.1


@pytest.mark.parametrize(
    "mutate",
    [
        lambda rows: rows.append(request()),
        lambda rows: rows[0].pop("error"),
        lambda rows: rows[0].update(start_time=float("nan")),
        lambda rows: rows[0]["info"]["response_metrics"].update(output_token_times=[-1]),
        lambda rows: rows[0].update(end_time=20),
    ],
)
def test_reject_incomplete_or_invalid_requests(mutate):
    rows = [request()]
    mutate(rows)
    assert request_goodput(rows, metrics(1, 1), {"ttft_ms": 1000})["status"] == "unavailable"


def test_stage_scope_is_explicit_and_warmup_excluded():
    rows = [request(stage=-1), request(stage=0), request(stage=1, first=1, end=2)]
    assert request_goodput(rows, metrics(1, 1), {"ttft_ms": 500}, 0)["value"] == 0.1
    assert request_goodput(rows, metrics(1, 1), {"ttft_ms": 500}, 1)["value"] == 0
    for row in rows:
        row.pop("stage_id")
    assert request_goodput(rows, metrics(3, 3), {"ttft_ms": 500}, 0)["status"] == "unavailable"


def trace():
    access = {
        "timestamp": "2026-09-10T00:00:01Z",
        "namespace": "model-revision:tokenizer:adapter:cache-group",
        "block_hash": "parent-chain-hash-A",
        "valid_tokens": 16,
    }
    return {
        "schema_version": 1,
        "complete": True,
        "dropped_events": 0,
        "stage_index": 0,
        "identity_semantics": "context-prefix-hash",
        "access_count": 2,
        "window": {"start": "2026-09-10T00:00:00Z", "end": "2026-09-10T00:01:00Z"},
        "accesses": [{**access, "pod": "p1", "tier": "hbm"}, {**access, "pod": "p2", "tier": "cpu"}],
    }


def test_working_set_deduplicates_placement_but_not_context():
    payload = trace()
    assert kv_working_set(payload, 0)["value"] == 16
    payload["accesses"][1]["namespace"] = "another-model"
    assert kv_working_set(payload, 0)["value"] == 32


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(complete=False),
        lambda p: p.update(dropped_events=1),
        lambda p: p.update(stage_index=1),
        lambda p: p.update(access_count=3),
        lambda p: p["accesses"][1].update(valid_tokens=32),
        lambda p: p["accesses"][1].update(timestamp="2026-09-10T00:01:00Z"),
        lambda p: p.update(identity_semantics="physical-block-id"),
    ],
)
def test_invalid_working_set_is_not_promoted(mutate):
    payload = trace()
    mutate(payload)
    assert kv_working_set(payload, 0)["status"] == "unavailable"


def test_native_stage_counter_uses_full_duration_and_matching_saved_constraints(tmp_path):
    path = tmp_path / "stage_0_lifecycle_metrics.json"
    path.write_text(json.dumps({"successes": {"goodput_metrics": {"good_requests": 2, "total_requests": 3}}}))
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(enable_request_reports({}, {"ttft_ms": 200})))
    record = {
        "sla_targets": {"ttft_ms": 200},
        "rate_stage_results": [{"metrics": {**metrics(), "summary_path": str(path)}}],
    }
    (tmp_path / "stage_0_kv_access.json").write_text(json.dumps(trace()))
    assert apply_request_evidence(record)
    result = record["rate_stage_results"][0]["metrics"]
    assert result["request_slo_goodput"]["value"] == 0.2
    assert result["distinct_kv_working_set"]["value"] == 16
    assert not apply_request_evidence(record)
    record["sla_targets"]["ttft_ms"] = 300
    assert apply_request_evidence(record)
    assert result["request_slo_goodput"]["status"] == "unavailable"


def test_raw_report_ingestion_and_artifact_cleanup(tmp_path):
    path = tmp_path / "summary_lifecycle_metrics.json"
    path.write_text("{}")
    (tmp_path / "per_request_lifecycle_metrics.json").write_text(json.dumps([request()]))
    record = {"sla_targets": {"ttft_ms": 500}, "metrics": {**metrics(1, 1), "summary_path": str(path)}}
    assert apply_request_evidence(record)
    assert record["metrics"]["request_slo_goodput"]["value"] == 0.1
    path.unlink()
    saved = deepcopy(record)
    assert not apply_request_evidence(record)
    assert record == saved


def test_generated_workloads_enable_request_collection_and_slo_constraints():
    from llm_d_lens.evaluation.models import ConcurrencyStage, SharedPrefixWorkloadSpec, WorkloadMatrixPoint
    from llm_d_lens.evaluation.router import _matrix_workload_yaml, _shared_prefix_workload_yaml

    limits = {"ttft_ms": 200, "tpot_ms": 20}
    matrix = yaml.safe_load(
        _matrix_workload_yaml(
            WorkloadMatrixPoint(isl=128, osl=64),
            [ConcurrencyStage(concurrency=1, num_requests=10)],
            "model",
            "http://test",
            limits,
        )
    )
    shared = yaml.safe_load(
        _shared_prefix_workload_yaml(
            SharedPrefixWorkloadSpec(
                num_groups=2,
                num_prompts_per_group=2,
                system_prompt_len=128,
                question_len=32,
                output_len=64,
                stages=[{"rate": 1, "duration": 10}],
            ),
            "model",
            "http://test",
            limits,
        )
    )
    for workload in [matrix, shared]:
        assert workload["report"]["request_lifecycle"]["per_request"] is True
        assert workload["report"]["goodput"]["constraints"] == {"ttft": 0.2, "tpot": 0.02}


def test_recorded_empty_output_is_not_slo_good_even_if_transport_succeeded():
    row = request(tokens=0)
    row["info"]["response_metrics"]["output_token_times"] = []
    result = request_goodput([row], metrics(1, 1), {"ttft_ms": 1000})
    assert result["value"] == 0
    assert result["empty_output_count"] == 1
    row["info"]["response_metrics"]["output_tokens"] = 128
    assert request_goodput([row], metrics(1, 1), {"ttft_ms": 1000})["status"] == "unavailable"


def test_per_chunk_itl_captures_decode_stalls_across_streamed_chunks(tmp_path):
    from llm_d_lens.evaluation.request_evidence import per_chunk_itl_distribution

    rows = [
        {
            "start_time": 0.0,
            "end_time": 0.5,
            "error": None,
            "stage_id": 0,
            "info": {"response_metrics": {"output_tokens": 5, "output_token_times": [0.10, 0.12, 0.14, 0.16, 0.36]}},
        }
    ]
    dist = per_chunk_itl_distribution(rows, 0)
    assert dist is not None
    assert dist["sample_count"] == 4
    assert dist["p50_ms"] == 20.0
    assert dist["max_ms"] == 200.0
    path = tmp_path / "summary_lifecycle_metrics.json"
    path.write_text("{}")
    (tmp_path / "per_request_lifecycle_metrics.json").write_text(json.dumps(rows))
    record = {"metrics": {**metrics(1, 1, duration=1), "summary_path": str(path)}}
    assert apply_request_evidence(record)
    assert record["metrics"]["latency_distributions"]["itl_per_chunk"]["max_ms"] == 200.0


@pytest.mark.asyncio
async def test_scenario_catalog_and_auto_tune_boundary_bisection(tmp_path):
    from llm_d_lens.evaluation.models import AutoTuneSpec, BenchmarkSpec, ConcurrencyStage, WorkloadMatrixPoint
    from llm_d_lens.evaluation.router import (
        _apply_capacity_metrics,
        _matrix_workload_yaml,
        _run_auto_tune_sweep,
        list_benchmark_scenarios,
    )
    from llm_d_lens.simulation.backends.aiperf import (
        build_evaluation_aiperf_args,
        summarize_aiperf_evaluation_dir,
    )

    catalog = await list_benchmark_scenarios()
    scenario_ids = {item["id"] for item in catalog["scenarios"]}
    assert {"chat", "coding", "coding-agent", "rag", "reasoning"}.issubset(scenario_ids)
    dataset_names = {item["name"] for item in catalog["datasets"]}
    assert {"sharegpt", "bailian-coder", "mooncake-conversation", "weka-claude-code"}.issubset(dataset_names)

    # Verify distribution & chat options in generated matrix YAML
    point = WorkloadMatrixPoint(isl=512, isl_stdev=128, isl_min=128, isl_max=1024, osl=256, osl_stdev=64)
    parsed = yaml.safe_load(
        _matrix_workload_yaml(
            point,
            [ConcurrencyStage(concurrency=4, num_requests=32)],
            "Qwen/Qwen3-8B",
            "http://endpoint",
            api_type="chat",
            ignore_eos=False,
            dataset_seed=42,
        )
    )
    assert parsed["api"]["type"] == "chat"
    assert parsed["server"]["ignore_eos"] is False
    assert parsed["data"]["seed"] == 42
    assert parsed["data"]["input_distribution"] == {"min": 128, "max": 1024, "mean": 512, "std_dev": 128}

    # Registered trace requires aiperf harness
    spec = BenchmarkSpec(
        harness="aiperf",
        dataset_source={"kind": "registered_trace", "dataset_name": "bailian-coder", "duration_seconds": 45},
    )
    assert spec.dataset_source.dataset_name == "bailian-coder"
    with pytest.raises(ValueError, match="aiperf"):
        BenchmarkSpec(
            harness="inference-perf",
            dataset_source={"kind": "registered_trace", "dataset_name": "bailian-coder"},
        )

    # Adaptive auto-tune geometric bracket + bisection pinpoints exact 275 vs 276 concurrency boundary
    auto_spec = AutoTuneSpec(axis="concurrency", lower_bound=4, upper_bound=512, max_points=18)
    targets = {"slo_avg_ttft_ms": 500, "slo_avg_tpot_ms": 50}

    async def fake_measure(knob: float, _seq: int, _phase: str) -> dict:
        conc = int(knob)
        ttft_mean = 466.0 if conc <= 275 else 545.0
        return {
            "concurrency": conc,
            "num_requests": conc * 10,
            "metrics": {
                "throughput_tps": min(7500.0, conc * 27.0),
                "input_throughput_tps": min(8500.0, conc * 30.0),
                "total_throughput_tps": min(16000.0, conc * 57.0),
                "throughput_rps": conc / 10.0,
                "success_rate": 100.0,
                "latency_distributions": {
                    "ttft": {"mean_ms": ttft_mean, "p95_ms": ttft_mean * 2},
                    "tpot": {"mean_ms": 33.0, "p95_ms": 34.0},
                },
            },
        }

    stages, ramp_facts = await _run_auto_tune_sweep(auto_spec, targets, fake_measure)
    assert ramp_facts["stop_reason"] == "converged"
    assert ramp_facts["slo_bracket"] == [275.0, 276.0]
    record = {
        "metrics": {},
        "sla_targets": targets,
        "auto_tune": auto_spec.model_dump(),
        "ramp_facts": ramp_facts,
        "matrix_results": [
            {"isl": 128, "osl": 128, "status": "succeeded", "ramp_facts": ramp_facts, "stage_metrics": stages}
        ],
    }
    assert _apply_capacity_metrics(record) is True
    ops = record["metrics"]["operating_points"]
    assert ops["slo_met_load"] == 275
    assert ops["first_breach_load"] == 276
    assert ops["slo_boundary_located"] is True
    assert any("TTFT Avg" in reason for reason in ops["first_breach_reasons"])
    assert record["metrics"]["validity"]["sufficient"] is True

    # AIPerf command builder + summary parser
    aiperf_dir = tmp_path / "aiperf_out"
    aiperf_dir.mkdir()
    args = build_evaluation_aiperf_args(
        model_name="Qwen/Qwen3-0.6B",
        endpoint_url="http://svc:8000",
        artifact_dir=aiperf_dir,
        api_type="chat",
        random_seed=99,
        concurrency=16,
        num_requests=64,
        synthetic_point={"isl": 512, "isl_stdev": 128, "osl": 256, "osl_stdev": 64},
    )
    assert "--synthetic-input-tokens-mean" in args and "512" in args
    (aiperf_dir / "profile_export_aiperf.json").write_text(
        json.dumps(
            {
                "request_count": {"avg": 64},
                "error_request_count": {"avg": 0},
                "benchmark_duration": {"avg": 8.0},
                "request_throughput": {"avg": 8.0},
                "output_token_throughput": {"avg": 2048.0},
                "input_token_throughput": {"avg": 4096.0},
                "total_token_throughput": {"avg": 6144.0},
                "effective_concurrency": {"avg": 15.6},
                "time_to_first_token": {"avg": 120.0, "p50": 110.0, "p95": 180.0, "p99": 210.0},
                "inter_token_latency": {"avg": 12.0, "p50": 11.5, "p95": 16.0, "p99": 19.0},
                "request_latency": {"avg": 900.0, "p50": 880.0, "p95": 1100.0, "p99": 1250.0},
            }
        )
    )
    summary = summarize_aiperf_evaluation_dir(aiperf_dir)
    assert summary["throughput_tps"] == 2048.0
    assert summary["total_throughput_tps"] == 6144.0
    assert summary["achieved_concurrency"] == 15.6
    assert summary["latency_distributions"]["ttft"]["p95_ms"] == 180.0


@pytest.mark.asyncio
async def test_pr161_aiperf_014_stage_breakdown_forensics_and_ai_diagnosis(tmp_path, monkeypatch):
    import importlib
    from types import SimpleNamespace

    import llm_d_lens.ai_providers.client as ai_client_mod
    import llm_d_lens.ai_providers.service as ai_service_mod
    from llm_d_lens.ai_providers.contracts import AIProvider
    from llm_d_lens.core.exceptions import ForbiddenError
    from llm_d_lens.evaluation.models import EvaluationAIDiagnosisRequest

    eval_router = importlib.import_module("llm_d_lens.evaluation.router")
    from llm_d_lens.simulation.backends.aiperf import (
        AIPerfBackend,
        build_evaluation_aiperf_args,
        summarize_aiperf_evaluation_dir,
    )

    # 1. AIPerf 0.14.0 version, trace concurrency-slot mode, trajectory start ratios, and checkpoint skipping
    assert AIPerfBackend.VERSION == "0.14.0"
    trace_file = tmp_path / "bailian_coder.jsonl"
    trace_file.write_text('{"timestamp": 0.0, "input_length": 128, "output_length": 64}\n')
    monkeypatch.setattr(
        "llm_d_lens.simulation.backends.aiperf.trace_registry.get",
        lambda _name: {"filename": str(trace_file), "trace_format": "mooncake_trace"},
    )
    monkeypatch.setattr(
        "llm_d_lens.simulation.backends.aiperf.trace_registry.resolve",
        lambda filename, fmt: SimpleNamespace(path=tmp_path / "bailian_coder.jsonl", format=fmt),
    )
    trace_args = build_evaluation_aiperf_args(
        model_name="Qwen/Qwen3-8B",
        endpoint_url="http://svc:8000",
        artifact_dir=tmp_path / "trace_out",
        concurrency=24,
        dataset_source={
            "kind": "registered_trace",
            "dataset_name": "bailian-coder",
            "duration_seconds": 45,
            "trajectory_start_min_ratio": 0.2,
            "trajectory_start_max_ratio": 0.8,
        },
    )
    assert "--concurrency" in trace_args and "24" in trace_args
    assert "--trajectory-start-min-ratio" in trace_args and "0.2" in trace_args
    assert "--trajectory-start-max-ratio" in trace_args and "0.8" in trace_args

    # Checkpoint directory artifacts and phase_kind=warmup records must be ignored
    ckpt_root = tmp_path / "ckpt_test"
    (ckpt_root / "checkpoints").mkdir(parents=True)
    (ckpt_root / "checkpoints" / "profile_export_aiperf.json").write_text('{"output_token_throughput": {"avg": 1.0}}')
    (ckpt_root / "final").mkdir(parents=True)
    (ckpt_root / "final" / "profile_export_aiperf.json").write_text(
        json.dumps({"request_count": {"avg": 2}, "output_token_throughput": {"avg": 512.0}})
    )
    (ckpt_root / "final" / "profile_export.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"metadata": {"phase_kind": "warmup"}, "metrics": {"time_to_first_token": 9999.0}}),
                json.dumps(
                    {
                        "metadata": {"phase_kind": "profiling", "benchmark_phase": "profiling"},
                        "metrics": {"time_to_first_token": 42.0, "request_latency": 220.0},
                    }
                ),
            ]
        )
    )
    ckpt_summary = summarize_aiperf_evaluation_dir(ckpt_root)
    assert ckpt_summary["throughput_tps"] == 512.0
    assert ckpt_summary["latency_distributions"]["ttft"]["p95_ms"] == 42.0

    # 2. 10-stage server/router latency breakdown + role-isolated pod skew + ranked forensics
    candidate_case = {
        "id": "cand-pd",
        "kind": "guide",
        "guide": "pd-disaggregation",
        "workload_ids": ["w1"],
        "sla_targets": {"ttft_ms": 200, "ttft_percentile": "p95"},
        "metrics": {
            "throughput_tps": 3200.0,
            "success_rate": 98.5,
            "error_rate": 1.5,
            "operating_points": {
                "unit": "concurrency",
                "slo_configured": True,
                "slo_met_load": 64,
                "first_breach_load": 128,
                "first_breach_reasons": ["TTFT P95 410 ms > 200 ms"],
            },
            "latency_distributions": {
                "ttft": {"mean_ms": 280.0, "p95_ms": 410.0},
                "request_latency": {"mean_ms": 1200.0, "p95_ms": 1650.0},
                "tpot": {"mean_ms": 18.0, "p95_ms": 25.0},
                "itl": {"mean_ms": 17.0, "p95_ms": 22.0},
                "itl_per_chunk": {"p50_ms": 16.0, "p95_ms": 58.0, "p99_ms": 95.0},
            },
            "mechanism_metrics": {
                "kv_transfer_latency": 95.0,
                "kv_transfer_failures": 0.0,
                "rdma_tcp_ucx_path": "tcp",
            },
            "observability": {
                "status": "available",
                "clock_alignment": {"applied": True, "offset_seconds": 1.4},
                "summary": {
                    "vllm_queue_time_mean_ms": {"mean": 140.0},
                    "vllm_prefill_time_mean_ms": {"mean": 75.0},
                    "vllm_decode_time_mean_ms": {"mean": 810.0},
                    "gpu_cache_usage_percent": {"mean": 94.0, "p95": 95.0},
                },
                "router": {
                    "request_latency_p95_ms": {"mean": 1520.0},
                    "request_ttft_p95_ms": {"mean": 240.0},
                    "plugin_latency_p95_ms": {"mean": 8.5},
                },
                "per_pod": [
                    {"pod": "model-prefill-0", "role": "prefill", "running_requests": {"mean": 12.0}},
                    {"pod": "model-prefill-1", "role": "prefill", "running_requests": {"mean": 11.5}},
                    {"pod": "model-decode-0", "role": "decode", "running_requests": {"mean": 96.0}},
                    {"pod": "model-decode-1", "role": "decode", "running_requests": {"mean": 92.0}},
                ],
            },
        },
    }
    eval_router._apply_diagnosis(candidate_case)
    forensics = candidate_case["metrics"]["forensics"]
    assert forensics["schema_version"] == 1
    assert forensics["stage_latency_breakdown"]["attribution_mode"] == "epp_bounded"
    assert forensics["stage_latency_breakdown"]["e2e_components_ms"]["vllm_queue_ms"] == 140.0
    assert forensics["stage_latency_breakdown"]["clock_alignment"]["applied"] is True
    # Asymmetric prefill (12) vs decode (96) must NOT trigger false skew when each role pool is balanced
    assert forensics["pod_skew"]["triggered"] is False
    assert set(forensics["pod_skew"]["pools"].keys()) == {"prefill", "decode"}
    finding_codes = {f["code"] for f in forensics["findings"]}
    assert {"error_saturation", "queue_bound", "kv_cache_eviction", "decode_bound"}.issubset(finding_codes)

    # Comparative A/B differential forensics
    baseline_case = {
        "id": "base-vllm",
        "kind": "baseline",
        "baseline_type": "direct-vllm",
        "metrics": {
            "throughput_tps": 2100.0,
            "operating_points": {"unit": "concurrency", "recommended_load": 32},
            "latency_distributions": {"ttft": {"mean_ms": 380.0, "p95_ms": 520.0}},
            "observability": {"summary": {"vllm_queue_time_mean_ms": {"mean": 260.0}, "queue_depth": {"p99": 8.0}}},
        },
    }
    candidate_case["metrics"]["operating_points"]["recommended_load"] = 64
    eval_router._apply_diagnosis(baseline_case)
    diff = eval_router._build_differential_forensics(candidate_case, baseline_case)
    assert diff is not None
    assert diff["capacity_delta_pct"] == 100.0
    assert "32 -> 64 concurrency" in (diff["summary"] or "")

    # 3. 7-step evidence pack compressor + secret redaction + AI diagnosis caching & permission check
    huge_pack = {
        "evaluation_id": "wf-secret",
        "api_note": "Authorization: Bearer lens-mk-supersecret12345",
        "focused_case_id": "case-0",
        "cases": [
            eval_router._summarize_case_for_ai({**candidate_case, "id": f"case-{idx}"}, focused=(idx == 0))
            for idx in range(12)
        ],
    }
    compressed = eval_router._serialize_evaluation_evidence_pack(huge_pack, max_chars=8000)
    assert len(compressed) <= 8000
    assert "lens-mk-supersecret12345" not in compressed
    assert "[REDACTED" in compressed
    assert isinstance(json.loads(compressed), dict)

    quoted = {"notes": ['token: "secret value"', {"api_key": "private-value"}]}
    assert json.loads(eval_router._serialize_evaluation_evidence_pack(quoted)) == {
        "notes": ["token=[REDACTED]", {"api_key": "[REDACTED]"}]
    }
    assert json.loads(eval_router._serialize_evaluation_evidence_pack(quoted, max_chars=20)) == {"truncated": True}
    assert eval_router._serialize_evaluation_evidence_pack(quoted, max_chars=2) == "{}"

    workflow_record = {
        "id": "wf-ai-1",
        "kind": "workflow",
        "status": "succeeded",
        "cases": [candidate_case, baseline_case],
        "report": {"comparison_version": 2, "comparisons": []},
    }
    saved_records = []
    monkeypatch.setattr(eval_router, "_save", lambda rec: saved_records.append(rec))

    # Missing ai-provider:provider:chat must raise ForbiddenError
    monkeypatch.setattr(eval_router, "current_principal", lambda _req: SimpleNamespace(permissions=set()))
    monkeypatch.setattr(eval_router, "authorize", lambda _p, perm: perm != "ai-provider:provider:chat")
    with pytest.raises(ForbiddenError, match="ai-provider:provider:chat"):
        await eval_router._execute_evaluation_ai_diagnosis(
            workflow_record,
            record_kind="workflow",
            body=EvaluationAIDiagnosisRequest(provider_id="prov-1"),
            http_request=None,
        )

    # Authorized call invokes build_client with >=180s timeout, caches initial answer, and reuses cache
    monkeypatch.setattr(eval_router, "authorize", lambda _p, _perm: True)
    fake_provider = AIProvider(
        id="prov-1",
        name="Test Reasoning LLM",
        provider_type="openai",
        base_url="https://llm.example.com/v1",
        api_key="sk-secret-xyz",
        model="deepseek-r1",
        timeout_seconds=30,
    )
    monkeypatch.setattr(
        ai_service_mod,
        "default_service",
        lambda: SimpleNamespace(get=lambda pid: fake_provider if pid == "prov-1" else None),
    )
    llm_calls = []

    class FakeClient:
        def __init__(self, prov):
            self.prov = prov

        async def complete(self, *, system_prompt, user_content, max_tokens=2048, temperature=0.1):
            llm_calls.append({"timeout": self.prov.timeout_seconds, "user_content": user_content})
            return "1. **Root-Cause Verdict** — Queue saturation at concurrency 128 on TCP NIXL."

    monkeypatch.setattr(ai_client_mod, "build_client", lambda prov: FakeClient(prov))

    first = await eval_router._execute_evaluation_ai_diagnosis(
        workflow_record,
        record_kind="workflow",
        body=EvaluationAIDiagnosisRequest(provider_id="prov-1", case_id="cand-pd"),
        http_request=None,
    )
    assert first["cached"] is False
    assert first["scope"] == "case"
    assert first["telemetry_scope"] == "client_and_prometheus"
    assert llm_calls[0]["timeout"] >= 180.0
    assert len(llm_calls) == 1

    # Second identical call hits persistent cache without calling LLM again
    second = await eval_router._execute_evaluation_ai_diagnosis(
        workflow_record,
        record_kind="workflow",
        body=EvaluationAIDiagnosisRequest(provider_id="prov-1", case_id="cand-pd"),
        http_request=None,
    )
    assert second["cached"] is True
    assert second["answer"] == first["answer"]
    assert len(llm_calls) == 1

    # Follow-up question bypasses cache and passes conversation history
    followup = await eval_router._execute_evaluation_ai_diagnosis(
        workflow_record,
        record_kind="workflow",
        body=EvaluationAIDiagnosisRequest(
            provider_id="prov-1",
            case_id="cand-pd",
            messages=[{"role": "assistant", "content": first["answer"]}],
            question="Should we add a second Prefill replica or increase max-num-seqs?",
        ),
        http_request=None,
    )
    assert followup["cached"] is False
    assert len(llm_calls) == 2
    assert "Conversation History:" in llm_calls[1]["user_content"]
