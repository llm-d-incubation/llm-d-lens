"""Install and verify a pinned BLIS runtime before the backend starts."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from llm_d_lens.infrastructure.storage.paths import storage_path

from ..models import Problem
from . import service

SOURCE_REPOSITORY = "https://github.com/inference-sim/inference-sim.git"


def installation_root() -> Path:
    return storage_path("cache", "estimate-tools", "managed-blis-762f1605")


def installed_profile(root: Path | None = None) -> service.RuntimeProfile | None:
    root = root or installation_root()
    if not root.exists():
        return None
    if root.is_symlink() or any(parent.is_symlink() for parent in root.parents):
        raise ValueError("Managed BLIS installation must not traverse symlinks")
    record = root / "installation.json"
    if record.is_symlink():
        raise ValueError("Managed BLIS installation record must be a regular file")
    try:
        manifest = json.loads(record.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("Managed BLIS installation record must be an object")
        if manifest.get("schema_version") == "blis-installation.source.v1":
            raise ValueError(
                "Managed BLIS source installations are unsupported; use a new cache root and locked artifacts"
            )
        build = manifest.get("schema_version") == "blis-installation.source.v3"
        binary, inputs = root / "blis", root / "inputs"
        if build:
            digest = manifest.get("binary_digest")
            result_digest = manifest.get("result_digest")
            revision = manifest.get("source_revision")
            engine_version = manifest.get("engine_version")
            revisions = manifest.get("revisions")
            if not all(
                isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in (digest, result_digest)
            ):
                raise ValueError("Managed BLIS installation record differs from its lock")
            if (
                not isinstance(revision, str)
                or not re.fullmatch(r"[a-f0-9]{40}", revision)
                or not isinstance(engine_version, str)
                or not engine_version
                or not isinstance(revisions, dict)
                or set(revisions) != {"simulator", "substrate", "engine_module", "router", "llm_d", "vllm"}
                or not all(isinstance(value, str) and value for value in revisions.values())
            ):
                raise ValueError("Managed BLIS installation record has invalid source metadata")
            profile = service.managed_source_profile(
                binary=binary,
                inputs=inputs,
                binary_digest=digest,
                revision=revision,
                engine_version=engine_version,
                revisions=revisions,
            ).model_copy(update={"result_digest": result_digest, "kernel_construction": "confirmed"})
        else:
            profile = service.provisioned_profile(binary=binary, inputs=inputs)
        if manifest != _installation_record(profile, revision=revision if build else None):
            raise ValueError("Managed BLIS installation record differs from its lock")
    except (OSError, TypeError, json.JSONDecodeError) as error:
        raise ValueError("Managed BLIS installation record is unreadable or invalid") from error
    return profile


async def install_runtime(binary: Path, inputs: Path, *, root: Path | None = None) -> service.RuntimeProfile:
    source = service.provisioned_profile(binary=binary.expanduser().absolute(), inputs=inputs.expanduser().absolute())
    return await _install_profile(source, root)


async def install_from_source(source_ref: str = "main") -> service.RuntimeProfile:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", source_ref):
        raise ValueError("Enter a branch name or a full 40-character commit SHA")
    root = installation_root()
    if root.exists() or root.is_symlink():
        raise ValueError("Managed BLIS is already installed; use check or select a new cache root")
    with TemporaryDirectory(prefix="lens-blis-build-") as temporary:
        profile, revision = await asyncio.to_thread(_build_source, Path(temporary), source_ref)
        return await _install_profile(profile, root, revision=revision)


def _build_source(work: Path, source_ref: str) -> tuple[service.RuntimeProfile, str]:
    git, go = shutil.which("git"), shutil.which("go")
    if os.name != "posix" or not git or not go:
        raise ValueError("BLIS source installation requires POSIX, Git, and Go 1.27.2 or newer")
    environment = {
        **os.environ,
        "GOTOOLCHAIN": "local",
        "GOENV": "off",
        "GOWORK": "off",
        "GOFLAGS": "",
        "GIT_TERMINAL_PROMPT": "0",
    }
    source = work / "source"
    source.mkdir()

    def run(command: list[str], timeout: int = 120) -> str:
        try:
            return subprocess.run(
                command,
                cwd=source,
                env=environment,
                timeout=timeout,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            ).stdout.strip()
        except subprocess.CalledProcessError as error:
            raise ValueError(f"BLIS source installation: {Path(command[0]).name} {command[1]} failed") from error
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"BLIS source installation: {Path(command[0]).name} {command[1]} timed out") from error

    version = run([go, "env", "GOVERSION"])
    match = re.fullmatch(r"go(\d+)\.(\d+)\.(\d+)", version)
    if not match or tuple(map(int, match.groups())) < (1, 27, 2):
        raise ValueError(f"BLIS source installation requires Go 1.27.2 or newer (found {version})")
    run([git, "init", "--quiet"])
    target = service.MANAGED_SOURCE_REVISION if source_ref == "main" else source_ref
    if not re.fullmatch(r"[a-fA-F0-9]{40}", target):
        branch = f"refs/heads/{target}"
        run([git, "check-ref-format", branch])
        target = branch
    else:
        target = target.lower()
    checkout = "FETCH_HEAD"
    if not target.startswith("refs/heads/") and target != service.MANAGED_SOURCE_REVISION:
        run([git, "fetch", "--no-tags", SOURCE_REPOSITORY, "+refs/heads/*:refs/remotes/upstream/*"], timeout=300)
        if not run([git, "for-each-ref", "--format=%(refname)", f"--contains={target}", "refs/remotes/upstream/"]):
            raise ValueError("BLIS commit must be reachable from an official upstream branch")
        checkout = target
    else:
        run([git, "fetch", "--no-tags", "--depth=1", SOURCE_REPOSITORY, target])
    run([git, "checkout", "--quiet", "--detach", checkout])
    revision = run([git, "rev-parse", "HEAD"])
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or (not target.startswith("refs/heads/") and revision != target):
        raise ValueError("Downloaded BLIS revision does not match the pinned source")
    binary, inputs = work / "blis", work / "inputs"
    run([go, "build", "-mod=readonly", "-buildvcs=true", "-o", str(binary), "."], timeout=900)
    for directory, entries in (
        ("catalog", ("models", "hardware", "networks", "routers", "devices", "workloads")),
        ("registry", ("coefficients", "inputs", "acceptance", "routing")),
    ):
        for entry in entries:
            relative = Path(directory) / entry
            source_dir = source / "substrate" / relative
            if not source_dir.is_dir():
                raise ValueError(f"BLIS source does not include expected substrate directory: {relative}")
            shutil.copytree(source_dir, inputs / relative, symlinks=True)
    try:
        build_info = json.loads(run([go, "version", "-m", "-json", str(binary)]))
        settings = {setting["Key"]: setting.get("Value") for setting in build_info["Settings"]}
        if settings.get("vcs.revision") != revision or settings.get("vcs.modified") != "false":
            raise ValueError("BLIS binary does not match the checked-out source revision")
        version = json.loads(run([str(binary), "version", "--json"]))
        engine = next(engine for engine in version["engines"] if engine["kind"] == "vllm")
        revisions = {
            "simulator": version["inference_sim"],
            "substrate": version["substrate"],
            "engine_module": version["inference_sim"],
            "router": version["llm_d"]["router_fork"],
            "llm_d": version["llm_d"]["commit"],
            "vllm": engine["commit"],
        }
        profile = service.managed_source_profile(
            binary=binary,
            inputs=inputs,
            binary_digest=service.file_digest(binary),
            revision=revision,
            engine_version=engine["version"],
            revisions=revisions,
        )
    except (KeyError, TypeError, AttributeError, StopIteration, json.JSONDecodeError) as error:
        raise ValueError("BLIS source does not report supported version metadata") from error
    return profile, revision


def _installation_record(profile: service.RuntimeProfile, *, revision: str | None = None) -> dict:
    record = {
        "schema_version": "blis-installation.v1",
        "profile_id": profile.id,
        "binary_digest": profile.binary_digest,
        "inputs_digest": profile.inputs_digest,
        "execution_verified": True,
    }
    if revision:
        record.update(
            schema_version="blis-installation.source.v3",
            source_revision=revision,
            result_digest=profile.result_digest,
            engine_version=profile.verified_request.configuration.engine_version,
            revisions=profile.revisions,
            catalog_digest=profile.catalog_digest,
            registry_digest=profile.registry_digest,
        )
    return record


async def _install_profile(
    source: service.RuntimeProfile, root: Path | None, *, revision: str | None = None
) -> service.RuntimeProfile:
    if os.name != "posix":
        raise ValueError("Managed BLIS execution requires POSIX process groups")
    root = (root or installation_root()).expanduser().absolute()
    if root.exists() or root.is_symlink():
        raise ValueError("Installation already exists; use check or select a new cache root")
    if any(parent.is_symlink() for parent in root.parents):
        raise ValueError("Installation must not traverse symlinks")
    available = service.availability(source)
    if not available.available:
        raise ValueError(available.reason.code if available.reason else "runtime_unavailable")
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".blis-install-", dir=root.parent) as temporary:
        staging = Path(temporary) / "runtime"
        staging.mkdir(mode=0o700)
        shutil.copyfile(source.binary, staging / "blis")
        (staging / "blis").chmod(0o700)
        shutil.copytree(source.inputs, staging / "inputs")
        profile = source.model_copy(update={"binary": staging / "blis", "inputs": staging / "inputs"})
        directory = Path(temporary) / "verification"
        execution = await service._execute_bundle(profile.verified_request, profile, directory, asyncio.Event())
        if isinstance(execution, Problem):
            raise ValueError(f"BLIS installation verification failed: {execution.code}")
        evaluation = service._parse_result(
            profile.verified_request,
            profile,
            directory,
            (directory / "stdout.log").read_bytes(),
            returncode=execution.returncode,
            execution_status=execution.status,
            output_truncated=execution.output_truncated,
        )
        if evaluation.status != "succeeded" or evaluation.constraint_assessment != "satisfied":
            code = evaluation.error.code if evaluation.error else evaluation.constraint_assessment
            raise ValueError(f"BLIS installation verification failed: {code}")
        if revision:
            profile.result_digest = service.file_digest(directory / "stdout.log")
        manifest = _installation_record(profile, revision=revision)
        (staging / "installation.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if root.exists() or root.is_symlink():
            raise ValueError("Installation destination was created during verification")
        staging.rename(root)
    profile = installed_profile(root)
    assert profile is not None
    return profile


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    install = commands.add_parser("install", help="Copy locked artifacts after a real baseline verification")
    install.add_argument("--binary", type=Path, required=True)
    install.add_argument("--inputs", type=Path, required=True)
    download = commands.add_parser("download", help="Fetch, build and install official BLIS source")
    download.add_argument("--ref", default="main", help="Branch or full commit SHA; main uses the validated snapshot")
    commands.add_parser("check", help="Check the installed runtime record and locked artifacts")
    arguments = parser.parse_args()
    try:
        if arguments.command == "install":
            profile = asyncio.run(install_runtime(arguments.binary, arguments.inputs))
        elif arguments.command == "download":
            profile = asyncio.run(install_from_source(arguments.ref))
        else:
            profile = installed_profile()
        support = service.availability(profile)
        print(support.model_dump_json(indent=2))
        return 0 if support.available else 1
    except (OSError, ValueError) as error:
        parser.exit(1, f"BLIS provisioning failed: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
