"""Structured wide expert-parallelism (wide-ep) deployment adapter (NVIDIA GPU and Intel XPU).

Upstream ``guides/wide-ep`` renders a fixed P/D topology per accelerator: NVIDIA GPU uses a
``DisaggregatedSet`` (prefill DP16 + decode DP16), Intel XPU uses a ``LeaderWorkerSet`` (prefill
TP2 + decode TP2 with EP) over a DRA claim. AMD GPU is upstream-``validated`` too, but Lens has no
registered hardware profile for it yet (see ``llm_d_lens.hardware.profiles``), so only ``gpu`` and
``xpu`` are rendered here; ``discover()`` reports the variants actually available.

Unlike ``pd_disaggregation.py`` this adapter does not expose per-role replica/tensor-parallel
overrides: the guide's DP/TP/EP ranks are load-bearing parts of each accelerator's validated
topology, so the rendered overlay's own replica and parallelism counts are deployed unchanged.
Only the model, image, storage mount and environment are patched, matching the model running on
the cluster.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from llm_d_lens.cluster.registry import validate_container_image_ref
from llm_d_lens.configuration.manifest_facts import is_model_server_container, workload_roles
from llm_d_lens.configuration.router_compatibility import compatible_router_values
from llm_d_lens.core.hashing import stable_hash
from llm_d_lens.deploy.data_plane import _deep_merge, router_data_plane_args, router_data_plane_effective_values
from llm_d_lens.deploy.guide_runtime import apply_runtime_overrides, configure_model_server, scalar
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
    def _workload_resources(artifact) -> list[tuple[str, str]]:
        manifest_ref = getattr(artifact, "manifest_ref", None)
        if not manifest_ref or not Path(manifest_ref).is_file():
            return []
        documents = [item for item in yaml.safe_load_all(Path(manifest_ref).read_text(encoding="utf-8")) if item]
        resources = []
        for workload in workload_roles(documents):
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
        artifact = execution.get("_artifact")
        resources = self._workload_resources(artifact) if artifact is not None else []
        if not resources:
            resources = [("Deployment", name) for name in await self._readiness_deployments(execution)]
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
        status, stdout, stderr = await self._runner(
            ["kubectl", "get", "service", "--namespace", namespace, "--output", "json"]
        )
        if status != 0:
            return ValidationResult(False, [(stderr or stdout).strip()])
        services = json.loads(stdout).get("items", [])
        service = next(
            (
                item
                for item in services
                if any(token in item["metadata"]["name"] for token in ("epp", "gateway", "inference", "router"))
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
        execution["endpoint_url"] = f"http://{service['metadata']['name']}.{namespace}.svc:{port}"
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
                patch = [
                    {"op": "replace", "path": f"/spec/roles/{index}/spec/replicas", "value": 0}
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
        return {"stopped": True, "output": "\n".join(outputs), "error": None}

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
