#!/usr/bin/env bash
# Build the BPU daemon of the RDK X5. NOZCAM_JPEG_KIT names the
# libjpeg-turbo link kit, see ../common/build_vendor_common.sh.
#
# DNN_ROOT is where D-Robotics' packages hobot-dnn and hobot-multimedia are
# installed: "" (the default) on the board, or the directory both .deb files
# were unpacked into (.github/workflows/build-rdkx5-runtime.yml pins them).
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
CXX=${CXX:-g++}
OUT=${OUT:-$HERE/nozcam_drobotics_daemon}
OBJ_DIR=${OBJ_DIR:-$HERE/.build}
DNN_ROOT=${DNN_ROOT:-}

for file in usr/include/dnn/hb_dnn.h usr/lib/libdnn.so \
    usr/hobot/lib/libhbmem.so.1; do
  if [ ! -e "$DNN_ROOT/$file" ]; then
    echo "missing from the BPU SDK: $DNN_ROOT/$file" >&2
    exit 1
  fi
done

# shellcheck source=src/common/build_vendor_common.sh
. "$HERE/../common/build_vendor_common.sh"
CXXFLAGS=(-O2 -std=c++17 -Wall -Wextra -Werror -I"$HERE/../common")
compile_vendor_common "$OBJ_DIR" "$CXX" "${CXXFLAGS[@]}"
# -rpath-link only tells the linker where libdnn's own dependencies are; the
# rpath names the board's directories.
"$CXX" "${CXXFLAGS[@]}" -Wno-format-truncation -I"$DNN_ROOT/usr/include" \
  "$HERE/nozcam_drobotics_daemon.cpp" "${VENDOR_OBJS[@]}" \
  "${VENDOR_LIBS[@]}" \
  -L"$DNN_ROOT/usr/lib" \
  -Wl,-rpath-link,"$DNN_ROOT/usr/lib:$DNN_ROOT/usr/hobot/lib" \
  -Wl,-rpath,/usr/lib:/usr/hobot/lib \
  -ldnn -pthread -lm -Wl,-z,noexecstack -o "$OUT"

echo "built: $OUT"
file "$OUT"
