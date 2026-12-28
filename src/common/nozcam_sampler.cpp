// See nozcam_sampler.h.

#include "nozcam_sampler.h"

#include <fcntl.h>
#if defined(__linux__)
#include <sys/prctl.h>
#elif defined(__APPLE__)
#include <pthread.h>
#endif
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <new>
#include <system_error>
#include <vector>

#include "nozcam_native_wire.h"
#include "nozcam_protocol_io.h"
#include "nozcam_vision.h"

namespace nozcam {
namespace sampling {

namespace {

// The largest request that carries no JPEG: a CONFIG naming every CPU.
constexpr std::uint32_t kMaxPlainRequest =
    16 + 4 * static_cast<std::uint32_t>(wire::kMaxCpus);
constexpr std::uint32_t kPrefixBytes = 12;
// A camera JPEG is 0.1-0.5 MB. The buffer is kept between frames up to this
// size; a larger one is returned after its frame.
constexpr std::size_t kKeptBuffer = 1u << 20;

affinity::Status Refuse(int err, const std::string& message) {
  affinity::Status s;
  s.err = err;
  s.message = message;
  return s;
}

// A host that closed its end must cost the channel, not the daemon.
ssize_t SendNoSignal(int fd, const void* data, std::size_t n) {
#if defined(MSG_NOSIGNAL)
  return ::send(fd, data, n, MSG_NOSIGNAL);
#else
  return ::send(fd, data, n, 0);  // SO_NOSIGPIPE, set in AdoptChannelFd
#endif
}

// The name that `ps -L` shows for the calling thread, which would otherwise
// carry the process's like every AI thread.
void NameScoringThread() {
#if defined(__linux__)
  ::prctl(PR_SET_NAME, "pz-score");
#elif defined(__APPLE__)
  ::pthread_setname_np("pz-score");
#endif
}

// What the channel's thread works with, and the answers to the requests.
class Session {
 public:
  Session(const ServerOptions& options, vision::Scorer scorer)
      : options_(options), scorer_(std::move(scorer)) {}

  // One request, parsed or refused, to its reply. `reply` carries the status.
  void Answer(std::uint32_t cmd, const wire::Error& parsed,
              const wire::SamplerRequest& request, wire::SamplerReply* reply) {
    *reply = wire::SamplerReply();
    // An error body is the same for every command, and the codec packs
    // replies to the known ones only.
    reply->cmd = wire::IsSamplerCommand(cmd) ? cmd : wire::kScmdStats;
    reply->seq = request.seq;
    reply->context_id = request.context_id;
    wire::Error error = parsed;
    if (error.ok()) {
      try {
        error = Handle(request, reply);
      } catch (const std::bad_alloc&) {
        error = wire::Fail(wire::kStatusFailed, wire::ErrorClass::kMemory,
                           "out of memory");
      }
    }
    reply->status = error.status;
    reply->detail = error.detail;
  }

  bool closed() const { return closed_; }

 private:
  wire::Error Handle(const wire::SamplerRequest& r, wire::SamplerReply* out) {
    switch (r.cmd) {
      case wire::kScmdConfig: return Config(r, out);
      case wire::kScmdScore: return Score(r, out);
      case wire::kScmdReset:
        if (context_ == 0) {
          return wire::Malformed("RESET before the first CONFIG");
        }
        return Adopt(r.context_id, out);
      case wire::kScmdStats:
        out->counters.assign(counters_.begin(), counters_.end());
        affinity::ReadCurrentMask(&out->cpus);
        return wire::Error();
      default:
        closed_ = true;
        return wire::Error();
    }
  }

  wire::Error Stale(std::uint64_t context_id, std::uint64_t required) {
    ++counters_[wire::kStatStaleContext];
    return wire::Fail(wire::kStatusStale, wire::ErrorClass::kStaleContext,
                      "context %llu is below %llu",
                      static_cast<unsigned long long>(context_id),
                      static_cast<unsigned long long>(required));
  }

  // CONFIG and RESET: `context_id` is the channel's only context from now on,
  // and command 5 refuses every older one.
  wire::Error Adopt(std::uint64_t context_id, wire::SamplerReply* out) {
    const std::uint64_t newest =
        options_.newest_context ? options_.newest_context() : 0;
    if (context_id <= context_ || context_id < newest) {
      return Stale(context_id, std::max(context_ + 1, newest));
    }
    out->previous_context = context_;
    context_ = context_id;
    if (options_.raise_newest) options_.raise_newest(context_id);
    return wire::Error();
  }

  wire::Error Config(const wire::SamplerRequest& r, wire::SamplerReply* out) {
    const wire::Error error = Adopt(r.context_id, out);
    if (!error.ok()) return error;
    // A refused set leaves the thread where it was. The host sees the reason
    // and the mask in force, and decides.
    out->affinity_errno = static_cast<std::uint32_t>(
        options_.scheduler->RebindScoringThread(r.cpus).err);
    affinity::ReadCurrentMask(&out->cpus);
    return error;
  }

  wire::Error Score(const wire::SamplerRequest& r, wire::SamplerReply* out) {
    if (r.context_id > context_) {
      return wire::Malformed("the context was never announced");
    }
    if (r.context_id < context_) return Stale(r.context_id, context_);
    if (!options_.scheduler->ScoringAllowed()) {
      return wire::Fail(wire::kStatusFailed, wire::ErrorClass::kNone,
                        "the scoring thread is not on its CPUs");
    }
    const auto begin = std::chrono::steady_clock::now();
    double score = 0.0;
    const int rc = vision::ScoreRgb(
        scorer_.get(), r.jpeg, r.jpeg_bytes, static_cast<int>(r.x),
        static_cast<int>(r.y), static_cast<int>(r.w), static_cast<int>(r.h),
        r.flags & wire::kScoreVfirst, &score);
    counters_[wire::kStatScoreNsTotal] += static_cast<std::uint64_t>(
        std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - begin)
            .count());
    if (rc == 0 && std::isfinite(score) && score >= 0.0) {
      out->result = wire::kScoreOk;
      out->score = score;
      ++counters_[wire::kStatScored];
    } else if (rc == -2) {
      out->result = wire::kScoreUnsupported;
      ++counters_[wire::kStatScoreUnsupported];
    } else {
      out->result = wire::kScoreInvalid;
      ++counters_[wire::kStatScoreInvalid];
    }
    return wire::Error();
  }

  const ServerOptions& options_;
  vision::Scorer scorer_;
  std::uint64_t context_ = 0;  // 0 until the first CONFIG
  bool closed_ = false;
  // Cumulative: CONFIG and RESET keep them.
  std::array<std::uint64_t, wire::kStatsCounters> counters_{};
};

// Reads the declared payload and parses it. False when the stream ended.
// Nothing is allocated before the length has passed the command's limit; a
// refused payload is drained, so the next header is read where it starts.
bool ReadRequest(int fd, std::uint32_t cmd, std::uint32_t length,
                 std::vector<std::uint8_t>* payload,
                 wire::SamplerRequest* request, wire::Error* error) {
  const bool known = wire::IsSamplerCommand(cmd);
  const bool fits = cmd == wire::kScmdScore || length <= kMaxPlainRequest;
  bool room = known && fits;
  if (room) {
    try {
      payload->resize(length);
    } catch (const std::bad_alloc&) {
      room = false;
    }
  }
  std::uint8_t prefix[kPrefixBytes];
  const std::uint8_t* head = prefix;
  if (room) {
    if (!io::ReadExact(fd, payload->data(), length)) return false;
    *error = wire::ParseSamplerRequest(cmd, payload->data(), length, request);
    if (error->ok()) return true;
    head = payload->data();
  } else {
    const std::uint32_t first = std::min(length, kPrefixBytes);
    if (!io::ReadExact(fd, prefix, first) ||
        !io::DrainBounded(fd, length - first)) {
      return false;
    }
    if (!known) {
      *error = wire::Fail(wire::kStatusUnknownCommand,
                          wire::ErrorClass::kHeader, "command %u", cmd);
    } else if (!fits) {
      *error = wire::Fail(wire::kStatusMalformed, wire::ErrorClass::kLength,
                          "command %u with %u payload bytes", cmd, length);
    } else {
      *error = wire::Fail(wire::kStatusFailed, wire::ErrorClass::kMemory,
                          "no memory for %u payload bytes", length);
    }
  }
  // An error reply still echoes what could be read.
  *request = wire::SamplerRequest();
  if (length >= kPrefixBytes) {
    request->seq = wire::LoadU32(head);
    request->context_id = wire::LoadU64(head + 4);
  }
  return true;
}

bool SendReply(int fd, const wire::SamplerReply& reply) {
  std::vector<std::uint8_t> body;
  const wire::Error error = wire::PackSamplerReply(reply, &body);
  if (!error.ok()) {
    // A reply the host would refuse is a bug here; ending the channel is the
    // answer the host can act on.
    std::fprintf(stderr, "sampling channel: reply to command %u: %s\n",
                 reply.cmd, error.detail.c_str());
    return false;
  }
  const std::vector<std::uint8_t> frame = wire::PackFrame(reply.status, body);
  return io::WriteExact(fd, frame.data(), frame.size(), SendNoSignal);
}

}  // namespace

affinity::Status AdoptChannelFd(const char* text, int* fd) {
  *fd = -1;
  if (text == nullptr) return affinity::Status();
  const std::string name = std::string("PZ_SCORE_FD '") + text + "'";
  // Decimal, no sign, no leading zero, small enough for an int.
  const std::size_t digits = std::strspn(text, "0123456789");
  if (digits == 0 || digits > 9 || text[digits] != '\0' || text[0] == '0') {
    return Refuse(EINVAL, name + ": not a descriptor number");
  }
  const int number = std::atoi(text);
  if (number < 3) return Refuse(EINVAL, name + ": a standard descriptor");
  struct stat st;
  if (::fstat(number, &st) != 0) {
    return Refuse(errno, name + ": " + std::strerror(errno));
  }
  if (!S_ISSOCK(st.st_mode)) return Refuse(ENOTSOCK, name + ": not a socket");
  int type = 0;
  socklen_t size = sizeof(type);
  sockaddr_storage address;
  std::memset(&address, 0, sizeof(address));
  socklen_t address_size = sizeof(address);
  std::string wrong;
  if (::getsockopt(number, SOL_SOCKET, SO_TYPE, &type, &size) != 0 ||
      type != SOCK_STREAM) {
    wrong = "not a stream socket";
  } else if (::getsockname(number, reinterpret_cast<sockaddr*>(&address),
                           &address_size) != 0 ||
             address.ss_family != AF_UNIX) {
    wrong = "not an AF_UNIX socket";
  } else if (::fcntl(number, F_SETFD, FD_CLOEXEC) != 0) {
    wrong = std::strerror(errno);
  }
#if defined(SO_NOSIGPIPE)
  const int on = 1;
  if (wrong.empty() &&
      ::setsockopt(number, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on)) != 0) {
    wrong = std::strerror(errno);
  }
#endif
  // The host's end may be non-blocking; this one must not be.
  const int flags = ::fcntl(number, F_GETFL);
  if (wrong.empty() &&
      (flags < 0 || ::fcntl(number, F_SETFL, flags & ~O_NONBLOCK) != 0)) {
    wrong = std::strerror(errno);
  }
  if (!wrong.empty()) {
    ::close(number);
    return Refuse(EINVAL, name + ": " + wrong);
  }
  *fd = number;
  return affinity::Status();
}

bool Server::Start(const ServerOptions& options, std::string* error) {
  std::unique_lock<std::mutex> lock(mu_);
  fd_ = options.fd;
  try {
    thread_ = std::thread([this, options] { Run(options); });
  } catch (const std::system_error& e) {
    CloseFd();
    *error = std::string("no scoring thread: ") + e.what();
    return false;
  }
  while (!started_) ::pthread_cond_wait(&started_cv_, mu_.native_handle());
  if (start_error_.empty()) return true;
  *error = start_error_;
  lock.unlock();
  thread_.join();
  return false;
}

void Server::Started(const std::string& error) {
  const std::lock_guard<std::mutex> lock(mu_);
  started_ = true;
  start_error_ = error;
  serving_.store(error.empty());
  ::pthread_cond_broadcast(&started_cv_);
}

// Call with mu_ held.
void Server::CloseFd() {
  if (fd_ >= 0) ::close(fd_);
  fd_ = -1;
}

void Server::Run(const ServerOptions& options) {
  Serve(options);
  serving_.store(false);
  options.scheduler->ScoringThreadExited();
  const std::lock_guard<std::mutex> lock(mu_);
  CloseFd();
}

void Server::Serve(const ServerOptions& options) {
  NameScoringThread();
  // First, so the scorer and everything it allocates belong to these CPUs.
  const affinity::Status bound = options.scheduler->BindScoringThread();
  if (!options.scheduler->ScoringAllowed()) {
    Started("scoring CPUs: " + bound.message);
    return;
  }
  vision::Scorer scorer = vision::MakeScorer();
  if (!scorer) {
    Started("no memory for the scorer");
    return;
  }
  Session session(options, std::move(scorer));
  std::vector<std::uint8_t> payload;
  Started("");

  const char* broken = nullptr;  // why, when neither side ended it on purpose
  for (;;) {
    std::uint8_t head[wire::kFrameHeader];
    if (!io::ReadExact(options.fd, head, sizeof(head))) break;
    const std::uint32_t cmd = wire::LoadU32(head);
    const std::uint32_t length = wire::LoadU32(head + 4);
    if (length > wire::kMaxSamplerRequest) {
      broken = "a request over the size limit";
      break;
    }
    wire::SamplerRequest request;
    wire::Error error;
    if (!ReadRequest(options.fd, cmd, length, &payload, &request, &error)) {
      broken = "it ended inside a request";
      break;
    }
    wire::SamplerReply reply;
    session.Answer(cmd, error, request, &reply);
    if (payload.capacity() > kKeptBuffer) {
      std::vector<std::uint8_t>().swap(payload);
    }
    if (!SendReply(options.fd, reply)) {
      broken = "a reply could not be sent";
      break;
    }
    if (session.closed()) break;
  }
  if (broken) std::fprintf(stderr, "sampling channel ended: %s\n", broken);
}

void Server::Stop() {
  if (!thread_.joinable()) return;
  {
    // Wakes a read or write in progress; the thread closes the descriptor.
    const std::lock_guard<std::mutex> lock(mu_);
    if (fd_ >= 0) ::shutdown(fd_, SHUT_RDWR);
  }
  thread_.join();
}

}  // namespace sampling
}  // namespace nozcam
