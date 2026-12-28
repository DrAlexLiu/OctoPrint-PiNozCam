// Requantized INT8 Winograd F(2,3) / F(4,3), see wino8.h and README.md.
// Written from the algorithm for PiNozCam; no third-party code is copied.
//
// Build: -O2 -std=c++17 -ffp-contract=off, and -march=armv8.2-a+dotprod for the
// NEON SDOT kernel (AArch64). Only this translation unit may be built with
// +dotprod; callers must check neon_dot_available() (conv_nhwc does it too).
#include "wino8.h"

#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include <atomic>

#if defined(__aarch64__) && defined(__linux__)
#include <sys/auxv.h>
#ifndef HWCAP_ASIMDDP
#define HWCAP_ASIMDDP (1 << 20)
#endif
#endif

#if defined(__aarch64__) && defined(__ARM_FEATURE_DOTPROD)
#include <arm_neon.h>
#define W8_NEON 1
#else
#define W8_NEON 0
#endif

namespace wino8 {

namespace {

std::atomic<int> g_tile_block(0), g_chan_block(0), g_strategy(0), g_groups(0), g_vbudget(128), g_abudget(96);
int g_verbose = 0;
std::atomic<bool> g_env_done(false);
std::atomic<bool> g_verbose_done(false);
std::atomic<long> g_calls(0);
std::atomic<long long> g_ns_in(0), g_ns_gemm(0), g_ns_t_in(0), g_ns_t_gemm(0), g_ns_t_out(0);
std::atomic<size_t> g_scratch_max(0); // largest per-thread scratch seen
int g_profile = -1;

inline size_t round_up(size_t v, size_t a) { return (v + a - 1) / a * a; }

long long now_ns()
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (long long)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}

// Grow-only aligned buffer owned by one thread.
struct Buf
{
    void* p = 0;
    size_t n = 0;
    ~Buf() { free(p); }
    void* get(size_t want)
    {
        if (want <= n)
            return p;
        const size_t sz = round_up(want, 64);
        void* q = aligned_alloc(64, sz);
        if (!q)
            return 0;
        free(p);
        p = q;
        n = sz;
        return p;
    }
};

struct Scratch
{
    Buf v, acc, zrow;
    size_t bytes() const { return v.n + acc.n + zrow.n; }
};
thread_local Scratch t_scratch;

// Round to nearest, ties to even, saturating to int32 (== AArch64 FCVTNS).
inline int32_t rne_sat(float v)
{
    if (!(v > -2147483648.f))
        return v != v ? 0 : INT32_MIN;
    if (v >= 2147483648.f)
        return INT32_MAX;
    return (int32_t)nearbyintf(v);
}

inline int clampi(int v, int lo, int hi) { return v < lo ? lo : v > hi ? hi : v; }

// r = B^T d along one axis (integer, exact). alpha = m + 2 inputs.
inline void bt_1d(int m, const int32_t* d, int32_t* r)
{
    if (m == 2)
    {
        r[0] = d[0] - d[2];
        r[1] = d[1] + d[2];
        r[2] = d[2] - d[1];
        r[3] = d[3] - d[1];
    }
    else
    {
        r[0] = 4 * d[0] - 5 * d[2] + d[4];
        r[1] = -4 * d[1] - 4 * d[2] + d[3] + d[4];
        r[2] = 4 * d[1] - 4 * d[2] - d[3] + d[4];
        r[3] = -2 * d[1] - d[2] + 2 * d[3] + d[4];
        r[4] = 2 * d[1] - d[2] - 2 * d[3] + d[4];
        r[5] = 4 * d[1] - 5 * d[3] + d[5];
    }
}

// r = A^T f along one axis, float32 in the order fixed by README.md.
inline void at_1d(int m, const float* f, float* r)
{
    if (m == 2)
    {
        r[0] = (f[0] + f[1]) + f[2];
        r[1] = (f[1] - f[2]) + f[3];
    }
    else
    {
        const float a = f[1] + f[2], b = f[1] - f[2], c = f[3] + f[4], d = f[3] - f[4];
        r[0] = (f[0] + a) + c;
        r[1] = b + 2.0f * d;
        r[2] = a + 4.0f * c;
        r[3] = (b + 8.0f * d) + f[5];
    }
}

bool check_layer(const Layer& L, int H, int W)
{
    if (!((L.m == 2 || L.m == 4) && L.K > 0 && L.M > 0 && L.K % 4 == 0 && L.M % 8 == 0 && H > 0 && W > 0
          && L.wpack && L.in_q && L.off && L.out_mult && L.bias && L.in_zp >= -128 && L.in_zp <= 127
          && L.qmin >= -128 && L.qmax <= 127 && L.qmin <= L.qmax && (L.rq_mode == 0 || L.rq_mode == 1)))
        return false;
    for (int c = 0; c < tcount(L.m); c++)
    {
        const float mul = L.in_q[2 * c], zp = L.in_q[2 * c + 1];
        if (!(zp >= -127 && zp <= 127 && zp == (float)(int)zp))
            return false;
        if (L.rq_mode == 1 && !(mul >= 1 && mul <= 32767 && mul == (float)(int)mul))
            return false;
        if (L.rq_mode == 0 && !(mul > 0 && mul < 1e30f))
            return false;
    }
    return true;
}

// Input requantization (wino8.h step 2). |v| <= 25500.
inline int8_t rq_in(const Layer& L, int c, int32_t v)
{
    const float mul = L.in_q[2 * c];
    const int zp = (int)L.in_q[2 * c + 1];
    int32_t r;
    if (L.rq_mode == 0)
        r = rne_sat((float)v * mul);
    else
        r = (int32_t)((2 * (int64_t)v * (int)mul + (1 << 15)) >> 16);
    r = clampi(r, -32768, 32767) + zp;
    return (int8_t)clampi(r, -127, 127);
}

inline int8_t wq_at(const Layer& L, int c, int mo, int k)
{
    const int Kq = L.K / 4;
    const size_t off = (((size_t)c * (L.M / 8) + mo / 8) * Kq + k / 4) * 32 + (mo % 8) * 4 + (k % 4);
    return L.wpack[off];
}

} // namespace

size_t packed_weight_bytes(int m, int M, int K) { return (size_t)tcount(m) * M * round_up(K, 4); }

void set_tuning(const Tuning& t)
{
    g_tile_block.store(t.tile_block > 0 ? (int)round_up(t.tile_block, 12) : 0);
    g_chan_block.store(t.chan_block > 0 ? (int)round_up(t.chan_block, 8) : 0);
    g_strategy.store(t.strategy);
    g_groups.store(t.groups);
    g_vbudget.store(t.vbudget_kb > 0 ? t.vbudget_kb : 128);
    g_abudget.store(t.abudget_kb > 0 ? t.abudget_kb : 96);
    g_env_done.store(true);
}

void tuning_from_env()
{
    Tuning t;
    const char* e;
    if ((e = getenv("WINO8_TB")))
        t.tile_block = atoi(e);
    if ((e = getenv("WINO8_MB")))
        t.chan_block = atoi(e);
    if ((e = getenv("WINO8_STRATEGY")))
        t.strategy = !strcmp(e, "split") ? 1 : !strcmp(e, "fused") ? 2 : 0;
    if ((e = getenv("WINO8_GROUPS")))
        t.groups = atoi(e);
    if ((e = getenv("WINO8_VBUDGET_KB")))
        t.vbudget_kb = atoi(e);
    if ((e = getenv("WINO8_ABUDGET_KB")))
        t.abudget_kb = atoi(e);
    g_verbose = getenv("WINO8_VERBOSE") ? 1 : 0;
    set_tuning(t);
}

bool neon_dot_available()
{
#if W8_NEON && defined(__linux__)
    return (getauxval(AT_HWCAP) & HWCAP_ASIMDDP) != 0;
#elif W8_NEON
    return true;
#else
    return false;
#endif
}

size_t scratch_bytes() { return g_scratch_max.load(); }

Stats get_stats()
{
    Stats s;
    s.calls = g_calls.load();
    s.ms_in = g_ns_in.load() / 1e6;
    s.ms_gemm = g_ns_gemm.load() / 1e6;
    s.cpu_ms_in = g_ns_t_in.load() / 1e6;
    s.cpu_ms_gemm = g_ns_t_gemm.load() / 1e6;
    s.cpu_ms_out = g_ns_t_out.load() / 1e6;
    return s;
}

// ---------------------------------------------------------------------------
// Portable scalar implementation (the contract, written plainly).
int conv_nhwc_scalar(const Layer& L, const int8_t* x, int H, int W, int8_t* y)
{
    if (!check_layer(L, H, W) || !x || !y)
        return W8_EINVAL;
    const int m = L.m, al = m + 2, T = al * al, K = L.K, M = L.M;
    const int nty = (H + m - 1) / m, ntx = (W + m - 1) / m;
    int8_t* vq = (int8_t*)malloc((size_t)T * K);
    int8_t* uu = (int8_t*)malloc((size_t)T * M * K); // unpacked weights [T][M][K]
    if (!vq || !uu)
    {
        free(vq);
        free(uu);
        return W8_ENOMEM;
    }
    for (int c = 0; c < T; c++)
        for (int mo = 0; mo < M; mo++)
            for (int k = 0; k < K; k++)
                uu[((size_t)c * M + mo) * K + k] = wq_at(L, c, mo, k);
    for (int ty = 0; ty < nty; ty++)
        for (int tx = 0; tx < ntx; tx++)
        {
            for (int k = 0; k < K; k++)
            {
                int32_t d[6][6], t[6][6], col[6], r[6];
                for (int i = 0; i < al; i++)
                    for (int j = 0; j < al; j++)
                    {
                        const int yy = ty * m - 1 + i, xx = tx * m - 1 + j;
                        d[i][j] = (yy >= 0 && yy < H && xx >= 0 && xx < W)
                                      ? (int32_t)x[((size_t)yy * W + xx) * K + k] - L.in_zp
                                      : 0;
                    }
                for (int j = 0; j < al; j++)
                {
                    for (int i = 0; i < al; i++)
                        col[i] = d[i][j];
                    bt_1d(m, col, r);
                    for (int i = 0; i < al; i++)
                        t[i][j] = r[i];
                }
                for (int a = 0; a < al; a++)
                {
                    bt_1d(m, t[a], r);
                    for (int b = 0; b < al; b++)
                    {
                        const int c = a * al + b;
                        vq[(size_t)c * K + k] = rq_in(L, c, r[b]);
                    }
                }
            }
            for (int mo = 0; mo < M; mo++)
            {
                float f[36], tt[4][6], col[6], rr[4];
                for (int c = 0; c < T; c++)
                {
                    int32_t acc = 0;
                    const int8_t* va = vq + (size_t)c * K;
                    const int8_t* wa = uu + ((size_t)c * M + mo) * K;
                    for (int k = 0; k < K; k++)
                        acc += (int32_t)va[k] * (int32_t)wa[k];
                    f[c] = (float)(int32_t)((uint32_t)acc - (uint32_t)L.off[(size_t)c * M + mo])
                           * L.out_mult[(size_t)c * M + mo];
                }
                for (int b = 0; b < al; b++)
                {
                    for (int a = 0; a < al; a++)
                        col[a] = f[a * al + b];
                    at_1d(m, col, rr);
                    for (int r = 0; r < m; r++)
                        tt[r][b] = rr[r];
                }
                for (int r = 0; r < m; r++)
                {
                    at_1d(m, tt[r], rr);
                    const int oy = ty * m + r;
                    if (oy >= H)
                        break;
                    for (int s = 0; s < m; s++)
                    {
                        const int ox = tx * m + s;
                        if (ox >= W)
                            break;
                        const int q = rne_sat(rr[s] + L.bias[mo]);
                        y[((size_t)oy * W + ox) * M + mo] = (int8_t)clampi(q, L.qmin, L.qmax);
                    }
                }
            }
        }
    free(vq);
    free(uu);
    return W8_OK;
}

#if W8_NEON
// ---------------------------------------------------------------------------
// NEON SDOT kernel.
namespace {

struct Ctx
{
    const Layer* L;
    const int8_t* x;
    int8_t* y;
    int H, W, m, al, T, K, M, Kq, K8;
    int nty, ntx, nT;       // tiles
    const int8_t* zrow;     // K bytes of in_zp
    int TB, TBpad, MB;      // tiles per task (multiple of 12 unless all), channels per GEMM block
    int ntb;                // tile blocks
    float* acc;             // per thread [TBpad][T][MB] dequantized products
    size_t acc_stride;      // floats per thread
    float vmul[36];         // rq_mode 0: input requantization multiplier per position
    int16_t mq[36];         // rq_mode 1: SQRDMULH multiplier per position
    int16_t vzp[36];        // transform-domain zero point per position
    // split strategy: global V, per coordinate [nblk][K/8][12][8]
    int8_t* V;
    size_t vstride;         // bytes per coordinate in V
    int kc, nkc;            // phase 1 channel chunk
    int ncb;                // channel blocks of MB
    // fused strategy: per-thread V for one tile block, channel groups
    int8_t* vloc;           // per thread, per coordinate [TBpad/12][K/8][12][8]
    size_t vloc_cs, vloc_stride; // bytes per coordinate, bytes per thread
    int ncg, cgs;           // channel groups per tile block, channels per group
};

// B^T along one axis on int16x8 (exact for |d| <= 255 inputs, see README.md).
inline void bt4_v(const int16x8_t* d, int16x8_t* r)
{
    r[0] = vsubq_s16(d[0], d[2]);
    r[1] = vaddq_s16(d[1], d[2]);
    r[2] = vsubq_s16(d[2], d[1]);
    r[3] = vsubq_s16(d[3], d[1]);
}

inline void bt6_v(const int16x8_t* d, int16x8_t* r)
{
    // r0 = 4d0 - 5d2 + d4; r1 = (d3 + d4) - 4(d1 + d2); r2 = 4(d1 - d2) + (d4 - d3)
    // r3 = 2(d3 - d1) + (d4 - d2); r4 = (d4 - d2) - 2(d3 - d1); r5 = 4d1 - 5d3 + d5
    const int16x8_t d12 = vaddq_s16(d[1], d[2]), d1m2 = vsubq_s16(d[1], d[2]);
    const int16x8_t d34 = vaddq_s16(d[3], d[4]), d4m3 = vsubq_s16(d[4], d[3]);
    const int16x8_t d4m2 = vsubq_s16(d[4], d[2]), d3m1 = vsubq_s16(d[3], d[1]);
    r[0] = vaddq_s16(vsubq_s16(vshlq_n_s16(d[0], 2), vaddq_s16(vshlq_n_s16(d[2], 2), d[2])), d[4]);
    r[1] = vsubq_s16(d34, vshlq_n_s16(d12, 2));
    r[2] = vaddq_s16(vshlq_n_s16(d1m2, 2), d4m3);
    r[3] = vaddq_s16(vshlq_n_s16(d3m1, 1), d4m2);
    r[4] = vsubq_s16(d4m2, vshlq_n_s16(d3m1, 1));
    r[5] = vaddq_s16(vsubq_s16(vshlq_n_s16(d[1], 2), vaddq_s16(vshlq_n_s16(d[3], 2), d[3])), d[5]);
}

// 8 channels of one tile: transform, requantize (SQRDMULH) and store 8 bytes per
// coordinate at vt + cc * cstride.
template <int AL, int MODE>
__attribute__((always_inline)) inline void input_tile8(const Ctx& c, const int8_t* const* ptr, int k0, int8_t* vt, int8x8_t zp, size_t cstride)
{
    int16x8_t t[AL][AL];
    _Pragma("GCC unroll 8")
    for (int j = 0; j < AL; j++)
    {
        int16x8_t d[AL], r[AL];
        _Pragma("GCC unroll 8")
        for (int i = 0; i < AL; i++)
            d[i] = vsubl_s8(vld1_s8(ptr[i * AL + j] + k0), zp);
        if (AL == 4)
            bt4_v(d, r);
        else
            bt6_v(d, r);
        _Pragma("GCC unroll 8")
        for (int a = 0; a < AL; a++)
            t[a][j] = r[a];
    }
    const int8x8_t lo = vdup_n_s8(-127);
    _Pragma("GCC unroll 8")
    for (int a = 0; a < AL; a++)
    {
        int16x8_t q[AL];
        if (AL == 4)
            bt4_v(t[a], q);
        else
            bt6_v(t[a], q);
        _Pragma("GCC unroll 8")
        for (int b = 0; b < AL; b++)
        {
            const int cc = a * AL + b;
            int16x8_t v;
            if (MODE == 1)
                v = vqrdmulhq_n_s16(q[b], c.mq[cc]);
            else
            {
                const int32x4_t v0 = vcvtnq_s32_f32(vmulq_n_f32(vcvtq_f32_s32(vmovl_s16(vget_low_s16(q[b]))), c.vmul[cc]));
                const int32x4_t v1 = vcvtnq_s32_f32(vmulq_n_f32(vcvtq_f32_s32(vmovl_high_s16(q[b])), c.vmul[cc]));
                v = vqmovn_high_s32(vqmovn_s32(v0), v1);
            }
            v = vqaddq_s16(v, vdupq_n_s16(c.vzp[cc]));
            vst1_s8(vt + (size_t)cc * cstride, vmax_s8(vqmovn_s16(v), lo));
        }
    }
}

// Input transform of tiles [t0, t0 + nt), channels [kb, ke), into dst. Tile t goes to
// local index tl = t - tbase: 12-tile block tl / 12, slot tl % 12 of layout
// [block][K/8][12][8]; cstride: bytes per coordinate of dst.
void input_tiles(const Ctx& c, int t0, int nt, int tbase, int kb, int ke, int8_t* dst, size_t cstride)
{
    const int8x8_t zp = vdup_n_s8((int8_t)c.L->in_zp);
    const int8_t* ptr[36];
    for (int t = t0; t < t0 + nt; t++)
    {
        const int ty = t / c.ntx, tx = t % c.ntx;
        for (int i = 0; i < c.al; i++)
        {
            const int yy = ty * c.m - 1 + i;
            for (int j = 0; j < c.al; j++)
            {
                const int xx = tx * c.m - 1 + j;
                ptr[i * c.al + j] = (yy >= 0 && yy < c.H && xx >= 0 && xx < c.W)
                                        ? c.x + ((size_t)yy * c.W + xx) * c.K
                                        : c.zrow;
            }
        }
        const int tl = t - tbase;
        int8_t* vt = dst + (size_t)(tl / 12) * c.K8 * 96 + (tl % 12) * 8;
        for (int k0 = kb; k0 < ke; k0 += 8)
        {
            int8_t* d = vt + (size_t)(k0 / 8) * 96;
            if (c.al == 4)
            {
                if (c.L->rq_mode == 1)
                    input_tile8<4, 1>(c, ptr, k0, d, zp, cstride);
                else
                    input_tile8<4, 0>(c, ptr, k0, d, zp, cstride);
            }
            else
            {
                if (c.L->rq_mode == 1)
                    input_tile8<6, 1>(c, ptr, k0, d, zp, cstride);
                else
                    input_tile8<6, 0>(c, ptr, k0, d, zp, cstride);
            }
        }
    }
}

// Split strategy, phase 1: one tile row x one channel chunk into the global V.
void phase_input(void* p, size_t /*thread*/, size_t task)
{
    const Ctx& c = *(const Ctx*)p;
    const int ty = (int)(task / c.nkc), kci = (int)(task % c.nkc);
    const int kb = kci * c.kc, ke = kb + c.kc < c.K ? kb + c.kc : c.K;
    const long long p0 = g_profile ? now_ns() : 0;
    input_tiles(c, ty * c.ntx, c.ntx, 0, kb, ke, c.V, c.vstride);
    if (g_profile)
        g_ns_t_in += now_ns() - p0;
}

// 2*NP tiles x 8 channels over K8 k octets, then dequantize: out[r][0..7] =
// f32(acc) * om. a: [K8][12][8] (96-byte stride; a 16-byte load = 2 tiles x 8 k,
// lanes: tile0 k0-3, tile0 k4-7, tile1 k0-3, tile1 k4-7), b: [K/4][8][4].
#define W8_PAIR(A, C0, C1, D0, D1)                                                                                      \
    C0 = vdotq_laneq_s32(C0, b0, A, 0);                                                                                 \
    C1 = vdotq_laneq_s32(C1, b1, A, 0);                                                                                 \
    D0 = vdotq_laneq_s32(D0, b0, A, 2);                                                                                 \
    D1 = vdotq_laneq_s32(D1, b1, A, 2)
#define W8_PAIR2(A, C0, C1, D0, D1)                                                                                     \
    C0 = vdotq_laneq_s32(C0, b2, A, 1);                                                                                 \
    C1 = vdotq_laneq_s32(C1, b3, A, 1);                                                                                 \
    D0 = vdotq_laneq_s32(D0, b2, A, 3);                                                                                 \
    D1 = vdotq_laneq_s32(D1, b3, A, 3)
template <int NP>
inline void ukernel(const int8_t* a, const int8_t* b, int K8, float* out, size_t ldc, float32x4_t om0,
                    float32x4_t om1, int32x4_t of0, int32x4_t of1)
{
    int32x4_t c00 = vdupq_n_s32(0), c01 = c00, c10 = c00, c11 = c00, c20 = c00, c21 = c00, c30 = c00, c31 = c00;
    int32x4_t c40 = c00, c41 = c00, c50 = c00, c51 = c00, c60 = c00, c61 = c00, c70 = c00, c71 = c00;
    int32x4_t c80 = c00, c81 = c00, c90 = c00, c91 = c00, ca0 = c00, ca1 = c00, cb0 = c00, cb1 = c00;
    for (int ko = 0; ko < K8; ko++)
    {
        const int8x16_t b0 = vld1q_s8(b), b1 = vld1q_s8(b + 16), b2 = vld1q_s8(b + 32), b3 = vld1q_s8(b + 48);
        {
            const int8x16_t a0 = vld1q_s8(a), a1 = vld1q_s8(a + 16);
            W8_PAIR(a0, c00, c01, c10, c11);
            W8_PAIR(a1, c20, c21, c30, c31);
            W8_PAIR2(a0, c00, c01, c10, c11);
            W8_PAIR2(a1, c20, c21, c30, c31);
        }
        if (NP >= 4)
        {
            const int8x16_t a2 = vld1q_s8(a + 32), a3 = vld1q_s8(a + 48);
            W8_PAIR(a2, c40, c41, c50, c51);
            W8_PAIR(a3, c60, c61, c70, c71);
            W8_PAIR2(a2, c40, c41, c50, c51);
            W8_PAIR2(a3, c60, c61, c70, c71);
        }
        if (NP >= 6)
        {
            const int8x16_t a4 = vld1q_s8(a + 64), a5 = vld1q_s8(a + 80);
            W8_PAIR(a4, c80, c81, c90, c91);
            W8_PAIR(a5, ca0, ca1, cb0, cb1);
            W8_PAIR2(a4, c80, c81, c90, c91);
            W8_PAIR2(a5, ca0, ca1, cb0, cb1);
        }
        a += 96;
        b += 64;
    }
#define W8_ST(r, x0, x1)                                                                                               \
    vst1q_f32(out + (size_t)(r) * ldc, vmulq_f32(vcvtq_f32_s32(vsubq_s32(x0, of0)), om0));                           \
    vst1q_f32(out + (size_t)(r) * ldc + 4, vmulq_f32(vcvtq_f32_s32(vsubq_s32(x1, of1)), om1))
    W8_ST(0, c00, c01);
    W8_ST(1, c10, c11);
    W8_ST(2, c20, c21);
    W8_ST(3, c30, c31);
    if (NP >= 4)
    {
        W8_ST(4, c40, c41);
        W8_ST(5, c50, c51);
        W8_ST(6, c60, c61);
        W8_ST(7, c70, c71);
    }
    if (NP >= 6)
    {
        W8_ST(8, c80, c81);
        W8_ST(9, c90, c91);
        W8_ST(10, ca0, ca1);
        W8_ST(11, cb0, cb1);
    }
#undef W8_ST
}
#undef W8_PAIR
#undef W8_PAIR2

inline void at4_v(const float32x4_t* f, float32x4_t* r)
{
    r[0] = vaddq_f32(vaddq_f32(f[0], f[1]), f[2]);
    r[1] = vaddq_f32(vsubq_f32(f[1], f[2]), f[3]);
}

inline void at6_v(const float32x4_t* f, float32x4_t* r)
{
    const float32x4_t a = vaddq_f32(f[1], f[2]), b = vsubq_f32(f[1], f[2]);
    const float32x4_t c = vaddq_f32(f[3], f[4]), d = vsubq_f32(f[3], f[4]);
    r[0] = vaddq_f32(vaddq_f32(f[0], a), c);
    r[1] = vaddq_f32(b, vmulq_n_f32(d, 2.0f));
    r[2] = vaddq_f32(a, vmulq_n_f32(c, 4.0f));
    r[3] = vaddq_f32(vaddq_f32(b, vmulq_n_f32(d, 8.0f)), f[5]);
}

// Output transform of one tile, 8 channels [mch, mch+8). fp: dequantized products of
// this tile at coordinate 0 (channel offset applied), cstride floats between coordinates.
template <int AL>
__attribute__((always_inline)) inline void output_tile8(const Ctx& c, const float* fp, size_t cstride, int mch, int ty, int tx)
{
    constexpr int MM = AL - 2;
    const Layer& L = *c.L;
    float32x4_t tmp[MM][AL][2];
    _Pragma("GCC unroll 8")
    for (int b = 0; b < AL; b++)
    {
        float32x4_t f0[AL], f1[AL], r0[MM], r1[MM];
        _Pragma("GCC unroll 8")
        for (int a = 0; a < AL; a++)
        {
            const float* q = fp + (size_t)(a * AL + b) * cstride;
            f0[a] = vld1q_f32(q);
            f1[a] = vld1q_f32(q + 4);
        }
        if (AL == 4)
        {
            at4_v(f0, r0);
            at4_v(f1, r1);
        }
        else
        {
            at6_v(f0, r0);
            at6_v(f1, r1);
        }
        _Pragma("GCC unroll 8")
        for (int r = 0; r < MM; r++)
        {
            tmp[r][b][0] = r0[r];
            tmp[r][b][1] = r1[r];
        }
    }
    const float32x4_t bias0 = vld1q_f32(L.bias + mch), bias1 = vld1q_f32(L.bias + mch + 4);
    const int8x8_t lo = vdup_n_s8((int8_t)L.qmin), hi = vdup_n_s8((int8_t)L.qmax);
    _Pragma("GCC unroll 8")
    for (int r = 0; r < MM; r++)
    {
        const int oy = ty * MM + r;
        if (oy >= c.H)
            break;
        float32x4_t s0[AL], s1[AL], y0[MM], y1[MM];
        _Pragma("GCC unroll 8")
        for (int b = 0; b < AL; b++)
        {
            s0[b] = tmp[r][b][0];
            s1[b] = tmp[r][b][1];
        }
        if (AL == 4)
        {
            at4_v(s0, y0);
            at4_v(s1, y1);
        }
        else
        {
            at6_v(s0, y0);
            at6_v(s1, y1);
        }
        int8_t* row = c.y + (size_t)oy * c.W * c.M + mch;
        _Pragma("GCC unroll 8")
        for (int s = 0; s < MM; s++)
        {
            const int ox = tx * MM + s;
            if (ox >= c.W)
                break;
            const int32x4_t i0 = vcvtnq_s32_f32(vaddq_f32(y0[s], bias0));
            const int32x4_t i1 = vcvtnq_s32_f32(vaddq_f32(y1[s], bias1));
            const int16x8_t h = vqmovn_high_s32(vqmovn_s32(i0), i1);
            vst1_s8(row + (size_t)ox * c.M, vmin_s8(vmax_s8(vqmovn_s16(h), lo), hi));
        }
    }
}

// GEMM (+ dequantize) and output transform for tiles [t0, t0 + nt) and channels
// [m0, m0 + nm). vblk: V of tile t0 (slot 0 of its 12-tile block), vcs: bytes per
// coordinate. acc: [TBpad][T][MB] floats of the calling thread.
void gemm_out(const Ctx& c, const int8_t* vblk, size_t vcs, int t0, int nt, int m0, int nm, float* acc)
{
    const long long p0 = g_profile ? now_ns() : 0;
    const int ng = (nt + 11) / 12;
    const int MB = c.MB;
    const size_t ldc = (size_t)c.T * MB;
    const size_t wstride_c = (size_t)(c.M / 8) * c.Kq * 32;
    for (int cc = 0; cc < c.T; cc++)
    {
        const int8_t* vc = vblk + (size_t)cc * vcs;
        const int8_t* wc = c.L->wpack + (size_t)cc * wstride_c + (size_t)(m0 / 8) * c.Kq * 32;
        const float* omc = c.L->out_mult + (size_t)cc * c.M + m0;
        const int32_t* ofc = c.L->off + (size_t)cc * c.M + m0;
        for (int nb = 0; nb < nm / 8; nb++)
        {
            const int8_t* b = wc + (size_t)nb * c.Kq * 32;
            const float32x4_t om0 = vld1q_f32(omc + nb * 8), om1 = vld1q_f32(omc + nb * 8 + 4);
            const int32x4_t of0 = vld1q_s32(ofc + nb * 8), of1 = vld1q_s32(ofc + nb * 8 + 4);
            for (int g = 0; g < ng; g++)
            {
                const int rows = nt - g * 12 < 12 ? nt - g * 12 : 12;
                const int8_t* a = vc + (size_t)g * c.K8 * 96;
                float* o = acc + ((size_t)(g * 12) * c.T + cc) * MB + nb * 8;
                if (rows > 8)
                    ukernel<6>(a, b, c.K8, o, ldc, om0, om1, of0, of1);
                else if (rows > 4)
                    ukernel<4>(a, b, c.K8, o, ldc, om0, om1, of0, of1);
                else
                    ukernel<2>(a, b, c.K8, o, ldc, om0, om1, of0, of1);
            }
        }
    }
    const long long p1 = g_profile ? now_ns() : 0;
    for (int tl = 0; tl < nt; tl++)
    {
        const int t = t0 + tl, ty = t / c.ntx, tx = t % c.ntx;
        const float* ft = acc + (size_t)tl * ldc;
        for (int mo = 0; mo < nm; mo += 8)
        {
            if (c.al == 4)
                output_tile8<4>(c, ft + mo, MB, m0 + mo, ty, tx);
            else
                output_tile8<6>(c, ft + mo, MB, m0 + mo, ty, tx);
        }
    }
    if (g_profile)
    {
        const long long p2 = now_ns();
        g_ns_t_gemm += p1 - p0;
        g_ns_t_out += p2 - p1;
    }
}

// Split strategy, phase 2: task = (tile block, channel block of MB), V global.
void phase_gemm(void* p, size_t thread, size_t task)
{
    const Ctx& c = *(const Ctx*)p;
    const int tb = (int)(task / c.ncb), cb = (int)(task % c.ncb);
    const int t0 = tb * c.TB, nt = t0 + c.TB < c.nT ? c.TB : c.nT - t0;
    const int m0 = cb * c.MB, nm = m0 + c.MB < c.M ? c.MB : c.M - m0;
    gemm_out(c, c.V + (size_t)(t0 / 12) * c.K8 * 96, c.vstride, t0, nt, m0, nm, c.acc + thread * c.acc_stride);
}

// Fused strategy: task = (tile block, channel group). The tile block's input transform
// goes to a per-thread buffer and is consumed at once (repeated per channel group).
void phase_fused(void* p, size_t thread, size_t task)
{
    const Ctx& c = *(const Ctx*)p;
    const int tb = (int)(task / c.ncg), g = (int)(task % c.ncg);
    const int t0 = tb * c.TB, nt = t0 + c.TB < c.nT ? c.TB : c.nT - t0;
    const int mb = g * c.cgs, me = mb + c.cgs < c.M ? mb + c.cgs : c.M;
    if (mb >= me)
        return;
    int8_t* v = c.vloc + thread * c.vloc_stride;
    const long long p0 = g_profile ? now_ns() : 0;
    input_tiles(c, t0, nt, t0, 0, c.K, v, c.vloc_cs);
    if (g_profile)
        g_ns_t_in += now_ns() - p0;
    float* acc = c.acc + thread * c.acc_stride;
    for (int m0 = mb; m0 < me; m0 += c.MB)
        gemm_out(c, v, c.vloc_cs, t0, nt, m0, m0 + c.MB < me ? c.MB : me - m0, acc);
}

void run_par(const Pool* pool, void (*fn)(void*, size_t, size_t), void* ctx, size_t n)
{
    if (pool && pool->run && pool->nthreads > 1 && n > 1)
        pool->run(pool->impl, fn, ctx, n);
    else
        for (size_t i = 0; i < n; i++)
            fn(ctx, 0, i);
}

} // namespace
#endif // W8_NEON

int conv_nhwc(const Layer& L, const int8_t* x, int H, int W, int8_t* y, const Pool* pool)
{
    if (!check_layer(L, H, W) || !x || !y)
        return W8_EINVAL;
#if W8_NEON
    if (!neon_dot_available())
        return W8_ENOCPU;
    if (L.K % 16 != 0)
        return conv_nhwc_scalar(L, x, H, W, y);
    if (g_profile < 0)
        g_profile = getenv("WINO8_PROFILE") ? 1 : 0;
    if (!g_env_done.load())
        tuning_from_env();
    Ctx c;
    memset(&c, 0, sizeof c);
    c.L = &L;
    c.x = x;
    c.y = y;
    c.H = H;
    c.W = W;
    c.m = L.m;
    c.al = L.m + 2;
    c.T = c.al * c.al;
    c.K = L.K;
    c.M = L.M;
    c.Kq = L.K / 4;
    c.K8 = L.K / 8;
    for (int cc = 0; cc < c.T; cc++)
    {
        c.vmul[cc] = L.in_q[2 * cc];
        c.mq[cc] = L.rq_mode == 1 ? (int16_t)L.in_q[2 * cc] : 0;
        c.vzp[cc] = (int16_t)L.in_q[2 * cc + 1];
    }
    c.nty = (H + c.m - 1) / c.m;
    c.ntx = (W + c.m - 1) / c.m;
    c.nT = c.nty * c.ntx;
    const int nTpad = (int)round_up((size_t)c.nT, 12);
    const int nthreads = pool && pool->run && pool->nthreads > 1 ? pool->nthreads : 1;
    const size_t vbytes = (size_t)c.T * nTpad * c.K, wbytes = (size_t)c.T * c.K * c.M;
    int strat = g_strategy.load();
    if (strat == 0)
        strat = vbytes > wbytes ? 2 : 1; // 1 = split, 2 = fused
    const size_t vbudget = (size_t)g_vbudget.load() * 1024, abudget = (size_t)g_abudget.load() * 1024;
    int TB = g_tile_block.load(), MB = g_chan_block.load();
    if (strat == 2)
    {
        if (TB <= 0)
            TB = (int)(vbudget / ((size_t)c.T * c.K) / 12 * 12);
        if (TB < 12)
            TB = 12;
        if (TB > nTpad)
            TB = nTpad;
        if (MB <= 0)
            MB = (int)(abudget / ((size_t)c.T * TB * 4) / 8 * 8);
    }
    else
    {
        if (TB <= 0)
            TB = (int)(abudget / ((size_t)c.T * 16 * 4) / 12 * 12);
        if (TB < 12)
            TB = 12;
        if (TB > nTpad)
            TB = nTpad;
        if (MB <= 0)
            MB = (int)(abudget / ((size_t)c.T * TB * 4) / 8 * 8);
    }
    if (MB < 8)
        MB = 8;
    if (MB > c.M)
        MB = c.M;
    c.TB = TB;
    c.TBpad = (int)round_up((size_t)TB, 12);
    c.MB = MB;
    c.ntb = (c.nT + TB - 1) / TB;
    c.acc_stride = round_up((size_t)c.T * c.TBpad * MB, 16);
    Scratch& s = t_scratch;
    int8_t* zr = (int8_t*)s.zrow.get((size_t)c.K);
    c.acc = (float*)s.acc.get(c.acc_stride * sizeof(float) * nthreads);
    if (!zr || !c.acc)
        return W8_ENOMEM;
    memset(zr, L.in_zp, (size_t)c.K);
    c.zrow = zr;
    const long long t0 = g_profile ? now_ns() : 0;
    long long t1 = t0;
    if (strat == 2)
    {
        // channel groups so that there are >= 2 tasks per thread
        int ncg = g_groups.load();
        if (ncg <= 0)
        {
            ncg = 1;
            while (nthreads > 1 && c.ntb * ncg < 2 * nthreads && (c.M / 8) / (ncg * 2) >= 1)
                ncg *= 2;
        }
        c.cgs = (int)round_up((size_t)((c.M + ncg - 1) / ncg), 8);
        c.ncg = (c.M + c.cgs - 1) / c.cgs;
        c.vloc_cs = (size_t)(c.TBpad / 12) * c.K8 * 96;
        c.vloc_stride = round_up(c.vloc_cs * c.T, 64);
        c.vloc = (int8_t*)s.v.get(c.vloc_stride * nthreads);
        if (!c.vloc)
            return W8_ENOMEM;
        run_par(pool, phase_fused, &c, (size_t)c.ntb * c.ncg);
    }
    else
    {
        const int nblk = nTpad / 12;
        c.vstride = (size_t)nblk * c.K8 * 96;
        c.V = (int8_t*)s.v.get((size_t)c.T * c.vstride);
        if (!c.V)
            return W8_ENOMEM;
        c.kc = c.K;
        c.nkc = 1;
        while (c.nty * c.nkc < 4 * nthreads && c.kc % 16 == 0 && c.kc > 16)
        {
            c.kc /= 2;
            c.nkc *= 2;
        }
        c.ncb = (c.M + MB - 1) / MB;
        run_par(pool, phase_input, &c, (size_t)c.nty * c.nkc);
        t1 = g_profile ? now_ns() : 0;
        run_par(pool, phase_gemm, &c, (size_t)c.ntb * c.ncb);
    }
    for (size_t cur = g_scratch_max.load(); s.bytes() > cur && !g_scratch_max.compare_exchange_weak(cur, s.bytes());)
    {
    }
    if (g_profile)
    {
        const long long t2 = now_ns();
        g_ns_in += t1 - t0;
        g_ns_gemm += t2 - t1;
    }
    if (g_verbose && !g_verbose_done.exchange(true))
        fprintf(stderr, "wino8: F(%d,3) %dx%d K%d M%d strategy %s TB %d MB %d tasks %d threads %d\n", c.m, W, H, c.K,
                c.M, strat == 2 ? "fused" : "split", TB, MB, strat == 2 ? c.ntb * c.ncg : c.ntb * c.ncb, nthreads);
    g_calls++;
    return W8_OK;
#else
    (void)pool;
    return W8_ENOCPU;
#endif
}

} // namespace wino8
