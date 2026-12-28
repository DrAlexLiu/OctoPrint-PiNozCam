// Command 5, INFER_JPEG, for any native daemon (src/PROTOCOL.md, "Native
// vision").
//
// JpegInfer::Serve reads one command 5 payload from the main channel, checks
// it, prepares the model canvas from the camera's JPEG (nozcam_vision.h),
// runs the backend through the caller's InferFn -- the same function that
// serves command 2, so both commands share one model run, one postprocess
// and one set of thresholds -- and writes the reply body. The daemon frames
// and sends it.
//
//   nozcam::vision::ContextGate gate;            // one per process
//   nozcam::vision::JpegInfer jpeg(options, &gate, run_canvas);
//   ...
//   if (cmd == nozcam::wire::kCmdInferJpeg) {
//     std::uint32_t status; std::string body;
//     if (!jpeg.Serve(STDIN_FILENO, len, &status, &body)) break;  // EOF
//     if (!SendStr(status, body)) break;
//   }
//
// Nothing is allocated from a length the peer merely claimed: the 36-byte
// header is read and checked first, and a refused payload is drained in
// fixed-size chunks, so the next frame header is read where it starts.
//
// Threading: a JpegInfer belongs to the thread that serves the main channel
// (the AI main thread, bound to its CPU set before the runtime started). A
// ContextGate may be shared with the sampling thread.

#ifndef PINOZCAM_NOZCAM_VISION_PROTOCOL_H_
#define PINOZCAM_NOZCAM_VISION_PROTOCOL_H_

#include <cstddef>
#include <cstdint>
#include <functional>
#include <mutex>
#include <string>
#include <vector>

#include "nozcam_native_wire.h"
#include "nozcam_postprocess.h"
#include "nozcam_vision.h"

namespace nozcam {
namespace vision {

// The process-wide newest_context of the protocol: 0 at start, raised by
// every accepted command 5 and by every accepted sampling CONFIG or RESET.
class ContextGate {
 public:
  // False when `context_id` is below the newest one (nothing changes: the
  // request is stale); otherwise it becomes the newest and true.
  bool Accept(std::uint64_t context_id);
  std::uint64_t newest() const;

 private:
  // A mutex, not std::atomic<uint64_t>: no libatomic on 32-bit targets.
  mutable std::mutex mu_;
  std::uint64_t newest_ = 0;
};

// Runs the model on one canvas (canvas_w x canvas_h RGB8, row-major) whose
// picture is `rect` (x, y, w, h), and postprocesses it. On failure it
// returns false with a short reason; the reply is then status 3.
using InferFn = std::function<bool(const std::uint8_t* canvas, const int rect[4],
                                   Result* result, std::string* error)>;

struct JpegInferOptions {
  int canvas_w = 0;  // the model canvas, INFO proc_w x proc_h
  int canvas_h = 0;
  std::uint32_t max_jpeg_bytes = wire::kMaxJpegBytes;  // as announced in INFO
  Limits limits;
  // Give the decode buffers back to the system before the model runs, for a
  // board where every resident megabyte counts; it costs a few milliseconds
  // of page faults a frame. The daemon's peak is not lower for it: the
  // model's memory stays while the next frame is decoded.
  bool trim = false;
};

// Preprocessing limits for a machine with this much RAM (0 = unknown, the
// defaults). The budget is a quarter of the RAM: at most what the largest
// frame of the protocol needs, which 2.2 GB of RAM allow, and never so little
// that a 4K frame turned by 90 degrees (71 MB with a 640x384 canvas) is
// refused. The Pillow path, which needs more, takes all of these frames.
JpegInferOptions OptionsForMemory(std::uint64_t ram_bytes);
// Installed RAM in bytes, 0 when the system does not say.
std::uint64_t PhysicalMemoryBytes();

class JpegInfer {
 public:
  JpegInfer(const JpegInferOptions& options, ContextGate* gate, InferFn infer);
  JpegInfer(const JpegInfer&) = delete;
  JpegInfer& operator=(const JpegInfer&) = delete;

  // Serves one request: the frame header said command 5 and `length` payload
  // bytes, which are always consumed. Sets the reply's status and body.
  // Returns false only when the stream ended or broke inside the payload:
  // there is nobody left to answer.
  bool Serve(int fd, std::uint32_t length, std::uint32_t* status,
             std::string* body);

 private:
  JpegInferOptions options_;
  ContextGate* gate_;
  InferFn infer_;
  Preprocessor pre_;
  std::vector<std::uint8_t> payload_;  // mask (optional) + JPEG
  std::vector<std::uint8_t> canvas_;
};

}  // namespace vision
}  // namespace nozcam

#endif  // PINOZCAM_NOZCAM_VISION_PROTOCOL_H_
