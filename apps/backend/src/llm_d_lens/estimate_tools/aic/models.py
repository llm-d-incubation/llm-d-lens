# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0

"""HTTP contracts for the in-process AISimulate adapter."""

from typing import Any, Literal, Self

from pydantic import BaseModel, Field, JsonValue, model_validator

DEFAULT_INPUT_TOKENS = 4000
DEFAULT_OUTPUT_TOKENS = 1000


class AICRequest(BaseModel):
    model_name: str = Field(min_length=1)
    gpu_count: int = Field(default=8, ge=1, le=128)
    mean_input_tokens: int = Field(default=DEFAULT_INPUT_TOKENS, ge=1)
    mean_output_tokens: int = Field(default=DEFAULT_OUTPUT_TOKENS, ge=1)
    target_concurrency: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    target_request_rate: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    ttft_target_ms: float | None = None
    tpot_target_ms: float | None = None
    aic_system_name: str = Field(min_length=1)
    aic_backend_name: str = Field(default="vllm", min_length=1)
    aic_database_mode: str = Field(default="SILICON", min_length=1)
    max_candidates: int = Field(default=10, ge=1, le=50)
    num_requests: int = Field(default=32, ge=1, le=100000)
    max_evaluations: int = Field(default=32, ge=1, le=256)

    @model_validator(mode="after")
    def validate_load_target(self) -> Self:
        if self.target_concurrency is not None and self.target_request_rate is not None:
            raise ValueError(
                "AISimulate accepts only one load target: Concurrent requests or Request rate (QPS). "
                "Both were provided; choose one and clear the other because AISimulate does not "
                "support joint load targets."
            )
        return self


class AICExperimentRequest(BaseModel):
    yaml_text: str = Field(min_length=1)
    top_n: int = Field(default=10, ge=1, le=50)


class AICEstimateRequest(BaseModel):
    model_name: str = Field(min_length=1)
    scenario: Literal["inference_scheduling", "pd_disaggregation"]
    gpu_count: int = Field(ge=1)
    mean_input_tokens: int = Field(default=4096, ge=1)
    cached_prefix_tokens: int = Field(default=0, ge=0)
    random_range_ratio: float = Field(default=1.0, strict=True, gt=0, le=1)
    seed: int | None = Field(default=None, strict=True, ge=0, le=2**64 - 1)
    mean_output_tokens: int = Field(default=256, ge=1)
    target_concurrency: int | None = Field(default=None, ge=1)
    target_request_rate: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    num_requests: int = Field(default=32, ge=1, le=100000)
    ttft_target_ms: float | None = Field(default=None, gt=0)
    max_virtual_time_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    tpot_target_ms: float | None = Field(default=None, gt=0)
    aic_system_name: str = Field(min_length=1)
    aic_backend_name: str = Field(default="vllm", min_length=1)
    aic_database_mode: str = Field(default="SILICON", min_length=1)
    batch_size: int | None = Field(default=None, strict=True, ge=1)
    prefill_batch_size: int | None = Field(default=None, strict=True, ge=1)
    decode_batch_size: int | None = Field(default=None, strict=True, ge=1)
    tp: int = Field(default=1, ge=1)
    pp: int = Field(default=1, ge=1)
    dp: int = Field(default=1, ge=1)
    replicas: int = Field(default=1, ge=1)
    prefill_tp: int = Field(default=1, ge=1)
    prefill_pp: int = Field(default=1, ge=1)
    prefill_dp: int = Field(default=1, ge=1)
    prefill_replicas: int = Field(default=1, ge=1)
    decode_tp: int = Field(default=1, ge=1)
    decode_pp: int = Field(default=1, ge=1)
    decode_dp: int = Field(default=1, ge=1)
    decode_replicas: int = Field(default=1, ge=1)
    engine_version: str | None = None
    engine_settings: dict[str, JsonValue] = Field(default_factory=dict)
    role_engine_settings: dict[Literal["prefill", "decode"], dict[str, JsonValue]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_load_target(self) -> Self:
        if self.target_concurrency is not None and self.target_request_rate is not None:
            raise ValueError("Choose one replay load target: concurrency or request rate")
        min_input = int(self.mean_input_tokens * self.random_range_ratio)
        min_output = int(self.mean_output_tokens * self.random_range_ratio)
        if min_input < 1 or min_output < 1 or self.cached_prefix_tokens >= min_input:
            raise ValueError("Replay lengths must leave at least one non-prefix input and one output token")
        return self


class AICSupportResponse(BaseModel):
    supported: bool
    agg_supported: bool
    disagg_supported: bool
    epd_supported: bool = False
    reason: str | None = None
    constraints: dict[str, Any] = Field(default_factory=dict)


class AICSearchResponse(BaseModel):
    configs: list[dict[str, Any]] = Field(default_factory=list)
    chosen_mode: str | None = None
    execution_mode: Literal["engine_replay"] = "engine_replay"
    runtime_profile: str = "aisimulate-engine-replay-v1"
    search_complete: bool = False
    evaluated_candidates: int = Field(default=0, ge=0)
    warnings: list[str] = Field(default_factory=list)


class AICPlanningSearchResponse(AICSearchResponse):
    planning_search_options: dict[str, JsonValue]


class AICExperimentResponse(BaseModel):
    experiments: list[dict[str, Any]] = Field(default_factory=list)
