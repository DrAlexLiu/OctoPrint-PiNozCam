// See wino_int8.h. Input transform, packing and GEMM are ncnn's (unmodified,
// third_party/ncnn); the output transform below is new. The NHWC variant only
// changes how the bordered input is built (pack8 or planar) and where output
// bytes are stored (directly, or through the channel-group stage, see OUT_STAGED),
// and how the GEMM/output work is split into tasks (see choose_nhwc_schedule).
#include "wino_int8.h"

#include <math.h>

#include <atomic>

#if defined(__linux__)
#include <sched.h>
#endif

#if __ARM_NEON
#include <arm_neon.h>
#endif

// Thread backend. Default: OpenMP (standalone tests). With
// WINO_USE_PTHREADPOOL=1 (the ExecuTorch build) the work runs on ExecuTorch's
// shared pthreadpool, the one XNNPACK uses, with the same thread count.
#if WINO_USE_PTHREADPOOL
#include <executorch/extension/threadpool/threadpool.h>
#include <pthreadpool.h>
#endif

namespace ncnn {
#include "third_party/ncnn/convolution_3x3_winograd_int8.h"
} // namespace ncnn

namespace wino {

using ncnn::Mat;

int8_t requant_xnn(int32_t acc, float scale, int out_zp, int qmin, int qmax)
{
    // XNNPACK qs8-qc8w fp32 neonv8: fp32 multiply, vcvtn (nearest, ties to even,
    // saturating), vqmovn_s32, vqaddq_s16(out_zp), vqmovn_s16, max/min.
    const float f = (float)acc * scale;
    const float r = nearbyintf(f);
    int64_t q;
    if (r >= 2147483648.f)
        q = 2147483647;
    else if (r < -2147483648.f)
        q = -2147483647 - 1;
    else
        q = (int64_t)r;
    q = std::min<int64_t>(std::max<int64_t>(q, -32768), 32767);
    q = std::min<int64_t>(std::max<int64_t>(q + out_zp, -32768), 32767);
    q = std::min<int64_t>(std::max<int64_t>(q, -128), 127);
    q = std::min<int64_t>(std::max<int64_t>(q, qmin), qmax);
    return (int8_t)q;
}

int pack_weights(const int8_t* w, int M, int K, PackedWeights& pw)
{
    pw = PackedWeights();
    if (!w || M <= 0 || K <= 0)
        return WINO_EINVAL;
    int TILE_M, TILE_N, TILE_K;
    // N = 0: weights only. nT is fixed so the format does not follow the thread count.
    ncnn::get_optimal_tile_mnk_int8(M, 0, K, TILE_M, TILE_N, TILE_K, 4);

    Mat kernel(K * 9 * M, 1, (void*)w, 1u);
    const int B = 36;
    const int nn_M = (M + TILE_M - 1) / TILE_M;
    Mat A_tile(B * TILE_M * TILE_K, (size_t)2u);
    if (A_tile.empty())
        return WINO_ENOMEM;
    PackedWeights out;
    out.M = M;
    out.K = K;
    out.TILE_M = TILE_M;
    out.TILE_K = TILE_K;
    out.AT.create(TILE_K * TILE_M, B, (K + TILE_K - 1) / TILE_K, nn_M, 2u);
    if (out.AT.empty() || !out.ksum.alloc(M))
        return WINO_ENOMEM;
    for (int ppj = 0; ppj < nn_M; ppj++)
    {
        const int i = ppj * TILE_M;
        for (int k = 0; k < K; k += TILE_K)
        {
            const int max_ii = std::min((M - i), TILE_M);
            const int max_kk = std::min((K - k), TILE_K);
            ncnn::conv3x3s1_winograd43_transform_kernel_tile_int8(kernel, A_tile, K, i, max_ii, k, max_kk);
            Mat AT_tile = out.AT.channel(i / TILE_M).depth(k / TILE_K);
            ncnn::pack_A_tile_int8(A_tile, AT_tile, B, max_ii, max_kk);
        }
    }
    for (int m = 0; m < M; m++)
    {
        int32_t s = 0;
        for (int q = 0; q < K * 9; q++)
            s += w[(size_t)m * K * 9 + q];
        out.ksum[m] = s;
    }
    pw = out;
    return WINO_OK;
}

int prepare_call(const PackedWeights& pw, const int32_t* b_q, const float* w_scale,
                 float in_scale, int in_zp, float out_scale, int out_zp,
                 int qmin, int qmax, CallSite& cs)
{
    cs = CallSite();
    if (pw.AT.empty() || pw.M <= 0 || pw.ksum.size() != pw.M || !b_q || !w_scale)
        return WINO_EINVAL;
    CallSite out;
    out.M = pw.M;
    out.in_zp = in_zp;
    out.out_zp = out_zp;
    out.qmin = qmin;
    out.qmax = qmax;
    if (!out.bias_packed.alloc(pw.M) || !out.scale.alloc(pw.M))
        return WINO_ENOMEM;
    for (int m = 0; m < pw.M; m++)
    {
        out.bias_packed[m] = (int32_t)((uint32_t)b_q[m] - (uint32_t)in_zp * (uint32_t)pw.ksum[m]);
        out.scale[m] = in_scale * w_scale[m] / out_scale; // fp32, left to right
    }
    cs = out;
    return WINO_OK;
}

// Where the output transform stores its int8 results.
enum
{
    OUT_NCHW = 0,   // y [M][H][W]
    OUT_NHWC = 1,   // y [H][W][M], written directly (8 bytes per pixel and M tile)
    OUT_STAGED = 2, // stage [M/8][H*W][8] (NHWC with M % 8 == 0, NEON): each M tile of 8 channels
                    // writes its own contiguous plane, so no two tasks write into the same cache
                    // line; a second pass (gather_nhwc_row) copies whole pixels into y [H][W][M].
};

#if __ARM_NEON
static inline int32x4_t recover4(uint32x4_t v)
{
    uint32x4_t t = vshrq_n_u32(v, 6);
    t = vandq_u32(vmulq_n_u32(t, 0xE38E39u), vdupq_n_u32(0x3FFFFFFu));
    t = vsubq_u32(veorq_u32(t, vdupq_n_u32(0x2000000u)), vdupq_n_u32(0x2000000u));
    return vreinterpretq_s32_u32(t);
}

// fp32 multiply + round half to even, as vcvtn. armv7 has no vcvtn: clamp to
// +-2^22 (anything larger saturates to int16 later anyway), then the magic
// constant 1.5*2^23 rounds to nearest even in the default FP mode.
static inline int32x4_t scale_round4(int32x4_t acc, float32x4_t scale)
{
    float32x4_t f = vmulq_f32(vcvtq_f32_s32(acc), scale);
#if __aarch64__
    return vcvtnq_s32_f32(f);
#else
    f = vminq_f32(vmaxq_f32(f, vdupq_n_f32(-4194304.f)), vdupq_n_f32(4194304.f));
    const float32x4_t magic = vdupq_n_f32(12582912.f);
    f = vsubq_f32(vaddq_f32(f, magic), magic);
    return vcvtq_s32_f32(f);
#endif
}

// Self-test hook: NEON requant vs requant_xnn on 8 lanes.
int requant_neon8_selftest(const int32_t* acc, const float* scale, int out_zp, int qmin, int qmax, int8_t* out8)
{
    const int32x4_t q0 = scale_round4(vld1q_s32(acc), vld1q_f32(scale));
    const int32x4_t q1 = scale_round4(vld1q_s32(acc + 4), vld1q_f32(scale + 4));
    int16x8_t n16 = vcombine_s16(vqmovn_s32(q0), vqmovn_s32(q1));
    n16 = vqaddq_s16(n16, vdupq_n_s16((int16_t)out_zp));
    int8x8_t n8 = vqmovn_s16(n16);
    n8 = vmin_s8(vmax_s8(n8, vdup_n_s8((int8_t)qmin)), vdup_n_s8((int8_t)qmax));
    vst1_s8(out8, n8);
    return 0;
}

// 8 output channels (one NEON block of the GEMM output), all tiles jj.
// OUT_NHWC / OUT_STAGED: the 8 channels of a pixel are adjacent, so each result is one 8-byte store.
template<int MODE>
static void output_tile8(const int* top_tile, int8_t* y, int outh, int outw, int c0,
                         int ii, int j, int max_jj, const CallSite& cs)
{
    const int w_tiles = (outw + 3) / 4;
    const int32x4_t bias0 = vld1q_s32(&cs.bias_packed[c0]);
    const int32x4_t bias1 = vld1q_s32(&cs.bias_packed[c0 + 4]);
    const float32x4_t sc0 = vld1q_f32(&cs.scale[c0]);
    const float32x4_t sc1 = vld1q_f32(&cs.scale[c0 + 4]);
    const int16x8_t vzp = vdupq_n_s16((int16_t)cs.out_zp);
    const int8x8_t vmin = vdup_n_s8((int8_t)cs.qmin);
    const int8x8_t vmax = vdup_n_s8((int8_t)cs.qmax);
    const size_t plane = (size_t)outh * outw;
    const uint32_t* base = (const uint32_t*)top_tile + (size_t)ii * max_jj * 36;
    const size_t bstride = (size_t)max_jj * 8;

    for (int jj = 0; jj < max_jj; jj++)
    {
        const int ti = (j + jj) / w_tiles;
        const int tj = (j + jj) % w_tiles;
        const uint32_t* r0 = base + (size_t)jj * 8;

        uint32x4_t tmp[4][6][2];
        for (int m = 0; m < 6; m++)
        {
            for (int h2 = 0; h2 < 2; h2++)
            {
                const uint32_t* p = r0 + (size_t)(m * 6) * bstride + h2 * 4;
                const uint32x4_t q0 = vld1q_u32(p);
                const uint32x4_t q1 = vld1q_u32(p + bstride);
                const uint32x4_t q2 = vld1q_u32(p + bstride * 2);
                const uint32x4_t q3 = vld1q_u32(p + bstride * 3);
                const uint32x4_t q4 = vld1q_u32(p + bstride * 4);
                const uint32x4_t q5 = vld1q_u32(p + bstride * 5);
                const uint32x4_t a02 = vaddq_u32(q1, q2), b02 = vaddq_u32(q3, q4);
                const uint32x4_t a13 = vsubq_u32(q1, q2), b13 = vsubq_u32(q3, q4);
                uint32x4_t t0 = vaddq_u32(vaddq_u32(a02, b02), q0);
                uint32x4_t t1 = vaddq_u32(a13, vshlq_n_u32(b13, 1));
                uint32x4_t t2 = vaddq_u32(a02, vshlq_n_u32(b02, 2));
                uint32x4_t t3 = vaddq_u32(vaddq_u32(a13, vshlq_n_u32(b13, 3)), vshlq_n_u32(q5, 2));
                if (m == 5)
                {
                    t0 = vshlq_n_u32(t0, 2);
                    t1 = vshlq_n_u32(t1, 2);
                    t2 = vshlq_n_u32(t2, 2);
                    t3 = vshlq_n_u32(t3, 2);
                }
                tmp[0][m][h2] = t0;
                tmp[1][m][h2] = t1;
                tmp[2][m][h2] = t2;
                tmp[3][m][h2] = t3;
            }
        }

        const int nu = std::min(4, outw - tj * 4);
        for (int t = 0; t < 4; t++)
        {
            const int oy = ti * 4 + t;
            if (oy >= outh)
                break;
            int8_t out[4][8]; // [u][lane]
            for (int u = 0; u < 4; u++)
            {
                int32x4_t acc[2];
                for (int h2 = 0; h2 < 2; h2++)
                {
                    const uint32x4_t* q = &tmp[t][0][h2];
                    // q[k*2] is tmp[t][k][h2]
                    const uint32x4_t v0 = tmp[t][0][h2], v1 = tmp[t][1][h2], v2 = tmp[t][2][h2];
                    const uint32x4_t v3 = tmp[t][3][h2], v4 = tmp[t][4][h2], v5 = tmp[t][5][h2];
                    (void)q;
                    uint32x4_t o;
                    if (u == 0)
                        o = vaddq_u32(vaddq_u32(vaddq_u32(v1, v2), vaddq_u32(v3, v4)), v0);
                    else if (u == 1)
                        o = vaddq_u32(vsubq_u32(v1, v2), vshlq_n_u32(vsubq_u32(v3, v4), 1));
                    else if (u == 2)
                        o = vaddq_u32(vaddq_u32(v1, v2), vshlq_n_u32(vaddq_u32(v3, v4), 2));
                    else
                        o = vaddq_u32(vaddq_u32(vsubq_u32(v1, v2), vshlq_n_u32(vsubq_u32(v3, v4), 3)), v5);
                    acc[h2] = vaddq_s32(recover4(o), h2 ? bias1 : bias0);
                }
                const int32x4_t q0 = scale_round4(acc[0], sc0);
                const int32x4_t q1 = scale_round4(acc[1], sc1);
                int16x8_t n16 = vcombine_s16(vqmovn_s32(q0), vqmovn_s32(q1));
                n16 = vqaddq_s16(n16, vzp);
                int8x8_t n8 = vqmovn_s16(n16);
                n8 = vmin_s8(vmax_s8(n8, vmin), vmax);
                if (MODE == OUT_NHWC)
                {
                    if (u < nu)
                        vst1_s8(y + ((size_t)oy * outw + tj * 4 + u) * cs.M + c0, n8);
                }
                else if (MODE == OUT_STAGED)
                {
                    if (u < nu)
                        vst1_s8(y + ((size_t)(c0 >> 3) * plane + (size_t)oy * outw + tj * 4 + u) * 8, n8);
                }
                else
                    vst1_s8(out[u], n8);
            }
            if (MODE != OUT_NCHW)
                continue;
            int8_t* yrow = y + (size_t)oy * outw + tj * 4;
            for (int lane = 0; lane < 8; lane++)
            {
                int8_t* d = yrow + (size_t)(c0 + lane) * plane;
                for (int u = 0; u < nu; u++)
                    d[u] = out[u][lane];
            }
        }
    }
}
#endif // __ARM_NEON

// Output transform for one (M tile, N tile): top_tile holds 576*S partial
// Winograd products (int32 wrap) in ncnn's layout, blocks of bw = 8/4/2/1
// output channels: element (b, jj, lane) at ii*max_jj*36 + b*max_jj*bw + jj*bw + lane.
// A^T is ncnn's with index 5 scaled by 4 in both passes.
// MODE selects the destination layout of y (OUT_*); values are identical.
template<int MODE>
static void output_tile(const int* top_tile, int8_t* y, int outh, int outw, int i, int max_ii,
                        int j, int max_jj, const CallSite& cs)
{
    const int w_tiles = (outw + 3) / 4;
    int ii = 0;
    while (ii < max_ii)
    {
        int bw = 1;
#if __ARM_NEON
        if (ii + 7 < max_ii)
            bw = 8;
        else if (ii + 3 < max_ii)
            bw = 4;
        else
#endif
            if (ii + 1 < max_ii)
            bw = 2;

#if __ARM_NEON
        if (bw == 8)
        {
            output_tile8<MODE>(top_tile, y, outh, outw, i + ii, ii, j, max_jj, cs);
            ii += 8;
            continue;
        }
#endif
        const uint32_t* base = (const uint32_t*)top_tile + (size_t)ii * max_jj * 36;
        for (int jj = 0; jj < max_jj; jj++)
        {
            const int ti = (j + jj) / w_tiles;
            const int tj = (j + jj) % w_tiles;
            for (int lane = 0; lane < bw; lane++)
            {
                const int c = i + ii + lane;
                uint32_t r[36];
                for (int b = 0; b < 36; b++)
                    r[b] = base[(size_t)b * max_jj * bw + (size_t)jj * bw + lane];

                uint32_t tmp[4][6];
                for (int m = 0; m < 6; m++)
                {
                    const uint32_t* q = r + m * 6;
                    const uint32_t a02 = q[1] + q[2], b02 = q[3] + q[4];
                    const uint32_t a13 = q[1] - q[2], b13 = q[3] - q[4];
                    uint32_t t0 = a02 + b02 + q[0];
                    uint32_t t1 = a13 + b13 * 2;
                    uint32_t t2 = a02 + b02 * 4;
                    uint32_t t3 = a13 + b13 * 8 + q[5] * 4;
                    if (m == 5)
                    {
                        t0 *= 4;
                        t1 *= 4;
                        t2 *= 4;
                        t3 *= 4;
                    }
                    tmp[0][m] = t0;
                    tmp[1][m] = t1;
                    tmp[2][m] = t2;
                    tmp[3][m] = t3;
                }

                const int32_t bias = cs.bias_packed[c];
                const float scale = cs.scale[c];
                for (int t = 0; t < 4; t++)
                {
                    const int oy = ti * 4 + t;
                    if (oy >= outh)
                        break;
                    const uint32_t* q = tmp[t];
                    const uint32_t a02 = q[1] + q[2], b02 = q[3] + q[4];
                    const uint32_t a13 = q[1] - q[2], b13 = q[3] - q[4];
                    uint32_t o[4];
                    o[0] = a02 + b02 + q[0];
                    o[1] = a13 + b13 * 2;
                    o[2] = a02 + b02 * 4;
                    o[3] = a13 + b13 * 8 + q[5];
                    const size_t pix = (size_t)oy * outw + tj * 4;
                    int8_t* yrow = MODE == OUT_NHWC ? y + pix * cs.M + c
                                   : MODE == OUT_STAGED ? y + ((size_t)(c >> 3) * outh * outw + pix) * 8 + (c & 7)
                                   : y + ((size_t)c * outh + oy) * outw + tj * 4;
                    const size_t ustep = MODE == OUT_NHWC ? (size_t)cs.M : MODE == OUT_STAGED ? 8 : 1;
                    for (int u = 0; u < 4; u++)
                    {
                        if (tj * 4 + u >= outw)
                            break;
                        const int32_t s = recover_raw_sum(o[u]);
                        const int32_t acc = (int32_t)((uint32_t)s + (uint32_t)bias);
                        yrow[u * ustep] = requant_xnn(acc, scale, cs.out_zp, cs.qmin, cs.qmax);
                    }
                }
            }
        }
        ii += bw;
    }
}

#if __ARM_NEON
// OUT_STAGED second pass for output row r: stage [M/8][H*W][8] -> y [H][W][M]. One task per row,
// so every cache line of y is written by one worker only, and as whole 8-byte channel groups.
static void gather_nhwc_row(const int8_t* stage, int8_t* y, int M, int outh, int outw, int r)
{
    const size_t plane = (size_t)outh * outw;
    int8_t* yrow = y + (size_t)r * outw * M;
    for (int g = 0; g < M / 8; g++)
    {
        const int8_t* s8 = stage + ((size_t)g * plane + (size_t)r * outw) * 8;
        int8_t* d = yrow + g * 8;
        for (int c = 0; c < outw; c++)
            vst1_s8(d + (size_t)c * M, vld1_s8(s8 + (size_t)c * 8));
    }
}
#endif

void* Scratch::get(size_t n)
{
    if (n > size_)
    {
        void* q = 0;
        if (n > (size_t)-1 - 64 || posix_memalign(&q, 64, n + 64) != 0 || q == 0)
            return 0;
        free(p_);
        p_ = q;
        size_ = n;
    }
    return p_;
}

void Scratch::release()
{
    free(p_);
    p_ = 0;
    size_ = 0;
}

Workspace& thread_workspace()
{
    static thread_local Workspace ws;
    return ws;
}

// Thread-use counters (cheap: one atomic OR per M tile), see wino_int8.h.
static std::atomic<uint32_t> g_tid_mask(0);
static std::atomic<long> g_calls(0);
static std::atomic<int> g_last_nT(0);
static std::atomic<long> g_nhwc_calls[3];

Stats get_stats()
{
    Stats st;
    st.calls = g_calls.load();
    st.last_threads = g_last_nT.load();
    st.worker_mask = g_tid_mask.load();
    for (int i = 0; i < 3; i++)
        st.nhwc_calls[i] = g_nhwc_calls[i].load();
    return st;
}

void reset_stats()
{
    g_tid_mask.store(0);
    g_calls.store(0);
    g_last_nT.store(0);
    for (int i = 0; i < 3; i++)
        g_nhwc_calls[i].store(0);
}

// Parallel context of one call: nT is the number of per-call scratch slices.
//
// Scratch slices are indexed by a logical slot, never by the pool's worker
// index: pthreadpool temporarily lowers its threads_count to min(range, n)
// while another caller's job runs, so a count read outside the job can be
// smaller than the worker indices the job later hands out (seen: 4 slices,
// worker 4). Each par_for runs chunks = min(nT, n) tasks; task c owns
// slot c (< nT by construction) and pulls items from a shared atomic counter.
// A stale count only means fewer busy workers, never a shared or missing slot.
struct Par
{
    void* pool; // pthreadpool_t, or 0 = run on the calling thread
    int nT;
};

static Par get_par(int requested)
{
#if WINO_USE_PTHREADPOOL
    // requested == 1 forces the serial path; otherwise use the shared pool
    // (null under NoThreadPoolGuard, which also means serial).
    pthreadpool_t pool = requested == 1 ? 0 : executorch::extension::threadpool::get_pthreadpool();
    const int n = pool ? (int)pthreadpool_get_threads_count(pool) : 1;
    Par par = {(void*)pool, n < 1 ? 1 : n};
    if (par.nT == 1)
        par.pool = 0;
    return par;
#else
    Par par = {0, requested < 1 ? 1 : requested};
    return par;
#endif
}

static int par_threads(int requested) { return get_par(requested).nT; }

static inline void note_worker(size_t worker)
{
    g_tid_mask.fetch_or(1u << (worker & 31), std::memory_order_relaxed);
}

#if WINO_USE_PTHREADPOOL
template<typename F>
struct ParJob
{
    F* fn;
    int n;
    std::atomic<int> next;
};

template<typename F>
static void par_task(void* ctx, size_t worker, size_t slot)
{
    ParJob<F>* job = (ParJob<F>*)ctx;
    bool noted = false;
    for (int i; (i = job->next.fetch_add(1, std::memory_order_relaxed)) < job->n;)
    {
        if (!noted)
        {
            note_worker(worker);
            noted = true;
        }
        (*job->fn)(i, (int)slot);
    }
}
#endif

// fn(i, slot) for i in [0, n); slot in [0, par.nT), never shared by two
// concurrent invocations.
template<typename F>
static void par_for(const Par& par, int n, F fn)
{
#if WINO_USE_PTHREADPOOL
    const int chunks = std::min(par.nT, n);
    if (!par.pool || chunks <= 1)
    {
        if (n > 0)
            note_worker(0);
        for (int i = 0; i < n; i++)
            fn(i, 0);
        return;
    }
    ParJob<F> job;
    job.fn = &fn;
    job.n = n;
    job.next.store(0, std::memory_order_relaxed);
    pthreadpool_parallelize_1d_with_thread((pthreadpool_t)par.pool, &par_task<F>, &job, (size_t)chunks, 0);
#else
    #pragma omp parallel for num_threads(par.nT)
    for (int i = 0; i < n; i++)
    {
        const int t = ncnn::get_omp_thread_num();
        note_worker(t);
        fn(i, t);
    }
#endif
}

int threads_for(int requested) { return par_threads(requested); }

static bool use_pack8(const PackedWeights& pw)
{
#if __ARM_NEON
    // ncnn's elempack-8 input transform reads 8 channels per vld1 and has no
    // channel tail for that layout: every K block (k, max_kk) must be a
    // multiple of 8.
    return pw.K > 0 && pw.K % 8 == 0 && pw.TILE_K > 0 && pw.TILE_K % 8 == 0;
#else
    (void)pw;
    return false; // the scalar input transform supports elempack 1 only
#endif
}

int nhwc_input_pack(const PackedWeights& pw) { return use_pack8(pw) ? 8 : 1; }

static bool use_stage(const PackedWeights& pw)
{
#if __ARM_NEON
    // OUT_STAGED needs every M tile to be whole 8-channel blocks (output_tile8 only).
    return pw.M > 0 && pw.M % 8 == 0 && pw.TILE_M % 8 == 0;
#else
    (void)pw;
    return false;
#endif
}

// NHWC_GROUPED task shape: GROUP_M_TILES M tiles x GROUP_TILE_N Winograd tiles per task.
static const int GROUP_M_TILES = 4;
static const int GROUP_TILE_N = 16;
// Effective parallelism from which NHWC_STAGED is used instead of NHWC_GROUPED.
static const int STAGED_MIN_CORES = 4;

static std::atomic<int> g_nhwc_override(-1);

void set_nhwc_schedule_override(int mode) { g_nhwc_override.store(mode, std::memory_order_relaxed); }

// CPUs the calling thread may run on (the pool's workers inherit the process affinity, e.g.
// the daemon's "cpus" setting); 0 if unknown.
static int usable_cpus()
{
#if defined(__linux__) && defined(CPU_COUNT)
    cpu_set_t set;
    CPU_ZERO(&set);
    if (sched_getaffinity(0, sizeof(set), &set) == 0)
        return CPU_COUNT(&set);
#endif
    return 0;
}

// NHWC schedule (CM4 measurements, wino-et/nhwc2/NHWC2_RESULT.md). The thread count alone does
// not tell how many cores run the work: ExecuTorch's pool has one thread per core of the board
// even when the process is pinned to fewer cores. With all 4 A72 cores busy the conv is memory
// bound and big N tiles with the staged output are fastest; on 1-2 cores small N tiles with
// several M tiles per task (better cache reuse, parallel input transform) are fastest.
// Values are identical in every schedule.
static int choose_nhwc_schedule(const PackedWeights& pw, int nT)
{
#if __ARM_NEON
    int mode = g_nhwc_override.load(std::memory_order_relaxed);
    if (mode != NHWC_DIRECT && mode != NHWC_STAGED && mode != NHWC_GROUPED)
    {
        const int cpus = usable_cpus();
        const int cores = cpus > 0 ? std::min(nT, cpus) : nT;
        mode = cores >= STAGED_MIN_CORES ? NHWC_STAGED : NHWC_GROUPED;
    }
    if (mode == NHWC_STAGED && !use_stage(pw))
        mode = NHWC_DIRECT;
    return mode;
#else
    (void)pw;
    (void)nT;
    return NHWC_DIRECT; // scalar builds: unchanged direct path
#endif
}

int nhwc_schedule(const PackedWeights& pw, int nthreads)
{
    return choose_nhwc_schedule(pw, par_threads(nthreads < 1 ? 1 : nthreads));
}

static int conv_impl(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                     int8_t* y, int nT_requested, Workspace& ws, int tile_n_override, int layout);

int conv3x3_int8(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                 int8_t* y, int nT, int tile_n_override)
{
    return conv_impl(x, H, W, pw, cs, y, nT, thread_workspace(), tile_n_override, LAYOUT_NCHW);
}

int conv3x3_int8(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                 int8_t* y, int nT, Workspace& ws, int tile_n_override)
{
    return conv_impl(x, H, W, pw, cs, y, nT, ws, tile_n_override, LAYOUT_NCHW);
}

int conv3x3_int8_nhwc(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                      int8_t* y, int nT, int tile_n_override)
{
    return conv_impl(x, H, W, pw, cs, y, nT, thread_workspace(), tile_n_override, LAYOUT_NHWC);
}

int conv3x3_int8_nhwc(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                      int8_t* y, int nT, Workspace& ws, int tile_n_override)
{
    return conv_impl(x, H, W, pw, cs, y, nT, ws, tile_n_override, LAYOUT_NHWC);
}

static int conv_impl(const int8_t* x, int H, int W, const PackedWeights& pw, const CallSite& cs,
                     int8_t* y, int nT_requested, Workspace& ws, int tile_n_override, int layout)
{
    if (layout != LAYOUT_NCHW && layout != LAYOUT_NHWC)
        return WINO_EINVAL;
    if (!x || !y || H <= 0 || W <= 0 || nT_requested < 1 || tile_n_override < 0)
        return WINO_EINVAL;
    const Par par = get_par(nT_requested);
    const int nT = par.nT;
    if (pw.AT.empty() || pw.M <= 0 || pw.K <= 0 || pw.TILE_M <= 0 || pw.TILE_K <= 0)
        return WINO_EINVAL;
    if (cs.M != pw.M || cs.bias_packed.size() != pw.M || cs.scale.size() != pw.M)
        return WINO_EINVAL;
    const int nhwc_mode = layout == LAYOUT_NHWC ? choose_nhwc_schedule(pw, nT) : NHWC_DIRECT;
    const int M = pw.M;
    const int K = pw.K;
    const int B = 36;
    const int outw = W, outh = H;
    const int w_tiles = (outw + 3) / 4;
    const int h_tiles = (outh + 3) / 4;
    const int N = w_tiles * h_tiles;

    // bordered input, padded with in_zp (what XNNPACK's zero buffer holds)
    const int bw_ = W + 2, bh_ = H + 2;
    Mat bottom;
    if (layout == LAYOUT_NCHW)
    {
        const size_t xp_cstep = ncnn::alignSize((size_t)bw_ * bh_, 16);
        Mat xp = Mat::view3d(bw_, bh_, K, xp_cstep, ws.xp.get(xp_cstep * K), 1u);
        if (!xp.data)
            return WINO_ENOMEM;
        par_for(par, K, [&](int q, int) {
            int8_t* dst = (int8_t*)xp.data + xp.cstep * q;
            memset(dst, (int8_t)cs.in_zp, (size_t)bw_);
            for (int r = 0; r < H; r++)
            {
                int8_t* d = dst + (size_t)(r + 1) * bw_;
                d[0] = (int8_t)cs.in_zp;
                memcpy(d + 1, x + ((size_t)q * H + r) * W, (size_t)W);
                d[W + 1] = (int8_t)cs.in_zp;
            }
            memset(dst + (size_t)(H + 1) * bw_, (int8_t)cs.in_zp, (size_t)bw_);
        });
        bottom = Mat::view3d(bw_, bh_, K, xp.cstep, xp.data, 1u);
    }
    else if (use_pack8(pw))
    {
        // NHWC -> pack8 [K/8][bh][bw][8]: per pixel, K/8 copies of 8 bytes.
        // One task per bordered row: reads one contiguous input row.
        const int K8 = K / 8;
        const size_t cstep8 = ncnn::alignSize((size_t)bw_ * bh_ * 8, 16) / 8; // in 8-byte packs
        int8_t* xp8 = (int8_t*)ws.xp.get(cstep8 * 8 * K8);
        if (!xp8)
            return WINO_ENOMEM;
        const int8_t zp = (int8_t)cs.in_zp;
        par_for(par, bh_, [&](int r, int) {
            const bool border_row = r == 0 || r == bh_ - 1;
            for (int g = 0; g < K8; g++)
            {
                int8_t* d = xp8 + (cstep8 * g + (size_t)r * bw_) * 8;
                if (border_row)
                    memset(d, zp, (size_t)bw_ * 8);
                else
                {
                    memset(d, zp, 8);
                    memset(d + (size_t)(W + 1) * 8, zp, 8);
                }
            }
            if (border_row)
                return;
            const int8_t* src = x + (size_t)(r - 1) * W * K;
            int8_t* drow = xp8 + ((size_t)r * bw_ + 1) * 8;
            for (int c = 0; c < W; c++)
            {
                const int8_t* s = src + (size_t)c * K;
                int8_t* d = drow + (size_t)c * 8;
                for (int g = 0; g < K8; g++)
                    memcpy(d + cstep8 * 8 * g, s + g * 8, 8);
            }
        });
        bottom = Mat::view3d(bw_, bh_, K8, cstep8, xp8, 8u);
        bottom.elempack = 8;
    }
    else
    {
        // NHWC -> planar [K][bh][bw] (channel tails, scalar builds).
        const size_t xp_cstep = ncnn::alignSize((size_t)bw_ * bh_, 16);
        int8_t* xp1 = (int8_t*)ws.xp.get(xp_cstep * K);
        if (!xp1)
            return WINO_ENOMEM;
        const int8_t zp = (int8_t)cs.in_zp;
        par_for(par, bh_, [&](int r, int) {
            const bool border_row = r == 0 || r == bh_ - 1;
            for (int q = 0; q < K; q++)
            {
                int8_t* d = xp1 + xp_cstep * q + (size_t)r * bw_;
                if (border_row)
                    memset(d, zp, (size_t)bw_);
                else
                {
                    d[0] = zp;
                    d[W + 1] = zp;
                }
            }
            if (border_row)
                return;
            const int8_t* src = x + (size_t)(r - 1) * W * K;
            int8_t* drow = xp1 + (size_t)r * bw_ + 1;
            for (int c = 0; c < W; c++)
            {
                const int8_t* s = src + (size_t)c * K;
                for (int q = 0; q < K; q++)
                    drow[xp_cstep * q + c] = s[q];
            }
        });
        bottom = Mat::view3d(bw_, bh_, K, xp_cstep, xp1, 1u);
    }

    int TILE_M, TILE_N, TILE_K;
    ncnn::get_optimal_tile_mnk_int8(M, N, K, TILE_M, TILE_N, TILE_K, nT);
    TILE_M = pw.TILE_M; // packed format wins
    TILE_K = pw.TILE_K;
    if (tile_n_override > 0)
        TILE_N = tile_n_override;
    else if (nhwc_mode == NHWC_GROUPED)
        TILE_N = GROUP_TILE_N;

    const int nn_M = (M + TILE_M - 1) / TILE_M;
    const int nn_N = (N + TILE_N - 1) / TILE_N;
    const int nn_K = (K + TILE_K - 1) / TILE_K;

    // BT: [nn_N][nn_K][B][TILE_K * TILE_N] int16, as ncnn's 4-D Mat
    const size_t bt_cstep = ncnn::alignSize((size_t)TILE_K * TILE_N * B * nn_K * 2, 16) / 2;
    Mat BT;
    BT.data = ws.bt.get(bt_cstep * nn_N * 2);
    BT.elemsize = 2u;
    BT.dims = 4;
    BT.w = TILE_K * TILE_N;
    BT.h = B;
    BT.d = nn_K;
    BT.c = nn_N;
    BT.cstep = bt_cstep;
    if (!BT.data)
        return WINO_ENOMEM;

    const int nn_NK = nn_N * nn_K;
    const size_t btile_cstep = ncnn::alignSize((size_t)TILE_N * B * TILE_K * 2, 16) / 2;
#if WINO_USE_PTHREADPOOL
    const bool single_btile = false; // ncnn's inner OpenMP loops would run serially
#else
    const bool single_btile = nT > 1 && nn_NK < nT;
#endif
    if (single_btile)
    {
        Mat B_tile(TILE_N * B * TILE_K, 1, ws.btile.get(btile_cstep * 2), 2u);
        if (!B_tile.data)
            return WINO_ENOMEM;
        for (int ppjk = 0; ppjk < nn_NK; ppjk++)
        {
            const int ppj = ppjk / nn_K;
            const int ppk = ppjk % nn_K;
            const int j = ppj * TILE_N;
            const int k = ppk * TILE_K;
            const int max_jj = std::min((N - j), TILE_N);
            const int max_kk = std::min((K - k), TILE_K);
            ncnn::conv3x3s1_winograd43_transform_input_tile_int8(bottom, B_tile, j, max_jj, k, max_kk, nT);
            Mat BT_tile = BT.channel(j / TILE_N).depth(k / TILE_K);
            ncnn::transpose_pack_B_tile_int8(B_tile, BT_tile, B, max_jj, max_kk, nT);
        }
    }
    else
    {
        Mat B_tileX = Mat::view3d(TILE_N * B * TILE_K, 1, nT, btile_cstep, ws.btile.get(btile_cstep * nT * 2), 2u);
        if (!B_tileX.data)
            return WINO_ENOMEM;
        par_for(par, nn_NK, [&](int ppjk, int slot) {
            const int ppj = ppjk / nn_K;
            const int ppk = ppjk % nn_K;
            const int j = ppj * TILE_N;
            const int k = ppk * TILE_K;
            const int max_jj = std::min((N - j), TILE_N);
            const int max_kk = std::min((K - k), TILE_K);
            Mat B_tile = B_tileX.channel(slot);
            ncnn::conv3x3s1_winograd43_transform_input_tile_int8(bottom, B_tile, j, max_jj, k, max_kk, 1);
            Mat BT_tile = BT.channel(j / TILE_N).depth(k / TILE_K);
            ncnn::transpose_pack_B_tile_int8(B_tile, BT_tile, B, max_jj, max_kk, 1);
        });
    }

    const size_t top_cstep = ncnn::alignSize((size_t)TILE_N * B * TILE_M * 4, 16) / 4;
    Mat top_tileX = Mat::view3d(TILE_N * B * TILE_M, 1, nT, top_cstep, ws.top.get(top_cstep * nT * 4), 4u);
    if (!top_tileX.data)
        return WINO_ENOMEM;

    // NHWC output: staged through [M/8][H*W][8] when every M tile is a full NEON block of 8
    // channels (see OUT_STAGED); otherwise (channel tails, scalar builds) stored directly.
    int out_mode = layout == LAYOUT_NHWC ? OUT_NHWC : OUT_NCHW;
    int8_t* ydst = y;
#if __ARM_NEON
    if (nhwc_mode == NHWC_STAGED)
    {
        ydst = (int8_t*)ws.out.get((size_t)M * outh * outw);
        if (!ydst)
            return WINO_ENOMEM;
        out_mode = OUT_STAGED;
    }
#endif

    if (nhwc_mode == NHWC_GROUPED)
    {
        // Task t: N tile t / nn_G, M tiles [g * G, g * G + G) with g = t % nn_G. Concurrent tasks
        // share the same N tile (its BT stays in the shared L2) and write disjoint channel ranges.
        const int G = std::min(GROUP_M_TILES, nn_M);
        const int nn_G = (nn_M + G - 1) / G;
        par_for(par, nn_G * nn_N, [&](int t, int slot) {
            const int g = t % nn_G;
            const int j = (t / nn_G) * TILE_N;
            const int max_jj = std::min((N - j), TILE_N);
            Mat top_tile = top_tileX.channel(slot);
            const int p_end = std::min(nn_M, (g + 1) * G);
            for (int ppj = g * G; ppj < p_end; ppj++)
            {
                const int i = ppj * TILE_M;
                const int max_ii = std::min((M - i), TILE_M);
                for (int k = 0; k < K; k += TILE_K)
                {
                    const int max_kk = std::min((K - k), TILE_K);
                    const Mat AT_tile = pw.AT.channel(i / TILE_M).depth(k / TILE_K);
                    const Mat BT_tile = BT.channel(j / TILE_N).depth(k / TILE_K);
                    ncnn::gemm_transB_packed_tile_int8(AT_tile, BT_tile, top_tile, B, max_ii, max_jj, k, max_kk);
                }
                output_tile<OUT_NHWC>((const int*)top_tile.data, y, outh, outw, i, max_ii, j, max_jj, cs);
            }
        });
    }
    else
    par_for(par, nn_M, [&](int ppj, int slot) {
        const int i = ppj * TILE_M;
        Mat top_tile = top_tileX.channel(slot);
        const int max_ii = std::min((M - i), TILE_M);
        for (int j = 0; j < N; j += TILE_N)
        {
            const int max_jj = std::min((N - j), TILE_N);
            for (int k = 0; k < K; k += TILE_K)
            {
                const int max_kk = std::min((K - k), TILE_K);
                const Mat AT_tile = pw.AT.channel(i / TILE_M).depth(k / TILE_K);
                const Mat BT_tile = BT.channel(j / TILE_N).depth(k / TILE_K);
                ncnn::gemm_transB_packed_tile_int8(AT_tile, BT_tile, top_tile, B, max_ii, max_jj, k, max_kk);
            }
            if (out_mode == OUT_STAGED)
                output_tile<OUT_STAGED>((const int*)top_tile.data, ydst, outh, outw, i, max_ii, j, max_jj, cs);
            else if (out_mode == OUT_NHWC)
                output_tile<OUT_NHWC>((const int*)top_tile.data, ydst, outh, outw, i, max_ii, j, max_jj, cs);
            else
                output_tile<OUT_NCHW>((const int*)top_tile.data, ydst, outh, outw, i, max_ii, j, max_jj, cs);
        }
    });
#if __ARM_NEON
    if (out_mode == OUT_STAGED)
    {
        const int8_t* stage = ydst;
        par_for(par, outh, [&](int r, int) { gather_nhwc_row(stage, y, M, outh, outw, r); });
    }
#endif
    g_calls.fetch_add(1, std::memory_order_relaxed);
    if (layout == LAYOUT_NHWC)
        g_nhwc_calls[nhwc_mode].fetch_add(1, std::memory_order_relaxed);
    g_last_nT.store(nT, std::memory_order_relaxed);
    return WINO_OK;
}

} // namespace wino
