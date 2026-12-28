// See nozcam_vision_protocol.h.

#include "nozcam_vision_protocol.h"

#include <unistd.h>

#include <algorithm>
#include <cstdlib>
#include <new>
#include <utility>

#include "nozcam_protocol_io.h"
#include "nozcam_result_json.h"

#if defined(__GLIBC__)
#include <malloc.h>
#endif

namespace nozcam {
namespace vision {

namespace {

constexpr std::uint64_t kMiB = 1ull << 20;
// Room for a 3840x2160 frame turned by 90 degrees on any canvas in use.
constexpr std::uint64_t kMinWorkBytes = 96 * kMiB;
// Room for the largest frame command 5 carries, 8192 x 8192, likewise.
constexpr std::uint64_t kMaxWorkBytes = 544 * kMiB;
// Buffers over this size are not kept from one frame to the next.
constexpr std::size_t kKeepWorkBytes = 96 * kMiB;
// Below this much RAM the board runs the low-memory model
// (pinozcam/cpu_class.py LOWMEM_THRESHOLD_MIB).
constexpr std::uint64_t kSmallRamBytes = 768 * kMiB;

// Hands freed memory back to the system. glibc keeps blocks of a size it has
// seen freed once in its heap, so from the second frame on a freed frame
// buffer stayed resident.
void ReturnFreedMemory() {
#if defined(__GLIBC__)
  ::malloc_trim(0);
#endif
}

// The success body: the result every INFER reply carries, then command 5's
// own fields.
std::string FormatReply(const Result& r, const wire::InferJpegRequest& req,
                        const PrepareResult& prep) {
  std::string js = "{" + FormatResultFields(r, req.req_id);
  js += ",\"context_id\":" + std::to_string(req.context_id);
  js += ",\"frame_id\":" + std::to_string(req.frame_id);
  js += ",\"rect\":[";
  for (int i = 0; i < 4; ++i) {
    if (i) js += ',';
    js += std::to_string(prep.rect[i]);
  }
  js += prep.turned ? "],\"turned\":true" : "],\"turned\":false";
  js += ",\"display_w\":" + std::to_string(prep.display_w);
  js += ",\"display_h\":" + std::to_string(prep.display_h);
  js += ",\"source_boxes\":[";
  for (std::size_t i = 0; i < r.detections.size(); ++i) {
    const Detection& d = r.detections[i];
    const double box[4] = {d.x1, d.y1, d.x2, d.y2};
    double source[4];
    Unfit(box, prep.rect, prep.turned, prep.display_w, prep.display_h, source);
    if (i) js += ',';
    AppendBox(&js, source);
  }
  js += "]}";
  return js;
}

}  // namespace

bool ContextGate::Accept(std::uint64_t context_id) {
  const std::lock_guard<std::mutex> lock(mu_);
  if (context_id < newest_) return false;
  newest_ = context_id;
  return true;
}

std::uint64_t ContextGate::newest() const {
  const std::lock_guard<std::mutex> lock(mu_);
  return newest_;
}

JpegInferOptions OptionsForMemory(std::uint64_t ram_bytes) {
  JpegInferOptions o;
  if (ram_bytes == 0) return o;
  o.limits.max_work_bytes = static_cast<std::size_t>(
      std::min(kMaxWorkBytes, std::max(kMinWorkBytes, ram_bytes / 4)));
  o.trim = ram_bytes < kSmallRamBytes;
  return o;
}

std::uint64_t PhysicalMemoryBytes() {
#if defined(_SC_PHYS_PAGES) && defined(_SC_PAGESIZE)
  const long pages = ::sysconf(_SC_PHYS_PAGES);
  const long size = ::sysconf(_SC_PAGESIZE);
  if (pages <= 0 || size <= 0) return 0;
  return static_cast<std::uint64_t>(pages) * static_cast<std::uint64_t>(size);
#else
  return 0;
#endif
}

JpegInfer::JpegInfer(const JpegInferOptions& options, ContextGate* gate,
                     InferFn infer)
    : options_(options),
      gate_(gate),
      infer_(std::move(infer)),
      pre_(options.limits) {}

bool JpegInfer::Serve(int fd, std::uint32_t length, std::uint32_t* status,
                      std::string* body) {
  wire::InferJpegRequest req;
  auto refuse = [&](wire::ErrorClass cls, const std::string& detail) {
    *status = wire::StatusOfClass(cls);
    *body = wire::FormatInferError(cls, detail, req.req_id, req.context_id,
                                   req.frame_id);
    return true;
  };

  std::uint8_t header[wire::kInferJpegHeader] = {0};
  const std::uint32_t head =
      std::min<std::uint32_t>(length, static_cast<std::uint32_t>(sizeof(header)));
  if (head && !io::ReadExact(fd, header, head)) return false;
  const std::uint32_t rest = length - head;
  const wire::Error bad =
      wire::ParseInferJpegHeader(header, length, options_.max_jpeg_bytes, &req);
  if (!bad.ok()) {
    if (!io::DrainBounded(fd, rest)) return false;
    return refuse(bad.cls, bad.detail);
  }
  if (!gate_->Accept(req.context_id)) {
    if (!io::DrainBounded(fd, rest)) return false;
    return refuse(wire::ErrorClass::kStaleContext,
                  "context " + std::to_string(req.context_id) +
                      " is older than " + std::to_string(gate_->newest()));
  }

  // The header bounds `rest` to the mask and max_jpeg_bytes.
  bool room = true;
  try {
    payload_.resize(rest);
  } catch (const std::bad_alloc&) {
    room = false;
  }
  if (!room) {
    if (!io::DrainBounded(fd, rest)) return false;
    return refuse(wire::ErrorClass::kMemory, "no memory for the JPEG");
  }
  if (!io::ReadExact(fd, payload_.data(), rest)) return false;

  try {
    const std::size_t mask_bytes = wire::InferMaskBytes(req);
    PrepareRequest prepare;
    prepare.jpeg = payload_.data() + mask_bytes;
    prepare.jpeg_bytes = req.jpeg_bytes;
    prepare.source_w = static_cast<int>(req.width);
    prepare.source_h = static_cast<int>(req.height);
    prepare.flags = req.flags;
    prepare.mask = mask_bytes ? payload_.data() : nullptr;
    prepare.canvas_w = options_.canvas_w;
    prepare.canvas_h = options_.canvas_h;
    PrepareResult prep;
    std::string detail;
    const Status prepared = pre_.PrepareJpeg(prepare, &canvas_, &prep, &detail);
    if (options_.trim || prep.work_bytes > kKeepWorkBytes) {
      pre_.Trim();
      std::vector<std::uint8_t>().swap(payload_);
      ReturnFreedMemory();
    }
    if (prepared != Status::kOk) return refuse(ErrorClassOf(prepared), detail);

    Result result;
    std::string error;
    if (!infer_(canvas_.data(), prep.rect, &result, &error)) {
      return refuse(wire::ErrorClass::kBackend, error);
    }
    *body = FormatReply(result, req, prep);
    *status = wire::kStatusOk;
    return true;
  } catch (const std::bad_alloc&) {
    pre_.Trim();
    std::vector<std::uint8_t>().swap(payload_);
    return refuse(wire::ErrorClass::kMemory, "allocation failed");
  }
}

}  // namespace vision
}  // namespace nozcam
