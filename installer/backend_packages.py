"""Stage independent wheel projects for a fresh backend environment.

Run "python installer/backend_packages.py NEW_DIRECTORY" from a reviewed
source tree, then build each staged project with the pinned build environment.
Run "python installer/backend_packages.py --verify-wheels WHEEL_DIRECTORY"
in the same pinned build environment. For host packaging, run
"python installer/backend_packages.py WHEEL_DIRECTORY --stage-runtime NEW_DIRECTORY"
with optional --with-runtime mihomo and/or --with-runtime xray. The exported
working directory supplies the host boot helper and the exact code manifest.
Keep dependencies in a fresh .venv, separate from the application payload.
Never overlay the bundled wheel. Roll back by selecting the previous complete
environment. This build helper has no installer, database or service actions.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
import csv
import io
import email.parser
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import stat
import tempfile
import tomllib
import zipfile

BACKEND = Path(__file__).resolve().parents[1] / "backend"
# Loaded by file as this module is also used via runpy without installer on sys.path.
_spec = importlib.util.spec_from_file_location("fwrouter_package_lifecycle",
                                             Path(__file__).with_name("controlled_backend_lifecycle.py"))
if _spec is None or _spec.loader is None:
    raise RuntimeError("Missing backend export contract")
lifecycle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lifecycle)
IMPLEMENTATIONS = lifecycle.ADAPTER_FILES
PACKAGE = Path("fwrouter_api")
MAINTENANCE = Path("fwrouter_api_maintenance.py")
BOOTSTRAP = Path("scripts/bootstrap-state.sh")
ADAPTERS = PACKAGE / "adapters"


def stage_projects(destination: Path, *, backend: Path = BACKEND) -> str:
    """Make disjoint, revision-bound payloads. Refuse an existing target."""
    version, _ = _stage_projects(destination, backend)
    return version


def _stage_projects(destination: Path, backend: Path) -> tuple[str, bytes]:
    if destination.resolve().is_relative_to(backend.resolve()):
        raise ValueError("Build outside the backend source")
    payload = lifecycle._split_payload(backend, tuple(IMPLEMENTATIONS))
    del payload[Path(lifecycle.COMPONENT_FILE)]
    original = payload.pop(Path("pyproject.toml"))
    project = original.decode("utf-8")
    readme = (backend / "README.md").read_bytes()
    metadata = tomllib.loads(project)
    base = metadata["project"]["version"]
    if (metadata["project"]["name"] != "fwrouter-api" or not re.fullmatch(r"[0-9]+(?:[.][0-9]+)*", base)
            or metadata["build-system"]["build-backend"] != "hatchling.build"):
        raise ValueError("Unsupported backend project metadata")
    digests = {path.as_posix(): hashlib.sha256(data).hexdigest() for path, data in payload.items()}
    digests["pyproject.toml"] = hashlib.sha256(project.encode()).hexdigest()
    digests["README.md"] = hashlib.sha256(readme).hexdigest()
    revision = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()
    version = f"{base}+split.{revision}"
    project, count = re.subn(r'^version = "[^"]+"$', f'version = "{version}"', project, flags=re.MULTILINE)
    if count != 1 or tomllib.loads(project)["project"]["version"] != version:
        raise ValueError("Cannot pin the Core project version")
    # The host service acquires the maintenance lease through python -m.
    # A standalone Core environment must not depend on the source checkout.
    project += (
        '\n[tool.hatch.build.targets.wheel.force-include]\n'
        f'"{MAINTENANCE}" = "{MAINTENANCE}"\n'
    )
    destination.mkdir(mode=0o700)
    for name, filename in IMPLEMENTATIONS.items():
        relative = ADAPTERS / filename
        target = destination / name / relative
        target.parent.mkdir(parents=True)
        target.write_bytes(payload.pop(relative))
        (destination / name / "pyproject.toml").write_text(
            f'[project]\nname = "fwrouter-managed-{name}"\nversion = "{version}"\n'
            f'requires-python = ">=3.11"\ndependencies = ["fwrouter-api=={version}"]\n'
            '[build-system]\nrequires = ["hatchling>=1.25.0"]\nbuild-backend = "hatchling.build"\n'
            '[tool.hatch.build.targets.wheel]\npackages = ["fwrouter_api"]\n', encoding="utf-8",
        )
    core = destination / "core"
    core.mkdir()
    (core / "pyproject.toml").write_text(project, encoding="utf-8")
    (core / "README.md").write_bytes(readme)
    for path, data in payload.items():
        target = core / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return version, original


def _verify_wheel(wheel: Path, staged: Path, version: str) -> str:
    """Compare the installable payload to independently staged source, without importing it."""
    project = tomllib.loads((staged / "pyproject.toml").read_text())["project"]
    name = project["name"]
    dist = name.replace("-", "_")
    if wheel.is_symlink() or not wheel.is_file() or wheel.name != f"{dist}-{version}-py3-none-any.whl":
        raise ValueError("Unexpected wheel identity")
    expected = {
        file.relative_to(staged).as_posix(): file
        for file in (staged / PACKAGE).rglob("*") if file.is_file()
    }
    if name == "fwrouter-api":
        expected[MAINTENANCE.name] = staged / MAINTENANCE
    prefix = f"{dist}-{version}.dist-info/"
    metadata_files = {"METADATA", "WHEEL", "RECORD"}
    if name == "fwrouter-api":
        metadata_files.add("entry_points.txt")
    with wheel.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            members = archive.infolist()
            if sorted(item.filename for item in members) != sorted(
                [*expected, *(prefix + key for key in metadata_files)]
            ):
                raise ValueError("Unexpected or missing wheel member")
            expected_record = {prefix + "RECORD": ("", "")}
            for item in members:
                kind = stat.S_IFMT(item.external_attr >> 16)
                if kind not in {0, stat.S_IFREG}:
                    raise ValueError("Non-regular wheel member")
                source = expected.get(item.filename)
                if source is not None and item.file_size != source.stat().st_size:
                    raise ValueError("Unexpected wheel payload size")
                if source is None and item.file_size > 1024 * 1024:
                    raise ValueError("Unexpected wheel metadata size")
                data = archive.read(item)
                if source is not None and data != source.read_bytes():
                    raise ValueError("Wheel payload differs from the reviewed source")
                if item.filename != prefix + "RECORD":
                    encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                    expected_record[item.filename] = ("sha256=" + encoded, str(len(data)))
            # The uninstall inventory must never name files owned by another
            # component, even if the archive payload itself is disjoint.
            rows = csv.reader(io.StringIO(archive.read(prefix + "RECORD").decode("utf-8")), strict=True)
            for relative, checksum, size in rows:
                if expected_record.pop(relative, None) != (checksum, size):
                    raise ValueError("Foreign or stale wheel record")
            if expected_record:
                raise ValueError("Incomplete wheel record")
            tags = email.parser.BytesParser().parsebytes(archive.read(prefix + "WHEEL"))
            if (tags.get_all("Wheel-Version") != ["1.0"] or tags.get_all("Tag") != ["py3-none-any"]
                    or tags.get_all("Root-Is-Purelib") != ["true"]):
                raise ValueError("Unsupported wheel layout")
            metadata = email.parser.BytesParser().parsebytes(archive.read(prefix + "METADATA"))
            if metadata.get_all("Name") != [name] or metadata.get_all("Version") != [version]:
                raise ValueError("Incompatible wheel metadata")
            from packaging.requirements import Requirement
            from packaging.specifiers import SpecifierSet

            if (len(metadata.get_all("Requires-Python", [])) != 1
                    or SpecifierSet(metadata["Requires-Python"]) != SpecifierSet(project["requires-python"])):
                raise ValueError("Incompatible Python version policy")
            dependencies = list(project["dependencies"])
            extras = project.get("optional-dependencies", {})
            for extra, requirements in extras.items():
                dependencies.extend(f'{item}; extra == "{extra}"' for item in requirements)
            # Build backends can normalize names (e.g. PyYAML -> pyyaml).
            # Compare PEP 508 requirements and keep duplicate counts.
            if (sorted(metadata.get_all("Provides-Extra", [])) != sorted(extras)
                    or Counter(Requirement(item) for item in metadata.get_all("Requires-Dist", []))
                    != Counter(Requirement(item) for item in dependencies)):
                raise ValueError("Wheel dependencies differ from the reviewed project")
            if name == "fwrouter-api":
                import configparser

                entries = configparser.ConfigParser(interpolation=None)
                entries.optionxform = str
                entries.read_string(archive.read(prefix + "entry_points.txt").decode("utf-8"))
                if (entries.sections() != ["console_scripts"] or entries.defaults()
                        or dict(entries["console_scripts"]) != project["scripts"]):
                    raise ValueError("Core entry points differ from the reviewed project")
    return digest


def _verify_set(directory: Path, stage: Path, version: str) -> dict[str, str]:
    if not directory.is_dir() or directory.is_symlink():
        raise ValueError("Expected a wheel directory")
    projects = {"fwrouter_api": "core", **{
        "fwrouter_managed_" + name: name for name in IMPLEMENTATIONS
    }}
    result = {}
    for wheel in sorted(directory.iterdir()):
        component = projects.get(wheel.name.partition("-")[0])
        if component is None or component in result:
            raise ValueError("Unexpected or duplicate component")
        result[component] = _verify_wheel(wheel, stage / component, version)
    if "core" not in result:
        raise ValueError("Core wheel required")
    return result


def verify_wheels(directory: Path, *, backend: Path = BACKEND) -> dict[str, str]:
    """Accept a fresh Core plus the requested subset of matching managed wheels."""
    with tempfile.TemporaryDirectory(prefix="fwrouter-verify-") as work:
        stage = Path(work) / "projects"
        version = stage_projects(stage, backend=backend)
        return _verify_set(directory, stage, version)


def stage_runtime(directory: Path, destination: Path, *, runtimes: tuple[str, ...] = (),
                  backend: Path = BACKEND) -> dict[str, object]:
    """Build the host application tree used by -m, boot preflight and native proof.

    The dependency venv is provisioned separately. Never overlay a running
    installation or infer requested runtime owners from files left in dist/.
    """
    if __package__:
        from . import component_bundle
    else:
        import component_bundle

    if len(set(runtimes)) != len(runtimes) or set(runtimes) - IMPLEMENTATIONS.keys():
        raise ValueError("Unknown or duplicate managed runtime")
    destination = destination.absolute()
    component_bundle.validate_destination(destination)
    if any(destination.is_relative_to(path.resolve()) for path in (backend, directory, lifecycle.TARGET_BACKEND)):
        raise ValueError("Use a new offline destination outside the source, wheels and installed backend")
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".fwrouter-runtime-") as work:
        stage = Path(work) / "projects"
        version, original = _stage_projects(stage, backend)
        wheels = _verify_set(directory, stage, version)
        selected = ("core", *sorted(runtimes))
        if not set(selected).issubset(wheels):
            raise ValueError("Requested runtime wheel is missing")

        # _verify_wheel has compared every member to this private snapshot.
        # Move those same bytes, never reopen a wheel or the source after verification.
        root = Path(work) / "runtime"
        root.mkdir(mode=0o700)
        for relative in (PACKAGE, MAINTENANCE, BOOTSTRAP.parent):
            (stage / "core" / relative).rename(root / relative)
        for name in runtimes:
            relative = ADAPTERS / IMPLEMENTATIONS[name]
            (stage / name / relative).rename(root / relative)
        (root / "pyproject.toml").write_bytes(original)
        (root / lifecycle.COMPONENT_FILE).write_bytes(lifecycle._component_record(runtimes))
        (root / BOOTSTRAP).chmod(0o755)
        manifest = lifecycle._backend_manifest(root)
        digest = lifecycle._manifest_digest(manifest)
        component_bundle.finish_bundle(root, destination)
        return {
            "version": version,
            "backend_manifest_sha256": digest,
            "wheels": {name: wheels[name] for name in selected},
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--verify-wheels", action="store_true", help="Check a directory containing only split wheels.")
    action.add_argument("--stage-runtime", type=Path, metavar="NEW_DIRECTORY",
                        help="Verify wheels and assemble a fresh offline host tree. Defaults to Core only.")
    parser.add_argument("--with-runtime", action="append", choices=sorted(IMPLEMENTATIONS), default=[],
                        help="Include one managed runtime in the new host tree. Repeat for both.")
    args = parser.parse_args()
    if args.with_runtime and not args.stage_runtime:
        parser.error("--with-runtime requires --stage-runtime")
    if args.stage_runtime:
        print(json.dumps(stage_runtime(args.directory, args.stage_runtime, runtimes=tuple(args.with_runtime)),
                         sort_keys=True))
    elif args.verify_wheels:
        print(json.dumps(verify_wheels(args.directory), sort_keys=True))
    else:
        print(stage_projects(args.directory))
