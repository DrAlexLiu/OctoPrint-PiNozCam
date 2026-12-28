// See nozcam_vendor_daemon.h.

#include "nozcam_vendor_daemon.h"

#include <cerrno>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include <sys/resource.h>
#include <unistd.h>

#include "nozcam_native_wire.h"
#include "nozcam_protocol_io.h"
#include "nozcam_result_json.h"
#include "nozcam_sampler.h"
#include "nozcam_vision_protocol.h"

namespace nozcam {
namespace vendor {

namespace {

constexpr std::uint32_t kCmdPing = 1;
constexpr std::uint32_t kCmdInfer = 2;
constexpr std::uint32_t kCmdInfo = 3;
constexpr std::uint32_t kCmdShutdown = 4;

// INFER: u32 request id and 4 x int32 content rectangle before the image.
constexpr std::size_t kInferPrefix = 4 + 16;

// printf into a std::string of whatever length it needs: a reply must never
// be truncated into a shorter "success".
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

// getpriority returning -1 is either a niceness or an error; errno tells.
int CurrentNice() {
  errno = 0;
  const int v = ::getpriority(PRIO_PROCESS, 0);
  return errno == 0 ? v : 0;
}

}  // namespace

struct Daemon::Native {
  vision::ContextGate contexts;
  vision::JpegInferOptions options;
  sampling::Server sampler;  // last: its thread uses `contexts`
};

Daemon::Daemon() : native_(std::make_unique<Native>()) {}

Daemon::~Daemon() {
  native_.reset();  // joins the scoring thread before the scheduler goes
  if (protocol_fd_ >= 0) ::close(protocol_fd_);
}

bool Daemon::Start(int argc, char** argv) {
  if (!io::PrepareProtocolOutput(&protocol_fd_)) {
    std::fprintf(stderr, "cannot prepare protocol output fd: %s\n",
                 std::strerror(errno));
    return false;
  }

  const char* ai_arg = argc >= 7 ? argv[6] : "";
  const affinity::Status init =
      scheduler_.Init(ai_arg, std::getenv("PZ_SCORE_CPUS"));
  if (!init.ok()) {
    std::fprintf(stderr, "WARNING: %s\n", init.message.c_str());
  }
  const affinity::Status bound = scheduler_.BindAiThread();
  if (!bound.ok() && bound.message != init.message) {
    std::fprintf(stderr, "WARNING: cannot pin to CPUs '%s': %s\n", ai_arg,
                 bound.message.c_str());
  }
  std::fprintf(stderr, "%s\n", scheduler_.Describe().c_str());
  if (argc >= 8 && argv[7][0] != '\0') {
    const int want = std::atoi(argv[7]);
    if (::setpriority(PRIO_PROCESS, 0, want) != 0) {
      std::fprintf(stderr, "WARNING: cannot set niceness to %d: %s\n", want,
                   std::strerror(errno));
    }
  }

  if (argc >= 4) {
    want_w_ = std::atoi(argv[2]);
    want_h_ = std::atoi(argv[3]);
  }
  if (argc >= 5) {
    params_.scores_threshold = static_cast<float>(std::atof(argv[4]));
  }
  if (argc >= 6) params_.img_sensitivity = std::atof(argv[5]);
  return true;
}

void Daemon::StartScoring() {
  // Frames are scored on the scoring CPUs while this thread runs the model.
  // The host uses the channel only after INFO said that it is served; one
  // from before it offers none.
  Native* native = native_.get();
  sampling::ServerOptions options;
  options.scheduler = &scheduler_;
  options.newest_context = [native] { return native->contexts.newest(); };
  options.raise_newest = [native](std::uint64_t id) {
    native->contexts.Accept(id);
  };
  std::string why = sampling::AdoptChannelFd(std::getenv("PZ_SCORE_FD"),
                                             &options.fd)
                        .message;
  if (options.fd >= 0) native->sampler.Start(options, &why);
  if (!why.empty()) {
    std::fprintf(stderr, "no sampling channel: %s\n", why.c_str());
  }
}

bool Daemon::SetCanvas(const std::string& model, int width, int height,
                       const int level_h[kLevels],
                       const int level_w[kLevels]) {
  if ((want_w_ != 0 || want_h_ != 0) &&
      (want_w_ != width || want_h_ != height)) {
    std::fprintf(stderr,
                 "model %s takes %dx%d, but the caller asked for %dx%d\n",
                 model.c_str(), width, height, want_w_, want_h_);
    return false;
  }
  model_ = model;
  params_.proc_width = width;
  params_.proc_height = height;
  params_.content_x = params_.content_y = 0;
  params_.content_width = width;
  params_.content_height = height;
  for (int l = 0; l < kLevels; ++l) {
    level_h_[l] = level_h[l];
    level_w_[l] = level_w[l];
  }
  image_bytes_ = static_cast<std::size_t>(width) * height * 3;
  std::fprintf(stderr,
               "model canvas %dx%d, heads %dx%d %dx%d %dx%d %dx%d %dx%d\n",
               width, height, level_w[0], level_h[0], level_w[1], level_h[1],
               level_w[2], level_h[2], level_w[3], level_h[3], level_w[4],
               level_h[4]);
  vision::JpegInferOptions& options = native_->options;
  options = vision::OptionsForMemory(vision::PhysicalMemoryBytes());
  options.canvas_w = width;
  options.canvas_h = height;
  std::fprintf(stderr, "jpeg input: libjpeg-turbo %s, %zu MiB per frame%s\n",
               vision::LibjpegVersion(), options.limits.max_work_bytes >> 20,
               options.trim ? ", freed before inference" : "");
  return true;
}

bool Daemon::Send(std::uint32_t status, const std::string& body) {
  const std::uint32_t head[2] = {status,
                                 static_cast<std::uint32_t>(body.size())};
  if (!io::WriteExact(protocol_fd_, head, sizeof(head))) return false;
  return body.empty() ||
         io::WriteExact(protocol_fd_, body.data(), body.size());
}

std::string Daemon::Info() const {
  // The masks are read back from the kernel now: the host has to see what is
  // in force, not what was asked for.
  wire::InfoFields fields;
  scheduler_.FillInfo(&fields);
  fields.jpeg_infer = true;
  fields.source_boxes = true;
  fields.max_jpeg_bytes = native_->options.max_jpeg_bytes;
  fields.selection_channel = native_->sampler.serving();
  std::string info = StrPrintf(
      "{\"model\":\"%s\",\"proc_w\":%d,\"proc_h\":%d,"
      "\"in_bytes\":%zu,\"n_outputs\":%d,"
      "\"score_thr\":%.6g,\"sensitivity\":%.6g,"
      "\"cpus\":\"%s\",\"nice\":%d,\"levels\":[",
      wire::JsonText(model_, std::string::npos).c_str(), params_.proc_width,
      params_.proc_height, image_bytes_, kNumOutputs,
      static_cast<double>(params_.scores_threshold), params_.img_sensitivity,
      wire::FormatCpuList(fields.ai_cpus).c_str(), CurrentNice());
  for (int l = 0; l < kLevels; ++l) {
    info += StrPrintf("%s[%d,%d]", l ? "," : "", level_h_[l], level_w_[l]);
  }
  return info + "]," + wire::FormatInfoFields(fields) + "}";
}

// False when the stream ended or broke.
bool Daemon::ServeInfer(std::uint32_t length, const RunCanvas& run) {
  // The length is also the version gate: another client's payload is refused
  // with the size this one takes, never guessed at. It is drained in chunks,
  // because the peer's number must not size an allocation.
  if (length != kInferPrefix + image_bytes_) {
    return Send(2, StrPrintf(
                       "payload %u bytes, expected %zu (4B request_id + 16B "
                       "content rect + HWC uint8 %dx%dx3)",
                       length, kInferPrefix + image_bytes_,
                       params_.proc_height, params_.proc_width)) &&
           io::DrainBounded(STDIN_FILENO, length);
  }
  std::uint32_t req_id = 0;
  std::int32_t rect[4] = {0, 0, 0, 0};
  image_.resize(image_bytes_);
  if (!io::ReadExact(STDIN_FILENO, &req_id, sizeof(req_id)) ||
      !io::ReadExact(STDIN_FILENO, rect, sizeof(rect)) ||
      !io::ReadExact(STDIN_FILENO, image_.data(), image_bytes_)) {
    return false;
  }
  // Severity is a fraction of this rectangle, so a wrong one is refused, not
  // replaced by the whole canvas.
  if (!ValidContentRect(rect[0], rect[1], rect[2], rect[3],
                        params_.proc_width, params_.proc_height)) {
    return Send(2, StrPrintf("content rect (%d,%d,%d,%d) is not inside the "
                             "%dx%d canvas",
                             rect[0], rect[1], rect[2], rect[3],
                             params_.proc_width, params_.proc_height));
  }
  Params params = params_;
  params.content_x = rect[0];
  params.content_y = rect[1];
  params.content_width = rect[2];
  params.content_height = rect[3];
  Result result;
  std::string error;
  if (!run(image_.data(), params, &result, &error)) return Send(3, error);
  return Send(0, FormatInferResult(result, req_id));
}

void Daemon::Serve(const RunCanvas& run) {
  vision::JpegInfer jpeg(
      native_->options, &native_->contexts,
      [this, &run](const std::uint8_t* canvas, const int rect[4],
                   Result* result, std::string* error) {
        Params params = params_;
        params.content_x = rect[0];
        params.content_y = rect[1];
        params.content_width = rect[2];
        params.content_height = rect[3];
        return run(canvas, params, result, error);
      });
  for (;;) {
    std::uint32_t head[2];
    if (!io::ReadExact(STDIN_FILENO, head, sizeof(head))) break;
    const std::uint32_t cmd = head[0], length = head[1];
    if (cmd == kCmdInfer) {
      if (!ServeInfer(length, run)) break;
      continue;
    }
    if (cmd == wire::kCmdInferJpeg) {
      std::uint32_t status = 0;
      std::string reply;
      if (!jpeg.Serve(STDIN_FILENO, length, &status, &reply)) break;
      if (!Send(status, reply)) break;
      continue;
    }
    // The others take no payload; one that is there must not be read as the
    // next header.
    if (length && !io::DrainBounded(STDIN_FILENO, length)) break;
    if (cmd == kCmdShutdown) {
      Send(0, "bye");
      break;
    }
    if (!(cmd == kCmdPing   ? Send(0, "pong")
          : cmd == kCmdInfo ? Send(0, Info())
                            : Send(1, "unknown command"))) {
      break;
    }
  }
  native_->sampler.Stop();
}

}  // namespace vendor
}  // namespace nozcam
