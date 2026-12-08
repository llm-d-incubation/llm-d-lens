"""Stand an instance up, and tear it down, in one namespace.

Standup writes the instance's record *before* it applies anything, so an interrupted
standup can still be torn down, then applies the planned objects with server-side apply.
A later standup of the same instance updates its objects and prunes the ones the stack no
longer holds. Teardown deletes exactly the recorded objects whose UID still matches;
PersistentVolumeClaims are kept unless asked for. Only when asked for, it also deletes what
llm-d-benchmark left for the instance, which the instance does not own.
"""

from __future__ import annotations

from typing import Any

from . import inventory, yamlio
from .errors import ConflictError, PolicyError
from .kube import Kube
from .model import INSTANCE_LABEL, KEPT_KINDS, MANAGED_BY_LABEL, MANAGED_BY_VALUE
from .plan import Plan
from .preflight import resources

#: llm-d-benchmark's harness pods: its default ``harness.podLabel`` and the function it gives
#: every load generator. Each pod names the URL it sends load to in HARNESS_ENDPOINT_ENV.
HARNESS_SELECTOR = "app=llmdbench-harness-launcher,function=load_generator"
HARNESS_ENDPOINT_ENV = "LLMDBENCH_HARNESS_STACK_ENDPOINT_URL"
#: The harnesses llm-d-benchmark ships, each with a ``<name>-profiles`` ConfigMap.
HARNESS_NAMES = ("aiperf", "guidellm", "inference-perf", "inferencemax", "lm-eval", "nop", "vllm-benchmark")
#: The ``app`` label of llm-d-benchmark's data-access pod and download Job.
BENCHMARK_APP = "llm-d-benchmark-harness"


def _labels(item: dict[str, Any]) -> dict[str, str]:
    return (item.get("metadata") or {}).get("labels") or {}


def _keys(item: dict[str, Any]) -> set[str]:
    """The data keys of a ConfigMap or Secret; a Secret's values are never kept."""
    return set(item.get("data") or {})


def _data_access_pod(pod: dict[str, Any]) -> bool:
    return _labels(pod).get("role") == "llm-d-benchmark-data-access"


def _data_access_service(service: dict[str, Any]) -> bool:
    return (service.get("spec") or {}).get("selector") == {"app": BENCHMARK_APP}


def _harness_scripts(config_map: dict[str, Any]) -> bool:
    return any(key.endswith("-llm-d-benchmark.sh") for key in _keys(config_map))


def _profiles(config_map: dict[str, Any]) -> bool:
    keys = _keys(config_map)
    return bool(keys) and all(key.endswith(".yaml") for key in keys)


def _context_secret(secret: dict[str, Any]) -> bool:
    return _keys(secret) == {"llmdbench-context"}


def _finished_download(job: dict[str, Any]) -> bool:
    template = ((job.get("spec") or {}).get("template") or {}).get("metadata") or {}
    conditions = (job.get("status") or {}).get("conditions") or []
    finished = any(item.get("type") in ("Complete", "Failed") and item.get("status") == "True" for item in conditions)
    return (template.get("labels") or {}).get("app") == BENCHMARK_APP and finished


#: What ``llmdbenchmark run`` and its model download (``standup --step 0-4``) leave in the namespace
#: for every benchmark there: (resource, kind, name, check). These objects carry no owner label, so
#: each is matched by llm-d-benchmark's default name, and deleted only when it has the shape
#: llm-d-benchmark gives it. ``llmdbenchmark teardown`` deletes the same objects.
HARNESS_SHARED = (
    ("pods", "Pod", "access-to-harness-data-workload-pvc", _data_access_pod),
    ("services", "Service", BENCHMARK_APP, _data_access_service),
    ("configmaps", "ConfigMap", "llmdbench-harness-scripts", _harness_scripts),
    *(("configmaps", "ConfigMap", f"{name}-profiles", _profiles) for name in HARNESS_NAMES),
    ("secrets", "Secret", "llmdbench-context", _context_secret),
    ("jobs.batch", "Job", "download-model", _finished_download),
)


def standup(kube: Kube, plan: Plan, *, expected_digest: str = "", actor: str = "") -> dict[str, Any]:
    if plan.blocking:
        raise PolicyError(
            f"the plan has {len(plan.blocking)} blocking finding(s)",
            details=[finding.as_dict() for finding in plan.blocking],
            hint="Run `llmd plan` to see them.",
        )
    if expected_digest and not yamlio.digest_matches(expected_digest, plan.digest):
        raise ConflictError(
            "the stack or the cluster changed since the plan was reviewed",
            hint=f"Review `llmd plan` again; it now has digest {plan.digest[: yamlio.SHORT_DIGEST]}.",
        )
    previous = inventory.read(kube, plan.namespace, plan.instance)
    if previous and inventory.management(previous) == inventory.IMPORTED:
        raise PolicyError(
            f"instance {plan.instance} was imported; standup never takes over another workflow's objects",
            hint="Change it with `llmd rollouts`.",
        )
    switched = bool(previous) and previous["stack"]["id"] != plan.stack.id
    if switched and not plan.options.switch_stack:
        raise ConflictError(
            f"instance {plan.instance} runs stack {previous['stack']['id']}, not {plan.stack.id}",
            hint="Pass --switch-stack to move it to this stack in place, tear it down first, or stand this "
            "stack up under another --name.",
        )
    if switched and (previous.get("rollout") or {}).get("phase") in ("Rolling", "Paused", "Aborting"):
        raise ConflictError(
            f"instance {plan.instance} has a rollout in progress; it cannot move to another stack now",
            hint="Finish or abort the rollout first.",
        )
    names = resources(kube, plan)
    planned = [inventory.object_entry(doc, name) for doc, name in zip(plan.documents, names, strict=True)]
    planned_keys = {(item["kind"], item["name"]) for item in planned}
    stale = [item for item in (previous or {}).get("objects") or [] if (item["kind"], item["name"]) not in planned_keys]
    record = {
        "schema": inventory.SCHEMA,
        "instance": plan.instance,
        "namespace": plan.namespace,
        "management": {"mode": inventory.MANAGED},
        "phase": "Applying",
        "stack": plan.stack_record(),
        **({"previousStack": previous["stack"]} if switched else _kept_previous_stack(previous)),
        "planDigest": plan.digest,
        **({"overrides": dict(plan.options.overrides)} if plan.options.overrides else {}),
        # Recorded before applying, with what may still be there from the last standup.
        "objects": planned + stale,
        "createdAt": (previous or {}).get("createdAt") or inventory.now(),
        "updatedBy": actor,
    }
    inventory.write(kube, record)
    kube.progress(f"applying {len(plan.documents)} object(s) to {plan.namespace}")
    applied = kube.apply(plan.documents, plan.namespace)
    uids = {(item["kind"], item["metadata"]["name"]): item["metadata"].get("uid", "") for item in applied}
    pruned = _prune(kube, plan.namespace, plan.instance, stale)
    record["objects"] = [{**item, "uid": uids.get((item["kind"], item["name"]), "")} for item in planned] + [
        item for item in stale if f"{item['kind']}/{item['name']}" not in pruned
    ]
    record["phase"] = "Applied"
    inventory.write(kube, record)
    return {
        "instance": plan.instance,
        "namespace": plan.namespace,
        "applied": len(applied),
        "pruned": pruned,
        "digest": plan.digest,
        **({"switchedFrom": previous["stack"]["id"]} if switched else {}),
    }


def _kept_previous_stack(previous: dict[str, Any] | None) -> dict[str, Any]:
    """A later standup of the same stack keeps the record of the stack the instance came from."""
    return {"previousStack": previous["previousStack"]} if (previous or {}).get("previousStack") else {}


def _owned(live: dict[str, Any] | None, instance: str) -> bool:
    labels = ((live or {}).get("metadata") or {}).get("labels") or {}
    return labels.get(INSTANCE_LABEL) == instance and labels.get(MANAGED_BY_LABEL) == MANAGED_BY_VALUE


def _prune(kube: Kube, namespace: str, instance: str, stale: list[dict[str, Any]]) -> list[str]:
    """Delete what the stack no longer holds, if it is still this instance's. Claims are kept."""
    pruned = []
    for item in stale:
        if item["kind"] in KEPT_KINDS:
            continue
        live = kube.get(item["resource"], item["name"], namespace)
        if _owned(live, instance):
            kube.delete(item["resource"], item["name"], namespace)
            pruned.append(f"{item['kind']}/{item['name']}")
    return pruned


def teardown(
    kube: Kube,
    namespace: str,
    instance: str,
    *,
    delete_volumes: bool = False,
    forget: bool = False,
    delete_harness: bool = False,
) -> dict[str, Any]:
    """Delete what the instance owns, newest first, and its record.

    An object is deleted only while its UID is the recorded one (and, for objects llmd applied,
    while it still carries the instance's labels); anything else is skipped and reported.
    ``forget`` deletes only the record: the objects stay as they are, unmanaged.
    ``delete_harness`` first deletes what llm-d-benchmark left for the instance (see
    :func:`_harness_objects`)."""
    record = inventory.require(kube, namespace, instance)
    imported = inventory.management(record) == inventory.IMPORTED
    if forget:
        kube.delete("configmaps", inventory.inventory_name(instance), namespace)
        return {
            "instance": instance,
            "namespace": namespace,
            "deleted": [],
            "kept": [],
            "skipped": [],
            "harness": [],
            "harnessKept": [],
            "forgot": True,
        }
    targets = [item for item in record["objects"] if delete_volumes or item["kind"] not in KEPT_KINDS]
    kept = [item for item in record["objects"] if item not in targets]
    # Read before anything changes, so a failed read removes nothing.
    harness, harness_kept = _harness_objects(kube, namespace, record) if delete_harness else ([], [])
    checks = [("delete", *_split(item["resource"]), namespace, item["name"]) for item in targets]
    checks += [("delete", *_split(resource), namespace, name) for resource, _, name in harness]
    checks.append(("delete", "", "configmaps", namespace, inventory.inventory_name(instance)))
    answers = kube.access_reviews(checks)
    denied = [
        f"{resource}/{name}"
        for (_, group, plural, _, name), allowed in zip(checks, answers, strict=True)
        if allowed is False
        for resource in [f"{plural}.{group}" if group else plural]
    ]
    if denied:
        raise PolicyError(
            f"you cannot delete {', '.join(denied)} in {namespace}; nothing was removed",
            hint="Ask a namespace administrator for the missing permission.",
        )
    inventory.write(kube, {**record, "phase": "Deleting"})
    if harness:
        kube.progress(f"deleting {len(harness)} object(s) llm-d-benchmark left for {instance}")
    removed_harness = [f"{kind}/{name}" for resource, kind, name in harness if kube.delete(resource, name, namespace)]
    deleted, skipped = [], []
    kube.progress(f"reading {len(targets)} object(s) of {instance}")
    kube.prefetch([(item["resource"], item["name"]) for item in targets], namespace)
    # Read before the first delete, which drops what the prefetch read.
    live_objects = {
        (item["resource"], item["name"]): kube.get(item["resource"], item["name"], namespace) for item in targets
    }
    kube.progress(f"deleting what {instance} owns")
    for item in reversed(targets):
        ref = f"{item['kind']}/{item['name']}"
        live = live_objects[(item["resource"], item["name"])]
        if live is None:
            continue
        same = not item.get("uid") or live["metadata"].get("uid") == item["uid"]
        if not same or (not imported and not _owned(live, instance)):
            skipped.append(ref)
            continue
        kube.delete(item["resource"], item["name"], namespace)
        deleted.append(ref)
    if kept:
        inventory.write(kube, {**record, "phase": "Removed", "objects": kept})
    else:
        kube.delete("configmaps", inventory.inventory_name(instance), namespace)
    return {
        "instance": instance,
        "namespace": namespace,
        "deleted": deleted,
        "kept": [f"{item['kind']}/{item['name']}" for item in kept],
        "skipped": skipped,
        "harness": removed_harness,
        "harnessKept": harness_kept,
    }


def _harness_objects(
    kube: Kube, namespace: str, record: dict[str, Any]
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """What llm-d-benchmark left for this instance, as (resource, kind, name), and the harness pods
    it keeps because they benchmark another endpoint.

    A harness pod is this instance's when the URL it sends load to is one of the instance's recorded
    endpoint URLs. The shared objects in :data:`HARNESS_SHARED` serve every benchmark in the
    namespace, so they are deleted only when no other benchmark's harness pod remains. An object
    that carries llmd's own labels belongs to an instance record and is left to that record."""
    endpoints = (record.get("stack") or {}).get("endpoints") or []
    urls = {_url(item.get("url") if isinstance(item, dict) else item) for item in endpoints}
    urls.discard("")
    mine, others = [], []
    for pod in kube.get_json("pods", namespace, selector=HARNESS_SELECTOR):
        (mine if _url(_benchmarked(pod)) in urls else others).append(pod["metadata"]["name"])
    found = [("pods", "Pod", name) for name in mine]
    if others:
        return found, [f"Pod/{name}" for name in others]
    kube.prefetch([(resource, name) for resource, _, name, _ in HARNESS_SHARED], namespace)
    for resource, kind, name, check in HARNESS_SHARED:
        live = kube.get(resource, name, namespace)
        if live and check(live) and _labels(live).get(MANAGED_BY_LABEL) != MANAGED_BY_VALUE:
            found.append((resource, kind, name))
    return found, []


def _benchmarked(pod: dict[str, Any]) -> str:
    """The endpoint URL a harness pod sends load to, or ''."""
    for container in (pod.get("spec") or {}).get("containers") or []:
        for env in container.get("env") or []:
            if env.get("name") == HARNESS_ENDPOINT_ENV:
                return str(env.get("value") or "")
    return ""


def _url(value: Any) -> str:
    return str(value or "").strip().rstrip("/")


def _split(resource: str) -> tuple[str, str]:
    """``plural.group`` -> (group, plural)."""
    plural, _, group = resource.partition(".")
    return group, plural
