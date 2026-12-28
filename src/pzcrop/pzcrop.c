/*
 * pzcrop: crop JPEG decode + Pillow-exact sharpness score.
 *
 * The plugin's score (pinozcam/image.py measure_sharpness) is
 *   crop -> convert("L") -> GaussianBlur(1) -> mean |L - blurred|.
 * This reproduces it bit for bit from a libjpeg-turbo crop decode
 * (jpeg_crop_scanline + jpeg_skip_scanlines, abort after the crop rows), so
 * only the rows above the crop are entropy decoded and only the crop is
 * inverse transformed. When the stream has a DRI, entropy decoding starts at
 * the restart marker just above the crop; that is only faster, the score is
 * the same.
 *
 * The greyscale conversion and the blur follow Pillow's Convert.c (rgb2l)
 * and BoxBlur.c (ImagingHorizontalBoxBlur / ImagingLineBoxBlur8, and
 * _gaussian_blur_radius from Filter.c); see THIRD_PARTY_LICENSES/Pillow.LICENSE.
 *
 * Pure C with no global state.
 */
#include "pzcrop.h"

#include <math.h>
#include <setjmp.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <jpeglib.h>

#if defined(__ARM_NEON) || defined(__ARM_NEON__)
#include <arm_neon.h>
#define PZ_NEON 1
#else
#define PZ_NEON 0
#endif

/*
 * Frames above this many pixels go to Pillow (-2). No camera streams that
 * much (8192 x 8192 is 67 Mpx), Pillow itself refuses 179 Mpx and more as a
 * decompression bomb, and a header declaring such a size is a broken or
 * hostile source: the rows above the crop would still be decoded.
 */
#define PZ_MAX_PIXELS ((uint64_t)8192 * 8192)
/*
 * Backstop for whatever libjpeg buffers as whole-frame "virtual arrays" (a
 * multi-scan file's coefficients): beyond this it fails with
 * JERR_NO_BACKING_STORE (-1) instead of growing inside the daemon. The
 * single-scan crop decode allocates none, and other files are refused before.
 */
#define PZ_MAX_MEMORY (32L * 1024 * 1024)

static int imin(int a, int b) { return a < b ? a : b; }
static int imax(int a, int b) { return a > b ? a : b; }

/* Growable byte buffer (replaces std::vector). */
typedef struct {
  uint8_t* p;
  size_t n, cap;
} Buf;

static int buf_resize(Buf* b, size_t n) {
  if (n > b->cap) {
    size_t cap = b->cap ? b->cap : 4096;
    while (cap < n) {
      if (cap > ((size_t)-1) / 2) { cap = n; break; }
      cap *= 2;
    }
    uint8_t* p = (uint8_t*)realloc(b->p, cap);
    if (!p) return 0;
    b->p = p;
    b->cap = cap;
  }
  b->n = n;
  return 1;
}

static int buf_append(Buf* b, const uint8_t* src, size_t n) {
  size_t old = b->n;
  if (n > ((size_t)-1) - old || !buf_resize(b, old + n)) return 0;
  memcpy(b->p + old, src, n);
  return 1;
}

static int buf_push2(Buf* b, uint8_t x, uint8_t y) {
  uint8_t t[2];
  t[0] = x;
  t[1] = y;
  return buf_append(b, t, 2);
}

static void buf_free(Buf* b) {
  free(b->p);
  b->p = NULL;
  b->n = b->cap = 0;
}

/* n = a * b * c without overflowing size_t (0 on overflow or zero). */
static size_t mul3(size_t a, size_t b, size_t c) {
  if (!a || !b || !c) return 0;
  if (a > ((size_t)-1) / b) return 0;
  a *= b;
  if (a > ((size_t)-1) / c) return 0;
  return a * c;
}

typedef struct {
  struct jpeg_error_mgr pub;
  jmp_buf jb;
} ErrMgr;

static void err_exit(j_common_ptr c) { longjmp(((ErrMgr*)c->err)->jb, 1); }
static void emit_message(j_common_ptr c, int level) { (void)c; (void)level; }
static void output_message(j_common_ptr c) { (void)c; }

/* Header facts needed for the restart-marker seek. */
typedef struct {
  int w, h, ncomp, hmax, vmax, dri;
  size_t sof_h_off; /* byte offset of the 16-bit height in SOF */
  size_t sos_end;   /* first entropy-coded byte */
  int baseline;     /* the first scan holds every component (single scan) */
} JInfo;

static int parse_header(const uint8_t* p, size_t n, JInfo* ji) {
  size_t i = 2;
  int sof = 0;
  memset(ji, 0, sizeof(*ji));
  ji->hmax = ji->vmax = 1;
  if (n < 4 || p[0] != 0xFF || p[1] != 0xD8) return 0;
  while (i + 4 <= n) {
    uint8_t m;
    size_t L;
    const uint8_t* s;
    if (p[i] != 0xFF) return 0;
    while (i < n && p[i] == 0xFF) ++i;
    if (i >= n) return 0;
    m = p[i++];
    if (m == 0xD8 || m == 0x01 || (m >= 0xD0 && m <= 0xD7)) continue;
    if (i + 2 > n) return 0;
    L = ((size_t)p[i] << 8) | p[i + 1];
    if (L < 2 || i + L > n) return 0;
    s = p + i + 2;
    if (m == 0xC0 || m == 0xC1) {
      int k;
      if (L < 8) return 0;
      ji->sof_h_off = i + 3;
      ji->h = (s[1] << 8) | s[2];
      ji->w = (s[3] << 8) | s[4];
      ji->ncomp = s[5];
      for (k = 0; k < ji->ncomp && 6 + 3 * k + 1 < (int)(L - 2); ++k) {
        ji->hmax = imax(ji->hmax, s[7 + 3 * k] >> 4);
        ji->vmax = imax(ji->vmax, s[7 + 3 * k] & 15);
      }
      sof = 1;
    } else if ((m >= 0xC2 && m <= 0xCF) && m != 0xC4 && m != 0xC8 && m != 0xCC) {
      return 0; /* progressive / lossless / arithmetic: Pillow fallback */
    } else if (m == 0xDD) {
      if (L < 4) return 0;
      ji->dri = (s[0] << 8) | s[1];
    } else if (m == 0xDA) {
      if (L < 3) return 0;
      ji->sos_end = i + L;
      ji->baseline = sof && s[0] == ji->ncomp;
      return sof;
    }
    i += L;
  }
  return 0;
}

/*
 * Build a smaller JPEG holding MCU rows [r0, r1) of the original. Requires
 * r0 * mcus_per_row to be a multiple of the DRI so a restart interval starts
 * at row r0. Restart markers are renumbered so the decoder sees RST0 first.
 * Returns 0 to fall back to the plain crop decode.
 */
static int build_row_slice(const uint8_t* p, size_t n, const JInfo* ji, int r0,
                           int r1, Buf* out) {
  const int mcu_w = 8 * ji->hmax, mcu_h = 8 * ji->vmax;
  const int mpr = (ji->w + mcu_w - 1) / mcu_w;
  long k0, k1, seg = 0;
  size_t start = 0, end = 0, i = ji->sos_end;
  int newh;
  if (ji->dri <= 0 || ((long)r0 * mpr) % ji->dri) return 0;
  k0 = (long)r0 * mpr / ji->dri;       /* first segment kept */
  k1 = ((long)r1 * mpr - 1) / ji->dri; /* last segment kept */
  if (k0 == 0) start = i;
  out->n = 0;
  if (!buf_append(out, p, ji->sos_end)) return 0;
  newh = (r1 - r0) * mcu_h;
  out->p[ji->sof_h_off] = (uint8_t)(newh >> 8);
  out->p[ji->sof_h_off + 1] = (uint8_t)(newh & 255);
  while (i + 1 < n) {
    const void* f = memchr(p + i, 0xFF, n - i - 1);
    uint8_t m;
    if (!f) break;
    i = (size_t)((const uint8_t*)f - p);
    m = p[i + 1];
    if (m == 0x00) { i += 2; continue; }
    if (m == 0xFF) { i += 1; continue; }
    if (m >= 0xD0 && m <= 0xD7) {
      /* This marker closes segment `seg`. */
      if (seg >= k0 && seg < k1) {
        if (!buf_append(out, p + start, i - start) ||
            !buf_push2(out, 0xFF, (uint8_t)(0xD0 + ((seg - k0) & 7))))
          return 0;
        start = i + 2;
      } else if (seg == k1) {
        end = i;
        break;
      }
      ++seg;
      if (seg == k0) start = i + 2;
      i += 2;
      continue;
    }
    /* EOI or another marker ends the scan. */
    if (seg == k1) end = i;
    break;
  }
  if (end == 0 || seg != k1 || end < start) return 0;
  return buf_append(out, p + start, end - start) && buf_push2(out, 0xFF, 0xD9);
}

/* Pillow _gaussian_blur_radius(radius, passes), same float/double mix. */
static float gaussian_blur_radius(float radius, int passes) {
  float sigma2, L, l, a;
  sigma2 = radius * radius / passes;
  L = sqrt(12.0 * sigma2 + 1.0);
  l = floor((L - 1.0) / 2.0);
  a = (2 * l + 1) * (l * (l + 1) - 3 * sigma2);
  a /= 6 * (sigma2 - (l + 1) * (l + 1));
  return l + a;
}

typedef struct {
  uint32_t ww, fw;
  int radius;
} BlurK;

/* Pillow ImagingHorizontalBoxBlur weights for GaussianBlur(1), 3 passes. */
static BlurK make_blur_k(void) {
  const float fr = gaussian_blur_radius(1.0f, 3);
  BlurK k;
  k.radius = (int)fr;
  k.ww = (uint32_t)((uint32_t)(1 << 24) / (fr * 2 + 1));
  k.fw = ((1 << 24) - (k.radius * 2 + 1) * k.ww) / 2;
  return k;
}

struct pzcs {
  struct jpeg_decompress_struct d;
  ErrMgr e;
  Buf row, crop, grey, a, b, slice;
  int seek_used; /* the last score started at a restart marker */
  BlurK k;
};

/*
 * One Pillow ImagingLineBoxBlur8 pass for radius 0 (the GaussianBlur(1)
 * case): out = (c*ww + (left+right)*fw + 2^23) >> 24, edges replicated.
 */
static inline uint8_t tap(uint32_t c, uint32_t sum, uint32_t ww, uint32_t fw) {
  return (uint8_t)((c * ww + sum * fw + (1u << 23)) >> 24);
}

#if PZ_NEON
/*
 * The same tap on 8 lanes, exact for any ww, fw < 2^24 with
 * 255*ww + 510*fw + 2^23 < 2^32: split each weight into a high byte and a
 * low 16 bits, so x = (hi << 16) + lo + 2^23 and x >> 24 =
 * (hi + ((lo + 2^23) >> 16)) >> 8 with hi in u16 and lo in u32.
 */
typedef struct {
  uint16_t whi, wlo, fhi, flo;
} TapK;

static inline uint8x8_t tap8(uint16x8_t c, uint16x8_t sum, TapK k) {
  uint16x8_t hi = vmlaq_n_u16(vmulq_n_u16(c, k.whi), sum, k.fhi);
  uint32x4_t lo0 = vmlal_n_u16(vmull_n_u16(vget_low_u16(c), k.wlo), vget_low_u16(sum), k.flo);
  uint32x4_t lo1 = vmlal_n_u16(vmull_n_u16(vget_high_u16(c), k.wlo), vget_high_u16(sum), k.flo);
  const uint32x4_t half = vdupq_n_u32(1u << 23);
  uint16x8_t carry = vcombine_u16(vaddhn_u32(lo0, half), vaddhn_u32(lo1, half));
  return vshrn_n_u16(vaddq_u16(hi, carry), 8);
}

static TapK tap_k(uint32_t ww, uint32_t fw) {
  TapK k;
  k.whi = (uint16_t)(ww >> 16);
  k.wlo = (uint16_t)(ww & 0xFFFF);
  k.fhi = (uint16_t)(fw >> 16);
  k.flo = (uint16_t)(fw & 0xFFFF);
  return k;
}
#endif

static void hpass(const uint8_t* in, uint8_t* out, int w, int h, uint32_t ww, uint32_t fw) {
  int y;
#if PZ_NEON
  const TapK k = tap_k(ww, fw);
#endif
  for (y = 0; y < h; ++y) {
    const uint8_t* s = in + (size_t)y * w;
    uint8_t* o = out + (size_t)y * w;
    int x = 1;
    if (w == 1) { o[0] = tap(s[0], 2u * s[0], ww, fw); continue; }
    o[0] = tap(s[0], (uint32_t)s[0] + s[1], ww, fw);
#if PZ_NEON
    for (; x + 8 <= w - 1; x += 8) {
      uint8x8_t l = vld1_u8(s + x - 1), c = vld1_u8(s + x), r = vld1_u8(s + x + 1);
      vst1_u8(o + x, tap8(vmovl_u8(c), vaddl_u8(l, r), k));
    }
#endif
    for (; x < w - 1; ++x) o[x] = tap(s[x], (uint32_t)s[x - 1] + s[x + 1], ww, fw);
    o[w - 1] = tap(s[w - 1], (uint32_t)s[w - 2] + s[w - 1], ww, fw);
  }
}

/*
 * The same 1-D filter along columns (Pillow runs it on a transposed copy;
 * the arithmetic per pixel is identical).
 */
static void vpass(const uint8_t* in, uint8_t* out, int w, int h, uint32_t ww, uint32_t fw) {
  int y;
#if PZ_NEON
  const TapK k = tap_k(ww, fw);
#endif
  for (y = 0; y < h; ++y) {
    const uint8_t* up = in + (size_t)(y > 0 ? y - 1 : 0) * w;
    const uint8_t* c = in + (size_t)y * w;
    const uint8_t* dn = in + (size_t)(y < h - 1 ? y + 1 : h - 1) * w;
    uint8_t* o = out + (size_t)y * w;
    int x = 0;
#if PZ_NEON
    for (; x + 8 <= w; x += 8)
      vst1_u8(o + x, tap8(vmovl_u8(vld1_u8(c + x)), vaddl_u8(vld1_u8(up + x), vld1_u8(dn + x)), k));
#endif
    for (; x < w; ++x) o[x] = tap(c[x], (uint32_t)up[x] + dn[x], ww, fw);
  }
}

static uint64_t abs_diff_sum(const uint8_t* a, const uint8_t* b, size_t n) {
  uint64_t sum = 0;
  size_t i = 0;
#if PZ_NEON
  /* Flush the 32-bit lane accumulators well before they can overflow
     (each 16-byte step adds at most 4 * 255 per lane). */
  while (i + 16 <= n) {
    uint32x4_t acc = vdupq_n_u32(0);
    size_t stop = n - i > ((size_t)1 << 24) ? i + ((size_t)1 << 24) : n;
    uint64x2_t s2;
    for (; i + 16 <= stop; i += 16)
      acc = vpadalq_u16(acc, vpaddlq_u8(vabdq_u8(vld1q_u8(a + i), vld1q_u8(b + i))));
    s2 = vpaddlq_u32(acc);
    sum += vgetq_lane_u64(s2, 0) + vgetq_lane_u64(s2, 1);
  }
#endif
  for (; i < n; ++i) {
    int d = (int)a[i] - (int)b[i];
    sum += (uint32_t)(d < 0 ? -d : d);
  }
  return sum;
}

/*
 * Pillow GaussianBlur(1) on an L image followed by
 * ImageStat(ImageChops.difference(grey, blurred)).mean[0].
 * Returns -1.0 when out of memory.
 */
static double score_grey(pzcs* s, const uint8_t* g, int w, int h, int vfirst) {
  const size_t n = (size_t)w * (size_t)h;
  const uint32_t ww = s->k.ww, fw = s->k.fw;
  uint8_t *A, *B;
  if (s->k.radius != 0) return -1.0; /* only the radius-0 tap is ported */
  if (!buf_resize(&s->a, n) || !buf_resize(&s->b, n)) return -1.0;
  A = s->a.p;
  B = s->b.p;
  /* Three passes per axis, horizontal first (vertical first after a
     90 degree rotation, because Pillow blurs the rotated image). */
  if (!vfirst) {
    hpass(g, A, w, h, ww, fw); hpass(A, B, w, h, ww, fw); hpass(B, A, w, h, ww, fw);
    vpass(A, B, w, h, ww, fw); vpass(B, A, w, h, ww, fw); vpass(A, B, w, h, ww, fw);
  } else {
    vpass(g, A, w, h, ww, fw); vpass(A, B, w, h, ww, fw); vpass(B, A, w, h, ww, fw);
    hpass(A, B, w, h, ww, fw); hpass(B, A, w, h, ww, fw); hpass(A, B, w, h, ww, fw);
  }
  return (double)abs_diff_sum(g, B, n) / (double)n;
}

/* Pillow rgb2l: (R*19595 + G*38470 + B*7471 + 0x8000) >> 16. */
static void rgb_to_l(const uint8_t* rgb, uint8_t* g, size_t n) {
  size_t i = 0;
#if PZ_NEON
  const uint32x4_t half = vdupq_n_u32(0x8000);
  for (; i + 8 <= n; i += 8) {
    uint8x8x3_t p = vld3_u8(rgb + 3 * i);
    uint16x8_t r = vmovl_u8(p.val[0]), gg = vmovl_u8(p.val[1]), b = vmovl_u8(p.val[2]);
    uint32x4_t lo = vmlal_n_u16(vmlal_n_u16(vmull_n_u16(vget_low_u16(r), 19595), vget_low_u16(gg), 38470), vget_low_u16(b), 7471);
    uint32x4_t hi = vmlal_n_u16(vmlal_n_u16(vmull_n_u16(vget_high_u16(r), 19595), vget_high_u16(gg), 38470), vget_high_u16(b), 7471);
    vst1_u8(g + i, vmovn_u16(vcombine_u16(vaddhn_u32(lo, half), vaddhn_u32(hi, half))));
  }
#endif
  for (; i < n; ++i)
    g[i] = (uint8_t)((rgb[3 * i] * 19595u + rgb[3 * i + 1] * 38470u + rgb[3 * i + 2] * 7471u + 0x8000u) >> 16);
}

/*
 * Decode rows [y0, y0+rh) x cols [x0, x0+rw) into s->crop, as RGB.
 * Runs under decode_region's setjmp: a libjpeg error longjmps out of it.
 */
static int decode_region_body(pzcs* s, const uint8_t* p, size_t n, int x0, int y0,
                              int rw, int rh) {
  struct jpeg_decompress_struct* d = &s->d;
  const int comps = 3; /* of JCS_RGB */
  int mw, mh, ystart, left, right, cx, y;
  JDIMENSION xoff, width;
  size_t crop_n;
  JSAMPROW rp;
  jpeg_mem_src(d, p, (unsigned long)n);
  if (jpeg_read_header(d, TRUE) != JPEG_HEADER_OK) { jpeg_abort_decompress(d); return -1; }
  if (d->data_precision != 8 ||
      (d->jpeg_color_space != JCS_YCbCr && d->jpeg_color_space != JCS_GRAYSCALE &&
       d->jpeg_color_space != JCS_RGB)) { jpeg_abort_decompress(d); return -2; }
  d->out_color_space = JCS_RGB;
  d->dct_method = JDCT_ISLOW;
  d->do_fancy_upsampling = TRUE;
  jpeg_start_decompress(d);
  mw = 8 * d->max_h_samp_factor;
  mh = 8 * d->max_v_samp_factor;
  if (x0 < 0 || y0 < 0 || rw <= 0 || rh <= 0 || (JDIMENSION)x0 + (JDIMENSION)rw > d->output_width ||
      (JDIMENSION)y0 + (JDIMENSION)rh > d->output_height) {
    jpeg_abort_decompress(d);
    return -1;
  }
  /* One iMCU of margin on every side: chroma upsampling looks there. */
  left = imax(0, x0 - mw);
  right = imin((int)d->output_width, x0 + rw + mw);
  xoff = (JDIMENSION)left;
  width = (JDIMENSION)(right - left);
  if (width < d->output_width) jpeg_crop_scanline(d, &xoff, &width);
  ystart = imax(0, y0 - mh);
  if (ystart > 0) jpeg_skip_scanlines(d, (JDIMENSION)ystart);
  crop_n = mul3((size_t)rw, (size_t)rh, (size_t)comps);
  if (!crop_n || !buf_resize(&s->row, mul3(d->output_width, (size_t)comps, 1)) ||
      !buf_resize(&s->crop, crop_n)) {
    jpeg_abort_decompress(d);
    return -1;
  }
  rp = s->row.p;
  cx = (x0 - (int)xoff) * comps;
  for (y = (int)d->output_scanline; y < y0 + rh; ++y) {
    if (jpeg_read_scanlines(d, &rp, 1) != 1) { jpeg_abort_decompress(d); return -1; }
    if (y >= y0)
      memcpy(s->crop.p + (size_t)(y - y0) * rw * comps, s->row.p + cx, (size_t)rw * comps);
  }
  jpeg_abort_decompress(d);
  return 0;
}

/* libjpeg errors longjmp here (err_exit); the body's locals are gone then. */
static int decode_region(pzcs* s, const uint8_t* p, size_t n, int x0, int y0, int rw,
                         int rh) {
  if (setjmp(s->e.jb)) {
    jpeg_abort_decompress(&s->d);
    return -1;
  }
  return decode_region_body(s, p, n, x0, y0, rw, rh);
}

static int score_rect(pzcs* s, const unsigned char* data, size_t len, const JInfo* ji,
                      int x0, int y0, int rw, int rh, int vfirst, double* out) {
  const uint8_t* p = data;
  size_t n = len;
  int yoff = 0, rc;
  double score;
  if (ji->dri > 0) {
    const int mcu_w = 8 * ji->hmax, mcu_h = 8 * ji->vmax;
    const int rows = (ji->h + mcu_h - 1) / mcu_h;
    const int mpr = (ji->w + mcu_w - 1) / mcu_w;
    /* One MCU row of margin above and below for chroma upsampling context. */
    int r0 = imax(0, y0 / mcu_h - 1);
    int r1 = imin(rows, (y0 + rh + mcu_h - 1) / mcu_h + 1);
    while (r0 > 0 && ((long)r0 * mpr) % ji->dri) --r0;
    /* Keep only whole MCU rows; a slice ending in the partial last row is
       not worth the edge cases. */
    if (r0 > 0 && r1 > r0 && r1 * mcu_h <= ji->h &&
        build_row_slice(data, len, ji, r0, r1, &s->slice)) {
      p = s->slice.p;
      n = s->slice.n;
      yoff = r0 * mcu_h;
      s->seek_used = 1;
    }
  }
  rc = decode_region(s, p, n, x0, y0 - yoff, rw, rh);
  if (rc) return rc;
  if (!buf_resize(&s->grey, (size_t)rw * rh)) return -1;
  rgb_to_l(s->crop.p, s->grey.p, (size_t)rw * rh);
  score = score_grey(s, s->grey.p, rw, rh, vfirst);
  if (score < 0) return -1;
  *out = score;
  return 0;
}

/*
 * The crop decode stops after the crop rows, so it never sees the rest of
 * the frame, while Pillow decodes to EOI and refuses a damaged one. Check
 * the marker structure after the (single) scan header instead: entropy-
 * coded bytes, where FF is always stuffed as FF 00, restart markers, then
 * EOI. A frame cut mid-transfer has no EOI; a bit error that made a marker
 * (or a stray frame header) puts another marker before it. Either is a
 * decode error, and the caller lets Pillow judge the frame. Bytes after EOI
 * are ignored, as libjpeg ignores them (some cameras pad their buffers).
 */
static int scan_ends_at_eoi(const uint8_t* p, size_t n, size_t i) {
  while (i + 1 < n) {
    const void* f = memchr(p + i, 0xFF, n - i - 1);
    uint8_t m;
    if (!f) return 0;
    i = (size_t)((const uint8_t*)f - p);
    m = p[i + 1];
    if (m == 0x00 || (m >= 0xD0 && m <= 0xD7)) { i += 2; continue; }
    if (m == 0xFF) { i += 1; continue; } /* fill byte before a marker */
    return m == 0xD9;
  }
  return 0;
}

static int begin_call(pzcs* s, const unsigned char* data, size_t len, double* out,
                      JInfo* ji) {
  s->seek_used = 0;
  *out = 0;
  if (!data || !parse_header(data, len, ji) || ji->w <= 0 || ji->h <= 0) return -2;
  /* One scan per component (non-interleaved): libjpeg would buffer the
     whole frame's coefficients to produce any row. Cameras interleave;
     Pillow decides about the rest. */
  if (!ji->baseline) return -2;
  if ((uint64_t)ji->w * (uint64_t)ji->h > PZ_MAX_PIXELS) return -2;
  if (!scan_ends_at_eoi(data, len, ji->sos_end)) return -1;
  return 0;
}

/* jpeg_create_decompress fails (longjmps) only when out of memory. */
static int create_decompress(pzcs* s) {
  if (setjmp(s->e.jb)) return 0;
  jpeg_create_decompress(&s->d);
  return 1;
}

pzcs* pzcs_new(void) {
  pzcs* s = (pzcs*)calloc(1, sizeof(pzcs));
  if (!s) return NULL;
  s->d.err = jpeg_std_error(&s->e.pub);
  s->e.pub.error_exit = err_exit;
  s->e.pub.emit_message = emit_message;
  s->e.pub.output_message = output_message;
  if (!create_decompress(s)) {
    free(s);
    return NULL;
  }
  /* Kept by every later call: jpeg_abort frees the pools, not this. */
  s->d.mem->max_memory_to_use = PZ_MAX_MEMORY;
  s->k = make_blur_k();
  return s;
}

void pzcs_free(pzcs* s) {
  if (!s) return;
  jpeg_destroy_decompress(&s->d);
  buf_free(&s->row);
  buf_free(&s->crop);
  buf_free(&s->grey);
  buf_free(&s->a);
  buf_free(&s->b);
  buf_free(&s->slice);
  free(s);
}

int pzcs_score_rect(pzcs* s, const unsigned char* data, size_t len, int x0, int y0,
                    int w, int h, int vfirst, double* out) {
  JInfo ji;
  int rc;
  if (!s || !out) return -1;
  rc = begin_call(s, data, len, out, &ji);
  if (rc) return rc;
  x0 = imax(0, imin(x0, ji.w - 1));
  y0 = imax(0, imin(y0, ji.h - 1));
  w = imax(1, imin(w, ji.w - x0));
  h = imax(1, imin(h, ji.h - y0));
  return score_rect(s, data, len, &ji, x0, y0, w, h, vfirst != 0, out);
}

long pzcs_selftest(void) {
  long bad = 0;
  const BlurK k = make_blur_k();
  /* One row of [l c r] triples for every (centre, neighbour sum) pair;
     compare the middle pixels of hpass with the scalar tap. */
  const int N = 256 * 511;
  uint8_t* row = (uint8_t*)malloc(3 * (size_t)N);
  uint8_t* out = (uint8_t*)malloc(3 * (size_t)N);
  uint8_t* img = (uint8_t*)malloc(3 * (size_t)N);
  uint8_t* vo = (uint8_t*)malloc(3 * (size_t)N);
  uint8_t* rgb = (uint8_t*)malloc((size_t)3 << 20);
  uint8_t* gl = (uint8_t*)malloc((size_t)1 << 20);
  int c, sum, j;
  size_t i;
  uint32_t x = 12345;
  if (!row || !out || !img || !vo || !rgb || !gl) {
    bad = -1;
    goto done;
  }
  for (c = 0, j = 0; c < 256; ++c)
    for (sum = 0; sum <= 510; ++sum, ++j) {
      int l = imin(255, sum), r = sum - l;
      row[3 * j] = (uint8_t)l;
      row[3 * j + 1] = (uint8_t)c;
      row[3 * j + 2] = (uint8_t)r;
    }
  hpass(row, out, 3 * N, 1, k.ww, k.fw);
  for (j = 0; j < N; ++j) {
    uint32_t l = row[3 * j], cc = row[3 * j + 1], r = row[3 * j + 2];
    if (out[3 * j + 1] != tap(cc, l + r, k.ww, k.fw)) ++bad;
  }
  /* The same pairs as three rows through vpass. */
  for (j = 0; j < N; ++j) {
    img[j] = row[3 * j];
    img[N + j] = row[3 * j + 1];
    img[2 * N + j] = row[3 * j + 2];
  }
  vpass(img, vo, N, 3, k.ww, k.fw);
  for (j = 0; j < N; ++j)
    if (vo[N + j] != tap(img[N + j], (uint32_t)img[j] + img[2 * N + j], k.ww, k.fw)) ++bad;
  /* Colour conversion on a pseudo-random sample of 2^20 pixels. */
  for (i = 0; i < ((size_t)3 << 20); ++i) {
    x = x * 1103515245u + 12345u;
    rgb[i] = (uint8_t)(x >> 23);
  }
  rgb_to_l(rgb, gl, (size_t)1 << 20);
  for (i = 0; i < ((size_t)1 << 20); ++i)
    if (gl[i] != (uint8_t)((rgb[3 * i] * 19595u + rgb[3 * i + 1] * 38470u + rgb[3 * i + 2] * 7471u + 0x8000u) >> 16)) ++bad;
done:
  free(row); free(out); free(img); free(vo); free(rgb); free(gl);
  return bad;
}

int pzcs_seek_used(const pzcs* s) { return s ? s->seek_used : 0; }
