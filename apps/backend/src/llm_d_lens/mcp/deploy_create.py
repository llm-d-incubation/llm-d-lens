"""Planning and creating one deployment run: the same Lens calls the Web UI makes, with nothing stored in between."""

from __future__ import annotations

import hashlib
import uuid
from copy import deepcopy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import yaml

from llm_d_lens.deploy.placement_preflight import (
    PREFLIGHT_UNMODELED_DISCLAIMER,
    PREFLIGHT_UNMODELED_DRA,
    PREFLIGHT_UNMODELED_VOLUME,
)
from llm_d_lens.deploy.prepared_plans import requires_prepared_plan

from .cluster_info import accelerator_family, cluster_summary
from .context import ToolContext
from .deploy_kind import list_deployments
from .deployment_refs import resolve
from .errors import ToolError
from .evaluation_design import canonical
from .guide_fields import LONE_DEPLOYMENT, GuidePlanFields, normalize_fields
from .lens_api import LensApiError
from .planning import plan_configuration, slug

CREATED_VIA = "lens-mcp"
_TERMINAL_STATUSES = {"failed", "stopped", "deleted"}
_TERMINAL_RUN_CASE_STATUSES = {"failed", "cancelled", "stopped", "rolled_back", "cleaned", "cleaned_up", "deleted"}


async def find_active_deployment_by_name(ctx: ToolContext, cluster_id: str, name: str) -> dict[str, Any] | None:
    """Return an active deployment on ``cluster_id`` that already uses ``name`` (executions or queued runs)."""
    for entry in await list_deployments(ctx, cluster_id):
        if entry.get("name") == name and entry.get("status") not in _TERMINAL_STATUSES:
            return entry
    try:
        runs = await ctx.api.request("GET", "/deployments/runs", timeout=30)
    except LensApiError:
        return None
    items = runs.get("items") if isinstance(runs, dict) else runs
    if not isinstance(items, list):
        return None
    for run in items:
        if not isinstance(run, dict):
            continue
        run_prov = run.get("provenance") or {}
        if str(run_prov.get("cluster_server_id") or "") != cluster_id:
            continue
        run_status = str(run.get("status") or "").lower()
        if run_status in _TERMINAL_RUN_CASE_STATUSES:
            continue
        for case in run.get("cases") or []:
            if not isinstance(case, dict) or case.get("execution_id"):
                continue
            case_status = str(case.get("status") or run_status or "queued").lower()
            if case_status in _TERMINAL_RUN_CASE_STATUSES:
                continue
            case_prov = (case.get("create_request") or {}).get("provenance") or {}
            case_name = case_prov.get("deployment_name") or run_prov.get("deployment_name")
            if case_name == name:
                return {"id": run.get("id"), "name": name, "status": case_status}
    return None


def duplicate_name_rejection(error: LensApiError) -> ToolError | None:
    """Translate a backend 409 duplicate_deployment_name response into a structured MCP conflict_state error."""
    if error.status != 409 or error.code() != "duplicate_deployment_name":
        return None
    body = error.detail if isinstance(error.detail, dict) else {}
    existing_id = body.get("existing_deployment_id")
    existing_status = body.get("existing_status")
    extra: dict[str, Any] = {}
    if existing_id:
        extra["existing_deployment_id"] = existing_id
    if existing_status:
        extra["existing_status"] = existing_status
    hint = (
        f"Inspect it with deployment_get(deployment_id='{existing_id}'), "
        "stop or delete it first, or choose a different deployment_name."
        if existing_id
        else "Stop or delete the existing active deployment, or choose a different deployment_name."
    )
    return ToolError("conflict_state", error.message(), field="deployment_name", hint=hint, **extra)


async def ensure_unique_active_name(ctx: ToolContext, cluster_id: str, name: str) -> None:
    """Reject creating a second active deployment with the same name on the same cluster."""
    existing = await find_active_deployment_by_name(ctx, cluster_id, name)
    if existing is None:
        return
    existing_id = existing["id"]
    raise ToolError(
        "conflict_state",
        f"An active deployment named '{name}' already exists on cluster {cluster_id} "
        f"(deployment_id={existing_id}, status={existing.get('status')}).",
        field="deployment_name",
        existing_deployment_id=existing_id,
        existing_status=existing.get("status"),
        hint=(
            f"Inspect it with deployment_get(deployment_id='{existing_id}'), "
            "stop or delete it first, or choose a different deployment_name."
        ),
    )


@dataclass
class PlacementCheck:
    """Outcome of probing per-node PCIe/RDMA placement on the cluster."""

    status: str  # "verified" | "unsupported" | "unavailable" | "skipped"
    result: dict[str, Any] | None = None
    error: str | None = None
    http_status: int | None = None


_MODELED_RDMA_CEL_PATTERNS = (
    'device.attributes["dra.net"].rdma',
    "device.attributes['dra.net'].rdma",
)


def _is_modeled_rdma_cel(expression: str) -> bool:
    """True when a DRA CEL selector only checks the dra.net RDMA attribute modeled by /placement/probe."""
    normalized = " ".join(expression.strip().split())
    for prefix in _MODELED_RDMA_CEL_PATTERNS:
        if normalized in (prefix, f"{prefix} == true", f"true == {prefix}"):
            return True
    return False


def _is_rdma_or_nic_device_class(device_class: str) -> bool:
    lower = device_class.lower()
    return any(token in lower for token in ("rdma", "dranet", "dra.net", "nic"))


def _is_pcie_root_attribute(attribute: str) -> bool:
    lower = attribute.lower()
    return "pcieroot" in lower or "pciroot" in lower


@dataclass(frozen=True)
class ManifestPlacementProfile:
    """Placement-relevant DRA characteristics extracted from a rendered Kubernetes manifest."""

    uses_dra: bool = False
    requires_whole_root_probe: bool = False
    unmodeled_dra_constraints: tuple[str, ...] = ()


def analyze_manifest_placement(manifest: str) -> ManifestPlacementProfile:
    """Classify rendered YAML for whole-root/RDMA probe applicability and unmodeled DRA constraints."""
    if not manifest or not isinstance(manifest, str):
        return ManifestPlacementProfile()
    try:
        docs = list(yaml.safe_load_all(manifest))
    except yaml.YAMLError:
        return ManifestPlacementProfile()

    uses_dra = False
    has_rdma_nic = False
    has_pcie_root = False
    unmodeled: list[str] = []

    def _add_unmodeled(label: str) -> None:
        if label not in unmodeled:
            unmodeled.append(label)

    def _inspect_request_branch(branch: dict[str, Any]) -> None:
        nonlocal has_rdma_nic
        device_class = str(branch.get("deviceClassName") or "")
        if _is_rdma_or_nic_device_class(device_class):
            has_rdma_nic = True
        for selector in branch.get("selectors") or []:
            if not isinstance(selector, dict):
                continue
            cel = selector.get("cel")
            expr = str(cel.get("expression") or "").strip() if isinstance(cel, dict) else ""
            if not expr:
                continue
            if _is_modeled_rdma_cel(expr):
                has_rdma_nic = True
            else:
                _add_unmodeled(f"cel:{expr[:60]}")

    for doc in docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") != "ResourceClaimTemplate":
            pod_spec = ((doc.get("spec") or {}).get("template") or {}).get("spec")
            if isinstance(pod_spec, dict) and pod_spec.get("resourceClaims"):
                uses_dra = True
            continue
        uses_dra = True
        devices = ((doc.get("spec") or {}).get("spec") or {}).get("devices") or {}
        if not isinstance(devices, dict):
            continue
        for req in devices.get("requests") or []:
            if not isinstance(req, dict):
                continue
            if isinstance(req.get("exactly"), dict):
                _inspect_request_branch(req["exactly"])
            elif isinstance(req.get("firstAvailable"), list):
                _add_unmodeled("firstAvailable")
                for branch in req["firstAvailable"]:
                    if isinstance(branch, dict):
                        _inspect_request_branch(branch)
        for constraint in devices.get("constraints") or []:
            if not isinstance(constraint, dict):
                continue
            match_attr = constraint.get("matchAttribute")
            distinct_attr = constraint.get("distinctAttribute")
            if match_attr:
                attr = str(match_attr)
                if _is_pcie_root_attribute(attr):
                    has_pcie_root = True
                else:
                    _add_unmodeled(f"matchAttribute:{attr}")
            elif distinct_attr:
                _add_unmodeled(f"distinctAttribute:{distinct_attr}")
            else:
                _add_unmodeled("constraint")

    return ManifestPlacementProfile(
        uses_dra=uses_dra,
        requires_whole_root_probe=has_rdma_nic or has_pcie_root,
        unmodeled_dra_constraints=tuple(unmodeled),
    )


def manifest_dra_constraints(manifest: str) -> list[str]:
    """Extract DRA ResourceClaimTemplate constraints not modeled by the PCIe-root probe."""
    return list(analyze_manifest_placement(manifest).unmodeled_dra_constraints)


def max_role_tensor_parallel(resolved: dict[str, Any]) -> int | None:
    """Largest per-pod tensorParallelSize across all active roles in ``resolved``."""
    roles = placement_roles(resolved)
    if not roles:
        return None
    return max(int(role.get("tensorParallelSize") or 1) for role in roles)


def _profile_matches_accelerator(profile_id: str, accelerator: str) -> bool:
    lower_profile = profile_id.lower()
    lower_accel = accelerator.lower()
    return lower_profile == lower_accel or lower_accel in lower_profile or accelerator_family(profile_id) == lower_accel


def max_ready_schedulable_accelerators(summary: dict[str, Any] | None, accelerator: str | None = None) -> int | None:
    """Largest matching accelerator count on any ready, schedulable node, or None if node inventory is absent."""
    if not isinstance(summary, dict):
        return None
    nodes = summary.get("nodes") or []
    if not nodes:
        return None
    saw_matching_profile = False
    saw_any_profile = False
    max_matching = 0
    max_any = 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        by_profile = node.get("accelerators") or {}
        if not isinstance(by_profile, dict) or not by_profile:
            continue
        total_on_node = sum(int(count or 0) for count in by_profile.values())
        if total_on_node > 0:
            saw_any_profile = True
        matching_on_node = (
            sum(
                int(count or 0)
                for profile, count in by_profile.items()
                if _profile_matches_accelerator(str(profile), accelerator)
            )
            if accelerator
            else total_on_node
        )
        if matching_on_node > 0:
            saw_matching_profile = True
        if node.get("ready") is False or node.get("schedulable") is False:
            continue
        max_any = max(max_any, total_on_node)
        max_matching = max(max_matching, matching_on_node)
    if accelerator and saw_matching_profile:
        return max_matching
    if saw_any_profile:
        return max_any
    return None


def preflight_blocking_unknowns(preflight: dict[str, Any] | None, *, dra_verified_by_probe: bool = False) -> list[str]:
    """Return unmodeled preflight constraints that prevent verifying current placement."""
    if not isinstance(preflight, dict):
        return []
    ignored = {PREFLIGHT_UNMODELED_DISCLAIMER, PREFLIGHT_UNMODELED_VOLUME}
    if dra_verified_by_probe:
        ignored.add(PREFLIGHT_UNMODELED_DRA)
    return [
        str(item) for item in (preflight.get("unknown_constraints") or []) if str(item) and str(item) not in ignored
    ]


def evaluate_deployment_fit(
    *,
    gpus: int | None,
    free_gpus: int | None,
    max_role_tp: int | None = None,
    max_node_accelerators: int | None = None,
    manifest_profile: ManifestPlacementProfile | None = None,
    placement_check: PlacementCheck | None = None,
    preflight: dict[str, Any] | None = None,
) -> tuple[bool | None, str | None]:
    """Unified tri-state placement fit: False on definitive failure, True when verified, None with reason otherwise."""
    profile = manifest_profile or ManifestPlacementProfile()

    # 1. Definitive failures (never weakened by later unverified/unknown signals).
    if gpus is not None and free_gpus is not None and gpus > free_gpus:
        return False, f"Needs {gpus} accelerators, but only {free_gpus} are currently free cluster-wide."
    if max_role_tp is not None and max_role_tp > 0 and max_node_accelerators is not None:
        if max_node_accelerators <= 0:
            return False, "No ready, schedulable node with matching accelerators is available."
        if max_role_tp > max_node_accelerators:
            return (
                False,
                f"Requires tensorParallelSize={max_role_tp} on a single node, exceeding the largest ready, "
                f"schedulable node capacity ({max_node_accelerators} accelerators).",
            )
    placement = placement_check.result if placement_check else None
    if profile.requires_whole_root_probe and isinstance(placement, dict) and placement.get("fits") is False:
        reasons = "; ".join(str(reason) for reason in (placement.get("reasons") or [])[:5])
        return False, f"Node-level placement check failed{f': {reasons}' if reasons else '.'}"
    if isinstance(preflight, dict) and preflight.get("status") == "fail":
        errors = "; ".join(str(item) for item in (preflight.get("errors") or [])[:3])
        return False, errors or "Deployment preflight failed on the current cluster."

    # 2. Missing aggregate capacity.
    if gpus is None or free_gpus is None:
        return None, "Cluster free accelerator capacity is unavailable."

    # 3. Verify node-level placement according to what this manifest actually requires.
    unverified_reason: str | None = None
    dra_verified_by_probe = False

    if profile.requires_whole_root_probe:
        status = placement_check.status if placement_check else "skipped"
        if status == "unavailable":
            unverified_reason = (
                placement_check.error
                if placement_check and placement_check.error
                else "Node-level placement probe failed."
            ) + " Only cluster-wide free accelerators were checked."
        elif status == "unsupported":
            unverified_reason = (
                "Cluster does not publish per-node PCIe/RDMA placement topology; "
                "only cluster-wide free accelerators were checked."
            )
        elif profile.unmodeled_dra_constraints:
            joined = ", ".join(profile.unmodeled_dra_constraints[:5])
            unverified_reason = (
                "Node-level placement probe checks whole free PCIe roots per node and does not verify "
                f"DRA ResourceClaimTemplate constraints ({joined}); inspect per-node layout with "
                "cluster_get(..., include=['nodes', 'topology'])."
            )
        elif isinstance(placement, dict) and placement.get("fits") is True:
            dra_verified_by_probe = True
        else:
            unverified_reason = (
                "Node-level placement was not verified; only cluster-wide free accelerators were checked."
            )
    else:
        if profile.unmodeled_dra_constraints:
            joined = ", ".join(profile.unmodeled_dra_constraints[:5])
            unverified_reason = (
                f"Manifest declares DRA ResourceClaimTemplate constraints ({joined}) that were not verified; "
                "inspect per-node layout with cluster_get(..., include=['nodes', 'topology'])."
            )
        elif max_role_tp is not None and max_role_tp > 1:
            # Preflight directly models per-node extended resources (e.g. nvidia.com/gpu) when DRA is not used.
            preflight_verified_nodes = (
                isinstance(preflight, dict)
                and preflight.get("status") == "pass"
                and not profile.uses_dra
                and not preflight_blocking_unknowns(preflight, dra_verified_by_probe=False)
            )
            if not preflight_verified_nodes:
                unverified_reason = (
                    f"Cluster has enough free accelerators overall for tensorParallelSize={max_role_tp}, "
                    "but per-node free accelerator fragmentation was not verified; inspect per-node layout "
                    "with cluster_get(..., include=['nodes', 'topology'])."
                )

    # 4. Overlay reviewed DisaggregatedSet preflight unknowns (filtering non-blocking runtime notes).
    if isinstance(preflight, dict):
        blocking_unknowns = preflight_blocking_unknowns(preflight, dra_verified_by_probe=dra_verified_by_probe)
        if (preflight.get("status") == "unknown" or blocking_unknowns) and unverified_reason is None:
            if blocking_unknowns:
                joined = ", ".join(blocking_unknowns[:5])
                unverified_reason = (
                    f"Deployment preflight reported unmodeled scheduling constraints ({joined}); "
                    "actual placement could not be verified."
                )
            else:
                unverified_reason = "Deployment preflight status is unknown; actual placement could not be verified."

    if unverified_reason is not None:
        return None, unverified_reason
    return True, None


@dataclass
class Prepared:
    cluster_id: str
    session_id: str
    name: str
    configuration: dict[str, Any]  # the deployable configuration Lens will run
    resolved: dict[str, Any]
    gpus: int | None
    free_gpus: int | None
    warnings: list[dict[str, str]] = field(default_factory=list)
    source: dict[str, Any] | None = None
    applied_patches: list[dict[str, Any]] = field(default_factory=list)
    digest: str = ""
    placement: dict[str, Any] | None = None
    placement_check: PlacementCheck | None = None
    manifest_profile: ManifestPlacementProfile = field(default_factory=ManifestPlacementProfile)
    max_node_accelerators: int | None = None

    @property
    def aggregate_capacity_fits(self) -> bool | None:
        if self.gpus is None or self.free_gpus is None:
            return None
        return self.gpus <= self.free_gpus

    @property
    def dra_verified_by_probe(self) -> bool:
        placement = self.placement_check.result if self.placement_check else self.placement
        return (
            self.manifest_profile.requires_whole_root_probe
            and not self.manifest_profile.unmodeled_dra_constraints
            and isinstance(placement, dict)
            and placement.get("fits") is True
        )

    def evaluate_fit(self, preflight: dict[str, Any] | None = None) -> tuple[bool | None, str | None]:
        check = self.placement_check
        if check is None and isinstance(self.placement, dict):
            check = PlacementCheck("verified", result=self.placement)
        return evaluate_deployment_fit(
            gpus=self.gpus,
            free_gpus=self.free_gpus,
            max_role_tp=max_role_tensor_parallel(self.resolved),
            max_node_accelerators=self.max_node_accelerators,
            manifest_profile=self.manifest_profile,
            placement_check=check,
            preflight=preflight,
        )

    @property
    def fit_assessment(self) -> tuple[bool | None, str | None]:
        return self.evaluate_fit()

    @property
    def fits_now(self) -> bool | None:
        return self.fit_assessment[0]

    @property
    def fit_reason(self) -> str | None:
        return self.fit_assessment[1]

    @property
    def needs_review(self) -> bool:
        """Lens deploys a DisaggregatedSet only from a reviewed plan."""
        return requires_prepared_plan([SimpleNamespace(content=self.configuration.get("content") or {})])


def placement_roles(resolved: dict[str, Any]) -> list[dict[str, Any]]:
    if any(
        key in resolved
        for key in ("prefillReplicas", "decodeReplicas", "prefillTensorParallelSize", "decodeTensorParallelSize")
    ):
        roles: list[dict[str, Any]] = []
        p_replicas = int(resolved.get("prefillReplicas") or 0)
        p_tp = int(resolved.get("prefillTensorParallelSize") or 1)
        if p_replicas > 0 and p_tp > 0:
            roles.append({"name": "prefill", "replicas": p_replicas, "tensorParallelSize": p_tp})
        d_replicas = int(resolved.get("decodeReplicas") or 0)
        d_tp = int(resolved.get("decodeTensorParallelSize") or 1)
        if d_replicas > 0 and d_tp > 0:
            roles.append({"name": "decode", "replicas": d_replicas, "tensorParallelSize": d_tp})
        return roles
    replicas = int(resolved.get("replicas") or 1)
    tp = int(resolved.get("tensorParallelSize") or 1)
    if replicas > 0 and tp > 0:
        return [{"name": "decode", "replicas": replicas, "tensorParallelSize": tp}]
    return []


async def probe_node_placement(ctx: ToolContext, cluster_id: str, resolved: dict[str, Any]) -> PlacementCheck:
    """Advisory node-level placement check (PCIe roots / per-node capacity), preserving error status."""
    roles = placement_roles(resolved)
    if not roles:
        return PlacementCheck("skipped")
    try:
        outcome = await ctx.api.request(
            "POST",
            f"/cluster/clusters/{cluster_id}/placement/probe",
            body={"roles": roles, "roleNodesDisjoint": False, "excludeNodes": []},
            timeout=30,
        )
    except LensApiError as error:
        if error.status == 409 and error.code() == "topology_unsupported":
            return PlacementCheck("unsupported", error=error.message(), http_status=error.status)
        return PlacementCheck(
            "unavailable",
            error=f"Node-level placement probe failed (HTTP {error.status}): {error.message()}",
            http_status=error.status,
        )
    if isinstance(outcome, dict) and isinstance(outcome.get("fits"), bool):
        return PlacementCheck("verified", result=outcome)
    return PlacementCheck("unavailable", error="Node-level placement probe returned an unexpected response.")


def _executable(configuration: dict[str, Any], source: dict[str, Any] | None, chosen: str) -> str:
    """The rendered configuration and guide source; the deployment name is masked so generated names agree."""
    body = {key: value for key, value in configuration.items() if key != "checksum"}
    return canonical({"configuration": body, "source": source}).replace(chosen, "<name>")


def _digest(cluster_id: str, resolved: dict[str, Any], executable: str | None = None) -> str:
    """Over the request, what Lens resolved and the rendered configuration Lens would run.

    The deployment name is not part of it: a plan made with a generated name must match the create that passes
    that name back.
    """
    payload = {"cluster_id": cluster_id, "resolved": resolved, "executable": executable}
    return "sha256:" + hashlib.sha256(canonical(payload).encode()).hexdigest()[:32]


async def _from_configuration(
    ctx: ToolContext, configuration: GuidePlanFields, cluster_id: str, name: str | None, volume_id: str | None
) -> Prepared:
    fields = normalize_fields(configuration.model_dump(by_alias=True, exclude_none=True))
    summary = await cluster_summary(ctx, cluster_id)
    session = await ctx.api.request("GET", "/cluster/session", params={"clusterId": cluster_id})
    catalog = (
        await ctx.api.request("GET", "/guide-planning/catalog", params={"clusterId": cluster_id})
        if (fields.get("source") or {}).get("mode", "official") == "official"
        else {}
    )
    chosen = name or f"mcp-{slug(fields['model'].rsplit('/', 1)[-1], 30)}-{uuid.uuid4().hex[:4]}"
    planned = await plan_configuration(
        ctx,
        LONE_DEPLOYMENT,
        fields,
        cluster_id=cluster_id,
        cluster=session["cluster"],
        session_id=session["sessionId"],
        summary=summary,
        catalog=catalog,
        deployment_name=chosen,
        model_cache_volume_id=volume_id,
    )
    resolved = {
        **planned.fields,
        "accelerator": planned.accelerator,
        "modelServer": planned.model_server,
        "guideVariant": planned.guide_variant,
        "runtimeImage": planned.image,
    }
    free = summary.get("accelerators_free")
    max_node_accelerators = max_ready_schedulable_accelerators(summary, planned.accelerator)
    max_tp = max_role_tensor_parallel(resolved)
    warnings = [{"code": "guide_warning", "message": text} for text in planned.warnings]
    if free is not None and planned.gpus > free:
        warnings.append({"code": "insufficient_capacity", "message": "The plan exceeds currently free accelerators."})
    if max_tp is not None and max_node_accelerators is not None:
        if max_node_accelerators <= 0:
            warnings.append(
                {
                    "code": "placement_does_not_fit",
                    "message": "No ready, schedulable node with matching accelerators is available.",
                }
            )
        elif max_tp > max_node_accelerators:
            warnings.append(
                {
                    "code": "placement_does_not_fit",
                    "message": (
                        f"Role requires tensorParallelSize={max_tp} on a single node, exceeding the largest ready, "
                        f"schedulable node capacity ({max_node_accelerators} accelerators). "
                        f"Inspect nodes with cluster_get(cluster_id='{cluster_id}', include=['nodes']) and reduce "
                        "tensorParallelSize."
                    ),
                }
            )
    manifest_profile = analyze_manifest_placement(planned.manifest)
    placement_check = (
        await probe_node_placement(ctx, cluster_id, resolved)
        if manifest_profile.requires_whole_root_probe
        else PlacementCheck("skipped")
    )
    placement = placement_check.result
    if placement is not None and not placement["fits"]:
        reasons = "; ".join(str(reason) for reason in (placement.get("reasons") or [])[:5])
        warnings.append(
            {
                "code": "placement_does_not_fit",
                "message": (
                    "Node-level placement check reports this topology does not fit right now"
                    f"{f': {reasons}' if reasons else '.'} "
                    f"Inspect per-node PCIe/NIC layout with cluster_get(cluster_id='{cluster_id}', "
                    "include=['nodes', 'topology']) and adjust replicas/tensorParallelSize or supply customPatches "
                    "to match the cluster topology."
                ),
            }
        )
    elif placement_check.status == "unavailable" and (placement_check.http_status or 0) >= 500:
        warnings.append(
            {
                "code": "placement_probe_unavailable",
                "message": (
                    f"{placement_check.error} Actual node-level placement could not be verified; "
                    f"inspect per-node layout with cluster_get(cluster_id='{cluster_id}', "
                    "include=['nodes', 'topology'])."
                ),
            }
        )
    return Prepared(
        cluster_id,
        session["sessionId"],
        chosen,
        planned.configuration,
        resolved,
        planned.gpus,
        free,
        warnings,
        planned.source,
        planned.applied_patches,
        _digest(cluster_id, resolved, _executable(planned.configuration, planned.source, chosen)),
        placement,
        placement_check,
        manifest_profile,
        max_node_accelerators,
    )


async def _from_deployment(ctx: ToolContext, source_id: str, cluster_id: str | None, name: str | None) -> Prepared:
    """A copy of the Lens configuration of an existing deployment, kept exactly as Lens stored it."""
    execution = (await resolve(ctx, source_id)).execution
    configuration = execution.get("configuration")
    if not configuration:
        raise ToolError(
            "configuration_unavailable",
            "Lens did not return this deployment's source configuration.",
            field="from_deployment_id",
            hint="Plan it again from guide fields with configuration=...",
        )
    if cluster_id and cluster_id != execution.get("cluster_id"):
        raise ToolError(
            "invalid_argument",
            "A copy keeps the cluster and storage binding of the source deployment.",
            field="cluster_id",
            hint="Plan a new configuration for another cluster.",
        )
    cluster_id = execution["cluster_id"]
    session = await ctx.api.request("GET", "/cluster/session", params={"clusterId": cluster_id})
    resolved = {"from_deployment_id": source_id, "configuration": configuration}
    configuration = deepcopy(configuration)
    chosen = name or f"mcp-clone-{uuid.uuid4().hex[:8]}"
    configuration.setdefault("provenance", {})["deployment_name"] = chosen
    return Prepared(
        cluster_id,
        session["sessionId"],
        chosen,
        configuration,
        resolved,
        None,
        None,
        digest=_digest(cluster_id, resolved, _executable(configuration, None, chosen)),
    )


async def prepare(
    ctx: ToolContext,
    *,
    configuration: GuidePlanFields | None,
    from_deployment_id: str | None,
    cluster_id: str | None,
    deployment_name: str | None,
    model_cache_volume_id: str | None,
) -> Prepared:
    if (configuration is None) == (from_deployment_id is None):
        raise ToolError(
            "invalid_argument",
            "Provide exactly one of configuration or from_deployment_id.",
            field="configuration",
            hint="configuration takes the guide fields; from_deployment_id copies an existing deployment.",
        )
    if from_deployment_id:
        if model_cache_volume_id:
            raise ToolError(
                "invalid_argument", "A copy keeps the storage binding of its source.", field="model_cache_volume_id"
            )
        return await _from_deployment(ctx, from_deployment_id, cluster_id, deployment_name)
    if not cluster_id:
        raise ToolError(
            "invalid_argument",
            "cluster_id is required with configuration.",
            field="cluster_id",
            hint="See cluster_list.",
        )
    return await _from_configuration(ctx, configuration, cluster_id, deployment_name, model_cache_volume_id)  # type: ignore[arg-type]


def _run_body(prepared: Prepared, description: str | None, **plan: Any) -> dict[str, Any]:
    return {
        "configurations": [prepared.configuration],
        "provenance": {
            "cluster_session_id": prepared.session_id,
            "cluster_server_id": prepared.cluster_id,
            "created_via": CREATED_VIA,
            **({"description": description} if description is not None else {}),
        },
        **plan,
    }


async def freeze_plan(ctx: ToolContext, prepared: Prepared, description: str | None) -> dict[str, Any]:
    """Have Lens freeze and preflight the deployment; stores a plan but creates no run and no cluster resource."""
    return await ctx.api.request("POST", "/deployments/plans", body=_run_body(prepared, description), timeout=120)


async def launch(
    ctx: ToolContext,
    prepared: Prepared,
    description: str | None,
    *,
    plan_id: str | None = None,
    plan_digest: str | None = None,
    acknowledge_unknown: bool = False,
) -> dict[str, Any]:
    """Create the Lens deployment run; its id is the deployment id."""
    plan = (
        {"prepared_plan_id": plan_id, "expected_plan_digest": plan_digest, "acknowledge_unknown": acknowledge_unknown}
        if plan_id
        else {}
    )
    return await ctx.api.request(
        "POST", "/deployments/runs", body=_run_body(prepared, description, **plan), timeout=120
    )


async def launch_plan(
    ctx: ToolContext,
    *,
    cluster_id: str,
    session_id: str,
    plan_id: str,
    plan_digest: str,
    description: str | None = None,
    acknowledge_unknown: bool = False,
) -> dict[str, Any]:
    """Create a deployment run directly from a reviewed prepared plan without re-submitting configuration."""
    body = {
        "configurations": [],
        "prepared_plan_id": plan_id,
        "expected_plan_digest": plan_digest,
        "acknowledge_unknown": acknowledge_unknown,
        "provenance": {
            "cluster_session_id": session_id,
            "cluster_server_id": cluster_id,
            "created_via": CREATED_VIA,
            **({"description": description} if description is not None else {}),
        },
    }
    return await ctx.api.request("POST", "/deployments/runs", body=body, timeout=120)


def run_namespace(run: dict[str, Any]) -> str | None:
    """Best-effort target namespace from a freshly created run response, if already bound."""
    provenance = run.get("provenance") or {}
    if isinstance(provenance.get("target_namespace"), str) and provenance["target_namespace"].strip():
        return provenance["target_namespace"].strip()
    cases = run.get("cases") or []
    if not cases or not isinstance(cases[0], dict):
        return None
    first = cases[0]
    if isinstance(first.get("namespace"), str) and first["namespace"].strip():
        return first["namespace"].strip()
    case_req = first.get("create_request") or {}
    case_prov = case_req.get("provenance") or {}
    if isinstance(case_prov.get("target_namespace"), str) and case_prov["target_namespace"].strip():
        return case_prov["target_namespace"].strip()
    ns_policy = ((case_req.get("deployment_policy") or {}).get("value") or {}).get("namespace_policy") or {}
    if isinstance(ns_policy.get("exact"), str) and ns_policy["exact"].strip():
        return ns_policy["exact"].strip()
    return None
