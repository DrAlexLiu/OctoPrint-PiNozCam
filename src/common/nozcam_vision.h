// Native vision: the selected frame's exact preprocessing and the C++ side
// of the frame-sharpness score (src/pzcrop).
//
// PrepareJpeg turns the camera's original JPEG into the model canvas exactly
// as the plugin's Python path does (src/PROTOCOL.md, command 5):
//
//   1. full-resolution libjpeg-turbo decode, accurate integer IDCT (ISLOW)
//      and fancy upsampling, as Pillow's Image.open + load;
//   2. flip left-right, then top-bottom, then rotate 90 degrees
//      counter-clockwise with expand (ImageMixin.transform_image);
//   3. the Undetect Zone painted black in the displayed orientation
//      (MaskMixin.apply_mask_to_image: 128 x 128 cells, row-major, cell
//      edges floor(i * dim / 128), half-open, empty cells paint nothing);
//   4. a portrait frame turned 90 degrees clockwise, then
//   5. Pillow's BICUBIC Image.resize (Resample.c: 22-bit fixed point,
//      horizontal pass then vertical pass, each rounded and clipped to 8
//      bits) and a centred paste on a black canvas
//      (NozcamBackend._fit_canvas).
//
// The bytes equal the Python canvas; a test compares the two. The pixel
// buffer is only ever reoriented once (the flips,
// the rotation and the portrait turn compose into one of the eight
// symmetries of the rectangle), and mask cells are painted through the same
// mapping, so no intermediate display-orientation frame is built.
//
// Unfit maps one canvas box back to display pixels (NozcamBackend._unfit).
//
// The scoring side links src/pzcrop/pzcrop.c, compiled as C99, through its
// C ABI: one pzcs handle per thread, owned by a Scorer.
//
// Threading: a Preprocessor and a Scorer each belong to one thread; separate
// instances are independent. Neither keeps a pointer to the JPEG after a
// call returns.

#ifndef PINOZCAM_NOZCAM_VISION_H_
#define PINOZCAM_NOZCAM_VISION_H_

#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "nozcam_native_wire.h"
#include "pzcrop.h"

namespace nozcam {
namespace vision {

// --- frame-sharpness score (pzcrop) ----------------------------------------

using Scorer = std::unique_ptr<pzcs, void (*)(pzcs*)>;

// A new scoring handle, or an empty Scorer when out of memory. Create and
// destroy it in the thread that uses it.
Scorer MakeScorer();

// pzcs_score_rect for C++. (x, y, w, h) is the crop in source pixels
// (cropdec.source_rect); vfirst is true when the frame is rotated 90
// degrees. Returns 0 and the score in *out, -2 for a JPEG it does not take
// (the host lets Pillow score it), -1 for a decode error or bad arguments.
// Never a score on a non-zero return.
int ScoreRgb(pzcs* state, const std::uint8_t* jpeg, std::size_t length, int x,
             int y, int w, int h, bool vfirst, double* out);

// --- selected-frame preprocessing ------------------------------------------

// Outcome of PrepareJpeg. Every value but kOk maps to one command 5 error
// class (ErrorClassOf); none of them ever yields a canvas.
enum class Status {
  kOk,
  kUnsupported,  // not taken here, but Pillow may: legacy path, once
  kCorrupt,      // damaged or cut before the scan, Pillow refuses it too: drop
  kGeometry,     // SOF size differs from the request's source size
  kLimit,        // over the pixel or working-memory budget: drop
  kMemory,       // an allocation failed
  kArgument,     // bad request (null pointer, canvas size, mask flag)
};

// The command 5 error class of a status (kArgument is a header error).
wire::ErrorClass ErrorClassOf(Status s);
const char* StatusName(Status s);

// Resampler implementation. All give identical bytes; kAuto is kNeon where
// the build has NEON and kScalar elsewhere.
enum class ResizeImpl { kAuto, kScalar, kNeon };

struct Limits {
  // Largest source frame decoded, in pixels (pzcrop's bound too; the wire
  // caps each side at 8192).
  std::uint64_t max_pixels = static_cast<std::uint64_t>(8192) * 8192;
  // Working memory of one call: decoded frame, reoriented copy, horizontal
  // pass rows and canvas. 1080p needs about 19 MB, 4K about 70 MB. A daemon
  // sets it from the RAM (OptionsForMemory).
  std::size_t max_work_bytes = static_cast<std::size_t>(192) << 20;
  // libjpeg's own buffer limit (whole-frame virtual arrays); the accepted
  // single-scan files need none.
  long max_libjpeg_bytes = 32L << 20;
};

struct PrepareRequest {
  const std::uint8_t* jpeg = nullptr;
  std::size_t jpeg_bytes = 0;
  int source_w = 0;  // the size the host read from the SOF
  int source_h = 0;
  std::uint32_t flags = 0;              // wire::kFlagFlipH | ... | kFlagMask
  const std::uint8_t* mask = nullptr;   // wire::kMaskBytes when kFlagMask
  int canvas_w = 0;                     // the model canvas (INFO proc_w)
  int canvas_h = 0;
};

struct PrepareResult {
  int rect[4] = {0, 0, 0, 0};  // content rectangle x, y, w, h on the canvas
  bool turned = false;         // the extra clockwise turn of a portrait frame
  int display_w = 0;           // frame size after the flips and rotation
  int display_h = 0;
  double decode_ms = 0.0;      // header checks + decode
  double transform_ms = 0.0;   // reorientation + mask
  double resize_ms = 0.0;      // both resampling passes + padding
  std::size_t work_bytes = 0;  // working memory this call needed
};

class Preprocessor {
 public:
  explicit Preprocessor(const Limits& limits = Limits());
  Preprocessor(const Preprocessor&) = delete;
  Preprocessor& operator=(const Preprocessor&) = delete;

  void set_resize_impl(ResizeImpl impl) { impl_ = impl; }
  ResizeImpl resize_impl() const;  // the one in effect (never kAuto)

  // Fill *canvas (canvas_w * canvas_h * 3 bytes, RGB, row-major) and
  // *result. On any other status *canvas is cleared and *detail says why
  // (ASCII, short). Buffers are kept between calls (one frame's worth).
  Status PrepareJpeg(const PrepareRequest& req, std::vector<std::uint8_t>* canvas,
                     PrepareResult* result, std::string* detail);

  // Verification only: the decoded source frame
  // (RGB, source orientation) and the displayed frame after the flips, the
  // rotation and the mask (RGB, display_w x display_h), the input of
  // _fit_canvas. Either output may be null.
  Status DecodeDisplay(const PrepareRequest& req, std::vector<std::uint8_t>* source,
                       std::vector<std::uint8_t>* display, int* display_w,
                       int* display_h, std::string* detail);

  // Release the kept buffers (a low-memory daemon after a large frame).
  void Trim();

 private:
  Status Decode(const PrepareRequest& req, int* w, int* h, std::string* detail);
  Status CheckRequest(const PrepareRequest& req, std::string* detail) const;

  Limits limits_;
  ResizeImpl impl_ = ResizeImpl::kAuto;
  std::vector<std::uint8_t> decoded_;   // RGBX, source orientation
  std::vector<std::uint8_t> oriented_;  // RGBX, when a transpose is needed
  std::vector<std::uint8_t> temp_;      // horizontal pass rows, RGB
};

// NozcamBackend._unfit: one canvas box [x1, y1, x2, y2] back to the display
// frame (width x height = display_w x display_h), clamped and ordered.
void Unfit(const double box[4], const int rect[4], bool turned, int width,
           int height, double out[4]);

// Pillow-exact BICUBIC resize of an RGBX image (row stride in bytes) into an
// RGB destination with its own row stride; equal sizes copy. Exposed for
// tests. temp is the horizontal pass scratch.
//
// The horizontal pass always runs first. Pillow 12.2-12.3 runs the vertical
// pass first for a frame more than 100 times taller than wide, Pillow 13
// when the height shrinks by more than twice what the width does; neither
// happens to a _fit_canvas input (width >= height after the portrait turn,
// uniform scale), so those orders are not reproduced.
void ResizeBicubic(const std::uint8_t* src, int sw, int sh, std::ptrdiff_t sstride,
                   std::uint8_t* dst, int dw, int dh, std::ptrdiff_t dstride,
                   ResizeImpl impl, std::vector<std::uint8_t>* temp);

// The eight symmetries: where output pixel (x, y) of the reoriented image
// reads the input: (a*x + b*y + c, d*x + e*y + f).
struct Orientation {
  int a = 1, b = 0, c = 0, d = 0, e = 1, f = 0;
  bool transposes() const { return a == 0; }
  bool identity() const { return a == 1 && b == 0 && c == 0 && d == 0 && e == 1 && f == 0; }
};

// The map from the model-input frame (after the portrait turn when
// with_turn) back to the source frame for the request flags, and the
// sizes of the display and output frames.
Orientation OrientationOf(int source_w, int source_h, std::uint32_t flags,
                          bool with_turn, int* display_w, int* display_h,
                          int* out_w, int* out_h, bool* turned);

// libjpeg-turbo version this file was compiled against ("3.1.4.1"), for
// test reports.
const char* LibjpegVersion();

}  // namespace vision
}  // namespace nozcam

#endif  // PINOZCAM_NOZCAM_VISION_H_
