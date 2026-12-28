# wino8: requantized int8 Winograd 3x3 convolution for SDOT CPUs

`pinozcam::wino8_conv3x3_nhwc.out` is a custom ExecuTorch operator for
AArch64 CPUs with the dot-product instructions (SDOT, `asimddp`), such as
Cortex-A76 (Raspberry Pi 5), Cortex-A78AE (Jetson Orin) and Cortex-A55 (RDK
X5). It computes a
3x3, stride 1, pad 1 int8 convolution with Winograd F(2,3) or F(4,3) and
requantizes the transformed input to int8 (MNN-style "transform-domain"
int8), so that the multiply stage is an int8 GEMM on SDOT.

The result is **not** bit-identical to XNNPACK's direct convolution. A model
uses it only for the layers its export plan names, 16 in the model of the
`_sdot` Wheel. With them 26 of the 34 test pictures alarm at score 0.87, and 27
without them (`src/runtime/frames34.json`). It is a separate operator from the
int16-accumulation Winograd F(4,3) in `../winograd/`, which is bit-identical and
is used on boards without SDOT.

## Files

| File | sha256 |
|---|---|
| `wino8.h` | `6a303ffc77325d3a9857b3c2a1960cf997f999cc4a9c2c76553a29012658279b` |
| `wino8.cpp` | `5e8a246d3b32b641591953720c4ee2aa56d8344839c2b37ea58656cd2e22aa0a` |
| `op_wino8.cpp` | `1a540730ccf7a6bc71368abcc3675078fd05e5fbd76e3a35763de9902f689633` |

A test checks these digests, so a change to a source must update this table in
the same commit.

Provenance: all of it is PiNozCam's own code, written from the published
algorithm (Lavin & Gray 2016, "Fast Algorithms for Convolutional Neural
Networks") and the transform-domain quantization idea described for MNN's
ConvInt8Winograd. No MNN or other third-party source is copied, so there is no
`third_party/` directory here.

## Operator

Schema (the export tool defines the same one with `torch.library`):

```
wino8_conv3x3_nhwc.out(Tensor x, Tensor wpack, Tensor in_q, Tensor off,
    Tensor omul, Tensor bterm, int m, int rq_mode, int in_zp, int qmin,
    int qmax, *, Tensor(a!) out) -> Tensor(a!)
```

| Argument | Type, shape | Meaning |
|---|---|---|
| `x` | int8 `[1, K, H, W]`, dim order (0, 2, 3, 1), dense | input activations (channels-last) |
| `wpack` | int8 `[T, M/8, K/4, 32]` | transformed int8 weights, layout v1 (below) |
| `in_q` | f32 `[T, 2]` | per position: input multiplier (`vmul`, or integer `mq` for rq_mode 1) and zero point `vzp` |
| `off` | int32 `[T, M]` | `sum_k Wq[p][o][k] * vzp[p]` |
| `omul` | f32 `[T, M]` | dequantization multiplier per position and output channel |
| `bterm` | f32 `[M]` | `bias / s_out + z_out` (includes the output zero point) |
| `m` | 2 or 4 | output tile: F(2,3) (T = 16) or F(4,3) (T = 36) |
| `rq_mode` | 0 or 1 | input requantization: 0 float multiply, 1 SQRDMULH |
| `in_zp`, `qmin`, `qmax` | int | input zero point; output clamp (`qmin` = output zero point for a fused ReLU) |
| `out` | int8 `[1, M, H, W]` channels-last | resized by the kernel |

Limits: batch 1, `K % 16 == 0`, `M % 8 == 0` (every 3x3 layer it is used for). All
per-layer constants are computed at export time from the frozen quantized
graph and the plan; the kernel keeps no per-model state (no weight cache,
no first-frame packing), only thread-local grow-only scratch. Layout v1:
for position `p`, output block `nb` (8 channels) and input quad `kq`, 8
channels x 4 consecutive k values, channel-major.

## Arithmetic contract (v4)

Positions `p = (a, b)` row-major, `a` = y, `b` = x, MNN's matrices (F(2,3):
`BT` row 3 = `[0, -1, 0, 1]`, `AT` row 1 = `[0, 1, -1, 1]`):

1. `D = x_q - in_zp` on each (m+2)x(m+2) input tile (padding = `in_zp`, so
   D = 0 there). `V = B^T D B`, exact integers (`|V| <= 25500`, int16).
2. rq_mode 0: `Vq = clamp(rint_even(f32(V) * vmul[p]) + vzp[p], -127, 127)`;
   rq_mode 1: `Vq = clamp(((2 * V * mq[p] + 2^15) >> 16) + vzp[p], -127, 127)`
   (AArch64 SQRDMULH; `mq` an integer in [1, 32767]).
3. `acc[p][o] = sum_k Vq[p][k] * Wq[p][o][k]` (int32, SDOT).
4. `Mf[p][o] = f32(acc - off[p][o]) * omul[p][o]` (one f32 multiply).
5. `Y = A^T Mf A` in f32, first along `a` for every `b`, then along `b`,
   in this order per axis:
   - F(2,3): `r0 = (f0 + f1) + f2`, `r1 = (f1 - f2) + f3`.
   - F(4,3): `a = f1 + f2`, `b = f1 - f2`, `c = f3 + f4`, `d = f3 - f4`;
     `r0 = (f0 + a) + c`, `r1 = b + 2d`, `r2 = a + 4c`, `r3 = (b + 8d) + f5`.
6. `y_q = clamp(rint_even(Y + bterm[o]), qmin, qmax)`.

No fused multiply-add may be used in steps 2, 4 and 5: the sources are built
with `-ffp-contract=off`. The executable definition is a numpy reference in the
tests of the development repository; the NEON SDOT path, the portable scalar
path (`conv_nhwc_scalar`) and the reference are bit-identical. The model in the
Wheel uses rq_mode 1 on every layer.

## CPU guard

Only `wino8.cpp` is compiled with `-march=armv8.2-a+dotprod`; nothing else
in the daemon is. Before calling it, the operator checks `HWCAP_ASIMDDP`.
On a CPU without SDOT the call fails with `NotSupported` (the daemon
replies "execute failed"); it never executes an SDOT instruction there. A
board without SDOT must therefore never be given a wino8 model: that is
the job of the runtime class rules (`pinozcam/cpu_class.py`). Every other
model runs unchanged in a daemon that contains this operator.

## Build

`src/executorch/build.sh` compiles it when `NOZCAM_WINO8=1` (targets
`aarch64` and `native` on an AArch64 host only; default 0), with the
runner's flags plus `-O2 -std=c++17 -fno-exceptions -ffp-contract=off
-DWINO8_USE_PTHREADPOOL=1`. The operator registers itself with the
ExecuTorch kernel registry from a static initialiser
(`EXECUTORCH_LIBRARY(pinozcam, "wino8_conv3x3_nhwc.out", ...)`), like the
int16 Winograd operator, so `nozcam_daemon.cpp` needs no change. The build
fails unless the operator name is present in the linked daemon exactly when
it was requested. `bootstrap_aarch64_cpu.sh` builds the AArch64 CPU daemon
with `NOZCAM_WINO8=1` by default. The kernel shares ExecuTorch's
pthreadpool (same threads and CPU pinning as XNNPACK).

## Environment

Test hooks (never set by the plugin):

- `WINO8_TEST_NO_SDOT=1`: behave as on a CPU without SDOT (guard test).
- `WINO8_ALLOW_SCALAR=1`: on a CPU without SDOT, run the slow portable path
  instead of failing (tests only).
- `WINO8_STATS=1`: print call counts and scratch size at exit;
  `WINO8_PROFILE=1` adds per-phase times.

Tuning knobs, which change speed only, never results: `WINO8_TB`,
`WINO8_MB`, `WINO8_STRATEGY=split|fused`, `WINO8_GROUPS`,
`WINO8_VBUDGET_KB`, `WINO8_ABUDGET_KB`, `WINO8_VERBOSE=1` (print the choice
per shape once).

## Tests

The tests are in the development repository. They build the kernel with the
host compiler and check:

- 52 synthetic layers (13 shapes x F(2,3)/F(4,3) x rq_mode 0/1, from 1x1 to
  80x48x256): the NEON SDOT path equals the scalar path for every
  blocking, strategy and 1 or 4 threads, and the outputs equal the recorded
  digests;
- invalid layers are refused; a build without the NEON kernel refuses
  `conv_nhwc` (`W8_ENOCPU`);
- with numpy: the reference self-test, and five generated cases through both
  paths;
- the build wiring in `build.sh` and `bootstrap_aarch64_cpu.sh`, and the
  digests above.

Only int8 outputs are compared, so a change that moves a float result by
one ulp is caught only when it flips an output code. The 34-frame check of
a rebuilt daemon and model on the device is the system-level gate.

## Measurements

Local builds with an earlier network that has the same layers, not the release
files.

- Kernel: NEON == scalar == numpy on every test shape. The 16 layers alone, with
  real weights on a Raspberry Pi 5 with 2 threads: 98.9 ms (XNNPACK) -> 62.8 ms
  (F(2,3), rq_mode 1).
- Whole network: Raspberry Pi 5, 2 cores 357.6 -> 314.8 ms (-12.0%), Jetson Orin
  CPU, 3 cores 263.1 -> 230.4 ms (-12.4%), VmHWM +14 MB. 25 of the 34 test
  pictures alarm at each of the scores 0.80, 0.87 and 0.93, the same ones as
  with the base model. The largest change of a top score is 0.0575. The devices
  give the same as the simulation on x86 on all 34 pictures.
- Cortex-A55, single layers (RK3566): F(2,3) alone gains nothing there. The
  whole plan does, mostly through its two F(4,3) layers and the wpad stem (next
  point).
- Whole network with the wpad stem, against the plain model: Raspberry Pi 5,
  2 cores 357.9 -> 311.7 ms, Jetson Orin CPU, 3 cores 266.9 -> 235.3 ms, RDK X5
  (Cortex-A55), 4 cores 541.3 -> 501.0 ms, Ascend 310B CPU, 2 cores 392.9 ->
  339.2 ms. The raw output tensors are the same as without the wpad stem. VmHWM
  is 20 MiB lower, 5 MiB below the plain model's.
