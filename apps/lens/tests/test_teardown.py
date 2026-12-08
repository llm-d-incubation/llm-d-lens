import pytest

from lens import inventory, lifecycle
from lens.cli import main
from lens.errors import PolicyError

from .test_status import cluster, stood_up  # noqa: F401 - the cluster fixture

CLAIM = {
    "apiVersion": "v1",
    "kind": "PersistentVolumeClaim",
    "name": "cache",
    "resource": "persistentvolumeclaims",
}


def document(kind, name, api_version="v1", labels=None, **fields):
    metadata = {"name": name, **({"labels": labels} if labels else {})}
    return {"apiVersion": api_version, "kind": kind, "metadata": metadata, **fields}


BENCHMARK_APP = {"app": "llm-d-benchmark-harness"}
DOWNLOAD_JOB = document("Job", "download-model", "batch/v1", spec={"template": {"metadata": {"labels": BENCHMARK_APP}}})


def recorded_url(kube):
    """The URL a benchmark of r1 is given: its recorded inference endpoint."""
    return inventory.require(kube, "team-a", "r1")["stack"]["endpoints"][0]["url"]


def harness_pod(fake, name, url):
    """A load generator of ``llmdbenchmark run`` that sends load to ``url``."""
    env = [{"name": "LLMDBENCH_HARNESS_STACK_ENDPOINT_URL", "value": url}]
    labels = {"app": "llmdbench-harness-launcher", "function": "load_generator"}
    fake.put("team-a", document("Pod", name, labels=labels, spec={"containers": [{"name": "harness", "env": env}]}))


def benchmark_leftovers(fake):
    """What ``llmdbenchmark run`` and its model download leave for every benchmark in the namespace."""
    for item in (
        document("Pod", "access-to-harness-data-workload-pvc", labels={"role": "llm-d-benchmark-data-access"}),
        document("Service", "llm-d-benchmark-harness", spec={"selector": BENCHMARK_APP}),
        document("ConfigMap", "llmdbench-harness-scripts", data={"nop-llm-d-benchmark.sh": ""}),
        document("ConfigMap", "inference-perf-profiles", data={"sanity.yaml": ""}),
        document("Secret", "llmdbench-context", data={"llmdbench-context": "a3ViZQ=="}),
        {**DOWNLOAD_JOB, "status": {"conditions": [{"type": "Complete", "status": "True"}]}},
        document("PersistentVolumeClaim", "workload-pvc"),
    ):
        fake.put("team-a", item)


def test_teardown_removes_exactly_what_the_instance_owns(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    cluster.put("team-a", {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "unrelated"}})
    result = lifecycle.teardown(kube, "team-a", "r1")
    assert result["deleted"] == ["Deployment/model-a", "Service/model-a"]
    assert cluster.get("team-a", "deployments.apps", "model-a") is None
    assert cluster.names("team-a", "pods") == []  # gone with their Deployment
    assert cluster.get("team-a", "configmaps", "unrelated") is not None
    assert inventory.read(kube, "team-a", "r1") is None


def test_claims_are_kept_unless_asked_for(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    claim = {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": "cache"}}
    stored = cluster.put("team-a", claim)
    stored["metadata"]["labels"] = {
        "app.kubernetes.io/managed-by": "llm-d-lens",
        "lens.llm-d.ai/instance": "r1",
    }
    record = inventory.require(kube, "team-a", "r1")
    objects = [*record["objects"], {**CLAIM, "uid": stored["metadata"]["uid"]}]
    inventory.write(kube, {**record, "objects": objects})
    result = lifecycle.teardown(kube, "team-a", "r1")
    assert result["kept"] == ["PersistentVolumeClaim/cache"]
    assert inventory.require(kube, "team-a", "r1")["phase"] == "Removed"
    assert lifecycle.teardown(kube, "team-a", "r1", delete_volumes=True)["deleted"] == ["PersistentVolumeClaim/cache"]
    assert inventory.read(kube, "team-a", "r1") is None


def test_an_object_replaced_or_taken_over_is_skipped(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    cluster.get("team-a", "services", "model-a")["metadata"]["uid"] = "recreated"
    cluster.get("team-a", "deployments.apps", "model-a")["metadata"]["labels"] = {}
    result = lifecycle.teardown(kube, "team-a", "r1")
    assert result["deleted"] == [] and sorted(result["skipped"]) == ["Deployment/model-a", "Service/model-a"]
    assert cluster.get("team-a", "services", "model-a") is not None


def test_teardown_checks_delete_permission_before_anything(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    cluster.denied = {("delete", "deployments.apps", "model-a")}
    with pytest.raises(PolicyError, match="nothing was removed"):
        lifecycle.teardown(kube, "team-a", "r1")
    assert inventory.require(kube, "team-a", "r1")["phase"] == "Applied"


def test_harness_objects_are_deleted_only_when_asked_for(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    harness_pod(cluster, "llmdbench-harness-launcher-0", recorded_url(kube))
    benchmark_leftovers(cluster)
    assert lifecycle.teardown(kube, "team-a", "r1")["harness"] == []
    assert cluster.get("team-a", "pods", "llmdbench-harness-launcher-0") is not None
    assert cluster.get("team-a", "secrets", "llmdbench-context") is not None


def test_delete_harness_removes_what_llmdbenchmark_left(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    harness_pod(cluster, "llmdbench-harness-launcher-0", recorded_url(kube) + "/")
    benchmark_leftovers(cluster)
    result = lifecycle.teardown(kube, "team-a", "r1", delete_harness=True)
    assert result["harness"] == [
        "Pod/llmdbench-harness-launcher-0",
        "Pod/access-to-harness-data-workload-pvc",
        "Service/llm-d-benchmark-harness",
        "ConfigMap/llmdbench-harness-scripts",
        "ConfigMap/inference-perf-profiles",
        "Secret/llmdbench-context",
        "Job/download-model",
    ]
    assert result["harnessKept"] == [] and result["deleted"] == ["Deployment/model-a", "Service/model-a"]
    assert cluster.names("team-a", "pods") == []
    assert cluster.get("team-a", "persistentvolumeclaims", "workload-pvc") is not None  # results stay


def test_another_benchmark_keeps_the_shared_harness_objects(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    harness_pod(cluster, "mine", recorded_url(kube))
    harness_pod(cluster, "theirs", "http://model-b.team-a.svc.cluster.local:8000")
    benchmark_leftovers(cluster)
    result = lifecycle.teardown(kube, "team-a", "r1", delete_harness=True)
    assert result["harness"] == ["Pod/mine"] and result["harnessKept"] == ["Pod/theirs"]
    assert cluster.get("team-a", "pods", "access-to-harness-data-workload-pvc") is not None
    assert cluster.get("team-a", "configmaps", "llmdbench-harness-scripts") is not None


def test_delete_harness_leaves_look_alikes(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    lens_labels = {"app.kubernetes.io/managed-by": "llm-d-lens", "lens.llm-d.ai/instance": "other"}
    for item in (
        document("ConfigMap", "guidellm-profiles", data={"notes.txt": ""}),
        document("Service", "llm-d-benchmark-harness", spec={"selector": {"app": "web"}}),
        DOWNLOAD_JOB,  # still downloading
        document("Secret", "llmdbench-context", labels=lens_labels, data={"llmdbench-context": ""}),
    ):
        cluster.put("team-a", item)
    assert lifecycle.teardown(kube, "team-a", "r1", delete_harness=True)["harness"] == []
    for resource, name in (("configmaps", "guidellm-profiles"), ("services", "llm-d-benchmark-harness")):
        assert cluster.get("team-a", resource, name) is not None
    assert cluster.get("team-a", "jobs.batch", "download-model") is not None
    assert cluster.get("team-a", "secrets", "llmdbench-context") is not None


def test_delete_harness_checks_permission_for_each_object_found(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    harness_pod(cluster, "llmdbench-harness-launcher-0", recorded_url(kube))
    # No Secret was found to delete, so a missing right to delete Secrets does not matter.
    cluster.denied = {("delete", "pods", "llmdbench-harness-launcher-0"), ("delete", "secrets")}
    with pytest.raises(PolicyError, match="cannot delete pods/llmdbench-harness-launcher-0 in team-a; nothing was"):
        lifecycle.teardown(kube, "team-a", "r1", delete_harness=True)
    assert inventory.require(kube, "team-a", "r1")["phase"] == "Applied"
    assert cluster.get("team-a", "pods", "llmdbench-harness-launcher-0") is not None


def test_forget_leaves_every_object(llmrepo, cluster):  # noqa: F811
    kube = stood_up(llmrepo, cluster)
    assert lifecycle.teardown(kube, "team-a", "r1", forget=True)["forgot"]
    assert cluster.get("team-a", "deployments.apps", "model-a") is not None
    assert inventory.read(kube, "team-a", "r1") is None


def test_teardown_command_asks_unless_yes(llmrepo, cluster, tmp_path, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr("lens.commands.RUNNER", cluster)
    stood_up(llmrepo, cluster)
    state = ["--state-dir", str(tmp_path)]
    assert main([*state, "teardown", "r1"]) == 2  # no terminal to confirm
    assert main([*state, "teardown", "r1", "-y"]) == 0
    assert "Removed 2 object(s) of r1" in capsys.readouterr().out


def test_teardown_command_deletes_harness_objects(llmrepo, cluster, tmp_path, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setattr("lens.commands.RUNNER", cluster)
    kube = stood_up(llmrepo, cluster)
    harness_pod(cluster, "mine", recorded_url(kube))
    harness_pod(cluster, "theirs", "http://model-b.team-a.svc.cluster.local:8000")
    state = ["--state-dir", str(tmp_path)]
    assert main([*state, "teardown", "r1", "--forget", "--delete-harness", "-y"]) == 2
    assert main([*state, "teardown", "r1", "--delete-harness", "-y"]) == 0
    out = capsys.readouterr().out
    assert "Removed 1 object(s) llm-d-benchmark left for r1" in out
    assert "kept Pod/theirs: it benchmarks another endpoint" in out
