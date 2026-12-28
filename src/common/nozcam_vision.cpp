// Native vision: exact selected-frame preprocessing; see nozcam_vision.h.
//
// The resampler is a port of Pillow's src/libImaging/Resample.c (BICUBIC,
// 8 bits per channel). Pillow is
//   Copyright (c) 1997-2011 by Secret Labs AB
//   Copyright (c) 1995-2011 by Fredrik Lundh and contributors
//   Copyright (c) 2010 by Jeffrey A. Clark and contributors
// and distributed under the MIT-CMU (HPND) license: permission to use,
// copy, modify and distribute this software and its documentation for any
// purpose and without fee is granted, provided that the above copyright
// notice appears in all copies, and that both that copyright notice and this
// permission notice appear in supporting documentation, and that the name of
// Secret Labs AB or the author not be used in advertising or publicity
// pertaining to distribution of the software without specific, written prior
// permission.
//
// Build with -ffp-contract=off, so that the coefficients do not depend on
// the compiler's choice of fused multiply-adds. Pillow's own wheels differ
// in that (AArch64 GCC fuses by default, x86-64 cannot); the 22-bit weights
// are the same either way (796,000 size pairs up to 8192 compared).

#include "nozcam_vision.h"

#include <algorithm>
#include <chrono>
#include <climits>
#include <cmath>
#include <csetjmp>
#include <cstdio>
#include <cstring>
#include <new>

#include <jpeglib.h>
#include <jerror.h>

#if defined(__ARM_NEON) || defined(__ARM_NEON__)
#include <arm_neon.h>
#define NOZCAM_VISION_NEON 1
#else
#define NOZCAM_VISION_NEON 0
#endif

namespace nozcam {
namespace vision {

// --- pzcrop ----------------------------------------------------------------

Scorer MakeScorer() { return Scorer(pzcs_new(), &pzcs_free); }

int ScoreRgb(pzcs* state, const std::uint8_t* jpeg, std::size_t length, int x,
             int y, int w, int h, bool vfirst, double* out) {
  if (!state || !jpeg || !out || length == 0) return -1;
  double score = 0.0;
  const int rc =
      pzcs_score_rect(state, jpeg, length, x, y, w, h, vfirst ? 1 : 0, &score);
  *out = rc == 0 ? score : 0.0;
  return rc;
}

// --- statuses --------------------------------------------------------------

wire::ErrorClass ErrorClassOf(Status s) {
  switch (s) {
    case Status::kOk: return wire::ErrorClass::kNone;
    case Status::kUnsupported: return wire::ErrorClass::kUnsupported;
    case Status::kCorrupt: return wire::ErrorClass::kCorrupt;
    case Status::kGeometry: return wire::ErrorClass::kGeometry;
    case Status::kLimit: return wire::ErrorClass::kLimit;
    case Status::kMemory: return wire::ErrorClass::kMemory;
    case Status::kArgument: return wire::ErrorClass::kHeader;
  }
  return wire::ErrorClass::kHeader;
}

const char* StatusName(Status s) {
  switch (s) {
    case Status::kOk: return "ok";
    case Status::kUnsupported: return "unsupported";
    case Status::kCorrupt: return "corrupt";
    case Status::kGeometry: return "geometry";
    case Status::kLimit: return "limit";
    case Status::kMemory: return "memory";
    case Status::kArgument: return "argument";
  }
  return "argument";
}

#define NOZCAM_VISION_STR2(x) #x
#define NOZCAM_VISION_STR(x) NOZCAM_VISION_STR2(x)
const char* LibjpegVersion() {
#ifdef LIBJPEG_TURBO_VERSION
  return NOZCAM_VISION_STR(LIBJPEG_TURBO_VERSION);
#else
  return "unknown";
#endif
}

namespace {

double NowMs() {
  using namespace std::chrono;
  return duration<double, std::milli>(steady_clock::now().time_since_epoch()).count();
}

Status Fail(Status s, std::string* detail, const char* text) {
  if (detail) *detail = text;
  return s;
}

// --- marker structure ------------------------------------------------------

struct JpegFacts {
  int width = 0, height = 0, components = 0, precision = 0;
  std::size_t scan_start = 0;  // first entropy-coded byte
};

// True for the application segments Pillow parses and may stumble over
// (JpegImagePlugin.APP and SOF): a JFIF, Adobe or ICC segment too short for
// the fields Pillow reads, on which it refuses the picture, and Photoshop's
// resource blocks, whose walk can run off their end. libjpeg ignores all of
// them. A frame judged here has to be one Pillow can show.
bool PillowDecides(std::uint8_t marker, const std::uint8_t* s, std::size_t n) {
  const auto starts = [s, n](const char* name, std::size_t length) {
    return n >= length && std::memcmp(s, name, length) == 0;
  };
  switch (marker) {
    case 0xE0: return n < 7 && starts("JFIF", 4);
    case 0xEE: return n < 7 && starts("Adobe", 5);
    case 0xE2: return n < 14 && starts("ICC_PROFILE\0", 12);
    case 0xED: return starts("Photoshop 3.0\0", 14);
    default: return false;
  }
}

// Classify the marker segments up to the first scan header, as
// cropdec.jpeg_size and pzcrop's parse_header do, so that every refusal has
// its protocol class before libjpeg sees the data.
//
// kCorrupt drops the frame without a second decoder, so it is only given
// where the Python path refuses the frame too (libjpeg stops, or the data
// ends before the scan). A layout Pillow may still read (junk between
// markers, a marker inside the scan, a scan without an EOI) is kUnsupported:
// the host's Pillow path decides about it, as it did before.
Status ParseMarkers(const std::uint8_t* p, std::size_t n, JpegFacts* f,
                    std::string* detail) {
  if (n < 4 || p[0] != 0xFF || p[1] != 0xD8) {
    return Fail(Status::kCorrupt, detail, "not a JPEG (no SOI)");
  }
  bool sof = false;
  std::size_t i = 2;
  while (i + 4 <= n) {
    if (p[i] != 0xFF) return Fail(Status::kUnsupported, detail, "bytes between markers");
    while (i < n && p[i] == 0xFF) ++i;
    if (i >= n) break;
    const std::uint8_t m = p[i++];
    if (m == 0x00) return Fail(Status::kUnsupported, detail, "bytes between markers");
    if (m == 0xD8 || m == 0x01 || (m >= 0xD0 && m <= 0xD7)) continue;
    if (m == 0xD9) return Fail(Status::kCorrupt, detail, "EOI before a scan");
    if (i + 2 > n) break;
    const std::size_t len = (static_cast<std::size_t>(p[i]) << 8) | p[i + 1];
    if (len < 2) return Fail(Status::kUnsupported, detail, "segment length below 2");
    if (i + len > n) break;
    const std::uint8_t* s = p + i + 2;
    if (m == 0xC0 || m == 0xC1) {
      if (len < 8) return Fail(Status::kCorrupt, detail, "short SOF");
      if (sof) return Fail(Status::kCorrupt, detail, "second SOF");
      sof = true;
      f->precision = s[0];
      f->height = (s[1] << 8) | s[2];
      f->width = (s[3] << 8) | s[4];
      f->components = s[5];
      if (len < 8 + 3 * static_cast<std::size_t>(f->components)) {
        return Fail(Status::kCorrupt, detail, "short SOF component table");
      }
    } else if (m >= 0xC2 && m <= 0xCF && m != 0xC4 && m != 0xC8) {
      // 0xCC (DAC) too: a libjpeg built with arithmetic decoding checks its
      // values, one without skips it.
      return Fail(Status::kUnsupported, detail,
                  m == 0xC2 || m == 0xC6 || m == 0xCA ? "progressive JPEG"
                                                      : "lossless, hierarchical or arithmetic JPEG");
    } else if (m == 0xE2 && len >= 6 && std::memcmp(s, "MPF\0", 4) == 0) {
      // Pillow may open this as MPO, which the detector's decode refuses.
      return Fail(Status::kUnsupported, detail, "multi-picture file (APP2 MPF)");
    } else if (PillowDecides(m, s, len - 2)) {
      return Fail(Status::kUnsupported, detail, "an application segment Pillow parses");
    } else if (m == 0xDA) {
      if (!sof) return Fail(Status::kCorrupt, detail, "scan before SOF");
      if (len < 3) return Fail(Status::kCorrupt, detail, "short SOS");
      if (f->precision != 8) return Fail(Status::kUnsupported, detail, "not 8-bit");
      if (f->components != 1 && f->components != 3) {
        return Fail(Status::kUnsupported, detail, "not 1 or 3 components (CMYK/YCCK?)");
      }
      if (s[0] != f->components) {
        // One scan per component: libjpeg would buffer the whole frame's
        // coefficients. Cameras interleave; the legacy path takes the rest.
        return Fail(Status::kUnsupported, detail, "non-interleaved scans");
      }
      if (f->width <= 0 || f->height <= 0) {
        return Fail(Status::kUnsupported, detail, "zero size (DNL)");
      }
      f->scan_start = i + len;
      return Status::kOk;
    }
    i += len;
  }
  return Fail(Status::kCorrupt, detail, "truncated before the scan");
}

// How the single scan ends. The entropy-coded bytes (FF stuffed as FF 00),
// restart markers and fill bytes should run to EOI; bytes after EOI are
// ignored, as by libjpeg and Pillow.
enum class ScanEnd {
  kEoi,
  kOtherMarker,  // a further scan, or a damaged stream libjpeg would patch up
  kNoMarker,     // the data ends first: cut mid-transfer, or only EOI is lost
};

ScanEnd FindScanEnd(const std::uint8_t* p, std::size_t n, std::size_t i) {
  while (i + 1 < n) {
    const void* ff = std::memchr(p + i, 0xFF, n - i - 1);
    if (!ff) return ScanEnd::kNoMarker;
    i = static_cast<std::size_t>(static_cast<const std::uint8_t*>(ff) - p);
    const std::uint8_t m = p[i + 1];
    if (m == 0x00 || (m >= 0xD0 && m <= 0xD7)) {
      i += 2;
      continue;
    }
    if (m == 0xFF) {
      i += 1;
      continue;
    }
    return m == 0xD9 ? ScanEnd::kEoi : ScanEnd::kOtherMarker;
  }
  return ScanEnd::kNoMarker;
}

// --- libjpeg ---------------------------------------------------------------
//
// libjpeg reports errors by longjmp. Every function below that calls
// setjmp holds only trivially destructible locals and is called from a frame
// that does not depend on anything it skips, so the jump never crosses a C++
// object's lifetime.

struct JpegErr {
  jpeg_error_mgr pub;
  std::jmp_buf jump;
  int eof_warning;  // libjpeg ran out of data
  char message[JMSG_LENGTH_MAX];
};

void NozcamVisionErrorExit(j_common_ptr c) {
  JpegErr* e = reinterpret_cast<JpegErr*>(c->err);
  (*c->err->format_message)(c, e->message);
  std::longjmp(e->jump, 1);
}

// Warnings (corrupt-data recoveries) keep decoding, as in Pillow, whose
// error manager drops them; running out of data does not (Pillow raises
// "image file is truncated" instead).
void NozcamVisionEmit(j_common_ptr c, int level) {
  if (level < 0 && c->err->msg_code == JWRN_JPEG_EOF) {
    reinterpret_cast<JpegErr*>(c->err)->eof_warning = 1;
  }
}

void NozcamVisionOutput(j_common_ptr) {}

bool CreateGuarded(jpeg_decompress_struct* d, JpegErr* e) {
  if (setjmp(e->jump)) return false;
  jpeg_create_decompress(d);
  return true;
}

bool ReadHeaderGuarded(jpeg_decompress_struct* d, JpegErr* e,
                       const std::uint8_t* p, std::size_t n, long max_memory) {
  if (setjmp(e->jump)) return false;
  d->mem->max_memory_to_use = max_memory;
  jpeg_mem_src(d, p, static_cast<unsigned long>(n));
  jpeg_read_header(d, TRUE);
  return true;
}

bool DecodeGuarded(jpeg_decompress_struct* d, JpegErr* e, std::uint8_t* out,
                   std::size_t stride, unsigned rows) {
  if (setjmp(e->jump)) return false;
  // Pillow's decoder settings: accurate integer IDCT, fancy upsampling,
  // full size. RGBX output is Pillow's own 4-byte RGB pixel layout.
  d->out_color_space = JCS_EXT_RGBX;
  d->dct_method = JDCT_ISLOW;
  d->do_fancy_upsampling = TRUE;
  d->do_block_smoothing = TRUE;
  d->scale_num = 1;
  d->scale_denom = 1;
  d->buffered_image = FALSE;
  d->raw_data_out = FALSE;
  d->quantize_colors = FALSE;
  jpeg_start_decompress(d);
  if (d->output_width * 4u != stride || d->output_height != rows ||
      d->output_components != 4) {
    jpeg_abort_decompress(d);
    std::strcpy(e->message, "unexpected output geometry");
    return false;
  }
  JSAMPROW ptrs[16];
  while (d->output_scanline < d->output_height) {
    const unsigned y = d->output_scanline;
    const unsigned count = std::min(16u, d->output_height - y);
    for (unsigned k = 0; k < count; ++k) ptrs[k] = out + (y + k) * stride;
    if (jpeg_read_scanlines(d, ptrs, count) == 0) {
      std::strcpy(e->message, "decoder made no progress");
      return false;
    }
  }
  jpeg_finish_decompress(d);
  return true;
}

// The status of a libjpeg call that failed (e->pub.msg_code is the error).
Status JpegFailure(const JpegErr& e, std::string* detail) {
  if (detail) *detail = std::string("libjpeg: ") + e.message;
  if (e.pub.msg_code == JERR_OUT_OF_MEMORY) return Status::kMemory;
  if (e.pub.msg_code == JERR_NO_BACKING_STORE) return Status::kLimit;
  return Status::kCorrupt;
}

struct DecompressGuard {
  jpeg_decompress_struct* d = nullptr;
  ~DecompressGuard() {
    if (d) jpeg_destroy_decompress(d);
  }
};

// --- orientation -----------------------------------------------------------

// src = outer(mid), mid = inner(out)  ->  src = result(out).
Orientation Compose(const Orientation& o, const Orientation& i) {
  Orientation r;
  r.a = o.a * i.a + o.b * i.d;
  r.b = o.a * i.b + o.b * i.e;
  r.c = o.a * i.c + o.b * i.f + o.c;
  r.d = o.d * i.a + o.e * i.d;
  r.e = o.d * i.b + o.e * i.e;
  r.f = o.d * i.c + o.e * i.f + o.f;
  return r;
}

Orientation FlipH(int w) { Orientation t; t.a = -1; t.c = w - 1; return t; }
Orientation FlipV(int h) { Orientation t; t.e = -1; t.f = h - 1; return t; }
// Image.rotate(90, expand=True): counter-clockwise; out(x, y) = in(w-1-y, x).
Orientation RotateCcw(int w) {
  Orientation t; t.a = 0; t.b = -1; t.c = w - 1; t.d = 1; t.e = 0; t.f = 0; return t;
}
// Image.ROTATE_270: clockwise; out(x, y) = in(y, h-1-x).
Orientation RotateCw(int h) {
  Orientation t; t.a = 0; t.b = 1; t.c = 0; t.d = -1; t.e = 0; t.f = h - 1; return t;
}

// Reorient a w x h RGBX image in place (no transpose: flips only).
void FlipInPlace(std::uint8_t* img, int w, int h, std::size_t stride, bool mirror,
                 bool upside_down) {
  if (mirror) {
    for (int y = 0; y < h; ++y) {
      std::uint32_t* row = reinterpret_cast<std::uint32_t*>(img + y * stride);
      std::reverse(row, row + w);
    }
  }
  if (upside_down) {
    for (int y = 0; y < h / 2; ++y) {
      std::swap_ranges(img + y * stride, img + y * stride + static_cast<std::size_t>(w) * 4,
                       img + (h - 1 - y) * stride);
    }
  }
}

// Transposing reorientation into a new RGBX buffer of out_w x out_h.
void TransposeCopy(const std::uint8_t* src, std::size_t sstride, const Orientation& o,
                   std::uint8_t* dst, int out_w, int out_h) {
  const std::size_t dstride = static_cast<std::size_t>(out_w) * 4;
  constexpr int kTile = 32;
  for (int y0 = 0; y0 < out_h; y0 += kTile) {
    const int y1 = std::min(out_h, y0 + kTile);
    for (int x0 = 0; x0 < out_w; x0 += kTile) {
      const int x1 = std::min(out_w, x0 + kTile);
      for (int y = y0; y < y1; ++y) {
        const int sx = o.b * y + o.c;  // a == 0: x of the source is fixed per row
        const std::uint8_t* scol = src + static_cast<std::size_t>(sx) * 4;
        std::uint8_t* drow = dst + y * dstride;
        for (int x = x0; x < x1; ++x) {
          const int sy = o.d * x + o.f;
          std::memcpy(drow + static_cast<std::size_t>(x) * 4,
                      scol + static_cast<std::size_t>(sy) * sstride, 4);
        }
      }
    }
  }
}

// Paint the mask cells black on an RGBX buffer that holds the display frame
// (display_w x display_h), turned clockwise when `turned`.
void PaintMask(std::uint8_t* img, std::size_t stride, const std::uint8_t* mask,
               int display_w, int display_h, bool turned) {
  const int grid = wire::kMaskGrid;
  for (int row = 0; row < grid; ++row) {
    const int y1 = display_h * row / grid;
    const int y2 = display_h * (row + 1) / grid;
    if (y2 <= y1) continue;
    int col = 0;
    while (col < grid) {
      if (!wire::MaskCell(mask, row, col)) {
        ++col;
        continue;
      }
      const int start = col;
      while (col < grid && wire::MaskCell(mask, row, col)) ++col;
      const int x1 = display_w * start / grid;
      const int x2 = display_w * col / grid;
      if (x2 <= x1) continue;
      // Display rect [x1, x2) x [y1, y2) in buffer coordinates: the
      // clockwise turn sends display (u, v) to (display_h - 1 - v, u).
      int bx1 = x1, bx2 = x2, by1 = y1, by2 = y2;
      if (turned) {
        bx1 = display_h - y2;
        bx2 = display_h - y1;
        by1 = x1;
        by2 = x2;
      }
      for (int y = by1; y < by2; ++y) {
        std::memset(img + y * stride + static_cast<std::size_t>(bx1) * 4, 0,
                    static_cast<std::size_t>(bx2 - bx1) * 4);
      }
    }
  }
}

void RgbxToRgb(const std::uint8_t* src, std::size_t sstride, int w, int h,
               std::vector<std::uint8_t>* out) {
  out->resize(static_cast<std::size_t>(w) * h * 3);
  std::uint8_t* o = out->data();
  for (int y = 0; y < h; ++y) {
    const std::uint8_t* in = src + y * sstride;
    for (int x = 0; x < w; ++x, o += 3) {
      o[0] = in[x * 4];
      o[1] = in[x * 4 + 1];
      o[2] = in[x * 4 + 2];
    }
  }
}

// --- Pillow BICUBIC (Resample.c) -------------------------------------------

// 8 result bits, 2 overflow bits, sign: 22 fractional bits.
constexpr int kPrecisionBits = 32 - 8 - 2;

// Pillow bicubic_filter, a = -0.5, support 2.0.
double BicubicFilter(double x) {
  const double a = -0.5;
  if (x < 0.0) x = -x;
  if (x < 1.0) return ((a + 2.0) * x - (a + 3.0)) * x * x + 1;
  if (x < 2.0) return (((x - 5) * x + 8) * x - 4) * a;
  return 0.0;
}

struct Coeffs {
  int ksize = 0;
  std::vector<int> bounds;      // (first input index, count) per output index
  std::vector<std::int32_t> k;  // ksize fixed-point weights per output index
};

// precompute_coeffs + normalize_coeffs_8bpc for the box (0, in_size).
Coeffs Precompute(int in_size, int out_size) {
  const double in0 = 0.0;
  const double in1 = static_cast<double>(static_cast<float>(in_size));
  const double scale = (in1 - in0) / out_size;
  const double filterscale = scale < 1.0 ? 1.0 : scale;
  const double support = 2.0 * filterscale;
  Coeffs c;
  c.ksize = static_cast<int>(std::ceil(support)) * 2 + 1;
  std::vector<double> kk(static_cast<std::size_t>(out_size) * c.ksize, 0.0);
  c.bounds.resize(static_cast<std::size_t>(out_size) * 2);
  for (int xx = 0; xx < out_size; ++xx) {
    const double center = in0 + (xx + 0.5) * scale;
    double ww = 0.0;
    const double ss = 1.0 / filterscale;
    int xmin = static_cast<int>(center - support + 0.5);
    if (xmin < 0) xmin = 0;
    int xmax = static_cast<int>(center + support + 0.5);
    if (xmax > in_size) xmax = in_size;
    xmax -= xmin;
    double* k = &kk[static_cast<std::size_t>(xx) * c.ksize];
    for (int x = 0; x < xmax; ++x) {
      const double w = BicubicFilter((x + xmin - center + 0.5) * ss);
      k[x] = w;
      ww += w;
    }
    for (int x = 0; x < xmax; ++x) {
      if (ww != 0.0) k[x] /= ww;
    }
    c.bounds[xx * 2 + 0] = xmin;
    c.bounds[xx * 2 + 1] = xmax;
  }
  c.k.resize(kk.size());
  for (std::size_t i = 0; i < kk.size(); ++i) {
    c.k[i] = kk[i] < 0 ? static_cast<int>(-0.5 + kk[i] * (1 << kPrecisionBits))
                       : static_cast<int>(0.5 + kk[i] * (1 << kPrecisionBits));
  }
  return c;
}

inline std::uint8_t Clip8(int v) {
  v >>= kPrecisionBits;  // arithmetic shift, Pillow's clip8 lookup index
  return static_cast<std::uint8_t>(v < 0 ? 0 : (v > 255 ? 255 : v));
}

// Horizontal pass: rows [y0, y0 + rows) of the RGBX source -> RGB rows.
void HorizontalScalar(const std::uint8_t* src, std::ptrdiff_t sstride, int y0, int rows,
                      std::uint8_t* dst, std::ptrdiff_t dstride, int dw, const Coeffs& c) {
  for (int yy = 0; yy < rows; ++yy) {
    const std::uint8_t* in = src + (yy + y0) * sstride;
    std::uint8_t* out = dst + yy * dstride;
    for (int xx = 0; xx < dw; ++xx) {
      const int xmin = c.bounds[xx * 2], xmax = c.bounds[xx * 2 + 1];
      const std::int32_t* k = &c.k[static_cast<std::size_t>(xx) * c.ksize];
      int ss0 = 1 << (kPrecisionBits - 1), ss1 = ss0, ss2 = ss0;
      for (int x = 0; x < xmax; ++x) {
        const std::uint8_t* p = in + (x + xmin) * 4;
        ss0 += p[0] * k[x];
        ss1 += p[1] * k[x];
        ss2 += p[2] * k[x];
      }
      out[xx * 3 + 0] = Clip8(ss0);
      out[xx * 3 + 1] = Clip8(ss1);
      out[xx * 3 + 2] = Clip8(ss2);
    }
  }
}

// Vertical pass over channel-interleaved bytes, source pixel step sps
// (3 = the RGB rows of the horizontal pass, 4 = the RGBX source).
void VerticalScalar(const std::uint8_t* src, std::ptrdiff_t sstride, int sps,
                    std::uint8_t* dst, std::ptrdiff_t dstride, int dw, int dh,
                    const Coeffs& c, int yoff) {
  for (int yy = 0; yy < dh; ++yy) {
    const int ymin = c.bounds[yy * 2] - yoff, ymax = c.bounds[yy * 2 + 1];
    const std::int32_t* k = &c.k[static_cast<std::size_t>(yy) * c.ksize];
    std::uint8_t* out = dst + yy * dstride;
    for (int xx = 0; xx < dw; ++xx) {
      for (int ch = 0; ch < 3; ++ch) {
        int ss = 1 << (kPrecisionBits - 1);
        for (int y = 0; y < ymax; ++y) {
          ss += src[(y + ymin) * sstride + xx * sps + ch] * k[y];
        }
        out[xx * 3 + ch] = Clip8(ss);
      }
    }
  }
}

#if NOZCAM_VISION_NEON
// The same integer sums as the scalar passes (32-bit multiply-accumulate of
// 22-bit weights; integer addition is associative and never wraps here), so
// the bytes are identical. Each output pixel is stored as 4 bytes: the
// destination rows need one byte of slack.
inline void Store3(int32x4_t acc, std::uint8_t* out) {
  const int32x4_t v = vshrq_n_s32(acc, kPrecisionBits);
  const uint8x8_t b = vqmovn_u16(vcombine_u16(vqmovun_s32(v), vdup_n_u16(0)));
  // memcpy: the row offsets are not 4-byte aligned (one unaligned store).
  const std::uint32_t px = vget_lane_u32(vreinterpret_u32_u8(b), 0);
  std::memcpy(out, &px, 4);
}

inline int32x4_t Widen4(const std::uint8_t* p) {
  std::uint32_t px;
  std::memcpy(&px, p, 4);
  const uint16x8_t w = vmovl_u8(vreinterpret_u8_u32(vdup_n_u32(px)));
  return vreinterpretq_s32_u32(vmovl_u16(vget_low_u16(w)));
}

void HorizontalNeonRow(const std::uint8_t* in, std::uint8_t* out, int dw, const Coeffs& c) {
  const int32x4_t init = vdupq_n_s32(1 << (kPrecisionBits - 1));
  for (int xx = 0; xx < dw; ++xx) {
    const int xmin = c.bounds[xx * 2], xmax = c.bounds[xx * 2 + 1];
    const std::int32_t* k = &c.k[static_cast<std::size_t>(xx) * c.ksize];
    const std::uint8_t* p = in + xmin * 4;
    int32x4_t acc0 = init, acc1 = vdupq_n_s32(0);
    int x = 0;
    for (; x + 2 <= xmax; x += 2) {
      const uint16x8_t w = vmovl_u8(vld1_u8(p + x * 4));
      acc0 = vmlaq_n_s32(acc0, vreinterpretq_s32_u32(vmovl_u16(vget_low_u16(w))), k[x]);
      acc1 = vmlaq_n_s32(acc1, vreinterpretq_s32_u32(vmovl_u16(vget_high_u16(w))), k[x + 1]);
    }
    if (x < xmax) acc0 = vmlaq_n_s32(acc0, Widen4(p + x * 4), k[x]);
    Store3(vaddq_s32(acc0, acc1), out + xx * 3);
  }
}

// Two rows per step share the weight loads (four independent accumulator
// chains for in-order cores): the fastest of the variants measured on A53,
// A55, A72 and A76.
void HorizontalNeon(const std::uint8_t* src, std::ptrdiff_t sstride, int y0, int rows,
                    std::uint8_t* dst, std::ptrdiff_t dstride, int dw, const Coeffs& c) {
  const int32x4_t init = vdupq_n_s32(1 << (kPrecisionBits - 1));
  int yy = 0;
  for (; yy + 2 <= rows; yy += 2) {
    const std::uint8_t* in0 = src + (yy + y0) * sstride;
    const std::uint8_t* in1 = in0 + sstride;
    std::uint8_t* out0 = dst + yy * dstride;
    std::uint8_t* out1 = out0 + dstride;
    for (int xx = 0; xx < dw; ++xx) {
      const int xmin = c.bounds[xx * 2], xmax = c.bounds[xx * 2 + 1];
      const std::int32_t* k = &c.k[static_cast<std::size_t>(xx) * c.ksize];
      const std::uint8_t* p0 = in0 + xmin * 4;
      const std::uint8_t* p1 = in1 + xmin * 4;
      int32x4_t a0 = init, b0 = vdupq_n_s32(0), a1 = init, b1 = b0;
      int x = 0;
      for (; x + 2 <= xmax; x += 2) {
        const uint16x8_t u = vmovl_u8(vld1_u8(p0 + x * 4));
        const uint16x8_t v = vmovl_u8(vld1_u8(p1 + x * 4));
        const std::int32_t k0 = k[x], k1 = k[x + 1];
        a0 = vmlaq_n_s32(a0, vreinterpretq_s32_u32(vmovl_u16(vget_low_u16(u))), k0);
        a1 = vmlaq_n_s32(a1, vreinterpretq_s32_u32(vmovl_u16(vget_low_u16(v))), k0);
        b0 = vmlaq_n_s32(b0, vreinterpretq_s32_u32(vmovl_u16(vget_high_u16(u))), k1);
        b1 = vmlaq_n_s32(b1, vreinterpretq_s32_u32(vmovl_u16(vget_high_u16(v))), k1);
      }
      if (x < xmax) {
        a0 = vmlaq_n_s32(a0, Widen4(p0 + x * 4), k[x]);
        a1 = vmlaq_n_s32(a1, Widen4(p1 + x * 4), k[x]);
      }
      Store3(vaddq_s32(a0, b0), out0 + xx * 3);
      Store3(vaddq_s32(a1, b1), out1 + xx * 3);
    }
  }
  if (yy < rows) HorizontalNeonRow(src + (yy + y0) * sstride, dst + yy * dstride, dw, c);
}

// Vertical pass over the RGB rows, 16 bytes per step; exact-width stores.
void VerticalNeon(const std::uint8_t* src, std::ptrdiff_t sstride, std::uint8_t* dst,
                  std::ptrdiff_t dstride, int dw, int dh, const Coeffs& c, int yoff) {
  const int nbytes = dw * 3;
  const int32x4_t init = vdupq_n_s32(1 << (kPrecisionBits - 1));
  for (int yy = 0; yy < dh; ++yy) {
    const int ymin = c.bounds[yy * 2] - yoff, ymax = c.bounds[yy * 2 + 1];
    const std::int32_t* k = &c.k[static_cast<std::size_t>(yy) * c.ksize];
    std::uint8_t* out = dst + yy * dstride;
    const std::uint8_t* base = src + ymin * sstride;
    int i = 0;
    for (; i + 16 <= nbytes; i += 16) {
      int32x4_t a0 = init, a1 = init, a2 = init, a3 = init;
      const std::uint8_t* p = base + i;
      for (int y = 0; y < ymax; ++y, p += sstride) {
        const uint8x16_t v = vld1q_u8(p);
        const uint16x8_t lo = vmovl_u8(vget_low_u8(v)), hi = vmovl_u8(vget_high_u8(v));
        const std::int32_t kv = k[y];
        a0 = vmlaq_n_s32(a0, vreinterpretq_s32_u32(vmovl_u16(vget_low_u16(lo))), kv);
        a1 = vmlaq_n_s32(a1, vreinterpretq_s32_u32(vmovl_u16(vget_high_u16(lo))), kv);
        a2 = vmlaq_n_s32(a2, vreinterpretq_s32_u32(vmovl_u16(vget_low_u16(hi))), kv);
        a3 = vmlaq_n_s32(a3, vreinterpretq_s32_u32(vmovl_u16(vget_high_u16(hi))), kv);
      }
      const uint16x8_t r0 = vcombine_u16(vqmovun_s32(vshrq_n_s32(a0, kPrecisionBits)),
                                         vqmovun_s32(vshrq_n_s32(a1, kPrecisionBits)));
      const uint16x8_t r1 = vcombine_u16(vqmovun_s32(vshrq_n_s32(a2, kPrecisionBits)),
                                         vqmovun_s32(vshrq_n_s32(a3, kPrecisionBits)));
      vst1q_u8(out + i, vcombine_u8(vqmovn_u16(r0), vqmovn_u16(r1)));
    }
    for (; i < nbytes; ++i) {
      int ss = 1 << (kPrecisionBits - 1);
      const std::uint8_t* p = base + i;
      for (int y = 0; y < ymax; ++y, p += sstride) ss += *p * k[y];
      out[i] = Clip8(ss);
    }
  }
}
#endif

ResizeImpl Effective(ResizeImpl impl) {
#if NOZCAM_VISION_NEON
  return impl == ResizeImpl::kAuto ? ResizeImpl::kNeon : impl;
#else
  (void)impl;
  return ResizeImpl::kScalar;
#endif
}

// Scratch bytes ResizeBicubic needs for these sizes (the horizontal pass
// rows, with store slack).
std::size_t ResizeTempBytes(int sh, int dw, int dh, bool need_h) {
  if (!need_h) return 0;
  // ybox_last - ybox_first <= sh; when only the width changes, dh == sh.
  (void)dh;
  return (static_cast<std::size_t>(dw) * 3 + 16) * static_cast<std::size_t>(sh) + 16;
}

}  // namespace

void ResizeBicubic(const std::uint8_t* src, int sw, int sh, std::ptrdiff_t sstride,
                   std::uint8_t* dst, int dw, int dh, std::ptrdiff_t dstride,
                   ResizeImpl impl, std::vector<std::uint8_t>* temp) {
  impl = Effective(impl);
  const bool need_h = dw != sw, need_v = dh != sh;
  if (!need_h && !need_v) {
    // Image.resize returns a plain copy for an equal size.
    for (int y = 0; y < dh; ++y) {
      const std::uint8_t* in = src + y * sstride;
      std::uint8_t* out = dst + y * dstride;
      for (int x = 0; x < dw; ++x) {
        out[x * 3 + 0] = in[x * 4 + 0];
        out[x * 3 + 1] = in[x * 4 + 1];
        out[x * 3 + 2] = in[x * 4 + 2];
      }
    }
    return;
  }
  if (!need_h) {
    // Only the height changes: one vertical pass straight from the source.
    const Coeffs cv = Precompute(sh, dh);
    VerticalScalar(src, sstride, 4, dst, dstride, dw, dh, cv, 0);
    return;
  }
  const Coeffs ch = Precompute(sw, dw);
  Coeffs cv;
  int ybox_first = 0, ybox_last = sh;
  if (need_v) {
    cv = Precompute(sh, dh);
    // Rows of the source the vertical pass reads (Pillow ybox_first/last).
    ybox_first = cv.bounds[0];
    ybox_last = cv.bounds[dh * 2 - 2] + cv.bounds[dh * 2 - 1];
  }
  const int rows = ybox_last - ybox_first;
  const std::ptrdiff_t tstride = static_cast<std::ptrdiff_t>(dw) * 3 + 16;
  temp->resize(static_cast<std::size_t>(tstride) * rows + 16);
#if NOZCAM_VISION_NEON
  if (impl == ResizeImpl::kNeon) {
    HorizontalNeon(src, sstride, ybox_first, rows, temp->data(), tstride, dw, ch);
  } else {
    HorizontalScalar(src, sstride, ybox_first, rows, temp->data(), tstride, dw, ch);
  }
#else
  HorizontalScalar(src, sstride, ybox_first, rows, temp->data(), tstride, dw, ch);
#endif
  if (!need_v) {
    // The 4-byte stores overran each row by one byte: copy exact widths so
    // nothing reaches the canvas padding.
    for (int y = 0; y < dh; ++y) {
      std::memcpy(dst + y * dstride, temp->data() + y * tstride,
                  static_cast<std::size_t>(dw) * 3);
    }
    return;
  }
#if NOZCAM_VISION_NEON
  if (impl == ResizeImpl::kNeon) {
    VerticalNeon(temp->data(), tstride, dst, dstride, dw, dh, cv, ybox_first);
    return;
  }
#endif
  VerticalScalar(temp->data(), tstride, 3, dst, dstride, dw, dh, cv, ybox_first);
}

Orientation OrientationOf(int source_w, int source_h, std::uint32_t flags,
                          bool with_turn, int* display_w, int* display_h,
                          int* out_w, int* out_h, bool* turned) {
  Orientation o;
  int w = source_w, h = source_h;
  // ImageMixin.transform_image order: flip left-right, top-bottom, rotate.
  if (flags & wire::kFlagFlipH) o = Compose(o, FlipH(w));
  if (flags & wire::kFlagFlipV) o = Compose(o, FlipV(h));
  if (flags & wire::kFlagRotate90) {
    o = Compose(o, RotateCcw(w));
    std::swap(w, h);
  }
  if (display_w) *display_w = w;
  if (display_h) *display_h = h;
  // _fit_canvas: a portrait frame is turned clockwise for the model.
  const bool turn = with_turn && h > w;
  if (turn) {
    o = Compose(o, RotateCw(h));
    std::swap(w, h);
  }
  if (out_w) *out_w = w;
  if (out_h) *out_h = h;
  if (turned) *turned = turn;
  return o;
}

void Unfit(const double box[4], const int rect[4], bool turned, int width,
           int height, double out[4]) {
  const double pad_x = rect[0], pad_y = rect[1];
  const double fit_w = rect[2], fit_h = rect[3];
  // The turn swapped the axes, so the frame _fit scaled is h x w.
  const double src_w = turned ? height : width;
  const double src_h = turned ? width : height;
  // Same operation order as Python: (v - pad) * src / fit.
  double x1 = (box[0] - pad_x) * src_w / fit_w;
  double y1 = (box[1] - pad_y) * src_h / fit_h;
  double x2 = (box[2] - pad_x) * src_w / fit_w;
  double y2 = (box[3] - pad_y) * src_h / fit_h;
  // min(max(v, 0.0), src): Python keeps the first argument unless a later
  // one compares greater (max) or smaller (min), as std::max / std::min.
  x1 = std::min(std::max(x1, 0.0), src_w);
  x2 = std::min(std::max(x2, 0.0), src_w);
  y1 = std::min(std::max(y1, 0.0), src_h);
  y2 = std::min(std::max(y2, 0.0), src_h);
  if (turned) {
    // Invert the clockwise mapping: (x, y) -> (src_w - y, x).
    const double nx1 = y1, ny1 = src_w - x2, nx2 = y2, ny2 = src_w - x1;
    x1 = nx1; y1 = ny1; x2 = nx2; y2 = ny2;
  }
  out[0] = std::min(x1, x2);
  out[1] = std::min(y1, y2);
  out[2] = std::max(x1, x2);
  out[3] = std::max(y1, y2);
}

// --- Preprocessor ----------------------------------------------------------

Preprocessor::Preprocessor(const Limits& limits) : limits_(limits) {}

ResizeImpl Preprocessor::resize_impl() const { return Effective(impl_); }

void Preprocessor::Trim() {
  std::vector<std::uint8_t>().swap(decoded_);
  std::vector<std::uint8_t>().swap(oriented_);
  std::vector<std::uint8_t>().swap(temp_);
}

Status Preprocessor::CheckRequest(const PrepareRequest& req, std::string* detail) const {
  if (!req.jpeg || req.jpeg_bytes == 0) return Fail(Status::kArgument, detail, "no JPEG");
  if (req.flags & ~wire::kInferFlags) return Fail(Status::kArgument, detail, "unknown flag");
  if (((req.flags & wire::kFlagMask) != 0) != (req.mask != nullptr)) {
    return Fail(Status::kArgument, detail, "mask and flags disagree");
  }
  if (req.source_w < 1 || req.source_h < 1 ||
      req.source_w > static_cast<int>(wire::kMaxSourceSide) ||
      req.source_h > static_cast<int>(wire::kMaxSourceSide)) {
    return Fail(Status::kArgument, detail, "source size out of range");
  }
  if (req.canvas_w < 1 || req.canvas_h < 1 || req.canvas_w > 8192 || req.canvas_h > 8192) {
    return Fail(Status::kArgument, detail, "canvas size out of range");
  }
  return Status::kOk;
}

Status Preprocessor::Decode(const PrepareRequest& req, int* w, int* h,
                            std::string* detail) {
  JpegFacts facts;
  Status s = ParseMarkers(req.jpeg, req.jpeg_bytes, &facts, detail);
  if (s != Status::kOk) return s;
  if (facts.width != req.source_w || facts.height != req.source_h) {
    return Fail(Status::kGeometry, detail, "SOF size differs from the request");
  }
  const std::uint64_t pixels = static_cast<std::uint64_t>(facts.width) * facts.height;
  if (pixels > limits_.max_pixels) return Fail(Status::kLimit, detail, "over the pixel budget");
  const ScanEnd end = FindScanEnd(req.jpeg, req.jpeg_bytes, facts.scan_start);
  if (end == ScanEnd::kOtherMarker) {
    return Fail(Status::kUnsupported, detail, "a marker other than EOI ends the scan");
  }
  if (end == ScanEnd::kNoMarker) {
    // Cut in the scan, or only the EOI is lost. Pillow takes some of these,
    // depending on how far its decoder had read ahead, so it decides, and
    // nothing is decoded here first.
    return Fail(Status::kUnsupported, detail, "no EOI after the scan");
  }

  jpeg_decompress_struct d;
  JpegErr err;
  std::memset(&d, 0, sizeof(d));
  std::memset(&err, 0, sizeof(err));
  d.err = jpeg_std_error(&err.pub);
  err.pub.error_exit = NozcamVisionErrorExit;
  err.pub.emit_message = NozcamVisionEmit;
  err.pub.output_message = NozcamVisionOutput;
  if (!CreateGuarded(&d, &err)) return JpegFailure(err, detail);
  DecompressGuard guard;
  guard.d = &d;
  if (!ReadHeaderGuarded(&d, &err, req.jpeg, req.jpeg_bytes, limits_.max_libjpeg_bytes)) {
    return JpegFailure(err, detail);
  }
  if (static_cast<int>(d.image_width) != facts.width ||
      static_cast<int>(d.image_height) != facts.height || d.data_precision != 8 ||
      d.progressive_mode || d.arith_code) {
    return Fail(Status::kUnsupported, detail, "libjpeg disagrees with the markers");
  }
  if (d.jpeg_color_space != JCS_YCbCr && d.jpeg_color_space != JCS_GRAYSCALE &&
      d.jpeg_color_space != JCS_RGB) {
    return Fail(Status::kUnsupported, detail, "colour space other than YCbCr, grey or RGB");
  }
  const std::size_t stride = static_cast<std::size_t>(facts.width) * 4;
  decoded_.resize(stride * static_cast<std::size_t>(facts.height));
  if (!DecodeGuarded(&d, &err, decoded_.data(), stride,
                     static_cast<unsigned>(facts.height))) {
    return JpegFailure(err, detail);
  }
  if (err.eof_warning) {
    return Fail(Status::kUnsupported, detail, "the decoder ran out of data");
  }
  *w = facts.width;
  *h = facts.height;
  return Status::kOk;
}

Status Preprocessor::PrepareJpeg(const PrepareRequest& req, std::vector<std::uint8_t>* canvas,
                                 PrepareResult* result, std::string* detail) {
  if (!canvas || !result) return Fail(Status::kArgument, detail, "no output");
  canvas->clear();
  *result = PrepareResult();
  Status s = CheckRequest(req, detail);
  if (s != Status::kOk) return s;
  try {
    // Budget first, from the request alone: nothing is allocated for a
    // frame that cannot fit.
    int disp_w = 0, disp_h = 0, out_w = 0, out_h = 0;
    bool turned = false;
    const Orientation o = OrientationOf(req.source_w, req.source_h, req.flags, true,
                                        &disp_w, &disp_h, &out_w, &out_h, &turned);
    int rect[4];
    bool fit_turned = false;
    wire::FitRect(disp_w, disp_h, req.canvas_w, req.canvas_h, rect, &fit_turned);
    const std::size_t frame = static_cast<std::size_t>(req.source_w) * req.source_h * 4;
    const std::size_t work = frame + (o.transposes() ? frame : 0) +
                             ResizeTempBytes(out_h, rect[2], rect[3], rect[2] != out_w) +
                             static_cast<std::size_t>(req.canvas_w) * req.canvas_h * 3;
    if (work > limits_.max_work_bytes) {
      return Fail(Status::kLimit, detail, "over the working-memory budget");
    }

    const double t0 = NowMs();
    int w = 0, h = 0;
    s = Decode(req, &w, &h, detail);
    if (s != Status::kOk) return s;
    const double t1 = NowMs();

    std::uint8_t* img = decoded_.data();
    std::size_t stride = static_cast<std::size_t>(w) * 4;
    if (o.transposes()) {
      oriented_.resize(frame);
      TransposeCopy(decoded_.data(), stride, o, oriented_.data(), out_w, out_h);
      img = oriented_.data();
      stride = static_cast<std::size_t>(out_w) * 4;
    } else if (!o.identity()) {
      FlipInPlace(decoded_.data(), w, h, stride, o.a < 0, o.e < 0);
    }
    if (req.flags & wire::kFlagMask) {
      PaintMask(img, stride, req.mask, disp_w, disp_h, turned);
    }
    const double t2 = NowMs();

    canvas->assign(static_cast<std::size_t>(req.canvas_w) * req.canvas_h * 3, 0);
    const std::ptrdiff_t cstride = static_cast<std::ptrdiff_t>(req.canvas_w) * 3;
    std::uint8_t* origin = canvas->data() + rect[1] * cstride + rect[0] * 3;
    ResizeBicubic(img, out_w, out_h, static_cast<std::ptrdiff_t>(stride), origin, rect[2],
                  rect[3], cstride, impl_, &temp_);
    const double t3 = NowMs();

    std::copy(rect, rect + 4, result->rect);
    result->turned = turned;
    result->display_w = disp_w;
    result->display_h = disp_h;
    result->decode_ms = t1 - t0;
    result->transform_ms = t2 - t1;
    result->resize_ms = t3 - t2;
    result->work_bytes = work;
    return Status::kOk;
  } catch (const std::bad_alloc&) {
    canvas->clear();
    Trim();
    return Fail(Status::kMemory, detail, "allocation failed");
  }
}

Status Preprocessor::DecodeDisplay(const PrepareRequest& req, std::vector<std::uint8_t>* source,
                                   std::vector<std::uint8_t>* display, int* display_w,
                                   int* display_h, std::string* detail) {
  PrepareRequest r = req;
  if (r.canvas_w == 0) r.canvas_w = 1;
  if (r.canvas_h == 0) r.canvas_h = 1;
  Status s = CheckRequest(r, detail);
  if (s != Status::kOk) return s;
  try {
    int w = 0, h = 0;
    s = Decode(r, &w, &h, detail);
    if (s != Status::kOk) return s;
    const std::size_t stride = static_cast<std::size_t>(w) * 4;
    if (source) RgbxToRgb(decoded_.data(), stride, w, h, source);
    int dw = 0, dh = 0;
    const Orientation o = OrientationOf(w, h, r.flags, false, &dw, &dh, nullptr, nullptr,
                                        nullptr);
    oriented_.resize(static_cast<std::size_t>(dw) * dh * 4);
    if (o.transposes()) {
      TransposeCopy(decoded_.data(), stride, o, oriented_.data(), dw, dh);
    } else {
      std::memcpy(oriented_.data(), decoded_.data(), oriented_.size());
      FlipInPlace(oriented_.data(), dw, dh, stride, o.a < 0, o.e < 0);
    }
    const std::size_t dstride = static_cast<std::size_t>(dw) * 4;
    if (r.flags & wire::kFlagMask) PaintMask(oriented_.data(), dstride, r.mask, dw, dh, false);
    if (display) RgbxToRgb(oriented_.data(), dstride, dw, dh, display);
    if (display_w) *display_w = dw;
    if (display_h) *display_h = dh;
    return Status::kOk;
  } catch (const std::bad_alloc&) {
    Trim();
    return Fail(Status::kMemory, detail, "allocation failed");
  }
}

}  // namespace vision
}  // namespace nozcam
