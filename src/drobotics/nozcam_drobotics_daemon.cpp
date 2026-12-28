// Resident runner for the D-Robotics RDK X5 BPU through libdnn.
// ../common/nozcam_vendor_daemon.h serves ../PROTOCOL.md; this file loads the
// model and runs one canvas. The vendor runtime (libdnn,
// libhbrt_bayes_aarch64) ships with the board image and is an external
// dependency; build.sh says where its headers come from.
//
// This talks to the C API rather than the board's hobot_dnn Python module
// for a measured reason, not a stylistic one. Fed the same .bin and the
// same frame, the Python wrapper produced tensors whose cosine similarity
// against the fp32 graph was 0.69-0.98 and whose magnitudes were off by up
// to 4x, while hrt_model_exec -- which uses this API -- reached 0.9766-
// 0.9998 and matched both the toolchain's own quantisation report and the
// quantised graph run on x86. The model was never the problem.
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include <dirent.h>
#include <sys/stat.h>

#include "nozcam_postprocess.h"
#include "nozcam_vendor_daemon.h"

#include "dnn/hb_dnn.h"
#include "dnn/hb_sys.h"

namespace {

// The canvas and the per-level head shapes are not compiled in: they are
// read from the model's tensor properties at startup (ReadModelShapes), so
// one daemon serves the 640x384 and the 1280x736 models alike.
constexpr int kLevels = nozcam::vendor::kLevels;
constexpr int kFirstStride = 8;
constexpr int kMaxProcSide = 4096;
constexpr int kAnchors = 9;
constexpr int kClasses = 1;
constexpr int kNumOutputs = nozcam::vendor::kNumOutputs;

// Per-level output height/width, filled by ReadModelShapes before the first
// inference and constant afterwards.
int g_level_h[kLevels] = {0, 0, 0, 0, 0};
int g_level_w[kLevels] = {0, 0, 0, 0, 0};

// Return expected channels for a single model head.
int ExpectedChannels(int i) {
  return (i < kLevels) ? kAnchors * kClasses : kAnchors * 4;
}

// Convert the HWC uint8 wire frame to the float32 the model takes, in the
// model's input layout. Values stay 0-255: normalisation is compiled into
// the graph, which is why the exported model is the "raw" one.
void HwcU8ToF32(const std::uint8_t* src, int h, int w, bool nhwc,
                float* dst) {
  if (nhwc) {
    const std::size_t n = static_cast<std::size_t>(h) * w * 3;
    for (std::size_t i = 0; i < n; ++i) dst[i] = static_cast<float>(src[i]);
    return;
  }
  for (int c = 0; c < 3; ++c) {
    for (int y = 0; y < h; ++y) {
      for (int x = 0; x < w; ++x) {
        dst[(c * h + y) * w + x] =
            static_cast<float>(src[(y * w + x) * 3 + c]);
      }
    }
  }
}

// Pick the single .bin model when handed a directory instead of a file.
// The plugin passes a directory so the model name lives in one place.
bool ResolveModelInDir(const std::string& dir, std::string* out) {
  DIR* d = ::opendir(dir.c_str());
  if (d == nullptr) return false;
  std::string found;
  int hits = 0;
  struct dirent* e;
  while ((e = ::readdir(d)) != nullptr) {
    const std::string name(e->d_name);
    if (name.size() < 5) continue;
    if (name.compare(name.size() - 4, 4, ".bin") != 0) continue;
    found = dir + "/" + name;
    ++hits;
  }
  ::closedir(d);
  if (hits != 1) return false;
  *out = found;
  return true;
}

// True when a float32 tensor is stored densely: the aligned shape equals
// the valid shape and the buffer holds exactly that many floats, so it can
// be read and written as a plain array without per-row strides.
bool DenseF32(const hbDNNTensorProperties& p) {
  if (p.tensorType != HB_DNN_TENSOR_TYPE_F32) return false;
  if (p.alignedShape.numDimensions != p.validShape.numDimensions) {
    return false;
  }
  std::size_t n = 1;
  for (int i = 0; i < p.validShape.numDimensions; ++i) {
    const int dim = p.validShape.dimensionSize[i];
    if (dim <= 0 || p.alignedShape.dimensionSize[i] != dim) return false;
    n *= static_cast<std::size_t>(dim);
  }
  return p.alignedByteSize >= 0 &&
         static_cast<std::size_t>(p.alignedByteSize) == n * sizeof(float);
}

// Read the canvas size and the per-level head shapes from the model, and
// check that they fit together the way the postprocess assumes:
//   input   one 4-D float32 tensor, batch 1, 3 channels, NCHW or NHWC
//   output  i < 5: score head of level i, (anchors*classes, h_i, w_i)
//           i >= 5: box head of level i-5, (anchors*4, h_i, w_i)
//           float32, NCHW, dense (the model ends in CPU-side transposes
//           back to NCHW, which is what the shipped .bin reports)
//   level   stride s_i = 8 << i; w_i * s_i == W exactly (the postprocess
//           derives the stride as W / w_i), h_i == ceil(H / s_i)
// On success fills *proc_w, *proc_h, *nhwc and g_level_h / g_level_w.
bool ReadModelShapes(hbDNNHandle_t model, int* proc_w, int* proc_h,
                     bool* nhwc, std::string* err) {
  char msg[256];
  int in_count = 0;
  int out_count = 0;
  if (hbDNNGetInputCount(&in_count, model) != 0 ||
      hbDNNGetOutputCount(&out_count, model) != 0) {
    *err = "could not read the tensor counts";
    return false;
  }
  if (in_count != 1 || out_count != kNumOutputs) {
    std::snprintf(msg, sizeof(msg),
                  "model has %d input(s) / %d output(s), expected 1 / %d",
                  in_count, out_count, kNumOutputs);
    *err = msg;
    return false;
  }
  hbDNNTensorProperties in{};
  if (hbDNNGetInputTensorProperties(&in, model, 0) != 0) {
    *err = "could not read the input properties";
    return false;
  }
  const hbDNNTensorShape& is = in.validShape;
  if (is.numDimensions != 4 ||
      (in.tensorLayout != HB_DNN_LAYOUT_NCHW &&
       in.tensorLayout != HB_DNN_LAYOUT_NHWC) ||
      !DenseF32(in)) {
    std::snprintf(msg, sizeof(msg),
                  "model input has %d dims, layout %d, type %d, %d bytes; "
                  "expected a dense 4-D float32 NCHW or NHWC featuremap",
                  is.numDimensions, in.tensorLayout, in.tensorType,
                  in.alignedByteSize);
    *err = msg;
    return false;
  }
  *nhwc = (in.tensorLayout == HB_DNN_LAYOUT_NHWC);
  const int c = is.dimensionSize[*nhwc ? 3 : 1];
  const int h = is.dimensionSize[*nhwc ? 1 : 2];
  const int w = is.dimensionSize[*nhwc ? 2 : 3];
  if (is.dimensionSize[0] != 1 || c != 3) {
    std::snprintf(msg, sizeof(msg),
                  "model input is [%d,%d,%d,%d], expected batch 1 with 3 "
                  "channels", is.dimensionSize[0], is.dimensionSize[1],
                  is.dimensionSize[2], is.dimensionSize[3]);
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
    hbDNNTensorProperties p{};
    if (hbDNNGetOutputTensorProperties(&p, model, i) != 0) {
      std::snprintf(msg, sizeof(msg),
                    "could not read output %d properties", i);
      *err = msg;
      return false;
    }
    // numel alone cannot catch a channel/spatial swap, so check each dim.
    const int l = i % kLevels;
    const int stride = kFirstStride << l;
    const int want_c = ExpectedChannels(i);
    const int want_h = (h + stride - 1) / stride;
    const int want_w = w / stride;
    const hbDNNTensorShape& s = p.validShape;
    const bool rank_ok = (s.numDimensions == 3 || s.numDimensions == 4) &&
                         (s.numDimensions == 3 || s.dimensionSize[0] == 1);
    const int off = (s.numDimensions == 4) ? 1 : 0;
    const int got_c = rank_ok ? s.dimensionSize[off] : -1;
    const int got_h = rank_ok ? s.dimensionSize[off + 1] : -1;
    const int got_w = rank_ok ? s.dimensionSize[off + 2] : -1;
    if (!rank_ok || p.tensorLayout != HB_DNN_LAYOUT_NCHW || !DenseF32(p) ||
        got_c != want_c || got_h != want_h || got_w != want_w ||
        want_w * stride != w) {
      std::snprintf(msg, sizeof(msg),
                    "output %d is shape [%d,%d,%d] (%d dims, layout %d, "
                    "type %d), expected dense float32 NCHW [%d,%d,%d] for a "
                    "%dx%d input at stride %d -- wrong model?",
                    i, got_c, got_h, got_w, s.numDimensions, p.tensorLayout,
                    p.tensorType, want_c, want_h, want_w, w, h, stride);
      *err = msg;
      return false;
    }
    g_level_h[l] = got_h;
    g_level_w[l] = got_w;
  }
  *proc_w = w;
  *proc_h = h;
  return true;
}

}  // namespace

// Run resident D-Robotics daemon for the shared binary frame protocol.
int main(int argc, char** argv) {
  if (argc < 2) {
    std::fprintf(stderr,
                 "usage: %s <model.bin|model_dir> [proc_w] [proc_h] "
                 "[score_thr] [sensitivity] [cpus] [nice]\n"
                 "  proc_w proc_h  0 0 = take the canvas from the model;\n"
                 "                 any other pair must match the model\n",
                 argv[0]);
    return 2;
  }
  nozcam::vendor::Daemon daemon;
  if (!daemon.Start(argc, argv)) return 3;
  daemon.StartScoring();

  std::string model_path = argv[1];
  struct stat st;
  if (::stat(model_path.c_str(), &st) == 0 && S_ISDIR(st.st_mode)) {
    std::string picked;
    if (!ResolveModelInDir(model_path, &picked)) {
      std::fprintf(stderr, "expected exactly one .bin under %s\n",
                   model_path.c_str());
      return 2;
    }
    model_path = picked;
  }

  hbPackedDNNHandle_t packed = nullptr;
  const char* files[1] = {model_path.c_str()};
  if (hbDNNInitializeFromFiles(&packed, files, 1) != 0) {
    std::fprintf(stderr,
                 "hbDNNInitializeFromFiles failed for %s -- check that this "
                 ".bin was compiled for this SoC (march bayes-e on an X5)\n",
                 model_path.c_str());
    return 3;
  }
  const char** names = nullptr;
  int name_count = 0;
  if (hbDNNGetModelNameList(&names, &name_count, packed) != 0 ||
      name_count < 1) {
    std::fprintf(stderr, "the packed model contains no graphs\n");
    return 3;
  }
  hbDNNHandle_t model = nullptr;
  if (hbDNNGetModelHandle(&model, packed, names[0]) != 0) {
    std::fprintf(stderr, "hbDNNGetModelHandle failed\n");
    return 3;
  }

  // ---- Canvas and head shapes come from the model, ONCE. A model that
  // does not fit the postprocess, or a caller expecting another canvas, is
  // refused here, at startup, with the reason on stderr. ----
  bool in_nhwc = false;
  int proc_w = 0, proc_h = 0;
  std::string shape_err;
  if (!ReadModelShapes(model, &proc_w, &proc_h, &in_nhwc, &shape_err)) {
    std::fprintf(stderr, "unsupported model %s: %s\n", model_path.c_str(),
                 shape_err.c_str());
    return 3;
  }
  if (!daemon.SetCanvas(model_path, proc_w, proc_h, g_level_h, g_level_w)) {
    return 3;
  }

  // Allocate once and reuse: the arena is the same for every frame because
  // the working resolution is fixed per model, and per-frame allocation
  // would show up in the latency this daemon exists to keep low.
  hbDNNTensor input{};
  if (hbDNNGetInputTensorProperties(&input.properties, model, 0) != 0) {
    std::fprintf(stderr, "could not read the input properties\n");
    return 3;
  }
  const std::size_t in_elems =
      static_cast<std::size_t>(3) * proc_h * proc_w;
  if (hbSysAllocCachedMem(&input.sysMem[0],
                          static_cast<std::uint32_t>(in_elems *
                                                     sizeof(float))) != 0) {
    std::fprintf(stderr, "could not allocate the input tensor\n");
    return 3;
  }

  std::vector<hbDNNTensor> outputs(kNumOutputs);
  for (int i = 0; i < kNumOutputs; ++i) {
    if (hbDNNGetOutputTensorProperties(&outputs[i].properties, model, i) != 0) {
      std::fprintf(stderr, "could not read output %d properties\n", i);
      return 3;
    }
    if (hbSysAllocCachedMem(
            &outputs[i].sysMem[0],
            static_cast<std::uint32_t>(
                outputs[i].properties.alignedByteSize)) != 0) {
      std::fprintf(stderr, "could not allocate output %d\n", i);
      return 3;
    }
  }

  // One real inference before the pipe loop, as the other daemons do: it
  // proves hbDNNInfer actually executes rather than that the file merely
  // parsed, and it moves any first-run allocation off the first real frame.
  auto run_once = [&]() -> bool {
    if (hbSysFlushMem(&input.sysMem[0], HB_SYS_MEM_CACHE_CLEAN) != 0) {
      return false;
    }
    hbDNNTaskHandle_t task = nullptr;
    hbDNNInferCtrlParam ctrl;
    HB_DNN_INITIALIZE_INFER_CTRL_PARAM(&ctrl);
    hbDNNTensor* out_ptr = outputs.data();
    if (hbDNNInfer(&task, &out_ptr, &input, model, &ctrl) != 0) return false;
    const bool ok = hbDNNWaitTaskDone(task, 0) == 0;
    hbDNNReleaseTask(task);
    if (!ok) return false;
    for (int i = 0; i < kNumOutputs; ++i) {
      if (hbSysFlushMem(&outputs[i].sysMem[0],
                        HB_SYS_MEM_CACHE_INVALIDATE) != 0) {
        return false;
      }
    }
    return true;
  };

  std::memset(input.sysMem[0].virAddr, 0, input.sysMem[0].memSize);
  if (!run_once()) {
    std::fprintf(stderr, "warm-up inference failed\n");
    return 3;
  }
  std::fprintf(stderr,
               "daemon ready: model=%s in_bytes(HWC u8)=%zu\n",
               model_path.c_str(), in_elems);

  daemon.Serve([&](const std::uint8_t* canvas, const nozcam::Params& params,
                   nozcam::Result* result, std::string* error) {
    HwcU8ToF32(canvas, proc_h, proc_w, in_nhwc,
               static_cast<float*>(input.sysMem[0].virAddr));
    if (!run_once()) {
      *error = "inference failed";
      return false;
    }
    // Five levels, each carrying both heads: outputs 0-4 are the class
    // scores and 5-9 the boxes, in ascending stride order.
    std::vector<nozcam::HeadLevel> levels(kLevels);
    for (int l = 0; l < kLevels; ++l) {
      levels[l].cls =
          static_cast<const float*>(outputs[l].sysMem[0].virAddr);
      levels[l].box =
          static_cast<const float*>(outputs[kLevels + l].sysMem[0].virAddr);
      levels[l].height = g_level_h[l];
      levels[l].width = g_level_w[l];
    }
    *result = nozcam::Postprocess(levels, params);
    return true;
  });

  for (int i = 0; i < kNumOutputs; ++i) hbSysFreeMem(&outputs[i].sysMem[0]);
  hbSysFreeMem(&input.sysMem[0]);
  hbDNNRelease(packed);
  return 0;
}
