// Resident ExecuTorch runner using a little-endian stdin/stdout protocol:
//   request   [4B cmd][4B len][payload]
//   response  [4B status][4B len][payload]
//   cmd 1 PING      empty payload                     -> "pong"
//   cmd 2 INFER     payload = [4B req_id][16B rect][HWC uint8] -> JSON
//                   rect = 4 x int32 x, y, w, h content rectangle
//   cmd 3 INFO      empty payload                     -> JSON metadata
//   cmd 4 SHUTDOWN  empty payload                     -> "bye", then exits
//   cmd 5 INFER_JPEG  the camera's JPEG               -> JSON
//
// The fixed eight-byte header remains backward-compatible; request IDs and
// content rectangles live in the INFER payload. For INFER, Python sends HWC
// uint8 and performs the production Pillow fit; this process converts to CHW
// float. INFER_JPEG (src/PROTOCOL.md, "Native vision") decodes and fits here,
// to the same bytes, and runs the same model function.

#include <cerrno>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <memory>
#include <string>
#include <vector>

#include <fcntl.h>
#include <sched.h>
#include <sys/resource.h>
#include <unistd.h>

#include <executorch/extension/data_loader/file_data_loader.h>
#include <executorch/extension/data_loader/mmap_data_loader.h>
#include <executorch/extension/runner_util/inputs.h>
#include <executorch/runtime/executor/program.h>
#include <executorch/runtime/platform/log.h>
#include <executorch/runtime/platform/runtime.h>
#if defined(__linux__) && defined(ET_USE_THREADPOOL)
#include <executorch/extension/threadpool/threadpool.h>
#endif

#include "nozcam_affinity.h"
#include "nozcam_postprocess.h"
#include "nozcam_protocol_io.h"
#include "nozcam_result_json.h"
#include "nozcam_sampler.h"
#include "nozcam_vision_protocol.h"

using executorch::extension::FileDataLoader;
using executorch::extension::MmapDataLoader;
using executorch::runtime::DataLoader;
using executorch::runtime::Error;
using executorch::runtime::EValue;
using executorch::runtime::HierarchicalAllocator;
using executorch::runtime::MemoryAllocator;
using executorch::runtime::MemoryManager;
using executorch::runtime::Method;
using executorch::runtime::Program;
using executorch::runtime::Span;
using executorch::runtime::Result;
using executorch::runtime::Tag;
using executorch::aten::TensorImpl;
using nozcam::io::DrainBounded;
using nozcam::io::ReadExact;
using nozcam::io::WriteExact;

namespace {

constexpr std::uint32_t kCmdPing = 1;
constexpr std::uint32_t kCmdInfer = 2;
constexpr std::uint32_t kCmdInfo = 3;
constexpr std::uint32_t kCmdShutdown = 4;

// The canvas size and the five head shapes come from the model itself
// (MethodMeta, read once at startup by ReadModelShapes), so one daemon serves
// the 640x384 models and larger ones such as 1280x736. Strides are fixed by
// the RetinaNet FPN: P3..P7 = 8, 16, 32, 64, 128.
constexpr int kLevels = 5;
constexpr int kFirstStride = 8;
constexpr int kAnchors = 9;
constexpr int kClasses = 1;
// Bounds on an accepted canvas: the input buffers are sized from it, and a
// corrupt or hostile .pte must not turn into a huge allocation.
constexpr int kMaxProcSide = 4096;

// Per-level output height/width, filled by ReadModelShapes before the first
// frame and never changed afterwards.
int g_level_h[kLevels] = {0, 0, 0, 0, 0};
int g_level_w[kLevels] = {0, 0, 0, 0, 0};

// Validate every dimension before postprocess indexes raw output buffers.
//   score head l: (anchors*classes, H, W)
//   box   head l: (anchors*4,       H, W)
int ExpectedChannels(int i) {
  return (i < kLevels) ? kAnchors * kClasses : kAnchors * 4;
}

// Compute the expected output tensor element count for head i.
std::size_t ExpectedElems(int i) {
  const int l = i % kLevels;
  return static_cast<std::size_t>(ExpectedChannels(i)) * g_level_h[l] *
         g_level_w[l];
}

// Return the shape of a planned float tensor as (C, H, W), accepting rank 3
// or rank 4 with batch 1, and requiring the contiguous dim order the
// postprocess indexes. Fills *err and returns false otherwise.
bool TensorChw(const executorch::runtime::TensorInfo& t, const char* what,
               std::size_t index, int chw[3], std::string* err) {
  char msg[192];
  const auto sizes = t.sizes();
  const auto order = t.dim_order();
  const std::size_t rank = sizes.size();
  if (t.scalar_type() != executorch::aten::ScalarType::Float) {
    std::snprintf(msg, sizeof(msg), "%s %zu is dtype %d, expected float32",
                  what, index, static_cast<int>(t.scalar_type()));
    *err = msg;
    return false;
  }
  if (rank != 3 && rank != 4) {
    std::snprintf(msg, sizeof(msg), "%s %zu has rank %zu, expected 3 or 4",
                  what, index, rank);
    *err = msg;
    return false;
  }
  const std::size_t off = (rank == 4) ? 1 : 0;
  if (rank == 4 && sizes[0] != 1) {
    std::snprintf(msg, sizeof(msg), "%s %zu has batch %d, expected 1", what,
                  index, static_cast<int>(sizes[0]));
    *err = msg;
    return false;
  }
  // An empty dim order means the default (contiguous) one.
  if (order.size() != 0) {
    bool contiguous = order.size() == rank;
    for (std::size_t d = 0; contiguous && d < rank; ++d) {
      contiguous = order[d] == d;
    }
    if (!contiguous) {
      std::snprintf(msg, sizeof(msg),
                    "%s %zu is not in contiguous (N)CHW dim order", what,
                    index);
      *err = msg;
      return false;
    }
  }
  for (int d = 0; d < 3; ++d) chw[d] = static_cast<int>(sizes[off + d]);
  return true;
}

// Read the canvas size and the per-level head shapes from the model, and
// check that they fit together the way the postprocess assumes:
//   input   (1, 3, H, W) float
//   output  i < 5: score head of level i, (anchors*classes, h_i, w_i)
//           i >= 5: box head of level i-5, (anchors*4, h_i, w_i)
//   level   stride s_i = 8 << i; w_i * s_i == W exactly (the postprocess
//           derives the stride as W / w_i), h_i == ceil(H / s_i)
// On success fills *proc_w, *proc_h and g_level_h / g_level_w.
bool ReadModelShapes(const executorch::runtime::MethodMeta& meta,
                     int* proc_w, int* proc_h, std::string* err) {
  char msg[224];
  if (meta.num_inputs() != 1) {
    std::snprintf(msg, sizeof(msg), "model has %zu inputs, expected 1",
                  meta.num_inputs());
    *err = msg;
    return false;
  }
  Result<executorch::runtime::TensorInfo> in = meta.input_tensor_meta(0);
  if (!in.ok()) { *err = "model input 0 is not a tensor"; return false; }
  int in_chw[3];
  if (!TensorChw(in.get(), "input", 0, in_chw, err)) return false;
  if (in.get().sizes().size() != 4 || in_chw[0] != 3) {
    *err = "model input is not (1, 3, H, W)";
    return false;
  }
  const int h = in_chw[1], w = in_chw[2];
  const int last_stride = kFirstStride << (kLevels - 1);
  if (h < last_stride || w < last_stride || h > kMaxProcSide ||
      w > kMaxProcSide) {
    std::snprintf(msg, sizeof(msg),
                  "model input %dx%d is outside %dx%d .. %dx%d", w, h,
                  last_stride, last_stride, kMaxProcSide, kMaxProcSide);
    *err = msg;
    return false;
  }
  if (meta.num_outputs() != 2 * kLevels) {
    std::snprintf(msg, sizeof(msg), "model has %zu outputs, expected %d",
                  meta.num_outputs(), 2 * kLevels);
    *err = msg;
    return false;
  }
  for (int i = 0; i < 2 * kLevels; ++i) {
    Result<executorch::runtime::TensorInfo> o = meta.output_tensor_meta(i);
    if (!o.ok()) {
      std::snprintf(msg, sizeof(msg), "output %d is not a tensor", i);
      *err = msg;
      return false;
    }
    int chw[3];
    if (!TensorChw(o.get(), "output", static_cast<std::size_t>(i), chw,
                   err)) {
      return false;
    }
    const int l = i % kLevels;
    const int stride = kFirstStride << l;
    const int want_c = ExpectedChannels(i);
    const int want_h = (h + stride - 1) / stride;
    const int want_w = w / stride;
    if (chw[0] != want_c || chw[1] != want_h || chw[2] != want_w ||
        want_w * stride != w) {
      std::snprintf(msg, sizeof(msg),
                    "output %d has shape [%d,%d,%d], expected [%d,%d,%d] for "
                    "a %dx%d input at stride %d -- wrong model?",
                    i, chw[0], chw[1], chw[2], want_c, want_h, want_w, w, h,
                    stride);
      *err = msg;
      return false;
    }
    g_level_h[l] = chw[1];
    g_level_w[l] = chw[2];
  }
  *proc_w = w;
  *proc_h = h;
  return true;
}

// Send one protocol response header followed by its optional binary payload.
bool SendFrame(std::uint32_t status, const void* payload, std::uint32_t len) {
  std::uint32_t hdr[2] = {status, len};
  if (!WriteExact(STDOUT_FILENO, hdr, sizeof(hdr))) return false;
  if (len && !WriteExact(STDOUT_FILENO, payload, len)) return false;
  return true;
}

// Convenience wrapper for the JSON and diagnostic string responses.
bool SendStr(std::uint32_t status, const std::string& s) {
  return SendFrame(status, s.data(), static_cast<std::uint32_t>(s.size()));
}

// HWC uint8 -> CHW float32, values 0-255 and NOT normalised -- the
// normalisation lives inside the graph. Equivalent to
// np.asarray(im, dtype=np.float32).transpose(2,0,1); verified bit-identical.
void HwcU8ToChwF32(const std::uint8_t* src, float* dst, int h, int w) {
  const std::size_t plane = static_cast<std::size_t>(h) * w;
  for (int c = 0; c < 3; ++c) {
    float* out = dst + static_cast<std::size_t>(c) * plane;
    const std::uint8_t* in = src + c;
    for (std::size_t i = 0; i < plane; ++i) {
      out[i] = static_cast<float>(in[i * 3]);
    }
  }
}

// CPU pinning is Linux-only and lives in nozcam_affinity.cpp (parse,
// validate against the original allowed set, bind the calling thread).
// Darwin has no sched_setaffinity and no cpu_set_t at all, so there the
// read-back below is empty rather than an emulation that would report an
// affinity nothing enforces.
#if defined(__linux__)

// The affinity actually in force, in the same format the argument uses. INFO
// reports the value READ BACK from the kernel rather than the one we asked
// for: the client needs to see what took effect, not what we intended.
std::string CurrentCpuList() {
  cpu_set_t set;
  CPU_ZERO(&set);
  if (::sched_getaffinity(0, sizeof(set), &set) != 0) return "";
  std::string out;
  for (int c = 0; c < CPU_SETSIZE; ++c) {
    if (!CPU_ISSET(c, &set)) continue;
    if (!out.empty()) out += ',';
    char t[12];
    std::snprintf(t, sizeof(t), "%d", c);
    out += t;
  }
  return out;
}

#if defined(ET_USE_THREADPOOL)
// ExecuTorch sizes its shared thread pool from cpuinfo's processor count (or
// its performance-core subset), which ignores the affinity mask. Pinned to 3
// of 4 cores, or under taskset or a cgroup cpuset, the pool would still run
// one worker per online CPU and oversubscribe the CPUs we may use. Shrink it
// to the CPUs in the mask actually in force; never grow it, so an unpinned
// big.LITTLE board keeps ExecuTorch's performance-core choice.
//
// Must run before the program is loaded: the XNNPACK delegate captures the
// pthreadpool pointer when it creates its runtime during load_method, and a
// later reset would destroy the pool under it.
void FitThreadPoolToAffinity() {
  cpu_set_t set;
  CPU_ZERO(&set);
  if (::sched_getaffinity(0, sizeof(set), &set) != 0) return;
  const int cpus = CPU_COUNT(&set);
  auto* pool = executorch::extension::threadpool::get_threadpool();
  if (cpus <= 0 || pool == nullptr) return;
  const std::size_t before = pool->get_thread_count();
  if (static_cast<std::size_t>(cpus) < before) {
    pool->_unsafe_reset_threadpool(static_cast<std::uint32_t>(cpus));
  }
  std::fprintf(stderr,
               "threadpool: %zu threads (default %zu, %d CPUs in affinity)\n",
               pool->get_thread_count(), before, cpus);
}
#endif  // ET_USE_THREADPOOL

#else  // !__linux__

// Empty, matching what the Linux version returns when the kernel refuses:
// INFO reports what is actually in force, and here nothing is.
std::string CurrentCpuList() { return std::string(); }

#endif  // __linux__

// getpriority returning -1 is either a legitimate nice value or an error,
// and only errno distinguishes them. That is POSIX's interface design, not a
// mistake here.
int CurrentNice() {
  errno = 0;
  const int v = ::getpriority(PRIO_PROCESS, 0);
  return errno == 0 ? v : 0;
}

// printf into a std::string of whatever length it needs: INFO must never be
// truncated into a shorter "success".
std::string StrPrintf(const char* fmt, ...)
    __attribute__((format(printf, 1, 2)));
std::string StrPrintf(const char* fmt, ...) {
  va_list ap;
  va_start(ap, fmt);
  va_list again;
  va_copy(again, ap);
  const int n = std::vsnprintf(nullptr, 0, fmt, ap);
  va_end(ap);
  std::string out;
  if (n > 0) {
    out.resize(static_cast<std::size_t>(n) + 1);
    std::vsnprintf(&out[0], out.size(), fmt, again);
    out.resize(static_cast<std::size_t>(n));
  }
  va_end(again);
  return out;
}

// `s` as a JSON string body: every control character escaped, and a byte
// that is not UTF-8 (a model path in another encoding) replaced, because one
// invalid byte would make the host refuse the whole INFO.
std::string JsonEscape(const std::string& s) {
  return nozcam::wire::JsonText(s, std::string::npos);
}

// How the .pte is brought into memory, chosen by NOZCAM_MODEL_LOAD. Unset or
// empty -- what every existing plugin leaves it -- means "file", the loading
// this daemon has always done.
//
//   file           FileDataLoader: each segment is read into heap memory.
//   mmap           MmapDataLoader: segments are mapped read-only from the
//                  file and faulted in on first touch.
//   mmap-prefetch  mmap, after asking the kernel to read the whole file into
//                  the page cache in large sequential reads, so the load does
//                  not fault an SD card in a few pages at a time.
//
// Mapping trades anonymous memory for clean file-backed pages. It pays on
// boards with little RAM: the Winograd operator's int8 weights stay
// referenced for the daemon's lifetime but are read only while the first
// frame packs them, and once mapped the kernel can drop those pages under
// memory pressure instead of writing them to swap. XNNPACK's blobs are
// mapped only while it packs them. Elsewhere "file" stays the default.
enum class ModelLoad { kFile, kMmap, kMmapPrefetch };

const char* ModelLoadName(ModelLoad m) {
  switch (m) {
    case ModelLoad::kMmap: return "mmap";
    case ModelLoad::kMmapPrefetch: return "mmap-prefetch";
    case ModelLoad::kFile: break;
  }
  return "file";
}

// An unknown value warns and falls back to the default rather than refusing
// to start: the load mode changes memory use, never results.
ModelLoad ChooseModelLoad() {
  const char* v = std::getenv("NOZCAM_MODEL_LOAD");
  if (v == nullptr || v[0] == '\0' || std::strcmp(v, "file") == 0) {
    return ModelLoad::kFile;
  }
  if (std::strcmp(v, "mmap") == 0) return ModelLoad::kMmap;
  if (std::strcmp(v, "mmap-prefetch") == 0) return ModelLoad::kMmapPrefetch;
  std::fprintf(stderr,
               "WARNING: unknown NOZCAM_MODEL_LOAD '%s'; using 'file'\n", v);
  return ModelLoad::kFile;
}

// Only a hint: if it fails or the platform has no posix_fadvise, the load
// faults the pages in as plain mmap does.
void PrefetchFile(const char* path) {
#if defined(__linux__)
  const int fd = ::open(path, O_RDONLY | O_CLOEXEC);
  if (fd >= 0) {
    (void)::posix_fadvise(fd, 0, 0, POSIX_FADV_WILLNEED);
    ::close(fd);
  }
#else
  (void)path;
#endif
}

// Open the model with the chosen loader; nullptr if the file cannot be opened.
//
// The mapping uses NoMlock deliberately: the loader's default mlock()s every
// segment, which pins the pages in RAM and defeats the point. The mappings
// are PROT_READ; nothing writes to constant data (a write would fault, not
// corrupt). With a mapping, the model file must not be truncated or rewritten
// in place while the daemon runs (touching a truncated page raises SIGBUS);
// replacing it with a new file (unlink or rename, as pip does when it
// upgrades the runtime) is safe, because the mapping keeps the old inode.
std::unique_ptr<DataLoader> OpenModel(const char* path, ModelLoad mode) {
  if (mode == ModelLoad::kFile) {
    Result<FileDataLoader> r = FileDataLoader::from(path);
    if (!r.ok()) return nullptr;
    return std::make_unique<FileDataLoader>(std::move(r.get()));
  }
  if (mode == ModelLoad::kMmapPrefetch) PrefetchFile(path);
  Result<MmapDataLoader> r =
      MmapDataLoader::from(path, MmapDataLoader::MlockConfig::NoMlock);
  if (!r.ok()) return nullptr;
  return std::make_unique<MmapDataLoader>(std::move(r.get()));
}

// Runs an ExecuTorch call. The Vulkan delegate reports a failed driver call (no
// usable device, out of memory, a lost device) by throwing, straight through
// ExecuTorch, which only returns errors. Uncaught that ends the process, and
// the host sees a closed pipe instead of the reason. `*why` gets it on one
// line, since the host shows the last line of a daemon that did not start.
template <typename Call>
auto CatchDriverErrors(Call call, std::string* why) -> decltype(call()) {
  try {
    return call();
  } catch (const std::exception& e) {
    *why = std::string(": ") + e.what();
  } catch (...) {
    *why = ": unknown exception";
  }
  for (char& c : *why) {
    if (c == '\n' || c == '\r') c = ' ';
  }
  return Error::Internal;
}

}  // namespace

// Load the fixed-shape model once, then serve the binary pipe protocol until
// the parent closes stdin or sends SHUTDOWN.
int main(int argc, char** argv) {
  if (argc < 2) {
    std::fprintf(stderr,
                 "usage: %s <model.pte> [proc_w proc_h score_thr sens]"
                 " [cpus nice]\n"
                 "  proc_w proc_h  0 0 = take the canvas from the model;"
                 " otherwise must match it\n"
                 "  cpus  like \"0,1,2\"; empty = leave affinity alone\n"
                 "  nice  scheduling niceness; positive = yield to others\n"
                 "  binary protocol on stdin/stdout, described at the top of "
                 "the source\n", argv[0]);
    return 2;
  }

  // Apply scheduling constraints before the runtime creates worker threads.
  //
  // Failure warns and continues rather than exiting: affinity and niceness
  // are scheduling optimisations, not part of correctness. Without them
  // detection is slower or competes for CPU (issue #11) but is still right,
  // and refusing to start over that is the worse outcome -- a print monitor
  // that gave up is indistinguishable from one that saw nothing.
  //
  // The scheduler first captures the process's original allowed set, then
  // binds only this (the AI main) thread to argv[6], so every worker the
  // runtime creates inherits the AI set; a scoring thread binds itself to
  // PZ_SCORE_CPUS from its own entry (nozcam_affinity.h). A refused set
  // never widens anything.
  nozcam::affinity::Scheduler sched;
  {
    const char* ai_arg = argc >= 7 ? argv[6] : "";
    const nozcam::affinity::Status init =
        sched.Init(ai_arg, std::getenv("PZ_SCORE_CPUS"));
    if (!init.ok()) {
      std::fprintf(stderr, "WARNING: %s\n", init.message.c_str());
    }
    const nozcam::affinity::Status bound = sched.BindAiThread();
    if (!bound.ok() && bound.message != init.message) {
      std::fprintf(stderr, "WARNING: cannot pin to CPUs '%s': %s\n",
                   ai_arg, bound.message.c_str());
    }
    std::fprintf(stderr, "%s\n", sched.Describe().c_str());
  }
  if (argc >= 8 && argv[7][0] != '\0') {
    const int want = std::atoi(argv[7]);
    if (::setpriority(PRIO_PROCESS, 0, want) != 0) {
      std::fprintf(stderr, "WARNING: cannot set niceness to %d: %s\n",
                   want, std::strerror(errno));
    }
  }

  executorch::runtime::runtime_init();
#if defined(__linux__) && defined(ET_USE_THREADPOOL)
  FitThreadPoolToAffinity();   // after pinning, before Program::load
#endif

  // 4B request id + 4 x int32 content rectangle.
  static constexpr std::size_t kInferPrefix = 4 + 16;

  nozcam::Params pp;
  // The canvas the caller expects; 0 0 (or absent) means "whatever the model
  // takes". Older plugins always pass 640 384, which is checked against the
  // model below instead of being trusted.
  int want_w = 0, want_h = 0;
  if (argc >= 4) { want_w = std::atoi(argv[2]);
                   want_h = std::atoi(argv[3]); }
  if (argc >= 5) pp.scores_threshold = static_cast<float>(std::atof(argv[4]));
  if (argc >= 6) pp.img_sensitivity = std::atof(argv[5]);

  // ---- One-time load: about 996 ms on a CM4, paid once because we stay
  // resident ----
  const ModelLoad load_mode = ChooseModelLoad();
  std::fprintf(stderr, "model load: %s\n", ModelLoadName(load_mode));
  // Declared before the program, so it outlives the program and the method.
  const std::unique_ptr<DataLoader> loader = OpenModel(argv[1], load_mode);
  if (!loader) {
    std::fprintf(stderr, "cannot load %s\n", argv[1]);
    return 3;
  }
  Result<Program> prog_res = Program::load(loader.get());
  if (!prog_res.ok()) { std::fprintf(stderr, "bad program\n"); return 3; }
  Program program = std::move(prog_res.get());

  const char* method_name = nullptr;
  {
    Result<const char*> m = program.get_method_name(0);
    if (!m.ok()) { std::fprintf(stderr, "no method\n"); return 3; }
    method_name = *m;
  }
  Result<executorch::runtime::MethodMeta> meta_res =
      program.method_meta(method_name);
  if (!meta_res.ok()) { std::fprintf(stderr, "no method meta\n"); return 3; }
  auto meta = meta_res.get();

  // Canvas and head shapes come from the model. A model that does not fit
  // the postprocess, or a caller expecting another canvas, is refused here,
  // at startup, with the reason on stderr -- not frame by frame.
  {
    std::string shape_err;
    if (!ReadModelShapes(meta, &pp.proc_width, &pp.proc_height,
                         &shape_err)) {
      std::fprintf(stderr, "unsupported model %s: %s\n", argv[1],
                   shape_err.c_str());
      return 3;
    }
    if ((want_w != 0 || want_h != 0) &&
        (want_w != pp.proc_width || want_h != pp.proc_height)) {
      std::fprintf(stderr,
                   "model %s takes %dx%d, but the caller asked for %dx%d\n",
                   argv[1], pp.proc_width, pp.proc_height, want_w, want_h);
      return 3;
    }
    pp.content_width = pp.proc_width;
    pp.content_height = pp.proc_height;
    std::fprintf(stderr,
                 "model canvas %dx%d, heads %dx%d %dx%d %dx%d %dx%d %dx%d\n",
                 pp.proc_width, pp.proc_height, g_level_w[0], g_level_h[0],
                 g_level_w[1], g_level_h[1], g_level_w[2], g_level_h[2],
                 g_level_w[3], g_level_h[3], g_level_w[4], g_level_h[4]);
  }

  // Memory planning: the planned buffers' sizes come from the .pte. The input
  // shape is fixed per model, so one allocation here serves every frame --
  // which is the structural reason VmHWM stays flat.
  std::vector<std::vector<std::uint8_t>> planned;
  std::vector<Span<std::uint8_t>> planned_spans;
  const size_t n_planned = meta.num_memory_planned_buffers();
  planned.reserve(n_planned);
  planned_spans.reserve(n_planned);
  for (size_t i = 0; i < n_planned; ++i) {
    const size_t sz = static_cast<size_t>(
        meta.memory_planned_buffer_size(i).get());
    planned.emplace_back(sz);
    planned_spans.emplace_back(planned.back().data(), sz);
  }
  std::vector<std::uint8_t> method_arena(4u * 1024u * 1024u);
  MemoryAllocator method_alloc(
      static_cast<uint32_t>(method_arena.size()), method_arena.data());
  HierarchicalAllocator planned_alloc(
      Span<Span<std::uint8_t>>(planned_spans.data(), planned_spans.size()));
  MemoryManager mm(&method_alloc, &planned_alloc);

  std::string load_why;
  Result<Method> method_res = CatchDriverErrors(
      [&] { return program.load_method(method_name, &mm); }, &load_why);
  if (!method_res.ok()) {
    std::fprintf(stderr, "load_method failed%s\n", load_why.c_str());
    return 3;
  }
  Method method = std::move(method_res.get());

  const std::size_t in_elems =
      static_cast<std::size_t>(pp.proc_width) * pp.proc_height * 3;
  std::vector<float> in_f32(in_elems);
  std::vector<std::uint8_t> in_u8(in_elems);

  std::int32_t sizes[4] = {1, 3, pp.proc_height, pp.proc_width};
  TensorImpl impl(executorch::aten::ScalarType::Float, 4, sizes,
                  in_f32.data());
  executorch::aten::Tensor in_tensor(&impl);
  // ExecuTorch's static memory planning COPIES the data into a planned buffer
  // at set_input time, so overwriting in_f32 in place afterwards is invisible
  // to it -- the model keeps evaluating the initial all-zero input. Inference
  // returns normally and takes its usual time, but produces ZERO detections
  // forever, because every score falls below the threshold. A silent failure:
  // no error, no crash, only wrong results.
  if (method.set_input(EValue(in_tensor), 0) != Error::Ok) {
    std::fprintf(stderr, "set_input failed\n");
    return 3;
  }

  ET_LOG(Info, "daemon ready: model=%s method=%s inputs=%zu outputs=%zu "
               "in_bytes(HWC u8)=%zu",
         argv[1], method_name, method.inputs_size(), method.outputs_size(),
         in_elems);

  // The one model run, behind commands 2 and 5: a proc_w x proc_h RGB8 canvas
  // and its content rectangle (already checked) in, the postprocess result
  // out. False with a short reason when the backend cannot answer (status 3).
  const auto run_canvas = [&](const std::uint8_t* canvas, const int rect[4],
                              nozcam::Result* result,
                              std::string* error) -> bool {
    // The letterboxed content rectangle for THIS frame. Per frame rather
    // than per process because the camera can change without a restart, and
    // a stale rectangle would silently mis-scale every severity.
    pp.content_x = rect[0];
    pp.content_y = rect[1];
    pp.content_width = rect[2];
    pp.content_height = rect[3];
    HwcU8ToChwF32(canvas, in_f32.data(), pp.proc_height, pp.proc_width);

    // set_input again for this frame -- see the comment above; skipping it
    // silently returns zero boxes
    if (method.set_input(EValue(in_tensor), 0) != Error::Ok) {
      *error = "set_input failed";
      return false;
    }
    std::string why;
    if (CatchDriverErrors([&] { return method.execute(); }, &why) !=
        Error::Ok) {
      *error = "execute failed" + why;
      return false;
    }

    // Ten outputs: the first five are score heads, the last five box heads,
    // matching the ONNX output order.
    //
    // Their count and dimensions have to be checked: the postprocess computes
    // indices from the level shapes and kAnchors into a raw float*, so one
    // output smaller than expected is an OUT-OF-BOUNDS READ. It raises
    // nothing; it reads another tensor or unrelated heap and emits that as
    // scores and boxes. All it takes is a user swapping in a different .pte
    // that also has ten outputs -- and "let me try another model" is a thing
    // people do.
    if (method.outputs_size() != 10) {
      *error = StrPrintf("model has %zu outputs, expected 10",
                         static_cast<std::size_t>(method.outputs_size()));
      return false;
    }
    std::vector<const float*> outs(10, nullptr);
    for (size_t i = 0; i < 10; ++i) {
      const EValue& v = method.get_output(i);
      if (v.tag != Tag::Tensor) {
        *error = StrPrintf("output %zu is not a tensor", i);
        return false;
      }
      const auto t = v.toTensor();
      if (t.scalar_type() != executorch::aten::ScalarType::Float) {
        *error = StrPrintf("output %zu is dtype %d, expected float32", i,
                           static_cast<int>(t.scalar_type()));
        return false;
      }
      // Per-dimension, not just the element total. Both (C,H,W) and
      // (1,C,H,W) are accepted: exporters have been seen to add the batch
      // dimension or not, and the memory layout is identical either way.
      const int l = static_cast<int>(i) % kLevels;
      const int want_c = ExpectedChannels(static_cast<int>(i));
      const auto rank = t.dim();
      const bool rank_ok = (rank == 3 || rank == 4);
      int got_c = -1, got_h = -1, got_w = -1;
      if (rank_ok) {
        const int off = (rank == 4) ? 1 : 0;
        if (rank == 4 && t.size(0) != 1) {
          *error = StrPrintf("output %zu has batch %d, expected 1", i,
                             static_cast<int>(t.size(0)));
          return false;
        }
        got_c = static_cast<int>(t.size(off));
        got_h = static_cast<int>(t.size(off + 1));
        got_w = static_cast<int>(t.size(off + 2));
      }
      if (!rank_ok || got_c != want_c || got_h != g_level_h[l] ||
          got_w != g_level_w[l]) {
        *error = StrPrintf(
            "output %zu is rank %d shape [%d,%d,%d], expected [%d,%d,%d] "
            "-- wrong model?",
            i, static_cast<int>(rank), got_c, got_h, got_w, want_c,
            g_level_h[l], g_level_w[l]);
        return false;
      }
      // numel cross-checks the dimensions above -- they must multiply out
      // to the same count. It cannot see a stride: numel() is just the
      // product of the sizes, so a strided or permuted tensor reports
      // exactly the same number. The postprocess indexes this buffer as
      // contiguous row-major; ReadModelShapes refuses, at startup, a model
      // whose outputs are not in the contiguous dim order.
      const std::size_t want = ExpectedElems(static_cast<int>(i));
      if (static_cast<std::size_t>(t.numel()) != want) {
        *error = StrPrintf(
            "output %zu shape says %zu elements but numel is %zu "
            "-- not contiguous?",
            i, want, static_cast<std::size_t>(t.numel()));
        return false;
      }
      outs[i] = t.const_data_ptr<float>();
      if (outs[i] == nullptr) {
        *error = StrPrintf("output %zu has no data", i);
        return false;
      }
    }

    std::vector<nozcam::HeadLevel> levels(kLevels);
    for (int l = 0; l < kLevels; ++l) {
      levels[l].cls = outs[l];
      levels[l].box = outs[kLevels + l];
      levels[l].height = g_level_h[l];
      levels[l].width = g_level_w[l];
    }
    *result = nozcam::Postprocess(levels, pp);
    return true;
  };

  nozcam::vision::ContextGate contexts;
  nozcam::vision::JpegInferOptions jpeg_options =
      nozcam::vision::OptionsForMemory(nozcam::vision::PhysicalMemoryBytes());
  jpeg_options.canvas_w = pp.proc_width;
  jpeg_options.canvas_h = pp.proc_height;
  nozcam::vision::JpegInfer jpeg_infer(jpeg_options, &contexts, run_canvas);
  std::fprintf(stderr, "jpeg input: libjpeg-turbo %s, %zu MiB per frame%s\n",
               nozcam::vision::LibjpegVersion(),
               jpeg_options.limits.max_work_bytes >> 20,
               jpeg_options.trim ? ", freed before inference" : "");

  // The sampling channel, when the host offers one: frames are scored and
  // chosen on the scoring CPUs while this thread runs the model. Started
  // here, after the model's thread pool exists and with this thread's
  // niceness; it binds itself.
  nozcam::sampling::Server sampler;
  {
    nozcam::sampling::ServerOptions options;
    options.scheduler = &sched;
    options.newest_context = [&contexts] { return contexts.newest(); };
    options.raise_newest = [&contexts](std::uint64_t id) {
      contexts.Accept(id);
    };
    std::string why = nozcam::sampling::AdoptChannelFd(
                          std::getenv("PZ_SCORE_FD"), &options.fd)
                          .message;
    if (options.fd >= 0) sampler.Start(options, &why);
    if (!why.empty()) {
      std::fprintf(stderr, "no sampling channel: %s\n", why.c_str());
    }
  }

  // ---- The resident loop ----
  for (;;) {
    std::uint32_t hdr[2];
    if (!ReadExact(STDIN_FILENO, hdr, sizeof(hdr))) break;   // peer closed
    const std::uint32_t cmd = hdr[0], len = hdr[1];

    if (cmd == kCmdPing) {
      if (len && !DrainBounded(STDIN_FILENO, len)) break;
      if (!SendStr(0, "pong")) break;
      continue;
    }
    if (cmd == kCmdShutdown) { SendStr(0, "bye"); break; }
    if (cmd == kCmdInfo) {
      if (len && !DrainBounded(STDIN_FILENO, len)) break;
      std::string info = StrPrintf(
          "{\"model\":\"%s\",\"proc_w\":%d,\"proc_h\":%d,"
          "\"in_bytes\":%zu,\"n_outputs\":%zu,"
          "\"score_thr\":%.6g,\"sensitivity\":%.6g,"
          "\"cpus\":\"%s\",\"nice\":%d,\"model_load\":\"%s\","
          "\"levels\":[[%d,%d],[%d,%d],[%d,%d],[%d,%d],[%d,%d]]",
          JsonEscape(argv[1]).c_str(), pp.proc_width, pp.proc_height,
          in_elems, method.outputs_size(),
          static_cast<double>(pp.scores_threshold), pp.img_sensitivity,
          CurrentCpuList().c_str(), CurrentNice(), ModelLoadName(load_mode),
          g_level_h[0], g_level_w[0], g_level_h[1], g_level_w[1],
          g_level_h[2], g_level_w[2], g_level_h[3], g_level_w[3],
          g_level_h[4], g_level_w[4]);
      // Native vision v1 scheduling fields, read back now (src/PROTOCOL.md).
      nozcam::wire::InfoFields fields;
      sched.FillInfo(&fields);
      fields.jpeg_infer = true;
      fields.source_boxes = true;
      fields.max_jpeg_bytes = jpeg_options.max_jpeg_bytes;
      fields.selection_channel = sampler.serving();
      info += "," + nozcam::wire::FormatInfoFields(fields) + "}";
      if (!SendStr(0, info)) break;
      continue;
    }
    if (cmd == nozcam::wire::kCmdInferJpeg) {
      std::uint32_t status = 0;
      std::string reply;
      if (!jpeg_infer.Serve(STDIN_FILENO, len, &status, &reply)) break;
      if (!SendStr(status, reply)) break;
      continue;
    }
    if (cmd != kCmdInfer) {
      // Its payload, if any, must not be read as the next header.
      if (len && !DrainBounded(STDIN_FILENO, len)) break;
      if (!SendStr(1, "unknown command")) break;
      continue;
    }

    // INFER: the payload must be exactly [4B req_id][16B content rect]
    // plus one HWC uint8 frame. A wrong length is reported, never guessed
    // at.
    //
    // The length is also the protocol version gate: a client of this version
    // sends 20 extra bytes, so an older daemon stops here with status
    // 2 instead of treating the prefix as pixels; and an older client
    // sending 737,280 or 737,284 to this daemon stops here too. Both
    // directions fail loudly rather than quietly returning wrong
    // detections.
    if (len != kInferPrefix + in_elems) {
      if (!SendStr(2, StrPrintf(
              "payload %u bytes, expected %zu "
              "(4B request_id + 16B content rect + HWC uint8 %dx%dx3)",
              len, kInferPrefix + in_elems, pp.proc_height,
              pp.proc_width))) {
        break;
      }
      // The payload is still in the pipe and must be consumed or every
      // later frame is misaligned. Fixed buffer, read in chunks: len is
      // whatever the peer claimed and must not be used as an allocation
      // size (see DrainBounded).
      if (!DrainBounded(STDIN_FILENO, len)) break;
      continue;
    }
    std::uint32_t req_id = 0;
    if (!ReadExact(STDIN_FILENO, &req_id, sizeof(req_id))) break;
    std::int32_t rect[4] = {0, 0, pp.proc_width, pp.proc_height};
    if (!ReadExact(STDIN_FILENO, rect, sizeof(rect))) break;
    if (!ReadExact(STDIN_FILENO, in_u8.data(), in_elems)) break;
    // A rectangle that is not inside the canvas is refused. One beyond it
    // would index the bitmap out of bounds and one of zero area would
    // divide by zero, so it cannot simply be used -- but falling back to
    // the whole canvas is worse than an error: severity is an area
    // FRACTION, so the wrong denominator makes every alarm on that frame
    // quietly wrong while the reply still looks like a result. The client
    // computes this rectangle from a resize it just did; getting it wrong
    // is a bug in the pair, and the pair should hear about it.
    //
    // 64-bit sums: rect comes off the wire, and int32 x + width overflows
    // into undefined behaviour on a corrupt or hostile frame.
    const std::int64_t rx = rect[0], ry = rect[1];
    const std::int64_t rw = rect[2], rh = rect[3];
    if (!nozcam::ValidContentRect(rx, ry, rw, rh,
                                  pp.proc_width, pp.proc_height)) {
      if (!SendStr(2, StrPrintf(
              "content rect (%lld,%lld,%lld,%lld) is not inside the %dx%d "
              "canvas",
              static_cast<long long>(rx), static_cast<long long>(ry),
              static_cast<long long>(rw), static_cast<long long>(rh),
              pp.proc_width, pp.proc_height))) {
        break;
      }
      continue;
    }
    const int content[4] = {static_cast<int>(rx), static_cast<int>(ry),
                            static_cast<int>(rw), static_cast<int>(rh)};
    nozcam::Result r;
    std::string error;
    if (!run_canvas(in_u8.data(), content, &r, &error)) {
      if (!SendStr(3, error)) break;
      continue;
    }
    if (!SendStr(0, nozcam::FormatInferResult(r, req_id))) break;
  }
  return 0;
}
