"""Bridge between Agentic Deploy planning contracts and EstimateService."""

from __future__ import annotations

import logging
from typing import Any

from llm_d_lens.estimate_tools.aic.models import DEFAULT_INPUT_TOKENS, DEFAULT_OUTPUT_TOKENS
from llm_d_lens.estimate_tools.models import (
    Configuration,
    Constraints,
    EstimateRequest,
    Evaluation,
    Hardware,
    KVOffload,
    KVOffloadTier,
    MetricDefinition,
    Model,
    Objective,
    RecommendationRequest,
    RecommendationResult,
    RecommendationSpace,
    Role,
    RoleSearchGrid,
    RunControls,
    SearchBudget,
    Workload,
)
from llm_d_lens.estimate_tools.service import default_estimator
from llm_d_lens.hardware.models import HardwareProfile
from llm_d_lens.hardware.registry import all_profiles

from .facts import PlanningEvidence, ResolvedPlanningFacts, _public_rag_hardware
from .models import AgenticDeploymentCreateRequest
from .planner import AICCandidatePrediction, PlannedCandidate, PlanningFacts

logger = logging.getLogger(__name__)
_diag_logger = logging.getLogger("uvicorn.error")

_DEFAULT_RUN_CONTROLS = RunControls(seed=1, num_requests=64, horizon_s=60.0)
_OBJECTIVE_TARGETS = {
    "balanced": "throughput_per_gpu",
    "latency": "e2e_latency",
    "throughput": "throughput",
    "cost": "min_gpus",
    "reliability": "min_gpus",
}


def _resolve_fallback_estimate_hardware(overview: dict[str, Any]) -> tuple[HardwareProfile, str, str] | None:
    """Fall back to AIC-style single-system hardware resolution when strict RAG matching fails."""
    accelerators = (overview.get("hardware") or {}).get("accelerators") or []
    active = [item for item in accelerators if item.get("gpuCount", 0) > 0] or list(accelerators)
    if not active:
        return None
    profiles_by_id = {profile.id: profile for profile in all_profiles()}
    matched_profiles: list[HardwareProfile] = []
    all_models: list[str] = []
    for item in active:
        profile = profiles_by_id.get(item.get("id"))
        if profile is None:
            return None
        matched_profiles.append(profile)
        all_models.extend(m.strip() for m in item.get("models") or [] if isinstance(m, str) and m.strip())
    if len({p.id for p in matched_profiles}) != 1:
        return None
    profile = matched_profiles[0]
    system = profile.planning.aic_system_for_models(all_models)
    if not system:
        return None
    families = {name.lower() for name in profile.planning.model_family_names}
    non_family_models = {m for m in all_models if m.lower() not in families}
    hardware_model = sorted(non_family_models)[0] if len(non_family_models) == 1 else system
    return profile, hardware_model, system


def resolve_estimate_hardware(resolved: ResolvedPlanningFacts) -> Hardware | None:
    """Resolve a tool-neutral Hardware contract from the planning cluster snapshot."""
    if resolved.facts.free_gpu_count < 1:
        _diag_logger.info("event=estimate_hardware_skipped reason=no_free_gpus free_gpu_count=%d", resolved.facts.free_gpu_count)
        return None
    discovered = _public_rag_hardware(resolved.cluster_snapshot)
    if discovered is not None:
        profile, hardware_model = discovered
        _diag_logger.info(
            "event=estimate_hardware_resolved source=public_rag profile_id=%s hardware_model=%s devices_per_node=%d",
            profile.id,
            hardware_model,
            resolved.facts.free_gpu_count,
        )
    else:
        fallback = _resolve_fallback_estimate_hardware(resolved.cluster_snapshot)
        if fallback is None:
            hw = resolved.cluster_snapshot.get("hardware") or {}
            acc_summary = [
                {
                    "id": item.get("id"),
                    "gpuCount": item.get("gpuCount"),
                    "models": item.get("models"),
                }
                for item in (hw.get("accelerators") or [])
            ]
            _diag_logger.info(
                "event=estimate_hardware_skipped reason=unresolved_cluster_hardware accelerators=%s",
                acc_summary or hw.get("accelerator") or hw.get("product") or "unknown",
            )
            return None
        profile, hardware_model, aic_system = fallback
        _diag_logger.info(
            "event=estimate_hardware_resolved source=aic_system_fallback profile_id=%s hardware_model=%s "
            "aic_system=%s devices_per_node=%d",
            profile.id,
            hardware_model,
            aic_system,
            resolved.facts.free_gpu_count,
        )
    return Hardware(
        profile_id=profile.id,
        model=hardware_model,
        nodes=1,
        devices_per_node=resolved.facts.free_gpu_count,
    )


def build_estimate_workload(facts: PlanningFacts) -> Workload:
    """Build a constant synthetic Workload from planning facts."""
    profile = facts.workload_profile
    input_tokens = int(profile.mean_input_tokens) if profile and profile.mean_input_tokens else DEFAULT_INPUT_TOKENS
    output_tokens = int(profile.mean_output_tokens) if profile and profile.mean_output_tokens else DEFAULT_OUTPUT_TOKENS
    shared_prefix_ratio = (
        profile.shared_prefix_ratio
        if profile and profile.shared_prefix_ratio is not None
        else (
            facts.shared_prefix_ratio
            if facts.shared_prefix_ratio > 0
            else min(1.0, max(0.5, 16 / input_tokens))
        )
    )
    prefix_tokens = int(round(input_tokens * shared_prefix_ratio)) if shared_prefix_ratio > 0 else 0
    if input_tokens > 1:
        prefix_tokens = min(prefix_tokens, input_tokens - 1)
    else:
        prefix_tokens = 0
    request_rate = profile.request_rate if profile else None
    concurrency = int(profile.concurrency) if profile and profile.concurrency is not None else None
    if request_rate is None and concurrency is None:
        concurrency = 1
    return Workload(
        distribution="constant",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        request_rate=request_rate,
        concurrency=concurrency,
        prefix_tokens=prefix_tokens,
        input_includes_prefix=True,
    )


def _build_objective(facts: PlanningFacts) -> Objective:
    if facts.objective == "latency":
        metric = MetricDefinition(
            name="e2e_ms",
            unit="ms",
            statistic="mean",
            formula="e2e_ms",
            population="completed_requests",
            window="simulated",
        )
        direction = "minimize"
    else:
        metric = MetricDefinition(
            name="output_tokens_per_sec",
            unit="tokens/s",
            statistic="mean",
            formula="output_tokens_per_sec",
            population="completed_requests",
            window="simulated",
        )
        direction = "maximize"
    return Objective(
        metric=metric,
        direction=direction,
        tie_breaks=["device_count", "configuration_fingerprint"],
    )


def _build_joint_offload_grid(
    facts: PlanningFacts,
    *,
    allow_cpu_offload: bool,
    require_cpu_offload: bool,
) -> list[KVOffload | None]:
    if not allow_cpu_offload:
        return []
    budget_gib = min(8.0, facts.cpu_buffer_gib * 0.5 / max(1, facts.free_gpu_count))
    if budget_gib < 1.0:
        return []
    variants: list[KVOffload | None] = [] if require_cpu_offload else [None]
    variants.append(KVOffload(tiers=[KVOffloadTier(tier="cpu_dram", bytes=int(round(budget_gib * (1024**3))))]))
    return variants


def build_recommendation_request(
    model: str,
    facts: PlanningFacts,
    hardware: Hardware,
    *,
    mode: str,
    cross_evaluations: int = 0,
    offloads: list[KVOffload | None] | None = None,
    prefix_routing: list[bool] | None = None,
    max_num_seqs: int | None = None,
    max_num_batched_tokens: int | None = None,
) -> RecommendationRequest:
    """Construct a RecommendationRequest for aggregated or disaggregated search."""
    max_gpus = facts.free_gpu_count
    tps = [tp for tp in (1, 2, 4, 8) if tp <= max_gpus] or [1]
    replicas = sorted({min(count, max_gpus) for count in (1, 2, 4, 8) if count <= max_gpus}) or [1]
    if mode == "agg":
        configuration = Configuration(mode="agg", engine="vllm", roles=[Role(role="colocated", tp=1, replicas=1)])
        space = RecommendationSpace(
            mode="find_configuration",
            tensor_parallel=tps,
            replicas=replicas,
            offloads=offloads or [],
            prefix_routing=prefix_routing or [],
        )
    else:
        configuration = Configuration(
            mode="disagg",
            engine="vllm",
            roles=[Role(role="prefill", tp=1, replicas=1), Role(role="decode", tp=1, replicas=1)],
        )
        space = RecommendationSpace(
            mode="find_configuration",
            role_grids={
                "prefill": RoleSearchGrid(tp=tps, replicas=replicas),
                "decode": RoleSearchGrid(tp=tps, replicas=replicas),
            },
            offloads=offloads or [],
            prefix_routing=prefix_routing or [],
        )
    sla_kwargs: dict[str, Any] = {}
    if facts.end_to_end_latency_slo_ms is not None:
        sla_kwargs["aisimulate_e2e_target_ms"] = facts.end_to_end_latency_slo_ms
    else:
        if facts.ttft_slo_ms is not None:
            sla_kwargs["aisimulate_ttft_target_ms"] = facts.ttft_slo_ms
        if facts.tpot_slo_ms is not None:
            sla_kwargs["aisimulate_tpot_target_ms"] = facts.tpot_slo_ms
    if mode == "agg":
        valid_topologies = sum(1 for tp in tps for replica_count in replicas if tp * replica_count <= max_gpus)
        blis_grid = (
            max(1, valid_topologies)
            * max(1, len(offloads or []))
            * max(1, len(prefix_routing or []))
        )
    else:
        valid_topologies = sum(
            1
            for p_tp in tps
            for p_r in replicas
            for d_tp in tps
            for d_r in replicas
            if p_tp * p_r + d_tp * d_r <= max_gpus
        )
        blis_grid = (
            max(1, valid_topologies)
            * max(1, len(offloads or []))
            * max(1, len(prefix_routing or []))
        )
    disagg_cross_only = mode == "disagg" and blis_grid > 256
    effective_cross = max(cross_evaluations, 6) if (disagg_cross_only and cross_evaluations > 0) else cross_evaluations
    max_evaluations = min(2048, max(16, blis_grid * 2 + effective_cross))
    return RecommendationRequest(
        tools=["aisimulate", "blis"],
        skip_blis_search=disagg_cross_only,
        model=Model(name=model),
        hardware=hardware,
        configuration=configuration,
        workload=build_estimate_workload(facts),
        constraints=Constraints(max_devices=max_gpus),
        run=_DEFAULT_RUN_CONTROLS,
        objective=_build_objective(facts),
        budget=SearchBudget(
            max_evaluations=max_evaluations,
            parallelism=4,
            wall_duration_s=120.0,
            cross_evaluations=effective_cross,
        ),
        space=space,
        aisimulate_target=_OBJECTIVE_TARGETS[facts.objective],
        aisimulate_context_length=facts.context_length,
        aisimulate_gpu_memory_utilization=facts.gpu_memory_utilization,
        aisimulate_max_num_seqs=max_num_seqs,
        aisimulate_max_num_batched_tokens=max_num_batched_tokens,
        **sla_kwargs,
    )


def _allowed_modes(request: AgenticDeploymentCreateRequest, max_gpus: int) -> list[str]:
    requirements = request.requirements
    provider_ref = requirements.hard_constraints.get("providerRef") if requirements else None
    forbidden = set(requirements.forbidden_features) if requirements else set()
    required = set(requirements.required_features) if requirements else set()
    modes: list[str] = []
    if (
        provider_ref in {None, "optimized-baseline"}
        and not (required & {"pd_disaggregation", "transfer"})
        and max_gpus >= 1
    ):
        modes.append("agg")
    if (
        provider_ref in {None, "pd-disaggregation"}
        and not (forbidden & {"pd_disaggregation", "transfer"})
        and max_gpus >= 2
    ):
        modes.append("disagg")
    return modes


def _metric_value(evaluation: Evaluation, name: str) -> float | None:
    for metric in evaluation.metrics:
        if metric.name == name:
            return metric.value
    return None


def _prediction_from_evaluation(configuration: Configuration, evaluation: Evaluation) -> AICCandidatePrediction | None:
    roles = {role.role: role for role in configuration.roles}
    if configuration.mode == "agg":
        colocated = roles.get("colocated")
        if colocated is None:
            return None
        return AICCandidatePrediction(
            mode="agg",
            tensor_parallel_size=colocated.tp,
            replicas=colocated.replicas,
            ttft_ms=_metric_value(evaluation, "ttft_ms"),
            tpot_ms=_metric_value(evaluation, "tpot_ms"),
            throughput_tokens_per_sec=_metric_value(evaluation, "throughput_tokens_per_sec"),
        )
    prefill = roles.get("prefill")
    decode = roles.get("decode")
    if prefill is None or decode is None:
        return None
    return AICCandidatePrediction(
        mode="disagg",
        tensor_parallel_size=decode.tp,
        replicas=decode.replicas,
        prefill_tensor_parallel_size=prefill.tp,
        prefill_replicas=prefill.replicas,
        ttft_ms=_metric_value(evaluation, "ttft_ms"),
        tpot_ms=_metric_value(evaluation, "tpot_ms"),
        throughput_tokens_per_sec=_metric_value(evaluation, "throughput_tokens_per_sec"),
    )


async def recommend_via_estimate_service(
    request: AgenticDeploymentCreateRequest,
    resolved: ResolvedPlanningFacts,
    *,
    allow_cpu_offload: bool = False,
    allow_prefix_routing: bool = False,
    require_cpu_offload: bool = False,
) -> tuple[list[dict[str, Any]], list[AICCandidatePrediction], list[PlanningEvidence]]:
    """Run EstimateService.recommend for eligible modes, returning candidate specs and evidence."""
    hardware = resolve_estimate_hardware(resolved)
    if hardware is None:
        _diag_logger.info("event=estimate_recommend_skipped model=%s reason=hardware_unresolved", request.model)
        return [], [], []
    modes = _allowed_modes(request, resolved.facts.free_gpu_count)
    if not modes:
        _diag_logger.info(
            "event=estimate_recommend_skipped model=%s reason=no_allowed_modes free_gpus=%d",
            request.model,
            resolved.facts.free_gpu_count,
        )
        return [], [], []
    estimator = default_estimator()
    cross_evals = min(3, max(1, resolved.facts.max_candidates or 3))
    offloads = _build_joint_offload_grid(
        resolved.facts,
        allow_cpu_offload=allow_cpu_offload,
        require_cpu_offload=require_cpu_offload,
    )
    prefix_routing = [False, True] if allow_prefix_routing else []
    specs: list[dict[str, Any]] = []
    predictions: list[AICCandidatePrediction] = []
    evidence: list[PlanningEvidence] = []
    for mode in modes:
        rec_request = build_recommendation_request(
            request.model,
            resolved.facts,
            hardware,
            mode=mode,
            cross_evaluations=cross_evals,
            offloads=offloads,
            prefix_routing=prefix_routing,
            max_num_seqs=request.max_num_seqs,
            max_num_batched_tokens=request.max_num_batched_tokens,
        )
        result: RecommendationResult = await estimator.recommend(rec_request)
        searches_summary = ", ".join(
            f"{s.tool}:{s.status}" + (f"({s.reason.code})" if s.reason else "") for s in result.searches
        )
        cross_summary = (
            f"attempted={result.cross_evaluation.attempted},skipped={result.cross_evaluation.skipped},"
            f"stop={result.cross_evaluation.stop_reason}"
            if result.cross_evaluation
            else "disabled"
        )
        blis_statuses = [
            f"{ev.status}" + (f"({ev.error.code})" if ev.error else "")
            for cand in result.candidates
            for ev in cand.evaluations
            if ev.tool == "blis"
        ]
        _diag_logger.info(
            "event=estimate_recommend_result model=%s mode=%s outcome=%s candidates=%d searches=[%s] "
            "cross_eval=%s blis_evals=%s",
            request.model,
            mode,
            result.outcome,
            len(result.candidates),
            searches_summary,
            cross_summary,
            blis_statuses,
        )
        rec_evidence_id = f"estimate-recommend:{mode}"
        evidence.append(
            PlanningEvidence(
                id=rec_evidence_id,
                source="estimate_tools",
                status="available" if result.outcome != "failed" and result.candidates else "unavailable",
                details=result.model_dump(mode="json"),
            )
        )
        for rank, cand in enumerate(result.candidates):
            cfg = cand.effective_configuration.configuration
            roles = {role.role: role for role in cfg.roles}
            if cfg.mode == "agg":
                colocated = roles.get("colocated")
                if colocated is None:
                    continue
                proposal_fields = {
                    "provider_ref": "optimized-baseline",
                    "replicas": colocated.replicas,
                    "tensor_parallel_size": colocated.tp,
                    "prefill_replicas": None,
                    "prefill_tensor_parallel_size": None,
                    "native_cpu_cache_gib": (
                        round(cfg.offload.tiers[0].bytes / (1024**3), 3)
                        if cfg.offload and cfg.offload.tiers
                        else None
                    ),
                    "prefix_routing": (
                        bool(cfg.engine_settings["enable_prefix_caching"])
                        if isinstance(cfg.engine_settings.get("enable_prefix_caching"), bool)
                        else False
                    ),
                }
            else:
                prefill = roles.get("prefill")
                decode = roles.get("decode")
                if prefill is None or decode is None:
                    continue
                proposal_fields = {
                    "provider_ref": "pd-disaggregation",
                    "replicas": decode.replicas,
                    "tensor_parallel_size": decode.tp,
                    "prefill_replicas": prefill.replicas,
                    "prefill_tensor_parallel_size": prefill.tp,
                    "native_cpu_cache_gib": (
                        round(cfg.offload.tiers[0].bytes / (1024**3), 3)
                        if cfg.offload and cfg.offload.tiers
                        else None
                    ),
                    "prefix_routing": (
                        bool(cfg.engine_settings["enable_prefix_caching"])
                        if isinstance(cfg.engine_settings.get("enable_prefix_caching"), bool)
                        else False
                    ),
                }
            cand_evidence_ids = [rec_evidence_id]
            aisim_eval = next(
                (ev for ev in cand.evaluations if ev.tool == "aisimulate" and ev.status == "succeeded"),
                None,
            )
            if aisim_eval is not None:
                pred = _prediction_from_evaluation(cfg, aisim_eval)
                if pred is not None:
                    predictions.append(pred)
            blis_eval = next((ev for ev in cand.evaluations if ev.tool == "blis"), None)
            if blis_eval is not None:
                blis_ev_id = f"estimate:blis:{blis_eval.configuration_fingerprint}"
                cand_evidence_ids.append(blis_ev_id)
                evidence.append(
                    PlanningEvidence(
                        id=blis_ev_id,
                        source="blis",
                        status=blis_eval.status,
                        details=blis_eval.model_dump(mode="json"),
                    )
                )
            used_gpus = sum(role.device_count for role in cfg.roles)
            opt_score = _metric_value(aisim_eval, "optimization_score") if aisim_eval is not None else None
            specs.append(
                {
                    **proposal_fields,
                    "evidence_ids": cand_evidence_ids,
                    "mode": mode,
                    "rank": rank,
                    "used_gpus": used_gpus,
                    "optimization_score": opt_score,
                    "has_aisimulate": aisim_eval is not None,
                    "has_blis": blis_eval is not None,
                    "blis_status": blis_eval.status if blis_eval is not None else None,
                    "slo_annotations": [ann.model_dump(mode="json") for ann in cand.slo_annotations]
                    if cand.slo_annotations
                    else None,
                }
            )
    return specs, predictions, evidence


def build_blis_estimate_request(
    model: str,
    candidate: PlannedCandidate,
    resolved: ResolvedPlanningFacts,
) -> EstimateRequest | None:
    """Build a single-point BLIS EstimateRequest for a PlannedCandidate."""
    hardware = resolve_estimate_hardware(resolved)
    if hardware is None:
        return None
    if candidate.provider_ref == "pd-disaggregation" and candidate.prefill_replicas and candidate.prefill_tensor_parallel_size:
        configuration = Configuration(
            mode="disagg",
            engine="vllm",
            roles=[
                Role(
                    role="prefill",
                    tp=candidate.prefill_tensor_parallel_size,
                    replicas=candidate.prefill_replicas,
                ),
                Role(
                    role="decode",
                    tp=candidate.tensor_parallel_size,
                    replicas=candidate.replicas,
                ),
            ],
        )
    else:
        configuration = Configuration(
            mode="agg",
            engine="vllm",
            roles=[
                Role(
                    role="colocated",
                    tp=candidate.tensor_parallel_size,
                    replicas=candidate.replicas,
                )
            ],
        )
    if candidate.native_cpu_cache_gib is not None:
        configuration.offload = KVOffload(
            tiers=[KVOffloadTier(tier="cpu_dram", bytes=int(round(candidate.native_cpu_cache_gib * (1024**3))))]
        )
    return EstimateRequest(
        tools=["blis"],
        model=Model(name=model),
        hardware=hardware,
        configuration=configuration,
        workload=build_estimate_workload(resolved.facts),
        constraints=Constraints(max_devices=resolved.facts.free_gpu_count),
        run=_DEFAULT_RUN_CONTROLS,
    )


async def verify_candidate_with_blis(
    model: str,
    candidate: PlannedCandidate,
    resolved: ResolvedPlanningFacts,
) -> PlanningEvidence | None:
    """Run single-point BLIS verification via EstimateService.estimate for one candidate."""
    estimate_request = build_blis_estimate_request(model, candidate, resolved)
    if estimate_request is None:
        _diag_logger.info("event=blis_verify_skipped candidate=%s model=%s reason=hardware_unresolved", candidate.id, model)
        return None
    try:
        batch = await default_estimator().estimate(estimate_request)
    except Exception as error:
        _diag_logger.info(
            "event=blis_verify_skipped candidate=%s model=%s reason=exception error=%s",
            candidate.id,
            model,
            error,
        )
        return None
    blis_eval = next((ev for ev in batch.evaluations if ev.tool == "blis"), None)
    if blis_eval is None:
        _diag_logger.info("event=blis_verify_skipped candidate=%s model=%s reason=no_blis_evaluation", candidate.id, model)
        return None
    _diag_logger.info(
        "event=blis_verify_result candidate=%s model=%s evidence_id=estimate:blis:%s status=%s error_code=%s",
        candidate.id,
        model,
        blis_eval.configuration_fingerprint,
        blis_eval.status,
        blis_eval.error.code if blis_eval.error else None,
    )
    return PlanningEvidence(
        id=f"estimate:blis:{blis_eval.configuration_fingerprint}",
        source="blis",
        status=blis_eval.status,
        details=blis_eval.model_dump(mode="json"),
    )
