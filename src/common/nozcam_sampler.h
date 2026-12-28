// The daemon's end of the sampling channel (src/PROTOCOL.md, "Sampling
// channel").
//
// One thread owns the socket and the scoring handle (pzcrop). It binds itself
// to the scoring CPUs, so a frame is scored while the AI threads run the
// model, and it answers every request on its own: neither side of the main
// channel is involved. Which frame the detector gets next is the host's
// decision (pinozcam/framebuffer.py); the daemon only knows the context the
// frames belong to.
//
//   nozcam::affinity::Scheduler sched;            // Init, BindAiThread first
//   nozcam::sampling::Server sampler;
//   nozcam::sampling::ServerOptions o;
//   std::string why;
//   auto st = nozcam::sampling::AdoptChannelFd(getenv("PZ_SCORE_FD"), &o.fd);
//   if (!st.ok()) fprintf(stderr, "sampling channel: %s\n", st.message...);
//   o.scheduler = &sched;
//   o.newest_context = [&] { return contexts.newest(); };
//   o.raise_newest = [&](std::uint64_t c) { contexts.Accept(c); };
//   if (o.fd >= 0 && !sampler.Start(o, &why)) fprintf(stderr, ...);
//   ...
//   fields.selection_channel = sampler.serving();   // INFO
//   ...
//   sampler.Stop();                                 // before main returns
//
// A JPEG is held while its SCORE is answered. Whatever ends the channel
// (CLOSE, the host closing its end, a broken frame) ends this thread and
// nothing else: the main channel goes on.

#ifndef PINOZCAM_NOZCAM_SAMPLER_H_
#define PINOZCAM_NOZCAM_SAMPLER_H_

#include <pthread.h>

#include <atomic>
#include <cstdint>
#include <functional>
#include <mutex>
#include <string>
#include <thread>

#include "nozcam_affinity.h"

namespace nozcam {
namespace sampling {

// PZ_SCORE_FD: the decimal number (>= 3) of an inherited AF_UNIX stream
// socket. Absent (nullptr) is ok with *fd = -1. On success the descriptor is
// close-on-exec and *fd is the caller's. On an error *fd is -1; a socket of
// the wrong kind is closed, any other descriptor is left alone, because
// nothing shows that it was meant for this daemon.
affinity::Status AdoptChannelFd(const char* text, int* fd);

struct ServerOptions {
  int fd = -1;  // Start() takes it over, whatever it returns
  // Binds the scoring thread and reports its CPUs. Must outlive the server.
  affinity::Scheduler* scheduler = nullptr;
  // The process-wide newest_context, shared with command 5: read it, and
  // raise it to at least this value. Both are called from the scoring thread.
  // Unset: the channel is alone and keeps to its own contexts.
  std::function<std::uint64_t()> newest_context;
  std::function<void(std::uint64_t)> raise_newest;
};

class Server {
 public:
  Server() = default;
  ~Server() { Stop(); }
  Server(const Server&) = delete;
  Server& operator=(const Server&) = delete;

  // Starts the scoring thread and waits until it is bound to its CPUs, has a
  // scoring handle and reads the channel. False with a reason when any of
  // that failed; the descriptor is closed then. Call it once.
  bool Start(const ServerOptions& options, std::string* error);

  // INFO's selection_channel: the thread is serving requests now.
  bool serving() const { return serving_.load(); }

  // Ends the channel and waits for the thread, which finishes the score it
  // is computing at most. Idempotent.
  void Stop();

 private:
  void Run(const ServerOptions& options);
  void Serve(const ServerOptions& options);
  void Started(const std::string& error);
  void CloseFd();

  std::thread thread_;
  std::atomic<bool> serving_{false};
  // Start() waits for the thread's report under mu_, which also guards fd_:
  // the thread closes the descriptor, Stop() only shuts the socket down, and
  // neither may touch the number after it was closed and reused.
  std::mutex mu_;
  // Not std::condition_variable: GCC 12's libstdc++ gives its wait() a new
  // symbol version, which a daemon that links it dynamically (Vulkan, the
  // NPUs) would then require of every system it runs on.
  pthread_cond_t started_cv_ = PTHREAD_COND_INITIALIZER;
  bool started_ = false;
  std::string start_error_;
  int fd_ = -1;
};

}  // namespace sampling
}  // namespace nozcam

#endif  // PINOZCAM_NOZCAM_SAMPLER_H_
