// What every vendor NPU daemon does the same way (src/PROTOCOL.md): start-up
// scheduling, the protocol output, INFO, and the request loop with commands 1
// to 5. A daemon adds its vendor runtime: load the model, read its shapes,
// and run one canvas.
//
//   nozcam::vendor::Daemon daemon;
//   if (!daemon.Start(argc, argv)) return 3;          // first thing in main
//   daemon.StartScoring();                            // before the runtime
//   ... load the model, read the canvas and the five head shapes ...
//   if (!daemon.SetCanvas(model, w, h, level_h, level_w)) return 3;
//   ... one warm-up run ...
//   daemon.Serve(run_canvas);                         // until SHUTDOWN / EOF
//
// Command 2 (a fitted RGB canvas) and command 5 (the camera's JPEG) call the
// same RunCanvas, so both have one model run, one postprocess and one set of
// thresholds. Every daemon has command 5 and the sampling channel, whatever
// the chip: the camera's pictures are decoded and scored here.
//
// Threading: Start, SetCanvas and Serve run on the main thread, which is the
// AI thread: it is bound to the AI CPUs before the vendor runtime exists, so
// the runtime's own threads inherit them. The scoring thread is created in
// StartScoring, still before the vendor runtime: it keeps the niceness the
// plugin asked for even where the runtime changes the main thread's.

#ifndef PINOZCAM_NOZCAM_VENDOR_DAEMON_H_
#define PINOZCAM_NOZCAM_VENDOR_DAEMON_H_

#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <string>
#include <vector>

#include "nozcam_affinity.h"
#include "nozcam_postprocess.h"

namespace nozcam {
namespace vendor {

constexpr int kLevels = 5;
constexpr int kNumOutputs = 2 * kLevels;

// Runs the model on one canvas (proc_width x proc_height RGB8, row-major) and
// postprocesses it with `params`, whose content rectangle is this frame's. On
// failure it returns false with a short reason: status 3 of the reply.
using RunCanvas =
    std::function<bool(const std::uint8_t* canvas, const Params& params,
                       Result* result, std::string* error)>;

class Daemon {
 public:
  Daemon();
  ~Daemon();
  Daemon(const Daemon&) = delete;
  Daemon& operator=(const Daemon&) = delete;

  // Takes argv[2] to argv[7]. Keeps stdout for the protocol and sends what a
  // vendor library prints there to stderr, then applies the CPU set and the
  // niceness to this thread. A refused CPU set or niceness only warns: they
  // are scheduling, not correctness. False when there is no protocol output.
  bool Start(int argc, char** argv);

  // Starts the scoring thread on the sampling channel the host offers.
  void StartScoring();

  // What the model takes: the canvas and the five head grids. False, with the
  // reason on stderr, when argv asked for another canvas ("0 0" takes the
  // model's).
  bool SetCanvas(const std::string& model, int width, int height,
                 const int level_h[kLevels], const int level_w[kLevels]);

  // Answers requests until SHUTDOWN, the end of the input or a closed output.
  void Serve(const RunCanvas& run);

 private:
  struct Native;  // the JPEG input and the sampling channel

  bool Send(std::uint32_t status, const std::string& body);
  std::string Info() const;
  bool ServeInfer(std::uint32_t length, const RunCanvas& run);

  int protocol_fd_ = -1;
  int want_w_ = 0;
  int want_h_ = 0;
  std::string model_;
  Params params_;
  int level_h_[kLevels] = {0, 0, 0, 0, 0};
  int level_w_[kLevels] = {0, 0, 0, 0, 0};
  std::size_t image_bytes_ = 0;
  std::vector<std::uint8_t> image_;
  affinity::Scheduler scheduler_;
  std::unique_ptr<Native> native_;
};

}  // namespace vendor
}  // namespace nozcam

#endif  // PINOZCAM_NOZCAM_VENDOR_DAEMON_H_
