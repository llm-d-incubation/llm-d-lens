"""Selection-aware dispatch, independent of legacy AIC HTTP routes."""

from __future__ import annotations

from pydantic import TypeAdapter

from .blis import RuntimeProfile
from .models import (
    BatchResult,
    EstimateRequest,
    OptimizeRequest,
    ToolSupport,
)


def _profiles(profiles: tuple[RuntimeProfile, ...]) -> tuple[RuntimeProfile, ...]:
    if len({profile.id for profile in profiles}) != len(profiles):
        raise ValueError("Managed runtime profile IDs must be unique")
    return profiles


def _public_blis_support(result: ToolSupport) -> ToolSupport:
    return result.model_copy(update={"runtime_profile": None, "resolved_input_digest": None, "revisions": {}})


def discover(*, blis_profiles: tuple[RuntimeProfile, ...] = ()) -> list[ToolSupport]:
    from .aic import adapter
    from .blis import service as blis

    profiles = _profiles(blis_profiles)
    return [
        adapter.availability(),
        *(_public_blis_support(blis.availability(profile)) for profile in profiles or (None,)),
    ]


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

            results.append(_public_blis_support(blis.support(request, profiles)))
    return results


async def estimate(
    request: EstimateRequest | dict,
    *,
    blis_profiles: tuple[RuntimeProfile, ...] = (),
) -> BatchResult:
    request = EstimateRequest.model_validate(request)
    profiles = _profiles(blis_profiles)
    evaluations = []
    for tool in request.tools:
        if tool == "aisimulate":
            from .aic import adapter

            evaluations.append(await adapter.estimate(request))
        else:
            from .blis import service as blis

            evaluations.append(await blis.estimate(request, profiles))
    successes = sum(evaluation.status == "succeeded" for evaluation in evaluations)
    outcome = "succeeded" if successes == len(evaluations) else "partial" if successes else "failed"
    return BatchResult(outcome=outcome, evaluations=evaluations)
