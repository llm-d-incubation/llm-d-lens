"""Structured wide expert-parallelism (wide-ep) deployment adapter (NVIDIA GPU and Intel XPU).

Upstream ``guides/wide-ep`` defines a fixed topology per source revision and accelerator.
Intel XPU sources include separate prefill/decode groups and an aggregated multi-pod
``LeaderWorkerSet`` with accelerator and RDMA claims. AMD GPU is upstream-``validated`` too, but Lens has no
registered hardware profile for it yet (see ``llm_d_lens.hardware.profiles``), so only ``gpu`` and
``xpu`` are rendered here; ``discover()`` reports the variants actually available.

Direct adapter rendering preserves source topology. The planner can size a published
manifest before deployment, including its worker groups, device claims and routing ports.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import os
import re
import shutil
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from llm_d_lens.cluster.registry import validate_container_image_ref
from llm_d_lens.configuration.manifest_facts import is_model_server_container, workload_roles
from llm_d_lens.configuration.router_compatibility import compatible_router_values
from llm_d_lens.core.hashing import stable_hash
from llm_d_lens.deploy.data_plane import _deep_merge, router_data_plane_args, router_data_plane_effective_values
from llm_d_lens.deploy.guide_runtime import (
    apply_runtime_overrides,
    configure_model_server,
    remove_runtime_argument,
    runtime_argument,
    scalar,
)
from llm_d_lens.deploy.providers import deployment_bundle
from llm_d_lens.deploy.providers.deployment_bundle import (
    install_deployment_bundle,
    subprocess_bundle_runner,
)
from llm_d_lens.deploy.providers.gpu_selection import gpu_device_selectors
from llm_d_lens.deploy.providers.guide_adapter import (
    GuideDefinition,
    GuideDeploymentArtifact,
    ValidationResult,
)
from llm_d_lens.deploy.providers.hardware_profile import (
    active_profile,
    apply_runtime_class,
    default_guide_variant,
    guide_overlays,
    requires_dra_claim,
)
from llm_d_lens.deploy.providers.model_cache_environment import model_cache_environment
from llm_d_lens.deploy.providers.storage_mount import resolve_mount
from llm_d_lens.infrastructure.storage.paths import prism_temp_root
from llm_d_lens.versions import router_chart_version

_RELEASE_NAME = "wide-ep"
# Upstream-validated accelerators (see guide.yaml support table). Each one resolves through the
# same generic guide_overlays()/active_profile() path as every other guide; one without a
# registered Lens hardware profile (see llm_d_lens.hardware.profiles) simply has no overlay
# variants to discover, the same failure mode as any other guide missing an accelerator overlay.
_VALIDATED_ACCELERATORS = ("gpu", "amd", "xpu")


def _release(image: str | None) -> tuple[int, ...] | None:
    match = re.search(r":v?(\d+)\.(\d+)\.(\d+)(?![\w.])", image or "")
    return tuple(int(part) for part in match.groups()) if match else None


_RANK_PORT = re.compile(r"(?:^|-)rank(\d+)$")
_WIDE_EP_FIELDS = ("DataParallelSize", "WideEpTensorParallelSize", "WideEpRanksPerPod", "WideEpReplicas")


def _trim_rank_ports(target: dict, pointer: str, per_pod: int, replace: Callable, reason: str) -> None:
    ports = target.get("ports")
    if not isinstance(ports, list):
        return
    kept = [
        port
        for port in ports
        if not ((match := _RANK_PORT.search(str(port.get("name") or ""))) and int(match[1]) >= per_pod)
    ]
    replace(target, "ports", kept, pointer + "/ports", reason)


def plan_wide_ep_topology(
    workloads,
    documents,
    requested,
    profile,
    model,
    accelerator_model,
    accelerator_memory,
    nodes,
    available,
    replace,
    errors,
    warnings,
):
    """Plan the whole group before counting claims, validating capacity or configuring the router."""
    from llm_d_lens.deploy.guide_planning import estimate_model, quantity_number
    from llm_d_lens.hardware.resolver import resolve_by_device_class, resolve_by_resource

    objective = requested.get("wideEpObjective")
    if objective not in (None, "min-accelerators", "kv-headroom"):
        errors.append("wideEpObjective must be min-accelerators or kv-headroom.")
        return None
    overrides = {
        role: {
            suffix: requested[role + suffix] for suffix in _WIDE_EP_FIELDS if requested.get(role + suffix) is not None
        }
        for role in ("prefill", "decode")
    }
    resize = bool(objective or any(overrides.values()))
    templates = {
        (document.get("metadata") or {}).get("name"): (index, document)
        for index, document in enumerate(documents)
        if document.get("kind") == "ResourceClaimTemplate"
    }
    roles = []
    for workload in workloads:
        template = workload["spec"].get("leaderWorkerTemplate")
        found = next(
            (
                (index, container)
                for index, container in enumerate(workload["pod"].get("containers", []))
                if is_model_server_container(container)
            ),
            None,
        )
        if not isinstance(template, dict) or found is None:
            continue
        environment = {entry.get("name"): str(entry.get("value", "")) for entry in found[1].get("env") or []}
        if not environment.get("DP_SIZE_LOCAL", "").isdecimal():
            continue
        if not int(environment["DP_SIZE_LOCAL"]) or environment.get("TP_SIZE") == "0":
            errors.append("Wide-EP DP_SIZE_LOCAL and TP_SIZE must be positive.")
            return None
        claim_requests = []
        for reference in workload["pod"].get("resourceClaims") or []:
            index, document = templates.get(reference.get("resourceClaimTemplateName"), (None, None))
            if document is None:
                continue
            requests = (((document.get("spec") or {}).get("spec") or {}).get("devices") or {}).get("requests") or []
            claim_requests += [
                (document, request["exactly"], f"/documents/{index}/spec/spec/devices/requests/{position}/exactly")
                for position, request in enumerate(requests)
                if request.get("exactly") and resolve_by_device_class(request["exactly"].get("deviceClassName", ""))
            ]
        roles.append(
            {
                "workload": workload,
                "index": found[0],
                "container": found[1],
                "environment": environment,
                "claims": claim_requests,
                "local": int(environment["DP_SIZE_LOCAL"]),
                "tp": int(environment["TP_SIZE"]) if environment.get("TP_SIZE", "").isdecimal() else 1,
                "size": int(template.get("size") or 1),
                "replicas": int(workload["spec"].get("replicas") or 1),
            }
        )
    names = [item["workload"]["role"] for item in roles]
    if not roles or len(names) != len(set(names)) or len(roles) != len(workloads):
        if resize:
            errors.append("Wide-EP sizing requires one leader-worker group with DP_SIZE_LOCAL per model role.")
        return None
    for role, fields in overrides.items():
        if fields and role not in names:
            errors.append(f"The selected Wide-EP source has no {role} role.")
            return None
        for key, value in fields.items():
            minimum = 2 if key == "DataParallelSize" else 1
            if type(value) is not int or value < minimum:
                errors.append(f"{role}{key} must be an integer of at least {minimum}.")
                return None

    bins = {node["name"]: node["count"] for node in nodes if node["count"] is not None}
    fp8 = all(runtime_argument(item["container"], "quantization") == "fp8" for item in roles)
    weight = estimate_model(model, fp8=fp8)["estimatedWeightMemoryGiB"]
    can_estimate = bool(weight and accelerator_memory)
    if resize and not can_estimate:
        warnings.append("Wide-EP cannot estimate memory. Unspecified rank counts use the Guide values.")
    if objective and not can_estimate and not all(overrides.get(name, {}).get("DataParallelSize") for name in names):
        errors.append(
            "Automatic Wide-EP sizing needs model size and accelerator memory. Specify DP ranks for each role."
        )
        return None

    choices = []
    for item in roles:
        workload = item["workload"]
        role = workload["role"]
        fields = overrides.get(role, {})
        local, source_tp = item["local"], item["tp"]
        source_ranks = item["size"] * local
        auto = bool(objective and can_estimate)
        ranks = fields.get("DataParallelSize", None if auto else source_ranks)
        replicas = fields.get("WideEpReplicas", item["replicas"])
        flexible_tp = local == 1 and "TP_SIZE" in item["environment"]
        tps = (1, 2, 4, 8, 16) if flexible_tp else (source_tp,)
        per_pod_choices = range(1, local + 1) if auto or "DataParallelSize" in fields else [local]
        if "WideEpRanksPerPod" in fields:
            per_pod_choices = [fields["WideEpRanksPerPod"]]
        candidates = []
        for tp in tps:
            if tp != fields.get("WideEpTensorParallelSize", tp if auto else source_tp):
                continue
            for per_pod in per_pod_choices:
                cards = per_pod * tp
                if per_pod > local or cards % max(1, len(item["claims"])):
                    continue
                if ranks is not None:
                    if ranks % per_pod:
                        continue
                    sizes = [ranks // per_pod]
                else:
                    # The estimate includes runtime overhead. Reserve additional space for KV cache.
                    minimum = max(2, math.ceil(weight / (accelerator_memory * 0.8 * tp)))
                    first = math.ceil(minimum / per_pod)
                    cap = max(first, source_ranks * source_tp // cards) if objective == "kv-headroom" else first
                    sizes = range(first, min(cap, 32) + 1)
                for pods in sizes:
                    copies = replicas * workload["slices"]
                    if not 1 <= pods * copies <= 4096:
                        continue
                    candidates.append(
                        {
                            "tensorParallelSize": tp,
                            "ranksPerPod": per_pod,
                            "replicas": replicas,
                            "ranks": pods * per_pod,
                            "pods": pods,
                            "accelerators": cards * pods * copies,
                        }
                    )
        if not candidates:
            errors.append(
                f"No valid Wide-EP {role} layout. DP ranks must be divisible by ranks per pod (at most {local}), "
                f"and TP must fit the node and claim groups. Supported TP values: {', '.join(map(str, tps))}."
            )
            return None
        choices.append(candidates)

    def cost(combo):
        cards = sum(plan["accelerators"] for plan in combo)
        return (-cards if objective == "kv-headroom" else cards, sum(plan["pods"] for plan in combo))

    selected, placement = None, None
    for combo in sorted(itertools.product(*choices), key=cost):
        if resize and available and sum(plan["accelerators"] for plan in combo) > available:
            continue
        placement = {}
        if bins:
            placement = pack_pods(
                [
                    (role, plan["tensorParallelSize"] * plan["ranksPerPod"])
                    for role, plan, item in zip(names, combo, roles, strict=True)
                    for _ in range(plan["pods"] * plan["replicas"] * item["workload"]["slices"])
                ],
                bins,
            )
            if placement is None:
                continue
        selected = combo
        break
    if selected is None:
        counts = ", ".join(f"{name}={count}" for name, count in bins.items())
        errors.append(f"Wide-EP cannot place all requested pods. Accelerator budget per node: {counts or available}.")
        # Keep the requested manifest visible for diagnosis even if it cannot run yet.
        selected, placement = (
            min(itertools.product(*choices), key=lambda combo: (sum(p["accelerators"] for p in combo), cost(combo)[1])),
            None,
        )

    plans = dict(zip(names, selected, strict=True))
    claim_sizes = {}
    for item in roles:
        role = item["workload"]["role"]
        plan = plans[role]
        hosts = (placement or {}).get(role) or []
        plan.update(placement=hosts or None, crossNode=len(set(hosts)) > 1 if hosts else None)
        for _, _, location in item["claims"]:
            count = plan["tensorParallelSize"] * plan["ranksPerPod"] // len(item["claims"])
            if claim_sizes.setdefault(location, count) != count:
                errors.append("Wide-EP roles sharing an accelerator claim template must request the same device count.")
                return None

    patterns = profile.planning.wide_ep_kernel_models if profile else ()
    unsupported = bool(patterns and accelerator_model) and not all(
        any(re.search(pattern, name, re.IGNORECASE) for pattern in patterns) for name in accelerator_model.split(", ")
    )
    changed_backend = False
    for item in roles:
        plan = plans[item["workload"]["role"]]
        if not resize and not unsupported:
            continue
        workload, container = item["workload"], item["container"]
        pointer = f"{workload['pod_pointer']}/containers/{item['index']}"
        reason = (
            f"size Wide-EP {workload['role']} to {plan['ranks']} rank(s) for {model} on "
            f"{accelerator_model or 'the selected accelerators'}"
        )
        replace(
            workload["spec"]["leaderWorkerTemplate"],
            "size",
            plan["pods"],
            workload["spec_pointer"] + "/leaderWorkerTemplate/size",
            reason,
        )
        if plan["replicas"] != item["replicas"]:
            replace(workload["spec"], "replicas", plan["replicas"], workload["replicas_pointer"], reason)
        devices = plan["ranksPerPod"] * plan["tensorParallelSize"]
        sizes = {"DP_SIZE_LOCAL": plan["ranksPerPod"], "TP_SIZE": plan["tensorParallelSize"], "CCL_LOCAL_SIZE": devices}
        edited = deepcopy(container)
        edited["env"] = [
            {**entry, "value": str(sizes[entry["name"]])} if entry.get("name") in sizes else entry
            for entry in edited.get("env") or []
        ]
        for _, request, location in item["claims"]:
            count = devices // len(item["claims"])
            if request.get("count") != count:
                replace(request, "count", count, location + "/count", reason)
        ratio = devices / (item["local"] * item["tp"])
        resources = deepcopy(container.get("resources") or {})
        for group in ("limits", "requests"):
            values = resources.get(group) or {}
            for key, value in list(values.items()):
                if profile and resolve_by_resource(key) == profile:
                    values[key] = str(plan["ranksPerPod"] * plan["tensorParallelSize"])
                elif ratio != 1 and key == "cpu":
                    values[key] = max(1, math.ceil(quantity_number(value) * ratio))
                elif (
                    ratio != 1
                    and key in {"memory", "ephemeral-storage"}
                    and re.fullmatch(r"\d+(?:\.\d+)?[KMGT]i", str(value))
                ):
                    values[key] = f"{max(1, math.ceil(quantity_number(value) * ratio))}Gi"
        if resources:
            replace(container, "resources", resources, pointer + "/resources", reason)
        _trim_rank_ports(container, pointer, plan["ranksPerPod"], replace, reason)
        for index, init in enumerate(workload["pod"].get("initContainers", [])):
            if init.get("name") != "routing-proxy":
                continue
            location = f"{workload['pod_pointer']}/initContainers/{index}"
            _trim_rank_ports(init, location, plan["ranksPerPod"], replace, reason)
            if isinstance(init.get("args"), list):
                replace(
                    init,
                    "args",
                    [
                        f"--data-parallel-size={plan['ranksPerPod']}"
                        if str(arg).startswith("--data-parallel-size=")
                        else arg
                        for arg in init["args"]
                    ],
                    location + "/args",
                    reason,
                )
        if unsupported and str(runtime_argument(edited, "all2all-backend") or "").startswith("deepep"):
            apply_runtime_overrides(
                edited, [{"kind": "argument", "name": "all2all-backend", "value": "allgather_reducescatter"}]
            )
            changed_backend = True
        if unsupported and runtime_argument(edited, "moe-backend") == "deep_gemm":
            remove_runtime_argument(edited, "moe-backend")
            edited["env"] = [entry for entry in edited["env"] if entry.get("name") != "VLLM_USE_DEEP_GEMM"]
            changed_backend = True
        if "deepseek" not in model.lower() and str(runtime_argument(edited, "tool-call-parser")).startswith("deepseek"):
            for name in ("enable-auto-tool-choice", "tool-call-parser", "chat-template"):
                remove_runtime_argument(edited, name)
        for key in ("command", "args", "env"):
            if key in edited:
                replace(container, key, edited[key], f"{pointer}/{key}", reason)
    if changed_backend:
        warnings.append(f"Using compatible MoE kernels on {accelerator_model} without DeepEP or DeepGEMM.")
    local_size = min(plan["ranksPerPod"] for plan in selected)
    return {"roles": plans, "objective": objective, "routerTargetPorts": list(range(8000, 8000 + local_size))}


def wide_ep_pod_demands(documents: list[dict]) -> list[tuple[str, int]]:
    """Read per-pod accelerator counts from rendered Wide-EP worker groups."""
    from llm_d_lens.configuration.disaggregated_set import workload_pods
    from llm_d_lens.deploy.guide_planning import accelerator_total
    from llm_d_lens.deploy.source_composition import pod_claim_templates
    from llm_d_lens.hardware.resolver import resolve_by_device_class

    groups = {
        workload["document_index"]: workload["document"]
        for workload in workload_roles(documents)
        if workload["kind"] in {"LeaderWorkerSet", "DisaggregatedSet"}
        and any(
            entry.get("name") == "DP_SIZE_LOCAL"
            for container in workload["pod"].get("containers", [])
            if is_model_server_container(container)
            for entry in container.get("env") or []
        )
    }
    demands = []
    for member in workload_pods(list(groups.values())):
        cards = int(accelerator_total(member["requests"]))
        for template in pod_claim_templates(documents, member["pod"], member["namespace"]):
            for request in template["spec"]["spec"]["devices"]["requests"]:
                device = request["exactly"]
                if resolve_by_device_class(device.get("deviceClassName", "")):
                    cards += int(device.get("count", 1))
        if cards:
            demands.append((member["workload"], cards))
    return demands


def pack_pods(pods: list[tuple[str, int]], free: Mapping[str, int]) -> dict[str, list[str]] | None:
    """Fit larger pods first, using the smallest available node that can hold each pod."""
    remaining = dict(free)
    placement: dict[str, list[str]] = {}
    for key, size in sorted(pods, key=lambda pod: -pod[1]):
        node = min(
            (name for name, count in remaining.items() if count >= size),
            key=lambda name: (remaining[name], name),
            default=None,
        )
        if node is None:
            return None
        remaining[node] -= size
        placement.setdefault(key, []).append(node)
    return placement


class WideEpAdapter:
    published_manifest_lifecycle = True

    def __init__(
        self,
        command_runner,
        guide_root: Path,
        namespace_prefix: str,
        timeout: int,
        helm_path: Path,
        kubeconfig: str | None,
        accelerator: str | None = None,
    ) -> None:
        self._runner = command_runner
        self._accelerator = accelerator
        self._sources = guide_overlays(guide_root, "wide-ep", accelerator=accelerator)
        self._root = prism_temp_root("prism-wide-ep-overlays")
        self._namespace_prefix = namespace_prefix
        self._timeout = timeout
        self._helm_path = helm_path
        self._environment = {**os.environ, "KUBECONFIG": kubeconfig} if kubeconfig else None
        self._guide_root = guide_root
        self._bundle_command_runner = subprocess_bundle_runner(
            helm_path,
            Path(getattr(command_runner, "_kubectl_path", "kubectl")),
            self._environment,
        )
        profile = active_profile(accelerator)
        variant = profile.upstream_variant if profile else None
        accelerators = [variant] if variant in _VALIDATED_ACCELERATORS else []
        self._definition = GuideDefinition(
            "wide-ep",
            "local-wide-ep",
            stable_hash({"sources": {name: str(path) for name, path in self._sources.items()}}),
            "supported-core",
            {
                "variants": sorted(self._sources),
                "default_variant": (
                    default_guide_variant(self._sources, guide="wide-ep", accelerator=self._accelerator)
                    if any(name in self._sources for name in (".", "base"))
                    else ""
                ),
                "accelerators": accelerators,
                "structured_custom_parameters": True,
            },
        )

    def discover(self):
        return self._definition

    def register_restored_namespace(self, namespace: str) -> None:
        register = getattr(self._runner, "register_restored_namespace", None)
        if callable(register):
            register(namespace)

    def validate_inputs(self, definition, cluster_snapshot, overrides):
        try:
            parameters = self._parameters(overrides)
        except ValueError as error:
            return ValidationResult(False, [str(error)])
        source = self._sources.get(parameters["variant"])
        if source is None:
            return ValidationResult(
                False, [f"unsupported wide-ep variant for this accelerator: {parameters['variant']}"]
            )
        if not source.is_dir():
            return ValidationResult(False, ["wide-ep variant source is unavailable for this accelerator"])
        return ValidationResult(True)

    def _parameters(self, overrides) -> dict[str, Any]:
        model, runtime = overrides.get("model") or {}, overrides.get("runtime") or {}
        if not model.get("name"):
            raise ValueError("wide-ep requires model.name and a tagged runtime.image")
        image = validate_container_image_ref(runtime.get("image"), field="runtime.image", allow_empty=False) or ""
        variant = str(
            overrides.get("guideVariant")
            or default_guide_variant(self._sources, guide="wide-ep", accelerator=self._accelerator)
        )
        mount_path = runtime.get("mountPath") or ""
        if not isinstance(mount_path, str) or (mount_path and not mount_path.startswith("/")):
            raise ValueError("runtime.mountPath must be an absolute host path")
        return {
            "variant": variant,
            "model": model["name"],
            "image": image,
            "mount_path": mount_path,
            "environment": runtime.get("environment") if isinstance(runtime.get("environment"), dict) else {},
            "custom_parameters": overrides.get("customParameters") or [],
        }

    async def render(self, definition, overrides):
        parameters = self._parameters(overrides)
        parameters["resolved_mount"] = await resolve_mount(
            overrides.get("runtime") or {},
            cluster_id=overrides.get("_cluster_id"),
            namespace=overrides.get("_deployment_namespace"),
        )
        digest = stable_hash(parameters)
        directory = self._root / digest
        if directory.exists():
            shutil.rmtree(directory)
        directory.mkdir(parents=True)
        process = await asyncio.create_subprocess_exec(
            "kubectl",
            "kustomize",
            str(self._sources[parameters["variant"]]),
            env=self._environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode:
            raise ValueError(f"Kustomize render failed: {stderr.decode(errors='replace').strip()}")
        documents = [item for item in yaml.safe_load_all(stdout) if isinstance(item, dict)]
        workloads = workload_roles(documents)
        workload_names = list(dict.fromkeys(str(item["name"]) for item in workloads if item["name"]))
        resolved_mount = parameters["resolved_mount"]
        model_source = resolved_mount["model_source"] if resolved_mount else "shared-path"
        cache_mounted = bool(resolved_mount or parameters["mount_path"])
        for workload in workloads:
            role = workload["role"]
            container = next(
                (item for item in workload["pod"].get("containers", []) if is_model_server_container(item)),
                None,
            )
            if container is None:
                continue
            served_from = "/model-cache" if cache_mounted and model_source == "shared-path" else parameters["model"]
            configure_model_server(container, served_from, 0, parameters["model"], False)
            apply_runtime_overrides(
                container,
                [
                    {"kind": "argument", "name": custom["name"], "value": scalar(custom["value"])}
                    for custom in parameters["custom_parameters"]
                    if custom["target"] in {role, "both"} and custom["kind"] == "argument"
                ],
            )
            environment = list(container.get("env") or [])
            for name, value in sorted(parameters["environment"].items()):
                if value:
                    environment = self._set_environment(environment, name, value)
            for custom in parameters["custom_parameters"]:
                if custom["target"] in {role, "both"} and custom["kind"] != "argument":
                    environment = self._set_environment(environment, custom["name"], custom["value"])
            for name, value in model_cache_environment(model_source, cache_mounted=cache_mounted).items():
                environment = self._set_environment(environment, name, value)
            container["env"] = environment
            container["image"] = parameters["image"]
            if resolved_mount or parameters["mount_path"]:
                volume_source = (
                    resolved_mount["volume_source"]
                    if resolved_mount
                    else {"hostPath": {"path": parameters["mount_path"], "type": "DirectoryOrCreate"}}
                )
                workload["pod"].setdefault("volumes", []).append({"name": "model-cache", **volume_source})
                container.setdefault("volumeMounts", []).append(
                    {
                        "name": "model-cache",
                        "mountPath": "/model-cache",
                        "readOnly": resolved_mount["read_only"] if resolved_mount else True,
                    }
                )
            apply_runtime_class(workload["pod"], accelerator=self._accelerator)
        # DRA requests (Intel XPU) keep their rendered device counts, matching the guide's
        # validated TP/EP topology; only the vendor device selector is added here.
        if requires_dra_claim(accelerator=self._accelerator):
            selectors = gpu_device_selectors(accelerator=self._accelerator)
            if selectors:
                for claim in (item for item in documents if item.get("kind") == "ResourceClaimTemplate"):
                    for request in claim["spec"]["spec"]["devices"]["requests"]:
                        request.setdefault("exactly", {}).setdefault("selectors", []).extend(selectors)
        manifest = directory / "manifest.yaml"
        manifest.write_text(yaml.safe_dump_all(documents, sort_keys=False), encoding="utf-8")
        return GuideDeploymentArtifact(
            guide_id=self._definition.guide_id,
            artifact_hash=digest,
            manifest_ref=str(manifest),
            source_ref=self._definition.source_ref,
            guide_content_hash=self._definition.content_hash,
            manifest_checksum=stable_hash({"parameters": parameters}),
            deployment_contract={
                "data_plane_kind": "llm-d-router",
                "readinessDeployments": workload_names,
            },
        )

    async def deploy(self, artifact, context):
        from llm_d_lens.deploy.providers.kubernetes import ensure_namespace_accessible

        namespace = context["namespace"]
        await ensure_namespace_accessible(self._runner, namespace)
        model_secret = (context.get("deployment_policy") or {}).get("model_secret") or {}
        if "endpoint" not in artifact.deployment_contract and model_secret.get("mode") == "existing-secret":
            await self._runner.copy_model_secret(namespace, model_secret["sourceNamespace"], model_secret["sourceName"])
        provenance = context.get("provenance")
        cluster_id = provenance.get("cluster_server_id") if isinstance(provenance, Mapping) else None
        environment, kubectl_path = deployment_bundle.adapter_kubectl_context(self)
        strip_rbac = await deployment_bundle.resolve_helm_rbac_mode(
            namespace,
            cluster_id=cluster_id,
            environment=environment,
            kubectl_path=kubectl_path,
        )
        bundle = artifact.deployment_contract.get("deploymentBundle")
        reproducibility = {}
        if bundle is not None:
            reproducibility = await install_deployment_bundle(
                bundle,
                guide=artifact.guide_id,
                source_commit=str(artifact.source_ref or ""),
                namespace=namespace,
                command_runner=self._bundle_command_runner,
                output_root=Path(artifact.manifest_ref or "").parent / "deployment-bundle",
                effective_values_content=router_data_plane_effective_values(
                    bundle["helm"]["values"][-1]["content"], context
                ),
                effective_values_name="router-effective-wide-ep.yaml",
                strip_metrics_auth_rbac=strip_rbac,
            )
        else:
            base_values = self._guide_root / "guides/recipes/router/base.values.yaml"
            guide_values = self._guide_root / "guides/wide-ep/router/wide-ep.values.yaml"
            accelerator_values = self._guide_root / "guides/wide-ep/router" / f"{self._accelerator}.values.yaml"
            merged = yaml.safe_load(base_values.read_text(encoding="utf-8"))
            merged = _deep_merge(merged, yaml.safe_load(guide_values.read_text(encoding="utf-8")))
            if accelerator_values.is_file():
                accelerator_content = yaml.safe_load(accelerator_values.read_text(encoding="utf-8"))
                if accelerator_content:
                    merged = _deep_merge(merged, accelerator_content)
            compatible = compatible_router_values(merged, router_chart_version())
            values_path = Path(artifact.manifest_ref).parent / "router-wide-ep.yaml"
            values_path.write_text(
                yaml.safe_dump(compatible if compatible != merged else merged, sort_keys=False), encoding="utf-8"
            )
            helm_command = [
                str(self._helm_path),
                "upgrade",
                "--install",
                _RELEASE_NAME,
                "oci://ghcr.io/llm-d/charts/llm-d-router-standalone",
                "--namespace",
                namespace,
                "--version",
                router_chart_version(),
                "--values",
                str(base_values),
                "--values",
                str(values_path),
                *router_data_plane_args(context),
            ]
            if strip_rbac:
                with deployment_bundle.helm_metrics_auth_post_renderer(
                    namespace, helm_bin=self._helm_path
                ) as post_renderer:
                    helm = await asyncio.create_subprocess_exec(
                        *helm_command,
                        *post_renderer.helm_args(),
                        env=post_renderer.subprocess_env(environment),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    helm_stdout, helm_stderr = await helm.communicate()
            else:
                helm = await asyncio.create_subprocess_exec(
                    *helm_command,
                    env=environment,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                helm_stdout, helm_stderr = await helm.communicate()
            if helm.returncode:
                raise RuntimeError((helm_stderr or helm_stdout).decode(errors="replace").strip())
        status, stdout, stderr = await self._runner(
            ["kubectl", "apply", "--namespace", namespace, "--filename", artifact.manifest_ref]
        )
        if status != 0:
            raise RuntimeError((stderr or stdout).strip())
        return {
            "namespace": namespace,
            "artifact_hash": artifact.artifact_hash,
            "apply_output": stdout,
            **reproducibility,
        }

    @staticmethod
    def _manifest_workloads(artifact) -> list[dict[str, Any]]:
        manifest_ref = getattr(artifact, "manifest_ref", None)
        if not manifest_ref or not Path(manifest_ref).is_file():
            return []
        documents = [item for item in yaml.safe_load_all(Path(manifest_ref).read_text(encoding="utf-8")) if item]
        return workload_roles(documents)

    @classmethod
    def _workload_resources(cls, artifact) -> list[tuple[str, str]]:
        resources = []
        for workload in cls._manifest_workloads(artifact):
            item = (str(workload["kind"]), str(workload["name"]))
            if item[1] and item not in resources:
                resources.append(item)
        return resources

    async def _readiness_deployments(self, execution) -> list[str]:
        artifact = execution.get("_artifact")
        resources = self._workload_resources(artifact) if artifact is not None else []
        if resources:
            return [name for _kind, name in resources]
        contract = artifact.deployment_contract if isinstance(artifact, GuideDeploymentArtifact) else {}
        names = [str(name) for name in contract.get("readinessDeployments") or []]
        if names:
            return names
        namespace = str(execution["namespace"])
        status, stdout, stderr = await self._runner(
            ["kubectl", "get", "deployments", "--namespace", namespace, "--output", "json"]
        )
        if status != 0:
            return []
        return [
            str(item["metadata"]["name"])
            for item in json.loads(stdout).get("items", [])
            if str(item["metadata"]["name"]).endswith(("prefill", "decode"))
        ]

    async def readiness(self, execution):
        namespace = execution["namespace"]
        execution.pop("endpoint_url", None)
        artifact = execution.get("_artifact")
        resources = self._workload_resources(artifact) if artifact is not None else []
        if not resources:
            resources = [("Deployment", name) for name in await self._readiness_deployments(execution)]
        if not resources:
            return ValidationResult(False, ["wide-ep has no model workloads"])
        for kind, name in resources:
            if kind == "Deployment":
                command = [
                    "kubectl",
                    "rollout",
                    "status",
                    f"deployment/{name}",
                    "--namespace",
                    namespace,
                    f"--timeout={self._timeout}s",
                ]
            else:
                command = [
                    "kubectl",
                    "wait",
                    f"{kind.lower()}/{name}",
                    "--namespace",
                    namespace,
                    "--for=condition=Available",
                    f"--timeout={self._timeout}s",
                ]
            status, stdout, stderr = await self._runner(command)
            if status != 0:
                return ValidationResult(False, [(stderr or stdout).strip()])
        # Available can be true for a scaled-to-zero LWS or DisaggregatedSet.
        status, stdout, stderr = await self._runner(["kubectl", "get", "pods", "--namespace", namespace, "-o", "json"])
        if status != 0:
            return ValidationResult(False, [(stderr or stdout).strip()])
        ready_pods = [
            pod["metadata"]
            for pod in json.loads(stdout).get("items", [])
            if not pod["metadata"].get("deletionTimestamp")
            and any(
                condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in pod.get("status", {}).get("conditions") or []
            )
        ]
        workloads = self._manifest_workloads(artifact) or [{"name": name} for _, name in resources]
        for workload in workloads:
            name = workload["name"]
            role = workload.get("pod_labels", {}).get("llm-d.ai/role")
            size = workload.get("spec", {}).get("leaderWorkerTemplate", {}).get("size", 1)
            expected = max(1, int(workload.get("replicas", 1)) * int(workload.get("slices", 1)) * int(size))
            count = sum(
                1
                for pod in ready_pods
                if pod["name"].startswith(f"{name}-")
                and (not role or pod.get("labels", {}).get("llm-d.ai/role") == role)
            )
            if count < expected:
                return ValidationResult(
                    False, [f"wide-ep waiting for {name} {role or 'model'} pods ({count}/{expected} ready)"]
                )
        status, stdout, stderr = await self._runner(
            ["kubectl", "get", "service", "--namespace", namespace, "--output", "json"]
        )
        if status != 0:
            return ValidationResult(False, [(stderr or stdout).strip()])
        services = json.loads(stdout).get("items", [])
        service = next(
            (
                item
                for item in sorted(services, key=lambda svc: svc["metadata"]["name"] != f"{_RELEASE_NAME}-epp")
                if not item["metadata"]["name"].endswith("-model-servers")
                and any(token in item["metadata"]["name"] for token in ("epp", "gateway", "inference", "router"))
                and item.get("spec", {}).get("clusterIP") != "None"
            ),
            None,
        )
        if service is None:
            return ValidationResult(False, ["wide-ep routing service was not discovered"])
        port = next(
            (
                item["port"]
                for item in service["spec"].get("ports", [])
                if item.get("name") in {"http", "default", "web"} or item.get("port") == 80
            ),
            None,
        )
        if port is None:
            return ValidationResult(False, ["wide-ep routing service has no HTTP port"])
        name = service["metadata"]["name"]
        status, stdout, stderr = await self._runner(
            ["kubectl", "get", "endpointslices", "--namespace", namespace, "-o", "json"]
        )
        if status != 0:
            return ValidationResult(False, [(stderr or stdout).strip()])
        if not any(
            endpoint.get("addresses")
            and endpoint.get("conditions", {}).get("ready") is True
            and not endpoint.get("conditions", {}).get("terminating")
            for item in json.loads(stdout).get("items", [])
            if item["metadata"].get("labels", {}).get("kubernetes.io/service-name") == name
            for endpoint in item.get("endpoints") or []
        ):
            return ValidationResult(False, [f"wide-ep waiting for ready routing endpoints on {name}"])
        execution["endpoint_url"] = f"http://{name}.{namespace}.svc:{port}"
        return ValidationResult(True)

    async def diagnostics(self, execution):
        namespace = execution["namespace"]
        artifact = execution.get("_artifact")
        manifest_ref = getattr(artifact, "manifest_ref", None)
        documents = (
            [
                item
                for item in yaml.safe_load_all(Path(manifest_ref).read_text(encoding="utf-8"))
                if isinstance(item, dict)
            ]
            if manifest_ref and Path(manifest_ref).is_file()
            else []
        )
        container_name = next(
            (
                str(container["name"])
                for workload in workload_roles(documents)
                for container in workload["pod"].get("containers", [])
                if is_model_server_container(container) and container.get("name")
            ),
            "vllm",
        )

        async def capture(command):
            status, stdout, stderr = await self._runner(command)
            return (stdout if status == 0 else stderr).strip()

        return {
            "namespace": namespace,
            "pods": await capture(["kubectl", "get", "pods", "--namespace", namespace, "-o", "wide"]),
            "events": await capture(["kubectl", "get", "events", "--namespace", namespace, "--sort-by=.lastTimestamp"]),
            "decode_modelserver_logs": await capture(
                [
                    "kubectl",
                    "logs",
                    "--namespace",
                    namespace,
                    "-l",
                    "llm-d.ai/role=decode",
                    "-c",
                    container_name,
                    "--tail=120",
                    "--prefix=true",
                ]
            ),
            "prefill_modelserver_logs": await capture(
                [
                    "kubectl",
                    "logs",
                    "--namespace",
                    namespace,
                    "-l",
                    "llm-d.ai/role=prefill",
                    "-c",
                    container_name,
                    "--tail=120",
                    "--prefix=true",
                ]
            ),
            **{
                key: value
                for key, value in execution.items()
                if key.startswith("router_effective_") or key.startswith("router_rendered_")
            },
            "captured_at": datetime.now(UTC).isoformat(),
        }

    async def stop(self, execution, artifact):
        namespace = execution["namespace"]
        resources = self._workload_resources(artifact)
        if not resources:
            names = await self._readiness_deployments({**execution, "_artifact": artifact})
            resources = [("Deployment", name) for name in names]
        outputs = []
        errors = [] if resources else ["wide-ep has no model workloads to stop"]
        for kind, name in resources:
            if kind == "Deployment":
                command = ["kubectl", "scale", f"deployment/{name}", "--namespace", namespace, "--replicas=0"]
            elif kind == "DisaggregatedSet":
                manifest_ref = artifact.manifest_ref
                document = next(
                    (
                        item
                        for item in yaml.safe_load_all(Path(manifest_ref).read_text(encoding="utf-8"))
                        if item.get("kind") == kind and item.get("metadata", {}).get("name") == name
                    ),
                    None,
                )
                roles = (document or {}).get("spec", {}).get("roles") or []
                if not roles:
                    errors.append(f"{kind}/{name} has no roles to stop")
                    continue
                patch = [
                    {"op": "add", "path": f"/spec/roles/{index}/spec/replicas", "value": 0}
                    for index, _role in enumerate(roles)
                ]
                command = [
                    "kubectl",
                    "patch",
                    f"disaggregatedset/{name}",
                    "--namespace",
                    namespace,
                    "--type=json",
                    "--patch",
                    json.dumps(patch),
                ]
            else:
                command = ["kubectl", "scale", f"{kind.lower()}/{name}", "--namespace", namespace, "--replicas=0"]
            status, stdout, stderr = await self._runner(command)
            outputs.append(stderr or stdout)
            if status != 0:
                errors.append(f"{kind}/{name}: {(stderr or stdout).strip() or f'kubectl exited with {status}'}")
        return {"stopped": not errors, "output": "\n".join(outputs), "error": "\n".join(errors) or None}

    async def rollback(self, execution, artifact):
        return await self.stop(execution, artifact)

    async def cleanup(self, execution, artifact, *, force=False):
        helm = await asyncio.create_subprocess_exec(
            str(self._helm_path),
            "uninstall",
            _RELEASE_NAME,
            "--namespace",
            execution["namespace"],
            env=self._environment,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await helm.communicate()
        status, stdout, stderr = await self._runner(
            ["kubectl", "delete", "namespace", execution["namespace"], "--ignore-not-found=true"]
        )
        if artifact.manifest_ref:
            shutil.rmtree(Path(artifact.manifest_ref).parent, ignore_errors=True)
        return {"cleaned_up": status == 0, "output": stdout, "error": stderr or None}

    @staticmethod
    def _set_environment(items, name, value):
        return (
            [{"name": name, "value": value} if item.get("name") == name else item for item in items]
            if any(item.get("name") == name for item in items)
            else [*items, {"name": name, "value": value}]
        )
