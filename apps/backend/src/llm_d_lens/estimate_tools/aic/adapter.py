"""Translate shared requests without changing AISimulate's legacy behavior."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import math
import re
from importlib.metadata import PackageNotFoundError, version
from itertools import product

from llm_d_lens.hardware.errors import HardwareProfileNotFoundError
from llm_d_lens.hardware.registry import get_profile

from ..models import (
    Candidate,
    Capability,
    Configuration,
    EffectiveConfiguration,
    EffectiveInputs,
    EstimateRequest,
    Evaluation,
    Metric,
    Problem,
    RecommendationRequest,
    Request,
    ToolRecommendations,
    ToolSupport,
)
from . import service
from .models import AICEstimateRequest, AICRequest

PROFILE_ID = "aisimulate-engine-replay-v1"
logger = logging.getLogger(__name__)


def capabilities() -> list[Capability]:
    return [
        Capability(operation="native_recommendation", enabled=True),
        Capability(operation="native_exact", enabled=True),
        Capability(operation="replay", enabled=True),
        Capability(operation="managed_sweep", enabled=False, reason="AISimulate retains native recommendation"),
    ]


def availability() -> ToolSupport:
    available = importlib.util.find_spec("aisim") is not None
    return ToolSupport(
        tool="aisimulate",
        runtime_profile=PROFILE_ID,
        available=available,
        status="unknown" if available else "unavailable",
        capabilities=capabilities(),
        reason=None if available else Problem(code="missing_dependency", message="AISimulate is not installed"),
    )


_SAFE_REPLAY_ERROR_RE = re.compile(
    r"^no KV budget:\s*non-KV memory \(\d+\s*bytes\) meets/exceeds the KV-cache memory limit \(capacity=\d+\s*bytes\)$"
)


def _sanitize_replay_error(error: Exception) -> str:
    """Return a sanitized user-facing replay error message for allowlisted diagnostics."""
    if not isinstance(error, service.AICError):
        return "AISimulate engine replay failed"
    detail = " ".join(str(error).split())
    if _SAFE_REPLAY_ERROR_RE.match(detail):
        return f"AISimulate engine replay failed: {detail}"
    return "AISimulate engine replay failed"


def _hardware_sku(profile_id: str, hardware_model: str | None) -> str | None:
    """Resolve an AISimulate hardware SKU from a Lens hardware profile ID."""
    try:
        profile = get_profile(profile_id)
    except HardwareProfileNotFoundError:
        return None
    return profile.planning.aic_system_for_models([hardware_model])


def system_name(request: Request) -> str | None:
    return _hardware_sku(request.hardware.profile_id, request.hardware.model)


def replay_engine_settings(request: Request, role: str | None = None, *, overrides_only: bool = False) -> dict:
    settings = {
        key: value
        for key, value in request.configuration.engine_settings.items()
        if key not in (*service.BATCH_SIZE_FIELDS, "prefill", "decode")
    }
    if role is not None:
        overrides = request.configuration.engine_settings.get(role, {}) if role != "colocated" else {}
        if not isinstance(overrides, dict):
            raise ValueError(f"{role} engine settings must be an object")
        if role == "decode":
            settings.pop("enable_chunked_prefill", None)
        if role == "decode" and "enable_chunked_prefill" in overrides:
            raise ValueError("enable_chunked_prefill cannot be set for decode")
        overrides = dict(overrides)
        topology = next(item for item in request.configuration.roles if item.role == role)
        if topology.expert_parallel:
            cp_size = overrides.get("cp_size", settings.get("cp_size", 1))
            if type(cp_size) is not int or cp_size < 1:
                raise ValueError("cp_size must be a positive integer")
            width = topology.tp * topology.dp * cp_size
            if width == 1:
                raise ValueError("expert_parallel requires more than one rank per pipeline stage")
            for key, expected in {"moe_tp_size": 1, "moe_ep_size": width}.items():
                if overrides.get(key, settings.get(key, expected)) != expected:
                    raise ValueError(f"expert_parallel conflicts with explicit {key}")
                overrides[key] = expected
        if overrides_only:
            return overrides
        settings.update(overrides)
    for name, value in (("precision", request.model.precision), ("quantization", request.model.quantization)):
        if value is None:
            continue
        value = value.lower()
        if name == "precision":
            if value not in {"bf16", "bfloat16"}:
                raise ValueError("AISimulate model precision supports bfloat16; use dtype settings for quantization")
            value = "bfloat16"
        if name == "precision" and request.model.quantization is not None:
            continue
        if "gemm_dtype" in settings and settings["gemm_dtype"] != value:
            raise ValueError(f"{name} conflicts with gemm_dtype")
        settings["gemm_dtype"] = value
    return settings


def representation_problem(request: Request) -> Problem | None:
    configuration, workload = request.configuration, request.workload
    is_estimate = isinstance(request, EstimateRequest)
    vllm_replay = is_estimate and configuration.engine == "vllm"
    sglang_replay = is_estimate and configuration.engine == "sglang"
    if configuration.pod_placement is not None:
        return Problem(code="placement_not_representable", message="AISimulate cannot represent Pod placement")
    if configuration.offload is not None:
        if not is_estimate:
            return Problem(code="offload_not_representable", message="AISimulate search cannot verify KV offloading")
        if configuration.engine != "vllm":
            return Problem(
                code="offload_not_representable", message="AISimulate KV offloading is only supported for vLLM"
            )
    if request.runtime_profiles.get("aisimulate", PROFILE_ID) != PROFILE_ID:
        return Problem(code="unknown_runtime_profile", message="Unknown AISimulate runtime profile")
    if system_name(request) is None:
        return Problem(code="hardware_mapping_missing", message="No AISimulate mapping for this hardware profile/model")
    if not vllm_replay and (request.model.precision is not None or request.model.quantization is not None):
        return Problem(
            code="precision_mapping_missing", message="Explicit precision requires a verified AISimulate model mapping"
        )
    if any(configuration.engine_settings.get(name) is not None for name in service.BATCH_SIZE_FIELDS):
        return Problem(code="batch_size_not_supported", message=service.BATCH_SIZE_UNSUPPORTED)
    allowed_settings = set(service.BATCH_SIZE_FIELDS)
    if vllm_replay:
        allowed_settings |= service.VLLM_ENGINE_SETTINGS
    elif sglang_replay:
        allowed_settings |= service.SGLANG_CONTEXT_SETTINGS
    if (vllm_replay or sglang_replay) and configuration.mode == "disagg":
        allowed_settings |= {"prefill", "decode"}
    allowed_router = vllm_replay and configuration.router_settings == {"policy": "round_robin"}
    if (
        (not vllm_replay and configuration.engine_version is not None)
        or configuration.engine_settings.keys() - allowed_settings
        or (configuration.router_settings and not allowed_router)
    ):
        return Problem(
            code="settings_not_representable", message="AIC cannot verify these explicit engine/router settings"
        )
    if vllm_replay or sglang_replay:
        try:
            settings_by_role = (
                [replay_engine_settings(request, "colocated")]
                if configuration.mode == "agg"
                else [replay_engine_settings(request, role) for role in ("prefill", "decode")]
            )
        except ValueError as error:
            return Problem(code="precision_mapping_missing", message=str(error))
        for settings in settings_by_role:
            if sglang_replay and settings.keys() - service.SGLANG_CONTEXT_SETTINGS:
                return Problem(code="settings_not_representable", message="SGLang replay only accepts context settings")
            if configuration.offload is not None and settings.get("enable_prefix_caching") is False:
                return Problem(
                    code="offload_not_representable",
                    message="AISimulate KV offloading requires prefix caching to be enabled",
                )
            if problem := service.vllm_settings_problem(settings):
                return Problem(code="settings_not_representable", message=problem)
    distributions = ("native_mean", "constant", "native_random") if is_estimate else ("native_mean",)
    if workload.distribution not in distributions or (not is_estimate and workload.prefix_tokens):
        return Problem(
            code="workload_not_representable",
            message="AISimulate cannot represent this workload distribution/prefix",
        )
    supported_controls = {"num_requests", "seed", "horizon_s"} if is_estimate else set()
    controls = request.run.model_dump(exclude=supported_controls, exclude_none=True)
    if controls:
        operation = "engine replay estimate" if is_estimate else "recommendation"
        return Problem(
            code="run_controls_not_representable",
            message=f"AISimulate {operation} does not support these run controls: {', '.join(sorted(controls))}",
        )
    if not vllm_replay and any(role.expert_parallel or role.dp != 1 for role in configuration.roles):
        return Problem(code="parallelism_not_representable", message="AISimulate cannot verify DP or EP settings")
    if not vllm_replay and any(role.pp != 1 for role in configuration.roles):
        return Problem(code="parallelism_not_representable", message="AISimulate cannot verify this PP topology")
    if is_estimate and request.run.num_requests is not None and not 1 <= request.run.num_requests <= 100000:
        return Problem(
            code="run_controls_not_representable", message="Engine replay requires between 1 and 100000 requests"
        )
    return None


def legacy_request(request: Request) -> AICRequest:
    return AICRequest(
        model_name=request.model.name,
        gpu_count=min(request.hardware.device_count, 128),
        aic_system_name=system_name(request) or "unmapped",
        aic_backend_name=request.configuration.engine,
        mean_input_tokens=request.workload.input_tokens,
        mean_output_tokens=request.workload.output_tokens,
        target_concurrency=request.workload.concurrency,
        target_request_rate=request.workload.request_rate,
    )


async def support(request: Request) -> ToolSupport:
    result = availability()
    problem = representation_problem(request)
    if problem:
        return result.model_copy(update={"status": "unsupported", "matching": "unsupported", "reason": problem})
    if not result.available:
        return result
    probe = legacy_request(request)
    try:
        response = await service.check_support(probe)
    except service.AICError as error:
        logging.getLogger(__name__).exception(
            "AISimulate support probe failed for model=%r system=%r backend=%r",
            probe.model_name,
            probe.aic_system_name,
            probe.aic_backend_name,
        )
        return result.model_copy(
            update={
                "status": "unknown",
                "reason": Problem(
                    code="support_probe_failed",
                    message=(
                        error.public_message or "AISimulate support probe failed. Check the backend logs for details."
                    ),
                ),
            }
        )
    matched = response.agg_supported if request.configuration.mode == "agg" else response.disagg_supported
    return result.model_copy(
        update={
            "status": "supported" if matched else "unsupported",
            "matching": "matched" if matched else "unsupported",
            "reason": None
            if matched
            else Problem(
                code="model_backend_unsupported", message="AISimulate does not support this model/backend/serving mode"
            ),
        }
    )


async def search_native(request: AICRequest):
    return await service.search(request)


RECOMMENDATION_DTYPES = {
    "gemm_dtype": "gemm_quant_mode",
    "moe_dtype": "moe_quant_mode",
    "fmha_dtype": "fmha_quant_mode",
    "kv_cache_dtype": "kvcache_quant_mode",
    "comm_dtype": "comm_quant_mode",
}
RECOMMENDATION_SCHEDULER = {
    "max_num_seqs",
    "max_num_batched_tokens",
    "gpu_memory_utilization",
    "block_size",
    "enable_prefix_caching",
    "num_gpu_blocks",
    "kv_cache_bytes_per_token",
    "host_offload",
}
SEARCHABLE_ENGINE_SETTINGS = {
    "max_num_seqs",
    "max_num_batched_tokens",
    "block_size",
    "gpu_memory_utilization",
}
RECOMMENDATION_DISAGG_SETTINGS = {
    "kv_transfer_bytes_per_token",
    "kv_transfer_bandwidth",
    "kv_transfer_timing_mode",
}
RECOMMENDATION_BACKEND_SETTINGS = {
    "moe_backend",
    "attention_backend",
    "moe_kernel_source",
    "enable_eplb",
    "wideep_num_slots",
    "speculation",
    *RECOMMENDATION_DISAGG_SETTINGS,
}


def _validate_backend_setting(key: str, value: object, *, mode: str):
    """Validate and normalize a SearchSpace-level AISimulate backend or P/D setting."""
    if key in RECOMMENDATION_DISAGG_SETTINGS and mode != "disagg":
        raise ValueError(f"{key} requires P/D serving")
    if key in {"moe_backend", "attention_backend", "moe_kernel_source", "kv_transfer_timing_mode"}:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Unsupported AISimulate value for {key}")
        return value
    if key == "enable_eplb":
        if not isinstance(value, bool):
            raise ValueError("Unsupported AISimulate value for enable_eplb")
        return value
    if key == "wideep_num_slots":
        if type(value) is not int or value <= 0:
            raise ValueError("Unsupported AISimulate value for wideep_num_slots")
        return value
    if key == "speculation":
        from aisim.config.engine import NgramSpeculationConfig

        return NgramSpeculationConfig.model_validate(value).model_dump(mode="json")
    if key == "kv_transfer_bytes_per_token":
        if not ((type(value) is int and value > 0) or (isinstance(value, str) and value.strip())):
            raise ValueError("Unsupported AISimulate value for kv_transfer_bytes_per_token")
        return value
    if key == "kv_transfer_bandwidth":
        if type(value) not in (int, float) or value <= 0:
            raise ValueError("Unsupported AISimulate value for kv_transfer_bandwidth")
        return value
    raise ValueError(f"Unsupported AISimulate value for {key}")


def _validate_searchable_engine_grid(grid: dict[str, list], *, scope: str) -> None:
    """Validate searchable per-role/global engine setting axes."""
    if unsupported := grid.keys() - SEARCHABLE_ENGINE_SETTINGS:
        raise ValueError(f"AISimulate cannot search {scope} engine settings: {', '.join(sorted(unsupported))}")
    for key, values in grid.items():
        for item in values:
            if problem := service.vllm_settings_problem({key: item}):
                raise ValueError(problem)


def recommendation_settings(request: RecommendationRequest) -> tuple[dict, dict]:
    declared = request.configuration.engine_settings
    fixed = {key: value for key, value in declared.items() if key not in {"prefill", "decode"}}
    accepted = (
        RECOMMENDATION_SCHEDULER
        | RECOMMENDATION_DTYPES.keys()
        | RECOMMENDATION_BACKEND_SETTINGS
        | {"enable_chunked_prefill"}
    )
    if unsupported := fixed.keys() - accepted:
        raise ValueError(f"AISimulate recommendation cannot pin engine settings: {', '.join(sorted(unsupported))}")
    if request.configuration.engine != "vllm" and request.configuration.engine_version is not None:
        raise ValueError("AISimulate recommendation engine_version requires vLLM")
    if "speculation" in fixed and request.configuration.engine != "vllm":
        raise ValueError("AISimulate recommendation speculation requires vLLM")
    allowed_router = request.configuration.engine == "vllm" and request.configuration.router_settings == {
        "policy": "round_robin"
    }
    if request.configuration.router_settings and not allowed_router:
        raise ValueError("AISimulate recommendation cannot verify these router settings")
    if request.configuration.engine != "vllm" and (request.model.precision or request.model.quantization):
        raise ValueError("Explicit recommendation precision requires vLLM")
    for field in ("precision", "quantization"):
        value = getattr(request.model, field)
        if value is None:
            continue
        dtype = "bfloat16" if value.lower() == "bf16" else value.lower()
        if (problem := service.vllm_settings_problem({"gemm_dtype": dtype})) is not None:
            raise ValueError(problem)
        if field == "precision" and request.model.quantization is not None:
            if dtype not in {"bfloat16", request.model.quantization.lower()}:
                raise ValueError("Model precision conflicts with quantization")
            continue
        if fixed.setdefault("gemm_dtype", dtype) != dtype:
            raise ValueError("Model precision or quantization conflicts with gemm_dtype")
    if problem := service.vllm_settings_problem(
        {
            key: value
            for key, value in fixed.items()
            if key not in RECOMMENDATION_BACKEND_SETTINGS and key != "host_offload"
        }
    ):
        raise ValueError(problem)
    if "host_offload" in fixed:
        fixed["host_offload"] = service.parse_host_offload(fixed["host_offload"]).model_dump(mode="json")
    options = {native: fixed[key] for key, native in RECOMMENDATION_DTYPES.items() if key in fixed}
    for key in RECOMMENDATION_BACKEND_SETTINGS & fixed.keys():
        normalized = _validate_backend_setting(key, fixed[key], mode=request.configuration.mode)
        fixed[key] = normalized
        options[key] = normalized
    if "enable_chunked_prefill" in fixed:
        options["enable_chunked_prefill"] = fixed["enable_chunked_prefill"]
    if request.configuration.engine_version is not None:
        options["backend_version"] = request.configuration.engine_version
    if request.configuration.mode == "agg" and ({"prefill", "decode"} & declared.keys()):
        raise ValueError("Per-role settings require P/D serving")
    _validate_searchable_engine_grid(request.space.engine_settings, scope="space")
    for role in request.configuration.roles:
        overrides = declared.get(role.role, {}) if role.role != "colocated" else {}
        if not isinstance(overrides, dict) or overrides.keys() - RECOMMENDATION_SCHEDULER:
            raise ValueError(f"AISimulate recommendation cannot pin these {role.role} settings")
        settings = {key: value for key, value in {**fixed, **overrides}.items() if key in RECOMMENDATION_SCHEDULER}
        if problem := service.vllm_settings_problem(
            {key: value for key, value in settings.items() if key != "host_offload"}
        ):
            raise ValueError(problem)
        if "host_offload" in settings:
            if "host_offload" in overrides:
                settings["host_offload"] = service.parse_host_offload(overrides["host_offload"]).model_dump(mode="json")
            if request.configuration.engine != "vllm" or "kv_cache_bytes_per_token" not in settings:
                raise ValueError("host_offload requires vLLM and kv_cache_bytes_per_token for the same role")
        prefix = "agg" if role.role == "colocated" else role.role
        for key, value in settings.items():
            native = {"kv_cache_bytes_per_token": "kv_bytes_per_token", "host_offload": "native_host_offload"}.get(
                key, key
            )
            options[f"{prefix}_{native}"] = [value] if key in {"max_num_seqs", "max_num_batched_tokens"} else value
        role_grid = request.space.role_grids.get(role.role)
        role_search = role_grid.engine_settings if role_grid is not None else {}
        _validate_searchable_engine_grid(role_search, scope=role.role)
        for key, values in {**request.space.engine_settings, **role_search}.items():
            options[f"{prefix}_{key}"] = list(values)
    return options, fixed


def _model_is_moe(model_name: str) -> bool:
    try:
        from aisim.sweeper.model_hw import check_is_moe

        return bool(check_is_moe(model_name))
    except Exception as error:
        logger.debug("Falling back to dense model assumption for %s: %s", model_name, error)
        return False


def recommendation_topologies(request: RecommendationRequest, gpu_count: int) -> dict:
    is_moe = _model_is_moe(request.model.name)
    domains = {}
    for role, axes in request.recommendation_axes().items():
        domains[role] = []
        for tp, pp, dp, replicas, ep in product(*(sorted(axis) for axis in axes.values())):
            if tp * pp * dp * replicas > gpu_count or (ep and tp * dp == 1):
                continue
            domains[role].append(
                {
                    "tp": tp,
                    "pp": pp,
                    "attention_dp": dp,
                    "replicas": replicas,
                    "moe_tp": 1 if ep or not is_moe else tp * dp,
                    "moe_ep": tp * dp if ep else 1,
                }
            )
    if not all(domains.values()):
        return {}
    mode = request.configuration.mode
    if request.space.mode == "find_capacity":
        shape = domains["colocated"][0] if mode == "agg" else {role: shapes[0] for role, shapes in domains.items()}
        return {"parallel_configs_by_mode": {mode: [shape]}}
    if mode == "agg":
        domains["agg"] = domains.pop("colocated")
    return {"parallel_custom_configs_by_mode": {mode: domains}}


async def recommend(request: RecommendationRequest) -> ToolRecommendations:
    available = availability()
    if not available.available:
        return ToolRecommendations(tool="aisimulate", status="unavailable", reason=available.reason)
    if request.runtime_profiles.get("aisimulate", PROFILE_ID) != PROFILE_ID:
        problem = Problem(code="unknown_runtime_profile", message="Unknown AISimulate runtime profile")
    elif system_name(request) is None:
        problem = Problem(code="hardware_mapping_missing", message="No AISimulate mapping for this hardware")
    elif request.configuration.offload or request.configuration.pod_placement:
        problem = Problem(
            code="inputs_not_representable", message="AISimulate search cannot verify generic offload or placement"
        )
    elif any(request.configuration.engine_settings.get(key) is not None for key in service.BATCH_SIZE_FIELDS):
        problem = Problem(code="batch_size_not_supported", message=service.BATCH_SIZE_UNSUPPORTED)
    else:
        problem = None
    if problem:
        return ToolRecommendations(tool="aisimulate", status="unsupported", reason=problem)

    workload, run = request.workload, request.run
    input_tokens = workload.input_tokens + (0 if workload.input_includes_prefix else workload.prefix_tokens)
    ratio = workload.random_range_ratio or 1.0
    if min(int(input_tokens * ratio), int(workload.output_tokens * ratio)) < 1 or (
        workload.prefix_tokens > int(input_tokens * ratio)
    ):
        return ToolRecommendations(
            tool="aisimulate",
            status="unsupported",
            reason=Problem(code="workload_not_representable", message="Invalid shortest token length or shared prefix"),
        )
    if (run.num_requests is not None and not 1 <= run.num_requests <= 100000) or (
        run.seed is not None and run.seed > 2**64 - 1
    ):
        return ToolRecommendations(
            tool="aisimulate",
            status="unsupported",
            reason=Problem(
                code="run_controls_not_representable", message="Invalid replay request count or random seed"
            ),
        )
    if request.space.offloads or request.space.prefix_routing:
        from .joint import recommend_joint

        return await recommend_joint(request, system_name(request), profile_id=PROFILE_ID)
    try:
        options, fixed = recommendation_settings(request)
    except ValueError as error:
        return ToolRecommendations(
            tool="aisimulate",
            status="unsupported",
            reason=Problem(code="settings_not_representable", message=str(error)),
        )

    native = legacy_request(request).model_copy(
        update={
            "gpu_count": min(request.hardware.device_count, request.constraints.max_devices or 128, 128),
            "mean_input_tokens": input_tokens,
            "ttft_target_ms": request.aisimulate_ttft_target_ms,
            "tpot_target_ms": request.aisimulate_tpot_target_ms,
            "max_evaluations": request.evaluation_limit("aisimulate"),
        }
    )
    mode = request.configuration.mode
    topologies = await asyncio.to_thread(recommendation_topologies, request, native.gpu_count)
    if not topologies:
        return ToolRecommendations(tool="aisimulate", status="succeeded", search_complete=True)
    load_domain = None
    if request.space.mode == "find_capacity":
        load_domain = (
            ("request_rate", sorted(request.space.request_rates))
            if request.space.request_rates
            else ("concurrency", sorted(request.space.concurrencies))
        )
    extra_search_options = {
        key: value
        for key, value in (
            ("database_mode", request.aisimulate_database_mode),
            ("estimation_mode", request.aisimulate_estimation_mode),
        )
        if value is not None
    }
    for role, profile_id in (
        ("prefill", request.aisimulate_prefill_hardware_profile_id),
        ("decode", request.aisimulate_decode_hardware_profile_id),
    ):
        if profile_id is None:
            continue
        if request.configuration.mode != "disagg":
            return ToolRecommendations(
                tool="aisimulate",
                status="unsupported",
                reason=Problem(
                    code="settings_not_representable",
                    message=f"aisimulate_{role}_hardware_profile_id requires P/D serving",
                ),
            )
        sku = _hardware_sku(profile_id, request.hardware.model)
        if sku is None:
            return ToolRecommendations(
                tool="aisimulate",
                status="unsupported",
                reason=Problem(
                    code="hardware_mapping_missing",
                    message=f"No AISimulate mapping for {role} hardware profile {profile_id}",
                ),
            )
        extra_search_options[f"{role}_hardware_sku"] = sku
    goal_options = {
        key: value
        for key, value in (
            ("target", request.aisimulate_target),
            ("pareto_objectives", request.aisimulate_pareto_objectives or None),
            ("strict_sla", request.aisimulate_strict_sla),
            ("min_goodput_rps", request.aisimulate_min_goodput_rps),
        )
        if value is not None
    }
    sweep_options = {
        key: value
        for key, value in (
            ("algorithm", request.aisimulate_sweep_algorithm),
            ("candidates_per_round", request.aisimulate_candidates_per_round),
            ("max_rounds", request.aisimulate_max_rounds),
            ("seed", request.aisimulate_sweep_seed),
        )
        if value is not None
    }
    response = service.search_sync(
        native,
        search_space={"deployment_mode": [mode], **topologies, **options, **extra_search_options},
        load_domain=load_domain,
        e2e_target_ms=request.aisimulate_e2e_target_ms,
        workload_options={
            "cached_prefix_tokens": workload.prefix_tokens,
            "random_range_ratio": ratio,
            **({"request_count": run.num_requests} if run.num_requests is not None else {}),
            **({"random_seed": run.seed, "arrival_seed": run.seed} if run.seed is not None else {}),
            **({"max_sim_time_ms": run.horizon_s * 1000} if run.horizon_s is not None else {}),
        },
        **({"goal_options": goal_options} if goal_options else {}),
        **({"sweep_options": sweep_options} if sweep_options else {}),
    )
    candidates = []
    for item in response.configs:
        settings = item["engine_configuration"]
        roles = []
        engine_settings = {
            key: value
            for key, value in fixed.items()
            if key in RECOMMENDATION_DTYPES or key in RECOMMENDATION_BACKEND_SETTINGS or key == "enable_chunked_prefill"
        }
        for key in RECOMMENDATION_BACKEND_SETTINGS & settings.keys():
            if settings[key] is not None:
                engine_settings[key] = settings[key]
        for role in ("colocated",) if mode == "agg" else ("prefill", "decode"):
            prefix = "" if role == "colocated" else f"{role}_"
            roles.append(
                {
                    "role": role,
                    "tp": item[f"{prefix}tp"],
                    "replicas": item[f"{prefix}replicas"],
                    "pp": item.get(f"{prefix}pp", 1),
                    "dp": item.get(f"{prefix}attention_dp", 1),
                    "expert_parallel": item.get(f"{prefix}moe_ep", 1) > 1,
                }
            )
            settings_prefix = "agg_" if role == "colocated" else prefix
            role_settings = {
                key.removeprefix(settings_prefix): value
                for key, value in settings.items()
                if key.startswith(settings_prefix) and value is not None
            }
            if "kv_bytes_per_token" in role_settings:
                value = role_settings.pop("kv_bytes_per_token")
                if type(value) is int:
                    role_settings["kv_cache_bytes_per_token"] = value
            if "native_host_offload" in role_settings:
                role_settings["host_offload"] = role_settings.pop("native_host_offload")
            if role == "colocated":
                engine_settings.update(role_settings)
            else:
                engine_settings[role] = role_settings
        configuration = Configuration(
            mode=mode,
            engine=request.configuration.engine,
            engine_version=settings.get("backend_version"),
            roles=roles,
            engine_settings=engine_settings,
        )
        if item["num_total_gpus"] != sum(role.device_count for role in configuration.roles):
            continue
        identity = EffectiveConfiguration(
            model=request.model,
            hardware=request.hardware.model_copy(update={"fabric": None}),
            configuration=configuration,
        )
        accounting = item["replay_metrics"]
        load_kind = (
            load_domain[0]
            if load_domain
            else ("request_rate" if workload.request_rate is not None else "concurrency")
        )
        load_value = (
            float(item["load"])
            if load_domain
            else float(workload.request_rate if workload.request_rate is not None else workload.concurrency)
        )
        evaluation = Evaluation(
            tool="aisimulate",
            strategy="native_recommendation",
            runtime_profile=PROFILE_ID,
            configuration_fingerprint=identity.fingerprint,
            status="succeeded",
            effective_inputs=EffectiveInputs(
                prompt_tokens=input_tokens - workload.prefix_tokens,
                prefix_tokens=workload.prefix_tokens,
                output_tokens=workload.output_tokens,
                length_distribution=workload.distribution,
                random_range_ratio=ratio,
                load_kind=load_kind,
                load_value=load_value,
                arrival_policy="constant",
                num_requests=int(accounting["num_requests"]),
                seed=run.seed,
                termination_policy="horizon_and_requests" if run.horizon_s is not None else "requests_only",
                horizon_s=run.horizon_s,
                request_deadline_policy="none",
                request_deadline_s=None,
            ),
            metrics=[
                Metric(
                    name=name,
                    value=item[name],
                    unit=unit,
                    statistic=statistic,
                    formula=f"aisimulate_engine_replay_{name}",
                    population="completed_requests",
                    window=f"replay_duration_ms={accounting['duration_ms']}",
                )
                for name, unit, statistic in (
                    ("ttft_ms", "ms", "mean"),
                    ("tpot_ms", "ms", "mean"),
                    ("e2e_ms", "ms", "mean"),
                    ("throughput_tokens_per_sec", "token/s", "rate"),
                )
                if item.get(name) is not None
            ],
            request_accounting={
                "submitted": int(accounting["num_requests"]),
                "completed": int(accounting["completed_requests"]),
            },
        )
        if load_domain:
            evaluation.metrics.append(
                Metric(
                    name=f"tested_{load_domain[0]}",
                    value=item["load"],
                    unit="request/s" if load_domain[0] == "request_rate" else "requests",
                    statistic="target",
                    formula=f"aisimulate_engine_replay_{load_domain[0]}_target",
                    population="submitted_requests",
                    window=f"replay_duration_ms={accounting['duration_ms']}",
                )
            )
        candidates.append(
            Candidate(effective_configuration=identity, generated_by=["aisimulate"], evaluations=[evaluation])
        )
        if load_domain:
            break
    requested_pipeline = any(max(axes["pp"]) > 1 for axes in request.recommendation_axes().values())
    returned_pipeline = any(
        role.pp > 1 for candidate in candidates for role in candidate.effective_configuration.configuration.roles
    )
    return ToolRecommendations(
        tool="aisimulate",
        status="succeeded",
        search_complete=response.search_complete,
        candidates=candidates,
        warnings=[
            *response.warnings,
            *(
                ["No requested PP > 1 topology was returned by the native engine-replay search."]
                if requested_pipeline and not returned_pipeline
                else []
            ),
            "AISimulate searches the requested topology or load grid without guaranteeing exhaustive coverage.",
            "Fabric, per-request deadlines and generic metric constraints do not apply to AISimulate.",
        ],
    )


async def estimate(request: EstimateRequest) -> Evaluation:
    identity = EffectiveConfiguration.from_request(request)
    base = {
        "tool": "aisimulate",
        "strategy": "engine_replay",
        "runtime_profile": PROFILE_ID,
        "configuration_fingerprint": identity.fingerprint,
    }
    problem = representation_problem(request)
    if problem:
        return Evaluation(**base, status="unsupported", error=problem)
    if not availability().available:
        return Evaluation(
            **base,
            status="unavailable",
            error=Problem(code="missing_dependency", message="AISimulate is not installed"),
        )
    roles = {role.role: role for role in request.configuration.roles}
    role_settings = {name: replay_engine_settings(request, name) for name in roles}
    used = sum(role.device_count * role_settings[name].get("cp_size", 1) for name, role in roles.items())
    if used > request.hardware.device_count:
        return Evaluation(
            **base,
            status="unsupported",
            error=Problem(code="hardware_capacity_exceeded", message=f"Replay topology requires {used} GPUs"),
        )
    arguments = {
        "model_name": request.model.name,
        "scenario": "inference_scheduling" if request.configuration.mode == "agg" else "pd_disaggregation",
        "gpu_count": used,
        "aic_system_name": system_name(request),
        "aic_backend_name": request.configuration.engine,
        "engine_version": request.configuration.engine_version,
        "offload_bytes": (
            request.configuration.offload.tiers[0].bytes if request.configuration.offload is not None else None
        ),
        "engine_settings": role_settings["colocated"] if "colocated" in roles else replay_engine_settings(request),
        "role_engine_settings": {
            role: replay_engine_settings(request, role, overrides_only=True) for role in ("prefill", "decode")
        }
        if request.configuration.mode == "disagg" and request.configuration.engine in {"vllm", "sglang"}
        else {},
        "mean_input_tokens": request.workload.input_tokens
        + (0 if request.workload.input_includes_prefix else request.workload.prefix_tokens),
        "cached_prefix_tokens": request.workload.prefix_tokens,
        "random_range_ratio": request.workload.random_range_ratio or 1.0,
        "seed": request.run.seed,
        "max_virtual_time_s": request.run.horizon_s,
        "mean_output_tokens": request.workload.output_tokens,
        "target_concurrency": request.workload.concurrency,
        "target_request_rate": request.workload.request_rate,
        "num_requests": request.run.num_requests if request.run.num_requests is not None else 32,
    }
    if request.configuration.mode == "agg":
        role = roles["colocated"]
        arguments.update(tp=role.tp, pp=role.pp, dp=role.dp, replicas=role.replicas)
    else:
        for name in ("prefill", "decode"):
            arguments[f"{name}_tp"] = roles[name].tp
            arguments[f"{name}_pp"] = roles[name].pp
            arguments[f"{name}_dp"] = roles[name].dp
            arguments[f"{name}_replicas"] = roles[name].replicas
    try:
        raw = await service.estimate(AICEstimateRequest(**arguments))
        if raw.get("execution_mode") != "engine_replay":
            raise service.AICError("Expected an engine-replay report")
        accounting = raw["replay_metrics"]
        itl_sample_count = accounting.get("num_itl_samples", accounting.get("num_tpot_samples"))
        values = [
            ("ttft_ms", "ms", "mean", "mean_ttft_ms", "completed_requests", raw.get("ttft_ms")),
            ("tpot_ms", "ms", "mean", "mean_tpot_ms", "completed_requests", raw.get("tpot_ms")),
            (
                "throughput_tokens_per_sec",
                "token/s",
                "rate",
                "output_throughput_tok_s",
                "pooled_tokens",
                raw.get("throughput_tokens_per_sec"),
            ),
        ]
        for family, native_family, sample_count, population, statistics in (
            ("ttft", "ttft", "num_ttft_samples", "completed_requests", ("p50", "p90", "p95", "p99")),
            ("tpot", "tpot", "num_tpot_samples", "completed_requests", ("p50", "p90", "p95", "p99")),
            (
                "e2e",
                "e2e_latency",
                "num_e2e_latency_samples",
                "completed_requests",
                ("mean", "p50", "p90", "p95", "p99"),
            ),
            ("itl", "itl", "num_itl_samples", "token_gaps", ("mean", "p50", "p90", "p95", "p99")),
        ):
            samples = itl_sample_count if family == "itl" else accounting.get(sample_count)
            if samples == 0:
                continue
            for statistic in statistics:
                native = f"{'median' if statistic == 'p50' else statistic}_{native_family}_ms"
                values.append((f"{family}_{statistic}_ms", "ms", statistic, native, population, accounting.get(native)))
        if itl_sample_count != 0:
            for statistic in ("mean", "p50", "p90"):
                native = f"{'median' if statistic == 'p50' else statistic}_output_token_throughput_per_user"
                values.append(
                    (f"interactivity_{statistic}", "token/s", statistic, native, "token_gaps", accounting.get(native))
                )
        if accounting.get("duration_ms", 0) > 0:
            values.append(
                (
                    "request_throughput",
                    "requests_per_s",
                    "rate",
                    "request_throughput_rps",
                    "completed_requests",
                    accounting.get("request_throughput_rps"),
                )
            )
        values.append(
            (
                "prefix_cache_reused_ratio",
                "ratio",
                "rate",
                "prefix_cache_reused_ratio",
                "queried_prompt_tokens",
                accounting.get("prefix_cache_reused_ratio"),
            )
        )
        if request.configuration.offload is not None:
            native = "first_admission_prefix_cache_reused_ratio"
            values.append(
                (
                    "cache_hit_rate",
                    "ratio",
                    "rate",
                    native,
                    "total_input_tokens",
                    accounting.get(native),
                )
            )
            native = "first_admission_host_reuse_ratio"
            values.append(
                ("cpu_tier_hit_rate", "ratio", "rate", native, "first_admission_input_tokens", accounting.get(native))
            )
        metrics = []
        for name, unit, statistic, native, population, value in values:
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value < 0
                or (name in {"cache_hit_rate", "cpu_tier_hit_rate"} and value > 1)
            ):
                return Evaluation(
                    **base,
                    status="failed",
                    error=Problem(code="invalid_native_metric", message="AISimulate returned an invalid metric"),
                )
            metrics.append(
                Metric(
                    name=name,
                    value=float(value),
                    unit=unit,
                    statistic=statistic,
                    formula=f"aisimulate_engine_replay_{native}",
                    population=population,
                    window=f"replay_duration_ms={accounting['duration_ms']}",
                )
            )
    except service.AICPerformanceDataMissingError:
        logging.getLogger(__name__).exception("AISimulate native performance data is missing")
        return Evaluation(
            **base,
            status="unsupported",
            error=Problem(
                code="native_perf_data_missing",
                message=(
                    "AISimulate has no measured performance data for this model, hardware, topology "
                    "and token geometry; no substitute data or metrics were generated"
                ),
            ),
        )
    except (service.AICError, KeyError, TypeError) as error:
        logging.getLogger(__name__).exception("AISimulate engine replay failed")
        return Evaluation(
            **base,
            status="failed",
            error=Problem(code="engine_replay_failed", message=_sanitize_replay_error(error)),
        )
    try:
        revision = version("aisim")
    except PackageNotFoundError:
        revision = "unknown"
    return Evaluation(
        **base,
        status="succeeded",
        effective_inputs=EffectiveInputs(
            prompt_tokens=arguments["mean_input_tokens"] - arguments["cached_prefix_tokens"],
            prefix_tokens=arguments["cached_prefix_tokens"],
            output_tokens=arguments["mean_output_tokens"],
            length_distribution=request.workload.distribution,
            random_range_ratio=arguments["random_range_ratio"],
            load_kind="request_rate" if request.workload.request_rate is not None else "concurrency",
            load_value=float(
                request.workload.request_rate
                if request.workload.request_rate is not None
                else (request.workload.concurrency or 1)
            ),
            arrival_policy="constant",
            num_requests=int(accounting["num_requests"]),
            seed=request.run.seed,
            termination_policy="horizon_and_requests" if request.run.horizon_s is not None else "requests_only",
            horizon_s=request.run.horizon_s,
            request_deadline_policy="none",
            request_deadline_s=None,
        ),
        metrics=metrics,
        request_accounting={
            "submitted": int(accounting["num_requests"]),
            "completed": int(accounting["completed_requests"]),
            **(
                {
                    "planned": arguments["num_requests"],
                    "incomplete": arguments["num_requests"] - int(accounting["completed_requests"]),
                }
                if request.run.horizon_s is not None
                else {}
            ),
        },
        revisions={"aisimulate": revision},
        warnings=[
            "Engine replay uses constant token lengths, 32 requests and concurrency 10 unless explicitly supplied; "
            "constraints remain unknown"
        ],
    )
