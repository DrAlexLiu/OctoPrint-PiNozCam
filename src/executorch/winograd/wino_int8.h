// int8 3x3 stride-1 pad-1 convolution with F(4,3) Winograd, bit-exact with the
// XNNPACK qs8-qc8w fp32 path.
//
// Layout: input/output int8 (batch 1), contiguous NCHW (conv3x3_int8) or
// channels-last NHWC (conv3x3_int8_nhwc). Only the input packing and the
// output scatter depend on the layout; transforms, GEMM and requant are shared,
// so both layouts give the same values.
// Arithmetic: ncnn integer transforms (U = 576 * G g G^T in int16, int16 GEMM);
// 576*S is accumulated with int32 wrap-around and the raw sum S = sum x_q*w_q
// is recovered exactly (valid while |S| < 2^25, proven per layer at export);
// then acc = S + (b_q - in_zp * sum w) in int32 wrap, then XNNPACK requant.
#pragma once

#include <stdint.h>

#include "ncnn_shim.h"

namespace wino {

// Return codes. Nothing in this library throws or aborts on allocation
// failure; the ExecuTorch .out wrapper maps these to runtime errors.
enum
{
    WINO_OK = 0,
    WINO_ENOMEM = -100, // an allocation failed; outputs are unspecified
    WINO_EINVAL = -101, // bad arguments, or weights/call site not prepared
};

// Transformed + packed weights of one conv. Shared (read-only) between call
// sites that have byte-identical int8 weights (e.g. the 5 head levels).
struct PackedWeights
{
    int M = 0;      // output channels
    int K = 0;      // input channels
    int TILE_M = 0; // fixed at pack time (8 with NEON)
    int TILE_K = 0; // fixed at pack time (K rounded up to 8)
    ncnn::Mat AT;   // [nn_M][nn_K][36][TILE_K * TILE_M] int16, ncnn pack_A layout
    ncnn::Array<int32_t> ksum; // sum of int8 weights per output channel
};

// Per call site quantization (input/output qparams differ between sites).
struct CallSite
{
    int M = 0;
    int in_zp = 0;
    int out_zp = 0;
    int qmin = -128;
    int qmax = 127;
    ncnn::Array<int32_t> bias_packed; // b_q - in_zp * ksum, int32 wrap
    ncnn::Array<float> scale;         // in_scale * w_scale / out_scale, fp32
};

// Grow-only scratch buffer, owned. Not thread-safe: one per caller.
class Scratch
{
public:
    Scratch() {}
    ~Scratch() { release(); }
    Scratch(const Scratch&) = delete;
    Scratch& operator=(const Scratch&) = delete;
    // Returns 0 on allocation failure (the previous buffer is kept).
    void* get(size_t n);
    void release();
    size_t size() const { return size_; }

private:
    void* p_ = 0;
    size_t size_ = 0;
};

// All scratch of conv3x3_int8. One Workspace must not be used by two calls
// at the same time; concurrent callers (e.g. two Method executions on two
// threads) each need their own. The kernel's internal worker threads share
// the caller's Workspace safely (per-thread slices).
// out: NHWC output stage [M/8][H*W][8] (NEON, M % 8 == 0), see nhwc_output_staged.
struct Workspace
{
    Scratch xp, bt, btile, top, out;
    size_t bytes() const { return xp.size() + bt.size() + btile.size() + top.size() + out.size(); }
    void release()
    {
        xp.release();
        bt.release();
        btile.release();
        top.release();
        out.release();
    }
};

// w: int8 [M][K][3][3]. WINO_OK, WINO_ENOMEM or WINO_EINVAL; on failure pw is empty.
int pack_weights(const int8_t* w, int M, int K, PackedWeights& pw);

// b_q: int32 [M] (bias quantized with scale w_scale * in_scale, zero point 0).
// WINO_OK, WINO_ENOMEM or WINO_EINVAL (pw not packed); on failure cs is empty.
int prepare_call(const PackedWeights& pw, const int32_t* b_q, const float* w_scale,
                 float in_scale, int in_zp, float out_scale, int out_zp,
                 int qmin, int qmax, CallSite& cs);

// Activation layouts (batch 1, densely packed in the given order).
enum Layout
{
    LAYOUT_NCHW = 0, // x [K][H][W], y [M][H][W]
    LAYOUT_NHWC = 1, // x [H][W][K], y [H][W][M] (channels-last, dim_order 0,2,3,1)
};

// x: int8 [K][H][W], y: int8 [M][H][W]. tile_n_override 0 = ncnn's choice.
// Uses scratch from ws. Returns WINO_OK, WINO_ENOMEM or WINO_EINVAL.
int conv3x3_int8(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                 int8_t* y, int nthreads, Workspace& ws, int tile_n_override = 0);

// Same, with a Workspace private to the calling thread (thread_local), so
// calls from different threads never share scratch.
int conv3x3_int8(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                 int8_t* y, int nthreads, int tile_n_override = 0);
Workspace& thread_workspace();

// Channels-last variants: x int8 [H][W][K], y int8 [M] per pixel, [H][W][M].
// Same arguments, return codes and Workspace rules as conv3x3_int8, and the
// same output values (y_nhwc[h][w][m] == y_nchw[m][h][w]).
int conv3x3_int8_nhwc(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                      int8_t* y, int nthreads, Workspace& ws, int tile_n_override = 0);
int conv3x3_int8_nhwc(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                      int8_t* y, int nthreads, int tile_n_override = 0);

// How the NHWC path feeds ncnn's input transform for these weights: 8 = the
// pack8 layout [K/8][H+2][W+2][8] (NEON, K and TILE_K multiples of 8; built
// with 8-byte copies), 1 = planar [K][H+2][W+2] (transposing copy). Test hook.
int nhwc_input_pack(const PackedWeights& pw);

// NHWC work split (kernel-nhwc2). Values are identical in every schedule.
enum NhwcSchedule
{
    NHWC_DIRECT = 0,  // one task per M tile, results stored directly into y (scalar builds,
                      // and NHWC_STAGED requests with M % 8 != 0)
    NHWC_STAGED = 1,  // one task per M tile, results staged in Workspace::out as [M/8][H*W][8]
                      // (each task writes its own plane), then one task per output row copies
                      // whole pixels into y: workers never write into the same cache line of y.
                      // NEON, M % 8 == 0. Used with >= 4 effective cores.
    NHWC_GROUPED = 2, // tasks of 4 M tiles x 16 Winograd tiles (TILE_N 16), stored directly.
                      // NEON. Used with < 4 effective cores.
};
// Schedule a conv3x3_int8_nhwc call with these weights and nthreads would use when made now
// from the calling thread: effective cores = min(threads_for(nthreads), CPUs in the calling
// thread's affinity mask). Test hook.
int nhwc_schedule(const PackedWeights& pw, int nthreads);
// Test hook: force NHWC_DIRECT / NHWC_STAGED / NHWC_GROUPED for all later calls (process-wide;
// STAGED still falls back to DIRECT if M % 8 != 0; ignored without NEON); -1 = automatic.
void set_nhwc_schedule_override(int mode);

// Number of per-thread slices a call with this request would use: the
// requested count with OpenMP; with WINO_USE_PTHREADPOOL the shared pool's
// thread count (1 if requested == 1 or no pool).
int threads_for(int requested);

// Process-wide counters for checking the thread setup on the target.
struct Stats
{
    long calls = 0;           // successful conv3x3_int8 calls
    int last_threads = 0;     // slices used by the last call
    uint32_t worker_mask = 0; // bit t set: pool worker t ran some wino work
    long nhwc_calls[3] = {0, 0, 0}; // successful conv3x3_int8_nhwc calls per NhwcSchedule
};
Stats get_stats();
void reset_stats();

// helpers shared with the tests
static inline int32_t recover_raw_sum(uint32_t v576)
{
    // v576 = 576 * S mod 2^32 -> S, exact for |S| < 2^25
    const uint32_t t = ((v576 >> 6) * 0xE38E39u) & 0x3FFFFFFu;
    return (int32_t)((t ^ 0x2000000u) - 0x2000000u);
}

int8_t requant_xnn(int32_t acc, float scale, int out_zp, int qmin, int qmax);
#if __ARM_NEON
int requant_neon8_selftest(const int32_t* acc, const float* scale, int out_zp, int qmin, int qmax, int8_t* out8);
#endif

} // namespace wino
