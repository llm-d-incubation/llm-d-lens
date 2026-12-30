"""Tool-neutral estimate contracts; legacy AIC HTTP models remain separate."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

ToolId = Literal["aisimulate", "blis"]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
PositiveFloat = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
NonemptyString = Annotated[str, Field(strict=True, min_length=1)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
ExecutionStatus = Literal["succeeded", "unsupported", "unavailable", "failed", "timed_out", "cancelled"]
ConstraintAssessment = Literal["satisfied", "not_satisfied", "unknown"]
TaskStatus = Literal["queued", "running", "cancelling", "completed", "failed", "cancelled"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)

    @model_validator(mode="after")
    def finite_json(self) -> Self:
        def check(value: object) -> None:
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("All numeric values must be finite")
            if isinstance(value, dict):
                for child in value.values():
                    check(child)
            elif isinstance(value, list):
                for child in value:
                    check(child)

        check(self.model_dump(mode="python"))
        return self


class Model(Contract):
    name: NonemptyString
    precision: NonemptyString | None = None
    quantization: NonemptyString | None = None


class Hardware(Contract):
    profile_id: NonemptyString
    model: NonemptyString
    nodes: PositiveInt
    devices_per_node: PositiveInt
    fabric: NonemptyString | None = None

    @property
    def device_count(self) -> int:
        return self.nodes * self.devices_per_node


class Role(Contract):
    role: Literal["colocated", "prefill", "decode"]
    tp: PositiveInt = 1
    pp: PositiveInt = 1
    dp: PositiveInt = 1
    replicas: PositiveInt = 1
    expert_parallel: bool = False

    @property
    def device_count(self) -> int:
        return self.tp * self.pp * self.dp * self.replicas


class KVOffloadTier(Contract):
    tier: Literal["cpu_dram"] = "cpu_dram"
    bytes: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class KVOffload(Contract):
    tiers: list[KVOffloadTier] = Field(min_length=1, max_length=1)
    connector: Literal["OffloadingConnector"] = "OffloadingConnector"
    spec: Literal["CPUOffloadingSpec", "TieringOffloadingSpec"] = "CPUOffloadingSpec"
    eviction_policy: Literal["lru"] = "lru"


class Configuration(Contract):
    mode: Literal["agg", "disagg"] = "agg"
    engine: NonemptyString = "vllm"
    engine_version: NonemptyString | None = None
    roles: list[Role] = Field(default_factory=lambda: [Role(role="colocated")], min_length=1)
    engine_settings: dict[str, JsonValue] = Field(default_factory=dict)
    router_settings: dict[str, JsonValue] = Field(default_factory=dict)
    pod_placement: Literal["none", "prefer-same-node", "same-node", "balanced", "spread"] | None = None
    offload: KVOffload | None = None

    @model_validator(mode="after")
    def check_roles(self) -> Self:
        names = [role.role for role in self.roles]
        expected = {"colocated"} if self.mode == "agg" else {"prefill", "decode"}
        if len(set(names)) != len(names) or set(names) != expected:
            raise ValueError("Serving mode requires unique colocated or prefill/decode roles")
        self.roles.sort(key=lambda role: role.role)
        return self


class BLISLengthDistribution(Contract):
    type: Literal["constant", "gaussian", "exponential", "lognormal", "pareto_lognormal", "empirical"]
    params: dict[str, Annotated[float, Field(strict=True, allow_inf_nan=False)]]

    @model_validator(mode="after")
    def check_params(self) -> Self:
        if self.type == "empirical":
            if (
                not self.params
                or any(
                    not key.isascii()
                    or not key.isdecimal()
                    or len(key) > 16
                    or str(int(key)) != key
                    or not 0 < int(key) <= 2**53 - 1
                    or value <= 0
                    for key, value in self.params.items()
                )
                or not math.isfinite(sum(self.params.values()))
            ):
                raise ValueError("Empirical lengths require positive integer token bins and positive finite weights")
            return self
        required, optional = {
            "constant": ({"value"}, set()),
            "gaussian": ({"mean", "std_dev", "min", "max"}, set()),
            "exponential": ({"mean"}, {"min", "max"}),
            "lognormal": ({"mu", "sigma"}, {"min", "max"}),
            "pareto_lognormal": ({"alpha", "xm", "mu", "sigma", "mix_weight"}, set()),
        }[self.type]
        if required - self.params.keys() or self.params.keys() - (required | optional):
            mandatory = ", ".join(sorted(required))
            accepted = ", ".join(sorted(optional)) or "none"
            raise ValueError(f"{self.type} requires {mandatory}; optional: {accepted}")
        for key, value in self.params.items():
            if key in {"value", "min", "max"} and not (value.is_integer() and 0 < value <= 2**53 - 1):
                raise ValueError(f"{key} must be a positive integer token count")
            if key in {"mean", "alpha", "xm"} and value <= 0:
                raise ValueError(f"{key} must be positive")
            if key in {"std_dev", "sigma"} and value < 0:
                raise ValueError(f"{key} cannot be negative")
            if key == "mix_weight" and not 0 <= value <= 1:
                raise ValueError("mix_weight must be in [0, 1]")
        if self.params.get("min", 0) > self.params.get("max", math.inf):
            raise ValueError("min cannot exceed max")
        return self


class Workload(Contract):
    distribution: Literal["native_mean", "constant", "native_random", "blis_native", "trace"] = "native_mean"
    input_tokens: PositiveInt = 4000
    output_tokens: PositiveInt = 1000
    request_rate: PositiveFloat | None = None
    concurrency: PositiveInt | None = None
    random_range_ratio: Annotated[float, Field(strict=True, gt=0, lt=1)] | None = None
    trace_artifact: NonemptyString | None = None
    prefix_tokens: Annotated[int, Field(strict=True, ge=0)] = 0
    input_includes_prefix: bool = True
    blis_input_distribution: BLISLengthDistribution | None = None
    blis_output_distribution: BLISLengthDistribution | None = None

    @model_validator(mode="after")
    def check_load(self) -> Self:
        lengths = (self.blis_input_distribution, self.blis_output_distribution)
        if self.distribution == "blis_native":
            if not all(lengths) or self.prefix_tokens:
                raise ValueError("BLIS native lengths require input and output distributions and no shared prefix")
        elif any(lengths):
            raise ValueError("BLIS length declarations require blis_native distribution")
        if (self.distribution == "native_random") != (self.random_range_ratio is not None):
            raise ValueError("native_random requires random_range_ratio in (0, 1)")
        if self.request_rate is not None and self.concurrency is not None:
            raise ValueError("Choose one load target: request_rate or concurrency")
        if self.distribution == "trace":
            if not self.trace_artifact or self.request_rate is not None or self.concurrency is not None:
                raise ValueError("Trace mode needs an artifact and cannot also specify a load target")
        elif self.trace_artifact is not None:
            raise ValueError("trace_artifact requires trace distribution")
        if self.distribution in {"constant", "blis_native"} and self.request_rate is None and self.concurrency is None:
            raise ValueError("Synthetic workloads require an explicit load target")
        if self.input_includes_prefix and self.prefix_tokens >= self.input_tokens and self.prefix_tokens:
            raise ValueError("Prefix-inclusive input must include non-prefix prompt tokens")
        return self


class RunControls(Contract):
    seed: Annotated[int, Field(strict=True, ge=0)] | None = None
    num_requests: Annotated[int, Field(strict=True, ge=0)] | None = None
    horizon_s: PositiveFloat | None = None
    request_deadline_s: PositiveFloat | None = None
    wall_timeout_s: PositiveFloat | None = None


class MetricDefinition(Contract):
    name: NonemptyString
    unit: NonemptyString
    statistic: NonemptyString
    formula: NonemptyString
    population: NonemptyString
    window: NonemptyString


class Metric(MetricDefinition):
    value: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class MetricConstraint(Contract):
    metric: MetricDefinition
    comparison: Literal["le", "ge"]
    threshold: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class Constraints(Contract):
    max_devices: PositiveInt | None = None
    metrics: list[MetricConstraint] = Field(default_factory=list)
    require_complete: bool = True
    max_failure_fraction: Annotated[float, Field(strict=True, ge=0, le=1)] | None = None


class Objective(Contract):
    metric: MetricDefinition
    direction: Literal["minimize", "maximize"]
    tie_breaks: list[Literal["device_count", "configuration_fingerprint"]] = Field(min_length=1)

    @model_validator(mode="after")
    def check_tie_breaks(self) -> Self:
        if len(set(self.tie_breaks)) != len(self.tie_breaks):
            raise ValueError("Tie-break rules must be unique")
        return self


class SearchBudget(Contract):
    max_evaluations: PositiveInt
    parallelism: PositiveInt
    wall_duration_s: PositiveFloat
    cross_evaluations: Annotated[int, Field(strict=True, ge=0)] = 0


class RoleSearchGrid(Contract):
    tp: list[PositiveInt] = Field(default_factory=list)
    pp: list[PositiveInt] = Field(default_factory=list)
    dp: list[PositiveInt] = Field(default_factory=list)
    replicas: list[PositiveInt] = Field(default_factory=list)
    expert_parallel: list[Annotated[bool, Field(strict=True)]] = Field(default_factory=list)
    engine_settings: dict[str, list[JsonValue]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_axes(self) -> Self:
        topology_axes = (self.tp, self.pp, self.dp, self.replicas, self.expert_parallel)
        if not any(topology_axes) and not self.engine_settings:
            raise ValueError("Role grids require at least one axis and distinct values")
        if any(len(set(axis)) != len(axis) for axis in topology_axes):
            raise ValueError("Role grids require at least one axis and distinct values")
        for values in self.engine_settings.values():
            if not values or len({json.dumps(item, sort_keys=True) for item in values}) != len(values):
                raise ValueError("Role engine setting grids require non-empty distinct values")
        return self


class SearchSpace(Contract):
    mode: Literal["find_configuration", "find_capacity"]
    tensor_parallel: list[PositiveInt] = Field(default_factory=list)
    replicas: list[PositiveInt] = Field(default_factory=list)
    request_rates: list[PositiveFloat] = Field(default_factory=list)
    concurrencies: list[PositiveInt] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_grid(self) -> Self:
        return self._check_grid(has_role_grids=False)

    def _check_grid(self, *, has_role_grids: bool) -> Self:
        for values in (self.tensor_parallel, self.replicas, self.request_rates, self.concurrencies):
            if len(set(values)) != len(values):
                raise ValueError("Search grids must not contain duplicates")
        if self.mode == "find_configuration":
            if (
                bool(self.tensor_parallel) != bool(self.replicas)
                or not (self.tensor_parallel or has_role_grids)
                or self.request_rates
                or self.concurrencies
            ):
                raise ValueError("Configuration search requires a TP/replica grid or role grids")
        elif (
            bool(self.request_rates) == bool(self.concurrencies)
            or self.tensor_parallel
            or self.replicas
            or has_role_grids
        ):
            raise ValueError("Capacity search requires exactly one rate or concurrency grid at fixed topology")
        return self


class RecommendationSpace(SearchSpace):
    role_grids: dict[Literal["colocated", "prefill", "decode"], RoleSearchGrid] = Field(default_factory=dict)
    engine_settings: dict[str, list[JsonValue]] = Field(default_factory=dict)
    offloads: list[KVOffload | None] = Field(default_factory=list)
    prefix_routing: list[Annotated[bool, Field(strict=True)]] = Field(default_factory=list)

    @model_validator(mode="after")
    def check_grid(self) -> Self:
        for values in self.engine_settings.values():
            if not values or len({json.dumps(item, sort_keys=True) for item in values}) != len(values):
                raise ValueError("Engine setting grids require non-empty distinct values")
        offload_keys = [value.model_dump_json() if value is not None else "null" for value in self.offloads]
        if len(set(offload_keys)) != len(offload_keys):
            raise ValueError("Offload grids must not contain duplicates")
        if len(set(self.prefix_routing)) != len(self.prefix_routing):
            raise ValueError("Prefix routing grids must not contain duplicates")
        if self.mode == "find_capacity" and (self.offloads or self.prefix_routing):
            raise ValueError("Capacity search does not support offload or prefix routing grids")
        return self._check_grid(has_role_grids=bool(self.role_grids))


class ToolSelection(Contract):
    tools: list[ToolId] = Field(default_factory=lambda: ["aisimulate"], min_length=1)
    runtime_profiles: dict[ToolId, NonemptyString] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_tools(self) -> Self:
        if len(set(self.tools)) != len(self.tools):
            raise ValueError("Tool selections must be unique")
        if set(self.runtime_profiles) - set(self.tools):
            raise ValueError("Runtime profiles may only select requested tools")
        return self


class Request(ToolSelection):
    model: Model
    hardware: Hardware
    configuration: Configuration = Field(default_factory=Configuration)
    workload: Workload = Field(default_factory=Workload)
    constraints: Constraints = Field(default_factory=Constraints)
    run: RunControls = Field(default_factory=RunControls)

    @model_validator(mode="after")
    def check_selection(self) -> Self:
        required = sum(role.device_count for role in self.configuration.roles)
        if required > self.hardware.device_count:
            raise ValueError("Topology exceeds physical device capacity")
        if self.constraints.max_devices is not None and required > self.constraints.max_devices:
            raise ValueError("Topology exceeds the explicit device budget")
        return self


class EstimateRequest(Request):
    operation: Literal["estimate"] = "estimate"


class OptimizeRequest(Request):
    operation: Literal["optimize"] = "optimize"
    objective: Objective
    budget: SearchBudget
    space: SearchSpace


AISimulateGoalTarget = Literal[
    "throughput",
    "throughput_per_gpu",
    "throughput_per_user",
    "ttft",
    "e2e_latency",
    "goodput",
    "goodput_per_gpu",
    "min_gpus",
]


class RecommendationRequest(OptimizeRequest):
    tools: list[ToolId] = Field(default_factory=lambda: ["aisimulate", "blis"], min_length=2, max_length=2)
    space: RecommendationSpace
    aisimulate_ttft_target_ms: PositiveFloat = 2000
    aisimulate_tpot_target_ms: PositiveFloat = 30
    aisimulate_e2e_target_ms: PositiveFloat | None = None
    aisimulate_target: Literal[AISimulateGoalTarget, "pareto"] | None = None
    aisimulate_pareto_objectives: list[AISimulateGoalTarget] = Field(default_factory=list)
    aisimulate_strict_sla: bool | None = None
    aisimulate_min_goodput_rps: PositiveFloat | None = None
    aisimulate_sweep_algorithm: Literal["random", "bayesian"] | None = None
    aisimulate_candidates_per_round: PositiveInt | None = None
    aisimulate_max_rounds: PositiveInt | None = None
    aisimulate_sweep_seed: Annotated[int, Field(strict=True, ge=0)] | None = None
    aisimulate_database_mode: Literal["SILICON", "HYBRID", "EMPIRICAL", "SOL"] | None = None
    aisimulate_estimation_mode: Literal["auto", "op_level", "fpm_interpolation", "fpm_regression"] | None = None
    aisimulate_prefill_hardware_profile_id: NonemptyString | None = None
    aisimulate_decode_hardware_profile_id: NonemptyString | None = None
    aisimulate_max_num_seqs: PositiveInt | None = None
    aisimulate_max_num_batched_tokens: PositiveInt | None = None
    aisimulate_gpu_memory_utilization: float | None = None
    aisimulate_context_length: PositiveInt | None = None
    skip_blis_search: bool = False

    @model_validator(mode="before")
    @classmethod
    def default_capacity_load(cls, value):
        if isinstance(value, dict) and isinstance(space := value.get("space"), dict):
            workload = value.get("workload", {"distribution": "constant"})
            if (
                space.get("mode") == "find_capacity"
                and isinstance(workload, dict)
                and not ({"concurrency", "request_rate"} & workload.keys())
            ):
                for axis, field in (("request_rates", "request_rate"), ("concurrencies", "concurrency")):
                    if isinstance(loads := space.get(axis), list) and loads:
                        return {**value, "workload": {"distribution": "constant", **workload, field: loads[0]}}
        return value

    def evaluation_limit(self, tool: ToolId) -> int:
        attempts = min(self.budget.max_evaluations, 2048) - self.budget.cross_evaluations
        aisimulate_limit = min(attempts // 2, 1024)
        return aisimulate_limit if tool == "aisimulate" else attempts - aisimulate_limit

    @model_validator(mode="after")
    def check_recommendation_scope(self) -> Self:
        if self.aisimulate_e2e_target_ms is not None and self.model_fields_set & {
            "aisimulate_ttft_target_ms",
            "aisimulate_tpot_target_ms",
        }:
            raise ValueError("AISimulate E2E SLA cannot be combined with explicit TTFT or TPOT SLAs")
        if self.workload.distribution not in {"constant", "native_random"} or (
            self.workload.request_rate is None and self.workload.concurrency is None
        ):
            raise ValueError("Dual-tool recommendation requires synthetic tokens and an explicit load")
        if self.budget.max_evaluations < 2 or self.budget.parallelism < 2:
            raise ValueError("Dual-tool recommendation needs at least two attempts and two parallel slots")
        if self.budget.cross_evaluations:
            if min(self.budget.max_evaluations, 2048) - self.budget.cross_evaluations < 2:
                raise ValueError("Cross-evaluation requires at least two remaining search attempts")
        if self.aisimulate_target == "pareto" and len(self.aisimulate_pareto_objectives) < 2:
            raise ValueError("AISimulate Pareto target requires at least two Pareto objectives")
        if self.aisimulate_pareto_objectives and self.aisimulate_target != "pareto":
            raise ValueError("AISimulate Pareto objectives require target='pareto'")
        if "min_gpus" in self.aisimulate_pareto_objectives:
            raise ValueError("AISimulate min_gpus is not a Pareto objective")
        if len(set(self.aisimulate_pareto_objectives)) != len(self.aisimulate_pareto_objectives):
            raise ValueError("AISimulate Pareto objectives must be unique")
        if self.space.mode == "find_capacity" and (
            self.aisimulate_target == "min_gpus" or self.aisimulate_min_goodput_rps is not None
        ):
            raise ValueError("AISimulate min_gpus and min_goodput_rps optimization requires a fixed load")
        if self.aisimulate_min_goodput_rps is not None and self.aisimulate_target not in {None, "min_gpus"}:
            raise ValueError("AISimulate min_goodput_rps is only supported with target='min_gpus'")
        axes_by_role = self.recommendation_axes()
        topology_count = math.prod(max(1, len(axis)) for axes in axes_by_role.values() for axis in axes.values())
        joint_variants = max(1, len(self.space.offloads)) * max(1, len(self.space.prefix_routing))
        if topology_count * joint_variants > 4096:
            raise ValueError("Recommendation topology grid exceeds the server limit of 4096")
        engine_count = math.prod(
            [len(values) for values in self.space.engine_settings.values()]
            + [len(values) for grid in self.space.role_grids.values() for values in grid.engine_settings.values()]
        )
        if engine_count > 4096:
            raise ValueError("Recommendation engine setting grid exceeds the server limit of 4096")
        if max(len(self.space.request_rates), len(self.space.concurrencies)) > 4096:
            raise ValueError("Recommendation load grid exceeds the server limit of 4096")
        return self

    def recommendation_axes(self) -> dict[str, dict[str, list]]:
        axes_by_role = {
            role.role: {
                "tp": self.space.tensor_parallel or [role.tp],
                "pp": [role.pp],
                "dp": [role.dp],
                "replicas": self.space.replicas or [role.replicas],
                "expert_parallel": [role.expert_parallel],
            }
            for role in self.configuration.roles
        }
        if self.space.role_grids.keys() - axes_by_role.keys():
            raise ValueError("Role grids must match the configured serving mode")
        for name, grid in self.space.role_grids.items():
            axes_by_role[name].update(
                {key: axis for key, axis in grid.model_dump(exclude={"engine_settings"}).items() if axis}
            )
        return axes_by_role


class EffectiveConfiguration(Contract):
    model: Model
    hardware: Hardware
    configuration: Configuration

    @classmethod
    def from_request(cls, request: Request) -> EffectiveConfiguration:
        return cls(model=request.model, hardware=request.hardware, configuration=request.configuration)

    @property
    def fingerprint(self) -> str:
        payload = self.model_dump(mode="json")
        if self.configuration.offload is None:
            payload["configuration"].pop("offload", None)
        if self.configuration.pod_placement is None:
            payload["configuration"].pop("pod_placement", None)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode()).hexdigest()


class Problem(Contract):
    code: NonemptyString
    message: NonemptyString


class Capability(Contract):
    operation: Literal["native_recommendation", "native_exact", "replay", "managed_sweep"]
    enabled: bool
    reason: str | None = None


class BlisEngineDefaults(Contract):
    engine: str
    engine_version: str | None
    engine_settings: dict[str, JsonValue]


class ToolSupport(Contract):
    tool: ToolId
    runtime_profile: str | None = None
    available: bool
    matching: Literal["unknown", "matched", "unsupported"] = "unknown"
    status: Literal["supported", "unsupported", "unavailable", "unknown"]
    execution_confirmed: bool = False
    evidence_maturity: Literal["unknown", "experimental", "calibrated", "validated"] = "unknown"
    resolved_input_digest: Digest | None = None
    capabilities: list[Capability] = Field(default_factory=list)
    approved_inputs: list[EffectiveConfiguration] = Field(default_factory=list)
    model_variants: list[dict[str, JsonValue]] = Field(default_factory=list)
    revisions: dict[str, str] = Field(default_factory=dict)
    reason: Problem | None = None
    warnings: list[str] = Field(default_factory=list)


class EffectiveInputs(Contract):
    prompt_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    prefix_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    output_tokens: PositiveInt | None = None
    length_distribution: Literal["constant", "native_mean", "native_random", "blis_native"] | None = None
    random_range_ratio: PositiveFloat | None = None
    load_kind: Literal["request_rate", "concurrency"] | None = None
    load_value: PositiveFloat | None = None
    arrival_policy: Literal["constant"] | None = None
    num_requests: PositiveInt | None = None
    seed: Annotated[int, Field(strict=True, ge=0)] | None = None
    termination_policy: Literal["requests_only", "horizon_and_requests"] | None = None
    horizon_s: PositiveFloat | None = None
    request_deadline_policy: Literal["none", "explicit"] | None = None
    request_deadline_s: PositiveFloat | None = None

    def has_unknown(self) -> bool:
        required = (
            self.prompt_tokens,
            self.prefix_tokens,
            self.output_tokens,
            self.length_distribution,
            self.load_kind,
            self.load_value,
            self.arrival_policy,
            self.num_requests,
            self.seed,
            self.termination_policy,
            self.request_deadline_policy,
        )
        if any(value is None for value in required):
            return True
        if self.length_distribution == "native_random" and self.random_range_ratio is None:
            return True
        if self.termination_policy == "horizon_and_requests" and self.horizon_s is None:
            return True
        return bool(self.request_deadline_policy == "explicit" and self.request_deadline_s is None)


class Evaluation(Contract):
    tool: ToolId
    strategy: NonemptyString
    runtime_profile: str | None = None
    run_id: str | None = None
    configuration_fingerprint: Digest
    candidate_configuration_fingerprint: Digest | None = None
    status: ExecutionStatus
    constraint_assessment: ConstraintAssessment = "unknown"
    metrics: list[Metric] = Field(default_factory=list)
    request_accounting: dict[str, Annotated[int, Field(strict=True, ge=0)]] = Field(default_factory=dict)
    revisions: dict[str, str] = Field(default_factory=dict)
    coefficient_provenance: dict[str, JsonValue] = Field(default_factory=dict)
    resolved_input_digest: Digest | None = None
    artifact_ids: list[str] = Field(default_factory=list)
    evidence_maturity: Literal["unknown", "experimental", "calibrated", "validated"] = "unknown"
    warnings: list[str] = Field(default_factory=list)
    error: Problem | None = None
    effective_inputs: EffectiveInputs | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        data = handler(self)
        if self.effective_inputs is None:
            data.pop("effective_inputs", None)
        if self.candidate_configuration_fingerprint is None:
            data.pop("candidate_configuration_fingerprint", None)
        return data

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if self.candidate_configuration_fingerprint is not None and (
            self.tool != "blis" or self.candidate_configuration_fingerprint == self.configuration_fingerprint
        ):
            raise ValueError("Only BLIS evaluations of a different configuration may reference a candidate fingerprint")
        if self.status == "succeeded" and self.error is not None:
            raise ValueError("Successful execution cannot carry a failure error")
        if self.status != "succeeded" and self.error is None:
            raise ValueError("Non-success evaluations require a structured error")
        if self.status != "succeeded" and self.constraint_assessment != "unknown":
            raise ValueError("Non-success evaluations cannot establish constraint satisfaction")
        return self


CrossEvaluationStopReason = Literal["exhausted", "quota_reached", "deadline_reached"]
ComparisonReason = Literal[
    "configuration_identity_differ",
    "effective_inputs_unknown",
    "effective_inputs_differ",
    "no_matching_metric",
    "ambiguous_evidence",
]


class CrossEvaluationSummary(Contract):
    attempted: Annotated[int, Field(strict=True, ge=0)]
    skipped: Annotated[int, Field(strict=True, ge=0)]
    stop_reason: CrossEvaluationStopReason


class CandidateComparison(Contract):
    status: Literal["comparable", "not_comparable"]
    matched_metrics: list[MetricDefinition] = Field(default_factory=list)
    reason: ComparisonReason | None = None

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if self.status == "comparable":
            if self.reason is not None or not self.matched_metrics:
                raise ValueError("Comparable candidates require matched metrics and no failure reason")
        elif self.reason is None or self.matched_metrics:
            raise ValueError("Non-comparable candidates require a reason and no matched metrics")
        return self


class ToolSLOVerdict(Contract):
    tool: ToolId
    value: Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
    passed: bool


class SLOAnnotation(Contract):
    constraint: MetricConstraint
    verdict: Literal["both_pass", "split", "both_fail"]
    passing_tools: list[ToolId] = Field(default_factory=list)
    tool_verdicts: list[ToolSLOVerdict] = Field(min_length=2, max_length=2)


class PreferredCandidate(Contract):
    configuration_fingerprint: Digest
    generating_tool: ToolId


class Candidate(Contract):
    effective_configuration: EffectiveConfiguration
    generated_by: list[ToolId] = Field(min_length=1)
    evaluations: list[Evaluation] = Field(default_factory=list)
    comparison: CandidateComparison | None = None
    slo_annotations: list[SLOAnnotation] | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        data = handler(self)
        if self.comparison is None:
            data.pop("comparison", None)
        if self.slo_annotations is None:
            data.pop("slo_annotations", None)
        return data

    @classmethod
    def union(cls, candidates: Iterable[Candidate]) -> list[Candidate]:
        merged: dict[str, Candidate] = {}
        for candidate in candidates:
            fingerprint = candidate.effective_configuration.fingerprint
            if fingerprint not in merged:
                merged[fingerprint] = candidate.model_copy(
                    update={"generated_by": list(dict.fromkeys(candidate.generated_by)), "evaluations": []}
                )
            entry = merged[fingerprint]
            entry.generated_by = list(dict.fromkeys([*entry.generated_by, *candidate.generated_by]))
            for evaluation in candidate.evaluations:
                if evaluation not in entry.evaluations:
                    entry.evaluations.append(evaluation)
        return list(merged.values())

    @model_validator(mode="after")
    def check_identity(self) -> Self:
        fingerprint = self.effective_configuration.fingerprint
        if any(
            (evaluation.candidate_configuration_fingerprint or evaluation.configuration_fingerprint) != fingerprint
            for evaluation in self.evaluations
        ):
            raise ValueError("Evaluation fingerprint must match its effective configuration")
        return self


class BatchResult(Contract):
    outcome: Literal["succeeded", "partial", "failed"]
    evaluations: list[Evaluation] = Field(min_length=1)
    candidates: list[Candidate] = Field(default_factory=list)
    search_complete: bool | None = None

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        successes = sum(evaluation.status == "succeeded" for evaluation in self.evaluations)
        expected = "succeeded" if successes == len(self.evaluations) else "partial" if successes else "failed"
        if self.outcome != expected:
            raise ValueError("Batch outcome must reflect every selected tool's execution")
        return self


class SearchOutcome(Contract):
    tool: ToolId
    status: ExecutionStatus
    search_complete: bool = False
    reason: Problem | None = None
    warnings: list[str] = Field(default_factory=list)


class ToolRecommendations(SearchOutcome):
    candidates: list[Candidate] = Field(default_factory=list)


class RecommendationResult(Contract):
    outcome: Literal["succeeded", "partial", "failed"]
    searches: list[SearchOutcome]
    candidates: list[Candidate]
    search_complete: bool
    cross_evaluation: CrossEvaluationSummary | None = None
    preferred: PreferredCandidate | None = None

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler) -> dict[str, object]:
        data = handler(self)
        if self.cross_evaluation is None:
            data.pop("cross_evaluation", None)
        if self.preferred is None:
            data.pop("preferred", None)
        return data


class Task(Contract):
    id: NonemptyString
    owner_id: NonemptyString
    status: TaskStatus
    request: EstimateRequest | OptimizeRequest
    result: BatchResult | None = None
    termination_reason: Problem | None = None
