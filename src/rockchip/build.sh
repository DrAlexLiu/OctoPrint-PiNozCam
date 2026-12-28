#!/usr/bin/env bash
# Build the RKNN daemon with the board's own SDK. NOZCAM_JPEG_KIT names the
# libjpeg-turbo link kit, see ../common/build_vendor_common.sh.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
CXX=${CXX:-g++}
OUT=${OUT:-$HERE/nozcam_rockchip_daemon}
OBJ_DIR=${OBJ_DIR:-$HERE/.build}
RKNN_INCLUDE_DIR=${RKNN_INCLUDE_DIR:-/usr/include}

if [ ! -f "$RKNN_INCLUDE_DIR/rknn_api.h" ]; then
  echo "rknn_api.h not found under $RKNN_INCLUDE_DIR" >&2
  echo "Set RKNN_INCLUDE_DIR to the official RKNN SDK include directory." >&2
  exit 1
fi

if [ -z "${RKNN_LIB_DIR:-}" ]; then
  for candidate in /usr/lib/aarch64-linux-gnu /usr/lib /usr/local/lib; do
    if [ -e "$candidate/librknnrt.so" ]; then
      RKNN_LIB_DIR=$candidate
      break
    fi
  done
fi
if [ -z "${RKNN_LIB_DIR:-}" ] || [ ! -e "$RKNN_LIB_DIR/librknnrt.so" ]; then
  echo "librknnrt.so not found; set RKNN_LIB_DIR." >&2
  exit 1
fi

# shellcheck source=src/common/build_vendor_common.sh
. "$HERE/../common/build_vendor_common.sh"
CXXFLAGS=(-O2 -std=c++17 -Wall -Wextra -Werror -I"$HERE/../common")
compile_vendor_common "$OBJ_DIR" "$CXX" "${CXXFLAGS[@]}"
"$CXX" "${CXXFLAGS[@]}" -I"$RKNN_INCLUDE_DIR" \
  "$HERE/nozcam_rockchip_daemon.cpp" "${VENDOR_OBJS[@]}" \
  "${VENDOR_LIBS[@]}" \
  -L"$RKNN_LIB_DIR" -lrknnrt -pthread -Wl,-z,noexecstack -o "$OUT"

echo "built: $OUT"
file "$OUT"
