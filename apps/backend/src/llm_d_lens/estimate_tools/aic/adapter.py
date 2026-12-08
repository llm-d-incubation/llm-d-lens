"""Translate shared requests without changing AISimulate's legacy behavior."""

from __future__ import annotations

import importlib.util
import logging
import math
from importlib.metadata import PackageNotFoundError, version

from llm_d_lens.hardware.errors import HardwareProfileNotFoundError
from llm_d_lens.hardware.registry import get_profile

from ..models import (
    Candidate,
    Capability,
    Configuration,
    EffectiveConfiguration,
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
from .models import AICEstimateRequest, AICExperimentRequest, AICRequest

PROFILE_ID = "aisimulate-engine-replay-v1"


def capabilities() -> list[Capability]:
    return [
        Capability(operation="native_recommendation", enabled=True),
        Capability(operation="native_exact", enabled=True),
        Capability(operation="replay", enabled=True),
        Capability(operation="managed_sweep", enabled=False, reason="AISimulate retains native recommendation"),
    ]


def availability() -> ToolSupport:
    available = importlib.util.find_spec("aisimulate") is not None
    return ToolSupport(
        tool="aisimulate",
        runtime_profile=PROFILE_ID,
        available=available,
        status="unknown" if available else "unavailable",
        capabilities=capabilities(),
        reason=None if available else Problem(code="missing_dependency", message="AISimulate is not installed"),
    )


def system_name(request: Request) -> str | None:
    if isinstance(request, EstimateRequest) and request.hardware.aisimulate_system is not None:
        return request.hardware.aisimulate_system
    try:
        profile = get_profile(request.hardware.profile_id)
    except HardwareProfileNotFoundError:
        return None
    return profile.planning.aic_system_for_models([request.hardware.model])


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
        return Problem(code="placement_not_representable", message="The legacy AIC API cannot represent Pod placement")
    if configuration.offload is not None:
        return Problem(code="offload_not_representable", message="The legacy AIC API cannot represent KV offloading")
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
            if problem := service.vllm_settings_problem(settings):
                return Problem(code="settings_not_representable", message=problem)
    distributions = ("native_mean", "constant", "native_random") if is_estimate else ("native_mean",)
    if workload.distribution not in distributions or (not is_estimate and workload.prefix_tokens):
        return Problem(
            code="workload_not_representable",
            message="AISimulate cannot represent this workload distribution/prefix",
        )
    controls = request.run.model_dump(exclude={"num_requests", "seed", "horizon_s"} if is_estimate else set())
    if any(value is not None for value in controls.values()):
        return Problem(
            code="run_controls_not_representable", message="The legacy AIC API cannot honor these run controls"
        )
    if not vllm_replay and any(role.expert_parallel or role.dp != 1 for role in configuration.roles):
        return Problem(
            code="parallelism_not_representable", message="The legacy AIC API cannot verify DP or EP settings"
        )
    if not vllm_replay and any(role.pp != 1 for role in configuration.roles):
        return Problem(
            code="parallelism_not_representable", message="The legacy AIC response cannot verify this PP topology"
        )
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
    try:
        response = await service.check_support(legacy_request(request))
    except service.AICError:
        return result.model_copy(
            update={
                "status": "unknown",
                "reason": Problem(code="support_probe_failed", message="AISimulate support probe failed"),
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


async def recommend(request: RecommendationRequest) -> ToolRecommendations:
    available = availability()
    if not available.available:
        return ToolRecommendations(tool="aisimulate", status="unavailable", reason=available.reason)
    if request.runtime_profiles.get("aisimulate", PROFILE_ID) != PROFILE_ID:
        problem = Problem(code="unknown_runtime_profile", message="Unknown AISimulate runtime profile")
    elif system_name(request) is None:
        problem = Problem(code="hardware_mapping_missing", message="No AISimulate mapping for this hardware")
    elif request.workload.prefix_tokens or request.model.precision or request.model.quantization:
        problem = Problem(
            code="inputs_not_representable", message="AISimulate search cannot verify explicit prefix or precision"
        )
    else:
        problem = None
    if problem:
        return ToolRecommendations(tool="aisimulate", status="unsupported", reason=problem)

    native = legacy_request(request).model_copy(
        update={
            "gpu_count": min(request.hardware.device_count, request.constraints.max_devices or 128, 128),
            "ttft_target_ms": request.aisimulate_ttft_target_ms,
            "tpot_target_ms": request.aisimulate_tpot_target_ms,
            "max_evaluations": request.evaluation_limit("aisimulate"),
        }
    )
    response = service.search_sync(native, topology_grid=(request.space.tensor_parallel, request.space.replicas))
    candidates = []
    for item in response.configs:
        settings = item["engine_configuration"]
        configuration = Configuration(
            engine=request.configuration.engine,
            engine_version=settings.get("backend_version"),
            roles=[{"role": "colocated", "tp": item["tp"], "replicas": item["replicas"]}],
            engine_settings={
                key.removeprefix("agg_"): value for key, value in settings.items() if key.startswith("agg_")
            },
        )
        if item["num_total_gpus"] != configuration.roles[0].device_count:
            continue
        identity = EffectiveConfiguration(
            model=request.model,
            hardware=request.hardware.model_copy(update={"fabric": None}),
            configuration=configuration,
        )
        accounting = item["replay_metrics"]
        evaluation = Evaluation(
            tool="aisimulate",
            strategy="native_recommendation",
            runtime_profile=PROFILE_ID,
            configuration_fingerprint=identity.fingerprint,
            status="succeeded",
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
                    ("throughput_tokens_per_sec", "token/s", "rate"),
                )
            ],
            request_accounting={
                "submitted": int(accounting["num_requests"]),
                "completed": int(accounting["completed_requests"]),
            },
        )
        candidates.append(
            Candidate(effective_configuration=identity, generated_by=["aisimulate"], evaluations=[evaluation])
        )
    return ToolRecommendations(
        tool="aisimulate",
        status="succeeded",
        search_complete=response.search_complete,
        candidates=candidates,
        warnings=[
            *response.warnings,
            "AISimulate searches the requested TP/replica grid without guaranteeing exhaustive coverage.",
            "BLIS-specific engine settings, fabric, run controls and metric constraints do not apply to AISimulate.",
        ],
    )


async def experiments_native(request: AICExperimentRequest):
    return await service.experiments(request)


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
        metrics = []
        for name, unit in (("ttft_ms", "ms"), ("tpot_ms", "ms"), ("throughput_tokens_per_sec", "token/s")):
            value = raw.get(name)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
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
                    statistic="mean" if name != "throughput_tokens_per_sec" else "rate",
                    formula=f"aisimulate_engine_replay_{name}",
                    population="completed_requests",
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
    except (service.AICError, KeyError, TypeError):
        logging.getLogger(__name__).exception("AISimulate engine replay failed")
        return Evaluation(
            **base,
            status="failed",
            error=Problem(code="engine_replay_failed", message="AISimulate engine replay failed"),
        )
    try:
        revision = version("aisimulate")
    except PackageNotFoundError:
        revision = "unknown"
    return Evaluation(
        **base,
        status="succeeded",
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
            "Engine replay uses constant token lengths, 32 requests and concurrency 1 unless explicitly supplied; "
            "constraints remain unknown"
        ],
    )
