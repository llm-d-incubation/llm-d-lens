"""Unified AISimulate Dynamo joint-search adapter for EstimateService.recommend."""

from __future__ import annotations

import asyncio
from math import isfinite
from typing import Any

from ..models import (
    Candidate,
    Configuration,
    EffectiveConfiguration,
    EffectiveInputs,
    Evaluation,
    KVOffload,
    KVOffloadTier,
    Metric,
    Problem,
    RecommendationRequest,
    Role,
    ToolRecommendations,
)
from . import service

_GIB = 1024**3


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        return None
    return float(value)


def joint_candidate_rank_key(row: dict[str, Any]) -> tuple[float, int, int]:
    """Order joint-search candidates by 1-decimal score, more optimizations, then fewer GPUs."""
    return (
        -round(row["optimization_score"], 1),
        -sum((row["cache_gib"] is not None, row["prefix_routing"], row["provider_ref"] == "pd-disaggregation")),
        row["used_gpus"],
    )


def _joint_attempt_config(
    base: dict[str, Any],
    worker: dict[str, Any],
    *,
    mode: str,
    roles: tuple[str, ...],
    tensor_choices: list[int],
    replicas_by_tp: dict[int, list[int]],
    host_blocks: int | None,
    bytes_per_token: int | str,
) -> dict[str, Any]:
    kv_cache = {**worker["kv_cache"], "bytes_per_token": bytes_per_token}
    if host_blocks is not None:
        kv_cache["host_offload"] = {
            "scope": "dp_rank_local",
            "num_host_blocks": host_blocks,
            "d2h_bandwidth_gbps": 32,
            "h2d_bandwidth_gbps": 32,
        }
    worker_config = {
        **worker,
        "parallelism": {
            "preset": False,
            "replicas": {"choices": sorted({r for tp in tensor_choices for r in replicas_by_tp[tp]})},
            "tensor": {"choices": tensor_choices},
            "pipeline": {"choices": [1]},
            "attention_data": {"choices": [1]},
        },
        "kv_cache": kv_cache,
    }
    return {
        **base,
        "engine": {**base["engine"], "mode": mode, "workers": dict.fromkeys(roles, worker_config)},
        "optimizer": {
            "algorithm": "random",
            "max_trials": 15 if len(tensor_choices) > 1 else 12,
            "parallelism": 1,
            "seed": 42,
        },
    }


def _joint_report_candidates(
    report: dict[str, Any],
    config: dict[str, Any],
    replicas_by_tp: dict[int, list[int]],
    kv_by_tp: dict[int, int],
    targets: dict[str, float],
    qps: float | None,
) -> tuple[list[dict[str, Any]], str | None]:
    engine = config["engine"]
    roles = tuple(engine["workers"])
    planned_worker = engine["workers"][roles[0]]
    tensor_choices = planned_worker["parallelism"]["tensor"]["choices"]
    kv_cache = planned_worker["kv_cache"]
    block_size = kv_cache["block_size"]
    host_blocks = kv_cache.get("host_offload", {}).get("num_host_blocks")
    router = config["router"]["policy"]
    allowed_routers = router["choices"] if isinstance(router, dict) else [router]
    rate_metric = "goodput_request_throughput_rps" if targets else "request_throughput_rps"
    candidates: dict[tuple[Any, ...], dict[str, Any]] = {}
    raw_scores: dict[tuple[Any, ...], float] = {}
    for row in report["candidates"]:
        if row["status"] != "feasible":
            continue
        prediction = row["prediction_config"]
        workers = {role: prediction["engine"]["workers"][role] for role in roles}
        router_policy = prediction["router"]["policy"]
        if router_policy not in allowed_routers:
            raise ValueError("Joint recommendation result returned a router policy outside the search space.")
        if any(
            worker["kv_cache"].get("host_offload", {}).get("num_host_blocks") != host_blocks
            if host_blocks is not None
            else "host_offload" in worker["kv_cache"]
            for worker in workers.values()
        ):
            raise ValueError("Joint recommendation result lost its CPU KV offload configuration.")
        worker_tps = {worker["parallelism"]["tensor"] for worker in workers.values()}
        if not worker_tps.issubset(tensor_choices):
            raise ValueError("Joint recommendation returned tensor parallelism outside the search space.")
        if (
            host_blocks is not None
            and len(tensor_choices) > 1
            and any(
                worker["kv_cache"]["block_size"] != block_size
                or worker["kv_cache"]["bytes_per_token"] != kv_by_tp[worker["parallelism"]["tensor"]]
                for worker in workers.values()
            )
        ):
            return [], "Automatic KV geometry differs from the per-TP cache calculation."
        if len(worker_tps) != 1:
            continue
        tp = next(iter(worker_tps))
        replicas = {role: worker["parallelism"]["replicas"] for role, worker in workers.items()}
        if any(count not in replicas_by_tp[tp] for count in replicas.values()):
            continue
        metrics = row["metrics"]
        if any(
            (actual := _finite_number(metrics.get(key))) is None or actual > value for key, value in targets.items()
        ):
            continue
        if qps is not None and ((rate := _finite_number(metrics.get(rate_metric))) is None or rate < qps):
            continue
        used_gpus = _finite_number(row.get("used_gpus"))
        score = _finite_number(row.get("score"))
        if used_gpus is None or not used_gpus.is_integer() or used_gpus < 1 or score is None:
            continue
        aggregated = engine["mode"] == "aggregated"
        prefix_routing = router_policy == "kv_router"
        key = (tp, *replicas.values(), prefix_routing)
        existing = candidates.get(key)
        if existing is not None and (score, -used_gpus) <= (raw_scores[key], -existing["used_gpus"]):
            continue
        raw_scores[key] = score
        candidates[key] = {
            "provider_ref": "optimized-baseline" if aggregated else "pd-disaggregation",
            "tensor_parallel_size": tp,
            "replicas": replicas["aggregated" if aggregated else "decode"],
            "prefill_tensor_parallel_size": None if aggregated else tp,
            "prefill_replicas": replicas.get("prefill"),
            "cache_gib": host_blocks * block_size * kv_by_tp[tp] * tp / _GIB if host_blocks is not None else None,
            "prefix_routing": prefix_routing,
            "used_gpus": int(used_gpus),
            "optimization_score": round(score, 1),
            "metrics": {
                metric_key: _finite_number(metrics.get(metric_key))
                for metric_key in (
                    "p95_ttft_ms",
                    "p95_tpot_ms",
                    "p95_e2e_latency_ms",
                    "request_throughput_rps",
                    "goodput_request_throughput_rps",
                )
            },
        }
    return list(candidates.values()), None


def _resolve_targets(request: RecommendationRequest) -> tuple[dict[str, float], dict[str, float]]:
    if request.aisimulate_e2e_target_ms is not None:
        return (
            {"p95_e2e_latency_ms": float(request.aisimulate_e2e_target_ms)},
            {"e2e_ms": float(request.aisimulate_e2e_target_ms)},
        )
    targets: dict[str, float] = {}
    native_sla: dict[str, float] = {}
    if "aisimulate_ttft_target_ms" in request.model_fields_set and request.aisimulate_ttft_target_ms is not None:
        targets["p95_ttft_ms"] = float(request.aisimulate_ttft_target_ms)
        native_sla["ttft_ms"] = float(request.aisimulate_ttft_target_ms)
    if "aisimulate_tpot_target_ms" in request.model_fields_set and request.aisimulate_tpot_target_ms is not None:
        targets["p95_tpot_ms"] = float(request.aisimulate_tpot_target_ms)
        native_sla["itl_ms"] = float(request.aisimulate_tpot_target_ms)
    return targets, native_sla


def _to_candidate(
    request: RecommendationRequest,
    row: dict[str, Any],
    *,
    backend_version: str,
    profile_id: str,
    input_tokens: int,
    prefix_tokens: int,
    output_tokens: int,
    optimization_target: str,
) -> Candidate:
    mode = request.configuration.mode
    if mode == "agg":
        roles = [Role(role="colocated", tp=row["tensor_parallel_size"], replicas=row["replicas"])]
    else:
        roles = [
            Role(
                role="prefill",
                tp=row["prefill_tensor_parallel_size"] or row["tensor_parallel_size"],
                replicas=row["prefill_replicas"] or row["replicas"],
            ),
            Role(role="decode", tp=row["tensor_parallel_size"], replicas=row["replicas"]),
        ]
    offload = (
        KVOffload(tiers=[KVOffloadTier(tier="cpu_dram", bytes=int(round(row["cache_gib"] * _GIB)))])
        if row["cache_gib"] is not None
        else None
    )
    configuration = Configuration(
        mode=mode,
        engine=request.configuration.engine,
        engine_version=backend_version,
        roles=roles,
        offload=offload,
        engine_settings={"enable_prefix_caching": row["prefix_routing"]},
    )
    identity = EffectiveConfiguration(
        model=request.model,
        hardware=request.hardware.model_copy(update={"fabric": None}),
        configuration=configuration,
    )
    workload = request.workload
    load_kind = "request_rate" if workload.request_rate is not None else "concurrency"
    load_value = float(workload.request_rate if workload.request_rate is not None else (workload.concurrency or 1))
    concurrency = int(workload.concurrency) if workload.concurrency is not None else 1
    num_requests = request.run.num_requests or max(64, 4 * concurrency)
    raw_metrics = row["metrics"]
    metrics: list[Metric] = []
    for raw_name, metric_name, unit, statistic in (
        ("p95_ttft_ms", "ttft_ms", "ms", "p95"),
        ("p95_tpot_ms", "tpot_ms", "ms", "p95"),
        ("p95_e2e_latency_ms", "e2e_ms", "ms", "p95"),
        ("request_throughput_rps", "throughput_requests_per_sec", "request/s", "rate"),
        ("goodput_request_throughput_rps", "goodput_requests_per_sec", "request/s", "rate"),
    ):
        if (val := raw_metrics.get(raw_name)) is not None:
            metrics.append(
                Metric(
                    name=metric_name,
                    value=val,
                    unit=unit,
                    statistic=statistic,
                    formula=f"aisimulate_dynamo_{raw_name}",
                    population="completed_requests",
                    window="simulated",
                )
            )
    rps = raw_metrics.get("request_throughput_rps")
    if rps is not None:
        metrics.append(
            Metric(
                name="throughput_tokens_per_sec",
                value=rps * output_tokens,
                unit="token/s",
                statistic="rate",
                formula="aisimulate_dynamo_request_throughput_rps * output_tokens",
                population="completed_requests",
                window="simulated",
            )
        )
    metrics.append(
        Metric(
            name="optimization_score",
            value=row["optimization_score"],
            unit="score",
            statistic="score",
            formula=f"aisimulate_dynamo_{optimization_target}",
            population="completed_requests",
            window="simulated",
        )
    )
    evaluation = Evaluation(
        tool="aisimulate",
        strategy="native_recommendation",
        runtime_profile=profile_id,
        configuration_fingerprint=identity.fingerprint,
        status="succeeded",
        effective_inputs=EffectiveInputs(
            prompt_tokens=max(1, input_tokens - prefix_tokens),
            prefix_tokens=prefix_tokens,
            output_tokens=output_tokens,
            length_distribution=workload.distribution,
            random_range_ratio=workload.random_range_ratio or 1.0,
            load_kind=load_kind,
            load_value=load_value,
            arrival_policy="constant",
            num_requests=num_requests,
            seed=request.run.seed,
            termination_policy="requests_only",
            horizon_s=None,
            request_deadline_policy="none",
            request_deadline_s=None,
        ),
        metrics=metrics,
        request_accounting={"submitted": num_requests, "completed": num_requests},
    )
    return Candidate(effective_configuration=identity, generated_by=["aisimulate"], evaluations=[evaluation])


async def recommend_joint(
    request: RecommendationRequest,
    hardware: str,
    *,
    profile_id: str,
) -> ToolRecommendations:
    """Run AISimulate Dynamo joint search and scoring for RecommendationRequest."""
    from aisim.capacity import estimate_kv_bytes_per_token
    from aisim.sweeper.kv_estimate import NoPerfDatabase, resolve_backend_version

    try:
        backend_version = resolve_backend_version(hardware, "vllm")
    except NoPerfDatabase:
        return ToolRecommendations(
            tool="aisimulate",
            status="unsupported",
            reason=Problem(
                code="hardware_mapping_missing",
                message=f"No AISimulate vLLM performance database is available for {hardware}.",
            ),
        )

    workload = request.workload
    input_tokens = workload.input_tokens + (0 if workload.input_includes_prefix else workload.prefix_tokens)
    output_tokens = workload.output_tokens
    shared_prefix_ratio = workload.prefix_tokens / input_tokens if input_tokens > 0 else 0.0
    qps = workload.request_rate
    concurrency = int(workload.concurrency) if workload.concurrency is not None else 1
    load = (
        {"type": "constant_rate", "sessions_per_second": qps * 1.05 / 2}
        if qps is not None
        else {"type": "concurrency", "concurrency": concurrency}
    )
    targets, native_sla = _resolve_targets(request)
    optimization_target = request.aisimulate_target or "throughput_per_gpu"
    if optimization_target == "min_gpus" and not targets:
        return ToolRecommendations(
            tool="aisimulate",
            status="unsupported",
            reason=Problem(
                code="settings_not_representable",
                message="Joint recommendation needs at least one latency target to minimize accelerators.",
            ),
        )

    max_gpus = min(request.hardware.device_count, request.constraints.max_devices or 128, 128)
    constraints: dict[str, int | float] = {"max_candidate_gpus": max_gpus}
    if qps is not None and optimization_target == "min_gpus":
        constraints["min_goodput_rps"] = qps

    axes = request.recommendation_axes()
    roles = ("aggregated",) if request.configuration.mode == "agg" else ("prefill", "decode")
    role_key = "colocated" if request.configuration.mode == "agg" else "decode"
    tps_pool = sorted({tp for role_axes in axes.values() for tp in role_axes["tp"] if max_gpus // tp >= len(roles)})
    if not tps_pool:
        return ToolRecommendations(tool="aisimulate", status="succeeded", search_complete=True)
    replicas_by_tp = {
        tp: sorted({r for r in axes[role_key]["replicas"] if tp * r <= max_gpus}) or [1] for tp in tps_pool
    }

    allow_prefix_routing = any(request.space.prefix_routing)
    context_length = request.aisimulate_context_length or max(4096, input_tokens + output_tokens)
    max_num_seqs = request.aisimulate_max_num_seqs or 256
    max_num_batched_tokens = request.aisimulate_max_num_batched_tokens or 8192
    gpu_memory_utilization = request.aisimulate_gpu_memory_utilization or 0.9
    block_size = 16

    base_config = {
        "traffic": {
            "source": {
                "type": "synthetic-session",
                "new_input_tokens_per_turn": input_tokens,
                "output_tokens_per_turn": output_tokens,
                "session": {"turns": 2, "prefix_groups": 8, "shared_prefix_ratio": shared_prefix_ratio},
            },
            "load": load,
            "stop": {"sessions": max(64, 4 * concurrency)},
        },
        "engine": {
            "model": request.model.name,
            "hardware": hardware,
            "backend": "vllm",
            "backend_version": backend_version,
            "context_length": context_length,
        },
        "router": (
            {"policy": {"choices": ["round_robin", "kv_router"]}, "prefill_load_model": {"type": {"choices": ["none"]}}}
            if allow_prefix_routing
            else {"policy": "round_robin"}
        ),
        "optimization": {"target": optimization_target, "constraints": constraints},
        **({"evaluation": {"sla": native_sla}} if targets else {}),
    }
    worker = {
        "scheduler": {"max_sequences": max_num_seqs, "max_batched_tokens": max_num_batched_tokens},
        "kv_cache": {
            "block_size": block_size,
            "prefix_caching": True,
            "capacity": {"type": "default", "memory_fraction": gpu_memory_utilization},
        },
    }

    offload_bytes_list: list[int | None] = []
    seen_bytes: set[int | None] = set()
    for offload in request.space.offloads or [None]:
        b = offload.tiers[0].bytes if offload is not None and offload.tiers else None
        if b not in seen_bytes:
            seen_bytes.add(b)
            offload_bytes_list.append(b)

    dynamo_mode = "aggregated" if request.configuration.mode == "agg" else "disaggregated"
    all_rows: list[dict[str, Any]] = []
    unsupported_only = True

    async def _run_offload_variant(offload_bytes: int | None) -> tuple[list[dict[str, Any]], bool]:
        kv_by_tp: dict[int, int] = {}
        blocks_by_tp: dict[int, int] = {}
        tps = list(tps_pool)
        if offload_bytes is not None:
            for tp in tps_pool:
                kv_bytes = await asyncio.to_thread(
                    estimate_kv_bytes_per_token, request.model.name, tp_size=tp, pp_size=1
                )
                host_blocks = offload_bytes // (block_size * kv_bytes * tp)
                if host_blocks > 0:
                    kv_by_tp[tp] = kv_bytes
                    blocks_by_tp[tp] = host_blocks
            tps = [tp for tp in tps if tp in blocks_by_tp]
        if not tps:
            return [], False

        async def _attempt(tensor_choices: list[int]) -> tuple[list[dict[str, Any]], bool]:
            first_tp = tensor_choices[0]
            config = _joint_attempt_config(
                base_config,
                worker,
                mode=dynamo_mode,
                roles=roles,
                tensor_choices=tensor_choices,
                replicas_by_tp=replicas_by_tp,
                host_blocks=blocks_by_tp[first_tp] if offload_bytes is not None else None,
                bytes_per_token=(
                    kv_by_tp[first_tp] if offload_bytes is not None and len(tensor_choices) == 1 else "auto"
                ),
            )
            try:
                report = await service.dynamo_recommend(config)
            except service.AICDynamoUnsupportedTopologyError:
                return [], True
            candidates, _ = _joint_report_candidates(report, config, replicas_by_tp, kv_by_tp, targets, qps)
            return candidates, False

        variant_rows: list[dict[str, Any]] = []
        variant_unsupported = True
        if len(tps) > 1 and (offload_bytes is None or len({blocks_by_tp[tp] for tp in tps}) == 1):
            merged_rows, was_unsupported = await _attempt(tps)
            if not was_unsupported:
                variant_unsupported = False
            if merged_rows:
                return merged_rows, False
        for tp in tps:
            pinned_rows, was_unsupported = await _attempt([tp])
            if not was_unsupported:
                variant_unsupported = False
            variant_rows.extend(pinned_rows)
        return variant_rows, variant_unsupported

    outcomes = await asyncio.gather(*(_run_offload_variant(b) for b in offload_bytes_list))
    for variant_rows, was_unsupported in outcomes:
        if not was_unsupported:
            unsupported_only = False
        all_rows.extend(variant_rows)

    if not all_rows and unsupported_only:
        return ToolRecommendations(
            tool="aisimulate",
            status="unsupported",
            reason=Problem(
                code="topology_not_supported",
                message="AISimulate has no supported topology for this joint search on the selected hardware.",
            ),
        )

    sorted_rows = sorted(all_rows, key=joint_candidate_rank_key)
    candidates = [
        _to_candidate(
            request,
            row,
            backend_version=backend_version,
            profile_id=profile_id,
            input_tokens=input_tokens,
            prefix_tokens=workload.prefix_tokens,
            output_tokens=output_tokens,
            optimization_target=optimization_target,
        )
        for row in sorted_rows
    ]
    return ToolRecommendations(
        tool="aisimulate",
        status="succeeded",
        search_complete=True,
        candidates=candidates,
        warnings=[
            "AISimulate Dynamo joint search evaluated the requested offload and prefix-routing grid.",
            "Fabric, per-request deadlines and generic metric constraints do not apply to AISimulate.",
        ],
    )
