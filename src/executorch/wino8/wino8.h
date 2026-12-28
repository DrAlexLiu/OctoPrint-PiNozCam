// Requantized INT8 Winograd F(2,3) / F(4,3) for 3x3, stride 1, pad 1, batch 1,
// NHWC int8 activations (PiNozCam "wino8", MNN-style transform-domain INT8).
//
// Written from the algorithm (Lavin & Gray 2016; transform-domain requantization
// as described for MNN's ConvInt8Winograd); no third-party code is copied.
//
// Arithmetic contract v4, with a fixed float operation order; a numpy reference in the
// tests is bit-exact with it:
//   T = (m+2)^2 transform positions p = (a, b), row-major; MNN matrices (F(2,3):
//   BT row 3 = [0,-1,0,1], AT row 1 = [0,1,-1,1]).
//   1. D = x_q - in_zp on each (m+2)x(m+2) input tile (padding = in_zp, so D = 0
//      there). V = B^T D B, exact integer (int16).
//   2. rq_mode 0: Vq = clamp(rint_even(f32(V) * vmul[p]) + vzp[p], -127, 127)
//      rq_mode 1: Vq = clamp(((2 * V * mq[p] + 2^15) >> 16) + vzp[p], -127, 127)  (SQRDMULH)
//   3. acc[p][o] = sum_k Vq[p][k] * Wq[p][o][k]                       (int32, SDOT)
//   4. Mf[p] = f32(acc[p] - off[p][o]) * omul[p][o]                  (one f32 multiply)
//   5. Y = A^T Mf A in f32, in the fixed operation order of README.md
//   6. y_q = clamp(rint_even(Y + bterm[o]), qmin, qmax)   (bterm includes the output zero point)
// No fused multiply-add may be used in steps 2, 4 and 5 (build with -ffp-contract=off).
#pragma once

#include <stddef.h>
#include <stdint.h>

namespace wino8 {

enum
{
    W8_OK = 0,
    W8_ENOMEM = -100,
    W8_EINVAL = -101,
    W8_ENOCPU = -102, // the CPU has no SDOT (ASIMDDP); the NEON kernel must not run
};

// Packed weight layout version stored in the model (the export pass writes it).
// v1: int8 [T][M/8][K/4][8][4]: for coordinate c, channel block nb (8 output
//     channels), k quad kq: 8 channels x 4 consecutive k values (channel-major).
enum { kLayoutVersion = 1 };

struct Layer
{
    int m = 0;            // output tile: 2 -> F(2,3), 4 -> F(4,3)
    int K = 0, M = 0;     // input / output channels; K % 16 == 0 (NEON) / K % 4, M % 8 == 0
    int in_zp = 0, qmin = -128, qmax = 127;
    int rq_mode = 0;           // 0: float vmul (canonical), 1: SQRDMULH mq
    const int8_t* wpack = 0;   // packed_weight_bytes(m, M, K) bytes, layout v1
    const float* in_q = 0;     // [T][2]: (vmul or mq, vzp); mq integer in [1, 32767], vzp integer in [-127, 127]
    const int32_t* off = 0;    // [T][M]: sum_k Wq * vzp
    const float* out_mult = 0; // [T][M]: omul
    const float* bias = 0;     // [M]: bterm = bias / s_out + z_out
};

inline int tcount(int m) { return (m + 2) * (m + 2); }
size_t packed_weight_bytes(int m, int M, int K);

// Parallel-for used by the kernel: run(impl, fn, ctx, n) must call fn(ctx, thread, task)
// for every task in [0, n), with thread in [0, nthreads), and return when all are done.
struct Pool
{
    int nthreads = 1;
    void (*run)(void* impl, void (*fn)(void*, size_t, size_t), void* ctx, size_t n) = 0;
    void* impl = 0;
};

// Runtime blocking knobs; 0 = default. Values never change results, only speed.
// The first conv_nhwc call reads them from the environment (tuning_from_env) unless
// set_tuning was called: WINO8_TB, WINO8_MB, WINO8_STRATEGY=split|fused, WINO8_GROUPS,
// WINO8_VBUDGET_KB, WINO8_ABUDGET_KB, WINO8_VERBOSE=1 (print the choice per shape once).
struct Tuning
{
    int tile_block = 0;   // tiles per task, multiple of 12 (rounded up)
    int chan_block = 0;   // output channels per GEMM block, multiple of 8 (rounded up)
    int strategy = 0;     // 1 = split (global transformed input, two passes), 2 = fused
                          // (per-thread transform of one tile block), 0 = by size
    int groups = 0;       // fused: channel groups per tile block (0 = >= 2 tasks per thread)
    int vbudget_kb = 0;   // fused: per-thread transformed-input budget (default 128)
    int abudget_kb = 0;   // per-thread accumulator budget (default 96)
};
void set_tuning(const Tuning& t);
void tuning_from_env();

// Returns true when the NEON SDOT kernel is compiled in and the CPU has ASIMDDP.
bool neon_dot_available();

// x: int8 [H][W][K], y: int8 [H][W][M]. pool may be 0 (run on the calling thread).
// Uses the NEON SDOT kernel; returns W8_ENOCPU if neon_dot_available() is false.
// Scratch is owned by the calling thread (thread_local, grow-only).
int conv_nhwc(const Layer& L, const int8_t* x, int H, int W, int8_t* y, const Pool* pool);

// Portable scalar implementation of the same contract (tests, non-ARM hosts).
int conv_nhwc_scalar(const Layer& L, const int8_t* x, int H, int W, int8_t* y);

// Largest scratch (bytes) any calling thread has held so far (for the RSS report).
size_t scratch_bytes();

// Statistics for the exit report.
struct Stats
{
    long calls = 0;
    double ms_in = 0, ms_gemm = 0; // wall per phase (WINO8_PROFILE=1)
    double cpu_ms_in = 0, cpu_ms_gemm = 0, cpu_ms_out = 0; // summed over threads (WINO8_PROFILE=1)
};
Stats get_stats();

} // namespace wino8
