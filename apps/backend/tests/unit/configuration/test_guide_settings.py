import json

import pytest
import yaml

from llm_d_lens.configuration.guide_settings import validate_guide_settings


def manifest(*, cpu_bytes=2147483648, nic_count=2):
    return yaml.safe_dump_all(
        [
            {
                "kind": "Deployment",
                "metadata": {"name": "decode"},
                "spec": {
                    "replicas": 1,
                    "template": {
                        "spec": {
                            "containers": [
                                {
                                    "name": "modelserver",
                                    "command": ["vllm", "serve"],
                                    "args": [
                                        "New/Model",
                                        "--block-size=32",
                                        "--kv-transfer-config="
                                        + json.dumps(
                                            {
                                                "kv_connector": "OffloadingConnector",
                                                "kv_connector_extra_config": {"cpu_bytes_to_use": cpu_bytes},
                                            }
                                        ),
                                    ],
                                }
                            ]
                        }
                    },
                },
            },
            {
                "kind": "ResourceClaimTemplate",
                "spec": {
                    "spec": {
                        "devices": {"requests": [{"exactly": {"deviceClassName": "dranet-rdma", "count": nic_count}}]}
                    }
                },
            },
        ]
    )


def test_cpu_capacity_must_match_native_connector():
    content = {"guideVariant": "native/cpu/base", "guideSettings": {"cacheCpuGiB": 2}}
    validate_guide_settings(content, manifest(), "tiered-prefix-cache")
    with pytest.raises(ValueError, match="CPU cache"):
        validate_guide_settings(content, manifest(cpu_bytes=1), "tiered-prefix-cache")


def test_explicit_nic_capacity_must_match_device_requests():
    content = {"hardware_profile": "intel-xpu", "guideVariant": "vllm-rdma", "guideSettings": {"rdmaNicCount": 2}}
    validate_guide_settings(content, manifest(), "pd-disaggregation")
    with pytest.raises(ValueError, match="NIC"):
        validate_guide_settings(content, manifest(nic_count=1), "pd-disaggregation")


def test_router_values_require_a_saved_deployment_bundle():
    with pytest.raises(ValueError, match="bundle"):
        validate_guide_settings({"guideSettings": {"routerValues": "router: {}"}}, manifest(), "optimized-baseline")


def test_wide_ep_saved_rank_ports_match_local_ranks():
    worker = {
        "name": "vllm",
        "env": [{"name": "DP_SIZE_LOCAL", "value": "2"}],
    }
    group = {"size": 2, "workerTemplate": {"spec": {"containers": [worker]}}}
    rendered = yaml.safe_dump({"kind": "LeaderWorkerSet", "spec": {"leaderWorkerTemplate": group}})

    def ports(count):
        return yaml.safe_dump(
            {"router": {"modelServers": {"targetPorts": [{"number": 8000 + i} for i in range(count)]}}}
        )

    layers = [
        {"name": "router-base.yaml", "content": "{}"},
        {"name": "router-guide.yaml", "content": ports(8)},
        {"name": "router-effective.yaml", "content": ports(2)},
    ]
    content = {"officialGuide": {"deploymentBundle": {"helm": {"version": "1.1.0", "values": layers}}}}
    validate_guide_settings(content, rendered, "wide-ep")
    layers[-1]["content"] = ports(4)
    with pytest.raises(ValueError, match="Effective router values"):
        validate_guide_settings(content, rendered, "wide-ep")


@pytest.mark.parametrize("settings", [{"unexpected": True}, {"cacheCpuGiB": -1}, {"rdmaNicCount": True}])
def test_unknown_or_invalid_guide_settings_are_rejected(settings):
    with pytest.raises(ValueError):
        validate_guide_settings({"guideSettings": settings}, manifest(), "optimized-baseline")
