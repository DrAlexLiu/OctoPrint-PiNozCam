# pzcrop: frame sharpness from a crop decode

`pzcrop.c` scores how sharp a camera JPEG is without decoding the whole
frame. It decodes only a crop (256x256 in the product) with libjpeg-turbo
(`jpeg_crop_scanline` + `jpeg_skip_scanlines`, stopping after the crop's last
row) and computes the plugin's score on it: `convert("L")`,
`GaussianBlur(1)`, mean absolute difference. The result is bit-identical to
`pinozcam/image.py` `measure_sharpness` on the same crop, so every camera
frame can be scored instead of sampling one every 200 ms.

It is compiled into the native daemons, whose scoring thread uses it for the
sampling channel (`src/PROTOCOL.md`), through `src/common/nozcam_vision.cpp`.
The plugin loads no library. Without a sampling channel, and for a frame that
gets no score here, the plugin decodes and scores with Pillow, at most once
per `frameSampleInterval`.

## Files

| File | Purpose |
|---|---|
| `pzcrop.h` | the C API (`pzcs_new`, `pzcs_free`, `pzcs_score_rect`, two functions for tests) |
| `pzcrop.c` | the implementation, plain C99, NEON on ARM |
| `build.sh` | builds libjpeg-turbo (static) and the link kit of the daemons |

One handle per thread. `pzcs_score_rect` takes the JPEG bytes, the crop as a
rectangle of the source frame, and whether the vertical passes run first (as
after a 90 degree rotation; a mirror does not change the score). Return codes:
0 ok, -1 decode error, bad arguments or out of memory, -2 unsupported JPEG
(progressive, arithmetic, lossless, CMYK/YCCK, 12-bit, one scan per component,
more than 8192 x 8192 pixels, or not a JPEG). When the JPEG has restart
markers, entropy decoding starts at the one above the crop; that is only
faster and never changes the score. libjpeg may buffer at most 32 MB per
handle (`max_memory_to_use`); beyond that a call fails with -1.

## Building

```bash
# ARMHF (Ubuntu 24.04 + crossbuild-essential-armhf, as the ARMHF daemon)
bash src/pzcrop/build.sh armhf /tmp/pzcrop-work /tmp/pzcrop-kit
# AArch64 (native gcc, e.g. ubuntu-22.04-arm, as the AArch64 daemon)
bash src/pzcrop/build.sh aarch64 /tmp/pzcrop-work /tmp/pzcrop-kit
# x86-64 (native gcc + nasm)
bash src/pzcrop/build.sh x86_64 /tmp/pzcrop-work /tmp/pzcrop-kit
# macOS (Apple clang on an Apple Silicon Mac)
bash src/pzcrop/build.sh macos_arm64 /tmp/pzcrop-work /tmp/pzcrop-kit
```

`build.sh` downloads libjpeg-turbo 3.1.4.1 (pinned SHA-256), builds it static
and position independent with SIMD required (`REQUIRE_SIMD`), and writes the
link kit `/tmp/pzcrop-kit/link/pzcrop-<target>/`: `lib/pzcrop.o`,
`lib/libjpeg.a`, the headers and the licences. The build scripts of the daemons
take it as `NOZCAM_JPEG_KIT`; the ExecuTorch bootstraps build their own. No
Wheel contains it.

## Testing

The tests are in the development repository. They compare every score with the
plugin's own Pillow path, on every orientation, zone and JPEG layout, check what
is refused, and run the vector code against the scalar formulas. CI runs them
there on the kit of each daemon, and compares the scores of a running daemon.

## Licences

libjpeg-turbo is statically linked into the daemons: IJG License and Modified
BSD License, `THIRD_PARTY_LICENSES/libjpeg-turbo.LICENSE`. This software is
based in part on the work of the Independent JPEG Group. The greyscale
conversion and blur are ported from Pillow (MIT-CMU),
`THIRD_PARTY_LICENSES/Pillow.LICENSE`. Both notices ship in every runtime
Wheel.
