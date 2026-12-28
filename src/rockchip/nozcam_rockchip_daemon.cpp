// Resident runner for Rockchip RK3566, RK3576 and RK3588 NPUs.
// ../common/nozcam_vendor_daemon.h serves ../PROTOCOL.md; this file loads the
// model and runs one canvas. The vendor RKNN SDK and runtime are external
// dependencies; build and deployment requirements are documented in
// README.md.

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <string>
#include <sys/stat.h>
#include <vector>

#include "nozcam_postprocess.h"
#include "nozcam_vendor_daemon.h"
#include "rknn_api.h"

namespace {

// The canvas size and the five head shapes come from the model itself
// (input/output attributes, read once at startup by ReadModelShapes), so one
// daemon serves the 640x384 models and larger ones such as 1280x736. Strides
// are fixed by the RetinaNet FPN: P3..P7 = 8, 16, 32, 64, 128.
constexpr int kLevels = nozcam::vendor::kLevels;
constexpr int kFirstStride = 8;
// Bounds on an accepted canvas: the input buffers are sized from it, and a
// corrupt .rknn must not turn into a huge allocation.
constexpr int kMaxProcSide = 4096;
constexpr int kAnchors = 9;
constexpr int kClasses = 1;
constexpr int kNumOutputs = nozcam::vendor::kNumOutputs;

// Per-level output height/width, filled by ReadModelShapes before the first
// frame and never changed afterwards.
int g_level_h[kLevels] = {0, 0, 0, 0, 0};
int g_level_w[kLevels] = {0, 0, 0, 0, 0};

// A model may end before the sigmoid of its score heads. They then leave the
// NPU as int8 and this table makes the scores. The NPU computes a sigmoid in
// float16 or int8, where scores near 1 become equal: the postprocess keeps
// six boxes, and small ones push out the large one that is the alarm.
bool g_before_sigmoid = false;
float g_score_of[kLevels][256];

// Tell the two kinds of score heads apart by the lowest number the output can
// hold: a sigmoid has none below 0. Fills the table of level l.
bool EndsBeforeSigmoid(const rknn_tensor_attr& attr, int l) {
  if (attr.type != RKNN_TENSOR_INT8 ||
      attr.qnt_type != RKNN_TENSOR_QNT_AFFINE_ASYMMETRIC ||
      static_cast<float>(-128 - attr.zp) * attr.scale > -1.0f) {
    return false;
  }
  for (int v = -128; v < 128; ++v) {
    const double x = static_cast<double>(v - attr.zp) * attr.scale;
    g_score_of[l][static_cast<std::uint8_t>(v)] =
        static_cast<float>(1.0 / (1.0 + std::exp(-x)));
  }
  return true;
}

// Return expected channels for head i.
int ExpectedChannels(int i) {
  return (i < kLevels) ? kAnchors * kClasses : kAnchors * 4;
}

// Return expected elements for head i after layout conversion.
std::size_t ExpectedElems(int i) {
  const int l = i % kLevels;
  return static_cast<std::size_t>(ExpectedChannels(i)) * g_level_h[l] *
         g_level_w[l];
}

// Only a test names another file.
#ifndef NOZCAM_DT_COMPATIBLE
#define NOZCAM_DT_COMPATIBLE "/proc/device-tree/compatible"
#endif

// Detect supported Rockchip SoC family from device-tree compatibility list.
// A board name is not a reliable SoC identifier; the device tree is.
bool DetectChip(std::string* out) {
  FILE* f = std::fopen(NOZCAM_DT_COMPATIBLE, "rb");
  if (!f) return false;
  char buf[512];
  const std::size_t n = std::fread(buf, 1, sizeof(buf) - 1, f);
  std::fclose(f);
  if (n == 0) return false;
  buf[n] = '\0';
  for (std::size_t i = 0; i < n;) {
    const char* entry = buf + i;
    const char* comma = std::strchr(entry, ',');
    if (comma && std::strncmp(entry, "rockchip,", 9) == 0) {
      const char* chip = comma + 1;
      if (std::strchr(chip, '-') == nullptr) {   // skip board entries
        *out = chip;
        return true;
      }
    }
    i += std::strlen(entry) + 1;
  }
  return false;
}

// Map SoC name to core count for runtime configuration.
// A single-core device must not receive an explicit RKNN core mask.
int CoreCountFor(const std::string& chip) {
  if (chip == "rk3588") return 3;
  if (chip == "rk3576") return 2;
  return 1;
}

// Resolve model path inside a directory by matching '*<chip>*.rknn'.
// Select <directory>/*<chip>*.rknn when the caller supplies a directory.
bool FindModelInDir(const std::string& dir, const std::string& chip,
                    std::string* out) {
  DIR* d = ::opendir(dir.c_str());
  if (!d) return false;
  struct dirent* e;
  bool found = false;
  while ((e = ::readdir(d)) != nullptr) {
    const std::string name = e->d_name;
    if (name.size() < 6 || name.substr(name.size() - 5) != ".rknn") continue;
    if (name.find(chip) == std::string::npos) continue;
    *out = dir + "/" + name;
    found = true;
    break;
  }
  ::closedir(d);
  return found;
}

// Load whole model file into memory once before initialization.
void* ReadWholeFile(const std::string& path, std::size_t* size_out) {
  FILE* f = std::fopen(path.c_str(), "rb");
  if (!f) return nullptr;
  std::fseek(f, 0, SEEK_END);
  const long size = std::ftell(f);
  std::fseek(f, 0, SEEK_SET);
  if (size <= 0) { std::fclose(f); return nullptr; }
  void* buf = std::malloc(static_cast<std::size_t>(size));
  if (buf && std::fread(buf, 1, static_cast<std::size_t>(size), f) !=
                 static_cast<std::size_t>(size)) {
    std::free(buf);
    buf = nullptr;
  }
  std::fclose(f);
  if (buf) *size_out = static_cast<std::size_t>(size);
  return buf;
}

// Read the canvas size and the per-level head shapes from the model, and
// check that they fit together the way the postprocess assumes:
//   input   one 4-D tensor with 3 channels, NCHW or NHWC per attr.fmt
//   output  i < 5: score head of level i, (anchors*classes, h_i, w_i)
//           i >= 5: box head of level i-5, (anchors*4, h_i, w_i)
//   level   stride s_i = 8 << i; w_i * s_i == W exactly (the postprocess
//           derives the stride as W / w_i), h_i == ceil(H / s_i)
// RKNN reports NCHW dims for the declared output shape regardless of the
// runtime data_format, so output dims are [1, C, H, W] or [C, H, W].
// On success fills *proc_w, *proc_h and g_level_h / g_level_w.
bool ReadModelShapes(rknn_context ctx, int* proc_w, int* proc_h,
                     std::string* err) {
  char msg[224];
  rknn_input_output_num io;
  std::memset(&io, 0, sizeof(io));
  if (rknn_query(ctx, RKNN_QUERY_IN_OUT_NUM, &io, sizeof(io)) != 0) {
    *err = "rknn_query IN_OUT_NUM failed";
    return false;
  }
  if (io.n_input != 1 || io.n_output != kNumOutputs) {
    std::snprintf(msg, sizeof(msg),
                  "model has %u input(s) / %u output(s), expected 1 / %d",
                  io.n_input, io.n_output, kNumOutputs);
    *err = msg;
    return false;
  }
  rknn_tensor_attr in;
  std::memset(&in, 0, sizeof(in));
  in.index = 0;
  if (rknn_query(ctx, RKNN_QUERY_INPUT_ATTR, &in, sizeof(in)) != 0) {
    *err = "rknn_query INPUT_ATTR failed";
    return false;
  }
  if (in.n_dims != 4 ||
      (in.fmt != RKNN_TENSOR_NHWC && in.fmt != RKNN_TENSOR_NCHW)) {
    std::snprintf(msg, sizeof(msg),
                  "model input has %u dims in format %d, expected a 4-D "
                  "NHWC or NCHW tensor", in.n_dims, static_cast<int>(in.fmt));
    *err = msg;
    return false;
  }
  const bool nhwc = (in.fmt == RKNN_TENSOR_NHWC);
  const int c = static_cast<int>(in.dims[nhwc ? 3 : 1]);
  const int h = static_cast<int>(in.dims[nhwc ? 1 : 2]);
  const int w = static_cast<int>(in.dims[nhwc ? 2 : 3]);
  if (in.dims[0] != 1 || c != 3) {
    std::snprintf(msg, sizeof(msg),
                  "model input is [%u,%u,%u,%u], expected batch 1 with 3 "
                  "channels", in.dims[0], in.dims[1], in.dims[2], in.dims[3]);
    *err = msg;
    return false;
  }
  const int last_stride = kFirstStride << (kLevels - 1);
  if (h < last_stride || w < last_stride || h > kMaxProcSide ||
      w > kMaxProcSide) {
    std::snprintf(msg, sizeof(msg),
                  "model input %dx%d is outside %dx%d .. %dx%d", w, h,
                  last_stride, last_stride, kMaxProcSide, kMaxProcSide);
    *err = msg;
    return false;
  }
  for (int i = 0; i < kNumOutputs; ++i) {
    rknn_tensor_attr attr;
    std::memset(&attr, 0, sizeof(attr));
    attr.index = static_cast<uint32_t>(i);
    if (rknn_query(ctx, RKNN_QUERY_OUTPUT_ATTR, &attr, sizeof(attr)) != 0) {
      std::snprintf(msg, sizeof(msg), "rknn_query OUTPUT_ATTR failed for "
                    "output %d", i);
      *err = msg;
      return false;
    }
    // numel alone cannot catch a channel/spatial swap, so check each dim.
    const int l = i % kLevels;
    const int stride = kFirstStride << l;
    const int want_c = ExpectedChannels(i);
    const int want_h = (h + stride - 1) / stride;
    const int want_w = w / stride;
    const bool rank_ok = (attr.n_dims == 3 || attr.n_dims == 4);
    const int off = (attr.n_dims == 4) ? 1 : 0;
    const int got_c = rank_ok ? static_cast<int>(attr.dims[off]) : -1;
    const int got_h = rank_ok ? static_cast<int>(attr.dims[off + 1]) : -1;
    const int got_w = rank_ok ? static_cast<int>(attr.dims[off + 2]) : -1;
    if (!rank_ok || got_c != want_c || got_h != want_h || got_w != want_w ||
        want_w * stride != w) {
      std::snprintf(msg, sizeof(msg),
                    "output %d is shape [%d,%d,%d] (n_dims=%u), expected "
                    "[%d,%d,%d] for a %dx%d input at stride %d -- wrong "
                    "model?", i, got_c, got_h, got_w, attr.n_dims, want_c,
                    want_h, want_w, w, h, stride);
      *err = msg;
      return false;
    }
    g_level_h[l] = got_h;
    g_level_w[l] = got_w;
    if (i < kLevels) {
      const bool before = EndsBeforeSigmoid(attr, l);
      if (i > 0 && before != g_before_sigmoid) {
        *err = "some score heads end before the sigmoid and some after it";
        return false;
      }
      g_before_sigmoid = before;
    }
    if (attr.n_elems != ExpectedElems(i)) {
      std::snprintf(msg, sizeof(msg),
                    "output %d reports %u elements, expected %zu", i,
                    attr.n_elems, ExpectedElems(i));
      *err = msg;
      return false;
    }
  }
  *proc_w = w;
  *proc_h = h;
  return true;
}

}  // namespace

// Run resident RKNN daemon and serve fixed-size binary protocol requests.
int main(int argc, char** argv) {
  if (argc < 2) {
    std::fprintf(stderr,
                 "usage: %s <model.rknn-or-dir> [proc_w proc_h score_thr sens]"
                 " [cpus nice]\n"
                 "  <model.rknn-or-dir>: an exact .rknn path, or a directory\n"
                 "    containing nozcam-<chip>.rknn (chip auto-detected)\n"
                 "  proc_w proc_h  0 0 = take the canvas from the model;\n"
                 "    anything else must match the model's canvas\n"
                 "  cpus  like \"0,1,2\"; empty = leave affinity alone\n"
                 "  nice  scheduling niceness; positive = yield to others\n"
                 "  binary protocol on stdin/stdout, see ../PROTOCOL.md\n",
                 argv[0]);
    return 2;
  }

  nozcam::vendor::Daemon daemon;
  if (!daemon.Start(argc, argv)) return 3;

  // ---- Chip identification, once, before touching the model ----
  std::string chip;
  if (!DetectChip(&chip)) {
    std::fprintf(stderr, "cannot read the SoC name from "
                          "/proc/device-tree/compatible\n");
    return 3;
  }
  const int cores = CoreCountFor(chip);
  daemon.StartScoring();

  // ---- Resolve the model path: exact file, or pick from a directory ----
  std::string model_path = argv[1];
  struct stat st;
  if (::stat(argv[1], &st) == 0 && S_ISDIR(st.st_mode)) {
    if (!FindModelInDir(argv[1], chip, &model_path)) {
      std::fprintf(stderr,
                   "no *%s*.rknn found in %s -- this chip needs its own "
                   "build; a model for another chip is refused by "
                   "rknn_init, it cannot be reused\n",
                   chip.c_str(), argv[1]);
      return 3;
    }
  }

  // ---- One-time load: read the file, init the NPU context ----
  std::size_t model_size = 0;
  void* model_buf = ReadWholeFile(model_path, &model_size);
  if (!model_buf) {
    std::fprintf(stderr, "cannot read %s\n", model_path.c_str());
    return 3;
  }
  rknn_context ctx = 0;
  const int init_ret =
      rknn_init(&ctx, model_buf, static_cast<uint32_t>(model_size), 0, nullptr);
  std::free(model_buf);   // rknn_init copies what it needs
  if (init_ret < 0) {
    std::fprintf(stderr,
                 "rknn_init failed (%d) for %s -- if the runtime log above "
                 "says the model is for another platform, this .rknn was "
                 "built for a different chip and must be rebuilt with "
                 "target_platform='%s'\n",
                 init_ret, model_path.c_str(), chip.c_str());
    return 3;
  }

  // Core mask ONLY on chips that support it. Calling this on a single-core
  // chip is not merely a no-op -- the validated behaviour (measured via
  // rknnlite, the C API shares the same underlying check) is that it makes
  // initialisation FAIL, so it must not be attempted at all rather than
  // attempted-and-ignored-on-error.
  if (cores > 1) {
    const rknn_core_mask mask =
        (cores == 3) ? RKNN_NPU_CORE_0_1_2 : RKNN_NPU_CORE_0_1;
    if (rknn_set_core_mask(ctx, mask) != 0) {
      std::fprintf(stderr, "WARNING: rknn_set_core_mask failed for %s "
                            "(%d cores) -- continuing on default core\n",
                   chip.c_str(), cores);
    }
  }

  // ---- Canvas and head shapes come from the model, ONCE. A model that
  // does not fit the postprocess, or a caller expecting another canvas, is
  // refused here, at startup, with the reason on stderr. ----
  int proc_w = 0, proc_h = 0;
  std::string shape_err;
  if (!ReadModelShapes(ctx, &proc_w, &proc_h, &shape_err)) {
    std::fprintf(stderr, "unsupported model %s: %s\n", model_path.c_str(),
                 shape_err.c_str());
    rknn_destroy(ctx);
    return 3;
  }
  if (!daemon.SetCanvas(model_path, proc_w, proc_h, g_level_h, g_level_w)) {
    rknn_destroy(ctx);
    return 3;
  }

  // The canvas goes in as it is: a batch of one in NHWC has the byte order of
  // the HWC wire frame. The runtime applies the mean, scale and zero point
  // the .rknn holds, whatever they are, and copies the picture in
  // rknn_inputs_set. Never widen it to float32 here: the runtime converts it
  // back on the CPU, which is slower and gives the same outputs.
  const std::size_t in_bytes =
      static_cast<std::size_t>(proc_w) * proc_h * 3;
  rknn_input rk_in;
  std::memset(&rk_in, 0, sizeof(rk_in));
  rk_in.index = 0;
  rk_in.size = static_cast<uint32_t>(in_bytes);
  rk_in.type = RKNN_TENSOR_UINT8;
  rk_in.fmt = RKNN_TENSOR_NHWC;

  rknn_output rk_out[kNumOutputs];
  std::memset(rk_out, 0, sizeof(rk_out));
  for (int i = 0; i < kNumOutputs; ++i) {
    rk_out[i].index = static_cast<uint32_t>(i);
    rk_out[i].want_float = !(g_before_sigmoid && i < kLevels);
  }
  std::vector<float> scores[kLevels];
  if (g_before_sigmoid) {
    for (int l = 0; l < kLevels; ++l) scores[l].resize(ExpectedElems(l));
  }

  // Warm-up: one real inference before the pipe loop starts, same rationale
  // as the CPU daemon (moves allocator growth off the first real frame, and
  // proves execute() actually runs, not just that the model file loaded).
  {
    std::vector<std::uint8_t> black(in_bytes);
    rk_in.buf = black.data();
    if (rknn_inputs_set(ctx, 1, &rk_in) == 0 && rknn_run(ctx, nullptr) == 0 &&
        rknn_outputs_get(ctx, kNumOutputs, rk_out, nullptr) == 0) {
      rknn_outputs_release(ctx, kNumOutputs, rk_out);
    }
  }

  std::fprintf(stderr,
               "daemon ready: chip=%s cores=%d model=%s in_bytes(HWC "
               "u8)=%zu scores=%s\n",
               chip.c_str(), cores, model_path.c_str(), in_bytes,
               g_before_sigmoid ? "table" : "model");

  daemon.Serve([&](const std::uint8_t* canvas, const nozcam::Params& params,
                   nozcam::Result* result, std::string* error) {
    rk_in.buf = const_cast<std::uint8_t*>(canvas);  // the runtime only reads
    if (rknn_inputs_set(ctx, 1, &rk_in) != 0) {
      *error = "rknn_inputs_set failed";
      return false;
    }
    if (rknn_run(ctx, nullptr) != 0) {
      *error = "rknn_run failed";
      return false;
    }
    if (rknn_outputs_get(ctx, kNumOutputs, rk_out, nullptr) != 0) {
      *error = "rknn_outputs_get failed";
      return false;
    }
    // Also when the postprocess runs out of memory, which command 5 survives.
    struct Release {
      rknn_context ctx;
      rknn_output* outputs;
      ~Release() { rknn_outputs_release(ctx, kNumOutputs, outputs); }
    } release{ctx, rk_out};
    std::vector<nozcam::HeadLevel> levels(kLevels);
    for (int l = 0; l < kLevels; ++l) {
      if (g_before_sigmoid) {
        const auto* raw = static_cast<const std::uint8_t*>(rk_out[l].buf);
        for (std::size_t k = 0; k < scores[l].size(); ++k) {
          scores[l][k] = g_score_of[l][raw[k]];
        }
        levels[l].cls = scores[l].data();
      } else {
        levels[l].cls = static_cast<const float*>(rk_out[l].buf);
      }
      levels[l].box = static_cast<const float*>(rk_out[kLevels + l].buf);
      levels[l].height = g_level_h[l];
      levels[l].width = g_level_w[l];
    }
    *result = nozcam::Postprocess(levels, params);
    return true;
  });

  rknn_destroy(ctx);
  return 0;
}
