// Resident runner for the Allwinner A733 and T527 NPUs through AWNN/VIPLite.
// ../common/nozcam_vendor_daemon.h serves ../PROTOCOL.md; this file loads the
// model and runs one canvas. Vendor SDK sources, headers and libraries are
// external dependencies documented in README.md.
#include <cstdint>
#include <cstdio>
#include <string>
#include <vector>

#include "nozcam_postprocess.h"
#include "nozcam_vendor_daemon.h"
#include "nozcam_allwinner_run_guard.h"

#include "awnn_internal.h"  // full Awnn_Context_t -- needed to validate
                            // input/output tensor shapes before trusting
                            // them, same bar as the other two daemons.
#include "awnn_lib.h"
extern "C" {
#include "awnn_quantize.h"  // fp32_to_fp16
}

namespace {

// The canvas and the head shapes come from the loaded .nb, so one daemon
// serves the 640x384 models and larger ones such as 1280x736. Strides are
// fixed by the RetinaNet FPN: P3..P7 = 8, 16, 32, 64, 128.
constexpr int kLevels = nozcam::vendor::kLevels;
constexpr int kFirstStride = 8;
// Bounds on an accepted canvas: the input buffer is sized from it, and a
// corrupt .nb must not turn into a huge allocation.
constexpr int kMaxProcSide = 4096;
constexpr int kAnchors = 9;
constexpr int kClasses = 1;
constexpr int kNumOutputs = nozcam::vendor::kNumOutputs;
// awnn_set_input_buffers() copies as many bytes as the driver's own input
// buffer has. A driver may round that up, so ours is one page longer than the
// picture and the copy never reads past it.
constexpr std::size_t kInputSlack = 4096 / sizeof(unsigned short);

// Per-level output height/width, filled by ReadModelShapes before the first
// frame and never changed afterwards.
int g_level_h[kLevels] = {0, 0, 0, 0, 0};
int g_level_w[kLevels] = {0, 0, 0, 0, 0};

// Return expected channels for a single model head.
int ExpectedChannels(int i) {
  return (i < kLevels) ? kAnchors * kClasses : kAnchors * 4;
}

// Return expected head element count from output grid shape.
std::size_t ExpectedElems(int i) {
  const int l = i % kLevels;
  return static_cast<std::size_t>(ExpectedChannels(i)) * g_level_h[l] *
         g_level_w[l];
}

// Convert the HWC wire frame to the CHW FP16 layout required by VIPLite.
// Normalisation is part of the compiled graph.
void HwcU8ToChwFp16(const std::uint8_t* src, int h, int w,
                    unsigned short* dst) {
  for (int c = 0; c < 3; ++c) {
    for (int y = 0; y < h; ++y) {
      for (int x = 0; x < w; ++x) {
        const std::uint8_t px = src[(y * w + x) * 3 + c];
        dst[(c * h + y) * w + x] = fp32_to_fp16(static_cast<float>(px));
      }
    }
  }
}

// VIPLite reports dimensions as [W, H, C, N].
bool ShapeOk(const Awnn_params_t& p, int want_w, int want_h, int want_c) {
  const auto& t = p.vip_param;
  return t.num_of_dims == 4 && static_cast<int>(t.sizes[0]) == want_w &&
         static_cast<int>(t.sizes[1]) == want_h &&
         static_cast<int>(t.sizes[2]) == want_c && t.sizes[3] == 1;
}

// Read the model's canvas and check all ten heads against it. Rejects the
// wrong model before the first frame, with the reason in *err.
bool ReadModelShapes(const Awnn_Context_t& ctx, int* proc_w, int* proc_h,
                     std::string* err) {
  char msg[224];
  if (ctx.input_count != 1 || ctx.output_count != kNumOutputs) {
    std::snprintf(msg, sizeof(msg),
                  "model has %u input(s) / %u output(s), expected 1 / %d",
                  ctx.input_count, ctx.output_count, kNumOutputs);
    *err = msg;
    return false;
  }
  const auto& in = ctx.input_params[0].vip_param;
  if (in.data_format != VIP_BUFFER_FORMAT_FP16) {
    std::snprintf(msg, sizeof(msg),
                  "model input has data_format=%d, expected %d (FP16)",
                  static_cast<int>(in.data_format),
                  static_cast<int>(VIP_BUFFER_FORMAT_FP16));
    *err = msg;
    return false;
  }
  const int w = static_cast<int>(in.sizes[0]);
  const int h = static_cast<int>(in.sizes[1]);
  if (!ShapeOk(ctx.input_params[0], w, h, 3)) {
    std::snprintf(msg, sizeof(msg),
                  "model input is [%u,%u,%u,%u] (n_dims=%u), expected "
                  "[W,H,3,1]", in.sizes[0], in.sizes[1], in.sizes[2],
                  in.sizes[3], in.num_of_dims);
    *err = msg;
    return false;
  }
  const int last_stride = kFirstStride << (kLevels - 1);
  if (h < last_stride || w < last_stride || h > kMaxProcSide ||
      w > kMaxProcSide || w % last_stride != 0) {
    std::snprintf(msg, sizeof(msg),
                  "model input %dx%d is outside %dx%d .. %dx%d, or its width "
                  "is not a multiple of %d", w, h, last_stride, last_stride,
                  kMaxProcSide, kMaxProcSide, last_stride);
    *err = msg;
    return false;
  }
  for (int l = 0; l < kLevels; ++l) {
    const int stride = kFirstStride << l;
    g_level_h[l] = (h + stride - 1) / stride;
    g_level_w[l] = w / stride;
  }
  for (int i = 0; i < kNumOutputs; ++i) {
    const int l = i % kLevels;
    const Awnn_params_t& out = ctx.output_params[i];
    if (!ShapeOk(out, g_level_w[l], g_level_h[l], ExpectedChannels(i)) ||
        out.elements != ExpectedElems(i)) {
      const auto& t = out.vip_param;
      std::snprintf(msg, sizeof(msg),
                    "output %d is [%u,%u,%u,%u] (n_dims=%u, %u elements), "
                    "expected [%d,%d,%d,1] for a %dx%d input -- wrong model?",
                    i, t.sizes[0], t.sizes[1], t.sizes[2], t.sizes[3],
                    t.num_of_dims, static_cast<unsigned>(out.elements),
                    g_level_w[l], g_level_h[l], ExpectedChannels(i), w, h);
      *err = msg;
      return false;
    }
  }
  *proc_w = w;
  *proc_h = h;
  return true;
}

}  // namespace

// Run resident Allwinner daemon for the shared binary frame protocol.
int main(int argc, char** argv) {
  if (argc < 2) {
    std::fprintf(stderr,
                 "usage: %s <model.nb> [proc_w proc_h score_thr sens]"
                 " [cpus nice]\n"
                 "  binary protocol on stdin/stdout, see ../PROTOCOL.md\n",
                 argv[0]);
    return 2;
  }

  nozcam::vendor::Daemon daemon;
  if (!daemon.Start(argc, argv)) return 3;
  // VIPLite logs to stdout. Line by line, so that its lines come before ours:
  // the plugin shows the last line as the reason when a start fails, and that
  // was "vip_destroy_network[412], network object is NULL".
  std::setvbuf(stdout, nullptr, _IOLBF, 0);
  daemon.StartScoring();

  const std::string model_path = argv[1];

  awnn_init();
  Awnn_Context_t* ctx = awnn_create(model_path.c_str());
  if (!ctx) {
    std::fprintf(stderr, "awnn_create failed for %s -- check dmesg / "
                          "/dev/vipcore, and that this .nb was built for "
                          "this exact silicon\n", model_path.c_str());
    return 3;
  }

  int proc_w = 0, proc_h = 0;
  std::string shape_error;
  if (!ReadModelShapes(*ctx, &proc_w, &proc_h, &shape_error)) {
    std::fprintf(stderr, "%s: %s\n", model_path.c_str(),
                 shape_error.c_str());
    return 3;
  }
  if (!daemon.SetCanvas(model_path, proc_w, proc_h, g_level_h, g_level_w)) {
    return 3;
  }
  std::size_t output_sizes[kNumOutputs];
  for (int i = 0; i < kNumOutputs; ++i) output_sizes[i] = ExpectedElems(i);

  const std::size_t in_elems =
      static_cast<std::size_t>(proc_w) * proc_h * 3;
  std::vector<unsigned short> in_fp16(in_elems + kInputSlack);
  void* input_buffers[1] = {in_fp16.data()};

  // Warm-up: one real inference before the pipe loop starts -- proves
  // awnn_run() actually executes, not just that awnn_create() parsed the
  // file, and moves any first-run allocator growth off the first real
  // frame. Same rationale as the other two daemons.
  std::fill(in_fp16.begin(), in_fp16.end(), fp32_to_fp16(0.0f));
  awnn_set_input_buffers(ctx, input_buffers);
  float** outs = awnn_get_output_buffers(ctx);
  if (!outs ||
      !nozcam::allwinner::RunAwnnWithObservedStatus(
          [&ctx]() { return awnn_run(ctx); }, outs, output_sizes, kNumOutputs)) {
    std::fprintf(stderr, "awnn_run warm-up failed\n");
    return 3;
  }

  std::fprintf(stderr, "daemon ready: model=%s canvas=%dx%d "
               "in_bytes(HWC u8)=%zu\n",
               model_path.c_str(), proc_w, proc_h, in_elems);

  daemon.Serve([&](const std::uint8_t* canvas, const nozcam::Params& params,
                   nozcam::Result* result, std::string* error) {
    HwcU8ToChwFp16(canvas, proc_h, proc_w, in_fp16.data());
    awnn_set_input_buffers(ctx, input_buffers);
    outs = awnn_get_output_buffers(ctx);
    if (!nozcam::allwinner::RunAwnnWithObservedStatus(
            [&ctx]() { return awnn_run(ctx); }, outs, output_sizes,
            kNumOutputs)) {
      *error = "awnn_run failed";
      return false;
    }
    std::vector<nozcam::HeadLevel> levels(kLevels);
    for (int l = 0; l < kLevels; ++l) {
      levels[l].cls = outs[l];
      levels[l].box = outs[kLevels + l];
      levels[l].height = g_level_h[l];
      levels[l].width = g_level_w[l];
    }
    *result = nozcam::Postprocess(levels, params);
    return true;
  });

  awnn_destroy(ctx);
  awnn_uninit();
  return 0;
}
