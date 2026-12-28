// The JSON body of an INFER result (src/PROTOCOL.md), shared by commands 2
// and 5, so both report the same postprocess result with the same bytes.
//
// Every number is printed with %.17g: the host reads back exactly the double
// (and the float32 score) the postprocess computed.

#ifndef PINOZCAM_NOZCAM_RESULT_JSON_H_
#define PINOZCAM_NOZCAM_RESULT_JSON_H_

#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <string>

#include "nozcam_postprocess.h"

namespace nozcam {

inline void AppendNumber(std::string* out, double v) {
  char tmp[40];
  std::snprintf(tmp, sizeof(tmp), "%.17g", v);
  *out += tmp;
}

// "[x1,y1,x2,y2]"
inline void AppendBox(std::string* out, const double box[4]) {
  *out += '[';
  for (int i = 0; i < 4; ++i) {
    if (i) *out += ',';
    AppendNumber(out, box[i]);
  }
  *out += ']';
}

// The members every INFER result carries, in the daemons' order, without
// braces: the caller adds what its command adds and closes the object.
inline std::string FormatResultFields(const Result& r, std::uint32_t req_id) {
  std::string js = "\"scores\":[";
  for (std::size_t i = 0; i < r.detections.size(); ++i) {
    if (i) js += ',';
    AppendNumber(&js, static_cast<double>(r.detections[i].score));
  }
  js += "],\"boxes\":[";
  for (std::size_t i = 0; i < r.detections.size(); ++i) {
    const Detection& d = r.detections[i];
    const double box[4] = {d.x1, d.y1, d.x2, d.y2};
    if (i) js += ',';
    AppendBox(&js, box);
  }
  js += "],\"labels\":[";
  for (std::size_t i = 0; i < r.detections.size(); ++i) {
    if (i) js += ',';
    js += std::to_string(r.detections[i].label);
  }
  js += "],\"severity\":";
  AppendNumber(&js, r.severity);
  js += ",\"percentage_area\":";
  AppendNumber(&js, r.percentage_area);
  js += ",\"total_area\":" + std::to_string(r.total_area);
  // Echoed verbatim: the client uses it to confirm that this is the result
  // for the frame it just sent.
  js += ",\"req_id\":" + std::to_string(req_id);
  return js;
}

// The whole body of a command 2 reply.
inline std::string FormatInferResult(const Result& r, std::uint32_t req_id) {
  return "{" + FormatResultFields(r, req_id) + "}";
}

}  // namespace nozcam

#endif  // PINOZCAM_NOZCAM_RESULT_JSON_H_
