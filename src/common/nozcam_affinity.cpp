// Native scheduling: see nozcam_affinity.h.

#include "nozcam_affinity.h"

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <iterator>

#if defined(__linux__)
#include <sched.h>
#include <sys/syscall.h>
#include <unistd.h>
#endif

namespace nozcam {
namespace affinity {
namespace {

Status Fail(int err, const std::string& message) {
  Status s;
  s.err = err;
  s.message = message;
  return s;
}

std::string List(const CpuList& cpus) {
  return cpus.empty() ? std::string("(none)") : wire::FormatCpuList(cpus);
}

bool IsSubset(const CpuList& want, const CpuList& allowed) {
  return std::includes(allowed.begin(), allowed.end(), want.begin(),
                       want.end());
}

// Ascending, distinct, every id <= wire::kMaxCpuId, at least one id.
Status CheckBindable(const CpuList& cpus) {
  if (cpus.empty()) {
    return Fail(EINVAL, "empty CPU set (refusing to bind to nothing)");
  }
  for (std::size_t i = 0; i < cpus.size(); ++i) {
    if (cpus[i] > static_cast<std::uint32_t>(wire::kMaxCpuId)) {
      return Fail(ERANGE, "CPU " + std::to_string(cpus[i]) +
                              " is out of range (max " +
                              std::to_string(wire::kMaxCpuId) + ")");
    }
    if (i && cpus[i] <= cpus[i - 1]) {
      return Fail(EINVAL, "CPU set " + wire::FormatCpuList(cpus) +
                              " is not strictly ascending");
    }
  }
  return Status();
}

#if defined(__linux__)

// A cpu_set_t sized at run time (CPU_ALLOC), so ids up to the kernel's
// nr_cpu_ids work even where that exceeds CPU_SETSIZE.
class DynMask {
 public:
  explicit DynMask(int cpus)
      : cpus_(cpus), bytes_(CPU_ALLOC_SIZE(cpus)), set_(CPU_ALLOC(cpus)) {
    if (set_) CPU_ZERO_S(bytes_, set_);
  }
  ~DynMask() {
    if (set_) CPU_FREE(set_);
  }
  DynMask(const DynMask&) = delete;
  DynMask& operator=(const DynMask&) = delete;

  bool ok() const { return set_ != nullptr; }
  int cpus() const { return cpus_; }
  std::size_t bytes() const { return bytes_; }
  cpu_set_t* set() { return set_; }

 private:
  int cpus_;
  std::size_t bytes_;
  cpu_set_t* set_;
};

constexpr int kFirstMaskCpus = 1024;
constexpr int kMaxMaskCpus = 1 << 20;

#endif  // __linux__

}  // namespace

#if defined(__linux__)

bool HardAffinitySupported() { return true; }

long CurrentTid() { return static_cast<long>(::syscall(SYS_gettid)); }

Status ReadThreadMask(long tid, CpuList* out) {
  out->clear();
  // A thread id outside this process is refused: a recycled id could
  // otherwise report another process's mask.
  if (tid != 0) {
    char path[64];
    std::snprintf(path, sizeof(path), "/proc/self/task/%ld", tid);
    if (tid < 0 || ::access(path, F_OK) != 0) {
      return Fail(ESRCH, "thread " + std::to_string(tid) +
                             " is not a thread of this process");
    }
  }
  // sched_getaffinity fails with EINVAL when the buffer is smaller than the
  // kernel's mask: grow it until it fits.
  for (int n = kFirstMaskCpus; n <= kMaxMaskCpus; n *= 2) {
    DynMask mask(n);
    if (!mask.ok()) return Fail(ENOMEM, "cannot allocate a CPU mask");
    if (::sched_getaffinity(static_cast<pid_t>(tid), mask.bytes(),
                            mask.set()) == 0) {
      // The kernel may fill up to bytes()*8 bits, a little over n.
      const int bits = static_cast<int>(mask.bytes() * 8);
      for (int c = 0; c < bits; ++c) {
        if (CPU_ISSET_S(c, mask.bytes(), mask.set())) {
          out->push_back(static_cast<std::uint32_t>(c));
        }
      }
      return Status();
    }
    if (errno != EINVAL) {
      const int err = errno;
      return Fail(err, std::string("sched_getaffinity: ") +
                           std::strerror(err));
    }
  }
  return Fail(EINVAL, "sched_getaffinity: mask larger than " +
                          std::to_string(kMaxMaskCpus) + " CPUs");
}

Status BindCurrentThread(const CpuList& cpus, CpuList* readback) {
  CpuList scratch;
  CpuList* after = readback ? readback : &scratch;
  after->clear();
  Status checked = CheckBindable(cpus);
  if (!checked.ok()) {
    ReadThreadMask(0, after);
    return checked;
  }
  const int need = static_cast<int>(cpus.back()) + 1;
  DynMask mask(std::max(kFirstMaskCpus, need));
  if (!mask.ok()) {
    ReadThreadMask(0, after);
    return Fail(ENOMEM, "cannot allocate a CPU mask");
  }
  for (std::uint32_t c : cpus) {
    CPU_SET_S(static_cast<int>(c), mask.bytes(), mask.set());
  }
  // pid 0 = the calling thread only; other threads keep their masks.
  if (::sched_setaffinity(0, mask.bytes(), mask.set()) != 0) {
    const int err = errno;
    ReadThreadMask(0, after);
    return Fail(err, "sched_setaffinity(" + wire::FormatCpuList(cpus) +
                         "): " + std::strerror(err));
  }
  Status read = ReadThreadMask(0, after);
  if (!read.ok()) return read;
  if (*after != cpus) {
    return Fail(EIO, "asked for CPUs " + wire::FormatCpuList(cpus) +
                         ", the kernel applied " + List(*after));
  }
  return Status();
}

#else  // !__linux__

bool HardAffinitySupported() { return false; }

long CurrentTid() { return -1; }

Status ReadThreadMask(long tid, CpuList* out) {
  (void)tid;
  out->clear();
  return Fail(ENOTSUP, "no hard CPU affinity on this platform");
}

Status BindCurrentThread(const CpuList& cpus, CpuList* readback) {
  if (readback) readback->clear();
  Status checked = CheckBindable(cpus);
  if (!checked.ok()) return checked;
  return Fail(ENOTSUP, "no hard CPU affinity on this platform; CPUs " +
                           wire::FormatCpuList(cpus) + " not applied");
}

#endif  // __linux__

Status ReadCurrentMask(CpuList* out) { return ReadThreadMask(0, out); }

Status CheckSubset(const CpuList& want, const CpuList& allowed,
                   const char* what) {
  for (std::uint32_t c : want) {
    if (!std::binary_search(allowed.begin(), allowed.end(), c)) {
      return Fail(EINVAL, std::string(what) + ": CPU " + std::to_string(c) +
                              " is not in the process's allowed set " +
                              List(allowed));
    }
  }
  return Status();
}

Status ParseAiCpuList(const char* text, CpuList* out, bool* legacy) {
  out->clear();
  *legacy = false;
  if (text == nullptr || *text == '\0') return Status();
  const wire::Error strict = wire::ParseCpuList(text, out);
  if (strict.ok()) return Status();
  // What older daemons accepted: decimal ids separated by any run of commas
  // and spaces, in any order, duplicates allowed.
  out->clear();
  const char* p = text;
  while (*p) {
    if (*p == ',' || *p == ' ') {
      ++p;
      continue;
    }
    if (*p < '0' || *p > '9') {
      out->clear();
      return Fail(EINVAL, std::string("argv[6] '") + text +
                              "': " + strict.detail);
    }
    std::uint32_t v = 0;
    while (*p >= '0' && *p <= '9') {
      v = v * 10 + static_cast<std::uint32_t>(*p - '0');
      if (v > static_cast<std::uint32_t>(wire::kMaxCpuId)) {
        out->clear();
        return Fail(ERANGE, std::string("argv[6] '") + text +
                                "': CPU out of range");
      }
      ++p;
    }
    out->push_back(v);
  }
  if (out->empty()) {
    return Fail(EINVAL, std::string("argv[6] '") + text + "': no CPU");
  }
  std::sort(out->begin(), out->end());
  out->erase(std::unique(out->begin(), out->end()), out->end());
  *legacy = true;
  return Status();
}

Status ParseScoreCpuList(const char* text, CpuList* out) {
  out->clear();
  if (text == nullptr) return Status();
  if (*text == '\0') return Fail(EINVAL, "PZ_SCORE_CPUS is empty");
  const wire::Error e = wire::ParseCpuList(text, out);
  if (!e.ok()) {
    out->clear();
    return Fail(EINVAL, std::string("PZ_SCORE_CPUS '") + text +
                            "': " + e.detail);
  }
  return Status();
}

// ---- Scheduler --------------------------------------------------------------

Status Scheduler::Init(const char* ai_arg, const char* score_env) {
  std::lock_guard<std::mutex> lock(mu_);
  Status orig = ReadCurrentMask(&original_);
  original_ok_ = orig.ok();

  ai_parse_ = ParseAiCpuList(ai_arg, &ai_requested_, &ai_legacy_);
  ai_target_ = ai_requested_;
  ai_partial_ = Status();
  if (ai_parse_.ok() && !ai_requested_.empty() && HardAffinitySupported()) {
    if (!original_ok_) {
      // Without the original set nothing can show the request stays inside
      // it, so it is refused rather than trusted.
      ai_parse_ = Fail(orig.err, "argv[6]: " + orig.message);
    } else {
      ai_target_.clear();
      std::set_intersection(ai_requested_.begin(), ai_requested_.end(),
                            original_.begin(), original_.end(),
                            std::back_inserter(ai_target_));
      const Status inside = CheckSubset(ai_requested_, original_, "argv[6]");
      if (ai_target_.empty()) {
        ai_parse_ = inside;
      } else if (!inside.ok()) {
        // A CPU of the plan is gone (offline, or a smaller cpuset). The rest
        // are still the ones the plan gave to AI; the full set would add the
        // scoring CPU and a hybrid board's LITTLE cores.
        ai_partial_ = Fail(inside.err, inside.message + "; bound to " +
                                           List(ai_target_));
      }
    }
  }

  score_given_ = score_env != nullptr;
  score_parse_ = ParseScoreCpuList(score_env, &score_requested_);
  if (score_parse_.ok() && score_given_ && HardAffinitySupported()) {
    score_parse_ =
        original_ok_
            ? CheckSubset(score_requested_, original_, "PZ_SCORE_CPUS")
            : Fail(orig.err, "PZ_SCORE_CPUS: " + orig.message);
  }
  // A list that parsed but was refused keeps its ids, so INFO still counts
  // what was requested; an unparseable one counts as zero.
  if (!ai_parse_.ok()) return ai_parse_;
  if (!ai_partial_.ok()) return ai_partial_;
  return score_parse_;
}

Status Scheduler::BindAiThread() {
  std::lock_guard<std::mutex> lock(mu_);
  ai_tid_ = CurrentTid();
  ai_bound_ = true;
  if (!ai_parse_.ok()) {
    ai_bind_ = ai_parse_;   // the thread keeps its original set
  } else if (ai_requested_.empty()) {
    ai_bind_ = Status();    // nothing asked: leave affinity alone
  } else {
    ai_bind_ = BindCurrentThread(ai_target_);
    if (ai_bind_.ok()) ai_bind_ = ai_partial_;
  }
  return ai_bind_;
}

Status Scheduler::BindScoringThread() {
  std::lock_guard<std::mutex> lock(mu_);
  score_tid_ = CurrentTid();
  score_allowed_ = false;
  if (score_given_ && !score_parse_.ok()) {
    score_target_.clear();
    score_bind_ = score_parse_;
    return score_bind_;
  }
  if (!HardAffinitySupported()) {
    if (score_given_) {
      score_target_ = score_requested_;
      score_bind_ = BindCurrentThread(score_requested_);   // ENOTSUP
      return score_bind_;
    }
    // No request and no hard affinity: the scheduler places the thread.
    score_target_.clear();
    score_allowed_ = true;
    score_bind_ = Status();
    return score_bind_;
  }
  if (score_given_) {
    score_target_ = score_requested_;
  } else if (original_ok_) {
    score_target_ = original_;
  } else {
    // Linux without a readable original set and no request: nothing to
    // restore; the thread keeps the mask it inherited.
    score_target_.clear();
    score_allowed_ = true;
    score_bind_ = Fail(EIO, "original allowed set unknown; scoring thread "
                            "keeps its inherited mask");
    return score_bind_;
  }
  CpuList after;
  score_bind_ = BindCurrentThread(score_target_, &after);
  // Score only on CPUs it was given: a refused bind leaves the inherited
  // mask (for example the AI set), a narrowed one is still inside.
  score_allowed_ = !after.empty() && IsSubset(after, score_target_);
  return score_bind_;
}

Status Scheduler::RebindScoringThread(const CpuList& cpus) {
  std::lock_guard<std::mutex> lock(mu_);
  if (CurrentTid() != score_tid_) {
    return Fail(EPERM, "RebindScoringThread called off the scoring thread");
  }
  if (cpus.empty()) return Status();
  Status checked = CheckBindable(cpus);
  if (!checked.ok()) return checked;
  if (HardAffinitySupported()) {
    if (!original_ok_) {
      return Fail(EIO, "original allowed set unknown; refusing CPUs " +
                           wire::FormatCpuList(cpus));
    }
    Status inside = CheckSubset(cpus, original_, "CONFIG cpus");
    if (!inside.ok()) return inside;
  }
  CpuList after;
  Status st = BindCurrentThread(cpus, &after);
  if (st.ok() || st.err == EIO) {
    score_target_ = cpus;
    score_bind_ = st;
    score_allowed_ = !after.empty() && IsSubset(after, cpus);
  }
  // A kernel refusal changed nothing: the previous binding stands.
  return st;
}

void Scheduler::ScoringThreadExited() {
  std::lock_guard<std::mutex> lock(mu_);
  score_tid_ = -1;
  score_allowed_ = false;
}

bool Scheduler::ScoringAllowed() const {
  std::lock_guard<std::mutex> lock(mu_);
  return score_allowed_;
}

void Scheduler::FillInfo(wire::InfoFields* f) const {
  std::lock_guard<std::mutex> lock(mu_);
  f->ai_cpus.clear();
  f->score_cpus.clear();
  if (ai_bound_ && HardAffinitySupported()) {
    ReadThreadMask(ai_tid_ == CurrentTid() ? 0 : ai_tid_, &f->ai_cpus);
  }
  if (score_tid_ > 0 && HardAffinitySupported()) {
    ReadThreadMask(score_tid_ == CurrentTid() ? 0 : score_tid_,
                   &f->score_cpus);
  }
  f->ai_cpus_requested = static_cast<std::uint32_t>(ai_requested_.size());
  f->score_cpus_requested =
      static_cast<std::uint32_t>(score_requested_.size());
  // A refused request was not applied: the mode must not call it separate
  // even if the masks happen to match.
  const CpuList none;
  f->affinity_mode = wire::AffinityModeOf(
      ai_parse_.ok() ? ai_requested_ : none, f->ai_cpus,
      score_parse_.ok() ? score_requested_ : none, f->score_cpus);
}

std::string Scheduler::Describe() const {
  wire::InfoFields f;
  FillInfo(&f);
  std::lock_guard<std::mutex> lock(mu_);
  std::string out = "scheduling: original=" + List(original_);
  out += " ai_requested=" + List(ai_requested_);
  if (ai_legacy_) out += "(legacy list)";
  out += " ai_effective=" + List(f.ai_cpus);
  out += " score_requested=" +
         (score_given_ ? List(score_requested_) : std::string("(absent)"));
  // A daemon writes this line at its start, before its scoring thread
  // exists: the scorer's CPUs and the mode are not known yet, not "(none)".
  const bool pending = score_given_ && score_parse_.ok() && score_tid_ < 0;
  const std::string later = "(when the scoring thread starts)";
  out += " score_effective=" + (pending ? later : List(f.score_cpus));
  out += " mode=" + (pending ? later : std::string(f.affinity_mode));
  if (!HardAffinitySupported()) out += " (no hard affinity)";
  if (!ai_parse_.ok()) out += "; AI refused: " + ai_parse_.message;
  else if (!ai_bind_.ok()) out += "; AI bind: " + ai_bind_.message;
  if (!score_parse_.ok()) out += "; scoring refused: " + score_parse_.message;
  else if (!score_bind_.ok()) out += "; scoring bind: " + score_bind_.message;
  return out;
}

}  // namespace affinity
}  // namespace nozcam
