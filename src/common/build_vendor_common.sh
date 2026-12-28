# Sourced by the build scripts of the vendor NPU daemons (rockchip,
# allwinner, drobotics, ascend): the sources they share.
#
#   compile_vendor_common <object dir> <C++ compiler> [flags...]
#
# compiles them and sets VENDOR_OBJS and VENDOR_LIBS for the link, which also
# needs -pthread.
#
# NOZCAM_JPEG_KIT=DIR, required, is the static link kit src/pzcrop/build.sh
# writes for the same target (artifacts/link/pzcrop-<target>): libjpeg-turbo
# and the sharpness score. Every daemon decodes and scores the camera's
# pictures with it (src/PROTOCOL.md, "Native vision").

compile_vendor_common() {
  local objects=$1 compiler=$2 common name file
  local kit=${NOZCAM_JPEG_KIT:?set it to the link kit of src/pzcrop/build.sh}
  shift 2
  common=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
  VENDOR_OBJS=()
  VENDOR_LIBS=("$kit/lib/pzcrop.o" "$kit/lib/libjpeg.a")
  for file in "${VENDOR_LIBS[@]}" "$kit/include/jpeglib.h" \
      "$kit/include/pzcrop.h"; do
    [ -f "$file" ] || { echo "not a link kit, missing: $file" >&2; return 1; }
  done
  mkdir -p "$objects"
  for name in nozcam_postprocess nozcam_affinity; do
    "$compiler" "$@" -c "$common/$name.cpp" -o "$objects/$name.o" || return 1
    VENDOR_OBJS+=("$objects/$name.o")
  done
  # -ffp-contract=off: the resize weights are computed in doubles and must
  # round like Pillow's (no fused multiply-add). Not for the postprocess,
  # which keeps the flags it always had.
  for name in nozcam_vendor_daemon nozcam_vision nozcam_vision_protocol \
      nozcam_sampler; do
    "$compiler" "$@" -ffp-contract=off -isystem "$kit/include" \
      -c "$common/$name.cpp" -o "$objects/$name.o" || return 1
    VENDOR_OBJS+=("$objects/$name.o")
  done
}
