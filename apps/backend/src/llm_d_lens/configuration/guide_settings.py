"""Check guide-specific settings against the resources that will be deployed."""

from __future__ import annotations

import json
import math
from copy import deepcopy
from typing import Any

import yaml

from llm_d_lens.infrastructure import yaml_dumps

from .manifest_facts import _invocation_tokens, _option, is_model_server_container, workload_roles
from .router_compatibility import (
    compatible_router_values,
    compose_prefix_routing,
    configure_slice_routing,
    plan_wide_ep_target_ports,
)


def rdma_mtu_selector(attribute: str, mtu: int) -> dict:
    domain, key = attribute.split("/", 1)
    return {"cel": {"expression": f"device.attributes[{json.dumps(domain)}].{key} == {int(mtu)}"}}


def _mapping(text: str, *, allow_empty: bool = False) -> dict:
    value = yaml.safe_load(text)
    if value is None and allow_empty and not any(line.split("#", 1)[0].strip() for line in text.splitlines()):
        return {}
    if not isinstance(value, dict):
        raise ValueError("Router values must be a YAML mapping")
    return value


def _merge(base: dict, overlay: dict) -> dict:
    for key, value in overlay.items():
        if key in {"__proto__", "constructor", "prototype"}:
            raise ValueError("Invalid router values key")
        base[key] = (
            _merge(base[key], value) if isinstance(base.get(key), dict) and isinstance(value, dict) else deepcopy(value)
        )
    return base


def predicted_latency_mode(guide: str, settings: dict) -> str:
    mode = settings.get("predictedLatencyMode", "routing-only")
    if "predictedLatencyMode" in settings and (
        guide != "predicted-latency-routing" or mode not in ("routing-only", "slo-aware")
    ):
        raise ValueError("predictedLatencyMode requires the predicted-latency-routing Guide and a supported mode")
    return mode


def validate_guide_settings(content: dict[str, Any], manifest: str, guide: str) -> None:
    settings = content.get("guideSettings", {})
    if settings is None:
        settings = {}
    if not isinstance(settings, dict) or set(settings) - {
        "cacheCpuGiB",
        "rdmaNicCount",
        "rdmaNicMtu",
        "routerValues",
        "predictedLatencyMode",
    }:
        raise ValueError("Unknown Guide settings")
    mode = predicted_latency_mode(guide, settings)
    bundle = (content.get("officialGuide") or {}).get("deploymentBundle") or {}
    if guide == "predicted-latency-routing" and bundle.get("predictedLatencyMode", "routing-only") != mode:
        raise ValueError("Saved router bundle does not match the requested predicted latency mode")
    for key in ("cacheCpuGiB", "rdmaNicCount", "rdmaNicMtu"):
        value = settings.get(key)
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
            or (key != "cacheCpuGiB" and (int(value) != value or value > 2**53 - 1))
        ):
            raise ValueError(f"Invalid Guide setting {key}")
    capacity = settings.get("cacheCpuGiB")
    nic_count = settings.get("rdmaNicCount")
    if capacity is not None and guide != "tiered-prefix-cache":
        raise ValueError("CPU cache capacity requires a supported offload variant")
    documents = [doc for doc in yaml.safe_load_all(manifest) if isinstance(doc, dict)]
    servers = [
        container
        for doc in documents
        if doc.get("kind") == "Deployment"
        for container in doc.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
        if is_model_server_container(container)
    ]
    if capacity is not None:
        if not servers:
            raise ValueError("CPU cache settings require model servers")
        for container in servers:
            tokens = _invocation_tokens(container, "cache")
            connector = json.loads(_option(tokens, {"--kv-transfer-config"}, "cache") or "{}")
            if connector.get("kv_connector") == "OffloadingConnector":
                if connector.get("kv_connector") != "OffloadingConnector" or connector.get(
                    "kv_connector_extra_config", {}
                ).get("cpu_bytes_to_use") != int(capacity * 1024**3):
                    raise ValueError("CPU cache capacity does not match the native connector")
            else:
                environment = {entry.get("name"): entry.get("value") for entry in container.get("env", [])}
                if (
                    not str(connector.get("kv_connector", "")).startswith("LMCacheConnector")
                    or "LMCACHE_CONFIG_FILE" in environment
                    or float(environment.get("LMCACHE_MAX_LOCAL_CPU_SIZE") or 0) != capacity
                ):
                    raise ValueError("CPU cache capacity does not match LMCache configuration")
    mtu = settings.get("rdmaNicMtu")
    if nic_count is not None or mtu is not None:
        from llm_d_lens.hardware.resolver import resolve_configuration_profile

        profile = resolve_configuration_profile(content)
        device_class = profile.dranet_device_class if profile else None
        attribute = profile.placement.nic_mtu_attribute if profile and profile.placement else None
        if mtu is not None and (guide != "wide-ep" or not attribute or not device_class):
            raise ValueError("RDMA NIC MTU requires a supported Wide-EP RDMA source")
        if guide not in {"pd-disaggregation", "wide-ep"} or not device_class:
            raise ValueError("NIC count requires a P/D or Wide-EP source with RDMA NIC requests")
        matched = False
        for doc in documents:
            if doc.get("kind") != "ResourceClaimTemplate":
                continue
            requests = doc.get("spec", {}).get("spec", {}).get("devices", {}).get("requests", [])
            nics = [
                request["exactly"]
                for request in requests
                if request.get("exactly", {}).get("deviceClassName") == device_class
            ]
            if not nics:
                continue
            matched = True
            if mtu is not None and any(
                rdma_mtu_selector(attribute, mtu) not in nic.get("selectors", []) for nic in nics
            ):
                raise ValueError("RDMA NIC MTU does not match the rendered RDMA requests")
            if nic_count is None:
                continue
            # The planner splits the per-pod count evenly across aligned requests.
            counts = [nic.get("count", 1) for nic in nics]
            if any(type(count) is not int or count <= 0 or count * len(counts) != nic_count for count in counts):
                raise ValueError("NIC count does not match the rendered RDMA requests")
        if not matched:
            if mtu is not None:
                raise ValueError("RDMA NIC MTU requires an RDMA NIC request")
            raise ValueError("NIC count does not match the rendered RDMA requests")
    router_values = settings.get("routerValues", "")
    if not isinstance(router_values, str):
        raise ValueError("Router values must be YAML text")
    bundle = (content.get("officialGuide") or {}).get("deploymentBundle")
    if not bundle:
        if content.get("prefixRouting") is not None:
            raise ValueError("Independent prefix routing requires a saved deployment bundle.")
        if router_values.strip():
            raise ValueError("Router settings require a saved deployment bundle")
        return
    layers = {asset["name"]: asset["content"] for asset in bundle["helm"]["values"]}
    if not {"router-base.yaml", "router-guide.yaml", "router-effective.yaml"}.issubset(layers):
        raise ValueError("Deployment bundle requires original and effective router values")
    expected = _merge(_mapping(layers["router-base.yaml"]), _mapping(layers["router-guide.yaml"]))
    if guide == "wide-ep":
        if "router-accelerator.yaml" in layers:
            _merge(expected, _mapping(layers["router-accelerator.yaml"], allow_empty=True))
        # Saved multi-port bundles can have fewer local ranks than the upstream guide.
        ports = expected.get("router", {}).get("modelServers", {}).get("targetPorts") or []
        local_sizes = [
            int(entry["value"])
            for workload in workload_roles(documents)
            for container in workload["pod"].get("containers", [])
            if is_model_server_container(container)
            for entry in container.get("env") or []
            if entry.get("name") == "DP_SIZE_LOCAL" and str(entry.get("value", "")).isdecimal()
        ]
        if local_sizes and 0 < min(local_sizes) < len(ports):
            plan_wide_ep_target_ports(expected, min(local_sizes))
    if router_values.strip():
        _merge(expected, _mapping(router_values))
    if guide == "precise-prefix-cache-routing":
        sizes = {
            _option(_invocation_tokens(container, "precise"), {"--block-size"}, "precise") for container in servers
        }
        if not servers or len(sizes) != 1 or None in sizes:
            raise ValueError("Precise routing requires one consistent model-server block size")
        size = int(next(iter(sizes)))
        try:
            epp = expected["router"]["epp"]
            key = epp["pluginsConfigFile"]
            plugins = _mapping(epp["pluginsCustomConfig"][key])
            token = next(item for item in plugins["plugins"] if item["type"] == "token-producer")
            index = next(
                item
                for item in plugins["plugins"]
                if item["type"] in {"precise-prefix-cache-producer", "precise-prefix-cache-scorer"}
            )
            token.setdefault("parameters", {})["modelName"] = content["model"]["name"]
            index.setdefault("parameters", {}).setdefault("tokenProcessorConfig", {})["blockSizeTokens"] = size
            epp["pluginsCustomConfig"][key] = yaml_dumps(plugins)
            if epp.get("replicas", 1) != 1:
                raise ValueError("Precise token-load routing requires one EPP replica")
        except (KeyError, StopIteration, TypeError) as error:
            raise ValueError("Precise router plugins are incomplete") from error
    routing = content.get("prefixRouting")
    if routing is not None:
        if not isinstance(routing, bool):
            raise ValueError("Prefix routing must be enabled or disabled.")
        donor = None
        if routing:
            if "router-prefix-source.yaml" not in layers:
                raise ValueError("Prefix routing requires its saved pinned plugin source.")
            donor = _merge(_mapping(layers["router-base.yaml"]), _mapping(layers["router-prefix-source.yaml"]))
        expected = compose_prefix_routing(expected, donor, routing)
    precise_composed = bool((content.get("guideComposition") or {}).get("precisePrefixRouting"))
    if precise_composed and guide != "precise-prefix-cache-routing":
        from .guide_composition import compose_precise_router_values, composition_servers

        if "router-precise-source.yaml" not in layers:
            raise ValueError("Composed precise routing requires its saved pinned plugin source.")
        composed_servers = [container for _, container in composition_servers(documents)]
        sizes = {
            _option(_invocation_tokens(container, "precise"), {"--block-size"}, "precise")
            for container in composed_servers
        }
        if not composed_servers or len(sizes) != 1 or None in sizes:
            raise ValueError("Precise routing requires one consistent model-server block size")
        precise_donor = _merge(_mapping(layers["router-base.yaml"]), _mapping(layers["router-precise-source.yaml"]))
        expected = compose_precise_router_values(
            expected,
            precise_donor,
            model=content["model"]["name"],
            block_size=int(next(iter(sizes))),
        )
    effective = _mapping(layers["router-effective.yaml"])
    expected = compatible_router_values(expected, bundle["helm"]["version"])
    expected = configure_slice_routing(
        expected, (content.get("disaggregatedSet") or {}).get("sliceRouting", "inherit"), bundle["helm"]["version"]
    )
    effective = compatible_router_values(effective, bundle["helm"]["version"])
    # Nested plugin YAML may be serialized differently by js-yaml and PyYAML.
    for values in (expected, effective):
        custom = values.get("router", {}).get("epp", {}).get("pluginsCustomConfig", {})
        for key, value in custom.items():
            if isinstance(value, str):
                custom[key] = yaml.safe_load(value)
    if effective != expected:
        raise ValueError("Effective router values do not match the saved Guide settings and model configuration")


def validate_configuration_extensions(content: dict[str, Any], manifest: str) -> None:
    official = content.get("officialGuide") or {}
    source = official.get("source") or {}
    bundle = official.get("deploymentBundle")
    if bundle is not None:
        from llm_d_lens.deploy.providers.deployment_bundle import validate_deployment_bundle

        validate_deployment_bundle(bundle, source.get("guide"), source.get("commit"))
    validate_guide_settings(content, manifest, source.get("guide", ""))
    composition = content.get("guideComposition")
    if composition:
        from kubernetes.utils.quantity import parse_quantity

        from .guide_composition import composed_cache_config, composition_servers, runtime_probe

        allowed_keys = {"nativeCpuCacheGiB", "precisePrefixRouting"}
        if not isinstance(composition, dict) or not composition or not set(composition) <= allowed_keys:
            raise ValueError("Unsupported Guide composition")
        servers = composition_servers(list(yaml.safe_load_all(manifest)))
        if not servers:
            raise ValueError("Composed configuration requires model servers")
        if "precisePrefixRouting" in composition:
            precise_flag = composition["precisePrefixRouting"]
            if not isinstance(precise_flag, bool):
                raise ValueError("precisePrefixRouting must be a boolean")
            if precise_flag:
                if source.get("guide") not in {
                    "optimized-baseline",
                    "precise-prefix-cache-routing",
                    "pd-disaggregation",
                    "tiered-prefix-cache",
                    "wide-ep",
                }:
                    raise ValueError("Unsupported Guide composition")
                for _, server in servers:
                    tokens = _invocation_tokens(server, "composition")
                    if _option(tokens, {"--kv-events-config"}, "composition") is None:
                        raise ValueError("Composed precise routing requires --kv-events-config on model servers")
        if "nativeCpuCacheGiB" in composition:
            if source.get("guide") not in {
                "optimized-baseline",
                "precise-prefix-cache-routing",
                "predicted-latency-routing",
                "pd-disaggregation",
                "wide-ep",
            }:
                raise ValueError("Unsupported Guide composition")
            capacity = composition["nativeCpuCacheGiB"]
            if (
                isinstance(capacity, bool)
                or not isinstance(capacity, (float, int))
                or not math.isfinite(capacity)
                or not 0 < capacity <= 1024
            ):
                raise ValueError("Invalid composed CPU cache budget")
            pd = source.get("guide") == "pd-disaggregation" or (
                source.get("guide") == "wide-ep" and any(w["role"] == "prefill" for w, _ in servers)
            )
            if pd and {w["role"] for w, _ in servers} != {"prefill", "decode"}:
                raise ValueError("P/D composition requires both prefill and decode roles")
            for workload, server in servers:
                connector = json.loads(
                    _option(_invocation_tokens(server, "composition"), {"--kv-transfer-config"}, "composition") or "{}"
                )
                cache = composed_cache_config(connector, pd=pd)
                if pd and runtime_probe(server, connector) not in workload["pod"].get("initContainers", []):
                    raise ValueError("P/D composition requires a matching runtime capability probe")
                if cache.get("kv_connector_extra_config", {}).get("cpu_bytes_to_use") != int(capacity * 1024**3):
                    raise ValueError("Composed cache does not match the saved manifest")
                if parse_quantity(str(server.get("resources", {}).get("requests", {}).get("memory", "0"))) < int(
                    capacity * 1024**3
                ):
                    raise ValueError("Composed cache host memory is not reserved")
