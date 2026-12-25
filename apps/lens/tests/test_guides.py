"""Following an llm-d guide's ``guide.yaml`` steps without a shell."""

import json
import shutil
from textwrap import indent

import pytest

from lens.catalog import find_stack
from lens.cli import main
from lens.errors import UsageError
from lens.guides import Environment, follow, load_guide
from lens.plan import Options, make_plan
from lens.process import subprocess_runner
from lens.render import render
from lens.sources import Source, resolve_source

needs_tools = pytest.mark.skipif(
    shutil.which("helm") is None or (shutil.which("kustomize") is None and shutil.which("kubectl") is None),
    reason="needs helm and kustomize",
)
GUIDE = "guides/demo-baseline"


def followed(llmrepo, **overrides):
    guide = load_guide(llmrepo / GUIDE, GUIDE)
    return follow(guide, llmrepo, namespace="team-a", overrides=overrides)


def steps(result):
    return {item["step"]: item["state"] for item in result.steps}


def test_the_standalone_router_and_the_variant_overlay_are_followed(llmrepo):
    result = followed(llmrepo)
    assert [unit.kind for unit in result.units] == ["helm", "kustomize"]
    router, overlay = result.units
    assert router.release == "demo-baseline" and router.version == "0.1.0"
    assert router.chart == str((llmrepo / "charts/router").resolve())
    assert [path.name for path in router.values] == ["base.values.yaml", "demo-baseline.values.yaml"]
    assert overlay.path == (llmrepo / "guides/demo-baseline/modelserver/gpu/vllm/base").resolve()
    assert steps(result) == {
        "prerequisites.clone": "not needed",
        "prerequisites.gaie": "administrator",
        "prerequisites.namespace": "yours",
        "prerequisites.secrets": "yours",
        "deploy.router_values": "variables",
        "deploy.monitoring_values": "when",
        "deploy.standalone": "followed",
        "deploy.gateway": "mode",
        "deploy.modelserver.standard": "followed",
        "deploy.modelserver.dynamic_slice": "other variant",
    }
    assert result.findings == []
    assert result.variables["GAIE_URL"] == "releases/latest/download"  # env.sh's if block


def test_variables_pick_the_variant(llmrepo):
    result = followed(llmrepo, INFRA_PROVIDER="ocp", GAIE_VERSION="v1.2.0")
    assert result.units[1].path.name == "ocp"
    assert result.variables["GAIE_URL"] == "releases/download/v1.2.0"
    missing = followed(llmrepo, INFRA_PROVIDER="aws")
    [finding] = [finding for finding in missing.findings if finding.severity == "error"]
    assert finding.code == "guide-variant-missing" and "deploy.modelserver" in finding.message
    assert "INFRA_PROVIDER=aws" in finding.message
    assert {finding.code for finding in missing.findings} >= {"guide-variable-value"}


def test_unknown_or_fixed_variables_are_refused(llmrepo):
    with pytest.raises(UsageError, match="has no variable NOPE"):
        followed(llmrepo, NOPE="x")
    with pytest.raises(UsageError, match="set by llmd"):
        followed(llmrepo, NAMESPACE="other")


def test_a_step_llmd_cannot_follow_blocks_unless_ci_skips_it(llmrepo):
    path = llmrepo / GUIDE / "guide.yaml"
    text = path.read_text()
    piped = (
        "  patch:\n    - run: |\n        kubectl kustomize ${REPO_ROOT}/guides/${GUIDE_NAME}/router "
        '| sed "s/a/b/" | kubectl apply -n ${NAMESPACE} -f -\n'
    )
    path.write_text(text.replace("verify:\n", piped + "\nverify:\n"))
    [finding] = [finding for finding in followed(llmrepo).findings if finding.severity == "error"]
    assert finding.code == "guide-step-not-followed" and "deploy.patch" in finding.message
    path.write_text(
        text.replace("verify:\n", piped.replace("    - run:", "    - skip_in: [ci]\n      run:") + "\nverify:\n")
    )
    assert [finding.code for finding in followed(llmrepo).findings] == ["guide-step-left-out"]


def test_expansion_follows_the_shell():
    env = Environment()
    env.set("A", "1")
    assert env.expand("x${A}y$A ${B:-two} '${C}'") == "x1y1 two '${C}'"
    env.assign("D", "$(date)")
    assert env.get("D") is None and "command's output" in env.unknown["D"]


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("${PATH_VALUE%/*}", "one/two"),
        ("${PATH_VALUE%%/*}", "one"),
        ("${PATH_VALUE#*/}", "two/file.yaml"),
        ("${PATH_VALUE##*/}", "file.yaml"),
        ("${PATH_VALUE%.[xy]a?l}", "one/two/file"),
        ("${PATH_VALUE%.[x-z]*}", "one/two/file"),
        ("${PATH_VALUE%.[!x]*}", "one/two/file"),
        ("${PATH_VALUE%%*.json}", "one/two/file.yaml"),
        ("${PATH_VALUE##}", "one/two/file.yaml"),
        ("${PATH_VALUE%*}", "one/two/file.yaml"),
        ("${PATH_VALUE##*}", ""),
        ('"${PATH_VALUE##*/}"', '"file.yaml"'),
        ("'${PATH_VALUE##*/}'", "'${PATH_VALUE##*/}'"),
    ],
)
def test_literal_glob_parameter_expansion(expression, expected):
    env = Environment()
    env.set("PATH_VALUE", "one/two/file.yaml")
    assert env.expand(expression) == expected


@pytest.mark.parametrize("operator", ["%", "%%", "#", "##"])
def test_glob_trim_distinguishes_empty_and_unknown_values(operator):
    env = Environment()
    env.set("EMPTY", "")
    env.unknown["SENSITIVE"] = "not read"
    env.assign("RESULT", f"${{EMPTY{operator}*}}")
    assert env.get("RESULT") == ""
    env.assign("RESULT", f"${{MISSING{operator}*}}")
    assert env.get("RESULT") is None and env.unknown["RESULT"] == "$MISSING has no value"
    env.assign("RESULT", f"${{SENSITIVE{operator}*}}")
    assert env.unknown["RESULT"] == "not read"


@pytest.mark.parametrize("pattern", ["$PATTERN", "$(date)", "`date`", '"*"', r"\*", "@(x|y)", "[[:alpha:]]", "[!]"])
def test_glob_trim_does_not_evaluate_dynamic_or_extended_patterns(pattern):
    env = Environment()
    env.set("PATH_VALUE", "one/two")
    env.set("PATTERN", "*/")
    env.assign("RESULT", f"${{PATH_VALUE#{pattern}}}")
    assert env.get("RESULT") is None
    assert any(reason in env.unknown["RESULT"] for reason in ("literal glob pattern", "command's output"))


def test_guide_passes_trimmed_paths_to_helm(llmrepo):
    guide = load_guide(llmrepo / GUIDE, GUIDE)
    router = llmrepo / GUIDE / "router"
    (router / "amd.demo-baseline.values.yaml").write_text("{}\n")
    guide.data["deploy"]["router_values"][0]["run"] += """
        export BASENAME=${ROUTER_VALUES##*/} # ${NOT_SET}
        export LITERAL='${ROUTER_VALUES##*/}'
        export MIXED='${ROUTER_VALUES##*/}:'"${ROUTER_VALUES##*/}"
        export ACCELERATOR_VALUES="-f ${ROUTER_VALUES%/*}/amd.${ROUTER_VALUES##*/}"
        export NOT_SUPPORTED=${ROUTER_VALUES%"*"}
    """
    standalone = guide.data["deploy"]["standalone"][0]
    standalone["run"] = standalone["run"].replace(
        "-f ${ROUTER_VALUES}", "-f ${ROUTER_VALUES%/*}/${ROUTER_VALUES##*/} ${ACCELERATOR_VALUES}"
    )
    result = follow(guide, llmrepo, namespace="team-a", overrides={})
    assert result.findings == []
    assert [path.name for path in result.units[0].values] == [
        "base.values.yaml",
        "demo-baseline.values.yaml",
        "amd.demo-baseline.values.yaml",
    ]
    assert result.variables["BASENAME"] == "demo-baseline.values.yaml"
    assert result.variables["LITERAL"] == "${ROUTER_VALUES##*/}"
    assert result.variables["MIXED"] == "${ROUTER_VALUES##*/}:demo-baseline.values.yaml"
    assert "NOT_SUPPORTED" not in result.variables


@needs_tools
def test_guide_discovers_the_rendered_proxy_service(llmrepo):
    stack = find_stack(resolve_source(str(llmrepo)), GUIDE)
    plan = make_plan(stack, Options(namespace="team-a", instance="r1", skip_admin_parts=True), runner=subprocess_runner)
    assert not plan.blocking
    assert plan.inference_endpoint["service"] == "demo-baseline-epp"
    assert plan.inference_endpoint["portName"] == "http"
    assert plan.inference_endpoint["port"] == 80
    assert plan.inference_endpoint["endpointType"] == "router"


@needs_tools
def test_a_guide_renders_what_its_readme_would_apply(llmrepo):
    stack = find_stack(resolve_source(str(llmrepo)), GUIDE)
    rendered = render(stack, runner=subprocess_runner, namespace="team-a")
    kinds = sorted(f"{doc['kind']}/{doc['metadata']['name']}" for doc in rendered.documents)
    assert kinds == [
        "ClusterRole/demo-baseline-team-a-epp",
        "ClusterRoleBinding/demo-baseline-team-a-epp",
        "Deployment/demo-baseline-decode",
        "Deployment/demo-baseline-epp",
        "InferencePool/demo-baseline",
        "Role/demo-baseline-epp",
        "RoleBinding/demo-baseline-epp",
        "Service/demo-baseline-epp",
        "ServiceAccount/demo-baseline-epp",
        "ServiceAccount/demo-baseline-sa",
    ]
    assert rendered.command.startswith("helm template demo-baseline charts/router --version 0.1.0")


@needs_tools
def test_the_router_metrics_rbac_is_an_administrator_part_unless_turned_off(llmrepo):
    stack = find_stack(resolve_source(str(llmrepo)), GUIDE)
    plan = make_plan(stack, Options(namespace="team-a", instance="demo"), runner=subprocess_runner)
    assert [part["document"]["kind"] for part in plan.policy.admin_parts] == ["ClusterRole", "ClusterRoleBinding"]
    [hint] = {finding.hint for finding in plan.blocking}
    assert "--set router.monitoring.prometheus.auth.enabled=false" in hint
    off = Options(namespace="team-a", instance="demo", sets=["router.monitoring.prometheus.auth.enabled=false"])
    plan = make_plan(stack, off, runner=subprocess_runner)
    assert not plan.blocking and not plan.policy.admin_parts
    epp = next(
        doc for doc in plan.documents if doc["metadata"]["name"] == "demo-baseline-epp" and doc["kind"] == "Deployment"
    )
    assert "--metrics-endpoint-auth=false" in epp["spec"]["template"]["spec"]["containers"][0]["args"]
    assert plan.summary()["choices"] == {"sets": ["router.monitoring.prometheus.auth.enabled=false"]}


@needs_tools
def test_stacks_and_render_commands_for_a_guide(llmrepo, tmp_path, capsys):
    state = ["--state-dir", str(tmp_path)]
    assert main([*state, "stacks", "demo-baseline", "--source", str(llmrepo)]) == 0
    out = capsys.readouterr().out
    assert "INFRA_PROVIDER" in out and "one of: base, ocp" in out and "HF_TOKEN               (sensitive)" in out
    assert "kustomize build guides/demo-baseline/modelserver/gpu/vllm/base" in out
    argv = [*state, "render", "demo-baseline", "--source", str(llmrepo), "-n", "team-a", "--var", "INFRA_PROVIDER=ocp"]
    assert main(argv) == 0
    captured = capsys.readouterr()
    assert "hostPath" in captured.out and "10 object(s)" in captured.err
    assert main([*state, "render", "demo-baseline", "--source", str(llmrepo), "--var", "INFRA_PROVIDER=aws"]) == 2
    overlay = "guides/demo-baseline/modelserver/gpu/vllm/base"
    assert main([*state, "render", overlay, "--source", str(llmrepo), "--var", "A=b"]) == 2


@needs_tools
def test_a_guide_stands_up_and_is_torn_down_in_one_namespace(llmrepo, tmp_path, capsys, monkeypatch):
    from .fakes import FakeCluster

    cluster = FakeCluster()
    cluster.put("team-a", {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "llm-d-hf-token"}})
    monkeypatch.setattr("lens.commands.RUNNER", cluster)
    state = ["--state-dir", str(tmp_path)]
    target = ["demo-baseline", "--source", str(llmrepo), "-n", "team-a"]
    off = ["--set", "router.monitoring.prometheus.auth.enabled=false"]
    assert main([*state, "plan", *target]) == 3  # the metrics ClusterRole needs an administrator
    assert "--set router.monitoring.prometheus.auth.enabled=false" in capsys.readouterr().out
    assert main([*state, "-o", "json", "plan", *target, *off]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["cluster"]["dryRun"] == "passed" and summary["cluster"]["objects"]["create"] == 8
    # The RoleBinding to the router's own Role is checked by permission; the dry run stores no Role.
    assert [f["object"] for f in summary["findings"] if f["code"] == "dry-run-deferred"] == [
        "RoleBinding/demo-baseline-epp"
    ]
    assert main([*state, "standup", *target, *off, "--expected-digest", summary["digest"][:16]]) == 0
    assert "Stood up demo-baseline in team-a (8 objects" in capsys.readouterr().out
    record = json.loads(cluster.get("team-a", "configmaps", "lens-instance-demo-baseline")["data"]["inventory.json"])
    assert record["stack"]["id"] == "guides/demo-baseline"
    assert record["stack"]["sets"] == ["router.monitoring.prometheus.auth.enabled=false"]
    assert main([*state, "status", "demo-baseline", "-n", "team-a"]) == 0
    assert "demo-baseline in team-a:" in capsys.readouterr().out
    assert main([*state, "teardown", "demo-baseline", "-n", "team-a", "-y"]) == 0
    assert "Removed 8 object(s) of demo-baseline" in capsys.readouterr().out
    assert cluster.names("team-a", "deployments.apps") == []
    assert cluster.get("team-a", "secrets", "llm-d-hf-token") is not None  # the user's Secret stays


def _rb_stack(tmp_path, command):
    guide_dir = tmp_path / "guides" / "rb-demo"
    guide_dir.mkdir(parents=True)
    (guide_dir / "guide.yaml").write_text(
        "name: rb-demo\n"
        "env:\n"
        "  static:\n"
        "    NAMESPACE: demo-ns\n"
        "deploy:\n"
        "  rbac:\n"
        "    - run: |\n" + indent(command, "        ") + "\n",
        encoding="utf-8",
    )
    return find_stack(Source("local", str(tmp_path), tmp_path, "local"), "guides/rb-demo")


@pytest.mark.parametrize(
    "command",
    [
        "kubectl create rolebinding fma-launcher-pod-state-writer \\\n"
        "  --role=fma-launcher-pod-state-writer --serviceaccount=${NAMESPACE}:fma-launcher \\\n"
        "  -n ${NAMESPACE} --dry-run=client -o yaml | kubectl apply -f -",
        "oc --namespace=${NAMESPACE} create rolebinding fma-launcher-pod-state-writer "
        "--role fma-launcher-pod-state-writer --serviceaccount ${NAMESPACE}:fma-launcher",
        "kubectl -n ${NAMESPACE} create rolebinding fma-launcher-pod-state-writer "
        "--role=fma-launcher-pod-state-writer --serviceaccount=${NAMESPACE}:fma-launcher -n ${NAMESPACE} "
        "--dry-run=client --output=yaml | oc --namespace=${NAMESPACE} apply --filename=- -n ${NAMESPACE}",
    ],
)
def test_create_rolebinding_is_synthesized_statically(tmp_path, command):
    rendered = render(_rb_stack(tmp_path, command), runner=None, namespace="team-a")
    assert not [f for f in rendered.findings if f.severity == "error"]
    assert len(rendered.documents) == 1
    rb = rendered.documents[0]
    assert rb == {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "fma-launcher-pod-state-writer", "namespace": "team-a"},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "fma-launcher-pod-state-writer",
        },
        "subjects": [{"kind": "ServiceAccount", "name": "fma-launcher", "namespace": "team-a"}],
    }


def test_clusterrolebinding_is_synthesized_and_skipped_as_admin_part(tmp_path):
    stack = _rb_stack(
        tmp_path,
        "kubectl create clusterrolebinding metrics-reader "
        "--clusterrole=cluster-monitoring-view "
        "--serviceaccount=team-a:keda-epp-metrics-reader "
        "--dry-run=client -o yaml | kubectl apply -f -",
    )
    rendered = render(stack, runner=None, namespace="team-a")
    [binding] = rendered.documents
    assert binding["kind"] == "ClusterRoleBinding"
    assert "namespace" not in binding["metadata"]
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "keda-epp-metrics-reader", "namespace": "team-a"}]

    plan = make_plan(
        stack,
        Options(namespace="team-a", instance="rb-demo", skip_admin_parts=True),
        runner=subprocess_runner,
    )
    assert not [item for item in plan.documents if item["kind"] == "ClusterRoleBinding"]
    assert any(
        item.code == "admin-part-skipped" and "ClusterRoleBinding/metrics-reader" in item.message
        for item in plan.findings
    )
    assert (
        main(["plan", "guides/rb-demo", "--source", str(tmp_path), "-n", "team-a", "--offline", "--skip-admin-parts"])
        == 0
    )


_CREATE = "kubectl create rolebinding demo --role=read-only"
_PREVIEW = " --dry-run=client -o yaml"


@pytest.mark.parametrize("mode", ["client", "server"])
def test_standalone_rolebinding_dry_run_is_not_rendered(tmp_path, mode):
    stack = _rb_stack(tmp_path, f"{_CREATE} --dry-run={mode} -o yaml\n{_CREATE.replace(' demo ', ' actual ')}")
    rendered = render(stack, runner=None, namespace="team-a")
    assert not rendered.findings
    assert [doc["metadata"]["name"] for doc in rendered.documents] == ["actual"]


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        (_CREATE + " | kubectl apply -f -", "expected --dry-run=client"),
        (_CREATE + " --dry-run=server -o yaml | kubectl apply -f -", "expected --dry-run=client"),
        (_CREATE + " --dry-run=client -o name | kubectl apply -f -", "expected --dry-run=client"),
        (_CREATE + _PREVIEW + " | kubectl apply -f other.yaml", "expected kubectl apply -f -"),
        (_CREATE + _PREVIEW + " | kubectl apply -f - -f other.yaml", "expected kubectl apply -f -"),
        (_CREATE + _PREVIEW + " | kubectl apply -f - -n team-b", "namespace team-b"),
        (_CREATE + _PREVIEW + " | kubectl -n team-b apply -f - -n team-a", "namespace team-b"),
        (_CREATE + _PREVIEW + " | kubectl --context staging apply -f -", "unsupported option --context"),
        (_CREATE.replace("kubectl ", "kubectl -n team-b "), "namespace team-b"),
        (_CREATE.replace("kubectl ", "kubectl -n team-b ") + " -n team-a", "namespace team-b"),
        (_CREATE.replace("kubectl ", "kubectl --context=staging "), "unsupported option --context"),
        (_CREATE + " --clusterrole=admin", "exactly one --role or --clusterrole"),
        (_CREATE + " --dry-run client", "use --dry-run=client or --dry-run=server"),
        (_CREATE + " --serviceaccount demo", "<namespace>:<name>"),
        (_CREATE + _PREVIEW + " |& kubectl apply -f -", "plain pipe"),
        ("false && " + _CREATE, "plain pipe"),
    ],
)
def test_rolebinding_commands_outside_supported_forms_are_refused(tmp_path, command, reason):
    rendered = render(_rb_stack(tmp_path, command), runner=None, namespace="team-a")
    assert not rendered.documents
    [finding] = [item for item in rendered.findings if item.code == "guide-step-not-followed"]
    assert reason in finding.message


@pytest.fixture
def multi_topology_source(tmp_path):
    guide = tmp_path / "guides" / "multi"
    (guide / "split").mkdir(parents=True)
    (guide / "nested").mkdir()
    (guide / "env.sh").write_text(
        'export WORKLOAD="${TOPOLOGY}"\nexport PROVIDER_FROM_ENV="${INFRA_PROVIDER}"\n',
        encoding="utf-8",
    )
    (guide / "guide.yaml").write_text(
        "name: multi\n"
        "env:\n"
        "  static:\n"
        "    TOPOLOGY: {default: combined, values: [combined, split]}\n"
        "    INFRA_PROVIDER: {default: base, values: [base, custom/site]}\n"
        "  source: ['${REPO_ROOT}/guides/multi/env.sh']\n"
        "deploy:\n"
        "  workloads:\n"
        "    - run: kubectl apply -f ${REPO_ROOT}/guides/multi/${WORKLOAD}.yaml\n",
        encoding="utf-8",
    )
    for name in ("combined", "split"):
        (guide / f"{name}.yaml").write_text(
            f"apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: {name}\n",
            encoding="utf-8",
        )
    return Source("local", str(tmp_path), tmp_path, "local")


def test_subdirectory_to_multi_topology_guide_requires_an_explicit_choice(multi_topology_source, capsys):
    source = multi_topology_source
    stack = find_stack(source, "guides/multi/nested")
    assert (stack.id, stack.selected_from) == ("guides/multi", "guides/multi/nested")
    for variables in (None, {"TOPOLOGY": "typo"}):
        rendered = render(stack, runner=None, variables=variables)
        assert not rendered.documents
        [finding] = rendered.findings
        assert finding.severity == "error" and finding.code == "guide-topology-required"
        assert "combined, split" in finding.hint
    direct = render(find_stack(source, "guides/multi"), runner=None)
    assert [doc["metadata"]["name"] for doc in direct.documents] == ["combined"]
    selected = render(stack, runner=None, variables={"TOPOLOGY": "split"})
    assert [doc["metadata"]["name"] for doc in selected.documents] == ["split"]
    assert any(item.code == "guide-parent-selected" and "TOPOLOGY=split" in item.message for item in selected.findings)
    inferred = render(find_stack(source, "guides/multi/split"), runner=None)
    assert [doc["metadata"]["name"] for doc in inferred.documents] == ["split"]
    from_provider = render(stack, runner=None, variables={"INFRA_PROVIDER": "split/custom/site"})
    assert [doc["metadata"]["name"] for doc in from_provider.documents] == ["split"]
    assert from_provider.variables["INFRA_PROVIDER"] == "custom/site"
    assert from_provider.variables["PROVIDER_FROM_ENV"] == "custom/site"
    assert from_provider.variables["TOPOLOGY"] == "split"
    assert [item.code for item in from_provider.findings] == ["guide-parent-selected"]
    assert (
        main(
            [
                "plan",
                "guides/multi/nested",
                "--source",
                str(source.root),
                "-n",
                "team-a",
                "--offline",
                "--var",
                "TOPOLOGY=split",
            ]
        )
        == 0
    )
    output = capsys.readouterr().out
    assert "ConfigMap/split" in output and "ConfigMap/combined" not in output
    assert "guides/multi/nested resolves to guide guides/multi with TOPOLOGY=split" in output
    assert main(["plan", "guides/multi/split", "--source", str(source.root), "-n", "team-a", "--offline"]) == 0
    assert "guides/multi/split resolves to guide guides/multi with TOPOLOGY=split" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("directory", "variables", "signals"),
    [
        ("split", {"TOPOLOGY": "combined"}, ("TOPOLOGY=combined", "guides/multi/split")),
        ("split", {"INFRA_PROVIDER": "combined/base"}, ("INFRA_PROVIDER=combined/base", "guides/multi/split")),
        (
            "nested",
            {"TOPOLOGY": "combined", "INFRA_PROVIDER": "split/base"},
            ("TOPOLOGY=combined", "INFRA_PROVIDER=split/base"),
        ),
    ],
)
def test_parent_guide_rejects_conflicting_topology_selectors(multi_topology_source, directory, variables, signals):
    stack = find_stack(multi_topology_source, f"guides/multi/{directory}")
    rendered = render(stack, runner=None, variables=variables)
    assert not rendered.documents
    [finding] = rendered.findings
    assert (finding.severity, finding.code) == ("error", "guide-topology-conflict")
    assert all(signal in finding.message for signal in signals)


def test_parent_guide_accepts_agreeing_topology_selectors(multi_topology_source):
    stack = find_stack(multi_topology_source, "guides/multi/split")
    rendered = render(stack, runner=None, variables={"TOPOLOGY": "split", "INFRA_PROVIDER": "split/custom/site"})
    assert [doc["metadata"]["name"] for doc in rendered.documents] == ["split"]
    assert [item.code for item in rendered.findings] == ["guide-parent-selected"]


def test_parent_guide_rejects_provider_prefix_without_a_provider(multi_topology_source):
    stack = find_stack(multi_topology_source, "guides/multi/nested")
    rendered = render(stack, runner=None, variables={"INFRA_PROVIDER": "split/"})
    assert not rendered.documents
    assert [item.code for item in rendered.findings] == ["guide-provider-required"]


def test_parent_guide_rejects_topology_changed_by_its_environment(multi_topology_source):
    stack = find_stack(multi_topology_source, "guides/multi/split")
    with (stack.path / "env.sh").open("a", encoding="utf-8") as script:
        script.write("export TOPOLOGY=combined\n")
    rendered = render(stack, runner=None)
    assert not rendered.documents
    [finding] = rendered.findings
    assert finding.code == "guide-topology-conflict"
    assert "changed TOPOLOGY from 'split' to 'combined'" in finding.message


def test_undeclared_optional_caller_variables_are_ignored(llmrepo):
    result = followed(llmrepo, VARIANT="cpu", CONNECTOR="nixl", MODEL="Qwen/Qwen3-0.6B")
    assert not [finding for finding in result.findings if finding.severity == "error"]
    assert "VARIANT" not in result.variables


def test_connector_combines_with_infra_provider_when_undeclared(tmp_path):
    guide_dir = tmp_path / "guides/pd"
    (guide_dir / "nixl/base").mkdir(parents=True)
    (guide_dir / "nixl/base/deploy.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: pd-cfg\n",
        encoding="utf-8",
    )
    (guide_dir / "guide.yaml").write_text(
        """
env:
  static:
    INFRA_PROVIDER:
      default: base
      values: [base, nixl/base]
deploy:
  workloads:
    - run: kubectl apply -n "${NAMESPACE}" -f "${REPO_ROOT}/guides/pd/${INFRA_PROVIDER}/deploy.yaml"
""",
        encoding="utf-8",
    )
    stack = find_stack(Source("local", str(tmp_path), tmp_path, "local"), "guides/pd")
    rendered = render(stack, runner=None, variables={"INFRA_PROVIDER": "base", "CONNECTOR": "nixl"})
    assert not [finding for finding in rendered.findings if finding.severity == "error"]
    assert [doc["metadata"]["name"] for doc in rendered.documents] == ["pd-cfg"]
