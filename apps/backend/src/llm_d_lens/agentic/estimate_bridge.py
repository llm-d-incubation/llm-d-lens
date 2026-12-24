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

from .facts import PlanningEvidence, ResolvedPlanningFacts, _public_rag_hardware
from .models import AgenticDeploymentCreateRequest
from .planner import AICCandidatePrediction, PlannedCandidate, PlanningFacts

logger = logging.getLogger(__name__)

_DEFAULT_RUN_CONTROLS = RunControls(seed=1, num_requests=64, horizon_s=60.0)
_OBJECTIVE_TARGETS = {
    "balanced": "throughput_per_gpu",
    "latency": "e2e_latency",
    "throughput": "throughput",
    "cost": "min_gpus",
    "reliability": "min_gpus",
}


def resolve_estimate_hardware(resolved: ResolvedPlanningFacts) -> Hardware | None:
    """Resolve a tool-neutral Hardware contract from the planning cluster snapshot."""
    if resolved.facts.free_gpu_count < 1:
        return None
    discovered = _public_rag_hardware(resolved.cluster_snapshot)
    if discovered is None:
        return None
    profile, hardware_model = discovered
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
        else facts.shared_prefix_ratio
    )
    prefix_tokens = int(round(input_tokens * shared_prefix_ratio)) if shared_prefix_ratio > 0 else 0
    if input_tokens > 1:
        prefix_tokens = min(prefix_tokens, input_tokens - 1)
    else:
        prefix_tokens = 0
    request_rate = profile.request_rate if profile else None
    concurrency = profile.concurrency if profile else None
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


def build_recommendation_request(
    model: str,
    facts: PlanningFacts,
    hardware: Hardware,
    *,
    mode: str,
    cross_evaluations: int = 0,
) -> RecommendationRequest:
    """Construct a RecommendationRequest for aggregated or disaggregated non-joint search."""
    max_gpus = facts.free_gpu_count
    tps = [tp for tp in (1, 2, 4, 8) if tp <= max_gpus] or [1]
    replicas = sorted({min(count, max_gpus) for count in (1, 2, 4, 8) if count <= max_gpus}) or [1]
    if mode == "agg":
        configuration = Configuration(mode="agg", engine="vllm", roles=[Role(role="colocated", tp=1, replicas=1)])
        space = RecommendationSpace(mode="find_configuration", tensor_parallel=tps, replicas=replicas)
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
        )
    sla_kwargs: dict[str, Any] = {}
    if facts.end_to_end_latency_slo_ms is not None:
        sla_kwargs["aisimulate_e2e_target_ms"] = facts.end_to_end_latency_slo_ms
    else:
        if facts.ttft_slo_ms is not None:
            sla_kwargs["aisimulate_ttft_target_ms"] = facts.ttft_slo_ms
        if facts.tpot_slo_ms is not None:
            sla_kwargs["aisimulate_tpot_target_ms"] = facts.tpot_slo_ms
    return RecommendationRequest(
        tools=["aisimulate", "blis"],
        model=Model(name=model),
        hardware=hardware,
        configuration=configuration,
        workload=build_estimate_workload(facts),
        constraints=Constraints(max_devices=max_gpus),
        run=_DEFAULT_RUN_CONTROLS,
        objective=_build_objective(facts),
        budget=SearchBudget(
            max_evaluations=16,
            parallelism=4,
            wall_duration_s=60.0,
            cross_evaluations=cross_evaluations if mode == "agg" else 0,
        ),
        space=space,
        aisimulate_target=_OBJECTIVE_TARGETS[facts.objective],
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
) -> tuple[list[dict[str, Any]], list[AICCandidatePrediction], list[PlanningEvidence]]:
    """Run EstimateService.recommend for eligible non-joint modes, returning candidate specs and evidence."""
    hardware = resolve_estimate_hardware(resolved)
    if hardware is None:
        return [], [], []
    modes = _allowed_modes(request, resolved.facts.free_gpu_count)
    if not modes:
        return [], [], []
    estimator = default_estimator()
    cross_evals = min(3, max(1, resolved.facts.max_candidates or 3))
    specs: list[dict[str, Any]] = []
    predictions: list[AICCandidatePrediction] = []
    evidence: list[PlanningEvidence] = []
    for mode in modes:
        rec_request = build_recommendation_request(
            request.model,
            resolved.facts,
            hardware,
            mode=mode,
            cross_evaluations=cross_evals if mode == "agg" else 0,
        )
        result: RecommendationResult = await estimator.recommend(rec_request)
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
            specs.append(
                {
                    **proposal_fields,
                    "evidence_ids": cand_evidence_ids,
                    "mode": mode,
                    "rank": rank,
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
        return None
    try:
        batch = await default_estimator().estimate(estimate_request)
    except Exception as error:
        logger.info("Single-point BLIS verification skipped for candidate %s: %s", candidate.id, error)
        return None
    blis_eval = next((ev for ev in batch.evaluations if ev.tool == "blis"), None)
    if blis_eval is None:
        return None
    return PlanningEvidence(
        id=f"estimate:blis:{blis_eval.configuration_fingerprint}",
        source="blis",
        status=blis_eval.status,
        details=blis_eval.model_dump(mode="json"),
    )
