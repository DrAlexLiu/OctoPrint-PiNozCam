#!/usr/bin/env python3
"""Build one accelerator runtime Wheel from already verified artifacts."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import models as runtime_models  # noqa: E402  (src/runtime/models.py)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

# Which network each file name holds per target (the 1280x736 model on the
# accelerators, the ARM or x86 CPU model as the bundled fallback) and its
# SHA-256 are pinned in models.json, not here.

TARGETS = {
    "rknn3566": {
        "dist": "pinozcam-runtime-rknn3566",
        "module": "pinozcam_runtime_rknn3566",
        "platform": "linux_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.rknn.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-rk3566.rknn"),
    },
    "rknn3576": {
        "dist": "pinozcam-runtime-rknn3576",
        "module": "pinozcam_runtime_rknn3576",
        "platform": "linux_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.rknn.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-rk3576.rknn"),
    },
    "rknn3588": {
        "dist": "pinozcam-runtime-rknn3588",
        "module": "pinozcam_runtime_rknn3588",
        "platform": "linux_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.rknn.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-rk3588.rknn"),
    },
    "awnn": {
        "dist": "pinozcam-runtime-a733",
        "module": "pinozcam_runtime_a733",
        "platform": "linux_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.awnn.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-a733.nb"),
    },
    # T527 is the same VeriSilicon VIP family as A733 and runs the identical
    # awnn_* API, but nothing compiled is shared: VIPLite v1.13 names its
    # runtime libVIPlite/libVIPuser where v2.0 names it
    # libNBGlinker/libVIPhal, so the daemon is a separate binary, and the NBG
    # carries both a hardware target ID and a format version that the other
    # stack rejects. Hence its own Wheel rather than a second model in the
    # A733 one.
    "awnnt527": {
        "dist": "pinozcam-runtime-t527",
        "module": "pinozcam_runtime_t527",
        "platform": "linux_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.awnn113.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-t527.nb"),
    },
    # The RDK X5's BPU is reached through libdnn over /dev/ion rather than
    # a dedicated device node, and its .bin carries the bayes-e march, so
    # neither the daemon nor the model is shared with any other target.
    "bpu_x5": {
        "dist": "pinozcam-runtime-rdkx5",
        "module": "pinozcam_runtime_rdkx5",
        "platform": "linux_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.drobotics.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-x5.bin"),
    },
    # Ascend 310B (Orange Pi AI Pro): the daemon links the board's CANN
    # libascendcl.so, and an .om carries one soc_version's AI Core code, so
    # neither is shared with any other target.
    "acl": {
        "dist": "pinozcam-runtime-ascend310b",
        "module": "pinozcam_runtime_ascend310b",
        "platform": "linux_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.acl.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-ascend310b.om"),
    },
    "vulkan": {
        "dist": "pinozcam-runtime-gpu",
        "module": "pinozcam_runner_gpu",
        "platform": "manylinux_2_35_aarch64",
        "bins": (
            "nozcam_daemon.aarch64.static",
            "nozcam_daemon.vulkan.aarch64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-gpu.pte"),
    },
    "vulkan_x86_64": {
        "dist": "pinozcam-runtime-gpu",
        "module": "pinozcam_runner_gpu",
        "platform": "manylinux_2_35_x86_64",
        "bins": (
            "nozcam_daemon.x86_64.static",
            "nozcam_daemon.vulkan.x86_64",
        ),
        "models": ("nozcam-cpu.pte", "nozcam-gpu.pte"),
    },
}

# The accelerators' models; the CPU model's record comes from models.json
# (models.cpu_metadata), because it differs per target.
MODEL_METADATA = {
    "nozcam-gpu.pte": {
        "backend": "vulkan",
        "format": "pte",
        "quantization": "int8",
    },
    "nozcam-rk3566.rknn": {
        "backend": "rknn",
        "format": "rknn",
        "hardware": "rk3566",
        "quantization": "int8",
    },
    "nozcam-rk3576.rknn": {
        "backend": "rknn",
        "format": "rknn",
        "hardware": "rk3576",
        "quantization": "int8",
    },
    "nozcam-rk3588.rknn": {
        "backend": "rknn",
        "format": "rknn",
        "hardware": "rk3588",
        "quantization": "int8",
    },
    "nozcam-x5.bin": {
        "backend": "bpu",
        "format": "bin",
        "hardware": "rdk_x5",
        "quantization": "int8",
    },
    "nozcam-a733.nb": {
        "backend": "viplite",
        "format": "nb",
        "hardware": "a733",
        "quantization": "int8",
    },
    "nozcam-t527.nb": {
        "backend": "viplite",
        "format": "nb",
        "hardware": "t527",
        "quantization": "int8",
    },
    "nozcam-ascend310b.om": {
        "backend": "acl",
        "format": "om",
        "hardware": "ascend310b",
        "quantization": "int8",
    },
}


def _sha256(path):
    """Return the lowercase SHA-256 digest of one file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy(source, destination, executable=False):
    """Copy one required artifact into the staged package."""
    if not os.path.isfile(source):
        raise RuntimeError(f"missing runtime artifact: {source}")
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    shutil.copy2(source, destination)
    if executable:
        os.chmod(destination, 0o755)


def _write(path, value):
    """Write deterministic UTF-8 text with Unix newlines."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(value)


def _record_payload(package, spec):
    """Record byte sizes and hashes for every installed payload file."""
    files = {}
    for relative in ("bin", "models", "THIRD_PARTY_LICENSES"):
        directory = os.path.join(package, relative)
        for name in sorted(os.listdir(directory)):
            path = os.path.join(directory, name)
            files[f"{relative}/{name}"] = {
                "bytes": os.path.getsize(path),
                "sha256": _sha256(path),
            }
    license_path = os.path.join(package, "PiNozCam.LICENSE")
    files["PiNozCam.LICENSE"] = {
        "bytes": os.path.getsize(license_path),
        "sha256": _sha256(license_path),
    }
    expected = set(spec["bins"]) | set(spec["models"])
    present = {
        os.path.basename(name)
        for name in files
        if name.startswith("bin/") or name.startswith("models/")
    }
    if present != expected:
        raise RuntimeError("staged payload does not match target definition")
    return files


def model_metadata(name, entry):
    """The manifest.json record of one model of the Wheel."""
    if name == "nozcam-cpu.pte":
        return runtime_models.cpu_metadata(entry)
    return MODEL_METADATA[name]


def _stage(stage, artifacts, target, version, revision, local_models=None,
           models_dir=None):
    """Assemble the temporary Python package consumed by wheel.

    Models come from ``local_models`` (a directory named by models.json
    model keys) when given, else from ``models_dir`` (Wheel file names;
    default ``artifacts``/models); either way each must have the digest
    models.json pins for this target.
    """
    spec = TARGETS[target]
    package = os.path.join(stage, spec["module"])
    pinned = runtime_models.target_models(target)
    if sorted(pinned) != sorted(spec["models"]):
        raise RuntimeError(
            f"models.json lists {sorted(pinned)} for {target}, the packager "
            f"ships {sorted(spec['models'])}")
    for name in spec["bins"]:
        _copy(
            os.path.join(artifacts, "bin", name),
            os.path.join(package, "bin", name),
            executable=True,
        )
    for name in spec["models"]:
        if local_models:
            source = runtime_models.local_source(
                local_models, name, pinned[name])
        else:
            source = os.path.join(
                models_dir or os.path.join(artifacts, "models"), name)
            runtime_models.check(source, pinned[name], name)
        _copy(source, os.path.join(package, "models", name))
    notices = os.path.join(ROOT, "THIRD_PARTY_LICENSES")
    for name in sorted(os.listdir(notices)):
        source = os.path.join(notices, name)
        if os.path.isfile(source):
            _copy(
                source,
                os.path.join(package, "THIRD_PARTY_LICENSES", name),
            )
    _copy(
        os.path.join(ROOT, "LICENSE"),
        os.path.join(package, "PiNozCam.LICENSE"),
    )

    manifest = {
        "distribution": spec["dist"],
        "files": _record_payload(package, spec),
        "format": 2,
        "models": {
            name: model_metadata(name, pinned[name])
            for name in spec["models"]
        },
        "module": spec["module"],
        "plugin_version": version,
        "runner_protocol": 1,
        "source": (
            f"https://github.com/DrAlexLiu/OctoPrint-PiNozCam/commit/{revision}"
        ),
        "target": target,
    }
    _write(
        os.path.join(package, "manifest.json"),
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
    )
    _write(
        os.path.join(package, "__init__.py"),
        (
            '"""Native PiNozCam runtime payload."""\n'
            "import os\n\n"
            "ROOT = os.path.dirname(os.path.abspath(__file__))\n"
            'BIN_DIR = os.path.join(ROOT, "bin")\n'
            'MODEL_DIR = os.path.join(ROOT, "models")\n'
            f"TARGET = {target!r}\n"
            f"VERSION = {version!r}\n"
        ),
    )

    setup_source = '''from setuptools import Distribution, setup
from wheel.bdist_wheel import bdist_wheel as _bdist_wheel


class BinaryDistribution(Distribution):
    def has_ext_modules(self):
        return True


class bdist_wheel(_bdist_wheel):
    def finalize_options(self):
        _bdist_wheel.finalize_options(self)
        self.root_is_pure = False

    def get_tag(self):
        return "py3", "none", {platform!r}


setup(
    name={dist!r},
    version={version!r},
    description="Native runner and model payload for PiNozCam ({target})",
    long_description=(
        "PiNozCam native runtime for the {target} accelerator on 64-bit "
        "ARM or x86 Linux. "
        "Install OctoPrint-PiNozCam for its user interface and "
        "configuration; this package carries only the compiled runner and "
        "its model."
    ),
    long_description_content_type="text/plain",
    url="https://github.com/DrAlexLiu/OctoPrint-PiNozCam",
    project_urls={{
        "Source": "https://github.com/DrAlexLiu/OctoPrint-PiNozCam",
    }},
    license="AGPL-3.0-only",
    classifiers=[
        "Development Status :: 4 - Beta",
        "Environment :: Web Environment",
        "Intended Audience :: End Users/Desktop",
        "Operating System :: POSIX :: Linux",
        "Programming Language :: C++",
        "Programming Language :: Python :: 3",
        "Topic :: Printing",
    ],
    python_requires=">=3.7,<4",
    packages=[{module!r}],
    package_data={{{module!r}: [
        "manifest.json", "PiNozCam.LICENSE", "bin/*", "models/*",
        "THIRD_PARTY_LICENSES/*",
    ]}},
    include_package_data=False,
    zip_safe=False,
    distclass=BinaryDistribution,
    cmdclass={{"bdist_wheel": bdist_wheel}},
)
'''.format(
        platform=spec["platform"],
        dist=spec["dist"],
        version=version,
        target=target,
        module=spec["module"],
    )
    _write(os.path.join(stage, "setup.py"), setup_source)


def main():
    """Parse inputs, build one Wheel, and record its digest."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", choices=sorted(TARGETS), required=True)
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument(
        "--local-models",
        default=os.environ.get(runtime_models.LOCAL_ENV) or None,
        help="take the models from this directory (models.json keys as "
             f"file names) instead of ARTIFACT_ROOT/models; default "
             f"${runtime_models.LOCAL_ENV}")
    parser.add_argument(
        "--models-dir",
        help="directory holding this target's models under their Wheel "
             "names (models.py fetch --dest); default ARTIFACT_ROOT/models")
    args = parser.parse_args()

    artifacts = os.path.abspath(args.artifact_root)
    output = os.path.abspath(args.output)
    local_models = runtime_models.local_dir(args.local_models)
    if local_models:
        print(f"models from local directory {local_models}")
    os.makedirs(output, exist_ok=True)
    spec = TARGETS[args.target]
    with tempfile.TemporaryDirectory(
            prefix=f"pinozcam_runtime_{args.target}_") as stage:
        _stage(
            stage,
            artifacts,
            args.target,
            args.version,
            args.revision,
            local_models,
            os.path.abspath(args.models_dir) if args.models_dir else None,
        )
        subprocess.run(
            [sys.executable, "setup.py", "bdist_wheel", "--dist-dir", output],
            cwd=stage,
            env=dict(os.environ, SOURCE_DATE_EPOCH="1786200000"),
            check=True,
        )

    filename = "{}-{}-py3-none-{}.whl".format(
        spec["dist"].replace("-", "_"),
        args.version,
        spec["platform"],
    )
    wheel = os.path.join(output, filename)
    if not os.path.isfile(wheel):
        raise RuntimeError(f"expected Wheel was not produced: {wheel}")
    wheels = sorted(
        name for name in os.listdir(output) if name.endswith(".whl")
    )
    _write(
        os.path.join(output, "SHA256SUMS"),
        "".join(
            f"{_sha256(os.path.join(output, name))}  {name}\n"
            for name in wheels
        ),
    )
    print(f"{_sha256(wheel)}  {filename}  {os.path.getsize(wheel)}")


if __name__ == "__main__":
    main()
