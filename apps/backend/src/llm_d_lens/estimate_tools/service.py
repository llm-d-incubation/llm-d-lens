"""Selection-aware dispatch, independent of legacy AIC HTTP routes."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import signal
import sys
from collections import Counter
from contextlib import redirect_stdout, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from pydantic import JsonValue, TypeAdapter

from llm_d_lens.infrastructure.process import spawn
from llm_d_lens.infrastructure.storage.paths import storage_path

from .aic.models import AICEstimateRequest
from .blis import RuntimeProfile
from .models import (
    BatchResult,
    BlisEngineDefaults,
    Candidate,
    CandidateComparison,
    CrossEvaluationSummary,
    EffectiveConfiguration,
    EstimateRequest,
    Evaluation,
    ExecutionStatus,
    MetricConstraint,
    MetricDefinition,
    OptimizeRequest,
    PreferredCandidate,
    Problem,
    RecommendationRequest,
    RecommendationResult,
    RunControls,
    SearchBudget,
    SearchOutcome,
    SLOAnnotation,
    ToolId,
    ToolRecommendations,
    ToolSLOVerdict,
    ToolSupport,
)


async def _isolated_aisimulate(request: EstimateRequest | OptimizeRequest | AICEstimateRequest, operation: str):
    if os.name != "posix":
        raise ValueError("Bounded exact evaluation requires POSIX process groups")
    encoded = request.model_dump_json(exclude_unset=operation == "recommend").encode()
    if len(encoded) > 1024 * 1024:
        raise ValueError("Estimate input exceeds the worker input limit")
    proxy = (
        {
            name: os.environ[name]
            for name in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")
            if name in os.environ
        }
        if operation == "recommend"
        else {}
    )
    launch = asyncio.create_task(
        spawn(
            [sys.executable, "-m", "llm_d_lens.estimate_tools.service", operation],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "HOME": str(Path.home()),
                "LANG": "C.UTF-8",
                **proxy,
            },
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    )
    readers: list[asyncio.Task] = []
    diagnostics = bytearray()
    stderr_reader = None
    status = None

    async def collect_stderr(process):
        while chunk := await process.stderr.read(64 * 1024):
            diagnostics.extend(chunk)
            del diagnostics[:-8192]

    async def collect(process):
        output = bytearray()
        exceeded = False
        while chunk := await process.stdout.read(64 * 1024):
            if exceeded:
                continue
            if len(output) + len(chunk) > 8 * 1024 * 1024:
                exceeded = True
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
            else:
                output.extend(chunk)
        if exceeded:
            raise ValueError("Estimate worker output exceeds its limit")
        return bytes(output)

    async def cleanup():
        try:
            process = await launch
        except OSError:
            return
        if process.stdin is not None:
            process.stdin.close()
        for reader in readers:
            if not reader.done():
                reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)

        async def discard():
            while await process.stdout.read(64 * 1024):
                pass

        drained = asyncio.create_task(discard())
        finished = asyncio.create_task(process.wait())
        pending = asyncio.gather(drained, finished, stderr_reader or collect_stderr(process))
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(asyncio.shield(pending), 1)
        except TimeoutError:
            pass
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await pending

    try:
        process = await asyncio.shield(launch)
        stderr_reader = asyncio.create_task(collect_stderr(process))
        reader = asyncio.create_task(collect(process))
        readers.append(reader)
        process.stdin.write(encoded)
        await process.stdin.drain()
        process.stdin.close()
        output = await reader
        if await process.wait() != 0:
            raise ValueError("AISimulate worker failed")
        if operation == "topology":
            result = TypeAdapter(dict[str, Any]).validate_json(output)
            status = "succeeded"
            return result
        result_type = {"estimate": Evaluation, "support": ToolSupport, "recommend": ToolRecommendations}[operation]
        result = result_type.model_validate_json(output)
        status = result.status
        return result
    finally:
        cleaning = asyncio.create_task(cleanup())
        interrupted = False
        while not cleaning.done():
            try:
                await asyncio.shield(cleaning)
            except asyncio.CancelledError:
                interrupted = True
        cleaning.result()
        if diagnostics and status not in {"succeeded", "supported"}:
            logging.getLogger(__name__).warning(
                "AISimulate %s diagnostics (status=%s): %s",
                operation,
                status or "incomplete",
                diagnostics.decode(errors="replace").rstrip(),
            )
        if interrupted:
            raise asyncio.CancelledError


async def estimate_aic_topology(request: AICEstimateRequest) -> dict[str, Any]:
    return await _isolated_aisimulate(request, "topology")


def _profiles(profiles: tuple[RuntimeProfile, ...]) -> tuple[RuntimeProfile, ...]:
    if len({profile.id for profile in profiles}) != len(profiles):
        raise ValueError("Managed runtime profile IDs must be unique")
    return profiles


def _public_blis_support(result: ToolSupport) -> ToolSupport:
    if result.tool != "blis":
        return result
    return result.model_copy(update={"runtime_profile": None, "resolved_input_digest": None, "revisions": {}})


def _discover(profiles: tuple[RuntimeProfile, ...]) -> list[ToolSupport]:
    from .aic import adapter
    from .blis import service as blis

    return [adapter.availability(), *(blis.availability(profile) for profile in profiles or (None,))]


def discover(*, blis_profiles: tuple[RuntimeProfile, ...] = ()) -> list[ToolSupport]:
    return [_public_blis_support(item) for item in _discover(_profiles(blis_profiles))]


async def support(
    request: EstimateRequest | OptimizeRequest | dict,
    *,
    blis_profiles: tuple[RuntimeProfile, ...] = (),
) -> list[ToolSupport]:
    request = TypeAdapter(EstimateRequest | OptimizeRequest).validate_python(request)
    profiles = _profiles(blis_profiles)
    results = []
    for tool in request.tools:
        if tool == "aisimulate":
            from .aic import adapter

            results.append(await adapter.support(request))
        else:
            from .blis import service as blis

            results.append(
                _public_blis_support(
                    blis.support(_blis_request_with_default_engine_version(request, profiles), profiles)
                )
            )
    return results


async def estimate(
    request: EstimateRequest | dict,
    *,
    blis_profiles: tuple[RuntimeProfile, ...] = (),
) -> BatchResult:
    estimator = EstimateService(blis_profiles=blis_profiles) if blis_profiles else default_estimator()
    return await estimator.estimate(request)


_BLIS_REQUIRED_ENGINE_SETTINGS: dict[str, JsonValue] = {
    "block_size": 16,
    "max_num_seqs": 64,
    "max_num_batched_tokens": 8192,
    "gpu_memory_utilization": 0.9,
}

_DEFAULT_BLIS_DISAGG_EPP_CONFIG = "\n".join(
    [
        "apiVersion: llm-d.ai/v1alpha1",
        "kind: EndpointPickerConfig",
        "plugins:",
        "  - type: disagg-profile-handler",
        "  - type: random-picker",
        "schedulingProfiles:",
        "  - name: prefill",
        "    plugins:",
        "      - pluginRef: random-picker",
        "  - name: decode",
        "    plugins:",
        "      - pluginRef: random-picker",
    ]
)

_DEFAULT_BLIS_DISAGG_ROUTER_SETTINGS: dict[str, JsonValue] = {
    "epp_flags": [
        "--endpoint-selector=llm-d.ai/inference-serving=true",
        "--endpoint-target-ports=8000",
        f"--config-text={_DEFAULT_BLIS_DISAGG_EPP_CONFIG}",
    ]
}


def _blis_request_with_default_engine_version(
    request: EstimateRequest | OptimizeRequest,
    profiles: tuple[RuntimeProfile, ...],
):
    from .blis import service as blis

    if request.configuration.engine_version is not None:
        return request
    profile = blis.resolve(request, profiles)
    if not isinstance(profile, RuntimeProfile):
        return request
    expected = profile.verified_request.configuration
    if request.configuration.engine != expected.engine or not expected.engine_version:
        return request
    updated = request.model_copy(deep=True)
    updated.configuration.engine_version = expected.engine_version
    return updated


def _prepare_blis_search_or_eval_request(
    request: EstimateRequest | RecommendationRequest,
    profile: RuntimeProfile,
    *,
    force_engine_version: bool = False,
    context_length: int | None = None,
):
    updated = request.model_copy(deep=True)
    expected = profile.verified_request.configuration
    if updated.configuration.engine == expected.engine and expected.engine_version:
        if force_engine_version or updated.configuration.engine_version is None:
            updated.configuration.engine_version = expected.engine_version
    for key, fallback in _BLIS_REQUIRED_ENGINE_SETTINGS.items():
        if key not in updated.configuration.engine_settings:
            updated.configuration.engine_settings[key] = expected.engine_settings.get(key, fallback)
    if "max_model_len" not in updated.configuration.engine_settings:
        resolved_context = (
            context_length
            or getattr(updated, "aisimulate_context_length", None)
            or max(4096, updated.workload.input_tokens + updated.workload.output_tokens)
        )
        updated.configuration.engine_settings["max_model_len"] = resolved_context
    if updated.configuration.mode == "disagg" and not updated.configuration.router_settings:
        updated.configuration.router_settings = dict(_DEFAULT_BLIS_DISAGG_ROUTER_SETTINGS)
    if isinstance(updated, EstimateRequest):
        updated.run = RunControls.model_validate(
            {**profile.verified_request.run.model_dump(), **updated.run.model_dump(exclude_none=True)}
        )
    return updated


def _blis_optimize_request(
    request: RecommendationRequest,
    run_controls: RunControls,
    wall_duration_s: float,
    max_evaluations: int,
    parallelism: int,
) -> OptimizeRequest:
    sweep = OptimizeRequest.model_validate(
        request.model_dump(
            include=set(OptimizeRequest.model_fields),
            exclude={"space": {"role_grids", "engine_settings", "offloads", "prefix_routing"}},
        )
    )
    sweep.run = run_controls
    sweep.budget.wall_duration_s = wall_duration_s
    sweep.budget.max_evaluations = max_evaluations
    sweep.budget.parallelism = parallelism
    sweep.budget.cross_evaluations = 0
    return sweep


def _blis_joint_targets(request: RecommendationRequest) -> tuple[float | None, float | None, float | None]:
    ttft_target = request.aisimulate_ttft_target_ms
    tpot_target = request.aisimulate_tpot_target_ms
    latency_target = request.aisimulate_e2e_target_ms
    for constraint in request.constraints.metrics:
        name = constraint.metric.name.lower()
        if "ttft" in name:
            ttft_target = constraint.threshold
        elif "tpot" in name or "itl" in name:
            tpot_target = constraint.threshold
        elif "e2e" in name:
            latency_target = constraint.threshold
    if ttft_target is None and tpot_target is None and latency_target is None:
        ttft_target = 2000.0
    return ttft_target, tpot_target, latency_target


def _blis_engine_setting_variants(request: RecommendationRequest) -> list[dict[str, JsonValue]]:
    base_patches: list[dict[str, JsonValue]]
    if request.space.engine_settings:
        keys = list(request.space.engine_settings.keys())
        base_patches = [
            dict(zip(keys, values, strict=True))
            for values in itertools.product(*(request.space.engine_settings[key] for key in keys))
        ]
    else:
        base_patches = [{}]
    if not request.space.prefix_routing:
        return base_patches
    return [
        {**patch, "enable_prefix_caching": enabled}
        for patch in base_patches
        for enabled in request.space.prefix_routing
    ]


_GLOBAL_UNSUPPORTED_CODES = frozenset(
    {
        "model_mapping_missing",
        "mode_not_supported",
        "runtime_not_configured",
        "search_not_verified",
        "execution_platform_unsupported",
    }
)


def _uniform_global_unsupported(candidates: list[Candidate]) -> Problem | None:
    if not candidates:
        return None
    codes: set[str] = set()
    first_error: Problem | None = None
    for candidate in candidates:
        if not candidate.evaluations:
            return None
        ev = candidate.evaluations[0]
        if ev.status != "unsupported" or ev.error is None or ev.error.code not in _GLOBAL_UNSUPPORTED_CODES:
            return None
        codes.add(ev.error.code)
        if first_error is None:
            first_error = ev.error
    return first_error if len(codes) == 1 else None


async def _run_blis_disagg_search(
    blis,
    request: RecommendationRequest,
    profile: RuntimeProfile,
    temp_dir: Path,
    run_controls: RunControls,
    deadline: float,
    max_evaluations: int,
    parallelism: int,
):
    axes = request.recommendation_axes()
    disagg_space = blis._DisaggSearchSpace(
        prefill_tensor_parallel=list(axes["prefill"]["tp"]),
        prefill_replicas=list(axes["prefill"]["replicas"]),
        decode_tensor_parallel=list(axes["decode"]["tp"]),
        decode_replicas=list(axes["decode"]["replicas"]),
    )
    offloads = list(request.space.offloads) if request.space.offloads else [request.configuration.offload]
    engine_patches = _blis_engine_setting_variants(request)
    candidates: list[Candidate] = []
    ranked_fingerprints: list[str] = []
    seen_ranked: set[str] = set()
    used_evaluations = 0
    search_complete = True
    termination_reason: Problem | None = None
    for offload, patch in itertools.product(offloads, engine_patches):
        remaining = deadline - asyncio.get_running_loop().time()
        remaining_budget = max_evaluations - used_evaluations
        if remaining <= 0 or remaining_budget <= 0:
            search_complete = False
            termination_reason = termination_reason or Problem(
                code="evaluation_budget_exhausted", message="Search exhausted its evaluation budget"
            )
            break
        configuration = request.configuration.model_copy(deep=True)
        configuration.offload = offload
        configuration.engine_settings.update(patch)
        disagg_request = blis._DisaggSearchRequest(
            tools=["blis"],
            runtime_profiles=request.runtime_profiles,
            model=request.model,
            hardware=request.hardware,
            configuration=configuration,
            workload=request.workload,
            constraints=request.constraints,
            run=run_controls,
            objective=request.objective,
            budget=SearchBudget(
                max_evaluations=remaining_budget,
                parallelism=parallelism,
                wall_duration_s=remaining,
                cross_evaluations=0,
            ),
            space=disagg_space,
        )
        part = await blis._search_disaggregated(
            disagg_request, profile, temp_dir, asyncio.Event(), prune_to_device_budget=True
        )
        if isinstance(part, Problem):
            if not candidates:
                return part
            search_complete = False
            termination_reason = part
            break
        global_unsupported = _uniform_global_unsupported(part.candidates)
        if global_unsupported is not None:
            if not candidates:
                return global_unsupported
            search_complete = False
            termination_reason = termination_reason or global_unsupported
            break
        candidates.extend(part.candidates)
        used_evaluations += len(part.candidates)
        for fingerprint in part.ranked_fingerprints:
            if fingerprint not in seen_ranked:
                seen_ranked.add(fingerprint)
                ranked_fingerprints.append(fingerprint)
        if not part.search_complete:
            search_complete = False
            termination_reason = termination_reason or part.termination_reason
    return blis._TopologySearchResult(
        candidates=candidates,
        ranked_fingerprints=ranked_fingerprints,
        search_complete=search_complete,
        termination_reason=termination_reason,
    )


def _failure(request: EstimateRequest, tool: ToolId, status: ExecutionStatus, code: str, message: str) -> Evaluation:
    return Evaluation(
        tool=tool,
        strategy="exact" if tool == "blis" else "engine_replay",
        runtime_profile=None if tool == "blis" else request.runtime_profiles.get(tool),
        configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
        status=status,
        error=Problem(code=code, message=message),
    )


def _metric_key(metric: MetricDefinition) -> tuple[str, str, str, str, str, str]:
    return (metric.name, metric.unit, metric.statistic, metric.formula, metric.population, metric.window)


def _compare_candidate(candidate: Candidate) -> CandidateComparison | None:
    aisim_ok = [ev for ev in candidate.evaluations if ev.tool == "aisimulate" and ev.status == "succeeded"]
    blis_ok = [ev for ev in candidate.evaluations if ev.tool == "blis" and ev.status == "succeeded"]
    if not aisim_ok or not blis_ok:
        return None
    if len(aisim_ok) > 1 or len(blis_ok) > 1:
        return CandidateComparison(status="not_comparable", reason="ambiguous_evidence")
    ae, be = aisim_ok[0], blis_ok[0]
    if ae.configuration_fingerprint != be.configuration_fingerprint:
        return CandidateComparison(status="not_comparable", reason="configuration_identity_differ")
    if (
        ae.effective_inputs is None
        or be.effective_inputs is None
        or ae.effective_inputs.has_unknown()
        or be.effective_inputs.has_unknown()
    ):
        return CandidateComparison(status="not_comparable", reason="effective_inputs_unknown")
    if ae.effective_inputs != be.effective_inputs:
        return CandidateComparison(status="not_comparable", reason="effective_inputs_differ")
    aisim_counts = Counter(_metric_key(metric) for metric in ae.metrics)
    blis_counts = Counter(_metric_key(metric) for metric in be.metrics)
    if any(count > 1 for count in aisim_counts.values()) or any(count > 1 for count in blis_counts.values()):
        return CandidateComparison(status="not_comparable", reason="ambiguous_evidence")
    blis_keys = set(blis_counts)
    matched = [
        MetricDefinition(
            name=metric.name,
            unit=metric.unit,
            statistic=metric.statistic,
            formula=metric.formula,
            population=metric.population,
            window=metric.window,
        )
        for metric in ae.metrics
        if _metric_key(metric) in blis_keys
    ]
    if not matched:
        return CandidateComparison(status="not_comparable", reason="no_matching_metric")
    return CandidateComparison(status="comparable", matched_metrics=matched)


def _annotate_slos(candidate: Candidate, constraints: list[MetricConstraint]) -> list[SLOAnnotation] | None:
    if candidate.comparison is None or candidate.comparison.status != "comparable" or not constraints:
        return None
    ae = next(ev for ev in candidate.evaluations if ev.tool == "aisimulate" and ev.status == "succeeded")
    be = next(ev for ev in candidate.evaluations if ev.tool == "blis" and ev.status == "succeeded")
    aisim_by_key = {_metric_key(metric): metric.value for metric in ae.metrics}
    blis_by_key = {_metric_key(metric): metric.value for metric in be.metrics}
    matched_keys = {_metric_key(metric) for metric in candidate.comparison.matched_metrics}
    annotations: list[SLOAnnotation] = []
    for constraint in constraints:
        key = _metric_key(constraint.metric)
        if key not in matched_keys:
            continue
        aisim_val = aisim_by_key[key]
        blis_val = blis_by_key[key]
        aisim_passed = (
            aisim_val <= constraint.threshold
            if constraint.comparison == "le"
            else aisim_val >= constraint.threshold
        )
        blis_passed = (
            blis_val <= constraint.threshold
            if constraint.comparison == "le"
            else blis_val >= constraint.threshold
        )
        passing = [tool for tool, passed in (("aisimulate", aisim_passed), ("blis", blis_passed)) if passed]
        verdict = "both_pass" if len(passing) == 2 else "split" if len(passing) == 1 else "both_fail"
        annotations.append(
            SLOAnnotation(
                constraint=constraint,
                verdict=verdict,
                passing_tools=passing,
                tool_verdicts=[
                    ToolSLOVerdict(tool="aisimulate", value=aisim_val, passed=aisim_passed),
                    ToolSLOVerdict(tool="blis", value=blis_val, passed=blis_passed),
                ],
            )
        )
    return annotations or None


class EstimateService:
    """Process-local admission and deadlines for independent request-response work."""

    _aisimulate = staticmethod(_isolated_aisimulate)

    def __init__(
        self,
        *,
        blis_profiles: tuple[RuntimeProfile, ...] = (),
        max_active: int = 4,
        wall_timeout_s: float = 120,
    ):
        if max_active < 1 or not 0 < wall_timeout_s <= 120:
            raise ValueError("Estimate limits require positive admission and a deadline of at most 120 seconds")
        self.profiles = _profiles(blis_profiles)
        self.max_active = max_active
        self.wall_timeout_s = wall_timeout_s
        self._active = 0

    def discover(self) -> list[ToolSupport]:
        return [_public_blis_support(self._execution_support(item)) for item in _discover(self.profiles)]

    async def support(self, request: EstimateRequest | OptimizeRequest | dict) -> list[ToolSupport]:
        from .blis import service as blis

        request = TypeAdapter(EstimateRequest | OptimizeRequest).validate_python(request)
        if self._active >= self.max_active:
            return [
                ToolSupport(
                    tool=tool,
                    available=False,
                    status="unknown",
                    reason=Problem(code="estimate_busy", message="Estimate admission limit reached"),
                )
                for tool in request.tools
            ]
        self._active += 1
        try:
            results = []
            for tool in request.tools:
                if tool == "blis":
                    results.append(
                        _public_blis_support(
                            self._execution_support(
                                blis.support(
                                    _blis_request_with_default_engine_version(request, self.profiles), self.profiles
                                )
                            )
                        )
                    )
                    continue
                try:
                    async with asyncio.timeout(self.wall_timeout_s):
                        results.append(await self._aisimulate(request, "support"))
                except TimeoutError:
                    results.append(
                        ToolSupport(
                            tool="aisimulate",
                            available=False,
                            status="unknown",
                            reason=Problem(code="support_probe_timeout", message="AISimulate support probe timed out"),
                        )
                    )
                except Exception as error:
                    logging.getLogger(__name__).warning("AISimulate support worker failed: %s", type(error).__name__)
                    results.append(
                        ToolSupport(
                            tool="aisimulate",
                            available=False,
                            status="unknown",
                            reason=Problem(
                                code="support_probe_failed",
                                message="AISimulate support worker failed. Check the backend logs for details.",
                            ),
                        )
                    )
            return results
        finally:
            self._active -= 1

    def _execution_support(self, item: ToolSupport) -> ToolSupport:
        confirmed = any(
            profile.id == item.runtime_profile and profile.kernel_construction == "confirmed" and profile.result_digest
            for profile in self.profiles
        )
        if item.tool == "blis" and item.available and confirmed:
            item = item.model_copy(deep=True)
            for capability in item.capabilities:
                if capability.operation == "native_exact":
                    capability.enabled = True
                    capability.reason = "Locked runtime with request-specific catalog/compiler checks"
            item.warnings = [
                warning for warning in item.warnings if warning != "Runtime support does not enable Lens BLIS execution"
            ]
        return item

    async def _blis(self, request: EstimateRequest, profile: RuntimeProfile | Problem | None = None) -> Evaluation:
        from .blis import service as blis

        request = _blis_request_with_default_engine_version(request, self.profiles)
        if profile is None:
            profile = blis.resolve(request, self.profiles)
        if isinstance(profile, Problem):
            return Evaluation(
                tool="blis",
                strategy="exact",
                configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
                status="unavailable" if profile.code == "runtime_not_configured" else "unsupported",
                error=profile,
            )
        supported = blis.support(request, (profile,))
        if supported.status != "supported":
            return Evaluation(
                tool="blis",
                strategy="exact",
                configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
                status="unsupported" if supported.available or supported.status == "unsupported" else "unavailable",
                error=supported.reason or Problem(code="execution_not_verified", message="BLIS input is not verified"),
                evidence_maturity=supported.evidence_maturity,
                warnings=supported.warnings,
            )

        scratch = storage_path("scratch", "estimate-tools")
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        with TemporaryDirectory(prefix="exact-", dir=scratch) as temporary:
            directory = Path(temporary) / "bundle"
            executed = await blis._execute_bundle(request, profile, directory, asyncio.Event())
            if isinstance(executed, Problem):
                return blis.public_estimate_result(
                    _failure(request, "blis", "failed", executed.code, executed.message), profile
                )
            stderr_text = ""
            if executed.returncode != 0:
                stderr = directory / "stderr.log"
                stderr_text = stderr.read_text(errors="replace")[-8192:] if stderr.is_file() else ""
            result = blis._parse_result(
                request,
                profile,
                directory,
                (directory / "stdout.log").read_bytes(),
                returncode=executed.returncode,
                execution_status=executed.status,
                output_truncated=executed.output_truncated,
            )
            if (
                result.error
                and result.error.code == "process_failed"
                and all(
                    marker in stderr_text
                    for marker in ("kernel reports", "per-rank fixed occupancy", "A per-rank figure cannot exceed")
                )
            ):
                result.error = Problem(
                    code="native_memory_layout_rejected",
                    message=(
                        "BLIS rejected the native per-rank memory layout for this model and topology; "
                        "check model size, TP and explicit expert parallelism. No memory budget was guessed"
                    ),
                )
            return blis.public_estimate_result(result, profile)

    async def _one(self, request: EstimateRequest, tool: ToolId, deadline: float) -> Evaluation:
        profile: RuntimeProfile | Problem | None = None
        if tool == "blis":
            from .blis import service as blis

            profile = blis.resolve(request, self.profiles)
        try:
            async with asyncio.timeout_at(deadline):
                if tool == "blis":
                    return await self._blis(request, profile)
                return await self._aisimulate(request, "estimate")
        except TimeoutError:
            result = _failure(request, tool, "timed_out", "execution_timed_out", "Estimate deadline exceeded")
        except Exception:
            result = _failure(request, tool, "failed", "tool_estimate_failed", f"{tool} estimation failed")
        if tool == "blis" and isinstance(profile, RuntimeProfile):
            return blis.public_estimate_result(result, profile)
        return result

    async def estimate(self, request: EstimateRequest | dict) -> BatchResult:
        request = EstimateRequest.model_validate(request)
        if self._active >= self.max_active:
            return BatchResult(
                outcome="failed",
                evaluations=[
                    _failure(request, tool, "failed", "estimate_busy", "Estimate admission limit reached")
                    for tool in request.tools
                ],
            )
        self._active += 1
        deadline = asyncio.get_running_loop().time() + min(
            request.run.wall_timeout_s or self.wall_timeout_s, self.wall_timeout_s
        )
        tasks = [asyncio.create_task(self._one(request, tool, deadline)) for tool in request.tools]
        try:
            evaluations = await asyncio.gather(*tasks)
            successes = sum(evaluation.status == "succeeded" for evaluation in evaluations)
            outcome = "succeeded" if successes == len(evaluations) else "partial" if successes else "failed"
            return BatchResult(outcome=outcome, evaluations=evaluations)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            cleaning = asyncio.gather(*tasks, return_exceptions=True)
            interrupted = False
            while not cleaning.done():
                try:
                    await asyncio.shield(cleaning)
                except asyncio.CancelledError:
                    interrupted = True
            self._active -= 1
            if interrupted:
                raise asyncio.CancelledError

    async def _recommend_blis(self, request: RecommendationRequest, deadline: float) -> ToolRecommendations:
        from .blis import service as blis

        if request.skip_blis_search:
            return ToolRecommendations(
                tool="blis",
                status="unsupported",
                reason=Problem(
                    code="cross_evaluation_only",
                    message="BLIS full-grid sweep skipped; using cross-evaluation for top candidates",
                ),
            )
        if request.workload.distribution != "constant":
            return ToolRecommendations(
                tool="blis",
                status="unsupported",
                reason=Problem(
                    code="workload_not_representable", message="BLIS recommendation requires constant tokens"
                ),
            )
        request = _blis_request_with_default_engine_version(request, self.profiles)
        profile = blis.resolve(request, self.profiles)
        if isinstance(profile, Problem):
            status = "unavailable" if profile.code == "runtime_not_configured" else "unsupported"
            return ToolRecommendations(tool="blis", status=status, reason=profile)
        available = blis.availability(profile)
        if not available.available:
            return ToolRecommendations(tool="blis", status="unavailable", reason=available.reason)
        if not profile.catalog_execution or profile.kernel_construction != "confirmed" or not profile.result_digest:
            return ToolRecommendations(
                tool="blis",
                status="unsupported",
                reason=Problem(code="search_not_verified", message="BLIS search requires a verified catalog profile"),
            )
        request = _prepare_blis_search_or_eval_request(request, profile)
        scratch = storage_path("scratch", "estimate-tools")
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError
        run_controls = RunControls.model_validate(
            {**profile.verified_request.run.model_dump(), **request.run.model_dump(exclude_none=True)}
        )
        max_evaluations = request.evaluation_limit("blis")
        parallelism = max(1, request.budget.parallelism - 1)
        with TemporaryDirectory(prefix="recommend-", dir=scratch) as temporary:
            temp_dir = Path(temporary)
            if request.space.mode == "find_capacity":
                sweep = _blis_optimize_request(request, run_controls, remaining, max_evaluations, parallelism)
                result = await blis._sweep_capacity(sweep, profile, temp_dir, asyncio.Event())
            elif request.configuration.mode == "disagg":
                result = await _run_blis_disagg_search(
                    blis, request, profile, temp_dir, run_controls, deadline, max_evaluations, parallelism
                )
            elif request.space.offloads or request.space.prefix_routing or request.space.engine_settings:
                ttft_target, tpot_target, latency_target = _blis_joint_targets(request)
                colocated_axes = request.recommendation_axes()["colocated"]
                joint_sweep = blis._JointSweepRequest(
                    tools=["blis"],
                    runtime_profiles=request.runtime_profiles,
                    model=request.model,
                    hardware=request.hardware,
                    configuration=request.configuration,
                    workload=request.workload,
                    constraints=request.constraints,
                    run=run_controls,
                    mode="economic" if request.aisimulate_target == "min_gpus" else "performance",
                    budget=SearchBudget(
                        max_evaluations=max_evaluations,
                        parallelism=parallelism,
                        wall_duration_s=remaining,
                        cross_evaluations=0,
                    ),
                    space=blis._JointSearchSpace(
                        tensor_parallel=list(colocated_axes["tp"]),
                        replicas=list(colocated_axes["replicas"]),
                        engine_settings=_blis_engine_setting_variants(request),
                        offloads=(
                            list(request.space.offloads)
                            if request.space.offloads
                            else [request.configuration.offload]
                        ),
                        ttft_target_ms=ttft_target,
                        tpot_target_ms=tpot_target,
                        latency_target_ms=latency_target,
                    ),
                )
                result = await blis._search_joint(
                    joint_sweep, profile, temp_dir, asyncio.Event(), prune_to_device_budget=True
                )
            else:
                sweep = _blis_optimize_request(request, run_controls, remaining, max_evaluations, parallelism)
                colocated_axes = request.recommendation_axes()["colocated"]
                sweep.space.tensor_parallel = list(colocated_axes["tp"])
                sweep.space.replicas = list(colocated_axes["replicas"])
                result = await blis._search_topologies(
                    sweep, profile, temp_dir, asyncio.Event(), prune_to_device_budget=True
                )
        if isinstance(result, Problem):
            return ToolRecommendations(tool="blis", status="unsupported", reason=result)
        if isinstance(result, blis._JointSweepResult):
            candidates = [
                Candidate(
                    effective_configuration=point.effective_configuration,
                    generated_by=["blis"],
                    evaluations=[point.evaluation],
                )
                for point in result.points
            ]
            ranked_fingerprints = [rec.effective_configuration.fingerprint for rec in result.recommendations]
        elif isinstance(result, blis._CapacitySweepResult):
            candidates = [
                Candidate(
                    effective_configuration=point.effective_configuration,
                    generated_by=["blis"],
                    evaluations=[point.evaluation],
                )
                for point in result.points
            ]
            ranked_fingerprints = list(
                dict.fromkeys(
                    point.effective_configuration.fingerprint
                    for point in result.points
                    if point.evaluation.status == "succeeded"
                )
            )
        else:
            candidates = result.candidates
            ranked_fingerprints = result.ranked_fingerprints
        evaluations = [evaluation for candidate in candidates for evaluation in candidate.evaluations]
        if not any(evaluation.status == "succeeded" for evaluation in evaluations):
            status = (
                "unsupported" if evaluations and all(item.status == "unsupported" for item in evaluations) else "failed"
            )
            return ToolRecommendations(
                tool="blis",
                status=status,
                search_complete=result.search_complete,
                reason=result.termination_reason or next((item.error for item in evaluations if item.error), None),
            )
        indexed = {candidate.effective_configuration.fingerprint: candidate for candidate in candidates}
        warnings = ["Only BLIS candidates satisfying the requested constraints and objective definition are included."]
        if unsuccessful := sum(evaluation.status != "succeeded" for evaluation in evaluations):
            warnings.append(f"{unsuccessful} BLIS evaluations did not succeed.")
        return ToolRecommendations(
            tool="blis",
            status="succeeded",
            search_complete=result.search_complete,
            reason=result.termination_reason,
            candidates=[indexed[fingerprint] for fingerprint in ranked_fingerprints if fingerprint in indexed],
            warnings=warnings,
        )

    async def _recommend_one(
        self, request: RecommendationRequest, tool: ToolId, deadline: float
    ) -> ToolRecommendations:
        try:
            if tool == "blis":
                return await self._recommend_blis(request, deadline)
            async with asyncio.timeout_at(deadline):
                return await self._aisimulate(request, "recommend")
        except TimeoutError:
            return ToolRecommendations(
                tool=tool,
                status="timed_out",
                reason=Problem(code="search_timed_out", message="Search deadline exceeded"),
            )
        except Exception:
            logging.getLogger(__name__).exception("%s recommendation failed", tool)
            return ToolRecommendations(
                tool=tool, status="failed", reason=Problem(code="tool_search_failed", message=f"{tool} search failed")
            )

    async def _cross_evaluate_blis(
        self, request: RecommendationRequest, candidate: Candidate, deadline: float
    ) -> Evaluation:
        from .blis import service as blis

        cand_fp = candidate.effective_configuration.fingerprint
        child = EstimateRequest(
            tools=["blis"],
            runtime_profiles={"blis": request.runtime_profiles["blis"]} if "blis" in request.runtime_profiles else {},
            model=candidate.effective_configuration.model,
            hardware=candidate.effective_configuration.hardware,
            configuration=candidate.effective_configuration.configuration,
            workload=request.workload,
            constraints=request.constraints,
            run=request.run.model_copy(update={"wall_timeout_s": None}),
        )
        profile = blis.resolve(child, self.profiles)
        if isinstance(profile, RuntimeProfile):
            prepared = _prepare_blis_search_or_eval_request(
                child,
                profile,
                force_engine_version=True,
                context_length=request.aisimulate_context_length,
            )
        else:
            prepared = _blis_request_with_default_engine_version(child, self.profiles)
        prepared_fp = EffectiveConfiguration.from_request(prepared).fingerprint
        evaluation = await self._one(prepared, "blis", deadline)
        if evaluation.configuration_fingerprint != prepared_fp:
            evaluation = Evaluation(
                tool="blis",
                strategy=evaluation.strategy,
                runtime_profile=evaluation.runtime_profile,
                configuration_fingerprint=prepared_fp,
                status="failed",
                error=Problem(
                    code="configuration_identity_mismatch",
                    message="Target evaluation returned a mismatched configuration fingerprint",
                ),
            )
        if prepared_fp != cand_fp:
            evaluation = evaluation.model_copy(update={"candidate_configuration_fingerprint": cand_fp})
        return evaluation

    async def recommend(self, request: RecommendationRequest | dict) -> RecommendationResult:
        request = RecommendationRequest.model_validate(request)
        if self._active >= self.max_active:
            return RecommendationResult(
                outcome="failed",
                candidates=[],
                search_complete=False,
                searches=[
                    SearchOutcome(
                        tool=tool,
                        status="failed",
                        reason=Problem(code="estimate_busy", message="Estimate admission limit reached"),
                    )
                    for tool in request.tools
                ],
            )
        deadline = asyncio.get_running_loop().time() + min(
            request.budget.wall_duration_s, request.run.wall_timeout_s or self.wall_timeout_s, self.wall_timeout_s
        )
        self._active += 1
        try:
            async with asyncio.TaskGroup() as group:
                tasks = [group.create_task(self._recommend_one(request, tool, deadline)) for tool in request.tools]
            results = [task.result() for task in tasks]
            candidates = Candidate.union(candidate for result in results for candidate in result.candidates)
            cross_evaluation: CrossEvaluationSummary | None = None
            preferred: PreferredCandidate | None = None
            if request.budget.cross_evaluations > 0:
                results_by_tool = {result.tool: result for result in results}
                aisim_result = results_by_tool.get("aisimulate")
                blis_result = results_by_tool.get("blis")
                by_fingerprint = {candidate.effective_configuration.fingerprint: candidate for candidate in candidates}
                attempted = 0
                skipped = 0
                stop_reason = "exhausted"
                if aisim_result is not None and aisim_result.status == "succeeded" and aisim_result.candidates:
                    seen: set[str] = set()
                    for aisim_cand in aisim_result.candidates:
                        fp = aisim_cand.effective_configuration.fingerprint
                        if fp in seen:
                            continue
                        seen.add(fp)
                        merged = by_fingerprint[fp]
                        if any(ev.tool == "blis" and ev.status == "succeeded" for ev in merged.evaluations):
                            skipped += 1
                            continue
                        if asyncio.get_running_loop().time() >= deadline:
                            stop_reason = "deadline_reached"
                            break
                        if attempted >= request.budget.cross_evaluations:
                            stop_reason = "quota_reached"
                            break
                        attempted += 1
                        merged.evaluations.append(await self._cross_evaluate_blis(request, merged, deadline))
                cross_evaluation = CrossEvaluationSummary(
                    attempted=attempted,
                    skipped=skipped,
                    stop_reason=stop_reason,
                )
                for candidate in candidates:
                    candidate.comparison = _compare_candidate(candidate)
                    if (
                        candidate.comparison is not None
                        and candidate.comparison.status == "comparable"
                        and "aisimulate" in candidate.generated_by
                    ):
                        candidate.slo_annotations = _annotate_slos(candidate, request.constraints.metrics)
                if aisim_result is not None and aisim_result.candidates:
                    preferred = PreferredCandidate(
                        configuration_fingerprint=aisim_result.candidates[0].effective_configuration.fingerprint,
                        generating_tool="aisimulate",
                    )
                elif blis_result is not None and blis_result.candidates:
                    preferred = PreferredCandidate(
                        configuration_fingerprint=blis_result.candidates[0].effective_configuration.fingerprint,
                        generating_tool="blis",
                    )
        finally:
            self._active -= 1
        successes = sum(result.status == "succeeded" for result in results)
        return RecommendationResult(
            outcome="succeeded" if successes == len(results) else "partial" if successes else "failed",
            searches=[SearchOutcome.model_validate(result.model_dump(exclude={"candidates"})) for result in results],
            search_complete=all(result.status == "succeeded" and result.search_complete for result in results),
            candidates=candidates,
            cross_evaluation=cross_evaluation,
            preferred=preferred,
        )


_default: EstimateService | None = None


def blis_engine_defaults(runtime_profile: str | None = None) -> BlisEngineDefaults | None:
    """Read form defaults without checking that the runtime can execute."""
    if _default is not None:
        profiles = _default.profiles
    else:
        binary, inputs = os.environ.get("LENS_BLIS_BINARY"), os.environ.get("LENS_BLIS_INPUTS")
        if bool(binary) != bool(inputs):
            raise ValueError("LENS_BLIS_BINARY and LENS_BLIS_INPUTS must be configured together")
        if binary and inputs:
            from .blis.service import baseline_profile

            version = os.environ.get("LENS_BLIS_V4_ENGINE_VERSION")
            if bool(os.environ.get("LENS_BLIS_INPUTS_SHA256")) != bool(version):
                raise ValueError("LENS_BLIS_INPUTS_SHA256 and LENS_BLIS_V4_ENGINE_VERSION must be configured together")
            profile = baseline_profile(binary=Path(binary), inputs=Path(inputs))
            if version:
                profile.id = "blis-v4-operator"
                profile.verified_request.configuration.engine_version = version
            else:
                # Legacy operator lock variants share the same declarations; support resolves the actual lock.
                complete = baseline_profile(binary=profile.binary, inputs=profile.inputs, complete_catalog=True)
                if runtime_profile in {profile.id, complete.id, f"{profile.id}-operator", f"{complete.id}-operator"}:
                    profile.id = runtime_profile
            profiles = (profile,)
        else:
            from .blis.install import installed_profile

            profile = installed_profile(declarations_only=True)
            profiles = (profile,) if profile is not None else ()
    if runtime_profile is not None:
        profiles = tuple(profile for profile in profiles if profile.id == runtime_profile)
    if len(profiles) != 1:
        return None
    configuration = profiles[0].verified_request.configuration
    return BlisEngineDefaults(
        engine=configuration.engine,
        engine_version=configuration.engine_version,
        engine_settings=configuration.engine_settings,
    )


def activate_managed_blis(profile: RuntimeProfile) -> None:
    global _default
    if _default is None:
        _default = EstimateService(blis_profiles=(profile,))
    else:
        _default.profiles = (profile,)


def default_estimator() -> EstimateService:
    global _default
    if _default is None:
        binary, inputs = os.environ.get("LENS_BLIS_BINARY"), os.environ.get("LENS_BLIS_INPUTS")
        if bool(binary) != bool(inputs):
            raise ValueError("LENS_BLIS_BINARY and LENS_BLIS_INPUTS must be configured together")
        profiles = ()
        if binary and inputs:
            from .blis.service import configured_profile

            profiles = (
                configured_profile(
                    binary=Path(binary).expanduser().absolute(),
                    inputs=Path(inputs).expanduser().absolute(),
                    inputs_digest=os.environ.get("LENS_BLIS_INPUTS_SHA256"),
                    engine_version=os.environ.get("LENS_BLIS_V4_ENGINE_VERSION"),
                    enable_pd_validation=os.environ.get("LENS_BLIS_V4_VALIDATE_PD", "1") == "1",
                ),
            )
        else:
            from .blis.install import installed_profile

            try:
                installed = installed_profile()
            except ValueError:
                logging.getLogger(__name__).warning(
                    "Ignoring invalid optional managed BLIS installation; run BLIS check"
                )
                installed = None
            if installed is not None:
                profiles = (installed,)
        _default = EstimateService(blis_profiles=profiles)
    return _default


if __name__ == "__main__":
    from .aic import adapter

    operation = sys.argv[1]
    if operation not in {"estimate", "support", "recommend", "topology"}:
        raise SystemExit(2)
    payload = sys.stdin.buffer.read(1024 * 1024 + 1)
    with redirect_stdout(sys.stderr):
        if operation == "topology":
            from .aic.service import estimate_sync

            output = json.dumps(estimate_sync(AICEstimateRequest.model_validate_json(payload)), allow_nan=False)
        elif operation == "recommend":
            result = asyncio.run(adapter.recommend(RecommendationRequest.model_validate_json(payload)))
            output = result.model_dump_json()
        else:
            request = TypeAdapter(EstimateRequest | OptimizeRequest).validate_json(payload)
            result = asyncio.run(adapter.estimate(request) if operation == "estimate" else adapter.support(request))
            output = result.model_dump_json()
    sys.stdout.write(output)
