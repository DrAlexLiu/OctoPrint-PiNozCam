#!/usr/bin/env bash
# Build the static link kit of the native daemons for one target: the
# Pillow-exact sharpness score (pzcrop.o) and libjpeg-turbo.
#
#   build.sh <armhf|aarch64|x86_64|macos_arm64> <work-root> <artifact-root>
#
# Writes <artifact-root>/link/pzcrop-<target>/ (never packaged): lib/pzcrop.o,
# lib/libjpeg.a, include/ (pzcrop.h and the libjpeg headers) and licenses/,
# for a C++ program that links the score code and the decoder
# (src/common/nozcam_vision.cpp and the native daemons).
#
# Toolchain: the one the target's CPU daemon is built with in CI
# (ARMHF: Ubuntu 24.04 crossbuild-essential-armhf; AArch64: native gcc on
# ubuntu-22.04-arm; x86_64: native gcc on ubuntu-24.04 plus nasm; macOS:
# Apple clang on an Apple Silicon Mac). CC overrides the compiler; JOBS the
# build parallelism.
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "usage: $0 <armhf|aarch64|x86_64|macos_arm64> <work-root>" \
    "<artifact-root>" >&2
  exit 2
fi
TARGET=$1
mkdir -p "$2" "$3"
WORK_ROOT=$(cd "$2" && pwd)
ARTIFACT_ROOT=$(cd "$3" && pwd)
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
JOBS=${JOBS:-$(getconf _NPROCESSORS_ONLN)}

LJT_VERSION=3.1.4.1
LJT_SHA256=ecae8008e2cc9ade2f2c1bb9d5e6d4fb73e7c433866a056bd82980741571a022
LJT_URL=https://github.com/libjpeg-turbo/libjpeg-turbo/releases/download/$LJT_VERSION/libjpeg-turbo-$LJT_VERSION.tar.gz

HOST=$(uname -m)
# NEON_INTRINSICS=ON: with GCC older than 12 (the AArch64 CI runner)
# libjpeg-turbo would take its assembly IDCT instead. Both decode a valid
# JPEG alike, but coefficients that overflow in a damaged one give other
# pixels than Pillow, whose wheels use the intrinsics.
NEON_OPTION=-DNEON_INTRINSICS=ON
DEFAULT_CC=gcc
sha256() { sha256sum "$@"; }
case $TARGET in
  armhf)
    # Every armhf board PiNozCam supports is ARMv7 with NEON (the daemon
    # is built for the same); the score code and libjpeg-turbo both use it.
    PREFIX=arm-linux-gnueabihf-
    PROC=armv7l
    ARCH_FLAGS="-march=armv7-a -mfpu=neon -mfloat-abi=hard" ;;
  aarch64)
    if [ "$HOST" = aarch64 ]; then PREFIX=; else PREFIX=aarch64-linux-gnu-; fi
    PROC=aarch64
    ARCH_FLAGS= ;;
  x86_64)
    if [ "$HOST" = x86_64 ]; then PREFIX=; else PREFIX=x86_64-linux-gnu-; fi
    PROC=x86_64
    NEON_OPTION=
    ARCH_FLAGS= ;;
  macos_arm64)
    if [ "$(uname -s)" != Darwin ] || [ "$HOST" != arm64 ]; then
      echo "macos_arm64 is built on an Apple Silicon Mac" >&2
      exit 2
    fi
    PREFIX=
    PROC=arm64
    ARCH_FLAGS=
    DEFAULT_CC=clang
    sha256() { shasum -a 256 "$@"; } ;;
  *)
    echo "unknown target: $TARGET" >&2
    exit 2 ;;
esac
CC=${CC:-${PREFIX}$DEFAULT_CC}
SHA_TOOL=sha256sum
if [ "$TARGET" = macos_arm64 ]; then SHA_TOOL=shasum; fi
for command in "$CC" cmake tar "$SHA_TOOL"; do
  command -v "$command" >/dev/null || {
    echo "required build command is missing: $command" >&2
    exit 1
  }
done
if [ "$TARGET" = x86_64 ]; then
  command -v nasm >/dev/null || command -v yasm >/dev/null || {
    echo "libjpeg-turbo's x86-64 SIMD needs nasm or yasm" >&2
    exit 1
  }
fi

TARBALL="$WORK_ROOT/libjpeg-turbo-$LJT_VERSION.tar.gz"
if [ ! -f "$TARBALL" ]; then
  command -v curl >/dev/null || {
    echo "curl is needed to fetch $LJT_URL" >&2
    exit 1
  }
  curl --fail --location --silent --show-error --retry 3 \
    --output "$TARBALL.part" "$LJT_URL"
  mv "$TARBALL.part" "$TARBALL"
fi
echo "$LJT_SHA256  $TARBALL" | sha256 --check --strict

BUILD="$WORK_ROOT/pzcrop-$TARGET"
SRC="$BUILD/libjpeg-turbo-$LJT_VERSION"
LJT_BUILD="$BUILD/ljt-build"
LJT_PREFIX="$BUILD/ljt-install"
mkdir -p "$BUILD"
if [ ! -f "$LJT_PREFIX/lib/libjpeg.a" ]; then
  if [ ! -d "$SRC" ]; then
    tar -xzf "$TARBALL" -C "$BUILD"
  fi
  # Static, position independent (the GPU and NPU daemons are PIE), SIMD
  # required (REQUIRE_SIMD fails the configure step instead of silently
  # building the slow C paths). The JPEG-8 API, TurboJPEG, arithmetic
  # coding, tools and tests are not needed.
  PLATFORM=(-DCMAKE_SYSTEM_NAME=Linux -DCMAKE_SYSTEM_PROCESSOR="$PROC")
  if [ "$TARGET" = macos_arm64 ]; then
    # A native build: naming the system would make it a cross build.
    PLATFORM=(-DCMAKE_OSX_ARCHITECTURES="$PROC")
  fi
  cmake -S "$SRC" -B "$LJT_BUILD" \
    -DCMAKE_BUILD_TYPE=Release \
    "${PLATFORM[@]}" \
    -DCMAKE_C_COMPILER="$CC" \
    -DCMAKE_C_FLAGS="$ARCH_FLAGS" \
    -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
    -DCMAKE_INSTALL_PREFIX="$LJT_PREFIX" \
    -DCMAKE_INSTALL_LIBDIR=lib \
    -DENABLE_SHARED=OFF -DENABLE_STATIC=ON \
    -DWITH_SIMD=ON -DREQUIRE_SIMD=ON ${NEON_OPTION:+"$NEON_OPTION"} \
    -DWITH_TURBOJPEG=OFF -DWITH_ARITH_DEC=OFF -DWITH_ARITH_ENC=OFF \
    -DWITH_TOOLS=OFF -DWITH_TESTS=OFF
  cmake --build "$LJT_BUILD" --parallel "$JOBS"
  cmake --install "$LJT_BUILD"
fi
grep -q '^#define WITH_SIMD' "$LJT_BUILD/jconfigint.h" || {
  echo "libjpeg-turbo was configured without SIMD" >&2
  exit 1
}

# -ffp-contract=off: _gaussian_blur_radius must round like Pillow's build
# (no fused multiply-add), or the blur weights could change.
KIT="$ARTIFACT_ROOT/link/pzcrop-$TARGET"
mkdir -p "$KIT/lib" "$KIT/include" "$KIT/licenses"
# shellcheck disable=SC2086
"$CC" -std=c99 -O2 $ARCH_FLAGS -fPIC -fvisibility=hidden -ffp-contract=off \
  -Wall -Wextra -Werror -I"$LJT_PREFIX/include" \
  -c "$SCRIPT_DIR/pzcrop.c" -o "$KIT/lib/pzcrop.o"
# Static linking keeps the IJG notice and the libjpeg-turbo licence
# obligations: they are in licenses/ here and in THIRD_PARTY_LICENSES/ of
# every Wheel.
cp "$LJT_PREFIX/lib/libjpeg.a" "$KIT/lib/libjpeg.a"
cp "$SCRIPT_DIR/pzcrop.h" "$LJT_PREFIX/include/jpeglib.h" \
  "$LJT_PREFIX/include/jconfig.h" "$LJT_PREFIX/include/jmorecfg.h" \
  "$LJT_PREFIX/include/jerror.h" "$KIT/include/"
if [ ! -f "$SRC/LICENSE.md" ] || [ ! -f "$SRC/README.ijg" ]; then
  tar -xzf "$TARBALL" -C "$BUILD" "libjpeg-turbo-$LJT_VERSION/LICENSE.md" \
    "libjpeg-turbo-$LJT_VERSION/README.ijg"
fi
cp "$SRC/LICENSE.md" "$KIT/licenses/libjpeg-turbo.LICENSE.md"
cp "$SRC/README.ijg" "$KIT/licenses/libjpeg-turbo.README.ijg"
printf 'libjpeg-turbo %s %s\n' "$LJT_VERSION" "$LJT_SHA256" >"$KIT/VERSION"
sha256 "$KIT/lib/pzcrop.o" "$KIT/lib/libjpeg.a"
