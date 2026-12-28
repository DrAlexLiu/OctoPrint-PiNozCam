/*
 * pzcrop: score JPEG sharpness from a crop without a full decode.
 *
 * The score is bit-identical to the plugin's measure_sharpness
 * (pinozcam/image.py) on the same crop: convert("L"), GaussianBlur(1), mean
 * absolute difference. The daemons link it (src/common/nozcam_vision.cpp) for
 * their scoring thread; the plugin lets Pillow score what this refuses.
 *
 * Plain C. One handle per thread; a handle is not thread-safe, separate
 * handles are independent. No call keeps a pointer to the JPEG data.
 */
#ifndef PZCROP_H_
#define PZCROP_H_
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef struct pzcs pzcs;
/* Returns NULL when out of memory. */
pzcs* pzcs_new(void);
void pzcs_free(pzcs* s);
/*
 * Score the source rectangle (x0, y0, w, h) of the decoded frame, clipped to
 * it. vfirst = 1 runs the vertical blur passes first: what Pillow does on a
 * frame that is shown turned by 90 degrees. Returns 0 and the score in *out,
 * -1 on a decode error (including a truncated frame without EOI or a marker
 * other than a restart marker before EOI anywhere in the frame, which Pillow
 * refuses too), invalid arguments or out of memory (libjpeg may buffer at
 * most 32 MB), -2 when the JPEG kind is unsupported (progressive, arithmetic,
 * lossless, CMYK/YCCK, 12-bit, one scan per component, more than 8192 x 8192
 * pixels, not a JPEG).
 */
int pzcs_score_rect(pzcs* s, const unsigned char* data, size_t len, int x0,
                    int y0, int w, int h, int vfirst, double* out);
/* For tests: whether the last score started at a restart marker. */
int pzcs_seek_used(const pzcs* s);
/*
 * For tests: exhaustive check of the vector blur tap and colour conversion
 * against the scalar Pillow formulas. Returns the number of mismatches
 * (0 = exact), or -1 when out of memory.
 */
long pzcs_selftest(void);
#ifdef __cplusplus
}
#endif
#endif /* PZCROP_H_ */
