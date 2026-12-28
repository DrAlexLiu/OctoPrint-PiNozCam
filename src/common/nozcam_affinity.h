// Native scheduling: CPU sets of the AI main thread and the sharpness
// scoring thread (src/PROTOCOL.md, "Native vision" -> "Process start" and
// "INFO additions").
//
// The host computes both sets once (pinozcam/cpu_affinity.py
// plan_cpu_sets) and passes the AI set as argv[6] and the scoring set as
// PZ_SCORE_CPUS. This module never recomputes a split: it parses, checks
// each set against the process's ORIGINAL allowed set (captured before
// anything here narrows it), and binds only the calling thread with
// sched_setaffinity(0, ...). A set that is empty, malformed, out of range or
// outside the original allowed set is refused with an explicit error and
// never widens anyone's affinity. An AI set of which only some CPUs are left
// (one went offline, the cpuset shrank) is bound to those and reported.
//
// Usage in a daemon:
//   Scheduler s;
//   s.Init(argv[6] or "", getenv("PZ_SCORE_CPUS"));   // first thing in main
//   s.BindAiThread();                                  // before runtime init
//   ... start the scoring thread; its entry calls s.BindScoringThread()
//       and only scores when that succeeded (ScoringAllowed()).
//   s.FillInfo(&fields);                               // INFO
//
// Linux has hard affinity. Darwin has none (no sched_setaffinity, no
// cpu_set_t): there every bind reports ENOTSUP, every read-back is empty and
// the mode is "unavailable" -- the daemon never claims an isolation nothing
// enforces.

#ifndef PINOZCAM_NOZCAM_AFFINITY_H_
#define PINOZCAM_NOZCAM_AFFINITY_H_

#include <cstdint>
#include <mutex>
#include <string>
#include <vector>

#include "nozcam_native_wire.h"

namespace nozcam {
namespace affinity {

using CpuList = std::vector<std::uint32_t>;

// Result of one scheduling call: err is 0 or an errno value; message is a
// one-line reason for stderr and diagnostics.
struct Status {
  int err = 0;
  std::string message;
  bool ok() const { return err == 0; }
};

// True where the platform enforces per-thread CPU masks (Linux).
bool HardAffinitySupported();

// Kernel thread id of the calling thread (Linux), else -1.
long CurrentTid();

// The allowed CPUs of thread `tid` of this process (0 = the calling thread),
// as read back from the kernel, strictly ascending. Linux reads masks of any
// size (it grows the buffer when the kernel has more CPUs than CPU_SETSIZE).
// Elsewhere: empty and ENOTSUP.
Status ReadThreadMask(long tid, CpuList* out);

// ReadThreadMask(0, out).
Status ReadCurrentMask(CpuList* out);

// Binds ONLY the calling thread to exactly `cpus`, then reads the mask back.
// Refused before any syscall (mask unchanged): an empty set (EINVAL), an id
// above wire::kMaxCpuId (ERANGE), an unsorted or duplicate list (EINVAL).
// A kernel refusal returns its errno. A read-back that differs from `cpus`
// (a cpuset narrowed it) returns EIO with both lists in the message;
// `readback` (optional) always receives what is in force afterwards.
Status BindCurrentThread(const CpuList& cpus, CpuList* readback = nullptr);

// EINVAL unless every CPU of `want` is in `allowed` (both ascending).
Status CheckSubset(const CpuList& want, const CpuList& allowed,
                   const char* what);

// argv[6] grammar. The strict wire grammar ("0,1,2", ascending, distinct) is
// what current hosts send; older daemons also accepted spaces, any order and
// duplicates, so a list that only parses that way is accepted, sorted and
// de-duplicated, with `legacy` set. Empty text is the empty set (leave
// affinity alone). Malformed or out of range: an error, `out` cleared.
Status ParseAiCpuList(const char* text, CpuList* out, bool* legacy);

// PZ_SCORE_CPUS grammar: strict wire grammar only (a new variable has no
// legacy senders). nullptr = absent. "" is malformed: the host removes the
// variable instead of sending an empty set.
Status ParseScoreCpuList(const char* text, CpuList* out);

// One process's scheduling state: requested and read-back sets of the AI
// main thread and the scoring thread. Thread safe: the scoring thread
// reports its own read-back while the main thread may be building INFO.
class Scheduler {
 public:
  // First thing in main, before anything narrows the process: captures the
  // original allowed set and parses both requests. Returns the first parse
  // or validation error (the other request is still parsed); the state stays
  // usable either way.
  Status Init(const char* ai_arg, const char* score_env);

  // On the AI main thread, before the runtime or any worker pool exists, so
  // that every worker it creates inherits the AI set. With no AI request it
  // leaves the mask alone and returns ok. On a refused request the thread
  // keeps the original set and the error is returned. A request of which only
  // some CPUs are allowed is bound to those, and returns EINVAL with both
  // lists: INFO then shows fewer CPUs than requested, and mode "unavailable".
  Status BindAiThread();

  // From the scoring thread's own entry point, before it creates its scorer.
  // Binds to PZ_SCORE_CPUS, or to the original allowed set when the variable
  // is absent (the thread may have been created from the already narrowed
  // AI thread). The caller must not score unless ScoringAllowed().
  Status BindScoringThread();

  // From the scoring thread, for a sampling CONFIG that carries CPUs: the
  // same checks against the original allowed set, then a rebind of the
  // calling thread. An empty list keeps the current mask. A refused list
  // leaves the previous binding (and ScoringAllowed()) as it was.
  Status RebindScoringThread(const CpuList& cpus);

  // Called by the scoring thread just before it returns: INFO reports no
  // scoring mask again, and its thread id (which the kernel may reuse) is
  // forgotten.
  void ScoringThreadExited();

  // False when PZ_SCORE_CPUS was refused, or the scoring thread's bind
  // failed or left it on a CPU it was not given.
  bool ScoringAllowed() const;

  // INFO scheduling fields. The masks are read from the kernel NOW, by
  // thread id, so INFO shows what is in force (a cpuset change after start
  // shows up as a mismatch): ai_cpus is the AI main thread's mask (the
  // thread that called BindAiThread; empty before that), score_cpus the
  // running scoring thread's (empty without one). Requested counts come from
  // Init and the mode from wire::AffinityModeOf (a refused request counts as
  // not applied). The requested scoring set stays PZ_SCORE_CPUS after a
  // CONFIG rebind, as src/PROTOCOL.md defines it, so a rebind shows up
  // as a mode mismatch here and as the CONFIG reply's own read-back. The
  // capability flags of `f` are left untouched.
  void FillInfo(wire::InfoFields* f) const;

  // One line for stderr: requested, effective, mode, errors.
  std::string Describe() const;

  const CpuList& original() const { return original_; }
  const CpuList& ai_requested() const { return ai_requested_; }
  const CpuList& score_requested() const { return score_requested_; }
  bool score_given() const { return score_given_; }

 private:
  mutable std::mutex mu_;
  CpuList original_;
  bool original_ok_ = false;
  CpuList ai_requested_;
  Status ai_parse_;
  bool ai_legacy_ = false;
  CpuList ai_target_;    // the requested CPUs that are allowed
  Status ai_partial_;    // set when that is not all of them
  CpuList score_requested_;
  bool score_given_ = false;
  Status score_parse_;
  // Set by the binds; the masks themselves are read live by thread id.
  long ai_tid_ = -1;
  bool ai_bound_ = false;
  Status ai_bind_;
  long score_tid_ = -1;
  bool score_allowed_ = false;
  CpuList score_target_;
  Status score_bind_;
};

}  // namespace affinity
}  // namespace nozcam

#endif  // PINOZCAM_NOZCAM_AFFINITY_H_
