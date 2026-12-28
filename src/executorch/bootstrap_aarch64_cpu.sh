#!/usr/bin/env bash
# Build the AArch64 PiNozCam CPU daemon on a native ARM64 Linux host.
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: $0 <work-root> <artifact-root>" >&2
  exit 2
fi
if [ "$(uname -m)" != "aarch64" ]; then
  echo "this native build requires an aarch64 host" >&2
  exit 2
fi

WORK_ROOT=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
ARTIFACT_ROOT=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
ET_ROOT="$WORK_ROOT/executorch"
ET_BUILD_DIR="$ET_ROOT/cmake-out-aarch64"
VENV="$WORK_ROOT/codegen-venv"
PATCH="$SCRIPT_DIR/patches/upsample_nearest2d_2x_fastpath.patch"

ET_TAG=v1.6.0
ET_COMMIT=4776f71b6f0daa5dfc7d758d5836fc1cc0d40154
TORCH_VERSION=2.15.0
# The requantized int8 Winograd operator for SDOT cores (src/executorch/wino8)
# is built in by default; it runs only for a model that uses it.
# NOZCAM_WINO8=0 leaves it out.
NOZCAM_WINO8=${NOZCAM_WINO8:-1}
# The CPU daemon carries PiNozCam's int8 Winograd operator by default, so it
# runs the model of every ARM board-class runtime Wheel, plain and Winograd
# (src/executorch/winograd). NOZCAM_WINOGRAD=0 builds the plain daemon.
NOZCAM_WINOGRAD=${NOZCAM_WINOGRAD:-1}
# It also takes the camera's JPEG (command 5, src/PROTOCOL.md), with
# libjpeg-turbo and the frame-sharpness score (src/pzcrop), built here unless
# NOZCAM_JPEG_KIT names a link kit.
NOZCAM_JPEG_KIT=${NOZCAM_JPEG_KIT:-}
JOBS=${JOBS:-$(getconf _NPROCESSORS_ONLN)}

mkdir -p "$WORK_ROOT" "$ARTIFACT_ROOT/bin"
if [ ! -d "$ET_ROOT/.git" ]; then
  git clone --branch "$ET_TAG" --depth 1 --recurse-submodules \
    --shallow-submodules https://github.com/pytorch/executorch.git "$ET_ROOT"
fi

actual_commit=$(git -C "$ET_ROOT" rev-parse HEAD)
if [ "$actual_commit" != "$ET_COMMIT" ]; then
  echo "ExecuTorch commit mismatch: $actual_commit (expected $ET_COMMIT)" >&2
  exit 1
fi
if git -C "$ET_ROOT" apply --reverse --check "$PATCH" >/dev/null 2>&1; then
  echo "PiNozCam ExecuTorch patch is already applied"
elif git -C "$ET_ROOT" apply --check "$PATCH"; then
  git -C "$ET_ROOT" apply "$PATCH"
else
  echo "PiNozCam ExecuTorch patch does not apply to $ET_COMMIT" >&2
  exit 1
fi
git -C "$ET_ROOT" diff --check
# XNNPACK tiling/kernel patches (patches/xnnpack/SERIES); idempotent.
"$SCRIPT_DIR/apply_xnnpack_patches.sh" "$ET_ROOT"

# torch 2.15 (the ExecuTorch 1.6 codegen) needs Python 3.11 or newer.
# CODEGEN_PYTHON names the interpreter for the codegen venv on hosts whose
# python3 is older (Ubuntu 22.04 has 3.10; CI passes actions/setup-python's).
if [ ! -x "$VENV/bin/python" ]; then
  "${CODEGEN_PYTHON:-python3}" -m venv "$VENV"
fi
if ! "$VENV/bin/python" -c 'import sys; sys.exit(sys.version_info < (3, 11))'
then
  echo "codegen venv Python is $("$VENV/bin/python" -V 2>&1); torch" \
    "$TORCH_VERSION needs 3.11 or newer (set CODEGEN_PYTHON)" >&2
  exit 1
fi
"$VENV/bin/python" -m pip install --disable-pip-version-check --upgrade pip
"$VENV/bin/python" -m pip install --disable-pip-version-check \
  --index-url https://download.pytorch.org/whl/cpu \
  "torch==$TORCH_VERSION"
"$VENV/bin/python" -m pip install --disable-pip-version-check \
  "PyYAML==6.0.3" "ruamel.yaml==0.19.1" "flatbuffers==25.12.19"

cmake -S "$ET_ROOT" -B "$ET_BUILD_DIR" \
  -DCMAKE_BUILD_TYPE=Release \
  -DPython3_EXECUTABLE="$VENV/bin/python" \
  -DEXECUTORCH_BUILD_XNNPACK=ON \
  -DEXECUTORCH_BUILD_EXECUTOR_RUNNER=ON \
  -DEXECUTORCH_BUILD_EXTENSION_DATA_LOADER=ON \
  -DEXECUTORCH_BUILD_EXTENSION_RUNNER_UTIL=ON \
  -DCMAKE_EXE_LINKER_FLAGS=-static

# CMake on native Ubuntu ARM64 sometimes records the absolute shared libm.so
# path in executor_runner's link command. That defeats the requested static
# link even though the matching libm.a is installed. Preserve normal linker
# selection by spelling this dependency as -lm, as the x86 configuration does.
runner_link=$(find "$ET_BUILD_DIR" \
  -path '*executor_runner.dir/link.txt' -print -quit)
if [ -z "$runner_link" ]; then
  echo "executor_runner link command was not generated" >&2
  exit 1
fi
sed -i -E \
  's#(^| )/[^ ]*/libm\.so( |$)#\1-lm\2#g' \
  "$runner_link"
if grep -Eq '(^| )/[^ ]*/libm\.so( |$)' "$runner_link"; then
  echo "executor_runner still contains an absolute shared libm path" >&2
  exit 1
fi
# extension_data_loader: the daemon links FileDataLoader and MmapDataLoader
# from libextension_data_loader.a; executor_runner alone builds neither.
cmake --build "$ET_BUILD_DIR" --parallel "$JOBS" --target executor_runner \
  extension_data_loader

if [ -z "$NOZCAM_JPEG_KIT" ]; then
  # Not in the artifact root: only the daemon links it.
  JOBS="$JOBS" bash "$SCRIPT_DIR/../pzcrop/build.sh" aarch64 \
    "$WORK_ROOT/pzcrop-work" "$WORK_ROOT/pzcrop-artifacts"
  NOZCAM_JPEG_KIT="$WORK_ROOT/pzcrop-artifacts/link/pzcrop-aarch64"
fi

NOZCAM_WINOGRAD="$NOZCAM_WINOGRAD" NOZCAM_JPEG_KIT="$NOZCAM_JPEG_KIT" \
  ET_ROOT="$ET_ROOT" ET_BUILD_DIR="$ET_BUILD_DIR" \
  NOZCAM_WINO8="$NOZCAM_WINO8" \
  "$SCRIPT_DIR/build.sh" native

daemon="$ET_BUILD_DIR/nozcam_daemon"
if [ ! -x "$daemon" ]; then
  echo "daemon was not produced: $daemon" >&2
  exit 1
fi
if ! file "$daemon" | grep -q 'ARM aarch64'; then
  echo "daemon is not an AArch64 ELF" >&2
  file "$daemon" >&2
  exit 1
fi
if ! file "$daemon" | grep -q 'statically linked'; then
  echo "daemon is not statically linked" >&2
  file "$daemon" >&2
  exit 1
fi
if nm -D "$daemon" 2>/dev/null | grep -q GLIBC; then
  echo "daemon unexpectedly contains dynamic GLIBC references" >&2
  exit 1
fi

install -m 0755 "$daemon" \
  "$ARTIFACT_ROOT/bin/nozcam_daemon.aarch64.static"
sha256sum "$ARTIFACT_ROOT/bin/nozcam_daemon.aarch64.static"
