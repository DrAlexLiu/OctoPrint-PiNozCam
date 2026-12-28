// ExecuTorch kernels for pinozcam::wino_conv3x3_int8.out and
// pinozcam::wino_conv3x3_int8_nhwc.out: int8 3x3 stride-1 pad-1 conv (F(4,3)
// Winograd, see wino_int8.h), bit-exact with XNNPACK's qs8-qc8w conv.
//
// Tensor contract (both ops; batch 1, logical shapes are always NCHW):
//   x    int8  [1, K, H, W]
//   w    int8  [M, K, 3, 3], dim_order (0,1,2,3), contiguous
//   bias_q int32 [M], w_scale float [M]
//   out  int8  [1, M, H, W] (resized to that shape)
// wino_conv3x3_int8.out: x and out
//   dim_order (0,1,2,3), strides (K*H*W, H*W, W, 1) / (M*H*W, H*W, W, 1).
// wino_conv3x3_int8_nhwc.out: x and out channels-last, dim_order (0,2,3,1),
//   strides (H*W*K, 1, W*K, K) / (H*W*M, 1, W*M, M); the bytes are NHWC.
// Any other dim order or stride is rejected with InvalidArgument (never
// reinterpreted). The two ops share the weight/call-site cache below.
//
// State: the first call of a conv site transforms + packs its weights and
// prepares its per-site qparams; later calls reuse them. Packed weights are
// shared between sites whose int8 weights are byte-identical (the head
// levels). State is keyed by the constant tensors' data pointers, so it
// assumes those constants live as long as the process (true for the runner
// and the daemon, which load one program). An entry is published only after
// its initialisation fully succeeded: a failed pack/prepare (ENOMEM) is
// reported through ctx.fail() and leaves nothing behind, so the next call
// retries instead of using half-initialised weights.
#include <executorch/extension/kernel_util/make_boxed_from_unboxed_functor.h>
#include <executorch/runtime/kernel/kernel_includes.h>

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <atomic>
#include <mutex>
#include <new>

#include "wino_int8.h"

namespace pinozcam {
namespace native {

using executorch::aten::ScalarType;
using executorch::aten::Tensor;
using executorch::runtime::Error;
using executorch::runtime::KernelRuntimeContext;

namespace {

struct PackEntry
{
    const int8_t* w; // first weight pointer seen with this content
    int M, K;
    wino::PackedWeights* pw;
};

struct SiteEntry
{
    const void* w;
    const void* b;
    const void* s;
    double in_scale, out_scale;
    int64_t in_zp, out_zp, qmin, qmax;
    const wino::PackedWeights* pw;
    wino::CallSite* cs;
};

constexpr int kMaxPacks = 128;
constexpr int kMaxSites = 256;
PackEntry g_packs[kMaxPacks];
int g_npacks = 0;
SiteEntry g_sites[kMaxSites];
int g_nsites = 0;
std::mutex g_mu;
std::atomic<bool> g_logged(false);

std::atomic<size_t> g_ws_bytes(0); // largest Workspace seen (for the exit stats)

const SiteEntry* find_site(const void* w, const void* b, const void* s, double in_scale, int64_t in_zp,
                           double out_scale, int64_t out_zp, int64_t qmin, int64_t qmax)
{
    for (int i = 0; i < g_nsites; i++)
    {
        const SiteEntry& e = g_sites[i];
        if (e.w == w && e.b == b && e.s == s && e.in_scale == in_scale && e.in_zp == in_zp
                && e.out_scale == out_scale && e.out_zp == out_zp && e.qmin == qmin && e.qmax == qmax)
            return &e;
    }
    return 0;
}

// Returns the packed weights for w (packing on first use), or 0 with *err set.
const wino::PackedWeights* get_pack(const int8_t* w, int M, int K, Error* err)
{
    const size_t n = (size_t)M * K * 9;
    for (int i = 0; i < g_npacks; i++)
    {
        const PackEntry& e = g_packs[i];
        if (e.M == M && e.K == K && (e.w == w || memcmp(e.w, w, n) == 0))
            return e.pw;
    }
    if (g_npacks == kMaxPacks)
    {
        *err = Error::InvalidState;
        return 0;
    }
    wino::PackedWeights* pw = new (std::nothrow) wino::PackedWeights;
    if (!pw)
    {
        *err = Error::MemoryAllocationFailed;
        return 0;
    }
    const int rc = wino::pack_weights(w, M, K, *pw);
    if (rc != wino::WINO_OK)
    {
        delete pw;
        *err = rc == wino::WINO_ENOMEM ? Error::MemoryAllocationFailed : Error::InvalidArgument;
        return 0;
    }
    g_packs[g_npacks].w = w;
    g_packs[g_npacks].M = M;
    g_packs[g_npacks].K = K;
    g_packs[g_npacks].pw = pw;
    g_npacks++;
    return pw;
}

bool contiguous(const Tensor& t)
{
    return executorch::runtime::is_contiguous_dim_order(t.dim_order().data(), t.dim());
}

// Exactly dim_order (0,2,3,1) of a 4-D tensor with dense NHWC strides.
bool channels_last_dense(const Tensor& t)
{
    if (t.dim() != 4)
        return false;
    const auto o = t.dim_order();
    if (!(o[0] == 0 && o[1] == 2 && o[2] == 3 && o[3] == 1))
        return false;
    const auto s = t.strides();
    const int64_t C = t.size(1), H = t.size(2), W = t.size(3);
    return s[1] == 1 && s[3] == C && s[2] == W * C && s[0] == H * W * C;
}

} // namespace

// For tests only.
int wino_et_num_packs() { return g_npacks; }
int wino_et_num_sites() { return g_nsites; }

namespace {

Tensor& wino_conv_common(KernelRuntimeContext& ctx, const Tensor& x, const Tensor& w, const Tensor& bias_q,
                         const Tensor& w_scale, double in_scale, int64_t in_zp, double out_scale, int64_t out_zp,
                         int64_t qmin, int64_t qmax, Tensor& out, bool nhwc)
{
    ET_KERNEL_CHECK_MSG(ctx, x.scalar_type() == ScalarType::Char && w.scalar_type() == ScalarType::Char
                                 && out.scalar_type() == ScalarType::Char && bias_q.scalar_type() == ScalarType::Int
                                 && w_scale.scalar_type() == ScalarType::Float,
                        InvalidArgument, out, "wino_conv3x3_int8: dtypes must be int8/int8/int32/float/int8");
    ET_KERNEL_CHECK_MSG(ctx, x.dim() == 4 && w.dim() == 4 && bias_q.dim() == 1 && w_scale.dim() == 1, InvalidArgument,
                        out, "wino_conv3x3_int8: bad ranks");
    const int M = (int)w.size(0), K = (int)w.size(1);
    const int H = (int)x.size(2), W = (int)x.size(3);
    ET_KERNEL_CHECK_MSG(ctx, x.size(0) == 1 && x.size(1) == K && w.size(2) == 3 && w.size(3) == 3 && M > 0 && K > 0
                                 && H > 0 && W > 0 && bias_q.size(0) == M && w_scale.size(0) == M,
                        InvalidArgument, out, "wino_conv3x3_int8: bad shapes");
    ET_KERNEL_CHECK_MSG(ctx, in_zp >= -128 && in_zp <= 127 && out_zp >= -128 && out_zp <= 127 && qmin >= -128
                                 && qmax <= 127 && qmin <= qmax,
                        InvalidArgument, out, "wino_conv3x3_int8: bad qparams");
    if (nhwc)
    {
        ET_KERNEL_CHECK_MSG(ctx, out.dim() == 4 && channels_last_dense(x) && contiguous(w) && channels_last_dense(out),
                            InvalidArgument, out,
                            "wino_conv3x3_int8_nhwc: x and out must be channels-last (dim_order 0,2,3,1), w contiguous");
    }
    else
    {
        ET_KERNEL_CHECK_MSG(ctx, contiguous(x) && contiguous(w) && contiguous(out), InvalidArgument, out,
                            "wino_conv3x3_int8: tensors must be contiguous NCHW");
    }
    const executorch::aten::SizesType out_sizes[4] = {1, (executorch::aten::SizesType)M,
                                                      (executorch::aten::SizesType)H,
                                                      (executorch::aten::SizesType)W};
    ET_KERNEL_CHECK_MSG(ctx, executorch::runtime::resize_tensor(out, {out_sizes, 4}) == Error::Ok, InvalidArgument,
                        out, "wino_conv3x3_int8: cannot resize out");
    if (nhwc)
    {
        // resize keeps the dim order; re-check the strides of the final shape
        ET_KERNEL_CHECK_MSG(ctx, channels_last_dense(out), InvalidArgument, out,
                            "wino_conv3x3_int8_nhwc: out is not dense channels-last after resize");
    }

    const int8_t* wd = w.const_data_ptr<int8_t>();
    const int32_t* bd = bias_q.const_data_ptr<int32_t>();
    const float* sd = w_scale.const_data_ptr<float>();
    const wino::PackedWeights* pw = 0;
    const wino::CallSite* cs = 0;
    {
        std::lock_guard<std::mutex> lock(g_mu);
        const SiteEntry* site = find_site(wd, bd, sd, in_scale, in_zp, out_scale, out_zp, qmin, qmax);
        if (site)
        {
            pw = site->pw;
            cs = site->cs;
        }
        else
        {
            Error err = Error::Ok;
            pw = get_pack(wd, M, K, &err);
            if (!pw)
            {
                ET_LOG(Error, "wino_conv3x3_int8: packing weights failed (%d)", (int)err);
                ctx.fail(err);
                return out;
            }
            if (g_nsites == kMaxSites)
            {
                ctx.fail(Error::InvalidState);
                return out;
            }
            wino::CallSite* ncs = new (std::nothrow) wino::CallSite;
            const int rc = ncs ? wino::prepare_call(*pw, bd, sd, (float)in_scale, (int)in_zp, (float)out_scale,
                                                    (int)out_zp, (int)qmin, (int)qmax, *ncs)
                               : wino::WINO_ENOMEM;
            if (rc != wino::WINO_OK)
            {
                delete ncs;
                ET_LOG(Error, "wino_conv3x3_int8: preparing call site failed (%d)", rc);
                ctx.fail(rc == wino::WINO_ENOMEM ? Error::MemoryAllocationFailed : Error::InvalidArgument);
                return out;
            }
            SiteEntry& e = g_sites[g_nsites];
            e.w = wd;
            e.b = bd;
            e.s = sd;
            e.in_scale = in_scale;
            e.out_scale = out_scale;
            e.in_zp = in_zp;
            e.out_zp = out_zp;
            e.qmin = qmin;
            e.qmax = qmax;
            e.pw = pw;
            e.cs = ncs;
            g_nsites++; // published only now, fully initialised
            cs = ncs;
        }
    }

    // 64 = "use the shared pool" (pthreadpool backend: any request > 1).
    wino::Workspace& ws = wino::thread_workspace();
    const int rc = nhwc ? wino::conv3x3_int8_nhwc(x.const_data_ptr<int8_t>(), H, W, *pw, *cs,
                                                  out.mutable_data_ptr<int8_t>(), 64, ws)
                        : wino::conv3x3_int8(x.const_data_ptr<int8_t>(), H, W, *pw, *cs, out.mutable_data_ptr<int8_t>(),
                                             64, ws);
    for (size_t cur = g_ws_bytes.load(); ws.bytes() > cur && !g_ws_bytes.compare_exchange_weak(cur, ws.bytes());)
    {
    }
    if (rc != wino::WINO_OK)
    {
        ET_LOG(Error, "wino_conv3x3_int8: conv failed (%d)", rc);
        ctx.fail(rc == wino::WINO_ENOMEM ? Error::MemoryAllocationFailed : Error::InvalidArgument);
        return out;
    }
    if (!g_logged.exchange(true, std::memory_order_relaxed))
    {
        ET_LOG(Info, "wino_conv3x3_int8%s: %d thread slice(s)", nhwc ? "_nhwc" : "", wino::get_stats().last_threads);
    }
    return out;
}

} // namespace

Tensor& wino_conv3x3_int8_out(KernelRuntimeContext& ctx, const Tensor& x, const Tensor& w, const Tensor& bias_q,
                              const Tensor& w_scale, double in_scale, int64_t in_zp, double out_scale,
                              int64_t out_zp, int64_t qmin, int64_t qmax, Tensor& out)
{
    return wino_conv_common(ctx, x, w, bias_q, w_scale, in_scale, in_zp, out_scale, out_zp, qmin, qmax, out, false);
}

Tensor& wino_conv3x3_int8_nhwc_out(KernelRuntimeContext& ctx, const Tensor& x, const Tensor& w, const Tensor& bias_q,
                                   const Tensor& w_scale, double in_scale, int64_t in_zp, double out_scale,
                                   int64_t out_zp, int64_t qmin, int64_t qmax, Tensor& out)
{
    return wino_conv_common(ctx, x, w, bias_q, w_scale, in_scale, in_zp, out_scale, out_zp, qmin, qmax, out, true);
}

namespace {
// PINOZCAM_WINO_STATS=1: print thread use and cache sizes at exit.
struct ExitStats
{
    ~ExitStats()
    {
        if (!getenv("PINOZCAM_WINO_STATS"))
            return;
        const wino::Stats st = wino::get_stats();
        int workers = 0;
        for (uint32_t m = st.worker_mask; m; m &= m - 1)
            workers++;
        size_t packed = 0;
        for (int i = 0; i < g_npacks; i++)
            packed += g_packs[i].pw->AT.total() * g_packs[i].pw->AT.elemsize;
        fprintf(stderr,
                "wino_stats calls=%ld threads=%d workers_seen=%d mask=0x%x packs=%d sites=%d packed_bytes=%zu "
                "workspace_bytes=%zu nhwc_schedule_calls(direct/staged/grouped)=%ld/%ld/%ld\n",
                st.calls, st.last_threads, workers, st.worker_mask, g_npacks, g_nsites, packed,
                g_ws_bytes.load(), st.nhwc_calls[0], st.nhwc_calls[1], st.nhwc_calls[2]);
    }
} g_exit_stats;
} // namespace

} // namespace native
} // namespace pinozcam

EXECUTORCH_LIBRARY(pinozcam, "wino_conv3x3_int8.out", pinozcam::native::wino_conv3x3_int8_out);
EXECUTORCH_LIBRARY(pinozcam, "wino_conv3x3_int8_nhwc.out", pinozcam::native::wino_conv3x3_int8_nhwc_out);
