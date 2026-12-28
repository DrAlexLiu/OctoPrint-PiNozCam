#!/usr/bin/env bash
# Apply PiNozCam's XNNPACK patches to an ExecuTorch checkout.
#
#   apply_xnnpack_patches.sh <executorch-root>
#
# The XNNPACK submodule must be at the commit pinned by ExecuTorch v1.6.0.
# Patches are listed in patches/xnnpack/SERIES and stack: each one is made on
# top of all earlier ones. Re-running is safe: the patches that are already
# applied are detected and skipped, and the rest are applied. A tree that is
# neither pristine nor patched by a leading part of SERIES stops the build.
# Nothing in the tree is deleted.
#
#   0001 A3: when the L2 is the last-level cache and threads share it, cap
#        the GEMM nc tile so the concurrently live weight slices fit.
#   0002 A2: FC-only qs8-qc8w GEMM config using the 2x8c4s2 kernels, active
#        only on Cortex-A72 in 32-bit mode.
#   0003 A2b: the base qs8-qc8w GEMM and IGEMM configs use the 1x8c4s2 /
#        2x8c4s2 kernels on Cortex-A72 in 32-bit mode (convolutions too).
#   0004 A4: convolutions with few input channels per group (the 3-channel
#        7x7 stem) use the kr=1 aarch32 assembly kernels on Cortex-A72 in
#        32-bit mode instead of padding the channels to the k block.
#   0005 A5: a convolution with at most 4 input channels and no horizontal
#        padding (the stem of a model that pads its input itself, "wpad")
#        runs as a kernel_width-1 IGEMM over kernel_width * Cin channels.
set -euo pipefail
if [ "$#" -ne 1 ]; then
  echo "usage: $0 <executorch-root>" >&2
  exit 2
fi
ET_ROOT=$1
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
PATCH_DIR="$SCRIPT_DIR/patches/xnnpack"
XNNPACK_DIR="$ET_ROOT/backends/xnnpack/third-party/XNNPACK"
XNNPACK_COMMIT=92a7ad501b9516f9fecae119e0146dd1f58e54c1

actual=$(git -C "$XNNPACK_DIR" rev-parse HEAD)
if [ "$actual" != "$XNNPACK_COMMIT" ]; then
  echo "XNNPACK commit mismatch: $actual (expected $XNNPACK_COMMIT)" >&2
  exit 1
fi
names=()
while IFS= read -r name; do
  case "$name" in ''|'#'*) continue ;; esac
  [ -f "$PATCH_DIR/$name" ] || { echo "XNNPACK patch not found: $PATCH_DIR/$name" >&2; exit 1; }
  names+=("$name")
done < "$PATCH_DIR/SERIES"
[ "${#names[@]}" -gt 0 ] || { echo "no XNNPACK patches listed in SERIES" >&2; exit 1; }

# Stacked patches share context lines, so "is patch i applied?" cannot be
# asked of one patch alone once a later one is applied. Instead find the
# largest k such that the first k patches are applied: copy the touched
# files to a scratch directory, reverse patches k..1 there and compare the
# result with the pinned commit. Only the scratch copy is written.
touched=()
while IFS= read -r path; do touched+=("$path"); done < <(
  for name in "${names[@]}"; do
    sed -n 's#^diff --git a/\([^ ]*\) b/.*#\1#p' "$PATCH_DIR/$name"
  done | sort -u)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT    # the scratch copy only
leading_applied() {  # $1 = k; succeeds if exactly patches 1..k are applied
  local k=$1 dir="$scratch/$1" path i
  mkdir -p "$dir"
  for path in "${touched[@]}"; do
    if [ -e "$XNNPACK_DIR/$path" ]; then
      mkdir -p "$dir/$(dirname "$path")"
      cp -p "$XNNPACK_DIR/$path" "$dir/$path"
    fi
  done
  for ((i = k - 1; i >= 0; i--)); do
    # GIT_CEILING_DIRECTORIES keeps git apply from finding a repository
    # above the scratch directory, so it patches plain files.
    (cd "$dir" && GIT_CEILING_DIRECTORIES="$scratch" \
      git apply --reverse "$PATCH_DIR/${names[i]}") >/dev/null 2>&1 || return 1
  done
  for path in "${touched[@]}"; do
    if git -C "$XNNPACK_DIR" cat-file -e "$XNNPACK_COMMIT:$path" 2>/dev/null; then
      [ -f "$dir/$path" ] || return 1
      git -C "$XNNPACK_DIR" show "$XNNPACK_COMMIT:$path" | cmp -s - "$dir/$path" || return 1
    else
      [ ! -e "$dir/$path" ] || return 1
    fi
  done
}
applied=-1
for ((k = ${#names[@]}; k >= 0; k--)); do
  if leading_applied "$k"; then applied=$k; break; fi
done
if [ "$applied" -lt 0 ]; then
  echo "XNNPACK tree has changes that are not the first patches of SERIES:" >&2
  git -C "$XNNPACK_DIR" status --short -- "${touched[@]}" >&2
  exit 1
fi
for ((i = 0; i < ${#names[@]}; i++)); do
  name=${names[i]}
  if [ "$i" -lt "$applied" ]; then
    echo "XNNPACK patch already applied: $name"
  elif git -C "$XNNPACK_DIR" apply --check "$PATCH_DIR/$name"; then
    git -C "$XNNPACK_DIR" apply "$PATCH_DIR/$name"
    echo "XNNPACK patch applied: $name"
  else
    echo "XNNPACK patch does not apply to $XNNPACK_COMMIT: $name" >&2
    exit 1
  fi
done
git -C "$XNNPACK_DIR" diff --check
# One digest of the patched tree state for the build log.
echo "XNNPACK patched diff sha256: $(git -C "$XNNPACK_DIR" diff | sha256sum | cut -d' ' -f1)"
