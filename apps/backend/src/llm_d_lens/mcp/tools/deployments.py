"""Deployment lifecycle writes: plan, create, stop. Reads and diagnosis live in observe.py."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..context import ToolContext
from ..deploy_create import (
    Prepared,
    duplicate_name_rejection,
    ensure_unique_active_name,
    find_active_deployment_by_name,
    freeze_plan,
    launch,
    launch_plan,
    prepare,
    run_namespace,
)
from ..deploy_kind import delete_deployment, get_deployment, list_deployments
from ..deployment_refs import require_owned, resolve
from ..errors import ToolError
from ..guide_fields import GuidePlanFields
from ..kinds import register_kind
from ..lens_api import LensApiError
from ..plan_review import DEPLOYMENT_REVIEW, plan_rejection, review_view
from ..planning import NOT_CHECKED, invalid_plan, location_caveat
from ..registry import tool

NAME_PATTERN = r"^[a-z0-9]([-a-z0-9]{0,38}[a-z0-9])?$"


class PlanDeploymentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cluster_id: str | None = Field(
        default=None, description="Cluster id from cluster_list. Required with configuration."
    )
    configuration: GuidePlanFields | None = Field(
        default=None,
        description="Guide fields, identical to experiment common and variants[].plan. "
        "Alternative to from_deployment_id.",
    )
    from_deployment_id: str | None = Field(
        default=None,
        description="Copy the exact Lens configuration of an existing deployment you can see. "
        "Alternative to configuration; the copy keeps its cluster and storage binding.",
    )
    deployment_name: str | None = Field(
        default=None, pattern=NAME_PATTERN, description="Name of the deployment; generated when omitted."
    )
    description: str | None = Field(default=None, max_length=500)
    model_cache_volume_id: str | None = Field(
        default=None,
        description="Ready model-cache volume that holds the model. Chosen automatically when exactly one "
        "ready volume has it; otherwise call model_cache_create first.",
    )


class CreateDeploymentArgs(PlanDeploymentArgs):
    expected_digest: str | None = Field(
        default=None, description="digest from deployment_plan; create fails with plan_stale if the plan changed."
    )
    plan_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$",
        description="review.plan_id from deployment_plan. Required for a prefill/decode (DisaggregatedSet) "
        "deployment, which Lens only creates from a reviewed plan.",
    )
    plan_digest: str | None = Field(
        default=None, description="review.plan_digest from deployment_plan, repeated to show it was reviewed."
    )
    acknowledge_unknown: bool = Field(
        default=False,
        description="Accept the scheduling constraints preflight could not check. Only after the user has seen "
        "them in review.preflight.unknown_constraints.",
    )


class DeploymentIdArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deployment_id: str = Field(description="Deployment id from deployment_create or resource_list.")


def _describe(prepared: Prepared) -> dict[str, Any]:
    status = "valid_with_warnings" if prepared.warnings else "valid"
    fits_now, fit_reason = prepared.fit_assessment
    resources: dict[str, Any] = {
        "gpus_total": prepared.gpus,
        "accelerators_free": prepared.free_gpus,
        "aggregate_capacity_fits": prepared.aggregate_capacity_fits,
        "fits_now": fits_now,
    }
    if fit_reason:
        resources["fit_reason"] = fit_reason
    if isinstance(prepared.placement, dict):
        resources["placement"] = {
            "fits": prepared.placement["fits"],
            "assignment": prepared.placement.get("assignment") or {},
            "reasons": prepared.placement.get("reasons") or [],
            "free_roots": prepared.placement.get("freeRoots") or {},
        }
    return {
        "status": status,
        "digest": prepared.digest,
        "name": prepared.name,
        "resolved_configuration": prepared.resolved,
        "source": prepared.source,
        "applied_custom_patches": prepared.applied_patches,
        "resources": resources,
        "validation": {"errors": [], "warnings": prepared.warnings},
        "not_checked": NOT_CHECKED,
    }


async def _prepare(ctx: ToolContext, args: PlanDeploymentArgs) -> Prepared:
    return await prepare(
        ctx,
        configuration=args.configuration,
        from_deployment_id=args.from_deployment_id,
        cluster_id=args.cluster_id,
        deployment_name=args.deployment_name,
        model_cache_volume_id=args.model_cache_volume_id,
    )


@tool(
    "deployment_plan",
    "[R] Check a deployment against the cluster and the llm-d guide without creating anything. Returns the "
    "resolved configuration, the accelerators it needs, warnings and a digest to pass to deployment_create. "
    "A prefill/decode (DisaggregatedSet) deployment is also frozen and preflighted by Lens and returns a review "
    "(plan_id, plan_digest, preflight, workloads) that deployment_create needs; that stores a plan in Lens but "
    "creates no run and no cluster resource. Validation problems come back as status 'invalid' with errors, not as "
    "tool errors. To see free accelerators first use cluster_get.\n"
    "Side effects: none for a single-server deployment, one stored Lens plan for a prefill/decode one; resources: "
    "none; duration: synchronous, up to a minute; reversible: n/a.",
    PlanDeploymentArgs,
    read_only=True,
    open_world=True,
)
async def plan_deployment(ctx: ToolContext, args: PlanDeploymentArgs) -> dict[str, Any]:
    try:
        prepared = await _prepare(ctx, args)
    except ToolError as error:
        return invalid_plan(error, "Fix the error and call deployment_plan again.")
    if args.deployment_name:
        existing = await find_active_deployment_by_name(ctx, prepared.cluster_id, prepared.name)
        if existing is not None:
            prepared.warnings.append(
                {
                    "code": "duplicate_deployment_name",
                    "message": (
                        f"An active deployment named '{prepared.name}' already exists on cluster "
                        f"{prepared.cluster_id} (deployment_id={existing['id']}, status={existing.get('status')}). "
                        "Stop or delete it, or choose a different deployment_name before creating."
                    ),
                }
            )
    result = _describe(prepared)
    next_step = "Call deployment_create with the same input and expected_digest=digest."
    if prepared.needs_review:
        try:
            review = review_view(await freeze_plan(ctx, prepared, args.description))
        except LensApiError as error:
            if error.status != 422:
                raise
            return invalid_plan(ToolError("plan_invalid", error.message()), "Fix the error and plan again.")
        result["review"] = review
        preflight = review["preflight"]
        if preflight["status"] == "fail":
            result["status"] = "invalid"
            result["validation"]["errors"] = preflight["errors"]
            result["resources"]["fits_now"] = False
            result["resources"]["fit_reason"] = (
                "; ".join(str(item) for item in preflight["errors"][:3])
                or "Deployment preflight failed on the current cluster."
            )
            next_step = (
                "Preflight failed on the cluster as it is now; inspect per-node layout with "
                f"cluster_get(cluster_id='{prepared.cluster_id}', include=['nodes', 'topology']) or "
                "placement_probe, adjust replicas/tensorParallelSize or customPatches, and call deployment_plan again."
            )
        else:
            if (preflight["status"] == "unknown" or preflight["unknown_constraints"]) and result["resources"][
                "fits_now"
            ] is not False:
                unknown = ", ".join(str(item) for item in preflight["unknown_constraints"][:5])
                result["resources"]["fits_now"] = None
                result["resources"]["fit_reason"] = (
                    f"Deployment preflight reported unmodeled scheduling constraints ({unknown}); "
                    "actual placement could not be verified."
                    if unknown
                    else "Deployment preflight status is unknown; actual placement could not be verified."
                )
            topology_note = (
                f" Because preflight reported unmodeled constraints, inspect cluster_get("
                f"cluster_id='{prepared.cluster_id}', include=['nodes', 'topology']) or placement_probe if needed "
                "and adjust replicas/tensorParallelSize or customPatches to match the node topology."
                if preflight["unknown_constraints"]
                else ""
            )
            next_step = (
                f"{DEPLOYMENT_REVIEW}{topology_note} Then call deployment_create(plan_id='{review['plan_id']}', "
                f"plan_digest='{review['plan_digest']}') to deploy '{prepared.name}' without repeating configuration."
            )
    return {**result, "next": location_caveat(next_step, [prepared.resolved])}


async def _create_from_plan(ctx: ToolContext, args: CreateDeploymentArgs) -> dict[str, Any]:
    assert args.plan_id is not None
    if not args.plan_digest:
        raise ToolError(
            "invalid_argument",
            "plan_digest is required when creating from plan_id.",
            field="plan_digest",
            hint="Pass review.plan_digest from deployment_plan.",
        )
    if args.model_cache_volume_id:
        raise ToolError(
            "invalid_argument",
            "A reviewed plan already binds its storage volume.",
            field="model_cache_volume_id",
        )
    if args.expected_digest:
        raise ToolError(
            "invalid_argument",
            "expected_digest applies only when re-submitting configuration; plan_digest verifies a reviewed plan.",
            field="expected_digest",
        )
    try:
        plan = await ctx.api.request("GET", f"/deployments/plans/{args.plan_id}")
    except LensApiError as error:
        if error.status == 404:
            raise ToolError(
                "not_found",
                f"Deployment plan '{args.plan_id}' was not found.",
                field="plan_id",
                hint="Call deployment_plan to prepare a new plan.",
            ) from error
        raise
    cluster_id = plan.get("clusterId")
    if not cluster_id:
        raise ToolError("plan_rejected", f"Deployment plan '{args.plan_id}' has no cluster binding.", field="plan_id")
    if args.cluster_id and args.cluster_id != cluster_id:
        raise ToolError(
            "invalid_argument",
            f"Reviewed plan '{args.plan_id}' targets cluster '{cluster_id}', not '{args.cluster_id}'.",
            field="cluster_id",
        )
    cases = plan.get("cases") if isinstance(plan.get("cases"), list) else []
    if len(cases) != 1:
        raise ToolError(
            "invalid_argument",
            f"Reviewed plan '{args.plan_id}' contains {len(cases)} deployment cases; "
            "deployment_create supports only single-deployment plans.",
            field="plan_id",
            hint="Use deployment_plan for a single deployment, or run multi-case plans through experiment_create.",
        )
    first_case = cases[0]
    plan_namespace = first_case.get("namespace") if isinstance(first_case, dict) else None
    plan_name = first_case.get("deploymentName") if isinstance(first_case, dict) else None
    if args.deployment_name and plan_name and args.deployment_name != plan_name:
        raise ToolError(
            "invalid_argument",
            f"Reviewed plan '{args.plan_id}' is bound to deployment_name '{plan_name}'.",
            field="deployment_name",
        )
    chosen_name = args.deployment_name or plan_name
    if chosen_name:
        await ensure_unique_active_name(ctx, cluster_id, chosen_name)
    session = await ctx.api.request("GET", "/cluster/session", params={"clusterId": cluster_id})
    try:
        run = await launch_plan(
            ctx,
            cluster_id=cluster_id,
            session_id=session["sessionId"],
            plan_id=args.plan_id,
            plan_digest=args.plan_digest,
            description=args.description,
            acknowledge_unknown=args.acknowledge_unknown,
        )
    except LensApiError as error:
        dup = duplicate_name_rejection(error)
        if dup is not None:
            raise dup from error
        raise plan_rejection(error) from error
    namespace = run_namespace(run) or plan_namespace
    return {
        "deployment_id": run["id"],
        **({"name": chosen_name} if chosen_name else {}),
        **({"namespace": namespace} if namespace else {}),
        "status": "pending",
        "warnings": [],
        "next": f"Call deployment_get(deployment_id='{run['id']}', wait_seconds=25) until status is ready.",
    }


@tool(
    "deployment_create",
    "[S] Start an llm-d deployment from guide fields (configuration), from a reviewed plan (plan_id + plan_digest "
    "from deployment_plan), or as a copy of an existing deployment (from_deployment_id). The call returns the "
    "deployment_id (the Lens run id) and namespace when bound at once while pods start. Then call "
    "deployment_get(wait_seconds=25). Use deployment_plan first to see what would be created; to change a running "
    "deployment use deployment_stop and create again.\n"
    "Side effects: creates a Kubernetes namespace, pods and a Lens run; resources: accelerators until stopped or "
    "deleted; duration: returns in seconds, ready after minutes; reversible: yes (resource_delete).",
    CreateDeploymentArgs,
    read_only=False,
    open_world=True,
)
async def create_deployment(ctx: ToolContext, args: CreateDeploymentArgs) -> dict[str, Any]:
    if args.plan_id and args.configuration is None and args.from_deployment_id is None:
        return await _create_from_plan(ctx, args)
    prepared = await _prepare(ctx, args)
    if args.expected_digest and args.expected_digest != prepared.digest:
        raise ToolError(
            "plan_stale",
            "The plan changed since deployment_plan (inputs, image or the rendered configuration differ).",
            field="expected_digest",
            hint="Call deployment_plan again, review it, and create with its digest.",
            current_digest=prepared.digest,
        )
    reviewed = {}
    if prepared.needs_review:
        if not (args.plan_id and args.plan_digest):
            raise ToolError(
                "plan_required",
                "A prefill/decode (DisaggregatedSet) deployment can only be created from a reviewed plan.",
                field="plan_id",
                hint="Call deployment_plan, show the user its review, then pass review.plan_id and review.plan_digest.",
            )
        if not args.deployment_name:
            raise ToolError(
                "invalid_argument",
                "The reviewed plan is bound to its deployment name; repeat the deployment_name from deployment_plan.",
                field="deployment_name",
            )
        reviewed = {
            "plan_id": args.plan_id,
            "plan_digest": args.plan_digest,
            "acknowledge_unknown": args.acknowledge_unknown,
        }
    elif args.plan_id or args.plan_digest:
        raise ToolError(
            "invalid_argument",
            "plan_id applies only to a prefill/decode (DisaggregatedSet) deployment.",
            field="plan_id",
        )
    await ensure_unique_active_name(ctx, prepared.cluster_id, prepared.name)
    try:
        run = await launch(ctx, prepared, args.description, **reviewed)
    except LensApiError as error:
        dup = duplicate_name_rejection(error)
        if dup is not None:
            raise dup from error
        if not reviewed:
            raise
        raise plan_rejection(error) from error
    namespace = run_namespace(run)
    return {
        "deployment_id": run["id"],
        "name": prepared.name,
        **({"namespace": namespace} if namespace else {}),
        "status": "pending",
        "warnings": prepared.warnings,
        "next": f"Call deployment_get(deployment_id='{run['id']}', wait_seconds=25) until status is ready.",
    }


def _conflict(error: LensApiError, hint: str) -> ToolError:
    if error.code() == "deployment_in_use":
        return ToolError("in_use", error.message(), field="deployment_id", hint="Release the consumer and retry.")
    return ToolError("conflict_state", error.message(), field="deployment_id", hint=hint)


@tool(
    "deployment_stop",
    "[D] Scale a deployment you created down to zero so its accelerators are free; the Lens record, namespace and "
    "spec are kept; deployment_create(from_deployment_id=...) makes a fresh copy later. Interrupts all traffic to it. "
    "To remove it entirely use resource_delete.\n"
    "Side effects: stops all model-server pods; resources: frees the deployment's accelerators; "
    "duration: synchronous, seconds; reversible: no in place (deployment_create from_deployment_id).",
    DeploymentIdArgs,
    read_only=False,
    destructive=True,
    idempotent=True,
)
async def stop_deployment(ctx: ToolContext, args: DeploymentIdArgs) -> dict[str, Any]:
    ref = await resolve(ctx, args.deployment_id)
    require_owned(ref, args.deployment_id, "stopped")
    if ref.execution.get("status") in ("stopped", "rolled_back"):
        return {"deployment_id": ref.public_id, "status": "stopped", "already_stopped": True}
    try:
        await ctx.api.request("POST", f"/deployments/runs/{ref.run_id}/cases/{ref.case_id}/stop", timeout=300)
    except LensApiError as error:
        if error.status == 409:
            raise _conflict(
                error,
                "Lens needs an active session for this cluster and a running execution; reconnect the cluster or "
                "wait for the deployment to start (deployment_get), then retry.",
            ) from error
        raise
    return {
        "deployment_id": ref.public_id,
        "status": "stopped",
        "next": (
            "The pods take a short while to terminate; cluster_get(include=['capacity']) shows when the "
            "accelerators are free. resource_delete removes the deployment for good; "
            "deployment_create(from_deployment_id=...) makes a new copy."
        ),
    }


register_kind("deployment", list=list_deployments, get=get_deployment, delete=delete_deployment)
