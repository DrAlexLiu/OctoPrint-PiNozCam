#!/usr/bin/env python3
"""Create one generic CPU runtime Wheel from verified build artifacts."""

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

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Every Wheel ships exactly ONE CPU model, nozcam-cpu.pte, and no CPU model
# falls back to another one. The CPU-only ARM boards get one Wheel per board
# class (pinozcam/cpu_class.py; setup.py installs the one of the board's
# class), all built from the same daemon:
#   armhf / aarch64          pinozcam-runtime          standard: 640x384
#                                                      (32-bit Pi 5, every
#                                                      board not below)
#   <arch>_a72               pinozcam-runtime-a72      640x384, full
#                                                      Winograd (Pi 4, CM4)
#   <arch>_a53               pinozcam-runtime-a53      640x352, full
#                                                      Winograd (Pi 3)
#   <arch>_lowmem            pinozcam-runtime-lowmem   640x352, Winograd
#                                                      r5f5 (Zero 2 W)
#   aarch64_sdot             pinozcam-runtime-sdot     640x384, wino8
#                                                      (Pi 5, Orin CPU,
#                                                      RK3588, RK3566)
# Which file holds which network is pinned in models.json. Only a daemon
# built with NOZCAM_WINOGRAD=1 (the ARM bootstrap default) loads the
# Winograd ones; the module name differs per class so two class Wheels never
# own the same files.
CPU_MODEL = {"backend": "xnnpack", "format": "pte", "quantization": "int8"}
WINOGRAD_MODEL = {
    "backend": "xnnpack",
    "custom_ops": ["pinozcam::wino_conv3x3_int8_nhwc.out"],
    "format": "pte",
    "quantization": "int8",
}
# The sdot class's model needs the requantized int8 Winograd operator, which
# the aarch64 daemon carries (NOZCAM_WINO8=1).
WINO8_MODEL = {
    "backend": "xnnpack",
    "custom_ops": ["pinozcam::wino8_conv3x3_nhwc.out"],
    "format": "pte",
    "quantization": "int8",
}

# The standard class keeps the distribution and module of earlier releases.
_CLASS_NAMES = {
    "": ("pinozcam-runtime", "pinozcam_runner", CPU_MODEL),
    "_a72": ("pinozcam-runtime-a72", "pinozcam_runner_a72", WINOGRAD_MODEL),
    "_a53": ("pinozcam-runtime-a53", "pinozcam_runner_a53", WINOGRAD_MODEL),
    "_lowmem": ("pinozcam-runtime-lowmem", "pinozcam_runner_lowmem",
                WINOGRAD_MODEL),
}

TARGETS = {}
for _arch, _platform in (("armhf", "manylinux2014_armv7l"),
                         ("aarch64", "manylinux2014_aarch64")):
    for _suffix, (_dist, _module, _model) in _CLASS_NAMES.items():
        TARGETS[_arch + _suffix] = {
            "dist": _dist,
            "module": _module,
            "platform": _platform,
            "runner": f"nozcam_daemon.{_arch}.static",
            "models": {"nozcam-cpu.pte": _model},
        }
# The sdot class (pinozcam/cpu_class.py), aarch64 only.
TARGETS["aarch64_sdot"] = {
    "dist": "pinozcam-runtime-sdot",
    "module": "pinozcam_runner_sdot",
    "platform": "manylinux2014_aarch64",
    "runner": "nozcam_daemon.aarch64.static",
    "models": {"nozcam-cpu.pte": WINO8_MODEL},
}
TARGETS.update({
    "macos_arm64": {
        "dist": "pinozcam-runtime",
        "module": "pinozcam_runner",
        # No ".static": macOS ships no static libSystem, so this runner
        # links libSystem and libc++ like every other Mach-O executable.
        "platform": "macosx_14_0_arm64",
        "runner": "nozcam_daemon.macos.arm64",
        # One daemon runs both models here:
        # it is built with the CoreML delegate as well as XNNPACK, so the
        # choice is which .pte to hand it, not which binary to launch.
        # CoreML reaches the Neural Engine and is what normally runs; the
        # CPU model is the accelerator's fallback for a Mac where CoreML
        # will not load it.
        "models": {
            "nozcam-cpu.pte": CPU_MODEL,
            "nozcam-coreml.pte": {
                "backend": "coreml",
                "format": "pte",
                "quantization": "int8",
            },
        },
    },
    "x86_64": {
        "dist": "pinozcam-runtime",
        "module": "pinozcam_runner",
        "platform": "manylinux2014_x86_64",
        "runner": "nozcam_daemon.x86_64.static",
        "models": {"nozcam-cpu.pte": CPU_MODEL},
    },
})


def wheel_filename(target, version):
    """Return the Wheel file name the packager produces for a target."""
    spec = TARGETS[target]
    return "{}-{}-py3-none-{}.whl".format(
        spec["dist"].replace("-", "_"), version, spec["platform"])


def _sha256(path):
    """Return the lowercase SHA-256 digest of one file."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy(source, destination, executable=False):
    """Copy one required payload file and set its installed mode."""
    if not os.path.isfile(source):
        raise RuntimeError(f"missing runtime input: {source}")
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    shutil.copy2(source, destination)
    if executable:
        os.chmod(destination, 0o755)


def _write(path, value):
    """Write deterministic UTF-8 text with Unix newlines."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(value)


def target_model_names(target):
    """Return the sorted model file names a target's Wheel ships."""
    return sorted(TARGETS[target]["models"])


def _stage(stage, artifacts, target, version, revision, local_models=None,
           models_dir=None):
    """Assemble the temporary Python package consumed by wheel.

    Models come from ``local_models`` (a directory named by models.json
    model keys) when given, else from ``models_dir`` (Wheel file names;
    default ``artifacts``/models); either way each must have the digest
    models.json pins for this target.
    """
    spec = TARGETS[target]
    module = spec["module"]
    package = os.path.join(stage, module)
    runner = spec["runner"]
    models = dict(spec["models"])
    models_dir = models_dir or os.path.join(artifacts, "models")
    pinned = runtime_models.target_models(target)
    if sorted(pinned) != sorted(models):
        raise RuntimeError(
            f"models.json lists {sorted(pinned)} for {target}, the packager "
            f"ships {sorted(models)}")
    _copy(os.path.join(artifacts, "bin", runner),
          os.path.join(package, "bin", runner), executable=True)
    for name in sorted(models):
        if local_models:
            source = runtime_models.local_source(
                local_models, name, pinned[name])
        else:
            source = os.path.join(models_dir, name)
            runtime_models.check(source, pinned[name], name)
        _copy(source, os.path.join(package, "models", name))
    _copy(os.path.join(ROOT, "LICENSE"),
          os.path.join(package, "PiNozCam.LICENSE"))

    notices = os.path.join(ROOT, "THIRD_PARTY_LICENSES")
    for name in sorted(os.listdir(notices)):
        source = os.path.join(notices, name)
        if os.path.isfile(source):
            _copy(source, os.path.join(
                package, "THIRD_PARTY_LICENSES", name))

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
    manifest = {
        "distribution": spec["dist"],
        "files": files,
        "format": 2,
        "models": models,
        "module": module,
        "plugin_version": version,
        "runner_protocol": 1,
        "source": (
            f"https://github.com/DrAlexLiu/OctoPrint-PiNozCam/commit/{revision}"
        ),
        "target": target,
    }
    _write(os.path.join(package, "manifest.json"),
           json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    init_source = (
        '"""Native PiNozCam CPU runtime payload."""\n'
        "import os\n\n"
        "ROOT = os.path.dirname(os.path.abspath(__file__))\n"
        'BIN_DIR = os.path.join(ROOT, "bin")\n'
        'MODEL_DIR = os.path.join(ROOT, "models")\n'
        f"TARGET = {target!r}\n"
        f"VERSION = {version!r}\n"
    )
    _write(os.path.join(package, "__init__.py"), init_source)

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
    description="Native CPU runner and model payload for PiNozCam",
    long_description=(
        "PiNozCam native XNNPACK CPU runtime ({target}). One Wheel is "
        "published per platform -- Linux armv7l, aarch64 and x86_64, and "
        "macOS on Apple silicon -- and, on the Linux ARM boards, per CPU "
        "board class; the OctoPrint-PiNozCam install names the one this "
        "machine needs. Install OctoPrint-PiNozCam for the user interface "
        "and configuration; this package carries only the compiled runner "
        "and its one model."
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
        # The distribution spans both; each Wheel's platform tag is what
        # actually decides installability.
        "Operating System :: POSIX :: Linux",
        "Operating System :: MacOS :: MacOS X",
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
        dist=spec["dist"],
        platform=spec["platform"],
        target=target,
        version=version,
        module=module,
    )
    _write(os.path.join(stage, "setup.py"), setup_source)


def main():
    """Parse build inputs, create the Wheel, and record its digest."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--artifact-root", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--target", choices=sorted(TARGETS), required=True)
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
    with tempfile.TemporaryDirectory(
            prefix=f"pinozcam_runtime_{args.target}_") as stage:
        _stage(stage, artifacts, args.target, args.version, args.revision,
               local_models,
               os.path.abspath(args.models_dir) if args.models_dir else None)
        subprocess.run(
            [sys.executable, "setup.py", "bdist_wheel", "--dist-dir", output],
            cwd=stage,
            env=dict(os.environ, SOURCE_DATE_EPOCH="1786200000"),
            check=True,
        )

    filename = wheel_filename(args.target, args.version)
    wheel = os.path.join(output, filename)
    if not os.path.isfile(wheel):
        raise RuntimeError(f"expected Wheel was not produced: {wheel}")
    digest = _sha256(wheel)
    # Every Wheel in the output directory: one job packages several (the
    # ARM board classes) into the same directory.
    wheels = sorted(name for name in os.listdir(output)
                    if name.endswith(".whl"))
    _write(os.path.join(output, "SHA256SUMS"), "".join(
        f"{_sha256(os.path.join(output, name))}  {name}\n"
        for name in wheels))
    print(f"{digest}  {filename}  {os.path.getsize(wheel)}")


if __name__ == "__main__":
    main()
