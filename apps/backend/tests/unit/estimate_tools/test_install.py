"""Provisioning is explicit, locked, verified and separate from request handling."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from llm_d_lens.estimate_tools import service
from llm_d_lens.estimate_tools.blis import install


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["main", "branch", "commit", "foreign_commit", "old_go", "wrong_revision", "url", "missing_substrate"],
)
async def test_managed_install_builds_only_the_pinned_source(monkeypatch, tmp_path, case):
    selected_revision = "a" * 40 if case in {"commit", "foreign_commit"} else install.service.MANAGED_SOURCE_REVISION
    source_ref = {
        "branch": "release/test",
        "commit": selected_revision,
        "foreign_commit": selected_revision,
        "url": "https://example.test/repo",
    }.get(case, "main")
    root = tmp_path / "managed"
    monkeypatch.setattr(install, "installation_root", lambda: root)
    monkeypatch.setattr(install.shutil, "which", lambda name: name)
    commands = []

    def run(command, *, cwd, **_options):
        commands.append(command)
        match command[:2]:
            case ["go", "env"]:
                return SimpleNamespace(stdout="go1.22.2" if case == "old_go" else "go1.27.2")
            case ["go", "version"]:
                return SimpleNamespace(
                    stdout=json.dumps(
                        {
                            "Settings": [
                                {"Key": "vcs.revision", "Value": selected_revision},
                                {"Key": "vcs.modified", "Value": "false"},
                            ]
                        }
                    )
                )
            case ["git", "for-each-ref"]:
                return SimpleNamespace(stdout="" if case == "foreign_commit" else "refs/remotes/upstream/main")
            case ["git", "rev-parse"]:
                return SimpleNamespace(stdout="unexpected" if case == "wrong_revision" else selected_revision)
            case ["go", "build"]:
                binary = cwd.parent / "blis"
                binary.write_bytes(b"locally built binary")
                if case != "missing_substrate":
                    for name in (
                        "catalog/models",
                        "catalog/hardware",
                        "catalog/networks",
                        "catalog/routers",
                        "catalog/devices",
                        "catalog/workloads",
                        "registry/coefficients",
                        "registry/inputs",
                        "registry/acceptance",
                        "registry/routing",
                    ):
                        (cwd / "substrate" / name).mkdir(parents=True)
            case [binary, "version"] if binary.endswith("/blis"):
                return SimpleNamespace(
                    stdout=json.dumps(
                        {
                            "inference_sim": "revision",
                            "substrate": "revision",
                            "llm_d": {"router_fork": "fork", "commit": "llm-d"},
                            "engines": [{"kind": "vllm", "version": "test", "commit": "vllm"}],
                        }
                    )
                )
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(install.subprocess, "run", run)

    async def verify(profile, destination, *, revision):
        assert revision == selected_revision and destination == root
        assert profile.binary_digest == install.service.file_digest(profile.binary)
        assert (profile.inputs / "catalog/models").is_dir()
        return profile

    installer = AsyncMock(side_effect=verify)
    monkeypatch.setattr(install, "_install_profile", installer)
    if case in {"main", "branch", "commit"}:
        profile = await install.install_from_source(source_ref)
        assert profile.native_result_version == 4
        if case == "commit":
            assert ["git", "checkout", "--quiet", "--detach", selected_revision] in commands
        else:
            target = "refs/heads/release/test" if case == "branch" else selected_revision
            assert ["git", "fetch", "--no-tags", "--depth=1", install.SOURCE_REPOSITORY, target] in commands
        installer.assert_awaited_once()
    else:
        with pytest.raises(
            ValueError,
            match="requires Go|pinned source|Enter a branch|official upstream branch|expected substrate directory",
        ):
            await install.install_from_source(source_ref)
        if case != "missing_substrate":
            assert not any(command[:2] == ["go", "build"] for command in commands)
        installer.assert_not_awaited()


def test_managed_source_record_preserves_the_built_binary_digest(tmp_path):
    revision = install.service.MANAGED_SOURCE_REVISION
    inputs = tmp_path / "inputs"
    for name in ("catalog", "registry"):
        (inputs / name).mkdir(parents=True)
    profile = install.service.managed_source_profile(
        binary=tmp_path / "blis",
        inputs=inputs,
        binary_digest="a" * 64,
        revision=revision,
        engine_version="test",
        revisions=dict.fromkeys(("simulator", "substrate", "engine_module", "router", "llm_d", "vllm"), "test"),
    )
    profile.result_digest = "b" * 64
    profile.kernel_construction = "confirmed"
    record = install._installation_record(profile, revision=revision)
    manifest = tmp_path / "installation.json"
    manifest.write_text(json.dumps(record))
    assert install.installed_profile(tmp_path) == profile
    manifest.write_text(json.dumps({**record, "source_revision": "unexpected"}))
    with pytest.raises(ValueError, match="invalid source metadata"):
        install.installed_profile(tmp_path)


def test_missing_installation_is_not_provisioned(tmp_path):
    assert install.installed_profile(tmp_path / "absent") is None
    assert not list(tmp_path.iterdir())


def test_legacy_source_installation_is_rejected_without_overwriting(tmp_path):
    record = tmp_path / "installation.json"
    manifest = {"schema_version": "blis-installation.source.v1"}
    record.write_text(json.dumps(manifest))

    with pytest.raises(ValueError, match="source installations are unsupported"):
        install.installed_profile(tmp_path)
    assert json.loads(record.read_text()) == manifest


@pytest.mark.asyncio
async def test_existing_destination_is_never_overwritten(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    marker = root / "keep"
    marker.write_text("existing")
    with pytest.raises(ValueError, match="already exists"):
        await install.install_runtime(tmp_path / "binary", tmp_path / "inputs", root=root)
    assert marker.read_text() == "existing"


@pytest.mark.asyncio
async def test_mismatched_runtime_is_not_installed(tmp_path):
    binary = tmp_path / "blis"
    binary.write_text("not the pinned runtime")
    binary.chmod(0o700)
    with pytest.raises(ValueError, match="binary_digest_mismatch"):
        await install.install_runtime(binary, tmp_path / "inputs", root=tmp_path / "runtime")
    assert not (tmp_path / "runtime").exists()


def test_complete_inputs_keep_baseline_binary_lock(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    binary = tmp_path / "blis"
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    monkeypatch.setattr(
        blis, "tree_digest", lambda _path: "98cf41670c054d2c98a666381dd57826862ea64a7e8e2dd611e34af9fbce2fd1"
    )
    binary.write_text("unlocked binary")
    binary.chmod(0o700)

    profile = blis.provisioned_profile(binary=binary, inputs=inputs)

    assert profile == blis.baseline_profile(binary=binary, inputs=inputs, complete_catalog=True)
    assert profile.disagg_enabled is False
    assert profile.explicit_placement_enabled is False
    assert profile.cpu_offload_enabled is False
    assert blis.availability(profile).reason.code == "binary_digest_mismatch"


def test_invalid_installation_record_fails_closed(tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    (root / "installation.json").write_text('{"execution_verified": true}')
    with pytest.raises(ValueError, match="differs from its lock"):
        install.installed_profile(root)


def test_invalid_optional_install_does_not_block_aisimulate(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("LENS_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("LENS_BLIS_BINARY", raising=False)
    monkeypatch.delenv("LENS_BLIS_INPUTS", raising=False)
    monkeypatch.setattr(service, "_default", None)
    root = install.installation_root()
    root.mkdir(parents=True)
    (root / "installation.json").write_text("invalid")
    assert service.default_estimator().profiles == ()
    assert "Ignoring invalid optional managed BLIS" in caplog.text


def test_default_estimator_uses_managed_profile_unchanged(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    inputs = tmp_path / "inputs"
    binary = tmp_path / "blis"
    profile = blis.baseline_profile(binary=binary, inputs=inputs, complete_catalog=True)
    monkeypatch.setenv("LENS_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("LENS_BLIS_BINARY", raising=False)
    monkeypatch.delenv("LENS_BLIS_INPUTS", raising=False)
    monkeypatch.setattr(install, "installed_profile", lambda: profile)
    monkeypatch.setattr(service, "_default", None)

    estimator = service.default_estimator()

    assert estimator.profiles == (profile,)
    assert estimator.profiles[0].binary == binary
    assert estimator.profiles[0].cpu_offload_enabled is False


def test_default_estimator_accepts_operator_binary_without_package_digest(monkeypatch, tmp_path):
    from llm_d_lens.estimate_tools.blis import service as blis

    binary = tmp_path / "blis"
    binary.write_text("operator build")
    binary.chmod(0o700)
    inputs = tmp_path / "inputs"
    inputs.mkdir()
    baseline = blis.baseline_profile(binary=binary, inputs=inputs)
    digests = {
        inputs: baseline.inputs_digest,
        inputs / "catalog": baseline.catalog_digest,
        inputs / "registry": baseline.registry_digest,
    }
    monkeypatch.setattr(blis, "tree_digest", digests.__getitem__)
    monkeypatch.setenv("LENS_BLIS_BINARY", str(binary))
    monkeypatch.setenv("LENS_BLIS_INPUTS", str(inputs))
    monkeypatch.setattr(service, "_default", None)

    (profile,) = service.default_estimator().profiles

    assert profile.operator_configured
    assert profile.binary_digest == blis.file_digest(binary) != baseline.binary_digest
    assert profile.result_digest is None
    assert "inference-sim" not in profile.revisions
    assert blis.availability(profile).available
    support = blis.support(profile.verified_request, (profile,))
    assert not support.execution_confirmed
    assert any(cap.operation == "native_exact" and cap.enabled for cap in support.capabilities)
    assert blis.availability(baseline).reason.code == "binary_digest_mismatch"
    binary.write_text("replaced after configuration")
    assert blis.availability(profile).reason.code == "binary_digest_mismatch"


@pytest.mark.parametrize(("override", "enabled"), [(None, True), ("0", False)])
def test_default_estimator_configures_v4_capabilities(monkeypatch, tmp_path, override, enabled):
    from llm_d_lens.estimate_tools.blis import service as blis

    binary = tmp_path / "blis"
    binary.write_text("operator v4 build")
    inputs = tmp_path / "inputs"
    (inputs / "catalog").mkdir(parents=True)
    (inputs / "registry").mkdir()
    monkeypatch.setenv("LENS_BLIS_BINARY", str(binary))
    monkeypatch.setenv("LENS_BLIS_INPUTS", str(inputs))
    monkeypatch.setenv("LENS_BLIS_INPUTS_SHA256", blis.tree_digest(inputs))
    monkeypatch.setenv("LENS_BLIS_V4_ENGINE_VERSION", "v4-test")
    if override is None:
        monkeypatch.delenv("LENS_BLIS_V4_VALIDATE_PD", raising=False)
    else:
        monkeypatch.setenv("LENS_BLIS_V4_VALIDATE_PD", override)
    monkeypatch.setattr(service, "_default", None)

    (profile,) = service.default_estimator().profiles

    assert profile.native_result_version == 4
    assert profile.catalog_execution is enabled
    assert profile.disagg_enabled is enabled
    assert profile.explicit_placement_enabled is enabled
