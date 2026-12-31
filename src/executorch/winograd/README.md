# int8 Winograd F(4,3) operator

ExecuTorch custom kernels `pinozcam::wino_conv3x3_int8.out` and
`pinozcam::wino_conv3x3_int8_nhwc.out`: int8 3x3, stride 1, pad 1
convolution computed with Winograd F(4,3), **bit-exact** with XNNPACK's
qs8-qc8w convolution (same requantization). The 640x384 Winograd model (the
`nozcam-cpu.pte` of the `_a72` runtime Wheels) uses the NHWC kernel for 43 of
the model's 3x3 convolutions; every other layer still runs in XNNPACK. Its
daemon output is byte-identical to the standard 640x384 model's. The 640x352
models of the `_a53` (43 layers) and `_lowmem` (39 layers) Wheels use it the
same way.

The models (`pinozcam_384.wino-res2-wpad.int8.pte`,
`pinozcam_352.wino-res2-wpad.int8.pte`, `pinozcam_352.wino-lmres2-wpad.int8.pte`)
use it for the three `res2.*.conv2` layers too: 43 layers for `_a72` and
`_a53`, 39 for `_lowmem` (which leaves res5 conv2 and fpn_output5 in XNNPACK,
for memory). Their stem input is padded in width before the input quantize
(`wpad`), which XNNPACK patch 0005 runs as a 7x1 convolution over 21 channels;
outputs stay byte-identical to the plain model's.
`src/runtime/models.json` says which class ships which model.

`../build.sh` compiles these sources into the CPU daemon when
`NOZCAM_WINOGRAD=1` (the ARMHF and AArch64 bootstraps set it by default).
A daemon with the operator still loads every plain `.pte`; a daemon without
it cannot load a Winograd model (`load_method failed`).

| File | Role |
|---|---|
| `wino_int8.cpp`, `wino_int8.h` | Weight transform and packing, tiling, threading, output transform and XNNPACK-identical requantization |
| `ncnn_shim.h` | The few ncnn types the copied ncnn code needs |
| `op_wino_conv3x3_int8.cpp` | ExecuTorch kernel wrappers, argument checks, per-call-site weight cache |
| `third_party/ncnn/` | ncnn's ARM int8 Winograd input transform, packing and int16 GEMM, unmodified (BSD-3-Clause, see `LICENSE.txt`; also `THIRD_PARTY_LICENSES/ncnn.LICENSE`) |

Validated compile options (applied by `../build.sh`): `-O2 -std=c++17
-fno-exceptions -fwrapv -DWINO_USE_PTHREADPOOL=1`, plus `-mfpu=neon-vfpv4`
on ARMHF. `-fwrapv` matters: the int32 wrap in ncnn's GEMM scalar tail is
intended and is recovered exactly afterwards.

## One process, one model

The kernel packs each call site's weights on its first call and keeps them
in a process-wide cache keyed by the model's constant-tensor pointers. That
is correct only while the program that owns those constants stays loaded,
which is how `nozcam_daemon` works: one process loads one model. Switching
models therefore means starting a new daemon process (the plugin always
does). Unloading or hot-swapping a program inside one process would leave
dangling cache entries; it must not be added without first tying the cache
to the program's lifetime.

## Memory and first frame

Packed Winograd weights raise the daemon's peak RSS from about 149 MB to
about 253 MB. Packing happens during the first inference, so the first frame
is slower than later ones (on a CM4 at 4 cores the time from start to the
first result is still shorter than the standard model's).

## Provenance

The accepted sources, with their SHA-256. A change to one of them must update
this list in the same commit:

```
ee4036a2bb2d47e891a2c2de5b6a07d31af9c55aceb588f022fe55585f916230  wino_int8.cpp
8de0984d8beb0efc970a0db3bf6d9e686467d7b03785f9d9f1e42d3f54cba691  wino_int8.h
084c644d1571bd1f7c22160b3ec7145d321cb2a8b23373553c4b18861906d426  ncnn_shim.h
8bbf99e203c5f2187fe3697215b6a4c38055ebe146335dd516b04bc47df8df1b  op_wino_conv3x3_int8.cpp
ef0bbd31740b6a47b162bdf50b07f972dd0e5b84d5294c29a48285366969369f  third_party/ncnn/convolution_3x3_winograd_int8.h
```

A test in the development repository builds the kernel on the host and checks
failed allocations, concurrent calls and the results.
