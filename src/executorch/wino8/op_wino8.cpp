// ExecuTorch kernel for pinozcam::wino8_conv3x3_nhwc.out: requantized INT8
// Winograd F(2,3)/F(4,3) 3x3 conv (stride 1, pad 1), see wino8.h and README.md.
//
// Tensor contract (batch 1; logical shapes NCHW, activations channels-last):
//   x        int8  [1, K, H, W], dim_order (0,2,3,1), dense NHWC strides
//   wpack    int8  [T, M/8, K/4, 32] contiguous (layout v1, T = (m+2)^2)
//   in_q     f32   [T, 2]  (vmul or mq, vzp) per transform position, see wino8.h step 2
//   off      int32 [T, M]; omul f32 [T, M]; bterm f32 [M] (includes the output zero point)
//   out      int8  [1, M, H, W] channels-last (resized to that shape)
// All per-layer constants are precomputed at export; the kernel keeps no
// per-model state (no weight cache), only thread-local grow-only scratch.
//
// CPU guard: on AArch64 the kernel needs SDOT (ASIMDDP). Without it the call
// fails with NotSupported (the plugin's cpu_class rules must never give such a
// board a wino8 model). WINO8_ALLOW_SCALAR=1 runs the slow portable path instead
// (tests only). Non-AArch64 builds always use the portable path (simulation).
// WINO8_TEST_NO_SDOT=1 makes an SDOT CPU take the no-SDOT branch (guard test).
#include <executorch/extension/kernel_util/make_boxed_from_unboxed_functor.h>
#include <executorch/runtime/kernel/kernel_includes.h>

#include <stdio.h>
#include <stdlib.h>

#include <atomic>

#include "wino8.h"

#if WINO8_USE_PTHREADPOOL
#include <executorch/extension/threadpool/threadpool.h>
#include <pthreadpool.h>
#endif

namespace pinozcam {
namespace native {

using executorch::aten::ScalarType;
using executorch::aten::Tensor;
using executorch::runtime::Error;
using executorch::runtime::KernelRuntimeContext;

namespace {

std::atomic<bool> g_logged(false);
std::atomic<long> g_scalar_calls(0);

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

bool contiguous(const Tensor& t)
{
    return executorch::runtime::is_contiguous_dim_order(t.dim_order().data(), t.dim());
}

#if WINO8_USE_PTHREADPOOL
void pool_run(void* impl, void (*fn)(void*, size_t, size_t), void* ctx, size_t n)
{
    pthreadpool_parallelize_1d_with_thread((pthreadpool_t)impl, (pthreadpool_task_1d_with_thread_t)fn, ctx, n, 0);
}
#endif

} // namespace

Tensor& wino8_conv3x3_nhwc_out(KernelRuntimeContext& ctx, const Tensor& x, const Tensor& wpack, const Tensor& in_q,
                               const Tensor& off, const Tensor& omul, const Tensor& bterm, int64_t m,
                               int64_t rq_mode, int64_t in_zp, int64_t qmin, int64_t qmax, Tensor& out)
{
    ET_KERNEL_CHECK_MSG(ctx, x.scalar_type() == ScalarType::Char && wpack.scalar_type() == ScalarType::Char
                                 && in_q.scalar_type() == ScalarType::Float && off.scalar_type() == ScalarType::Int
                                 && omul.scalar_type() == ScalarType::Float
                                 && bterm.scalar_type() == ScalarType::Float && out.scalar_type() == ScalarType::Char,
                        InvalidArgument, out, "wino8: dtypes must be int8/int8/f32/int32/f32/f32/int8");
    ET_KERNEL_CHECK_MSG(ctx, (m == 2 || m == 4) && (rq_mode == 0 || rq_mode == 1), InvalidArgument, out,
                        "wino8: m must be 2 or 4, rq_mode 0 or 1");
    const int T = (int)((m + 2) * (m + 2));
    ET_KERNEL_CHECK_MSG(ctx, x.dim() == 4 && wpack.dim() == 4 && in_q.dim() == 2 && off.dim() == 2
                                 && omul.dim() == 2 && bterm.dim() == 1 && out.dim() == 4,
                        InvalidArgument, out, "wino8: bad ranks");
    const int K = (int)x.size(1), H = (int)x.size(2), W = (int)x.size(3), M = (int)bterm.size(0);
    ET_KERNEL_CHECK_MSG(ctx, x.size(0) == 1 && K > 0 && H > 0 && W > 0 && M > 0 && K % 16 == 0 && M % 8 == 0
                                 && wpack.size(0) == T && wpack.size(1) == M / 8 && wpack.size(2) == K / 4
                                 && wpack.size(3) == 32 && in_q.size(0) == T && in_q.size(1) == 2
                                 && off.size(0) == T && off.size(1) == M && omul.size(0) == T && omul.size(1) == M,
                        InvalidArgument, out, "wino8: bad shapes");
    ET_KERNEL_CHECK_MSG(ctx, in_zp >= -128 && in_zp <= 127 && qmin >= -128 && qmax <= 127 && qmin <= qmax,
                        InvalidArgument, out, "wino8: bad qparams");
    ET_KERNEL_CHECK_MSG(ctx, channels_last_dense(x) && contiguous(wpack) && contiguous(in_q) && contiguous(off)
                                 && contiguous(omul) && contiguous(bterm),
                        InvalidArgument, out, "wino8: x must be dense channels-last, constants contiguous");
    const executorch::aten::SizesType out_sizes[4] = {1, (executorch::aten::SizesType)M,
                                                      (executorch::aten::SizesType)H,
                                                      (executorch::aten::SizesType)W};
    ET_KERNEL_CHECK_MSG(ctx, executorch::runtime::resize_tensor(out, {out_sizes, 4}) == Error::Ok, InvalidArgument,
                        out, "wino8: cannot resize out");
    ET_KERNEL_CHECK_MSG(ctx, channels_last_dense(out), InvalidArgument, out,
                        "wino8: out must be dense channels-last");

    wino8::Layer L;
    L.m = (int)m;
    L.K = K;
    L.M = M;
    L.in_zp = (int)in_zp;
    L.qmin = (int)qmin;
    L.qmax = (int)qmax;
    L.rq_mode = (int)rq_mode;
    L.wpack = wpack.const_data_ptr<int8_t>();
    L.in_q = in_q.const_data_ptr<float>();
    L.off = off.const_data_ptr<int32_t>();
    L.out_mult = omul.const_data_ptr<float>();
    L.bias = bterm.const_data_ptr<float>();
    const int8_t* xd = x.const_data_ptr<int8_t>();
    int8_t* yd = out.mutable_data_ptr<int8_t>();

    int rc;
    const char* path;
    // WINO8_TEST_NO_SDOT=1 (test hook): behave as on a CPU without SDOT.
    static const bool has_dot = wino8::neon_dot_available() && getenv("WINO8_TEST_NO_SDOT") == 0;
    if (has_dot)
    {
        wino8::Pool pool;
#if WINO8_USE_PTHREADPOOL
        pthreadpool_t tp = executorch::extension::threadpool::get_pthreadpool();
        if (tp)
        {
            pool.nthreads = (int)pthreadpool_get_threads_count(tp);
            pool.run = pool_run;
            pool.impl = tp;
        }
#endif
        rc = wino8::conv_nhwc(L, xd, H, W, yd, &pool);
        path = "neon-sdot";
    }
    else
    {
#if defined(__aarch64__)
        static const bool allow = getenv("WINO8_ALLOW_SCALAR") != 0;
        if (!allow)
        {
            ET_LOG(Error, "wino8: this CPU has no SDOT (ASIMDDP); a wino8 model must not be used here");
            ctx.fail(Error::NotSupported);
            return out;
        }
#endif
        rc = wino8::conv_nhwc_scalar(L, xd, H, W, yd);
        g_scalar_calls++;
        path = "scalar";
    }
    if (rc != wino8::W8_OK)
    {
        ET_LOG(Error, "wino8: conv failed (%d)", rc);
        ctx.fail(rc == wino8::W8_ENOMEM ? Error::MemoryAllocationFailed : Error::InvalidArgument);
        return out;
    }
    if (!g_logged.exchange(true, std::memory_order_relaxed))
        ET_LOG(Info, "wino8_conv3x3_nhwc: %s path", path);
    return out;
}

namespace {
// WINO8_STATS=1: print call counts and scratch size at exit.
struct ExitStats
{
    ~ExitStats()
    {
        if (!getenv("WINO8_STATS"))
            return;
        const wino8::Stats s = wino8::get_stats();
        fprintf(stderr, "wino8_stats neon_calls=%ld scalar_calls=%ld max_scratch=%zu in_ms=%.1f gemm_ms=%.1f\n",
                s.calls, g_scalar_calls.load(), wino8::scratch_bytes(), s.ms_in, s.ms_gemm);
    }
} g_exit_stats;
} // namespace

} // namespace native
} // namespace pinozcam

EXECUTORCH_LIBRARY(pinozcam, "wino8_conv3x3_nhwc.out", pinozcam::native::wino8_conv3x3_nhwc_out);
