"""Selection must be validated before any native tool is called."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from llm_d_lens.estimate_tools import service
from llm_d_lens.estimate_tools.aic import adapter
from llm_d_lens.estimate_tools.models import EffectiveConfiguration, EstimateRequest, Evaluation, Problem


def payload(**changes):
    return {
        "model": {"name": "example/model"},
        "hardware": {"profile_id": "nvidia", "model": "H100", "nodes": 1, "devices_per_node": 8},
        **changes,
    }


@pytest.fixture(autouse=True)
def direct_adapter(monkeypatch):
    async def dispatch(request, operation):
        return await getattr(adapter, operation)(request)

    monkeypatch.setattr(service.EstimateService, "_aisimulate", staticmethod(dispatch))
    monkeypatch.setattr(service, "_default", service.EstimateService())


@pytest.mark.asyncio
async def test_default_invokes_only_aisimulate_once(monkeypatch):
    request = EstimateRequest.model_validate(payload())
    result = Evaluation(
        tool="aisimulate",
        strategy="native_exact",
        status="succeeded",
        configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
    )
    native = AsyncMock(return_value=result)
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(payload())
    native.assert_awaited_once_with(request)
    assert batch.outcome == "succeeded"
    assert [evaluation.tool for evaluation in batch.evaluations] == ["aisimulate"]


@pytest.mark.asyncio
async def test_blis_only_never_invokes_aisimulate(monkeypatch):
    native = AsyncMock()
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(payload(tools=["blis"]))
    native.assert_not_awaited()
    assert batch.outcome == "failed"
    assert batch.evaluations[0].status == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("native_status,outcome", [("succeeded", "partial"), ("failed", "failed")])
async def test_both_tools_retain_independent_outcomes(monkeypatch, native_status, outcome):
    request = EstimateRequest.model_validate(payload(tools=["blis", "aisimulate"]))
    result = Evaluation(
        tool="aisimulate",
        strategy="native_exact",
        status=native_status,
        error=Problem(code="native_estimate_failed", message="Fixture failure") if native_status == "failed" else None,
        configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
    )
    native = AsyncMock(return_value=result)
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(request)
    native.assert_awaited_once_with(request)
    assert batch.outcome == outcome
    assert [evaluation.tool for evaluation in batch.evaluations] == ["blis", "aisimulate"]
    assert batch.evaluations[0].status == "unavailable"
    assert batch.evaluations[0].error.code == "runtime_not_configured"
    assert batch.evaluations[1] == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"tools": []},
        {"tools": ["blis", "blis"]},
        {"tools": ["unknown"]},
        {"workload": {"concurrency": 2, "request_rate": 2}},
    ],
)
async def test_invalid_requests_fail_before_dispatch(monkeypatch, changes):
    native = AsyncMock()
    monkeypatch.setattr(adapter, "estimate", native)
    with pytest.raises(ValidationError):
        await service.estimate(payload(**changes))
    native.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_exception_preserves_other_outcome(monkeypatch):
    native = AsyncMock(side_effect=RuntimeError("Private upstream details"))
    monkeypatch.setattr(adapter, "estimate", native)
    batch = await service.estimate(payload(tools=["aisimulate", "blis"]))
    assert batch.outcome == "failed"
    assert [evaluation.status for evaluation in batch.evaluations] == ["failed", "unavailable"]
    assert batch.evaluations[0].error.code == "tool_estimate_failed"
    assert "Private" not in batch.model_dump_json()


@pytest.mark.asyncio
async def test_deadline_preserves_completed_tool_result(monkeypatch):
    estimator = service.EstimateService(wall_timeout_s=0.02)
    request = EstimateRequest.model_validate(payload(tools=["blis", "aisimulate"]))
    successful = Evaluation(
        tool="aisimulate",
        strategy="native_exact",
        status="succeeded",
        configuration_fingerprint=EffectiveConfiguration.from_request(request).fingerprint,
    )

    async def blocked(_request, _profile=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(estimator, "_blis", blocked)
    monkeypatch.setattr(adapter, "estimate", AsyncMock(return_value=successful))
    batch = await estimator.estimate(request)
    assert batch.outcome == "partial"
    assert batch.evaluations[0].status == "timed_out"
    assert batch.evaluations[1] == successful
    assert estimator._active == 0


@pytest.mark.asyncio
async def test_admission_and_cancellation_release_capacity(monkeypatch):
    estimator = service.EstimateService(max_active=1)
    started, cleaned = asyncio.Event(), asyncio.Event()

    async def blocked(_request):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(adapter, "estimate", blocked)
    task = asyncio.create_task(estimator.estimate(payload()))
    await asyncio.wait_for(started.wait(), 1)
    rejected = await estimator.estimate(payload())
    assert rejected.evaluations[0].error.code == "estimate_busy"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cleaned.is_set()
    assert estimator._active == 0


@pytest.mark.asyncio
async def test_real_aisimulate_worker_preserves_unsupported_semantics():
    request = EstimateRequest.model_validate(payload(model={"name": "example/model", "precision": "fp8"}))
    async with asyncio.timeout(20):
        result = await service._isolated_aisimulate(request, "estimate")
    assert result.status == "unsupported"
    assert result.error.code == "precision_mapping_missing"


@pytest.mark.asyncio
async def test_real_worker_logs_bounded_stderr(monkeypatch, caplog):
    import sys

    from llm_d_lens.infrastructure.process import spawn

    async def launch(*args, **kwargs):
        return await spawn(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdin.read(); sys.stderr.write('discard-me' + 'x' * 262144 + 'native detail'); sys.exit(1)",
            ],
            **kwargs,
        )

    monkeypatch.setattr(service, "spawn", launch)
    async with asyncio.timeout(5):
        with pytest.raises(ValueError, match="AISimulate worker failed"):
            await service._isolated_aisimulate(EstimateRequest.model_validate(payload()), "estimate")
    assert "native detail" in caplog.text
    assert "discard-me" not in caplog.text
    assert len(caplog.records[-1].message) < 8300


@pytest.mark.asyncio
async def test_real_worker_cancellation_reaps_process_group(monkeypatch):
    import signal
    import sys

    from llm_d_lens.infrastructure.process import spawn

    launched = asyncio.Event()
    child = None

    async def launch(*args, **kwargs):
        nonlocal child
        child = await spawn(
            [
                sys.executable,
                "-c",
                "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(120)",
            ],
            **kwargs,
        )
        assert await child.stdout.readline() == b"ready\n"
        launched.set()
        return child

    monkeypatch.setattr(service, "spawn", launch)
    task = asyncio.create_task(service._isolated_aisimulate(EstimateRequest.model_validate(payload()), "estimate"))
    await asyncio.wait_for(launched.wait(), 2)
    task.cancel()
    async with asyncio.timeout(4):
        with pytest.raises(asyncio.CancelledError):
            await task
    assert child.returncode == -signal.SIGKILL


@pytest.mark.asyncio
async def test_support_uses_same_admission_as_estimate(monkeypatch):
    estimator = service.EstimateService(max_active=1)
    estimator._active = 1
    result = await estimator.support(payload(tools=["blis", "aisimulate"]))
    assert [item.reason.code for item in result] == ["estimate_busy", "estimate_busy"]
