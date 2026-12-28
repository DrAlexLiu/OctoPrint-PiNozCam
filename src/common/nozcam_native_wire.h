// Native vision v1 wire format (src/PROTOCOL.md, "Native vision").
//
// Header-only codec shared by the native daemons: command 5 (INFER_JPEG),
// the INFO native_vision object and scheduling fields, and the sampling
// channel. The Python twin is pinozcam/native_wire.py; both are tested with
// the same data.
//
// Pure: no IO, no threads, no clocks. Every field is encoded one by one in
// little-endian order (no struct is ever copied to the wire), and every
// length, count and range is checked before it is used. Parsers return an
// Error instead of guessing.

#ifndef PINOZCAM_NATIVE_WIRE_H_
#define PINOZCAM_NATIVE_WIRE_H_

#include <algorithm>
#include <cmath>
#include <cstdarg>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

namespace nozcam {
namespace wire {

constexpr std::uint32_t kVersion = 1;

// Main channel.
constexpr std::uint32_t kCmdInferJpeg = 5;

// Status values: 0-3 as for every command; 4 only for command 5; 5 for it and
// the sampling channel.
constexpr std::uint32_t kStatusOk = 0;
constexpr std::uint32_t kStatusUnknownCommand = 1;
constexpr std::uint32_t kStatusMalformed = 2;
constexpr std::uint32_t kStatusFailed = 3;
constexpr std::uint32_t kStatusInput = 4;
constexpr std::uint32_t kStatusStale = 5;

// Command 5 flags, applied in this order.
constexpr std::uint32_t kFlagFlipH = 1;
constexpr std::uint32_t kFlagFlipV = 2;
constexpr std::uint32_t kFlagRotate90 = 4;
constexpr std::uint32_t kFlagMask = 8;
constexpr std::uint32_t kInferFlags =
    kFlagFlipH | kFlagFlipV | kFlagRotate90 | kFlagMask;

constexpr int kMaskGrid = 128;
constexpr std::size_t kMaskBytes = kMaskGrid * kMaskGrid / 8;
constexpr std::uint32_t kMaxJpegBytes = 16u * 1024u * 1024u;
constexpr std::uint32_t kMaxSourceSide = 8192;
constexpr int kMaxCpuId = 1023;
constexpr std::size_t kMaxCpus = kMaxCpuId + 1;
constexpr std::size_t kMaxErrorDetail = 512;
constexpr std::size_t kInferJpegHeader = 36;
constexpr std::size_t kFrameHeader = 8;

// Sampling channel.
constexpr std::uint32_t kScmdConfig = 1;
constexpr std::uint32_t kScmdScore = 2;
constexpr std::uint32_t kScmdReset = 3;
constexpr std::uint32_t kScmdStats = 4;
constexpr std::uint32_t kScmdClose = 5;
constexpr std::size_t kMaxSamplerDetail = 1024;
constexpr std::size_t kMaxSamplerReply = 65536;
constexpr std::size_t kScoreFixed = 44;
constexpr std::size_t kMaxSamplerRequest = kScoreFixed + kMaxJpegBytes;

constexpr std::uint32_t kScoreVfirst = 1;

constexpr std::uint32_t kScoreOk = 0;
constexpr std::uint32_t kScoreUnsupported = 1;
constexpr std::uint32_t kScoreInvalid = 2;

// STATS counter indices.
enum StatsCounter : std::size_t {
  kStatScored = 0, kStatScoreUnsupported, kStatScoreInvalid,
  kStatStaleContext, kStatScoreNsTotal, kStatsCounters,
};

// Error classes of a command 5 reply; kLength / kHeader also label a
// malformed sampling request.
enum class ErrorClass {
  kNone, kLength, kHeader, kBackend, kMemory, kUnsupported, kCorrupt,
  kGeometry, kLimit, kStaleContext,
};

inline const char* ErrorClassName(ErrorClass c) {
  switch (c) {
    case ErrorClass::kNone: return "";
    case ErrorClass::kLength: return "length";
    case ErrorClass::kHeader: return "header";
    case ErrorClass::kBackend: return "backend";
    case ErrorClass::kMemory: return "memory";
    case ErrorClass::kUnsupported: return "unsupported";
    case ErrorClass::kCorrupt: return "corrupt";
    case ErrorClass::kGeometry: return "geometry";
    case ErrorClass::kLimit: return "limit";
    case ErrorClass::kStaleContext: return "stale_context";
  }
  return "";
}

// The status a command 5 reply with this class carries.
inline std::uint32_t StatusOfClass(ErrorClass c) {
  switch (c) {
    case ErrorClass::kLength:
    case ErrorClass::kHeader: return kStatusMalformed;
    case ErrorClass::kBackend:
    case ErrorClass::kMemory: return kStatusFailed;
    case ErrorClass::kUnsupported:
    case ErrorClass::kCorrupt:
    case ErrorClass::kGeometry:
    case ErrorClass::kLimit: return kStatusInput;
    case ErrorClass::kStaleContext: return kStatusStale;
    case ErrorClass::kNone: break;
  }
  return kStatusOk;
}

struct Error {
  std::uint32_t status = kStatusOk;
  ErrorClass cls = ErrorClass::kNone;
  std::string detail;
  bool ok() const { return status == kStatusOk; }
};

inline Error Fail(std::uint32_t status, ErrorClass cls, const char* fmt,
                  ...) __attribute__((format(printf, 3, 4)));
inline Error Fail(std::uint32_t status, ErrorClass cls, const char* fmt,
                  ...) {
  Error e;
  e.status = status;
  e.cls = cls;
  char buf[256];
  va_list ap;
  va_start(ap, fmt);
  std::vsnprintf(buf, sizeof(buf), fmt, ap);
  va_end(ap);
  e.detail = buf;
  return e;
}

#define NOZCAM_WIRE_TRY(expr)          \
  do {                                 \
    ::nozcam::wire::Error e_ = (expr); \
    if (!e_.ok()) return e_;           \
  } while (0)

// --- little-endian primitives ----------------------------------------------

inline void PutU32(std::vector<std::uint8_t>* out, std::uint32_t v) {
  for (int i = 0; i < 4; ++i) {
    out->push_back(static_cast<std::uint8_t>(v >> (8 * i)));
  }
}

inline void PutU64(std::vector<std::uint8_t>* out, std::uint64_t v) {
  for (int i = 0; i < 8; ++i) {
    out->push_back(static_cast<std::uint8_t>(v >> (8 * i)));
  }
}

inline std::uint64_t BitsOf(double v) {
  std::uint64_t bits;
  std::memcpy(&bits, &v, sizeof(bits));
  return bits;
}

inline void PutF64(std::vector<std::uint8_t>* out, double v) {
  PutU64(out, BitsOf(v));
}

inline std::uint32_t LoadU32(const std::uint8_t* p) {
  return static_cast<std::uint32_t>(p[0]) |
         static_cast<std::uint32_t>(p[1]) << 8 |
         static_cast<std::uint32_t>(p[2]) << 16 |
         static_cast<std::uint32_t>(p[3]) << 24;
}

inline std::uint64_t LoadU64(const std::uint8_t* p) {
  return static_cast<std::uint64_t>(LoadU32(p)) |
         static_cast<std::uint64_t>(LoadU32(p + 4)) << 32;
}

// Bounds-checked reader over one payload. A read past the end fails with
// status 2, class kLength, as a short payload does.
class Reader {
 public:
  Reader(const std::uint8_t* data, std::size_t size)
      : data_(data), size_(size) {}

  Error U32(std::uint32_t* v) {
    if (size_ - at_ < 4) return Short();
    *v = LoadU32(data_ + at_);
    at_ += 4;
    return Error();
  }
  Error U64(std::uint64_t* v) {
    if (size_ - at_ < 8) return Short();
    *v = LoadU64(data_ + at_);
    at_ += 8;
    return Error();
  }
  Error F64(double* v) {
    std::uint64_t bits = 0;
    NOZCAM_WIRE_TRY(U64(&bits));
    std::memcpy(v, &bits, sizeof(bits));
    return Error();
  }
  template <typename T>
  Error Array(std::size_t count, std::vector<T>* out) {
    if (count > (size_ - at_) / sizeof(T)) {
      return Fail(kStatusMalformed, ErrorClass::kLength,
                  "array of %zu runs past the payload", count);
    }
    out->clear();
    out->reserve(count);
    for (std::size_t i = 0; i < count; ++i) {
      if (sizeof(T) == 4) {
        out->push_back(static_cast<T>(LoadU32(data_ + at_)));
      } else {
        out->push_back(static_cast<T>(LoadU64(data_ + at_)));
      }
      at_ += sizeof(T);
    }
    return Error();
  }
  const std::uint8_t* Here() const { return data_ + at_; }
  std::size_t Remaining() const { return size_ - at_; }
  void Skip(std::size_t n) { at_ += std::min(n, Remaining()); }
  Error End() const {
    if (at_ != size_) {
      return Fail(kStatusMalformed, ErrorClass::kLength,
                  "%zu bytes after the last field", size_ - at_);
    }
    return Error();
  }

 private:
  static Error Short() {
    return Fail(kStatusMalformed, ErrorClass::kLength,
                "payload ends inside a field");
  }
  const std::uint8_t* data_;
  std::size_t size_;
  std::size_t at_ = 0;
};

inline Error Malformed(const char* what) {
  return Fail(kStatusMalformed, ErrorClass::kHeader, "%s", what);
}

inline bool IsPlusZero(double v) { return BitsOf(v) == 0; }

// --- framing ---------------------------------------------------------------

inline std::vector<std::uint8_t> PackFrame(
    std::uint32_t code, const std::vector<std::uint8_t>& payload) {
  std::vector<std::uint8_t> out;
  out.reserve(kFrameHeader + payload.size());
  PutU32(&out, code);
  PutU32(&out, static_cast<std::uint32_t>(payload.size()));
  out.insert(out.end(), payload.begin(), payload.end());
  return out;
}

// Exactly one frame: header and the declared payload, nothing else.
inline Error SplitFrame(const std::uint8_t* data, std::size_t size,
                        std::uint32_t* code, const std::uint8_t** payload,
                        std::size_t* length) {
  if (size < kFrameHeader) {
    return Fail(kStatusMalformed, ErrorClass::kLength,
                "frame shorter than its header");
  }
  const std::uint32_t declared = LoadU32(data + 4);
  if (size - kFrameHeader != declared) {
    return Fail(kStatusMalformed, ErrorClass::kLength,
                "frame holds %zu payload bytes, header says %u",
                size - kFrameHeader, declared);
  }
  *code = LoadU32(data);
  *payload = data + kFrameHeader;
  *length = declared;
  return Error();
}

// --- CPU lists -------------------------------------------------------------

inline Error CheckCpuIds(const std::vector<std::uint32_t>& ids,
                         const char* what) {
  for (std::size_t i = 0; i < ids.size(); ++i) {
    if (ids[i] > static_cast<std::uint32_t>(kMaxCpuId)) {
      return Fail(kStatusMalformed, ErrorClass::kHeader,
                  "%s: CPU %u out of range", what, ids[i]);
    }
    if (i && ids[i] <= ids[i - 1]) {
      return Fail(kStatusMalformed, ErrorClass::kHeader,
                  "%s: not strictly ascending", what);
    }
  }
  return Error();
}

// Strict "0,1,2" (argv[6], PZ_SCORE_CPUS, INFO): ascending, distinct, ids
// <= kMaxCpuId, no spaces, no leading zeros. "" is the empty set.
inline Error ParseCpuList(const char* text, std::vector<std::uint32_t>* out) {
  out->clear();
  if (text == nullptr) return Malformed("CPU list is missing");
  const char* p = text;
  while (*p) {
    if (*p < '0' || *p > '9') return Malformed("CPU list: not a digit");
    if (*p == '0' && p[1] >= '0' && p[1] <= '9') {
      return Malformed("CPU list: leading zero");
    }
    std::uint32_t v = 0;
    while (*p >= '0' && *p <= '9') {
      v = v * 10 + static_cast<std::uint32_t>(*p - '0');
      if (v > static_cast<std::uint32_t>(kMaxCpuId)) {
        return Malformed("CPU list: CPU out of range");
      }
      ++p;
    }
    out->push_back(v);
    if (*p == ',') {
      ++p;
      if (*p == '\0') return Malformed("CPU list: trailing comma");
    } else if (*p != '\0') {
      return Malformed("CPU list: not a comma list");
    }
  }
  return CheckCpuIds(*out, "CPU list");
}

inline std::string FormatCpuList(const std::vector<std::uint32_t>& ids) {
  std::string out;
  for (std::size_t i = 0; i < ids.size(); ++i) {
    if (i) out += ',';
    out += std::to_string(ids[i]);
  }
  return out;
}

// INFO affinity_mode for these requested and read-back sets (any order).
inline const char* AffinityModeOf(std::vector<std::uint32_t> ai_requested,
                                  std::vector<std::uint32_t> ai_effective,
                                  std::vector<std::uint32_t> score_requested,
                                  std::vector<std::uint32_t> score_effective) {
  for (auto* v : {&ai_requested, &ai_effective, &score_requested,
                  &score_effective}) {
    std::sort(v->begin(), v->end());
    v->erase(std::unique(v->begin(), v->end()), v->end());
  }
  if (ai_requested.empty() || score_requested.empty()) return "unavailable";
  if (ai_effective != ai_requested || score_effective != score_requested) {
    return "unavailable";
  }
  bool disjoint = true;
  for (std::uint32_t c : score_effective) {
    if (std::binary_search(ai_effective.begin(), ai_effective.end(), c)) {
      disjoint = false;
    }
  }
  if (disjoint) return "separate";
  if (ai_effective.size() == 1 && ai_effective == score_effective) {
    return "shared-single-core";
  }
  return "unavailable";
}

// --- command 5 -------------------------------------------------------------

struct InferJpegRequest {
  std::uint32_t req_id = 0;
  std::uint64_t context_id = 0;
  std::uint64_t frame_id = 0;
  std::uint32_t width = 0;
  std::uint32_t height = 0;
  std::uint32_t flags = 0;
  std::uint32_t jpeg_bytes = 0;
  const std::uint8_t* mask = nullptr;  // kMaskBytes, or nullptr
  const std::uint8_t* jpeg = nullptr;  // jpeg_bytes, points into the payload
};

// True when cell (row, col) of a packed mask is masked (painted black).
inline bool MaskCell(const std::uint8_t* mask, int row, int col) {
  const int cell = row * kMaskGrid + col;
  return (mask[cell >> 3] >> (cell & 7)) & 1;
}

inline Error CheckInferHeader(const InferJpegRequest& r,
                              std::uint32_t max_jpeg_bytes) {
  if (r.req_id == 0) return Malformed("req_id 0");
  if (r.context_id == 0) return Malformed("context_id 0");
  if (r.frame_id == 0) return Malformed("frame_id 0");
  if (r.width < 1 || r.width > kMaxSourceSide) {
    return Fail(kStatusMalformed, ErrorClass::kHeader,
                "source_width %u is not in 1..%u", r.width, kMaxSourceSide);
  }
  if (r.height < 1 || r.height > kMaxSourceSide) {
    return Fail(kStatusMalformed, ErrorClass::kHeader,
                "source_height %u is not in 1..%u", r.height,
                kMaxSourceSide);
  }
  if (r.flags & ~kInferFlags) {
    return Fail(kStatusMalformed, ErrorClass::kHeader,
                "unknown flag bits 0x%x", r.flags & ~kInferFlags);
  }
  const std::uint32_t limit = std::min(kMaxJpegBytes, max_jpeg_bytes);
  if (r.jpeg_bytes < 1 || r.jpeg_bytes > limit) {
    return Fail(kStatusMalformed, ErrorClass::kHeader,
                "jpeg_bytes %u is not in 1..%u", r.jpeg_bytes, limit);
  }
  return Error();
}

// Bytes after the 36-byte header: the mask when kFlagMask is set, then the
// JPEG.
inline std::size_t InferMaskBytes(const InferJpegRequest& r) {
  return (r.flags & kFlagMask) ? kMaskBytes : 0;
}

// The fixed part of a command 5 request, checked before the rest is read or
// anything is allocated for it: `header` is its first kInferJpegHeader bytes
// and `payload_size` the length the frame declared (`header` is not touched
// when that is shorter). Status 2 with class kLength or kHeader when it is
// refused. *out holds the fields as soon as the header could be read, also
// on a refusal, whose reply echoes the ids; its pointers stay null.
inline Error ParseInferJpegHeader(const std::uint8_t* header,
                                  std::size_t payload_size,
                                  std::uint32_t max_jpeg_bytes,
                                  InferJpegRequest* out) {
  *out = InferJpegRequest();
  if (payload_size < kInferJpegHeader) {
    return Fail(kStatusMalformed, ErrorClass::kLength,
                "payload %zu bytes, header needs %zu", payload_size,
                kInferJpegHeader);
  }
  out->req_id = LoadU32(header);
  out->context_id = LoadU64(header + 4);
  out->frame_id = LoadU64(header + 12);
  out->width = LoadU32(header + 20);
  out->height = LoadU32(header + 24);
  out->flags = LoadU32(header + 28);
  out->jpeg_bytes = LoadU32(header + 32);
  const std::uint64_t want = static_cast<std::uint64_t>(kInferJpegHeader) +
                             InferMaskBytes(*out) + out->jpeg_bytes;
  if (static_cast<std::uint64_t>(payload_size) != want) {
    return Fail(kStatusMalformed, ErrorClass::kLength,
                "payload %zu bytes, header declares %llu", payload_size,
                static_cast<unsigned long long>(want));
  }
  return CheckInferHeader(*out, max_jpeg_bytes);
}

// Command 5 payload -> request (pointers into `payload`), or status 2 with
// class kLength / kHeader.
inline Error ParseInferJpeg(const std::uint8_t* payload, std::size_t size,
                            std::uint32_t max_jpeg_bytes,
                            InferJpegRequest* out) {
  InferJpegRequest r;
  NOZCAM_WIRE_TRY(ParseInferJpegHeader(payload, size, max_jpeg_bytes, &r));
  const std::size_t mask_bytes = InferMaskBytes(r);
  r.mask = mask_bytes ? payload + kInferJpegHeader : nullptr;
  r.jpeg = payload + kInferJpegHeader + mask_bytes;
  *out = r;
  return Error();
}

// Command 5 payload (for test hosts). `r.mask` must be set exactly when
// kFlagMask is.
inline Error PackInferJpeg(const InferJpegRequest& r,
                           std::uint32_t max_jpeg_bytes,
                           std::vector<std::uint8_t>* out) {
  if (((r.flags & kFlagMask) != 0) != (r.mask != nullptr)) {
    return Malformed("mask and flags disagree");
  }
  NOZCAM_WIRE_TRY(CheckInferHeader(r, max_jpeg_bytes));
  if (r.jpeg == nullptr) return Malformed("jpeg is missing");
  out->clear();
  PutU32(out, r.req_id);
  PutU64(out, r.context_id);
  PutU64(out, r.frame_id);
  PutU32(out, r.width);
  PutU32(out, r.height);
  PutU32(out, r.flags);
  PutU32(out, r.jpeg_bytes);
  if (r.mask) out->insert(out->end(), r.mask, r.mask + kMaskBytes);
  out->insert(out->end(), r.jpeg, r.jpeg + r.jpeg_bytes);
  return Error();
}

// Length of the valid UTF-8 sequence at p (n bytes left), 0 if invalid.
// Same rules as Python's decoder: no overlongs, surrogates or > U+10FFFF.
inline std::size_t Utf8Sequence(const unsigned char* p, std::size_t n) {
  const unsigned c = p[0];
  if (c < 0x80) return 1;
  std::size_t len;
  unsigned lo = 0x80, hi = 0xBF;
  if (c >= 0xC2 && c <= 0xDF) {
    len = 2;
  } else if (c >= 0xE0 && c <= 0xEF) {
    len = 3;
    if (c == 0xE0) lo = 0xA0;
    if (c == 0xED) hi = 0x9F;
  } else if (c >= 0xF0 && c <= 0xF4) {
    len = 4;
    if (c == 0xF0) lo = 0x90;
    if (c == 0xF4) hi = 0x8F;
  } else {
    return 0;
  }
  if (n < len) return 0;
  if (p[1] < lo || p[1] > hi) return 0;
  for (std::size_t i = 2; i < len; ++i) {
    if (p[i] < 0x80 || p[i] > 0xBF) return 0;
  }
  return len;
}

inline bool IsUtf8(const std::string& s) {
  const auto* p = reinterpret_cast<const unsigned char*>(s.data());
  std::size_t i = 0;
  while (i < s.size()) {
    const std::size_t len = Utf8Sequence(p + i, s.size() - i);
    if (len == 0) return false;
    i += len;
  }
  return true;
}

// A JSON string body as Python's json.dumps(..., ensure_ascii=False) writes
// it. Invalid UTF-8 bytes become '?', and the text is cut to `limit` bytes
// on a character boundary.
inline std::string JsonText(const std::string& s, std::size_t limit) {
  std::string clean;
  const auto* p = reinterpret_cast<const unsigned char*>(s.data());
  std::size_t i = 0;
  while (i < s.size()) {
    std::size_t len = Utf8Sequence(p + i, s.size() - i);
    const std::size_t take = len ? len : 1;
    if (clean.size() + take > limit) break;
    if (len) {
      clean.append(s, i, len);
    } else {
      clean += '?';
    }
    i += take;
  }
  std::string out;
  for (const char ch : clean) {
    switch (ch) {
      case '"': out += "\\\""; break;
      case '\\': out += "\\\\"; break;
      case '\b': out += "\\b"; break;
      case '\f': out += "\\f"; break;
      case '\n': out += "\\n"; break;
      case '\r': out += "\\r"; break;
      case '\t': out += "\\t"; break;
      default:
        if (static_cast<unsigned char>(ch) < 0x20) {
          char buf[8];
          std::snprintf(buf, sizeof(buf), "\\u%04x",
                        static_cast<unsigned>(static_cast<unsigned char>(ch)));
          out += buf;
        } else {
          out += ch;
        }
    }
  }
  return out;
}

// The JSON body of a non-zero command 5 status. Ids are the request's, or 0
// when its header could not be read. Send it with StatusOfClass(cls).
inline std::string FormatInferError(ErrorClass cls, const std::string& detail,
                                    std::uint32_t req_id,
                                    std::uint64_t context_id,
                                    std::uint64_t frame_id) {
  std::string out = "{\"error\":\"";
  out += ErrorClassName(cls);
  out += "\",\"detail\":\"";
  out += JsonText(detail, kMaxErrorDetail);
  out += "\",\"req_id\":" + std::to_string(req_id);
  out += ",\"context_id\":" + std::to_string(context_id);
  out += ",\"frame_id\":" + std::to_string(frame_id) + "}";
  return out;
}

// NozcamBackend._fit_canvas geometry: the content rectangle {x, y, w, h} of a
// display_w x display_h frame on the proc_w x proc_h canvas, and whether the
// frame is turned clockwise first (portrait). Python's round() of a double
// is round-half-to-even, as nearbyint in the default rounding mode.
inline void FitRect(int display_w, int display_h, int proc_w, int proc_h,
                    int rect[4], bool* turned) {
  *turned = display_h > display_w;
  const int w = *turned ? display_h : display_w;
  const int h = *turned ? display_w : display_h;
  const double scale = std::min(proc_w / static_cast<double>(w),
                                proc_h / static_cast<double>(h));
  const double sw = static_cast<double>(w) * scale;
  const double sh = static_cast<double>(h) * scale;
  const int fit_w = std::max(1, static_cast<int>(std::nearbyint(sw)));
  const int fit_h = std::max(1, static_cast<int>(std::nearbyint(sh)));
  rect[0] = (proc_w - fit_w) / 2;
  rect[1] = (proc_h - fit_h) / 2;
  rect[2] = fit_w;
  rect[3] = fit_h;
}

// --- INFO ------------------------------------------------------------------

struct InfoFields {
  // Read back from the kernel: the AI main thread (also "cpus") and the
  // scoring thread.
  std::vector<std::uint32_t> ai_cpus;
  std::vector<std::uint32_t> score_cpus;
  const char* affinity_mode = "unavailable";
  std::uint32_t ai_cpus_requested = 0;
  std::uint32_t score_cpus_requested = 0;
  bool jpeg_infer = false;
  bool source_boxes = false;
  bool selection_channel = false;
  std::uint32_t max_jpeg_bytes = kMaxJpegBytes;
};

// The INFO fields this section adds, in this exact order, without braces:
// the daemon writes them after its existing fields and a comma.
inline std::string FormatInfoFields(const InfoFields& f) {
  auto ids = [](const std::vector<std::uint32_t>& v) {
    return "[" + FormatCpuList(v) + "]";
  };
  auto flag = [](bool v) { return v ? "true" : "false"; };
  std::string out;
  out += "\"score_cpus\":\"" + FormatCpuList(f.score_cpus) + "\"";
  out += ",\"affinity_mode\":\"" + std::string(f.affinity_mode) + "\"";
  out += ",\"ai_cpus_requested\":" + std::to_string(f.ai_cpus_requested);
  out += ",\"ai_cpus_effective\":" + std::to_string(f.ai_cpus.size());
  out += ",\"score_cpus_requested\":" +
         std::to_string(f.score_cpus_requested);
  out += ",\"score_cpus_effective\":" + std::to_string(f.score_cpus.size());
  out += ",\"native_vision\":{\"version\":" + std::to_string(kVersion);
  out += ",\"jpeg_infer\":" + std::string(flag(f.jpeg_infer));
  out += ",\"source_boxes\":" + std::string(flag(f.source_boxes));
  out += ",\"selection_channel\":" + std::string(flag(f.selection_channel));
  out += ",\"max_jpeg_bytes\":" + std::to_string(f.max_jpeg_bytes);
  out += ",\"ai_cpus\":" + ids(f.ai_cpus);
  out += ",\"score_cpus\":" + ids(f.score_cpus);
  out += ",\"affinity_mode\":\"" + std::string(f.affinity_mode) + "\"}";
  return out;
}

// --- sampling channel ------------------------------------------------------

// One request of any command; fields a command does not carry stay zero.
struct SamplerRequest {
  std::uint32_t cmd = 0;
  std::uint32_t seq = 0;
  std::uint64_t context_id = 0;
  // CONFIG
  std::vector<std::uint32_t> cpus;
  // SCORE
  std::uint32_t width = 0, height = 0, x = 0, y = 0, w = 0, h = 0;
  std::uint32_t flags = 0;
  std::uint32_t jpeg_bytes = 0;
  const std::uint8_t* jpeg = nullptr;  // points into the parsed payload
};

// One reply of any command (status 0), or an error reply (detail).
struct SamplerReply {
  std::uint32_t cmd = 0;
  std::uint32_t status = kStatusOk;
  std::uint32_t seq = 0;
  std::uint64_t context_id = 0;
  // CONFIG, RESET
  std::uint64_t previous_context = 0;
  // CONFIG
  std::uint32_t affinity_errno = 0;
  // CONFIG, STATS
  std::vector<std::uint32_t> cpus;
  // SCORE
  std::uint32_t result = 0;
  double score = 0.0;
  // STATS
  std::vector<std::uint64_t> counters;
  // status != 0
  std::string detail;
};

inline bool IsSamplerCommand(std::uint32_t cmd) {
  return cmd >= kScmdConfig && cmd <= kScmdClose;
}

inline bool IsSamplerErrorStatus(std::uint32_t status) {
  return status == kStatusUnknownCommand || status == kStatusMalformed ||
         status == kStatusFailed || status == kStatusStale;
}

inline Error CheckPrefix(std::uint32_t seq, std::uint64_t context_id) {
  if (seq == 0) return Malformed("seq 0");
  if (context_id == 0) return Malformed("context_id 0");
  return Error();
}

inline Error CheckCpus(const std::vector<std::uint32_t>& cpus) {
  if (cpus.size() > kMaxCpus) return Malformed("too many CPUs");
  return CheckCpuIds(cpus, "cpus");
}

// A counted CPU list, read and written; CheckCpus checks the ids.
inline Error ReadCpus(Reader* rd, std::vector<std::uint32_t>* cpus) {
  std::uint32_t n = 0;
  NOZCAM_WIRE_TRY(rd->U32(&n));
  if (n > kMaxCpus) return Malformed("too many CPUs");
  return rd->Array(n, cpus);
}

inline void PutCpus(std::vector<std::uint8_t>* out,
                    const std::vector<std::uint32_t>& cpus) {
  PutU32(out, static_cast<std::uint32_t>(cpus.size()));
  for (std::uint32_t c : cpus) PutU32(out, c);
}

inline Error CheckScoreRequest(const SamplerRequest& r) {
  if (r.width < 1 || r.width > kMaxSourceSide) return Malformed("width");
  if (r.height < 1 || r.height > kMaxSourceSide) return Malformed("height");
  if (r.w < 1 || r.h < 1 ||
      static_cast<std::uint64_t>(r.x) + r.w > r.width ||
      static_cast<std::uint64_t>(r.y) + r.h > r.height) {
    return Fail(kStatusMalformed, ErrorClass::kHeader,
                "crop (%u, %u, %u, %u) is not inside %ux%u", r.x, r.y, r.w,
                r.h, r.width, r.height);
  }
  if (r.flags & ~kScoreVfirst) return Malformed("unknown SCORE flag bits");
  if (r.jpeg_bytes < 1 || r.jpeg_bytes > kMaxJpegBytes) {
    return Malformed("jpeg_bytes out of range");
  }
  return Error();
}

// The daemon's side: payload of command `cmd` -> request. Status 1 for an
// unknown command, else 2 with kLength or kHeader. A declared length over
// kMaxSamplerRequest must close the channel before anything is read.
inline Error ParseSamplerRequest(std::uint32_t cmd,
                                 const std::uint8_t* payload,
                                 std::size_t size, SamplerRequest* out) {
  if (!IsSamplerCommand(cmd)) {
    return Fail(kStatusUnknownCommand, ErrorClass::kHeader, "command %u",
                cmd);
  }
  if (size > kMaxSamplerRequest) {
    return Fail(kStatusMalformed, ErrorClass::kLength,
                "payload %zu bytes over %zu", size, kMaxSamplerRequest);
  }
  Reader rd(payload, size);
  SamplerRequest r;
  r.cmd = cmd;
  NOZCAM_WIRE_TRY(rd.U32(&r.seq));
  NOZCAM_WIRE_TRY(rd.U64(&r.context_id));
  NOZCAM_WIRE_TRY(CheckPrefix(r.seq, r.context_id));
  if (cmd == kScmdConfig) {
    NOZCAM_WIRE_TRY(ReadCpus(&rd, &r.cpus));
    NOZCAM_WIRE_TRY(rd.End());
    NOZCAM_WIRE_TRY(CheckCpus(r.cpus));
  } else if (cmd == kScmdScore) {
    for (std::uint32_t* f : {&r.width, &r.height, &r.x, &r.y, &r.w, &r.h,
                             &r.flags, &r.jpeg_bytes}) {
      NOZCAM_WIRE_TRY(rd.U32(f));
    }
    if (rd.Remaining() != r.jpeg_bytes) {
      return Fail(kStatusMalformed, ErrorClass::kLength,
                  "jpeg is %zu bytes, header declares %u", rd.Remaining(),
                  r.jpeg_bytes);
    }
    r.jpeg = rd.Here();
    rd.Skip(r.jpeg_bytes);
    NOZCAM_WIRE_TRY(CheckScoreRequest(r));
  } else {
    NOZCAM_WIRE_TRY(rd.End());
  }
  *out = std::move(r);
  return Error();
}

// Request payload (for test hosts), validated as the daemon would.
inline Error PackSamplerRequest(const SamplerRequest& r,
                                std::vector<std::uint8_t>* out) {
  if (!IsSamplerCommand(r.cmd)) {
    return Fail(kStatusUnknownCommand, ErrorClass::kHeader, "command %u",
                r.cmd);
  }
  NOZCAM_WIRE_TRY(CheckPrefix(r.seq, r.context_id));
  out->clear();
  PutU32(out, r.seq);
  PutU64(out, r.context_id);
  if (r.cmd == kScmdConfig) {
    NOZCAM_WIRE_TRY(CheckCpus(r.cpus));
    PutCpus(out, r.cpus);
  } else if (r.cmd == kScmdScore) {
    NOZCAM_WIRE_TRY(CheckScoreRequest(r));
    if (r.jpeg == nullptr) return Malformed("jpeg is missing");
    for (std::uint32_t f : {r.width, r.height, r.x, r.y, r.w, r.h, r.flags,
                            r.jpeg_bytes}) {
      PutU32(out, f);
    }
    out->insert(out->end(), r.jpeg, r.jpeg + r.jpeg_bytes);
  }
  return Error();
}

inline Error CheckReply(const SamplerReply& r) {
  if ((r.cmd == kScmdConfig || r.cmd == kScmdReset) &&
      r.previous_context >= r.context_id) {
    return Malformed("previous_context is not below context_id");
  }
  if (r.cmd == kScmdScore) {
    if (r.result > kScoreInvalid) return Malformed("SCORE result");
    if (r.result == kScoreOk ? !(std::isfinite(r.score) && r.score >= 0.0)
                             : !IsPlusZero(r.score)) {
      return Fail(kStatusMalformed, ErrorClass::kHeader,
                  "score %.17g of result %u", r.score, r.result);
    }
  }
  if (r.cmd == kScmdStats && r.counters.size() < kStatsCounters) {
    return Malformed("too few STATS counters");
  }
  return CheckCpus(r.cpus);
}

// The daemon's reply payload, validated as the host would. r.cmd is the
// command answered, r.status the status to send.
inline Error PackSamplerReply(const SamplerReply& r,
                              std::vector<std::uint8_t>* out) {
  if (!IsSamplerCommand(r.cmd)) return Malformed("command");
  out->clear();
  PutU32(out, r.seq);
  PutU64(out, r.context_id);
  if (r.status != kStatusOk) {
    if (!IsSamplerErrorStatus(r.status)) {
      return Malformed("status not used on the sampling channel");
    }
    if (r.detail.size() > kMaxSamplerDetail || !IsUtf8(r.detail)) {
      return Malformed("detail is not UTF-8 of at most 1024 bytes");
    }
    out->insert(out->end(), r.detail.begin(), r.detail.end());
    return Error();
  }
  NOZCAM_WIRE_TRY(CheckPrefix(r.seq, r.context_id));
  NOZCAM_WIRE_TRY(CheckReply(r));
  if (r.cmd == kScmdConfig) {
    PutU64(out, r.previous_context);
    PutU32(out, r.affinity_errno);
    PutCpus(out, r.cpus);
  } else if (r.cmd == kScmdScore) {
    PutU32(out, r.result);
    PutF64(out, r.score);
  } else if (r.cmd == kScmdReset) {
    PutU64(out, r.previous_context);
  } else if (r.cmd == kScmdStats) {
    PutU32(out, static_cast<std::uint32_t>(r.counters.size()));
    for (std::uint64_t c : r.counters) PutU64(out, c);
    PutCpus(out, r.cpus);
  }
  return Error();
}

// The host's side (test hosts): a reply to `cmd` with `status`. Any error is
// a protocol failure.
inline Error ParseSamplerReply(std::uint32_t cmd, std::uint32_t status,
                               const std::uint8_t* payload, std::size_t size,
                               SamplerReply* out) {
  if (!IsSamplerCommand(cmd)) return Malformed("command");
  if (size > kMaxSamplerReply) {
    return Fail(kStatusMalformed, ErrorClass::kLength, "reply %zu bytes",
                size);
  }
  Reader rd(payload, size);
  SamplerReply r;
  r.cmd = cmd;
  r.status = status;
  NOZCAM_WIRE_TRY(rd.U32(&r.seq));
  NOZCAM_WIRE_TRY(rd.U64(&r.context_id));
  if (status != kStatusOk) {
    if (!IsSamplerErrorStatus(status)) {
      return Malformed("status not used on the sampling channel");
    }
    r.detail.assign(reinterpret_cast<const char*>(rd.Here()),
                    rd.Remaining());
    if (r.detail.size() > kMaxSamplerDetail) return Malformed("detail size");
    if (!IsUtf8(r.detail)) return Malformed("detail is not UTF-8");
    *out = std::move(r);
    return Error();
  }
  NOZCAM_WIRE_TRY(CheckPrefix(r.seq, r.context_id));
  if (cmd == kScmdConfig) {
    NOZCAM_WIRE_TRY(rd.U64(&r.previous_context));
    NOZCAM_WIRE_TRY(rd.U32(&r.affinity_errno));
    NOZCAM_WIRE_TRY(ReadCpus(&rd, &r.cpus));
  } else if (cmd == kScmdScore) {
    NOZCAM_WIRE_TRY(rd.U32(&r.result));
    NOZCAM_WIRE_TRY(rd.F64(&r.score));
  } else if (cmd == kScmdReset) {
    NOZCAM_WIRE_TRY(rd.U64(&r.previous_context));
  } else if (cmd == kScmdStats) {
    std::uint32_t n = 0;
    NOZCAM_WIRE_TRY(rd.U32(&n));
    NOZCAM_WIRE_TRY(rd.Array(n, &r.counters));
    NOZCAM_WIRE_TRY(ReadCpus(&rd, &r.cpus));
  }
  NOZCAM_WIRE_TRY(rd.End());
  NOZCAM_WIRE_TRY(CheckReply(r));
  *out = std::move(r);
  return Error();
}

// The reply answers this request: seq and context_id.
inline Error CheckSamplerEcho(const SamplerRequest& req,
                              const SamplerReply& rep) {
  if (rep.seq != req.seq || rep.context_id != req.context_id) {
    return Malformed("reply does not echo seq and context_id");
  }
  return Error();
}

}  // namespace wire
}  // namespace nozcam

#undef NOZCAM_WIRE_TRY

#endif  // PINOZCAM_NATIVE_WIRE_H_
