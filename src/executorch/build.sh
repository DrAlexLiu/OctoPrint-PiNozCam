#!/usr/bin/env bash
# Build nozcam_daemon, the resident inference runner.
#
# It reuses static libraries that an ExecuTorch tree has already built, and
# copies the compile and link flags out of executor_runner's generated build
# metadata, substituting our own object files. Both Makefiles and Ninja builds
# are supported. That is what makes the build take seconds and reproduce the
# runner configuration -- same flags, same archives.
#
# Usage:  ./build.sh armhf|aarch64|aarch64-vulkan|x86_64-vulkan|native
#
# The ExecuTorch build directory is found from ET_BUILD_DIR if set, else
# $ET_ROOT/cmake-out-<arch>, else $HOME/executorch/cmake-out-<arch>.
#
# Required environment:
#   NOZCAM_JPEG_KIT=DIR the static link kit src/pzcrop/build.sh writes for the
#                       same target (artifacts/link/pzcrop-<target>): the
#                       daemon decodes and scores the camera's pictures with
#                       its libjpeg-turbo and pzcrop.o (src/PROTOCOL.md).
#
# Optional environment:
#   NOZCAM_WINOGRAD=1   also compile the int8 Winograd custom operator from
#                       ./winograd (ARM CPU targets only; default 0).
#   NOZCAM_DAEMON_OUT   output executable (default <build dir>/nozcam_daemon).
#   NOZCAM_OBJ_DIR      object directory (default <build dir>/nozcam_daemon_objs).
# The ExecuTorch build directory itself is only read.
#
#  This script does NOT configure or build ExecuTorch. Do that once, per
# the instructions in ../README.md, and leave a populated cmake-out-<arch>.
# In particular do not go looking for a build_armhf.sh to run: those
# wrapper scripts begin with `rm -rf cmake-out-<arch>`, which destroys the
# tree this needs and costs a quarter of an hour to rebuild.
set -euo pipefail
ARCH=${1:?usage: build_daemon.sh armhf|aarch64|aarch64-vulkan|x86_64-vulkan|native}
ET_ROOT=${ET_ROOT:-$HOME/executorch}
case "$ARCH" in
  armhf)   DEFAULT_BD=$ET_ROOT/cmake-out-armhf;   CXX=${CXX:-arm-linux-gnueabihf-g++} ;;
  aarch64) DEFAULT_BD=$ET_ROOT/cmake-out-aarch64; CXX=${CXX:-aarch64-linux-gnu-g++} ;;
  aarch64-vulkan) DEFAULT_BD=$ET_ROOT/cmake-out-vulkan-aarch64; CXX=${CXX:-aarch64-linux-gnu-g++} ;;
  x86_64-vulkan) DEFAULT_BD=$ET_ROOT/cmake-out-vulkan-x86_64; CXX=${CXX:-g++} ;;
  native)  DEFAULT_BD=$ET_ROOT/cmake-out-native;  CXX=${CXX:-g++} ;;   # on the board
  *) echo "unsupported arch $ARCH"; exit 1 ;;
esac
BD=${ET_BUILD_DIR:-$DEFAULT_BD}
HERE=$(cd "$(dirname "$0")" && pwd)
[ -d "$BD" ] || {
  echo "ExecuTorch build directory not found: $BD"
  echo "Configure and build ExecuTorch first (see README.md), or point"
  echo "ET_BUILD_DIR at an existing cmake-out-<arch>."
  exit 1
}

SRC_DAEMON=$HERE/nozcam_daemon.cpp
SRC_POST=$HERE/../common/nozcam_postprocess.cpp
SRC_AFF=$HERE/../common/nozcam_affinity.cpp
INC_DIR=$HERE/../common
for source in "$SRC_DAEMON" "$SRC_POST" "$SRC_AFF" \
              "$INC_DIR/nozcam_postprocess.h" "$INC_DIR/nozcam_affinity.h" \
              "$INC_DIR/nozcam_native_wire.h" "$INC_DIR/nozcam_protocol_io.h" \
              "$INC_DIR/nozcam_result_json.h"; do
  [ -f "$source" ] || { echo "source not found: $source" >&2; exit 1; }
done

# Optional requantized int8 Winograd F(2,3)/F(4,3)
# operator pinozcam::wino8_conv3x3_nhwc.out from ./wino8 (see wino8/README.md).
#   NOZCAM_WINO8=1   compile it (AArch64 targets only; default 0).
# Like the operator below it registers from a static initialiser, so the
# daemon source needs no change and every other .pte runs unchanged. Only
# wino8.cpp is compiled with +dotprod; the operator checks HWCAP_ASIMDDP
# before calling it and fails the call (NotSupported) on a CPU without SDOT.
# -ffp-contract=off is part of its arithmetic contract (no fused
# multiply-add), so the device output equals the export-time simulation.
NOZCAM_WINO8=${NOZCAM_WINO8:-0}
WINO8_DIR=$HERE/wino8
WINO8_SOURCES=()
WINO8_FLAGS=()
case "$NOZCAM_WINO8" in
  0) ;;
  1)
    case "$ARCH" in
      aarch64) ;;
      native)
        [ "$(uname -m)" = aarch64 ] || {
          echo "NOZCAM_WINO8=1 needs an AArch64 target; this native host is $(uname -m)" >&2
          exit 1
        } ;;
      *) echo "NOZCAM_WINO8=1 is not supported for $ARCH (AArch64 only)" >&2; exit 1 ;;
    esac
    WINO8_FLAGS=(-O2 -std=c++17 -fno-exceptions -ffp-contract=off
                 -DWINO8_USE_PTHREADPOOL=1 -I"$WINO8_DIR"
                 -Wall -Wno-unused-function)
    WINO8_SOURCES=("$WINO8_DIR/op_wino8.cpp" "$WINO8_DIR/wino8.cpp")
    for source in "${WINO8_SOURCES[@]}" "$WINO8_DIR/wino8.h"; do
      [ -f "$source" ] || { echo "source not found: $source" >&2; exit 1; }
    done ;;
  *) echo "NOZCAM_WINO8 must be 0 or 1, got '$NOZCAM_WINO8'" >&2; exit 1 ;;
esac

# Optional int8 Winograd F(4,3) operator (pinozcam::wino_conv3x3_int8*.out).
# It registers itself with the ExecuTorch kernel registry from a static
# initialiser, so a .pte that uses it only loads in a daemon built with it;
# a daemon built with it still runs every other .pte unchanged. The kernel
# is NEON code derived from ncnn and was validated bit-exact against XNNPACK
# on ARM only, so other targets refuse the switch.
NOZCAM_WINOGRAD=${NOZCAM_WINOGRAD:-0}
WINO_DIR=$HERE/winograd
WINO_SOURCES=()
WINO_FLAGS=()
case "$NOZCAM_WINOGRAD" in
  0) ;;
  1)
    case "$ARCH" in
      armhf) WINO_FLAGS=(-mfpu=neon-vfpv4) ;;
      aarch64) ;;
      native)
        [ "$(uname -m)" = aarch64 ] || {
          echo "NOZCAM_WINOGRAD=1 needs an ARM target; this native host is $(uname -m)" >&2
          exit 1
        } ;;
      *) echo "NOZCAM_WINOGRAD=1 is not supported for $ARCH" >&2; exit 1 ;;
    esac
    # The options the operator was validated with: -O2 after the runner's
    # own flags, no exceptions, and -fwrapv because the int32 wrap in ncnn's
    # GEMM scalar tail (and its exact recovery) is intended arithmetic.
    WINO_FLAGS+=(-O2 -std=c++17 -fno-exceptions -fwrapv
                 -DWINO_USE_PTHREADPOOL=1 -I"$WINO_DIR"
                 -Wall -Wno-unused-function -Wno-unknown-pragmas)
    WINO_SOURCES=("$WINO_DIR/wino_int8.cpp" "$WINO_DIR/op_wino_conv3x3_int8.cpp")
    for source in "${WINO_SOURCES[@]}" "$WINO_DIR/wino_int8.h" \
        "$WINO_DIR/ncnn_shim.h" \
        "$WINO_DIR/third_party/ncnn/convolution_3x3_winograd_int8.h"; do
      [ -f "$source" ] || { echo "source not found: $source" >&2; exit 1; }
    done ;;
  *) echo "NOZCAM_WINOGRAD must be 0 or 1, got '$NOZCAM_WINOGRAD'" >&2; exit 1 ;;
esac

# The camera's JPEG: the preprocessing of ../common/nozcam_vision.cpp, linked
# with the libjpeg-turbo and pzcrop.o of the kit, so the daemon decodes and
# scores as Pillow does. -ffp-contract=off: the resize weights are
# computed in doubles and must round like Pillow's (no fused multiply-add);
# these are the options the byte comparison with Pillow was made with.
: "${NOZCAM_JPEG_KIT:?set it to the link kit of src/pzcrop/build.sh}"
# The link below runs from inside the build directory.
NOZCAM_JPEG_KIT=$(cd "$NOZCAM_JPEG_KIT" && pwd)
JPEG_SOURCES=("$INC_DIR/nozcam_vision.cpp"
              "$INC_DIR/nozcam_vision_protocol.cpp"
              "$INC_DIR/nozcam_sampler.cpp")
JPEG_LIBS=("$NOZCAM_JPEG_KIT/lib/pzcrop.o"
           "$NOZCAM_JPEG_KIT/lib/libjpeg.a")
for source in "${JPEG_SOURCES[@]}" "${JPEG_LIBS[@]}" \
    "$INC_DIR/nozcam_vision.h" "$INC_DIR/nozcam_vision_protocol.h" \
    "$INC_DIR/nozcam_sampler.h" \
    "$NOZCAM_JPEG_KIT/include/jpeglib.h" "$NOZCAM_JPEG_KIT/include/pzcrop.h"
do
  [ -f "$source" ] || { echo "source not found: $source" >&2; exit 1; }
done
KIT_INCLUDE=(-isystem "$NOZCAM_JPEG_KIT/include")
JPEG_FLAGS=(-O2 -fexceptions -ffp-contract=off "${KIT_INCLUDE[@]}")

FLAGS=$(find "$BD" -path "*executor_runner.dir/flags.make" | head -1)
LINK=$(find "$BD" -name link.txt -path "*executor_runner*" | head -1)
BUILD_GENERATOR=
COMPILE_ARGS=()
LINK_FLAGS=()
LIB_ARGS=()
if [ -n "$FLAGS" ] && [ -n "$LINK" ]; then
  BUILD_GENERATOR=makefiles
  get () { grep -E "^$1 = " "$FLAGS" | sed "s/^$1 = //"; }
  DEFS=$(get CXX_DEFINES)
  # ExecuTorch's own generated flags use -I for all dependency headers. Mark
  # those external directories as system includes so -Werror below checks
  # PiNozCam source without failing on diagnostics inside dependency headers.
  INCS=$(get CXX_INCLUDES | sed 's/-I/-isystem /g')
  CFLAGS=$(get CXX_FLAGS)
elif [ -f "$BD/build.ninja" ] && [ -f "$BD/compile_commands.json" ]; then
  BUILD_GENERATOR=ninja
  NINJA=$(sed -n 's/^CMAKE_MAKE_PROGRAM:[^=]*=//p' "$BD/CMakeCache.txt" | head -1)
  if [ -z "$NINJA" ] || [ ! -x "$NINJA" ]; then
    NINJA=$(command -v ninja || true)
  fi
  if [ -z "$NINJA" ] || [ ! -x "$NINJA" ]; then
    echo "Ninja executable not found for $BD" >&2
    exit 1
  fi

  # Emit NUL-delimited shell arguments so paths containing spaces remain one
  # argument. compile_commands.json supplies the exact runner compile flags;
  # `ninja -t commands` supplies its final ordered archive list.
  extract_ninja_args() {
    python3 - "$1" "$BD" "$NINJA" <<'PY'
import json
import os
import shlex
import subprocess
import sys

mode, build_dir, ninja = sys.argv[1:]


def emit(items):
    for item in items:
        sys.stdout.buffer.write(os.fsencode(item) + b"\0")


if mode == "compile":
    with open(os.path.join(build_dir, "compile_commands.json"), encoding="utf-8") as source:
        entries = json.load(source)
    entry = next(
        (item for item in entries if item["file"].endswith("/executor_runner.cpp")),
        None,
    )
    if entry is None:
        raise SystemExit("executor_runner.cpp is absent from compile_commands.json")
    args = entry.get("arguments") or shlex.split(entry["command"])
    result = []
    skip_next = False
    for index, arg in enumerate(args[1:]):
        if skip_next:
            skip_next = False
            continue
        if arg in ("-o", "-c", "-MT", "-MF"):
            skip_next = True
            continue
        if arg in ("-MD", "-MMD") or arg == entry["file"]:
            continue
        if arg == "-I":
            result.append("-isystem")
        elif arg.startswith("-I"):
            result.extend(("-isystem", arg[2:]))
        else:
            result.append(arg)
    emit(result)
elif mode in ("link-flags", "libraries"):
    output = subprocess.check_output(
        [ninja, "-C", build_dir, "-t", "commands", "executor_runner"],
        text=True,
    )
    candidates = [
        line for line in output.splitlines()
        if " -o executor_runner " in line and ("g++" in line or "c++" in line)
    ]
    if not candidates:
        raise SystemExit("executor_runner link command is absent from Ninja metadata")
    tokens = shlex.split(candidates[-1])
    compiler_index = next(
        index for index, token in enumerate(tokens)
        if os.path.basename(token) in ("g++", "c++", "clang++")
    )
    tokens = tokens[compiler_index + 1 :]
    clean = []
    skip_next = False
    for token in tokens:
        if token in ("&&", ":"):
            break
        if skip_next:
            skip_next = False
            continue
        if token == "-o":
            skip_next = True
            continue
        if token.endswith(".o") or token == "-static":
            continue
        clean.append(token)
    first_library = next(
        (
            index for index, token in enumerate(clean)
            if token.endswith(".a") or token.startswith("-l")
            or token == "-Wl,--whole-archive"
        ),
        len(clean),
    )
    emit(clean[:first_library] if mode == "link-flags" else clean[first_library:])
else:
    raise SystemExit(f"unknown extraction mode: {mode}")
PY
  }
  mapfile -d '' -t COMPILE_ARGS < <(extract_ninja_args compile)
  mapfile -d '' -t LINK_FLAGS < <(extract_ninja_args link-flags)
  mapfile -d '' -t LIB_ARGS < <(extract_ninja_args libraries)
  if [ "${#COMPILE_ARGS[@]}" -eq 0 ] || [ "${#LIB_ARGS[@]}" -eq 0 ]; then
    echo "incomplete executor_runner arguments in Ninja metadata" >&2
    exit 1
  fi
else
  echo "no supported executor_runner build metadata under $BD" >&2
  echo "Expected flags.make/link.txt or build.ninja/compile_commands.json." >&2
  exit 1
fi
# Release builds must reject warnings from both the protocol loop and the
# postprocessor. These flags do not alter generated code; they turn compiler
# diagnostics into a reproducible build gate on every target toolchain.
# The JSON buffer is sized from the validated canvas coordinate range. GCC's
# conservative generic-double analysis cannot see that bound and emits a
# false format-truncation warning for the four-value snprintf.
WARN_FLAGS="-Wall -Wextra -Werror -Wno-format-truncation"

OUT=${NOZCAM_DAEMON_OUT:-$BD/nozcam_daemon}
OBJ=${NOZCAM_OBJ_DIR:-$BD/nozcam_daemon_objs}
# The link below runs from inside the build directory.
case "$OUT" in /*) ;; *) OUT=$PWD/$OUT ;; esac
case "$OBJ" in /*) ;; *) OBJ=$PWD/$OBJ ;; esac
mkdir -p "$OBJ" "$(dirname "$OUT")"
# Only the objects compiled by this run are linked, by name. Linking
# "$OBJ"/*.o once meant that an object left behind by an earlier build --
# for example a Winograd object in a plain build -- was linked silently.
# Every name this script can produce is removed first, nothing else.
rm -f "$OBJ/nozcam_daemon.o" "$OBJ/nozcam_postprocess.o" \
      "$OBJ/nozcam_affinity.o" "$OBJ/wino_int8.o" "$OBJ/op_wino_conv3x3_int8.o" \
      "$OBJ/nozcam_vision.o" "$OBJ/nozcam_vision_protocol.o" \
      "$OBJ/nozcam_sampler.o"
OBJS=()
echo "=== compile (${ARCH}, winograd=${NOZCAM_WINOGRAD}, jpeg kit=${NOZCAM_JPEG_KIT}) ==="
# compile_own <source> [extra flags]: PiNozCam source, warnings are errors.
compile_own() {
  local src=$1 o
  shift
  o="$OBJ/$(basename "${src%.cpp}").o"
  echo "  $(basename "$src")"
  if [ "$BUILD_GENERATOR" = ninja ]; then
    # shellcheck disable=SC2086
    "$CXX" "${COMPILE_ARGS[@]}" $WARN_FLAGS -I"$INC_DIR" -std=c++17 "$@" \
      -c "$src" -o "$o"
  else
    # shellcheck disable=SC2086
    $CXX $DEFS $INCS $CFLAGS $WARN_FLAGS -I"$INC_DIR" -std=c++17 "$@" \
      -c "$src" -o "$o"
  fi
  OBJS+=("$o")
}
# The daemon source includes pzcrop.h through nozcam_vision.h, hence the
# kit's headers; it keeps the runner's own optimisation flags.
compile_own "$SRC_DAEMON" "${KIT_INCLUDE[@]}"
compile_own "$SRC_POST"
compile_own "$SRC_AFF"
for src in "${JPEG_SOURCES[@]}"; do
  compile_own "$src" "${JPEG_FLAGS[@]}"
done
# Third-party-derived kernel code: compiled with the runner's flags plus the
# validated operator flags, but without -Werror.
for src in "${WINO_SOURCES[@]}"; do
  o="$OBJ/$(basename "${src%.cpp}").o"
  echo "  winograd/$(basename "$src")"
  if [ "$BUILD_GENERATOR" = ninja ]; then
    "$CXX" "${COMPILE_ARGS[@]}" "${WINO_FLAGS[@]}" -c "$src" -o "$o"
  else
    # shellcheck disable=SC2086
    $CXX $DEFS $INCS $CFLAGS "${WINO_FLAGS[@]}" -c "$src" -o "$o"
  fi
  OBJS+=("$o")
done
# The wino8 operator: the runner's flags plus the operator's validated
# flags; +dotprod for the kernel file only. Its stale objects go first, for
# the same reason as those above.
rm -f "$OBJ/wino8.o" "$OBJ/op_wino8.o"
for src in "${WINO8_SOURCES[@]}"; do
  o="$OBJ/$(basename "${src%.cpp}").o"
  extra=()
  if [ "$(basename "$src")" = wino8.cpp ]; then
    extra=(-march=armv8.2-a+dotprod)
  fi
  echo "  wino8/$(basename "$src") ${extra[*]}"
  if [ "$BUILD_GENERATOR" = ninja ]; then
    "$CXX" "${COMPILE_ARGS[@]}" "${WINO8_FLAGS[@]}" "${extra[@]}" -c "$src" -o "$o"
  else
    # shellcheck disable=SC2086
    $CXX $DEFS $INCS $CFLAGS "${WINO8_FLAGS[@]}" "${extra[@]}" -c "$src" -o "$o"
  fi
  OBJS+=("$o")
done

echo "=== link (reusing executor_runner's library list) ==="
# link.txt looks like: <CXX> <flags> -o <out> <objs...> <libs...>
# Drop its own -o and .o entries and substitute ours. -static is dropped
# here and re-added below with the stack flag, so both end up on the line
# exactly once.
if [ "$BUILD_GENERATOR" = makefiles ]; then
  LIBS=$(tr ' ' '\n' < "$LINK" | awk '
    /^-o$/ {skip=1; next} skip==1 {skip=0; next}
    /\.o$/ {next}
    /executor_runner/ {next}
    /^-static$/ {next}
    NR==1 {next}
    {print}' | tr '\n' ' ')
  LDFLAGS=$(head -1 "$LINK" | grep -oE '(--sysroot=[^ ]+|-mfpu=[^ ]+|-mfloat-abi=[^ ]+|-Wl,[^ ]+|-O[0-9]|-pthread)' | tr '\n' ' ')
fi

#  -z noexecstack is not optional. Several XNNPACK aarch32 assembly
# objects carry no .note.GNU-stack section, and the linker's fallback for
# that is to mark the whole program's stack executable: the armhf binary
# came out with GNU_STACK RWE. Nothing here needs an executable stack, and
# on a hardened kernel it is the difference between running and not. The
# linker says so itself during the link:
#   "missing .note.GNU-stack section implies executable stack"
if [[ "$ARCH" == *-vulkan ]]; then
  # Vulkan loads the board vendor's ICD at runtime through Volk/dlopen.
  # A fully static executable cannot do that; keep libstdc++/glibc dynamic,
  # exactly like executor_runner from this same build tree.
  if [ "$BUILD_GENERATOR" = ninja ]; then
    LINK_FLAGS+=("-Wl,-z,noexecstack")
  else
    LDFLAGS="$LDFLAGS -Wl,-z,noexecstack"
  fi
else
  if [ "$BUILD_GENERATOR" = ninja ]; then
    LINK_FLAGS+=("-static" "-Wl,-z,noexecstack")
  else
    LDFLAGS="$LDFLAGS -static -Wl,-z,noexecstack"
  fi
fi

#  The library paths inside link.txt are relative to the build directory,
# so the link has to happen there or it is a wall of "cannot find
# libexecutorch.a".
cd "$BD"
#  executor_runner's link.txt has no extension_data_loader -- it uses a
# different loader. The daemon uses FileDataLoader and MmapDataLoader
# (NOZCAM_MODEL_LOAD), so the archive must be added explicitly or the link
# fails with "undefined reference to vtable for ...DataLoader". The bootstrap
# scripts build the extension_data_loader target for this. executor_runner's
# own copy of file_data_loader.cpp.o is not enough: it has no MmapDataLoader.
DL=$(find "$BD" -name libextension_data_loader.a | head -1)
[ -n "$DL" ] || {
  echo "libextension_data_loader.a not found under $BD;" \
       "build the extension_data_loader target (the bootstrap scripts do)"
  exit 1
}
DL_ARGS=("-Wl,--whole-archive" "$DL" "-Wl,--no-whole-archive")
if [ "$BUILD_GENERATOR" = ninja ]; then
  "$CXX" "${LINK_FLAGS[@]}" -o "$OUT" "${OBJS[@]}" \
    "${JPEG_LIBS[@]}" "${DL_ARGS[@]}" "${LIB_ARGS[@]}"
else
  # shellcheck disable=SC2086
  $CXX $LDFLAGS -o "$OUT" "${OBJS[@]}" \
    "${JPEG_LIBS[@]}" "${DL_ARGS[@]}" $LIBS
fi
echo "=== result ==="
ls -la "$OUT"
file -b "$OUT" | cut -c1-78
DYNAMIC_GLIBC=$(nm -D "$OUT" 2>/dev/null | grep -c GLIBC || true)
if [[ "$ARCH" == *-vulkan ]]; then
  echo "  dynamic GLIBC symbols: ${DYNAMIC_GLIBC:-0} (expected for Vulkan)"
else
  echo "  dynamic GLIBC symbols (want 0): ${DYNAMIC_GLIBC:-0}"
fi

#  A real assertion: parse the GNU_STACK line and EXIT NON-ZERO if the
# stack is executable. An earlier version did `grep -A1 GNU_STACK | tail -1`,
# which read the FOLLOWING segment (GNU_RELRO) because GNU_STACK's flags are
# on its own line -- so it was checking the wrong thing -- and its failure
# branch only echoed, leaving the script's exit status 0. A check that
# cannot fail the build is not a check.
#
# readelf -lW prints, on one line:
#   GNU_STACK  0x000000 0x00000000 0x00000000 0x00000 0x00000 RW  0x10
# so the flags are the field after the two sizes.
STACK_LINE=$(readelf -lW "$OUT" | grep -E '^\s*GNU_STACK' | head -1)
[ -n "$STACK_LINE" ] || { echo "  FAIL: no GNU_STACK segment found"; exit 1; }
STACK_FLAGS=$(echo "$STACK_LINE" | grep -oE '\b[RWE]{1,3}\b[[:space:]]+0x' \
              | grep -oE '^[RWE]{1,3}')
echo "  stack flags: ${STACK_FLAGS:-?}"
case "$STACK_FLAGS" in
  *E*) echo "  FAIL: executable stack (GNU_STACK $STACK_FLAGS)."
       echo "        -Wl,-z,noexecstack did not take effect."
       exit 1 ;;
  RW)  echo "  ok: stack is RW, not executable" ;;
  *)   echo "  FAIL: unexpected GNU_STACK flags '$STACK_FLAGS'"; exit 1 ;;
esac

# The wino8 operator: the same two-way check as for the Winograd operator
# below.
if grep -aq 'wino8_conv3x3_nhwc.out' "$OUT"; then
  HAS_WINO8=1
else
  HAS_WINO8=0
fi
if [ "$HAS_WINO8" != "$NOZCAM_WINO8" ]; then
  echo "  FAIL: wino8 operator present=$HAS_WINO8, requested=$NOZCAM_WINO8"
  exit 1
fi
echo "  ok: wino8 operator present=$HAS_WINO8"
# The operator registers from a static initialiser; a link that dropped it
# would load plain models and fail only on the Winograd model, on a user's
# board. The registered name is a string in the binary, so check it both ways.
if grep -aq 'wino_conv3x3_int8_nhwc.out' "$OUT"; then
  HAS_WINOGRAD=1
else
  HAS_WINOGRAD=0
fi
if [ "$HAS_WINOGRAD" != "$NOZCAM_WINOGRAD" ]; then
  echo "  FAIL: Winograd operator present=$HAS_WINOGRAD, requested=$NOZCAM_WINOGRAD"
  exit 1
fi
echo "  ok: Winograd operator present=$HAS_WINOGRAD"
